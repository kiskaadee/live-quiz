"""Asyncio AF_UNIX IPC server with private socket permissions and safe error mapping."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import math
import os
import socket
import stat
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from live_quiz.ipc.errors import IpcDomainError
from live_quiz.ipc.protocol import (
    MAX_FRAME_BYTES,
    IpcRequest,
    IpcResponse,
    encode_frame,
    read_frame,
)
from live_quiz.schemas import CliError

IpcHandler = Callable[[IpcRequest], dict[str, Any] | Awaitable[dict[str, Any]]]


_SQLITE_LOCK_TOKENS = ("locked", "busy", "readonly", "unable to open", "permission")
_SQLITE_CORRUPT_TOKENS = ("malformed", "corrupt", "not a database", "disk image")


def _map_sqlite_error(exc: Exception) -> CliError | None:
    """Map SQLite exceptions to contract codes without importing sqlite3 in CLI clients."""
    if "sqlite3" not in sys.modules:
        return None
    import sqlite3

    # Check DatabaseError and sqlite_errorcode first, then OperationalError message tokens
    # before general DatabaseError corruption tokens (OperationalError subclasses DatabaseError).
    if not isinstance(exc, sqlite3.DatabaseError):
        return None

    errcode = getattr(exc, "sqlite_errorcode", None)
    if isinstance(errcode, int) and not isinstance(errcode, bool):
        primary = errcode & 0xFF
        if primary in {
            sqlite3.SQLITE_PERM,
            sqlite3.SQLITE_BUSY,
            sqlite3.SQLITE_LOCKED,
            sqlite3.SQLITE_READONLY,
            sqlite3.SQLITE_CANTOPEN,
        }:
            return CliError(
                code="MISSING_OR_LOCKED",
                message="Database is missing, readonly, or locked",
            )
        if primary in {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}:
            return CliError(
                code="CORRUPT",
                message="Database appears to be corrupt",
            )

    message = str(exc).lower()
    if isinstance(exc, sqlite3.OperationalError) and any(
        token in message for token in _SQLITE_LOCK_TOKENS
    ):
        return CliError(
            code="MISSING_OR_LOCKED",
            message="Database is missing, readonly, or locked",
        )
    if any(token in message for token in _SQLITE_CORRUPT_TOKENS):
        return CliError(
            code="CORRUPT",
            message="Database appears to be corrupt",
        )
    return None


def _ensure_private_parent(parent: Path) -> None:
    """Create missing parent directories and enforce 0o700 on POSIX."""
    # Why: Keep IPC socket directory inaccessible to other local users.
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name == "posix":
        os.chmod(parent, 0o700)


def _remove_stale_socket(socket_path: Path) -> None:
    """Remove a stale AF_UNIX socket file or fail if another daemon is listening."""
    try:
        file_stat = socket_path.lstat()
    except FileNotFoundError:
        return

    if not stat.S_ISSOCK(file_stat.st_mode):
        raise IpcDomainError(
            "MISSING_OR_LOCKED",
            f"IPC path exists and is not a socket: {socket_path}",
        )

    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(0.2)
    try:
        probe.connect(str(socket_path))
    except (ConnectionRefusedError, FileNotFoundError):
        socket_path.unlink(missing_ok=True)
    except OSError as exc:
        raise IpcDomainError(
            "MISSING_OR_LOCKED",
            f"Unable to verify existing IPC socket at {socket_path}: {exc}",
        ) from exc
    else:
        raise IpcDomainError(
            "MISSING_OR_LOCKED",
            f"IPC socket is already in use: {socket_path}",
        )
    finally:
        probe.close()


class IpcServer:
    """Asyncio Unix domain socket server serving length-prefixed JSON IPC requests."""

    def __init__(
        self,
        socket_path: Path,
        handler: IpcHandler,
        *,
        socket_mode: int = 0o600,
        max_frame_bytes: int = MAX_FRAME_BYTES,
        io_timeout: float = 10.0,
        max_concurrent_connections: int = 32,
        listening_socket: socket.socket | None = None,
    ) -> None:
        if not math.isfinite(io_timeout) or io_timeout <= 0:
            raise ValueError("io_timeout must be a positive finite number")
        if max_concurrent_connections < 1:
            raise ValueError("max_concurrent_connections must be at least 1")
        self.socket_path = socket_path
        self._handler = handler
        self._socket_mode = socket_mode
        self._max_frame_bytes = max_frame_bytes
        self._io_timeout = io_timeout
        self._semaphore = asyncio.Semaphore(max_concurrent_connections)
        self._listening_socket = listening_socket
        self._owns_socket_file = listening_socket is None
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> None:
        """Create the private (0o700) parent dir, bind the Unix socket, and enforce permissions.

        When ``listening_socket`` is supplied (for example via systemd socket activation),
        it is adopted directly without touching the parent directory, unlinking stale
        files, or modifying socket permissions.
        """
        if self._listening_socket is not None:
            sock = self._listening_socket
            try:
                sock.setblocking(False)
                if sys.version_info >= (3, 13):
                    # Why: Python 3.13+ unlinks AF_UNIX server sockets on close by default;
                    # disable that for externally managed (e.g., systemd) sockets.
                    self._server = await asyncio.start_unix_server(
                        self._handle_client,
                        sock=sock,
                        cleanup_socket=False,
                    )
                else:
                    self._server = await asyncio.start_unix_server(
                        self._handle_client,
                        sock=sock,
                    )
            except BaseException:
                if self._server is not None:
                    await self.stop()
                else:
                    sock.close()
                raise
            return

        _ensure_private_parent(self.socket_path.parent)
        _remove_stale_socket(self.socket_path)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        bound = False
        try:
            if os.name == "posix":
                # Why: Perform synchronous sock.bind() under umask(0o177) so the socket file
                # is created owner-only with zero await points while process-wide umask is mutated.
                previous_umask = os.umask(0o177)
                try:
                    sock.bind(str(self.socket_path))
                finally:
                    os.umask(previous_umask)
            else:
                sock.bind(str(self.socket_path))
            bound = True
            sock.setblocking(False)
            self._server = await asyncio.start_unix_server(
                self._handle_client,
                sock=sock,
            )
            # Why: Enforce configured socket mode (default 0o600) against other local users.
            if os.name == "posix":
                os.chmod(self.socket_path, self._socket_mode)
        except BaseException:
            if self._server is not None:
                await self.stop()
            else:
                sock.close()
                if bound:
                    self.socket_path.unlink(missing_ok=True)
            raise

    async def stop(self) -> None:
        """Close the listening server and remove the Unix socket file if owned."""
        if self._server is not None:
            server = self._server
            self._server = None
            server.close()
            await server.wait_closed()
        if self._owns_socket_file:
            self.socket_path.unlink(missing_ok=True)

    def _encode_response(self, response: IpcResponse) -> bytes:
        """Serialize and frame a response, returning a bounded error frame if oversized."""
        payload = response.model_dump_json().encode("utf-8")
        try:
            return encode_frame(payload, max_bytes=self._max_frame_bytes)
        except ValueError:
            fallback = IpcResponse(
                ok=False,
                error=CliError(
                    code="VALIDATION_ERROR",
                    message="IPC response exceeds maximum frame size",
                ),
            )
            return encode_frame(
                fallback.model_dump_json().encode("utf-8"),
                max_bytes=self._max_frame_bytes,
            )

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        acquired = False
        try:
            await asyncio.wait_for(self._semaphore.acquire(), timeout=self._io_timeout)
            acquired = True
            response = await self._dispatch_connection(reader)
            frame = self._encode_response(response)
            writer.write(frame)
            await asyncio.wait_for(writer.drain(), timeout=self._io_timeout)
        except (
            asyncio.IncompleteReadError,
            BrokenPipeError,
            ConnectionResetError,
            OSError,
            TimeoutError,
            ValueError,
        ):
            return
        finally:
            if acquired:
                self._semaphore.release()
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    async def _dispatch_connection(self, reader: asyncio.StreamReader) -> IpcResponse:
        try:
            raw_request = await asyncio.wait_for(
                read_frame(reader, max_bytes=self._max_frame_bytes),
                timeout=self._io_timeout,
            )
        except ValueError as exc:
            return IpcResponse(
                ok=False,
                error=CliError(code="VALIDATION_ERROR", message=str(exc) or "Invalid IPC frame"),
            )

        try:
            request = IpcRequest.model_validate_json(raw_request)
        except ValidationError:
            # Why: Avoid leaking raw Pydantic internals or tracebacks across the IPC boundary.
            return IpcResponse(
                ok=False,
                error=CliError(code="VALIDATION_ERROR", message="Invalid IPC request payload"),
            )

        try:
            result = self._handler(request)
            if inspect.isawaitable(result):
                data = await result
            else:
                data = result
        except IpcDomainError as exc:
            return IpcResponse(ok=False, error=exc.to_cli_error())
        except Exception as exc:
            mapped_error = _map_sqlite_error(exc)
            if mapped_error is not None:
                return IpcResponse(ok=False, error=mapped_error)
            # Why: Never leak internal exception messages or tracebacks to IPC callers.
            return IpcResponse(
                ok=False,
                error=CliError(code="VALIDATION_ERROR", message="Internal IPC handler error"),
            )

        return IpcResponse(ok=True, data=data)
