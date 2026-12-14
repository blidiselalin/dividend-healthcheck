"""
Canonical dividend document resolution, month cash totals, and data-gap warnings.

All portfolio dividend cash views should use this module instead of ad hoc
``load_documents`` / partial preload paths.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, timedelta
from math import isclose, isfinite
from statistics import median_low
from typing import TYPE_CHECKING, Any

from data_ingestion.dividend_receipt_store import DIVIDEND_SOURCE_IBKR_ACCRUAL, DividendReceipt
from data_ingestion.portfolio_store import PortfolioHolding

if TYPE_CHECKING:
    from data_ingestion.dividend_income_store import MonthlyNetDividend
    from data_ingestion.dividend_receipt_store import DividendReceiptStore
    from data_ingestion.models import StockDocument
    from services.portfolio_analysis_preload import PortfolioAnalysisPreload
    from services.portfolio_details_service import PortfolioDetailRow
    from services.portfolio_dividend_resolve import PortfolioDividendStatus
    from services.portfolio_holding_detail_service import PortfolioHoldingDetailService


@dataclass(frozen=True)
class DividendDataWarning:
    """A holding whose dividend cash cannot be fully computed from library data."""

    symbol: str
    level: str
    message: str


@dataclass(frozen=True)
class MonthDividendCash:
    """Gross/net dividend cash for one calendar month through ``through_date``."""

    gross_usd: float
    net_usd: float | None
    payer_count: int
    source: str
    net_is_estimate: bool = False


def resolve_dividend_documents(
    holdings: list[PortfolioHolding],
    preload: PortfolioAnalysisPreload | None = None,
    *,
    fetch_remote: bool = False,
) -> tuple[dict[str, StockDocument], dict[str, PortfolioDividendStatus]]:
    """
    Resolved dividend documents for all ``holdings``.

    Always re-resolves every open holding through the library + payment-date
    pipeline so partial session caches cannot leave symbols with empty history.
    """
    from services.portfolio_dividend_resolve import load_resolved_portfolio_documents

    seed_docs: dict[str, StockDocument | None] = {}
    statuses: dict[str, PortfolioDividendStatus] = {}

    if preload and getattr(preload, "vector_docs", None):
        for symbol, document in preload.vector_docs.items():
            sym = symbol.strip().upper()
            seed_docs[sym] = document
            if document is not None:
                seed_docs[symbol] = document

    if preload and getattr(preload, "dividend_statuses", None):
        for symbol, status in preload.dividend_statuses.items():
            statuses[symbol.strip().upper()] = status

    if not holdings:
        docs = {sym: doc for sym, doc in seed_docs.items() if doc is not None}
        return docs, statuses

    all_symbols = [holding.symbol for holding in holdings]
    resolved, new_statuses = load_resolved_portfolio_documents(
        all_symbols,
        documents=seed_docs or None,
        fetch_remote=fetch_remote,
    )
    docs = {
        symbol.strip().upper(): document
        for symbol, document in resolved.items()
        if document is not None
    }
    statuses.update(new_statuses)
    return docs, statuses


def resolve_month_dividend_cash(
    *,
    year: int,
    month: int,
    through: date,
    holdings: list[PortfolioHolding],
    vector_docs: dict[str, StockDocument],
    receipt_store: Any | None = None,
) -> MonthDividendCash:
    """Use posted receipts for open holdings, or estimate a month without receipts."""
    from services.portfolio_month_dividends import (
        compute_month_received_from_holdings,
        net_received_through,
        receipt_totals_for_month,
    )

    holdings = [holding for holding in holdings if holding.shares > 0]
    open_symbols = {holding.symbol.strip().upper() for holding in holdings}
    if not open_symbols:
        return MonthDividendCash(gross_usd=0.0, net_usd=None, payer_count=0, source="none")
    gross, payer_count, net = receipt_totals_for_month(
        year, month, through=through, store=receipt_store, symbols=open_symbols
    )
    if payer_count:
        return MonthDividendCash(
            gross_usd=gross, net_usd=net, payer_count=payer_count, source="receipts"
        )

    computed_gross, computed_count = compute_month_received_from_holdings(
        holdings, vector_docs, reference_date=through
    )
    if computed_gross > 0 and computed_count:
        return MonthDividendCash(
            gross_usd=computed_gross,
            net_usd=net_received_through(computed_gross, year=year),
            payer_count=computed_count,
            source="computed",
            net_is_estimate=True,
        )
    return MonthDividendCash(gross_usd=0.0, net_usd=None, payer_count=0, source="none")


def _estimated_payment_dates(
    document: StockDocument, posted: list[DividendReceipt]
) -> dict[date, date]:
    """Use known cash dates or the ticker's observed ex-date to payment-date lag."""
    records = {record.ex_date: record for record in document.dividend_history or ()}
    ex_dates = sorted(records)
    payment_dates = {
        ex_date: record.payment_date
        for ex_date, record in records.items()
        if record.payment_date is not None
    }
    lags: dict[date, int] = {}
    for receipt in posted:
        # Some broker statements supply only a payment date. Match it to the
        # nearest prior ex-date in the market history.
        index = bisect_right(ex_dates, receipt.pay_date) - 1
        if index < 0:
            continue
        ex_date = receipt.ex_date if receipt.ex_date in records else ex_dates[index]
        lag = (receipt.pay_date - ex_date).days
        if 0 < lag <= 60:
            lags[ex_date] = lag
    lag_dates = sorted(lags)
    for ex_date in ex_dates:
        if ex_date in payment_dates:
            continue
        first_missing = bisect_left(lag_dates, ex_date)
        earlier_lags = [lags[day] for day in lag_dates[max(0, first_missing - 8) : first_missing]]
        if len(earlier_lags) >= 2:
            payment_dates[ex_date] = ex_date + timedelta(days=median_low(earlier_lags))
    return payment_dates


