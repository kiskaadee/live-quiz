from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pytest

from live_quiz.store.migrations import apply_migrations
from live_quiz.store.reconcile import reconcile_startup_attempts


@dataclass(frozen=True)
class _AttemptSnapshot:
    attempt_id: str
    workspace_id: str
    assessment_id: str
    status: str
    accumulated_active_ns: int
    time_limit_ns: int | None
    wall_clock_duration_ns: int
    created_at: str
    updated_at: str
    terminated_at: str | None


@pytest.fixture
def db_conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    """Provide a migrated file-backed SQLite connection in autocommit mode."""
    db_path = tmp_path / "lms.sqlite3"
    conn = sqlite3.connect(db_path)
    try:
        apply_migrations(conn)
        # Why: Ensure no lingering implicit transaction from setup interferes with BEGIN IMMEDIATE.
        assert conn.in_transaction is False
        yield conn
    finally:
        conn.close()


def _seed_workspace_and_assessment(
    conn: sqlite3.Connection,
    *,
    workspace_id: str,
    assessment_id: str,
    root_path: str,
) -> None:
    now = "2026-12-15T00:00:00+00:00"
    with conn:
        conn.execute(
            "INSERT INTO workspaces (workspace_id, root_path, label, created_at) "
            "VALUES (?, ?, ?, ?)",
            (workspace_id, root_path, f"Label {workspace_id}", now),
        )
        conn.execute(
            "INSERT INTO assessments ("
            "assessment_id, workspace_id, schema_version, questionnaire_json, "
            "rubric_json, questionnaire_sha256, created_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?)",
            (assessment_id, workspace_id, 1, "{}", "{}", None, now),
        )


def _insert_attempt(conn: sqlite3.Connection, snap: _AttemptSnapshot) -> None:
    with conn:
        conn.execute(
            "INSERT INTO attempts ("
            "attempt_id, assessment_id, workspace_id, schema_version, status, "
            "accumulated_active_ns, time_limit_ns, wall_clock_duration_ns, "
            "created_at, updated_at, terminated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                snap.attempt_id,
                snap.assessment_id,
                snap.workspace_id,
                1,
                snap.status,
                snap.accumulated_active_ns,
                snap.time_limit_ns,
                snap.wall_clock_duration_ns,
                snap.created_at,
                snap.updated_at,
                snap.terminated_at,
            ),
        )


def _fetch_attempts(conn: sqlite3.Connection) -> dict[str, _AttemptSnapshot]:
    rows = conn.execute(
        "SELECT attempt_id, workspace_id, assessment_id, status, "
        "accumulated_active_ns, time_limit_ns, wall_clock_duration_ns, "
        "created_at, updated_at, terminated_at "
        "FROM attempts"
    ).fetchall()
    return {
        str(row[0]): _AttemptSnapshot(
            attempt_id=str(row[0]),
            workspace_id=str(row[1]),
            assessment_id=str(row[2]),
            status=str(row[3]),
            accumulated_active_ns=int(row[4]),
            time_limit_ns=int(row[5]) if row[5] is not None else None,
            wall_clock_duration_ns=int(row[6]),
            created_at=str(row[7]),
            updated_at=str(row[8]),
            terminated_at=str(row[9]) if row[9] is not None else None,
        )
        for row in rows
    }


