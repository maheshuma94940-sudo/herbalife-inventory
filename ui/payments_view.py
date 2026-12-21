"""Receivables, Subsequent Collections, Follow-Ups & Opening Dues UI (F06-T03)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pandas as pd
import streamlit as st

from payments_service import (
    OpeningDuesImportError,
    PaymentsError,
    PaymentsService,
    ReceivableNotFoundError,
)
from sales_service import OverpaymentError, SalesService, VALID_PAYMENT_MODES
from storage import (
    DuplicateIdempotencyError,
    SchemaValidationError,
    StorageError,
    parse_bool,
    to_decimal,
)


def _format_inr(amount: Decimal) -> str:
    return f"₹{amount:,.2f}"


def _render_pending_and_collections_tab(
    payments_service: PaymentsService,
    sales_service: SalesService,
) -> None:
    f1, f2, f3 = st.columns([1.2, 1.4, 1.4])
    only_open = f1.checkbox("Show Open Dues Only", value=True, key="pay_only_open")
    type_filter = f2.selectbox(
        "Obligation Type",
        options=["All", "INVOICE", "OPENING_DUE"],
        index=0,
        key="pay_type_filter",
    )
    clients = sales_service.list_clients()
    client_opts = ["All", *[c["client_id"] for c in clients]]
    client_labels = {
        "All": "All Clients",
        **{c["client_id"]: f"{c['name']} ({c['client_id']})" for c in clients},
    }
    client_filter = f3.selectbox(
        "Client Filter",
        options=client_opts,
        format_func=lambda cid: client_labels.get(cid, cid),
        key="pay_client_filter",
    )

    receivables = payments_service.list_receivables(
        client_id=None if client_filter == "All" else client_filter,
        only_open=only_open,
        obligation_type=type_filter,
    )

    if receivables:
        df = pd.DataFrame(
            [
                {
                    "Obligation ID": r["obligation_id"],
                    "Type": r["obligation_type"],
                    "Client": r["client_name"],
                    "Origin Date": r["origin_date"],
                    "Original Amount": _format_inr(r["original_amount"]),
                    "Total Paid": _format_inr(r["total_paid"]),
                    "Balance Due": _format_inr(r["balance_due"]),
                    "Status": r["status"],
                    "Follow-Up Date": r["follow_up_date"],
                }
                for r in receivables
            ]
        )
        st.dataframe(df, use_container_width=True, hide_index=True)
    else:
        st.info("No receivables match the selected filters.")

    open_items = payments_service.list_receivables(only_open=True)
    if not open_items:
        st.success("All client receivables are currently settled (₹0.00 pending).")
        return

    open_map = {r["obligation_id"]: r for r in open_items}
    col_collect, col_reschedule = st.columns([1.6, 1.0])

    with col_collect:
        st.markdown("#### Record Subsequent Collection")
        sel_id = st.selectbox(
            "Select Open Invoice / Opening Due",
            options=list(open_map.keys()),
            format_func=lambda oid: (
                f"{oid} [{open_map[oid]['obligation_type']}] — "
                f"{open_map[oid]['client_name']} | Due: {_format_inr(open_map[oid]['balance_due'])}"
            ),
            key="pay_collect_select",
        )
        target = open_map[sel_id]

        with st.form("record_collection_form"):
            c1, c2 = st.columns(2)
            amt_str = c1.text_input(
                "Amount Collected (₹)",
                value=format(target["balance_due"], "f"),
                help=f"Maximum allowed: {_format_inr(target['balance_due'])}",
            )
            mode = c2.selectbox("Payment Mode", options=list(VALID_PAYMENT_MODES), index=0)

            c3, c4 = st.columns(2)
            pay_date = c3.date_input("Payment Date", value=date.today())
            update_fup = c4.checkbox("Set/Update Next Follow-Up Date", value=False)
            next_fup = st.date_input(
                "Next Follow-Up Date (if partial balance remains)",
                value=date.today(),
                disabled=not update_fup,
            )
            notes = st.text_input("Notes (optional)")

            if st.form_submit_button("Record Collection", type="primary"):
                try:
                    amt_dec = to_decimal(amt_str, field_name="Amount Collected")
                    res = payments_service.record_collection(
                        sel_id,
                        amount=amt_dec,
                        payment_mode=mode,
                        payment_date=pay_date,
                        follow_up_date=next_fup if update_fup else None,
                        notes=notes,
                    )
                    st.success(
                        f"Collected **{_format_inr(res['paid_now'])}** for **`{res['obligation_id']}`** "
                        f"| New Balance: **{_format_inr(res['balance_due'])}** (**{res['status']}**)"
                    )
                    st.rerun()
                except (
                    OverpaymentError,
                    PaymentsError,
                    ReceivableNotFoundError,
                    DuplicateIdempotencyError,
                    SchemaValidationError,
                    StorageError,
                ) as exc:
                    st.error(f"Could not record collection: {exc}")

    with col_reschedule:
        st.markdown("#### Reschedule Follow-Up")
        fup_id = st.selectbox(
            "Select Obligation",
            options=list(open_map.keys()),
            format_func=lambda oid: f"{oid} — {open_map[oid]['client_name']} (Current: {open_map[oid]['follow_up_date'] or 'None'})",
            key="pay_fup_select",
        )
        with st.form("reschedule_fup_form"):
            new_date = st.date_input("New Follow-Up Date", value=date.today())
            clear_fup = st.checkbox("Clear Follow-Up Date", value=False)
            if st.form_submit_button("Update Follow-Up"):
                try:
                    updated = payments_service.update_follow_up_date(
                        fup_id,
                        "" if clear_fup else new_date,
                    )
                    st.success(
                        f"Follow-up updated for **`{updated['obligation_id']}`** → "
                        f"`{updated['follow_up_date'] or 'Cleared'}`."
                    )
                    st.rerun()
                except (PaymentsError, ReceivableNotFoundError, StorageError) as exc:
                    st.error(f"Could not update follow-up: {exc}")


def _render_follow_ups_tab(payments_service: PaymentsService) -> None:
    anchor_date = st.date_input(
        "Check Follow-Ups Due On or Before",
        value=date.today(),
        key="pay_due_anchor_date",
    )
    due_items = payments_service.get_due_follow_ups(as_of_date=anchor_date)
    if not due_items:
        st.success(f"No client payment follow-ups due on or before {anchor_date.isoformat()}.")
        return

    df = pd.DataFrame(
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
            for d in due_items
        ]
    )
    st.dataframe(df, use_container_width=True, hide_index=True)


def _render_opening_dues_tab(
    payments_service: PaymentsService,
    sales_service: SalesService,
) -> None:
    st.info(
        "**Zero-Impact Guarantee:** Opening dues record pre-existing client balances in "
        "`Payments_Ledger` only — they **never** affect Sales, Gross Profit, or Stock."
    )

    col_manual, col_bulk = st.columns(2)
    with col_manual:
        st.markdown("#### Manual Opening Due Entry")
        clients = sales_service.list_clients()
        if not clients:
            st.warning("Add a client in **Sales & Billing → Client Directory** or use Bulk Excel/CSV import on the right.")
        else:
            cmap = {c["client_id"]: c for c in clients}
            with st.form("manual_opening_due_form", clear_on_submit=True):
                cid = st.selectbox(
                    "Client",
                    options=list(cmap.keys()),
                    format_func=lambda k: f"{cmap[k]['name']} ({k})",
                )
                due_str = st.text_input("Opening Due Amount (₹) *", placeholder="e.g. 2500")
                as_of = st.date_input("As-Of Date", value=date.today())
                has_fup = st.checkbox("Set Follow-Up Date", value=True)
                fup_date = st.date_input("Follow-Up Date", value=date.today(), disabled=not has_fup)
                notes = st.text_input("Notes (optional)", placeholder="Pre-app balance")

                if st.form_submit_button("Add Opening Due", type="primary"):
                    try:
                        amt = to_decimal(due_str, field_name="Opening Due Amount")
                        created = payments_service.create_opening_due(
                            client_id=cid,
                            due_amount=amt,
                            as_of_date=as_of,
                            follow_up_date=fup_date if has_fup else "",
                            notes=notes,
                        )
                        st.success(
                            f"Recorded Opening Due **`{created['obligation_id']}`** for "
                            f"**{created['client_name']}**: **{_format_inr(created['balance_due'])}**"
                        )
                        st.rerun()
                    except (
                        PaymentsError,
                        DuplicateIdempotencyError,
                        SchemaValidationError,
                        StorageError,
                    ) as exc:
                        st.error(f"Could not add opening due: {exc}")

    with col_bulk:
        st.markdown("#### Bulk Opening Dues (Excel / CSV)")
        d1, d2 = st.columns(2)
        d1.download_button(
            "Download Excel Template (.xlsx)",
            data=payments_service.generate_opening_dues_xlsx_template(),
            file_name="herbalife_opening_dues_template.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            use_container_width=True,
        )
        d2.download_button(
            "Download CSV Template (.csv)",
            data=payments_service.generate_opening_dues_csv_template(),
            file_name="herbalife_opening_dues_template.csv",
            mime="text/csv",
            use_container_width=True,
        )

        uploaded = st.file_uploader(
            "Upload Filled Opening Dues File (.xlsx or .csv)",
            type=["xlsx", "csv"],
            key="opd_bulk_upload",
        )
        batch_key = st.text_input(
            "Import Batch Key (prevents duplicate imports)",
            value=f"OPD-{date.today().isoformat()}",
            key="opd_batch_key",
        )
        if uploaded is not None:
            try:
                parsed = payments_service.parse_opening_dues_file(uploaded.getvalue(), uploaded.name)
                st.success(f"Validated **{len(parsed)}** row(s) cleanly.")
                st.dataframe(
                    pd.DataFrame(
                        [
                            {
                                "Client": r["client_name"],
                                "Phone": r["phone"],
                                "Tier": r["default_discount_tier"],
                                "Opening Due": _format_inr(r["opening_due_amount"]),
                                "Follow-Up": r["follow_up_date"],
                                "Notes": r["notes"],
                            }
                            for r in parsed
                        ]
                    ),
                    use_container_width=True,
                    hide_index=True,
                )
                if st.button("Import Opening Dues", type="primary", use_container_width=True):
                    res = payments_service.import_opening_dues_rows(
                        parsed,
                        batch_key=batch_key,
                        as_of_date=date.today(),
                    )
                    st.success(
                        f"Imported **{res['imported_count']}** opening due(s) "
                        f"totaling **{_format_inr(res['total_due_imported'])}** "
                        f"(new clients created: {res['clients_created']})."
                    )
                    st.rerun()
            except (
                OpeningDuesImportError,
                DuplicateIdempotencyError,
                PaymentsError,
                StorageError,
            ) as exc:
                st.error(str(exc))


def _render_ledger_tab(payments_service: PaymentsService) -> None:
    include_voided = st.checkbox("Include Voided Entries", value=True, key="pay_ledger_inc_voided")
    rows = payments_service.list_payment_history(include_voided=include_voided)
    if not rows:
        st.info("No payment ledger entries recorded yet.")
        return

    df = pd.DataFrame(
        [
            {
                "Payment ID": r["payment_id"],
                "Date": r["payment_date"],
                "Entry Type": r["entry_type"],
                "Obligation ID": r["invoice_id"],
                "Client": r["client_name"],
                "Paid": _format_inr(to_decimal(r["paid_amount"])),
                "Remaining / Due": _format_inr(to_decimal(r["due_amount"])),
                "Mode": r["payment_mode"],
                "Follow-Up": r["follow_up_date"],
                "Voided": r["is_voided"],
                "Notes": r["notes"],
            }
            for r in rows
        ]
    )
    st.dataframe(df, use_container_width=True, hide_index=True)

    active_rows = [r for r in rows if not parse_bool(r.get("is_voided", "FALSE"))]
    if active_rows:
        st.markdown("#### Audit Void a Payment Entry (No Hard Deletes)")
        pmap = {r["payment_id"]: r for r in active_rows}
        with st.form("void_payment_form"):
            v1, v2 = st.columns([2, 1.5])
            target_pid = v1.selectbox(
                "Select Active Entry to Void",
                options=list(pmap.keys()),
                format_func=lambda pid: (
                    f"{pid} | {pmap[pid]['entry_type']} | {pmap[pid]['client_name']} | "
                    f"{pmap[pid]['invoice_id']}"
                ),
            )
            reason = v2.text_input("Reason (optional)", placeholder="e.g. Duplicate payment entry")
            if st.form_submit_button("Void Entry"):
                try:
                    payments_service.void_payment(target_pid, reason=reason)
                    st.success(f"Voided **`{target_pid}`** cleanly (audit trail preserved).")
                    st.rerun()
                except (PaymentsError, StorageError) as exc:
                    st.error(f"Could not void entry: {exc}")


def render_payments_view(
    payments_service: PaymentsService,
    sales_service: SalesService,
) -> None:
    """Render the Payments & Dues workspace."""
    st.title("Payments & Client Dues")
    st.caption(
        "Receivables ledger (Invoices + Opening Dues) | Overpayment strictly blocked | "
        "Follow-up tracking & audit-safe voiding"
    )

    summary = payments_service.get_receivables_summary(as_of_date=date.today())
    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Total Pending Dues", _format_inr(summary["total_pending_due"]))
    k2.metric("Invoice Dues", _format_inr(summary["invoice_pending_due"]))
    k3.metric("Opening Dues", _format_inr(summary["opening_pending_due"]))
    k4.metric(
        "Due / Overdue Follow-Ups",
        f"{summary['due_follow_ups_count']} ({summary['overdue_count']} overdue)",
    )

    tab_pending, tab_fup, tab_opening, tab_ledger = st.tabs(
        [
            "Pending Dues & Collections",
            "Due & Overdue Follow-Ups",
            "Opening Dues (Manual / Excel)",
            "Payment Ledger & Void",
        ]
    )
    with tab_pending:
        _render_pending_and_collections_tab(payments_service, sales_service)
    with tab_fup:
        _render_follow_ups_tab(payments_service)
    with tab_opening:
        _render_opening_dues_tab(payments_service, sales_service)
    with tab_ledger:
        _render_ledger_tab(payments_service)
