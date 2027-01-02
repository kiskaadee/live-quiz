"""True subprocess E2E tests for the `lmsd` and `learningctl` console scripts."""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO, cast

import pytest

from live_quiz.store.admin import provision_db

pytestmark = pytest.mark.e2e


def _resolve_script(name: str) -> Path:
    """Locate an installed console script next to the active Python executable or on PATH."""
    candidate = Path(sys.executable).parent / name
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return candidate
    found = shutil.which(name)
    if found is not None:
        return Path(found)
    raise AssertionError(f"Console script '{name}' not found next to {sys.executable} or on PATH")


@dataclass
class _RunningDaemon:
    process: subprocess.Popen[str]
    db_path: Path
    socket_path: Path
    run_dir: Path
    stdout_file: TextIO
    stderr_file: TextIO
    stopped: bool = False
    _stop_result: tuple[int, str, str] | None = None

    def stop(self, *, timeout: float = 5.0) -> tuple[int, str, str]:
        """Send SIGTERM if still running, close log files, and return `(rc, stdout, stderr)`."""
        if self.stopped and self._stop_result is not None:
            return self._stop_result
        try:
            if self.process.poll() is None:
                self.process.send_signal(signal.SIGTERM)
            try:
                rc = self.process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                self.process.kill()
                rc = self.process.wait(timeout=timeout)
            self.stdout_file.flush()
            self.stderr_file.flush()
            self.stdout_file.seek(0)
            self.stderr_file.seek(0)
            stdout_text = self.stdout_file.read()
            stderr_text = self.stderr_file.read()
        finally:
            self.stdout_file.close()
            self.stderr_file.close()
            self.stopped = True
        self._stop_result = (rc, stdout_text, stderr_text)
        return self._stop_result


@contextmanager
def _running_lmsd_subprocess(tmp_path: Path) -> Generator[_RunningDaemon]:
    """Provision a temp DB and spawn a real `lmsd` subprocess on a private UDS socket."""
    db_path = tmp_path / "lms.sqlite3"
    stdout_log = tmp_path / "lmsd.stdout.log"
    stderr_log = tmp_path / "lmsd.stderr.log"
    provision_db(db_path)

    lmsd_bin = _resolve_script("lmsd")
    with tempfile.TemporaryDirectory(prefix="lq-") as sock_tmp:
        run_dir = Path(sock_tmp) / "r"
        # Intentionally start overly permissive so the test proves lmsd tightens it to 0o700.
        run_dir.mkdir(mode=0o755)
        os.chmod(run_dir, 0o755)
        socket_path = run_dir / "s.sock"

        stdout_file = stdout_log.open("w+", encoding="utf-8")
        try:
            stderr_file = stderr_log.open("w+", encoding="utf-8")
        except BaseException:
            stdout_file.close()
            raise

        try:
            proc = subprocess.Popen(
                [
                    str(lmsd_bin),
                    "--db-path",
                    str(db_path),
                    "--socket-path",
                    str(socket_path),
                    "--http-host",
                    "127.0.0.1",
                    "--http-port",
                    "0",
                ],
                stdout=stdout_file,
                stderr=stderr_file,
                text=True,
            )
        except BaseException:
            stdout_file.close()
            stderr_file.close()
            raise

        daemon = _RunningDaemon(
            process=proc,
            db_path=db_path,
            socket_path=socket_path,
            run_dir=run_dir,
            stdout_file=stdout_file,
            stderr_file=stderr_file,
        )

        try:
            deadline = time.monotonic() + 10.0
            while True:
                if proc.poll() is not None:
                    rc, stdout, stderr = daemon.stop()
                    raise AssertionError(
                        f"lmsd exited early with rc={rc} "
                        f"(stdout={stdout!r}, stderr={stderr!r})"
                    )
                try:
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                        probe.settimeout(0.2)
                        probe.connect(str(socket_path))
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        rc, stdout, stderr = daemon.stop()
                        raise AssertionError(
                            f"Timed out waiting for lmsd socket at {socket_path} "
                            f"(rc={rc}, stdout={stdout!r}, stderr={stderr!r})"
                        ) from None
                    time.sleep(0.05)
            yield daemon
        finally:
            if not daemon.stopped:
                daemon.stop()


