from __future__ import annotations

import asyncio
import os
import sqlite3
import stat
import threading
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

    events: list[str] = []
    replace_calls: list[tuple[Path, Path]] = []
    real_replace = os.replace

    def spy_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        replace_calls.append((Path(src), Path(dst)))
        events.append("replace")
        real_replace(src, dst)

    fd_info: dict[int, tuple[Path, int]] = {}
    fsynced_targets: list[tuple[Path, int]] = []
    real_fsync = os.fsync
    real_open = os.open
    real_close = os.close

    def spy_open(path: str | os.PathLike[str], flags: int, mode: int = 0o777) -> int:
        fd = real_open(path, flags, mode)
        fd_info[fd] = (Path(path), flags)
        return fd

    def spy_close(fd: int) -> None:
        fd_info.pop(fd, None)
        real_close(fd)

    def spy_fsync(fd: int) -> None:
        info = fd_info.get(fd)
        if info is not None:
            fsynced_targets.append(info)
            target_path, _ = info
            if target_path == dest_path.parent:
                events.append("fsync:parent")
            elif target_path.parent == dest_path.parent and target_path.name.endswith(".tmp"):
                events.append("fsync:stage")
            else:
                events.append(f"fsync:unexpected:{target_path}")
        real_fsync(fd)

    monkeypatch.setattr(os, "replace", spy_replace)
    monkeypatch.setattr(os, "fsync", spy_fsync)
    monkeypatch.setattr(os, "open", spy_open)
    monkeypatch.setattr(os, "close", spy_close)

    backup_db(source_path, dest_path)

    assert len(replace_calls) == 1
    staged_src, promoted_dst = replace_calls[0]
    assert staged_src.parent == dest_path.parent
    assert staged_src.name.endswith(".tmp")
    assert promoted_dst == dest_path

    # Why: Exactly two fsyncs are required — one on the staged .tmp file fd
    # before atomic rename, and one on the O_DIRECTORY parent fd after os.replace.
    assert len(fsynced_targets) == 2
    assert fsynced_targets[0][0] == staged_src
    assert fsynced_targets[1][0] == dest_path.parent
    assert fsynced_targets[1][1] & getattr(os, "O_DIRECTORY", 0) == getattr(os, "O_DIRECTORY", 0)
    assert events == ["fsync:stage", "replace", "fsync:parent"]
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


