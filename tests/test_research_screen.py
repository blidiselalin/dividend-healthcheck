"""Research screen selection and CSV contract."""

from __future__ import annotations

import csv
import io
import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from streamlit.testing.v1 import AppTest

from services.research_screen import (
    ASSESSMENT_COLUMNS,
    SCREEN_COLUMNS,
    LlmTarget,
    candidate_packet,
    parse_screen_csv,
    prepare_sp500_screen,
    request_screen_csv,
    resolve_llm_target,
    run_screen,
    screen_prompt,
    screen_user_message,
    validate_screen_rows,
)


def _doc(**overrides: object) -> SimpleNamespace:
    base = {
        "symbol": "MSFT",
        "name": "Microsoft",
        "exchange": "NASDAQ",
        "sector": "Technology",
        "industry": "Software",
        "market_cap": 3_000_000_000_000,
        "current_price": 400.0,
        "dividend_yield": 0.7,
        "annual_dividend": 3.0,
        "payout_ratio": 25.0,
        "fcf_payout_ratio": 30.0,
        "dividend_streak_years": 20,
        "dividend_cagr_5y": 10.0,
        "revenue_growth": 12.0,
        "earnings_growth": 14.0,
        "fcf_growth": 11.0,
        "price_return_5y": 80.0,
        "total_return_5y": 95.0,
        "pe_ratio": 30.0,
        "forward_pe": 28.0,
        "peg_ratio": 2.0,
        "ev_ebitda": 22.0,
        "roe": 35.0,
        "debt_to_equity": 0.4,
        "debt_to_ebitda": 0.8,
        "price_return_1y": 15.0,
        "fifty_two_week_high": 420.0,
        "source": SimpleNamespace(value="yahoo"),
        "last_updated": datetime.now(),
        "data_quality": 90,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _screen_documents(monkeypatch, *documents: SimpleNamespace):
    by_symbol = {doc.symbol: doc for doc in documents}
    membership = {
        "symbols": list(by_symbol),
        "source": "Wikipedia",
        "source_updated_at": datetime.now(),
    }
    monkeypatch.setattr(
        "data_ingestion.sp500_universe.fetch_sp500_constituent_snapshot", lambda: membership
    )
    monkeypatch.setattr("services.shared_market_db.load_documents", lambda symbols: by_symbol)
    return prepare_sp500_screen()[0]


def test_screen_schema_has_55_columns() -> None:
    assert len(SCREEN_COLUMNS) == 55
    assert SCREEN_COLUMNS[0] == "week_start"
    assert SCREEN_COLUMNS[-1] == "data_as_of"


def test_select_keeps_large_common_stocks_and_prefers_dividend_growth(monkeypatch) -> None:
    rows = _screen_documents(
        monkeypatch,
        _doc(symbol="SLOW", dividend_cagr_5y=2.0),
        _doc(symbol="FAST", dividend_cagr_5y=12.0),
        _doc(symbol="TINY", market_cap=500_000_000, dividend_cagr_5y=30.0),
        _doc(symbol="FUND", name="Example ETF", dividend_cagr_5y=40.0),
    )
    assert [item.symbol for item in rows] == ["FAST", "SLOW"]


def test_user_message_contains_only_supplied_tickers() -> None:
    message = screen_user_message([_doc()])
    assert "MSFT" in message
    assert "AAPL" not in message
    assert "authoritative" in message


def test_single_ticker_input_is_compact_and_does_not_repeat_financial_fields():
    message = screen_user_message([_doc(description="x" * 1500)])
    packet = json.loads(message.split("INPUT_DATA:\n", 1)[1])
    assert packet["ticker"] == "MSFT"
    assert len(packet["business_description"]) == 600
    assert "CSV_TEMPLATE" not in message
    assert message.count('"price_usd"') == 1
    with pytest.raises(ValueError, match="exactly one"):
        screen_user_message([_doc(), _doc(symbol="OTHER")])


def test_parse_screen_csv_requires_the_schema() -> None:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=list(SCREEN_COLUMNS))
    writer.writeheader()
    writer.writerow(dict.fromkeys(SCREEN_COLUMNS, "") | {"ticker": "MSFT", "rank": "1"})
    rows = parse_screen_csv(buffer.getvalue())
    assert rows[0]["ticker"] == "MSFT"
    with pytest.raises(ValueError):
        parse_screen_csv("ticker,company_name\nMSFT,Microsoft\n")


