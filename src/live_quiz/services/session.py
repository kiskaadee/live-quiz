"""Session lifecycle service with monotonic timing, lazy deadlines, and bootstrap tokens."""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from live_quiz.ipc.errors import IpcDomainError
from live_quiz.schemas.contracts import Questionnaire, ResponsePayload, validate_questionnaire
from live_quiz.store import queries

_NS_PER_SECOND = 1_000_000_000
_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)


def _utc_now_iso() -> str:
    """Return the current UTC timestamp in strict ISO-8601 format ending with 'Z'."""
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _new_id(prefix: str) -> str:
    """Generate an opaque flat identifier with the given domain prefix."""
    return f"{prefix}-{uuid4().hex[:12]}"


def _iso_to_epoch_ns(iso_ts: str) -> int:
    """Convert an ISO-8601 UTC timestamp string into integer nanoseconds since Unix epoch."""
    dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
    delta = dt - _EPOCH_UTC
    return ((delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds) * 1_000


def _is_active_uniqueness_error(exc: sqlite3.IntegrityError) -> bool:
    """Return True when an IntegrityError originates from the single-ACTIVE partial index."""
    message = str(exc)
    return "attempts.status" in message or "idx_attempts_single_active" in message


@contextmanager
def _write_transaction(conn: sqlite3.Connection) -> Generator[None]:
    """Execute a mutation batch inside an explicit BEGIN IMMEDIATE transaction."""
    if conn.in_transaction:
        conn.rollback()
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise
    else:
        conn.commit()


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
        checkpoint_interval_ms: int = 1000,
        monotonic_clock: Callable[[], int] = time.monotonic_ns,
        wall_clock: Callable[[], str] = _utc_now_iso,
    ) -> None:
        self._conn = conn
        self._http_host = http_host
        self._http_port = http_port
        self._checkpoint_interval_ms = checkpoint_interval_ms
        self._monotonic_clock = monotonic_clock
        self._wall_clock = wall_clock

        self._bootstrap_tokens: dict[str, str] = {}
        self._active_attempt_id: str | None = None
        self._active_base_ns: int = 0
        self._active_run_start_ns: int | None = None

    def _clear_active_tracking(self) -> None:
        self._active_attempt_id = None
        self._active_base_ns = 0
        self._active_run_start_ns = None

    def _set_active_tracking(self, attempt_id: str, base_ns: int, start_mono_ns: int) -> None:
        self._active_attempt_id = attempt_id
        self._active_base_ns = base_ns
        self._active_run_start_ns = start_mono_ns

    def _invalidate_tokens_for_attempt(self, attempt_id: str) -> None:
        stale = [tok for tok, aid in self._bootstrap_tokens.items() if aid == attempt_id]
        for tok in stale:
            del self._bootstrap_tokens[tok]

    def _mint_bootstrap_token(self, attempt_id: str) -> str:
        self._invalidate_tokens_for_attempt(attempt_id)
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
        return validate_questionnaire(json.loads(assessment["questionnaire_json"]))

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

    def _transition_to_timed_out(self, attempt: dict[str, Any], *, now_wall: str) -> None:
        attempt_id: str = attempt["attempt_id"]
        time_limit_ns = int(attempt["time_limit_ns"])
        wall_ns = self._compute_wall_duration_ns(attempt, now_wall)
        with _write_transaction(self._conn):
            current = queries.get_attempt_by_id(self._conn, attempt_id)
            if current is None or current["status"] != "ACTIVE":
                return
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
                interaction_id=_new_id("int"),
                attempt_id=attempt_id,
                disposition="OPEN",
                created_at=now_wall,
                updated_at=now_wall,
            )
        if self._active_attempt_id == attempt_id:
            self._clear_active_tracking()
        self._invalidate_tokens_for_attempt(attempt_id)

    def admit_deadline(self) -> bool:
        """Lazily transition an expired ACTIVE attempt to TIMED_OUT and open its interaction."""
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
            self._transition_to_timed_out(attempt, now_wall=self._wall_clock())
            return True
        return False

    def checkpoint_active(self) -> bool:
        """Persist monotonic active time for the current ACTIVE attempt or time it out."""
        if self.admit_deadline():
            return True

        active_summary = queries.get_active_attempt(self._conn)
        if active_summary is None:
            return False

        attempt = queries.get_attempt_by_id(self._conn, active_summary["attempt_id"])
        if attempt is None or attempt["status"] != "ACTIVE":
            return False

        now_mono = self._monotonic_clock()
        now_wall = self._wall_clock()
        elapsed_ns = self._elapsed_active_ns(attempt, now_mono)
        wall_ns = self._compute_wall_duration_ns(attempt, now_wall)

        with _write_transaction(self._conn):
            current = queries.get_attempt_by_id(self._conn, attempt["attempt_id"])
            if current is None or current["status"] != "ACTIVE":
                return False
            queries.update_attempt_timing(
                self._conn,
                attempt_id=attempt["attempt_id"],
                accumulated_active_ns=elapsed_ns,
                wall_clock_duration_ns=wall_ns,
                updated_at=now_wall,
            )

        self._set_active_tracking(attempt["attempt_id"], elapsed_ns, now_mono)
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

        questionnaire = validate_questionnaire(json.loads(assessment["questionnaire_json"]))
        if questionnaire.timing.mode == "timed":
            if questionnaire.timing.time_limit_seconds is None:
                raise IpcDomainError("VALIDATION_ERROR", "Timed assessment lacks time limit")
            time_limit_ns: int | None = questionnaire.timing.time_limit_seconds * _NS_PER_SECOND
        else:
            time_limit_ns = None

        if queries.get_active_attempt(self._conn) is not None:
            raise IpcDomainError(
                "ACTIVE_SESSION_EXISTS",
                "Another quiz attempt is already ACTIVE",
            )

        attempt_id = _new_id("att")
        now_wall = self._wall_clock()
        now_mono = self._monotonic_clock()

        try:
            with _write_transaction(self._conn):
                if queries.get_active_attempt(self._conn) is not None:
                    raise IpcDomainError(
                        "ACTIVE_SESSION_EXISTS",
                        "Another quiz attempt is already ACTIVE",
                    )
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
        time_limit_ns: int | None = attempt["time_limit_ns"]
        if time_limit_ns is not None and accum_ns >= time_limit_ns:
            self._transition_to_timed_out(attempt, now_wall=self._wall_clock())
            raise IpcDomainError(
                "INVALID_STATE_TRANSITION",
                f"Attempt '{attempt_id}' has reached its time limit and timed out",
            )

        now_wall = self._wall_clock()
        now_mono = self._monotonic_clock()
        wall_ns = self._compute_wall_duration_ns(attempt, now_wall)

        try:
            with _write_transaction(self._conn):
                current = self._require_attempt(attempt_id)
                if current["status"] != "PAUSED":
                    raise IpcDomainError(
                        "INVALID_STATE_TRANSITION",
                        f"Attempt '{attempt_id}' is '{current['status']}', expected 'PAUSED'",
                    )
                if queries.get_active_attempt(self._conn) is not None:
                    raise IpcDomainError(
                        "ACTIVE_SESSION_EXISTS",
                        "Another quiz attempt is already ACTIVE",
                    )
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
        attempt = self._require_active_attempt(attempt_id)

        now_mono = self._monotonic_clock()
        now_wall = self._wall_clock()
        elapsed_ns = self._elapsed_active_ns(attempt, now_mono)
        time_limit_ns: int | None = attempt["time_limit_ns"]
        if time_limit_ns is not None and elapsed_ns >= time_limit_ns:
            self._transition_to_timed_out(attempt, now_wall=now_wall)
            raise IpcDomainError(
                "INVALID_STATE_TRANSITION",
                f"Attempt '{attempt_id}' has reached its time limit and timed out",
            )

        wall_ns = self._compute_wall_duration_ns(attempt, now_wall)
        with _write_transaction(self._conn):
            current = self._require_active_attempt(attempt_id)
            queries.update_attempt_state(
                self._conn,
                attempt_id=attempt_id,
                status="PAUSED",
                accumulated_active_ns=elapsed_ns,
                wall_clock_duration_ns=wall_ns,
                updated_at=now_wall,
                terminated_at=None,
            )
            _ = current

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
        attempt = self._require_attempt(attempt_id)
        if attempt["status"] not in ("ACTIVE", "PAUSED"):
            raise IpcDomainError(
                "INVALID_STATE_TRANSITION",
                f"Attempt '{attempt_id}' is '{attempt['status']}', expected 'ACTIVE' or 'PAUSED'",
            )

        now_mono = self._monotonic_clock()
        now_wall = self._wall_clock()
        if attempt["status"] == "ACTIVE":
            elapsed_ns = self._elapsed_active_ns(attempt, now_mono)
            time_limit_ns: int | None = attempt["time_limit_ns"]
            if time_limit_ns is not None and elapsed_ns >= time_limit_ns:
                self._transition_to_timed_out(attempt, now_wall=now_wall)
                raise IpcDomainError(
                    "INVALID_STATE_TRANSITION",
                    f"Attempt '{attempt_id}' has reached its time limit and timed out",
                )
        else:
            elapsed_ns = int(attempt["accumulated_active_ns"])

        wall_ns = self._compute_wall_duration_ns(attempt, now_wall)
        with _write_transaction(self._conn):
            current = self._require_attempt(attempt_id)
            if current["status"] not in ("ACTIVE", "PAUSED"):
                raise IpcDomainError(
                    "INVALID_STATE_TRANSITION",
                    f"Attempt '{attempt_id}' is '{current['status']}', "
                    "expected 'ACTIVE' or 'PAUSED'",
                )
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
                interaction_id=_new_id("int"),
                attempt_id=attempt_id,
                disposition="OPEN",
                created_at=now_wall,
                updated_at=now_wall,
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
        attempt = self._require_active_attempt(attempt_id)
        if payload is None:
            raise IpcDomainError(
                "VALIDATION_ERROR",
                f"{response_status} response requires a non-null payload",
            )

        questionnaire = self._load_questionnaire(attempt["assessment_id"])
        valid_question_ids = {q.id for q in questionnaire.questions}
        if question_id not in valid_question_ids:
            raise IpcDomainError(
                "NOT_FOUND",
                f"Question '{question_id}' not found in assessment '{attempt['assessment_id']}'",
            )

        now_wall = self._wall_clock()
        payload_json = json.dumps(payload)
        with _write_transaction(self._conn):
            self._require_active_attempt(attempt_id)
            queries.upsert_attempt_response(
                self._conn,
                attempt_id=attempt_id,
                question_id=question_id,
                response_status=response_status,
                payload_json=payload_json,
                updated_at=now_wall,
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
        attempt = self._require_active_attempt(attempt_id)

        questionnaire = self._load_questionnaire(attempt["assessment_id"])
        expected_ids = [q.id for q in questionnaire.questions]

        responses = queries.list_attempt_responses(self._conn, attempt_id)
        status_by_question = {row["question_id"]: row["response_status"] for row in responses}
        non_submitted = [qid for qid in expected_ids if status_by_question.get(qid) != "SUBMITTED"]
        if non_submitted:
            raise IpcDomainError(
                "INVALID_STATE_TRANSITION",
                f"Cannot complete attempt '{attempt_id}'; non-submitted questions: {non_submitted}",
            )

        now_mono = self._monotonic_clock()
        now_wall = self._wall_clock()
        elapsed_ns = self._elapsed_active_ns(attempt, now_mono)
        time_limit_ns: int | None = attempt["time_limit_ns"]
        if time_limit_ns is not None and elapsed_ns >= time_limit_ns:
            self._transition_to_timed_out(attempt, now_wall=now_wall)
            raise IpcDomainError(
                "INVALID_STATE_TRANSITION",
                f"Attempt '{attempt_id}' has reached its time limit and timed out",
            )

        wall_ns = self._compute_wall_duration_ns(attempt, now_wall)
        with _write_transaction(self._conn):
            self._require_active_attempt(attempt_id)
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
                interaction_id=_new_id("int"),
                attempt_id=attempt_id,
                disposition="OPEN",
                created_at=now_wall,
                updated_at=now_wall,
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
