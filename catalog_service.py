"""Catalog domain service: seeding Products_Master, exact tier pricing, and cascading filters."""

from __future__ import annotations

from decimal import Decimal
from typing import Sequence

from catalog_data import (
    CATALOG_BY_SKU,
    CATALOG_PRODUCTS,
    CatalogProduct,
    CUSTOMER_DISCOUNT_TIERS,
    DEFAULT_MIN_THRESHOLD,
)
from storage import BaseStorage, parse_bool, to_decimal


class CatalogError(ValueError):
    """Raised when an invalid SKU, threshold, or discount tier is requested."""


def get_product_by_sku(stock_no: str) -> CatalogProduct:
    """Return immutable CatalogProduct by official Stock No. (case-sensitive match)."""
    sku = stock_no.strip()
    product = CATALOG_BY_SKU.get(sku)
    if product is None:
        raise CatalogError(f"Unknown or excluded Stock No.: {stock_no!r}")
    return product


def get_official_tier_price(stock_no: str, tier: str) -> Decimal:
    """Return exact official PDF rupee price for stock_no and tier (no percentage math)."""
    product = get_product_by_sku(stock_no)
    return product.price_for_tier(tier)


def list_categories(products: Sequence[CatalogProduct] = CATALOG_PRODUCTS) -> list[str]:
    """Return sorted unique categories from products."""
    return sorted({p.category for p in products})


def list_base_products(
    products: Sequence[CatalogProduct] = CATALOG_PRODUCTS,
    *,
    category: str | None = None,
) -> list[str]:
    """Return sorted unique base products, optionally scoped to category."""
    items = products
    if category and category != "All":
        items = [p for p in items if p.category == category]
    return sorted({p.base_product for p in items})


def list_flavors(
    products: Sequence[CatalogProduct] = CATALOG_PRODUCTS,
    *,
    category: str | None = None,
    base_product: str | None = None,
) -> list[str]:
    """Return sorted unique flavors scoped to category/base_product."""
    items = products
    if category and category != "All":
        items = [p for p in items if p.category == category]
    if base_product and base_product != "All":
        items = [p for p in items if p.base_product == base_product]
    return sorted({p.flavor for p in items})


def list_pack_sizes(
    products: Sequence[CatalogProduct] = CATALOG_PRODUCTS,
    *,
    category: str | None = None,
    base_product: str | None = None,
    flavor: str | None = None,
) -> list[str]:
    """Return sorted unique pack sizes scoped to upstream selections."""
    items = products
    if category and category != "All":
        items = [p for p in items if p.category == category]
    if base_product and base_product != "All":
        items = [p for p in items if p.base_product == base_product]
    if flavor and flavor != "All":
        items = [p for p in items if p.flavor == flavor]
    return sorted({p.pack_size for p in items})


def filter_products(
    products: Sequence[CatalogProduct] = CATALOG_PRODUCTS,
    *,
    category: str | None = None,
    base_product: str | None = None,
    flavor: str | None = None,
    pack_size: str | None = None,
    search_query: str = "",
) -> list[CatalogProduct]:
    """Filter catalog using cascading dropdowns and instant SKU/name search."""
    result = list(products)
    if category and category != "All":
        result = [p for p in result if p.category == category]
    if base_product and base_product != "All":
        result = [p for p in result if p.base_product == base_product]
    if flavor and flavor != "All":
        result = [p for p in result if p.flavor == flavor]
    if pack_size and pack_size != "All":
        result = [p for p in result if p.pack_size == pack_size]

    query = search_query.strip().lower()
    if query:
        result = [
            p
            for p in result
            if query in p.stock_no.lower()
            or query in p.product_name.lower()
            or query in p.base_product.lower()
            or query in p.category.lower()
            or query in p.flavor.lower()
        ]
    return result


