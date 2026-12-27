"""Tests for live_quiz.cli (learningctl offline validate, workspace, live IPC flow)."""

from __future__ import annotations

import asyncio
import io
import json
import os
import sqlite3
import threading
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast

import pytest

from live_quiz import cli
from live_quiz.daemon import DaemonConfig, LmsdDaemon
from live_quiz.ipc.protocol import MAX_FRAME_BYTES
from live_quiz.schemas.cli_contracts import (
    CLI_SCHEMA_VERSION,
    CliErrorEnvelope,
    CliSuccessEnvelope,
    ConsolidationResult,
    DebriefCheckpoint,
    InteractionDetail,
    InteractionSummary,
)
from live_quiz.schemas.contracts import (
    Attempt,
    Evaluation,
    audit_fingerprint,
    validate_questionnaire,
)
from live_quiz.store.admin import provision_db


def _make_questionnaire(
    objective_ids: list[str],
    *,
    title: str = "HTTP Quiz",
    schema_version: int = 1,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema_version": schema_version,
        "title": title,
        "objectives": objective_ids,
        "timing": {"mode": "timed", "time_limit_seconds": 600},
        "questions": [
            {
                "id": "q1",
                "type": "select",
                "prompt": "Which status means Not Modified?",
                "objectives": [objective_ids[0]],
                "selection_mode": "single",
                "options": [
                    {"id": "a", "label": "304"},
                    {"id": "b", "label": "200"},
                ],
            }
        ],
    }
    if extra:
        payload.update(extra)
    return payload


def _make_rubric(objective_id: str, *, question_id: str = "q1") -> dict[str, Any]:
    return {
        "schema_version": 1,
        "criteria": [
            {
                "criterion_id": "c1",
                "question_id": question_id,
                "objective_id": objective_id,
                "expected_answer": "a",
                "attainment_levels": {
                    "COMPLETE": "Selects 304.",
                    "PARTIAL": "N/A for single choice.",
                    "INSUFFICIENT": "Selects any other option.",
                },
                "failure_modes": ["CONCEPTUAL"],
                "misconception_signatures": ["Confuses 304 with 200"],
            }
        ],
    }


def _write_json(path: Path, payload: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def _parse_json_stdout(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    captured = capsys.readouterr()
    assert captured.out.strip(), f"Expected JSON on stdout, got empty (stderr={captured.err!r})"
    data = json.loads(captured.out)
    assert isinstance(data, dict)
    return cast(dict[str, Any], data)


@contextmanager
def _running_daemon(tmp_path: Path) -> Generator[Path]:
    """Start an LmsdDaemon in a background thread backed by a fresh temp DB and socket."""
    db_path = tmp_path / "lms.sqlite3"
    socket_path = tmp_path / "lmsd.sock"
    provision_db(db_path)

    ready = threading.Event()
    startup_error: list[BaseException] = []
    loop_holder: list[asyncio.AbstractEventLoop] = []
    stop_event_holder: list[asyncio.Event] = []

    def runner() -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        stop_event = asyncio.Event()
        loop_holder.append(loop)
        stop_event_holder.append(stop_event)
        daemon = LmsdDaemon(DaemonConfig(db_path=db_path, socket_path=socket_path))

        async def run() -> None:
            try:
                await daemon.start()
            except BaseException as exc:
                startup_error.append(exc)
                ready.set()
                return
            ready.set()
            try:
                await stop_event.wait()
            finally:
                await daemon.stop()

        try:
            loop.run_until_complete(run())
        finally:
            loop.close()

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    assert ready.wait(timeout=5.0), "LmsdDaemon failed to start within 5s"
    if startup_error:
        thread.join(timeout=2.0)
        raise startup_error[0]

    try:
        yield socket_path
    finally:
        loop_holder[0].call_soon_threadsafe(stop_event_holder[0].set)
        thread.join(timeout=5.0)
        assert not thread.is_alive(), "LmsdDaemon background thread did not shut down cleanly"


def test_validate_offline_succeeds_without_daemon(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    q_data = _make_questionnaire(["obj-1"])
    r_data = _make_rubric("obj-1")
    q_path = _write_json(tmp_path / "questionnaire.json", q_data)
    r_path = _write_json(tmp_path / "rubric.json", r_data)
    missing_socket = tmp_path / "does-not-exist.sock"

    exit_code = cli.main(
        [
            "--socket-path",
            str(missing_socket),
            "validate",
            "--questionnaire",
            str(q_path),
            "--rubric",
            str(r_path),
            "--json",
        ]
    )

    assert exit_code == 0
    envelope = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
    assert envelope.cli_schema_version == CLI_SCHEMA_VERSION
    assert envelope.ok is True
    assert envelope.command == "validate"
    assert envelope.data["valid"] is True
    assert envelope.data["schema_version"] == 1
    assert envelope.data["audit_fingerprint"] == audit_fingerprint(validate_questionnaire(q_data))
    assert not missing_socket.exists()


def test_validate_offline_rejects_unknown_extra_field(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    q_path = _write_json(
        tmp_path / "bad_extra.json",
        _make_questionnaire(["obj-1"], extra={"unexpected_field": True}),
    )

    exit_code = cli.main(["validate", "--questionnaire", str(q_path), "--json"])

    assert exit_code == 2
    envelope = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
    assert envelope.cli_schema_version == CLI_SCHEMA_VERSION
    assert envelope.ok is False
    assert envelope.error.code == "VALIDATION_ERROR"


def test_validate_offline_rejects_unsupported_schema_version(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    q_path = _write_json(
        tmp_path / "bad_version.json",
        _make_questionnaire(["obj-1"], schema_version=2),
    )

    exit_code = cli.main(["validate", "--questionnaire", str(q_path), "--json"])

    assert exit_code == 3
    envelope = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
    assert envelope.cli_schema_version == CLI_SCHEMA_VERSION
    assert envelope.ok is False
    assert envelope.error.code == "UNSUPPORTED_SCHEMA_VERSION"


def test_validate_offline_rejects_mismatched_questionnaire_rubric_pair(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    q_path = _write_json(tmp_path / "questionnaire.json", _make_questionnaire(["obj-1"]))
    r_path = _write_json(
        tmp_path / "mismatched_rubric.json",
        _make_rubric("obj-1", question_id="q-does-not-exist"),
    )

    exit_code = cli.main(
        [
            "validate",
            "--questionnaire",
            str(q_path),
            "--rubric",
            str(r_path),
            "--json",
        ]
    )

    assert exit_code == 2
    envelope = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
    assert envelope.cli_schema_version == CLI_SCHEMA_VERSION
    assert envelope.ok is False
    assert envelope.error.code == "VALIDATION_ERROR"


def test_git_only_directory_without_marker_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo_dir = tmp_path / "git-repo"
    (repo_dir / ".git").mkdir(parents=True)
    monkeypatch.chdir(repo_dir)
    socket_path = tmp_path / "lmsd.sock"

    exit_code = cli.main(["status", "--json", "--socket-path", str(socket_path)])

    assert exit_code == 9
    envelope = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
    assert envelope.cli_schema_version == CLI_SCHEMA_VERSION
    assert envelope.ok is False
    assert envelope.error.code == "WORKSPACE_NOT_FOUND"


def test_status_all_succeeds_outside_workspace_against_live_daemon(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    outside_dir = tmp_path / "no-workspace"
    outside_dir.mkdir()
    monkeypatch.chdir(outside_dir)

    with _running_daemon(tmp_path) as socket_path:
        exit_code = cli.main(
            ["--json", "--socket-path", str(socket_path), "status", "--all"]
        )

    assert exit_code == 0
    envelope = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
    assert envelope.cli_schema_version == CLI_SCHEMA_VERSION
    assert envelope.ok is True
    assert envelope.command == "status"
    assert envelope.data["scope"] == "all"
    assert envelope.data["workspace_id"] is None


def test_full_live_end_to_end_cli_flow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws_dir = tmp_path / "study-workspace"
    ws_dir.mkdir()
    marker_path = ws_dir / ".learning-workspace"
    monkeypatch.chdir(ws_dir)

    with _running_daemon(tmp_path) as socket_path:
        # 1. init creates .learning-workspace
        exit_code = cli.main(
            ["--socket-path", str(socket_path), "init", "--name", "study-net", "--json"]
        )
        assert exit_code == 0
        init_env = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        workspace_id = init_env.data["workspace_id"]
        assert isinstance(workspace_id, str) and workspace_id.startswith("ws-")
        assert marker_path.is_file()
        first_marker_bytes = marker_path.read_bytes()

        # 2. Second init is idempotent and preserves exact marker file bytes
        exit_code = cli.main(
            ["--socket-path", str(socket_path), "init", "--name", "study-net", "--json"]
        )
        assert exit_code == 0
        CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        assert marker_path.read_bytes() == first_marker_bytes

        # 3. catalog add-competency
        exit_code = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "catalog",
                "add-competency",
                "--title",
                "HTTP Semantics",
                "--description",
                "Understands conditional GET and status codes.",
                "--json",
            ]
        )
        assert exit_code == 0
        comp_env = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        competency_id = comp_env.data["competency_id"]
        assert isinstance(competency_id, str)

        # 4. catalog add-objective
        exit_code = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "catalog",
                "add-objective",
                "--title",
                "Explain HTTP 304",
                "--evidence",
                "Learner explains ETag revalidation flow.",
                "--competency-id",
                competency_id,
                "--json",
            ]
        )
        assert exit_code == 0
        obj_env = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        objective_id = obj_env.data["objective_id"]
        assert isinstance(objective_id, str)

        # 5. catalog search
        exit_code = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "catalog",
                "search",
                "--query",
                "304",
                "--json",
            ]
        )
        assert exit_code == 0
        search_env = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        objective_hits = search_env.data["objectives"]
        assert any(item["objective_id"] == objective_id for item in objective_hits)

        # 6. observe
        exit_code = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "observe",
                "--objective-id",
                objective_id,
                "--kind",
                "INTRODUCED",
                "--note",
                "Discussed conditional requests.",
                "--json",
            ]
        )
        assert exit_code == 0
        obs_env = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        assert obs_env.ok is True

        # 7. assessment register
        q_path = _write_json(tmp_path / "q.json", _make_questionnaire([objective_id]))
        r_path = _write_json(tmp_path / "r.json", _make_rubric(objective_id))
        exit_code = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "assessment",
                "register",
                "--questionnaire",
                str(q_path),
                "--rubric",
                str(r_path),
                "--json",
            ]
        )
        assert exit_code == 0
        reg_env = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        assessment_id = reg_env.data["assessment_id"]
        assert isinstance(assessment_id, str)

        # 8. assessment list
        exit_code = cli.main(
            ["--socket-path", str(socket_path), "assessment", "list", "--json"]
        )
        assert exit_code == 0
        list_env = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        assert any(
            item["assessment_id"] == assessment_id for item in list_env.data["assessments"]
        )

        # 9. status (workspace-scoped)
        exit_code = cli.main(
            ["--socket-path", str(socket_path), "status", "--json"]
        )
        assert exit_code == 0
        status_env = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        assert status_env.data["scope"] == "workspace"
        assert status_env.data["workspace_id"] == workspace_id


