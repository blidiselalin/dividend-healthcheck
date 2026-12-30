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
from ui.session_keys import HOME_POSITIONS_TABLE_KEY
from ui.theme import PORTFOLIO_NAV


def _home_app() -> None:
    import streamlit as st

    from ui.portfolio_home import render_portfolio_home_header

    render_portfolio_home_header(
        st.session_state["portfolio_details_rows"],
        render_history=lambda: st.markdown("Performance history detail"),
    )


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
    monkeypatch.setattr("db.cursor_alert_credentials.cursor_alerts_configured", lambda: False)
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
        lambda **_kw: CurrentMonthPaidDividends(
            "Nov 2026",
            date(2026, 11, 13),
            35.0,
            31.5,
            1,
            pending_broker_gross_usd=12.0,
            next_broker_payment_date=date(2026, 11, 20),
        ),
    )
    monkeypatch.setattr(
        "ui.portfolio_summary.create_portfolio_context",
        lambda: SimpleNamespace(
            receipts=SimpleNamespace(monthly_net_totals=lambda **_kw: {11: 125.0}),
            journal_service=SimpleNamespace(
                summarize_realized_sales=lambda: SimpleNamespace(
                    pnl_usd=57.65,
                    reported_lots=2,
                    estimated_lots=0,
                    estimates_using_opening_balance=0,
                    incomplete_lots=0,
                )
            ),
        ),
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
    rows = [replace(_row(index), dividends_paid=9999.00) for index in range(count)]
    expected_summary = compute_holdings_summary(rows)
    expected_exposure = build_sector_exposure(rows)
    at = cached_home(rows)
    headlines = next(item.value for item in at.get("html") if "Holdings value" in item.value)
    assert headlines.count('class="ds-metric-label"') == 3
    assert f"${expected_summary.total_value_usd:,.2f}" in headlines
    assert f"${expected_summary.unrealized_gl_usd:+,.2f}" in headlines
    assert f"${sum(row.annual_income for row in rows):,.2f}" in headlines
    assert "$9,999.00" not in headlines
    assert "$35.00" not in headlines
    assert any(
        "Estimated dividends through 13 Nov · $35.00 gross" in item.value.replace("**", "")
        for item in at.caption
    )
    assert any(
        "Pending IBKR · Nov 2026 · $12.00 gross USD · Next IBKR payment on file 20 Nov 2026"
        in item.value.replace("**", "")
        for item in at.caption
    )

    page = " ".join(item.value for item in at.main if item.type in {"html", "subheader"})
    assert (
        page.index("Holdings value")
        < page.index("Needs attention")
        < page.index("All positions")
        < page.index("Portfolio sections")
    )
    assert [tab.label for tab in at.tabs] == [
        "Positions",
        "Dividends & risk",
        "Allocation",
        "History",
    ]
    assert at.tabs[-1].markdown[0].value == "Performance history detail"
    recorded = next(
        item.value for item in at.tabs[-1].get("html") if "Posted net dividends" in item.value
    )
    assert "$125.00" in recorded
    assert "+$57.65" in recorded
    assert any("No Critical or High alerts" in item.value for item in at.caption)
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


def test_home_actions_open_import_and_queue_a_live_refresh(cached_home, monkeypatch):
    refreshes = []
    monkeypatch.setattr(
        "services.portfolio_refresh.schedule_portfolio_reload",
        lambda **kwargs: refreshes.append(kwargs),
    )
    at = cached_home([_row(0)])
    assert not refreshes
    at.button(key="home_refresh_prices").click().run()
    assert refreshes == [{"live_prices": True, "sections": ["all"]}]
    at.button(key="home_import_ibkr").click().run()
    assert not at.exception
    assert at.session_state["portfolio_manage_focus_import"] is True
    assert at.session_state["portfolio_section_label"] == "Home"


def test_home_previews_priority_alerts_and_opens_the_selected_holding(cached_home):
    at = cached_home([_row(index) for index in range(7)])
    for symbol, document in at.session_state["portfolio_vector_docs"].items():
        if symbol == "T6":
            continue
        document.fcf_payout_ratio = 150.0
        document.payout_ratio = 125.0
        document.dividend_coverage = 0.8
    at.run()
    assert not at.exception
    assert any("0 Critical · 6 High" in item.value for item in at.caption)
    assert len([item for item in at.expander if item.label.startswith("High · T")]) == 3

    at.selectbox(key=f"{HOME_POSITIONS_TABLE_KEY}_filter").select("Priority alerts").run()
    positions = at.tabs[0].dataframe[0].value
    assert set(positions["Ticker"]) == {f"T{index}" for index in range(6)}
    assert set(positions["Priority alert"]) == {"High"}

    at.toggle(key="home_show_all_priority_alerts").set_value(True).run()
    at.button(key="news_alert_holding_T5").click().run()
    assert not at.exception
    assert at.session_state["portfolio_selected_symbol"] == "T5"
    assert at.session_state["portfolio_view_mode"] == "holding"


def test_home_search_sort_and_day_change_coverage(cached_home):
    at = cached_home(
        [
            replace(_row(0), company="Test [Growth] Inc.", previous_close=99.0, annual_income=0.0),
            replace(_row(1), company="Income [Growth] Ltd.", previous_close=0.0, profit_pct=-2.0),
            replace(_row(2), previous_close=95.0, price_stale=True, weight_pct=100 / 3),
        ]
    )
    assert any(
        "Day change $+10.00 (+1.01%) vs previous close · 1 of 3 holdings" in item.value
        for item in at.caption
    )
    assert any("Largest holding T2 33.3%" in item.value for item in at.caption)

    at.text_input(key=f"{HOME_POSITIONS_TABLE_KEY}_search").set_value("[growth]").run()
    at.selectbox(key=f"{HOME_POSITIONS_TABLE_KEY}_sort").select("Lowest unrealized P/L %").run()
    frame = at.tabs[0].dataframe[0].value
    assert list(frame["Ticker"]) == ["T1", "T0"]
    at.selectbox(key=f"{HOME_POSITIONS_TABLE_KEY}_filter").select("Estimated dividends").run()
    assert list(at.tabs[0].dataframe[0].value["Ticker"]) == ["T1"]
    at.selectbox(key=f"{HOME_POSITIONS_TABLE_KEY}_filter").select("Data gaps").run()
    assert not at.tabs[0].dataframe
    at.text_input(key=f"{HOME_POSITIONS_TABLE_KEY}_search").set_value("").run()
    assert list(at.tabs[0].dataframe[0].value["Ticker"]) == ["T2"]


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
    gaps = next(item for item in at.expander if item.label.startswith("Data quality"))
    assert (
        gaps.label == "Data quality · 1 missing price · 1 missing dividend estimate · 1 stale price"
    )
    assert any(
        "totals use available data and may be incomplete" in item.value for item in gaps.warning
    )
    assert any("Cached prices are stale for T0" in item.value for item in gaps.info)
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
    assert not any(item.label.startswith("Data quality") for item in at.expander)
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
