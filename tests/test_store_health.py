from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from live_quiz.store.health import (
    DbHealthError,
    DbHealthStatus,
    inspect_db_health,
    open_verified_connection,
)
from live_quiz.store.migrations import apply_migrations
from live_quiz.store.schema import CURRENT_SCHEMA_VERSION


def _create_migrated_db(db_path: Path) -> None:
    """Provision and migrate a file-backed SQLite database to CURRENT_SCHEMA_VERSION."""
    conn = sqlite3.connect(db_path)
    try:
        apply_migrations(conn)
    finally:
        conn.close()


def _read_user_version(db_path: Path) -> int:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("PRAGMA user_version").fetchone()
        assert row is not None
        return int(row[0])
    finally:
        conn.close()


def test_healthy_migrated_db_passes_health_check_and_opens_connection(tmp_path: Path) -> None:
    assert CURRENT_SCHEMA_VERSION == 1
    db_path = tmp_path / "lms.sqlite3"
    _create_migrated_db(db_path)

    status = inspect_db_health(db_path)
    assert isinstance(status, DbHealthStatus)
    assert status.ok is True
    assert status.error_code is None
    assert status.schema_version == 1
    assert status.detail

    conn = open_verified_connection(db_path)
    try:
        fk_row = conn.execute("PRAGMA foreign_keys").fetchone()
        assert fk_row is not None and int(fk_row[0]) == 1
        table_count = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchone()
        assert table_count is not None and int(table_count[0]) > 0
    finally:
        conn.close()


@pytest.mark.parametrize(
    "relative_path",
    [
        Path("missing.sqlite3"),
        Path("nonexistent_dir") / "nested" / "lms.sqlite3",
    ],
)
def test_unprovisioned_missing_db_fails_closed_without_creating_files(
    tmp_path: Path, relative_path: Path
) -> None:
    db_path = tmp_path / relative_path

    status = inspect_db_health(db_path)
    assert status.ok is False
    assert status.error_code == "NOT_PROVISIONED"
    assert status.schema_version is None
    assert status.detail

    with pytest.raises(DbHealthError) as exc_info:
        open_verified_connection(db_path)
    assert exc_info.value.code == "NOT_PROVISIONED"
    assert exc_info.value.detail

    # Why: Fail-closed inspection must never touch the filesystem or create parent dirs/DB files.
    assert not db_path.exists()
    assert list(tmp_path.iterdir()) == []


def test_directory_path_fails_closed_as_missing_or_locked(tmp_path: Path) -> None:
    db_dir = tmp_path / "dir_not_db.sqlite3"
    db_dir.mkdir()

    status = inspect_db_health(db_dir)
    assert status.ok is False
    assert status.error_code == "MISSING_OR_LOCKED"
    assert status.detail

    with pytest.raises(DbHealthError) as exc_info:
        open_verified_connection(db_dir)
    assert exc_info.value.code == "MISSING_OR_LOCKED"


def test_exclusively_locked_db_fails_closed_as_missing_or_locked(tmp_path: Path) -> None:
    db_path = tmp_path / "locked.sqlite3"
    _create_migrated_db(db_path)

    # Why: In WAL mode, BEGIN EXCLUSIVE alone permits concurrent readers; setting
    # locking_mode = EXCLUSIVE and executing a write holds an exclusive OS file lock.
    locker = sqlite3.connect(db_path)
    try:
        locker.execute("PRAGMA locking_mode = EXCLUSIVE")
        locker.execute("BEGIN EXCLUSIVE")
        locker.execute(
            "INSERT INTO workspaces (workspace_id, root_path, label, created_at) "
            "VALUES ('ws-lock', '/tmp/lock', 'Locked', '2026-12-15T00:00:00Z')"
        )

        status = inspect_db_health(db_path)
        assert status.ok is False
        assert status.error_code == "MISSING_OR_LOCKED"
        assert status.detail

        with pytest.raises(DbHealthError) as exc_info:
            open_verified_connection(db_path)
        assert exc_info.value.code == "MISSING_OR_LOCKED"
    finally:
        if locker.in_transaction:
            locker.rollback()
        locker.close()


