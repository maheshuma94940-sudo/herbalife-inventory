"""Vamsi Herbalife Business Management System — Streamlit Entrypoint (F02-T03).

Security & Architecture invariants (see AGENTS.md & ARCHITECTURE.md):
- Unauthenticated sessions are blocked at the login gate before storage/data access.
- Production mode fails fast if Google Sheets credentials are unavailable.
- Settings updates affect future transactions only (historical snapshots stay immutable).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import streamlit as st

from auth import (
    is_auth_configured,
    is_session_authenticated,
    login_session,
    logout_session,
)
from alerts_service import AlertsService
from catalog_service import CatalogService
from dashboard_service import DashboardService
from exchanges_service import ExchangesService
from inventory_service import InventoryService
from payments_service import PaymentsService
from sales_service import SalesService
from settings_service import (
    SettingsService,
    SettingsValidationError,
    VALID_OWNER_COST_TIERS,
    VALID_WHATSAPP_PROVIDERS,
)
from storage import (
    BaseStorage,
    ProductionStorageUnavailableError,
    StorageError,
    get_storage,
)
from ui.alerts_view import render_alerts_view
from ui.catalog_view import render_catalog_view
from ui.dashboard_view import render_dashboard_view
from ui.exchanges_view import render_exchanges_view
from ui.inventory_view import render_inventory_view
from ui.payments_view import render_payments_view
from ui.sales_view import render_sales_view


NAV_PAGES: tuple[str, ...] = (
    "Dashboard",
    "Catalog & Prices",
    "Inventory & Stock",
    "Sales & Billing",
    "Payments & Dues",
    "Team Exchanges",
    "WhatsApp Alerts",
    "Settings",
)

UPCOMING_MODULES: dict[str, tuple[str, str]] = {
    "Dashboard": (
        "F08",
        "Stock units & valuation (Owner Cost + MRP), low-stock count, client dues, "
        "pending borrowed/lent counts, monthly sales, collections, and Gross Profit.",
    ),
    "Catalog & Prices": (
        "F03",
        "Verified 57 Nutrition SKUs (15 categories, 285 official PDF prices), cascading "
        "filters, instant SKU/name search, and Customer Discount Level dropdown.",
    ),
    "Inventory & Stock": (
        "F04",
        "Opening stock (manual + 57-SKU Excel/CSV upload), purchases, adjustments, "
        "audit-safe stock ledger, and customizable per-SKU reorder thresholds.",
    ),
    "Sales & Billing": (
        "F05",
        "Multi-item invoices, official tier pricing with custom line override, immutable "
        "cost/price snapshots, Gross Profit, and initial full/partial/unpaid payments.",
    ),
    "Payments & Dues": (
        "F06",
        "Client receivables ledger, subsequent partial/full collections, overpayment "
        "blocking, follow-up dates, and pre-existing opening dues import.",
    ),
    "Team Exchanges": (
        "F07",
        "Inter-team BORROWED_IN / LENT_OUT stock exchanges with STOCK_REPLACEMENT and "
        "CASH_PAYMENT settlement modes and return follow-up tracking.",
    ),
    "WhatsApp Alerts": (
        "F09",
        "Twice-daily IST summary (9:00 AM & 8:00 PM) combining low-stock, due payments, "
        "and due team exchanges with preview, test alert, and slot deduplication.",
    ),
}

OWNER_TIER_LABELS: dict[str, str] = {
    "25%": "25% — Distributor",
    "35%": "35% — Senior Consultant",
    "42%": "42% — Success Builder",
    "50%": "50% — Supervisor (Default)",
}


def _get_secrets_map() -> dict[str, Any]:
    """Safely read Streamlit secrets if configured; return empty dict otherwise."""
    try:
        return dict(st.secrets)
    except Exception:
        return {}


def _resolve_setting_value(key: str, secrets_map: dict[str, Any], default: str = "") -> str:
    if key in secrets_map and secrets_map[key] is not None:
        val = str(secrets_map[key]).strip()
        if val:
            return val
    return os.getenv(key, default).strip()


def _init_storage(secrets_map: dict[str, Any]) -> BaseStorage:
    """Initialize configured storage backend (fail-fast in production)."""
    env = _resolve_setting_value("APP_ENV", secrets_map, default="development").lower()
    local_dir = Path(_resolve_setting_value("LOCAL_DATA_DIR", secrets_map, default="local_data"))

    service_account_info = secrets_map.get("gcp_service_account")
    if service_account_info is not None and not isinstance(service_account_info, dict):
        try:
            service_account_info = dict(service_account_info)
        except Exception:
            service_account_info = None

    spreadsheet_id = _resolve_setting_value("GOOGLE_SHEET_ID", secrets_map) or None
    service_account_file = _resolve_setting_value("GOOGLE_SERVICE_ACCOUNT_FILE", secrets_map) or None

    return get_storage(
        env=env,
        local_dir=local_dir,
        spreadsheet_id=spreadsheet_id,
        service_account_info=service_account_info,
        service_account_file=service_account_file,
    )


def _render_login_page(secrets_map: dict[str, Any]) -> None:
    st.markdown("## Vamsi Herbalife Business Manager")
    st.caption("Single-owner protected workspace — Rudransh AI Labs")

    if not is_auth_configured(secrets_map):
        st.error(
            "Authentication is not configured. Set `APP_OWNER_PASSWORD_HASH`, "
            "`APP_OWNER_PASSWORD`, or `APP_OWNER_PIN` in `.streamlit/secrets.toml` "
            "or environment variables before signing in."
        )
        st.code(
            '# Example (PowerShell local dev only)\n'
            '$env:APP_OWNER_PIN = "1234"\n'
            'py -m streamlit run app.py',
            language="powershell",
        )
        return

    with st.form("owner_login_form", clear_on_submit=True):
        st.subheader("Owner Sign In")
        credential = st.text_input("Password or PIN", type="password")
        submitted = st.form_submit_button("Sign In", type="primary")
        if submitted:
            ok, message = login_session(
                st.session_state,
                credential,
                secrets_map=secrets_map,
            )
            if ok:
                st.rerun()
            else:
                st.error(message)


def _render_settings_page(settings_service: SettingsService) -> None:
    st.title("Settings")
    st.caption(
        "Configure owner pricing tier, default low-stock threshold, and WhatsApp alert preferences."
    )

    try:
        current = settings_service.get_all_settings()
    except StorageError as exc:
        st.error(f"Unable to load settings from storage: {exc}")
        return

    with st.form("business_settings_form"):
        st.subheader("Business Profile & Pricing")
        business_name = st.text_input(
            "Business Name",
            value=current["business_name"],
        )

        tier_index = (
            VALID_OWNER_COST_TIERS.index(current["owner_cost_tier"])
            if current["owner_cost_tier"] in VALID_OWNER_COST_TIERS
            else VALID_OWNER_COST_TIERS.index("50%")
        )
        owner_cost_tier = st.selectbox(
            "Owner Cost Tier",
            options=list(VALID_OWNER_COST_TIERS),
            index=tier_index,
            format_func=lambda t: OWNER_TIER_LABELS.get(t, t),
            help=(
                "Used as Owner Unit Cost for future invoices only. "
                "Historical price and cost snapshots remain unchanged."
            ),
        )

        default_min_threshold = st.number_input(
            "Default Low-Stock Reorder Threshold",
            min_value=0,
            step=1,
            value=int(current["default_min_threshold"]),
            help="Default is 3. Setting 0 disables low-stock alerts only (does not hide stock).",
        )

        st.subheader("WhatsApp Alerts")
        whatsapp_enabled = st.toggle(
            "Enable Twice-Daily WhatsApp Alerts (9:00 AM & 8:00 PM IST)",
            value=current["whatsapp_alerts_enabled"].upper() == "TRUE",
        )
        provider_index = (
            VALID_WHATSAPP_PROVIDERS.index(current["whatsapp_provider"])
            if current["whatsapp_provider"] in VALID_WHATSAPP_PROVIDERS
            else 0
        )
        whatsapp_provider = st.selectbox(
            "WhatsApp Provider Adapter",
            options=list(VALID_WHATSAPP_PROVIDERS),
            index=provider_index,
        )
        alert_timezone = st.text_input(
            "Alert Timezone",
            value=current["alert_timezone"],
        )

        save_clicked = st.form_submit_button("Save Settings", type="primary")
        if save_clicked:
            try:
                settings_service.set_setting("business_name", business_name)
                settings_service.set_owner_cost_tier(owner_cost_tier)
                settings_service.set_default_min_threshold(int(default_min_threshold))
                settings_service.set_whatsapp_alerts_enabled(whatsapp_enabled)
                settings_service.set_setting("whatsapp_provider", whatsapp_provider)
                settings_service.set_setting("alert_timezone", alert_timezone)
                st.success("Settings saved successfully.")
                st.rerun()
            except (SettingsValidationError, StorageError) as exc:
                st.error(f"Could not save settings: {exc}")

    st.info(
        "Changing Owner Cost Tier affects future transactions only. Past invoices and "
        "Gross Profit calculations keep their immutable historical snapshots."
    )


def _render_upcoming_module(page_name: str) -> None:
    feature_id, summary = UPCOMING_MODULES[page_name]
    st.title(page_name)
    st.info(f"**Planned Module — `{feature_id}`**\n\n{summary}")


def main() -> None:
    st.set_page_config(
        page_title="Vamsi Herbalife Business Manager",
        page_icon="🌿",
        layout="wide",
    )

    secrets_map = _get_secrets_map()
    if not is_session_authenticated(st.session_state, secrets_map=secrets_map):
        _render_login_page(secrets_map)
        st.stop()

    try:
        storage = _init_storage(secrets_map)
    except ProductionStorageUnavailableError as exc:
        st.error(f"Production storage unavailable (fail-fast guard): {exc}")
        st.stop()
    except StorageError as exc:
        st.error(f"Storage initialization failed: {exc}")
        st.stop()

    settings_service = SettingsService(storage)
    catalog_service = CatalogService(storage)
    inventory_service = InventoryService(storage, catalog_service)
    sales_service = SalesService(storage, inventory_service, settings_service)
    payments_service = PaymentsService(storage, sales_service)
    exchanges_service = ExchangesService(storage, inventory_service, settings_service)
    dashboard_service = DashboardService(
        storage,
        inventory_service,
        sales_service,
        payments_service,
        exchanges_service,
        settings_service,
    )
    alerts_service = AlertsService(
        storage,
        inventory_service,
        payments_service,
        exchanges_service,
        settings_service,
    )
    try:
        current_settings = settings_service.get_all_settings()
        catalog_service.seed_missing_products(
            default_min_threshold=int(current_settings["default_min_threshold"])
        )
        stock_by_sku = inventory_service.get_stock_balances()
    except StorageError as exc:
        st.error(f"Failed to read Settings, Catalog, or Stock Ledger: {exc}")
        st.stop()

    env_label = _resolve_setting_value("APP_ENV", secrets_map, default="development").upper()

    with st.sidebar:
        st.markdown(f"### {current_settings['business_name']}")
        st.caption(
            f"Owner Cost Tier: **{current_settings['owner_cost_tier']}** | "
            f"Env: **{env_label}**"
        )
        selected_page = st.radio("Navigation", options=NAV_PAGES, index=0)
        st.markdown("---")
        if st.button("Log Out", use_container_width=True):
            logout_session(st.session_state)
            st.rerun()

    if selected_page == "Dashboard":
        render_dashboard_view(
            dashboard_service,
            owner_cost_tier=current_settings["owner_cost_tier"],
        )
    elif selected_page == "WhatsApp Alerts":
        render_alerts_view(
            alerts_service,
            whatsapp_provider=current_settings["whatsapp_provider"],
            whatsapp_alerts_enabled=current_settings["whatsapp_alerts_enabled"].upper() == "TRUE",
            secrets_map=secrets_map,
        )
    elif selected_page == "Team Exchanges":
        render_exchanges_view(
            exchanges_service,
            inventory_service,
            owner_cost_tier=current_settings["owner_cost_tier"],
        )
    elif selected_page == "Payments & Dues":
        render_payments_view(payments_service, sales_service)
    elif selected_page == "Sales & Billing":
        render_sales_view(
            sales_service,
            inventory_service,
            owner_cost_tier=current_settings["owner_cost_tier"],
        )
    elif selected_page == "Inventory & Stock":
        render_inventory_view(
            inventory_service,
            catalog_service,
            owner_cost_tier=current_settings["owner_cost_tier"],
            default_min_threshold=int(current_settings["default_min_threshold"]),
        )
    elif selected_page == "Catalog & Prices":
        render_catalog_view(
            catalog_service,
            owner_cost_tier=current_settings["owner_cost_tier"],
            stock_by_sku=stock_by_sku,
        )
    elif selected_page == "Settings":
        _render_settings_page(settings_service)
    else:
        _render_upcoming_module(selected_page)


if __name__ == "__main__":
    main()
