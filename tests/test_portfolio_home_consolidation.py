"""Home consolidation keeps portfolio facts visible and uses cached market data."""
# ruff: noqa: S101

from __future__ import annotations

from dataclasses import replace
from datetime import date
from time import perf_counter
from types import SimpleNamespace

import pytest
from streamlit.testing.v1 import AppTest

from services.portfolio_details_service import PortfolioDetailRow
from services.portfolio_holdings_summary import compute_holdings_summary
from services.portfolio_month_dividends import CurrentMonthPaidDividends
from services.sector_exposure import build_sector_exposure
from ui.theme import PORTFOLIO_NAV


def _home_app() -> None:
    import streamlit as st

    from ui.portfolio_home import render_portfolio_home_header

    render_portfolio_home_header(st.session_state["portfolio_details_rows"])


def _row(index: int) -> PortfolioDetailRow:
    return PortfolioDetailRow(
        company=f"Company {index}",
        ticker=f"T{index}",
        market_cap=None,
        pe_ratio=None,
        shares=10.0,
        current_price=100.0,
        current_value=1000.0,
        avg_cost_per_share=90.0,
        acquisition_value=900.0,
        profit=100.0,
        profit_pct=100 / 9,
        estimated_avg_price=90.0,
        medium_price_365d=None,
        price_180d=None,
        price_365d=None,
        change_180d_pct=None,
        change_365d_pct=None,
        weight_pct=None,
        dividend_yield_pct=3.0,
        dividend_per_share=3.0,
        annual_income=30.0,
        dividend_weight_pct=None,
        income_weight_pct=None,
        dividends_paid=0.0,
        growth_years=10,
        commission=0.0,
        sector="Information Technology",
        acquisition_share_pct=None,
        analyst_rating="Hold",
        price_to_fcf=None,
        computed_dividend="3.00",
        ex_dividend_date=None,
        dividend_pay_date=None,
        data_source="cached test",
    )


@pytest.fixture
def cached_home(monkeypatch):
    def unexpected_market_io(*_args, **_kwargs):
        raise AssertionError("Home must use cached market data")

    monkeypatch.setattr(
        "services.portfolio_details_service.PortfolioDetailsService.enrich_rows_previous_close",
        unexpected_market_io,
    )
    monkeypatch.setattr("services.shared_market_db.load_documents", unexpected_market_io)
    monkeypatch.setattr("ui.portfolio_positions_table._load_risk_hints", lambda: {})
    monkeypatch.setattr("ui.portfolio_home.portfolio_data_ready", lambda: True)
    monkeypatch.setattr("ui.portfolio_home.render_app_about", lambda **_kwargs: None)
    monkeypatch.setattr("ui.portfolio_home.render_test_user_banner", lambda: None)
    monkeypatch.setattr("ui.portfolio_home.is_demo_session", lambda: False)
    monkeypatch.setattr("ui.sector_exposure_panel.current_user_id", lambda: None)
    monkeypatch.setattr("ui.sp500_research_picker.sp500_symbol_list", lambda: ["KO", "JNJ"])
    monkeypatch.setattr("ui.portfolio_onboarding.render_onboarding_banner_if_needed", lambda: None)
    monkeypatch.setattr("ui.portfolio_onboarding.render_onboarding_checklist", lambda **_kw: None)
    monkeypatch.setattr("ui.user_guidance.render_next_best_action_card", lambda **_kw: None)
    monkeypatch.setattr(
        "services.portfolio_month_dividends.cached_current_month_paid_dividends",
        lambda **_kw: CurrentMonthPaidDividends("Nov 2026", date(2026, 11, 13), 35.0, 31.5, 1),
    )

    def start(rows):
        monkeypatch.setattr(
            "services.portfolio_open_holdings.open_portfolio_symbols",
            lambda: {row.ticker for row in rows},
        )
        at = AppTest.from_function(_home_app)
        at.session_state["portfolio_details_rows"] = rows
        at.session_state["portfolio_vector_docs"] = {
            row.ticker: SimpleNamespace(
                symbol=row.ticker,
                name=row.company,
                sector=row.sector,
                industry="Software",
                annual_dividend=3.0,
                payout_ratio=50.0,
                fcf_payout_ratio=60.0,
                dividend_coverage=1.8,
                dividend_cagr_5y=5.0,
                dividend_history=[],
                last_updated=date.today(),
                source=SimpleNamespace(value="cached test"),
            )
            for row in rows
        }
        at.run(timeout=20)
        assert not at.exception
        return at

    return start


