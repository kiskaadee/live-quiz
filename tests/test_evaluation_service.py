"""Tests for EvaluationService rubric gating, 4-way alignment, and idempotency."""

from __future__ import annotations

import copy
import json
import sqlite3
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from live_quiz.ipc.errors import IpcDomainError
from live_quiz.ipc.protocol import IpcRequest
from live_quiz.schemas import validate_evaluation
from live_quiz.schemas.base import UnsupportedSchemaVersionError
from live_quiz.schemas.contracts import Attempt, Evaluation, Rubric
from live_quiz.services.core import CoreService
from live_quiz.services.evaluation import EvaluationService
from live_quiz.services.session import SessionService
from live_quiz.store import queries
from live_quiz.store.migrations import apply_migrations
from live_quiz.store.schema import configure_connection

_NS_PER_SECOND = 1_000_000_000
_OMIT = object()


class _FakeClocks:
    """Deterministic monotonic (ns) and UTC wall-clock ISO-8601 clocks."""

    def __init__(self, *, mono_ns: int = 1_000_000_000, wall_iso: str = "2026-12-26T07:00:00Z"):
        self.mono_ns = mono_ns
        self.wall_iso = wall_iso

    def monotonic(self) -> int:
        return self.mono_ns

    def wall(self) -> str:
        return self.wall_iso


def _make_session_service(
    conn: sqlite3.Connection,
    *,
    clocks: _FakeClocks,
) -> SessionService:
    return SessionService(
        conn,
        http_host="127.0.0.1",
        http_port=8765,
        monotonic_clock=clocks.monotonic,
        wall_clock=clocks.wall,
    )


def _make_evaluation_service(
    conn: sqlite3.Connection,
    session_service: SessionService,
    *,
    clocks: _FakeClocks,
) -> EvaluationService:
    return EvaluationService(conn, session_service, wall_clock=clocks.wall)


def _make_three_question_questionnaire(
    obj_1: str,
    obj_2: str,
    *,
    timing: dict[str, Any],
    title: str,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "title": title,
        "objectives": [obj_1, obj_2],
        "timing": timing,
        "questions": [
            {
                "id": "q1",
                "type": "text",
                "prompt": "Explain idempotency.",
                "objectives": [obj_1],
                "multiline": True,
            },
            {
                "id": "q2",
                "type": "select",
                "prompt": "Select valid HTTP methods.",
                "objectives": [obj_2],
                "selection_mode": "multiple",
                "options": [
                    {"id": "get", "label": "GET"},
                    {"id": "put", "label": "PUT"},
                ],
            },
            {
                "id": "q3",
                "type": "text",
                "prompt": "Contrast PUT and POST.",
                "objectives": [obj_1],
                "multiline": False,
            },
        ],
    }


def _make_three_question_rubric(obj_1: str, obj_2: str) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "criteria": [
            {
                "criterion_id": "c1",
                "question_id": "q1",
                "objective_id": obj_1,
                "expected_answer": "Repeating a request yields the same side-effect state.",
                "attainment_levels": {
                    "COMPLETE": "States repeat-safety clearly.",
                    "PARTIAL": "Mentions repeat requests vaguely.",
                    "INSUFFICIENT": "Incorrect definition.",
                },
                "failure_modes": ["CONCEPTUAL"],
                "misconception_signatures": ["Confuses idempotency with immutability"],
            },
            {
                "criterion_id": "c2",
                "question_id": "q2",
                "objective_id": obj_2,
                "expected_answer": "get,put",
                "attainment_levels": {
                    "COMPLETE": "Selects GET and PUT.",
                    "PARTIAL": "Selects one valid option.",
                    "INSUFFICIENT": "Selects none.",
                },
                "failure_modes": ["OMISSION"],
                "misconception_signatures": ["Misses PUT"],
            },
            {
                "criterion_id": "c3",
                "question_id": "q3",
                "objective_id": obj_1,
                "expected_answer": "PUT is idempotent; POST is generally not.",
                "attainment_levels": {
                    "COMPLETE": "Contrasts idempotency accurately.",
                    "PARTIAL": "Identifies only one method.",
                    "INSUFFICIENT": "Reverses PUT and POST.",
                },
                "failure_modes": ["LOGICAL"],
                "misconception_signatures": ["Treats POST as idempotent"],
            },
        ],
    }


def _make_triad_evaluation(
    *,
    attempt_id: str,
    assessment_id: str,
    obj_1: str,
    obj_2: str,
) -> dict[str, Any]:
    """Build a valid Evaluation matching q1=SUBMITTED, q2=DRAFT, q3=UNANSWERED."""
    return {
        "attempt_id": attempt_id,
        "assessment_id": assessment_id,
        "schema_version": 1,
        "criterion_results": [
            {
                "criterion_id": "c1",
                "question_id": "q1",
                "objective_id": obj_1,
                "response_status": "SUBMITTED",
                "attainment": "COMPLETE",
                "draft_provenance_disclosed": False,
                "failure_mode": None,
                "misconception_hypothesis": None,
                "confidence": 0.9,
                "debrief_probes": ["Probe retry behavior on network timeout."],
            },
            {
                "criterion_id": "c2",
                "question_id": "q2",
                "objective_id": obj_2,
                "response_status": "DRAFT",
                "attainment": "PARTIAL",
                "draft_provenance_disclosed": True,
                "failure_mode": "OMISSION",
                "misconception_hypothesis": "Only selected GET before stopping.",
                "confidence": 0.6,
                "debrief_probes": ["Verify whether learner intended to include PUT."],
            },
            {
                "criterion_id": "c3",
                "question_id": "q3",
                "objective_id": obj_1,
                "response_status": "UNANSWERED",
                "attainment": "NO_EVIDENCE",
                "draft_provenance_disclosed": False,
                "failure_mode": None,
                "misconception_hypothesis": None,
                "confidence": None,
                "debrief_probes": ["Ask learner to attempt contrasting PUT and POST."],
            },
        ],
    }


