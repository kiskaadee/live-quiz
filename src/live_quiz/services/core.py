"""Core domain service dispatching IPC requests against the SQLite store."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast
from uuid import uuid4

from pydantic import ValidationError

from live_quiz.ipc.errors import IpcDomainError
from live_quiz.ipc.protocol import IpcRequest
from live_quiz.schemas.base import UnsupportedSchemaVersionError
from live_quiz.schemas.cli_contracts import (
    ActiveAttemptSummary,
    InteractionDisposition,
    InteractionSummary,
    OpenSubPhase,
    PausedAttemptSummary,
    StatusPayload,
)
from live_quiz.schemas.contracts import (
    audit_fingerprint,
    validate_pair,
    validate_questionnaire,
    validate_rubric,
)
from live_quiz.services.evaluation import EvaluationService
from live_quiz.services.session import SessionService
from live_quiz.store import queries

_OBSERVATION_KINDS: frozenset[str] = frozenset({"INTRODUCED", "EXPLORED", "PRACTICED"})


def _utc_now_iso() -> str:
    """Return the current UTC timestamp in strict ISO-8601 format ending with 'Z'."""
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _new_id(prefix: str) -> str:
    """Generate an opaque flat identifier with the given domain prefix."""
    return f"{prefix}-{uuid4().hex[:12]}"


@contextmanager
def _write_transaction(conn: sqlite3.Connection) -> Generator[None]:
    """Execute a mutation batch inside an explicit BEGIN IMMEDIATE transaction."""
    # Why: Python's sqlite3 may have an implicit transaction open; clearing it before
    # BEGIN IMMEDIATE guarantees atomic write-lock acquisition and clean rollback on error.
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


def _require_non_empty_str(params: Mapping[str, Any], key: str) -> str:
    """Extract and validate a required non-empty string parameter."""
    value: Any = params.get(key)
    if not isinstance(value, str) or not value.strip():
        raise IpcDomainError("VALIDATION_ERROR", f"Parameter '{key}' must be a non-empty string")
    return value


def _optional_str(params: Mapping[str, Any], key: str) -> str | None:
    """Extract an optional string parameter, treating None as absent."""
    value: Any = params.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise IpcDomainError("VALIDATION_ERROR", f"Parameter '{key}' must be a string or null")
    return value


def _optional_bool(params: Mapping[str, Any], key: str, *, default: bool = False) -> bool:
    """Extract an optional boolean parameter."""
    value: Any = params.get(key)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise IpcDomainError("VALIDATION_ERROR", f"Parameter '{key}' must be a boolean")
    return value


def _optional_str_list(params: Mapping[str, Any], key: str) -> list[str]:
    """Extract an optional list of non-empty strings, deduplicating while preserving order."""
    value: Any = params.get(key)
    if value is None:
        return []
    if not isinstance(value, list):
        raise IpcDomainError("VALIDATION_ERROR", f"Parameter '{key}' must be a list of strings")
    items = cast(list[Any], value)
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if not isinstance(item, str) or not item.strip():
            raise IpcDomainError(
                "VALIDATION_ERROR", f"Parameter '{key}' entries must be non-empty strings"
            )
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


class CoreService:
    """Stateful daemon service implementing core workspace, catalog, observe, and assessment IPC.

    Transactions are owned by this service: every mutation runs inside ``BEGIN IMMEDIATE``
    and rolls back cleanly on any exception.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        clock: Callable[[], str] | None = None,
        http_host: str = "127.0.0.1",
        http_port: int = 0,
        checkpoint_interval_ms: int = 1000,
        monotonic_clock: Callable[[], int] | None = None,
    ) -> None:
        self._conn = conn
        self._clock: Callable[[], str] = clock if clock is not None else _utc_now_iso
        self._session = SessionService(
            conn,
            http_host=http_host,
            http_port=http_port,
            checkpoint_interval_ms=checkpoint_interval_ms,
            monotonic_clock=monotonic_clock if monotonic_clock is not None else time.monotonic_ns,
            wall_clock=self._clock,
        )
        self._evaluation = EvaluationService(
            conn,
            self._session,
            wall_clock=self._clock,
        )

    @property
    def session_service(self) -> SessionService:
        """Return the daemon's session lifecycle service."""
        return self._session

    @property
    def evaluation_service(self) -> EvaluationService:
        """Return the daemon's evaluation service."""
        return self._evaluation

    def dispatch(self, request: IpcRequest) -> dict[str, Any]:
        """Route a validated IpcRequest to the matching domain handler."""
        handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            "workspace.init": self._workspace_init,
            "status": self._status,
            "catalog.add_competency": self._catalog_add_competency,
            "catalog.add_objective": self._catalog_add_objective,
            "catalog.search": self._catalog_search,
            "observe": self._observe,
            "assessment.register": self._assessment_register,
            "assessment.list": self._assessment_list,
            "session.start": self._session_start,
            "session.resume": self._session_resume,
            "session.pause": self._session_pause,
            "session.close_early": self._session_close_early,
            "evaluate.fetch": self._evaluate_fetch,
            "evaluate.submit": self._evaluate_submit,
        }
        handler = handlers.get(request.method)
        if handler is None:
            raise IpcDomainError("VALIDATION_ERROR", f"Unknown IPC method: {request.method}")
        return handler(request.params)

    def _require_workspace(self, workspace_id: str) -> dict[str, Any]:
        """Return a registered workspace row or raise UNREGISTERED_WORKSPACE_MARKER."""
        workspace = queries.get_workspace_by_id(self._conn, workspace_id)
        if workspace is None:
            raise IpcDomainError(
                "UNREGISTERED_WORKSPACE_MARKER",
                f"Workspace '{workspace_id}' is not registered in lmsd",
            )
        return workspace

    def _resolve_scope(
        self, params: Mapping[str, Any]
    ) -> tuple[Literal["workspace", "all"], str | None]:
        """Resolve scope ('all' vs single registered workspace) for read endpoints."""
        if _optional_bool(params, "all"):
            return ("all", None)
        workspace_id = _optional_str(params, "workspace_id")
        if not workspace_id or not workspace_id.strip():
            raise IpcDomainError(
                "WORKSPACE_NOT_FOUND",
                "workspace_id is required when all=False",
            )
        self._require_workspace(workspace_id)
        return ("workspace", workspace_id)

    def _workspace_init(self, params: dict[str, Any]) -> dict[str, Any]:
        root_path = os.path.normpath(_require_non_empty_str(params, "root_path"))
        name = _optional_str(params, "name")
        existing_workspace_id = _optional_str(params, "existing_workspace_id")

        if existing_workspace_id is not None:
            existing = self._require_workspace(existing_workspace_id)
            if os.path.normpath(existing["root_path"]) != root_path:
                raise IpcDomainError(
                    code="UNREGISTERED_WORKSPACE_MARKER",
                    message=(
                        f"Workspace marker references '{existing_workspace_id}' registered at "
                        f"'{existing['root_path']}', not '{root_path}'. Remove the stale "
                        ".learning-workspace file and run `learningctl init` to register a new "
                        "workspace here."
                    ),
                    details={
                        "workspace_id": existing["workspace_id"],
                        "registered_root_path": existing["root_path"],
                        "current_root_path": root_path,
                        "resolution": (
                            "Remove the stale .learning-workspace file and run "
                            "`learningctl init` to register a new workspace for this directory."
                        ),
                    },
                )
            return {
                "workspace_id": existing["workspace_id"],
                "root_path": existing["root_path"],
                "name": existing["label"],
                "created_at": existing["created_at"],
                "created": False,
            }

        label = (
            name.strip()
            if name is not None and name.strip()
            else (Path(root_path).name or root_path)
        )
        workspace_id = _new_id("ws")
        created_at = self._clock()
        with _write_transaction(self._conn):
            existing_by_path = queries.get_workspace_by_root_path(self._conn, root_path)
            if existing_by_path is not None:
                return {
                    "workspace_id": existing_by_path["workspace_id"],
                    "root_path": existing_by_path["root_path"],
                    "name": existing_by_path["label"],
                    "created_at": existing_by_path["created_at"],
                    "created": False,
                }
            queries.insert_workspace(
                self._conn,
                workspace_id=workspace_id,
                root_path=root_path,
                label=label,
                created_at=created_at,
            )
        return {
            "workspace_id": workspace_id,
            "root_path": root_path,
            "name": label,
            "created_at": created_at,
            "created": True,
        }

    def _status(self, params: dict[str, Any]) -> dict[str, Any]:
        scope, scoped_ws_id = self._resolve_scope(params)
        include_abandoned = _optional_bool(params, "include_abandoned")

        # Why: AC-TIM-02 requires lazy monotonic deadline admission before reporting status.
        self._session.admit_deadline()

        # Why: AC-SEC-04 requires the single daemon-wide ACTIVE attempt to be visible
        # even when querying status scoped to a different workspace.
        active_row = queries.get_active_attempt(self._conn)
        active_attempt = (
            ActiveAttemptSummary.model_validate(active_row) if active_row is not None else None
        )

        paused_rows = queries.list_paused_attempts(self._conn, workspace_id=scoped_ws_id)
        paused_attempts = [PausedAttemptSummary.model_validate(row) for row in paused_rows]

        interaction_rows = queries.list_interactions_for_status(
            self._conn,
            workspace_id=scoped_ws_id,
            include_abandoned=include_abandoned,
        )
        interactions: list[InteractionSummary] = []
        for row in interaction_rows:
            disposition = cast(InteractionDisposition, row["disposition"])
            sub_phase: OpenSubPhase | None = None
            deferred_at: str | None = None
            abandoned_at: str | None = None

            if disposition == "OPEN":
                sub_phase = "awaiting_debrief" if row["has_evaluation"] else "awaiting_evaluation"
                deferred_at = row["deferred_at"]
            elif disposition == "ABANDONED":
                # Why: interactions table stores last state-change time in updated_at.
                abandoned_at = row["updated_at"]

            interactions.append(
                InteractionSummary(
                    attempt_id=row["attempt_id"],
                    assessment_id=row["assessment_id"],
                    workspace_id=row["workspace_id"],
                    disposition=disposition,
                    sub_phase=sub_phase,
                    deferred_at=deferred_at,
                    abandoned_at=abandoned_at,
                )
            )

        payload = StatusPayload(
            scope=scope,
            workspace_id=scoped_ws_id,
            include_abandoned=include_abandoned,
            active_attempt=active_attempt,
            paused_attempts=paused_attempts,
            interactions=interactions,
        )
        return payload.model_dump(mode="json")

    def _catalog_add_competency(self, params: dict[str, Any]) -> dict[str, Any]:
        title = _require_non_empty_str(params, "title")
        description = _optional_str(params, "description") or ""
        competency_id = _new_id("comp")
        created_at = self._clock()
        with _write_transaction(self._conn):
            queries.insert_competency(
                self._conn,
                competency_id=competency_id,
                title=title,
                description=description,
                created_at=created_at,
            )
        return {
            "competency_id": competency_id,
            "title": title,
            "description": description,
            "created_at": created_at,
        }

    def _catalog_add_objective(self, params: dict[str, Any]) -> dict[str, Any]:
        title = _require_non_empty_str(params, "title")
        evidence = _require_non_empty_str(params, "evidence")
        competency_ids = _optional_str_list(params, "competency_ids")
        objective_id = _new_id("obj")
        created_at = self._clock()

        with _write_transaction(self._conn):
            queries.insert_objective(
                self._conn,
                objective_id=objective_id,
                title=title,
                description=evidence,
                created_at=created_at,
            )
            for competency_id in competency_ids:
                if queries.get_competency_by_id(self._conn, competency_id) is None:
                    raise IpcDomainError(
                        "NOT_FOUND",
                        f"Competency '{competency_id}' not found",
                    )
                queries.insert_competency_objective(
                    self._conn,
                    competency_id=competency_id,
                    objective_id=objective_id,
                    created_at=created_at,
                )

        return {
            "objective_id": objective_id,
            "title": title,
            "evidence": evidence,
            "competency_ids": competency_ids,
            "created_at": created_at,
        }

    def _catalog_search(self, params: dict[str, Any]) -> dict[str, Any]:
        query = _optional_str(params, "query") or ""
        competencies = queries.search_competencies(self._conn, query)
        raw_objectives = queries.search_objectives(self._conn, query)
        objectives: list[dict[str, Any]] = [
            {
                "objective_id": row["objective_id"],
                "title": row["title"],
                "evidence": row["description"],
                "competency_ids": queries.list_objective_competency_ids(
                    self._conn, row["objective_id"]
                ),
                "created_at": row["created_at"],
            }
            for row in raw_objectives
        ]
        return {
            "competencies": competencies,
            "objectives": objectives,
        }

    def _observe(self, params: dict[str, Any]) -> dict[str, Any]:
        workspace_id = _require_non_empty_str(params, "workspace_id")
        objective_id = _require_non_empty_str(params, "objective_id")
        kind = _require_non_empty_str(params, "kind")
        note = _optional_str(params, "note")

        if kind not in _OBSERVATION_KINDS:
            raise IpcDomainError(
                "VALIDATION_ERROR",
                f"Invalid observation kind '{kind}'; expected one of {sorted(_OBSERVATION_KINDS)}",
            )

        self._require_workspace(workspace_id)
        if queries.get_objective_by_id(self._conn, objective_id) is None:
            raise IpcDomainError("NOT_FOUND", f"Objective '{objective_id}' not found")

        observation_id = _new_id("obs")
        created_at = self._clock()
        with _write_transaction(self._conn):
            queries.insert_observation(
                self._conn,
                observation_id=observation_id,
                workspace_id=workspace_id,
                objective_id=objective_id,
                kind=kind,
                note=note,
                created_at=created_at,
            )
        return {
            "observation_id": observation_id,
            "workspace_id": workspace_id,
            "objective_id": objective_id,
            "kind": kind,
            "note": note,
            "created_at": created_at,
        }

    def _assessment_register(self, params: dict[str, Any]) -> dict[str, Any]:
        workspace_id = _require_non_empty_str(params, "workspace_id")
        raw_questionnaire: Any = params.get("questionnaire")
        raw_rubric: Any = params.get("rubric")

        try:
            questionnaire = validate_questionnaire(raw_questionnaire)
        except UnsupportedSchemaVersionError as exc:
            raise IpcDomainError("UNSUPPORTED_SCHEMA_VERSION", str(exc)) from exc
        except ValidationError as exc:
            raise IpcDomainError("VALIDATION_ERROR", str(exc)) from exc

        try:
            rubric = validate_rubric(raw_rubric)
        except UnsupportedSchemaVersionError as exc:
            raise IpcDomainError("UNSUPPORTED_SCHEMA_VERSION", str(exc)) from exc
        except ValidationError as exc:
            raise IpcDomainError("VALIDATION_ERROR", str(exc)) from exc

        try:
            validate_pair(questionnaire, rubric)
        except ValueError as exc:
            raise IpcDomainError("VALIDATION_ERROR", str(exc)) from exc

        self._require_workspace(workspace_id)

        fingerprint = audit_fingerprint(questionnaire)
        objective_ids = list(dict.fromkeys(questionnaire.objectives))
        assessment_id = _new_id("asmt")
        created_at = self._clock()
        questionnaire_json = json.dumps(questionnaire.model_dump(mode="json"))
        rubric_json = json.dumps(rubric.model_dump(mode="json"))

        with _write_transaction(self._conn):
            queries.insert_assessment(
                self._conn,
                assessment_id=assessment_id,
                workspace_id=workspace_id,
                schema_version=questionnaire.schema_version,
                questionnaire_json=questionnaire_json,
                rubric_json=rubric_json,
                questionnaire_sha256=fingerprint,
                created_at=created_at,
            )
            for objective_id in objective_ids:
                if queries.get_objective_by_id(self._conn, objective_id) is None:
                    raise IpcDomainError(
                        "NOT_FOUND",
                        f"Objective '{objective_id}' not found",
                    )
                queries.insert_assessment_objective(
                    self._conn,
                    assessment_id=assessment_id,
                    objective_id=objective_id,
                )

        return {
            "assessment_id": assessment_id,
            "workspace_id": workspace_id,
            "schema_version": questionnaire.schema_version,
            "status": "AVAILABLE",
            "audit_fingerprint": fingerprint,
            "objective_ids": objective_ids,
            "created_at": created_at,
        }

    def _assessment_list(self, params: dict[str, Any]) -> dict[str, Any]:
        _, scoped_ws_id = self._resolve_scope(params)
        rows = queries.list_assessments(self._conn, workspace_id=scoped_ws_id)
        assessments: list[dict[str, Any]] = [
            {
                "assessment_id": row["assessment_id"],
                "workspace_id": row["workspace_id"],
                "schema_version": row["schema_version"],
                "status": "AVAILABLE",
                "audit_fingerprint": row["questionnaire_sha256"],
                "objective_ids": queries.list_assessment_objective_ids(
                    self._conn, row["assessment_id"]
                ),
                "created_at": row["created_at"],
            }
            for row in rows
        ]
        return {"assessments": assessments}

    def _session_start(self, params: dict[str, Any]) -> dict[str, Any]:
        workspace_id = _require_non_empty_str(params, "workspace_id")
        assessment_id = _require_non_empty_str(params, "assessment_id")
        self._require_workspace(workspace_id)
        return self._session.start(assessment_id, workspace_id)

    def _session_resume(self, params: dict[str, Any]) -> dict[str, Any]:
        attempt_id = _require_non_empty_str(params, "attempt_id")
        return self._session.resume(attempt_id)

    def _session_pause(self, params: dict[str, Any]) -> dict[str, Any]:
        attempt_id = _require_non_empty_str(params, "attempt_id")
        return self._session.pause(attempt_id)

    def _session_close_early(self, params: dict[str, Any]) -> dict[str, Any]:
        attempt_id = _require_non_empty_str(params, "attempt_id")
        return self._session.close_early(attempt_id)

    def _evaluate_fetch(self, params: dict[str, Any]) -> dict[str, Any]:
        attempt_id = _require_non_empty_str(params, "attempt_id")
        return self._evaluation.fetch(attempt_id)

    def _evaluate_submit(self, params: dict[str, Any]) -> dict[str, Any]:
        attempt_id = _require_non_empty_str(params, "attempt_id")
        raw_evaluation: Any = params.get("evaluation")
        if raw_evaluation is None:
            raise IpcDomainError(
                "VALIDATION_ERROR",
                "Parameter 'evaluation' is required and must not be null",
            )
        return self._evaluation.submit(attempt_id, raw_evaluation)
