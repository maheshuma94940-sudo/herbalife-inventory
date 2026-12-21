"""Scheduled CLI runner for twice-daily WhatsApp alerts (9:00 AM & 8:00 PM IST).

Usage (GitHub Actions or local dry-run):
    py scripts/send_scheduled_alerts.py --slot MORNING_09 --dry-run
    py scripts/send_scheduled_alerts.py --slot EVENING_20
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from alerts_service import AlertsService, sanitize_error
from settings_service import SettingsService
from storage import ProductionStorageUnavailableError, StorageError, get_storage


def main() -> int:
    parser = argparse.ArgumentParser(description="Send scheduled Herbalife WhatsApp alert summary.")
    parser.add_argument(
        "--slot",
        choices=["AUTO", "MORNING_09", "EVENING_20"],
        default="AUTO",
        help="IST slot identifier (AUTO derives from current Asia/Kolkata hour).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Build and log alert without making any external WhatsApp API call.",
    )
    args = parser.parse_args()

    env_mode = os.getenv("APP_ENV", "production").strip().lower()
    local_dir = Path(os.getenv("LOCAL_DATA_DIR", "local_data"))
    spreadsheet_id = os.getenv("GOOGLE_SHEET_ID", "").strip() or None
    service_account_file = os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "").strip() or None
    service_account_json = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()

    service_account_info = None
    if service_account_json:
        import json

        service_account_info = json.loads(service_account_json)

    try:
        storage = get_storage(
            env=env_mode,
            local_dir=local_dir,
            spreadsheet_id=spreadsheet_id,
            service_account_info=service_account_info,
            service_account_file=service_account_file,
        )
    except (ProductionStorageUnavailableError, StorageError) as exc:
        print(f"[ERROR] Storage init failed: {sanitize_error(str(exc), secrets=os.environ)}")
        return 1

    settings = SettingsService(storage)
    if not args.dry_run and not settings.get_whatsapp_alerts_enabled():
        print("[SKIPPED] whatsapp_alerts_enabled is FALSE in Settings.")
        return 0

    alerts = AlertsService(storage, settings_service=settings)
    result = alerts.dispatch_alert(
        run_type="SCHEDULED",
        slot_override=None if args.slot == "AUTO" else args.slot,
        dry_run=args.dry_run,
        env=os.environ,
    )
    print(
        f"[ALERT] status={result['status']} slot_key={result['slot_key']} "
        f"provider={result['provider']} "
        f"low_stock={result['payload']['low_stock_count']} "
        f"client_dues={result['payload']['client_due_count']} "
        f"exchange_dues={result['payload']['exchange_due_count']}"
    )
    if result["status"] == "FAILED":
        print(f"[ERROR] {result.get('error_summary', 'Delivery failed')}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
