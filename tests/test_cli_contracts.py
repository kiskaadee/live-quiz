"""Hardened TDD suite for DEF-04 learningctl CLI JSON contracts and .learning-workspace."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, cast

import jsonschema
import pytest
from pydantic import ValidationError

from live_quiz.schemas import (
    ActiveAttemptSummary,
    CliError,
    CliErrorCode,
    CliErrorEnvelope,
    CliSuccessEnvelope,
    ConsolidationResult,
    DebriefCheckpoint,
    InteractionDetail,
    ObservationBatch,
    PausedAttemptSummary,
    StatusPayload,
    UnsupportedSchemaVersionError,
    WorkspaceMarker,
    exit_code_for_error,
    export_cli_json_schemas,
    validate_workspace_marker,
)


def make_valid_workspace_marker() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "workspace_id": "ws-01j9x2",
        "name": "networking-study",
        "created_at": "2026-12-14T21:00:00Z",
    }


def make_valid_status_payload(
    *,
    scope: str = "workspace",
    workspace_id: str | None = "ws-01j9x2",
    include_abandoned: bool = False,
) -> dict[str, Any]:
    return {
        "scope": scope,
        "workspace_id": workspace_id,
        "include_abandoned": include_abandoned,
        "active_attempt": {
            "attempt_id": "att-100",
            "assessment_id": "asmt-010",
            "workspace_id": "ws-01j9x2",
            "accumulated_active_ns": 30_000_000_000,
            "time_limit_ns": 900_000_000_000,
        },
        "paused_attempts": [
            {
                "attempt_id": "att-099",
                "assessment_id": "asmt-009",
                "workspace_id": "ws-01j9x2",
                "accumulated_active_ns": 45_000_000_000,
                "time_limit_ns": None,
            }
        ],
        "interactions": [
            {
                "attempt_id": "att-098",
                "assessment_id": "asmt-008",
                "workspace_id": "ws-01j9x2",
                "disposition": "OPEN",
                "sub_phase": "awaiting_evaluation",
                "deferred_at": None,
                "abandoned_at": None,
            },
            {
                "attempt_id": "att-097",
                "assessment_id": "asmt-007",
                "workspace_id": "ws-01j9x2",
                "disposition": "OPEN",
                "sub_phase": "awaiting_debrief",
                "deferred_at": "2026-12-14T20:00:00Z",
                "abandoned_at": None,
            },
        ],
    }


def make_valid_debrief_checkpoint() -> dict[str, Any]:
    return {
        "attempt_id": "att-097",
        "stage": "REFLECTION",
        "summary": "Learner identified ETag role; still clarifying stale-while-revalidate.",
        "open_probes": ["How does stale-while-revalidate behave after the grace window?"],
        "updated_at": "2026-12-14T20:15:00Z",
    }


def make_valid_consolidation_result(status: str = "CONSOLIDATED") -> dict[str, Any]:
    return {
        "attempt_id": "att-097",
        "assessment_id": "asmt-007",
        "status": status,
        "consolidated_at": "2026-12-14T20:30:00Z",
    }


def make_valid_cli_error(code: str = "NOT_PROVISIONED") -> dict[str, Any]:
    return {
        "code": code,
        "message": "Global LMS database is not provisioned on this host.",
        "details": None,
    }


def make_valid_cli_error_envelope(code: str = "NOT_PROVISIONED") -> dict[str, Any]:
    return {
        "cli_schema_version": 1,
        "ok": False,
        "command": "status",
        "error": make_valid_cli_error(code),
    }


def make_valid_interaction_detail() -> dict[str, Any]:
    return {
        "interaction": {
            "attempt_id": "att-097",
            "assessment_id": "asmt-007",
            "workspace_id": "ws-01j9x2",
            "disposition": "OPEN",
            "sub_phase": "awaiting_debrief",
            "deferred_at": None,
            "abandoned_at": None,
        },
        "checkpoint": make_valid_debrief_checkpoint(),
        "evaluation": {
            "attempt_id": "att-097",
            "assessment_id": "asmt-007",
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
                    "confidence": 0.9,
                    "debrief_probes": [],
                }
            ],
        },
    }


def make_valid_observation_batch() -> dict[str, Any]:
    return {
        "observations": [
            {
                "objective_id": "obj-etag",
                "kind": "PRACTICED",
                "note": "Explained 304 validation clearly during debrief.",
            }
        ]
    }


def _set_nested(doc: dict[str, Any], path: tuple[str | int, ...], key: str, value: Any) -> None:
    target: Any = doc
    for segment in path:
        target = target[segment]
    target[key] = value


# --- WorkspaceMarker & validate_workspace_marker (CR-07, CR-08, CR-12) ---


def test_workspace_marker_accepts_valid_payload() -> None:
    marker = validate_workspace_marker(make_valid_workspace_marker())
    assert marker.schema_version == 1
    assert marker.workspace_id == "ws-01j9x2"


def test_workspace_marker_accepts_minimal_required_fields() -> None:
    marker = validate_workspace_marker({"schema_version": 1, "workspace_id": "ws-min"})
    assert marker.name is None
    assert marker.created_at is None


def test_workspace_marker_rejects_extra_fields() -> None:
    raw = make_valid_workspace_marker()
    raw["git_root"] = "/tmp/repo"
    with pytest.raises(ValidationError):
        WorkspaceMarker.model_validate(raw)


@pytest.mark.parametrize("bad_id", ["", "   "])
def test_workspace_marker_rejects_blank_workspace_id(bad_id: str) -> None:
    raw = make_valid_workspace_marker()
    raw["workspace_id"] = bad_id
    with pytest.raises(ValidationError):
        WorkspaceMarker.model_validate(raw)


@pytest.mark.parametrize("bad_version", [0, 2, "1", True, None])
def test_validate_workspace_marker_rejects_unsupported_schema_version(bad_version: Any) -> None:
    raw = make_valid_workspace_marker()
    raw["schema_version"] = bad_version
    with pytest.raises(UnsupportedSchemaVersionError):
        validate_workspace_marker(raw)


@pytest.mark.parametrize("non_mapping", [[], "ws-1", 42, None])
def test_validate_workspace_marker_rejects_non_mapping_input(non_mapping: Any) -> None:
    with pytest.raises(ValidationError):
        validate_workspace_marker(non_mapping)


@pytest.mark.parametrize("bad_ts", ["not-a-timestamp", "2026-12-14", "2026-99-99T99:99:99Z"])
def test_workspace_marker_rejects_invalid_iso_utc_timestamp(bad_ts: str) -> None:
    raw = make_valid_workspace_marker()
    raw["created_at"] = bad_ts
    with pytest.raises(ValidationError):
        WorkspaceMarker.model_validate(raw)


# --- CLI Envelopes, Error Taxonomy & Exit Codes (CR-02, CR-03, CR-04, CR-12, CR-14, CR-15) ---


def test_cli_success_envelope_accepts_explicit_wire_fields() -> None:
    env = CliSuccessEnvelope.model_validate(
        {"cli_schema_version": 1, "ok": True, "command": "status", "data": {"scope": "all"}}
    )
    assert env.cli_schema_version == 1
    assert env.ok is True


def test_cli_success_envelope_rejects_missing_cli_schema_version() -> None:
    with pytest.raises(ValidationError):
        CliSuccessEnvelope.model_validate({"ok": True, "command": "status", "data": {}})


def test_cli_success_envelope_rejects_missing_ok_flag() -> None:
    with pytest.raises(ValidationError):
        CliSuccessEnvelope.model_validate(
            {"cli_schema_version": 1, "command": "status", "data": {}}
        )


def test_cli_success_envelope_rejects_inverted_ok_flag() -> None:
    with pytest.raises(ValidationError):
        CliSuccessEnvelope.model_validate(
            {"cli_schema_version": 1, "ok": False, "command": "status", "data": {}}
        )


def test_cli_success_envelope_rejects_extra_fields() -> None:
    with pytest.raises(ValidationError):
        CliSuccessEnvelope.model_validate(
            {"cli_schema_version": 1, "ok": True, "command": "status", "data": {}, "extra": 1}
        )


def test_cli_error_envelope_accepts_explicit_wire_fields() -> None:
    env = CliErrorEnvelope.model_validate(make_valid_cli_error_envelope("MIGRATION_REQUIRED"))
    assert env.cli_schema_version == 1
    assert env.ok is False
    assert env.error.code == "MIGRATION_REQUIRED"


def test_cli_error_envelope_rejects_missing_cli_schema_version() -> None:
    raw = make_valid_cli_error_envelope()
    del raw["cli_schema_version"]
    with pytest.raises(ValidationError):
        CliErrorEnvelope.model_validate(raw)


def test_cli_error_envelope_rejects_inverted_ok_flag() -> None:
    raw = make_valid_cli_error_envelope()
    raw["ok"] = True
    with pytest.raises(ValidationError):
        CliErrorEnvelope.model_validate(raw)


def test_cli_error_rejects_unknown_error_code() -> None:
    with pytest.raises(ValidationError):
        CliError.model_validate(make_valid_cli_error("ALREADY_CONSOLIDATED"))


def test_cli_error_rejects_blank_message() -> None:
    raw = make_valid_cli_error()
    raw["message"] = "   "
    with pytest.raises(ValidationError):
        CliError.model_validate(raw)


@pytest.mark.parametrize(
    ("code", "expected_rc"),
    [
        ("VALIDATION_ERROR", 2),
        ("UNSUPPORTED_SCHEMA_VERSION", 3),
        ("UNREGISTERED_WORKSPACE_MARKER", 4),
        ("NOT_FOUND", 5),
        ("ACTIVE_SESSION_EXISTS", 6),
        ("RUBRIC_ACCESS_BLOCKED", 7),
        ("CONFLICT_EVALUATION_MISMATCH", 8),
        ("WORKSPACE_NOT_FOUND", 9),
        ("NOT_PROVISIONED", 10),
        ("MISSING_OR_LOCKED", 11),
        ("CORRUPT", 12),
        ("MIGRATION_REQUIRED", 13),
        ("UNSUPPORTED_SCHEMA", 14),
        ("INVALID_STATE_TRANSITION", 15),
    ],
)
def test_exit_code_for_error_matches_documented_table(
    code: CliErrorCode, expected_rc: int
) -> None:
    rc = exit_code_for_error(code)
    assert type(rc) is int
    assert rc == expected_rc


# --- Attempt Summary BVA (CR-08, CR-11) ---


@pytest.mark.parametrize("model", [ActiveAttemptSummary, PausedAttemptSummary])
def test_attempt_summary_accepts_zero_active_time_and_min_limit(model: Any) -> None:
    summary = model.model_validate(
        {
            "attempt_id": "att-1",
            "assessment_id": "asmt-1",
            "workspace_id": "ws-1",
            "accumulated_active_ns": 0,
            "time_limit_ns": 1,
        }
    )
    assert summary.accumulated_active_ns == 0
    assert summary.time_limit_ns == 1


@pytest.mark.parametrize("model", [ActiveAttemptSummary, PausedAttemptSummary])
def test_attempt_summary_rejects_negative_active_time(model: Any) -> None:
    with pytest.raises(ValidationError):
        model.model_validate(
            {
                "attempt_id": "att-1",
                "assessment_id": "asmt-1",
                "workspace_id": "ws-1",
                "accumulated_active_ns": -1,
                "time_limit_ns": None,
            }
        )


@pytest.mark.parametrize("model", [ActiveAttemptSummary, PausedAttemptSummary])
@pytest.mark.parametrize("bad_limit", [-1, 0])
def test_attempt_summary_rejects_non_positive_time_limit(model: Any, bad_limit: int) -> None:
    with pytest.raises(ValidationError):
        model.model_validate(
            {
                "attempt_id": "att-1",
                "assessment_id": "asmt-1",
                "workspace_id": "ws-1",
                "accumulated_active_ns": 0,
                "time_limit_ns": bad_limit,
            }
        )


@pytest.mark.parametrize("model", [ActiveAttemptSummary, PausedAttemptSummary])
def test_attempt_summary_rejects_expired_accumulated_time(model: Any) -> None:
    with pytest.raises(ValidationError, match="time_limit_ns"):
        model.model_validate(
            {
                "attempt_id": "att-1",
                "assessment_id": "asmt-1",
                "workspace_id": "ws-1",
                "accumulated_active_ns": 100,
                "time_limit_ns": 100,
            }
        )


# --- StatusPayload & InteractionSummary (CR-06, CR-10) ---


def test_status_payload_accepts_workspace_scope() -> None:
    status = StatusPayload.model_validate(make_valid_status_payload())
    assert status.scope == "workspace"
    assert status.workspace_id == "ws-01j9x2"


def test_status_payload_accepts_all_scope_outside_workspace() -> None:
    raw = make_valid_status_payload(scope="all", workspace_id=None)
    status = StatusPayload.model_validate(raw)
    assert status.scope == "all"
    assert status.workspace_id is None


def test_status_payload_rejects_workspace_scope_without_workspace_id() -> None:
    raw = make_valid_status_payload(scope="workspace", workspace_id=None)
    with pytest.raises(ValidationError, match="workspace_id"):
        StatusPayload.model_validate(raw)


def test_status_payload_rejects_all_scope_with_workspace_id() -> None:
    raw = make_valid_status_payload(scope="all", workspace_id="ws-01j9x2")
    with pytest.raises(ValidationError, match="workspace_id"):
        StatusPayload.model_validate(raw)


def test_status_payload_rejects_cross_workspace_paused_attempt_in_workspace_scope() -> None:
    raw = make_valid_status_payload(scope="workspace", workspace_id="ws-01j9x2")
    raw["paused_attempts"][0]["workspace_id"] = "ws-other"
    with pytest.raises(ValidationError, match="workspace_id"):
        StatusPayload.model_validate(raw)


def test_status_payload_rejects_cross_workspace_interaction_in_workspace_scope() -> None:
    raw = make_valid_status_payload(scope="workspace", workspace_id="ws-01j9x2")
    raw["interactions"][0]["workspace_id"] = "ws-other"
    with pytest.raises(ValidationError, match="workspace_id"):
        StatusPayload.model_validate(raw)


def test_status_payload_rejects_overlapping_attempt_id_across_sections() -> None:
    raw = make_valid_status_payload()
    raw["paused_attempts"][0]["attempt_id"] = "att-100"
    with pytest.raises(ValidationError, match="attempt_id"):
        StatusPayload.model_validate(raw)


def test_status_payload_rejects_abandoned_when_include_abandoned_false() -> None:
    raw = make_valid_status_payload(include_abandoned=False)
    raw["interactions"].append(
        {
            "attempt_id": "att-050",
            "assessment_id": "asmt-005",
            "workspace_id": "ws-01j9x2",
            "disposition": "ABANDONED",
            "sub_phase": None,
            "deferred_at": None,
            "abandoned_at": "2026-12-10T10:00:00Z",
        }
    )
    with pytest.raises(ValidationError, match="ABANDONED"):
        StatusPayload.model_validate(raw)


def test_status_payload_accepts_abandoned_when_include_abandoned_true() -> None:
    raw = make_valid_status_payload(include_abandoned=True)
    raw["interactions"].append(
        {
            "attempt_id": "att-050",
            "assessment_id": "asmt-005",
            "workspace_id": "ws-01j9x2",
            "disposition": "ABANDONED",
            "sub_phase": None,
            "deferred_at": None,
            "abandoned_at": "2026-12-10T10:00:00Z",
        }
    )
    status = StatusPayload.model_validate(raw)
    assert status.interactions[-1].disposition == "ABANDONED"


def test_interaction_summary_accepts_valid_consolidated_row() -> None:
    raw = make_valid_status_payload()
    raw["interactions"][0] = {
        "attempt_id": "att-098",
        "assessment_id": "asmt-008",
        "workspace_id": "ws-01j9x2",
        "disposition": "CONSOLIDATED",
        "sub_phase": None,
        "deferred_at": None,
        "abandoned_at": None,
    }
    status = StatusPayload.model_validate(raw)
    assert status.interactions[0].disposition == "CONSOLIDATED"


@pytest.mark.parametrize(
    ("row_overrides", "match_text"),
    [
        ({"disposition": "OPEN", "sub_phase": None, "abandoned_at": None}, "sub_phase"),
        (
            {
                "disposition": "OPEN",
                "sub_phase": "awaiting_debrief",
                "abandoned_at": "2026-12-14T20:00:00Z",
            },
            "abandoned_at",
        ),
        (
            {
                "disposition": "CONSOLIDATED",
                "sub_phase": "awaiting_debrief",
                "deferred_at": None,
                "abandoned_at": None,
            },
            "sub_phase",
        ),
        (
            {
                "disposition": "CONSOLIDATED",
                "sub_phase": None,
                "deferred_at": "2026-12-14T20:00:00Z",
                "abandoned_at": None,
            },
            "deferred_at",
        ),
        (
            {
                "disposition": "CONSOLIDATED",
                "sub_phase": None,
                "deferred_at": None,
                "abandoned_at": "2026-12-14T20:00:00Z",
            },
            "abandoned_at",
        ),
        (
            {
                "disposition": "ABANDONED",
                "sub_phase": "awaiting_evaluation",
                "deferred_at": None,
                "abandoned_at": "2026-12-14T20:00:00Z",
            },
            "sub_phase",
        ),
        (
            {
                "disposition": "ABANDONED",
                "sub_phase": None,
                "deferred_at": "2026-12-14T20:00:00Z",
                "abandoned_at": "2026-12-14T20:00:00Z",
            },
            "deferred_at",
        ),
        (
            {
                "disposition": "ABANDONED",
                "sub_phase": None,
                "deferred_at": None,
                "abandoned_at": None,
            },
            "abandoned_at",
        ),
    ],
)
def test_interaction_summary_rejects_invalid_disposition_combinations(
    row_overrides: dict[str, Any], match_text: str
) -> None:
    raw = make_valid_status_payload(include_abandoned=True)
    raw["interactions"][0].update(row_overrides)
    with pytest.raises(ValidationError, match=match_text):
        StatusPayload.model_validate(raw)


# --- DebriefCheckpoint, ConsolidationResult, InteractionDetail & ObservationBatch (CR-05) ---


def test_debrief_checkpoint_accepts_valid_structured_progress() -> None:
    cp = DebriefCheckpoint.model_validate(make_valid_debrief_checkpoint())
    assert cp.stage == "REFLECTION"


@pytest.mark.parametrize("forbidden_key", ["transcript", "chat_history", "messages"])
def test_debrief_checkpoint_rejects_chat_transcript_fields(forbidden_key: str) -> None:
    raw = make_valid_debrief_checkpoint()
    raw[forbidden_key] = ["user: hi", "tutor: hello"]
    with pytest.raises(ValidationError):
        DebriefCheckpoint.model_validate(raw)


@pytest.mark.parametrize("status", ["CONSOLIDATED", "ALREADY_CONSOLIDATED"])
def test_consolidation_result_accepts_valid_statuses(status: str) -> None:
    res = ConsolidationResult.model_validate(make_valid_consolidation_result(status))
    assert res.status == status


def test_interaction_detail_accepts_valid_debrief_view() -> None:
    detail = InteractionDetail.model_validate(make_valid_interaction_detail())
    assert detail.checkpoint is not None
    assert detail.evaluation is not None


def test_interaction_detail_rejects_mismatched_checkpoint_attempt_id() -> None:
    raw = make_valid_interaction_detail()
    raw["checkpoint"]["attempt_id"] = "att-other"
    with pytest.raises(ValidationError, match="attempt_id"):
        InteractionDetail.model_validate(raw)


def test_interaction_detail_rejects_mismatched_evaluation_attempt_id() -> None:
    raw = make_valid_interaction_detail()
    raw["evaluation"]["attempt_id"] = "att-other"
    with pytest.raises(ValidationError, match="attempt_id"):
        InteractionDetail.model_validate(raw)


def test_interaction_detail_rejects_mismatched_evaluation_assessment_id() -> None:
    raw = make_valid_interaction_detail()
    raw["evaluation"]["assessment_id"] = "asmt-other"
    with pytest.raises(ValidationError, match="assessment_id"):
        InteractionDetail.model_validate(raw)


def test_interaction_detail_rejects_evaluation_when_awaiting_evaluation() -> None:
    raw = make_valid_interaction_detail()
    raw["interaction"]["sub_phase"] = "awaiting_evaluation"
    with pytest.raises(ValidationError, match="awaiting_evaluation"):
        InteractionDetail.model_validate(raw)


def test_interaction_detail_rejects_missing_evaluation_when_awaiting_debrief() -> None:
    raw = make_valid_interaction_detail()
    raw["evaluation"] = None
    with pytest.raises(ValidationError, match="evaluation"):
        InteractionDetail.model_validate(raw)


def test_interaction_detail_rejects_missing_evaluation_when_consolidated() -> None:
    raw = make_valid_interaction_detail()
    raw["interaction"]["disposition"] = "CONSOLIDATED"
    raw["interaction"]["sub_phase"] = None
    raw["evaluation"] = None
    with pytest.raises(ValidationError, match="evaluation"):
        InteractionDetail.model_validate(raw)


def test_observation_batch_accepts_valid_observations() -> None:
    batch = ObservationBatch.model_validate(make_valid_observation_batch())
    assert batch.observations[0].kind == "PRACTICED"


def test_observation_batch_rejects_empty_observations() -> None:
    with pytest.raises(ValidationError):
        ObservationBatch.model_validate({"observations": []})


def test_observation_batch_rejects_invalid_observation_kind() -> None:
    raw = make_valid_observation_batch()
    raw["observations"][0]["kind"] = "MASTERED"
    with pytest.raises(ValidationError):
        ObservationBatch.model_validate(raw)


# --- CLI JSON Schema Export & Nested Closed-Object Parity (CR-01, CR-13) ---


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


def test_committed_cli_json_schemas_match_exported_models_exact_set(tmp_path: Path) -> None:
    exported = export_cli_json_schemas(tmp_path)
    repo_cli_schemas = Path(__file__).resolve().parent.parent / "schemas" / "cli"
    assert {p.name for p in repo_cli_schemas.glob("*.schema.json")} == {p.name for p in exported}
    for path in exported:
        committed = repo_cli_schemas / path.name
        assert committed.read_text(encoding="utf-8") == path.read_text(encoding="utf-8")


def test_exported_cli_json_schemas_declare_additional_properties_false(tmp_path: Path) -> None:
    written = export_cli_json_schemas(tmp_path)
    for path in written:
        schema = json.loads(path.read_text(encoding="utf-8"))
        _assert_all_objects_forbid_additional_properties(schema)


@pytest.mark.parametrize(
    ("filename", "payload", "nested_path"),
    [
        ("workspace-marker.schema.json", make_valid_workspace_marker(), ()),
        ("cli-status.schema.json", make_valid_status_payload(), ()),
        ("cli-status.schema.json", make_valid_status_payload(), ("active_attempt",)),
        ("cli-status.schema.json", make_valid_status_payload(), ("paused_attempts", 0)),
        ("cli-status.schema.json", make_valid_status_payload(), ("interactions", 0)),
        ("debrief-checkpoint.schema.json", make_valid_debrief_checkpoint(), ()),
        ("consolidation-result.schema.json", make_valid_consolidation_result(), ()),
        ("cli-error.schema.json", make_valid_cli_error_envelope(), ()),
        ("cli-error.schema.json", make_valid_cli_error_envelope(), ("error",)),
        ("interaction-detail.schema.json", make_valid_interaction_detail(), ("checkpoint",)),
        ("observations.schema.json", make_valid_observation_batch(), ("observations", 0)),
    ],
)
def test_exported_cli_json_schemas_reject_nested_extra_properties_at_runtime(
    tmp_path: Path,
    filename: str,
    payload: dict[str, Any],
    nested_path: tuple[str | int, ...],
) -> None:
    export_cli_json_schemas(tmp_path)
    schema = json.loads((tmp_path / filename).read_text(encoding="utf-8"))
    jsonschema.validate(instance=payload, schema=schema)

    bad = copy.deepcopy(payload)
    _set_nested(bad, nested_path, "undeclared_extra", True)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(instance=bad, schema=schema)
