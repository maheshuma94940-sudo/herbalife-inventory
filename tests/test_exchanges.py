"""Offline unit tests for exchanges_service.py (F07-T02)."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from exchanges_service import (
    AlreadySettledError,
    ExchangeError,
    ExchangeNotFoundError,
    ExchangesService,
)
from inventory_service import InsufficientStockError, InventoryService
from settings_service import SettingsService
from storage import DuplicateIdempotencyError, LocalJsonCsvStore


def _setup_services(
    tmp_path: Path,
) -> tuple[LocalJsonCsvStore, InventoryService, ExchangesService]:
    store = LocalJsonCsvStore(tmp_path)
    inv = InventoryService(store)
    settings = SettingsService(store)
    settings.set_owner_cost_tier("50%")
    # Seed 4114 (F1 Kulfi 500g, 50% cost = 1246) with 5 units
    inv.record_movement(stock_no="4114", movement_type="OPENING_STOCK", qty=5, owner_cost_tier="50%")
    exg = ExchangesService(store, inventory_service=inv, settings_service=settings)
    return store, inv, exg


# ---------------------------------------------------------------------------
# BORROWED_IN (+stock) & STOCK_REPLACEMENT (-stock)
# ---------------------------------------------------------------------------


def test_borrowed_in_and_stock_replacement_settlement(tmp_path: Path) -> None:
    _, inv, exg = _setup_services(tmp_path)

    rec = exg.record_exchange(
        direction="BORROWED_IN",
        team_or_person_name="Ravi Team",
        phone="9876543210",
        stock_no="4114",
        qty=3,
        settlement_mode="STOCK_REPLACEMENT",
        exchange_date="2026-12-21",
        return_follow_up_date="2026-12-25",
    )
    assert rec["status"] == "PENDING"
    assert rec["expected_unit_value"] == Decimal("1246")
    assert rec["expected_total_value"] == Decimal("3738")
    assert inv.get_stock_balance("4114") == 8

    # Drain stock so returning 3 units would go negative (must block!)
    inv.record_movement(stock_no="4114", movement_type="SALE_OUT", qty=6)
    assert inv.get_stock_balance("4114") == 2
    with pytest.raises(InsufficientStockError):
        exg.settle_exchange(rec["exchange_id"], settlement_mode="STOCK_REPLACEMENT")
    assert exg.get_exchange(rec["exchange_id"])["status"] == "PENDING"

    # Replenish stock -> replacement settlement succeeds and deducts 3 units
    inv.record_movement(stock_no="4114", movement_type="PURCHASE_IN", qty=4)
    assert inv.get_stock_balance("4114") == 6
    settled = exg.settle_exchange(
        rec["exchange_id"],
        settlement_mode="STOCK_REPLACEMENT",
        settled_date="2026-12-24",
        settlement_notes="Returned 3 unopened canisters",
    )
    assert settled["status"] == "SETTLED"
    assert settled["return_follow_up_date"] == ""
    assert settled["settlement_stock_txn_id"].startswith("STK-")
    assert inv.get_stock_balance("4114") == 3

    # Double settlement strictly rejected
    with pytest.raises(AlreadySettledError):
        exg.settle_exchange(rec["exchange_id"])


# ---------------------------------------------------------------------------
# LENT_OUT (-stock), Negative-Stock Block & CASH_PAYMENT (Zero Stock Change)
# ---------------------------------------------------------------------------


def test_lent_out_negative_stock_block_and_cash_settlement(tmp_path: Path) -> None:
    store, inv, exg = _setup_services(tmp_path)

    # Lending more than available stock (5) must fail atomically
    with pytest.raises(InsufficientStockError):
        exg.record_exchange(
            direction="LENT_OUT",
            team_or_person_name="Suresh Team",
            stock_no="4114",
            qty=6,
        )
    assert inv.get_stock_balance("4114") == 5
    assert len(store.get_all_rows("Team_Exchanges")) == 0

    # Valid lend reduces stock from 5 to 3
    lent = exg.record_exchange(
        direction="LENT_OUT",
        team_or_person_name="Suresh Team",
        stock_no="4114",
        qty=2,
        settlement_mode="STOCK_REPLACEMENT",
        return_follow_up_date="2026-12-23",
    )
    assert inv.get_stock_balance("4114") == 3

    # Settle via CASH_PAYMENT -> ZERO stock change!
    settled = exg.settle_exchange(
        lent["exchange_id"],
        settlement_mode="CASH_PAYMENT",
        settled_date="2026-12-23",
        settlement_notes="Received cash via UPI",
    )
    assert settled["status"] == "SETTLED"
    assert settled["settlement_mode"] == "CASH_PAYMENT"
    assert settled["settlement_stock_txn_id"] == ""
    assert inv.get_stock_balance("4114") == 3

    with pytest.raises(AlreadySettledError):
        exg.settle_exchange(lent["exchange_id"])


def test_lent_out_stock_replacement_restores_stock(tmp_path: Path) -> None:
    _, inv, exg = _setup_services(tmp_path)
    lent = exg.record_exchange(
        direction="LENT_OUT",
        team_or_person_name="Padma Team",
        stock_no="4114",
        qty=2,
        settlement_mode="STOCK_REPLACEMENT",
    )
    assert inv.get_stock_balance("4114") == 3

    settled = exg.settle_exchange(lent["exchange_id"], settlement_mode="STOCK_REPLACEMENT")
    assert settled["status"] == "SETTLED"
    assert inv.get_stock_balance("4114") == 5


# ---------------------------------------------------------------------------
# Due / Overdue Return Follow-Ups, Reschedule & Summary KPIs
# ---------------------------------------------------------------------------


def test_due_overdue_follow_ups_and_summary(tmp_path: Path) -> None:
    _, _, exg = _setup_services(tmp_path)
    overdue = exg.record_exchange(
        direction="BORROWED_IN",
        team_or_person_name="Alpha Team",
        stock_no="4114",
        qty=1,
        return_follow_up_date="2026-12-19",
    )
    due_today = exg.record_exchange(
        direction="LENT_OUT",
        team_or_person_name="Beta Team",
        stock_no="4114",
        qty=2,
        return_follow_up_date="2026-12-21",
    )
    _future = exg.record_exchange(
        direction="BORROWED_IN",
        team_or_person_name="Gamma Team",
        stock_no="4114",
        qty=1,
        return_follow_up_date="2026-12-28",
    )

    due_list = exg.get_due_exchanges(as_of_date="2026-12-21")
    assert len(due_list) == 2
    by_id = {d["exchange_id"]: d for d in due_list}
    assert by_id[overdue["exchange_id"]]["is_overdue"] is True
    assert by_id[due_today["exchange_id"]]["due_today"] is True

    summary = exg.get_exchanges_summary(as_of_date="2026-12-21")
    assert summary["pending_borrowed_count"] == 2
    assert summary["pending_borrowed_units"] == 2
    assert summary["pending_lent_count"] == 1
    assert summary["pending_lent_units"] == 2
    assert summary["due_follow_ups_count"] == 2
    assert summary["overdue_count"] == 1

    # Reschedule overdue item out of today's due list
    exg.update_return_follow_up_date(overdue["exchange_id"], "2026-12-30")
    assert len(exg.get_due_exchanges(as_of_date="2026-12-21")) == 1


# ---------------------------------------------------------------------------
# Validation & Idempotency
# ---------------------------------------------------------------------------


def test_validation_and_idempotency(tmp_path: Path) -> None:
    _, inv, exg = _setup_services(tmp_path)

    with pytest.raises(ExchangeError):
        exg.record_exchange(
            direction="INVALID",
            team_or_person_name="Team X",
            stock_no="4114",
            qty=1,
        )
    with pytest.raises(ExchangeError):
        exg.record_exchange(
            direction="BORROWED_IN",
            team_or_person_name="   ",
            stock_no="4114",
            qty=1,
        )
    with pytest.raises(ExchangeError):
        exg.record_exchange(
            direction="BORROWED_IN",
            team_or_person_name="Team X",
            stock_no="4114",
            qty=1,
            settlement_mode="BARTER",
        )
    with pytest.raises(ExchangeNotFoundError):
        exg.get_exchange("EXG-NOPE")

    exg.record_exchange(
        direction="BORROWED_IN",
        team_or_person_name="Team X",
        stock_no="4114",
        qty=1,
        idempotency_key="IDEM-EXG-FIXED",
    )
    with pytest.raises(DuplicateIdempotencyError):
        exg.record_exchange(
            direction="BORROWED_IN",
            team_or_person_name="Team X",
            stock_no="4114",
            qty=1,
            idempotency_key="IDEM-EXG-FIXED",
        )
    assert inv.get_stock_balance("4114") == 6
