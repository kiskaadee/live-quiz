"""Red TDD tests for SessionService lifecycle, monotonic timing, and HTTP-seam mutations."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any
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
    checkpoint_interval_ms: int = 1000,
) -> SessionService:
    return SessionService(
        conn,
        http_host=http_host,
        http_port=http_port,
        checkpoint_interval_ms=checkpoint_interval_ms,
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
    assert _get_attempt_row(db_conn, attempt_id)["accumulated_active_ns"] == 5 * _NS_PER_SECOND

    # While paused, advance both clocks sharply; paused duration must not count.
    clocks.wall_iso = "2025-01-01T00:00:00Z"
    clocks.mono_ns += 500 * _NS_PER_SECOND
    svc.resume(attempt_id)

    # Jump wall clock forward 2 years while monotonic advances only 10 seconds.
    clocks.wall_iso = "2028-12-26T07:00:00Z"
    clocks.mono_ns += 10 * _NS_PER_SECOND
    assert svc.admit_deadline() is False
    assert svc.checkpoint_active() is True

    row = _get_attempt_row(db_conn, attempt_id)
    assert row["status"] == "ACTIVE"
    assert row["accumulated_active_ns"] == 15 * _NS_PER_SECOND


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


def test_ac_tim_04_pause_resume_tokens_and_error_guards(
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
    assert unknown_q_exc.value.exit_code in (2, 5)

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
