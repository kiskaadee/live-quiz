"""Fail-closed SQLite database health inspection and verified connection opening."""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from live_quiz.store.schema import CURRENT_SCHEMA_VERSION, configure_connection

DbErrorCode = Literal[
    "NOT_PROVISIONED",
    "MISSING_OR_LOCKED",
    "CORRUPT",
    "MIGRATION_REQUIRED",
    "UNSUPPORTED_SCHEMA",
]


@dataclass(frozen=True, slots=True)
class DbHealthStatus:
    """Result of non-mutating SQLite database health inspection."""

    ok: bool
    error_code: DbErrorCode | None
    schema_version: int | None
    detail: str


class DbHealthError(Exception):
    """Raised when a SQLite database fails fail-closed health verification."""

    def __init__(self, code: DbErrorCode, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


def inspect_db_health(db_path: Path) -> DbHealthStatus:
    """Inspect a SQLite database without mutating it or creating files/sidecars.

    Verifies existence, file type, readability, lock availability, structural
    integrity (``PRAGMA quick_check``), and ``PRAGMA user_version`` against
    ``CURRENT_SCHEMA_VERSION``.
    """
    # Why: Check existence, directory status, and permissions before calling sqlite3.connect
    # so missing or unreadable paths fail closed without touching the filesystem.
    if not db_path.exists():
        return DbHealthStatus(
            ok=False,
            error_code="NOT_PROVISIONED",
            schema_version=None,
            detail=f"Database file does not exist: {db_path}",
        )
    if db_path.is_dir():
        return DbHealthStatus(
            ok=False,
            error_code="MISSING_OR_LOCKED",
            schema_version=None,
            detail=f"Database path is a directory: {db_path}",
        )
    if not os.access(db_path, os.R_OK):
        return DbHealthStatus(
            ok=False,
            error_code="MISSING_OR_LOCKED",
            schema_version=None,
            detail=f"Database file is not readable: {db_path}",
        )

    # Why: URI ?mode=ro prevents SQLite from creating WAL/SHM sidecars or repairing
    # corrupt files, and timeout=0.05 fails fast when another process holds an exclusive lock.
    ro_uri = f"file:{quote(os.fspath(db_path), safe='/')}?mode=ro"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(ro_uri, uri=True, timeout=0.05)
        quick_check_rows = conn.execute("PRAGMA quick_check").fetchall()
        if quick_check_rows != [("ok",)]:
            return DbHealthStatus(
                ok=False,
                error_code="CORRUPT",
                schema_version=None,
                detail=f"SQLite quick_check failed for {db_path}: {quick_check_rows!r}",
            )

        version_row = conn.execute("PRAGMA user_version").fetchone()
        user_version = int(version_row[0]) if version_row is not None else 0
    except PermissionError as exc:
        return DbHealthStatus(
            ok=False,
            error_code="MISSING_OR_LOCKED",
            schema_version=None,
            detail=f"Database file is not readable ({db_path}): {exc}",
        )
    except sqlite3.OperationalError as exc:
        # Why: OperationalError is a DatabaseError subclass; inspect its message first so
        # lock contention and open failures map to MISSING_OR_LOCKED rather than CORRUPT.
        msg = str(exc).lower()
        if any(token in msg for token in ("locked", "busy", "unable to open", "permission")):
            return DbHealthStatus(
                ok=False,
                error_code="MISSING_OR_LOCKED",
                schema_version=None,
                detail=f"Database is locked or inaccessible ({db_path}): {exc}",
            )
        return DbHealthStatus(
            ok=False,
            error_code="CORRUPT",
            schema_version=None,
            detail=f"Database operational failure ({db_path}): {exc}",
        )
    except sqlite3.DatabaseError as exc:
        return DbHealthStatus(
            ok=False,
            error_code="CORRUPT",
            schema_version=None,
            detail=f"Database appears corrupt ({db_path}): {exc}",
        )
    finally:
        if conn is not None:
            conn.close()

    if user_version < CURRENT_SCHEMA_VERSION:
        return DbHealthStatus(
            ok=False,
            error_code="MIGRATION_REQUIRED",
            schema_version=user_version,
            detail=(
                f"Database schema version {user_version} is outdated; "
                f"expected {CURRENT_SCHEMA_VERSION}"
            ),
        )
    if user_version > CURRENT_SCHEMA_VERSION:
        return DbHealthStatus(
            ok=False,
            error_code="UNSUPPORTED_SCHEMA",
            schema_version=user_version,
            detail=(
                f"Database schema version {user_version} exceeds supported "
                f"version {CURRENT_SCHEMA_VERSION}"
            ),
        )

    return DbHealthStatus(
        ok=True,
        error_code=None,
        schema_version=user_version,
        detail=f"Database healthy at schema version {user_version}",
    )


def open_verified_connection(db_path: Path) -> sqlite3.Connection:
    """Verify database health and return a configured read-write SQLite connection.

    Raises ``DbHealthError`` without creating or mutating the database if
    ``inspect_db_health(db_path)`` reports an unhealthy state.
    """
    status = inspect_db_health(db_path)
    if not status.ok:
        code: DbErrorCode = (
            status.error_code if status.error_code is not None else "MISSING_OR_LOCKED"
        )
        raise DbHealthError(code, status.detail)

    conn = sqlite3.connect(db_path)
    try:
        configure_connection(conn)
    except Exception:
        conn.close()
        raise
    return conn