def matches_posted_dividend(
    receipt: DividendReceipt,
    *,
    ex_date: date | None,
    pay_date: date,
    per_share_usd: float,
) -> bool:
    """Compare scheduled or estimated dates with an already posted event for the same ticker."""
    days_apart = abs((pay_date - receipt.pay_date).days)
    return (
        receipt.ex_date == ex_date
        or days_apart <= 3
        or (days_apart <= 7 and isclose(per_share_usd, receipt.per_share_usd, abs_tol=0.0001))
    )


def completed_dividend_estimates(  # noqa: C901
    *,
    receipts: DividendReceiptStore,
    posted: list[DividendReceipt],
    holdings: list[PortfolioHolding],
    documents: dict[str, StockDocument],
    detail: PortfolioHoldingDetailService | None,
    through: date,
    since: date = date.min,
) -> list[DividendReceipt]:
    """Use broker schedules first and market history for remaining uncovered dates."""
    latest_posted = max((receipt.pay_date for receipt in posted), default=date.min)
    schedules = receipts.list_broker_dividend_schedules()
    active_symbols = {holding.symbol for holding in holdings}
    posted_periods = {(receipt.pay_date.year, receipt.pay_date.month) for receipt in posted}
    posted_by_symbol: dict[str, list[DividendReceipt]] = defaultdict(list)
    for receipt in posted:
        posted_by_symbol[receipt.symbol].append(receipt)
    dates = {
        symbol: _estimated_payment_dates(document, posted_by_symbol.get(symbol, []))
        for symbol, document in documents.items()
    }

    def uncovered(day: date) -> bool:
        if not (since <= day <= through):
            return False
        if (day.year, day.month) in posted_periods and day <= latest_posted:
            return False
        return not any(
            schedule.period_start <= day <= schedule.period_end for schedule in schedules
        )

    def has_posted_match(receipt: DividendReceipt) -> bool:
        return any(
            matches_posted_dividend(
                actual,
                ex_date=receipt.ex_date,
                pay_date=receipt.pay_date,
                per_share_usd=receipt.per_share_usd,
            )
            for actual in posted_by_symbol.get(receipt.symbol, ())
        )

    broker_payments = [payment for schedule in schedules for payment in schedule.payments]
    broker_keys = {(item.symbol, item.ex_date) for item in broker_payments}
    broker_estimates = [
        payment
        for payment in broker_payments
        if since <= payment.pay_date <= through
        and not any(
            actual.pay_date == payment.pay_date
            or actual.ex_date == payment.ex_date
            or (
                abs((actual.pay_date - payment.pay_date).days) <= 7
                and isclose(actual.per_share_usd, payment.per_share_usd, abs_tol=0.0001)
            )
            for actual in posted_by_symbol.get(payment.symbol, ())
        )
    ]
    estimates: dict[tuple[str, date], DividendReceipt] = {}
    cached_keys = set(broker_keys)
    for receipt in receipts.list_posted_between(date.min, through, computed_only=True):
        key = (receipt.symbol, receipt.ex_date)
        if receipt.symbol not in active_symbols or key in broker_keys:
            continue
        cached_keys.add(key)
        day = dates.get(receipt.symbol, {}).get(receipt.ex_date, receipt.pay_date)
        estimate = replace(receipt, pay_date=day)
        if estimate.gross_usd > 0 and uncovered(day) and not has_posted_match(estimate):
            existing = estimates.get(key)
            if existing is None or estimate.gross_usd < existing.gross_usd:
                estimates[key] = estimate

    for holding in holdings:
        symbol = holding.symbol
        document = documents.get(symbol)
        if not document or not document.dividend_history:
            continue
        payment_dates = dates[symbol]
        pending = {
            record.ex_date: day
            for record in document.dividend_history
            if (symbol, record.ex_date) not in cached_keys
            and (day := payment_dates.get(record.ex_date)) is not None
            and uncovered(day)
        }
        if not pending or detail is None:
            continue
        for row in detail.dividend_history(
            symbol,
            document,
            current_shares=holding.shares if holding.dividend_tracking_since else 0.0,
            tracking_since=holding.dividend_tracking_since,
            prefer_stored=False,
        ):
            day = pending.get(row.ex_date)
            if day is None or row.cash_usd <= 0:
                continue
            estimate = DividendReceipt(
                symbol=symbol,
                ex_date=row.ex_date,
                pay_date=day,
                per_share_usd=row.per_share_usd,
                shares_held=row.shares_held,
                gross_usd=row.cash_usd,
                dividend_type="computed",
            )
            if not has_posted_match(estimate):
                estimates[(symbol, row.ex_date)] = estimate
    return [*broker_estimates, *estimates.values()]


