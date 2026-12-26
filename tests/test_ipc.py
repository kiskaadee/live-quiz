"""Unit and loopback UDS integration tests for live_quiz.ipc framing, server, and client."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sqlite3
import stat
import struct
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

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
from live_quiz.schemas.cli_contracts import CliError


def _make_sqlite_error(
    exc_type: type[sqlite3.DatabaseError],
    message: str,
    errorcode: int,
) -> sqlite3.DatabaseError:
    """Create a sqlite3 error instance with an explicit C-level sqlite_errorcode."""
    err = exc_type(message)
    err.sqlite_errorcode = errorcode
    return err


def _send_raw_frame(socket_path: Path, payload: bytes, *, timeout: float = 5.0) -> IpcResponse:
    """Send a raw length-prefixed frame over AF_UNIX and decode the IpcResponse."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(str(socket_path))
        write_frame_sync(sock, payload)
        raw_response = read_frame_sync(sock)
    return IpcResponse.model_validate_json(raw_response)


# Independent exit-code contract table from docs/learningctl.md §3.
EXPECTED_EXIT_CODES: list[tuple[Any, int]] = [
    ("VALIDATION_ERROR", 2),
    ("UNSUPPORTED_SCHEMA_VERSION", 3),
    ("UNREGISTERED_WORKSPACE_MARKER", 4),
    ("NOT_FOUND", 5),
    ("ACTIVE_SESSION_EXISTS", 6),
    ("RUBRIC_ACCESS_BLOCKED", 7),
    ("CONFLICT_EVALUATION_MISMATCH", 8),
    ("WORKSPACE_NOT_FOUND", 9),
    ("NOT_PROVISIONED", 10),
    ("MISSING_OR_LOCKED", 11),
    ("CORRUPT", 12),
    ("MIGRATION_REQUIRED", 13),
    ("UNSUPPORTED_SCHEMA", 14),
    ("INVALID_STATE_TRANSITION", 15),
]


@pytest.mark.parametrize(("code", "expected_exit"), EXPECTED_EXIT_CODES)
def test_ipc_domain_error_exit_code_matches_cli_contract(code: Any, expected_exit: int) -> None:
    err = IpcDomainError(code, "error message", {"ctx": code})
    assert err.code == code
    assert err.message == "error message"
    assert err.details == {"ctx": code}
    assert err.exit_code == expected_exit

    err_no_details = IpcDomainError(code, "no details")
    assert err_no_details.details is None
    assert err_no_details.exit_code == expected_exit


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
    assert exc_info.value.exit_code == 11


@pytest.mark.parametrize("size", [1, 64])
def test_encode_frame_accepts_size_boundaries(size: int) -> None:
    payload = b"a" * size
    frame = encode_frame(payload, max_bytes=64)
    assert frame[:4] == struct.pack(">I", size)
    assert frame[4:] == payload


@pytest.mark.parametrize("size", [0, 65])
def test_encode_frame_rejects_invalid_sizes(size: int) -> None:
    payload = b"a" * size
    with pytest.raises(ValueError):
        encode_frame(payload, max_bytes=64)


@pytest.mark.parametrize("size", [1, 64])
def test_read_frame_accepts_size_boundaries(size: int) -> None:
    payload = b"a" * size
    frame = struct.pack(">I", size) + payload

    async def _read_valid() -> bytes:
        reader = asyncio.StreamReader()
        reader.feed_data(frame)
        reader.feed_eof()
        return await read_frame(reader, max_bytes=64)

    assert asyncio.run(_read_valid()) == payload


@pytest.mark.parametrize("size", [0, 65])
def test_read_frame_rejects_invalid_sizes(size: int) -> None:
    payload = b"a" * size

    async def _read_invalid() -> None:
        reader = asyncio.StreamReader()
        reader.feed_data(struct.pack(">I", size) + payload)
        reader.feed_eof()
        await read_frame(reader, max_bytes=64)

    with pytest.raises(ValueError):
        asyncio.run(_read_invalid())


@pytest.mark.parametrize("size", [1, 64])
def test_sync_frame_accepts_size_boundaries(size: int) -> None:
    payload = b"a" * size
    left, right = socket.socketpair()
    try:
        write_frame_sync(left, payload, max_bytes=64)
        received = read_frame_sync(right, max_bytes=64)
    finally:
        left.close()
        right.close()

    assert received == payload


@pytest.mark.parametrize(
    "raw_bytes",
    [
        b"",
        b"\x00\x00",
        struct.pack(">I", 10) + b"abcd",
    ],
    ids=["empty-stream", "truncated-header", "truncated-body"],
)
def test_read_frame_sync_raises_eof_on_incomplete_stream(raw_bytes: bytes) -> None:
    left, right = socket.socketpair()
    try:
        if raw_bytes:
            left.sendall(raw_bytes)
        left.shutdown(socket.SHUT_WR)
        with pytest.raises(EOFError):
            read_frame_sync(right, max_bytes=64)
    finally:
        left.close()
        right.close()


