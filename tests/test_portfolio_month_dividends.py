"""Current-month paid dividend summaries."""
# ruff: noqa: S101

from __future__ import annotations

from dataclasses import replace
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from data_ingestion.dividend_receipt_store import BrokerDividendSchedule, DividendReceipt
from data_ingestion.models import DividendRecord, StockDocument
from data_ingestion.portfolio_store import PortfolioHolding, PortfolioStore
from services.portfolio_dividend_calendar import (
    HoldingMonthDividend,
    MonthDividendExposure,
    month_start,
)
from services.portfolio_dividend_sync_service import sync_received_dividends
from services.portfolio_month_dividends import (
    CurrentMonthPaidDividends,
    current_month_paid_dividends,
    month_label_for,
    net_received_through,
    receipt_totals_for_month,
)
from ui.theme import PORTFOLIO_SECTION_LABELS, resolve_portfolio_section_label


def test_month_dividend_exposure_received_cash() -> None:
    month = month_start(date(2026, 5, 19))
    exposure = MonthDividendExposure(
        month_start=month,
        label="May 2026",
        total_cash=120.0,
        holdings=[
            HoldingMonthDividend(
                symbol="KO",
                company="Coca-Cola",
                shares=10,
                expected_cash=50.0,
                per_share=5.0,
                payment_date=date(2026, 5, 10),
                ex_date=date(2026, 4, 28),
                status="received",
            ),
            HoldingMonthDividend(
                symbol="O",
                company="Realty Income",
                shares=20,
                expected_cash=70.0,
                per_share=3.5,
                payment_date=date(2026, 5, 25),
                ex_date=date(2026, 5, 12),
                status="scheduled",
            ),
        ],
    )
    assert exposure.received_cash == 50.0
    assert exposure.received_payer_count == 1
    assert exposure.total_cash == pytest.approx(120.0)


def test_month_comparison_chart_keeps_posted_cash_and_market_estimates_distinct() -> None:
    from services.portfolio_dividend_calendar import (
        PortfolioDividendCalendar,
        create_month_comparison_chart,
    )

    last = MonthDividendExposure(
        month_start=date(2026, 4, 1),
        label="April 2026",
        total_cash=200.0,
        holdings=[
            HoldingMonthDividend(
                symbol="KO",
                company="Coca-Cola",
                shares=10,
                expected_cash=200.0,
                per_share=20.0,
                payment_date=date(2026, 4, 15),
                ex_date=date(2026, 4, 1),
                status="received",
            ),
        ],
    )
    current = MonthDividendExposure(
        month_start=date(2026, 5, 1),
        label="May 2026",
        total_cash=120.0,
        holdings=[
            HoldingMonthDividend(
                symbol="KO",
                company="Coca-Cola",
                shares=10,
                expected_cash=50.0,
                per_share=5.0,
                payment_date=date(2026, 5, 10),
                ex_date=date(2026, 4, 28),
                status="received",
            ),
            HoldingMonthDividend(
                symbol="O",
                company="Realty Income",
                shares=20,
                expected_cash=70.0,
                per_share=3.5,
                payment_date=date(2026, 5, 25),
                ex_date=date(2026, 5, 12),
                status="scheduled",
            ),
        ],
    )
    nxt = MonthDividendExposure(
        month_start=date(2026, 6, 1),
        label="June 2026",
        total_cash=90.0,
        holdings=[
            HoldingMonthDividend(
                symbol="O",
                company="Realty Income",
                shares=20,
                expected_cash=90.0,
                per_share=4.5,
                payment_date=date(2026, 6, 25),
                ex_date=None,
                status="projected",
            )
        ],
    )
    assert current.received_cash == pytest.approx(50.0)
    assert current.total_cash == pytest.approx(120.0)

    calendar = PortfolioDividendCalendar(
        last_month=last,
        current_month=current,
        next_month=nxt,
        reference_date=date(2026, 5, 19),
    )
    fig = create_month_comparison_chart(calendar)
    if fig is None:
        pytest.skip("plotly unavailable")
    assert fig.layout.barmode == "group"
    assert {bar.name: bar.y for bar in fig.data} == {
        "Posted cash": (200.0, 50.0, 0.0),
        "Market estimate": (0.0, 70.0, 90.0),
    }


def test_month_label_for_may_2026() -> None:
    assert month_label_for(date(2026, 5, 19)) == "May 2026"


