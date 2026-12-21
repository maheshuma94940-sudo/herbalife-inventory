# Vamsi Herbalife Business Management System

Single-owner Herbalife India inventory, client sales & partial-payment receivables, inter-team stock exchange, and twice-daily WhatsApp alert application.

**Client:** Vamsi | **Development Partner:** Rudransh AI Labs  
**Authoritative Price Reference:** `original _ HerbaLife.pdf` (Effective 15 April 2026, GST inclusive)

## Tech Stack
- Python 3.11+
- Streamlit (UI & Streamlit Community Cloud deployment)
- Google Sheets (`gspread` + Service Account) for production storage
- Local JSON storage (`local_data/`, gitignored) for offline development and testing
- `openpyxl` / `pandas` for Excel/CSV imports and exports
- `pytest` for automated verification
- Pluggable WhatsApp API + GitHub Actions scheduler (9:00 AM & 8:00 PM Asia/Kolkata)

## Local Setup (Windows PowerShell)
```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
py -m pip install -r requirements.txt
```

## Run App (once `app.py` is implemented)
```powershell
py -m streamlit run app.py
```

## Run Verification
```powershell
py -m py_compile storage.py
py -m pytest -q
```

## Security & Configuration
- Never commit `.streamlit/secrets.toml`, `.env`, service account JSON keys, or `local_data/`.
- Store owner credentials, Google Sheet ID, service account JSON, and WhatsApp API credentials in environment variables or Streamlit secrets.
- Production mode (`APP_ENV=production`) fails fast if Google Sheets is unavailable—it never falls back silently to local storage.

## Governance Documents
- `AGENTS.md` — Engineering rules, operating modes, invariants, and verification gates
- `ARCHITECTURE.md` — Module design, 8-tab schemas, formulas, and alert architecture
- `FEATURES.md` — `F00`–`F10` roadmap, acceptance criteria, and status
- `TASKS.md` — Current project state and rolling-wave task tracker