def test_reconcile_transitions_active_attempts_and_preserves_timing(
    db_conn: sqlite3.Connection,
) -> None:
    _seed_workspace_and_assessment(
        db_conn, workspace_id="ws-1", assessment_id="asmt-1", root_path="/tmp/ws-1"
    )
    _seed_workspace_and_assessment(
        db_conn, workspace_id="ws-2", assessment_id="asmt-2", root_path="/tmp/ws-2"
    )

    att_1 = _AttemptSnapshot(
        attempt_id="att-active-1",
        workspace_id="ws-1",
        assessment_id="asmt-1",
        status="ACTIVE",
        accumulated_active_ns=1_250_000_000,
        time_limit_ns=60_000_000_000,
        wall_clock_duration_ns=3_000_000_000,
        created_at="2026-12-15T01:00:00+00:00",
        updated_at="2026-12-15T01:05:00+00:00",
        terminated_at=None,
    )
    att_2 = _AttemptSnapshot(
        attempt_id="att-paused-1",
        workspace_id="ws-2",
        assessment_id="asmt-2",
        status="PAUSED",
        accumulated_active_ns=0,
        time_limit_ns=None,
        wall_clock_duration_ns=500_000,
        created_at="2026-12-15T02:00:00+00:00",
        updated_at="2026-12-15T02:01:00+00:00",
        terminated_at=None,
    )
    _insert_attempt(db_conn, att_1)
    _insert_attempt(db_conn, att_2)

    reconcile_ts = "2026-12-15T05:00:00+00:00"
    reconciled = reconcile_startup_attempts(db_conn, now=reconcile_ts)

    assert reconciled == ["att-active-1"]
    assert db_conn.in_transaction is False

    after = _fetch_attempts(db_conn)
    updated = after[att_1.attempt_id]
    assert updated.status == "PAUSED"
    assert updated.updated_at == reconcile_ts
    assert updated.terminated_at is None
    # Why: AC-TIM-03 requires preserving accumulated_active_ns across crashes/reboots
    # without subtracting monotonic timestamps or producing negative/underflow values.
    assert updated.accumulated_active_ns == att_1.accumulated_active_ns
    assert updated.time_limit_ns == att_1.time_limit_ns
    assert updated.wall_clock_duration_ns == att_1.wall_clock_duration_ns
    assert updated.created_at == att_1.created_at
    assert after["att-paused-1"] == att_2


def test_reconcile_leaves_non_active_attempts_untouched(
    db_conn: sqlite3.Connection,
) -> None:
    _seed_workspace_and_assessment(
        db_conn, workspace_id="ws-1", assessment_id="asmt-1", root_path="/tmp/ws-1"
    )

    non_active = [
        _AttemptSnapshot(
            attempt_id="att-paused",
            workspace_id="ws-1",
            assessment_id="asmt-1",
            status="PAUSED",
            accumulated_active_ns=5_000_000,
            time_limit_ns=10_000_000,
            wall_clock_duration_ns=8_000_000,
            created_at="2026-12-15T01:00:00+00:00",
            updated_at="2026-12-15T01:10:00+00:00",
            terminated_at=None,
        ),
        _AttemptSnapshot(
            attempt_id="att-completed",
            workspace_id="ws-1",
            assessment_id="asmt-1",
            status="COMPLETED",
            accumulated_active_ns=9_000_000,
            time_limit_ns=10_000_000,
            wall_clock_duration_ns=12_000_000,
            created_at="2026-12-15T01:00:00+00:00",
            updated_at="2026-12-15T01:15:00+00:00",
            terminated_at="2026-12-15T01:15:00+00:00",
        ),
        _AttemptSnapshot(
            attempt_id="att-closed-early",
            workspace_id="ws-1",
            assessment_id="asmt-1",
            status="CLOSED_EARLY",
            accumulated_active_ns=2_000_000,
            time_limit_ns=10_000_000,
            wall_clock_duration_ns=3_000_000,
            created_at="2026-12-15T01:00:00+00:00",
            updated_at="2026-12-15T01:03:00+00:00",
            terminated_at="2026-12-15T01:03:00+00:00",
        ),
        _AttemptSnapshot(
            attempt_id="att-timed-out",
            workspace_id="ws-1",
            assessment_id="asmt-1",
            status="TIMED_OUT",
            accumulated_active_ns=10_000_000,
            time_limit_ns=10_000_000,
            wall_clock_duration_ns=15_000_000,
            created_at="2026-12-15T01:00:00+00:00",
            updated_at="2026-12-15T01:20:00+00:00",
            terminated_at="2026-12-15T01:20:00+00:00",
        ),
    ]
    active = _AttemptSnapshot(
        attempt_id="att-active",
        workspace_id="ws-1",
        assessment_id="asmt-1",
        status="ACTIVE",
        accumulated_active_ns=1_000_000,
        time_limit_ns=10_000_000,
        wall_clock_duration_ns=1_500_000,
        created_at="2026-12-15T02:00:00+00:00",
        updated_at="2026-12-15T02:01:00+00:00",
        terminated_at=None,
    )

    for snap in [*non_active, active]:
        _insert_attempt(db_conn, snap)

    reconciled = reconcile_startup_attempts(db_conn, now="2026-12-15T05:00:00+00:00")
    assert reconciled == ["att-active"]

    after = _fetch_attempts(db_conn)
    for snap in non_active:
        assert after[snap.attempt_id] == snap


