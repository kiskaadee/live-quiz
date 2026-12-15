"""Online SQLite backup utilities with integrity verification and atomic promotion."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import tempfile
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


def backup_db(
    source_path: Path,
    dest_path: Path,
    *,
    pages_per_step: int = 256,
) -> Path:
    """Create a verified online SQLite backup at ``dest_path`` atomically.

    Opens ``source_path`` read-only via SQLite URI mode, copies pages into a
    temporary file staged in ``dest_path.parent``, verifies integrity with
    ``PRAGMA quick_check``, fsyncs the staged file, atomically replaces
    ``dest_path``, and fsyncs ``dest_path.parent``.
    """
    dest_path.parent.mkdir(parents=True, exist_ok=True)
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
        finally:
            if stage_conn is not None:
                stage_conn.close()
            if source_conn is not None:
                source_conn.close()

        # Why: Flush staged file contents before atomic rename, then flush the
        # parent directory entry so the new dest_path pointer is durable.
        _fsync_path(stage_path)
        os.replace(stage_path, dest_path)
        _fsync_path(dest_path.parent, is_directory=True)
    finally:
        stage_path.unlink(missing_ok=True)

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
