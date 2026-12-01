"""Normalize date values from PostgreSQL (date/datetime) and SQLite (ISO text)."""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any


def parse_date(value: Any) -> date:
    """Parse a DB column to ``date`` (never call ``date.fromisoformat`` on row values)."""
    if value is None:
        raise ValueError("date value is null")
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        raise ValueError("date value is empty")
    if "T" in text:
        text = text.split("T", 1)[0]
    elif " " in text:
        text = text.split(" ", 1)[0]
    return date.fromisoformat(text)


def parse_optional_date(value: Any) -> date | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return parse_date(value)


def parse_datetime(value: Any) -> datetime:
    """Read a timestamp from PostgreSQL or its SQLite ISO representation."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
