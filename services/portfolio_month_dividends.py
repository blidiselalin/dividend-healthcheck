"""Month-to-date posted dividend cash and market estimates for open holdings."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import TYPE_CHECKING

from data_ingestion.dividend_income_store import MONTH_LABELS
from data_ingestion.dividend_receipt_store import DividendReceiptStore
from data_ingestion.portfolio_store import PortfolioHolding
from services.portfolio_context import create_portfolio_context

if TYPE_CHECKING:
    from data_ingestion.models import StockDocument
    from services.portfolio_analysis_preload import PortfolioAnalysisPreload
    from services.portfolio_details_service import PortfolioDetailRow


@dataclass(frozen=True)
class CurrentMonthPaidDividends:
    """A month-to-date figure with one source for its gross and net amounts."""

    month_label: str
    through_date: date
    gross_usd: float
    net_usd: float | None
    payer_count: int
    net_is_estimate: bool = True
    scope: str = "open_holdings"
    statement_through: date | None = None
    pending_broker_gross_usd: float | None = None
    next_broker_payment_date: date | None = None

    @property
    def through_label(self) -> str:
        return f"through {self.through_date.day} {MONTH_LABELS[self.through_date.month - 1]}"

    @property
    def statement_label(self) -> str:
        if self.statement_through is None:
            return ""
        return f"Latest IBKR statement through {self.statement_through:%d %b %Y}"


def net_received_through(gross_usd: float, *, year: int) -> float | None:
    """Estimate net cash received after withholding from gross paid through today."""
    if gross_usd <= 0:
        return None
    from data_ingestion.dividend_income_store import dividend_tax_rate

    rate = dividend_tax_rate(year)
    return round(gross_usd * (1.0 - rate), 2)


def month_label_for(day: date) -> str:
    return f"{MONTH_LABELS[day.month - 1]} {day.year}"


def compute_month_received_from_holdings(
    holdings: list[PortfolioHolding],
    vector_docs: dict[str, StockDocument],
    *,
    reference_date: date,
) -> tuple[float, int]:
    """
    Estimate this month's payments from market history and journal share counts.
    """
    from services.portfolio_holding_detail_service import PortfolioHoldingDetailService

    detail = PortfolioHoldingDetailService()
    total = 0.0
    seen: set[tuple[str, date]] = set()

    for holding in holdings:
        symbol = holding.symbol.strip().upper()
        document = vector_docs.get(symbol) or vector_docs.get(holding.symbol)
        if holding.shares <= 0 or not document or not document.dividend_history:
            continue
        rows = detail.dividend_history(
            holding.symbol,
            document,
            current_shares=holding.shares,
            tracking_since=holding.dividend_tracking_since,
            prefer_stored=False,
        )
        for row in rows:
            key = (symbol, row.ex_date)
            if (
                key in seen
                or row.cash_usd <= 0
                or row.pay_date.replace(day=1) != reference_date.replace(day=1)
                or row.pay_date > reference_date
            ):
                continue
            seen.add(key)
            total += row.cash_usd

    return round(total, 2), len({key[0] for key in seen})


def receipt_totals_for_month(
    year: int,
    month: int,
    *,
    through: date | None = None,
    store: DividendReceiptStore | None = None,
    symbols: set[str] | None = None,
) -> tuple[float, int, float]:
    """Gross, distinct payers and net from one posted-receipt snapshot."""
    if symbols is not None and not symbols:
        return 0.0, 0, 0.0
    receipt_store = store or DividendReceiptStore()
    receipts = receipt_store.list_for_month(year, month, through=through, symbols=symbols)
    gross = sum(receipt.gross_usd for receipt in receipts)
    net = sum(
        receipt.net_usd
        if receipt.net_usd is not None
        else receipt.gross_usd - receipt.withholding_usd
        for receipt in receipts
    )
    return round(gross, 2), len({receipt.symbol.upper() for receipt in receipts}), round(net, 2)


def current_month_paid_dividends(
    *,
    rows: list[PortfolioDetailRow] | None = None,
    preload: PortfolioAnalysisPreload | None = None,
    reference_date: date | None = None,
) -> CurrentMonthPaidDividends | None:
    """
    Paid dividend cash for open holdings through `reference_date` (default today).

    Uses synced receipts when available, otherwise market-history estimates.
    Statement coverage is reported separately from the valuation date.
    """
    from services.portfolio_dividend_cash import (
        collect_dividend_data_warnings,
        latest_broker_statement_through,
        render_dividend_data_warnings_streamlit,
        resolve_dividend_documents,
        resolve_month_dividend_cash,
        unposted_broker_accruals,
    )

    today = reference_date or date.today()
    ctx = create_portfolio_context()
    holdings = ctx.portfolio.list_open_holdings()

    if not holdings:
        if rows is None:
            return None
        return CurrentMonthPaidDividends(
            month_label=month_label_for(today),
            through_date=today,
            gross_usd=0.0,
            net_usd=None,
            payer_count=0,
        )

    vector_docs, dividend_statuses = resolve_dividend_documents(holdings, preload)

    warnings = collect_dividend_data_warnings(
        holdings,
        vector_docs,
        dividend_statuses,
        rows=rows,
    )
    try:
        import streamlit as st

        if warnings:
            shown = st.session_state.get("_dividend_data_warnings_fp")
            fp = st.session_state.get("_portfolio_db_fingerprint", "")
            if shown != fp:
                render_dividend_data_warnings_streamlit(warnings)
                st.session_state["_dividend_data_warnings_fp"] = fp
    except ImportError:
        pass

    receipt_store = getattr(ctx, "receipts", None)
    month_cash = resolve_month_dividend_cash(
        year=today.year,
        month=today.month,
        through=today,
        holdings=holdings,
        vector_docs=vector_docs,
        receipt_store=receipt_store,
    )
    schedules = receipt_store.list_broker_dividend_schedules() if receipt_store is not None else []
    month_start = today.replace(day=1)
    open_symbols = {holding.symbol.strip().upper() for holding in holdings if holding.shares > 0}
    accruals = [
        payment
        for schedule in schedules
        if schedule.period_start <= today
        for payment in schedule.payments
        if payment.symbol in open_symbols and payment.pay_date >= month_start
    ]
    pending = []
    if accruals and receipt_store is not None:
        since = min(
            min(payment.ex_date, payment.pay_date - timedelta(days=7)) for payment in accruals
        )
        posted = receipt_store.list_posted_between(since, today, symbols=open_symbols)
        pending = unposted_broker_accruals(accruals, posted)
    pending_this_month = [
        payment.gross_usd for payment in pending if payment.pay_date.replace(day=1) == month_start
    ]
    return CurrentMonthPaidDividends(
        month_label=month_label_for(today),
        through_date=today,
        gross_usd=month_cash.gross_usd,
        net_usd=month_cash.net_usd,
        payer_count=month_cash.payer_count,
        net_is_estimate=month_cash.net_is_estimate,
        scope="open_holdings",
        statement_through=latest_broker_statement_through(schedules, as_of=today),
        pending_broker_gross_usd=round(sum(pending_this_month), 2) if pending_this_month else None,
        next_broker_payment_date=min(
            (payment.pay_date for payment in pending if payment.pay_date >= today), default=None
        ),
    )


def cached_current_month_paid_dividends(
    *,
    rows: list[PortfolioDetailRow] | None = None,
    preload: PortfolioAnalysisPreload | None = None,
    reference_date: date | None = None,
) -> CurrentMonthPaidDividends | None:
    """
    Session-scoped cache for month-to-date dividends.

    Recomputes when the portfolio DB fingerprint or calendar day changes.
    """
    try:
        import streamlit as st
    except (ImportError, AttributeError):
        return current_month_paid_dividends(
            rows=rows,
            preload=preload,
            reference_date=reference_date,
        )

    today = reference_date or date.today()
    fp = st.session_state.get("_portfolio_db_fingerprint", "")
    cache_day = st.session_state.get("_month_paid_cache_day")
    cache_fp = st.session_state.get("_month_paid_cache_fp")
    if cache_day == today.isoformat() and cache_fp == fp:
        cached = st.session_state.get("_month_paid_cache")
        if cached is not None:
            return cached
    result = current_month_paid_dividends(
        rows=rows,
        preload=preload,
        reference_date=today,
    )
    if result is not None:
        st.session_state["_month_paid_cache"] = result
        st.session_state["_month_paid_cache_day"] = today.isoformat()
        st.session_state["_month_paid_cache_fp"] = fp
    return result