def test_local_llm_url_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DIVIDENDSCOPE_LOCAL_LLM_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("DIVIDENDSCOPE_LLM_API_URL", "https://example.invalid/v1")
    monkeypatch.setenv("HUGGINGFACE_API_KEY", "hf-test")
    target = resolve_llm_target()
    assert target is not None
    assert target.kind == "local"
    assert target.url == "http://127.0.0.1:11434/v1/chat/completions"


@pytest.mark.parametrize(
    ("cloud_url", "cloud_key", "hf_key", "expected_url", "expected_key"),
    [
        ("https://example.invalid/v1", "", "hf-test", None, None),
        ("", "cloud-test", "", None, None),
        (
            "https://example.invalid/v1",
            "cloud-test",
            "hf-test",
            "https://example.invalid/v1/chat/completions",
            "cloud-test",
        ),
        (
            "",
            "cloud-test",
            "hf-test",
            "https://router.huggingface.co/v1/chat/completions",
            "hf-test",
        ),
    ],
)
def test_model_credentials_stay_with_their_provider(
    monkeypatch, cloud_url, cloud_key, hf_key, expected_url, expected_key
):
    monkeypatch.delenv("DIVIDENDSCOPE_LOCAL_LLM_URL", raising=False)
    monkeypatch.delenv("HUGGINGFACE_API_KEY", raising=False)
    monkeypatch.setenv("DIVIDENDSCOPE_LLM_API_URL", cloud_url)
    monkeypatch.setenv("DIVIDENDSCOPE_LLM_API_KEY", cloud_key)
    monkeypatch.setenv("HF_TOKEN", hf_key)

    target = resolve_llm_target()

    if expected_url is None:
        assert target is None
    else:
        assert target is not None
        assert (target.url, target.api_key) == (expected_url, expected_key)


def _valid_row(doc=None, **overrides):
    doc = doc or _doc()
    packet = candidate_packet(doc)
    row = {column: str(packet.get(column, "")) for column in SCREEN_COLUMNS}
    today = date.today()
    row.update(
        {
            "rank": "1",
            "week_start": (today - timedelta(days=today.weekday())).isoformat(),
            "week_end": today.isoformat(),
            "portfolio_phase": "Phase 2 - Dividend Growth/Capital Gains",
            "drip_suitability": "Strong",
            "valuation_view": "Insufficient evidence",
            "historical_growth_score": "10",
            "dividend_quality_score": "16",
            "business_growth_outlook_score": "0",
            "valuation_score": "0",
            "next_period_upside_score": "0",
            "financial_strength_score": "8",
            "sector_diversification_score": "0",
            "total_score": "34",
            "decision_label": "Watchlist only",
            "source_confidence": "Medium",
            "decision_reason": "Review growth and valuation using the dated snapshot.",
            "key_risks": "Primary filing evidence and quote timestamp are unverified.",
        }
    )
    row.update(overrides)
    return row


def _csv(rows):
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=list(SCREEN_COLUMNS))
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue()


def test_compact_prompt_retains_the_screening_criteria_and_evidence_guards():
    prompt = screen_prompt()
    assert len(prompt) < 3000
    assert "ONE supplied US stock" in prompt
    assert "YoY growth from 5Y CAGR" in prompt
    assert "No browsing" in prompt
    assert "Do not force a recommendation" in prompt
    assert "unchanged 55-column CSV" in prompt


def test_packets_do_not_relabel_yoy_growth_and_convert_cumulative_return_to_cagr():
    packet = candidate_packet(_doc())
    assert "revenue_growth_5y_cagr_pct" not in packet
    assert "eps_growth_5y_cagr_pct" not in packet
    assert "fcf_growth_5y_cagr_pct" not in packet
    assert packet["price_cagr_5y_pct"] == pytest.approx(((1.8**0.2) - 1) * 100, abs=0.0001)
    assert packet["revenue_growth_yoy_pct"] == 12
    assert "net_debt_to_ebitda" not in packet
    assert packet["debt_to_ebitda"] == 0.8
    assert packet["confidence_limit"] == "Medium"
    assert "portfolio_shares" not in packet and "in_portfolio" not in packet


