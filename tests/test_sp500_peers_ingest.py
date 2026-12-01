"""Tests for S&P 500 and top-dividend library ingest helpers."""
# ruff: noqa: S101

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from data_ingestion.models import DataSource, DividendRecord, PriceHistory, StockDocument


def test_ensure_top_dividend_all_present(monkeypatch: pytest.MonkeyPatch) -> None:
    from services import sp500_peers_service

    store = MagicMock()
    store.get_all_documents.return_value = [
        StockDocument(symbol=s, name=s, source=DataSource.YAHOO) for s in ("KO", "PEP")
    ]
    monkeypatch.setattr(sp500_peers_service, "_store", lambda: store)
    monkeypatch.setattr(
        "data_ingestion.dividend_universe.get_top_dividend_symbols",
        lambda: ["KO", "PEP"],
    )

    stats = sp500_peers_service.ensure_top_dividend_in_vectordb()
    assert stats["created"] == 0
    assert stats["already_present"] == 2
    store.add_documents.assert_not_called()


def test_ensure_top_dividend_creates_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    from services import sp500_peers_service

    store = MagicMock()
    store.get_all_documents.return_value = []
    monkeypatch.setattr(sp500_peers_service, "_store", lambda: store)
    monkeypatch.setattr(
        "data_ingestion.dividend_universe.get_top_dividend_symbols",
        lambda: ["KO"],
    )

    mock_doc = StockDocument(symbol="KO", name="Coca-Cola", source=DataSource.YAHOO)
    mock_enricher = MagicMock()
    mock_enricher.fetch_document.return_value = mock_doc

    with patch(
        "data_ingestion.stock_enricher.create_stock_enricher",
        return_value=mock_enricher,
    ):
        stats = sp500_peers_service.ensure_top_dividend_in_vectordb(limit=1)

    assert stats["created"] == 1
    assert stats["errors"] == 0
    store.add_documents.assert_called_once()
    added = store.add_documents.call_args[0][0]
    assert added[0].symbol == "KO"


def test_ensure_sp500_no_store_returns_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from services import sp500_peers_service

    monkeypatch.setattr(sp500_peers_service, "_store", lambda: None)
    stats = sp500_peers_service.ensure_sp500_in_vectordb(limit=5)
    assert stats["errors"] == 1


def test_ensure_sp500_uses_the_captured_membership_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services import sp500_peers_service

    symbols = ["AAA", "BBB"]
    store = MagicMock()
    store.get_all_documents.return_value = [
        StockDocument(symbol=symbol, name=symbol) for symbol in symbols
    ]
    monkeypatch.setattr(sp500_peers_service, "_store", lambda: store)
    monkeypatch.setattr(
        sp500_peers_service,
        "get_sp500_symbols",
        lambda: (_ for _ in ()).throw(AssertionError("should use the captured list")),
    )

    stats = sp500_peers_service.ensure_sp500_in_vectordb(symbols=symbols)

    assert stats["already_present"] == 2
    store.add_documents.assert_not_called()


def test_sp500_history_coverage_accepts_price_history_for_nonpayers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import date, timedelta

    from services import sp500_peers_service

    prices = [
        PriceHistory(
            date=date(2024, 1, 1) + timedelta(days=index),
            open=10.0,
            high=11.0,
            low=9.0,
            close=10.0,
            volume=100,
        )
        for index in range(260)
    ]
    payer = StockDocument(symbol="AAA", name="AAA", dividend_yield=2.0)
    payer.price_history = prices
    payer.dividend_history = [
        DividendRecord(
            ex_date=date(2024, month, 1),
            payment_date=None,
            amount=0.1,
        )
        for month in range(1, 5)
    ]
    nonpayer = StockDocument(symbol="BBB", name="BBB", dividend_yield=0.0)
    nonpayer.price_history = prices
    symbols = ["AAA", "BBB"]
    store = MagicMock()
    store.get_by_symbols.return_value = {"AAA": payer, "BBB": nonpayer}
    monkeypatch.setattr(sp500_peers_service, "_store", lambda: store)
    monkeypatch.setattr(
        sp500_peers_service,
        "ensure_sp500_in_vectordb",
        lambda **kwargs: {"created": 0, "errors": 0},
    )
    with patch("services.stock_history_backfill.backfill_thin_history") as backfill:
        result = sp500_peers_service.ensure_sp500_market_history(symbols)

    assert result["price_history_ready"] == 2
    assert result["uncovered"] == []
    backfill.assert_not_called()


def test_sp500_history_coverage_backfills_missing_price_and_dividend_series(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import date, timedelta

    from services import sp500_peers_service

    document = StockDocument(symbol="AAA", name="AAA", dividend_yield=2.0)
    store = MagicMock()
    store.get_by_symbols.return_value = {"AAA": document}
    monkeypatch.setattr(sp500_peers_service, "_store", lambda: store)
    monkeypatch.setattr(
        sp500_peers_service,
        "ensure_sp500_in_vectordb",
        lambda **kwargs: {"created": 0, "errors": 0},
    )

    def enrich(**kwargs):
        assert kwargs["symbols"] == ["AAA"]
        assert kwargs["limit"] == 1
        document.price_history = [
            PriceHistory(
                date=date(2024, 1, 1) + timedelta(days=index),
                open=10.0,
                high=11.0,
                low=9.0,
                close=10.0,
                volume=100,
            )
            for index in range(260)
        ]
        document.dividend_history = [
            DividendRecord(date(2024, month, 1), None, 0.1) for month in range(1, 5)
        ]
        return {"processed": 1, "enriched": 1, "errors": 0}

    with patch(
        "services.stock_history_backfill.backfill_thin_history", side_effect=enrich
    ) as backfill:
        result = sp500_peers_service.ensure_sp500_market_history(["AAA"])

    backfill.assert_called_once()
    assert result["price_history_ready"] == 1
    assert result["uncovered"] == []


def test_dividend_load_preserves_completed_stocks_before_interruption(monkeypatch):
    from services import sp500_peers_service

    persisted: list[str] = []
    store = MagicMock()
    store.get_all_documents.return_value = []
    store.add_documents.side_effect = lambda docs: persisted.extend(doc.symbol for doc in docs)
    monkeypatch.setattr(sp500_peers_service, "_store", lambda: store)
    monkeypatch.setattr(
        "data_ingestion.dividend_universe.get_top_dividend_symbols",
        lambda: [f"S{i}" for i in range(6)],
    )

    def fetch(symbol):
        if symbol == "S5":
            raise KeyboardInterrupt()
        return StockDocument(symbol=symbol, name=symbol, source=DataSource.YAHOO)

    enricher = MagicMock()
    enricher.fetch_document.side_effect = fetch
    with (
        patch("data_ingestion.stock_enricher.create_stock_enricher", return_value=enricher),
        pytest.raises(KeyboardInterrupt),
    ):
        sp500_peers_service.ensure_top_dividend_in_vectordb(limit=6)
    assert persisted == [f"S{i}" for i in range(5)]


def test_remove_delisted_from_market_library(postgres_env: Any) -> None:
    from services.db_price_refresh import remove_delisted_from_market_library

    mock_store = MagicMock()
    mock_store.delete_symbols.return_value = 2

    with patch(
        "services.shared_market_db.get_shared_vector_store",
        return_value=mock_store,
    ):
        result = remove_delisted_from_market_library(["ZZ", "WBA"])

    assert result["removed"] == 2
    assert result["symbols"] == ["WBA", "ZZ"]
    mock_store.delete_symbols.assert_called_once_with(["WBA", "ZZ"])
