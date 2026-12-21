"""Offline unit tests for inventory_service.py (F04-T02)."""

from __future__ import annotations

import io
from decimal import Decimal
from pathlib import Path

import pytest
from openpyxl import Workbook

from catalog_service import CatalogService
from inventory_service import (
    InsufficientStockError,
    InventoryError,
    InventoryService,
    OPENING_TEMPLATE_COLUMNS,
    ReversalError,
)
from storage import DuplicateIdempotencyError, LocalJsonCsvStore


# ---------------------------------------------------------------------------
# Stock Balance Math & Strict Negative-Stock Blocking
# ---------------------------------------------------------------------------


def test_stock_balance_math_and_negative_stock_blocking(tmp_path: Path) -> None:
    store = LocalJsonCsvStore(tmp_path)
    inv = InventoryService(store)

    assert inv.get_stock_balance("1247") == 0

    inv.record_movement(stock_no="1247", movement_type="OPENING_STOCK", qty=10)
    inv.record_movement(stock_no="1247", movement_type="PURCHASE_IN", qty=5)
    inv.record_movement(stock_no="1247", movement_type="SALE_OUT", qty=4)
    assert inv.get_stock_balance("1247") == 11

    # Single outbound exceeding available stock must fail
    with pytest.raises(InsufficientStockError):
        inv.record_movement(stock_no="1247", movement_type="SALE_OUT", qty=12)
    assert inv.get_stock_balance("1247") == 11

    # Cumulative multi-line outbound batch for repeated SKU must fail atomically
    with pytest.raises(InsufficientStockError):
        inv.record_movements(
            [
                {"stock_no": "1247", "movement_type": "SALE_OUT", "qty": 6},
                {"stock_no": "1247", "movement_type": "SALE_OUT", "qty": 6},
            ]
        )
    assert inv.get_stock_balance("1247") == 11

    # Invalid movement type and non-positive quantity rejected
    with pytest.raises(InventoryError):
        inv.record_movement(stock_no="1247", movement_type="UNKNOWN_TYPE", qty=1)
    with pytest.raises(InventoryError):
        inv.record_movement(stock_no="1247", movement_type="PURCHASE_IN", qty=0)


# ---------------------------------------------------------------------------
# Linked Reversals (No Hard Deletes)
# ---------------------------------------------------------------------------


def test_linked_reversal_restores_stock_and_blocks_double_reversal(tmp_path: Path) -> None:
    store = LocalJsonCsvStore(tmp_path)
    inv = InventoryService(store)

    open_row = inv.record_movement(stock_no="080K", movement_type="OPENING_STOCK", qty=10)
    sale_row = inv.record_movement(stock_no="080K", movement_type="SALE_OUT", qty=4)
    assert inv.get_stock_balance("080K") == 6

    rev_row = inv.reverse_movement(sale_row["txn_id"], reason="Cancelled order")
    assert rev_row["movement_type"] == "REVERSAL_IN"
    assert rev_row["qty_signed"] == "4"
    assert rev_row["ref_id"] == sale_row["txn_id"]
    assert inv.get_stock_balance("080K") == 10

    # Double reversal blocked
    with pytest.raises(ReversalError):
        inv.reverse_movement(sale_row["txn_id"])

    # Original rows remain intact in ledger (no hard deletes)
    ledger_rows = inv.get_ledger_rows(stock_no="080K")
    assert len(ledger_rows) == 3
    original_after = next(r for r in ledger_rows if r["txn_id"] == sale_row["txn_id"])
    assert original_after["reversed_by_txn_id"] == rev_row["txn_id"]

    # Reversing inbound when stock was already consumed must fail negative-stock guard
    inv.record_movement(stock_no="080K", movement_type="SALE_OUT", qty=8)
    assert inv.get_stock_balance("080K") == 2
    with pytest.raises(InsufficientStockError):
        inv.reverse_movement(open_row["txn_id"])


# ---------------------------------------------------------------------------
# Low-Stock Thresholds (0 = Alerts Disabled) & Dual Valuation
# ---------------------------------------------------------------------------


