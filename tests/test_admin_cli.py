"""Tests for the standalone operator CLI ``live_quiz.admin_cli`` (lmsd-admin)."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import pytest

from live_quiz import admin_cli, cli
from live_quiz.schemas.cli_contracts import CliErrorCode
from live_quiz.store.admin import backup_db, inspect_db_health, provision_db
from live_quiz.store.schema import CURRENT_SCHEMA_VERSION

_ADMIN_COMMANDS = frozenset({"provision", "migrate", "backup", "restore", "health"})

_EXPECTED_EXIT_CODES: dict[str, int] = {
    "NOT_PROVISIONED": 10,
    "MISSING_OR_LOCKED": 11,
    "CORRUPT": 12,
    "MIGRATION_REQUIRED": 13,
    "UNSUPPORTED_SCHEMA": 14,
}


def _parse_json_stdout(stdout: str) -> dict[str, Any]:
    lines = [line for line in stdout.splitlines() if line.strip()]
    assert len(lines) == 1, f"expected single JSON line on stdout, got: {stdout!r}"
    parsed: Any = json.loads(lines[0])
    assert isinstance(parsed, dict)
    return cast(dict[str, Any], parsed)


def _create_empty_db_with_version(db_path: Path, user_version: int) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(f"PRAGMA user_version = {user_version}")
        conn.commit()
    finally:
        conn.close()


def _create_sentinel_table(db_path: Path, value: str) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS _test_sentinel (id INTEGER PRIMARY KEY, val TEXT)")
        conn.execute("DELETE FROM _test_sentinel")
        conn.execute("INSERT INTO _test_sentinel (id, val) VALUES (1, ?)", (value,))
        conn.commit()
    finally:
        conn.close()


def _read_sentinel(db_path: Path) -> str:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT val FROM _test_sentinel WHERE id = 1").fetchone()
        assert row is not None
        return str(row[0])
    finally:
        conn.close()


def _quick_check(db_path: Path) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute("PRAGMA quick_check").fetchall()
    finally:
        conn.close()


def _user_version(db_path: Path) -> int:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("PRAGMA user_version").fetchone()
        assert row is not None
        return int(row[0])
    finally:
        conn.close()


def _posix_mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_learningctl_exposes_no_admin_subcommands() -> None:
    """AC-SVC-08: learningctl must not expose operator DB admin commands."""
    for cmd in sorted(_ADMIN_COMMANDS):
        assert cli.main([cmd]) == 2, f"learningctl accepted admin command: {cmd}"


def test_provision_creates_private_db_and_emits_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "state" / "lms.sqlite3"
    exit_code = admin_cli.main(["--json", "provision", "--db-path", str(db_path)])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert captured.err == ""
    payload = _parse_json_stdout(captured.out)
    assert payload["ok"] is True
    assert payload["command"] == "provision"
    data = cast(dict[str, Any], payload["data"])
    assert data["schema_version"] == CURRENT_SCHEMA_VERSION
    assert data["db_path"] == str(db_path)
    assert db_path.exists()
    if os.name == "posix":
        assert _posix_mode(db_path) == 0o600
    assert inspect_db_health(db_path).ok is True


def test_provision_is_idempotent(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "lms.sqlite3"
    assert admin_cli.main(["--json", "provision", "--db-path", str(db_path)]) == 0
    capsys.readouterr()
    _create_sentinel_table(db_path, "keep-me")

    exit_code = admin_cli.main(["--json", "provision", "--db-path", str(db_path)])
    captured = capsys.readouterr()

    assert exit_code == 0
    payload = _parse_json_stdout(captured.out)
    assert payload["ok"] is True
    assert _read_sentinel(db_path) == "keep-me"


def test_provision_fails_closed_on_corrupt_db(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "corrupt.sqlite3"
    garbage = b"not a valid sqlite database"
    db_path.write_bytes(garbage)

    exit_code = admin_cli.main(["--json", "provision", "--db-path", str(db_path)])
    captured = capsys.readouterr()

    assert exit_code == 12
    payload = _parse_json_stdout(captured.out)
    assert payload["ok"] is False
    assert payload["command"] == "provision"
    error = cast(dict[str, Any], payload["error"])
    assert error["code"] == "CORRUPT"
    assert isinstance(error["message"], str) and error["message"]
    assert db_path.read_bytes() == garbage


def test_provision_fails_closed_on_unsupported_schema(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "future.sqlite3"
    _create_empty_db_with_version(db_path, CURRENT_SCHEMA_VERSION + 1)

    exit_code = admin_cli.main(["--json", "provision", "--db-path", str(db_path)])
    captured = capsys.readouterr()

    assert exit_code == 14
    payload = _parse_json_stdout(captured.out)
    assert payload["ok"] is False
    error = cast(dict[str, Any], payload["error"])
    assert error["code"] == "UNSUPPORTED_SCHEMA"


def test_health_reports_healthy_db(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "lms.sqlite3"
    provision_db(db_path)

    exit_code = admin_cli.main(["--json", "health", "--db-path", str(db_path)])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert captured.err == ""
    payload = _parse_json_stdout(captured.out)
    assert payload["ok"] is True
    assert payload["command"] == "health"
    data = cast(dict[str, Any], payload["data"])
    assert data["ok"] is True
    assert data["error_code"] is None
    assert data["schema_version"] == CURRENT_SCHEMA_VERSION
    assert data["db_path"] == str(db_path)
    assert isinstance(data["detail"], str) and data["detail"]


@pytest.mark.parametrize(
    "expected_code",
    [
        "NOT_PROVISIONED",
        "MISSING_OR_LOCKED",
        "CORRUPT",
        "MIGRATION_REQUIRED",
        "UNSUPPORTED_SCHEMA",
    ],
)
def test_health_reports_all_five_failure_classes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    expected_code: CliErrorCode,
) -> None:
    db_path = (
        tmp_path / "nested" / "not_provisioned.sqlite3"
        if expected_code == "NOT_PROVISIONED"
        else tmp_path / f"{expected_code.lower()}.sqlite3"
    )
    if expected_code == "NOT_PROVISIONED":
        pass
    elif expected_code == "MISSING_OR_LOCKED":
        db_path.mkdir()
    elif expected_code == "CORRUPT":
        db_path.write_bytes(b"corrupt payload")
    elif expected_code == "MIGRATION_REQUIRED":
        _create_empty_db_with_version(db_path, 0)
    elif expected_code == "UNSUPPORTED_SCHEMA":
        _create_empty_db_with_version(db_path, CURRENT_SCHEMA_VERSION + 1)

    exit_code = admin_cli.main(["--json", "health", "--db-path", str(db_path)])
    captured = capsys.readouterr()

    assert exit_code == _EXPECTED_EXIT_CODES[expected_code]
    payload = _parse_json_stdout(captured.out)
    assert payload["ok"] is False
    assert payload["command"] == "health"
    error = cast(dict[str, Any], payload["error"])
    assert error["code"] == expected_code
    assert isinstance(error["message"], str) and error["message"]
    if expected_code == "NOT_PROVISIONED":
        assert not db_path.exists()
        assert not db_path.parent.exists()


def test_migrate_outdated_db_creates_verified_backup(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "lms.sqlite3"
    backup_dir = tmp_path / "backups"
    _create_empty_db_with_version(db_path, 0)
    _create_sentinel_table(db_path, "v0-data")

    exit_code = admin_cli.main(
        ["--json", "migrate", "--db-path", str(db_path), "--backup-dir", str(backup_dir)]
    )
    captured = capsys.readouterr()

    assert exit_code == 0
    payload = _parse_json_stdout(captured.out)
    assert payload["ok"] is True
    assert payload["command"] == "migrate"
    assert inspect_db_health(db_path).ok is True
    assert _user_version(db_path) == CURRENT_SCHEMA_VERSION
    assert _read_sentinel(db_path) == "v0-data"

    backups = list(backup_dir.glob("*.sqlite3"))
    assert len(backups) == 1
    assert _quick_check(backups[0]) == [("ok",)]
    assert _user_version(backups[0]) == 0


def test_migrate_is_idempotent_on_current_db(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "lms.sqlite3"
    backup_dir = tmp_path / "backups"
    provision_db(db_path)

    exit_code = admin_cli.main(
        ["--json", "migrate", "--db-path", str(db_path), "--backup-dir", str(backup_dir)]
    )
    captured = capsys.readouterr()

    assert exit_code == 0
    payload = _parse_json_stdout(captured.out)
    assert payload["ok"] is True
    assert not backup_dir.exists() or list(backup_dir.glob("*.sqlite3")) == []


@pytest.mark.parametrize(
    "expected_code",
    ["NOT_PROVISIONED", "CORRUPT", "UNSUPPORTED_SCHEMA"],
)
def test_migrate_fails_closed_on_invalid_states(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    expected_code: CliErrorCode,
) -> None:
    db_path = tmp_path / f"{expected_code.lower()}.sqlite3"
    if expected_code == "CORRUPT":
        db_path.write_bytes(b"not sqlite")
    elif expected_code == "UNSUPPORTED_SCHEMA":
        _create_empty_db_with_version(db_path, CURRENT_SCHEMA_VERSION + 1)

    exit_code = admin_cli.main(["--json", "migrate", "--db-path", str(db_path)])
    captured = capsys.readouterr()

    assert exit_code == _EXPECTED_EXIT_CODES[expected_code]
    payload = _parse_json_stdout(captured.out)
    assert payload["ok"] is False
    error = cast(dict[str, Any], payload["error"])
    assert error["code"] == expected_code


def test_backup_creates_verified_private_copy(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "live.sqlite3"
    backup_path = tmp_path / "backups" / "snapshot.sqlite3"
    provision_db(db_path)
    _create_sentinel_table(db_path, "before")

    backup_exit = admin_cli.main(
        ["--json", "backup", "--db-path", str(db_path), "--dest", str(backup_path)]
    )
    backup_captured = capsys.readouterr()
    assert backup_exit == 0
    backup_payload = _parse_json_stdout(backup_captured.out)
    assert backup_payload["ok"] is True
    assert backup_payload["command"] == "backup"
    assert backup_path.exists()
    if os.name == "posix":
        assert _posix_mode(backup_path) == 0o600
    assert _quick_check(backup_path) == [("ok",)]
    assert _read_sentinel(backup_path) == "before"


def test_backup_without_keep_returns_empty_pruned_list(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "live.sqlite3"
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    older = backup_dir / "bkp-1.sqlite3"
    older.write_bytes(b"older")
    os.utime(older, (1000.0, 1000.0))

    dest_path = backup_dir / "bkp-2.sqlite3"
    provision_db(db_path)

    exit_code = admin_cli.main(
        ["--json", "backup", "--db-path", str(db_path), "--dest", str(dest_path)]
    )
    captured = capsys.readouterr()

    assert exit_code == 0
    payload = _parse_json_stdout(captured.out)
    assert payload["ok"] is True
    data = cast(dict[str, Any], payload["data"])
    assert data["pruned"] == []
    assert older.exists()
    assert dest_path.exists()


def test_backup_keep_prunes_older_backups_and_reports_pruned_paths(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "live.sqlite3"
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    provision_db(db_path)

    bkp_1 = backup_dir / "bkp-1.sqlite3"
    bkp_2 = backup_dir / "bkp-2.sqlite3"
    bkp_3 = backup_dir / "bkp-3.sqlite3"
    for path, mtime in (
        (bkp_1, 1000.0),
        (bkp_2, 2000.0),
        (bkp_3, 3000.0),
    ):
        path.write_bytes(b"old")
        os.utime(path, (mtime, mtime))

    notes = backup_dir / "notes.txt"
    notes.write_text("unrelated", encoding="utf-8")

    bkp_4 = backup_dir / "bkp-4.sqlite3"
    exit_code = admin_cli.main(
        [
            "--json",
            "backup",
            "--db-path",
            str(db_path),
            "--dest",
            str(bkp_4),
            "--keep",
            "2",
        ]
    )
    captured = capsys.readouterr()

    assert exit_code == 0
    payload = _parse_json_stdout(captured.out)
    assert payload["ok"] is True
    data = cast(dict[str, Any], payload["data"])
    assert data["pruned"] == [str(bkp_2), str(bkp_1)]
    assert bkp_4.exists()
    assert bkp_3.exists()
    assert not bkp_2.exists()
    assert not bkp_1.exists()
    assert notes.exists()


def test_backup_keep_one_plain_text_reports_pruned_count(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "live.sqlite3"
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    provision_db(db_path)

    older = backup_dir / "bkp-1.sqlite3"
    older.write_bytes(b"old")
    os.utime(older, (1000.0, 1000.0))

    newest = backup_dir / "bkp-2.sqlite3"
    exit_code = admin_cli.main(
        ["backup", "--db-path", str(db_path), "--dest", str(newest), "--keep", "1"]
    )
    captured = capsys.readouterr()

    assert exit_code == 0
    assert "(pruned 1" in captured.out
    assert newest.exists()
    assert not older.exists()


def test_backup_keep_never_prunes_live_db_in_dest_parent(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()
    live_db = shared_dir / "lms.sqlite3"
    provision_db(live_db)
    _create_sentinel_table(live_db, "live-data")
    os.utime(live_db, (1000.0, 1000.0))

    old_bkp = shared_dir / "bkp-1.sqlite3"
    old_bkp.write_bytes(b"old")
    os.utime(old_bkp, (2000.0, 2000.0))

    new_bkp = shared_dir / "bkp-2.sqlite3"
    exit_code = admin_cli.main(
        [
            "--json",
            "backup",
            "--db-path",
            str(live_db),
            "--dest",
            str(new_bkp),
            "--keep",
            "1",
        ]
    )
    captured = capsys.readouterr()

    assert exit_code == 0
    payload = _parse_json_stdout(captured.out)
    assert payload["ok"] is True
    data = cast(dict[str, Any], payload["data"])
    assert data["pruned"] == [str(old_bkp)]
    assert live_db.exists()
    assert _read_sentinel(live_db) == "live-data"
    assert new_bkp.exists()
    assert not old_bkp.exists()


def test_backup_keep_prunes_only_matching_custom_dest_suffix(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "live.sqlite3"
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    provision_db(db_path)

    old_custom = backup_dir / "old.db"
    old_custom.write_bytes(b"old-db")
    os.utime(old_custom, (1000.0, 1000.0))

    unrelated_sqlite = backup_dir / "keep.sqlite3"
    unrelated_sqlite.write_bytes(b"unrelated-sqlite")
    os.utime(unrelated_sqlite, (500.0, 500.0))

    new_custom = backup_dir / "new.db"
    exit_code = admin_cli.main(
        [
            "--json",
            "backup",
            "--db-path",
            str(db_path),
            "--dest",
            str(new_custom),
            "--keep",
            "1",
        ]
    )
    captured = capsys.readouterr()

    assert exit_code == 0
    payload = _parse_json_stdout(captured.out)
    assert payload["ok"] is True
    data = cast(dict[str, Any], payload["data"])
    assert data["pruned"] == [str(old_custom)]
    assert new_custom.exists()
    assert not old_custom.exists()
    assert unrelated_sqlite.exists()


@pytest.mark.parametrize("keep_value", ["0", "-1"])
def test_backup_rejects_non_positive_keep(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    keep_value: str,
) -> None:
    db_path = tmp_path / "live.sqlite3"
    dest_path = tmp_path / "backups" / "snapshot.sqlite3"
    provision_db(db_path)

    exit_code = admin_cli.main(
        [
            "--json",
            "backup",
            "--db-path",
            str(db_path),
            "--dest",
            str(dest_path),
            "--keep",
            keep_value,
        ]
    )
    captured = capsys.readouterr()

    assert exit_code == 2
    payload = _parse_json_stdout(captured.out)
    assert payload["ok"] is False
    error = cast(dict[str, Any], payload["error"])
    assert error["code"] == "VALIDATION_ERROR"
    assert not dest_path.exists()


def test_restore_replaces_db_with_safety_backup(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "live.sqlite3"
    backup_path = tmp_path / "backups" / "snapshot.sqlite3"
    safety_dir = tmp_path / "safety"
    provision_db(db_path)
    _create_sentinel_table(db_path, "before")
    backup_db(db_path, backup_path)

    _create_sentinel_table(db_path, "after")

    restore_exit = admin_cli.main(
        [
            "--json",
            "restore",
            "--backup-path",
            str(backup_path),
            "--db-path",
            str(db_path),
            "--pre-restore-backup-dir",
            str(safety_dir),
        ]
    )
    restore_captured = capsys.readouterr()
    assert restore_exit == 0
    restore_payload = _parse_json_stdout(restore_captured.out)
    assert restore_payload["ok"] is True
    assert restore_payload["command"] == "restore"
    assert _read_sentinel(db_path) == "before"
    if os.name == "posix":
        assert _posix_mode(db_path) == 0o600

    safety_backups = list(safety_dir.glob("*.sqlite3"))
    assert len(safety_backups) == 1
    assert _quick_check(safety_backups[0]) == [("ok",)]
    assert _read_sentinel(safety_backups[0]) == "after"


def test_restore_over_corrupt_live_db_saves_forensic_copy(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "live.sqlite3"
    backup_path = tmp_path / "backups" / "snapshot.sqlite3"
    pre_restore_dir = tmp_path / "pre_restore"
    provision_db(db_path)
    _create_sentinel_table(db_path, "good")
    backup_db(db_path, backup_path)

    corrupt_bytes = b"corrupt live db payload"
    db_path.write_bytes(corrupt_bytes)
    Path(f"{db_path}-wal").write_bytes(b"stale-wal")

    exit_code = admin_cli.main(
        [
            "--json",
            "restore",
            "--backup-path",
            str(backup_path),
            "--db-path",
            str(db_path),
            "--pre-restore-backup-dir",
            str(pre_restore_dir),
        ]
    )
    captured = capsys.readouterr()

    assert exit_code == 0
    payload = _parse_json_stdout(captured.out)
    assert payload["ok"] is True
    assert payload["command"] == "restore"
    assert _read_sentinel(db_path) == "good"
    if os.name == "posix":
        assert _posix_mode(db_path) == 0o600

    forensic_copies = list(pre_restore_dir.glob("*-pre-restore-corrupt-*.sqlite3"))
    assert len(forensic_copies) == 1
    assert forensic_copies[0].read_bytes() == corrupt_bytes
    if os.name == "posix":
        assert _posix_mode(forensic_copies[0]) == 0o600


def test_backup_allows_migration_required_v0_db(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "v0.sqlite3"
    backup_path = tmp_path / "backups" / "v0-backup.sqlite3"
    _create_empty_db_with_version(db_path, 0)

    exit_code = admin_cli.main(
        ["--json", "backup", "--db-path", str(db_path), "--dest", str(backup_path)]
    )
    captured = capsys.readouterr()

    assert exit_code == 0
    payload = _parse_json_stdout(captured.out)
    assert payload["ok"] is True
    assert backup_path.exists()
    if os.name == "posix":
        assert _posix_mode(backup_path) == 0o600
    assert _quick_check(backup_path) == [("ok",)]
    assert _user_version(backup_path) == 0


def test_restore_rejects_corrupt_backup_and_preserves_live_db(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "live.sqlite3"
    bad_backup = tmp_path / "bad.sqlite3"
    provision_db(db_path)
    _create_sentinel_table(db_path, "intact")
    bad_backup.write_bytes(b"corrupt backup bytes")

    exit_code = admin_cli.main(
        [
            "--json",
            "restore",
            "--backup-path",
            str(bad_backup),
            "--db-path",
            str(db_path),
        ]
    )
    captured = capsys.readouterr()

    assert exit_code == 12
    payload = _parse_json_stdout(captured.out)
    assert payload["ok"] is False
    assert payload["command"] == "restore"
    error = cast(dict[str, Any], payload["error"])
    assert error["code"] == "CORRUPT"
    assert _read_sentinel(db_path) == "intact"


def test_restore_rejects_missing_backup_and_preserves_live_db(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "live.sqlite3"
    missing_backup = tmp_path / "does-not-exist.sqlite3"
    provision_db(db_path)
    _create_sentinel_table(db_path, "intact")

    exit_code = admin_cli.main(
        [
            "--json",
            "restore",
            "--backup-path",
            str(missing_backup),
            "--db-path",
            str(db_path),
        ]
    )
    captured = capsys.readouterr()

    assert exit_code == 10
    payload = _parse_json_stdout(captured.out)
    assert payload["ok"] is False
    error = cast(dict[str, Any], payload["error"])
    assert error["code"] == "NOT_PROVISIONED"
    assert _read_sentinel(db_path) == "intact"


def test_backup_fails_closed_on_missing_source_db(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing_db = tmp_path / "missing.sqlite3"
    dest_path = tmp_path / "snapshot.sqlite3"

    exit_code = admin_cli.main(
        ["--json", "backup", "--db-path", str(missing_db), "--dest", str(dest_path)]
    )
    captured = capsys.readouterr()

    assert exit_code == 10
    payload = _parse_json_stdout(captured.out)
    assert payload["ok"] is False
    assert payload["command"] == "backup"
    error = cast(dict[str, Any], payload["error"])
    assert error["code"] == "NOT_PROVISIONED"
    assert not dest_path.exists()


def test_backup_fails_closed_on_corrupt_source_db(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    corrupt_db = tmp_path / "corrupt.sqlite3"
    corrupt_db.write_bytes(b"corrupt db bytes")
    dest_path = tmp_path / "snapshot.sqlite3"

    exit_code = admin_cli.main(
        ["--json", "backup", "--db-path", str(corrupt_db), "--dest", str(dest_path)]
    )
    captured = capsys.readouterr()

    assert exit_code == 12
    payload = _parse_json_stdout(captured.out)
    assert payload["ok"] is False
    error = cast(dict[str, Any], payload["error"])
    assert error["code"] == "CORRUPT"
    assert not dest_path.exists()


def test_plain_text_output_mode_succeeds(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "lms.sqlite3"
    backup_path = tmp_path / "backup.sqlite3"

    assert admin_cli.main(["provision", "--db-path", str(db_path)]) == 0
    prov_out = capsys.readouterr().out
    assert str(CURRENT_SCHEMA_VERSION) in prov_out
    assert str(db_path) in prov_out

    assert admin_cli.main(["migrate", "--db-path", str(db_path)]) == 0
    migrate_out = capsys.readouterr().out
    assert str(CURRENT_SCHEMA_VERSION) in migrate_out
    assert str(db_path) in migrate_out

    assert admin_cli.main(["health", "--db-path", str(db_path)]) == 0
    health_out = capsys.readouterr().out
    assert "healthy" in health_out.lower()
    assert str(CURRENT_SCHEMA_VERSION) in health_out
    assert str(db_path) in health_out

    assert admin_cli.main(["backup", "--db-path", str(db_path), "--dest", str(backup_path)]) == 0
    backup_out = capsys.readouterr().out
    assert str(backup_path) in backup_out

    assert (
        admin_cli.main(["restore", "--backup-path", str(backup_path), "--db-path", str(db_path)])
        == 0
    )
    restore_out = capsys.readouterr().out
    assert str(db_path) in restore_out
    assert str(CURRENT_SCHEMA_VERSION) in restore_out


def test_plain_text_error_emits_to_stderr(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing_db = tmp_path / "missing.sqlite3"

    exit_code = admin_cli.main(["health", "--db-path", str(missing_db)])
    captured = capsys.readouterr()

    assert exit_code == 10
    assert "NOT_PROVISIONED" in captured.err


def test_json_flag_after_subcommand(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "lms.sqlite3"
    provision_db(db_path)

    exit_code = admin_cli.main(["health", "--json", "--db-path", str(db_path)])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert captured.err == ""
    payload = _parse_json_stdout(captured.out)
    assert payload["ok"] is True
    assert "cli_schema_version" in payload


def test_invalid_flag_error_handling(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        admin_cli.main(["health", "--bogus-flag"])
    plain_captured = capsys.readouterr()
    assert exc_info.value.code == 2
    assert plain_captured.err.strip()

    json_exit = admin_cli.main(["health", "--json", "--bogus-flag"])
    json_captured = capsys.readouterr()
    assert json_exit == 2
    payload = _parse_json_stdout(json_captured.out)
    assert payload["ok"] is False
    error = cast(dict[str, Any], payload["error"])
    assert error["code"] == "VALIDATION_ERROR"


def test_lmsd_admin_subprocess_smoke(tmp_path: Path) -> None:
    exe = shutil.which("lmsd-admin") or str(Path(sys.executable).parent / "lmsd-admin")
    db_path = tmp_path / "smoke.sqlite3"

    result = subprocess.run(
        [exe, "--json", "provision", "--db-path", str(db_path)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"
    assert result.stderr == ""
    payload = _parse_json_stdout(result.stdout)
    assert payload["ok"] is True
    assert payload["command"] == "provision"
