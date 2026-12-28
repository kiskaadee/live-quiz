"""Online SQLite backup utilities with integrity verification and atomic promotion."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import tempfile
from collections.abc import Collection
from pathlib import Path
from urllib.parse import quote


class BackupVerificationError(Exception):
    """Raised when a staged SQLite backup fails integrity verification."""


def _fsync_path(path: Path, *, is_directory: bool = False) -> None:
    flags = os.O_RDONLY
    if is_directory:
        flags |= getattr(os, "O_DIRECTORY", 0)
    fd = os.open(path, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _ensure_private_dirs(directory: Path, *, mode: int = 0o700) -> None:
    missing: list[Path] = []
    current = directory
    while not current.exists():
        missing.append(current)
        parent = current.parent
        if parent == current:
            break
        current = parent
    for path in reversed(missing):
        try:
            os.mkdir(path, mode)
        except FileExistsError:
            continue
        if os.name == "posix":
            os.chmod(path, mode)


def _unlink_wal_sidecars(db_path: Path) -> None:
    for suffix in ("-wal", "-shm"):
        Path(f"{db_path}{suffix}").unlink(missing_ok=True)


def backup_db(
    source_path: Path,
    dest_path: Path,
    *,
    pages_per_step: int = 256,
) -> Path:
    """Create a verified online SQLite backup at ``dest_path`` atomically.

    Opens ``source_path`` read-only via SQLite URI mode, copies pages into a
    temporary file staged in ``dest_path.parent``, verifies integrity with
    ``PRAGMA quick_check``, converts the staged copy to ``DELETE`` journal mode
    so the promoted artifact is self-contained, fsyncs the staged file,
    atomically replaces ``dest_path``, unlinks any stale WAL sidecars, and
    fsyncs ``dest_path.parent``.
    """
    # Why: Restrict newly created backup parent directories to owner-only access
    # without altering permissions on pre-existing ancestor directories.
    _ensure_private_dirs(dest_path.parent, mode=0o700)
    # Why: Stage inside dest_path.parent so os.replace is guaranteed to be on
    # the same filesystem and atomic, never leaving a half-written dest_path.
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{dest_path.name}.",
        suffix=".tmp",
        dir=dest_path.parent,
    )
    os.close(fd)
    stage_path = Path(tmp_name)

    try:
        source_conn: sqlite3.Connection | None = None
        stage_conn: sqlite3.Connection | None = None
        try:
            # Why: URI mode=ro allows backing up pre-migration DBs (user_version=0)
            # without altering schema and avoids blocking concurrent readers.
            source_uri = f"file:{quote(str(source_path))}?mode=ro"
            source_conn = sqlite3.connect(source_uri, uri=True)
            stage_conn = sqlite3.connect(stage_path)
            source_conn.backup(stage_conn, pages=pages_per_step)
            quick_check_rows = stage_conn.execute("PRAGMA quick_check").fetchall()
            if quick_check_rows != [("ok",)]:
                raise BackupVerificationError(
                    f"Staged backup failed PRAGMA quick_check: {quick_check_rows!r}"
                )
            # Why: conn.backup() copies page 1 verbatim (including WAL header bytes).
            # Switching the staged copy to DELETE makes the promoted backup a
            # self-contained single-file artifact readable even on read-only storage.
            journal_row = stage_conn.execute("PRAGMA journal_mode = DELETE").fetchone()
            if journal_row is None or str(journal_row[0]).lower() == "wal":
                raise BackupVerificationError(
                    f"Staged backup failed to switch out of WAL mode: {journal_row!r}"
                )
        finally:
            if stage_conn is not None:
                stage_conn.close()
            if source_conn is not None:
                source_conn.close()

        # Why: Flush staged file contents before atomic rename, then remove any
        # stale destination sidecars and flush the parent directory entry.
        _fsync_path(stage_path)
        os.replace(stage_path, dest_path)
        _unlink_wal_sidecars(dest_path)
        _fsync_path(dest_path.parent, is_directory=True)
    finally:
        stage_path.unlink(missing_ok=True)
        _unlink_wal_sidecars(stage_path)

    return dest_path


async def backup_db_async(
    source_path: Path,
    dest_path: Path,
    *,
    pages_per_step: int = 256,
) -> Path:
    """Asynchronously run ``backup_db`` on a worker thread without blocking the event loop."""
    return await asyncio.to_thread(
        backup_db,
        source_path,
        dest_path,
        pages_per_step=pages_per_step,
    )


def prune_backups(
    backup_dir: Path,
    *,
    keep: int,
    suffix: str = ".sqlite3",
    exclude: Collection[Path] = (),
) -> list[Path]:
    """Delete older backup files in ``backup_dir``, retaining the newest ``keep`` entries."""
    if isinstance(keep, bool) or keep < 1:
        raise ValueError(f"keep must be >= 1, got {keep!r}")
    if not suffix:
        raise ValueError("suffix must be non-empty")
    if not backup_dir.exists():
        return []

    excluded_paths = {path.resolve() for path in exclude}
    candidates: list[tuple[int, str, Path]] = []
    for entry in backup_dir.iterdir():
        if entry.name.startswith(".") or not entry.name.endswith(suffix):
            continue
        if entry.is_symlink() or not entry.is_file():
            continue
        if entry.resolve() in excluded_paths:
            continue
        candidates.append((entry.stat().st_mtime_ns, entry.name, entry))

    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    to_delete = [entry for _, _, entry in candidates[keep:]]
    if not to_delete:
        return []

    for path in to_delete:
        path.unlink(missing_ok=True)
    _fsync_path(backup_dir, is_directory=True)
    return to_delete
