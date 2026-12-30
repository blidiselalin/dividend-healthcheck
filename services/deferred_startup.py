"""
Defer heavy startup work to background threads so the UI paints immediately.
"""

from __future__ import annotations

from collections.abc import Callable
from sqlite3 import Error as SQLiteError
from threading import Lock
from typing import Any

try:
    from psycopg import Error as PostgresError
except ImportError:
    PostgresError = type("PostgresError", (Exception,), {})

from services.background_jobs import (
    ProgressCallback,
    acknowledge_jobs,
    apply_completed_jobs,
    has_active_jobs,
    list_jobs,
    session_scope,
    start_job,
)
from utils.logging_config import get_logger

logger = get_logger("dividendscope.deferred")

JOB_RESEARCH_SCREEN = "research_screen"
JOB_PORTFOLIO_NEWS_ALERTS = "portfolio_news_alerts"
JOB_IBKR_IMPORT = "ibkr_import"
JOB_DIVIDEND_SYNC = "dividend_sync"
JOB_YIELD_PRELOAD = "yield_preload"
JOB_WARM_PORTFOLIO = "warm_portfolio"
JOB_LIVE_RELOAD = "live_reload"
JOB_COVERAGE_STATS = "coverage_stats"
JOB_HOURLY_UPDATE = "hourly_market_update"
JOB_HISTORY_BACKFILL = "history_backfill"
JOB_HISTORY_TABLE_SYNC = "history_table_sync"
JOB_ENSURE_SP500 = "ensure_sp500"
JOB_SP500_HISTORY_COVERAGE = "sp500_history_coverage"
JOB_ENSURE_TOP_DIVIDEND = "ensure_top_dividend"
JOB_PRICE_REFRESH = "price_refresh"
JOB_PORTFOLIO_DB_REFRESH = "portfolio_db_refresh"
JOB_FX_HISTORY = "fx_history"
JOB_DEPOSIT_VALUATIONS = "deposit_valuations"
JOB_BENCHMARK_PRICES = "benchmark_prices"
SP500_HISTORY_SCOPE = "shared-market-library"
_SP500_HISTORY_SCHEDULING_LOCK = Lock()

# Session markers: sync portfolio UI after the backend price-refresh schedule.
_UI_APPLIED_LIBRARY_PRICE_REFRESH_AT = "_ui_applied_library_price_refresh_at"
_UI_QUEUED_LIBRARY_PRICE_REFRESH_AT = "_ui_queued_library_price_refresh_at"


def apply_background_results() -> list[str]:
    """Merge completed background jobs into Streamlit session state."""
    import streamlit as st

    handlers: dict[str, Callable[[Any], None]] = {
        JOB_RESEARCH_SCREEN: _apply_research_screen,
        JOB_PORTFOLIO_NEWS_ALERTS: _apply_portfolio_news_alerts,
        JOB_IBKR_IMPORT: _apply_ibkr_import,
        JOB_DIVIDEND_SYNC: _apply_dividend_sync,
        JOB_YIELD_PRELOAD: _apply_yield_preload,
        JOB_WARM_PORTFOLIO: _apply_warm_portfolio,
        JOB_LIVE_RELOAD: _apply_live_reload,
        JOB_COVERAGE_STATS: _apply_coverage_stats,
        JOB_HOURLY_UPDATE: _apply_hourly_update,
        JOB_HISTORY_BACKFILL: _apply_history_backfill,
        JOB_HISTORY_TABLE_SYNC: _apply_history_table_sync,
        JOB_ENSURE_SP500: _apply_ensure_sp500,
        JOB_ENSURE_TOP_DIVIDEND: _apply_ensure_top_dividend,
        JOB_PRICE_REFRESH: _apply_price_refresh,
        JOB_PORTFOLIO_DB_REFRESH: _apply_portfolio_db_refresh,
        JOB_FX_HISTORY: _apply_fx_history,
        JOB_DEPOSIT_VALUATIONS: _apply_deposits_history,
        JOB_BENCHMARK_PRICES: _apply_deposits_history,
    }
    applied_kinds = apply_completed_jobs(handlers)
    if applied_kinds:
        st.session_state["_background_jobs_applied"] = True
    return applied_kinds


def _library_reload_needed() -> bool:
    import streamlit as st

    from services.portfolio_session import is_demo_session, user_has_holdings_in_db
    from services.portfolio_ui_cache import (
        _cache_path,
        cache_is_stale,
        clear_session_cache,
        market_library_latest_update,
    )

    if is_demo_session() or not user_has_holdings_in_db():
        return False
    if st.session_state.get("_portfolio_stale_cache_loaded"):
        return True
    if st.session_state.get("portfolio_details_rows"):
        return False
    if st.session_state.get("_portfolio_library_sync_done"):
        return False
    if market_library_latest_update() is None:
        return False

    cache_path = _cache_path()
    if not cache_path.is_file():
        return False
    try:
        import json

        with cache_path.open("r", encoding="utf-8") as handle:
            bundle = json.load(handle)
        return cache_is_stale(bundle)
    except (json.JSONDecodeError, OSError):
        clear_session_cache()
        return False


def schedule_fx_history(*, force: bool = False) -> str | None:
    """Fetch exchange-rate history without blocking a Streamlit rerun."""
    from services.fx_rate_service import refresh_fx_history

    def _worker(progress: ProgressCallback) -> dict[str, object]:
        return refresh_fx_history(progress, force=force)

    return start_job(JOB_FX_HISTORY, "Loading EUR/USD history", _worker)


def _apply_fx_history(result: dict[str, object]) -> None:
    # The immutable public rate series is cached by the worker process.
    logger.info("FX history available: %s observations", result.get("count", 0))


