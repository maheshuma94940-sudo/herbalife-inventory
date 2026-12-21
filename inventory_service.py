"""Audit-safe inventory ledger, opening stock Excel/CSV import, and threshold service (F04-T01).

Design invariants (see ARCHITECTURE.md & AGENTS.md):
- Current Stock(sku) = sum(qty_signed) across all non-voided Stock_Ledger rows for sku.
- Strictly blocks unauthorized negative stock (including cumulative multi-line batches).
- No hard deletes: reversals append a linked compensating row and stamp reversed_by_txn_id.
- Per-SKU min_threshold == 0 disables low-stock alerts only (never hides stock).
- All cost/valuation math uses exact Decimal (never float).
"""

from __future__ import annotations

import csv
import io
from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Any, Mapping, Sequence

from openpyxl import Workbook, load_workbook

from catalog_data import (
    CATALOG_BY_SKU,
    CATALOG_PRODUCTS,
    DEFAULT_MIN_THRESHOLD,
)
from catalog_service import CatalogService, get_official_tier_price, get_product_by_sku
from storage import (
    BaseStorage,
    DuplicateIdempotencyError,
    generate_id,
    parse_bool,
    to_decimal,
    utc_now_iso,
)


INBOUND_MOVEMENT_TYPES: frozenset[str] = frozenset(
    {
        "OPENING_STOCK",
        "PURCHASE_IN",
        "ADJUSTMENT_IN",
        "BORROWED_IN",
        "EXCHANGE_RETURN_IN",
        "REVERSAL_IN",
    }
)

OUTBOUND_MOVEMENT_TYPES: frozenset[str] = frozenset(
    {
        "SALE_OUT",
        "ADJUSTMENT_OUT",
        "LENT_OUT",
        "EXCHANGE_RETURN_OUT",
        "REVERSAL_OUT",
    }
)

VALID_MOVEMENT_TYPES: frozenset[str] = INBOUND_MOVEMENT_TYPES | OUTBOUND_MOVEMENT_TYPES

OPENING_TEMPLATE_COLUMNS: tuple[str, ...] = (
    "stock_no",
    "category",
    "product_name",
    "flavor",
    "pack_size",
    "opening_qty",
    "min_threshold",
    "notes",
)


class InventoryError(ValueError):
    """Base domain error for inventory ledger operations."""


class InsufficientStockError(InventoryError):
    """Raised when an outbound stock movement would drive stock below zero."""


class ReversalError(InventoryError):
    """Raised when reversing a missing, voided, or already-reversed stock transaction."""


class OpeningStockImportError(InventoryError):
    """Raised when an opening stock CSV/Excel upload contains validation errors."""


def _parse_int_strict(value: Any, *, field_name: str, min_value: int | None = None) -> int:
    if isinstance(value, bool):
        raise InventoryError(f"{field_name} must be an integer, got boolean.")
    if isinstance(value, float):
        if not value.is_integer():
            raise InventoryError(f"{field_name} must be a whole integer, got {value!r}.")
        parsed = int(value)
    else:
        raw = str(value).strip()
        if not raw:
            raise InventoryError(f"Missing integer value for {field_name}.")
        try:
            parsed = int(raw)
        except ValueError as exc:
            raise InventoryError(f"Invalid integer for {field_name}: {value!r}.") from exc
    if min_value is not None and parsed < min_value:
        raise InventoryError(f"{field_name} must be >= {min_value}, got {parsed}.")
    return parsed


