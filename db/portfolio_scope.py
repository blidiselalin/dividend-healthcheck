"""Portfolio store helpers for PostgreSQL user_id scoping."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any


def pf_filter(connection: Any, column: str = "user_id") -> tuple[str, Sequence[Any]]:
    if connection.is_postgres:
        return f"{column} = ?", (connection.user_id,)
    return "1=1", ()
