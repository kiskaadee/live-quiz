"""Hardened loopback FastAPI server for active learner quiz sessions."""

from __future__ import annotations

import importlib.resources
import json
import secrets
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import ValidationError
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from live_quiz.ipc.errors import IpcDomainError
from live_quiz.schemas.base import StrictBaseModel
from live_quiz.schemas.contracts import ResponsePayload
from live_quiz.services.session import SessionService

SESSION_COOKIE_NAME = "lms_session"

# Comfortably above SessionService's 1 MiB response payload cap to allow JSON envelope overhead.
MAX_REQUEST_BODY_BYTES = 2 * 1024 * 1024

# Why: 'unsafe-inline' in style-src and data: in img-src/font-src are required by
# KaTeX and Mermaid rendering, while script-src remains strictly 'self'.
_CSP_HEADER_VALUE = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "font-src 'self' data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "frame-ancestors 'none'"
)

_ERROR_STATUS_MAP: dict[str, int] = {
    "NOT_FOUND": 404,
    "VALIDATION_ERROR": 400,
    "INVALID_STATE_TRANSITION": 409,
    "ACTIVE_SESSION_EXISTS": 409,
}


def _normalize_host(host: str) -> str:
    stripped = host.strip().lower()
    if stripped.startswith("[") and stripped.endswith("]"):
        return stripped[1:-1]
    return stripped


def _parse_port(raw_port: str) -> int | None:
    if not (raw_port.isascii() and raw_port.isdigit()):
        return None
    port = int(raw_port)
    if 1 <= port <= 65535:
        return port
    return None


@dataclass
class HttpServerConfig:
    """Mutable loopback Host/Origin allowlist configuration for an ``lmsd`` HTTP app."""

    host: str
    port: int

    def __post_init__(self) -> None:
        self.host = _normalize_host(self.host)
        if not 0 <= self.port <= 65535:
            raise ValueError(f"HTTP port must be between 0 and 65535, got {self.port}")

    @property
    def formatted_host(self) -> str:
        """Return host formatted for HTTP Host/Origin headers (bracketing IPv6 literals)."""
        if ":" in self.host:
            return f"[{self.host}]"
        return self.host

    def is_allowed_host(self, raw_host: str | None) -> bool:
        """Return True only when the Host header matches the bound loopback host and port."""
        if not raw_host:
            return False
        candidate = raw_host.strip().lower()
        host_token = self.formatted_host
        # Why: port == 0 is only for unconfigured pre-bind/test usage before set_allowed_port.
        if self.port == 0:
            if candidate == host_token:
                return True
            prefix = f"{host_token}:"
            return (
                candidate.startswith(prefix)
                and _parse_port(candidate[len(prefix) :]) is not None
            )
        if self.port in (80, 443) and candidate == host_token:
            return True
        return candidate == f"{host_token}:{self.port}"

    def is_allowed_origin(self, raw_origin: str) -> bool:
        """Return True only when Origin strictly matches the bound loopback HTTP origin."""
        candidate = raw_origin.strip().lower()
        host_token = self.formatted_host
        # Why: port == 0 is only for unconfigured pre-bind/test usage before set_allowed_port.
        if self.port == 0:
            base = f"http://{host_token}"
            if candidate == base:
                return True
            prefix = f"{base}:"
            return (
                candidate.startswith(prefix)
                and _parse_port(candidate[len(prefix) :]) is not None
            )
        if self.port == 80 and candidate == f"http://{host_token}":
            return True
        return candidate == f"http://{host_token}:{self.port}"


class HttpSessionStore:
    """In-memory map of opaque 256-bit browser session cookie tokens to ``attempt_id``."""

    def __init__(self) -> None:
        self._tokens: dict[str, str] = {}

    def create(self, attempt_id: str) -> str:
        """Mint and store a fresh opaque session cookie token for ``attempt_id``."""
        self.invalidate_attempt(attempt_id)
        token = secrets.token_urlsafe(32)
        self._tokens[token] = attempt_id
        return token

    def get_attempt(self, token: str) -> str | None:
        """Return the ``attempt_id`` bound to ``token``, or ``None`` if absent/revoked."""
        return self._tokens.get(token)

    def invalidate_attempt(self, attempt_id: str) -> None:
        """Revoke all browser session cookies bound to ``attempt_id``."""
        stale = [tok for tok, aid in self._tokens.items() if aid == attempt_id]
        for tok in stale:
            del self._tokens[tok]


