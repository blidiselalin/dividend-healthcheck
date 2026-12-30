"""
Refresh latest market prices in the shared market library (PostgreSQL or local Chroma).
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from datetime import date, datetime, timedelta
from functools import lru_cache
from typing import TYPE_CHECKING, Any

import requests

if TYPE_CHECKING:
    from data_ingestion.models import PriceHistory

logger = logging.getLogger(__name__)


def remove_delisted_from_market_library(
    symbols: list[str] | None = None,
) -> dict[str, Any]:
    """Delete delisted / broken-quote symbols from the shared market library."""
    from config import DELISTED_SYMBOLS
    from services.shared_market_db import get_shared_vector_store

    targets = sorted(symbols or DELISTED_SYMBOLS)
    store = get_shared_vector_store()
    removed = store.delete_symbols(targets)
    return {
        "symbols": targets,
        "removed": removed,
        "timestamp": datetime.now().isoformat(),
    }


def _fetch_latest_price(symbol: str) -> float | None:
    """Fetch the latest trade price from Yahoo Finance."""
    from services.live_price import fetch_latest_market_price

    return fetch_latest_market_price(symbol)


def _apply_latest_price(document: Any, price: float) -> None:
    """Update document current price and today's price-history bar."""
    from data_ingestion.models import PriceHistory

    document.current_price = round(price, 4)
    document.last_updated = datetime.now()

    if not document.price_history:
        return

    today = date.today()
    existing = next((point for point in document.price_history if point.date == today), None)
    if existing is not None:
        existing.close = price
        existing.high = max(existing.high, price)
        existing.low = min(existing.low, price)
        return

    document.price_history.append(
        PriceHistory(
            date=today,
            open=price,
            high=price,
            low=price,
            close=price,
            volume=0,
        )
    )
    document.price_history.sort(key=lambda point: point.date, reverse=True)


@lru_cache(maxsize=256)
def _fetch_adjusted_bars(symbol: str, through: date) -> tuple[PriceHistory, ...]:
    """Fetch a comparable window of adjusted daily bars for a held symbol."""
    from data_ingestion.models import PriceHistory
    from utils.json_safe import finite_float
    from utils.yfinance_history import fetch_price_history

    frame = fetch_price_history(symbol, period="3mo", years=None)
    bars = []
    for index, row in frame.iterrows():
        day = index.date()
        close = finite_float(row.get("Close"))
        if day > through or close is None or close <= 0:
            continue
        bars.append(
            PriceHistory(
                date=day,
                open=finite_float(row.get("Open")) or close,
                high=finite_float(row.get("High")) or close,
                low=finite_float(row.get("Low")) or close,
                close=close,
                volume=int(finite_float(row.get("Volume")) or 0),
                adjusted_close=close,
            )
        )
    if not bars:
        raise ValueError("Adjusted price history unavailable")
    return tuple(bars)


def _apply_adjusted_bars(document: Any, bars: tuple[PriceHistory, ...]) -> None:
    """Fill adjusted closes while preserving existing raw price marks."""
    history = {point.date: point for point in document.price_history}
    for bar in bars:
        prior = history.get(bar.date, bar)
        history[bar.date] = replace(prior, adjusted_close=bar.adjusted_close)
    document.price_history = sorted(history.values(), key=lambda point: point.date, reverse=True)


def _portfolio_holding_symbols() -> set[str]:
    """Symbols held by any user (Postgres) plus the current-session portfolio."""
    symbols: set[str] = set()

    try:
        from services.portfolio_context import create_portfolio_context

        for holding in create_portfolio_context().portfolio.list_open_holdings():
            if holding.symbol:
                symbols.add(holding.symbol.upper())
    except Exception as exc:  # noqa: BLE001
        logger.debug("Could not load session portfolio symbols: %s", exc)

    try:
        from db.connection import open_app_db, use_cloud_sql

        if use_cloud_sql():
            with open_app_db() as conn:
                rows = conn.execute(
                    "SELECT DISTINCT symbol FROM holdings WHERE shares > 0"
                ).fetchall()
            for row in rows:
                symbol = row.get("symbol") if isinstance(row, dict) else row[0]
                if symbol:
                    symbols.add(str(symbol).upper())
    except Exception as exc:  # noqa: BLE001
        logger.debug("Could not load cross-user holding symbols: %s", exc)

    return symbols


