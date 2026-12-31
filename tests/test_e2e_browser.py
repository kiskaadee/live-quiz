"""Headless Playwright browser E2E tests against a live `lmsd` subprocess."""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO, cast
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import ConsoleMessage, Request, expect, sync_playwright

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
    """Provision a temp DB and spawn a real `lmsd` subprocess on loopback HTTP + private UDS."""
    db_path = tmp_path / "lms.sqlite3"
    stdout_log = tmp_path / "lmsd.stdout.log"
    stderr_log = tmp_path / "lmsd.stderr.log"
    provision_db(db_path)

    lmsd_bin = _resolve_script("lmsd")
    with tempfile.TemporaryDirectory(prefix="lq-") as sock_tmp:
        run_dir = Path(sock_tmp) / "r"
        run_dir.mkdir(mode=0o700)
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
    socket_path: Path,
) -> dict[str, Any]:
    """Invoke `learningctl --json`, assert exit code 0, and return the parsed envelope."""
    ctl_bin = _resolve_script("learningctl")
    cmd = [str(ctl_bin), "--socket-path", str(socket_path), "--json", *args]
    completed = subprocess.run(
        cmd,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
    )
    assert completed.returncode == 0, (
        f"learningctl {args!r} failed with rc={completed.returncode}: "
        f"stdout={completed.stdout!r}, stderr={completed.stderr!r}"
    )
    assert completed.stderr == "", f"Unexpected stderr for {args!r}: {completed.stderr!r}"
    parsed = json.loads(completed.stdout)
    assert isinstance(parsed, dict)
    envelope = cast(dict[str, Any], parsed)
    assert envelope.get("ok") is True, f"Expected ok=True for {args!r}, got {envelope!r}"
    return envelope


def _bootstrap_workspace(
    daemon: _RunningDaemon,
    ws_dir: Path,
    *,
    workspace_name: str,
    objective_title: str,
) -> str:
    """Initialize a workspace, competency, and objective; return the created `objective_id`."""
    _run_learningctl(["init", "--name", workspace_name], cwd=ws_dir, socket_path=daemon.socket_path)
    comp_env = _run_learningctl(
        ["catalog", "add-competency", "--title", "Browser E2E Security"],
        cwd=ws_dir,
        socket_path=daemon.socket_path,
    )
    competency_id = str(comp_env["data"]["competency_id"])
    obj_env = _run_learningctl(
        [
            "catalog",
            "add-objective",
            "--title",
            objective_title,
            "--evidence",
            "Verify browser isolation, rendering, and submission flow.",
            "--competency-id",
            competency_id,
        ],
        cwd=ws_dir,
        socket_path=daemon.socket_path,
    )
    return str(obj_env["data"]["objective_id"])


def _register_and_start_session(
    daemon: _RunningDaemon,
    ws_dir: Path,
    fixtures_dir: Path,
    questionnaire: dict[str, Any],
    rubric: dict[str, Any],
) -> tuple[str, str]:
    """Write `(Q, R)` fixtures, register assessment, start session; return `(attempt_id, url)`."""
    q_path = fixtures_dir / "questionnaire.json"
    r_path = fixtures_dir / "rubric.json"
    q_path.write_text(json.dumps(questionnaire, indent=2), encoding="utf-8")
    r_path.write_text(json.dumps(rubric, indent=2), encoding="utf-8")

    reg_env = _run_learningctl(
        ["assessment", "register", "--questionnaire", str(q_path), "--rubric", str(r_path)],
        cwd=ws_dir,
        socket_path=daemon.socket_path,
    )
    assessment_id = str(reg_env["data"]["assessment_id"])
    start_env = _run_learningctl(
        ["session", "start", "--assessment-id", assessment_id],
        cwd=ws_dir,
        socket_path=daemon.socket_path,
    )
    attempt_id = str(start_env["data"]["attempt_id"])
    launch_url = str(start_env["data"]["launch_url"])
    return attempt_id, launch_url


