"""Tests for CoreService IPC dispatch (workspace, status, catalog, observe, assessment)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import ValidationError

from live_quiz.ipc.errors import IpcDomainError
from live_quiz.ipc.protocol import IpcRequest
from live_quiz.schemas.base import UnsupportedSchemaVersionError
from live_quiz.schemas.cli_contracts import (
    ConsolidationResult,
    DebriefCheckpoint,
    InteractionDetail,
    InteractionSummary,
    StatusPayload,
)
from live_quiz.schemas.contracts import Rubric, audit_fingerprint, validate_questionnaire
from live_quiz.services.core import CoreService
from live_quiz.services.export import ExportService
from live_quiz.services.interaction import InteractionService
from live_quiz.services.mastery import MasteryService
from live_quiz.store.migrations import apply_migrations
from live_quiz.store.schema import configure_connection

FIXED_TIME = "2026-12-25T16:00:00Z"


def _make_request(method: str, params: dict[str, Any] | None = None) -> IpcRequest:
    return IpcRequest(method=method, params=params or {})


def _make_questionnaire(objective_ids: list[str], *, title: str = "HTTP Quiz") -> dict[str, Any]:
    return {
        "schema_version": 1,
        "title": title,
        "objectives": objective_ids,
        "timing": {"mode": "timed", "time_limit_seconds": 600},
        "questions": [
            {
                "id": "q1",
                "type": "select",
                "prompt": "Which status means Not Modified?",
                "objectives": [objective_ids[0]],
                "selection_mode": "single",
                "options": [
                    {"id": "a", "label": "304"},
                    {"id": "b", "label": "200"},
                ],
            }
        ],
    }


def _make_rubric(objective_id: str, *, question_id: str = "q1") -> dict[str, Any]:
    return {
        "schema_version": 1,
        "criteria": [
            {
                "criterion_id": "c1",
                "question_id": question_id,
                "objective_id": objective_id,
                "expected_answer": "a",
                "attainment_levels": {
                    "COMPLETE": "Selects 304.",
                    "PARTIAL": "N/A for single choice.",
                    "INSUFFICIENT": "Selects any other option.",
                },
                "failure_modes": ["CONCEPTUAL"],
                "misconception_signatures": ["Confuses 304 with 200"],
            }
        ],
    }


@pytest.fixture()
def db_conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(tmp_path / "lms.db")
    configure_connection(conn)
    apply_migrations(conn)
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture()
def service(db_conn: sqlite3.Connection) -> CoreService:
    return CoreService(db_conn, clock=lambda: FIXED_TIME)


def _init_workspace(
    service: CoreService,
    root_path: str = "/tmp/ws-alpha",
    name: str | None = "alpha",
) -> dict[str, Any]:
    return service.dispatch(
        _make_request("workspace.init", {"root_path": root_path, "name": name})
    )


def _add_objective(
    service: CoreService,
    *,
    title: str = "Explain HTTP 304",
    evidence: str = "Learner explains conditional GET validation.",
    competency_ids: list[str] | None = None,
) -> dict[str, Any]:
    return service.dispatch(
        _make_request(
            "catalog.add_objective",
            {
                "title": title,
                "evidence": evidence,
                "competency_ids": competency_ids or [],
            },
        )
    )


def _register_assessment(
    service: CoreService,
    workspace_id: str,
    objective_id: str,
    *,
    title: str = "HTTP Quiz",
) -> dict[str, Any]:
    return service.dispatch(
        _make_request(
            "assessment.register",
            {
                "workspace_id": workspace_id,
                "questionnaire": _make_questionnaire([objective_id], title=title),
                "rubric": _make_rubric(objective_id),
            },
        )
    )


def _insert_attempt(
    conn: sqlite3.Connection,
    *,
    attempt_id: str,
    assessment_id: str,
    workspace_id: str,
    status: str,
    accumulated_active_ns: int = 1000,
    time_limit_ns: int | None = 600_000_000_000,
    terminated_at: str | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO attempts (
            attempt_id, assessment_id, workspace_id, schema_version, status,
            accumulated_active_ns, time_limit_ns, wall_clock_duration_ns,
            created_at, updated_at, terminated_at
        ) VALUES (?, ?, ?, 1, ?, ?, ?, 1000, ?, ?, ?)
        """,
        (
            attempt_id,
            assessment_id,
            workspace_id,
            status,
            accumulated_active_ns,
            time_limit_ns,
            FIXED_TIME,
            FIXED_TIME,
            terminated_at,
        ),
    )
    conn.commit()


