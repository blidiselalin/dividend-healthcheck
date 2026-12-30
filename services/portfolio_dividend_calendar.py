"""
Monthly dividend cash-flow projection for portfolio holdings.
"""

from __future__ import annotations

import calendar
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from math import isclose
from statistics import median
from typing import TYPE_CHECKING, Any

from data_ingestion.dividend_receipt_store import DIVIDEND_SOURCE_IBKR_ACCRUAL
from data_ingestion.models import DividendRecord
from utils.chart_theme import outside_bar_text, style_figure
from utils.dividend_amounts import (
    expected_payment_months,
    normalize_payment_amount,
    payments_per_year,
    per_payment_amount,
)

if TYPE_CHECKING:
    from data_ingestion.dividend_receipt_store import (
        BrokerDividendSchedule,
        DividendReceipt,
        DividendReceiptStore,
    )
    from data_ingestion.models import StockDocument
    from data_ingestion.portfolio_store import PortfolioHolding
    from models.stock import StockData


@dataclass(frozen=True)
class HoldingMonthDividend:
    """One holding's posted receipt, broker accrual, or market estimate."""

    symbol: str
    company: str
    shares: float
    expected_cash: float
    per_share: float
    payment_date: date | None
    ex_date: date | None
    status: str  # received | accrued | estimated | scheduled | projected
    net_cash: float | None = None
    forecast_interval_days: int | None = None

    @property
    def source_label(self) -> str:
        if self.status == "received":
            return "Posted cash"
        if self.status == "accrued":
            return "IBKR accrual"
        return "Market estimate"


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
    def market_estimate_cash(self) -> float:
        return round(self.estimated_paid_cash + self.scheduled_cash + self.projected_cash, 2)

    @property
    def accrued_cash(self) -> float:
        return round(
            sum(item.expected_cash for item in self.holdings if item.status == "accrued"), 2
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


@dataclass
class PortfolioDividendCalendar:
    """Dividend events by payment month, from last month through the forecast horizon."""

    last_month: MonthDividendExposure
    current_month: MonthDividendExposure
    next_month: MonthDividendExposure
    reference_date: date
    statement_through: date | None = None
    later_months: tuple[MonthDividendExposure, ...] = ()

    @property
    def months(self) -> tuple[MonthDividendExposure, ...]:
        return (self.last_month, self.current_month, self.next_month, *self.later_months)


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
) -> float:
    """Use current holdings for future ex-dates and the journal for past ex-dates."""
    from services.portfolio_holding_detail_service import shares_as_of

    if as_of >= reference_date:
        return holding.shares
    lots = detail_service.estimated_lots_for_symbol(holding.symbol)
    if not lots:
        return holding.shares
    return shares_as_of(lots, as_of, fallback_shares=0.0)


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
    if not history:
        return None
    # Exclude unusually large unlabelled rows from the recurring rate and cadence.
    upper_regular = median(record.amount for record in history[-8:]) * 1.5
    ordinary = [record for record in history if record.amount <= upper_regular]
    # Broker receipts can anchor payment timing. The rate and frequency come from market data.
    paid_dates = {
        receipt.pay_date for receipt in receipts if 0 < receipt.per_share_usd <= upper_regular
    }
    known = {record.payment_date for record in ordinary if record.payment_date}
    inferred = {_cash_date(record) for record in ordinary}
    frequency = payments_per_year(ordinary, stored_frequency=stored_frequency)
    cadence_months = 12 // frequency
    cadence_days = 365 // frequency
    cash_dates = paid_dates or known or {day for day in inferred if day <= reference_date}
    latest_record = ordinary[-1]
    if not cash_dates:
        return None
    last_payment = max(cash_dates)
    if (reference_date - max(last_payment, latest_record.ex_date)).days > cadence_days * 1.5:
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
    return pay_day, latest_record.amount, cadence_days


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
        forecast_interval_days: int | None = None,
    ) -> None:
        if shares <= 0 or per_share_amount <= 0:
            return
        key = (ex_date, None if ex_date is not None else pay_date)
        item = HoldingMonthDividend(
            symbol=holding.symbol,
            company=company,
            shares=round(shares, 4),
            expected_cash=round(per_share_amount * shares, 2),
            per_share=round(per_share_amount, 4),
            payment_date=pay_date,
            ex_date=ex_date,
            status=status,
            forecast_interval_days=forecast_interval_days,
        )
        existing_index = seen_keys.get(key)
        if existing_index is None:
            seen_keys[key] = len(results)
            results.append(item)
        elif per_share_amount < results[existing_index].per_share:
            results[existing_index] = item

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
        _add(
            ex_date=None,
            pay_date=pay_date,
            per_share_amount=amount,
            status="projected",
            shares=holding.shares,
            forecast_interval_days=cadence_days,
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
        )
        if pay_date <= reference_date:
            status = "estimated"
        else:
            status = "scheduled" if record.payment_date else "projected"
        _add(
            ex_date=record.ex_date,
            pay_date=pay_date,
            per_share_amount=amount,
            status=status,
            shares=shares,
        )

    per_share = _per_share_payment(records, document, stock)
    if per_share is None or per_share <= 0:
        return results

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
                    if pay <= reference_date:
                        status = "estimated"
                    else:
                        status = "scheduled" if announced_pay else "projected"
                    _add(
                        ex_date=announced_ex,
                        pay_date=pay,
                        per_share_amount=per_share,
                        status=status,
                        shares=shares,
                    )

    if results:
        return results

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
        ex_date=None,
        pay_date=projected_pay,
        per_share_amount=projected,
        status="projected",
        shares=shares,
        forecast_interval_days=365
        // payments_per_year(
            records, stored_frequency=document.payment_frequency if document else None
        ),
    )
    return results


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
    receipts: Sequence[DividendReceipt],
    *,
    reference_date: date,
    estimated: bool = False,
) -> MonthDividendExposure:
    """Build month exposure from recorded payments or estimates for open positions."""
    holding_by_symbol = {
        holding.symbol.strip().upper(): holding for holding in holdings if holding.shares > 0
    }
    payments: list[HoldingMonthDividend] = []

    net_paid: float | None = None
    for receipt in receipts:
        sym = receipt.symbol.strip().upper()
        holding = holding_by_symbol.get(sym)
        if holding is None:
            continue
        company = holding.company_name or receipt.symbol
        if receipt.source == DIVIDEND_SOURCE_IBKR_ACCRUAL:
            status = "accrued"
        elif estimated:
            status = "estimated"
        elif receipt.pay_date > reference_date:
            continue
        else:
            status = "received"
        net: float | None = None
        if status in {"received", "accrued"}:
            net = receipt.net_usd
            if net is None:
                net = receipt.gross_usd - receipt.withholding_usd
        if status == "received" and net is not None:
            net_paid = (net_paid or 0.0) + net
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
                net_cash=round(net, 2) if net is not None else None,
            )
        )

    payments.sort(key=lambda item: item.expected_cash, reverse=True)
    return MonthDividendExposure(
        month_start=target_month,
        label=target_month.strftime("%B %Y"),
        total_cash=round(sum(item.expected_cash for item in payments), 2),
        holdings=payments,
        posted_net_cash=round(net_paid, 2) if net_paid is not None else None,
    )


