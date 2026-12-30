"""Home positions table service — concerns and dataframe shape."""

from __future__ import annotations

from services.portfolio_details_service import PortfolioDetailRow
from services.portfolio_position_table import (
    build_home_positions_dataframe,
    style_holdings_detail_dataframe,
    style_home_positions_dataframe,
)


def _row(**overrides) -> PortfolioDetailRow:
    base = {
        "company": "Test Co",
        "ticker": "TST",
        "market_cap": None,
        "pe_ratio": None,
        "shares": 10.0,
        "current_price": 100.0,
        "current_value": 1000.0,
        "avg_cost_per_share": 90.0,
        "acquisition_value": 900.0,
        "profit": -100.0,
        "profit_pct": -10.0,
        "estimated_avg_price": 90.0,
        "medium_price_365d": None,
        "price_180d": None,
        "price_365d": None,
        "change_180d_pct": -12.0,
        "change_365d_pct": -18.0,
        "weight_pct": 5.0,
        "dividend_yield_pct": 10.5,
        "dividend_per_share": 1.0,
        "annual_income": 10.0,
        "dividend_weight_pct": 5.0,
        "income_weight_pct": 5.0,
        "dividends_paid": 0.0,
        "growth_years": 3,
        "commission": 0.0,
        "sector": "Technology",
        "acquisition_share_pct": 5.0,
        "analyst_rating": "Sell",
        "price_to_fcf": None,
        "computed_dividend": "Yes",
        "ex_dividend_date": None,
        "dividend_pay_date": None,
        "data_source": "test",
        "previous_close": 102.0,
        "price_stale": True,
        "history_thin": True,
    }
    base.update(overrides)
    return PortfolioDetailRow(**base)


def test_home_positions_keep_priority_alerts_data_gaps_and_financial_values_distinct() -> None:
    df = build_home_positions_dataframe(
        [
            _row(ticker="KO", profit_pct=-5.0),
            _row(ticker="TST", price_stale=False, history_thin=False),
        ],
        priority_by_symbol={"KO": "High"},
    )
    assert list(df["Ticker"]) == ["KO", "TST"]
    assert list(df["Priority alert"]) == ["High", ""]
    assert list(df["Est. dividends $"]) == [10.0, 10.0]
    assert list(df["Data gaps"]) == ["Stale price · Thin dividend history", ""]
    assert df["Day %"].isna().to_list() == [True, False]


def test_style_home_positions_marks_loss_and_gain() -> None:
    df = build_home_positions_dataframe(
        [
            _row(ticker="LOSS", profit_pct=-15.0),
            _row(ticker="WIN", profit_pct=12.0, previous_close=101.0),
        ]
    )
    styled = style_home_positions_dataframe(df)
    computed = styled.to_html()
    assert "ds-pct-loss" in computed
    assert "ds-pct-gain" in computed


def test_style_holdings_detail_marks_signed_pct_columns() -> None:
    import pandas as pd

    df = pd.DataFrame(
        {
            "Ticker": ["LOSS", "WIN"],
            "Profit %": [-8.5, 14.2],
            "180": [-3.1, 2.0],
            "365 Day %": [-12.0, 6.5],
        }
    )
    styled = style_holdings_detail_dataframe(df)
    html = styled.to_html()
    assert "ds-pct-loss" in html
    assert "ds-pct-gain" in html
