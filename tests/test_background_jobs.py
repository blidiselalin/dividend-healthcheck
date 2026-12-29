"""Tests for background job scheduling."""
# ruff: noqa: S101

from __future__ import annotations

import time
from typing import Any
from unittest.mock import MagicMock, call, patch

import pytest

from services.background_jobs import (
    apply_completed_jobs,
    has_active_jobs,
    list_jobs,
    session_scope,
    start_job,
)


def test_start_job_runs_worker_and_applies_result() -> None:
    scope = "test-scope"
    applied = []

    def worker(progress: Any) -> Any:
        progress(0.5, "halfway")
        return {"value": 42}

    job_id = start_job("test_kind", "Test job", worker, scope=scope, dedupe=False)
    assert job_id is not None

    deadline = time.time() + 5
    while time.time() < deadline:
        jobs = list_jobs(scope=scope)
        if jobs and jobs[0].status == "done":
            break
        time.sleep(0.05)

    jobs = list_jobs(scope=scope)
    assert len(jobs) == 1
    assert jobs[0].status == "done"
    assert jobs[0].progress == 1.0

    def handler(result: Any) -> None:
        applied.append(result["value"])

    assert apply_completed_jobs({"test_kind": handler}, scope=scope) == ["test_kind"]
    assert applied == [42]
    assert jobs[0].applied is True


