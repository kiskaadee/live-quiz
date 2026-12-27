"""Tests for InteractionService debrief, checkpoints, lifecycle, and atomic consolidation."""

from __future__ import annotations

import copy
import json
import sqlite3
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from live_quiz.ipc.errors import IpcDomainError
from live_quiz.ipc.protocol import IpcRequest
from live_quiz.schemas.cli_contracts import (
    ConsolidationResult,
    DebriefCheckpoint,
    InteractionDetail,
    InteractionSummary,
)
from live_quiz.schemas.contracts import Evaluation
from live_quiz.services.core import CoreService
from live_quiz.services.evaluation import EvaluationService
from live_quiz.services.interaction import InteractionService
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
            _criterion_result(
                criterion_id="c1",
                question_id="q1",
                objective_id=obj_1,
                attainment="COMPLETE",
                response_status="SUBMITTED",
            ),
            _criterion_result(
                criterion_id="c2",
                question_id="q2",
                objective_id=obj_2,
                attainment="PARTIAL",
                response_status="DRAFT",
            ),
            _criterion_result(
                criterion_id="c3",
                question_id="q3",
                objective_id=obj_1,
                attainment="NO_EVIDENCE",
                response_status="UNANSWERED",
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
) -> tuple[str, dict[str, Any]]:
    attempt_id = _create_closed_attempt(
        session,
        world,
        assessment_key=assessment_key,
        workspace_key=workspace_key,
    )
    payload = _make_triad_evaluation(
        attempt_id=attempt_id,
        assessment_id=world[assessment_key],
        obj_1=world["obj_1"],
        obj_2=world["obj_2"],
    )
    eval_svc.submit(attempt_id, payload)
    return attempt_id, payload


def _get_interaction_row(conn: sqlite3.Connection, attempt_id: str) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT interaction_id, attempt_id, disposition, deferred_at, created_at, updated_at
        FROM interactions
        WHERE attempt_id = ?
        """,
        (attempt_id,),
    ).fetchone()
    assert row is not None
    return {
        "interaction_id": str(row[0]),
        "attempt_id": str(row[1]),
        "disposition": str(row[2]),
        "deferred_at": str(row[3]) if row[3] is not None else None,
        "created_at": str(row[4]),
        "updated_at": str(row[5]),
    }


def _get_checkpoint_rows(conn: sqlite3.Connection, attempt_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT attempt_id, stage, summary, open_probes_json, updated_at
        FROM debrief_checkpoints
        WHERE attempt_id = ?
        """,
        (attempt_id,),
    ).fetchall()
    return [
        {
            "attempt_id": str(row[0]),
            "stage": str(row[1]),
            "summary": str(row[2]),
            "open_probes_json": str(row[3]),
            "updated_at": str(row[4]),
        }
        for row in rows
    ]


def _get_consolidation_rows(conn: sqlite3.Connection, attempt_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT consolidation_id, interaction_id, attempt_id, assessment_id,
               workspace_id, evaluation_id, consolidated_at
        FROM consolidated_interactions
        WHERE attempt_id = ?
        """,
        (attempt_id,),
    ).fetchall()
    return [
        {
            "consolidation_id": str(row[0]),
            "interaction_id": str(row[1]),
            "attempt_id": str(row[2]),
            "assessment_id": str(row[3]),
            "workspace_id": str(row[4]),
            "evaluation_id": str(row[5]),
            "consolidated_at": str(row[6]),
        }
        for row in rows
    ]


def _get_evidence_rows(conn: sqlite3.Connection, consolidation_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT evidence_id, consolidation_id, objective_id, attainment, rationale, created_at
        FROM consolidated_objective_evidence
        WHERE consolidation_id = ?
        ORDER BY objective_id
        """,
        (consolidation_id,),
    ).fetchall()
    return [
        {
            "evidence_id": str(row[0]),
            "consolidation_id": str(row[1]),
            "objective_id": str(row[2]),
            "attainment": str(row[3]),
            "rationale": str(row[4]),
            "created_at": str(row[5]),
        }
        for row in rows
    ]


