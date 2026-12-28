"""Unified local LMS daemon (lmsd) with fail-closed startup and AF_UNIX IPC."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import math
import os
import signal
import socket
import sqlite3
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import uvicorn

from live_quiz.http import create_app
from live_quiz.ipc import IpcDomainError, IpcServer
from live_quiz.ipc.protocol import IpcRequest
from live_quiz.schemas.cli_contracts import CliErrorCode, exit_code_for_error
from live_quiz.services.core import CoreService
from live_quiz.services.session import SessionService
from live_quiz.store import queries
from live_quiz.store.health import DbHealthError, open_verified_connection
from live_quiz.store.reconcile import reconcile_startup_attempts

LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "::1"})
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class DaemonConfig:
    """Validated runtime configuration for ``lmsd``."""

    db_path: Path
    socket_path: Path
    http_host: str = "127.0.0.1"
    http_port: int = 0
    checkpoint_interval_ms: int = 1000
    idle_timeout_s: float = 0.0

    def __post_init__(self) -> None:
        # Why: Enforce loopback-only binding and sane numeric bounds before touching
        # the filesystem or opening sockets/databases.
        if self.http_host not in LOOPBACK_HOSTS:
            allowed = ", ".join(sorted(LOOPBACK_HOSTS))
            raise ValueError(
                f"http_host must be loopback-only ({allowed}), got {self.http_host!r}"
            )
        if not (0 <= self.http_port <= 65535):
            raise ValueError(
                f"http_port must be between 0 and 65535, got {self.http_port!r}"
            )
        if self.checkpoint_interval_ms <= 0:
            raise ValueError(
                "checkpoint_interval_ms must be greater than 0, "
                f"got {self.checkpoint_interval_ms!r}"
            )
        if not math.isfinite(self.idle_timeout_s) or self.idle_timeout_s < 0.0:
            raise ValueError(
                "idle_timeout_s must be a non-negative finite number, "
                f"got {self.idle_timeout_s!r}"
            )


def detect_systemd_socket(
    *,
    env: Mapping[str, str] | None = None,
    fd_factory: Callable[[int], socket.socket] | None = None,
) -> socket.socket | None:
    """Return the systemd-activated AF_UNIX listening socket (fd 3) when active."""
    source_env = os.environ if env is None else env
    if source_env.get("LISTEN_PID") != str(os.getpid()) or source_env.get("LISTEN_FDS") != "1":
        return None
    sock = fd_factory(3) if fd_factory is not None else socket.socket(fileno=3)
    if env is None:
        # Why: Clear LISTEN_* from os.environ after adoption per sd_listen_fds(3)
        # so child processes or repeated calls do not re-adopt fd 3.
        for var in ("LISTEN_PID", "LISTEN_FDS", "LISTEN_FDNAMES"):
            os.environ.pop(var, None)
    return sock


def build_parser() -> argparse.ArgumentParser:
    """Build the command-line argument parser for ``lmsd``."""
    parser = argparse.ArgumentParser(
        prog="lmsd",
        description="Unified local LMS daemon.",
    )
    parser.add_argument(
        "--db-path",
        type=Path,
        required=True,
        help="Path to the provisioned and migrated SQLite database.",
    )
    parser.add_argument(
        "--socket-path",
        type=Path,
        required=True,
        help="Path to the private AF_UNIX IPC socket.",
    )
    parser.add_argument(
        "--http-host",
        type=str,
        default="127.0.0.1",
        help="Loopback bind host for HTTP server ('127.0.0.1' or '::1').",
    )
    parser.add_argument(
        "--http-port",
        type=int,
        default=0,
        help="Loopback HTTP port (0 for ephemeral port).",
    )
    parser.add_argument(
        "--checkpoint-interval-ms",
        type=int,
        default=1000,
        help="Active-attempt timer checkpoint interval in milliseconds (> 0).",
    )
    parser.add_argument(
        "--idle-timeout-s",
        type=float,
        default=0.0,
        help="Seconds of inactivity with no active attempt before exiting (0 disables).",
    )
    return parser


async def _checkpoint_loop(
    session_service: SessionService,
    interval_s: float,
    stop_event: asyncio.Event,
) -> None:
    """Periodically persist monotonic active time until stopped or cancelled."""
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_s)
        except TimeoutError:
            try:
                session_service.checkpoint_active()
            except sqlite3.OperationalError as exc:
                logger.warning(
                    "Transient SQLite error during checkpoint; will retry: %s",
                    exc,
                )
        except asyncio.CancelledError:
            break


async def _idle_exit_loop(
    conn: sqlite3.Connection,
    idle_timeout_s: float,
    get_last_activity: Callable[[], float],
    touch_activity: Callable[[], None],
    stop_event: asyncio.Event,
) -> None:
    """Set ``stop_event`` after ``idle_timeout_s`` with no active attempt or IPC activity."""
    poll_interval_s = min(1.0, idle_timeout_s / 4.0)
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=poll_interval_s)
        except TimeoutError:
            try:
                active_attempt = queries.get_active_attempt(conn)
            except sqlite3.OperationalError as exc:
                logger.warning(
                    "Transient SQLite error during idle check; "
                    "refreshing activity and retrying: %s",
                    exc,
                )
                touch_activity()
                continue
            if active_attempt is not None:
                # Why: AC-SVC-02 forbids idle exit while an attempt is ACTIVE;
                # refreshing activity guarantees a full idle window after pause/terminate.
                touch_activity()
                continue
            if time.monotonic() - get_last_activity() >= idle_timeout_s:
                stop_event.set()
                break
        except asyncio.CancelledError:
            break


class _EmbeddedUvicornServer(uvicorn.Server):
    """Uvicorn server that leaves process signal ownership to ``LmsdDaemon``."""

    def install_signal_handlers(self) -> None:
        # Why: LmsdDaemon owns SIGINT/SIGTERM handling for coordinated shutdown.
        return


def _bind_loopback_http_socket(host: str, port: int) -> socket.socket:
    """Pre-bind a non-blocking TCP socket on a validated loopback host."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.listen(128)
        sock.setblocking(False)
    except BaseException:
        sock.close()
        raise
    return sock


