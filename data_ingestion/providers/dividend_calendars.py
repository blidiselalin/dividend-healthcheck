"""Optional, read-only dividend calendars with a shared cache and request limits."""

from __future__ import annotations

import logging
import os
import re
from collections import OrderedDict, defaultdict, deque
from dataclasses import dataclass
from datetime import date
from math import isfinite
from threading import Lock
from time import monotonic
from typing import Any

import requests

from db.parsing import parse_optional_date

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DividendAnnouncement:
    ex_date: date
    payment_date: date
    amount: float
    declaration_date: date | None = None
    adjusted_amount: float | None = None
    frequency: str | None = None


@dataclass(frozen=True)
class _Feed:
    name: str
    key_env: str
    limit: int
    window_seconds: int


_MASSIVE = _Feed("Massive", "MASSIVE_API_KEY", 5, 60)
_ALPHA_VANTAGE = _Feed("Alpha Vantage", "ALPHA_VANTAGE_API_KEY", 25, 86_400)
_FEEDS = (_MASSIVE, _ALPHA_VANTAGE)
MARKET_DIVIDEND_SOURCES = tuple(feed.name for feed in _FEEDS)
_CACHE_SECONDS = 48 * 3600
_MAX_CACHE_ENTRIES = 1024
_US_TICKER = re.compile(r"[A-Z]{1,6}(?:-[A-Z])?")
_LOCK = Lock()
_CACHE: OrderedDict[tuple[str, str], tuple[float, tuple[DividendAnnouncement, ...]]] = OrderedDict()
_REQUEST_TIMES: dict[str, deque[float]] = defaultdict(deque)
_IN_FLIGHT: set[tuple[str, str]] = set()


def configured_dividend_sources(symbol: str) -> tuple[str, ...]:
    if _US_TICKER.fullmatch(symbol.strip().upper()) is None:
        return ()
    return tuple(feed.name for feed in _FEEDS if os.getenv(feed.key_env, "").strip())


def _date(value: Any) -> date | None:
    try:
        return parse_optional_date(value)
    except (TypeError, ValueError):
        return None


def _positive_amount(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if isfinite(number) and number > 0 else None


def _announcement(row: dict[str, Any], *, massive: bool) -> DividendAnnouncement | None:
    ex_date = _date(row.get("ex_dividend_date"))
    pay_date = _date(row.get("pay_date" if massive else "payment_date"))
    amount = _positive_amount(row.get("cash_amount" if massive else "amount"))
    if ex_date is None or pay_date is None or amount is None or pay_date < ex_date:
        return None
    if massive and str(row.get("currency") or "").upper() != "USD":
        return None

    frequency = None
    reported_frequency = row.get("frequency")
    if massive:
        if row.get("distribution_type") in ("special", "supplemental", "irregular"):
            frequency = "special"
        elif isinstance(reported_frequency, int):
            frequency = {
                0: "special",
                1: "annual",
                2: "semi-annual",
                4: "quarterly",
                12: "monthly",
            }.get(reported_frequency)
    return DividendAnnouncement(
        ex_date,
        pay_date,
        amount,
        declaration_date=_date(row.get("declaration_date")),
        adjusted_amount=_positive_amount(row.get("split_adjusted_cash_amount"))
        if massive
        else None,
        frequency=frequency,
    )


def _fetch(feed: _Feed, symbol: str, api_key: str) -> tuple[DividendAnnouncement, ...] | None:
    massive = feed == _MASSIVE
    ticker = symbol.replace("-", ".") if massive else symbol
    try:
        if massive:
            response = requests.get(
                "https://api.massive.com/stocks/v1/dividends",
                params={"ticker": ticker, "sort": "ex_dividend_date.desc", "limit": 500},
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=8,
                allow_redirects=False,
            )
        else:
            response = requests.get(
                "https://www.alphavantage.co/query",
                params={"function": "DIVIDENDS", "symbol": ticker, "apikey": api_key},
                timeout=8,
                allow_redirects=False,
            )
        if response.status_code != 200:
            logger.debug("%s dividend calendar returned HTTP %s", feed.name, response.status_code)
            return None
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        logger.debug("%s dividend calendar unavailable (%s)", feed.name, type(exc).__name__)
        return None

    if not isinstance(payload, dict) or payload.get("status") in ("ERROR", "NOT_AUTHORIZED"):
        return None
    if not massive and payload.get("symbol") != ticker:
        return None
    rows = payload.get("results" if massive else "data")
    if not isinstance(rows, list):
        return None
    return tuple(
        announcement
        for row in rows
        if isinstance(row, dict)
        and (not massive or row.get("ticker") == ticker)
        and (announcement := _announcement(row, massive=massive)) is not None
    )


def _calendar(
    feed: _Feed, symbol: str, api_key: str, fetch_remote: bool
) -> tuple[DividendAnnouncement, ...]:
    key = (feed.name, symbol)
    with _LOCK:
        now = monotonic()
        cached = _CACHE.get(key)
        if cached is not None and cached[0] > now:
            _CACHE.move_to_end(key)
            return cached[1]
        if not fetch_remote or key in _IN_FLIGHT:
            return ()
        requests_made = _REQUEST_TIMES[feed.name]
        while requests_made and requests_made[0] <= now - feed.window_seconds:
            requests_made.popleft()
        if len(requests_made) >= feed.limit:
            return ()
        requests_made.append(now)
        _IN_FLIGHT.add(key)

    try:
        entries = _fetch(feed, symbol, api_key)
        if entries is None:
            return ()
        with _LOCK:
            _CACHE[key] = (monotonic() + _CACHE_SECONDS, entries)
            _CACHE.move_to_end(key)
            if len(_CACHE) > _MAX_CACHE_ENTRIES:
                _CACHE.popitem(last=False)
        return entries
    finally:
        with _LOCK:
            _IN_FLIGHT.discard(key)


def dividend_calendars(
    symbol: str, *, fetch_remote: bool = False
) -> dict[str, tuple[DividendAnnouncement, ...]]:
    """Load reported cash dates for US-listed symbols from configured feeds."""
    symbol = symbol.strip().upper()
    if _US_TICKER.fullmatch(symbol) is None:
        return {}
    return {
        feed.name: entries
        for feed in _FEEDS
        if (key := os.getenv(feed.key_env, "").strip())
        and (entries := _calendar(feed, symbol, key, fetch_remote))
    }
