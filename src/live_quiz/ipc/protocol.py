"""Length-prefixed JSON framing and strict Pydantic v2 envelopes for UDS IPC."""

from __future__ import annotations

import asyncio
import socket
import struct
from typing import Any, Literal

from pydantic import Field, model_validator

from live_quiz.schemas import CliError, StrictBaseModel
from live_quiz.schemas.contracts import NonEmptyStr

IPC_VERSION: Literal[1] = 1
# Why: Cap frame sizes so a malformed or hostile peer cannot exhaust daemon memory.
MAX_FRAME_BYTES: int = 16 * 1024 * 1024
_LENGTH_STRUCT = struct.Struct(">I")


class IpcRequest(StrictBaseModel):
    """Strict request envelope sent from learningctl to lmsd over AF_UNIX."""

    ipc_version: Literal[1] = IPC_VERSION
    method: NonEmptyStr
    params: dict[str, Any] = Field(default_factory=dict)


class IpcResponse(StrictBaseModel):
    """Strict response envelope returned from lmsd to learningctl over AF_UNIX."""

    ipc_version: Literal[1] = IPC_VERSION
    ok: bool
    data: dict[str, Any] | None = None
    error: CliError | None = None

    @model_validator(mode="after")
    def _validate_envelope_consistency(self) -> IpcResponse:
        if self.ok:
            if self.data is None:
                raise ValueError("IpcResponse with ok=True must include data")
            if self.error is not None:
                raise ValueError("IpcResponse with ok=True must not include error")
        else:
            if self.error is None:
                raise ValueError("IpcResponse with ok=False must include error")
            if self.data is not None:
                raise ValueError("IpcResponse with ok=False must not include data")
        return self


def encode_frame(payload: bytes, *, max_bytes: int = MAX_FRAME_BYTES) -> bytes:
    """Prefix a non-empty byte payload with its 4-byte big-endian unsigned length."""
    length = len(payload)
    if length == 0:
        raise ValueError("IPC frame payload must not be empty")
    if length > max_bytes:
        raise ValueError(f"IPC frame size {length} exceeds maximum {max_bytes} bytes")
    return _LENGTH_STRUCT.pack(length) + payload


async def read_frame(
    reader: asyncio.StreamReader,
    *,
    max_bytes: int = MAX_FRAME_BYTES,
) -> bytes:
    """Read and validate a single length-prefixed frame from an asyncio StreamReader."""
    header = await reader.readexactly(_LENGTH_STRUCT.size)
    (length,) = _LENGTH_STRUCT.unpack(header)
    if length <= 0:
        raise ValueError("IPC frame length must be positive")
    if length > max_bytes:
        raise ValueError(f"IPC frame size {length} exceeds maximum {max_bytes} bytes")
    return await reader.readexactly(length)


def _read_exactly_sync(sock: socket.socket, size: int) -> bytes:
    """Read exactly size bytes from a blocking socket, raising EOFError on early close."""
    chunks = bytearray()
    while len(chunks) < size:
        chunk = sock.recv(size - len(chunks))
        if not chunk:
            raise EOFError(f"Unexpected EOF after reading {len(chunks)} of {size} bytes")
        chunks.extend(chunk)
    return bytes(chunks)


def write_frame_sync(
    sock: socket.socket,
    payload: bytes,
    *,
    max_bytes: int = MAX_FRAME_BYTES,
) -> None:
    """Write a single length-prefixed frame to a blocking socket."""
    sock.sendall(encode_frame(payload, max_bytes=max_bytes))


def read_frame_sync(
    sock: socket.socket,
    *,
    max_bytes: int = MAX_FRAME_BYTES,
) -> bytes:
    """Read and validate a single length-prefixed frame from a blocking socket."""
    header = _read_exactly_sync(sock, _LENGTH_STRUCT.size)
    (length,) = _LENGTH_STRUCT.unpack(header)
    if length <= 0:
        raise ValueError("IPC frame length must be positive")
    if length > max_bytes:
        raise ValueError(f"IPC frame size {length} exceeds maximum {max_bytes} bytes")
    return _read_exactly_sync(sock, length)
