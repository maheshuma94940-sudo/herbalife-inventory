"""Offline unit tests for payments_service.py (F06-T02)."""

from __future__ import annotations

import io
from decimal import Decimal
from pathlib import Path

import pytest
from openpyxl import Workbook

from inventory_service import InventoryService
from payments_service import (
    OPENING_DUES_TEMPLATE_COLUMNS,
    OpeningDuesImportError,
    PaymentsError,
    PaymentsService,
    ReceivableNotFoundError,
)
from sales_service import OverpaymentError, SalesService
from settings_service import SettingsService
from storage import DuplicateIdempotencyError, LocalJsonCsvStore


def _setup_services(
    tmp_path: Path,
) -> tuple[LocalJsonCsvStore, InventoryService, SalesService, PaymentsService]:
    store = LocalJsonCsvStore(tmp_path)
    inv = InventoryService(store)
    settings = SettingsService(store)
    settings.set_owner_cost_tier("50%")
    inv.record_movement(stock_no="4114", movement_type="OPENING_STOCK", qty=5, owner_cost_tier="50%")
    sales = SalesService(store, inventory_service=inv, settings_service=settings)
    payments = PaymentsService(store, sales_service=sales)
    return store, inv, sales, payments


# ---------------------------------------------------------------------------
# Subsequent Collections, Status Sync & Overpayment Blocking
# ---------------------------------------------------------------------------


def test_subsequent_collections_status_sync_and_overpayment_block(tmp_path: Path) -> None:
    store, _, sales, payments = _setup_services(tmp_path)
    client = sales.create_client(name="Kiran Kumar", default_discount_tier="MRP (0%)")

    # 4114 MRP = 2179; initial paid = 500 -> balance = 1679 (PARTIAL)
    inv = sales.create_invoice(
        client_id=client["client_id"],
        customer_discount_tier="MRP (0%)",
        sale_date="2026-12-21",
        items=[{"stock_no": "4114", "qty": 1}],
        initial_paid_amount="500",
        follow_up_date="2026-12-25",
    )
    inv_id = inv["invoice_id"]

    # Subsequent partial collection
    c1 = payments.record_collection(
        inv_id,
        amount="679",
        payment_mode="UPI",
        payment_date="2026-12-22",
        follow_up_date="2026-12-28",
        notes="Second installment",
    )
    assert c1["balance_due"] == Decimal("1000")
    assert c1["total_paid"] == Decimal("1179")
    assert c1["status"] == "PARTIAL"
    assert c1["follow_up_date"] == "2026-12-28"

    # Sales_Invoices line follow_up_date synced
    reloaded_inv = sales.get_invoice(inv_id)
    assert reloaded_inv["status"] == "PARTIAL"
    assert reloaded_inv["follow_up_date"] == "2026-12-28"

    # Overpayment strictly rejected
    before_count = len(store.get_all_rows("Payments_Ledger"))
    with pytest.raises(OverpaymentError):
        payments.record_collection(inv_id, amount="1001")
    assert len(store.get_all_rows("Payments_Ledger")) == before_count

    # Final payment settles invoice & clears follow_up_date
    c2 = payments.record_collection(inv_id, amount="1000", payment_mode="Cash")
    assert c2["balance_due"] == Decimal("0")
    assert c2["status"] == "PAID"
    assert c2["follow_up_date"] == ""

    # Further collection on PAID invoice blocked
    with pytest.raises(PaymentsError):
        payments.record_collection(inv_id, amount="1")


# ---------------------------------------------------------------------------
# Opening Dues: Zero Impact on Sales, Gross Profit & Stock + Void Safety
# ---------------------------------------------------------------------------


def test_opening_due_zero_impact_and_void_safety(tmp_path: Path) -> None:
    store, inv_svc, sales, payments = _setup_services(tmp_path)
    client = sales.create_client(name="Lakshmi Devi", phone="9900011223")

    opd = payments.create_opening_due(
        client_id=client["client_id"],
        due_amount="3500",
        as_of_date="2026-12-20",
        follow_up_date="2026-12-24",
        notes="Pre-app pending balance",
    )
    opd_id = opd["obligation_id"]
    assert opd_id.startswith("OPD-")
    assert opd["balance_due"] == Decimal("3500")

    # CRITICAL INVARIANT: zero impact on Sales_Invoices or Stock_Ledger
    assert len(store.get_all_rows("Sales_Invoices")) == 0
    assert inv_svc.get_stock_balance("4114") == 5

    summary = payments.get_receivables_summary(as_of_date="2026-12-21")
    assert summary["opening_pending_due"] == Decimal("3500")
    assert summary["invoice_pending_due"] == Decimal("0")
    assert summary["total_pending_due"] == Decimal("3500")

    # Partial collection on opening due
    col = payments.record_collection(opd_id, amount="1500", payment_mode="UPI")
    assert col["status"] == "PARTIAL"
    assert col["balance_due"] == Decimal("2000")

    with pytest.raises(OverpaymentError):
        payments.record_collection(opd_id, amount="2001")

    # Cannot void OPENING_DUE while active collection exists
    with pytest.raises(PaymentsError):
        payments.void_payment(opd["payment_id"], reason="Mistake")

    # Void collection first -> balance returns to 3500
    payments.void_payment(col["payment"]["payment_id"], reason="Wrong entry")
    after_void = payments.get_receivable(opd_id)
    assert after_void["balance_due"] == Decimal("3500")
    assert after_void["status"] == "UNPAID"

    # Now opening due itself can be voided
    payments.void_payment(opd["payment_id"], reason="Cancelled opening balance")
    with pytest.raises(ReceivableNotFoundError):
        payments.get_receivable(opd_id)