def test_reconcile_on_empty_table_returns_empty_list(db_conn: sqlite3.Connection) -> None:
    assert reconcile_startup_attempts(db_conn, now="2026-12-15T05:00:00+00:00") == []
    assert db_conn.in_transaction is False


def test_reconcile_defaults_updated_at_to_tz_aware_iso_timestamp(
    db_conn: sqlite3.Connection,
) -> None:
    _seed_workspace_and_assessment(
        db_conn, workspace_id="ws-1", assessment_id="asmt-1", root_path="/tmp/ws-1"
    )
    _insert_attempt(
        db_conn,
        _AttemptSnapshot(
            attempt_id="att-1",
            workspace_id="ws-1",
            assessment_id="asmt-1",
            status="ACTIVE",
            accumulated_active_ns=42,
            time_limit_ns=None,
            wall_clock_duration_ns=100,
            created_at="2026-12-15T01:00:00+00:00",
            updated_at="2026-12-15T01:00:00+00:00",
            terminated_at=None,
        ),
    )

    assert reconcile_startup_attempts(db_conn) == ["att-1"]

    after = _fetch_attempts(db_conn)["att-1"]
    assert after.status == "PAUSED"
    parsed_ts = datetime.fromisoformat(after.updated_at)
    assert parsed_ts.tzinfo is not None


def test_reconcile_is_idempotent_on_rerun(db_conn: sqlite3.Connection) -> None:
    _seed_workspace_and_assessment(
        db_conn, workspace_id="ws-1", assessment_id="asmt-1", root_path="/tmp/ws-1"
    )
    _insert_attempt(
        db_conn,
        _AttemptSnapshot(
            attempt_id="att-1",
            workspace_id="ws-1",
            assessment_id="asmt-1",
            status="ACTIVE",
            accumulated_active_ns=42,
            time_limit_ns=None,
            wall_clock_duration_ns=100,
            created_at="2026-12-15T01:00:00+00:00",
            updated_at="2026-12-15T01:00:00+00:00",
            terminated_at=None,
        ),
    )

    assert reconcile_startup_attempts(db_conn, now="2026-12-15T05:00:00+00:00") == ["att-1"]
    after_first = _fetch_attempts(db_conn)["att-1"]

    assert reconcile_startup_attempts(db_conn, now="2026-12-15T06:00:00+00:00") == []
    assert _fetch_attempts(db_conn)["att-1"] == after_first