def _statement_coverage_by_symbol(
    broker_events: Sequence[DividendReceipt],
    schedules: Sequence[BrokerDividendSchedule],
    *,
    reference_date: date,
) -> dict[str, tuple[date, date]]:
    """Use overlapping statement coverage only for holdings with known broker accounts."""
    current_month = month_start(reference_date)
    by_account = {
        schedule.broker_account: schedule
        for schedule in schedules
        if schedule.broker_account
        and schedule.period_start <= reference_date
        and schedule.period_end >= current_month
    }
    if not by_account:
        return {}

    earliest_statement = min(schedule.period_start for schedule in by_account.values())
    accounts_by_symbol: dict[str, set[str | None]] = defaultdict(set)
    for receipt in broker_events:
        if receipt.pay_date >= earliest_statement:
            accounts_by_symbol[receipt.symbol.strip().upper()].add(
                receipt.broker_account
                if receipt.source in {"ibkr", DIVIDEND_SOURCE_IBKR_ACCRUAL}
                else None
            )

    coverage: dict[str, tuple[date, date]] = {}
    for symbol, accounts in accounts_by_symbol.items():
        statements = [
            by_account[account]
            for account in accounts
            if account is not None and account in by_account
        ]
        if len(statements) != len(accounts):
            continue
        start = max(statement.period_start for statement in statements)
        end = min(reference_date, min(statement.period_end for statement in statements))
        if start <= end:
            coverage[symbol] = start, end
    return coverage


