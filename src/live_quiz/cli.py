"""Agent-facing and learner-facing ``learningctl`` CLI over private UDS IPC."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, NoReturn, cast

from pydantic import ValidationError

from live_quiz.ipc.client import send_request
from live_quiz.ipc.errors import IpcDomainError
from live_quiz.ipc.protocol import MAX_FRAME_BYTES
from live_quiz.schemas.base import UnsupportedSchemaVersionError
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
    audit_fingerprint,
    validate_pair,
    validate_questionnaire,
    validate_rubric,
)

MARKER_FILENAME = ".learning-workspace"
_SOCKET_ENV_VAR = "LIVE_QUIZ_SOCKET_PATH"


def _default_socket_path() -> Path:
    """Resolve the default lmsd AF_UNIX socket path."""
    env_value = os.environ.get(_SOCKET_ENV_VAR)
    if env_value and env_value.strip():
        return Path(env_value)
    return Path.home() / ".local" / "state" / "live-quiz" / "lmsd.sock"


def _format_interaction_summary(data: dict[str, Any]) -> str:
    """Format an InteractionSummary-shaped payload for plain-text output."""
    lines = [
        f"attempt_id: {data.get('attempt_id')}",
        f"assessment_id: {data.get('assessment_id')}",
        f"disposition: {data.get('disposition')}",
    ]
    sub_phase = data.get("sub_phase")
    if sub_phase is not None:
        lines.append(f"sub_phase: {sub_phase}")
    deferred_at = data.get("deferred_at")
    if deferred_at is not None:
        lines.append(f"deferred_at: {deferred_at}")
    abandoned_at = data.get("abandoned_at")
    if abandoned_at is not None:
        lines.append(f"abandoned_at: {abandoned_at}")
    reason = data.get("reason")
    if reason is not None:
        lines.append(f"reason: {reason}")
    return "\n".join(lines)


def _format_interaction_show(data: dict[str, Any]) -> str:
    """Format an InteractionDetail payload for plain-text output."""
    interaction_raw: Any = data.get("interaction")
    interaction = (
        cast(dict[str, Any], interaction_raw) if isinstance(interaction_raw, dict) else {}
    )
    lines = [_format_interaction_summary(interaction)]
    checkpoint_raw: Any = data.get("checkpoint")
    if isinstance(checkpoint_raw, dict):
        checkpoint = cast(dict[str, Any], checkpoint_raw)
        lines.append(f"checkpoint_stage: {checkpoint.get('stage')}")
        lines.append(f"checkpoint_summary: {checkpoint.get('summary')}")
        probes_raw: Any = checkpoint.get("open_probes")
        if isinstance(probes_raw, list) and probes_raw:
            probes = cast(list[Any], probes_raw)
            lines.append("open_probes: " + "; ".join(str(p) for p in probes))
    else:
        lines.append("checkpoint: none")
    evaluation_raw: Any = data.get("evaluation")
    lines.append("evaluation: present" if isinstance(evaluation_raw, dict) else "evaluation: none")
    return "\n".join(lines)


def _format_interaction_checkpoint(data: dict[str, Any]) -> str:
    """Format a DebriefCheckpoint payload for plain-text output."""
    lines = [
        f"attempt_id: {data.get('attempt_id')}",
        f"stage: {data.get('stage')}",
        f"summary: {data.get('summary')}",
        f"updated_at: {data.get('updated_at')}",
    ]
    probes_raw: Any = data.get("open_probes")
    if isinstance(probes_raw, list) and probes_raw:
        probes = cast(list[Any], probes_raw)
        lines.append("open_probes: " + "; ".join(str(p) for p in probes))
    return "\n".join(lines)


def _format_interaction_consolidate(data: dict[str, Any]) -> str:
    """Format a ConsolidationResult payload for plain-text output."""
    return "\n".join(
        [
            f"attempt_id: {data.get('attempt_id')}",
            f"assessment_id: {data.get('assessment_id')}",
            f"status: {data.get('status')}",
            f"consolidated_at: {data.get('consolidated_at')}",
        ]
    )


def _format_mastery(data: dict[str, Any]) -> str:
    """Format a mastery query payload for plain-text output."""
    scope = data.get("scope")
    workspace_id = data.get("workspace_id")
    header = f"scope: {scope}" + (f" ({workspace_id})" if workspace_id is not None else "")
    objectives_raw: Any = data.get("objectives")
    if not isinstance(objectives_raw, list) or not objectives_raw:
        return f"{header}\nNo consolidated mastery records."
    lines = [header]
    for item_raw in cast(list[Any], objectives_raw):
        if not isinstance(item_raw, dict):
            continue
        item = cast(dict[str, Any], item_raw)
        lines.append(
            f"- {item.get('objective_id')}: {item.get('objective_title')} "
            f"[latest={item.get('latest_attainment')}, "
            f"attempts={item.get('consolidated_attempt_count')}]"
        )
    return "\n".join(lines)


def _format_export(data: dict[str, Any]) -> str:
    """Format a rubric-free attempt export payload for plain-text output."""
    attempt_raw: Any = data.get("attempt")
    attempt = cast(dict[str, Any], attempt_raw) if isinstance(attempt_raw, dict) else {}
    responses_raw: Any = attempt.get("responses")
    response_count = len(cast(list[Any], responses_raw)) if isinstance(responses_raw, list) else 0
    evaluation_present = isinstance(data.get("evaluation"), dict)
    return "\n".join(
        [
            f"attempt_id: {attempt.get('attempt_id')}",
            f"assessment_id: {attempt.get('assessment_id')}",
            f"status: {attempt.get('status')}",
            f"responses: {response_count}",
            f"evaluation: {'included' if evaluation_present else 'omitted'}",
        ]
    )


_PLAIN_FORMATTERS: dict[str, Callable[[dict[str, Any]], str]] = {
    "interaction show": _format_interaction_show,
    "interaction defer": _format_interaction_summary,
    "interaction checkpoint": _format_interaction_checkpoint,
    "interaction abandon": _format_interaction_summary,
    "interaction reopen": _format_interaction_summary,
    "interaction consolidate": _format_interaction_consolidate,
    "mastery": _format_mastery,
    "export": _format_export,
}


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
        formatter = _PLAIN_FORMATTERS.get(command)
        print(formatter(data) if formatter is not None else json.dumps(data, indent=2))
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


def _reject_json_constant(token: str) -> NoReturn:
    """Reject non-standard JSON constants (NaN, Infinity, -Infinity)."""
    raise ValueError(f"Non-standard JSON constant {token!r} is not allowed")


def _load_json_stdin(*, label: str) -> Any:
    """Read bounded UTF-8 strict JSON from stdin, raising IpcDomainError on failure."""
    buf = getattr(sys.stdin, "buffer", None)
    if buf is not None:
        try:
            raw_bytes: bytes = buf.read(MAX_FRAME_BYTES + 1)
        except OSError as exc:
            raise IpcDomainError(
                "VALIDATION_ERROR",
                f"Failed to read {label} from stdin: {exc}",
            ) from exc
        if len(raw_bytes) > MAX_FRAME_BYTES:
            raise IpcDomainError(
                "VALIDATION_ERROR",
                f"{label} stdin exceeds maximum size of {MAX_FRAME_BYTES} bytes",
            )
        try:
            raw_text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise IpcDomainError(
                "VALIDATION_ERROR",
                f"Failed to decode {label} from stdin as UTF-8: {exc}",
            ) from exc
    else:
        try:
            raw_text = sys.stdin.read(MAX_FRAME_BYTES + 1)
        except (OSError, UnicodeDecodeError) as exc:
            raise IpcDomainError(
                "VALIDATION_ERROR",
                f"Failed to read {label} from stdin: {exc}",
            ) from exc
        if len(raw_text.encode("utf-8")) > MAX_FRAME_BYTES:
            raise IpcDomainError(
                "VALIDATION_ERROR",
                f"{label} stdin exceeds maximum size of {MAX_FRAME_BYTES} bytes",
            )
    try:
        return json.loads(raw_text, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError) as exc:
        raise IpcDomainError(
            "VALIDATION_ERROR",
            f"Invalid JSON in {label} stdin: {exc}",
        ) from exc


def _load_json_file(
    path: Path,
    *,
    label: str,
    error_code: CliErrorCode = "VALIDATION_ERROR",
) -> Any:
    """Read bounded UTF-8 strict JSON from a file, raising IpcDomainError on failure."""
    try:
        with path.open("rb") as handle:
            raw_bytes = handle.read(MAX_FRAME_BYTES + 1)
    except OSError as exc:
        raise IpcDomainError(error_code, f"Failed to read {label} '{path}': {exc}") from exc
    if len(raw_bytes) > MAX_FRAME_BYTES:
        raise IpcDomainError(
            error_code,
            f"{label} '{path}' exceeds maximum size of {MAX_FRAME_BYTES} bytes",
        )
    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise IpcDomainError(
            error_code,
            f"Failed to decode {label} '{path}' as UTF-8: {exc}",
        ) from exc
    try:
        return json.loads(raw_text, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError) as exc:
        raise IpcDomainError(error_code, f"Invalid JSON in {label} '{path}': {exc}") from exc


def _find_workspace_marker(start_dir: Path) -> Path | None:
    """Walk start_dir and its ancestors for .learning-workspace (never falls back to .git)."""
    try:
        current = start_dir.resolve()
    except OSError as exc:
        raise IpcDomainError(
            "UNREGISTERED_WORKSPACE_MARKER",
            f"Cannot inspect workspace marker '{start_dir}': {exc}",
        ) from exc
    for directory in (current, *current.parents):
        candidate = directory / MARKER_FILENAME
        try:
            os.lstat(candidate)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise IpcDomainError(
                "UNREGISTERED_WORKSPACE_MARKER",
                f"Cannot inspect workspace marker '{candidate}': {exc}",
            ) from exc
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
        try:
            rubric = validate_rubric(raw_r)
        except UnsupportedSchemaVersionError as exc:
            raise IpcDomainError("UNSUPPORTED_SCHEMA_VERSION", str(exc)) from exc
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
    marker_existed = os.path.lexists(marker_path)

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


def _handle_session_start(args: argparse.Namespace, socket_path: Path) -> dict[str, Any]:
    """Start a new quiz session attempt for an assessment in the active workspace."""
    workspace_id = _require_workspace_id(Path.cwd())
    return send_request(
        socket_path,
        "session.start",
        {
            "workspace_id": workspace_id,
            "assessment_id": args.assessment_id,
        },
    )


def _handle_session_resume(args: argparse.Namespace, socket_path: Path) -> dict[str, Any]:
    """Resume a paused quiz session attempt."""
    return send_request(
        socket_path,
        "session.resume",
        {"attempt_id": args.attempt_id},
    )


def _handle_session_pause(args: argparse.Namespace, socket_path: Path) -> dict[str, Any]:
    """Pause the active quiz session attempt."""
    return send_request(
        socket_path,
        "session.pause",
        {"attempt_id": args.attempt_id},
    )


def _handle_session_close_early(args: argparse.Namespace, socket_path: Path) -> dict[str, Any]:
    """Close an active or paused quiz session attempt early."""
    return send_request(
        socket_path,
        "session.close_early",
        {"attempt_id": args.attempt_id},
    )


def _handle_evaluate_fetch(args: argparse.Namespace, socket_path: Path) -> dict[str, Any]:
    """Fetch the rubric and attempt payload for a terminal attempt."""
    return send_request(
        socket_path,
        "evaluate.fetch",
        {"attempt_id": args.attempt_id},
    )


def _handle_evaluate_submit(args: argparse.Namespace, socket_path: Path) -> dict[str, Any]:
    """Submit an evaluation JSON payload from a file path or stdin ('-')."""
    if args.evaluation == "-":
        payload = _load_json_stdin(label="evaluation")
    else:
        payload = _load_json_file(Path(args.evaluation), label="evaluation")

    return send_request(
        socket_path,
        "evaluate.submit",
        {
            "attempt_id": args.attempt_id,
            "evaluation": payload,
        },
    )


def _handle_interaction_show(args: argparse.Namespace, socket_path: Path) -> dict[str, Any]:
    """Fetch the read-only debrief detail for an attempt's post-attempt interaction."""
    return send_request(
        socket_path,
        "interaction.show",
        {"attempt_id": args.attempt_id},
    )


