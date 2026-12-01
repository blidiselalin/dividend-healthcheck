"""
Persist and refresh the monthly deposits timeline with computed portfolio values.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

from data_ingestion.deposits_store import MonthlyDeposit
from services.ibkr_activity_parser import ImportIssue, ImportIssueLevel
from services.portfolio_monthly_valuation import (
    MonthPortfolioValuation,
    compute_monthly_portfolio_valuations,
    continuous_monthly_deposits,
    portfolio_eur_to_store,
    portfolio_inception_period,
    summarize_valuation_quality,
)

if TYPE_CHECKING:
    from services.portfolio_context import PortfolioContext

# Inputs fingerprint plus the day it was priced. Repeat imports of the same
# book skip the month-end rebuild until the next day or until trades change.
_PRICED_TIMELINE: dict[str, tuple[str, date]] = {}


def fill_missing_deposit_months(
    ctx: PortfolioContext,
    *,
    range_start: date | None = None,
    range_end: date | None = None,
) -> tuple[int, list[ImportIssue]]:
    """Insert zero-deposit rows for calendar gaps through the current month."""
    issues: list[ImportIssue] = []
    added = ctx.deposits.fill_calendar_gaps(
        range_start=range_start,
        range_end=range_end,
    )
    if added:
        months = ctx.deposits.list_deposits()
        start = min(item.period for item in months)
        end = max(item.period for item in months)
        issues.append(
            ImportIssue(
                ImportIssueLevel.INFO,
                (
                    f"Filled {added} missing calendar month(s) with zero deposits "
                    f"({start.strftime('%Y-%m')} → {end.strftime('%Y-%m')})."
                ),
                section="Deposits & Withdrawals",
            )
        )
    return added, issues


def trim_pre_inception_deposits(
    ctx: PortfolioContext,
) -> tuple[int, list[ImportIssue]]:
    """Remove monthly rows that fall before the first positive deposit month."""
    issues: list[ImportIssue] = []
    deposits = ctx.deposits.list_deposits()
    inception = portfolio_inception_period(deposits)
    if inception is None:
        return 0, issues

    removed = 0
    for item in deposits:
        if _month_start(item.period) < inception and ctx.deposits.delete_deposit(item.period_key):
            removed += 1

    if removed:
        issues.append(
            ImportIssue(
                ImportIssueLevel.INFO,
                (
                    f"Removed {removed} month(s) before portfolio inception "
                    f"({inception.strftime('%B %Y')})."
                ),
                section="Deposits & Withdrawals",
            )
        )
    return removed, issues


def _month_start(day: date) -> date:
    return date(day.year, day.month, 1)


def _timeline_scope(db_path: Path | None) -> str:
    user_id = ""
    try:
        from auth.user_context import current_user_id

        user_id = current_user_id() or ""
    except Exception:  # noqa: BLE001
        user_id = ""
    return f"{user_id}|{db_path or ''}"


def _valuation_inputs_fingerprint(ctx: PortfolioContext) -> str:
    """Hash deposit cash, journal trades, and open share counts."""
    parts: list[str] = []
    for item in ctx.deposits.list_deposits():
        parts.append(f"d:{item.period_key}:{item.deposit_eur:.2f}:{item.deposit_usd:.2f}")
    for trade in ctx.journal.list_purchases(portfolio_only=False):
        parts.append(
            f"t:{trade.id}:{trade.symbol}:{trade.purchase_date}:{trade.shares}:"
            f"{trade.price_usd}:{trade.side}"
        )
    for holding in ctx.portfolio.list_open_holdings():
        parts.append(f"h:{holding.symbol}:{holding.shares}")
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()


def backfill_monthly_portfolio_eur(
    ctx: PortfolioContext,
    *,
    db_path: Path | None = None,
    progress: Callable[[str, float], None] | None = None,
    preserve_history: bool = False,
) -> tuple[int, list[ImportIssue]]:
    """
    Write month-end portfolio € for every month from journal marks and library prices.

    Each month uses the latest available close on or before month-end; the current
    month uses the most recent library or live snapshot price per holding.
    """
    issues: list[ImportIssue] = []
    deposits = ctx.deposits.list_deposits()
    if not deposits:
        return 0, issues

    timeline = continuous_monthly_deposits(deposits, include_current_month=True)
    today = date.today()
    today_month = today.replace(day=1)
    historical = [item for item in timeline if _month_start(item.period) < today_month]
    current = [item for item in timeline if _month_start(item.period) >= today_month]
    targets = (
        [item for item in historical if item.portfolio_eur <= 0.01]
        + [item for item in current if item.period == today_month]
        if preserve_history
        else timeline
    )
    if not targets:
        return 0, issues
    historical_priced = bool(historical) and all(item.portfolio_eur > 0.01 for item in historical)
    current_priced = all(item.portfolio_eur > 0.01 for item in current)
    scope = _timeline_scope(db_path)
    fingerprint = (
        _valuation_inputs_fingerprint(ctx)
        if preserve_history or (historical_priced and current_priced)
        else ""
    )
    if (
        not preserve_history
        and historical_priced
        and current_priced
        and _PRICED_TIMELINE.get(scope) == (fingerprint, today)
    ):
        return 0, issues

    def report_valuation(message: str, fraction: float) -> None:
        if progress is not None:
            progress(message, 0.10 + 0.80 * fraction)

    valuations = compute_monthly_portfolio_valuations(
        targets,
        db_path=db_path,
        journal_service=ctx.journal_service,
        # Remote history is only needed to fill months that have no stored value.
        fetch_remote=not historical_priced,
        progress=report_valuation if progress is not None else None,
    )
    if not valuations and not any(item.portfolio_eur > 0 for item in deposits):
        return 0, issues

    if preserve_history and fingerprint != _valuation_inputs_fingerprint(ctx):
        raise RuntimeError("Portfolio changed while pricing. Refresh again to update the history.")

    updated = _save_monthly_values(
        ctx,
        deposits,
        timeline,
        targets,
        valuations,
        preserve_history=preserve_history,
        progress=progress,
    )
    quality = summarize_valuation_quality(valuations)
    if updated or quality.months_valued:
        detail = (
            f"Updated portfolio € for {updated} month(s) "
            f"({quality.months_full_coverage}/{quality.months_valued} fully priced; "
            f"library={quality.library_marks}, Stooq/Yahoo={quality.remote_marks}, "
            f"trade fallback={quality.journal_marks}). {quality.note}"
        )
        level = (
            ImportIssueLevel.WARNING
            if quality.status in {"warning", "partial", "unavailable"}
            else ImportIssueLevel.INFO
        )
        issues.append(
            ImportIssue(
                level,
                detail,
                section="Deposits & Withdrawals",
            )
        )
    if historical_priced and current_priced and not preserve_history:
        _PRICED_TIMELINE[scope] = (fingerprint, today)
    return updated, issues


def _save_monthly_values(
    ctx: PortfolioContext,
    deposits: list[MonthlyDeposit],
    timeline: list[MonthlyDeposit],
    targets: list[MonthlyDeposit],
    valuations: dict[str, MonthPortfolioValuation],
    *,
    preserve_history: bool,
    progress: Callable[[str, float], None] | None,
) -> int:
    market_rates = []
    if preserve_history:
        from services.fx_rate_service import load_eur_usd_market_series, verified_eur_per_usd
        from services.portfolio_monthly_valuation import valuation_as_of

        market_rates = load_eur_usd_market_series()

    existing_periods = {deposit.period_key for deposit in deposits}
    inserted_month = False
    updated = 0
    for index, deposit in enumerate(targets, start=1):
        if progress is not None:
            progress(
                f"Saving monthly values ({index}/{len(targets)}) — {deposit.period_key}…",
                0.90 + 0.10 * (index - 1) / len(targets),
            )
        valuation = valuations.get(deposit.period_key)
        stored = deposit.portfolio_eur if deposit.portfolio_eur > 0 else None
        target = portfolio_eur_to_store(stored=stored, valuation=valuation)
        if target is None:
            continue
        if preserve_history:
            fx = verified_eur_per_usd(
                valuation_as_of(deposit.period), timeline, market_series=market_rates
            )
            if valuation is None or fx is None or valuation.coverage < 0.5:
                continue
            target = round(valuation.portfolio_usd * fx, 2)
        if abs(deposit.portfolio_eur - target) < 0.01:
            continue
        if preserve_history:
            new_month = deposit.period_key not in existing_periods
            if ctx.deposits.save_portfolio_valuation(deposit, target, new_month=new_month):
                updated += 1
                inserted_month |= new_month
            continue
        ctx.deposits.upsert_deposit(
            year=deposit.period.year,
            month=deposit.period.month,
            label=deposit.label,
            deposit_eur=deposit.deposit_eur,
            deposit_usd=deposit.deposit_usd,
            portfolio_eur=target,
        )
        updated += 1

    if inserted_month:
        ctx.deposits.resequence_sort_order()

    return updated


def sync_monthly_portfolio_timeline(
    ctx: PortfolioContext,
    *,
    db_path: Path | None = None,
    range_start: date | None = None,
    range_end: date | None = None,
    progress: Callable[[str, float], None] | None = None,
) -> tuple[int, int, list[ImportIssue]]:
    """Ensure a continuous monthly timeline and computed portfolio € on every row."""
    issues: list[ImportIssue] = []
    if progress is not None:
        progress("Building continuous monthly timeline…", 0.0)
    _trimmed, trim_issues = trim_pre_inception_deposits(ctx)
    issues.extend(trim_issues)
    inception = portfolio_inception_period(ctx.deposits.list_deposits())
    if progress is not None:
        progress("Filling missing calendar months…", 0.05)
    months_filled, fill_issues = fill_missing_deposit_months(
        ctx,
        range_start=range_start or inception,
        range_end=range_end,
    )
    issues.extend(fill_issues)
    portfolio_updates, portfolio_issues = backfill_monthly_portfolio_eur(
        ctx, db_path=db_path, progress=progress
    )
    issues.extend(portfolio_issues)
    return months_filled, portfolio_updates, issues
