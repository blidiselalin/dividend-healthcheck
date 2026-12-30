"""Regression tests for the Cursor news review and administrator key flow."""
# ruff: noqa: S101

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import UUID

import pytest
from cryptography.fernet import Fernet
from streamlit.testing.v1 import AppTest

from data_ingestion.models import PriceHistory
from db.connection import open_app_db
from db.cursor_alert_credentials import (
    DEFAULT_CURSOR_KEY_NAME,
    load_cursor_key,
    load_cursor_key_details,
    rename_cursor_key,
    set_cursor_key,
)
from services.clear_dividend_risk import DividendRiskEvidence, assess_holding_dividend_risk
from services.company_risk import assess_company_risk
from services.news_service import NewsArticle, NewsSummary
from services.portfolio_context import create_portfolio_context
from services.portfolio_news_alerts import (
    HoldingNewsAlert,
    NewsRiskEvent,
    PortfolioNewsScan,
    material_price_drops,
    scan_portfolio_news,
)
from ui.session_keys import PORTFOLIO_NEWS_SCAN_KEY


def test_company_risk_requires_corroborated_fundamentals() -> None:
    today = date(2026, 8, 18)

    def assess(**values):
        return assess_company_risk(
            SimpleNamespace(symbol="ACME", **{"sector": "Technology", **values}), today=today
        )

    growth = assess(revenue_growth=-12, earnings_growth=-26, fundamentals_period_end="2026-06-30")
    assert growth is not None
    assert growth.reasons == ("Operating deterioration",)
    assert growth.period_end == date(2026, 6, 30)
    assert growth.evidence == ("Revenue growth YoY -12.0%", "Earnings growth YoY -26.0%")

    liquidity = assess(operating_margin=-8, earnings_growth=-26, current_ratio=0.7, quick_ratio=0.5)
    assert liquidity is not None
    assert liquidity.reasons == ("Profitability pressure", "Liquidity pressure")
    assert "Quick ratio 0.5x" in liquidity.evidence
    assert liquidity.period_end is None

    income = assess(revenue_growth=-12, annual_dividend=2.0, fcf_payout_ratio=88.0)
    assert income is not None and income.reasons == ("Dividend funding pressure",)
    assert assess(fcf_growth=-30, annual_dividend=2.0, fcf_payout_ratio=88.0) is None
    income = assess(earnings_growth=-25, annual_dividend=2.0, fcf_payout_ratio=88.0)
    assert income is not None and income.reasons == ("Dividend funding pressure",)
    covered = assess(
        revenue_growth=-12, annual_dividend=2.0, fcf_payout_ratio=65.0, payout_ratio=97
    )
    assert covered is None
    assert assess(earnings_growth=-26) is None
    assert assess(current_ratio=0.7, quick_ratio=0.5) is None
    assert assess(debt_to_ebitda=9.0) is None
    debt = assess(debt_to_ebitda=9.0, interest_coverage=0.7)
    assert debt is not None and debt.reasons == ("Debt service pressure",)
    for unverifiable_date in ("2025-12-31", "2026-12-31", "invalid"):
        assert (
            assess(
                revenue_growth=-12, earnings_growth=-26, fundamentals_period_end=unverifiable_date
            )
            is None
        )
    bank = assess(
        sector="Financial Services", industry="Banks", debt_to_ebitda=9, interest_coverage=0.7
    )
    assert bank is None
    bank_decline = assess(
        sector="Financial Services", industry="Banks", revenue_growth=-13, earnings_growth=-23
    )
    assert bank_decline is not None and bank_decline.reasons == ("Operating deterioration",)
    assert assess(name="ACME Index ETF", revenue_growth=-12, earnings_growth=-26) is None