def _run_learningctl(
    args: list[str],
    *,
    cwd: Path,
    socket_path: Path | None = None,
    stdin_text: str | None = None,
) -> tuple[int, dict[str, Any], str]:
    """Invoke `learningctl` as a subprocess and parse its single JSON stdout envelope."""
    ctl_bin = _resolve_script("learningctl")
    cmd = [str(ctl_bin)]
    if socket_path is not None:
        cmd.extend(["--socket-path", str(socket_path)])
    cmd.append("--json")
    cmd.extend(args)

    completed = subprocess.run(
        cmd,
        cwd=cwd,
        input=stdin_text,
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
    )
    assert completed.stdout.strip(), (
        f"Expected JSON on stdout for {args!r}, got empty (stderr={completed.stderr!r})"
    )
    parsed = json.loads(completed.stdout)
    assert isinstance(parsed, dict)
    envelope = cast(dict[str, Any], parsed)
    assert envelope.get("cli_schema_version") == 1
    return completed.returncode, envelope, completed.stderr


def _write_dogfood_pair(target_dir: Path, objective_id: str) -> tuple[Path, Path]:
    """Write a 2-question dogfood `(questionnaire, rubric)` pair bound to `objective_id`."""
    questionnaire = {
        "schema_version": 1,
        "title": "live-quiz Architecture Check",
        "objectives": [objective_id],
        "timing": {"mode": "timed", "time_limit_seconds": 300},
        "questions": [
            {
                "id": "q1",
                "type": "select",
                "prompt": "How does learningctl talk to SQLite during normal commands?",
                "objectives": [objective_id],
                "selection_mode": "single",
                "options": [
                    {"id": "a", "label": "Over a private 0o600 UDS socket served by lmsd"},
                    {"id": "b", "label": "Directly via sqlite3 in the CLI process"},
                ],
            },
            {
                "id": "q2",
                "type": "select",
                "prompt": "What happens when .learning-workspace is copied to a new directory?",
                "objectives": [objective_id],
                "selection_mode": "single",
                "options": [
                    {"id": "a", "label": "It silently reuses the original workspace_id"},
                    {"id": "b", "label": "It fails closed with UNREGISTERED_WORKSPACE_MARKER"},
                ],
            },
        ],
    }
    rubric = {
        "schema_version": 1,
        "criteria": [
            {
                "criterion_id": "c1",
                "question_id": "q1",
                "objective_id": objective_id,
                "expected_answer": "a",
                "attainment_levels": {
                    "COMPLETE": "Selects private UDS IPC served by lmsd.",
                    "PARTIAL": "N/A for single choice.",
                    "INSUFFICIENT": "Selects direct SQLite access.",
                },
                "failure_modes": ["CONCEPTUAL"],
                "misconception_signatures": ["Assumes CLI opens SQLite directly"],
            },
            {
                "criterion_id": "c2",
                "question_id": "q2",
                "objective_id": objective_id,
                "expected_answer": "b",
                "attainment_levels": {
                    "COMPLETE": "Selects fail-closed UNREGISTERED_WORKSPACE_MARKER.",
                    "PARTIAL": "N/A for single choice.",
                    "INSUFFICIENT": "Expects silent aliasing.",
                },
                "failure_modes": ["CONCEPTUAL"],
                "misconception_signatures": ["Expects marker copy to alias workspace"],
            },
        ],
    }
    q_path = target_dir / "questionnaire.json"
    r_path = target_dir / "rubric.json"
    q_path.write_text(json.dumps(questionnaire, indent=2), encoding="utf-8")
    r_path.write_text(json.dumps(rubric, indent=2), encoding="utf-8")
    return q_path, r_path