def test_yield_is_calculated_from_cash_dividend_and_price_when_source_units_conflict():
    packet = candidate_packet(_doc(dividend_yield=37, annual_dividend=1.48, current_price=400))
    assert packet["dividend_yield_pct"] == 0.37
    assert "data_warnings" in packet
    assert "calculated yield used" in screen_user_message(
        [_doc(dividend_yield=37, annual_dividend=1.48, current_price=400)]
    )


def test_zero_annual_dividend_does_not_pass_using_a_stale_positive_yield(monkeypatch):
    assert _screen_documents(monkeypatch, _doc(dividend_yield=2, annual_dividend=0)) == []


def test_packets_leave_economically_misleading_bank_metrics_empty():
    packet = candidate_packet(_doc(sector="Financials", industry="Banks - Diversified"))
    assert "fcf_payout_ratio_pct" not in packet
    assert "ev_to_ebitda" not in packet
    assert "net_debt_to_ebitda" not in packet


def test_point_in_time_guard_and_stale_snapshot_filter(monkeypatch):
    future = _doc(last_updated=datetime.now() + timedelta(days=1))
    with pytest.raises(ValueError, match="not available"):
        candidate_packet(future)
    assert _screen_documents(monkeypatch, future) == []
    stale = _doc(last_updated=datetime.now() - timedelta(days=8))
    assert candidate_packet(stale)["confidence_limit"] == "Low"
    assert _screen_documents(monkeypatch, stale) == []


def test_low_yield_remains_eligible(monkeypatch):
    assert _screen_documents(monkeypatch, _doc(dividend_yield=0.5))


@pytest.mark.parametrize(
    "overrides",
    [
        {"exchange": "LSE"},
        {"current_price": 0},
        {"currency": "EUR"},
        {"name": "Example Preferred Shares"},
        {"name": "Example Acquisition Corp"},
        {"market_cap": float("nan")},
        {"dividend_yield": 0},
        {"last_updated": None},
    ],
)
def test_unreliable_or_out_of_universe_candidates_are_excluded(monkeypatch, overrides):
    assert _screen_documents(monkeypatch, _doc(**overrides)) == []


def test_valid_csv_keeps_55_columns_and_is_grounded_in_supplied_snapshots():
    row = _valid_row()
    rows = parse_screen_csv(_csv([row]))
    validate_screen_rows(rows, [_doc()])
    assert len(rows[0]) == 55
    assert rows[0] == row


@pytest.mark.parametrize(
    "overrides",
    [
        {"ticker": "INVENTED"},
        {"price_usd": "999"},
        {"forward_eps_growth_pct": "15"},
        {"eps_growth_5y_cagr_pct": "14"},
        {"total_score": "99"},
        {"valuation_score": "26"},
        {"source_confidence": "High"},
        {"primary_source": "https://invented.example/filing"},
        {"data_as_of": "2099-01-01"},
        {"week_end": "2099-01-01"},
        {"decision_label": "Buy immediately"},
    ],
)
def test_unsupported_model_output_is_rejected(overrides):
    with pytest.raises(ValueError):
        validate_screen_rows([_valid_row(**overrides)], [_doc()])


def test_malformed_duplicate_and_oversized_csv_is_rejected():
    row = _valid_row()
    with pytest.raises(ValueError):
        parse_screen_csv(_csv([row, row]))
    with pytest.raises(ValueError):
        parse_screen_csv(_csv([row]).replace("MSFT", "MSFT,EXTRA", 1))
    with pytest.raises(ValueError):
        parse_screen_csv(_csv([dict(row, ticker=f"T{i}") for i in range(11)]))


