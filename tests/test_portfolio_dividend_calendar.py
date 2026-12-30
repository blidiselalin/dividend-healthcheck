"""Monthly portfolio dividend calendar — amounts, months, and share counts."""
# ruff: noqa: S101

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from data_ingestion.models import DividendRecord, StockDocument
from data_ingestion.portfolio_store import PortfolioHolding
from services.portfolio_dividend_calendar import build_portfolio_dividend_calendar


@pytest.fixture(autouse=True)
def _no_journal_lots(monkeypatch: pytest.MonkeyPatch) -> None:
    """Use holding.shares in unit tests (no portfolio DB journal interference)."""
    monkeypatch.setattr(
        "services.portfolio_holding_detail_service.PortfolioHoldingDetailService.estimated_lots_for_symbol",
        lambda self, symbol: [],
    )


def _monthly_records(amount: float = 0.27) -> list[DividendRecord]:
    return [
        DividendRecord(
            ex_date=date(2025, month, 15),
            payment_date=date(2025, month, 28),
            amount=amount,
        )
        for month in range(1, 13)
    ] + [
        DividendRecord(
            ex_date=date(2026, month, 15),
            payment_date=date(2026, month, 28),
            amount=amount,
        )
        for month in range(1, 6)
    ]


def _quarterly_records(amount: float = 0.48) -> list[DividendRecord]:
    months = (3, 6, 9, 12)
    records: list[DividendRecord] = []
    for year in (2024, 2025, 2026):
        for month in months:
            if year == 2026 and month > 6:
                continue
            records.append(
                DividendRecord(
                    ex_date=date(year, month, 10),
                    payment_date=date(year, month, 25),
                    amount=amount,
                )
            )
    return records


def test_monthly_portfolio_june_projection_matches_annual_divided_by_twelve() -> None:
    holdings = [
        PortfolioHolding(
            symbol="O",
            shares=30.0,
            avg_cost_per_share=52.0,
            acquisition_value=1560.0,
            commission=0.0,
            dividends_paid=0.0,
            estimated_avg_price=52.0,
            sort_order=0,
            company_name="Realty Income",
        ),
        PortfolioHolding(
            symbol="STAG",
            shares=20.0,
            avg_cost_per_share=35.0,
            acquisition_value=700.0,
            commission=0.0,
            dividends_paid=0.0,
            estimated_avg_price=35.0,
            sort_order=1,
            company_name="STAG Industrial",
        ),
    ]
    docs = {
        "O": StockDocument(
            symbol="O",
            name="Realty Income",
            dividend_history=_monthly_records(0.27),
            payment_frequency=12,
        ),
        "STAG": StockDocument(
            symbol="STAG",
            name="STAG Industrial",
            dividend_history=_monthly_records(0.12),
            payment_frequency=12,
        ),
    }
    calendar = build_portfolio_dividend_calendar(
        holdings,
        vector_docs=docs,
        stock_data={},
        reference_date=date(2026, 6, 19),
    )
    june = calendar.current_month
    expected = round((0.27 * 30) + (0.12 * 20), 2)
    assert june.confirmed_cash == 0.0
    assert june.payer_count == 2
    assert june.projected_cash == expected


def test_quarterly_stock_not_projected_into_non_payment_month() -> None:
    holding = PortfolioHolding(
        symbol="KO",
        shares=25.0,
        avg_cost_per_share=58.0,
        acquisition_value=1450.0,
        commission=0.0,
        dividends_paid=0.0,
        estimated_avg_price=58.0,
        sort_order=0,
        company_name="Coca-Cola",
    )
    doc = StockDocument(
        symbol="KO",
        name="Coca-Cola",
        dividend_history=_quarterly_records(0.485),
        payment_frequency=4,
    )
    calendar = build_portfolio_dividend_calendar(
        [holding],
        vector_docs={"KO": doc},
        stock_data={},
        reference_date=date(2026, 5, 19),
    )
    assert calendar.current_month.payer_count == 0
    assert calendar.current_month.total_cash == 0.0

    june = build_portfolio_dividend_calendar(
        [holding],
        vector_docs={"KO": doc},
        stock_data={},
        reference_date=date(2026, 6, 19),
    ).current_month
    assert june.payer_count == 1
    assert june.confirmed_cash == round(0.485 * 25, 2)


