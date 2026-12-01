"""Exchange rate source, outage recovery, and user-facing diagnostics."""

from __future__ import annotations

import io
import zipfile
from datetime import date

import pandas as pd
import pytest
import requests
from streamlit.testing.v1 import AppTest

from services import fx_rate_service as fx


def _ecb_zip() -> bytes:
    body = io.BytesIO()
    with zipfile.ZipFile(body, "w") as archive:
        archive.writestr(
            "eurofxref-hist.csv",
            "Date,USD,JPY\n2023-01-02,1.25,130\n2022-12-30,1.0666,140\n"
            "2022-12-29,N/A,140\n2022-12-28,NaN,140\n",
        )
    return body.getvalue()


def test_ecb_historical_usd_rates_are_inverted_and_sorted(monkeypatch: pytest.MonkeyPatch) -> None:
    class Response:
        content = _ecb_zip()

        def raise_for_status(self) -> None:
            pass

    monkeypatch.setattr(requests, "get", lambda *_a, **_k: Response())
    points = fx._load_ecb_series()
    assert [day for day, _ in points] == [date(2022, 12, 30), date(2023, 1, 2)]
    assert points[0][1] == pytest.approx(1 / 1.0666)
    assert points[1][1] == pytest.approx(0.8)


def test_yahoo_history_is_used_when_ecb_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    fx._load_eur_usd_market_series_cached.cache_clear()
    monkeypatch.setattr(fx, "_load_ecb_series", lambda: ())
    monkeypatch.setattr("utils.yfinance_history.YFINANCE_AVAILABLE", True)
    monkeypatch.setattr(
        "utils.yfinance_history.fetch_price_history",
        lambda *_a, **_k: pd.DataFrame({"Close": [1.25]}, index=pd.to_datetime(["2025-01-01"])),
    )
    try:
        result, source = fx._load_eur_usd_market_series_cached("2025-01-01", 1)
        assert result == ((date(2025, 1, 1), 0.8),)
        assert source == "yahoo"
    finally:
        fx._load_eur_usd_market_series_cached.cache_clear()


def test_empty_fx_fetch_retries_after_five_minutes(monkeypatch: pytest.MonkeyPatch) -> None:
    fx._load_eur_usd_market_series_cached.cache_clear()
    monkeypatch.setattr(fx, "_successful_series_day", "")
    monkeypatch.setattr(fx, "_successful_series", ())
    monkeypatch.setattr("utils.yfinance_history.YFINANCE_AVAILABLE", False)
    calls: list[int] = []
    now = [300.0]
    monkeypatch.setattr(fx.time, "time", lambda: now[0])
    monkeypatch.setattr(fx, "_load_ecb_series", lambda: calls.append(1) or ())
    try:
        assert fx.load_eur_usd_market_series() == []
        assert fx.load_eur_usd_market_series() == []
        assert len(calls) == 1
        now[0] = 600.0
        assert fx.load_eur_usd_market_series() == []
        assert len(calls) == 2
    finally:
        fx._load_eur_usd_market_series_cached.cache_clear()


def test_missing_rate_warning_identifies_month_and_explains_estimates() -> None:
    app = AppTest.from_string(
        "import pandas as pd\n"
        "from ui.portfolio_details_view import _describe_usd_history\n"
        "_describe_usd_history(pd.DataFrame([{'label': 'December 2022', "
        "'deposit_usd': None, 'portfolio_eur': 6691.84, 'portfolio_usd': None}]))\n"
    ).run()
    assert not app.exception
    assert len(app.warning) == 1 and "December 2022" in app.warning[0].value
    assert any("not broker transaction rates" in item.value for item in app.caption)


