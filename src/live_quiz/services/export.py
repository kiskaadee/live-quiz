"""Rubric-free export service for terminal attempt and optional evaluation bundles."""

from __future__ import annotations

import sqlite3
from typing import Any

from live_quiz.ipc.errors import IpcDomainError
from live_quiz.schemas.contracts import validate_questionnaire
from live_quiz.services._common import (
    load_aligned_evaluation,
    load_validated_attempt,
    validate_stored,
)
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

        # Why: rubric_json is never accessed, decoded, or returned in export bundles.
        questionnaire = validate_stored(
            assessment["questionnaire_json"],
            validate_questionnaire,
            label="questionnaire",
        )

        attempt_model = load_validated_attempt(self._conn, attempt, questionnaire)

        evaluation_dump: dict[str, Any] | None = None
        if include_evaluation:
            # Why: evaluations are skipped entirely when include_evaluation=False so callers
            # requesting attempt-only exports are insulated from evaluation records/corruption.
            eval_row = queries.get_evaluation_by_attempt_id(self._conn, attempt_id)
            if eval_row is not None:
                evaluation_model = load_aligned_evaluation(
                    eval_row["evaluation_json"],
                    attempt_id=attempt_id,
                    assessment_id=attempt["assessment_id"],
                )
                evaluation_dump = evaluation_model.model_dump(mode="json")

        return {
            "attempt": attempt_model.model_dump(mode="json"),
            "evaluation": evaluation_dump,
        }
