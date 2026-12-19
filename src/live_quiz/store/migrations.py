"""Idempotent SQLite schema migration runner for the unified lmsd store."""

from __future__ import annotations

import sqlite3

from live_quiz.schemas.base import UnsupportedSchemaVersionError
from live_quiz.store.schema import (
    CURRENT_SCHEMA_VERSION,
    SCHEMA_V1_STATEMENTS,
    configure_connection,
)


def apply_migrations(conn: sqlite3.Connection) -> int:
    """Configure the connection and migrate the database to ``CURRENT_SCHEMA_VERSION``.

    Raises ``RuntimeError`` without mutating the database if ``conn`` already has
    an open transaction, and raises ``UnsupportedSchemaVersionError`` (a
    ``ValueError`` subclass) without mutating the database if ``PRAGMA user_version``
    exceeds ``CURRENT_SCHEMA_VERSION``.
    """
    if conn.in_transaction:
        raise RuntimeError(
            "apply_migrations() cannot run inside an already-open transaction"
        )

    # Why: Check user_version before configure_connection() so a DELETE-mode
    # future-version database is never switched to WAL on disk before rejecting it.
    version_row = conn.execute("PRAGMA user_version").fetchone()
    user_version = int(version_row[0]) if version_row is not None else 0

    if user_version > CURRENT_SCHEMA_VERSION:
        raise UnsupportedSchemaVersionError(
            f"Unsupported SQLite schema version {user_version}; "
            f"maximum supported version is {CURRENT_SCHEMA_VERSION}"
        )

    configure_connection(conn)

    if user_version == CURRENT_SCHEMA_VERSION:
        return CURRENT_SCHEMA_VERSION

    # Why: Execute individual DDL statements inside BEGIN IMMEDIATE rather than
    # executescript(), which issues an implicit COMMIT and breaks atomic rollback.
    conn.execute("BEGIN IMMEDIATE")
    try:
        for statement in SCHEMA_V1_STATEMENTS:
            conn.execute(statement)
        conn.execute(f"PRAGMA user_version = {CURRENT_SCHEMA_VERSION}")
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise

    return CURRENT_SCHEMA_VERSION
