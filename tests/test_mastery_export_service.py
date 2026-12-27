"""Tests for MasteryService canonical read purity and ExportService attempt bundles."""

from __future__ import annotations

import copy
import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal, cast

import pytest

from live_quiz.ipc.errors import IpcDomainError
from live_quiz.ipc.protocol import IpcRequest
from live_quiz.schemas.contracts import Attempt, Evaluation
from live_quiz.services.core import CoreService
from live_quiz.services.evaluation import EvaluationService
from live_quiz.services.export import ExportService
from live_quiz.services.interaction import InteractionService
from live_quiz.services.mastery import MasteryService
from live_quiz.services.session import SessionService
from live_quiz.store import queries
from live_quiz.store.migrations import apply_migrations
from live_quiz.store.schema import configure_connection

_NS_PER_SECOND = 1_000_000_000


class _FakeClocks:
    """Deterministic monotonic (ns) and UTC wall-clock ISO-8601 clocks."""

    def __init__(self, *, mono_ns: int = 1_000_000_000, wall_iso: str = "2026-12-27T01:00:00Z"):
        self.mono_ns = mono_ns
        self.wall_iso = wall_iso

    def monotonic(self) -> int:
        return self.mono_ns

    def wall(self) -> str:
        return self.wall_iso


def _open_file_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    configure_connection(conn)
    return conn


def _make_session_service(conn: sqlite3.Connection, *, clocks: _FakeClocks) -> SessionService:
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


def _make_interaction_service(
    conn: sqlite3.Connection,
    session_service: SessionService,
    *,
    clocks: _FakeClocks,
) -> InteractionService:
    return InteractionService(conn, session_service, wall_clock=clocks.wall)


def _make_mastery_service(
    conn: sqlite3.Connection,
    session_service: SessionService,
) -> MasteryService:
    return MasteryService(conn, session_service)


def _make_export_service(
    conn: sqlite3.Connection,
    session_service: SessionService,
) -> ExportService:
    return ExportService(conn, session_service)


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


def _criterion_result(
    *,
    criterion_id: str,
    question_id: str,
    objective_id: str,
    attainment: str,
    response_status: str | None = None,
) -> dict[str, Any]:
    if response_status is None:
        status = "UNANSWERED" if attainment == "NO_EVIDENCE" else "SUBMITTED"
    else:
        status = response_status
    is_draft = status == "DRAFT"
    has_gap = attainment in ("PARTIAL", "INSUFFICIENT")
    return {
        "criterion_id": criterion_id,
        "question_id": question_id,
        "objective_id": objective_id,
        "response_status": status,
        "attainment": attainment,
        "draft_provenance_disclosed": is_draft,
        "failure_mode": "CONCEPTUAL" if has_gap else None,
        "misconception_hypothesis": "Needs deeper reasoning." if has_gap else None,
        "confidence": None if attainment == "NO_EVIDENCE" else 0.8,
        "debrief_probes": [f"Probe {criterion_id}."],
    }


def _make_evaluation_payload(
    *,
    attempt_id: str,
    assessment_id: str,
    obj_1: str,
    obj_2: str,
    c1: tuple[str, str] = ("COMPLETE", "SUBMITTED"),
    c2: tuple[str, str] = ("PARTIAL", "DRAFT"),
    c3: tuple[str, str] = ("NO_EVIDENCE", "UNANSWERED"),
) -> dict[str, Any]:
    return {
        "attempt_id": attempt_id,
        "assessment_id": assessment_id,
        "schema_version": 1,
        "criterion_results": [
            _criterion_result(
                criterion_id="c1",
                question_id="q1",
                objective_id=obj_1,
                attainment=c1[0],
                response_status=c1[1],
            ),
            _criterion_result(
                criterion_id="c2",
                question_id="q2",
                objective_id=obj_2,
                attainment=c2[0],
                response_status=c2[1],
            ),
            _criterion_result(
                criterion_id="c3",
                question_id="q3",
                objective_id=obj_1,
                attainment=c3[0],
                response_status=c3[1],
            ),
        ],
    }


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
def db_conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    conn = _open_file_db(tmp_path / "lms.db")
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
    # q3 remains UNANSWERED.
    return attempt_id