def test_reconcile_rolls_back_atomically_on_error(db_conn: sqlite3.Connection) -> None:
    _seed_workspace_and_assessment(
        db_conn, workspace_id="ws-1", assessment_id="asmt-1", root_path="/tmp/ws-1"
    )

    att_1 = _AttemptSnapshot(
        attempt_id="att-1",
        workspace_id="ws-1",
        assessment_id="asmt-1",
        status="PAUSED",
        accumulated_active_ns=100,
        time_limit_ns=1000,
        wall_clock_duration_ns=200,
        created_at="2026-12-15T01:00:00+00:00",
        updated_at="2026-12-15T01:00:00+00:00",
        terminated_at=None,
    )
    att_fail = _AttemptSnapshot(
        attempt_id="att-fail",
        workspace_id="ws-1",
        assessment_id="asmt-1",
        status="ACTIVE",
        accumulated_active_ns=300,
        time_limit_ns=1000,
        wall_clock_duration_ns=400,
        created_at="2026-12-15T01:00:00+00:00",
        updated_at="2026-12-15T01:00:00+00:00",
        terminated_at=None,
    )
    _insert_attempt(db_conn, att_1)
    _insert_attempt(db_conn, att_fail)

    # Why: A BEFORE UPDATE trigger aborting on the second row simulates a mid-transaction
    # failure at the SQLite layer without coupling the test to internal implementation details.
    with db_conn:
        db_conn.execute(
            "CREATE TRIGGER abort_att_fail BEFORE UPDATE ON attempts "
            "FOR EACH ROW WHEN OLD.attempt_id = 'att-fail' "
            "BEGIN SELECT RAISE(ABORT, 'simulated failure'); END;"
        )

    with pytest.raises(sqlite3.DatabaseError, match="simulated failure"):
        reconcile_startup_attempts(db_conn, now="2026-12-15T05:00:00+00:00")

    assert db_conn.in_transaction is False
    after = _fetch_attempts(db_conn)
    assert after["att-1"] == att_1
    assert after["att-fail"] == att_fail


def test_reconcile_returns_ids_in_deterministic_order_when_multiple_active_exist(
    db_conn: sqlite3.Connection,
) -> None:
    _seed_workspace_and_assessment(
        db_conn, workspace_id="ws-1", assessment_id="asmt-1", root_path="/tmp/ws-1"
    )
    # Drop the single-active partial unique index locally to simulate a legacy or
    # externally modified DB and prove reconcile_startup_attempts sorts by attempt_id.
    with db_conn:
        db_conn.execute("DROP INDEX idx_attempts_single_active")

    # Insert in reverse alphabetical order so rowid order differs from attempt_id order.
    _insert_attempt(
        db_conn,
        _AttemptSnapshot(
            attempt_id="att-active-2",
            workspace_id="ws-1",
            assessment_id="asmt-1",
            status="ACTIVE",
            accumulated_active_ns=0,
            time_limit_ns=None,
            wall_clock_duration_ns=0,
            created_at="2026-12-15T01:00:00+00:00",
            updated_at="2026-12-15T01:00:00+00:00",
            terminated_at=None,
        ),
    )
    _insert_attempt(
        db_conn,
        _AttemptSnapshot(
            attempt_id="att-active-1",
            workspace_id="ws-1",
            assessment_id="asmt-1",
            status="ACTIVE",
            accumulated_active_ns=0,
            time_limit_ns=None,
            wall_clock_duration_ns=0,
            created_at="2026-12-15T01:00:00+00:00",
            updated_at="2026-12-15T01:00:00+00:00",
            terminated_at=None,
        ),
    )

    reconciled = reconcile_startup_attempts(db_conn, now="2026-12-15T05:00:00+00:00")
    assert reconciled == ["att-active-1", "att-active-2"]


def test_reconcile_rejects_already_open_transaction(tmp_path: Path) -> None:
    db_path = tmp_path / "lms.sqlite3"
    conn = sqlite3.connect(db_path)
    try:
        apply_migrations(conn)
        conn.execute(
            "INSERT INTO workspaces (workspace_id, root_path, label, created_at) "
            "VALUES ('ws-uncommitted', '/tmp/u', 'U', '2026-12-15T00:00:00Z')"
        )
        assert conn.in_transaction is True

        with pytest.raises(RuntimeError, match="already-open transaction"):
            reconcile_startup_attempts(conn)

        assert conn.in_transaction is True
    finally:
        conn.close()

    check = sqlite3.connect(db_path)
    try:
        row = check.execute(
            "SELECT COUNT(*) FROM workspaces WHERE workspace_id = 'ws-uncommitted'"
        ).fetchone()
        assert row == (0,)
    finally:
        check.close()
