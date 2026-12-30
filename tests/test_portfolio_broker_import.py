"""Tests for IBKR broker import apply logic."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from unittest.mock import patch

import pytest

from services.portfolio_broker_import_service import ImportMode, apply_import, preview_import
from services.portfolio_context import create_portfolio_context

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "ibkr_activity_sample.csv"


@pytest.fixture
def sample_csv() -> str:
    return FIXTURE.read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def _offline_timeline_prices(monkeypatch: pytest.MonkeyPatch) -> None:
    """Month-end rebuild must not call Stooq or Yahoo during import tests."""
    monkeypatch.setattr(
        "services.portfolio_monthly_valuation._fetch_remote_price_series",
        lambda *_args, **_kwargs: ([], "none"),
    )
    monkeypatch.setattr("services.fx_rate_service.load_eur_usd_market_series", lambda: [])


def test_preview_sample(sample_csv: str) -> None:
    preview = preview_import(sample_csv)
    assert preview.position_count == 2
    assert preview.deposit_month_count == 2
    assert not preview.blocking


def test_preview_without_open_positions_is_not_blocking() -> None:
    csv_text = (
        "Statement,Data,Title,Activity Statement\n"
        'Trades,Data,Order,Stocks,USD,AAPL,"2025-02-13, 09:30:00",10,150,1500,USD,-1.25\n'
        'Dividends,Data,USD,2025-03-15,"AAPL(US0378331005) Cash Dividend USD 0.25 per Share",2.50\n'
        "Deposits & Withdrawals,Data,USD,2025-02-01,Electronic Fund Transfer,1000.00\n"
    )
    preview = preview_import(csv_text)
    assert preview.position_count == 0
    assert preview.trade_count == 1
    assert preview.dividend_count == 1
    assert preview.deposit_month_count == 1
    assert preview.symbols == ["AAPL"]
    assert not preview.blocking


@pytest.mark.parametrize("has_other_open_position", [False, True])
def test_migrated_account_activity_preserves_unconfirmed_holdings(
    tmp_path: Path,
    sample_csv: str,
    monkeypatch: pytest.MonkeyPatch,
    has_other_open_position: bool,
) -> None:
    monkeypatch.setattr("services.fx_rate_service.load_eur_usd_market_series", lambda: [])
    monkeypatch.setattr(
        "services.portfolio_monthly_valuation._fetch_remote_price_series",
        lambda *_args, **_kwargs: ([], "none"),
    )
    db = tmp_path / "portfolio.db"
    apply_import(sample_csv, mode=ImportMode.REPLACE, db_path=db)
    workspace = create_portfolio_context(db_path=db)
    workspace.portfolio.upsert_holding("VZ", shares=5, avg_cost_per_share=40)
    workspace.journal.add_purchase("VZ", date(2025, 10, 1), 40, shares=5, side="sell")

    transition = (
        "Statement,Data,Title,Activity Statement\n"
        'Statement,Data,Period,"January 1, 2026 - January 31, 2026"\n'
        "Account Information,Data,Account,U2222222\n"
        "Account Information,Data,Base Currency,USD\n"
        "Transfers,Data,Transfer,Stocks,USD,AAPL,2026-01-02,Internal Transfer from U1111111\n"
        'Trades,Data,Order,Stocks,USD,AAPL,"2026-01-09, 09:30:00",-1,170,-170,USD,-1.00\n'
        'Dividends,Data,USD,2026-01-16,"MSFT(US5949181045) Cash Dividend USD 0.50 per Share",2.50\n'
        "Deposits & Withdrawals,Data,USD,2026-01-02,Internal Transfer from U1111111,1000\n"
        "Deposits & Withdrawals,Data,USD,2026-01-12,Electronic Fund Transfer,250\n"
    )
    if has_other_open_position:
        transition += "Open Positions,Data,Summary,Stocks,USD,KO,2,60,60,120\n"

    result = apply_import(transition, mode=ImportMode.MERGE, db_path=db)

    holdings = {row.symbol: row.shares for row in workspace.portfolio.list_holdings()}
    assert {symbol: holdings[symbol] for symbol in ("AAPL", "MSFT", "VZ")} == {
        "AAPL": 10,
        "MSFT": 5,
        "VZ": 5,
    }
    assert holdings.get("KO") == (2 if has_other_open_position else None)
    assert result.trades_imported == 1
    assert result.dividends_imported == 1
    january = next(row for row in workspace.deposits.list_deposits() if row.period_key == "2026-01")
    assert january.deposit_usd == 250
    if not has_other_open_position:
        assert any("keeps existing holdings" in issue.message for issue in result.issues)


def test_apply_import_without_open_positions(tmp_path: Path) -> None:
    csv_text = (
        "Statement,Data,Title,Activity Statement\n"
        'Trades,Data,Order,Stocks,USD,AAPL,"2025-02-13, 09:30:00",10,150,1500,USD,-1.25\n'
        'Trades,Data,Order,Stocks,USD,AAPL,"2025-08-01, 10:00:00",-10,170,1700,USD,-1.00\n'
        'Dividends,Data,USD,2025-03-15,"AAPL(US0378331005) Cash Dividend USD 0.25 per Share",2.50\n'
        "Deposits & Withdrawals,Data,USD,2025-02-01,Electronic Fund Transfer,1000.00\n"
    )
    db = tmp_path / "portfolio.db"
    result = apply_import(csv_text, mode=ImportMode.REPLACE, db_path=db)
    assert result.holdings_upserted == 0
    assert result.trades_imported == 2
    assert result.dividends_imported == 1
    assert result.deposits_imported == 1
    assert result.wrote_data

    ctx = create_portfolio_context(db_path=db)
    assert ctx.portfolio.list_holdings() == []
    assert len(ctx.journal.list_purchases(portfolio_only=False)) == 2
    assert len(ctx.receipts.list_for_symbol("AAPL")) == 1
    inflow_months = [item for item in ctx.deposits.list_deposits() if item.deposit_usd > 0.01]
    assert len(inflow_months) == 1


def test_imported_dividends_visible_without_market_library(tmp_path: Path, sample_csv: str) -> None:
    """IBKR receipts must display without relying on shared market library history."""
    db = tmp_path / "portfolio.db"
    result = apply_import(sample_csv, mode=ImportMode.REPLACE, db_path=db)
    assert result.dividends_imported >= 1

    ctx = create_portfolio_context(db_path=db)
    stored = ctx.detail.dividend_history(
        "AAPL",
        None,
        current_shares=10.0,
        prefer_stored=True,
    )
    assert len(stored) >= 1
    assert stored[0].cash_usd > 0
    assert len(ctx.dividends.list_dividends()) >= 1


def test_apply_import_reports_progress(sample_csv: str, tmp_path: Path) -> None:
    db = tmp_path / "portfolio.db"
    steps: list[tuple[str, float]] = []

    apply_import(
        sample_csv,
        mode=ImportMode.REPLACE,
        db_path=db,
        progress=lambda message, fraction: steps.append((message, fraction)),
    )

    assert steps
    assert steps[0][0].startswith("Parsing")
    assert steps[-1] == ("Import complete", 1.0)
    assert any("Imported position AAPL" in message for message, _ in steps)
    assert any("Processed trade" in message and "MSFT" in message for message, _ in steps)
    assert any("Processed dividend" in message and "AAPL" in message for message, _ in steps)
    assert all(0.0 <= fraction <= 1.0 for _, fraction in steps)
    fractions = [fraction for _, fraction in steps]
    assert fractions == sorted(fractions)

    messages = [message for message, _ in steps]
    timeline_start = messages.index("Building continuous monthly timeline…")
    timeline_end = messages.index("Syncing monthly dividend totals…")
    timeline_steps = steps[timeline_start:timeline_end]
    assert any(message.startswith("Loading price history (1/2)") for message, _ in timeline_steps)
    assert any(message.startswith("Loading price history (2/2)") for message, _ in timeline_steps)
    assert any(message.startswith("Valuing month (") for message, _ in timeline_steps)
    assert any(message.startswith("Saving monthly values (") for message, _ in timeline_steps)
    assert len({int(fraction * 100) for _, fraction in timeline_steps}) >= 5


def test_replace_import_loads_holdings_and_receipts(tmp_path: Path, sample_csv: str) -> None:
    db = tmp_path / "portfolio.db"
    result = apply_import(sample_csv, mode=ImportMode.REPLACE, db_path=db)
    assert result.holdings_upserted == 2
    assert result.trades_imported == 3
    assert result.dividends_imported == 2
    assert result.deposits_imported == 11

    ctx = create_portfolio_context(db_path=db)
    symbols = {h.symbol for h in ctx.portfolio.list_holdings()}
    assert symbols == {"AAPL", "MSFT"}
    aapl = next(h for h in ctx.portfolio.list_holdings() if h.symbol == "AAPL")
    assert aapl.shares == 10
    receipts = ctx.receipts.list_for_symbol("AAPL")
    assert len(receipts) == 1
    assert receipts[0].source == "ibkr"
    assert receipts[0].gross_usd == 2.50
    deposits = ctx.deposits.list_deposits()
    keys_2025 = [item.period_key for item in deposits if item.period.year == 2025]
    assert len(keys_2025) == 11
    assert "2025-01" not in keys_2025
    march = next(item for item in deposits if item.period_key == "2025-03")
    assert march.deposit_usd == 1500.0
    december = next(item for item in deposits if item.period_key == "2025-12")
    # Without library/remote closes, import backfill marks Dec from journal
    # trade prices (AAPL 10×160 + MSFT 5×400) × statement EUR/USD 0.92.
    # Broker NAV (3500×0.92=3220) is only kept when marks cannot be computed.
    assert december.portfolio_eur == pytest.approx((10 * 160.0 + 5 * 400.0) * 0.92)


@pytest.mark.parametrize("mode", [ImportMode.REPLACE, ImportMode.MERGE])
@pytest.mark.parametrize("stage", ["Importing stock trades…", "Syncing monthly dividend totals…"])
def test_failed_import_preserves_committed_portfolio(tmp_path, sample_csv, mode, stage):
    # This test covers transaction rollback, not live price sourcing.
    db = tmp_path / "portfolio.db"
    apply_import(sample_csv, mode=ImportMode.REPLACE, db_path=db)
    ctx = create_portfolio_context(db_path=db)
    ctx.portfolio.upsert_holding("KEEP", shares=2.0, avg_cost_per_share=30.0)
    tables = (
        "holdings",
        "purchase_journal",
        "dividend_receipts",
        "monthly_deposits",
        "net_dividends",
    )

    def snapshot():
        with ctx.portfolio._connect() as connection:
            return {
                table: [
                    tuple(row) for row in connection.execute(f"SELECT * FROM {table}").fetchall()
                ]
                for table in tables
            }

    before = snapshot()

    def fail_during_import(message, _fraction):
        if message == stage:
            raise RuntimeError("Injected import failure")

    with pytest.raises(RuntimeError, match="Injected import failure"):
        apply_import(sample_csv, mode=mode, db_path=db, progress=fail_during_import)
    assert snapshot() == before


def test_import_backfills_month_end_portfolio_each_month(tmp_path: Path, sample_csv: str) -> None:
    import calendar

    from data_ingestion.models import PriceHistory, StockDocument

    def _month_end(year: int, month: int) -> date:
        last_day = calendar.monthrange(year, month)[1]
        return date(year, month, last_day)

    def _price_doc(symbol: str, points: list[tuple[date, float]]) -> StockDocument:
        return StockDocument(
            symbol=symbol,
            name=symbol,
            price_history=[
                PriceHistory(
                    date=point_date,
                    open=close,
                    high=close,
                    low=close,
                    close=close,
                    volume=1_000,
                    adjusted_close=close,
                )
                for point_date, close in points
            ],
        )

    aapl_prices = _price_doc(
        "AAPL",
        [(_month_end(2025, month), 150.0) for month in range(1, 13)],
    )
    msft_prices = _price_doc(
        "MSFT",
        [(_month_end(2025, month), 400.0) for month in range(1, 13)],
    )
    fx_market = [(_month_end(2025, month), 0.92) for month in range(1, 13)]

    db = tmp_path / "portfolio.db"
    with (
        patch(
            "services.shared_market_db.load_documents",
            return_value={"AAPL": aapl_prices, "MSFT": msft_prices},
        ),
        patch(
            "services.fx_rate_service.load_eur_usd_market_series",
            return_value=fx_market,
        ),
    ):
        apply_import(sample_csv, mode=ImportMode.REPLACE, db_path=db)

    ctx = create_portfolio_context(db_path=db)
    by_key = {item.period_key: item for item in ctx.deposits.list_deposits()}
    assert by_key["2025-02"].portfolio_eur == pytest.approx(13 * 150.0 * 0.92, rel=0.01)
    assert by_key["2025-03"].portfolio_eur == pytest.approx(
        (13 * 150.0 + 5 * 400.0) * 0.92, rel=0.01
    )
    assert by_key["2025-06"].portfolio_eur == pytest.approx(
        (10 * 150.0 + 5 * 400.0) * 0.92, rel=0.01
    )
    assert by_key["2025-12"].portfolio_eur == pytest.approx(
        (10 * 150.0 + 5 * 400.0) * 0.92, rel=0.01
    )


def test_merge_leaves_untouched_symbols(tmp_path: Path, sample_csv: str) -> None:
    db = tmp_path / "portfolio.db"
    ctx = create_portfolio_context(db_path=db)
    ctx.portfolio.upsert_holding("VZ", shares=20, avg_cost_per_share=40.0)
    ctx.journal.add_purchase("VZ", date(2024, 1, 1), 40.0, shares=20, source="manual")

    apply_import(sample_csv, mode=ImportMode.MERGE, db_path=db)

    ctx = create_portfolio_context(db_path=db)
    symbols = {h.symbol for h in ctx.portfolio.list_holdings()}
    assert "VZ" in symbols
    assert "AAPL" in symbols
    vz_lots = [p for p in ctx.journal.list_purchases(portfolio_only=False) if p.symbol == "VZ"]
    assert len(vz_lots) == 1
    assert vz_lots[0].source == "manual"


def test_computed_sync_does_not_overwrite_ibkr_receipts(tmp_path: Path, sample_csv: str) -> None:
    db = tmp_path / "portfolio.db"
    apply_import(sample_csv, mode=ImportMode.REPLACE, db_path=db)
    ctx = create_portfolio_context(db_path=db)
    before = ctx.receipts.list_for_symbol("AAPL")[0]

    outcome = ctx.receipts.sync_receipt(
        "AAPL",
        ex_date=before.ex_date,
        pay_date=before.pay_date,
        per_share_usd=before.per_share_usd,
        shares_held=999.0,
        gross_usd=999.0,
        source="computed",
    )
    assert outcome == "unchanged"
    after = ctx.receipts.list_for_symbol("AAPL")[0]
    assert after.gross_usd == before.gross_usd
    assert after.source == "ibkr"


def test_computed_sync_does_not_duplicate_ibkr_when_ex_date_differs(
    tmp_path: Path,
    sample_csv: str,
) -> None:
    db = tmp_path / "portfolio.db"
    apply_import(sample_csv, mode=ImportMode.REPLACE, db_path=db)
    ctx = create_portfolio_context(db_path=db)
    before = ctx.receipts.list_for_symbol("AAPL")[0]

    outcome = ctx.receipts.sync_receipt(
        "AAPL",
        ex_date=date(2020, 1, 1),
        pay_date=before.pay_date,
        per_share_usd=before.per_share_usd,
        shares_held=before.shares_held,
        gross_usd=before.gross_usd,
        source="computed",
    )
    assert outcome == "unchanged"
    assert len(ctx.receipts.list_for_symbol("AAPL")) == 1


def test_import_skips_dividend_reversals(tmp_path: Path) -> None:
    csv_text = (
        "Statement,Data,Title,Activity Statement\n"
        "Open Positions,Data,Summary,Stocks,USD,KO,10,60,60,600\n"
        'Dividends,Data,USD,2025-06-15,"AAPL(US0378331005) Cash Dividend USD 0.25 per Share",2.50\n'
        "Dividends,Data,USD,2025-06-20,"
        '"AAPL(US0378331005) Cash Dividend Reversal USD 0.25 per Share",-2.50\n'
    )
    db = tmp_path / "portfolio.db"
    result = apply_import(csv_text, mode=ImportMode.REPLACE, db_path=db)
    ctx = create_portfolio_context(db_path=db)
    assert result.dividends_imported == 1
    assert len(ctx.receipts.list_for_symbol("AAPL")) == 1
    assert ctx.receipts.list_for_symbol("AAPL")[0].gross_usd == 2.50


def test_sell_lots_produce_negative_estimated_shares(tmp_path: Path, sample_csv: str) -> None:
    db = tmp_path / "portfolio.db"
    apply_import(sample_csv, mode=ImportMode.REPLACE, db_path=db)
    ctx = create_portfolio_context(db_path=db)
    lots = ctx.journal_service.build_estimated_lots()
    aapl_lots = [lot for lot in lots if lot.symbol == "AAPL"]
    assert any(lot.estimated_shares < 0 for lot in aapl_lots)
    net = sum(lot.estimated_shares for lot in aapl_lots)
    aapl_holding = next(h for h in ctx.portfolio.list_holdings() if h.symbol == "AAPL")
    assert net == pytest.approx(aapl_holding.shares)


def test_import_stores_dividends_for_closed_positions(tmp_path: Path) -> None:
    """Dividends for sold symbols (not in Open Positions) are still persisted."""
    csv_text = (
        "Statement,Data,Title,Activity Statement\n"
        "Open Positions,Data,Summary,Stocks,USD,KO,10,60,60,600\n"
        "Dividends,Data,USD,2025-03-15,"
        '"AMCR(US001) Cash Dividend USD 0.12 (Ordinary Dividend)",1.20\n'
    )
    db = tmp_path / "portfolio.db"
    result = apply_import(csv_text, mode=ImportMode.REPLACE, db_path=db)
    assert result.dividends_imported == 1

    ctx = create_portfolio_context(db_path=db)
    assert {h.symbol for h in ctx.portfolio.list_holdings()} == {"KO"}
    amcr = ctx.receipts.list_for_symbol("AMCR")
    assert len(amcr) == 1
    assert amcr[0].source == "ibkr"
    assert amcr[0].gross_usd == 1.20
    assert result.symbols_touched == ["AMCR", "KO"]


def test_merge_import_stores_dividends_for_closed_positions(tmp_path: Path) -> None:
    """Merge mode also keeps dividends for symbols no longer held."""
    csv_text = (
        "Statement,Data,Title,Activity Statement\n"
        "Open Positions,Data,Summary,Stocks,USD,KO,10,60,60,600\n"
        "Dividends,Data,USD,2025-03-15,"
        '"AMCR(US001) Cash Dividend USD 0.12 (Ordinary Dividend)",1.20\n'
    )
    db = tmp_path / "portfolio.db"
    ctx = create_portfolio_context(db_path=db)
    ctx.portfolio.upsert_holding("VZ", shares=5, avg_cost_per_share=40.0)

    result = apply_import(csv_text, mode=ImportMode.MERGE, db_path=db)
    assert result.dividends_imported == 1

    ctx = create_portfolio_context(db_path=db)
    assert {h.symbol for h in ctx.portfolio.list_holdings()} == {"KO", "VZ"}
    assert len(ctx.receipts.list_for_symbol("AMCR")) == 1


def test_merge_import_updates_deposit_months_without_wiping_manual_months(
    tmp_path: Path,
    sample_csv: str,
) -> None:
    db = tmp_path / "portfolio.db"
    ctx = create_portfolio_context(db_path=db)
    ctx.deposits.upsert_deposit(
        year=2024,
        month=12,
        label="December 2024",
        deposit_eur=4500.0,
        deposit_usd=4729.10,
        portfolio_eur=65006.66,
    )

    apply_import(sample_csv, mode=ImportMode.MERGE, db_path=db)

    ctx = create_portfolio_context(db_path=db)
    deposits = ctx.deposits.list_deposits()
    assert len(deposits) >= 3
    assert any(item.period_key == "2024-12" for item in deposits)
    assert any(item.period_key == "2025-02" for item in deposits)
    assert any(item.period_key == "2025-03" for item in deposits)
    feb_2025 = next(item for item in deposits if item.period_key == "2025-02")
    assert feb_2025.deposit_eur == pytest.approx(1840.0)


def test_replace_import_journal_net_shares_match_open_position(
    tmp_path: Path,
    sample_csv: str,
) -> None:
    db = tmp_path / "portfolio.db"
    result = apply_import(sample_csv, mode=ImportMode.REPLACE, db_path=db)
    ctx = create_portfolio_context(db_path=db)

    aapl = next(h for h in ctx.portfolio.list_holdings() if h.symbol == "AAPL")
    lots = ctx.journal_service.build_estimated_lots()
    aapl_net = sum(lot.estimated_shares for lot in lots if lot.symbol == "AAPL")
    assert aapl_net == pytest.approx(10.0)
    assert aapl.shares == pytest.approx(10.0)
    open_rows = [
        p
        for p in ctx.journal.list_purchases(portfolio_only=False)
        if p.symbol == "AAPL" and p.source == "ibkr-open"
    ]
    assert len(open_rows) == 1
    assert open_rows[0].shares == pytest.approx(3.0)
    assert result.symbols_touched == ["AAPL", "MSFT"]


def test_replace_import_validates_against_open_positions(tmp_path: Path, sample_csv: str) -> None:
    db = tmp_path / "portfolio.db"
    apply_import(sample_csv, mode=ImportMode.REPLACE, db_path=db)
    ctx = create_portfolio_context(db_path=db)

    from services.ibkr_activity_parser import parse_activity_statement_csv

    stmt = parse_activity_statement_csv(sample_csv)
    for position in stmt.open_positions:
        holding = next(h for h in ctx.portfolio.list_holdings() if h.symbol == position.symbol)
        assert holding.shares == pytest.approx(position.shares)
        assert holding.avg_cost_per_share == pytest.approx(position.cost_price)


def test_merge_drops_fully_sold_holding_keeps_history(tmp_path: Path) -> None:
    """Merge removes open positions that were fully sold but keeps journal + receipts."""
    sold_csv = (
        "Statement,Data,Title,Activity Statement\n"
        "Open Positions,Data,Summary,Stocks,USD,MSFT,5,400,400,2000\n"
        'Trades,Data,Order,Stocks,USD,AAPL,"2025-02-13, 09:30:00",10,150,1500,USD,-1.25\n'
        'Trades,Data,Order,Stocks,USD,AAPL,"2025-08-01, 10:00:00",-10,170,1700,USD,-1.00\n'
        'Trades,Data,Order,Stocks,USD,MSFT,"2025-03-01, 11:00:00",5,400,2000,USD,-1.50\n'
        'Dividends,Data,USD,2025-03-15,"AAPL(US0378331005) Cash Dividend USD 0.25 per Share",2.50\n'
    )
    db = tmp_path / "portfolio.db"
    apply_import(FIXTURE.read_text(encoding="utf-8"), mode=ImportMode.REPLACE, db_path=db)

    result = apply_import(sold_csv, mode=ImportMode.MERGE, db_path=db)
    assert result.trades_imported == 1

    ctx = create_portfolio_context(db_path=db)
    symbols = {h.symbol for h in ctx.portfolio.list_holdings()}
    assert symbols == {"MSFT"}
    aapl_trades = [
        p for p in ctx.journal.list_purchases(portfolio_only=False) if p.symbol == "AAPL"
    ]
    assert len([row for row in aapl_trades if row.source == "ibkr"]) == 3
    assert len([row for row in aapl_trades if row.source == "ibkr-open"]) == 1
    assert {p.side for p in aapl_trades} == {"buy", "sell"}
    assert len(ctx.receipts.list_for_symbol("AAPL")) == 1


def test_import_backfills_reported_sale_profit_without_duplicating_trades(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("services.fx_rate_service.load_eur_usd_market_series", lambda: [])
    db = tmp_path / "portfolio.db"
    header = (
        "Statement,Data,Title,Activity Statement\n"
        "Trades,Header,DataDiscriminator,Asset Category,Currency,Symbol,Date/Time,Quantity,"
        "T. Price,C. Price,Proceeds,Comm/Fee,Basis,Realized P/L,Execution ID\n"
    )
    first_sale = 'Trades,Data,Order,Stocks,USD,AAPL,"2025-03-02, 11:00:00",-2,100,100,200,-1,-210,'
    second_sale = 'Trades,Data,Order,Stocks,USD,KO,"2025-03-02, 11:10:00",-1,70,70,70,-1,-69,'
    missing = header + first_sale + ",\n" + second_sale + ",\n"
    reported = (
        header + first_sale + "-11,first\n" + second_sale + "0,second\n" + second_sale + ",\n"
    )
    first = apply_import(missing, mode=ImportMode.MERGE, db_path=db)
    ctx = create_portfolio_context(db_path=db)
    assert first.trades_imported == 2
    before = ctx.journal_service.summarize_realized_sales()
    assert before.pnl_usd is None
    assert before.incomplete_lots == 2

    for activity in (reported, missing, reported):
        result = apply_import(activity, mode=ImportMode.MERGE, db_path=db)
        assert result.accepted
        assert result.trades_imported == 0
        sales = ctx.journal_service.summarize_realized_sales()
        assert sales.pnl_usd == -11.0
        assert sales.reported_lots == 2
        assert sales.incomplete_lots == 0
        assert sum(row.shares or 0 for row in ctx.journal.list_purchases(portfolio_only=False)) == 3


def test_realized_sales_combines_reported_losses_and_commission_adjusted_fifo(
    tmp_path: Path,
) -> None:
    ctx = create_portfolio_context(db_path=tmp_path / "portfolio.db")
    journal = ctx.journal
    first, second, third, fourth, fifth = (date(2025, 3, day) for day in range(1, 6))
    journal.add_purchase("AAA", first, 100, shares=2, commission_usd=2, source="ibkr")
    journal.add_purchase("AAA", first, 150, shares=2, commission_usd=2, source="ibkr")
    journal.sync_broker_fills("AAA", second, 130, side="sell", fills={"reported": (1, 1, -5)})
    journal.add_purchase("AAA", third, 110, shares=2, commission_usd=2, source="ibkr", side="sell")
    journal.add_purchase("AAA", fourth, 125, shares=3, source="ibkr", side="sell")
    journal.add_purchase("AAA", fifth, 50, shares=3, source="ibkr")
    journal.add_purchase("BBB", first, 20, shares=4, source="ibkr-open")
    journal.add_purchase(
        "BBB", second, 14, shares=2, commission_usd=0.5, source="ibkr", side="sell"
    )
    journal.add_purchase("CCC", first, 10, shares=2, source="ibkr")
    journal.sync_broker_fills(
        "CCC", second, 20, side="sell", fills={"reported": (1, 0, 3), "missing": (1, 0, None)}
    )

    sales = ctx.journal_service.summarize_realized_sales()

    assert sales.pnl_usd == -48.50  # -5 reported, -34 FIFO, -12.50 opening basis, +3 partial.
    assert sales.reported_lots == 1
    assert sales.estimated_lots == 2
    assert sales.incomplete_lots == 2
    assert sales.estimates_using_opening_balance == 1


def test_complete_snapshot_closes_missing_broker_holdings_and_preserves_history(
    tmp_path: Path, sample_csv: str
) -> None:
    db = tmp_path / "portfolio.db"
    apply_import(sample_csv, mode=ImportMode.REPLACE, db_path=db)
    ctx = create_portfolio_context(db_path=db)
    ctx.portfolio.upsert_holding("VZ", shares=5, avg_cost_per_share=40)
    aapl_lots = [
        row for row in ctx.journal.list_purchases(portfolio_only=False) if row.symbol == "AAPL"
    ]
    aapl_receipts = ctx.receipts.list_for_symbol("AAPL")
    current = (
        "Statement,Data,Title,Activity Statement\n"
        "Account Information,Data,Account,U2222222\n"
        "Open Positions,Data,Summary,Stocks,USD,MSFT,4,400,400,1600\n"
    )

    apply_import(current, mode=ImportMode.MERGE, db_path=db)
    assert {h.symbol for h in ctx.portfolio.list_open_holdings()} == {"AAPL", "MSFT", "VZ"}

    result = apply_import(current, mode=ImportMode.MERGE, db_path=db, reconcile_positions=True)

    assert {h.symbol: h.shares for h in ctx.portfolio.list_open_holdings()} == {"MSFT": 4, "VZ": 5}
    assert [
        row for row in ctx.journal.list_purchases(portfolio_only=False) if row.symbol == "AAPL"
    ] == aapl_lots
    assert ctx.receipts.list_for_symbol("AAPL") == aapl_receipts
    assert any(
        issue.section == "Holdings reconciliation" and "AAPL" in issue.message
        for issue in result.issues
    )


@pytest.mark.parametrize(
    "incomplete_row",
    [None, "AAPL,10,150,,1500", "AAPL,,150,150,1500", "AAPL,nan,150,150,1500", "AAPL"],
)
def test_reconcile_positions_rejects_missing_or_incomplete_snapshot(
    tmp_path: Path, incomplete_row: str | None
) -> None:
    db = tmp_path / "portfolio.db"
    ctx = create_portfolio_context(db_path=db)
    ctx.portfolio.upsert_holding("AAPL", shares=10, avg_cost_per_share=150)
    ctx.journal.add_purchase("AAPL", date(2025, 1, 1), 150, shares=10, source="ibkr")
    activity = (
        "Statement,Data,Title,Activity Statement\n"
        'Trades,Data,Order,Stocks,USD,MSFT,"2025-03-01, 11:00:00",5,400,2000,USD,-1.50\n'
    )
    if incomplete_row is not None:
        activity += (
            "Open Positions,Data,Summary,Stocks,USD,MSFT,5,400,400,2000\n"
            f"Open Positions,Data,Summary,Stocks,USD,{incomplete_row}\n"
        )

    assert not preview_import(activity).can_reconcile_positions
    result = apply_import(activity, mode=ImportMode.MERGE, db_path=db, reconcile_positions=True)

    assert not result.wrote_data
    assert {h.symbol: h.shares for h in ctx.portfolio.list_open_holdings()} == {"AAPL": 10}


def test_merge_imports_trades_for_symbols_not_in_open_positions(tmp_path: Path) -> None:
    """Closed-position trades in the statement are still written on merge."""
    csv_text = (
        "Statement,Data,Title,Activity Statement\n"
        "Open Positions,Data,Summary,Stocks,USD,KO,10,60,60,600\n"
        'Trades,Data,Order,Stocks,USD,AMCR,"2025-04-01, 09:30:00",20,10,200,USD,-1.00\n'
        'Trades,Data,Order,Stocks,USD,AMCR,"2025-05-01, 10:00:00",-20,11,220,USD,-1.00\n'
        "Dividends,Data,USD,2025-03-15,"
        '"AMCR(US001) Cash Dividend USD 0.12 (Ordinary Dividend)",1.20\n'
    )
    db = tmp_path / "portfolio.db"
    ctx = create_portfolio_context(db_path=db)
    ctx.portfolio.upsert_holding("AMCR", shares=5, avg_cost_per_share=10.0)

    apply_import(csv_text, mode=ImportMode.MERGE, db_path=db)

    ctx = create_portfolio_context(db_path=db)
    assert "AMCR" not in {h.symbol for h in ctx.portfolio.list_holdings()}
    amcr_trades = [
        p for p in ctx.journal.list_purchases(portfolio_only=False) if p.symbol == "AMCR"
    ]
    assert len(amcr_trades) == 2
    assert len(ctx.receipts.list_for_symbol("AMCR")) == 1


def test_merge_second_year_keeps_first_year_trades(tmp_path: Path) -> None:
    csv_2023 = (
        "Statement,Data,Title,Activity Statement\n"
        'Statement,Data,Period,"January 1, 2023 - December 31, 2023"\n'
        "Open Positions,Data,Summary,Stocks,USD,AAPL,10,150,150,1500\n"
        'Trades,Data,Order,Stocks,USD,AAPL,"2023-06-01, 09:30:00",10,150,1500,USD,-1.00\n'
    )
    csv_2024 = (
        "Statement,Data,Title,Activity Statement\n"
        'Statement,Data,Period,"January 1, 2024 - December 31, 2024"\n'
        "Open Positions,Data,Summary,Stocks,USD,AAPL,15,160,160,2400\n"
        'Trades,Data,Order,Stocks,USD,AAPL,"2024-06-01, 09:30:00",5,160,800,USD,-1.00\n'
    )
    db = tmp_path / "portfolio.db"
    apply_import(csv_2023, mode=ImportMode.REPLACE, db_path=db)
    apply_import(csv_2024, mode=ImportMode.MERGE, db_path=db)

    ctx = create_portfolio_context(db_path=db)
    aapl_trades = [
        p for p in ctx.journal.list_purchases(portfolio_only=False) if p.symbol == "AAPL"
    ]
    assert len(aapl_trades) == 2
    dates = sorted(p.purchase_date.isoformat() for p in aapl_trades if p.source == "ibkr")
    assert dates == ["2023-06-01", "2024-06-01"]
    holding = next(h for h in ctx.portfolio.list_holdings() if h.symbol == "AAPL")
    assert holding.shares == pytest.approx(15.0)


def test_merge_multiple_statements_same_year_without_double_count(tmp_path: Path) -> None:
    """H1 then full-year merge: overlapping months use the larger total, not a sum."""
    h1_csv = (
        "Statement,Data,Title,Activity Statement\n"
        'Statement,Data,Period,"January 1, 2025 - June 30, 2025"\n'
        "Account Information,Data,Base Currency,EUR\n"
        "Deposits & Withdrawals,Header,Currency,Settle Date,Description,Amount\n"
        "Deposits & Withdrawals,Data,EUR,2025-02-13,Electronic Fund Transfer,2500\n"
        "Deposits & Withdrawals,Data,Total,,,2500\n"
    )
    full_csv = (
        "Statement,Data,Title,Activity Statement\n"
        'Statement,Data,Period,"January 1, 2025 - December 31, 2025"\n'
        "Account Information,Data,Base Currency,EUR\n"
        "Deposits & Withdrawals,Header,Currency,Settle Date,Description,Amount\n"
        "Deposits & Withdrawals,Data,EUR,2025-02-13,Electronic Fund Transfer,2500\n"
        "Deposits & Withdrawals,Data,EUR,2025-02-17,Electronic Fund Transfer,5300\n"
        "Deposits & Withdrawals,Data,EUR,2025-07-08,Electronic Fund Transfer,1500\n"
        "Deposits & Withdrawals,Data,Total,,,9300\n"
    )
    db = tmp_path / "portfolio.db"
    apply_import(h1_csv, mode=ImportMode.MERGE, db_path=db)
    apply_import(full_csv, mode=ImportMode.MERGE, db_path=db)

    ctx = create_portfolio_context(db_path=db)
    deposits = ctx.deposits.list_deposits()
    assert len(deposits) >= 2
    feb = next(item for item in deposits if item.period_key == "2025-02")
    jul = next(item for item in deposits if item.period_key == "2025-07")
    assert feb.deposit_eur == pytest.approx(7800.0)
    assert jul.deposit_eur == pytest.approx(1500.0)
    march = next(item for item in deposits if item.period_key == "2025-03")
    assert march.deposit_eur == 0.0


def test_merge_accumulates_complementary_deposits_same_month(tmp_path: Path) -> None:
    eur_csv = (
        "Statement,Data,Title,Activity Statement\n"
        'Statement,Data,Period,"May 1, 2026 - May 31, 2026"\n'
        "Account Information,Data,Base Currency,EUR\n"
        "Deposits & Withdrawals,Header,Currency,Settle Date,Description,Amount\n"
        "Deposits & Withdrawals,Data,EUR,2026-05-11,Electronic Fund Transfer,700.07\n"
        "Deposits & Withdrawals,Data,Total,,,700.07\n"
    )
    usd_csv = (
        "Statement,Data,Title,Activity Statement\n"
        'Statement,Data,Period,"May 1, 2026 - May 31, 2026"\n'
        "Account Information,Data,Base Currency,EUR\n"
        "Deposits & Withdrawals,Header,Currency,Settle Date,Description,Amount\n"
        "Deposits & Withdrawals,Data,USD,2026-05-06,Electronic Fund Transfer,4000\n"
        "Deposits & Withdrawals,Data,Total,,,4000\n"
        "Deposits & Withdrawals,Data,Total in EUR,,,16752\n"
        "Deposits & Withdrawals,Data,Total Deposits & Withdrawals in EUR,,,17452.07\n"
    )
    db = tmp_path / "portfolio.db"
    apply_import(eur_csv, mode=ImportMode.REPLACE, db_path=db)
    apply_import(usd_csv, mode=ImportMode.MERGE, db_path=db)

    ctx = create_portfolio_context(db_path=db)
    may = next(item for item in ctx.deposits.list_deposits() if item.period_key == "2026-05")
    assert may.deposit_eur == pytest.approx(17452.07)
    assert may.deposit_usd == pytest.approx(17452.07 / (16752.0 / 4000.0))


def test_merge_same_file_twice_is_idempotent(tmp_path: Path, sample_csv: str) -> None:
    db = tmp_path / "portfolio.db"
    first = apply_import(sample_csv, mode=ImportMode.MERGE, db_path=db)
    ctx = create_portfolio_context(db_path=db)
    trades_after_first = len(ctx.journal.list_purchases(portfolio_only=False))
    deposits_after_first = len(ctx.deposits.list_deposits())

    second = apply_import(sample_csv, mode=ImportMode.MERGE, db_path=db)
    ctx = create_portfolio_context(db_path=db)

    assert second.trades_imported == 0
    assert second.dividends_imported == 0
    assert second.deposits_imported == 0
    assert len(ctx.journal.list_purchases(portfolio_only=False)) == trades_after_first
    assert len(ctx.deposits.list_deposits()) == deposits_after_first
    assert first.trades_imported > 0


@pytest.mark.parametrize("first_mode", [ImportMode.REPLACE, ImportMode.MERGE])
def test_import_trade_fills_deduplicate_across_migrated_accounts(
    tmp_path: Path, first_mode: ImportMode
) -> None:
    header = (
        "Statement,Data,Title,Activity Statement\n"
        "Account Information,Data,Account,{account}\n"
        "Trades,Header,DataDiscriminator,Asset Category,Currency,Symbol,Date/Time,"
        "Quantity,T. Price,Proceeds,Comm/Fee,IB Execution ID\n"
    )

    def trade(when: str, execution_id: str = "") -> str:
        return f'Trades,Data,Order,Stocks,USD,AAPL,"{when}",3,150,-450,-1,{execution_id}\n'

    first_trade = trade("2025-02-13, 09:30:00")
    second_trade = trade("2025-02-13, 09:31:00")
    first = header.format(account="U1111111") + first_trade + first_trade + second_trade
    overlap = (
        header.format(account="U2222222")
        + trade("2025-02-13 09:30:00", "execution-1")
        + trade("2025-02-13 09:30:00", "execution-3")
    )
    db = tmp_path / "portfolio.db"
    assert preview_import(first).trade_count == 2

    initial = apply_import(first, mode=first_mode, db_path=db)
    assert (initial.trades_imported, initial.trade_rows_duplicates) == (2, 1)
    after_transition = apply_import(overlap, mode=ImportMode.MERGE, db_path=db)
    assert (after_transition.trades_imported, after_transition.trade_rows_duplicates) == (1, 1)

    repeated = apply_import(overlap, mode=ImportMode.MERGE, db_path=db)
    assert (repeated.trades_imported, repeated.trade_rows_duplicates) == (0, 2)
    assert repeated.accepted
    again = apply_import(first, mode=ImportMode.MERGE, db_path=db)
    assert (again.trades_imported, again.trade_rows_duplicates) == (0, 3)

    lots = create_portfolio_context(db_path=db).journal.list_purchases(portfolio_only=False)
    assert len(lots) == 1
    assert lots[0].shares == 9
    assert lots[0].commission_usd == 3


@pytest.mark.parametrize("known_quantity", [3, 5])
def test_trade_merge_checks_overlap_with_legacy_journal_lot(
    tmp_path: Path, known_quantity: int
) -> None:
    db = tmp_path / "portfolio.db"
    ctx = create_portfolio_context(db_path=db)
    ctx.journal.add_purchase(
        "AAPL", date(2025, 2, 13), 150, shares=known_quantity, commission_usd=1, source="ibkr"
    )
    statement = (
        "Statement,Data,Title,Activity Statement\n"
        'Trades,Data,Order,Stocks,USD,AAPL,"2025-02-13, 09:30:00",3,150,-450,USD,-1\n'
    )
    result = apply_import(statement, mode=ImportMode.MERGE, db_path=db)

    assert result.trades_imported == 0
    (lot,) = ctx.journal.list_purchases(portfolio_only=False)
    assert lot.shares == known_quantity
    if known_quantity == 3:
        assert result.trade_rows_duplicates == 1
        assert result.accepted
    else:
        assert result.trade_rows_duplicates == 0
        assert any("may overlap" in issue.message for issue in result.issues)


def test_merge_does_not_overwrite_manual_journal_row(tmp_path: Path) -> None:
    csv_text = (
        "Statement,Data,Title,Activity Statement\n"
        "Open Positions,Data,Summary,Stocks,USD,AAPL,10,150,150,1500\n"
        'Trades,Data,Order,Stocks,USD,AAPL,"2025-02-13, 09:30:00",10,150,1500,USD,-1.25\n'
    )
    db = tmp_path / "portfolio.db"
    ctx = create_portfolio_context(db_path=db)
    ctx.journal.add_purchase(
        "AAPL",
        date(2025, 2, 13),
        150.0,
        shares=99.0,
        commission_usd=0.0,
        side="buy",
        source="manual",
    )

    apply_import(csv_text, mode=ImportMode.MERGE, db_path=db)

    manual_rows = [
        p
        for p in create_portfolio_context(db_path=db).journal.list_purchases(portfolio_only=False)
        if p.symbol == "AAPL" and p.source == "manual"
    ]
    assert len(manual_rows) == 1
    assert manual_rows[0].shares == pytest.approx(99.0)


def test_apply_import_invalidates_cache_and_syncs_vector(
    tmp_path: Path,
    sample_csv: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = tmp_path / "portfolio.db"
    invalidate_calls: list[bool] = []
    sync_calls: list[bool] = []

    monkeypatch.setattr(
        "services.portfolio_session.invalidate_holdings_cache",
        lambda: invalidate_calls.append(True),
    )

    def _sync(**kwargs: object) -> dict[str, int]:
        sync_calls.append(True)
        return {"linked": 2}

    monkeypatch.setattr(
        "services.portfolio_vector_sync.sync_portfolio_to_vector_db",
        _sync,
    )

    apply_import(sample_csv, mode=ImportMode.REPLACE, db_path=db)

    assert invalidate_calls
    assert sync_calls


def test_merge_import_never_calls_clear_user_portfolio(
    tmp_path: Path,
    sample_csv: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = tmp_path / "portfolio.db"
    ctx = create_portfolio_context(db_path=db)
    ctx.portfolio.upsert_holding("VZ", shares=5, avg_cost_per_share=40.0)

    clear_calls: list[bool] = []

    def _fail_clear(**kwargs: object) -> None:
        clear_calls.append(True)
        raise AssertionError("merge must not clear portfolio tables")

    monkeypatch.setattr(
        "services.portfolio_broker_import_service.clear_user_portfolio",
        _fail_clear,
    )

    apply_import(sample_csv, mode=ImportMode.MERGE, db_path=db)

    assert not clear_calls
    symbols = {h.symbol for h in create_portfolio_context(db_path=db).portfolio.list_holdings()}
    assert "VZ" in symbols


def test_replace_failure_after_clear_restores_previous_portfolio(
    tmp_path: Path,
    sample_csv: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = tmp_path / "portfolio.db"
    ctx = create_portfolio_context(db_path=db)
    ctx.portfolio.upsert_holding("VZ", shares=5, avg_cost_per_share=40.0)
    ctx.journal.add_purchase("VZ", date(2024, 1, 15), 40.0, shares=5, side="buy", source="manual")
    ctx.deposits.upsert_deposit(
        year=2024,
        month=1,
        label="Jan 2024",
        deposit_eur=500.0,
        deposit_usd=540.0,
        portfolio_eur=500.0,
    )
    ctx.receipts.upsert_broker_receipt(
        symbol="VZ",
        ex_date=date(2024, 2, 1),
        pay_date=date(2024, 2, 1),
        per_share_usd=0.65,
        shares_held=5,
        gross_usd=3.25,
        withholding_usd=0.49,
        net_usd=2.76,
        dedup_key="vz-2024-02-01",
    )
    ctx.dividends.upsert_monthly_total(2024, 2, gross_usd=3.25, net_usd=2.76)

    def _fail_timeline(*args: object, **kwargs: object) -> tuple[int, int, list[object]]:
        raise RuntimeError("injected replace failure")

    monkeypatch.setattr(
        "services.portfolio_broker_import_service.sync_monthly_portfolio_timeline",
        _fail_timeline,
    )

    with pytest.raises(RuntimeError, match="injected replace failure"):
        apply_import(sample_csv, mode=ImportMode.REPLACE, db_path=db)

    restored = create_portfolio_context(db_path=db)
    symbols = {holding.symbol for holding in restored.portfolio.list_holdings()}
    assert symbols == {"VZ"}
    purchases = restored.journal.list_purchases(portfolio_only=False)
    assert len(purchases) == 1
    assert purchases[0].symbol == "VZ"
    deposits = restored.deposits.list_deposits()
    assert len(deposits) == 1
    assert deposits[0].deposit_eur == 500.0
    receipts = restored.receipts.list_for_symbol("VZ")
    assert len(receipts) == 1
    assert receipts[0].gross_usd == 3.25
    assert receipts[0].withholding_usd == 0.49
    assert receipts[0].net_usd == 2.76
    monthly = restored.dividends.list_dividends()
    assert len(monthly) == 1
    assert monthly[0].net_usd == 2.76


def test_share_reconciliation_discloses_estimated_openings_and_negative_trade_net(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from services.ibkr_activity_parser import ImportIssueLevel

    monkeypatch.setattr("services.fx_rate_service.load_eur_usd_market_series", lambda: [])
    statement = (
        "Statement,Data,Title,Activity Statement\n"
        'Statement,Data,Period,"January 1, 2025 - December 31, 2025"\n'
        "Open Positions,Data,Summary,Stocks,USD,SWKS,50,60,60,3000\n"
        "Open Positions,Data,Summary,Stocks,USD,VSNT,4,40,40,160\n"
        'Trades,Data,Order,Stocks,USD,SWKS,"2025-02-13, 09:30:00",30,60,1800,USD,-1.00\n'
        'Trades,Data,Order,Stocks,USD,VSNT,"2025-03-01, 09:30:00",-0.08,40,3.2,USD,-0.01\n'
    )
    db = tmp_path / "portfolio.db"
    result = apply_import(statement, mode=ImportMode.REPLACE, db_path=db)
    relevant = [issue for issue in result.issues if issue.section == "Open Positions"]
    swks = next(issue for issue in relevant if issue.message.startswith("SWKS:"))
    vsnt = next(issue for issue in relevant if issue.message.startswith("VSNT:"))
    assert swks.level == ImportIssueLevel.INFO
    assert "20 estimated opening shares" in swks.message
    assert vsnt.level == ImportIssueLevel.WARNING
    assert "4.08 estimated opening shares" in vsnt.message
    assert "corporate actions" in vsnt.message
    assert "acquisition date is unverified" in vsnt.message
    ctx = create_portfolio_context(db_path=db)
    lots = [
        row for row in ctx.journal.list_purchases(portfolio_only=False) if row.source == "ibkr-open"
    ]
    assert {lot.symbol: lot.shares for lot in lots} == pytest.approx({"SWKS": 20, "VSNT": 4.08})
    apply_import(statement, mode=ImportMode.MERGE, db_path=db)
    lots = [
        row for row in ctx.journal.list_purchases(portfolio_only=False) if row.source == "ibkr-open"
    ]
    assert {lot.symbol: lot.shares for lot in lots} == pytest.approx({"SWKS": 20, "VSNT": 4.08})
    assert len(lots) == 2


def test_merge_conflicting_deposit_is_reported_without_overwriting_existing_amounts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("services.fx_rate_service.load_eur_usd_market_series", lambda: [])
    db = tmp_path / "portfolio.db"
    ctx = create_portfolio_context(db_path=db)
    ctx.deposits.upsert_deposit(
        year=2025,
        month=1,
        label="January 2025",
        deposit_eur=1000,
        deposit_usd=1200,
        portfolio_eur=0,
    )
    content = (
        "Statement,Data,Title,Activity Statement\n"
        'Statement,Data,Period,"January 1, 2025 - January 31, 2025"\n'
        "Base Currency Exchange Rate,Data,EUR,0.6923077\n"
        "Deposits & Withdrawals,Data,USD,2025-01-15,Electronic Fund Transfer,1300\n"
    )
    result = apply_import(content, mode=ImportMode.MERGE, db_path=db)
    month = ctx.deposits.list_deposits()[0]
    assert month.deposit_eur == pytest.approx(1000)
    assert month.deposit_usd == pytest.approx(1200)
    assert any("conflict across currencies" in issue.message for issue in result.issues)
    assert not any("stored deposit" in issue.message for issue in result.issues)


def test_later_statement_preserves_estimated_opening_date_for_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("services.fx_rate_service.load_eur_usd_market_series", lambda: [])
    first = (
        "Statement,Data,Title,Activity Statement\n"
        'Statement,Data,Period,"January 1, 2025 - December 31, 2025"\n'
        "Open Positions,Data,Summary,Stocks,USD,SWKS,50,60,60,3000\n"
        'Trades,Data,Order,Stocks,USD,SWKS,"2025-02-13, 09:30:00",30,60,1800,USD,-1.00\n'
    )
    later = (
        "Statement,Data,Title,Activity Statement\n"
        'Statement,Data,Period,"January 1, 2026 - December 31, 2026"\n'
        "Open Positions,Data,Summary,Stocks,USD,SWKS,50,60,60,3000\n"
    )
    db = tmp_path / "portfolio.db"
    apply_import(first, mode=ImportMode.REPLACE, db_path=db)
    apply_import(later, mode=ImportMode.MERGE, db_path=db)
    ctx = create_portfolio_context(db_path=db)
    opening = [
        row for row in ctx.journal.list_purchases(portfolio_only=False) if row.source == "ibkr-open"
    ]
    assert len(opening) == 1
    assert opening[0].purchase_date == date(2025, 1, 1)
    assert opening[0].shares == pytest.approx(20)


def test_november_income_uses_ibkr_accruals_until_cash_posts(tmp_path: Path) -> None:
    from data_ingestion.models import DividendRecord, StockDocument
    from services.portfolio_dividend_calendar import build_portfolio_dividend_calendar
    from services.portfolio_dividend_cash import build_dividend_income_history

    db = tmp_path / "portfolio.db"
    position_rows = (
        "Open Positions,Data,Summary,Stocks,USD,AFG,35,100,100,3500\n"
        "Open Positions,Data,Summary,Stocks,USD,SBUX,50,80,80,4000\n"
    )
    receipt_row = (
        'Dividends,Data,USD,2026-11-16,"AFG(US0259321042) Cash Dividend USD 1.00 per Share",35\n'
    )
    accrual_header = (
        "Change in Dividend Accruals,Header,Asset Category,Currency,Symbol,Date,Ex Date,"
        "Pay Date,Quantity,Tax,Fee,Gross Rate,Gross Amount,Net Amount,Code\n"
    )

    def statement(period: str, rows: str) -> str:
        return (
            "Statement,Data,Title,Activity Statement\n"
            f'Statement,Data,Period,"{period}"\n'
            "Account Information,Data,Account,U1234567\n"
            "Account Information,Data,Base Currency,USD\n"
            + position_rows
            + receipt_row
            + accrual_header
            + rows
        )

    initial = statement(
        "November 1, 2026 - November 24, 2026",
        "Change in Dividend Accruals,Data,Stocks,USD,AFG,2026-11-09,2026-11-10,"
        "2026-11-25,35,12.25,0,3.50,122.50,110.25,Po\n"
        "Change in Dividend Accruals,Data,Stocks,USD,SBUX,2026-11-12,2026-11-13,"
        "2026-11-27,50,3.15,0,0.63,31.50,28.35,Po\n"
        "Change in Dividend Accruals,Data,Stocks,USD,SBUX,2026-11-12,2026-11-13,"
        "2026-11-26,50,3.15,0,0.63,31.50,28.35,Po\n"
        "Change in Dividend Accruals,Data,Stocks,USD,SBUX,2026-11-13,2026-11-13,"
        "2026-11-26,50,-3.15,0,0.63,-31.50,-28.35,Re\n",
    )
    ctx = create_portfolio_context(db_path=db)
    assert apply_import(initial, mode=ImportMode.MERGE, db_path=db).dividend_schedule_updated
    assert not apply_import(initial, mode=ImportMode.MERGE, db_path=db).dividend_schedule_updated

    # A cached forecast from a closed position must stay out of the total.
    ctx.receipts.sync_receipt(
        "OHI",
        ex_date=date(2026, 11, 12),
        pay_date=date(2026, 11, 25),
        per_share_usd=0.68,
        shares_held=10,
        gross_usd=6.8,
    )

    def november():
        with (
            patch("services.portfolio_context.create_portfolio_context", return_value=ctx),
            patch(
                "services.portfolio_dividend_cash.resolve_dividend_documents", return_value=({}, {})
            ),
        ):
            return build_dividend_income_history(reference_date=date(2026, 12, 2))

    assert len(ctx.receipts.list_posted_between(date(2026, 11, 1), date(2026, 11, 30))) == 1
    history = november()
    assert history.received[0].gross_usd == 35.0
    assert history.accrued[0].gross_usd == 154.0
    assert history.accrued[0].net_usd == 138.60
    assert history.estimated == []

    calendar = build_portfolio_dividend_calendar(
        ctx.portfolio.list_open_holdings(),
        vector_docs={
            "SBUX": StockDocument(
                symbol="SBUX",
                name="Starbucks",
                dividend_history=[DividendRecord(date(2026, 11, 13), date(2026, 11, 27), 0.63)],
            ),
        },
        stock_data={},
        reference_date=date(2026, 11, 24),
        receipt_store=ctx.receipts,
    )
    assert calendar.current_month.received_cash == 35.0
    assert calendar.current_month.accrued_cash == 154.0
    assert calendar.current_month.market_estimate_cash == 0.0

    partial = statement(
        "November 25, 2026 - November 26, 2026",
        "",
    ) + (
        "Dividends,Data,USD,2026-11-25,"
        '"AFG(US0259321042) Cash Dividend USD 3.50 per Share",122.50\n'
        'Withholding Tax,Data,USD,2026-11-25,"AFG(US0259321042) Cash Dividend - US Tax",-12.25\n'
    )
    assert apply_import(partial, mode=ImportMode.MERGE, db_path=db).dividend_schedule_updated
    assert not apply_import(initial, mode=ImportMode.MERGE, db_path=db).dividend_schedule_updated
    history = november()
    assert history.received[0].gross_usd == 157.50
    assert history.received[0].net_usd == 145.25
    assert history.accrued[0].gross_usd == 31.50

    final = statement(
        "November 27, 2026 - November 30, 2026",
        "",
    ) + (
        "Dividends,Data,USD,2026-11-27,"
        '"SBUX(US8552441094) Cash Dividend USD 0.63 per Share",31.50\n'
        'Withholding Tax,Data,USD,2026-11-27,"SBUX(US8552441094) Cash Dividend - US Tax",-3.15\n'
    )
    assert apply_import(final, mode=ImportMode.MERGE, db_path=db).dividend_schedule_updated
    history = november()
    assert history.received[0].gross_usd == 189.0
    assert history.received[0].net_usd == 173.6
    assert history.accrued == []