@pytest.mark.parametrize("model", ["openrouter/free", "nvidia/nemotron-3.5-super-vl:free"])
def test_request_uses_the_prompt_and_validates_the_response(monkeypatch, model):
    import requests

    captured = {}
    row = _valid_row(
        decision_reason='Review growth, coverage and "valuation".',
        sector_diversification_score="0",
        total_score="34",
    )
    assessment = {column: row[column] for column in ASSESSMENT_COLUMNS}

    def post(url, **kwargs):
        captured["url"] = url
        captured.update(kwargs)
        return SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {
                "choices": [{"message": {"content": json.dumps({"rows": [assessment]})}}]
            },
        )

    monkeypatch.setattr(requests, "post", post)
    raw = request_screen_csv(
        [_doc()],
        target=LlmTarget(
            "https://openrouter.ai/api/v1/chat/completions", model, "test-key", "cloud"
        ),
    )
    assert parse_screen_csv(raw) == [row]
    messages = captured["json"]["messages"]
    assert captured["url"] == "https://openrouter.ai/api/v1/chat/completions"
    assert captured["json"]["model"] == model
    assert captured["json"]["max_tokens"] == 1200
    assert captured["json"]["reasoning"] == {"enabled": False, "exclude": True}
    assert captured["json"]["provider"] == {"require_parameters": True}
    assert captured["headers"]["Authorization"] == "Bearer test-key"
    assert messages[0]["content"] == screen_prompt()
    schema = captured["json"]["response_format"]["json_schema"]["schema"]
    assert tuple(schema["properties"]["rows"]["items"]["properties"]) == ASSESSMENT_COLUMNS
    assert schema["properties"]["rows"]["maxItems"] == 1
    fields = schema["properties"]["rows"]["items"]["properties"]
    assert fields["valuation_view"]["enum"] == ["Insufficient evidence"]
    assert fields["valuation_score"]["enum"] == ["0"]
    assert fields["business_growth_outlook_score"]["enum"] == ["0"]
    assert fields["next_period_upside_score"]["enum"] == ["0"]
    assert "ONE supplied US stock" in messages[0]["content"]
    assert "INPUT_DATA" in messages[1]["content"]
    assert "portfolio_shares" not in messages[1]["content"]


@pytest.mark.parametrize("rows", [None, {}, [{"ticker": "MSFT"}]])
def test_structured_response_rejects_malformed_rows(monkeypatch, rows):
    import requests

    monkeypatch.setattr(
        requests,
        "post",
        lambda *args, **kwargs: SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"choices": [{"message": {"content": json.dumps({"rows": rows})}}]},
        ),
    )
    with pytest.raises(ValueError, match="assessment string fields"):
        request_screen_csv(
            [_doc()],
            target=LlmTarget("https://openrouter.ai/api/v1/chat/completions", "free", "", "cloud"),
        )


def test_multiple_tickers_use_separate_calls_and_rank_the_top_ten(monkeypatch):
    calls = []
    progress = []
    documents = [_doc(symbol=f"S{i:02d}") for i in range(12)]

    def review(candidates, **kwargs):
        calls.append([doc.symbol for doc in candidates])
        doc = candidates[0]
        score = int(doc.symbol[1:])
        return _csv(
            [_valid_row(doc, historical_growth_score=str(score), total_score=str(24 + score))]
        )

    monkeypatch.setattr("services.research_screen.request_screen_csv", review)
    rows, failures = run_screen(
        documents + [documents[0]],
        target=LlmTarget("http://local/v1", "test", "", "local"),
        on_progress=lambda done, total, symbol: progress.append((done, total)),
    )
    assert calls == [[doc.symbol] for doc in documents]
    assert not failures
    assert [row["ticker"] for row in rows] == [f"S{i:02d}" for i in range(11, 1, -1)]
    assert [row["rank"] for row in rows] == [str(i) for i in range(1, 11)]
    assert progress[-1] == (12, 12)
    assert all(len(row) == 55 for row in rows)


def test_failed_ticker_does_not_discard_other_reviews(monkeypatch):
    calls = []

    def review(candidates, **kwargs):
        doc = candidates[0]
        calls.append(doc.symbol)
        if doc.symbol == "BAD":
            raise ValueError("invalid model response")
        return _csv([_valid_row(doc)])

    monkeypatch.setattr("services.research_screen.request_screen_csv", review)
    rows, failures = run_screen(
        [_doc(symbol=symbol) for symbol in ("OK", "BAD", "GOOD")],
        target=LlmTarget("http://local/v1", "test", "", "local"),
    )
    assert calls == ["OK", "BAD", "GOOD"]
    assert [row["ticker"] for row in rows] == ["GOOD", "OK"]
    assert failures == {"BAD": "Invalid model response"}