def test_e2e_m1_workspace_to_registration_lifecycle(tmp_path: Path) -> None:
    """Exercise real lmsd + learningctl subprocesses end to end through registration and stop."""
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    fixtures_dir = tmp_path / "fixtures"
    fixtures_dir.mkdir()

    with _running_lmsd_subprocess(tmp_path) as daemon:
        assert stat.S_IMODE(daemon.run_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(daemon.socket_path.stat().st_mode) == 0o600

        rc, init_env, err = _run_learningctl(
            ["init", "--name", "e2e-ws"],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0
        assert err == ""
        assert init_env["ok"] is True
        assert init_env["data"]["created"] is True
        workspace_id = init_env["data"]["workspace_id"]
        assert (ws_dir / ".learning-workspace").is_file()

        rc, init_again_env, err = _run_learningctl(
            ["init"],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0
        assert err == ""
        assert init_again_env["data"]["created"] is False
        assert init_again_env["data"]["workspace_id"] == workspace_id

        rc, comp_env, err = _run_learningctl(
            ["catalog", "add-competency", "--title", "Local LMS Architecture"],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0
        assert err == ""
        assert comp_env["data"]["description"] == ""
        competency_id = comp_env["data"]["competency_id"]

        rc, obj_env, err = _run_learningctl(
            [
                "catalog",
                "add-objective",
                "--title",
                "CLI Isolation",
                "--evidence",
                "Explain UDS boundary",
                "--competency-id",
                competency_id,
            ],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0
        assert err == ""
        objective_id = obj_env["data"]["objective_id"]

        rc, match_env, err = _run_learningctl(
            ["catalog", "search", "--query", "CLI Isolation"],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0
        assert err == ""
        assert [row["objective_id"] for row in match_env["data"]["objectives"]] == [objective_id]

        rc, search_env, err = _run_learningctl(
            ["catalog", "search", "--query", "%"],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0
        assert err == ""
        assert search_env["data"]["competencies"] == []
        assert search_env["data"]["objectives"] == []

        rc, obs_env, err = _run_learningctl(
            [
                "observe",
                "--objective-id",
                objective_id,
                "--kind",
                "EXPLORED",
                "--note",
                "Reviewed ADR-0010",
            ],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0
        assert err == ""
        assert obs_env["data"]["objective_id"] == objective_id

        q_path, r_path = _write_dogfood_pair(fixtures_dir, objective_id)

        # Offline validate runs with zero --socket-path / daemon dependency.
        rc, val_env, err = _run_learningctl(
            ["validate", "--questionnaire", str(q_path), "--rubric", str(r_path)],
            cwd=ws_dir,
            socket_path=None,
        )
        assert rc == 0
        assert err == ""
        assert val_env["data"]["valid"] is True
        assert val_env["data"]["rubric_validated"] is True
        fingerprint = val_env["data"]["audit_fingerprint"]
        assert isinstance(fingerprint, str)
        assert len(fingerprint) == 64
        assert all(c in "0123456789abcdef" for c in fingerprint)

        rc, reg_env, err = _run_learningctl(
            [
                "assessment",
                "register",
                "--questionnaire",
                str(q_path),
                "--rubric",
                str(r_path),
            ],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0
        assert err == ""
        assert reg_env["data"]["status"] == "AVAILABLE"
        assert reg_env["data"]["audit_fingerprint"] == fingerprint
        assessment_id = reg_env["data"]["assessment_id"]

        rc, list_env, err = _run_learningctl(
            ["assessment", "list"],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0
        assert err == ""
        assert [row["assessment_id"] for row in list_env["data"]["assessments"]] == [assessment_id]

        rc, status_env, err = _run_learningctl(
            ["status"],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0
        assert err == ""
        assert status_env["data"]["scope"] == "workspace"
        assert status_env["data"]["workspace_id"] == workspace_id

        # Secondary read-only SQLite URI verification confirms persisted truth.
        conn = sqlite3.connect(f"{daemon.db_path.as_uri()}?mode=ro", uri=True)
        try:
            counts = {
                table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                for table in (
                    "workspaces",
                    "competencies",
                    "objectives",
                    "observations",
                    "assessments",
                )
            }
        finally:
            conn.close()
        assert counts == {
            "workspaces": 1,
            "competencies": 1,
            "objectives": 1,
            "observations": 1,
            "assessments": 1,
        }

        stop_rc, _stdout, stop_stderr = daemon.stop()
        assert stop_rc == 0
        assert stop_stderr == ""
        assert not daemon.socket_path.exists()


def test_e2e_session_to_evaluation_lifecycle(tmp_path: Path) -> None:
    """Exercise real lmsd + learningctl subprocesses through session and evaluation lifecycle."""
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    fixtures_dir = tmp_path / "fixtures"
    fixtures_dir.mkdir()

    with _running_lmsd_subprocess(tmp_path) as daemon:
        rc, init_env, err = _run_learningctl(
            ["init", "--name", "session-e2e"],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0 and err == "" and init_env["ok"] is True

        rc, comp_env, err = _run_learningctl(
            ["catalog", "add-competency", "--title", "Session Isolation"],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0 and err == ""
        competency_id = comp_env["data"]["competency_id"]

        rc, obj_env, err = _run_learningctl(
            [
                "catalog",
                "add-objective",
                "--title",
                "Rubric Gate",
                "--evidence",
                "Explain why rubrics stay hidden until terminal state.",
                "--competency-id",
                competency_id,
            ],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0 and err == ""
        objective_id = obj_env["data"]["objective_id"]

        q_path, r_path = _write_dogfood_pair(fixtures_dir, objective_id)
        rc, reg_env, err = _run_learningctl(
            [
                "assessment",
                "register",
                "--questionnaire",
                str(q_path),
                "--rubric",
                str(r_path),
            ],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0 and err == ""
        assessment_id = reg_env["data"]["assessment_id"]

        rc, start_env, err = _run_learningctl(
            ["session", "start", "--assessment-id", assessment_id],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0 and err == ""
        assert start_env["command"] == "session start"
        assert start_env["data"]["status"] == "ACTIVE"
        attempt_id = start_env["data"]["attempt_id"]
        first_launch_url = start_env["data"]["launch_url"]
        assert "/session/bootstrap?token=" in first_launch_url

        rc, blocked_active, err = _run_learningctl(
            ["evaluate", "fetch", "--attempt-id", attempt_id],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 7 and err == ""
        assert blocked_active["ok"] is False
        assert blocked_active["error"]["code"] == "RUBRIC_ACCESS_BLOCKED"

        rc, pause_env, err = _run_learningctl(
            ["session", "pause", "--attempt-id", attempt_id],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0 and err == ""
        assert pause_env["data"]["status"] == "PAUSED"

        rc, blocked_paused, err = _run_learningctl(
            ["evaluate", "fetch", "--attempt-id", attempt_id],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 7 and err == ""
        assert blocked_paused["ok"] is False
        assert blocked_paused["error"]["code"] == "RUBRIC_ACCESS_BLOCKED"

        rc, resume_env, err = _run_learningctl(
            ["session", "resume", "--attempt-id", attempt_id],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0 and err == ""
        assert resume_env["data"]["status"] == "ACTIVE"
        assert resume_env["data"]["launch_url"] != first_launch_url

        rc, close_env, err = _run_learningctl(
            ["session", "close-early", "--attempt-id", attempt_id],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0 and err == ""
        assert close_env["data"]["status"] == "CLOSED_EARLY"

        rc, fetch_env, err = _run_learningctl(
            ["evaluate", "fetch", "--attempt-id", attempt_id],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0 and err == ""
        assert fetch_env["data"]["attempt"]["attempt_id"] == attempt_id
        assert fetch_env["data"]["attempt"]["status"] == "CLOSED_EARLY"
        assert len(fetch_env["data"]["rubric"]["criteria"]) == 2

        criterion_results: list[dict[str, Any]] = [
            {
                "criterion_id": "c1",
                "question_id": "q1",
                "objective_id": objective_id,
                "response_status": "UNANSWERED",
                "attainment": "NO_EVIDENCE",
                "draft_provenance_disclosed": False,
                "failure_mode": None,
                "misconception_hypothesis": None,
                "confidence": None,
                "debrief_probes": ["How does learningctl communicate with SQLite?"],
            },
            {
                "criterion_id": "c2",
                "question_id": "q2",
                "objective_id": objective_id,
                "response_status": "UNANSWERED",
                "attainment": "NO_EVIDENCE",
                "draft_provenance_disclosed": False,
                "failure_mode": None,
                "misconception_hypothesis": None,
                "confidence": None,
                "debrief_probes": ["Why must copied workspace markers fail closed?"],
            },
        ]
        evaluation: dict[str, Any] = {
            "attempt_id": attempt_id,
            "assessment_id": assessment_id,
            "schema_version": 1,
            "criterion_results": criterion_results,
        }
        eval_path = fixtures_dir / "evaluation.json"
        eval_path.write_text(json.dumps(evaluation, indent=2), encoding="utf-8")

        rc, submit_env, err = _run_learningctl(
            [
                "evaluate",
                "submit",
                "--attempt-id",
                attempt_id,
                "--evaluation",
                str(eval_path),
            ],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0 and err == ""
        assert submit_env["data"]["attempt_id"] == attempt_id
        assert submit_env["data"]["idempotent"] is False

        reordered_eval: dict[str, Any] = {
            **evaluation,
            "criterion_results": list(reversed(criterion_results)),
        }
        rc, retry_env, err = _run_learningctl(
            ["evaluate", "submit", "--attempt-id", attempt_id, "--evaluation", "-"],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
            stdin_text=json.dumps(reordered_eval),
        )
        assert rc == 0 and err == ""
        assert retry_env["data"]["attempt_id"] == attempt_id
        assert retry_env["data"]["idempotent"] is True
        assert retry_env["data"]["evaluation_id"] == submit_env["data"]["evaluation_id"]
        assert retry_env["data"]["created_at"] == submit_env["data"]["created_at"]

        conflict_eval: dict[str, Any] = {
            **evaluation,
            "criterion_results": [
                {
                    **criterion_results[0],
                    "debrief_probes": ["Conflicting probe question."],
                },
                criterion_results[1],
            ],
        }
        rc, conflict_env, err = _run_learningctl(
            ["evaluate", "submit", "--attempt-id", attempt_id, "--evaluation", "-"],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
            stdin_text=json.dumps(conflict_eval),
        )
        assert rc == 8 and err == ""
        assert conflict_env["ok"] is False
        assert conflict_env["error"]["code"] == "CONFLICT_EVALUATION_MISMATCH"

        stop_rc, _stdout, stop_stderr = daemon.stop()
        assert stop_rc == 0
        assert stop_stderr == ""
        assert not daemon.socket_path.exists()


def test_e2e_copied_workspace_marker_fails_closed(tmp_path: Path) -> None:
    """Copying .learning-workspace to another dir fails closed with exit 4 and recovery details."""
    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()

    with _running_lmsd_subprocess(tmp_path) as daemon:
        rc, init_a, _err = _run_learningctl(
            ["init", "--name", "ws-a"],
            cwd=ws_a,
            socket_path=daemon.socket_path,
        )
        assert rc == 0
        ws_a_id = init_a["data"]["workspace_id"]

        marker_bytes = (ws_a / ".learning-workspace").read_bytes()
        copied_marker = ws_b / ".learning-workspace"
        copied_marker.write_bytes(marker_bytes)

        rc, err_env, err = _run_learningctl(
            ["init"],
            cwd=ws_b,
            socket_path=daemon.socket_path,
        )
        assert rc == 4
        assert err == ""
        assert err_env["ok"] is False
        assert err_env["error"]["code"] == "UNREGISTERED_WORKSPACE_MARKER"
        details = err_env["error"]["details"]
        assert details["workspace_id"] == ws_a_id
        assert details["registered_root_path"] == str(ws_a.resolve())
        assert details["current_root_path"] == str(ws_b.resolve())
        assert details["resolution"]
        assert copied_marker.read_bytes() == marker_bytes


def test_learningctl_json_argparse_error_returns_validation_error(tmp_path: Path) -> None:
    """Invalid CLI args emit JSON VALIDATION_ERROR with exit code 2."""
    rc, err_env, err = _run_learningctl(
        ["status", "--bogus"],
        cwd=tmp_path,
        socket_path=None,
    )
    assert rc == 2
    assert err == ""
    assert err_env["ok"] is False
    assert err_env["command"] == "status"
    assert err_env["error"]["code"] == "VALIDATION_ERROR"


def test_learningctl_cli_execution_does_not_load_sqlite3() -> None:
    """Executing a learningctl command path never imports sqlite3."""
    script = (
        "import sys\n"
        "from live_quiz.cli import main\n"
        "try:\n"
        "    rc = main(['--json', 'status', '--bogus'])\n"
        "except SystemExit as exc:\n"
        "    rc = exc.code if isinstance(exc.code, int) else 1\n"
        "assert 'sqlite3' not in sys.modules, 'sqlite3 was loaded during CLI execution'\n"
        "raise SystemExit(rc)\n"
    )
    isolation = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=10.0,
        check=False,
    )
    assert isolation.returncode == 2, (
        f"rc={isolation.returncode}, stdout={isolation.stdout!r}, stderr={isolation.stderr!r}"
    )


def _assert_no_rubric_anywhere(value: Any) -> None:
    if isinstance(value, dict):
        for key, item in cast(dict[Any, Any], value).items():
            assert key != "rubric", f"Unexpected 'rubric' key found in export payload: {key!r}"
            _assert_no_rubric_anywhere(item)
    elif isinstance(value, list):
        for item in cast(list[Any], value):
            _assert_no_rubric_anywhere(item)


def test_e2e_full_debrief_abandon_reopen_consolidate_mastery_export(tmp_path: Path) -> None:
    """Exercise full T4 lifecycle via real lmsd and learningctl subprocesses."""
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    fixtures_dir = tmp_path / "fixtures"
    fixtures_dir.mkdir()

    with _running_lmsd_subprocess(tmp_path) as daemon:
        rc, init_env, err = _run_learningctl(
            ["init", "--name", "t4-e2e"],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0 and err == "" and init_env["ok"] is True

        rc, comp_env, err = _run_learningctl(
            ["catalog", "add-competency", "--title", "Post-Attempt Debrief"],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0 and err == ""
        competency_id = comp_env["data"]["competency_id"]

        rc, obj_env, err = _run_learningctl(
            [
                "catalog",
                "add-objective",
                "--title",
                "Consolidated Mastery Boundary",
                "--evidence",
                "Explain why only consolidated interactions enter mastery.",
                "--competency-id",
                competency_id,
            ],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0 and err == ""
        consolidated_obj_id = obj_env["data"]["objective_id"]

        # Second objective receives only a standalone observe and must be excluded from mastery.
        rc, obs_obj_env, err = _run_learningctl(
            [
                "catalog",
                "add-objective",
                "--title",
                "Observed Only Objective",
                "--evidence",
                "Standalone observation without assessment consolidation.",
                "--competency-id",
                competency_id,
            ],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0 and err == ""
        observed_only_obj_id = obs_obj_env["data"]["objective_id"]

        rc, obs_env, err = _run_learningctl(
            [
                "observe",
                "--objective-id",
                observed_only_obj_id,
                "--kind",
                "EXPLORED",
                "--note",
                "Standalone tutoring dialogue note",
            ],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0 and err == "" and obs_env["ok"] is True

        q_path, r_path = _write_dogfood_pair(fixtures_dir, consolidated_obj_id)
        rc, reg_env, err = _run_learningctl(
            [
                "assessment",
                "register",
                "--questionnaire",
                str(q_path),
                "--rubric",
                str(r_path),
            ],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0 and err == ""
        assessment_id = reg_env["data"]["assessment_id"]

        rc, start_env, err = _run_learningctl(
            ["session", "start", "--assessment-id", assessment_id],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0 and err == ""
        attempt_id = start_env["data"]["attempt_id"]

        rc, close_env, err = _run_learningctl(
            ["session", "close-early", "--attempt-id", attempt_id],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0 and err == "" and close_env["data"]["status"] == "CLOSED_EARLY"

        rc, fetch_env, err = _run_learningctl(
            ["evaluate", "fetch", "--attempt-id", attempt_id],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0 and err == ""
        assert len(fetch_env["data"]["rubric"]["criteria"]) == 2

        evaluation: dict[str, Any] = {
            "attempt_id": attempt_id,
            "assessment_id": assessment_id,
            "schema_version": 1,
            "criterion_results": [
                {
                    "criterion_id": "c1",
                    "question_id": "q1",
                    "objective_id": consolidated_obj_id,
                    "response_status": "UNANSWERED",
                    "attainment": "NO_EVIDENCE",
                    "draft_provenance_disclosed": False,
                    "failure_mode": None,
                    "misconception_hypothesis": None,
                    "confidence": None,
                    "debrief_probes": ["How does learningctl talk to SQLite?"],
                },
                {
                    "criterion_id": "c2",
                    "question_id": "q2",
                    "objective_id": consolidated_obj_id,
                    "response_status": "UNANSWERED",
                    "attainment": "NO_EVIDENCE",
                    "draft_provenance_disclosed": False,
                    "failure_mode": None,
                    "misconception_hypothesis": None,
                    "confidence": None,
                    "debrief_probes": ["What happens when .learning-workspace is copied?"],
                },
            ],
        }
        rc, submit_env, err = _run_learningctl(
            ["evaluate", "submit", "--attempt-id", attempt_id, "--evaluation", "-"],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
            stdin_text=json.dumps(evaluation),
        )
        assert rc == 0 and err == "" and submit_env["data"]["idempotent"] is False

        rc, show_env, err = _run_learningctl(
            ["interaction", "show", "--attempt-id", attempt_id],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0 and err == ""
        assert show_env["command"] == "interaction show"
        assert show_env["data"]["interaction"]["disposition"] == "OPEN"
        assert show_env["data"]["interaction"]["sub_phase"] == "awaiting_debrief"
        assert show_env["data"]["evaluation"]["attempt_id"] == attempt_id

        rc, defer_env, err = _run_learningctl(
            ["interaction", "defer", "--attempt-id", attempt_id],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0 and err == ""
        assert defer_env["command"] == "interaction defer"
        assert defer_env["data"]["disposition"] == "OPEN"
        assert defer_env["data"]["deferred_at"] is not None

        rc, cp_env, err = _run_learningctl(
            [
                "interaction",
                "checkpoint",
                "--attempt-id",
                attempt_id,
                "--stage",
                "OVERVIEW",
                "--summary",
                "Identified key concepts to review.",
                "--open-probe",
                "Why is the CLI denied direct DB access?",
                "--open-probe",
                "Why must marker copies fail closed?",
            ],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0 and err == ""
        assert cp_env["command"] == "interaction checkpoint"
        assert cp_env["data"]["stage"] == "OVERVIEW"
        assert cp_env["data"]["summary"] == "Identified key concepts to review."
        assert cp_env["data"]["open_probes"] == [
            "Why is the CLI denied direct DB access?",
            "Why must marker copies fail closed?",
        ]

        rc, abandon_env, err = _run_learningctl(
            [
                "interaction",
                "abandon",
                "--attempt-id",
                attempt_id,
                "--reason",
                "Pausing debrief until tomorrow",
            ],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0 and err == ""
        assert abandon_env["command"] == "interaction abandon"
        assert abandon_env["data"]["disposition"] == "ABANDONED"
        assert abandon_env["data"]["reason"] == "Pausing debrief until tomorrow"
        assert abandon_env["data"]["deferred_at"] is None
        assert abandon_env["data"]["abandoned_at"] is not None

        # Hidden from default status, visible with --include-abandoned.
        rc, hidden_status, err = _run_learningctl(
            ["status"],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0 and err == ""
        assert hidden_status["data"]["interactions"] == []

        rc, shown_status, err = _run_learningctl(
            ["status", "--include-abandoned"],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0 and err == ""
        assert [i["attempt_id"] for i in shown_status["data"]["interactions"]] == [attempt_id]
        assert shown_status["data"]["interactions"][0]["disposition"] == "ABANDONED"

        rc, reopen_env, err = _run_learningctl(
            ["interaction", "reopen", "--attempt-id", attempt_id],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0 and err == ""
        assert reopen_env["command"] == "interaction reopen"
        assert reopen_env["data"]["disposition"] == "OPEN"
        assert reopen_env["data"]["sub_phase"] == "awaiting_debrief"
        assert reopen_env["data"]["abandoned_at"] is None
        assert reopen_env["data"]["deferred_at"] is None

        obs_batch = {
            "observations": [
                {
                    "objective_id": consolidated_obj_id,
                    "kind": "PRACTICED",
                    "note": "Explained UDS boundary during debrief",
                }
            ]
        }
        rc, cons_env, err = _run_learningctl(
            [
                "interaction",
                "consolidate",
                "--attempt-id",
                attempt_id,
                "--observations",
                "-",
            ],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
            stdin_text=json.dumps(obs_batch),
        )
        assert rc == 0 and err == ""
        assert cons_env["command"] == "interaction consolidate"
        assert cons_env["data"]["attempt_id"] == attempt_id
        assert cons_env["data"]["assessment_id"] == assessment_id
        assert cons_env["data"]["status"] == "CONSOLIDATED"
        assert cons_env["data"]["consolidated_at"] is not None

        # Idempotent retry returns exit 0 and ALREADY_CONSOLIDATED.
        rc, retry_env, err = _run_learningctl(
            ["interaction", "consolidate", "--attempt-id", attempt_id],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0 and err == ""
        assert retry_env["command"] == "interaction consolidate"
        assert retry_env["data"]["status"] == "ALREADY_CONSOLIDATED"
        assert retry_env["data"]["consolidated_at"] == cons_env["data"]["consolidated_at"]

        # Mastery contains consolidated objective and excludes standalone observed-only objective.
        rc, mastery_env, err = _run_learningctl(
            ["mastery"],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0 and err == ""
        assert mastery_env["command"] == "mastery"
        assert mastery_env["data"]["scope"] == "workspace"
        mastery_obj_ids = [row["objective_id"] for row in mastery_env["data"]["objectives"]]
        assert mastery_obj_ids == [consolidated_obj_id]
        assert observed_only_obj_id not in mastery_obj_ids
        mastery_row = mastery_env["data"]["objectives"][0]
        assert mastery_row["consolidated_attempt_count"] == 1
        assert mastery_row["latest_attainment"] == "NO_EVIDENCE"
        assert mastery_row["latest_consolidated_at"] == cons_env["data"]["consolidated_at"]
        assert (
            mastery_row["evidence_history"][0]["evaluation_id"]
            == submit_env["data"]["evaluation_id"]
        )

        # Export includes attempt and evaluation with zero rubric key.
        rc, export_env, err = _run_learningctl(
            ["export", "--attempt-id", attempt_id, "--include-evaluation"],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        assert rc == 0 and err == ""
        assert export_env["command"] == "export"
        _assert_no_rubric_anywhere(export_env["data"])
        assert export_env["data"]["attempt"]["attempt_id"] == attempt_id
        assert export_env["data"]["attempt"]["status"] == "CLOSED_EARLY"
        assert export_env["data"]["evaluation"]["attempt_id"] == attempt_id

        # Read-only SQLite URI verification of durable persistence.
        ro_conn = sqlite3.connect(f"{daemon.db_path.as_uri()}?mode=ro", uri=True)
        try:
            obs_rows = ro_conn.execute(
                "SELECT objective_id, kind, note FROM observations ORDER BY objective_id"
            ).fetchall()
            cons_count = ro_conn.execute(
                "SELECT COUNT(*) FROM consolidated_interactions WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()[0]
            ev_count = ro_conn.execute(
                """
                SELECT COUNT(*)
                FROM consolidated_objective_evidence coe
                JOIN consolidated_interactions ci
                  ON ci.consolidation_id = coe.consolidation_id
                WHERE ci.attempt_id = ?
                """,
                (attempt_id,),
            ).fetchone()[0]
            disp_row = ro_conn.execute(
                "SELECT disposition FROM interactions WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
        finally:
            ro_conn.close()
        assert len(obs_rows) == 2
        assert (
            consolidated_obj_id,
            "PRACTICED",
            "Explained UDS boundary during debrief",
        ) in obs_rows
        assert (
            observed_only_obj_id,
            "EXPLORED",
            "Standalone tutoring dialogue note",
        ) in obs_rows
        assert cons_count == 1
        assert ev_count >= 1
        assert disp_row == ("CONSOLIDATED",)

        stop_rc, _stdout, stop_stderr = daemon.stop()
        assert stop_rc == 0
        assert stop_stderr == ""
        assert not daemon.socket_path.exists()
