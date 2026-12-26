"""Strict Pydantic v2 models for questionnaire, rubric, attempt, and evaluation contracts."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Mapping
from typing import Annotated, Any, Literal, cast

from pydantic import Field, model_validator

from live_quiz.schemas.base import (
    SUPPORTED_SCHEMA_VERSION,
    StrictBaseModel,
    UnsupportedSchemaVersionError,
)

NonEmptyStr = Annotated[str, Field(min_length=1, pattern=r"\S")]
FailureMode = Literal["CONCEPTUAL", "LOGICAL", "SYNTACTIC", "OMISSION", "REGRESSION"]
ResponseStatus = Literal["SUBMITTED", "DRAFT", "UNANSWERED"]
AttemptTerminalStatus = Literal["COMPLETED", "CLOSED_EARLY", "TIMED_OUT"]
AttainmentLevel = Literal["COMPLETE", "PARTIAL", "INSUFFICIENT", "NO_EVIDENCE"]
ResponsePayload = str | list[str] | dict[str, str] | None


# --- Questionnaire (Public Presentation Contract) ---


class TimingPolicy(StrictBaseModel):
    """Explicit timing policy (timed with positive limit, or untimed)."""

    mode: Literal["timed", "untimed"]
    time_limit_seconds: int | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def _validate_timing_consistency(self) -> TimingPolicy:
        if self.mode == "timed":
            if self.time_limit_seconds is None:
                raise ValueError("timed mode requires time_limit_seconds > 0")
        elif self.time_limit_seconds is not None:
            raise ValueError("untimed mode requires time_limit_seconds to be null")
        return self


class SelectOption(StrictBaseModel):
    """Single option in a select question."""

    id: NonEmptyStr
    label: NonEmptyStr


class MappingItem(StrictBaseModel):
    """Single item or target in a mapping question."""

    id: NonEmptyStr
    label: NonEmptyStr


class _QuestionBase(StrictBaseModel):
    """Shared fields across all four canonical question primitives."""

    id: NonEmptyStr
    prompt: NonEmptyStr
    objectives: list[NonEmptyStr] = Field(min_length=1)
    stimulus: NonEmptyStr | None = None
    chain_id: NonEmptyStr | None = None


class SelectQuestion(_QuestionBase):
    """Single-choice or multiple-choice selection primitive."""

    type: Literal["select"]
    selection_mode: Literal["single", "multiple"]
    options: list[SelectOption] = Field(min_length=2)

    @model_validator(mode="after")
    def _validate_unique_option_ids(self) -> SelectQuestion:
        ids = [opt.id for opt in self.options]
        if len(ids) != len(set(ids)):
            raise ValueError("option ids must be unique within a select question")
        return self


class TextQuestion(_QuestionBase):
    """Open-ended single-line or multi-line markdown text primitive."""

    type: Literal["text"]
    multiline: bool
    placeholder: NonEmptyStr | None = None


class CodeQuestion(_QuestionBase):
    """Static code editor primitive (zero runtime execution, ADR-0003)."""

    type: Literal["code"]
    language: NonEmptyStr
    read_only_preamble: str | None = None
    initial_buffer: str


class MappingQuestion(_QuestionBase):
    """Ordered sequencing or key-value association primitive."""

    type: Literal["mapping"]
    mapping_mode: Literal["order", "associate"]
    items: list[MappingItem] = Field(min_length=2)
    targets: list[MappingItem] | None = Field(default=None, min_length=2)

    @model_validator(mode="after")
    def _validate_items_and_targets(self) -> MappingQuestion:
        item_ids = [item.id for item in self.items]
        if len(item_ids) != len(set(item_ids)):
            raise ValueError("item ids must be unique within a mapping question")

        if self.mapping_mode == "order":
            if self.targets is not None:
                raise ValueError("order mapping_mode requires targets to be null")
        else:
            if self.targets is None:
                raise ValueError("associate mapping_mode requires at least 2 targets")
            target_ids = [t.id for t in self.targets]
            if len(target_ids) != len(set(target_ids)):
                raise ValueError("target ids must be unique within a mapping question")
        return self


Question = Annotated[
    SelectQuestion | TextQuestion | CodeQuestion | MappingQuestion,
    Field(discriminator="type"),
]


class Questionnaire(StrictBaseModel):
    """Public presentation contract (questionnaire.json)."""

    schema_version: Literal[1]
    title: NonEmptyStr
    objectives: list[NonEmptyStr] = Field(min_length=1)
    timing: TimingPolicy
    questions: list[Question] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_questions_and_chains(self) -> Questionnaire:
        question_ids = [q.id for q in self.questions]
        if len(question_ids) != len(set(question_ids)):
            raise ValueError("question ids must be unique within a questionnaire")

        chain_counts = Counter(q.chain_id for q in self.questions if q.chain_id is not None)
        for chain_id, count in chain_counts.items():
            if count > 3:
                raise ValueError(
                    f"question chain '{chain_id}' has {count} questions; maximum is 3"
                )

        declared_objectives = set(self.objectives)
        for question in self.questions:
            unknown = set(question.objectives) - declared_objectives
            if unknown:
                raise ValueError(
                    f"question '{question.id}' references undeclared objectives: {sorted(unknown)}"
                )
        return self


def validate_questionnaire(raw: Any) -> Questionnaire:
    """Validate a questionnaire payload, failing closed on non-mappings or bad schema_version."""
    if not isinstance(raw, Mapping):
        return Questionnaire.model_validate(raw)
    mapping = cast(Mapping[str, Any], raw)
    version: Any = mapping.get("schema_version")
    if type(version) is not int or version != SUPPORTED_SCHEMA_VERSION:
        raise UnsupportedSchemaVersionError(
            f"UNSUPPORTED_SCHEMA_VERSION: expected {SUPPORTED_SCHEMA_VERSION}, got {version!r}"
        )
    return Questionnaire.model_validate(mapping)


def audit_fingerprint(questionnaire: Questionnaire) -> str:
    """Compute a deterministic stdlib SHA-256 audit fingerprint over a validated questionnaire."""
    canonical = json.dumps(
        questionnaire.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# --- Rubric (Private Evaluation Contract) ---


class AttainmentLevels(StrictBaseModel):
    """Observable criteria definitions for each rubric attainment level."""

    COMPLETE: NonEmptyStr
    PARTIAL: NonEmptyStr
    INSUFFICIENT: NonEmptyStr


class RubricCriterion(StrictBaseModel):
    """Single deterministic grading criterion mapped to a question and objective."""

    criterion_id: NonEmptyStr
    question_id: NonEmptyStr
    objective_id: NonEmptyStr
    expected_answer: NonEmptyStr
    attainment_levels: AttainmentLevels
    failure_modes: list[FailureMode] = Field(min_length=1)
    misconception_signatures: list[NonEmptyStr]


class Rubric(StrictBaseModel):
    """Private evaluation contract (rubric.json)."""

    schema_version: Literal[1]
    criteria: list[RubricCriterion] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_unique_criteria(self) -> Rubric:
        criterion_ids = [c.criterion_id for c in self.criteria]
        if len(criterion_ids) != len(set(criterion_ids)):
            raise ValueError("criterion_id values must be unique within a rubric")
        return self


def validate_rubric(raw: Any) -> Rubric:
    """Validate a rubric payload, failing closed on bad schema_version."""
    if not isinstance(raw, Mapping):
        return Rubric.model_validate(raw)
    mapping = cast(Mapping[str, Any], raw)
    version: Any = mapping.get("schema_version")
    if type(version) is not int or version != SUPPORTED_SCHEMA_VERSION:
        raise UnsupportedSchemaVersionError(
            f"UNSUPPORTED_SCHEMA_VERSION: expected {SUPPORTED_SCHEMA_VERSION}, got {version!r}"
        )
    return Rubric.model_validate(mapping)


def validate_pair(questionnaire: Questionnaire, rubric: Rubric) -> None:
    """Verify per-question objective alignment and complete question coverage for (Q, R)."""
    question_objectives = {q.id: set(q.objectives) for q in questionnaire.questions}
    covered_questions: set[str] = set()
    for criterion in rubric.criteria:
        if criterion.question_id not in question_objectives:
            raise ValueError(
                f"rubric criterion '{criterion.criterion_id}' references unknown "
                f"question_id '{criterion.question_id}'"
            )
        if criterion.objective_id not in question_objectives[criterion.question_id]:
            raise ValueError(
                f"rubric criterion '{criterion.criterion_id}' references objective_id "
                f"'{criterion.objective_id}' not declared on question '{criterion.question_id}'"
            )
        covered_questions.add(criterion.question_id)

    uncovered = sorted(set(question_objectives) - covered_questions)
    if uncovered:
        raise ValueError(f"rubric does not cover all questionnaire questions: {uncovered}")


# --- Attempt (Durable Execution Evidence) ---


class AttemptResponse(StrictBaseModel):
    """Single question response preserving the Response State Triad and objective refs."""

    question_id: NonEmptyStr
    objectives: list[NonEmptyStr] = Field(min_length=1)
    response_status: ResponseStatus
    payload: ResponsePayload = None

    @model_validator(mode="after")
    def _validate_triad_payload(self) -> AttemptResponse:
        if self.response_status == "UNANSWERED" and self.payload is not None:
            raise ValueError("UNANSWERED response must have null payload")
        if self.response_status in ("SUBMITTED", "DRAFT") and self.payload is None:
            raise ValueError(f"{self.response_status} response must carry a non-null payload")
        return self


class Attempt(StrictBaseModel):
    """Terminal attempt payload (attempt.json / unified DB record)."""

    attempt_id: NonEmptyStr
    assessment_id: NonEmptyStr
    schema_version: Literal[1]
    workspace_id: NonEmptyStr
    status: AttemptTerminalStatus
    accumulated_active_ns: int = Field(ge=0)
    time_limit_ns: int | None = Field(default=None, gt=0)
    wall_clock_duration_ns: int = Field(ge=0)
    responses: list[AttemptResponse] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_terminal_invariants(self) -> Attempt:
        question_ids = [r.question_id for r in self.responses]
        if len(question_ids) != len(set(question_ids)):
            raise ValueError("response question_id values must be unique within an attempt")

        if self.status == "TIMED_OUT" and self.time_limit_ns is None:
            raise ValueError("TIMED_OUT attempt requires non-null time_limit_ns")

        if self.status == "COMPLETED":
            non_submitted = [
                r.question_id for r in self.responses if r.response_status != "SUBMITTED"
            ]
            if non_submitted:
                raise ValueError(
                    "COMPLETED attempt requires every response to be SUBMITTED; "
                    f"non-submitted questions: {non_submitted}"
                )
        return self


# --- Evaluation (Diagnostic Assessment Report) ---


class CriterionEvaluation(StrictBaseModel):
    """Evidence-first diagnostic evaluation for a single rubric criterion."""

    criterion_id: NonEmptyStr
    question_id: NonEmptyStr
    objective_id: NonEmptyStr
    response_status: ResponseStatus
    attainment: AttainmentLevel
    draft_provenance_disclosed: bool
    failure_mode: FailureMode | None = None
    misconception_hypothesis: NonEmptyStr | None = None
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    debrief_probes: list[NonEmptyStr]

    @model_validator(mode="after")
    def _validate_evidence_first_rules(self) -> CriterionEvaluation:
        if self.response_status == "UNANSWERED":
            if self.attainment != "NO_EVIDENCE":
                raise ValueError("UNANSWERED criterion must report attainment='NO_EVIDENCE'")
            if self.misconception_hypothesis is not None:
                raise ValueError(
                    "UNANSWERED criterion must not infer a misconception_hypothesis"
                )
            if self.failure_mode is not None:
                raise ValueError("UNANSWERED criterion must not assign a failure_mode")
            if self.draft_provenance_disclosed:
                raise ValueError(
                    "UNANSWERED criterion must set draft_provenance_disclosed=False"
                )
        else:
            if self.attainment == "NO_EVIDENCE":
                raise ValueError(
                    f"{self.response_status} criterion must not report attainment='NO_EVIDENCE'"
                )
            if self.response_status == "DRAFT" and not self.draft_provenance_disclosed:
                raise ValueError("DRAFT criterion must disclose draft provenance")
            if self.response_status == "SUBMITTED" and self.draft_provenance_disclosed:
                raise ValueError(
                    "SUBMITTED criterion must set draft_provenance_disclosed=False"
                )
        return self


class Evaluation(StrictBaseModel):
    """Context-isolated post-hoc evaluation bound 1:1 to attempt_id (evaluation.json)."""

    attempt_id: NonEmptyStr
    assessment_id: NonEmptyStr
    schema_version: Literal[1]
    criterion_results: list[CriterionEvaluation] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_unique_criterion_results(self) -> Evaluation:
        ids = [c.criterion_id for c in self.criterion_results]
        if len(ids) != len(set(ids)):
            raise ValueError("criterion_id values must be unique within an evaluation")
        return self


def validate_evaluation(raw: Any) -> Evaluation:
    """Validate an evaluation payload, failing closed on bad schema_version."""
    if not isinstance(raw, Mapping):
        return Evaluation.model_validate(raw)
    mapping = cast(Mapping[str, Any], raw)
    version: Any = mapping.get("schema_version")
    if type(version) is not int or version != SUPPORTED_SCHEMA_VERSION:
        raise UnsupportedSchemaVersionError(
            f"UNSUPPORTED_SCHEMA_VERSION: expected {SUPPORTED_SCHEMA_VERSION}, got {version!r}"
        )
    return Evaluation.model_validate(mapping)


def canonical_evaluation_digest(evaluation: Evaluation) -> str:
    """Compute a deterministic SHA-256 digest for AC-CON-07 idempotent retry equality."""
    data = evaluation.model_dump(mode="json")
    data["criterion_results"] = sorted(
        data["criterion_results"], key=lambda item: item["criterion_id"]
    )
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def evaluations_equal(left: Evaluation, right: Evaluation) -> bool:
    """Return True iff two evaluations are canonically identical (AC-CON-07)."""
    return canonical_evaluation_digest(left) == canonical_evaluation_digest(right)