def test_ecb_is_retried_after_partial_yahoo_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    fx._load_eur_usd_market_series_cached.cache_clear()
    monkeypatch.setattr(fx, "_successful_series_day", "")
    monkeypatch.setattr(fx, "_successful_series", ())
    monkeypatch.setattr("utils.yfinance_history.YFINANCE_AVAILABLE", True)
    monkeypatch.setattr(
        "utils.yfinance_history.fetch_price_history",
        lambda *_a, **_k: pd.DataFrame({"Close": [1.25]}, index=pd.to_datetime(["2025-01-01"])),
    )
    now = [300.0]
    attempts: list[int] = []
    monkeypatch.setattr(fx.time, "time", lambda: now[0])

    def ecb_history() -> tuple[tuple[date, float], ...]:
        attempts.append(1)
        return () if len(attempts) == 1 else ((date(2020, 1, 1), 0.9),)

    monkeypatch.setattr(fx, "_load_ecb_series", ecb_history)
    try:
        assert fx.load_eur_usd_market_series() == [(date(2025, 1, 1), 0.8)]
        now[0] = 600.0
        assert fx.load_eur_usd_market_series() == [(date(2020, 1, 1), 0.9)]
        assert len(attempts) == 2
    finally:
        fx._load_eur_usd_market_series_cached.cache_clear()


def test_fx_fallback_reports_real_stages(monkeypatch: pytest.MonkeyPatch) -> None:
    fx._load_eur_usd_market_series_cached.cache_clear()
    monkeypatch.setattr(fx, "_successful_series_day", "")
    monkeypatch.setattr(fx, "_successful_series", ())
    monkeypatch.setattr(fx, "_latest_series_day", "")
    monkeypatch.setattr(fx, "_latest_series", ())
    monkeypatch.setattr(fx, "_latest_source", "none")
    monkeypatch.setattr(fx, "_last_attempt_bucket", -1)
    monkeypatch.setattr(fx, "_load_ecb_series", lambda: ())
    monkeypatch.setattr("utils.yfinance_history.YFINANCE_AVAILABLE", True)
    monkeypatch.setattr(
        "utils.yfinance_history.fetch_price_history",
        lambda *_a, **_k: pd.DataFrame({"Close": [1.25]}, index=pd.to_datetime(["2025-01-01"])),
    )
    updates: list[tuple[float, str]] = []
    try:
        result = fx.refresh_fx_history(lambda value, msg: updates.append((value, msg)))
        assert result == {"source": "yahoo", "count": 1}
        assert any("ECB unavailable; checking Yahoo" in msg for _, msg in updates)
        assert any("YAHOO: 1 rates" in msg for _, msg in updates)
        assert updates[-1][0] == 1.0
    finally:
        fx._load_eur_usd_market_series_cached.cache_clear()


def test_fx_lookup_keeps_dashboard_interactive_and_reports_progress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    import time

    import services.background_jobs as jobs
    from services.deferred_startup import JOB_FX_HISTORY

    fx._load_eur_usd_market_series_cached.cache_clear()
    for name, value in (
        ("_successful_series_day", ""),
        ("_successful_series", ()),
        ("_latest_series_day", ""),
        ("_latest_series", ()),
        ("_latest_source", "none"),
        ("_last_attempt_bucket", -1),
    ):
        monkeypatch.setattr(fx, name, value)
    monkeypatch.setattr(jobs, "session_scope", lambda: "fx-progress-test")
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def slow_ecb() -> tuple[tuple[date, float], ...]:
        fx._progress(0.15, "Contacting ECB for EUR/USD history")
        started.set()
        release.wait(timeout=5)
        finished.set()
        return ((date(2022, 12, 30), 0.9375586),)

    monkeypatch.setattr(fx, "_load_ecb_series", slow_ecb)
    app = AppTest.from_string(
        "import streamlit as st\n"
        "from ui.portfolio_details_view import _prepare_fx_history\n"
        "ready, loading = _prepare_fx_history()\n"
        "st.write('Dashboard remains available')\n"
        "st.write(f'Rates ready: {ready}')\n"
        "st.button('Other action', key='other_action')\n"
    ).run(timeout=3)
    try:
        assert not app.exception
        assert started.wait(timeout=2)
        app.run(timeout=3)
        assert not app.exception
        running = [job for job in jobs.list_jobs() if job.kind == JOB_FX_HISTORY]
        assert len(running) == 1 and running[0].status == "running"
        assert any("Contacting ECB" in entry for entry in running[0].recent_activity)
        assert app.get("progress")
        assert "Contacting ECB" in str(app.get("progress")[0].proto)
        assert any("Dashboard remains available" in item.value for item in app.markdown)
        app.button(key="other_action").click().run(timeout=3)
        assert not app.exception
        assert len([job for job in jobs.list_jobs() if job.kind == JOB_FX_HISTORY]) == 1
        release.set()
        deadline = time.monotonic() + 3
        while running[0].status in ("queued", "running") and time.monotonic() < deadline:
            time.sleep(0.01)
        assert running[0].status == "done"
        app.run(timeout=3)
        assert not app.exception
        assert any("Rates ready: True" in item.value for item in app.markdown)
        assert any("Exchange-rate history ready" in item.value for item in app.success)
    finally:
        release.set()
        assert finished.wait(timeout=3)
        assert fx._fetch_lock.acquire(timeout=3)
        fx._fetch_lock.release()
        fx._load_eur_usd_market_series_cached.cache_clear()