class ResponseUpdateBody(StrictBaseModel):
    """Strict request body for saving a DRAFT or SUBMITTED question response."""

    payload: ResponsePayload
    status: Literal["DRAFT", "SUBMITTED"]


def _is_sensitive_path(path: str) -> bool:
    return path == "/session/bootstrap" or path == "/api" or path.startswith("/api/")


def _apply_security_headers(headers: list[tuple[bytes, bytes]], *, path: str, status: int) -> None:
    existing_keys = {k.lower() for k, _ in headers}
    if b"content-security-policy" not in existing_keys:
        headers.append((b"content-security-policy", _CSP_HEADER_VALUE.encode("ascii")))
    if b"x-content-type-options" not in existing_keys:
        headers.append((b"x-content-type-options", b"nosniff"))
    if _is_sensitive_path(path) or status == 403:
        if b"referrer-policy" not in existing_keys:
            headers.append((b"referrer-policy", b"no-referrer"))
        if b"cache-control" not in existing_keys:
            headers.append((b"cache-control", b"no-store"))


def _get_headers(headers: list[tuple[bytes, bytes]], name: bytes) -> list[str]:
    return [value.decode("latin-1") for key, value in headers if key.lower() == name]


def _make_send_wrapper(send: Send, *, path: str) -> Send:
    async def send_wrapper(message: Message) -> None:
        if message["type"] == "http.response.start":
            status_code = int(message["status"])
            resp_headers = list(message.get("headers", []))
            _apply_security_headers(resp_headers, path=path, status=status_code)
            message = {**message, "headers": resp_headers}
        await send(message)

    return send_wrapper


class _SecurityMiddleware:
    """Pure ASGI middleware enforcing Host/Origin allowlists and security headers."""

    def __init__(self, app: ASGIApp, config: HttpServerConfig) -> None:
        self.app = app
        self._config = config

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path: str = scope.get("path", "")
        method: str = scope.get("method", "")
        raw_headers: list[tuple[bytes, bytes]] = list(scope.get("headers", []))

        host_values = _get_headers(raw_headers, b"host")
        if len(host_values) != 1 or not self._config.is_allowed_host(host_values[0]):
            response = JSONResponse(
                status_code=403,
                content={"error": {"code": "FORBIDDEN", "message": "Disallowed Host header"}},
            )
            await response(scope, receive, _make_send_wrapper(send, path=path))
            return

        # Why: Absent Origin is intentionally permitted for non-browser clients;
        # browser CSRF protection relies on SameSite=Strict session cookies.
        origin_values = _get_headers(raw_headers, b"origin")
        if len(origin_values) > 1 or any(
            not self._config.is_allowed_origin(origin) for origin in origin_values
        ):
            response = JSONResponse(
                status_code=403,
                content={"error": {"code": "FORBIDDEN", "message": "Disallowed Origin header"}},
            )
            await response(scope, receive, _make_send_wrapper(send, path=path))
            return

        if method in ("PUT", "POST"):
            sec_fetch_sites = _get_headers(raw_headers, b"sec-fetch-site")
            if sec_fetch_sites and (
                len(sec_fetch_sites) != 1
                or sec_fetch_sites[0].strip().lower() != "same-origin"
            ):
                response = JSONResponse(
                    status_code=403,
                    content={
                        "error": {
                            "code": "FORBIDDEN",
                            "message": "Disallowed Sec-Fetch-Site header",
                        }
                    },
                )
                await response(scope, receive, _make_send_wrapper(send, path=path))
                return

        await self.app(scope, receive, _make_send_wrapper(send, path=path))


def _error_response(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message}},
    )