class CatalogService:
    """Syncs the verified 57-SKU catalog into Products_Master without losing custom thresholds."""

    TABLE_NAME = "Products_Master"

    def __init__(self, storage: BaseStorage) -> None:
        self._storage = storage

    def seed_missing_products(
        self,
        *,
        default_min_threshold: int = DEFAULT_MIN_THRESHOLD,
    ) -> int:
        """Append any missing official SKUs into Products_Master.

        Existing rows (including owner-customized min_threshold values) are preserved.
        Returns the count of newly seeded SKUs.
        """
        if default_min_threshold < 0:
            raise CatalogError("default_min_threshold cannot be negative.")
        existing_rows = self._storage.get_all_rows(self.TABLE_NAME)
        existing_skus = {r.get("stock_no", "").strip() for r in existing_rows}
        to_add = [
            p.to_master_row(min_threshold=default_min_threshold)
            for p in CATALOG_PRODUCTS
            if p.stock_no not in existing_skus
        ]
        if to_add:
            self._storage.append_rows(self.TABLE_NAME, to_add, enforce_idempotency=False)
        return len(to_add)

    def get_thresholds_map(self) -> dict[str, int]:
        """Return {stock_no: min_threshold} from Products_Master."""
        thresholds: dict[str, int] = {}
        for row in self._storage.get_all_rows(self.TABLE_NAME):
            sku = row.get("stock_no", "").strip()
            if not sku:
                continue
            raw_threshold = row.get("min_threshold", "").strip()
            thresholds[sku] = int(raw_threshold) if raw_threshold else DEFAULT_MIN_THRESHOLD
        return thresholds

    def update_min_threshold(self, stock_no: str, min_threshold: int) -> int:
        """Update per-SKU min_threshold (0 disables low-stock alerts only)."""
        _ = get_product_by_sku(stock_no)
        if isinstance(min_threshold, bool) or not isinstance(min_threshold, int):
            raise CatalogError("min_threshold must be an integer >= 0.")
        if min_threshold < 0:
            raise CatalogError("min_threshold cannot be negative.")
        self.seed_missing_products()
        self._storage.update_row_by_key(
            self.TABLE_NAME,
            "stock_no",
            stock_no.strip(),
            {"min_threshold": str(min_threshold)},
        )
        return min_threshold

    def build_catalog_view_rows(
        self,
        *,
        customer_tier: str = "MRP (0%)",
        category: str | None = None,
        base_product: str | None = None,
        flavor: str | None = None,
        pack_size: str | None = None,
        search_query: str = "",
        stock_by_sku: dict[str, int] | None = None,
    ) -> list[dict[str, str]]:
        """Return display-ready rows with exact official tier price and stock."""
        if customer_tier not in CUSTOMER_DISCOUNT_TIERS:
            raise CatalogError(
                f"Invalid customer_tier {customer_tier!r}; must be one of {CUSTOMER_DISCOUNT_TIERS}."
            )
        filtered = filter_products(
            category=category,
            base_product=base_product,
            flavor=flavor,
            pack_size=pack_size,
            search_query=search_query,
        )
        thresholds = self.get_thresholds_map()
        stock_map = stock_by_sku or {}

        rows: list[dict[str, str]] = []
        for p in filtered:
            tier_price = p.price_for_tier(customer_tier)
            current_stock = int(stock_map.get(p.stock_no, 0))
            min_threshold = int(thresholds.get(p.stock_no, DEFAULT_MIN_THRESHOLD))
            rows.append(
                {
                    "stock_no": p.stock_no,
                    "category": p.category,
                    "base_product": p.base_product,
                    "product_name": p.product_name,
                    "flavor": p.flavor,
                    "pack_size": p.pack_size,
                    "unit_type": p.unit_type,
                    "vp": format(p.vp, "f"),
                    "mrp": format(p.mrp, "f"),
                    "selected_tier": customer_tier,
                    "tier_price": format(tier_price, "f"),
                    "price_50": format(p.price_50, "f"),
                    "current_stock": str(current_stock),
                    "min_threshold": str(min_threshold),
                    "pdf_page_ref": p.pdf_page_ref,
                }
            )
        return rows
