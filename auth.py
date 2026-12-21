"""Single-owner authentication and session lifecycle management.

Security invariants (see AGENTS.md & ARCHITECTURE.md):
- Fail-closed: if no owner secret is configured, authentication ALWAYS fails.
- Constant-time secret verification via hmac.compare_digest.
- Supports both PBKDF2-SHA256 hashed credentials and secrets/env plaintext PIN/password.
- Enforces session expiry and clean logout state clearing.
- Never logs or returns raw credentials in error messages.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets as py_secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, MutableMapping


AUTH_AUTHENTICATED_KEY = "auth_authenticated"
AUTH_LOGIN_AT_KEY = "auth_login_at"
AUTH_LAST_ACTIVITY_KEY = "auth_last_activity_at"
AUTH_EXPIRES_AT_KEY = "auth_expires_at"
AUTH_USER_KEY = "auth_user"

AUTH_SESSION_KEYS: tuple[str, ...] = (
    AUTH_AUTHENTICATED_KEY,
    AUTH_LOGIN_AT_KEY,
    AUTH_LAST_ACTIVITY_KEY,
    AUTH_EXPIRES_AT_KEY,
    AUTH_USER_KEY,
)

DEFAULT_SESSION_TIMEOUT_MINUTES = 60
PBKDF2_PREFIX = "pbkdf2_sha256"
PBKDF2_DEFAULT_ITERATIONS = 200_000


class AuthConfigurationError(RuntimeError):
    """Raised when owner authentication secrets are missing or malformed."""


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _lookup_secret(key: str, secrets_map: Mapping[str, Any] | None = None) -> str:
    """Resolve a secret key from an explicit secrets mapping first, then os.environ."""
    if secrets_map is not None:
        try:
            if key in secrets_map and secrets_map[key] is not None:
                val = str(secrets_map[key]).strip()
                if val:
                    return val
        except Exception:
            pass
    return os.getenv(key, "").strip()


def resolve_session_timeout_minutes(
    secrets_map: Mapping[str, Any] | None = None,
    override: int | None = None,
) -> int:
    """Return session timeout in minutes (minimum 1 minute)."""
    if override is not None:
        if override < 1:
            raise ValueError("Session timeout must be at least 1 minute.")
        return int(override)
    raw = _lookup_secret("APP_SESSION_TIMEOUT_MINUTES", secrets_map)
    if not raw:
        return DEFAULT_SESSION_TIMEOUT_MINUTES
    try:
        parsed = int(raw)
    except ValueError:
        return DEFAULT_SESSION_TIMEOUT_MINUTES
    return max(1, parsed)


def hash_owner_credential(
    credential: str,
    *,
    iterations: int = PBKDF2_DEFAULT_ITERATIONS,
    salt_hex: str | None = None,
) -> str:
    """Create a PBKDF2-SHA256 credential hash string safe for secrets/env storage."""
    if not isinstance(credential, str) or not credential.strip():
        raise ValueError("Credential must be a non-empty string.")
    if iterations < 10_000:
        raise ValueError("PBKDF2 iterations must be at least 10,000.")
    salt = bytes.fromhex(salt_hex) if salt_hex is not None else py_secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", credential.encode("utf-8"), salt, iterations)
    return f"{PBKDF2_PREFIX}${iterations}${salt.hex()}${digest.hex()}"


def _verify_pbkdf2_hash(credential: str, stored_hash: str) -> bool:
    parts = stored_hash.split("$")
    if len(parts) != 4 or parts[0] != PBKDF2_PREFIX:
        return False
    try:
        iterations = int(parts[1])
        salt = bytes.fromhex(parts[2])
        expected_hex = parts[3]
    except ValueError:
        return False
    if iterations < 10_000 or not salt or not expected_hex:
        return False
    derived_hex = hashlib.pbkdf2_hmac(
        "sha256", credential.encode("utf-8"), salt, iterations
    ).hex()
    return hmac.compare_digest(derived_hex, expected_hex)


def is_auth_configured(secrets_map: Mapping[str, Any] | None = None) -> bool:
    """Return True if an owner hash, password, or PIN is configured."""
    return bool(
        _lookup_secret("APP_OWNER_PASSWORD_HASH", secrets_map)
        or _lookup_secret("APP_OWNER_PASSWORD", secrets_map)
        or _lookup_secret("APP_OWNER_PIN", secrets_map)
    )


def verify_owner_credential(
    candidate: str,
    *,
    secrets_map: Mapping[str, Any] | None = None,
) -> bool:
    """Verify candidate password/PIN against configured secrets (fail-closed)."""
    if not isinstance(candidate, str) or not candidate:
        return False

    stored_hash = _lookup_secret("APP_OWNER_PASSWORD_HASH", secrets_map)
    if stored_hash:
        return _verify_pbkdf2_hash(candidate, stored_hash)

    stored_password = _lookup_secret("APP_OWNER_PASSWORD", secrets_map)
    if stored_password:
        return hmac.compare_digest(candidate.encode("utf-8"), stored_password.encode("utf-8"))

    stored_pin = _lookup_secret("APP_OWNER_PIN", secrets_map)
    if stored_pin:
        return hmac.compare_digest(candidate.encode("utf-8"), stored_pin.encode("utf-8"))

    # Fail-closed when no owner credential is configured
    return False


def logout_session(session_state: MutableMapping[str, Any]) -> None:
    """Clear all authentication keys from session state."""
    for key in AUTH_SESSION_KEYS:
        session_state.pop(key, None)


def login_session(
    session_state: MutableMapping[str, Any],
    candidate: str,
    *,
    secrets_map: Mapping[str, Any] | None = None,
    now: datetime | None = None,
    timeout_minutes: int | None = None,
) -> tuple[bool, str]:
    """Authenticate single owner and initialize session expiry timestamps."""
    if not is_auth_configured(secrets_map):
        logout_session(session_state)
        return (
            False,
            "Authentication is not configured. Set APP_OWNER_PASSWORD_HASH, "
            "APP_OWNER_PASSWORD, or APP_OWNER_PIN in secrets/environment.",
        )

    if not verify_owner_credential(candidate, secrets_map=secrets_map):
        logout_session(session_state)
        return False, "Invalid password or PIN."

    current = _utc_now(now)
    ttl = resolve_session_timeout_minutes(secrets_map, override=timeout_minutes)
    expires_at = current + timedelta(minutes=ttl)

    session_state[AUTH_AUTHENTICATED_KEY] = True
    session_state[AUTH_LOGIN_AT_KEY] = current.isoformat()
    session_state[AUTH_LAST_ACTIVITY_KEY] = current.isoformat()
    session_state[AUTH_EXPIRES_AT_KEY] = expires_at.isoformat()
    session_state[AUTH_USER_KEY] = "owner"
    return True, "Login successful."


def is_session_authenticated(
    session_state: MutableMapping[str, Any],
    *,
    secrets_map: Mapping[str, Any] | None = None,
    now: datetime | None = None,
    touch: bool = True,
    timeout_minutes: int | None = None,
) -> bool:
    """Return True if session is active and not expired; clears state on expiry."""
    if session_state.get(AUTH_AUTHENTICATED_KEY) is not True:
        return False

    raw_expires = session_state.get(AUTH_EXPIRES_AT_KEY)
    if not isinstance(raw_expires, str) or not raw_expires:
        logout_session(session_state)
        return False

    try:
        expires_at = datetime.fromisoformat(raw_expires)
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
    except ValueError:
        logout_session(session_state)
        return False

    current = _utc_now(now)
    if current >= expires_at:
        logout_session(session_state)
        return False

    if touch:
        ttl = resolve_session_timeout_minutes(secrets_map, override=timeout_minutes)
        session_state[AUTH_LAST_ACTIVITY_KEY] = current.isoformat()
        session_state[AUTH_EXPIRES_AT_KEY] = (current + timedelta(minutes=ttl)).isoformat()

    return True
