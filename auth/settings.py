"""
Read authentication settings from Streamlit secrets and environment variables.
"""

from __future__ import annotations

import logging
import os

_AUTH_SECTION = "auth"

logger = logging.getLogger(__name__)


def _auth_section() -> dict:
    try:
        import streamlit as st

        raw = st.secrets.get(_AUTH_SECTION, {})
        return dict(raw) if raw else {}
    except Exception:
        return {}


def _auth_disable_requested() -> bool:
    flag = os.environ.get("DIVIDENDSCOPE_AUTH_DISABLE", "").strip().lower()
    return flag in ("1", "true", "yes")


def auth_disabled() -> bool:
    return _auth_disable_requested() or bool(_auth_section().get("disable"))


def _valid_oauth_value(value: object) -> bool:
    text = str(value or "").strip()
    if not text:
        return False
    upper = text.upper()
    if upper.startswith("YOUR_") or upper.startswith("REPLACE_"):
        return False
    return not ("xxxx" in text.lower() or text == "YOUR_CLIENT_SECRET")


def auth_configured() -> bool:
    """True when Streamlit's OIDC secrets are available to ``st.login``."""
    if auth_disabled():
        return False
    section = _auth_section()
    return all(
        _valid_oauth_value(section.get(key))
        for key in (
            "client_id",
            "client_secret",
            "redirect_uri",
            "cookie_secret",
            "server_metadata_url",
        )
    )


def auth_required() -> bool:
    """App should show the login screen before any portfolio data."""
    if _auth_disable_requested():
        return False
    required = os.environ.get("DIVIDENDSCOPE_AUTH_REQUIRED", "").strip().lower()
    if required in ("1", "true", "yes", "on"):
        return True
    from db.connection import use_cloud_sql

    if use_cloud_sql():
        return True
    section = _auth_section()
    if section.get("disable") or section.get("require_login") is False:
        return False
    return auth_configured()


def dev_bypass_email() -> str | None:
    """Local-only sign-in without Google (secrets auth.dev_email)."""
    if auth_required():
        return None
    section = _auth_section()
    email = (section.get("dev_email") or os.environ.get("DIVIDENDSCOPE_DEV_EMAIL") or "").strip()
    return email or None


def cookie_secret() -> str:
    section = _auth_section()
    return str(
        section.get("cookie_secret")
        or os.environ.get("DIVIDENDSCOPE_AUTH_COOKIE_SECRET")
        or "change-me-in-streamlit-secrets"
    )


def redirect_uri() -> str:
    section = _auth_section()
    return str(
        section.get("redirect_uri")
        or os.environ.get("DIVIDENDSCOPE_AUTH_REDIRECT_URI")
        or "http://localhost:8501/oauth2callback"
    )


def _split_emails(value: object) -> list[str]:
    if value is None:
        return []
    items = value if isinstance(value, (list, tuple)) else str(value).replace(";", ",").split(",")
    return [item.strip().lower() for item in items if str(item).strip()]


def allowed_emails() -> frozenset[str]:
    section = _auth_section()
    raw = section.get("allowed_emails") or os.environ.get("DIVIDENDSCOPE_ALLOWED_EMAILS")
    return frozenset(_split_emails(raw))


def admin_emails() -> frozenset[str]:
    section = _auth_section()
    raw = section.get("admin_emails") or os.environ.get("DIVIDENDSCOPE_ADMIN_EMAILS")
    return frozenset(_split_emails(raw))


def invite_only_signup() -> bool:
    """Whether real-portfolio access requires an invite or approved request.

    Controlled public alpha default: invite-only whenever Google auth is configured.
    Override with ``auth.invite_only`` or ``DIVIDENDSCOPE_INVITE_ONLY``.
    """
    section = _auth_section()
    if "invite_only" in section:
        return bool(section.get("invite_only"))

    env = os.environ.get("DIVIDENDSCOPE_INVITE_ONLY", "").strip().lower()
    if env in ("0", "false", "no", "off"):
        return False
    if env in ("1", "true", "yes", "on"):
        return True

    if auth_configured() and not auth_disabled():
        return True
    return bool(allowed_emails())


def is_email_allowed(email: str) -> bool:
    """Allowlist and admin-approved access requests.

    Invite-only mode: only listed emails and approved requests.
    Open mode: any email when the allowlist is empty.
    """
    normalized = email.strip().lower()
    if not normalized:
        return False

    try:
        from auth.access_requests import AccessRequestStore

        if AccessRequestStore().is_approved(normalized):
            return True
    except Exception as exc:
        logger.debug("AccessRequestStore check failed for %s: %s", normalized, exc)

    allow = allowed_emails()
    if invite_only_signup():
        return normalized in allow
    if not allow:
        return True
    return normalized in allow


def google_signup_enabled() -> bool:
    """Allow new accounts via Google OAuth (first successful login creates the user)."""
    if auth_disabled() or not auth_configured():
        return False
    section = _auth_section()
    return section.get("allow_signup") is not False


def is_admin_email(email: str) -> bool:
    return email.strip().lower() in admin_emails()
