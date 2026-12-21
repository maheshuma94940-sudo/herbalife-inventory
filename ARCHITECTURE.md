# ARCHITECTURE.md — Vamsi Herbalife Business Management System

**Version:** 1.0 (V1 Baseline) | **Last Updated:** 2026-12-21  
**Stack:** Python 3.11+, Streamlit, Google Sheets (`gspread` + Service Account), Local JSON/CSV Fallback, `pytest`, `openpyxl`/`pandas`, Pluggable WhatsApp API + GitHub Actions Scheduler, Streamlit Community Cloud.

---

## 1. Planned Repository Layout
```text
C:\Uma\Rudransh AI Labs\Client Projects\Vamsi\
├── AGENTS.md                 # Engineering rules, modes, invariants, verification gates
├── ARCHITECTURE.md           # System design, module interfaces, schemas, formulas
├── FEATURES.md               # F00–F10 feature registry, ACs, edge cases, status
├── TASKS.md                  # Current Project State + rolling-wave task tracker
├── README.md                 # Local setup, running, testing, and deployment guide
├── requirements.txt          # Pinned Python dependencies
├── .gitignore                # Excludes secrets, venvs, caches, local data dumps
├── original _ HerbaLife.pdf  # Official India Associate Price List (15 April 2026)
├── app.py                    # Streamlit entry point & navigation shell
├── auth.py                   # Single-owner login, logout, session expiry
├── catalog_data.py           # Verified 57 Nutrition SKUs & 285 official prices
├── storage.py                # Storage abstraction (GoogleSheetsStore & LocalStore)
├── business_logic.py         # Pure Decimal inventory, pricing, sales, payment, exchange rules
├── alerts.py                 # Twice-daily WhatsApp alert builder, dedupe & pluggable sender
├── reports.py                # Dashboard KPIs, gross profit, stock valuation & exports
├── ui/                       # Modular Streamlit views (zero business math inside UI)
│   ├── dashboard_view.py
│   ├── catalog_view.py
│   ├── inventory_view.py
│   ├── sales_view.py
│   ├── receivables_view.py
│   ├── exchanges_view.py
│   └── alerts_settings_view.py
├── scripts/
│   └── run_scheduled_alerts.py  # Headless entrypoint for 9 AM & 8 PM IST cron
├── .github/workflows/
│   └── whatsapp_alerts.yml      # GitHub Actions cron (03:30 UTC & 14:30 UTC)
└── tests/                    # pytest unit, integration & reconciliation test suite
```

---

## 2. Module Boundaries & Contracts
- **`catalog_data.py`:** Immutable, verified 57-SKU master dataset (keyed by string `stock_no`, e.g., `"1247"`, `"080K"`, `"505K"`). Exposes read-only lookup, category/product/flavor/size filter helpers, and exact tier price getters (`MRP`, `25%`, `35%`, `42%`, `50%`).
- **`storage.py`:** Defines `BaseStorage` protocol with two implementations:
  - `GoogleSheetsStore` (production): Connects via Streamlit secrets / env Service Account. **Fail-fast** on errors; never falls back silently to local storage in production.
  - `LocalJsonCsvStore` (dev/test): Persists normalized tables in a local folder (`local_data/`, gitignored) for offline development and deterministic `pytest` runs.
  - Implements unique transaction IDs, idempotency key checks, optimistic concurrency guards, and ledger reconciliation helpers.
