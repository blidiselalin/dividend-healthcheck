"""Dividend payment date enrichment and receipt reconciliation."""
# ruff: noqa: S101

from __future__ import annotations

from collections import OrderedDict, defaultdict, deque
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from data_ingestion.dividend_receipt_store import DividendReceiptStore
from data_ingestion.models import DividendRecord, StockDocument
from data_ingestion.portfolio_store import PortfolioStore
from data_ingestion.providers import dividend_calendars as market_calendars
from data_ingestion.purchase_journal_store import PurchaseJournalStore
from services.dividend_payment_dates import (
    PaymentDateLookup,
    clear_payment_date_cache,
    enrich_document_payment_dates,
    payment_date_for_record,
    reconcile_receipt_dates,
)
from services.portfolio_context import create_portfolio_context
from services.portfolio_dividend_calendar import build_portfolio_dividend_calendar
from services.portfolio_dividend_resolve import resolve_dividend_document


@pytest.fixture
def market_feed_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MASSIVE_API_KEY", "test-massive")
    monkeypatch.setenv("ALPHA_VANTAGE_API_KEY", "test-alpha")
    monkeypatch.setattr(market_calendars, "_CACHE", OrderedDict())
    monkeypatch.setattr(market_calendars, "_REQUEST_TIMES", defaultdict(deque))
    monkeypatch.setattr(market_calendars, "_IN_FLIGHT", set())


def test_payment_date_for_record_uses_payment_date_when_set() -> None:
    record = DividendRecord(
        ex_date=date(2026, 6, 10),
        payment_date=date(2026, 6, 28),
        amount=0.48,
    )
    assert payment_date_for_record(record) == date(2026, 6, 28)


def test_enrich_document_applies_local_csv_payment_dates(tmp_path: Path) -> None:
    csv_path = tmp_path / "KO_dividends.csv"
    csv_path.write_text(
        "ex_date,payment_date,amount\n2026-06-10,2026-06-27,0.485\n",
        encoding="utf-8",
    )
    doc = StockDocument(
        symbol="KO",
        name="Coca-Cola",
        dividend_history=[
            DividendRecord(
                ex_date=date(2026, 6, 10),
                payment_date=None,
                amount=0.485,
            ),
        ],
    )

    with patch("config.DOWNLOADS_DIR", tmp_path):
        clear_payment_date_cache()
        enrich_document_payment_dates(
            "KO",
            doc,
            fetch_remote=False,
            reference_date=date(2026, 6, 19),
        )

    assert doc.dividend_history[0].payment_date == date(2026, 6, 27)


@pytest.mark.parametrize(
    ("reference", "expected_pay"),
    [(date(2026, 6, 19), None), (date(2026, 6, 28), date(2026, 6, 27))],
)
def test_enrich_document_uses_median_lag_for_past_cash_dates(
    tmp_path: Path, reference: date, expected_pay: date | None
) -> None:
    csv_path = tmp_path / "KO_dividends.csv"
    csv_path.write_text(
        "ex_date,payment_date,amount\n"
        "2026-03-10,2026-03-28,0.485\n"
        "2025-12-10,2025-12-27,0.485\n"
        "2025-09-10,2025-09-26,0.485\n",
        encoding="utf-8",
    )
    doc = StockDocument(
        symbol="KO",
        name="Coca-Cola",
        dividend_history=[
            DividendRecord(
                ex_date=date(2026, 6, 10),
                payment_date=None,
                amount=0.485,
            ),
        ],
    )

    with patch("config.DOWNLOADS_DIR", tmp_path):
        clear_payment_date_cache()
        enrich_document_payment_dates(
            "KO",
            doc,
            fetch_remote=False,
            reference_date=reference,
        )

    # Median lag from CSV samples is 17 days (28-10, 27-10, 26-10 → 17).
    assert doc.dividend_history[0].payment_date == expected_pay


def test_enrich_document_applies_nasdaq_payment_dates() -> None:
    doc = StockDocument(
        symbol="KO",
        name="Coca-Cola",
        dividend_history=[
            DividendRecord(
                ex_date=date(2026, 6, 10),
                payment_date=None,
                amount=0.485,
            ),
        ],
    )
    lookup = PaymentDateLookup()
    lookup.by_ex_amount[(date(2026, 6, 10), 0.485)] = date(2026, 6, 27)
    lookup.by_ex[date(2026, 6, 10)] = date(2026, 6, 27)

    with patch(
        "services.dividend_payment_dates._build_payment_date_lookup",
        return_value=lookup,
    ):
        clear_payment_date_cache()
        enrich_document_payment_dates(
            "KO",
            doc,
            fetch_remote=True,
            reference_date=date(2026, 6, 19),
        )

    assert doc.dividend_history[0].payment_date == date(2026, 6, 27)