def build_merged_dividend_income_records(
    *,
    store: Any | None = None,
    receipt_store: Any | None = None,
    holdings: list[PortfolioHolding] | None = None,
    preload: PortfolioAnalysisPreload | None = None,
    reference_date: date | None = None,
) -> list[MonthlyNetDividend]:
    """Combine confirmed cash with labeled estimates for gaps in completed months."""
    from data_ingestion.dividend_income_store import (
        MONTH_LABELS,
        MonthlyNetDividend,
        dividend_tax_rate,
    )
    from services.portfolio_context import create_portfolio_context

    ctx = create_portfolio_context()
    income_store = store or ctx.dividends
    receipts = receipt_store or ctx.receipts
    holdings = holdings if holdings is not None else ctx.portfolio.list_open_holdings()
    today = reference_date or date.today()
    current_month = today.replace(day=1)
    records = {
        item.period: item for item in income_store.list_dividends() if item.period <= current_month
    }

    def month_record(period: date, gross: float, net: float, source: str) -> MonthlyNetDividend:
        withheld = round(gross - net, 2)
        return MonthlyNetDividend(
            period=period,
            year=period.year,
            month=period.month,
            month_label=MONTH_LABELS[period.month - 1],
            net_usd=round(net, 2),
            tax_rate_pct=round(withheld / gross * 100, 2) if gross else 0.0,
            gross_usd=round(gross, 2),
            tax_withheld_usd=withheld,
            source=source,
        )

    posted = receipts.list_posted_between(date.min, today)
    gross_paid: dict[date, float] = defaultdict(float)
    net_paid: dict[date, float] = defaultdict(float)
    for receipt in posted:
        month = receipt.pay_date.replace(day=1)
        gross_paid[month] += receipt.gross_usd
        net_paid[month] += (
            receipt.net_usd
            if receipt.net_usd is not None
            else receipt.gross_usd - receipt.withholding_usd
        )

    docs, _ = resolve_dividend_documents(holdings, preload) if holdings else ({}, {})
    estimated: dict[date, float] = defaultdict(float)
    accrued_gross: dict[date, float] = defaultdict(float)
    accrued_net: dict[date, float] = defaultdict(float)
    for payment in completed_dividend_estimates(
        receipts=receipts,
        posted=posted,
        holdings=holdings,
        documents=docs,
        detail=ctx.detail if holdings else None,
        through=current_month - timedelta(days=1),
    ):
        month = payment.pay_date.replace(day=1)
        if payment.source == DIVIDEND_SOURCE_IBKR_ACCRUAL:
            accrued_gross[month] += payment.gross_usd
            accrued_net[month] += payment.net_usd or 0.0
        else:
            estimated[month] += payment.gross_usd

    for month in gross_paid.keys() | accrued_gross.keys() | estimated.keys():
        sources = []
        if month in gross_paid:
            sources.append("Broker receipts")
        if month in accrued_gross:
            sources.append("IBKR accruals")
        if month in estimated:
            sources.append("estimate" if sources else "Estimated from payment history")
        gross_estimate = estimated.get(month, 0.0)
        estimated_net = round(gross_estimate * (1.0 - dividend_tax_rate(month.year)), 2)
        records[month] = month_record(
            month,
            gross_paid.get(month, 0.0) + accrued_gross.get(month, 0.0) + gross_estimate,
            net_paid.get(month, 0.0) + accrued_net.get(month, 0.0) + estimated_net,
            " + ".join(sources),
        )

    if holdings and current_month not in records:
        cash = resolve_month_dividend_cash(
            year=today.year,
            month=today.month,
            through=today,
            holdings=holdings,
            vector_docs=docs,
            receipt_store=receipts,
        )
        if cash.gross_usd > 0 and cash.net_usd is not None:
            records[current_month] = month_record(
                current_month, cash.gross_usd, cash.net_usd, "Estimated from payment history"
            )

    return [records[month] for month in sorted(records)]


