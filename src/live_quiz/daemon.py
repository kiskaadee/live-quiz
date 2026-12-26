"""Unified local LMS daemon (lmsd) with fail-closed startup and AF_UNIX IPC."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import signal
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from live_quiz.ipc import IpcDomainError, IpcServer
from live_quiz.schemas.cli_contracts import CliErrorCode, exit_code_for_error
from live_quiz.services.core import CoreService
from live_quiz.services.session import SessionService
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


class LmsdDaemon:
    """Lifecycle coordinator for database verification, reconciliation, and IPC serving."""

    def __init__(self, config: DaemonConfig) -> None:
        self.config = config
        self._conn: sqlite3.Connection | None = None
        self._service: CoreService | None = None
        self._server: IpcServer | None = None
        self._checkpoint_stop: asyncio.Event | None = None
        self._checkpoint_task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Verify DB health, reconcile stale ACTIVE attempts, and start IPC serving."""
        if self._server is not None:
            raise RuntimeError("LmsdDaemon is already running")

        # Why: open_verified_connection fails closed without creating or migrating the DB.
        conn = open_verified_connection(self.config.db_path)
        started_server: IpcServer | None = None
        checkpoint_stop: asyncio.Event | None = None
        checkpoint_task: asyncio.Task[None] | None = None
        try:
            reconcile_startup_attempts(conn)
            service = CoreService(
                conn,
                http_host=self.config.http_host,
                http_port=self.config.http_port,
                checkpoint_interval_ms=self.config.checkpoint_interval_ms,
            )
            server = IpcServer(self.config.socket_path, service.dispatch)
            await server.start()
            started_server = server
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
                    if started_server is not None:
                        await started_server.stop()
                finally:
                    # Why: Avoid leaking an open SQLite connection when startup fails mid-way.
                    conn.close()
            raise

        self._conn = conn
        self._service = service
        self._server = server
        self._checkpoint_stop = checkpoint_stop
        self._checkpoint_task = checkpoint_task

    async def stop(self) -> None:
        """Idempotently stop checkpointing and the IPC server, then close the SQLite connection."""
        if self._checkpoint_stop is not None:
            self._checkpoint_stop.set()
            self._checkpoint_stop = None
        task = self._checkpoint_task
        self._checkpoint_task = None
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

        try:
            await event.wait()
        finally:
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
