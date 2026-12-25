"""Asyncio AF_UNIX IPC server with private socket permissions and safe error mapping."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import os
import socket
import stat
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
    ) -> None:
        self.socket_path = socket_path
        self._handler = handler
        self._socket_mode = socket_mode
        self._max_frame_bytes = max_frame_bytes
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> None:
        """Create the private parent dir, bind the Unix socket, and enforce socket permissions."""
        _ensure_private_parent(self.socket_path.parent)
        _remove_stale_socket(self.socket_path)
        self._server = await asyncio.start_unix_server(
            self._handle_client,
            path=str(self.socket_path),
        )
        # Why: Enforce owner-only socket access (0o600) so unprivileged local users cannot connect.
        if os.name == "posix":
            os.chmod(self.socket_path, self._socket_mode)

    async def stop(self) -> None:
        """Close the listening server and remove the Unix socket file."""
        if self._server is not None:
            server = self._server
            self._server = None
            server.close()
            await server.wait_closed()
        self.socket_path.unlink(missing_ok=True)

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            response = await self._dispatch_connection(reader)
            payload = response.model_dump_json().encode("utf-8")
            frame = encode_frame(payload, max_bytes=self._max_frame_bytes)
            writer.write(frame)
            await writer.drain()
        except (
            asyncio.IncompleteReadError,
            BrokenPipeError,
            ConnectionResetError,
            OSError,
            ValueError,
        ):
            return
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    async def _dispatch_connection(self, reader: asyncio.StreamReader) -> IpcResponse:
        try:
            raw_request = await read_frame(reader, max_bytes=self._max_frame_bytes)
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
        except Exception:
            # Why: Never leak internal exception messages or tracebacks to IPC callers.
            return IpcResponse(
                ok=False,
                error=CliError(code="VALIDATION_ERROR", message="Internal IPC handler error"),
            )

        return IpcResponse(ok=True, data=data)