@pytest.mark.parametrize("declared_length", [0, 65], ids=["zero-length", "oversize"])
def test_read_frame_sync_rejects_invalid_frame_lengths(declared_length: int) -> None:
    left, right = socket.socketpair()
    try:
        left.sendall(struct.pack(">I", declared_length))
        left.shutdown(socket.SHUT_WR)
        with pytest.raises(ValueError):
            read_frame_sync(right, max_bytes=64)
    finally:
        left.close()
        right.close()


@pytest.mark.parametrize(
    "io_timeout",
    [0.0, -1.0, float("nan"), float("inf")],
    ids=["zero", "negative", "nan", "inf"],
)
def test_ipc_server_rejects_invalid_io_timeout(tmp_path: Path, io_timeout: float) -> None:
    socket_path = tmp_path / "lmsd.sock"

    def _handler(request: IpcRequest) -> dict[str, Any]:
        return {"ok": True}

    with pytest.raises(ValueError):
        IpcServer(socket_path, _handler, io_timeout=io_timeout)


def test_ipc_server_times_out_stalled_client(tmp_path: Path) -> None:
    socket_path = tmp_path / "lmsd.sock"

    def _handler(request: IpcRequest) -> dict[str, Any]:
        return {"ok_method": request.method}

    async def _run() -> None:
        server = IpcServer(socket_path, _handler, io_timeout=0.15)
        await server.start()
        try:
            stalled_reader, stalled_writer = await asyncio.open_unix_connection(str(socket_path))
            try:
                # Send only half of the 4-byte length prefix and stall.
                stalled_writer.write(b"\x00\x00")
                await stalled_writer.drain()
                remaining = await asyncio.wait_for(stalled_reader.read(), timeout=5.0)
                assert remaining == b""
            finally:
                stalled_writer.close()
                await stalled_writer.wait_closed()

            follow_up = await asyncio.to_thread(send_request, socket_path, "health.ping")
            assert follow_up == {"ok_method": "health.ping"}
        finally:
            await server.stop()

    asyncio.run(_run())


def test_ipc_server_bounds_concurrent_connections(tmp_path: Path) -> None:
    socket_path = tmp_path / "lmsd.sock"
    max_concurrent = 2
    num_clients = 5
    in_flight = 0
    max_in_flight = 0

    async def _run() -> None:
        nonlocal in_flight, max_in_flight
        two_entered = asyncio.Event()
        all_frames_sent = asyncio.Event()
        release = asyncio.Event()
        frames_sent = 0

        async def _handler(request: IpcRequest) -> dict[str, Any]:
            nonlocal in_flight, max_in_flight
            in_flight += 1
            if in_flight > max_in_flight:
                max_in_flight = in_flight
            if in_flight >= max_concurrent:
                two_entered.set()
            try:
                await release.wait()
                return {"echo": request.method}
            finally:
                in_flight -= 1

        async def _client(index: int) -> dict[str, Any]:
            nonlocal frames_sent
            reader, writer = await asyncio.open_unix_connection(str(socket_path))
            try:
                payload = IpcRequest(method=f"req.{index}").model_dump_json().encode("utf-8")
                writer.write(encode_frame(payload))
                await writer.drain()
                frames_sent += 1
                if frames_sent == num_clients:
                    all_frames_sent.set()
                raw_response = await read_frame(reader)
                response = IpcResponse.model_validate_json(raw_response)
                assert response.ok is True
                assert response.data is not None
                return response.data
            finally:
                writer.close()
                await writer.wait_closed()

        server = IpcServer(
            socket_path,
            _handler,
            io_timeout=5.0,
            max_concurrent_connections=max_concurrent,
        )
        await server.start()
        tasks: list[asyncio.Task[dict[str, Any]]] = []
        try:
            tasks = [asyncio.create_task(_client(i)) for i in range(num_clients)]
            await asyncio.wait_for(all_frames_sent.wait(), timeout=2.0)
            await asyncio.wait_for(two_entered.wait(), timeout=2.0)
            assert in_flight == max_concurrent
            assert max_in_flight == max_concurrent
            release.set()
            results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=5.0)
            assert results == [{"echo": f"req.{i}"} for i in range(num_clients)]
            assert max_in_flight <= max_concurrent
        finally:
            release.set()
            for task in tasks:
                if not task.done():
                    task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            await server.stop()

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("exc", "expected_code", "expected_exit"),
    [
        (sqlite3.OperationalError("database is locked"), "MISSING_OR_LOCKED", 11),
        (
            sqlite3.OperationalError("attempt to write a readonly database"),
            "MISSING_OR_LOCKED",
            11,
        ),
        (sqlite3.OperationalError("permission denied"), "MISSING_OR_LOCKED", 11),
        (
            _make_sqlite_error(sqlite3.OperationalError, "generic failure", sqlite3.SQLITE_BUSY),
            "MISSING_OR_LOCKED",
            11,
        ),
        (
            _make_sqlite_error(sqlite3.OperationalError, "generic failure", sqlite3.SQLITE_PERM),
            "MISSING_OR_LOCKED",
            11,
        ),
        (sqlite3.DatabaseError("database disk image is malformed"), "CORRUPT", 12),
        (sqlite3.DatabaseError("file is not a database"), "CORRUPT", 12),
        (
            _make_sqlite_error(sqlite3.DatabaseError, "generic failure", sqlite3.SQLITE_CORRUPT),
            "CORRUPT",
            12,
        ),
        (
            _make_sqlite_error(sqlite3.DatabaseError, "generic failure", sqlite3.SQLITE_NOTADB),
            "CORRUPT",
            12,
        ),
    ],
)
def test_ipc_server_maps_sqlite_errors_to_contract_codes(
    tmp_path: Path,
    exc: Exception,
    expected_code: str,
    expected_exit: int,
) -> None:
    socket_path = tmp_path / "lmsd.sock"

    def _handler(request: IpcRequest) -> dict[str, Any]:
        raise exc

    async def _run() -> None:
        server = IpcServer(socket_path, _handler)
        await server.start()
        try:
            with pytest.raises(IpcDomainError) as exc_info:
                await asyncio.to_thread(send_request, socket_path, "db.op")
            assert exc_info.value.code == expected_code
            assert exc_info.value.exit_code == expected_exit
        finally:
            await server.stop()

    asyncio.run(_run())


