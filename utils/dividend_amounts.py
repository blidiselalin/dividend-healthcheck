"""
Canonical dividend amount and frequency helpers.

Used by portfolio details (annual income) and the monthly dividend calendar
(per-payment cash) so both views stay consistent.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, timedelta
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from data_ingestion.models import DividendRecord, StockDocument
    from models.stock import StockData

FREQUENCY_MONTHLY = 12
FREQUENCY_QUARTERLY = 4
FREQUENCY_SEMI_ANNUAL = 2
FREQUENCY_ANNUAL = 1

MONTHLY_THRESHOLD = 10
QUARTERLY_THRESHOLD = 3.5
SEMI_ANNUAL_THRESHOLD = 1.5


def _unique_payment_records(records: Sequence[DividendRecord]) -> list[DividendRecord]:
    """Drop duplicate market-history rows for the same ex/pay-date event."""
    unique: dict[tuple[date, date], DividendRecord] = {}
    for record in records:
        pay_date = record.payment_date or (record.ex_date + timedelta(days=14))
        key = (record.ex_date, pay_date)
        existing = unique.get(key)
        if existing is None or record.amount < existing.amount:
            unique[key] = record
    return sorted(
        unique.values(),
        key=lambda record: (record.ex_date, record.payment_date or record.ex_date),
    )


def _document_payment_frequency(document: StockDocument | None) -> int | None:
    if not document:
        return None
    return getattr(document, "payment_frequency", None)


def payments_per_year(
    records: Sequence[DividendRecord],
    *,
    stored_frequency: int | None = None,
) -> int:
    """Payments per year from history; prefer detected over stale stored value."""
    if records:
        detected = detect_payment_frequency(records)
        if stored_frequency and stored_frequency in (1, 2, 4, 12):
            if stored_frequency == detected:
                return stored_frequency
            # Stored frequency often wrong (e.g. monthly REITs saved as quarterly).
            if stored_frequency == FREQUENCY_QUARTERLY and detected == FREQUENCY_MONTHLY:
                return detected
            if abs(stored_frequency - detected) <= 1:
                return detected
        return detected
    if stored_frequency in (1, 2, 4, 12):
        return stored_frequency
    return FREQUENCY_QUARTERLY


def detect_payment_frequency(dividend_history: Sequence[DividendRecord]) -> int:
    """
    Detect dividend payment frequency from recent complete calendar years.

    Using only the last few years avoids misclassifying long-run monthly payers
    (e.g. O) as quarterly when older history had fewer entries per year.
    """
    if not dividend_history or len(dividend_history) < 2:
        return FREQUENCY_QUARTERLY

    today = date.today()
    years_count: dict[int, int] = {}
    for div in _unique_payment_records(dividend_history):
        year = div.ex_date.year
        years_count[year] = years_count.get(year, 0) + 1

    if not years_count:
        return FREQUENCY_QUARTERLY

    complete_years = sorted(y for y in years_count if y < today.year)
    if not complete_years:
        complete_years = sorted(years_count)

    recent_years = complete_years[-3:]
    avg_per_year = sum(years_count[y] for y in recent_years) / len(recent_years)

    if avg_per_year >= MONTHLY_THRESHOLD:
        return FREQUENCY_MONTHLY
    if avg_per_year >= QUARTERLY_THRESHOLD:
        return FREQUENCY_QUARTERLY
    if avg_per_year >= SEMI_ANNUAL_THRESHOLD:
        return FREQUENCY_SEMI_ANNUAL
    return FREQUENCY_ANNUAL


def trailing_annual_dividend(
    records: Sequence[DividendRecord],
    *,
    frequency: int | None = None,
) -> float | None:
    """Sum of the last N per-share payments (N = payments per year)."""
    if not records:
        return None
    freq = frequency or detect_payment_frequency(records)
    ordered = _unique_payment_records(records)
    if len(ordered) < freq:
        return None
    window = ordered[-freq:]
    if not window:
        return None
    return round(sum(record.amount for record in window), 4)


def latest_payment_amount(records: Sequence[DividendRecord]) -> float | None:
    if not records:
        return None
    recent = max(records, key=lambda record: record.ex_date)
    return float(recent.amount)


def resolve_annual_dividend_per_share(
    records: Sequence[DividendRecord],
    document: StockDocument | None = None,
    stock: StockData | None = None,
) -> float | None:
    """
    Best estimate of annual dividend per share.

    Prefers trailing payments from history, then document/stock annual fields.
    """
    stored_freq = _document_payment_frequency(document)
    ttm = trailing_annual_dividend(
        records, frequency=payments_per_year(records, stored_frequency=stored_freq)
    )
    candidates: list[float] = []
    if ttm is not None and ttm > 0:
        candidates.append(ttm)

    annual_doc = getattr(document, "annual_dividend", None) if document else None
    if annual_doc and annual_doc > 0:
        candidates.append(float(annual_doc))
    if stock and stock.dividend_rate and stock.dividend_rate > 0:
        candidates.append(float(stock.dividend_rate))
    if stock and stock.dividend_history and stock.dividend_history.current_annual > 0:
        candidates.append(float(stock.dividend_history.current_annual))

    if not candidates:
        return None

    if ttm is not None and ttm > 0:
        for value in candidates[1:]:
            if abs(value - ttm) / ttm <= 0.2:
                return round(ttm, 4)
        return round(ttm, 4)

    return round(max(candidates), 4)


def _canonical_per_payment(
    records: Sequence[DividendRecord],
    document: StockDocument | None = None,
    stock: StockData | None = None,
) -> float | None:
    """Typical per-payment amount without trusting a single outlier row."""
    if not records:
        annual = resolve_annual_dividend_per_share(records, document, stock)
        if annual is None or annual <= 0:
            return None
        freq = payments_per_year(
            records,
            stored_frequency=_document_payment_frequency(document),
        )
        return round(annual / freq, 4)

    ordered = _unique_payment_records(records)
    recent = [float(record.amount) for record in ordered[-12:] if record.amount > 0]
    if recent:
        recent_sorted = sorted(recent)
        median = recent_sorted[len(recent_sorted) // 2]
        annual = resolve_annual_dividend_per_share(records, document, stock)
        freq = payments_per_year(
            records,
            stored_frequency=_document_payment_frequency(document),
        )
        if annual and annual > 0 and median <= annual * 1.05:
            return round(annual / freq, 4)
        return round(median, 4)

    annual = resolve_annual_dividend_per_share(records, document, stock)
    if annual is None or annual <= 0:
        return None
    freq = payments_per_year(
        records,
        stored_frequency=_document_payment_frequency(document),
    )
    return round(annual / freq, 4)


def normalize_payment_amount(
    raw_amount: float,
    records: Sequence[DividendRecord],
    document: StockDocument | None = None,
    stock: StockData | None = None,
) -> float:
    """
    Return a per-payment cash amount.

    Some library rows store an annual total or a special dividend outlier; clamp those
    to the canonical per-payment estimate used elsewhere in the app.
    """
    if raw_amount <= 0:
        return raw_amount

    annual = resolve_annual_dividend_per_share(records, document, stock)
    freq = payments_per_year(
        records,
        stored_frequency=_document_payment_frequency(document),
    )
    if annual and annual > 0 and abs(raw_amount - annual) <= max(annual * 0.05, 0.01):
        return round(annual / freq, 4)

    canonical = _canonical_per_payment(records, document, stock)
    if canonical is None or canonical <= 0:
        return raw_amount

    if raw_amount <= canonical * 2.5:
        return raw_amount

    if annual and annual > 0 and raw_amount <= annual * 1.05:
        return round(annual / freq, 4)

    return canonical


def per_payment_amount(
    records: Sequence[DividendRecord],
    document: StockDocument | None = None,
    stock: StockData | None = None,
) -> float | None:
    """Cash dividend per payment (not annualized)."""
    latest = latest_payment_amount(records)
    if latest is not None and latest > 0:
        return normalize_payment_amount(latest, records, document, stock)

    return _canonical_per_payment(records, document, stock)


def expected_payment_months(
    records: Sequence[DividendRecord],
    *,
    stored_frequency: int | None = None,
) -> set[int]:
    """Calendar months (1-12) that should include a cash dividend payment."""
    freq = payments_per_year(records, stored_frequency=stored_frequency)
    if freq == FREQUENCY_MONTHLY:
        return set(range(1, 13))
    if not records:
        return set()

    recent = _unique_payment_records(records)[-max(freq * 3, 8) :]
    months = {_cash_date(record).month for record in recent}
    return months


def _cash_date(record: DividendRecord) -> date:
    if record.payment_date:
        return record.payment_date
    return record.ex_date + timedelta(days=14)
