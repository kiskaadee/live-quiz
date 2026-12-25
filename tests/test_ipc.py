"""Unit and loopback UDS integration tests for live_quiz.ipc framing, server, and client."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import stat
import struct
from pathlib import Path
from typing import Any

import pytest
from live_quiz.ipc import (
    MAX_FRAME_BYTES,
    IpcDomainError,
    IpcRequest,
    IpcResponse,
    IpcServer,
    encode_frame,
    read_frame,
    read_frame_sync,
    send_request,
    write_frame_sync,
)
from pydantic import ValidationError

from live_quiz.schemas.cli_contracts import CliError, exit_code_for_error


def _send_raw_frame(socket_path: Path, payload: bytes, *, timeout: float = 5.0) -> IpcResponse:
    """Send a raw length-prefixed frame over AF_UNIX and decode the IpcResponse."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(str(socket_path))
        write_frame_sync(sock, payload)
        raw_response = read_frame_sync(sock)
    return IpcResponse.model_validate_json(raw_response)


def test_ipc_domain_error_exit_code_matches_cli_contract() -> None:
    validation_err = IpcDomainError("VALIDATION_ERROR", "bad input", {"field": "method"})
    assert validation_err.code == "VALIDATION_ERROR"
    assert validation_err.message == "bad input"
    assert validation_err.details == {"field": "method"}
    assert validation_err.exit_code == 2
    assert validation_err.exit_code == exit_code_for_error("VALIDATION_ERROR")

    not_found_err = IpcDomainError("NOT_FOUND", "missing item")
    assert not_found_err.details is None
    assert not_found_err.exit_code == 5
    assert not_found_err.exit_code == exit_code_for_error("NOT_FOUND")

    locked_err = IpcDomainError("MISSING_OR_LOCKED", "daemon offline")
    assert locked_err.exit_code == exit_code_for_error("MISSING_OR_LOCKED")


def test_ipc_request_and_response_enforce_invariants() -> None:
    req = IpcRequest(method="ping")
    assert req.ipc_version == 1
    assert req.params == {}

    ok_resp = IpcResponse(ok=True, data={"status": "alive"})
    assert ok_resp.ipc_version == 1
    assert ok_resp.error is None

    err_resp = IpcResponse(
        ok=False,
        error=CliError(code="VALIDATION_ERROR", message="invalid payload"),
    )
    assert err_resp.data is None

    with pytest.raises(ValidationError):
        IpcResponse(ok=True, data=None)

    with pytest.raises(ValidationError):
        IpcResponse(
            ok=True,
            data={"ok": True},
            error=CliError(code="VALIDATION_ERROR", message="should not be set"),
        )

    with pytest.raises(ValidationError):
        IpcResponse(ok=False, error=None)

    with pytest.raises(ValidationError):
        IpcResponse(
            ok=False,
            data={"unexpected": True},
            error=CliError(code="VALIDATION_ERROR", message="bad"),
        )


def test_encode_and_read_frame_round_trip() -> None:
    payload = b'{"ipc_version":1,"method":"ping","params":{}}'
    frame = encode_frame(payload)
    assert frame[:4] == struct.pack(">I", len(payload))
    assert frame[4:] == payload

    async def _run() -> bytes:
        reader = asyncio.StreamReader()
        reader.feed_data(frame)
        reader.feed_eof()
        return await read_frame(reader)

    assert asyncio.run(_run()) == payload


def test_encode_frame_rejects_oversized_payload() -> None:
    oversized = b"x" * (MAX_FRAME_BYTES + 1)
    with pytest.raises(ValueError):
        encode_frame(oversized)


def test_read_frame_rejects_zero_length_frame() -> None:
    async def _run() -> None:
        reader = asyncio.StreamReader()
        reader.feed_data(struct.pack(">I", 0))
        reader.feed_eof()
        await read_frame(reader)

    with pytest.raises(ValueError):
        asyncio.run(_run())


def test_read_frame_rejects_frame_exceeding_max_bytes() -> None:
    async def _run() -> None:
        reader = asyncio.StreamReader()
        reader.feed_data(struct.pack(">I", 128) + b"a" * 128)
        reader.feed_eof()
        await read_frame(reader, max_bytes=64)

    with pytest.raises(ValueError):
        asyncio.run(_run())