@pytest.mark.parametrize("status", [401, 403, 429])
def test_auth_and_rate_limits_stop_remaining_calls(monkeypatch, status):
    import requests

    calls = []
    response = requests.Response()
    response.status_code = status

    def review(candidates, **kwargs):
        calls.append(candidates[0].symbol)
        raise requests.HTTPError(response=response)

    monkeypatch.setattr("services.research_screen.request_screen_csv", review)
    rows, failures = run_screen(
        [_doc(symbol=symbol) for symbol in ("A", "B", "C")],
        target=LlmTarget("http://local/v1", "test", "", "local"),
    )
    assert calls == ["A"]
    assert rows == [] and set(failures) == {"A", "B", "C"}


def _growth_screen_app() -> None:
    from ui.research_screen_panel import render_research_screen

    render_research_screen()


def test_growth_screen_shows_progress_and_result_for_shared_history_job(monkeypatch):
    import time
    from threading import Event

    from services.background_jobs import list_jobs, start_job
    from services.deferred_startup import JOB_SP500_HISTORY_COVERAGE, SP500_HISTORY_SCOPE
    from ui import research_screen_panel
    from ui.session_keys import SP500_HISTORY_JOB_KEY

    snapshot = {
        "snapshot_id": "history-screen-test",
        "membership_hash": "history-membership-test",
        "history_status": "queued",
        "symbols": [f"T{i:03}" for i in range(500)],
    }
    monkeypatch.setattr(research_screen_panel, "use_cloud_sql", lambda: True)
    monkeypatch.setattr(research_screen_panel, "resolve_llm_target", lambda: None)
    monkeypatch.setattr(
        research_screen_panel.PostgresMarketHistoryStore,
        "list_sp500_constituent_snapshots",
        lambda _self, **_kwargs: [dict(snapshot)],
    )
    started, finish = Event(), Event()

    def check_history(progress):
        progress(0.4, "Checked 200 tickers")
        started.set()
        assert finish.wait(5)
        return {"requested": 500, "price_history_ready": 499, "uncovered": ["T499"]}

    job_id = start_job(
        JOB_SP500_HISTORY_COVERAGE, "History check", check_history, scope=SP500_HISTORY_SCOPE
    )
    assert job_id is not None
    try:
        assert started.wait(5)
        at = AppTest.from_function(_growth_screen_app)
        at.session_state[SP500_HISTORY_JOB_KEY] = (snapshot["membership_hash"], job_id)
        at.run()
        assert not at.exception, at.exception
        assert at.get("progress")[0].proto.text == "Checked 200 tickers"

        snapshot.update(snapshot_id="new-capture-of-same-membership", history_status="running")
        at.run()
        assert not at.exception, at.exception
        assert at.get("progress")[0].proto.value == 40
    finally:
        finish.set()

    job = next(job for job in list_jobs(scope=SP500_HISTORY_SCOPE) if job.id == job_id)
    deadline = time.monotonic() + 5
    while job.status in ("queued", "running") and time.monotonic() < deadline:
        time.sleep(0.01)
    assert job.status == "done"
    at.run()
    assert not at.exception, at.exception
    assert not at.get("progress")
    assert any("Status: partial" in item.value and "499 / 500" in item.value for item in at.caption)


