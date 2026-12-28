"""Static validation tests for hardened systemd unit templates (AC-SVC-01, AC-SVC-02, AC-BKP-01)."""

from __future__ import annotations

import configparser
import shlex
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SYSTEMD_DIR = REPO_ROOT / "packaging" / "systemd"
RUNBOOK_PATH = REPO_ROOT / "packaging" / "README.md"

LMSD_SOCKET = SYSTEMD_DIR / "lmsd.socket"
LMSD_SERVICE = SYSTEMD_DIR / "lmsd.service"
BACKUP_SERVICE = SYSTEMD_DIR / "lmsd-backup.service"
BACKUP_TIMER = SYSTEMD_DIR / "lmsd-backup.timer"


def _parse_unit(path: Path) -> configparser.RawConfigParser:
    assert path.is_file(), f"Missing systemd unit template: {path}"
    parser = configparser.RawConfigParser(strict=True)
    parser.optionxform = lambda optionstr: optionstr  # preserve systemd key casing
    parser.read(path, encoding="utf-8")
    return parser


def _extract_flag_value(tokens: list[str], flag: str) -> str:
    assert flag in tokens, f"Missing {flag} in {tokens!r}"
    idx = tokens.index(flag)
    assert idx + 1 < len(tokens), f"Flag {flag} missing value in {tokens!r}"
    return tokens[idx + 1]


def _backup_command_tokens(exec_start: str) -> list[str]:
    outer = shlex.split(exec_start)
    if len(outer) >= 3 and outer[0] in {"/bin/sh", "sh"} and outer[1] == "-c":
        return shlex.split(outer[2])
    return outer


class TestLmsdSocketUnit:
    """Invariants for packaging/systemd/lmsd.socket (AC-SVC-01)."""

    def test_exists(self) -> None:
        assert LMSD_SOCKET.is_file(), f"Expected unit file at {LMSD_SOCKET}"

    def test_socket_section(self) -> None:
        unit = _parse_unit(LMSD_SOCKET)
        assert unit.has_section("Socket"), "Missing [Socket] section"

        assert unit.get("Socket", "Accept") == "no"
        listen_stream = unit.get("Socket", "ListenStream").strip()
        assert listen_stream, "ListenStream must be non-empty"
        assert unit.get("Socket", "RuntimeDirectoryMode") == "0755"
        assert unit.get("Socket", "SocketMode") == "0660"
        assert unit.get("Socket", "SocketUser") == "lmsd"
        assert unit.get("Socket", "SocketGroup") == "live-quiz"
        assert unit.get("Socket", "RemoveOnStop") in {"true", "yes"}

    def test_install_section(self) -> None:
        unit = _parse_unit(LMSD_SOCKET)
        assert unit.has_section("Install"), "Missing [Install] section"
        assert "sockets.target" in unit.get("Install", "WantedBy").split()


class TestLmsdServiceUnit:
    """Invariants for packaging/systemd/lmsd.service (AC-SVC-01, AC-SVC-02)."""

    def test_exists(self) -> None:
        assert LMSD_SERVICE.is_file(), f"Expected unit file at {LMSD_SERVICE}"

    def test_unit_socket_dependencies(self) -> None:
        unit = _parse_unit(LMSD_SERVICE)
        assert unit.has_section("Unit"), "Missing [Unit] section"
        assert "lmsd.socket" in unit.get("Unit", "Requires").split()
        assert "lmsd.socket" in unit.get("Unit", "After").split()

    def test_service_hardening(self) -> None:
        unit = _parse_unit(LMSD_SERVICE)
        assert unit.has_section("Service"), "Missing [Service] section"

        assert unit.get("Service", "User") == "lmsd"
        assert unit.get("Service", "Group") == "lmsd"
        assert unit.get("Service", "UMask") == "0077"
        assert unit.get("Service", "NoNewPrivileges") == "true"
        assert unit.get("Service", "ProtectSystem") == "strict"
        assert unit.get("Service", "ProtectHome") == "true"
        assert unit.get("Service", "PrivateTmp") == "true"
        assert unit.get("Service", "PrivateDevices") == "true"
        assert unit.get("Service", "StateDirectory") == "live-quiz"
        assert unit.get("Service", "StateDirectoryMode") == "0700"
        assert unit.get("Service", "ReadWritePaths").strip()

        exec_start = unit.get("Service", "ExecStart").strip()
        assert "lmsd" in exec_start
        assert "--idle-timeout-s" in exec_start