def _create_closed_attempt(
    session: SessionService,
    world: dict[str, str],
    *,
    assessment_key: str = "timed_asmt",
    workspace_key: str = "ws_alpha",
) -> str:
    attempt_id = _start_triad_attempt(
        session,
        world,
        assessment_key=assessment_key,
        workspace_key=workspace_key,
    )
    session.close_early(attempt_id)
    return attempt_id


def _create_evaluated_attempt(
    session: SessionService,
    eval_svc: EvaluationService,
    world: dict[str, str],
    *,
    assessment_key: str = "timed_asmt",
    workspace_key: str = "ws_alpha",
    submit_all: bool = False,
    c1: tuple[str, str] = ("COMPLETE", "SUBMITTED"),
    c2: tuple[str, str] = ("PARTIAL", "DRAFT"),
    c3: tuple[str, str] = ("NO_EVIDENCE", "UNANSWERED"),
) -> tuple[str, dict[str, Any]]:
    started = session.start(world[assessment_key], world[workspace_key])
    attempt_id: str = started["attempt_id"]
    session.submit_response(attempt_id, "q1", "Repeating PUT leaves state unchanged.")
    if submit_all:
        session.submit_response(attempt_id, "q2", ["get", "put"])
        session.submit_response(attempt_id, "q3", "PUT is idempotent; POST is generally not.")
    else:
        session.autosave_response(attempt_id, "q2", ["get"])
        # q3 remains UNANSWERED.
    session.close_early(attempt_id)

    payload = _make_evaluation_payload(
        attempt_id=attempt_id,
        assessment_id=world[assessment_key],
        obj_1=world["obj_1"],
        obj_2=world["obj_2"],
        c1=c1,
        c2=c2,
        c3=c3,
    )
    eval_svc.submit(attempt_id, payload)
    return attempt_id, payload


def _get_consolidation_row(conn: sqlite3.Connection, attempt_id: str) -> dict[str, str]:
    row = conn.execute(
        """
        SELECT consolidation_id, evaluation_id, consolidated_at
        FROM consolidated_interactions
        WHERE attempt_id = ?
        """,
        (attempt_id,),
    ).fetchone()
    assert row is not None
    return {
        "consolidation_id": str(row[0]),
        "evaluation_id": str(row[1]),
        "consolidated_at": str(row[2]),
    }


def _collect_keys(value: Any) -> set[str]:
    keys: set[str] = set()
    if isinstance(value, dict):
        for key, nested in cast(dict[Any, Any], value).items():
            keys.add(str(key))
            keys.update(_collect_keys(nested))
    elif isinstance(value, list):
        for item in cast(list[Any], value):
            keys.update(_collect_keys(item))
    return keys


# --- 1. MasteryService ---


