"""Tests for auth settings helpers."""
# ruff: noqa: S101

from __future__ import annotations

import pytest

from auth.settings import (
    auth_configured,
    auth_required,
    dev_bypass_email,
    invite_only_signup,
    is_email_allowed,
)


@pytest.mark.parametrize(("disable", "required"), [("", True), ("0", True), ("1", False)])
def test_explicit_env_disable_takes_precedence_over_required_auth(
    monkeypatch: pytest.MonkeyPatch, disable: str, required: bool
) -> None:
    monkeypatch.setenv("DIVIDENDSCOPE_AUTH_REQUIRED", "true")
    monkeypatch.setenv("DIVIDENDSCOPE_AUTH_DISABLE", disable)
    monkeypatch.setattr("auth.settings._auth_section", lambda: {"disable": True})
    assert auth_required() is required


def test_environment_oauth_values_do_not_fake_streamlit_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DIVIDENDSCOPE_AUTH_DISABLE", raising=False)
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "client-id")
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRET", "client-secret")
    monkeypatch.setattr("auth.settings._auth_section", lambda: {})
    assert auth_configured() is False


def test_invite_only_when_allowlist_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("auth.settings._auth_section", lambda: {})
    monkeypatch.delenv("DIVIDENDSCOPE_INVITE_ONLY", raising=False)
    monkeypatch.setattr("auth.settings.auth_configured", lambda: True)
    monkeypatch.setattr("auth.settings.auth_disabled", lambda: False)
    monkeypatch.setattr("auth.settings.allowed_emails", lambda: frozenset({"a@example.com"}))
    assert invite_only_signup() is True
    assert is_email_allowed("a@example.com") is True
    assert is_email_allowed("other@example.com") is False


def test_invite_only_default_when_auth_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("auth.settings._auth_section", lambda: {})
    monkeypatch.delenv("DIVIDENDSCOPE_INVITE_ONLY", raising=False)
    monkeypatch.setattr("auth.settings.auth_configured", lambda: True)
    monkeypatch.setattr("auth.settings.auth_disabled", lambda: False)
    monkeypatch.setattr("auth.settings.allowed_emails", lambda: frozenset())
    assert invite_only_signup() is True
    assert is_email_allowed("new@example.com") is False


def test_invite_only_override_false_allows_open_signup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("auth.settings._auth_section", lambda: {"invite_only": False})
    monkeypatch.setattr("auth.settings.allowed_emails", lambda: frozenset())
    monkeypatch.setattr(
        "auth.access_requests.AccessRequestStore.is_approved",
        lambda self, email: False,
    )
    assert invite_only_signup() is False
    assert is_email_allowed("new@example.com") is True


def test_env_can_force_invite_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("auth.settings._auth_section", lambda: {})
    monkeypatch.setenv("DIVIDENDSCOPE_INVITE_ONLY", "true")
    monkeypatch.setattr("auth.settings.auth_configured", lambda: False)
    monkeypatch.setattr("auth.settings.allowed_emails", lambda: frozenset())
    assert invite_only_signup() is True


@pytest.mark.parametrize(
    "section", [{}, {"require_login": False, "dev_email": "owner@example.com"}]
)
def test_postgres_requires_login_even_when_oauth_is_missing(monkeypatch, section):
    monkeypatch.setattr("auth.settings._auth_section", lambda: section)
    monkeypatch.delenv("DIVIDENDSCOPE_AUTH_DISABLE", raising=False)
    monkeypatch.setattr("auth.settings.auth_configured", lambda: False)
    monkeypatch.setattr("db.connection.use_cloud_sql", lambda: True)
    assert auth_required()
    assert dev_bypass_email() is None
    from auth.user_context import current_user

    monkeypatch.setattr("auth.user_context.test_user_session_active", lambda: False)
    monkeypatch.setattr("auth.user_context._identity_from_streamlit", lambda: None)
    assert current_user() is None


def test_explicit_local_auth_bypass_remains_available(monkeypatch):
    monkeypatch.setattr("auth.settings._auth_section", lambda: {"dev_email": "local@example.com"})
    monkeypatch.setattr("db.connection.use_cloud_sql", lambda: True)
    monkeypatch.setenv("DIVIDENDSCOPE_AUTH_DISABLE", "1")
    assert not auth_required()
    assert dev_bypass_email() == "local@example.com"


def test_local_development_does_not_require_unconfigured_oauth(monkeypatch):
    monkeypatch.setattr("auth.settings._auth_section", lambda: {})
    monkeypatch.setattr("auth.settings.auth_configured", lambda: False)
    monkeypatch.setattr("db.connection.use_cloud_sql", lambda: False)
    monkeypatch.delenv("DIVIDENDSCOPE_AUTH_DISABLE", raising=False)
    assert not auth_required()


def test_test_user_is_disabled_by_default(monkeypatch):
    from auth import test_user

    monkeypatch.setattr(test_user, "_auth_section", lambda: {})
    monkeypatch.delenv("DIVIDENDSCOPE_TEST_USER", raising=False)
    assert test_user.test_user_enabled() is False


def test_test_user_can_be_enabled_explicitly_for_local_ui_testing(monkeypatch):
    from auth import test_user

    monkeypatch.setattr(test_user, "_auth_section", lambda: {"test_user_enabled": True})
    monkeypatch.delenv("DIVIDENDSCOPE_TEST_USER", raising=False)
    assert test_user.test_user_enabled() is True


def test_default_test_email_is_valid_when_unconfigured(monkeypatch):
    from auth import test_user

    monkeypatch.setattr(test_user, "_auth_section", lambda: {})
    monkeypatch.delenv("DIVIDENDSCOPE_TEST_USER_EMAIL", raising=False)
    assert test_user.test_user_email() == test_user.DEFAULT_TEST_EMAIL


def test_unconfigured_postgres_login_hides_dev_bypass(monkeypatch):
    from streamlit.testing.v1 import AppTest

    def login_app():
        from auth.login_view import render_login_page

        render_login_page()

    monkeypatch.setattr("auth.settings._auth_section", lambda: {})
    monkeypatch.setattr("db.connection.use_cloud_sql", lambda: True)
    monkeypatch.delenv("DIVIDENDSCOPE_AUTH_DISABLE", raising=False)
    app = AppTest.from_function(login_app)
    app.query_params.update(view="auth", page="overview")
    app.run()
    assert not app.exception
    assert not any(button.label == "Continue in dev mode" for button in app.button)
    assert not any(field.key == "cc_auth_dev_email" for field in app.text_input)
