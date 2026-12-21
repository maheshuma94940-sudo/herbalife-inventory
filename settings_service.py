"""Persistent business settings service backed by the Settings table.

Design invariants (see ARCHITECTURE.md & FEATURES.md):
- Owner Cost Tier is configurable across 25%, 35%, 42%, 50% (default: 50% Supervisor).
- Updating Owner Cost Tier affects future transactions ONLY and never mutates
  immutable historical price/cost snapshots in Sales_Invoices or Stock_Ledger.
- Default reorder threshold is 3 (0 disables alerts only).
"""

from __future__ import annotations

from typing import Any

from storage import BaseStorage, parse_bool, utc_now_iso


VALID_OWNER_COST_TIERS: tuple[str, ...] = ("25%", "35%", "42%", "50%")
VALID_WHATSAPP_PROVIDERS: tuple[str, ...] = ("meta_cloud_api", "twilio", "callmebot")

DEFAULT_OWNER_COST_TIER = "50%"
DEFAULT_REORDER_THRESHOLD = 3

DEFAULT_SETTINGS: dict[str, str] = {
    "owner_cost_tier": DEFAULT_OWNER_COST_TIER,
    "default_min_threshold": str(DEFAULT_REORDER_THRESHOLD),
    "whatsapp_alerts_enabled": "FALSE",
    "whatsapp_provider": "meta_cloud_api",
    "alert_timezone": "Asia/Kolkata",
    "business_name": "Vamsi Herbalife Nutrition",
}


class SettingsValidationError(ValueError):
    """Raised when a setting key or value fails domain validation."""


def _validate_setting(key: str, value: Any) -> str:
    if key not in DEFAULT_SETTINGS:
        raise SettingsValidationError(f"Unknown setting key: {key!r}")

    if key == "owner_cost_tier":
        normalized = str(value).strip()
        if normalized not in VALID_OWNER_COST_TIERS:
            raise SettingsValidationError(
                f"Invalid owner_cost_tier {value!r}; must be one of {VALID_OWNER_COST_TIERS}."
            )
        return normalized

    if key == "default_min_threshold":
        if isinstance(value, bool):
            raise SettingsValidationError("default_min_threshold must be an integer >= 0.")
        try:
            parsed = int(str(value).strip())
        except ValueError as exc:
            raise SettingsValidationError(
                f"Invalid default_min_threshold {value!r}; must be an integer >= 0."
            ) from exc
        if parsed < 0:
            raise SettingsValidationError("default_min_threshold cannot be negative.")
        return str(parsed)

    if key == "whatsapp_alerts_enabled":
        if isinstance(value, bool):
            return "TRUE" if value else "FALSE"
        raw = str(value).strip().upper()
        if raw in {"TRUE", "1", "YES"}:
            return "TRUE"
        if raw in {"FALSE", "0", "NO"}:
            return "FALSE"
        raise SettingsValidationError(
            f"Invalid boolean for whatsapp_alerts_enabled: {value!r}."
        )

    if key == "whatsapp_provider":
        normalized = str(value).strip().lower()
        if normalized not in VALID_WHATSAPP_PROVIDERS:
            raise SettingsValidationError(
                f"Invalid whatsapp_provider {value!r}; must be one of {VALID_WHATSAPP_PROVIDERS}."
            )
        return normalized

    if key in {"alert_timezone", "business_name"}:
        normalized = str(value).strip()
        if not normalized:
            raise SettingsValidationError(f"{key} cannot be empty.")
        return normalized

    return str(value).strip()


class SettingsService:
    """Read/write domain service for the normalized Settings table."""

    TABLE_NAME = "Settings"

    def __init__(self, storage: BaseStorage) -> None:
        self._storage = storage

    def get_all_settings(self) -> dict[str, str]:
        """Return effective settings (defaults overlaid with persisted values)."""
        effective = dict(DEFAULT_SETTINGS)
        for row in self._storage.get_all_rows(self.TABLE_NAME):
            key = row.get("setting_key", "").strip()
            if key in effective:
                effective[key] = row.get("setting_value", effective[key])
        return effective

    def get_setting(self, key: str) -> str:
        """Return the effective string value for a single known setting key."""
        if key not in DEFAULT_SETTINGS:
            raise SettingsValidationError(f"Unknown setting key: {key!r}")
        return self.get_all_settings()[key]

    def set_setting(self, key: str, value: Any) -> dict[str, str]:
        """Validate and upsert a setting key in the Settings table."""
        clean_value = _validate_setting(key, value)
        timestamp = utc_now_iso()
        existing_rows = self._storage.get_all_rows(self.TABLE_NAME)
        exists = any(r.get("setting_key") == key for r in existing_rows)

        if exists:
            return self._storage.update_row_by_key(
                self.TABLE_NAME,
                "setting_key",
                key,
                {"setting_value": clean_value, "updated_at": timestamp},
            )
        return self._storage.append_row(
            self.TABLE_NAME,
            {
                "setting_key": key,
                "setting_value": clean_value,
                "updated_at": timestamp,
            },
            enforce_idempotency=False,
        )

    def get_owner_cost_tier(self) -> str:
        return self.get_setting("owner_cost_tier")

    def set_owner_cost_tier(self, tier: str) -> str:
        row = self.set_setting("owner_cost_tier", tier)
        return row["setting_value"]

    def get_default_min_threshold(self) -> int:
        return int(self.get_setting("default_min_threshold"))

    def set_default_min_threshold(self, threshold: int) -> int:
        row = self.set_setting("default_min_threshold", threshold)
        return int(row["setting_value"])

    def get_whatsapp_alerts_enabled(self) -> bool:
        return parse_bool(self.get_setting("whatsapp_alerts_enabled"))

    def set_whatsapp_alerts_enabled(self, enabled: bool) -> bool:
        row = self.set_setting("whatsapp_alerts_enabled", enabled)
        return parse_bool(row["setting_value"])
