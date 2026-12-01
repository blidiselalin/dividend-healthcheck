"""
EUR/USD conversion using the latest available market rate on or before each date.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable
from contextvars import ContextVar
from datetime import date
from functools import lru_cache

from data_ingestion.deposits_store import MonthlyDeposit

logger = logging.getLogger(__name__)

DEFAULT_EUR_PER_USD = 0.92
EURUSD_YAHOO = "EURUSD=X"
ECB_HISTORY_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist.zip"
_successful_series_day = ""
_successful_series: tuple[tuple[date, float], ...] = ()
_latest_series_day = ""
_latest_series: tuple[tuple[date, float], ...] = ()
_latest_source = "none"
_last_attempt_bucket = -1
_fetch_lock = threading.Lock()
_progress_callback: ContextVar[Callable[[float, str], None] | None] = ContextVar(
    "fx_progress_callback", default=None
)


def _progress(value: float, message: str) -> None:
    callback = _progress_callback.get()
    if callback is not None:
        callback(value, message)


def _rate_on_or_before(series: list[tuple[date, float]], as_of: date) -> float | None:
    """Latest EUR-per-USD rate on or before ``as_of``."""
    if not series:
        return None
    best: float | None = None
    for point_date, rate in series:
        if point_date <= as_of:
            best = rate
        else:
            break
    return best


def _history_frame_to_eur_per_usd(frame: object) -> list[tuple[date, float]]:
    """Convert Yahoo EURUSD=X history (USD per EUR) to EUR per USD."""
    if frame is None or getattr(frame, "empty", True):
        return []
    points: list[tuple[date, float]] = []
    for index, row in frame.iterrows():  # type: ignore[union-attr]
        point_date = index.date() if hasattr(index, "date") else index
        if not isinstance(point_date, date):
            continue
        try:
            usd_per_eur = float(row["Close"])
        except (KeyError, TypeError, ValueError):
            continue
        if not math.isfinite(usd_per_eur) or usd_per_eur <= 0:
            continue
        points.append((point_date, 1.0 / usd_per_eur))
    points.sort(key=lambda item: item[0])
    return points


def _load_ecb_series() -> tuple[tuple[date, float], ...]:
    """ECB quotes USD per EUR; the app stores the reciprocal EUR per USD."""
    import csv
    import io
    import zipfile

    import requests

    try:
        _progress(0.15, "Contacting ECB for EUR/USD history")
        response = requests.get(ECB_HISTORY_URL, timeout=(3, 8))
        response.raise_for_status()
        _progress(0.4, "ECB data downloaded; validating dated rates")
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            info = archive.getinfo("eurofxref-hist.csv")
            if info.file_size > 10_000_000:
                raise ValueError("ECB history is unexpectedly large")
            with archive.open(info) as source:
                reader = csv.DictReader(io.TextIOWrapper(source, encoding="utf-8-sig"))
                points = []
                for row in reader:
                    try:
                        day = date.fromisoformat(row["Date"].strip())
                        usd_per_eur = float(row["USD"])
                    except (KeyError, AttributeError, TypeError, ValueError):
                        continue
                    if math.isfinite(usd_per_eur) and usd_per_eur > 0:
                        points.append((day, 1.0 / usd_per_eur))
        return tuple(sorted(points))
    except (requests.RequestException, OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
        logger.debug("ECB exchange-rate history unavailable: %s", type(exc).__name__)
        return ()


@lru_cache(maxsize=2)
def _load_eur_usd_market_series_cached(
    cache_day: str, retry_bucket: int
) -> tuple[tuple[tuple[date, float], ...], str]:
    del cache_day, retry_bucket
    reference = _load_ecb_series()
    if reference:
        _progress(0.9, f"ECB: validated {len(reference)} daily exchange rates")
        return reference, "ecb"
    _progress(0.5, "ECB unavailable; checking Yahoo Finance")
    try:
        from utils.yfinance_history import YFINANCE_AVAILABLE, fetch_price_history
    except ImportError:
        _progress(0.9, "Yahoo Finance is unavailable")
        return (), "none"

    if not YFINANCE_AVAILABLE:
        _progress(0.9, "Yahoo Finance is unavailable")
        return (), "none"

    try:
        frame = fetch_price_history(EURUSD_YAHOO, years=15)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Could not load EURUSD market history: %s", exc)
        _progress(0.9, "Yahoo Finance could not provide exchange-rate history")
        return (), "none"

    yahoo = tuple(_history_frame_to_eur_per_usd(frame))
    _progress(0.9, f"Yahoo: validated {len(yahoo)} daily exchange rates")
    return yahoo, "yahoo"


def load_eur_usd_market_series() -> list[tuple[date, float]]:
    """Use cached rates in the UI; retrieve missing history in a background job."""
    global _successful_series_day, _successful_series, _latest_series_day, _latest_series
    global _latest_source, _last_attempt_bucket

    day = date.today().isoformat()
    if day == _successful_series_day and _successful_series:
        return list(_successful_series)
    bucket = int(time.time() // 300)
    try:
        from streamlit.runtime.scriptrunner import get_script_run_ctx

        in_ui = get_script_run_ctx(suppress_warning=True) is not None
    except ImportError:
        in_ui = False
    if in_ui:
        if _last_attempt_bucket != bucket or _latest_series_day != day:
            from services.deferred_startup import schedule_fx_history

            schedule_fx_history()
        return list(_latest_series) if _latest_series_day == day else []

    _progress(0.05, "Preparing exchange-rate history")
    if _fetch_lock.locked():
        _progress(0.08, "Waiting for an exchange-rate lookup already in progress")
    with _fetch_lock:
        if day == _successful_series_day and _successful_series:
            return list(_successful_series)
        series, source = _load_eur_usd_market_series_cached(day, bucket)
        _latest_series_day, _latest_series, _latest_source = day, series, source
        _last_attempt_bucket = bucket
        if series and source == "ecb":
            _successful_series_day, _successful_series = day, series
        return list(series)


def cached_fx_history_status() -> tuple[str, int]:
    """Describe the last lookup without triggering a network request."""
    if _latest_series_day != date.today().isoformat():
        return "none", 0
    if not _latest_series:
        return "unavailable", 0
    return _latest_source, len(_latest_series)


def refresh_fx_history(
    progress: Callable[[float, str], None], *, force: bool = False
) -> dict[str, object]:
    """Download FX history off the UI thread and publish actual lookup milestones."""
    global _last_attempt_bucket, _latest_series_day, _latest_series, _latest_source
    if force:
        _load_eur_usd_market_series_cached.cache_clear()
        _last_attempt_bucket = -1
    token = _progress_callback.set(progress)
    try:
        series = load_eur_usd_market_series()
        source, _ = cached_fx_history_status()
        if not series:
            raise RuntimeError(
                "ECB and Yahoo did not provide EUR/USD history. "
                "Check your connection or select Retry exchange rates."
            )
        progress(
            1.0, f"{source.upper()}: {len(series)} rates from {series[0][0]} to {series[-1][0]}"
        )
        return {"source": source, "count": len(series)}
    except Exception:
        _last_attempt_bucket = int(time.time() // 300)
        day = date.today().isoformat()
        if _latest_series_day != day:
            _latest_series, _latest_source = (), "none"
        _latest_series_day = day
        raise
    finally:
        _progress_callback.reset(token)


def deposit_eur_per_usd_on_or_before(
    deposits: list[MonthlyDeposit],
    as_of: date,
) -> float | None:
    """Latest deposit-implied EUR/USD at or before ``as_of``."""
    best: float | None = None
    for deposit in sorted(deposits, key=lambda item: item.period):
        if deposit.period > as_of:
            break
        if deposit.deposit_eur > 0 and deposit.deposit_usd > 0:
            best = deposit.deposit_eur / deposit.deposit_usd
    return best


def eur_per_usd_on_or_before(
    as_of: date,
    *,
    market_series: list[tuple[date, float]] | None = None,
) -> float | None:
    series = market_series if market_series is not None else load_eur_usd_market_series()
    return _rate_on_or_before(series, as_of)


def resolve_eur_per_usd(
    as_of: date,
    deposits: list[MonthlyDeposit] | None = None,
    *,
    market_series: list[tuple[date, float]] | None = None,
    default: float = DEFAULT_EUR_PER_USD,
) -> float:
    """
    EUR per 1 USD for converting USD portfolio marks to EUR.

    Uses the latest market close on or before ``as_of``, then deposit-implied
    rates, then ``default``.
    """
    market = eur_per_usd_on_or_before(as_of, market_series=market_series)
    if market is not None and market > 0:
        return market
    if deposits:
        deposit_rate = deposit_eur_per_usd_on_or_before(deposits, as_of)
        if deposit_rate is not None and deposit_rate > 0:
            return deposit_rate
    return default


def verified_eur_per_usd(
    as_of: date,
    deposits: list[MonthlyDeposit] | None = None,
    *,
    market_series: list[tuple[date, float]] | None = None,
) -> float | None:
    """Return a dated market or broker-implied rate; never invent an FX rate."""
    market = eur_per_usd_on_or_before(as_of, market_series=market_series)
    if market is not None and market > 0:
        return market
    rate = deposit_eur_per_usd_on_or_before(deposits or [], as_of)
    return rate if rate is not None and rate > 0 else None
