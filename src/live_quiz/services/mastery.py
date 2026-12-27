"""Canonical mastery query service reading strictly from consolidated evidence."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any, Literal

from live_quiz.ipc.errors import IpcDomainError
from live_quiz.services.session import SessionService
from live_quiz.store import queries


class MasteryService:
    """Query objective mastery strictly from canonical consolidated evidence records."""

    def __init__(self, conn: sqlite3.Connection, session_service: SessionService) -> None:
        self._conn = conn
        self._session_service = session_service

    def query(
        self,
        *,
        scope: Literal["workspace", "all"],
        workspace_id: str | None,
        objective_id: str | None = None,
    ) -> dict[str, Any]:
        """Return chronological consolidated evidence grouped deterministically by objective."""
        self._session_service.admit_deadline()

        if scope == "workspace":
            if not workspace_id or not workspace_id.strip():
                raise IpcDomainError(
                    "VALIDATION_ERROR",
                    "scope='workspace' requires a non-empty workspace_id",
                )
        elif scope == "all":
            if workspace_id is not None:
                raise IpcDomainError(
                    "VALIDATION_ERROR",
                    "scope='all' requires workspace_id to be None",
                )
        else:
            raise IpcDomainError(
                "VALIDATION_ERROR",
                f"Invalid mastery scope '{scope}', expected 'workspace' or 'all'",
            )

        target_objective: dict[str, Any] | None = None
        if objective_id is not None:
            target_objective = queries.get_objective_by_id(self._conn, objective_id)
            if target_objective is None:
                raise IpcDomainError("NOT_FOUND", f"Objective '{objective_id}' not found")

        # Why: AC-PER-01 mandates canonical mastery views read solely from consolidated
        # evidence, never from open/abandoned interactions, raw evaluations, or observations.
        rows = queries.list_consolidated_evidence_for_mastery(
            self._conn,
            workspace_id=workspace_id,
            objective_id=objective_id,
        )

        titles_by_id: dict[str, str] = {}
        history_by_id: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            row_objective_id: str = row["objective_id"]
            titles_by_id[row_objective_id] = row["objective_title"]
            history_by_id.setdefault(row_objective_id, []).append(
                {
                    "consolidation_id": row["consolidation_id"],
                    "attempt_id": row["attempt_id"],
                    "assessment_id": row["assessment_id"],
                    "workspace_id": row["workspace_id"],
                    "evaluation_id": row["evaluation_id"],
                    "consolidated_at": row["consolidated_at"],
                    "attainment": row["attainment"],
                    "rationale": row["rationale"],
                }
            )

        objectives: list[dict[str, Any]] = []
        if target_objective is not None and not history_by_id:
            objectives.append(
                {
                    "objective_id": target_objective["objective_id"],
                    "objective_title": target_objective["title"],
                    "consolidated_attempt_count": 0,
                    "latest_attainment": None,
                    "latest_consolidated_at": None,
                    "evidence_history": [],
                }
            )
        else:
            for obj_id in sorted(history_by_id):
                # Why: parse ISO-8601 instants explicitly so externally injected mixed
                # whole-second/fractional-second UTC strings still sort chronologically.
                history = sorted(
                    history_by_id[obj_id],
                    key=lambda item: (
                        datetime.fromisoformat(item["consolidated_at"].replace("Z", "+00:00")),
                        item["consolidation_id"],
                    ),
                )
                latest = history[-1]
                objectives.append(
                    {
                        "objective_id": obj_id,
                        "objective_title": titles_by_id[obj_id],
                        "consolidated_attempt_count": len(history),
                        "latest_attainment": latest["attainment"],
                        "latest_consolidated_at": latest["consolidated_at"],
                        "evidence_history": history,
                    }
                )

        return {
            "scope": scope,
            "workspace_id": workspace_id,
            "objectives": objectives,
        }
