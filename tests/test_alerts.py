"""Offline unit tests for alerts_service.py (F09-T02)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from alerts_service import (
    AdapterConfigError,
    AlertsService,
    DryRunAdapter,
    EVENING_SLOT,
    MORNING_SLOT,
    WhatsAppAdapter,
    build_provider_adapter,
    compute_ist_slot,
    sanitize_error,
)
from catalog_data import CATALOG_PRODUCTS
from catalog_service import CatalogService
from exchanges_service import ExchangesService
from inventory_service import InventoryService
from payments_service import PaymentsService
from sales_service import SalesService
from settings_service import SettingsService
from storage import LocalJsonCsvStore


class _FlakyAdapter(WhatsAppAdapter):
    provider_name = "flaky_mock"

    def __init__(self, fail_times: int, error_msg: str = "Transient timeout") -> None:
        self._remaining = fail_times
        self._error_msg = error_msg
        self.calls = 0

    def send_message(self, message_text: str) -> None:
        self.calls += 1
        if self._remaining > 0:
            self._remaining -= 1
            raise RuntimeError(self._error_msg)


def _setup_alerts(
    tmp_path: Path,
    *,
    suppress_all_stock_alerts: bool = False,
) -> tuple[LocalJsonCsvStore, SalesService, PaymentsService, ExchangesService, AlertsService]:
    store = LocalJsonCsvStore(tmp_path)
    settings = SettingsService(store)
    catalog = CatalogService(store)
    default_thresh = 0 if suppress_all_stock_alerts else 3
    catalog.seed_missing_products(default_min_threshold=default_thresh)
    if suppress_all_stock_alerts:
        for p in CATALOG_PRODUCTS:
            catalog.update_min_threshold(p.stock_no, 0)
    inv = InventoryService(store, catalog)
    inv.record_movement(stock_no="4114", movement_type="OPENING_STOCK", qty=5)
    sales = SalesService(store, inv, settings)
    payments = PaymentsService(store, sales)
    exchanges = ExchangesService(store, inv, settings)
    alerts = AlertsService(store, inv, payments, exchanges, settings)
    return store, sales, payments, exchanges, alerts


def test_trigger_when_zero_low_stock_but_dues_exist(tmp_path: Path) -> None:
    _, sales, payments, exchanges, alerts = _setup_alerts(tmp_path, suppress_all_stock_alerts=True)

    client = sales.create_client(name="Ramesh", phone="9876543210")
    payments.create_opening_due(
        client_id=client["client_id"],
        due_amount="1500",
        as_of_date="2026-12-20",
        follow_up_date="2026-12-21",
    )
    exchanges.record_exchange(
        direction="BORROWED_IN",
        team_or_person_name="Alpha Team",
        phone="9123456789",
        stock_no="4114",
        qty=2,
        exchange_date="2026-12-18",
        return_follow_up_date="2026-12-21",
    )

    payload = alerts.build_alert_payload(as_of_date="2026-12-21", slot_name=MORNING_SLOT)
    assert payload["low_stock_count"] == 0
    assert payload["client_due_count"] == 1
    assert payload["exchange_due_count"] == 1
    assert payload["should_send"] is True
    assert "Ramesh" in payload["message_text"]
    assert "Alpha Team" in payload["message_text"]
    # Raw client/team phone numbers must NEVER leak into message body
    assert "9876543210" not in payload["message_text"]
    assert "9123456789" not in payload["message_text"]


def test_skip_when_all_three_sections_empty(tmp_path: Path) -> None:
    _, _, _, _, alerts = _setup_alerts(tmp_path, suppress_all_stock_alerts=True)
    dry = DryRunAdapter()

    # 2026-12-21 03:30 UTC == 2026-12-21 09:00 IST
    morning_utc = datetime(2026, 12, 21, 3, 30, tzinfo=timezone.utc)
    res = alerts.dispatch_alert(run_type="SCHEDULED", adapter=dry, now_utc=morning_utc)
    assert res["status"] == "SKIPPED_EMPTY"
    assert res["slot_key"] == "2026-12-21_MORNING_09"
    assert len(dry.sent_messages) == 0


def test_ist_slot_deduplication_morning_and_evening(tmp_path: Path) -> None:
    _, _, _, _, alerts = _setup_alerts(tmp_path, suppress_all_stock_alerts=False)
    dry = DryRunAdapter()

    morning_utc = datetime(2026, 12, 21, 3, 30, tzinfo=timezone.utc)
    evening_utc = datetime(2026, 12, 21, 14, 30, tzinfo=timezone.utc)

    d_m, s_m, k_m = compute_ist_slot(now_utc=morning_utc)
    d_e, s_e, k_e = compute_ist_slot(now_utc=evening_utc)
    assert (d_m, s_m, k_m) == ("2026-12-21", MORNING_SLOT, "2026-12-21_MORNING_09")
    assert (d_e, s_e, k_e) == ("2026-12-21", EVENING_SLOT, "2026-12-21_EVENING_20")

    first = alerts.dispatch_alert(run_type="SCHEDULED", adapter=dry, now_utc=morning_utc)
    assert first["status"] == "SENT"

    dup = alerts.dispatch_alert(run_type="SCHEDULED", adapter=dry, now_utc=morning_utc)
    assert dup["status"] == "SKIPPED_DUPLICATE"
    assert len(dry.sent_messages) == 1

    # Evening slot sends cleanly on same date
    eve = alerts.dispatch_alert(run_type="SCHEDULED", adapter=dry, now_utc=evening_utc)
    assert eve["status"] == "SENT"
    assert len(dry.sent_messages) == 2

    # TEST run bypasses scheduled slot deduplication
    test_run = alerts.dispatch_alert(run_type="TEST", adapter=dry, now_utc=morning_utc)
    assert test_run["status"] == "SENT"
    assert len(dry.sent_messages) == 3


def test_retry_and_sanitized_error_logging(tmp_path: Path) -> None:
    _, _, _, _, alerts = _setup_alerts(tmp_path, suppress_all_stock_alerts=False)
    morning_utc = datetime(2026, 12, 21, 3, 30, tzinfo=timezone.utc)

    # Flaky adapter succeeds on retry 1
    flaky = _FlakyAdapter(fail_times=1)
    ok_res = alerts.dispatch_alert(run_type="TEST", adapter=flaky, now_utc=morning_utc, max_retries=2)
    assert ok_res["status"] == "SENT"
    assert ok_res["retry_count"] == 1
    assert flaky.calls == 2

    # Permanent error must redact secrets and phone numbers in Alerts_Log
    secret_env = {"META_WA_ACCESS_TOKEN": "SUPER_SECRET_TOKEN_123"}
    leaky_msg = "Failed Bearer SUPER_SECRET_TOKEN_123 for +919876543210 apikey=ABC999"
    bad_adapter = _FlakyAdapter(fail_times=5, error_msg=leaky_msg)
    fail_res = alerts.dispatch_alert(
        run_type="SCHEDULED",
        adapter=bad_adapter,
        now_utc=morning_utc,
        max_retries=1,
        env=secret_env,
    )
    assert fail_res["status"] == "FAILED"
    err = fail_res["error_summary"]
    assert "SUPER_SECRET_TOKEN_123" not in err
    assert "9876543210" not in err
    assert "ABC999" not in err
    assert "[REDACTED]" in err
    assert "[PHONE_REDACTED]" in err

    # Direct helper check
    assert "my_key" not in sanitize_error("url?apikey=my_key&x=1")


def test_provider_adapter_config_validation() -> None:
    dry = build_provider_adapter("meta_cloud_api", dry_run=True)
    assert isinstance(dry, DryRunAdapter)

    meta = build_provider_adapter("meta_cloud_api", env={})
    with pytest.raises(AdapterConfigError):
        meta.send_message("hello")

    with pytest.raises(AdapterConfigError):
        build_provider_adapter("unknown_provider", env={})