def test_start_job_dedupes_same_kind_concurrently(monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Event

    scope = "dedupe-scope"
    submissions_ready, finish = Barrier(2), Event()

    def capture_user() -> str:
        submissions_ready.wait(timeout=5)
        return scope

    def worker(progress: Any) -> bool:
        return finish.wait(5)

    def submit() -> str | None:
        return start_job("dup_kind", "Concurrent job", worker, scope=scope)

    monkeypatch.setattr("auth.user_context.current_user_id", capture_user)
    try:
        with ThreadPoolExecutor(max_workers=2) as threads:
            first = threads.submit(submit)
            second = threads.submit(submit)
            job_ids = [first.result(timeout=5), second.result(timeout=5)]
        assert sum(job_id is not None for job_id in job_ids) == 1
        assert has_active_jobs(scope=scope) is True
    finally:
        finish.set()


def test_schedule_yield_preload_skips_when_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_st = MagicMock()
    mock_st.session_state = {
        "portfolio_analysis_ready": True,
        "portfolio_fast_loaded": True,
        "portfolio_details_rows": [MagicMock(ticker="AAPL")],
    }
    monkeypatch.setitem(__import__("sys").modules, "streamlit", mock_st)

    from services.deferred_startup import schedule_yield_preload_if_needed

    with patch("services.deferred_startup.start_job") as start:
        schedule_yield_preload_if_needed()
        start.assert_not_called()


@pytest.mark.parametrize(
    ("admin", "auto_tasks", "history_status", "active"),
    [
        (True, True, "pending", False),
        (False, True, "pending", False),
        (True, False, "pending", False),
        (True, True, "pending", True),
        (True, True, "queued", False),
        (True, True, "running", False),
    ],
)
def test_schedule_sp500_history_coverage_uses_one_shared_job(
    monkeypatch: pytest.MonkeyPatch,
    admin: bool,
    auto_tasks: bool,
    history_status: str,
    active: bool,
) -> None:
    from services import deferred_startup

    monkeypatch.setattr("auth.user_context.is_app_admin", lambda: admin)
    monkeypatch.setattr(
        "services.background_task_prefs.auto_background_tasks_enabled", lambda: auto_tasks
    )
    history_store = MagicMock()
    monkeypatch.setattr(
        "db.postgres_market_history_store.PostgresMarketHistoryStore",
        lambda: history_store,
    )
    monkeypatch.setattr(deferred_startup, "acknowledge_jobs", lambda **kwargs: None)
    active_job = MagicMock(kind=deferred_startup.JOB_SP500_HISTORY_COVERAGE, status="running")
    monkeypatch.setattr(
        deferred_startup, "list_jobs", lambda **kwargs: [active_job] if active else []
    )
    scheduled: dict[str, Any] = {}

    def capture(*args, **kwargs):
        scheduled["args"] = args
        scheduled["kwargs"] = kwargs
        return "coverage-job"

    monkeypatch.setattr(deferred_startup, "start_job", capture)
    snapshot = {
        "snapshot_id": "run-1",
        "persisted": True,
        "membership_hash": "hash-1",
        "history_status": history_status,
        "symbols": [f"T{i:03}" for i in range(500)],
    }

    job = deferred_startup.schedule_sp500_history_coverage(snapshot)
    if not (admin and auto_tasks) or active:
        assert job is None
        assert not scheduled
        history_store.update_sp500_history_status.assert_not_called()
        return
    assert job == "coverage-job"
    history_store.update_sp500_history_status.assert_called_once_with("hash-1", status="queued")
    assert scheduled["args"][0] == deferred_startup.JOB_SP500_HISTORY_COVERAGE
    assert scheduled["kwargs"]["scope"] == "shared-market-library"
    assert scheduled["kwargs"]["admin_only"] is False
    monkeypatch.setattr(
        "services.sp500_peers_service.ensure_sp500_market_history",
        lambda symbols, progress_callback: {"requested": len(symbols), "uncovered": []},
    )
    result = scheduled["args"][2](lambda value, message: None)
    assert result == {"requested": 500, "uncovered": []}
    history_store.update_sp500_history_status.assert_has_calls(
        [
            call("hash-1", status="queued"),
            call("hash-1", status="running"),
            call(
                "hash-1",
                status="complete",
                summary={"requested": 500, "uncovered": []},
            ),
        ]
    )


def test_completed_sp500_history_coverage_is_not_scheduled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services.deferred_startup import schedule_sp500_history_coverage

    monkeypatch.setattr("auth.user_context.is_app_admin", lambda: True)
    monkeypatch.setattr(
        "services.background_task_prefs.auto_background_tasks_enabled", lambda: True
    )
    snapshot = {
        "history_status": "complete",
        "symbols": [f"T{i:03}" for i in range(500)],
    }
    with patch("services.deferred_startup.start_job") as start:
        assert schedule_sp500_history_coverage(snapshot) is None
        start.assert_not_called()


def test_session_scope_falls_back_to_local() -> None:
    with patch("auth.user_context.current_user", return_value=None):
        assert session_scope() == "local"


def test_ibkr_import_runs_in_background_and_applies_result(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    from pathlib import Path

    import streamlit as st

    from services import portfolio_broker_import_service as broker
    from services.deferred_startup import (
        JOB_IBKR_IMPORT,
        apply_background_results,
        schedule_ibkr_import,
        schedule_portfolio_refresh,
    )
    from services.portfolio_context import create_portfolio_context
    from services.portfolio_session import sync_portfolio_session_with_db

    monkeypatch.setattr(
        "services.portfolio_monthly_valuation._fetch_remote_price_series",
        lambda *_args, **_kwargs: ([], "none"),
    )
    monkeypatch.setattr("services.fx_rate_service.load_eur_usd_market_series", lambda: [])
    content = (Path(__file__).parent / "fixtures" / "ibkr_activity_sample.csv").read_text()
    preview = broker.preview_import(content)
    original_apply = broker.apply_import
    entered = threading.Event()
    release = threading.Event()
    db = tmp_path / "background_import.db"

    def delayed_apply(content: Any, *, mode: Any, progress: Any, reconcile_positions: bool) -> Any:
        progress("Waiting for test", 0.2)
        entered.set()
        assert release.wait(10)
        return original_apply(
            content,
            mode=mode,
            progress=progress,
            db_path=db,
            reconcile_positions=reconcile_positions,
        )

    monkeypatch.setattr("services.background_jobs.session_scope", lambda: "ibkr-test-success")
    monkeypatch.setattr(broker, "apply_import", delayed_apply)
    monkeypatch.setattr(st, "session_state", {"portfolio_details_rows": ["existing snapshot"]})
    monkeypatch.setattr(st, "toast", lambda *args, **kwargs: None)
    monkeypatch.setattr("services.portfolio_session.is_demo_session", lambda: False)
    monkeypatch.setattr("services.portfolio_session.invalidate_holdings_cache", lambda: None)
    refreshes: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "ui.portfolio_manage_panel.schedule_portfolio_reload", lambda **kw: refreshes.append(kw)
    )
    monkeypatch.setattr("ui.user_guidance.track_guidance_event", lambda *args, **kwargs: None)
    job_id = schedule_ibkr_import(content, mode=broker.ImportMode.REPLACE, meta=preview.meta)
    try:
        assert job_id is not None
        assert entered.wait(5)
        job = list_jobs(scope="ibkr-test-success")[-1]
        assert job.kind == JOB_IBKR_IMPORT and job.status == "running"
        assert job.progress == 0.2
        assert (
            schedule_ibkr_import(content, mode=broker.ImportMode.REPLACE, meta=preview.meta) is None
        )
        assert schedule_portfolio_refresh() is None
        sync_portfolio_session_with_db()
        assert st.session_state["portfolio_details_rows"] == ["existing snapshot"]
    finally:
        release.set()

    deadline = time.monotonic() + 10
    while job.status in ("queued", "running") and time.monotonic() < deadline:
        time.sleep(0.01)
    assert job.status == "done"
    assert apply_background_results() == [JOB_IBKR_IMPORT]
    assert len(create_portfolio_context(db_path=db).portfolio.list_holdings()) == 2
    assert st.session_state["guidance_last_import_summary"]["successful"] is True
    assert refreshes == [{"live_prices": False, "sections": ["all"]}]


def test_background_ibkr_failure_is_reported_and_refreshes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import streamlit as st

    from services.deferred_startup import (
        JOB_IBKR_IMPORT,
        apply_background_results,
        schedule_ibkr_import,
    )
    from services.portfolio_broker_import_service import ImportMode

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("database unavailable")

    monkeypatch.setattr("services.background_jobs.session_scope", lambda: "ibkr-test-failure")
    monkeypatch.setattr("services.portfolio_broker_import_service.apply_import", fail)
    monkeypatch.setattr("services.portfolio_session.invalidate_holdings_cache", lambda: None)
    monkeypatch.setattr(st, "session_state", {})
    monkeypatch.setattr(st, "toast", lambda *args, **kwargs: None)
    monkeypatch.setattr("ui.user_guidance.track_guidance_event", lambda *args, **kwargs: None)
    refreshes: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "ui.portfolio_manage_panel.schedule_portfolio_reload", lambda **kw: refreshes.append(kw)
    )
    assert schedule_ibkr_import(b"csv", mode=ImportMode.MERGE, meta=None)
    job = list_jobs(scope="ibkr-test-failure")[-1]
    deadline = time.monotonic() + 5
    while job.status in ("queued", "running") and time.monotonic() < deadline:
        time.sleep(0.01)
    assert apply_background_results() == [JOB_IBKR_IMPORT]
    assert "database unavailable" in st.session_state["pm_ibkr_import_error"]
    assert st.session_state["guidance_last_import_summary"]["failed"] is True
    assert refreshes == [{"live_prices": False, "sections": ["all"]}]