def test_last_month_keeps_multiple_payments_for_one_holding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services.portfolio_purchase_journal_service import EstimatedPurchaseLot

    holding = PortfolioHolding(
        symbol="XYZ",
        shares=10.0,
        avg_cost_per_share=10.0,
        acquisition_value=100.0,
        commission=0.0,
        dividends_paid=0.0,
        estimated_avg_price=10.0,
        sort_order=0,
    )
    monkeypatch.setattr(
        "services.portfolio_holding_detail_service.PortfolioHoldingDetailService.estimated_lots_for_symbol",
        lambda _self, symbol: [
            EstimatedPurchaseLot(
                symbol=symbol,
                purchase_date=date(2026, 1, 1),
                label="01 Jan 2026",
                price_usd=10.0,
                estimated_shares=10.0,
                estimated_value_usd=100.0,
            )
        ],
    )
    doc = StockDocument(
        symbol="XYZ",
        name="Example",
        dividend_history=[
            DividendRecord(
                ex_date=date(2026, 10, 1),
                payment_date=date(2026, 10, 7),
                amount=0.50,
            ),
            DividendRecord(
                ex_date=date(2026, 10, 15),
                payment_date=date(2026, 10, 21),
                amount=0.25,
            ),
        ],
        payment_frequency=2,
    )

    calendar = build_portfolio_dividend_calendar(
        [holding],
        vector_docs={"XYZ": doc},
        stock_data={},
        reference_date=date(2026, 11, 17),
    )

    assert calendar.last_month.payer_count == 1
    assert calendar.last_month.payment_count == 2
    assert calendar.last_month.total_cash == pytest.approx(7.50)
    assert calendar.last_month.received_cash == 0.0
    assert calendar.last_month.estimated_paid_cash == pytest.approx(7.50)


def test_annual_lump_in_history_is_normalized_to_per_payment() -> None:
    holding = PortfolioHolding(
        symbol="VZ",
        shares=10.0,
        avg_cost_per_share=40.0,
        acquisition_value=400.0,
        commission=0.0,
        dividends_paid=0.0,
        estimated_avg_price=40.0,
        sort_order=0,
        company_name="Verizon",
    )
    records = _quarterly_records(0.6775)
    records.append(
        DividendRecord(
            ex_date=date(2026, 6, 10),
            payment_date=date(2026, 6, 25),
            amount=2.71,  # annual total stored by mistake
        )
    )
    doc = StockDocument(
        symbol="VZ",
        name="Verizon",
        dividend_history=records,
        payment_frequency=4,
        annual_dividend=2.71,
    )
    june = build_portfolio_dividend_calendar(
        [holding],
        vector_docs={"VZ": doc},
        stock_data={},
        reference_date=date(2026, 6, 19),
    ).current_month
    assert june.confirmed_cash == round(0.6775 * 10, 2)


def test_last_month_uses_actual_history_only() -> None:
    holding = PortfolioHolding(
        symbol="KO",
        shares=25.0,
        avg_cost_per_share=58.0,
        acquisition_value=1450.0,
        commission=0.0,
        dividends_paid=0.0,
        estimated_avg_price=58.0,
        sort_order=0,
    )
    doc = StockDocument(
        symbol="KO",
        name="Coca-Cola",
        dividend_history=_quarterly_records(0.485),
        payment_frequency=4,
    )
    calendar = build_portfolio_dividend_calendar(
        [holding],
        vector_docs={"KO": doc},
        stock_data={},
        reference_date=date(2026, 6, 19),
    )
    assert calendar.last_month.payer_count == 0
    assert calendar.last_month.total_cash == 0.0


def test_enrich_calendar_overlays_imported_receipts(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        "services.portfolio_monthly_valuation._fetch_remote_price_series",
        lambda *_args, **_kwargs: ([], "none"),
    )
    from services.portfolio_broker_import_service import ImportMode, apply_import
    from services.portfolio_context import create_portfolio_context

    fixture = Path(__file__).resolve().parents[0] / "fixtures" / "ibkr_activity_sample.csv"
    db = tmp_path / "portfolio.db"
    apply_import(fixture.read_text(encoding="utf-8"), mode=ImportMode.REPLACE, db_path=db)
    ctx = create_portfolio_context(db_path=db)
    holdings = ctx.portfolio.list_open_holdings()
    calendar = build_portfolio_dividend_calendar(
        holdings,
        vector_docs={},
        stock_data={},
        reference_date=date(2025, 4, 15),
        receipt_store=ctx.receipts,
    )
    assert calendar.last_month.received_cash == pytest.approx(2.50)
    assert calendar.current_month.received_cash == 0.0


