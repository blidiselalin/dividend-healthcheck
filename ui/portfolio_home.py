"""
Simplified portfolio home — welcome, quick actions, and try-it examples.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

import streamlit as st

from auth.demo_portfolio import load_demo_ui_snapshot, reset_demo_database
from auth.test_user import is_test_user, sign_out_test_user, test_user_session_active
from auth.user_context import clear_portfolio_session_state, current_user, resolve_portfolio_db_path
from services.portfolio_details_service import PortfolioDetailRow
from services.portfolio_session import is_demo_session
from ui.app_about import render_app_about
from ui.design_system import (
    render_empty_state,
    render_page_header,
)
from ui.session_keys import ADMIN_VIEW_KEY, HOME_TABLE_SELECTION_KEYS
from ui.theme import (
    PORTFOLIO_LABEL_BY_KEY,
    portfolio_data_ready,
    render_notice,
    render_portfolio_section_nav,
)

PORTFOLIO_VIEW_HOLDING = "holding"
PORTFOLIO_VIEW_OVERVIEW = "overview"

# Public for tests and docs — demo / test user only.
HOME_EXAMPLES: Sequence[dict] = (
    {
        "title": "Analyze a holding",
        "example": "e.g. Coca-Cola (KO)",
        "detail": "Yield channel, safety, and fundamentals — compared only with other names in your portfolio.",
        "action": "Open KO",
        "kind": "holding",
        "symbol": "KO",
    },
    {
        "title": "Compare positions",
        "example": "Holdings table",
        "detail": "Filter positions, open holding detail, and compare same-sector names you already own.",
        "action": "View holdings",
        "kind": "section",
        "section": "holdings",
    },
    {
        "title": "Track dividend income",
        "example": "Calendar & cash",
        "detail": "Posted gross and net dividends, pending payments, and forecasts.",
        "action": "Open income",
        "kind": "section",
        "section": "dividends",
    },
)


def clear_home_table_selections() -> None:
    """Drop persisted Home dataframe selections so return-to-Home stays on Home."""
    for key in HOME_TABLE_SELECTION_KEYS:
        st.session_state.pop(key, None)


def navigate_to_portfolio_home() -> None:
    """Leave admin, holding drill-down, or research and return to portfolio home."""
    navigate_to_portfolio_section("dashboard")


def navigate_to_portfolio_section(section_key: str) -> None:
    """Open a portfolio workspace section (overview mode)."""
    set_portfolio_section(section_key)
    st.rerun()


def set_portfolio_section(section_key: str) -> None:
    """Apply workspace navigation state before the next render."""
    st.session_state[ADMIN_VIEW_KEY] = False
    st.session_state["portfolio_view_mode"] = PORTFOLIO_VIEW_OVERVIEW
    st.session_state["portfolio_section_label"] = PORTFOLIO_LABEL_BY_KEY.get(section_key, "Home")
    st.session_state.pop("portfolio_research_mode", None)
    st.session_state.pop("portfolio_holdings_drill_ticker", None)
    clear_home_table_selections()


def set_holding_selection(
    symbol: str, nav_tickers: list[str] | None = None, *, rerun: bool = True
) -> None:
    symbol = (symbol or "").strip().upper()
    if not symbol:
        return
    clear_home_table_selections()
    st.session_state["portfolio_selected_symbol"] = symbol
    st.session_state["portfolio_view_mode"] = PORTFOLIO_VIEW_HOLDING
    st.session_state["portfolio_analysis_ready"] = True
    st.session_state.pop("portfolio_research_mode", None)
    if nav_tickers is not None:
        st.session_state["portfolio_nav_tickers"] = list(
            dict.fromkeys(t.upper() for t in nav_tickers)
        )
    if rerun:
        st.rerun()


def set_sp500_research_selection(
    symbol: str,
    *,
    nav_symbols: list[str] | None = None,
) -> None:
    """Open full analysis for an S&P name (may not be in the user's portfolio)."""
    symbol = (symbol or "").strip().upper()
    if not symbol:
        return
    clear_home_table_selections()
    st.session_state["portfolio_selected_symbol"] = symbol
    st.session_state["portfolio_view_mode"] = PORTFOLIO_VIEW_HOLDING
    st.session_state["portfolio_research_mode"] = True
    st.session_state["portfolio_analysis_ready"] = True
    if nav_symbols:
        st.session_state["portfolio_nav_tickers"] = [s.upper() for s in nav_symbols]
    else:
        st.session_state["portfolio_nav_tickers"] = [symbol]
    st.rerun()


def apply_example_action(example: dict) -> None:
    """Navigate per example card (used by UI and tests)."""
    kind = example.get("kind")
    if kind == "holding":
        symbol = (example.get("symbol") or "KO").upper()
        set_holding_selection(symbol)
        return
    if kind == "section":
        section_key = example.get("section", "holdings")
        navigate_to_portfolio_section(str(section_key))


def render_test_user_banner() -> None:
    """Shown on portfolio home when validating as test user."""
    user = current_user()
    if not test_user_session_active() or not is_test_user(user):
        return

    render_notice(
        "<strong>Test mode</strong> — diversified demo portfolio (10 holdings across sectors). "
        "Try the examples below. Your Google account is not affected.",
        kind="info",
    )
    c1, c2, c3 = st.columns(3)
    with c1:
        if st.button("Reset demo", use_container_width=True):
            reset_demo_database(resolve_portfolio_db_path())
            clear_portfolio_session_state()
            from auth.demo_portfolio import ensure_demo_database

            ensure_demo_database(resolve_portfolio_db_path())
            load_demo_ui_snapshot()
            st.rerun()
    with c2:
        if st.button("Reload demo", use_container_width=True):
            clear_portfolio_session_state()
            load_demo_ui_snapshot()
            st.rerun()
    with c3:
        if st.button("Exit demo", use_container_width=True):
            sign_out_test_user()
            st.rerun()


def render_try_it_examples(*, expanded: bool = False) -> None:
    """Guided examples — test user only (diversified demo tickers)."""
    if not is_demo_session():
        return

    with st.expander("Try it — 3 quick examples", expanded=expanded):
        st.caption("Examples open portfolio views — analysis compares holdings you already own.")
        for index, item in enumerate(HOME_EXAMPLES):
            st.markdown(f"**{item['title']}** — _{item['example']}_")
            st.write(item["detail"])
            key_suffix = item.get("symbol") or item.get("section") or str(index)
            if st.button(
                item["action"],
                key=f"portfolio_example_{item['kind']}_{key_suffix}",
            ):
                apply_example_action(item)
                st.rerun()
            if index < len(HOME_EXAMPLES) - 1:
                st.divider()


def render_real_user_getting_started() -> None:
    """Walkthrough for signed-in users with an empty portfolio."""
    from ui.portfolio_onboarding import render_real_user_getting_started as _render_onboarding_home

    _render_onboarding_home()


def render_empty_home_demo() -> None:
    """Welcome when the test user has no cached rows yet."""
    render_app_about(expanded=True)
    render_test_user_banner()
    render_empty_state(
        "Welcome (test mode)",
        "Demo holdings load automatically. If the table is empty, "
        "click Load demo portfolio, then open the examples.",
        icon="📂",
    )

    c1, c2 = st.columns(2)
    with c1:
        if st.button("Load demo portfolio", type="primary", use_container_width=True):
            from auth.demo_portfolio import ensure_demo_database

            ensure_demo_database(resolve_portfolio_db_path())
            load_demo_ui_snapshot()
            st.rerun()
    with c2:
        if st.button("Show examples", use_container_width=True):
            st.session_state["portfolio_show_examples"] = True
            st.rerun()

    default_expand = st.session_state.get("portfolio_show_examples", False)
    render_try_it_examples(expanded=bool(default_expand))
    from ui.portfolio_onboarding import render_demo_onboarding_checklist

    render_demo_onboarding_checklist(expanded=True)


def render_empty_home() -> None:
    """Welcome when no portfolio snapshot is in session."""
    if is_demo_session():
        render_empty_home_demo()
        return

    render_real_user_getting_started()


def _render_home_actions() -> None:
    from services.portfolio_refresh import schedule_portfolio_reload
    from ui.portfolio_onboarding import mark_onboarding_live_reload_requested
    from ui.user_guidance import navigate_guidance_route

    refresh, import_statement = st.columns(2, gap="small")
    if refresh.button("Refresh live prices", key="home_refresh_prices", width="stretch"):
        mark_onboarding_live_reload_requested()
        schedule_portfolio_reload(live_prices=True, sections=["all"])
        st.toast("Refreshing live prices in the background.")
        st.rerun()
    if import_statement.button("Import IBKR statement", key="home_import_ibkr", width="stretch"):
        st.toast("Upload the statement under Manage portfolio in the sidebar.")
        navigate_guidance_route("manage:import")


def render_compact_summary(
    rows: list[PortfolioDetailRow], *, render_history: Callable[[], None] | None = None
) -> None:
    """Lead with portfolio standing and issues, then offer the supporting views."""
    from services.portfolio_analysis_preload import PortfolioAnalysisPreload
    from services.portfolio_month_dividends import cached_current_month_paid_dividends
    from ui.clear_dividend_risk_panel import render_portfolio_clear_dividend_risk
    from ui.portfolio_positions_table import render_positions_table
    from ui.portfolio_summary import (
        render_holdings_summary,
        render_income_contributors,
        render_portfolio_health,
        render_recorded_results,
    )
    from ui.sector_exposure_panel import render_sector_exposure
    from ui.sp500_research_picker import render_sp500_research_picker

    stock_cache = st.session_state.get("portfolio_stock_cache") or {}
    yield_cache = st.session_state.get("portfolio_yield_cache") or {}
    vector_docs = st.session_state.get("portfolio_vector_docs") or {}
    dividend_statuses = st.session_state.get("portfolio_dividend_statuses") or {}
    preload = (
        PortfolioAnalysisPreload.from_caches(
            stock_cache, yield_cache, vector_docs, dividend_statuses
        )
        if stock_cache or yield_cache or vector_docs
        else None
    )

    with st.container(key="portfolio_snapshot", gap="xsmall"):
        render_holdings_summary(
            rows, month_paid=cached_current_month_paid_dividends(rows=rows, preload=preload)
        )
        render_portfolio_health(rows)
    if not is_demo_session():
        _render_home_actions()
    priority_alerts = st.container(border=True, gap="xsmall")

    labels = ["Positions", "Dividends & risk", "Allocation"]
    if render_history is not None:
        labels.append("History")
    tabs = st.tabs(labels)
    positions, dividends, allocation = tabs[:3]
    with positions:
        positions_table = st.container()
    with dividends:
        render_income_contributors(rows)
        risk_view = render_portfolio_clear_dividend_risk(
            rows,
            vector_docs=vector_docs,
            stock_by_symbol=stock_cache,
            yield_channels=yield_cache,
            compact=True,
            priority_container=priority_alerts,
        )
        if render_history is None:
            render_recorded_results()
    with positions_table:
        render_positions_table(
            rows, priority_by_symbol=risk_view.priority_by_symbol if risk_view is not None else None
        )
    with allocation:
        render_sector_exposure(
            rows, vector_docs=vector_docs, stock_by_symbol=stock_cache, compact=True
        )
    if render_history is not None:
        with tabs[3]:
            render_recorded_results()
            render_history()

    render_portfolio_section_nav(include_home=False)

    with st.expander("Look up an S&P 500 stock", expanded=False):
        render_sp500_research_picker(key_prefix="main_home")

    from ui.beta_disclaimer import render_research_disclaimer
    from ui.beta_feedback import render_beta_feedback

    with st.expander("About this research view", expanded=False):
        render_research_disclaimer(compact=True)
        render_beta_feedback(page="Portfolio home", key_suffix="portfolio_home")


def render_portfolio_home_header(
    rows: list[PortfolioDetailRow] | None,
    *,
    render_history: Callable[[], None] | None = None,
) -> bool:
    from ui.portfolio_onboarding import (
        render_onboarding_banner_if_needed,
        render_onboarding_checklist,
    )
    from ui.sp500_research_picker import render_sp500_research_picker
    from ui.user_guidance import render_next_best_action_card

    ready = portfolio_data_ready()
    loaded_at = st.session_state.get("portfolio_details_time") if ready and rows else None
    render_page_header(
        "Portfolio overview", f"Snapshot {loaded_at:%d %b %H:%M}" if loaded_at else ""
    )
    render_test_user_banner()

    if not ready or not rows:
        render_portfolio_section_nav(include_home=False)
        if not is_demo_session():
            render_onboarding_checklist(expanded=True)
            render_next_best_action_card(key_prefix="nba_home")
            st.divider()
        render_sp500_research_picker(key_prefix="main_home_empty")
        render_empty_home()
        return False

    render_compact_summary(rows, render_history=render_history)
    with st.expander(
        "Getting started and examples",
        expanded=bool(st.session_state.get("portfolio_onboarding_force_expand")),
    ):
        render_onboarding_banner_if_needed()
        if not is_demo_session():
            render_next_best_action_card(key_prefix="nba_home")
            render_onboarding_checklist(expanded=False)
        render_try_it_examples(expanded=False)
    render_app_about(expanded=False)
    return True


def render_portfolio_workspace_nav() -> None:
    """Section picker for non-home portfolio views (no duplicate summary table)."""
    render_app_about(expanded=False)
    from ui.sp500_research_picker import render_sp500_research_picker

    render_sp500_research_picker(key_prefix="workspace")
    st.divider()
    render_portfolio_section_nav()
