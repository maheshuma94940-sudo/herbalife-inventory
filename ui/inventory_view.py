"""Inventory Ledger, Opening Stock (Manual + Excel/CSV) & Thresholds UI (F04-T03)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pandas as pd
import streamlit as st

from catalog_data import CATALOG_PRODUCTS
from catalog_service import CatalogError, CatalogService
from inventory_service import (
    InsufficientStockError,
    InventoryError,
    InventoryService,
    OpeningStockImportError,
    ReversalError,
)
from storage import DuplicateIdempotencyError, StorageError


MANUAL_MOVEMENT_OPTIONS: tuple[str, ...] = (
    "OPENING_STOCK",
    "PURCHASE_IN",
    "ADJUSTMENT_IN",
    "ADJUSTMENT_OUT",
)

MOVEMENT_LABELS: dict[str, str] = {
    "OPENING_STOCK": "Opening Stock (+)",
    "PURCHASE_IN": "Purchase In (+)",
    "ADJUSTMENT_IN": "Manual Adjustment In (+)",
    "ADJUSTMENT_OUT": "Manual Adjustment Out (-)",
}


def _sku_label(stock_no: str) -> str:
    prod = next(p for p in CATALOG_PRODUCTS if p.stock_no == stock_no)
    return f"{prod.stock_no} — {prod.product_name}"


def _format_inr(amount: Decimal) -> str:
    return f"₹{amount:,.2f}"


def render_inventory_view(
    inventory_service: InventoryService,
    catalog_service: CatalogService,
    *,
    owner_cost_tier: str = "50%",
    default_min_threshold: int = 3,
) -> None:
    """Render the Inventory & Stock management workspace."""
    st.title("Inventory & Stock Management")
    st.caption(
        "Audit-safe Stock Ledger (`Current Stock = Valid In − Valid Out`) | "
        "Negative stock strictly blocked | Linked reversals only (no hard deletes)"
    )

    try:
        summary = inventory_service.get_stock_summary(owner_cost_tier=owner_cost_tier)
    except StorageError as exc:
        st.error(f"Unable to load stock summary: {exc}")
        return

    total_units = sum(item["current_stock"] for item in summary)
    total_owner_val = sum((item["stock_value_owner_cost"] for item in summary), Decimal("0"))
    total_mrp_val = sum((item["stock_value_mrp"] for item in summary), Decimal("0"))
    low_stock_count = sum(1 for item in summary if item["is_low_stock"])

    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Total Units in Stock", f"{total_units:,}")
    k2.metric(f"Stock Value (Owner {owner_cost_tier})", _format_inr(total_owner_val))
    k3.metric("Stock Value (MRP)", _format_inr(total_mrp_val))
    k4.metric("Low-Stock SKUs", str(low_stock_count))

    tab_summary, tab_manual, tab_bulk, tab_thresholds = st.tabs(
        [
            "Stock Summary",
            "Manual Entry & Reversals",
            "Bulk Opening Stock (Excel / CSV)",
            "Per-SKU Thresholds",
        ]
    )

    # ------------------------------------------------------------------
    # Tab 1: Stock Summary & Low-Stock Status
    # ------------------------------------------------------------------
    with tab_summary:
        c1, c2 = st.columns([2, 2])
        with c1:
            filter_mode = st.radio(
                "View Filter",
                options=[
                    "All 57 SKUs",
                    "Low Stock Only",
                    "In Stock (> 0)",
                    "Alerts Disabled (Threshold = 0)",
                ],
                horizontal=True,
                key="inv_summary_filter",
            )
        with c2:
            search_q = st.text_input(
                "Search SKU / Product / Category",
                placeholder="e.g. 1247, 080K, Mango, Afresh...",
                key="inv_summary_search",
            ).strip().lower()

        filtered = summary
        if filter_mode == "Low Stock Only":
            filtered = [x for x in filtered if x["is_low_stock"]]
        elif filter_mode == "In Stock (> 0)":
            filtered = [x for x in filtered if x["current_stock"] > 0]
        elif filter_mode == "Alerts Disabled (Threshold = 0)":
            filtered = [x for x in filtered if x["alerts_disabled"]]

        if search_q:
            filtered = [
                x
                for x in filtered
                if search_q in x["stock_no"].lower()
                or search_q in x["product_name"].lower()
                or search_q in x["category"].lower()
                or search_q in x["flavor"].lower()
            ]

        if not filtered:
            st.info("No SKUs match the selected filter.")
        else:
            records = []
            for item in filtered:
                if item["alerts_disabled"]:
                    status_label = "Alerts Off"
                elif item["is_low_stock"]:
                    status_label = "LOW STOCK"
                else:
                    status_label = "OK"
                records.append(
                    {
                        "Stock No.": item["stock_no"],
                        "Category": item["category"],
                        "Product Name": item["product_name"],
                        "Current Stock": item["current_stock"],
                        "Min Threshold": item["min_threshold"],
                        "Status": status_label,
                        f"Owner Cost ({owner_cost_tier})": _format_inr(item["owner_unit_cost"]),
                        f"Value (Owner {owner_cost_tier})": _format_inr(item["stock_value_owner_cost"]),
                        "Value (MRP)": _format_inr(item["stock_value_mrp"]),
                    }
                )
            st.dataframe(pd.DataFrame(records), use_container_width=True, hide_index=True)

    # ------------------------------------------------------------------
    # Tab 2: Manual Stock Entry & Safe Linked Reversals
    # ------------------------------------------------------------------
    with tab_manual:
        st.subheader("Record Stock Movement")
        sku_options = [p.stock_no for p in CATALOG_PRODUCTS]
        balances = {item["stock_no"]: item["current_stock"] for item in summary}

        with st.form("manual_stock_entry_form", clear_on_submit=True):
            m_col1, m_col2 = st.columns(2)
            with m_col1:
                selected_sku = st.selectbox(
                    "Product (Stock No.)",
                    options=sku_options,
                    format_func=lambda s: f"{_sku_label(s)}  [Stock: {balances.get(s, 0)}]",
                )
                movement_type = st.selectbox(
                    "Movement Type",
                    options=list(MANUAL_MOVEMENT_OPTIONS),
                    format_func=lambda m: MOVEMENT_LABELS.get(m, m),
                )
            with m_col2:
                qty = st.number_input("Quantity", min_value=1, step=1, value=1)
                txn_date = st.date_input("Transaction Date", value=date.today())

            notes = st.text_input("Notes (optional)", placeholder="e.g. Opening stock count / Herbalife order #...")
            submitted = st.form_submit_button("Record Movement", type="primary")
            if submitted:
                try:
                    row = inventory_service.record_movement(
                        stock_no=selected_sku,
                        movement_type=movement_type,
                        qty=int(qty),
                        txn_date=txn_date,
                        ref_type="MANUAL",
                        notes=notes,
                        owner_cost_tier=owner_cost_tier,
                    )
                    st.success(
                        f"Recorded `{row['txn_id']}`: {movement_type} qty {row['qty_signed']} "
                        f"for **{selected_sku}**."
                    )
                    st.rerun()
                except (InsufficientStockError, InventoryError, StorageError) as exc:
                    st.error(str(exc))

        st.subheader("Recent Stock Ledger & Linked Reversal")
        ledger_rows = inventory_service.get_ledger_rows()
        if not ledger_rows:
            st.info("No stock ledger entries recorded yet.")
        else:
            recent = list(reversed(ledger_rows[-30:]))
            st.dataframe(pd.DataFrame(recent), use_container_width=True, hide_index=True)

            reversible = [
                r
                for r in recent
                if not r.get("reversed_by_txn_id", "").strip()
                and r.get("is_voided", "FALSE").upper() != "TRUE"
                and r.get("ref_type", "") != "REVERSAL"
            ]
            if reversible:
                with st.form("reverse_stock_txn_form", clear_on_submit=True):
                    r_col1, r_col2 = st.columns([2, 2])
                    with r_col1:
                        target_txn = st.selectbox(
                            "Select Transaction to Reverse",
                            options=[r["txn_id"] for r in reversible],
                            format_func=lambda tid: next(
                                f"{r['txn_id']} | {r['stock_no']} | {r['movement_type']} ({r['qty_signed']}) | {r['txn_date']}"
                                for r in reversible
                                if r["txn_id"] == tid
                            ),
                        )
                    with r_col2:
                        rev_reason = st.text_input(
                            "Reversal Reason",
                            placeholder="e.g. Wrong quantity entered",
                        )
                    if st.form_submit_button("Create Linked Reversal"):
                        try:
                            rev = inventory_service.reverse_movement(target_txn, reason=rev_reason)
                            st.success(
                                f"Reversed `{target_txn}` via linked entry `{rev['txn_id']}`."
                            )
                            st.rerun()
                        except (ReversalError, InsufficientStockError, InventoryError, StorageError) as exc:
                            st.error(str(exc))

    # ------------------------------------------------------------------
    # Tab 3: 57-SKU Opening Stock Excel / CSV Onboarding
    # ------------------------------------------------------------------
    with tab_bulk:
        st.subheader("1. Download Pre-Filled 57-SKU Template")
        dl1, dl2 = st.columns(2)
        with dl1:
            xlsx_bytes = inventory_service.generate_opening_stock_template_xlsx(
                default_min_threshold=default_min_threshold
            )
            st.download_button(
                label="Download 57-SKU Template (.xlsx)",
                data=xlsx_bytes,
                file_name="herbalife_opening_stock_template.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                use_container_width=True,
            )
        with dl2:
            csv_bytes = inventory_service.generate_opening_stock_template_csv(
                default_min_threshold=default_min_threshold
            )
            st.download_button(
                label="Download 57-SKU Template (.csv)",
                data=csv_bytes,
                file_name="herbalife_opening_stock_template.csv",
                mime="text/csv",
                use_container_width=True,
            )

        st.subheader("2. Upload Filled Opening Stock File")
        uploaded = st.file_uploader(
            "Upload filled Excel (.xlsx) or CSV (.csv)",
            type=["xlsx", "csv"],
            key="opening_stock_uploader",
        )
        b_col1, b_col2 = st.columns(2)
        with b_col1:
            batch_id = st.text_input(
                "Import Batch ID (prevents duplicate re-imports)",
                value=f"OPENING-{date.today().isoformat()}",
            )
        with b_col2:
            import_date = st.date_input("Opening Stock Date", value=date.today(), key="opening_import_date")

        if uploaded is not None:
            valid_rows, errors = inventory_service.parse_opening_stock_file(
                uploaded.getvalue(), uploaded.name
            )
            if errors:
                st.error(f"Found {len(errors)} validation error(s). Fix the file and re-upload:")
                for err in errors[:20]:
                    st.markdown(f"- {err}")
            else:
                nonzero = [r for r in valid_rows if r["opening_qty"] > 0]
                st.success(
                    f"Validated **{len(valid_rows)}** rows with 0 errors "
                    f"(**{len(nonzero)}** SKUs with opening quantity > 0)."
                )
                if nonzero:
                    st.dataframe(pd.DataFrame(nonzero), use_container_width=True, hide_index=True)
                if st.button("Import Opening Stock", type="primary"):
                    try:
                        res = inventory_service.import_opening_stock_rows(
                            valid_rows,
                            import_batch_id=batch_id,
                            txn_date=import_date,
                            owner_cost_tier=owner_cost_tier,
                        )
                        st.success(
                            f"Imported **{res['stock_rows_imported']}** opening stock entries "
                            f"and updated **{res['thresholds_updated']}** custom thresholds."
                        )
                        st.rerun()
                    except (
                        DuplicateIdempotencyError,
                        OpeningStockImportError,
                        InventoryError,
                        StorageError,
                    ) as exc:
                        st.error(f"Import blocked: {exc}")

    # ------------------------------------------------------------------
    # Tab 4: Per-SKU Custom Reorder Threshold Editor
    # ------------------------------------------------------------------
    with tab_thresholds:
        st.subheader("Customize Low-Stock Alert Threshold per SKU")
        st.caption("Default threshold is 3. Set to **0** to disable low-stock alerts for a SKU (stock is still tracked).")

        thresholds_map = catalog_service.get_thresholds_map()
        sku_options = [p.stock_no for p in CATALOG_PRODUCTS]

        with st.form("per_sku_threshold_form"):
            t_col1, t_col2 = st.columns([3, 1])
            with t_col1:
                chosen_sku = st.selectbox(
                    "Select Product",
                    options=sku_options,
                    format_func=lambda s: (
                        f"{_sku_label(s)}  [Current Threshold: {thresholds_map.get(s, default_min_threshold)}]"
                    ),
                )
            with t_col2:
                new_threshold = st.number_input(
                    "Min Threshold (0 = Alerts Off)",
                    min_value=0,
                    step=1,
                    value=int(thresholds_map.get(chosen_sku, default_min_threshold)),
                )
            if st.form_submit_button("Update Threshold", type="primary"):
                try:
                    saved = catalog_service.update_min_threshold(chosen_sku, int(new_threshold))
                    if saved == 0:
                        st.success(f"Updated **{chosen_sku}** threshold to `0` (low-stock alerts disabled).")
                    else:
                        st.success(f"Updated **{chosen_sku}** low-stock threshold to `{saved}`.")
                    st.rerun()
                except (CatalogError, StorageError) as exc:
                    st.error(str(exc))
