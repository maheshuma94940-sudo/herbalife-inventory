"""Offline unit tests for auth.py and settings_service.py."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from auth import (
    AUTH_AUTHENTICATED_KEY,
    AUTH_EXPIRES_AT_KEY,
    AUTH_LAST_ACTIVITY_KEY,
    AUTH_LOGIN_AT_KEY,
    AUTH_SESSION_KEYS,
    AUTH_USER_KEY,
    DEFAULT_SESSION_TIMEOUT_MINUTES,
    hash_owner_credential,
    is_auth_configured,
    is_session_authenticated,
    login_session,
    logout_session,
    resolve_session_timeout_minutes,
    verify_owner_credential,
)
from settings_service import (
    DEFAULT_OWNER_COST_TIER,
    DEFAULT_REORDER_THRESHOLD,
    DEFAULT_SETTINGS,
    SettingsService,
    SettingsValidationError,
)
from storage import LocalJsonCsvStore


# ---------------------------------------------------------------------------
# auth.py Tests
# ---------------------------------------------------------------------------


def _clear_auth_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "APP_OWNER_PASSWORD_HASH",
        "APP_OWNER_PASSWORD",
        "APP_OWNER_PIN",
        "APP_SESSION_TIMEOUT_MINUTES",
    ):
        monkeypatch.delenv(key, raising=False)


def test_auth_fails_closed_when_unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_auth_env(monkeypatch)
    session: dict[str, Any] = {AUTH_AUTHENTICATED_KEY: True}

    assert is_auth_configured(secrets_map={}) is False
    assert verify_owner_credential("1234", secrets_map={}) is False

    ok, message = login_session(session, "1234", secrets_map={})
    assert ok is False
    assert "not configured" in message.lower()
    for key in AUTH_SESSION_KEYS:
        assert key not in session


def test_hash_owner_credential_and_verify_pbkdf2(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_auth_env(monkeypatch)
    stored_hash = hash_owner_credential("Vamsi@2026", iterations=10_000, salt_hex="00112233445566778899aabbccddeeff")
    assert stored_hash.startswith("pbkdf2_sha256$10000$")

    secrets_map = {"APP_OWNER_PASSWORD_HASH": stored_hash}
    assert is_auth_configured(secrets_map) is True
    assert verify_owner_credential("Vamsi@2026", secrets_map=secrets_map) is True
    assert verify_owner_credential("wrong-pass", secrets_map=secrets_map) is False
    assert verify_owner_credential("", secrets_map=secrets_map) is False

    # Malformed hash fails closed
    assert verify_owner_credential("Vamsi@2026", secrets_map={"APP_OWNER_PASSWORD_HASH": "bad$hash"}) is False

    # Invalid hash parameters rejected
    with pytest.raises(ValueError):
        hash_owner_credential("   ")
    with pytest.raises(ValueError):
        hash_owner_credential("secret", iterations=100)


def test_hash_takes_precedence_over_plaintext_and_env_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_auth_env(monkeypatch)
    stored_hash = hash_owner_credential("HashedPass", iterations=10_000)
    secrets_map = {
        "APP_OWNER_PASSWORD_HASH": stored_hash,
        "APP_OWNER_PASSWORD": "PlainPassword",
        "APP_OWNER_PIN": "9999",
    }
    assert verify_owner_credential("HashedPass", secrets_map=secrets_map) is True
    assert verify_owner_credential("PlainPassword", secrets_map=secrets_map) is False
    assert verify_owner_credential("9999", secrets_map=secrets_map) is False

    # Environment variable PIN fallback when hash & password absent
    monkeypatch.setenv("APP_OWNER_PIN", "4321")
    assert is_auth_configured() is True
    assert verify_owner_credential("4321") is True
    assert verify_owner_credential("1234") is False


def test_login_sliding_expiry_and_logout(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_auth_env(monkeypatch)
    secrets_map = {"APP_OWNER_PIN": "2468"}
    session: dict[str, Any] = {"unrelated_key": "keep_me"}
    t0 = datetime(2026, 4, 15, 9, 0, tzinfo=timezone.utc)

    # Wrong PIN rejected and keeps unrelated state intact
    ok, msg = login_session(session, "0000", secrets_map=secrets_map, now=t0, timeout_minutes=30)
    assert ok is False
    assert "invalid" in msg.lower()
    assert session == {"unrelated_key": "keep_me"}

    # Valid PIN initializes auth keys
    ok, _ = login_session(session, "2468", secrets_map=secrets_map, now=t0, timeout_minutes=30)
    assert ok is True
    assert session[AUTH_AUTHENTICATED_KEY] is True
    assert session[AUTH_USER_KEY] == "owner"
    assert session[AUTH_LOGIN_AT_KEY] == t0.isoformat()
    assert session[AUTH_EXPIRES_AT_KEY] == (t0 + timedelta(minutes=30)).isoformat()

    # Active at +20m with touch=True extends expiry to +50m
    t20 = t0 + timedelta(minutes=20)
    assert is_session_authenticated(session, secrets_map=secrets_map, now=t20, touch=True, timeout_minutes=30) is True
    assert session[AUTH_LAST_ACTIVITY_KEY] == t20.isoformat()
    assert session[AUTH_EXPIRES_AT_KEY] == (t20 + timedelta(minutes=30)).isoformat()

    # touch=False does not extend expiry
    t30 = t0 + timedelta(minutes=30)
    assert is_session_authenticated(session, secrets_map=secrets_map, now=t30, touch=False, timeout_minutes=30) is True
    assert session[AUTH_EXPIRES_AT_KEY] == (t20 + timedelta(minutes=30)).isoformat()

    # Expired at +50m clears all auth keys, keeps unrelated key
    t50 = t20 + timedelta(minutes=30)
    assert is_session_authenticated(session, secrets_map=secrets_map, now=t50, timeout_minutes=30) is False
    assert session == {"unrelated_key": "keep_me"}

    # Explicit logout clears auth keys
    assert login_session(session, "2468", secrets_map=secrets_map, now=t0, timeout_minutes=30)[0] is True
    logout_session(session)
    assert session == {"unrelated_key": "keep_me"}


def test_session_rejects_corrupted_expiry_and_timeout_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_auth_env(monkeypatch)
    session: dict[str, Any] = {
        AUTH_AUTHENTICATED_KEY: True,
        AUTH_EXPIRES_AT_KEY: "not-an-iso-timestamp",
    }
    assert is_session_authenticated(session) is False
    assert AUTH_AUTHENTICATED_KEY not in session

    assert resolve_session_timeout_minutes(secrets_map={}) == DEFAULT_SESSION_TIMEOUT_MINUTES
    assert resolve_session_timeout_minutes(secrets_map={"APP_SESSION_TIMEOUT_MINUTES": "15"}) == 15
    assert resolve_session_timeout_minutes(secrets_map={"APP_SESSION_TIMEOUT_MINUTES": "abc"}) == DEFAULT_SESSION_TIMEOUT_MINUTES
    assert resolve_session_timeout_minutes(secrets_map={"APP_SESSION_TIMEOUT_MINUTES": "0"}) == 1

    with pytest.raises(ValueError):
        resolve_session_timeout_minutes(override=0)


# ---------------------------------------------------------------------------
# settings_service.py Tests
# ---------------------------------------------------------------------------


def test_settings_defaults_and_upsert_persistence(tmp_path: Path) -> None:
    store = LocalJsonCsvStore(tmp_path)
    svc = SettingsService(store)

    effective = svc.get_all_settings()
    assert effective == DEFAULT_SETTINGS
    assert svc.get_owner_cost_tier() == DEFAULT_OWNER_COST_TIER == "50%"
    assert svc.get_default_min_threshold() == DEFAULT_REORDER_THRESHOLD == 3
    assert svc.get_whatsapp_alerts_enabled() is False

    # First write appends; second write updates in place (no duplicate rows)
    assert svc.set_owner_cost_tier("42%") == "42%"
    assert svc.set_owner_cost_tier("35%") == "35%"
    assert svc.set_default_min_threshold(0) == 0  # 0 disables low-stock alerts only
    assert svc.set_whatsapp_alerts_enabled(True) is True

    reloaded_svc = SettingsService(LocalJsonCsvStore(tmp_path))
    assert reloaded_svc.get_owner_cost_tier() == "35%"
    assert reloaded_svc.get_default_min_threshold() == 0
    assert reloaded_svc.get_whatsapp_alerts_enabled() is True

    raw_rows = store.get_all_rows("Settings")
    tier_rows = [r for r in raw_rows if r["setting_key"] == "owner_cost_tier"]
    assert len(tier_rows) == 1


def test_settings_validation_rejects_invalid_values(tmp_path: Path) -> None:
    svc = SettingsService(LocalJsonCsvStore(tmp_path))

    with pytest.raises(SettingsValidationError):
        svc.get_setting("nonexistent_key")
    with pytest.raises(SettingsValidationError):
        svc.set_setting("nonexistent_key", "value")
    with pytest.raises(SettingsValidationError):
        svc.set_owner_cost_tier("40%")
    with pytest.raises(SettingsValidationError):
        svc.set_default_min_threshold(-1)
    with pytest.raises(SettingsValidationError):
        svc.set_setting("default_min_threshold", "abc")
    with pytest.raises(SettingsValidationError):
        svc.set_setting("default_min_threshold", True)
    with pytest.raises(SettingsValidationError):
        svc.set_setting("whatsapp_alerts_enabled", "maybe")
    with pytest.raises(SettingsValidationError):
        svc.set_setting("whatsapp_provider", "sms_gateway")
    with pytest.raises(SettingsValidationError):
        svc.set_setting("business_name", "   ")


def test_updating_owner_cost_tier_does_not_mutate_historical_snapshots(tmp_path: Path) -> None:
    store = LocalJsonCsvStore(tmp_path)
    svc = SettingsService(store)

    store.append_row(
        "Sales_Invoices",
        {
            "invoice_id": "INV-001",
            "line_id": "LINE-001",
            "idempotency_key": "inv-001-line-1",
            "stock_no": "1247",
            "qty": 1,
            "selling_unit_price": Decimal("1713.00"),
            "owner_cost_tier_snapshot": "50%",
            "owner_unit_cost_snapshot": Decimal("1246.00"),
            "line_gross_profit": Decimal("467.00"),
        },
    )

    svc.set_owner_cost_tier("42%")

    invoices = store.get_all_rows("Sales_Invoices")
    assert len(invoices) == 1
    assert invoices[0]["owner_cost_tier_snapshot"] == "50%"
    assert invoices[0]["owner_unit_cost_snapshot"] == "1246.00"
    assert invoices[0]["line_gross_profit"] == "467.00"
