"""Currency consistency across historical portfolio and broker imports."""

from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from data_ingestion.deposits_store import DepositsStore
from services.ibkr_activity_parser import (
    IBKRActivityStatement,
    IBKRDividend,
    IBKRStatementMeta,
    IBKRWithholding,
    _statement_eur_per_usd,
    build_canonical_dividends,
)
from services.portfolio_dashboard_service import PortfolioDashboardService
from services.portfolio_deposits_service import PortfolioDepositsService


def test_history_converts_each_month_and_keeps_recorded_usd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "services.fx_rate_service.load_eur_usd_market_series",
        lambda: [(date(2025, 1, 31), 0.8), (date(2025, 2, 28), 0.9)],
    )
    store = DepositsStore(db_path=tmp_path / "portfolio.db", seed=False)
    store.upsert_deposit(
        year=2025, month=1, label="Jan", deposit_eur=800, deposit_usd=1000, portfolio_eur=1600
    )
    store.upsert_deposit(
        year=2025, month=2, label="Feb", deposit_eur=900, deposit_usd=0, portfolio_eur=2700
    )
    service = PortfolioDashboardService(PortfolioDepositsService(store))
    frame = service.evolution_dataframe(use_computed_portfolio=False, include_current_month=False)
    assert frame["deposit_usd"].tolist() == pytest.approx([1000, 1000])
    assert frame["portfolio_usd"].tolist() == pytest.approx([2000, 3000])
    assert frame["cumulative_deposits_usd"].tolist() == pytest.approx([1000, 2000])
    assert frame.iloc[1]["gain_vs_deposits_usd"] == pytest.approx(1000)
    assert frame.iloc[1]["mom_change_usd_pct"] == pytest.approx(0)
    assert list(
        service.create_evolution_chart(use_computed_portfolio=False, include_current_month=False)
        .data[1]
        .y
    ) == pytest.approx([2000, 3000])


def test_unknown_fx_is_not_a_fabricated_usd_total(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("services.fx_rate_service.load_eur_usd_market_series", lambda: [])
    store = DepositsStore(db_path=tmp_path / "portfolio.db", seed=False)
    store.upsert_deposit(
        year=2025, month=1, label="Jan", deposit_eur=800, deposit_usd=0, portfolio_eur=1600
    )
    service = PortfolioDashboardService(PortfolioDepositsService(store))
    frame = service.evolution_dataframe(use_computed_portfolio=False, include_current_month=False)
    assert pd.isna(frame.iloc[0]["deposit_usd"])
    assert pd.isna(frame.iloc[0]["portfolio_usd"])
    assert pd.isna(frame.iloc[0]["gain_vs_deposits_usd"])
    assert (
        service.create_evolution_chart(use_computed_portfolio=False, include_current_month=False)
        is None
    )


def test_eur_dividends_and_withholding_require_fx() -> None:
    statement = IBKRActivityStatement()
    day = date(2025, 1, 3)
    statement.dividends = [
        IBKRDividend("AAA", day, 1, 10, "EUR"),
        IBKRDividend("BBB", day, 1, 10, "USD"),
    ]
    statement.withholdings = [IBKRWithholding("BBB", day, 2, "EUR")]
    rejected: list[dict[str, str]] = []
    records, count = build_canonical_dividends(statement, rejected_details=rejected)
    assert not records and count == 2
    assert all("exchange rate" in item["reason"] for item in rejected)
    records, count = build_canonical_dividends(statement, eur_per_usd=0.8)
    assert count == 0
    assert records[0].gross_usd == 12.5
    assert records[1].net_usd == 7.5


def test_eur_base_statement_uses_usd_to_base_rate() -> None:
    statement = IBKRActivityStatement(meta=IBKRStatementMeta(base_currency="EUR"))
    statement.fx_rates["USD"] = 0.8
    assert _statement_eur_per_usd(statement) == pytest.approx(0.8)


def test_missing_valuation_does_not_create_false_monthly_return(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "services.fx_rate_service.load_eur_usd_market_series",
        lambda: [(date(2024, 12, 31), 0.8)],
    )
    store = DepositsStore(db_path=tmp_path / "portfolio.db", seed=False)
    store.upsert_deposit(
        year=2025, month=1, label="Jan", deposit_eur=800, deposit_usd=1000, portfolio_eur=1600
    )
    store.upsert_deposit(
        year=2025, month=2, label="Feb", deposit_eur=400, deposit_usd=500, portfolio_eur=0
    )
    store.upsert_deposit(
        year=2025, month=3, label="Mar", deposit_eur=400, deposit_usd=500, portfolio_eur=2400
    )
    service = PortfolioDashboardService(PortfolioDepositsService(store))
    frame = service.evolution_dataframe(use_computed_portfolio=False, include_current_month=False)
    assert pd.isna(frame.iloc[2]["mom_change_usd_pct"])
