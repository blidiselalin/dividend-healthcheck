"""Unit tests for PostgresMarketStore."""
# ruff: noqa: S101

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from data_ingestion.models import StockDocument


@pytest.mark.parametrize("payload", [{"symbol": "KO"}, {"name": None}, {"name": ""}, {}])
def test_batch_read_accepts_sparse_portfolio_metadata(payload) -> None:
    from db.postgres_market_store import PostgresMarketStore

    row = {"symbol": "KO", "document": payload, "sector": "Consumer Staples"}
    mock_conn = MagicMock()
    mock_conn.execute.return_value.fetchall.return_value = [row]
    mock_cm = MagicMock()
    mock_cm.__enter__.return_value = mock_conn
    mock_cm.__exit__.return_value = False
    before = dict(payload)
    with (
        patch("db.connection.ensure_schema"),
        patch("db.connection.get_connection", return_value=mock_cm),
        patch(
            "db.postgres_market_history_store.PostgresMarketHistoryStore.attach_history_to_document",
            side_effect=lambda doc, **_kwargs: doc,
        ),
    ):
        documents = PostgresMarketStore().get_by_symbols(["KO"])
    assert documents["KO"].symbol == "KO"
    assert documents["KO"].name == "KO"
    assert documents["KO"].sector == "Consumer Staples"
    assert documents["KO"].current_price is None
    assert documents["KO"].annual_dividend is None
    assert payload == before


def test_patch_portfolio_metadata_merges_without_history() -> None:
    mock_conn = MagicMock()
    mock_cm = MagicMock()
    mock_cm.__enter__ = MagicMock(return_value=mock_conn)
    mock_cm.__exit__ = MagicMock(return_value=False)

    doc = StockDocument(symbol="KO", name="Coca-Cola")
    doc.in_portfolio = True
    doc.portfolio_shares = 10.0

    with (
        patch("db.connection.ensure_schema"),
        patch("db.connection.get_connection", return_value=mock_cm),
        patch("db.postgres_market_history_store.PostgresMarketHistoryStore") as mock_history,
    ):
        from db.postgres_market_store import PostgresMarketStore

        PostgresMarketStore().patch_portfolio_metadata([doc])

    sql = mock_conn.execute.call_args[0][0]
    assert "INSERT INTO stock_documents" in sql
    assert "|| EXCLUDED.document" in sql
    mock_history.return_value.upsert_document_history.assert_not_called()


def test_add_documents_executes_upsert() -> None:
    mock_conn = MagicMock()
    mock_cm = MagicMock()
    mock_cm.__enter__ = MagicMock(return_value=mock_conn)
    mock_cm.__exit__ = MagicMock(return_value=False)

    doc = StockDocument(symbol="TST", name="Test Co")

    with (
        patch("db.connection.ensure_schema"),
        patch("db.connection.get_connection", return_value=mock_cm),
    ):
        from db.postgres_market_store import PostgresMarketStore

        PostgresMarketStore().add_documents([doc])

    assert mock_conn.execute.called
    sql = mock_conn.execute.call_args[0][0]
    assert "INSERT INTO stock_documents" in sql
    assert "ON CONFLICT (symbol)" in sql


def test_get_by_symbol_returns_none_when_missing() -> None:
    mock_conn = MagicMock()
    mock_conn.execute.return_value.fetchone.return_value = None
    mock_cm = MagicMock()
    mock_cm.__enter__ = MagicMock(return_value=mock_conn)
    mock_cm.__exit__ = MagicMock(return_value=False)

    with (
        patch("db.connection.ensure_schema"),
        patch("db.connection.get_connection", return_value=mock_cm),
    ):
        from db.postgres_market_store import PostgresMarketStore

        assert PostgresMarketStore().get_by_symbol("MISSING") is None


def test_history_coverage_summary_uses_sql() -> None:
    mock_conn = MagicMock()
    mock_conn.execute.return_value.fetchone.return_value = {
        "total": 500,
        "yield_ready": 120,
        "thin_history": 380,
    }
    mock_cm = MagicMock()
    mock_cm.__enter__ = MagicMock(return_value=mock_conn)
    mock_cm.__exit__ = MagicMock(return_value=False)

    with (
        patch("db.connection.ensure_schema"),
        patch("db.connection.get_connection", return_value=mock_cm),
    ):
        from db.postgres_market_store import PostgresMarketStore

        summary = PostgresMarketStore().history_coverage_summary()

    assert summary["total"] == 500
    assert summary["yield_ready"] == 120
    assert summary["thin_history"] == 380
    sql = mock_conn.execute.call_args[0][0]
    assert "jsonb_array_length" in sql
    assert "get_all_documents" not in sql


def test_thin_history_summary_uses_postgres_sql(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_store = MagicMock()
    mock_store.history_coverage_summary.return_value = {
        "total": 10,
        "yield_ready": 4,
        "thin_history": 6,
        "min_price_points": 252,
        "min_dividend_payments": 4,
    }
    monkeypatch.setattr("db.connection.use_cloud_sql", lambda: True)
    monkeypatch.setattr(
        "db.postgres_market_store.PostgresMarketStore",
        lambda: mock_store,
    )
    from services.stock_history_backfill import thin_history_summary

    summary = thin_history_summary()
    assert summary["thin_history"] == 6
    mock_store.history_coverage_summary.assert_called_once()
    mock_store.get_all_documents.assert_not_called()


def test_get_by_symbol_merges_table_columns() -> None:
    mock_conn = MagicMock()
    mock_conn.execute.return_value.fetchone.return_value = {
        "symbol": "KO",
        "document": {
            "symbol": "KO",
            "name": "Coca-Cola",
            "sector": "Unknown",
            "price_history": [],
            "dividend_history": [],
        },
        "sector": "Consumer Staples",
        "dividend_streak_years": 61,
        "dividend_yield": 3.1,
        "data_quality": 90.0,
        "last_updated": None,
        "source": "yahoo",
    }
    mock_cm = MagicMock()
    mock_cm.__enter__ = MagicMock(return_value=mock_conn)
    mock_cm.__exit__ = MagicMock(return_value=False)

    with (
        patch("db.connection.ensure_schema"),
        patch("db.connection.get_connection", return_value=mock_cm),
    ):
        from db.postgres_market_store import PostgresMarketStore

        doc = PostgresMarketStore().get_by_symbol("KO")

    assert doc is not None
    assert doc.sector == "Consumer Staples"
    assert doc.dividend_yield == 3.1
    assert doc.dividend_streak_years == 61
