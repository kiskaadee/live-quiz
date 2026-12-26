"""True subprocess E2E tests for the `lmsd` and `learningctl` console scripts."""

from __future__ import annotations

import json
import os
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from live_quiz.store.admin import provision_db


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

    def stop(self, *, timeout: float = 5.0) -> tuple[int, str, str]:
        """Send SIGTERM if still running and return `(returncode, stdout, stderr)`."""
        if self.process.poll() is None:
            self.process.send_signal(signal.SIGTERM)
        try:
            stdout, stderr = self.process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.process.kill()
            stdout, stderr = self.process.communicate(timeout=timeout)
        return self.process.returncode, stdout, stderr


@contextmanager
def _running_lmsd_subprocess(tmp_path: Path) -> Generator[_RunningDaemon]:
    """Provision a temp DB and spawn a real `lmsd` subprocess on a private UDS socket."""
    db_path = tmp_path / "lms.sqlite3"
    run_dir = tmp_path / "run"
    run_dir.mkdir(mode=0o700)
    os.chmod(run_dir, 0o700)
    socket_path = run_dir / "lmsd.sock"
    provision_db(db_path)

    lmsd_bin = _resolve_script("lmsd")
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
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    daemon = _RunningDaemon(
        process=proc,
        db_path=db_path,
        socket_path=socket_path,
        run_dir=run_dir,
    )

    try:
        deadline = time.monotonic() + 10.0
        while not socket_path.is_socket():
            if proc.poll() is not None:
                stdout, stderr = proc.communicate(timeout=2.0)
                raise AssertionError(
                    f"lmsd exited early with rc={proc.returncode} "
                    f"(stdout={stdout!r}, stderr={stderr!r})"
                )
            if time.monotonic() >= deadline:
                raise AssertionError(f"Timed out waiting for lmsd socket at {socket_path}")
            time.sleep(0.05)
        yield daemon
    finally:
        if proc.poll() is None:
            daemon.stop()


def _run_learningctl(
    args: list[str],
    *,
    cwd: Path,
    socket_path: Path | None = None,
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
    return completed.returncode, cast(dict[str, Any], parsed), completed.stderr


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


def test_e2e_daemon_and_cli_full_m1_workflow(tmp_path: Path) -> None:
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
        conn = sqlite3.connect(f"file:{daemon.db_path}?mode=ro", uri=True)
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


def test_e2e_json_argparse_error_and_sqlite_isolation(tmp_path: Path) -> None:
    """Invalid CLI args emit JSON VALIDATION_ERROR (exit 2); CLI import never loads sqlite3."""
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

    isolation = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, live_quiz.cli; assert 'sqlite3' not in sys.modules",
        ],
        capture_output=True,
        text=True,
        timeout=10.0,
        check=False,
    )
    assert isolation.returncode == 0, f"stderr={isolation.stderr!r}"
