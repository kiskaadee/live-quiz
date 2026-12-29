"""Static validation tests for hardened systemd unit templates (AC-SVC-01, AC-SVC-02, AC-BKP-01)."""

from __future__ import annotations

import configparser
import re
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

        # Why: values are bound to their live directive keys/flags from the unit templates rather
        # than bare substrings so unrelated occurrences cannot mask drift in packaging/README.md.
        unit_filenames = (
            LMSD_SOCKET.name,
            LMSD_SERVICE.name,
            BACKUP_SERVICE.name,
            BACKUP_TIMER.name,
        )
        missing: list[str] = [
            f"unit {name}"
            for name in unit_filenames
            if not re.search(rf"\b{re.escape(name)}\b", text)
        ]

        expected_directives = {
            "ListenStream": socket_unit.get("Socket", "ListenStream").strip(),
            "SocketUser": socket_unit.get("Socket", "SocketUser").strip(),
            "SocketGroup": socket_unit.get("Socket", "SocketGroup").strip(),
            "SocketMode": socket_unit.get("Socket", "SocketMode").strip(),
            "User": service_unit.get("Service", "User").strip(),
            "Group": service_unit.get("Service", "Group").strip(),
            "UMask": service_unit.get("Service", "UMask").strip(),
            "StateDirectoryMode": service_unit.get("Service", "StateDirectoryMode").strip(),
            "OnCalendar": timer_unit.get("Timer", "OnCalendar").strip(),
        }
        for key, val in expected_directives.items():
            pattern = rf"\b{re.escape(key)}\s*=\s*(?P<q>['\"]?){re.escape(val)}(?P=q)(?=\s|$|[;`])"
            if not re.search(pattern, text):
                missing.append(f"{key}={val!r}")

        expected_flags = {
            "--db-path": _extract_flag_value(service_tokens, "--db-path"),
            "--socket-path": _extract_flag_value(service_tokens, "--socket-path"),
            "--http-host": _extract_flag_value(service_tokens, "--http-host"),
            "--http-port": _extract_flag_value(service_tokens, "--http-port"),
            "--idle-timeout-s": _extract_flag_value(service_tokens, "--idle-timeout-s"),
            "--keep": _extract_flag_value(backup_tokens, "--keep"),
        }
        for flag, val in expected_flags.items():
            pattern = rf"(?<!\w){re.escape(flag)}\s+{re.escape(val)}(?=\s|$|['\"`;])"
            if not re.search(pattern, text):
                missing.append(f"{flag} {val}")

        assert not missing, f"packaging/README.md is missing live unit directives: {missing}"

    def test_runbook_documents_lmsd_admin_commands(self) -> None:
        text = _read_runbook()
        commands = ("provision", "health", "migrate", "backup", "restore")
        missing = [
            f"lmsd-admin {cmd}"
            for cmd in commands
            if not re.search(rf"\blmsd-admin\s+{cmd}\b", text)
        ]
        assert not missing, f"packaging/README.md is missing lmsd-admin commands: {missing}"

    def test_runbook_documents_lmsd_admin_flags(self) -> None:
        text = _read_runbook()
        flags = (
            "--db-path",
            "--backup-dir",
            "--dest",
            "--keep",
            "--backup-path",
            "--pre-restore-backup-dir",
            "--json",
        )
        missing = [
            flag
            for flag in flags
            if not re.search(rf"(?<!\w){re.escape(flag)}(?=[\s=`\"']|$)", text)
        ]
        assert not missing, f"packaging/README.md is missing lmsd-admin flags: {missing}"

    def test_runbook_documents_client_socket_override(self) -> None:
        text = _read_runbook()
        required = (
            "LIVE_QUIZ_SOCKET_PATH=/run/live-quiz/lmsd.sock",
            "--socket-path /run/live-quiz/lmsd.sock",
        )
        missing = [
            entry
            for entry in required
            if not re.search(rf"{re.escape(entry)}(?=\s|$|['\"`;])", text)
        ]
        assert not missing, (
            f"packaging/README.md is missing client socket override guidance: {missing}"
        )

    def test_runbook_documents_nixos_deployment(self) -> None:
        text = _read_runbook()
        required_patterns = (
            (r"\bNixOS\b", "NixOS"),
            (r"ExecStart=", "ExecStart="),
            (r"\bcreateHome\s*=\s*true\b", "createHome = true"),
            (r'\bhomeMode\s*=\s*"700"', 'homeMode = "700"'),
        )
        missing = [
            label for pattern, label in required_patterns if not re.search(pattern, text)
        ]
        assert not missing, f"packaging/README.md is missing NixOS deployment entries: {missing}"

    def test_runbook_documents_offhost_encrypted_sync(self) -> None:
        text = _read_runbook()
        required_patterns = (
            (r"\bage\s+-r\b", "age -r"),
            (r"\brestic\s+backup\b", "restic backup"),
            (
                re.escape("--preserve-env=RESTIC_REPOSITORY,RESTIC_PASSWORD_FILE"),
                "--preserve-env=RESTIC_REPOSITORY,RESTIC_PASSWORD_FILE",
            ),
        )
        missing = [
            label for pattern, label in required_patterns if not re.search(pattern, text)
        ]
        assert not missing, (
            f"packaging/README.md is missing off-host encrypted sync guidance: {missing}"
        )

    def test_runbook_documents_strict_file_modes(self) -> None:
        lines = _read_runbook().splitlines()
        # Why: require path and mode on the same line so a strict mode mentioned for one path
        # cannot satisfy the expectation for a different path.
        expectations = (
            (r"\blms\.sqlite3\b", r"\b0600\b", "lms.sqlite3 -> 0600"),
            (r"/var/lib/live-quiz/?(?=[\s`\"'|]|$)", r"\b0700\b", "/var/lib/live-quiz -> 0700"),
            (
                r"/var/lib/live-quiz/backups/(?=[\s`\"'|]|$)",
                r"\b0700\b",
                "/var/lib/live-quiz/backups/ -> 0700",
            ),
            (
                r"/var/lib/live-quiz/backups/\*\.sqlite3(?=['\"`\s|]|$)",
                r"\b0600\b",
                "/var/lib/live-quiz/backups/*.sqlite3 -> 0600",
            ),
            (r"\blmsd\.sock\b", r"\b0660\b", "lmsd.sock -> 0660"),
        )
        missing = [
            label
            for path_pat, mode_pat, label in expectations
            if not any(re.search(path_pat, line) and re.search(mode_pat, line) for line in lines)
        ]
        assert not missing, (
            f"packaging/README.md is missing same-line strict path/mode pairs: {missing}"
        )

    def test_runbook_omits_unsafe_privilege_recommendations(self) -> None:
        text = _read_runbook()
        # Why: the runbook states enforced modes directly without citing unsafe commands, so any
        # case-insensitive match signals a privilege or permission regression.
        forbidden_patterns = (
            (r"\b(?:user|group)\s*=\s*['\"]?(?:root|0)['\"]?\b", "User/Group=root or 0"),
            (
                r"\bchmod(?:\s+-[A-Za-z]+)*\s+['\"]?"
                r"(?:0*[0-7]?[4-7][4-7][0-7]|0*[0-7]{2,3}[4-7]|0*[0-7]?[0-7][4-7]0"
                r"|[ugo]*[ago][+=][rwxXst]+|\+[rwxXst]*[rw][rwxXst]*)"
                r"(?=['\"\s;]|$)",
                "permissive chmod",
            ),
            (
                r"\bumask(?:\s*=\s*|\s+)['\"]?(?!0*77(?=['\"\s;]|$))[0-7]{1,4}(?=['\"\s;]|$)",
                "permissive umask/UMask",
            ),
            (
                r"\bsocketmode\s*=\s*['\"]?"
                r"(?!0*(?:660|600)(?=['\"\s;]|$))[0-7]{3,4}(?=['\"\s;]|$)",
                "permissive SocketMode",
            ),
            (
                r"\bstatedirectorymode\s*=\s*['\"]?"
                r"(?!0*700(?=['\"\s;]|$))[0-7]{3,4}(?=['\"\s;]|$)",
                "permissive StateDirectoryMode",
            ),
            (
                r"--http-host[\s=]+['\"]?(?:0\.0\.0\.0|::|\[::\])(?=['\"\s;]|$)",
                "non-loopback --http-host",
            ),
        )
        found = [
            label
            for pattern, label in forbidden_patterns
            if re.search(pattern, text, flags=re.IGNORECASE)
        ]
        assert not found, f"packaging/README.md contains unsafe recommendations: {found}"
