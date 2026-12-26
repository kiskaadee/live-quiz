"""Shared service utilities for identifiers, UTC timestamps, and SQLite write transactions."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any, TypeVar
from uuid import uuid4

from pydantic import ValidationError

from live_quiz.ipc.errors import IpcDomainError
from live_quiz.schemas.base import UnsupportedSchemaVersionError

_T = TypeVar("_T")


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


def decode_stored_json(raw_json: str, *, label: str) -> Any:
    """Decode persisted JSON, mapping decode errors to CORRUPT."""
    try:
        return json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise IpcDomainError("CORRUPT", f"Stored {label} is corrupt: {exc}") from exc


def validate_stored(raw_json: str, validator: Callable[[Any], _T], *, label: str) -> _T:
    """Decode and validate a persisted JSON contract, mapping failures to CORRUPT."""
    decoded = decode_stored_json(raw_json, label=label)
    try:
        return validator(decoded)
    except (ValidationError, UnsupportedSchemaVersionError) as exc:
        raise IpcDomainError("CORRUPT", f"Stored {label} is corrupt: {exc}") from exc