def test_progress_keeps_dashboard_rendered_while_job_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    from streamlit.testing.v1 import AppTest

    started = threading.Event()
    release = threading.Event()

    def worker(progress: Any) -> dict[str, bool]:
        progress(0.4, "Processing statement")
        started.set()
        release.wait(10)
        return {"finished": True}

    monkeypatch.setattr("services.background_jobs.session_scope", lambda: "dashboard-progress-test")
    monkeypatch.setattr("ui.sidebar_progress_panel.is_app_admin", lambda: True)
    assert start_job("ui-progress-test", "Importing", worker)
    try:
        assert started.wait(5)
        app = AppTest.from_string(
            "import streamlit as st\n"
            "from ui.sidebar_progress_panel import render_background_tasks_progress\n"
            "render_background_tasks_progress()\n"
            'st.title("Dashboard remains available")\n'
        ).run(timeout=5)
        assert not app.exception
        assert app.title[0].value == "Dashboard remains available"
        assert len(app.progress) == 1
        assert any("Processing statement" in element.value for element in app.text)
    finally:
        release.set()


def test_dashboard_keeps_holdings_visible_during_replace(monkeypatch: pytest.MonkeyPatch) -> None:
    import streamlit as st

    from ui.theme import portfolio_data_ready

    monkeypatch.setattr(st, "session_state", {"portfolio_details_rows": [object()]})
    monkeypatch.setattr("services.portfolio_session.is_demo_session", lambda: False)
    monkeypatch.setattr("services.portfolio_session.user_has_holdings_in_db", lambda: False)
    monkeypatch.setattr("services.deferred_startup._job_running", lambda kind: True)
    assert portfolio_data_ready()


