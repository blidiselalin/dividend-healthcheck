"""Portfolio positions dataframes and percentage styling."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pandas as pd

from services.portfolio_holdings_summary import previous_close_for_day_change
from services.sector_exposure import holding_allocation_label, holding_dividend_note

if TYPE_CHECKING:
    from services.portfolio_details_service import PortfolioDetailRow

_POS_BG = "rgba(16, 185, 129, 0.2)"
_POS_FG = "#34d399"
_NEG_BG = "rgba(239, 68, 68, 0.32)"
_NEG_FG = "#fca5a5"
_NEUTRAL_FG = "#94a3b8"
_SIGNED_PCT_COLUMNS = ("P/L %", "Day %", "1Y %")


def _day_change_pct(row: PortfolioDetailRow) -> float | None:
    previous_close = previous_close_for_day_change(row)
    if row.current_price is None or previous_close is None:
        return None
    return round((row.current_price - previous_close) / previous_close * 100, 2)


def missing_dividend_estimate(row: PortfolioDetailRow) -> bool:
    return row.annual_income is None and holding_dividend_note(row) is None


def _data_gaps(row: PortfolioDetailRow) -> str:
    gaps = []
    if row.current_value is None:
        gaps.append("Missing price")
    if row.price_stale:
        gaps.append("Stale price")
    if missing_dividend_estimate(row):
        gaps.append("Missing dividend estimate")
    if row.yield_history_thin:
        gaps.append("Thin dividend history")
    return " · ".join(gaps)


def build_home_positions_dataframe(
    rows: list[PortfolioDetailRow],
    *,
    priority_by_symbol: dict[str, str] | None = None,
) -> pd.DataFrame:
    """Build the Home grid from the snapshot and the same alerts shown above it."""
    priorities = priority_by_symbol or {}
    return pd.DataFrame(
        [
            {
                "Ticker": row.ticker,
                "Value $": row.current_value,
                "P/L %": row.profit_pct,
                "Est. dividends $": row.annual_income,
                "Priority alert": priorities.get(row.ticker, ""),
                "Weight %": row.weight_pct,
                "Day %": _day_change_pct(row),
                "Yield %": row.dividend_yield_pct,
                "1Y %": row.change_365d_pct,
                "Company": row.company or row.ticker,
                "Sector": holding_allocation_label(row),
                "Data gaps": _data_gaps(row),
            }
            for row in rows
        ]
    )


def _is_missing(value: object) -> bool:
    if value is None:
        return True
    if isinstance(value, float) and pd.isna(value):
        return True
    return False


def _signed_pct_style(value: object) -> str:
    if _is_missing(value):
        return f"color: {_NEUTRAL_FG};"
    numeric = float(value)
    if numeric < 0:
        return f"background-color: {_NEG_BG}; color: {_NEG_FG}; font-weight: 750;"
    if numeric > 0:
        return f"background-color: {_POS_BG}; color: {_POS_FG}; font-weight: 650;"
    return f"color: {_NEUTRAL_FG};"


def _signed_pct_class(value: object) -> str:
    if _is_missing(value):
        return ""
    numeric = float(value)
    if numeric < 0:
        return "ds-pct-loss"
    if numeric > 0:
        return "ds-pct-gain"
    return ""


def _style_signed_pct_dataframe(
    df: pd.DataFrame,
    *,
    pct_columns: tuple[str, ...],
) -> pd.DataFrame | Any:
    """Highlight signed percentage columns for Streamlit tables."""
    if df.empty:
        return df

    classes = pd.DataFrame("", index=df.index, columns=df.columns)
    for col in pct_columns:
        if col in df.columns:
            classes[col] = df[col].map(_signed_pct_class)
    styler = df.style
    for col in pct_columns:
        if col in df.columns:
            styler = styler.map(_signed_pct_style, subset=[col])
    return styler.set_td_classes(classes)


def style_home_positions_dataframe(df: pd.DataFrame) -> pd.DataFrame | Any:
    """Highlight losses in red and gains in green for the home positions table."""
    return _style_signed_pct_dataframe(df, pct_columns=_SIGNED_PCT_COLUMNS)


HOLDINGS_DETAIL_PCT_COLUMNS = ("Profit %", "180", "365 Day %")


def style_holdings_detail_dataframe(df: pd.DataFrame) -> pd.DataFrame | Any:
    """Color profit and price-change columns on the Holdings detail table."""
    return _style_signed_pct_dataframe(df, pct_columns=HOLDINGS_DETAIL_PCT_COLUMNS)
