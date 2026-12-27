"""Red tests for the standalone operator CLI ``live_quiz.admin_cli`` (lmsd-admin)."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import stat
from pathlib import Path
from typing import Any, cast

import pytest

from live_quiz import admin_cli, cli
from live_quiz.schemas.cli_contracts import CliErrorCode, exit_code_for_error
from live_quiz.store.admin import inspect_db_health, provision_db
from live_quiz.store.schema import CURRENT_SCHEMA_VERSION

_ADMIN_COMMANDS = frozenset({"provision", "migrate", "backup", "restore", "health"})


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


def _subcommand_names(parser: argparse.ArgumentParser) -> set[str]:
    names: set[str] = set()
    actions: Any = getattr(parser, "_actions", ())
    for action in cast(list[Any], actions):
        choices: Any = getattr(action, "choices", None)
        if isinstance(choices, dict):
            names.update(str(key) for key in cast(dict[Any, Any], choices))
    return names


def test_learningctl_exposes_no_admin_subcommands() -> None:
    """AC-SVC-08: learningctl must not expose operator DB admin commands."""
    parser = cli.build_parser()
    exposed = _subcommand_names(parser)
    overlap = exposed & _ADMIN_COMMANDS
    assert overlap == set(), f"learningctl must not expose admin commands: {sorted(overlap)}"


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

    assert exit_code == exit_code_for_error("CORRUPT")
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

    assert exit_code == exit_code_for_error("UNSUPPORTED_SCHEMA")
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
    db_path = tmp_path / f"{expected_code.lower()}.sqlite3"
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

    assert exit_code == exit_code_for_error(expected_code)
    payload = _parse_json_stdout(captured.out)
    assert payload["ok"] is False
    assert payload["command"] == "health"
    error = cast(dict[str, Any], payload["error"])
    assert error["code"] == expected_code
    assert isinstance(error["message"], str) and error["message"]
    if expected_code == "NOT_PROVISIONED":
        assert not db_path.exists()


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

    assert exit_code == exit_code_for_error(expected_code)
    payload = _parse_json_stdout(captured.out)
    assert payload["ok"] is False
    error = cast(dict[str, Any], payload["error"])
    assert error["code"] == expected_code


def test_backup_and_restore_round_trip_with_safety_backup(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "live.sqlite3"
    backup_path = tmp_path / "backups" / "snapshot.sqlite3"
    safety_dir = tmp_path / "safety"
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

    assert exit_code == exit_code_for_error("CORRUPT")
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

    assert exit_code == exit_code_for_error("NOT_PROVISIONED")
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

    assert exit_code == exit_code_for_error("NOT_PROVISIONED")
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

    assert exit_code == exit_code_for_error("CORRUPT")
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

    assert admin_cli.main(["health", "--db-path", str(db_path)]) == 0
    health_out = capsys.readouterr().out
    assert health_out.strip()

    assert admin_cli.main(["backup", "--db-path", str(db_path), "--dest", str(backup_path)]) == 0
    assert capsys.readouterr().out.strip()

    assert (
        admin_cli.main(["restore", "--backup-path", str(backup_path), "--db-path", str(db_path)])
        == 0
    )
    assert capsys.readouterr().out.strip()


def test_plain_text_error_emits_to_stderr(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing_db = tmp_path / "missing.sqlite3"

    exit_code = admin_cli.main(["health", "--db-path", str(missing_db)])
    captured = capsys.readouterr()

    assert exit_code == exit_code_for_error("NOT_PROVISIONED")
    assert "NOT_PROVISIONED" in captured.err