def test_receipt_totals_for_month_empty_db(tmp_path: Path) -> None:
    import sqlite3

    from data_ingestion.dividend_receipt_store import DividendReceiptStore

    db = tmp_path / "portfolio.db"
    with sqlite3.connect(db) as connection:
        connection.execute("CREATE TABLE holdings (symbol TEXT PRIMARY KEY)")

    gross, count, _net = receipt_totals_for_month(
        2026,
        5,
        through=date(2026, 5, 19),
        store=DividendReceiptStore(db),
    )
    assert gross == 0.0
    assert count == 0


def test_receipt_totals_for_month_filters_to_open_symbols(tmp_path: Path) -> None:
    from data_ingestion.dividend_receipt_store import DividendReceiptStore

    db = tmp_path / "portfolio.db"
    store = DividendReceiptStore(db)
    store.sync_receipt(
        "KO",
        ex_date=date(2026, 4, 28),
        pay_date=date(2026, 5, 10),
        per_share_usd=0.5,
        shares_held=10.0,
        gross_usd=5.0,
        source="ibkr",
    )
    store.sync_receipt(
        "VZ",
        ex_date=date(2026, 4, 28),
        pay_date=date(2026, 5, 12),
        per_share_usd=0.67,
        shares_held=8.0,
        gross_usd=5.36,
        source="ibkr",
    )

    gross_all, count_all, _net = receipt_totals_for_month(
        2026,
        5,
        through=date(2026, 5, 31),
        store=store,
    )
    gross_open, count_open, _net = receipt_totals_for_month(
        2026,
        5,
        through=date(2026, 5, 31),
        store=store,
        symbols={"KO"},
    )

    assert gross_all == pytest.approx(10.36)
    assert count_all == 2
    assert gross_open == pytest.approx(5.0)
    assert count_open == 1


def test_current_month_card_uses_open_holdings_only(monkeypatch: pytest.MonkeyPatch) -> None:
    holding = PortfolioHolding(
        symbol="KO",
        shares=10.0,
        avg_cost_per_share=50.0,
        acquisition_value=500.0,
        commission=0.0,
        dividends_paid=0.0,
        estimated_avg_price=50.0,
        sort_order=0,
    )
    seen: dict[str, set[str] | None] = {}

    def _totals(*args: object, **kwargs: object) -> tuple[float, int, float]:
        symbols = kwargs.get("symbols")
        seen["symbols"] = symbols if isinstance(symbols, set) else None
        return 10.0, 1, 8.5

    payment = DividendReceipt(
        "KO", date(2026, 5, 25), date(2026, 6, 11), 0.5, 10.0, 5.0, broker_account="test-a"
    )
    matched = replace(payment, pay_date=date(2026, 6, 9))
    other_account = replace(payment, broker_account="test-b")
    next_month = replace(payment, pay_date=date(2026, 7, 1), ex_date=date(2026, 6, 5))
    sold = replace(payment, symbol="JNJ", pay_date=date(2026, 6, 10))

    def _posted(start: date, end: date, *, symbols: set[str]) -> list[DividendReceipt]:
        assert start <= matched.pay_date <= end
        assert symbols == {"KO"}
        return [matched]

    monkeypatch.setattr(
        "services.portfolio_month_dividends.create_portfolio_context",
        lambda db_path=None: SimpleNamespace(
            portfolio=SimpleNamespace(list_open_holdings=lambda: [holding]),
            receipts=SimpleNamespace(
                list_broker_dividend_schedules=lambda: [
                    BrokerDividendSchedule(date(2026, 6, 1), date(2026, 6, 5), [payment, sold]),
                    BrokerDividendSchedule(
                        date(2026, 6, 1), date(2026, 6, 5), [other_account, next_month]
                    ),
                ],
                list_posted_between=_posted,
            ),
        ),
    )
    monkeypatch.setattr(
        "services.portfolio_dividend_cash.resolve_dividend_documents",
        lambda *args, **kwargs: ({}, {}),
    )
    monkeypatch.setattr("services.portfolio_month_dividends.receipt_totals_for_month", _totals)

    paid = current_month_paid_dividends(rows=[], reference_date=date(2026, 6, 10))

    assert paid is not None
    assert seen["symbols"] == {"KO"}
    assert paid.gross_usd == 10.0
    assert paid.net_usd == 8.5
    assert paid.net_is_estimate is False
    assert paid.through_date == date(2026, 6, 10)
    assert paid.statement_through == date(2026, 6, 5)
    assert paid.scope == "open_holdings"
    assert paid.pending_broker_gross_usd == 5.0
    assert paid.next_broker_payment_date == date(2026, 6, 11)


