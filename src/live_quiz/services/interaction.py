"""Post-attempt interaction lifecycle, debrief checkpoint, and atomic consolidation service."""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from collections.abc import Callable
from typing import Any

from pydantic import ValidationError

from live_quiz.ipc.errors import IpcDomainError
from live_quiz.schemas.cli_contracts import (
    ConsolidationResult,
    DebriefCheckpoint,
    InteractionDetail,
    InteractionSummary,
    ObservationBatch,
)
from live_quiz.schemas.contracts import CriterionEvaluation, Evaluation, validate_evaluation
from live_quiz.services._common import (
    decode_stored_json,
    load_aligned_evaluation,
    new_id,
    utc_now_iso,
    validate_stored,
    write_transaction,
)
from live_quiz.services.session import SessionService
from live_quiz.store import queries


def _build_interaction_summary(
    *,
    attempt: dict[str, Any],
    interaction: dict[str, Any],
    has_evaluation: bool,
) -> InteractionSummary:
    """Project persisted interaction and attempt rows into an InteractionSummary."""
    disposition: str = interaction["disposition"]
    if disposition == "OPEN":
        sub_phase = "awaiting_debrief" if has_evaluation else "awaiting_evaluation"
        deferred_at = interaction["deferred_at"]
        abandoned_at = None
    elif disposition == "ABANDONED":
        sub_phase = None
        deferred_at = None
        abandoned_at = interaction["updated_at"]
    else:
        sub_phase = None
        deferred_at = None
        abandoned_at = None

    return InteractionSummary.model_validate(
        {
            "attempt_id": attempt["attempt_id"],
            "assessment_id": attempt["assessment_id"],
            "workspace_id": attempt["workspace_id"],
            "disposition": disposition,
            "sub_phase": sub_phase,
            "deferred_at": deferred_at,
            "abandoned_at": abandoned_at,
        }
    )


def _build_summary_or_corrupt(
    *,
    attempt: dict[str, Any],
    interaction: dict[str, Any],
    has_evaluation: bool,
) -> InteractionSummary:
    """Validate an InteractionSummary projection, mapping contract errors to CORRUPT."""
    try:
        return _build_interaction_summary(
            attempt=attempt,
            interaction=interaction,
            has_evaluation=has_evaluation,
        )
    except ValidationError as exc:
        raise IpcDomainError("CORRUPT", f"Stored interaction state is corrupt: {exc}") from exc


def _rollup_objective_evidence(evaluation: Evaluation) -> list[tuple[str, str, str]]:
    """Aggregate criterion results deterministically into (objective_id, attainment, rationale)."""
    grouped: dict[str, list[CriterionEvaluation]] = defaultdict(list)
    for result in evaluation.criterion_results:
        grouped[result.objective_id].append(result)

    rolled_up: list[tuple[str, str, str]] = []
    for objective_id in sorted(grouped):
        criteria = sorted(grouped[objective_id], key=lambda item: item.criterion_id)
        attainments = {item.attainment for item in criteria}
        if attainments == {"NO_EVIDENCE"}:
            attainment = "NO_EVIDENCE"
        elif attainments == {"COMPLETE"}:
            attainment = "COMPLETE"
        elif attainments - {"NO_EVIDENCE"} == {"INSUFFICIENT"}:
            attainment = "INSUFFICIENT"
        else:
            attainment = "PARTIAL"
        rationale = "; ".join(
            f"{item.criterion_id}:{item.attainment} ({item.response_status})" for item in criteria
        )
        rolled_up.append((objective_id, attainment, rationale))
    return rolled_up


