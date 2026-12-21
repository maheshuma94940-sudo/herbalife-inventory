"""Twice-daily WhatsApp alert builder, pluggable adapters & slot deduplication (F09-T01).

Design invariants (see ARCHITECTURE.md & AGENTS.md):
- Timezone anchored strictly to Asia/Kolkata (9:00 AM & 8:00 PM IST).
- Alert triggers if ANY of the 3 sections has items (low-stock, due client payments,
  or due team exchanges) — even when low-stock count is 0.
- Slot deduplication via Alerts_Log prevents duplicate scheduled sends per IST slot.
- Zero raw phone numbers, API keys, or bearer tokens ever logged or persisted in Alerts_Log.
"""

from __future__ import annotations

import base64
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Mapping

try:
    from zoneinfo import ZoneInfo

    IST_TZ = ZoneInfo("Asia/Kolkata")
except Exception:
    IST_TZ = timezone(timedelta(hours=5, minutes=30), name="IST")

from exchanges_service import ExchangesService
from inventory_service import InventoryService
from payments_service import PaymentsService
from settings_service import SettingsService
from storage import BaseStorage, generate_id, utc_now_iso


MORNING_SLOT = "MORNING_09"
EVENING_SLOT = "EVENING_20"


class AlertsError(ValueError):
    """Base domain error for WhatsApp alert operations."""


class AdapterConfigError(AlertsError):
    """Raised when required WhatsApp provider credentials are missing."""


def sanitize_error(text: str, *, secrets: Mapping[str, str] | None = None) -> str:
    """Redact tokens, URLs with keys, and phone-like digit sequences from logs."""
    cleaned = str(text or "").strip()
    if secrets:
        for val in secrets.values():
            secret_str = str(val or "").strip()
            if len(secret_str) >= 4:
                cleaned = cleaned.replace(secret_str, "[REDACTED]")
    cleaned = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._\-]+", r"\1[REDACTED]", cleaned)
    cleaned = re.sub(r"(?i)(apikey=|token=|key=)[^&\s]+", r"\1[REDACTED]", cleaned)
    cleaned = re.sub(r"\+?\d[\d\-\s]{6,}\d", "[PHONE_REDACTED]", cleaned)
    return cleaned[:240]


def compute_ist_slot(
    *,
    now_utc: datetime | None = None,
    slot_override: str | None = None,
) -> tuple[str, str, str]:
    """Return (ist_date_iso, slot_name, slot_key) in Asia/Kolkata."""
    ref = now_utc or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    ist_now = ref.astimezone(IST_TZ)
    ist_date_str = ist_now.date().isoformat()

    if slot_override and slot_override.strip().upper() in {MORNING_SLOT, EVENING_SLOT}:
        slot_name = slot_override.strip().upper()
    else:
        slot_name = MORNING_SLOT if ist_now.hour < 15 else EVENING_SLOT

    return ist_date_str, slot_name, f"{ist_date_str}_{slot_name}"


def _format_inr(amount: Decimal) -> str:
    return f"Rs.{amount:,.2f}"


# ---------------------------------------------------------------------------
# Pluggable WhatsApp Provider Adapters
# ---------------------------------------------------------------------------


class WhatsAppAdapter(ABC):
    """Abstract adapter for outbound WhatsApp message delivery."""

    provider_name: str

    @abstractmethod
    def send_message(self, message_text: str) -> None:
        """Deliver message_text or raise RuntimeError/AdapterConfigError on failure."""


class DryRunAdapter(WhatsAppAdapter):
    """No-network adapter for previews, local tests, and dry runs."""

    provider_name = "dry_run"

    def __init__(self) -> None:
        self.sent_messages: list[str] = []

    def send_message(self, message_text: str) -> None:
        self.sent_messages.append(message_text)