def test_low_stock_threshold_zero_and_dual_valuation(tmp_path: Path) -> None:
    store = LocalJsonCsvStore(tmp_path)
    cat = CatalogService(store)
    cat.seed_missing_products()
    inv = InventoryService(store, cat)

    inv.record_movement(stock_no="1247", movement_type="OPENING_STOCK", qty=5)
    inv.record_movement(stock_no="080K", movement_type="OPENING_STOCK", qty=2)
    # Disable low-stock alerts for 1291 while stock is 0
    cat.update_min_threshold("1291", 0)

    summary = {item["stock_no"]: item for item in inv.get_stock_summary(owner_cost_tier="50%")}
    assert len(summary) == 57

    # 1247: stock 5 > threshold 3 -> not low stock; exact Decimal dual valuation
    assert summary["1247"]["is_low_stock"] is False
    assert summary["1247"]["stock_value_owner_cost"] == Decimal("6230")  # 5 * 1246
    assert summary["1247"]["stock_value_mrp"] == Decimal("10895")  # 5 * 2179

    # 080K: stock 2 <= threshold 3 -> low stock; Afresh Tulsi 50% = 481
    assert summary["080K"]["is_low_stock"] is True
    assert summary["080K"]["stock_value_owner_cost"] == Decimal("962")  # 2 * 481
    assert summary["080K"]["stock_value_mrp"] == Decimal("1624")  # 2 * 812

    # 1291: threshold 0 -> alerts disabled, NOT in low-stock alerts, still tracked in summary
    assert summary["1291"]["alerts_disabled"] is True
    assert summary["1291"]["is_low_stock"] is False

    low_skus = {item["stock_no"] for item in inv.get_low_stock_items()}
    assert "080K" in low_skus
    assert "1247" not in low_skus
    assert "1291" not in low_skus


# ---------------------------------------------------------------------------
# 57-SKU Opening Stock Templates & Bulk Import
# ---------------------------------------------------------------------------


def test_opening_stock_templates_csv_and_xlsx_have_57_skus(tmp_path: Path) -> None:
    store = LocalJsonCsvStore(tmp_path)
    inv = InventoryService(store)

    csv_bytes = inv.generate_opening_stock_template_csv()
    csv_rows, csv_errors = inv.parse_opening_stock_file(csv_bytes, "opening_template.csv")
    assert csv_errors == []
    assert len(csv_rows) == 57

    xlsx_bytes = inv.generate_opening_stock_template_xlsx()
    xlsx_rows, xlsx_errors = inv.parse_opening_stock_file(xlsx_bytes, "opening_template.xlsx")
    assert xlsx_errors == []
    assert len(xlsx_rows) == 57


def test_opening_stock_parser_rejects_bad_excluded_and_duplicate_rows() -> None:
    bad_csv = (
        "stock_no,opening_qty,min_threshold,notes\n"
        "N387,5,3,Excluded application\n"
        "1247,-2,3,Negative qty\n"
        "080K,4,3,First\n"
        "080K,6,3,Duplicate SKU\n"
    ).encode("utf-8")

    rows, errors = InventoryService.parse_opening_stock_file(bad_csv, "bad.csv")
    assert len(rows) == 1  # only first 080K passed
    assert len(errors) == 3
    assert any("N387" in e for e in errors)
    assert any("1247" in e for e in errors)
    assert any("duplicate" in e.lower() for e in errors)

    _, ext_errors = InventoryService.parse_opening_stock_file(b"hello", "stock.txt")
    assert len(ext_errors) == 1


def test_opening_stock_bulk_import_xlsx_and_batch_idempotency(tmp_path: Path) -> None:
    store = LocalJsonCsvStore(tmp_path)
    cat = CatalogService(store)
    inv = InventoryService(store, cat)

    wb = Workbook()
    ws = wb.active
    ws.append(list(OPENING_TEMPLATE_COLUMNS))
    ws.append(["1247", "Weight Management Products", "Formula 1 Vanilla", "Vanilla", "500 gms", 8, 4, "Initial count"])
    ws.append(["080K", "Energy Products", "Afresh Tulsi", "Tulsi (Basil)", "50 gms", 5, 0, "Disable alert"])
    ws.append(["1291", "Energy Products", "Afresh Ginger", "Ginger", "50 gms", 0, 2, "Zero qty, set threshold"])
    buf = io.BytesIO()
    wb.save(buf)

    valid_rows, errors = inv.parse_opening_stock_file(buf.getvalue(), "vamsi_opening.xlsx")
    assert errors == []
    assert len(valid_rows) == 3

    result = inv.import_opening_stock_rows(
        valid_rows,
        import_batch_id="INIT-2026-04-15",
        owner_cost_tier="50%",
    )
    assert result["stock_rows_imported"] == 2  # only qty > 0 appended to Stock_Ledger
    assert result["thresholds_updated"] == 3
    assert inv.get_stock_balance("1247") == 8
    assert inv.get_stock_balance("080K") == 5
    assert inv.get_stock_balance("1291") == 0

    thresholds = cat.get_thresholds_map()
    assert thresholds["1247"] == 4
    assert thresholds["080K"] == 0
    assert thresholds["1291"] == 2

    # Re-importing the exact same batch_id must be blocked cleanly
    with pytest.raises(DuplicateIdempotencyError):
        inv.import_opening_stock_rows(valid_rows, import_batch_id="INIT-2026-04-15")
    assert inv.get_stock_balance("1247") == 8
