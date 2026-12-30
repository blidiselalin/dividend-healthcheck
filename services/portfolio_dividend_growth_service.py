"""
Portfolio-wide dividend history and growth since 2021 (from the shared market library).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from sqlite3 import Error as SQLiteError
from typing import Any

import pandas as pd

from data_ingestion.portfolio_store import PortfolioStore
from services.clear_dividend_risk import (
    DividendPaymentEvidence,
    DividendRiskEvidence,
    comparable_annual_payments,
    evidence_from_stock_document,
    observed_regular_payments,
)
from utils.chart_theme import PALETTE, bottom_legend, outside_bar_text, style_figure

try:
    from psycopg import Error as PostgresError
except ImportError:
    PostgresError = type("PostgresError", (Exception,), {})

try:
    import plotly.graph_objects as go

    PLOTLY_AVAILABLE = True
except ImportError:
    PLOTLY_AVAILABLE = False

SINCE_YEAR = 2021


@dataclass
class SymbolDividendGrowth:
    symbol: str
    company: str
    annual_by_year: dict[int, float]
    growth_years: int
    cagr_since_start: float | None
    latest_annual: float | None
    shares: float
    first_owned_year: int | None = None  # year user first held this stock
    annual_growth_pct: dict[int, float] = field(default_factory=dict)
    cagr_start_year: int | None = None


class PortfolioDividendGrowthService:
    """Annual dividend per share and portfolio cash from market library history."""

    def __init__(
        self,
        vector_store: Any | None = None,
        portfolio_store: PortfolioStore | None = None,
        journal_store: Any | None = None,
    ) -> None:
        self._vector_store = vector_store
        self.portfolio = portfolio_store or PortfolioStore(seed=False)
        self._journal_store = journal_store

    @property
    def vector_store(self) -> Any:
        if self._vector_store is None:
            from services.shared_market_db import get_shared_vector_store

            self._vector_store = get_shared_vector_store()
        return self._vector_store

    @property
    def journal_store(self) -> Any:
        if self._journal_store is None:
            from data_ingestion.purchase_journal_store import PurchaseJournalStore

            self._journal_store = PurchaseJournalStore(seed=False)
        return self._journal_store

    def _first_owned_years(self) -> dict[str, int]:
        """Return {symbol: first_year_owned} from the purchase journal."""
        result: dict[str, int] = {}
        try:
            for purchase in self.journal_store.list_purchases(portfolio_only=False):
                year = purchase.purchase_date.year
                if purchase.symbol not in result or year < result[purchase.symbol]:
                    result[purchase.symbol] = year
        except (SQLiteError, PostgresError, OSError) as exc:
            import logging

            logging.getLogger(__name__).debug(
                "Could not read purchase journal for ownership tracking: %s", exc
            )
        return result

    def _annual_dividends_from_history(
        self,
        evidence: DividendRiskEvidence,
        *,
        since_year: int = SINCE_YEAR,
        today: date | None = None,
    ) -> tuple[dict[int, float], dict[int, float]]:
        """Group regular payouts by ex-date and compare adjacent completed years."""
        reference = today or date.today()
        grouped: dict[int, list[DividendPaymentEvidence]] = defaultdict(list)
        for payment in observed_regular_payments(evidence.dividend_payments, reference):
            if payment.ex_date.year >= since_year:
                grouped[payment.ex_date.year].append(payment)

        totals = {year: sum(payment.amount for payment in group) for year, group in grouped.items()}
        growth = {
            year: round((totals[year] / totals[year - 1] - 1) * 100, 2)
            for year, current_group in grouped.items()
            if year < reference.year
            and (previous_group := grouped.get(year - 1))
            and comparable_annual_payments(previous_group, current_group)
        }
        return totals, growth

    @staticmethod
    def _consecutive_growth_years(changes: dict[int, float], latest_year: int) -> int:
        streak = 0
        while changes.get(latest_year - streak, 0.0) > 0:
            streak += 1
        return streak

    @staticmethod
    def _cagr(annual: dict[int, float]) -> float | None:
        years = sorted(annual)
        if len(years) < 2:
            return None
        start_year, end_year = years[0], years[-1]
        start_val, end_val = annual[start_year], annual[end_year]
        if start_val <= 0 or end_val <= 0:
            return None
        span = end_year - start_year
        if span <= 0:
            return None
        return float(round(((end_val / start_val) ** (1 / span) - 1) * 100, 2))

    def build_symbol_growth(self, since_year: int = SINCE_YEAR) -> list[SymbolDividendGrowth]:
        holdings = {h.symbol: h for h in self.portfolio.list_open_holdings()}
        if not holdings:
            return []

        from services.portfolio_dividend_cash import resolve_dividend_documents

        docs, _statuses = resolve_dividend_documents(list(holdings.values()))

        # Determine first year each symbol was owned from the purchase journal,
        # falling back to the holding's dividend_tracking_since date.
        journal_first_years = self._first_owned_years()

        today = date.today()
        completed_year = today.year - 1
        results: list[SymbolDividendGrowth] = []
        for symbol, holding in sorted(holdings.items()):
            sym = symbol.strip().upper()
            doc = docs.get(sym) or docs.get(symbol)
            if not doc or not doc.dividend_history:
                continue
            annual, growth = self._annual_dividends_from_history(
                evidence_from_stock_document(doc),
                since_year=since_year,
                today=today,
            )
            if not annual:
                continue

            # Resolve first year: journal > tracking_since > None
            first_owned_year: int | None = journal_first_years.get(symbol)
            if first_owned_year is None and holding.dividend_tracking_since is not None:
                first_owned_year = holding.dividend_tracking_since.year

            cagr_start = completed_year
            while cagr_start in growth:
                cagr_start -= 1
            comparison = (
                {cagr_start: annual[cagr_start], completed_year: annual[completed_year]}
                if cagr_start < completed_year
                else {}
            )
            results.append(
                SymbolDividendGrowth(
                    symbol=symbol,
                    company=doc.name or symbol,
                    annual_by_year=annual,
                    growth_years=self._consecutive_growth_years(growth, completed_year),
                    cagr_since_start=self._cagr(comparison),
                    latest_annual=annual[max(annual)],
                    shares=holding.shares,
                    first_owned_year=first_owned_year,
                    annual_growth_pct=growth,
                    cagr_start_year=cagr_start if comparison else None,
                )
            )
        return results

    def annual_matrix_dataframe(
        self, symbols: list[SymbolDividendGrowth] | None = None
    ) -> pd.DataFrame:
        items = symbols if symbols is not None else self.build_symbol_growth()
        if not items:
            return pd.DataFrame()

        current_year = date.today().year
        years = sorted({year for item in items for year in item.annual_by_year})
        rows = []
        for item in items:
            row: dict[str, Any] = {"Ticker": item.symbol, "Company": item.company}
            for year in years:
                label = f"{year} YTD" if year == current_year else str(year)
                row[label] = item.annual_by_year.get(year)
            row["Growth years"] = item.growth_years
            row["CAGR %"] = item.cagr_since_start
            row["CAGR period"] = (
                f"{item.cagr_start_year}–{current_year - 1}"
                if item.cagr_start_year is not None
                else None
            )
            rows.append(row)
        return pd.DataFrame(rows)

    def portfolio_cash_by_year(
        self, symbols: list[SymbolDividendGrowth] | None = None
    ) -> pd.DataFrame:
        """Estimate gross dividends using annual market payouts and current shares.

        Skip years before the first known purchase when ownership history is available.
        """
        items = symbols if symbols is not None else self.build_symbol_growth()
        totals: dict[int, float] = defaultdict(float)
        for item in items:
            for year, dps in item.annual_by_year.items():
                if item.first_owned_year is not None and year < item.first_owned_year:
                    continue
                totals[year] += dps * item.shares
        current_year = date.today().year
        return pd.DataFrame(
            [
                {
                    "Year": f"{year} YTD" if year == current_year else str(year),
                    "Est. dividends $": round(value, 2),
                }
                for year, value in sorted(totals.items())
            ]
        )

    def yoy_growth_matrix(self, symbols: list[SymbolDividendGrowth] | None = None) -> pd.DataFrame:
        items = symbols if symbols is not None else self.build_symbol_growth()
        if not items:
            return pd.DataFrame()

        current_year = date.today().year
        rows = []
        for item in items:
            rows.append(
                {
                    "Ticker": item.symbol,
                    **{
                        str(year): item.annual_growth_pct.get(year)
                        for year in sorted(item.annual_by_year)
                        if year < current_year
                    },
                }
            )
        return pd.DataFrame(rows)

    def create_growth_lines_chart(
        self,
        symbols: list[SymbolDividendGrowth] | None = None,
        *,
        max_lines: int = 20,
    ) -> Any:
        if not PLOTLY_AVAILABLE:
            return None
        items = symbols if symbols is not None else self.build_symbol_growth()
        if not items:
            return None

        fig = go.Figure()
        current_year = date.today().year
        for item in items[:max_lines]:
            years = range(min(item.annual_by_year), max(item.annual_by_year) + 1)
            fig.add_trace(
                go.Scatter(
                    x=[f"{year} YTD" if year == current_year else str(year) for year in years],
                    y=[item.annual_by_year.get(year) for year in years],
                    mode="lines+markers",
                    name=item.symbol,
                    hovertemplate=(
                        f"<b>{item.symbol}</b><br>%{{x}}<br>$%{{y:.4f}}/share<extra></extra>"
                    ),
                )
            )
        fig.update_layout(
            title="Observed regular dividends per share",
            yaxis_title="Dividend per Share (USD / year)",
            height=480,
            margin={"t": 60, "b": 60},
            legend=bottom_legend(),
        )
        return style_figure(fig)

    def create_portfolio_cash_chart(self, symbols: list[SymbolDividendGrowth] | None = None) -> Any:
        if not PLOTLY_AVAILABLE:
            return None
        cash_df = self.portfolio_cash_by_year(symbols)
        if cash_df.empty:
            return None

        fig = go.Figure(
            go.Bar(
                x=cash_df["Year"].astype(str),
                y=cash_df["Est. dividends $"],
                marker_color=PALETTE["income"],
                text=[f"${value:,.2f}" for value in cash_df["Est. dividends $"]],
                hovertemplate="%{x}<br>$%{y:,.2f} estimated gross<extra></extra>",
                **outside_bar_text(),
            )
        )
        fig.update_layout(
            title="Regular dividend illustration at current share counts",
            yaxis_title="Illustrative gross USD",
            height=380,
            margin={"t": 60, "b": 40},
        )
        return style_figure(fig)

    def create_yoy_heatmap(self, symbols: list[SymbolDividendGrowth] | None = None) -> Any:
        if not PLOTLY_AVAILABLE:
            return None
        items = symbols if symbols is not None else self.build_symbol_growth()
        if not items:
            return None

        yoy = self.yoy_growth_matrix(items)
        if yoy.empty or not yoy.drop(columns="Ticker").notna().to_numpy().any():
            return None

        years = [column for column in yoy.columns if column != "Ticker"]
        z = []
        for _, row in yoy.iterrows():
            z.append([row[year] if pd.notna(row[year]) else None for year in years])

        fig = go.Figure(
            go.Heatmap(
                z=z,
                x=years,
                y=yoy["Ticker"].tolist(),
                colorscale="RdYlGn",
                zmid=0,
                colorbar={"title": "%", "thickness": 14, "len": 0.8},
                hovertemplate="%{y} %{x}<br>%{z:+.1f}%<extra></extra>",
            )
        )
        fig.update_layout(
            title="Year-over-Year Dividend Growth per Share (%)",
            height=max(480, 18 * len(yoy)),
            margin={"t": 60, "b": 40, "l": 60},
        )
        return style_figure(fig)