def _domain_error_response(exc: IpcDomainError) -> JSONResponse:
    status_code = _ERROR_STATUS_MAP.get(exc.code, 400)
    return _error_response(status_code, exc.code, exc.message)


def _format_validation_errors(errors: Sequence[Any]) -> str:
    parts: list[str] = []
    for err in errors:
        if isinstance(err, dict):
            err_dict = cast(dict[str, Any], err)
            raw_loc: Any = err_dict.get("loc", ())
            if isinstance(raw_loc, (tuple, list)):
                loc = ".".join(str(segment) for segment in cast(Sequence[Any], raw_loc))
            else:
                loc = str(raw_loc)
            msg = str(err_dict.get("msg", "Invalid value"))
            parts.append(f"{loc}: {msg}" if loc else msg)
        else:
            parts.append("Invalid value")
    if not parts:
        return "Invalid request"
    return f"Invalid request: {'; '.join(parts)}"


def _default_static_dir() -> Path:
    return Path(str(importlib.resources.files("live_quiz").joinpath("web/dist")))


def set_allowed_port(app: FastAPI, port: int) -> None:
    """Update the allowed loopback port after binding an ephemeral HTTP socket."""
    if not 0 <= port <= 65535:
        raise ValueError(f"HTTP port must be between 0 and 65535, got {port}")
    config: HttpServerConfig = app.state.http_config
    config.port = port
    session_service: SessionService = app.state.session_service
    session_service.set_http_port(port)


