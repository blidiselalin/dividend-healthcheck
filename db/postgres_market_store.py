"""
PostgreSQL storage for the shared S&P market library (replaces ChromaDB).
"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime
from typing import Any

logger = logging.getLogger(__name__)

_STOCK_DOCUMENT_COLUMNS = """
  symbol,
  document,
  sector,
  dividend_streak_years,
  dividend_yield,
  data_quality,
  last_updated,
  source
"""

_PORTFOLIO_JSON_KEYS = (
    "in_portfolio",
    "portfolio_shares",
    "portfolio_avg_cost_per_share",
    "portfolio_acquisition_value",
    "portfolio_dividends_paid",
    "portfolio_purchase_count",
)


def _shared_market_fields(payload: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in payload.items() if key not in _PORTFOLIO_JSON_KEYS}


class PostgresMarketStore:
    """Persist StockDocument payloads as JSONB in PostgreSQL."""

    def add_document(self, document: Any) -> str:
        return self.add_documents([document])[0]

    def add_documents(self, documents: list[Any]) -> list[str]:
        from data_ingestion.models import StockDocument
        from db.connection import ensure_schema, get_connection
        from utils.json_safe import sanitize_for_json

        if not documents:
            return []

        ensure_schema()
        ids: list[str] = []
        from db.postgres_market_history_store import PostgresMarketHistoryStore

        history_store = PostgresMarketHistoryStore()
        with get_connection() as conn:
            for doc in documents:
                if not isinstance(doc, StockDocument):
                    continue
                payload = sanitize_for_json(_shared_market_fields(doc.to_full_dict()))
                symbol = doc.symbol.upper()
                conn.execute(
                    """
                    INSERT INTO stock_documents (
                      symbol, document, sector, dividend_streak_years,
                      dividend_yield, data_quality, last_updated, source
                    ) VALUES (%s, %s::jsonb, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (symbol) DO UPDATE SET
                      document = EXCLUDED.document,
                      sector = EXCLUDED.sector,
                      dividend_streak_years = EXCLUDED.dividend_streak_years,
                      dividend_yield = EXCLUDED.dividend_yield,
                      data_quality = EXCLUDED.data_quality,
                      last_updated = EXCLUDED.last_updated,
                      source = EXCLUDED.source
                    """,
                    (
                        symbol,
                        json.dumps(payload, default=_json_default),
                        doc.sector,
                        doc.dividend_streak_years,
                        doc.dividend_yield,
                        doc.data_quality,
                        doc.last_updated or datetime.now(),
                        doc.source.value if doc.source else "manual",
                    ),
                )
                history_store.upsert_document_history(doc, conn=conn)
                ids.append(doc.document_id)
        return ids

    def patch_portfolio_metadata(self, documents: list[Any]) -> list[str]:
        """
        Register market symbols referenced by portfolios in the shared library.

        Portfolio values stay in per-user tables. Price and dividend history
        continue to use the market library ingest pipeline.
        """
        from data_ingestion.models import StockDocument
        from db.connection import ensure_schema, get_connection

        if not documents:
            return []

        ensure_schema()
        ids: list[str] = []
        with get_connection() as conn:
            for doc in documents:
                if not isinstance(doc, StockDocument):
                    continue
                symbol = doc.symbol.upper()
                overlay = {"symbol": symbol}
                if doc.name and doc.name.strip() and doc.name != symbol:
                    overlay["name"] = doc.name
                if doc.source:
                    overlay["source"] = doc.source.value
                conn.execute(
                    """
                    INSERT INTO stock_documents (symbol, document, source, last_updated)
                    VALUES (%s, %s::jsonb, %s, NOW())
                    ON CONFLICT (symbol) DO UPDATE SET
                      document = COALESCE(stock_documents.document, '{}'::jsonb)
                        || EXCLUDED.document
                    """,
                    (
                        symbol,
                        json.dumps(overlay, default=_json_default),
                        doc.source.value if doc.source else "manual",
                    ),
                )
                ids.append(doc.document_id)
        return ids

    def get_by_symbol(self, symbol: str) -> Any | None:
        from db.connection import ensure_schema, get_connection

        ensure_schema()
        sym = symbol.upper()
        with get_connection() as conn:
            query = (
                "SELECT " + _STOCK_DOCUMENT_COLUMNS + "\nFROM stock_documents\nWHERE symbol = %s"
            )
            row = conn.execute(query, (sym,)).fetchone()

            if not row:
                return None
            return _document_from_row(row, conn=conn)

    def get_by_symbols(self, symbols: list[str]) -> dict[str, Any]:
        """Batch-fetch multiple documents in a single query; returns {symbol: document}."""
        if not symbols:
            return {}
        from db.connection import ensure_schema, get_connection

        ensure_schema()
        targets = [s.upper() for s in symbols if s]
        with get_connection() as conn:
            query = (
                "SELECT " + _STOCK_DOCUMENT_COLUMNS + "\n"
                "FROM stock_documents\n"
                "WHERE symbol = ANY(%s)"
            )
            rows = conn.execute(query, (targets,)).fetchall()
            return {row["symbol"]: _document_from_row(row, conn=conn) for row in rows if row}

    def get_all_documents(self) -> list[Any]:
        from db.connection import ensure_schema, get_connection

        ensure_schema()
        with get_connection() as conn:
            query = "SELECT " + _STOCK_DOCUMENT_COLUMNS + "\nFROM stock_documents\nORDER BY symbol"
            rows = conn.execute(query).fetchall()

        return [_document_from_row(row) for row in rows if row]

    def get_dividend_kings(self, min_streak: int = 50) -> list[Any]:
        from db.connection import ensure_schema, get_connection

        ensure_schema()
        with get_connection() as conn:
            query = (
                "SELECT " + _STOCK_DOCUMENT_COLUMNS + "\n"
                "FROM stock_documents\n"
                "WHERE dividend_streak_years >= %s\n"
                "ORDER BY dividend_streak_years DESC"
            )
            rows = conn.execute(query, (min_streak,)).fetchall()

        return [_document_from_row(row) for row in rows if row]

    def list_dividend_payers(self, limit: int = 150) -> list[Any]:
        """Library rows with a positive yield, highest quality first."""
        from db.connection import ensure_schema, get_connection

        ensure_schema()
        with get_connection() as conn:
            query = (
                "SELECT " + _STOCK_DOCUMENT_COLUMNS + "\n"
                "FROM stock_documents\n"
                "WHERE dividend_yield IS NOT NULL AND dividend_yield > 0\n"
                "ORDER BY data_quality DESC NULLS LAST, symbol\n"
                "LIMIT %s"
            )
            rows = conn.execute(query, (limit,)).fetchall()
        return [_document_from_row(row) for row in rows if row]

    def get_by_sector(self, sector: str) -> list[Any]:
        from db.connection import ensure_schema, get_connection

        ensure_schema()
        with get_connection() as conn:
            query = (
                "SELECT " + _STOCK_DOCUMENT_COLUMNS + "\n"
                "FROM stock_documents\n"
                "WHERE lower(sector) = lower(%s)\n"
                "ORDER BY symbol"
            )
            rows = conn.execute(query, (sector,)).fetchall()

        return [_document_from_row(row) for row in rows if row]

    def count(self) -> int:
        from db.connection import ensure_schema, get_connection

        ensure_schema()
        with get_connection() as conn:
            row = conn.execute("SELECT COUNT(*) AS count FROM stock_documents").fetchone()
        return int(str(row["count"])) if row else 0

    def count_symbols_in(self, symbols: list[str]) -> int:
        """Count how many of the given tickers exist in the library (no full-table scan)."""
        from db.connection import ensure_schema, get_connection

        if not symbols:
            return 0
        ensure_schema()
        targets = [symbol.upper() for symbol in symbols if symbol]
        with get_connection() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS count FROM stock_documents WHERE symbol = ANY(%s)",
                (targets,),
            ).fetchone()
        return int(str(row["count"])) if row else 0

    def history_coverage_summary(self) -> dict[str, int]:
        """Aggregate yield-ready / thin-history counts without loading full documents."""
        from db.postgres_market_history_store import PostgresMarketHistoryStore

        return PostgresMarketHistoryStore().history_coverage_summary()

    def delete_symbols(self, symbols: list[str]) -> int:
        from db.connection import ensure_schema, get_connection

        if not symbols:
            return 0
        ensure_schema()
        targets = [symbol.upper() for symbol in symbols]
        with get_connection() as conn:
            cur = conn.execute(
                "DELETE FROM stock_documents WHERE symbol = ANY(%s)",
                (targets,),
            )
        return int(cur.rowcount)

    def clear(self) -> None:
        from db.connection import ensure_schema, get_connection

        ensure_schema()
        with get_connection() as conn:
            conn.execute("DELETE FROM stock_documents")

    def get_stats(self) -> dict[str, Any]:
        docs = self.get_all_documents()
        stats: dict[str, Any] = {
            "total_documents": len(docs),
            "dividend_kings": 0,
            "dividend_aristocrats": 0,
            "unique_symbols": len(docs),
            "sectors": {},
            "sources": {},
        }
        sectors: dict[str, int] = {}
        sources: dict[str, int] = {}
        for doc in docs:
            sector = doc.sector or "Unknown"
            sectors[sector] = sectors.get(sector, 0) + 1
            source = doc.source.value if doc.source else "unknown"
            sources[source] = sources.get(source, 0) + 1
            if doc.dividend_streak_years:
                if doc.dividend_streak_years >= 50:
                    stats["dividend_kings"] += 1
                elif doc.dividend_streak_years >= 25:
                    stats["dividend_aristocrats"] += 1
        stats["sectors"] = dict(sorted(sectors.items(), key=lambda item: item[1], reverse=True))
        stats["sources"] = dict(sorted(sources.items(), key=lambda item: item[1], reverse=True))
        return stats

    def search(
        self, query: str, n_results: int = 10, where: dict[str, Any] | None = None
    ) -> list[Any]:
        from data_ingestion.models import SearchResult

        query_lower = (query or "").lower()
        terms = [term for term in query_lower.split() if term]
        results: list[SearchResult] = []
        for doc in self.get_all_documents():
            if where and not _matches_filter(doc, where):
                continue
            text = doc.embedding_text.lower()
            score = sum(1 for term in terms if term in text) if terms else 0.1
            if score > 0:
                results.append(SearchResult(document=doc, score=score / max(len(terms), 1)))
        results.sort(key=lambda item: item.score, reverse=True)
        return results[:n_results]


def _document_from_row(row: Any, *, conn: Any = None) -> Any:  # noqa: C901
    """Merge JSONB document with indexed stock_documents table columns."""
    from data_ingestion.models import StockDocument, parse_data_source
    from utils.stock_document_history import hydrate_document_history

    if not row:
        return None

    # Placeholder symbols may precede enrichment and omit document identity fields.
    payload = _shared_market_fields(row["document"] or {})
    payload["symbol"] = payload.get("symbol") or row["symbol"]
    payload["name"] = payload.get("name") or payload["symbol"]
    doc = StockDocument.from_dict(payload)
    doc = hydrate_document_history(doc)

    sector = row.get("sector")
    if sector and (not doc.sector or doc.sector == "Unknown"):
        doc.sector = sector

    if doc.dividend_streak_years is None and row.get("dividend_streak_years") is not None:
        doc.dividend_streak_years = int(row["dividend_streak_years"])

    if doc.dividend_yield is None and row.get("dividend_yield") is not None:
        doc.dividend_yield = float(row["dividend_yield"])

    if doc.data_quality in (None, 0.0) and row.get("data_quality") is not None:
        doc.data_quality = float(row["data_quality"])

    if row.get("last_updated") is not None:
        from utils.datetime_compat import to_naive_utc

        raw_updated = row["last_updated"]
        if isinstance(raw_updated, datetime):
            parsed = to_naive_utc(raw_updated)
            if parsed:
                doc.last_updated = parsed
        elif isinstance(raw_updated, str):
            try:
                parsed = to_naive_utc(datetime.fromisoformat(raw_updated.replace("Z", "+00:00")))
                if parsed:
                    doc.last_updated = parsed
            except ValueError:
                pass

    if row.get("source") and doc.source.value == "manual":
        doc.source = parse_data_source(str(row["source"]))

    if conn is not None:
        try:
            from db.postgres_market_history_store import PostgresMarketHistoryStore

            doc = PostgresMarketHistoryStore().attach_history_to_document(doc, conn=conn)
        except Exception:  # noqa: S110
            pass

    return doc


def _json_default(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    raise TypeError(f"Object of type {type(value)} is not JSON serializable")


def _matches_filter(doc: Any, where: dict[str, Any]) -> bool:
    for key, expected in where.items():
        actual = getattr(doc, key, None)
        if isinstance(expected, dict):
            if "$gte" in expected and (actual is None or actual < expected["$gte"]):
                return False
        elif actual != expected:
            return False
    return True