def test_previous_month_uses_posted_cash_for_open_holdings_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from services.portfolio_context import create_portfolio_context
    from services.portfolio_purchase_journal_service import EstimatedPurchaseLot

    monkeypatch.setattr(
        "services.portfolio_holding_detail_service.PortfolioHoldingDetailService.estimated_lots_for_symbol",
        lambda self, symbol: [EstimatedPurchaseLot(symbol, date(2025, 1, 1), "Buy", 50, 10, 500)],
    )
    ctx = create_portfolio_context(db_path=tmp_path / "portfolio.db")
    ctx.portfolio.upsert_holding("O", shares=10.0, avg_cost_per_share=50.0)
    ctx.portfolio.upsert_holding("KO", shares=10.0, avg_cost_per_share=50.0)
    ctx.portfolio.drop_holding("KO")
    holdings = ctx.portfolio.list_open_holdings()
    doc = StockDocument(symbol="O", name="Realty Income", dividend_history=_monthly_records())

    def build_calendar():
        return build_portfolio_dividend_calendar(
            holdings,
            vector_docs={"O": doc},
            stock_data={},
            reference_date=date(2026, 6, 19),
            receipt_store=ctx.receipts,
        )

    assert build_calendar().last_month.total_cash == pytest.approx(2.70)
    for day in (10, 25):
        ctx.receipts.upsert_broker_receipt(
            symbol="KO",
            ex_date=date(2026, 4, day),
            pay_date=date(2026, 5, day),
            per_share_usd=0.5,
            shares_held=10,
            gross_usd=5,
            withholding_usd=0.5,
            net_usd=4.5,
            dedup_key=f"ko-{day}",
        )

    calendar = build_calendar()

    assert [item.symbol for item in calendar.last_month.holdings] == ["O"]
    assert calendar.last_month.total_cash == pytest.approx(2.70)
    assert calendar.last_month.posted_net_cash is None
    for day in (10, 25):
        ctx.receipts.upsert_broker_receipt(
            symbol="O",
            ex_date=date(2026, 4, day),
            pay_date=date(2026, 5, day),
            per_share_usd=0.3,
            shares_held=10,
            gross_usd=3,
            withholding_usd=0.3,
            net_usd=2.7,
            dedup_key=f"o-{day}",
        )

    calendar = build_calendar()

    assert [item.symbol for item in calendar.last_month.holdings] == ["O", "O"]
    assert calendar.last_month.total_cash == pytest.approx(6.0)
    assert calendar.last_month.payer_count == 1
    assert calendar.last_month.posted_net_cash == pytest.approx(5.4)
    assert ctx.receipts.monthly_gross_totals()[(2026, 5)] == pytest.approx(16.0)


def test_future_ex_date_uses_the_current_position_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from services.portfolio_context import create_portfolio_context
    from services.portfolio_purchase_journal_service import EstimatedPurchaseLot

    ctx = create_portfolio_context(db_path=tmp_path / "portfolio.db")
    ctx.portfolio.upsert_holding("O", shares=4.0, avg_cost_per_share=50.0)
    monkeypatch.setattr(
        "services.portfolio_holding_detail_service.PortfolioHoldingDetailService.estimated_lots_for_symbol",
        lambda self, symbol: [EstimatedPurchaseLot(symbol, date(2025, 1, 1), "Buy", 50, 10, 500)],
    )
    doc = StockDocument(
        symbol="O",
        name="Realty Income",
        payment_frequency=12,
        dividend_history=_monthly_records(0.50),
    )
    calendar = build_portfolio_dividend_calendar(
        ctx.portfolio.list_open_holdings(),
        vector_docs={"O": doc},
        stock_data={},
        reference_date=date(2026, 6, 19),
    )

    assert calendar.last_month.total_cash == pytest.approx(5.0)
    assert calendar.next_month.projected_cash == pytest.approx(2.0)
    assert calendar.next_month.holdings[0].shares == 4