class InteractionService:
    """Manage post-attempt debrief state, checkpoints, abandonment, and atomic consolidation."""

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

    def _require_attempt_and_interaction(
        self,
        attempt_id: str,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        attempt = queries.get_attempt_by_id(self._conn, attempt_id)
        if attempt is None:
            raise IpcDomainError("NOT_FOUND", f"Attempt '{attempt_id}' not found")
        interaction = queries.get_interaction_by_attempt_id(self._conn, attempt_id)
        if interaction is None:
            raise IpcDomainError("NOT_FOUND", f"Interaction for attempt '{attempt_id}' not found")
        return attempt, interaction

    def show(self, attempt_id: str) -> dict[str, Any]:
        """Return the read-only InteractionDetail including optional evaluation and checkpoint."""
        self._session_service.admit_deadline()
        attempt, interaction = self._require_attempt_and_interaction(attempt_id)

        eval_row = queries.get_evaluation_by_attempt_id(self._conn, attempt_id)
        evaluation = (
            validate_stored(eval_row["evaluation_json"], validate_evaluation, label="evaluation")
            if eval_row is not None
            else None
        )

        cp_row = queries.get_debrief_checkpoint_by_attempt_id(self._conn, attempt_id)
        checkpoint: DebriefCheckpoint | None = None
        if cp_row is not None:
            open_probes = decode_stored_json(
                cp_row["open_probes_json"],
                label="debrief checkpoint open_probes",
            )
            try:
                checkpoint = DebriefCheckpoint.model_validate(
                    {
                        "attempt_id": cp_row["attempt_id"],
                        "stage": cp_row["stage"],
                        "summary": cp_row["summary"],
                        "open_probes": open_probes,
                        "updated_at": cp_row["updated_at"],
                    }
                )
            except ValidationError as exc:
                raise IpcDomainError(
                    "CORRUPT",
                    f"Stored debrief checkpoint is corrupt: {exc}",
                ) from exc

        summary = _build_summary_or_corrupt(
            attempt=attempt,
            interaction=interaction,
            has_evaluation=evaluation is not None,
        )
        try:
            detail = InteractionDetail(
                interaction=summary,
                checkpoint=checkpoint,
                evaluation=evaluation,
            )
        except ValidationError as exc:
            raise IpcDomainError("CORRUPT", f"Stored interaction state is corrupt: {exc}") from exc
        return detail.model_dump(mode="json")

    def defer(self, attempt_id: str) -> dict[str, Any]:
        """Mark an OPEN interaction as deferred without changing its disposition."""
        self._session_service.admit_deadline()
        with write_transaction(self._conn):
            attempt, interaction = self._require_attempt_and_interaction(attempt_id)
            if interaction["disposition"] != "OPEN":
                raise IpcDomainError(
                    "INVALID_STATE_TRANSITION",
                    f"Cannot defer interaction in disposition '{interaction['disposition']}'",
                )
            now = self._wall_clock()
            queries.update_interaction_deferred_at(
                self._conn,
                attempt_id=attempt_id,
                deferred_at=now,
                updated_at=now,
            )
            updated = dict(interaction)
            updated["deferred_at"] = now
            updated["updated_at"] = now
            has_evaluation = (
                queries.get_evaluation_by_attempt_id(self._conn, attempt_id) is not None
            )
            return _build_summary_or_corrupt(
                attempt=attempt,
                interaction=updated,
                has_evaluation=has_evaluation,
            ).model_dump(mode="json")

    def checkpoint(
        self,
        attempt_id: str,
        *,
        stage: str,
        summary: str,
        open_probes: list[str],
    ) -> dict[str, Any]:
        """Upsert a lightweight structured debrief checkpoint on an OPEN interaction."""
        self._session_service.admit_deadline()
        now = self._wall_clock()
        try:
            checkpoint = DebriefCheckpoint.model_validate(
                {
                    "attempt_id": attempt_id,
                    "stage": stage,
                    "summary": summary,
                    "open_probes": open_probes,
                    "updated_at": now,
                }
            )
        except ValidationError as exc:
            raise IpcDomainError("VALIDATION_ERROR", str(exc)) from exc

        with write_transaction(self._conn):
            _, interaction = self._require_attempt_and_interaction(attempt_id)
            if interaction["disposition"] != "OPEN":
                raise IpcDomainError(
                    "INVALID_STATE_TRANSITION",
                    f"Cannot checkpoint interaction in disposition '{interaction['disposition']}'",
                )
            queries.upsert_debrief_checkpoint(
                self._conn,
                attempt_id=checkpoint.attempt_id,
                stage=checkpoint.stage,
                summary=checkpoint.summary,
                open_probes_json=json.dumps(list(checkpoint.open_probes)),
                updated_at=checkpoint.updated_at,
            )
        return checkpoint.model_dump(mode="json")

    def abandon(self, attempt_id: str, *, reason: str | None = None) -> dict[str, Any]:
        """Transition an OPEN interaction to ABANDONED while retaining all stored evidence."""
        self._session_service.admit_deadline()
        raw_reason: Any = reason
        if raw_reason is not None and (not isinstance(raw_reason, str) or not raw_reason.strip()):
            raise IpcDomainError(
                "VALIDATION_ERROR",
                "Abandon reason must be a non-empty string when provided",
            )

        with write_transaction(self._conn):
            attempt, interaction = self._require_attempt_and_interaction(attempt_id)
            if interaction["disposition"] != "OPEN":
                raise IpcDomainError(
                    "INVALID_STATE_TRANSITION",
                    f"Cannot abandon interaction in disposition '{interaction['disposition']}'",
                )
            now = self._wall_clock()
            queries.update_interaction_disposition(
                self._conn,
                attempt_id=attempt_id,
                disposition="ABANDONED",
                deferred_at=None,
                updated_at=now,
            )
        return {
            "attempt_id": attempt["attempt_id"],
            "assessment_id": attempt["assessment_id"],
            "workspace_id": attempt["workspace_id"],
            "disposition": "ABANDONED",
            "sub_phase": None,
            "deferred_at": None,
            "abandoned_at": now,
            "reason": reason,
        }

    def reopen(self, attempt_id: str) -> dict[str, Any]:
        """Transition an ABANDONED interaction back to OPEN preserving derived sub_phase."""
        self._session_service.admit_deadline()
        with write_transaction(self._conn):
            attempt, interaction = self._require_attempt_and_interaction(attempt_id)
            if interaction["disposition"] != "ABANDONED":
                raise IpcDomainError(
                    "INVALID_STATE_TRANSITION",
                    f"Cannot reopen interaction in disposition '{interaction['disposition']}'",
                )
            now = self._wall_clock()
            queries.update_interaction_disposition(
                self._conn,
                attempt_id=attempt_id,
                disposition="OPEN",
                deferred_at=None,
                updated_at=now,
            )
            updated = dict(interaction)
            updated["disposition"] = "OPEN"
            updated["deferred_at"] = None
            updated["updated_at"] = now
            has_evaluation = (
                queries.get_evaluation_by_attempt_id(self._conn, attempt_id) is not None
            )
            return _build_summary_or_corrupt(
                attempt=attempt,
                interaction=updated,
                has_evaluation=has_evaluation,
            ).model_dump(mode="json")

    def consolidate(
        self,
        attempt_id: str,
        *,
        observations: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Atomically consolidate an evaluated OPEN interaction and optional observations."""
        self._session_service.admit_deadline()
        parsed_observations: ObservationBatch | None = None
        if observations is not None:
            try:
                parsed_observations = ObservationBatch.model_validate(observations)
            except ValidationError as exc:
                raise IpcDomainError("VALIDATION_ERROR", str(exc)) from exc

        try:
            with write_transaction(self._conn):
                attempt, interaction = self._require_attempt_and_interaction(attempt_id)
                existing = queries.get_consolidated_interaction_by_attempt_id(
                    self._conn,
                    attempt_id,
                )
                # Why: Idempotency check runs before state/observation writes so retries never
                # duplicate consolidation rows, objective evidence, or bundled observations.
                if existing is not None or interaction["disposition"] == "CONSOLIDATED":
                    if existing is None:
                        raise IpcDomainError(
                            "CORRUPT",
                            f"Interaction '{attempt_id}' is CONSOLIDATED without a "
                            "consolidated_interactions row",
                        )
                    if interaction["disposition"] != "CONSOLIDATED":
                        raise IpcDomainError(
                            "CORRUPT",
                            f"Consolidated record exists for attempt '{attempt_id}' but "
                            f"interaction disposition is '{interaction['disposition']}'",
                        )
                    return ConsolidationResult(
                        attempt_id=attempt_id,
                        assessment_id=existing["assessment_id"],
                        status="ALREADY_CONSOLIDATED",
                        consolidated_at=existing["consolidated_at"],
                    ).model_dump(mode="json")

                if interaction["disposition"] != "OPEN":
                    raise IpcDomainError(
                        "INVALID_STATE_TRANSITION",
                        "Cannot consolidate interaction in disposition "
                        f"'{interaction['disposition']}'",
                    )

                eval_row = queries.get_evaluation_by_attempt_id(self._conn, attempt_id)
                if eval_row is None:
                    raise IpcDomainError(
                        "INVALID_STATE_TRANSITION",
                        f"Cannot consolidate attempt '{attempt_id}' before evaluation is submitted",
                    )

                if parsed_observations is not None:
                    for obs in parsed_observations.observations:
                        if queries.get_objective_by_id(self._conn, obs.objective_id) is None:
                            raise IpcDomainError(
                                "NOT_FOUND",
                                f"Objective '{obs.objective_id}' not found",
                            )

                evaluation = load_aligned_evaluation(
                    eval_row["evaluation_json"],
                    attempt_id=attempt_id,
                    assessment_id=attempt["assessment_id"],
                )
                evidence_items = _rollup_objective_evidence(evaluation)
                for objective_id, _, _ in evidence_items:
                    if queries.get_objective_by_id(self._conn, objective_id) is None:
                        raise IpcDomainError(
                            "CORRUPT",
                            f"Stored evaluation references unknown objective '{objective_id}'",
                        )
                now = self._wall_clock()
                consolidation_id = new_id("cons")

                queries.update_interaction_disposition(
                    self._conn,
                    attempt_id=attempt_id,
                    disposition="CONSOLIDATED",
                    deferred_at=None,
                    updated_at=now,
                )
                queries.insert_consolidated_interaction(
                    self._conn,
                    consolidation_id=consolidation_id,
                    interaction_id=interaction["interaction_id"],
                    attempt_id=attempt_id,
                    assessment_id=attempt["assessment_id"],
                    workspace_id=attempt["workspace_id"],
                    evaluation_id=eval_row["evaluation_id"],
                    consolidated_at=now,
                )
                for objective_id, attainment, rationale in evidence_items:
                    queries.insert_consolidated_objective_evidence(
                        self._conn,
                        evidence_id=new_id("evid"),
                        consolidation_id=consolidation_id,
                        objective_id=objective_id,
                        attainment=attainment,
                        rationale=rationale,
                        created_at=now,
                    )
                if parsed_observations is not None:
                    for obs in parsed_observations.observations:
                        queries.insert_observation(
                            self._conn,
                            observation_id=new_id("obs"),
                            workspace_id=attempt["workspace_id"],
                            objective_id=obs.objective_id,
                            kind=obs.kind,
                            note=obs.note,
                            created_at=now,
                        )

                return ConsolidationResult(
                    attempt_id=attempt_id,
                    assessment_id=attempt["assessment_id"],
                    status="CONSOLIDATED",
                    consolidated_at=now,
                ).model_dump(mode="json")
        except sqlite3.IntegrityError as exc:
            # Why: If a concurrent writer committed consolidated_interactions for the same
            # attempt_id between check and insert, return the winning consolidation record.
            if "consolidated_interactions.attempt_id" in str(exc).lower():
                existing = queries.get_consolidated_interaction_by_attempt_id(
                    self._conn,
                    attempt_id,
                )
                if existing is not None:
                    return ConsolidationResult(
                        attempt_id=attempt_id,
                        assessment_id=existing["assessment_id"],
                        status="ALREADY_CONSOLIDATED",
                        consolidated_at=existing["consolidated_at"],
                    ).model_dump(mode="json")
            raise
