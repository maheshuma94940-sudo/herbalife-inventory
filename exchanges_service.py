"""Inter-team borrowed/lent stock exchange & settlement service (F07-T01).

Design invariants (see ARCHITECTURE.md & AGENTS.md):
- BORROWED_IN adds stock (+qty via Stock_Ledger 'BORROWED_IN').
- LENT_OUT deducts stock (-qty via Stock_Ledger 'LENT_OUT', strictly blocked if insufficient).
- STOCK_REPLACEMENT settlement reverses physical stock ('EXCHANGE_RETURN_OUT' / 'EXCHANGE_RETURN_IN').
- CASH_PAYMENT settlement closes the obligation with ZERO stock movement.
- Double-settlement is strictly prevented (status transitions PENDING -> SETTLED once).
- Exact Decimal arithmetic everywhere (float inputs rejected via storage.to_decimal).
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from catalog_service import get_official_tier_price, get_product_by_sku
from inventory_service import InventoryService, _parse_int_strict
from settings_service import SettingsService
from storage import (
    BaseStorage,
    DuplicateIdempotencyError,
    generate_id,
    to_decimal,
    utc_now_iso,
)


VALID_DIRECTIONS: tuple[str, ...] = ("BORROWED_IN", "LENT_OUT")
VALID_SETTLEMENT_MODES: tuple[str, ...] = ("STOCK_REPLACEMENT", "CASH_PAYMENT")
EXCHANGE_STATUSES: tuple[str, ...] = ("PENDING", "SETTLED")


class ExchangeError(ValueError):
    """Base domain error for inter-team stock exchange operations."""


class ExchangeNotFoundError(ExchangeError):
    """Raised when a referenced exchange_id does not exist."""


class AlreadySettledError(ExchangeError):
    """Raised when attempting to settle or modify an already-settled exchange."""


def _normalize_date(value: date | str | None, *, default_value: str) -> str:
    if value is None:
        return default_value
    if isinstance(value, date):
        return value.isoformat()
    raw = str(value).strip()
    if not raw:
        return default_value
    try:
        return date.fromisoformat(raw).isoformat()
    except ValueError as exc:
        raise ExchangeError(f"Invalid date {raw!r}; expected YYYY-MM-DD.") from exc


def _validate_optional_date(value: date | str | None, *, field_name: str = "return_follow_up_date") -> str:
    if value is None:
        return ""
    if isinstance(value, date):
        return value.isoformat()
    raw = str(value).strip()
    if not raw:
        return ""
    try:
        return date.fromisoformat(raw).isoformat()
    except ValueError as exc:
        raise ExchangeError(f"Invalid {field_name} {raw!r}; expected YYYY-MM-DD.") from exc


class ExchangesService:
    """Domain service managing Team_Exchanges and linked Stock_Ledger movements."""

    TABLE_NAME = "Team_Exchanges"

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
    # Record New Inter-Team Exchange
    # ------------------------------------------------------------------

    def record_exchange(
        self,
        *,
        direction: str,
        team_or_person_name: str,
        stock_no: str,
        qty: int,
        phone: str = "",
        settlement_mode: str = "STOCK_REPLACEMENT",
        expected_unit_value: Decimal | str | int | None = None,
        exchange_date: date | str | None = None,
        return_follow_up_date: date | str | None = None,
        owner_cost_tier: str | None = None,
        exchange_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Record a BORROWED_IN (+stock) or LENT_OUT (-stock) exchange atomically."""
        clean_dir = direction.strip().upper()
        if clean_dir not in VALID_DIRECTIONS:
            raise ExchangeError(f"Invalid direction {direction!r}; must be one of {VALID_DIRECTIONS}.")

        clean_party = team_or_person_name.strip()
        if not clean_party:
            raise ExchangeError("team_or_person_name cannot be empty.")

        clean_mode = settlement_mode.strip().upper()
        if clean_mode not in VALID_SETTLEMENT_MODES:
            raise ExchangeError(
                f"Invalid settlement_mode {settlement_mode!r}; must be one of {VALID_SETTLEMENT_MODES}."
            )

        product = get_product_by_sku(stock_no)
        qty_int = _parse_int_strict(qty, field_name="qty", min_value=1)

        effective_tier = (
            owner_cost_tier.strip() if owner_cost_tier else self._settings.get_owner_cost_tier()
        )
        if expected_unit_value is None or str(expected_unit_value).strip() == "":
            unit_val = get_official_tier_price(product.stock_no, effective_tier)
        else:
            unit_val = to_decimal(expected_unit_value, field_name="expected_unit_value")
            if unit_val < Decimal("0"):
                raise ExchangeError("expected_unit_value cannot be negative.")
        total_val = unit_val * qty_int

        ex_date_str = _normalize_date(exchange_date, default_value=date.today().isoformat())
        fup_str = _validate_optional_date(return_follow_up_date, field_name="return_follow_up_date")

        ex_id = (exchange_id or generate_id("EXG")).strip()
        base_idem = (idempotency_key or generate_id("IDEM-EXG")).strip()
        now_iso = utc_now_iso()

        # Pre-check idempotency key before recording stock movement
        existing_keys = {
            r.get("idempotency_key", "").strip()
            for r in self._storage.get_all_rows(self.TABLE_NAME)
        }
        if base_idem in existing_keys:
            raise DuplicateIdempotencyError(
                f"Exchange with idempotency_key {base_idem!r} already exists."
            )

        # Record linked Stock_Ledger movement (LENT_OUT blocks negative stock automatically)
        stk_row = self._inventory.record_movement(
            stock_no=product.stock_no,
            movement_type=clean_dir,
            qty=qty_int,
            txn_date=ex_date_str,
            ref_type="TEAM_EXCHANGE",
            ref_id=ex_id,
            unit_cost_snapshot=unit_val,
            notes=f"{clean_dir} with {clean_party} ({ex_id})",
            idempotency_key=f"{base_idem}:stk",
            owner_cost_tier=effective_tier,
        )

        row = {
            "exchange_id": ex_id,
            "idempotency_key": base_idem,
            "exchange_date": ex_date_str,
            "direction": clean_dir,
            "team_or_person_name": clean_party,
            "phone": phone.strip(),
            "stock_no": product.stock_no,
            "qty": qty_int,
            "expected_unit_value": unit_val,
            "expected_total_value": total_val,
            "settlement_mode": clean_mode,
            "return_follow_up_date": fup_str,
            "status": "PENDING",
            "settled_date": "",
            "settlement_notes": "",
            "stock_txn_id": stk_row["txn_id"],
            "settlement_stock_txn_id": "",
            "created_at": now_iso,
        }
        saved = self._storage.append_row(self.TABLE_NAME, row, enforce_idempotency=True)
        return self._hydrate(saved)

    # ------------------------------------------------------------------
    # Settlement (STOCK_REPLACEMENT vs CASH_PAYMENT)
    # ------------------------------------------------------------------

    def settle_exchange(
        self,
        exchange_id: str,
        *,
        settlement_mode: str | None = None,
        settled_date: date | str | None = None,
        settlement_notes: str = "",
    ) -> dict[str, Any]:
        """Settle a PENDING exchange once (prevents double settlement)."""
        rec = self.get_exchange(exchange_id)
        if rec["status"] == "SETTLED":
            raise AlreadySettledError(f"Exchange {exchange_id!r} is already SETTLED.")

        final_mode = (settlement_mode or rec["settlement_mode"]).strip().upper()
        if final_mode not in VALID_SETTLEMENT_MODES:
            raise ExchangeError(
                f"Invalid settlement_mode {settlement_mode!r}; must be one of {VALID_SETTLEMENT_MODES}."
            )

        settled_str = _normalize_date(settled_date, default_value=date.today().isoformat())
        settlement_stk_txn_id = ""

        if final_mode == "STOCK_REPLACEMENT":
            # Returning borrowed stock deducts stock; receiving lent stock back adds stock.
            rev_movement = (
                "EXCHANGE_RETURN_OUT"
                if rec["direction"] == "BORROWED_IN"
                else "EXCHANGE_RETURN_IN"
            )
            stk_row = self._inventory.record_movement(
                stock_no=rec["stock_no"],
                movement_type=rev_movement,
                qty=rec["qty"],
                txn_date=settled_str,
                ref_type="TEAM_EXCHANGE_SETTLEMENT",
                ref_id=rec["exchange_id"],
                unit_cost_snapshot=rec["expected_unit_value"],
                notes=(
                    f"Stock replacement settlement for {rec['exchange_id']} "
                    f"with {rec['team_or_person_name']}"
                ),
                idempotency_key=f"settle:{rec['exchange_id']}:stk",
            )
            settlement_stk_txn_id = stk_row["txn_id"]

        updated = self._storage.update_row_by_key(
            self.TABLE_NAME,
            "exchange_id",
            rec["exchange_id"],
            {
                "settlement_mode": final_mode,
                "status": "SETTLED",
                "settled_date": settled_str,
                "settlement_notes": settlement_notes.strip(),
                "settlement_stock_txn_id": settlement_stk_txn_id,
                "return_follow_up_date": "",
            },
        )
        return self._hydrate(updated)

    # ------------------------------------------------------------------
    # Queries, Rescheduling & KPIs (Used by UI, F08 Dashboard, F09 Alerts)
    # ------------------------------------------------------------------

    def _hydrate(self, row: dict[str, str]) -> dict[str, Any]:
        return {
            **row,
            "qty": int(row.get("qty", "0") or 0),
            "expected_unit_value": to_decimal(
                row.get("expected_unit_value", "0"),
                field_name="expected_unit_value",
            ),
            "expected_total_value": to_decimal(
                row.get("expected_total_value", "0"),
                field_name="expected_total_value",
            ),
        }

    def list_exchanges(
        self,
        *,
        status: str | None = None,
        direction: str | None = None,
        search_query: str = "",
    ) -> list[dict[str, Any]]:
        """Return exchanges filtered by status, direction, and keyword search."""
        rows = [self._hydrate(r) for r in self._storage.get_all_rows(self.TABLE_NAME)]
        out: list[dict[str, Any]] = []
        query = search_query.strip().lower()

        for item in rows:
            if status and status != "All" and item["status"] != status:
                continue
            if direction and direction != "All" and item["direction"] != direction:
                continue
            if query:
                haystack = " ".join(
                    [
                        item["exchange_id"],
                        item["team_or_person_name"],
                        item["phone"],
                        item["stock_no"],
                    ]
                ).lower()
                if query not in haystack:
                    continue
            out.append(item)

        return sorted(
            out,
            key=lambda r: (r["status"] == "PENDING", r["exchange_date"], r["exchange_id"]),
            reverse=True,
        )

    def get_exchange(self, exchange_id: str) -> dict[str, Any]:
        """Return a single exchange record by exchange_id."""
        target = exchange_id.strip()
        for row in self._storage.get_all_rows(self.TABLE_NAME):
            if row.get("exchange_id") == target:
                return self._hydrate(row)
        raise ExchangeNotFoundError(f"Exchange not found: {exchange_id!r}")

    def update_return_follow_up_date(
        self,
        exchange_id: str,
        return_follow_up_date: date | str | None,
    ) -> dict[str, Any]:
        """Update return_follow_up_date on a PENDING exchange."""
        rec = self.get_exchange(exchange_id)
        if rec["status"] == "SETTLED":
            raise AlreadySettledError(
                f"Cannot update follow-up date on SETTLED exchange {exchange_id!r}."
            )
        clean_date = _validate_optional_date(return_follow_up_date, field_name="return_follow_up_date")
        updated = self._storage.update_row_by_key(
            self.TABLE_NAME,
            "exchange_id",
            rec["exchange_id"],
            {"return_follow_up_date": clean_date},
        )
        return self._hydrate(updated)

    def get_due_exchanges(self, *, as_of_date: date | str | None = None) -> list[dict[str, Any]]:
        """Return PENDING exchanges whose return_follow_up_date <= as_of_date."""
        anchor_str = _normalize_date(as_of_date, default_value=date.today().isoformat())
        anchor = date.fromisoformat(anchor_str)
        due_items: list[dict[str, Any]] = []

        for item in self.list_exchanges(status="PENDING"):
            fdate_str = item.get("return_follow_up_date", "").strip()
            if not fdate_str:
                continue
            try:
                fdate = date.fromisoformat(fdate_str)
            except ValueError:
                continue
            if fdate <= anchor:
                entry = dict(item)
                entry["is_overdue"] = fdate < anchor
                entry["due_today"] = fdate == anchor
                due_items.append(entry)

        return sorted(
            due_items,
            key=lambda r: (r["return_follow_up_date"], r["team_or_person_name"].lower()),
        )

    def get_exchanges_summary(self, *, as_of_date: date | str | None = None) -> dict[str, Any]:
        """Return reconciled inter-team exchange KPIs for UI, Dashboard (F08), and Alerts (F09)."""
        pending = self.list_exchanges(status="PENDING")
        borrowed = [r for r in pending if r["direction"] == "BORROWED_IN"]
        lent = [r for r in pending if r["direction"] == "LENT_OUT"]
        due_items = self.get_due_exchanges(as_of_date=as_of_date)

        return {
            "pending_borrowed_count": len(borrowed),
            "pending_borrowed_units": sum(r["qty"] for r in borrowed),
            "pending_borrowed_value": sum((r["expected_total_value"] for r in borrowed), Decimal("0")),
            "pending_lent_count": len(lent),
            "pending_lent_units": sum(r["qty"] for r in lent),
            "pending_lent_value": sum((r["expected_total_value"] for r in lent), Decimal("0")),
            "due_follow_ups_count": len(due_items),
            "overdue_count": sum(1 for d in due_items if d["is_overdue"]),
        }
