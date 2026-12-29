"""Tests for portfolio cache invalidation helpers."""
# ruff: noqa: S101

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from services.portfolio_refresh import (
    invalidate_section_caches,
    make_section_refresher,
)


@pytest.mark.parametrize("section", ["dividend_growth", "all"])
def test_invalidate_dividend_growth_cache(section: str) -> None:
    with patch("ui.portfolio_details_view._load_dividend_growth") as mock_growth:
        invalidate_section_caches(["journal", "deposits"])
        mock_growth.clear.assert_not_called()
        invalidate_section_caches([section])
        mock_growth.clear.assert_called_once()


def test_dividend_growth_cache_is_scoped_to_portfolio_and_holdings(tmp_path, monkeypatch) -> None:
    from services.portfolio_context import create_portfolio_context
    from ui.portfolio_details_view import _load_dividend_growth
    from utils.portfolio_db import compute_portfolio_db_fingerprint

    first = create_portfolio_context(tmp_path / "first.db")
    second = create_portfolio_context(tmp_path / "second.db")
    first.portfolio.upsert_holding("KO", shares=2.0, avg_cost_per_share=60.0)
    second.portfolio.upsert_holding("PEP", shares=2.0, avg_cost_per_share=120.0)

    def open_symbols(service):
        return [holding.symbol for holding in service.portfolio.list_open_holdings()]

    monkeypatch.setattr(
        "services.portfolio_dividend_growth_service.PortfolioDividendGrowthService.build_symbol_growth",
        open_symbols,
    )
    fingerprint = compute_portfolio_db_fingerprint(first.db_path, use_cache=False)
    assert _load_dividend_growth((first.db_path, "first", fingerprint)) == ["KO"]
    assert _load_dividend_growth((second.db_path, "second", fingerprint)) == ["PEP"]

    first.portfolio.drop_holding("KO")
    updated = compute_portfolio_db_fingerprint(first.db_path, use_cache=False)
    assert _load_dividend_growth((first.db_path, "first", updated)) == []


def test_section_refresher_full_reload(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_schedule = MagicMock()
    mock_rerun = MagicMock()

    import streamlit as st

    monkeypatch.setattr(st, "rerun", mock_rerun)
    with patch("services.portfolio_refresh.schedule_portfolio_reload", mock_schedule):
        make_section_refresher("holdings")()
    mock_schedule.assert_called_once_with(live_prices=True, sections=["all"])
    mock_rerun.assert_called_once()