def _handle_interaction_defer(args: argparse.Namespace, socket_path: Path) -> dict[str, Any]:
    """Mark an OPEN post-attempt interaction as deferred without changing disposition."""
    return send_request(
        socket_path,
        "interaction.defer",
        {"attempt_id": args.attempt_id},
    )


def _handle_interaction_checkpoint(args: argparse.Namespace, socket_path: Path) -> dict[str, Any]:
    """Persist a structured debrief checkpoint for an OPEN post-attempt interaction."""
    return send_request(
        socket_path,
        "interaction.checkpoint",
        {
            "attempt_id": args.attempt_id,
            "stage": args.stage,
            "summary": args.summary,
            "open_probes": list(args.open_probes),
        },
    )


def _handle_interaction_abandon(args: argparse.Namespace, socket_path: Path) -> dict[str, Any]:
    """Transition an OPEN post-attempt interaction to reversible ABANDONED."""
    return send_request(
        socket_path,
        "interaction.abandon",
        {
            "attempt_id": args.attempt_id,
            "reason": args.reason,
        },
    )


def _handle_interaction_reopen(args: argparse.Namespace, socket_path: Path) -> dict[str, Any]:
    """Explicitly reopen an ABANDONED post-attempt interaction back to OPEN."""
    return send_request(
        socket_path,
        "interaction.reopen",
        {"attempt_id": args.attempt_id},
    )


