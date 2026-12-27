"""Rubric-free export service for terminal attempt and optional evaluation bundles."""

from __future__ import annotations

import sqlite3
from typing import Any

from pydantic import ValidationError

from live_quiz.ipc.errors import IpcDomainError
from live_quiz.schemas.contracts import (
    Attempt,
    validate_evaluation,
    validate_questionnaire,
)
from live_quiz.services._common import decode_stored_json, validate_stored
from live_quiz.services.session import SessionService
from live_quiz.store import queries

_TERMINAL_STATUSES = frozenset({"COMPLETED", "CLOSED_EARLY", "TIMED_OUT"})


class ExportService:
    """Export validated terminal attempt bundles without ever accessing or exposing rubrics."""

    def __init__(self, conn: sqlite3.Connection, session_service: SessionService) -> None:
        self._conn = conn
        self._session_service = session_service

    def export_attempt(
        self,
        attempt_id: str,
        *,
        include_evaluation: bool = False,
    ) -> dict[str, Any]:
        """Return a validated Attempt bundle and optional Evaluation for a terminal attempt."""
        self._session_service.admit_deadline()

        attempt = queries.get_attempt_by_id(self._conn, attempt_id)
        if attempt is None:
            raise IpcDomainError("NOT_FOUND", f"Attempt '{attempt_id}' not found")

        if attempt["status"] not in _TERMINAL_STATUSES:
            raise IpcDomainError(
                "INVALID_STATE_TRANSITION",
                f"Attempt '{attempt_id}' is '{attempt['status']}', expected a terminal status",
            )

        assessment = queries.get_assessment_by_id(self._conn, attempt["assessment_id"])
        if assessment is None:
            raise IpcDomainError(
                "NOT_FOUND",
                f"Assessment '{attempt['assessment_id']}' not found",
            )

        # Why: only questionnaire_json is decoded; rubric_json is intentionally never read or
        # returned in export bundles.
        questionnaire = validate_stored(
            assessment["questionnaire_json"],
            validate_questionnaire,
            label="questionnaire",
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
                            decode_stored_json(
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

        evaluation_dump: dict[str, Any] | None = None
        if include_evaluation:
            # Why: evaluations are skipped entirely when include_evaluation=False so callers
            # requesting attempt-only exports are insulated from evaluation records/corruption.
            eval_row = queries.get_evaluation_by_attempt_id(self._conn, attempt_id)
            if eval_row is not None:
                evaluation_model = validate_stored(
                    eval_row["evaluation_json"],
                    validate_evaluation,
                    label="evaluation",
                )
                evaluation_dump = evaluation_model.model_dump(mode="json")

        return {
            "attempt": attempt_model.model_dump(mode="json"),
            "evaluation": evaluation_dump,
        }
