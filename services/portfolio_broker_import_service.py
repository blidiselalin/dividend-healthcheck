"""
Import Interactive Brokers Activity Statement CSV into portfolio stores.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING

from data_ingestion.purchase_journal_store import BrokerFill
from services.ibkr_activity_parser import (
    IBKRActivityStatement,
    IBKRStatementMeta,
    ImportIssue,
    ImportIssueLevel,
    build_canonical_dividends,
    build_monthly_deposits,
    deposit_months_with_inflows,
    has_blocking_errors,
    statement_deposit_period,
    statement_symbol_scope,
)
from services.portfolio_clear_service import (
    clear_user_portfolio,
    restoring_portfolio_on_failure,
)
from services.portfolio_context import PortfolioContext, create_portfolio_context
from services.portfolio_import_pipeline import (
    prepare_statement,
    run_post_import_checks,
    trade_execution_key,
)
from services.portfolio_timeline_service import sync_monthly_portfolio_timeline

if TYPE_CHECKING:
    from data_ingestion.dividend_receipt_store import DividendReceiptStore

logger = logging.getLogger(__name__)

ImportProgressCallback = Callable[[str, float], None]


def _report(progress: ImportProgressCallback | None, message: str, fraction: float) -> None:
    if progress is not None:
        progress(message, fraction)


class ImportMode(str, Enum):
    MERGE = "merge"
    REPLACE = "replace"


@dataclass(frozen=True)
class ImportPreview:
    meta: IBKRStatementMeta
    position_count: int
    trade_count: int
    dividend_count: int
    deposit_month_count: int
    symbols: list[str]
    issues: list[ImportIssue]
    forex_trades_skipped: int = 0
    excluded_dividends: list[dict[str, str]] = field(default_factory=list)

    @property
    def blocking(self) -> bool:
        return has_blocking_errors(self.issues)

    @property
    def can_reconcile_positions(self) -> bool:
        return self.position_count > 0 and not any(
            issue.section == "Open Positions" and issue.level != ImportIssueLevel.INFO
            for issue in self.issues
        )


@dataclass(frozen=True)
class ImportApplyResult:
    mode: ImportMode
    holdings_upserted: int
    trades_imported: int
    dividends_imported: int
    deposits_imported: int
    symbols_touched: list[str]
    issues: list[ImportIssue]
    cleared: int | None = None
    months_filled: int = 0
    trade_rows_duplicates: int = 0
    dividend_rows_processed: int = 0
    dividend_rows_inserted: int = 0
    dividend_rows_updated: int = 0
    dividend_rows_duplicates: int = 0
    dividend_rows_rejected: int = 0
    dividend_net_imported_usd: float = 0.0
    dividend_schedule_updated: bool = False
    excluded_dividends: list[dict[str, str]] = field(default_factory=list)

    @property
    def wrote_data(self) -> bool:
        return (
            self.holdings_upserted > 0
            or self.trades_imported > 0
            or self.dividends_imported > 0
            or self.deposits_imported > 0
            or self.dividend_schedule_updated
        )

    @property
    def accepted(self) -> bool:
        return (self.wrote_data or self.trade_rows_duplicates > 0) and not has_blocking_errors(
            self.issues
        )


def preview_import(content: str | bytes) -> ImportPreview:
    statement, issues, _fingerprint = prepare_statement(content)
    symbols = sorted(statement_symbol_scope(statement))
    monthly_deposits = build_monthly_deposits(statement)
    excluded_dividends: list[dict[str, str]] = []
    from services.ibkr_activity_parser import _statement_eur_per_usd

    build_canonical_dividends(
        statement,
        eur_per_usd=_statement_eur_per_usd(statement),
        rejected_details=excluded_dividends,
    )
    return ImportPreview(
        meta=statement.meta,
        position_count=len(statement.open_positions),
        trade_count=len(statement.trades),
        dividend_count=len(statement.dividends),
        deposit_month_count=deposit_months_with_inflows(monthly_deposits),
        symbols=symbols,
        issues=issues,
        forex_trades_skipped=statement.forex_trades_skipped,
        excluded_dividends=excluded_dividends,
    )


def apply_import(
    content: str | bytes,
    *,
    mode: ImportMode,
    db_path: Path | None = None,
    progress: ImportProgressCallback | None = None,
    reconcile_positions: bool = False,
) -> ImportApplyResult:
    _report(progress, "Parsing activity statement…", 0.05)
    statement, issues, _fingerprint = prepare_statement(content)
    _report(progress, "Validating statement…", 0.10)
    if reconcile_positions and (
        mode != ImportMode.MERGE
        or not statement.open_positions
        or any(
            issue.section == "Open Positions" and issue.level != ImportIssueLevel.INFO
            for issue in issues
        )
    ):
        issues.append(
            ImportIssue(
                ImportIssueLevel.ERROR,
                "Use Merge with a complete, valid Open Positions section to reconcile holdings.",
                section="Open Positions",
            )
        )
    if has_blocking_errors(issues):
        return ImportApplyResult(
            mode=mode,
            holdings_upserted=0,
            trades_imported=0,
            dividends_imported=0,
            deposits_imported=0,
            symbols_touched=[],
            issues=issues,
        )

    from contextlib import nullcontext

    from db.connection import portfolio_transaction

    ctx = create_portfolio_context(db_path=db_path)
    recovery = (
        restoring_portfolio_on_failure(db_path=ctx.db_path)
        if mode == ImportMode.REPLACE
        else nullcontext()
    )
    with recovery, portfolio_transaction(ctx.db_path):
        result = _apply_import_body(
            content,
            statement=statement,
            issues=issues,
            mode=mode,
            ctx=ctx,
            progress=progress,
            reconcile_positions=reconcile_positions,
        )
    _report(progress, "Finalizing import…", 0.96)
    _finalize_broker_import(ctx, db_path=ctx.db_path)
    _report(progress, "Import complete", 1.0)
    return result


def _apply_import_body(  # noqa: C901
    content: str | bytes,
    *,
    statement: IBKRActivityStatement,
    issues: list[ImportIssue],
    mode: ImportMode,
    ctx: PortfolioContext,
    progress: ImportProgressCallback | None = None,
    reconcile_positions: bool = False,
) -> ImportApplyResult:
    cleared: int | None = None
    if mode == ImportMode.REPLACE:
        _report(progress, "Clearing existing portfolio data…", 0.15)
        clear_result = clear_user_portfolio(db_path=ctx.db_path, reset_session=False)
        cleared = clear_result.total_rows

    _report(progress, "Opening portfolio stores…", 0.18)
    open_symbols = {pos.symbol for pos in statement.open_positions}
    scope_symbols = statement_symbol_scope(statement)

    commission_by_symbol = _commission_totals(statement)
    holdings_upserted = 0
    trades_imported = 0
    dividends_imported = 0
    deposits_imported = 0
    deposit_conflicts: set[str] = set()
    dividend_stats = {
        "processed": 0,
        "inserted": 0,
        "updated": 0,
        "duplicates": 0,
        "rejected": 0,
        "net_usd": 0.0,
    }

    positions = statement.open_positions
    _report(progress, "Importing open positions…", 0.20)
    for index, position in enumerate(positions, start=1):
        symbol = position.symbol
        existing = next(
            (h for h in ctx.portfolio.list_holdings() if h.symbol == symbol),
            None,
        )
        ctx.portfolio.upsert_holding(
            symbol,
            shares=position.shares,
            avg_cost_per_share=position.cost_price,
            commission=commission_by_symbol.get(symbol, 0.0),
            dividends_paid=0.0
            if mode == ImportMode.REPLACE
            else (existing.dividends_paid if existing else 0.0),
        )
        holdings_upserted += 1
        if positions:
            fraction = 0.20 + (0.15 * index / len(positions))
            _report(progress, f"Imported position {symbol} ({index}/{len(positions)})", fraction)

    trades_by_lot: dict[tuple[str, date, float, str], dict[str, BrokerFill]] = defaultdict(dict)
    for trade in statement.trades:
        lot = (trade.symbol, trade.trade_date, trade.price_usd, trade.side)
        trades_by_lot[lot][trade_execution_key(trade)] = (
            trade.quantity,
            trade.commission_usd,
            trade.realized_pnl_usd,
        )

    trade_rows_duplicates = statement.duplicate_trade_rows
    processed_trades = 0
    _report(progress, "Importing stock trades…", 0.38)
    for (symbol, trade_date, price, side), fills in trades_by_lot.items():
        added, conflict = ctx.journal.sync_broker_fills(
            symbol, trade_date, price, side=side, fills=fills
        )
        trades_imported += added
        if conflict:
            issues.append(
                ImportIssue(
                    ImportIssueLevel.WARNING,
                    f"{symbol} {trade_date.isoformat()} {side} at ${price:,.2f} may overlap "
                    "a journal lot already on file. Review the saved lot and the executions.",
                    section="Trades",
                )
            )
        else:
            trade_rows_duplicates += len(fills) - added
        processed_trades += len(fills)
        count = len(statement.trades)
        _report(
            progress,
            f"Processed trade {symbol} ({processed_trades}/{count})",
            0.38 + (0.11 * processed_trades / count),
        )

    _sync_opening_balance_lots(ctx, statement)

    _report(progress, "Importing dividends…", 0.51)
    from services.ibkr_activity_parser import _statement_eur_per_usd
    from services.portfolio_import_pipeline import content_fingerprint

    dividend_fx = _statement_eur_per_usd(statement)

    source_file_hash = content_fingerprint(content)

    excluded_dividends: list[dict[str, str]] = []
    canonical_dividends, rejected_rows = build_canonical_dividends(
        statement,
        eur_per_usd=dividend_fx,
        rejected_details=excluded_dividends,
    )
    dividend_stats["rejected"] = rejected_rows

    for index, dividend in enumerate(canonical_dividends, start=1):
        if mode == ImportMode.MERGE and dividend.symbol not in scope_symbols:
            continue
        dividend_stats["processed"] += 1
        outcome = ctx.receipts.upsert_broker_receipt(
            symbol=dividend.symbol,
            ex_date=dividend.pay_date,
            pay_date=dividend.pay_date,
            per_share_usd=dividend.per_share_usd,
            shares_held=dividend.shares_held,
            gross_usd=dividend.gross_usd,
            withholding_usd=dividend.withholding_usd,
            net_usd=dividend.net_usd,
            dedup_key=dividend.dedup_key,
            broker_account=dividend.broker_account,
            broker_transaction_id=dividend.broker_transaction_id,
            source_file_hash=source_file_hash,
            source_row_number=dividend.source_row_number,
            dividend_type=dividend.dividend_type,
            description=dividend.description,
            currency=dividend.currency,
        )
        if outcome == "added":
            dividends_imported += 1
            dividend_stats["inserted"] += 1
            dividend_stats["net_usd"] += dividend.net_usd
        elif outcome == "updated":
            dividends_imported += 1
            dividend_stats["updated"] += 1
        elif outcome == "duplicate":
            dividend_stats["duplicates"] += 1
        if canonical_dividends:
            fraction = 0.51 + (0.07 * index / len(canonical_dividends))
            _report(
                progress,
                f"Processed dividend {dividend.symbol} ({index}/{len(canonical_dividends)})",
                fraction,
            )

    from services.dividend_receipt_dedup_service import reconcile_dividend_receipts

    reconcile_dividend_receipts(ctx.receipts)
    schedule_updated = save_dividend_schedule(ctx.receipts, statement)

    _report(progress, "Updating dividend totals on holdings…", 0.60)
    for symbol in open_symbols:
        total = ctx.receipts.total_for_symbol(symbol, posted_cash_only=True)
        ctx.portfolio.set_dividends_paid(symbol, total)

    monthly_deposits = build_monthly_deposits(
        statement,
        include_zero_months=(mode == ImportMode.REPLACE),
    )
    base_currency = (statement.meta.base_currency or "USD").strip().upper()
    statement_fx = statement.deposits_fx_eur_per_usd
    if not statement_fx and base_currency == "USD":
        statement_fx = statement.fx_rates.get("EUR")
    if mode == ImportMode.MERGE:
        issues.extend(_deposit_overlap_issues(ctx, monthly_deposits))
    deposits_start = 0.63
    timeline_start, timeline_end = 0.70, 0.92
    _report(progress, "Importing monthly deposits…", deposits_start)
    if monthly_deposits:
        for index, month_deposit in enumerate(monthly_deposits, start=1):
            if mode == ImportMode.MERGE:
                outcome = ctx.deposits.merge_deposit(
                    year=month_deposit.year,
                    month=month_deposit.month,
                    label=month_deposit.label,
                    deposit_eur=month_deposit.deposit_eur,
                    deposit_usd=month_deposit.deposit_usd,
                    portfolio_eur=month_deposit.portfolio_eur,
                    native_eur=month_deposit.native_eur,
                    native_usd=month_deposit.native_usd,
                    eur_per_usd=statement_fx,
                )
                if outcome in {"added", "updated"}:
                    deposits_imported += 1
                elif outcome == "conflict":
                    deposit_conflicts.add(f"{month_deposit.year:04d}-{month_deposit.month:02d}")
                    issues.append(
                        ImportIssue(
                            ImportIssueLevel.WARNING,
                            f"{month_deposit.label}: the existing and imported deposit amounts "
                            "conflict across currencies. Existing deposit amounts were preserved; "
                            "compare the original statements before changing them.",
                            section="Deposits & Withdrawals",
                        )
                    )
            else:
                ctx.deposits.upsert_deposit(
                    year=month_deposit.year,
                    month=month_deposit.month,
                    label=month_deposit.label,
                    deposit_eur=month_deposit.deposit_eur,
                    deposit_usd=month_deposit.deposit_usd,
                    portfolio_eur=month_deposit.portfolio_eur,
                )
                deposits_imported += 1
            fraction = deposits_start + (timeline_start - deposits_start) * (
                index / len(monthly_deposits)
            )
            _report(
                progress,
                f"Importing deposits ({index}/{len(monthly_deposits)})…",
                fraction,
            )
        ctx.deposits.resequence_sort_order()

    def report_timeline(message: str, fraction: float) -> None:
        _report(progress, message, timeline_start + (timeline_end - timeline_start) * fraction)

    months_filled, _portfolio_updates, timeline_issues = sync_monthly_portfolio_timeline(
        ctx,
        db_path=ctx.db_path,
        progress=report_timeline if progress is not None else None,
    )
    issues.extend(timeline_issues)

    _report(progress, "Syncing monthly dividend totals…", timeline_end)
    _sync_monthly_net_from_receipts(ctx)
    if reconcile_positions:
        missing_broker_symbols = {
            row.symbol
            for row in ctx.journal.list_purchases(portfolio_only=False)
            if row.source in {"ibkr", "ibkr-open"}
        } - open_symbols
        closed = []
        for holding in ctx.portfolio.list_open_holdings():
            if holding.symbol in missing_broker_symbols and ctx.portfolio.drop_holding(
                holding.symbol
            ):
                closed.append(holding.symbol)
        if closed:
            issues.append(
                ImportIssue(
                    ImportIssueLevel.INFO,
                    "Removed from open holdings using the current IBKR snapshot: "
                    + ", ".join(sorted(closed)),
                    section="Holdings reconciliation",
                )
            )
    elif mode == ImportMode.MERGE and open_symbols:
        from services.portfolio_open_holdings import reconcile_closed_holdings

        sold_symbols = {trade.symbol for trade in statement.trades if trade.side == "sell"}
        closure_candidates = sold_symbols - open_symbols
        if closure_candidates:
            reconcile_closed_holdings(db_path=ctx.db_path, symbols=closure_candidates)
    issues.extend(_holdings_journal_consistency_issues(ctx, open_symbols))
    issues.extend(
        run_post_import_checks(ctx, statement, import_mode=mode, conflict_periods=deposit_conflicts)
    )

    logger.info(
        "IBKR import (%s): holdings=%d trades=%d dividends=%d deposits=%d symbols=%d",
        mode.value,
        holdings_upserted,
        trades_imported,
        dividends_imported,
        deposits_imported,
        len(scope_symbols),
    )
    return ImportApplyResult(
        mode=mode,
        holdings_upserted=holdings_upserted,
        trades_imported=trades_imported,
        dividends_imported=dividends_imported,
        deposits_imported=deposits_imported,
        symbols_touched=sorted(scope_symbols),
        issues=issues,
        cleared=cleared,
        months_filled=months_filled,
        trade_rows_duplicates=trade_rows_duplicates,
        dividend_rows_processed=dividend_stats["processed"],
        dividend_rows_inserted=dividend_stats["inserted"],
        dividend_rows_updated=dividend_stats["updated"],
        dividend_rows_duplicates=dividend_stats["duplicates"],
        dividend_rows_rejected=dividend_stats["rejected"],
        dividend_net_imported_usd=round(dividend_stats["net_usd"], 2),
        excluded_dividends=excluded_dividends,
        dividend_schedule_updated=schedule_updated,
    )


def save_dividend_schedule(
    receipts: DividendReceiptStore, statement: IBKRActivityStatement
) -> bool:
    """Save remaining accruals as scheduled amounts, separate from cash receipts."""
    from data_ingestion.dividend_receipt_store import DividendReceipt
    from services.ibkr_activity_parser import (
        IBKRDividendAccrual,
        _statement_eur_per_usd,
        parse_statement_period,
    )

    period = parse_statement_period(statement.meta.period or "")
    if period is None or not statement.has_dividend_accruals_section:
        return False

    start, end = period
    account = (statement.meta.account or "").strip()
    fx = _statement_eur_per_usd(statement)
    balances: dict[tuple[str, date, date, str], list[IBKRDividendAccrual]] = defaultdict(list)
    for row in statement.dividend_accruals:
        if row.pay_date > end and (row.currency == "USD" or (row.currency == "EUR" and fx)):
            balances[(row.symbol, row.ex_date, row.pay_date, row.currency)].append(row)

    payments = []
    for (symbol, ex_date, pay_date, currency), rows in balances.items():
        usd_scale = 1.0 / fx if currency == "EUR" and fx else 1.0
        gross = round(sum(row.gross for row in rows) * usd_scale, 2)
        shares = sum(row.shares for row in rows)
        if gross <= 0 or shares <= 0:
            continue
        net = round(sum(row.net for row in rows) * usd_scale, 2)
        payments.append(
            DividendReceipt(
                symbol=symbol,
                ex_date=ex_date,
                pay_date=pay_date,
                per_share_usd=round(gross / shares, 6),
                shares_held=shares,
                gross_usd=gross,
                net_usd=net,
            )
        )

    return receipts.save_broker_dividend_schedule(
        account=account,
        period_start=start,
        period_end=end,
        payments=payments,
        updated_events={(symbol, ex_date) for symbol, ex_date, _, _ in balances},
    )


def _deposit_overlap_issues(
    ctx: object,
    monthly_deposits: list[object],
) -> list[ImportIssue]:
    """Warn when merge would touch deposit months that already exist on file."""
    from services.ibkr_activity_parser import ImportIssue, ImportIssueLevel

    deposits = getattr(ctx, "deposits", None)
    if deposits is None or not monthly_deposits:
        return []

    incoming_keys = {
        (item.year, item.month)
        for item in monthly_deposits
        if item.deposit_eur > 0.01 or item.deposit_usd > 0.01
    }
    if not incoming_keys:
        return []

    existing_keys = {
        (item.period.year, item.period.month)
        for item in deposits.list_deposits()
        if item.deposit_eur > 0.01 or item.deposit_usd > 0.01
    }
    overlap = incoming_keys & existing_keys
    if not overlap:
        return []

    months = ", ".join(f"{year}-{month:02d}" for year, month in sorted(overlap))
    years = sorted({year for year, _month in overlap})
    year_hint = (
        f" For {years[0]}, import statements oldest → newest; "
        "overlapping months keep the larger or combined total."
        if len(years) == 1
        else " Import statements oldest → newest per year."
    )
    return [
        ImportIssue(
            ImportIssueLevel.INFO,
            (
                f"Deposit months already on file ({months}) will be checked for overlap; "
                "conflicting amounts require review."
                f"{year_hint}"
            ),
            section="Deposits & Withdrawals",
        )
    ]


def _journal_net_shares(journal: object, symbol: str) -> float:
    purchases = [
        row
        for row in journal.list_purchases(portfolio_only=False)
        if row.symbol == symbol and row.source != "ibkr-open"
    ]
    buy = sum(float(row.shares or 0.0) for row in purchases if row.side != "sell")
    sell = sum(float(row.shares or 0.0) for row in purchases if row.side == "sell")
    return round(buy - sell, 4)


def _sync_opening_balance_lots(ctx: object, statement: IBKRActivityStatement) -> None:
    """
    Add pre-period share balance when IBKR open positions exceed net imported trades.

    Activity statements list in-period trades only; the open-position snapshot can
    include shares bought before the statement window. Stale ``ibkr-open`` rows for
    symbols touched by this statement are cleared first so merge re-imports do not
    keep opening lots from an earlier file.
    """
    journal = getattr(ctx, "journal", None)
    if journal is None:
        return

    existing_opening_dates: dict[str, date] = {}
    for row in journal.list_purchases(portfolio_only=False):
        if row.source == "ibkr-open":
            existing_opening_dates[row.symbol] = min(
                existing_opening_dates.get(row.symbol, row.purchase_date), row.purchase_date
            )

    # A statement with no open position for a symbol cannot tell us its earlier
    # opening balance; retain those lots for its historical valuation.
    for symbol in {position.symbol for position in statement.open_positions}:
        journal.delete_for_symbol(symbol, source="ibkr-open")

    if not statement.open_positions:
        return

    period = statement_deposit_period(statement)
    lot_date = period[0] if period else date.today()

    for position in statement.open_positions:
        symbol = position.symbol
        net = _journal_net_shares(journal, symbol)
        diff = round(position.shares - net, 4)
        if diff <= 0.01:
            continue
        journal.add_purchase(
            symbol,
            min(lot_date, existing_opening_dates.get(symbol, lot_date)),
            position.cost_price,
            shares=diff,
            commission_usd=0.0,
            side="buy",
            source="ibkr-open",
        )


def _holdings_journal_consistency_issues(ctx: object, open_symbols: set[str]) -> list[ImportIssue]:
    """Explain estimated opening shares and warn when the effective ledger still differs."""
    from services.ibkr_activity_parser import ImportIssue, ImportIssueLevel

    portfolio = getattr(ctx, "portfolio", None)
    journal_service = getattr(ctx, "journal_service", None)
    if portfolio is None or journal_service is None or not open_symbols:
        return []

    journal = journal_service.journal
    records = journal.list_purchases(portfolio_only=False)
    holdings = {holding.symbol: holding for holding in portfolio.list_holdings()}

    issues: list[ImportIssue] = []
    for symbol in sorted(open_symbols):
        holding = holdings.get(symbol)
        if holding is None:
            continue
        net = _journal_net_shares(journal, symbol)
        opening = [row for row in records if row.symbol == symbol and row.source == "ibkr-open"]
        opening_shares = sum(float(row.shares or 0.0) for row in opening)
        effective_net = round(net + opening_shares, 4)
        if abs(holding.shares - effective_net) > 0.05:
            issues.append(
                ImportIssue(
                    ImportIssueLevel.WARNING,
                    (
                        f"{symbol}: open position shows {holding.shares:g} shares but "
                        f"the valuation ledger including estimated opening shares nets to "
                        f"{effective_net:g}. Review the statement and transaction history."
                    ),
                    section="Open Positions",
                )
            )
        elif opening_shares > 0.01:
            first_date = min(row.purchase_date for row in opening).isoformat()
            issues.append(
                ImportIssue(
                    ImportIssueLevel.WARNING if net < -0.05 else ImportIssueLevel.INFO,
                    (
                        f"{symbol}: imported trades net to {net:g} shares; "
                        f"the valuation includes {opening_shares:g} estimated opening shares "
                        f"from {first_date} to match the {holding.shares:g}-share position. "
                        "Their acquisition date is unverified; review missing trades "
                        "or corporate actions."
                    ),
                    section="Open Positions",
                )
            )
    return issues


def _commission_totals(statement: IBKRActivityStatement) -> dict[str, float]:
    totals: dict[str, float] = defaultdict(float)
    for trade in statement.trades:
        totals[trade.symbol] += trade.commission_usd
    return {symbol: round(amount, 2) for symbol, amount in totals.items()}


def _sync_monthly_net_from_receipts(ctx: object) -> int:
    from services.portfolio_dividend_sync_service import _sync_monthly_net_from_receipts

    return _sync_monthly_net_from_receipts(ctx)


def _finalize_broker_import(ctx: object, *, db_path: Path | None) -> None:
    """Refresh derived stores after broker import without wiping the UI snapshot."""
    try:
        from services.portfolio_session import invalidate_holdings_cache

        invalidate_holdings_cache()
    except ImportError:
        pass

    try:
        from services.portfolio_vector_sync import sync_portfolio_to_vector_db

        sync_portfolio_to_vector_db(enrich_missing=False, db_path=db_path)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Portfolio vector sync after IBKR import failed: %s", exc)

    try:
        portfolio = getattr(ctx, "portfolio", None)
        if portfolio is not None and hasattr(portfolio, "list_holdings"):
            logger.debug(
                "IBKR import finalized with %d holdings in database",
                len(portfolio.list_holdings()),
            )
    except Exception:  # noqa: S110
        pass