def test_failed_fx_lookup_offers_retry_and_recovers(monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    import services.background_jobs as jobs
    from services.deferred_startup import JOB_FX_HISTORY

    fx._load_eur_usd_market_series_cached.cache_clear()
    for name, value in (
        ("_successful_series_day", ""),
        ("_successful_series", ()),
        ("_latest_series_day", ""),
        ("_latest_series", ()),
        ("_latest_source", "none"),
        ("_last_attempt_bucket", -1),
    ):
        monkeypatch.setattr(fx, name, value)
    monkeypatch.setattr(jobs, "session_scope", lambda: "fx-retry-test")
    monkeypatch.setattr(fx, "_load_ecb_series", lambda: ())
    monkeypatch.setattr("utils.yfinance_history.YFINANCE_AVAILABLE", False)
    app = AppTest.from_string(
        "from ui.portfolio_details_view import _prepare_fx_history\n" "_prepare_fx_history()\n"
    ).run(timeout=3)
    try:
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            current = [job for job in jobs.list_jobs() if job.kind == JOB_FX_HISTORY]
            if current and current[-1].status == "error":
                break
            time.sleep(0.01)
        assert current[-1].status == "error"
        app.run(timeout=3)
        assert not app.exception
        assert any("ECB and Yahoo" in item.value for item in app.warning)
        monkeypatch.setattr(fx, "_load_ecb_series", lambda: ((date(2022, 12, 30), 0.9375586),))
        app.button(key="fx_history_retry").click().run(timeout=3)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            current = [job for job in jobs.list_jobs() if job.kind == JOB_FX_HISTORY]
            if len(current) == 2 and current[-1].status == "done":
                break
            time.sleep(0.01)
        assert len(current) == 2 and current[-1].status == "done"
        app.run(timeout=3)
        assert not app.exception
        assert any("Exchange-rate history ready" in item.value for item in app.success)
    finally:
        fx._load_eur_usd_market_series_cached.cache_clear()


def test_pending_fx_lookup_shows_loading_instead_of_failure() -> None:
    app = AppTest.from_string(
        "import pandas as pd\n"
        "from ui.portfolio_details_view import _describe_usd_history\n"
        "_describe_usd_history(pd.DataFrame([{'label': 'December 2022', "
        "'deposit_usd': None, 'portfolio_eur': 6691.84, 'portfolio_usd': None}]), loading=True)\n"
    ).run()
    assert not app.exception
    assert not app.warning
    assert any("will update" in item.value for item in app.info)


def test_other_session_can_retry_a_shared_failed_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    import services.background_jobs as jobs

    monkeypatch.setattr(jobs, "session_scope", lambda: "fx-other-user-test")
    monkeypatch.setattr(fx, "_successful_series_day", "")
    monkeypatch.setattr(fx, "_successful_series", ())
    monkeypatch.setattr(fx, "_latest_series_day", date.today().isoformat())
    monkeypatch.setattr(fx, "_latest_series", ())
    monkeypatch.setattr(fx, "_latest_source", "none")
    monkeypatch.setattr(fx, "_last_attempt_bucket", int(time.time() // 300))
    app = AppTest.from_string(
        "from ui.portfolio_details_view import _prepare_fx_history\n_prepare_fx_history()\n"
    ).run()
    assert not app.exception
    assert any("unavailable from ECB and Yahoo" in item.value for item in app.warning)
    assert app.button(key="fx_history_retry")