def _market_payments_covered_by_broker(
    library_months: Sequence[MonthDividendExposure],
    broker_events: Sequence[DividendReceipt],
) -> set[HoldingMonthDividend]:
    from services.portfolio_dividend_cash import matches_posted_dividend

    by_symbol: dict[str, list[HoldingMonthDividend]] = defaultdict(list)
    for month in library_months:
        for item in month.holdings:
            by_symbol[item.symbol.strip().upper()].append(item)

    covered: set[HoldingMonthDividend] = set()
    for receipt in broker_events:
        matched: list[HoldingMonthDividend] = []
        nearby_forecasts: list[tuple[int, HoldingMonthDividend]] = []
        for item in by_symbol.get(receipt.symbol.strip().upper(), []):
            if item.payment_date is None:
                continue
            if matches_posted_dividend(
                receipt,
                ex_date=item.ex_date,
                pay_date=item.payment_date,
                per_share_usd=item.per_share,
            ):
                matched.append(item)
            elif item.forecast_interval_days is not None:
                days_apart = abs((receipt.pay_date - item.payment_date).days)
                if days_apart < item.forecast_interval_days / 2 and isclose(
                    receipt.per_share_usd, item.per_share, rel_tol=0.20
                ):
                    nearby_forecasts.append((days_apart, item))
        if matched:
            covered.update(matched)
        elif nearby_forecasts:
            # A shifted payment can replace one forecast even if it falls in a different month.
            covered.add(min(nearby_forecasts, key=lambda candidate: candidate[0])[1])
    return covered


def _merge_month_with_receipts(
    library_month: MonthDividendExposure,
    receipt_month: MonthDividendExposure,
    covered_payments: set[HoldingMonthDividend],
    *,
    statement_coverage: dict[str, tuple[date, date]] | None = None,
) -> MonthDividendExposure:
    statement_coverage = statement_coverage or {}
    for item in library_month.holdings:
        symbol = item.symbol.strip().upper()
        pay_date = item.payment_date
        if pay_date is None:
            continue
        coverage = statement_coverage.get(symbol)
        if coverage is not None and coverage[0] <= pay_date <= coverage[1]:
            continue
        if item in covered_payments:
            continue
        receipt_month.holdings.append(item)
    receipt_month.holdings.sort(key=lambda item: item.expected_cash, reverse=True)
    receipt_month.total_cash = round(sum(item.expected_cash for item in receipt_month.holdings), 2)
    return receipt_month


def build_portfolio_dividend_calendar(
    holdings: Sequence[PortfolioHolding],
    *,
    vector_docs: dict[str, StockDocument],
    stock_data: dict[str, StockData],
    row_dates: dict[str, tuple[date | None, date | None]] | None = None,
    reference_date: date | None = None,
    receipt_store: DividendReceiptStore | None = None,
    months_ahead: int = 1,
) -> PortfolioDividendCalendar:
    """Build the receipt-backed calendar through at least the next payment month."""
    from services.portfolio_context import create_portfolio_context
    from services.portfolio_dividend_cash import (
        completed_dividend_estimates,
        latest_broker_statement_through,
    )

    today = reference_date or date.today()
    current_month = month_start(today)
    last_month = add_months(current_month, -1)
    target_months = [
        add_months(current_month, offset) for offset in range(max(1, months_ahead) + 1)
    ]
    holdings = [holding for holding in holdings if holding.shares > 0]
    ctx = create_portfolio_context(db_path=receipt_store.db_path if receipt_store else None)
    store = receipt_store or ctx.receipts
    symbols = {holding.symbol.strip().upper() for holding in holdings}
    posted = store.list_posted_between(date.min, today) if holdings else []
    schedules = store.list_broker_dividend_schedules() if holdings else []
    active_receipts = [row for row in posted if row.symbol.strip().upper() in symbols]
    last_receipts = [row for row in active_receipts if _in_month(row.pay_date, last_month)]
    current_receipts = [row for row in active_receipts if _in_month(row.pay_date, current_month)]
    recent_receipts: dict[str, list[DividendReceipt]] = defaultdict(list)
    recent_start = add_months(current_month, -15)
    for receipt in active_receipts:
        if receipt.source == "ibkr" and receipt.pay_date >= recent_start:
            recent_receipts[receipt.symbol.strip().upper()].append(receipt)

    last_end = month_end(last_month)
    previous = build_month_exposure_from_receipts(
        holdings, last_month, last_receipts, reference_date=last_end
    )
    estimates_by_month: dict[date, list[DividendReceipt]] = defaultdict(list)
    if holdings:
        for payment in completed_dividend_estimates(
            receipts=store,
            posted=posted,
            holdings=holdings,
            documents=vector_docs,
            detail=ctx.detail,
            through=last_end,
            since=last_month,
            accruals_through=month_end(target_months[-1]),
            schedules=schedules,
        ):
            estimates_by_month[month_start(payment.pay_date)].append(payment)

    estimated = build_month_exposure_from_receipts(
        holdings,
        last_month,
        estimates_by_month[last_month],
        reference_date=last_end,
        estimated=True,
    )
    previous.holdings.extend(estimated.holdings)
    previous.holdings.sort(key=lambda item: item.expected_cash, reverse=True)
    previous.total_cash = round(previous.total_cash + estimated.total_cash, 2)

    broker_events = active_receipts + [
        payment
        for monthly in estimates_by_month.values()
        for payment in monthly
        if payment.source == DIVIDEND_SOURCE_IBKR_ACCRUAL
    ]

    current_coverage = _statement_coverage_by_symbol(broker_events, schedules, reference_date=today)
    market_months = [
        _summarize_month(
            holdings,
            target,
            vector_docs=vector_docs,
            stock_data=stock_data,
            row_dates=row_dates,
            broker_receipts=None if target == current_month else recent_receipts,
            reference_date=today,
            detail_service=ctx.detail,
        )
        for target in target_months
    ]
    covered_payments = _market_payments_covered_by_broker(market_months, broker_events)
    exposures = []
    for market in market_months:
        target = market.month_start
        current = target == current_month
        recorded = build_month_exposure_from_receipts(
            holdings,
            target,
            (current_receipts if current else []) + estimates_by_month[target],
            reference_date=today,
        )
        exposures.append(
            _merge_month_with_receipts(
                market,
                recorded,
                covered_payments,
                statement_coverage=current_coverage if current else None,
            )
        )
    return PortfolioDividendCalendar(
        previous,
        exposures[0],
        exposures[1],
        today,
        statement_through=latest_broker_statement_through(schedules, as_of=today),
        later_months=tuple(exposures[2:]),
    )