@pytest.mark.usefixtures("market_feed_keys")
def test_market_feeds_verify_dates_and_add_one_corroborated_announcement(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    today = date.today()
    saved_ex, missing_ex, conflicting_ex, announced_ex, foreign_ex, lone_ex = (
        today + timedelta(days=offset) for offset in (-110, -80, -40, 10, 15, 25)
    )
    saved_pay = saved_ex + timedelta(days=12)
    filled_pay = missing_ex + timedelta(days=15)
    announced_pay = announced_ex + timedelta(days=19)
    calls: list[str] = []

    def get(url: str, *, params: dict[str, Any], **kwargs: Any) -> SimpleNamespace:
        massive = "massive.com" in url
        ticker = params["ticker"] if massive else params["symbol"]
        calls.append(ticker)
        if massive:
            assert kwargs["headers"] == {"Authorization": "Bearer test-massive"}
            assert "apikey" not in params
        else:
            assert params["function"] == "DIVIDENDS"

        payments = [
            (saved_ex, saved_pay + timedelta(days=2), 0.25),
            (missing_ex, filled_pay, 0.26),
            (conflicting_ex, conflicting_ex + timedelta(days=12 if massive else 14), 0.27),
            (announced_ex, announced_pay, 0.28),
            (foreign_ex, foreign_ex + timedelta(days=12), 0.29),
        ]
        if massive:
            payments.append((lone_ex, lone_ex + timedelta(days=12), 0.28))
        rows = []
        for ex, pay, amount in payments:
            row: dict[str, Any] = {
                "ex_dividend_date": ex.isoformat(),
                "declaration_date": min(today, ex - timedelta(days=3)).isoformat(),
            }
            if massive:
                row.update(
                    ticker=ticker,
                    pay_date=pay.isoformat(),
                    cash_amount=amount * 2 if ex == missing_ex else amount,
                    split_adjusted_cash_amount=amount,
                    currency="CAD" if ex == foreign_ex else "USD",
                    frequency=4,
                )
            else:
                row.update(payment_date=pay.isoformat(), amount=str(amount))
            rows.append(row)
        payload = {"results": rows} if massive else {"symbol": ticker, "data": rows}
        return SimpleNamespace(status_code=200, json=lambda: payload)

    monkeypatch.setattr(market_calendars.requests, "get", get)
    monkeypatch.setattr("config.DOWNLOADS_DIR", tmp_path)
    monkeypatch.setattr(
        "services.dividend_payment_dates._nasdaq_api_payment_lookup",
        lambda symbol: PaymentDateLookup(),
    )
    monkeypatch.setattr(
        "services.dividend_payment_dates._yahoo_payment_lookup", lambda symbol: PaymentDateLookup()
    )
    records = [
        DividendRecord(saved_ex, saved_pay, 0.25),
        DividendRecord(missing_ex, None, 0.26),
        DividendRecord(conflicting_ex, None, 0.27),
    ]
    document = StockDocument(symbol="CHECK", name="Dividend fixture", dividend_history=records)
    used = enrich_document_payment_dates("CHECK", document, fetch_remote=True, reference_date=today)

    assert {"Massive", "Alpha Vantage"} <= used
    assert document.dividend_history == [
        DividendRecord(saved_ex, saved_pay, 0.25),
        DividendRecord(missing_ex, filled_pay, 0.26),
        DividendRecord(conflicting_ex, None, 0.27),
        DividendRecord(announced_ex, announced_pay, 0.28),
    ]
    assert records[1].payment_date is None

    # A regular portfolio read uses cached declarations and exposes their provenance.
    reread, status = resolve_dividend_document("CHECK", document, fetch_remote=False)
    assert reread is not None
    assert len(reread.dividend_history) == 4
    assert reread.dividend_history[2].payment_date is None
    assert {"Massive", "Alpha Vantage"} <= set(status.payment_date_sources)
    assert market_calendars.dividend_calendars("CHECK.TO", fetch_remote=True) == {}
    assert calls == ["CHECK", "CHECK"]

    ctx = create_portfolio_context(tmp_path / "portfolio.db")
    ctx.portfolio.upsert_holding("CHECK", shares=10, avg_cost_per_share=20)
    ctx.receipts.upsert_broker_receipt(
        symbol="CHECK",
        ex_date=today - timedelta(days=7),
        pay_date=today,
        per_share_usd=4.1,
        shares_held=10,
        gross_usd=41,
        withholding_usd=4.1,
        net_usd=36.9,
        dedup_key="workspace-confirmed-cash",
    )
    calendar = build_portfolio_dividend_calendar(
        ctx.portfolio.list_open_holdings(),
        vector_docs={"CHECK": reread},
        stock_data={},
        reference_date=today,
        receipt_store=ctx.receipts,
        months_ahead=2,
    )
    listed = [
        item for month in calendar.months for item in month.holdings if item.ex_date == announced_ex
    ]
    assert [(item.source_label, item.payment_date, item.expected_cash) for item in listed] == [
        ("Market estimate", announced_pay, 2.8)
    ]
    assert calendar.current_month.received_cash == 41
    assert calendar.current_month.posted_net_cash == 36.9


@pytest.mark.usefixtures("market_feed_keys")
def test_massive_refresh_is_bounded_and_reads_cache_without_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ALPHA_VANTAGE_API_KEY")
    calls: list[str] = []

    def fetch(
        _feed: object, symbol: str, _key: str
    ) -> tuple[market_calendars.DividendAnnouncement, ...]:
        calls.append(symbol)
        return (market_calendars.DividendAnnouncement(date(2026, 12, 3), date(2026, 12, 23), 0.25),)

    monkeypatch.setattr(market_calendars, "_fetch", fetch)
    assert market_calendars.dividend_calendars("KO") == {}
    for ticker in ("KO", "IBM", "PEP", "VZ", "O", "MSFT"):
        market_calendars.dividend_calendars(ticker, fetch_remote=True)

    assert calls == ["KO", "IBM", "PEP", "VZ", "O"]
    assert len(market_calendars.dividend_calendars("KO")["Massive"]) == 1
    assert market_calendars.dividend_calendars("MSFT") == {}
    assert len(calls) == 5


def test_sync_receipt_updates_pay_date(tmp_path: Path) -> None:
    import sqlite3

    db = tmp_path / "portfolio.db"
    with sqlite3.connect(db) as connection:
        connection.execute("CREATE TABLE holdings (symbol TEXT PRIMARY KEY)")
    store = DividendReceiptStore(db)
    store.sync_receipt(
        "KO",
        ex_date=date(2026, 6, 10),
        pay_date=date(2026, 6, 24),
        per_share_usd=0.485,
        shares_held=10.0,
        gross_usd=4.85,
    )
    outcome = store.sync_receipt(
        "KO",
        ex_date=date(2026, 6, 10),
        pay_date=date(2026, 6, 28),
        per_share_usd=0.485,
        shares_held=10.0,
        gross_usd=4.85,
    )
    assert outcome == "updated"
    rows = store.list_for_symbol("KO")
    assert len(rows) == 1
    assert rows[0].pay_date == date(2026, 6, 28)


def test_reconcile_fixes_stale_pay_dates(tmp_path: Path) -> None:
    db = tmp_path / "portfolio.db"
    portfolio = PortfolioStore(db_path=db, seed=False)
    journal = PurchaseJournalStore(db_path=db, seed=False)
    portfolio.upsert_holding("KO", shares=10, avg_cost_per_share=50.0)
    journal.add_purchase("KO", date(2024, 1, 1), 48.0)

    doc = StockDocument(
        symbol="KO",
        name="Coca-Cola",
        dividend_history=[
            DividendRecord(
                ex_date=date(2026, 6, 10),
                payment_date=date(2026, 6, 28),
                amount=0.485,
            ),
        ],
        payment_frequency=4,
        annual_dividend=1.94,
    )

    ctx = create_portfolio_context(db_path=db)
    receipt_store = DividendReceiptStore(db)
    receipt_store.sync_receipt(
        "KO",
        ex_date=date(2026, 6, 10),
        pay_date=date(2026, 6, 24),
        per_share_usd=0.485,
        shares_held=10.0,
        gross_usd=4.85,
    )

    documents = {"KO": doc}
    stats = reconcile_receipt_dates(
        ctx,
        portfolio.list_holdings(),
        documents,
        reference_date=date(2026, 6, 30),
    )

    assert stats.receipts_updated >= 1
    assert stats.pay_dates_corrected >= 1
    fixed = receipt_store.list_for_symbol("KO")[0]
    assert fixed.pay_date == date(2026, 6, 28)


def test_reconcile_skips_ibkr_receipts(tmp_path: Path) -> None:
    db = tmp_path / "portfolio.db"
    portfolio = PortfolioStore(db_path=db, seed=False)
    portfolio.upsert_holding("KO", shares=10, avg_cost_per_share=50.0)

    doc = StockDocument(
        symbol="KO",
        name="Coca-Cola",
        dividend_history=[
            DividendRecord(
                ex_date=date(2026, 6, 10),
                payment_date=date(2026, 6, 28),
                amount=0.485,
            ),
        ],
        payment_frequency=4,
        annual_dividend=1.94,
    )

    ctx = create_portfolio_context(db_path=db)
    receipt_store = DividendReceiptStore(db)
    receipt_store.sync_receipt(
        "KO",
        ex_date=date(2026, 6, 10),
        pay_date=date(2026, 6, 24),
        per_share_usd=0.485,
        shares_held=10.0,
        gross_usd=4.85,
        source="ibkr",
    )

    stats = reconcile_receipt_dates(
        ctx,
        portfolio.list_holdings(),
        {"KO": doc},
        reference_date=date(2026, 6, 30),
    )

    assert stats.receipts_updated == 0
    unchanged = receipt_store.list_for_symbol("KO")[0]
    assert unchanged.pay_date == date(2026, 6, 24)
    assert unchanged.source == "ibkr"
