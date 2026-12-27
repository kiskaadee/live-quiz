"""Synchronous AF_UNIX IPC client used by learningctl."""

from __future__ import annotations

import socket
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from pydantic_core import PydanticSerializationError

from live_quiz.ipc.errors import IpcDomainError
from live_quiz.ipc.protocol import (
    MAX_FRAME_BYTES,
    IpcRequest,
    IpcResponse,
    read_frame_sync,
    write_frame_sync,
)


def send_request(
    socket_path: Path,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    timeout: float = 10.0,
    max_frame_bytes: int = MAX_FRAME_BYTES,
) -> dict[str, Any]:
    """Send a single IPC request over AF_UNIX and return the response data dictionary."""
    request = IpcRequest(method=method, params=params if params is not None else {})
    try:
        payload = request.model_dump_json().encode("utf-8")
    except (PydanticSerializationError, ValueError) as exc:
        raise IpcDomainError(
            "VALIDATION_ERROR",
            f"Failed to serialize IPC request: {exc}",
        ) from exc

    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(str(socket_path))
            write_frame_sync(sock, payload, max_bytes=max_frame_bytes)
            raw_response = read_frame_sync(sock, max_bytes=max_frame_bytes)
    except (
        FileNotFoundError,
        ConnectionRefusedError,
        PermissionError,
        TimeoutError,
        OSError,
    ) as exc:
        raise IpcDomainError(
            "MISSING_OR_LOCKED",
            f"Unable to reach lmsd IPC socket at {socket_path}: {exc}",
        ) from exc
    except (EOFError, ValueError) as exc:
        raise IpcDomainError(
            "CORRUPT",
            f"Invalid IPC response frame received from lmsd: {exc}",
        ) from exc

    try:
        response = IpcResponse.model_validate_json(raw_response)
    except ValidationError as exc:
        raise IpcDomainError(
            "CORRUPT",
            "Malformed IPC response envelope received from lmsd",
        ) from exc

    if response.ok:
        if response.data is None:
            raise IpcDomainError("CORRUPT", "Malformed IPC success response missing data")
        return response.data

    assert response.error is not None
    raise IpcDomainError(response.error.code, response.error.message, response.error.details)