try:
    import plotly.graph_objects as go

    PLOTLY_AVAILABLE = True
except ImportError:
    PLOTLY_AVAILABLE = False


def create_month_comparison_chart(calendar: PortfolioDividendCalendar) -> Any:
    """Compare monthly amounts by source, without combining their totals."""
    if not PLOTLY_AVAILABLE:
        return None

    months = calendar.months
    labels = [f"{month.month_start:%b %Y}" for month in months]
    fig = go.Figure()
    for label, color, amounts in (
        ("Posted cash", "#43a047", [month.received_cash for month in months]),
        ("Pending IBKR accrual", "#f9a825", [month.accrued_cash for month in months]),
        ("Market estimate", "#1976d2", [month.market_estimate_cash for month in months]),
    ):
        if not any(amounts):
            continue
        fig.add_bar(
            name=label,
            x=labels,
            y=amounts,
            marker_color=color,
            text=[f"${amount:,.2f}" if amount else "" for amount in amounts],
            hovertemplate=f"%{{x}}<br>{label} $%{{y:,.2f}}<extra></extra>",
            **outside_bar_text(),
        )
    if not fig.data:
        return None
    fig.update_layout(
        title="Monthly dividends by source",
        yaxis_title="Gross USD",
        barmode="group",
        height=360,
        margin={"t": 60, "b": 40},
    )
    return style_figure(fig)


def create_month_payers_chart(payments: Sequence[HoldingMonthDividend], month_label: str) -> Any:
    """Horizontal bars for individual payments, accruals, and estimates."""
    if not PLOTLY_AVAILABLE or not payments:
        return None

    ordered = sorted(payments, key=lambda item: item.expected_cash)
    status_colors = {
        "received": "#2e7d32",
        "accrued": "#f9a825",
        "scheduled": "#1976d2",
        "projected": "#1976d2",
        "estimated": "#1976d2",
    }
    colors = [status_colors.get(item.status, "#9e9e9e") for item in ordered]

    fig = go.Figure(
        go.Bar(
            y=[f"{item.symbol}" for item in ordered],
            x=[item.expected_cash for item in ordered],
            orientation="h",
            marker_color=colors,
            customdata=[
                [item.symbol, item.source_label, item.per_share, item.payment_date]
                for item in ordered
            ],
            hovertemplate=(
                "<b>%{customdata[0]}</b><br>"
                "Source: %{customdata[1]}<br>"
                "$%{x:,.2f} gross<br>"
                "$%{customdata[2]:.4f}/share<extra></extra>"
            ),
        )
    )
    fig.update_layout(
        title=f"Dividends by holding · {month_label}",
        xaxis_title="Gross USD",
        height=max(320, 26 * len(ordered)),
        margin={"l": 10, "r": 60, "t": 60, "b": 40},
    )
    return style_figure(fig)
