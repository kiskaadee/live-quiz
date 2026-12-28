"""Standalone out-of-band operator CLI (``lmsd-admin``) for SQLite administration."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, NoReturn

from live_quiz.schemas.cli_contracts import (
    CLI_SCHEMA_VERSION,
    CliErrorCode,
    exit_code_for_error,
)
from live_quiz.store.admin import (
    backup_db,
    inspect_db_health,
    migrate_db,
    provision_db,
    restore_db,
)
from live_quiz.store.backup import BackupVerificationError, prune_backups
from live_quiz.store.health import DbHealthError

_ADMIN_COMMANDS: frozenset[str] = frozenset(
    {"provision", "health", "migrate", "backup", "restore"}
)
_INACCESSIBLE_SQLITE_PRIMARY_CODES: frozenset[int] = frozenset(
    {
        sqlite3.SQLITE_PERM,
        sqlite3.SQLITE_BUSY,
        sqlite3.SQLITE_LOCKED,
        sqlite3.SQLITE_READONLY,
        sqlite3.SQLITE_CANTOPEN,
    }
)
_INACCESSIBLE_ERROR_TOKENS: tuple[str, ...] = (
    "locked",
    "busy",
    "unable to open",
    "permission",
    "readonly",
)


class _ArgParseError(Exception):
    """Internal signal raised by ``_JsonAwareArgumentParser`` in ``--json`` mode."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class _JsonAwareArgumentParser(argparse.ArgumentParser):
    """ArgumentParser subclass that raises on parse errors when JSON mode is active."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._json_mode: bool = False

    def set_json_mode(self, enabled: bool) -> None:
        self._json_mode = enabled

    def error(self, message: str) -> NoReturn:
        if self._json_mode:
            raise _ArgParseError(message)
        super().error(message)


def _infer_command(argv: Sequence[str]) -> str:
    for token in argv:
        if token in _ADMIN_COMMANDS:
            return token
    return "lmsd-admin"


def _classify_sqlite_operational_error(exc: sqlite3.OperationalError) -> CliErrorCode:
    primary_code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
    msg = str(exc).lower()
    if primary_code in _INACCESSIBLE_SQLITE_PRIMARY_CODES or any(
        token in msg for token in _INACCESSIBLE_ERROR_TOKENS
    ):
        return "MISSING_OR_LOCKED"
    return "CORRUPT"


def build_parser(*, json_mode: bool = False) -> argparse.ArgumentParser:
    """Build the argument parser for ``lmsd-admin``."""
    common = _JsonAwareArgumentParser(add_help=False)
    common.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit single-line JSON output on stdout.",
    )

    parser = _JsonAwareArgumentParser(
        prog="lmsd-admin",
        description="Out-of-band SQLite administration CLI for lmsd.",
    )
    parser.set_json_mode(json_mode)
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit single-line JSON output on stdout.",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    provision_parser = subparsers.add_parser(
        "provision",
        parents=[common],
        help="Provision a new SQLite database or verify an existing one idempotently.",
    )
    provision_parser.add_argument("--db-path", type=Path, required=True)

    health_parser = subparsers.add_parser(
        "health",
        parents=[common],
        help="Inspect SQLite database health without mutating state.",
    )
    health_parser.add_argument("--db-path", type=Path, required=True)

    migrate_parser = subparsers.add_parser(
        "migrate",
        parents=[common],
        help="Migrate an existing SQLite database to the current schema version.",
    )
    migrate_parser.add_argument("--db-path", type=Path, required=True)
    migrate_parser.add_argument("--backup-dir", type=Path, default=None)

    backup_parser = subparsers.add_parser(
        "backup",
        parents=[common],
        help=(
            "Create a verified online SQLite backup with owner-only permissions "
            "(rejects UNSUPPORTED_SCHEMA; allows MIGRATION_REQUIRED for pre-upgrade backups)."
        ),
    )
    backup_parser.add_argument("--db-path", type=Path, required=True)
    backup_parser.add_argument("--dest", type=Path, required=True)
    backup_parser.add_argument(
        "--keep",
        type=int,
        default=None,
        help="Retain only the newest N backups in the destination directory.",
    )

    restore_parser = subparsers.add_parser(
        "restore",
        parents=[common],
        help="Restore a SQLite database atomically from a verified backup.",
    )
    restore_parser.add_argument("--backup-path", type=Path, required=True)
    restore_parser.add_argument("--db-path", type=Path, required=True)
    restore_parser.add_argument("--pre-restore-backup-dir", type=Path, default=None)

    for sub in subparsers.choices.values():
        sub.set_json_mode(json_mode)

    return parser


def _emit_success(
    *,
    command: str,
    data: dict[str, Any],
    as_json: bool,
    plain_message: str,
) -> int:
    if as_json:
        payload = {
            "ok": True,
            "cli_schema_version": CLI_SCHEMA_VERSION,
            "command": command,
            "data": data,
        }
        print(json.dumps(payload))
    else:
        print(plain_message)
    return 0


def _emit_error(
    *,
    command: str,
    code: CliErrorCode,
    message: str,
    as_json: bool,
) -> int:
    if as_json:
        payload = {
            "ok": False,
            "cli_schema_version": CLI_SCHEMA_VERSION,
            "command": command,
            "error": {"code": code, "message": message},
        }
        print(json.dumps(payload))
    else:
        print(f"lmsd-admin: {code}: {message}", file=sys.stderr)
    return exit_code_for_error(code)


def _run_command(args: argparse.Namespace) -> tuple[dict[str, Any], str]:
    command: str = args.command
    if command == "provision":
        db_path: Path = args.db_path
        version = provision_db(db_path)
        data: dict[str, Any] = {
            "schema_version": version,
            "db_path": str(db_path),
        }
        return data, f"provisioned {db_path} (schema_version={version})"

    if command == "health":
        db_path = args.db_path
        status = inspect_db_health(db_path)
        if not status.ok:
            code = status.error_code if status.error_code is not None else "MISSING_OR_LOCKED"
            raise DbHealthError(code, status.detail)
        data = {
            "ok": True,
            "error_code": None,
            "schema_version": status.schema_version,
            "detail": status.detail,
            "db_path": str(db_path),
        }
        return data, f"healthy {db_path} (schema_version={status.schema_version}): {status.detail}"

    if command == "migrate":
        db_path = args.db_path
        backup_dir: Path | None = args.backup_dir
        version = migrate_db(db_path, backup_dir=backup_dir)
        data = {
            "schema_version": version,
            "db_path": str(db_path),
            "backup_dir": str(backup_dir) if backup_dir is not None else None,
        }
        return data, f"migrated {db_path} (schema_version={version})"

    if command == "backup":
        db_path = args.db_path
        dest: Path = args.dest
        keep: int | None = args.keep
        if keep is not None and keep < 1:
            raise ValueError(f"--keep must be >= 1, got {keep!r}")
        status = inspect_db_health(db_path)
        if not status.ok and status.error_code != "MIGRATION_REQUIRED":
            code = status.error_code if status.error_code is not None else "MISSING_OR_LOCKED"
            raise DbHealthError(code, status.detail)
        backup_db(db_path, dest)
        if os.name == "posix":
            os.chmod(dest, 0o600)
        pruned = (
            prune_backups(
                dest.parent,
                keep=keep,
                suffix=dest.suffix or ".sqlite3",
                exclude=(db_path,),
            )
            if keep is not None
            else []
        )
        data = {
            "db_path": str(db_path),
            "dest": str(dest),
            "pruned": [str(p) for p in pruned],
        }
        plain_message = f"backed up {db_path} to {dest}"
        if pruned:
            plain_message = f"{plain_message} (pruned {len(pruned)} old backup(s))"
        return data, plain_message

    if command == "restore":
        backup_path: Path = args.backup_path
        db_path = args.db_path
        pre_restore_backup_dir: Path | None = args.pre_restore_backup_dir
        version = restore_db(
            backup_path,
            db_path,
            pre_restore_backup_dir=pre_restore_backup_dir,
        )
        data = {
            "schema_version": version,
            "backup_path": str(backup_path),
            "db_path": str(db_path),
            "pre_restore_backup_dir": (
                str(pre_restore_backup_dir) if pre_restore_backup_dir is not None else None
            ),
        }
        return data, f"restored {backup_path} to {db_path} (schema_version={version})"

    raise ValueError(f"Unsupported command: {command}")


_DB_TO_CLI_ERROR: dict[str, CliErrorCode] = {
    "NOT_PROVISIONED": "NOT_PROVISIONED",
    "MISSING_OR_LOCKED": "MISSING_OR_LOCKED",
    "CORRUPT": "CORRUPT",
    "MIGRATION_REQUIRED": "MIGRATION_REQUIRED",
    "UNSUPPORTED_SCHEMA": "UNSUPPORTED_SCHEMA",
}


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for the ``lmsd-admin`` operator CLI."""
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    json_requested = "--json" in raw_argv
    parser = build_parser(json_mode=json_requested)
    try:
        args = parser.parse_args(raw_argv)
    except _ArgParseError as exc:
        return _emit_error(
            command=_infer_command(raw_argv),
            code="VALIDATION_ERROR",
            message=exc.message,
            as_json=True,
        )
    command: str = args.command
    as_json = bool(getattr(args, "json", False))

    try:
        data, plain_message = _run_command(args)
    except ValueError as exc:
        return _emit_error(
            command=command,
            code="VALIDATION_ERROR",
            message=str(exc),
            as_json=as_json,
        )
    except DbHealthError as exc:
        code = _DB_TO_CLI_ERROR.get(exc.code, "MISSING_OR_LOCKED")
        return _emit_error(command=command, code=code, message=exc.detail, as_json=as_json)
    except BackupVerificationError as exc:
        return _emit_error(command=command, code="CORRUPT", message=str(exc), as_json=as_json)
    except sqlite3.OperationalError as exc:
        code = _classify_sqlite_operational_error(exc)
        return _emit_error(command=command, code=code, message=str(exc), as_json=as_json)
    except sqlite3.DatabaseError as exc:
        return _emit_error(command=command, code="CORRUPT", message=str(exc), as_json=as_json)
    except OSError as exc:
        return _emit_error(
            command=command,
            code="MISSING_OR_LOCKED",
            message=str(exc),
            as_json=as_json,
        )

    return _emit_success(
        command=command,
        data=data,
        as_json=as_json,
        plain_message=plain_message,
    )


if __name__ == "__main__":
    raise SystemExit(main())
