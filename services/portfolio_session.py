"""
Keep Streamlit portfolio UI state aligned with the current user's holdings.
"""

from __future__ import annotations

import time
from pathlib import Path

from utils.logging_config import get_logger
from utils.portfolio_db import (
    compute_portfolio_db_fingerprint,
    invalidate_portfolio_db_fingerprint_cache,
)

logger = get_logger("dividendscope.portfolio")

# Per-user TTL cache for user_has_holdings_in_db() so repeated calls within the
# same Streamlit render cycle (6-8 are typical) only hit the DB once.
_HOLDINGS_CACHE: dict[str, tuple[bool, float]] = {}
_HOLDINGS_CACHE_TTL: float = 5.0  # seconds

_PORTFOLIO_DB_FINGERPRINT_KEY = "_portfolio_db_fingerprint"
_PORTFOLIO_DB_REFRESHING_KEY = "_portfolio_db_refreshing"


def _holdings_cache_key() -> str:
    try:
        from auth.user_context import current_user_id

        uid = current_user_id()
        # "local" is the unauthenticated sentinel — fall through to DB-path key
        # so test fixtures with different tmp paths don't share the same cache entry.
        if uid and uid != "local":
            return str(uid)
    except (ImportError, AttributeError):
        pass
    # Unauthenticated / local mode: key on the actual DB path.
    try:
        return str(resolve_current_portfolio_db())
    except ImportError:
        return "local"


def invalidate_holdings_cache() -> None:
    """Drop the cached holdings-count so the next call re-queries the DB."""
    key = _holdings_cache_key()
    _HOLDINGS_CACHE.pop(key, None)
    invalidate_portfolio_db_fingerprint_cache()


def reset_portfolio_view_state() -> None:
    """Clear session snapshot, disk UI cache, and fingerprint after DB mutations."""
    invalidate_holdings_cache()
    try:
        from services.portfolio_ui_cache import clear_session_cache

        clear_session_cache()
    except ImportError:
        pass
    try:
        import streamlit as st

        from auth.user_context import clear_portfolio_session_state

        clear_portfolio_session_state()
        st.session_state.pop("_portfolio_db_fingerprint", None)
    except Exception:  # noqa: S110
        pass


def is_demo_session() -> bool:
    """True only for the configured test/demo user."""
    try:
        from auth.test_user import is_test_user, test_user_session_active
        from auth.user_context import current_user

        user = current_user()
        return bool(user and test_user_session_active() and is_test_user(user))
    except (ImportError, AttributeError):
        return False


def resolve_current_portfolio_db() -> Path:
    from auth.user_context import resolve_portfolio_db_path

    return resolve_portfolio_db_path()


def user_has_holdings_in_db() -> bool:
    key = _holdings_cache_key()
    now = time.monotonic()
    cached = _HOLDINGS_CACHE.get(key)
    if cached is not None and (now - cached[1]) < _HOLDINGS_CACHE_TTL:
        return cached[0]

    from utils.portfolio_db import holding_count

    result = holding_count(resolve_current_portfolio_db()) > 0
    _HOLDINGS_CACHE[key] = (result, now)
    return result


def _clear_stale_session_when_empty() -> None:
    """Drop cached UI rows when the portfolio DB has no holdings."""
    if user_has_holdings_in_db():
        _prune_stale_session_symbols()
        return

    try:
        import streamlit as st
    except ImportError:
        return

    from auth.user_context import clear_portfolio_session_state
    from services.portfolio_ui_cache import clear_session_cache

    if st.session_state.get("portfolio_details_rows"):
        clear_portfolio_session_state()
    clear_session_cache()
    st.session_state.pop(_PORTFOLIO_DB_FINGERPRINT_KEY, None)


