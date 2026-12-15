"""Strict Pydantic v2 models and JSON Schema exporter for learningctl CLI contracts (DEF-04)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from live_quiz.schemas.base import StrictBaseModel
from live_quiz.schemas.contracts import NonEmptyStr

CLI_SCHEMA_VERSION: Literal[1] = 1

CliErrorCode = Literal[
    # 5-class DB / daemon taxonomy (ADR-0010 §4)
    "NOT_PROVISIONED",
    "MISSING_OR_LOCKED",
    "CORRUPT",
    "MIGRATION_REQUIRED",
    "UNSUPPORTED_SCHEMA",
    # Workspace & contract validation errors
    "UNREGISTERED_WORKSPACE_MARKER",
    "UNSUPPORTED_SCHEMA_VERSION",
    "VALIDATION_ERROR",
    # Domain & state-gate errors
    "ACTIVE_SESSION_EXISTS",
    "RUBRIC_ACCESS_BLOCKED",
    "CONFLICT_EVALUATION_MISMATCH",
    "ALREADY_CONSOLIDATED",
    "NOT_FOUND",
]

_ERROR_EXIT_CODES: dict[CliErrorCode, int] = {
    "VALIDATION_ERROR": 2,
    "UNSUPPORTED_SCHEMA_VERSION": 3,
    "UNREGISTERED_WORKSPACE_MARKER": 4,
    "NOT_FOUND": 5,
    "ACTIVE_SESSION_EXISTS": 6,
    "RUBRIC_ACCESS_BLOCKED": 7,
    "CONFLICT_EVALUATION_MISMATCH": 8,
    "ALREADY_CONSOLIDATED": 9,
    "NOT_PROVISIONED": 10,
    "MISSING_OR_LOCKED": 11,
    "CORRUPT": 12,
    "MIGRATION_REQUIRED": 13,
    "UNSUPPORTED_SCHEMA": 14,
}


def exit_code_for_error(code: CliErrorCode) -> int:
    """Return the deterministic non-zero process exit code for a CLI error code."""
    return _ERROR_EXIT_CODES[code]


class WorkspaceMarker(StrictBaseModel):
    """Schema for the nearest-ancestor .learning-workspace marker file."""

    schema_version: Literal[1]
    workspace_id: NonEmptyStr
    name: NonEmptyStr | None = None
    created_at: NonEmptyStr | None = None


class CliError(StrictBaseModel):
    """Structured error object returned by learningctl --json on failure."""

    code: CliErrorCode
    message: NonEmptyStr
    details: dict[str, Any] | None = None


class CliSuccessEnvelope(StrictBaseModel):
    """Standardized success envelope emitted by every learningctl --json command."""

    cli_schema_version: Literal[1] = CLI_SCHEMA_VERSION
    ok: Literal[True] = True
    command: NonEmptyStr
    data: dict[str, Any]


class CliErrorEnvelope(StrictBaseModel):
    """Standardized error envelope emitted by every learningctl --json command."""

    cli_schema_version: Literal[1] = CLI_SCHEMA_VERSION
    ok: Literal[False] = False
    command: NonEmptyStr
    error: CliError


class ActiveAttemptSummary(StrictBaseModel):
    """Summary of the single daemon-wide ACTIVE quiz attempt."""

    attempt_id: NonEmptyStr
    assessment_id: NonEmptyStr
    workspace_id: NonEmptyStr
    accumulated_active_ns: int = Field(ge=0)
    time_limit_ns: int | None = Field(default=None, gt=0)


class PausedAttemptSummary(StrictBaseModel):
    """Summary of a PAUSED quiz attempt awaiting resumption or early close."""

    attempt_id: NonEmptyStr
    assessment_id: NonEmptyStr
    workspace_id: NonEmptyStr
    accumulated_active_ns: int = Field(ge=0)
    time_limit_ns: int | None = Field(default=None, gt=0)


InteractionDisposition = Literal["OPEN", "CONSOLIDATED", "ABANDONED"]
OpenSubPhase = Literal["awaiting_evaluation", "awaiting_debrief"]


class InteractionSummary(StrictBaseModel):
    """Summary of a 1:1 post-attempt interaction returned by learningctl status."""

    attempt_id: NonEmptyStr
    assessment_id: NonEmptyStr
    workspace_id: NonEmptyStr
    disposition: InteractionDisposition
    sub_phase: OpenSubPhase | None = None
    deferred_at: NonEmptyStr | None = None
    abandoned_at: NonEmptyStr | None = None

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
        if self.scope == "workspace" and self.workspace_id is None:
            raise ValueError("workspace-scoped status requires non-null workspace_id")
        if not self.include_abandoned and any(
            item.disposition == "ABANDONED" for item in self.interactions
        ):
            raise ValueError(
                "ABANDONED interactions must be omitted unless include_abandoned=True"
            )
        return self


DebriefStage = Literal["OVERVIEW", "REFLECTION", "CONSOLIDATION"]


class DebriefCheckpoint(StrictBaseModel):
    """Lightweight structured debrief progress checkpoint (never full chat transcripts)."""

    attempt_id: NonEmptyStr
    stage: DebriefStage
    summary: NonEmptyStr
    open_probes: list[NonEmptyStr]
    updated_at: NonEmptyStr


class ConsolidationResult(StrictBaseModel):
    """Idempotent consolidation response returned by learningctl interaction consolidate."""

    attempt_id: NonEmptyStr
    assessment_id: NonEmptyStr
    status: Literal["CONSOLIDATED", "ALREADY_CONSOLIDATED"]
    consolidated_at: NonEmptyStr


CLI_SCHEMA_MODELS: dict[str, type[BaseModel]] = {
    "workspace-marker.schema.json": WorkspaceMarker,
    "cli-status.schema.json": StatusPayload,
    "debrief-checkpoint.schema.json": DebriefCheckpoint,
    "consolidation-result.schema.json": ConsolidationResult,
    "cli-error.schema.json": CliError,
}


def export_cli_json_schemas(output_dir: Path) -> list[Path]:
    """Write deterministic JSON Schema files for learningctl CLI contracts."""
    output_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for filename, model in CLI_SCHEMA_MODELS.items():
        target = output_dir / filename
        schema = model.model_json_schema()
        target.write_text(
            json.dumps(schema, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        written.append(target)
    return written
