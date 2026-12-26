"""Red TDD tests for CoreService IPC dispatch (workspace, status, catalog, observe, assessment)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from live_quiz.ipc.errors import IpcDomainError
from live_quiz.ipc.protocol import IpcRequest
from live_quiz.schemas.base import UnsupportedSchemaVersionError
from live_quiz.schemas.cli_contracts import StatusPayload
from live_quiz.schemas.contracts import Rubric, audit_fingerprint, validate_questionnaire
from live_quiz.services.core import CoreService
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


# --- unknown method ---


def test_dispatch_unknown_method_raises_validation_error(service: CoreService) -> None:
    with pytest.raises(IpcDomainError) as exc_info:
        service.dispatch(_make_request("unknown.method"))

    assert exc_info.value.code == "VALIDATION_ERROR"
