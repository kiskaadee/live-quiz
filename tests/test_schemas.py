"""TDD test suite for DEF-01 strict Pydantic v2 contract schemas and JSON Schema export."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, cast

import jsonschema
import pytest
from pydantic import ValidationError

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


# --- Happy Path ---


def test_valid_contracts_parse_and_validate_pair() -> None:
    q = validate_questionnaire(make_valid_questionnaire())
    r = Rubric.model_validate(make_valid_rubric())
    a = Attempt.model_validate(make_valid_attempt("COMPLETED"))
    e = Evaluation.model_validate(make_valid_evaluation())

    validate_pair(q, r)
    assert q.schema_version == 1
    assert len(q.questions) == 4
    assert a.status == "COMPLETED"
    assert e.attempt_id == "att-001"


# --- AC-CON-01: Recursive extra="forbid" & strict=True Negative-Nesting Suite ---


def _set_nested(doc: dict[str, Any], path: tuple[str | int, ...], key: str, value: Any) -> None:
    target: Any = doc
    for segment in path:
        target = target[segment]
    target[key] = value


@pytest.mark.parametrize(
    ("path", "key", "value"),
    [
        ((), "answer_key", "leak"),
        (("timing",), "rubric_criteria", "leak"),
        (("questions", 0), "expected_answer", "a"),
        (("questions", 0, "options", 0), "is_correct", True),
        (("questions", 1), "misconception_signatures", ["x"]),
        (("questions", 2), "test_runner", "pytest"),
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


def test_rubric_attempt_evaluation_reject_extra_fields_recursively() -> None:
    r_raw = make_valid_rubric()
    r_raw["criteria"][0]["attainment_levels"]["EXTRA"] = "nope"
    with pytest.raises(ValidationError):
        Rubric.model_validate(r_raw)

    a_raw = make_valid_attempt()
    a_raw["responses"][0]["secret_score"] = 100
    with pytest.raises(ValidationError):
        Attempt.model_validate(a_raw)

    e_raw = make_valid_evaluation()
    e_raw["criterion_results"][0]["unexpected"] = True
    with pytest.raises(ValidationError):
        Evaluation.model_validate(e_raw)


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


# --- AC-CON-02: Flat Identity, No assessment_version, Required objectives ---


def test_assessment_version_rejected_fail_closed_across_all_contracts() -> None:
    for model, factory in [
        (Questionnaire, make_valid_questionnaire),
        (Rubric, make_valid_rubric),
        (Attempt, make_valid_attempt),
        (Evaluation, make_valid_evaluation),
    ]:
        raw = factory()
        raw["assessment_version"] = 1
        with pytest.raises(ValidationError):
            model.model_validate(raw)


@pytest.mark.parametrize("bad_objectives", [None, [], "obj-1"])
def test_questionnaire_rejects_empty_null_or_non_list_objectives(bad_objectives: Any) -> None:
    raw = make_valid_questionnaire()
    raw["objectives"] = bad_objectives
    with pytest.raises(ValidationError):
        Questionnaire.model_validate(raw)


def test_questionnaire_rejects_missing_objectives() -> None:
    raw = make_valid_questionnaire()
    del raw["objectives"]
    with pytest.raises(ValidationError):
        Questionnaire.model_validate(raw)


# --- AC-CON-05: Fail-Closed schema_version ---


@pytest.mark.parametrize("bad_version", [0, 2, "1", 1.0, True, None])
def test_unsupported_schema_version_fails_closed(bad_version: Any) -> None:
    raw = make_valid_questionnaire()
    raw["schema_version"] = bad_version
    with pytest.raises(UnsupportedSchemaVersionError):
        validate_questionnaire(raw)


def test_missing_schema_version_fails_closed() -> None:
    raw = make_valid_questionnaire()
    del raw["schema_version"]
    with pytest.raises(UnsupportedSchemaVersionError):
        validate_questionnaire(raw)


# --- Chaining, Timing Policy, Pair Cross-Validation & Audit Fingerprint ---


def test_chain_length_limit_max_three_questions() -> None:
    raw = make_valid_questionnaire()
    raw["questions"][3]["chain_id"] = "chain-http"  # 4th question in same chain
    with pytest.raises(ValidationError, match="chain"):
        Questionnaire.model_validate(raw)


def test_timing_policy_enforces_timed_vs_untimed_rules() -> None:
    raw = make_valid_questionnaire()
    raw["timing"] = {"mode": "timed", "time_limit_seconds": 0}
    with pytest.raises(ValidationError):
        Questionnaire.model_validate(raw)

    raw_untimed_bad = make_valid_questionnaire()
    raw_untimed_bad["timing"] = {"mode": "untimed", "time_limit_seconds": 60}
    with pytest.raises(ValidationError):
        Questionnaire.model_validate(raw_untimed_bad)

    raw_untimed_ok = make_valid_questionnaire()
    raw_untimed_ok["timing"] = {"mode": "untimed", "time_limit_seconds": None}
    q = Questionnaire.model_validate(raw_untimed_ok)
    assert q.timing.mode == "untimed"


def test_validate_pair_rejects_unknown_question_or_objective() -> None:
    q = Questionnaire.model_validate(make_valid_questionnaire())
    r_bad_q = make_valid_rubric()
    r_bad_q["criteria"][0]["question_id"] = "q999"
    with pytest.raises(ValueError, match="question_id"):
        validate_pair(q, Rubric.model_validate(r_bad_q))

    r_bad_obj = make_valid_rubric()
    r_bad_obj["criteria"][0]["objective_id"] = "obj-unknown"
    with pytest.raises(ValueError, match="objective_id"):
        validate_pair(q, Rubric.model_validate(r_bad_obj))


def test_audit_fingerprint_is_deterministic_across_key_order() -> None:
    q1 = Questionnaire.model_validate(make_valid_questionnaire())
    reordered = dict(reversed(list(make_valid_questionnaire().items())))
    q2 = Questionnaire.model_validate(reordered)
    fp1 = audit_fingerprint(q1)
    fp2 = audit_fingerprint(q2)
    assert fp1 == fp2
    assert len(fp1) == 64
    assert fp1 == fp1.lower()


# --- AC-TIM-04: Response State Triad & Terminal States ---


def test_completed_attempt_rejects_draft_or_unanswered() -> None:
    raw_draft = make_valid_attempt("COMPLETED")
    raw_draft["responses"][1]["response_status"] = "DRAFT"
    raw_draft["responses"][1]["payload"] = "partial thought"
    with pytest.raises(ValidationError, match="COMPLETED"):
        Attempt.model_validate(raw_draft)

    raw_unanswered = make_valid_attempt("COMPLETED")
    raw_unanswered["responses"][1]["response_status"] = "UNANSWERED"
    raw_unanswered["responses"][1]["payload"] = None
    with pytest.raises(ValidationError, match="COMPLETED"):
        Attempt.model_validate(raw_unanswered)


@pytest.mark.parametrize("terminal_status", ["TIMED_OUT", "CLOSED_EARLY"])
def test_timed_out_and_closed_early_allow_all_submitted_and_mixed_triad(
    terminal_status: str,
) -> None:
    # All SUBMITTED is explicitly allowed (D-1 fix)
    all_sub = make_valid_attempt(terminal_status)
    assert Attempt.model_validate(all_sub).status == terminal_status

    # Mixed DRAFT + UNANSWERED is also allowed
    mixed = make_valid_attempt(terminal_status)
    mixed["responses"][0]["response_status"] = "DRAFT"
    mixed["responses"][0]["payload"] = "a"
    mixed["responses"][1]["response_status"] = "UNANSWERED"
    mixed["responses"][1]["payload"] = None
    assert Attempt.model_validate(mixed).status == terminal_status


def test_response_state_triad_payload_constraints() -> None:
    bad_unanswered = make_valid_attempt("TIMED_OUT")
    bad_unanswered["responses"][0]["response_status"] = "UNANSWERED"
    bad_unanswered["responses"][0]["payload"] = "should-be-null"
    with pytest.raises(ValidationError, match="UNANSWERED"):
        Attempt.model_validate(bad_unanswered)

    bad_draft = make_valid_attempt("TIMED_OUT")
    bad_draft["responses"][0]["response_status"] = "DRAFT"
    bad_draft["responses"][0]["payload"] = None
    with pytest.raises(ValidationError, match="DRAFT"):
        Attempt.model_validate(bad_draft)


# --- AC-CON-07: Evaluation Evidence-First & Canonical Equality Helper ---


def test_evaluation_unanswered_enforces_no_evidence_and_no_misconception() -> None:
    raw = make_valid_evaluation()
    raw["criterion_results"][1] = {
        "criterion_id": "c2",
        "question_id": "q2",
        "objective_id": "obj-cache-control",
        "response_status": "UNANSWERED",
        "attainment": "INSUFFICIENT",
        "draft_provenance_disclosed": False,
        "failure_mode": "OMISSION",
        "misconception_hypothesis": "Does not know caching",
        "confidence": 0.5,
        "debrief_probes": [],
    }
    with pytest.raises(ValidationError, match="UNANSWERED"):
        Evaluation.model_validate(raw)


def test_canonical_evaluation_equality_normalizes_criterion_order_and_detects_conflicts() -> None:
    raw_a = make_valid_evaluation()
    raw_b = copy.deepcopy(raw_a)
    raw_b["criterion_results"] = list(reversed(raw_b["criterion_results"]))

    eval_a = Evaluation.model_validate(raw_a)
    eval_b = Evaluation.model_validate(raw_b)

    assert evaluations_equal(eval_a, eval_b)
    assert canonical_evaluation_digest(eval_a) == canonical_evaluation_digest(eval_b)
    assert len(canonical_evaluation_digest(eval_a)) == 64

    raw_conflict = copy.deepcopy(raw_a)
    raw_conflict["criterion_results"][1]["attainment"] = "INSUFFICIENT"
    eval_conflict = Evaluation.model_validate(raw_conflict)
    assert not evaluations_equal(eval_a, eval_conflict)


# --- JSON Schema Export & Closed-Object Parity ---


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


def test_committed_json_schemas_match_exported_models(tmp_path: Path) -> None:
    exported = export_json_schemas(tmp_path)
    repo_schemas = Path(__file__).resolve().parent.parent / "schemas"
    for path in exported:
        committed = repo_schemas / path.name
        assert committed.exists(), f"Missing committed schema: {committed}"
        assert committed.read_text(encoding="utf-8") == path.read_text(encoding="utf-8")


def test_export_json_schemas_and_closed_object_parity(tmp_path: Path) -> None:
    written = export_json_schemas(tmp_path)
    expected_names = {
        "questionnaire.schema.json",
        "rubric.schema.json",
        "attempt.schema.json",
        "evaluation.schema.json",
    }
    assert {p.name for p in written} == expected_names

    samples = {
        "questionnaire.schema.json": make_valid_questionnaire(),
        "rubric.schema.json": make_valid_rubric(),
        "attempt.schema.json": make_valid_attempt(),
        "evaluation.schema.json": make_valid_evaluation(),
    }
    for filename, payload in samples.items():
        schema = json.loads((tmp_path / filename).read_text(encoding="utf-8"))
        _assert_all_objects_forbid_additional_properties(schema)
        jsonschema.validate(instance=payload, schema=schema)

        bad_payload = copy.deepcopy(payload)
        bad_payload["undeclared_extra"] = "fail"
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(instance=bad_payload, schema=schema)
