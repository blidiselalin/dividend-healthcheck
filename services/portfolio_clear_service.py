"""Clear a portfolio within the import transaction and recover legacy SQLite snapshots."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from threading import Lock
from typing import Any

from db.connection import open_portfolio_db, use_cloud_sql
from services.portfolio_context import PortfolioContext, create_portfolio_context

logger = logging.getLogger(__name__)

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_LEGACY_RECOVERY_LOCK = Lock()


@dataclass(frozen=True)
class PortfolioClearResult:
    holdings: int
    journal: int
    receipts: int
    net_dividends: int
    deposits: int

    @property
    def total_rows(self) -> int:
        return self.holdings + self.journal + self.receipts + self.net_dividends + self.deposits


def _clear_session_caches() -> None:
    try:
        from services.portfolio_session import reset_portfolio_view_state

        reset_portfolio_view_state()
    except Exception as exc:  # noqa: BLE001
        logger.debug("Could not reset portfolio view state: %s", exc)


def clear_user_portfolio(
    *,
    db_path: Path | None = None,
    context: PortfolioContext | None = None,
    reset_session: bool = True,
) -> PortfolioClearResult:
    """Delete all holdings, journal, receipts, net dividends, and deposits."""
    ctx = context if context is not None else create_portfolio_context(db_path=db_path)
    receipts = ctx.receipts.delete_all()
    journal = ctx.journal.delete_all()
    net_dividends = ctx.dividends.delete_all()
    deposits = ctx.deposits.delete_all()
    holdings = ctx.portfolio.delete_all()
    if reset_session:
        _clear_session_caches()
    result = PortfolioClearResult(
        holdings=holdings,
        journal=journal,
        receipts=receipts,
        net_dividends=net_dividends,
        deposits=deposits,
    )
    logger.info(
        "Cleared portfolio: holdings=%d journal=%d receipts=%d net=%d deposits=%d",
        result.holdings,
        result.journal,
        result.receipts,
        result.net_dividends,
        result.deposits,
    )
    return result


@dataclass(frozen=True)
class _TableSnapshot:
    table: str
    columns: tuple[str, ...]
    rows: tuple[tuple[Any, ...], ...]


def _identifier(name: str) -> str:
    if not _IDENTIFIER.fullmatch(name):
        raise ValueError(f"Unexpected SQL identifier: {name}")
    return name


def _decode_cell(value: Any) -> Any:
    if not isinstance(value, dict) or "__t" not in value:
        return value
    kind = value.get("__t")
    raw = value.get("v")
    if kind == "datetime" and isinstance(raw, str):
        return datetime.fromisoformat(raw)
    if kind == "date" and isinstance(raw, str):
        return date.fromisoformat(raw)
    if kind == "decimal" and isinstance(raw, str):
        return Decimal(raw)
    return value


def _read_legacy_recovery(path: Path) -> list[_TableSnapshot] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        tables = []
        for item in payload["tables"]:
            columns = tuple(_identifier(str(column)) for column in item["columns"])
            rows = tuple(tuple(_decode_cell(cell) for cell in row) for row in item["rows"])
            tables.append(_TableSnapshot(_identifier(str(item["table"])), columns, rows))
        return tables
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
        logger.exception("Could not read replace recovery file %s", path)
        return None


def recover_interrupted_replace(*, db_path: Path | None = None) -> bool:
    """Restore a recovery file written by an older SQLite import."""
    if use_cloud_sql():
        return False
    path = Path(db_path) if db_path is not None else Path("data") / "portfolio.db"
    recovery_path = path.with_name(path.name + ".replace-recovery.json")
    with _LEGACY_RECOVERY_LOCK:
        tables = _read_legacy_recovery(recovery_path)
        if tables is None:
            return False
        with open_portfolio_db(db_path) as connection:
            if connection.is_postgres:
                return False
            for table in tables:
                connection.execute(f"DELETE FROM {table.table}")  # noqa: S608
                if not table.rows or not table.columns:
                    continue
                column_sql = ", ".join(table.columns)
                placeholders = ", ".join("?" for _ in table.columns)
                connection.executemany(
                    f"INSERT INTO {table.table} ({column_sql}) "  # noqa: S608
                    f"VALUES ({placeholders})",
                    table.rows,
                )
        recovery_path.unlink(missing_ok=True)
    logger.info("Restored a legacy SQLite portfolio snapshot")
    return True
