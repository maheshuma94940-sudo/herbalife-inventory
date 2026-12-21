"""Inter-Team Borrowed/Lent Exchanges & Settlements UI (F07-T03)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pandas as pd
import streamlit as st

from catalog_data import CATALOG_BY_SKU, CATALOG_PRODUCTS
from exchanges_service import (
    AlreadySettledError,
    EXCHANGE_STATUSES,
    ExchangeError,
    ExchangeNotFoundError,
    ExchangesService,
    VALID_DIRECTIONS,
    VALID_SETTLEMENT_MODES,
)
from inventory_service import InsufficientStockError, InventoryService
from storage import (
    DuplicateIdempotencyError,
    SchemaValidationError,
    StorageError,
    to_decimal,
)


DIRECTION_LABELS: dict[str, str] = {
    "BORROWED_IN": "BORROWED_IN (+Stock)",
    "LENT_OUT": "LENT_OUT (-Stock)",
}

MODE_LABELS: dict[str, str] = {
    "STOCK_REPLACEMENT": "STOCK_REPLACEMENT (Physical Stock Return)",
    "CASH_PAYMENT": "CASH_PAYMENT (Zero Stock Change)",
}


def _format_inr(amount: Decimal) -> str:
    return f"₹{amount:,.2f}"


def _sku_label(stock_no: str) -> str:
    prod = CATALOG_BY_SKU[stock_no]
    return f"{prod.stock_no} — {prod.product_name}"


def _render_pending_and_settle_tab(exchanges_service: ExchangesService) -> None:
    pending = exchanges_service.list_exchanges(status="PENDING")
    if not pending:
        st.success("No pending inter-team exchanges right now.")
        return

    df = pd.DataFrame(
        [
            {
                "Exchange ID": r["exchange_id"],
                "Date": r["exchange_date"],
                "Direction": r["direction"],
                "Team / Person": r["team_or_person_name"],
                "Phone": r["phone"],
                "Stock No.": r["stock_no"],
                "Qty": r["qty"],
                "Expected Value": _format_inr(r["expected_total_value"]),
                "Preferred Mode": r["settlement_mode"],
                "Return Follow-Up": r["return_follow_up_date"],
            }
            for r in pending
        ]
    )
    st.dataframe(df, use_container_width=True, hide_index=True)

    pmap = {r["exchange_id"]: r for r in pending}
    col_settle, col_fup = st.columns([1.6, 1.0])

    with col_settle:
        st.markdown("#### Settle Pending Exchange")
        sel_id = st.selectbox(
            "Select Exchange to Settle",
            options=list(pmap.keys()),
            format_func=lambda eid: (
                f"{eid} [{pmap[eid]['direction']}] — {pmap[eid]['team_or_person_name']} "
                f"| {pmap[eid]['stock_no']} × {pmap[eid]['qty']}"
            ),
            key="exg_settle_select",
        )
        target = pmap[sel_id]
        default_mode_idx = (
            VALID_SETTLEMENT_MODES.index(target["settlement_mode"])
            if target["settlement_mode"] in VALID_SETTLEMENT_MODES
            else 0
        )

        with st.form("settle_exchange_form"):
            mode = st.selectbox(
                "Settlement Mode",
                options=list(VALID_SETTLEMENT_MODES),
                index=default_mode_idx,
                format_func=lambda m: MODE_LABELS.get(m, m),
            )
            if mode == "STOCK_REPLACEMENT":
                effect = (
                    f"Deducts **{target['qty']}** unit(s) of `{target['stock_no']}` (return borrowed stock)."
                    if target["direction"] == "BORROWED_IN"
                    else f"Adds **{target['qty']}** unit(s) of `{target['stock_no']}` (receive lent stock back)."
                )
            else:
                effect = "Closes obligation with **zero stock movement**."
            st.caption(f"Stock Effect: {effect}")

            settled_date = st.date_input("Settled Date", value=date.today())
            notes = st.text_input("Settlement Notes (optional)", placeholder="e.g. Returned sealed canister / UPI ref")

            if st.form_submit_button("Confirm Settlement", type="primary"):
                try:
                    settled = exchanges_service.settle_exchange(
                        sel_id,
                        settlement_mode=mode,
                        settled_date=settled_date,
                        settlement_notes=notes,
                    )
                    st.success(
                        f"Exchange **`{settled['exchange_id']}`** marked **SETTLED** "
                        f"via `{settled['settlement_mode']}`."
                    )
                    st.rerun()
                except (
                    AlreadySettledError,
                    InsufficientStockError,
                    ExchangeError,
                    ExchangeNotFoundError,
                    StorageError,
                ) as exc:
                    st.error(f"Could not settle exchange: {exc}")

    with col_fup:
        st.markdown("#### Reschedule Return Follow-Up")
        fup_id = st.selectbox(
            "Select Exchange",
            options=list(pmap.keys()),
            format_func=lambda eid: (
                f"{eid} — {pmap[eid]['team_or_person_name']} "
                f"(Current: {pmap[eid]['return_follow_up_date'] or 'None'})"
            ),
            key="exg_fup_select",
        )
        with st.form("exg_reschedule_fup_form"):
            new_date = st.date_input("New Return Follow-Up Date", value=date.today())
            clear_date = st.checkbox("Clear Return Follow-Up Date", value=False)
            if st.form_submit_button("Update Follow-Up"):
                try:
                    updated = exchanges_service.update_return_follow_up_date(
                        fup_id,
                        "" if clear_date else new_date,
                    )
                    st.success(
                        f"Return follow-up updated for **`{updated['exchange_id']}`** → "
                        f"`{updated['return_follow_up_date'] or 'Cleared'}`."
                    )
                    st.rerun()
                except (AlreadySettledError, ExchangeError, StorageError) as exc:
                    st.error(f"Could not update follow-up: {exc}")


def _render_record_exchange_tab(
    exchanges_service: ExchangesService,
    inventory_service: InventoryService,
    *,
    owner_cost_tier: str,
) -> None:
    balances = inventory_service.get_stock_balances()
    sku_options = [p.stock_no for p in CATALOG_PRODUCTS]

    c1, c2 = st.columns([1.2, 2.2])
    direction = c1.selectbox(
        "Exchange Direction",
        options=list(VALID_DIRECTIONS),
        format_func=lambda d: DIRECTION_LABELS.get(d, d),
        key="exg_rec_direction",
    )
    stock_no = c2.selectbox(
        "Product (Stock No.)",
        options=sku_options,
        format_func=lambda s: f"{_sku_label(s)} [Stock: {balances.get(s, 0)}]",
        key="exg_rec_sku",
    )

    picked = CATALOG_BY_SKU[stock_no]
    default_unit_val = picked.price_for_tier(owner_cost_tier)
    st.caption(
        f"Available Stock: **{balances.get(stock_no, 0)}** | "
        f"Official Owner Cost ({owner_cost_tier}): **{_format_inr(default_unit_val)}**"
    )

    with st.form("record_exchange_form", clear_on_submit=True):
        r1, r2, r3 = st.columns([2, 1.5, 1])
        party_name = r1.text_input("Team / Person Name *", placeholder="e.g. Ravi Wellness Team")
        phone = r2.text_input("Phone (optional)")
        qty = r3.number_input("Quantity *", min_value=1, step=1, value=1)

        r4, r5, r6 = st.columns([1.5, 1.2, 1.2])
        settlement_mode = r4.selectbox(
            "Planned Settlement Mode",
            options=list(VALID_SETTLEMENT_MODES),
            format_func=lambda m: MODE_LABELS.get(m, m),
        )
        unit_val_str = r5.text_input(
            "Expected Unit Value (₹)",
            value=format(default_unit_val, "f"),
            help="Defaults to official Owner Cost Tier price.",
        )
        ex_date = r6.date_input("Exchange Date", value=date.today())

        r7, r8 = st.columns([1, 2])
        has_fup = r7.checkbox("Set Return Follow-Up Date", value=True)
        fup_date = r8.date_input("Return Follow-Up Date", value=date.today(), disabled=not has_fup)

        if st.form_submit_button("Record Inter-Team Exchange", type="primary"):
            try:
                unit_dec = to_decimal(unit_val_str, field_name="Expected Unit Value")
                created = exchanges_service.record_exchange(
                    direction=direction,
                    team_or_person_name=party_name,
                    phone=phone,
                    stock_no=stock_no,
                    qty=int(qty),
                    settlement_mode=settlement_mode,
                    expected_unit_value=unit_dec,
                    exchange_date=ex_date,
                    return_follow_up_date=fup_date if has_fup else "",
                    owner_cost_tier=owner_cost_tier,
                )
                st.success(
                    f"Recorded **`{created['exchange_id']}`** ({created['direction']}) — "
                    f"{created['stock_no']} × {created['qty']} with **{created['team_or_person_name']}** "
                    f"| Expected Value: **{_format_inr(created['expected_total_value'])}**"
                )
                st.rerun()
            except (
                InsufficientStockError,
                DuplicateIdempotencyError,
                ExchangeError,
                SchemaValidationError,
                StorageError,
            ) as exc:
                st.error(f"Could not record exchange: {exc}")


def _render_due_returns_tab(exchanges_service: ExchangesService) -> None:
    anchor = st.date_input(
        "Check Return Follow-Ups Due On or Before",
        value=date.today(),
        key="exg_due_anchor_date",
    )
    due_items = exchanges_service.get_due_exchanges(as_of_date=anchor)
    if not due_items:
        st.success(f"No inter-team return follow-ups due on or before {anchor.isoformat()}.")
        return

    df = pd.DataFrame(
        [
            {
                "Urgency": "OVERDUE" if d["is_overdue"] else "DUE TODAY",
                "Return Follow-Up": d["return_follow_up_date"],
                "Direction": d["direction"],
                "Team / Person": d["team_or_person_name"],
                "Stock No.": d["stock_no"],
                "Qty": d["qty"],
                "Expected Value": _format_inr(d["expected_total_value"]),
                "Mode": d["settlement_mode"],
                "Exchange ID": d["exchange_id"],
            }
            for d in due_items
        ]
    )
    st.dataframe(df, use_container_width=True, hide_index=True)


def _render_history_tab(exchanges_service: ExchangesService) -> None:
    f1, f2, f3 = st.columns([1.1, 1.2, 2.0])
    status_f = f1.selectbox("Status", options=["All", *EXCHANGE_STATUSES], index=0, key="exg_hist_status")
    dir_f = f2.selectbox("Direction", options=["All", *VALID_DIRECTIONS], index=0, key="exg_hist_dir")
    search = f3.text_input("Search Team / Phone / SKU / ID", key="exg_hist_search")

    rows = exchanges_service.list_exchanges(status=status_f, direction=dir_f, search_query=search)
    if not rows:
        st.info("No exchanges match the selected filters.")
        return

    df = pd.DataFrame(
        [
            {
                "Exchange ID": r["exchange_id"],
                "Date": r["exchange_date"],
                "Direction": r["direction"],
                "Team / Person": r["team_or_person_name"],
                "Stock No.": r["stock_no"],
                "Qty": r["qty"],
                "Expected Value": _format_inr(r["expected_total_value"]),
                "Mode": r["settlement_mode"],
                "Status": r["status"],
                "Settled Date": r["settled_date"],
                "Notes": r["settlement_notes"],
            }
            for r in rows
        ]
    )
    st.dataframe(df, use_container_width=True, hide_index=True)


def render_exchanges_view(
    exchanges_service: ExchangesService,
    inventory_service: InventoryService,
    *,
    owner_cost_tier: str = "50%",
) -> None:
    """Render the Inter-Team Stock Exchanges workspace."""
    st.title("Inter-Team Stock Exchanges")
    st.caption(
        "`BORROWED_IN` (+stock) & `LENT_OUT` (-stock) | "
        "`STOCK_REPLACEMENT` reverses physical stock | `CASH_PAYMENT` closes with zero stock change"
    )

    summary = exchanges_service.get_exchanges_summary(as_of_date=date.today())
    k1, k2, k3, k4 = st.columns(4)
    k1.metric(
        "Pending Borrowed In",
        f"{summary['pending_borrowed_count']} ({summary['pending_borrowed_units']} units)",
    )
    k2.metric(
        "Pending Lent Out",
        f"{summary['pending_lent_count']} ({summary['pending_lent_units']} units)",
    )
    k3.metric(
        "Borrowed / Lent Value",
        f"{_format_inr(summary['pending_borrowed_value'])} / {_format_inr(summary['pending_lent_value'])}",
    )
    k4.metric(
        "Due / Overdue Returns",
        f"{summary['due_follow_ups_count']} ({summary['overdue_count']} overdue)",
    )

    tab_pending, tab_record, tab_due, tab_history = st.tabs(
        [
            "Pending & Settle",
            "Record Exchange",
            "Due & Overdue Returns",
            "Full History",
        ]
    )
    with tab_pending:
        _render_pending_and_settle_tab(exchanges_service)
    with tab_record:
        _render_record_exchange_tab(
            exchanges_service,
            inventory_service,
            owner_cost_tier=owner_cost_tier,
        )
    with tab_due:
        _render_due_returns_tab(exchanges_service)
    with tab_history:
        _render_history_tab(exchanges_service)