class TestBackupServiceUnit:
    """Invariants for packaging/systemd/lmsd-backup.service (AC-BKP-01)."""

    def test_exists(self) -> None:
        assert BACKUP_SERVICE.is_file(), f"Expected unit file at {BACKUP_SERVICE}"

    def test_backup_service_hardening(self) -> None:
        unit = _parse_unit(BACKUP_SERVICE)
        assert unit.has_section("Service"), "Missing [Service] section"

        assert unit.get("Service", "Type") == "oneshot"
        assert unit.get("Service", "User") == "lmsd"
        assert unit.get("Service", "Group") == "lmsd"
        assert unit.get("Service", "UMask") == "0077"
        assert unit.get("Service", "NoNewPrivileges") == "true"
        assert unit.get("Service", "ProtectSystem") == "strict"
        assert unit.get("Service", "ProtectHome") == "true"
        assert unit.get("Service", "PrivateTmp") == "true"
        assert unit.get("Service", "ReadWritePaths").strip()

        exec_start = unit.get("Service", "ExecStart").strip()
        assert "lmsd-admin" in exec_start
        assert "backup" in exec_start
        assert "--keep" in exec_start


class TestBackupTimerUnit:
    """Invariants for packaging/systemd/lmsd-backup.timer (AC-BKP-01)."""

    def test_exists(self) -> None:
        assert BACKUP_TIMER.is_file(), f"Expected unit file at {BACKUP_TIMER}"

    def test_timer_section(self) -> None:
        unit = _parse_unit(BACKUP_TIMER)
        assert unit.has_section("Timer"), "Missing [Timer] section"

        on_calendar = unit.get("Timer", "OnCalendar").strip()
        assert on_calendar, "OnCalendar must be non-empty"
        assert unit.get("Timer", "Persistent") == "true"
        assert unit.get("Timer", "Unit") == "lmsd-backup.service"

    def test_install_section(self) -> None:
        unit = _parse_unit(BACKUP_TIMER)
        assert unit.has_section("Install"), "Missing [Install] section"
        assert "timers.target" in unit.get("Install", "WantedBy").split()


@pytest.mark.parametrize("unit_path", [LMSD_SERVICE, BACKUP_SERVICE])
def test_service_never_root_or_permissive_umask(unit_path: Path) -> None:
    """Service units must never run as root or use permissive UMask values (AC-SVC-01)."""
    unit = _parse_unit(unit_path)
    assert unit.has_section("Service"), f"Missing [Service] section in {unit_path}"

    user = unit.get("Service", "User", fallback="").strip()
    group = unit.get("Service", "Group", fallback="").strip()
    umask = unit.get("Service", "UMask", fallback="").strip()

    assert user and user != "root", f"{unit_path.name} must set a non-root User"
    assert group and group != "root", f"{unit_path.name} must set a non-root Group"
    assert umask and umask not in {"0000", "0022"}, (
        f"{unit_path.name} must not use permissive UMask={umask}"
    )


def test_cross_unit_paths_and_thresholds_align() -> None:
    socket_unit = _parse_unit(LMSD_SOCKET)
    service_unit = _parse_unit(LMSD_SERVICE)
    backup_unit = _parse_unit(BACKUP_SERVICE)

    listen_stream = socket_unit.get("Socket", "ListenStream").strip()
    assert Path(listen_stream).is_absolute(), f"ListenStream must be absolute: {listen_stream!r}"

    service_tokens = shlex.split(service_unit.get("Service", "ExecStart").strip())
    backup_tokens = _backup_command_tokens(backup_unit.get("Service", "ExecStart").strip())

    assert _extract_flag_value(service_tokens, "--socket-path") == listen_stream
    assert _extract_flag_value(service_tokens, "--db-path") == _extract_flag_value(
        backup_tokens, "--db-path"
    )
    assert float(_extract_flag_value(service_tokens, "--idle-timeout-s")) > 0
    assert int(_extract_flag_value(backup_tokens, "--keep")) >= 1


