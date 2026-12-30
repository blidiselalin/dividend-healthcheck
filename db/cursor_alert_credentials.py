"""Application-wide encrypted credentials for Cursor portfolio alerts."""

from __future__ import annotations

import os
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import uuid4

from cryptography.fernet import Fernet, InvalidToken

from db.connection import open_app_db

if TYPE_CHECKING:
    from collections.abc import Iterator

    from db.connection import DbConnection


DEFAULT_CURSOR_KEY_NAME = "Portfolio news agent"
MAX_CURSOR_KEY_NAME_LENGTH = 80


@dataclass(frozen=True)
class CursorKeyDetails:
    name: str
    identifier: str


class CursorCredentialError(ValueError):
    """A configuration problem safe to show to an administrator."""


def _cipher() -> Fernet:
    key = os.environ.get("DIVIDENDSCOPE_ALERTS_ENCRYPTION_KEY", "").strip()
    try:
        return Fernet(key.encode("ascii"))
    except ValueError:
        raise CursorCredentialError(
            "Set DIVIDENDSCOPE_ALERTS_ENCRYPTION_KEY to a valid Fernet key "
            "in the server environment."
        ) from None


@contextmanager
def _connection() -> Iterator[DbConnection]:
    with open_app_db() as db:
        if not db.is_postgres:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "CREATE TABLE IF NOT EXISTS cursor_alert_credentials "
                "(id INTEGER PRIMARY KEY CHECK (id = 1), encrypted_key TEXT NOT NULL, "
                "key_name TEXT NOT NULL, key_identifier TEXT NOT NULL)"
            )
            columns = {
                row["name"]
                for row in db.execute("PRAGMA table_info(cursor_alert_credentials)").fetchall()
            }
            if "key_name" not in columns:
                db.execute(
                    "ALTER TABLE cursor_alert_credentials ADD COLUMN key_name TEXT "
                    "NOT NULL DEFAULT 'Portfolio news agent'"
                )
            if "key_identifier" not in columns:
                db.execute(
                    "ALTER TABLE cursor_alert_credentials ADD COLUMN key_identifier TEXT "
                    "NOT NULL DEFAULT ''"
                )
                db.execute(
                    "UPDATE cursor_alert_credentials SET key_identifier = ?",
                    (str(uuid4()),),
                )
            db.commit()
        yield db


def cursor_alerts_configured() -> bool:
    """Report whether the installation has an encrypted key and can read it."""
    if not os.environ.get("DIVIDENDSCOPE_ALERTS_ENCRYPTION_KEY"):
        return False
    try:
        return bool(load_cursor_key())
    except CursorCredentialError:
        return False


def load_cursor_key() -> str | None:
    """Read the server-side key for a review, without placing it in session state."""
    credential = _load_cursor_credential()
    return credential[0] if credential is not None else None


def load_cursor_key_details() -> CursorKeyDetails | None:
    """Read the display name and identifier of the usable saved key."""
    credential = _load_cursor_credential()
    return credential[1] if credential is not None else None


def _load_cursor_credential() -> tuple[str, CursorKeyDetails] | None:
    cipher = _cipher()
    with _connection() as db:
        row = db.execute(
            "SELECT encrypted_key, key_name, key_identifier "
            "FROM cursor_alert_credentials WHERE id = 1"
        ).fetchone()
    if row is None:
        return None
    try:
        encrypted_key = str(row["encrypted_key"]).encode("ascii")
        decrypted: bytes = cipher.decrypt(encrypted_key)
        api_key = decrypted.decode("utf-8")
    except (InvalidToken, UnicodeError):
        raise CursorCredentialError(
            "The saved Cursor key could not be read. Save it again."
        ) from None
    return api_key, CursorKeyDetails(row["key_name"], row["key_identifier"])


def _require_admin() -> None:
    from auth.user_context import is_app_admin

    if not is_app_admin():
        raise PermissionError("Only an administrator can change the Cursor key.")


def _cursor_key_name(name: str) -> str:
    name = name.strip() or DEFAULT_CURSOR_KEY_NAME
    if len(name) > MAX_CURSOR_KEY_NAME_LENGTH:
        raise CursorCredentialError(
            f"Enter a key name of up to {MAX_CURSOR_KEY_NAME_LENGTH} characters."
        )
    return name


def set_cursor_key(api_key: str | None, *, name: str = DEFAULT_CURSOR_KEY_NAME) -> None:
    """Save or remove the application-wide key for an administrator."""
    _require_admin()
    if api_key is None:
        with _connection() as db:
            db.execute("DELETE FROM cursor_alert_credentials WHERE id = 1")
        return

    key = api_key.strip()
    if not key or len(key) > 4096 or any(character.isspace() for character in key):
        raise CursorCredentialError("Enter a valid Cursor API key.")
    name = _cursor_key_name(name)
    encrypted = _cipher().encrypt(key.encode("utf-8")).decode("ascii")
    with _connection() as db:
        db.execute(
            "INSERT INTO cursor_alert_credentials "
            "(id, encrypted_key, key_name, key_identifier) VALUES (1, ?, ?, ?) "
            "ON CONFLICT (id) DO UPDATE SET encrypted_key = excluded.encrypted_key, "
            "key_name = excluded.key_name, key_identifier = excluded.key_identifier",
            (encrypted, name, str(uuid4())),
        )


def rename_cursor_key(identifier: str, name: str) -> None:
    """Rename the key shown in Admin without replacing the credential."""
    _require_admin()
    with _connection() as db:
        updated = db.execute(
            "UPDATE cursor_alert_credentials SET key_name = ? WHERE id = 1 AND key_identifier = ?",
            (_cursor_key_name(name), identifier),
        )
        if updated.rowcount != 1:
            raise CursorCredentialError("The saved Cursor key changed. Reload its settings.")
