"""Twice-Daily WhatsApp Alerts Preview, Test Send & History Log UI (F09-T03)."""

from __future__ import annotations

import os
from datetime import date
from typing import Any, Mapping

import pandas as pd
import streamlit as st

from alerts_service import (
    AlertsService,
    EVENING_SLOT,
    MORNING_SLOT,
    compute_ist_slot,
)
from storage import StorageError


PROVIDER_REQUIRED_SECRETS: dict[str, tuple[str, ...]] = {
    "meta_cloud_api": ("META_WA_ACCESS_TOKEN", "META_WA_PHONE_NUMBER_ID", "ALERT_RECIPIENT_PHONE"),
    "twilio": ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_WHATSAPP_FROM", "ALERT_RECIPIENT_PHONE"),
    "callmebot": ("CALLMEBOT_API_KEY", "ALERT_RECIPIENT_PHONE"),
}


def _collect_env_map(secrets_map: Mapping[str, Any]) -> dict[str, str]:
    merged: dict[str, str] = {}
    for key, val in os.environ.items():
        merged[key] = str(val)
    for key, val in secrets_map.items():
        if isinstance(val, (str, int)):
            merged[key] = str(val)
    return merged


def render_alerts_view(
    alerts_service: AlertsService,
    *,
    whatsapp_provider: str = "meta_cloud_api",
    whatsapp_alerts_enabled: bool = False,
    secrets_map: Mapping[str, Any] | None = None,
) -> None:
    """Render the WhatsApp Alerts workspace (Preview, Test Send, History Log)."""
    st.title("WhatsApp Alerts & Scheduler")
    st.caption(
        "Twice-daily **Asia/Kolkata** summary (9:00 AM & 8:00 PM IST) | "
        "Triggers if ANY section has items | Slot deduplication via `Alerts_Log` | "
        "Zero raw phone numbers or secrets logged"
    )

    ist_date_str, current_slot, current_slot_key = compute_ist_slot()
    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Scheduled Alerts", "ENABLED" if whatsapp_alerts_enabled else "DISABLED")
    k2.metric("Provider Adapter", whatsapp_provider)
    k3.metric("Current IST Date", ist_date_str)
    k4.metric("Current Slot Key", current_slot_key)

    tab_preview, tab_history, tab_setup = st.tabs(
        [
            "Preview & Test Send",
            "Delivery History (Alerts_Log)",
            "Config & Schedule Checklist",
        ]
    )

    with tab_preview:
        p1, p2 = st.columns([1.2, 1.2])
        preview_date = p1.date_input("As-Of Date", value=date.fromisoformat(ist_date_str), key="alt_preview_date")
        slot_choice = p2.selectbox(
            "Slot Label",
            options=[MORNING_SLOT, EVENING_SLOT],
            index=0 if current_slot == MORNING_SLOT else 1,
            format_func=lambda s: "Morning 9:00 AM IST" if s == MORNING_SLOT else "Evening 8:00 PM IST",
        )

        payload = alerts_service.build_alert_payload(as_of_date=preview_date, slot_name=slot_choice)
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Low-Stock SKUs", str(payload["low_stock_count"]))
        m2.metric("Due Client Payments", str(payload["client_due_count"]))
        m3.metric("Due Team Returns", str(payload["exchange_due_count"]))
        m4.metric("Would Trigger?", "YES" if payload["should_send"] else "NO (Empty)")

        st.text_area(
            "Rendered WhatsApp Message Preview (read-only)",
            value=payload["message_text"],
            height=290,
            disabled=True,
        )

        env_map = _collect_env_map(secrets_map or {})
        b1, b2 = st.columns(2)
        if b1.button("Run Dry-Run Test (Logs Only, No Send)", type="secondary", use_container_width=True):
            try:
                res = alerts_service.dispatch_alert(
                    run_type="TEST",
                    slot_override=slot_choice,
                    dry_run=True,
                    env=env_map,
                )
                st.success(
                    f"Dry-run logged (**{res['status']}**) | Slot: `{res['slot_key']}` | "
                    f"Provider: `{res['provider']}`"
                )
                st.rerun()
            except StorageError as exc:
                st.error(f"Dry-run failed: {exc}")

        if b2.button("Send Live Test Alert (Configured Provider)", type="primary", use_container_width=True):
            try:
                res = alerts_service.dispatch_alert(
                    run_type="TEST",
                    slot_override=slot_choice,
                    dry_run=False,
                    env=env_map,
                )
                if res["status"] == "SENT":
                    st.success(f"Live test alert sent via `{res['provider']}` (slot `{res['slot_key']}`).")
                else:
                    st.error(f"Delivery failed ({res['status']}): {res.get('error_summary', '')}")
                st.rerun()
            except Exception as exc:
                st.error(f"Could not send test alert: {exc}")

    with tab_history:
        rows = alerts_service.list_alerts_log(limit=100)
        if not rows:
            st.info("No alert deliveries logged yet.")
        else:
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "Alert ID": r["alert_id"],
                            "Sent At (UTC)": r["sent_at"],
                            "Slot Key": r["slot_key"],
                            "Run Type": r["run_type"],
                            "Low-Stock": r["low_stock_count"],
                            "Client Dues": r["client_due_count"],
                            "Team Returns": r["exchange_due_count"],
                            "Provider": r["provider"],
                            "Status": r["delivery_status"],
                            "Retries": r["retry_count"],
                            "Error (Sanitized)": r["error_summary"],
                        }
                        for r in rows
                    ]
                ),
                use_container_width=True,
                hide_index=True,
            )

    with tab_setup:
        st.markdown("#### Required Secrets Status (Values Never Displayed)")
        env_map = _collect_env_map(secrets_map or {})
        required_keys = PROVIDER_REQUIRED_SECRETS.get(whatsapp_provider, ())
        status_rows = [
            {
                "Secret / Env Key": key,
                "Configured?": "YES" if bool(env_map.get(key, "").strip()) else "MISSING",
            }
            for key in required_keys
        ]
        st.dataframe(pd.DataFrame(status_rows), use_container_width=True, hide_index=True)

        st.markdown("#### GitHub Actions Schedule")
        st.markdown(
            "- **Morning Alert:** `30 3 * * *` UTC (**9:00 AM IST**)\n"
            "- **Evening Alert:** `30 14 * * *` UTC (**8:00 PM IST**)\n"
            "- **Workflow File:** `.github/workflows/whatsapp_alerts.yml`\n"
            "- **Toggle:** Enable/disable scheduled sending inside **Settings → Enable Twice-Daily WhatsApp Alerts**."
        )