async def _wait_for_http_server_start(
    http_server: uvicorn.Server,
    http_task: asyncio.Task[None],
    *,
    timeout: float = 5.0,
) -> None:
    """Wait until Uvicorn starts serving, errors, or exceeds ``timeout`` seconds."""
    deadline = time.monotonic() + timeout
    while not http_server.started:
        if http_task.done():
            await http_task
            raise RuntimeError("HTTP server exited before marking itself started")
        if time.monotonic() >= deadline:
            raise TimeoutError(f"HTTP server failed to start within {timeout:.1f}s")
        await asyncio.sleep(0.01)


async def _stop_http_server(
    http_server: uvicorn.Server | None,
    http_task: asyncio.Task[None] | None,
    http_sock: socket.socket | None,
) -> None:
    """Gracefully stop Uvicorn, cancel on timeout, and close the bound socket."""
    try:
        if http_server is not None:
            http_server.should_exit = True
        if http_task is not None:
            try:
                await asyncio.wait_for(http_task, timeout=2.0)
            except TimeoutError:
                http_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await http_task
    finally:
        if http_sock is not None:
            with contextlib.suppress(OSError):
                http_sock.close()


class LmsdDaemon:
    """Lifecycle coordinator for database verification, reconciliation, HTTP, and IPC serving."""

    def __init__(self, config: DaemonConfig) -> None:
        self.config = config
        self._conn: sqlite3.Connection | None = None
        self._service: CoreService | None = None
        self._server: IpcServer | None = None
        self._http_sock: socket.socket | None = None
        self._http_server: uvicorn.Server | None = None
        self._http_task: asyncio.Task[None] | None = None
        self._http_port: int | None = None
        self._checkpoint_stop: asyncio.Event | None = None
        self._checkpoint_task: asyncio.Task[None] | None = None
        self._last_activity_mono: float = time.monotonic()

    @property
    def http_port(self) -> int | None:
        """Return the bound loopback HTTP port while running, else ``None``."""
        return self._http_port

    async def start(self) -> None:
        """Verify DB health, reconcile stale ACTIVE attempts, and start IPC and HTTP serving."""
        if self._server is not None:
            raise RuntimeError("LmsdDaemon is already running")

        # Why: open_verified_connection fails closed without creating or migrating the DB.
        conn = open_verified_connection(self.config.db_path)
        started_server: IpcServer | None = None
        http_sock: socket.socket | None = None
        http_server: uvicorn.Server | None = None
        http_task: asyncio.Task[None] | None = None
        checkpoint_stop: asyncio.Event | None = None
        checkpoint_task: asyncio.Task[None] | None = None
        bound_port: int | None = None
        try:
            reconcile_startup_attempts(conn)
            service = CoreService(
                conn,
                http_host=self.config.http_host,
                http_port=self.config.http_port,
            )
            self._last_activity_mono = time.monotonic()

            def _dispatch_with_activity(request: IpcRequest) -> dict[str, Any]:
                self._last_activity_mono = time.monotonic()
                return service.dispatch(request)

            systemd_sock = detect_systemd_socket()
            server = IpcServer(
                self.config.socket_path,
                _dispatch_with_activity,
                listening_socket=systemd_sock,
            )
            await server.start()
            started_server = server

            # Why: Pre-bind so bind errors raise OSError cleanly (never sys.exit inside uvicorn)
            # and ephemeral port discovery is atomic with Host/Origin allowlist & launch_url.
            http_sock = _bind_loopback_http_socket(self.config.http_host, self.config.http_port)
            bound_port = int(http_sock.getsockname()[1])
            service.session_service.set_http_port(bound_port)

            app = create_app(
                service.session_service,
                host=self.config.http_host,
                port=bound_port,
            )

            uvicorn_config = uvicorn.Config(
                app,
                host=self.config.http_host,
                port=bound_port,
                log_level="warning",
                access_log=False,
                lifespan="off",
            )
            http_server = _EmbeddedUvicornServer(uvicorn_config)
            http_task = asyncio.create_task(http_server.serve(sockets=[http_sock]))
            await _wait_for_http_server_start(http_server, http_task)

            checkpoint_stop = asyncio.Event()
            checkpoint_task = asyncio.create_task(
                _checkpoint_loop(
                    service.session_service,
                    self.config.checkpoint_interval_ms / 1000.0,
                    checkpoint_stop,
                )
            )
        except BaseException:
            try:
                if checkpoint_stop is not None:
                    checkpoint_stop.set()
                if checkpoint_task is not None:
                    if not checkpoint_task.done():
                        checkpoint_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await checkpoint_task
            finally:
                try:
                    with contextlib.suppress(Exception, asyncio.CancelledError):
                        await _stop_http_server(http_server, http_task, http_sock)
                finally:
                    try:
                        if started_server is not None:
                            await started_server.stop()
                    finally:
                        # Why: Avoid leaking an open SQLite connection when startup fails mid-way.
                        conn.close()
            raise

        self._conn = conn
        self._service = service
        self._server = server
        self._http_sock = http_sock
        self._http_server = http_server
        self._http_task = http_task
        self._http_port = bound_port
        self._checkpoint_stop = checkpoint_stop
        self._checkpoint_task = checkpoint_task

    async def stop(self) -> None:
        """Idempotently stop checkpointing, HTTP, and IPC servers, then close SQLite."""
        if self._checkpoint_stop is not None:
            self._checkpoint_stop.set()
            self._checkpoint_stop = None
        task = self._checkpoint_task
        self._checkpoint_task = None
        http_server = self._http_server
        self._http_server = None
        http_task = self._http_task
        self._http_task = None
        http_sock = self._http_sock
        self._http_sock = None
        self._http_port = None
        server = self._server
        self._server = None
        self._service = None
        conn = self._conn
        self._conn = None
        try:
            if task is not None:
                if not task.done():
                    task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        finally:
            try:
                await _stop_http_server(http_server, http_task, http_sock)
            finally:
                try:
                    if server is not None:
                        await server.stop()
                finally:
                    if conn is not None:
                        conn.close()

    async def serve_forever(self, stop_event: asyncio.Event | None = None) -> None:
        """Run the daemon until ``stop_event`` is set or a termination signal arrives."""
        await self.start()
        event = stop_event if stop_event is not None else asyncio.Event()
        installed_signals: list[signal.Signals] = []
        loop = asyncio.get_running_loop()

        # Why: Install process signal handlers only when running as the main loop
        # so embedded callers passing an explicit stop_event keep signal ownership.
        if stop_event is None:
            for sig in (signal.SIGINT, signal.SIGTERM):
                with contextlib.suppress(NotImplementedError):
                    loop.add_signal_handler(sig, event.set)
                    installed_signals.append(sig)

        idle_exit_task: asyncio.Task[None] | None = None
        if self.config.idle_timeout_s > 0 and self._conn is not None:
            self._last_activity_mono = time.monotonic()

            def _touch_activity() -> None:
                self._last_activity_mono = time.monotonic()

            idle_exit_task = asyncio.create_task(
                _idle_exit_loop(
                    self._conn,
                    self.config.idle_timeout_s,
                    lambda: self._last_activity_mono,
                    _touch_activity,
                    event,
                )
            )

        try:
            await event.wait()
        finally:
            if idle_exit_task is not None:
                if not idle_exit_task.done():
                    idle_exit_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await idle_exit_task
            for sig in installed_signals:
                with contextlib.suppress(NotImplementedError):
                    loop.remove_signal_handler(sig)
            await self.stop()


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``lmsd``."""
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2

    try:
        config = DaemonConfig(
            db_path=args.db_path,
            socket_path=args.socket_path,
            http_host=args.http_host,
            http_port=args.http_port,
            checkpoint_interval_ms=args.checkpoint_interval_ms,
            idle_timeout_s=args.idle_timeout_s,
        )
    except ValueError as exc:
        print(f"lmsd: {exc}", file=sys.stderr)
        return 2

    daemon = LmsdDaemon(config)
    try:
        asyncio.run(daemon.serve_forever())
    except DbHealthError as exc:
        print(f"lmsd: {exc}", file=sys.stderr)
        return exit_code_for_error(cast(CliErrorCode, exc.code))
    except IpcDomainError as exc:
        print(f"lmsd: {exc.code}: {exc.message}", file=sys.stderr)
        return exc.exit_code
    return 0
