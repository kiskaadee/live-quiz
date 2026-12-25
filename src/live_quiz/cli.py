"""Agent-facing and learner-facing ``learningctl`` CLI over private UDS IPC."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, cast

from pydantic import ValidationError

from live_quiz.ipc.client import send_request
from live_quiz.ipc.errors import IpcDomainError
from live_quiz.schemas.base import SUPPORTED_SCHEMA_VERSION, UnsupportedSchemaVersionError
from live_quiz.schemas.cli_contracts import (
    CLI_SCHEMA_VERSION,
    CliError,
    CliErrorCode,
    CliErrorEnvelope,
    CliSuccessEnvelope,
    WorkspaceMarker,
    exit_code_for_error,
    validate_workspace_marker,
)
from live_quiz.schemas.contracts import (
    Rubric,
    audit_fingerprint,
    validate_pair,
    validate_questionnaire,
)

MARKER_FILENAME = ".learning-workspace"
_SOCKET_ENV_VAR = "LIVE_QUIZ_SOCKET_PATH"


def _default_socket_path() -> Path:
    """Resolve the default lmsd AF_UNIX socket path."""
    env_value = os.environ.get(_SOCKET_ENV_VAR)
    if env_value and env_value.strip():
        return Path(env_value)
    return Path.home() / ".local" / "state" / "live-quiz" / "lmsd.sock"


def _emit_success(command: str, data: dict[str, Any], *, as_json: bool) -> int:
    """Write a success result to stdout and return exit code 0."""
    if as_json:
        envelope = CliSuccessEnvelope(
            cli_schema_version=CLI_SCHEMA_VERSION,
            ok=True,
            command=command,
            data=data,
        )
        print(envelope.model_dump_json())
    else:
        print(json.dumps(data, indent=2))
    return 0


def _emit_error(
    command: str,
    code: CliErrorCode,
    message: str,
    *,
    as_json: bool,
    details: dict[str, Any] | None = None,
) -> int:
    """Write a structured error envelope (JSON) or stderr line and return its exit code."""
    if as_json:
        envelope = CliErrorEnvelope(
            cli_schema_version=CLI_SCHEMA_VERSION,
            ok=False,
            command=command,
            error=CliError(code=code, message=message, details=details),
        )
        print(envelope.model_dump_json())
    else:
        print(f"learningctl: {code}: {message}", file=sys.stderr)
    return exit_code_for_error(code)


def _load_json_file(
    path: Path,
    *,
    label: str,
    error_code: CliErrorCode = "VALIDATION_ERROR",
) -> Any:
    """Read and parse a UTF-8 JSON file, raising IpcDomainError on I/O or decode failure."""
    try:
        raw_text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise IpcDomainError(error_code, f"Failed to read {label} '{path}': {exc}") from exc
    try:
        return json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise IpcDomainError(error_code, f"Invalid JSON in {label} '{path}': {exc}") from exc


def _find_workspace_marker(start_dir: Path) -> Path | None:
    """Walk start_dir and its ancestors for .learning-workspace (never falls back to .git)."""
    current = start_dir.resolve()
    for directory in (current, *current.parents):
        candidate = directory / MARKER_FILENAME
        if candidate.is_file():
            return candidate
    return None


def _load_workspace_marker(marker_path: Path) -> WorkspaceMarker:
    """Parse and strictly validate a .learning-workspace marker file."""
    raw = _load_json_file(
        marker_path,
        label=MARKER_FILENAME,
        error_code="UNREGISTERED_WORKSPACE_MARKER",
    )
    try:
        return validate_workspace_marker(raw)
    except UnsupportedSchemaVersionError as exc:
        raise IpcDomainError("UNSUPPORTED_SCHEMA_VERSION", str(exc)) from exc
    except ValidationError as exc:
        raise IpcDomainError(
            "UNREGISTERED_WORKSPACE_MARKER",
            f"Malformed {MARKER_FILENAME} at '{marker_path}': {exc}",
        ) from exc


def _require_workspace_id(start_dir: Path) -> str:
    """Return the workspace_id from the nearest-ancestor .learning-workspace or fail closed."""
    marker_path = _find_workspace_marker(start_dir)
    if marker_path is None:
        raise IpcDomainError(
            "WORKSPACE_NOT_FOUND",
            f"No {MARKER_FILENAME} found in '{start_dir}' or any parent directory.",
        )
    return _load_workspace_marker(marker_path).workspace_id


def _write_workspace_marker_atomic(marker_path: Path, marker: WorkspaceMarker) -> None:
    """Atomically write .learning-workspace via temp file + fsync + os.replace."""
    payload = marker.model_dump_json(indent=2) + "\n"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=marker_path.parent,
            prefix=f"{MARKER_FILENAME}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, marker_path)
    except BaseException:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


def _handle_validate(args: argparse.Namespace, _socket_path: Path) -> dict[str, Any]:
    """Run offline strict validation on questionnaire (and optional rubric) with zero IPC."""
    raw_q = _load_json_file(args.questionnaire, label="questionnaire")
    try:
        questionnaire = validate_questionnaire(raw_q)
    except UnsupportedSchemaVersionError as exc:
        raise IpcDomainError("UNSUPPORTED_SCHEMA_VERSION", str(exc)) from exc
    except ValidationError as exc:
        raise IpcDomainError("VALIDATION_ERROR", str(exc)) from exc

    rubric_validated = False
    if args.rubric is not None:
        raw_r = _load_json_file(args.rubric, label="rubric")
        if isinstance(raw_r, Mapping):
            rubric_mapping = cast(Mapping[str, Any], raw_r)
            version: Any = rubric_mapping.get("schema_version")
            if type(version) is not int or version != SUPPORTED_SCHEMA_VERSION:
                raise IpcDomainError(
                    "UNSUPPORTED_SCHEMA_VERSION",
                    f"UNSUPPORTED_SCHEMA_VERSION: expected {SUPPORTED_SCHEMA_VERSION}, "
                    f"got {version!r}",
                )
        try:
            rubric = Rubric.model_validate(raw_r)
        except ValidationError as exc:
            raise IpcDomainError("VALIDATION_ERROR", str(exc)) from exc
        try:
            validate_pair(questionnaire, rubric)
        except ValueError as exc:
            raise IpcDomainError("VALIDATION_ERROR", str(exc)) from exc
        rubric_validated = True

    return {
        "valid": True,
        "schema_version": questionnaire.schema_version,
        "audit_fingerprint": audit_fingerprint(questionnaire),
        "rubric_validated": rubric_validated,
    }


def _handle_init(args: argparse.Namespace, socket_path: Path) -> dict[str, Any]:
    """Register the current directory as a workspace and write .learning-workspace if absent."""
    cwd = Path.cwd().resolve()
    marker_path = cwd / MARKER_FILENAME
    existing_workspace_id: str | None = None
    marker_existed = marker_path.exists()

    if marker_existed:
        existing_workspace_id = _load_workspace_marker(marker_path).workspace_id

    data = send_request(
        socket_path,
        "workspace.init",
        {
            "root_path": str(cwd),
            "name": args.name,
            "existing_workspace_id": existing_workspace_id,
        },
    )

    if not marker_existed:
        marker = WorkspaceMarker(
            schema_version=1,
            workspace_id=str(data["workspace_id"]),
            name=data.get("name"),
            created_at=data.get("created_at"),
        )
        _write_workspace_marker_atomic(marker_path, marker)

    return data


def _handle_status(args: argparse.Namespace, socket_path: Path) -> dict[str, Any]:
    """Fetch a read-only workspace-scoped or global status snapshot from lmsd."""
    workspace_id = None if args.all else _require_workspace_id(Path.cwd())
    return send_request(
        socket_path,
        "status",
        {
            "all": bool(args.all),
            "include_abandoned": bool(args.include_abandoned),
            "workspace_id": workspace_id,
        },
    )


def _handle_catalog_search(args: argparse.Namespace, socket_path: Path) -> dict[str, Any]:
    """Search global competencies and learning objectives."""
    return send_request(socket_path, "catalog.search", {"query": args.query or ""})


def _handle_catalog_add_competency(args: argparse.Namespace, socket_path: Path) -> dict[str, Any]:
    """Add a canonical competency to the global catalog."""
    return send_request(
        socket_path,
        "catalog.add_competency",
        {"title": args.title, "description": args.description},
    )


def _handle_catalog_add_objective(args: argparse.Namespace, socket_path: Path) -> dict[str, Any]:
    """Add a canonical learning objective with optional competency links."""
    return send_request(
        socket_path,
        "catalog.add_objective",
        {
            "title": args.title,
            "evidence": args.evidence,
            "competency_ids": list(args.competency_ids),
        },
    )


def _handle_observe(args: argparse.Namespace, socket_path: Path) -> dict[str, Any]:
    """Record a contextual learning observation for the active workspace."""
    workspace_id = _require_workspace_id(Path.cwd())
    return send_request(
        socket_path,
        "observe",
        {
            "workspace_id": workspace_id,
            "objective_id": args.objective_id,
            "kind": args.kind,
            "note": args.note,
        },
    )


def _handle_assessment_register(args: argparse.Namespace, socket_path: Path) -> dict[str, Any]:
    """Register a questionnaire/rubric pair atomically in lmsd."""
    workspace_id = _require_workspace_id(Path.cwd())
    raw_q = _load_json_file(args.questionnaire, label="questionnaire")
    raw_r = _load_json_file(args.rubric, label="rubric")
    return send_request(
        socket_path,
        "assessment.register",
        {
            "workspace_id": workspace_id,
            "questionnaire": raw_q,
            "rubric": raw_r,
        },
    )


def _handle_assessment_list(args: argparse.Namespace, socket_path: Path) -> dict[str, Any]:
    """List AVAILABLE assessments (workspace-scoped by default, or global with --all)."""
    workspace_id = None if args.all else _require_workspace_id(Path.cwd())
    return send_request(
        socket_path,
        "assessment.list",
        {"all": bool(args.all), "workspace_id": workspace_id},
    )


_Handler = Callable[[argparse.Namespace, Path], dict[str, Any]]


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser for ``learningctl`` with global options in any position."""
    # Why: default=argparse.SUPPRESS prevents a subparser's default from clobbering
    # --json or --socket-path supplied before the subcommand name.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit a strict JSON envelope on stdout.",
    )
    common.add_argument(
        "--socket-path",
        dest="socket_path",
        type=Path,
        default=argparse.SUPPRESS,
        help=f"Override the lmsd AF_UNIX socket path (env: {_SOCKET_ENV_VAR}).",
    )

    parser = argparse.ArgumentParser(
        prog="learningctl",
        description="CLI client for the unified local LMS daemon (lmsd).",
        parents=[common],
    )
    subparsers = parser.add_subparsers(dest="command_group")

    init_parser = subparsers.add_parser(
        "init",
        parents=[common],
        help="Register the current directory as a workspace.",
    )
    init_parser.add_argument("--name", default=None, help="Optional workspace label.")
    init_parser.set_defaults(command_name="init", handler=_handle_init)

    status_parser = subparsers.add_parser(
        "status",
        parents=[common],
        help="Show read-only LMS status.",
    )
    status_parser.add_argument(
        "--all",
        action="store_true",
        help="Scope status across all workspaces (works outside a workspace).",
    )
    status_parser.add_argument(
        "--include-abandoned",
        action="store_true",
        help="Include ABANDONED post-attempt interactions.",
    )
    status_parser.set_defaults(command_name="status", handler=_handle_status)

    validate_parser = subparsers.add_parser(
        "validate",
        parents=[common],
        help="Validate questionnaire (and optional rubric) JSON offline.",
    )
    validate_parser.add_argument(
        "--questionnaire",
        type=Path,
        required=True,
        help="Path to questionnaire JSON file.",
    )
    validate_parser.add_argument(
        "--rubric",
        type=Path,
        default=None,
        help="Optional path to rubric JSON file for pair validation.",
    )
    validate_parser.set_defaults(command_name="validate", handler=_handle_validate)

    catalog_parser = subparsers.add_parser(
        "catalog",
        parents=[common],
        help="Manage the global curriculum catalog.",
    )
    catalog_sub = catalog_parser.add_subparsers(dest="catalog_command", required=True)

    search_parser = catalog_sub.add_parser(
        "search",
        parents=[common],
        help="Search global competencies and learning objectives.",
    )
    search_parser.add_argument("--query", default="", help="Optional search text.")
    search_parser.set_defaults(command_name="catalog search", handler=_handle_catalog_search)

    add_comp_parser = catalog_sub.add_parser(
        "add-competency",
        parents=[common],
        help="Add a canonical competency to the global catalog.",
    )
    add_comp_parser.add_argument("--title", required=True, help="Competency title.")
    add_comp_parser.add_argument("--description", default="", help="Competency description.")
    add_comp_parser.set_defaults(
        command_name="catalog add-competency",
        handler=_handle_catalog_add_competency,
    )

    add_obj_parser = catalog_sub.add_parser(
        "add-objective",
        parents=[common],
        help="Add a canonical learning objective to the global catalog.",
    )
    add_obj_parser.add_argument("--title", required=True, help="Learning objective title.")
    add_obj_parser.add_argument(
        "--evidence",
        required=True,
        help="Observable evidence criterion for attainment.",
    )
    add_obj_parser.add_argument(
        "--competency-id",
        dest="competency_ids",
        action="append",
        default=[],
        help="Competency ID to link (repeatable).",
    )
    add_obj_parser.set_defaults(
        command_name="catalog add-objective",
        handler=_handle_catalog_add_objective,
    )

    observe_parser = subparsers.add_parser(
        "observe",
        parents=[common],
        help="Record a contextual learning observation.",
    )
    observe_parser.add_argument("--objective-id", required=True, help="Target objective ID.")
    observe_parser.add_argument(
        "--kind",
        required=True,
        choices=("INTRODUCED", "EXPLORED", "PRACTICED"),
        help="Observation kind.",
    )
    observe_parser.add_argument("--note", default=None, help="Optional contextual note.")
    observe_parser.set_defaults(command_name="observe", handler=_handle_observe)

    assessment_parser = subparsers.add_parser(
        "assessment",
        parents=[common],
        help="Register and list immutable assessments.",
    )
    assessment_sub = assessment_parser.add_subparsers(dest="assessment_command", required=True)

    register_parser = assessment_sub.add_parser(
        "register",
        parents=[common],
        help="Atomically register a questionnaire and rubric pair.",
    )
    register_parser.add_argument(
        "--questionnaire",
        type=Path,
        required=True,
        help="Path to questionnaire JSON file.",
    )
    register_parser.add_argument(
        "--rubric",
        type=Path,
        required=True,
        help="Path to rubric JSON file.",
    )
    register_parser.set_defaults(
        command_name="assessment register",
        handler=_handle_assessment_register,
    )

    list_parser = assessment_sub.add_parser(
        "list",
        parents=[common],
        help="List AVAILABLE assessments.",
    )
    list_parser.add_argument(
        "--all",
        action="store_true",
        help="List assessments across all workspaces.",
    )
    list_parser.set_defaults(command_name="assessment list", handler=_handle_assessment_list)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Entrypoint for ``learningctl``."""
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2

    handler: _Handler | None = getattr(args, "handler", None)
    if handler is None:
        parser.print_help()
        return 0

    command_name: str = getattr(args, "command_name", "learningctl")
    as_json: bool = bool(getattr(args, "json_output", False))
    socket_path: Path = getattr(args, "socket_path", None) or _default_socket_path()

    try:
        data = handler(args, socket_path)
    except IpcDomainError as exc:
        return _emit_error(
            command_name,
            exc.code,
            exc.message,
            as_json=as_json,
            details=exc.details,
        )

    return _emit_success(command_name, data, as_json=as_json)
