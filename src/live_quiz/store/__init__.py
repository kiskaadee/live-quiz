"""Unified SQLite persistence store and schema migrations for lmsd."""

from __future__ import annotations

from live_quiz.store.migrations import apply_migrations
from live_quiz.store.schema import (
    CURRENT_SCHEMA_VERSION,
    SCHEMA_V1_STATEMENTS,
    configure_connection,
)

__all__ = [
    "CURRENT_SCHEMA_VERSION",
    "SCHEMA_V1_STATEMENTS",
    "apply_migrations",
    "configure_connection",
]