def _get_attempt_status(conn: sqlite3.Connection, attempt_id: str) -> str:
    row = conn.execute(
        "SELECT status FROM attempts WHERE attempt_id = ?",
        (attempt_id,),
    ).fetchone()
    assert row is not None
    return str(row[0])


def _get_evaluation_rows(conn: sqlite3.Connection, attempt_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT evaluation_id, attempt_id, assessment_id, evaluation_json, created_at
        FROM evaluations
        WHERE attempt_id = ?
        """,
        (attempt_id,),
    ).fetchall()
    return [
        {
            "evaluation_id": str(row[0]),
            "attempt_id": str(row[1]),
            "assessment_id": str(row[2]),
            "evaluation": json.loads(row[3]),
            "created_at": str(row[4]),
        }
        for row in rows
    ]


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
def clocks() -> _FakeClocks:
    return _FakeClocks()


def _seed_world(db_conn: sqlite3.Connection, clocks: _FakeClocks) -> dict[str, str]:
    core = CoreService(db_conn, clock=clocks.wall)
    ws_alpha = core.dispatch(
        IpcRequest(method="workspace.init", params={"root_path": "/tmp/ws-alpha", "name": "alpha"})
    )
    ws_beta = core.dispatch(
        IpcRequest(method="workspace.init", params={"root_path": "/tmp/ws-beta", "name": "beta"})
    )
    obj_1 = core.dispatch(
        IpcRequest(
            method="catalog.add_objective",
            params={
                "title": "Explain HTTP idempotency",
                "evidence": "Defines idempotency and contrasts PUT vs POST.",
                "competency_ids": [],
            },
        )
    )
    obj_2 = core.dispatch(
        IpcRequest(
            method="catalog.add_objective",
            params={
                "title": "Classify HTTP methods",
                "evidence": "Identifies idempotent HTTP methods accurately.",
                "competency_ids": [],
            },
        )
    )
    timed = core.dispatch(
        IpcRequest(
            method="assessment.register",
            params={
                "workspace_id": ws_alpha["workspace_id"],
                "questionnaire": _make_three_question_questionnaire(
                    obj_1["objective_id"],
                    obj_2["objective_id"],
                    timing={"mode": "timed", "time_limit_seconds": 60},
                    title="Timed Assessment",
                ),
                "rubric": _make_three_question_rubric(obj_1["objective_id"], obj_2["objective_id"]),
            },
        )
    )
    untimed = core.dispatch(
        IpcRequest(
            method="assessment.register",
            params={
                "workspace_id": ws_beta["workspace_id"],
                "questionnaire": _make_three_question_questionnaire(
                    obj_1["objective_id"],
                    obj_2["objective_id"],
                    timing={"mode": "untimed", "time_limit_seconds": None},
                    title="Untimed Assessment",
                ),
                "rubric": _make_three_question_rubric(obj_1["objective_id"], obj_2["objective_id"]),
            },
        )
    )
    return {
        "ws_alpha": ws_alpha["workspace_id"],
        "ws_beta": ws_beta["workspace_id"],
        "obj_1": obj_1["objective_id"],
        "obj_2": obj_2["objective_id"],
        "timed_asmt": timed["assessment_id"],
        "untimed_asmt": untimed["assessment_id"],
    }


@pytest.fixture()
def world(db_conn: sqlite3.Connection, clocks: _FakeClocks) -> dict[str, str]:
    return _seed_world(db_conn, clocks)


def _start_triad_attempt(
    session: SessionService,
    world: dict[str, str],
    *,
    assessment_key: str = "timed_asmt",
    workspace_key: str = "ws_alpha",
) -> str:
    started = session.start(world[assessment_key], world[workspace_key])
    attempt_id: str = started["attempt_id"]
    session.submit_response(attempt_id, "q1", "Repeating PUT leaves state unchanged.")
    session.autosave_response(attempt_id, "q2", ["get"])
    # q3 intentionally remains UNANSWERED.
    return attempt_id


def test_ac_sec_02_fetch_blocked_while_non_terminal_and_unblocked_on_terminal_states(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)

    # ACTIVE and PAUSED attempts must block rubric access.
    closed_id = _start_triad_attempt(session, world)
    with pytest.raises(IpcDomainError) as active_exc:
        eval_svc.fetch(closed_id)
    assert active_exc.value.code == "RUBRIC_ACCESS_BLOCKED"
    assert active_exc.value.exit_code == 7

    session.pause(closed_id)
    with pytest.raises(IpcDomainError) as paused_exc:
        eval_svc.fetch(closed_id)
    assert paused_exc.value.code == "RUBRIC_ACCESS_BLOCKED"
    assert paused_exc.value.exit_code == 7

    # CLOSED_EARLY unblocks fetch.
    session.close_early(closed_id)
    closed_bundle = eval_svc.fetch(closed_id)
    assert closed_bundle["attempt"]["status"] == "CLOSED_EARLY"

    # COMPLETED unblocks fetch.
    completed_started = session.start(world["untimed_asmt"], world["ws_beta"])
    completed_id: str = completed_started["attempt_id"]
    session.submit_response(completed_id, "q1", "Idempotent.")
    session.submit_response(completed_id, "q2", ["get", "put"])
    session.submit_response(completed_id, "q3", "PUT vs POST.")
    session.complete_attempt(completed_id)
    completed_bundle = eval_svc.fetch(completed_id)
    assert completed_bundle["attempt"]["status"] == "COMPLETED"

    # Expired ACTIVE attempt must lazily transition to TIMED_OUT right inside fetch().
    timed_id = _start_triad_attempt(session, world)
    clocks.mono_ns += 65 * _NS_PER_SECOND
    clocks.wall_iso = "2026-12-26T07:01:05Z"
    timed_bundle = eval_svc.fetch(timed_id)
    assert _get_attempt_status(db_conn, timed_id) == "TIMED_OUT"
    assert timed_bundle["attempt"]["status"] == "TIMED_OUT"


def test_ac_sec_02_fetch_blocked_by_same_assessment_sibling_not_other_assessment(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)

    terminal_id = _start_triad_attempt(session, world)
    session.close_early(terminal_id)

    # ACTIVE sibling for the SAME assessment blocks terminal fetch.
    sibling_id = _start_triad_attempt(session, world)
    with pytest.raises(IpcDomainError) as active_sibling_exc:
        eval_svc.fetch(terminal_id)
    assert active_sibling_exc.value.code == "RUBRIC_ACCESS_BLOCKED"
    assert active_sibling_exc.value.exit_code == 7

    # PAUSED sibling for the SAME assessment still blocks terminal fetch.
    session.pause(sibling_id)
    with pytest.raises(IpcDomainError) as paused_sibling_exc:
        eval_svc.fetch(terminal_id)
    assert paused_sibling_exc.value.code == "RUBRIC_ACCESS_BLOCKED"
    assert paused_sibling_exc.value.exit_code == 7

    # Close the sibling so timed_asmt has zero non-terminal attempts.
    session.close_early(sibling_id)

    # ACTIVE attempt for a DIFFERENT assessment must NOT block terminal fetch.
    other_started = session.start(world["untimed_asmt"], world["ws_beta"])
    other_id: str = other_started["attempt_id"]
    bundle = eval_svc.fetch(terminal_id)
    assert bundle["attempt"]["attempt_id"] == terminal_id
    assert bundle["attempt"]["assessment_id"] == world["timed_asmt"]

    session.close_early(other_id)
    assert eval_svc.fetch(terminal_id)["attempt"]["attempt_id"] == terminal_id


def test_fetch_returns_validated_attempt_triad_and_rubric_and_404_on_missing(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)

    with pytest.raises(IpcDomainError) as missing_exc:
        eval_svc.fetch("att-missing")
    assert missing_exc.value.code == "NOT_FOUND"
    assert missing_exc.value.exit_code == 5

    attempt_id = _start_triad_attempt(session, world)
    clocks.mono_ns += 12 * _NS_PER_SECOND
    clocks.wall_iso = "2026-12-26T07:00:12Z"
    session.close_early(attempt_id)

    bundle = eval_svc.fetch(attempt_id)
    attempt = Attempt.model_validate(bundle["attempt"])
    rubric = Rubric.model_validate(bundle["rubric"])

    assert attempt.attempt_id == attempt_id
    assert attempt.assessment_id == world["timed_asmt"]
    assert attempt.workspace_id == world["ws_alpha"]
    assert attempt.status == "CLOSED_EARLY"
    assert attempt.accumulated_active_ns == 12 * _NS_PER_SECOND

    by_question = {resp.question_id: resp for resp in attempt.responses}
    assert set(by_question) == {"q1", "q2", "q3"}
    assert by_question["q1"].response_status == "SUBMITTED"
    assert by_question["q1"].payload == "Repeating PUT leaves state unchanged."
    assert by_question["q1"].objectives == [world["obj_1"]]
    assert by_question["q2"].response_status == "DRAFT"
    assert by_question["q2"].payload == ["get"]
    assert by_question["q2"].objectives == [world["obj_2"]]
    assert by_question["q3"].response_status == "UNANSWERED"
    assert by_question["q3"].payload is None
    assert by_question["q3"].objectives == [world["obj_1"]]

    assert [c.criterion_id for c in rubric.criteria] == ["c1", "c2", "c3"]


def test_ac_con_07_submit_rejects_schema_lifecycle_and_4way_alignment_errors(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)

    # Non-terminal attempts (ACTIVE and PAUSED) must be rejected with exit 15.
    attempt_id = _start_triad_attempt(session, world)
    base_eval = _make_triad_evaluation(
        attempt_id=attempt_id,
        assessment_id=world["timed_asmt"],
        obj_1=world["obj_1"],
        obj_2=world["obj_2"],
    )
    with pytest.raises(IpcDomainError) as active_exc:
        eval_svc.submit(attempt_id, base_eval)
    assert active_exc.value.code == "INVALID_STATE_TRANSITION"
    assert active_exc.value.exit_code == 15

    session.pause(attempt_id)
    with pytest.raises(IpcDomainError) as paused_exc:
        eval_svc.submit(attempt_id, base_eval)
    assert paused_exc.value.code == "INVALID_STATE_TRANSITION"
    assert paused_exc.value.exit_code == 15

    session.close_early(attempt_id)

    # Missing attempt_id rejected with NOT_FOUND (5).
    missing_eval = copy.deepcopy(base_eval)
    missing_eval["attempt_id"] = "att-missing"
    with pytest.raises(IpcDomainError) as missing_exc:
        eval_svc.submit("att-missing", missing_eval)
    assert missing_exc.value.code == "NOT_FOUND"
    assert missing_exc.value.exit_code == 5

    # Unsupported schema_version rejected with exit 3.
    bad_version = copy.deepcopy(base_eval)
    bad_version["schema_version"] = 2
    with pytest.raises(IpcDomainError) as version_exc:
        eval_svc.submit(attempt_id, bad_version)
    assert version_exc.value.code == "UNSUPPORTED_SCHEMA_VERSION"
    assert version_exc.value.exit_code == 3

    # Invalid schema payloads rejected with VALIDATION_ERROR (2).
    bad_schema_cases: list[Any] = [
        "not-a-mapping",
        {**copy.deepcopy(base_eval), "unexpected_field": True},
        {
            **copy.deepcopy(base_eval),
            "criterion_results": [
                {
                    **copy.deepcopy(base_eval["criterion_results"][0]),
                    "attainment": "NO_EVIDENCE",
                },
                *copy.deepcopy(base_eval["criterion_results"][1:]),
            ],
        },
    ]
    for bad_payload in bad_schema_cases:
        with pytest.raises(IpcDomainError) as schema_exc:
            eval_svc.submit(attempt_id, bad_payload)
        assert schema_exc.value.code == "VALIDATION_ERROR"
        assert schema_exc.value.exit_code == 2

    # 4-way alignment mismatches must all fail with VALIDATION_ERROR (2).
    mismatched_attempt = copy.deepcopy(base_eval)
    mismatched_attempt["attempt_id"] = "att-other"

    mismatched_assessment = copy.deepcopy(base_eval)
    mismatched_assessment["assessment_id"] = world["untimed_asmt"]

    missing_criterion = copy.deepcopy(base_eval)
    missing_criterion["criterion_results"] = missing_criterion["criterion_results"][:2]

    unknown_criterion = copy.deepcopy(base_eval)
    extra_criterion = copy.deepcopy(base_eval["criterion_results"][0])
    extra_criterion["criterion_id"] = "c-unknown"
    unknown_criterion["criterion_results"].append(extra_criterion)

    mismatched_question = copy.deepcopy(base_eval)
    mismatched_question["criterion_results"][0]["question_id"] = "q2"

    mismatched_objective = copy.deepcopy(base_eval)
    mismatched_objective["criterion_results"][0]["objective_id"] = world["obj_2"]

    mismatched_response_status = copy.deepcopy(base_eval)
    mismatched_response_status["criterion_results"][0]["response_status"] = "DRAFT"
    mismatched_response_status["criterion_results"][0]["draft_provenance_disclosed"] = True

    alignment_cases = [
        mismatched_attempt,
        mismatched_assessment,
        missing_criterion,
        unknown_criterion,
        mismatched_question,
        mismatched_objective,
        mismatched_response_status,
    ]
    for payload in alignment_cases:
        with pytest.raises(IpcDomainError) as align_exc:
            eval_svc.submit(attempt_id, payload)
        assert align_exc.value.code == "VALIDATION_ERROR"
        assert align_exc.value.exit_code == 2

    assert _get_evaluation_rows(db_conn, attempt_id) == []


def test_submit_triggers_lazy_deadline_admission_for_expired_active_attempt(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)

    attempt_id = _start_triad_attempt(session, world)
    clocks.mono_ns += 70 * _NS_PER_SECOND
    clocks.wall_iso = "2026-12-26T07:01:10Z"

    payload = _make_triad_evaluation(
        attempt_id=attempt_id,
        assessment_id=world["timed_asmt"],
        obj_1=world["obj_1"],
        obj_2=world["obj_2"],
    )
    result = eval_svc.submit(attempt_id, payload)
    assert _get_attempt_status(db_conn, attempt_id) == "TIMED_OUT"
    assert result["attempt_id"] == attempt_id
    assert result["idempotent"] is False


def test_ac_con_07_submit_is_idempotent_on_reordered_retry_and_rejects_mismatch(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)

    attempt_id = _start_triad_attempt(session, world)
    session.close_early(attempt_id)

    original = _make_triad_evaluation(
        attempt_id=attempt_id,
        assessment_id=world["timed_asmt"],
        obj_1=world["obj_1"],
        obj_2=world["obj_2"],
    )
    created = eval_svc.submit(attempt_id, original)
    assert created["attempt_id"] == attempt_id
    assert created["assessment_id"] == world["timed_asmt"]
    assert created["idempotent"] is False
    assert created["evaluation_id"]
    assert created["created_at"] == clocks.wall_iso

    # Reordered criterion_results must succeed idempotently with same evaluation_id.
    clocks.wall_iso = "2026-12-26T07:05:00Z"
    reordered = copy.deepcopy(original)
    reordered["criterion_results"] = list(reversed(reordered["criterion_results"]))
    retried = eval_svc.submit(attempt_id, reordered)
    assert retried["evaluation_id"] == created["evaluation_id"]
    assert retried["attempt_id"] == attempt_id
    assert retried["assessment_id"] == world["timed_asmt"]
    assert retried["idempotent"] is True
    assert retried["created_at"] == created["created_at"]

    # Differing attainment must fail closed with CONFLICT_EVALUATION_MISMATCH (8).
    diff_attainment = copy.deepcopy(original)
    diff_attainment["criterion_results"][0]["attainment"] = "PARTIAL"
    with pytest.raises(IpcDomainError) as att_exc:
        eval_svc.submit(attempt_id, diff_attainment)
    assert att_exc.value.code == "CONFLICT_EVALUATION_MISMATCH"
    assert att_exc.value.exit_code == 8

    # Differing debrief probe must fail closed with CONFLICT_EVALUATION_MISMATCH (8).
    diff_probe = copy.deepcopy(original)
    diff_probe["criterion_results"][0]["debrief_probes"] = ["Different follow-up probe."]
    with pytest.raises(IpcDomainError) as probe_exc:
        eval_svc.submit(attempt_id, diff_probe)
    assert probe_exc.value.code == "CONFLICT_EVALUATION_MISMATCH"
    assert probe_exc.value.exit_code == 8

    rows = _get_evaluation_rows(db_conn, attempt_id)
    assert len(rows) == 1
    assert rows[0]["evaluation_id"] == created["evaluation_id"]
    assert rows[0]["evaluation"]["criterion_results"][0]["attainment"] == "COMPLETE"


def _make_completed_evaluation(
    *,
    attempt_id: str,
    assessment_id: str,
    obj_1: str,
    obj_2: str,
) -> dict[str, Any]:
    """Build a valid Evaluation matching a COMPLETED attempt (all SUBMITTED)."""
    return {
        "attempt_id": attempt_id,
        "assessment_id": assessment_id,
        "schema_version": 1,
        "criterion_results": [
            {
                "criterion_id": "c1",
                "question_id": "q1",
                "objective_id": obj_1,
                "response_status": "SUBMITTED",
                "attainment": "COMPLETE",
                "draft_provenance_disclosed": False,
                "failure_mode": None,
                "misconception_hypothesis": None,
                "confidence": 0.9,
                "debrief_probes": ["Probe retry behavior."],
            },
            {
                "criterion_id": "c2",
                "question_id": "q2",
                "objective_id": obj_2,
                "response_status": "SUBMITTED",
                "attainment": "COMPLETE",
                "draft_provenance_disclosed": False,
                "failure_mode": None,
                "misconception_hypothesis": None,
                "confidence": 0.8,
                "debrief_probes": ["Verify PUT semantics."],
            },
            {
                "criterion_id": "c3",
                "question_id": "q3",
                "objective_id": obj_1,
                "response_status": "SUBMITTED",
                "attainment": "PARTIAL",
                "draft_provenance_disclosed": False,
                "failure_mode": "LOGICAL",
                "misconception_hypothesis": "Overgeneralized POST idempotency.",
                "confidence": 0.7,
                "debrief_probes": ["Contrast duplicate POST vs PUT."],
            },
        ],
    }


def _open_file_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    configure_connection(conn)
    return conn


def _count_evaluations(db_path: Path, attempt_id: str) -> int:
    conn = _open_file_db(db_path)
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM evaluations WHERE attempt_id = ?",
            (attempt_id,),
        ).fetchone()
        assert row is not None
        return int(row[0])
    finally:
        conn.close()


def _count_active_attempts(db_path: Path) -> int:
    conn = _open_file_db(db_path)
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM attempts WHERE status = 'ACTIVE'",
        ).fetchone()
        assert row is not None
        return int(row[0])
    finally:
        conn.close()


def _prepare_concurrent_terminal_db(tmp_path: Path) -> tuple[Path, dict[str, str], str]:
    db_path = tmp_path / "lms.db"
    setup_clocks = _FakeClocks()
    conn = _open_file_db(db_path)
    try:
        apply_migrations(conn)
        world = _seed_world(conn, setup_clocks)
        session = _make_session_service(conn, clocks=setup_clocks)
        attempt_id = _start_triad_attempt(session, world)
        session.close_early(attempt_id)
        return db_path, world, attempt_id
    finally:
        conn.close()


def test_cr07_concurrent_identical_submit_is_idempotent(tmp_path: Path) -> None:
    db_path, world, attempt_id = _prepare_concurrent_terminal_db(tmp_path)
    payload_a = _make_triad_evaluation(
        attempt_id=attempt_id,
        assessment_id=world["timed_asmt"],
        obj_1=world["obj_1"],
        obj_2=world["obj_2"],
    )
    payload_b = copy.deepcopy(payload_a)
    payload_b["criterion_results"] = list(reversed(payload_b["criterion_results"]))

    barrier = threading.Barrier(2)
    results: list[dict[str, Any] | None] = [None, None]
    errors: list[BaseException | None] = [None, None]

    def worker(slot: int, payload: dict[str, Any], wall_iso: str) -> None:
        conn = _open_file_db(db_path)
        try:
            clocks = _FakeClocks(wall_iso=wall_iso)
            session = _make_session_service(conn, clocks=clocks)
            eval_svc = _make_evaluation_service(conn, session, clocks=clocks)
            barrier.wait(timeout=5.0)
            results[slot] = eval_svc.submit(attempt_id, payload)
        except BaseException as exc:  # pragma: no cover - captured for assertion
            errors[slot] = exc
        finally:
            conn.close()

    t1 = threading.Thread(target=worker, args=(0, payload_a, "2026-12-26T07:02:00Z"))
    t2 = threading.Thread(target=worker, args=(1, payload_b, "2026-12-26T07:02:01Z"))
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)
    assert not t1.is_alive() and not t2.is_alive()
    assert errors == [None, None]
    assert results[0] is not None and results[1] is not None

    flags = sorted(bool(r["idempotent"]) for r in results if r is not None)
    assert flags == [False, True]
    assert results[0]["evaluation_id"] == results[1]["evaluation_id"]
    assert _count_evaluations(db_path, attempt_id) == 1


def test_cr07_concurrent_differing_submit_conflicts(tmp_path: Path) -> None:
    db_path, world, attempt_id = _prepare_concurrent_terminal_db(tmp_path)
    payload_a = _make_triad_evaluation(
        attempt_id=attempt_id,
        assessment_id=world["timed_asmt"],
        obj_1=world["obj_1"],
        obj_2=world["obj_2"],
    )
    payload_b = copy.deepcopy(payload_a)
    payload_b["criterion_results"][0]["attainment"] = "PARTIAL"

    barrier = threading.Barrier(2)
    results: list[dict[str, Any] | None] = [None, None]
    errors: list[BaseException | None] = [None, None]

    def worker(slot: int, payload: dict[str, Any], wall_iso: str) -> None:
        conn = _open_file_db(db_path)
        try:
            clocks = _FakeClocks(wall_iso=wall_iso)
            session = _make_session_service(conn, clocks=clocks)
            eval_svc = _make_evaluation_service(conn, session, clocks=clocks)
            barrier.wait(timeout=5.0)
            results[slot] = eval_svc.submit(attempt_id, payload)
        except BaseException as exc:
            errors[slot] = exc
        finally:
            conn.close()

    t1 = threading.Thread(target=worker, args=(0, payload_a, "2026-12-26T07:02:00Z"))
    t2 = threading.Thread(target=worker, args=(1, payload_b, "2026-12-26T07:02:01Z"))
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)
    assert not t1.is_alive() and not t2.is_alive()

    successes = [r for r in results if r is not None]
    failures = [e for e in errors if e is not None]
    assert len(successes) == 1
    assert successes[0]["idempotent"] is False
    assert len(failures) == 1
    assert isinstance(failures[0], IpcDomainError)
    assert failures[0].code == "CONFLICT_EVALUATION_MISMATCH"
    assert failures[0].exit_code == 8
    assert _count_evaluations(db_path, attempt_id) == 1


def test_cr08_concurrent_session_start_enforces_single_active(tmp_path: Path) -> None:
    db_path = tmp_path / "lms.db"
    setup_clocks = _FakeClocks()
    conn = _open_file_db(db_path)
    try:
        apply_migrations(conn)
        world = _seed_world(conn, setup_clocks)
    finally:
        conn.close()

    barrier = threading.Barrier(2)
    results: list[dict[str, Any] | None] = [None, None]
    errors: list[BaseException | None] = [None, None]

    def worker(slot: int, assessment_id: str, workspace_id: str) -> None:
        worker_conn = _open_file_db(db_path)
        try:
            clocks = _FakeClocks()
            session = _make_session_service(worker_conn, clocks=clocks)
            barrier.wait(timeout=5.0)
            results[slot] = session.start(assessment_id, workspace_id)
        except BaseException as exc:
            errors[slot] = exc
        finally:
            worker_conn.close()

    t1 = threading.Thread(target=worker, args=(0, world["timed_asmt"], world["ws_alpha"]))
    t2 = threading.Thread(target=worker, args=(1, world["untimed_asmt"], world["ws_beta"]))
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)
    assert not t1.is_alive() and not t2.is_alive()

    successes = [r for r in results if r is not None]
    failures = [e for e in errors if e is not None]
    assert len(successes) == 1
    assert successes[0]["status"] == "ACTIVE"
    assert len(failures) == 1
    assert isinstance(failures[0], IpcDomainError)
    assert failures[0].code == "ACTIVE_SESSION_EXISTS"
    assert failures[0].exit_code == 6
    assert _count_active_attempts(db_path) == 1


@pytest.mark.parametrize("equal_payload", [True, False])
def test_cr07_submit_integrity_error_fallback_handles_equal_and_mismatch(
    tmp_path: Path,
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    equal_payload: bool,
) -> None:
    db_path = tmp_path / "lms.db"
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)

    attempt_id = _start_triad_attempt(session, world)
    session.close_early(attempt_id)

    submitted = _make_triad_evaluation(
        attempt_id=attempt_id,
        assessment_id=world["timed_asmt"],
        obj_1=world["obj_1"],
        obj_2=world["obj_2"],
    )
    competing = copy.deepcopy(submitted)
    if equal_payload:
        competing["criterion_results"] = list(reversed(competing["criterion_results"]))
    else:
        competing["criterion_results"][0]["attainment"] = "PARTIAL"

    orig_insert = queries.insert_evaluation

    def racing_insert(conn: sqlite3.Connection, **kwargs: Any) -> None:
        # Release the active write transaction so a separate connection can commit the winner.
        if conn.in_transaction:
            conn.rollback()
        other_conn = _open_file_db(db_path)
        try:
            orig_insert(
                other_conn,
                evaluation_id="eval-winner",
                attempt_id=attempt_id,
                assessment_id=world["timed_asmt"],
                evaluation_json=json.dumps(competing),
                created_at="2026-12-26T07:03:00Z",
            )
            other_conn.commit()
        finally:
            other_conn.close()
        raise sqlite3.IntegrityError("UNIQUE constraint failed: evaluations.attempt_id")

    monkeypatch.setattr(queries, "insert_evaluation", racing_insert)

    if equal_payload:
        result = eval_svc.submit(attempt_id, submitted)
        assert result["evaluation_id"] == "eval-winner"
        assert result["attempt_id"] == attempt_id
        assert result["assessment_id"] == world["timed_asmt"]
        assert result["idempotent"] is True
        assert result["created_at"] == "2026-12-26T07:03:00Z"
    else:
        with pytest.raises(IpcDomainError) as exc_info:
            eval_svc.submit(attempt_id, submitted)
        assert exc_info.value.code == "CONFLICT_EVALUATION_MISMATCH"
        assert exc_info.value.exit_code == 8


@pytest.mark.parametrize(
    ("column", "operation", "corrupt_json"),
    [
        ("questionnaire_json", "fetch", "{not-json"),
        ("questionnaire_json", "fetch", '{"schema_version": 2}'),
        ("questionnaire_json", "fetch", '{"schema_version": 1}'),
        ("rubric_json", "fetch", "{not-json"),
        ("rubric_json", "fetch", '{"schema_version": 2}'),
        ("rubric_json", "fetch", '{"schema_version": 1}'),
        ("rubric_json", "submit", "{not-json"),
        ("rubric_json", "submit", '{"schema_version": 2}'),
        ("payload_json", "fetch", "{not-json"),
        ("evaluation_json", "submit", "{not-json"),
        ("evaluation_json", "submit", '{"schema_version": 2}'),
        ("evaluation_json", "submit", '{"schema_version": 1}'),
    ],
)
def test_cr09_corrupt_stored_json_raises_corrupt_exit_12(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
    column: str,
    operation: str,
    corrupt_json: str,
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)

    attempt_id = _start_triad_attempt(session, world)
    session.close_early(attempt_id)
    payload = _make_triad_evaluation(
        attempt_id=attempt_id,
        assessment_id=world["timed_asmt"],
        obj_1=world["obj_1"],
        obj_2=world["obj_2"],
    )

    if column == "questionnaire_json":
        db_conn.execute(
            "UPDATE assessments SET questionnaire_json = ? WHERE assessment_id = ?",
            (corrupt_json, world["timed_asmt"]),
        )
    elif column == "rubric_json":
        db_conn.execute(
            "UPDATE assessments SET rubric_json = ? WHERE assessment_id = ?",
            (corrupt_json, world["timed_asmt"]),
        )
    elif column == "payload_json":
        db_conn.execute(
            "UPDATE attempt_responses SET payload_json = ? "
            "WHERE attempt_id = ? AND question_id = ?",
            (corrupt_json, attempt_id, "q1"),
        )
    elif column == "evaluation_json":
        db_conn.execute(
            """
            INSERT INTO evaluations (
                evaluation_id, attempt_id, assessment_id, evaluation_json, created_at
            )
            VALUES (?, ?, ?, ?, ?)
            """,
            ("eval-corrupt", attempt_id, world["timed_asmt"], corrupt_json, clocks.wall_iso),
        )
    db_conn.commit()

    with pytest.raises(IpcDomainError) as exc_info:
        if operation == "fetch":
            eval_svc.fetch(attempt_id)
        else:
            eval_svc.submit(attempt_id, payload)
    assert exc_info.value.code == "CORRUPT"
    assert exc_info.value.exit_code == 12


def test_cr10_missing_response_row_is_consistent_as_unanswered_in_fetch_and_submit(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)

    attempt_id = _start_triad_attempt(session, world)
    session.close_early(attempt_id)
    db_conn.execute(
        "DELETE FROM attempt_responses WHERE attempt_id = ? AND question_id = ?",
        (attempt_id, "q3"),
    )
    db_conn.commit()

    bundle = eval_svc.fetch(attempt_id)
    by_question = {resp["question_id"]: resp for resp in bundle["attempt"]["responses"]}
    assert by_question["q3"]["response_status"] == "UNANSWERED"
    assert by_question["q3"]["payload"] is None

    payload = _make_triad_evaluation(
        attempt_id=attempt_id,
        assessment_id=world["timed_asmt"],
        obj_1=world["obj_1"],
        obj_2=world["obj_2"],
    )
    result = eval_svc.submit(attempt_id, payload)
    assert result["attempt_id"] == attempt_id
    assert result["idempotent"] is False


@pytest.mark.parametrize("bad_version", [0, "1", True, _OMIT])
def test_cr17_submit_rejects_invalid_schema_version_exit_3(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
    bad_version: Any,
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)

    attempt_id = _start_triad_attempt(session, world)
    session.close_early(attempt_id)
    payload = _make_triad_evaluation(
        attempt_id=attempt_id,
        assessment_id=world["timed_asmt"],
        obj_1=world["obj_1"],
        obj_2=world["obj_2"],
    )
    if bad_version is _OMIT:
        del payload["schema_version"]
    else:
        payload["schema_version"] = bad_version

    with pytest.raises(IpcDomainError) as exc_info:
        eval_svc.submit(attempt_id, payload)
    assert exc_info.value.code == "UNSUPPORTED_SCHEMA_VERSION"
    assert exc_info.value.exit_code == 3
    assert _get_evaluation_rows(db_conn, attempt_id) == []


@pytest.mark.parametrize(
    ("confidence", "expected_valid"),
    [
        (-0.01, False),
        (0.0, True),
        (1.0, True),
        (1.01, False),
    ],
)
def test_cr17_submit_confidence_boundaries(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
    confidence: float,
    expected_valid: bool,
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)

    attempt_id = _start_triad_attempt(session, world)
    session.close_early(attempt_id)
    payload = _make_triad_evaluation(
        attempt_id=attempt_id,
        assessment_id=world["timed_asmt"],
        obj_1=world["obj_1"],
        obj_2=world["obj_2"],
    )
    payload["criterion_results"][0]["confidence"] = confidence

    if expected_valid:
        result = eval_svc.submit(attempt_id, payload)
        assert result["attempt_id"] == attempt_id
        assert result["idempotent"] is False
    else:
        with pytest.raises(IpcDomainError) as exc_info:
            eval_svc.submit(attempt_id, payload)
        assert exc_info.value.code == "VALIDATION_ERROR"
        assert exc_info.value.exit_code == 2
        assert _get_evaluation_rows(db_conn, attempt_id) == []


def test_cr17_submit_rejects_duplicate_criterion_id(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)

    attempt_id = _start_triad_attempt(session, world)
    session.close_early(attempt_id)
    payload = _make_triad_evaluation(
        attempt_id=attempt_id,
        assessment_id=world["timed_asmt"],
        obj_1=world["obj_1"],
        obj_2=world["obj_2"],
    )
    payload["criterion_results"].append(copy.deepcopy(payload["criterion_results"][0]))

    with pytest.raises(IpcDomainError) as exc_info:
        eval_svc.submit(attempt_id, payload)
    assert exc_info.value.code == "VALIDATION_ERROR"
    assert exc_info.value.exit_code == 2
    assert _get_evaluation_rows(db_conn, attempt_id) == []


@pytest.mark.parametrize(
    ("criterion_index", "overrides"),
    [
        (2, {"attainment": "INSUFFICIENT"}),
        (2, {"failure_mode": "OMISSION"}),
        (2, {"misconception_hypothesis": "Guessed from silence."}),
        (2, {"draft_provenance_disclosed": True}),
        (1, {"draft_provenance_disclosed": False}),
        (1, {"attainment": "NO_EVIDENCE"}),
        (0, {"draft_provenance_disclosed": True}),
    ],
    ids=[
        "unanswered_non_no_evidence",
        "unanswered_with_failure_mode",
        "unanswered_with_misconception",
        "unanswered_draft_disclosed_true",
        "draft_disclosed_false",
        "draft_no_evidence",
        "submitted_draft_disclosed_true",
    ],
)
def test_cr17_submit_evidence_first_negative_matrix(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
    criterion_index: int,
    overrides: dict[str, Any],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)

    attempt_id = _start_triad_attempt(session, world)
    session.close_early(attempt_id)
    payload = _make_triad_evaluation(
        attempt_id=attempt_id,
        assessment_id=world["timed_asmt"],
        obj_1=world["obj_1"],
        obj_2=world["obj_2"],
    )
    payload["criterion_results"][criterion_index].update(overrides)

    with pytest.raises(IpcDomainError) as exc_info:
        eval_svc.submit(attempt_id, payload)
    assert exc_info.value.code == "VALIDATION_ERROR"
    assert exc_info.value.exit_code == 2
    assert _get_evaluation_rows(db_conn, attempt_id) == []


def test_cr17_submit_on_completed_attempt_succeeds(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)

    started = session.start(world["untimed_asmt"], world["ws_beta"])
    attempt_id: str = started["attempt_id"]
    session.submit_response(attempt_id, "q1", "Idempotent.")
    session.submit_response(attempt_id, "q2", ["get", "put"])
    session.submit_response(attempt_id, "q3", "PUT vs POST.")
    session.complete_attempt(attempt_id)

    payload = _make_completed_evaluation(
        attempt_id=attempt_id,
        assessment_id=world["untimed_asmt"],
        obj_1=world["obj_1"],
        obj_2=world["obj_2"],
    )
    result = eval_svc.submit(attempt_id, payload)
    assert result["attempt_id"] == attempt_id
    assert result["assessment_id"] == world["untimed_asmt"]
    assert result["idempotent"] is False
    assert len(_get_evaluation_rows(db_conn, attempt_id)) == 1


def test_cr21_validate_evaluation_exported_from_schemas() -> None:
    valid_payload = _make_triad_evaluation(
        attempt_id="att-1",
        assessment_id="asmt-1",
        obj_1="obj-1",
        obj_2="obj-2",
    )
    validated = validate_evaluation(valid_payload)
    assert isinstance(validated, Evaluation)
    assert validated.attempt_id == "att-1"
    assert validated.schema_version == 1

    for bad_version in (0, 2, "1", True, _OMIT):
        bad_payload = copy.deepcopy(valid_payload)
        if bad_version is _OMIT:
            del bad_payload["schema_version"]
        else:
            bad_payload["schema_version"] = bad_version
        with pytest.raises(UnsupportedSchemaVersionError):
            validate_evaluation(bad_payload)

    with pytest.raises(ValidationError):
        validate_evaluation("not-a-mapping")

    extra_field = {**copy.deepcopy(valid_payload), "extra_key": 123}
    with pytest.raises(ValidationError):
        validate_evaluation(extra_field)

    bad_evidence = copy.deepcopy(valid_payload)
    bad_evidence["criterion_results"][0]["attainment"] = "NO_EVIDENCE"
    with pytest.raises(ValidationError):
        validate_evaluation(bad_evidence)