def test_unreadable_permissions_fails_closed_as_missing_or_locked(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root bypasses POSIX file mode 0o000")

    db_path = tmp_path / "unreadable.sqlite3"
    _create_migrated_db(db_path)
    db_path.chmod(0o000)
    try:
        status = inspect_db_health(db_path)
        assert status.ok is False
        assert status.error_code == "MISSING_OR_LOCKED"
        assert status.detail

        with pytest.raises(DbHealthError) as exc_info:
            open_verified_connection(db_path)
        assert exc_info.value.code == "MISSING_OR_LOCKED"
    finally:
        db_path.chmod(0o600)


def test_readonly_dir_wal_db_fails_closed_as_missing_or_locked_not_corrupt(
    tmp_path: Path,
) -> None:
    if os.geteuid() == 0:
        pytest.skip("root bypasses POSIX directory mode 0o555")

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    db_path = state_dir / "lms.sqlite3"
    _create_migrated_db(db_path)
    for sidecar in state_dir.glob("lms.sqlite3-*"):
        sidecar.unlink()

    state_dir.chmod(0o555)
    try:
        status = inspect_db_health(db_path)
        assert status.ok is False
        assert status.error_code == "MISSING_OR_LOCKED"
        assert status.detail

        with pytest.raises(DbHealthError) as exc_info:
            open_verified_connection(db_path)
        assert exc_info.value.code == "MISSING_OR_LOCKED"
    finally:
        state_dir.chmod(0o755)

    restored = inspect_db_health(db_path)
    assert restored.ok is True
    assert restored.error_code is None


def test_unsearchable_parent_dir_fails_closed_as_missing_or_locked(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root bypasses POSIX directory mode 0o000")

    noexec_dir = tmp_path / "noexec"
    noexec_dir.mkdir()
    db_path = noexec_dir / "lms.sqlite3"
    _create_migrated_db(db_path)

    noexec_dir.chmod(0o000)
    try:
        # Why: An unsearchable parent directory makes db_path.exists() raise
        # PermissionError; health inspection must fail closed as MISSING_OR_LOCKED.
        status = inspect_db_health(db_path)
        assert status.ok is False
        assert status.error_code == "MISSING_OR_LOCKED"

        with pytest.raises(DbHealthError) as exc_info:
            open_verified_connection(db_path)
        assert exc_info.value.code == "MISSING_OR_LOCKED"
    finally:
        noexec_dir.chmod(0o700)


def test_corrupted_db_header_fails_closed_without_mutating_file(tmp_path: Path) -> None:
    db_path = tmp_path / "corrupt.sqlite3"
    corrupt_bytes = b"not a valid sqlite3 database header!!\x00\xff\xfe"
    db_path.write_bytes(corrupt_bytes)

    status = inspect_db_health(db_path)
    assert status.ok is False
    assert status.error_code == "CORRUPT"
    assert status.detail

    with pytest.raises(DbHealthError) as exc_info:
        open_verified_connection(db_path)
    assert exc_info.value.code == "CORRUPT"

    # Why: Corrupt DBs must not be repaired, overwritten, or given WAL/SHM sidecar files.
    assert db_path.read_bytes() == corrupt_bytes
    assert {p.name for p in tmp_path.iterdir()} == {"corrupt.sqlite3"}


def test_outdated_schema_fails_closed_without_auto_migration(tmp_path: Path) -> None:
    db_path = tmp_path / "outdated.sqlite3"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA user_version = 0")
        conn.commit()
    finally:
        conn.close()

    status = inspect_db_health(db_path)
    assert status.ok is False
    assert status.error_code == "MIGRATION_REQUIRED"
    assert status.schema_version == 0
    assert status.detail

    with pytest.raises(DbHealthError) as exc_info:
        open_verified_connection(db_path)
    assert exc_info.value.code == "MIGRATION_REQUIRED"

    # Why: Health inspection and connection opening must never silently auto-migrate.
    assert _read_user_version(db_path) == 0


@pytest.mark.parametrize("future_version", [2, 99])
def test_newer_unsupported_schema_fails_closed_without_mutation(
    tmp_path: Path, future_version: int
) -> None:
    db_path = tmp_path / f"future_v{future_version}.sqlite3"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(f"PRAGMA user_version = {future_version}")
        conn.commit()
    finally:
        conn.close()

    status = inspect_db_health(db_path)
    assert status.ok is False
    assert status.error_code == "UNSUPPORTED_SCHEMA"
    assert status.schema_version == future_version
    assert status.detail

    with pytest.raises(DbHealthError) as exc_info:
        open_verified_connection(db_path)
    assert exc_info.value.code == "UNSUPPORTED_SCHEMA"

    assert _read_user_version(db_path) == future_version


def test_schema_less_db_stamped_v1_fails_closed_as_corrupt(tmp_path: Path) -> None:
    db_path = tmp_path / "empty_v1.sqlite3"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA user_version = 1")
        conn.commit()
    finally:
        conn.close()

    status = inspect_db_health(db_path)
    assert status.ok is False
    assert status.error_code == "CORRUPT"
    assert status.schema_version == 1
    assert "missing required tables" in status.detail

    with pytest.raises(DbHealthError) as exc_info:
        open_verified_connection(db_path)
    assert exc_info.value.code == "CORRUPT"


def test_v1_db_missing_single_required_table_fails_closed_as_corrupt(tmp_path: Path) -> None:
    db_path = tmp_path / "missing_table.sqlite3"
    _create_migrated_db(db_path)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("DROP TABLE observations")
        conn.commit()
    finally:
        conn.close()

    status = inspect_db_health(db_path)
    assert status.ok is False
    assert status.error_code == "CORRUPT"
    assert "observations" in status.detail