def test_unregistered_workspace_marker_fails_closed_without_overwriting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws_dir = tmp_path / "rogue-workspace"
    ws_dir.mkdir()
    marker_path = ws_dir / ".learning-workspace"
    marker_path.write_text(
        json.dumps({"schema_version": 1, "workspace_id": "ws-unknown-999"}),
        encoding="utf-8",
    )
    original_bytes = marker_path.read_bytes()
    monkeypatch.chdir(ws_dir)

    with _running_daemon(tmp_path) as socket_path:
        exit_code = cli.main(["--socket-path", str(socket_path), "init", "--json"])

    assert exit_code == 4
    envelope = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
    assert envelope.cli_schema_version == CLI_SCHEMA_VERSION
    assert envelope.ok is False
    assert envelope.error.code == "UNREGISTERED_WORKSPACE_MARKER"
    assert marker_path.read_bytes() == original_bytes


@pytest.mark.parametrize("admin_cmd", ["provision", "migrate", "backup", "restore"])
def test_admin_subcommands_are_rejected(admin_cmd: str) -> None:
    """Verify AC-SVC-08: learningctl exposes no admin/DB-provisioning subcommands."""
    exit_code = cli.main([admin_cmd])
    assert exit_code == 2


@pytest.mark.parametrize(
    "argv",
    [
        ["validate", "--json"],
        ["--json", "observe", "--kind", "INTRODUCED"],
        ["status", "--unknown-flag", "--json"],
        ["--json", "--bogus"],
        ["observe", "--objective-id", "obj-1", "--kind", "NOT_A_KIND", "--json"],
    ],
)
def test_argparse_error_with_json_emits_validation_error_envelope(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify CR-03: argparse failures with --json emit a CliErrorEnvelope and exit 2."""
    exit_code = cli.main(argv)

    assert exit_code == 2
    envelope = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
    assert envelope.cli_schema_version == 1
    assert envelope.ok is False
    assert envelope.error.code == "VALIDATION_ERROR"


@pytest.mark.parametrize("argv", [["--help"], ["validate", "--help"], []])
def test_help_and_empty_argv_exit_zero(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify CR-03: --help and bare invocation still exit 0 with usage text."""
    exit_code = cli.main(argv)

    assert exit_code == 0
    captured = capsys.readouterr()
    assert "usage:" in captured.out.lower()


def test_nested_subdirectory_resolves_ancestor_workspace_marker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify CR-11: nested workspace/a/b/c resolves marker in workspace/."""
    ws_dir = tmp_path / "workspace"
    nested_dir = ws_dir / "a" / "b" / "c"
    nested_dir.mkdir(parents=True)
    # Place a .git dir inside an intermediate ancestor to verify .learning-workspace still wins.
    (ws_dir / "a" / ".git").mkdir()

    with _running_daemon(tmp_path) as socket_path:
        monkeypatch.chdir(ws_dir)
        assert (
            cli.main(["--socket-path", str(socket_path), "init", "--name", "root-ws", "--json"])
            == 0
        )
        init_env = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        workspace_id = init_env.data["workspace_id"]

        monkeypatch.chdir(nested_dir)
        exit_code = cli.main(["--socket-path", str(socket_path), "status", "--json"])

    assert exit_code == 0
    status_env = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
    assert status_env.data["scope"] == "workspace"
    assert status_env.data["workspace_id"] == workspace_id


def test_validate_reports_missing_questionnaire_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify CR-12: missing input JSON returns VALIDATION_ERROR envelope and exit 2."""
    missing_path = tmp_path / "missing-questionnaire.json"

    exit_code = cli.main(["validate", "--questionnaire", str(missing_path), "--json"])

    assert exit_code == 2
    envelope = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
    assert envelope.cli_schema_version == 1
    assert envelope.ok is False
    assert envelope.error.code == "VALIDATION_ERROR"


def test_validate_reports_malformed_questionnaire_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify CR-12: invalid JSON syntax returns VALIDATION_ERROR envelope and exit 2."""
    bad_path = tmp_path / "bad.json"
    bad_path.write_text("{not valid json", encoding="utf-8")

    exit_code = cli.main(["validate", "--questionnaire", str(bad_path), "--json"])

    assert exit_code == 2
    envelope = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
    assert envelope.cli_schema_version == 1
    assert envelope.ok is False
    assert envelope.error.code == "VALIDATION_ERROR"


@pytest.mark.parametrize(
    ("raw_content", "expected_exit", "expected_code"),
    [
        ("{broken-json", 4, "UNREGISTERED_WORKSPACE_MARKER"),
        (
            json.dumps({"schema_version": 2, "workspace_id": "ws-1"}),
            3,
            "UNSUPPORTED_SCHEMA_VERSION",
        ),
        (
            json.dumps({"schema_version": 1, "workspace_id": "ws-1", "extra": True}),
            4,
            "UNREGISTERED_WORKSPACE_MARKER",
        ),
        (
            json.dumps({"schema_version": 1}),
            4,
            "UNREGISTERED_WORKSPACE_MARKER",
        ),
    ],
)
def test_invalid_workspace_marker_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    raw_content: str,
    expected_exit: int,
    expected_code: str,
) -> None:
    """Verify CR-12: malformed, extra-field, missing-field, or unsupported markers fail closed."""
    ws_dir = tmp_path / "bad-ws"
    ws_dir.mkdir()
    (ws_dir / ".learning-workspace").write_text(raw_content, encoding="utf-8")
    monkeypatch.chdir(ws_dir)

    exit_code = cli.main(
        ["status", "--json", "--socket-path", str(tmp_path / "unused.sock")]
    )

    assert exit_code == expected_exit
    envelope = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
    assert envelope.cli_schema_version == 1
    assert envelope.ok is False
    assert envelope.error.code == expected_code


def test_init_fails_closed_on_dangling_workspace_marker_symlink(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify CR-16: init must not silently overwrite a dangling .learning-workspace symlink."""
    ws_dir = tmp_path / "symlink-ws"
    ws_dir.mkdir()
    dangling_target = tmp_path / "nonexistent-marker-target.json"
    marker_path = ws_dir / ".learning-workspace"
    marker_path.symlink_to(dangling_target)
    monkeypatch.chdir(ws_dir)

    with _running_daemon(tmp_path) as socket_path:
        exit_code = cli.main(["--socket-path", str(socket_path), "init", "--json"])

    assert exit_code == 4
    envelope = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
    assert envelope.cli_schema_version == 1
    assert envelope.ok is False
    assert envelope.error.code == "UNREGISTERED_WORKSPACE_MARKER"
    assert marker_path.is_symlink()
    assert marker_path.readlink() == dangling_target


def test_status_fails_closed_on_nested_dangling_workspace_marker_symlink(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify CR-16/CR-23: dangling .learning-workspace symlink in nested dir fails closed."""
    root_dir = tmp_path / "root"
    sub_dir = root_dir / "sub"
    sub_dir.mkdir(parents=True)
    dangling_marker = sub_dir / ".learning-workspace"
    dangling_marker.symlink_to(Path("/nonexistent"))

    with _running_daemon(tmp_path) as socket_path:
        monkeypatch.chdir(root_dir)
        assert (
            cli.main(["--socket-path", str(socket_path), "init", "--name", "root-ws", "--json"])
            == 0
        )
        CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))

        monkeypatch.chdir(sub_dir)
        exit_code = cli.main(["status", "--json", "--socket-path", str(socket_path)])

    assert exit_code == 4
    envelope = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
    assert envelope.cli_schema_version == 1
    assert envelope.ok is False
    assert envelope.error.code == "UNREGISTERED_WORKSPACE_MARKER"


def test_status_fails_closed_on_workspace_marker_symlink_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify CR-16/CR-23: self-referential .learning-workspace symlink loop fails closed."""
    loop_dir = tmp_path / "loop"
    loop_dir.mkdir()
    marker_path = loop_dir / ".learning-workspace"
    marker_path.symlink_to(marker_path)
    monkeypatch.chdir(loop_dir)

    exit_code = cli.main(
        ["status", "--json", "--socket-path", str(tmp_path / "unused.sock")]
    )

    assert exit_code == 4
    envelope = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
    assert envelope.cli_schema_version == 1
    assert envelope.ok is False
    assert envelope.error.code == "UNREGISTERED_WORKSPACE_MARKER"


def test_find_workspace_marker_oserror_returns_json_error_envelope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify CR-26: real POSIX EACCES during marker discovery fails closed with exit 4."""
    if os.name != "posix" or os.geteuid() == 0:
        pytest.skip("Requires non-root POSIX environment to enforce chmod 0o000.")

    unreadable_parent = tmp_path / "unreadable_parent"
    child_dir = unreadable_parent / "child"
    child_dir.mkdir(parents=True)
    monkeypatch.chdir(child_dir)

    os.chmod(unreadable_parent, 0o000)
    try:
        exit_code = cli.main(
            ["status", "--json", "--socket-path", str(tmp_path / "unused.sock")]
        )
    finally:
        os.chmod(unreadable_parent, 0o700)

    assert exit_code == 4
    envelope = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
    assert envelope.cli_schema_version == 1
    assert envelope.ok is False
    assert envelope.error.code == "UNREGISTERED_WORKSPACE_MARKER"


@pytest.mark.parametrize("bad_version", [2, "1"])
def test_validate_rejects_unsupported_rubric_schema_version(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    bad_version: Any,
) -> None:
    """Verify CR-18: unsupported rubric schema_version returns exit 3 and error envelope."""
    q_path = _write_json(tmp_path / "q.json", _make_questionnaire(["obj-1"]))
    bad_rubric = _make_rubric("obj-1")
    bad_rubric["schema_version"] = bad_version
    r_path = _write_json(tmp_path / "r.json", bad_rubric)

    exit_code = cli.main(
        [
            "validate",
            "--questionnaire",
            str(q_path),
            "--rubric",
            str(r_path),
            "--json",
        ]
    )

    assert exit_code == 3
    envelope = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
    assert envelope.cli_schema_version == 1
    assert envelope.ok is False
    assert envelope.error.code == "UNSUPPORTED_SCHEMA_VERSION"


def _make_unanswered_evaluation(
    *,
    attempt_id: str,
    assessment_id: str,
    objective_id: str,
    question_ids: list[str] | None = None,
    criterion_ids: list[str] | None = None,
    probe: str = "What status code indicates a cached resource is unchanged?",
    reverse: bool = False,
) -> dict[str, Any]:
    """Build a schema-valid UNANSWERED evaluation matching the registered criteria."""
    q_ids = question_ids if question_ids is not None else ["q1"]
    c_ids = criterion_ids if criterion_ids is not None else ["c1"]
    results = [
        {
            "criterion_id": criterion_id,
            "question_id": question_id,
            "objective_id": objective_id,
            "response_status": "UNANSWERED",
            "attainment": "NO_EVIDENCE",
            "draft_provenance_disclosed": False,
            "failure_mode": None,
            "misconception_hypothesis": None,
            "confidence": None,
            "debrief_probes": [probe],
        }
        for criterion_id, question_id in zip(c_ids, q_ids, strict=True)
    ]
    if reverse:
        results = list(reversed(results))
    return {
        "attempt_id": attempt_id,
        "assessment_id": assessment_id,
        "schema_version": 1,
        "criterion_results": results,
    }


def _bootstrap_registered_assessment(
    tmp_path: Path,
    ws_dir: Path,
    socket_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    two_questions: bool = False,
) -> tuple[str, str]:
    """Init workspace, add catalog objective, register assessment; return `(obj_id, asmt_id)`."""
    monkeypatch.chdir(ws_dir)
    assert cli.main(["--socket-path", str(socket_path), "init", "--name", "sess-ws", "--json"]) == 0
    CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))

    assert (
        cli.main(
            [
                "--socket-path",
                str(socket_path),
                "catalog",
                "add-objective",
                "--title",
                "Explain HTTP 304",
                "--evidence",
                "Learner explains ETag revalidation.",
                "--json",
            ]
        )
        == 0
    )
    objective_id = cast(
        str, CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys)).data["objective_id"]
    )

    q_payload = _make_questionnaire([objective_id])
    r_payload = _make_rubric(objective_id)
    if two_questions:
        q_payload["questions"].append(
            {
                "id": "q2",
                "type": "select",
                "prompt": "Which header carries the resource validator?",
                "objectives": [objective_id],
                "selection_mode": "single",
                "options": [
                    {"id": "a", "label": "ETag"},
                    {"id": "b", "label": "Host"},
                ],
            }
        )
        r_payload["criteria"].append(
            {
                "criterion_id": "c2",
                "question_id": "q2",
                "objective_id": objective_id,
                "expected_answer": "a",
                "attainment_levels": {
                    "COMPLETE": "Selects ETag.",
                    "PARTIAL": "N/A for single choice.",
                    "INSUFFICIENT": "Selects Host.",
                },
                "failure_modes": ["CONCEPTUAL"],
                "misconception_signatures": ["Confuses ETag with Host"],
            }
        )

    q_path = _write_json(tmp_path / "session_q.json", q_payload)
    r_path = _write_json(tmp_path / "session_r.json", r_payload)
    assert (
        cli.main(
            [
                "--socket-path",
                str(socket_path),
                "assessment",
                "register",
                "--questionnaire",
                str(q_path),
                "--rubric",
                str(r_path),
                "--json",
            ]
        )
        == 0
    )
    assessment_id = cast(
        str, CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys)).data["assessment_id"]
    )
    return objective_id, assessment_id


def test_session_lifecycle_uses_ancestor_workspace_and_transitions_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify session start/pause/resume/close-early happy path and ancestor workspace lookup."""
    ws_dir = tmp_path / "study"
    nested_dir = ws_dir / "notes" / "http"
    nested_dir.mkdir(parents=True)

    with _running_daemon(tmp_path) as socket_path:
        _objective_id, assessment_id = _bootstrap_registered_assessment(
            tmp_path, ws_dir, socket_path, monkeypatch, capsys
        )
        monkeypatch.chdir(nested_dir)

        rc = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "session",
                "start",
                "--assessment-id",
                assessment_id,
                "--json",
            ]
        )
        assert rc == 0
        start_env = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        assert start_env.cli_schema_version == 1
        assert start_env.command == "session start"
        assert start_env.data["status"] == "ACTIVE"
        assert start_env.data["assessment_id"] == assessment_id
        first_launch_url = start_env.data["launch_url"]
        assert isinstance(first_launch_url, str) and "/session/bootstrap?token=" in first_launch_url
        attempt_id = cast(str, start_env.data["attempt_id"])

        rc = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "session",
                "pause",
                "--attempt-id",
                attempt_id,
                "--json",
            ]
        )
        assert rc == 0
        pause_env = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        assert pause_env.cli_schema_version == 1
        assert pause_env.command == "session pause"
        assert pause_env.data["status"] == "PAUSED"
        assert pause_env.data["attempt_id"] == attempt_id

        rc = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "session",
                "resume",
                "--attempt-id",
                attempt_id,
                "--json",
            ]
        )
        assert rc == 0
        resume_env = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        assert resume_env.cli_schema_version == 1
        assert resume_env.command == "session resume"
        assert resume_env.data["status"] == "ACTIVE"
        resumed_launch_url = resume_env.data["launch_url"]
        assert (
            isinstance(resumed_launch_url, str)
            and "/session/bootstrap?token=" in resumed_launch_url
            and resumed_launch_url != first_launch_url
        )

        rc = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "session",
                "close-early",
                "--attempt-id",
                attempt_id,
                "--json",
            ]
        )
        assert rc == 0
        close_env = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        assert close_env.cli_schema_version == 1
        assert close_env.command == "session close-early"
        assert close_env.data["status"] == "CLOSED_EARLY"
        assert close_env.data["attempt_id"] == attempt_id


