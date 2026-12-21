"""Executive Dashboard & Reports UI (F08-T03)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pandas as pd
import streamlit as st

from dashboard_service import DashboardService


def _format_inr(amount: Decimal) -> str:
    return f"₹{amount:,.2f}"


def render_dashboard_view(
    dashboard_service: DashboardService,
    *,
    owner_cost_tier: str = "50%",
) -> None:
    """Render the reconciled executive Dashboard & Reports screen."""
    st.title("Executive Dashboard & Reports")
    st.caption(
        "Live reconciliation across Stock, Sales, Payments & Inter-Team Exchanges | "
        "**Gross Profit** is distinct from Net Profit (expenses out of scope in V1)."
    )

    f1, f2, f3, f4 = st.columns([1.2, 1.0, 1.1, 1.2])
    as_of = f1.date_input("As-Of Date", value=date.today(), key="dash_as_of_date")
    month_prefix = f2.text_input(
        "Reporting Month (YYYY-MM)",
        value=as_of.isoformat()[:7],
        key="dash_month_prefix",
    ).strip()
    if len(month_prefix) != 7 or month_prefix[4] != "-":
        st.warning("Using As-Of Date month because Reporting Month must match `YYYY-MM`.")
        month_prefix = as_of.isoformat()[:7]

    snapshot = dashboard_service.get_dashboard_snapshot(
        as_of_date=as_of,
        month_prefix=month_prefix,
        owner_cost_tier=owner_cost_tier,
    )

    f3.download_button(
        "Export KPI Summary (.csv)",
        data=dashboard_service.export_summary_csv(snapshot),
        file_name=f"herbalife_kpi_{month_prefix}.csv",
        mime="text/csv",
        use_container_width=True,
    )
    f4.download_button(
        "Export Full Report (.xlsx)",
        data=dashboard_service.export_workbook_xlsx(snapshot),
        file_name=f"herbalife_report_{month_prefix}.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        use_container_width=True,
    )

    # Row 1: Inventory & Receivables
    st.markdown("#### Inventory & Client Receivables")
    r1c1, r1c2, r1c3, r1c4 = st.columns(4)
    r1c1.metric("Total Stock Units", f"{snapshot['total_stock_units']}")
    r1c2.metric(
        f"Stock Value (Owner {owner_cost_tier})",
        _format_inr(snapshot["stock_value_owner_cost"]),
    )
    r1c3.metric("Stock Value (MRP)", _format_inr(snapshot["stock_value_mrp"]))
    r1c4.metric(
        "Low-Stock SKUs",
        f"{snapshot['low_stock_count']}",
        help="Excludes SKUs with min_threshold = 0 (alerts disabled).",
    )

    # Row 2: Monthly Financial Performance & Exchanges
    st.markdown(f"#### Monthly Performance ({month_prefix}) & Exchanges")
    r2c1, r2c2, r2c3, r2c4 = st.columns(4)
    r2c1.metric(
        "Monthly Sales",
        _format_inr(snapshot["monthly_sales"]),
        help=f"{snapshot['monthly_invoice_count']} active invoice(s); excludes reversed invoices & opening dues.",
    )
    r2c2.metric(
        "Monthly Collections",
        _format_inr(snapshot["monthly_collections"]),
        help="Includes non-voided initial + subsequent payments (including opening due collections).",
    )
    r2c3.metric(
        "Monthly Gross Profit",
        _format_inr(snapshot["monthly_gross_profit"]),
        help="Gross Profit = Qty × (Selling Price − Owner Unit Cost). Distinct from Net Profit.",
    )
    r2c4.metric(
        "Pending Client Dues",
        _format_inr(snapshot["pending_client_dues"]),
        help=(
            f"Invoices: {_format_inr(snapshot['invoice_pending_due'])} | "
            f"Opening Dues: {_format_inr(snapshot['opening_pending_due'])}"
        ),
    )

    r3c1, r3c2, r3c3, r3c4 = st.columns(4)
    r3c1.metric(
        "Pending Borrowed In",
        f"{snapshot['pending_borrowed_count']} ({snapshot['pending_borrowed_units']} units)",
    )
    r3c2.metric(
        "Pending Lent Out",
        f"{snapshot['pending_lent_count']} ({snapshot['pending_lent_units']} units)",
    )
    r3c3.metric(
        "Due Client Follow-Ups",
        f"{snapshot['due_client_follow_ups_count']} ({snapshot['overdue_client_follow_ups_count']} overdue)",
    )
    r3c4.metric(
        "Due Team Returns",
        f"{snapshot['due_exchanges_count']} ({snapshot['overdue_exchanges_count']} overdue)",
    )

    # Action Queues
    st.markdown("#### Today's Action Queue")
    tab_low, tab_due_pay, tab_due_exg = st.tabs(
        [
            f"Low-Stock Alerts ({snapshot['low_stock_count']})",
            f"Due Client Payments ({snapshot['due_client_follow_ups_count']})",
            f"Due Team Returns ({snapshot['due_exchanges_count']})",
        ]
    )

    with tab_low:
        low_items = snapshot["low_stock_items"]
        if not low_items:
            st.success("All monitored SKUs are above reorder threshold.")
        else:
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "Stock No.": i["stock_no"],
                            "Category": i["category"],
                            "Product": i["product_name"],
                            "Current Stock": i["current_stock"],
                            "Min Threshold": i["min_threshold"],
                            f"Owner Cost ({owner_cost_tier})": _format_inr(i["owner_unit_cost"]),
                        }
                        for i in low_items
                    ]
                ),
                use_container_width=True,
                hide_index=True,
            )

    with tab_due_pay:
        due_pay = snapshot["due_client_follow_ups"]
        if not due_pay:
            st.success(f"No client payment follow-ups due on or before {snapshot['as_of_date']}.")
        else:
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "Urgency": "OVERDUE" if d["is_overdue"] else "DUE TODAY",
                            "Follow-Up Date": d["follow_up_date"],
                            "Client": d["client_name"],
                            "Obligation ID": d["obligation_id"],
                            "Type": d["obligation_type"],
                            "Balance Due": _format_inr(d["balance_due"]),
                            "Status": d["status"],
                        }
                        for d in due_pay
                    ]
                ),
                use_container_width=True,
                hide_index=True,
            )

    with tab_due_exg:
        due_exg = snapshot["due_exchanges"]
        if not due_exg:
            st.success(f"No inter-team return follow-ups due on or before {snapshot['as_of_date']}.")
        else:
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "Urgency": "OVERDUE" if e["is_overdue"] else "DUE TODAY",
                            "Return Date": e["return_follow_up_date"],
                            "Direction": e["direction"],
                            "Team / Person": e["team_or_person_name"],
                            "Stock No.": e["stock_no"],
                            "Qty": e["qty"],
                            "Expected Value": _format_inr(e["expected_total_value"]),
                        }
                        for e in due_exg
                    ]
                ),
                use_container_width=True,
                hide_index=True,
            )

    # Charts
    ch1, ch2 = st.columns(2)
    with ch1:
        st.markdown("#### Monthly Sales, Collections & Gross Profit")
        trends = snapshot["monthly_trends"]
        if not trends:
            st.caption("No monthly sales or collections recorded yet.")
        else:
            trend_df = pd.DataFrame(
                [
                    {
                        "Month": t["month"],
                        "Sales": float(t["sales"]),
                        "Collections": float(t["collections"]),
                        "Gross Profit": float(t["gross_profit"]),
                    }
                    for t in trends
                ]
            ).set_index("Month")
            st.bar_chart(trend_df)

    with ch2:
        st.markdown(f"#### Stock Value by Category (Owner {owner_cost_tier})")
        cats = [c for c in snapshot["category_breakdown"] if c["units"] > 0]
        if not cats:
            st.caption("Add stock in Inventory & Stock to visualize category values.")
        else:
            cat_df = pd.DataFrame(
                [
                    {
                        "Category": c["category"],
                        "Owner Cost Value": float(c["owner_value"]),
                        "MRP Value": float(c["mrp_value"]),
                    }
                    for c in cats
                ]
            ).set_index("Category")
            st.bar_chart(cat_df)
