"""Tests for live_quiz.daemon (lmsd CLI, fail-closed startup, reconciliation, IPC)."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import math
import os
import socket
import sqlite3
from pathlib import Path
from urllib.parse import urlparse

import httpx
import pytest

from live_quiz.daemon import DaemonConfig, LmsdDaemon, build_parser, main
from live_quiz.ipc import IpcServer, send_request
from live_quiz.services.session import SessionService
from live_quiz.store.health import open_verified_connection
from live_quiz.store.migrations import apply_migrations


def _create_migrated_db(db_path: Path) -> None:
    """Provision and migrate a file-backed SQLite database to the current schema version."""
    conn = sqlite3.connect(db_path)
    try:
        apply_migrations(conn)
    finally:
        conn.close()


def _create_v0_db(db_path: Path) -> None:
    """Create a SQLite database at user_version = 0 to trigger MIGRATION_REQUIRED."""
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA user_version = 0")
        conn.execute("CREATE TABLE legacy_marker (id INTEGER PRIMARY KEY)")
        conn.commit()
    finally:
        conn.close()


def _read_user_version(db_path: Path) -> int:
    """Read PRAGMA user_version from a SQLite database without modifying it."""
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("PRAGMA user_version").fetchone()
        assert row is not None
        return int(row[0])
    finally:
        conn.close()


def _seed_stale_active_attempt(db_path: Path, *, accumulated_active_ns: int = 42_000_000) -> str:
    """Insert a workspace, assessment, and stale ACTIVE attempt; return attempt_id."""
    now = "2026-12-25T12:00:00Z"
    attempt_id = "att-stale-001"
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute(
                "INSERT INTO workspaces (workspace_id, root_path, label, created_at) "
                "VALUES (?, ?, ?, ?)",
                ("ws-seed", "/tmp/ws-seed", "seed", now),
            )
            conn.execute(
                "INSERT INTO assessments ("
                "assessment_id, workspace_id, schema_version, questionnaire_json, "
                "rubric_json, questionnaire_sha256, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("asmt-seed", "ws-seed", 1, "{}", "{}", None, now),
            )
            conn.execute(
                "INSERT INTO attempts ("
                "attempt_id, assessment_id, workspace_id, schema_version, status, "
                "accumulated_active_ns, time_limit_ns, wall_clock_duration_ns, "
                "created_at, updated_at, terminated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    attempt_id,
                    "asmt-seed",
                    "ws-seed",
                    1,
                    "ACTIVE",
                    accumulated_active_ns,
                    600_000_000_000,
                    accumulated_active_ns,
                    now,
                    now,
                    None,
                ),
            )
    finally:
        conn.close()
    return attempt_id


def test_build_parser_parses_all_daemon_flags(tmp_path: Path) -> None:
    db_path = tmp_path / "lms.sqlite3"
    socket_path = tmp_path / "lmsd.sock"
    parser = build_parser()

    args = parser.parse_args(
        [
            "--db-path",
            str(db_path),
            "--socket-path",
            str(socket_path),
            "--http-host",
            "::1",
            "--http-port",
            "8765",
            "--checkpoint-interval-ms",
            "250",
        ]
    )

    assert Path(args.db_path) == db_path
    assert Path(args.socket_path) == socket_path
    assert args.http_host == "::1"
    assert args.http_port == 8765
    assert args.checkpoint_interval_ms == 250


def test_main_rejects_non_loopback_http_host_with_exit_code_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path = tmp_path / "lms.sqlite3"
    socket_path = tmp_path / "lmsd.sock"

    exit_code = main(
        [
            "--db-path",
            str(db_path),
            "--socket-path",
            str(socket_path),
            "--http-host",
            "0.0.0.0",
        ]
    )

    captured = capsys.readouterr()
    assert exit_code == 2
    assert captured.err.strip()
    assert not db_path.exists()
    assert not socket_path.exists()


def test_main_fails_closed_on_missing_db_without_creating_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path = tmp_path / "missing" / "lms.sqlite3"
    socket_path = tmp_path / "lmsd.sock"

    exit_code = main(
        [
            "--db-path",
            str(db_path),
            "--socket-path",
            str(socket_path),
        ]
    )

    captured = capsys.readouterr()
    assert exit_code == 10
    assert captured.err.strip()
    assert not db_path.exists()
    assert not db_path.parent.exists()
    assert not socket_path.exists()


def test_main_fails_closed_on_v0_db_without_auto_migrating(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path = tmp_path / "legacy.sqlite3"
    socket_path = tmp_path / "lmsd.sock"
    _create_v0_db(db_path)

    exit_code = main(
        [
            "--db-path",
            str(db_path),
            "--socket-path",
            str(socket_path),
        ]
    )

    captured = capsys.readouterr()
    assert exit_code == 13
    assert captured.err.strip()
    assert _read_user_version(db_path) == 0
    assert not socket_path.exists()


def test_daemon_start_reconciles_active_attempt_and_serves_ipc(tmp_path: Path) -> None:
    db_path = tmp_path / "lms.sqlite3"
    socket_path = tmp_path / "lmsd.sock"
    _create_migrated_db(db_path)
    attempt_id = _seed_stale_active_attempt(db_path, accumulated_active_ns=123_456_789)

    config = DaemonConfig(db_path=db_path, socket_path=socket_path)
    daemon = LmsdDaemon(config)

    async def scenario() -> None:
        await daemon.start()
        try:
            assert socket_path.exists()

            # Verify startup reconciled the stale ACTIVE attempt to PAUSED, preserving time.
            status = await asyncio.to_thread(send_request, socket_path, "status", {"all": True})
            assert status["active_attempt"] is None
            paused = [
                item for item in status["paused_attempts"] if item["attempt_id"] == attempt_id
            ]
            assert len(paused) == 1
            assert paused[0]["accumulated_active_ns"] == 123_456_789

            # Verify live IPC mutations round-trip through CoreService.
            ws = await asyncio.to_thread(
                send_request,
                socket_path,
                "workspace.init",
                {"root_path": "/tmp/ws-live", "name": "live"},
            )
            assert ws["created"] is True
            assert ws["workspace_id"].startswith("ws-")

            comp = await asyncio.to_thread(
                send_request,
                socket_path,
                "catalog.add_competency",
                {"title": "HTTP Semantics", "description": "Understands status codes."},
            )
            assert comp["competency_id"].startswith("comp-")
            assert comp["title"] == "HTTP Semantics"
        finally:
            await daemon.stop()

    asyncio.run(scenario())


def test_daemon_stop_unlinks_socket_and_is_idempotent(tmp_path: Path) -> None:
    db_path = tmp_path / "lms.sqlite3"
    socket_path = tmp_path / "lmsd.sock"
    _create_migrated_db(db_path)

    daemon = LmsdDaemon(DaemonConfig(db_path=db_path, socket_path=socket_path))

    async def scenario() -> None:
        # Calling stop() before start() should be a safe no-op.
        await daemon.stop()

        await daemon.start()
        assert socket_path.exists()

        await daemon.stop()
        assert not socket_path.exists()

        # Calling stop() a second time must remain idempotent.
        await daemon.stop()
        assert not socket_path.exists()

    asyncio.run(scenario())


def _setup_workspace_and_assessment(socket_path: Path) -> tuple[str, str]:
    """Register a workspace, objective, and timed assessment over IPC."""
    ws = send_request(socket_path, "workspace.init", {"root_path": "/tmp/ws-daemon", "name": "d"})
    obj = send_request(
        socket_path,
        "catalog.add_objective",
        {
            "title": "Explain HTTP 304",
            "evidence": "Explains conditional GET revalidation.",
            "competency_ids": [],
        },
    )
    obj_id = obj["objective_id"]
    asmt = send_request(
        socket_path,
        "assessment.register",
        {
            "workspace_id": ws["workspace_id"],
            "questionnaire": {
                "schema_version": 1,
                "title": "Daemon Quiz",
                "objectives": [obj_id],
                "timing": {"mode": "timed", "time_limit_seconds": 600},
                "questions": [
                    {
                        "id": "q1",
                        "type": "select",
                        "prompt": "Which status means Not Modified?",
                        "objectives": [obj_id],
                        "selection_mode": "single",
                        "options": [
                            {"id": "a", "label": "304"},
                            {"id": "b", "label": "200"},
                        ],
                    }
                ],
            },
            "rubric": {
                "schema_version": 1,
                "criteria": [
                    {
                        "criterion_id": "c1",
                        "question_id": "q1",
                        "objective_id": obj_id,
                        "expected_answer": "a",
                        "attainment_levels": {
                            "COMPLETE": "Selects 304.",
                            "PARTIAL": "N/A.",
                            "INSUFFICIENT": "Selects 200.",
                        },
                        "failure_modes": ["CONCEPTUAL"],
                        "misconception_signatures": ["Confuses 304 with 200"],
                    }
                ],
            },
        },
    )
    return ws["workspace_id"], asmt["assessment_id"]


def _read_accumulated_active_ns(db_path: Path, attempt_id: str) -> int:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT accumulated_active_ns FROM attempts WHERE attempt_id = ?",
            (attempt_id,),
        ).fetchone()
        assert row is not None
        return int(row[0])
    finally:
        conn.close()


def test_daemon_forwards_config_to_session_launch_url(tmp_path: Path) -> None:
    db_path = tmp_path / "lms.sqlite3"
    socket_path = tmp_path / "lmsd.sock"
    _create_migrated_db(db_path)

    config = DaemonConfig(
        db_path=db_path,
        socket_path=socket_path,
        http_host="::1",
        http_port=8765,
        checkpoint_interval_ms=250,
    )
    daemon = LmsdDaemon(config)

    async def scenario() -> None:
        await daemon.start()
        try:
            ws_id, asmt_id = await asyncio.to_thread(_setup_workspace_and_assessment, socket_path)
            started = await asyncio.to_thread(
                send_request,
                socket_path,
                "session.start",
                {"workspace_id": ws_id, "assessment_id": asmt_id},
            )
            assert started["status"] == "ACTIVE"
            assert started["launch_url"].startswith("http://[::1]:8765/session/bootstrap?token=")
        finally:
            await daemon.stop()

    asyncio.run(scenario())


async def _wait_for_active_time_advance(
    db_path: Path,
    attempt_id: str,
    *,
    timeout_s: float = 2.0,
    poll_interval_s: float = 0.02,
    min_ns: int = 1,
) -> int:
    """Poll accumulated_active_ns off the event loop until it reaches at least min_ns."""

    async def _poll() -> int:
        while True:
            accumulated = await asyncio.to_thread(
                _read_accumulated_active_ns, db_path, attempt_id
            )
            if accumulated >= min_ns:
                return accumulated
            await asyncio.sleep(poll_interval_s)

    try:
        return await asyncio.wait_for(_poll(), timeout=timeout_s)
    except TimeoutError as exc:
        raise AssertionError(
            f"Timed out after {timeout_s:.2f}s waiting for accumulated_active_ns >= {min_ns} "
            f"for attempt {attempt_id}"
        ) from exc


def test_daemon_background_checkpoint_advances_active_time(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "lms.sqlite3"
    socket_path = tmp_path / "lmsd.sock"
    _create_migrated_db(db_path)

    config = DaemonConfig(
        db_path=db_path,
        socket_path=socket_path,
        http_host="127.0.0.1",
        http_port=0,
        checkpoint_interval_ms=50,
    )
    daemon = LmsdDaemon(config)

    async def scenario() -> None:
        await daemon.start()
        try:
            ws_id, asmt_id = await asyncio.to_thread(_setup_workspace_and_assessment, socket_path)
            started = await asyncio.to_thread(
                send_request,
                socket_path,
                "session.start",
                {"workspace_id": ws_id, "assessment_id": asmt_id},
            )
            attempt_id = started["attempt_id"]

            accumulated = await _wait_for_active_time_advance(db_path, attempt_id)
            assert accumulated > 0
        finally:
            await daemon.stop()

    asyncio.run(scenario())


def test_daemon_stop_cancels_checkpoint_task_cleanly(tmp_path: Path) -> None:
    db_path = tmp_path / "lms.sqlite3"
    socket_path = tmp_path / "lmsd.sock"
    _create_migrated_db(db_path)

    config = DaemonConfig(
        db_path=db_path,
        socket_path=socket_path,
        http_host="127.0.0.1",
        http_port=0,
        checkpoint_interval_ms=50,
    )
    daemon = LmsdDaemon(config)

    async def scenario() -> None:
        tasks_before = set(asyncio.all_tasks())
        await daemon.start()
        new_tasks = set(asyncio.all_tasks()) - tasks_before
        assert new_tasks, "Expected daemon.start() to spawn a background checkpoint task"
        await asyncio.sleep(0)
        await asyncio.wait_for(daemon.stop(), timeout=2.0)

        leaked_tasks = set(asyncio.all_tasks()) - tasks_before
        assert not leaked_tasks, f"Pending tasks leaked after stop(): {leaked_tasks}"

    asyncio.run(scenario())


def test_daemon_checkpoint_loop_retries_after_transient_operational_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "lms.sqlite3"
    socket_path = tmp_path / "lmsd.sock"
    _create_migrated_db(db_path)

    real_checkpoint = SessionService.checkpoint_active
    call_count = 0
    raised_event: asyncio.Event | None = None
    succeeded_after_error_event: asyncio.Event | None = None

    def _flaky_checkpoint(self: SessionService) -> bool:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            if raised_event is not None:
                raised_event.set()
            raise sqlite3.OperationalError("database is locked")
        result = real_checkpoint(self)
        if result and succeeded_after_error_event is not None:
            succeeded_after_error_event.set()
        return result

    monkeypatch.setattr(SessionService, "checkpoint_active", _flaky_checkpoint)

    config = DaemonConfig(
        db_path=db_path,
        socket_path=socket_path,
        http_host="127.0.0.1",
        http_port=0,
        checkpoint_interval_ms=30,
    )
    daemon = LmsdDaemon(config)

    async def scenario() -> None:
        nonlocal raised_event, succeeded_after_error_event
        raised_event = asyncio.Event()
        succeeded_after_error_event = asyncio.Event()
        tasks_before = set(asyncio.all_tasks())
        await daemon.start()
        try:
            ws_id, asmt_id = await asyncio.to_thread(_setup_workspace_and_assessment, socket_path)
            started = await asyncio.to_thread(
                send_request,
                socket_path,
                "session.start",
                {"workspace_id": ws_id, "assessment_id": asmt_id},
            )
            attempt_id = started["attempt_id"]

            try:
                await asyncio.wait_for(raised_event.wait(), timeout=2.0)
            except TimeoutError as exc:
                raise AssertionError(
                    "Timed out waiting for transient OperationalError tick"
                ) from exc

            try:
                await asyncio.wait_for(succeeded_after_error_event.wait(), timeout=2.0)
            except TimeoutError as exc:
                raise AssertionError(
                    "Checkpoint loop did not stay alive and succeed after transient "
                    "OperationalError"
                ) from exc

            accumulated = await _wait_for_active_time_advance(db_path, attempt_id)
            assert call_count >= 2
            assert accumulated > 0
        finally:
            await daemon.stop()

        leaked_tasks = set(asyncio.all_tasks()) - tasks_before
        assert not leaked_tasks, f"Pending tasks leaked after stop(): {leaked_tasks}"

    asyncio.run(scenario())


def test_daemon_stop_cleans_up_socket_and_conn_when_checkpoint_task_crashes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "lms.sqlite3"
    socket_path = tmp_path / "lmsd.sock"
    _create_migrated_db(db_path)

    real_checkpoint = SessionService.checkpoint_active
    crashed_once = False

    def _crashing_checkpoint(self: SessionService) -> bool:
        nonlocal crashed_once
        if not crashed_once:
            crashed_once = True
            raise RuntimeError("boom")
        return real_checkpoint(self)

    monkeypatch.setattr(SessionService, "checkpoint_active", _crashing_checkpoint)

    config = DaemonConfig(
        db_path=db_path,
        socket_path=socket_path,
        http_host="127.0.0.1",
        http_port=0,
        checkpoint_interval_ms=20,
    )
    daemon = LmsdDaemon(config)

    async def scenario() -> None:
        tasks_before = set(asyncio.all_tasks())
        await daemon.start()
        assert socket_path.exists()

        new_tasks = set(asyncio.all_tasks()) - tasks_before
        assert new_tasks, "Expected daemon.start() to spawn a background checkpoint task"
        conn = daemon._conn  # pyright: ignore[reportPrivateUsage]
        assert conn is not None

        async def _wait_for_task_death() -> None:
            while not (crashed_once and any(task.done() for task in new_tasks)):
                await asyncio.sleep(0.01)

        try:
            await asyncio.wait_for(_wait_for_task_death(), timeout=2.0)
        except TimeoutError as exc:
            raise AssertionError("Timed out waiting for checkpoint task to crash") from exc

        assert crashed_once is True
        try:
            with pytest.raises(RuntimeError, match="boom"):
                await daemon.stop()

            assert not socket_path.exists(), (
                "AF_UNIX socket must be removed even when the checkpoint task crashed"
            )
            with pytest.raises(sqlite3.ProgrammingError):
                conn.execute("SELECT 1")
        finally:
            with contextlib.suppress(sqlite3.ProgrammingError):
                conn.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("http_port", [0, 65535])
def test_daemon_config_accepts_valid_http_port_boundaries(tmp_path: Path, http_port: int) -> None:
    config = DaemonConfig(
        db_path=tmp_path / "lms.sqlite3",
        socket_path=tmp_path / "lmsd.sock",
        http_port=http_port,
    )
    assert config.http_port == http_port


@pytest.mark.parametrize("http_port", [-1, 65536])
def test_daemon_config_rejects_invalid_http_port_boundaries(tmp_path: Path, http_port: int) -> None:
    with pytest.raises(ValueError, match="http_port"):
        DaemonConfig(
            db_path=tmp_path / "lms.sqlite3",
            socket_path=tmp_path / "lmsd.sock",
            http_port=http_port,
        )


def test_daemon_config_accepts_min_checkpoint_interval_ms(tmp_path: Path) -> None:
    config = DaemonConfig(
        db_path=tmp_path / "lms.sqlite3",
        socket_path=tmp_path / "lmsd.sock",
        checkpoint_interval_ms=1,
    )
    assert config.checkpoint_interval_ms == 1


def test_daemon_config_rejects_zero_checkpoint_interval_ms(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="checkpoint_interval_ms"):
        DaemonConfig(
            db_path=tmp_path / "lms.sqlite3",
            socket_path=tmp_path / "lmsd.sock",
            checkpoint_interval_ms=0,
        )


@pytest.mark.parametrize("http_host", ["127.0.0.1", "::1"])
def test_daemon_config_accepts_loopback_http_hosts(tmp_path: Path, http_host: str) -> None:
    config = DaemonConfig(
        db_path=tmp_path / "lms.sqlite3",
        socket_path=tmp_path / "lmsd.sock",
        http_host=http_host,
    )
    assert config.http_host == http_host


@pytest.mark.parametrize("http_host", ["0.0.0.0", "192.168.1.1"])
def test_daemon_config_rejects_non_loopback_http_hosts(tmp_path: Path, http_host: str) -> None:
    with pytest.raises(ValueError, match="http_host"):
        DaemonConfig(
            db_path=tmp_path / "lms.sqlite3",
            socket_path=tmp_path / "lmsd.sock",
            http_host=http_host,
        )


def test_daemon_mounts_hardened_http_server_and_revokes_cookie_on_pause(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "lms.sqlite3"
    socket_path = tmp_path / "lmsd.sock"
    _create_migrated_db(db_path)

    config = DaemonConfig(
        db_path=db_path,
        socket_path=socket_path,
        http_host="127.0.0.1",
        http_port=0,
    )
    daemon = LmsdDaemon(config)

    async def scenario() -> None:
        await daemon.start()
        try:
            port = daemon.http_port
            assert isinstance(port, int)
            assert port > 0
            base_url = f"http://127.0.0.1:{port}"

            async with httpx.AsyncClient(base_url=base_url, timeout=5.0) as client:
                # AC-SEC-03 / AC-SEC-06: unauthenticated /api/session returns 403 + CSP.
                unauth = await client.get("/api/session")
                assert unauth.status_code == 403
                assert "content-security-policy" in unauth.headers

                # Start quiz session over UDS IPC and verify launch_url uses bound port.
                ws_id, asmt_id = await asyncio.to_thread(
                    _setup_workspace_and_assessment, socket_path
                )
                started = await asyncio.to_thread(
                    send_request,
                    socket_path,
                    "session.start",
                    {"workspace_id": ws_id, "assessment_id": asmt_id},
                )
                attempt_id = str(started["attempt_id"])
                launch_url = str(started["launch_url"])
                parsed = urlparse(launch_url)
                assert parsed.hostname == "127.0.0.1"
                assert parsed.port == port

                # Redeem bootstrap token via HTTP -> 303 redirect to / + lms_session cookie.
                bootstrap = await client.get(launch_url, follow_redirects=False)
                assert bootstrap.status_code == 303
                assert bootstrap.headers.get("location") == "/"
                assert "lms_session" in bootstrap.cookies
                assert "lms_session" in client.cookies

                # Authenticated session endpoint succeeds while attempt is ACTIVE.
                authed = await client.get("/api/session")
                assert authed.status_code == 200
                assert authed.json()["attempt_id"] == attempt_id

                # AC-SEC-05(c): pausing over UDS IPC immediately invalidates the HTTP cookie.
                await asyncio.to_thread(
                    send_request,
                    socket_path,
                    "session.pause",
                    {"attempt_id": attempt_id},
                )
                after_pause = await client.get("/api/session")
                assert after_pause.status_code == 403
        finally:
            await daemon.stop()

    asyncio.run(scenario())


def test_daemon_mounts_ipv6_http_server_and_redeems_launch_url(tmp_path: Path) -> None:
    # Probe IPv6 loopback availability before starting the daemon.
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe:
            probe.bind(("::1", 0))
    except OSError as exc:
        if exc.errno in {errno.EAFNOSUPPORT, errno.EADDRNOTAVAIL, errno.EPROTONOSUPPORT}:
            pytest.skip(f"IPv6 loopback unavailable in this environment: {exc}")
        raise

    db_path = tmp_path / "lms.sqlite3"
    socket_path = tmp_path / "lmsd.sock"
    _create_migrated_db(db_path)

    daemon = LmsdDaemon(
        DaemonConfig(
            db_path=db_path,
            socket_path=socket_path,
            http_host="::1",
            http_port=0,
        )
    )

    async def scenario() -> None:
        await daemon.start()
        try:
            port = daemon.http_port
            assert isinstance(port, int)
            assert port > 0
            ws_id, asmt_id = await asyncio.to_thread(_setup_workspace_and_assessment, socket_path)
            started = await asyncio.to_thread(
                send_request,
                socket_path,
                "session.start",
                {"workspace_id": ws_id, "assessment_id": asmt_id},
            )
            attempt_id = str(started["attempt_id"])
            launch_url = str(started["launch_url"])
            parsed = urlparse(launch_url)
            assert parsed.hostname == "::1"
            assert parsed.port == port

            async with httpx.AsyncClient(base_url=f"http://[::1]:{port}", timeout=5.0) as client:
                bootstrap = await client.get(launch_url, follow_redirects=False)
                assert bootstrap.status_code == 303
                assert "lms_session" in bootstrap.cookies

                authed = await client.get("/api/session")
                assert authed.status_code == 200
                assert authed.json()["attempt_id"] == attempt_id
        finally:
            await daemon.stop()

    asyncio.run(scenario())


def test_daemon_stop_shuts_down_http_and_ipc_servers(tmp_path: Path) -> None:
    db_path = tmp_path / "lms.sqlite3"
    socket_path = tmp_path / "lmsd.sock"
    _create_migrated_db(db_path)

    config = DaemonConfig(
        db_path=db_path,
        socket_path=socket_path,
        http_host="127.0.0.1",
        http_port=0,
    )
    daemon = LmsdDaemon(config)

    async def scenario() -> None:
        await daemon.start()
        try:
            port = daemon.http_port
            assert isinstance(port, int)
            assert port > 0
            base_url = f"http://127.0.0.1:{port}"

            async with httpx.AsyncClient(base_url=base_url, timeout=2.0) as client:
                resp = await client.get("/api/session")
                assert resp.status_code == 403

                await daemon.stop()
                assert not socket_path.exists()

                with pytest.raises(httpx.ConnectError):
                    await client.get("/api/session")
        finally:
            await daemon.stop()

    asyncio.run(scenario())


def test_daemon_start_rolls_back_ipc_and_db_when_http_bind_fails(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "lms.sqlite3"
    socket_path = tmp_path / "lmsd.sock"
    _create_migrated_db(db_path)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen(1)
        occupied_port = int(occupied.getsockname()[1])

        daemon = LmsdDaemon(
            DaemonConfig(
                db_path=db_path,
                socket_path=socket_path,
                http_host="127.0.0.1",
                http_port=occupied_port,
            )
        )

        async def scenario() -> None:
            with pytest.raises((OSError, SystemExit)):
                await daemon.start()

            assert not socket_path.exists()
            # Assert no open FD still references the DB file (fails if conn.close() was skipped).
            proc_fd = Path("/proc/self/fd")
            if proc_fd.is_dir():
                resolved_db = db_path.resolve()
                leaked_fds: list[str] = []
                for entry in proc_fd.iterdir():
                    with contextlib.suppress(OSError):
                        target = Path(os.readlink(entry))
                        if target == resolved_db:
                            leaked_fds.append(f"{entry.name} -> {target}")
                assert not leaked_fds, f"Database FD leaked after failed start(): {leaked_fds}"
            # Observable DB rollback check: DB can be reopened and written without stale lock.
            reopened = open_verified_connection(db_path)
            try:
                reopened.execute("BEGIN IMMEDIATE")
                reopened.rollback()
            finally:
                reopened.close()

        asyncio.run(scenario())


# --- AC-SVC-02: idle-exit active-session guard & systemd socket activation ---


@pytest.mark.parametrize("idle_timeout_s", [0.0, 0.2, 300.0])
def test_daemon_config_accepts_valid_idle_timeout_s(
    tmp_path: Path, idle_timeout_s: float
) -> None:
    config = DaemonConfig(
        db_path=tmp_path / "lms.sqlite3",
        socket_path=tmp_path / "lmsd.sock",
        idle_timeout_s=idle_timeout_s,
    )
    assert config.idle_timeout_s == idle_timeout_s


def test_daemon_config_defaults_idle_timeout_s_to_zero(tmp_path: Path) -> None:
    config = DaemonConfig(
        db_path=tmp_path / "lms.sqlite3",
        socket_path=tmp_path / "lmsd.sock",
    )
    assert config.idle_timeout_s == 0.0


@pytest.mark.parametrize(
    "idle_timeout_s",
    [-1.0, math.nan, math.inf, -math.inf],
)
def test_daemon_config_rejects_invalid_idle_timeout_s(
    tmp_path: Path, idle_timeout_s: float
) -> None:
    with pytest.raises(ValueError, match="idle_timeout_s"):
        DaemonConfig(
            db_path=tmp_path / "lms.sqlite3",
            socket_path=tmp_path / "lmsd.sock",
            idle_timeout_s=idle_timeout_s,
        )


def test_build_parser_supports_idle_timeout_s_flag(tmp_path: Path) -> None:
    db_path = tmp_path / "lms.sqlite3"
    socket_path = tmp_path / "lmsd.sock"
    parser = build_parser()

    default_args = parser.parse_args(
        ["--db-path", str(db_path), "--socket-path", str(socket_path)]
    )
    assert default_args.idle_timeout_s == 0.0

    custom_args = parser.parse_args(
        [
            "--db-path",
            str(db_path),
            "--socket-path",
            str(socket_path),
            "--idle-timeout-s",
            "12.5",
        ]
    )
    assert custom_args.idle_timeout_s == 12.5


def test_daemon_exits_cleanly_after_idle_timeout_with_no_active_attempt(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "lms.sqlite3"
    socket_path = tmp_path / "lmsd.sock"
    _create_migrated_db(db_path)

    daemon = LmsdDaemon(
        DaemonConfig(
            db_path=db_path,
            socket_path=socket_path,
            http_host="127.0.0.1",
            http_port=0,
            idle_timeout_s=0.15,
        )
    )

    async def scenario() -> None:
        await asyncio.wait_for(daemon.serve_forever(), timeout=3.0)
        assert not socket_path.exists()
        assert daemon.http_port is None
        # Confirm SQLite DB has no stale lock and can be reopened cleanly.
        reopened = open_verified_connection(db_path)
        try:
            reopened.execute("BEGIN IMMEDIATE")
            reopened.rollback()
        finally:
            reopened.close()

    asyncio.run(scenario())


def test_daemon_idle_exit_waits_while_attempt_is_active(tmp_path: Path) -> None:
    db_path = tmp_path / "lms.sqlite3"
    socket_path = tmp_path / "lmsd.sock"
    _create_migrated_db(db_path)

    daemon = LmsdDaemon(
        DaemonConfig(
            db_path=db_path,
            socket_path=socket_path,
            http_host="127.0.0.1",
            http_port=0,
            idle_timeout_s=0.15,
        )
    )

    async def scenario() -> None:
        serve_task = asyncio.create_task(daemon.serve_forever())
        try:
            # Wait for the IPC socket to appear before issuing requests.
            deadline = asyncio.get_running_loop().time() + 2.0
            while not socket_path.exists():
                if serve_task.done():
                    await serve_task
                    raise AssertionError("Daemon exited before creating IPC socket")
                if asyncio.get_running_loop().time() >= deadline:
                    raise AssertionError("Timed out waiting for daemon IPC socket")
                await asyncio.sleep(0.01)

            ws_id, asmt_id = await asyncio.to_thread(_setup_workspace_and_assessment, socket_path)
            started = await asyncio.to_thread(
                send_request,
                socket_path,
                "session.start",
                {"workspace_id": ws_id, "assessment_id": asmt_id},
            )
            attempt_id = str(started["attempt_id"])
            assert started["status"] == "ACTIVE"

            # Wait significantly longer than idle_timeout_s with ZERO IPC calls.
            await asyncio.sleep(0.4)
            assert not serve_task.done(), (
                "Daemon must not idle-exit while an ACTIVE attempt exists"
            )

            # Confirm the daemon is still healthy and responsive over IPC.
            status = await asyncio.to_thread(send_request, socket_path, "status", {"all": True})
            assert status["active_attempt"] is not None
            assert status["active_attempt"]["attempt_id"] == attempt_id

            # Pause the attempt; daemon should now exit shortly after idle_timeout_s.
            paused = await asyncio.to_thread(
                send_request,
                socket_path,
                "session.pause",
                {"attempt_id": attempt_id},
            )
            assert paused["status"] == "PAUSED"

            await asyncio.wait_for(serve_task, timeout=3.0)
            assert not socket_path.exists()
            assert daemon.http_port is None
        finally:
            if not serve_task.done():
                serve_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await serve_task

    asyncio.run(scenario())


def test_daemon_idle_exit_deferred_by_non_session_ipc_activity(tmp_path: Path) -> None:
    db_path = tmp_path / "lms.sqlite3"
    socket_path = tmp_path / "lmsd.sock"
    _create_migrated_db(db_path)

    idle_timeout_s = 0.2
    daemon = LmsdDaemon(
        DaemonConfig(
            db_path=db_path,
            socket_path=socket_path,
            http_host="127.0.0.1",
            http_port=0,
            idle_timeout_s=idle_timeout_s,
        )
    )

    async def scenario() -> None:
        serve_task = asyncio.create_task(daemon.serve_forever())
        try:
            deadline = asyncio.get_running_loop().time() + 2.0
            while not socket_path.exists():
                if serve_task.done():
                    await serve_task
                    raise AssertionError("Daemon exited before creating IPC socket")
                if asyncio.get_running_loop().time() >= deadline:
                    raise AssertionError("Timed out waiting for daemon IPC socket")
                await asyncio.sleep(0.01)

            # Issue repeated read-only status calls with NO ACTIVE attempt past idle_timeout_s.
            for _ in range(7):
                status = await asyncio.to_thread(send_request, socket_path, "status", {"all": True})
                assert status["active_attempt"] is None
                assert not serve_task.done(), (
                    "Daemon must stay alive while non-session IPC activity continues"
                )
                await asyncio.sleep(0.06)

            assert not serve_task.done()

            # Once IPC traffic stops, the daemon should exit cleanly after idle_timeout_s.
            await asyncio.wait_for(serve_task, timeout=3.0)
            assert not socket_path.exists()
            assert daemon.http_port is None
        finally:
            if not serve_task.done():
                serve_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await serve_task

    asyncio.run(scenario())


def test_daemon_start_adopts_systemd_socket_without_unlinking_on_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "lms.sqlite3"
    socket_path = tmp_path / "systemd-adopted.sock"
    _create_migrated_db(db_path)

    prebound = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        prebound.bind(str(socket_path))
        prebound.listen(8)
        prebound.setblocking(False)

        monkeypatch.setattr("live_quiz.daemon.detect_systemd_socket", lambda: prebound)

        daemon = LmsdDaemon(
            DaemonConfig(
                db_path=db_path,
                socket_path=socket_path,
                http_host="127.0.0.1",
                http_port=0,
            )
        )

        async def scenario() -> None:
            await daemon.start()
            try:
                status = await asyncio.to_thread(send_request, socket_path, "status", {"all": True})
                assert status["active_attempt"] is None
            finally:
                await daemon.stop()

            # Externally managed systemd socket path must remain intact after stop().
            assert socket_path.exists()

        asyncio.run(scenario())
    finally:
        with contextlib.suppress(OSError):
            prebound.close()
        socket_path.unlink(missing_ok=True)


def test_detect_systemd_socket_adopts_fd_3_when_env_matches(tmp_path: Path) -> None:
    from live_quiz.daemon import detect_systemd_socket

    socket_path = tmp_path / "systemd.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as bound:
        bound.bind(str(socket_path))
        bound.listen(4)
        requested_fds: list[int] = []

        def _fd_factory(fd: int) -> socket.socket:
            requested_fds.append(fd)
            return bound

        adopted = detect_systemd_socket(
            env={"LISTEN_PID": str(os.getpid()), "LISTEN_FDS": "1"},
            fd_factory=_fd_factory,
        )
        assert adopted is bound
        assert requested_fds == [3]


@pytest.mark.parametrize(
    "env",
    [
        {},
        {"LISTEN_PID": str(os.getpid())},
        {"LISTEN_PID": str(os.getpid()), "LISTEN_FDS": "0"},
        {"LISTEN_PID": str(os.getpid()), "LISTEN_FDS": "2"},
        {"LISTEN_PID": str(os.getpid()), "LISTEN_FDS": ""},
        {"LISTEN_PID": str(os.getpid()), "LISTEN_FDS": "abc"},
        {"LISTEN_PID": str(os.getpid() + 1), "LISTEN_FDS": "1"},
        {"LISTEN_FDS": "1"},
    ],
)
def test_detect_systemd_socket_returns_none_when_inactive(
    env: dict[str, str],
) -> None:
    from live_quiz.daemon import detect_systemd_socket

    called = False

    def _fd_factory(fd: int) -> socket.socket:
        nonlocal called
        called = True
        raise AssertionError(f"fd_factory should not be called (got fd={fd})")

    assert detect_systemd_socket(env=env, fd_factory=_fd_factory) is None
    assert not called


def test_detect_systemd_socket_propagates_bad_fd_oserror() -> None:
    from live_quiz.daemon import detect_systemd_socket

    def _failing_fd_factory(fd: int) -> socket.socket:
        raise OSError(errno.EBADF, f"bad fd: {fd}")

    with pytest.raises(OSError) as exc_info:
        detect_systemd_socket(
            env={"LISTEN_PID": str(os.getpid()), "LISTEN_FDS": "1"},
            fd_factory=_failing_fd_factory,
        )
    assert exc_info.value.errno == errno.EBADF


def test_ipc_server_serves_prebound_listening_socket_without_unlinking_on_stop(
    tmp_path: Path,
) -> None:
    socket_path = tmp_path / "prebound.sock"
    prebound = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        prebound.bind(str(socket_path))
        prebound.listen(8)
        prebound.setblocking(False)

        async def scenario() -> None:
            server = IpcServer(
                socket_path,
                lambda req: {"echo": req.method, "ok": True},
                listening_socket=prebound,
            )
            await server.start()
            try:
                response = await asyncio.to_thread(send_request, socket_path, "status", {})
                assert response == {"echo": "status", "ok": True}
            finally:
                await server.stop()

            # Externally managed socket path must remain intact after stop().
            assert socket_path.exists()

        asyncio.run(scenario())
    finally:
        with contextlib.suppress(OSError):
            prebound.close()
        socket_path.unlink(missing_ok=True)
