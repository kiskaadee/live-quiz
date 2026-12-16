from __future__ import annotations

import asyncio
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from live_quiz.store.backup import BackupVerificationError, backup_db, backup_db_async
from live_quiz.store.health import inspect_db_health
from live_quiz.store.migrations import apply_migrations


def _create_populated_db(db_path: Path, *, row_count: int = 10) -> None:
    """Create a migrated SQLite database with sample workspace rows."""
    conn = sqlite3.connect(db_path)
    try:
        apply_migrations(conn)
        for idx in range(row_count):
            conn.execute(
                "INSERT INTO workspaces (workspace_id, root_path, label, created_at) "
                "VALUES (?, ?, ?, ?)",
                (
                    f"ws-{idx}",
                    f"/tmp/workspace-{idx}",
                    f"Workspace {idx}",
                    "2026-12-15T00:00:00Z",
                ),
            )
        conn.commit()
    finally:
        conn.close()


def _read_workspace_ids(db_path: Path) -> list[str]:
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT workspace_id FROM workspaces ORDER BY workspace_id"
        ).fetchall()
        return [str(row[0]) for row in rows]
    finally:
        conn.close()


def _tmp_files_in(directory: Path) -> list[Path]:
    return [p for p in directory.iterdir() if p.name.endswith(".tmp") or ".tmp" in p.name]


def test_online_backup_succeeds_and_allows_concurrent_readers(tmp_path: Path) -> None:
    source_path = tmp_path / "source" / "lms.sqlite3"
    source_path.parent.mkdir(parents=True)
    _create_populated_db(source_path, row_count=25)

    dest_path = tmp_path / "backups" / "nested" / "lms-backup.sqlite3"

    # Why: Hold an active BEGIN read transaction on source_path to prove SQLite's
    # online backup API does not block concurrent readers or fail under read load.
    reader_conn = sqlite3.connect(source_path)
    try:
        reader_conn.execute("BEGIN")
        initial_count = reader_conn.execute("SELECT COUNT(*) FROM workspaces").fetchone()
        assert initial_count == (25,)

        returned_path = backup_db(source_path, dest_path, pages_per_step=4)
        assert returned_path == dest_path

        # Concurrent reader still functions without lock errors.
        post_count = reader_conn.execute("SELECT COUNT(*) FROM workspaces").fetchone()
        assert post_count == (25,)
    finally:
        reader_conn.close()

    assert dest_path.exists()
    assert _tmp_files_in(dest_path.parent) == []
    assert _read_workspace_ids(dest_path) == _read_workspace_ids(source_path)

    verify_conn = sqlite3.connect(dest_path)
    try:
        assert verify_conn.execute("PRAGMA quick_check").fetchall() == [("ok",)]
    finally:
        verify_conn.close()


def test_backup_allows_pre_migration_schema_version(tmp_path: Path) -> None:
    source_path = tmp_path / "legacy.sqlite3"
    conn = sqlite3.connect(source_path)
    try:
        conn.execute("PRAGMA user_version = 0")
        conn.execute("CREATE TABLE legacy_items (id INTEGER PRIMARY KEY, name TEXT NOT NULL)")
        conn.execute("INSERT INTO legacy_items (id, name) VALUES (1, 'alpha')")
        conn.commit()
    finally:
        conn.close()

    dest_path = tmp_path / "backups" / "legacy-backup.sqlite3"
    returned_path = backup_db(source_path, dest_path)

    assert returned_path == dest_path
    assert dest_path.exists()
    check_conn = sqlite3.connect(dest_path)
    try:
        assert check_conn.execute("PRAGMA quick_check").fetchall() == [("ok",)]
        assert check_conn.execute("SELECT id, name FROM legacy_items").fetchall() == [(1, "alpha")]
    finally:
        check_conn.close()


def test_backup_stages_in_dest_parent_and_fsyncs_parent_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_path = tmp_path / "lms.sqlite3"
    _create_populated_db(source_path, row_count=5)
    dest_path = tmp_path / "backups" / "lms.sqlite3"

    replace_calls: list[tuple[Path, Path]] = []
    real_replace = os.replace

    def spy_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        replace_calls.append((Path(src), Path(dst)))
        real_replace(src, dst)

    fsync_fds: list[int] = []
    real_fsync = os.fsync

    def spy_fsync(fd: int) -> None:
        fsync_fds.append(fd)
        real_fsync(fd)

    opened_dir_paths: list[Path] = []
    real_open = os.open

    def spy_open(path: str | os.PathLike[str], flags: int, mode: int = 0o777) -> int:
        p = Path(path)
        if p == dest_path.parent:
            opened_dir_paths.append(p)
        return real_open(path, flags, mode)

    monkeypatch.setattr(os, "replace", spy_replace)
    monkeypatch.setattr(os, "fsync", spy_fsync)
    monkeypatch.setattr(os, "open", spy_open)

    backup_db(source_path, dest_path)

    assert len(replace_calls) == 1
    staged_src, promoted_dst = replace_calls[0]
    assert staged_src.parent == dest_path.parent
    assert staged_src.name.endswith(".tmp")
    assert promoted_dst == dest_path

    # Why: At least two fsync calls are required — one for the staged backup file
    # before atomic rename, and one for dest_path.parent after os.replace.
    assert len(fsync_fds) >= 2
    assert dest_path.parent in opened_dir_paths
    assert _tmp_files_in(dest_path.parent) == []