@pytest.mark.parametrize("count", [1, 25, 50, 100])
def test_cached_home_preserves_totals_and_all_holdings(cached_home, count, record_property):
    rows = [_row(index) for index in range(count)]
    expected_summary = compute_holdings_summary(rows)
    expected_exposure = build_sector_exposure(rows)
    at = cached_home(rows)
    markup = " ".join(item.value for item in at.get("html"))
    assert f"${expected_summary.total_value_usd:,.2f}" in markup
    assert f"${expected_summary.unrealized_gl_usd:+,.2f}" in markup
    assert f"${sum(row.annual_income for row in rows):,.2f}" in markup
    assert "$35.00" in markup  # Received cash stays distinct from projected income.
    assert "Gross estimate through 13 Nov" in markup
    assert "3.00%" in markup
    assert (
        markup.index("Key figures")
        < markup.index("Est. annual dividends")
        < markup.index("Portfolio sections")
        < markup.index("Dividend outlook")
        < markup.index("Portfolio health")
        < markup.index("All positions")
    )
    positions = [frame.value for frame in at.dataframe if "Ticker" in frame.value.columns]
    assert len(positions) == 1 and len(positions[0]) == count
    assert set(positions[0]["Ticker"]) == {row.ticker for row in rows}
    assert positions[0]["Value $"].sum() == expected_summary.total_value_usd
    metrics = {metric.label: metric.value for metric in at.metric}
    assert metrics["Largest sector"] == f"{expected_exposure['largest_sector']['current_pct']:.1f}%"
    largest_position = max(expected_exposure["positions"], key=lambda item: item["exposure_pct"])
    assert metrics["Largest holding"] == (
        f"{largest_position['ticker']} · {largest_position['exposure_pct']:.1f}%"
    )
    for label in (
        "Sector allocation and review candidates",
        "Holdings to watch",
        "All holdings · income & evidence",
        "Look up an S&P 500 stock",
        "Getting started and examples",
    ):
        assert next(item for item in at.expander if item.label == label).proto.expanded is False
    started = perf_counter()
    at.run(timeout=20)
    record_property("cached_render_ms", round((perf_counter() - started) * 1000, 1))
    assert not at.exception
    assert at.session_state["portfolio_details_rows"] == rows


def test_home_shows_every_destination_without_opening_an_expander(cached_home):
    at = cached_home([_row(0)])
    buttons = [
        (button.label, button.key)
        for button in at.button
        if (button.key or "").startswith("portfolio_nav_")
    ]
    expected = [
        (label, f"portfolio_nav_{key}") for label, key, _ in PORTFOLIO_NAV if key != "dashboard"
    ]
    assert buttons == expected
    assert not any(
        (button.key or "").startswith("portfolio_nav_")
        for expander in at.expander
        for button in expander.button
    )


def test_home_exposes_incomplete_and_stale_data(cached_home):
    at = cached_home(
        [
            replace(
                _row(0),
                current_price=None,
                current_value=None,
                annual_income=None,
                price_stale=True,
            )
        ]
    )
    assert any(
        "totals use available data and may be incomplete" in item.value for item in at.warning
    )
    assert any("Cached prices are stale for T0" in item.value for item in at.info)
    assert (
        next(metric for metric in at.metric if metric.label == "Largest sector").value
        == "Unavailable"
    )
    assert (
        next(metric for metric in at.metric if metric.label == "Largest holding").value
        == "Unavailable"
    )


def test_empty_home_keeps_onboarding_entry(cached_home, monkeypatch):
    def empty_home():
        import streamlit as st

        st.info("Add or import holdings to begin.")

    monkeypatch.setattr("ui.portfolio_home.render_empty_home", empty_home)
    at = cached_home([])
    assert any("Add or import holdings" in item.value for item in at.info)
    assert not at.dataframe
    assert at.button(key="portfolio_nav_holdings").label == "Holdings"
    assert at.button(key="portfolio_nav_research_screen").label == "Growth screen"


def test_home_does_not_treat_an_accumulating_fund_as_a_missing_income_estimate(cached_home):
    fund = replace(
        _row(0),
        ticker="VWRA",
        company="Vanguard FTSE All-World UCITS ETF",
        sector="Unknown",
        dividend_per_share=None,
        dividend_yield_pct=0.0,
        annual_income=None,
    )
    at = cached_home([fund])
    assert not any("Missing income estimates" in item.value for item in at.warning)
    assert any("VWRA.L** · Accumulating" in item.value for item in at.markdown)


def test_compact_health_only_labels_underweight_with_targets(cached_home, monkeypatch):
    at = cached_home([_row(0)])
    assert not any("Below target:" in item.value for item in at.caption)
    monkeypatch.setattr(
        "ui.sector_exposure_panel._target_settings",
        lambda: {"Information Technology": 50, "Healthcare": 50},
    )
    at.run()
    assert not at.exception
    assert any("Below target: Healthcare" in item.value for item in at.caption)


def test_requested_getting_started_remains_accessible(cached_home):
    from ui.user_guidance import reopen_getting_started

    at = cached_home([_row(0)])
    # The existing Options action sets this flag before the next render.
    from unittest.mock import patch

    with patch("ui.user_guidance.st.session_state", at.session_state):
        reopen_getting_started()
    at.run()
    assert not at.exception
    assert (
        next(
            item for item in at.expander if item.label == "Getting started and examples"
        ).proto.expanded
        is True
    )
