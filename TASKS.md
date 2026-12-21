# TASKS.md — Vamsi Herbalife Business Management System

## Current Project State
- **Active Feature:** `F10` — End-to-End Integration, UAT & Streamlit Cloud Deployment *(planned, awaiting approval)*
- **Active Task:** None (`F10-T01` planned, awaiting approval)
- **Last Verified Task:** `F09-T03` — `ui/alerts_view.py` + `app.py` + `.github/workflows/whatsapp_alerts.yml` (live browser screenshots verified `2026-12-22` IST date, `56` low-stock + `1` due team return, `dry_run` `SENT`, missing Meta secrets `FAILED` cleanly without leaking values on 2026-12-22; **`F09` Feature Gate `VERIFIED`**)
- **Last Verified Task:** `F08-T03` — `ui/dashboard_view.py` + `app.py` default home wiring (live browser screenshot verified 100% reconciliation: `7` units, `₹8,722.00` Owner / `₹15,253.00` MRP, `56` low-stock, `₹0.00` sales/GP, `₹500.00` collections, `₹1,000.00` dues, `1 (2 units)` borrowed in on 2026-12-22; **`F08` Feature Gate `VERIFIED`**)
- **Git State:** `main` tracking `origin/main` (`https://github.com/maheshuma94940-sudo/herbalife-inventory.git`); `F08` pushed (`6d514e4`).
- **Environment & Verification Notes:**
  - Local folder (`C:\Uma\Rudransh AI Labs\Client Projects\Vamsi`), PowerShell, and Git (`2.56.1.windows.2`) are `VERIFIED_AVAILABLE`.
  - Windows agent sandbox blocks `py.exe`/`python.exe` (`WindowsApps` aliases / user-profile Python 3.12 outside connected folders). Pure-Python checks run in Cloud VM (`Python 3.11.2`); local `py -m py_compile` & `py -m pytest -q` (`pytest 9.2.0` confirmed on user's machine) follow `VERIFICATION_BLOCKED` → user local run → `VERIFIED` protocol.
- **Approved V1 Defaults (Record of Decisions):**
  - WhatsApp Provider: Pluggable adapter defaulting to **Meta WhatsApp Cloud API** (`ASSUMPTION` — swappable to Twilio/CallMeBot).
  - Profit & Stock Valuation: **Gross Profit** (`Qty * (Selling Unit Price - Owner Unit Cost)`) + Stock Value shown at **both Owner Cost and MRP** (`ASSUMPTION`).
  - Negative Stock Policy: **Strictly block** unauthorized negative stock (`ASSUMPTION`).
  - `529K` Dates Caramel Pack Size: Tagged as `500 gms` based on merged 500 gms price/VP block (`ASSUMPTION`).
- **Known Defects / Blockers:** None.
- **Next Eligible Task (Pending Approval):** `F10-T01` — `tests/test_e2e_integration.py` (full end-to-end lifecycle & financial/stock reconciliation across Auth, Settings, 57-SKU Catalog, Opening Stock, Multi-Item Sales, Partial Payments, Opening Dues, Team Exchanges, Dashboard & WhatsApp Alerts).

---

## Feature `F00` — Discovery, Requirements, PDF Audit & Governance

| Task ID | Objective | Dependencies | Status | Verification Evidence |
| :--- | :--- | :--- | :--- | :--- |
| **F00-T01** | Capability Discovery & Project Preflight (read-only) | None | `VERIFIED` | Live `client:list_dir`, PowerShell, Git (`2.56.1.windows.2`), Cloud VM Python `3.11.2` + `pdfplumber` checked on 2026-12-21; greenfield confirmed (`original _ HerbaLife.pdf`, 158,305 bytes). |
| **F00-T02** | Official PDF Full Audit (57 SKUs, 285 prices, VP, 15 categories, 7 exclusions) | `F00-T01` | `VERIFIED` | `pdfplumber` coordinate extraction + Python `Decimal` assertion script passed (`ALL ASSERTIONS PASSED`: 57 SKUs, 34 base products, 15 categories, 285 prices, strict `MRP > Retail > 25% > 35% > 42% > 50% > 0`, 7 exclusions verified). |
| **F00-T03** | Create `AGENTS.md`, `ARCHITECTURE.md`, `FEATURES.md`, `TASKS.md`, `.gitignore` + `git init` | `F00-T02` | `VERIFIED` | All 5 files written (`AGENTS.md`, `ARCHITECTURE.md`, `FEATURES.md`, `TASKS.md`, `.gitignore`) and `git init` verified via `git status` (`master`, 0 commits) & `Get-ChildItem` on 2026-12-21. |

---

## Feature `F01` — Foundation, Storage & Transaction Integrity (`VERIFIED`)

| Task ID | Objective | Dependencies | Status | Verification Evidence |
| :--- | :--- | :--- | :--- | :--- |
| **F01-T01** | Create `requirements.txt`, `README.md`, and core `storage.py` interface + `LocalJsonCsvStore` (8 normalized tables, idempotency, Decimal serialization, fail-fast prod guard) | `F00` | `VERIFIED` | Files created & confirmed; user confirmed local `py -m py_compile storage.py` passed on 2026-12-21. |
| **F01-T02** | Implement `GoogleSheetsStore` adapter (fail-fast production guard, schema bootstrap, retry/concurrency safety) | `F01-T01` | `VERIFIED` | `GoogleSheetsStore` + fail-fast `get_storage(env='production')` added to `storage.py`; user confirmed local `py -m py_compile storage.py` passed on 2026-12-21. |
| **F01-T03** | Add `tests/test_storage.py` (CRUD, idempotency, schema integrity, fail-fast production guard, reconciliation helpers) | `F01-T02` | `VERIFIED` | `py -m py_compile storage.py tests/test_storage.py` + `py -m pytest -q` passed (`13 passed in 0.43s`) on 2026-12-21. |

---

## Feature `F02` — Single-Owner Authentication, Navigation & Settings (`VERIFIED`)

| Task ID | Objective | Dependencies | Status | Verification Evidence |
| :--- | :--- | :--- | :--- | :--- |
| **F02-T01** | Implement `auth.py` (single-owner password/PIN verification via secrets/env, constant-time compare, session expiry, logout, fail-closed) and `settings_service.py` (Owner Cost Tier `25%/35%/42%/50%` default `50%`, default reorder threshold `3`, alert prefs) | `F01` | `VERIFIED` | User confirmed local `py -m py_compile auth.py settings_service.py` passed on 2026-12-21. |
| **F02-T02** | Add `tests/test_auth_and_settings.py` (fail-closed auth, valid/invalid login, session timeout, logout clear, settings defaults/validation/persistence) | `F02-T01` | `VERIFIED` | `py -m pytest -q` passed (`21 passed in 2.00s` total across `test_storage.py` + `test_auth_and_settings.py`) on 2026-12-21. |
| **F02-T03** | Create `app.py` Streamlit shell (login gate blocking unauthenticated data access, sidebar navigation, logout, and working Settings page) | `F02-T02` | `VERIFIED` | Live browser screenshot verified on 2026-12-21 (`Vamsi Herbalife Nutrition`, `Owner Cost Tier: 50%`, `Env: DEVELOPMENT`, navigation & Settings form rendered cleanly). |

---

## Feature `F03` — Official 57-SKU Catalog, Filters & Tier Pricing (`VERIFIED`)

| Task ID | Objective | Dependencies | Status | Verification Evidence |
| :--- | :--- | :--- | :--- | :--- |
| **F03-T01** | Create verified `catalog_data.py` (57 Nutrition SKUs, 34 base products, 15 categories, 285 exact PDF prices, VP, PDF page refs, 7 exclusions) + `catalog_service.py` (seed/sync to `Products_Master`, tier lookup, cascading filter helpers) | `F01`, `F02` | `VERIFIED` | Extracted live from `original _ HerbaLife.pdf` via `pdfplumber`; user confirmed local `py -m py_compile catalog_data.py catalog_service.py` passed on 2026-12-21. |
| **F03-T02** | Add `tests/test_catalog.py` (verify 57 SKUs, 15 category counts, 285 exact prices, monotonicity, `080K` vs `1291` quirk, 7 exclusions absent, cascading filters) | `F03-T01` | `VERIFIED` | `py -m pytest -q` passed (`27 passed in 0.63s` total across `test_storage.py` + `test_auth_and_settings.py` + `test_catalog.py`) on 2026-12-21. |
| **F03-T03** | Build `ui/catalog_view.py` and wire into `app.py` (`All Products` view, `Category → Base Product → Flavor → Pack Size/Unit` cascading filters, instant SKU/name search, Customer Discount Level dropdown) | `F03-T02` | `VERIFIED` | Live browser screenshot verified on 2026-12-21 (`57 / 57` SKUs, 15 categories, cascading filters, MRP + Owner Cost 50% columns rendered cleanly). |

---

## Feature `F04` — Inventory Ledger, Opening Stock & Custom Thresholds (`VERIFIED`)

| Task ID | Objective | Dependencies | Status | Verification Evidence |
| :--- | :--- | :--- | :--- | :--- |
| **F04-T01** | Implement `inventory_service.py` (audit-safe `Stock_Ledger`, `Current Stock = Valid In - Valid Out`, strict negative-stock guard, linked reversals, low-stock detection with `0 = disabled`, 57-SKU Opening Stock Excel/CSV template generator & idempotent importer) | `F01`, `F03` | `VERIFIED` | User confirmed local `py -m py_compile inventory_service.py` passed on 2026-12-21. |
| **F04-T02** | Add `tests/test_inventory.py` (stock balance math, negative-stock blocking, linked reversal, threshold `0` suppression, Excel/CSV template & bulk import validation/idempotency) | `F04-T01` | `VERIFIED` | `py -m pytest -q` passed (`33 passed in 1.20s` total across all 4 test files) on 2026-12-21. |
| **F04-T03** | Build `ui/inventory_view.py` and wire live `stock_by_sku` into `app.py` & `Catalog & Prices` (Stock Summary, Manual Opening Stock/Purchase/Adjustment, 57-SKU Excel/CSV upload/download, Per-SKU threshold editor) | `F04-T02` | `VERIFIED` | Live browser screenshot verified on 2026-12-21 (`4114` qty `5`, `₹6,230.00` Owner 50%, `₹10,895.00` MRP, Low-Stock `56`). |

---

## Feature `F05` — Clients, Multi-Item Billing & Initial Payments (`VERIFIED`)

| Task ID | Objective | Dependencies | Status | Verification Evidence |
| :--- | :--- | :--- | :--- | :--- |
| **F05-T01** | Implement `sales_service.py` (client directory CRUD, multi-item invoice creation with custom selling price override, immutable price/cost snapshots, Gross Profit, atomic stock deduction with repeated-SKU negative-stock guard, initial full/partial/unpaid payment + overpayment block, linked invoice reversal) | `F03`, `F04` | `VERIFIED` | `py -m pytest -q` passed (`38 passed in 1.38s` total across all 5 test files) on 2026-12-21. |
| **F05-T02** | Add `tests/test_sales.py` (client CRUD, multi-line invoice math, Gross Profit, custom override, repeated-SKU negative-stock block, overpayment rejection, linked reversal restoring stock) | `F05-T01` | `VERIFIED` | `py -m pytest -q` passed (`38 passed in 1.38s` total across all 5 test files) on 2026-12-21. |
| **F05-T03** | Build `ui/sales_view.py` and wire into `app.py` (Client Directory, Multi-Item Invoice Builder, Invoice History & Linked Reversal) | `F05-T02` | `VERIFIED` | Live browser screenshots verified on 2026-12-21 (`INV-4064A7727BEA` `-2` & `INV-799654C05EED` `-1` + linked `REVERSAL_IN` `+2`/`+1` restoring `4114` stock back to `5`, `unit_cost_snapshot=1246`, zero hard deletes). |

---

## Feature `F06` — Receivables, Subsequent Collections & Opening Dues (`VERIFIED`)

| Task ID | Objective | Dependencies | Status | Verification Evidence |
| :--- | :--- | :--- | :--- | :--- |
| **F06-T01** | Implement `payments_service.py` (open receivables aggregation across invoices + opening dues, subsequent partial/full balance collections with overpayment guard, invoice status & follow-up date sync, due/overdue follow-up query, manual & Excel/CSV Opening Dues template + idempotent importer with zero impact on sales/profit/stock) | `F05` | `VERIFIED` | User confirmed local `py -m py_compile payments_service.py` passed on 2026-12-21. |
| **F06-T02** | Add `tests/test_payments.py` (subsequent partial/full collection math, overpayment block, opening dues zero-impact on sales/profit/stock, follow-up due/overdue queries, Excel/CSV opening dues validation & duplicate prevention) | `F06-T01` | `VERIFIED` | `py -m pytest -q` passed (`42 passed in 1.27s` total across all 6 test files) on 2026-12-21. |
| **F06-T03** | Build `ui/payments_view.py` and wire into `app.py` (Pending Dues Summary, Record Collection, Opening Dues Manual + Excel/CSV Import, Due/Overdue Follow-Ups) | `F06-T02` | `VERIFIED` | Live browser screenshot verified on 2026-12-21 (`OPD-F444B53E2971` Mahesh `₹1,500.00` original, `₹500.00` paid, `₹1,000.00` balance `PARTIAL`, `Invoice Dues ₹0.00`). |

---

## Feature `F07` — Inter-Team Borrowed/Lent Exchanges & Settlements (`VERIFIED`)

| Task ID | Objective | Dependencies | Status | Verification Evidence |
| :--- | :--- | :--- | :--- | :--- |
| **F07-T01** | Implement `exchanges_service.py` (`Team_Exchanges` ledger, `BORROWED_IN` `+stock` / `LENT_OUT` `-stock` w/ negative-stock block, `STOCK_REPLACEMENT` vs `CASH_PAYMENT` settlements, return follow-up tracking & due/overdue queries, double-settlement guard) | `F04` | `VERIFIED` | `py -m pytest -q` passed (`47 passed in 1.39s` total across all 7 test files) on 2026-12-21. |
| **F07-T02** | Add `tests/test_exchanges.py` (stock impact on borrow/lend, insufficient-stock block on lend/replace, cash settlement zero-stock impact, double-settlement block, due/overdue return follow-ups) | `F07-T01` | `VERIFIED` | `py -m pytest -q` passed (`47 passed in 1.39s` total across all 7 test files) on 2026-12-21. |
| **F07-T03** | Build `ui/exchanges_view.py` and wire into `app.py` (Record Borrow/Lent, Pending Exchanges & Settlement, Due/Overdue Return Follow-Ups, History) | `F07-T02` | `VERIFIED` | Live browser screenshot verified on 2026-12-21 (`EXG-08508A1860E1` `BORROWED_IN` `4114 × 2`, `₹2,492.00` value, `0` overdue for `2026-12-22`, stock-effect hint rendered cleanly). |

---

## Feature `F08` — Dashboard & Reports (`VERIFIED`)

| Task ID | Objective | Dependencies | Status | Verification Evidence |
| :--- | :--- | :--- | :--- | :--- |
| **F08-T01** | Implement `dashboard_service.py` (reconciled live KPIs: stock units, dual Owner Cost + MRP valuation, low-stock count, client dues, pending borrowed/lent counts, monthly sales/collections/Gross Profit clearly labeled, plus CSV/Excel export builders) | `F04`, `F06`, `F07` | `VERIFIED` | `py -m pytest -q` passed (`49 passed in 1.49s` total across all 8 test files) on 2026-12-21. |
| **F08-T02** | Add `tests/test_dashboard.py` (100% reconciliation across ledgers, reversed invoices & voided payments excluded, opening dues excluded from sales & Gross Profit, monthly filter, CSV/Excel exports) | `F08-T01` | `VERIFIED` | `py -m pytest -q` passed (`49 passed in 1.49s` total across all 8 test files) on 2026-12-21. |
| **F08-T03** | Build `ui/dashboard_view.py` and wire as default home screen in `app.py` (KPI cards, charts, action queue, CSV/Excel downloads) | `F08-T02` | `VERIFIED` | Live browser screenshot verified 100% reconciliation on 2026-12-22 (`7` units, `₹8,722.00` Owner / `₹15,253.00` MRP, `56` low-stock, `₹0.00` sales/GP, `₹500.00` collections, `₹1,000.00` dues, `1 (2 units)` borrowed in). |

---

## Feature `F09` — Twice-Daily WhatsApp Alerts & Scheduler (`VERIFIED`)

| Task ID | Objective | Dependencies | Status | Verification Evidence |
| :--- | :--- | :--- | :--- | :--- |
| **F09-T01** | Implement `alerts_service.py` (combined IST summary message for low-stock + due client payments + due team exchanges, triggers if ANY section non-empty, `Alerts_Log` slot deduplication, pluggable Meta Cloud API / Twilio / CallMeBot adapter, zero secret/phone logging) + `scripts/send_scheduled_alerts.py` | `F04`, `F06`, `F07` | `VERIFIED` | `py -m pytest -q` passed (`54 passed in 2.13s` total across all 9 test files) on 2026-12-22. |
| **F09-T02** | Add `tests/test_alerts.py` (trigger when 0 low-stock but dues exist, slot deduplication morning/evening IST, dry-run/test mode, adapter error logging without leaking secrets/phone numbers) | `F09-T01` | `VERIFIED` | `py -m pytest -q` passed (`54 passed in 2.13s` total across all 9 test files) on 2026-12-22. |
| **F09-T03** | Build `ui/alerts_view.py`, wire into `app.py` (Preview, Test Send, History Log), and create `.github/workflows/whatsapp_alerts.yml` (9 AM & 8 PM IST cron: `30 3 * * *` and `30 14 * * *` UTC) | `F09-T02` | `VERIFIED` | Live browser screenshots verified on 2026-12-22 (`2026-12-22` IST, `56` low-stock + `1` due team return, `dry_run` `SENT`, missing Meta secrets `FAILED` cleanly without leaking values). |

---

## Feature `F10` — End-to-End Integration, UAT & Streamlit Cloud Deployment (`PLANNED`)

| Task ID | Proposed Objective | Dependencies | Status | Verification Evidence |
| :--- | :--- | :--- | :--- | :--- |
| **F10-T01** | Add `tests/test_e2e_integration.py` (full V1 business lifecycle + financial/stock reconciliation across all 8 tables, fail-fast production guard, and scheduled CLI dry-run smoke test) | `F08`, `F09` | `PLANNED` | — |
| **F10-T02** | Update `README.md` with complete Streamlit Community Cloud, Google Sheets service account, Meta WhatsApp Cloud API, and GitHub Actions secrets deployment guide + `.streamlit/secrets.toml.example` & UAT checklist | `F10-T01` | `PLANNED` | — |
