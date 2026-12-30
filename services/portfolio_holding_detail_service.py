"""
Per-holding purchase and dividend cash history for the Holdings drill-down panel.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Any

import pandas as pd

from data_ingestion.portfolio_store import PortfolioStore
from services.dividend_payment_dates import payment_date_for_record
from services.portfolio_purchase_journal_service import (
    EstimatedPurchaseLot,
    PortfolioPurchaseJournalService,
)
from utils.dividend_amounts import normalize_payment_amount

if TYPE_CHECKING:
    from data_ingestion.models import DividendRecord, StockDocument


def _cash_date(record: DividendRecord) -> date:
    return payment_date_for_record(record)


def shares_as_of(
    lots: list[EstimatedPurchaseLot],
    as_of: date,
    *,
    fallback_shares: float,
) -> float:
    """Shares owned on or before the given date (from journal lots; sells reduce balance)."""
    if not lots:
        return fallback_shares
    owned = sum(lot.estimated_shares for lot in lots if lot.purchase_date <= as_of)
    return max(owned, 0.0) if owned != 0 else 0.0


@dataclass(frozen=True)
class HoldingPurchaseRow:
    purchase_date: date
    label: str
    price_usd: float
    estimated_shares: float
    estimated_cost_usd: float
    cumulative_shares: float


@dataclass(frozen=True)
class HoldingDividendRow:
    ex_date: date
    pay_date: date
    per_share_usd: float
    shares_held: float
    cash_usd: float
    source: str = "stored total — original source unknown"
    net_usd: float | None = None


@dataclass(frozen=True)
class HoldingDetailSummary:
    symbol: str
    purchase_count: int
    total_estimated_cost_usd: float
    dividend_payment_count: int
    total_dividend_cash_usd: float
    uses_journal_shares: bool
    dividend_source: str = "stored total — original source unknown"


class PortfolioHoldingDetailService:
    """Build purchase and dividend histories for one portfolio symbol."""

    def __init__(
        self,
        journal: PortfolioPurchaseJournalService | None = None,
        portfolio: PortfolioStore | None = None,
        receipts: Any | None = None,
    ) -> None:
        self._receipts: Any
        if journal is None and portfolio is None and receipts is None:
            from services.portfolio_context import create_portfolio_context

            ctx = create_portfolio_context()
            self.journal = ctx.journal_service
            self.portfolio = ctx.portfolio
            self._receipts = ctx.receipts
        else:
            self.journal = journal or PortfolioPurchaseJournalService()
            self.portfolio = portfolio or PortfolioStore(seed=False)
            self._receipts = receipts

    def _receipt_store(self) -> Any:
        if self._receipts is not None:
            return self._receipts
        from data_ingestion.dividend_receipt_store import DividendReceiptStore

        return DividendReceiptStore(db_path=self.portfolio.db_path)

    def estimated_lots_for_symbol(self, symbol: str) -> list[EstimatedPurchaseLot]:
        return [
            lot
            for lot in self.journal.build_estimated_lots(include_closed=True)
            if lot.symbol == symbol
        ]

    def purchase_history(self, symbol: str) -> list[HoldingPurchaseRow]:
        lots = sorted(
            self.estimated_lots_for_symbol(symbol),
            key=lambda lot: lot.purchase_date,
        )
        cumulative = 0.0
        rows: list[HoldingPurchaseRow] = []
        for lot in lots:
            cumulative += lot.estimated_shares
            rows.append(
                HoldingPurchaseRow(
                    purchase_date=lot.purchase_date,
                    label=lot.label,
                    price_usd=lot.price_usd,
                    estimated_shares=lot.estimated_shares,
                    estimated_cost_usd=lot.estimated_value_usd,
                    cumulative_shares=round(cumulative, 4),
                )
            )
        return rows

    def stored_dividend_history(self, symbol: str) -> list[HoldingDividendRow]:
        store = self._receipt_store()
        symbols = {symbol.strip().upper()}
        today = date.today()
        posted = store.list_posted_between(date.min, today, symbols=symbols)
        receipts = posted or store.list_posted_between(
            date.min, today, symbols=symbols, computed_only=True
        )
        return [
            HoldingDividendRow(
                ex_date=receipt.ex_date,
                pay_date=receipt.pay_date,
                per_share_usd=receipt.per_share_usd,
                shares_held=receipt.shares_held,
                cash_usd=receipt.gross_usd,
                source="posted receipt" if posted else "market-history estimate",
                net_usd=receipt.net_usd if posted else None,
            )
            for receipt in receipts
        ]

    def posted_gross_by_symbol(self, symbols: set[str]) -> dict[str, float]:
        """Return gross posted cash through today, with keys only for symbols with receipts."""
        normalized = {symbol.strip().upper() for symbol in symbols if symbol.strip()}
        if not normalized:
            return {}
        totals: dict[str, float] = defaultdict(float)
        for receipt in self._receipt_store().list_posted_between(
            date.min, date.today(), symbols=normalized
        ):
            totals[receipt.symbol] += receipt.gross_usd
        return {symbol: round(gross, 2) for symbol, gross in totals.items()}

    def dividend_history(
        self,
        symbol: str,
        document: StockDocument | None,
        *,
        current_shares: float,
        tracking_since: date | None = None,
        prefer_stored: bool = True,
    ) -> list[HoldingDividendRow]:
        """
        Posted dividend receipts or market-history estimates for one holding.

        When ``prefer_stored`` is True (default for UI), broker-imported and synced
        ``dividend_receipts`` are authoritative. Market-library history is used only
        when no stored receipts exist. Tracking start applies only to estimates.
        """
        if prefer_stored:
            stored = self.stored_dividend_history(symbol)
            if stored:
                if tracking_since is not None:
                    stored = [
                        row
                        for row in stored
                        if row.source == "posted receipt" or row.pay_date >= tracking_since
                    ]
                if stored:
                    return stored

        if not document or not document.dividend_history:
            return []

        records = list(document.dividend_history)
        lots = self.estimated_lots_for_symbol(symbol)
        fallback = current_shares if not lots else 0.0

        rows: list[HoldingDividendRow] = []
        for record in sorted(records, key=lambda r: r.ex_date):
            pay = _cash_date(record)
            if not lots and tracking_since and pay < tracking_since:
                continue
            held = shares_as_of(lots, record.ex_date, fallback_shares=fallback)
            if held <= 0:
                continue
            per_share = normalize_payment_amount(
                float(record.amount),
                records,
                document,
                None,
            )
            cash = round(held * per_share, 2)
            rows.append(
                HoldingDividendRow(
                    ex_date=record.ex_date,
                    pay_date=pay,
                    per_share_usd=per_share,
                    shares_held=round(held, 4),
                    cash_usd=cash,
                    source="market-history estimate",
                )
            )
        return rows

    def summarize(
        self,
        symbol: str,
        document: StockDocument | None,
        *,
        current_shares: float,
        tracking_since: date | None = None,
    ) -> HoldingDetailSummary:
        purchases = self.purchase_history(symbol)
        dividends = self.dividend_history(
            symbol,
            document,
            current_shares=current_shares,
            tracking_since=tracking_since,
            prefer_stored=True,
        )
        return HoldingDetailSummary(
            symbol=symbol,
            purchase_count=len(purchases),
            total_estimated_cost_usd=round(sum(row.estimated_cost_usd for row in purchases), 2),
            dividend_payment_count=len(dividends),
            total_dividend_cash_usd=round(sum(row.cash_usd for row in dividends), 2),
            uses_journal_shares=bool(purchases),
            dividend_source=(
                dividends[0].source
                if dividends and all(row.source == dividends[0].source for row in dividends)
                else "mixed sources"
                if dividends
                else "none"
            ),
        )

    def purchases_dataframe(self, symbol: str) -> pd.DataFrame:
        rows = self.purchase_history(symbol)
        if not rows:
            return pd.DataFrame(
                columns=[
                    "Date",
                    "Side",
                    "Price $",
                    "Shares",
                    "Cost $",
                    "Cumulative shares",
                ]
            )
        return pd.DataFrame(
            [
                {
                    "Date": row.label,
                    "Side": "Sell" if row.estimated_shares < 0 else "Buy",
                    "Price $": row.price_usd,
                    "Shares": row.estimated_shares,
                    "Cost $": row.estimated_cost_usd,
                    "Cumulative shares": row.cumulative_shares,
                }
                for row in rows
            ]
        )

    def dividends_dataframe(
        self,
        symbol: str,
        document: StockDocument | None,
        *,
        current_shares: float,
        tracking_since: date | None = None,
    ) -> pd.DataFrame:
        rows = self.dividend_history(
            symbol,
            document,
            current_shares=current_shares,
            tracking_since=tracking_since,
            prefer_stored=True,
        )
        today = date.today()
        columns = [
            "Ex-date",
            "Pay date",
            "Gross / share (USD)",
            "Shares",
            "Gross USD",
            "Net USD",
            "Source",
        ]
        return pd.DataFrame(
            [
                (
                    row.ex_date,
                    row.pay_date,
                    row.per_share_usd,
                    row.shares_held,
                    row.cash_usd,
                    row.net_usd,
                    row.source,
                )
                for row in rows
                if row.pay_date <= today
            ],
            columns=columns,
        )