def _get_all_observations(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT observation_id, workspace_id, objective_id, kind, note, created_at
        FROM observations
        ORDER BY created_at, observation_id
        """
    ).fetchall()
    return [
        {
            "observation_id": str(row[0]),
            "workspace_id": str(row[1]),
            "objective_id": str(row[2]),
            "kind": str(row[3]),
            "note": str(row[4]) if row[4] is not None else None,
            "created_at": str(row[5]),
        }
        for row in rows
    ]


def _count_rows(db_path: Path, table: str, attempt_id: str | None = None) -> int:
    conn = _open_file_db(db_path)
    try:
        if attempt_id is None:
            row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
        else:
            row = conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
        assert row is not None
        return int(row[0])
    finally:
        conn.close()


# --- 1. show() ---


def test_show_missing_and_non_terminal_attempt_raise_not_found(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)

    with pytest.raises(IpcDomainError) as missing_exc:
        interaction_svc.show("att-missing")
    assert missing_exc.value.code == "NOT_FOUND"
    assert missing_exc.value.exit_code == 5

    active_id = _start_triad_attempt(session, world)
    with pytest.raises(IpcDomainError) as active_exc:
        interaction_svc.show(active_id)
    assert active_exc.value.code == "NOT_FOUND"
    assert active_exc.value.exit_code == 5

    session.pause(active_id)
    with pytest.raises(IpcDomainError) as paused_exc:
        interaction_svc.show(active_id)
    assert paused_exc.value.code == "NOT_FOUND"
    assert paused_exc.value.exit_code == 5


def test_show_triggers_lazy_deadline_admission_for_expired_active_attempt(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)

    attempt_id = _start_triad_attempt(session, world)
    clocks.mono_ns += 65 * _NS_PER_SECOND
    clocks.wall_iso = "2026-12-27T01:01:05Z"

    detail = InteractionDetail.model_validate(interaction_svc.show(attempt_id))
    assert detail.interaction.attempt_id == attempt_id
    assert detail.interaction.disposition == "OPEN"
    assert detail.interaction.sub_phase == "awaiting_evaluation"
    assert detail.interaction.deferred_at is None
    assert detail.interaction.abandoned_at is None
    assert detail.evaluation is None
    assert detail.checkpoint is None

    status_row = db_conn.execute(
        "SELECT status FROM attempts WHERE attempt_id = ?",
        (attempt_id,),
    ).fetchone()
    assert status_row is not None and status_row[0] == "TIMED_OUT"


def test_show_returns_detail_across_lifecycle_and_is_read_only(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)

    # OPEN before evaluation
    attempt_id = _create_closed_attempt(session, world)
    before_row = _get_interaction_row(db_conn, attempt_id)
    clocks.wall_iso = "2026-12-27T01:02:00Z"
    pre_eval = InteractionDetail.model_validate(interaction_svc.show(attempt_id))
    assert pre_eval.interaction.disposition == "OPEN"
    assert pre_eval.interaction.sub_phase == "awaiting_evaluation"
    assert pre_eval.interaction.deferred_at is None
    assert pre_eval.interaction.abandoned_at is None
    assert pre_eval.evaluation is None
    assert pre_eval.checkpoint is None
    assert _get_interaction_row(db_conn, attempt_id) == before_row

    # OPEN after evaluation + persisted checkpoint
    eval_payload = _make_triad_evaluation(
        attempt_id=attempt_id,
        assessment_id=world["timed_asmt"],
        obj_1=world["obj_1"],
        obj_2=world["obj_2"],
    )
    eval_svc.submit(attempt_id, eval_payload)
    clocks.wall_iso = "2026-12-27T01:03:00Z"
    interaction_svc.checkpoint(
        attempt_id,
        stage="REFLECTION",
        summary="Learner clarified GET vs PUT.",
        open_probes=["Ask about POST retry safety."],
    )
    row_after_cp = _get_interaction_row(db_conn, attempt_id)

    clocks.wall_iso = "2026-12-27T01:04:00Z"
    post_eval = InteractionDetail.model_validate(interaction_svc.show(attempt_id))
    assert post_eval.interaction.disposition == "OPEN"
    assert post_eval.interaction.sub_phase == "awaiting_debrief"
    assert post_eval.evaluation == Evaluation.model_validate(eval_payload)
    assert post_eval.checkpoint is not None
    assert post_eval.checkpoint.stage == "REFLECTION"
    assert post_eval.checkpoint.summary == "Learner clarified GET vs PUT."
    assert post_eval.checkpoint.open_probes == ["Ask about POST retry safety."]
    assert post_eval.checkpoint.updated_at == "2026-12-27T01:03:00Z"
    assert _get_interaction_row(db_conn, attempt_id) == row_after_cp

    # ABANDONED
    clocks.wall_iso = "2026-12-27T01:05:00Z"
    interaction_svc.abandon(attempt_id, reason="Pause topic")
    row_after_abandon = _get_interaction_row(db_conn, attempt_id)
    abandoned = InteractionDetail.model_validate(interaction_svc.show(attempt_id))
    assert abandoned.interaction.disposition == "ABANDONED"
    assert abandoned.interaction.sub_phase is None
    assert abandoned.interaction.deferred_at is None
    assert abandoned.interaction.abandoned_at == "2026-12-27T01:05:00Z"
    assert abandoned.evaluation == Evaluation.model_validate(eval_payload)
    assert abandoned.checkpoint is not None
    assert _get_interaction_row(db_conn, attempt_id) == row_after_abandon

    # Reopen -> CONSOLIDATED
    clocks.wall_iso = "2026-12-27T01:06:00Z"
    interaction_svc.reopen(attempt_id)
    clocks.wall_iso = "2026-12-27T01:07:00Z"
    interaction_svc.consolidate(attempt_id)
    row_after_consolidate = _get_interaction_row(db_conn, attempt_id)
    consolidated = InteractionDetail.model_validate(interaction_svc.show(attempt_id))
    assert consolidated.interaction.disposition == "CONSOLIDATED"
    assert consolidated.interaction.sub_phase is None
    assert consolidated.interaction.deferred_at is None
    assert consolidated.interaction.abandoned_at is None
    assert consolidated.evaluation == Evaluation.model_validate(eval_payload)
    assert consolidated.checkpoint is not None
    assert consolidated.checkpoint.stage == "REFLECTION"
    assert consolidated.checkpoint.summary == "Learner clarified GET vs PUT."
    assert consolidated.checkpoint.open_probes == ["Ask about POST retry safety."]
    assert consolidated.checkpoint.updated_at == "2026-12-27T01:03:00Z"
    assert _get_interaction_row(db_conn, attempt_id) == row_after_consolidate


@pytest.mark.parametrize(
    ("target", "corrupt_json"),
    [
        ("evaluation_json", "{bad-json"),
        ("evaluation_json", '{"schema_version": 2}'),
        ("evaluation_json", '{"schema_version": 1}'),
        ("open_probes_json", "{bad-json"),
        ("open_probes_json", '{"not": "a-list"}'),
        ("open_probes_json", '["valid", "   "]'),
        ("open_probes_json", "[123]"),
    ],
)
def test_show_corrupt_stored_json_raises_corrupt_exit_12(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
    target: str,
    corrupt_json: str,
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)

    attempt_id, _ = _create_evaluated_attempt(session, eval_svc, world)
    interaction_svc.checkpoint(
        attempt_id,
        stage="OVERVIEW",
        summary="Initial summary.",
        open_probes=["Probe 1"],
    )

    if target == "evaluation_json":
        db_conn.execute(
            "UPDATE evaluations SET evaluation_json = ? WHERE attempt_id = ?",
            (corrupt_json, attempt_id),
        )
    else:
        db_conn.execute(
            "UPDATE debrief_checkpoints SET open_probes_json = ? WHERE attempt_id = ?",
            (corrupt_json, attempt_id),
        )
    db_conn.commit()

    with pytest.raises(IpcDomainError) as exc_info:
        interaction_svc.show(attempt_id)
    assert exc_info.value.code == "CORRUPT"
    assert exc_info.value.exit_code == 12


def test_show_corrupt_interaction_disposition_raises_corrupt_exit_12(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)

    attempt_id = _create_closed_attempt(session, world)
    real_get = queries.get_interaction_by_attempt_id

    def fake_get(conn: sqlite3.Connection, att_id: str) -> dict[str, Any] | None:
        row = real_get(conn, att_id)
        if row is not None and att_id == attempt_id:
            return {**row, "disposition": "BOGUS"}
        return row

    monkeypatch.setattr(queries, "get_interaction_by_attempt_id", fake_get)

    with pytest.raises(IpcDomainError) as exc_info:
        interaction_svc.show(attempt_id)
    assert exc_info.value.code == "CORRUPT"
    assert exc_info.value.exit_code == 12


@pytest.mark.parametrize("field", ["stage", "summary"])
def test_show_corrupt_checkpoint_fields_raise_corrupt_exit_12(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    field: str,
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)

    attempt_id = _create_closed_attempt(session, world)
    interaction_svc.checkpoint(
        attempt_id,
        stage="OVERVIEW",
        summary="Initial summary.",
        open_probes=["Probe 1"],
    )

    if field == "stage":
        real_get_cp = queries.get_debrief_checkpoint_by_attempt_id

        def fake_get_cp(conn: sqlite3.Connection, att_id: str) -> dict[str, Any] | None:
            row = real_get_cp(conn, att_id)
            if row is not None and att_id == attempt_id:
                return {**row, "stage": "BOGUS"}
            return row

        monkeypatch.setattr(queries, "get_debrief_checkpoint_by_attempt_id", fake_get_cp)
    else:
        db_conn.execute(
            "UPDATE debrief_checkpoints SET summary = '   ' WHERE attempt_id = ?",
            (attempt_id,),
        )
        db_conn.commit()

    with pytest.raises(IpcDomainError) as exc_info:
        interaction_svc.show(attempt_id)
    assert exc_info.value.code == "CORRUPT"
    assert exc_info.value.exit_code == 12


# --- 2. defer() ---


def test_ac_per_02_defer_sets_and_updates_deferred_at_keeping_disposition_open(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)

    # Pre-evaluation defer (awaiting_evaluation)
    pre_id = _create_closed_attempt(session, world)
    clocks.wall_iso = "2026-12-27T01:10:00Z"
    pre_summary = InteractionSummary.model_validate(interaction_svc.defer(pre_id))
    assert pre_summary.disposition == "OPEN"
    assert pre_summary.sub_phase == "awaiting_evaluation"
    assert pre_summary.deferred_at == "2026-12-27T01:10:00Z"
    assert pre_summary.abandoned_at is None
    assert _get_interaction_row(db_conn, pre_id)["disposition"] == "OPEN"
    assert _get_interaction_row(db_conn, pre_id)["deferred_at"] == "2026-12-27T01:10:00Z"

    # Calling defer again updates deferred_at cleanly
    clocks.wall_iso = "2026-12-27T01:11:00Z"
    pre_summary_2 = InteractionSummary.model_validate(interaction_svc.defer(pre_id))
    assert pre_summary_2.deferred_at == "2026-12-27T01:11:00Z"
    assert _get_interaction_row(db_conn, pre_id)["deferred_at"] == "2026-12-27T01:11:00Z"

    # Post-evaluation defer (awaiting_debrief)
    post_id, _ = _create_evaluated_attempt(
        session,
        eval_svc,
        world,
        assessment_key="untimed_asmt",
        workspace_key="ws_beta",
    )
    clocks.wall_iso = "2026-12-27T01:12:00Z"
    post_summary = InteractionSummary.model_validate(interaction_svc.defer(post_id))
    assert post_summary.disposition == "OPEN"
    assert post_summary.sub_phase == "awaiting_debrief"
    assert post_summary.deferred_at == "2026-12-27T01:12:00Z"
    assert _get_interaction_row(db_conn, post_id)["disposition"] == "OPEN"


def test_defer_rejects_missing_and_non_open_interactions(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)

    with pytest.raises(IpcDomainError) as missing_exc:
        interaction_svc.defer("att-missing")
    assert missing_exc.value.code == "NOT_FOUND"
    assert missing_exc.value.exit_code == 5

    abandoned_id = _create_closed_attempt(session, world)
    interaction_svc.abandon(abandoned_id)
    abandoned_before = _get_interaction_row(db_conn, abandoned_id)
    clocks.wall_iso = "2026-12-27T01:15:00Z"
    with pytest.raises(IpcDomainError) as ab_exc:
        interaction_svc.defer(abandoned_id)
    assert ab_exc.value.code == "INVALID_STATE_TRANSITION"
    assert ab_exc.value.exit_code == 15
    assert _get_interaction_row(db_conn, abandoned_id) == abandoned_before

    cons_id, _ = _create_evaluated_attempt(
        session,
        eval_svc,
        world,
        assessment_key="untimed_asmt",
        workspace_key="ws_beta",
    )
    interaction_svc.consolidate(cons_id)
    cons_before = _get_interaction_row(db_conn, cons_id)
    clocks.wall_iso = "2026-12-27T01:16:00Z"
    with pytest.raises(IpcDomainError) as cons_exc:
        interaction_svc.defer(cons_id)
    assert cons_exc.value.code == "INVALID_STATE_TRANSITION"
    assert cons_exc.value.exit_code == 15
    assert _get_interaction_row(db_conn, cons_id) == cons_before


# --- 3. checkpoint() ---


def test_checkpoint_upserts_and_accepts_empty_open_probes(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)

    attempt_id = _create_closed_attempt(session, world)

    clocks.wall_iso = "2026-12-27T01:20:00Z"
    first = DebriefCheckpoint.model_validate(
        interaction_svc.checkpoint(
            attempt_id,
            stage="OVERVIEW",
            summary="Reviewed strengths and gaps.",
            open_probes=["Probe q2 draft.", "Probe q3 omission."],
        )
    )
    assert first.attempt_id == attempt_id
    assert first.stage == "OVERVIEW"
    assert first.summary == "Reviewed strengths and gaps."
    assert first.open_probes == ["Probe q2 draft.", "Probe q3 omission."]
    assert first.updated_at == "2026-12-27T01:20:00Z"
    assert len(_get_checkpoint_rows(db_conn, attempt_id)) == 1

    clocks.wall_iso = "2026-12-27T01:21:00Z"
    second = DebriefCheckpoint.model_validate(
        interaction_svc.checkpoint(
            attempt_id,
            stage="CONSOLIDATION",
            summary="Ready to consolidate.",
            open_probes=[],
        )
    )
    assert second.stage == "CONSOLIDATION"
    assert second.summary == "Ready to consolidate."
    assert second.open_probes == []
    assert second.updated_at == "2026-12-27T01:21:00Z"
    rows = _get_checkpoint_rows(db_conn, attempt_id)
    assert len(rows) == 1
    assert rows[0]["stage"] == "CONSOLIDATION"
    assert json.loads(rows[0]["open_probes_json"]) == []


@pytest.mark.parametrize(
    ("stage", "summary", "open_probes"),
    [
        ("INVALID_STAGE", "Valid summary", []),
        ("OVERVIEW", "", []),
        ("OVERVIEW", "   \t\n", []),
        ("REFLECTION", "Valid summary", ["valid", ""]),
        ("REFLECTION", "Valid summary", ["   "]),
    ],
)
def test_checkpoint_validation_errors_leave_db_unchanged(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
    stage: str,
    summary: str,
    open_probes: list[str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)

    attempt_id = _create_closed_attempt(session, world)
    interaction_svc.checkpoint(
        attempt_id,
        stage="OVERVIEW",
        summary="Original summary.",
        open_probes=["Keep me"],
    )
    before = _get_checkpoint_rows(db_conn, attempt_id)

    with pytest.raises(IpcDomainError) as exc_info:
        interaction_svc.checkpoint(
            attempt_id,
            stage=stage,
            summary=summary,
            open_probes=open_probes,
        )
    assert exc_info.value.code == "VALIDATION_ERROR"
    assert exc_info.value.exit_code == 2
    assert _get_checkpoint_rows(db_conn, attempt_id) == before


def test_checkpoint_rejects_missing_abandoned_and_consolidated(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)

    with pytest.raises(IpcDomainError) as missing_exc:
        interaction_svc.checkpoint("att-missing", stage="OVERVIEW", summary="Hi", open_probes=[])
    assert missing_exc.value.code == "NOT_FOUND"
    assert missing_exc.value.exit_code == 5

    abandoned_id = _create_closed_attempt(session, world)
    interaction_svc.checkpoint(
        abandoned_id,
        stage="OVERVIEW",
        summary="Before abandon.",
        open_probes=["Keep probe"],
    )
    interaction_svc.abandon(abandoned_id)
    ab_cp_before = _get_checkpoint_rows(db_conn, abandoned_id)
    ab_int_before = _get_interaction_row(db_conn, abandoned_id)
    with pytest.raises(IpcDomainError) as ab_exc:
        interaction_svc.checkpoint(abandoned_id, stage="OVERVIEW", summary="Hi", open_probes=[])
    assert ab_exc.value.code == "INVALID_STATE_TRANSITION"
    assert ab_exc.value.exit_code == 15
    assert _get_checkpoint_rows(db_conn, abandoned_id) == ab_cp_before
    assert _get_interaction_row(db_conn, abandoned_id) == ab_int_before

    cons_id, _ = _create_evaluated_attempt(
        session,
        eval_svc,
        world,
        assessment_key="untimed_asmt",
        workspace_key="ws_beta",
    )
    interaction_svc.checkpoint(
        cons_id,
        stage="CONSOLIDATION",
        summary="Before consolidate.",
        open_probes=[],
    )
    interaction_svc.consolidate(cons_id)
    cons_cp_before = _get_checkpoint_rows(db_conn, cons_id)
    cons_int_before = _get_interaction_row(db_conn, cons_id)
    with pytest.raises(IpcDomainError) as cons_exc:
        interaction_svc.checkpoint(cons_id, stage="OVERVIEW", summary="Hi", open_probes=[])
    assert cons_exc.value.code == "INVALID_STATE_TRANSITION"
    assert cons_exc.value.exit_code == 15
    assert _get_checkpoint_rows(db_conn, cons_id) == cons_cp_before
    assert _get_interaction_row(db_conn, cons_id) == cons_int_before


# --- 4. abandon() ---


def test_ac_per_03_abandon_works_pre_and_post_evaluation_and_retains_rows(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)

    # Pre-evaluation abandon with explicit reason after defer
    pre_id = _create_closed_attempt(session, world)
    interaction_svc.defer(pre_id)
    clocks.wall_iso = "2026-12-27T01:30:00Z"
    pre_result = interaction_svc.abandon(pre_id, reason="Switching focus")
    assert pre_result == {
        "attempt_id": pre_id,
        "assessment_id": world["timed_asmt"],
        "workspace_id": world["ws_alpha"],
        "disposition": "ABANDONED",
        "sub_phase": None,
        "deferred_at": None,
        "abandoned_at": "2026-12-27T01:30:00Z",
        "reason": "Switching focus",
    }
    pre_row = _get_interaction_row(db_conn, pre_id)
    assert pre_row["disposition"] == "ABANDONED"
    assert pre_row["deferred_at"] is None
    assert pre_row["updated_at"] == "2026-12-27T01:30:00Z"

    # Post-evaluation abandon with omitted reason retains evaluation & checkpoint
    post_id, _ = _create_evaluated_attempt(
        session,
        eval_svc,
        world,
        assessment_key="untimed_asmt",
        workspace_key="ws_beta",
    )
    interaction_svc.defer(post_id)
    interaction_svc.checkpoint(
        post_id,
        stage="REFLECTION",
        summary="Midway reflection.",
        open_probes=["Unresolved probe"],
    )
    clocks.wall_iso = "2026-12-27T01:31:00Z"
    post_result = interaction_svc.abandon(post_id)
    assert post_result == {
        "attempt_id": post_id,
        "assessment_id": world["untimed_asmt"],
        "workspace_id": world["ws_beta"],
        "disposition": "ABANDONED",
        "sub_phase": None,
        "deferred_at": None,
        "abandoned_at": "2026-12-27T01:31:00Z",
        "reason": None,
    }
    assert db_conn.execute(
        "SELECT COUNT(*) FROM attempts WHERE attempt_id = ?",
        (post_id,),
    ).fetchone() == (1,)
    assert db_conn.execute(
        "SELECT COUNT(*) FROM evaluations WHERE attempt_id = ?",
        (post_id,),
    ).fetchone() == (1,)
    assert len(_get_checkpoint_rows(db_conn, post_id)) == 1


@pytest.mark.parametrize("bad_reason", ["", "   \n", 123])
def test_abandon_rejects_invalid_reason_leaving_db_unchanged(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
    bad_reason: Any,
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)

    attempt_id = _create_closed_attempt(session, world)
    before = _get_interaction_row(db_conn, attempt_id)

    with pytest.raises(IpcDomainError) as exc_info:
        interaction_svc.abandon(attempt_id, reason=bad_reason)
    assert exc_info.value.code == "VALIDATION_ERROR"
    assert exc_info.value.exit_code == 2
    assert _get_interaction_row(db_conn, attempt_id) == before


def test_abandon_rejects_missing_already_abandoned_and_consolidated(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)

    with pytest.raises(IpcDomainError) as missing_exc:
        interaction_svc.abandon("att-missing")
    assert missing_exc.value.code == "NOT_FOUND"
    assert missing_exc.value.exit_code == 5

    abandoned_id = _create_closed_attempt(session, world)
    interaction_svc.abandon(abandoned_id)
    ab_before = _get_interaction_row(db_conn, abandoned_id)
    clocks.wall_iso = "2026-12-27T01:35:00Z"
    with pytest.raises(IpcDomainError) as ab_exc:
        interaction_svc.abandon(abandoned_id)
    assert ab_exc.value.code == "INVALID_STATE_TRANSITION"
    assert ab_exc.value.exit_code == 15
    assert _get_interaction_row(db_conn, abandoned_id) == ab_before

    cons_id, _ = _create_evaluated_attempt(
        session,
        eval_svc,
        world,
        assessment_key="untimed_asmt",
        workspace_key="ws_beta",
    )
    interaction_svc.consolidate(cons_id)
    cons_before = _get_interaction_row(db_conn, cons_id)
    clocks.wall_iso = "2026-12-27T01:36:00Z"
    with pytest.raises(IpcDomainError) as cons_exc:
        interaction_svc.abandon(cons_id)
    assert cons_exc.value.code == "INVALID_STATE_TRANSITION"
    assert cons_exc.value.exit_code == 15
    assert _get_interaction_row(db_conn, cons_id) == cons_before


# --- 5. reopen() ---


def test_reopen_transitions_abandoned_to_open_preserving_sub_phase_and_checkpoint(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)

    # Pre-evaluation reopen -> awaiting_evaluation
    pre_id = _create_closed_attempt(session, world)
    interaction_svc.abandon(pre_id)
    clocks.wall_iso = "2026-12-27T01:40:00Z"
    pre_reopened = InteractionSummary.model_validate(interaction_svc.reopen(pre_id))
    assert pre_reopened.disposition == "OPEN"
    assert pre_reopened.sub_phase == "awaiting_evaluation"
    assert pre_reopened.deferred_at is None
    assert pre_reopened.abandoned_at is None
    pre_row = _get_interaction_row(db_conn, pre_id)
    assert pre_row["disposition"] == "OPEN"
    assert pre_row["deferred_at"] is None
    assert pre_row["updated_at"] == "2026-12-27T01:40:00Z"

    # Post-evaluation reopen -> awaiting_debrief, preserving evaluation and checkpoint
    post_id, eval_payload = _create_evaluated_attempt(
        session,
        eval_svc,
        world,
        assessment_key="untimed_asmt",
        workspace_key="ws_beta",
    )
    interaction_svc.checkpoint(
        post_id,
        stage="REFLECTION",
        summary="Keep this checkpoint.",
        open_probes=["Keep this probe."],
    )
    interaction_svc.abandon(post_id)
    clocks.wall_iso = "2026-12-27T01:41:00Z"
    post_reopened = InteractionSummary.model_validate(interaction_svc.reopen(post_id))
    assert post_reopened.disposition == "OPEN"
    assert post_reopened.sub_phase == "awaiting_debrief"
    assert post_reopened.deferred_at is None
    assert post_reopened.abandoned_at is None
    detail = InteractionDetail.model_validate(interaction_svc.show(post_id))
    assert detail.evaluation == Evaluation.model_validate(eval_payload)
    assert detail.checkpoint is not None
    assert detail.checkpoint.summary == "Keep this checkpoint."


def test_reopen_rejects_missing_open_and_consolidated(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)

    with pytest.raises(IpcDomainError) as missing_exc:
        interaction_svc.reopen("att-missing")
    assert missing_exc.value.code == "NOT_FOUND"
    assert missing_exc.value.exit_code == 5

    open_id = _create_closed_attempt(session, world)
    open_before = _get_interaction_row(db_conn, open_id)
    clocks.wall_iso = "2026-12-27T01:45:00Z"
    with pytest.raises(IpcDomainError) as open_exc:
        interaction_svc.reopen(open_id)
    assert open_exc.value.code == "INVALID_STATE_TRANSITION"
    assert open_exc.value.exit_code == 15
    assert _get_interaction_row(db_conn, open_id) == open_before

    cons_id, _ = _create_evaluated_attempt(
        session,
        eval_svc,
        world,
        assessment_key="untimed_asmt",
        workspace_key="ws_beta",
    )
    interaction_svc.consolidate(cons_id)
    cons_before = _get_interaction_row(db_conn, cons_id)
    clocks.wall_iso = "2026-12-27T01:46:00Z"
    with pytest.raises(IpcDomainError) as cons_exc:
        interaction_svc.reopen(cons_id)
    assert cons_exc.value.code == "INVALID_STATE_TRANSITION"
    assert cons_exc.value.exit_code == 15
    assert _get_interaction_row(db_conn, cons_id) == cons_before


# --- 6. consolidate() ---


def test_ac_per_04_consolidate_is_atomic_with_evidence_and_observations(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)

    attempt_id, _ = _create_evaluated_attempt(session, eval_svc, world)
    interaction_svc.defer(attempt_id)

    clocks.wall_iso = "2026-12-27T01:50:00Z"
    result = ConsolidationResult.model_validate(
        interaction_svc.consolidate(
            attempt_id,
            observations={
                "observations": [
                    {
                        "objective_id": world["obj_1"],
                        "kind": "PRACTICED",
                        "note": "Explained retry safety cleanly.",
                    },
                    {
                        "objective_id": world["obj_2"],
                        "kind": "EXPLORED",
                        "note": None,
                    },
                ]
            },
        )
    )
    assert result.attempt_id == attempt_id
    assert result.assessment_id == world["timed_asmt"]
    assert result.status == "CONSOLIDATED"
    assert result.consolidated_at == "2026-12-27T01:50:00Z"

    int_row = _get_interaction_row(db_conn, attempt_id)
    assert int_row["disposition"] == "CONSOLIDATED"
    assert int_row["deferred_at"] is None
    assert int_row["updated_at"] == "2026-12-27T01:50:00Z"

    cons_rows = _get_consolidation_rows(db_conn, attempt_id)
    assert len(cons_rows) == 1
    assert cons_rows[0]["workspace_id"] == world["ws_alpha"]
    assert cons_rows[0]["consolidated_at"] == "2026-12-27T01:50:00Z"

    evidence_rows = _get_evidence_rows(db_conn, cons_rows[0]["consolidation_id"])
    assert len(evidence_rows) == 2
    by_obj = {row["objective_id"]: row for row in evidence_rows}
    # obj_1 has COMPLETE (c1) + NO_EVIDENCE (c3) -> PARTIAL
    assert by_obj[world["obj_1"]]["attainment"] == "PARTIAL"
    assert (
        by_obj[world["obj_1"]]["rationale"]
        == "c1:COMPLETE (SUBMITTED); c3:NO_EVIDENCE (UNANSWERED)"
    )
    # obj_2 has PARTIAL (c2) -> PARTIAL
    assert by_obj[world["obj_2"]]["attainment"] == "PARTIAL"
    assert by_obj[world["obj_2"]]["rationale"] == "c2:PARTIAL (DRAFT)"

    obs_rows = _get_all_observations(db_conn)
    assert len(obs_rows) == 2
    assert {o["workspace_id"] for o in obs_rows} == {world["ws_alpha"]}
    obs_by_obj = {o["objective_id"]: o for o in obs_rows}
    assert obs_by_obj[world["obj_1"]]["kind"] == "PRACTICED"
    assert obs_by_obj[world["obj_1"]]["note"] == "Explained retry safety cleanly."
    assert obs_by_obj[world["obj_2"]]["kind"] == "EXPLORED"
    assert obs_by_obj[world["obj_2"]]["note"] is None


@pytest.mark.parametrize(
    ("att_c1", "att_c3", "expected_obj1"),
    [
        ("NO_EVIDENCE", "NO_EVIDENCE", "NO_EVIDENCE"),
        ("COMPLETE", "COMPLETE", "COMPLETE"),
        ("INSUFFICIENT", "INSUFFICIENT", "INSUFFICIENT"),
        ("INSUFFICIENT", "NO_EVIDENCE", "INSUFFICIENT"),
        ("NO_EVIDENCE", "INSUFFICIENT", "INSUFFICIENT"),
        ("COMPLETE", "PARTIAL", "PARTIAL"),
        ("COMPLETE", "INSUFFICIENT", "PARTIAL"),
        ("COMPLETE", "NO_EVIDENCE", "PARTIAL"),
        ("PARTIAL", "NO_EVIDENCE", "PARTIAL"),
        ("PARTIAL", "PARTIAL", "PARTIAL"),
        ("PARTIAL", "INSUFFICIENT", "PARTIAL"),
        ("INSUFFICIENT", "PARTIAL", "PARTIAL"),
        ("NO_EVIDENCE", "COMPLETE", "PARTIAL"),
        ("NO_EVIDENCE", "PARTIAL", "PARTIAL"),
    ],
)
def test_consolidate_deterministic_attainment_rollup_matrix(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
    att_c1: str,
    att_c3: str,
    expected_obj1: str,
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)

    started = session.start(world["timed_asmt"], world["ws_alpha"])
    attempt_id: str = started["attempt_id"]
    if att_c1 != "NO_EVIDENCE":
        session.submit_response(attempt_id, "q1", "Answer for q1.")
    if att_c3 != "NO_EVIDENCE":
        session.submit_response(attempt_id, "q3", "Answer for q3.")
    session.close_early(attempt_id)

    evaluation = {
        "attempt_id": attempt_id,
        "assessment_id": world["timed_asmt"],
        "schema_version": 1,
        "criterion_results": [
            _criterion_result(
                criterion_id="c1",
                question_id="q1",
                objective_id=world["obj_1"],
                attainment=att_c1,
            ),
            _criterion_result(
                criterion_id="c2",
                question_id="q2",
                objective_id=world["obj_2"],
                attainment="NO_EVIDENCE",
            ),
            _criterion_result(
                criterion_id="c3",
                question_id="q3",
                objective_id=world["obj_1"],
                attainment=att_c3,
            ),
        ],
    }
    eval_svc.submit(attempt_id, evaluation)
    interaction_svc.consolidate(attempt_id)

    cons_id = _get_consolidation_rows(db_conn, attempt_id)[0]["consolidation_id"]
    by_obj = {row["objective_id"]: row for row in _get_evidence_rows(db_conn, cons_id)}
    assert by_obj[world["obj_1"]]["attainment"] == expected_obj1
    assert by_obj[world["obj_1"]]["rationale"].strip()
    assert by_obj[world["obj_2"]]["attainment"] == "NO_EVIDENCE"


def test_consolidate_rationale_is_deterministic_regardless_of_criterion_order(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)

    att_a, payload_a = _create_evaluated_attempt(session, eval_svc, world)

    att_b = _create_closed_attempt(
        session,
        world,
        assessment_key="untimed_asmt",
        workspace_key="ws_beta",
    )
    payload_b = copy.deepcopy(payload_a)
    payload_b["attempt_id"] = att_b
    payload_b["assessment_id"] = world["untimed_asmt"]
    payload_b["criterion_results"] = list(reversed(payload_b["criterion_results"]))
    eval_svc.submit(att_b, payload_b)

    interaction_svc.consolidate(att_a)
    interaction_svc.consolidate(att_b)

    cons_a = _get_consolidation_rows(db_conn, att_a)[0]["consolidation_id"]
    cons_b = _get_consolidation_rows(db_conn, att_b)[0]["consolidation_id"]
    ev_a = {r["objective_id"]: r for r in _get_evidence_rows(db_conn, cons_a)}
    ev_b = {r["objective_id"]: r for r in _get_evidence_rows(db_conn, cons_b)}
    assert ev_a[world["obj_1"]]["attainment"] == ev_b[world["obj_1"]]["attainment"]
    assert ev_a[world["obj_1"]]["rationale"] == ev_b[world["obj_1"]]["rationale"]
    assert (
        ev_a[world["obj_1"]]["rationale"]
        == "c1:COMPLETE (SUBMITTED); c3:NO_EVIDENCE (UNANSWERED)"
    )


@pytest.mark.parametrize(
    "bad_observations",
    [
        {"observations": []},
        {"observations": [{"objective_id": "obj-1", "kind": "MASTERED"}]},
        {"observations": [{"objective_id": "obj-1", "kind": "PRACTICED", "extra": True}]},
        {"unexpected": 1, "observations": [{"objective_id": "obj-1", "kind": "PRACTICED"}]},
        "not-a-mapping",
    ],
)
def test_consolidate_invalid_observations_leave_db_unchanged(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
    bad_observations: Any,
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)

    attempt_id, _ = _create_evaluated_attempt(session, eval_svc, world)
    with pytest.raises(IpcDomainError) as exc_info:
        interaction_svc.consolidate(attempt_id, observations=bad_observations)
    assert exc_info.value.code == "VALIDATION_ERROR"
    assert exc_info.value.exit_code == 2
    assert _get_interaction_row(db_conn, attempt_id)["disposition"] == "OPEN"
    assert _get_consolidation_rows(db_conn, attempt_id) == []
    assert _get_all_observations(db_conn) == []


def test_consolidate_unknown_observation_objective_rolls_back_atomically(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)

    attempt_id, _ = _create_evaluated_attempt(session, eval_svc, world)
    with pytest.raises(IpcDomainError) as exc_info:
        interaction_svc.consolidate(
            attempt_id,
            observations={
                "observations": [
                    {"objective_id": world["obj_1"], "kind": "PRACTICED", "note": "Valid first"},
                    {"objective_id": "obj-missing", "kind": "EXPLORED", "note": "Should rollback"},
                ]
            },
        )
    assert exc_info.value.code == "NOT_FOUND"
    assert exc_info.value.exit_code == 5
    assert _get_interaction_row(db_conn, attempt_id)["disposition"] == "OPEN"
    assert _get_consolidation_rows(db_conn, attempt_id) == []
    assert (
        db_conn.execute("SELECT COUNT(*) FROM consolidated_objective_evidence").fetchone() == (0,)
    )
    assert _get_all_observations(db_conn) == []


def test_consolidate_rejects_missing_unevaluated_abandoned_and_corrupt_evaluation(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)

    with pytest.raises(IpcDomainError) as missing_exc:
        interaction_svc.consolidate("att-missing")
    assert missing_exc.value.code == "NOT_FOUND"
    assert missing_exc.value.exit_code == 5

    # Unevaluated OPEN interaction
    uneval_id = _create_closed_attempt(session, world)
    uneval_before = _get_interaction_row(db_conn, uneval_id)
    with pytest.raises(IpcDomainError) as uneval_exc:
        interaction_svc.consolidate(uneval_id)
    assert uneval_exc.value.code == "INVALID_STATE_TRANSITION"
    assert uneval_exc.value.exit_code == 15
    assert _get_interaction_row(db_conn, uneval_id) == uneval_before
    assert _get_consolidation_rows(db_conn, uneval_id) == []
    assert db_conn.execute("SELECT COUNT(*) FROM consolidated_objective_evidence").fetchone() == (
        0,
    )
    assert _get_all_observations(db_conn) == []

    # ABANDONED evaluated interaction
    abandoned_id, _ = _create_evaluated_attempt(
        session,
        eval_svc,
        world,
        assessment_key="untimed_asmt",
        workspace_key="ws_beta",
    )
    interaction_svc.abandon(abandoned_id)
    ab_before = _get_interaction_row(db_conn, abandoned_id)
    with pytest.raises(IpcDomainError) as ab_exc:
        interaction_svc.consolidate(abandoned_id)
    assert ab_exc.value.code == "INVALID_STATE_TRANSITION"
    assert ab_exc.value.exit_code == 15
    assert _get_interaction_row(db_conn, abandoned_id) == ab_before
    assert _get_consolidation_rows(db_conn, abandoned_id) == []
    assert db_conn.execute("SELECT COUNT(*) FROM consolidated_objective_evidence").fetchone() == (
        0,
    )
    assert _get_all_observations(db_conn) == []

    # Corrupt evaluation_json on OPEN evaluated interaction
    corrupt_id, _ = _create_evaluated_attempt(session, eval_svc, world)
    interaction_svc.defer(corrupt_id)
    corrupt_before = _get_interaction_row(db_conn, corrupt_id)
    db_conn.execute(
        "UPDATE evaluations SET evaluation_json = ? WHERE attempt_id = ?",
        ("{corrupt-json", corrupt_id),
    )
    db_conn.commit()
    clocks.wall_iso = "2026-12-27T01:55:00Z"
    with pytest.raises(IpcDomainError) as corrupt_exc:
        interaction_svc.consolidate(corrupt_id)
    assert corrupt_exc.value.code == "CORRUPT"
    assert corrupt_exc.value.exit_code == 12
    assert _get_interaction_row(db_conn, corrupt_id) == corrupt_before
    assert _get_consolidation_rows(db_conn, corrupt_id) == []
    assert db_conn.execute("SELECT COUNT(*) FROM consolidated_objective_evidence").fetchone() == (
        0,
    )
    assert _get_all_observations(db_conn) == []


def test_consolidate_consolidated_disposition_without_row_raises_corrupt_exit_12(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)

    attempt_id, _ = _create_evaluated_attempt(session, eval_svc, world)
    db_conn.execute(
        "UPDATE interactions SET disposition = 'CONSOLIDATED' WHERE attempt_id = ?",
        (attempt_id,),
    )
    db_conn.commit()

    with pytest.raises(IpcDomainError) as exc_info:
        interaction_svc.consolidate(attempt_id)
    assert exc_info.value.code == "CORRUPT"
    assert exc_info.value.exit_code == 12


@pytest.mark.parametrize("mismatch_field", ["attempt_id", "assessment_id"])
def test_consolidate_mismatched_evaluation_ids_raises_corrupt_exit_12(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
    mismatch_field: str,
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)

    attempt_id, payload = _create_evaluated_attempt(session, eval_svc, world)
    bad_payload = copy.deepcopy(payload)
    bad_payload[mismatch_field] = f"other-{mismatch_field}"
    db_conn.execute(
        "UPDATE evaluations SET evaluation_json = ? WHERE attempt_id = ?",
        (json.dumps(bad_payload), attempt_id),
    )
    db_conn.commit()
    before = _get_interaction_row(db_conn, attempt_id)

    with pytest.raises(IpcDomainError) as exc_info:
        interaction_svc.consolidate(attempt_id)
    assert exc_info.value.code == "CORRUPT"
    assert exc_info.value.exit_code == 12
    assert _get_interaction_row(db_conn, attempt_id) == before
    assert _get_consolidation_rows(db_conn, attempt_id) == []
    assert db_conn.execute("SELECT COUNT(*) FROM consolidated_objective_evidence").fetchone() == (
        0,
    )
    assert _get_all_observations(db_conn) == []


def test_consolidate_unknown_evaluation_objective_rolls_back_corrupt_exit_12(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)

    attempt_id, payload = _create_evaluated_attempt(session, eval_svc, world)
    bad_payload = copy.deepcopy(payload)
    bad_payload["criterion_results"][0]["objective_id"] = "obj-unknown"
    db_conn.execute(
        "UPDATE evaluations SET evaluation_json = ? WHERE attempt_id = ?",
        (json.dumps(bad_payload), attempt_id),
    )
    db_conn.commit()
    before = _get_interaction_row(db_conn, attempt_id)

    with pytest.raises(IpcDomainError) as exc_info:
        interaction_svc.consolidate(
            attempt_id,
            observations={
                "observations": [
                    {"objective_id": world["obj_1"], "kind": "PRACTICED", "note": "Should rollback"}
                ]
            },
        )
    assert exc_info.value.code == "CORRUPT"
    assert exc_info.value.exit_code == 12
    assert _get_interaction_row(db_conn, attempt_id) == before
    assert _get_consolidation_rows(db_conn, attempt_id) == []
    assert db_conn.execute("SELECT COUNT(*) FROM consolidated_objective_evidence").fetchone() == (
        0,
    )
    assert _get_all_observations(db_conn) == []


def test_consolidate_existing_row_with_open_disposition_raises_corrupt_exit_12(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)

    attempt_id, _ = _create_evaluated_attempt(session, eval_svc, world)
    interaction_id = _get_interaction_row(db_conn, attempt_id)["interaction_id"]
    eval_row = queries.get_evaluation_by_attempt_id(db_conn, attempt_id)
    assert eval_row is not None
    db_conn.execute(
        """
        INSERT INTO consolidated_interactions (
            consolidation_id, interaction_id, attempt_id, assessment_id,
            workspace_id, evaluation_id, consolidated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "cons-orphan",
            interaction_id,
            attempt_id,
            world["timed_asmt"],
            world["ws_alpha"],
            eval_row["evaluation_id"],
            "2026-12-27T02:00:00Z",
        ),
    )
    db_conn.commit()

    with pytest.raises(IpcDomainError) as exc_info:
        interaction_svc.consolidate(attempt_id)
    assert exc_info.value.code == "CORRUPT"
    assert exc_info.value.exit_code == 12


