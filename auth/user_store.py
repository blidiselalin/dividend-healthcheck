"""
SQLite registry of signed-in Google accounts.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from config import DATA_DIR
from db.connection import open_app_db, use_cloud_sql
from db.parsing import parse_datetime

USERS_DB_PATH = DATA_DIR / "users.db"


@dataclass(frozen=True)
class AppUser:
    id: str
    email: str
    name: str | None
    picture_url: str | None
    created_at: datetime
    last_login_at: datetime
    is_active: bool
    is_admin: bool


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _admin_update_expr(*, is_postgres: bool) -> str:
    """Preserve admin if either existing row or login grants admin."""
    if is_postgres:
        # Works for BOOLEAN columns and legacy SMALLINT/INTEGER from SQLite import.
        return "(COALESCE(is_admin::int, 0) <> 0 OR ?::boolean)"
    return "MAX(is_admin, ?)"


def _bool_param(value: bool, *, is_postgres: bool):
    return bool(value) if is_postgres else int(value)


class UserStore:
    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = Path(db_path or USERS_DB_PATH)
        if not use_cloud_sql():
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_schema()

    def _connect(self):
        return open_app_db(self.db_path)

    def _ensure_schema(self) -> None:
        if use_cloud_sql():
            return
        with self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                  id TEXT PRIMARY KEY,
                  email TEXT NOT NULL UNIQUE,
                  name TEXT,
                  picture_url TEXT,
                  created_at TEXT NOT NULL,
                  last_login_at TEXT NOT NULL,
                  is_active INTEGER NOT NULL DEFAULT 1,
                  is_admin INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            columns = {row[1] for row in connection.execute("PRAGMA table_info(users)").fetchall()}
            if "settings" not in columns:
                connection.execute(
                    "ALTER TABLE users ADD COLUMN settings TEXT NOT NULL DEFAULT '{}'"
                )

    def get_sector_targets(self, user_id: str) -> dict[str, float]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT settings FROM users WHERE id = ?", (user_id,)
            ).fetchone()
        if row is None:
            return {}
        settings = row["settings"]
        if isinstance(settings, str):
            settings = json.loads(settings)
        return dict((settings or {}).get("sector_targets") or {})

    def set_sector_targets(self, user_id: str, weights: dict[str, float]) -> None:
        from services.sector_exposure import validate_sector_targets

        targets = validate_sector_targets(weights)
        payload = json.dumps(targets, allow_nan=False)
        with self._connect() as connection:
            if connection.is_postgres:
                cursor = connection.execute(
                    "UPDATE users SET settings = jsonb_set(settings, '{sector_targets}', ?::jsonb) "
                    "WHERE id = ?",
                    (payload, user_id),
                )
            else:
                row = connection.execute(
                    "SELECT settings FROM users WHERE id = ?", (user_id,)
                ).fetchone()
                if row is None:
                    raise ValueError("Sign in before saving sector targets.")
                settings = json.loads(row["settings"] or "{}")
                settings["sector_targets"] = targets
                cursor = connection.execute(
                    "UPDATE users SET settings = ? WHERE id = ?",
                    (json.dumps(settings, allow_nan=False), user_id),
                )
            if cursor.rowcount != 1:
                raise ValueError("Sign in before saving sector targets.")

    @staticmethod
    def _row_to_user(row: sqlite3.Row) -> AppUser:
        return AppUser(
            id=row["id"],
            email=row["email"],
            name=row["name"],
            picture_url=row["picture_url"],
            created_at=parse_datetime(row["created_at"]),
            last_login_at=parse_datetime(row["last_login_at"]),
            is_active=bool(row["is_active"]),
            is_admin=bool(row["is_admin"]),
        )

    def get_by_email(self, email: str) -> AppUser | None:
        normalized = email.strip().lower()
        if not normalized:
            return None
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM users WHERE lower(email) = ?", (normalized,)
            ).fetchone()
        return self._row_to_user(row) if row else None

    def upsert_from_login(
        self,
        *,
        user_id: str,
        email: str,
        name: str | None,
        picture_url: str | None,
        is_admin: bool = False,
    ) -> AppUser:
        now = _utc_now().isoformat()
        normalized_email = email.strip().lower()

        with self._connect() as connection:
            by_id = connection.execute(
                "SELECT id, email FROM users WHERE id = ?", (user_id,)
            ).fetchone()
            by_email = None
            if normalized_email:
                by_email = connection.execute(
                    "SELECT id, email FROM users WHERE lower(email) = ?",
                    (normalized_email,),
                ).fetchone()

            if by_id:
                admin_expr = _admin_update_expr(is_postgres=connection.is_postgres)
                connection.execute(
                    f"""
                    UPDATE users
                    SET email = ?, name = ?, picture_url = ?, last_login_at = ?,
                        is_admin = {admin_expr}
                    WHERE id = ?
                    """,
                    (
                        email,
                        name,
                        picture_url,
                        now,
                        _bool_param(is_admin, is_postgres=connection.is_postgres),
                        user_id,
                    ),
                )
            elif by_email:
                old_id = str(by_email["id"])
                if old_id != user_id:
                    from auth.migration import migrate_user_data_dir

                    migrate_user_data_dir(old_id, user_id)
                    admin_expr = _admin_update_expr(is_postgres=connection.is_postgres)
                    connection.execute(
                        f"""
                        UPDATE users
                        SET id = ?, name = ?, picture_url = ?, last_login_at = ?,
                            is_admin = {admin_expr}
                        WHERE lower(email) = ?
                        """,
                        (
                            user_id,
                            name,
                            picture_url,
                            now,
                            _bool_param(is_admin, is_postgres=connection.is_postgres),
                            normalized_email,
                        ),
                    )
            else:
                if connection.is_postgres:
                    connection.execute(
                        """
                        INSERT INTO users (
                          id, email, name, picture_url, created_at, last_login_at,
                          is_active, is_admin
                        ) VALUES (?, ?, ?, ?, ?::timestamptz, ?::timestamptz, TRUE, ?)
                        """,
                        (user_id, email, name, picture_url, now, now, bool(is_admin)),
                    )
                else:
                    connection.execute(
                        """
                        INSERT INTO users (
                          id, email, name, picture_url, created_at, last_login_at,
                          is_active, is_admin
                        ) VALUES (?, ?, ?, ?, ?, ?, 1, ?)
                        """,
                        (
                            user_id,
                            email,
                            name,
                            picture_url,
                            now,
                            now,
                            _bool_param(is_admin, is_postgres=False),
                        ),
                    )

        user = self.get_by_id(user_id)
        if user is None:
            raise RuntimeError("Failed to persist user after login")
        return user

    def get_by_id(self, user_id: str) -> AppUser | None:
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return self._row_to_user(row) if row else None

    def list_users(self) -> list[AppUser]:
        with self._connect() as connection:
            rows = connection.execute("SELECT * FROM users ORDER BY last_login_at DESC").fetchall()
        return [self._row_to_user(row) for row in rows]

    def set_active(self, user_id: str, *, active: bool) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE users SET is_active = ? WHERE id = ?",
                (
                    _bool_param(active, is_postgres=connection.is_postgres),
                    user_id,
                ),
            )
        return cursor.rowcount > 0

    def set_admin(self, user_id: str, *, admin: bool) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE users SET is_admin = ? WHERE id = ?",
                (
                    _bool_param(admin, is_postgres=connection.is_postgres),
                    user_id,
                ),
            )
        return cursor.rowcount > 0

    def count_users(self) -> int:
        with self._connect() as connection:
            row = connection.execute("SELECT COUNT(*) FROM users").fetchone()
        return int(row[0]) if row else 0
