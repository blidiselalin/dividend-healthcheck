"""
Monthly dividend cash-flow projection for portfolio holdings.
"""

from __future__ import annotations

import calendar
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from statistics import median
from typing import TYPE_CHECKING, Any

from data_ingestion.models import DividendRecord
from utils.chart_theme import outside_bar_text, style_figure
from utils.dividend_amounts import (
    expected_payment_months,
    normalize_payment_amount,
    payments_per_year,
    per_payment_amount,
)

if TYPE_CHECKING:
    from data_ingestion.dividend_receipt_store import DividendReceipt, DividendReceiptStore
    from data_ingestion.models import StockDocument
    from data_ingestion.portfolio_store import PortfolioHolding
    from models.stock import StockData


@dataclass(frozen=True)
class HoldingMonthDividend:
    """Expected dividend cash for one holding in a calendar month."""

    symbol: str
    company: str
    shares: float
    expected_cash: float
    per_share: float
    payment_date: date | None
    ex_date: date | None
    status: str  # received | estimated | scheduled | projected


@dataclass
class MonthDividendExposure:
    """Aggregated dividend exposure for a single calendar month."""

    month_start: date
    label: str
    total_cash: float
    holdings: list[HoldingMonthDividend] = field(default_factory=list)
    posted_net_cash: float | None = None

    @property
    def payer_count(self) -> int:
        return len({item.symbol.strip().upper() for item in self.holdings})

    @property
    def payment_count(self) -> int:
        return len(self.holdings)

    @property
    def received_cash(self) -> float:
        """Cash from posted receipt rows for this month."""
        return round(
            sum(item.expected_cash for item in self.holdings if item.status == "received"),
            2,
        )

    @property
    def received_payer_count(self) -> int:
        return len(
            {item.symbol.strip().upper() for item in self.holdings if item.status == "received"}
        )

    @property
    def estimated_paid_cash(self) -> float:
        """Market-history estimate for payment dates that have passed."""
        return round(
            sum(item.expected_cash for item in self.holdings if item.status == "estimated"),
            2,
        )

    @property
    def estimated_paid_payer_count(self) -> int:
        return len(
            {item.symbol.strip().upper() for item in self.holdings if item.status == "estimated"}
        )

    @property
    def scheduled_cash(self) -> float:
        return round(
            sum(item.expected_cash for item in self.holdings if item.status == "scheduled"),
            2,
        )

    @property
    def projected_cash(self) -> float:
        return round(
            sum(item.expected_cash for item in self.holdings if item.status == "projected"),
            2,
        )

    @property
    def confirmed_cash(self) -> float:
        """Received or announced this month — excludes pattern projections."""
        return round(self.received_cash + self.scheduled_cash, 2)

    @property
    def confirmed_payer_count(self) -> int:
        return len(
            {
                item.symbol.strip().upper()
                for item in self.holdings
                if item.status in {"received", "scheduled"}
            }
        )


@dataclass
class PortfolioDividendCalendar:
    """Last, current, and next month dividend expectations."""

    last_month: MonthDividendExposure
    current_month: MonthDividendExposure
    next_month: MonthDividendExposure
    reference_date: date


def month_start(value: date) -> date:
    return date(value.year, value.month, 1)


def month_end(value: date) -> date:
    last_day = calendar.monthrange(value.year, value.month)[1]
    return date(value.year, value.month, last_day)


def add_months(value: date, months: int) -> date:
    index = value.month - 1 + months
    year = value.year + index // 12
    month = index % 12 + 1
    return date(year, month, 1)


def _cash_date(record: DividendRecord) -> date:
    if record.payment_date:
        return record.payment_date
    return record.ex_date + timedelta(days=14)


def _in_month(day: date, month: date) -> bool:
    return day.year == month.year and day.month == month.month


def _per_share_payment(
    records: Sequence[DividendRecord],
    document: StockDocument | None,
    stock: StockData | None,
) -> float | None:
    return per_payment_amount(records, document, stock)


