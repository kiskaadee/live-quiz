"""Red TDD tests for EvaluationService rubric gating, 4-way alignment, and idempotency."""

from __future__ import annotations

import copy
import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from live_quiz.ipc.errors import IpcDomainError
from live_quiz.ipc.protocol import IpcRequest
from live_quiz.schemas.contracts import Attempt, Rubric
from live_quiz.services.core import CoreService
from live_quiz.services.session import SessionService
from live_quiz.store.migrations import apply_migrations
from live_quiz.store.schema import configure_connection

_NS_PER_SECOND = 1_000_000_000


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
) -> Any:
    # Lazy import keeps pytest collection green during the Red phase.
    from live_quiz.services.evaluation import EvaluationService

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


@pytest.fixture()
def world(db_conn: sqlite3.Connection, clocks: _FakeClocks) -> dict[str, str]:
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


def test_ac_sec_01_fetch_blocked_while_non_terminal_and_unblocked_on_terminal_states(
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


def test_ac_con_06_submit_rejects_schema_lifecycle_and_4way_alignment_errors(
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
