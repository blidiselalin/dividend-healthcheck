"""
Unit tests for benchmark price storage and comparison.

All tests run in SQLite mode (PYTEST_USE_SQLITE=1 set by conftest autouse fixture).
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from data_ingestion.deposits_store import DepositsStore
from db.benchmark_store import BENCHMARK_ETF_SEED, BenchmarkPriceStore
from services.portfolio_benchmark_service import PortfolioBenchmarkService

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _store(tmp_path: Path) -> BenchmarkPriceStore:
    return BenchmarkPriceStore(db_path=tmp_path / "benchmark.db")


@pytest.mark.parametrize("column_order", ["flat", "price-first", "ticker-first"])
def test_benchmark_comparison_persists_downloaded_closes(
    tmp_path: Path,
    deposits_store: DepositsStore,
    monkeypatch: pytest.MonkeyPatch,
    column_order: str,
) -> None:
    price_store = _store(tmp_path)
    monkeypatch.setattr(
        "services.portfolio_benchmark_service.BenchmarkPriceStore", lambda: price_store
    )
    monkeypatch.setattr("services.fx_rate_service.load_eur_usd_market_series", lambda: [])

    def download(symbol: str, **_kwargs: object) -> pd.DataFrame:
        frame = pd.DataFrame(
            {"Open": [4700.0, 4800.0], "Close": [4850.0, 4900.0]},
            index=pd.to_datetime(["2024-01-30", "2024-01-31"]),
        )
        if column_order != "flat":
            frame.columns = pd.MultiIndex.from_product([frame.columns, [symbol]])
            if column_order == "ticker-first":
                frame.columns = frame.columns.swaplevel()
        return frame

    monkeypatch.setattr("services.portfolio_benchmark_service.yf.download", download)
    deposits_store.upsert_deposit(
        year=2024,
        month=1,
        label="January 2024",
        deposit_eur=90.0,
        deposit_usd=100.0,
        portfolio_eur=92.0,
    )
    service = PortfolioBenchmarkService(deposits_store=deposits_store)

    comparison = service.build_comparison_dataframe()

    assert comparison.loc[0, "S&P 500 $"] == pytest.approx(100.0)
    assert price_store.load_prices("^GSPC", date(2024, 1, 1), date(2024, 1, 31)) == {
        date(2024, 1, 30): 4850.0,
        date(2024, 1, 31): 4900.0,
    }
    assert service.refresh_benchmark_prices()["^GSPC"] == 2


def test_benchmark_uses_current_deposits_and_recovers_after_missing_price(
    tmp_path: Path, deposits_store: DepositsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    price_store = _store(tmp_path)
    monkeypatch.setattr(
        "services.portfolio_benchmark_service.BenchmarkPriceStore", lambda: price_store
    )

    def unexpected_download(*_args, **_kwargs):
        raise AssertionError("Reading stored benchmarks must not download prices")

    monkeypatch.setattr("services.portfolio_benchmark_service.yf.download", unexpected_download)
    for month, cash in [(6, 100.0), (7, 200.0), (8, 0.0)]:
        deposits_store.upsert_deposit(
            year=2026,
            month=month,
            label=str(month),
            deposit_eur=cash * 0.9,
            deposit_usd=cash,
            portfolio_eur=0.0,
        )
    deposits = list(reversed(deposits_store.list_deposits()))
    price_store.upsert_prices("^GSPC", {date(2026, 6, 30): 100.0, date(2026, 8, 28): 300.0})
    service = PortfolioBenchmarkService(deposits_store=deposits_store)
    partial = service.build_comparison_dataframe(deposits, fetch_remote=False)
    assert partial.loc[0, "S&P 500 $"] == pytest.approx(100.0)
    assert partial.loc[1:, "S&P 500 $"].isna().all()

    price_store.upsert_prices("^GSPC", {date(2026, 7, 31): 200.0})
    complete = service.build_comparison_dataframe(
        deposits, deposit_usd_by_period={"2026-07": 400.0}, fetch_remote=False
    )
    assert complete["S&P 500 shares"].tolist() == [1.0, 3.0, 3.0]
    assert complete["S&P 500 $"].tolist() == [100.0, 600.0, 900.0]


# ---------------------------------------------------------------------------
# Price history
# ---------------------------------------------------------------------------


class TestUpsertAndLoadPrices:
    def test_round_trip_single_symbol(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        prices = {
            date(2024, 1, 31): 4850.50,
            date(2024, 2, 29): 5100.25,
            date(2024, 3, 28): 5248.10,
        }
        written = store.upsert_prices("^GSPC", prices)
        assert written == 3

        loaded = store.load_prices("^GSPC", date(2024, 1, 1), date(2024, 3, 31))
        assert len(loaded) == 3
        assert abs(loaded[date(2024, 1, 31)] - 4850.50) < 0.01

    def test_symbol_case_insensitive(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.upsert_prices("schd", {date(2024, 5, 31): 82.55})
        loaded = store.load_prices("SCHD", date(2024, 1, 1), date(2024, 12, 31))
        assert date(2024, 5, 31) in loaded

    def test_date_range_filter(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.upsert_prices(
            "SCHD",
            {
                date(2023, 12, 29): 75.00,
                date(2024, 1, 31): 76.50,
                date(2024, 2, 29): 78.00,
            },
        )
        loaded = store.load_prices("SCHD", date(2024, 1, 1), date(2024, 1, 31))
        assert date(2024, 1, 31) in loaded
        assert date(2023, 12, 29) not in loaded

    def test_upsert_updates_existing_price(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.upsert_prices("SPY", {date(2024, 6, 28): 550.00})
        store.upsert_prices("SPY", {date(2024, 6, 28): 551.50})
        loaded = store.load_prices("SPY", date(2024, 1, 1), date(2024, 12, 31))
        assert abs(loaded[date(2024, 6, 28)] - 551.50) < 0.01

    def test_empty_prices_returns_zero(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        assert store.upsert_prices("SPY", {}) == 0

    def test_load_returns_empty_for_unknown_symbol(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        loaded = store.load_prices("UNKNOWN", date(2024, 1, 1), date(2024, 12, 31))
        assert loaded == {}


class TestCoveredSymbolsAndLatestDate:
    def test_covered_symbols(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        assert store.covered_symbols() == set()
        store.upsert_prices("^GSPC", {date(2024, 1, 31): 4900.0})
        store.upsert_prices("SCHD", {date(2024, 1, 31): 77.0})
        assert store.covered_symbols() == {"^GSPC", "SCHD"}

    def test_latest_date_none_when_empty(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        assert store.latest_date("^GSPC") is None

    def test_latest_date_after_multiple_rows(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.upsert_prices(
            "^GSPC",
            {
                date(2024, 1, 31): 4850.0,
                date(2024, 3, 28): 5100.0,
                date(2024, 2, 29): 5000.0,
            },
        )
        assert store.latest_date("^GSPC") == date(2024, 3, 28)

    def test_price_count(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        assert store.price_count("^GSPC") == 0
        store.upsert_prices("^GSPC", {date(2024, 1, 31): 100.0, date(2024, 2, 29): 101.0})
        assert store.price_count("^GSPC") == 2


# ---------------------------------------------------------------------------
# ETF metadata / best practices
# ---------------------------------------------------------------------------


class TestEtfMetadata:
    def test_get_etf_info_returns_none_when_missing(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        assert store.get_etf_info("SCHD") is None

    def test_upsert_and_get_etf_info(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.upsert_etf_info(
            "SCHD",
            display_name="SCHD",
            full_name="Schwab U.S. Dividend Equity ETF",
            description="Dividend quality screen.",
            expense_ratio_pct=0.06,
            category="US Large Cap Dividend",
            currency="USD",
            best_practices="Hold long-term.",
        )
        info = store.get_etf_info("SCHD")
        assert info is not None
        assert info["display_name"] == "SCHD"
        assert abs(info["expense_ratio_pct"] - 0.06) < 1e-9
        assert info["best_practices"] == "Hold long-term."

    def test_upsert_etf_info_case_insensitive(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.upsert_etf_info(
            "schd",
            display_name="SCHD",
            full_name="Schwab U.S. Dividend Equity ETF",
        )
        assert store.get_etf_info("SCHD") is not None

    def test_upsert_overwrites_existing(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.upsert_etf_info("SCHD", display_name="Old", full_name="Old full")
        store.upsert_etf_info("SCHD", display_name="New", full_name="New full")
        info = store.get_etf_info("SCHD")
        assert info is not None
        assert info["display_name"] == "New"

    def test_get_all_etf_info_empty(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        assert store.get_all_etf_info() == {}

    def test_get_all_etf_info_returns_all(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.upsert_etf_info("^GSPC", display_name="S&P 500", full_name="S&P 500 Index")
        store.upsert_etf_info("SCHD", display_name="SCHD", full_name="Schwab Dividend ETF")
        all_info = store.get_all_etf_info()
        assert "^GSPC" in all_info
        assert "SCHD" in all_info


class TestSeedEtfInfo:
    def test_seed_populates_all_symbols(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        written = store.seed_etf_info_if_empty()
        assert written == len(BENCHMARK_ETF_SEED)
        for sym in BENCHMARK_ETF_SEED:
            info = store.get_etf_info(sym)
            assert info is not None
            assert info["display_name"]
            assert info["best_practices"]

    def test_seed_is_idempotent(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.seed_etf_info_if_empty()
        written_second = store.seed_etf_info_if_empty()
        assert written_second == 0

    def test_seed_skips_already_present(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.upsert_etf_info("^GSPC", display_name="Custom", full_name="Custom full")
        store.seed_etf_info_if_empty()
        # Custom row must not be overwritten by seed
        info = store.get_etf_info("^GSPC")
        assert info is not None
        assert info["display_name"] == "Custom"