def _collect_symbols() -> list[str]:
    """Symbols to refresh: portfolio holdings first, then remaining library names."""
    from config import DELISTED_SYMBOLS
    from services.shared_market_db import get_shared_vector_store

    library: set[str] = set()
    try:
        store = get_shared_vector_store()
        for document in store.get_all_documents():
            if document.symbol:
                library.add(document.symbol.upper())
    except ImportError as exc:
        logger.warning("Could not load market library symbols: %s", exc)

    portfolio = _portfolio_holding_symbols()
    delisted = set(DELISTED_SYMBOLS)
    portfolio_ordered = sorted(symbol for symbol in portfolio if symbol not in delisted)
    library_rest = sorted(
        symbol for symbol in library if symbol not in delisted and symbol not in portfolio
    )
    # Portfolio holdings first so live marks stay accurate even if the full
    # library pass is large or partially rate-limited.
    return portfolio_ordered + library_rest


def refresh_market_library_prices(
    symbols: list[str] | None = None,
    *,
    max_workers: int = 8,
) -> dict[str, Any]:
    """
    Pull latest prices and persist them on shared market library documents.

    Returns:
        Stats dict with updated, skipped, errors, and total counts.
    """
    from services.shared_market_db import get_shared_vector_store

    target_symbols = [
        symbol.upper() for symbol in (symbols if symbols is not None else _collect_symbols())
    ]
    portfolio_symbols = _portfolio_holding_symbols()
    stats: dict[str, Any] = {
        "total": len(target_symbols),
        "updated": 0,
        "skipped": 0,
        "errors": 0,
        "portfolio_symbols": len(portfolio_symbols),
        "adjusted_history_updated": 0,
        "timestamp": datetime.now().isoformat(),
    }

    if not target_symbols:
        return stats

    store = get_shared_vector_store()
    documents = {
        document.symbol.upper(): document
        for document in store.get_all_documents()
        if document.symbol
    }

    through = date.today() - timedelta(days=1)
    while through.weekday() >= 5:
        through -= timedelta(days=1)
    history_targets = [
        symbol
        for symbol in sorted(portfolio_symbols.intersection(target_symbols, documents))
        if not any(
            point.date == through and (point.adjusted_close or 0) > 0
            for point in documents[symbol].price_history
        )
    ]

    prices: dict[str, float] = {}
    adjusted: dict[str, tuple[PriceHistory, ...]] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(_fetch_latest_price, symbol): symbol for symbol in target_symbols
        }
        history_futures = {
            executor.submit(_fetch_adjusted_bars, symbol, through): symbol
            for symbol in history_targets
        }
        for future in as_completed(futures):
            symbol = futures[future]
            try:
                price = future.result()
            except requests.exceptions.RequestException:  # noqa: BLE001
                stats["errors"] += 1
                continue
            if price is None or price <= 0:
                stats["skipped"] += 1
                continue
            prices[symbol] = price
        for future in as_completed(history_futures):
            symbol = history_futures[future]
            try:
                adjusted[symbol] = future.result()
            except (ValueError, requests.exceptions.RequestException) as exc:
                logger.debug("Adjusted price history unavailable for %s: %s", symbol, exc)

    modified = []
    for symbol in dict.fromkeys((*prices, *adjusted)):
        document = documents.get(symbol)
        if document is None:
            stats["skipped"] += 1
            continue
        if symbol in prices:
            _apply_latest_price(document, prices[symbol])
            stats["updated"] += 1
        if symbol in adjusted:
            _apply_adjusted_bars(document, adjusted[symbol])
            stats["adjusted_history_updated"] += 1
        modified.append(document)

    if modified:
        store.add_documents(modified)
        logger.info(
            "Updated quotes for %s symbols and adjusted history for %s holdings",
            stats["updated"],
            stats["adjusted_history_updated"],
        )

    return stats
