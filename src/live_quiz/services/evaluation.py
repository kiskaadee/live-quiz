"""Evaluation retrieval and submission service with rubric gating and idempotency."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any, cast
from uuid import uuid4

from pydantic import ValidationError

from live_quiz.ipc.errors import IpcDomainError
from live_quiz.schemas.base import SUPPORTED_SCHEMA_VERSION
from live_quiz.schemas.contracts import (
    Attempt,
    Evaluation,
    Rubric,
    evaluations_equal,
    validate_questionnaire,
    validate_rubric,
)
from live_quiz.services.session import SessionService
from live_quiz.store import queries

_NON_TERMINAL_STATUSES = frozenset({"ACTIVE", "PAUSED"})
_TERMINAL_STATUSES = frozenset({"COMPLETED", "CLOSED_EARLY", "TIMED_OUT"})


def _utc_now_iso() -> str:
    """Return the current UTC timestamp in strict ISO-8601 format ending with 'Z'."""
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _new_id(prefix: str) -> str:
    """Generate an opaque flat identifier with the given domain prefix."""
    return f"{prefix}-{uuid4().hex[:12]}"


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


def _parse_evaluation(raw_evaluation: Any) -> Evaluation:
    """Validate an incoming evaluation payload with strict schema_version gating."""
    if isinstance(raw_evaluation, Mapping):
        mapping = cast(Mapping[str, Any], raw_evaluation)
        version: Any = mapping.get("schema_version")
        if type(version) is not int or version != SUPPORTED_SCHEMA_VERSION:
            raise IpcDomainError(
                "UNSUPPORTED_SCHEMA_VERSION",
                f"Expected schema_version {SUPPORTED_SCHEMA_VERSION}, got {version!r}",
            )
    try:
        return Evaluation.model_validate(raw_evaluation)
    except ValidationError as exc:
        raise IpcDomainError("VALIDATION_ERROR", str(exc)) from exc


class EvaluationService:
    """Gate post-attempt rubric access and persist idempotent 4-way-aligned evaluations."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        session_service: SessionService,
        *,
        wall_clock: Callable[[], str] = _utc_now_iso,
    ) -> None:
        self._conn = conn
        self._session_service = session_service
        self._wall_clock = wall_clock

    def _require_attempt(self, attempt_id: str) -> dict[str, Any]:
        attempt = queries.get_attempt_by_id(self._conn, attempt_id)
        if attempt is None:
            raise IpcDomainError("NOT_FOUND", f"Attempt '{attempt_id}' not found")
        return attempt

    def _require_assessment(self, assessment_id: str) -> dict[str, Any]:
        assessment = queries.get_assessment_by_id(self._conn, assessment_id)
        if assessment is None:
            raise IpcDomainError("NOT_FOUND", f"Assessment '{assessment_id}' not found")
        return assessment

    def _validate_alignment(
        self,
        *,
        evaluation: Evaluation,
        attempt: dict[str, Any],
        rubric: Rubric,
        response_rows: list[dict[str, Any]],
    ) -> None:
        attempt_id: str = attempt["attempt_id"]
        assessment_id: str = attempt["assessment_id"]
        if evaluation.attempt_id != attempt_id:
            raise IpcDomainError(
                "VALIDATION_ERROR",
                f"Evaluation attempt_id '{evaluation.attempt_id}' does not match '{attempt_id}'",
            )
        if evaluation.assessment_id != assessment_id:
            raise IpcDomainError(
                "VALIDATION_ERROR",
                f"Evaluation assessment_id '{evaluation.assessment_id}' "
                f"does not match '{assessment_id}'",
            )

        criteria_by_id = {c.criterion_id: c for c in rubric.criteria}
        submitted_ids = {r.criterion_id for r in evaluation.criterion_results}
        expected_ids = set(criteria_by_id)
        if submitted_ids != expected_ids:
            missing = sorted(expected_ids - submitted_ids)
            unknown = sorted(submitted_ids - expected_ids)
            raise IpcDomainError(
                "VALIDATION_ERROR",
                f"Evaluation criterion_id set mismatch: missing={missing}, unknown={unknown}",
            )

        responses_by_question = {row["question_id"]: row for row in response_rows}
        for result in evaluation.criterion_results:
            criterion = criteria_by_id[result.criterion_id]
            if result.question_id != criterion.question_id:
                raise IpcDomainError(
                    "VALIDATION_ERROR",
                    f"Criterion '{result.criterion_id}' question_id '{result.question_id}' "
                    f"does not match rubric question_id '{criterion.question_id}'",
                )
            if result.objective_id != criterion.objective_id:
                raise IpcDomainError(
                    "VALIDATION_ERROR",
                    f"Criterion '{result.criterion_id}' objective_id '{result.objective_id}' "
                    f"does not match rubric objective_id '{criterion.objective_id}'",
                )
            persisted = responses_by_question.get(result.question_id)
            if persisted is None or persisted["response_status"] != result.response_status:
                persisted_status = persisted["response_status"] if persisted is not None else None
                raise IpcDomainError(
                    "VALIDATION_ERROR",
                    f"Criterion '{result.criterion_id}' response_status "
                    f"'{result.response_status}' does not match persisted status "
                    f"'{persisted_status}'",
                )

    def fetch(self, attempt_id: str) -> dict[str, Any]:
        """Return the validated Attempt and Rubric bundle once no sibling attempt is open."""
        self._session_service.admit_deadline()
        attempt = self._require_attempt(attempt_id)

        if attempt["status"] in _NON_TERMINAL_STATUSES or (
            queries.has_non_terminal_attempt_for_assessment(self._conn, attempt["assessment_id"])
        ):
            raise IpcDomainError(
                "RUBRIC_ACCESS_BLOCKED",
                f"Rubric access blocked while assessment '{attempt['assessment_id']}' "
                "has a non-terminal attempt",
            )

        assessment = self._require_assessment(attempt["assessment_id"])
        questionnaire = validate_questionnaire(json.loads(assessment["questionnaire_json"]))
        rubric = validate_rubric(json.loads(assessment["rubric_json"]))

        response_rows = queries.list_attempt_responses(self._conn, attempt_id)
        responses_by_question = {row["question_id"]: row for row in response_rows}
        responses: list[dict[str, Any]] = []
        for question in questionnaire.questions:
            row = responses_by_question.get(question.id)
            if row is None:
                responses.append(
                    {
                        "question_id": question.id,
                        "objectives": list(question.objectives),
                        "response_status": "UNANSWERED",
                        "payload": None,
                    }
                )
            else:
                raw_payload: str | None = row["payload_json"]
                responses.append(
                    {
                        "question_id": question.id,
                        "objectives": list(question.objectives),
                        "response_status": row["response_status"],
                        "payload": json.loads(raw_payload) if raw_payload is not None else None,
                    }
                )

        attempt_model = Attempt.model_validate(
            {
                "attempt_id": attempt["attempt_id"],
                "assessment_id": attempt["assessment_id"],
                "schema_version": attempt["schema_version"],
                "workspace_id": attempt["workspace_id"],
                "status": attempt["status"],
                "accumulated_active_ns": attempt["accumulated_active_ns"],
                "time_limit_ns": attempt["time_limit_ns"],
                "wall_clock_duration_ns": attempt["wall_clock_duration_ns"],
                "responses": responses,
            }
        )
        return {
            "attempt": attempt_model.model_dump(mode="json"),
            "rubric": rubric.model_dump(mode="json"),
        }

    def submit(self, attempt_id: str, raw_evaluation: Any) -> dict[str, Any]:
        """Validate and idempotently persist a terminal attempt's diagnostic evaluation."""
        self._session_service.admit_deadline()
        evaluation = _parse_evaluation(raw_evaluation)

        attempt = self._require_attempt(attempt_id)
        if attempt["status"] not in _TERMINAL_STATUSES:
            raise IpcDomainError(
                "INVALID_STATE_TRANSITION",
                f"Attempt '{attempt_id}' is '{attempt['status']}', expected a terminal status",
            )

        assessment = self._require_assessment(attempt["assessment_id"])
        rubric = validate_rubric(json.loads(assessment["rubric_json"]))
        response_rows = queries.list_attempt_responses(self._conn, attempt_id)
        self._validate_alignment(
            evaluation=evaluation,
            attempt=attempt,
            rubric=rubric,
            response_rows=response_rows,
        )

        with _write_transaction(self._conn):
            existing = queries.get_evaluation_by_attempt_id(self._conn, attempt_id)
            if existing is not None:
                existing_eval = Evaluation.model_validate(json.loads(existing["evaluation_json"]))
                if evaluations_equal(existing_eval, evaluation):
                    return {
                        "evaluation_id": existing["evaluation_id"],
                        "attempt_id": attempt_id,
                        "assessment_id": evaluation.assessment_id,
                        "idempotent": True,
                        "created_at": existing["created_at"],
                    }
                raise IpcDomainError(
                    "CONFLICT_EVALUATION_MISMATCH",
                    f"Evaluation for attempt '{attempt_id}' already exists with differing content",
                )

            evaluation_id = _new_id("eval")
            created_at = self._wall_clock()
            queries.insert_evaluation(
                self._conn,
                evaluation_id=evaluation_id,
                attempt_id=attempt_id,
                assessment_id=evaluation.assessment_id,
                evaluation_json=json.dumps(evaluation.model_dump(mode="json")),
                created_at=created_at,
            )
            return {
                "evaluation_id": evaluation_id,
                "attempt_id": attempt_id,
                "assessment_id": evaluation.assessment_id,
                "idempotent": False,
                "created_at": created_at,
            }