def _shares_for_payment(
    holding: PortfolioHolding,
    *,
    as_of: date,
    reference_date: date,
    detail_service: Any,
    allow_current_fallback: bool = True,
) -> float:
    """Use current holdings for future ex-dates and the journal for past ex-dates."""
    from services.portfolio_holding_detail_service import shares_as_of

    if as_of >= reference_date:
        return holding.shares
    lots = detail_service.estimated_lots_for_symbol(holding.symbol)
    if not lots:
        return holding.shares if allow_current_fallback else 0.0
    return shares_as_of(lots, as_of, fallback_shares=0.0)


def _collapse_symbol_payments(
    payments: list[HoldingMonthDividend],
) -> list[HoldingMonthDividend]:
    """Remove duplicate records for one payment event without dropping other payouts."""
    merged: dict[tuple[str, date | None, date | None], HoldingMonthDividend] = {}
    for item in payments:
        key = (
            item.symbol.strip().upper(),
            item.ex_date,
            item.payment_date,
        )
        existing = merged.get(key)
        if existing is None or item.per_share < existing.per_share:
            merged[key] = item
    return list(merged.values())


def _forecast_regular_payment(
    records: Sequence[DividendRecord],
    receipts: Sequence[DividendReceipt],
    target_month: date,
    *,
    reference_date: date,
    stored_frequency: int | None,
) -> tuple[date, float, int] | None:
    """Estimate one routine payment using recent cash dates and the latest regular rate."""
    history = sorted(
        (
            record
            for record in records
            if record.ex_date <= reference_date
            and record.amount > 0
            and record.frequency.lower() != "special"
            and (record.payment_date is None or record.payment_date <= reference_date)
        ),
        key=lambda record: record.ex_date,
    )
    paid = {
        receipt.pay_date: receipt.per_share_usd for receipt in receipts if receipt.per_share_usd > 0
    }
    amounts = [record.amount for record in history[-8:]] or list(paid.values())[-8:]
    if not amounts:
        return None
    # Exclude unusually large unlabelled rows from the recurring rate and cadence.
    upper_regular = median(amounts) * 1.5
    ordinary = [record for record in history if record.amount <= upper_regular]
    paid = {day: amount for day, amount in paid.items() if amount <= upper_regular}
    known = {record.payment_date: record.amount for record in ordinary if record.payment_date}
    inferred = {_cash_date(record): record.amount for record in ordinary}
    if not (ordinary or paid):
        return None

    frequency = payments_per_year(
        ordinary or [DividendRecord(day, day, amount) for day, amount in paid.items()],
        stored_frequency=stored_frequency,
    )
    cadence_months = 12 // frequency
    cadence_days = 365 // frequency
    cash_dates = (
        paid or known or {day: amount for day, amount in inferred.items() if day <= reference_date}
    )
    rates = {record.ex_date: record.amount for record in ordinary}
    rates.update(paid)
    latest_rate = max(rates)
    if not cash_dates:
        return None
    last_payment = max(cash_dates)
    if (reference_date - max(last_payment, latest_rate)).days > cadence_days * 1.5:
        return None

    previous_year = add_months(target_month, -12)
    seasonal_days = [day for day in cash_dates if _in_month(day, previous_year)]
    if seasonal_days:
        day_of_month = max(seasonal_days).day
    else:
        recent_months = {
            month_start(day)
            for day in cash_dates
            if day >= add_months(month_start(reference_date), -12)
        }
        elapsed_months = (
            (target_month.year - last_payment.year) * 12 + target_month.month - last_payment.month
        )
        if len(recent_months) >= frequency or elapsed_months % cadence_months:
            return None
        day_of_month = last_payment.day
    pay_day = target_month.replace(day=min(day_of_month, month_end(target_month).day))
    return pay_day, rates[latest_rate], cadence_days


