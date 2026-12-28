from __future__ import annotations

import ast
import os
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from live_quiz import cli
from live_quiz.store.admin import (
    backup_db,
    inspect_db_health,
    migrate_db,
    provision_db,
    restore_db,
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


def test_migrate_db_enforces_0600_on_already_current_v1_db(tmp_path: Path) -> None:
    if os.name != "posix":
        pytest.skip("POSIX file modes required")

    db_path = tmp_path / "current_v1.sqlite3"
    provision_db(db_path)
    db_path.chmod(0o644)
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{db_path}{suffix}")
        if sidecar.exists():
            sidecar.chmod(0o644)

    assert migrate_db(db_path) == CURRENT_SCHEMA_VERSION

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


def test_provision_db_refuses_corrupt_db(tmp_path: Path) -> None:
    corrupt_path = tmp_path / "corrupt.sqlite3"
    original_bytes = _create_corrupt_file(corrupt_path)

    with pytest.raises(DbHealthError) as exc_info:
        provision_db(corrupt_path)
    assert exc_info.value.code == "CORRUPT"
    # Why: Fail-closed provisioning must never overwrite a corrupt DB so
    # operators retain forensic/recovery evidence.
    assert corrupt_path.read_bytes() == original_bytes


def test_provision_db_refuses_future_db(tmp_path: Path) -> None:
    future_path = tmp_path / "future.sqlite3"
    _create_db_with_version(future_path, CURRENT_SCHEMA_VERSION + 1)
    with pytest.raises(DbHealthError) as future_exc:
        provision_db(future_path)
    assert future_exc.value.code == "UNSUPPORTED_SCHEMA"
    assert _read_user_version(future_path) == CURRENT_SCHEMA_VERSION + 1


def test_provision_db_migrates_existing_v0_db_and_enforces_0600(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_v0.sqlite3"
    _create_db_with_version(db_path, 0)
    if os.name == "posix":
        db_path.chmod(0o644)

    version = provision_db(db_path)

    assert version == 1
    assert inspect_db_health(db_path).ok is True
    if os.name == "posix":
        assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("SELECT body FROM legacy_notes").fetchone() == ("pre-migration",)
    finally:
        conn.close()


def test_provision_db_refuses_directory_path(tmp_path: Path) -> None:
    dir_path = tmp_path / "dir_not_db.sqlite3"
    dir_path.mkdir()

    with pytest.raises(DbHealthError) as exc_info:
        provision_db(dir_path)
    assert exc_info.value.code == "MISSING_OR_LOCKED"


def test_provision_db_fails_closed_on_unsearchable_parent_dir(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root bypasses POSIX directory mode 0o000")

    noexec_dir = tmp_path / "noexec"
    noexec_dir.mkdir()
    db_path = noexec_dir / "lms.sqlite3"
    provision_db(db_path)

    noexec_dir.chmod(0o000)
    try:
        # Why: An unsearchable parent directory makes db_path.exists() raise
        # PermissionError; provision_db must fail closed with DbHealthError.
        with pytest.raises(DbHealthError) as exc_info:
            provision_db(db_path)
        assert exc_info.value.code == "MISSING_OR_LOCKED"
    finally:
        noexec_dir.chmod(0o700)


def test_provision_db_cleans_up_db_and_sidecars_on_fresh_migration_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "fresh_fail.sqlite3"
    wal_path = Path(f"{db_path}-wal")
    shm_path = Path(f"{db_path}-shm")
    closed = False
    sidecars_existed_at_failure = False

    class FailingMigrationConnection(sqlite3.Connection):
        def execute(self, sql: str, parameters: Any = ()) -> sqlite3.Cursor:
            nonlocal sidecars_existed_at_failure
            if sql.lstrip().upper().startswith("CREATE TABLE"):
                if not wal_path.exists():
                    wal_path.write_bytes(b"dummy-wal")
                if not shm_path.exists():
                    shm_path.write_bytes(b"dummy-shm")
                sidecars_existed_at_failure = wal_path.exists() and shm_path.exists()
                raise sqlite3.OperationalError("simulated migration failure")
            return super().execute(sql, parameters)

        def close(self) -> None:
            nonlocal closed
            closed = True
            super().close()

    real_connect = sqlite3.connect

    def fake_connect(database: Any, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        # Why: Intercept the external sqlite3.connect boundary for db_path rather
        # than patching private helpers in live_quiz.store.admin.
        if Path(str(database)) == db_path:
            kwargs["factory"] = FailingMigrationConnection
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", fake_connect)

    with pytest.raises(sqlite3.OperationalError, match="simulated migration failure"):
        provision_db(db_path)

    assert sidecars_existed_at_failure is True
    assert closed is True
    assert not db_path.exists()
    assert not wal_path.exists()
    assert not shm_path.exists()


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


def test_migrate_db_fails_closed_on_missing_db(tmp_path: Path) -> None:
    missing_path = tmp_path / "missing.sqlite3"
    with pytest.raises(DbHealthError) as exc_info:
        migrate_db(missing_path)
    assert exc_info.value.code == "NOT_PROVISIONED"
    assert not missing_path.exists()


def test_migrate_db_fails_closed_on_corrupt_db(tmp_path: Path) -> None:
    corrupt_path = tmp_path / "corrupt.sqlite3"
    _create_corrupt_file(corrupt_path)
    with pytest.raises(DbHealthError) as exc_info:
        migrate_db(corrupt_path)
    assert exc_info.value.code == "CORRUPT"


def test_migrate_db_fails_closed_on_future_db(tmp_path: Path) -> None:
    future_path = tmp_path / "future.sqlite3"
    _create_db_with_version(future_path, CURRENT_SCHEMA_VERSION + 1)
    with pytest.raises(DbHealthError) as exc_info:
        migrate_db(future_path)
    assert exc_info.value.code == "UNSUPPORTED_SCHEMA"


def test_migrate_db_fails_closed_on_directory_path(tmp_path: Path) -> None:
    dir_path = tmp_path / "dir_not_db.sqlite3"
    dir_path.mkdir()
    with pytest.raises(DbHealthError) as exc_info:
        migrate_db(dir_path)
    assert exc_info.value.code == "MISSING_OR_LOCKED"


def test_migrate_db_fails_closed_on_locked_db(tmp_path: Path) -> None:
    db_path = tmp_path / "locked.sqlite3"
    _create_db_with_version(db_path, 0)
    locker = sqlite3.connect(db_path)
    try:
        locker.execute("PRAGMA locking_mode = EXCLUSIVE")
        locker.execute("BEGIN EXCLUSIVE")
        locker.execute("INSERT INTO legacy_notes (body) VALUES ('held-lock')")

        with pytest.raises(DbHealthError) as exc_info:
            migrate_db(db_path)
        assert exc_info.value.code == "MISSING_OR_LOCKED"
    finally:
        if locker.in_transaction:
            locker.rollback()
        locker.close()


def test_migrate_db_upgrades_v0_without_backup_dir(tmp_path: Path) -> None:
    assert CURRENT_SCHEMA_VERSION == 1
    db_path = tmp_path / "lms_no_backup.sqlite3"
    _create_db_with_version(db_path, 0)

    version = migrate_db(db_path)

    assert version == 1
    status = inspect_db_health(db_path)
    assert status.ok is True
    assert status.schema_version == 1

    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("SELECT body FROM legacy_notes").fetchone() == ("pre-migration",)
    finally:
        conn.close()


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
    if os.name == "posix":
        assert stat.S_IMODE(backup_dir.stat().st_mode) == 0o700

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


def _assert_ast_isolates_store_and_sqlite3(source: str, *, filename: str) -> None:
    """Assert that source never imports or accesses live_quiz.store or sqlite3."""
    tree = ast.parse(source, filename=filename)

    forbidden_prefixes = ("live_quiz.store", "live_quiz.admin_cli", "sqlite3")
    forbidden_relative_prefixes = ("store", "admin_cli")
    forbidden_names = {
        "provision_db",
        "migrate_db",
        "backup_db",
        "backup_db_async",
        "restore_db",
        "inspect_db_health",
        "open_verified_connection",
        "apply_migrations",
        "reconcile_startup_attempts",
        "configure_connection",
        "sqlite3",
        "admin",
        "admin_cli",
        "store",
    }

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(forbidden_prefixes), (
                    f"Forbidden import: {alias.name}"
                )
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            assert not module.startswith(forbidden_prefixes), (
                f"Forbidden import from: {module}"
            )
            if node.level > 0:
                assert not any(
                    module == prefix or module.startswith(f"{prefix}.")
                    for prefix in forbidden_relative_prefixes
                ), f"Forbidden relative import from: {'.' * node.level}{module}"
            for alias in node.names:
                assert alias.name not in forbidden_names, (
                    f"Forbidden symbol import {alias.name} from {module}"
                )
        elif isinstance(node, ast.Attribute):
            assert node.attr not in forbidden_names, (
                f"Forbidden attribute access: {node.attr}"
            )


def test_cli_ast_isolates_store_admin_and_sqlite3() -> None:
    """Verify AC-SVC-05 / AC-SVC-08: cli.py never imports live_quiz.store or sqlite3."""
    cli_path = Path(cli.__file__).resolve()
    _assert_ast_isolates_store_and_sqlite3(
        cli_path.read_text(encoding="utf-8"),
        filename=str(cli_path),
    )


@pytest.mark.parametrize(
    "snippet",
    [
        "from live_quiz import store",
        "from live_quiz import admin_cli",
        "from live_quiz.admin_cli import main",
        "from . import store",
        "from . import admin_cli",
        "from .store import health",
        "from .store.admin import migrate_db",
        "from .admin_cli import main",
        "from . import restore_db",
        "live_quiz.store.apply_migrations()",
        "live_quiz.admin_cli.main()",
        "from . import reconcile_startup_attempts",
        "from . import configure_connection",
    ],
)
def test_ast_isolation_guard_rejects_forbidden_store_references(snippet: str) -> None:
    """Verify the AST isolation guard catches package, relative, and attribute access."""
    with pytest.raises(AssertionError):
        _assert_ast_isolates_store_and_sqlite3(snippet, filename="<synthetic>")


def test_learningctl_main_does_not_create_db_or_touch_store_admin(
    tmp_path: Path,
) -> None:
    """Verify AC-SVC-05 / AC-SVC-08 in a clean subprocess when invoking learningctl."""
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "XDG_DATA_HOME": str(tmp_path / "data"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
    }
    probe = (
        "import sys; "
        "from live_quiz import cli; "
        "cli.main(); "
        "bad = [m for m in sys.modules if m == 'sqlite3' or m.startswith('live_quiz.store')]; "
        "assert not bad, f'forbidden modules loaded: {bad}'"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"
    assert list(tmp_path.rglob("*.sqlite*")) == []
    assert list(tmp_path.rglob("*.db")) == []


def _insert_workspace(db_path: Path, workspace_id: str) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO workspaces (workspace_id, root_path, label, created_at) "
            "VALUES (?, ?, ?, '2026-12-27T00:00:00Z')",
            (workspace_id, f"/tmp/{workspace_id}", workspace_id),
        )
        conn.commit()
    finally:
        conn.close()


def _list_workspace_ids(db_path: Path) -> list[str]:
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute("SELECT workspace_id FROM workspaces ORDER BY workspace_id").fetchall()
        return [str(row[0]) for row in rows]
    finally:
        conn.close()


def test_restore_db_round_trip_over_existing_db(tmp_path: Path) -> None:
    db_path = tmp_path / "live" / "lms.sqlite3"
    backup_path = tmp_path / "backups" / "snapshot.sqlite3"
    provision_db(db_path)
    _insert_workspace(db_path, "ws-marker")
    backup_db(db_path, backup_path)

    _insert_workspace(db_path, "ws-mutated")
    assert _list_workspace_ids(db_path) == ["ws-marker", "ws-mutated"]

    version = restore_db(backup_path, db_path)

    assert version == CURRENT_SCHEMA_VERSION
    assert _list_workspace_ids(db_path) == ["ws-marker"]
    status = inspect_db_health(db_path)
    assert status.ok is True
    assert status.schema_version == CURRENT_SCHEMA_VERSION
    if os.name == "posix":
        assert stat.S_IMODE(db_path.stat().st_mode) == 0o600


def test_restore_db_creates_private_parent_dirs_for_missing_target(tmp_path: Path) -> None:
    source_path = tmp_path / "source.sqlite3"
    backup_path = tmp_path / "backups" / "snapshot.sqlite3"
    provision_db(source_path)
    _insert_workspace(source_path, "ws-seed")
    backup_db(source_path, backup_path)

    nested_dir = tmp_path / "nested"
    state_dir = nested_dir / "state"
    target_path = state_dir / "lms.sqlite3"

    version = restore_db(backup_path, target_path)

    assert version == CURRENT_SCHEMA_VERSION
    assert target_path.is_file()
    assert _list_workspace_ids(target_path) == ["ws-seed"]
    assert inspect_db_health(target_path).ok is True
    if os.name == "posix":
        assert stat.S_IMODE(nested_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(state_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(target_path.stat().st_mode) == 0o600


def test_restore_db_writes_pre_restore_safety_backup(tmp_path: Path) -> None:
    db_path = tmp_path / "live" / "lms.sqlite3"
    backup_path = tmp_path / "backups" / "snapshot.sqlite3"
    pre_restore_dir = tmp_path / "pre_restore"
    provision_db(db_path)
    _insert_workspace(db_path, "ws-before")
    backup_db(db_path, backup_path)

    _insert_workspace(db_path, "ws-live")

    version = restore_db(backup_path, db_path, pre_restore_backup_dir=pre_restore_dir)

    assert version == CURRENT_SCHEMA_VERSION
    assert _list_workspace_ids(db_path) == ["ws-before"]
    if os.name == "posix":
        assert stat.S_IMODE(pre_restore_dir.stat().st_mode) == 0o700

    safety_backups = [
        p for p in pre_restore_dir.iterdir() if p.is_file() and not p.name.endswith(".tmp")
    ]
    assert len(safety_backups) == 1
    safety_backup = safety_backups[0]
    assert inspect_db_health(safety_backup).ok is True
    assert _list_workspace_ids(safety_backup) == ["ws-before", "ws-live"]
    if os.name == "posix":
        assert stat.S_IMODE(safety_backup.stat().st_mode) == 0o600


def test_restore_db_rejects_missing_backup_path(tmp_path: Path) -> None:
    db_path = tmp_path / "live" / "lms.sqlite3"
    missing_backup = tmp_path / "backups" / "missing.sqlite3"
    provision_db(db_path)
    _insert_workspace(db_path, "ws-keep")

    with pytest.raises(DbHealthError) as exc_info:
        restore_db(missing_backup, db_path)

    assert exc_info.value.code == "NOT_PROVISIONED"
    assert _list_workspace_ids(db_path) == ["ws-keep"]


def test_restore_db_rejects_corrupt_backup_and_leaves_no_temp_files(tmp_path: Path) -> None:
    db_path = tmp_path / "live" / "lms.sqlite3"
    corrupt_backup = tmp_path / "backups" / "corrupt.sqlite3"
    provision_db(db_path)
    _insert_workspace(db_path, "ws-keep")
    original_bytes = db_path.read_bytes()
    _create_corrupt_file(corrupt_backup)

    with pytest.raises(DbHealthError) as exc_info:
        restore_db(corrupt_backup, db_path)

    assert exc_info.value.code == "CORRUPT"
    assert db_path.read_bytes() == original_bytes
    assert _list_workspace_ids(db_path) == ["ws-keep"]
    temp_files = [p for p in db_path.parent.iterdir() if p.name.endswith(".tmp")]
    assert temp_files == []


@pytest.mark.parametrize(
    ("candidate_version", "expected_code"),
    [
        (0, "MIGRATION_REQUIRED"),
        (CURRENT_SCHEMA_VERSION + 1, "UNSUPPORTED_SCHEMA"),
    ],
)
def test_restore_db_rejects_incompatible_schema_backup(
    tmp_path: Path,
    candidate_version: int,
    expected_code: str,
) -> None:
    db_path = tmp_path / "live" / "lms.sqlite3"
    candidate_backup = tmp_path / "backups" / f"v{candidate_version}.sqlite3"
    provision_db(db_path)
    _insert_workspace(db_path, "ws-keep")
    _create_db_with_version(candidate_backup, candidate_version)

    with pytest.raises(DbHealthError) as exc_info:
        restore_db(candidate_backup, db_path)

    assert exc_info.value.code == expected_code
    assert _list_workspace_ids(db_path) == ["ws-keep"]


def test_restore_db_rejects_directory_as_backup_path(tmp_path: Path) -> None:
    db_path = tmp_path / "live" / "lms.sqlite3"
    backup_dir = tmp_path / "backups" / "dir.sqlite3"
    backup_dir.mkdir(parents=True)

    with pytest.raises(DbHealthError) as exc_info:
        restore_db(backup_dir, db_path)

    assert exc_info.value.code == "MISSING_OR_LOCKED"
    assert not db_path.exists()


def test_restore_db_removes_stale_wal_and_shm_sidecars(tmp_path: Path) -> None:
    db_path = tmp_path / "live" / "lms.sqlite3"
    backup_path = tmp_path / "backups" / "snapshot.sqlite3"
    provision_db(db_path)
    _insert_workspace(db_path, "ws-restored")
    backup_db(db_path, backup_path)

    _insert_workspace(db_path, "ws-stale")
    wal_path = Path(f"{db_path}-wal")
    shm_path = Path(f"{db_path}-shm")
    wal_path.write_bytes(b"stale-wal-bytes")
    shm_path.write_bytes(b"stale-shm-bytes")

    version = restore_db(backup_path, db_path)

    assert version == CURRENT_SCHEMA_VERSION
    assert not wal_path.exists()
    assert not shm_path.exists()
    assert _list_workspace_ids(db_path) == ["ws-restored"]


def test_restore_db_succeeds_over_corrupt_live_db_with_forensic_copy(tmp_path: Path) -> None:
    db_path = tmp_path / "live" / "lms.sqlite3"
    backup_path = tmp_path / "backups" / "snapshot.sqlite3"
    pre_restore_dir = tmp_path / "pre_restore"
    provision_db(db_path)
    _insert_workspace(db_path, "ws-good")
    backup_db(db_path, backup_path)

    corrupt_bytes = _create_corrupt_file(db_path)
    wal_path = Path(f"{db_path}-wal")
    wal_path.write_bytes(b"stale-corrupt-wal")

    version = restore_db(backup_path, db_path, pre_restore_backup_dir=pre_restore_dir)

    assert version == CURRENT_SCHEMA_VERSION
    assert inspect_db_health(db_path).ok is True
    assert _list_workspace_ids(db_path) == ["ws-good"]
    if os.name == "posix":
        assert stat.S_IMODE(db_path.stat().st_mode) == 0o600

    forensic_copies = list(pre_restore_dir.glob("*-pre-restore-corrupt-*.sqlite3"))
    assert len(forensic_copies) == 1
    assert forensic_copies[0].read_bytes() == corrupt_bytes
    if os.name == "posix":
        assert stat.S_IMODE(forensic_copies[0].stat().st_mode) == 0o600


def test_restore_db_self_restore_preserves_data(tmp_path: Path) -> None:
    db_path = tmp_path / "live" / "lms.sqlite3"
    provision_db(db_path)
    _insert_workspace(db_path, "ws-self")

    version = restore_db(db_path, db_path)

    assert version == CURRENT_SCHEMA_VERSION
    assert inspect_db_health(db_path).ok is True
    assert _list_workspace_ids(db_path) == ["ws-self"]
    if os.name == "posix":
        assert stat.S_IMODE(db_path.stat().st_mode) == 0o600


def test_restore_db_fails_closed_on_locked_live_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "live" / "lms.sqlite3"
    backup_path = tmp_path / "backups" / "snapshot.sqlite3"
    pre_restore_dir = tmp_path / "pre_restore"
    provision_db(db_path)
    _insert_workspace(db_path, "ws-snapshot")
    backup_db(db_path, backup_path)

    _insert_workspace(db_path, "ws-live")
    original_bytes = db_path.read_bytes()

    def _raise_busy(_source: Path, _dest: Path) -> Path:
        err = sqlite3.OperationalError("database is locked")
        err.sqlite_errorcode = sqlite3.SQLITE_BUSY
        raise err

    monkeypatch.setattr("live_quiz.store.admin.backup_db", _raise_busy)

    # Why: A locked/busy live DB during pre-restore backup is contention
    # (MISSING_OR_LOCKED), not corruption; restore_db must fail closed without
    # writing a forensic copy or overwriting db_path.
    with pytest.raises(DbHealthError) as exc_info:
        restore_db(backup_path, db_path, pre_restore_backup_dir=pre_restore_dir)
    assert exc_info.value.code == "MISSING_OR_LOCKED"

    assert list(pre_restore_dir.glob("*-pre-restore-corrupt-*.sqlite3")) == []
    assert db_path.read_bytes() == original_bytes
    assert _list_workspace_ids(db_path) == ["ws-live", "ws-snapshot"]
    assert [p for p in db_path.parent.iterdir() if p.name.endswith(".tmp")] == []
