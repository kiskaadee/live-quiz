"""Private AF_UNIX IPC protocol, server, client, and error contracts for lmsd/learningctl."""

from live_quiz.ipc.client import send_request
from live_quiz.ipc.errors import IpcDomainError
from live_quiz.ipc.protocol import (
    IPC_VERSION,
    MAX_FRAME_BYTES,
    IpcRequest,
    IpcResponse,
    encode_frame,
    read_frame,
    read_frame_sync,
    write_frame_sync,
)
from live_quiz.ipc.server import IpcHandler, IpcServer

__all__ = [
    "IPC_VERSION",
    "MAX_FRAME_BYTES",
    "IpcDomainError",
    "IpcHandler",
    "IpcRequest",
    "IpcResponse",
    "IpcServer",
    "encode_frame",
    "read_frame",
    "read_frame_sync",
    "send_request",
    "write_frame_sync",
]