def test_session_start_rejects_second_active_attempt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Starting a second attempt while one is ACTIVE exits 6 with ACTIVE_SESSION_EXISTS."""
    ws_dir = tmp_path / "study"
    ws_dir.mkdir()

    with _running_daemon(tmp_path) as socket_path:
        _objective_id, assessment_id = _bootstrap_registered_assessment(
            tmp_path, ws_dir, socket_path, monkeypatch, capsys
        )

        assert (
            cli.main(
                [
                    "--socket-path",
                    str(socket_path),
                    "session",
                    "start",
                    "--assessment-id",
                    assessment_id,
                    "--json",
                ]
            )
            == 0
        )
        CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))

        rc = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "session",
                "start",
                "--assessment-id",
                assessment_id,
                "--json",
            ]
        )
        assert rc == 6
        err_env = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
        assert err_env.cli_schema_version == 1
        assert err_env.ok is False
        assert err_env.command == "session start"
        assert err_env.error.code == "ACTIVE_SESSION_EXISTS"


def test_session_pause_rejects_paused_and_terminal_attempts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Pausing a PAUSED or CLOSED_EARLY attempt exits 15 with INVALID_STATE_TRANSITION."""
    ws_dir = tmp_path / "study"
    ws_dir.mkdir()

    with _running_daemon(tmp_path) as socket_path:
        _objective_id, assessment_id = _bootstrap_registered_assessment(
            tmp_path, ws_dir, socket_path, monkeypatch, capsys
        )

        assert (
            cli.main(
                [
                    "--socket-path",
                    str(socket_path),
                    "session",
                    "start",
                    "--assessment-id",
                    assessment_id,
                    "--json",
                ]
            )
            == 0
        )
        attempt_id = cast(
            str, CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys)).data["attempt_id"]
        )

        assert (
            cli.main(
                [
                    "--socket-path",
                    str(socket_path),
                    "session",
                    "pause",
                    "--attempt-id",
                    attempt_id,
                    "--json",
                ]
            )
            == 0
        )
        CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))

        rc = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "session",
                "pause",
                "--attempt-id",
                attempt_id,
                "--json",
            ]
        )
        assert rc == 15
        paused_err = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
        assert paused_err.cli_schema_version == 1
        assert paused_err.command == "session pause"
        assert paused_err.error.code == "INVALID_STATE_TRANSITION"

        assert (
            cli.main(
                [
                    "--socket-path",
                    str(socket_path),
                    "session",
                    "close-early",
                    "--attempt-id",
                    attempt_id,
                    "--json",
                ]
            )
            == 0
        )
        CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))

        rc = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "session",
                "pause",
                "--attempt-id",
                attempt_id,
                "--json",
            ]
        )
        assert rc == 15
        terminal_err = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
        assert terminal_err.cli_schema_version == 1
        assert terminal_err.command == "session pause"
        assert terminal_err.error.code == "INVALID_STATE_TRANSITION"