def test_quick_check_failure_rolls_back_and_preserves_prior_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_path = tmp_path / "lms.sqlite3"
    _create_populated_db(source_path, row_count=3)
    dest_path = tmp_path / "backups" / "lms.sqlite3"

    backup_db(source_path, dest_path)
    prior_bytes = dest_path.read_bytes()
    prior_ids = _read_workspace_ids(dest_path)

    # Mutate source so a second backup would differ if promoted.
    conn = sqlite3.connect(source_path)
    try:
        conn.execute(
            "INSERT INTO workspaces (workspace_id, root_path, label, created_at) "
            "VALUES ('ws-new', '/tmp/new', 'New', '2026-12-15T00:00:00Z')"
        )
        conn.commit()
    finally:
        conn.close()

    class FailingQuickCheckConnection(sqlite3.Connection):
        def execute(self, sql: str, parameters: Any = ()) -> sqlite3.Cursor:
            if "quick_check" in sql.lower():
                return super().execute("SELECT 'rowid 1 missing from index'")
            return super().execute(sql, parameters)

    real_connect = sqlite3.connect

    def fake_connect(database: Any, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        # Why: Intercept only the staged .tmp connection so source reads remain normal
        # while PRAGMA quick_check on the staged backup reports corruption.
        if ".tmp" in str(database):
            kwargs["factory"] = FailingQuickCheckConnection
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", fake_connect)

    with pytest.raises(BackupVerificationError):
        backup_db(source_path, dest_path)

    assert _tmp_files_in(dest_path.parent) == []
    assert dest_path.read_bytes() == prior_bytes
    assert _read_workspace_ids(dest_path) == prior_ids


def test_replace_failure_rolls_back_and_preserves_prior_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_path = tmp_path / "lms.sqlite3"
    _create_populated_db(source_path, row_count=4)
    dest_path = tmp_path / "backups" / "lms.sqlite3"

    backup_db(source_path, dest_path)
    prior_bytes = dest_path.read_bytes()

    def failing_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        raise OSError("simulated atomic replace failure")

    monkeypatch.setattr(os, "replace", failing_replace)

    with pytest.raises((BackupVerificationError, OSError)):
        backup_db(source_path, dest_path)

    assert _tmp_files_in(dest_path.parent) == []
    assert dest_path.read_bytes() == prior_bytes


def test_backup_db_async_runs_off_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_path = tmp_path / "lms.sqlite3"
    _create_populated_db(source_path, row_count=10)
    dest_path = tmp_path / "backups" / "async-lms.sqlite3"

    main_thread_id = threading.get_ident()
    fsync_thread_ids: list[int] = []
    real_fsync = os.fsync

    def slow_fsync(fd: int) -> None:
        # Why: Blocking synchronously for 50ms inside fsync proves backup_db_async
        # executes on a worker thread; if it ran on the event loop, the heartbeat
        # task would be starved and record zero ticks during the backup.
        fsync_thread_ids.append(threading.get_ident())
        time.sleep(0.05)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", slow_fsync)

    async def _run() -> tuple[Path, int]:
        heartbeat_ticks = 0
        done = asyncio.Event()

        async def _heartbeat() -> None:
            nonlocal heartbeat_ticks
            while not done.is_set():
                heartbeat_ticks += 1
                await asyncio.sleep(0.005)

        hb_task = asyncio.create_task(_heartbeat())
        try:
            result = await backup_db_async(source_path, dest_path)
        finally:
            done.set()
            await hb_task
        return result, heartbeat_ticks

    returned_path, ticks = asyncio.run(_run())

    assert returned_path == dest_path
    assert dest_path.exists()
    assert ticks >= 3
    assert fsync_thread_ids
    assert all(tid != main_thread_id for tid in fsync_thread_ids)


def test_promoted_backup_is_self_contained_non_wal_with_no_stale_sidecars(
    tmp_path: Path,
) -> None:
    source_path = tmp_path / "lms.sqlite3"
    _create_populated_db(source_path, row_count=5)
    backup_dir = tmp_path / "backups"
    dest_path = backup_dir / "snap.sqlite3"

    backup_db(source_path, dest_path)

    ro_conn = sqlite3.connect(f"file:{dest_path}?mode=ro", uri=True)
    try:
        mode_row = ro_conn.execute("PRAGMA journal_mode").fetchone()
        assert mode_row is not None
        assert str(mode_row[0]).lower() == "delete"
    finally:
        ro_conn.close()

    assert inspect_db_health(dest_path).ok is True

    # Plant stale sidecars beside dest_path and promote a second backup.
    Path(f"{dest_path}-wal").write_bytes(b"stale-wal")
    Path(f"{dest_path}-shm").write_bytes(b"stale-shm")

    backup_db(source_path, dest_path)

    stray_sidecars = [
        p.name for p in backup_dir.iterdir() if p.name.endswith(("-wal", "-shm"))
    ]
    assert stray_sidecars == []
    assert inspect_db_health(dest_path).ok is True
