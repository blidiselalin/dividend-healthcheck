"""Saved Growth lists, user isolation and time-based comparisons."""
# ruff: noqa: S101

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from services.research_screen import (
    GrowthScreenSnapshot,
    GrowthScreenSnapshotStore,
    compare_growth_screen_rows,
    growth_comparison_baseline,
)


def _report(run_id: str, run_at: str, rows: list[dict[str, str]]) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "run_at": run_at,
        "as_of_date": run_at[:10],
        "snapshot_at": run_at,
        "constituents_live": True,
        "constituent_source": "Wikipedia live fetch",
        "universe_count": 503,
        "library_count": 490,
        "eligible_count": 2,
        "selected_count": 2,
        "attempted_count": 2,
        "successful_count": 2,
        "shortlist_size": 2,
        "model_name": "test-model",
        "prompt_fingerprint": "abc123",
        "prescreen_version": "1",
        "symbols": ["AAA", "BBB"],
        "exclusions": {"MISSING": "No market document"},
        "prescreen": [],
        "failures": {},
        "rows": rows,
        "api_key": "must-never-be-saved",
    }


def test_lists_persist_are_idempotent_and_user_scoped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = {"id": "alice"}
    monkeypatch.setattr("db.connection.portfolio_user_id", lambda: user["id"])
    path = tmp_path / "portfolio.db"
    store = GrowthScreenSnapshotStore(path)
    original = _report("first-run", "2026-11-20T10:00:00+00:00", [{"ticker": "AAA", "rank": "1"}])

    first = store.save(original, name="Friday")
    duplicate = store.save(original, name="different name")
    assert duplicate == first
    assert len(store.list_snapshots()) == 1
    restored = GrowthScreenSnapshotStore(path).load("first-run")
    assert restored is not None
    assert restored["rows"] == original["rows"]
    assert restored["symbols"] == original["symbols"]
    assert "api_key" not in restored
    assert first.name == "Friday"

    user["id"] = "bob"
    assert store.list_snapshots() == []
    assert store.load("first-run") is None
    store.save(_report("first-run", "2026-11-21T10:00:00+00:00", []), name="Bob")
    assert store.list_snapshots()[0].name == "Bob"
    user["id"] = "alice"
    assert store.list_snapshots()[0].name == "Friday"


def test_cannot_save_an_entirely_failed_run(tmp_path: Path) -> None:
    store = GrowthScreenSnapshotStore(tmp_path / "portfolio.db")
    report = _report("failure", "2026-11-20T10:00:00+00:00", [])
    report["successful_count"] = 0
    with pytest.raises(ValueError, match="at least one|At least one"):
        store.save(report, name="Failed")
    assert not store.list_snapshots()


def _snap(key: str, year: int, month: int, day: int) -> GrowthScreenSnapshot:
    stamp = datetime(year, month, day, 12, tzinfo=timezone.utc)
    return GrowthScreenSnapshot(key, key, stamp, stamp)


def test_daily_weekly_monthly_baselines_use_saved_run_dates() -> None:
    current = _snap("current", 2026, 3, 31)
    daily = _snap("daily", 2026, 3, 30)
    weekly = _snap("weekly", 2026, 3, 24)
    monthly = _snap("monthly", 2026, 2, 28)
    snapshots = [monthly, current, weekly, daily]
    assert growth_comparison_baseline(snapshots, current, "previous") == daily
    assert growth_comparison_baseline(snapshots, current, "daily") == daily
    assert growth_comparison_baseline(snapshots, current, "weekly") == weekly
    assert growth_comparison_baseline(snapshots, current, "monthly") == monthly
    assert growth_comparison_baseline([current], current, "daily") is None
    with pytest.raises(ValueError, match="Unknown"):
        growth_comparison_baseline(snapshots, current, "hourly")


def test_comparison_reports_membership_rank_score_and_snapshot_prices() -> None:
    old = [
        {"ticker": "AAA", "rank": "3", "total_score": "20", "price_usd": "50"},
        {"ticker": "REMOVED", "rank": "2", "total_score": "18", "price_usd": "10"},
    ]
    new = [
        {"ticker": "AAA", "rank": "1", "total_score": "25", "price_usd": "55"},
        {"ticker": "ADDED", "rank": "2", "total_score": "19", "price_usd": "20"},
    ]
    rows = compare_growth_screen_rows(old, new)
    assert [row["ticker"] for row in rows] == ["AAA", "ADDED", "REMOVED"]
    assert [row["status"] for row in rows] == ["Retained", "Added", "Removed"]
    assert rows[0]["rank_change"] == 2
    assert rows[0]["score_change"] == 5
    assert rows[0]["price_change_pct"] == pytest.approx(10)
    assert rows[1]["rank_change"] is None


