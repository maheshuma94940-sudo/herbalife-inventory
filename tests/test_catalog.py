"""Offline unit tests for catalog_data.py and catalog_service.py (F03-T02)."""

from __future__ import annotations

from collections import Counter
from decimal import Decimal
from pathlib import Path

import pytest

from catalog_data import (
    CATALOG_BY_SKU,
    CATALOG_PRODUCTS,
    CUSTOMER_DISCOUNT_TIERS,
    DEFAULT_MIN_THRESHOLD,
    EXCLUDED_SKUS,
    EXPECTED_CATEGORY_COUNTS,
)
from catalog_service import (
    CatalogError,
    CatalogService,
    filter_products,
    get_official_tier_price,
    get_product_by_sku,
    list_base_products,
    list_categories,
    list_flavors,
    list_pack_sizes,
)
from storage import LocalJsonCsvStore


# ---------------------------------------------------------------------------
# Catalog Data Integrity & PDF Reconciliation Tests
# ---------------------------------------------------------------------------


def test_catalog_counts_uniqueness_and_exclusions() -> None:
    assert len(CATALOG_PRODUCTS) == 57
    assert len(CATALOG_BY_SKU) == 57

    # Exact 15 categories and expected SKU counts
    actual_counts = dict(Counter(p.category for p in CATALOG_PRODUCTS))
    assert len(actual_counts) == 15
    assert actual_counts == EXPECTED_CATEGORY_COUNTS

    # Exact 7 excluded SKUs must never appear in active catalog
    assert len(EXCLUDED_SKUS) == 7
    active_skus = {p.stock_no for p in CATALOG_PRODUCTS}
    assert active_skus.isdisjoint(EXCLUDED_SKUS)

    # All 57 * 5 = 285 official tier prices must be positive Decimals
    price_count = 0
    for p in CATALOG_PRODUCTS:
        assert p.vp > Decimal("0")
        assert isinstance(p.mrp, Decimal)
        for tier in CUSTOMER_DISCOUNT_TIERS:
            val = p.price_for_tier(tier)
            assert isinstance(val, Decimal)
            assert val > Decimal("0")
            price_count += 1
    assert price_count == 285


def test_catalog_price_monotonicity_and_pdf_quirks() -> None:
    for p in CATALOG_PRODUCTS:
        # Strict monotonicity across wholesale tiers
        assert p.mrp > p.retail_price > p.price_25 > p.price_35 > p.price_42 > p.price_50 > Decimal("0"), (
            f"Monotonicity violated for {p.stock_no}"
        )

    # Key PDF quirk: Afresh Tulsi (080K) has distinct wholesale pricing vs Ginger (1291)
    assert get_official_tier_price("1291", "MRP (0%)") == Decimal("812")
    assert get_official_tier_price("080K", "MRP (0%)") == Decimal("812")
    assert get_official_tier_price("1291", "50%") == Decimal("464")
    assert get_official_tier_price("080K", "50%") == Decimal("481")

    # Key PDF kerning quirk: Liftoff 10 sachets (505K)
    p_505k = get_product_by_sku("505K")
    assert p_505k.vp == Decimal("12.95")
    assert p_505k.mrp == Decimal("1401")
    assert p_505k.price_50 == Decimal("802")

    # Assumption check: Dates Caramel (529K) tagged as 500 gms inside merged F1 500g block
    p_529k = get_product_by_sku("529K")
    assert p_529k.pack_size == "500 gms"
    assert p_529k.mrp == Decimal("2179")
    assert p_529k.price_50 == Decimal("1246")


def test_excluded_or_unknown_sku_and_invalid_tier_rejected() -> None:
    for excluded in EXCLUDED_SKUS:
        with pytest.raises(CatalogError):
            get_product_by_sku(excluded)

    with pytest.raises(CatalogError):
        get_official_tier_price("99999", "MRP (0%)")
    with pytest.raises(ValueError):
        get_official_tier_price("1247", "40%")


# ---------------------------------------------------------------------------
# Cascading Filters & Instant Search Tests
# ---------------------------------------------------------------------------


def test_cascading_filters_and_search() -> None:
    assert len(list_categories()) == 15

    wm_bases = list_base_products(category="Weight Management Products")
    assert wm_bases == [
        "Formula 1 Nutritional Shake Mix",
        "Personalized Protein Powder",
        "ShakeMate",
    ]

    f1_flavors = list_flavors(
        category="Weight Management Products",
        base_product="Formula 1 Nutritional Shake Mix",
    )
    assert "Mango" in f1_flavors and "Dates Caramel" in f1_flavors

    mango_sizes = list_pack_sizes(
        category="Weight Management Products",
        base_product="Formula 1 Nutritional Shake Mix",
        flavor="Mango",
    )
    assert mango_sizes == ["500 gms", "750 gms"]

    matched = filter_products(
        category="Weight Management Products",
        base_product="Formula 1 Nutritional Shake Mix",
        flavor="Mango",
        pack_size="750 gms",
    )
    assert [p.stock_no for p in matched] == ["406K"]

    # Instant search by SKU and flavor/name
    assert [p.stock_no for p in filter_products(search_query="080k")] == ["080K"]
    assert "426K" in [p.stock_no for p in filter_products(search_query="sleep")]


# ---------------------------------------------------------------------------
# CatalogService Seeding, Thresholds & View Rows Tests
# ---------------------------------------------------------------------------


def test_catalog_service_seeds_and_preserves_custom_thresholds(tmp_path: Path) -> None:
    store = LocalJsonCsvStore(tmp_path)
    svc = CatalogService(store)

    seeded_first = svc.seed_missing_products(default_min_threshold=DEFAULT_MIN_THRESHOLD)
    assert seeded_first == 57
    assert len(store.get_all_rows("Products_Master")) == 57

    # Customize 1247 threshold to 0 (alerts disabled) and 080K to 5
    assert svc.update_min_threshold("1247", 0) == 0
    assert svc.update_min_threshold("080K", 5) == 5

    # Re-seeding must not add duplicates or overwrite owner custom thresholds
    seeded_second = svc.seed_missing_products(default_min_threshold=DEFAULT_MIN_THRESHOLD)
    assert seeded_second == 0
    thresholds = svc.get_thresholds_map()
    assert thresholds["1247"] == 0
    assert thresholds["080K"] == 5
    assert thresholds["1291"] == 3

    with pytest.raises(CatalogError):
        svc.update_min_threshold("1247", -1)
    with pytest.raises(CatalogError):
        svc.update_min_threshold("1247", True)  # type: ignore[arg-type]


def test_build_catalog_view_rows_displays_exact_tier_price_and_stock(tmp_path: Path) -> None:
    store = LocalJsonCsvStore(tmp_path)
    svc = CatalogService(store)
    svc.seed_missing_products()

    rows = svc.build_catalog_view_rows(
        customer_tier="50%",
        category="Energy Products",
        base_product="Afresh Energy Drink Mix",
        stock_by_sku={"080K": 4, "1291": 2},
    )
    assert len(rows) == 7
    by_sku = {r["stock_no"]: r for r in rows}
    assert by_sku["080K"]["tier_price"] == "481"
    assert by_sku["080K"]["current_stock"] == "4"
    assert by_sku["1291"]["tier_price"] == "464"
    assert by_sku["1291"]["current_stock"] == "2"

    with pytest.raises(CatalogError):
        svc.build_catalog_view_rows(customer_tier="15%")