def test_forecast_uses_posted_dates_but_amounts_come_from_market(tmp_path: Path) -> None:
    from services.portfolio_context import create_portfolio_context

    ctx = create_portfolio_context(tmp_path / "portfolio.db")
    ctx.portfolio.upsert_holding("PEP", shares=10, avg_cost_per_share=100)
    holdings = ctx.portfolio.list_open_holdings()
    history = [
        DividendRecord(date(2025, 12, 5), None, 1.4225),
        DividendRecord(date(2026, 3, 6), None, 1.4225),
        DividendRecord(date(2026, 6, 5), None, 1.48),
        DividendRecord(date(2026, 9, 4), None, 1.48),
    ]
    docs = {"PEP": StockDocument(symbol="PEP", name="PepsiCo", dividend_history=history)}
    paid_dates = [date(2026, 1, 6), date(2026, 3, 31), date(2026, 6, 30), date(2026, 9, 30)]
    for day, record in zip(paid_dates, history, strict=True):
        broker_rate = record.amount + 0.10
        ctx.receipts.upsert_broker_receipt(
            symbol="PEP",
            ex_date=record.ex_date,
            pay_date=day,
            per_share_usd=broker_rate,
            shares_held=10,
            gross_usd=broker_rate * 10,
            withholding_usd=0,
            net_usd=broker_rate * 10,
            dedup_key=f"pep-{day}",
        )
    ctx.receipts.upsert_broker_receipt(
        symbol="PEP",
        ex_date=date(2026, 11, 9),
        pay_date=date(2026, 11, 25),
        per_share_usd=3.50,
        shares_held=10,
        gross_usd=35.0,
        withholding_usd=0,
        net_usd=35.0,
        dedup_key="pep-one-off",
    )

    december = build_portfolio_dividend_calendar(
        holdings,
        vector_docs=docs,
        stock_data={},
        reference_date=date(2026, 11, 27),
        receipt_store=ctx.receipts,
    ).next_month
    january = build_portfolio_dividend_calendar(
        holdings,
        vector_docs=docs,
        stock_data={},
        reference_date=date(2026, 12, 27),
        receipt_store=ctx.receipts,
    ).next_month

    assert december.total_cash == 0.0
    assert january.projected_cash == pytest.approx(14.80)
    assert january.holdings[0].payment_date == date(2027, 1, 6)


def test_announced_payment_precedes_history_and_missed_cycles_stop_projection(
    tmp_path: Path,
) -> None:
    from services.portfolio_context import create_portfolio_context

    ctx = create_portfolio_context(tmp_path / "portfolio.db")
    for ticker in ("SCHED", "STALE"):
        ctx.portfolio.upsert_holding(ticker, shares=10, avg_cost_per_share=100)
    stale_history = _quarterly_records(0.71)
    docs = {
        "STALE": StockDocument(symbol="STALE", name="Stale", dividend_history=stale_history),
        "SCHED": StockDocument(
            symbol="SCHED",
            name="Scheduled",
            dividend_history=[
                *stale_history,
                DividendRecord(date(2026, 9, 10), date(2026, 9, 25), 0.71),
                DividendRecord(date(2026, 12, 15), date(2027, 1, 5), 0.76),
                DividendRecord(date(2026, 12, 28), date(2027, 1, 15), 2.00, "special"),
            ],
        ),
    }

    december = build_portfolio_dividend_calendar(
        ctx.portfolio.list_open_holdings(),
        vector_docs=docs,
        stock_data={},
        reference_date=date(2026, 11, 27),
        receipt_store=ctx.receipts,
    ).next_month
    january = build_portfolio_dividend_calendar(
        ctx.portfolio.list_open_holdings(),
        vector_docs=docs,
        stock_data={},
        reference_date=date(2026, 12, 10),
        receipt_store=ctx.receipts,
    ).next_month

    assert december.total_cash == 0.0
    assert january.scheduled_cash == pytest.approx(27.60)
    assert january.projected_cash == 0.0
    assert {row.payment_date for row in january.holdings} == {date(2027, 1, 5), date(2027, 1, 15)}


def test_build_month_exposure_from_receipts_skips_sold_symbols() -> None:
    from data_ingestion.dividend_receipt_store import DividendReceipt
    from services.portfolio_dividend_calendar import build_month_exposure_from_receipts

    holdings = [
        PortfolioHolding(
            symbol="KO",
            shares=10.0,
            avg_cost_per_share=50.0,
            acquisition_value=500.0,
            commission=0.0,
            dividends_paid=0.0,
            estimated_avg_price=50.0,
            sort_order=0,
        ),
    ]
    exposure = build_month_exposure_from_receipts(
        holdings,
        date(2026, 5, 1),
        [
            DividendReceipt("KO", date(2026, 4, 28), date(2026, 5, 10), 0.5, 10.0, 5.0),
            DividendReceipt("VZ", date(2026, 4, 28), date(2026, 5, 12), 0.67, 8.0, 5.36),
        ],
        reference_date=date(2026, 5, 31),
    )
    assert exposure.payer_count == 1
    assert exposure.received_cash == pytest.approx(5.0)


