"""Offline unit tests for dashboard_service.py (F08-T02)."""

from __future__ import annotations

import io
from decimal import Decimal
from pathlib import Path

from openpyxl import load_workbook

from catalog_service import CatalogService
from dashboard_service import DashboardService
from exchanges_service import ExchangesService
from inventory_service import InventoryService
from payments_service import PaymentsService
from sales_service import SalesService
from settings_service import SettingsService
from storage import LocalJsonCsvStore


def test_dashboard_full_reconciliation_and_exclusions(tmp_path: Path) -> None:
    store = LocalJsonCsvStore(tmp_path)
    settings = SettingsService(store)
    settings.set_owner_cost_tier("50%")
    catalog = CatalogService(store)
    catalog.seed_missing_products(default_min_threshold=3)
    inv = InventoryService(store, catalog)
    sales = SalesService(store, inv, settings)
    payments = PaymentsService(store, sales)
    exchanges = ExchangesService(store, inv, settings)
    dash = DashboardService(store, inv, sales, payments, exchanges, settings)

    # Stock setup: 4114 (MRP 2179, 50% 1246) = 10, 1291 (MRP 812, 50% 464) = 5
    inv.record_movement(stock_no="4114", movement_type="OPENING_STOCK", qty=10, owner_cost_tier="50%")
    inv.record_movement(stock_no="1291", movement_type="OPENING_STOCK", qty=5, owner_cost_tier="50%")
    # Suppress low-stock alerts for 1291 (threshold = 0)
    catalog.update_min_threshold("1291", 0)

    client = sales.create_client(name="Ananya", default_discount_tier="MRP (0%)")

    # 1. Active Dec 2026 invoice: 4114 * 2 -> total 4358, cost 2492, GP 1866, paid 2000, due 2358 (overdue)
    sales.create_invoice(
        client_id=client["client_id"],
        customer_discount_tier="MRP (0%)",
        sale_date="2026-12-15",
        items=[{"stock_no": "4114", "qty": 2}],
        initial_paid_amount="2000",
        payment_date="2026-12-15",
        follow_up_date="2026-12-20",
    )

    # 2. Active Nov 2026 invoice: 1291 * 1 -> total 812, cost 464, GP 348, paid 812
    sales.create_invoice(
        client_id=client["client_id"],
        customer_discount_tier="MRP (0%)",
        sale_date="2026-11-10",
        items=[{"stock_no": "1291", "qty": 1}],
        initial_paid_amount="812",
        payment_date="2026-11-10",
    )

    # 3. Reversed Dec 2026 invoice -> MUST be excluded from sales, GP, collections, dues & restore stock
    rev_inv = sales.create_invoice(
        client_id=client["client_id"],
        customer_discount_tier="MRP (0%)",
        sale_date="2026-12-18",
        items=[{"stock_no": "4114", "qty": 1}],
        initial_paid_amount="1000",
        payment_date="2026-12-18",
    )
    sales.reverse_invoice(rev_inv["invoice_id"], reason="Cancelled")

    # 4. Opening due (1500) + 500 subsequent payment in Dec -> MUST NOT affect sales or GP
    opd = payments.create_opening_due(
        client_id=client["client_id"],
        due_amount="1500",
        as_of_date="2026-12-01",
        follow_up_date="2026-12-21",
    )
    payments.record_collection(
        opd["obligation_id"],
        amount="500",
        payment_date="2026-12-19",
    )

    # 5. Inter-team exchanges: BORROWED_IN 4114 * 2 (overdue) & LENT_OUT 1291 * 1 (future)
    exchanges.record_exchange(
        direction="BORROWED_IN",
        team_or_person_name="Ravi Team",
        stock_no="4114",
        qty=2,
        exchange_date="2026-12-10",
        return_follow_up_date="2026-12-20",
    )
    exchanges.record_exchange(
        direction="LENT_OUT",
        team_or_person_name="Kiran Team",
        stock_no="1291",
        qty=1,
        exchange_date="2026-12-19",
        return_follow_up_date="2026-12-29",
    )

    snap = dash.get_dashboard_snapshot(as_of_date="2026-12-21", month_prefix="2026-12")

    # Stock balances: 4114 = 10 - 2 + 2 = 10; 1291 = 5 - 1 - 1 = 3
    assert snap["total_stock_units"] == 13
    assert snap["stock_value_owner_cost"] == Decimal(10 * 1246 + 3 * 464)
    assert snap["stock_value_mrp"] == Decimal(10 * 2179 + 3 * 812)
    # 57 SKUs total; 4114 (10) OK, 1291 (threshold=0) suppressed -> 55 low-stock SKUs
    assert snap["low_stock_count"] == 55

    # Monthly (2026-12): excludes Nov invoice, reversed invoice & opening due
    assert snap["monthly_invoice_count"] == 1
    assert snap["monthly_sales"] == Decimal("4358")
    assert snap["monthly_cost"] == Decimal("2492")
    assert snap["monthly_gross_profit"] == Decimal("1866")
    # Collections in 2026-12: 2000 (initial) + 500 (opening due payment) = 2500
    assert snap["monthly_collections"] == Decimal("2500")

    # All-time reconciles Nov + Dec active invoices
    assert snap["all_time_sales"] == Decimal("5170")
    assert snap["all_time_gross_profit"] == Decimal("2214")
    assert snap["all_time_collections"] == Decimal("3312")

    # Receivables: invoice due 2358 + opening due 1000 = 3358
    assert snap["invoice_pending_due"] == Decimal("2358")
    assert snap["opening_pending_due"] == Decimal("1000")
    assert snap["pending_client_dues"] == Decimal("3358")
    assert snap["due_client_follow_ups_count"] == 2
    assert snap["overdue_client_follow_ups_count"] == 1

    # Exchanges
    assert snap["pending_borrowed_count"] == 1
    assert snap["pending_borrowed_units"] == 2
    assert snap["pending_lent_count"] == 1
    assert snap["pending_lent_units"] == 1
    assert snap["due_exchanges_count"] == 1
    assert snap["overdue_exchanges_count"] == 1

    # Monthly trends cover 2026-11 and 2026-12
    assert [t["month"] for t in snap["monthly_trends"]] == ["2026-11", "2026-12"]


def test_dashboard_csv_and_xlsx_exports(tmp_path: Path) -> None:
    store = LocalJsonCsvStore(tmp_path)
    dash = DashboardService(store)
    snap = dash.get_dashboard_snapshot(as_of_date="2026-12-21", month_prefix="2026-12")

    csv_bytes = dash.export_summary_csv(snap)
    csv_text = csv_bytes.decode("utf-8-sig")
    assert "Monthly Gross Profit" in csv_text
    assert "Pending Client Dues" in csv_text
    assert "distinct from Net Profit" in csv_text

    xlsx_bytes = dash.export_workbook_xlsx(snap)
    wb = load_workbook(io.BytesIO(xlsx_bytes), data_only=True)
    assert wb.sheetnames == [
        "KPI_Summary",
        "Stock_Valuation",
        "Low_Stock_Alerts",
        "Due_Client_Payments",
        "Due_Team_Exchanges",
        "Monthly_Sales",
    ]
    assert wb["Stock_Valuation"].max_row == 58  # header + 57 SKUs
