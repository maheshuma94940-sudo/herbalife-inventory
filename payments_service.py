"""Receivables, subsequent collections, follow-up tracking, and opening dues service (F06-T01).

Design invariants (see ARCHITECTURE.md & AGENTS.md):
- Exact Decimal arithmetic everywhere (float inputs rejected via storage.to_decimal).
- Opening dues (entry_type='OPENING_DUE') create receivables ONLY — zero impact on
  Sales_Invoices, Gross Profit, or Stock_Ledger.
- Subsequent collections strictly reject overpayment (amount > remaining balance).
- No hard deletes: payments can only be voided (is_voided=TRUE) with audit notes.
- Due/overdue follow-up queries anchor cleanly to an explicit ISO date (YYYY-MM-DD).
"""

from __future__ import annotations

import csv
import io
from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Any, Mapping, Sequence

from openpyxl import Workbook, load_workbook

from catalog_data import CUSTOMER_DISCOUNT_TIERS
from sales_service import (
    OverpaymentError,
    SalesService,
    VALID_PAYMENT_MODES,
    _compute_payment_status,
    _normalize_date_str,
)
from storage import (
    BaseStorage,
    DuplicateIdempotencyError,
    SchemaValidationError,
    generate_id,
    parse_bool,
    to_decimal,
    utc_now_iso,
)


OPENING_DUES_TEMPLATE_COLUMNS: tuple[str, ...] = (
    "client_name",
    "phone",
    "default_discount_tier",
    "opening_due_amount",
    "follow_up_date",
    "notes",
)


class PaymentsError(ValueError):
    """Base domain error for receivables and payment collection operations."""


class ReceivableNotFoundError(PaymentsError):
    """Raised when a referenced invoice or opening due obligation does not exist."""


class OpeningDuesImportError(PaymentsError):
    """Raised when an opening dues Excel/CSV upload contains validation errors."""


def _validate_iso_date_optional(raw: Any, *, field_name: str = "follow_up_date") -> str:
    """Validate optional YYYY-MM-DD date string (or date object); return '' if blank."""
    if raw is None:
        return ""
    if isinstance(raw, date):
        return raw.isoformat()
    text = str(raw).strip()
    if not text:
        return ""
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError as exc:
        raise PaymentsError(f"Invalid {field_name} {text!r}; expected YYYY-MM-DD.") from exc