def test_evaluate_fetch_gated_until_terminal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """evaluate fetch fails closed (exit 7) while ACTIVE/PAUSED and succeeds once CLOSED_EARLY."""
    ws_dir = tmp_path / "study"
    ws_dir.mkdir()

    with _running_daemon(tmp_path) as socket_path:
        _objective_id, assessment_id = _bootstrap_registered_assessment(
            tmp_path, ws_dir, socket_path, monkeypatch, capsys
        )

        assert (
            cli.main(
                [
                    "--socket-path",
                    str(socket_path),
                    "session",
                    "start",
                    "--assessment-id",
                    assessment_id,
                    "--json",
                ]
            )
            == 0
        )
        attempt_id = cast(
            str, CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys)).data["attempt_id"]
        )

        rc = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "evaluate",
                "fetch",
                "--attempt-id",
                attempt_id,
                "--json",
            ]
        )
        assert rc == 7
        active_err = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
        assert active_err.cli_schema_version == 1
        assert active_err.command == "evaluate fetch"
        assert active_err.error.code == "RUBRIC_ACCESS_BLOCKED"

        assert (
            cli.main(
                [
                    "--socket-path",
                    str(socket_path),
                    "session",
                    "pause",
                    "--attempt-id",
                    attempt_id,
                    "--json",
                ]
            )
            == 0
        )
        CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))

        rc = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "evaluate",
                "fetch",
                "--attempt-id",
                attempt_id,
                "--json",
            ]
        )
        assert rc == 7
        paused_err = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
        assert paused_err.cli_schema_version == 1
        assert paused_err.command == "evaluate fetch"
        assert paused_err.error.code == "RUBRIC_ACCESS_BLOCKED"

        assert (
            cli.main(
                [
                    "--socket-path",
                    str(socket_path),
                    "session",
                    "close-early",
                    "--attempt-id",
                    attempt_id,
                    "--json",
                ]
            )
            == 0
        )
        CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))

        rc = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "evaluate",
                "fetch",
                "--attempt-id",
                attempt_id,
                "--json",
            ]
        )
        assert rc == 0
        fetch_env = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        assert fetch_env.cli_schema_version == 1
        assert fetch_env.command == "evaluate fetch"
        assert fetch_env.data["attempt"]["attempt_id"] == attempt_id
        assert fetch_env.data["attempt"]["status"] == "CLOSED_EARLY"
        assert fetch_env.data["rubric"]["schema_version"] == 1
        assert len(fetch_env.data["rubric"]["criteria"]) == 1


def _start_and_close_two_question_attempt(
    tmp_path: Path,
    ws_dir: Path,
    socket_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> tuple[str, str, str]:
    """Register a 2-question assessment, start and close an attempt; return (obj, asmt, att)."""
    objective_id, assessment_id = _bootstrap_registered_assessment(
        tmp_path, ws_dir, socket_path, monkeypatch, capsys, two_questions=True
    )
    assert (
        cli.main(
            [
                "--socket-path",
                str(socket_path),
                "session",
                "start",
                "--assessment-id",
                assessment_id,
                "--json",
            ]
        )
        == 0
    )
    attempt_id = cast(
        str, CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys)).data["attempt_id"]
    )
    assert (
        cli.main(
            [
                "--socket-path",
                str(socket_path),
                "session",
                "close-early",
                "--attempt-id",
                attempt_id,
                "--json",
            ]
        )
        == 0
    )
    CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
    return objective_id, assessment_id, attempt_id


class _OversizedJsonBuffer(io.BufferedIOBase):
    """Memory-light readable buffer yielding > MAX_FRAME_BYTES of spaces followed by '{}'."""

    name = "<stdin>"

    def __init__(self, padding_bytes: int) -> None:
        super().__init__()
        self._remaining_padding = padding_bytes
        self._tail = b"{}"

    def readable(self) -> bool:
        return True

    def read(self, size: int | None = -1) -> bytes:
        if size is None or size < 0:
            chunks = bytearray(b" " * self._remaining_padding)
            self._remaining_padding = 0
            chunks.extend(self._tail)
            self._tail = b""
            return bytes(chunks)
        if size == 0:
            return b""
        out = bytearray()
        if self._remaining_padding > 0:
            take = min(size, self._remaining_padding)
            out.extend(b" " * take)
            self._remaining_padding -= take
            size -= take
        if size > 0 and self._tail:
            out.extend(self._tail[:size])
            self._tail = self._tail[size:]
        return bytes(out)

    def read1(self, size: int = -1) -> bytes:
        return self.read(size)


def test_evaluate_submit_from_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """evaluate submit accepts a schema-valid JSON file and returns idempotent: False."""
    ws_dir = tmp_path / "study"
    ws_dir.mkdir()

    with _running_daemon(tmp_path) as socket_path:
        objective_id, assessment_id, attempt_id = _start_and_close_two_question_attempt(
            tmp_path, ws_dir, socket_path, monkeypatch, capsys
        )
        eval_payload = _make_unanswered_evaluation(
            attempt_id=attempt_id,
            assessment_id=assessment_id,
            objective_id=objective_id,
            question_ids=["q1", "q2"],
            criterion_ids=["c1", "c2"],
        )
        eval_path = _write_json(tmp_path / "evaluation.json", eval_payload)

        rc = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "evaluate",
                "submit",
                "--attempt-id",
                attempt_id,
                "--evaluation",
                str(eval_path),
                "--json",
            ]
        )
        assert rc == 0
        first_env = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        assert first_env.cli_schema_version == 1
        assert first_env.command == "evaluate submit"
        assert first_env.data["attempt_id"] == attempt_id
        assert first_env.data["idempotent"] is False
        assert first_env.data["evaluation_id"]
        assert first_env.data["created_at"]


def test_evaluate_submit_reordered_stdin_is_idempotent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Reordered stdin retry returns idempotent: True with matching evaluation_id and created_at."""
    ws_dir = tmp_path / "study"
    ws_dir.mkdir()

    with _running_daemon(tmp_path) as socket_path:
        objective_id, assessment_id, attempt_id = _start_and_close_two_question_attempt(
            tmp_path, ws_dir, socket_path, monkeypatch, capsys
        )
        eval_payload = _make_unanswered_evaluation(
            attempt_id=attempt_id,
            assessment_id=assessment_id,
            objective_id=objective_id,
            question_ids=["q1", "q2"],
            criterion_ids=["c1", "c2"],
        )
        eval_path = _write_json(tmp_path / "evaluation.json", eval_payload)

        assert (
            cli.main(
                [
                    "--socket-path",
                    str(socket_path),
                    "evaluate",
                    "submit",
                    "--attempt-id",
                    attempt_id,
                    "--evaluation",
                    str(eval_path),
                    "--json",
                ]
            )
            == 0
        )
        first_env = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))

        reordered_payload = _make_unanswered_evaluation(
            attempt_id=attempt_id,
            assessment_id=assessment_id,
            objective_id=objective_id,
            question_ids=["q1", "q2"],
            criterion_ids=["c1", "c2"],
            reverse=True,
        )
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(reordered_payload)))
        rc = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "evaluate",
                "submit",
                "--attempt-id",
                attempt_id,
                "--evaluation",
                "-",
                "--json",
            ]
        )
        assert rc == 0
        retry_env = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        assert retry_env.cli_schema_version == 1
        assert retry_env.command == "evaluate submit"
        assert retry_env.data["attempt_id"] == attempt_id
        assert retry_env.data["idempotent"] is True
        assert retry_env.data["evaluation_id"] == first_env.data["evaluation_id"]
        assert retry_env.data["created_at"] == first_env.data["created_at"]


def test_evaluate_submit_conflicting_payload_returns_conflict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Conflicting evaluation submission fails closed with CONFLICT_EVALUATION_MISMATCH (exit 8)."""
    ws_dir = tmp_path / "study"
    ws_dir.mkdir()

    with _running_daemon(tmp_path) as socket_path:
        objective_id, assessment_id, attempt_id = _start_and_close_two_question_attempt(
            tmp_path, ws_dir, socket_path, monkeypatch, capsys
        )
        eval_payload = _make_unanswered_evaluation(
            attempt_id=attempt_id,
            assessment_id=assessment_id,
            objective_id=objective_id,
            question_ids=["q1", "q2"],
            criterion_ids=["c1", "c2"],
        )
        eval_path = _write_json(tmp_path / "evaluation.json", eval_payload)
        assert (
            cli.main(
                [
                    "--socket-path",
                    str(socket_path),
                    "evaluate",
                    "submit",
                    "--attempt-id",
                    attempt_id,
                    "--evaluation",
                    str(eval_path),
                    "--json",
                ]
            )
            == 0
        )
        CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))

        conflict_payload = _make_unanswered_evaluation(
            attempt_id=attempt_id,
            assessment_id=assessment_id,
            objective_id=objective_id,
            question_ids=["q1", "q2"],
            criterion_ids=["c1", "c2"],
            probe="Conflicting debrief probe text.",
        )
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(conflict_payload)))
        rc = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "evaluate",
                "submit",
                "--attempt-id",
                attempt_id,
                "--evaluation",
                "-",
                "--json",
            ]
        )
        assert rc == 8
        conflict_env = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
        assert conflict_env.cli_schema_version == 1
        assert conflict_env.ok is False
        assert conflict_env.command == "evaluate submit"
        assert conflict_env.error.code == "CONFLICT_EVALUATION_MISMATCH"


