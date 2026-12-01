"""Exposure arithmetic, data quality, screener consumption and target persistence."""

from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest
from streamlit.testing.v1 import AppTest

from auth.user_store import UserStore
from data_ingestion.sp500_universe import normalize_sector
from services.sector_exposure import build_sector_exposure, validate_sector_targets
from tests.test_portfolio_services_layer import _detail_row


def _row(ticker="AAA", value=100, sector="Technology", **kwargs):
    return _detail_row(ticker=ticker, current_value=value, sector=sector, **kwargs)


def _sector(response, name):
    return next(item for item in response["sectors"] if item["sector"] == name)


def _candidate(ticker="NEW", sector="Healthcare", **overrides):
    result = {
        "ticker": ticker,
        "sector": sector,
        "total_score": 80,
        "decision_label": "Strong candidate",
        "valuation_view": "Fair Value",
        "source_confidence": "High",
        "dividend_yield_pct": 3.2,
        "dividend_cagr_5y_pct": 6.1,
    }
    result.update(overrides)
    return result


def test_sector_and_position_exposure_total_one_hundred():
    result = build_sector_exposure([_row("A", 100), _row("B", 200, "Health Care"), _row("C", 300)])
    assert result["portfolio_value"] == 600
    assert sum(item["current_pct"] for item in result["sectors"]) == pytest.approx(100)
    assert sum(item["exposure_pct"] for item in result["positions"]) == pytest.approx(100)
    assert _sector(result, "Information Technology")["current_pct"] == pytest.approx(400 / 6)
    assert result["sectors_covered"] == 2
    assert "Utilities" in result["missing_sectors"]
    assert _sector(result, "Utilities")["status"] == "Missing"
    assert all(item["status"] not in {"Underweight", "Overweight"} for item in result["sectors"])
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("rows", [[], [_row(value=0, current_price=0)], [_row(shares=0)]])
def test_zero_value_portfolio_has_no_division_or_forced_opportunity(rows):
    result = build_sector_exposure(rows)
    assert result["portfolio_value"] == 0
    assert result["sectors_covered"] == 0
    assert result["opportunities"] == []
    assert all(item["current_pct"] is None for item in result["sectors"])


def test_unknown_sector_is_not_discarded_or_misclassified():
    result = build_sector_exposure([_row("A", 50), _row("B", 50, "Unrecognized")])
    assert result["sectors_covered"] == 1
    assert _sector(result, "Unknown")["current_pct"] == 50
    assert result["allocation_total_pct"] == pytest.approx(100)
    assert any(item["code"] == "unknown_sector" for item in result["warnings"])


def test_duplicate_snapshot_counted_once_and_conflicts_withhold_percentages():
    row = _row()
    result = build_sector_exposure([row, row])
    assert result["portfolio_value"] == 100
    assert len(result["positions"]) == 1
    assert any(item["code"] == "duplicate_ticker" for item in result["warnings"])
    conflict = build_sector_exposure([row, replace(row, current_value=200)])
    assert conflict["portfolio_value"] is None
    assert all(item["current_pct"] is None for item in conflict["sectors"])


@pytest.mark.parametrize(
    "value,price", [(None, None), (float("nan"), None), (-5, 10), (float("inf"), None)]
)
def test_incomplete_values_never_use_cost_basis_or_partial_denominator(value, price):
    result = build_sector_exposure([_row("A"), _row("B", value=value, current_price=price)])
    assert result["portfolio_value"] is None
    assert result["known_market_value"] == 100
    assert result["opportunities"] == []
    assert all(item["exposure_pct"] is None for item in result["positions"])
    assert any(item["code"] == "incomplete_market_value" for item in result["warnings"])
    json.dumps(result, allow_nan=False)


def test_missing_market_value_can_use_known_price_and_shares():
    result = build_sector_exposure([_row(value=None, shares=2, current_price=25)])
    assert result["portfolio_value"] == 50
    assert result["positions"][0]["exposure_pct"] == 100


def test_unpriced_holding_still_counts_toward_sector_presence():
    result = build_sector_exposure(
        [
            _row("A"),
            _row("B", None, "Healthcare", current_price=None),
        ]
    )
    assert result["sectors_covered"] == 2
    assert "Healthcare" not in result["missing_sectors"]
    assert len(result["missing_sectors"]) == 9
    assert result["lowest_exposure_sectors"] == []