def test_calendar_matches_broker_cash_date_when_ex_date_differs(tmp_path: Path) -> None:
    from services.portfolio_context import create_portfolio_context

    ctx = create_portfolio_context(db_path=tmp_path / "portfolio.db")
    ctx.portfolio.upsert_holding("KO", shares=10, avg_cost_per_share=50)
    ctx.receipts.upsert_broker_receipt(
        symbol="KO",
        ex_date=date(2026, 11, 12),
        pay_date=date(2026, 11, 12),
        per_share_usd=0.5,
        shares_held=10,
        gross_usd=5,
        withholding_usd=0.5,
        net_usd=4.5,
        dedup_key="ko-november",
    )
    doc = StockDocument(
        symbol="KO",
        name="Coca-Cola",
        dividend_history=[
            DividendRecord(date(2026, 10, 30), date(2026, 11, 12), 0.5),
            DividendRecord(date(2026, 11, 15), date(2026, 11, 28), 0.25),
        ],
    )
    calendar = build_portfolio_dividend_calendar(
        ctx.portfolio.list_open_holdings(),
        vector_docs={"KO": doc},
        stock_data={},
        reference_date=date(2026, 11, 20),
        receipt_store=ctx.receipts,
    )

    assert calendar.current_month.received_cash == 5
    assert calendar.current_month.estimated_paid_cash == 0
    assert calendar.current_month.scheduled_cash == 2.5
    assert calendar.current_month.total_cash == 7.5
    assert calendar.current_month.posted_net_cash == 4.5


def test_statement_coverage_only_replaces_covered_broker_estimates(tmp_path: Path) -> None:
    from data_ingestion.dividend_receipt_store import DividendReceipt
    from services.portfolio_context import create_portfolio_context

    ctx = create_portfolio_context(db_path=tmp_path / "portfolio.db")
    for symbol in ("KO", "MANUAL"):
        ctx.portfolio.upsert_holding(symbol, shares=10, avg_cost_per_share=40)

    for account, day in (("previous", date(2024, 10, 1)), ("active", date(2026, 12, 5))):
        ctx.receipts.upsert_broker_receipt(
            symbol="KO",
            ex_date=day,
            pay_date=day,
            per_share_usd=1,
            shares_held=10,
            gross_usd=10,
            withholding_usd=1,
            net_usd=9,
            broker_account=account,
            dedup_key=f"KO-{day}",
        )
    cutoff = date(2026, 12, 16)
    assert ctx.receipts.save_broker_dividend_schedule(
        account="active",
        period_start=date(2026, 1, 1),
        period_end=cutoff,
        payments=[
            DividendReceipt("KO", date(2026, 12, 12), date(2026, 12, 24), 4.1, 10, 41, net_usd=36.9)
        ],
        updated_events=set(),
    )
    docs = {
        "KO": StockDocument(
            symbol="KO",
            name="Coca-Cola",
            dividend_history=[
                DividendRecord(date(2026, 12, 3), cutoff, 0.5),
                DividendRecord(date(2026, 12, 12), date(2026, 12, 24), 4.1),
                DividendRecord(date(2026, 12, 19), date(2026, 12, 28), 0.7),
            ],
        ),
        "MANUAL": StockDocument(
            symbol="MANUAL",
            name="Manual holding",
            dividend_history=[DividendRecord(date(2026, 12, 1), cutoff, 0.3)],
        ),
    }

    calendar = build_portfolio_dividend_calendar(
        ctx.portfolio.list_open_holdings(),
        vector_docs=docs,
        stock_data={},
        reference_date=date(2026, 12, 29),
        receipt_store=ctx.receipts,
    )

    assert calendar.statement_through == cutoff
    assert calendar.current_month.received_cash == 10
    assert calendar.current_month.accrued_cash == 41
    assert calendar.current_month.market_estimate_cash == 10
    nets = {
        (item.status, item.payment_date): item.net_cash for item in calendar.current_month.holdings
    }
    assert nets["received", date(2026, 12, 5)] == 9.0
    assert nets["accrued", date(2026, 12, 24)] == 36.9
    assert nets["estimated", date(2026, 12, 28)] is None
    assert {(item.symbol, item.payment_date) for item in calendar.current_month.holdings} == {
        ("KO", date(2026, 12, 5)),
        ("KO", date(2026, 12, 24)),
        ("KO", date(2026, 12, 28)),
        ("MANUAL", cutoff),
    }


