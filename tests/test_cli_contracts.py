"""TDD test suite for DEF-04 learningctl CLI JSON contracts and .learning-workspace."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, cast

import jsonschema
import pytest
from pydantic import ValidationError

from live_quiz.schemas.cli_contracts import (
    CLI_SCHEMA_VERSION,
    CliError,
    CliErrorEnvelope,
    CliSuccessEnvelope,
    ConsolidationResult,
    DebriefCheckpoint,
    StatusPayload,
    WorkspaceMarker,
    exit_code_for_error,
    export_cli_json_schemas,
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


# --- WorkspaceMarker (.learning-workspace) ---


def test_workspace_marker_accepts_valid_payload() -> None:
    marker = WorkspaceMarker.model_validate(make_valid_workspace_marker())
    assert marker.schema_version == 1
    assert marker.workspace_id == "ws-01j9x2"


def test_workspace_marker_accepts_minimal_required_fields() -> None:
    marker = WorkspaceMarker.model_validate({"schema_version": 1, "workspace_id": "ws-min"})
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


# --- CLI Envelopes & Error Taxonomy ---


def test_cli_success_envelope_carries_global_schema_version() -> None:
    env = CliSuccessEnvelope(command="status", data={"scope": "all"})
    assert env.cli_schema_version == 1
    assert CLI_SCHEMA_VERSION == 1
    assert env.ok is True


def test_cli_error_envelope_carries_global_schema_version() -> None:
    err = CliError.model_validate(make_valid_cli_error("MIGRATION_REQUIRED"))
    env = CliErrorEnvelope(command="status", error=err)
    assert env.cli_schema_version == 1
    assert env.ok is False
    assert env.error.code == "MIGRATION_REQUIRED"


@pytest.mark.parametrize(
    "code",
    [
        "NOT_PROVISIONED",
        "MISSING_OR_LOCKED",
        "CORRUPT",
        "MIGRATION_REQUIRED",
        "UNSUPPORTED_SCHEMA",
        "UNREGISTERED_WORKSPACE_MARKER",
        "UNSUPPORTED_SCHEMA_VERSION",
        "VALIDATION_ERROR",
        "ACTIVE_SESSION_EXISTS",
        "RUBRIC_ACCESS_BLOCKED",
        "CONFLICT_EVALUATION_MISMATCH",
        "ALREADY_CONSOLIDATED",
        "NOT_FOUND",
    ],
)
def test_exit_code_for_error_returns_nonzero_int(code: str) -> None:
    err = CliError.model_validate(make_valid_cli_error(code))
    rc = exit_code_for_error(err.code)
    assert rc > 0


# --- StatusPayload (AC-SVC-07, AC-PER-02, AC-PER-03) ---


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


def test_interaction_summary_open_requires_sub_phase() -> None:
    raw = make_valid_status_payload()
    raw["interactions"][0]["sub_phase"] = None
    with pytest.raises(ValidationError, match="sub_phase"):
        StatusPayload.model_validate(raw)


def test_interaction_summary_consolidated_rejects_sub_phase() -> None:
    raw = make_valid_status_payload()
    raw["interactions"][0] = {
        "attempt_id": "att-098",
        "assessment_id": "asmt-008",
        "workspace_id": "ws-01j9x2",
        "disposition": "CONSOLIDATED",
        "sub_phase": "awaiting_debrief",
        "deferred_at": None,
        "abandoned_at": None,
    }
    with pytest.raises(ValidationError, match="sub_phase"):
        StatusPayload.model_validate(raw)


def test_interaction_summary_consolidated_rejects_deferred_at() -> None:
    raw = make_valid_status_payload()
    raw["interactions"][0] = {
        "attempt_id": "att-098",
        "assessment_id": "asmt-008",
        "workspace_id": "ws-01j9x2",
        "disposition": "CONSOLIDATED",
        "sub_phase": None,
        "deferred_at": "2026-12-14T20:00:00Z",
        "abandoned_at": None,
    }
    with pytest.raises(ValidationError, match="deferred_at"):
        StatusPayload.model_validate(raw)


def test_interaction_summary_abandoned_requires_abandoned_at() -> None:
    raw = make_valid_status_payload(include_abandoned=True)
    raw["interactions"].append(
        {
            "attempt_id": "att-050",
            "assessment_id": "asmt-005",
            "workspace_id": "ws-01j9x2",
            "disposition": "ABANDONED",
            "sub_phase": None,
            "deferred_at": None,
            "abandoned_at": None,
        }
    )
    with pytest.raises(ValidationError, match="abandoned_at"):
        StatusPayload.model_validate(raw)


# --- DebriefCheckpoint & ConsolidationResult ---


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


# --- CLI JSON Schema Export & Closed-Object Parity ---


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
    ("filename", "payload"),
    [
        ("workspace-marker.schema.json", make_valid_workspace_marker()),
        ("cli-status.schema.json", make_valid_status_payload()),
        ("debrief-checkpoint.schema.json", make_valid_debrief_checkpoint()),
        ("consolidation-result.schema.json", make_valid_consolidation_result()),
        ("cli-error.schema.json", make_valid_cli_error()),
    ],
)
def test_exported_cli_json_schemas_reject_extra_properties_at_runtime(
    tmp_path: Path, filename: str, payload: dict[str, Any]
) -> None:
    export_cli_json_schemas(tmp_path)
    schema = json.loads((tmp_path / filename).read_text(encoding="utf-8"))
    jsonschema.validate(instance=payload, schema=schema)

    bad = copy.deepcopy(payload)
    bad["undeclared_extra"] = True
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(instance=bad, schema=schema)