class MetaCloudApiAdapter(WhatsAppAdapter):
    """Default production adapter using Meta WhatsApp Business Cloud API."""

    provider_name = "meta_cloud_api"

    def __init__(self, env: Mapping[str, str]) -> None:
        self._token = str(env.get("META_WA_ACCESS_TOKEN", "")).strip()
        self._phone_number_id = str(env.get("META_WA_PHONE_NUMBER_ID", "")).strip()
        self._recipient = str(env.get("ALERT_RECIPIENT_PHONE", "")).strip()
        self._api_version = str(env.get("META_WA_API_VERSION", "v20.0")).strip() or "v20.0"
        self._env = env

    def _validate(self) -> None:
        missing = []
        if not self._token:
            missing.append("META_WA_ACCESS_TOKEN")
        if not self._phone_number_id:
            missing.append("META_WA_PHONE_NUMBER_ID")
        if not self._recipient:
            missing.append("ALERT_RECIPIENT_PHONE")
        if missing:
            raise AdapterConfigError(
                f"Meta Cloud API missing required secret(s): {', '.join(missing)}"
            )

    def send_message(self, message_text: str) -> None:
        self._validate()
        url = f"https://graph.facebook.com/{self._api_version}/{self._phone_number_id}/messages"
        payload = json.dumps(
            {
                "messaging_product": "whatsapp",
                "to": self._recipient,
                "type": "text",
                "text": {"body": message_text},
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={
                "Authorization": f"Bearer {self._token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                if resp.status >= 300:
                    raise RuntimeError(f"Meta API returned HTTP {resp.status}")
        except urllib.error.HTTPError as exc:
            raise RuntimeError(
                sanitize_error(f"Meta API HTTP {exc.code}", secrets=self._env)
            ) from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(
                sanitize_error(f"Meta API network error: {exc.reason}", secrets=self._env)
            ) from exc


class TwilioWhatsAppAdapter(WhatsAppAdapter):
    """Alternative pluggable adapter using Twilio WhatsApp REST API."""

    provider_name = "twilio"

    def __init__(self, env: Mapping[str, str]) -> None:
        self._sid = str(env.get("TWILIO_ACCOUNT_SID", "")).strip()
        self._auth = str(env.get("TWILIO_AUTH_TOKEN", "")).strip()
        self._sender = str(env.get("TWILIO_WHATSAPP_FROM", "")).strip()
        self._recipient = str(env.get("ALERT_RECIPIENT_PHONE", "")).strip()
        self._env = env

    def _validate(self) -> None:
        missing = []
        if not self._sid:
            missing.append("TWILIO_ACCOUNT_SID")
        if not self._auth:
            missing.append("TWILIO_AUTH_TOKEN")
        if not self._sender:
            missing.append("TWILIO_WHATSAPP_FROM")
        if not self._recipient:
            missing.append("ALERT_RECIPIENT_PHONE")
        if missing:
            raise AdapterConfigError(
                f"Twilio missing required secret(s): {', '.join(missing)}"
            )

    def send_message(self, message_text: str) -> None:
        self._validate()
        url = f"https://api.twilio.com/2010-04-01/Accounts/{self._sid}/Messages.json"
        to_val = self._recipient if self._recipient.startswith("whatsapp:") else f"whatsapp:{self._recipient}"
        from_val = self._sender if self._sender.startswith("whatsapp:") else f"whatsapp:{self._sender}"
        body = urllib.parse.urlencode({"From": from_val, "To": to_val, "Body": message_text}).encode("utf-8")
        creds = base64.b64encode(f"{self._sid}:{self._auth}".encode("utf-8")).decode("ascii")
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Authorization": f"Basic {creds}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                if resp.status >= 300:
                    raise RuntimeError(f"Twilio API returned HTTP {resp.status}")
        except urllib.error.HTTPError as exc:
            raise RuntimeError(
                sanitize_error(f"Twilio HTTP {exc.code}", secrets=self._env)
            ) from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(
                sanitize_error(f"Twilio network error: {exc.reason}", secrets=self._env)
            ) from exc


class CallMeBotAdapter(WhatsAppAdapter):
    """Alternative pluggable adapter using CallMeBot WhatsApp API."""

    provider_name = "callmebot"

    def __init__(self, env: Mapping[str, str]) -> None:
        self._api_key = str(env.get("CALLMEBOT_API_KEY", "")).strip()
        self._recipient = str(env.get("ALERT_RECIPIENT_PHONE", "")).strip()
        self._env = env

    def _validate(self) -> None:
        missing = []
        if not self._api_key:
            missing.append("CALLMEBOT_API_KEY")
        if not self._recipient:
            missing.append("ALERT_RECIPIENT_PHONE")
        if missing:
            raise AdapterConfigError(
                f"CallMeBot missing required secret(s): {', '.join(missing)}"
            )

    def send_message(self, message_text: str) -> None:
        self._validate()
        query = urllib.parse.urlencode(
            {"phone": self._recipient, "text": message_text, "apikey": self._api_key}
        )
        url = f"https://api.callmebot.com/whatsapp.php?{query}"
        try:
            with urllib.request.urlopen(url, timeout=15) as resp:
                if resp.status >= 300:
                    raise RuntimeError(f"CallMeBot returned HTTP {resp.status}")
        except urllib.error.HTTPError as exc:
            raise RuntimeError(
                sanitize_error(f"CallMeBot HTTP {exc.code}", secrets=self._env)
            ) from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(
                sanitize_error(f"CallMeBot network error: {exc.reason}", secrets=self._env)
            ) from exc


def build_provider_adapter(
    provider_name: str,
    *,
    env: Mapping[str, str] | None = None,
    dry_run: bool = False,
) -> WhatsAppAdapter:
    """Instantiate configured WhatsApp provider adapter."""
    if dry_run:
        return DryRunAdapter()
    source_env = env if env is not None else os.environ
    normalized = provider_name.strip().lower()
    if normalized == "meta_cloud_api":
        return MetaCloudApiAdapter(source_env)
    if normalized == "twilio":
        return TwilioWhatsAppAdapter(source_env)
    if normalized == "callmebot":
        return CallMeBotAdapter(source_env)
    raise AdapterConfigError(f"Unsupported WhatsApp provider: {provider_name!r}")


# ---------------------------------------------------------------------------
# Alerts Service
# ---------------------------------------------------------------------------


class AlertsService:
    """Builds combined IST alerts, enforces slot deduplication, and logs deliveries."""

    TABLE_NAME = "Alerts_Log"

    def __init__(
        self,
        storage: BaseStorage,
        inventory_service: InventoryService | None = None,
        payments_service: PaymentsService | None = None,
        exchanges_service: ExchangesService | None = None,
        settings_service: SettingsService | None = None,
    ) -> None:
        self._storage = storage
        self._settings = settings_service or SettingsService(storage)
        self._inventory = inventory_service or InventoryService(storage)
        self._payments = payments_service or PaymentsService(storage)
        self._exchanges = exchanges_service or ExchangesService(storage, self._inventory, self._settings)

    def list_alerts_log(self, *, limit: int = 50) -> list[dict[str, str]]:
        """Return recent Alerts_Log rows sorted newest first."""
        rows = self._storage.get_all_rows(self.TABLE_NAME)
        return sorted(rows, key=lambda r: r.get("sent_at", ""), reverse=True)[:limit]

    def has_slot_been_sent(self, slot_key: str) -> bool:
        """Return True if a scheduled alert for slot_key already succeeded."""
        target = slot_key.strip()
        for row in self._storage.get_all_rows(self.TABLE_NAME):
            if (
                row.get("slot_key", "").strip() == target
                and row.get("run_type", "").strip().upper() == "SCHEDULED"
                and row.get("delivery_status", "").strip().upper() == "SENT"
            ):
                return True
        return False

    def build_alert_payload(
        self,
        *,
        as_of_date: date | str | None = None,
        slot_name: str = MORNING_SLOT,
        max_items_per_section: int = 15,
    ) -> dict[str, Any]:
        """Build combined low-stock + due client payments + due team exchanges message."""
        if as_of_date is None:
            anchor_str, computed_slot, _ = compute_ist_slot()
            slot_label = slot_name or computed_slot
        else:
            anchor_str = as_of_date.isoformat() if isinstance(as_of_date, date) else str(as_of_date).strip()
            slot_label = slot_name

        settings = self._settings.get_all_settings()
        business_name = settings.get("business_name", "Vamsi Herbalife Nutrition")

        low_stock = self._inventory.get_low_stock_items(owner_cost_tier=settings["owner_cost_tier"])
        due_payments = self._payments.get_due_follow_ups(as_of_date=anchor_str)
        due_exchanges = self._exchanges.get_due_exchanges(as_of_date=anchor_str)

        should_send = bool(low_stock or due_payments or due_exchanges)
        slot_display = "Morning 9:00 AM IST" if slot_label == MORNING_SLOT else "Evening 8:00 PM IST"

        lines = [
            f"*{business_name} — Daily Alert*",
            f"Date: {anchor_str} | Slot: {slot_display}",
            "",
        ]

        # Section 1: Low-Stock SKUs
        lines.append(f"1. *Low-Stock SKUs ({len(low_stock)})*")
        if not low_stock:
            lines.append("   - None (all monitored SKUs OK)")
        else:
            for item in low_stock[:max_items_per_section]:
                lines.append(
                    f"   - {item['stock_no']} ({item['product_name']}): "
                    f"{item['current_stock']} left (Min: {item['min_threshold']})"
                )
            if len(low_stock) > max_items_per_section:
                lines.append(f"   - ... and {len(low_stock) - max_items_per_section} more")

        lines.append("")

        # Section 2: Due Client Payments (no raw phone numbers included)
        lines.append(f"2. *Due Client Payments ({len(due_payments)})*")
        if not due_payments:
            lines.append("   - None due today or overdue")
        else:
            for d in due_payments[:max_items_per_section]:
                tag = "OVERDUE" if d["is_overdue"] else "TODAY"
                lines.append(
                    f"   - [{tag}] {d['client_name']} ({d['obligation_id']}): "
                    f"{_format_inr(d['balance_due'])} (Due: {d['follow_up_date']})"
                )
            if len(due_payments) > max_items_per_section:
                lines.append(f"   - ... and {len(due_payments) - max_items_per_section} more")

        lines.append("")

        # Section 3: Due Inter-Team Exchanges (no raw phone numbers included)
        lines.append(f"3. *Due Team Returns ({len(due_exchanges)})*")
        if not due_exchanges:
            lines.append("   - None due today or overdue")
        else:
            for e in due_exchanges[:max_items_per_section]:
                tag = "OVERDUE" if e["is_overdue"] else "TODAY"
                lines.append(
                    f"   - [{tag}] {e['direction']} | {e['team_or_person_name']}: "
                    f"{e['stock_no']} x {e['qty']} (Due: {e['return_follow_up_date']})"
                )
            if len(due_exchanges) > max_items_per_section:
                lines.append(f"   - ... and {len(due_exchanges) - max_items_per_section} more")

        return {
            "as_of_date": anchor_str,
            "slot_name": slot_label,
            "slot_key": f"{anchor_str}_{slot_label}",
            "low_stock_count": len(low_stock),
            "client_due_count": len(due_payments),
            "exchange_due_count": len(due_exchanges),
            "should_send": should_send,
            "message_text": "\n".join(lines),
        }

    def dispatch_alert(
        self,
        *,
        run_type: str = "SCHEDULED",
        adapter: WhatsAppAdapter | None = None,
        now_utc: datetime | None = None,
        slot_override: str | None = None,
        max_retries: int = 2,
        retry_delay_seconds: float = 0.0,
        env: Mapping[str, str] | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Build, deduplicate (for SCHEDULED), send, and log a WhatsApp summary alert."""
        clean_run_type = run_type.strip().upper()
        if clean_run_type not in {"SCHEDULED", "TEST"}:
            raise AlertsError(f"Invalid run_type {run_type!r}; expected 'SCHEDULED' or 'TEST'.")

        ist_date_str, slot_name, slot_key = compute_ist_slot(
            now_utc=now_utc,
            slot_override=slot_override,
        )
        payload = self.build_alert_payload(as_of_date=ist_date_str, slot_name=slot_name)

        provider_setting = self._settings.get_setting("whatsapp_provider")
        active_adapter = adapter or build_provider_adapter(
            provider_setting,
            env=env,
            dry_run=dry_run,
        )

        # Scheduled slot deduplication
        if clean_run_type == "SCHEDULED" and self.has_slot_been_sent(slot_key):
            return {
                "status": "SKIPPED_DUPLICATE",
                "slot_key": slot_key,
                "provider": active_adapter.provider_name,
                "payload": payload,
                "log_row": None,
            }

        # Skip empty scheduled alerts (send only when ANY section has items)
        if clean_run_type == "SCHEDULED" and not payload["should_send"]:
            log_row = self._append_log(
                slot_key=slot_key,
                run_type=clean_run_type,
                payload=payload,
                provider=active_adapter.provider_name,
                delivery_status="SKIPPED_EMPTY",
                retry_count=0,
                error_summary="",
            )
            return {
                "status": "SKIPPED_EMPTY",
                "slot_key": slot_key,
                "provider": active_adapter.provider_name,
                "payload": payload,
                "log_row": log_row,
            }

        # Send with bounded retry
        last_error = ""
        retries_used = 0
        delivered = False
        secret_map = env if env is not None else os.environ

        for attempt in range(max_retries + 1):
            try:
                active_adapter.send_message(payload["message_text"])
                delivered = True
                break
            except AdapterConfigError as exc:
                last_error = sanitize_error(str(exc), secrets=secret_map)
                break
            except Exception as exc:
                last_error = sanitize_error(str(exc), secrets=secret_map)
                if attempt < max_retries:
                    retries_used += 1
                    if retry_delay_seconds > 0:
                        time.sleep(retry_delay_seconds)

        final_status = "SENT" if delivered else "FAILED"
        log_row = self._append_log(
            slot_key=slot_key,
            run_type=clean_run_type,
            payload=payload,
            provider=active_adapter.provider_name,
            delivery_status=final_status,
            retry_count=retries_used,
            error_summary="" if delivered else last_error,
        )
        return {
            "status": final_status,
            "slot_key": slot_key,
            "provider": active_adapter.provider_name,
            "retry_count": retries_used,
            "error_summary": "" if delivered else last_error,
            "payload": payload,
            "log_row": log_row,
        }

    def _append_log(
        self,
        *,
        slot_key: str,
        run_type: str,
        payload: dict[str, Any],
        provider: str,
        delivery_status: str,
        retry_count: int,
        error_summary: str,
    ) -> dict[str, str]:
        row = {
            "alert_id": generate_id("ALT"),
            "slot_key": slot_key,
            "run_type": run_type,
            "sent_at": utc_now_iso(),
            "low_stock_count": payload["low_stock_count"],
            "client_due_count": payload["client_due_count"],
            "exchange_due_count": payload["exchange_due_count"],
            "provider": provider,
            "delivery_status": delivery_status,
            "retry_count": retry_count,
            "error_summary": error_summary,
        }
        return self._storage.append_row(self.TABLE_NAME, row, enforce_idempotency=False)
