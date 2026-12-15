"""Administrative SQLite provisioning, migration, and backup orchestration for lmsd."""

from __future__ import annotations

import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from live_quiz.store.backup import backup_db
from live_quiz.store.health import (
    DbErrorCode,
    DbHealthError,
    DbHealthStatus,
    inspect_db_health,
)
from live_quiz.store.migrations import apply_migrations
from live_quiz.store.schema import CURRENT_SCHEMA_VERSION

__all__ = [
    "backup_db",
    "inspect_db_health",
    "migrate_db",
    "provision_db",
]


def _set_db_permissions(db_path: Path, mode: int) -> None:
    if os.name == "posix":
        os.chmod(db_path, mode)


def _apply_migrations_to_path(db_path: Path) -> int:
    conn = sqlite3.connect(db_path)
    try:
        return apply_migrations(conn)
    finally:
        conn.close()


def _raise_health_error(status: DbHealthStatus) -> DbHealthError:
    code: DbErrorCode = status.error_code if status.error_code is not None else "MISSING_OR_LOCKED"
    return DbHealthError(code, status.detail)


def provision_db(db_path: Path, *, mode: int = 0o600) -> int:
    """Provision a SQLite database at ``db_path`` idempotently and return schema version.

    Creates parent directories and applies initial schema migrations when ``db_path``
    does not exist. On an existing database, inspects health first and fails closed
    with ``DbHealthError`` for ``CORRUPT``, ``UNSUPPORTED_SCHEMA``, or
    ``MISSING_OR_LOCKED`` without overwriting data.
    """
    if db_path.exists():
        status = inspect_db_health(db_path)
        if status.ok:
            _set_db_permissions(db_path, mode)
            return CURRENT_SCHEMA_VERSION
        if status.error_code == "MIGRATION_REQUIRED":
            version = _apply_migrations_to_path(db_path)
            _set_db_permissions(db_path, mode)
            return version
        # Why: Fail closed without mutating or overwriting corrupt, locked, or
        # newer-version databases so operators retain forensic/recovery evidence.
        raise _raise_health_error(status)

    db_path.parent.mkdir(parents=True, exist_ok=True)
    version = _apply_migrations_to_path(db_path)
    _set_db_permissions(db_path, mode)
    return version


def migrate_db(db_path: Path, *, backup_dir: Path | None = None) -> int:
    """Migrate an existing SQLite database to ``CURRENT_SCHEMA_VERSION``.

    Inspects database health first and fails closed with ``DbHealthError`` on
    unprovisioned, locked, corrupt, or unsupported-schema databases. When a
    migration is required and ``backup_dir`` is provided, writes a verified
    pre-migration backup via ``backup_db`` before applying migrations.
    """
    status = inspect_db_health(db_path)
    if status.ok:
        # Why: Skip creating redundant backups when the schema is already current.
        return CURRENT_SCHEMA_VERSION

    if status.error_code != "MIGRATION_REQUIRED":
        raise _raise_health_error(status)

    if backup_dir is not None:
        backup_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        backup_name = f"{db_path.stem}-pre-v{CURRENT_SCHEMA_VERSION}-{timestamp}.sqlite3"
        backup_path = backup_dir / backup_name
        backup_db(db_path, backup_path)

    return _apply_migrations_to_path(db_path)
