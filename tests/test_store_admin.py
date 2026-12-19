from __future__ import annotations

import ast
import os
import sqlite3
import stat
import sys
from pathlib import Path

import pytest

from live_quiz import cli
from live_quiz.store.admin import (
    backup_db,
    inspect_db_health,
    migrate_db,
    provision_db,
)
from live_quiz.store.health import DbHealthError
from live_quiz.store.schema import CURRENT_SCHEMA_VERSION


def _create_corrupt_file(path: Path) -> bytes:
    """Write invalid non-SQLite bytes to simulate a corrupted database file."""
    payload = b"not a valid sqlite database payload"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return payload


def _create_db_with_version(db_path: Path, version: int) -> None:
    """Create a valid SQLite database with a specific PRAGMA user_version."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS legacy_notes (id INTEGER PRIMARY KEY, body TEXT)")
        conn.execute("INSERT INTO legacy_notes (body) VALUES ('pre-migration')")
        conn.execute(f"PRAGMA user_version = {version}")
        conn.commit()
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


def test_provision_db_creates_parent_dirs_sets_permissions_and_applies_schema(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "nested" / "state" / "lms.sqlite3"

    version = provision_db(db_path)

    assert version == CURRENT_SCHEMA_VERSION
    assert db_path.is_file()

    if os.name == "posix":
        assert stat.S_IMODE(db_path.stat().st_mode) == 0o600

    status = inspect_db_health(db_path)
    assert status.ok is True
    assert status.error_code is None
    assert status.schema_version == CURRENT_SCHEMA_VERSION


def test_provision_db_never_exposes_wide_mode_and_sets_private_parent_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.name != "posix":
        pytest.skip("POSIX file modes required")

    observed: list[tuple[str, int, int]] = []
    real_chmod = os.chmod

    def spy_chmod(
        path: str | os.PathLike[str] | int,
        mode: int,
        *args: object,
        **kwargs: object,
    ) -> None:
        if not isinstance(path, int):
            try:
                pre_mode = stat.S_IMODE(os.stat(path).st_mode)
                observed.append((str(path), pre_mode, mode))
            except OSError:
                pass
        real_chmod(path, mode, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "chmod", spy_chmod)

    nested_dir = tmp_path / "nested"
    state_dir = nested_dir / "state"
    db_path = state_dir / "lms.sqlite3"
    provision_db(db_path)

    wide = [entry for entry in observed if entry[1] & 0o077]
    assert wide == [], f"Path observed wider than 0600/0700 before chmod: {wide}"
    assert stat.S_IMODE(nested_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(state_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o600


def test_migrate_db_enforces_0600_permissions(tmp_path: Path) -> None:
    if os.name != "posix":
        pytest.skip("POSIX file modes required")

    db_path = tmp_path / "legacy.sqlite3"
    _create_db_with_version(db_path, 0)
    db_path.chmod(0o644)

    migrate_db(db_path)

    assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{db_path}{suffix}")
        if sidecar.exists():
            assert stat.S_IMODE(sidecar.stat().st_mode) == 0o600


def test_provision_db_is_idempotent_on_healthy_db(tmp_path: Path) -> None:
    db_path = tmp_path / "lms.sqlite3"
    assert provision_db(db_path) == CURRENT_SCHEMA_VERSION

    # Why: Insert a sentinel row to prove a second provision_db call does not
    # recreate or wipe an already-provisioned healthy database.
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO workspaces (workspace_id, root_path, label, created_at) "
            "VALUES ('ws-keep', '/tmp/ws-keep', 'Keep', '2026-12-15T00:00:00Z')"
        )
        conn.commit()
    finally:
        conn.close()

    assert provision_db(db_path) == CURRENT_SCHEMA_VERSION

    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT workspace_id FROM workspaces WHERE workspace_id = 'ws-keep'"
        ).fetchone()
        assert row == ("ws-keep",)
    finally:
        conn.close()


def test_provision_db_refuses_to_overwrite_corrupt_or_future_db(tmp_path: Path) -> None:
    corrupt_path = tmp_path / "corrupt.sqlite3"
    original_bytes = _create_corrupt_file(corrupt_path)

    with pytest.raises(DbHealthError) as exc_info:
        provision_db(corrupt_path)
    assert exc_info.value.code == "CORRUPT"
    # Why: Fail-closed provisioning must never overwrite a corrupt DB so
    # operators retain forensic/recovery evidence.
    assert corrupt_path.read_bytes() == original_bytes

    future_path = tmp_path / "future.sqlite3"
    _create_db_with_version(future_path, CURRENT_SCHEMA_VERSION + 1)
    with pytest.raises(DbHealthError) as future_exc:
        provision_db(future_path)
    assert future_exc.value.code == "UNSUPPORTED_SCHEMA"
    assert _read_user_version(future_path) == CURRENT_SCHEMA_VERSION + 1


def test_provision_db_fails_closed_on_schema_less_v1_db(tmp_path: Path) -> None:
    db_path = tmp_path / "empty_v1.sqlite3"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA user_version = 1")
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(DbHealthError) as exc_info:
        provision_db(db_path)
    assert exc_info.value.code == "CORRUPT"

    check = sqlite3.connect(db_path)
    try:
        tables = check.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchone()
        assert tables == (0,)
    finally:
        check.close()


def test_migrate_db_fails_closed_on_missing_corrupt_locked_or_future_db(
    tmp_path: Path,
) -> None:
    missing_path = tmp_path / "missing.sqlite3"
    with pytest.raises(DbHealthError) as missing_exc:
        migrate_db(missing_path)
    assert missing_exc.value.code == "NOT_PROVISIONED"
    assert not missing_path.exists()

    corrupt_path = tmp_path / "corrupt.sqlite3"
    _create_corrupt_file(corrupt_path)
    with pytest.raises(DbHealthError) as corrupt_exc:
        migrate_db(corrupt_path)
    assert corrupt_exc.value.code == "CORRUPT"

    future_path = tmp_path / "future.sqlite3"
    _create_db_with_version(future_path, CURRENT_SCHEMA_VERSION + 1)
    with pytest.raises(DbHealthError) as future_exc:
        migrate_db(future_path)
    assert future_exc.value.code == "UNSUPPORTED_SCHEMA"

    dir_path = tmp_path / "dir_not_db.sqlite3"
    dir_path.mkdir()
    with pytest.raises(DbHealthError) as dir_exc:
        migrate_db(dir_path)
    assert dir_exc.value.code == "MISSING_OR_LOCKED"


def test_migrate_db_upgrades_v0_and_writes_verified_pre_migration_backup(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "lms.sqlite3"
    backup_dir = tmp_path / "backups"
    _create_db_with_version(db_path, 0)

    version = migrate_db(db_path, backup_dir=backup_dir)

    assert version == CURRENT_SCHEMA_VERSION
    status = inspect_db_health(db_path)
    assert status.ok is True
    assert status.schema_version == CURRENT_SCHEMA_VERSION

    backups = [p for p in backup_dir.iterdir() if p.is_file() and not p.name.endswith(".tmp")]
    assert len(backups) == 1
    backup_file = backups[0]

    # Why: The backup must be captured before migration so it preserves the
    # pre-migration user_version (0) and passes SQLite quick_check.
    conn = sqlite3.connect(backup_file)
    try:
        assert conn.execute("PRAGMA quick_check").fetchall() == [("ok",)]
        assert _read_user_version(backup_file) == 0
        row = conn.execute("SELECT body FROM legacy_notes").fetchone()
        assert row == ("pre-migration",)
    finally:
        conn.close()


def test_migrate_db_is_idempotent_and_skips_backup_when_already_current(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "lms.sqlite3"
    backup_dir = tmp_path / "backups"
    assert provision_db(db_path) == CURRENT_SCHEMA_VERSION

    assert migrate_db(db_path, backup_dir=backup_dir) == CURRENT_SCHEMA_VERSION
    assert not backup_dir.exists() or list(backup_dir.iterdir()) == []


def test_admin_reexports_backup_db_and_inspect_db_health(tmp_path: Path) -> None:
    db_path = tmp_path / "lms.sqlite3"
    dest_path = tmp_path / "backup.sqlite3"
    provision_db(db_path)

    returned = backup_db(db_path, dest_path)
    assert returned == dest_path
    assert inspect_db_health(dest_path).ok is True


def test_cli_ast_isolates_store_admin_and_sqlite3() -> None:
    """Verify AC-SVC-05 / AC-SVC-08: cli.py never imports store.admin or sqlite3."""
    cli_path = Path(cli.__file__).resolve()
    tree = ast.parse(cli_path.read_text(encoding="utf-8"), filename=str(cli_path))

    forbidden_modules = {"live_quiz.store.admin", "sqlite3"}
    forbidden_names = {"provision_db", "migrate_db", "sqlite3", "admin"}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name not in forbidden_modules, f"Forbidden import: {alias.name}"
                assert not alias.name.startswith("live_quiz.store.admin")
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            assert not module.startswith("live_quiz.store.admin"), (
                f"Forbidden import from: {module}"
            )
            assert module != "sqlite3"
            for alias in node.names:
                assert alias.name not in forbidden_names, (
                    f"Forbidden symbol import {alias.name} from {module}"
                )


def test_learningctl_main_does_not_create_db_or_touch_store_admin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify AC-SVC-05 / AC-SVC-08 at runtime when invoking learningctl."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.delitem(sys.modules, "live_quiz.store.admin", raising=False)

    def _forbid_sqlite_connect(*args: object, **kwargs: object) -> object:
        raise AssertionError("learningctl must never call sqlite3.connect")

    monkeypatch.setattr(sqlite3, "connect", _forbid_sqlite_connect)

    cli.main()

    assert "live_quiz.store.admin" not in sys.modules
    assert list(tmp_path.rglob("*.sqlite*")) == []
    assert list(tmp_path.rglob("*.db")) == []