def test_growth_screen_runs_real_prompt_and_retains_result_after_provider_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import requests

    from ui.session_keys import RESEARCH_SCREEN_RESULT_KEY

    document = _doc()
    assessment = {
        key: value
        for key, value in _valid_row(document, sector_diversification_score="0").items()
        if key in ASSESSMENT_COLUMNS
    }
    requests_seen: list[dict[str, Any]] = []

    def post(url: str, **kwargs: Any) -> SimpleNamespace:
        assert url == "http://llm.invalid/v1/chat/completions"
        requests_seen.append(kwargs["json"])
        if len(requests_seen) > 1:
            raise requests.ConnectionError("Test provider unavailable")
        return SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {
                "choices": [{"message": {"content": json.dumps({"rows": [assessment]})}}]
            },
        )

    monkeypatch.setenv("DIVIDENDSCOPE_LOCAL_LLM_URL", "http://llm.invalid/v1")
    import time

    from services.background_jobs import list_jobs

    report = {
        "symbols": ["MSFT", "SMALL"],
        "constituent_source": "Test live fetch",
        "constituents_live": True,
        "snapshot_at": datetime.now().isoformat(),
        "as_of_date": date.today().isoformat(),
        "universe_count": 2,
        "library_count": 2,
        "eligible_count": 1,
        "excluded_counts": {"Market cap missing or not above $2B": 1},
        "exclusions": {"SMALL": "Market cap missing or not above $2B"},
        "prescreen": [{"ticker": "MSFT"}],
    }
    monkeypatch.setattr("services.background_jobs.session_scope", lambda: "growth-app-test")
    monkeypatch.setattr(
        "services.research_screen.prepare_sp500_screen", lambda **kwargs: ([document], dict(report))
    )
    monkeypatch.setattr(requests, "post", post)
    at = AppTest.from_function(_growth_screen_app).run()
    assert not at.exception, at.exception

    at.button(key="research_screen_run").click().run()
    deadline = time.monotonic() + 5
    while (
        any(job.status in ("queued", "running") for job in list_jobs(scope="growth-app-test"))
        and time.monotonic() < deadline
    ):
        time.sleep(0.01)
    at.run()
    assert not at.exception, at.exception
    assert len(requests_seen) == 1
    messages = requests_seen[0]["messages"]
    assert messages[0]["content"] == screen_prompt()
    assert "MSFT" in messages[1]["content"]
    assert "SMALL" not in messages[1]["content"]
    assert at.dataframe[-1].value["ticker"].tolist() == ["MSFT"]
    saved = at.session_state[RESEARCH_SCREEN_RESULT_KEY]
    assert tuple(saved[0]) == SCREEN_COLUMNS

    at.button(key="research_screen_run").click().run()
    deadline = time.monotonic() + 5
    while (
        any(job.status in ("queued", "running") for job in list_jobs(scope="growth-app-test"))
        and time.monotonic() < deadline
    ):
        time.sleep(0.01)
    at.run()
    assert not at.exception, at.exception
    assert any("No reviews completed" in item.value for item in at.error)
    assert at.session_state[RESEARCH_SCREEN_RESULT_KEY] == saved
    assert at.dataframe[-1].value["ticker"].tolist() == ["MSFT"]

    monkeypatch.setattr("ui.research_screen_panel.resolve_llm_target", lambda: None)
    at.run()
    assert at.button(key="research_screen_run").label == "Run pre-screen"
    at.button(key="research_screen_run").click().run()
    deadline = time.monotonic() + 5
    while (
        any(job.status in ("queued", "running") for job in list_jobs(scope="growth-app-test"))
        and time.monotonic() < deadline
    ):
        time.sleep(0.01)
    at.run()
    assert not at.exception, at.exception
    assert not at.error
    assert len(requests_seen) == 2
    assert at.session_state["research_screen_report"]["model_review_enabled"] is False
    assert any(expander.label == "Full eligible pre-screen" for expander in at.expander)
    assert at.button(key="growth_snapshot_save")
    assert at.session_state[RESEARCH_SCREEN_RESULT_KEY] == saved