class PaymentsService:
    """Domain service managing client receivables, collections, follow-ups, and opening dues."""

    PAYMENTS_TABLE = "Payments_Ledger"
    INVOICES_TABLE = "Sales_Invoices"

    def __init__(
        self,
        storage: BaseStorage,
        sales_service: SalesService | None = None,
    ) -> None:
        self._storage = storage
        self._sales = sales_service or SalesService(storage)

    # ------------------------------------------------------------------
    # Opening Dues (Zero Impact on Sales, Gross Profit, or Stock)
    # ------------------------------------------------------------------

    def create_opening_due(
        self,
        *,
        client_id: str,
        due_amount: Decimal | str | int,
        as_of_date: date | str | None = None,
        follow_up_date: date | str | None = None,
        notes: str = "",
        obligation_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Record a pre-existing client opening due without touching sales or stock."""
        client = self._sales.get_client(client_id)
        amount_dec = to_decimal(due_amount, field_name="due_amount")
        if amount_dec <= Decimal("0"):
            raise PaymentsError("Opening due amount must be > 0.")

        as_of_str = _normalize_date_str(as_of_date, default_value=date.today().isoformat())
        follow_up_str = _validate_iso_date_optional(follow_up_date, field_name="follow_up_date")

        opd_id = (obligation_id or generate_id("OPD")).strip()
        idem_key = (idempotency_key or generate_id("IDEM-OPD")).strip()
        now_iso = utc_now_iso()

        row = {
            "payment_id": generate_id("PAY"),
            "idempotency_key": idem_key,
            "entry_type": "OPENING_DUE",
            "invoice_id": opd_id,
            "client_id": client["client_id"],
            "client_name": client["name"],
            "due_amount": amount_dec,
            "paid_amount": Decimal("0"),
            "payment_date": as_of_str,
            "follow_up_date": follow_up_str,
            "payment_mode": "Opening Due",
            "notes": notes.strip() or "Pre-existing opening due",
            "is_voided": False,
            "created_at": now_iso,
        }
        saved = self._storage.append_row(
            self.PAYMENTS_TABLE,
            row,
            enforce_idempotency=True,
        )
        return {
            "obligation_id": opd_id,
            "obligation_type": "OPENING_DUE",
            "payment_id": saved["payment_id"],
            "client_id": client["client_id"],
            "client_name": client["name"],
            "origin_date": as_of_str,
            "original_amount": amount_dec,
            "total_paid": Decimal("0"),
            "balance_due": amount_dec,
            "follow_up_date": follow_up_str,
            "status": "UNPAID",
            "notes": saved["notes"],
        }

    # ------------------------------------------------------------------
    # Receivables Aggregation (Invoices + Opening Dues)
    # ------------------------------------------------------------------

    def list_receivables(
        self,
        *,
        client_id: str | None = None,
        only_open: bool = False,
        obligation_type: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return unified receivables across active Sales_Invoices and Opening Dues."""
        target_client = client_id.strip() if client_id else None
        results: list[dict[str, Any]] = []

        # 1. Active (non-reversed) invoices
        if obligation_type in (None, "All", "INVOICE"):
            for inv in self._sales.list_invoices(
                client_id=target_client,
                include_reversed=False,
            ):
                if only_open and inv["balance_due"] <= Decimal("0"):
                    continue
                results.append(
                    {
                        "obligation_id": inv["invoice_id"],
                        "obligation_type": "INVOICE",
                        "client_id": inv["client_id"],
                        "client_name": inv["client_name"],
                        "origin_date": inv["sale_date"],
                        "original_amount": inv["total_amount"],
                        "total_paid": inv["total_paid"],
                        "balance_due": inv["balance_due"],
                        "follow_up_date": inv["follow_up_date"],
                        "status": inv["status"],
                        "payments": inv["payments"],
                    }
                )

        # 2. Pre-existing opening dues from Payments_Ledger
        if obligation_type in (None, "All", "OPENING_DUE"):
            all_payments = self._storage.get_all_rows(self.PAYMENTS_TABLE)
            opening_rows = [
                r
                for r in all_payments
                if r.get("entry_type") == "OPENING_DUE"
                and not parse_bool(r.get("is_voided", "FALSE"))
            ]
            subsequent_by_opd: dict[str, list[dict[str, str]]] = defaultdict(list)
            for r in all_payments:
                if r.get("entry_type") == "SUBSEQUENT_PAYMENT":
                    ref = r.get("invoice_id", "").strip()
                    if ref:
                        subsequent_by_opd[ref].append(r)

            for opd in opening_rows:
                cid = opd.get("client_id", "").strip()
                if target_client and cid != target_client:
                    continue
                opd_id = opd.get("invoice_id", "").strip()
                original_amt = to_decimal(opd["due_amount"], field_name="due_amount")
                linked_payments = subsequent_by_opd.get(opd_id, [])
                valid_paid = sum(
                    (
                        to_decimal(p["paid_amount"], field_name="paid_amount")
                        for p in linked_payments
                        if not parse_bool(p.get("is_voided", "FALSE"))
                    ),
                    Decimal("0"),
                )
                balance = max(Decimal("0"), original_amt - valid_paid)
                status = _compute_payment_status(original_amt, valid_paid)
                if only_open and balance <= Decimal("0"):
                    continue

                results.append(
                    {
                        "obligation_id": opd_id,
                        "obligation_type": "OPENING_DUE",
                        "payment_id": opd["payment_id"],
                        "client_id": cid,
                        "client_name": opd.get("client_name", ""),
                        "origin_date": opd.get("payment_date", ""),
                        "original_amount": original_amt,
                        "total_paid": valid_paid,
                        "balance_due": balance,
                        "follow_up_date": opd.get("follow_up_date", "") if balance > Decimal("0") else "",
                        "status": status,
                        "notes": opd.get("notes", ""),
                        "payments": linked_payments,
                    }
                )

        return sorted(
            results,
            key=lambda r: (r["balance_due"] > Decimal("0"), r["origin_date"], r["obligation_id"]),
            reverse=True,
        )

    def get_receivable(self, obligation_id: str) -> dict[str, Any]:
        """Return a single receivable (INVOICE or OPENING_DUE) by obligation_id."""
        target = obligation_id.strip()
        for item in self.list_receivables(only_open=False):
            if item["obligation_id"] == target:
                return item
        raise ReceivableNotFoundError(f"Receivable not found: {obligation_id!r}")

    def list_payment_history(
        self,
        *,
        client_id: str | None = None,
        obligation_id: str | None = None,
        include_voided: bool = True,
    ) -> list[dict[str, str]]:
        """Return raw Payments_Ledger entries filtered by client or obligation."""
        rows = self._storage.get_all_rows(self.PAYMENTS_TABLE)
        out: list[dict[str, str]] = []
        for r in rows:
            if not include_voided and parse_bool(r.get("is_voided", "FALSE")):
                continue
            if client_id and r.get("client_id") != client_id.strip():
                continue
            if obligation_id and r.get("invoice_id") != obligation_id.strip():
                continue
            out.append(r)
        return sorted(out, key=lambda r: (r.get("payment_date", ""), r.get("created_at", "")), reverse=True)

    # ------------------------------------------------------------------
    # Subsequent Balance Collections & Follow-Up Updates
    # ------------------------------------------------------------------

    def record_collection(
        self,
        obligation_id: str,
        *,
        amount: Decimal | str | int,
        payment_mode: str = "Cash",
        payment_date: date | str | None = None,
        follow_up_date: date | str | None = None,
        notes: str = "",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Record a subsequent partial/full payment against an open invoice or opening due."""
        rec = self.get_receivable(obligation_id)
        if rec["balance_due"] <= Decimal("0") or rec["status"] == "PAID":
            raise PaymentsError(f"Obligation {obligation_id!r} is already fully paid.")

        paid_dec = to_decimal(amount, field_name="amount")
        if paid_dec <= Decimal("0"):
            raise PaymentsError("Collection amount must be > 0.")
        if paid_dec > rec["balance_due"]:
            raise OverpaymentError(
                f"Collection ₹{paid_dec} exceeds remaining balance ₹{rec['balance_due']} "
                f"for {rec['obligation_id']}."
            )

        mode = payment_mode.strip() or "Cash"
        if mode not in VALID_PAYMENT_MODES:
            raise PaymentsError(f"Invalid payment_mode {mode!r}; must be one of {VALID_PAYMENT_MODES}.")

        pay_date_str = _normalize_date_str(payment_date, default_value=date.today().isoformat())
        new_balance = rec["balance_due"] - paid_dec
        new_paid_total = rec["total_paid"] + paid_dec
        new_status = _compute_payment_status(rec["original_amount"], new_paid_total)

        if new_balance == Decimal("0"):
            next_follow_up = ""
        elif follow_up_date is not None:
            next_follow_up = _validate_iso_date_optional(follow_up_date, field_name="follow_up_date")
        else:
            next_follow_up = rec["follow_up_date"]

        payment_row = {
            "payment_id": generate_id("PAY"),
            "idempotency_key": (idempotency_key or generate_id("IDEM-PAY")).strip(),
            "entry_type": "SUBSEQUENT_PAYMENT",
            "invoice_id": rec["obligation_id"],
            "client_id": rec["client_id"],
            "client_name": rec["client_name"],
            "due_amount": new_balance,
            "paid_amount": paid_dec,
            "payment_date": pay_date_str,
            "follow_up_date": next_follow_up,
            "payment_mode": mode,
            "notes": notes.strip() or f"Collection for {rec['obligation_id']}",
            "is_voided": False,
            "created_at": utc_now_iso(),
        }
        saved_payment = self._storage.append_row(
            self.PAYMENTS_TABLE,
            payment_row,
            enforce_idempotency=True,
        )

        # Sync status & follow_up_date back to parent obligation
        self._sync_obligation_metadata(
            rec["obligation_id"],
            rec["obligation_type"],
            new_status=new_status,
            new_follow_up=next_follow_up,
            opening_payment_id=rec.get("payment_id"),
        )

        return {
            "payment": saved_payment,
            "obligation_id": rec["obligation_id"],
            "obligation_type": rec["obligation_type"],
            "client_id": rec["client_id"],
            "client_name": rec["client_name"],
            "paid_now": paid_dec,
            "total_paid": new_paid_total,
            "balance_due": new_balance,
            "status": new_status,
            "follow_up_date": next_follow_up,
        }

    def _sync_obligation_metadata(
        self,
        obligation_id: str,
        obligation_type: str,
        *,
        new_status: str,
        new_follow_up: str,
        opening_payment_id: str | None = None,
    ) -> None:
        if obligation_type == "INVOICE":
            lines = [
                r
                for r in self._storage.get_all_rows(self.INVOICES_TABLE)
                if r.get("invoice_id") == obligation_id and r.get("status") != "REVERSED"
            ]
            for line in lines:
                self._storage.update_row_by_key(
                    self.INVOICES_TABLE,
                    "line_id",
                    line["line_id"],
                    {"status": new_status, "follow_up_date": new_follow_up},
                )
        elif obligation_type == "OPENING_DUE" and opening_payment_id:
            self._storage.update_row_by_key(
                self.PAYMENTS_TABLE,
                "payment_id",
                opening_payment_id,
                {"follow_up_date": new_follow_up},
            )

    def update_follow_up_date(
        self,
        obligation_id: str,
        follow_up_date: date | str | None,
    ) -> dict[str, Any]:
        """Update the follow-up date of an open invoice or opening due."""
        rec = self.get_receivable(obligation_id)
        if rec["balance_due"] <= Decimal("0"):
            raise PaymentsError(f"Cannot set follow-up date on fully paid obligation {obligation_id!r}.")
        clean_date = _validate_iso_date_optional(follow_up_date, field_name="follow_up_date")
        self._sync_obligation_metadata(
            rec["obligation_id"],
            rec["obligation_type"],
            new_status=rec["status"],
            new_follow_up=clean_date,
            opening_payment_id=rec.get("payment_id"),
        )
        return self.get_receivable(obligation_id)

    def void_payment(self, payment_id: str, *, reason: str = "") -> dict[str, str]:
        """Void a payment entry without hard-deleting and resync parent obligation status."""
        target = payment_id.strip()
        rows = self._storage.get_all_rows(self.PAYMENTS_TABLE)
        entry = next((r for r in rows if r.get("payment_id") == target), None)
        if entry is None:
            raise PaymentsError(f"Payment entry not found: {payment_id!r}")
        if parse_bool(entry.get("is_voided", "FALSE")):
            raise PaymentsError(f"Payment entry {payment_id!r} is already voided.")

        entry_type = entry.get("entry_type", "")
        obligation_id = entry.get("invoice_id", "").strip()

        if entry_type == "OPENING_DUE":
            active_collections = [
                r
                for r in rows
                if r.get("entry_type") == "SUBSEQUENT_PAYMENT"
                and r.get("invoice_id") == obligation_id
                and not parse_bool(r.get("is_voided", "FALSE"))
            ]
            if active_collections:
                raise PaymentsError(
                    f"Cannot void opening due {obligation_id!r} while active collections exist; "
                    "void those collections first."
                )

        existing_note = entry.get("notes", "").strip()
        suffix = f"VOIDED: {reason.strip()}" if reason.strip() else "VOIDED"
        new_note = f"{existing_note} | {suffix}" if existing_note else suffix

        updated = self._storage.update_row_by_key(
            self.PAYMENTS_TABLE,
            "payment_id",
            target,
            {"is_voided": "TRUE", "notes": new_note},
        )

        # If a collection against an invoice was voided, resync invoice line statuses
        if entry_type in {"INITIAL_PAYMENT", "SUBSEQUENT_PAYMENT"} and obligation_id:
            try:
                rec = self.get_receivable(obligation_id)
                self._sync_obligation_metadata(
                    rec["obligation_id"],
                    rec["obligation_type"],
                    new_status=rec["status"],
                    new_follow_up=rec["follow_up_date"],
                    opening_payment_id=rec.get("payment_id"),
                )
            except ReceivableNotFoundError:
                pass

        return updated

    # ------------------------------------------------------------------
    # Due / Overdue Follow-Ups & Summary KPIs (Used by UI, F08, F09)
    # ------------------------------------------------------------------

    def get_due_follow_ups(self, *, as_of_date: date | str | None = None) -> list[dict[str, Any]]:
        """Return open receivables whose follow_up_date <= as_of_date (for UI & WhatsApp alerts)."""
        anchor_str = _normalize_date_str(as_of_date, default_value=date.today().isoformat())
        anchor = date.fromisoformat(anchor_str)
        due_items: list[dict[str, Any]] = []

        for rec in self.list_receivables(only_open=True):
            fdate_str = rec.get("follow_up_date", "").strip()
            if not fdate_str:
                continue
            try:
                fdate = date.fromisoformat(fdate_str)
            except ValueError:
                continue
            if fdate <= anchor:
                item = dict(rec)
                item["is_overdue"] = fdate < anchor
                item["due_today"] = fdate == anchor
                due_items.append(item)

        return sorted(due_items, key=lambda r: (r["follow_up_date"], r["client_name"].lower()))

    def get_receivables_summary(self, *, as_of_date: date | str | None = None) -> dict[str, Any]:
        """Return reconciled receivables KPIs across invoices and opening dues."""
        all_recs = self.list_receivables(only_open=False)
        open_recs = [r for r in all_recs if r["balance_due"] > Decimal("0")]
        due_follow_ups = self.get_due_follow_ups(as_of_date=as_of_date)

        invoice_due = sum(
            (r["balance_due"] for r in open_recs if r["obligation_type"] == "INVOICE"),
            Decimal("0"),
        )
        opening_due = sum(
            (r["balance_due"] for r in open_recs if r["obligation_type"] == "OPENING_DUE"),
            Decimal("0"),
        )
        total_collected = sum((r["total_paid"] for r in all_recs), Decimal("0"))

        return {
            "total_pending_due": invoice_due + opening_due,
            "invoice_pending_due": invoice_due,
            "opening_pending_due": opening_due,
            "open_obligations_count": len(open_recs),
            "due_follow_ups_count": len(due_follow_ups),
            "overdue_count": sum(1 for d in due_follow_ups if d["is_overdue"]),
            "total_collected": total_collected,
        }

    # ------------------------------------------------------------------
    # Bulk Opening Dues Excel / CSV Template & Idempotent Import
    # ------------------------------------------------------------------

    def generate_opening_dues_xlsx_template(self) -> bytes:
        """Generate an Excel (.xlsx) template for pre-existing client opening dues."""
        wb = Workbook()
        ws = wb.active
        ws.title = "Opening_Dues"
        ws.append(list(OPENING_DUES_TEMPLATE_COLUMNS))
        ws.append(["Sample Client", "9876543210", "MRP (0%)", "1500", date.today().isoformat(), "Pre-app balance"])

        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()

    def generate_opening_dues_csv_template(self) -> bytes:
        """Generate a UTF-8 CSV template for pre-existing client opening dues."""
        text_buf = io.StringIO()
        writer = csv.writer(text_buf)
        writer.writerow(OPENING_DUES_TEMPLATE_COLUMNS)
        writer.writerow(["Sample Client", "9876543210", "MRP (0%)", "1500", date.today().isoformat(), "Pre-app balance"])
        return text_buf.getvalue().encode("utf-8-sig")

    def parse_opening_dues_file(self, file_bytes: bytes, filename: str) -> list[dict[str, Any]]:
        """Parse and strictly validate an uploaded .xlsx or .csv opening dues file."""
        lower = filename.strip().lower()
        raw_rows: list[dict[str, Any]] = []

        if lower.endswith(".xlsx"):
            wb = load_workbook(io.BytesIO(file_bytes), data_only=True)
            ws = wb.active
            rows_iter = list(ws.iter_rows(values_only=True))
            if not rows_iter:
                raise OpeningDuesImportError("Uploaded Excel file is empty.")
            headers = [str(h).strip().lower() if h is not None else "" for h in rows_iter[0]]
            for row_vals in rows_iter[1:]:
                if all(v is None or str(v).strip() == "" for v in row_vals):
                    continue
                raw_rows.append(
                    {
                        headers[i]: row_vals[i] if i < len(row_vals) else ""
                        for i in range(len(headers))
                        if headers[i]
                    }
                )
        elif lower.endswith(".csv"):
            text = file_bytes.decode("utf-8-sig")
            reader = csv.DictReader(io.StringIO(text))
            if not reader.fieldnames:
                raise OpeningDuesImportError("Uploaded CSV file has no header row.")
            for row in reader:
                if all(v is None or str(v).strip() == "" for v in row.values()):
                    continue
                raw_rows.append({k.strip().lower(): v for k, v in row.items() if k})
        else:
            raise OpeningDuesImportError("Unsupported file type; please upload .xlsx or .csv.")

        if not raw_rows:
            raise OpeningDuesImportError("Uploaded file contains no data rows.")

        required_cols = {"client_name", "opening_due_amount"}
        present_cols = set(raw_rows[0].keys())
        missing = required_cols - present_cols
        if missing:
            raise OpeningDuesImportError(
                f"Missing required column(s): {', '.join(sorted(missing))}."
            )

        parsed: list[dict[str, Any]] = []
        errors: list[str] = []

        for idx, row in enumerate(raw_rows, start=2):
            name = str(row.get("client_name") or "").strip()
            if not name:
                errors.append(f"Row {idx}: missing client_name.")
                continue

            phone = str(row.get("phone") or "").strip()
            if phone.endswith(".0") and phone[:-2].isdigit():
                phone = phone[:-2]

            tier_raw = str(row.get("default_discount_tier") or "").strip() or "MRP (0%)"
            if tier_raw not in CUSTOMER_DISCOUNT_TIERS:
                errors.append(
                    f"Row {idx}: invalid default_discount_tier {tier_raw!r}; "
                    f"must be one of {CUSTOMER_DISCOUNT_TIERS}."
                )
                continue

            raw_amt = row.get("opening_due_amount")
            try:
                if isinstance(raw_amt, float):
                    amt_dec = to_decimal(str(raw_amt), field_name="opening_due_amount")
                else:
                    amt_dec = to_decimal(raw_amt, field_name="opening_due_amount")
                if amt_dec <= Decimal("0"):
                    raise PaymentsError("opening_due_amount must be > 0.")
            except (SchemaValidationError, PaymentsError) as exc:
                errors.append(f"Row {idx} ({name}): {exc}")
                continue

            try:
                fdate = _validate_iso_date_optional(row.get("follow_up_date"), field_name="follow_up_date")
            except PaymentsError as exc:
                errors.append(f"Row {idx} ({name}): {exc}")
                continue

            notes = str(row.get("notes") or "").strip()
            parsed.append(
                {
                    "client_name": name,
                    "phone": phone,
                    "default_discount_tier": tier_raw,
                    "opening_due_amount": amt_dec,
                    "follow_up_date": fdate,
                    "notes": notes,
                }
            )

        if errors:
            raise OpeningDuesImportError("Opening dues validation failed:\n" + "\n".join(errors))

        return parsed

    def import_opening_dues_rows(
        self,
        rows: Sequence[Mapping[str, Any]],
        *,
        batch_key: str | None = None,
        as_of_date: date | str | None = None,
    ) -> dict[str, Any]:
        """Import validated opening dues rows idempotently with zero sales/profit/stock impact."""
        if not rows:
            return {"imported_count": 0, "clients_created": 0, "total_due_imported": Decimal("0")}

        as_of_str = _normalize_date_str(as_of_date, default_value=date.today().isoformat())
        clean_batch = (batch_key or generate_id("BATCH-OPD")).strip()

        # Pre-check batch idempotency before creating any clients or rows
        existing_keys = {
            r.get("idempotency_key", "").strip()
            for r in self._storage.get_all_rows(self.PAYMENTS_TABLE)
        }
        first_key = f"opening_due:{clean_batch}:row:1"
        if first_key in existing_keys:
            raise DuplicateIdempotencyError(
                f"Opening dues batch {clean_batch!r} has already been imported."
            )

        existing_clients = self._sales.list_clients()
        clients_created = 0
        imported_count = 0
        total_due = Decimal("0")

        for idx, item in enumerate(rows, start=1):
            name = str(item["client_name"]).strip()
            phone = str(item.get("phone", "")).strip()
            tier = str(item.get("default_discount_tier", "MRP (0%)")).strip() or "MRP (0%)"

            # Match existing client by name (case-insensitive) + phone when provided
            matched = next(
                (
                    c
                    for c in existing_clients
                    if c["name"].strip().lower() == name.lower()
                    and (not phone or c.get("phone", "").strip() == phone)
                ),
                None,
            )
            if matched is None:
                matched = self._sales.create_client(
                    name=name,
                    phone=phone,
                    default_discount_tier=tier,
                    notes="Created via Opening Dues import",
                )
                existing_clients.append(matched)
                clients_created += 1

            due_amt = to_decimal(item["opening_due_amount"], field_name="opening_due_amount")
            self.create_opening_due(
                client_id=matched["client_id"],
                due_amount=due_amt,
                as_of_date=as_of_str,
                follow_up_date=item.get("follow_up_date", ""),
                notes=str(item.get("notes", "")).strip() or f"Opening dues import ({clean_batch})",
                idempotency_key=f"opening_due:{clean_batch}:row:{idx}",
            )
            imported_count += 1
            total_due += due_amt

        return {
            "batch_key": clean_batch,
            "imported_count": imported_count,
            "clients_created": clients_created,
            "total_due_imported": total_due,
        }