def test_material_drops_use_recent_adjusted_trading_windows() -> None:
    today = date(2026, 8, 18)
    days = [today - timedelta(days=gap) for gap in range(35, 0, -1)]
    sessions = [day for day in days if day.weekday() < 5][-21:]
    closes = [120.0] * 15 + [100.0] * 4 + [94.0, 80.0]
    history = [
        PriceHistory(day, close, close, close, close, 100, adjusted_close=close)
        for day, close in zip(sessions, closes, strict=True)
    ]
    history.append(PriceHistory(today, 25.0, 25.0, 25.0, 25.0, 0))

    drops = material_price_drops(history, today=today)
    assert [(drop.sessions, drop.threshold_pct) for drop in drops] == [
        (1, 10.0),
        (5, 15.0),
        (20, 25.0),
    ]
    assert drops[0].as_of == sessions[-1]
    assert drops[1].decline_pct == 20.0
    assert material_price_drops(history, today=today + timedelta(days=7)) == ()

    split_only = [
        PriceHistory(sessions[-2], 100, 100, 100, 100, 100, adjusted_close=50),
        PriceHistory(sessions[-1], 50, 50, 50, 50, 50, adjusted_close=50),
    ]
    assert material_price_drops(split_only, today=today) == ()
    split_only[1].date = sessions[-1] - timedelta(days=12)
    split_only[1].adjusted_close = 80
    assert material_price_drops(split_only, today=today) == ()


