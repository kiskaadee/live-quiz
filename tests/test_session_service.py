"""Tests for SessionService lifecycle, monotonic timing, and HTTP-seam mutations."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, urlparse

import pytest

from live_quiz.ipc.errors import IpcDomainError
from live_quiz.ipc.protocol import IpcRequest
from live_quiz.services.core import CoreService
from live_quiz.services.session import SessionService
from live_quiz.store.migrations import apply_migrations
from live_quiz.store.schema import configure_connection

_NS_PER_SECOND = 1_000_000_000
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{43,}$")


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
    http_host: str = "127.0.0.1",
    http_port: int = 8765,
) -> SessionService:
    return SessionService(
        conn,
        http_host=http_host,
        http_port=http_port,
        monotonic_clock=clocks.monotonic,
        wall_clock=clocks.wall,
    )


def _extract_token(launch_url: str) -> str:
    parsed = urlparse(launch_url)
    tokens = parse_qs(parsed.query).get("token", [])
    assert len(tokens) == 1
    return tokens[0]


def _make_two_question_questionnaire(
    objective_id: str,
    *,
    timing: dict[str, Any],
    title: str = "Session Lifecycle Quiz",
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "title": title,
        "objectives": [objective_id],
        "timing": timing,
        "questions": [
            {
                "id": "q1",
                "type": "text",
                "prompt": "Explain idempotency.",
                "objectives": [objective_id],
                "multiline": True,
            },
            {
                "id": "q2",
                "type": "select",
                "prompt": "Select valid HTTP methods.",
                "objectives": [objective_id],
                "selection_mode": "multiple",
                "options": [
                    {"id": "get", "label": "GET"},
                    {"id": "put", "label": "PUT"},
                ],
            },
        ],
    }


def _make_two_question_rubric(objective_id: str) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "criteria": [
            {
                "criterion_id": "c1",
                "question_id": "q1",
                "objective_id": objective_id,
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
                "objective_id": objective_id,
                "expected_answer": "get,put",
                "attainment_levels": {
                    "COMPLETE": "Selects GET and PUT.",
                    "PARTIAL": "Selects one valid option.",
                    "INSUFFICIENT": "Selects none.",
                },
                "failure_modes": ["OMISSION"],
                "misconception_signatures": ["Misses PUT"],
            },
        ],
    }


def _make_three_question_questionnaire(
    objective_id: str,
    *,
    timing: dict[str, Any],
    title: str = "Three-Question Lifecycle Quiz",
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "title": title,
        "objectives": [objective_id],
        "timing": timing,
        "questions": [
            {
                "id": "q1",
                "type": "text",
                "prompt": "Explain idempotency.",
                "objectives": [objective_id],
                "multiline": True,
            },
            {
                "id": "q2",
                "type": "select",
                "prompt": "Select valid HTTP methods.",
                "objectives": [objective_id],
                "selection_mode": "multiple",
                "options": [
                    {"id": "get", "label": "GET"},
                    {"id": "put", "label": "PUT"},
                ],
            },
            {
                "id": "q3",
                "type": "code",
                "prompt": "Write an idempotent helper.",
                "objectives": [objective_id],
                "language": "python",
                "initial_buffer": "def handle(x):\n    pass\n",
            },
        ],
    }


def _make_three_question_rubric(objective_id: str) -> dict[str, Any]:
    base = _make_two_question_rubric(objective_id)
    base["criteria"].append(
        {
            "criterion_id": "c3",
            "question_id": "q3",
            "objective_id": objective_id,
            "expected_answer": "Returns deterministic state without duplicate side effects.",
            "attainment_levels": {
                "COMPLETE": "Idempotent implementation.",
                "PARTIAL": "Partially handles repeats.",
                "INSUFFICIENT": "Not idempotent.",
            },
            "failure_modes": ["LOGICAL"],
            "misconception_signatures": ["Appends on every call"],
        }
    )
    return base


def _make_all_primitives_questionnaire(
    objective_id: str,
    *,
    timing: dict[str, Any],
    title: str = "All Primitives Quiz",
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "title": title,
        "objectives": [objective_id],
        "timing": timing,
        "questions": [
            {
                "id": "q_text",
                "type": "text",
                "prompt": "Define atomicity.",
                "objectives": [objective_id],
                "multiline": False,
            },
            {
                "id": "q_code",
                "type": "code",
                "prompt": "Implement a swap.",
                "objectives": [objective_id],
                "language": "python",
                "initial_buffer": "",
            },
            {
                "id": "q_single",
                "type": "select",
                "prompt": "Pick one.",
                "objectives": [objective_id],
                "selection_mode": "single",
                "options": [
                    {"id": "a", "label": "Alpha"},
                    {"id": "b", "label": "Beta"},
                ],
            },
            {
                "id": "q_multi",
                "type": "select",
                "prompt": "Pick any.",
                "objectives": [objective_id],
                "selection_mode": "multiple",
                "options": [
                    {"id": "x", "label": "X"},
                    {"id": "y", "label": "Y"},
                ],
            },
            {
                "id": "q_map_order",
                "type": "mapping",
                "prompt": "Order the steps.",
                "objectives": [objective_id],
                "mapping_mode": "order",
                "items": [
                    {"id": "s1", "label": "Step 1"},
                    {"id": "s2", "label": "Step 2"},
                ],
            },
            {
                "id": "q_map_assoc",
                "type": "mapping",
                "prompt": "Associate items.",
                "objectives": [objective_id],
                "mapping_mode": "associate",
                "items": [
                    {"id": "k1", "label": "Key 1"},
                    {"id": "k2", "label": "Key 2"},
                ],
                "targets": [
                    {"id": "v1", "label": "Val 1"},
                    {"id": "v2", "label": "Val 2"},
                ],
            },
        ],
    }


def _make_all_primitives_rubric(objective_id: str) -> dict[str, Any]:
    qids = ("q_text", "q_code", "q_single", "q_multi", "q_map_order", "q_map_assoc")
    return {
        "schema_version": 1,
        "criteria": [
            {
                "criterion_id": f"c_{qid}",
                "question_id": qid,
                "objective_id": objective_id,
                "expected_answer": "Expected answer.",
                "attainment_levels": {
                    "COMPLETE": "Complete.",
                    "PARTIAL": "Partial.",
                    "INSUFFICIENT": "Insufficient.",
                },
                "failure_modes": ["CONCEPTUAL"],
                "misconception_signatures": ["Common mistake"],
            }
            for qid in qids
        ],
    }


def _register_assessment(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    *,
    workspace_id: str,
    questionnaire: dict[str, Any],
    rubric: dict[str, Any],
) -> str:
    core = CoreService(db_conn, clock=clocks.wall)
    registered = core.dispatch(
        IpcRequest(
            method="assessment.register",
            params={
                "workspace_id": workspace_id,
                "questionnaire": questionnaire,
                "rubric": rubric,
            },
        )
    )
    return str(registered["assessment_id"])


def _get_attempt_row(conn: sqlite3.Connection, attempt_id: str) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT status, accumulated_active_ns, time_limit_ns, terminated_at, updated_at
        FROM attempts
        WHERE attempt_id = ?
        """,
        (attempt_id,),
    ).fetchone()
    assert row is not None
    return {
        "status": str(row[0]),
        "accumulated_active_ns": int(row[1]),
        "time_limit_ns": int(row[2]) if row[2] is not None else None,
        "terminated_at": str(row[3]) if row[3] is not None else None,
        "updated_at": str(row[4]),
    }