def _holding_payments_for_month(  # noqa: C901
    holding: PortfolioHolding,
    target_month: date,
    *,
    document: StockDocument | None,
    stock: StockData | None,
    row_ex_date: date | None = None,
    row_pay_date: date | None = None,
    broker_receipts: Sequence[DividendReceipt] = (),
    reference_date: date,
    detail_service: Any,
) -> list[HoldingMonthDividend]:
    records = list(document.dividend_history) if document and document.dividend_history else []
    company = (
        (document.name if document and document.name else None)
        or (stock.name if stock and stock.name else None)
        or holding.company_name
        or holding.symbol
    )
    current_month = month_start(reference_date)
    is_past_month = target_month < current_month
    is_future_month = target_month > current_month

    results: list[HoldingMonthDividend] = []
    seen_keys: dict[tuple[date | None, date | None], int] = {}

    def _add(
        *,
        ex_date: date | None,
        pay_date: date | None,
        per_share_amount: float,
        status: str,
        shares: float,
    ) -> None:
        if shares <= 0 or per_share_amount <= 0:
            return
        key = (ex_date, pay_date)
        existing_index = seen_keys.get(key)
        if existing_index is not None:
            existing = results[existing_index]
            if per_share_amount < existing.per_share:
                results[existing_index] = HoldingMonthDividend(
                    symbol=holding.symbol,
                    company=company,
                    shares=round(shares, 4),
                    expected_cash=round(per_share_amount * shares, 2),
                    per_share=round(per_share_amount, 4),
                    payment_date=pay_date,
                    ex_date=ex_date,
                    status=status,
                )
            return
        seen_keys[key] = len(results)
        results.append(
            HoldingMonthDividend(
                symbol=holding.symbol,
                company=company,
                shares=round(shares, 4),
                expected_cash=round(per_share_amount * shares, 2),
                per_share=round(per_share_amount, 4),
                payment_date=pay_date,
                ex_date=ex_date,
                status=status,
            )
        )

    if is_future_month:
        announced_payments = [
            record
            for record in records
            if record.payment_date
            and record.payment_date > reference_date
            and record.payment_date >= record.ex_date
            and record.amount > 0
        ]
        if (
            row_ex_date
            and row_pay_date
            and row_pay_date > max(row_ex_date, reference_date)
            and not any(record.ex_date == row_ex_date for record in announced_payments)
        ):
            amount = _per_share_payment(records, document, stock)
            if amount and amount > 0:
                announced_payments.append(DividendRecord(row_ex_date, row_pay_date, amount))

        for record in announced_payments:
            pay_date = record.payment_date
            if pay_date and _in_month(pay_date, target_month):
                _add(
                    ex_date=record.ex_date,
                    pay_date=pay_date,
                    per_share_amount=record.amount,
                    status="scheduled",
                    shares=_shares_for_payment(
                        holding,
                        as_of=record.ex_date,
                        reference_date=reference_date,
                        detail_service=detail_service,
                    ),
                )

        forecast = _forecast_regular_payment(
            records,
            broker_receipts,
            target_month,
            reference_date=reference_date,
            stored_frequency=document.payment_frequency if document else None,
        )
        if forecast is None:
            return results
        pay_date, amount, cadence_days = forecast
        if any(
            record.payment_date
            and record.frequency.lower() != "special"
            and abs((record.payment_date - pay_date).days) <= cadence_days * 0.45
            for record in announced_payments
        ):
            return results
        last_ex = max(
            (record.ex_date for record in records if record.ex_date <= reference_date),
            default=date.min,
        )
        ex_date = (
            row_ex_date
            if row_ex_date
            and last_ex < row_ex_date <= pay_date
            and (pay_date - row_ex_date).days <= 60
            else None
        )
        _add(
            ex_date=ex_date,
            pay_date=pay_date,
            per_share_amount=amount,
            status="projected",
            shares=(
                _shares_for_payment(
                    holding,
                    as_of=ex_date,
                    reference_date=reference_date,
                    detail_service=detail_service,
                )
                if ex_date
                else holding.shares
            ),
        )
        return results

    for record in records:
        pay_date = _cash_date(record)
        if (
            holding.dividend_tracking_since is not None
            and pay_date < holding.dividend_tracking_since
        ):
            continue
        if not _in_month(pay_date, target_month):
            continue
        amount = normalize_payment_amount(float(record.amount), records, document, stock)
        shares = _shares_for_payment(
            holding,
            as_of=record.ex_date,
            reference_date=reference_date,
            detail_service=detail_service,
            allow_current_fallback=not is_past_month,
        )
        status = "estimated" if is_past_month or pay_date <= reference_date else "scheduled"
        _add(
            ex_date=record.ex_date,
            pay_date=pay_date,
            per_share_amount=amount,
            status=status,
            shares=shares,
        )

    if is_past_month:
        return _collapse_symbol_payments(results)

    per_share = _per_share_payment(records, document, stock)
    if per_share is None or per_share <= 0:
        return _collapse_symbol_payments(results)

    if not results:
        announced_ex = row_ex_date or (document.ex_dividend_date if document else None)
        announced_pay = row_pay_date
        if announced_ex or announced_pay:
            pay = announced_pay or (announced_ex + timedelta(days=14) if announced_ex else None)
            if pay and _in_month(pay, target_month):
                as_of_date = announced_ex if announced_ex else pay
                if as_of_date:
                    shares = _shares_for_payment(
                        holding,
                        as_of=as_of_date,
                        reference_date=reference_date,
                        detail_service=detail_service,
                    )
                    status = "estimated" if pay <= reference_date else "scheduled"
                    ex_date_val = announced_ex if announced_ex else (pay - timedelta(days=14))
                    _add(
                        ex_date=ex_date_val,
                        pay_date=pay,
                        per_share_amount=per_share,
                        status=status,
                        shares=shares,
                    )

    if results:
        return _collapse_symbol_payments(results)

    payment_months = expected_payment_months(
        records,
        stored_frequency=document.payment_frequency if document else None,
    )
    if target_month.month not in payment_months:
        return results

    same_calendar_month = [
        record for record in records if _cash_date(record).month == target_month.month
    ]
    if same_calendar_month:
        recent_same_month = sorted(same_calendar_month, key=lambda r: _cash_date(r))[-3:]
        projected = normalize_payment_amount(
            sum(record.amount for record in recent_same_month) / len(recent_same_month),
            records,
            document,
            stock,
        )
    else:
        projected = per_share

    projected_pay = date(target_month.year, target_month.month, 15)
    shares = _shares_for_payment(
        holding,
        as_of=projected_pay - timedelta(days=14),
        reference_date=reference_date,
        detail_service=detail_service,
    )
    _add(
        ex_date=projected_pay - timedelta(days=14),
        pay_date=projected_pay,
        per_share_amount=projected,
        status="scheduled",
        shares=shares,
    )
    return _collapse_symbol_payments(results)


