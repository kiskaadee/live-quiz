"""Strict Pydantic v2 models and JSON Schema exporter for learningctl CLI contracts (DEF-04)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal, cast

from pydantic import AfterValidator, BaseModel, Field, model_validator

from live_quiz.schemas.base import (
    SUPPORTED_SCHEMA_VERSION,
    StrictBaseModel,
    UnsupportedSchemaVersionError,
)
from live_quiz.schemas.contracts import Evaluation, NonEmptyStr
from live_quiz.schemas.export import write_json_schemas

CLI_SCHEMA_VERSION: Literal[1] = 1

_ISO_UTC_PATTERN = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$"


def _validate_iso_utc(value: str) -> str:
    """Validate that an ISO-8601 UTC timestamp string represents a real calendar instant."""
    datetime.fromisoformat(value.replace("Z", "+00:00"))
    return value


IsoUtcTimestamp = Annotated[
    str,
    Field(pattern=_ISO_UTC_PATTERN),
    AfterValidator(_validate_iso_utc),
]

CliErrorCode = Literal[
    # Contract & workspace errors
    "VALIDATION_ERROR",
    "UNSUPPORTED_SCHEMA_VERSION",
    "UNREGISTERED_WORKSPACE_MARKER",
    "NOT_FOUND",
    "ACTIVE_SESSION_EXISTS",
    "RUBRIC_ACCESS_BLOCKED",
    "CONFLICT_EVALUATION_MISMATCH",
    "WORKSPACE_NOT_FOUND",
    # 5-class DB / daemon taxonomy (ADR-0010 §4)
    "NOT_PROVISIONED",
    "MISSING_OR_LOCKED",
    "CORRUPT",
    "MIGRATION_REQUIRED",
    "UNSUPPORTED_SCHEMA",
    # Lifecycle state-machine error
    "INVALID_STATE_TRANSITION",
]

_ERROR_EXIT_CODES: dict[CliErrorCode, int] = {
    "VALIDATION_ERROR": 2,
    "UNSUPPORTED_SCHEMA_VERSION": 3,
    "UNREGISTERED_WORKSPACE_MARKER": 4,
    "NOT_FOUND": 5,
    "ACTIVE_SESSION_EXISTS": 6,
    "RUBRIC_ACCESS_BLOCKED": 7,
    "CONFLICT_EVALUATION_MISMATCH": 8,
    "WORKSPACE_NOT_FOUND": 9,
    "NOT_PROVISIONED": 10,
    "MISSING_OR_LOCKED": 11,
    "CORRUPT": 12,
    "MIGRATION_REQUIRED": 13,
    "UNSUPPORTED_SCHEMA": 14,
    "INVALID_STATE_TRANSITION": 15,
}


def exit_code_for_error(code: CliErrorCode) -> int:
    """Return the deterministic non-zero process exit code for a CLI error code."""
    return _ERROR_EXIT_CODES[code]


class WorkspaceMarker(StrictBaseModel):
    """Schema for the nearest-ancestor .learning-workspace marker file."""

    schema_version: Literal[1]
    workspace_id: NonEmptyStr
    name: NonEmptyStr | None = None
    created_at: IsoUtcTimestamp | None = None


def validate_workspace_marker(raw: Any) -> WorkspaceMarker:
    """Validate a .learning-workspace payload, failing closed on non-mappings or bad version."""
    if not isinstance(raw, Mapping):
        return WorkspaceMarker.model_validate(raw)
    mapping = cast(Mapping[str, Any], raw)
    version: Any = mapping.get("schema_version")
    if type(version) is not int or version != SUPPORTED_SCHEMA_VERSION:
        raise UnsupportedSchemaVersionError(
            f"UNSUPPORTED_SCHEMA_VERSION: expected {SUPPORTED_SCHEMA_VERSION}, got {version!r}"
        )
    return WorkspaceMarker.model_validate(mapping)


class CliError(StrictBaseModel):
    """Structured error object nested inside CliErrorEnvelope."""

    code: CliErrorCode
    message: NonEmptyStr
    details: dict[str, Any] | None = None


class CliSuccessEnvelope(StrictBaseModel):
    """Standardized success envelope emitted by every learningctl --json command."""

    cli_schema_version: Literal[1]
    ok: Literal[True]
    command: NonEmptyStr
    data: dict[str, Any]


class CliErrorEnvelope(StrictBaseModel):
    """Standardized error envelope emitted by every learningctl --json command."""

    cli_schema_version: Literal[1]
    ok: Literal[False]
    command: NonEmptyStr
    error: CliError


class _InProgressAttemptSummary(StrictBaseModel):
    """Shared fields and timing invariant for ACTIVE and PAUSED attempt summaries."""

    attempt_id: NonEmptyStr
    assessment_id: NonEmptyStr
    workspace_id: NonEmptyStr
    accumulated_active_ns: int = Field(ge=0)
    time_limit_ns: int | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def _validate_not_expired(self) -> _InProgressAttemptSummary:
        if self.time_limit_ns is not None and self.accumulated_active_ns >= self.time_limit_ns:
            raise ValueError(
                "in-progress attempt summary must have accumulated_active_ns < time_limit_ns"
            )
        return self


class ActiveAttemptSummary(_InProgressAttemptSummary):
    """Summary of the single daemon-wide ACTIVE quiz attempt."""


class PausedAttemptSummary(_InProgressAttemptSummary):
    """Summary of a PAUSED quiz attempt awaiting resumption or early close."""


InteractionDisposition = Literal["OPEN", "CONSOLIDATED", "ABANDONED"]
OpenSubPhase = Literal["awaiting_evaluation", "awaiting_debrief"]


class InteractionSummary(StrictBaseModel):
    """Summary of a 1:1 post-attempt interaction returned by learningctl status."""

    attempt_id: NonEmptyStr
    assessment_id: NonEmptyStr
    workspace_id: NonEmptyStr
    disposition: InteractionDisposition
    sub_phase: OpenSubPhase | None = None
    deferred_at: IsoUtcTimestamp | None = None
    abandoned_at: IsoUtcTimestamp | None = None

    @model_validator(mode="after")
    def _validate_disposition_fields(self) -> InteractionSummary:
        if self.disposition == "OPEN":
            if self.sub_phase is None:
                raise ValueError("OPEN interaction requires derived sub_phase")
            if self.abandoned_at is not None:
                raise ValueError("OPEN interaction must have abandoned_at=None")
        else:
            if self.sub_phase is not None:
                raise ValueError(
                    f"{self.disposition} interaction must have sub_phase=None"
                )
            if self.deferred_at is not None:
                raise ValueError(
                    f"{self.disposition} interaction must have deferred_at=None"
                )
            if self.disposition == "ABANDONED" and self.abandoned_at is None:
                raise ValueError("ABANDONED interaction requires non-null abandoned_at")
            if self.disposition == "CONSOLIDATED" and self.abandoned_at is not None:
                raise ValueError("CONSOLIDATED interaction must have abandoned_at=None")
        return self


class StatusPayload(StrictBaseModel):
    """Read-only status snapshot returned by learningctl status [--all] [--include-abandoned]."""

    scope: Literal["workspace", "all"]
    workspace_id: NonEmptyStr | None = None
    include_abandoned: bool
    active_attempt: ActiveAttemptSummary | None = None
    paused_attempts: list[PausedAttemptSummary]
    interactions: list[InteractionSummary]

    @model_validator(mode="after")
    def _validate_scope_and_visibility(self) -> StatusPayload:
        if self.scope == "workspace":
            if self.workspace_id is None:
                raise ValueError("workspace-scoped status requires non-null workspace_id")
            for paused in self.paused_attempts:
                if paused.workspace_id != self.workspace_id:
                    raise ValueError(
                        f"paused attempt '{paused.attempt_id}' has workspace_id "
                        f"'{paused.workspace_id}' outside scoped workspace '{self.workspace_id}'"
                    )
            for interaction in self.interactions:
                if interaction.workspace_id != self.workspace_id:
                    raise ValueError(
                        f"interaction '{interaction.attempt_id}' has workspace_id "
                        f"'{interaction.workspace_id}' outside scoped workspace "
                        f"'{self.workspace_id}'"
                    )
        elif self.workspace_id is not None:
            raise ValueError("all-scoped status must have workspace_id=None")

        if not self.include_abandoned and any(
            item.disposition == "ABANDONED" for item in self.interactions
        ):
            raise ValueError(
                "ABANDONED interactions must be omitted unless include_abandoned=True"
            )

        seen_attempt_ids: set[str] = set()
        all_ids: list[str] = []
        if self.active_attempt is not None:
            all_ids.append(self.active_attempt.attempt_id)
        all_ids.extend(p.attempt_id for p in self.paused_attempts)
        all_ids.extend(i.attempt_id for i in self.interactions)
        for attempt_id in all_ids:
            if attempt_id in seen_attempt_ids:
                raise ValueError(
                    f"duplicate or overlapping attempt_id '{attempt_id}' in status payload"
                )
            seen_attempt_ids.add(attempt_id)
        return self


DebriefStage = Literal["OVERVIEW", "REFLECTION", "CONSOLIDATION"]


class DebriefCheckpoint(StrictBaseModel):
    """Lightweight structured debrief progress checkpoint (never full chat transcripts)."""

    attempt_id: NonEmptyStr
    stage: DebriefStage
    summary: NonEmptyStr
    open_probes: list[NonEmptyStr]
    updated_at: IsoUtcTimestamp


class ConsolidationResult(StrictBaseModel):
    """Idempotent consolidation response returned by learningctl interaction consolidate."""

    attempt_id: NonEmptyStr
    assessment_id: NonEmptyStr
    status: Literal["CONSOLIDATED", "ALREADY_CONSOLIDATED"]
    consolidated_at: IsoUtcTimestamp


class InteractionDetail(StrictBaseModel):
    """Full debrief view returned by learningctl interaction show --attempt-id <id>."""

    interaction: InteractionSummary
    checkpoint: DebriefCheckpoint | None = None
    evaluation: Evaluation | None = None

    @model_validator(mode="after")
    def _validate_attempt_alignment(self) -> InteractionDetail:
        expected_id = self.interaction.attempt_id
        if self.checkpoint is not None and self.checkpoint.attempt_id != expected_id:
            raise ValueError(
                f"checkpoint attempt_id '{self.checkpoint.attempt_id}' does not match "
                f"interaction attempt_id '{expected_id}'"
            )
        if self.evaluation is not None:
            if self.evaluation.attempt_id != expected_id:
                raise ValueError(
                    f"evaluation attempt_id '{self.evaluation.attempt_id}' does not match "
                    f"interaction attempt_id '{expected_id}'"
                )
            if self.evaluation.assessment_id != self.interaction.assessment_id:
                raise ValueError(
                    f"evaluation assessment_id '{self.evaluation.assessment_id}' does not match "
                    f"interaction assessment_id '{self.interaction.assessment_id}'"
                )

        if self.interaction.disposition == "OPEN":
            if self.interaction.sub_phase == "awaiting_evaluation" and self.evaluation is not None:
                raise ValueError(
                    "OPEN interaction in awaiting_evaluation must have evaluation=None"
                )
            if self.interaction.sub_phase == "awaiting_debrief" and self.evaluation is None:
                raise ValueError(
                    "OPEN interaction in awaiting_debrief requires non-null evaluation"
                )
        elif self.interaction.disposition == "CONSOLIDATED" and self.evaluation is None:
            raise ValueError("CONSOLIDATED interaction requires non-null evaluation")
        return self


ObservationKind = Literal["INTRODUCED", "EXPLORED", "PRACTICED"]


class ObservationInput(StrictBaseModel):
    """Single contextual observation submitted via observe or interaction consolidate."""

    objective_id: NonEmptyStr
    kind: ObservationKind
    note: NonEmptyStr | None = None


class ObservationBatch(StrictBaseModel):
    """Structured --observations payload for learningctl interaction consolidate."""

    observations: list[ObservationInput] = Field(min_length=1)


CLI_SCHEMA_MODELS: dict[str, type[BaseModel]] = {
    "workspace-marker.schema.json": WorkspaceMarker,
    "cli-status.schema.json": StatusPayload,
    "debrief-checkpoint.schema.json": DebriefCheckpoint,
    "consolidation-result.schema.json": ConsolidationResult,
    "cli-error.schema.json": CliErrorEnvelope,
    "interaction-detail.schema.json": InteractionDetail,
    "observations.schema.json": ObservationBatch,
}


def export_cli_json_schemas(output_dir: Path) -> list[Path]:
    """Write deterministic JSON Schema files for learningctl CLI contracts."""
    return write_json_schemas(CLI_SCHEMA_MODELS, output_dir)