@pytest.mark.parametrize("operation", ["defer", "reopen"])
def test_defer_and_reopen_corrupt_stored_projection_raise_corrupt_exit_12(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)

    attempt_id = _create_closed_attempt(session, world)
    if operation == "reopen":
        interaction_svc.abandon(attempt_id)

    real_get_attempt = queries.get_attempt_by_id

    def fake_get_attempt(conn: sqlite3.Connection, att_id: str) -> dict[str, Any] | None:
        row = real_get_attempt(conn, att_id)
        if row is not None and att_id == attempt_id:
            return {**row, "assessment_id": "   "}
        return row

    monkeypatch.setattr(queries, "get_attempt_by_id", fake_get_attempt)

    with pytest.raises(IpcDomainError) as exc_info:
        if operation == "defer":
            interaction_svc.defer(attempt_id)
        else:
            interaction_svc.reopen(attempt_id)
    assert exc_info.value.code == "CORRUPT"
    assert exc_info.value.exit_code == 12


def test_consolidate_retry_with_invalid_observations_raises_validation_error(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)

    attempt_id, _ = _create_evaluated_attempt(session, eval_svc, world)
    interaction_svc.consolidate(attempt_id)
    cons_before = _get_consolidation_rows(db_conn, attempt_id)

    with pytest.raises(IpcDomainError) as exc_info:
        interaction_svc.consolidate(attempt_id, observations={"observations": []})
    assert exc_info.value.code == "VALIDATION_ERROR"
    assert exc_info.value.exit_code == 2
    assert _get_consolidation_rows(db_conn, attempt_id) == cons_before
    assert _get_all_observations(db_conn) == []