def _insert_interaction(
    conn: sqlite3.Connection,
    *,
    interaction_id: str,
    attempt_id: str,
    disposition: str,
    deferred_at: str | None = None,
    updated_at: str = FIXED_TIME,
) -> None:
    conn.execute(
        """
        INSERT INTO interactions (
            interaction_id, attempt_id, disposition, deferred_at, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (interaction_id, attempt_id, disposition, deferred_at, FIXED_TIME, updated_at),
    )
    conn.commit()


def _insert_evaluation(
    conn: sqlite3.Connection,
    *,
    evaluation_id: str,
    attempt_id: str,
    assessment_id: str,
) -> None:
    conn.execute(
        """
        INSERT INTO evaluations (
            evaluation_id, attempt_id, assessment_id, evaluation_json, created_at
        ) VALUES (?, ?, ?, ?, ?)
        """,
        (
            evaluation_id,
            attempt_id,
            assessment_id,
            json.dumps({"attempt_id": attempt_id, "assessment_id": assessment_id}),
            FIXED_TIME,
        ),
    )
    conn.commit()


# --- workspace.init ---


def test_workspace_init_creates_new_workspace(service: CoreService) -> None:
    result = service.dispatch(
        _make_request("workspace.init", {"root_path": "/study/networking", "name": None})
    )

    assert result["workspace_id"].startswith("ws-")
    assert result["root_path"] == "/study/networking"
    assert result["name"] == "networking"
    assert result["created_at"] == FIXED_TIME
    assert result["created"] is True


def test_workspace_init_is_idempotent_for_existing_root_path(service: CoreService) -> None:
    first = _init_workspace(service, root_path="/study/python", name="python-study")
    second = _init_workspace(service, root_path="/study/python", name="different-name")

    assert second["workspace_id"] == first["workspace_id"]
    assert second["root_path"] == first["root_path"]
    assert second["name"] == first["name"]
    assert second["created_at"] == first["created_at"]
    assert second["created"] is False


def test_workspace_init_existing_registered_id_returns_idempotently(service: CoreService) -> None:
    first = _init_workspace(service, root_path="/study/rust", name="rust")
    second = service.dispatch(
        _make_request(
            "workspace.init",
            {
                "root_path": "/study/rust",
                "name": "rust",
                "existing_workspace_id": first["workspace_id"],
            },
        )
    )

    assert second["workspace_id"] == first["workspace_id"]
    assert second["created"] is False


def test_workspace_init_unknown_existing_id_raises_unregistered_marker(
    service: CoreService,
) -> None:
    with pytest.raises(IpcDomainError) as exc_info:
        service.dispatch(
            _make_request(
                "workspace.init",
                {
                    "root_path": "/study/unknown",
                    "existing_workspace_id": "ws-does-not-exist",
                },
            )
        )

    assert exc_info.value.code == "UNREGISTERED_WORKSPACE_MARKER"
    assert exc_info.value.exit_code == 4


def test_workspace_init_mismatched_existing_id_root_path_fails_closed(
    service: CoreService,
) -> None:
    first = _init_workspace(service, root_path="/study/original", name="original")

    with pytest.raises(IpcDomainError) as exc_info:
        service.dispatch(
            _make_request(
                "workspace.init",
                {
                    "root_path": "/study/copied",
                    "name": "copied",
                    "existing_workspace_id": first["workspace_id"],
                },
            )
        )

    err = exc_info.value
    assert err.code == "UNREGISTERED_WORKSPACE_MARKER"
    assert err.exit_code == 4
    msg_lower = err.message.lower()
    assert "stale" in msg_lower or "marker" in msg_lower
    assert ".learning-workspace" in err.message
    assert "learningctl init" in err.message
    assert err.details is not None
    assert err.details["workspace_id"] == first["workspace_id"]
    assert err.details["registered_root_path"] == "/study/original"
    assert err.details["current_root_path"] == "/study/copied"
    assert isinstance(err.details["resolution"], str) and err.details["resolution"].strip()


@pytest.mark.parametrize(
    "use_existing_id",
    [True, False],
    ids=["with_existing_id", "without_existing_id"],
)
def test_workspace_init_normalizes_trailing_slash_root_path(
    service: CoreService,
    db_conn: sqlite3.Connection,
    use_existing_id: bool,
) -> None:
    first = _init_workspace(service, root_path="/study/norm", name="norm")
    params: dict[str, Any] = {"root_path": "/study/norm/", "name": "norm-other"}
    if use_existing_id:
        params["existing_workspace_id"] = first["workspace_id"]

    second = service.dispatch(_make_request("workspace.init", params))

    assert second["workspace_id"] == first["workspace_id"]
    assert second["root_path"] == first["root_path"]
    assert second["created"] is False
    assert db_conn.execute("SELECT COUNT(*) FROM workspaces").fetchone()[0] == 1


# --- status ---


def test_status_requires_workspace_id_when_not_all(service: CoreService) -> None:
    with pytest.raises(IpcDomainError) as exc_info:
        service.dispatch(_make_request("status", {"all": False}))

    assert exc_info.value.code == "WORKSPACE_NOT_FOUND"


def test_status_unknown_workspace_id_raises_unregistered_marker(service: CoreService) -> None:
    with pytest.raises(IpcDomainError) as exc_info:
        service.dispatch(_make_request("status", {"workspace_id": "ws-missing"}))

    assert exc_info.value.code == "UNREGISTERED_WORKSPACE_MARKER"


def test_status_all_succeeds_without_workspace_id(service: CoreService) -> None:
    raw = service.dispatch(_make_request("status", {"all": True}))
    payload = StatusPayload.model_validate(raw)

    assert payload.scope == "all"
    assert payload.workspace_id is None
    assert payload.include_abandoned is False
    assert payload.active_attempt is None
    assert payload.paused_attempts == []
    assert payload.interactions == []


def test_status_scopes_paused_and_interactions_while_showing_global_active(
    service: CoreService,
    db_conn: sqlite3.Connection,
) -> None:
    ws_a = _init_workspace(service, root_path="/ws/a", name="a")["workspace_id"]
    ws_b = _init_workspace(service, root_path="/ws/b", name="b")["workspace_id"]
    obj_id = _add_objective(service)["objective_id"]
    asmt_a = _register_assessment(service, ws_a, obj_id)["assessment_id"]
    asmt_b = _register_assessment(service, ws_b, obj_id)["assessment_id"]

    _insert_attempt(
        db_conn,
        attempt_id="att-active-b",
        assessment_id=asmt_b,
        workspace_id=ws_b,
        status="ACTIVE",
    )
    _insert_attempt(
        db_conn,
        attempt_id="att-paused-a",
        assessment_id=asmt_a,
        workspace_id=ws_a,
        status="PAUSED",
    )
    _insert_attempt(
        db_conn,
        attempt_id="att-paused-b",
        assessment_id=asmt_b,
        workspace_id=ws_b,
        status="PAUSED",
    )
    _insert_attempt(
        db_conn,
        attempt_id="att-done-a",
        assessment_id=asmt_a,
        workspace_id=ws_a,
        status="COMPLETED",
        terminated_at=FIXED_TIME,
    )
    _insert_attempt(
        db_conn,
        attempt_id="att-done-b",
        assessment_id=asmt_b,
        workspace_id=ws_b,
        status="COMPLETED",
        terminated_at=FIXED_TIME,
    )
    _insert_interaction(
        db_conn, interaction_id="int-a", attempt_id="att-done-a", disposition="OPEN"
    )
    _insert_interaction(
        db_conn, interaction_id="int-b", attempt_id="att-done-b", disposition="OPEN"
    )

    scoped = StatusPayload.model_validate(
        service.dispatch(_make_request("status", {"workspace_id": ws_a}))
    )
    assert scoped.scope == "workspace"
    assert scoped.workspace_id == ws_a
    assert scoped.active_attempt is not None
    assert scoped.active_attempt.attempt_id == "att-active-b"
    assert [p.attempt_id for p in scoped.paused_attempts] == ["att-paused-a"]
    assert [i.attempt_id for i in scoped.interactions] == ["att-done-a"]

    unscoped = StatusPayload.model_validate(
        service.dispatch(_make_request("status", {"all": True}))
    )
    assert unscoped.active_attempt is not None
    assert unscoped.active_attempt.attempt_id == "att-active-b"
    assert {p.attempt_id for p in unscoped.paused_attempts} == {"att-paused-a", "att-paused-b"}
    assert {i.attempt_id for i in unscoped.interactions} == {"att-done-a", "att-done-b"}


def test_status_derives_open_sub_phases_from_evaluations(
    service: CoreService,
    db_conn: sqlite3.Connection,
) -> None:
    ws_id = _init_workspace(service)["workspace_id"]
    obj_id = _add_objective(service)["objective_id"]
    asmt_id = _register_assessment(service, ws_id, obj_id)["assessment_id"]

    _insert_attempt(
        db_conn,
        attempt_id="att-eval-pending",
        assessment_id=asmt_id,
        workspace_id=ws_id,
        status="COMPLETED",
        terminated_at=FIXED_TIME,
    )
    _insert_attempt(
        db_conn,
        attempt_id="att-debrief-pending",
        assessment_id=asmt_id,
        workspace_id=ws_id,
        status="COMPLETED",
        terminated_at=FIXED_TIME,
    )
    _insert_interaction(
        db_conn,
        interaction_id="int-1",
        attempt_id="att-eval-pending",
        disposition="OPEN",
    )
    _insert_interaction(
        db_conn,
        interaction_id="int-2",
        attempt_id="att-debrief-pending",
        disposition="OPEN",
    )
    _insert_evaluation(
        db_conn,
        evaluation_id="eval-2",
        attempt_id="att-debrief-pending",
        assessment_id=asmt_id,
    )

    payload = StatusPayload.model_validate(
        service.dispatch(_make_request("status", {"workspace_id": ws_id}))
    )
    by_attempt = {item.attempt_id: item.sub_phase for item in payload.interactions}
    assert by_attempt == {
        "att-eval-pending": "awaiting_evaluation",
        "att-debrief-pending": "awaiting_debrief",
    }


def test_status_hides_abandoned_unless_include_abandoned_true(
    service: CoreService,
    db_conn: sqlite3.Connection,
) -> None:
    ws_id = _init_workspace(service)["workspace_id"]
    obj_id = _add_objective(service)["objective_id"]
    asmt_id = _register_assessment(service, ws_id, obj_id)["assessment_id"]
    abandoned_time = "2026-12-25T17:30:00Z"

    _insert_attempt(
        db_conn,
        attempt_id="att-abandoned",
        assessment_id=asmt_id,
        workspace_id=ws_id,
        status="COMPLETED",
        terminated_at=FIXED_TIME,
    )
    _insert_interaction(
        db_conn,
        interaction_id="int-abandoned",
        attempt_id="att-abandoned",
        disposition="ABANDONED",
        updated_at=abandoned_time,
    )

    hidden = StatusPayload.model_validate(
        service.dispatch(_make_request("status", {"workspace_id": ws_id}))
    )
    assert hidden.interactions == []

    shown = StatusPayload.model_validate(
        service.dispatch(
            _make_request("status", {"workspace_id": ws_id, "include_abandoned": True})
        )
    )
    assert len(shown.interactions) == 1
    assert shown.interactions[0].disposition == "ABANDONED"
    assert shown.interactions[0].abandoned_at == abandoned_time


# --- catalog.* ---


def test_catalog_add_competency_and_objective_with_link(service: CoreService) -> None:
    comp = service.dispatch(
        _make_request(
            "catalog.add_competency",
            {"title": "HTTP Semantics", "description": "Caching and validation"},
        )
    )
    assert comp["competency_id"].startswith("comp-")
    assert comp["title"] == "HTTP Semantics"
    assert comp["description"] == "Caching and validation"
    assert comp["created_at"] == FIXED_TIME

    obj = _add_objective(
        service,
        title="Use ETag headers",
        evidence="Correctly applies If-None-Match.",
        competency_ids=[comp["competency_id"]],
    )
    assert obj["objective_id"].startswith("obj-")
    assert obj["title"] == "Use ETag headers"
    assert obj["evidence"] == "Correctly applies If-None-Match."
    assert obj["competency_ids"] == [comp["competency_id"]]
    assert obj["created_at"] == FIXED_TIME


@pytest.mark.parametrize(
    "params",
    [
        {"title": "Omitted Description"},
        {"title": "Empty Description", "description": ""},
    ],
    ids=["omitted", "empty_string"],
)
def test_catalog_add_competency_allows_omitted_or_empty_description(
    service: CoreService,
    params: dict[str, Any],
) -> None:
    comp = service.dispatch(_make_request("catalog.add_competency", params))

    assert comp["competency_id"].startswith("comp-")
    assert comp["title"] == params["title"]
    assert comp["description"] == ""
    assert comp["created_at"] == FIXED_TIME

    search_result = service.dispatch(
        _make_request("catalog.search", {"query": params["title"]})
    )
    assert len(search_result["competencies"]) == 1
    stored = search_result["competencies"][0]
    assert stored["competency_id"] == comp["competency_id"]
    assert stored["title"] == params["title"]
    assert stored["description"] == ""


def test_catalog_add_objective_missing_competency_rolls_back(
    service: CoreService,
    db_conn: sqlite3.Connection,
) -> None:
    with pytest.raises(IpcDomainError) as exc_info:
        _add_objective(service, competency_ids=["comp-missing"])

    assert exc_info.value.code == "NOT_FOUND"
    obj_count = db_conn.execute("SELECT COUNT(*) FROM objectives").fetchone()[0]
    link_count = db_conn.execute("SELECT COUNT(*) FROM competency_objectives").fetchone()[0]
    assert obj_count == 0
    assert link_count == 0


def test_catalog_search_filters_case_insensitively(service: CoreService) -> None:
    comp = service.dispatch(
        _make_request(
            "catalog.add_competency",
            {"title": "HTTP Caching", "description": "Conditional requests"},
        )
    )
    service.dispatch(
        _make_request(
            "catalog.add_competency",
            {"title": "SQLite Indexing", "description": "Partial unique indexes"},
        )
    )
    _add_objective(
        service,
        title="Explain ETag",
        evidence="Describes HTTP validator tokens.",
        competency_ids=[comp["competency_id"]],
    )
    _add_objective(
        service,
        title="Write WAL pragmas",
        evidence="Configures SQLite durability.",
    )

    result = service.dispatch(_make_request("catalog.search", {"query": "http"}))

    assert [c["title"] for c in result["competencies"]] == ["HTTP Caching"]
    assert [o["title"] for o in result["objectives"]] == ["Explain ETag"]
    assert result["objectives"][0]["competency_ids"] == [comp["competency_id"]]


@pytest.mark.parametrize(
    ("query", "expected_comp_title", "expected_obj_title"),
    [
        ("%", "100% Coverage", "Reach 95% pass rate"),
        ("_", "snake_case naming", "Format user_id"),
        ("\\", r"Windows C:\path", r"Escape \n literals"),
    ],
    ids=["percent", "underscore", "backslash"],
)
def test_catalog_search_escapes_sql_like_wildcards(
    service: CoreService,
    query: str,
    expected_comp_title: str,
    expected_obj_title: str,
) -> None:
    service.dispatch(
        _make_request(
            "catalog.add_competency",
            {"title": "100% Coverage", "description": "Literal percent"},
        )
    )
    service.dispatch(
        _make_request(
            "catalog.add_competency",
            {"title": "snake_case naming", "description": "Literal underscore"},
        )
    )
    service.dispatch(
        _make_request(
            "catalog.add_competency",
            {"title": r"Windows C:\path", "description": "Literal backslash"},
        )
    )
    service.dispatch(
        _make_request(
            "catalog.add_competency",
            {"title": "Plain Topic", "description": "No special characters"},
        )
    )
    _add_objective(service, title="Reach 95% pass rate", evidence="Percent metric")
    _add_objective(service, title="Format user_id", evidence="Underscore identifier")
    _add_objective(service, title=r"Escape \n literals", evidence="Backslash escape")
    _add_objective(service, title="Plain Objective", evidence="No special characters")

    result = service.dispatch(_make_request("catalog.search", {"query": query}))

    assert [c["title"] for c in result["competencies"]] == [expected_comp_title]
    assert [o["title"] for o in result["objectives"]] == [expected_obj_title]


# --- observe ---


def test_observe_records_contextual_observation(service: CoreService) -> None:
    ws_id = _init_workspace(service)["workspace_id"]
    obj_id = _add_objective(service)["objective_id"]

    result = service.dispatch(
        _make_request(
            "observe",
            {
                "workspace_id": ws_id,
                "objective_id": obj_id,
                "kind": "EXPLORED",
                "note": "Discussed during HTTP reading.",
            },
        )
    )

    assert result["observation_id"].startswith("obs-")
    assert result["workspace_id"] == ws_id
    assert result["objective_id"] == obj_id
    assert result["kind"] == "EXPLORED"
    assert result["note"] == "Discussed during HTTP reading."
    assert result["created_at"] == FIXED_TIME


def test_observe_unknown_workspace_raises_unregistered_marker(service: CoreService) -> None:
    obj_id = _add_objective(service)["objective_id"]
    with pytest.raises(IpcDomainError) as exc_info:
        service.dispatch(
            _make_request(
                "observe",
                {"workspace_id": "ws-missing", "objective_id": obj_id, "kind": "INTRODUCED"},
            )
        )

    assert exc_info.value.code == "UNREGISTERED_WORKSPACE_MARKER"


def test_observe_unknown_objective_raises_not_found(service: CoreService) -> None:
    ws_id = _init_workspace(service)["workspace_id"]
    with pytest.raises(IpcDomainError) as exc_info:
        service.dispatch(
            _make_request(
                "observe",
                {"workspace_id": ws_id, "objective_id": "obj-missing", "kind": "PRACTICED"},
            )
        )

    assert exc_info.value.code == "NOT_FOUND"


# --- assessment.register / assessment.list ---


def test_assessment_register_commits_atomically(service: CoreService) -> None:
    ws_id = _init_workspace(service)["workspace_id"]
    obj_id = _add_objective(service)["objective_id"]
    raw_q = _make_questionnaire([obj_id])
    raw_r = _make_rubric(obj_id)

    result = service.dispatch(
        _make_request(
            "assessment.register",
            {"workspace_id": ws_id, "questionnaire": raw_q, "rubric": raw_r},
        )
    )

    expected_fp = audit_fingerprint(validate_questionnaire(raw_q))
    assert result["assessment_id"].startswith("asmt-")
    assert result["workspace_id"] == ws_id
    assert result["schema_version"] == 1
    assert result["status"] == "AVAILABLE"
    assert result["audit_fingerprint"] == expected_fp
    assert result["objective_ids"] == [obj_id]
    assert result["created_at"] == FIXED_TIME


def test_assessment_register_missing_objective_rolls_back_zero_rows(
    service: CoreService,
    db_conn: sqlite3.Connection,
) -> None:
    ws_id = _init_workspace(service)["workspace_id"]
    existing_obj = _add_objective(service)["objective_id"]
    raw_q = _make_questionnaire([existing_obj, "obj-missing"])
    raw_r = _make_rubric(existing_obj)

    with pytest.raises(IpcDomainError) as exc_info:
        service.dispatch(
            _make_request(
                "assessment.register",
                {"workspace_id": ws_id, "questionnaire": raw_q, "rubric": raw_r},
            )
        )

    assert exc_info.value.code == "NOT_FOUND"
    assert db_conn.execute("SELECT COUNT(*) FROM assessments").fetchone()[0] == 0
    assert db_conn.execute("SELECT COUNT(*) FROM assessment_objectives").fetchone()[0] == 0


def test_assessment_register_unsupported_schema_version(service: CoreService) -> None:
    ws_id = _init_workspace(service)["workspace_id"]
    obj_id = _add_objective(service)["objective_id"]
    bad_q = _make_questionnaire([obj_id])
    bad_q["schema_version"] = 99

    with pytest.raises(IpcDomainError) as exc_info:
        service.dispatch(
            _make_request(
                "assessment.register",
                {
                    "workspace_id": ws_id,
                    "questionnaire": bad_q,
                    "rubric": _make_rubric(obj_id),
                },
            )
        )

    assert exc_info.value.code == "UNSUPPORTED_SCHEMA_VERSION"


def test_assessment_register_pair_mismatch_raises_validation_error(service: CoreService) -> None:
    ws_id = _init_workspace(service)["workspace_id"]
    obj_id = _add_objective(service)["objective_id"]
    raw_q = _make_questionnaire([obj_id])
    bad_r = _make_rubric(obj_id, question_id="q-does-not-exist")

    with pytest.raises(IpcDomainError) as exc_info:
        service.dispatch(
            _make_request(
                "assessment.register",
                {"workspace_id": ws_id, "questionnaire": raw_q, "rubric": bad_r},
            )
        )

    assert exc_info.value.code == "VALIDATION_ERROR"


def test_validate_rubric_accepts_valid_rubric() -> None:
    from live_quiz.schemas import validate_rubric

    raw = _make_rubric("obj-1")
    rubric = validate_rubric(raw)

    assert isinstance(rubric, Rubric)
    assert rubric.schema_version == 1
    assert rubric.criteria[0].criterion_id == "c1"


@pytest.mark.parametrize("bad_version", [99, "1", True, None])
def test_validate_rubric_rejects_unsupported_schema_version(bad_version: Any) -> None:
    from live_quiz.schemas import validate_rubric

    raw = _make_rubric("obj-1")
    raw["schema_version"] = bad_version

    with pytest.raises(UnsupportedSchemaVersionError, match="UNSUPPORTED_SCHEMA_VERSION"):
        validate_rubric(raw)


@pytest.mark.parametrize(
    "bad_rubric",
    [
        {**_make_rubric("obj-1"), "criteria": []},
        {**_make_rubric("obj-1"), "unexpected": "nope"},
        "not-a-mapping",
    ],
    ids=["empty_criteria", "extra_field", "non_mapping"],
)
def test_validate_rubric_rejects_invalid_fields_and_non_mapping(bad_rubric: Any) -> None:
    from live_quiz.schemas import validate_rubric

    with pytest.raises(ValidationError):
        validate_rubric(bad_rubric)


@pytest.mark.parametrize("bad_version", [99, "1", True, None])
def test_assessment_register_rubric_unsupported_schema_version(
    service: CoreService,
    bad_version: Any,
) -> None:
    ws_id = _init_workspace(service)["workspace_id"]
    obj_id = _add_objective(service)["objective_id"]
    bad_r = _make_rubric(obj_id)
    bad_r["schema_version"] = bad_version

    with pytest.raises(IpcDomainError) as exc_info:
        service.dispatch(
            _make_request(
                "assessment.register",
                {
                    "workspace_id": ws_id,
                    "questionnaire": _make_questionnaire([obj_id]),
                    "rubric": bad_r,
                },
            )
        )

    assert exc_info.value.code == "UNSUPPORTED_SCHEMA_VERSION"


def test_assessment_register_invalid_rubric_raises_validation_error(
    service: CoreService,
) -> None:
    ws_id = _init_workspace(service)["workspace_id"]
    obj_id = _add_objective(service)["objective_id"]
    bad_r = _make_rubric(obj_id)
    bad_r["criteria"] = []

    with pytest.raises(IpcDomainError) as exc_info:
        service.dispatch(
            _make_request(
                "assessment.register",
                {
                    "workspace_id": ws_id,
                    "questionnaire": _make_questionnaire([obj_id]),
                    "rubric": bad_r,
                },
            )
        )

    assert exc_info.value.code == "VALIDATION_ERROR"


def test_assessment_register_unknown_workspace_raises_unregistered_marker(
    service: CoreService,
) -> None:
    obj_id = _add_objective(service)["objective_id"]
    with pytest.raises(IpcDomainError) as exc_info:
        service.dispatch(
            _make_request(
                "assessment.register",
                {
                    "workspace_id": "ws-missing",
                    "questionnaire": _make_questionnaire([obj_id]),
                    "rubric": _make_rubric(obj_id),
                },
            )
        )

    assert exc_info.value.code == "UNREGISTERED_WORKSPACE_MARKER"


def test_assessment_list_scopes_by_workspace_and_all(service: CoreService) -> None:
    ws_a = _init_workspace(service, root_path="/ws/a", name="a")["workspace_id"]
    ws_b = _init_workspace(service, root_path="/ws/b", name="b")["workspace_id"]
    obj_id = _add_objective(service)["objective_id"]
    asmt_a = _register_assessment(service, ws_a, obj_id, title="Quiz A")
    asmt_b = _register_assessment(service, ws_b, obj_id, title="Quiz B")

    scoped = service.dispatch(_make_request("assessment.list", {"workspace_id": ws_a}))
    assert [a["assessment_id"] for a in scoped["assessments"]] == [asmt_a["assessment_id"]]
    assert scoped["assessments"][0]["status"] == "AVAILABLE"
    assert scoped["assessments"][0]["objective_ids"] == [obj_id]

    all_res = service.dispatch(_make_request("assessment.list", {"all": True}))
    assert {a["assessment_id"] for a in all_res["assessments"]} == {
        asmt_a["assessment_id"],
        asmt_b["assessment_id"],
    }


class _FakeMonoClock:
    """Deterministic monotonic nanosecond clock for session timing tests."""

    def __init__(self, initial_ns: int = 1_000_000_000) -> None:
        self.now_ns = initial_ns

    def __call__(self) -> int:
        return self.now_ns

    def advance_seconds(self, seconds: int) -> None:
        self.now_ns += seconds * 1_000_000_000


def _make_evaluation(
    *,
    attempt_id: str,
    assessment_id: str,
    objective_id: str,
    debrief_probe: str = "Ask learner which status means Not Modified.",
) -> dict[str, Any]:
    return {
        "attempt_id": attempt_id,
        "assessment_id": assessment_id,
        "schema_version": 1,
        "criterion_results": [
            {
                "criterion_id": "c1",
                "question_id": "q1",
                "objective_id": objective_id,
                "response_status": "UNANSWERED",
                "attainment": "NO_EVIDENCE",
                "draft_provenance_disclosed": False,
                "failure_mode": None,
                "misconception_hypothesis": None,
                "confidence": None,
                "debrief_probes": [debrief_probe],
            }
        ],
    }


def _setup_registered_assessment(
    service: CoreService,
) -> tuple[str, str, str]:
    ws_id = _init_workspace(service)["workspace_id"]
    obj_id = _add_objective(service)["objective_id"]
    asmt_id = _register_assessment(service, ws_id, obj_id)["assessment_id"]
    return ws_id, obj_id, asmt_id


# --- session.* / evaluate.* IPC wiring & AC-TIM-02 ---


def test_core_service_default_constructor_works_for_session_start(
    db_conn: sqlite3.Connection,
) -> None:
    svc = CoreService(db_conn)
    ws_id, _, asmt_id = _setup_registered_assessment(svc)

    started = svc.dispatch(
        _make_request("session.start", {"workspace_id": ws_id, "assessment_id": asmt_id})
    )

    assert started["attempt_id"].startswith("att-")
    assert started["status"] == "ACTIVE"
    assert started["launch_url"].startswith("http://127.0.0.1:0/session/bootstrap?token=")


def test_core_service_forwards_http_and_timing_kwargs(
    db_conn: sqlite3.Connection,
) -> None:
    mono = _FakeMonoClock()
    svc = CoreService(
        db_conn,
        clock=lambda: FIXED_TIME,
        http_host="::1",
        http_port=8765,
        monotonic_clock=mono,
    )
    ws_id, _, asmt_id = _setup_registered_assessment(svc)

    started = svc.dispatch(
        _make_request("session.start", {"workspace_id": ws_id, "assessment_id": asmt_id})
    )
    assert started["launch_url"].startswith("http://[::1]:8765/session/bootstrap?token=")

    mono.advance_seconds(12)
    paused = svc.dispatch(_make_request("session.pause", {"attempt_id": started["attempt_id"]}))
    assert paused["status"] == "PAUSED"
    assert paused["accumulated_active_ns"] == 12_000_000_000


def test_session_lifecycle_ipc_start_pause_resume_close_early(
    db_conn: sqlite3.Connection,
) -> None:
    mono = _FakeMonoClock()
    svc = CoreService(
        db_conn,
        clock=lambda: FIXED_TIME,
        http_host="127.0.0.1",
        http_port=9123,
        monotonic_clock=mono,
    )
    ws_id, _, asmt_id = _setup_registered_assessment(svc)

    started = svc.dispatch(
        _make_request("session.start", {"workspace_id": ws_id, "assessment_id": asmt_id})
    )
    attempt_id = started["attempt_id"]
    assert started["status"] == "ACTIVE"
    assert started["launch_url"].startswith("http://127.0.0.1:9123/session/bootstrap?token=")

    mono.advance_seconds(10)
    paused = svc.dispatch(_make_request("session.pause", {"attempt_id": attempt_id}))
    assert paused["attempt_id"] == attempt_id
    assert paused["status"] == "PAUSED"
    assert paused["accumulated_active_ns"] == 10_000_000_000

    resumed = svc.dispatch(_make_request("session.resume", {"attempt_id": attempt_id}))
    assert resumed["attempt_id"] == attempt_id
    assert resumed["status"] == "ACTIVE"
    assert resumed["accumulated_active_ns"] == 10_000_000_000
    assert resumed["launch_url"].startswith("http://127.0.0.1:9123/session/bootstrap?token=")
    assert resumed["launch_url"] != started["launch_url"]

    mono.advance_seconds(5)
    closed = svc.dispatch(_make_request("session.close_early", {"attempt_id": attempt_id}))
    assert closed["attempt_id"] == attempt_id
    assert closed["status"] == "CLOSED_EARLY"
    assert closed["accumulated_active_ns"] == 15_000_000_000
    assert closed["terminated_at"] == FIXED_TIME


@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("session.start", {"workspace_id": "ws-1"}),
        ("session.start", {"assessment_id": "asmt-1"}),
        ("session.pause", {}),
        ("session.resume", {}),
        ("session.close_early", {}),
        ("evaluate.fetch", {}),
        ("evaluate.submit", {"attempt_id": "att-1"}),
        ("evaluate.submit", {"evaluation": {"schema_version": 1}}),
    ],
    ids=[
        "start_missing_assessment",
        "start_missing_workspace",
        "pause_missing_attempt",
        "resume_missing_attempt",
        "close_early_missing_attempt",
        "eval_fetch_missing_attempt",
        "eval_submit_missing_evaluation",
        "eval_submit_missing_attempt",
    ],
)
def test_session_and_evaluate_ipc_validate_required_params(
    service: CoreService,
    method: str,
    params: dict[str, Any],
) -> None:
    with pytest.raises(IpcDomainError) as exc_info:
        service.dispatch(_make_request(method, params))

    assert exc_info.value.code == "VALIDATION_ERROR"
    assert "unknown ipc method" not in exc_info.value.message.lower()


def test_evaluate_fetch_and_submit_ipc_gating_idempotency_and_conflict(
    db_conn: sqlite3.Connection,
) -> None:
    mono = _FakeMonoClock()
    svc = CoreService(db_conn, clock=lambda: FIXED_TIME, monotonic_clock=mono)
    ws_id, obj_id, asmt_id = _setup_registered_assessment(svc)

    started = svc.dispatch(
        _make_request("session.start", {"workspace_id": ws_id, "assessment_id": asmt_id})
    )
    attempt_id = started["attempt_id"]

    # Blocked while ACTIVE
    with pytest.raises(IpcDomainError) as active_exc:
        svc.dispatch(_make_request("evaluate.fetch", {"attempt_id": attempt_id}))
    assert active_exc.value.code == "RUBRIC_ACCESS_BLOCKED"
    assert active_exc.value.exit_code == 7

    # Blocked while PAUSED
    svc.dispatch(_make_request("session.pause", {"attempt_id": attempt_id}))
    with pytest.raises(IpcDomainError) as paused_exc:
        svc.dispatch(_make_request("evaluate.fetch", {"attempt_id": attempt_id}))
    assert paused_exc.value.code == "RUBRIC_ACCESS_BLOCKED"
    assert paused_exc.value.exit_code == 7

    # Unblocked once CLOSED_EARLY
    svc.dispatch(_make_request("session.close_early", {"attempt_id": attempt_id}))
    fetched = svc.dispatch(_make_request("evaluate.fetch", {"attempt_id": attempt_id}))
    assert fetched["attempt"]["attempt_id"] == attempt_id
    assert fetched["attempt"]["status"] == "CLOSED_EARLY"
    assert fetched["rubric"]["criteria"][0]["criterion_id"] == "c1"

    # First submit persists with idempotent=False
    evaluation = _make_evaluation(
        attempt_id=attempt_id,
        assessment_id=asmt_id,
        objective_id=obj_id,
    )
    first = svc.dispatch(
        _make_request(
            "evaluate.submit",
            {"attempt_id": attempt_id, "evaluation": evaluation},
        )
    )
    assert first["evaluation_id"].startswith("eval-")
    assert first["attempt_id"] == attempt_id
    assert first["assessment_id"] == asmt_id
    assert first["idempotent"] is False

    # Identical retry returns idempotent=True
    retry = svc.dispatch(
        _make_request(
            "evaluate.submit",
            {"attempt_id": attempt_id, "evaluation": evaluation},
        )
    )
    assert retry["evaluation_id"] == first["evaluation_id"]
    assert retry["idempotent"] is True

    # Differing retry fails with CONFLICT_EVALUATION_MISMATCH (exit code 8)
    mismatch = _make_evaluation(
        attempt_id=attempt_id,
        assessment_id=asmt_id,
        objective_id=obj_id,
        debrief_probe="Conflicting debrief probe.",
    )
    with pytest.raises(IpcDomainError) as conflict_exc:
        svc.dispatch(
            _make_request(
                "evaluate.submit",
                {"attempt_id": attempt_id, "evaluation": mismatch},
            )
        )
    assert conflict_exc.value.code == "CONFLICT_EVALUATION_MISMATCH"
    assert conflict_exc.value.exit_code == 8


def test_status_admits_deadline_lazily_and_unblocks_evaluate_fetch(
    db_conn: sqlite3.Connection,
) -> None:
    """AC-TIM-02: status dispatch admits expired ACTIVE attempt before reading state."""
    mono = _FakeMonoClock()
    svc = CoreService(db_conn, clock=lambda: FIXED_TIME, monotonic_clock=mono)
    ws_id, _, asmt_id = _setup_registered_assessment(svc)

    started = svc.dispatch(
        _make_request("session.start", {"workspace_id": ws_id, "assessment_id": asmt_id})
    )
    attempt_id = started["attempt_id"]

    # Exceed the 600-second timed limit on the monotonic clock.
    mono.advance_seconds(600)

    payload = StatusPayload.model_validate(
        svc.dispatch(_make_request("status", {"workspace_id": ws_id}))
    )
    assert payload.active_attempt is None
    assert payload.paused_attempts == []
    assert len(payload.interactions) == 1
    assert payload.interactions[0].attempt_id == attempt_id
    assert payload.interactions[0].disposition == "OPEN"
    assert payload.interactions[0].sub_phase == "awaiting_evaluation"

    row = db_conn.execute(
        "SELECT status, accumulated_active_ns FROM attempts WHERE attempt_id = ?",
        (attempt_id,),
    ).fetchone()
    assert row is not None
    assert row[0] == "TIMED_OUT"
    assert row[1] == 600_000_000_000

    # Lazy timeout also unblocks rubric retrieval for evaluation.
    fetched = svc.dispatch(_make_request("evaluate.fetch", {"attempt_id": attempt_id}))
    assert fetched["attempt"]["attempt_id"] == attempt_id
    assert fetched["attempt"]["status"] == "TIMED_OUT"


# --- unknown method ---


def test_dispatch_unknown_method_raises_validation_error(service: CoreService) -> None:
    with pytest.raises(IpcDomainError) as exc_info:
        service.dispatch(_make_request("unknown.method"))

    assert exc_info.value.code == "VALIDATION_ERROR"


def test_write_transaction_rejects_nested_transaction(db_conn: sqlite3.Connection) -> None:
    """CR-33: Nested write_transaction fails loudly without altering caller-owned transaction."""
    from live_quiz.services._common import write_transaction

    db_conn.execute("BEGIN")
    db_conn.execute(
        "INSERT INTO workspaces (workspace_id, root_path, label, created_at) VALUES (?, ?, ?, ?)",
        ("ws-outer", "/tmp/ws-outer", "Outer", FIXED_TIME),
    )
    assert db_conn.in_transaction is True

    with (
        pytest.raises(RuntimeError, match="Nested write_transaction is not supported"),
        write_transaction(db_conn),
    ):
        pytest.fail("Nested write_transaction body must not execute")

    assert db_conn.in_transaction is True
    row = db_conn.execute(
        "SELECT workspace_id FROM workspaces WHERE workspace_id = ?",
        ("ws-outer",),
    ).fetchone()
    assert row is not None and row[0] == "ws-outer"

    db_conn.rollback()
    assert db_conn.in_transaction is False
    row_after = db_conn.execute(
        "SELECT workspace_id FROM workspaces WHERE workspace_id = ?",
        ("ws-outer",),
    ).fetchone()
    assert row_after is None


# --- interaction.* / mastery.query / export.attempt IPC dispatch ---


def _assert_no_rubric_anywhere(value: Any) -> None:
    if isinstance(value, dict):
        for key, item in cast(dict[Any, Any], value).items():
            assert key != "rubric", f"Unexpected 'rubric' key found in payload: {key!r}"
            _assert_no_rubric_anywhere(item)
    elif isinstance(value, list):
        for item in cast(list[Any], value):
            _assert_no_rubric_anywhere(item)


class _FakeWallClock:
    """Deterministic mutable ISO-8601 UTC wall clock."""

    def __init__(self, initial: str = FIXED_TIME) -> None:
        self.now = initial

    def __call__(self) -> str:
        return self.now


def _start_and_close_attempt(
    svc: CoreService,
    *,
    workspace_id: str,
    assessment_id: str,
    mono: _FakeMonoClock,
    elapsed_seconds: int = 10,
) -> str:
    started = svc.dispatch(
        _make_request(
            "session.start",
            {"workspace_id": workspace_id, "assessment_id": assessment_id},
        )
    )
    attempt_id: str = started["attempt_id"]
    mono.advance_seconds(elapsed_seconds)
    svc.dispatch(_make_request("session.close_early", {"attempt_id": attempt_id}))
    return attempt_id


def test_core_service_exposes_interaction_mastery_export_properties(
    service: CoreService,
) -> None:
    assert isinstance(service.interaction_service, InteractionService)
    assert isinstance(service.mastery_service, MasteryService)
    assert isinstance(service.export_service, ExportService)


def test_interaction_show_ipc_returns_detail_before_and_after_evaluation(
    db_conn: sqlite3.Connection,
) -> None:
    mono = _FakeMonoClock()
    svc = CoreService(db_conn, clock=lambda: FIXED_TIME, monotonic_clock=mono)
    ws_id, obj_id, asmt_id = _setup_registered_assessment(svc)
    attempt_id = _start_and_close_attempt(
        svc, workspace_id=ws_id, assessment_id=asmt_id, mono=mono
    )

    before_raw = svc.dispatch(_make_request("interaction.show", {"attempt_id": attempt_id}))
    before = InteractionDetail.model_validate(before_raw)
    assert before.interaction.attempt_id == attempt_id
    assert before.interaction.disposition == "OPEN"
    assert before.interaction.sub_phase == "awaiting_evaluation"
    assert before.checkpoint is None
    assert before.evaluation is None

    evaluation = _make_evaluation(
        attempt_id=attempt_id, assessment_id=asmt_id, objective_id=obj_id
    )
    svc.dispatch(
        _make_request("evaluate.submit", {"attempt_id": attempt_id, "evaluation": evaluation})
    )

    after_raw = svc.dispatch(_make_request("interaction.show", {"attempt_id": attempt_id}))
    after = InteractionDetail.model_validate(after_raw)
    assert after.interaction.attempt_id == attempt_id
    assert after.interaction.disposition == "OPEN"
    assert after.interaction.sub_phase == "awaiting_debrief"
    assert after.evaluation is not None
    assert after.evaluation.attempt_id == attempt_id


def test_interaction_defer_ipc_sets_deferred_at_and_status_reflects_it(
    db_conn: sqlite3.Connection,
) -> None:
    """AC-PER-02: interaction.defer sets deferred_at while keeping disposition OPEN."""
    defer_time = "2026-12-25T16:05:00Z"
    wall = _FakeWallClock(FIXED_TIME)
    mono = _FakeMonoClock()
    svc = CoreService(db_conn, clock=wall, monotonic_clock=mono)
    ws_id, _, asmt_id = _setup_registered_assessment(svc)
    attempt_id = _start_and_close_attempt(
        svc, workspace_id=ws_id, assessment_id=asmt_id, mono=mono
    )

    wall.now = defer_time
    deferred_raw = svc.dispatch(_make_request("interaction.defer", {"attempt_id": attempt_id}))
    deferred = InteractionSummary.model_validate(deferred_raw)
    assert deferred.attempt_id == attempt_id
    assert deferred.disposition == "OPEN"
    assert deferred.deferred_at == defer_time
    assert deferred.abandoned_at is None

    status_payload = StatusPayload.model_validate(
        svc.dispatch(_make_request("status", {"workspace_id": ws_id}))
    )
    assert len(status_payload.interactions) == 1
    assert status_payload.interactions[0].attempt_id == attempt_id
    assert status_payload.interactions[0].disposition == "OPEN"
    assert status_payload.interactions[0].deferred_at == defer_time


def test_interaction_checkpoint_ipc_saves_probes_and_defaults_omitted(
    db_conn: sqlite3.Connection,
) -> None:
    mono = _FakeMonoClock()
    svc = CoreService(db_conn, clock=lambda: FIXED_TIME, monotonic_clock=mono)
    ws_id, _, asmt_id = _setup_registered_assessment(svc)
    attempt_id = _start_and_close_attempt(
        svc, workspace_id=ws_id, assessment_id=asmt_id, mono=mono
    )

    first_raw = svc.dispatch(
        _make_request(
            "interaction.checkpoint",
            {
                "attempt_id": attempt_id,
                "stage": "OVERVIEW",
                "summary": "Reviewed missed caching item.",
                "open_probes": ["Compare 304 vs 200", "Explain ETag header"],
            },
        )
    )
    first = DebriefCheckpoint.model_validate(first_raw)
    assert first.attempt_id == attempt_id
    assert first.stage == "OVERVIEW"
    assert first.summary == "Reviewed missed caching item."
    assert first.open_probes == ["Compare 304 vs 200", "Explain ETag header"]

    second_raw = svc.dispatch(
        _make_request(
            "interaction.checkpoint",
            {
                "attempt_id": attempt_id,
                "stage": "REFLECTION",
                "summary": "Learner articulated conditional GET flow.",
            },
        )
    )
    second = DebriefCheckpoint.model_validate(second_raw)
    assert second.attempt_id == attempt_id
    assert second.stage == "REFLECTION"
    assert second.open_probes == []

    detail = InteractionDetail.model_validate(
        svc.dispatch(_make_request("interaction.show", {"attempt_id": attempt_id}))
    )
    assert detail.checkpoint is not None
    assert detail.checkpoint.stage == "REFLECTION"
    assert detail.checkpoint.open_probes == []


@pytest.mark.parametrize(
    "bad_probes",
    ["not-a-list", 123, {"a": 1}, [123], ["   "]],
    ids=["string", "int", "dict", "non_str_entry", "blank_str_entry"],
)
def test_interaction_checkpoint_ipc_rejects_invalid_open_probes(
    db_conn: sqlite3.Connection,
    bad_probes: Any,
) -> None:
    mono = _FakeMonoClock()
    svc = CoreService(db_conn, clock=lambda: FIXED_TIME, monotonic_clock=mono)
    ws_id, _, asmt_id = _setup_registered_assessment(svc)
    attempt_id = _start_and_close_attempt(
        svc, workspace_id=ws_id, assessment_id=asmt_id, mono=mono
    )

    with pytest.raises(IpcDomainError) as exc_info:
        svc.dispatch(
            _make_request(
                "interaction.checkpoint",
                {
                    "attempt_id": attempt_id,
                    "stage": "OVERVIEW",
                    "summary": "Valid summary.",
                    "open_probes": bad_probes,
                },
            )
        )

    assert exc_info.value.code == "VALIDATION_ERROR"
    assert exc_info.value.exit_code == 2
    assert "unknown ipc method" not in exc_info.value.message.lower()
    assert (
        db_conn.execute(
            "SELECT COUNT(*) FROM debrief_checkpoints WHERE attempt_id = ?",
            (attempt_id,),
        ).fetchone()[0]
        == 0
    )


def test_interaction_abandon_and_reopen_ipc_visibility_in_status(
    db_conn: sqlite3.Connection,
) -> None:
    """AC-PER-03: ABANDONED is hidden in default and all-scoped status unless requested."""
    mono = _FakeMonoClock()
    svc = CoreService(db_conn, clock=lambda: FIXED_TIME, monotonic_clock=mono)
    ws_id, _, asmt_id = _setup_registered_assessment(svc)
    attempt_with_reason = _start_and_close_attempt(
        svc, workspace_id=ws_id, assessment_id=asmt_id, mono=mono
    )

    abandoned = svc.dispatch(
        _make_request(
            "interaction.abandon",
            {"attempt_id": attempt_with_reason, "reason": "Switching focus topic"},
        )
    )
    assert abandoned["attempt_id"] == attempt_with_reason
    assert abandoned["disposition"] == "ABANDONED"
    assert abandoned["abandoned_at"] is not None
    assert abandoned["reason"] == "Switching focus topic"

    default_ws = StatusPayload.model_validate(
        svc.dispatch(_make_request("status", {"workspace_id": ws_id}))
    )
    assert default_ws.interactions == []

    default_all = StatusPayload.model_validate(
        svc.dispatch(_make_request("status", {"all": True}))
    )
    assert default_all.interactions == []

    included_ws = StatusPayload.model_validate(
        svc.dispatch(_make_request("status", {"workspace_id": ws_id, "include_abandoned": True}))
    )
    assert len(included_ws.interactions) == 1
    assert included_ws.interactions[0].attempt_id == attempt_with_reason
    assert included_ws.interactions[0].disposition == "ABANDONED"
    assert included_ws.interactions[0].abandoned_at is not None

    included_all = StatusPayload.model_validate(
        svc.dispatch(_make_request("status", {"all": True, "include_abandoned": True}))
    )
    assert [i.attempt_id for i in included_all.interactions] == [attempt_with_reason]

    reopened_raw = svc.dispatch(
        _make_request("interaction.reopen", {"attempt_id": attempt_with_reason})
    )
    reopened = InteractionSummary.model_validate(reopened_raw)
    assert reopened.attempt_id == attempt_with_reason
    assert reopened.disposition == "OPEN"
    assert reopened.abandoned_at is None
    assert reopened.deferred_at is None

    restored = StatusPayload.model_validate(
        svc.dispatch(_make_request("status", {"workspace_id": ws_id}))
    )
    assert [i.attempt_id for i in restored.interactions] == [attempt_with_reason]
    assert restored.interactions[0].disposition == "OPEN"

    # Abandon without reason
    attempt_no_reason = _start_and_close_attempt(
        svc, workspace_id=ws_id, assessment_id=asmt_id, mono=mono
    )
    abandoned_no_reason = svc.dispatch(
        _make_request("interaction.abandon", {"attempt_id": attempt_no_reason})
    )
    assert abandoned_no_reason["attempt_id"] == attempt_no_reason
    assert abandoned_no_reason["disposition"] == "ABANDONED"
    assert abandoned_no_reason["abandoned_at"] is not None
    assert abandoned_no_reason["reason"] is None


def test_interaction_consolidate_ipc_commits_with_observations_and_is_idempotent(
    db_conn: sqlite3.Connection,
) -> None:
    mono = _FakeMonoClock()
    svc = CoreService(db_conn, clock=lambda: FIXED_TIME, monotonic_clock=mono)
    ws_id, obj_id, asmt_id = _setup_registered_assessment(svc)
    attempt_id = _start_and_close_attempt(
        svc, workspace_id=ws_id, assessment_id=asmt_id, mono=mono
    )
    evaluation = _make_evaluation(
        attempt_id=attempt_id, assessment_id=asmt_id, objective_id=obj_id
    )
    svc.dispatch(
        _make_request("evaluate.submit", {"attempt_id": attempt_id, "evaluation": evaluation})
    )

    obs_payload = {
        "observations": [
            {
                "objective_id": obj_id,
                "kind": "PRACTICED",
                "note": "Discussed HTTP 304 during debrief.",
            }
        ]
    }
    first_raw = svc.dispatch(
        _make_request(
            "interaction.consolidate",
            {"attempt_id": attempt_id, "observations": obs_payload},
        )
    )
    first = ConsolidationResult.model_validate(first_raw)
    assert first.attempt_id == attempt_id
    assert first.assessment_id == asmt_id
    assert first.status == "CONSOLIDATED"
    assert first.consolidated_at == FIXED_TIME
    assert db_conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == 1
    assert db_conn.execute("SELECT COUNT(*) FROM consolidated_interactions").fetchone()[0] == 1
    assert (
        db_conn.execute("SELECT COUNT(*) FROM consolidated_objective_evidence").fetchone()[0] >= 1
    )
    disp_row = db_conn.execute(
        "SELECT disposition FROM interactions WHERE attempt_id = ?",
        (attempt_id,),
    ).fetchone()
    assert disp_row == ("CONSOLIDATED",)

    retry_raw = svc.dispatch(
        _make_request(
            "interaction.consolidate",
            {"attempt_id": attempt_id, "observations": obs_payload},
        )
    )
    retry = ConsolidationResult.model_validate(retry_raw)
    assert retry.attempt_id == attempt_id
    assert retry.status == "ALREADY_CONSOLIDATED"
    assert retry.consolidated_at == first.consolidated_at
    assert db_conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == 1


@pytest.mark.parametrize(
    "bad_observations",
    [["not-a-dict"], "not-a-dict", 42, True],
    ids=["list", "string", "int", "bool"],
)
def test_interaction_consolidate_ipc_rejects_non_dict_observations(
    db_conn: sqlite3.Connection,
    bad_observations: Any,
) -> None:
    mono = _FakeMonoClock()
    svc = CoreService(db_conn, clock=lambda: FIXED_TIME, monotonic_clock=mono)
    ws_id, obj_id, asmt_id = _setup_registered_assessment(svc)
    attempt_id = _start_and_close_attempt(
        svc, workspace_id=ws_id, assessment_id=asmt_id, mono=mono
    )
    evaluation = _make_evaluation(
        attempt_id=attempt_id, assessment_id=asmt_id, objective_id=obj_id
    )
    svc.dispatch(
        _make_request("evaluate.submit", {"attempt_id": attempt_id, "evaluation": evaluation})
    )

    with pytest.raises(IpcDomainError) as exc_info:
        svc.dispatch(
            _make_request(
                "interaction.consolidate",
                {"attempt_id": attempt_id, "observations": bad_observations},
            )
        )

    assert exc_info.value.code == "VALIDATION_ERROR"
    assert exc_info.value.exit_code == 2
    assert "unknown ipc method" not in exc_info.value.message.lower()
    assert db_conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == 0
    assert db_conn.execute("SELECT COUNT(*) FROM consolidated_interactions").fetchone()[0] == 0
    assert (
        db_conn.execute("SELECT COUNT(*) FROM consolidated_objective_evidence").fetchone()[0] == 0
    )
    disp_row = db_conn.execute(
        "SELECT disposition FROM interactions WHERE attempt_id = ?",
        (attempt_id,),
    ).fetchone()
    assert disp_row == ("OPEN",)


def test_mastery_query_ipc_scopes_filters_and_excludes_unconsolidated(
    db_conn: sqlite3.Connection,
) -> None:
    mono = _FakeMonoClock()
    svc = CoreService(db_conn, clock=lambda: FIXED_TIME, monotonic_clock=mono)
    ws_a = _init_workspace(svc, root_path="/ws/a", name="a")["workspace_id"]
    ws_b = _init_workspace(svc, root_path="/ws/b", name="b")["workspace_id"]
    obj_a = _add_objective(svc, title="Objective A", evidence="Evidence A")["objective_id"]
    obj_b = _add_objective(svc, title="Objective B", evidence="Evidence B")["objective_id"]
    asmt_a = _register_assessment(svc, ws_a, obj_a, title="Quiz A")["assessment_id"]
    asmt_b = _register_assessment(svc, ws_b, obj_b, title="Quiz B")["assessment_id"]

    # Consolidated in ws_a for obj_a
    att_a_cons = _start_and_close_attempt(
        svc, workspace_id=ws_a, assessment_id=asmt_a, mono=mono
    )
    svc.dispatch(
        _make_request(
            "evaluate.submit",
            {
                "attempt_id": att_a_cons,
                "evaluation": _make_evaluation(
                    attempt_id=att_a_cons, assessment_id=asmt_a, objective_id=obj_a
                ),
            },
        )
    )
    svc.dispatch(_make_request("interaction.consolidate", {"attempt_id": att_a_cons}))

    # OPEN evaluated in ws_a (must be excluded)
    att_a_open = _start_and_close_attempt(
        svc, workspace_id=ws_a, assessment_id=asmt_a, mono=mono
    )
    svc.dispatch(
        _make_request(
            "evaluate.submit",
            {
                "attempt_id": att_a_open,
                "evaluation": _make_evaluation(
                    attempt_id=att_a_open, assessment_id=asmt_a, objective_id=obj_a
                ),
            },
        )
    )

    # ABANDONED evaluated in ws_a (must be excluded)
    att_a_abandoned = _start_and_close_attempt(
        svc, workspace_id=ws_a, assessment_id=asmt_a, mono=mono
    )
    svc.dispatch(
        _make_request(
            "evaluate.submit",
            {
                "attempt_id": att_a_abandoned,
                "evaluation": _make_evaluation(
                    attempt_id=att_a_abandoned, assessment_id=asmt_a, objective_id=obj_a
                ),
            },
        )
    )
    svc.dispatch(_make_request("interaction.abandon", {"attempt_id": att_a_abandoned}))

    # Standalone observation in ws_a (must be excluded)
    svc.dispatch(
        _make_request(
            "observe",
            {"workspace_id": ws_a, "objective_id": obj_a, "kind": "EXPLORED"},
        )
    )

    # Consolidated in ws_b for obj_b
    att_b_cons = _start_and_close_attempt(
        svc, workspace_id=ws_b, assessment_id=asmt_b, mono=mono
    )
    svc.dispatch(
        _make_request(
            "evaluate.submit",
            {
                "attempt_id": att_b_cons,
                "evaluation": _make_evaluation(
                    attempt_id=att_b_cons, assessment_id=asmt_b, objective_id=obj_b
                ),
            },
        )
    )
    svc.dispatch(_make_request("interaction.consolidate", {"attempt_id": att_b_cons}))

    ws_scoped = svc.dispatch(
        _make_request(
            "mastery.query",
            {"scope": "workspace", "workspace_id": ws_a, "objective_id": None},
        )
    )
    assert ws_scoped["scope"] == "workspace"
    assert ws_scoped["workspace_id"] == ws_a
    assert [o["objective_id"] for o in ws_scoped["objectives"]] == [obj_a]
    assert ws_scoped["objectives"][0]["consolidated_attempt_count"] == 1
    assert [e["attempt_id"] for e in ws_scoped["objectives"][0]["evidence_history"]] == [att_a_cons]

    all_scoped = svc.dispatch(
        _make_request(
            "mastery.query",
            {"scope": "all", "workspace_id": None, "objective_id": None},
        )
    )
    assert all_scoped["scope"] == "all"
    assert all_scoped["workspace_id"] is None
    all_by_obj = {o["objective_id"]: o for o in all_scoped["objectives"]}
    assert set(all_by_obj.keys()) == {obj_a, obj_b}
    assert all_by_obj[obj_a]["consolidated_attempt_count"] == 1
    assert [e["attempt_id"] for e in all_by_obj[obj_a]["evidence_history"]] == [att_a_cons]
    assert all_by_obj[obj_b]["consolidated_attempt_count"] == 1
    assert [e["attempt_id"] for e in all_by_obj[obj_b]["evidence_history"]] == [att_b_cons]

    filtered = svc.dispatch(
        _make_request(
            "mastery.query",
            {"scope": "all", "workspace_id": None, "objective_id": obj_b},
        )
    )
    assert [o["objective_id"] for o in filtered["objectives"]] == [obj_b]
    assert [e["attempt_id"] for e in filtered["objectives"][0]["evidence_history"]] == [att_b_cons]

    with pytest.raises(IpcDomainError) as exc_info:
        svc.dispatch(
            _make_request(
                "mastery.query",
                {"scope": "all", "workspace_id": None, "objective_id": "obj-missing"},
            )
        )
    assert exc_info.value.code == "NOT_FOUND"
    assert exc_info.value.exit_code == 5


def test_export_attempt_ipc_defaults_and_omits_rubric(
    db_conn: sqlite3.Connection,
) -> None:
    mono = _FakeMonoClock()
    svc = CoreService(db_conn, clock=lambda: FIXED_TIME, monotonic_clock=mono)
    ws_id, obj_id, asmt_id = _setup_registered_assessment(svc)
    attempt_id = _start_and_close_attempt(
        svc, workspace_id=ws_id, assessment_id=asmt_id, mono=mono
    )
    svc.dispatch(
        _make_request(
            "evaluate.submit",
            {
                "attempt_id": attempt_id,
                "evaluation": _make_evaluation(
                    attempt_id=attempt_id, assessment_id=asmt_id, objective_id=obj_id
                ),
            },
        )
    )

    default_export = svc.dispatch(_make_request("export.attempt", {"attempt_id": attempt_id}))
    assert set(default_export.keys()) == {"attempt", "evaluation"}
    _assert_no_rubric_anywhere(default_export)
    assert default_export["attempt"]["attempt_id"] == attempt_id
    assert default_export["evaluation"] is None

    full_export = svc.dispatch(
        _make_request(
            "export.attempt",
            {"attempt_id": attempt_id, "include_evaluation": True},
        )
    )
    assert set(full_export.keys()) == {"attempt", "evaluation"}
    _assert_no_rubric_anywhere(full_export)
    assert full_export["evaluation"] is not None
    assert full_export["evaluation"]["attempt_id"] == attempt_id


@pytest.mark.parametrize(
    "bad_flag",
    ["true", 1, 0, []],
    ids=["string", "one", "zero", "list"],
)
def test_export_attempt_ipc_rejects_non_bool_include_evaluation(
    db_conn: sqlite3.Connection,
    bad_flag: Any,
) -> None:
    mono = _FakeMonoClock()
    svc = CoreService(db_conn, clock=lambda: FIXED_TIME, monotonic_clock=mono)
    ws_id, _, asmt_id = _setup_registered_assessment(svc)
    attempt_id = _start_and_close_attempt(
        svc, workspace_id=ws_id, assessment_id=asmt_id, mono=mono
    )

    with pytest.raises(IpcDomainError) as exc_info:
        svc.dispatch(
            _make_request(
                "export.attempt",
                {"attempt_id": attempt_id, "include_evaluation": bad_flag},
            )
        )

    assert exc_info.value.code == "VALIDATION_ERROR"
    assert exc_info.value.exit_code == 2
    assert "unknown ipc method" not in exc_info.value.message.lower()


@pytest.mark.parametrize(
    ("params", "expected_code", "expected_exit"),
    [
        ({"scope": "all", "workspace_id": "USE_WS_A"}, "VALIDATION_ERROR", 2),
        ({"scope": "invalid"}, "VALIDATION_ERROR", 2),
        (
            {"scope": "workspace", "workspace_id": "ws-missing"},
            "UNREGISTERED_WORKSPACE_MARKER",
            4,
        ),
        (
            {"scope": "workspace", "workspace_id": "USE_WS_A", "all": True},
            "VALIDATION_ERROR",
            2,
        ),
        ({"scope": "all", "all": False}, "VALIDATION_ERROR", 2),
        ({"all": True, "workspace_id": "USE_WS_A"}, "VALIDATION_ERROR", 2),
        ({"scope": "all", "objective_id": "   "}, "VALIDATION_ERROR", 2),
    ],
    ids=[
        "all_with_workspace_id",
        "invalid_scope",
        "workspace_missing",
        "workspace_with_all_true",
        "all_scope_with_all_false",
        "all_true_with_workspace_id",
        "blank_objective_id",
    ],
)
def test_mastery_query_ipc_rejects_invalid_scope_and_params(
    service: CoreService,
    params: dict[str, Any],
    expected_code: str,
    expected_exit: int,
) -> None:
    ws_a = _init_workspace(service, root_path="/ws/a", name="a")["workspace_id"]
    resolved = {k: (ws_a if v == "USE_WS_A" else v) for k, v in params.items()}

    with pytest.raises(IpcDomainError) as exc_info:
        service.dispatch(_make_request("mastery.query", resolved))

    assert exc_info.value.code == expected_code
    assert exc_info.value.exit_code == expected_exit


@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("interaction.show", {}),
        ("interaction.show", {"attempt_id": "   "}),
        ("interaction.defer", {}),
        ("interaction.defer", {"attempt_id": "   "}),
        ("interaction.checkpoint", {"stage": "OVERVIEW", "summary": "s"}),
        ("interaction.checkpoint", {"attempt_id": "   ", "stage": "OVERVIEW", "summary": "s"}),
        ("interaction.abandon", {}),
        ("interaction.abandon", {"attempt_id": "   "}),
        ("interaction.reopen", {}),
        ("interaction.reopen", {"attempt_id": "   "}),
        ("interaction.consolidate", {}),
        ("interaction.consolidate", {"attempt_id": "   "}),
        ("export.attempt", {}),
        ("export.attempt", {"attempt_id": "   "}),
    ],
)
def test_interaction_and_export_ipc_reject_missing_or_blank_attempt_id(
    service: CoreService,
    method: str,
    params: dict[str, Any],
) -> None:
    with pytest.raises(IpcDomainError) as exc_info:
        service.dispatch(_make_request(method, params))

    assert exc_info.value.code == "VALIDATION_ERROR"
    assert exc_info.value.exit_code == 2
    assert "unknown ipc method" not in exc_info.value.message.lower()
