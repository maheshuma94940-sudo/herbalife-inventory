"""Offline unit tests for storage.py (LocalJsonCsvStore, GoogleSheetsStore, fail-fast factory)."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from storage import (
    DuplicateIdempotencyError,
    GoogleSheetsStore,
    LocalJsonCsvStore,
    ProductionStorageUnavailableError,
    RecordNotFoundError,
    SchemaValidationError,
    StorageError,
    TABLE_SCHEMAS,
    _col_index_to_a1,
    generate_id,
    get_storage,
    normalize_row,
    parse_bool,
    serialize_value,
    to_decimal,
)


# ---------------------------------------------------------------------------
# In-memory Google Sheets fakes for deterministic offline testing
# ---------------------------------------------------------------------------


class FakeWorksheet:
    """Minimal gspread.Worksheet fake supporting RAW append and A1 row updates."""

    def __init__(self, title: str, initial_rows: list[list[str]] | None = None) -> None:
        self.title = title
        self._rows: list[list[str]] = [list(r) for r in (initial_rows or [])]
        self.last_update_range: str | None = None
        self.failures_remaining: int = 0

    def _maybe_fail(self) -> None:
        if self.failures_remaining > 0:
            self.failures_remaining -= 1
            raise RuntimeError("Simulated transient Google Sheets 429 error")

    def get_all_values(self) -> list[list[str]]:
        self._maybe_fail()
        return [list(r) for r in self._rows]

    def append_row(self, values: list[str], value_input_option: str = "RAW") -> None:
        assert value_input_option == "RAW"
        self._maybe_fail()
        self._rows.append([str(v) for v in values])

    def append_rows(self, values: list[list[str]], value_input_option: str = "RAW") -> None:
        assert value_input_option == "RAW"
        self._maybe_fail()
        for row in values:
            self._rows.append([str(v) for v in row])

    def update(self, range_name: str, values: list[list[str]], value_input_option: str = "RAW") -> None:
        assert value_input_option == "RAW"
        self._maybe_fail()
        self.last_update_range = range_name
        # Parse 1-based row index from "A<row>:<col><row>"
        start_cell = range_name.split(":")[0]
        row_num = int("".join(ch for ch in start_cell if ch.isdigit()))
        row_idx = row_num - 1
        while len(self._rows) <= row_idx:
            self._rows.append([])
        self._rows[row_idx] = [str(v) for v in values[0]]


class FakeSpreadsheet:
    """Minimal gspread.Spreadsheet fake."""

    def __init__(self, worksheets: list[FakeWorksheet] | None = None) -> None:
        self._sheets: dict[str, FakeWorksheet] = {
            ws.title: ws for ws in (worksheets or [])
        }

    def worksheets(self) -> list[FakeWorksheet]:
        return list(self._sheets.values())

    def worksheet(self, title: str) -> FakeWorksheet:
        if title not in self._sheets:
            raise KeyError(f"Worksheet not found: {title}")
        return self._sheets[title]

    def add_worksheet(self, title: str, rows: int = 1000, cols: int = 10) -> FakeWorksheet:
        ws = FakeWorksheet(title)
        self._sheets[title] = ws
        return ws


# ---------------------------------------------------------------------------
# Serialization, Decimal & Helper Tests
# ---------------------------------------------------------------------------


def test_to_decimal_accepts_safe_types_and_rejects_floats() -> None:
    assert to_decimal(Decimal("2179.00")) == Decimal("2179.00")
    assert to_decimal("1246.50") == Decimal("1246.50")
    assert to_decimal(500) == Decimal("500")

    with pytest.raises(SchemaValidationError):
        to_decimal(1246.50, field_name="price_50")
    with pytest.raises(SchemaValidationError):
        to_decimal(True, field_name="qty")
    with pytest.raises(SchemaValidationError):
        to_decimal("", field_name="mrp")
    with pytest.raises(SchemaValidationError):
        to_decimal("not-a-number", field_name="mrp")


def test_serialize_value_and_parse_bool_and_helpers() -> None:
    assert serialize_value(None) == ""
    assert serialize_value(Decimal("0.000010")) == "0.000010"
    assert serialize_value(True) == "TRUE"
    assert serialize_value(False) == "FALSE"
    assert serialize_value(date(2026, 4, 15)) == "2026-04-15"

    with pytest.raises(SchemaValidationError):
        serialize_value(19.99)

    assert parse_bool("TRUE") is True
    assert parse_bool("false") is False
    assert parse_bool(True) is True

    generated = generate_id("txn")
    assert generated.startswith("TXN-")
    assert len(generated) == 16

    assert _col_index_to_a1(1) == "A"
    assert _col_index_to_a1(26) == "Z"
    assert _col_index_to_a1(27) == "AA"
    with pytest.raises(ValueError):
        _col_index_to_a1(0)


def test_normalize_row_validates_table_and_columns() -> None:
    row = normalize_row(
        "Settings",
        {"setting_key": "owner_cost_tier", "setting_value": "50%"},
    )
    assert row == {
        "setting_key": "owner_cost_tier",
        "setting_value": "50%",
        "updated_at": "",
    }

    with pytest.raises(SchemaValidationError):
        normalize_row("NonExistentTable", {"a": "1"})
    with pytest.raises(SchemaValidationError):
        normalize_row("Settings", {"setting_key": "k", "unexpected_col": "v"})


# ---------------------------------------------------------------------------
# LocalJsonCsvStore Tests
# ---------------------------------------------------------------------------


def test_local_store_bootstrap_and_reload_persistence(tmp_path: Path) -> None:
    store = LocalJsonCsvStore(tmp_path)
    for table in TABLE_SCHEMAS:
        path = tmp_path / f"{table}.json"
        assert path.exists()
        assert store.get_all_rows(table) == []

    store.append_row(
        "Stock_Ledger",
        {
            "txn_id": "TXN-001",
            "idempotency_key": "open-1247-1",
            "txn_date": date(2026, 4, 15),
            "stock_no": "1247",
            "movement_type": "OPENING_STOCK",
            "qty_signed": 10,
            "unit_cost_snapshot": Decimal("1246.00"),
            "is_voided": False,
        },
    )

    reloaded = LocalJsonCsvStore(tmp_path)
    rows = reloaded.get_all_rows("Stock_Ledger")
    assert len(rows) == 1
    assert rows[0]["txn_id"] == "TXN-001"
    assert rows[0]["txn_date"] == "2026-04-15"
    assert rows[0]["unit_cost_snapshot"] == "1246.00"
    assert rows[0]["is_voided"] == "FALSE"


def test_local_store_rejects_corrupted_schema_header(tmp_path: Path) -> None:
    _ = LocalJsonCsvStore(tmp_path)
    bad_file = tmp_path / "Settings.json"
    bad_file.write_text(
        json.dumps({"schema_version": "1.0", "table": "Settings", "columns": ["wrong"], "rows": []}),
        encoding="utf-8",
    )
    with pytest.raises(SchemaValidationError):
        LocalJsonCsvStore(tmp_path)


def test_local_store_idempotency_single_and_atomic_batch(tmp_path: Path) -> None:
    store = LocalJsonCsvStore(tmp_path)
    store.append_row(
        "Payments_Ledger",
        {
            "payment_id": "PAY-001",
            "idempotency_key": "pay-key-1",
            "entry_type": "COLLECTION",
            "paid_amount": Decimal("500.00"),
        },
    )
    assert store.has_idempotency_key("Payments_Ledger", "pay-key-1") is True
    found = store.find_by_idempotency_key("Payments_Ledger", "pay-key-1")
    assert found is not None and found["payment_id"] == "PAY-001"

    # Sequential duplicate must be rejected
    with pytest.raises(DuplicateIdempotencyError):
        store.append_row(
            "Payments_Ledger",
            {
                "payment_id": "PAY-002",
                "idempotency_key": "pay-key-1",
                "entry_type": "COLLECTION",
                "paid_amount": Decimal("500.00"),
            },
        )

    # Batch with internal duplicate must fail atomically without writing first row
    with pytest.raises(DuplicateIdempotencyError):
        store.append_rows(
            "Payments_Ledger",
            [
                {"payment_id": "PAY-003", "idempotency_key": "pay-key-2", "paid_amount": Decimal("100.00")},
                {"payment_id": "PAY-004", "idempotency_key": "pay-key-2", "paid_amount": Decimal("200.00")},
            ],
        )
    assert len(store.get_all_rows("Payments_Ledger")) == 1


def test_local_store_update_row_by_key(tmp_path: Path) -> None:
    store = LocalJsonCsvStore(tmp_path)
    store.append_row(
        "Settings",
        {"setting_key": "owner_cost_tier", "setting_value": "50%", "updated_at": "2026-04-15T00:00:00+00:00"},
    )
    updated = store.update_row_by_key(
        "Settings",
        "setting_key",
        "owner_cost_tier",
        {"setting_value": "42%"},
    )
    assert updated["setting_value"] == "42%"
    assert store.get_all_rows("Settings")[0]["setting_value"] == "42%"

    with pytest.raises(RecordNotFoundError):
        store.update_row_by_key("Settings", "setting_key", "missing", {"setting_value": "x"})
    with pytest.raises(SchemaValidationError):
        store.update_row_by_key("Settings", "bad_col", "owner_cost_tier", {"setting_value": "x"})
    with pytest.raises(SchemaValidationError):
        store.update_row_by_key("Settings", "setting_key", "owner_cost_tier", {"bad_col": "x"})


# ---------------------------------------------------------------------------
# GoogleSheetsStore Tests (Offline Mocked Spreadsheet)
# ---------------------------------------------------------------------------


def test_google_sheets_store_bootstrap_crud_and_idempotency() -> None:
    fake_book = FakeSpreadsheet()
    store = GoogleSheetsStore(spreadsheet=fake_book, max_retries=2, retry_base_delay=0.0)

    # All 8 normalized tabs created with exact headers
    assert set(fake_book._sheets.keys()) == set(TABLE_SCHEMAS.keys())
    for table, cols in TABLE_SCHEMAS.items():
        assert fake_book.worksheet(table).get_all_values() == [list(cols)]

    store.append_rows(
        "Stock_Ledger",
        [
            {
                "txn_id": "TXN-101",
                "idempotency_key": "gs-idem-1",
                "stock_no": "1247",
                "qty_signed": 5,
                "unit_cost_snapshot": Decimal("1246.00"),
                "is_voided": False,
            },
            {
                "txn_id": "TXN-102",
                "idempotency_key": "gs-idem-2",
                "stock_no": "080K",
                "qty_signed": -2,
                "unit_cost_snapshot": Decimal("481.00"),
                "is_voided": False,
            },
        ],
    )
    rows = store.get_all_rows("Stock_Ledger")
    assert len(rows) == 2
    assert rows[1]["stock_no"] == "080K"
    assert rows[1]["unit_cost_snapshot"] == "481.00"

    # Duplicate idempotency_key rejected without appending
    with pytest.raises(DuplicateIdempotencyError):
        store.append_row(
            "Stock_Ledger",
            {"txn_id": "TXN-103", "idempotency_key": "gs-idem-1", "stock_no": "1247"},
        )
    assert len(store.get_all_rows("Stock_Ledger")) == 2

    # Update second data row (sheet row 3, since header is row 1)
    updated = store.update_row_by_key(
        "Stock_Ledger",
        "txn_id",
        "TXN-102",
        {"is_voided": True, "reversed_by_txn_id": "TXN-104"},
    )
    assert updated["is_voided"] == "TRUE"
    assert updated["reversed_by_txn_id"] == "TXN-104"
    ws = fake_book.worksheet("Stock_Ledger")
    expected_last_col = _col_index_to_a1(len(TABLE_SCHEMAS["Stock_Ledger"]))
    assert ws.last_update_range == f"A3:{expected_last_col}3"

    with pytest.raises(RecordNotFoundError):
        store.update_row_by_key("Stock_Ledger", "txn_id", "TXN-999", {"is_voided": True})


def test_google_sheets_store_rejects_header_mismatch() -> None:
    bad_sheet = FakeWorksheet("Settings", [["wrong_header"]])
    fake_book = FakeSpreadsheet([bad_sheet])
    with pytest.raises(SchemaValidationError):
        GoogleSheetsStore(spreadsheet=fake_book, retry_base_delay=0.0)


def test_google_sheets_store_retries_transient_errors_and_surfaces_exhaustion() -> None:
    fake_book = FakeSpreadsheet()
    store = GoogleSheetsStore(spreadsheet=fake_book, max_retries=3, retry_base_delay=0.0)
    ws = fake_book.worksheet("Settings")

    # Fails twice, succeeds on 3rd attempt
    ws.failures_remaining = 2
    store.append_row("Settings", {"setting_key": "owner_cost_tier", "setting_value": "50%"})
    assert len(store.get_all_rows("Settings")) == 1

    # Exceeds max_retries -> raises StorageError
    ws.failures_remaining = 5
    with pytest.raises(StorageError):
        store.get_all_rows("Settings")


# ---------------------------------------------------------------------------
# Factory Fail-Fast Guard Tests
# ---------------------------------------------------------------------------


def test_get_storage_development_uses_local_store(tmp_path: Path) -> None:
    store = get_storage(env="development", local_dir=tmp_path)
    assert isinstance(store, LocalJsonCsvStore)


def test_get_storage_production_fails_fast_without_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GOOGLE_SHEET_ID", raising=False)
    monkeypatch.delenv("GOOGLE_SERVICE_ACCOUNT_JSON", raising=False)
    monkeypatch.delenv("GOOGLE_SERVICE_ACCOUNT_FILE", raising=False)

    with pytest.raises(ProductionStorageUnavailableError):
        get_storage(env="production", local_dir=tmp_path)

    # Confirm no silent local fallback files were created in tmp_path
    assert list(tmp_path.iterdir()) == []


def test_get_storage_production_accepts_injected_spreadsheet() -> None:
    fake_book = FakeSpreadsheet()
    store = get_storage(env="prod", spreadsheet=fake_book)
    assert isinstance(store, GoogleSheetsStore)
