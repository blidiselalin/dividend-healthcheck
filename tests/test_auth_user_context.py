"""Authenticated portfolio boundaries for public guest state."""

from __future__ import annotations

from types import SimpleNamespace

import pytest


@pytest.mark.parametrize("transfer_requested", [False, True])
@pytest.mark.parametrize("existing_portfolio", [False, True])
def test_guest_try_list_transfers_only_after_explicit_opt_in(
    tmp_path, monkeypatch, transfer_requested, existing_portfolio
):
    import auth.user_context as context
    from auth.models import CurrentUser
    from services.guest_playground import GUEST_SESSION_KEY, GUEST_TRANSFER_OPT_IN_KEY

    state = {GUEST_SESSION_KEY: [{"symbol": "KO", "shares": 12.0, "avg_cost_per_share": 40.0}]}
    if transfer_requested:
        state[GUEST_TRANSFER_OPT_IN_KEY] = True

    user = CurrentUser(id="reader", email="reader@example.com")
    monkeypatch.setattr("streamlit.session_state", state)
    monkeypatch.setattr(context, "current_user", lambda: user)
    monkeypatch.setattr(context, "auth_required", lambda: False)
    monkeypatch.setattr(context, "is_test_user", lambda _user: False)
    monkeypatch.setattr(context, "is_admin_email", lambda _email: False)
    monkeypatch.setattr(
        context,
        "_register_user",
        lambda _user: SimpleNamespace(is_active=True, is_admin=False),
    )
    monkeypatch.setattr(context, "resolve_user_data_dir", lambda: tmp_path)
    monkeypatch.setattr(context, "holding_count", lambda _path: int(existing_portfolio))
    monkeypatch.setattr("services.portfolio_ui_cache.clear_session_cache", lambda: None)

    transfer_calls = []

    def transfer(_db_path):
        transfer_calls.append(True)
        state.pop(GUEST_SESSION_KEY, None)
        return 1

    monkeypatch.setattr("services.guest_playground.migrate_guest_holdings_to_portfolio", transfer)

    context.ensure_user_session()

    expected_transfer = transfer_requested and not existing_portfolio
    assert bool(transfer_calls) is expected_transfer
    assert GUEST_TRANSFER_OPT_IN_KEY not in state
    if not expected_transfer:
        assert GUEST_SESSION_KEY in state
    else:
        assert GUEST_SESSION_KEY not in state
