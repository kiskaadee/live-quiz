"""Tests for the hardened loopback FastAPI server (T3 / AC-SEC-01..06, AC-TIM-02..04)."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from collections.abc import Iterator, Mapping, MutableMapping
from pathlib import Path
from typing import Any, Self, cast
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi import FastAPI

from live_quiz.http import create_app, set_allowed_port
from live_quiz.ipc.protocol import IpcRequest
from live_quiz.services.core import CoreService
from live_quiz.services.session import SessionService
from live_quiz.store.migrations import apply_migrations
from live_quiz.store.schema import configure_connection

_NS_PER_SECOND = 1_000_000_000
_FORBIDDEN_RUBRIC_KEYS = frozenset(
    {
        "criteria",
        "expected_answer",
        "attainment_levels",
        "failure_modes",
        "misconception_signatures",
        "rubric",
        "rubric_json",
        "rubric_hash",
    }
)


class _SyncAsgiClient:
    """Strictly typed synchronous wrapper over ``httpx.AsyncClient`` + ``ASGITransport``."""

    def __init__(self, app: FastAPI, *, base_url: str) -> None:
        self._app = app
        self._base_url = base_url
        self.cookies = httpx.Cookies()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        self.cookies.clear()

    def request(
        self,
        method: str,
        path: str,
        *,
        headers: Mapping[str, str] | list[tuple[str, str]] | None = None,
        json: Any = None,
        content: bytes | str | None = None,
        follow_redirects: bool = False,
    ) -> httpx.Response:
        async def _send() -> httpx.Response:
            transport = httpx.ASGITransport(app=self._app)
            async with httpx.AsyncClient(
                transport=transport,
                base_url=self._base_url,
                cookies=self.cookies,
            ) as async_client:
                response = await async_client.request(
                    method,
                    path,
                    headers=headers,
                    json=json,
                    content=content,
                    follow_redirects=follow_redirects,
                )
                for cookie in async_client.cookies.jar:
                    self.cookies.jar.set_cookie(cookie)
                return response

        return asyncio.run(_send())

    def get(
        self,
        path: str,
        *,
        headers: Mapping[str, str] | list[tuple[str, str]] | None = None,
        follow_redirects: bool = False,
    ) -> httpx.Response:
        return self.request("GET", path, headers=headers, follow_redirects=follow_redirects)

    def put(
        self,
        path: str,
        *,
        headers: Mapping[str, str] | list[tuple[str, str]] | None = None,
        json: Any = None,
        content: bytes | str | None = None,
    ) -> httpx.Response:
        return self.request("PUT", path, headers=headers, json=json, content=content)

    def post(
        self,
        path: str,
        *,
        headers: Mapping[str, str] | list[tuple[str, str]] | None = None,
        json: Any = None,
        content: bytes | str | None = None,
    ) -> httpx.Response:
        return self.request("POST", path, headers=headers, json=json, content=content)


class _FakeClocks:
    """Deterministic monotonic (ns) and UTC wall-clock ISO-8601 clocks."""

    def __init__(
        self,
        *,
        mono_ns: int = 1_000_000_000,
        wall_iso: str = "2026-12-27T08:00:00Z",
    ) -> None:
        self.mono_ns = mono_ns
        self.wall_iso = wall_iso

    def monotonic(self) -> int:
        return self.mono_ns

    def wall(self) -> str:
        return self.wall_iso


def _extract_token(launch_url: str) -> str:
    parsed = urlparse(launch_url)
    tokens = parse_qs(parsed.query).get("token", [])
    assert len(tokens) == 1
    return tokens[0]


def _parse_csp(header_value: str) -> dict[str, list[str]]:
    directives: dict[str, list[str]] = {}
    for raw_part in header_value.split(";"):
        part = raw_part.strip()
        if not part:
            continue
        tokens = part.split()
        directives[tokens[0].lower()] = [tok.lower() for tok in tokens[1:]]
    return directives


def _assert_csp_headers(headers: httpx.Headers) -> None:
    csp = headers.get("content-security-policy")
    assert csp is not None, "Missing Content-Security-Policy header"
    directives = _parse_csp(csp)
    assert directives.get("default-src") == ["'self'"]
    script_src = directives.get("script-src", [])
    assert "'self'" in script_src
    assert "'unsafe-inline'" not in script_src
    assert "'unsafe-eval'" not in script_src
    assert directives.get("connect-src") == ["'self'"]
    assert directives.get("object-src") == ["'none'"]


def _assert_sensitive_headers(headers: httpx.Headers) -> None:
    _assert_csp_headers(headers)
    assert headers.get("referrer-policy") == "no-referrer"
    cache_control = headers.get("cache-control", "")
    assert "no-store" in cache_control.lower()


def _collect_keys_recursively(value: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(value, dict):
        for k, v in cast(dict[Any, Any], value).items():
            found.add(str(k))
            found.update(_collect_keys_recursively(v))
    elif isinstance(value, list):
        for item in cast(list[Any], value):
            found.update(_collect_keys_recursively(item))
    return found


def _make_questionnaire(
    objective_id: str,
    *,
    timing: dict[str, Any],
    title: str = "HTTP API Quiz",
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "title": title,
        "objectives": [objective_id],
        "timing": timing,
        "questions": [
            {
                "id": "q1",
                "type": "text",
                "prompt": "Explain idempotency.",
                "objectives": [objective_id],
                "multiline": True,
            },
            {
                "id": "q2",
                "type": "select",
                "prompt": "Select valid HTTP methods.",
                "objectives": [objective_id],
                "selection_mode": "multiple",
                "options": [
                    {"id": "get", "label": "GET"},
                    {"id": "put", "label": "PUT"},
                ],
            },
        ],
    }


def _make_rubric(objective_id: str) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "criteria": [
            {
                "criterion_id": "c1",
                "question_id": "q1",
                "objective_id": objective_id,
                "expected_answer": "SECRET_EXPECTED_ANSWER_Q1",
                "attainment_levels": {
                    "COMPLETE": "States repeat-safety clearly.",
                    "PARTIAL": "Mentions repeat requests vaguely.",
                    "INSUFFICIENT": "Incorrect definition.",
                },
                "failure_modes": ["CONCEPTUAL"],
                "misconception_signatures": ["Confuses idempotency with immutability"],
            },
            {
                "criterion_id": "c2",
                "question_id": "q2",
                "objective_id": objective_id,
                "expected_answer": "SECRET_EXPECTED_ANSWER_Q2",
                "attainment_levels": {
                    "COMPLETE": "Selects GET and PUT.",
                    "PARTIAL": "Selects one valid option.",
                    "INSUFFICIENT": "Selects none.",
                },
                "failure_modes": ["OMISSION"],
                "misconception_signatures": ["Misses PUT"],
            },
        ],
    }


@pytest.fixture()
def db_conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    # ASGITransport runs requests via asyncio inside the fixture lifecycle.
    conn = sqlite3.connect(tmp_path / "lms.db", check_same_thread=False)
    configure_connection(conn)
    apply_migrations(conn)
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture()
def clocks() -> _FakeClocks:
    return _FakeClocks()


@pytest.fixture()
def world(db_conn: sqlite3.Connection, clocks: _FakeClocks) -> dict[str, str]:
    core = CoreService(db_conn, clock=clocks.wall)
    ws = core.dispatch(
        IpcRequest(method="workspace.init", params={"root_path": "/tmp/ws-http", "name": "http"})
    )
    obj = core.dispatch(
        IpcRequest(
            method="catalog.add_objective",
            params={
                "title": "Understand HTTP security",
                "evidence": "Explains CSP, Host/Origin validation, and cookie scoping.",
                "competency_ids": [],
            },
        )
    )
    timed = core.dispatch(
        IpcRequest(
            method="assessment.register",
            params={
                "workspace_id": ws["workspace_id"],
                "questionnaire": _make_questionnaire(
                    obj["objective_id"],
                    timing={"mode": "timed", "time_limit_seconds": 60},
                    title="Timed HTTP Quiz",
                ),
                "rubric": _make_rubric(obj["objective_id"]),
            },
        )
    )
    untimed = core.dispatch(
        IpcRequest(
            method="assessment.register",
            params={
                "workspace_id": ws["workspace_id"],
                "questionnaire": _make_questionnaire(
                    obj["objective_id"],
                    timing={"mode": "untimed"},
                    title="Untimed HTTP Quiz",
                ),
                "rubric": _make_rubric(obj["objective_id"]),
            },
        )
    )
    return {
        "workspace_id": ws["workspace_id"],
        "objective_id": obj["objective_id"],
        "timed_assessment_id": timed["assessment_id"],
        "untimed_assessment_id": untimed["assessment_id"],
    }


@pytest.fixture()
def session_service(db_conn: sqlite3.Connection, clocks: _FakeClocks) -> SessionService:
    return SessionService(
        db_conn,
        http_host="127.0.0.1",
        http_port=8765,
        monotonic_clock=clocks.monotonic,
        wall_clock=clocks.wall,
    )


@pytest.fixture()
def static_dir(tmp_path: Path) -> Path:
    root = tmp_path / "dist"
    assets = root / "assets"
    assets.mkdir(parents=True)
    (root / "index.html").write_text(
        "<!doctype html><html><body><script src='/assets/app.js'></script></body></html>",
        encoding="utf-8",
    )
    (assets / "app.js").write_text("console.log('live-quiz');", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("TOP_SECRET", encoding="utf-8")
    return root


@pytest.fixture()
def client(session_service: SessionService, static_dir: Path) -> Iterator[_SyncAsgiClient]:
    app = create_app(
        session_service,
        host="127.0.0.1",
        port=8765,
        static_dir=static_dir,
    )
    with _SyncAsgiClient(app, base_url="http://127.0.0.1:8765") as test_client:
        yield test_client


def _raw_asgi_request(
    app: FastAPI,
    *,
    method: str,
    path: str,
    raw_headers: list[tuple[bytes, bytes]],
    chunks: list[bytes],
) -> tuple[int, dict[str, Any]]:
    messages: list[MutableMapping[str, Any]] = []
    chunk_iter = iter(chunks or [b""])

    async def _call() -> None:
        scope: dict[str, Any] = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "headers": raw_headers,
        }

        async def _receive() -> dict[str, Any]:
            body = next(chunk_iter, b"")
            return {"type": "http.request", "body": body, "more_body": False}

        async def _send(message: MutableMapping[str, Any]) -> None:
            messages.append(message)

        await app(scope, _receive, _send)

    asyncio.run(_call())
    start = next(m for m in messages if m["type"] == "http.response.start")
    body_bytes = b"".join(
        bytes(m.get("body", b"")) for m in messages if m["type"] == "http.response.body"
    )
    payload: dict[str, Any] = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
    return int(start["status"]), payload


def _bootstrap_client(
    client: _SyncAsgiClient,
    session_service: SessionService,
    *,
    assessment_id: str,
    workspace_id: str,
) -> tuple[dict[str, Any], str]:
    started = session_service.start(assessment_id, workspace_id)
    token = _extract_token(started["launch_url"])
    resp = client.get(f"/session/bootstrap?token={token}", follow_redirects=False)
    assert resp.status_code == 303
    cookie_val = resp.cookies.get("lms_session")
    assert cookie_val
    return started, cookie_val


class TestSecurityHeaders:
    """AC-SEC-06: CSP, Referrer-Policy, and Cache-Control headers."""

    def test_static_root_includes_strict_csp(self, client: _SyncAsgiClient) -> None:
        resp = client.get("/")
        assert resp.status_code == 200
        _assert_csp_headers(resp.headers)

    def test_bootstrap_and_api_include_no_referrer_and_no_store(
        self,
        client: _SyncAsgiClient,
        session_service: SessionService,
        world: dict[str, str],
    ) -> None:
        started = session_service.start(world["untimed_assessment_id"], world["workspace_id"])
        token = _extract_token(started["launch_url"])

        boot_resp = client.get(f"/session/bootstrap?token={token}", follow_redirects=False)
        assert boot_resp.status_code == 303
        _assert_sensitive_headers(boot_resp.headers)

        api_resp = client.get("/api/session")
        assert api_resp.status_code == 200
        _assert_sensitive_headers(api_resp.headers)

    def test_error_responses_include_security_headers(self, client: _SyncAsgiClient) -> None:
        unauth = client.get("/api/session")
        assert unauth.status_code == 403
        _assert_sensitive_headers(unauth.headers)

        bad_boot = client.get("/session/bootstrap?token=invalid", follow_redirects=False)
        assert bad_boot.status_code == 403
        _assert_sensitive_headers(bad_boot.headers)


class TestHostAndOriginAllowlist:
    """AC-SEC-05(a): strict Host and Origin allowlist matching bound loopback port."""

    @pytest.mark.parametrize(
        "forged_host",
        [
            "evil.com",
            "evil.com:8765",
            "127.0.0.1:9999",
            "localhost:8765",
            "",
            "127.0.0.1",
            "127.0.0.1:8765.",
        ],
    )
    def test_forged_host_header_rejected(self, client: _SyncAsgiClient, forged_host: str) -> None:
        resp = client.get("/", headers={"host": forged_host})
        assert resp.status_code == 403
        _assert_csp_headers(resp.headers)

    def test_duplicate_host_or_origin_headers_rejected(
        self,
        client: _SyncAsgiClient,
    ) -> None:
        dup_host = client.get(
            "/",
            headers=[("host", "127.0.0.1:8765"), ("host", "127.0.0.1:8765")],
        )
        assert dup_host.status_code == 403
        _assert_csp_headers(dup_host.headers)

        dup_origin = client.get(
            "/",
            headers=[
                ("host", "127.0.0.1:8765"),
                ("origin", "http://127.0.0.1:8765"),
                ("origin", "http://127.0.0.1:8765"),
            ],
        )
        assert dup_origin.status_code == 403
        _assert_csp_headers(dup_origin.headers)

    @pytest.mark.parametrize(
        ("port", "raw_headers"),
        [
            (8765, []),
            (0, [(b"host", b"127.0.0.1:876\xb2")]),
            (8765, [(b"host", b"127.0.0.1:876\xb2")]),
        ],
    )
    def test_missing_and_unicode_digit_host_rejected_at_asgi_scope(
        self,
        session_service: SessionService,
        static_dir: Path,
        port: int,
        raw_headers: list[tuple[bytes, bytes]],
    ) -> None:
        app = create_app(session_service, host="127.0.0.1", port=port, static_dir=static_dir)
        messages: list[MutableMapping[str, Any]] = []

        async def _call() -> None:
            scope: dict[str, Any] = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": "/",
                "raw_path": b"/",
                "query_string": b"",
                "headers": raw_headers,
            }

            async def _receive() -> dict[str, Any]:
                return {"type": "http.request", "body": b"", "more_body": False}

            async def _send(message: MutableMapping[str, Any]) -> None:
                messages.append(message)

            await app(scope, _receive, _send)

        asyncio.run(_call())
        start = next(m for m in messages if m["type"] == "http.response.start")
        assert start["status"] == 403

    @pytest.mark.parametrize(
        ("method", "path", "body"),
        [
            ("PUT", "/api/session/responses/q1", {"payload": "draft", "status": "DRAFT"}),
            ("POST", "/api/session/pause", None),
        ],
    )
    @pytest.mark.parametrize(
        "sec_fetch_headers",
        [
            [("sec-fetch-site", "cross-site")],
            [("sec-fetch-site", "same-site")],
            [("sec-fetch-site", "none")],
            [("sec-fetch-site", "same-origin"), ("sec-fetch-site", "same-origin")],
        ],
    )
    def test_disallowed_sec_fetch_site_rejected(
        self,
        client: _SyncAsgiClient,
        session_service: SessionService,
        world: dict[str, str],
        method: str,
        path: str,
        body: dict[str, Any] | None,
        sec_fetch_headers: list[tuple[str, str]],
    ) -> None:
        _bootstrap_client(
            client,
            session_service,
            assessment_id=world["untimed_assessment_id"],
            workspace_id=world["workspace_id"],
        )
        resp = client.request(method, path, json=body, headers=sec_fetch_headers)
        assert resp.status_code == 403

    @pytest.mark.parametrize(
        ("method", "path", "body"),
        [
            ("PUT", "/api/session/responses/q1", {"payload": "draft", "status": "DRAFT"}),
            ("POST", "/api/session/pause", None),
        ],
    )
    def test_same_origin_sec_fetch_site_allowed(
        self,
        client: _SyncAsgiClient,
        session_service: SessionService,
        world: dict[str, str],
        method: str,
        path: str,
        body: dict[str, Any] | None,
    ) -> None:
        _bootstrap_client(
            client,
            session_service,
            assessment_id=world["untimed_assessment_id"],
            workspace_id=world["workspace_id"],
        )
        resp = client.request(
            method,
            path,
            json=body,
            headers=[("sec-fetch-site", "same-origin")],
        )
        assert resp.status_code != 403
        assert resp.status_code == 200

    @pytest.mark.parametrize(
        "bad_origin",
        [
            "http://evil.com",
            "https://127.0.0.1:8765",
            "http://127.0.0.1:9999",
            "null",
        ],
    )
    def test_cross_origin_header_rejected(
        self,
        client: _SyncAsgiClient,
        session_service: SessionService,
        world: dict[str, str],
        bad_origin: str,
    ) -> None:
        _bootstrap_client(
            client,
            session_service,
            assessment_id=world["untimed_assessment_id"],
            workspace_id=world["workspace_id"],
        )

        get_resp = client.get("/api/session", headers={"origin": bad_origin})
        assert get_resp.status_code == 403

        put_resp = client.put(
            "/api/session/responses/q1",
            json={"payload": "draft", "status": "DRAFT"},
            headers={"origin": bad_origin},
        )
        assert put_resp.status_code == 403

        post_resp = client.post("/api/session/pause", headers={"origin": bad_origin})
        assert post_resp.status_code == 403

    def test_same_origin_allowed_for_reads_and_mutations(
        self,
        client: _SyncAsgiClient,
        session_service: SessionService,
        world: dict[str, str],
    ) -> None:
        _bootstrap_client(
            client,
            session_service,
            assessment_id=world["untimed_assessment_id"],
            workspace_id=world["workspace_id"],
        )
        origin = "http://127.0.0.1:8765"

        get_resp = client.get("/api/session", headers={"origin": origin})
        assert get_resp.status_code == 200

        put_resp = client.put(
            "/api/session/responses/q1",
            json={"payload": "idempotent draft", "status": "DRAFT"},
            headers={"origin": origin},
        )
        assert put_resp.status_code == 200

    def test_set_allowed_port_updates_host_and_origin_dynamically(
        self,
        session_service: SessionService,
        static_dir: Path,
    ) -> None:
        app = create_app(session_service, host="127.0.0.1", port=0, static_dir=static_dir)
        set_allowed_port(app, 41234)
        with _SyncAsgiClient(app, base_url="http://127.0.0.1:41234") as test_client:
            ok = test_client.get("/", headers={"origin": "http://127.0.0.1:41234"})
            assert ok.status_code == 200

            wrong_host = test_client.get("/", headers={"host": "127.0.0.1:8765"})
            assert wrong_host.status_code == 403

            wrong_origin = test_client.get("/", headers={"origin": "http://127.0.0.1:8765"})
            assert wrong_origin.status_code == 403

    def test_ipv6_loopback_host_allowlist(
        self,
        session_service: SessionService,
        static_dir: Path,
    ) -> None:
        app = create_app(session_service, host="::1", port=8766, static_dir=static_dir)
        with _SyncAsgiClient(app, base_url="http://[::1]:8766") as test_client:
            ok = test_client.get("/", headers={"origin": "http://[::1]:8766"})
            assert ok.status_code == 200

            wrong_host = test_client.get("/", headers={"host": "127.0.0.1:8766"})
            assert wrong_host.status_code == 403

            wrong_ipv6_origin = test_client.get("/", headers={"origin": "http://[::1]:9999"})
            assert wrong_ipv6_origin.status_code == 403

            wrong_ipv4_origin = test_client.get("/", headers={"origin": "http://127.0.0.1:8766"})
            assert wrong_ipv4_origin.status_code == 403


class TestBootstrapTokenRedemption:
    """AC-SEC-05(b): single-use bootstrap token redemption and cookie attributes."""

    def test_valid_token_redirects_and_sets_hardened_cookie(
        self,
        client: _SyncAsgiClient,
        session_service: SessionService,
        world: dict[str, str],
    ) -> None:
        started = session_service.start(world["untimed_assessment_id"], world["workspace_id"])
        token = _extract_token(started["launch_url"])

        resp = client.get(f"/session/bootstrap?token={token}", follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers.get("location") == "/"
        _assert_sensitive_headers(resp.headers)

        set_cookie = resp.headers.get("set-cookie", "")
        assert set_cookie.startswith("lms_session=")
        assert "httponly" in set_cookie.lower()
        assert re.search(r"samesite=strict", set_cookie, re.IGNORECASE) is not None
        assert re.search(r"path=/(?:;|$)", set_cookie, re.IGNORECASE) is not None
        cookie_value = resp.cookies.get("lms_session")
        assert cookie_value is not None
        assert cookie_value != token
        assert len(cookie_value) >= 32

    def test_replaying_token_returns_403(
        self,
        client: _SyncAsgiClient,
        session_service: SessionService,
        world: dict[str, str],
    ) -> None:
        started = session_service.start(world["untimed_assessment_id"], world["workspace_id"])
        token = _extract_token(started["launch_url"])

        first = client.get(f"/session/bootstrap?token={token}", follow_redirects=False)
        assert first.status_code == 303

        replay = client.get(f"/session/bootstrap?token={token}", follow_redirects=False)
        assert replay.status_code == 403

    @pytest.mark.parametrize(
        "path",
        [
            "/session/bootstrap",
            "/session/bootstrap?token=",
            "/session/bootstrap?token=nonexistent-token",
        ],
    )
    def test_missing_empty_or_unknown_token_returns_403(
        self,
        client: _SyncAsgiClient,
        path: str,
    ) -> None:
        resp = client.get(path, follow_redirects=False)
        assert resp.status_code == 403
        _assert_sensitive_headers(resp.headers)

    def test_token_rejected_after_pause_or_close(
        self,
        client: _SyncAsgiClient,
        session_service: SessionService,
        world: dict[str, str],
    ) -> None:
        started = session_service.start(world["untimed_assessment_id"], world["workspace_id"])
        token = _extract_token(started["launch_url"])
        session_service.pause(started["attempt_id"])

        paused_resp = client.get(f"/session/bootstrap?token={token}", follow_redirects=False)
        assert paused_resp.status_code == 403

        resumed = session_service.resume(started["attempt_id"])
        resumed_token = _extract_token(resumed["launch_url"])
        session_service.close_early(started["attempt_id"])

        closed_resp = client.get(
            f"/session/bootstrap?token={resumed_token}",
            follow_redirects=False,
        )
        assert closed_resp.status_code == 403


class TestCookieAuthAndInvalidation:
    """AC-SEC-03, AC-SEC-05(c)/(d): session cookie auth, revocation, and timeout."""

    @pytest.mark.parametrize(
        ("method", "path", "body"),
        [
            ("GET", "/api/session", None),
            ("PUT", "/api/session/responses/q1", {"payload": "x", "status": "DRAFT"}),
            ("POST", "/api/session/submit", None),
            ("POST", "/api/session/pause", None),
            ("POST", "/api/session/close-early", None),
        ],
    )
    def test_unauthenticated_api_routes_return_403(
        self,
        client: _SyncAsgiClient,
        method: str,
        path: str,
        body: dict[str, Any] | None,
    ) -> None:
        resp = client.request(method, path, json=body)
        assert resp.status_code == 403
        _assert_sensitive_headers(resp.headers)

    def test_forged_cookie_returns_403(
        self,
        client: _SyncAsgiClient,
        session_service: SessionService,
        world: dict[str, str],
    ) -> None:
        session_service.start(world["untimed_assessment_id"], world["workspace_id"])
        client.cookies.set("lms_session", "forged-cookie-value")
        resp = client.get("/api/session")
        assert resp.status_code == 403

    def test_pause_via_http_invalidates_cookie_and_resume_mints_fresh_token(
        self,
        client: _SyncAsgiClient,
        session_service: SessionService,
        world: dict[str, str],
    ) -> None:
        started, old_cookie = _bootstrap_client(
            client,
            session_service,
            assessment_id=world["untimed_assessment_id"],
            workspace_id=world["workspace_id"],
        )
        first_token = _extract_token(started["launch_url"])

        pause_resp = client.post("/api/session/pause")
        assert pause_resp.status_code == 200
        assert pause_resp.json()["status"] == "PAUSED"

        after_pause = client.get("/api/session")
        assert after_pause.status_code == 403

        resumed = session_service.resume(started["attempt_id"])
        second_token = _extract_token(resumed["launch_url"])
        assert second_token != first_token

        # Old cookie remains invalid even after resume.
        client.cookies.set("lms_session", old_cookie, domain="127.0.0.1", path="/")
        assert client.get("/api/session").status_code == 403

        boot = client.get(f"/session/bootstrap?token={second_token}", follow_redirects=False)
        assert boot.status_code == 303
        new_cookie = boot.cookies.get("lms_session")
        assert new_cookie is not None
        assert new_cookie != old_cookie
        assert client.get("/api/session").status_code == 200

    def test_pause_via_service_immediately_invalidates_cookie(
        self,
        client: _SyncAsgiClient,
        session_service: SessionService,
        world: dict[str, str],
    ) -> None:
        started, _cookie = _bootstrap_client(
            client,
            session_service,
            assessment_id=world["untimed_assessment_id"],
            workspace_id=world["workspace_id"],
        )
        session_service.pause(started["attempt_id"])
        assert client.get("/api/session").status_code == 403

    def test_unauthenticated_put_with_malformed_json_returns_403(
        self,
        client: _SyncAsgiClient,
    ) -> None:
        resp = client.put(
            "/api/session/responses/q1",
            content=b"{not-valid-json",
            headers={"content-type": "application/json"},
        )
        assert resp.status_code == 403
        _assert_sensitive_headers(resp.headers)

    @pytest.mark.parametrize(
        ("method", "path", "body"),
        [
            ("GET", "/api/session", None),
            ("PUT", "/api/session/responses/q1", {"payload": "draft", "status": "DRAFT"}),
            ("POST", "/api/session/submit", None),
        ],
    )
    def test_lazy_timeout_invalidates_cookie_and_rejects_requests(
        self,
        client: _SyncAsgiClient,
        session_service: SessionService,
        clocks: _FakeClocks,
        world: dict[str, str],
        method: str,
        path: str,
        body: dict[str, Any] | None,
    ) -> None:
        _bootstrap_client(
            client,
            session_service,
            assessment_id=world["timed_assessment_id"],
            workspace_id=world["workspace_id"],
        )
        clocks.mono_ns += 60 * _NS_PER_SECOND

        timed_out_resp = client.request(method, path, json=body)
        assert timed_out_resp.status_code == 409

        subsequent_resp = client.get("/api/session")
        assert subsequent_resp.status_code == 403

    def test_exact_deadline_boundary_before_and_at_limit(
        self,
        client: _SyncAsgiClient,
        session_service: SessionService,
        clocks: _FakeClocks,
        world: dict[str, str],
    ) -> None:
        _bootstrap_client(
            client,
            session_service,
            assessment_id=world["timed_assessment_id"],
            workspace_id=world["workspace_id"],
        )
        clocks.mono_ns += 60 * _NS_PER_SECOND - 1
        still_active = client.get("/api/session")
        assert still_active.status_code == 200
        assert still_active.json()["remaining_ns"] == 1

        clocks.mono_ns += 1
        timed_out = client.get("/api/session")
        assert timed_out.status_code == 409

        after_revocation = client.get("/api/session")
        assert after_revocation.status_code == 403


class TestPublicSessionRoutes:
    """AC-SEC-01, AC-TIM-02, AC-TIM-04: public DTO only and response lifecycle."""

    def test_get_session_returns_public_dto_with_zero_rubric_keys(
        self,
        client: _SyncAsgiClient,
        session_service: SessionService,
        world: dict[str, str],
    ) -> None:
        started, _cookie = _bootstrap_client(
            client,
            session_service,
            assessment_id=world["timed_assessment_id"],
            workspace_id=world["workspace_id"],
        )
        resp = client.get("/api/session")
        assert resp.status_code == 200
        body = resp.json()
        assert body["attempt_id"] == started["attempt_id"]
        assert body["status"] == "ACTIVE"
        assert body["title"] == "Timed HTTP Quiz"
        assert len(body["questions"]) == 2
        assert body["responses"]["q1"]["response_status"] == "UNANSWERED"
        assert body["responses"]["q2"]["response_status"] == "UNANSWERED"

        keys = _collect_keys_recursively(body)
        assert keys.isdisjoint(_FORBIDDEN_RUBRIC_KEYS)
        assert "SECRET_EXPECTED_ANSWER_Q1" not in resp.text
        assert "SECRET_EXPECTED_ANSWER_Q2" not in resp.text

    def test_put_response_draft_submitted_and_guards(
        self,
        client: _SyncAsgiClient,
        session_service: SessionService,
        world: dict[str, str],
    ) -> None:
        _bootstrap_client(
            client,
            session_service,
            assessment_id=world["untimed_assessment_id"],
            workspace_id=world["workspace_id"],
        )

        # Unknown question -> 404
        missing = client.put(
            "/api/session/responses/unknown",
            json={"payload": "abc", "status": "DRAFT"},
        )
        assert missing.status_code == 404

        # Invalid payload shape -> 422
        bad_shape = client.put(
            "/api/session/responses/q1",
            json={"payload": 123, "status": "DRAFT"},
        )
        assert bad_shape.status_code == 422
        assert "error" in bad_shape.json()

        # Undeclared extra field -> 422 (extra="forbid")
        extra_field = client.put(
            "/api/session/responses/q1",
            json={"payload": "ok", "status": "DRAFT", "unexpected": True},
        )
        assert extra_field.status_code == 422
        assert "error" in extra_field.json()

        # Malformed JSON on authenticated PUT -> 400 VALIDATION_ERROR
        malformed_json = client.put(
            "/api/session/responses/q1",
            content=b"{not-json",
            headers={"content-type": "application/json"},
        )
        assert malformed_json.status_code == 400
        assert malformed_json.json()["error"]["code"] == "VALIDATION_ERROR"

        # Oversized body (> 2 MiB) -> 413
        oversized = client.put(
            "/api/session/responses/q1",
            content=b"a" * (2 * 1024 * 1024 + 1),
            headers={"content-type": "application/json"},
        )
        assert oversized.status_code == 413

        # Valid draft save
        draft = client.put(
            "/api/session/responses/q1",
            json={"payload": "initial draft", "status": "DRAFT"},
        )
        assert draft.status_code == 200
        assert draft.json()["response_status"] == "DRAFT"

        # Promote DRAFT -> SUBMITTED
        submitted = client.put(
            "/api/session/responses/q1",
            json={"payload": "final answer", "status": "SUBMITTED"},
        )
        assert submitted.status_code == 200
        assert submitted.json()["response_status"] == "SUBMITTED"

        # Update SUBMITTED -> SUBMITTED succeeds
        updated = client.put(
            "/api/session/responses/q1",
            json={"payload": "revised final answer", "status": "SUBMITTED"},
        )
        assert updated.status_code == 200
        assert updated.json()["response_status"] == "SUBMITTED"

        # Downgrade SUBMITTED -> DRAFT rejected with 409
        downgrade = client.put(
            "/api/session/responses/q1",
            json={"payload": "oops", "status": "DRAFT"},
        )
        assert downgrade.status_code == 409

    @pytest.mark.parametrize(
        "extra_headers",
        [
            [],
            [(b"content-length", b"10")],
        ],
    )
    def test_oversized_body_without_or_under_reported_content_length_returns_413(
        self,
        session_service: SessionService,
        static_dir: Path,
        world: dict[str, str],
        extra_headers: list[tuple[bytes, bytes]],
    ) -> None:
        app = create_app(session_service, host="127.0.0.1", port=8765, static_dir=static_dir)
        with _SyncAsgiClient(app, base_url="http://127.0.0.1:8765") as test_client:
            _started, cookie_val = _bootstrap_client(
                test_client,
                session_service,
                assessment_id=world["untimed_assessment_id"],
                workspace_id=world["workspace_id"],
            )
        headers: list[tuple[bytes, bytes]] = [
            (b"host", b"127.0.0.1:8765"),
            (b"content-type", b"application/json"),
            (b"cookie", f"lms_session={cookie_val}".encode("ascii")),
            *extra_headers,
        ]
        status, body = _raw_asgi_request(
            app,
            method="PUT",
            path="/api/session/responses/q1",
            raw_headers=headers,
            chunks=[b"a" * (2 * 1024 * 1024 + 1)],
        )
        assert status == 413
        assert body["error"]["code"] == "PAYLOAD_TOO_LARGE"

    @pytest.mark.parametrize(
        "content_length_headers",
        [
            [(b"content-length", b"abc")],
            [(b"content-length", b"-1")],
            [(b"content-length", b"+10")],
            [(b"content-length", b"1_000")],
            [(b"content-length", b"10"), (b"content-length", b"10")],
        ],
    )
    def test_invalid_or_duplicate_content_length_returns_400(
        self,
        session_service: SessionService,
        static_dir: Path,
        world: dict[str, str],
        content_length_headers: list[tuple[bytes, bytes]],
    ) -> None:
        app = create_app(session_service, host="127.0.0.1", port=8765, static_dir=static_dir)
        with _SyncAsgiClient(app, base_url="http://127.0.0.1:8765") as test_client:
            _started, cookie_val = _bootstrap_client(
                test_client,
                session_service,
                assessment_id=world["untimed_assessment_id"],
                workspace_id=world["workspace_id"],
            )
        headers: list[tuple[bytes, bytes]] = [
            (b"host", b"127.0.0.1:8765"),
            (b"content-type", b"application/json"),
            (b"cookie", f"lms_session={cookie_val}".encode("ascii")),
            *content_length_headers,
        ]
        status, body = _raw_asgi_request(
            app,
            method="PUT",
            path="/api/session/responses/q1",
            raw_headers=headers,
            chunks=[b"{}"],
        )
        assert status == 400
        assert body["error"]["code"] == "VALIDATION_ERROR"

    def test_rubric_secrets_absent_across_bootstrap_errors_and_static_assets(
        self,
        client: _SyncAsgiClient,
        session_service: SessionService,
        world: dict[str, str],
    ) -> None:
        started = session_service.start(world["timed_assessment_id"], world["workspace_id"])
        token = _extract_token(started["launch_url"])
        responses = [
            client.get(f"/session/bootstrap?token={token}", follow_redirects=False),
            client.get("/session/bootstrap?token=invalid", follow_redirects=False),
            client.get("/api/session"),
            client.get("/api/nonexistent"),
            client.get("/"),
            client.get("/assets/app.js"),
        ]
        for resp in responses:
            assert "SECRET_EXPECTED_ANSWER_Q1" not in resp.text
            assert "SECRET_EXPECTED_ANSWER_Q2" not in resp.text

    def test_submit_requires_all_questions_submitted_and_invalidates_cookie(
        self,
        client: _SyncAsgiClient,
        session_service: SessionService,
        world: dict[str, str],
    ) -> None:
        _bootstrap_client(
            client,
            session_service,
            assessment_id=world["untimed_assessment_id"],
            workspace_id=world["workspace_id"],
        )

        # Only q1 submitted -> 409
        q1_resp = client.put(
            "/api/session/responses/q1",
            json={"payload": "repeat-safe", "status": "SUBMITTED"},
        )
        assert q1_resp.status_code == 200
        incomplete = client.post("/api/session/submit")
        assert incomplete.status_code == 409

        # Submit q2 as well -> 200 COMPLETED
        q2_resp = client.put(
            "/api/session/responses/q2",
            json={"payload": ["get", "put"], "status": "SUBMITTED"},
        )
        assert q2_resp.status_code == 200
        completed = client.post("/api/session/submit")
        assert completed.status_code == 200
        assert completed.json()["status"] == "COMPLETED"

        # Cookie invalidated upon completion
        assert client.get("/api/session").status_code == 403

    def test_close_early_transitions_and_invalidates_cookie(
        self,
        client: _SyncAsgiClient,
        session_service: SessionService,
        world: dict[str, str],
    ) -> None:
        _bootstrap_client(
            client,
            session_service,
            assessment_id=world["untimed_assessment_id"],
            workspace_id=world["workspace_id"],
        )
        closed = client.post("/api/session/close-early")
        assert closed.status_code == 200
        assert closed.json()["status"] == "CLOSED_EARLY"
        assert client.get("/api/session").status_code == 403


class TestStaticSpaServing:
    """Static SPA bundle serving and path traversal hardening."""

    def test_serves_index_and_assets_with_csp(self, client: _SyncAsgiClient) -> None:
        index_resp = client.get("/")
        assert index_resp.status_code == 200
        assert "text/html" in index_resp.headers.get("content-type", "")
        assert "app.js" in index_resp.text
        _assert_csp_headers(index_resp.headers)

        asset_resp = client.get("/assets/app.js")
        assert asset_resp.status_code == 200
        assert "live-quiz" in asset_resp.text
        _assert_csp_headers(asset_resp.headers)

    @pytest.mark.parametrize(
        "traversal_path",
        [
            "/../secret.txt",
            "/assets/../../secret.txt",
            "/%2e%2e/secret.txt",
            "/..\\secret.txt",
            "/assets/app.js%00.png",
            "/%2e%2e%2fsecret.txt",
        ],
    )
    def test_path_traversal_never_escapes_static_dir(
        self,
        client: _SyncAsgiClient,
        traversal_path: str,
    ) -> None:
        resp = client.get(traversal_path)
        assert resp.status_code in {403, 404}
        assert "TOP_SECRET" not in resp.text

    def test_symlink_traversal_never_escapes_static_dir(
        self,
        client: _SyncAsgiClient,
        static_dir: Path,
        tmp_path: Path,
    ) -> None:
        link_path = static_dir / "leak.txt"
        link_path.symlink_to(tmp_path / "secret.txt")
        resp = client.get("/leak.txt")
        assert resp.status_code == 403
        assert "TOP_SECRET" not in resp.text

    def test_missing_static_index_returns_503_without_traceback(
        self,
        session_service: SessionService,
        tmp_path: Path,
    ) -> None:
        empty_dir = tmp_path / "empty_dist"
        empty_dir.mkdir()
        app = create_app(session_service, host="127.0.0.1", port=8767, static_dir=empty_dir)
        with _SyncAsgiClient(app, base_url="http://127.0.0.1:8767") as test_client:
            resp = test_client.get("/")
            assert resp.status_code == 503
            assert "Traceback" not in resp.text
            _assert_csp_headers(resp.headers)