def _summarize_month(
    holdings: Sequence[PortfolioHolding],
    target_month: date,
    *,
    vector_docs: dict[str, StockDocument],
    stock_data: dict[str, StockData],
    row_dates: dict[str, tuple[date | None, date | None]] | None = None,
    broker_receipts: dict[str, list[DividendReceipt]] | None = None,
    reference_date: date,
    detail_service: Any,
) -> MonthDividendExposure:
    row_dates = row_dates or {}
    payments: list[HoldingMonthDividend] = []

    for holding in holdings:
        sym = holding.symbol.strip().upper()
        doc = vector_docs.get(sym) or vector_docs.get(holding.symbol)
        stock = stock_data.get(sym) or stock_data.get(holding.symbol)
        ex_date, pay_date = row_dates.get(holding.symbol, row_dates.get(sym, (None, None)))
        payments.extend(
            _holding_payments_for_month(
                holding,
                target_month,
                document=doc,
                stock=stock,
                row_ex_date=ex_date,
                row_pay_date=pay_date,
                broker_receipts=broker_receipts.get(sym, []) if broker_receipts else (),
                reference_date=reference_date,
                detail_service=detail_service,
            )
        )

    payments.sort(key=lambda item: item.expected_cash, reverse=True)
    total = round(sum(item.expected_cash for item in payments), 2)
    return MonthDividendExposure(
        month_start=target_month,
        label=target_month.strftime("%B %Y"),
        total_cash=total,
        holdings=payments,
    )


