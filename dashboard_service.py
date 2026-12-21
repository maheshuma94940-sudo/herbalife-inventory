"""Executive dashboard aggregation, reconciliation, and CSV/Excel export service (F08-T01).

Design invariants (see ARCHITECTURE.md & AGENTS.md):
- 100% reconciliation against underlying ledgers (no cached shadow totals).
- Reversed invoices and voided payments are strictly excluded from KPIs.
- Opening dues are receivables ONLY — never counted in Sales or Gross Profit.
- Gross Profit = Quantity * (Selling Unit Price - Owner Unit Cost), clearly distinct from Net Profit.
- Exact Decimal math everywhere (zero binary float arithmetic).
"""

from __future__ import annotations

import csv
import io
from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Any

from openpyxl import Workbook

from exchanges_service import ExchangesService
from inventory_service import InventoryService
from payments_service import PaymentsService
from sales_service import SalesService
from settings_service import SettingsService
from storage import BaseStorage, parse_bool, to_decimal


def _resolve_anchor_date(as_of_date: date | str | None) -> date:
    if as_of_date is None:
        return date.today()
    if isinstance(as_of_date, date):
        return as_of_date
    return date.fromisoformat(str(as_of_date).strip())


def _dec_str(value: Decimal) -> str:
    return format(value, "f")