def test_evaluate_submit_invalid_stdin_json_returns_validation_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Invalid JSON on stdin returns VALIDATION_ERROR (exit 2) without reaching lmsd."""
    socket_path = tmp_path / "unused.sock"
    monkeypatch.setattr("sys.stdin", io.StringIO("{not-valid-json"))
    rc = cli.main(
        [
            "--socket-path",
            str(socket_path),
            "evaluate",
            "submit",
            "--attempt-id",
            "att_any",
            "--evaluation",
            "-",
            "--json",
        ]
    )
    assert rc == 2
    bad_json_env = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
    assert bad_json_env.cli_schema_version == 1
    assert bad_json_env.ok is False
    assert bad_json_env.command == "evaluate submit"
    assert bad_json_env.error.code == "VALIDATION_ERROR"


@pytest.mark.parametrize("dir_kind", ["outside", "git_only"])
def test_session_start_without_workspace_marker_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    dir_kind: str,
) -> None:
    """session start outside a workspace or inside a .git-only dir returns WORKSPACE_NOT_FOUND."""
    target_dir = tmp_path / dir_kind
    target_dir.mkdir()
    if dir_kind == "git_only":
        (target_dir / ".git").mkdir()
    monkeypatch.chdir(target_dir)
    socket_path = tmp_path / "unused.sock"

    rc = cli.main(
        [
            "--socket-path",
            str(socket_path),
            "session",
            "start",
            "--assessment-id",
            "asmt_any",
            "--json",
        ]
    )
    assert rc == 9
    envelope = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
    assert envelope.cli_schema_version == CLI_SCHEMA_VERSION
    assert envelope.ok is False
    assert envelope.command == "session start"
    assert envelope.error.code == "WORKSPACE_NOT_FOUND"


def test_evaluate_submit_missing_file_returns_validation_error(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """evaluate submit with a missing evaluation file returns VALIDATION_ERROR (exit 2)."""
    socket_path = tmp_path / "unused.sock"
    missing_path = tmp_path / "missing.json"

    rc = cli.main(
        [
            "--socket-path",
            str(socket_path),
            "evaluate",
            "submit",
            "--attempt-id",
            "att_any",
            "--evaluation",
            str(missing_path),
            "--json",
        ]
    )
    assert rc == 2
    envelope = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
    assert envelope.cli_schema_version == CLI_SCHEMA_VERSION
    assert envelope.ok is False
    assert envelope.command == "evaluate submit"
    assert envelope.error.code == "VALIDATION_ERROR"


@pytest.mark.parametrize("raw_json", ["[]", '"str"'])
def test_evaluate_submit_stdin_non_mapping_json_returns_validation_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    raw_json: str,
) -> None:
    """evaluate submit --evaluation - rejects non-mapping JSON values with VALIDATION_ERROR."""
    ws_dir = tmp_path / "study"
    ws_dir.mkdir()

    with _running_daemon(tmp_path) as socket_path:
        _objective_id, _assessment_id, attempt_id = _start_and_close_two_question_attempt(
            tmp_path, ws_dir, socket_path, monkeypatch, capsys
        )
        monkeypatch.setattr("sys.stdin", io.StringIO(raw_json))
        rc = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "evaluate",
                "submit",
                "--attempt-id",
                attempt_id,
                "--evaluation",
                "-",
                "--json",
            ]
        )
        assert rc == 2
        envelope = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
        assert envelope.cli_schema_version == CLI_SCHEMA_VERSION
        assert envelope.ok is False
        assert envelope.command == "evaluate submit"
        assert envelope.error.code == "VALIDATION_ERROR"


def test_session_pause_unknown_attempt_returns_not_found(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """session pause for an unknown attempt_id returns NOT_FOUND (exit 5)."""
    with _running_daemon(tmp_path) as socket_path:
        rc = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "session",
                "pause",
                "--attempt-id",
                "att_missing",
                "--json",
            ]
        )
        assert rc == 5
        envelope = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
        assert envelope.cli_schema_version == CLI_SCHEMA_VERSION
        assert envelope.ok is False
        assert envelope.command == "session pause"
        assert envelope.error.code == "NOT_FOUND"


def test_evaluate_fetch_unknown_attempt_returns_not_found(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """evaluate fetch for an unknown attempt_id returns NOT_FOUND (exit 5)."""
    with _running_daemon(tmp_path) as socket_path:
        rc = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "evaluate",
                "fetch",
                "--attempt-id",
                "att_missing",
                "--json",
            ]
        )
        assert rc == 5
        envelope = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
        assert envelope.cli_schema_version == CLI_SCHEMA_VERSION
        assert envelope.ok is False
        assert envelope.command == "evaluate fetch"
        assert envelope.error.code == "NOT_FOUND"


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_evaluate_submit_stdin_rejects_non_standard_json_constants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    constant: str,
) -> None:
    """CR-11: evaluate submit --evaluation - rejects NaN/Infinity with VALIDATION_ERROR."""
    socket_path = tmp_path / "unused.sock"
    raw = f'{{"score": {constant}}}'.encode()
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8"))

    rc = cli.main(
        [
            "--socket-path",
            str(socket_path),
            "evaluate",
            "submit",
            "--attempt-id",
            "att_any",
            "--evaluation",
            "-",
            "--json",
        ]
    )
    assert rc == 2
    envelope = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
    assert envelope.cli_schema_version == CLI_SCHEMA_VERSION
    assert envelope.ok is False
    assert envelope.command == "evaluate submit"
    assert envelope.error.code == "VALIDATION_ERROR"


def test_evaluate_submit_stdin_rejects_invalid_utf8(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CR-11: evaluate submit --evaluation - rejects invalid UTF-8 bytes with VALIDATION_ERROR."""
    socket_path = tmp_path / "unused.sock"
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(b"\xff\xfe"), encoding="utf-8"))

    rc = cli.main(
        [
            "--socket-path",
            str(socket_path),
            "evaluate",
            "submit",
            "--attempt-id",
            "att_any",
            "--evaluation",
            "-",
            "--json",
        ]
    )
    assert rc == 2
    envelope = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
    assert envelope.cli_schema_version == CLI_SCHEMA_VERSION
    assert envelope.ok is False
    assert envelope.command == "evaluate submit"
    assert envelope.error.code == "VALIDATION_ERROR"