def build_month_exposure_from_receipts(
    holdings: Sequence[PortfolioHolding],
    target_month: date,
    receipts: Sequence[Any],
    *,
    reference_date: date,
) -> MonthDividendExposure:
    """Build month exposure from posted receipts for open positions."""
    holding_by_symbol = {
        holding.symbol.strip().upper(): holding for holding in holdings if holding.shares > 0
    }
    payments: list[HoldingMonthDividend] = []

    for receipt in receipts:
        sym = receipt.symbol.strip().upper()
        holding = holding_by_symbol.get(sym)
        if holding is None:
            continue
        company = holding.company_name or receipt.symbol
        status = "received" if receipt.pay_date <= reference_date else "scheduled"
        payments.append(
            HoldingMonthDividend(
                symbol=receipt.symbol,
                company=company,
                shares=round(receipt.shares_held, 4),
                expected_cash=round(receipt.gross_usd, 2),
                per_share=round(receipt.per_share_usd, 4),
                payment_date=receipt.pay_date,
                ex_date=receipt.ex_date,
                status=status,
            )
        )

    payments.sort(key=lambda item: item.expected_cash, reverse=True)
    return MonthDividendExposure(
        month_start=target_month,
        label=target_month.strftime("%B %Y"),
        total_cash=round(sum(item.expected_cash for item in payments), 2),
        holdings=payments,
    )


def merge_current_month_with_receipts(
    library_month: MonthDividendExposure,
    receipt_month: MonthDividendExposure,
    *,
    reference_date: date,
) -> MonthDividendExposure:
    """
    Prefer imported receipt cash for received payments; keep library scheduled/projected rows.
    """
    receipt_events = {
        (item.symbol.strip().upper(), item.ex_date, item.payment_date)
        for item in receipt_month.holdings
    }
    supplemental = [
        item
        for item in library_month.holdings
        if (item.symbol.strip().upper(), item.ex_date, item.payment_date) not in receipt_events
        and item.payment_date is not None
        and (
            (item.status == "estimated" and item.payment_date <= reference_date)
            or (item.status in {"scheduled", "projected"} and item.payment_date > reference_date)
        )
    ]
    holdings = list(receipt_month.holdings) + supplemental
    holdings.sort(key=lambda item: item.expected_cash, reverse=True)
    return MonthDividendExposure(
        month_start=library_month.month_start,
        label=library_month.label,
        total_cash=round(sum(item.expected_cash for item in holdings), 2),
        holdings=holdings,
    )


def enrich_calendar_with_receipts(
    calendar: PortfolioDividendCalendar,
    holdings: Sequence[PortfolioHolding],
    receipt_store: Any | None = None,
) -> PortfolioDividendCalendar:
    """
    Overlay posted receipts for open holdings on last/current months.

    Library history drives forward projections; receipts are authoritative for paid cash.
    """
    from data_ingestion.dividend_receipt_store import DividendReceiptStore

    symbols = {holding.symbol.strip().upper() for holding in holdings if holding.shares > 0}
    if not symbols:
        return calendar
    store = receipt_store or DividendReceiptStore()
    today = calendar.reference_date

    previous = calendar.last_month.month_start
    last_end = month_end(previous)
    posted = [
        receipt
        for receipt in store.list_for_month(
            previous.year, previous.month, through=last_end, symbols=symbols
        )
        if receipt.source == "ibkr"
    ]
    if posted:
        calendar.last_month = build_month_exposure_from_receipts(
            holdings,
            previous,
            posted,
            reference_date=last_end,
        )
        calendar.last_month.posted_net_cash = round(
            sum(
                receipt.net_usd if receipt.net_usd is not None else receipt.gross_usd
                for receipt in posted
            ),
            2,
        )

    current_receipts = store.list_for_month(
        calendar.current_month.month_start.year,
        calendar.current_month.month_start.month,
        through=today,
        symbols=symbols,
    )
    if current_receipts:
        receipt_current = build_month_exposure_from_receipts(
            holdings,
            calendar.current_month.month_start,
            current_receipts,
            reference_date=today,
        )
        calendar.current_month = merge_current_month_with_receipts(
            calendar.current_month,
            receipt_current,
            reference_date=today,
        )

    return calendar


