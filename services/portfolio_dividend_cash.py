"""
Canonical dividend document resolution, month cash totals, and data-gap warnings.

All portfolio dividend cash views should use this module instead of ad hoc
``load_documents`` / partial preload paths.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from math import isfinite
from typing import TYPE_CHECKING, Any

from data_ingestion.portfolio_store import PortfolioHolding

if TYPE_CHECKING:
    from data_ingestion.models import StockDocument
    from services.portfolio_analysis_preload import PortfolioAnalysisPreload
    from services.portfolio_details_service import PortfolioDetailRow
    from services.portfolio_dividend_resolve import PortfolioDividendStatus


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


def build_merged_dividend_income_records(
    *,
    store: Any | None = None,
    receipt_store: Any | None = None,
    holdings: list[PortfolioHolding] | None = None,
    preload: PortfolioAnalysisPreload | None = None,
) -> list[Any]:
    """
    Monthly dividend income for display: stored ``net_dividends`` merged with
    broker-imported receipt aggregates.

    IBKR import populates ``dividend_receipts`` and ``net_dividends`` directly —
    those rows are authoritative. Market-library recompute only fills recent months
    that are still missing after import/sync.
    """
    import calendar as cal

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
    today = date.today()
    by_key: dict[str, MonthlyNetDividend] = {
        item.period_key: item
        for item in income_store.list_dividends()
        if (item.year, item.month) <= (today.year, today.month)
    }

    def _upsert_month(year: int, month: int, gross: float, net: float | None = None) -> None:
        if gross <= 0:
            return
        key = f"{year:04d}-{month:02d}"
        if net is None:
            rate = dividend_tax_rate(year)
            net = round(gross * (1.0 - rate), 2)
            tax_rate_pct = rate * 100
        else:
            net = round(net, 2)
            tax_rate_pct = round((gross - net) / gross * 100, 2) if gross else 0.0
        existing = by_key.get(key)
        if (
            existing is not None
            and abs(existing.gross_usd - gross) <= 0.01
            and abs(existing.net_usd - net) <= 0.01
        ):
            return
        by_key[key] = MonthlyNetDividend(
            period=date(year, month, 1),
            year=year,
            month=month,
            month_label=MONTH_LABELS[month - 1],
            net_usd=net,
            tax_rate_pct=tax_rate_pct,
            gross_usd=round(gross, 2),
            tax_withheld_usd=round(gross - net, 2),
        )

    gross_totals = receipts.monthly_gross_totals(posted_cash_only=True, through=today)
    net_totals = (
        receipts.monthly_net_totals(posted_cash_only=True, through=today)
        if hasattr(receipts, "monthly_net_totals")
        else {}
    )
    for (year, month), gross in gross_totals.items():
        _upsert_month(year, month, gross, net=net_totals.get((year, month)))

    if holdings:
        docs, _ = resolve_dividend_documents(holdings, preload)
        recent_months = [(today.year, today.month)]
        if today.month == 1:
            recent_months.append((today.year - 1, 12))
        else:
            recent_months.append((today.year, today.month - 1))

        for year, month in recent_months:
            key = f"{year:04d}-{month:02d}"
            existing = by_key.get(key)
            if existing is not None and existing.gross_usd > 0:
                continue
            last_day = cal.monthrange(year, month)[1]
            through = (
                today if (year, month) == (today.year, today.month) else date(year, month, last_day)
            )
            cash = resolve_month_dividend_cash(
                year=year,
                month=month,
                through=through,
                holdings=holdings,
                vector_docs=docs,
            )
            known_net = None if getattr(cash, "net_is_estimate", True) else cash.net_usd
            _upsert_month(year, month, cash.gross_usd, net=known_net)

    return sorted(by_key.values(), key=lambda item: (item.year, item.month))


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
