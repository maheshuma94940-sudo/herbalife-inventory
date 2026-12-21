"""Official 57-SKU Herbalife Catalog, Cascading Filters & Tier Pricing View (F03-T03)."""

from __future__ import annotations

import pandas as pd
import streamlit as st

from catalog_data import (
    CATALOG_EFFECTIVE_DATE,
    CATALOG_GST_NOTE,
    CATALOG_PRODUCTS,
    CATALOG_SOURCE_PDF,
    CUSTOMER_DISCOUNT_TIERS,
)
from catalog_service import (
    CatalogService,
    list_base_products,
    list_categories,
    list_flavors,
    list_pack_sizes,
)


def _format_inr(value_str: str) -> str:
    return f"₹{value_str}"


def render_catalog_view(
    catalog_service: CatalogService,
    *,
    owner_cost_tier: str = "50%",
    stock_by_sku: dict[str, int] | None = None,
) -> None:
    """Render the 57-SKU catalog with cascading filters and instant tier price lookup."""
    st.title("Catalog & Official Prices")
    st.caption(
        f"Authoritative Source: `{CATALOG_SOURCE_PDF}` | Effective: **{CATALOG_EFFECTIVE_DATE}** "
        f"| **{CATALOG_GST_NOTE}** | Strictly **57 Nutrition SKUs** across **15 Categories**"
    )

    # Top bar: Customer Discount Level + Instant Search + Reset
    top_col1, top_col2, top_col3 = st.columns([2, 3, 1])
    with top_col1:
        customer_tier = st.selectbox(
            "Customer Discount Level",
            options=list(CUSTOMER_DISCOUNT_TIERS),
            index=0,
            key="catalog_customer_tier",
            help="Displays exact official PDF rupee prices (never percentage approximations).",
        )
    with top_col2:
        search_query = st.text_input(
            "Instant Search (Stock No. / Product / Flavor / Category)",
            placeholder="e.g. 1247, 080K, Mango, Afresh, Sleep...",
            key="catalog_search_query",
        )
    with top_col3:
        st.markdown("<div style='height: 28px;'></div>", unsafe_allow_html=True)
        if st.button("Reset Filters", use_container_width=True):
            for k in (
                "catalog_category",
                "catalog_base_product",
                "catalog_flavor",
                "catalog_pack_size",
                "catalog_search_query",
            ):
                st.session_state.pop(k, None)
            st.rerun()

    # Cascading Filters: Category -> Base Product -> Flavor -> Pack Size
    f_col1, f_col2, f_col3, f_col4 = st.columns(4)

    category_options = ["All"] + list_categories()
    with f_col1:
        selected_category = st.selectbox(
            "Category",
            options=category_options,
            key="catalog_category",
        )

    base_options = ["All"] + list_base_products(category=selected_category)
    if st.session_state.get("catalog_base_product") not in base_options:
        st.session_state["catalog_base_product"] = "All"
    with f_col2:
        selected_base = st.selectbox(
            "Base Product",
            options=base_options,
            key="catalog_base_product",
        )

    flavor_options = ["All"] + list_flavors(
        category=selected_category,
        base_product=selected_base,
    )
    if st.session_state.get("catalog_flavor") not in flavor_options:
        st.session_state["catalog_flavor"] = "All"
    with f_col3:
        selected_flavor = st.selectbox(
            "Flavor",
            options=flavor_options,
            key="catalog_flavor",
        )

    pack_options = ["All"] + list_pack_sizes(
        category=selected_category,
        base_product=selected_base,
        flavor=selected_flavor,
    )
    if st.session_state.get("catalog_pack_size") not in pack_options:
        st.session_state["catalog_pack_size"] = "All"
    with f_col4:
        selected_pack = st.selectbox(
            "Pack Size",
            options=pack_options,
            key="catalog_pack_size",
        )

    rows = catalog_service.build_catalog_view_rows(
        customer_tier=customer_tier,
        category=selected_category,
        base_product=selected_base,
        flavor=selected_flavor,
        pack_size=selected_pack,
        search_query=search_query,
        stock_by_sku=stock_by_sku,
    )

    # KPI Summary Strip
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Matching SKUs", f"{len(rows)} / {len(CATALOG_PRODUCTS)}")
    m2.metric("Customer Tier", customer_tier)
    m3.metric("Owner Cost Tier", owner_cost_tier)
    categories_shown = len({r["category"] for r in rows})
    m4.metric("Categories Shown", str(categories_shown))

    if not rows:
        st.warning("No matching products found. Adjust your filters or clear the search box.")
        return

    # Build clean display DataFrame with exact official tier price + owner cost
    product_lookup = {p.stock_no: p for p in CATALOG_PRODUCTS}
    display_records: list[dict[str, object]] = []
    for r in rows:
        prod = product_lookup[r["stock_no"]]
        owner_cost = prod.price_for_tier(owner_cost_tier)
        display_records.append(
            {
                "Stock No.": r["stock_no"],
                "Category": r["category"],
                "Base Product": r["base_product"],
                "Flavor": r["flavor"],
                "Pack Size": r["pack_size"],
                "Unit": r["unit_type"],
                "VP": r["vp"],
                "MRP (₹)": _format_inr(r["mrp"]),
                f"{customer_tier} Price (₹)": _format_inr(r["tier_price"]),
                f"Owner Cost ({owner_cost_tier})": _format_inr(format(owner_cost, "f")),
                "Current Stock": int(r["current_stock"]),
                "Min Threshold": int(r["min_threshold"]),
                "PDF Ref": r["pdf_page_ref"],
            }
        )

    df = pd.DataFrame(display_records)
    st.dataframe(df, use_container_width=True, hide_index=True)

    # Optional CSV export of currently filtered official price list
    csv_bytes = df.to_csv(index=False).encode("utf-8")
    st.download_button(
        label=f"Download Filtered Catalog ({len(rows)} SKUs) as CSV",
        data=csv_bytes,
        file_name=f"herbalife_catalog_{customer_tier.replace(' ', '_').replace('%', 'pct')}.csv",
        mime="text/csv",
    )