# ---------------------------------------------------------------------------
# Due / Overdue Follow-Up Queries & Rescheduling
# ---------------------------------------------------------------------------


def test_due_and_overdue_follow_up_queries_and_reschedule(tmp_path: Path) -> None:
    _, _, sales, payments = _setup_services(tmp_path)
    c1 = sales.create_client(name="Arjun")
    c2 = sales.create_client(name="Bhavna")
    c3 = sales.create_client(name="Charan")

    overdue = payments.create_opening_due(
        client_id=c1["client_id"], due_amount="1000", follow_up_date="2026-12-19"
    )
    due_today = payments.create_opening_due(
        client_id=c2["client_id"], due_amount="2000", follow_up_date="2026-12-21"
    )
    _future = payments.create_opening_due(
        client_id=c3["client_id"], due_amount="3000", follow_up_date="2026-12-26"
    )
    _no_date = payments.create_opening_due(
        client_id=c3["client_id"], due_amount="500", follow_up_date=""
    )

    due_list = payments.get_due_follow_ups(as_of_date="2026-12-21")
    assert len(due_list) == 2
    by_id = {d["obligation_id"]: d for d in due_list}
    assert by_id[overdue["obligation_id"]]["is_overdue"] is True
    assert by_id[overdue["obligation_id"]]["due_today"] is False
    assert by_id[due_today["obligation_id"]]["is_overdue"] is False
    assert by_id[due_today["obligation_id"]]["due_today"] is True

    # Rescheduling overdue item moves it out of today's due list
    payments.update_follow_up_date(overdue["obligation_id"], "2026-12-30")
    due_after = payments.get_due_follow_ups(as_of_date="2026-12-21")
    assert len(due_after) == 1
    assert due_after[0]["obligation_id"] == due_today["obligation_id"]


# ---------------------------------------------------------------------------
# Bulk Opening Dues Excel / CSV Templates, Validation & Idempotency
# ---------------------------------------------------------------------------


def test_opening_dues_templates_validation_and_idempotent_import(tmp_path: Path) -> None:
    store, inv_svc, sales, payments = _setup_services(tmp_path)
    existing = sales.create_client(name="Meena", phone="9111122222", default_discount_tier="25%")

    # Generated templates must parse cleanly
    xlsx_tpl = payments.generate_opening_dues_xlsx_template()
    csv_tpl = payments.generate_opening_dues_csv_template()
    assert len(payments.parse_opening_dues_file(xlsx_tpl, "template.xlsx")) == 1
    assert len(payments.parse_opening_dues_file(csv_tpl, "template.csv")) == 1

    # Build a 2-row workbook (1 existing client + 1 new client)
    wb = Workbook()
    ws = wb.active
    ws.append(list(OPENING_DUES_TEMPLATE_COLUMNS))
    ws.append(["Meena", "9111122222", "25%", "1200", "2026-12-23", "Old bill"])
    ws.append(["Suresh", "9222233333", "MRP (0%)", "2800.50", "2026-12-24", "Carryover"])
    buf = io.BytesIO()
    wb.save(buf)

    parsed = payments.parse_opening_dues_file(buf.getvalue(), "dues.xlsx")
    assert len(parsed) == 2

    res = payments.import_opening_dues_rows(parsed, batch_key="OPD-BATCH-1", as_of_date="2026-12-21")
    assert res["imported_count"] == 2
    assert res["clients_created"] == 1  # Meena matched existing; Suresh created
    assert res["total_due_imported"] == Decimal("4000.50")

    # Zero impact on sales or stock
    assert len(store.get_all_rows("Sales_Invoices")) == 0
    assert inv_svc.get_stock_balance("4114") == 5
    assert len(sales.list_clients()) == 2
    assert existing["client_id"] in {c["client_id"] for c in sales.list_clients()}

    # Duplicate batch key rejected
    with pytest.raises(DuplicateIdempotencyError):
        payments.import_opening_dues_rows(parsed, batch_key="OPD-BATCH-1", as_of_date="2026-12-21")

    # Invalid CSV rejected with clear validation error
    bad_csv = (
        "client_name,phone,default_discount_tier,opening_due_amount,follow_up_date,notes\n"
        "BadAmt,999,MRP (0%),-50,2026-12-21,\n"
        "BadDate,999,MRP (0%),100,21-12-2026,\n"
    ).encode("utf-8")
    with pytest.raises(OpeningDuesImportError):
        payments.parse_opening_dues_file(bad_csv, "bad.csv")