def test_recent_activity_is_bounded_and_user_scoped() -> None:
    import threading

    ready = threading.Event()
    release = threading.Event()

    def worker(progress: Any) -> dict[str, bool]:
        for number in range(20):
            progress(number / 20, f"Processed T{number}")
        ready.set()
        release.wait(10)
        return {"finished": True}

    job_id = start_job("activity-test", "Activity", worker, scope="activity-owner")
    try:
        assert job_id and ready.wait(5)
        job = list_jobs(scope="activity-owner")[-1]
        assert len(job.recent_activity) == 12
        assert job.recent_activity[0] == "Processed T8"
        assert job.recent_activity[-1] == "Processed T19"
        assert not list_jobs(scope="activity-other-user")
    finally:
        release.set()


def test_completed_activity_remains_visible_briefly(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import datetime, timedelta

    from services.background_jobs import BackgroundJob
    from services.deferred_startup import visible_jobs

    job = BackgroundJob(
        id="completed-activity",
        kind="activity-test",
        label="Activity",
        status="done",
        applied=True,
        finished_at=datetime.now(),
        recent_activity=("Processed KO",),
    )
    monkeypatch.setattr("services.deferred_startup.list_jobs", lambda **kwargs: [job])
    assert visible_jobs(admin=False) == [job]
    job.finished_at = datetime.now() - timedelta(seconds=31)
    assert visible_jobs(admin=False) == []


def test_failed_import_activity_is_not_shown_as_success() -> None:
    from streamlit.testing.v1 import AppTest

    app = AppTest.from_string(
        "from services.background_jobs import BackgroundJob\n"
        "from services.deferred_startup import JOB_IBKR_IMPORT\n"
        "from ui.sidebar_progress_panel import _render_job_rows\n"
        '_render_job_rows([BackgroundJob(id="bad", kind=JOB_IBKR_IMPORT, '
        'label="Importing", status="done", result={"error": "Import failed"}, '
        'recent_activity=("Processed KO",))])\n'
    ).run()
    assert not app.exception
    assert app.error and "Import failed" in app.error[0].value
    assert not app.success
    assert any("Processed KO" in element.value for element in app.text)


def test_completed_import_keeps_issue_details_for_review(monkeypatch: pytest.MonkeyPatch) -> None:
    import streamlit as st

    from services.ibkr_activity_parser import ImportIssue, ImportIssueLevel
    from services.portfolio_broker_import_service import ImportApplyResult, ImportMode
    from ui.portfolio_manage_panel import apply_ibkr_import_result

    result = ImportApplyResult(
        mode=ImportMode.MERGE,
        holdings_upserted=1,
        trades_imported=0,
        dividends_imported=0,
        deposits_imported=0,
        symbols_touched=["KO"],
        issues=[ImportIssue(ImportIssueLevel.WARNING, "KO: shares differ", "Open Positions")],
        dividend_rows_rejected=1,
        excluded_dividends=[{"symbol": "KO", "date": "2025-04-15", "reason": "Forecast excluded"}],
    )
    session: dict[str, Any] = {}
    monkeypatch.setattr(st, "session_state", session)
    monkeypatch.setattr(st, "toast", lambda *args, **kwargs: None)
    monkeypatch.setattr("services.portfolio_session.invalidate_holdings_cache", lambda: None)
    monkeypatch.setattr(
        "ui.portfolio_manage_panel.schedule_portfolio_reload", lambda **kwargs: None
    )
    monkeypatch.setattr("ui.user_guidance.track_guidance_event", lambda *args, **kwargs: None)

    apply_ibkr_import_result({"result": result, "meta": None})

    summary = session["guidance_last_import_summary"]
    assert summary["details_available"] is True
    assert summary["issues"] == [
        {"level": "warning", "section": "Open Positions", "message": "KO: shares differ"}
    ]
    assert summary["excluded_dividends"] == result.excluded_dividends
    assert summary["warning_count"] == 2