def create_app(
    session_service: SessionService,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    static_dir: Path | None = None,
) -> FastAPI:
    """Create the hardened loopback FastAPI application backed by ``SessionService``."""
    config = HttpServerConfig(host=host, port=port)
    session_store = HttpSessionStore()
    session_service.register_token_invalidation_callback(session_store.invalidate_attempt)

    resolved_static_dir = (
        static_dir.resolve() if static_dir is not None else _default_static_dir().resolve()
    )

    app = FastAPI(
        title="live-quiz learner API",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.http_config = config
    app.state.session_service = session_service
    app.state.session_store = session_store
    app.state.static_dir = resolved_static_dir

    app.add_middleware(_SecurityMiddleware, config=config)

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(_request: Request, exc: RequestValidationError) -> Response:
        # Why: 400 covers HTTP header, JSON syntax, and domain-layer validation errors,
        # whereas 422 is reserved for Pydantic request-schema validation failures.
        return _error_response(422, "VALIDATION_ERROR", _format_validation_errors(exc.errors()))

    def _require_session_attempt(request: Request) -> str | None:
        cookie_token = request.cookies.get(SESSION_COOKIE_NAME)
        if not cookie_token:
            return None
        return session_store.get_attempt(cookie_token)

    def _unauthorized() -> JSONResponse:
        return _error_response(403, "FORBIDDEN", "Valid learner session cookie required")

    @app.get("/session/bootstrap")
    async def bootstrap_session(token: str | None = None) -> Response:
        if not token:
            return _error_response(403, "FORBIDDEN", "Missing bootstrap token")
        attempt_id = session_service.redeem_bootstrap_token(token)
        if attempt_id is None:
            return _error_response(403, "FORBIDDEN", "Invalid or expired bootstrap token")

        cookie_value = session_store.create(attempt_id)
        response = RedirectResponse(url="/", status_code=303)
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=cookie_value,
            httponly=True,
            samesite="strict",
            path="/",
        )
        return response

    @app.get("/api/session")
    async def get_session(request: Request) -> Response:
        attempt_id = _require_session_attempt(request)
        if attempt_id is None:
            return _unauthorized()
        try:
            payload: dict[str, Any] = session_service.get_public_session(attempt_id)
        except IpcDomainError as exc:
            return _domain_error_response(exc)
        return JSONResponse(status_code=200, content=payload)

    @app.put("/api/session/responses/{question_id}")
    async def put_response(
        question_id: str,
        request: Request,
    ) -> Response:
        attempt_id = _require_session_attempt(request)
        if attempt_id is None:
            return _unauthorized()

        content_length_values = request.headers.getlist("content-length")
        if len(content_length_values) > 1:
            return _error_response(400, "VALIDATION_ERROR", "Duplicate Content-Length header")
        if len(content_length_values) == 1:
            raw_cl = content_length_values[0].strip()
            if not (raw_cl.isascii() and raw_cl.isdigit()):
                return _error_response(400, "VALIDATION_ERROR", "Invalid Content-Length header")
            if int(raw_cl) > MAX_REQUEST_BODY_BYTES:
                return _error_response(
                    413,
                    "PAYLOAD_TOO_LARGE",
                    f"Request body exceeds {MAX_REQUEST_BODY_BYTES} bytes",
                )

        body_chunks = bytearray()
        async for chunk in request.stream():
            body_chunks.extend(chunk)
            if len(body_chunks) > MAX_REQUEST_BODY_BYTES:
                return _error_response(
                    413,
                    "PAYLOAD_TOO_LARGE",
                    f"Request body exceeds {MAX_REQUEST_BODY_BYTES} bytes",
                )
        raw_body = bytes(body_chunks)

        try:
            parsed_json = json.loads(raw_body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return _error_response(400, "VALIDATION_ERROR", "Malformed JSON request body")

        try:
            body = ResponseUpdateBody.model_validate(parsed_json)
        except ValidationError as exc:
            # Why: 400 covers HTTP header, JSON syntax, and domain-layer validation errors,
            # whereas 422 is reserved for Pydantic request-schema validation failures.
            return _error_response(422, "VALIDATION_ERROR", _format_validation_errors(exc.errors()))

        try:
            if body.status == "DRAFT":
                payload = session_service.autosave_response(attempt_id, question_id, body.payload)
            else:
                payload = session_service.submit_response(attempt_id, question_id, body.payload)
        except IpcDomainError as exc:
            return _domain_error_response(exc)
        return JSONResponse(status_code=200, content=payload)

    @app.post("/api/session/submit")
    async def submit_session(request: Request) -> Response:
        attempt_id = _require_session_attempt(request)
        if attempt_id is None:
            return _unauthorized()
        try:
            payload = session_service.complete_attempt(attempt_id)
        except IpcDomainError as exc:
            return _domain_error_response(exc)
        return JSONResponse(status_code=200, content=payload)

    @app.post("/api/session/pause")
    async def pause_session(request: Request) -> Response:
        attempt_id = _require_session_attempt(request)
        if attempt_id is None:
            return _unauthorized()
        try:
            payload = session_service.pause(attempt_id)
        except IpcDomainError as exc:
            return _domain_error_response(exc)
        return JSONResponse(status_code=200, content=payload)

    @app.post("/api/session/close-early")
    async def close_session_early(request: Request) -> Response:
        attempt_id = _require_session_attempt(request)
        if attempt_id is None:
            return _unauthorized()
        try:
            payload = session_service.close_early(attempt_id)
        except IpcDomainError as exc:
            return _domain_error_response(exc)
        return JSONResponse(status_code=200, content=payload)

    @app.get("/")
    def serve_index() -> Response:
        index_path = (resolved_static_dir / "index.html").resolve()
        if not index_path.is_relative_to(resolved_static_dir) or not index_path.is_file():
            return _error_response(503, "SPA_UNAVAILABLE", "Learner web bundle is not installed")
        return FileResponse(index_path)

    @app.get("/{full_path:path}")
    def serve_static(full_path: str) -> Response:
        if (
            full_path == "api"
            or full_path.startswith("api/")
            or full_path == "session"
            or full_path.startswith("session/")
        ):
            return _error_response(404, "NOT_FOUND", "Endpoint not found")
        if "\x00" in full_path or "\\" in full_path:
            return _error_response(403, "FORBIDDEN", "Invalid path")

        candidate = (resolved_static_dir / full_path).resolve()
        if not candidate.is_relative_to(resolved_static_dir):
            return _error_response(403, "FORBIDDEN", "Invalid path")
        if candidate.is_file():
            return FileResponse(candidate)
        return _error_response(404, "NOT_FOUND", "Resource not found")

    return app