def _origin_of(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def _make_criterion(
    criterion_id: str,
    question_id: str,
    objective_id: str,
    expected_answer: str,
) -> dict[str, Any]:
    return {
        "criterion_id": criterion_id,
        "question_id": question_id,
        "objective_id": objective_id,
        "expected_answer": expected_answer,
        "attainment_levels": {
            "COMPLETE": "Matches expected answer.",
            "PARTIAL": "Partially matches expected answer.",
            "INSUFFICIENT": "Does not match expected answer.",
        },
        "failure_modes": ["CONCEPTUAL"],
        "misconception_signatures": ["Incorrect model"],
    }


def _assert_dist_built() -> None:
    dist_index = (
        Path(__file__).resolve().parents[1] / "src" / "live_quiz" / "web" / "dist" / "index.html"
    )
    assert dist_index.is_file(), (
        f"Built SPA not found at {dist_index}. Run `npm --prefix web run build` first."
    )


def test_browser_csp_zero_external_requests_and_xss_sanitization(tmp_path: Path) -> None:
    """Enforce zero external requests, zero CSP errors, XSS stripping, KaTeX, and static code."""
    _assert_dist_built()
    ws_dir = tmp_path / "ws"
    fixtures_dir = tmp_path / "fixtures"
    ws_dir.mkdir()
    fixtures_dir.mkdir()

    with _running_lmsd_subprocess(tmp_path) as daemon:
        objective_id = _bootstrap_workspace(
            daemon,
            ws_dir,
            workspace_name="browser-sec-ws",
            objective_title="CSP and XSS Sanitization",
        )

        title = "Security & Rich Content Verification"
        xss_stimulus = (
            "Untrusted payloads:\n\n"
            "<script>window.__xss=1</script>\n\n"
            '<img src=x onerror="window.__xss=2">\n\n'
            "[click](javascript:window.__xss=3)\n\n"
            "$$E = mc^2$$\n\n"
            "```mermaid\n"
            "graph TD;\n"
            '  A["<b>hi</b>"] --> B;\n'
            '  click A "javascript:window.__xss=4"\n'
            "```\n"
        )
        preamble = "def helper(x: int) -> int:\n    return x + 1\n"
        questionnaire: dict[str, Any] = {
            "schema_version": 1,
            "title": title,
            "objectives": [objective_id],
            "timing": {"mode": "timed", "time_limit_seconds": 300},
            "questions": [
                {
                    "id": "q_sec",
                    "type": "code",
                    "stimulus": xss_stimulus,
                    "prompt": "Implement `compute(n)` using `helper` without running code.",
                    "objectives": [objective_id],
                    "language": "python",
                    "read_only_preamble": preamble,
                    "initial_buffer": "def compute(n: int) -> int:\n    return helper(n)\n",
                }
            ],
        }
        rubric: dict[str, Any] = {
            "schema_version": 1,
            "criteria": [
                _make_criterion("c_sec", "q_sec", objective_id, "Calls helper(n)"),
            ],
        }

        _attempt_id, launch_url = _register_and_start_session(
            daemon, ws_dir, fixtures_dir, questionnaire, rubric
        )
        origin = _origin_of(launch_url)
        allowed_prefix = f"{origin}/"

        external_requests: list[str] = []
        csp_errors: list[str] = []

        def on_request(request: Request) -> None:
            url = request.url
            if (
                not url.startswith(allowed_prefix)
                and not url.startswith("data:")
                and not url.startswith("blob:")
            ):
                external_requests.append(url)

        def on_console(message: ConsoleMessage) -> None:
            if message.type == "error":
                lowered = message.text.lower()
                if (
                    "content security policy" in lowered
                    or "content-security-policy" in lowered
                    or "csp" in lowered
                ):
                    csp_errors.append(message.text)

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.on("request", on_request)
                page.on("console", on_console)

                page.goto(launch_url, wait_until="networkidle")

                # URL must be scrubbed after one-time token bootstrap.
                assert page.url == f"{origin}/", f"Token not scrubbed from URL: {page.url}"
                assert "token=" not in page.url

                # Quiz title rendered.
                expect(page.get_by_role("heading", name=title)).to_be_visible()

                # Wait deterministically for Mermaid SVG rendering (strict mode).
                rich_containers = page.locator('[data-testid="rich-content"]')
                expect(rich_containers.first).to_be_visible()
                mermaid_svg = rich_containers.locator(".mermaid-diagram svg")
                expect(mermaid_svg.first).to_be_visible()

                # Zero external requests and zero CSP violation console errors (AC-SEC-06).
                assert external_requests == [], f"External requests detected: {external_requests}"
                assert csp_errors == [], f"CSP console errors detected: {csp_errors}"

                # Zero XSS execution across Markdown, img onerror, javascript: link, and Mermaid.
                xss_value: Any = page.evaluate("() => window.__xss")
                assert xss_value is None, f"XSS executed! window.__xss={xss_value!r}"

                # <script> and active attributes must be absent inside rich-content containers.
                assert rich_containers.count() >= 1
                assert rich_containers.locator("script").count() == 0
                assert rich_containers.locator("[onerror]").count() == 0

                # KaTeX display math rendered.
                expect(rich_containers.locator(".katex").first).to_be_visible()

                # Mermaid diagram must be sanitized unconditionally.
                mermaid_container = rich_containers.locator(".mermaid-diagram")
                assert mermaid_container.locator("script").count() == 0
                assert mermaid_container.locator("[onerror]").count() == 0
                assert mermaid_container.locator("[onclick]").count() == 0
                assert mermaid_container.locator('a[href^="javascript:"]').count() == 0

                # CodeMirror editor rendered with preamble visible and zero Run/Execute buttons.
                expect(page.locator(".cm-editor").first).to_be_visible()
                expect(page.locator(".code-preamble-block")).to_contain_text("def helper")
                run_or_exec_buttons = page.get_by_role(
                    "button", name=re.compile(r"\b(run|execute)\b", re.IGNORECASE)
                )
                assert run_or_exec_buttons.count() == 0, (
                    "Found forbidden Run/Execute button in static code editor (AC-SEC-07)"
                )
            finally:
                browser.close()


def test_browser_full_quiz_primitives_autosave_confirm_and_submit(tmp_path: Path) -> None:
    """Exercise all 4 question primitives through DRAFT autosave, reload, confirm, and submit."""
    _assert_dist_built()
    ws_dir = tmp_path / "ws"
    fixtures_dir = tmp_path / "fixtures"
    ws_dir.mkdir()
    fixtures_dir.mkdir()

    with _running_lmsd_subprocess(tmp_path) as daemon:
        objective_id = _bootstrap_workspace(
            daemon,
            ws_dir,
            workspace_name="browser-flow-ws",
            objective_title="Full Primitive Flow",
        )

        questionnaire: dict[str, Any] = {
            "schema_version": 1,
            "title": "All Primitives End-to-End",
            "objectives": [objective_id],
            "timing": {"mode": "timed", "time_limit_seconds": 600},
            "questions": [
                {
                    "id": "q_select_single",
                    "type": "select",
                    "prompt": "Pick one IPC transport.",
                    "objectives": [objective_id],
                    "selection_mode": "single",
                    "options": [
                        {"id": "uds", "label": "Unix domain socket"},
                        {"id": "tcp", "label": "Public TCP port"},
                    ],
                },
                {
                    "id": "q_select_multi",
                    "type": "select",
                    "prompt": "Select valid session properties.",
                    "objectives": [objective_id],
                    "selection_mode": "multiple",
                    "options": [
                        {"id": "httponly", "label": "HttpOnly cookie"},
                        {"id": "samesite", "label": "SameSite=Strict"},
                    ],
                },
                {
                    "id": "q_text",
                    "type": "text",
                    "prompt": "Explain why rubrics stay hidden during an active session.",
                    "objectives": [objective_id],
                    "multiline": True,
                    "placeholder": "Type explanation...",
                },
                {
                    "id": "q_code",
                    "type": "code",
                    "prompt": "Edit the Python buffer.",
                    "objectives": [objective_id],
                    "language": "python",
                    "read_only_preamble": "# preamble\n",
                    "initial_buffer": "def solve():\n    return 0\n",
                },
                {
                    "id": "q_map_order",
                    "type": "mapping",
                    "prompt": "Order the lifecycle stages.",
                    "objectives": [objective_id],
                    "mapping_mode": "order",
                    "items": [
                        {"id": "bootstrap", "label": "Bootstrap"},
                        {"id": "submit", "label": "Submit"},
                    ],
                },
                {
                    "id": "q_map_assoc",
                    "type": "mapping",
                    "prompt": "Match each component to its role.",
                    "objectives": [objective_id],
                    "mapping_mode": "associate",
                    "items": [
                        {"id": "lmsd", "label": "lmsd"},
                        {"id": "ctl", "label": "learningctl"},
                    ],
                    "targets": [
                        {"id": "daemon", "label": "Single writer daemon"},
                        {"id": "cli", "label": "Narrow CLI client"},
                    ],
                },
            ],
        }
        rubric: dict[str, Any] = {
            "schema_version": 1,
            "criteria": [
                _make_criterion("c1", "q_select_single", objective_id, "uds"),
                _make_criterion("c2", "q_select_multi", objective_id, "httponly,samesite"),
                _make_criterion("c3", "q_text", objective_id, "Prevent leakage"),
                _make_criterion("c4", "q_code", objective_id, "return 42"),
                _make_criterion("c5", "q_map_order", objective_id, "submit,bootstrap"),
                _make_criterion("c6", "q_map_assoc", objective_id, "lmsd:daemon,ctl:cli"),
            ],
        }

        attempt_id, launch_url = _register_and_start_session(
            daemon, ws_dir, fixtures_dir, questionnaire, rubric
        )
        origin = _origin_of(launch_url)
        question_ids = [
            "q_select_single",
            "q_select_multi",
            "q_text",
            "q_code",
            "q_map_order",
            "q_map_assoc",
        ]

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.goto(launch_url, wait_until="networkidle")

                for qid in question_ids:
                    expect(page.locator(f'[data-testid="status-{qid}"]')).to_have_text("UNANSWERED")

                # 1. select (single)
                page.locator('[data-testid="question-q_select_single"] input[value="uds"]').check()

                # 2. select (multiple)
                multi_card = page.locator('[data-testid="question-q_select_multi"]')
                multi_card.locator('input[value="httponly"]').check()
                multi_card.locator('input[value="samesite"]').check()

                # 3. text (multiline)
                page.locator('[data-testid="question-q_text"] textarea').fill(
                    "Rubrics stay hidden until terminal state to preserve integrity."
                )

                # 4. code (editable CodeMirror editor, not readonly preamble)
                code_editor = page.locator(
                    '[data-testid="question-q_code"] .code-input-block .cm-content'
                )
                code_editor.click()
                page.keyboard.type("# learner edit")

                # 5. mapping (order)
                page.locator(
                    '[data-testid="question-q_map_order"] button[aria-label="Move Submit up"]'
                ).click()

                # 6. mapping (associate)
                assoc_selects = page.locator('[data-testid="question-q_map_assoc"] select')
                assoc_selects.nth(0).select_option("daemon")
                assoc_selects.nth(1).select_option("cli")

                # Wait for debounced DRAFT autosave (600ms) across all 6 questions.
                for qid in question_ids:
                    expect(page.locator(f'[data-testid="status-{qid}"]')).to_have_text(
                        "DRAFT", timeout=5000
                    )

                # Verify DRAFT state persists across full page reload.
                page.reload(wait_until="networkidle")
                for qid in question_ids:
                    expect(page.locator(f'[data-testid="status-{qid}"]')).to_have_text("DRAFT")

                # Confirm every answer via Confirm Answer button.
                for qid in question_ids:
                    card = page.locator(f'[data-testid="question-{qid}"]')
                    card.get_by_role("button", name="Confirm Answer").click()
                    expect(page.locator(f'[data-testid="status-{qid}"]')).to_have_text("SUBMITTED")

                # Submit Quiz and verify terminal COMPLETED UI renders.
                expect(page.get_by_role("button", name="Submit Quiz")).to_be_enabled()
                page.get_by_role("button", name="Submit Quiz").click()
                terminal_card = page.locator('[data-testid="terminal-state"]')
                expect(terminal_card).to_be_visible()
                expect(terminal_card).to_contain_text("COMPLETED")

                # Subsequent GET /api/session must return 403 because cookie is invalidated.
                post_submit_status = page.evaluate(
                    "async () => (await fetch('/api/session')).status"
                )
                assert post_submit_status == 403, (
                    f"Expected 403 from /api/session after submit, got {post_submit_status}"
                )
                assert page.url == f"{origin}/"
            finally:
                browser.close()

        # Verify persisted terminal attempt and SUBMITTED responses via learningctl evaluate fetch.
        fetch_env = _run_learningctl(
            ["evaluate", "fetch", "--attempt-id", attempt_id],
            cwd=ws_dir,
            socket_path=daemon.socket_path,
        )
        attempt = fetch_env["data"]["attempt"]
        assert attempt["attempt_id"] == attempt_id
        assert attempt["status"] == "COMPLETED"
        responses = cast(list[dict[str, Any]], attempt["responses"])
        assert len(responses) == len(question_ids)
        assert {str(r["question_id"]) for r in responses} == set(question_ids)
        assert all(r["response_status"] == "SUBMITTED" for r in responses)


def test_browser_visibility_change_resyncs_session(tmp_path: Path) -> None:
    """Stop polling while hidden and immediately GET /api/session when returning visible."""
    _assert_dist_built()
    ws_dir = tmp_path / "ws"
    fixtures_dir = tmp_path / "fixtures"
    ws_dir.mkdir()
    fixtures_dir.mkdir()

    with _running_lmsd_subprocess(tmp_path) as daemon:
        objective_id = _bootstrap_workspace(
            daemon,
            ws_dir,
            workspace_name="browser-vis-ws",
            objective_title="Visibility Resync",
        )
        questionnaire: dict[str, Any] = {
            "schema_version": 1,
            "title": "Timed Visibility Check",
            "objectives": [objective_id],
            "timing": {"mode": "timed", "time_limit_seconds": 300},
            "questions": [
                {
                    "id": "q_vis",
                    "type": "select",
                    "prompt": "Does visibilitychange trigger an immediate resync?",
                    "objectives": [objective_id],
                    "selection_mode": "single",
                    "options": [
                        {"id": "yes", "label": "Yes"},
                        {"id": "no", "label": "No"},
                    ],
                }
            ],
        }
        rubric: dict[str, Any] = {
            "schema_version": 1,
            "criteria": [
                _make_criterion("c_vis", "q_vis", objective_id, "yes"),
            ],
        }
        _attempt_id, launch_url = _register_and_start_session(
            daemon, ws_dir, fixtures_dir, questionnaire, rubric
        )

        session_get_requests: list[str] = []

        def on_request(request: Request) -> None:
            if request.method == "GET" and urlsplit(request.url).path == "/api/session":
                session_get_requests.append(request.url)

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.on("request", on_request)
                # Why: AC-TIM-05 / CR-40 — install fake clock before load so setInterval
                # polling/ticking is deterministic instead of relying on wall-clock sleeps.
                page.clock.install()

                page.goto(launch_url, wait_until="networkidle")
                expect(page.locator('[data-testid="timer-indicator"]')).to_be_visible()

                initial_count = len(session_get_requests)
                assert initial_count >= 1

                # Positive control while visible: prove the fake clock actively drives the
                # countdown before asserting that it pauses when hidden.
                timer = page.locator('[data-testid="timer-indicator"]')
                timer_before_tick = timer.inner_text()
                # Why: AC-TIM-05 / CR-02 — prove page.clock drives the countdown interval
                # while visible so the hidden-state pause assertion cannot pass vacuously.
                page.clock.run_for(2000)
                assert timer.inner_text() != timer_before_tick, (
                    f"Timer did not advance while document was visible: "
                    f"before={timer_before_tick!r}, after={timer.inner_text()!r}"
                )
                assert len(session_get_requests) == initial_count, (
                    f"Unexpected /api/session request during visible ticking: "
                    f"before={initial_count}, after={len(session_get_requests)}"
                )

                # Switch tab visibility to hidden and confirm timer stops and zero polling occurs.
                page.evaluate(
                    """() => {
                        Object.defineProperty(document, 'visibilityState', {
                            configurable: true,
                            get: () => 'hidden',
                        });
                        document.dispatchEvent(new Event('visibilitychange'));
                    }"""
                )
                timer_while_hidden = timer.inner_text()
                # Why: AC-TIM-05 / CR-40 — advance the fake clock past two 1s intervals
                # without incurring a real wall-clock sleep.
                page.clock.run_for(2500)
                assert timer.inner_text() == timer_while_hidden, (
                    f"Timer ticked while document was hidden: "
                    f"before={timer_while_hidden!r}, after={timer.inner_text()!r}"
                )
                hidden_count = len(session_get_requests)
                assert hidden_count == initial_count, (
                    f"Unexpected background /api/session polling while hidden: "
                    f"before={initial_count}, after={hidden_count}"
                )

                # Restore visibility to visible and confirm an immediate resync request fires.
                with page.expect_request(
                    lambda req: req.method == "GET"
                    and urlsplit(req.url).path == "/api/session",
                    timeout=5000,
                ):
                    page.evaluate(
                        """() => {
                            Object.defineProperty(document, 'visibilityState', {
                                configurable: true,
                                get: () => 'visible',
                            });
                            document.dispatchEvent(new Event('visibilitychange'));
                        }"""
                    )

                assert len(session_get_requests) > hidden_count
            finally:
                browser.close()