def test_portfolio_section_labels_renamed() -> None:
    assert [
        "Home",
        "Holdings",
        "Dividend income",
        "Dividend growth",
        "Purchase journal",
        "Deposits & benchmarks",
        "Growth screen",
    ] == PORTFOLIO_SECTION_LABELS


def test_net_received_through_applies_withholding() -> None:
    assert net_received_through(100.0, year=2025) == 90.0
    assert net_received_through(100.0, year=2026) == 90.0
    assert net_received_through(0.0, year=2026) is None


def test_compute_month_received_uses_journal_shares_and_pay_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from data_ingestion.models import DividendRecord, StockDocument
    from services.portfolio_month_dividends import compute_month_received_from_holdings
    from services.portfolio_purchase_journal_service import EstimatedPurchaseLot

    holding = PortfolioHolding(
        symbol="KO",
        shares=100.0,
        avg_cost_per_share=50.0,
        acquisition_value=5000.0,
        commission=0.0,
        dividends_paid=0.0,
        estimated_avg_price=50.0,
        sort_order=0,
    )
    doc = StockDocument(
        symbol="KO",
        name="Coca-Cola",
        dividend_history=[
            DividendRecord(
                ex_date=date(2026, 6, 10),
                payment_date=date(2026, 6, 15),
                amount=0.485,
            ),
            DividendRecord(date(2026, 6, 10), date(2026, 6, 15), 0.485),
            DividendRecord(
                ex_date=date(2026, 6, 12),
                payment_date=date(2026, 6, 15),
                amount=2.71,  # annual lump — must normalize
            ),
        ],
        payment_frequency=4,
        annual_dividend=2.71,
    )
    lots = [
        EstimatedPurchaseLot(
            symbol="KO",
            purchase_date=date(2024, 1, 1),
            label="01 Jan 2024",
            price_usd=50.0,
            estimated_shares=10.0,
            estimated_value_usd=500.0,
        ),
    ]
    monkeypatch.setattr(
        "services.portfolio_holding_detail_service.PortfolioHoldingDetailService.estimated_lots_for_symbol",
        lambda self, symbol: lots if symbol == "KO" else [],
    )
    with patch(
        "services.portfolio_holding_detail_service.PortfolioHoldingDetailService.stored_dividend_history"
    ) as imported:
        gross, count = compute_month_received_from_holdings(
            [holding], {"KO": doc}, reference_date=date(2026, 6, 19)
        )

    imported.assert_not_called()
    assert count == 1
    assert gross == pytest.approx(31.95, rel=0.01)


def test_current_month_paid_prefers_synced_receipts_over_compute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from data_ingestion.models import DividendRecord, StockDocument
    from data_ingestion.portfolio_store import PortfolioHolding

    holding = PortfolioHolding(
        symbol="KO",
        shares=10.0,
        avg_cost_per_share=50.0,
        acquisition_value=500.0,
        commission=0.0,
        dividends_paid=0.0,
        estimated_avg_price=50.0,
        sort_order=0,
    )
    doc = StockDocument(
        symbol="KO",
        name="Coca-Cola",
        dividend_history=[
            DividendRecord(
                ex_date=date(2026, 6, 10),
                payment_date=date(2026, 6, 15),
                amount=0.485,
            ),
        ],
        payment_frequency=4,
        annual_dividend=1.94,
    )

    monkeypatch.setattr(
        "services.portfolio_month_dividends.create_portfolio_context",
        lambda: type(
            "Ctx",
            (),
            {"portfolio": type("Store", (), {"list_open_holdings": lambda self: [holding]})()},
        )(),
    )
    monkeypatch.setattr(
        "services.portfolio_month_dividends.receipt_totals_for_month",
        lambda *args, **kwargs: (489.22, 12, 430.0),
    )
    monkeypatch.setattr(
        "services.portfolio_month_dividends.compute_month_received_from_holdings",
        lambda *args, **kwargs: (4.85, 1),
    )
    monkeypatch.setattr(
        "services.portfolio_dividend_cash.collect_dividend_data_warnings",
        lambda *args, **kwargs: [],
    )
    monkeypatch.setattr(
        "services.portfolio_dividend_cash.render_dividend_data_warnings_streamlit",
        lambda *args, **kwargs: None,
    )

    snapshot = current_month_paid_dividends(
        preload=type(
            "Preload",
            (),
            {
                "vector_docs": {"KO": doc},
                "stock_data": {},
                "yield_channels": {},
                "dividend_statuses": {},
            },
        )(),
        reference_date=date(2026, 6, 19),
    )

    assert snapshot is not None
    assert snapshot.gross_usd == 489.22
    assert snapshot.payer_count == 12