def test_admin_key_is_encrypted_and_can_be_removed(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("config.DATA_DIR", tmp_path)
    monkeypatch.setenv("DIVIDENDSCOPE_ALERTS_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr("auth.user_context.is_app_admin", lambda: False)
    with pytest.raises(PermissionError):
        set_cursor_key("test-cursor-key")
    with pytest.raises(PermissionError):
        rename_cursor_key("key-id", "New name")

    monkeypatch.setattr("auth.user_context.is_app_admin", lambda: True)
    admin = AppTest.from_string(
        "from ui.admin_page import _render_cursor_alert_settings\n"
        "_render_cursor_alert_settings()"
    ).run()
    admin.text_input(key="cursor_alert_key_name").set_value("Dividends")
    admin.text_input(key="cursor_alert_key_input").set_value("test-cursor-key")
    next(button for button in admin.button if button.label == "Save Cursor key").click().run()
    assert not admin.exception
    assert admin.success[0].value == "A Cursor API key is saved."
    assert admin.text_input(key="cursor_alert_key_input").value == ""
    saved = load_cursor_key_details()
    assert saved is not None and saved.name == "Dividends"
    assert UUID(saved.identifier).version == 4
    assert [item.value for item in admin.text] == [
        "Key name: Dividends",
        f"Key ID: {saved.identifier}",
    ]
    with open_app_db() as db:
        row = db.execute("SELECT encrypted_key FROM cursor_alert_credentials").fetchone()
    assert row is not None and "test-cursor-key" not in row["encrypted_key"]
    assert load_cursor_key() == "test-cursor-key"

    admin.text_input(key="cursor_alert_key_name").set_value("Portfolio monitoring")
    next(button for button in admin.button if button.label == "Save Cursor key").click().run()
    renamed = load_cursor_key_details()
    assert renamed is not None and renamed.identifier == saved.identifier
    assert admin.text[0].value == "Key name: Portfolio monitoring"
    assert load_cursor_key() == "test-cursor-key"

    admin.text_input(key="cursor_alert_key_input").set_value("replacement-key")
    next(button for button in admin.button if button.label == "Save Cursor key").click().run()
    replaced = load_cursor_key_details()
    assert replaced is not None and replaced.identifier != saved.identifier
    assert replaced.name == "Portfolio monitoring"
    assert load_cursor_key() == "replacement-key"

    admin.button(key="cursor_alert_key_remove").click().run()
    assert not admin.exception
    assert load_cursor_key() is None
    assert load_cursor_key_details() is None


def test_preexisting_cursor_key_gets_saved_details(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("config.DATA_DIR", tmp_path)
    master_key = Fernet.generate_key()
    monkeypatch.setenv("DIVIDENDSCOPE_ALERTS_ENCRYPTION_KEY", master_key.decode())
    with open_app_db() as db:
        db.execute(
            "CREATE TABLE cursor_alert_credentials "
            "(id INTEGER PRIMARY KEY CHECK (id = 1), encrypted_key TEXT NOT NULL)"
        )
        db.execute(
            "INSERT INTO cursor_alert_credentials VALUES (1, ?)",
            (Fernet(master_key).encrypt(b"existing-cursor-key").decode(),),
        )

    saved = load_cursor_key_details()
    assert saved is not None and saved.name == DEFAULT_CURSOR_KEY_NAME
    assert UUID(saved.identifier).version == 4
    assert load_cursor_key_details() == saved
    assert load_cursor_key() == "existing-cursor-key"


def test_scan_requires_source_evidence_for_reported_risks(tmp_path, monkeypatch) -> None:
    db_path = tmp_path / "portfolio.db"
    monkeypatch.setattr("auth.user_context.resolve_portfolio_db_path", lambda: db_path)
    context = create_portfolio_context(db_path=db_path)
    for symbol in ("KO", "T", "HALT", "MILD", "MISSING", "OPS", "DENIED", "SOLD"):
        context.portfolio.upsert_holding(symbol, shares=10, avg_cost_per_share=52)
    context.portfolio.drop_holding("SOLD")
    published = datetime.now(timezone.utc) - timedelta(hours=2)
    period_end = published.date() - timedelta(days=30)
    company = SimpleNamespace(
        symbol="KO",
        name="Coca-Cola",
        sector="Consumer Staples",
        revenue_growth=-15,
        earnings_growth=-25,
        fundamentals_period_end=period_end,
    )
    monkeypatch.setattr(
        "services.portfolio_news_alerts.load_risk_documents", lambda _: {"KO": company}
    )
    headlines = {
        "KO": "Issuer cuts its regular dividend by 25%",
        "T": "Issuer holds annual shareholder meeting",
        "HALT": "Dividend suspended",
        "MILD": "Issuer reports quarterly earnings",
        "MISSING": "Issuer announces a debt default",
        "OPS": "Issuer cuts guidance after its largest plant closes",
        "DENIED": "Issuer denies report it defaulted on a loan",
    }

    def news_for_ticker(_service, symbol, **_kwargs):
        return NewsSummary(
            symbol,
            symbol,
            articles=[
                NewsArticle(
                    headlines[symbol], "Newswire", published, f"https://example.com/{symbol}"
                ),
                NewsArticle("Unsafe link", "Other", published, "javascript:alert(1)"),
            ],
        )

    monkeypatch.setattr("services.news_service.NewsService.fetch_news_summary", news_for_ticker)
    bridge = MagicMock()
    client = bridge.return_value.__enter__.return_value
    agent = client.agents.create.return_value.__enter__.return_value
    agent.send.return_value.text.return_value = json.dumps(
        [
            {
                "symbol": "KO",
                "sentiment": "negative",
                "risk_event": "major dividend cut",
                "summary": "The issuer reported a dividend reduction.",
                "source_ids": [1],
                "evidence_quote": "cuts its regular dividend by 25%",
                "url": "https://invented.example/link",
            },
            {
                "symbol": "T",
                "sentiment": "negative",
                "risk_event": "default or insolvency",
                "summary": "The issuer filed for bankruptcy.",
                "source_ids": [1],
                "evidence_quote": "Issuer holds annual shareholder meeting",
            },
            {
                "symbol": "HALT",
                "sentiment": "negative",
                "risk_event": "dividend suspension",
                "summary": "The company suspended its dividend.",
                "source_ids": [1],
                "evidence_quote": "Dividend suspended",
            },
            {"symbol": "MILD", "risk_event": "none"},
            {
                "symbol": "MISSING",
                "sentiment": "negative",
                "risk_event": "default or insolvency",
                "summary": "The issuer announced a debt default.",
                "source_ids": [99],
                "evidence_quote": "Issuer announces a debt default",
            },
            {
                "symbol": "OPS",
                "sentiment": "negative",
                "risk_event": "material operating disruption",
                "summary": "The issuer lowered guidance after a plant shutdown.",
                "source_ids": [1],
                "evidence_quote": headlines["OPS"],
            },
            {
                "symbol": "DENIED",
                "sentiment": "negative",
                "risk_event": "default or insolvency",
                "summary": "The issuer defaulted on a loan.",
                "source_ids": [1],
                "evidence_quote": "defaulted on a loan",
            },
        ]
    )
    monkeypatch.setattr("cursor_sdk.CursorClient.launch_bridge", bridge)

    yield_channels = {
        "KO": SimpleNamespace(zone="Deep Value", current_yield=5.2, median_yield=3.1),
    }
    company.annual_dividend = 2.0
    report = scan_portfolio_news("test-cursor-key", lambda *_: None, yield_channels=yield_channels)
    by_symbol = {item.symbol: item for item in report.holdings}
    assert by_symbol["KO"].sentiment == "negative"
    assert by_symbol["KO"].risk_event is NewsRiskEvent.MAJOR_DIVIDEND_CUT
    assert by_symbol["KO"].evidence_quote == "cuts its regular dividend by 25%"
    assert [article.url for article in by_symbol["KO"].cited_articles] == ["https://example.com/KO"]
    assert by_symbol["HALT"].risk_event is NewsRiskEvent.DIVIDEND_SUSPENSION
    assert by_symbol["OPS"].risk_event is NewsRiskEvent.OPERATING_DISRUPTION
    assert by_symbol["T"].risk_event is None
    assert by_symbol["DENIED"].risk_event is None
    assert by_symbol["MISSING"].risk_event is None
    assert by_symbol["MILD"].risk_event is None and by_symbol["MILD"].reviewed
    assert [article.title for article in by_symbol["MILD"].articles] == [headlines["MILD"]]
    assert report.provider_error
    assert set(by_symbol) == set(headlines)

    options = client.agents.create.call_args.args[0]
    assert options.tools == []
    assert options.local.setting_sources == []
    assert options.local.load_parent_rules is False
    prompt_data = json.loads(agent.send.call_args.args[0].split("\nEvidence:\n", 1)[-1])
    assert {packet["symbol"] for packet in prompt_data} == set(headlines)
    for packet in prompt_data:
        assert set(packet) == {
            "symbol",
            "company",
            "articles",
            "dividend_evidence",
            "company_financials",
        }
        assert [article["title"] for article in packet["articles"]] == [headlines[packet["symbol"]]]
    growth_evidence = next(
        packet["company_financials"] for packet in prompt_data if packet["symbol"] == "KO"
    )
    assert growth_evidence == {
        "period_end": period_end.isoformat(),
        "findings": ["Operating deterioration"],
        "evidence": ["Revenue growth YoY -15.0%", "Earnings growth YoY -25.0%"],
    }
    ko_packet = next(packet for packet in prompt_data if packet["symbol"] == "KO")
    assert ko_packet["company"] == "Coca-Cola"
    channel_evidence = ko_packet["dividend_evidence"]["yield_channel"]
    assert "trailing yield 5.20% vs median 3.10%" in channel_evidence
    assert "test-cursor-key" not in agent.send.call_args.args[0]

    agent.send.return_value.text.return_value = json.dumps(
        [{"symbol": symbol, "risk_event": "none"} for symbol in headlines]
    )
    routine = scan_portfolio_news("test-cursor-key", lambda *_: None)
    assert not routine.provider_error
    assert all(
        item.articles and item.risk_event is None and item.reviewed for item in routine.holdings
    )


def test_grok_scan_requires_paid_confirmation(monkeypatch) -> None:
    monkeypatch.setattr("db.cursor_alert_credentials.cursor_alerts_configured", lambda: True)
    enqueue_scan = MagicMock(return_value="test-scan")
    monkeypatch.setattr("services.deferred_startup.schedule_portfolio_news_alerts", enqueue_scan)
    app = AppTest.from_string(
        "from ui.clear_dividend_risk_panel import _render_portfolio_alerts\n"
        "_render_portfolio_alerts(['KO'], {}, (), allow_grok=True)"
    ).run()
    assert app.button(key="scan_portfolio_news").label == "Run Grok AI scan (paid)"
    assert any("Cursor usage charges" in note.value for note in app.caption)
    enqueue_scan.assert_not_called()

    app.button(key="scan_portfolio_news").click().run()
    assert not app.exception
    assert any("Cursor meters model usage by token" in warning.value for warning in app.warning)
    enqueue_scan.assert_not_called()

    app.button(key="cancel_portfolio_news_scan").click().run()
    enqueue_scan.assert_not_called()

    app.button(key="scan_portfolio_news").click().run()
    app.button(key="confirm_portfolio_news_scan").click().run()
    assert not app.exception
    enqueue_scan.assert_called_once_with()


def test_portfolio_alerts_show_only_priority_risks_and_open_the_holding(monkeypatch) -> None:
    monkeypatch.setattr("db.cursor_alert_credentials.cursor_alerts_configured", lambda: True)
    now = datetime.now(timezone.utc)
    app = AppTest.from_string(
        "import streamlit as st\n"
        "from ui.clear_dividend_risk_panel import _render_portfolio_alerts\n"
        "_render_portfolio_alerts("
        "['HIGHER', 'URGENT', 'ROUTINE', 'LIB', 'WATCH', 'RECENT', 'PRICE', 'EXPIRED'], "
        "st.session_state.assessments, (), price_alerts=st.session_state.drops, allow_grok=True)"
    )
    app.session_state["assessments"] = {
        symbol: assess_holding_dividend_risk(
            DividendRiskEvidence(
                symbol,
                annual_dividend=2.0,
                earnings_payout_ratio=earnings,
                fcf_payout_ratio=payout,
                debt_to_ebitda=debt,
                interest_coverage=interest,
                data_as_of=(now - timedelta(days=5)).date(),
            )
        )
        for symbol, payout, earnings, debt, interest in (
            ("LIB", 88.0, 65.0, 9.0, 0.6),
            ("WATCH", 140.0, 65.0, None, None),
            ("HIGHER", 120.0, 125.0, None, None),
        )
    }
    app.session_state["drops"] = {
        "PRICE": material_price_drops(
            [
                PriceHistory((now - timedelta(days=2)).date(), 100, 100, 100, 100, 1, 100),
                PriceHistory((now - timedelta(days=1)).date(), 88, 88, 88, 88, 1, 88),
            ],
            today=now.date(),
        )
    }

    def alert(symbol, event, headline, days_ago):
        published = now - timedelta(days=days_ago)
        return HoldingNewsAlert(
            symbol,
            (NewsArticle(headline, "Newswire", published, f"https://example.com/{symbol}"),),
            risk_event=event,
            evidence_quote=headline,
        )

    app.session_state[PORTFOLIO_NEWS_SCAN_KEY] = PortfolioNewsScan(
        now,
        (
            alert("HIGHER", NewsRiskEvent.MAJOR_DIVIDEND_CUT, "Payout reduced by 25%", 2),
            alert("URGENT", NewsRiskEvent.DIVIDEND_SUSPENSION, "Issuer suspends regular payout", 4),
            alert("ROUTINE", None, "Issuer reports quarterly sales", 0),
            alert(
                "RECENT", NewsRiskEvent.MATERIAL_COMPANY_RISK, "Issuer warns of liquidity gap", 1
            ),
            alert("SOLD", NewsRiskEvent.DEFAULT_OR_INSOLVENCY, "Issuer enters insolvency", 0),
            alert("EXPIRED", NewsRiskEvent.DEFAULT_OR_INSOLVENCY, "Issuer enters insolvency", 10),
        ),
        provider_error=True,
    )
    app.run()
    assert not app.exception
    assert [item.label for item in app.expander] == [
        "Critical · URGENT · Dividend suspension",
        "High · PRICE · Price down 12.0% over 1 session",
        "High · RECENT · Material company risk",
    ]
    app.toggle(key="home_show_all_priority_alerts").set_value(True).run()
    assert not app.exception
    assert [item.label for item in app.expander] == [
        "Critical · URGENT · Dividend suspension",
        "High · PRICE · Price down 12.0% over 1 session",
        "High · RECENT · Material company risk",
        "High · HIGHER · Major dividend cut",
        "High · LIB · Dividend sustainability risk",
    ]
    assert [link.proto.url for link in app.get("link_button")] == [
        f"https://example.com/{symbol}" for symbol in ("URGENT", "RECENT", "HIGHER")
    ]
    assert any("120.0%" in item.value for item in app.text)
    assert any(
        "88.0%, with debt/EBITDA at 9.0x and interest coverage at 0.6x" in item.value
        for item in app.text
    )
    app.button(key="news_alert_holding_URGENT").click().run()
    assert not app.exception
    assert app.session_state["portfolio_selected_symbol"] == "URGENT"

    monkeypatch.setattr("db.cursor_alert_credentials.cursor_alerts_configured", lambda: False)
    app.run()
    assert [item.label for item in app.expander] == [
        "High · PRICE · Price down 12.0% over 1 session",
        "High · HIGHER · Dividend sustainability risk",
        "High · LIB · Dividend sustainability risk",
    ]


def test_holding_news_reuses_cited_and_recent_articles_from_paid_review(monkeypatch) -> None:
    monkeypatch.setattr("db.cursor_alert_credentials.cursor_alerts_configured", lambda: True)
    now = datetime.now(timezone.utc)
    later = NewsArticle("Issuer reports quarterly volume", "Newswire", now, "https://example.com/1")
    cited = NewsArticle(
        "Issuer cuts guidance after its largest plant closes",
        "Newswire",
        now - timedelta(days=1),
        "https://example.com/2",
    )
    app = AppTest.from_string(
        "from ui.clear_dividend_risk_panel import render_holding_news_review\n"
        "render_holding_news_review('KO')"
    )
    app.session_state[PORTFOLIO_NEWS_SCAN_KEY] = PortfolioNewsScan(
        now,
        (
            HoldingNewsAlert(
                symbol="KO",
                articles=(later, cited),
                risk_event=NewsRiskEvent.OPERATING_DISRUPTION,
                evidence_quote=cited.title,
                summary="The issuer lowered guidance after a plant closure.",
                source_ids=(2,),
                reviewed=True,
            ),
        ),
    )
    app.run()
    assert not app.exception
    assert [link.proto.url for link in app.get("link_button")] == [cited.url, later.url]
    assert any("Alert source" in item.value for item in app.caption)
    assert any("lowered guidance after a plant closure" in item.value for item in app.text)


def test_home_shows_company_fundamentals_without_a_paid_scan(monkeypatch) -> None:
    monkeypatch.setattr("db.cursor_alert_credentials.cursor_alerts_configured", lambda: False)
    monkeypatch.setattr(
        "services.portfolio_open_holdings.open_portfolio_symbols", lambda: {"GROW", "QUIET"}
    )
    app = AppTest.from_string(
        """
from types import SimpleNamespace
from ui.clear_dividend_risk_panel import render_portfolio_clear_dividend_risk

rows = [SimpleNamespace(ticker=symbol, shares=1) for symbol in ('GROW', 'QUIET')]
docs = {
    symbol: SimpleNamespace(symbol=symbol, sector='Technology', revenue_growth=growth,
                            earnings_growth=-25)
    for symbol, growth in [('GROW', -12), ('QUIET', 10)]
}
render_portfolio_clear_dividend_risk(rows, vector_docs=docs, compact=True)
"""
    ).run()
    assert not app.exception
    assert [item.label for item in app.expander if item.label.startswith("High · ")] == [
        "High · GROW · Operating deterioration"
    ]
    assert any("Reporting period unavailable" in note.value for note in app.caption)
    assert any(item.value == "Revenue growth YoY -12.0%" for item in app.text)