def test_evaluate_submit_stdin_rejects_oversized_payload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CR-11: evaluate submit --evaluation - rejects payloads > MAX_FRAME_BYTES locally."""
    socket_path = tmp_path / "unused.sock"
    buf = _OversizedJsonBuffer(MAX_FRAME_BYTES + 1)
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(buf, encoding="utf-8"))

    rc = cli.main(
        [
            "--socket-path",
            str(socket_path),
            "evaluate",
            "submit",
            "--attempt-id",
            "att_any",
            "--evaluation",
            "-",
            "--json",
        ]
    )
    assert rc == 2
    envelope = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
    assert envelope.cli_schema_version == CLI_SCHEMA_VERSION
    assert envelope.ok is False
    assert envelope.command == "evaluate submit"
    assert envelope.error.code == "VALIDATION_ERROR"


@pytest.mark.parametrize("case", ["extra_field", "missing_criteria", "invalid_failure_mode"])
def test_validate_rejects_invalid_rubric_fields(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    case: str,
) -> None:
    """Verify CR-18: invalid rubric fields return exit 2 and VALIDATION_ERROR envelope."""
    q_path = _write_json(tmp_path / "q.json", _make_questionnaire(["obj-1"]))
    bad_rubric = _make_rubric("obj-1")
    if case == "extra_field":
        bad_rubric["unexpected"] = True
    elif case == "missing_criteria":
        bad_rubric.pop("criteria")
    else:
        bad_rubric["criteria"][0]["failure_modes"] = ["NOT_A_MODE"]
    r_path = _write_json(tmp_path / "r.json", bad_rubric)

    exit_code = cli.main(
        [
            "validate",
            "--questionnaire",
            str(q_path),
            "--rubric",
            str(r_path),
            "--json",
        ]
    )

    assert exit_code == 2
    envelope = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
    assert envelope.cli_schema_version == 1
    assert envelope.ok is False
    assert envelope.error.code == "VALIDATION_ERROR"


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_evaluate_submit_file_rejects_non_standard_json_constants(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    constant: str,
) -> None:
    """CR-25: evaluate submit --evaluation <file> rejects NaN/Infinity with VALIDATION_ERROR."""
    socket_path = tmp_path / "unused.sock"
    eval_path = tmp_path / "eval.json"
    eval_path.write_text(f'{{"score": {constant}}}', encoding="utf-8")

    rc = cli.main(
        [
            "--socket-path",
            str(socket_path),
            "evaluate",
            "submit",
            "--attempt-id",
            "att_any",
            "--evaluation",
            str(eval_path),
            "--json",
        ]
    )
    assert rc == 2
    envelope = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
    assert envelope.cli_schema_version == CLI_SCHEMA_VERSION
    assert envelope.ok is False
    assert envelope.command == "evaluate submit"
    assert envelope.error.code == "VALIDATION_ERROR"


def test_evaluate_submit_file_rejects_oversized_payload(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CR-25: evaluate submit --evaluation <file> rejects files > MAX_FRAME_BYTES locally."""
    socket_path = tmp_path / "unused.sock"
    eval_path = tmp_path / "oversized.json"
    with eval_path.open("wb") as handle:
        handle.write(b'{"data": "')
        handle.write(b"a" * MAX_FRAME_BYTES)
        handle.write(b'"}')

    rc = cli.main(
        [
            "--socket-path",
            str(socket_path),
            "evaluate",
            "submit",
            "--attempt-id",
            "att_any",
            "--evaluation",
            str(eval_path),
            "--json",
        ]
    )
    assert rc == 2
    envelope = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
    assert envelope.cli_schema_version == CLI_SCHEMA_VERSION
    assert envelope.ok is False
    assert envelope.command == "evaluate submit"
    assert envelope.error.code == "VALIDATION_ERROR"


# ---------------------------------------------------------------------------
# Interaction lifecycle, mastery queries, and rubric-free export
# ---------------------------------------------------------------------------


def _assert_no_rubric_anywhere(value: Any) -> None:
    if isinstance(value, dict):
        for key, item in cast(dict[Any, Any], value).items():
            assert key != "rubric", f"Unexpected 'rubric' key found in export payload: {key!r}"
            _assert_no_rubric_anywhere(item)
    elif isinstance(value, list):
        for item in cast(list[Any], value):
            _assert_no_rubric_anywhere(item)