def _handle_interaction_consolidate(args: argparse.Namespace, socket_path: Path) -> dict[str, Any]:
    """Atomically consolidate an evaluated OPEN interaction and optional observations JSON."""
    observations: dict[str, Any] | None = None
    if args.observations is not None:
        if args.observations == "-":
            raw_observations = _load_json_stdin(label="observations")
        else:
            raw_observations = _load_json_file(Path(args.observations), label="observations")
        if type(raw_observations) is not dict:
            raise IpcDomainError(
                "VALIDATION_ERROR",
                "Parameter 'observations' must be a JSON object",
            )
        observations = cast(dict[str, Any], raw_observations)

    return send_request(
        socket_path,
        "interaction.consolidate",
        {
            "attempt_id": args.attempt_id,
            "observations": observations,
        },
    )


def _handle_mastery(args: argparse.Namespace, socket_path: Path) -> dict[str, Any]:
    """Query canonical mastery strictly from CONSOLIDATED records."""
    if args.all:
        scope = "all"
        workspace_id: str | None = None
    else:
        scope = "workspace"
        workspace_id = _require_workspace_id(Path.cwd())
    return send_request(
        socket_path,
        "mastery.query",
        {
            "scope": scope,
            "workspace_id": workspace_id,
            "objective_id": args.objective_id,
        },
    )