def test_sync_stores_gross_and_net_monthly_totals(tmp_path: Path) -> None:
    def _doc_with_dividends() -> StockDocument:
        return StockDocument(
            symbol="KO",
            name="Coca-Cola",
            dividend_history=[
                DividendRecord(
                    ex_date=date(2024, 3, 14),
                    payment_date=date(2024, 4, 1),
                    amount=0.46,
                ),
            ],
        )

    db = tmp_path / "portfolio.db"
    portfolio = PortfolioStore(db_path=db, seed=False)
    from data_ingestion.purchase_journal_store import PurchaseJournalStore

    journal = PurchaseJournalStore(db_path=db, seed=False)
    portfolio.upsert_holding("KO", shares=10, avg_cost_per_share=50.0)
    journal.add_purchase("KO", date(2024, 1, 1), 48.0)

    with patch(
        "services.portfolio_dividend_sync_service._load_documents",
        return_value={"KO": _doc_with_dividends()},
    ):
        sync_received_dividends(db_path=db)

    from data_ingestion.dividend_income_store import DividendIncomeStore

    store = DividendIncomeStore(db, seed=False)
    april = next(item for item in store.list_dividends() if item.year == 2024 and item.month == 4)
    assert april.gross_usd == pytest.approx(4.79, rel=0.01)
    assert april.net_usd == pytest.approx(4.31, rel=0.01)


def test_current_month_paid_excludes_receipts_when_all_positions_are_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from services.portfolio_context import create_portfolio_context
    from services.portfolio_dividend_cash import resolve_month_dividend_cash

    ctx = create_portfolio_context(tmp_path / "portfolio.db")
    ctx.portfolio.upsert_holding("KO", shares=10, avg_cost_per_share=50.0)
    ctx.receipts.upsert_broker_receipt(
        symbol="KO",
        ex_date=date(2026, 5, 28),
        pay_date=date(2026, 6, 5),
        per_share_usd=0.5,
        shares_held=10,
        gross_usd=5,
        withholding_usd=0.5,
        net_usd=4.5,
        dedup_key="ko-jun",
    )
    ctx.portfolio.drop_holding("KO")
    monkeypatch.setattr(
        "services.portfolio_month_dividends.create_portfolio_context",
        lambda: ctx,
    )

    today = date(2026, 6, 10)
    snapshot = current_month_paid_dividends(
        rows=[SimpleNamespace(ticker="KO", ex_dividend_date=None, dividend_pay_date=None)],
        reference_date=today,
    )
    assert snapshot is not None
    assert snapshot.gross_usd == 0.0
    assert snapshot.net_usd is None
    assert snapshot.through_date == today
    assert snapshot.through_label == "through 10 Jun"
    assert snapshot.payer_count == 0
    cash = resolve_month_dividend_cash(
        year=2026,
        month=6,
        through=today,
        holdings=ctx.portfolio.list_open_holdings(),
        vector_docs={},
        receipt_store=ctx.receipts,
    )
    assert cash.gross_usd == 0.0
    assert cash.payer_count == 0
    assert ctx.receipts.monthly_gross_totals()[(2026, 6)] == 5.0


def test_current_month_paid_through_label() -> None:
    paid = CurrentMonthPaidDividends(
        month_label="June 2026",
        through_date=date(2026, 6, 19),
        gross_usd=50.0,
        net_usd=42.0,
        payer_count=2,
    )
    assert paid.through_label == "through 19 Jun"


def test_resolve_portfolio_section_label_legacy_overview_maps_home() -> None:
    assert resolve_portfolio_section_label(None) == "Home"
    assert resolve_portfolio_section_label("Overview") == "Home"
    assert resolve_portfolio_section_label("Income") == "Dividend income"
    assert resolve_portfolio_section_label("Home") == "Home"
