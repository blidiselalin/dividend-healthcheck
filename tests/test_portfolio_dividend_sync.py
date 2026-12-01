"""Tests for automatic dividend receipt tracking."""
# ruff: noqa: S101

from __future__ import annotations

from datetime import date
from pathlib import Path
from unittest.mock import patch

import pytest

from data_ingestion.models import DividendRecord, StockDocument
from data_ingestion.portfolio_store import PortfolioStore
from data_ingestion.purchase_journal_store import PurchaseJournalStore
from services.portfolio_dividend_sync_service import sync_received_dividends


def _doc_with_dividends() -> StockDocument:
    return StockDocument(
        symbol="KO",
        name="Coca-Cola",
        dividend_history=[
            DividendRecord(
                ex_date=date(2024, 3, 14),
                payment_date=date(2024, 4, 1),
                amount=0.46,
            ),
            DividendRecord(
                ex_date=date(2024, 6, 14),
                payment_date=date(2024, 7, 1),
                amount=0.48,
            ),
        ],
    )


def test_forced_sync_enables_remote_fetch() -> None:
    with patch(
        "services.portfolio_dividend_sync_service.sync_received_dividends",
        return_value=None,
    ) as sync:
        from services.portfolio_dividend_sync_service import maybe_sync_received_dividends

        maybe_sync_received_dividends(force=True)

    assert sync.call_args.kwargs.get("fetch_remote") is True


def test_sync_uses_library_only_by_default(tmp_path: Path) -> None:
    db = tmp_path / "portfolio.db"
    portfolio = PortfolioStore(db_path=db, seed=False)
    portfolio.upsert_holding("KO", shares=10, avg_cost_per_share=50.0)

    with patch(
        "services.portfolio_dividend_resolve.load_resolved_portfolio_documents",
        return_value=({"KO": _doc_with_dividends()}, {}),
    ) as load_docs:
        sync_received_dividends(db_path=db)

    load_docs.assert_called_once()
    assert load_docs.call_args.kwargs.get("fetch_remote") is False


def test_sync_records_estimated_history_without_counting_it_as_received(tmp_path: Path) -> None:
    db = tmp_path / "portfolio.db"
    portfolio = PortfolioStore(db_path=db, seed=False)
    journal = PurchaseJournalStore(db_path=db, seed=False)
    portfolio.upsert_holding("KO", shares=10, avg_cost_per_share=50.0)
    journal.add_purchase("KO", date(2024, 1, 1), 48.0)

    progress: list[tuple[float, str]] = []
    with patch(
        "services.portfolio_dividend_sync_service._load_documents",
        return_value={"KO": _doc_with_dividends()},
    ):
        stats = sync_received_dividends(
            db_path=db, progress_callback=lambda value, text: progress.append((value, text))
        )

    assert any("Checked dividends KO" in message for _, message in progress)
    assert stats.receipts_added == 2
    holding = portfolio.get_holding("KO")
    assert holding is not None
    assert holding.dividends_paid == 0.0
    from data_ingestion.dividend_receipt_store import DividendReceiptStore

    receipts = DividendReceiptStore(db_path=db)
    assert receipts.total_for_symbol("KO", posted_cash_only=True) == 0.0
    computed_by_month = receipts.monthly_gross_totals(computed_only=True)
    stored_estimates = receipts.list_for_symbol("KO")
    assert set(computed_by_month) == {(2024, 4), (2024, 7)}
    assert sum(computed_by_month.values()) == pytest.approx(
        sum(receipt.gross_usd for receipt in stored_estimates)
    )


def test_sync_respects_purchase_journal_shares(tmp_path: Path) -> None:
    db = tmp_path / "portfolio.db"
    portfolio = PortfolioStore(db_path=db, seed=False)
    journal = PurchaseJournalStore(db_path=db, seed=False)
    portfolio.upsert_holding("KO", shares=10, avg_cost_per_share=50.0)
    journal.add_purchase("KO", date(2024, 5, 1), 52.0)

    with patch(
        "services.portfolio_dividend_sync_service._load_documents",
        return_value={"KO": _doc_with_dividends()},
    ):
        stats = sync_received_dividends(db_path=db)

    assert stats.receipts_added == 1
    holding = portfolio.get_holding("KO")
    assert holding is not None
    assert holding.dividends_paid == 0.0


def test_drop_holding_keeps_dividend_receipts(tmp_path: Path) -> None:
    db = tmp_path / "portfolio.db"
    portfolio = PortfolioStore(db_path=db, seed=False)
    portfolio.upsert_holding("KO", shares=10, avg_cost_per_share=50.0)
    from data_ingestion.dividend_receipt_store import DividendReceiptStore

    DividendReceiptStore(db_path=db).sync_receipt(
        "KO",
        ex_date=date(2024, 4, 1),
        pay_date=date(2024, 4, 1),
        per_share_usd=0.46,
        shares_held=10.0,
        gross_usd=4.60,
        source="ibkr",
    )

    assert portfolio.drop_holding("KO") is True

    assert portfolio.get_holding("KO") is None
    assert len(DividendReceiptStore(db_path=db).list_for_symbol("KO")) == 1


def test_delete_holding_removes_dividend_receipts(tmp_path: Path) -> None:
    db = tmp_path / "portfolio.db"
    portfolio = PortfolioStore(db_path=db, seed=False)
    portfolio.upsert_holding("KO", shares=10, avg_cost_per_share=50.0)

    with patch(
        "services.portfolio_dividend_sync_service._load_documents",
        return_value={"KO": _doc_with_dividends()},
    ):
        sync_received_dividends(db_path=db)

    assert portfolio.delete_holding("KO") is True
    from data_ingestion.dividend_receipt_store import DividendReceiptStore

    assert DividendReceiptStore(db_path=db).list_for_symbol("KO") == []


def test_sync_records_dividends_without_journal_when_no_tracking_since(tmp_path: Path) -> None:
    db = tmp_path / "portfolio.db"
    portfolio = PortfolioStore(db_path=db, seed=False)
    portfolio.upsert_holding("KO", shares=10, avg_cost_per_share=50.0)

    with patch(
        "services.portfolio_dividend_sync_service._load_documents",
        return_value={"KO": _doc_with_dividends()},
    ):
        stats = sync_received_dividends(db_path=db)

    assert stats.receipts_added == 2