def test_full_year_outlook_replaces_shifted_forecast_and_keeps_separate_payout(
    tmp_path: Path,
) -> None:
    from data_ingestion.dividend_receipt_store import DividendReceipt
    from services.portfolio_context import create_portfolio_context

    ctx = create_portfolio_context(tmp_path / "portfolio.db")
    ctx.portfolio.upsert_holding("O", shares=10, avg_cost_per_share=50)
    today = date(2026, 5, 31)
    ctx.receipts.upsert_broker_receipt(
        symbol="O",
        ex_date=date(2026, 5, 15),
        pay_date=date(2026, 5, 28),
        per_share_usd=0.5,
        shares_held=10,
        gross_usd=5,
        withholding_usd=0.5,
        net_usd=4.5,
        broker_account="activity",
        dedup_key="o-may",
    )
    ctx.receipts.save_broker_dividend_schedule(
        account="activity",
        period_start=date(2026, 1, 1),
        period_end=today,
        payments=[
            DividendReceipt("O", date(2026, 8, 5), date(2026, 8, 16), 0.6, 10, 6, net_usd=5.4),
            DividendReceipt("O", date(2026, 9, 5), date(2026, 9, 20), 2.0, 10, 20, net_usd=18),
        ],
        updated_events=set(),
    )
    docs = {
        "O": StockDocument(
            symbol="O",
            name="Realty Income",
            payment_frequency=12,
            dividend_history=_monthly_records(0.5),
        )
    }
    calendar = build_portfolio_dividend_calendar(
        ctx.portfolio.list_open_holdings(),
        vector_docs=docs,
        stock_data={},
        reference_date=today,
        receipt_store=ctx.receipts,
        months_ahead=12,
    )

    assert len(calendar.months) == 14
    assert calendar.months[-1].month_start == date(2027, 5, 1)
    assert calendar.months[-1].projected_cash == 5.0
    assert calendar.current_month.received_cash == 5.0
    assert calendar.current_month.posted_net_cash == 4.5
    august = next(month for month in calendar.months if month.month_start == date(2026, 8, 1))
    assert [(item.status, item.expected_cash, item.net_cash) for item in august.holdings] == [
        ("accrued", 6.0, 5.4)
    ]
    september = next(month for month in calendar.months if month.month_start == date(2026, 9, 1))
    assert september.accrued_cash == 20.0
    assert september.projected_cash == 5.0


def test_shifted_accrual_replaces_only_the_closest_forecast_across_months(tmp_path: Path) -> None:
    from data_ingestion.dividend_receipt_store import DividendReceipt
    from services.portfolio_context import create_portfolio_context

    ctx = create_portfolio_context(tmp_path / "portfolio.db")
    ctx.portfolio.upsert_holding("O", shares=10, avg_cost_per_share=50)
    today = date(2026, 8, 1)
    ctx.receipts.save_broker_dividend_schedule(
        account="activity",
        period_start=date(2026, 1, 1),
        period_end=today,
        payments=[DividendReceipt("O", today, date(2026, 8, 25), 0.6, 10, 6, net_usd=5.4)],
        updated_events=set(),
    )
    history = [
        DividendRecord(day, day, 0.5)
        for year, count in ((2025, 12), (2026, 7))
        for month in range(1, count + 1)
        if (day := date(year, month, 1)) < today
    ]
    calendar = build_portfolio_dividend_calendar(
        ctx.portfolio.list_open_holdings(),
        vector_docs={
            "O": StockDocument(
                symbol="O", name="Realty Income", payment_frequency=12, dividend_history=history
            )
        },
        stock_data={},
        reference_date=today,
        receipt_store=ctx.receipts,
    )

    assert calendar.current_month.projected_cash == 5.0
    assert calendar.current_month.accrued_cash == 6.0
    assert calendar.next_month.projected_cash == 0.0
