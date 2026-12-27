"""Shared service utilities for identifiers, UTC timestamps, and SQLite write transactions."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any, TypeVar
from uuid import uuid4

from pydantic import ValidationError

from live_quiz.ipc.errors import IpcDomainError
from live_quiz.schemas.base import UnsupportedSchemaVersionError
from live_quiz.schemas.contracts import (
    Attempt,
    Evaluation,
    Questionnaire,
    validate_evaluation,
)
from live_quiz.store import queries

_T = TypeVar("_T")


def utc_now_iso() -> str:
    """Return the current UTC timestamp in fixed-width ISO-8601 microsecond format ending in 'Z'."""
    # Why: always emit 6-digit fractional seconds so SQLite lexicographic ORDER BY never
    # inverts whole-second ('...00Z') vs fractional-second ('...00.123456Z') UTC timestamps.
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def new_id(prefix: str) -> str:
    """Generate an opaque flat identifier with the given domain prefix."""
    return f"{prefix}-{uuid4().hex[:12]}"


@contextmanager
def write_transaction(conn: sqlite3.Connection) -> Generator[None]:
    """Execute a mutation batch inside an explicit BEGIN IMMEDIATE transaction.

    Raises ``RuntimeError`` if ``conn`` already has an open transaction instead of
    silently rolling back caller-owned state.
    """
    if conn.in_transaction:
        raise RuntimeError("Nested write_transaction is not supported")
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise
    else:
        conn.commit()


def decode_stored_json(raw_json: str, *, label: str) -> Any:
    """Decode persisted JSON, mapping decode errors to CORRUPT."""
    try:
        return json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise IpcDomainError("CORRUPT", f"Stored {label} is corrupt: {exc}") from exc


def validate_stored(raw_json: str, validator: Callable[[Any], _T], *, label: str) -> _T:
    """Decode and validate a persisted JSON contract, mapping failures to CORRUPT."""
    decoded = decode_stored_json(raw_json, label=label)
    try:
        return validator(decoded)
    except (ValidationError, UnsupportedSchemaVersionError) as exc:
        raise IpcDomainError("CORRUPT", f"Stored {label} is corrupt: {exc}") from exc


def load_aligned_evaluation(
    raw_json: str,
    *,
    attempt_id: str,
    assessment_id: str,
) -> Evaluation:
    """Decode, validate, and verify attempt/assessment alignment of a persisted evaluation."""
    evaluation = validate_stored(raw_json, validate_evaluation, label="evaluation")
    if evaluation.attempt_id != attempt_id:
        raise IpcDomainError(
            "CORRUPT",
            f"Stored evaluation attempt_id '{evaluation.attempt_id}' "
            f"does not match attempt '{attempt_id}'",
        )
    if evaluation.assessment_id != assessment_id:
        raise IpcDomainError(
            "CORRUPT",
            f"Stored evaluation assessment_id '{evaluation.assessment_id}' "
            f"does not match assessment '{assessment_id}'",
        )
    return evaluation


def load_validated_attempt(
    conn: sqlite3.Connection,
    attempt: dict[str, Any],
    questionnaire: Questionnaire,
) -> Attempt:
    """Reconstruct and strictly validate a persisted Attempt with missing-row synthesis."""
    attempt_id: str = attempt["attempt_id"]
    response_rows = queries.list_attempt_responses(conn, attempt_id)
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
        return Attempt.model_validate(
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
