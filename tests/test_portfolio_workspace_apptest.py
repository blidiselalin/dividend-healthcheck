"""Exercise the portfolio workspace against isolated local stores."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

from data_ingestion.models import DividendRecord, PriceHistory, StockDocument
from data_ingestion.vector_store import VectorStore
from db.benchmark_store import BenchmarkPriceStore
from services.background_jobs import list_jobs
from services.deferred_startup import JOB_BENCHMARK_PRICES, JOB_DEPOSIT_VALUATIONS
from services.portfolio_context import PortfolioContext, create_portfolio_context
from services.portfolio_monthly_valuation import MonthPortfolioValuation
from services.portfolio_ui_cache import compute_fast_portfolio_payload
from ui.theme import PORTFOLIO_NAV
from utils.portfolio_db import compute_portfolio_db_fingerprint
from utils.yfinance_compat import YFinanceError

_APP_PATH = Path(__file__).resolve().parents[1] / "app.py"


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> PortfolioContext:
    """Use the real app and stores with deterministic market data, without network I/O."""
    monkeypatch.delenv("DIVIDENDSCOPE_AUTH_REQUIRED", raising=False)
    monkeypatch.delenv("DIVIDENDSCOPE_DEV_EMAIL", raising=False)
    monkeypatch.setenv("DIVIDENDSCOPE_AUTH_DISABLE", "1")
    monkeypatch.setenv("DIVIDENDSCOPE_ENABLE_PRICE_SCHEDULER", "0")
    monkeypatch.setattr("auth.settings._auth_section", lambda: {})
    monkeypatch.setattr("auth.user_context.DATA_DIR", tmp_path)
    monkeypatch.setattr("auth.user_store.USERS_DB_PATH", tmp_path / "users.db")
    monkeypatch.setattr("auth.user_context.restore_owner_portfolio", lambda *_: False)

    monkeypatch.setattr("data_ingestion.vector_store.CHROMADB_AVAILABLE", False)
    market = VectorStore(persist_directory=str(tmp_path / "market"))
    today = date.today()
    market.add_documents(
        [
            StockDocument(
                symbol=symbol,
                name=name,
                exchange=exchange,
                sector=sector,
                market_cap=100_000_000_000,
                current_price=price,
                annual_dividend=4.0,
                dividend_yield=4.0 / price * 100,
                revenue_growth=7.0 if symbol == "KO" else -3.0,
                earnings_growth=9.0 if symbol == "KO" else -5.0,
                last_updated=datetime.now(),
                price_history=[
                    PriceHistory(
                        date=today - timedelta(days=days),
                        open=price,
                        high=price,
                        low=price,
                        close=price,
                        volume=100,
                    )
                    for days in (365, 180, 1, 0)
                ],
                dividend_history=[
                    DividendRecord(
                        ex_date=today - timedelta(days=offset + 7),
                        payment_date=today - timedelta(days=offset),
                        amount=1.0,
                    )
                    for offset in (360, 270, 180, 90)
                ],
            )
            for symbol, name, exchange, sector, price in (
                ("KO", "Coca-Cola", "NYSE", "Consumer Staples", 60.0),
                ("MSFT", "Microsoft", "NASDAQ", "Technology", 400.0),
            )
        ]
    )
    monkeypatch.setattr("services.shared_market_db.get_shared_vector_store", lambda: market)
    monkeypatch.setattr("ui.sp500_research_picker.sp500_symbol_list", lambda: ["KO", "MSFT"])
    monkeypatch.setattr("data_ingestion.sp500_universe.get_sp500_symbols", lambda: ["KO", "MSFT"])
    monkeypatch.setattr("services.fx_rate_service.load_eur_usd_market_series", lambda: [])
    monkeypatch.setattr("data_ingestion.providers.stooq.StooqProvider.fetch", lambda *_: None)
    monkeypatch.setattr(
        "utils.yfinance_history.fetch_price_history", lambda *_a, **_k: pd.DataFrame()
    )
    monkeypatch.setattr(
        "services.portfolio_benchmark_service.PortfolioBenchmarkService._download_close_series",
        lambda *_: pd.Series(dtype=float),
    )
    return create_portfolio_context(db_path=tmp_path / "portfolio.db")


@pytest.fixture
def funded_workspace(workspace: PortfolioContext) -> AppTest:
    pay_date = date.today().replace(day=1)
    buy_date = pay_date - timedelta(days=45)
    workspace.portfolio.upsert_holding("KO", shares=10, avg_cost_per_share=50.0)
    workspace.portfolio.upsert_holding("MSFT", shares=2, avg_cost_per_share=420.0)
    workspace.journal.add_purchase("KO", buy_date, 50.0, shares=10)
    workspace.journal.add_purchase("MSFT", buy_date, 420.0, shares=2)
    workspace.receipts.upsert_broker_receipt(
        symbol="KO",
        ex_date=pay_date - timedelta(days=7),
        pay_date=pay_date,
        per_share_usd=2.0,
        shares_held=10.0,
        gross_usd=20.0,
        withholding_usd=4.0,
        net_usd=16.0,
        dedup_key="workspace-broker-receipt",
    )
    workspace.dividends.upsert_monthly_total(
        pay_date.year, pay_date.month, gross_usd=20.0, net_usd=16.0
    )
    workspace.deposits.upsert_deposit(
        year=pay_date.year,
        month=pay_date.month,
        label="Audit month",
        deposit_eur=1000.0,
        deposit_usd=1100.0,
        portfolio_eur=1300.0,
    )

    payload = compute_fast_portfolio_payload()
    preload = payload["preload"]
    at = AppTest.from_file(str(_APP_PATH), default_timeout=12)
    at.session_state["portfolio_details_rows"] = payload["rows"]
    at.session_state["portfolio_details_time"] = datetime.now()
    at.session_state["portfolio_analysis_ready"] = True
    at.session_state["portfolio_stock_cache"] = preload.stock_data
    at.session_state["portfolio_vector_docs"] = preload.vector_docs
    at.session_state["portfolio_dividend_statuses"] = preload.dividend_statuses
    at.session_state["_portfolio_db_fingerprint"] = compute_portfolio_db_fingerprint()
    return at


def _open_section(at: AppTest, key: str) -> None:
    at.button(key=key).click().run()
    assert not at.exception, at.exception


def _metric_values(at: AppTest, label: str) -> list[str]:
    return [metric.value for metric in at.metric if metric.label == label]


def test_home_section_buttons_open_every_workspace_destination(
    funded_workspace: AppTest, monkeypatch: pytest.MonkeyPatch
) -> None:
    import streamlit as st

    from ui import sidebar_progress_panel

    render_sidebar_progress = sidebar_progress_panel.render_sidebar_progress

    def rerun_before_nav_once() -> None:
        monkeypatch.setattr(
            sidebar_progress_panel, "render_sidebar_progress", render_sidebar_progress
        )
        st.rerun()

    at = funded_workspace.run()
    assert not at.exception, at.exception
    history = next(tab for tab in at.tabs if tab.label == "History")
    assert any("Capital & performance" in item.value for item in history.markdown)
    assert not history.checkbox
    for label, key, _ in PORTFOLIO_NAV[1:]:
        _open_section(at, f"portfolio_nav_{key}")
        assert at.session_state["portfolio_section_label"] == label
        if key == "deposits":
            # A completed background job can request a rerun before the nav renders.
            monkeypatch.setattr(
                sidebar_progress_panel, "render_sidebar_progress", rerun_before_nav_once
            )
        _open_section(at, "portfolio_nav_dashboard")
        assert at.session_state["portfolio_section_label"] == "Home"


def test_holdings_filter_and_return_home(funded_workspace: AppTest) -> None:
    at = funded_workspace.run()
    assert not at.exception, at.exception
    _open_section(at, "sidebar_nav_holdings")
    positions = next(table.value for table in at.dataframe if "Ticker" in table.value)
    assert set(positions["Ticker"]) == {"KO", "MSFT"}
    posted = positions.set_index("Ticker")["Posted gross USD"]
    assert posted["KO"] == pytest.approx(20.0)
    assert pd.isna(posted["MSFT"])
    assert "Est. annual gross USD" in positions

    search = next(field for field in at.text_input if field.label == "Search company or ticker")
    search.set_value("KO").run()
    assert not at.exception, at.exception
    assert at.session_state["portfolio_nav_tickers"] == ["KO"]

    search = next(field for field in at.text_input if field.label == "Search company or ticker")
    search.set_value("[").run()
    assert not at.exception, at.exception
    assert at.session_state["portfolio_nav_tickers"] == []

    _open_section(at, "sidebar_nav_home")
    assert at.session_state["portfolio_section_label"] == "Home"
    assert at.session_state["portfolio_view_mode"] == "overview"


def test_dividend_income_and_purchase_journal(funded_workspace: AppTest) -> None:
    at = funded_workspace.run()
    assert not at.exception, at.exception
    _open_section(at, "sidebar_nav_dividends")
    assert _metric_values(at, "Posted cash · gross") == ["$20.00"]
    assert _metric_values(at, "Pending IBKR · gross") == ["—"]
    payments = next(table.value for table in at.dataframe if "Timing" in table.value)
    ko_cash = payments.loc[payments["Source"] == "Posted cash"].iloc[0]
    assert ko_cash["Ticker"] == "KO"
    assert ko_cash["Gross USD"] == pytest.approx(20.0)
    assert ko_cash["Net USD"] == pytest.approx(16.0)

    at.button_group(key="dividend_income_mode").set_value("Posted cash").run()
    assert not at.exception, at.exception
    assert _metric_values(at, "Posted net") == ["$16.00"]
    assert _metric_values(at, "Posted cash · gross") == []
    payers = next(table.value for table in at.dataframe if "Latest payment" in table.value)
    assert payers[["Ticker", "Posted gross", "Posted net"]].values.tolist() == [["KO", 20.0, 16.0]]
    cash = next(
        table.value
        for table in at.dataframe
        if {"Net $", "Gross $", "Tax withheld $"} <= set(table.value.columns)
    )
    assert cash["Net $"].sum() == pytest.approx(16.0)
    assert cash["Tax withheld $"].sum() == pytest.approx(4.0)
    assert any("including sold positions" in item.value for item in at.caption)
    assert any("Quarter" in table.value for table in at.dataframe)

    at.button_group(key="dividend_income_mode").set_value("Calendar & forecast").run()
    at.selectbox(key="dividend_payment_source").select("Posted cash").run()
    at.selectbox(key="dividend_payment_holding").select("KO").run()
    filtered = next(table.value for table in at.dataframe if "Timing" in table.value)
    assert filtered[["Ticker", "Source"]].values.tolist() == [["KO", "Posted cash"]]
    payment_months = at.selectbox(key="dividend_payment_month")
    assert len(payment_months.options) == 14
    payment_months.select_index(13).run()
    assert not at.exception, at.exception
    assert any("No dividend entries match" in item.value for item in at.caption)
    assert _metric_values(at, "Posted cash · gross") == ["$20.00"]

    _open_section(at, "sidebar_nav_journal")
    assert _metric_values(at, "Recorded transactions") == ["2"]
    trades = next(table.value for table in at.dataframe if "Price $" in table.value)
    assert set(trades["Price $"]) == {50.0, 420.0}

    _open_section(at, "sidebar_nav_dividends")
    assert at.selectbox(key="dividend_payment_month").index == 13
    assert at.selectbox(key="dividend_payment_holding").value == "KO"
    assert at.selectbox(key="dividend_payment_source").value == "Posted cash"


def test_portfolio_growth_compares_business_results_of_open_holdings(funded_workspace) -> None:
    at = funded_workspace.run()
    _open_section(at, "sidebar_nav_growth")
    at.button_group(key="portfolio_growth_mode").set_value("Business growth").run()
    assert not at.exception, at.exception
    frame = next(table.value for table in at.dataframe if "Business trend" in table.value)
    assert frame.set_index("Ticker")["Business trend"].to_dict() == {
        "KO": "Both growing",
        "MSFT": "Both declining",
    }
    assert frame["Report period"].isna().all()
    at.selectbox(key="owned_growth_filter").select("Both declining").run()
    filtered = next(table.value for table in at.dataframe if "Business trend" in table.value)
    assert filtered["Ticker"].tolist() == ["MSFT"]


def test_sold_stock_stays_out_of_portfolio_lists_after_cached_refresh(
    funded_workspace: AppTest, workspace: PortfolioContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    import streamlit as st

    close_date = date.today() - timedelta(days=1)
    workspace.journal.add_purchase("AMCR", close_date, 10.0, shares=2, side="sell")
    old_rows = list(funded_workspace.session_state["portfolio_details_rows"])
    stale_rows = [*old_rows, replace(old_rows[0], ticker="AMCR", company="Amcor")]

    def apply_stale_refresh() -> list[str]:
        st.session_state["portfolio_details_rows"] = stale_rows
        return ["portfolio_db_refresh"]

    monkeypatch.setattr("services.deferred_startup.apply_background_results", apply_stale_refresh)
    at = funded_workspace.run()
    assert not at.exception, at.exception
    _open_section(at, "sidebar_nav_holdings")
    positions = next(table.value for table in at.dataframe if "Ticker" in table.value)
    assert set(positions["Ticker"]) == {"KO", "MSFT"}

    _open_section(at, "sidebar_nav_journal")
    by_stock = next(table.value for table in at.dataframe if "# Trades" in table.value)
    assert set(by_stock["Ticker"]) == {"KO", "MSFT"}
    history = next(table.value for table in at.dataframe if "Side" in table.value)
    assert history.loc[history["Ticker"] == "AMCR", "Side"].tolist() == ["Sell"]


def test_history_is_accessible_after_the_last_position_is_sold(
    workspace: PortfolioContext,
    funded_workspace: AppTest,
) -> None:
    workspace.journal.add_purchase("KO", date.today(), 60.0, shares=10, side="sell")
    for holding in workspace.portfolio.list_open_holdings():
        workspace.portfolio.drop_holding(holding.symbol)

    at = funded_workspace.run()
    assert not at.exception, at.exception
    _open_section(at, "sidebar_nav_dividends")
    assert _metric_values(at, "Posted net") == ["$16.00"]
    assert _metric_values(at, "Posted cash · gross") == []

    _open_section(at, "sidebar_nav_journal")
    history = next(table.value for table in at.dataframe if "Side" in table.value)
    assert history.loc[history["Side"] == "Sell", "Ticker"].tolist() == ["KO"]


def test_growth_screen_is_reachable_without_holdings(
    workspace: PortfolioContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in (
        "DIVIDENDSCOPE_LOCAL_LLM_URL",
        "DIVIDENDSCOPE_LLM_API_URL",
        "DIVIDENDSCOPE_LLM_API_KEY",
        "HUGGINGFACE_API_KEY",
        "HF_TOKEN",
    ):
        monkeypatch.delenv(key, raising=False)
    at = AppTest.from_file(str(_APP_PATH), default_timeout=12).run()
    assert not at.exception, at.exception
    _open_section(at, "sidebar_nav_research_screen")
    assert at.session_state["portfolio_section_label"] == "Growth screen"
    assert any("No language model is configured" in note.value for note in at.info)
    assert workspace.portfolio.list_holdings() == []


def test_deposits_show_saved_history_while_prices_are_refreshing(
    workspace: PortfolioContext, funded_workspace: AppTest, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("services.background_jobs._JOB_STORE", {})
    monkeypatch.setattr(
        "services.fx_rate_service.load_eur_usd_market_series",
        lambda: [(date(2025, 1, 31), 0.9)],
    )
    workspace.deposits.upsert_deposit(
        year=2025, month=1, label="January 2025", deposit_eur=800, deposit_usd=0, portfolio_eur=1600
    )
    workspace.deposits.upsert_deposit(
        year=2025, month=2, label="February 2025", deposit_eur=90, deposit_usd=100, portfolio_eur=0
    )
    price_store = BenchmarkPriceStore(db_path=workspace.db_path.with_name("benchmarks.db"))
    price_store.upsert_prices("^GSPC", {date(2025, 1, 31): 5000.0})
    monkeypatch.setattr(
        "services.portfolio_benchmark_service.BenchmarkPriceStore", lambda: price_store
    )
    release = Event()

    def download(_self, symbol, _start, _end):
        if not release.wait(15):
            raise TimeoutError("Benchmark request held open by test")
        if symbol == "SCHD":
            return pd.Series([80.0, 100.0], index=pd.to_datetime(["2025-01-31", "2025-02-28"]))
        return pd.Series(dtype=float)

    def value_months(deposits, **_kwargs):
        if not release.wait(15):
            raise TimeoutError("Valuation held open by test")
        assert "2025-01" not in {deposit.period_key for deposit in deposits}
        return {"2025-02": MonthPortfolioValuation(2000.0, 1840.0, 1, 1)}

    monkeypatch.setattr(
        "services.portfolio_benchmark_service.PortfolioBenchmarkService._download_close_series",
        download,
    )
    monkeypatch.setattr(
        "services.portfolio_timeline_service.compute_monthly_portfolio_valuations", value_months
    )

    try:
        at = funded_workspace.run()
        _open_section(at, "sidebar_nav_deposits")
        display = next(table.value for table in at.dataframe if "Cumul. deposits $" in table.value)
        january = display.loc[display["Month"] == "January 2025", "Portfolio $"].item()
        assert january == pytest.approx(1600 / 0.9)
        assert _metric_values(at, "S&P 500 (DCA)") == ["$889"]
        labels = [item.proto.text for item in at.get("progress")]
        assert any("Updating portfolio history" in label for label in labels)
        assert any("Updating benchmark prices" in label for label in labels)
    finally:
        release.set()
        deadline = monotonic() + 5
        while monotonic() < deadline:
            jobs = [
                job
                for job in list_jobs(scope="local")
                if job.kind in {JOB_BENCHMARK_PRICES, JOB_DEPOSIT_VALUATIONS}
            ]
            if len(jobs) == 2 and all(job.status in ("done", "error") for job in jobs):
                break
            sleep(0.02)

    assert len(jobs) == 2 and all(job.status == "done" for job in jobs)
    saved = {item.period_key: item for item in workspace.deposits.list_deposits()}
    assert saved["2025-01"].portfolio_eur == 1600
    assert saved["2025-02"].portfolio_eur == 1800
    assert saved["2025-02"].deposit_eur == 90
    assert price_store.load_prices("SCHD", date(2025, 1, 1), date(2025, 1, 31)) == {
        date(2025, 1, 31): 80.0,
    }

    at.run()
    assert not at.exception
    assert _metric_values(at, "SCHD (DCA)") == ["$1,211"]


def test_deposits_and_monthly_editor_use_the_same_store(
    workspace: PortfolioContext, funded_workspace: AppTest, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "services.fx_rate_service.load_eur_usd_market_series", lambda: [(date(2000, 1, 1), 0.9)]
    )
    at = funded_workspace.run()
    assert not at.exception
    _open_section(at, "sidebar_nav_deposits")
    assert _metric_values(at, "Total deposits") == ["$1,100.00"]

    previous_month = (date.today().replace(day=1) - timedelta(days=1)).replace(day=1)
    at.number_input(key="pm_evo_year_new").set_value(previous_month.year)
    at.number_input(key="pm_evo_month_new").set_value(previous_month.month)
    at.number_input(key="pm_evo_usd_new").set_value(550.0)
    at.number_input(key="pm_evo_port_usd_new").set_value(800.0)
    at.button(key="pm_evo_save_new").click().run()

    assert not at.exception
    records = workspace.deposits.list_deposits()
    assert any(
        record.period == previous_month and record.deposit_eur == 495.0 for record in records
    )
    assert _metric_values(at, "Total deposits") == ["$1,650.00"]


def test_home_income_shortcut_opens_the_holding_when_news_is_unavailable(
    funded_workspace: AppTest, monkeypatch: pytest.MonkeyPatch
) -> None:
    class OfflineNewsTicker:
        info: dict[str, str] = {}

        @property
        def news(self) -> list[dict[str, str]]:
            raise YFinanceError("Test market news unavailable")

    monkeypatch.setattr(
        "services.news_service.yf", SimpleNamespace(Ticker=lambda _: OfflineNewsTicker())
    )
    monkeypatch.setattr("services.news_service.FEEDPARSER_AVAILABLE", False)
    at = funded_workspace.run()
    assert not at.exception, at.exception
    _open_section(at, "home_income_chip_KO")
    assert at.session_state["portfolio_selected_symbol"] == "KO"
    assert any(item.value == "KO — Coca-Cola" for item in at.subheader)
    assert _metric_values(at, "Posted gross") == ["$20.00"]
    assert _metric_values(at, "Posted net") == ["$16.00"]
    assert any("No recent news found for KO" in item.value for item in at.caption)
    assert not at.error

    at.selectbox(key="portfolio_holding_nav_symbol").select("MSFT").run()
    assert not at.exception, at.exception
    assert at.session_state["portfolio_selected_symbol"] == "MSFT"
    assert any(item.value == "MSFT — Microsoft" for item in at.subheader)
    assert _metric_values(at, "Posted gross") == []
    assert any("No recent news found for MSFT" in item.value for item in at.caption)
    assert not at.error
