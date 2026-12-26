"""Evaluation retrieval and submission service with rubric gating and idempotency."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from typing import Any, TypeVar

from pydantic import ValidationError

from live_quiz.ipc.errors import IpcDomainError
from live_quiz.schemas.base import UnsupportedSchemaVersionError
from live_quiz.schemas.contracts import (
    Attempt,
    Evaluation,
    Rubric,
    evaluations_equal,
    validate_evaluation,
    validate_questionnaire,
    validate_rubric,
)
from live_quiz.services._common import new_id, utc_now_iso, write_transaction
from live_quiz.services.session import SessionService
from live_quiz.store import queries

_NON_TERMINAL_STATUSES = frozenset({"ACTIVE", "PAUSED"})
_TERMINAL_STATUSES = frozenset({"COMPLETED", "CLOSED_EARLY", "TIMED_OUT"})
_T = TypeVar("_T")


def _parse_evaluation(raw_evaluation: Any) -> Evaluation:
    """Validate an incoming evaluation payload with strict schema_version gating."""
    try:
        return validate_evaluation(raw_evaluation)
    except UnsupportedSchemaVersionError as exc:
        raise IpcDomainError("UNSUPPORTED_SCHEMA_VERSION", str(exc)) from exc
    except ValidationError as exc:
        raise IpcDomainError("VALIDATION_ERROR", str(exc)) from exc


def _decode_stored_json(raw_json: str, *, label: str) -> Any:
    """Decode persisted JSON, mapping decode errors to CORRUPT."""
    try:
        return json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise IpcDomainError("CORRUPT", f"Stored {label} is corrupt: {exc}") from exc


def _validate_stored(raw_json: str, validator: Callable[[Any], _T], *, label: str) -> _T:
    """Decode and validate a persisted JSON contract, mapping failures to CORRUPT."""
    decoded = _decode_stored_json(raw_json, label=label)
    try:
        return validator(decoded)
    except (ValidationError, UnsupportedSchemaVersionError) as exc:
        raise IpcDomainError("CORRUPT", f"Stored {label} is corrupt: {exc}") from exc


def _resolve_existing_evaluation(
    existing: dict[str, Any],
    evaluation: Evaluation,
    attempt_id: str,
) -> dict[str, Any]:
    """Return idempotent metadata if stored evaluation matches, else raise conflict."""
    existing_eval = _validate_stored(
        existing["evaluation_json"],
        validate_evaluation,
        label="evaluation",
    )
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


class EvaluationService:
    """Gate post-attempt rubric access and persist idempotent 4-way-aligned evaluations."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        session_service: SessionService,
        *,
        wall_clock: Callable[[], str] = utc_now_iso,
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
            persisted_status = (
                persisted["response_status"] if persisted is not None else "UNANSWERED"
            )
            if persisted_status != result.response_status:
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
        questionnaire = _validate_stored(
            assessment["questionnaire_json"],
            validate_questionnaire,
            label="questionnaire",
        )
        rubric = _validate_stored(
            assessment["rubric_json"],
            validate_rubric,
            label="rubric",
        )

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
                        "payload": (
                            _decode_stored_json(
                                raw_payload,
                                label=f"response payload for '{question.id}'",
                            )
                            if raw_payload is not None
                            else None
                        ),
                    }
                )

        try:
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
        except ValidationError as exc:
            raise IpcDomainError("CORRUPT", f"Stored attempt is corrupt: {exc}") from exc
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
        rubric = _validate_stored(
            assessment["rubric_json"],
            validate_rubric,
            label="rubric",
        )
        response_rows = queries.list_attempt_responses(self._conn, attempt_id)
        self._validate_alignment(
            evaluation=evaluation,
            attempt=attempt,
            rubric=rubric,
            response_rows=response_rows,
        )

        try:
            with write_transaction(self._conn):
                existing = queries.get_evaluation_by_attempt_id(self._conn, attempt_id)
                if existing is not None:
                    return _resolve_existing_evaluation(existing, evaluation, attempt_id)

                evaluation_id = new_id("eval")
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
        except sqlite3.IntegrityError as exc:
            err = str(exc).lower()
            if "evaluations.attempt_id" in err or "unique" in err:
                existing = queries.get_evaluation_by_attempt_id(self._conn, attempt_id)
                if existing is not None:
                    return _resolve_existing_evaluation(existing, evaluation, attempt_id)
            raise
