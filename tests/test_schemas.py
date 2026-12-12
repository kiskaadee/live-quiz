"""Hardened TDD suite for DEF-01 strict Pydantic v2 contracts and JSON Schema parity."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, cast

import jsonschema
import pytest
from pydantic import BaseModel, ValidationError

from live_quiz.schemas import (
    Attempt,
    Evaluation,
    Questionnaire,
    Rubric,
    UnsupportedSchemaVersionError,
    audit_fingerprint,
    canonical_evaluation_digest,
    evaluations_equal,
    export_json_schemas,
    validate_pair,
    validate_questionnaire,
)


def make_valid_questionnaire() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "title": "HTTP Caching Fundamentals",
        "objectives": ["obj-cache-control", "obj-etag"],
        "timing": {"mode": "timed", "time_limit_seconds": 900},
        "questions": [
            {
                "id": "q1",
                "type": "select",
                "prompt": "Which header validates a stale cached response?",
                "objectives": ["obj-etag"],
                "selection_mode": "single",
                "options": [
                    {"id": "a", "label": "If-None-Match"},
                    {"id": "b", "label": "Cache-Bust"},
                ],
                "chain_id": "chain-http",
            },
            {
                "id": "q2",
                "type": "text",
                "prompt": "Explain the difference between max-age and stale-while-revalidate.",
                "objectives": ["obj-cache-control"],
                "multiline": True,
                "chain_id": "chain-http",
            },
            {
                "id": "q3",
                "type": "code",
                "prompt": "Fix the Cache-Control response header in the handler.",
                "objectives": ["obj-cache-control"],
                "language": "python",
                "read_only_preamble": "def handle(req):",
                "initial_buffer": "    return {'Cache-Control': ''}",
                "chain_id": "chain-http",
            },
            {
                "id": "q4",
                "type": "mapping",
                "prompt": "Order the HTTP conditional request lifecycle steps.",
                "objectives": ["obj-etag"],
                "mapping_mode": "order",
                "items": [
                    {"id": "i1", "label": "Client sends If-None-Match"},
                    {"id": "i2", "label": "Server returns 304 Not Modified"},
                ],
            },
        ],
    }


def make_valid_associate_question() -> dict[str, Any]:
    return {
        "id": "q5",
        "type": "mapping",
        "prompt": "Match each HTTP status code to its meaning.",
        "objectives": ["obj-etag"],
        "mapping_mode": "associate",
        "items": [
            {"id": "i1", "label": "304"},
            {"id": "i2", "label": "200"},
        ],
        "targets": [
            {"id": "t1", "label": "Not Modified"},
            {"id": "t2", "label": "OK"},
        ],
    }


def make_valid_rubric() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "criteria": [
            {
                "criterion_id": "c1",
                "question_id": "q1",
                "objective_id": "obj-etag",
                "expected_answer": "a",
                "attainment_levels": {
                    "COMPLETE": "Selects If-None-Match.",
                    "PARTIAL": "N/A for single-choice.",
                    "INSUFFICIENT": "Selects any other option.",
                },
                "failure_modes": ["CONCEPTUAL"],
                "misconception_signatures": ["Confuses validation headers with cache busting"],
            },
            {
                "criterion_id": "c2",
                "question_id": "q2",
                "objective_id": "obj-cache-control",
                "expected_answer": (
                    "max-age defines freshness; "
                    "stale-while-revalidate serves stale while refreshing."
                ),
                "attainment_levels": {
                    "COMPLETE": "Accurately distinguishes both directives.",
                    "PARTIAL": "Explains one directive accurately.",
                    "INSUFFICIENT": "Misstates both directives.",
                },
                "failure_modes": ["CONCEPTUAL", "OMISSION"],
                "misconception_signatures": ["Treats stale-while-revalidate as hard expiry"],
            },
            {
                "criterion_id": "c3",
                "question_id": "q3",
                "objective_id": "obj-cache-control",
                "expected_answer": "return {'Cache-Control': 'public, max-age=60'}",
                "attainment_levels": {
                    "COMPLETE": "Sets valid Cache-Control header.",
                    "PARTIAL": "Sets header with minor syntax flaw.",
                    "INSUFFICIENT": "Leaves header empty or invalid.",
                },
                "failure_modes": ["SYNTACTIC"],
                "misconception_signatures": ["Omits max-age directive"],
            },
            {
                "criterion_id": "c4",
                "question_id": "q4",
                "objective_id": "obj-etag",
                "expected_answer": "i1, i2",
                "attainment_levels": {
                    "COMPLETE": "Orders request before 304 response.",
                    "PARTIAL": "N/A for two items.",
                    "INSUFFICIENT": "Reverses order.",
                },
                "failure_modes": ["LOGICAL"],
                "misconception_signatures": ["Confuses client and server turn order"],
            },
        ],
    }


def make_valid_attempt(status: str = "COMPLETED") -> dict[str, Any]:
    return {
        "attempt_id": "att-001",
        "assessment_id": "asmt-001",
        "schema_version": 1,
        "workspace_id": "ws-001",
        "status": status,
        "accumulated_active_ns": 120_000_000_000,
        "time_limit_ns": 900_000_000_000,
        "wall_clock_duration_ns": 125_000_000_000,
        "responses": [
            {
                "question_id": "q1",
                "objectives": ["obj-etag"],
                "response_status": "SUBMITTED",
                "payload": "a",
            },
            {
                "question_id": "q2",
                "objectives": ["obj-cache-control"],
                "response_status": "SUBMITTED",
                "payload": "",
            },
        ],
    }


def make_valid_evaluation() -> dict[str, Any]:
    return {
        "attempt_id": "att-001",
        "assessment_id": "asmt-001",
        "schema_version": 1,
        "criterion_results": [
            {
                "criterion_id": "c1",
                "question_id": "q1",
                "objective_id": "obj-etag",
                "response_status": "SUBMITTED",
                "attainment": "COMPLETE",
                "draft_provenance_disclosed": False,
                "failure_mode": None,
                "misconception_hypothesis": None,
                "confidence": 0.95,
                "debrief_probes": [],
            },
            {
                "criterion_id": "c2",
                "question_id": "q2",
                "objective_id": "obj-cache-control",
                "response_status": "DRAFT",
                "attainment": "PARTIAL",
                "draft_provenance_disclosed": True,
                "failure_mode": "OMISSION",
                "misconception_hypothesis": "Incomplete explanation of revalidation window",
                "confidence": 0.7,
                "debrief_probes": [
                    "What happens on the next request after stale-while-revalidate expires?"
                ],
            },
        ],
    }


def _set_nested(doc: dict[str, Any], path: tuple[str | int, ...], key: str, value: Any) -> None:
    target: Any = doc
    for segment in path:
        target = target[segment]
    target[key] = value


# --- Happy Path ---


def test_questionnaire_accepts_all_four_primitives() -> None:
    q = validate_questionnaire(make_valid_questionnaire())
    assert q.schema_version == 1
    assert len(q.questions) == 4


def test_validate_pair_accepts_complete_aligned_pair() -> None:
    q = validate_questionnaire(make_valid_questionnaire())
    r = Rubric.model_validate(make_valid_rubric())
    validate_pair(q, r)


def test_attempt_accepts_valid_completed_payload() -> None:
    a = Attempt.model_validate(make_valid_attempt("COMPLETED"))
    assert a.status == "COMPLETED"


def test_evaluation_accepts_valid_payload() -> None:
    e = Evaluation.model_validate(make_valid_evaluation())
    assert e.attempt_id == "att-001"


# --- AC-CON-01: Recursive extra="forbid" & strict=True Negative-Nesting Suite ---


@pytest.mark.parametrize(
    ("path", "key", "value"),
    [
        ((), "answer_key", "leak"),
        (("timing",), "rubric_criteria", "leak"),
        (("questions", 0), "expected_answer", "a"),
        (("questions", 0, "options", 0), "is_correct", True),
        (("questions", 1), "misconception_signatures", ["x"]),
        (("questions", 2), "test_runner", "pytest"),
        (("questions", 3), "correct_order", ["i1", "i2"]),
        (("questions", 3, "items", 0), "correct_rank", 1),
    ],
)
def test_questionnaire_rejects_extra_fields_at_every_nesting_depth(
    path: tuple[str | int, ...], key: str, value: Any
) -> None:
    raw = make_valid_questionnaire()
    _set_nested(raw, path, key, value)
    with pytest.raises(ValidationError):
        Questionnaire.model_validate(raw)


def test_mapping_associate_targets_rejects_extra_fields() -> None:
    raw = make_valid_questionnaire()
    assoc = make_valid_associate_question()
    assoc["targets"][0]["answer_key"] = "leak"
    raw["questions"].append(assoc)
    with pytest.raises(ValidationError):
        Questionnaire.model_validate(raw)


@pytest.mark.parametrize(
    ("model", "factory", "path", "key", "value"),
    [
        (Rubric, make_valid_rubric, (), "extra_root", True),
        (Rubric, make_valid_rubric, ("criteria", 0), "extra_criterion", True),
        (Rubric, make_valid_rubric, ("criteria", 0, "attainment_levels"), "EXTRA", "nope"),
        (Attempt, make_valid_attempt, (), "extra_root", True),
        (Attempt, make_valid_attempt, ("responses", 0), "secret_score", 100),
        (Evaluation, make_valid_evaluation, (), "extra_root", True),
        (Evaluation, make_valid_evaluation, ("criterion_results", 0), "unexpected", True),
    ],
)
def test_non_questionnaire_contracts_reject_extra_fields_recursively(
    model: type[BaseModel],
    factory: Any,
    path: tuple[str | int, ...],
    key: str,
    value: Any,
) -> None:
    raw = factory()
    _set_nested(raw, path, key, value)
    with pytest.raises(ValidationError):
        model.model_validate(raw)


@pytest.mark.parametrize(
    ("path", "key", "value"),
    [
        (("timing",), "time_limit_seconds", "900"),
        (("timing",), "time_limit_seconds", 900.0),
        (("timing",), "time_limit_seconds", True),
        (("questions", 1), "multiline", 1),
    ],
)
def test_questionnaire_enforces_strict_scalar_types(
    path: tuple[str | int, ...], key: str, value: Any
) -> None:
    raw = make_valid_questionnaire()
    _set_nested(raw, path, key, value)
    with pytest.raises(ValidationError):
        Questionnaire.model_validate(raw)


@pytest.mark.parametrize("bad_str", ["", "   ", "\n\t"])
def test_non_empty_str_rejects_empty_and_whitespace_only(bad_str: str) -> None:
    raw = make_valid_questionnaire()
    raw["title"] = bad_str
    with pytest.raises(ValidationError):
        Questionnaire.model_validate(raw)


# --- AC-CON-02: Flat Identity, No assessment_version, Required objectives ---


@pytest.mark.parametrize(
    ("model", "factory"),
    [
        (Questionnaire, make_valid_questionnaire),
        (Rubric, make_valid_rubric),
        (Attempt, make_valid_attempt),
        (Evaluation, make_valid_evaluation),
    ],
)
def test_assessment_version_rejected_fail_closed(model: type[BaseModel], factory: Any) -> None:
    raw = factory()
    raw["assessment_version"] = 1
    with pytest.raises(ValidationError):
        model.model_validate(raw)


@pytest.mark.parametrize("bad_objectives", [None, [], "obj-1"])
def test_questionnaire_rejects_invalid_objectives(bad_objectives: Any) -> None:
    raw = make_valid_questionnaire()
    raw["objectives"] = bad_objectives
    with pytest.raises(ValidationError):
        Questionnaire.model_validate(raw)


def test_questionnaire_rejects_missing_objectives() -> None:
    raw = make_valid_questionnaire()
    del raw["objectives"]
    with pytest.raises(ValidationError):
        Questionnaire.model_validate(raw)


# --- AC-CON-05: Fail-Closed schema_version & Non-Mapping JSON ---


@pytest.mark.parametrize("bad_version", [0, 2, "1", 1.0, True, None])
def test_validate_questionnaire_rejects_unsupported_schema_version(bad_version: Any) -> None:
    raw = make_valid_questionnaire()
    raw["schema_version"] = bad_version
    with pytest.raises(UnsupportedSchemaVersionError):
        validate_questionnaire(raw)


def test_validate_questionnaire_rejects_missing_schema_version() -> None:
    raw = make_valid_questionnaire()
    del raw["schema_version"]
    with pytest.raises(UnsupportedSchemaVersionError):
        validate_questionnaire(raw)


@pytest.mark.parametrize("non_mapping", [[], "hello", 123, None])
def test_validate_questionnaire_rejects_non_mapping_json(non_mapping: Any) -> None:
    with pytest.raises(ValidationError):
        validate_questionnaire(non_mapping)


# --- Questionnaire Structural Validators & BVA ---


def test_questionnaire_accepts_chain_at_max_three_questions() -> None:
    raw = make_valid_questionnaire()
    q = Questionnaire.model_validate(raw)
    chained = [item for item in q.questions if item.chain_id == "chain-http"]
    assert len(chained) == 3


def test_questionnaire_rejects_chain_exceeding_three_questions() -> None:
    raw = make_valid_questionnaire()
    raw["questions"][3]["chain_id"] = "chain-http"
    with pytest.raises(ValidationError, match="chain"):
        Questionnaire.model_validate(raw)


def test_questionnaire_rejects_duplicate_question_ids() -> None:
    raw = make_valid_questionnaire()
    raw["questions"][1]["id"] = "q1"
    with pytest.raises(ValidationError, match="unique"):
        Questionnaire.model_validate(raw)


def test_questionnaire_rejects_undeclared_question_objective() -> None:
    raw = make_valid_questionnaire()
    raw["questions"][0]["objectives"] = ["obj-not-declared"]
    with pytest.raises(ValidationError, match="undeclared objectives"):
        Questionnaire.model_validate(raw)


@pytest.mark.parametrize("bad_limit", [None, -1, 0])
def test_timing_policy_timed_rejects_non_positive_or_null_limit(bad_limit: int | None) -> None:
    raw = make_valid_questionnaire()
    raw["timing"] = {"mode": "timed", "time_limit_seconds": bad_limit}
    with pytest.raises(ValidationError):
        Questionnaire.model_validate(raw)


def test_timing_policy_timed_accepts_min_limit_one_second() -> None:
    raw = make_valid_questionnaire()
    raw["timing"] = {"mode": "timed", "time_limit_seconds": 1}
    q = Questionnaire.model_validate(raw)
    assert q.timing.time_limit_seconds == 1


def test_timing_policy_untimed_accepts_null_limit() -> None:
    raw = make_valid_questionnaire()
    raw["timing"] = {"mode": "untimed", "time_limit_seconds": None}
    q = Questionnaire.model_validate(raw)
    assert q.timing.mode == "untimed"


def test_timing_policy_untimed_rejects_non_null_limit() -> None:
    raw = make_valid_questionnaire()
    raw["timing"] = {"mode": "untimed", "time_limit_seconds": 60}
    with pytest.raises(ValidationError):
        Questionnaire.model_validate(raw)


def test_select_question_rejects_fewer_than_two_options() -> None:
    raw = make_valid_questionnaire()
    raw["questions"][0]["options"] = [{"id": "a", "label": "Only one"}]
    with pytest.raises(ValidationError):
        Questionnaire.model_validate(raw)


def test_select_question_rejects_duplicate_option_ids() -> None:
    raw = make_valid_questionnaire()
    raw["questions"][0]["options"][1]["id"] = "a"
    with pytest.raises(ValidationError, match="unique"):
        Questionnaire.model_validate(raw)


def test_mapping_question_rejects_fewer_than_two_items() -> None:
    raw = make_valid_questionnaire()
    raw["questions"][3]["items"] = [{"id": "i1", "label": "Only one"}]
    with pytest.raises(ValidationError):
        Questionnaire.model_validate(raw)


def test_mapping_question_rejects_duplicate_item_ids() -> None:
    raw = make_valid_questionnaire()
    raw["questions"][3]["items"][1]["id"] = "i1"
    with pytest.raises(ValidationError, match="unique"):
        Questionnaire.model_validate(raw)


def test_mapping_question_order_rejects_targets() -> None:
    raw = make_valid_questionnaire()
    raw["questions"][3]["targets"] = [
        {"id": "t1", "label": "A"},
        {"id": "t2", "label": "B"},
    ]
    with pytest.raises(ValidationError, match="order"):
        Questionnaire.model_validate(raw)


def test_mapping_question_associate_accepts_two_targets() -> None:
    raw = make_valid_questionnaire()
    raw["questions"].append(make_valid_associate_question())
    q = Questionnaire.model_validate(raw)
    assert len(q.questions) == 5


@pytest.mark.parametrize(
    "bad_targets",
    [None, [], [{"id": "t1", "label": "Only one"}]],
)
def test_mapping_question_associate_rejects_missing_or_short_targets(bad_targets: Any) -> None:
    raw = make_valid_questionnaire()
    assoc = make_valid_associate_question()
    assoc["targets"] = bad_targets
    raw["questions"].append(assoc)
    with pytest.raises(ValidationError):
        Questionnaire.model_validate(raw)


def test_mapping_question_associate_rejects_duplicate_target_ids() -> None:
    raw = make_valid_questionnaire()
    assoc = make_valid_associate_question()
    assoc["targets"][1]["id"] = "t1"
    raw["questions"].append(assoc)
    with pytest.raises(ValidationError, match="unique"):
        Questionnaire.model_validate(raw)


# --- Rubric & Pair Cross-Validation (CR-01) ---


def test_rubric_rejects_duplicate_criterion_ids() -> None:
    raw = make_valid_rubric()
    raw["criteria"][1]["criterion_id"] = "c1"
    with pytest.raises(ValidationError, match="unique"):
        Rubric.model_validate(raw)


def test_validate_pair_rejects_unknown_question_id() -> None:
    q = Questionnaire.model_validate(make_valid_questionnaire())
    r_raw = make_valid_rubric()
    r_raw["criteria"][0]["question_id"] = "q999"
    with pytest.raises(ValueError, match="question_id"):
        validate_pair(q, Rubric.model_validate(r_raw))


def test_validate_pair_rejects_objective_not_on_target_question() -> None:
    q = Questionnaire.model_validate(make_valid_questionnaire())
    r_raw = make_valid_rubric()
    # q1 only declares obj-etag; obj-cache-control belongs to q2/q3
    r_raw["criteria"][0]["objective_id"] = "obj-cache-control"
    with pytest.raises(ValueError, match="objective_id"):
        validate_pair(q, Rubric.model_validate(r_raw))


def test_validate_pair_rejects_uncovered_question() -> None:
    q = Questionnaire.model_validate(make_valid_questionnaire())
    r_raw = make_valid_rubric()
    r_raw["criteria"] = [c for c in r_raw["criteria"] if c["question_id"] != "q4"]
    with pytest.raises(ValueError, match="q4"):
        validate_pair(q, Rubric.model_validate(r_raw))


def test_audit_fingerprint_is_deterministic_across_key_order() -> None:
    q1 = Questionnaire.model_validate(make_valid_questionnaire())
    reordered = dict(reversed(list(make_valid_questionnaire().items())))
    q2 = Questionnaire.model_validate(reordered)
    fp1 = audit_fingerprint(q1)
    fp2 = audit_fingerprint(q2)
    assert fp1 == fp2
    assert len(fp1) == 64
    assert fp1 == fp1.lower()


# --- AC-TIM-04, CR-02, CR-03: Attempt Terminal States, Triad & Payload Typing ---


@pytest.mark.parametrize(
    ("status", "payload"),
    [("DRAFT", "partial thought"), ("UNANSWERED", None)],
)
def test_completed_attempt_rejects_non_submitted_response(
    status: str, payload: Any
) -> None:
    raw = make_valid_attempt("COMPLETED")
    raw["responses"][1]["response_status"] = status
    raw["responses"][1]["payload"] = payload
    with pytest.raises(ValidationError, match="COMPLETED"):
        Attempt.model_validate(raw)


@pytest.mark.parametrize("terminal_status", ["TIMED_OUT", "CLOSED_EARLY"])
def test_non_completed_terminal_status_allows_all_submitted(terminal_status: str) -> None:
    raw = make_valid_attempt(terminal_status)
    assert Attempt.model_validate(raw).status == terminal_status


@pytest.mark.parametrize("terminal_status", ["TIMED_OUT", "CLOSED_EARLY"])
def test_non_completed_terminal_status_allows_mixed_triad(terminal_status: str) -> None:
    raw = make_valid_attempt(terminal_status)
    raw["responses"][0]["response_status"] = "DRAFT"
    raw["responses"][0]["payload"] = ["a", "b"]
    raw["responses"][1]["response_status"] = "UNANSWERED"
    raw["responses"][1]["payload"] = None
    assert Attempt.model_validate(raw).status == terminal_status


def test_attempt_rejects_duplicate_question_id_responses() -> None:
    raw = make_valid_attempt("COMPLETED")
    raw["responses"][1]["question_id"] = "q1"
    with pytest.raises(ValidationError, match="unique"):
        Attempt.model_validate(raw)


def test_attempt_rejects_timed_out_without_time_limit() -> None:
    raw = make_valid_attempt("TIMED_OUT")
    raw["time_limit_ns"] = None
    with pytest.raises(ValidationError, match="time_limit_ns"):
        Attempt.model_validate(raw)


def test_attempt_response_unanswered_rejects_non_null_payload() -> None:
    raw = make_valid_attempt("TIMED_OUT")
    raw["responses"][0]["response_status"] = "UNANSWERED"
    raw["responses"][0]["payload"] = "should-be-null"
    with pytest.raises(ValidationError, match="UNANSWERED"):
        Attempt.model_validate(raw)


@pytest.mark.parametrize("status", ["SUBMITTED", "DRAFT"])
def test_attempt_response_non_unanswered_rejects_null_payload(status: str) -> None:
    raw = make_valid_attempt("TIMED_OUT")
    raw["responses"][0]["response_status"] = status
    raw["responses"][0]["payload"] = None
    with pytest.raises(ValidationError, match=status):
        Attempt.model_validate(raw)


@pytest.mark.parametrize(
    "valid_payload",
    ["a", "", ["i1", "i2"], {"i1": "t1", "i2": "t2"}],
)
def test_attempt_response_accepts_typed_primitive_payloads(valid_payload: Any) -> None:
    raw = make_valid_attempt("COMPLETED")
    raw["responses"][0]["payload"] = valid_payload
    assert Attempt.model_validate(raw).responses[0].payload == valid_payload


@pytest.mark.parametrize(
    "invalid_payload",
    [float("nan"), 42, True, {"nested": {"bad": 1}}, [1, 2], object()],
)
def test_attempt_response_rejects_untyped_or_non_json_payloads(invalid_payload: Any) -> None:
    raw = make_valid_attempt("COMPLETED")
    raw["responses"][0]["payload"] = invalid_payload
    with pytest.raises(ValidationError):
        Attempt.model_validate(raw)


@pytest.mark.parametrize("field", ["accumulated_active_ns", "wall_clock_duration_ns"])
def test_attempt_duration_fields_accept_zero(field: str) -> None:
    raw = make_valid_attempt("COMPLETED")
    raw[field] = 0
    assert getattr(Attempt.model_validate(raw), field) == 0


@pytest.mark.parametrize("field", ["accumulated_active_ns", "wall_clock_duration_ns"])
def test_attempt_duration_fields_reject_negative(field: str) -> None:
    raw = make_valid_attempt("COMPLETED")
    raw[field] = -1
    with pytest.raises(ValidationError):
        Attempt.model_validate(raw)


@pytest.mark.parametrize("bad_limit_ns", [-1, 0])
def test_attempt_time_limit_ns_rejects_non_positive(bad_limit_ns: int) -> None:
    raw = make_valid_attempt("COMPLETED")
    raw["time_limit_ns"] = bad_limit_ns
    with pytest.raises(ValidationError):
        Attempt.model_validate(raw)


@pytest.mark.parametrize("valid_limit_ns", [1, None])
def test_attempt_time_limit_ns_accepts_valid_non_timed_out_values(
    valid_limit_ns: int | None,
) -> None:
    raw = make_valid_attempt("COMPLETED")
    raw["time_limit_ns"] = valid_limit_ns
    assert Attempt.model_validate(raw).time_limit_ns == valid_limit_ns


# --- AC-CON-07, CR-04, CR-09, CR-10: Evaluation Evidence-First & Canonical Equality ---


def test_evaluation_rejects_duplicate_criterion_ids() -> None:
    raw = make_valid_evaluation()
    raw["criterion_results"][1]["criterion_id"] = "c1"
    with pytest.raises(ValidationError, match="unique"):
        Evaluation.model_validate(raw)


def test_criterion_evaluation_unanswered_accepts_no_evidence_without_misconception() -> None:
    raw = make_valid_evaluation()
    raw["criterion_results"][1] = {
        "criterion_id": "c2",
        "question_id": "q2",
        "objective_id": "obj-cache-control",
        "response_status": "UNANSWERED",
        "attainment": "NO_EVIDENCE",
        "draft_provenance_disclosed": False,
        "failure_mode": None,
        "misconception_hypothesis": None,
        "confidence": None,
        "debrief_probes": [],
    }
    e = Evaluation.model_validate(raw)
    assert e.criterion_results[1].attainment == "NO_EVIDENCE"


def test_criterion_evaluation_unanswered_rejects_non_no_evidence_attainment() -> None:
    raw = make_valid_evaluation()
    raw["criterion_results"][1] = {
        "criterion_id": "c2",
        "question_id": "q2",
        "objective_id": "obj-cache-control",
        "response_status": "UNANSWERED",
        "attainment": "INSUFFICIENT",
        "draft_provenance_disclosed": False,
        "failure_mode": None,
        "misconception_hypothesis": None,
        "confidence": None,
        "debrief_probes": [],
    }
    with pytest.raises(ValidationError, match="NO_EVIDENCE"):
        Evaluation.model_validate(raw)


def test_criterion_evaluation_unanswered_rejects_misconception_hypothesis() -> None:
    raw = make_valid_evaluation()
    raw["criterion_results"][1] = {
        "criterion_id": "c2",
        "question_id": "q2",
        "objective_id": "obj-cache-control",
        "response_status": "UNANSWERED",
        "attainment": "NO_EVIDENCE",
        "draft_provenance_disclosed": False,
        "failure_mode": None,
        "misconception_hypothesis": "Does not know caching",
        "confidence": None,
        "debrief_probes": [],
    }
    with pytest.raises(ValidationError, match="misconception_hypothesis"):
        Evaluation.model_validate(raw)


def test_criterion_evaluation_unanswered_rejects_failure_mode() -> None:
    raw = make_valid_evaluation()
    raw["criterion_results"][1] = {
        "criterion_id": "c2",
        "question_id": "q2",
        "objective_id": "obj-cache-control",
        "response_status": "UNANSWERED",
        "attainment": "NO_EVIDENCE",
        "draft_provenance_disclosed": False,
        "failure_mode": "CONCEPTUAL",
        "misconception_hypothesis": None,
        "confidence": None,
        "debrief_probes": [],
    }
    with pytest.raises(ValidationError, match="failure_mode"):
        Evaluation.model_validate(raw)


def test_criterion_evaluation_unanswered_rejects_draft_provenance_true() -> None:
    raw = make_valid_evaluation()
    raw["criterion_results"][1] = {
        "criterion_id": "c2",
        "question_id": "q2",
        "objective_id": "obj-cache-control",
        "response_status": "UNANSWERED",
        "attainment": "NO_EVIDENCE",
        "draft_provenance_disclosed": True,
        "failure_mode": None,
        "misconception_hypothesis": None,
        "confidence": None,
        "debrief_probes": [],
    }
    with pytest.raises(ValidationError, match="draft_provenance_disclosed"):
        Evaluation.model_validate(raw)


def test_criterion_evaluation_draft_rejects_undisclosed_provenance() -> None:
    raw = make_valid_evaluation()
    raw["criterion_results"][1]["draft_provenance_disclosed"] = False
    with pytest.raises(ValidationError, match="DRAFT"):
        Evaluation.model_validate(raw)


def test_criterion_evaluation_submitted_rejects_draft_provenance_true() -> None:
    raw = make_valid_evaluation()
    raw["criterion_results"][0]["draft_provenance_disclosed"] = True
    with pytest.raises(ValidationError, match="draft_provenance_disclosed"):
        Evaluation.model_validate(raw)


@pytest.mark.parametrize("status", ["SUBMITTED", "DRAFT"])
def test_criterion_evaluation_non_unanswered_rejects_no_evidence(status: str) -> None:
    raw = make_valid_evaluation()
    idx = 0 if status == "SUBMITTED" else 1
    raw["criterion_results"][idx]["attainment"] = "NO_EVIDENCE"
    with pytest.raises(ValidationError, match="NO_EVIDENCE"):
        Evaluation.model_validate(raw)


@pytest.mark.parametrize("valid_confidence", [0.0, 1.0, None])
def test_criterion_evaluation_confidence_accepts_bounds_and_null(
    valid_confidence: float | None,
) -> None:
    raw = make_valid_evaluation()
    raw["criterion_results"][0]["confidence"] = valid_confidence
    assert Evaluation.model_validate(raw).criterion_results[0].confidence == valid_confidence


@pytest.mark.parametrize("invalid_confidence", [-0.01, 1.01])
def test_criterion_evaluation_confidence_rejects_out_of_bounds(invalid_confidence: float) -> None:
    raw = make_valid_evaluation()
    raw["criterion_results"][0]["confidence"] = invalid_confidence
    with pytest.raises(ValidationError):
        Evaluation.model_validate(raw)


def test_canonical_evaluation_equality_normalizes_criterion_order() -> None:
    raw_a = make_valid_evaluation()
    raw_b = copy.deepcopy(raw_a)
    raw_b["criterion_results"] = list(reversed(raw_b["criterion_results"]))

    eval_a = Evaluation.model_validate(raw_a)
    eval_b = Evaluation.model_validate(raw_b)

    assert evaluations_equal(eval_a, eval_b)
    assert canonical_evaluation_digest(eval_a) == canonical_evaluation_digest(eval_b)
    assert len(canonical_evaluation_digest(eval_a)) == 64


def test_canonical_evaluation_equality_detects_conflicting_payload() -> None:
    raw_a = make_valid_evaluation()
    raw_conflict = copy.deepcopy(raw_a)
    raw_conflict["criterion_results"][1]["attainment"] = "INSUFFICIENT"

    eval_a = Evaluation.model_validate(raw_a)
    eval_conflict = Evaluation.model_validate(raw_conflict)

    assert not evaluations_equal(eval_a, eval_conflict)


# --- JSON Schema Export, Closed-Object Parity & Nested Runtime Validation (CR-12, CR-14) ---


def _assert_all_objects_forbid_additional_properties(node: Any, path: str = "$") -> None:
    if isinstance(node, dict):
        mapping = cast(dict[str, Any], node)
        if mapping.get("type") == "object" and "properties" in mapping:
            assert mapping.get("additionalProperties") is False, (
                f"Missing additionalProperties:false at {path}"
            )
        for k, v in mapping.items():
            _assert_all_objects_forbid_additional_properties(v, f"{path}.{k}")
    elif isinstance(node, list):
        items = cast(list[Any], node)
        for idx, item in enumerate(items):
            _assert_all_objects_forbid_additional_properties(item, f"{path}[{idx}]")


def test_committed_json_schemas_match_exported_models_exact_set(tmp_path: Path) -> None:
    exported = export_json_schemas(tmp_path)
    repo_schemas = Path(__file__).resolve().parent.parent / "schemas"
    assert {p.name for p in repo_schemas.glob("*.schema.json")} == {p.name for p in exported}
    for path in exported:
        committed = repo_schemas / path.name
        assert committed.read_text(encoding="utf-8") == path.read_text(encoding="utf-8")


def test_exported_json_schemas_declare_additional_properties_false_recursively(
    tmp_path: Path,
) -> None:
    written = export_json_schemas(tmp_path)
    for path in written:
        schema = json.loads(path.read_text(encoding="utf-8"))
        _assert_all_objects_forbid_additional_properties(schema)


@pytest.mark.parametrize(
    ("filename", "factory", "nested_path"),
    [
        ("questionnaire.schema.json", make_valid_questionnaire, ()),
        ("questionnaire.schema.json", make_valid_questionnaire, ("timing",)),
        ("questionnaire.schema.json", make_valid_questionnaire, ("questions", 0, "options", 0)),
        ("questionnaire.schema.json", make_valid_questionnaire, ("questions", 3, "items", 0)),
        ("rubric.schema.json", make_valid_rubric, ("criteria", 0)),
        ("rubric.schema.json", make_valid_rubric, ("criteria", 0, "attainment_levels")),
        ("attempt.schema.json", make_valid_attempt, ("responses", 0)),
        ("evaluation.schema.json", make_valid_evaluation, ("criterion_results", 0)),
    ],
)
def test_exported_json_schemas_reject_nested_extra_properties_at_runtime(
    tmp_path: Path,
    filename: str,
    factory: Any,
    nested_path: tuple[str | int, ...],
) -> None:
    export_json_schemas(tmp_path)
    schema = json.loads((tmp_path / filename).read_text(encoding="utf-8"))
    valid_payload = factory()
    jsonschema.validate(instance=valid_payload, schema=schema)

    bad_payload = copy.deepcopy(valid_payload)
    _set_nested(bad_payload, nested_path, "undeclared_extra", "fail")
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(instance=bad_payload, schema=schema)
