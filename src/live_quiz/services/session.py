"""Session lifecycle service with monotonic timing, lazy deadlines, and bootstrap tokens."""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, cast

from live_quiz.ipc.errors import IpcDomainError
from live_quiz.schemas.contracts import (
    CodeQuestion,
    Question,
    Questionnaire,
    ResponsePayload,
    SelectQuestion,
    TextQuestion,
    validate_questionnaire,
)
from live_quiz.services._common import (
    new_id,
    utc_now_iso,
    validate_stored,
    write_transaction,
)
from live_quiz.store import queries

_NS_PER_SECOND = 1_000_000_000
_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)
MAX_RESPONSE_PAYLOAD_BYTES = 1 * 1024 * 1024


def _iso_to_epoch_ns(iso_ts: str) -> int:
    """Convert an ISO-8601 UTC timestamp string into integer nanoseconds since Unix epoch."""
    dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
    delta = dt - _EPOCH_UTC
    return ((delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds) * 1_000


def _is_active_uniqueness_error(exc: sqlite3.IntegrityError) -> bool:
    """Return True when an IntegrityError originates from the single-ACTIVE partial index."""
    message = str(exc)
    return "attempts.status" in message or "idx_attempts_single_active" in message


def _is_exact_str_list(value: Any) -> bool:
    """Return True iff value is an exact list containing only exact str elements."""
    if type(value) is not list:
        return False
    return all(type(item) is str for item in cast(list[Any], value))


def _is_exact_str_dict(value: Any) -> bool:
    """Return True iff value is an exact dict containing only exact str keys and values."""
    if type(value) is not dict:
        return False
    return all(
        type(key) is str and type(val) is str for key, val in cast(dict[Any, Any], value).items()
    )


def _validate_and_serialize_response_payload(question: Question, payload: Any) -> str:
    """Validate payload shape strictly against the question primitive and serialize to JSON."""
    if isinstance(question, (TextQuestion, CodeQuestion)):
        if type(payload) is not str:
            raise IpcDomainError(
                "VALIDATION_ERROR",
                f"Question '{question.id}' ({question.type}) requires a string payload",
            )
    elif isinstance(question, SelectQuestion):
        if question.selection_mode == "single":
            if type(payload) is not str:
                raise IpcDomainError(
                    "VALIDATION_ERROR",
                    f"Question '{question.id}' (select/single) requires a string payload",
                )
        elif not _is_exact_str_list(payload):
            raise IpcDomainError(
                "VALIDATION_ERROR",
                f"Question '{question.id}' (select/multiple) requires a list of strings payload",
            )
    else:
        if question.mapping_mode == "order":
            if not _is_exact_str_list(payload):
                raise IpcDomainError(
                    "VALIDATION_ERROR",
                    f"Question '{question.id}' (mapping/order) requires a list of strings payload",
                )
        elif not _is_exact_str_dict(payload):
            raise IpcDomainError(
                "VALIDATION_ERROR",
                f"Question '{question.id}' (mapping/associate) requires a dict[str, str] payload",
            )

    try:
        payload_json = json.dumps(payload, allow_nan=False, ensure_ascii=False)
        payload_bytes = payload_json.encode("utf-8")
    except (ValueError, TypeError) as exc:
        raise IpcDomainError(
            "VALIDATION_ERROR",
            f"Response payload for question '{question.id}' is not valid JSON",
        ) from exc

    if len(payload_bytes) > MAX_RESPONSE_PAYLOAD_BYTES:
        raise IpcDomainError(
            "VALIDATION_ERROR",
            f"Response payload for question '{question.id}' exceeds "
            f"{MAX_RESPONSE_PAYLOAD_BYTES} bytes",
        )
    return payload_json


class SessionService:
    """Manage quiz attempt lifecycle, monotonic active-time accounting, and session tokens.

    Enforces at most one ``ACTIVE`` attempt daemon-wide, lazy monotonic deadline admission
    (ADR-0012 / AC-TIM-01 / AC-TIM-02), single-use 256-bit loopback bootstrap tokens, and
    strict ``UNANSWERED`` / ``DRAFT`` / ``SUBMITTED`` response triad gating.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        http_host: str = "127.0.0.1",
        http_port: int = 0,
        monotonic_clock: Callable[[], int] = time.monotonic_ns,
        wall_clock: Callable[[], str] = utc_now_iso,
    ) -> None:
        self._conn = conn
        self._http_host = http_host
        self._http_port = http_port
        self._monotonic_clock = monotonic_clock
        self._wall_clock = wall_clock

        self._bootstrap_tokens: dict[str, str] = {}
        self._token_invalidation_callbacks: list[Callable[[str], None]] = []
        self._active_attempt_id: str | None = None
        self._active_base_ns: int = 0
        self._active_run_start_ns: int | None = None

    def set_http_port(self, port: int) -> None:
        """Update the bound loopback HTTP port used to construct session launch URLs."""
        if not 0 <= port <= 65535:
            raise ValueError(f"HTTP port must be between 0 and 65535, got {port}")
        self._http_port = port

    def register_token_invalidation_callback(self, callback: Callable[[str], None]) -> None:
        """Register a listener invoked with ``attempt_id`` when active tokens are revoked."""
        if callback not in self._token_invalidation_callbacks:
            self._token_invalidation_callbacks.append(callback)

    def _clear_active_tracking(self) -> None:
        self._active_attempt_id = None
        self._active_base_ns = 0
        self._active_run_start_ns = None

    def _set_active_tracking(self, attempt_id: str, base_ns: int, start_mono_ns: int) -> None:
        self._active_attempt_id = attempt_id
        self._active_base_ns = base_ns
        self._active_run_start_ns = start_mono_ns

    def _invalidate_tokens_for_attempt(self, attempt_id: str, *, notify: bool = True) -> None:
        stale = [tok for tok, aid in self._bootstrap_tokens.items() if aid == attempt_id]
        for tok in stale:
            del self._bootstrap_tokens[tok]
        if notify:
            for callback in self._token_invalidation_callbacks:
                callback(attempt_id)

    def _mint_bootstrap_token(self, attempt_id: str) -> str:
        # Why: clearing prior unredeemed bootstrap tokens on mint must not fire session
        # termination callbacks, which are reserved for pause, close_early, completion, or timeout.
        self._invalidate_tokens_for_attempt(attempt_id, notify=False)
        token = secrets.token_urlsafe(32)
        self._bootstrap_tokens[token] = attempt_id
        return token

    def _format_launch_url(self, token: str) -> str:
        host = (
            f"[{self._http_host}]"
            if ":" in self._http_host and not self._http_host.startswith("[")
            else self._http_host
        )
        return f"http://{host}:{self._http_port}/session/bootstrap?token={token}"

    def _elapsed_active_ns(self, attempt: dict[str, Any], now_mono_ns: int) -> int:
        attempt_id: str = attempt["attempt_id"]
        persisted_ns = int(attempt["accumulated_active_ns"])
        if self._active_attempt_id == attempt_id and self._active_run_start_ns is not None:
            delta_ns = max(0, now_mono_ns - self._active_run_start_ns)
            return self._active_base_ns + delta_ns
        # Adopt an ACTIVE row discovered in SQLite without an in-memory monotonic anchor.
        self._set_active_tracking(attempt_id, persisted_ns, now_mono_ns)
        return persisted_ns

    def _compute_wall_duration_ns(self, attempt: dict[str, Any], now_wall_iso: str) -> int:
        existing_ns = int(attempt["wall_clock_duration_ns"])
        delta_ns = max(0, _iso_to_epoch_ns(now_wall_iso) - _iso_to_epoch_ns(attempt["created_at"]))
        return max(existing_ns, delta_ns)

    def _load_questionnaire(self, assessment_id: str) -> Questionnaire:
        assessment = queries.get_assessment_by_id(self._conn, assessment_id)
        if assessment is None:
            raise IpcDomainError("NOT_FOUND", f"Assessment '{assessment_id}' not found")
        return validate_stored(
            assessment["questionnaire_json"],
            validate_questionnaire,
            label="questionnaire",
        )

    def _require_attempt(self, attempt_id: str) -> dict[str, Any]:
        attempt = queries.get_attempt_by_id(self._conn, attempt_id)
        if attempt is None:
            raise IpcDomainError("NOT_FOUND", f"Attempt '{attempt_id}' not found")
        return attempt

    def _require_active_attempt(self, attempt_id: str) -> dict[str, Any]:
        attempt = self._require_attempt(attempt_id)
        if attempt["status"] != "ACTIVE":
            raise IpcDomainError(
                "INVALID_STATE_TRANSITION",
                f"Attempt '{attempt_id}' is '{attempt['status']}', expected 'ACTIVE'",
            )
        return attempt

    def _transition_to_timed_out_in_tx(self, attempt: dict[str, Any], *, now_wall: str) -> None:
        """Persist TIMED_OUT state and OPEN interaction inside the caller's write transaction."""
        attempt_id: str = attempt["attempt_id"]
        time_limit_ns = int(attempt["time_limit_ns"])
        wall_ns = self._compute_wall_duration_ns(attempt, now_wall)
        queries.update_attempt_state(
            self._conn,
            attempt_id=attempt_id,
            status="TIMED_OUT",
            accumulated_active_ns=time_limit_ns,
            wall_clock_duration_ns=wall_ns,
            updated_at=now_wall,
            terminated_at=now_wall,
        )
        queries.insert_interaction(
            self._conn,
            interaction_id=new_id("int"),
            attempt_id=attempt_id,
            disposition="OPEN",
            created_at=now_wall,
            updated_at=now_wall,
        )

    def _finalize_timed_out_state(self, attempt_id: str) -> None:
        if self._active_attempt_id == attempt_id:
            self._clear_active_tracking()
        self._invalidate_tokens_for_attempt(attempt_id)

    def admit_deadline(self) -> bool:
        """Lazily transition an expired ACTIVE attempt to TIMED_OUT and open its interaction."""
        timed_out_id: str | None = None
        with write_transaction(self._conn):
            active_summary = queries.get_active_attempt(self._conn)
            if active_summary is None:
                self._clear_active_tracking()
                return False

            attempt = queries.get_attempt_by_id(self._conn, active_summary["attempt_id"])
            if attempt is None or attempt["status"] != "ACTIVE":
                self._clear_active_tracking()
                return False

            now_mono = self._monotonic_clock()
            elapsed_ns = self._elapsed_active_ns(attempt, now_mono)
            time_limit_ns: int | None = attempt["time_limit_ns"]
            if time_limit_ns is not None and elapsed_ns >= time_limit_ns:
                self._transition_to_timed_out_in_tx(attempt, now_wall=self._wall_clock())
                timed_out_id = attempt["attempt_id"]

        if timed_out_id is not None:
            self._finalize_timed_out_state(timed_out_id)
            return True
        return False

    def checkpoint_active(self) -> bool:
        """Persist monotonic active time for the current ACTIVE attempt or time it out."""
        if self.admit_deadline():
            return True

        timed_out_id: str | None = None
        attempt_id: str = ""
        elapsed_ns = 0
        now_mono = 0

        with write_transaction(self._conn):
            active_summary = queries.get_active_attempt(self._conn)
            if active_summary is None:
                return False

            attempt = queries.get_attempt_by_id(self._conn, active_summary["attempt_id"])
            if attempt is None or attempt["status"] != "ACTIVE":
                return False

            attempt_id = attempt["attempt_id"]
            now_mono = self._monotonic_clock()
            now_wall = self._wall_clock()
            elapsed_ns = self._elapsed_active_ns(attempt, now_mono)
            time_limit_ns: int | None = attempt["time_limit_ns"]
            if time_limit_ns is not None and elapsed_ns >= time_limit_ns:
                self._transition_to_timed_out_in_tx(attempt, now_wall=now_wall)
                timed_out_id = attempt_id
            else:
                wall_ns = self._compute_wall_duration_ns(attempt, now_wall)
                queries.update_attempt_timing(
                    self._conn,
                    attempt_id=attempt_id,
                    accumulated_active_ns=elapsed_ns,
                    wall_clock_duration_ns=wall_ns,
                    updated_at=now_wall,
                )

        if timed_out_id is not None:
            self._finalize_timed_out_state(timed_out_id)
            return True

        self._set_active_tracking(attempt_id, elapsed_ns, now_mono)
        return True

    def start(self, assessment_id: str, workspace_id: str) -> dict[str, Any]:
        """Create a new ACTIVE attempt, seed UNANSWERED responses, and mint a launch token."""
        self.admit_deadline()

        assessment = queries.get_assessment_by_id(self._conn, assessment_id)
        if assessment is None or assessment["workspace_id"] != workspace_id:
            raise IpcDomainError(
                "NOT_FOUND",
                f"Assessment '{assessment_id}' not found in workspace '{workspace_id}'",
            )

        questionnaire = validate_stored(
            assessment["questionnaire_json"],
            validate_questionnaire,
            label="questionnaire",
        )
        if questionnaire.timing.mode == "timed":
            if questionnaire.timing.time_limit_seconds is None:
                raise IpcDomainError("VALIDATION_ERROR", "Timed assessment lacks time limit")
            time_limit_ns: int | None = questionnaire.timing.time_limit_seconds * _NS_PER_SECOND
        else:
            time_limit_ns = None

        attempt_id = new_id("att")
        now_wall = ""
        now_mono = 0

        try:
            with write_transaction(self._conn):
                if queries.get_active_attempt(self._conn) is not None:
                    raise IpcDomainError(
                        "ACTIVE_SESSION_EXISTS",
                        "Another quiz attempt is already ACTIVE",
                    )
                now_wall = self._wall_clock()
                now_mono = self._monotonic_clock()
                queries.insert_attempt(
                    self._conn,
                    attempt_id=attempt_id,
                    assessment_id=assessment_id,
                    workspace_id=workspace_id,
                    schema_version=questionnaire.schema_version,
                    status="ACTIVE",
                    accumulated_active_ns=0,
                    time_limit_ns=time_limit_ns,
                    wall_clock_duration_ns=0,
                    created_at=now_wall,
                    updated_at=now_wall,
                )
                for question in questionnaire.questions:
                    queries.upsert_attempt_response(
                        self._conn,
                        attempt_id=attempt_id,
                        question_id=question.id,
                        response_status="UNANSWERED",
                        payload_json=None,
                        updated_at=now_wall,
                    )
        except sqlite3.IntegrityError as exc:
            if _is_active_uniqueness_error(exc):
                raise IpcDomainError(
                    "ACTIVE_SESSION_EXISTS",
                    "Another quiz attempt is already ACTIVE",
                ) from exc
            raise

        self._set_active_tracking(attempt_id, 0, now_mono)
        token = self._mint_bootstrap_token(attempt_id)
        return {
            "attempt_id": attempt_id,
            "assessment_id": assessment_id,
            "workspace_id": workspace_id,
            "status": "ACTIVE",
            "accumulated_active_ns": 0,
            "time_limit_ns": time_limit_ns,
            "launch_url": self._format_launch_url(token),
            "created_at": now_wall,
        }

    def resume(self, attempt_id: str) -> dict[str, Any]:
        """Transition a PAUSED attempt back to ACTIVE and mint a fresh bootstrap token."""
        self.admit_deadline()

        timed_out = False
        attempt: dict[str, Any] = {}
        accum_ns = 0
        time_limit_ns: int | None = None
        now_wall = ""
        now_mono = 0

        try:
            with write_transaction(self._conn):
                attempt = self._require_attempt(attempt_id)
                if attempt["status"] != "PAUSED":
                    raise IpcDomainError(
                        "INVALID_STATE_TRANSITION",
                        f"Attempt '{attempt_id}' is '{attempt['status']}', expected 'PAUSED'",
                    )
                if queries.get_active_attempt(self._conn) is not None:
                    raise IpcDomainError(
                        "ACTIVE_SESSION_EXISTS",
                        "Another quiz attempt is already ACTIVE",
                    )

                accum_ns = int(attempt["accumulated_active_ns"])
                time_limit_ns = attempt["time_limit_ns"]
                now_wall = self._wall_clock()
                if time_limit_ns is not None and accum_ns >= time_limit_ns:
                    self._transition_to_timed_out_in_tx(attempt, now_wall=now_wall)
                    timed_out = True
                else:
                    now_mono = self._monotonic_clock()
                    wall_ns = self._compute_wall_duration_ns(attempt, now_wall)
                    queries.update_attempt_state(
                        self._conn,
                        attempt_id=attempt_id,
                        status="ACTIVE",
                        accumulated_active_ns=accum_ns,
                        wall_clock_duration_ns=wall_ns,
                        updated_at=now_wall,
                        terminated_at=None,
                    )
        except sqlite3.IntegrityError as exc:
            if _is_active_uniqueness_error(exc):
                raise IpcDomainError(
                    "ACTIVE_SESSION_EXISTS",
                    "Another quiz attempt is already ACTIVE",
                ) from exc
            raise

        if timed_out:
            self._finalize_timed_out_state(attempt_id)
            raise IpcDomainError(
                "INVALID_STATE_TRANSITION",
                f"Attempt '{attempt_id}' has reached its time limit and timed out",
            )

        self._set_active_tracking(attempt_id, accum_ns, now_mono)
        token = self._mint_bootstrap_token(attempt_id)
        return {
            "attempt_id": attempt_id,
            "assessment_id": attempt["assessment_id"],
            "workspace_id": attempt["workspace_id"],
            "status": "ACTIVE",
            "accumulated_active_ns": accum_ns,
            "time_limit_ns": time_limit_ns,
            "launch_url": self._format_launch_url(token),
            "updated_at": now_wall,
        }

    def pause(self, attempt_id: str) -> dict[str, Any]:
        """Commit monotonic elapsed time, transition ACTIVE -> PAUSED, and invalidate tokens."""
        self.admit_deadline()

        timed_out = False
        attempt: dict[str, Any] = {}
        elapsed_ns = 0
        time_limit_ns: int | None = None
        now_wall = ""

        with write_transaction(self._conn):
            attempt = self._require_active_attempt(attempt_id)
            now_mono = self._monotonic_clock()
            now_wall = self._wall_clock()
            elapsed_ns = self._elapsed_active_ns(attempt, now_mono)
            time_limit_ns = attempt["time_limit_ns"]
            if time_limit_ns is not None and elapsed_ns >= time_limit_ns:
                self._transition_to_timed_out_in_tx(attempt, now_wall=now_wall)
                timed_out = True
            else:
                wall_ns = self._compute_wall_duration_ns(attempt, now_wall)
                queries.update_attempt_state(
                    self._conn,
                    attempt_id=attempt_id,
                    status="PAUSED",
                    accumulated_active_ns=elapsed_ns,
                    wall_clock_duration_ns=wall_ns,
                    updated_at=now_wall,
                    terminated_at=None,
                )

        if timed_out:
            self._finalize_timed_out_state(attempt_id)
            raise IpcDomainError(
                "INVALID_STATE_TRANSITION",
                f"Attempt '{attempt_id}' has reached its time limit and timed out",
            )

        if self._active_attempt_id == attempt_id:
            self._clear_active_tracking()
        self._invalidate_tokens_for_attempt(attempt_id)
        return {
            "attempt_id": attempt_id,
            "assessment_id": attempt["assessment_id"],
            "workspace_id": attempt["workspace_id"],
            "status": "PAUSED",
            "accumulated_active_ns": elapsed_ns,
            "time_limit_ns": time_limit_ns,
            "updated_at": now_wall,
        }

    def close_early(self, attempt_id: str) -> dict[str, Any]:
        """Transition ACTIVE or PAUSED attempt to CLOSED_EARLY and open its interaction."""
        self.admit_deadline()

        timed_out = False
        attempt: dict[str, Any] = {}
        elapsed_ns = 0
        now_wall = ""

        with write_transaction(self._conn):
            attempt = self._require_attempt(attempt_id)
            if attempt["status"] not in ("ACTIVE", "PAUSED"):
                raise IpcDomainError(
                    "INVALID_STATE_TRANSITION",
                    f"Attempt '{attempt_id}' is '{attempt['status']}', "
                    "expected 'ACTIVE' or 'PAUSED'",
                )

            now_mono = self._monotonic_clock()
            now_wall = self._wall_clock()
            if attempt["status"] == "ACTIVE":
                elapsed_ns = self._elapsed_active_ns(attempt, now_mono)
                time_limit_ns: int | None = attempt["time_limit_ns"]
                if time_limit_ns is not None and elapsed_ns >= time_limit_ns:
                    self._transition_to_timed_out_in_tx(attempt, now_wall=now_wall)
                    timed_out = True
            else:
                elapsed_ns = int(attempt["accumulated_active_ns"])

            if not timed_out:
                wall_ns = self._compute_wall_duration_ns(attempt, now_wall)
                queries.update_attempt_state(
                    self._conn,
                    attempt_id=attempt_id,
                    status="CLOSED_EARLY",
                    accumulated_active_ns=elapsed_ns,
                    wall_clock_duration_ns=wall_ns,
                    updated_at=now_wall,
                    terminated_at=now_wall,
                )
                queries.insert_interaction(
                    self._conn,
                    interaction_id=new_id("int"),
                    attempt_id=attempt_id,
                    disposition="OPEN",
                    created_at=now_wall,
                    updated_at=now_wall,
                )

        if timed_out:
            self._finalize_timed_out_state(attempt_id)
            raise IpcDomainError(
                "INVALID_STATE_TRANSITION",
                f"Attempt '{attempt_id}' has reached its time limit and timed out",
            )

        if self._active_attempt_id == attempt_id:
            self._clear_active_tracking()
        self._invalidate_tokens_for_attempt(attempt_id)
        return {
            "attempt_id": attempt_id,
            "assessment_id": attempt["assessment_id"],
            "workspace_id": attempt["workspace_id"],
            "status": "CLOSED_EARLY",
            "accumulated_active_ns": elapsed_ns,
            "time_limit_ns": attempt["time_limit_ns"],
            "terminated_at": now_wall,
        }

    def get_public_session(self, attempt_id: str) -> dict[str, Any]:
        """Return the rubric-free public DTO for an ACTIVE attempt after deadline admission."""
        self.admit_deadline()
        attempt = self._require_active_attempt(attempt_id)

        elapsed_ns = self._elapsed_active_ns(attempt, self._monotonic_clock())
        time_limit_ns: int | None = attempt["time_limit_ns"]
        if time_limit_ns is not None:
            limit_ns = int(time_limit_ns)
            elapsed_ns = min(elapsed_ns, limit_ns)
            remaining_ns: int | None = max(0, limit_ns - elapsed_ns)
        else:
            remaining_ns = None

        # Why: public learner DTOs must never touch rubric_json or grading logic.
        questionnaire = self._load_questionnaire(attempt["assessment_id"])
        response_rows = queries.list_attempt_responses(self._conn, attempt_id)
        responses: dict[str, dict[str, Any]] = {}
        for row in response_rows:
            payload_raw = row["payload_json"]
            responses[row["question_id"]] = {
                "response_status": row["response_status"],
                "payload": json.loads(payload_raw) if payload_raw is not None else None,
                "updated_at": row["updated_at"],
            }

        return {
            "attempt_id": attempt["attempt_id"],
            "assessment_id": attempt["assessment_id"],
            "workspace_id": attempt["workspace_id"],
            "status": attempt["status"],
            "title": questionnaire.title,
            "timing": questionnaire.timing.model_dump(mode="json"),
            "accumulated_active_ns": elapsed_ns,
            "time_limit_ns": time_limit_ns,
            "remaining_ns": remaining_ns,
            "questions": [q.model_dump(mode="json") for q in questionnaire.questions],
            "responses": responses,
        }

    def redeem_bootstrap_token(self, token: str) -> str | None:
        """Consume a single-use bootstrap token and return its ACTIVE attempt_id, or None."""
        self.admit_deadline()
        attempt_id = self._bootstrap_tokens.pop(token, None)
        if attempt_id is None:
            return None
        attempt = queries.get_attempt_by_id(self._conn, attempt_id)
        if attempt is None or attempt["status"] != "ACTIVE":
            return None
        return attempt_id

    def _record_response(
        self,
        attempt_id: str,
        question_id: str,
        payload: ResponsePayload,
        *,
        response_status: str,
    ) -> dict[str, Any]:
        self.admit_deadline()

        timed_out = False
        now_wall = ""

        with write_transaction(self._conn):
            attempt = self._require_active_attempt(attempt_id)
            now_mono = self._monotonic_clock()
            now_wall = self._wall_clock()
            elapsed_ns = self._elapsed_active_ns(attempt, now_mono)
            time_limit_ns: int | None = attempt["time_limit_ns"]
            if time_limit_ns is not None and elapsed_ns >= time_limit_ns:
                self._transition_to_timed_out_in_tx(attempt, now_wall=now_wall)
                timed_out = True
            else:
                questionnaire = self._load_questionnaire(attempt["assessment_id"])
                question = next(
                    (q for q in questionnaire.questions if q.id == question_id),
                    None,
                )
                if question is None:
                    raise IpcDomainError(
                        "NOT_FOUND",
                        f"Question '{question_id}' not found in assessment "
                        f"'{attempt['assessment_id']}'",
                    )

                payload_json = _validate_and_serialize_response_payload(question, payload)

                if response_status == "DRAFT":
                    existing_rows = queries.list_attempt_responses(self._conn, attempt_id)
                    existing = next(
                        (row for row in existing_rows if row["question_id"] == question_id),
                        None,
                    )
                    if existing is not None and existing["response_status"] == "SUBMITTED":
                        raise IpcDomainError(
                            "INVALID_STATE_TRANSITION",
                            f"Cannot downgrade SUBMITTED response for question '{question_id}' "
                            "to DRAFT",
                        )

                queries.upsert_attempt_response(
                    self._conn,
                    attempt_id=attempt_id,
                    question_id=question_id,
                    response_status=response_status,
                    payload_json=payload_json,
                    updated_at=now_wall,
                )

        if timed_out:
            self._finalize_timed_out_state(attempt_id)
            raise IpcDomainError(
                "INVALID_STATE_TRANSITION",
                f"Attempt '{attempt_id}' has reached its time limit and timed out",
            )

        return {
            "attempt_id": attempt_id,
            "question_id": question_id,
            "response_status": response_status,
            "updated_at": now_wall,
        }

    def autosave_response(
        self,
        attempt_id: str,
        question_id: str,
        payload: ResponsePayload,
    ) -> dict[str, Any]:
        """Save a DRAFT response for a question on the ACTIVE attempt."""
        return self._record_response(attempt_id, question_id, payload, response_status="DRAFT")

    def submit_response(
        self,
        attempt_id: str,
        question_id: str,
        payload: ResponsePayload,
    ) -> dict[str, Any]:
        """Record a SUBMITTED response for a question on the ACTIVE attempt."""
        return self._record_response(attempt_id, question_id, payload, response_status="SUBMITTED")

    def complete_attempt(self, attempt_id: str) -> dict[str, Any]:
        """Transition ACTIVE -> COMPLETED once every question has a SUBMITTED response."""
        self.admit_deadline()

        timed_out = False
        attempt: dict[str, Any] = {}
        elapsed_ns = 0
        time_limit_ns: int | None = None
        now_wall = ""

        with write_transaction(self._conn):
            attempt = self._require_active_attempt(attempt_id)
            now_mono = self._monotonic_clock()
            now_wall = self._wall_clock()
            elapsed_ns = self._elapsed_active_ns(attempt, now_mono)
            time_limit_ns = attempt["time_limit_ns"]
            if time_limit_ns is not None and elapsed_ns >= time_limit_ns:
                self._transition_to_timed_out_in_tx(attempt, now_wall=now_wall)
                timed_out = True
            else:
                questionnaire = self._load_questionnaire(attempt["assessment_id"])
                expected_ids = [q.id for q in questionnaire.questions]
                responses = queries.list_attempt_responses(self._conn, attempt_id)
                status_by_question = {
                    row["question_id"]: row["response_status"] for row in responses
                }
                non_submitted = [
                    qid for qid in expected_ids if status_by_question.get(qid) != "SUBMITTED"
                ]
                if non_submitted:
                    raise IpcDomainError(
                        "INVALID_STATE_TRANSITION",
                        f"Cannot complete attempt '{attempt_id}'; "
                        f"non-submitted questions: {non_submitted}",
                    )

                wall_ns = self._compute_wall_duration_ns(attempt, now_wall)
                queries.update_attempt_state(
                    self._conn,
                    attempt_id=attempt_id,
                    status="COMPLETED",
                    accumulated_active_ns=elapsed_ns,
                    wall_clock_duration_ns=wall_ns,
                    updated_at=now_wall,
                    terminated_at=now_wall,
                )
                queries.insert_interaction(
                    self._conn,
                    interaction_id=new_id("int"),
                    attempt_id=attempt_id,
                    disposition="OPEN",
                    created_at=now_wall,
                    updated_at=now_wall,
                )

        if timed_out:
            self._finalize_timed_out_state(attempt_id)
            raise IpcDomainError(
                "INVALID_STATE_TRANSITION",
                f"Attempt '{attempt_id}' has reached its time limit and timed out",
            )

        if self._active_attempt_id == attempt_id:
            self._clear_active_tracking()
        self._invalidate_tokens_for_attempt(attempt_id)
        return {
            "attempt_id": attempt_id,
            "assessment_id": attempt["assessment_id"],
            "workspace_id": attempt["workspace_id"],
            "status": "COMPLETED",
            "accumulated_active_ns": elapsed_ns,
            "time_limit_ns": time_limit_ns,
            "terminated_at": now_wall,
        }