- **`business_logic.py`:** Pure, UI-independent domain services using `Decimal` for every financial calculation. All writes validate inputs, reject unauthorized negative stock, prevent overpayments/over-settlements, and record linked reversals instead of hard deletes.
- **`auth.py`:** Single-owner password/PIN verification against `st.secrets` / environment variables (hashed or constant-time compared), session timeout tracking, and explicit logout.
- **`alerts.py`:** Builds combined daily WhatsApp payload (Low-Stock + Client Payment Follow-ups + Inter-Team Follow-ups), checks `Alerts_Log` for slot-level idempotency (`YYYY-MM-DD_0900` / `YYYY-MM-DD_2000`), and dispatches through a pluggable `WhatsAppProvider` interface (default adapter: Meta WhatsApp Cloud API; easily swappable for Twilio/CallMeBot).
- **`reports.py`:** Computes Dashboard KPIs (Stock Units, Stock Value at Owner Cost & MRP, Low-Stock Count, Pending Client Dues, Pending Borrowed/Lent Counts, Monthly Sales, Collections, Gross Profit) and Excel/CSV exports.
- **`ui/` & `app.py`:** Thin presentation layer calling `business_logic.py`, `catalog_data.py`, `reports.py`, and `alerts.py`.

---

## 3. Normalized Data Schema (8 Google Sheets Tabs / Local Tables)

1. **`Settings`**
   - `setting_key` (PK), `setting_value`, `updated_at`
   - Keys: `owner_discount_tier` (default `"50%"`), `default_min_threshold` (`"3"`), `whatsapp_provider` (`"meta_cloud"`), `alert_times_ist` (`"09:00,20:00"`), `schema_version` (`"1.0"`).
2. **`Products_Master`** (57 verified Nutrition SKUs)
   - `stock_no` (PK, text), `category`, `base_product`, `flavor`, `pack_size`, `unit_type`, `vp` (Decimal), `mrp` (Decimal), `retail_price` (Decimal), `earn_base` (Decimal), `price_25` (Decimal), `price_35` (Decimal), `price_42` (Decimal), `price_50` (Decimal), `min_threshold` (int, default `3`; `0` = alerts disabled), `is_active` (bool), `pdf_page_ref` (`"Page 1 — 15 Apr 2026"`).
3. **`Stock_Ledger`** (Append-only immutable movements)
   - `txn_id` (PK), `idempotency_key` (unique), `txn_date` (ISO date), `created_at` (ISO timestamp), `stock_no` (FK), `movement_type` (`OPENING_STOCK | PURCHASE_IN | SALE_OUT | BORROW_IN | LEND_OUT | BORROW_RETURN_OUT | LEND_RETURN_IN | ADJUSTMENT_IN | ADJUSTMENT_OUT | REVERSAL`), `qty_signed` (int, `+` for in, `-` for out), `ref_type`, `ref_id`, `unit_cost_snapshot` (Decimal), `notes`, `is_voided` (bool), `reversed_by_txn_id`.
4. **`Clients`**
   - `client_id` (PK), `name`, `phone_masked_or_encrypted_ref` / `phone` (stored in Sheets only, never logged/committed), `default_discount_tier`, `created_at`, `notes`.
5. **`Sales_Invoices`** (Line-item or header+lines; V1 uses normalized `Sales_Invoices` + `Sales_Line_Items` OR flat invoice-line rows grouped by `invoice_id` — finalized in `F01-T01` before code)
   - Core fields: `invoice_id`, `line_id` (PK), `idempotency_key`, `sale_date`, `client_id`, `client_name`, `customer_discount_tier`, `stock_no`, `qty`, `mrp_snapshot`, `official_tier_price_snapshot`, `selling_unit_price`, `owner_cost_tier_snapshot`, `owner_unit_cost_snapshot`, `line_total`, `line_cost`, `line_gross_profit`, `follow_up_date`, `status` (`ACTIVE | VOIDED`), `created_at`.
6. **`Payments_Ledger`** (Append-only receipts & opening dues)
   - `payment_id` (PK), `idempotency_key`, `entry_type` (`INITIAL_PAYMENT | SUBSEQUENT_COLLECTION | OPENING_DUE | REVERSAL`), `invoice_id` (nullable for `OPENING_DUE`), `client_id`, `client_name`, `due_amount` (Decimal, >0 only for `OPENING_DUE`), `paid_amount` (Decimal), `payment_date`, `follow_up_date`, `payment_mode`, `notes`, `is_voided` (bool), `created_at`.
