"""Fail-closed SQLite database health inspection and verified connection opening."""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from live_quiz.store.schema import CURRENT_SCHEMA_VERSION, SCHEMA_V1_TABLES, configure_connection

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


_INACCESSIBLE_SQLITE_PRIMARY_CODES: frozenset[int] = frozenset(
    {
        sqlite3.SQLITE_PERM,
        sqlite3.SQLITE_BUSY,
        sqlite3.SQLITE_LOCKED,
        sqlite3.SQLITE_READONLY,
        sqlite3.SQLITE_CANTOPEN,
    }
)
_INACCESSIBLE_ERROR_TOKENS: tuple[str, ...] = (
    "locked",
    "busy",
    "unable to open",
    "permission",
    "readonly",
)


def inspect_db_health(db_path: Path) -> DbHealthStatus:
    """Inspect a SQLite database without mutating schema/data or creating missing DB files.

    Verifies existence, file type, readability, lock availability, structural
    integrity (``PRAGMA quick_check``), ``PRAGMA user_version`` against
    ``CURRENT_SCHEMA_VERSION``, and presence of all expected v1 application
    tables in ``sqlite_master`` when the schema version matches.

    Note: Opening a WAL-mode database with ``?mode=ro`` still requires SQLite
    to access or create ``-shm``/``-wal`` sidecars when absent, so a healthy WAL
    database in a read-only parent directory without sidecars fails closed as
    ``MISSING_OR_LOCKED``.
    """
    # Why: Check existence and directory status before calling sqlite3.connect so
    # missing, inaccessible, or directory paths fail closed without touching the filesystem.
    try:
        exists = db_path.exists()
        is_dir = db_path.is_dir() if exists else False
    except PermissionError as exc:
        return DbHealthStatus(
            ok=False,
            error_code="MISSING_OR_LOCKED",
            schema_version=None,
            detail=f"Database path is inaccessible ({db_path}): {exc}",
        )
    if not exists:
        return DbHealthStatus(
            ok=False,
            error_code="NOT_PROVISIONED",
            schema_version=None,
            detail=f"Database file does not exist: {db_path}",
        )
    if is_dir:
        return DbHealthStatus(
            ok=False,
            error_code="MISSING_OR_LOCKED",
            schema_version=None,
            detail=f"Database path is a directory: {db_path}",
        )

    # Why: URI ?mode=ro prevents schema/data writes and missing-DB creation,
    # while timeout=0.05 fails fast when another process holds an exclusive lock.
    # Note that WAL-mode databases may still require -shm/-wal sidecar access.
    ro_uri = f"file:{quote(os.fspath(db_path), safe='/')}?mode=ro"
    conn: sqlite3.Connection | None = None
    present_tables: set[str] | None = None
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
        if user_version == CURRENT_SCHEMA_VERSION:
            table_rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
            present_tables = {str(row[0]) for row in table_rows}
    except sqlite3.OperationalError as exc:
        # Why: OperationalError is a DatabaseError subclass; inspect its SQLite
        # primary result code and message first so lock contention and read/open
        # access failures (including WAL sidecar creation on read-only storage)
        # map to MISSING_OR_LOCKED rather than CORRUPT.
        primary_code = exc.sqlite_errorcode & 0xFF
        msg = str(exc).lower()
        if primary_code in _INACCESSIBLE_SQLITE_PRIMARY_CODES or any(
            token in msg for token in _INACCESSIBLE_ERROR_TOKENS
        ):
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

    missing_tables = sorted(SCHEMA_V1_TABLES - (present_tables or set()))
    if missing_tables:
        return DbHealthStatus(
            ok=False,
            error_code="CORRUPT",
            schema_version=user_version,
            detail=(
                f"Database at schema version {user_version} is missing required tables: "
                f"{', '.join(missing_tables)}"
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