def _read_runbook() -> str:
    assert RUNBOOK_PATH.is_file(), f"Missing operator runbook: {RUNBOOK_PATH}"
    return RUNBOOK_PATH.read_text(encoding="utf-8")


class TestOperatorRunbook:
    """Invariants keeping packaging/README.md aligned with systemd units and CLI contracts."""

    def test_runbook_exists(self) -> None:
        text = _read_runbook()
        assert text.strip(), f"Operator runbook must not be empty: {RUNBOOK_PATH}"

    def test_runbook_matches_systemd_unit_directives(self) -> None:
        text = _read_runbook()
        socket_unit = _parse_unit(LMSD_SOCKET)
        service_unit = _parse_unit(LMSD_SERVICE)
        backup_unit = _parse_unit(BACKUP_SERVICE)
        timer_unit = _parse_unit(BACKUP_TIMER)

        service_tokens = shlex.split(service_unit.get("Service", "ExecStart").strip())
        backup_tokens = _backup_command_tokens(backup_unit.get("Service", "ExecStart").strip())

        # Why: values are parsed dynamically from the unit templates so later edits cannot drift
        # silently out of sync with packaging/README.md.
        expected_entries = {
            "lmsd.socket unit filename": LMSD_SOCKET.name,
            "lmsd.service unit filename": LMSD_SERVICE.name,
            "lmsd-backup.service unit filename": BACKUP_SERVICE.name,
            "lmsd-backup.timer unit filename": BACKUP_TIMER.name,
            "ListenStream": socket_unit.get("Socket", "ListenStream").strip(),
            "SocketGroup": socket_unit.get("Socket", "SocketGroup").strip(),
            "SocketMode": socket_unit.get("Socket", "SocketMode").strip(),
            "User": service_unit.get("Service", "User").strip(),
            "--db-path": _extract_flag_value(service_tokens, "--db-path"),
            "--http-port": _extract_flag_value(service_tokens, "--http-port"),
            "--idle-timeout-s": _extract_flag_value(service_tokens, "--idle-timeout-s"),
            "--keep": _extract_flag_value(backup_tokens, "--keep"),
            "OnCalendar": timer_unit.get("Timer", "OnCalendar").strip(),
        }
        missing = [
            f"{label}={value!r}" for label, value in expected_entries.items() if value not in text
        ]
        assert not missing, f"packaging/README.md is missing live unit directives: {missing}"

    def test_runbook_covers_lmsd_admin_commands_and_flags(self) -> None:
        text = _read_runbook()
        required_tokens = (
            "provision",
            "health",
            "migrate",
            "backup",
            "restore",
            "--db-path",
            "--backup-dir",
            "--dest",
            "--keep",
            "--backup-path",
            "--pre-restore-backup-dir",
            "--json",
        )
        missing = [token for token in required_tokens if token not in text]
        assert not missing, f"packaging/README.md is missing lmsd-admin tokens: {missing}"

    def test_runbook_covers_client_socket_nixos_and_offhost_sync(self) -> None:
        text = _read_runbook()
        required_tokens = (
            "LIVE_QUIZ_SOCKET_PATH",
            "--socket-path",
            "NixOS",
            "ExecStart=",
            "age",
            "restic",
        )
        missing = [token for token in required_tokens if token not in text]
        assert not missing, f"packaging/README.md is missing operator integration tokens: {missing}"

    def test_runbook_preserves_security_boundaries(self) -> None:
        text = _read_runbook()
        missing_modes = [mode for mode in ("0600", "0700") if mode not in text]
        assert not missing_modes, (
            f"packaging/README.md must document strict modes {missing_modes}"
        )

        # Why: the runbook states enforced modes (0600/0700/0660) directly without citing unsafe
        # commands, so any occurrence of these snippets signals a security regression.
        forbidden_snippets = ("User=root", "chmod 644", "chmod 666", "chmod 777")
        lowered = text.lower()
        found = [snippet for snippet in forbidden_snippets if snippet.lower() in lowered]
        assert not found, f"packaging/README.md contains unsafe recommendations: {found}"