def schedule_deposits_history(*, force: bool = False) -> bool:
    """Fill saved portfolio and benchmark history in separate workers."""
    if _job_running(JOB_IBKR_IMPORT):
        return False

    def _value_portfolio(progress: ProgressCallback) -> int:
        from services.portfolio_context import create_portfolio_context
        from services.portfolio_timeline_service import backfill_monthly_portfolio_eur

        ctx = create_portfolio_context()
        updated, _issues = backfill_monthly_portfolio_eur(
            ctx,
            db_path=ctx.db_path,
            preserve_history=True,
            progress=lambda message, amount: progress(amount, message),
        )
        progress(1.0, f"Saved {updated} monthly portfolio values")
        return updated

    def _refresh_benchmarks(progress: ProgressCallback) -> int:
        from services.portfolio_benchmark_service import PortfolioBenchmarkService

        written = PortfolioBenchmarkService().refresh_benchmark_prices(
            force=force, progress=progress
        )
        count = sum(written.values())
        progress(1.0, f"Saved {count} benchmark prices")
        return count

    start_job(JOB_DEPOSIT_VALUATIONS, "Updating portfolio history", _value_portfolio)
    start_job(JOB_BENCHMARK_PRICES, "Updating benchmark prices", _refresh_benchmarks)
    return True


def _apply_deposits_history(saved: int) -> None:
    # Records are already committed by the worker and read on the next page render.
    logger.info("Deposit history refresh saved %d records", saved)


def schedule_startup_tasks(*, is_demo: bool, has_holdings: bool) -> None:
    """Queue startup jobs that should not block the first UI paint."""
    from services.background_task_prefs import auto_background_tasks_enabled

    if not auto_background_tasks_enabled() or _job_running(JOB_IBKR_IMPORT):
        return

    if is_demo or not has_holdings:
        schedule_coverage_badge_refresh()
        return

    schedule_dividend_sync_if_needed()
    if _library_reload_needed():
        schedule_library_reload_if_needed()
    else:
        schedule_portfolio_warm_if_needed()
    schedule_yield_preload_if_needed()
    schedule_stale_price_refresh_if_needed()
    schedule_coverage_badge_refresh()
    schedule_auto_backfill_if_needed()


def schedule_scheduled_price_ui_sync_if_needed() -> str | None:
    """
    Rebuild portfolio UI from the shared library after a scheduled price refresh.

    Independent of ``auto_background_tasks_enabled`` — follows the backend
    price-refresh schedule. Uses library prices (not a second Yahoo fetch)
    because the daemon / cron already updated ``current_price``.
    """
    import streamlit as st

    from services.portfolio_session import is_demo_session
    from services.price_refresh_scheduler import scheduler_status

    if is_demo_session():
        return None
    if not st.session_state.get("portfolio_details_rows"):
        return None

    status = scheduler_status()
    if not status.get("enabled"):
        return None

    last_run = status.get("last_run_at")
    applied = st.session_state.get(_UI_APPLIED_LIBRARY_PRICE_REFRESH_AT)
    queued = st.session_state.get(_UI_QUEUED_LIBRARY_PRICE_REFRESH_AT)

    needs_sync = False
    sync_token: str | None = None

    if last_run:
        if applied is None:
            # First observation this session: adopt as baseline unless the
            # daemon finished after the current portfolio snapshot.
            details_time = st.session_state.get("portfolio_details_time")
            if details_time is not None and _iso_newer_than(last_run, details_time):
                needs_sync = True
                sync_token = last_run
            else:
                st.session_state[_UI_APPLIED_LIBRARY_PRICE_REFRESH_AT] = last_run
                return None
        elif last_run != applied and last_run != queued:
            needs_sync = True
            sync_token = last_run
    else:
        # Cron / other workers may update the library without this process's
        # last_run_at. Rebuild when the session snapshot is older than the interval.
        details_time = st.session_state.get("portfolio_details_time")
        interval = int(status.get("interval_seconds") or 1800)
        if (
            details_time is not None
            and queued != "age"
            and _seconds_since(details_time) >= interval
        ):
            needs_sync = True
            sync_token = "age"

    if not needs_sync or sync_token is None:
        return None

    if (
        _job_running(JOB_LIVE_RELOAD)
        or _job_running(JOB_PORTFOLIO_DB_REFRESH)
        or _job_running(JOB_WARM_PORTFOLIO)
    ):
        return None

    st.session_state[_UI_QUEUED_LIBRARY_PRICE_REFRESH_AT] = sync_token
    job_id = schedule_portfolio_refresh(live_prices=False)
    if job_id is None:
        st.session_state.pop(_UI_QUEUED_LIBRARY_PRICE_REFRESH_AT, None)
        return None

    logger.info("Queued portfolio UI sync after scheduled library price refresh")
    return job_id


def _iso_newer_than(iso_ts: str, moment: Any) -> bool:
    from datetime import datetime

    try:
        run_at = datetime.fromisoformat(iso_ts)
    except ValueError:
        return False
    if hasattr(moment, "tzinfo") and moment.tzinfo is not None and run_at.tzinfo is None:
        run_at = run_at.replace(tzinfo=moment.tzinfo)
    try:
        return run_at > moment
    except TypeError:
        return False


def _seconds_since(moment: Any) -> float:
    from datetime import datetime

    if not hasattr(moment, "year"):
        return 0.0
    now = datetime.now(getattr(moment, "tzinfo", None))
    try:
        return max(0.0, (now - moment).total_seconds())
    except TypeError:
        return 0.0