7. **`Team_Exchanges`** (Borrowed In & Lent Out)
   - `exchange_id` (PK), `idempotency_key`, `exchange_date`, `direction` (`BORROWED_IN | LENT_OUT`), `team_or_person_name`, `phone`, `stock_no`, `qty`, `expected_unit_value` (Decimal), `expected_total_value` (Decimal), `settlement_mode` (`STOCK_REPLACEMENT | CASH_PAYMENT`), `return_follow_up_date`, `status` (`PENDING | SETTLED | VOIDED`), `settled_date`, `settlement_notes`, `stock_txn_id`, `settlement_stock_txn_id`, `created_at`.
8. **`Alerts_Log`** (Deduplication & delivery audit)
   - `alert_id` (PK), `slot_key` (unique per scheduled run, e.g., `2026-12-22_0900_IST`), `run_type` (`SCHEDULED | MANUAL_TEST`), `sent_at`, `low_stock_count`, `client_due_count`, `exchange_due_count`, `provider`, `delivery_status` (`SENT | SKIPPED_NO_ACTION | FAILED`), `retry_count`, `error_summary` (sanitized, no phone numbers/tokens).

---

## 4. Core Business Formulas
- **Current Stock (per SKU):** `SUM(qty_signed)` across non-voided `Stock_Ledger` rows for `stock_no`. Must never drop below `0` on `SALE_OUT`, `LEND_OUT`, `BORROW_RETURN_OUT`, or `ADJUSTMENT_OUT`.
- **Low-Stock Alert Condition:** `min_threshold > 0` AND `current_stock <= min_threshold`.
- **Gross Profit (per Sale Line):** `Decimal(qty) * (selling_unit_price - owner_unit_cost_snapshot)` *(V1 tracks Gross Profit; expenses are out of scope)*.
- **Client Pending Balance:**
  - Per Invoice: `invoice_total - SUM(valid paid_amount for invoice_id)`.
  - Per Opening Due: `opening_due_amount - SUM(valid paid_amount linked to opening_due)`.
  - Payment Status: `PAID` if balance == `0`, `PARTIAL` if `0 < paid < total`, `UNPAID` if `paid == 0`. Overpayment (`paid > balance`) is strictly rejected.
- **Stock Valuation (Dashboard):** Reported at **both** `SUM(current_stock * owner_tier_cost)` (Owner Cost Value) and `SUM(current_stock * mrp)` (MRP Value).
- **Inter-Team Settlement Effects:**
  - `BORROWED_IN` creates `+qty` in `Stock_Ledger`. Settling via `STOCK_REPLACEMENT` writes `-qty` (`BORROW_RETURN_OUT`, requires available stock); settling via `CASH_PAYMENT` marks `SETTLED` with zero stock change.
  - `LENT_OUT` creates `-qty` in `Stock_Ledger`. Settling via `STOCK_REPLACEMENT` writes `+qty` (`LEND_RETURN_IN`); settling via `CASH_PAYMENT` marks `SETTLED` with zero stock change.

---

## 5. Twice-Daily WhatsApp Alert Architecture
- **Schedule:** `9:00 AM IST` (`30 3 * * *` UTC) and `8:00 PM IST` (`30 14 * * *` UTC) via GitHub Actions workflow calling `scripts/run_scheduled_alerts.py`.
- **Trigger Rule:** Evaluate all 3 sections (Low-Stock tracked SKUs, Pending Client Dues with `follow_up_date <= today`, Pending Inter-Team Exchanges with `return_follow_up_date <= today`). If ANY section has >= 1 record, format & send; if all 3 are empty, log `SKIPPED_NO_ACTION`.
- **Idempotency & Retries:** Check `Alerts_Log` by `slot_key` before sending to prevent duplicate notifications; retry transient network errors with bounded backoff.