def test_mastery_triggers_lazy_deadline_admission_for_expired_active_attempt(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    mastery_svc = _make_mastery_service(db_conn, session)

    attempt_id = _start_triad_attempt(session, world)
    clocks.mono_ns += 65 * _NS_PER_SECOND
    clocks.wall_iso = "2026-12-27T01:01:05Z"

    result = mastery_svc.query(scope="workspace", workspace_id=world["ws_alpha"])
    assert result == {
        "scope": "workspace",
        "workspace_id": world["ws_alpha"],
        "objectives": [],
    }

    status_row = db_conn.execute(
        "SELECT status FROM attempts WHERE attempt_id = ?",
        (attempt_id,),
    ).fetchone()
    assert status_row is not None and status_row[0] == "TIMED_OUT"


def test_mastery_ac_per_01_excludes_open_abandoned_and_observations(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    core = CoreService(db_conn, clock=clocks.wall)
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)
    mastery_svc = _make_mastery_service(db_conn, session)

    # OPEN awaiting_evaluation
    _create_closed_attempt(session, world)

    # OPEN awaiting_debrief
    _create_evaluated_attempt(session, eval_svc, world)

    # ABANDONED pre-evaluation
    abandoned_pre = _create_closed_attempt(session, world)
    interaction_svc.abandon(abandoned_pre, reason="Deferred indefinitely")

    # ABANDONED post-evaluation
    abandoned_post, _ = _create_evaluated_attempt(
        session,
        eval_svc,
        world,
        assessment_key="untimed_asmt",
        workspace_key="ws_beta",
    )
    interaction_svc.abandon(abandoned_post, reason="Skipping debrief")

    # Standalone observations across all kinds
    for kind in ("INTRODUCED", "EXPLORED", "PRACTICED"):
        core.dispatch(
            IpcRequest(
                method="observe",
                params={
                    "workspace_id": world["ws_alpha"],
                    "objective_id": world["obj_1"],
                    "kind": kind,
                    "note": f"Observed {kind}.",
                },
            )
        )

    # Consolidated control attempt in ws_beta proves mastery still surfaces valid records.
    control_id, _ = _create_evaluated_attempt(
        session,
        eval_svc,
        world,
        assessment_key="untimed_asmt",
        workspace_key="ws_beta",
    )
    interaction_svc.consolidate(control_id)

    assert mastery_svc.query(scope="workspace", workspace_id=world["ws_alpha"]) == {
        "scope": "workspace",
        "workspace_id": world["ws_alpha"],
        "objectives": [],
    }
    beta_result = mastery_svc.query(scope="workspace", workspace_id=world["ws_beta"])
    assert len(beta_result["objectives"]) == 2
    assert all(obj["consolidated_attempt_count"] == 1 for obj in beta_result["objectives"])
    all_result = mastery_svc.query(scope="all", workspace_id=None)
    assert len(all_result["objectives"]) == 2
    assert all(
        [e["attempt_id"] for e in obj["evidence_history"]] == [control_id]
        for obj in all_result["objectives"]
    )


def test_mastery_multi_attempt_chronological_history_and_latest_attainment(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)
    mastery_svc = _make_mastery_service(db_conn, session)

    # First consolidated attempt: obj_1 -> PARTIAL (COMPLETE + NO_EVIDENCE), obj_2 -> PARTIAL
    att_1, _ = _create_evaluated_attempt(session, eval_svc, world)
    clocks.wall_iso = "2026-12-27T01:10:00Z"
    interaction_svc.consolidate(att_1)
    cons_1 = _get_consolidation_row(db_conn, att_1)

    # Second consolidated attempt: obj_1 -> COMPLETE, obj_2 -> COMPLETE
    clocks.wall_iso = "2026-12-27T02:00:00Z"
    att_2, _ = _create_evaluated_attempt(
        session,
        eval_svc,
        world,
        submit_all=True,
        c1=("COMPLETE", "SUBMITTED"),
        c2=("COMPLETE", "SUBMITTED"),
        c3=("COMPLETE", "SUBMITTED"),
    )
    clocks.wall_iso = "2026-12-27T02:20:00Z"
    interaction_svc.consolidate(att_2)
    cons_2 = _get_consolidation_row(db_conn, att_2)

    result = mastery_svc.query(scope="workspace", workspace_id=world["ws_alpha"])
    assert result["scope"] == "workspace"
    assert result["workspace_id"] == world["ws_alpha"]
    assert [o["objective_id"] for o in result["objectives"]] == sorted(
        [world["obj_1"], world["obj_2"]]
    )

    by_obj = {item["objective_id"]: item for item in result["objectives"]}
    obj_2_entry = by_obj[world["obj_2"]]
    assert obj_2_entry["consolidated_attempt_count"] == 2
    assert obj_2_entry["latest_attainment"] == "COMPLETE"

    obj_1_entry = by_obj[world["obj_1"]]
    assert obj_1_entry["objective_title"] == "Explain HTTP idempotency"
    assert obj_1_entry["consolidated_attempt_count"] == 2
    assert obj_1_entry["latest_attainment"] == "COMPLETE"
    assert obj_1_entry["latest_consolidated_at"] == "2026-12-27T02:20:00Z"

    history = obj_1_entry["evidence_history"]
    assert len(history) == 2
    assert history[0]["consolidation_id"] == cons_1["consolidation_id"]
    assert history[0]["attempt_id"] == att_1
    assert history[0]["assessment_id"] == world["timed_asmt"]
    assert history[0]["workspace_id"] == world["ws_alpha"]
    assert history[0]["evaluation_id"] == cons_1["evaluation_id"]
    assert history[0]["consolidated_at"] == "2026-12-27T01:10:00Z"
    assert history[0]["attainment"] == "PARTIAL"
    assert isinstance(history[0]["rationale"], str) and history[0]["rationale"].strip()

    assert history[1]["consolidation_id"] == cons_2["consolidation_id"]
    assert history[1]["attempt_id"] == att_2
    assert history[1]["assessment_id"] == world["timed_asmt"]
    assert history[1]["workspace_id"] == world["ws_alpha"]
    assert history[1]["evaluation_id"] == cons_2["evaluation_id"]
    assert history[1]["consolidated_at"] == "2026-12-27T02:20:00Z"
    assert history[1]["attainment"] == "COMPLETE"
    assert isinstance(history[1]["rationale"], str) and history[1]["rationale"].strip()


def test_mastery_downward_attainment_regression(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)
    mastery_svc = _make_mastery_service(db_conn, session)

    att_1, _ = _create_evaluated_attempt(
        session,
        eval_svc,
        world,
        submit_all=True,
        c1=("COMPLETE", "SUBMITTED"),
        c2=("COMPLETE", "SUBMITTED"),
        c3=("COMPLETE", "SUBMITTED"),
    )
    clocks.wall_iso = "2026-12-27T01:10:00Z"
    interaction_svc.consolidate(att_1)

    clocks.wall_iso = "2026-12-27T02:00:00Z"
    att_2, _ = _create_evaluated_attempt(session, eval_svc, world)
    clocks.wall_iso = "2026-12-27T02:20:00Z"
    interaction_svc.consolidate(att_2)

    result = mastery_svc.query(
        scope="workspace",
        workspace_id=world["ws_alpha"],
        objective_id=world["obj_1"],
    )
    entry = result["objectives"][0]
    assert entry["consolidated_attempt_count"] == 2
    assert entry["latest_attainment"] == "PARTIAL"
    assert [h["attainment"] for h in entry["evidence_history"]] == ["COMPLETE", "PARTIAL"]


def test_mastery_same_timestamp_tie_breaks_by_consolidation_id(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)
    mastery_svc = _make_mastery_service(db_conn, session)

    att_1, _ = _create_evaluated_attempt(
        session,
        eval_svc,
        world,
        submit_all=True,
        c1=("COMPLETE", "SUBMITTED"),
        c2=("COMPLETE", "SUBMITTED"),
        c3=("COMPLETE", "SUBMITTED"),
    )
    att_2, _ = _create_evaluated_attempt(session, eval_svc, world)
    clocks.wall_iso = "2026-12-27T03:00:00Z"
    interaction_svc.consolidate(att_1)
    interaction_svc.consolidate(att_2)

    cons_1 = _get_consolidation_row(db_conn, att_1)["consolidation_id"]
    cons_2 = _get_consolidation_row(db_conn, att_2)["consolidation_id"]
    # Disable FKs briefly to rewrite primary/foreign consolidation_id deterministically.
    db_conn.execute("PRAGMA foreign_keys = OFF")
    try:
        db_conn.execute(
            "UPDATE consolidated_interactions SET consolidation_id = 'cons-a' "
            "WHERE consolidation_id = ?",
            (cons_1,),
        )
        db_conn.execute(
            "UPDATE consolidated_objective_evidence SET consolidation_id = 'cons-a' "
            "WHERE consolidation_id = ?",
            (cons_1,),
        )
        db_conn.execute(
            "UPDATE consolidated_interactions SET consolidation_id = 'cons-b' "
            "WHERE consolidation_id = ?",
            (cons_2,),
        )
        db_conn.execute(
            "UPDATE consolidated_objective_evidence SET consolidation_id = 'cons-b' "
            "WHERE consolidation_id = ?",
            (cons_2,),
        )
        db_conn.commit()
    finally:
        db_conn.execute("PRAGMA foreign_keys = ON")

    result = mastery_svc.query(
        scope="workspace",
        workspace_id=world["ws_alpha"],
        objective_id=world["obj_1"],
    )
    entry = result["objectives"][0]
    assert [h["consolidation_id"] for h in entry["evidence_history"]] == ["cons-a", "cons-b"]
    assert entry["latest_attainment"] == "PARTIAL"


def test_mastery_sorts_mixed_whole_and_fractional_second_timestamps(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)
    mastery_svc = _make_mastery_service(db_conn, session)

    att_whole, _ = _create_evaluated_attempt(
        session,
        eval_svc,
        world,
        submit_all=True,
        c1=("COMPLETE", "SUBMITTED"),
        c2=("COMPLETE", "SUBMITTED"),
        c3=("COMPLETE", "SUBMITTED"),
    )
    clocks.wall_iso = "2026-12-27T07:35:00Z"
    interaction_svc.consolidate(att_whole)

    att_frac, _ = _create_evaluated_attempt(session, eval_svc, world)
    clocks.wall_iso = "2026-12-27T07:35:00.123456Z"
    interaction_svc.consolidate(att_frac)

    result = mastery_svc.query(
        scope="workspace",
        workspace_id=world["ws_alpha"],
        objective_id=world["obj_1"],
    )
    entry = result["objectives"][0]
    assert [h["consolidated_at"] for h in entry["evidence_history"]] == [
        "2026-12-27T07:35:00Z",
        "2026-12-27T07:35:00.123456Z",
    ]
    assert entry["latest_attainment"] == "PARTIAL"
    assert entry["latest_consolidated_at"] == "2026-12-27T07:35:00.123456Z"


def test_mastery_workspace_scope_vs_all_scope(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)
    mastery_svc = _make_mastery_service(db_conn, session)

    att_alpha, _ = _create_evaluated_attempt(
        session,
        eval_svc,
        world,
        assessment_key="timed_asmt",
        workspace_key="ws_alpha",
    )
    clocks.wall_iso = "2026-12-27T01:10:00Z"
    interaction_svc.consolidate(att_alpha)

    clocks.wall_iso = "2026-12-27T01:20:00Z"
    att_beta, _ = _create_evaluated_attempt(
        session,
        eval_svc,
        world,
        assessment_key="untimed_asmt",
        workspace_key="ws_beta",
        submit_all=True,
        c1=("COMPLETE", "SUBMITTED"),
        c2=("COMPLETE", "SUBMITTED"),
        c3=("COMPLETE", "SUBMITTED"),
    )
    clocks.wall_iso = "2026-12-27T01:30:00Z"
    interaction_svc.consolidate(att_beta)

    alpha_view = mastery_svc.query(scope="workspace", workspace_id=world["ws_alpha"])
    assert alpha_view["scope"] == "workspace"
    assert alpha_view["workspace_id"] == world["ws_alpha"]
    alpha_obj_1 = {item["objective_id"]: item for item in alpha_view["objectives"]}[world["obj_1"]]
    assert alpha_obj_1["consolidated_attempt_count"] == 1
    assert alpha_obj_1["latest_attainment"] == "PARTIAL"
    assert [e["attempt_id"] for e in alpha_obj_1["evidence_history"]] == [att_alpha]
    assert [e["workspace_id"] for e in alpha_obj_1["evidence_history"]] == [world["ws_alpha"]]

    beta_view = mastery_svc.query(scope="workspace", workspace_id=world["ws_beta"])
    assert beta_view["scope"] == "workspace"
    assert beta_view["workspace_id"] == world["ws_beta"]
    beta_obj_1 = {item["objective_id"]: item for item in beta_view["objectives"]}[world["obj_1"]]
    assert beta_obj_1["consolidated_attempt_count"] == 1
    assert beta_obj_1["latest_attainment"] == "COMPLETE"
    assert [e["attempt_id"] for e in beta_obj_1["evidence_history"]] == [att_beta]

    all_view = mastery_svc.query(scope="all", workspace_id=None)
    assert all_view["scope"] == "all"
    assert all_view["workspace_id"] is None
    all_obj_1 = {item["objective_id"]: item for item in all_view["objectives"]}[world["obj_1"]]
    assert all_obj_1["consolidated_attempt_count"] == 2
    assert all_obj_1["latest_attainment"] == "COMPLETE"
    assert all_obj_1["latest_consolidated_at"] == "2026-12-27T01:30:00Z"
    assert [e["attempt_id"] for e in all_obj_1["evidence_history"]] == [att_alpha, att_beta]
    assert [e["workspace_id"] for e in all_obj_1["evidence_history"]] == [
        world["ws_alpha"],
        world["ws_beta"],
    ]


@pytest.mark.parametrize("scope", ["workspace", "all"])
def test_mastery_objective_id_unknown_raises_not_found_exit_5(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
    scope: Literal["workspace", "all"],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    mastery_svc = _make_mastery_service(db_conn, session)
    ws_id = world["ws_alpha"] if scope == "workspace" else None

    with pytest.raises(IpcDomainError) as exc_info:
        mastery_svc.query(
            scope=scope,
            workspace_id=ws_id,
            objective_id="obj-missing",
        )
    assert exc_info.value.code == "NOT_FOUND"
    assert exc_info.value.exit_code == 5


def test_mastery_objective_id_known_with_zero_evidence_returns_empty_entry(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    core = CoreService(db_conn, clock=clocks.wall)
    session = _make_session_service(db_conn, clocks=clocks)
    mastery_svc = _make_mastery_service(db_conn, session)

    obj_3 = core.dispatch(
        IpcRequest(
            method="catalog.add_objective",
            params={
                "title": "Design cache invalidation",
                "evidence": "Chooses appropriate cache eviction and TTL policies.",
                "competency_ids": [],
            },
        )
    )

    result = mastery_svc.query(
        scope="workspace",
        workspace_id=world["ws_alpha"],
        objective_id=obj_3["objective_id"],
    )
    assert result == {
        "scope": "workspace",
        "workspace_id": world["ws_alpha"],
        "objectives": [
            {
                "objective_id": obj_3["objective_id"],
                "objective_title": "Design cache invalidation",
                "consolidated_attempt_count": 0,
                "latest_attainment": None,
                "latest_consolidated_at": None,
                "evidence_history": [],
            }
        ],
    }


def test_mastery_objective_id_filters_to_single_objective_with_evidence(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)
    mastery_svc = _make_mastery_service(db_conn, session)

    attempt_id, _ = _create_evaluated_attempt(session, eval_svc, world)
    interaction_svc.consolidate(attempt_id)

    result = mastery_svc.query(
        scope="workspace",
        workspace_id=world["ws_alpha"],
        objective_id=world["obj_1"],
    )
    assert len(result["objectives"]) == 1
    assert result["objectives"][0]["objective_id"] == world["obj_1"]
    assert result["objectives"][0]["consolidated_attempt_count"] == 1
    assert result["objectives"][0]["latest_attainment"] == "PARTIAL"


@pytest.mark.parametrize(
    ("scope", "workspace_key", "raw_workspace_id"),
    [
        ("workspace", None, None),
        ("workspace", None, "   "),
        ("all", "ws_alpha", None),
        ("bogus", None, None),
    ],
)
def test_mastery_invalid_scope_mismatch_raises_validation_error_exit_2(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
    scope: Any,
    workspace_key: str | None,
    raw_workspace_id: str | None,
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    mastery_svc = _make_mastery_service(db_conn, session)
    workspace_id = world[workspace_key] if workspace_key is not None else raw_workspace_id

    with pytest.raises(IpcDomainError) as exc_info:
        mastery_svc.query(
            scope=scope,
            workspace_id=workspace_id,
        )
    assert exc_info.value.code == "VALIDATION_ERROR"
    assert exc_info.value.exit_code == 2


# --- 2. ExportService ---


def test_export_triggers_lazy_deadline_admission_for_expired_active_attempt(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    export_svc = _make_export_service(db_conn, session)

    attempt_id = _start_triad_attempt(session, world)
    clocks.mono_ns += 65 * _NS_PER_SECOND
    clocks.wall_iso = "2026-12-27T01:01:05Z"

    exported = export_svc.export_attempt(attempt_id)
    assert set(exported.keys()) == {"attempt", "evaluation"}
    attempt = Attempt.model_validate(exported["attempt"])
    assert attempt.attempt_id == attempt_id
    assert attempt.status == "TIMED_OUT"
    assert exported["evaluation"] is None

    status_row = db_conn.execute(
        "SELECT status FROM attempts WHERE attempt_id = ?",
        (attempt_id,),
    ).fetchone()
    assert status_row is not None and status_row[0] == "TIMED_OUT"


def test_export_missing_attempt_raises_not_found_exit_5(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    _ = world
    session = _make_session_service(db_conn, clocks=clocks)
    export_svc = _make_export_service(db_conn, session)

    with pytest.raises(IpcDomainError) as exc_info:
        export_svc.export_attempt("att-missing")
    assert exc_info.value.code == "NOT_FOUND"
    assert exc_info.value.exit_code == 5


def test_export_non_terminal_attempt_raises_invalid_state_transition_exit_15(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    export_svc = _make_export_service(db_conn, session)

    attempt_id = _start_triad_attempt(session, world)
    with pytest.raises(IpcDomainError) as active_exc:
        export_svc.export_attempt(attempt_id)
    assert active_exc.value.code == "INVALID_STATE_TRANSITION"
    assert active_exc.value.exit_code == 15

    session.pause(attempt_id)
    with pytest.raises(IpcDomainError) as paused_exc:
        export_svc.export_attempt(attempt_id)
    assert paused_exc.value.code == "INVALID_STATE_TRANSITION"
    assert paused_exc.value.exit_code == 15


def test_export_include_evaluation_false_default_omits_existing_evaluation(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    export_svc = _make_export_service(db_conn, session)

    attempt_id, _ = _create_evaluated_attempt(session, eval_svc, world)

    exported = export_svc.export_attempt(attempt_id)
    assert set(exported.keys()) == {"attempt", "evaluation"}
    attempt = Attempt.model_validate(exported["attempt"])
    assert attempt.attempt_id == attempt_id
    assert attempt.assessment_id == world["timed_asmt"]
    assert attempt.workspace_id == world["ws_alpha"]
    assert attempt.status == "CLOSED_EARLY"
    assert exported["evaluation"] is None


def test_export_include_evaluation_true_when_missing_returns_none(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    export_svc = _make_export_service(db_conn, session)

    attempt_id = _create_closed_attempt(session, world)

    exported = export_svc.export_attempt(attempt_id, include_evaluation=True)
    assert set(exported.keys()) == {"attempt", "evaluation"}
    attempt = Attempt.model_validate(exported["attempt"])
    assert attempt.attempt_id == attempt_id
    assert exported["evaluation"] is None


def test_export_include_evaluation_true_returns_validated_evaluation(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    export_svc = _make_export_service(db_conn, session)

    attempt_id, eval_payload = _create_evaluated_attempt(session, eval_svc, world)

    exported = export_svc.export_attempt(attempt_id, include_evaluation=True)
    assert set(exported.keys()) == {"attempt", "evaluation"}
    attempt = Attempt.model_validate(exported["attempt"])
    assert attempt.attempt_id == attempt_id
    evaluation = Evaluation.model_validate(exported["evaluation"])
    assert evaluation == Evaluation.model_validate(eval_payload)


def test_export_never_leaks_rubric_keys(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    export_svc = _make_export_service(db_conn, session)

    attempt_id, _ = _create_evaluated_attempt(session, eval_svc, world)

    for include_eval in (False, True):
        exported = export_svc.export_attempt(attempt_id, include_evaluation=include_eval)
        assert "rubric" not in exported
        nested_keys = {key.lower() for key in _collect_keys(exported)}
        assert "rubric" not in nested_keys


def test_export_normalizes_missing_response_rows_as_unanswered(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    export_svc = _make_export_service(db_conn, session)

    attempt_id = _create_closed_attempt(session, world)

    exported = export_svc.export_attempt(attempt_id)
    attempt = Attempt.model_validate(exported["attempt"])
    by_q = {resp.question_id: resp for resp in attempt.responses}
    assert set(by_q.keys()) == {"q1", "q2", "q3"}

    assert by_q["q1"].response_status == "SUBMITTED"
    assert by_q["q1"].payload == "Repeating PUT leaves state unchanged."
    assert by_q["q1"].objectives == [world["obj_1"]]

    assert by_q["q2"].response_status == "DRAFT"
    assert by_q["q2"].payload == ["get"]
    assert by_q["q2"].objectives == [world["obj_2"]]

    assert by_q["q3"].response_status == "UNANSWERED"
    assert by_q["q3"].payload is None
    assert by_q["q3"].objectives == [world["obj_1"]]


@pytest.mark.parametrize(
    ("target", "corrupt_json", "include_evaluation"),
    [
        ("questionnaire_json", "{bad-json", False),
        ("questionnaire_json", '{"schema_version": 2}', False),
        ("payload_json", "{bad-json", False),
        ("evaluation_json", "{bad-json", True),
        ("evaluation_json", '{"schema_version": 2}', True),
        ("evaluation_json", '{"schema_version": 1}', True),
    ],
)
def test_export_corrupt_stored_json_raises_corrupt_exit_12(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
    target: str,
    corrupt_json: str,
    include_evaluation: bool,
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    export_svc = _make_export_service(db_conn, session)

    attempt_id, _ = _create_evaluated_attempt(session, eval_svc, world)

    if target == "questionnaire_json":
        db_conn.execute(
            "UPDATE assessments SET questionnaire_json = ? WHERE assessment_id = ?",
            (corrupt_json, world["timed_asmt"]),
        )
    elif target == "payload_json":
        db_conn.execute(
            """
            UPDATE attempt_responses
            SET payload_json = ?
            WHERE attempt_id = ? AND question_id = ?
            """,
            (corrupt_json, attempt_id, "q1"),
        )
    else:
        db_conn.execute(
            "UPDATE evaluations SET evaluation_json = ? WHERE attempt_id = ?",
            (corrupt_json, attempt_id),
        )
    db_conn.commit()

    with pytest.raises(IpcDomainError) as exc_info:
        export_svc.export_attempt(attempt_id, include_evaluation=include_evaluation)
    assert exc_info.value.code == "CORRUPT"
    assert exc_info.value.exit_code == 12


def test_export_corrupt_evaluation_json_does_not_break_include_evaluation_false(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    export_svc = _make_export_service(db_conn, session)

    attempt_id, _ = _create_evaluated_attempt(session, eval_svc, world)
    db_conn.execute(
        "UPDATE evaluations SET evaluation_json = ? WHERE attempt_id = ?",
        ("{bad-json", attempt_id),
    )
    db_conn.commit()

    exported = export_svc.export_attempt(attempt_id, include_evaluation=False)
    attempt = Attempt.model_validate(exported["attempt"])
    assert attempt.attempt_id == attempt_id
    assert exported["evaluation"] is None


def test_export_completed_terminal_attempt_includes_all_submitted_responses(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    export_svc = _make_export_service(db_conn, session)

    started = session.start(world["timed_asmt"], world["ws_alpha"])
    attempt_id: str = started["attempt_id"]
    session.submit_response(attempt_id, "q1", "Repeating PUT leaves state unchanged.")
    session.submit_response(attempt_id, "q2", ["get", "put"])
    session.submit_response(attempt_id, "q3", "PUT is idempotent; POST is generally not.")
    session.complete_attempt(attempt_id)

    exported = export_svc.export_attempt(attempt_id)
    attempt = Attempt.model_validate(exported["attempt"])
    assert attempt.status == "COMPLETED"
    assert [r.response_status for r in attempt.responses] == [
        "SUBMITTED",
        "SUBMITTED",
        "SUBMITTED",
    ]


@pytest.mark.parametrize("mismatch_field", ["attempt_id", "assessment_id"])
def test_export_mismatched_evaluation_ids_raises_corrupt_exit_12(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
    mismatch_field: str,
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    export_svc = _make_export_service(db_conn, session)

    attempt_id, payload = _create_evaluated_attempt(session, eval_svc, world)
    bad_payload = copy.deepcopy(payload)
    bad_payload[mismatch_field] = f"other-{mismatch_field}"
    db_conn.execute(
        "UPDATE evaluations SET evaluation_json = ? WHERE attempt_id = ?",
        (json.dumps(bad_payload), attempt_id),
    )
    db_conn.commit()

    with pytest.raises(IpcDomainError) as exc_info:
        export_svc.export_attempt(attempt_id, include_evaluation=True)
    assert exc_info.value.code == "CORRUPT"
    assert exc_info.value.exit_code == 12


def test_export_corrupt_attempt_row_raises_corrupt_exit_12(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    export_svc = _make_export_service(db_conn, session)

    attempt_id = _create_closed_attempt(session, world)
    real_get = queries.get_attempt_by_id

    def fake_get(conn: sqlite3.Connection, att_id: str) -> dict[str, Any] | None:
        row = real_get(conn, att_id)
        if row is not None and att_id == attempt_id:
            return {**row, "accumulated_active_ns": -1}
        return row

    monkeypatch.setattr(queries, "get_attempt_by_id", fake_get)

    with pytest.raises(IpcDomainError) as exc_info:
        export_svc.export_attempt(attempt_id)
    assert exc_info.value.code == "CORRUPT"
    assert exc_info.value.exit_code == 12


def test_export_null_payload_json_returns_none_payload(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    export_svc = _make_export_service(db_conn, session)

    attempt_id = _create_closed_attempt(session, world)
    db_conn.execute(
        """
        UPDATE attempt_responses
        SET payload_json = NULL
        WHERE attempt_id = ? AND question_id = ?
        """,
        (attempt_id, "q3"),
    )
    db_conn.commit()

    exported = export_svc.export_attempt(attempt_id)
    attempt = Attempt.model_validate(exported["attempt"])
    by_q = {resp.question_id: resp for resp in attempt.responses}
    assert by_q["q3"].response_status == "UNANSWERED"
    assert by_q["q3"].payload is None