def ensure_dividend_cash_materialized() -> bool:
    """Schedule a background sync when dividend history is empty and auto-sync is enabled."""
    from services.background_task_prefs import auto_background_tasks_enabled
    from services.deferred_startup import schedule_forced_dividend_sync
    from services.portfolio_context import create_portfolio_context

    if not auto_background_tasks_enabled():
        return False

    ctx = create_portfolio_context()
    open_symbols = {holding.symbol for holding in ctx.portfolio.list_open_holdings()}
    if not open_symbols:
        return False
    if ctx.receipts.monthly_gross_totals(symbols=open_symbols) or any(
        item.gross_usd > 0 for item in ctx.dividends.list_dividends()
    ):
        return False

    schedule_forced_dividend_sync()
    return True


def collect_dividend_data_warnings(
    holdings: list[PortfolioHolding],
    vector_docs: dict[str, StockDocument],
    statuses: dict[str, PortfolioDividendStatus],
    *,
    rows: list[PortfolioDetailRow] | None = None,
) -> list[DividendDataWarning]:
    """Find missing payment history for holdings with evidence of a payout."""
    warnings: list[DividendDataWarning] = []
    row_by_ticker = {row.ticker.strip().upper(): row for row in (rows or [])}

    for holding in holdings:
        sym = holding.symbol.strip().upper()
        status = statuses.get(sym) or statuses.get(holding.symbol)
        document = vector_docs.get(sym) or vector_docs.get(holding.symbol)
        row = row_by_ticker.get(sym)

        if document and any(
            isfinite(record.amount) and record.amount > 0
            for record in document.dividend_history or ()
        ):
            continue

        annual_dividend = document.annual_dividend if document else None
        expects_dividend = (
            (status is not None and status.uses_metadata_fallback)
            or (annual_dividend is not None and isfinite(annual_dividend) and annual_dividend > 0)
            or (row is not None and (row.annual_income or 0) > 0)
        )
        if expects_dividend:
            message = (
                status.missing_message if status and status.uses_metadata_fallback else None
            ) or (
                f"{sym}: forward income uses an annual dividend estimate without dated "
                "payment history."
            )
            warnings.append(DividendDataWarning(symbol=sym, level="metadata_only", message=message))
        elif holding.dividends_paid > 0:
            message = (status.missing_message if status else None) or (
                f"{sym}: dividend cash was recorded but no market payment history is available."
            )
            warnings.append(
                DividendDataWarning(symbol=sym, level="missing_history", message=message)
            )

    return warnings


def render_dividend_data_warnings_streamlit(warnings: list[DividendDataWarning]) -> None:
    """Show grouped dividend data gaps in Streamlit (no-op when empty)."""
    if not warnings:
        return
    try:
        import streamlit as st
    except ImportError:
        return

    missing = [item for item in warnings if item.level == "missing_history"]
    metadata = [item for item in warnings if item.level == "metadata_only"]

    if missing:
        tickers = ", ".join(item.symbol for item in missing[:10])
        suffix = f" (+{len(missing) - 10} more)" if len(missing) > 10 else ""
        st.warning(
            f"**Missing dividend history:** {tickers}{suffix}. "
            "Upcoming ex-dates and monthly **estimates** may show **$0** until the market "
            "library is populated or you run **Sync dividends**. "
            "**Imported broker payments** are shown separately from receipts.",
            icon="⚠️",
        )
        with st.expander("Details — symbols without payment history"):
            for item in missing:
                st.caption(f"**{item.symbol}** — {item.message}")

    if metadata:
        tickers = ", ".join(item.symbol for item in metadata[:10])
        suffix = f" (+{len(metadata) - 10} more)" if len(metadata) > 10 else ""
        st.info(
            f"**Estimate only:** {tickers}{suffix} — annual income uses metadata; "
            "dated payment history is not in the database.",
            icon="ℹ️",
        )