@pytest.mark.skipif(os.name != "posix", reason="POSIX chmod semantics required")
def test_ipc_server_start_cleans_up_when_chmod_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    socket_path = tmp_path / "run" / "lmsd.sock"
    real_chmod = os.chmod
    real_start_unix_server = asyncio.start_unix_server
    bound_servers: list[asyncio.AbstractServer] = []

    def _failing_chmod(path: Any, mode: int, *args: Any, **kwargs: Any) -> None:
        if Path(path) == socket_path:
            raise PermissionError("chmod failed")
        real_chmod(path, mode, *args, **kwargs)

    async def _capturing_start_unix_server(*args: Any, **kwargs: Any) -> asyncio.AbstractServer:
        srv = await real_start_unix_server(*args, **kwargs)
        bound_servers.append(srv)
        return srv

    monkeypatch.setattr("live_quiz.ipc.server.os.chmod", _failing_chmod)
    monkeypatch.setattr(asyncio, "start_unix_server", _capturing_start_unix_server)

    def _handler(request: IpcRequest) -> dict[str, Any]:
        return {"ok_method": request.method}

    async def _run() -> None:
        server = IpcServer(socket_path, _handler)
        try:
            with pytest.raises(PermissionError, match="chmod failed"):
                await server.start()

            assert len(bound_servers) == 1
            assert not bound_servers[0].is_serving()
            assert not socket_path.exists()
            with (
                socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe,
                pytest.raises(FileNotFoundError),
            ):
                probe.connect(str(socket_path))

            monkeypatch.setattr("live_quiz.ipc.server.os.chmod", real_chmod)
            rebound = IpcServer(socket_path, _handler)
            await rebound.start()
            try:
                assert await asyncio.to_thread(send_request, socket_path, "health.ping") == {
                    "ok_method": "health.ping"
                }
            finally:
                await rebound.stop()
        finally:
            for srv in bound_servers:
                if srv.is_serving():
                    srv.close()
                    await srv.wait_closed()

    asyncio.run(_run())


