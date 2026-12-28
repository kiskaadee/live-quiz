"""Unified SQLite persistence store and schema migrations for lmsd."""

from __future__ import annotations

from live_quiz.store.admin import (
    migrate_db,
    provision_db,
    restore_db,
)
from live_quiz.store.backup import (
    BackupVerificationError,
    backup_db,
    backup_db_async,
    prune_backups,
)
from live_quiz.store.health import (
    DbErrorCode,
    DbHealthError,
    DbHealthStatus,
    inspect_db_health,
    open_verified_connection,
)
from live_quiz.store.migrations import apply_migrations
from live_quiz.store.reconcile import reconcile_startup_attempts
from live_quiz.store.schema import (
    CURRENT_SCHEMA_VERSION,
    SCHEMA_V1_STATEMENTS,
    SCHEMA_V1_TABLES,
    configure_connection,
)

__all__ = [
    "BackupVerificationError",
    "CURRENT_SCHEMA_VERSION",
    "DbErrorCode",
    "DbHealthError",
    "DbHealthStatus",
    "SCHEMA_V1_STATEMENTS",
    "SCHEMA_V1_TABLES",
    "apply_migrations",
    "backup_db",
    "backup_db_async",
    "configure_connection",
    "inspect_db_health",
    "migrate_db",
    "open_verified_connection",
    "provision_db",
    "prune_backups",
    "reconcile_startup_attempts",
    "restore_db",
]