def build_portfolio_dividend_calendar(
    holdings: Sequence[PortfolioHolding],
    *,
    vector_docs: dict[str, StockDocument],
    stock_data: dict[str, StockData],
    row_dates: dict[str, tuple[date | None, date | None]] | None = None,
    reference_date: date | None = None,
    receipt_store: DividendReceiptStore | None = None,
) -> PortfolioDividendCalendar:
    """Build last / current / next month dividend exposure for open holdings."""
    from services.portfolio_context import create_portfolio_context

    today = reference_date or date.today()
    current = month_start(today)
    last_month = add_months(current, -1)
    next_month = add_months(current, 1)
    holdings = [holding for holding in holdings if holding.shares > 0]
    ctx = create_portfolio_context(db_path=receipt_store.db_path if receipt_store else None)
    detail_service = ctx.detail
    receipts: dict[str, list[DividendReceipt]] = defaultdict(list)
    if holdings:
        symbols = {holding.symbol.strip().upper() for holding in holdings}
        store = receipt_store or ctx.receipts
        for receipt in store.list_posted_between(add_months(current, -15), today, symbols=symbols):
            if receipt.source == "ibkr":
                receipts[receipt.symbol.strip().upper()].append(receipt)

    return PortfolioDividendCalendar(
        reference_date=today,
        last_month=_summarize_month(
            holdings,
            last_month,
            vector_docs=vector_docs,
            stock_data=stock_data,
            row_dates=row_dates,
            reference_date=today,
            detail_service=detail_service,
        ),
        current_month=_summarize_month(
            holdings,
            current,
            vector_docs=vector_docs,
            stock_data=stock_data,
            row_dates=row_dates,
            reference_date=today,
            detail_service=detail_service,
        ),
        next_month=_summarize_month(
            holdings,
            next_month,
            vector_docs=vector_docs,
            stock_data=stock_data,
            row_dates=row_dates,
            broker_receipts=receipts,
            reference_date=today,
            detail_service=detail_service,
        ),
    )


def month_comparison_change_pct(current: float, other: float) -> float | None:
    if other <= 0:
        return None
    return ((current - other) / other) * 100


try:
    import plotly.graph_objects as go

    PLOTLY_AVAILABLE = True
except ImportError:
    PLOTLY_AVAILABLE = False


def create_month_comparison_chart(calendar: PortfolioDividendCalendar) -> Any:
    """Compare previous, current, and next month gross dividend cash."""
    if not PLOTLY_AVAILABLE:
        return None

    months = [calendar.last_month, calendar.current_month, calendar.next_month]
    labels = [month.label for month in months]
    bases = [
        "Posted gross" if month.posted_net_cash is not None else "Estimated gross"
        for month in months
    ]
    totals = [month.total_cash for month in months]
    colors = ["#90a4ae", "#1976d2", "#43a047"]

    fig = go.Figure(
        data=[
            go.Bar(
                x=labels,
                y=totals,
                marker_color=colors,
                text=[f"${value:,.0f}" for value in totals],
                customdata=bases,
                hovertemplate="%{x}<br>%{customdata} $%{y:,.2f}<extra></extra>",
                **outside_bar_text(),
            )
        ]
    )
    fig.update_layout(
        title="Monthly Dividend Cash — Previous / Current / Next",
        yaxis_title="Gross cash (USD)",
        height=360,
        margin={"t": 60, "b": 40},
    )
    return style_figure(fig)


def create_month_payers_chart(exposure: MonthDividendExposure) -> Any:
    """Horizontal bar chart of holdings paying in a given month."""
    if not PLOTLY_AVAILABLE or not exposure.holdings:
        return None

    ordered = sorted(exposure.holdings, key=lambda item: item.expected_cash)
    status_colors = {
        "received": "#2e7d32",
        "scheduled": "#1976d2",
        "projected": "#f9a825",
    }
    colors = [status_colors.get(item.status, "#9e9e9e") for item in ordered]

    fig = go.Figure(
        go.Bar(
            y=[f"{item.symbol}" for item in ordered],
            x=[item.expected_cash for item in ordered],
            orientation="h",
            marker_color=colors,
            customdata=[
                [item.symbol, item.status, item.per_share, item.payment_date] for item in ordered
            ],
            hovertemplate=(
                "<b>%{customdata[0]}</b><br>"
                "Status: %{customdata[1]}<br>"
                "$%{x:,.2f} total<br>"
                "$%{customdata[2]:.4f}/share<extra></extra>"
            ),
        )
    )
    fig.update_layout(
        title=f"Dividend Payers — {exposure.label}",
        xaxis_title="Expected Cash (USD)",
        height=max(320, 26 * len(ordered)),
        margin={"l": 10, "r": 60, "t": 60, "b": 40},
    )
    return style_figure(fig)