def _get_responses(conn: sqlite3.Connection, attempt_id: str) -> dict[str, tuple[str, Any]]:
    rows = conn.execute(
        """
        SELECT question_id, response_status, payload_json
        FROM attempt_responses
        WHERE attempt_id = ?
        ORDER BY question_id
        """,
        (attempt_id,),
    ).fetchall()
    result: dict[str, tuple[str, Any]] = {}
    for question_id, status, payload_json in rows:
        payload = json.loads(payload_json) if payload_json is not None else None
        result[str(question_id)] = (str(status), payload)
    return result


def _get_interaction_rows(conn: sqlite3.Connection, attempt_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT interaction_id, disposition, deferred_at
        FROM interactions
        WHERE attempt_id = ?
        """,
        (attempt_id,),
    ).fetchall()
    return [
        {
            "interaction_id": str(row[0]),
            "disposition": str(row[1]),
            "deferred_at": str(row[2]) if row[2] is not None else None,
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
    obj = core.dispatch(
        IpcRequest(
            method="catalog.add_objective",
            params={
                "title": "Understand HTTP idempotency",
                "evidence": "Explains idempotency and identifies idempotent methods.",
                "competency_ids": [],
            },
        )
    )
    timed = core.dispatch(
        IpcRequest(
            method="assessment.register",
            params={
                "workspace_id": ws_alpha["workspace_id"],
                "questionnaire": _make_two_question_questionnaire(
                    obj["objective_id"],
                    timing={"mode": "timed", "time_limit_seconds": 60},
                    title="Timed Quiz",
                ),
                "rubric": _make_two_question_rubric(obj["objective_id"]),
            },
        )
    )
    untimed = core.dispatch(
        IpcRequest(
            method="assessment.register",
            params={
                "workspace_id": ws_beta["workspace_id"],
                "questionnaire": _make_two_question_questionnaire(
                    obj["objective_id"],
                    timing={"mode": "untimed", "time_limit_seconds": None},
                    title="Untimed Quiz",
                ),
                "rubric": _make_two_question_rubric(obj["objective_id"]),
            },
        )
    )
    return {
        "ws_alpha": ws_alpha["workspace_id"],
        "ws_beta": ws_beta["workspace_id"],
        "obj_id": obj["objective_id"],
        "timed_asmt": timed["assessment_id"],
        "untimed_asmt": untimed["assessment_id"],
    }


def test_start_timed_ipv4_and_single_use_token(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    svc = _make_session_service(db_conn, clocks=clocks, http_host="127.0.0.1", http_port=9123)

    started = svc.start(world["timed_asmt"], world["ws_alpha"])

    assert started["assessment_id"] == world["timed_asmt"]
    assert started["workspace_id"] == world["ws_alpha"]
    assert started["status"] == "ACTIVE"
    assert started["accumulated_active_ns"] == 0
    assert started["time_limit_ns"] == 60 * _NS_PER_SECOND
    assert started["created_at"] == clocks.wall_iso
    assert started["attempt_id"]

    parsed = urlparse(str(started["launch_url"]))
    assert parsed.scheme == "http"
    assert parsed.hostname == "127.0.0.1"
    assert parsed.port == 9123
    assert parsed.path == "/session/bootstrap"

    token = _extract_token(started["launch_url"])
    assert _TOKEN_RE.fullmatch(token) is not None

    assert _get_responses(db_conn, started["attempt_id"]) == {
        "q1": ("UNANSWERED", None),
        "q2": ("UNANSWERED", None),
    }

    assert svc.redeem_bootstrap_token("unknown-token") is None
    assert svc.redeem_bootstrap_token(token) == started["attempt_id"]
    assert svc.redeem_bootstrap_token(token) is None


def test_start_untimed_ipv6_launch_url(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    svc = _make_session_service(db_conn, clocks=clocks, http_host="::1", http_port=9234)

    started = svc.start(world["untimed_asmt"], world["ws_beta"])

    assert started["status"] == "ACTIVE"
    assert started["time_limit_ns"] is None
    assert started["launch_url"].startswith("http://[::1]:9234/session/bootstrap?token=")

    token = _extract_token(started["launch_url"])
    assert _TOKEN_RE.fullmatch(token) is not None
    assert svc.redeem_bootstrap_token(token) == started["attempt_id"]


def test_start_enforces_single_active_daemon_wide_and_workspace_scope(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    svc = _make_session_service(db_conn, clocks=clocks)

    with pytest.raises(IpcDomainError) as missing_exc:
        svc.start("asmt-missing", world["ws_alpha"])
    assert missing_exc.value.code == "NOT_FOUND"
    assert missing_exc.value.exit_code == 5

    with pytest.raises(IpcDomainError) as cross_ws_exc:
        svc.start(world["timed_asmt"], world["ws_beta"])
    assert cross_ws_exc.value.code == "NOT_FOUND"
    assert cross_ws_exc.value.exit_code == 5

    first = svc.start(world["timed_asmt"], world["ws_alpha"])

    with pytest.raises(IpcDomainError) as active_exc:
        svc.start(world["untimed_asmt"], world["ws_beta"])
    assert active_exc.value.code == "ACTIVE_SESSION_EXISTS"
    assert active_exc.value.exit_code == 6

    svc.pause(first["attempt_id"])
    second = svc.start(world["untimed_asmt"], world["ws_beta"])
    assert second["status"] == "ACTIVE"
    assert second["attempt_id"] != first["attempt_id"]


def test_ac_tim_01_wall_clock_jumps_do_not_affect_active_time(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    svc = _make_session_service(db_conn, clocks=clocks)
    started = svc.start(world["timed_asmt"], world["ws_alpha"])
    attempt_id = started["attempt_id"]

    # Jump wall clock forward 10 hours while monotonic advances only 5 seconds.
    clocks.wall_iso = "2026-12-26T17:00:00Z"
    clocks.mono_ns += 5 * _NS_PER_SECOND
    paused = svc.pause(attempt_id)
    assert paused["accumulated_active_ns"] == 5 * _NS_PER_SECOND
    assert paused["time_limit_ns"] == 60 * _NS_PER_SECOND
    assert _get_attempt_row(db_conn, attempt_id)["accumulated_active_ns"] == 5 * _NS_PER_SECOND
    assert _get_attempt_row(db_conn, attempt_id)["time_limit_ns"] == 60 * _NS_PER_SECOND

    # While paused, advance both clocks sharply; paused duration must not count.
    clocks.wall_iso = "2025-01-01T00:00:00Z"
    clocks.mono_ns += 500 * _NS_PER_SECOND
    resumed = svc.resume(attempt_id)
    assert resumed["time_limit_ns"] == 60 * _NS_PER_SECOND

    # Jump wall clock forward 2 years while monotonic advances only 10 seconds.
    clocks.wall_iso = "2028-12-26T07:00:00Z"
    clocks.mono_ns += 10 * _NS_PER_SECOND
    assert svc.admit_deadline() is False
    assert svc.checkpoint_active() is True

    row = _get_attempt_row(db_conn, attempt_id)
    assert row["status"] == "ACTIVE"
    assert row["accumulated_active_ns"] == 15 * _NS_PER_SECOND
    assert row["time_limit_ns"] == 60 * _NS_PER_SECOND


def test_ac_tim_02_lazy_deadline_admission_caps_time_and_opens_interaction(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    svc = _make_session_service(db_conn, clocks=clocks)
    started = svc.start(world["timed_asmt"], world["ws_alpha"])
    attempt_id = started["attempt_id"]
    token = _extract_token(started["launch_url"])

    clocks.mono_ns += 90 * _NS_PER_SECOND
    clocks.wall_iso = "2026-12-26T07:01:30Z"

    assert svc.admit_deadline() is True
    assert svc.admit_deadline() is False

    row = _get_attempt_row(db_conn, attempt_id)
    assert row["status"] == "TIMED_OUT"
    assert row["accumulated_active_ns"] == 60 * _NS_PER_SECOND
    assert row["terminated_at"] == clocks.wall_iso

    interactions = _get_interaction_rows(db_conn, attempt_id)
    assert len(interactions) == 1
    assert interactions[0]["disposition"] == "OPEN"

    assert svc.redeem_bootstrap_token(token) is None

    for action in (
        lambda: svc.pause(attempt_id),
        lambda: svc.autosave_response(attempt_id, "q1", "draft"),
        lambda: svc.submit_response(attempt_id, "q1", "final"),
        lambda: svc.complete_attempt(attempt_id),
    ):
        with pytest.raises(IpcDomainError) as exc:
            action()
        assert exc.value.code == "INVALID_STATE_TRANSITION"
        assert exc.value.exit_code == 15


def test_pause_triggers_lazy_timeout_when_deadline_crossed(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    svc = _make_session_service(db_conn, clocks=clocks)
    started = svc.start(world["timed_asmt"], world["ws_alpha"])
    attempt_id = started["attempt_id"]
    token = _extract_token(started["launch_url"])

    clocks.mono_ns += 65 * _NS_PER_SECOND
    with pytest.raises(IpcDomainError) as exc:
        svc.pause(attempt_id)
    assert exc.value.code == "INVALID_STATE_TRANSITION"
    assert exc.value.exit_code == 15

    row = _get_attempt_row(db_conn, attempt_id)
    assert row["status"] == "TIMED_OUT"
    assert row["accumulated_active_ns"] == 60 * _NS_PER_SECOND
    assert row["terminated_at"] is not None
    assert len(_get_interaction_rows(db_conn, attempt_id)) == 1
    assert svc.redeem_bootstrap_token(token) is None


def test_ac_sec_04_05_pause_resume_tokens_and_error_guards(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    svc = _make_session_service(db_conn, clocks=clocks)

    with pytest.raises(IpcDomainError) as pause_missing:
        svc.pause("att-missing")
    assert pause_missing.value.code == "NOT_FOUND"
    assert pause_missing.value.exit_code == 5

    with pytest.raises(IpcDomainError) as resume_missing:
        svc.resume("att-missing")
    assert resume_missing.value.code == "NOT_FOUND"
    assert resume_missing.value.exit_code == 5

    first = svc.start(world["timed_asmt"], world["ws_alpha"])
    first_id = first["attempt_id"]
    old_token = _extract_token(first["launch_url"])

    with pytest.raises(IpcDomainError) as resume_active:
        svc.resume(first_id)
    assert resume_active.value.code == "INVALID_STATE_TRANSITION"
    assert resume_active.value.exit_code == 15

    clocks.mono_ns += 12 * _NS_PER_SECOND
    paused = svc.pause(first_id)
    assert paused["status"] == "PAUSED"
    assert paused["accumulated_active_ns"] == 12 * _NS_PER_SECOND
    assert svc.redeem_bootstrap_token(old_token) is None

    with pytest.raises(IpcDomainError) as pause_again:
        svc.pause(first_id)
    assert pause_again.value.code == "INVALID_STATE_TRANSITION"
    assert pause_again.value.exit_code == 15

    second = svc.start(world["untimed_asmt"], world["ws_beta"])
    with pytest.raises(IpcDomainError) as resume_conflict:
        svc.resume(first_id)
    assert resume_conflict.value.code == "ACTIVE_SESSION_EXISTS"
    assert resume_conflict.value.exit_code == 6

    svc.close_early(second["attempt_id"])

    with pytest.raises(IpcDomainError) as resume_terminal:
        svc.resume(second["attempt_id"])
    assert resume_terminal.value.code == "INVALID_STATE_TRANSITION"
    assert resume_terminal.value.exit_code == 15

    resumed = svc.resume(first_id)
    assert resumed["status"] == "ACTIVE"
    assert resumed["accumulated_active_ns"] == 12 * _NS_PER_SECOND
    new_token = _extract_token(resumed["launch_url"])
    assert _TOKEN_RE.fullmatch(new_token) is not None
    assert new_token != old_token
    assert svc.redeem_bootstrap_token(new_token) == first_id


def test_checkpoint_active_persists_elapsed_and_triggers_timeout(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    svc = _make_session_service(db_conn, clocks=clocks)
    assert svc.checkpoint_active() is False

    started = svc.start(world["timed_asmt"], world["ws_alpha"])
    attempt_id = started["attempt_id"]
    token = _extract_token(started["launch_url"])

    clocks.mono_ns += 20 * _NS_PER_SECOND
    assert svc.checkpoint_active() is True
    row = _get_attempt_row(db_conn, attempt_id)
    assert row["status"] == "ACTIVE"
    assert row["accumulated_active_ns"] == 20 * _NS_PER_SECOND

    # Repeated checkpoint at same monotonic instant must not double-count.
    assert svc.checkpoint_active() is True
    assert _get_attempt_row(db_conn, attempt_id)["accumulated_active_ns"] == 20 * _NS_PER_SECOND

    # Crossing the remaining 40 seconds transitions to TIMED_OUT.
    clocks.mono_ns += 45 * _NS_PER_SECOND
    assert svc.checkpoint_active() is True
    final_row = _get_attempt_row(db_conn, attempt_id)
    assert final_row["status"] == "TIMED_OUT"
    assert final_row["accumulated_active_ns"] == 60 * _NS_PER_SECOND
    assert final_row["terminated_at"] is not None
    assert len(_get_interaction_rows(db_conn, attempt_id)) == 1
    assert svc.redeem_bootstrap_token(token) is None


def test_http_seam_autosave_submit_blank_and_complete_gating(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    svc = _make_session_service(db_conn, clocks=clocks)
    started = svc.start(world["timed_asmt"], world["ws_alpha"])
    attempt_id = started["attempt_id"]
    token = _extract_token(started["launch_url"])

    # Cannot complete while questions are UNANSWERED.
    with pytest.raises(IpcDomainError) as unanswered_exc:
        svc.complete_attempt(attempt_id)
    assert unanswered_exc.value.code == "INVALID_STATE_TRANSITION"
    assert unanswered_exc.value.exit_code == 15

    # Unknown question rejected cleanly.
    with pytest.raises(IpcDomainError) as unknown_q_exc:
        svc.autosave_response(attempt_id, "q-nonexistent", "text")
    assert unknown_q_exc.value.code == "NOT_FOUND"
    assert unknown_q_exc.value.exit_code == 5

    # Autosave records DRAFT state and blocks completion.
    svc.autosave_response(attempt_id, "q1", "work in progress")
    assert _get_responses(db_conn, attempt_id)["q1"] == ("DRAFT", "work in progress")

    with pytest.raises(IpcDomainError) as draft_exc:
        svc.complete_attempt(attempt_id)
    assert draft_exc.value.code == "INVALID_STATE_TRANSITION"
    assert draft_exc.value.exit_code == 15

    # Submit explicit blank values for both questions.
    svc.submit_response(attempt_id, "q1", "")
    svc.submit_response(attempt_id, "q2", [])
    assert _get_responses(db_conn, attempt_id) == {
        "q1": ("SUBMITTED", ""),
        "q2": ("SUBMITTED", []),
    }

    clocks.mono_ns += 18 * _NS_PER_SECOND
    clocks.wall_iso = "2026-12-26T07:00:18Z"
    completed = svc.complete_attempt(attempt_id)
    assert completed["status"] == "COMPLETED"
    assert completed["accumulated_active_ns"] == 18 * _NS_PER_SECOND

    row = _get_attempt_row(db_conn, attempt_id)
    assert row["status"] == "COMPLETED"
    assert row["terminated_at"] == clocks.wall_iso

    interactions = _get_interaction_rows(db_conn, attempt_id)
    assert len(interactions) == 1
    assert interactions[0]["disposition"] == "OPEN"
    assert svc.redeem_bootstrap_token(token) is None

    with pytest.raises(IpcDomainError) as repeat_exc:
        svc.complete_attempt(attempt_id)
    assert repeat_exc.value.code == "INVALID_STATE_TRANSITION"
    assert repeat_exc.value.exit_code == 15


def test_http_seam_rejects_paused_attempt(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    svc = _make_session_service(db_conn, clocks=clocks)
    started = svc.start(world["untimed_asmt"], world["ws_beta"])
    attempt_id = started["attempt_id"]
    svc.pause(attempt_id)

    for action in (
        lambda: svc.autosave_response(attempt_id, "q1", "draft"),
        lambda: svc.submit_response(attempt_id, "q1", "submitted"),
        lambda: svc.complete_attempt(attempt_id),
    ):
        with pytest.raises(IpcDomainError) as exc:
            action()
        assert exc.value.code == "INVALID_STATE_TRANSITION"
        assert exc.value.exit_code == 15


def test_close_early_from_active_and_paused(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    svc = _make_session_service(db_conn, clocks=clocks)

    with pytest.raises(IpcDomainError) as missing_exc:
        svc.close_early("att-missing")
    assert missing_exc.value.code == "NOT_FOUND"
    assert missing_exc.value.exit_code == 5

    # Close early from ACTIVE.
    first = svc.start(world["timed_asmt"], world["ws_alpha"])
    first_id = first["attempt_id"]
    first_token = _extract_token(first["launch_url"])
    clocks.mono_ns += 7 * _NS_PER_SECOND
    closed_first = svc.close_early(first_id)
    assert closed_first["status"] == "CLOSED_EARLY"
    assert closed_first["accumulated_active_ns"] == 7 * _NS_PER_SECOND
    assert _get_attempt_row(db_conn, first_id)["terminated_at"] is not None
    assert [r["disposition"] for r in _get_interaction_rows(db_conn, first_id)] == ["OPEN"]
    assert svc.redeem_bootstrap_token(first_token) is None

    with pytest.raises(IpcDomainError) as repeat_exc:
        svc.close_early(first_id)
    assert repeat_exc.value.code == "INVALID_STATE_TRANSITION"
    assert repeat_exc.value.exit_code == 15

    # Close early from PAUSED without counting paused duration.
    second = svc.start(world["untimed_asmt"], world["ws_beta"])
    second_id = second["attempt_id"]
    clocks.mono_ns += 11 * _NS_PER_SECOND
    svc.pause(second_id)
    second_token = _extract_token(second["launch_url"])
    clocks.mono_ns += 300 * _NS_PER_SECOND
    closed_second = svc.close_early(second_id)
    assert closed_second["status"] == "CLOSED_EARLY"
    assert closed_second["accumulated_active_ns"] == 11 * _NS_PER_SECOND
    assert _get_attempt_row(db_conn, second_id)["terminated_at"] is not None
    assert [r["disposition"] for r in _get_interaction_rows(db_conn, second_id)] == ["OPEN"]
    assert svc.redeem_bootstrap_token(second_token) is None


def test_exact_deadline_boundary(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    svc = _make_session_service(db_conn, clocks=clocks)
    started = svc.start(world["timed_asmt"], world["ws_alpha"])
    attempt_id = started["attempt_id"]
    token = _extract_token(started["launch_url"])
    limit_ns = 60 * _NS_PER_SECOND

    # One nanosecond before deadline must remain ACTIVE.
    clocks.mono_ns += limit_ns - 1
    assert svc.admit_deadline() is False
    assert svc.checkpoint_active() is True
    row_before = _get_attempt_row(db_conn, attempt_id)
    assert row_before["status"] == "ACTIVE"
    assert row_before["accumulated_active_ns"] == limit_ns - 1

    # Exactly at deadline must transition to TIMED_OUT.
    clocks.mono_ns += 1
    assert svc.admit_deadline() is True
    row_at = _get_attempt_row(db_conn, attempt_id)
    assert row_at["status"] == "TIMED_OUT"
    assert row_at["accumulated_active_ns"] == limit_ns
    assert row_at["terminated_at"] is not None
    assert [r["disposition"] for r in _get_interaction_rows(db_conn, attempt_id)] == ["OPEN"]
    assert svc.redeem_bootstrap_token(token) is None


@pytest.mark.parametrize("method_name", ["autosave_response", "submit_response"])
@pytest.mark.parametrize(
    ("question_id", "bad_payload"),
    [
        ("q_text", None),
        ("q_text", 123),
        ("q_text", True),
        ("q_text", [1, 2]),
        ("q_text", {"k": 1}),
        ("q_text", float("nan")),
        ("q_text", ["a", "b"]),
        ("q_single", ["a"]),
        ("q_code", ["print(1)"]),
        ("q_multi", "x"),
        ("q_multi", [1]),
        ("q_map_order", "s1"),
        ("q_map_order", [1]),
        ("q_map_order", [True]),
        ("q_map_assoc", "k1"),
        ("q_map_assoc", {1: "v"}),
        ("q_map_assoc", {"k": 1}),
        pytest.param("q_text", "x" * (1024 * 1024 + 1), id="q_text-oversized_1mb_plus_1"),
        pytest.param(
            "q_text",
            "é" * (1024 * 1024 // 2),
            id="q_text-multibyte_utf8_exceeds_1mb_bytes",
        ),
    ],
)
def test_response_payload_validation_rejects_invalid_and_oversized_inputs(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
    method_name: str,
    question_id: str,
    bad_payload: Any,
) -> None:
    asmt_id = _register_assessment(
        db_conn,
        clocks,
        workspace_id=world["ws_alpha"],
        questionnaire=_make_all_primitives_questionnaire(
            world["obj_id"],
            timing={"mode": "untimed", "time_limit_seconds": None},
        ),
        rubric=_make_all_primitives_rubric(world["obj_id"]),
    )
    svc = _make_session_service(db_conn, clocks=clocks)
    attempt_id = svc.start(asmt_id, world["ws_alpha"])["attempt_id"]

    action = getattr(svc, method_name)
    with pytest.raises(IpcDomainError) as exc:
        action(attempt_id, question_id, bad_payload)
    assert exc.value.code == "VALIDATION_ERROR"
    assert exc.value.exit_code == 2
    assert _get_responses(db_conn, attempt_id)[question_id] == ("UNANSWERED", None)


@pytest.mark.parametrize("method_name", ["autosave_response", "submit_response"])
@pytest.mark.parametrize("question_id", ["q_text", "q_code", "q_single"])
def test_response_payload_accepts_explicit_empty_string_for_string_primitives(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
    method_name: str,
    question_id: str,
) -> None:
    asmt_id = _register_assessment(
        db_conn,
        clocks,
        workspace_id=world["ws_alpha"],
        questionnaire=_make_all_primitives_questionnaire(
            world["obj_id"],
            timing={"mode": "untimed", "time_limit_seconds": None},
        ),
        rubric=_make_all_primitives_rubric(world["obj_id"]),
    )
    svc = _make_session_service(db_conn, clocks=clocks)
    attempt_id = svc.start(asmt_id, world["ws_alpha"])["attempt_id"]
    expected_status = "DRAFT" if method_name == "autosave_response" else "SUBMITTED"

    action = getattr(svc, method_name)
    result = action(attempt_id, question_id, "")
    assert result["response_status"] == expected_status
    assert _get_responses(db_conn, attempt_id)[question_id] == (expected_status, "")


@pytest.mark.parametrize("method_name", ["autosave_response", "submit_response"])
@pytest.mark.parametrize(
    ("question_id", "valid_payload"),
    [
        ("q_map_order", ["a", "b"]),
        ("q_map_order", []),
        ("q_map_assoc", {"k": "v"}),
        ("q_map_assoc", {}),
    ],
)
def test_response_payload_accepts_valid_mapping_primitives(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
    method_name: str,
    question_id: str,
    valid_payload: Any,
) -> None:
    """CR-35: Accept valid list[str]/dict[str, str] (including empty) for mapping questions."""
    asmt_id = _register_assessment(
        db_conn,
        clocks,
        workspace_id=world["ws_alpha"],
        questionnaire=_make_all_primitives_questionnaire(
            world["obj_id"],
            timing={"mode": "untimed", "time_limit_seconds": None},
        ),
        rubric=_make_all_primitives_rubric(world["obj_id"]),
    )
    svc = _make_session_service(db_conn, clocks=clocks)
    attempt_id = svc.start(asmt_id, world["ws_alpha"])["attempt_id"]
    expected_status = "DRAFT" if method_name == "autosave_response" else "SUBMITTED"

    action = getattr(svc, method_name)
    result = action(attempt_id, question_id, valid_payload)
    assert result["response_status"] == expected_status
    assert _get_responses(db_conn, attempt_id)[question_id] == (expected_status, valid_payload)


def test_response_payload_accepts_exact_max_byte_size(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    """CR-35: Exact MAX_RESPONSE_PAYLOAD_BYTES JSON-encoded payload is accepted."""
    svc = _make_session_service(db_conn, clocks=clocks)
    attempt_id = svc.start(world["untimed_asmt"], world["ws_beta"])["attempt_id"]
    # JSON quotes add 2 bytes around the ASCII string.
    exact_payload = "a" * (1024 * 1024 - 2)

    result = svc.submit_response(attempt_id, "q1", exact_payload)
    assert result["response_status"] == "SUBMITTED"
    assert _get_responses(db_conn, attempt_id)["q1"] == ("SUBMITTED", exact_payload)


def test_adopt_preexisting_active_attempt_with_reset_monotonic_clock(
    db_conn: sqlite3.Connection,
    world: dict[str, str],
) -> None:
    limit_ns = 60 * _NS_PER_SECOND
    clocks1 = _FakeClocks(mono_ns=100 * _NS_PER_SECOND, wall_iso="2026-12-26T07:00:00Z")
    svc1 = _make_session_service(db_conn, clocks=clocks1)
    attempt_id = svc1.start(world["timed_asmt"], world["ws_alpha"])["attempt_id"]

    clocks1.mono_ns += 45 * _NS_PER_SECOND
    assert svc1.checkpoint_active() is True
    assert _get_attempt_row(db_conn, attempt_id)["accumulated_active_ns"] == 45 * _NS_PER_SECOND

    # Simulate a fresh daemon process whose monotonic clock restarted lower than before.
    clocks2 = _FakeClocks(mono_ns=1 * _NS_PER_SECOND, wall_iso="2026-12-26T07:01:00Z")
    svc2 = _make_session_service(db_conn, clocks=clocks2)

    assert svc2.checkpoint_active() is True
    adopted_row = _get_attempt_row(db_conn, attempt_id)
    assert adopted_row["status"] == "ACTIVE"
    assert adopted_row["accumulated_active_ns"] == 45 * _NS_PER_SECOND

    clocks2.mono_ns += 10 * _NS_PER_SECOND
    paused = svc2.pause(attempt_id)
    assert paused["status"] == "PAUSED"
    assert paused["accumulated_active_ns"] == 55 * _NS_PER_SECOND
    assert paused["time_limit_ns"] == limit_ns

    svc2.resume(attempt_id)
    clocks2.mono_ns += 5 * _NS_PER_SECOND
    assert svc2.admit_deadline() is True
    final_row = _get_attempt_row(db_conn, attempt_id)
    assert final_row["status"] == "TIMED_OUT"
    assert final_row["accumulated_active_ns"] == limit_ns
    assert final_row["terminated_at"] is not None


def test_checkpoint_active_never_writes_over_limit_active_row_across_clock_reads(
    db_conn: sqlite3.Connection,
    world: dict[str, str],
) -> None:
    limit_ns = 60 * _NS_PER_SECOND
    # Call 1 (start): 0; Call 2 (admit_deadline inside checkpoint): limit_ns - 1;
    # Call 3+ (checkpoint persistence read): limit_ns + 500.
    readings = iter([0, limit_ns - 1, limit_ns + 500])

    def scripted_monotonic() -> int:
        return next(readings, limit_ns + 500)

    svc = SessionService(
        db_conn,
        http_host="127.0.0.1",
        http_port=8765,
        monotonic_clock=scripted_monotonic,
        wall_clock=lambda: "2026-12-26T07:01:00Z",
    )
    started = svc.start(world["timed_asmt"], world["ws_alpha"])
    attempt_id = started["attempt_id"]
    token = _extract_token(started["launch_url"])

    assert svc.checkpoint_active() is True
    row = _get_attempt_row(db_conn, attempt_id)
    assert row["status"] == "TIMED_OUT"
    assert row["accumulated_active_ns"] == limit_ns
    assert row["terminated_at"] is not None
    assert [r["disposition"] for r in _get_interaction_rows(db_conn, attempt_id)] == ["OPEN"]
    assert svc.redeem_bootstrap_token(token) is None


@pytest.mark.parametrize(
    "operation",
    [
        "autosave_response",
        "submit_response",
        "complete_attempt",
        "pause",
        "close_early",
        "resume",
    ],
)
@pytest.mark.parametrize("at_limit", [False, True])
def test_exact_deadline_boundary_matrix(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
    operation: str,
    at_limit: bool,
) -> None:
    limit_ns = 60 * _NS_PER_SECOND
    target_ns = limit_ns if at_limit else limit_ns - 1
    svc = _make_session_service(db_conn, clocks=clocks)
    started = svc.start(world["timed_asmt"], world["ws_alpha"])
    attempt_id = started["attempt_id"]
    token = _extract_token(started["launch_url"])

    if operation == "complete_attempt":
        svc.submit_response(attempt_id, "q1", "answer 1")
        svc.submit_response(attempt_id, "q2", ["get", "put"])

    if operation == "resume":
        svc.pause(attempt_id)
        db_conn.execute(
            "UPDATE attempts SET accumulated_active_ns = ? WHERE attempt_id = ?",
            (target_ns, attempt_id),
        )
        db_conn.commit()
    else:
        clocks.mono_ns += target_ns

    def invoke() -> dict[str, Any]:
        if operation == "autosave_response":
            return svc.autosave_response(attempt_id, "q1", "draft")
        if operation == "submit_response":
            return svc.submit_response(attempt_id, "q1", "submitted")
        if operation == "complete_attempt":
            return svc.complete_attempt(attempt_id)
        if operation == "pause":
            return svc.pause(attempt_id)
        if operation == "close_early":
            return svc.close_early(attempt_id)
        return svc.resume(attempt_id)

    if at_limit:
        with pytest.raises(IpcDomainError) as exc:
            invoke()
        assert exc.value.code == "INVALID_STATE_TRANSITION"
        assert exc.value.exit_code == 15
        row = _get_attempt_row(db_conn, attempt_id)
        assert row["status"] == "TIMED_OUT"
        assert row["accumulated_active_ns"] == limit_ns
        assert row["terminated_at"] is not None
        assert [r["disposition"] for r in _get_interaction_rows(db_conn, attempt_id)] == ["OPEN"]
        assert svc.redeem_bootstrap_token(token) is None
        if operation in ("autosave_response", "submit_response"):
            assert _get_responses(db_conn, attempt_id)["q1"] == ("UNANSWERED", None)
        return

    result = invoke()
    if operation == "autosave_response":
        assert result["response_status"] == "DRAFT"
        assert _get_attempt_row(db_conn, attempt_id)["status"] == "ACTIVE"
    elif operation == "submit_response":
        assert result["response_status"] == "SUBMITTED"
        assert _get_attempt_row(db_conn, attempt_id)["status"] == "ACTIVE"
    elif operation == "complete_attempt":
        assert result["status"] == "COMPLETED"
        assert result["accumulated_active_ns"] == limit_ns - 1
    elif operation == "pause":
        assert result["status"] == "PAUSED"
        assert result["accumulated_active_ns"] == limit_ns - 1
        assert result["time_limit_ns"] == limit_ns
    elif operation == "close_early":
        assert result["status"] == "CLOSED_EARLY"
        assert result["accumulated_active_ns"] == limit_ns - 1
    else:
        assert result["status"] == "ACTIVE"
        assert result["accumulated_active_ns"] == limit_ns - 1
        assert result["time_limit_ns"] == limit_ns


def test_timed_out_when_all_items_submitted_preserves_submitted_responses(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    limit_ns = 60 * _NS_PER_SECOND
    svc = _make_session_service(db_conn, clocks=clocks)
    started = svc.start(world["timed_asmt"], world["ws_alpha"])
    attempt_id = started["attempt_id"]
    token = _extract_token(started["launch_url"])

    svc.submit_response(attempt_id, "q1", "final text")
    svc.submit_response(attempt_id, "q2", ["get", "put"])

    # Time expires while learner reviews already-submitted responses.
    clocks.mono_ns += limit_ns + 5 * _NS_PER_SECOND
    assert svc.admit_deadline() is True

    row = _get_attempt_row(db_conn, attempt_id)
    assert row["status"] == "TIMED_OUT"
    assert row["accumulated_active_ns"] == limit_ns
    assert row["terminated_at"] is not None
    assert _get_responses(db_conn, attempt_id) == {
        "q1": ("SUBMITTED", "final text"),
        "q2": ("SUBMITTED", ["get", "put"]),
    }
    assert [r["disposition"] for r in _get_interaction_rows(db_conn, attempt_id)] == ["OPEN"]
    assert svc.redeem_bootstrap_token(token) is None


@pytest.mark.parametrize("terminal_status", ["TIMED_OUT", "CLOSED_EARLY"])
def test_terminal_preserves_mixed_response_triad(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
    terminal_status: str,
) -> None:
    limit_ns = 60 * _NS_PER_SECOND
    asmt_id = _register_assessment(
        db_conn,
        clocks,
        workspace_id=world["ws_alpha"],
        questionnaire=_make_three_question_questionnaire(
            world["obj_id"],
            timing={"mode": "timed", "time_limit_seconds": 60},
        ),
        rubric=_make_three_question_rubric(world["obj_id"]),
    )
    svc = _make_session_service(db_conn, clocks=clocks)
    attempt_id = svc.start(asmt_id, world["ws_alpha"])["attempt_id"]

    svc.submit_response(attempt_id, "q1", "submitted answer")
    svc.autosave_response(attempt_id, "q2", ["get"])
    # q3 intentionally remains UNANSWERED.

    if terminal_status == "TIMED_OUT":
        clocks.mono_ns += limit_ns
        assert svc.admit_deadline() is True
        expected_active_ns = limit_ns
    else:
        clocks.mono_ns += 15 * _NS_PER_SECOND
        closed = svc.close_early(attempt_id)
        assert closed["status"] == "CLOSED_EARLY"
        expected_active_ns = 15 * _NS_PER_SECOND

    row = _get_attempt_row(db_conn, attempt_id)
    assert row["status"] == terminal_status
    assert row["accumulated_active_ns"] == expected_active_ns
    assert _get_responses(db_conn, attempt_id) == {
        "q1": ("SUBMITTED", "submitted answer"),
        "q2": ("DRAFT", ["get"]),
        "q3": ("UNANSWERED", None),
    }


@pytest.mark.parametrize("terminal_status", ["COMPLETED", "CLOSED_EARLY", "TIMED_OUT"])
@pytest.mark.parametrize(
    "operation",
    [
        "autosave_response",
        "submit_response",
        "pause",
        "resume",
        "complete_attempt",
        "close_early",
    ],
)
def test_absorbing_terminal_states_reject_all_six_transitions(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
    terminal_status: str,
    operation: str,
) -> None:
    svc = _make_session_service(db_conn, clocks=clocks)
    attempt_id = svc.start(world["timed_asmt"], world["ws_alpha"])["attempt_id"]

    if terminal_status == "COMPLETED":
        svc.submit_response(attempt_id, "q1", "answer")
        svc.submit_response(attempt_id, "q2", ["get"])
        svc.complete_attempt(attempt_id)
    elif terminal_status == "CLOSED_EARLY":
        svc.close_early(attempt_id)
    else:
        clocks.mono_ns += 60 * _NS_PER_SECOND
        assert svc.admit_deadline() is True

    before_row = _get_attempt_row(db_conn, attempt_id)
    before_responses = _get_responses(db_conn, attempt_id)
    actions = {
        "autosave_response": lambda: svc.autosave_response(attempt_id, "q1", "draft"),
        "submit_response": lambda: svc.submit_response(attempt_id, "q1", "final"),
        "pause": lambda: svc.pause(attempt_id),
        "resume": lambda: svc.resume(attempt_id),
        "complete_attempt": lambda: svc.complete_attempt(attempt_id),
        "close_early": lambda: svc.close_early(attempt_id),
    }
    with pytest.raises(IpcDomainError) as exc:
        actions[operation]()
    assert exc.value.code == "INVALID_STATE_TRANSITION"
    assert exc.value.exit_code == 15
    after_row = _get_attempt_row(db_conn, attempt_id)
    assert after_row["status"] == terminal_status
    assert after_row["accumulated_active_ns"] == before_row["accumulated_active_ns"]
    assert after_row["terminated_at"] == before_row["terminated_at"]
    assert _get_responses(db_conn, attempt_id) == before_responses
    assert len(_get_interaction_rows(db_conn, attempt_id)) == 1


def test_draft_autosave_cannot_downgrade_submitted_response_but_submit_can_update(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    svc = _make_session_service(db_conn, clocks=clocks)
    attempt_id = svc.start(world["untimed_asmt"], world["ws_beta"])["attempt_id"]

    svc.submit_response(attempt_id, "q1", "initial answer")
    assert _get_responses(db_conn, attempt_id)["q1"] == ("SUBMITTED", "initial answer")

    with pytest.raises(IpcDomainError) as downgrade_exc:
        svc.autosave_response(attempt_id, "q1", "stale draft")
    assert downgrade_exc.value.code == "INVALID_STATE_TRANSITION"
    assert downgrade_exc.value.exit_code == 15
    assert _get_responses(db_conn, attempt_id)["q1"] == ("SUBMITTED", "initial answer")

    updated = svc.submit_response(attempt_id, "q1", "revised answer")
    assert updated["response_status"] == "SUBMITTED"
    assert _get_responses(db_conn, attempt_id)["q1"] == ("SUBMITTED", "revised answer")


@pytest.mark.parametrize(
    "corrupt_json",
    ["{not-json", '{"schema_version": 2}', '{"schema_version": 1}'],
)
@pytest.mark.parametrize("operation", ["start", "autosave_response", "submit_response"])
def test_corrupt_stored_questionnaire_raises_corrupt_exit_12(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
    corrupt_json: str,
    operation: str,
) -> None:
    """CR-24: Corrupt assessments.questionnaire_json maps to CORRUPT (exit 12)."""
    svc = _make_session_service(db_conn, clocks=clocks)
    attempt_id: str | None = None
    if operation != "start":
        attempt_id = svc.start(world["untimed_asmt"], world["ws_beta"])["attempt_id"]

    db_conn.execute(
        "UPDATE assessments SET questionnaire_json = ? WHERE assessment_id = ?",
        (corrupt_json, world["untimed_asmt"]),
    )
    db_conn.commit()

    with pytest.raises(IpcDomainError) as exc_info:
        if operation == "start":
            svc.start(world["untimed_asmt"], world["ws_beta"])
        elif operation == "autosave_response":
            assert attempt_id is not None
            svc.autosave_response(attempt_id, "q1", "draft")
        else:
            assert attempt_id is not None
            svc.submit_response(attempt_id, "q1", "final")

    assert exc_info.value.code == "CORRUPT"
    assert exc_info.value.exit_code == 12


@pytest.mark.parametrize("method_name", ["autosave_response", "submit_response"])
def test_response_payload_rejects_lone_utf16_surrogate(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
    method_name: str,
) -> None:
    """CR-26: Lone UTF-16 surrogates fail with VALIDATION_ERROR (exit 2), not UnicodeEncodeError."""
    svc = _make_session_service(db_conn, clocks=clocks)
    attempt_id = svc.start(world["untimed_asmt"], world["ws_beta"])["attempt_id"]

    action = getattr(svc, method_name)
    with pytest.raises(IpcDomainError) as exc_info:
        action(attempt_id, "q1", "bad\ud800surrogate")

    assert exc_info.value.code == "VALIDATION_ERROR"
    assert exc_info.value.exit_code == 2
    assert _get_responses(db_conn, attempt_id)["q1"] == ("UNANSWERED", None)


_FORBIDDEN_RUBRIC_KEYS = frozenset(
    {
        "expected_answer",
        "attainment_levels",
        "failure_modes",
        "misconception_signatures",
        "criteria",
        "rubric",
        "rubric_json",
    }
)


def _assert_no_rubric_keys_recursive(value: Any, *, path: str = "$") -> None:
    if isinstance(value, dict):
        for key, item in cast(dict[Any, Any], value).items():
            assert key not in _FORBIDDEN_RUBRIC_KEYS, f"Forbidden rubric key '{key}' at {path}"
            _assert_no_rubric_keys_recursive(item, path=f"{path}.{key}")
    elif isinstance(value, list):
        for idx, item in enumerate(cast(list[Any], value)):
            _assert_no_rubric_keys_recursive(item, path=f"{path}[{idx}]")


def test_set_http_port_updates_launch_url_ipv4(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    # Why: lmsd binds an ephemeral loopback port (0) before knowing the OS-assigned port.
    svc_v4 = _make_session_service(db_conn, clocks=clocks, http_host="127.0.0.1", http_port=0)
    svc_v4.set_http_port(41234)
    started = svc_v4.start(world["timed_asmt"], world["ws_alpha"])
    parsed_start = urlparse(str(started["launch_url"]))
    assert parsed_start.hostname == "127.0.0.1"
    assert parsed_start.port == 41234

    svc_v4.pause(started["attempt_id"])
    svc_v4.set_http_port(42345)
    resumed = svc_v4.resume(started["attempt_id"])
    parsed_resume = urlparse(str(resumed["launch_url"]))
    assert parsed_resume.hostname == "127.0.0.1"
    assert parsed_resume.port == 42345


def test_set_http_port_updates_launch_url_ipv6(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    svc_v6 = _make_session_service(db_conn, clocks=clocks, http_host="::1", http_port=0)
    svc_v6.set_http_port(43456)
    started_v6 = svc_v6.start(world["untimed_asmt"], world["ws_beta"])
    assert started_v6["launch_url"].startswith("http://[::1]:43456/session/bootstrap?token=")


@pytest.mark.parametrize("valid_port", [0, 1, 65535])
def test_set_http_port_accepts_inclusive_valid_boundaries(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
    valid_port: int,
) -> None:
    svc = _make_session_service(db_conn, clocks=clocks, http_host="127.0.0.1", http_port=8765)
    svc.set_http_port(valid_port)
    started = svc.start(world["timed_asmt"], world["ws_alpha"])
    parsed = urlparse(str(started["launch_url"]))
    assert parsed.port == valid_port


@pytest.mark.parametrize("bad_port", [-1, -100, 65536, 99999])
def test_set_http_port_rejects_out_of_range(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    bad_port: int,
) -> None:
    svc = _make_session_service(db_conn, clocks=clocks, http_port=8765)
    with pytest.raises(ValueError):
        svc.set_http_port(bad_port)


@pytest.mark.parametrize(
    "trigger",
    ["pause", "close_early", "complete_attempt", "admit_deadline_timeout"],
)
def test_token_invalidation_callback_invoked_on_session_termination(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
    trigger: str,
) -> None:
    # Why: AC-SEC-05(c) requires active HTTP session cookies to be revoked immediately on
    # pause, close_early, complete_attempt, or lazy timeout.
    svc = _make_session_service(db_conn, clocks=clocks)
    started = svc.start(world["timed_asmt"], world["ws_alpha"])
    attempt_id = started["attempt_id"]

    invalidated: list[str] = []
    # Register after start() so we assert the termination/pause hook itself fires.
    svc.register_token_invalidation_callback(invalidated.append)

    if trigger == "pause":
        svc.pause(attempt_id)
    elif trigger == "close_early":
        svc.close_early(attempt_id)
    elif trigger == "complete_attempt":
        svc.submit_response(attempt_id, "q1", "answer 1")
        svc.submit_response(attempt_id, "q2", ["get", "put"])
        svc.complete_attempt(attempt_id)
    else:
        clocks.mono_ns += 60 * _NS_PER_SECOND
        assert svc.admit_deadline() is True

    assert invalidated == [attempt_id]


def test_get_public_session_active_timed_and_untimed_dto_and_zero_rubric_keys(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    svc = _make_session_service(db_conn, clocks=clocks)

    # Timed ACTIVE attempt with mixed DRAFT / SUBMITTED responses.
    timed = svc.start(world["timed_asmt"], world["ws_alpha"])
    timed_id = timed["attempt_id"]
    clocks.wall_iso = "2026-12-26T07:00:05Z"
    svc.autosave_response(timed_id, "q1", "draft answer")
    clocks.wall_iso = "2026-12-26T07:00:10Z"
    svc.submit_response(timed_id, "q2", ["get", "put"])
    clocks.mono_ns += 15 * _NS_PER_SECOND

    dto = svc.get_public_session(timed_id)
    assert dto["attempt_id"] == timed_id
    assert dto["assessment_id"] == world["timed_asmt"]
    assert dto["workspace_id"] == world["ws_alpha"]
    assert dto["status"] == "ACTIVE"
    assert dto["title"] == "Timed Quiz"
    assert dto["timing"] == {"mode": "timed", "time_limit_seconds": 60}
    assert dto["accumulated_active_ns"] == 15 * _NS_PER_SECOND
    assert dto["time_limit_ns"] == 60 * _NS_PER_SECOND
    assert dto["remaining_ns"] == 45 * _NS_PER_SECOND
    assert [q["id"] for q in dto["questions"]] == ["q1", "q2"]
    assert dto["responses"] == {
        "q1": {
            "response_status": "DRAFT",
            "payload": "draft answer",
            "updated_at": "2026-12-26T07:00:05Z",
        },
        "q2": {
            "response_status": "SUBMITTED",
            "payload": ["get", "put"],
            "updated_at": "2026-12-26T07:00:10Z",
        },
    }
    _assert_no_rubric_keys_recursive(dto)

    svc.close_early(timed_id)

    # Untimed ACTIVE attempt with seeded UNANSWERED responses.
    untimed = svc.start(world["untimed_asmt"], world["ws_beta"])
    untimed_id = untimed["attempt_id"]
    clocks.mono_ns += 10 * _NS_PER_SECOND

    untimed_dto = svc.get_public_session(untimed_id)
    assert untimed_dto["attempt_id"] == untimed_id
    assert untimed_dto["status"] == "ACTIVE"
    assert untimed_dto["title"] == "Untimed Quiz"
    assert untimed_dto["timing"] == {"mode": "untimed", "time_limit_seconds": None}
    assert untimed_dto["accumulated_active_ns"] == 10 * _NS_PER_SECOND
    assert untimed_dto["time_limit_ns"] is None
    assert untimed_dto["remaining_ns"] is None
    assert untimed_dto["responses"]["q1"]["response_status"] == "UNANSWERED"
    assert untimed_dto["responses"]["q1"]["payload"] is None
    assert untimed_dto["responses"]["q2"]["response_status"] == "UNANSWERED"
    assert untimed_dto["responses"]["q2"]["payload"] is None
    _assert_no_rubric_keys_recursive(untimed_dto)


def test_get_public_session_error_guards_and_lazy_deadline(
    db_conn: sqlite3.Connection,
    clocks: _FakeClocks,
    world: dict[str, str],
) -> None:
    svc = _make_session_service(db_conn, clocks=clocks)

    with pytest.raises(IpcDomainError) as missing_exc:
        svc.get_public_session("att-missing")
    assert missing_exc.value.code == "NOT_FOUND"
    assert missing_exc.value.exit_code == 5

    # PAUSED rejected.
    paused_attempt = svc.start(world["untimed_asmt"], world["ws_beta"])["attempt_id"]
    svc.pause(paused_attempt)
    with pytest.raises(IpcDomainError) as paused_exc:
        svc.get_public_session(paused_attempt)
    assert paused_exc.value.code == "INVALID_STATE_TRANSITION"
    assert paused_exc.value.exit_code == 15

    # CLOSED_EARLY rejected.
    svc.close_early(paused_attempt)
    with pytest.raises(IpcDomainError) as closed_exc:
        svc.get_public_session(paused_attempt)
    assert closed_exc.value.code == "INVALID_STATE_TRANSITION"
    assert closed_exc.value.exit_code == 15

    # COMPLETED rejected.
    completed_attempt = svc.start(world["untimed_asmt"], world["ws_beta"])["attempt_id"]
    svc.submit_response(completed_attempt, "q1", "done")
    svc.submit_response(completed_attempt, "q2", ["get"])
    svc.complete_attempt(completed_attempt)
    with pytest.raises(IpcDomainError) as completed_exc:
        svc.get_public_session(completed_attempt)
    assert completed_exc.value.code == "INVALID_STATE_TRANSITION"
    assert completed_exc.value.exit_code == 15

    # Why: AC-TIM-02 requires read entry points to trigger lazy deadline admission before
    # returning session state.
    timed_attempt = svc.start(world["timed_asmt"], world["ws_alpha"])["attempt_id"]
    invalidated: list[str] = []
    svc.register_token_invalidation_callback(invalidated.append)

    clocks.mono_ns += 75 * _NS_PER_SECOND
    with pytest.raises(IpcDomainError) as timed_out_exc:
        svc.get_public_session(timed_attempt)
    assert timed_out_exc.value.code == "INVALID_STATE_TRANSITION"
    assert timed_out_exc.value.exit_code == 15

    row = _get_attempt_row(db_conn, timed_attempt)
    assert row["status"] == "TIMED_OUT"
    assert row["accumulated_active_ns"] == 60 * _NS_PER_SECOND
    assert [r["disposition"] for r in _get_interaction_rows(db_conn, timed_attempt)] == ["OPEN"]
    assert invalidated == [timed_attempt]