def _handle_export(args: argparse.Namespace, socket_path: Path) -> dict[str, Any]:
    """Export a rubric-free terminal attempt bundle (with optional evaluation)."""
    return send_request(
        socket_path,
        "export.attempt",
        {
            "attempt_id": args.attempt_id,
            "include_evaluation": bool(args.include_evaluation),
        },
    )


_Handler = Callable[[argparse.Namespace, Path], dict[str, Any]]


class _CliArgumentError(Exception):
    """Internal error raised by _JsonAwareArgumentParser instead of exiting directly."""

    def __init__(self, message: str, *, prog: str, usage: str) -> None:
        super().__init__(message)
        self.message = message
        self.prog = prog
        self.usage = usage


class _JsonAwareArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that raises _CliArgumentError so main() can emit JSON error envelopes."""

    def error(self, message: str) -> NoReturn:
        raise _CliArgumentError(message, prog=self.prog, usage=self.format_usage())


def _wants_json_output(argv: Sequence[str]) -> bool:
    """Return True if --json appears in argv before an end-of-options '--' marker."""
    for token in argv:
        if token == "--":
            return False
        if token == "--json":
            return True
    return False


def _infer_command_name(argv: Sequence[str]) -> str:
    """Infer the command name best-effort from raw argv for argparse error envelopes."""
    positionals: list[str] = []
    skip_next = False
    for token in argv:
        if skip_next:
            skip_next = False
            continue
        if token == "--":
            break
        if token == "--socket-path":
            skip_next = True
            continue
        if token.startswith("-"):
            continue
        positionals.append(token)
        if len(positionals) >= 2:
            break
    if not positionals:
        return "cli"
    first = positionals[0]
    if first in {"init", "status", "validate", "observe", "mastery", "export"}:
        return first
    if (
        first == "catalog"
        and len(positionals) >= 2
        and positionals[1] in {"search", "add-competency", "add-objective"}
    ):
        return f"catalog {positionals[1]}"
    if (
        first == "assessment"
        and len(positionals) >= 2
        and positionals[1] in {"register", "list"}
    ):
        return f"assessment {positionals[1]}"
    if (
        first == "session"
        and len(positionals) >= 2
        and positionals[1] in {"start", "resume", "pause", "close-early"}
    ):
        return f"session {positionals[1]}"
    if (
        first == "evaluate"
        and len(positionals) >= 2
        and positionals[1] in {"fetch", "submit"}
    ):
        return f"evaluate {positionals[1]}"
    if (
        first == "interaction"
        and len(positionals) >= 2
        and positionals[1]
        in {"show", "defer", "checkpoint", "abandon", "reopen", "consolidate"}
    ):
        return f"interaction {positionals[1]}"
    if first in {"catalog", "assessment", "session", "evaluate", "interaction"}:
        return first
    return "cli"


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser for ``learningctl`` with global options in any position."""
    # Why: default=argparse.SUPPRESS prevents a subparser's default from clobbering
    # --json or --socket-path supplied before the subcommand name.
    common = _JsonAwareArgumentParser(add_help=False)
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

    parser = _JsonAwareArgumentParser(
        prog="learningctl",
        description="CLI client for the unified local LMS daemon (lmsd).",
        parents=[common],
    )
    subparsers = parser.add_subparsers(
        dest="command_group",
        parser_class=_JsonAwareArgumentParser,
    )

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
    catalog_sub = catalog_parser.add_subparsers(
        dest="catalog_command",
        required=True,
        parser_class=_JsonAwareArgumentParser,
    )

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
    assessment_sub = assessment_parser.add_subparsers(
        dest="assessment_command",
        required=True,
        parser_class=_JsonAwareArgumentParser,
    )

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

    session_parser = subparsers.add_parser(
        "session",
        parents=[common],
        help="Start, resume, pause, and close quiz sessions.",
    )
    session_sub = session_parser.add_subparsers(
        dest="session_command",
        required=True,
        parser_class=_JsonAwareArgumentParser,
    )

    session_start_parser = session_sub.add_parser(
        "start",
        parents=[common],
        help="Start an ACTIVE quiz attempt for an assessment.",
    )
    session_start_parser.add_argument(
        "--assessment-id",
        required=True,
        help="Target assessment ID.",
    )
    session_start_parser.set_defaults(
        command_name="session start",
        handler=_handle_session_start,
    )

    session_resume_parser = session_sub.add_parser(
        "resume",
        parents=[common],
        help="Resume a PAUSED quiz attempt.",
    )
    session_resume_parser.add_argument(
        "--attempt-id",
        required=True,
        help="Target attempt ID.",
    )
    session_resume_parser.set_defaults(
        command_name="session resume",
        handler=_handle_session_resume,
    )

    session_pause_parser = session_sub.add_parser(
        "pause",
        parents=[common],
        help="Pause the ACTIVE quiz attempt.",
    )
    session_pause_parser.add_argument(
        "--attempt-id",
        required=True,
        help="Target attempt ID.",
    )
    session_pause_parser.set_defaults(
        command_name="session pause",
        handler=_handle_session_pause,
    )

    session_close_early_parser = session_sub.add_parser(
        "close-early",
        parents=[common],
        help="Close an ACTIVE or PAUSED quiz attempt early.",
    )
    session_close_early_parser.add_argument(
        "--attempt-id",
        required=True,
        help="Target attempt ID.",
    )
    session_close_early_parser.set_defaults(
        command_name="session close-early",
        handler=_handle_session_close_early,
    )

    evaluate_parser = subparsers.add_parser(
        "evaluate",
        parents=[common],
        help="Fetch evaluation inputs and submit evaluations.",
    )
    evaluate_sub = evaluate_parser.add_subparsers(
        dest="evaluate_command",
        required=True,
        parser_class=_JsonAwareArgumentParser,
    )

    evaluate_fetch_parser = evaluate_sub.add_parser(
        "fetch",
        parents=[common],
        help="Fetch rubric and attempt payload for a terminal attempt.",
    )
    evaluate_fetch_parser.add_argument(
        "--attempt-id",
        required=True,
        help="Target attempt ID.",
    )
    evaluate_fetch_parser.set_defaults(
        command_name="evaluate fetch",
        handler=_handle_evaluate_fetch,
    )

    evaluate_submit_parser = evaluate_sub.add_parser(
        "submit",
        parents=[common],
        help="Submit an evaluation JSON payload.",
    )
    evaluate_submit_parser.add_argument(
        "--attempt-id",
        required=True,
        help="Target attempt ID.",
    )
    evaluate_submit_parser.add_argument(
        "--evaluation",
        required=True,
        help="Path to evaluation JSON file, or '-' to read from stdin.",
    )
    evaluate_submit_parser.set_defaults(
        command_name="evaluate submit",
        handler=_handle_evaluate_submit,
    )

    interaction_parser = subparsers.add_parser(
        "interaction",
        parents=[common],
        help="Manage post-attempt interaction lifecycle and debrief.",
    )
    interaction_sub = interaction_parser.add_subparsers(
        dest="interaction_command",
        required=True,
        parser_class=_JsonAwareArgumentParser,
    )

    interaction_show_parser = interaction_sub.add_parser(
        "show",
        parents=[common],
        help="Show read-only debrief detail for an attempt interaction.",
    )
    interaction_show_parser.add_argument(
        "--attempt-id",
        required=True,
        help="Target attempt ID.",
    )
    interaction_show_parser.set_defaults(
        command_name="interaction show",
        handler=_handle_interaction_show,
    )

    interaction_defer_parser = interaction_sub.add_parser(
        "defer",
        parents=[common],
        help="Defer an OPEN interaction without changing disposition.",
    )
    interaction_defer_parser.add_argument(
        "--attempt-id",
        required=True,
        help="Target attempt ID.",
    )
    interaction_defer_parser.set_defaults(
        command_name="interaction defer",
        handler=_handle_interaction_defer,
    )

    interaction_checkpoint_parser = interaction_sub.add_parser(
        "checkpoint",
        parents=[common],
        help="Persist a structured debrief checkpoint for an OPEN interaction.",
    )
    interaction_checkpoint_parser.add_argument(
        "--attempt-id",
        required=True,
        help="Target attempt ID.",
    )
    interaction_checkpoint_parser.add_argument(
        "--stage",
        required=True,
        choices=("OVERVIEW", "REFLECTION", "CONSOLIDATION"),
        help="Debrief checkpoint stage.",
    )
    interaction_checkpoint_parser.add_argument(
        "--summary",
        required=True,
        help="Structured debrief summary.",
    )
    interaction_checkpoint_parser.add_argument(
        "--open-probe",
        dest="open_probes",
        action="append",
        default=[],
        help="Open debrief probe text (repeatable).",
    )
    interaction_checkpoint_parser.set_defaults(
        command_name="interaction checkpoint",
        handler=_handle_interaction_checkpoint,
    )

    interaction_abandon_parser = interaction_sub.add_parser(
        "abandon",
        parents=[common],
        help="Transition an OPEN interaction to reversible ABANDONED.",
    )
    interaction_abandon_parser.add_argument(
        "--attempt-id",
        required=True,
        help="Target attempt ID.",
    )
    interaction_abandon_parser.add_argument(
        "--reason",
        default=None,
        help="Optional reason for abandoning the interaction.",
    )
    interaction_abandon_parser.set_defaults(
        command_name="interaction abandon",
        handler=_handle_interaction_abandon,
    )

    interaction_reopen_parser = interaction_sub.add_parser(
        "reopen",
        parents=[common],
        help="Reopen an ABANDONED interaction back to OPEN.",
    )
    interaction_reopen_parser.add_argument(
        "--attempt-id",
        required=True,
        help="Target attempt ID.",
    )
    interaction_reopen_parser.set_defaults(
        command_name="interaction reopen",
        handler=_handle_interaction_reopen,
    )

    interaction_consolidate_parser = interaction_sub.add_parser(
        "consolidate",
        parents=[common],
        help="Atomically consolidate an evaluated OPEN interaction.",
    )
    interaction_consolidate_parser.add_argument(
        "--attempt-id",
        required=True,
        help="Target attempt ID.",
    )
    interaction_consolidate_parser.add_argument(
        "--observations",
        default=None,
        help="Optional path to observations JSON file, or '-' to read from stdin.",
    )
    interaction_consolidate_parser.set_defaults(
        command_name="interaction consolidate",
        handler=_handle_interaction_consolidate,
    )

    mastery_parser = subparsers.add_parser(
        "mastery",
        parents=[common],
        help="Query canonical mastery from CONSOLIDATED records.",
    )
    mastery_parser.add_argument(
        "--objective-id",
        default=None,
        help="Optional target learning objective ID.",
    )
    mastery_parser.add_argument(
        "--all",
        action="store_true",
        help="Query mastery across all workspaces (works outside a workspace).",
    )
    mastery_parser.set_defaults(
        command_name="mastery",
        handler=_handle_mastery,
    )

    export_parser = subparsers.add_parser(
        "export",
        parents=[common],
        help="Export a read-only, rubric-free terminal attempt bundle.",
    )
    export_parser.add_argument(
        "--attempt-id",
        required=True,
        help="Target attempt ID.",
    )
    export_parser.add_argument(
        "--include-evaluation",
        action="store_true",
        help="Include persisted evaluation in the export bundle.",
    )
    export_parser.set_defaults(
        command_name="export",
        handler=_handle_export,
    )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Entrypoint for ``learningctl``."""
    argv_list = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    try:
        args = parser.parse_args(argv_list)
    except _CliArgumentError as exc:
        if _wants_json_output(argv_list):
            return _emit_error(
                _infer_command_name(argv_list),
                "VALIDATION_ERROR",
                exc.message,
                as_json=True,
            )
        print(exc.usage, end="", file=sys.stderr)
        print(f"{exc.prog}: error: {exc.message}", file=sys.stderr)
        return 2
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