def test_defer_abandon_reopen_and_defer_consolidate_clear_deferred_at(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)

    attempt_id, _ = _create_evaluated_attempt(session, eval_svc, world)

    clocks.wall_iso = "2026-12-27T01:51:00Z"
    deferred = InteractionSummary.model_validate(interaction_svc.defer(attempt_id))
    assert deferred.deferred_at == "2026-12-27T01:51:00Z"

    clocks.wall_iso = "2026-12-27T01:52:00Z"
    interaction_svc.abandon(attempt_id)
    assert _get_interaction_row(db_conn, attempt_id)["deferred_at"] is None

    clocks.wall_iso = "2026-12-27T01:53:00Z"
    reopened = InteractionSummary.model_validate(interaction_svc.reopen(attempt_id))
    assert reopened.disposition == "OPEN"
    assert reopened.deferred_at is None

    clocks.wall_iso = "2026-12-27T01:54:00Z"
    deferred_again = InteractionSummary.model_validate(interaction_svc.defer(attempt_id))
    assert deferred_again.deferred_at == "2026-12-27T01:54:00Z"

    clocks.wall_iso = "2026-12-27T01:55:00Z"
    consolidated = ConsolidationResult.model_validate(interaction_svc.consolidate(attempt_id))
    assert consolidated.status == "CONSOLIDATED"
    row = _get_interaction_row(db_conn, attempt_id)
    assert row["disposition"] == "CONSOLIDATED"
    assert row["deferred_at"] is None


