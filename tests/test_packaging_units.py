"""Static validation tests for hardened systemd unit templates (AC-SVC-01, AC-SVC-02, AC-BKP-01)."""

from __future__ import annotations

import configparser
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SYSTEMD_DIR = REPO_ROOT / "packaging" / "systemd"

LMSD_SOCKET = SYSTEMD_DIR / "lmsd.socket"
LMSD_SERVICE = SYSTEMD_DIR / "lmsd.service"
BACKUP_SERVICE = SYSTEMD_DIR / "lmsd-backup.service"
BACKUP_TIMER = SYSTEMD_DIR / "lmsd-backup.timer"


def _parse_unit(path: Path) -> configparser.RawConfigParser:
    assert path.is_file(), f"Missing systemd unit template: {path}"
    parser = configparser.RawConfigParser(strict=False)
    parser.optionxform = lambda optionstr: optionstr  # preserve systemd key casing
    parser.read(path, encoding="utf-8")
    return parser


class TestLmsdSocketUnit:
    """Invariants for packaging/systemd/lmsd.socket (AC-SVC-01)."""

    def test_exists(self) -> None:
        assert LMSD_SOCKET.is_file(), f"Expected unit file at {LMSD_SOCKET}"

    def test_socket_section_hardening_and_lifecycle(self) -> None:
        unit = _parse_unit(LMSD_SOCKET)
        assert unit.has_section("Socket"), "Missing [Socket] section"

        assert unit.get("Socket", "Accept") == "no"
        listen_stream = unit.get("Socket", "ListenStream").strip()
        assert listen_stream, "ListenStream must be non-empty"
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

    def test_service_hardening_and_idle_timeout(self) -> None:
        unit = _parse_unit(LMSD_SERVICE)
        assert unit.has_section("Service"), "Missing [Service] section"

        assert unit.get("Service", "User") == "lmsd"
        assert unit.get("Service", "Group") == "lmsd"
        assert unit.get("Service", "UMask") == "0077"
        assert unit.get("Service", "NoNewPrivileges") == "true"
        assert unit.get("Service", "ProtectSystem") == "strict"
        assert unit.get("Service", "ProtectHome") == "true"
        assert unit.get("Service", "PrivateTmp") == "true"

        exec_start = unit.get("Service", "ExecStart").strip()
        assert "lmsd" in exec_start
        assert "--idle-timeout-s" in exec_start


class TestBackupServiceUnit:
    """Invariants for packaging/systemd/lmsd-backup.service (AC-BKP-01)."""

    def test_exists(self) -> None:
        assert BACKUP_SERVICE.is_file(), f"Expected unit file at {BACKUP_SERVICE}"

    def test_backup_service_hardening_and_command(self) -> None:
        unit = _parse_unit(BACKUP_SERVICE)
        assert unit.has_section("Service"), "Missing [Service] section"

        assert unit.get("Service", "Type") == "oneshot"
        assert unit.get("Service", "User") == "lmsd"
        assert unit.get("Service", "Group") == "lmsd"
        assert unit.get("Service", "UMask") == "0077"
        assert unit.get("Service", "NoNewPrivileges") == "true"
        assert unit.get("Service", "ProtectSystem") == "strict"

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

    assert user != "root", f"{unit_path.name} must not run as root"
    assert group != "root", f"{unit_path.name} must not run with root group"
    assert umask not in {"0000", "0022"}, f"{unit_path.name} must not use permissive UMask={umask}"
