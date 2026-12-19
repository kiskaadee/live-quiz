from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from live_quiz.store.migrations import apply_migrations
from live_quiz.store.schema import CURRENT_SCHEMA_VERSION, configure_connection

EXPECTED_TABLES: frozenset[str] = frozenset(
    {
        "competencies",
        "objectives",
        "competency_objectives",
        "workspaces",
        "assessments",
        "assessment_objectives",
        "attempts",
        "attempt_responses",
        "evaluations",
        "debrief_checkpoints",
        "interactions",
        "consolidated_interactions",
        "consolidated_objective_evidence",
        "observations",
    }
)


def _table_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return {str(row[0]) for row in rows}


def _user_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("PRAGMA user_version").fetchone()
    assert row is not None
    return int(row[0])


def _seed_base_chain(conn: sqlite3.Connection) -> None:
    """Insert valid parent rows (workspace, objective, assessment, attempt) for FK tests."""
    # Why: FK and CHECK tests need valid parent rows so only the targeted constraint fails.
    now = "2026-12-15T00:00:00Z"
    conn.execute(
        "INSERT INTO workspaces (workspace_id, root_path, label, created_at) VALUES (?, ?, ?, ?)",
        ("ws-1", "/tmp/ws-1", "Workspace 1", now),
    )
    conn.execute(
        "INSERT INTO objectives (objective_id, title, description, created_at) VALUES (?, ?, ?, ?)",
        ("obj-1", "Understand SQLite", "DDL and constraints", now),
    )
    conn.execute(
        """
        INSERT INTO assessments (
            assessment_id, workspace_id, schema_version,
            questionnaire_json, rubric_json, questionnaire_sha256, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        ("asmt-1", "ws-1", 1, '{"questions": []}', '{"rubric": []}', "abc123", now),
    )
    conn.execute(
        """
        INSERT INTO attempts (
            attempt_id, assessment_id, workspace_id, schema_version,
            status, accumulated_active_ns, time_limit_ns, wall_clock_duration_ns,
            created_at, updated_at, terminated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        ("att-1", "asmt-1", "ws-1", 1, "ACTIVE", 0, None, 0, now, now, None),
    )


@pytest.fixture()
def migrated_conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    """File-backed SQLite connection configured and migrated to CURRENT_SCHEMA_VERSION."""
    # Why: File-backed DB exercises WAL journal mode, which :memory: databases silently downgrade.
    db_path = tmp_path / "lms.sqlite3"
    conn = sqlite3.connect(db_path)
    configure_connection(conn)
    apply_migrations(conn)
    try:
        yield conn
    finally:
        conn.close()


def test_apply_migrations_sets_user_version_tables_and_pragmas(tmp_path: Path) -> None:
    assert CURRENT_SCHEMA_VERSION == 1
    db_path = tmp_path / "lms.sqlite3"
    conn = sqlite3.connect(db_path)
    try:
        configure_connection(conn)
        fk_row = conn.execute("PRAGMA foreign_keys").fetchone()
        jm_row = conn.execute("PRAGMA journal_mode").fetchone()
        assert fk_row is not None and int(fk_row[0]) == 1
        assert jm_row is not None and str(jm_row[0]).lower() == "wal"

        version = apply_migrations(conn)
        assert version == CURRENT_SCHEMA_VERSION
        assert _user_version(conn) == CURRENT_SCHEMA_VERSION
        assert EXPECTED_TABLES.issubset(_table_names(conn))
    finally:
        conn.close()


def test_apply_migrations_is_idempotent_and_rejects_future_version(tmp_path: Path) -> None:
    db_path = tmp_path / "lms.sqlite3"
    conn = sqlite3.connect(db_path)
    try:
        configure_connection(conn)
        assert apply_migrations(conn) == CURRENT_SCHEMA_VERSION

        # Seed a row to verify idempotent re-migration does not wipe or alter data.
        conn.execute(
            "INSERT INTO workspaces (workspace_id, root_path, label, created_at)"
            " VALUES (?, ?, ?, ?)",
            ("ws-keep", "/tmp/ws-keep", "Keep", "2026-12-15T00:00:00Z"),
        )
        conn.commit()

        assert apply_migrations(conn) == CURRENT_SCHEMA_VERSION
        assert _user_version(conn) == CURRENT_SCHEMA_VERSION
        row = conn.execute(
            "SELECT workspace_id FROM workspaces WHERE workspace_id = ?", ("ws-keep",)
        ).fetchone()
        assert row == ("ws-keep",)
    finally:
        conn.close()

    future_db = tmp_path / "future.sqlite3"
    future_conn = sqlite3.connect(future_db)
    try:
        configure_connection(future_conn)
        future_version = CURRENT_SCHEMA_VERSION + 1
        future_conn.execute(f"PRAGMA user_version = {future_version}")
        future_conn.commit()

        with pytest.raises((ValueError, RuntimeError)):
            apply_migrations(future_conn)

        # Why: Unsupported future schema versions must fail without mutating user_version or tables.
        assert _user_version(future_conn) == future_version
        assert _table_names(future_conn) == set()
    finally:
        future_conn.close()


def test_partial_unique_index_forbids_multiple_active_attempts(
    migrated_conn: sqlite3.Connection,
) -> None:
    now = "2026-12-15T00:00:00Z"
    migrated_conn.execute(
        "INSERT INTO workspaces (workspace_id, root_path, label, created_at) VALUES (?, ?, ?, ?)",
        ("ws-1", "/tmp/ws-1", "Workspace 1", now),
    )
    migrated_conn.execute(
        """
        INSERT INTO assessments (
            assessment_id, workspace_id, schema_version,
            questionnaire_json, rubric_json, questionnaire_sha256, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        ("asmt-1", "ws-1", 1, "{}", "{}", None, now),
    )

    def _insert_attempt(attempt_id: str, status: str) -> None:
        migrated_conn.execute(
            """
            INSERT INTO attempts (
                attempt_id, assessment_id, workspace_id, schema_version,
                status, accumulated_active_ns, time_limit_ns, wall_clock_duration_ns,
                created_at, updated_at, terminated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (attempt_id, "asmt-1", "ws-1", 1, status, 0, None, 0, now, now, None),
        )

    _insert_attempt("att-active-1", "ACTIVE")

    with pytest.raises(sqlite3.IntegrityError):
        _insert_attempt("att-active-2", "ACTIVE")

    active_count = migrated_conn.execute(
        "SELECT COUNT(*) FROM attempts WHERE status = 'ACTIVE'"
    ).fetchone()
    assert active_count == (1,)

    # Multiple non-ACTIVE attempts may coexist while one attempt is ACTIVE.
    _insert_attempt("att-paused-1", "PAUSED")
    _insert_attempt("att-paused-2", "PAUSED")

    # Once the first ACTIVE attempt is paused, a new ACTIVE attempt is permitted.
    migrated_conn.execute(
        "UPDATE attempts SET status = 'PAUSED' WHERE attempt_id = 'att-active-1'"
    )
    _insert_attempt("att-active-2", "ACTIVE")
    active_ids = migrated_conn.execute(
        "SELECT attempt_id FROM attempts WHERE status = 'ACTIVE'"
    ).fetchall()
    assert active_ids == [("att-active-2",)]


def test_apply_migrations_rejects_already_open_transaction(tmp_path: Path) -> None:
    db_path = tmp_path / "lms.sqlite3"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("CREATE TABLE caller_work (id INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO caller_work VALUES (1)")
        assert conn.in_transaction is True

        with pytest.raises(RuntimeError, match="already-open transaction"):
            apply_migrations(conn)

        assert conn.in_transaction is True
    finally:
        conn.close()

    check = sqlite3.connect(db_path)
    try:
        row = check.execute("SELECT COUNT(*) FROM caller_work").fetchone()
        assert row == (0,)
        assert _user_version(check) == 0
    finally:
        check.close()


def test_foreign_keys_block_orphan_rows(migrated_conn: sqlite3.Connection) -> None:
    _seed_base_chain(migrated_conn)
    now = "2026-12-15T00:00:00Z"

    # Orphan assessment (missing workspace_id)
    with pytest.raises(sqlite3.IntegrityError):
        migrated_conn.execute(
            """
            INSERT INTO assessments (
                assessment_id, workspace_id, schema_version,
                questionnaire_json, rubric_json, questionnaire_sha256, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            ("asmt-orphan", "ws-missing", 1, "{}", "{}", None, now),
        )

    # Orphan attempt (missing assessment_id)
    with pytest.raises(sqlite3.IntegrityError):
        migrated_conn.execute(
            """
            INSERT INTO attempts (
                attempt_id, assessment_id, workspace_id, schema_version,
                status, accumulated_active_ns, time_limit_ns, wall_clock_duration_ns,
                created_at, updated_at, terminated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("att-orphan", "asmt-missing", "ws-1", 1, "ACTIVE", 0, None, 0, now, now, None),
        )

    # Orphan evaluation (missing attempt_id)
    with pytest.raises(sqlite3.IntegrityError):
        migrated_conn.execute(
            """
            INSERT INTO evaluations (
                evaluation_id, attempt_id, assessment_id, evaluation_json, created_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            ("eval-orphan", "att-missing", "asmt-1", "{}", now),
        )

    # Orphan consolidated_interaction (missing interaction_id / evaluation_id)
    with pytest.raises(sqlite3.IntegrityError):
        migrated_conn.execute(
            """
            INSERT INTO consolidated_interactions (
                consolidation_id, interaction_id, attempt_id,
                assessment_id, workspace_id, evaluation_id, consolidated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            ("cons-orphan", "int-missing", "att-1", "asmt-1", "ws-1", "eval-missing", now),
        )

    # Orphan observation (missing workspace_id)
    with pytest.raises(sqlite3.IntegrityError):
        migrated_conn.execute(
            """
            INSERT INTO observations (
                observation_id, workspace_id, objective_id, kind, note, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("obs-orphan", "ws-missing", "obj-1", "INTRODUCED", "note", now),
        )


def test_unique_attempt_id_enforces_consolidation_idempotency(
    migrated_conn: sqlite3.Connection,
) -> None:
    _seed_base_chain(migrated_conn)
    now = "2026-12-15T00:00:00Z"

    migrated_conn.execute(
        """
        INSERT INTO evaluations (
            evaluation_id, attempt_id, assessment_id, evaluation_json, created_at
        ) VALUES (?, ?, ?, ?, ?)
        """,
        ("eval-1", "att-1", "asmt-1", "{}", now),
    )
    with pytest.raises(sqlite3.IntegrityError):
        migrated_conn.execute(
            """
            INSERT INTO evaluations (
                evaluation_id, attempt_id, assessment_id, evaluation_json, created_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            ("eval-2", "att-1", "asmt-1", "{}", now),
        )

    migrated_conn.execute(
        """
        INSERT INTO interactions (
            interaction_id, attempt_id, disposition, deferred_at, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        ("int-1", "att-1", "CONSOLIDATED", None, now, now),
    )
    with pytest.raises(sqlite3.IntegrityError):
        migrated_conn.execute(
            """
            INSERT INTO interactions (
                interaction_id, attempt_id, disposition, deferred_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("int-2", "att-1", "OPEN", None, now, now),
        )

    migrated_conn.execute(
        """
        INSERT INTO consolidated_interactions (
            consolidation_id, interaction_id, attempt_id,
            assessment_id, workspace_id, evaluation_id, consolidated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        ("cons-1", "int-1", "att-1", "asmt-1", "ws-1", "eval-1", now),
    )
    with pytest.raises(sqlite3.IntegrityError):
        migrated_conn.execute(
            """
            INSERT INTO consolidated_interactions (
                consolidation_id, interaction_id, attempt_id,
                assessment_id, workspace_id, evaluation_id, consolidated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            ("cons-2", "int-1", "att-1", "asmt-1", "ws-1", "eval-1", now),
        )


def test_check_constraints_reject_invalid_enums_and_negative_durations(
    migrated_conn: sqlite3.Connection,
) -> None:
    _seed_base_chain(migrated_conn)
    now = "2026-12-15T00:00:00Z"

    # Invalid attempts.status
    with pytest.raises(sqlite3.IntegrityError):
        migrated_conn.execute(
            """
            INSERT INTO attempts (
                attempt_id, assessment_id, workspace_id, schema_version,
                status, accumulated_active_ns, time_limit_ns, wall_clock_duration_ns,
                created_at, updated_at, terminated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("att-bad-status", "asmt-1", "ws-1", 1, "INVALID_STATUS", 0, None, 0, now, now, None),
        )

    # Negative accumulated_active_ns
    with pytest.raises(sqlite3.IntegrityError):
        migrated_conn.execute(
            """
            INSERT INTO attempts (
                attempt_id, assessment_id, workspace_id, schema_version,
                status, accumulated_active_ns, time_limit_ns, wall_clock_duration_ns,
                created_at, updated_at, terminated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("att-neg-ns", "asmt-1", "ws-1", 1, "ACTIVE", -1, None, 0, now, now, None),
        )

    # Invalid attempt_responses.response_status
    with pytest.raises(sqlite3.IntegrityError):
        migrated_conn.execute(
            """
            INSERT INTO attempt_responses (
                attempt_id, question_id, response_status, payload_json, updated_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            ("att-1", "q-1", "PENDING", None, now),
        )

    # Invalid interactions.disposition
    with pytest.raises(sqlite3.IntegrityError):
        migrated_conn.execute(
            """
            INSERT INTO interactions (
                interaction_id, attempt_id, disposition, deferred_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("int-bad", "att-1", "DEFERRED", None, now, now),
        )

    # Invalid observations.kind
    with pytest.raises(sqlite3.IntegrityError):
        migrated_conn.execute(
            """
            INSERT INTO observations (
                observation_id, workspace_id, objective_id, kind, note, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("obs-bad", "ws-1", "obj-1", "MASTERED", None, now),
        )


def test_non_consolidated_interactions_and_observations_leave_ledger_empty(
    migrated_conn: sqlite3.Connection,
) -> None:
    _seed_base_chain(migrated_conn)
    now = "2026-12-15T00:00:00Z"

    migrated_conn.execute(
        """
        INSERT INTO attempts (
            attempt_id, assessment_id, workspace_id, schema_version,
            status, accumulated_active_ns, time_limit_ns, wall_clock_duration_ns,
            created_at, updated_at, terminated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        ("att-2", "asmt-1", "ws-1", 1, "CLOSED_EARLY", 10, None, 10, now, now, now),
    )

    migrated_conn.execute(
        """
        INSERT INTO interactions (
            interaction_id, attempt_id, disposition, deferred_at, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        ("int-open", "att-1", "OPEN", now, now, now),
    )
    migrated_conn.execute(
        """
        INSERT INTO interactions (
            interaction_id, attempt_id, disposition, deferred_at, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        ("int-abandoned", "att-2", "ABANDONED", None, now, now),
    )

    for idx, kind in enumerate(("INTRODUCED", "EXPLORED", "PRACTICED"), start=1):
        migrated_conn.execute(
            """
            INSERT INTO observations (
                observation_id, workspace_id, objective_id, kind, note, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (f"obs-{idx}", "ws-1", "obj-1", kind, f"note {kind}", now),
        )

    cons_count = migrated_conn.execute(
        "SELECT COUNT(*) FROM consolidated_interactions"
    ).fetchone()
    ev_count = migrated_conn.execute(
        "SELECT COUNT(*) FROM consolidated_objective_evidence"
    ).fetchone()
    assert cons_count == (0,)
    assert ev_count == (0,)