class InventoryService:
    """Domain service managing Stock_Ledger balances, movements, reversals, and imports."""

    TABLE_NAME = "Stock_Ledger"

    def __init__(self, storage: BaseStorage, catalog_service: CatalogService | None = None) -> None:
        self._storage = storage
        self._catalog = catalog_service or CatalogService(storage)

    def get_ledger_rows(self, *, stock_no: str | None = None) -> list[dict[str, str]]:
        """Return raw Stock_Ledger rows, optionally filtered by Stock No."""
        rows = self._storage.get_all_rows(self.TABLE_NAME)
        if stock_no is not None:
            sku = stock_no.strip()
            return [r for r in rows if r.get("stock_no", "").strip() == sku]
        return rows

    def get_stock_balances(self) -> dict[str, int]:
        """Compute Current Stock = Valid Stock In - Valid Stock Out for all 57 SKUs."""
        balances: dict[str, int] = {p.stock_no: 0 for p in CATALOG_PRODUCTS}
        for row in self._storage.get_all_rows(self.TABLE_NAME):
            if parse_bool(row.get("is_voided", "FALSE")):
                continue
            sku = row.get("stock_no", "").strip()
            if not sku:
                continue
            qty_str = row.get("qty_signed", "0").strip()
            qty = int(qty_str) if qty_str else 0
            balances[sku] = balances.get(sku, 0) + qty
        return balances

    def get_stock_balance(self, stock_no: str) -> int:
        """Return current integer stock for a single verified SKU."""
        product = get_product_by_sku(stock_no)
        return self.get_stock_balances().get(product.stock_no, 0)

    def record_movements(
        self,
        movements: Sequence[Mapping[str, Any]],
        *,
        owner_cost_tier: str = "50%",
    ) -> list[dict[str, str]]:
        """Validate and atomically record one or more stock ledger movements.

        Each movement dict requires:
        - stock_no (str): Official verified SKU
        - movement_type (str): Member of VALID_MOVEMENT_TYPES
        - qty (int > 0): Positive magnitude (sign is derived from movement_type)
        Optional keys:
        - txn_date (date | str, default today)
        - ref_type (str), ref_id (str), notes (str)
        - unit_cost_snapshot (Decimal | str | int; defaults to official owner_cost_tier price)
        - idempotency_key (str; auto-generated if omitted)
        """
        if not movements:
            return []

        current_balances = self.get_stock_balances()
        pending_deltas: dict[str, int] = defaultdict(int)
        prepared_rows: list[dict[str, Any]] = []
        now_iso = utc_now_iso()
        today_iso = date.today().isoformat()

        for idx, item in enumerate(movements, start=1):
            sku_raw = str(item.get("stock_no", "")).strip()
            product = get_product_by_sku(sku_raw)

            mtype = str(item.get("movement_type", "")).strip().upper()
            if mtype not in VALID_MOVEMENT_TYPES:
                raise InventoryError(
                    f"Row {idx}: invalid movement_type {mtype!r}; expected one of {sorted(VALID_MOVEMENT_TYPES)}."
                )

            qty_mag = _parse_int_strict(item.get("qty"), field_name=f"row {idx} qty", min_value=1)
            qty_signed = qty_mag if mtype in INBOUND_MOVEMENT_TYPES else -qty_mag
            pending_deltas[product.stock_no] += qty_signed

            raw_cost = item.get("unit_cost_snapshot")
            if raw_cost is None or str(raw_cost).strip() == "":
                unit_cost = get_official_tier_price(product.stock_no, owner_cost_tier)
            else:
                unit_cost = to_decimal(raw_cost, field_name="unit_cost_snapshot")
                if unit_cost < Decimal("0"):
                    raise InventoryError("unit_cost_snapshot cannot be negative.")

            raw_date = item.get("txn_date")
            txn_date_val = raw_date if raw_date else today_iso

            txn_id = str(item.get("txn_id") or generate_id("STK")).strip()
            idem_key = str(item.get("idempotency_key") or generate_id("IDEM-STK")).strip()

            prepared_rows.append(
                {
                    "txn_id": txn_id,
                    "idempotency_key": idem_key,
                    "txn_date": txn_date_val,
                    "created_at": now_iso,
                    "stock_no": product.stock_no,
                    "movement_type": mtype,
                    "qty_signed": qty_signed,
                    "ref_type": str(item.get("ref_type", "")).strip(),
                    "ref_id": str(item.get("ref_id", "")).strip(),
                    "unit_cost_snapshot": unit_cost,
                    "notes": str(item.get("notes", "")).strip(),
                    "is_voided": False,
                    "reversed_by_txn_id": "",
                }
            )

        # Strictly block unauthorized negative stock across cumulative batch deltas
        for sku, delta in pending_deltas.items():
            projected = current_balances.get(sku, 0) + delta
            if projected < 0:
                raise InsufficientStockError(
                    f"Insufficient stock for {sku}: available {current_balances.get(sku, 0)}, "
                    f"requested net change {delta} (projected {projected})."
                )

        return self._storage.append_rows(self.TABLE_NAME, prepared_rows, enforce_idempotency=True)

    def record_movement(
        self,
        *,
        stock_no: str,
        movement_type: str,
        qty: int,
        txn_date: date | str | None = None,
        ref_type: str = "",
        ref_id: str = "",
        unit_cost_snapshot: Decimal | str | int | None = None,
        notes: str = "",
        idempotency_key: str | None = None,
        owner_cost_tier: str = "50%",
    ) -> dict[str, str]:
        """Record a single validated stock ledger movement."""
        rows = self.record_movements(
            [
                {
                    "stock_no": stock_no,
                    "movement_type": movement_type,
                    "qty": qty,
                    "txn_date": txn_date,
                    "ref_type": ref_type,
                    "ref_id": ref_id,
                    "unit_cost_snapshot": unit_cost_snapshot,
                    "notes": notes,
                    "idempotency_key": idempotency_key,
                }
            ],
            owner_cost_tier=owner_cost_tier,
        )
        return rows[0]

    def reverse_movement(
        self,
        original_txn_id: str,
        *,
        reason: str = "",
        txn_date: date | str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, str]:
        """Append a linked compensating reversal entry without hard-deleting history."""
        target_id = original_txn_id.strip()
        rows = self._storage.get_all_rows(self.TABLE_NAME)
        original = next((r for r in rows if r.get("txn_id") == target_id), None)
        if original is None:
            raise ReversalError(f"Stock transaction not found: {target_id!r}")
        if parse_bool(original.get("is_voided", "FALSE")):
            raise ReversalError(f"Stock transaction {target_id!r} is already voided.")
        if original.get("reversed_by_txn_id", "").strip():
            raise ReversalError(
                f"Stock transaction {target_id!r} was already reversed by "
                f"{original['reversed_by_txn_id']!r}."
            )

        orig_qty = int(original["qty_signed"])
        if orig_qty == 0:
            raise ReversalError(f"Stock transaction {target_id!r} has zero quantity.")

        rev_type = "REVERSAL_OUT" if orig_qty > 0 else "REVERSAL_IN"
        rev_mag = abs(orig_qty)
        rev_idem = idempotency_key or f"reverse:{target_id}"
        rev_notes = f"Reversal of {target_id}" + (f" — {reason.strip()}" if reason.strip() else "")

        reversal_row = self.record_movement(
            stock_no=original["stock_no"],
            movement_type=rev_type,
            qty=rev_mag,
            txn_date=txn_date or date.today().isoformat(),
            ref_type="REVERSAL",
            ref_id=target_id,
            unit_cost_snapshot=original.get("unit_cost_snapshot") or Decimal("0"),
            notes=rev_notes,
            idempotency_key=rev_idem,
        )

        self._storage.update_row_by_key(
            self.TABLE_NAME,
            "txn_id",
            target_id,
            {"reversed_by_txn_id": reversal_row["txn_id"]},
        )
        return reversal_row

    def get_stock_summary(self, *, owner_cost_tier: str = "50%") -> list[dict[str, Any]]:
        """Return full 57-SKU stock summary with low-stock flags and Owner Cost + MRP valuation."""
        balances = self.get_stock_balances()
        thresholds = self._catalog.get_thresholds_map()
        summary: list[dict[str, Any]] = []

        for p in CATALOG_PRODUCTS:
            qty = balances.get(p.stock_no, 0)
            threshold = thresholds.get(p.stock_no, DEFAULT_MIN_THRESHOLD)
            alerts_disabled = threshold == 0
            is_low_stock = (not alerts_disabled) and (qty <= threshold)
            owner_cost = p.price_for_tier(owner_cost_tier)
            summary.append(
                {
                    "stock_no": p.stock_no,
                    "category": p.category,
                    "base_product": p.base_product,
                    "product_name": p.product_name,
                    "flavor": p.flavor,
                    "pack_size": p.pack_size,
                    "current_stock": qty,
                    "min_threshold": threshold,
                    "alerts_disabled": alerts_disabled,
                    "is_low_stock": is_low_stock,
                    "owner_unit_cost": owner_cost,
                    "mrp": p.mrp,
                    "stock_value_owner_cost": owner_cost * qty,
                    "stock_value_mrp": p.mrp * qty,
                }
            )
        return summary

    def get_low_stock_items(self, *, owner_cost_tier: str = "50%") -> list[dict[str, Any]]:
        """Return only tracked SKUs (min_threshold > 0) where current_stock <= min_threshold."""
        return [
            item
            for item in self.get_stock_summary(owner_cost_tier=owner_cost_tier)
            if item["is_low_stock"]
        ]

    # -----------------------------------------------------------------------
    # 57-SKU Opening Stock Excel / CSV Template & Bulk Import
    # -----------------------------------------------------------------------

    def generate_opening_stock_template_csv(
        self,
        *,
        default_min_threshold: int = DEFAULT_MIN_THRESHOLD,
    ) -> bytes:
        """Generate pre-filled 57-SKU Opening Stock CSV template."""
        thresholds = self._catalog.get_thresholds_map()
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(OPENING_TEMPLATE_COLUMNS)
        for p in CATALOG_PRODUCTS:
            writer.writerow(
                [
                    p.stock_no,
                    p.category,
                    p.product_name,
                    p.flavor,
                    p.pack_size,
                    0,
                    thresholds.get(p.stock_no, default_min_threshold),
                    "",
                ]
            )
        return buf.getvalue().encode("utf-8-sig")

    def generate_opening_stock_template_xlsx(
        self,
        *,
        default_min_threshold: int = DEFAULT_MIN_THRESHOLD,
    ) -> bytes:
        """Generate pre-filled 57-SKU Opening Stock Excel (.xlsx) template."""
        thresholds = self._catalog.get_thresholds_map()
        wb = Workbook()
        ws = wb.active
        ws.title = "Opening_Stock"
        ws.append(list(OPENING_TEMPLATE_COLUMNS))
        for p in CATALOG_PRODUCTS:
            ws.append(
                [
                    p.stock_no,
                    p.category,
                    p.product_name,
                    p.flavor,
                    p.pack_size,
                    0,
                    thresholds.get(p.stock_no, default_min_threshold),
                    "",
                ]
            )
        out = io.BytesIO()
        wb.save(out)
        return out.getvalue()

    @staticmethod
    def parse_opening_stock_file(
        file_bytes: bytes,
        filename: str,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """Parse and validate an uploaded Opening Stock CSV or Excel (.xlsx) file.

        Returns (valid_rows, errors). If errors is non-empty, callers should surface them
        and refuse import until fixed.
        """
        lower_name = filename.strip().lower()
        raw_rows: list[tuple[int, dict[str, Any]]] = []

        if lower_name.endswith(".csv"):
            text = file_bytes.decode("utf-8-sig")
            reader = csv.DictReader(io.StringIO(text))
            if not reader.fieldnames:
                return [], ["Uploaded CSV file is empty or missing a header row."]
            headers = {h.strip().lower() for h in reader.fieldnames if h}
            if "stock_no" not in headers or "opening_qty" not in headers:
                return [], ["CSV must contain at least 'stock_no' and 'opening_qty' columns."]
            for row_num, row in enumerate(reader, start=2):
                normalized = {(k or "").strip().lower(): v for k, v in row.items()}
                raw_rows.append((row_num, normalized))
        elif lower_name.endswith(".xlsx"):
            wb = load_workbook(io.BytesIO(file_bytes), data_only=True)
            ws = wb.active
            iter_rows = list(ws.iter_rows(values_only=True))
            if not iter_rows:
                return [], ["Uploaded Excel workbook is empty."]
            header_cells = [str(c).strip().lower() if c is not None else "" for c in iter_rows[0]]
            if "stock_no" not in header_cells or "opening_qty" not in header_cells:
                return [], ["Excel sheet must contain at least 'stock_no' and 'opening_qty' columns."]
            for row_num, values in enumerate(iter_rows[1:], start=2):
                if not any(v is not None and str(v).strip() != "" for v in values):
                    continue
                row_map = {
                    header_cells[i]: (values[i] if i < len(values) else None)
                    for i in range(len(header_cells))
                    if header_cells[i]
                }
                raw_rows.append((row_num, row_map))
        else:
            return [], [f"Unsupported file format {filename!r}; please upload .xlsx or .csv."]

        valid_rows: list[dict[str, Any]] = []
        errors: list[str] = []
        seen_skus: set[str] = set()

        for row_num, row in raw_rows:
            sku = str(row.get("stock_no") or "").strip()
            if not sku:
                errors.append(f"Row {row_num}: missing stock_no.")
                continue
            if sku not in CATALOG_BY_SKU:
                errors.append(f"Row {row_num}: unknown or excluded stock_no '{sku}'.")
                continue
            if sku in seen_skus:
                errors.append(f"Row {row_num}: duplicate stock_no '{sku}' in upload.")
                continue
            seen_skus.add(sku)

            qty_raw = row.get("opening_qty")
            if qty_raw is None or str(qty_raw).strip() == "":
                qty_val = 0
            else:
                try:
                    qty_val = _parse_int_strict(qty_raw, field_name="opening_qty", min_value=0)
                except InventoryError as exc:
                    errors.append(f"Row {row_num} ({sku}): {exc}")
                    continue

            thresh_raw = row.get("min_threshold")
            thresh_val: int | None = None
            if thresh_raw is not None and str(thresh_raw).strip() != "":
                try:
                    thresh_val = _parse_int_strict(thresh_raw, field_name="min_threshold", min_value=0)
                except InventoryError as exc:
                    errors.append(f"Row {row_num} ({sku}): {exc}")
                    continue

            notes_val = str(row.get("notes") or "").strip()
            valid_rows.append(
                {
                    "stock_no": sku,
                    "opening_qty": qty_val,
                    "min_threshold": thresh_val,
                    "notes": notes_val,
                }
            )

        return valid_rows, errors

    def import_opening_stock_rows(
        self,
        valid_rows: Sequence[Mapping[str, Any]],
        *,
        import_batch_id: str,
        txn_date: date | str | None = None,
        owner_cost_tier: str = "50%",
    ) -> dict[str, int]:
        """Atomically import validated opening stock rows with batch idempotency.

        Only rows with opening_qty > 0 append OPENING_STOCK ledger entries.
        Optional min_threshold values update Products_Master cleanly.
        """
        batch = import_batch_id.strip()
        if not batch:
            raise OpeningStockImportError("import_batch_id must be non-empty.")

        self._catalog.seed_missing_products()
        movements: list[dict[str, Any]] = []
        threshold_updates: list[tuple[str, int]] = []

        for row in valid_rows:
            sku = str(row["stock_no"]).strip()
            qty = _parse_int_strict(row["opening_qty"], field_name="opening_qty", min_value=0)
            if qty > 0:
                movements.append(
                    {
                        "stock_no": sku,
                        "movement_type": "OPENING_STOCK",
                        "qty": qty,
                        "txn_date": txn_date or date.today().isoformat(),
                        "ref_type": "OPENING_IMPORT",
                        "ref_id": batch,
                        "notes": str(row.get("notes") or "Opening stock import").strip(),
                        "idempotency_key": f"opening-import:{batch}:{sku}",
                    }
                )
            if row.get("min_threshold") is not None:
                thresh = _parse_int_strict(row["min_threshold"], field_name="min_threshold", min_value=0)
                threshold_updates.append((sku, thresh))

        # Record stock movements first (raises DuplicateIdempotencyError if batch already imported)
        try:
            inserted = self.record_movements(movements, owner_cost_tier=owner_cost_tier)
        except DuplicateIdempotencyError:
            raise

        current_thresholds = self._catalog.get_thresholds_map()
        thresholds_changed = 0
        for sku, new_thresh in threshold_updates:
            if current_thresholds.get(sku) != new_thresh:
                self._catalog.update_min_threshold(sku, new_thresh)
                thresholds_changed += 1

        return {
            "stock_rows_imported": len(inserted),
            "thresholds_updated": thresholds_changed,
        }
