"""Red TDD tests for live_quiz.cli (learningctl offline validate, workspace, live IPC flow)."""

from __future__ import annotations

import asyncio
import json
import os
import threading
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast

import pytest

from live_quiz import cli
from live_quiz.daemon import DaemonConfig, LmsdDaemon
from live_quiz.schemas.cli_contracts import (
    CLI_SCHEMA_VERSION,
    CliErrorEnvelope,
    CliSuccessEnvelope,
)
from live_quiz.schemas.contracts import audit_fingerprint, validate_questionnaire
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
