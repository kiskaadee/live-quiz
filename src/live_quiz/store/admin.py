"""Administrative SQLite provisioning, migration, and backup orchestration for lmsd."""

from __future__ import annotations

import os
import sqlite3
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

from live_quiz.store.backup import (
    _ensure_private_dirs,  # pyright: ignore[reportPrivateUsage]
    _fsync_path,  # pyright: ignore[reportPrivateUsage]
    _unlink_wal_sidecars,  # pyright: ignore[reportPrivateUsage]
    backup_db,
)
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
    "restore_db",
]


def _set_db_permissions(db_path: Path, mode: int) -> None:
    if os.name == "posix":
        for path in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
            if path.exists():
                os.chmod(path, mode)


def _create_private_db_file(db_path: Path, mode: int) -> None:
    fd = os.open(db_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, mode)
    os.close(fd)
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

    Creates missing parent directories with mode ``0o700``, pre-creates the DB
    file atomically with ``mode`` (default ``0o600``), and applies initial schema
    migrations when ``db_path`` does not exist. On an existing database, inspects
    health first and fails closed with ``DbHealthError`` for ``CORRUPT``,
    ``UNSUPPORTED_SCHEMA``, or ``MISSING_OR_LOCKED`` without overwriting data.
    """
    try:
        exists = db_path.exists()
    except PermissionError as exc:
        raise DbHealthError(
            "MISSING_OR_LOCKED",
            f"Database path is inaccessible ({db_path}): {exc}",
        ) from exc
    if exists:
        status = inspect_db_health(db_path)
        if status.ok:
            _set_db_permissions(db_path, mode)
            return CURRENT_SCHEMA_VERSION
        if status.error_code == "MIGRATION_REQUIRED":
            _set_db_permissions(db_path, mode)
            version = _apply_migrations_to_path(db_path)
            _set_db_permissions(db_path, mode)
            return version
        # Why: Fail closed without mutating or overwriting corrupt, locked, or
        # newer-version databases so operators retain forensic/recovery evidence.
        raise _raise_health_error(status)

    _ensure_private_dirs(db_path.parent, mode=0o700)
    _create_private_db_file(db_path, mode)
    try:
        version = _apply_migrations_to_path(db_path)
        _set_db_permissions(db_path, mode)
    except Exception:
        db_path.unlink(missing_ok=True)
        _unlink_wal_sidecars(db_path)
        raise
    return version


def migrate_db(
    db_path: Path,
    *,
    backup_dir: Path | None = None,
    mode: int = 0o600,
) -> int:
    """Migrate an existing SQLite database to ``CURRENT_SCHEMA_VERSION``.

    Inspects database health first and fails closed with ``DbHealthError`` on
    unprovisioned, locked, corrupt, or unsupported-schema databases. When a
    migration is required and ``backup_dir`` is provided, writes a verified
    pre-migration backup via ``backup_db`` before applying migrations. Enforces
    ``mode`` (default ``0o600``) on the database and WAL sidecars.
    """
    status = inspect_db_health(db_path)
    if status.ok:
        # Why: Skip creating redundant backups when the schema is already current,
        # while still enforcing owner-only permissions on the DB and WAL sidecars.
        _set_db_permissions(db_path, mode)
        return CURRENT_SCHEMA_VERSION

    if status.error_code != "MIGRATION_REQUIRED":
        raise _raise_health_error(status)

    if backup_dir is not None:
        _ensure_private_dirs(backup_dir, mode=0o700)
        timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        backup_name = f"{db_path.stem}-pre-v{CURRENT_SCHEMA_VERSION}-{timestamp}.sqlite3"
        backup_path = backup_dir / backup_name
        backup_db(db_path, backup_path)

    _set_db_permissions(db_path, mode)
    version = _apply_migrations_to_path(db_path)
    _set_db_permissions(db_path, mode)
    return version


def restore_db(
    backup_path: Path,
    db_path: Path,
    *,
    pre_restore_backup_dir: Path | None = None,
    mode: int = 0o600,
) -> int:
    """Restore ``db_path`` atomically from a verified SQLite backup at ``backup_path``.

    Validates ``backup_path`` via ``inspect_db_health`` first and fails closed
    with ``DbHealthError`` without creating parent directories or modifying
    ``db_path`` if the backup is missing, locked, corrupt, or schema-incompatible.
    Stages the backup into ``db_path.parent`` using SQLite's online ``backup()``
    API, re-checks integrity with ``PRAGMA quick_check``, optionally captures a
    pre-restore safety backup when ``pre_restore_backup_dir`` is set and
    ``db_path`` already exists, and atomically promotes the staged file with
    owner-only permissions (default ``0o600``).
    """
    # Why: Validate the candidate backup before creating target directories or
    # mutating db_path so invalid backups fail closed with zero side effects.
    status = inspect_db_health(backup_path)
    if not status.ok:
        raise _raise_health_error(status)

    _ensure_private_dirs(db_path.parent, mode=0o700)
    # Why: Stage inside db_path.parent so os.replace is same-filesystem and atomic.
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{db_path.name}.",
        suffix=".tmp",
        dir=db_path.parent,
    )
    os.close(fd)
    stage_path = Path(tmp_name)
    if os.name == "posix":
        os.chmod(stage_path, mode)

    try:
        source_conn: sqlite3.Connection | None = None
        stage_conn: sqlite3.Connection | None = None
        try:
            # Why: Use read-only URI + SQLite backup() so WAL-mode backups are
            # copied consistently without mutating the backup artifact.
            source_uri = f"file:{quote(str(backup_path))}?mode=ro"
            source_conn = sqlite3.connect(source_uri, uri=True)
            stage_conn = sqlite3.connect(stage_path)
            source_conn.backup(stage_conn)
            quick_check_rows = stage_conn.execute("PRAGMA quick_check").fetchall()
            if quick_check_rows != [("ok",)]:
                raise DbHealthError(
                    "CORRUPT",
                    f"Staged restore failed PRAGMA quick_check: {quick_check_rows!r}",
                )
        finally:
            if stage_conn is not None:
                stage_conn.close()
            if source_conn is not None:
                source_conn.close()

        if pre_restore_backup_dir is not None and db_path.exists():
            _ensure_private_dirs(pre_restore_backup_dir, mode=0o700)
            timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            safety_path = (
                pre_restore_backup_dir / f"{db_path.stem}-pre-restore-{timestamp}.sqlite3"
            )
            backup_db(db_path, safety_path)
            _set_db_permissions(safety_path, mode)

        # Why: Flush staged bytes before atomic rename, clear stale WAL sidecars
        # belonging to the replaced DB, and fsync the parent directory entry.
        _fsync_path(stage_path)
        _set_db_permissions(stage_path, mode)
        os.replace(stage_path, db_path)
        _unlink_wal_sidecars(db_path)
        _set_db_permissions(db_path, mode)
        _fsync_path(db_path.parent, is_directory=True)
    finally:
        stage_path.unlink(missing_ok=True)
        _unlink_wal_sidecars(stage_path)

    return CURRENT_SCHEMA_VERSION