@pytest.mark.skipif(os.name != "posix", reason="POSIX umask semantics required")
def test_ipc_server_start_does_not_leak_or_expose_umask(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    socket_path = tmp_path / "run" / "lmsd.sock"
    ambient_umask = 0o022
    previous_umask = os.umask(ambient_umask)
    observed_umasks: list[int] = []
    real_start_unix_server = asyncio.start_unix_server
    stop_polling = asyncio.Event()

    async def _yielding_start_unix_server(*args: Any, **kwargs: Any) -> asyncio.AbstractServer:
        # Why: Yield once so a concurrent task runs during start_unix_server()
        # and catches umask=0o177 if held across an await point.
        await asyncio.sleep(0)
        return await real_start_unix_server(*args, **kwargs)

    monkeypatch.setattr(asyncio, "start_unix_server", _yielding_start_unix_server)

    def _handler(request: IpcRequest) -> dict[str, Any]:
        return {"ok": True}

    async def _poll_umask() -> None:
        while not stop_polling.is_set():
            observed_umasks.append(os.umask(ambient_umask))
            await asyncio.sleep(0)

    async def _run() -> None:
        server = IpcServer(socket_path, _handler)
        poll_task = asyncio.create_task(_poll_umask())
        try:
            await server.start()
            stop_polling.set()
            await poll_task
            assert os.umask(ambient_umask) == ambient_umask
            assert observed_umasks
            assert all(mask == ambient_umask for mask in observed_umasks)
        finally:
            stop_polling.set()
            poll_task.cancel()
            await asyncio.gather(poll_task, return_exceptions=True)
            await server.stop()

    try:
        asyncio.run(_run())
        assert os.umask(ambient_umask) == ambient_umask
    finally:
        os.umask(previous_umask)


def test_ipc_server_returns_validation_error_for_oversized_response(tmp_path: Path) -> None:
    socket_path = tmp_path / "lmsd.sock"

    def _handler(request: IpcRequest) -> dict[str, Any]:
        return {"blob": "x" * 1024}

    async def _run() -> None:
        server = IpcServer(socket_path, _handler, max_frame_bytes=256)
        await server.start()
        try:
            with pytest.raises(IpcDomainError) as exc_info:
                await asyncio.to_thread(
                    send_request,
                    socket_path,
                    "blob.get",
                    max_frame_bytes=256,
                )
            err = exc_info.value
            assert err.code == "VALIDATION_ERROR"
            assert err.exit_code == 2
            assert "maximum frame size" in err.message.lower() or (
                "frame" in err.message.lower() and "max" in err.message.lower()
            )
        finally:
            await server.stop()

    asyncio.run(_run())


def test_ipc_server_refuses_regular_file_collision(tmp_path: Path) -> None:
    socket_path = tmp_path / "lmsd.sock"
    sentinel = b"existing regular file"
    socket_path.write_bytes(sentinel)

    def _handler(request: IpcRequest) -> dict[str, Any]:
        return {"ok": True}

    async def _run() -> None:
        server = IpcServer(socket_path, _handler)
        with pytest.raises(IpcDomainError) as exc_info:
            await server.start()
        assert exc_info.value.code == "MISSING_OR_LOCKED"
        assert exc_info.value.exit_code == 11

    asyncio.run(_run())
    assert socket_path.exists()
    assert socket_path.read_bytes() == sentinel


def test_ipc_server_removes_stale_unix_socket(tmp_path: Path) -> None:
    socket_path = tmp_path / "lmsd.sock"
    stale_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale_sock.bind(str(socket_path))
    stale_sock.close()
    assert stat.S_ISSOCK(socket_path.lstat().st_mode)

    def _handler(request: IpcRequest) -> dict[str, Any]:
        return {"recovered": True}

    async def _run() -> None:
        server = IpcServer(socket_path, _handler)
        await server.start()
        try:
            data = await asyncio.to_thread(send_request, socket_path, "health.ping")
            assert data == {"recovered": True}
        finally:
            await server.stop()

    asyncio.run(_run())
    assert not socket_path.exists()


def test_ipc_server_refuses_live_listener_socket(tmp_path: Path) -> None:
    socket_path = tmp_path / "lmsd.sock"

    def _handler(request: IpcRequest) -> dict[str, Any]:
        return {"alive": True}

    async def _run() -> None:
        live_server = IpcServer(socket_path, _handler)
        await live_server.start()
        try:
            duplicate_server = IpcServer(socket_path, _handler)
            with pytest.raises(IpcDomainError) as exc_info:
                await duplicate_server.start()
            assert exc_info.value.code == "MISSING_OR_LOCKED"
            assert exc_info.value.exit_code == 11
            assert socket_path.exists()
            assert await asyncio.to_thread(send_request, socket_path, "health.ping") == {
                "alive": True
            }
        finally:
            await live_server.stop()

    asyncio.run(_run())


def test_send_request_surfaces_corrupt_error_response(tmp_path: Path) -> None:
    socket_path = tmp_path / "corrupt.sock"
    response_payload = (
        IpcResponse(
            ok=False,
            error=CliError(code="CORRUPT", message="db header corrupt", details={"page": 0}),
        )
        .model_dump_json()
        .encode("utf-8")
    )

    async def _serve_once(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await read_frame(reader)
            writer.write(encode_frame(response_payload))
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def _run() -> None:
        server = await asyncio.start_unix_server(_serve_once, path=str(socket_path))
        try:
            with pytest.raises(IpcDomainError) as exc_info:
                await asyncio.to_thread(send_request, socket_path, "db.check")
            err = exc_info.value
            assert err.code == "CORRUPT"
            assert err.exit_code == 12
            assert err.message == "db header corrupt"
            assert err.details == {"page": 0}
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(_run())
