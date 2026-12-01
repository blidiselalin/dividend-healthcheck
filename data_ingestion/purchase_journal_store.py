"""
Purchase journal storage (PostgreSQL per user, or SQLite file in local dev).
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, TypeVar

from config import DATA_DIR
from data_ingestion.portfolio_store import open_portfolio_symbols as portfolio_symbols
from db.connection import open_portfolio_db, use_cloud_sql
from db.parsing import parse_date
from utils.import_money import round_money, round_shares

logger = logging.getLogger(__name__)


_Fill = TypeVar("_Fill")
BrokerFill = tuple[float, float, float | None]


def merge_broker_fills(
    existing: dict[str, _Fill],
    incoming: dict[str, _Fill],
    *,
    combine: Callable[[_Fill, _Fill], _Fill],
) -> dict[str, _Fill]:
    """Merge executions, enriching a match only when its identity is unambiguous."""
    merged = existing.copy()
    by_signature: dict[str, set[str]] = {}
    by_execution_id = {}
    for key in merged:
        signature, _, execution_id = key.partition(":")
        by_signature.setdefault(signature, set()).add(key)
        if execution_id:
            by_execution_id[execution_id] = key

    for key, fill in incoming.items():
        signature, _, execution_id = key.partition(":")
        matches = by_signature.setdefault(signature, set())
        matched_key = key if key in merged else by_execution_id.get(execution_id)
        if not execution_id and matches and matched_key is None:
            if len(matches) > 1:
                continue
            matched_key = next(iter(matches))
        if matched_key is not None:
            merged[matched_key] = combine(merged[matched_key], fill)
            continue
        if execution_id:
            by_execution_id[execution_id] = key
            if signature in merged:
                fill = combine(merged.pop(signature), fill)
                matches.remove(signature)
        matches.add(key)
        merged[key] = fill
    return merged


def _keep_reported_gain(saved: BrokerFill, incoming: BrokerFill) -> BrokerFill:
    return (saved[0], saved[1], incoming[2]) if incoming[2] is not None else saved


def _default_db_path() -> Path:
    try:
        from auth.user_context import resolve_portfolio_db_path

        return resolve_portfolio_db_path()
    except Exception:
        return DATA_DIR / "portfolio.db"


def _default_seed() -> bool:
    return False


@dataclass(frozen=True)
class PurchaseRecord:
    symbol: str
    purchase_date: date
    price_usd: float
    id: int | None = None
    shares: float | None = None
    commission_usd: float = 0.0
    side: str = "buy"
    source: str = "manual"
    reported_pnl_usd: float | None = None
    pnl_fully_reported: bool = False

    @property
    def label(self) -> str:
        return self.purchase_date.strftime("%d %b %Y")

    @property
    def lot_cost_usd(self) -> float | None:
        if self.shares is None or self.shares <= 0:
            return None
        gross = round(self.shares * self.price_usd + self.commission_usd, 2)
        return -gross if self.side == "sell" else gross


class PurchaseJournalStore:
    def __init__(
        self,
        db_path: Path | None = None,
        *,
        seed: bool | None = None,
    ) -> None:
        self.db_path = Path(db_path or _default_db_path())
        if not use_cloud_sql():
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_schema()
        do_seed = _default_seed() if seed is None else seed
        if do_seed:
            self._seed_if_empty()
            self.sync_seed()

    def _connect(self) -> Any:
        return open_portfolio_db(self.db_path)

    def _ensure_schema(self) -> None:
        if use_cloud_sql():
            return
        with self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS purchase_journal (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  symbol TEXT NOT NULL,
                  purchase_date TEXT NOT NULL,
                  price_usd REAL NOT NULL,
                  shares REAL,
                  commission_usd REAL NOT NULL DEFAULT 0,
                  side TEXT NOT NULL DEFAULT 'buy',
                  source TEXT NOT NULL DEFAULT 'manual',
                  broker_fills_json TEXT,
                  UNIQUE(symbol, purchase_date, price_usd, side)
                )
                """
            )
            column_rows = connection.execute("PRAGMA table_info(purchase_journal)").fetchall()
            columns = {row[1] for row in column_rows}
            if "shares" not in columns:
                connection.execute("ALTER TABLE purchase_journal ADD COLUMN shares REAL")
            if "commission_usd" not in columns:
                connection.execute(
                    "ALTER TABLE purchase_journal ADD COLUMN commission_usd REAL NOT NULL DEFAULT 0"
                )
            if "side" not in columns:
                connection.execute(
                    "ALTER TABLE purchase_journal ADD COLUMN side TEXT NOT NULL DEFAULT 'buy'"
                )
            if "source" not in columns:
                connection.execute(
                    "ALTER TABLE purchase_journal ADD COLUMN source TEXT NOT NULL DEFAULT 'manual'"
                )
            if "broker_fills_json" not in columns:
                connection.execute("ALTER TABLE purchase_journal ADD COLUMN broker_fills_json TEXT")

    def _seed_if_empty(self) -> None:
        with self._connect() as connection:
            count = connection.execute("SELECT COUNT(*) FROM purchase_journal").fetchone()[0]
            if count:
                return
            self._insert_seed(connection)

    def _insert_seed(self, connection: sqlite3.Connection) -> None:
        from data_ingestion.purchase_journal_seed import PURCHASE_JOURNAL_SEED

        symbols = portfolio_symbols(self.db_path)
        rows = [
            (symbol, purchase_date, price_usd)
            for symbol, purchase_date, price_usd in PURCHASE_JOURNAL_SEED
            if symbol in symbols
        ]
        connection.executemany(
            """
            INSERT OR IGNORE INTO purchase_journal (symbol, purchase_date, price_usd)
            VALUES (?, ?, ?)
            """,
            rows,
        )

    def sync_seed(self) -> None:
        from data_ingestion.purchase_journal_seed import PURCHASE_JOURNAL_SEED

        symbols = portfolio_symbols(self.db_path)
        with self._connect() as connection:
            for symbol, purchase_date, price_usd in PURCHASE_JOURNAL_SEED:
                if symbol not in symbols:
                    continue
                connection.execute(
                    """
                    INSERT INTO purchase_journal (symbol, purchase_date, price_usd)
                    VALUES (?, ?, ?)
                    ON CONFLICT(symbol, purchase_date, price_usd) DO NOTHING
                    """,
                    (symbol, purchase_date, price_usd),
                )

    def list_purchases(
        self, *, portfolio_only: bool = True, broker_only: bool = False
    ) -> list[PurchaseRecord]:
        allowed = portfolio_symbols(self.db_path) if portfolio_only else None
        broker_columns = ", broker_fills_json" if broker_only else ""
        broker_filter = "AND source IN ('ibkr', 'ibkr-open')" if broker_only else ""
        with self._connect() as connection:
            if connection.is_postgres:
                rows = connection.execute(
                    f"""
                    SELECT id, symbol, purchase_date, price_usd, shares, commission_usd,
                           side, source{broker_columns}
                    FROM purchase_journal
                    WHERE user_id = ?
                      AND purchase_date IS NOT NULL
                      AND TRIM(CAST(purchase_date AS TEXT)) <> ''
                      {broker_filter}
                    ORDER BY purchase_date, symbol, price_usd
                    """,
                    (connection.user_id,),
                ).fetchall()
            else:
                rows = connection.execute(
                    f"""
                    SELECT id, symbol, purchase_date, price_usd, shares, commission_usd,
                           side, source{broker_columns}
                    FROM purchase_journal
                    WHERE purchase_date IS NOT NULL
                      AND TRIM(purchase_date) <> ''
                      {broker_filter}
                    ORDER BY purchase_date, symbol, price_usd
                    """
                ).fetchall()

        records: list[PurchaseRecord] = []
        for row in rows:
            symbol = row["symbol"]
            if allowed is not None and symbol not in allowed:
                continue
            try:
                purchase_date = parse_date(row["purchase_date"])
                price_usd = float(row["price_usd"])
            except (ValueError, TypeError) as exc:
                logger.warning(
                    "Skipping purchase_journal id=%s symbol=%s: %s "
                    "(purchase_date=%r, price_usd=%r)",
                    row.get("id"),
                    symbol,
                    exc,
                    row.get("purchase_date"),
                    row.get("price_usd"),
                )
                continue
            side = str(row["side"] or "buy")
            reported_pnl = None
            fully_reported = False
            if broker_only and side == "sell" and row["broker_fills_json"]:
                fills = json.loads(row["broker_fills_json"])
                reported = [
                    amount[2]
                    for amount in fills.values()
                    if len(amount) == 3 and amount[2] is not None
                ]
                if reported:
                    reported_pnl = sum(reported)
                    fully_reported = len(reported) == len(fills)
            records.append(
                PurchaseRecord(
                    id=int(row["id"]),
                    symbol=symbol,
                    purchase_date=purchase_date,
                    price_usd=price_usd,
                    shares=float(row["shares"]) if row["shares"] is not None else None,
                    commission_usd=float(row["commission_usd"] or 0.0),
                    side=side,
                    source=str(row["source"] or "manual"),
                    reported_pnl_usd=reported_pnl,
                    pnl_fully_reported=fully_reported,
                )
            )
        return records

    def sync_broker_fills(
        self,
        symbol: str,
        purchase_date: date,
        price_usd: float,
        *,
        side: str,
        fills: Mapping[str, tuple[float, float] | BrokerFill],
    ) -> tuple[int, bool]:
        """Save fills in their journal lot and return added count and a legacy conflict flag."""
        imported: dict[str, BrokerFill] = {
            key: (amount[0], amount[1], amount[2] if len(amount) == 3 else None)
            for key, amount in fills.items()
        }
        with self._connect() as connection:
            user_column = "user_id, " if connection.is_postgres else ""
            user_placeholder = "?, " if connection.is_postgres else ""
            user_filter = "user_id = ? AND " if connection.is_postgres else ""
            user_value = (connection.user_id,) if connection.is_postgres else ()
            keys = (*user_value, symbol, purchase_date.isoformat(), price_usd, side)
            shares = round_shares(sum(amount[0] for amount in imported.values()))
            commission = round_money(sum(amount[1] for amount in imported.values()))
            if price_usd <= 0 or shares <= 0:
                raise ValueError("Broker fill price and shares must be positive")
            insert = connection.execute(
                f"""
                INSERT INTO purchase_journal (
                    {user_column}symbol, purchase_date, price_usd, side,
                    shares, commission_usd, source, broker_fills_json
                ) VALUES ({user_placeholder}?, ?, ?, ?, ?, ?, 'ibkr', ?)
                ON CONFLICT ({user_column}symbol, purchase_date, price_usd, side) DO NOTHING
                """,
                (*keys, shares, commission, json.dumps(imported)),
            )
            if insert.rowcount:
                return len(imported), False
            lock = "FOR UPDATE" if connection.is_postgres else ""
            row = connection.execute(
                f"""
                SELECT id, shares, commission_usd, source, broker_fills_json
                FROM purchase_journal
                WHERE {user_filter}symbol = ? AND purchase_date = ? AND price_usd = ? AND side = ?
                {lock}
                """,
                keys,
            ).fetchone()
            if row is None or row["source"] not in {"ibkr", "ibkr-open"}:
                return 0, True

            added = len(imported)
            if row["broker_fills_json"]:
                stored: dict[str, BrokerFill] = {
                    key: (
                        float(amount[0]),
                        float(amount[1]),
                        amount[2] if len(amount) == 3 else None,
                    )
                    for key, amount in json.loads(row["broker_fills_json"]).items()
                }
                imported = merge_broker_fills(stored, imported, combine=_keep_reported_gain)
                added = len(imported) - len(stored)
                if imported == stored:
                    return 0, False
            elif row["source"] == "ibkr":
                # Older versions kept only one row at this price/date. Link it
                # only when the imported fills explain the recorded amounts.
                recorded = (float(row["shares"] or 0), float(row["commission_usd"] or 0))
                if recorded == (shares, commission):
                    added = 0
                elif any(amount[:2] == recorded for amount in imported.values()):
                    added -= 1
                else:
                    return 0, True

            connection.execute(
                f"""
                UPDATE purchase_journal
                SET shares = ?, commission_usd = ?, source = 'ibkr', broker_fills_json = ?
                WHERE {user_filter}id = ?
                """,
                (
                    round_shares(sum(amount[0] for amount in imported.values())),
                    round_money(sum(amount[1] for amount in imported.values())),
                    json.dumps(imported),
                    *user_value,
                    row["id"],
                ),
            )
            return added, False

    def add_purchase(
        self,
        symbol: str,
        purchase_date: date,
        price_usd: float,
        *,
        shares: float | None = None,
        commission_usd: float = 0.0,
        side: str = "buy",
        source: str = "manual",
    ) -> PurchaseRecord:
        symbol = symbol.strip().upper()
        if not symbol:
            raise ValueError("Symbol is required")
        if price_usd <= 0:
            raise ValueError("Price must be positive")
        if shares is not None and shares <= 0:
            raise ValueError("Shares must be positive")
        if commission_usd < 0:
            raise ValueError("Commission cannot be negative")

        share_value = shares
        commission_value = commission_usd
        side_value = side.strip().lower() or "buy"
        source_value = source.strip().lower() or "manual"

        with self._connect() as connection:
            if connection.is_postgres:
                row = connection.execute(
                    """
                    INSERT INTO purchase_journal (
                      user_id, symbol, purchase_date, price_usd, shares,
                      commission_usd, side, source
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (user_id, symbol, purchase_date, price_usd, side) DO NOTHING
                    RETURNING id, symbol, purchase_date, price_usd, shares, commission_usd,
                              side, source
                    """,
                    (
                        connection.user_id,
                        symbol,
                        purchase_date.isoformat(),
                        price_usd,
                        share_value,
                        commission_value,
                        side_value,
                        source_value,
                    ),
                ).fetchone()
                if row is None:
                    row = connection.execute(
                        """
                        SELECT id, symbol, purchase_date, price_usd, shares, commission_usd,
                               side, source
                        FROM purchase_journal
                        WHERE user_id = ? AND symbol = ? AND purchase_date = ?
                          AND price_usd = ? AND side = ?
                        """,
                        (
                            connection.user_id,
                            symbol,
                            purchase_date.isoformat(),
                            price_usd,
                            side_value,
                        ),
                    ).fetchone()
            else:
                cursor = connection.execute(
                    """
                    INSERT INTO purchase_journal (
                      symbol, purchase_date, price_usd, shares, commission_usd, side, source
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(symbol, purchase_date, price_usd, side) DO NOTHING
                    """,
                    (
                        symbol,
                        purchase_date.isoformat(),
                        price_usd,
                        share_value,
                        commission_value,
                        side_value,
                        source_value,
                    ),
                )
                if cursor.rowcount == 0:
                    row = connection.execute(
                        """
                        SELECT id, symbol, purchase_date, price_usd, shares, commission_usd,
                               side, source
                        FROM purchase_journal
                        WHERE symbol = ? AND purchase_date = ? AND price_usd = ? AND side = ?
                        """,
                        (symbol, purchase_date.isoformat(), price_usd, side_value),
                    ).fetchone()
                else:
                    row = connection.execute(
                        """
                        SELECT id, symbol, purchase_date, price_usd, shares, commission_usd,
                               side, source
                        FROM purchase_journal WHERE id = ?
                        """,
                        (cursor.lastrowid,),
                    ).fetchone()

        if row is None:
            raise RuntimeError("Failed to save purchase")

        return PurchaseRecord(
            id=int(row["id"]),
            symbol=row["symbol"],
            purchase_date=parse_date(row["purchase_date"]),
            price_usd=float(row["price_usd"]),
            shares=float(row["shares"]) if row["shares"] is not None else None,
            commission_usd=float(row["commission_usd"] or 0.0),
            side=str(row["side"] or "buy"),
            source=str(row["source"] or "manual"),
        )

    def delete_purchase(self, purchase_id: int) -> bool:
        with self._connect() as connection:
            if connection.is_postgres:
                cursor = connection.execute(
                    "DELETE FROM purchase_journal WHERE user_id = ? AND id = ?",
                    (connection.user_id, purchase_id),
                )
            else:
                cursor = connection.execute(
                    "DELETE FROM purchase_journal WHERE id = ?",
                    (purchase_id,),
                )
            return bool(cursor.rowcount > 0)

    def delete_for_symbol(self, symbol: str, *, source: str | None = None) -> int:
        symbol = symbol.strip().upper()
        with self._connect() as connection:
            if connection.is_postgres:
                if source is None:
                    cursor = connection.execute(
                        "DELETE FROM purchase_journal WHERE user_id = ? AND symbol = ?",
                        (connection.user_id, symbol),
                    )
                else:
                    cursor = connection.execute(
                        """
                        DELETE FROM purchase_journal
                        WHERE user_id = ? AND symbol = ? AND source = ?
                        """,
                        (connection.user_id, symbol, source),
                    )
            elif source is None:
                cursor = connection.execute(
                    "DELETE FROM purchase_journal WHERE symbol = ?",
                    (symbol,),
                )
            else:
                cursor = connection.execute(
                    "DELETE FROM purchase_journal WHERE symbol = ? AND source = ?",
                    (symbol, source),
                )
            return int(cursor.rowcount or 0)

    def delete_for_symbol_in_date_range(
        self,
        symbol: str,
        *,
        source: str,
        start: date,
        end: date,
    ) -> int:
        """Delete journal rows for one symbol, source, and inclusive date range."""
        symbol = symbol.strip().upper()
        start_text = start.isoformat()
        end_text = end.isoformat()
        with self._connect() as connection:
            if connection.is_postgres:
                cursor = connection.execute(
                    """
                    DELETE FROM purchase_journal
                    WHERE user_id = ? AND symbol = ? AND source = ?
                      AND purchase_date >= ? AND purchase_date <= ?
                    """,
                    (connection.user_id, symbol, source, start_text, end_text),
                )
            else:
                cursor = connection.execute(
                    """
                    DELETE FROM purchase_journal
                    WHERE symbol = ? AND source = ?
                      AND purchase_date >= ? AND purchase_date <= ?
                    """,
                    (symbol, source, start_text, end_text),
                )
            return int(cursor.rowcount or 0)

    def delete_all(self) -> int:
        with self._connect() as connection:
            if connection.is_postgres:
                cursor = connection.execute(
                    "DELETE FROM purchase_journal WHERE user_id = ?",
                    (connection.user_id,),
                )
            else:
                cursor = connection.execute("DELETE FROM purchase_journal")
            return int(cursor.rowcount or 0)