def test_missing_price_does_not_discard_authoritative_market_value():
    result = build_sector_exposure([_row(value=75, current_price=None)])
    assert result["portfolio_value"] == 75


def test_single_sector_concentration_detected():
    result = build_sector_exposure([_row()])
    assert _sector(result, "Information Technology")["current_pct"] == 100
    codes = {item["code"] for item in result["warnings"]}
    assert {"sector_concentration", "position_concentration"} <= codes


@pytest.mark.parametrize(
    "sector,industry,expected",
    [
        ("Technology", None, "Information Technology"),
        ("Health Care", None, "Healthcare"),
        ("Financial Services", "Banks - Diversified", "Financials"),
        (None, "Banks - Regional", "Financials"),
        (None, "REIT - Retail", "Real Estate"),
        ("Financial Services", "REIT - Mortgage", "Financials"),
        ("Consumer Defensive", None, "Consumer Staples"),
        ("Consumer Cyclical", None, "Consumer Discretionary"),
        ("Basic Materials", None, "Materials"),
        ("Telecommunications", None, "Communication Services"),
        (None, None, "Unknown"),
    ],
)
def test_shared_sector_taxonomy(sector, industry, expected):
    assert normalize_sector(sector, industry) == expected


def test_optional_targets_and_balance_tolerance():
    result = build_sector_exposure(
        [_row("A", 60), _row("B", 40, "Healthcare")],
        target_weights={"Technology": 50, "Health Care": 45, "Utilities": 5},
    )
    assert _sector(result, "Information Technology")["status"] == "Overweight"
    assert _sector(result, "Healthcare")["gap_pp"] == -5
    assert _sector(result, "Healthcare")["status"] == "Underweight"
    assert _sector(result, "Utilities")["status"] == "Missing"
    balanced = build_sector_exposure([_row()], target_weights={"Technology": 100})
    assert _sector(balanced, "Information Technology")["status"] == "Balanced"


@pytest.mark.parametrize(
    "targets",
    [
        {"Technology": 80},
        {"Technology": 101},
        {"Healthcare": -1, "Technology": 101},
        {"Unknown": 100},
        {"Technology": float("nan")},
        {"Technology": 50, "Information Technology": 50},
    ],
)
def test_invalid_targets_do_not_generate_underweight_claims(targets):
    with pytest.raises(ValueError):
        validate_sector_targets(targets)
    result = build_sector_exposure([_row()], target_weights=targets)
    assert not result["has_targets"]
    assert any(item["code"] == "invalid_targets" for item in result["warnings"])
    assert all(item["status"] != "Underweight" for item in result["sectors"])


def test_candidates_use_existing_decision_confidence_and_score_with_limit():
    candidates = [
        _candidate("AVOID", decision_label="Avoid for now", total_score=100),
        _candidate("EXPENSIVE", valuation_view="Expensive", total_score=100),
        _candidate("GOOD", decision_label="Good candidate", total_score=99),
        _candidate("LOW", source_confidence="Low", total_score=99),
        _candidate("TOP", total_score=91),
        _candidate("NEXT", total_score=90),
        _candidate("UNKNOWN", valuation_view="Unknown"),
    ]
    original = json.dumps(candidates)
    result = build_sector_exposure([_row()], screener_rows=candidates)
    opportunity = next(item for item in result["opportunities"] if item["sector"] == "Healthcare")
    assert [item["ticker"] for item in opportunity["candidates"]] == ["TOP", "NEXT", "LOW"]
    assert opportunity["action"] == "Review new position"
    assert json.dumps(candidates) == original
    reversed_result = build_sector_exposure([_row()], screener_rows=list(reversed(candidates)))
    assert reversed_result == result


def test_existing_strong_holding_or_better_new_candidate():
    rows = [_row("OLD", 5, "Healthcare"), _row("OTHER", 95)]
    targets = {"Healthcare": 30, "Technology": 70}
    candidates = [_candidate("OLD", total_score=90)]
    result = build_sector_exposure(rows, target_weights=targets, screener_rows=candidates)
    assert result["opportunities"][0]["action"] == "Add to existing holding"
    candidates.append(_candidate("NEW", total_score=95))
    result = build_sector_exposure(rows, target_weights=targets, screener_rows=candidates)
    assert result["opportunities"][0]["action"] == "Review new position"