def _mark_library_price_ui_synced() -> None:
    """Record that session prices match the latest scheduled library refresh."""
    import streamlit as st

    from services.price_refresh_scheduler import scheduler_status

    queued = st.session_state.pop(_UI_QUEUED_LIBRARY_PRICE_REFRESH_AT, None)
    last_run = scheduler_status().get("last_run_at")
    if last_run:
        st.session_state[_UI_APPLIED_LIBRARY_PRICE_REFRESH_AT] = last_run
    elif queued and queued != "age":
        st.session_state[_UI_APPLIED_LIBRARY_PRICE_REFRESH_AT] = queued
    else:
        from datetime import datetime

        st.session_state[_UI_APPLIED_LIBRARY_PRICE_REFRESH_AT] = datetime.now().isoformat(
            timespec="seconds"
        )


def schedule_dividend_sync_if_needed() -> None:
    from services.portfolio_ui_cache import should_sync_dividends_on_startup

    if not should_sync_dividends_on_startup():
        return

    def _worker(progress: ProgressCallback) -> Any:
        progress(0.05, "Scanning holdings…")
        from services.portfolio_dividend_sync_service import (
            maybe_sync_received_dividends,
        )

        stats = maybe_sync_received_dividends(progress_callback=progress)
        progress(1.0, "Dividend sync complete")
        return stats

    start_job(JOB_DIVIDEND_SYNC, "Syncing received dividends", _worker)


def schedule_forced_dividend_sync() -> None:
    """Queue a non-skippable dividend sync."""

    def _worker(progress: ProgressCallback) -> Any:
        progress(0.05, "Scanning holdings…")
        from services.portfolio_dividend_sync_service import (
            maybe_sync_received_dividends,
        )

        stats = maybe_sync_received_dividends(force=True, progress_callback=progress)
        progress(1.0, "Dividend sync complete")
        return stats

    start_job(JOB_DIVIDEND_SYNC, "Syncing received dividends", _worker)


def schedule_yield_preload_if_needed() -> None:
    import streamlit as st

    if st.session_state.get("portfolio_analysis_ready"):
        return
    if not st.session_state.get("portfolio_fast_loaded"):
        return
    if not st.session_state.get("portfolio_details_rows"):
        return

    rows = st.session_state.get("portfolio_details_rows") or []
    symbols = [row.ticker for row in rows]
    stock_cache = dict(st.session_state.get("portfolio_stock_cache") or {})
    vector_docs = dict(st.session_state.get("portfolio_vector_docs") or {})

    def _worker(progress: ProgressCallback) -> dict[str, Any]:
        from services.portfolio_ui_cache import compute_yield_preload_payload

        return compute_yield_preload_payload(
            symbols,
            stock_cache,
            vector_docs,
            progress_callback=progress,
        )

    start_job(JOB_YIELD_PRELOAD, "Loading yield charts", _worker)


def schedule_stale_price_refresh_if_needed() -> None:
    """Queue a live-price-only refresh when library quotes are stale."""
    import streamlit as st

    if not st.session_state.get("_stale_prices_pending"):
        rows = st.session_state.get("portfolio_details_rows") or []
        if not any(getattr(row, "price_stale", False) for row in rows):
            return

    if st.session_state.get("_deferred_price_refresh_scheduled"):
        return
    if not st.session_state.get("portfolio_details_rows"):
        return
    if (
        _job_running(JOB_LIVE_RELOAD)
        or _job_running(JOB_PORTFOLIO_DB_REFRESH)
        or _job_running(JOB_WARM_PORTFOLIO)
    ):
        return

    st.session_state["_deferred_price_refresh_scheduled"] = True
    st.session_state.pop("_stale_prices_pending", None)

    def _worker(progress: ProgressCallback) -> dict[str, Any]:
        from services.portfolio_ui_cache import compute_live_prices_payload

        progress(0.05, "Refreshing live prices…")
        payload = compute_live_prices_payload(progress_callback=progress)
        progress(1.0, "Prices updated")
        return payload

    start_job(JOB_LIVE_RELOAD, "Refreshing live prices", _worker)


def trigger_portfolio_load() -> str | None:
    """Manual: load or refresh portfolio rows from the shared library."""
    return schedule_portfolio_refresh(live_prices=False)


def trigger_yield_preload(*, allow_library_backfill: bool = True) -> None:
    """Manual: preload yield charts regardless of automatic-task preference."""
    import streamlit as st

    rows = st.session_state.get("portfolio_details_rows") or []
    if not rows:
        return
    if _job_running(JOB_YIELD_PRELOAD):
        return

    symbols = [row.ticker for row in rows]
    stock_cache = dict(st.session_state.get("portfolio_stock_cache") or {})
    vector_docs = dict(st.session_state.get("portfolio_vector_docs") or {})

    def _worker(progress: ProgressCallback) -> dict[str, Any]:
        from services.portfolio_ui_cache import compute_yield_preload_payload

        return compute_yield_preload_payload(
            symbols,
            stock_cache,
            vector_docs,
            progress_callback=progress,
            allow_library_backfill=allow_library_backfill,
        )

    start_job(JOB_YIELD_PRELOAD, "Loading yield charts", _worker)


def trigger_stale_price_refresh() -> None:
    """Manual: refresh holdings whose quotes are stale."""
    import streamlit as st

    st.session_state["_stale_prices_pending"] = True
    st.session_state.pop("_deferred_price_refresh_scheduled", None)
    schedule_stale_price_refresh_if_needed()


def trigger_portfolio_history_backfill() -> str | None:
    """Manual: backfill thin price/dividend history for current holdings."""
    import streamlit as st

    if _job_running(JOB_HISTORY_BACKFILL):
        return None
    rows = st.session_state.get("portfolio_details_rows") or []
    thin_symbols = [row.ticker for row in rows if getattr(row, "history_thin", False)]
    if not thin_symbols:
        thin_symbols = [row.ticker for row in rows]
    if not thin_symbols:
        return None

    limit = min(5, len(thin_symbols))
    symbols_to_backfill = thin_symbols[:limit]

    def _worker(progress: ProgressCallback) -> dict[str, Any]:
        from services.stock_history_backfill import backfill_thin_history

        return backfill_thin_history(
            limit=limit,
            symbols=symbols_to_backfill,
            progress_callback=progress,
            prioritize_portfolio=True,
        )

    return start_job(
        JOB_HISTORY_BACKFILL,
        "Updating history for portfolio holdings",
        _worker,
        admin_only=False,
    )


