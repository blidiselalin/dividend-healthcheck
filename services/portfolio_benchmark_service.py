"""
Hypothetical benchmark portfolios from monthly index/ETF share purchases.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from sqlite3 import Error as SQLiteError
from typing import Any

import pandas as pd

from data_ingestion.deposits_store import DepositsStore, MonthlyDeposit
from db.benchmark_store import BenchmarkPriceStore
from services.portfolio_monthly_valuation import month_end
from utils.chart_theme import (
    PALETTE,
    bottom_legend,
    evolution_chart_margins,
    monthly_category_axis,
    outside_bar_text,
    style_figure,
)
from utils.yfinance_compat import YFinanceError

try:
    from psycopg import Error as PostgresError
except ImportError:
    PostgresError = type("PostgresError", (Exception,), {})

logger = logging.getLogger(__name__)

try:
    import plotly.graph_objects as go
    import yfinance as yf

    YFINANCE_AVAILABLE = True
    PLOTLY_AVAILABLE = True
except ImportError:
    YFINANCE_AVAILABLE = False
    PLOTLY_AVAILABLE = False


@dataclass(frozen=True)
class BenchmarkDefinition:
    key: str
    yfinance_symbol: str
    label: str


BENCHMARKS = (
    BenchmarkDefinition("sp500", "^GSPC", "S&P 500"),
    BenchmarkDefinition("schd", "SCHD", "SCHD"),
    BenchmarkDefinition("dji", "^DJI", "Dow Jones"),
    BenchmarkDefinition("nasdaq", "^IXIC", "Nasdaq"),
)

FOCUS_LABELS = {
    "Portfolio": "Portfolio €",
    "S&P 500": "S&P 500 €",
    "SCHD": "SCHD €",
}


def _eur_usd_rate(
    deposit: MonthlyDeposit, *, deposits: list[MonthlyDeposit] | None = None
) -> float:
    from services.fx_rate_service import resolve_eur_per_usd
    from services.portfolio_monthly_valuation import valuation_as_of

    as_of = valuation_as_of(deposit.period)
    return resolve_eur_per_usd(as_of, deposits or [deposit])


class PortfolioBenchmarkService:
    """Value benchmark buy-and-hold paths vs actual portfolio (EUR)."""

    def __init__(self, deposits_store: DepositsStore | None = None) -> None:
        self.store = deposits_store or DepositsStore()

    def _download_close_series(self, symbol: str, start: date, end: date) -> pd.Series[Any]:
        if not YFINANCE_AVAILABLE:
            return pd.Series(dtype=float)
        try:
            frame = yf.download(
                symbol,
                start=start.isoformat(),
                end=end.isoformat(),
                progress=False,
                auto_adjust=True,
            )
        except YFinanceError:
            return pd.Series(dtype=float)
        if frame is None or frame.empty:
            return pd.Series(dtype=float)
        if isinstance(frame.columns, pd.MultiIndex):
            columns = [
                column
                for column in (("Close", symbol), (symbol, "Close"))
                if column in frame.columns
            ]
        else:
            columns = ["Close"] if "Close" in frame.columns else []
        if len(columns) != 1:
            return pd.Series(dtype=float)
        close = frame[columns[0]]
        if not isinstance(close, pd.Series):
            return pd.Series(dtype=float)
        prices = pd.to_numeric(close, errors="coerce")
        return prices[(prices > 0) & (prices < float("inf"))]

    def _load_benchmark_prices(
        self,
        deposits: list[MonthlyDeposit],
        *,
        fetch_remote: bool,
        force: bool = False,
        progress: Callable[[float, str], None] | None = None,
    ) -> tuple[dict[str, dict[date, float]], dict[str, int]]:
        start = min(deposit.period for deposit in deposits)
        last_period = max(deposit.period for deposit in deposits)
        end = min(date.today(), month_end(last_period))
        price_store = BenchmarkPriceStore()
        if fetch_remote:
            try:
                price_store.seed_etf_info_if_empty()
            except (SQLiteError, PostgresError, OSError) as exc:
                logger.debug("ETF metadata seed failed: %s", exc)
        prices: dict[str, dict[date, float]] = {}
        written: dict[str, int] = {}

        for index, benchmark in enumerate(BENCHMARKS):
            symbol = benchmark.yfinance_symbol
            stored = price_store.load_prices(symbol, start, end)
            written[symbol] = 0
            if progress is not None:
                progress(index / len(BENCHMARKS), f"Checking {benchmark.label} price history…")
            if fetch_remote and YFINANCE_AVAILABLE:
                fetch_start = start
                if not force and stored:
                    stored_months = {day.strftime("%Y-%m") for day in stored}
                    historical_gaps = [
                        deposit.period
                        for deposit in deposits
                        if deposit.period <= end and deposit.period_key not in stored_months
                    ]
                    fetch_start = min([max(stored) + timedelta(days=1), *historical_gaps])
                if fetch_start <= end:
                    if progress is not None:
                        progress(index / len(BENCHMARKS), f"Downloading {benchmark.label} prices…")
                    series = self._download_close_series(
                        symbol, fetch_start, end + timedelta(days=1)
                    )
                    downloaded = {
                        ts.date() if isinstance(ts, pd.Timestamp) else ts: float(value)
                        for ts, value in series.items()
                        if value is not None
                    }
                    if downloaded:
                        try:
                            written[symbol] = price_store.upsert_prices(symbol, downloaded)
                        except (SQLiteError, PostgresError, OSError) as exc:
                            logger.warning(
                                "Could not persist benchmark prices for %s: %s", symbol, exc
                            )
                        stored.update(downloaded)
            prices[benchmark.key] = stored
            if progress is not None:
                progress(
                    (index + 1) / len(BENCHMARKS),
                    f"{benchmark.label} • {written[symbol]} prices saved",
                )
        return prices, written

    def _fetch_month_end_prices(
        self, deposits: list[MonthlyDeposit], *, fetch_remote: bool = True
    ) -> dict[str, dict[str, float]]:
        if not deposits:
            return {}
        prices, _ = self._load_benchmark_prices(deposits, fetch_remote=fetch_remote)
        closes_by_month: dict[str, dict[str, float]] = {}
        for key, close_by_date in prices.items():
            for day, close in sorted(close_by_date.items()):
                closes_by_month.setdefault(day.strftime("%Y-%m"), {})[key] = close
        return {
            deposit.period_key: closes_by_month.get(deposit.period_key, {}) for deposit in deposits
        }

    def refresh_benchmark_prices(
        self,
        *,
        force: bool = True,
        progress: Callable[[float, str], None] | None = None,
    ) -> dict[str, int]:
        """Fetch benchmark history and persist each symbol as soon as it returns."""
        if not YFINANCE_AVAILABLE:
            return {}
        deposits = self.store.list_deposits()
        if not deposits:
            return {}

        _, written = self._load_benchmark_prices(
            deposits, fetch_remote=True, force=force, progress=progress
        )
        return written

    def build_comparison_dataframe(
        self,
        deposits: list[MonthlyDeposit] | None = None,
        *,
        portfolio_eur_by_period: dict[str, float] | None = None,
        portfolio_usd_by_period: dict[str, float] | None = None,
        deposit_usd_by_period: dict[str, float | None] | None = None,
        fetch_remote: bool = True,
    ) -> pd.DataFrame:
        """Apply the recorded deposits to each benchmark at the monthly closing price."""
        records = sorted(
            deposits if deposits is not None else self.store.list_deposits(),
            key=lambda deposit: deposit.period,
        )
        if not records:
            return pd.DataFrame()

        resolved_portfolio = portfolio_eur_by_period or {}
        usd_deposits = deposit_usd_by_period or {}
        prices = self._fetch_month_end_prices(records, fetch_remote=fetch_remote)
        cumulative = dict.fromkeys((benchmark.key for benchmark in BENCHMARKS), 0.0)
        incomplete: set[str] = set()
        rows = []

        for deposit in records:
            period = deposit.period_key
            fx = _eur_usd_rate(deposit, deposits=records) if fetch_remote else None
            cash = usd_deposits.get(period, deposit.deposit_usd)
            if cash == 0 and deposit.deposit_eur:
                cash = deposit.deposit_eur / fx if fx else None

            month_prices = prices.get(period, {})
            row = {
                "Year": deposit.period.year,
                "Month": deposit.label,
                "Deposit €": deposit.deposit_eur,
                "Deposit $": cash,
                "Portfolio €": resolved_portfolio.get(
                    period, deposit.portfolio_eur if deposit.portfolio_eur > 0 else None
                ),
            }
            if portfolio_usd_by_period is not None:
                row["Portfolio $"] = portfolio_usd_by_period.get(period)
            for benchmark in BENCHMARKS:
                key = benchmark.key
                price = month_prices.get(key)
                # An unpriced contribution leaves the later share balance unknown.
                if cash is None or (cash != 0 and (price is None or price <= 0)):
                    incomplete.add(key)
                shares = None
                value_usd = None
                if key not in incomplete:
                    if price is not None and price > 0:
                        cumulative[key] += (cash or 0.0) / price
                        if cumulative[key] > 0:
                            value_usd = cumulative[key] * price
                    shares = cumulative[key]
                row[f"{benchmark.label} $"] = round(value_usd, 2) if value_usd is not None else None
                row[f"{benchmark.label} €"] = (
                    round(value_usd * fx, 2) if value_usd is not None and fx else None
                )
                row[f"{benchmark.label} shares"] = round(shares, 4) if shares is not None else None

            rows.append(row)

        return pd.DataFrame(rows)

    def create_comparison_chart(
        self,
        deposits: list[MonthlyDeposit] | None = None,
        *,
        portfolio_eur_by_period: dict[str, float] | None = None,
        portfolio_usd_by_period: dict[str, float] | None = None,
        deposit_usd_by_period: dict[str, float | None] | None = None,
        comparison: pd.DataFrame | None = None,
    ) -> Any:
        if not PLOTLY_AVAILABLE:
            return None
        df = (
            comparison
            if comparison is not None
            else self.build_comparison_dataframe(
                deposits,
                portfolio_eur_by_period=portfolio_eur_by_period,
                portfolio_usd_by_period=portfolio_usd_by_period,
                deposit_usd_by_period=deposit_usd_by_period,
            )
        )
        if df.empty:
            return None

        labels = df["Month"].tolist()
        fig = go.Figure()

        currency = "$" if "Portfolio $" in df.columns else "€"
        portfolio = df[f"Portfolio {currency}"]
        if portfolio.notna().any():
            fig.add_trace(
                go.Scatter(
                    x=labels,
                    y=portfolio,
                    name="Portfolio (actual)",
                    mode="lines+markers",
                    line={"color": "#2e7d32", "width": 3},
                    connectgaps=True,
                    hovertemplate="%{x}<br>" + currency + "%{y:,.0f}<extra></extra>",
                )
            )

        colors = ["#1565c0", "#6a1b9a", "#ef6c00", "#00838f"]
        for benchmark, color in zip(BENCHMARKS, colors, strict=False):
            col = f"{benchmark.label} {currency}"
            if col not in df.columns:
                continue
            series = df[col]
            if series.notna().any():
                fig.add_trace(
                    go.Scatter(
                        x=labels,
                        y=series,
                        name=f"{benchmark.label} (DCA shares)",
                        mode="lines",
                        line={"color": color, "width": 1.8, "dash": "dot"},
                        connectgaps=True,
                        hovertemplate="%{x}<br>" + currency + "%{y:,.0f}<extra></extra>",
                    )
                )

        fig.update_layout(
            title="Portfolio vs All Benchmarks — Same Monthly Deposits",
            yaxis_title=f"Value ({currency})",
            height=480,
            margin=evolution_chart_margins(len(labels), legend_bottom=True),
            legend=bottom_legend(),
            hovermode="x unified",
        )
        fig.update_xaxes(**monthly_category_axis(len(labels)))
        return style_figure(fig)

    def build_yearly_summary(self, comparison_df: pd.DataFrame) -> pd.DataFrame:
        """Per-calendar-year deposits, year-end values and YoY balance changes."""
        if comparison_df.empty or "Year" not in comparison_df.columns:
            return pd.DataFrame()

        years = sorted(comparison_df["Year"].unique())
        rows: list[dict[str, Any]] = []
        currency = "$" if "Portfolio $" in comparison_df else "€"
        columns = {name: f"{name} {currency}" for name in FOCUS_LABELS}
        prior_ends: dict[str, float | None] = dict.fromkeys(columns)

        for year in years:
            year_df = comparison_df[comparison_df["Year"] == year]
            deposits = year_df[f"Deposit {currency}"].sum(min_count=len(year_df))
            ends: dict[str, float | None] = {}
            row: dict[str, Any] = {"Year": int(year), f"Deposits {currency}": round(deposits, 2)}
            for name, col in columns.items():
                if col not in year_df.columns:
                    ends[name] = None
                    continue
                valid = year_df[col].dropna()
                val = valid.iloc[-1] if not valid.empty else None
                ends[name] = float(str(val)) if val is not None else None

            for name, end_val in ends.items():
                row[f"{name} (EOY) {currency}"] = round(end_val, 2) if end_val is not None else None
                prior_val = prior_ends[name]
                if end_val is not None and prior_val is not None and prior_val > 0:
                    row[f"{name} YoY %"] = round((end_val - prior_val) / prior_val * 100, 2)
                else:
                    row[f"{name} YoY %"] = None
                prior_ends[name] = end_val

            rows.append(row)

        return pd.DataFrame(rows)

    def create_focused_comparison_chart(self, comparison_df: pd.DataFrame) -> Any:
        """Portfolio vs S&P 500 vs SCHD over time."""
        if not PLOTLY_AVAILABLE or comparison_df.empty:
            return None

        labels = comparison_df["Month"].tolist()
        currency = "$" if "Portfolio $" in comparison_df else "€"
        fig = go.Figure()
        styles = [
            (f"Portfolio {currency}", "Portfolio", "#2e7d32", "lines+markers", 3, None),
            (f"S&P 500 {currency}", "S&P 500", "#1565c0", "lines", 2.5, "dot"),
            (f"SCHD {currency}", "SCHD", "#6a1b9a", "lines", 2.5, "dash"),
        ]
        for col, name, color, mode, width, dash in styles:
            if col not in comparison_df.columns:
                continue
            series = comparison_df[col]
            if not series.notna().any():
                continue
            fig.add_trace(
                go.Scatter(
                    x=labels,
                    y=series,
                    name=name,
                    mode=mode,
                    line={"color": color, "width": width, "dash": dash},
                    connectgaps=True,
                    hovertemplate="%{x}<br>" + currency + "%{y:,.0f}<extra></extra>",
                )
            )

        fig.update_layout(
            title="Portfolio vs S&P 500 vs SCHD — Monthly Value",
            yaxis_title=f"Value ({currency})",
            height=440,
            margin=evolution_chart_margins(len(labels), legend_bottom=True),
            legend=bottom_legend(),
            hovermode="x unified",
        )
        fig.update_xaxes(**monthly_category_axis(len(labels)))
        return style_figure(fig)

    def create_yearly_end_values_chart(self, yearly_df: pd.DataFrame) -> Any:
        """Grouped bars: year-end portfolio vs benchmarks each year."""
        if not PLOTLY_AVAILABLE or yearly_df.empty:
            return None

        years = yearly_df["Year"].astype(str).tolist()
        currency = "$" if "Deposits $" in yearly_df else "€"
        fig = go.Figure()
        series_specs = [
            (f"Portfolio (EOY) {currency}", "Portfolio", "#2e7d32"),
            (f"S&P 500 (EOY) {currency}", "S&P 500", "#1565c0"),
            (f"SCHD (EOY) {currency}", "SCHD", "#6a1b9a"),
        ]
        for col, name, color in series_specs:
            if col not in yearly_df.columns:
                continue
            fig.add_trace(
                go.Bar(
                    x=years,
                    y=yearly_df[col],
                    name=name,
                    marker_color=color,
                    hovertemplate="%{x}<br>" + currency + "%{y:,.0f}<extra></extra>",
                )
            )

        fig.update_layout(
            title="Year-End Value — Portfolio vs S&P 500 vs SCHD",
            barmode="group",
            yaxis_title=f"Year-End Value ({currency})",
            height=400,
            margin={"t": 60, "b": 40},
            legend=bottom_legend(),
        )
        return style_figure(fig)

    def create_yearly_balance_change_chart(self, yearly_df: pd.DataFrame) -> Any:
        """Year-over-year balance changes for each series, including deposits."""
        if not PLOTLY_AVAILABLE or yearly_df.empty:
            return None

        years = yearly_df["Year"].astype(str).tolist()
        fig = go.Figure()
        return_cols = [
            ("Portfolio YoY %", "Portfolio", "#2e7d32"),
            ("S&P 500 YoY %", "S&P 500", "#1565c0"),
            ("SCHD YoY %", "SCHD", "#6a1b9a"),
        ]
        for col, name, color in return_cols:
            if col not in yearly_df.columns:
                continue
            fig.add_trace(
                go.Bar(
                    x=years,
                    y=yearly_df[col],
                    name=name,
                    marker_color=color,
                    hovertemplate="%{x}<br>%{y:+.1f}%<extra></extra>",
                )
            )

        fig.update_layout(
            title="Annual Balance Change (YoY %) — Portfolio vs S&P 500 vs SCHD",
            barmode="group",
            yaxis_title="Year-over-Year Balance Change (%)",
            height=400,
            margin={"t": 60, "b": 40},
            legend=bottom_legend(),
        )
        return style_figure(fig)

    def create_yearly_distribution_chart(self, yearly_df: pd.DataFrame) -> Any:
        """
        Stacked 100% bars per year: share of combined EOY value
        (Portfolio vs S&P 500 vs SCHD).
        """
        if not PLOTLY_AVAILABLE or yearly_df.empty:
            return None

        years = yearly_df["Year"].astype(str).tolist()
        currency = "$" if "Deposits $" in yearly_df else "€"
        value_cols = [
            (f"Portfolio (EOY) {currency}", "Portfolio", "#2e7d32"),
            (f"S&P 500 (EOY) {currency}", "S&P 500", "#1565c0"),
            (f"SCHD (EOY) {currency}", "SCHD", "#6a1b9a"),
        ]

        totals: list[float | None] = []
        for _, row in yearly_df.iterrows():
            total = sum(
                float(row[col])
                for col, _, _ in value_cols
                if col in yearly_df.columns and pd.notna(row[col]) and row[col] > 0
            )
            totals.append(total if total > 0 else None)

        fig = go.Figure()
        for col, name, color in value_cols:
            if col not in yearly_df.columns:
                continue
            shares: list[float | None] = []
            for index, (_, row) in enumerate(yearly_df.iterrows()):
                val = row[col]
                yearly_total = totals[index]
                if pd.isna(val) or yearly_total is None or yearly_total == 0:
                    shares.append(None)
                else:
                    shares.append(float(val) / yearly_total * 100)
            fig.add_trace(
                go.Bar(
                    x=years,
                    y=shares,
                    name=name,
                    marker_color=color,
                    hovertemplate="%{x}<br>%{y:.1f}%<extra></extra>",
                )
            )

        fig.update_layout(
            title="Annual Value Distribution — Portfolio vs Benchmarks (%)",
            barmode="stack",
            yaxis_title="Share of Combined EOY Value (%)",
            height=400,
            margin={"t": 60, "b": 40},
            legend=bottom_legend(),
        )
        return style_figure(fig)

    def create_yearly_deposits_chart(self, yearly_df: pd.DataFrame) -> Any:
        """Deposits per calendar year."""
        currency = "$" if "Deposits $" in yearly_df else "€"
        column = f"Deposits {currency}"
        if not PLOTLY_AVAILABLE or yearly_df.empty or column not in yearly_df.columns:
            return None

        years = yearly_df["Year"].astype(str).tolist()
        fig = go.Figure(
            go.Bar(
                x=years,
                y=yearly_df[column],
                marker_color=PALETTE["deposit"],
                text=[f"{currency}{value:,.0f}" for value in yearly_df[column]],
                hovertemplate="%{x}<br>" + currency + "%{y:,.0f}<extra></extra>",
                **outside_bar_text(),
            )
        )
        fig.update_layout(
            title="Deposits per Calendar Year",
            yaxis_title=f"Amount Deposited ({currency})",
            height=340,
            margin={"t": 60, "b": 40},
        )
        return style_figure(fig)
