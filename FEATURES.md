# FEATURES.md — Vamsi Herbalife Business Management System

**Last Updated:** 2026-12-21 | **V1 Scope Lock:** Single-Owner Herbalife Inventory, Sales/Payments, Inter-Team Exchanges & Twice-Daily WhatsApp Alerts

---

## Feature Roadmap & Status

| Feature ID | Name | Dependencies | Status |
| :--- | :--- | :--- | :--- |
| **F00** | Discovery, Requirements, PDF Audit & Governance | None | `VERIFIED` *(3/3 tasks verified)* |
| **F01** | Foundation, Storage Abstraction & Transaction Integrity | F00 | `VERIFIED` *(3/3 tasks verified; 13/13 pytest passed)* |
| **F02** | Single-Owner Authentication, Navigation & Settings | F01 | `VERIFIED` *(3/3 tasks verified; 21/21 pytest + live browser verified)* |
| **F03** | Official 57-SKU Catalog, Filters & Tier Pricing | F01, F02 | `VERIFIED` *(3/3 tasks verified; 27/27 pytest + live browser verified)* |
| **F04** | Inventory Ledger, Opening Stock & Custom Thresholds | F01, F03 | `VERIFIED` *(3/3 tasks verified; 33/33 pytest + live browser verified)* |
| **F05** | Clients, Multi-Item Billing & Initial Payments | F03, F04 | `VERIFIED` *(3/3 tasks verified; 38/38 pytest + live browser & linked reversal verified)* |
| **F06** | Receivables, Subsequent Collections & Opening Dues | F05 | `VERIFIED` *(3/3 tasks verified; 42/42 pytest + live browser verified)* |
| **F07** | Inter-Team Borrowed/Lent Exchanges & Settlements | F04 | `VERIFIED` *(3/3 tasks verified; 47/47 pytest + live browser verified)* |
| **F08** | Dashboard & Reports (Gross Profit, Stock Value, Dues) | F04, F06, F07 | `VERIFIED` *(3/3 tasks verified; 49/49 pytest + live browser reconciliation verified)* |
| **F09** | Twice-Daily WhatsApp Alerts (9 AM & 8 PM IST) & Scheduler | F04, F06, F07 | `VERIFIED` *(3/3 tasks verified; 54/54 pytest + live browser verified)* |
| **F10** | End-to-End Integration, UAT & Streamlit Cloud Deployment | F08, F09 | `PLANNED` *(awaiting user approval to start F10-T01)* |

---

## Feature Specifications & Acceptance Criteria

### F00 — Discovery, Requirements, PDF Audit & Governance
- **Objective:** Verify environment capabilities, audit all 57 Nutrition SKUs & 285 official prices from `original _ HerbaLife.pdf`, establish governance docs, and initialize Git safely.
- **Acceptance Criteria:**
  - `F00-AC01`: Live capability discovery completed with honest evidence tags.
  - `F00-AC02`: All 57 SKUs, 34 base products, 15 category counts, 285 price values, and 7 exclusions verified programmatically against `original _ HerbaLife.pdf`.
  - `F00-AC03`: `AGENTS.md`, `ARCHITECTURE.md`, `FEATURES.md`, `TASKS.md`, `.gitignore` created and `git init` completed.

### F01 — Foundation, Storage Abstraction & Transaction Integrity
- **Objective:** Build `storage.py` (`GoogleSheetsStore` + `LocalJsonCsvStore`), Decimal/date validators, unique ID & idempotency guards, and ledger reconciliation utilities.
- **Acceptance Criteria:** `F01-AC01` Local store CRUD + idempotency verified; `F01-AC02` Production mode fails fast without silent local fallback; `F01-AC03` Schema bootstrap initializes all 8 tabs cleanly.
- **Edge Cases:** Duplicate submit keys, corrupted/missing columns, partial write recovery.

### F02 — Single-Owner Authentication, Navigation & Settings
- **Objective:** Secure single-owner password/PIN login (`auth.py`), logout, session expiry, app shell (`app.py`), and Settings (Owner Cost Tier default `50%`, default threshold `3`, alert settings).
- **Acceptance Criteria:** `F02-AC01` Unauthenticated users blocked from all data views; `F02-AC02` Session expires cleanly and logout clears state; `F02-AC03` Owner Cost Tier updates persist cleanly without altering historical snapshots.