def test_consolidate_idempotent_retry_skips_duplicate_rows_and_observations(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)

    attempt_id, _ = _create_evaluated_attempt(session, eval_svc, world)
    obs = {
        "observations": [
            {"objective_id": world["obj_1"], "kind": "PRACTICED", "note": "First note"}
        ]
    }
    clocks.wall_iso = "2026-12-27T02:00:00Z"
    first = ConsolidationResult.model_validate(
        interaction_svc.consolidate(attempt_id, observations=obs)
    )
    assert first.status == "CONSOLIDATED"
    assert first.consolidated_at == "2026-12-27T02:00:00Z"

    clocks.wall_iso = "2026-12-27T02:05:00Z"
    retry_with_obs = ConsolidationResult.model_validate(
        interaction_svc.consolidate(attempt_id, observations=obs)
    )
    assert retry_with_obs.status == "ALREADY_CONSOLIDATED"
    assert retry_with_obs.consolidated_at == "2026-12-27T02:00:00Z"

    retry_no_obs = ConsolidationResult.model_validate(interaction_svc.consolidate(attempt_id))
    assert retry_no_obs.status == "ALREADY_CONSOLIDATED"
    assert retry_no_obs.consolidated_at == "2026-12-27T02:00:00Z"

    cons_rows = _get_consolidation_rows(db_conn, attempt_id)
    assert len(cons_rows) == 1
    assert len(_get_evidence_rows(db_conn, cons_rows[0]["consolidation_id"])) == 2
    assert len(_get_all_observations(db_conn)) == 1


