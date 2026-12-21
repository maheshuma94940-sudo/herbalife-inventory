"""Storage abstraction, normalized table schemas, and LocalJsonCsvStore.

Design invariants (see ARCHITECTURE.md & AGENTS.md):
- Exact Decimal serialization (strings in JSON/Sheets, never floats).
- Append-only ledger friendliness with unique transaction IDs and idempotency keys.
- Production mode MUST fail fast if Google Sheets is not configured/available
  (never silently fall back to local storage).
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import uuid
from abc import ABC, abstractmethod
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Mapping, Sequence


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class StorageError(Exception):
    """Base error for storage operations."""


class DuplicateIdempotencyError(StorageError):
    """Raised when an operation attempts to reuse an existing idempotency_key."""


class RecordNotFoundError(StorageError):
    """Raised when updating a record whose primary key does not exist."""


class SchemaValidationError(StorageError):
    """Raised when a row fails table or column validation."""


class ProductionStorageUnavailableError(StorageError):
    """Raised when production mode cannot initialize GoogleSheetsStore."""


# ---------------------------------------------------------------------------
# Normalized V1 Schemas (8 Tabs / Tables — matches ARCHITECTURE.md)
# ---------------------------------------------------------------------------

TABLE_SCHEMAS: dict[str, tuple[str, ...]] = {
    "Settings": (
        "setting_key",
        "setting_value",
        "updated_at",
    ),
    "Products_Master": (
        "stock_no",
        "category",
        "base_product",
        "flavor",
        "pack_size",
        "unit_type",
        "vp",
        "mrp",
        "retail_price",
        "earn_base",
        "price_25",
        "price_35",
        "price_42",
        "price_50",
        "min_threshold",
        "is_active",
        "pdf_page_ref",
    ),
    "Stock_Ledger": (
        "txn_id",
        "idempotency_key",
        "txn_date",
        "created_at",
        "stock_no",
        "movement_type",
        "qty_signed",
        "ref_type",
        "ref_id",
        "unit_cost_snapshot",
        "notes",
        "is_voided",
        "reversed_by_txn_id",
    ),
    "Clients": (
        "client_id",
        "name",
        "phone",
        "default_discount_tier",
        "created_at",
        "notes",
    ),
    "Sales_Invoices": (
        "invoice_id",
        "line_id",
        "idempotency_key",
        "sale_date",
        "client_id",
        "client_name",
        "customer_discount_tier",
        "stock_no",
        "qty",
        "mrp_snapshot",
        "official_tier_price_snapshot",
        "selling_unit_price",
        "owner_cost_tier_snapshot",
        "owner_unit_cost_snapshot",
        "line_total",
        "line_cost",
        "line_gross_profit",
        "follow_up_date",
        "status",
        "created_at",
    ),
    "Payments_Ledger": (
        "payment_id",
        "idempotency_key",
        "entry_type",
        "invoice_id",
        "client_id",
        "client_name",
        "due_amount",
        "paid_amount",
        "payment_date",
        "follow_up_date",
        "payment_mode",
        "notes",
        "is_voided",
        "created_at",
    ),
    "Team_Exchanges": (
        "exchange_id",
        "idempotency_key",
        "exchange_date",
        "direction",
        "team_or_person_name",
        "phone",
        "stock_no",
        "qty",
        "expected_unit_value",
        "expected_total_value",
        "settlement_mode",
        "return_follow_up_date",
        "status",
        "settled_date",
        "settlement_notes",
        "stock_txn_id",
        "settlement_stock_txn_id",
        "created_at",
    ),
    "Alerts_Log": (
        "alert_id",
        "slot_key",
        "run_type",
        "sent_at",
        "low_stock_count",
        "client_due_count",
        "exchange_due_count",
        "provider",
        "delivery_status",
        "retry_count",
        "error_summary",
    ),
}

TABLE_PRIMARY_KEYS: dict[str, str] = {
    "Settings": "setting_key",
    "Products_Master": "stock_no",
    "Stock_Ledger": "txn_id",
    "Clients": "client_id",
    "Sales_Invoices": "line_id",
    "Payments_Ledger": "payment_id",
    "Team_Exchanges": "exchange_id",
    "Alerts_Log": "alert_id",
}

TABLES_WITH_IDEMPOTENCY: frozenset[str] = frozenset(
    {
        "Stock_Ledger",
        "Sales_Invoices",
        "Payments_Ledger",
        "Team_Exchanges",
    }
)


# ---------------------------------------------------------------------------
# Serialization & ID Helpers
# ---------------------------------------------------------------------------


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def generate_id(prefix: str) -> str:
    """Generate a compact, unique transaction/entity identifier."""
    clean_prefix = prefix.strip().upper()
    if not clean_prefix:
        raise ValueError("ID prefix must be non-empty.")
    return f"{clean_prefix}-{uuid.uuid4().hex[:12].upper()}"


def to_decimal(value: Any, *, field_name: str = "value") -> Decimal:
    """Safely convert a string, int, or Decimal to Decimal.

    Float inputs are rejected to avoid silent binary floating-point drift.
    """
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        raise SchemaValidationError(f"Boolean is not a valid Decimal for {field_name}.")
    if isinstance(value, float):
        raise SchemaValidationError(
            f"Float input rejected for {field_name}; pass Decimal, str, or int."
        )
    if value is None or str(value).strip() == "":
        raise SchemaValidationError(f"Missing Decimal value for {field_name}.")
    try:
        return Decimal(str(value).strip())
    except InvalidOperation as exc:
        raise SchemaValidationError(f"Invalid Decimal value for {field_name}: {value!r}") from exc


def serialize_value(value: Any) -> str:
    """Serialize Python values cleanly for JSON/Google Sheets storage."""
    if value is None:
        return ""
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, float):
        raise SchemaValidationError("Float values cannot be serialized into ledger storage; use Decimal.")
    return str(value)


def normalize_row(table: str, row: Mapping[str, Any]) -> dict[str, str]:
    """Validate and normalize a row mapping against TABLE_SCHEMAS[table]."""
    if table not in TABLE_SCHEMAS:
        raise SchemaValidationError(f"Unknown table: {table!r}")
    columns = TABLE_SCHEMAS[table]
    unknown_cols = set(row.keys()) - set(columns)
    if unknown_cols:
        raise SchemaValidationError(
            f"Unknown column(s) for {table}: {sorted(unknown_cols)}"
        )
    return {col: serialize_value(row.get(col, "")) for col in columns}


def parse_bool(value: Any) -> bool:
    """Parse stored boolean text ('TRUE'/'FALSE') reliably."""
    if isinstance(value, bool):
        return value
    return str(value).strip().upper() in {"TRUE", "1", "YES"}


# ---------------------------------------------------------------------------
# Storage Interface
# ---------------------------------------------------------------------------


class BaseStorage(ABC):
    """Abstract storage contract implemented by Local and Google Sheets stores."""

    @abstractmethod
    def bootstrap_schema(self) -> None:
        """Ensure all 8 normalized tables exist with expected headers."""

    @abstractmethod
    def get_all_rows(self, table: str) -> list[dict[str, str]]:
        """Return all rows from a table as normalized string dictionaries."""

    @abstractmethod
    def append_row(
        self,
        table: str,
        row: Mapping[str, Any],
        *,
        enforce_idempotency: bool = True,
    ) -> dict[str, str]:
        """Validate and append one row, optionally enforcing idempotency_key."""

    @abstractmethod
    def append_rows(
        self,
        table: str,
        rows: Sequence[Mapping[str, Any]],
        *,
        enforce_idempotency: bool = True,
    ) -> list[dict[str, str]]:
        """Validate and append multiple rows atomically where supported."""

    @abstractmethod
    def update_row_by_key(
        self,
        table: str,
        key_column: str,
        key_value: str,
        updates: Mapping[str, Any],
    ) -> dict[str, str]:
        """Update an existing row matched by key_column == key_value."""

    @abstractmethod
    def find_by_idempotency_key(self, table: str, idempotency_key: str) -> dict[str, str] | None:
        """Return existing row matching idempotency_key, or None."""

    def has_idempotency_key(self, table: str, idempotency_key: str) -> bool:
        """Return True if idempotency_key already exists in table."""
        return self.find_by_idempotency_key(table, idempotency_key) is not None


# ---------------------------------------------------------------------------
# Local JSON Store (Offline Dev & Automated Testing)
# ---------------------------------------------------------------------------


class LocalJsonCsvStore(BaseStorage):
    """File-backed normalized store using atomic JSON writes and thread locking."""

    def __init__(self, data_dir: str | Path = "local_data") -> None:
        self.data_dir = Path(data_dir)
        self._lock = threading.RLock()
        self.bootstrap_schema()

    def _table_path(self, table: str) -> Path:
        if table not in TABLE_SCHEMAS:
            raise SchemaValidationError(f"Unknown table: {table!r}")
        return self.data_dir / f"{table}.json"

    def _read_table_unlocked(self, table: str) -> list[dict[str, str]]:
        path = self._table_path(table)
        if not path.exists():
            return []
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise StorageError(f"Failed to read local table {table}: {exc}") from exc
        if not isinstance(payload, dict) or "rows" not in payload:
            raise StorageError(f"Corrupted local table format in {table}.")
        expected_cols = list(TABLE_SCHEMAS[table])
        if payload.get("columns") != expected_cols:
            raise SchemaValidationError(
                f"Schema mismatch in {table}: expected {expected_cols}, got {payload.get('columns')}"
            )
        rows = payload["rows"]
        if not isinstance(rows, list):
            raise StorageError(f"Invalid rows container in {table}.")
        return [dict(r) for r in rows]

    def _write_table_unlocked(self, table: str, rows: list[dict[str, str]]) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        path = self._table_path(table)
        payload = {
            "schema_version": "1.0",
            "table": table,
            "columns": list(TABLE_SCHEMAS[table]),
            "rows": rows,
        }
        tmp_fd, tmp_name = tempfile.mkstemp(prefix=f"{table}_", suffix=".tmp", dir=str(self.data_dir))
        try:
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as tmp_file:
                json.dump(payload, tmp_file, ensure_ascii=False, indent=2)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            os.replace(tmp_name, path)
        except Exception as exc:
            try:
                if os.path.exists(tmp_name):
                    os.remove(tmp_name)
            except OSError:
                pass
            raise StorageError(f"Failed to write local table {table}: {exc}") from exc

    def bootstrap_schema(self) -> None:
        with self._lock:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            for table in TABLE_SCHEMAS:
                path = self._table_path(table)
                if not path.exists():
                    self._write_table_unlocked(table, [])
                else:
                    # Validate schema header immediately on startup
                    _ = self._read_table_unlocked(table)

    def get_all_rows(self, table: str) -> list[dict[str, str]]:
        with self._lock:
            return self._read_table_unlocked(table)

    def find_by_idempotency_key(self, table: str, idempotency_key: str) -> dict[str, str] | None:
        if table not in TABLE_SCHEMAS:
            raise SchemaValidationError(f"Unknown table: {table!r}")
        if not idempotency_key:
            return None
        with self._lock:
            rows = self._read_table_unlocked(table)
            for row in rows:
                if row.get("idempotency_key") == idempotency_key:
                    return dict(row)
        return None

    def append_row(
        self,
        table: str,
        row: Mapping[str, Any],
        *,
        enforce_idempotency: bool = True,
    ) -> dict[str, str]:
        return self.append_rows(table, [row], enforce_idempotency=enforce_idempotency)[0]

    def append_rows(
        self,
        table: str,
        rows: Sequence[Mapping[str, Any]],
        *,
        enforce_idempotency: bool = True,
    ) -> list[dict[str, str]]:
        if not rows:
            return []
        with self._lock:
            existing = self._read_table_unlocked(table)
            existing_idem = {
                r.get("idempotency_key")
                for r in existing
                if r.get("idempotency_key")
            }
            normalized_batch: list[dict[str, str]] = []
            batch_idem: set[str] = set()

            for raw_row in rows:
                norm = normalize_row(table, raw_row)
                idem_key = norm.get("idempotency_key", "")
                if enforce_idempotency and table in TABLES_WITH_IDEMPOTENCY and idem_key:
                    if idem_key in existing_idem or idem_key in batch_idem:
                        raise DuplicateIdempotencyError(
                            f"Duplicate idempotency_key {idem_key!r} in {table}."
                        )
                    batch_idem.add(idem_key)
                normalized_batch.append(norm)

            existing.extend(normalized_batch)
            self._write_table_unlocked(table, existing)
            return [dict(r) for r in normalized_batch]

    def update_row_by_key(
        self,
        table: str,
        key_column: str,
        key_value: str,
        updates: Mapping[str, Any],
    ) -> dict[str, str]:
        if table not in TABLE_SCHEMAS:
            raise SchemaValidationError(f"Unknown table: {table!r}")
        columns = set(TABLE_SCHEMAS[table])
        if key_column not in columns:
            raise SchemaValidationError(f"Invalid key column {key_column!r} for {table}.")
        unknown_updates = set(updates.keys()) - columns
        if unknown_updates:
            raise SchemaValidationError(
                f"Unknown update column(s) for {table}: {sorted(unknown_updates)}"
            )

        with self._lock:
            rows = self._read_table_unlocked(table)
            target_idx: int | None = None
            for idx, row in enumerate(rows):
                if row.get(key_column) == str(key_value):
                    target_idx = idx
                    break
            if target_idx is None:
                raise RecordNotFoundError(
                    f"No row found in {table} where {key_column} == {key_value!r}."
                )
            updated_row = dict(rows[target_idx])
            for col, val in updates.items():
                updated_row[col] = serialize_value(val)
            rows[target_idx] = updated_row
            self._write_table_unlocked(table, rows)
            return dict(updated_row)


# ---------------------------------------------------------------------------
# Google Sheets Store (Production Primary Storage)
# ---------------------------------------------------------------------------

GOOGLE_SHEETS_SCOPES: tuple[str, ...] = (
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive.file",
)


def _col_index_to_a1(index_1_based: int) -> str:
    """Convert 1-based column index to Excel/Sheets A1 column letters."""
    if index_1_based < 1:
        raise ValueError("Column index must be >= 1.")
    letters: list[str] = []
    n = index_1_based
    while n > 0:
        n, rem = divmod(n - 1, 26)
        letters.append(chr(ord("A") + rem))
    return "".join(reversed(letters))


class GoogleSheetsStore(BaseStorage):
    """Google Sheets storage adapter with schema validation, idempotency, and retry."""

    def __init__(
        self,
        *,
        spreadsheet_id: str | None = None,
        service_account_info: Mapping[str, Any] | None = None,
        service_account_file: str | Path | None = None,
        spreadsheet: Any | None = None,
        max_retries: int = 3,
        retry_base_delay: float = 0.5,
    ) -> None:
        self._lock = threading.RLock()
        self._max_retries = max(1, int(max_retries))
        self._retry_base_delay = max(0.0, float(retry_base_delay))
        self._worksheets: dict[str, Any] = {}

        if spreadsheet is not None:
            self._spreadsheet = spreadsheet
        else:
            resolved_sheet_id = (spreadsheet_id or os.getenv("GOOGLE_SHEET_ID", "")).strip()
            if not resolved_sheet_id:
                raise ProductionStorageUnavailableError(
                    "Missing GOOGLE_SHEET_ID for GoogleSheetsStore."
                )
            self._spreadsheet = self._connect_spreadsheet(
                spreadsheet_id=resolved_sheet_id,
                service_account_info=service_account_info,
                service_account_file=service_account_file,
            )
        self.bootstrap_schema()

    @staticmethod
    def _connect_spreadsheet(
        *,
        spreadsheet_id: str,
        service_account_info: Mapping[str, Any] | None,
        service_account_file: str | Path | None,
    ) -> Any:
        try:
            import gspread  # type: ignore[import-not-found]
            from google.oauth2.service_account import Credentials  # type: ignore[import-not-found]
        except ImportError as exc:
            raise ProductionStorageUnavailableError(
                "Google Sheets dependencies (gspread, google-auth) are not installed."
            ) from exc

        creds = None
        if service_account_info is not None:
            creds = Credentials.from_service_account_info(
                dict(service_account_info), scopes=GOOGLE_SHEETS_SCOPES
            )
        elif service_account_file is not None:
            creds = Credentials.from_service_account_file(
                str(service_account_file), scopes=GOOGLE_SHEETS_SCOPES
            )
        else:
            raw_json = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
            env_file = os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "").strip()
            if raw_json:
                try:
                    parsed = json.loads(raw_json)
                except json.JSONDecodeError as exc:
                    raise ProductionStorageUnavailableError(
                        "Invalid JSON in GOOGLE_SERVICE_ACCOUNT_JSON."
                    ) from exc
                creds = Credentials.from_service_account_info(parsed, scopes=GOOGLE_SHEETS_SCOPES)
            elif env_file:
                creds = Credentials.from_service_account_file(env_file, scopes=GOOGLE_SHEETS_SCOPES)

        if creds is None:
            raise ProductionStorageUnavailableError(
                "Missing Google Sheets service account credentials."
            )

        try:
            client = gspread.authorize(creds)
            return client.open_by_key(spreadsheet_id)
        except Exception as exc:
            raise ProductionStorageUnavailableError(
                f"Unable to open configured Google Spreadsheet ({type(exc).__name__})."
            ) from exc

    def _with_retry(self, operation_name: str, fn: Any) -> Any:
        last_exc: Exception | None = None
        for attempt in range(1, self._max_retries + 1):
            try:
                return fn()
            except (SchemaValidationError, DuplicateIdempotencyError, RecordNotFoundError):
                raise
            except Exception as exc:
                last_exc = exc
                if attempt < self._max_retries and self._retry_base_delay > 0:
                    time.sleep(self._retry_base_delay * (2 ** (attempt - 1)))
        raise StorageError(
            f"Google Sheets operation '{operation_name}' failed after {self._max_retries} attempt(s) "
            f"({type(last_exc).__name__})."
        ) from last_exc

    def _get_worksheet_unlocked(self, table: str) -> Any:
        if table not in TABLE_SCHEMAS:
            raise SchemaValidationError(f"Unknown table: {table!r}")
        if table in self._worksheets:
            return self._worksheets[table]
        ws = self._with_retry(
            f"worksheet:{table}",
            lambda: self._spreadsheet.worksheet(table),
        )
        self._worksheets[table] = ws
        return ws

    def bootstrap_schema(self) -> None:
        with self._lock:
            existing_titles = {
                ws.title
                for ws in self._with_retry("list_worksheets", lambda: self._spreadsheet.worksheets())
            }
            for table, expected_cols in TABLE_SCHEMAS.items():
                expected_list = list(expected_cols)
                if table not in existing_titles:
                    ws = self._with_retry(
                        f"add_worksheet:{table}",
                        lambda t=table, n=len(expected_list): self._spreadsheet.add_worksheet(
                            title=t, rows=1000, cols=max(10, n)
                        ),
                    )
                    self._with_retry(
                        f"init_header:{table}",
                        lambda w=ws, cols=expected_list: w.append_row(
                            cols, value_input_option="RAW"
                        ),
                    )
                    self._worksheets[table] = ws
                else:
                    ws = self._get_worksheet_unlocked(table)
                    all_values = self._with_retry(f"read_header:{table}", lambda w=ws: w.get_all_values())
                    if not all_values:
                        self._with_retry(
                            f"init_header:{table}",
                            lambda w=ws, cols=expected_list: w.append_row(
                                cols, value_input_option="RAW"
                            ),
                        )
                    elif all_values[0] != expected_list:
                        raise SchemaValidationError(
                            f"Schema mismatch in Google Sheet tab {table!r}: "
                            f"expected {expected_list}, got {all_values[0]}"
                        )

    def _read_table_unlocked(self, table: str) -> list[dict[str, str]]:
        ws = self._get_worksheet_unlocked(table)
        values = self._with_retry(f"get_all_values:{table}", lambda: ws.get_all_values())
        if not values:
            return []
        expected_cols = list(TABLE_SCHEMAS[table])
        header = values[0]
        if header != expected_cols:
            raise SchemaValidationError(
                f"Schema mismatch in Google Sheet tab {table!r}: "
                f"expected {expected_cols}, got {header}"
            )
        rows: list[dict[str, str]] = []
        for raw in values[1:]:
            if not any(str(cell).strip() for cell in raw):
                continue
            padded = list(raw) + [""] * max(0, len(expected_cols) - len(raw))
            rows.append({col: str(padded[i]) for i, col in enumerate(expected_cols)})
        return rows

    def get_all_rows(self, table: str) -> list[dict[str, str]]:
        with self._lock:
            return self._read_table_unlocked(table)

    def find_by_idempotency_key(self, table: str, idempotency_key: str) -> dict[str, str] | None:
        if table not in TABLE_SCHEMAS:
            raise SchemaValidationError(f"Unknown table: {table!r}")
        if not idempotency_key:
            return None
        with self._lock:
            for row in self._read_table_unlocked(table):
                if row.get("idempotency_key") == idempotency_key:
                    return dict(row)
        return None

    def append_row(
        self,
        table: str,
        row: Mapping[str, Any],
        *,
        enforce_idempotency: bool = True,
    ) -> dict[str, str]:
        return self.append_rows(table, [row], enforce_idempotency=enforce_idempotency)[0]

    def append_rows(
        self,
        table: str,
        rows: Sequence[Mapping[str, Any]],
        *,
        enforce_idempotency: bool = True,
    ) -> list[dict[str, str]]:
        if not rows:
            return []
        with self._lock:
            ws = self._get_worksheet_unlocked(table)
            columns = list(TABLE_SCHEMAS[table])
            existing = self._read_table_unlocked(table)
            existing_idem = {
                r.get("idempotency_key")
                for r in existing
                if r.get("idempotency_key")
            }
            normalized_batch: list[dict[str, str]] = []
            batch_idem: set[str] = set()
            matrix: list[list[str]] = []

            for raw_row in rows:
                norm = normalize_row(table, raw_row)
                idem_key = norm.get("idempotency_key", "")
                if enforce_idempotency and table in TABLES_WITH_IDEMPOTENCY and idem_key:
                    if idem_key in existing_idem or idem_key in batch_idem:
                        raise DuplicateIdempotencyError(
                            f"Duplicate idempotency_key {idem_key!r} in {table}."
                        )
                    batch_idem.add(idem_key)
                normalized_batch.append(norm)
                matrix.append([norm[col] for col in columns])

            self._with_retry(
                f"append_rows:{table}",
                lambda: ws.append_rows(matrix, value_input_option="RAW"),
            )
            return [dict(r) for r in normalized_batch]

    def update_row_by_key(
        self,
        table: str,
        key_column: str,
        key_value: str,
        updates: Mapping[str, Any],
    ) -> dict[str, str]:
        if table not in TABLE_SCHEMAS:
            raise SchemaValidationError(f"Unknown table: {table!r}")
        columns = list(TABLE_SCHEMAS[table])
        col_set = set(columns)
        if key_column not in col_set:
            raise SchemaValidationError(f"Invalid key column {key_column!r} for {table}.")
        unknown_updates = set(updates.keys()) - col_set
        if unknown_updates:
            raise SchemaValidationError(
                f"Unknown update column(s) for {table}: {sorted(unknown_updates)}"
            )

        with self._lock:
            ws = self._get_worksheet_unlocked(table)
            values = self._with_retry(f"get_all_values:{table}", lambda: ws.get_all_values())
            if not values or values[0] != columns:
                raise SchemaValidationError(f"Schema mismatch in Google Sheet tab {table!r}.")
            key_idx = columns.index(key_column)
            target_sheet_row: int | None = None
            target_row_dict: dict[str, str] | None = None
            for sheet_row_num, raw in enumerate(values[1:], start=2):
                padded = list(raw) + [""] * max(0, len(columns) - len(raw))
                if str(padded[key_idx]) == str(key_value):
                    target_sheet_row = sheet_row_num
                    target_row_dict = {col: str(padded[i]) for i, col in enumerate(columns)}
                    break

            if target_sheet_row is None or target_row_dict is None:
                raise RecordNotFoundError(
                    f"No row found in {table} where {key_column} == {key_value!r}."
                )

            for col, val in updates.items():
                target_row_dict[col] = serialize_value(val)

            last_col = _col_index_to_a1(len(columns))
            range_a1 = f"A{target_sheet_row}:{last_col}{target_sheet_row}"
            row_values = [[target_row_dict[col] for col in columns]]
            self._with_retry(
                f"update_row:{table}:{target_sheet_row}",
                lambda: ws.update(range_a1, row_values, value_input_option="RAW"),
            )
            return dict(target_row_dict)


# ---------------------------------------------------------------------------
# Storage Factory (Strict Fail-Fast Production Guard)
# ---------------------------------------------------------------------------


def get_storage(
    *,
    env: str | None = None,
    local_dir: str | Path = "local_data",
    spreadsheet_id: str | None = None,
    service_account_info: Mapping[str, Any] | None = None,
    service_account_file: str | Path | None = None,
    spreadsheet: Any | None = None,
) -> BaseStorage:
    """Return configured storage backend.

    In production ('production' / 'prod'), GoogleSheetsStore is mandatory.
    Silent fallback to LocalJsonCsvStore is strictly forbidden.
    """
    resolved_env = (env if env is not None else os.getenv("APP_ENV", "development")).strip().lower()
    if resolved_env in {"production", "prod"}:
        return GoogleSheetsStore(
            spreadsheet_id=spreadsheet_id,
            service_account_info=service_account_info,
            service_account_file=service_account_file,
            spreadsheet=spreadsheet,
        )
    return LocalJsonCsvStore(data_dir=local_dir)
