"""Offline unit tests for sales_service.py (F05-T02)."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from inventory_service import InsufficientStockError, InventoryService
from sales_service import (
    ClientNotFoundError,
    InvoiceNotFoundError,
    InvoiceReversalError,
    OverpaymentError,
    SalesError,
    SalesService,
)
from settings_service import SettingsService
from storage import DuplicateIdempotencyError, LocalJsonCsvStore, parse_bool


def _seed_store(tmp_path: Path) -> tuple[LocalJsonCsvStore, InventoryService, SettingsService, SalesService]:
    store = LocalJsonCsvStore(tmp_path)
    inv = InventoryService(store)
    settings = SettingsService(store)
    sales = SalesService(store, inventory_service=inv, settings_service=settings)
    settings.set_owner_cost_tier("50%")
    # Seed stock: 4114 (F1 Kulfi 500g) = 10, 1291 (Afresh Ginger 50g) = 10
    inv.record_movement(stock_no="4114", movement_type="OPENING_STOCK", qty=10, owner_cost_tier="50%")
    inv.record_movement(stock_no="1291", movement_type="OPENING_STOCK", qty=10, owner_cost_tier="50%")
    return store, inv, settings, sales


# ---------------------------------------------------------------------------
# Client Directory CRUD & Validation
# ---------------------------------------------------------------------------


def test_client_directory_crud_and_validation(tmp_path: Path) -> None:
    _, _, _, sales = _seed_store(tmp_path)

    c1 = sales.create_client(
        name="Ramesh Kumar",
        phone="9876500001",
        default_discount_tier="25%",
        notes="Morning shake client",
    )
    assert c1["client_id"].startswith("CLI-")
    assert c1["name"] == "Ramesh Kumar"
    assert c1["default_discount_tier"] == "25%"

    fetched = sales.get_client(c1["client_id"])
    assert fetched["phone"] == "9876500001"

    updated = sales.update_client(
        c1["client_id"],
        name="Ramesh K",
        default_discount_tier="35%",
    )
    assert updated["name"] == "Ramesh K"
    assert updated["default_discount_tier"] == "35%"

    assert len(sales.list_clients(search_query="ramesh")) == 1
    assert len(sales.list_clients(search_query="9876500001")) == 1
    assert len(sales.list_clients(search_query="nomatch")) == 0

    with pytest.raises(SalesError):
        sales.create_client(name="   ")
    with pytest.raises(SalesError):
        sales.create_client(name="Bad Tier", default_discount_tier="10%")
    with pytest.raises(ClientNotFoundError):
        sales.get_client("CLI-DOESNOTEXIST")


# ---------------------------------------------------------------------------
# Multi-Item Invoice Math, Custom Override & Immutable Snapshots
# ---------------------------------------------------------------------------


def test_multi_item_invoice_math_override_and_immutable_snapshots(tmp_path: Path) -> None:
    _, inv, settings, sales = _seed_store(tmp_path)
    client = sales.create_client(name="Sita Devi", default_discount_tier="MRP (0%)")

    # 4114: MRP = 2179, 50% owner cost = 1246
    # 1291: MRP = 812, 50% owner cost = 464 (custom override = 750)
    invoice = sales.create_invoice(
        client_id=client["client_id"],
        customer_discount_tier="MRP (0%)",
        sale_date="2026-12-21",
        items=[
            {"stock_no": "4114", "qty": 2},  # 2 * 2179 = 4358, cost = 2492, profit = 1866
            {"stock_no": "1291", "qty": 1, "selling_unit_price": "750"},  # 750, cost = 464, profit = 286
        ],
        initial_paid_amount="3000",
        payment_mode="UPI",
        follow_up_date="2026-12-25",
    )

    assert invoice["total_amount"] == Decimal("5108")
    assert invoice["total_cost"] == Decimal("2956")
    assert invoice["total_gross_profit"] == Decimal("2152")
    assert invoice["total_paid"] == Decimal("3000")
    assert invoice["balance_due"] == Decimal("2108")
    assert invoice["status"] == "PARTIAL"
    assert invoice["follow_up_date"] == "2026-12-25"

    # Stock deducted accurately
    assert inv.get_stock_balance("4114") == 8
    assert inv.get_stock_balance("1291") == 9

    # Changing owner cost tier later must NOT mutate historical invoice snapshots
    settings.set_owner_cost_tier("42%")
    reloaded = sales.get_invoice(invoice["invoice_id"])
    assert reloaded["owner_cost_tier"] == "50%"
    assert reloaded["total_cost"] == Decimal("2956")
    assert reloaded["total_gross_profit"] == Decimal("2152")
    assert Decimal(reloaded["lines"][1]["official_tier_price_snapshot"]) == Decimal("812")
    assert Decimal(reloaded["lines"][1]["selling_unit_price"]) == Decimal("750")


# ---------------------------------------------------------------------------
# Status Rules (UNPAID / PARTIAL / PAID) & Overpayment Blocking
# ---------------------------------------------------------------------------


def test_statuses_and_overpayment_block(tmp_path: Path) -> None:
    store, inv, _, sales = _seed_store(tmp_path)
    client = sales.create_client(name="Anil Rao")

    # UNPAID
    inv_unpaid = sales.create_invoice(
        client_id=client["client_id"],
        customer_discount_tier="MRP (0%)",
        items=[{"stock_no": "4114", "qty": 1}],
        initial_paid_amount=0,
        follow_up_date="2026-12-28",
    )
    assert inv_unpaid["status"] == "UNPAID"
    assert inv_unpaid["balance_due"] == Decimal("2179")
    assert inv_unpaid["initial_payment"] is None

    # PAID clears follow_up_date
    inv_paid = sales.create_invoice(
        client_id=client["client_id"],
        customer_discount_tier="MRP (0%)",
        items=[{"stock_no": "4114", "qty": 1}],
        initial_paid_amount="2179",
        follow_up_date="2026-12-30",
    )
    assert inv_paid["status"] == "PAID"
    assert inv_paid["balance_due"] == Decimal("0")
    assert inv_paid["follow_up_date"] == ""

    # Overpayment must fail atomically before deducting stock
    before_stock = inv.get_stock_balance("4114")
    before_lines = len(store.get_all_rows("Sales_Invoices"))
    with pytest.raises(OverpaymentError):
        sales.create_invoice(
            client_id=client["client_id"],
            customer_discount_tier="MRP (0%)",
            items=[{"stock_no": "4114", "qty": 1}],
            initial_paid_amount="2180",
        )
    assert inv.get_stock_balance("4114") == before_stock
    assert len(store.get_all_rows("Sales_Invoices")) == before_lines


# ---------------------------------------------------------------------------
# Repeated-SKU Negative-Stock Blocking & Idempotency
# ---------------------------------------------------------------------------


def test_repeated_sku_negative_stock_block_and_idempotency(tmp_path: Path) -> None:
    store, inv, _, sales = _seed_store(tmp_path)
    client = sales.create_client(name="Priya Nair")

    # Stock for 1291 is 10; 6 + 5 = 11 must fail atomically
    with pytest.raises(InsufficientStockError):
        sales.create_invoice(
            client_id=client["client_id"],
            customer_discount_tier="MRP (0%)",
            items=[
                {"stock_no": "1291", "qty": 6},
                {"stock_no": "1291", "qty": 5},
            ],
            initial_paid_amount="100",
        )
    assert inv.get_stock_balance("1291") == 10
    assert len(store.get_all_rows("Sales_Invoices")) == 0
    assert len(store.get_all_rows("Payments_Ledger")) == 0

    # Duplicate idempotency_key rejected
    sales.create_invoice(
        client_id=client["client_id"],
        customer_discount_tier="MRP (0%)",
        items=[{"stock_no": "1291", "qty": 1}],
        idempotency_key="IDEM-FIXED-001",
    )
    with pytest.raises(DuplicateIdempotencyError):
        sales.create_invoice(
            client_id=client["client_id"],
            customer_discount_tier="MRP (0%)",
            items=[{"stock_no": "1291", "qty": 1}],
            idempotency_key="IDEM-FIXED-001",
        )
    assert inv.get_stock_balance("1291") == 9


# ---------------------------------------------------------------------------
# Linked Invoice Reversal (No Hard Deletes)
# ---------------------------------------------------------------------------


def test_linked_invoice_reversal_restores_stock_and_preserves_audit(tmp_path: Path) -> None:
    store, inv, _, sales = _seed_store(tmp_path)
    client = sales.create_client(name="Vijay Verma")

    created = sales.create_invoice(
        client_id=client["client_id"],
        customer_discount_tier="MRP (0%)",
        items=[
            {"stock_no": "4114", "qty": 3},
            {"stock_no": "1291", "qty": 2},
        ],
        initial_paid_amount="1000",
        follow_up_date="2026-12-26",
    )
    assert inv.get_stock_balance("4114") == 7
    assert inv.get_stock_balance("1291") == 8

    rev = sales.reverse_invoice(created["invoice_id"], reason="Client cancelled order")
    assert rev["status"] == "REVERSED"
    assert len(rev["stock_reversals"]) == 2
    assert len(rev["voided_payment_ids"]) == 1

    # Stock fully restored
    assert inv.get_stock_balance("4114") == 10
    assert inv.get_stock_balance("1291") == 10

    # Historical invoice & payment rows preserved (no hard deletes)
    after = sales.get_invoice(created["invoice_id"])
    assert after["status"] == "REVERSED"
    assert after["balance_due"] == Decimal("0")
    assert after["follow_up_date"] == ""
    assert len(store.get_all_rows("Sales_Invoices")) == 2
    payments = store.get_all_rows("Payments_Ledger")
    assert len(payments) == 1
    assert parse_bool(payments[0]["is_voided"]) is True

    # Double reversal & unknown invoice rejected
    with pytest.raises(InvoiceReversalError):
        sales.reverse_invoice(created["invoice_id"])
    with pytest.raises(InvoiceNotFoundError):
        sales.get_invoice("INV-MISSING")