def test_consolidate_concurrent_calls_are_idempotent(tmp_path: Path) -> None:
    db_path = tmp_path / "lms.db"
    setup_clocks = _FakeClocks()
    conn = _open_file_db(db_path)
    try:
        apply_migrations(conn)
        world = _seed_world(conn, setup_clocks)
        session = _make_session_service(conn, clocks=setup_clocks)
        eval_svc = _make_evaluation_service(conn, session, clocks=setup_clocks)
        attempt_id, _ = _create_evaluated_attempt(session, eval_svc, world)
    finally:
        conn.close()

    barrier = threading.Barrier(2)
    results: list[dict[str, Any] | None] = [None, None]
    errors: list[BaseException | None] = [None, None]

    def worker(slot: int, wall_iso: str) -> None:
        worker_conn = _open_file_db(db_path)
        try:
            clocks = _FakeClocks(wall_iso=wall_iso)
            session = _make_session_service(worker_conn, clocks=clocks)
            interaction_svc = _make_interaction_service(worker_conn, session, clocks=clocks)
            barrier.wait(timeout=5.0)
            results[slot] = interaction_svc.consolidate(attempt_id)
        except BaseException as exc:  # pragma: no cover - captured for assertion
            errors[slot] = exc
        finally:
            worker_conn.close()

    t1 = threading.Thread(target=worker, args=(0, "2026-12-27T02:10:00Z"))
    t2 = threading.Thread(target=worker, args=(1, "2026-12-27T02:10:01Z"))
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)
    assert not t1.is_alive() and not t2.is_alive()
    assert errors == [None, None]
    assert results[0] is not None and results[1] is not None

    parsed = [ConsolidationResult.model_validate(r) for r in results if r is not None]
    assert sorted(r.status for r in parsed) == ["ALREADY_CONSOLIDATED", "CONSOLIDATED"]
    assert parsed[0].consolidated_at == parsed[1].consolidated_at
    assert _count_rows(db_path, "consolidated_interactions", attempt_id) == 1
    assert _count_rows(db_path, "consolidated_objective_evidence") == 2
    verify_conn = _open_file_db(db_path)
    try:
        row = _get_interaction_row(verify_conn, attempt_id)
        assert row["disposition"] == "CONSOLIDATED"
        assert row["deferred_at"] is None
    finally:
        verify_conn.close()