def _prune_stale_session_symbols() -> None:
    """Remove sold or dropped holdings from cached session rows and analysis."""
    try:
        import streamlit as st
    except ImportError:
        return

    rows = st.session_state.get("portfolio_details_rows")
    if not rows:
        return

    from services.portfolio_open_holdings import (
        filter_attention_summary,
        filter_open_portfolio_rows,
        open_portfolio_symbols,
        trim_preload_for_symbols,
    )
    from ui.portfolio_risk_panel import SESSION_SUMMARY_KEY

    db_symbols = open_portfolio_symbols(
        db_path=resolve_current_portfolio_db(),
    )
    if not st.session_state.get("portfolio_research_mode"):
        nav_tickers = st.session_state.get("portfolio_nav_tickers")
        if nav_tickers:
            st.session_state["portfolio_nav_tickers"] = [
                symbol for symbol in nav_tickers if symbol in db_symbols
            ]
        for key in (
            "portfolio_selected_symbol",
            "portfolio_holding_nav_symbol",
            "portfolio_holdings_drill_ticker",
        ):
            if st.session_state.get(key) not in db_symbols:
                st.session_state.pop(key, None)

    filtered = filter_open_portfolio_rows(rows, allowed_symbols=db_symbols)
    if len(filtered) == len(rows):
        return

    st.session_state["portfolio_details_rows"] = filtered
    for key in ("_month_paid_cache", "_month_paid_cache_day", "_month_paid_cache_fp"):
        st.session_state.pop(key, None)
    from services.portfolio_analysis_preload import PortfolioAnalysisPreload

    preload = PortfolioAnalysisPreload.from_caches(
        st.session_state.get("portfolio_stock_cache") or {},
        st.session_state.get("portfolio_yield_cache") or {},
        st.session_state.get("portfolio_vector_docs") or {},
        st.session_state.get("portfolio_dividend_statuses") or {},
    )
    trimmed = trim_preload_for_symbols(preload, db_symbols)
    st.session_state["portfolio_stock_cache"] = trimmed.stock_data
    st.session_state["portfolio_yield_cache"] = trimmed.yield_channels
    st.session_state["portfolio_vector_docs"] = trimmed.vector_docs
    st.session_state["portfolio_dividend_statuses"] = trimmed.dividend_statuses or {}

    cached_summary = st.session_state.get(SESSION_SUMMARY_KEY)
    if cached_summary:
        from services.portfolio_attention_service import normalize_attention_summary
        from services.portfolio_risk_monitor_service import PortfolioRiskMonitorService

        summary = normalize_attention_summary(cached_summary)
        if summary is not None:
            st.session_state[SESSION_SUMMARY_KEY] = PortfolioRiskMonitorService.summary_to_store(
                filter_attention_summary(
                    summary,
                    allowed_symbols=db_symbols,
                )
            )

    try:
        from services.portfolio_ui_cache import save_session_cache

        save_session_cache(force=True)
    except ImportError:
        pass


def _portfolio_refresh_job_running() -> bool:
    from services.deferred_startup import (
        JOB_LIVE_RELOAD,
        JOB_PORTFOLIO_DB_REFRESH,
        JOB_WARM_PORTFOLIO,
        _job_running,
    )

    return any(
        _job_running(kind)
        for kind in (JOB_PORTFOLIO_DB_REFRESH, JOB_LIVE_RELOAD, JOB_WARM_PORTFOLIO)
    )


def refresh_session_if_portfolio_db_changed(*, force: bool = False) -> bool:
    """
    Queue a background portfolio reload when portfolio-local DB tables changed.

    Returns True only when a synchronous reload was performed (legacy; always False
    now that reloads run in background threads).
    """
    if is_demo_session():
        return False

    try:
        import streamlit as st
    except ImportError:
        return False

    if not user_has_holdings_in_db():
        st.session_state[_PORTFOLIO_DB_FINGERPRINT_KEY] = compute_portfolio_db_fingerprint(
            use_cache=True
        )
        return False

    if not st.session_state.get("portfolio_details_rows") and not force:
        return False

    current = compute_portfolio_db_fingerprint(use_cache=True)
    previous = st.session_state.get(_PORTFOLIO_DB_FINGERPRINT_KEY)

    if not force and previous is not None and current == previous:
        return False

    if not force and previous is None and st.session_state.get("portfolio_details_rows"):
        from data_ingestion.portfolio_store import PortfolioStore

        store = PortfolioStore(db_path=resolve_current_portfolio_db(), seed=False)
        from services.portfolio_open_holdings import open_portfolio_symbols

        db_symbols = open_portfolio_symbols(db_path=store.db_path)
        session_symbols = {
            getattr(row, "ticker", None) for row in st.session_state["portfolio_details_rows"]
        }
        session_symbols.discard(None)
        if db_symbols == session_symbols:
            st.session_state[_PORTFOLIO_DB_FINGERPRINT_KEY] = current
            return False

    if st.session_state.get(_PORTFOLIO_DB_REFRESHING_KEY):
        return False

    if _portfolio_refresh_job_running():
        return False

    st.session_state[_PORTFOLIO_DB_REFRESHING_KEY] = True
    try:
        logger.info(
            "Portfolio DB changed (fingerprint %s -> %s); scheduling background reload",
            (previous or "")[:12],
            current[:12],
        )
        from services.deferred_startup import schedule_portfolio_refresh

        schedule_portfolio_refresh(live_prices=False)
    finally:
        st.session_state.pop(_PORTFOLIO_DB_REFRESHING_KEY, None)

    return False


def sync_portfolio_session_with_db() -> None:
    """
    Align Streamlit portfolio state with the current user's DB.

    Clears stale UI when holdings were removed, and schedules a background reload
    when portfolio details changed in the database since the last session load.
    """
    if is_demo_session():
        return

    from services.deferred_startup import JOB_IBKR_IMPORT, _job_running

    if _job_running(JOB_IBKR_IMPORT):
        return
    _clear_stale_session_when_empty()
    refresh_session_if_portfolio_db_changed()