def test_full_sp500_prescreen_covers_beyond_150_and_reports_missing(monkeypatch):
    monkeypatch.setattr("data_ingestion.sp500_universe.save_cached_symbols", lambda symbols: None)
    symbols = [f"S{i:03d}" for i in range(503)]
    documents = {symbol: _doc(symbol=symbol) for symbol in symbols[:200]}
    documents["S199"] = _doc(symbol="S199", last_updated=datetime.now() - timedelta(days=30))
    documents["S175"] = _doc(symbol="S175", dividend_cagr_5y=20, annual_dividend=2)
    documents["S001"] = _doc(
        symbol="S001",
        dividend_cagr_5y=0,
        payout_ratio=150,
        fcf_payout_ratio=150,
        revenue_growth=-5,
        earnings_growth=-5,
        roe=-5,
        total_return_5y=-5,
        annual_dividend=30,
    )
    documents["OUTSIDE"] = _doc(symbol="OUTSIDE", dividend_cagr_5y=50)
    monkeypatch.setattr("data_ingestion.sp500_universe.fetch_sp500_from_wikipedia", lambda: symbols)
    monkeypatch.setattr("services.shared_market_db.load_documents", lambda requested: documents)

    candidates, report = prepare_sp500_screen()
    selected = [doc.symbol for doc in candidates]
    assert report["constituents_live"] is True
    assert report["universe_count"] == 503
    assert report["library_count"] == 200
    assert report["eligible_count"] == 199
    assert report["excluded_counts"]["No market document"] == 303
    assert report["exclusions"]["S199"] == "Missing, stale or future-dated snapshot"
    assert len(selected) == 199 and "S175" in selected and "OUTSIDE" not in selected
    assert selected.index("S175") < selected.index("S001")
    assert len(report["prescreen"]) == 199


def test_sp500_snapshot_fallback_is_explicit(monkeypatch, tmp_path):
    def offline():
        raise OSError("offline")

    cache_path = tmp_path / "sp500.json"
    cache_path.write_text(
        json.dumps({"updated": "2026-06-10T09:36:00", "symbols": ["MSFT", "MISSING"]})
    )
    monkeypatch.setattr("data_ingestion.sp500_universe.DEFAULT_CACHE_PATH", cache_path)
    monkeypatch.setattr("data_ingestion.sp500_universe._BUNDLED_REPO_PATH", tmp_path / "none.json")
    monkeypatch.setattr("data_ingestion.sp500_universe.fetch_sp500_from_wikipedia", offline)
    monkeypatch.setattr(
        "data_ingestion.sp500_universe.get_sp500_symbols", lambda: ["MSFT", "MISSING"]
    )
    monkeypatch.setattr(
        "services.shared_market_db.load_documents", lambda symbols: {"MSFT": _doc()}
    )
    candidates, report = prepare_sp500_screen()
    assert [doc.symbol for doc in candidates] == ["MSFT"]
    assert report["constituents_live"] is False
    assert report["snapshot_at"] == "2026-06-10T09:36:00"
    assert report["exclusions"] == {"MISSING": "No market document"}


@pytest.mark.parametrize(
    "overrides",
    [
        {"valuation_view": "Attractive"},
        {"decision_label": "Strong candidate"},
        {"valuation_score": "1", "total_score": "35"},
        {"next_period_upside_score": "1", "total_score": "35"},
    ],
)
def test_unsupported_valuation_and_upside_claims_are_rejected(overrides):
    with pytest.raises(ValueError, match="fair-value or forward-upside"):
        validate_screen_rows([_valid_row(**overrides)], [_doc()])


def test_background_screen_reports_partial_run_after_rate_limit(monkeypatch):
    import time

    import requests
    import streamlit as st

    from services.background_jobs import list_jobs
    from services.deferred_startup import (
        JOB_RESEARCH_SCREEN,
        apply_background_results,
        schedule_research_screen,
    )
    from ui.session_keys import RESEARCH_SCREEN_RESULT_KEY

    candidates = [_doc(symbol=s) for s in ("AAA", "BBB", "CCC")]
    report = {
        "symbols": ["AAA", "BBB", "CCC"],
        "as_of_date": date.today().isoformat(),
        "eligible_count": 3,
    }
    monkeypatch.setattr("services.background_jobs.session_scope", lambda: "growth-rate-limit")
    monkeypatch.setattr(
        "services.research_screen.prepare_sp500_screen", lambda **kwargs: (candidates, dict(report))
    )
    response = requests.Response()
    response.status_code = 429

    def rate_limit(*args, **kwargs):
        raise requests.HTTPError(response=response)

    monkeypatch.setattr("services.research_screen.request_screen_csv", rate_limit)
    session: dict[str, Any] = {RESEARCH_SCREEN_RESULT_KEY: [{"ticker": "PRIOR"}]}
    monkeypatch.setattr(st, "session_state", session)
    assert schedule_research_screen(
        target=LlmTarget("http://local", "test", "", "local"), review_limit=3
    )
    job = list_jobs(scope="growth-rate-limit")[-1]
    deadline = time.monotonic() + 5
    while job.status in ("queued", "running") and time.monotonic() < deadline:
        time.sleep(0.01)
    assert job.status == "done"
    assert apply_background_results() == [JOB_RESEARCH_SCREEN]
    outcome = session["research_screen_report"]
    assert outcome["selected_count"] == 3
    assert outcome["attempted_count"] == 1
    assert outcome["successful_count"] == 0
    assert len(outcome["failures"]) == 3
    assert session[RESEARCH_SCREEN_RESULT_KEY] == [{"ticker": "PRIOR"}]