def _submit_unanswered_evaluation(
    socket_path: Path,
    *,
    attempt_id: str,
    assessment_id: str,
    objective_id: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Submit a schema-valid UNANSWERED evaluation via stdin for a 2-question attempt."""
    eval_payload = _make_unanswered_evaluation(
        attempt_id=attempt_id,
        assessment_id=assessment_id,
        objective_id=objective_id,
        question_ids=["q1", "q2"],
        criterion_ids=["c1", "c2"],
    )
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(eval_payload)))
    rc = cli.main(
        [
            "--socket-path",
            str(socket_path),
            "evaluate",
            "submit",
            "--attempt-id",
            attempt_id,
            "--evaluation",
            "-",
            "--json",
        ]
    )
    assert rc == 0
    CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))


def test_interaction_show_defer_and_checkpoint_lifecycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """interaction show/defer/checkpoint validate strict contracts and probe list handling."""
    ws_dir = tmp_path / "study"
    ws_dir.mkdir()

    with _running_daemon(tmp_path) as socket_path:
        objective_id, assessment_id, attempt_id = _start_and_close_two_question_attempt(
            tmp_path, ws_dir, socket_path, monkeypatch, capsys
        )

        # Before evaluation: awaiting_evaluation, no checkpoint, no evaluation.
        rc = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "interaction",
                "show",
                "--attempt-id",
                attempt_id,
                "--json",
            ]
        )
        assert rc == 0
        show_env = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        assert show_env.cli_schema_version == CLI_SCHEMA_VERSION
        assert show_env.command == "interaction show"
        detail = InteractionDetail.model_validate(show_env.data)
        assert detail.interaction.disposition == "OPEN"
        assert detail.interaction.sub_phase == "awaiting_evaluation"
        assert detail.checkpoint is None
        assert detail.evaluation is None

        # Defer keeps disposition OPEN and sets non-null deferred_at.
        rc = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "interaction",
                "defer",
                "--attempt-id",
                attempt_id,
                "--json",
            ]
        )
        assert rc == 0
        defer_env = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        assert defer_env.command == "interaction defer"
        deferred_summary = InteractionSummary.model_validate(defer_env.data)
        assert deferred_summary.disposition == "OPEN"
        assert deferred_summary.deferred_at is not None

        # Submit evaluation so sub_phase advances to awaiting_debrief.
        _submit_unanswered_evaluation(
            socket_path,
            attempt_id=attempt_id,
            assessment_id=assessment_id,
            objective_id=objective_id,
            monkeypatch=monkeypatch,
            capsys=capsys,
        )

        # Checkpoint with multiple --open-probe flags.
        rc = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "interaction",
                "checkpoint",
                "--attempt-id",
                attempt_id,
                "--stage",
                "OVERVIEW",
                "--summary",
                "Reviewed unanswered HTTP 304 questions.",
                "--open-probe",
                "When does a server emit 304?",
                "--open-probe",
                "What role does ETag play?",
                "--json",
            ]
        )
        assert rc == 0
        cp_env = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        assert cp_env.command == "interaction checkpoint"
        cp_multi = DebriefCheckpoint.model_validate(cp_env.data)
        assert cp_multi.attempt_id == attempt_id
        assert cp_multi.stage == "OVERVIEW"
        assert cp_multi.open_probes == [
            "When does a server emit 304?",
            "What role does ETag play?",
        ]

        # Checkpoint with omitted --open-probe defaults to [].
        rc = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "interaction",
                "checkpoint",
                "--attempt-id",
                attempt_id,
                "--stage",
                "REFLECTION",
                "--summary",
                "Learner articulated ETag revalidation cleanly.",
                "--json",
            ]
        )
        assert rc == 0
        cp2_env = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        assert cp2_env.command == "interaction checkpoint"
        cp_empty = DebriefCheckpoint.model_validate(cp2_env.data)
        assert cp_empty.stage == "REFLECTION"
        assert cp_empty.open_probes == []

        # interaction show reflects updated evaluation and latest checkpoint.
        rc = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "interaction",
                "show",
                "--attempt-id",
                attempt_id,
                "--json",
            ]
        )
        assert rc == 0
        final_env = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        assert final_env.command == "interaction show"
        final_detail = InteractionDetail.model_validate(final_env.data)
        assert final_detail.interaction.sub_phase == "awaiting_debrief"
        assert final_detail.checkpoint is not None
        assert final_detail.checkpoint.stage == "REFLECTION"
        assert final_detail.checkpoint.open_probes == []
        assert final_detail.evaluation is not None
        assert final_detail.evaluation.attempt_id == attempt_id


@pytest.mark.parametrize("reason", [None, "Taking a break for now"])
def test_interaction_abandon_and_reopen(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    reason: str | None,
) -> None:
    """interaction abandon supports optional --reason and reopen restores OPEN summary."""
    ws_dir = tmp_path / "study"
    ws_dir.mkdir()

    with _running_daemon(tmp_path) as socket_path:
        _objective_id, _assessment_id, attempt_id = _start_and_close_two_question_attempt(
            tmp_path, ws_dir, socket_path, monkeypatch, capsys
        )

        abandon_argv = [
            "--socket-path",
            str(socket_path),
            "interaction",
            "abandon",
            "--attempt-id",
            attempt_id,
        ]
        if reason is not None:
            abandon_argv.extend(["--reason", reason])
        abandon_argv.append("--json")

        rc = cli.main(abandon_argv)
        assert rc == 0
        abandon_env = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        assert abandon_env.command == "interaction abandon"
        assert abandon_env.data["disposition"] == "ABANDONED"
        assert abandon_env.data["abandoned_at"] is not None
        assert abandon_env.data["reason"] == reason

        rc = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "interaction",
                "reopen",
                "--attempt-id",
                attempt_id,
                "--json",
            ]
        )
        assert rc == 0
        reopen_env = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        assert reopen_env.command == "interaction reopen"
        reopened = InteractionSummary.model_validate(reopen_env.data)
        assert reopened.disposition == "OPEN"
        assert reopened.sub_phase == "awaiting_evaluation"
        assert reopened.abandoned_at is None


def test_interaction_consolidate_without_observations_and_idempotent_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """consolidate succeeds without --observations and duplicate retry is ALREADY_CONSOLIDATED."""
    ws_dir = tmp_path / "study"
    ws_dir.mkdir()

    with _running_daemon(tmp_path) as socket_path:
        objective_id, assessment_id, attempt_id = _start_and_close_two_question_attempt(
            tmp_path, ws_dir, socket_path, monkeypatch, capsys
        )
        _submit_unanswered_evaluation(
            socket_path,
            attempt_id=attempt_id,
            assessment_id=assessment_id,
            objective_id=objective_id,
            monkeypatch=monkeypatch,
            capsys=capsys,
        )

        rc = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "interaction",
                "consolidate",
                "--attempt-id",
                attempt_id,
                "--json",
            ]
        )
        assert rc == 0
        first_env = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        assert first_env.command == "interaction consolidate"
        first = ConsolidationResult.model_validate(first_env.data)
        assert first.attempt_id == attempt_id
        assert first.assessment_id == assessment_id
        assert first.status == "CONSOLIDATED"

        rc = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "interaction",
                "consolidate",
                "--attempt-id",
                attempt_id,
                "--json",
            ]
        )
        assert rc == 0
        retry_env = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        assert retry_env.command == "interaction consolidate"
        retry = ConsolidationResult.model_validate(retry_env.data)
        assert retry.status == "ALREADY_CONSOLIDATED"
        assert retry.consolidated_at == first.consolidated_at


@pytest.mark.parametrize("source", ["file", "stdin"])
def test_interaction_consolidate_with_observations_persists_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    source: str,
) -> None:
    """consolidate with --observations <file|-> commits CONSOLIDATED and persists observations."""
    ws_dir = tmp_path / "study"
    ws_dir.mkdir()

    with _running_daemon(tmp_path) as socket_path:
        objective_id, assessment_id, attempt_id = _start_and_close_two_question_attempt(
            tmp_path, ws_dir, socket_path, monkeypatch, capsys
        )
        _submit_unanswered_evaluation(
            socket_path,
            attempt_id=attempt_id,
            assessment_id=assessment_id,
            objective_id=objective_id,
            monkeypatch=monkeypatch,
            capsys=capsys,
        )
        obs_payload: dict[str, Any] = {
            "observations": [
                {
                    "objective_id": objective_id,
                    "kind": "PRACTICED",
                    "note": f"Consolidated via {source}",
                }
            ]
        }
        if source == "file":
            obs_arg = str(_write_json(tmp_path / "observations.json", obs_payload))
        else:
            monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(obs_payload)))
            obs_arg = "-"

        rc = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "interaction",
                "consolidate",
                "--attempt-id",
                attempt_id,
                "--observations",
                obs_arg,
                "--json",
            ]
        )
        assert rc == 0
        env = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        assert env.command == "interaction consolidate"
        result = ConsolidationResult.model_validate(env.data)
        assert result.status == "CONSOLIDATED"

        db_path = tmp_path / "lms.sqlite3"
        conn = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)
        try:
            rows = conn.execute(
                "SELECT objective_id, kind, note FROM observations"
            ).fetchall()
            cons_count = conn.execute(
                "SELECT COUNT(*) FROM consolidated_interactions WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()[0]
            disp_row = conn.execute(
                "SELECT disposition FROM interactions WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
        finally:
            conn.close()
        assert rows == [(objective_id, "PRACTICED", f"Consolidated via {source}")]
        assert cons_count == 1
        assert disp_row == ("CONSOLIDATED",)


def test_interaction_consolidate_unknown_objective_in_observations_returns_not_found(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """consolidate rejects unknown objective_id in --observations with NOT_FOUND (exit 5)."""
    ws_dir = tmp_path / "study"
    ws_dir.mkdir()

    with _running_daemon(tmp_path) as socket_path:
        objective_id, assessment_id, attempt_id = _start_and_close_two_question_attempt(
            tmp_path, ws_dir, socket_path, monkeypatch, capsys
        )
        _submit_unanswered_evaluation(
            socket_path,
            attempt_id=attempt_id,
            assessment_id=assessment_id,
            objective_id=objective_id,
            monkeypatch=monkeypatch,
            capsys=capsys,
        )
        obs_payload: dict[str, Any] = {
            "observations": [
                {
                    "objective_id": "obj_missing",
                    "kind": "PRACTICED",
                    "note": "Should fail with NOT_FOUND.",
                }
            ]
        }
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(obs_payload)))
        rc = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "interaction",
                "consolidate",
                "--attempt-id",
                attempt_id,
                "--observations",
                "-",
                "--json",
            ]
        )
        assert rc == 5
        envelope = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
        assert envelope.command == "interaction consolidate"
        assert envelope.error.code == "NOT_FOUND"


@pytest.mark.parametrize(
    ("subcmd", "extra_args"),
    [
        ("show", []),
        ("defer", []),
        ("checkpoint", ["--stage", "OVERVIEW", "--summary", "Valid summary"]),
        ("abandon", []),
        ("reopen", []),
        ("consolidate", []),
    ],
)
def test_interaction_subcommands_unknown_attempt_id_return_not_found(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    subcmd: str,
    extra_args: list[str],
) -> None:
    """All 6 interaction subcommands return NOT_FOUND (exit 5) for unknown attempt_id."""
    with _running_daemon(tmp_path) as socket_path:
        rc = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "interaction",
                subcmd,
                "--attempt-id",
                "att_missing",
                *extra_args,
                "--json",
            ]
        )
        assert rc == 5
        envelope = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
        assert envelope.command == f"interaction {subcmd}"
        assert envelope.error.code == "NOT_FOUND"


@pytest.mark.parametrize(
    ("source", "raw_bytes"),
    [
        ("stdin", b"{not-valid-json"),
        ("stdin", b'{"observations": NaN}'),
        ("stdin", b'{"observations": Infinity}'),
        ("stdin", b'{"observations": -Infinity}'),
        ("stdin", b"\xff\xfe"),
        ("stdin", b"[]"),
        (
            "stdin",
            b'{"observations":[{"objective_id":"obj-1","kind":"PRACTICED","note":"bad\\ud800"}]}',
        ),
        ("file", b"{not-valid-json"),
        ("file", b'{"observations": NaN}'),
        ("file", b'{"observations": Infinity}'),
        ("file", b'{"observations": -Infinity}'),
        ("file", b"\xff\xfe"),
        ("file", b"[]"),
    ],
)
def test_interaction_consolidate_rejects_invalid_observations_payload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    source: str,
    raw_bytes: bytes,
) -> None:
    """consolidate rejects invalid JSON, NaN, invalid UTF-8, and non-mapping payloads."""
    socket_path = tmp_path / "unused.sock"
    if source == "stdin":
        monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(raw_bytes), encoding="utf-8"))
        obs_arg = "-"
    else:
        obs_path = tmp_path / "bad_obs.json"
        obs_path.write_bytes(raw_bytes)
        obs_arg = str(obs_path)

    rc = cli.main(
        [
            "--socket-path",
            str(socket_path),
            "interaction",
            "consolidate",
            "--attempt-id",
            "att_any",
            "--observations",
            obs_arg,
            "--json",
        ]
    )
    assert rc == 2
    envelope = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
    assert envelope.cli_schema_version == CLI_SCHEMA_VERSION
    assert envelope.ok is False
    assert envelope.command == "interaction consolidate"
    assert envelope.error.code == "VALIDATION_ERROR"


@pytest.mark.parametrize("source", ["stdin", "file"])
def test_interaction_consolidate_rejects_oversized_observations_payload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    source: str,
) -> None:
    """consolidate rejects --observations payloads exceeding MAX_FRAME_BYTES locally."""
    socket_path = tmp_path / "unused.sock"
    if source == "stdin":
        buf = _OversizedJsonBuffer(MAX_FRAME_BYTES + 1)
        monkeypatch.setattr("sys.stdin", io.TextIOWrapper(buf, encoding="utf-8"))
        obs_arg = "-"
    else:
        obs_path = tmp_path / "oversized_obs.json"
        prefix = b'{"data": "'
        suffix = b'"}'
        filler_len = MAX_FRAME_BYTES + 1 - len(prefix) - len(suffix)
        with obs_path.open("wb") as handle:
            handle.write(prefix)
            handle.write(b"a" * filler_len)
            handle.write(suffix)
        obs_arg = str(obs_path)

    rc = cli.main(
        [
            "--socket-path",
            str(socket_path),
            "interaction",
            "consolidate",
            "--attempt-id",
            "att_any",
            "--observations",
            obs_arg,
            "--json",
        ]
    )
    assert rc == 2
    envelope = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
    assert envelope.cli_schema_version == CLI_SCHEMA_VERSION
    assert envelope.ok is False
    assert envelope.command == "interaction consolidate"
    assert envelope.error.code == "VALIDATION_ERROR"


def test_interaction_consolidate_missing_observations_file_returns_validation_error(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """consolidate with a missing --observations file returns VALIDATION_ERROR (exit 2)."""
    socket_path = tmp_path / "unused.sock"
    missing_path = tmp_path / "does_not_exist.json"

    rc = cli.main(
        [
            "--socket-path",
            str(socket_path),
            "interaction",
            "consolidate",
            "--attempt-id",
            "att_any",
            "--observations",
            str(missing_path),
            "--json",
        ]
    )
    assert rc == 2
    envelope = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
    assert envelope.cli_schema_version == CLI_SCHEMA_VERSION
    assert envelope.ok is False
    assert envelope.command == "interaction consolidate"
    assert envelope.error.code == "VALIDATION_ERROR"


@pytest.mark.parametrize("dir_kind", ["outside", "git_only"])
def test_mastery_without_workspace_marker_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    dir_kind: str,
) -> None:
    """mastery outside a workspace or in a .git-only dir exits 9 with WORKSPACE_NOT_FOUND."""
    target_dir = tmp_path / dir_kind
    target_dir.mkdir()
    if dir_kind == "git_only":
        (target_dir / ".git").mkdir()
    monkeypatch.chdir(target_dir)
    socket_path = tmp_path / "unused.sock"

    rc = cli.main(["--socket-path", str(socket_path), "mastery", "--json"])
    assert rc == 9
    envelope = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
    assert envelope.cli_schema_version == CLI_SCHEMA_VERSION
    assert envelope.ok is False
    assert envelope.command == "mastery"
    assert envelope.error.code == "WORKSPACE_NOT_FOUND"


def test_mastery_workspace_scoping_all_outside_and_unknown_objective(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """mastery excludes OPEN/ABANDONED/observe, supports --all outside ws, rejects unknown obj."""
    ws_dir = tmp_path / "study"
    outside_dir = tmp_path / "outside"
    ws_dir.mkdir()
    outside_dir.mkdir()

    with _running_daemon(tmp_path) as socket_path:
        objective_id, assessment_id, attempt_id = _start_and_close_two_question_attempt(
            tmp_path, ws_dir, socket_path, monkeypatch, capsys
        )
        # Standalone observe must never produce a mastery row.
        assert (
            cli.main(
                [
                    "--socket-path",
                    str(socket_path),
                    "observe",
                    "--objective-id",
                    objective_id,
                    "--kind",
                    "EXPLORED",
                    "--json",
                ]
            )
            == 0
        )
        CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))

        # Before consolidation (OPEN): mastery returns empty objectives list.
        rc = cli.main(["--socket-path", str(socket_path), "mastery", "--json"])
        assert rc == 0
        open_env = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        assert open_env.command == "mastery"
        assert open_env.data["scope"] == "workspace"
        assert open_env.data["workspace_id"] is not None
        assert open_env.data["objectives"] == []

        # ABANDONED interaction also excluded from mastery.
        assert (
            cli.main(
                [
                    "--socket-path",
                    str(socket_path),
                    "interaction",
                    "abandon",
                    "--attempt-id",
                    attempt_id,
                    "--json",
                ]
            )
            == 0
        )
        CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        rc = cli.main(["--socket-path", str(socket_path), "mastery", "--json"])
        assert rc == 0
        abandoned_env = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        assert abandoned_env.data["objectives"] == []

        # Reopen, evaluate, and consolidate so mastery exposes the canonical record.
        assert (
            cli.main(
                [
                    "--socket-path",
                    str(socket_path),
                    "interaction",
                    "reopen",
                    "--attempt-id",
                    attempt_id,
                    "--json",
                ]
            )
            == 0
        )
        CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        _submit_unanswered_evaluation(
            socket_path,
            attempt_id=attempt_id,
            assessment_id=assessment_id,
            objective_id=objective_id,
            monkeypatch=monkeypatch,
            capsys=capsys,
        )
        assert (
            cli.main(
                [
                    "--socket-path",
                    str(socket_path),
                    "interaction",
                    "consolidate",
                    "--attempt-id",
                    attempt_id,
                    "--json",
                ]
            )
            == 0
        )
        CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))

        # Default workspace-scoped mastery inside workspace includes consolidated objective.
        rc = cli.main(["--socket-path", str(socket_path), "mastery", "--json"])
        assert rc == 0
        ws_env = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        assert ws_env.command == "mastery"
        assert ws_env.data["scope"] == "workspace"
        assert [row["objective_id"] for row in ws_env.data["objectives"]] == [objective_id]
        assert ws_env.data["objectives"][0]["consolidated_attempt_count"] == 1

        # --all succeeds outside any workspace with scope="all" and workspace_id=None.
        monkeypatch.chdir(outside_dir)
        rc = cli.main(["--socket-path", str(socket_path), "mastery", "--all", "--json"])
        assert rc == 0
        all_env = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        assert all_env.command == "mastery"
        assert all_env.data["scope"] == "all"
        assert all_env.data["workspace_id"] is None
        assert [row["objective_id"] for row in all_env.data["objectives"]] == [objective_id]

        # Unknown --objective-id returns NOT_FOUND (exit 5).
        rc = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "mastery",
                "--all",
                "--objective-id",
                "obj_missing",
                "--json",
            ]
        )
        assert rc == 5
        err_env = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
        assert err_env.command == "mastery"
        assert err_env.error.code == "NOT_FOUND"


def test_export_attempt_evaluation_toggle_no_rubric_and_error_cases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """export omits evaluation by default, includes it on flag, hides rubric, checks errors."""
    ws_dir = tmp_path / "study"
    ws_dir.mkdir()

    with _running_daemon(tmp_path) as socket_path:
        objective_id, assessment_id = _bootstrap_registered_assessment(
            tmp_path, ws_dir, socket_path, monkeypatch, capsys, two_questions=True
        )
        # Unknown attempt_id -> NOT_FOUND (exit 5).
        rc = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "export",
                "--attempt-id",
                "att_missing",
                "--json",
            ]
        )
        assert rc == 5
        missing_env = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
        assert missing_env.command == "export"
        assert missing_env.error.code == "NOT_FOUND"

        # Start attempt (non-terminal ACTIVE) -> INVALID_STATE_TRANSITION (exit 15).
        assert (
            cli.main(
                [
                    "--socket-path",
                    str(socket_path),
                    "session",
                    "start",
                    "--assessment-id",
                    assessment_id,
                    "--json",
                ]
            )
            == 0
        )
        attempt_id = cast(
            str, CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys)).data["attempt_id"]
        )
        rc = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "export",
                "--attempt-id",
                attempt_id,
                "--json",
            ]
        )
        assert rc == 15
        non_term_env = CliErrorEnvelope.model_validate(_parse_json_stdout(capsys))
        assert non_term_env.command == "export"
        assert non_term_env.error.code == "INVALID_STATE_TRANSITION"

        # Close early and submit evaluation.
        assert (
            cli.main(
                [
                    "--socket-path",
                    str(socket_path),
                    "session",
                    "close-early",
                    "--attempt-id",
                    attempt_id,
                    "--json",
                ]
            )
            == 0
        )
        CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        _submit_unanswered_evaluation(
            socket_path,
            attempt_id=attempt_id,
            assessment_id=assessment_id,
            objective_id=objective_id,
            monkeypatch=monkeypatch,
            capsys=capsys,
        )

        # Default export omits evaluation and has zero "rubric" key.
        rc = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "export",
                "--attempt-id",
                attempt_id,
                "--json",
            ]
        )
        assert rc == 0
        default_env = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        assert default_env.command == "export"
        _assert_no_rubric_anywhere(default_env.data)
        assert default_env.data["evaluation"] is None
        Attempt.model_validate(default_env.data["attempt"])

        # --include-evaluation includes validated Evaluation and zero "rubric" key.
        rc = cli.main(
            [
                "--socket-path",
                str(socket_path),
                "export",
                "--attempt-id",
                attempt_id,
                "--include-evaluation",
                "--json",
            ]
        )
        assert rc == 0
        incl_env = CliSuccessEnvelope.model_validate(_parse_json_stdout(capsys))
        assert incl_env.command == "export"
        _assert_no_rubric_anywhere(incl_env.data)
        Attempt.model_validate(incl_env.data["attempt"])
        evaluation = Evaluation.model_validate(incl_env.data["evaluation"])
        assert evaluation.attempt_id == attempt_id


def test_t4_commands_plain_text_output_smoke(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Plain-text (non---json) invocation exits 0 for all 8 interaction/mastery/export commands."""
    ws_dir = tmp_path / "study"
    ws_dir.mkdir()

    with _running_daemon(tmp_path) as socket_path:
        objective_id, assessment_id, attempt_id = _start_and_close_two_question_attempt(
            tmp_path, ws_dir, socket_path, monkeypatch, capsys
        )
        _submit_unanswered_evaluation(
            socket_path,
            attempt_id=attempt_id,
            assessment_id=assessment_id,
            objective_id=objective_id,
            monkeypatch=monkeypatch,
            capsys=capsys,
        )

        cases: list[tuple[list[str], list[str]]] = [
            (
                ["interaction", "show", "--attempt-id", attempt_id],
                [attempt_id, "disposition"],
            ),
            (
                ["interaction", "defer", "--attempt-id", attempt_id],
                [attempt_id, "OPEN"],
            ),
            (
                [
                    "interaction",
                    "checkpoint",
                    "--attempt-id",
                    attempt_id,
                    "--stage",
                    "OVERVIEW",
                    "--summary",
                    "Smoke test checkpoint.",
                ],
                [attempt_id, "OVERVIEW"],
            ),
            (
                ["interaction", "abandon", "--attempt-id", attempt_id],
                [attempt_id, "ABANDONED"],
            ),
            (
                ["interaction", "reopen", "--attempt-id", attempt_id],
                [attempt_id, "OPEN"],
            ),
            (
                ["interaction", "consolidate", "--attempt-id", attempt_id],
                [attempt_id, "CONSOLIDATED"],
            ),
            (
                ["mastery"],
                ["scope", "workspace"],
            ),
            (
                ["export", "--attempt-id", attempt_id, "--include-evaluation"],
                [attempt_id, "status"],
            ),
        ]
        for args, expected_substrings in cases:
            rc = cli.main(["--socket-path", str(socket_path), *args])
            assert rc == 0, f"Command {args!r} failed with rc={rc}"
            captured = capsys.readouterr()
            assert captured.out.strip()
            assert captured.err == ""
            for substring in expected_substrings:
                assert substring in captured.out, (
                    f"Expected {substring!r} in output for {args!r}, got: {captured.out!r}"
                )
            assert "rubric" not in captured.out.lower(), (
                f"Unexpected 'rubric' leaked in plain-text output for {args!r}"
            )
