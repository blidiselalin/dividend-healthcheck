"""
Auto-sync dividend cash received into persistent storage and monthly net totals.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Callable

from data_ingestion.models import StockDocument
from services.portfolio_context import create_portfolio_context

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DividendSyncStats:
    holdings_scanned: int
    receipts_added: int
    receipts_updated: int
    symbols_updated: int
    monthly_periods: int
    pay_dates_corrected: int = 0


def _load_documents(
    symbols: list[str],
    *,
    fetch_remote: bool = False,
) -> dict[str, StockDocument | None]:
    from services.portfolio_dividend_resolve import load_resolved_portfolio_documents

    docs, _statuses = load_resolved_portfolio_documents(symbols, fetch_remote=fetch_remote)
    return docs


def maybe_sync_received_dividends(
    *,
    force: bool = False,
    db_path: Path | None = None,
    symbols: list[str] | None = None,
    fetch_nasdaq: bool | None = None,
    fetch_remote: bool | None = None,
    progress_callback: Callable[[float, str], None] | None = None,
) -> DividendSyncStats | None:
    """
    Sync paid dividends when stale or forced (skips work on every app rerun).

    Returns None when skipped.
    """
    if not force:
        try:
            from services.portfolio_ui_cache import should_sync_dividends_on_startup

            if not should_sync_dividends_on_startup():
                logger.debug("Dividend sync skipped (recently completed)")
                return None
        except Exception:  # noqa: S110
            pass
    if fetch_remote is None:
        fetch_remote = fetch_nasdaq if fetch_nasdaq is not None else force
    stats = sync_received_dividends(
        db_path=db_path,
        symbols=symbols,
        fetch_remote=fetch_remote,
        **({"progress_callback": progress_callback} if progress_callback else {}),
    )
    try:
        from services.portfolio_ui_cache import mark_dividend_sync_completed

        mark_dividend_sync_completed()
    except Exception:  # noqa: S110
        pass
    return stats


def sync_received_dividends(
    *,
    db_path: Path | None = None,
    symbols: list[str] | None = None,
    fetch_remote: bool = False,
    fetch_nasdaq: bool | None = None,  # deprecated alias for fetch_remote
    progress_callback: Callable[[float, str], None] | None = None,
) -> DividendSyncStats:
    """
    Sync dividend history for current holdings and refresh confirmed cash totals.

    Market-library rows are stored as estimates, with Nasdaq payment dates when
    available and share counts from the purchase journal when present. They do not
    count as broker-confirmed cash. Stored receipts are reconciled so pay/ex dates
    match Yahoo-style calendars.

    Remote Yahoo/Nasdaq lookups are off by default so background sync does not
    block on live network calls; pass ``fetch_remote=True`` for explicit refresh.
    """
    if fetch_nasdaq is not None:
        fetch_remote = fetch_nasdaq
    from services.dividend_payment_dates import (
        clear_nasdaq_payment_cache,
        reconcile_receipt_dates,
    )

    ctx = create_portfolio_context(db_path=db_path)
    holdings = ctx.portfolio.list_open_holdings()
    if symbols:
        wanted = {symbol.strip().upper() for symbol in symbols}
        holdings = [holding for holding in holdings if holding.symbol in wanted]
    if not holdings:
        return DividendSyncStats(0, 0, 0, 0, 0)

    clear_nasdaq_payment_cache()
    documents = _load_documents([holding.symbol for holding in holdings], fetch_remote=fetch_remote)
    today = date.today()

    for holding in holdings:
        symbol = holding.symbol.strip().upper()
        document = documents.get(symbol) or documents.get(holding.symbol)
        if document is not None:
            documents[symbol] = document

    reconcile_stats = reconcile_receipt_dates(
        ctx,
        holdings,
        documents,
        fetch_nasdaq=fetch_remote,
        reference_date=today,
    )

    added = 0
    updated_symbols = 0
    for index, holding in enumerate(holdings, start=1):
        symbol = holding.symbol.strip().upper()
        document = documents.get(symbol)
        rows = ctx.detail.dividend_history(
            symbol,
            document,
            current_shares=holding.shares,
            tracking_since=holding.dividend_tracking_since,
            prefer_stored=False,
        )
        symbol_added = 0
        for row in rows:
            if row.pay_date > today:
                continue
            outcome = ctx.receipts.sync_receipt(
                symbol,
                ex_date=row.ex_date,
                pay_date=row.pay_date,
                per_share_usd=row.per_share_usd,
                shares_held=row.shares_held,
                gross_usd=row.cash_usd,
            )
            if outcome == "added":
                added += 1
                symbol_added += 1

        total = ctx.receipts.total_for_symbol(symbol, posted_cash_only=True)
        ctx.portfolio.set_dividends_paid(symbol, total)
        if symbol_added or total > 0:
            updated_symbols += 1
        if progress_callback:
            progress_callback(
                0.1 + 0.8 * index / len(holdings),
                f"Checked dividends {symbol} ({index}/{len(holdings)})",
            )

    monthly_periods = _sync_monthly_net_from_receipts(ctx)
    logger.info(
        "Dividend sync: holdings=%d receipts_added=%d receipts_updated=%d "
        "pay_date_fixes=%d symbols=%d months=%d",
        len(holdings),
        added,
        reconcile_stats.receipts_updated,
        reconcile_stats.pay_dates_corrected,
        updated_symbols,
        monthly_periods,
    )
    return DividendSyncStats(
        holdings_scanned=len(holdings),
        receipts_added=added,
        receipts_updated=reconcile_stats.receipts_updated,
        symbols_updated=updated_symbols,
        monthly_periods=monthly_periods,
        pay_dates_corrected=reconcile_stats.pay_dates_corrected,
    )


def _sync_monthly_net_from_receipts(ctx: Any) -> int:
    from data_ingestion.dividend_income_store import dividend_tax_rate

    broker_gross = ctx.receipts.monthly_gross_totals(posted_cash_only=True)
    broker_net = ctx.receipts.monthly_net_totals(posted_cash_only=True)
    computed_gross = ctx.receipts.monthly_gross_totals(computed_only=True)
    keys = sorted(set(broker_gross) | set(broker_net) | set(computed_gross))
    if not keys:
        return 0

    for year, month in keys:
        key = (year, month)
        if key in broker_gross or key in broker_net:
            gross = broker_gross.get(key, 0.0)
            net = broker_net.get(key)
        else:
            gross = computed_gross.get(key, 0.0)
            net = None
            if gross > 0:
                rate = dividend_tax_rate(year)
                net = round(gross * (1.0 - rate), 2)
        if net is None and gross > 0:
            rate = dividend_tax_rate(year)
            net = round(gross * (1.0 - rate), 2)
        has_broker_receipt = key in broker_gross or key in broker_net
        if not has_broker_receipt and gross <= 0 and (net is None or net <= 0):
            continue
        if net is None:
            net = 0.0
        ctx.dividends.upsert_monthly_total(year, month, gross_usd=gross, net_usd=net)
    return len(keys)