class DashboardService:
    """Computes reconciled business KPIs, action queues, trends, and exports."""

    def __init__(
        self,
        storage: BaseStorage,
        inventory_service: InventoryService | None = None,
        sales_service: SalesService | None = None,
        payments_service: PaymentsService | None = None,
        exchanges_service: ExchangesService | None = None,
        settings_service: SettingsService | None = None,
    ) -> None:
        self._storage = storage
        self._settings = settings_service or SettingsService(storage)
        self._inventory = inventory_service or InventoryService(storage)
        self._sales = sales_service or SalesService(storage, self._inventory, self._settings)
        self._payments = payments_service or PaymentsService(storage, self._sales)
        self._exchanges = exchanges_service or ExchangesService(storage, self._inventory, self._settings)

    def get_dashboard_snapshot(
        self,
        *,
        as_of_date: date | str | None = None,
        month_prefix: str | None = None,
        owner_cost_tier: str | None = None,
    ) -> dict[str, Any]:
        """Compute full reconciled KPI snapshot across Inventory, Sales, Payments, and Exchanges."""
        anchor = _resolve_anchor_date(as_of_date)
        anchor_str = anchor.isoformat()
        target_month = (month_prefix or anchor_str[:7]).strip()
        effective_tier = (
            owner_cost_tier.strip() if owner_cost_tier else self._settings.get_owner_cost_tier()
        )

        # 1. Inventory valuation & low-stock action queue
        stock_summary = self._inventory.get_stock_summary(owner_cost_tier=effective_tier)
        low_stock_items = [r for r in stock_summary if r["is_low_stock"]]
        total_stock_units = sum(r["current_stock"] for r in stock_summary)
        stock_value_owner = sum((r["stock_value_owner_cost"] for r in stock_summary), Decimal("0"))
        stock_value_mrp = sum((r["stock_value_mrp"] for r in stock_summary), Decimal("0"))

        cat_agg: dict[str, dict[str, Any]] = {}
        for item in stock_summary:
            cat = item["category"]
            bucket = cat_agg.setdefault(
                cat,
                {
                    "category": cat,
                    "units": 0,
                    "owner_value": Decimal("0"),
                    "mrp_value": Decimal("0"),
                    "low_stock_skus": 0,
                },
            )
            bucket["units"] += item["current_stock"]
            bucket["owner_value"] += item["stock_value_owner_cost"]
            bucket["mrp_value"] += item["stock_value_mrp"]
            if item["is_low_stock"]:
                bucket["low_stock_skus"] += 1
        category_breakdown = sorted(cat_agg.values(), key=lambda c: c["category"])

        # 2. Active (non-reversed) Sales & Gross Profit
        active_invoices = self._sales.list_invoices(include_reversed=False)
        monthly_invoices = [
            inv for inv in active_invoices if inv["sale_date"].startswith(target_month)
        ]

        monthly_sales = sum((i["total_amount"] for i in monthly_invoices), Decimal("0"))
        monthly_cost = sum((i["total_cost"] for i in monthly_invoices), Decimal("0"))
        monthly_gross_profit = sum((i["total_gross_profit"] for i in monthly_invoices), Decimal("0"))

        all_time_sales = sum((i["total_amount"] for i in active_invoices), Decimal("0"))
        all_time_gross_profit = sum((i["total_gross_profit"] for i in active_invoices), Decimal("0"))

        # 3. Payments, Collections & Client Dues (Opening Dues excluded from Sales/Profit)
        rec_summary = self._payments.get_receivables_summary(as_of_date=anchor_str)
        due_client_follow_ups = self._payments.get_due_follow_ups(as_of_date=anchor_str)

        payment_rows = self._payments.list_payment_history(include_voided=False)
        collection_rows = [
            p
            for p in payment_rows
            if p.get("entry_type") in {"INITIAL_PAYMENT", "SUBSEQUENT_PAYMENT"}
            and not parse_bool(p.get("is_voided", "FALSE"))
        ]
        monthly_collections = sum(
            (
                to_decimal(p["paid_amount"], field_name="paid_amount")
                for p in collection_rows
                if p.get("payment_date", "").startswith(target_month)
            ),
            Decimal("0"),
        )
        all_time_collections = sum(
            (to_decimal(p["paid_amount"], field_name="paid_amount") for p in collection_rows),
            Decimal("0"),
        )

        # 4. Inter-Team Exchanges
        exg_summary = self._exchanges.get_exchanges_summary(as_of_date=anchor_str)
        due_exchanges = self._exchanges.get_due_exchanges(as_of_date=anchor_str)

        # 5. Monthly trend series
        trend_map: dict[str, dict[str, Decimal]] = defaultdict(
            lambda: {
                "sales": Decimal("0"),
                "gross_profit": Decimal("0"),
                "collections": Decimal("0"),
            }
        )
        for inv in active_invoices:
            m = inv["sale_date"][:7]
            if len(m) == 7:
                trend_map[m]["sales"] += inv["total_amount"]
                trend_map[m]["gross_profit"] += inv["total_gross_profit"]
        for p in collection_rows:
            m = p.get("payment_date", "")[:7]
            if len(m) == 7:
                trend_map[m]["collections"] += to_decimal(p["paid_amount"], field_name="paid_amount")

        monthly_trends = [
            {
                "month": m,
                "sales": vals["sales"],
                "gross_profit": vals["gross_profit"],
                "collections": vals["collections"],
            }
            for m, vals in sorted(trend_map.items())
        ]

        return {
            "as_of_date": anchor_str,
            "month_prefix": target_month,
            "owner_cost_tier": effective_tier,
            "total_stock_units": total_stock_units,
            "stock_value_owner_cost": stock_value_owner,
            "stock_value_mrp": stock_value_mrp,
            "low_stock_count": len(low_stock_items),
            "pending_client_dues": rec_summary["total_pending_due"],
            "invoice_pending_due": rec_summary["invoice_pending_due"],
            "opening_pending_due": rec_summary["opening_pending_due"],
            "due_client_follow_ups_count": len(due_client_follow_ups),
            "overdue_client_follow_ups_count": rec_summary["overdue_count"],
            "pending_borrowed_count": exg_summary["pending_borrowed_count"],
            "pending_borrowed_units": exg_summary["pending_borrowed_units"],
            "pending_borrowed_value": exg_summary["pending_borrowed_value"],
            "pending_lent_count": exg_summary["pending_lent_count"],
            "pending_lent_units": exg_summary["pending_lent_units"],
            "pending_lent_value": exg_summary["pending_lent_value"],
            "due_exchanges_count": len(due_exchanges),
            "overdue_exchanges_count": exg_summary["overdue_count"],
            "monthly_invoice_count": len(monthly_invoices),
            "monthly_sales": monthly_sales,
            "monthly_cost": monthly_cost,
            "monthly_gross_profit": monthly_gross_profit,
            "monthly_collections": monthly_collections,
            "all_time_sales": all_time_sales,
            "all_time_gross_profit": all_time_gross_profit,
            "all_time_collections": all_time_collections,
            "low_stock_items": low_stock_items,
            "due_client_follow_ups": due_client_follow_ups,
            "due_exchanges": due_exchanges,
            "category_breakdown": category_breakdown,
            "monthly_trends": monthly_trends,
            "stock_summary": stock_summary,
            "monthly_invoices": monthly_invoices,
        }

    # ------------------------------------------------------------------
    # CSV & Excel Exports
    # ------------------------------------------------------------------

    def export_summary_csv(self, snapshot: dict[str, Any]) -> bytes:
        """Export key executive KPIs as UTF-8-BOM CSV bytes."""
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["Metric", "Value", "Notes"])
        rows = [
            ("As-Of Date", snapshot["as_of_date"], ""),
            ("Reporting Month", snapshot["month_prefix"], ""),
            ("Owner Cost Tier", snapshot["owner_cost_tier"], ""),
            ("Total Stock Units", snapshot["total_stock_units"], ""),
            (f"Stock Value (Owner {snapshot['owner_cost_tier']})", _dec_str(snapshot["stock_value_owner_cost"]), "INR"),
            ("Stock Value (MRP)", _dec_str(snapshot["stock_value_mrp"]), "INR"),
            ("Low-Stock SKUs", snapshot["low_stock_count"], "Excludes threshold=0"),
            ("Pending Client Dues", _dec_str(snapshot["pending_client_dues"]), "Invoices + Opening Dues"),
            ("Invoice Pending Due", _dec_str(snapshot["invoice_pending_due"]), "INR"),
            ("Opening Pending Due", _dec_str(snapshot["opening_pending_due"]), "Zero impact on sales/profit"),
            ("Pending Borrowed In (Count)", snapshot["pending_borrowed_count"], f"{snapshot['pending_borrowed_units']} units"),
            ("Pending Lent Out (Count)", snapshot["pending_lent_count"], f"{snapshot['pending_lent_units']} units"),
            ("Monthly Sales", _dec_str(snapshot["monthly_sales"]), "Active invoices only"),
            ("Monthly Collections", _dec_str(snapshot["monthly_collections"]), "Non-voided payments"),
            ("Monthly Gross Profit", _dec_str(snapshot["monthly_gross_profit"]), "Gross Profit (distinct from Net Profit)"),
        ]
        writer.writerows(rows)
        return buf.getvalue().encode("utf-8-sig")

    def export_workbook_xlsx(self, snapshot: dict[str, Any]) -> bytes:
        """Export a multi-sheet reconciled executive workbook (.xlsx)."""
        wb = Workbook()

        # Sheet 1: KPI Summary
        ws_kpi = wb.active
        ws_kpi.title = "KPI_Summary"
        ws_kpi.append(["Metric", "Value", "Notes"])
        for row in [
            ("As-Of Date", snapshot["as_of_date"], ""),
            ("Reporting Month", snapshot["month_prefix"], ""),
            ("Owner Cost Tier", snapshot["owner_cost_tier"], ""),
            ("Total Stock Units", snapshot["total_stock_units"], ""),
            (f"Stock Value (Owner {snapshot['owner_cost_tier']})", _dec_str(snapshot["stock_value_owner_cost"]), "INR"),
            ("Stock Value (MRP)", _dec_str(snapshot["stock_value_mrp"]), "INR"),
            ("Low-Stock SKUs", snapshot["low_stock_count"], "Excludes threshold=0"),
            ("Pending Client Dues", _dec_str(snapshot["pending_client_dues"]), "Invoices + Opening Dues"),
            ("Pending Borrowed In", snapshot["pending_borrowed_count"], f"{snapshot['pending_borrowed_units']} units"),
            ("Pending Lent Out", snapshot["pending_lent_count"], f"{snapshot['pending_lent_units']} units"),
            ("Monthly Sales", _dec_str(snapshot["monthly_sales"]), "Active invoices only"),
            ("Monthly Collections", _dec_str(snapshot["monthly_collections"]), "Non-voided payments"),
            ("Monthly Gross Profit", _dec_str(snapshot["monthly_gross_profit"]), "Gross Profit (distinct from Net Profit)"),
        ]:
            ws_kpi.append(list(row))

        # Sheet 2: Stock Valuation
        ws_stk = wb.create_sheet("Stock_Valuation")
        ws_stk.append(
            [
                "stock_no",
                "category",
                "product_name",
                "current_stock",
                "min_threshold",
                "is_low_stock",
                "owner_unit_cost",
                "stock_value_owner_cost",
                "mrp",
                "stock_value_mrp",
            ]
        )
        for s in snapshot["stock_summary"]:
            ws_stk.append(
                [
                    s["stock_no"],
                    s["category"],
                    s["product_name"],
                    s["current_stock"],
                    s["min_threshold"],
                    "YES" if s["is_low_stock"] else "NO",
                    _dec_str(s["owner_unit_cost"]),
                    _dec_str(s["stock_value_owner_cost"]),
                    _dec_str(s["mrp"]),
                    _dec_str(s["stock_value_mrp"]),
                ]
            )

        # Sheet 3: Low-Stock Alerts
        ws_low = wb.create_sheet("Low_Stock_Alerts")
        ws_low.append(["stock_no", "product_name", "current_stock", "min_threshold"])
        for l in snapshot["low_stock_items"]:
            ws_low.append([l["stock_no"], l["product_name"], l["current_stock"], l["min_threshold"]])

        # Sheet 4: Due Client Payments
        ws_due = wb.create_sheet("Due_Client_Payments")
        ws_due.append(["obligation_id", "type", "client_name", "follow_up_date", "balance_due", "overdue"])
        for d in snapshot["due_client_follow_ups"]:
            ws_due.append(
                [
                    d["obligation_id"],
                    d["obligation_type"],
                    d["client_name"],
                    d["follow_up_date"],
                    _dec_str(d["balance_due"]),
                    "OVERDUE" if d["is_overdue"] else "DUE TODAY",
                ]
            )

        # Sheet 5: Due Team Exchanges
        ws_exg = wb.create_sheet("Due_Team_Exchanges")
        ws_exg.append(["exchange_id", "direction", "team_or_person_name", "stock_no", "qty", "return_follow_up_date", "overdue"])
        for e in snapshot["due_exchanges"]:
            ws_exg.append(
                [
                    e["exchange_id"],
                    e["direction"],
                    e["team_or_person_name"],
                    e["stock_no"],
                    e["qty"],
                    e["return_follow_up_date"],
                    "OVERDUE" if e["is_overdue"] else "DUE TODAY",
                ]
            )

        # Sheet 6: Monthly Invoices
        ws_inv = wb.create_sheet("Monthly_Sales")
        ws_inv.append(
            [
                "invoice_id",
                "sale_date",
                "client_name",
                "tier",
                "total_amount",
                "total_cost",
                "total_gross_profit",
                "total_paid",
                "balance_due",
                "status",
            ]
        )
        for inv in snapshot["monthly_invoices"]:
            ws_inv.append(
                [
                    inv["invoice_id"],
                    inv["sale_date"],
                    inv["client_name"],
                    inv["customer_discount_tier"],
                    _dec_str(inv["total_amount"]),
                    _dec_str(inv["total_cost"]),
                    _dec_str(inv["total_gross_profit"]),
                    _dec_str(inv["total_paid"]),
                    _dec_str(inv["balance_due"]),
                    inv["status"],
                ]
            )

        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()
