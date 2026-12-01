"""
Vector database implementation using ChromaDB.

Provides semantic search capabilities for stock documents,
enabling intelligent querying based on stock characteristics.
"""

from __future__ import annotations

import contextlib
import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from .models import (
    DataSource,
    DividendRecord,
    PriceHistory,
    SearchResult,
    StockDocument,
    parse_data_source,
)

# Import config for default paths and constants
try:
    from config import MAX_PAYOUT_RATIO_PCT, VECTORDB_DIR

    DEFAULT_VECTORDB_DIR = str(VECTORDB_DIR)
except ImportError:
    DEFAULT_VECTORDB_DIR = "data/vectordb"
    MAX_PAYOUT_RATIO_PCT = 150.0  # type: ignore[misc]

logger = logging.getLogger(__name__)

# Try to import chromadb, provide fallback if not available
try:
    import chromadb
    from chromadb.config import Settings

    CHROMADB_AVAILABLE = True
except ImportError:
    CHROMADB_AVAILABLE = False
    logger.info("Optional ChromaDB unavailable; PostgreSQL and JSON storage remain available")


class VectorStore:
    """
    Vector database for stock documents using ChromaDB.

    Features:
    - Semantic search by stock characteristics
    - Metadata filtering (sector, yield, streak, etc.)
    - Persistent storage
    - Document deduplication
    """

    COLLECTION_NAME = "dividend_stocks"

    def __init__(
        self,
        persist_directory: str | None = None,
        _embedding_model: str = "default",
    ) -> None:
        """
        Initialize vector store.

        Args:
            persist_directory: Directory for persistent storage.
                Defaults to ~/.dividendscope/data/vectordb.
            _embedding_model: Embedding model to use (default uses ChromaDB's built-in).
        """
        from db.connection import use_cloud_sql

        self._use_postgres = use_cloud_sql()
        self._pg_store: Any = None
        if self._use_postgres:
            from db.postgres_market_store import PostgresMarketStore

            self._pg_store = PostgresMarketStore()
            self.persist_directory = Path(persist_directory or DEFAULT_VECTORDB_DIR)
            self._use_fallback = False
            logger.info("Market library using PostgreSQL (stock_documents)")
            return

        if persist_directory is None:
            persist_directory = DEFAULT_VECTORDB_DIR
        self.persist_directory = Path(persist_directory)
        self.persist_directory.mkdir(parents=True, exist_ok=True)

        self._client: Any = None
        self._collection: Any = None
        self._fallback_store: dict[str, StockDocument] = {}
        self._fallback_file = self.persist_directory / "fallback_store.json"
        self._use_fallback = not CHROMADB_AVAILABLE

        if CHROMADB_AVAILABLE:
            self._init_chromadb()
        else:
            self._init_fallback()

    def _init_chromadb(self) -> None:
        """Initialize ChromaDB client and collection."""
        try:
            self._client = chromadb.PersistentClient(
                path=str(self.persist_directory),
                settings=Settings(anonymized_telemetry=False),
            )

            self._collection = self._client.get_or_create_collection(
                name=self.COLLECTION_NAME,
                metadata={
                    "description": "Dividend stock documents for analysis",
                    "created": datetime.now().isoformat(),
                },
            )

            logger.info(f"ChromaDB initialized at {self.persist_directory}")
            logger.info(
                f"Collection '{self.COLLECTION_NAME}' has {self._collection.count()} documents"
            )

        except Exception as e:
            logger.error(f"Error initializing ChromaDB: {e}")
            self._use_fallback = True
            self._init_fallback()

    def _init_fallback(self) -> None:
        """Initialize fallback JSON-based storage."""
        if self._fallback_file.exists():
            try:
                with open(self._fallback_file) as f:
                    data = json.load(f)
                    self._fallback_store = {k: StockDocument.from_dict(v) for k, v in data.items()}
                logger.info(f"Loaded {len(self._fallback_store)} documents from fallback store")
            except Exception as e:
                logger.error(f"Error loading fallback store: {e}")
                self._fallback_store = {}

        logger.info("Using fallback JSON storage (install chromadb for vector search)")

    def _save_fallback(self) -> None:
        """Save fallback store to disk."""
        try:
            data = {k: v.to_full_dict() for k, v in self._fallback_store.items()}
            with open(self._fallback_file, "w") as f:
                json.dump(data, f, indent=2)
        except Exception as e:
            logger.error(f"Error saving fallback store: {e}")

    def add_document(self, document: StockDocument) -> str:
        """
        Add a document to the vector store.

        Args:
            document: StockDocument to add.

        Returns:
            Document ID.
        """
        if getattr(self, "_use_postgres", False):
            assert self._pg_store is not None  # noqa: S101
            return self._pg_store.add_document(document)  # type: ignore[no-any-return]
        doc_id = document.document_id

        if self._use_fallback:
            self._fallback_store[doc_id] = document
            self._save_fallback()
            return doc_id

        try:
            # Check if document exists
            existing = self._collection.get(ids=[doc_id])

            if existing and existing["ids"]:
                # Update existing document
                self._collection.update(
                    ids=[doc_id],
                    documents=[document.embedding_text],
                    metadatas=[document.to_metadata()],
                )
            else:
                # Add new document
                self._collection.add(
                    ids=[doc_id],
                    documents=[document.embedding_text],
                    metadatas=[document.to_metadata()],
                )

            return doc_id

        except Exception as e:
            logger.error(f"Error adding document {doc_id}: {e}")
            # Fallback to JSON
            self._fallback_store[doc_id] = document
            self._save_fallback()
            return doc_id

    def patch_portfolio_metadata(self, documents: list[StockDocument]) -> list[str]:
        """Portfolio overlay only — never rewrites shared price/dividend history."""
        if getattr(self, "_use_postgres", False):
            return self._pg_store.patch_portfolio_metadata(documents)  # type: ignore[no-any-return]
        if not documents:
            return []

        ids: list[str] = []
        if self._use_fallback:
            for doc in documents:
                existing = self._fallback_store.get(doc.document_id)
                if existing is not None:
                    existing.in_portfolio = doc.in_portfolio
                    existing.portfolio_shares = doc.portfolio_shares
                    existing.portfolio_avg_cost_per_share = doc.portfolio_avg_cost_per_share
                    existing.portfolio_acquisition_value = doc.portfolio_acquisition_value
                    existing.portfolio_dividends_paid = doc.portfolio_dividends_paid
                    existing.portfolio_purchase_count = doc.portfolio_purchase_count
                    if doc.name and doc.name != doc.symbol:
                        existing.name = doc.name
                    ids.append(existing.document_id)
                else:
                    self._fallback_store[doc.document_id] = doc
                    ids.append(doc.document_id)
            self._save_fallback()
            return ids

        for doc in documents:
            ids.append(self.add_document(doc))
        return ids

    def add_documents(self, documents: list[StockDocument]) -> list[str]:
        """
        Add multiple documents to the vector store.

        Args:
            documents: List of StockDocuments to add.

        Returns:
            List of document IDs.
        """
        if getattr(self, "_use_postgres", False):
            return self._pg_store.add_documents(documents)  # type: ignore[no-any-return]
        if not documents:
            return []

        ids = []

        if self._use_fallback:
            for doc in documents:
                doc_id = doc.document_id
                self._fallback_store[doc_id] = doc
                ids.append(doc_id)
            self._save_fallback()
            return ids

        # Batch add for ChromaDB
        try:
            doc_ids = [d.document_id for d in documents]
            doc_texts = [d.embedding_text for d in documents]
            doc_metadatas = [d.to_metadata() for d in documents]

            # Split into add vs update
            existing = self._collection.get(ids=doc_ids)
            existing_ids = set(existing["ids"]) if existing else set()

            new_docs = [
                (i, t, m)
                for i, t, m in zip(doc_ids, doc_texts, doc_metadatas, strict=False)
                if i not in existing_ids
            ]

            update_docs = [
                (i, t, m)
                for i, t, m in zip(doc_ids, doc_texts, doc_metadatas, strict=False)
                if i in existing_ids
            ]

            if new_docs:
                self._collection.add(
                    ids=[d[0] for d in new_docs],
                    documents=[d[1] for d in new_docs],
                    metadatas=[d[2] for d in new_docs],
                )

            if update_docs:
                self._collection.update(
                    ids=[d[0] for d in update_docs],
                    documents=[d[1] for d in update_docs],
                    metadatas=[d[2] for d in update_docs],
                )

            return doc_ids

        except Exception as e:
            logger.error(f"Error batch adding documents: {e}")
            # Fallback
            for doc in documents:
                self._fallback_store[doc.document_id] = doc
                ids.append(doc.document_id)
            self._save_fallback()
            return ids

    def search(
        self,
        query: str,
        n_results: int = 10,
        where: dict[str, Any] | None = None,
    ) -> list[SearchResult]:
        """
        Search for documents by semantic similarity.

        Args:
            query: Search query text.
            n_results: Maximum number of results.
            where: Metadata filter (ChromaDB where clause).

        Returns:
            List of SearchResults sorted by relevance.
        """
        if getattr(self, "_use_postgres", False):
            return self._pg_store.search(query, n_results, where)  # type: ignore[no-any-return]
        if self._use_fallback:
            return self._fallback_search(query, n_results, where)

        try:
            results = self._collection.query(
                query_texts=[query],
                n_results=n_results,
                where=where,
            )

            search_results = []

            if results and results["ids"] and results["ids"][0]:
                for i, _doc_id in enumerate(results["ids"][0]):
                    metadata = results["metadatas"][0][i] if results["metadatas"] else {}
                    distance = results["distances"][0][i] if results["distances"] else 0

                    # Convert distance to similarity score (0-1)
                    score = 1 / (1 + distance)

                    # Reconstruct document from metadata
                    doc = self._metadata_to_document(metadata)

                    search_results.append(SearchResult(document=doc, score=score))

            return search_results

        except Exception as e:
            logger.error(f"Error searching: {e}")
            return self._fallback_search(query, n_results, where)

    def _fallback_search(
        self,
        query: str,
        n_results: int,
        where: dict[str, Any] | None,
    ) -> list[SearchResult]:
        """Simple keyword-based fallback search."""
        query_lower = query.lower()
        query_terms = query_lower.split()

        results = []

        for doc in self._fallback_store.values():
            # Apply where filter
            if where and not self._matches_filter(doc, where):
                continue

            # Calculate simple relevance score
            text = doc.embedding_text.lower()
            score = sum(1 for term in query_terms if term in text)

            if score > 0:
                results.append(SearchResult(document=doc, score=score / len(query_terms)))

        # Sort by score and limit
        results.sort(key=lambda x: x.score, reverse=True)
        return results[:n_results]

    def _matches_filter(self, doc: StockDocument, where: dict[str, Any]) -> bool:  # noqa: C901
        """Check if document matches filter criteria."""
        metadata = doc.to_metadata()

        for key, value in where.items():
            if key.startswith("$"):
                # Handle operators like $gt, $lt, etc.
                continue

            if key not in metadata:
                return False

            if isinstance(value, dict):
                # Handle comparison operators
                for op, val in value.items():
                    if (
                        op == "$gt"
                        and not (metadata[key] and metadata[key] > val)
                        or op == "$gte"
                        and not (metadata[key] and metadata[key] >= val)
                        or (
                            op == "$lt"
                            and not (metadata[key] and metadata[key] < val)
                            or op == "$lte"
                            and not (metadata[key] and metadata[key] <= val)
                        )
                        or op == "$eq"
                        and metadata[key] != val
                    ):
                        return False
            else:
                if metadata[key] != value:
                    return False

        return True

    def _metadata_to_document(self, metadata: dict[str, Any]) -> StockDocument:
        """Reconstruct StockDocument from metadata."""
        import json
        from datetime import date

        # Deserialize price history from JSON
        price_history = []
        if metadata.get("price_history_json"):
            try:
                price_data = json.loads(metadata["price_history_json"])
                price_history = [PriceHistory.from_dict(p) for p in price_data]
            except (json.JSONDecodeError, Exception) as e:
                logger.debug(f"Error deserializing price history: {e}")

        # Deserialize dividend history from JSON
        dividend_history = []
        if metadata.get("dividend_history_json"):
            try:
                div_data = json.loads(metadata["dividend_history_json"])
                dividend_history = [DividendRecord.from_dict(d) for d in div_data]
            except (json.JSONDecodeError, Exception) as e:
                logger.debug(f"Error deserializing dividend history: {e}")

        # Parse ex-dividend date
        ex_div_date = None
        if metadata.get("ex_dividend_date"):
            with contextlib.suppress(ValueError, TypeError):
                ex_div_date = date.fromisoformat(metadata["ex_dividend_date"])

        return StockDocument(
            symbol=metadata.get("symbol", ""),
            name=metadata.get("name", ""),
            sector=metadata.get("sector", "Unknown"),
            industry=metadata.get("industry", "Unknown"),
            exchange=metadata.get("exchange", "Unknown"),
            # Dividend fields
            dividend_yield=metadata.get("dividend_yield"),
            annual_dividend=metadata.get("annual_dividend"),
            dividend_streak_years=metadata.get("dividend_streak_years"),
            payout_ratio=metadata.get("payout_ratio"),
            fcf_payout_ratio=metadata.get("fcf_payout_ratio"),
            dividend_coverage=metadata.get("dividend_coverage"),
            ex_dividend_date=ex_div_date,
            payment_frequency=metadata.get("payment_frequency", 4),
            dividend_cagr_5y=metadata.get("dividend_cagr_5y"),
            dividend_cagr_10y=metadata.get("dividend_cagr_10y"),
            dividend_total_years=metadata.get("dividend_total_years"),
            # Price data
            current_price=metadata.get("current_price"),
            market_cap=metadata.get("market_cap"),
            fifty_two_week_high=metadata.get("fifty_two_week_high"),
            fifty_two_week_low=metadata.get("fifty_two_week_low"),
            beta=metadata.get("beta"),
            # Valuation
            pe_ratio=metadata.get("pe_ratio"),
            forward_pe=metadata.get("forward_pe"),
            peg_ratio=metadata.get("peg_ratio"),
            price_to_book=metadata.get("price_to_book"),
            price_to_sales=metadata.get("price_to_sales"),
            ev_ebitda=metadata.get("ev_ebitda"),
            # Financial health
            debt_to_equity=metadata.get("debt_to_equity"),
            debt_to_ebitda=metadata.get("debt_to_ebitda"),
            interest_coverage=metadata.get("interest_coverage"),
            current_ratio=metadata.get("current_ratio"),
            quick_ratio=metadata.get("quick_ratio"),
            # Profitability
            roe=metadata.get("roe"),
            roa=metadata.get("roa"),
            roic=metadata.get("roic"),
            profit_margin=metadata.get("profit_margin"),
            operating_margin=metadata.get("operating_margin"),
            gross_margin=metadata.get("gross_margin"),
            # Growth
            revenue_growth=metadata.get("revenue_growth"),
            earnings_growth=metadata.get("earnings_growth"),
            fcf_growth=metadata.get("fcf_growth"),
            # Performance
            price_return_1y=metadata.get("price_return_1y"),
            total_return_1y=metadata.get("total_return_1y"),
            price_return_5y=metadata.get("price_return_5y"),
            total_return_5y=metadata.get("total_return_5y"),
            # Analyst
            target_price=metadata.get("target_price"),
            target_upside=metadata.get("target_upside"),
            analyst_rating=metadata.get("analyst_rating"),
            num_analysts=metadata.get("num_analysts"),
            # Historical
            price_history=price_history,
            dividend_history=dividend_history,
            # Metadata
            source=parse_data_source(metadata.get("source")),
            data_quality=metadata.get("data_quality", 0),
            description=metadata.get("description", ""),
            notes=metadata.get("notes", ""),
            in_portfolio=bool(metadata.get("in_portfolio", False)),
            portfolio_shares=metadata.get("portfolio_shares"),
            portfolio_avg_cost_per_share=metadata.get("portfolio_avg_cost_per_share"),
            portfolio_acquisition_value=metadata.get("portfolio_acquisition_value"),
            portfolio_dividends_paid=metadata.get("portfolio_dividends_paid"),
            portfolio_purchase_count=metadata.get("portfolio_purchase_count"),
        )

    def get_by_symbol(self, symbol: str) -> StockDocument | None:  # noqa: C901
        """
        Get document by stock symbol.

        Returns the highest quality document if multiple exist for the same symbol.

        Args:
            symbol: Stock ticker symbol.

        Returns:
            StockDocument or None.
        """
        if getattr(self, "_use_postgres", False):
            return self._pg_store.get_by_symbol(symbol)  # type: ignore[no-any-return]
        if self._use_fallback:
            matches = [
                doc for doc in self._fallback_store.values() if doc.symbol.upper() == symbol.upper()
            ]
            if not matches:
                return None
            # Return highest quality
            return max(matches, key=lambda d: d.data_quality or 0)

        try:
            # Get ALL documents for this symbol
            results = self._collection.get(
                where={"symbol": symbol.upper()},
            )

            if results and results["ids"]:
                # Reconstruct all documents
                documents = [self._metadata_to_document(meta) for meta in results["metadatas"]]

                # Prefer documents with enriched data (valuation, profitability, etc.)
                def completeness_score(doc: StockDocument) -> float:
                    score = doc.data_quality or 0

                    # Bonus for enriched fields that only come from yfinance
                    if doc.forward_pe is not None:
                        score += 5
                    if doc.roe is not None:
                        score += 5
                    if doc.profit_margin is not None:
                        score += 5
                    if doc.target_price is not None:
                        score += 5
                    if doc.debt_to_equity is not None:
                        score += 5
                    if doc.beta is not None:
                        score += 3
                    if doc.dividend_cagr_5y is not None:
                        score += 5
                    if doc.analyst_rating is not None:
                        score += 3

                    # Prefer yahoo source for real-time enriched data
                    if doc.source.value == "yahoo":
                        score += 10

                    return score

                return max(documents, key=completeness_score)

            return None

        except Exception as e:
            logger.error(f"Error getting {symbol}: {e}")
            return None

    def get_by_symbols(self, symbols: list[str]) -> dict[str, Any]:
        """
        Batch-fetch documents for a list of symbols; returns {symbol: document}.

        Uses a single DB query on PostgreSQL for efficiency.  Falls back to
        sequential ``get_by_symbol`` calls on other backends.
        """
        if not symbols:
            return {}
        if getattr(self, "_use_postgres", False):
            return self._pg_store.get_by_symbols(symbols)  # type: ignore[no-any-return]
        # Fallback / ChromaDB: sequential lookup (no batch API available)
        result: dict[str, Any] = {}
        for symbol in symbols:
            doc = self.get_by_symbol(symbol)
            if doc is not None:
                result[symbol.upper()] = doc
        return result

    def get_dividend_kings(self, min_streak: int = 50) -> list[StockDocument]:
        """
        Get all Dividend Kings (50+ years of increases).

        Args:
            min_streak: Minimum consecutive years.

        Returns:
            List of StockDocuments.
        """
        if getattr(self, "_use_postgres", False):
            return self._pg_store.get_dividend_kings(min_streak)  # type: ignore[no-any-return]
        if self._use_fallback:
            return [
                doc
                for doc in self._fallback_store.values()
                if doc.dividend_streak_years and doc.dividend_streak_years >= min_streak
            ]

        try:
            results = self._collection.get(
                where={"dividend_streak_years": {"$gte": min_streak}},
            )

            documents = []
            if results and results["ids"]:
                for metadata in results["metadatas"]:
                    documents.append(self._metadata_to_document(metadata))

            return documents

        except Exception as e:
            logger.error(f"Error getting dividend kings: {e}")
            return []

    def list_dividend_payers(self, limit: int = 150) -> list[StockDocument]:
        """Positive-yield library rows for the research screen. Postgres only."""
        if getattr(self, "_use_postgres", False):
            return self._pg_store.list_dividend_payers(limit)  # type: ignore[no-any-return]
        return []

    def get_by_sector(self, sector: str) -> list[StockDocument]:
        """Get all documents in a sector."""
        if getattr(self, "_use_postgres", False):
            return self._pg_store.get_by_sector(sector)  # type: ignore[no-any-return]
        if self._use_fallback:
            return [
                doc for doc in self._fallback_store.values() if doc.sector.lower() == sector.lower()
            ]

        try:
            results = self._collection.get(
                where={"sector": sector},
            )

            documents = []
            if results and results["ids"]:
                for metadata in results["metadatas"]:
                    documents.append(self._metadata_to_document(metadata))

            return documents

        except Exception as e:
            logger.error(f"Error getting sector {sector}: {e}")
            return []

    def count_symbols_in(self, symbols: Any) -> int:
        """Count documents whose symbol is in the given set."""
        if getattr(self, "_use_postgres", False):
            return self._pg_store.count_symbols_in(list(symbols))  # type: ignore[no-any-return]
        if self._use_fallback:
            wanted = {str(s).upper() for s in symbols if s}
            return sum(1 for doc in self._fallback_store.values() if doc.symbol.upper() in wanted)
        try:
            results = self._collection.get(include=["metadatas"])
            if not results or not results.get("metadatas"):
                return 0
            wanted = {str(s).upper() for s in symbols if s}
            count = 0
            for metadata in results["metadatas"]:
                symbol = (metadata or {}).get("symbol") or ""
                if symbol.upper() in wanted:
                    count += 1
            return count
        except Exception:
            return 0

    def count(self) -> int:
        """Get total number of documents."""
        if getattr(self, "_use_postgres", False):
            return self._pg_store.count()  # type: ignore[no-any-return]
        if self._use_fallback:
            return len(self._fallback_store)

        try:
            return int(self._collection.count())
        except Exception:
            return len(self._fallback_store)

    def get_stats(self) -> dict[str, Any]:
        """
        Get comprehensive statistics about the vector store.

        Returns:
            Dict with statistics including document counts, sectors, etc.
        """
        if getattr(self, "_use_postgres", False):
            return self._pg_store.get_stats()  # type: ignore[no-any-return]
        stats: dict[str, Any] = {
            "total_documents": 0,
            "dividend_kings": 0,
            "dividend_aristocrats": 0,
            "unique_symbols": 0,
            "sectors": {},
            "sources": {},
        }

        try:
            # Get all documents
            if self._use_fallback:
                documents = list(self._fallback_store.values())
            else:
                results = self._collection.get()
                documents = []
                if results and results["metadatas"]:
                    for metadata in results["metadatas"]:
                        documents.append(self._metadata_to_document(metadata))

            stats["total_documents"] = len(documents)

            symbols = set()
            sectors: dict[str, int] = {}
            sources: dict[str, int] = {}
            kings = 0
            aristocrats = 0

            for doc in documents:
                symbols.add(doc.symbol)

                # Count by sector
                sector = doc.sector or "Unknown"
                sectors[sector] = sectors.get(sector, 0) + 1

                # Count by source
                source = doc.source.value if doc.source else "unknown"
                sources[source] = sources.get(source, 0) + 1

                # Count dividend tiers
                if doc.dividend_streak_years:
                    if doc.dividend_streak_years >= 50:
                        kings += 1
                    elif doc.dividend_streak_years >= 25:
                        aristocrats += 1

            stats["unique_symbols"] = len(symbols)
            stats["dividend_kings"] = kings
            stats["dividend_aristocrats"] = aristocrats
            stats["sectors"] = dict(sorted(sectors.items(), key=lambda x: x[1], reverse=True))
            stats["sources"] = dict(sorted(sources.items(), key=lambda x: x[1], reverse=True))

        except Exception as e:
            logger.error(f"Error getting stats: {e}")

        return stats

    def clear(self) -> None:
        """Clear all documents from the store."""
        if getattr(self, "_use_postgres", False):
            assert self._pg_store is not None  # noqa: S101
            self._pg_store.clear()
            return
        if self._use_fallback:
            self._fallback_store = {}
            self._save_fallback()
            return

        try:
            self._client.delete_collection(self.COLLECTION_NAME)
            self._collection = self._client.create_collection(
                name=self.COLLECTION_NAME,
                metadata={"description": "Dividend stock documents for analysis"},
            )
            logger.info("Vector store cleared")
        except Exception as e:
            logger.error(f"Error clearing store: {e}")

    def delete_symbols(self, symbols: list[str]) -> int:
        """
        Remove all documents for the given ticker symbols.

        Returns:
            Number of documents removed.
        """
        if getattr(self, "_use_postgres", False):
            return self._pg_store.delete_symbols(symbols)  # type: ignore[no-any-return]
        if not symbols:
            return 0

        removed = 0
        targets = {symbol.upper() for symbol in symbols}

        if self._use_fallback:
            to_delete = [
                doc_id
                for doc_id, doc in self._fallback_store.items()
                if doc.symbol.upper() in targets
            ]
            for doc_id in to_delete:
                del self._fallback_store[doc_id]
                removed += 1
            if to_delete:
                self._save_fallback()
            return removed

        try:
            for symbol in targets:
                results = self._collection.get(where={"symbol": symbol})
                if results and results.get("ids"):
                    self._collection.delete(ids=results["ids"])
                    removed += len(results["ids"])
                    logger.info("Removed %s document(s) for %s", len(results["ids"]), symbol)
        except Exception as e:
            logger.error("Error deleting symbols %s: %s", targets, e)

        return removed

    def export_to_json(self, filepath: str) -> int:
        """
        Export all documents to JSON file.

        Args:
            filepath: Output file path.

        Returns:
            Number of documents exported.
        """
        documents = []

        if self._use_fallback:
            documents = list(self._fallback_store.values())
        else:
            try:
                results = self._collection.get()
                if results and results["ids"]:
                    for metadata in results["metadatas"]:
                        documents.append(self._metadata_to_document(metadata))
            except Exception as e:
                logger.error(f"Error exporting: {e}")

        with open(filepath, "w") as f:
            json.dump([d.to_full_dict() for d in documents], f, indent=2)

        return len(documents)

    def import_from_json(self, filepath: str) -> int:
        """
        Import documents from JSON file.

        Args:
            filepath: Input file path.

        Returns:
            Number of documents imported.
        """
        try:
            with open(filepath) as f:
                data = json.load(f)

            documents = [StockDocument.from_dict(d) for d in data]
            self.add_documents(documents)

            return len(documents)
        except Exception as e:
            logger.error(f"Error importing: {e}")
            return 0

    def get_all_documents(self) -> list[StockDocument]:
        if getattr(self, "_use_postgres", False):
            return self._pg_store.get_all_documents()  # type: ignore[no-any-return]
        return self._load_all_from_disk()

    def _load_all_from_disk(self) -> list[StockDocument]:
        """Read all documents from local ChromaDB or fallback JSON."""
        if self._use_fallback:
            return list(self._fallback_store.values())

        try:
            results = self._collection.get()
            if results and results["metadatas"]:
                return [self._metadata_to_document(meta) for meta in results["metadatas"]]
        except Exception as e:
            logger.error(f"Error getting all documents: {e}")

        return []

    def consolidate_duplicates(self) -> dict[str, Any]:
        """
        Consolidate duplicate documents by symbol, keeping the best version.

        This removes duplicates by:
        1. Grouping all documents by symbol
        2. Merging data from all versions (preferring enriched data)
        3. Replacing all duplicates with a single consolidated document

        Returns:
            Stats about the consolidation.
        """
        stats = {
            "total_before": 0,
            "unique_symbols": 0,
            "duplicates_removed": 0,
            "total_after": 0,
        }

        all_docs = self.get_all_documents()
        stats["total_before"] = len(all_docs)

        if not all_docs:
            return stats

        # Group by symbol
        by_symbol: dict[str, list[StockDocument]] = {}
        for doc in all_docs:
            symbol = doc.symbol.upper()
            if symbol not in by_symbol:
                by_symbol[symbol] = []
            by_symbol[symbol].append(doc)

        stats["unique_symbols"] = len(by_symbol)

        # Merge duplicates - keep best data from each version
        consolidated: list[StockDocument] = []

        for _symbol, docs in by_symbol.items():
            if len(docs) == 1:
                # No duplicates - trim history and keep
                docs[0].trim_history()
                consolidated.append(docs[0])
            else:
                # Multiple versions - merge them
                best = self._merge_documents(docs)
                best.trim_history()
                consolidated.append(best)

        stats["duplicates_removed"] = stats["total_before"] - len(consolidated)

        # Clear and rebuild with consolidated documents
        self.clear()
        self.add_documents(consolidated)

        stats["total_after"] = len(consolidated)

        return stats

    def fix_invalid_values(self) -> dict[str, Any]:  # noqa: C901
        """
        Fix invalid/corrupt values in the database.

        Fixes:
        - Dividend yields > 30% (likely multiplied by 100 twice)
        - Payout ratios > 150% (capped; likely corrupt)
        - Missing dividend streak for known Dividend Kings

        Returns:
            Stats about the fixes applied.
        """
        stats = {
            "total_documents": 0,
            "yield_fixes": 0,
            "payout_fixes": 0,
            "streak_fixes": 0,
        }

        all_docs = self.get_all_documents()
        stats["total_documents"] = len(all_docs)

        modified = []

        for doc in all_docs:
            changed = False

            # Fix dividend yield > 30% (divide by 100)
            if doc.dividend_yield is not None and doc.dividend_yield > 30:
                doc.dividend_yield = doc.dividend_yield / 100
                stats["yield_fixes"] += 1
                changed = True
                logger.info(f"{doc.symbol}: Fixed dividend yield to {doc.dividend_yield:.2f}%")

            # Fix payout ratio that's way too high (> 1000% stored as multiplied 10000x)
            # e.g., 13333 should be 133.33%
            if doc.payout_ratio is not None and doc.payout_ratio > 1000:
                doc.payout_ratio = doc.payout_ratio / 100
                stats["payout_fixes"] += 1
                changed = True
                logger.info(f"{doc.symbol}: Fixed payout ratio (10000x) to {doc.payout_ratio:.2f}%")

            # Fix likely double-multiplied payout: 300-500% often means 3-5% (stored as 5 then *100)
            # e.g. 500 might mean 5%, 350 might mean 3.5%
            if doc.payout_ratio is not None and 300 < doc.payout_ratio <= 500:
                candidate = doc.payout_ratio / 100
                if 0 < candidate <= 150:
                    doc.payout_ratio = candidate
                    stats["payout_fixes"] += 1
                    changed = True
                    logger.info(
                        f"{doc.symbol}: Fixed payout ratio (double-multiplied) to {doc.payout_ratio:.2f}%"  # noqa: E501
                    )

            # Only treat decimal ratio (0, 1) as needing *100. Values in [1, 10] are already % (e.g. 5 = 5%)  # noqa: E501
            # so we must NOT multiply them or we get 500% from 5%.
            if doc.payout_ratio is not None and 0 < doc.payout_ratio < 1:
                doc.payout_ratio = doc.payout_ratio * 100
                stats["payout_fixes"] += 1
                changed = True
                logger.info(
                    f"{doc.symbol}: Fixed payout ratio (decimal) to {doc.payout_ratio:.2f}%"
                )

            # Cap extreme payout (REITs/special cases can be 100-150%; higher is usually bad data)
            if doc.payout_ratio is not None and doc.payout_ratio > MAX_PAYOUT_RATIO_PCT:
                logger.warning(
                    f"{doc.symbol}: Capping payout ratio {doc.payout_ratio:.1f}% to {MAX_PAYOUT_RATIO_PCT:.0f}%"  # noqa: E501
                )
                doc.payout_ratio = float(MAX_PAYOUT_RATIO_PCT)
                stats["payout_fixes"] += 1
                changed = True

            from utils.dividend_streak import apply_dividend_streak_to_document

            previous_streak = doc.dividend_streak_years
            apply_dividend_streak_to_document(doc)
            if doc.dividend_streak_years != previous_streak:
                stats["streak_fixes"] += 1
                changed = True
                logger.info(f"{doc.symbol}: Updated dividend streak to {doc.dividend_streak_years}")

            if changed:
                doc.last_updated = datetime.now()
                modified.append(doc)

        # Update modified documents
        if modified:
            for doc in modified:
                self.add_document(doc)

        return stats

    def _merge_documents(self, docs: list[StockDocument]) -> StockDocument:  # noqa: C901
        """
        Merge multiple documents for the same symbol into one.

        Prioritizes:
        1. Yahoo/enriched data over basic data
        2. More recent last_updated timestamps
        3. Higher data quality scores
        4. Non-null values over null values
        """
        if not docs:
            raise ValueError("Cannot merge empty document list")

        if len(docs) == 1:
            return docs[0]

        # Sort by preference: yahoo source first, then by quality, then by recency
        def sort_key(d: StockDocument) -> tuple[int, float, float]:
            is_yahoo = 1 if d.source == DataSource.YAHOO else 0
            quality = d.data_quality or 0
            updated = d.last_updated.timestamp() if d.last_updated else 0
            return (is_yahoo, quality, updated)

        docs.sort(key=sort_key, reverse=True)

        # Start with the best document
        best = docs[0]

        # Merge fields from other documents (fill in missing values)
        for doc in docs[1:]:
            # Core fields - prefer non-empty values
            if not best.name and doc.name:
                best.name = doc.name
            if best.sector in ("Unknown", "") and doc.sector not in ("Unknown", ""):
                best.sector = doc.sector
            if best.industry in ("Unknown", "") and doc.industry not in ("Unknown", ""):
                best.industry = doc.industry

            # Dividend fields
            if best.dividend_yield is None and doc.dividend_yield is not None:
                best.dividend_yield = doc.dividend_yield
            if best.annual_dividend is None and doc.annual_dividend is not None:
                best.annual_dividend = doc.annual_dividend
            if best.dividend_streak_years is None and doc.dividend_streak_years is not None:
                best.dividend_streak_years = doc.dividend_streak_years
            if best.payout_ratio is None and doc.payout_ratio is not None:
                best.payout_ratio = doc.payout_ratio

            # Valuation metrics
            if best.pe_ratio is None and doc.pe_ratio is not None:
                best.pe_ratio = doc.pe_ratio
            if best.forward_pe is None and doc.forward_pe is not None:
                best.forward_pe = doc.forward_pe
            if best.price_to_book is None and doc.price_to_book is not None:
                best.price_to_book = doc.price_to_book

            # Profitability
            if best.roe is None and doc.roe is not None:
                best.roe = doc.roe
            if best.profit_margin is None and doc.profit_margin is not None:
                best.profit_margin = doc.profit_margin

            # Financial health
            if best.debt_to_equity is None and doc.debt_to_equity is not None:
                best.debt_to_equity = doc.debt_to_equity
            if best.current_ratio is None and doc.current_ratio is not None:
                best.current_ratio = doc.current_ratio

            # Analyst data
            if best.target_price is None and doc.target_price is not None:
                best.target_price = doc.target_price
            if best.analyst_rating is None and doc.analyst_rating is not None:
                best.analyst_rating = doc.analyst_rating

            # Merge historical data (combine and deduplicate)
            if doc.price_history:
                existing_dates = (
                    {p.date for p in best.price_history} if best.price_history else set()
                )
                for price in doc.price_history:
                    if price.date not in existing_dates:
                        if best.price_history is None:
                            best.price_history = []
                        best.price_history.append(price)
                        existing_dates.add(price.date)

            if doc.dividend_history:
                existing_dates = (
                    {d.ex_date for d in best.dividend_history} if best.dividend_history else set()
                )
                for div in doc.dividend_history:
                    if div.ex_date not in existing_dates:
                        if best.dividend_history is None:
                            best.dividend_history = []
                        best.dividend_history.append(div)
                        existing_dates.add(div.ex_date)

        # Update timestamp
        best.last_updated = datetime.now()

        from utils.dividend_streak import apply_dividend_streak_to_document

        apply_dividend_streak_to_document(best)

        return best


