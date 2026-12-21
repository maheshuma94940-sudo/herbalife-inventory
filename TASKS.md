# TASKS.md — Vamsi Herbalife Business Management System

## Current Project State
- **Active Feature:** `F03` — Official 57-SKU Catalog, Filters & Tier Pricing *(planned, awaiting approval)*
- **Active Task:** None (`F03-T01` planned, awaiting approval)
- **Last Verified Task:** `F02-T03` — `app.py` Streamlit shell (live login + Settings UI verified in browser on 2026-12-21; **`F02` Feature Gate `VERIFIED`**)
- **Git State:** `main` tracking `origin/main` (`https://github.com/maheshuma94940-sudo/herbalife-inventory.git`); root commit `2f93938` (`F00` + `F01`) pushed; `F02` uncommitted locally.
- **Environment & Verification Notes:**
  - Local folder (`C:\Uma\Rudransh AI Labs\Client Projects\Vamsi`), PowerShell, and Git (`2.56.1.windows.2`) are `VERIFIED_AVAILABLE`.
  - Windows agent sandbox blocks `py.exe`/`python.exe` (`WindowsApps` aliases / user-profile Python 3.12 outside connected folders). Pure-Python checks run in Cloud VM (`Python 3.11.2`); local `py -m py_compile` & `py -m pytest -q` (`pytest 9.2.0` confirmed on user's machine) follow `VERIFICATION_BLOCKED` → user local run → `VERIFIED` protocol.
- **Approved V1 Defaults (Record of Decisions):**
  - WhatsApp Provider: Pluggable adapter defaulting to **Meta WhatsApp Cloud API** (`ASSUMPTION` — swappable to Twilio/CallMeBot).
  - Profit & Stock Valuation: **Gross Profit** (`Qty * (Selling Unit Price - Owner Unit Cost)`) + Stock Value shown at **both Owner Cost and MRP** (`ASSUMPTION`).
  - Negative Stock Policy: **Strictly block** unauthorized negative stock (`ASSUMPTION`).
  - `529K` Dates Caramel Pack Size: Tagged as `500 gms` based on merged 500 gms price/VP block (`ASSUMPTION`).
- **Known Defects / Blockers:** None.
- **Next Eligible Task (Pending Approval):** `F03-T01` — Verified 57-SKU `catalog_data.py` (exact PDF prices, VP, 15 categories, 7 exclusions).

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

## Feature `F03` — Official 57-SKU Catalog, Filters & Tier Pricing (`PLANNED`)

| Task ID | Proposed Objective | Dependencies | Status | Verification Evidence |
| :--- | :--- | :--- | :--- | :--- |
| **F03-T01** | Create verified `catalog_data.py` (57 Nutrition SKUs, 34 base products, 15 categories, 285 exact PDF prices, VP, PDF page refs, 7 exclusions) + `catalog_service.py` (seed/sync to `Products_Master`, tier lookup, cascading filter helpers) | `F01`, `F02` | `PLANNED` | — |
| **F03-T02** | Add `tests/test_catalog.py` (verify 57 SKUs, 15 category counts, 285 exact prices, monotonicity, `080K` vs `1291` quirk, 7 exclusions absent, cascading filters) | `F03-T01` | `PLANNED` | — |
| **F03-T03** | Build `ui/catalog_view.py` and wire into `app.py` (`All Products` view, `Category → Base Product → Flavor → Pack Size/Unit` cascading filters, instant SKU/name search, Customer Discount Level dropdown) | `F03-T02` | `PLANNED` | — |
