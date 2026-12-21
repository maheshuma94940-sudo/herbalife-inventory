"""Clients, Multi-Item Billing, Invoice History & Linked Reversals UI (F05-T03)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

import pandas as pd
import streamlit as st

from catalog_data import CATALOG_BY_SKU, CATALOG_PRODUCTS, CUSTOMER_DISCOUNT_TIERS
from inventory_service import InsufficientStockError, InventoryService
from sales_service import (
    INVOICE_STATUSES,
    InvoiceReversalError,
    OverpaymentError,
    SalesError,
    SalesService,
    VALID_PAYMENT_MODES,
)
from storage import DuplicateIdempotencyError, SchemaValidationError, StorageError, to_decimal


CART_STATE_KEY = "sales_cart_lines"


def _format_inr(amount: Decimal) -> str:
    return f"₹{amount:,.2f}"


def _sku_display(stock_no: str) -> str:
    prod = CATALOG_BY_SKU[stock_no]
    return f"{prod.stock_no} — {prod.product_name}"


def _render_new_invoice_tab(
    sales_service: SalesService,
    inventory_service: InventoryService,
    *,
    owner_cost_tier: str,
) -> None:
    # Quick-add client expander so billing never hits a dead end
    with st.expander("Quick Add New Client", expanded=False):
        with st.form("quick_add_client_form", clear_on_submit=True):
            qc1, qc2, qc3 = st.columns([2, 1.5, 1.5])
            q_name = qc1.text_input("Client Name *")
            q_phone = qc2.text_input("Phone (optional)")
            q_tier = qc3.selectbox("Default Discount Tier", options=list(CUSTOMER_DISCOUNT_TIERS), index=0)
            q_notes = st.text_input("Notes (optional)")
            if st.form_submit_button("Add Client"):
                try:
                    created = sales_service.create_client(
                        name=q_name,
                        phone=q_phone,
                        default_discount_tier=q_tier,
                        notes=q_notes,
                    )
                    st.success(f"Added client **{created['name']}** (`{created['client_id']}`).")
                    st.rerun()
                except (SalesError, StorageError) as exc:
                    st.error(f"Could not add client: {exc}")

    clients = sales_service.list_clients()
    if not clients:
        st.info("No clients yet. Use **Quick Add New Client** above or the **Client Directory** tab to add one first.")
        return

    client_map = {c["client_id"]: c for c in clients}
    client_ids = list(client_map.keys())

    c_col1, c_col2, c_col3 = st.columns([2, 1.5, 1])
    selected_client_id = c_col1.selectbox(
        "Client",
        options=client_ids,
        format_func=lambda cid: f"{client_map[cid]['name']} ({cid})",
    )
    selected_client = client_map[selected_client_id]
    default_tier_idx = (
        CUSTOMER_DISCOUNT_TIERS.index(selected_client["default_discount_tier"])
        if selected_client["default_discount_tier"] in CUSTOMER_DISCOUNT_TIERS
        else 0
    )
    customer_tier = c_col2.selectbox(
        "Customer Discount Tier",
        options=list(CUSTOMER_DISCOUNT_TIERS),
        index=default_tier_idx,
        key=f"inv_tier_{selected_client_id}",
    )
    sale_date_val = c_col3.date_input("Sale Date", value=date.today(), key="inv_sale_date")

    st.markdown("#### Add Line Item")
    balances = inventory_service.get_stock_balances()
    sku_options = [p.stock_no for p in CATALOG_PRODUCTS]

    a1, a2, a3, a4 = st.columns([3, 1, 1.2, 1.3])
    selected_sku = a1.selectbox(
        "Product (SKU)",
        options=sku_options,
        format_func=lambda s: f"{_sku_display(s)} [Stock: {balances.get(s, 0)}]",
        key="inv_pick_sku",
    )
    picked_product = CATALOG_BY_SKU[selected_sku]
    official_price = picked_product.price_for_tier(customer_tier)
    owner_cost = picked_product.price_for_tier(owner_cost_tier)
    available_stock = balances.get(selected_sku, 0)

    qty_val = a2.number_input("Qty", min_value=1, step=1, value=1, key="inv_pick_qty")
    use_custom_price = a3.checkbox("Custom Price?", value=False, key="inv_use_custom_price")
    custom_price_str = a4.text_input(
        "Unit Price (₹)",
        value=str(official_price),
        disabled=not use_custom_price,
        key=f"inv_custom_price_{selected_sku}_{customer_tier}_{use_custom_price}",
    )
    st.caption(
        f"Available Stock: **{available_stock}** | Official {customer_tier} Price: **{_format_inr(official_price)}** | "
        f"Owner Cost ({owner_cost_tier}): **{_format_inr(owner_cost)}**"
    )

    cart: list[dict[str, Any]] = st.session_state.setdefault(CART_STATE_KEY, [])

    btn_add, btn_clear = st.columns([1, 1])
    if btn_add.button("Add to Invoice Cart", type="secondary", use_container_width=True):
        try:
            override_val: str | None = None
            if use_custom_price:
                parsed_override = to_decimal(custom_price_str, field_name="Custom Unit Price")
                if parsed_override < Decimal("0"):
                    raise SalesError("Custom unit price cannot be negative.")
                override_val = format(parsed_override, "f")
            cart.append(
                {
                    "stock_no": selected_sku,
                    "qty": int(qty_val),
                    "selling_unit_price": override_val,
                }
            )
            st.rerun()
        except (SalesError, SchemaValidationError) as exc:
            st.error(f"Invalid line item: {exc}")

    if btn_clear.button("Clear Cart", disabled=not cart, use_container_width=True):
        st.session_state[CART_STATE_KEY] = []
        st.rerun()

    if not cart:
        st.info("Add one or more products above to build this invoice.")
        return

    st.markdown("#### Invoice Cart Preview")
    preview_rows: list[dict[str, str]] = []
    total_amount = Decimal("0")
    total_cost = Decimal("0")
    total_profit = Decimal("0")
    total_units = 0

    for idx, line in enumerate(cart, start=1):
        prod = CATALOG_BY_SKU[line["stock_no"]]
        off_p = prod.price_for_tier(customer_tier)
        own_c = prod.price_for_tier(owner_cost_tier)
        sell_p = (
            to_decimal(line["selling_unit_price"], field_name="selling_unit_price")
            if line["selling_unit_price"] is not None
            else off_p
        )
        q = int(line["qty"])
        l_total = sell_p * q
        l_cost = own_c * q
        l_profit = l_total - l_cost

        total_amount += l_total
        total_cost += l_cost
        total_profit += l_profit
        total_units += q

        preview_rows.append(
            {
                "#": str(idx),
                "Stock No.": prod.stock_no,
                "Product": prod.product_name,
                "Qty": str(q),
                "Official Price": _format_inr(off_p),
                "Selling Price": _format_inr(sell_p) + (" *" if line["selling_unit_price"] is not None else ""),
                f"Owner Cost ({owner_cost_tier})": _format_inr(own_c),
                "Line Total": _format_inr(l_total),
                "Gross Profit": _format_inr(l_profit),
            }
        )

    st.dataframe(pd.DataFrame(preview_rows), use_container_width=True, hide_index=True)

    # Optional single-line remove
    rm_col1, rm_col2 = st.columns([3, 1])
    remove_idx = rm_col1.selectbox(
        "Remove a cart line",
        options=list(range(len(cart))),
        format_func=lambda i: f"#{i + 1}: {cart[i]['stock_no']} (Qty {cart[i]['qty']})",
        key="inv_remove_idx",
    )
    if rm_col2.button("Remove Line", use_container_width=True):
        cart.pop(remove_idx)
        st.rerun()

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Total Units", f"{total_units}")
    m2.metric("Invoice Total", _format_inr(total_amount))
    m3.metric(f"Owner Cost ({owner_cost_tier})", _format_inr(total_cost))
    m4.metric("Gross Profit", _format_inr(total_profit))

    st.markdown("#### Initial Payment & Follow-Up")
    with st.form("create_invoice_submit_form"):
        p1, p2, p3, p4 = st.columns([1.4, 1.2, 1.2, 1.2])
        paid_str = p1.text_input(
            "Initial Paid Amount (₹)",
            value=format(total_amount, "f"),
            help="Enter 0 for UNPAID, partial amount for PARTIAL, or full total for PAID.",
        )
        pay_mode = p2.selectbox("Payment Mode", options=list(VALID_PAYMENT_MODES), index=0)
        pay_date = p3.date_input("Payment Date", value=sale_date_val)
        follow_up = p4.date_input(
            "Follow-Up Date (if Due)",
            value=date.today(),
            help="Used for WhatsApp reminders only when balance due > ₹0.",
        )
        notes = st.text_input("Notes (optional)")
        submit_inv = st.form_submit_button("Create Invoice & Deduct Stock", type="primary")

        if submit_inv:
            try:
                paid_dec = to_decimal(paid_str, field_name="Initial Paid Amount")
                result = sales_service.create_invoice(
                    client_id=selected_client_id,
                    items=cart,
                    customer_discount_tier=customer_tier,
                    sale_date=sale_date_val,
                    initial_paid_amount=paid_dec,
                    payment_mode=pay_mode,
                    payment_date=pay_date,
                    follow_up_date=follow_up,
                    notes=notes,
                    owner_cost_tier=owner_cost_tier,
                )
                st.session_state[CART_STATE_KEY] = []
                st.success(
                    f"Invoice **`{result['invoice_id']}`** created (**{result['status']}**) | "
                    f"Total: **{_format_inr(result['total_amount'])}** | "
                    f"Paid: **{_format_inr(result['total_paid'])}** | "
                    f"Due: **{_format_inr(result['balance_due'])}** | "
                    f"Gross Profit: **{_format_inr(result['total_gross_profit'])}**"
                )
                st.rerun()
            except (
                SalesError,
                OverpaymentError,
                InsufficientStockError,
                DuplicateIdempotencyError,
                SchemaValidationError,
                StorageError,
            ) as exc:
                st.error(f"Could not create invoice: {exc}")


def _render_clients_tab(sales_service: SalesService) -> None:
    search = st.text_input("Search Clients (Name / Phone / ID)", key="clients_search")
    clients = sales_service.list_clients(search_query=search)

    if clients:
        df = pd.DataFrame(
            [
                {
                    "Client ID": c["client_id"],
                    "Name": c["name"],
                    "Phone": c["phone"],
                    "Default Tier": c["default_discount_tier"],
                    "Notes": c["notes"],
                    "Created At": c["created_at"],
                }
                for c in clients
            ]
        )
        st.dataframe(df, use_container_width=True, hide_index=True)
    else:
        st.info("No matching clients found.")

    col_add, col_edit = st.columns(2)
    with col_add:
        st.markdown("#### Add New Client")
        with st.form("clients_add_form", clear_on_submit=True):
            name = st.text_input("Name *")
            phone = st.text_input("Phone")
            tier = st.selectbox("Default Discount Tier", options=list(CUSTOMER_DISCOUNT_TIERS), index=0)
            notes = st.text_input("Notes")
            if st.form_submit_button("Create Client", type="primary"):
                try:
                    c = sales_service.create_client(
                        name=name,
                        phone=phone,
                        default_discount_tier=tier,
                        notes=notes,
                    )
                    st.success(f"Created client **{c['name']}** (`{c['client_id']}`).")
                    st.rerun()
                except (SalesError, StorageError) as exc:
                    st.error(f"Could not create client: {exc}")

    with col_edit:
        st.markdown("#### Edit Client")
        all_clients = sales_service.list_clients()
        if not all_clients:
            st.caption("Add a client first to enable editing.")
            return
        cmap = {c["client_id"]: c for c in all_clients}
        target_cid = st.selectbox(
            "Select Client to Edit",
            options=list(cmap.keys()),
            format_func=lambda cid: f"{cmap[cid]['name']} ({cid})",
            key="clients_edit_select",
        )
        target = cmap[target_cid]
        tier_idx = (
            CUSTOMER_DISCOUNT_TIERS.index(target["default_discount_tier"])
            if target["default_discount_tier"] in CUSTOMER_DISCOUNT_TIERS
            else 0
        )
        with st.form("clients_edit_form"):
            e_name = st.text_input("Name *", value=target["name"])
            e_phone = st.text_input("Phone", value=target["phone"])
            e_tier = st.selectbox("Default Discount Tier", options=list(CUSTOMER_DISCOUNT_TIERS), index=tier_idx)
            e_notes = st.text_input("Notes", value=target["notes"])
            if st.form_submit_button("Save Changes"):
                try:
                    sales_service.update_client(
                        target_cid,
                        name=e_name,
                        phone=e_phone,
                        default_discount_tier=e_tier,
                        notes=e_notes,
                    )
                    st.success("Client updated.")
                    st.rerun()
                except (SalesError, StorageError) as exc:
                    st.error(f"Could not update client: {exc}")


def _render_history_tab(sales_service: SalesService) -> None:
    f1, f2 = st.columns([1.2, 1.8])
    status_filter = f1.selectbox("Status Filter", options=["All", *INVOICE_STATUSES], index=0)
    clients = sales_service.list_clients()
    client_opts = ["All", *[c["client_id"] for c in clients]]
    client_labels = {"All": "All Clients", **{c["client_id"]: f"{c['name']} ({c['client_id']})" for c in clients}}
    client_filter = f2.selectbox(
        "Client Filter",
        options=client_opts,
        format_func=lambda cid: client_labels.get(cid, cid),
    )

    invoices = sales_service.list_invoices(
        client_id=None if client_filter == "All" else client_filter,
        status=status_filter,
        include_reversed=True,
    )
    if not invoices:
        st.info("No invoices match the selected filters.")
        return

    active_invoices = [i for i in invoices if i["status"] != "REVERSED"]
    s1, s2, s3, s4 = st.columns(4)
    s1.metric("Invoices Shown", str(len(invoices)))
    s2.metric("Active Sales", _format_inr(sum((i["total_amount"] for i in active_invoices), Decimal("0"))))
    s3.metric("Collected", _format_inr(sum((i["total_paid"] for i in active_invoices), Decimal("0"))))
    s4.metric("Gross Profit", _format_inr(sum((i["total_gross_profit"] for i in active_invoices), Decimal("0"))))

    table_rows = [
        {
            "Invoice ID": i["invoice_id"],
            "Date": i["sale_date"],
            "Client": i["client_name"],
            "Tier": i["customer_discount_tier"],
            "Units": i["total_units"],
            "Total": _format_inr(i["total_amount"]),
            "Paid": _format_inr(i["total_paid"]),
            "Balance Due": _format_inr(i["balance_due"]),
            "Gross Profit": _format_inr(i["total_gross_profit"]),
            "Status": i["status"],
            "Follow-Up": i["follow_up_date"],
        }
        for i in invoices
    ]
    st.dataframe(pd.DataFrame(table_rows), use_container_width=True, hide_index=True)

    st.markdown("#### Invoice Details & Linked Reversal")
    inv_map = {i["invoice_id"]: i for i in invoices}
    sel_id = st.selectbox(
        "Inspect Invoice",
        options=list(inv_map.keys()),
        format_func=lambda iid: f"{iid} — {inv_map[iid]['client_name']} ({inv_map[iid]['status']})",
    )
    sel_inv = inv_map[sel_id]

    line_rows = [
        {
            "Stock No.": l["stock_no"],
            "Qty": l["qty"],
            "MRP Snapshot": _format_inr(to_decimal(l["mrp_snapshot"])),
            "Tier Price Snapshot": _format_inr(to_decimal(l["official_tier_price_snapshot"])),
            "Selling Price": _format_inr(to_decimal(l["selling_unit_price"])),
            f"Owner Cost ({l['owner_cost_tier_snapshot']})": _format_inr(to_decimal(l["owner_unit_cost_snapshot"])),
            "Line Total": _format_inr(to_decimal(l["line_total"])),
            "Gross Profit": _format_inr(to_decimal(l["line_gross_profit"])),
            "Status": l["status"],
        }
        for l in sel_inv["lines"]
    ]
    st.dataframe(pd.DataFrame(line_rows), use_container_width=True, hide_index=True)

    if sel_inv["status"] == "REVERSED":
        st.warning("This invoice is already **REVERSED**. Historical records are preserved.")
    else:
        with st.form(f"reverse_invoice_form_{sel_id}"):
            reason = st.text_input("Reversal Reason (optional)", placeholder="e.g. Client cancelled order")
            if st.form_submit_button("Reverse Invoice (Restore Stock & Void Linked Payments)", type="secondary"):
                try:
                    rev = sales_service.reverse_invoice(sel_id, reason=reason)
                    st.success(
                        f"Invoice **`{rev['invoice_id']}`** reversed — restored "
                        f"{len(rev['stock_reversals'])} stock movement(s) and voided "
                        f"{len(rev['voided_payment_ids'])} payment(s)."
                    )
                    st.rerun()
                except (InvoiceReversalError, SalesError, StorageError) as exc:
                    st.error(f"Could not reverse invoice: {exc}")


def render_sales_view(
    sales_service: SalesService,
    inventory_service: InventoryService,
    *,
    owner_cost_tier: str = "50%",
) -> None:
    """Render the Sales & Billing workspace."""
    st.title("Sales & Billing")
    st.caption(
        "Multi-item invoices | Official tier prices + custom override | "
        "Immutable snapshots & Gross Profit | Atomic stock deduction & linked reversals"
    )

    tab_new, tab_clients, tab_history = st.tabs(
        [
            "New Invoice (Multi-Item)",
            "Client Directory",
            "Invoice History & Reversals",
        ]
    )
    with tab_new:
        _render_new_invoice_tab(sales_service, inventory_service, owner_cost_tier=owner_cost_tier)
    with tab_clients:
        _render_clients_tab(sales_service)
    with tab_history:
        _render_history_tab(sales_service)