def test_wal_to_delete_failure_rolls_back_and_preserves_prior_backup(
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

    class FailingJournalModeConnection(sqlite3.Connection):
        def execute(self, sql: str, parameters: Any = ()) -> sqlite3.Cursor:
            normalized = " ".join(sql.lower().split())
            if normalized == "pragma journal_mode = delete":
                return super().execute("SELECT 'wal'")
            return super().execute(sql, parameters)

    real_connect = sqlite3.connect

    def fake_connect(database: Any, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        # Why: Intercept only the staged .tmp connection so source reads remain normal
        # while switching the staged backup from WAL to DELETE reports 'wal'.
        if ".tmp" in str(database):
            kwargs["factory"] = FailingJournalModeConnection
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

    with pytest.raises(OSError, match="simulated atomic replace failure"):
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
    entered_fsync = threading.Event()
    release_fsync = threading.Event()
    real_fsync = os.fsync

    def blocking_fsync(fd: int) -> None:
        # Why: A deterministic Event handshake proves backup_db_async runs on a
        # worker thread without sleeping or relying on timing thresholds.
        fsync_thread_ids.append(threading.get_ident())
        entered_fsync.set()
        if not release_fsync.wait(timeout=2.0):
            raise TimeoutError("Timed out waiting for event loop to release worker fsync")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", blocking_fsync)

    async def _run() -> Path:
        backup_task = asyncio.create_task(backup_db_async(source_path, dest_path))
        try:
            # Wait on the event loop until the worker thread is blocked inside fsync.
            async def _wait_entered() -> None:
                while not entered_fsync.is_set():
                    await asyncio.sleep(0.001)

            await asyncio.wait_for(_wait_entered(), timeout=2.0)

            # While the worker is blocked inside fsync, the event loop must stay responsive.
            await asyncio.sleep(0)
        finally:
            release_fsync.set()

        return await asyncio.wait_for(backup_task, timeout=2.0)

    returned_path = asyncio.run(_run())

    assert returned_path == dest_path
    assert dest_path.exists()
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


def test_backup_db_creates_missing_parent_dir_at_0700(tmp_path: Path) -> None:
    if os.name != "posix":
        pytest.skip("POSIX directory modes required")

    source_path = tmp_path / "lms.sqlite3"
    _create_populated_db(source_path, row_count=3)
    new_bkp_dir = tmp_path / "new_bkp_dir"
    nested_dir = new_bkp_dir / "nested"
    dest_path = nested_dir / "snap.sqlite3"

    backup_db(source_path, dest_path)

    assert stat.S_IMODE(new_bkp_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(nested_dir.stat().st_mode) == 0o700


def test_prune_backups_exported_from_store_and_backup_modules() -> None:
    import live_quiz.store as store
    import live_quiz.store.backup as store_backup

    assert store.prune_backups is store_backup.prune_backups


@pytest.mark.parametrize("keep", [0, -1, True])
def test_prune_backups_rejects_invalid_keep(tmp_path: Path, keep: int) -> None:
    from live_quiz.store.backup import prune_backups

    with pytest.raises(ValueError, match="keep"):
        prune_backups(tmp_path / "backups", keep=keep)


def test_prune_backups_rejects_empty_suffix(tmp_path: Path) -> None:
    from live_quiz.store.backup import prune_backups

    with pytest.raises(ValueError, match="suffix"):
        prune_backups(tmp_path / "backups", keep=1, suffix="")


def test_prune_backups_missing_dir_returns_empty(tmp_path: Path) -> None:
    from live_quiz.store.backup import prune_backups

    missing_dir = tmp_path / "does-not-exist"
    assert prune_backups(missing_dir, keep=3) == []
    assert not missing_dir.exists()


def test_prune_backups_keeps_newest_by_mtime_with_filename_tiebreak(tmp_path: Path) -> None:
    from live_quiz.store.backup import prune_backups

    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()

    b_old = backup_dir / "b-old.sqlite3"
    a_tie = backup_dir / "a-tie.sqlite3"
    c_tie = backup_dir / "c-tie.sqlite3"
    d_new = backup_dir / "d-new.sqlite3"

    for path, mtime in (
        (b_old, 1000.0),
        (a_tie, 2000.0),
        (c_tie, 2000.0),
        (d_new, 3000.0),
    ):
        path.write_bytes(b"backup")
        os.utime(path, (mtime, mtime))

    deleted = prune_backups(backup_dir, keep=2)

    assert deleted == [a_tie, b_old]
    assert d_new.exists()
    assert c_tie.exists()
    assert not a_tie.exists()
    assert not b_old.exists()


def test_prune_backups_ignores_non_matching_and_non_regular_entries(tmp_path: Path) -> None:
    from live_quiz.store.backup import prune_backups

    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()

    old_1 = backup_dir / "old-1.sqlite3"
    old_2 = backup_dir / "old-2.sqlite3"
    new_1 = backup_dir / "new-1.sqlite3"
    for path, mtime in (
        (old_1, 1000.0),
        (old_2, 2000.0),
        (new_1, 3000.0),
    ):
        path.write_bytes(b"backup")
        os.utime(path, (mtime, mtime))

    subdir = backup_dir / "dir.sqlite3"
    subdir.mkdir()
    staging = backup_dir / ".new-1.sqlite3.tmp"
    staging.write_bytes(b"staging")
    wal = backup_dir / "old-1.sqlite3-wal"
    wal.write_bytes(b"wal")
    shm = backup_dir / "old-1.sqlite3-shm"
    shm.write_bytes(b"shm")
    notes = backup_dir / "notes.txt"
    notes.write_text("keep me", encoding="utf-8")
    target = tmp_path / "outside-target.sqlite3"
    target.write_bytes(b"target")
    symlink_entry = backup_dir / "link.sqlite3"
    if os.name == "posix":
        symlink_entry.symlink_to(target)
        os.utime(target, (100.0, 100.0))

    deleted = prune_backups(backup_dir, keep=1)

    assert deleted == [old_2, old_1]
    assert new_1.exists()
    assert not old_1.exists()
    assert not old_2.exists()
    assert subdir.is_dir()
    assert staging.exists()
    assert wal.exists()
    assert shm.exists()
    assert notes.exists()
    if os.name == "posix":
        assert symlink_entry.is_symlink()
        assert target.exists()


@pytest.mark.parametrize("keep", [2, 5])
def test_prune_backups_when_count_within_keep_deletes_nothing(tmp_path: Path, keep: int) -> None:
    from live_quiz.store.backup import prune_backups

    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()

    first = backup_dir / "first.sqlite3"
    second = backup_dir / "second.sqlite3"
    first.write_bytes(b"1")
    second.write_bytes(b"2")

    assert prune_backups(backup_dir, keep=keep) == []
    assert first.exists()
    assert second.exists()


def test_prune_backups_respects_custom_suffix(tmp_path: Path) -> None:
    from live_quiz.store.backup import prune_backups

    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()

    old_bak = backup_dir / "old.bak"
    new_bak = backup_dir / "new.bak"
    sqlite_file = backup_dir / "keep.sqlite3"
    for path, mtime in (
        (old_bak, 1000.0),
        (new_bak, 2000.0),
        (sqlite_file, 500.0),
    ):
        path.write_bytes(b"data")
        os.utime(path, (mtime, mtime))

    deleted = prune_backups(backup_dir, keep=1, suffix=".bak")

    assert deleted == [old_bak]
    assert not old_bak.exists()
    assert new_bak.exists()
    assert sqlite_file.exists()
