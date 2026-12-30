"""
Portfolio-wide holdings summary — total value, day change, unrealized gain/loss.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from services.portfolio_details_service import PortfolioDetailRow


@dataclass(frozen=True)
class HoldingsSummary:
    """Top-line portfolio KPIs shown on the home and holdings views."""

    positions: int
    total_value_usd: float
    acquisition_value_usd: float
    day_change_usd: float | None
    day_change_pct: float | None
    unrealized_gl_usd: float | None
    unrealized_gl_pct: float | None
    unpriced_symbols: tuple[str, ...] = ()
    day_change_positions: int = 0


def previous_close_for_day_change(row: PortfolioDetailRow) -> float | None:
    """Return the comparison price when both USD quotes are usable."""
    if row.price_stale or any(
        price is None or not isfinite(price) or price <= 0
        for price in (row.current_price, row.previous_close)
    ):
        return None
    return row.previous_close


def compute_holdings_summary(rows: list[PortfolioDetailRow]) -> HoldingsSummary:
    """Aggregate current value, day change, and unrealized P/L from detail rows."""
    priced = [row for row in rows if row.current_value is not None]
    total_value = sum(row.current_value or 0.0 for row in priced)
    total_acquisition = sum(row.acquisition_value for row in rows)
    priced_acquisition = sum(row.acquisition_value for row in priced)
    unrealized = total_value - priced_acquisition if priced else None
    unrealized_pct = (
        unrealized / priced_acquisition * 100
        if unrealized is not None and priced_acquisition > 0
        else None
    )

    prior_value = 0.0
    day_change = 0.0
    day_change_positions = 0
    for row in priced:
        previous_close = previous_close_for_day_change(row)
        if previous_close is None or row.current_price is None:
            continue
        prior_value += row.shares * previous_close
        day_change += row.shares * (row.current_price - previous_close)
        day_change_positions += 1

    day_change_usd = day_change if day_change_positions else None
    day_change_pct = day_change / prior_value * 100 if prior_value > 0 else None

    return HoldingsSummary(
        positions=len(rows),
        total_value_usd=round(total_value, 2),
        acquisition_value_usd=round(total_acquisition, 2),
        day_change_usd=round(day_change_usd, 2) if day_change_usd is not None else None,
        day_change_pct=round(day_change_pct, 2) if day_change_pct is not None else None,
        unrealized_gl_usd=round(unrealized, 2) if unrealized is not None else None,
        unrealized_gl_pct=round(unrealized_pct, 2) if unrealized_pct is not None else None,
        unpriced_symbols=tuple(sorted({row.ticker for row in rows if row.current_value is None})),
        day_change_positions=day_change_positions,
    )


def sort_positions_worst_first(rows: list[PortfolioDetailRow]) -> list[PortfolioDetailRow]:
    """Sort by unrealized P/L % ascending — losses and laggards surface first."""

    def _sort_key(row: PortfolioDetailRow) -> tuple[int, float]:
        if row.profit_pct is None:
            return (1, 0.0)
        return (0, row.profit_pct)

    return sorted(rows, key=_sort_key)
