"""Tests for canonical dividend document resolution and warnings."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

from data_ingestion.dividend_receipt_store import DividendReceipt
from data_ingestion.models import DividendRecord, StockDocument
from data_ingestion.portfolio_store import PortfolioHolding
from services.portfolio_dividend_cash import (
    build_merged_dividend_income_records,
    collect_dividend_data_warnings,
    resolve_dividend_documents,
    resolve_month_dividend_cash,
)
from services.portfolio_dividend_resolve import PortfolioDividendStatus


def _holding(symbol: str = "KO", *, dividends_paid: float = 0.0) -> PortfolioHolding:
    return PortfolioHolding(
        symbol=symbol,
        shares=10.0,
        avg_cost_per_share=50.0,
        acquisition_value=500.0,
        commission=0.0,
        dividends_paid=dividends_paid,
        estimated_avg_price=50.0,
        sort_order=0,
    )


def test_resolve_dividend_documents_fills_missing_from_library() -> None:
    preload = SimpleNamespace(
        vector_docs={"KO": StockDocument(symbol="KO", name="KO", dividend_history=[])},
        dividend_statuses={},
    )
    pep_doc = StockDocument(
        symbol="PEP",
        name="Pepsi",
        dividend_history=[
            DividendRecord(ex_date=date(2026, 1, 15), payment_date=date(2026, 2, 1), amount=1.0),
        ],
    )

    ko_doc = StockDocument(symbol="KO", name="KO", dividend_history=[])
    with patch(
        "services.portfolio_dividend_resolve.load_resolved_portfolio_documents",
        return_value=({"KO": ko_doc, "PEP": pep_doc}, {}),
    ):
        docs, _ = resolve_dividend_documents([_holding("KO"), _holding("PEP")], preload)

    assert "KO" in docs
    assert "PEP" in docs
    assert len(docs["PEP"].dividend_history or []) == 1


def test_collect_warnings_requires_evidence_of_dividend_income() -> None:
    holdings = [
        _holding("NOHISTORY"),
        _holding("NOPAYOUT"),
        _holding("PAST", dividends_paid=20.0),
        _holding("EXPECTED"),
        _holding("DOCUMENTED"),
    ]
    statuses = {
        symbol: PortfolioDividendStatus(
            symbol=symbol,
            history_count=0,
            sources_checked=("market library",),
            sources_found=(),
            payment_date_sources=(),
        )
        for symbol in ("NOHISTORY", "PAST", "DOCUMENTED")
    }
    docs = {
        "NOPAYOUT": StockDocument(
            symbol="NOPAYOUT",
            name="No payout",
            annual_dividend=0.0,
            dividend_history=[
                DividendRecord(ex_date=date(2025, 1, 1), payment_date=None, amount=0.0)
            ],
        ),
        "EXPECTED": StockDocument(symbol="EXPECTED", name="Expected payout", annual_dividend=1.0),
        "DOCUMENTED": StockDocument(
            symbol="DOCUMENTED",
            name="Documented payout",
            dividend_history=[
                DividendRecord(ex_date=date(2025, 1, 1), payment_date=None, amount=1.0)
            ],
        ),
    }
    rows = [
        SimpleNamespace(
            ticker="NOHISTORY",
            annual_income=0.0,
            dividend_data_status=statuses["NOHISTORY"].missing_message,
        )
    ]

    warnings = collect_dividend_data_warnings(holdings, docs, statuses, rows=rows)

    assert {warning.symbol: warning.level for warning in warnings} == {
        "PAST": "missing_history",
        "EXPECTED": "metadata_only",
    }


def test_resolve_month_dividend_cash_prefers_single_posted_receipt_snapshot() -> None:
    with (
        patch(
            "services.portfolio_month_dividends.receipt_totals_for_month",
            return_value=(50.0, 1, 44.0),
        ) as receipt_totals,
        patch(
            "services.portfolio_month_dividends.compute_month_received_from_holdings"
        ) as estimate,
    ):
        cash = resolve_month_dividend_cash(
            year=2026,
            month=6,
            through=date(2026, 6, 19),
            holdings=[_holding()],
            vector_docs={},
        )

    receipt_totals.assert_called_once()
    estimate.assert_not_called()
    assert cash.gross_usd == 50.0
    assert cash.payer_count == 1
    assert cash.net_usd == 44.0
    assert cash.source == "receipts"
    assert cash.net_is_estimate is False


def test_resolve_month_dividend_cash_estimates_when_receipts_are_absent() -> None:
    with (
        patch(
            "services.portfolio_month_dividends.receipt_totals_for_month",
            return_value=(0.0, 0, 0.0),
        ),
        patch(
            "services.portfolio_month_dividends.compute_month_received_from_holdings",
            return_value=(100.0, 1),
        ),
    ):
        cash = resolve_month_dividend_cash(
            year=2026,
            month=6,
            through=date(2026, 6, 19),
            holdings=[_holding()],
            vector_docs={},
        )
    assert cash.gross_usd == 100.0
    assert cash.payer_count == 1
    assert cash.source == "computed"
    assert cash.net_is_estimate is True


def test_build_merged_dividend_income_records_fills_current_month_from_compute() -> None:
    today = date.today()
    store = SimpleNamespace(list_dividends=lambda: [])
    receipts = SimpleNamespace(
        list_posted_between=lambda *args, **kwargs: [], list_broker_dividend_schedules=list
    )
    ctx = SimpleNamespace(
        dividends=store,
        receipts=receipts,
        portfolio=SimpleNamespace(list_open_holdings=lambda: [_holding()]),
        detail=None,
    )

    with (
        patch(
            "services.portfolio_context.create_portfolio_context",
            return_value=ctx,
        ),
        patch(
            "services.portfolio_dividend_cash.resolve_dividend_documents",
            return_value=({}, {}),
        ),
        patch(
            "services.portfolio_dividend_cash.resolve_month_dividend_cash",
            return_value=SimpleNamespace(
                gross_usd=42.0, net_usd=37.8, payer_count=2, source="computed"
            ),
        ),
    ):
        records = build_merged_dividend_income_records(
            store=store,
            receipt_store=receipts,
            holdings=[_holding()],
            preload=None,
        )

    current = [item for item in records if item.year == today.year and item.month == today.month]
    assert len(current) == 1
    assert current[0].gross_usd == 42.0
    assert current[0].net_usd == 37.8


def test_merged_records_keep_broker_withholding() -> None:
    store = SimpleNamespace(list_dividends=lambda: [])
    receipts = SimpleNamespace(
        list_broker_dividend_schedules=list,
        list_posted_between=lambda *args, computed_only=False: []
        if computed_only
        else [
            DividendReceipt(
                "KO", date(2026, 5, 1), date(2026, 5, 15), 1.0, 100, 100.0, net_usd=85.0
            )
        ],
    )
    ctx = SimpleNamespace(
        dividends=store,
        receipts=receipts,
        portfolio=SimpleNamespace(list_open_holdings=lambda: []),
    )
    with patch(
        "services.portfolio_context.create_portfolio_context",
        return_value=ctx,
    ):
        records = build_merged_dividend_income_records(
            store=store,
            receipt_store=receipts,
            holdings=[],
            preload=None,
        )
    assert len(records) == 1
    assert records[0].gross_usd == 100.0
    assert records[0].net_usd == 85.0
    assert records[0].tax_withheld_usd == 15.0


def test_posted_receipts_replace_inflated_month_and_exclude_future_months() -> None:
    from data_ingestion.dividend_income_store import MonthlyNetDividend

    this_year = date.today().year
    future_year = this_year + 1
    store = SimpleNamespace(
        list_dividends=lambda: [
            MonthlyNetDividend(date(this_year, 1, 1), this_year, 1, "Jan", 9.0, 55, 20.0, 11.0),
            MonthlyNetDividend(
                date(future_year, 1, 1), future_year, 1, "Jan", 90.0, 10, 100.0, 10.0
            ),
        ]
    )
    receipts = SimpleNamespace(
        list_broker_dividend_schedules=list,
        list_posted_between=lambda *args, computed_only=False: []
        if computed_only
        else [
            DividendReceipt(
                "KO", date(this_year, 1, 1), date(this_year, 1, 15), 1.0, 10, 10.0, net_usd=9.0
            )
        ],
    )
    ctx = SimpleNamespace(dividends=store, receipts=receipts)
    with patch("services.portfolio_context.create_portfolio_context", return_value=ctx):
        records = build_merged_dividend_income_records(
            store=store, receipt_store=receipts, holdings=[]
        )

    assert len(records) == 1
    assert records[0].gross_usd == 10.0
    assert records[0].net_usd == 9.0
    assert records[0].tax_withheld_usd == 1.0


def test_completed_months_use_estimates_for_missing_payments(tmp_path) -> None:
    from services.portfolio_context import create_portfolio_context
    from services.portfolio_dividend_calendar import (
        build_portfolio_dividend_calendar,
        create_month_comparison_chart,
    )

    ctx = create_portfolio_context(db_path=tmp_path / "portfolio.db")
    for symbol in ("KO", "IBM", "SBUX"):
        ctx.portfolio.upsert_holding(symbol, shares=10, avg_cost_per_share=40)
        ctx.journal.add_purchase(symbol, date(2026, 1, 1), 40, shares=10)

    def save_payment(symbol, ex_date, pay_date, gross, *, imported=False, net=None):
        if imported:
            ctx.receipts.upsert_broker_receipt(
                symbol=symbol,
                ex_date=ex_date,
                pay_date=pay_date,
                per_share_usd=gross / 10,
                shares_held=10,
                gross_usd=gross,
                withholding_usd=gross - net,
                net_usd=net,
                dedup_key=f"{symbol}-{pay_date}",
            )
        else:
            ctx.receipts.sync_receipt(
                symbol,
                ex_date=ex_date,
                pay_date=pay_date,
                per_share_usd=gross / 10,
                shares_held=10,
                gross_usd=gross,
            )

    save_payment("IBM", date(2026, 6, 10), date(2026, 6, 10), 10, imported=True, net=9)
    save_payment("IBM", date(2026, 9, 10), date(2026, 9, 10), 10, imported=True, net=9)
    save_payment("KO", date(2026, 9, 21), date(2026, 10, 15), 20)
    save_payment("KO", date(2026, 11, 1), date(2026, 11, 16), 100, imported=True, net=85)
    save_payment("KO", date(2026, 11, 1), date(2026, 11, 20), 101)
    # This cached estimate used a generic two-week lag. The broker history puts it in December.
    save_payment("IBM", date(2026, 11, 10), date(2026, 11, 24), 10)

    docs = {
        "IBM": StockDocument(
            symbol="IBM",
            name="IBM",
            dividend_history=[
                DividendRecord(date(2026, 5, 10), None, 1),
                DividendRecord(date(2026, 8, 10), None, 1),
                DividendRecord(date(2026, 11, 10), None, 1),
            ],
        ),
        "SBUX": StockDocument(
            symbol="SBUX",
            name="Starbucks",
            dividend_history=[
                DividendRecord(date(2026, 11, 13), date(2026, 11, 27), 0.6),
            ],
        ),
    }
    reference = date(2026, 12, 1)
    holdings = ctx.portfolio.list_open_holdings()

    def history():
        return {
            row.period_key: row
            for row in build_merged_dividend_income_records(
                holdings=holdings, reference_date=reference
            )
        }

    with (
        patch("services.portfolio_context.create_portfolio_context", return_value=ctx),
        patch(
            "services.portfolio_dividend_cash.resolve_dividend_documents", return_value=(docs, {})
        ),
    ):
        records = history()
        assert records["2026-10"].gross_usd == 20
        assert records["2026-10"].net_usd == 18
        assert records["2026-10"].source == "Estimated from payment history"
        assert records["2026-11"].gross_usd == 106
        assert records["2026-11"].net_usd == 90.4
        assert records["2026-11"].source == "Broker receipts + estimate"

        calendar = build_portfolio_dividend_calendar(
            holdings,
            vector_docs=docs,
            stock_data={},
            reference_date=reference,
            receipt_store=ctx.receipts,
        )
        assert calendar.last_month.received_cash == 100
        assert calendar.last_month.estimated_paid_cash == 6
        chart = create_month_comparison_chart(calendar)
        assert chart.data[0].customdata[0] == "Posted and estimated gross"

        # A broker payment with a different ex-date/amount replaces the estimate on its cash date.
        save_payment("SBUX", date(2026, 11, 27), date(2026, 11, 27), 7, imported=True, net=6)
        records = history()
        assert records["2026-11"].gross_usd == 107
        assert records["2026-11"].net_usd == 91
        assert records["2026-11"].source == "Broker receipts"