@pytest.mark.parametrize("candidates", [None, [], [_candidate(valuation_view="Expensive")]])
def test_unavailable_candidate_for_underweight_sector_returns_wait(candidates):
    result = build_sector_exposure(
        [_row("OLD", 5, "Healthcare"), _row("OTHER", 95)],
        target_weights={"Healthcare": 30, "Technology": 70},
        screener_rows=candidates,
    )
    assert result["opportunities"][0]["action"] == "Wait"
    assert result["opportunities"][0]["candidates"] == []


def test_sector_targets_are_persisted_per_user_without_overwriting_other_settings(tmp_path):
    store = UserStore(tmp_path / "users.db")
    for user in ("first", "second"):
        store.upsert_from_login(
            user_id=user, email=f"{user}@example.com", name=None, picture_url=None
        )
    with store._connect() as connection:
        connection.execute(
            "UPDATE users SET settings = ? WHERE id = ?", ('{"other":true}', "first")
        )
    store.set_sector_targets("first", {"Technology": 100})
    assert (
        UserStore(tmp_path / "users.db").get_sector_targets("first")["Information Technology"]
        == 100
    )
    assert store.get_sector_targets("second") == {}
    with store._connect() as connection:
        assert json.loads(
            connection.execute("SELECT settings FROM users WHERE id = ?", ("first",)).fetchone()[0]
        )["other"]
    with pytest.raises(ValueError):
        store.set_sector_targets("first", {"Technology": 80})
    assert store.get_sector_targets("first")["Information Technology"] == 100
    store.set_sector_targets("first", {})
    assert store.get_sector_targets("first") == {}


def test_postgres_targets_update_existing_user_settings(monkeypatch, tmp_path):
    calls = []

    @contextmanager
    def connection(_self):
        def execute(sql, params):
            calls.append((sql, params))
            return SimpleNamespace(rowcount=1)

        yield SimpleNamespace(is_postgres=True, execute=execute)

    monkeypatch.setattr("auth.user_store.use_cloud_sql", lambda: True)
    monkeypatch.setattr(UserStore, "_connect", connection)
    store = UserStore(tmp_path / "never-created" / "users.db")
    store.set_sector_targets("current-user", {"Healthcare": 100})
    assert not store.db_path.parent.exists()
    assert "jsonb_set(settings" in calls[0][0]
    assert calls[0][1][1] == "current-user"
    assert json.loads(calls[0][1][0])["Healthcare"] == 100


def _panel_app():
    import streamlit as st

    from tests.test_sector_exposure import _candidate, _row
    from ui.sector_exposure_panel import render_sector_exposure
    from ui.session_keys import RESEARCH_SCREEN_RESULT_KEY

    st.session_state[RESEARCH_SCREEN_RESULT_KEY] = [_candidate()]
    render_sector_exposure([_row()])


def test_panel_shows_compact_candidates_and_hides_targets_when_unset(monkeypatch):
    monkeypatch.setattr("ui.sector_exposure_panel._target_settings", lambda: {})
    app = AppTest.from_function(_panel_app).run()
    assert not app.exception
    table = app.dataframe[0].value
    assert "Target" not in table.columns and "Gap" not in table.columns
    assert any(item.label == "Open stock analysis" for item in app.button)


def test_panel_saves_targets_and_reloads_comparison(monkeypatch, tmp_path):
    store = UserStore(tmp_path / "users.db")
    store.upsert_from_login(user_id="owner", email="owner@example.com", name=None, picture_url=None)
    monkeypatch.setattr("ui.sector_exposure_panel.UserStore", lambda: store)
    monkeypatch.setattr("ui.sector_exposure_panel.current_user_id", lambda: "owner")
    app = AppTest.from_function(_panel_app).run()
    app.number_input[0].set_value(100.0)
    next(button for button in app.button if button.label == "Save targets").click().run()
    assert not app.exception
    assert store.get_sector_targets("owner")["Information Technology"] == 100
    assert "Target" in app.dataframe[0].value.columns
    app.run()
    assert not app.exception
    assert "Target" in app.dataframe[0].value.columns