def test_low_share_price_does_not_exclude_large_cap_dividend_stock(monkeypatch):
    assert _screen_documents(monkeypatch, _doc(current_price=1, market_cap=3_000_000_000))
    assert not _screen_documents(monkeypatch, _doc(market_cap=2_000_000_000))


def test_missing_constituents_action_uses_the_reported_snapshot(monkeypatch):
    from services.research_screen import LlmTarget

    monkeypatch.setattr(
        "ui.research_screen_panel.resolve_llm_target",
        lambda: LlmTarget("http://llm.invalid/v1", "test", "", "local"),
    )
    monkeypatch.setattr("auth.user_context.is_app_admin", lambda: True)
    monkeypatch.setattr("services.background_jobs.session_scope", lambda: "growth-missing-test")
    calls = []
    monkeypatch.setattr(
        "services.deferred_startup.schedule_ensure_sp500",
        lambda **kwargs: calls.append(kwargs) or "job",
    )
    at = AppTest.from_function(_growth_screen_app)
    at.session_state["research_screen_report"] = {
        "symbols": ["CURRENT", "MISSING"],
        "constituent_source": "Cached or bundled S&P list",
        "constituents_live": False,
        "snapshot_at": "2026-06-10T09:36:00",
        "universe_count": 2,
        "library_count": 1,
        "eligible_count": 0,
        "excluded_counts": {"No market document": 1},
        "exclusions": {"MISSING": "No market document"},
        "prescreen": [],
        "selected_count": 0,
        "attempted_count": 0,
        "successful_count": 0,
        "failures": {},
        "rows": [],
    }
    at.run()
    assert not at.exception
    assert any("cached or bundled list" in item.value for item in at.warning)
    at.button(key="research_screen_load_missing").click().run()
    assert not at.exception
    assert calls == [{"symbols": ["CURRENT", "MISSING"]}]


def test_old_results_without_coverage_are_not_presented_as_current(monkeypatch):
    from ui.session_keys import RESEARCH_SCREEN_RESULT_KEY

    monkeypatch.setattr(
        "ui.research_screen_panel.resolve_llm_target",
        lambda: LlmTarget("http://llm.invalid/v1", "test", "", "local"),
    )
    monkeypatch.setattr("services.background_jobs.session_scope", lambda: "growth-old-result")
    at = AppTest.from_function(_growth_screen_app)
    at.session_state[RESEARCH_SCREEN_RESULT_KEY] = [_valid_row(valuation_view="Fair Value")]
    at.run()
    assert not at.exception
    assert any("Earlier results" in item.value for item in at.warning)
    assert not at.dataframe


def test_configurable_shortlist_can_keep_more_than_ten(monkeypatch):
    documents = [_doc(symbol=f"S{i:02d}") for i in range(12)]

    def review(candidates, **kwargs):
        doc = candidates[0]
        score = int(doc.symbol[1:])
        return _csv(
            [_valid_row(doc, historical_growth_score=str(score), total_score=str(24 + score))]
        )

    monkeypatch.setattr("services.research_screen.request_screen_csv", review)
    rows, failures = run_screen(
        documents, target=LlmTarget("http://local/v1", "test", "", "local"), max_results=12
    )
    assert not failures
    assert len(rows) == 12
    assert rows[0]["ticker"] == "S11" and rows[-1]["ticker"] == "S00"
    assert [row["rank"] for row in rows] == [str(i) for i in range(1, 13)]
    with pytest.raises(ValueError, match="shortlist size"):
        run_screen(documents, target=LlmTarget("http://local", "test", "", "local"), max_results=0)