def _growth_app() -> None:
    from ui.research_screen_panel import render_research_screen

    render_research_screen()


def _screen_row(ticker: str, rank: str, price: str) -> dict[str, str]:
    return {
        "ticker": ticker,
        "rank": rank,
        "company_name": ticker,
        "sector": "Technology",
        "dividend_yield_pct": "1.2",
        "dividend_cagr_5y_pct": "8",
        "valuation_view": "Insufficient evidence",
        "total_score": "20",
        "decision_label": "Watchlist only",
        "portfolio_phase": "Phase 2",
        "source_confidence": "Medium",
        "decision_reason": "Review data",
        "key_risks": "Missing evidence",
        "price_usd": price,
    }


def test_ui_saves_and_compares_and_opens_without_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from streamlit.testing.v1 import AppTest

    from services.research_screen import LlmTarget
    from ui.session_keys import RESEARCH_SCREEN_RESULT_KEY

    monkeypatch.setattr("db.connection.portfolio_user_id", lambda: "alice")
    monkeypatch.setattr("services.portfolio_session.is_demo_session", lambda: False)
    monkeypatch.setattr("services.background_jobs.session_scope", lambda: "growth-ui-test")
    store = GrowthScreenSnapshotStore(tmp_path / "portfolio.db")
    earlier = _report("earlier", "2026-11-20T10:00:00+00:00", [_screen_row("AAA", "2", "50")])
    store.save(earlier, name="Earlier")
    later = _report("later", "2026-11-21T10:00:00+00:00", [_screen_row("AAA", "1", "55")])
    monkeypatch.setattr("ui.research_screen_panel.GrowthScreenSnapshotStore", lambda: store)
    monkeypatch.setattr(
        "ui.research_screen_panel.resolve_llm_target",
        lambda: LlmTarget("http://local", "test", "", "local"),
    )
    at = AppTest.from_function(_growth_app)
    at.session_state[RESEARCH_SCREEN_RESULT_KEY] = later["rows"]
    at.session_state["research_screen_result_report"] = later
    at.run()
    assert not at.exception
    assert at.number_input(key="research_screen_shortlist_size").value == 10
    at.text_input(key="growth_snapshot_name").set_value("Later")
    at.button(key="growth_snapshot_save").click().run()
    assert not at.exception
    assert [item.name for item in store.list_snapshots()] == ["Later", "Earlier"]
    at.selectbox(key="growth_comparison_period").set_value("Daily").run()
    assert not at.exception
    comparisons = [frame.value for frame in at.dataframe if "rank_change" in frame.value.columns]
    assert len(comparisons) == 1
    assert comparisons[0].iloc[0]["rank_change"] == 1
    assert comparisons[0].iloc[0]["price_change_pct"] == pytest.approx(10)

    monkeypatch.setattr("ui.research_screen_panel.resolve_llm_target", lambda: None)
    restored = AppTest.from_function(_growth_app).run()
    assert not restored.exception
    assert restored.selectbox(key="growth_saved_later")
    assert any("No language model is configured" in note.value for note in restored.info)


def test_user_switch_clears_growth_session_state(monkeypatch: pytest.MonkeyPatch) -> None:
    import streamlit as st

    from auth.user_context import clear_portfolio_session_state

    session = {
        "research_screen_rows": [{"ticker": "AAA"}],
        "research_screen_report": {"rows": []},
        "research_screen_result_report": {"rows": []},
        "growth_snapshot_name": "Private list",
        "growth_saved_later": "private-snapshot",
        "unrelated": True,
    }
    monkeypatch.setattr(st, "session_state", session)
    clear_portfolio_session_state()
    assert session == {"unrelated": True}


@pytest.mark.integration
@pytest.mark.usefixtures("reset_db_connection_state")
def test_postgres_migration_and_user_scoped_snapshots(
    pg_user_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from db.connection import ensure_schema, get_connection

    ensure_schema()
    user = {"id": pg_user_id}
    monkeypatch.setattr("db.connection.portfolio_user_id", lambda: user["id"])
    store = GrowthScreenSnapshotStore()
    store.save(_report("run", "2026-11-20T10:00:00+00:00", [{"ticker": "AAA"}]), name="First")
    assert store.load("run")["rows"] == [{"ticker": "AAA"}]
    user["id"] = f"{pg_user_id}-other"
    assert store.load("run") is None
    store.save(_report("run", "2026-11-21T10:00:00+00:00", []), name="Second")
    assert store.list_snapshots()[0].name == "Second"
    user["id"] = pg_user_id
    assert store.list_snapshots()[0].name == "First"
    with get_connection() as conn:
        conn.execute("DELETE FROM users WHERE id = ANY(%s)", ([pg_user_id, f"{pg_user_id}-other"],))