### F03 — Official 57-SKU Catalog, Filters & Tier Pricing
- **Objective:** Implement `catalog_data.py` (57 verified SKUs, 285 exact prices) and `ui/catalog_view.py` with All Products view, cascading filters (`Category → Base Product → Flavor → Pack Size/Unit`), instant SKU/name search, and Customer Discount Dropdown (`MRP / 25% / 35% / 42% / 50%`).
- **Acceptance Criteria:** `F03-AC01` Exact 57 SKUs & 15 category counts loaded; 7 excluded items absent; `F03-AC02` Switching discount tier instantly displays exact official PDF prices (e.g., `080K` Afresh Tulsi 50% = ₹481 vs `1291` Ginger 50% = ₹464); `F03-AC03` Zero percentage-approximation math used.

### F04 — Inventory Ledger, Opening Stock & Custom Thresholds
- **Objective:** Track Opening Stock, Purchases (`PURCHASE_IN`), adjustments, and per-SKU `min_threshold` (default `3`, `0` = alerts disabled), with manual entry + downloadable 57-SKU Excel/CSV template upload.
- **Acceptance Criteria:** `F04-AC01` `Current Stock = Valid Stock In - Valid Stock Out`; `F04-AC02` Bulk Excel/CSV opening stock validates SKUs, rejects invalid rows clearly, and prevents duplicate imports; `F04-AC03` Threshold `0` suppresses low-stock alert without hiding stock.

### F05 — Clients, Multi-Item Billing & Initial Payments
- **Objective:** Client directory + multi-item sales invoices with customer discount tier, optional custom selling price per line, immutable price/cost snapshots, gross profit calculation, automatic stock deduction, and initial full/partial/unpaid payment + follow-up date.
- **Acceptance Criteria:** `F05-AC01` Multi-line invoice deducts stock atomically and blocks unauthorized negative stock (including repeated SKU lines in the same invoice); `F05-AC02` Gross profit uses `Decimal` and preserves historical cost snapshot; `F05-AC03` Overpayment rejected; linked reversal restores stock cleanly.

### F06 — Receivables, Subsequent Collections & Opening Dues
- **Objective:** Track open client balances, record subsequent balance collections, update follow-up dates & status (`UNPAID / PARTIAL / PAID`), and onboard pre-existing opening dues via manual entry + Excel/CSV upload.
- **Acceptance Criteria:** `F06-AC01` Opening dues create receivables ONLY—zero impact on sales, gross profit, or stock; `F06-AC02` Subsequent payment reduces balance accurately and rejects overpayment; `F06-AC03` Overdue and today-due follow-ups query accurately.

### F07 — Inter-Team Borrowed/Lent Exchanges & Settlements
- **Objective:** Track `BORROWED_IN` (`+stock`) and `LENT_OUT` (`-stock`) with local Herbalife teams, return follow-up date, and `STOCK_REPLACEMENT` vs. `CASH_PAYMENT` settlements.
- **Acceptance Criteria:** `F07-AC01` `BORROWED_IN` increases stock; `LENT_OUT` decreases stock (blocked if insufficient); `F07-AC02` Stock replacement reverses physical movement; cash settlement closes obligation with zero stock change; `F07-AC03` Double-settlement prevented.

### F08 — Dashboard & Reports
- **Objective:** Executive KPIs (Stock Units, Stock Value at Owner Cost & MRP, Low-Stock Count, Pending Client Dues, Pending Borrowed/Lent Counts, Monthly Sales, Collections, Gross Profit) + CSV/Excel exports.
- **Acceptance Criteria:** `F08-AC01` All KPIs reconcile 100% against underlying ledgers; `F08-AC02` Gross Profit clearly labeled (distinct from Net Profit).

### F09 — Twice-Daily WhatsApp Alerts & Scheduler
- **Objective:** Automated 9:00 AM & 8:00 PM IST WhatsApp summary (Low-Stock + Client Payment Follow-ups `<= today` + Inter-Team Follow-ups `<= today`), in-app Preview/Test Alert, slot deduplication, and GitHub Actions cron workflow.
- **Acceptance Criteria:** `F09-AC01` Alert triggers if ANY of the 3 sections has items (even with 0 low-stock items); `F09-AC02` Duplicate sends in the same slot blocked via `Alerts_Log`; `F09-AC03` Raw phone numbers/tokens never logged.

### F10 — End-to-End Integration, UAT & Streamlit Cloud Deployment
- **Objective:** Full regression suite, end-to-end financial/stock reconciliation, README & deployment guide for Streamlit Community Cloud + Google Sheets + GitHub Actions secrets.
- **Acceptance Criteria:** `F10-AC01` Full `pytest` suite green; `F10-AC02` End-to-end UAT checklist signed off by user.

---

## Explicitly Out of Scope for V1 (Approval Required)
Batch/expiry tracking, expense tracking, customer returns, partial/mixed team settlements, opening exchanges, advanced accounting, multi-user logins, multi-business SaaS.