def test_consolidate_integrity_error_fallback_returns_already_consolidated(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _make_session_service(db_conn, clocks=clocks)
    eval_svc = _make_evaluation_service(db_conn, session, clocks=clocks)
    interaction_svc = _make_interaction_service(db_conn, session, clocks=clocks)

    attempt_id, _ = _create_evaluated_attempt(session, eval_svc, world)
    interaction_id = _get_interaction_row(db_conn, attempt_id)["interaction_id"]
    eval_row = queries.get_evaluation_by_attempt_id(db_conn, attempt_id)
    assert eval_row is not None
    evaluation_id: str = eval_row["evaluation_id"]

    # Simulate a winning concurrent writer already committed in SQLite.
    db_conn.execute(
        """
        UPDATE interactions
        SET disposition = 'CONSOLIDATED', deferred_at = NULL, updated_at = ?
        WHERE attempt_id = ?
        """,
        ("2026-12-27T02:20:00Z", attempt_id),
    )
    db_conn.execute(
        """
        INSERT INTO consolidated_interactions (
            consolidation_id, interaction_id, attempt_id, assessment_id,
            workspace_id, evaluation_id, consolidated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "cons-winner",
            interaction_id,
            attempt_id,
            world["timed_asmt"],
            world["ws_alpha"],
            evaluation_id,
            "2026-12-27T02:20:00Z",
        ),
    )
    db_conn.commit()

    # Let the losing call see a stale pre-race snapshot once so SQLite raises the real
    # UNIQUE constraint IntegrityError and write_transaction performs the real rollback.
    real_get_interaction = queries.get_interaction_by_attempt_id
    real_get_consolidated = queries.get_consolidated_interaction_by_attempt_id
    saw_stale_interaction = False
    saw_stale_consolidated = False

    def stale_once_interaction(conn: sqlite3.Connection, att_id: str) -> dict[str, Any] | None:
        nonlocal saw_stale_interaction
        row = real_get_interaction(conn, att_id)
        if row is not None and att_id == attempt_id and not saw_stale_interaction:
            saw_stale_interaction = True
            return {**row, "disposition": "OPEN", "deferred_at": "2026-12-27T01:55:00Z"}
        return row

    def stale_once_consolidated(conn: sqlite3.Connection, att_id: str) -> dict[str, Any] | None:
        nonlocal saw_stale_consolidated
        if att_id == attempt_id and not saw_stale_consolidated:
            saw_stale_consolidated = True
            return None
        return real_get_consolidated(conn, att_id)

    monkeypatch.setattr(queries, "get_interaction_by_attempt_id", stale_once_interaction)
    monkeypatch.setattr(
        queries,
        "get_consolidated_interaction_by_attempt_id",
        stale_once_consolidated,
    )

    clocks.wall_iso = "2026-12-27T02:25:00Z"
    result = ConsolidationResult.model_validate(
        interaction_svc.consolidate(
            attempt_id,
            observations={
                "observations": [
                    {
                        "objective_id": world["obj_1"],
                        "kind": "PRACTICED",
                        "note": "Loser observation must not persist.",
                    }
                ]
            },
        )
    )
    assert result.attempt_id == attempt_id
    assert result.assessment_id == world["timed_asmt"]
    assert result.status == "ALREADY_CONSOLIDATED"
    assert result.consolidated_at == "2026-12-27T02:20:00Z"

    cons_rows = _get_consolidation_rows(db_conn, attempt_id)
    assert len(cons_rows) == 1
    assert cons_rows[0]["consolidation_id"] == "cons-winner"
    assert _get_evidence_rows(db_conn, "cons-winner") == []
    assert _get_all_observations(db_conn) == []
    int_row = _get_interaction_row(db_conn, attempt_id)
    assert int_row["disposition"] == "CONSOLIDATED"
    assert int_row["deferred_at"] is None
    assert int_row["updated_at"] == "2026-12-27T02:20:00Z"
