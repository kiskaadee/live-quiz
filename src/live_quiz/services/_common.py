"""Shared service utilities for identifiers, UTC timestamps, and SQLite write transactions."""

from __future__ import annotations

import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from uuid import uuid4


def utc_now_iso() -> str:
    """Return the current UTC timestamp in strict ISO-8601 format ending with 'Z'."""
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def new_id(prefix: str) -> str:
    """Generate an opaque flat identifier with the given domain prefix."""
    return f"{prefix}-{uuid4().hex[:12]}"


@contextmanager
def write_transaction(conn: sqlite3.Connection) -> Generator[None]:
    """Execute a mutation batch inside an explicit BEGIN IMMEDIATE transaction.

    Raises ``RuntimeError`` if ``conn`` already has an open transaction instead of
    silently rolling back caller-owned state.
    """
    if conn.in_transaction:
        raise RuntimeError("Nested write_transaction is not supported")
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise
    else:
        conn.commit()
