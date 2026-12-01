"""
Current-month dividend cash already paid (gross from receipts, net after tax when synced).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING

from data_ingestion.dividend_income_store import MONTH_LABELS
from data_ingestion.dividend_receipt_store import DividendReceiptStore
from data_ingestion.portfolio_store import PortfolioHolding
from services.portfolio_context import create_portfolio_context
from services.portfolio_dividend_calendar import build_portfolio_dividend_calendar

if TYPE_CHECKING:
    from data_ingestion.models import StockDocument
    from services.portfolio_analysis_preload import PortfolioAnalysisPreload
    from services.portfolio_details_service import PortfolioDetailRow


@dataclass(frozen=True)
class CurrentMonthPaidDividends:
    """Dividend cash received in the current calendar month (paid through today)."""

    month_label: str
    through_date: date
    gross_usd: float
    net_usd: float | None
    payer_count: int
    net_is_estimate: bool = True
    scope: str = "open_holdings"

    @property
    def through_label(self) -> str:
        return f"through {self.through_date.day} {MONTH_LABELS[self.through_date.month - 1]}"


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
    Gross cash received this month through `reference_date`.

    Per holding: imported ``dividend_receipts`` for the month win; otherwise library
    history with journal share counts.
    """
    from services.portfolio_holding_detail_service import PortfolioHoldingDetailService

    detail = PortfolioHoldingDetailService()
    total = 0.0
    seen: set[tuple[str, str, float]] = set()

    for holding in holdings:
        document = vector_docs.get(holding.symbol.upper()) or vector_docs.get(holding.symbol)
        stored = detail.stored_dividend_history(holding.symbol)
        month_stored = [
            row
            for row in stored
            if row.pay_date.year == reference_date.year
            and row.pay_date.month == reference_date.month
            and row.pay_date <= reference_date
            and (
                holding.dividend_tracking_since is None
                or row.pay_date >= holding.dividend_tracking_since
            )
        ]
        if month_stored:
            rows = month_stored
        elif document and document.dividend_history:
            rows = detail.dividend_history(
                holding.symbol,
                document,
                current_shares=holding.shares,
                tracking_since=holding.dividend_tracking_since,
                prefer_stored=False,
            )
            rows = [
                row
                for row in rows
                if row.pay_date.year == reference_date.year
                and row.pay_date.month == reference_date.month
                and row.pay_date <= reference_date
            ]
        else:
            continue

        for row in rows:
            key = (
                holding.symbol.upper(),
                row.ex_date.isoformat(),
                round(row.per_share_usd, 6),
            )
            if key in seen:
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

    Uses synced receipts when available, otherwise live compute from resolved library
    history (Yahoo-aligned pay dates). Falls back to the dividend calendar when docs
    are unavailable.
    """
    from services.portfolio_dividend_cash import (
        collect_dividend_data_warnings,
        render_dividend_data_warnings_streamlit,
        resolve_dividend_documents,
        resolve_month_dividend_cash,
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

    month_cash = resolve_month_dividend_cash(
        year=today.year,
        month=today.month,
        through=today,
        holdings=holdings,
        vector_docs=vector_docs,
        receipt_store=getattr(ctx, "receipts", None),
    )
    gross, payer_count, net = (
        month_cash.gross_usd,
        month_cash.payer_count,
        month_cash.net_usd,
    )
    net_is_estimate = month_cash.net_is_estimate
    if gross <= 0 and rows and preload:
        row_dates = {row.ticker: (row.ex_dividend_date, row.dividend_pay_date) for row in rows}
        calendar = build_portfolio_dividend_calendar(
            holdings,
            vector_docs=vector_docs,
            stock_data=preload.stock_data,
            row_dates=row_dates,
            reference_date=today,
        )
        fallback_gross = calendar.current_month.received_cash
        if fallback_gross > 0:
            gross = fallback_gross
            payer_count = calendar.current_month.received_payer_count
            net = net_received_through(gross, year=today.year)
            net_is_estimate = True

    return CurrentMonthPaidDividends(
        month_label=month_label_for(today),
        through_date=today,
        gross_usd=gross,
        net_usd=net,
        payer_count=payer_count,
        net_is_estimate=net_is_estimate,
        scope="open_holdings",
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