def schedule_portfolio_warm_if_needed() -> None:
    import streamlit as st

    from services.portfolio_session import is_demo_session, user_has_holdings_in_db

    if st.session_state.get("portfolio_details_rows"):
        return
    if is_demo_session() or not user_has_holdings_in_db():
        return
    if has_active_jobs(scope=session_scope()) and _job_running(JOB_WARM_PORTFOLIO):
        return

    def _worker(progress: ProgressCallback) -> dict[str, Any]:
        progress(0.05, "Loading holdings from library…")
        from services.portfolio_ui_cache import compute_fast_portfolio_payload

        payload = compute_fast_portfolio_payload(progress_callback=progress)
        progress(1.0, "Portfolio loaded")
        return payload

    start_job(JOB_WARM_PORTFOLIO, "Loading portfolio", _worker)


def schedule_portfolio_news_alerts() -> str | None:
    """Run a user-requested news scan in the current portfolio's scope."""
    import streamlit as st

    from auth.user_context import current_user_id
    from services.portfolio_session import is_demo_session

    if not current_user_id() or is_demo_session() or _job_running(JOB_IBKR_IMPORT):
        return None

    yield_channels = dict(st.session_state.get("portfolio_yield_cache") or {})

    def _worker(progress: ProgressCallback) -> Any:
        from db.cursor_alert_credentials import CursorCredentialError, load_cursor_key
        from services.portfolio_news_alerts import scan_portfolio_news

        try:
            key = load_cursor_key()
        except CursorCredentialError:
            key = None
        if not key:
            raise RuntimeError("Ask an administrator to configure the Cursor API key.")
        return scan_portfolio_news(key, progress, yield_channels=yield_channels)

    return start_job(JOB_PORTFOLIO_NEWS_ALERTS, "Reviewing portfolio news", _worker)


def _apply_portfolio_news_alerts(result: Any) -> None:
    import streamlit as st

    from ui.session_keys import PORTFOLIO_NEWS_SCAN_KEY

    st.session_state[PORTFOLIO_NEWS_SCAN_KEY] = result


def schedule_research_screen(
    *, target: Any, review_limit: int, shortlist_size: int = 10
) -> str | None:
    """Refresh the S&P snapshot and optionally review eligible stocks in the background."""
    import uuid

    run_id = uuid.uuid4().hex

    def _worker(progress: ProgressCallback) -> dict[str, Any]:
        import hashlib

        from services.research_screen import prepare_sp500_screen, run_screen, screen_prompt

        candidates, report = prepare_sp500_screen(on_progress=progress)
        if target is None:
            report["model_review_enabled"] = False
            progress(1.0, f"Pre-screened {len(candidates)} eligible S&P stocks")
            return report

        prompt_fingerprint = hashlib.sha256(screen_prompt().encode("utf-8")).hexdigest()[:16]
        selected = candidates[: max(0, review_limit)]
        progress(
            0.1, f"Pre-screened {len(candidates)} eligible S&P stocks; reviewing {len(selected)}…"
        )
        from datetime import date

        rows, failures = run_screen(
            selected,
            target=target,
            as_of=date.fromisoformat(report["as_of_date"]),
            max_results=shortlist_size,
            on_progress=lambda done, total, symbol: progress(
                0.1 + 0.9 * done / max(total, 1), f"Reviewing {symbol} · {done}/{total} complete"
            ),
        )
        not_attempted = sum(reason.startswith("Not reviewed:") for reason in failures.values())
        attempted = len(selected) - not_attempted
        report.update(
            {
                "run_id": run_id,
                "shortlist_size": shortlist_size,
                "selected_count": len(selected),
                "attempted_count": attempted,
                "successful_count": attempted - (len(failures) - not_attempted),
                "failures": failures,
                "rows": rows,
                "model_kind": target.kind,
                "model_name": target.model,
                "prompt_fingerprint": prompt_fingerprint,
                "prescreen_version": "1",
            }
        )
        return report

    return start_job(JOB_RESEARCH_SCREEN, "Screening S&P 500", _worker)


