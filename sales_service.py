"""Clients, multi-item billing, immutable snapshots, and initial payment service (F05-T01).

Design invariants (see ARCHITECTURE.md & AGENTS.md):
- Exact Decimal arithmetic everywhere (float inputs rejected via storage.to_decimal).
- Immutable historical price/cost snapshots written to Sales_Invoices at sale time.
- Gross Profit = Quantity * (Selling Unit Price - Owner Unit Cost).
- Atomic cumulative negative-stock blocking across repeated SKUs in one invoice.
- Initial payment validated against invoice total (no silent overpayment).
- No hard deletes: invoice reversals append linked Stock_Ledger reversals, void linked
  Payments_Ledger entries, and mark invoice lines REVERSED.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Any, Mapping, Sequence

from catalog_data import CUSTOMER_DISCOUNT_TIERS
from catalog_service import get_product_by_sku
from inventory_service import InsufficientStockError, InventoryService, _parse_int_strict
from settings_service import SettingsService
from storage import (
    BaseStorage,
    DuplicateIdempotencyError,
    generate_id,
    parse_bool,
    to_decimal,
    utc_now_iso,
)


VALID_PAYMENT_MODES: tuple[str, ...] = ("Cash", "UPI", "Bank Transfer", "Card", "Other")
INVOICE_STATUSES: tuple[str, ...] = ("UNPAID", "PARTIAL", "PAID", "REVERSED")


class SalesError(ValueError):
    """Base domain error for client and sales operations."""


class ClientNotFoundError(SalesError):
    """Raised when a referenced client_id does not exist."""


class InvoiceNotFoundError(SalesError):
    """Raised when a referenced invoice_id does not exist."""


class OverpaymentError(SalesError):
    """Raised when a payment exceeds the invoice total or remaining balance."""


class InvoiceReversalError(SalesError):
    """Raised when reversing a missing or already-reversed invoice."""


def _compute_payment_status(total: Decimal, paid: Decimal) -> str:
    if total <= Decimal("0"):
        return "PAID"
    if paid >= total:
        return "PAID"
    if paid > Decimal("0"):
        return "PARTIAL"
    return "UNPAID"


def _normalize_date_str(value: date | str | None, *, default_value: str) -> str:
    if value is None:
        return default_value
    if isinstance(value, date):
        return value.isoformat()
    raw = str(value).strip()
    return raw if raw else default_value


class SalesService:
    """Domain service managing Clients, Sales_Invoices, and initial sale payments."""

    CLIENTS_TABLE = "Clients"
    INVOICES_TABLE = "Sales_Invoices"
    PAYMENTS_TABLE = "Payments_Ledger"

    def __init__(
        self,
        storage: BaseStorage,
        inventory_service: InventoryService | None = None,
        settings_service: SettingsService | None = None,
    ) -> None:
        self._storage = storage
        self._inventory = inventory_service or InventoryService(storage)
        self._settings = settings_service or SettingsService(storage)

    # ------------------------------------------------------------------
    # Client Directory CRUD
    # ------------------------------------------------------------------

    def list_clients(self, *, search_query: str = "") -> list[dict[str, str]]:
        """Return all clients, optionally filtered by name, phone, or ID."""
        rows = self._storage.get_all_rows(self.CLIENTS_TABLE)
        query = search_query.strip().lower()
        if not query:
            return sorted(rows, key=lambda r: r.get("name", "").lower())
        filtered = [
            r
            for r in rows
            if query in r.get("name", "").lower()
            or query in r.get("phone", "").lower()
            or query in r.get("client_id", "").lower()
        ]
        return sorted(filtered, key=lambda r: r.get("name", "").lower())

    def get_client(self, client_id: str) -> dict[str, str]:
        """Return a single client record by client_id."""
        target = client_id.strip()
        for row in self._storage.get_all_rows(self.CLIENTS_TABLE):
            if row.get("client_id") == target:
                return row
        raise ClientNotFoundError(f"Client not found: {client_id!r}")

    def create_client(
        self,
        *,
        name: str,
        phone: str = "",
        default_discount_tier: str = "MRP (0%)",
        notes: str = "",
        client_id: str | None = None,
    ) -> dict[str, str]:
        """Create and persist a new client in the Clients table."""
        clean_name = name.strip()
        if not clean_name:
            raise SalesError("Client name cannot be empty.")

        tier = default_discount_tier.strip()
        if tier not in CUSTOMER_DISCOUNT_TIERS:
            raise SalesError(
                f"Invalid default_discount_tier {tier!r}; must be one of {CUSTOMER_DISCOUNT_TIERS}."
            )

        new_id = (client_id or generate_id("CLI")).strip()
        row = {
            "client_id": new_id,
            "name": clean_name,
            "phone": phone.strip(),
            "default_discount_tier": tier,
            "created_at": utc_now_iso(),
            "notes": notes.strip(),
        }
        return self._storage.append_row(self.CLIENTS_TABLE, row, enforce_idempotency=False)

    def update_client(
        self,
        client_id: str,
        *,
        name: str | None = None,
        phone: str | None = None,
        default_discount_tier: str | None = None,
        notes: str | None = None,
    ) -> dict[str, str]:
        """Update editable fields for an existing client."""
        _ = self.get_client(client_id)
        updates: dict[str, str] = {}

        if name is not None:
            clean_name = name.strip()
            if not clean_name:
                raise SalesError("Client name cannot be empty.")
            updates["name"] = clean_name

        if phone is not None:
            updates["phone"] = phone.strip()

        if default_discount_tier is not None:
            tier = default_discount_tier.strip()
            if tier not in CUSTOMER_DISCOUNT_TIERS:
                raise SalesError(
                    f"Invalid default_discount_tier {tier!r}; must be one of {CUSTOMER_DISCOUNT_TIERS}."
                )
            updates["default_discount_tier"] = tier

        if notes is not None:
            updates["notes"] = notes.strip()

        if not updates:
            return self.get_client(client_id)

        return self._storage.update_row_by_key(
            self.CLIENTS_TABLE,
            "client_id",
            client_id.strip(),
            updates,
        )

    # ------------------------------------------------------------------
    # Multi-Item Invoice Creation & Initial Payment
    # ------------------------------------------------------------------

    def create_invoice(
        self,
        *,
        client_id: str,
        items: Sequence[Mapping[str, Any]],
        customer_discount_tier: str,
        sale_date: date | str | None = None,
        initial_paid_amount: Decimal | str | int = Decimal("0"),
        payment_mode: str = "Cash",
        payment_date: date | str | None = None,
        follow_up_date: date | str | None = None,
        notes: str = "",
        owner_cost_tier: str | None = None,
        invoice_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Create a multi-item invoice, deduct stock atomically, and record initial payment.

        Each item mapping requires:
        - stock_no (str): Official verified SKU
        - qty (int >= 1): Quantity sold
        Optional key:
        - selling_unit_price (Decimal | str | int): Custom unit selling price override
        """
        if not items:
            raise SalesError("Invoice must contain at least one line item.")

        client = self.get_client(client_id)
        tier = customer_discount_tier.strip()
        if tier not in CUSTOMER_DISCOUNT_TIERS:
            raise SalesError(
                f"Invalid customer_discount_tier {tier!r}; must be one of {CUSTOMER_DISCOUNT_TIERS}."
            )

        effective_owner_tier = (
            owner_cost_tier.strip() if owner_cost_tier else self._settings.get_owner_cost_tier()
        )
        mode = payment_mode.strip() or "Cash"
        if mode not in VALID_PAYMENT_MODES:
            raise SalesError(f"Invalid payment_mode {mode!r}; must be one of {VALID_PAYMENT_MODES}.")

        today_iso = date.today().isoformat()
        sale_date_str = _normalize_date_str(sale_date, default_value=today_iso)
        pay_date_str = _normalize_date_str(payment_date, default_value=sale_date_str)
        follow_up_str = _normalize_date_str(follow_up_date, default_value="")

        paid_dec = to_decimal(initial_paid_amount, field_name="initial_paid_amount")
        if paid_dec < Decimal("0"):
            raise SalesError("initial_paid_amount cannot be negative.")

        inv_id = (invoice_id or generate_id("INV")).strip()
        base_idem = (idempotency_key or generate_id("IDEM-INV")).strip()
        now_iso = utc_now_iso()

        # Check idempotency key prefix against existing Sales_Invoices rows
        existing_inv_keys = {
            r.get("idempotency_key", "").strip()
            for r in self._storage.get_all_rows(self.INVOICES_TABLE)
        }
        first_line_idem = f"{base_idem}:line:1"
        if first_line_idem in existing_inv_keys:
            raise DuplicateIdempotencyError(
                f"Invoice with idempotency_key {base_idem!r} has already been recorded."
            )

        # Phase 1: Validate all lines and compute immutable snapshots + cumulative SKU qty
        prepared_lines: list[dict[str, Any]] = []
        stock_movements: list[dict[str, Any]] = []
        cumulative_qty_by_sku: dict[str, int] = defaultdict(int)
        invoice_total = Decimal("0")
        invoice_cost = Decimal("0")
        invoice_profit = Decimal("0")

        for idx, item in enumerate(items, start=1):
            sku_raw = str(item.get("stock_no", "")).strip()
            product = get_product_by_sku(sku_raw)
            qty = _parse_int_strict(item.get("qty"), field_name=f"line {idx} qty", min_value=1)
            cumulative_qty_by_sku[product.stock_no] += qty

            mrp_snap = product.mrp
            official_tier_price = product.price_for_tier(tier)
            owner_unit_cost = product.price_for_tier(effective_owner_tier)

            raw_override = item.get("selling_unit_price")
            if raw_override is None or str(raw_override).strip() == "":
                selling_price = official_tier_price
            else:
                selling_price = to_decimal(
                    raw_override, field_name=f"line {idx} selling_unit_price"
                )
                if selling_price < Decimal("0"):
                    raise SalesError(f"Line {idx}: selling_unit_price cannot be negative.")

            line_total = selling_price * qty
            line_cost = owner_unit_cost * qty
            line_profit = line_total - line_cost

            invoice_total += line_total
            invoice_cost += line_cost
            invoice_profit += line_profit

            prepared_lines.append(
                {
                    "invoice_id": inv_id,
                    "line_id": generate_id("LN"),
                    "idempotency_key": f"{base_idem}:line:{idx}",
                    "sale_date": sale_date_str,
                    "client_id": client["client_id"],
                    "client_name": client["name"],
                    "customer_discount_tier": tier,
                    "stock_no": product.stock_no,
                    "qty": qty,
                    "mrp_snapshot": mrp_snap,
                    "official_tier_price_snapshot": official_tier_price,
                    "selling_unit_price": selling_price,
                    "owner_cost_tier_snapshot": effective_owner_tier,
                    "owner_unit_cost_snapshot": owner_unit_cost,
                    "line_total": line_total,
                    "line_cost": line_cost,
                    "line_gross_profit": line_profit,
                    "follow_up_date": "",  # populated once status is computed
                    "status": "",
                    "created_at": now_iso,
                }
            )

            stock_movements.append(
                {
                    "stock_no": product.stock_no,
                    "movement_type": "SALE_OUT",
                    "qty": qty,
                    "txn_date": sale_date_str,
                    "ref_type": "SALE_INVOICE",
                    "ref_id": inv_id,
                    "unit_cost_snapshot": owner_unit_cost,
                    "notes": f"Sale {inv_id} to {client['name']}",
                    "idempotency_key": f"{base_idem}:stk:{idx}",
                }
            )

        # Phase 2: Validate overpayment BEFORE mutating stock or ledger tables
        if paid_dec > invoice_total:
            raise OverpaymentError(
                f"Initial payment ₹{paid_dec} exceeds invoice total ₹{invoice_total}."
            )

        # Phase 3: Validate cumulative stock availability BEFORE mutating anything
        balances = self._inventory.get_stock_balances()
        for sku, needed in cumulative_qty_by_sku.items():
            available = balances.get(sku, 0)
            if needed > available:
                raise InsufficientStockError(
                    f"Insufficient stock for {sku}: available {available}, requested {needed}."
                )

        status = _compute_payment_status(invoice_total, paid_dec)
        balance_due = invoice_total - paid_dec
        effective_follow_up = follow_up_str if balance_due > Decimal("0") else ""

        for line in prepared_lines:
            line["status"] = status
            line["follow_up_date"] = effective_follow_up

        # Phase 4: Persist stock deduction, invoice lines, and optional initial payment
        recorded_movements = self._inventory.record_movements(
            stock_movements,
            owner_cost_tier=effective_owner_tier,
        )
        saved_lines = self._storage.append_rows(
            self.INVOICES_TABLE,
            prepared_lines,
            enforce_idempotency=True,
        )

        saved_payment: dict[str, str] | None = None
        if paid_dec > Decimal("0"):
            payment_row = {
                "payment_id": generate_id("PAY"),
                "idempotency_key": f"{base_idem}:pay:init",
                "entry_type": "INITIAL_PAYMENT",
                "invoice_id": inv_id,
                "client_id": client["client_id"],
                "client_name": client["name"],
                "due_amount": balance_due,
                "paid_amount": paid_dec,
                "payment_date": pay_date_str,
                "follow_up_date": effective_follow_up,
                "payment_mode": mode,
                "notes": notes.strip() or f"Initial payment for {inv_id}",
                "is_voided": False,
                "created_at": now_iso,
            }
            saved_payment = self._storage.append_row(
                self.PAYMENTS_TABLE,
                payment_row,
                enforce_idempotency=True,
            )

        return {
            "invoice_id": inv_id,
            "sale_date": sale_date_str,
            "client_id": client["client_id"],
            "client_name": client["name"],
            "customer_discount_tier": tier,
            "owner_cost_tier": effective_owner_tier,
            "total_amount": invoice_total,
            "total_cost": invoice_cost,
            "total_gross_profit": invoice_profit,
            "total_paid": paid_dec,
            "balance_due": balance_due,
            "follow_up_date": effective_follow_up,
            "status": status,
            "lines": saved_lines,
            "stock_movements": recorded_movements,
            "initial_payment": saved_payment,
        }

    # ------------------------------------------------------------------
    # Invoice Queries & Aggregation
    # ------------------------------------------------------------------

    def _payments_by_invoice(self) -> dict[str, list[dict[str, str]]]:
        grouped: dict[str, list[dict[str, str]]] = defaultdict(list)
        for row in self._storage.get_all_rows(self.PAYMENTS_TABLE):
            inv_id = row.get("invoice_id", "").strip()
            if inv_id:
                grouped[inv_id].append(row)
        return grouped

    def list_invoices(
        self,
        *,
        client_id: str | None = None,
        status: str | None = None,
        include_reversed: bool = True,
    ) -> list[dict[str, Any]]:
        """Return aggregated invoice headers with live paid/balance totals."""
        raw_lines = self._storage.get_all_rows(self.INVOICES_TABLE)
        grouped_lines: dict[str, list[dict[str, str]]] = defaultdict(list)
        for line in raw_lines:
            inv_id = line.get("invoice_id", "").strip()
            if inv_id:
                grouped_lines[inv_id].append(line)

        payments_map = self._payments_by_invoice()
        summaries: list[dict[str, Any]] = []

        for inv_id, lines in grouped_lines.items():
            head = lines[0]
            if client_id and head.get("client_id") != client_id.strip():
                continue

            is_reversed = any(l.get("status") == "REVERSED" for l in lines)
            if is_reversed and not include_reversed:
                continue

            total_amount = sum(
                (to_decimal(l["line_total"], field_name="line_total") for l in lines),
                Decimal("0"),
            )
            total_cost = sum(
                (to_decimal(l["line_cost"], field_name="line_cost") for l in lines),
                Decimal("0"),
            )
            total_profit = sum(
                (
                    to_decimal(l["line_gross_profit"], field_name="line_gross_profit")
                    for l in lines
                ),
                Decimal("0"),
            )
            total_units = sum(int(l.get("qty", "0") or 0) for l in lines)

            inv_payments = payments_map.get(inv_id, [])
            valid_payments = [p for p in inv_payments if not parse_bool(p.get("is_voided", "FALSE"))]
            total_paid = sum(
                (to_decimal(p["paid_amount"], field_name="paid_amount") for p in valid_payments),
                Decimal("0"),
            )

            if is_reversed:
                inv_status = "REVERSED"
                balance_due = Decimal("0")
            else:
                inv_status = _compute_payment_status(total_amount, total_paid)
                balance_due = max(Decimal("0"), total_amount - total_paid)

            if status and status != "All" and inv_status != status:
                continue

            summaries.append(
                {
                    "invoice_id": inv_id,
                    "sale_date": head.get("sale_date", ""),
                    "client_id": head.get("client_id", ""),
                    "client_name": head.get("client_name", ""),
                    "customer_discount_tier": head.get("customer_discount_tier", ""),
                    "owner_cost_tier": head.get("owner_cost_tier_snapshot", ""),
                    "line_count": len(lines),
                    "total_units": total_units,
                    "total_amount": total_amount,
                    "total_cost": total_cost,
                    "total_gross_profit": total_profit,
                    "total_paid": total_paid,
                    "balance_due": balance_due,
                    "follow_up_date": head.get("follow_up_date", "") if not is_reversed else "",
                    "status": inv_status,
                    "lines": lines,
                    "payments": inv_payments,
                }
            )

        return sorted(
            summaries,
            key=lambda s: (s["sale_date"], s["invoice_id"]),
            reverse=True,
        )

    def get_invoice(self, invoice_id: str) -> dict[str, Any]:
        """Return full invoice summary (including lines and payments) by invoice_id."""
        target = invoice_id.strip()
        for inv in self.list_invoices(include_reversed=True):
            if inv["invoice_id"] == target:
                return inv
        raise InvoiceNotFoundError(f"Invoice not found: {invoice_id!r}")

    # ------------------------------------------------------------------
    # Linked Reversal (No Hard Deletes)
    # ------------------------------------------------------------------

    def reverse_invoice(
        self,
        invoice_id: str,
        *,
        reason: str = "",
        txn_date: date | str | None = None,
    ) -> dict[str, Any]:
        """Reverse an invoice safely without hard-deleting any historical record."""
        target = invoice_id.strip()
        inv = self.get_invoice(target)
        if inv["status"] == "REVERSED":
            raise InvoiceReversalError(f"Invoice {target!r} is already reversed.")

        rev_date = _normalize_date_str(txn_date, default_value=date.today().isoformat())
        rev_reason = reason.strip() or f"Invoice {target} reversed"

        # 1. Reverse all non-reversed Stock_Ledger movements created by this invoice
        stock_reversals: list[dict[str, str]] = []
        for row in self._storage.get_all_rows("Stock_Ledger"):
            if (
                row.get("ref_type") == "SALE_INVOICE"
                and row.get("ref_id") == target
                and not parse_bool(row.get("is_voided", "FALSE"))
                and not row.get("reversed_by_txn_id", "").strip()
            ):
                rev_row = self._inventory.reverse_movement(
                    row["txn_id"],
                    reason=rev_reason,
                    txn_date=rev_date,
                )
                stock_reversals.append(rev_row)

        # 2. Void linked Payments_Ledger rows (audit history preserved)
        voided_payment_ids: list[str] = []
        for p in inv["payments"]:
            if not parse_bool(p.get("is_voided", "FALSE")):
                existing_note = p.get("notes", "").strip()
                new_note = f"{existing_note} | VOIDED: {rev_reason}" if existing_note else f"VOIDED: {rev_reason}"
                self._storage.update_row_by_key(
                    self.PAYMENTS_TABLE,
                    "payment_id",
                    p["payment_id"],
                    {"is_voided": "TRUE", "notes": new_note},
                )
                voided_payment_ids.append(p["payment_id"])

        # 3. Mark every Sales_Invoices line as REVERSED (preserving snapshots)
        for line in inv["lines"]:
            self._storage.update_row_by_key(
                self.INVOICES_TABLE,
                "line_id",
                line["line_id"],
                {"status": "REVERSED", "follow_up_date": ""},
            )

        return {
            "invoice_id": target,
            "status": "REVERSED",
            "stock_reversals": stock_reversals,
            "voided_payment_ids": voided_payment_ids,
        }