def test_read_frame_raises_incomplete_read_on_eof_mid_frame() -> None:
    async def _run() -> None:
        reader = asyncio.StreamReader()
        reader.feed_data(struct.pack(">I", 10) + b"short")
        reader.feed_eof()
        await read_frame(reader)

    with pytest.raises(asyncio.IncompleteReadError):
        asyncio.run(_run())


def test_sync_frame_round_trip() -> None:
    payload = b'{"hello":"world"}'
    left, right = socket.socketpair()
    try:
        write_frame_sync(left, payload)
        received = read_frame_sync(right)
    finally:
        left.close()
        right.close()

    assert received == payload


def test_ipc_server_socket_mode_and_clean_stop(tmp_path: Path) -> None:
    socket_path = tmp_path / "run" / "lmsd.sock"

    def _handler(request: IpcRequest) -> dict[str, Any]:
        return {"echo": request.method}

    async def _run() -> None:
        server = IpcServer(socket_path, _handler)
        await server.start()
        try:
            assert socket_path.exists()
            if os.name == "posix":
                mode = stat.S_IMODE(socket_path.stat().st_mode)
                assert mode == 0o600
                parent_mode = stat.S_IMODE(socket_path.parent.stat().st_mode)
                assert parent_mode == 0o700
        finally:
            await server.stop()
        assert not socket_path.exists()

    asyncio.run(_run())


def test_ipc_server_and_client_round_trip(tmp_path: Path) -> None:
    socket_path = tmp_path / "lmsd.sock"

    async def _handler(request: IpcRequest) -> dict[str, Any]:
        return {"method": request.method, "received": request.params}

    async def _run() -> dict[str, Any]:
        server = IpcServer(socket_path, _handler)
        await server.start()
        try:
            return await asyncio.to_thread(
                send_request,
                socket_path,
                "status.get",
                {"include_abandoned": False},
            )
        finally:
            await server.stop()

    data = asyncio.run(_run())
    assert data == {
        "method": "status.get",
        "received": {"include_abandoned": False},
    }


def test_ipc_server_propagates_domain_error(tmp_path: Path) -> None:
    socket_path = tmp_path / "lmsd.sock"
    expected_details: dict[str, Any] = {"attempt_id": "att-missing"}

    def _handler(request: IpcRequest) -> dict[str, Any]:
        raise IpcDomainError("NOT_FOUND", "attempt not found", expected_details)

    async def _run() -> None:
        server = IpcServer(socket_path, _handler)
        await server.start()
        try:
            with pytest.raises(IpcDomainError) as exc_info:
                await asyncio.to_thread(send_request, socket_path, "attempt.show", {"id": "att-1"})
            err = exc_info.value
            assert err.code == "NOT_FOUND"
            assert err.message == "attempt not found"
            assert err.details == expected_details
            assert err.exit_code == 5
        finally:
            await server.stop()

    asyncio.run(_run())


def test_ipc_server_handles_malformed_json_and_invalid_request_without_crashing(
    tmp_path: Path,
) -> None:
    socket_path = tmp_path / "lmsd.sock"

    def _handler(request: IpcRequest) -> dict[str, Any]:
        return {"ok_method": request.method}

    async def _run() -> None:
        server = IpcServer(socket_path, _handler)
        await server.start()
        try:
            malformed_resp = await asyncio.to_thread(_send_raw_frame, socket_path, b"{not json")
            assert malformed_resp.ok is False
            assert malformed_resp.error is not None
            assert malformed_resp.error.code == "VALIDATION_ERROR"

            invalid_req_payload = json.dumps(
                {"ipc_version": 1, "method": "", "params": {}, "extra": True}
            ).encode("utf-8")
            invalid_resp = await asyncio.to_thread(
                _send_raw_frame, socket_path, invalid_req_payload
            )
            assert invalid_resp.ok is False
            assert invalid_resp.error is not None
            assert invalid_resp.error.code == "VALIDATION_ERROR"

            follow_up = await asyncio.to_thread(send_request, socket_path, "health.ping")
            assert follow_up == {"ok_method": "health.ping"}
        finally:
            await server.stop()

    asyncio.run(_run())


def test_send_request_missing_socket_raises_missing_or_locked(tmp_path: Path) -> None:
    missing_socket = tmp_path / "does-not-exist.sock"
    with pytest.raises(IpcDomainError) as exc_info:
        send_request(missing_socket, "health.ping")
    assert exc_info.value.code == "MISSING_OR_LOCKED"
    assert exc_info.value.exit_code == exit_code_for_error("MISSING_OR_LOCKED")
