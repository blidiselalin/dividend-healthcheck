"""
Build the full portfolio details table from holdings and market data.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from functools import lru_cache
from typing import Any, Callable

import yfinance as yf

from data_ingestion.models import StockDocument
from data_ingestion.portfolio_store import PortfolioHolding, PortfolioStore
from data_ingestion.sp500_universe import yahoo_ticker
from models.stock import StockData
from services.live_price import fetch_latest_market_price, fetch_previous_close
from services.portfolio_analysis_preload import PortfolioAnalysisPreload, preload_portfolio_analysis
from services.scoring import ScoringService
from services.stock_analysis_service import load_portfolio_statistics_stock
from utils.logging_config import get_logger
from utils.yfinance_compat import yahoo_network_errors

logger = get_logger("dividendscope.portfolio")


def _to_naive(dt: datetime) -> datetime:
    """Strip timezone info so we can compare with naive datetime.now()."""
    if dt.tzinfo is not None:
        return dt.replace(tzinfo=None)
    return dt


@dataclass(frozen=True)
class PriceSnapshot:
    """Historical price metrics for a symbol."""

    medium_price_365d: float | None
    price_180d: float | None
    price_365d: float | None
    change_180d_pct: float | None
    change_365d_pct: float | None


@dataclass(frozen=True)
class PortfolioDetailRow:
    """One row in the portfolio details table."""

    company: str
    ticker: str
    market_cap: float | None
    pe_ratio: float | None
    shares: float
    current_price: float | None
    current_value: float | None
    avg_cost_per_share: float
    acquisition_value: float
    profit: float | None
    profit_pct: float | None
    estimated_avg_price: float
    medium_price_365d: float | None
    price_180d: float | None
    price_365d: float | None
    change_180d_pct: float | None
    change_365d_pct: float | None
    weight_pct: float | None
    dividend_yield_pct: float | None
    dividend_per_share: float | None
    annual_income: float | None
    dividend_weight_pct: float | None
    income_weight_pct: float | None
    dividends_paid: float
    growth_years: int | None
    commission: float
    sector: str
    acquisition_share_pct: float | None
    analyst_rating: str
    price_to_fcf: float | None
    computed_dividend: str
    ex_dividend_date: date | None
    dividend_pay_date: date | None
    data_source: str
    dividend_data_status: str | None = None
    dividend_sources: str | None = None
    previous_close: float | None = None
    # True when the cached price is older than PRICE_STALE_MINUTES; a background
    # live-reload job will update it without blocking the first render.
    price_stale: bool = False
    # True when the symbol lacks enough price/dividend history for yield charts.
    history_thin: bool = False

    @property
    def has_dividend_income(self) -> bool:
        """The holding has expected income or has received a dividend."""
        return (self.annual_income or 0) > 0 or self.dividends_paid > 0

    @property
    def dividend_data_warning(self) -> str:
        return (self.dividend_data_status or "") if self.has_dividend_income else ""

    @property
    def yield_history_thin(self) -> bool:
        return self.history_thin and self.has_dividend_income


class PortfolioDetailsService:
    """Merge portfolio holdings with market data for the details page."""

    def __init__(self, store: PortfolioStore | None = None) -> None:
        self.store = store or PortfolioStore(seed=False)

    def build_rows(self) -> list[PortfolioDetailRow]:
        rows, _ = self.build_rows_with_cache()
        return rows

    def build_rows_with_cache(  # noqa: C901
        self,
        *,
        holdings: list[PortfolioHolding] | None = None,
        use_live_prices: bool = False,
        preload_analysis: bool = True,
        progress_callback: Callable[[float, str], None] | None = None,
    ) -> tuple[list[PortfolioDetailRow], PortfolioAnalysisPreload]:
        holdings = holdings if holdings is not None else self.store.list_open_holdings()
        symbols = [holding.symbol for holding in holdings]
        if symbols:
            from data_ingestion.dividend_receipt_store import DividendReceiptStore

            totals = DividendReceiptStore(
                db_path=self.store.db_path
            ).preferred_gross_totals_by_symbol(symbols=set(symbols), posted_cash_only=True)
            holdings = [
                replace(holding, dividends_paid=totals[holding.symbol.upper()])
                if holding.symbol.upper() in totals
                else holding
                for holding in holdings
            ]
        if use_live_prices:
            logger.info(
                "Reloading portfolio market data (%d holdings): %s",
                len(symbols),
                ", ".join(symbols[:12]) + ("…" if len(symbols) > 12 else ""),
            )
        elif not symbols:
            logger.info("Portfolio empty (no holdings in database)")
        documents, dividend_statuses = self._load_documents(
            symbols,
            fetch_remote=use_live_prices,
        )
        stats_cache: dict[str, StockData | None] = {}
        live_prices: dict[str, float | None] = {}
        previous_closes: dict[str, float | None] = {}
        price_cache: dict[str, PriceSnapshot] = {}
        market_cache: dict[str, tuple[float | None, date | None, date | None]] = {}

        with ThreadPoolExecutor(max_workers=8) as executor:
            stats_futures: dict[Any, str] = {
                executor.submit(
                    load_portfolio_statistics_stock,
                    symbol,
                    documents.get(symbol),
                ): symbol
                for symbol in symbols
            }
            price_futures: dict[Any, str] = {}
            previous_close_futures: dict[Any, str] = {}
            if use_live_prices:
                price_futures = {
                    executor.submit(fetch_latest_market_price, symbol): symbol for symbol in symbols
                }
                previous_close_futures = {
                    executor.submit(fetch_previous_close, symbol): symbol for symbol in symbols
                }
            for completed, future in enumerate(as_completed(stats_futures), start=1):
                symbol = stats_futures[future]
                try:
                    stats_cache[symbol] = future.result()
                except Exception:  # noqa: BLE001
                    stats_cache[symbol] = None
                if progress_callback:
                    upper = 0.3 if use_live_prices else 0.8
                    base = 0.1 if use_live_prices else 0.2
                    progress_callback(
                        base + (upper - base) * completed / len(symbols),
                        f"Processed statistics {symbol} ({completed}/{len(symbols)})",
                    )
            if use_live_prices:
                for completed, future in enumerate(as_completed(price_futures), start=1):
                    symbol = price_futures[future]
                    try:
                        live_prices[symbol] = future.result()
                    except Exception:  # noqa: BLE001
                        live_prices[symbol] = None
                    if progress_callback:
                        action = (
                            "Fetched price"
                            if live_prices[symbol] is not None
                            else "Price unavailable for"
                        )
                        progress_callback(
                            0.3 + 0.35 * completed / len(symbols),
                            f"{action} {symbol} ({completed}/{len(symbols)})",
                        )
                for completed, future in enumerate(as_completed(previous_close_futures), start=1):
                    symbol = previous_close_futures[future]
                    try:
                        previous_closes[symbol] = future.result()
                    except Exception:  # noqa: BLE001
                        previous_closes[symbol] = None
                    if progress_callback:
                        progress_callback(
                            0.65 + 0.15 * completed / len(symbols),
                            f"Checked previous close {symbol} ({completed}/{len(symbols)})",
                        )
                # Never drop a holding from totals when Yahoo is briefly unavailable —
                # fall back to library/snapshot so MTM stays comparable to Yahoo.
                for symbol in symbols:
                    if live_prices.get(symbol) is not None:
                        continue
                    document = documents.get(symbol)
                    stats = stats_cache.get(symbol)
                    if document is not None and document.current_price is not None:
                        live_prices[symbol] = float(document.current_price)
                    elif stats is not None and stats.price is not None:
                        live_prices[symbol] = float(stats.price)

        if not use_live_prices:
            for symbol in symbols:
                document = documents.get(symbol)
                stats = stats_cache.get(symbol)
                price = None
                if document and document.current_price is not None:
                    price = float(document.current_price)
                elif stats and stats.price is not None:
                    price = float(stats.price)
                live_prices[symbol] = price
                previous_closes[symbol] = None

        # Determine which cached prices are stale and which symbols lack history.
        from config import PRICE_STALE_MINUTES
        from utils.stock_document_history import history_is_thin

        stale_threshold = timedelta(minutes=PRICE_STALE_MINUTES)
        now = datetime.now()
        price_stale_set: set[str] = set()
        history_thin_set: set[str] = set()
        if not use_live_prices:
            for symbol in symbols:
                document = documents.get(symbol)
                if document is not None:
                    last_updated = getattr(document, "last_updated", None)
                    if (
                        last_updated is None
                        or not isinstance(last_updated, datetime)
                        or (now - _to_naive(last_updated)) > stale_threshold
                    ):
                        price_stale_set.add(symbol)
                    if history_is_thin(document):
                        history_thin_set.add(symbol)
                else:
                    price_stale_set.add(symbol)

        self._fill_previous_closes_from_history(symbols, documents, previous_closes)

        for symbol in symbols:
            document = documents.get(symbol)
            price_cache[symbol] = self._get_price_snapshot(
                symbol,
                live_prices.get(symbol),
                document,
                fetch_remote=use_live_prices,
            )
            market_cache[symbol] = self._get_market_extras(
                symbol,
                stats_cache.get(symbol),
                document,
                fetch_remote=use_live_prices,
            )

        total_value = sum(
            (live_prices[h.symbol] or 0.0) * h.shares
            for h in holdings
            if live_prices.get(h.symbol) is not None
        )
        total_acquisition = sum(h.acquisition_value for h in holdings)
        total_income = sum(
            income
            for h in holdings
            for income in [
                self._annual_income(
                    h,
                    stats_cache.get(h.symbol),
                    documents.get(h.symbol),
                )
            ]
            if income is not None
        )

        rows: list[PortfolioDetailRow] = []
        resolved_stock_cache: dict[str, StockData] = {}
        for holding in holdings:
            stats = stats_cache.get(holding.symbol)
            live_price = live_prices.get(holding.symbol)
            if stats is not None:
                if live_price is not None:
                    stats.price = live_price
                document = documents.get(holding.symbol)
                if document is not None and not getattr(stats, "_yield_source", None):
                    from utils.stock_history_enrichment import enrich_stock_data_from_history

                    stats, yield_source = enrich_stock_data_from_history(stats, document)
                    stats._yield_source = yield_source  # type: ignore[attr-defined]
                resolved_stock_cache[holding.symbol] = stats
            prices = price_cache[holding.symbol]
            pfcf, pay_date, ex_date_override = market_cache[holding.symbol]
            status = dividend_statuses.get(holding.symbol)
            rows.append(
                self._build_row(
                    holding=holding,
                    stats=stats,
                    document=documents.get(holding.symbol),
                    live_price=live_price,
                    prices=prices,
                    total_value=total_value,
                    total_acquisition=total_acquisition,
                    total_income=total_income,
                    price_to_fcf=pfcf,
                    dividend_pay_date=pay_date,
                    ex_dividend_date=ex_date_override,
                    has_db_stats=holding.symbol in documents,
                    use_live_prices=use_live_prices,
                    previous_close=previous_closes.get(holding.symbol),
                    price_stale=holding.symbol in price_stale_set,
                    history_thin=holding.symbol in history_thin_set,
                    dividend_status=status,
                )
            )

        if preload_analysis:
            preload = preload_portfolio_analysis(
                symbols,
                resolved_stock_cache,
                documents,
                dividend_statuses=dividend_statuses,
                **(
                    {
                        "progress_callback": lambda value, message: progress_callback(
                            0.8 + value * 0.14, message
                        )
                    }
                    if progress_callback
                    else {}
                ),
            )
        else:
            preload = PortfolioAnalysisPreload(
                stock_data=dict(resolved_stock_cache),
                yield_channels={},
                vector_docs=dict(documents),
                dividend_statuses=dict(dividend_statuses),
            )

        # Pass 2 (deferred): if any prices are stale, kick off a background
        # live-reload job so the UI updates without blocking the first render.
        if not use_live_prices and price_stale_set:
            self._schedule_deferred_live_reload(list(price_stale_set))

        from services.portfolio_open_holdings import filter_open_portfolio_rows

        allowed_symbols = {holding.symbol for holding in holdings if holding.shares > 0}
        rows = filter_open_portfolio_rows(rows, allowed_symbols=allowed_symbols)
        active_symbols = {row.ticker for row in rows}
        preload = preload.for_symbols(active_symbols)

        return rows, preload

    def _load_documents(
        self,
        symbols: list[str],
        *,
        fetch_remote: bool = False,
    ) -> tuple[dict[str, StockDocument | None], dict[str, Any]]:
        from services.portfolio_dividend_resolve import load_resolved_portfolio_documents

        docs, statuses = load_resolved_portfolio_documents(
            symbols,
            fetch_remote=fetch_remote,
        )
        return docs, statuses

    @staticmethod
    def _schedule_deferred_live_reload(stale_symbols: list[str]) -> None:
        """Mark stale quotes for a lightweight background refresh (non-blocking)."""
        if not stale_symbols:
            return
        try:
            import streamlit as st

            from services.background_task_prefs import auto_background_tasks_enabled

            if not auto_background_tasks_enabled():
                return

            if st.session_state.get("portfolio_fast_loaded"):
                st.session_state["_stale_prices_pending"] = True
                logger.debug(
                    "Deferred price refresh queued for %d stale symbols (after fast load)",
                    len(stale_symbols),
                )
                return

            from services.deferred_startup import schedule_stale_price_refresh_if_needed

            st.session_state["_stale_prices_pending"] = True
            schedule_stale_price_refresh_if_needed()
        except (ImportError, AttributeError) as exc:
            logger.debug("Could not schedule deferred live reload: %s", exc)

    @staticmethod
    def _previous_close_from_history(
        price_history: list[Any] | None,
        *,
        as_of: date | None = None,
    ) -> float | None:
        """Prior session close from stored daily bars (day-change without a live quote)."""
        if not price_history:
            return None

        today = as_of or date.today()
        bars = sorted(
            (point for point in price_history if point.close is not None and point.close > 0),
            key=lambda point: point.date,
        )
        if not bars:
            return None
        if bars[-1].date >= today:
            if len(bars) >= 2:
                return float(bars[-2].close)
            return None
        return float(bars[-1].close)

    def _fill_previous_closes_from_history(
        self,
        symbols: list[str],
        documents: dict[str, StockDocument],
        previous_closes: dict[str, float | None],
    ) -> None:
        for symbol in symbols:
            if previous_closes.get(symbol) is not None:
                continue
            document = documents.get(symbol)
            if document is None:
                continue
            prior = self._previous_close_from_history(document.price_history)
            if prior is not None:
                previous_closes[symbol] = prior

    def enrich_rows_previous_close(
        self,
        rows: list[PortfolioDetailRow],
    ) -> list[PortfolioDetailRow]:
        """Fill missing previous_close from stored price history (cached sessions)."""
        missing = [row.ticker for row in rows if row.previous_close is None]
        if not missing:
            return rows
        documents, _statuses = self._load_documents(missing)
        enriched: list[PortfolioDetailRow] = []
        for row in rows:
            if row.previous_close is not None:
                enriched.append(row)
                continue
            document = documents.get(row.ticker)
            prior = self._previous_close_from_history(document.price_history if document else None)
            if prior is None:
                enriched.append(row)
            else:
                enriched.append(replace(row, previous_close=prior))
        return enriched

    def _build_row(
        self,
        holding: PortfolioHolding,
        stats: StockData | None,
        document: StockDocument | None,
        live_price: float | None,
        prices: PriceSnapshot,
        total_value: float,
        total_acquisition: float,
        total_income: float,
        price_to_fcf: float | None,
        dividend_pay_date: date | None,
        ex_dividend_date: date | None,
        has_db_stats: bool,
        *,
        use_live_prices: bool = False,
        previous_close: float | None = None,
        price_stale: bool = False,
        history_thin: bool = False,
        dividend_status: Any | None = None,
    ) -> PortfolioDetailRow:
        current_price = live_price
        current_value = current_price * holding.shares if current_price is not None else None
        profit = current_value - holding.acquisition_value if current_value is not None else None
        profit_pct = (
            (profit / holding.acquisition_value) * 100
            if profit is not None and holding.acquisition_value
            else None
        )
        annual_income = self._annual_income(holding, stats, document)
        dividend_per_share = self._dividend_per_share(stats, document)
        dividend_yield = stats.dividend_yield_pct if stats else None
        weight_pct = (
            (current_value / total_value) * 100
            if current_value is not None and total_value
            else None
        )
        dividend_weight_pct = (
            (annual_income / total_income) * 100
            if annual_income is not None and total_income
            else None
        )
        acquisition_share_pct = (
            (holding.acquisition_value / total_acquisition) * 100 if total_acquisition else None
        )
        growth_years = (
            stats.dividend_history.consecutive_years if stats and stats.dividend_history else None
        )
        ex_date = ex_dividend_date
        if ex_date is None and stats and stats.dividend_history:
            ex_date = stats.dividend_history.ex_dividend_date

        score = ScoringService.calculate_score(stats) if stats else 0
        analyst_rating = self._format_analyst_rating(stats, score)
        computed_dividend = self._format_computed_dividend(
            dividend_per_share,
            dividend_yield,
            dividend_status=dividend_status,
        )
        price_label = "live market price" if use_live_prices else "cached price (analysed stocks)"
        if has_db_stats:
            data_source = f"{price_label}; statistics from analysed stocks"
        elif stats and stats.data_sources:
            data_source = f"{price_label}; statistics from {', '.join(stats.data_sources)}"
        else:
            data_source = f"{price_label}; statistics from public api"

        return PortfolioDetailRow(
            company=stats.name if stats and stats.name else holding.symbol,
            ticker=holding.symbol,
            market_cap=stats.market_cap if stats else None,
            pe_ratio=stats.trailing_pe if stats else None,
            shares=holding.shares,
            current_price=current_price,
            current_value=current_value,
            avg_cost_per_share=holding.avg_cost_per_share,
            acquisition_value=holding.acquisition_value,
            profit=profit,
            profit_pct=profit_pct,
            estimated_avg_price=holding.estimated_avg_price,
            medium_price_365d=prices.medium_price_365d,
            price_180d=prices.price_180d,
            price_365d=prices.price_365d,
            change_180d_pct=prices.change_180d_pct,
            change_365d_pct=prices.change_365d_pct,
            weight_pct=weight_pct,
            dividend_yield_pct=dividend_yield,
            dividend_per_share=dividend_per_share,
            annual_income=annual_income,
            dividend_weight_pct=dividend_weight_pct,
            income_weight_pct=dividend_weight_pct,
            dividends_paid=holding.dividends_paid,
            growth_years=growth_years,
            commission=holding.commission,
            sector=stats.sector if stats and stats.sector else "Unknown",
            acquisition_share_pct=acquisition_share_pct,
            analyst_rating=analyst_rating,
            price_to_fcf=price_to_fcf,
            computed_dividend=computed_dividend,
            ex_dividend_date=ex_date,
            dividend_pay_date=dividend_pay_date,
            data_source=data_source,
            dividend_data_status=(
                dividend_status.missing_message
                if dividend_status and getattr(dividend_status, "missing_message", None)
                else None
            ),
            dividend_sources=(
                dividend_status.sources_summary
                if dividend_status and getattr(dividend_status, "sources_summary", None)
                else None
            ),
            previous_close=previous_close,
            price_stale=price_stale,
            history_thin=history_thin,
        )

    @staticmethod
    def _annual_income(
        holding: PortfolioHolding,
        stock: StockData | None,
        document: StockDocument | None = None,
    ) -> float | None:
        dividend_per_share = PortfolioDetailsService._dividend_per_share(stock, document)
        if dividend_per_share is None:
            return None
        return dividend_per_share * holding.shares

    @staticmethod
    def _dividend_per_share(
        stock: StockData | None,
        document: StockDocument | None = None,
    ) -> float | None:
        from utils.dividend_amounts import resolve_annual_dividend_per_share

        records = document.dividend_history if document and document.dividend_history else []
        return resolve_annual_dividend_per_share(records, document, stock)

    @staticmethod
    def _format_computed_dividend(
        dividend_per_share: float | None,
        dividend_yield_pct: float | None,
        *,
        dividend_status: Any | None = None,
    ) -> str:
        if dividend_per_share is None and dividend_yield_pct is None:
            if dividend_status and getattr(dividend_status, "missing_message", None):
                return "Not found"
            return "N/A"
        if dividend_per_share is None:
            return f"N/A ({dividend_yield_pct:.2f}%)"
        if dividend_yield_pct is None:
            return f"{dividend_per_share:.2f}"
        return f"{dividend_per_share:.2f} ({dividend_yield_pct:.2f}%)"

    @staticmethod
    def _format_analyst_rating(stock: StockData | None, score: int) -> str:
        if stock and stock.analyst_rating:
            rating = stock.analyst_rating.strip().upper()
            if rating in {"BUY", "STRONG_BUY", "STRONG BUY"}:
                return "BUY"
            if rating in {"SELL", "STRONG_SELL", "STRONG SELL"}:
                return "AVOID"
            if rating in {"HOLD", "NEUTRAL"}:
                return "HOLD/WATCH" if score >= 50 else "WEAK HOLD"
            return rating.replace("_", " ")

        recommendation = ScoringService.get_recommendation(score).label
        mapping = {
            "STRONG BUY": "BUY",
            "BUY": "BUY",
            "ACCUMULATE": "CONSIDER",
            "HOLD": "HOLD/WATCH" if score >= 50 else "WEAK HOLD",
            "AVOID": "AVOID",
        }
        return mapping.get(recommendation, recommendation)

    def _get_price_snapshot(
        self,
        symbol: str,
        live_price: float | None,
        document: StockDocument | None,
        *,
        fetch_remote: bool,
    ) -> PriceSnapshot:
        if document and document.price_history:
            snapshot = self._price_snapshot_from_history(
                document.price_history,
                live_price,
            )
            if snapshot is not None:
                return snapshot

        if fetch_remote:
            return self._fetch_price_snapshot(symbol)
        return PriceSnapshot(None, None, None, None, None)

    @staticmethod
    def _price_snapshot_from_history(
        price_history: list[Any],
        current_price: float | None,
    ) -> PriceSnapshot | None:
        if not price_history:
            return None

        closes = sorted(price_history, key=lambda point: point.date)
        if not closes:
            return None

        latest = closes[-1]
        current = current_price if current_price is not None else latest.close
        today = latest.date
        close_values = [point.close for point in closes if point.close is not None]
        if not close_values:
            return None

        medium_365 = PortfolioDetailsService._mean_close_from_points(closes, today, 365)
        price_180 = PortfolioDetailsService._close_on_or_before_points(
            closes, today - timedelta(days=180)
        )
        price_365 = PortfolioDetailsService._close_on_or_before_points(
            closes, today - timedelta(days=365)
        )

        return PriceSnapshot(
            medium_price_365d=medium_365,
            price_180d=price_180,
            price_365d=price_365,
            change_180d_pct=PortfolioDetailsService._pct_change(current, price_180),
            change_365d_pct=PortfolioDetailsService._pct_change(current, price_365),
        )

    @staticmethod
    @lru_cache(maxsize=128)
    def _fetch_price_snapshot(symbol: str) -> PriceSnapshot:
        try:
            history = yf.Ticker(yahoo_ticker(symbol)).history(period="2y", auto_adjust=True)
        except yahoo_network_errors():  # noqa: BLE001
            return PriceSnapshot(None, None, None, None, None)

        if history is None or history.empty or "Close" not in history.columns:
            return PriceSnapshot(None, None, None, None, None)

        closes = history["Close"].dropna()
        if closes.empty:
            return PriceSnapshot(None, None, None, None, None)

        current_price = float(closes.iloc[-1])
        today = closes.index[-1].date()
        medium_365 = PortfolioDetailsService._mean_close(closes, today, 365)
        price_180 = PortfolioDetailsService._close_on_or_before(closes, today - timedelta(days=180))
        price_365 = PortfolioDetailsService._close_on_or_before(closes, today - timedelta(days=365))

        return PriceSnapshot(
            medium_price_365d=medium_365,
            price_180d=price_180,
            price_365d=price_365,
            change_180d_pct=PortfolioDetailsService._pct_change(current_price, price_180),
            change_365d_pct=PortfolioDetailsService._pct_change(current_price, price_365),
        )

    def _get_market_extras(
        self,
        symbol: str,
        stats: StockData | None,
        document: StockDocument | None,
        *,
        fetch_remote: bool = True,
    ) -> tuple[float | None, date | None, date | None]:
        pay_date = None
        ex_date = None
        if document and document.dividend_history:
            latest = max(document.dividend_history, key=lambda record: record.ex_date)
            pay_date = latest.payment_date
            ex_date = latest.ex_date
        if stats and stats.dividend_history and stats.dividend_history.ex_dividend_date:
            ex_date = stats.dividend_history.ex_dividend_date

        price_to_fcf = None
        if fetch_remote and (pay_date is None or ex_date is None):
            fetched_pfcf, fetched_pay, fetched_ex = self._fetch_market_extras(symbol, ex_date)
            return fetched_pfcf, pay_date or fetched_pay, ex_date or fetched_ex

        return price_to_fcf, pay_date, ex_date

    @staticmethod
    @lru_cache(maxsize=128)
    def _fetch_market_extras(
        symbol: str,
        ex_date: date | None,
    ) -> tuple[float | None, date | None, date | None]:
        try:
            info = yf.Ticker(yahoo_ticker(symbol)).info or {}
        except yahoo_network_errors():  # noqa: BLE001
            return None, ex_date, ex_date

        price_to_fcf = info.get("priceToFreeCashFlows")
        if price_to_fcf is None:
            market_cap = info.get("marketCap")
            free_cashflow = info.get("freeCashflow")
            if market_cap and free_cashflow:
                price_to_fcf = market_cap / free_cashflow

        pay_date = PortfolioDetailsService._parse_timestamp(info.get("dividendDate"))
        fetched_ex = PortfolioDetailsService._parse_timestamp(info.get("exDividendDate"))
        return price_to_fcf, pay_date, ex_date or fetched_ex

    @staticmethod
    def _mean_close_from_points(
        points: list[Any], end_date: date, window_days: int
    ) -> float | None:
        start_date = end_date - timedelta(days=window_days)
        window = [point.close for point in points if start_date <= point.date <= end_date]
        if not window:
            return None
        return float(sum(window) / len(window))

    @staticmethod
    def _close_on_or_before_points(points: list[Any], target_date: date) -> float | None:
        eligible = [point for point in points if point.date <= target_date]
        if not eligible:
            return None
        return float(eligible[-1].close)

    @staticmethod
    def _mean_close(closes: Any, end_date: date, window_days: int) -> float | None:
        start_date = end_date - timedelta(days=window_days)
        window = closes[closes.index.date >= start_date]
        if window.empty:
            return None
        return float(window.mean())

    @staticmethod
    def _close_on_or_before(closes: Any, target_date: date) -> float | None:
        eligible = closes[closes.index.date <= target_date]
        if eligible.empty:
            return None
        return float(eligible.iloc[-1])

    @staticmethod
    def _pct_change(current: float, prior: float | None) -> float | None:
        if prior is None or prior == 0:
            return None
        return ((current / prior) - 1) * 100

    @staticmethod
    def _parse_timestamp(value: Any) -> date | None:
        if value in (None, 0, "0"):
            return None
        try:
            return datetime.fromtimestamp(value).date()
        except (TypeError, ValueError, OSError):
            return None