def _apply_research_screen(result: dict[str, Any]) -> None:
    import streamlit as st

    from ui.session_keys import RESEARCH_SCREEN_RESULT_KEY, SP500_HISTORY_JOB_KEY

    st.session_state["research_screen_report"] = result
    symbols = result.get("symbols") or []
    source = result.get("constituent_source") or ""
    if len(symbols) >= 500 and (
        result.get("constituents_live") or source.startswith("Recent cache")
    ):
        try:
            from datetime import datetime

            from db.connection import use_cloud_sql
            from db.postgres_market_history_store import PostgresMarketHistoryStore

            if use_cloud_sql():
                snapshot = PostgresMarketHistoryStore().record_sp500_constituent_snapshot(
                    symbols,
                    source=source,
                    source_updated_at=datetime.fromisoformat(result["snapshot_at"]),
                )
                st.session_state["_research_screen_sp500_snapshot"] = snapshot
                job_id = schedule_sp500_history_coverage(snapshot)
                if job_id:
                    st.session_state[SP500_HISTORY_JOB_KEY] = (snapshot["membership_hash"], job_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not save S&P 500 membership: %s", type(exc).__name__)
    if result.get("successful_count", 0) > 0:
        st.session_state[RESEARCH_SCREEN_RESULT_KEY] = result.get("rows") or []
        st.session_state["research_screen_result_report"] = result


def schedule_ibkr_import(
    content: str | bytes,
    *,
    mode: Any,
    meta: Any,
    reconcile_positions: bool = False,
) -> str | None:
    """Apply an uploaded statement off the UI thread, with per-user job progress."""
    if has_active_jobs():
        return None

    def _worker(progress: ProgressCallback) -> dict[str, Any]:
        from services.portfolio_broker_import_service import apply_import

        try:
            result = apply_import(
                content,
                mode=mode,
                reconcile_positions=reconcile_positions,
                progress=lambda message, value: progress(value, message),
            )
            return {"result": result, "meta": meta}
        except Exception as exc:  # noqa: BLE001
            logger.exception("IBKR import failed")
            return {"error": str(exc), "meta": meta}

    return start_job(JOB_IBKR_IMPORT, "Importing IBKR statement", _worker)


def _apply_ibkr_import(result: dict[str, Any]) -> None:
    from ui.portfolio_manage_panel import apply_ibkr_import_result

    apply_ibkr_import_result(result)


def schedule_portfolio_refresh(*, live_prices: bool = False) -> str | None:
    """
    Queue a portfolio reload after DB edits or fingerprint drift.

    Fast (library) reload by default; ``live_prices=True`` fetches live quotes + charts.
    """
    if _job_running(JOB_IBKR_IMPORT):
        return None
    if live_prices:
        if _job_running(JOB_PORTFOLIO_DB_REFRESH) or _job_running(JOB_WARM_PORTFOLIO):
            return None
        return _start_live_reload_job(label="Refreshing live prices")

    if (
        _job_running(JOB_LIVE_RELOAD)
        or _job_running(JOB_WARM_PORTFOLIO)
        or _job_running(JOB_PORTFOLIO_DB_REFRESH)
    ):
        return None

    def _worker(progress: ProgressCallback) -> dict[str, Any]:
        progress(0.05, "Reading holdings from database…")
        from services.portfolio_ui_cache import compute_fast_portfolio_payload

        payload = compute_fast_portfolio_payload(progress_callback=progress)
        progress(1.0, "Portfolio updated")
        return payload

    return start_job(
        JOB_PORTFOLIO_DB_REFRESH,
        "Updating portfolio",
        _worker,
    )


def _start_live_reload_job(*, label: str = "Refreshing portfolio") -> str | None:
    def _worker(progress: ProgressCallback) -> dict[str, Any]:
        progress(0.05, "Fetching live prices…")
        from services.portfolio_ui_cache import compute_live_portfolio_payload

        payload = compute_live_portfolio_payload(progress_callback=progress)
        progress(1.0, "Live reload complete")
        return payload

    return start_job(JOB_LIVE_RELOAD, label, _worker)


def schedule_library_reload_if_needed() -> None:
    if not _library_reload_needed():
        return

    _start_live_reload_job(label="Refreshing after library update")


def schedule_coverage_badge_refresh() -> None:
    import streamlit as st

    status = st.session_state.get("market_db_status") or {}
    if status.get("sp500_coverage") is not None:
        return
    doc_count = int(status.get("document_count") or 0)
    if doc_count <= 0:
        return

    def _worker(progress: ProgressCallback) -> dict[str, Any]:
        progress(0.1, "Counting S&P coverage…")
        from services.sp500_peers_service import coverage_stats

        return coverage_stats()

    start_job(JOB_COVERAGE_STATS, "Updating library stats", _worker)


def schedule_auto_backfill_if_needed() -> str | None:
    """
    Auto-trigger a small backfill job when portfolio holdings have thin history.

    Unlike the admin-triggered ``schedule_history_backfill()``, this runs for any
    authenticated user and uses a small batch limit (5 symbols) so it does not
    compete with other startup tasks.  Controlled by ``AUTO_BACKFILL_ON_LOAD``
    (``DIVIDENDSCOPE_AUTO_BACKFILL_ON_LOAD=0`` to disable).
    """
    import streamlit as st

    from config import AUTO_BACKFILL_ON_LOAD

    if not AUTO_BACKFILL_ON_LOAD:
        return None
    if _job_running(JOB_HISTORY_BACKFILL):
        return None
    # Only run after the portfolio rows are available so we can inspect them.
    rows = st.session_state.get("portfolio_details_rows") or []
    thin_symbols = [row.ticker for row in rows if getattr(row, "history_thin", False)]
    if not thin_symbols:
        return None

    limit = min(5, len(thin_symbols))
    symbols_to_backfill = thin_symbols[:limit]

    def _worker(progress: ProgressCallback) -> dict[str, Any]:
        from services.stock_history_backfill import backfill_thin_history

        return backfill_thin_history(
            limit=limit,
            symbols=symbols_to_backfill,
            progress_callback=progress,
            prioritize_portfolio=True,
        )

    logger.info(
        "Auto-backfill scheduled for %d thin-history holding(s): %s",
        len(symbols_to_backfill),
        ", ".join(symbols_to_backfill),
    )
    return start_job(
        JOB_HISTORY_BACKFILL,
        "Updating history for portfolio holdings",
        _worker,
        admin_only=False,
    )


def schedule_history_backfill(*, limit: int = 40) -> str | None:
    """Admin-triggered backfill for thin price/dividend history."""
    from auth.user_context import is_app_admin

    if not is_app_admin():
        return None

    def _worker(progress: ProgressCallback) -> dict[str, Any]:
        from services.stock_history_backfill import backfill_thin_history

        return backfill_thin_history(limit=limit, progress_callback=progress)

    return start_job(
        JOB_HISTORY_BACKFILL,
        "Backfilling price/dividend history",
        _worker,
        admin_only=True,
    )


def schedule_history_table_sync(*, limit: int = 200) -> str | None:
    """Admin-triggered JSONB → normalized history table sync."""
    from auth.user_context import is_app_admin

    if not is_app_admin():
        return None

    def _worker(progress: ProgressCallback) -> dict[str, Any]:
        from db.postgres_market_history_store import PostgresMarketHistoryStore

        progress(0.05, "Finding symbols pending history sync…")
        stats = PostgresMarketHistoryStore().sync_pending_from_jsonb(limit=limit)
        progress(1.0, f"Synced {stats.get('synced', 0)} symbols")
        return stats

    return start_job(
        JOB_HISTORY_TABLE_SYNC,
        "Syncing history tables",
        _worker,
        admin_only=True,
    )


def schedule_hourly_market_update(*, enrich_limit: int = 40) -> str | None:
    """Admin-triggered hourly market refresh (prices + stale enrich)."""
    from auth.user_context import is_app_admin

    if not is_app_admin():
        return None

    def _worker(progress: ProgressCallback) -> dict[str, Any]:
        from services.hourly_market_update import run_hourly_market_update

        progress(0.05, "Refreshing prices…")
        summary = run_hourly_market_update(enrich_limit=enrich_limit)
        progress(1.0, "Market update complete")
        return summary

    return start_job(
        JOB_HOURLY_UPDATE,
        "Updating shared stock library",
        _worker,
        admin_only=True,
    )


def schedule_ensure_sp500(
    *, limit: int | None = None, symbols: list[str] | None = None
) -> str | None:
    """Admin-triggered ingest of missing S&P 500 symbols into analysed stocks."""
    from auth.user_context import is_app_admin

    if not is_app_admin():
        return None

    def _worker(progress: ProgressCallback) -> dict[str, Any]:
        from services.sp500_peers_service import (
            coverage_stats,
            ensure_sp500_in_vectordb,
        )

        def _cb(msg: str, current: int, total: int) -> None:
            progress(current / total if total else 0.05, msg)

        stats = ensure_sp500_in_vectordb(limit=limit, symbols=symbols, progress_callback=_cb)
        stats["coverage"] = coverage_stats(force=True)
        progress(1.0, "S&P 500 ingest complete")
        return stats

    return start_job(
        JOB_ENSURE_SP500,
        "Ensuring S&P 500 in library",
        _worker,
        admin_only=True,
    )


def schedule_sp500_history_coverage(snapshot: dict[str, Any]) -> str | None:
    """Backfill the S&P snapshot's shared history after an administrator opts in."""
    from auth.user_context import is_app_admin
    from services.background_task_prefs import auto_background_tasks_enabled

    if not auto_background_tasks_enabled() or not is_app_admin():
        return None

    symbols = list(snapshot.get("symbols") or [])
    membership_hash = str(snapshot.get("membership_hash") or "")
    if len(symbols) < 500:
        return None
    if snapshot.get("history_status") in {"complete", "partial"}:
        return None

    if snapshot.get("persisted"):
        from db.postgres_market_history_store import PostgresMarketHistoryStore

        history_store = PostgresMarketHistoryStore()
    else:
        history_store = None

    def _worker(progress: ProgressCallback) -> dict[str, Any]:
        from services.sp500_peers_service import ensure_sp500_market_history

        try:
            if history_store and membership_hash:
                history_store.update_sp500_history_status(membership_hash, status="running")
            result = ensure_sp500_market_history(symbols, progress_callback=progress)
            status = "complete" if not result["uncovered"] else "partial"
            if history_store and membership_hash:
                history_store.update_sp500_history_status(
                    membership_hash, status=status, summary=result
                )
            return result
        except Exception as exc:
            if history_store and membership_hash:
                history_store.update_sp500_history_status(
                    membership_hash,
                    status="failed",
                    summary={"error": str(exc)},
                )
            raise

    # A saved queued or running status can outlive the in-process worker.
    with _SP500_HISTORY_SCHEDULING_LOCK:
        if any(
            job.kind == JOB_SP500_HISTORY_COVERAGE
            for job in list_jobs(scope=SP500_HISTORY_SCOPE, include_finished=False)
        ):
            return None
        acknowledge_jobs(statuses=("done", "error"), scope=SP500_HISTORY_SCOPE)
        if history_store and membership_hash:
            history_store.update_sp500_history_status(membership_hash, status="queued")
        return start_job(
            JOB_SP500_HISTORY_COVERAGE,
            "Ensuring S&P 500 price and dividend history",
            _worker,
            admin_only=False,
            scope=SP500_HISTORY_SCOPE,
        )


def schedule_ensure_top_dividend(*, limit: int | None = None) -> str | None:
    """Admin-triggered ingest of missing top-100 dividend symbols."""
    from auth.user_context import is_app_admin

    if not is_app_admin():
        return None

    def _worker(progress: ProgressCallback) -> dict[str, Any]:
        from services.sp500_peers_service import (
            ensure_top_dividend_in_vectordb,
            top_dividend_coverage_stats,
        )

        def _cb(msg: str, current: int, total: int) -> None:
            progress(current / total if total else 0.05, msg)

        stats = ensure_top_dividend_in_vectordb(limit=limit, progress_callback=_cb)
        stats["coverage"] = top_dividend_coverage_stats(force=True)
        progress(1.0, "Top dividend ingest complete")
        return stats

    return start_job(
        JOB_ENSURE_TOP_DIVIDEND,
        "Ensuring top dividend tickers",
        _worker,
        admin_only=True,
    )


def schedule_price_refresh() -> str | None:
    """On-demand price refresh for all library symbols (background thread)."""
    from auth.user_context import is_app_admin

    if not is_app_admin():
        return None

    def _worker(progress: ProgressCallback) -> dict[str, Any]:
        from services.price_refresh_scheduler import run_price_refresh_once

        progress(0.1, "Fetching live prices…")
        stats = run_price_refresh_once()
        progress(1.0, "Price refresh complete")
        return stats

    return start_job(
        JOB_PRICE_REFRESH,
        "Refreshing live prices",
        _worker,
        admin_only=True,
    )


def visible_jobs(*, admin: bool) -> list[Any]:
    from datetime import datetime, timedelta

    jobs = list_jobs(include_finished=True)
    recent_cutoff = datetime.now() - timedelta(seconds=30)
    visible = []
    for job in jobs:
        if job.admin_only and not admin:
            continue
        if (
            job.status in ("queued", "running")
            or job.status == "done"
            and (not job.applied or bool(job.finished_at and job.finished_at >= recent_cutoff))
            or job.status == "error"
            and job.finished_at
            and not job.applied
        ):
            visible.append(job)
    return visible[-6:]


def _job_running(kind: str) -> bool:
    return any(
        job.kind == kind and job.status in ("queued", "running")
        for job in list_jobs(include_finished=False)
    )


def _apply_dividend_sync(result: Any) -> None:
    if result is None:
        return
    import streamlit as st

    receipts_updated = getattr(result, "receipts_updated", 0)
    pay_fixes = getattr(result, "pay_dates_corrected", 0)
    logger.info(
        (
            "Background dividend sync: holdings=%s, receipts_added=%s, "
            "receipts_updated=%s, pay_date_fixes=%s"
        ),
        getattr(result, "holdings_scanned", "?"),
        getattr(result, "receipts_added", "?"),
        receipts_updated,
        pay_fixes,
    )
    for key in ("_month_paid_cache", "_month_paid_cache_day", "_month_paid_cache_fp"):
        st.session_state.pop(key, None)
    try:
        from utils.portfolio_db import (
            compute_portfolio_db_fingerprint,
            invalidate_portfolio_db_fingerprint_cache,
        )

        invalidate_portfolio_db_fingerprint_cache()
        st.session_state["_portfolio_db_fingerprint"] = compute_portfolio_db_fingerprint(
            use_cache=False
        )
    except (SQLiteError, PostgresError, OSError) as exc:
        logger.debug("Could not refresh portfolio fingerprint after dividend sync: %s", exc)


def _apply_yield_preload(result: dict[str, Any]) -> None:
    import streamlit as st

    from services.portfolio_analysis_preload import PortfolioAnalysisPreload
    from services.portfolio_ui_cache import save_session_cache
    from ui.portfolio_risk_panel import store_portfolio_payload

    rows = st.session_state.get("portfolio_details_rows") or []
    if not rows:
        return
    preload = PortfolioAnalysisPreload.from_caches(
        result.get("stock_data") or {},
        result.get("yield_channels") or {},
        result.get("vector_docs") or {},
        result.get("dividend_statuses") or {},
    )
    store_portfolio_payload(rows, preload, loaded_at=st.session_state.get("portfolio_details_time"))
    st.session_state.pop("portfolio_fast_loaded", None)
    save_session_cache(force=True)
    try:
        from ui.portfolio_risk_panel import _rebuild_attention_from_session

        _rebuild_attention_from_session()
    except (ImportError, AttributeError, KeyError) as exc:
        logger.debug("Risk watchlist rebuild after yield preload skipped: %s", exc)


def _apply_portfolio_db_refresh(result: dict[str, Any]) -> None:
    import streamlit as st

    from services.portfolio_ui_cache import save_session_cache
    from ui.portfolio_risk_panel import store_portfolio_payload

    rows = result.get("rows") or []
    preload = result.get("preload")
    if not rows or preload is None:
        return
    store_portfolio_payload(
        rows,
        preload,
        analysis_ready=bool(result.get("analysis_ready")),
    )
    if result.get("fast_loaded"):
        st.session_state["portfolio_fast_loaded"] = True
    try:
        from utils.portfolio_db import (
            compute_portfolio_db_fingerprint,
            invalidate_portfolio_db_fingerprint_cache,
        )

        invalidate_portfolio_db_fingerprint_cache()
        st.session_state["_portfolio_db_fingerprint"] = compute_portfolio_db_fingerprint(
            use_cache=False
        )
    except (SQLiteError, PostgresError, OSError) as exc:
        logger.debug("Could not store fingerprint after DB refresh: %s", exc)
    save_session_cache(force=True)
    _mark_library_price_ui_synced()
    from services.background_task_prefs import auto_background_tasks_enabled

    if auto_background_tasks_enabled():
        schedule_yield_preload_if_needed()
    logger.info("Background portfolio DB refresh: %d holdings", len(rows))


def _apply_warm_portfolio(result: dict[str, Any]) -> None:
    import streamlit as st

    from ui.portfolio_risk_panel import store_portfolio_payload

    rows = result.get("rows") or []
    preload = result.get("preload")
    if not rows or preload is None:
        return
    store_portfolio_payload(
        rows,
        preload,
        analysis_ready=bool(result.get("analysis_ready")),
    )
    if result.get("fast_loaded"):
        st.session_state["portfolio_fast_loaded"] = True
    _mark_library_price_ui_synced()
    logger.info("Background warm portfolio: %d holdings", len(rows))


def _apply_live_reload(result: dict[str, Any]) -> None:
    import streamlit as st

    from services.portfolio_analysis_preload import PortfolioAnalysisPreload
    from services.portfolio_ui_cache import save_session_cache
    from ui.portfolio_risk_panel import refresh_portfolio_risks, store_portfolio_payload

    rows = result.get("rows") or []
    preload = result.get("preload")
    if not rows or preload is None:
        return

    if result.get("prices_only"):
        existing_yield = st.session_state.get("portfolio_yield_cache") or {}
        existing_docs = st.session_state.get("portfolio_vector_docs") or {}
        merged_preload = PortfolioAnalysisPreload(
            stock_data={
                **dict(st.session_state.get("portfolio_stock_cache") or {}),
                **preload.stock_data,
            },
            yield_channels=existing_yield,
            vector_docs={**existing_docs, **preload.vector_docs},
            dividend_statuses={
                **dict(st.session_state.get("portfolio_dividend_statuses") or {}),
                **dict(preload.dividend_statuses or {}),
            },
        )
        store_portfolio_payload(
            rows,
            merged_preload,
            analysis_ready=bool(st.session_state.get("portfolio_analysis_ready")),
        )
        refresh_portfolio_risks(force=False)
        save_session_cache(force=True)
        _mark_library_price_ui_synced()
        logger.info("Background price refresh: %d holdings", len(rows))
        return

    analysis_ready = bool(result.get("analysis_ready", True))
    store_portfolio_payload(rows, preload, analysis_ready=analysis_ready)
    refresh_portfolio_risks(force=True, rows=rows, preload=preload)
    st.session_state["_portfolio_library_sync_done"] = True
    st.session_state.pop("portfolio_fast_loaded", None)
    st.session_state.pop("_portfolio_stale_cache_loaded", None)
    try:
        from utils.portfolio_db import (
            compute_portfolio_db_fingerprint,
            invalidate_portfolio_db_fingerprint_cache,
        )

        invalidate_portfolio_db_fingerprint_cache()
        st.session_state["_portfolio_db_fingerprint"] = compute_portfolio_db_fingerprint(
            use_cache=False
        )
    except (SQLiteError, PostgresError, OSError) as exc:
        logger.debug("Could not store fingerprint after live reload: %s", exc)
    save_session_cache(force=True)
    _mark_library_price_ui_synced()
    logger.info("Background live reload: %d holdings", len(rows))


def _apply_coverage_stats(result: dict[str, Any]) -> None:
    import streamlit as st

    status = dict(st.session_state.get("market_db_status") or {})
    status["sp500_coverage"] = result
    st.session_state["market_db_status"] = status


def _apply_history_table_sync(result: dict[str, Any]) -> None:
    import streamlit as st

    st.session_state["last_history_table_sync_summary"] = result
    try:
        from ui.market_library_cache import clear_thin_history_summary_cache

        clear_thin_history_summary_cache()
    except (ImportError, AttributeError):  # noqa: S110
        pass
    logger.info(
        "Background history table sync: synced=%s pending=%s",
        result.get("synced"),
        result.get("pending"),
    )


def _apply_history_backfill(result: dict[str, Any]) -> None:
    import streamlit as st

    st.session_state["last_history_backfill_summary"] = result
    try:
        from ui.portfolio_details_view import _load_dividend_growth

        _load_dividend_growth.clear()
    except (ImportError, AttributeError):  # noqa: S110
        pass
    try:
        from ui.market_library_cache import clear_thin_history_summary_cache

        clear_thin_history_summary_cache()
    except (ImportError, AttributeError):  # noqa: S110
        pass
    logger.info(
        "Background history backfill: enriched=%s ready=%s",
        result.get("enriched"),
        result.get("ready_after"),
    )


def _apply_hourly_update(result: dict[str, Any]) -> None:
    import streamlit as st

    st.session_state["last_hourly_update_summary"] = result
    enrich = (result or {}).get("enrich") or {}
    logger.info(
        "Background hourly update: enriched=%s processed=%s",
        enrich.get("enriched"),
        enrich.get("processed"),
    )


def _apply_ensure_sp500(result: dict[str, Any]) -> None:
    import streamlit as st

    from services.shared_market_db import reset_shared_vector_store_cache

    st.session_state["last_ensure_sp500_summary"] = result
    reset_shared_vector_store_cache()
    coverage = (result or {}).get("coverage")
    if coverage:
        status = dict(st.session_state.get("market_db_status") or {})
        status["sp500_coverage"] = coverage
        st.session_state["market_db_status"] = status
    logger.info(
        "Background ensure S&P 500: created=%s errors=%s",
        (result or {}).get("created"),
        (result or {}).get("errors"),
    )


def _apply_ensure_top_dividend(result: dict[str, Any]) -> None:
    import streamlit as st

    from services.shared_market_db import reset_shared_vector_store_cache

    st.session_state["last_ensure_top_dividend_summary"] = result
    reset_shared_vector_store_cache()
    coverage = (result or {}).get("coverage")
    if coverage:
        status = dict(st.session_state.get("market_db_status") or {})
        status["top_dividend_coverage"] = coverage
        st.session_state["market_db_status"] = status
    logger.info(
        "Background ensure top dividend: created=%s errors=%s",
        (result or {}).get("created"),
        (result or {}).get("errors"),
    )


def _apply_price_refresh(result: dict[str, Any]) -> None:
    import streamlit as st

    st.session_state["last_price_refresh_summary"] = result
    # Library quotes just updated — rebuild portfolio UI from the library.
    st.session_state.pop(_UI_APPLIED_LIBRARY_PRICE_REFRESH_AT, None)
    st.session_state.pop(_UI_QUEUED_LIBRARY_PRICE_REFRESH_AT, None)
    if st.session_state.get("portfolio_details_rows") and not (
        _job_running(JOB_LIVE_RELOAD)
        or _job_running(JOB_PORTFOLIO_DB_REFRESH)
        or _job_running(JOB_WARM_PORTFOLIO)
    ):
        from services.price_refresh_scheduler import scheduler_status

        last_run = scheduler_status().get("last_run_at") or "admin"
        st.session_state[_UI_QUEUED_LIBRARY_PRICE_REFRESH_AT] = last_run
        job_id = schedule_portfolio_refresh(live_prices=False)
        if job_id is None:
            st.session_state.pop(_UI_QUEUED_LIBRARY_PRICE_REFRESH_AT, None)
    logger.info(
        "Background price refresh: updated=%s skipped=%s errors=%s",
        (result or {}).get("updated"),
        (result or {}).get("skipped"),
        (result or {}).get("errors"),
    )
