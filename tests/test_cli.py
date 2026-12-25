"""Red TDD tests for live_quiz.cli (learningctl offline validate, workspace, live IPC flow)."""

from __future__ import annotations

import asyncio
import json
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
    exit_code_for_error,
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

    assert exit_code == exit_code_for_error("VALIDATION_ERROR")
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

    assert exit_code == exit_code_for_error("UNSUPPORTED_SCHEMA_VERSION")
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

    assert exit_code == exit_code_for_error("VALIDATION_ERROR")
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

    assert exit_code == exit_code_for_error("WORKSPACE_NOT_FOUND")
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

    assert exit_code == exit_code_for_error("UNREGISTERED_WORKSPACE_MARKER")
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