def _find_chroma_roots(base: Path) -> list[Path]:
    """Return directories that contain a ChromaDB persist folder."""
    if not base.is_dir():
        return []

    roots: list[Path] = []
    if (base / "chroma.sqlite3").is_file():
        roots.append(base)
    for child in sorted(base.iterdir()):
        if child.is_dir() and (child / "chroma.sqlite3").is_file():
            roots.append(child)
    if not roots:
        roots.append(base)
    return roots


def _pick_chroma_collection(collections: list[Any]) -> Any | None:
    """Prefer the canonical collection; otherwise use the largest non-empty one."""
    if not collections:
        return None

    preferred = VectorStore.COLLECTION_NAME
    for collection in collections:
        if collection.name == preferred and collection.count() > 0:
            return collection

    nonempty = [collection for collection in collections if collection.count() > 0]
    if nonempty:
        return max(nonempty, key=lambda collection: collection.count())

    for collection in collections:
        if collection.name == preferred:
            return collection
    return collections[0]


def load_legacy_vectordb_documents(
    persist_directory: str | Path,
) -> list[StockDocument]:
    """
    Read stock documents from on-disk ChromaDB/fallback JSON.

    Ignores DATABASE_URL so migration can import legacy /data/vectordb into PostgreSQL.
    """
    path = Path(persist_directory)
    if not path.is_dir():
        logger.debug("Legacy vectordb path missing: %s", path)
        return []

    fallback_file = path / "fallback_store.json"
    if fallback_file.is_file():
        store = object.__new__(VectorStore)
        store.persist_directory = path
        store._fallback_store = {}
        store._fallback_file = fallback_file
        store._use_fallback = True
        store._init_fallback()
        docs = list(store._fallback_store.values())
        if docs:
            logger.info("Loaded %s documents from fallback_store.json at %s", len(docs), path)
            return docs
        logger.debug(
            "fallback_store.json at %s is empty; trying Chroma if present",
            path,
        )

    if not CHROMADB_AVAILABLE:
        logger.warning("chromadb not installed; cannot read legacy vectordb at %s", path)
        return []

    reader = object.__new__(VectorStore)
    for root in _find_chroma_roots(path):
        try:
            client = chromadb.PersistentClient(
                path=str(root),
                settings=Settings(anonymized_telemetry=False),
            )
            collections = client.list_collections()
            summary = [(collection.name, collection.count()) for collection in collections]
            logger.info("ChromaDB at %s collections: %s", root, summary or "none")

            collection = _pick_chroma_collection(collections)
            if collection is None:
                continue

            count = collection.count()
            if count == 0:
                logger.info("Chroma collection %r at %s is empty", collection.name, root)
                continue

            results = collection.get(include=["metadatas"])
            metadatas = results.get("metadatas") if results else None
            if not metadatas:
                logger.warning(
                    "Chroma collection %r at %s returned no metadata",
                    collection.name,
                    root,
                )
                continue

            docs = [reader._metadata_to_document(metadata) for metadata in metadatas if metadata]
            logger.info(
                "Loaded %s documents from Chroma collection %r at %s",
                len(docs),
                collection.name,
                root,
            )
            return docs
        except Exception as exc:
            logger.warning("Could not read ChromaDB at %s: %s", root, exc)

    logger.info("No legacy market library documents at %s", path)
    return []
