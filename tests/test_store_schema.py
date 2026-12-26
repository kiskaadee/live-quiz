from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from live_quiz.schemas.base import UnsupportedSchemaVersionError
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
EXPECTED_INDEXES: frozenset[str] = frozenset(
    {
        "idx_assessments_workspace",
        "idx_attempts_workspace_status",
        "idx_interactions_disposition",
        "idx_observations_workspace_obj",
        "idx_attempts_single_active",
    }
)


def _table_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return {str(row[0]) for row in rows}


def _index_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'index' AND name NOT LIKE 'sqlite_%'"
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


def test_configure_connection_sets_pragmas(tmp_path: Path) -> None:
    db_path = tmp_path / "lms.sqlite3"
    conn = sqlite3.connect(db_path)
    try:
        configure_connection(conn)
        fk_row = conn.execute("PRAGMA foreign_keys").fetchone()
        jm_row = conn.execute("PRAGMA journal_mode").fetchone()
        bt_row = conn.execute("PRAGMA busy_timeout").fetchone()
        assert fk_row is not None and int(fk_row[0]) == 1
        assert jm_row is not None and str(jm_row[0]).lower() == "wal"
        assert bt_row is not None and int(bt_row[0]) == 5000
    finally:
        conn.close()


def test_apply_migrations_creates_v1_schema(tmp_path: Path) -> None:
    assert CURRENT_SCHEMA_VERSION == 1
    db_path = tmp_path / "lms.sqlite3"
    conn = sqlite3.connect(db_path)
    try:
        configure_connection(conn)
        version = apply_migrations(conn)
        assert version == CURRENT_SCHEMA_VERSION
        assert _user_version(conn) == CURRENT_SCHEMA_VERSION
        assert _table_names(conn) == EXPECTED_TABLES
        assert _index_names(conn) == EXPECTED_INDEXES
    finally:
        conn.close()


def test_apply_migrations_is_idempotent(tmp_path: Path) -> None:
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


def test_apply_migrations_rejects_future_version(tmp_path: Path) -> None:
    future_db = tmp_path / "future.sqlite3"
    future_conn = sqlite3.connect(future_db)
    try:
        configure_connection(future_conn)
        future_version = CURRENT_SCHEMA_VERSION + 1
        future_conn.execute(f"PRAGMA user_version = {future_version}")
        future_conn.commit()

        with pytest.raises(UnsupportedSchemaVersionError) as exc_info:
            apply_migrations(future_conn)
        assert exc_info.value.code == "UNSUPPORTED_SCHEMA_VERSION"

        # Why: Unsupported future schema versions must fail without mutating user_version or tables.
        assert _user_version(future_conn) == future_version
        assert _table_names(future_conn) == set()
    finally:
        future_conn.close()


def test_apply_migrations_rejects_v2_delete_mode_db_without_mutating_header(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "future_delete.sqlite3"
    setup_conn = sqlite3.connect(db_path)
    try:
        setup_conn.execute("PRAGMA journal_mode = DELETE")
        setup_conn.execute("PRAGMA user_version = 2")
        setup_conn.commit()
    finally:
        setup_conn.close()

    assert db_path.read_bytes()[18:20] == b"\x01\x01"

    conn = sqlite3.connect(db_path)
    try:
        with pytest.raises(UnsupportedSchemaVersionError) as exc_info:
            apply_migrations(conn)
        assert exc_info.value.code == "UNSUPPORTED_SCHEMA_VERSION"
    finally:
        conn.close()

    # Why: Rejecting a future schema version must not rewrite SQLite header
    # write/read format bytes [18:20] from DELETE (0x01,0x01) to WAL (0x02,0x02).
    assert db_path.read_bytes()[18:20] == b"\x01\x01"


def test_apply_migrations_rolls_back_atomically_on_mid_migration_failure(tmp_path: Path) -> None:
    db_path = tmp_path / "rollback.sqlite3"
    conn = sqlite3.connect(db_path)
    try:
        def _deny_attempts_table(
            action: int,
            arg1: str | None,
            arg2: str | None,
            db_name: str | None,
            trigger: str | None,
        ) -> int:
            if action == sqlite3.SQLITE_CREATE_TABLE and arg1 == "attempts":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        conn.set_authorizer(_deny_attempts_table)
        with pytest.raises(sqlite3.DatabaseError):
            apply_migrations(conn)
        conn.set_authorizer(None)

        # Why: Earlier CREATE TABLE statements executed before 'attempts' must be
        # rolled back along with user_version (proving executescript() is not used).
        assert _user_version(conn) == 0
        assert _table_names(conn) == set()
    finally:
        conn.close()


def test_partial_unique_index_forbids_multiple_active_attempts(
    migrated_conn: sqlite3.Connection,
) -> None:
    now = "2026-12-15T00:00:00Z"
    migrated_conn.executemany(
        "INSERT INTO workspaces (workspace_id, root_path, label, created_at) VALUES (?, ?, ?, ?)",
        [
            ("ws-1", "/tmp/ws-1", "Workspace 1", now),
            ("ws-2", "/tmp/ws-2", "Workspace 2", now),
        ],
    )
    migrated_conn.executemany(
        """
        INSERT INTO assessments (
            assessment_id, workspace_id, schema_version,
            questionnaire_json, rubric_json, questionnaire_sha256, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        [
            ("asmt-1", "ws-1", 1, "{}", "{}", None, now),
            ("asmt-2", "ws-2", 1, "{}", "{}", None, now),
        ],
    )

    def _insert_attempt(
        attempt_id: str,
        status: str,
        *,
        workspace_id: str = "ws-1",
        assessment_id: str = "asmt-1",
    ) -> None:
        migrated_conn.execute(
            """
            INSERT INTO attempts (
                attempt_id, assessment_id, workspace_id, schema_version,
                status, accumulated_active_ns, time_limit_ns, wall_clock_duration_ns,
                created_at, updated_at, terminated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (attempt_id, assessment_id, workspace_id, 1, status, 0, None, 0, now, now, None),
        )

    _insert_attempt("att-active-1", "ACTIVE")

    # Same workspace/assessment conflict.
    with pytest.raises(sqlite3.IntegrityError):
        _insert_attempt("att-active-2", "ACTIVE")

    # Cross-workspace/assessment conflict (uniqueness is global, not per workspace).
    with pytest.raises(sqlite3.IntegrityError):
        _insert_attempt(
            "att-active-ws2", "ACTIVE", workspace_id="ws-2", assessment_id="asmt-2"
        )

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


def test_composite_foreign_keys_reject_cross_workspace_and_cross_assessment_links(
    migrated_conn: sqlite3.Connection,
) -> None:
    now = "2026-12-15T00:00:00Z"
    migrated_conn.executemany(
        "INSERT INTO workspaces (workspace_id, root_path, label, created_at) VALUES (?, ?, ?, ?)",
        [
            ("ws-1", "/tmp/ws-1", "Workspace 1", now),
            ("ws-2", "/tmp/ws-2", "Workspace 2", now),
        ],
    )
    migrated_conn.executemany(
        """
        INSERT INTO assessments (
            assessment_id, workspace_id, schema_version,
            questionnaire_json, rubric_json, questionnaire_sha256, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        [
            ("asmt-ws1", "ws-1", 1, "{}", "{}", None, now),
            ("asmt-ws2", "ws-2", 1, "{}", "{}", None, now),
        ],
    )
    migrated_conn.executemany(
        """
        INSERT INTO attempts (
            attempt_id, assessment_id, workspace_id, schema_version,
            status, accumulated_active_ns, time_limit_ns, wall_clock_duration_ns,
            created_at, updated_at, terminated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            ("att-1", "asmt-ws1", "ws-1", 1, "COMPLETED", 0, None, 0, now, now, now),
            ("att-2", "asmt-ws2", "ws-2", 1, "COMPLETED", 0, None, 0, now, now, now),
        ],
    )
    migrated_conn.executemany(
        """
        INSERT INTO evaluations (
            evaluation_id, attempt_id, assessment_id, evaluation_json, created_at
        ) VALUES (?, ?, ?, ?, ?)
        """,
        [
            ("eval-1", "att-1", "asmt-ws1", "{}", now),
            ("eval-2", "att-2", "asmt-ws2", "{}", now),
        ],
    )
    migrated_conn.executemany(
        """
        INSERT INTO interactions (
            interaction_id, attempt_id, disposition, deferred_at, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        [
            ("int-1", "att-1", "CONSOLIDATED", None, now, now),
            ("int-2", "att-2", "CONSOLIDATED", None, now, now),
        ],
    )

    # All IDs exist individually, but (asmt-ws1, ws-2) crosses workspaces.
    with pytest.raises(sqlite3.IntegrityError):
        migrated_conn.execute(
            """
            INSERT INTO attempts (
                attempt_id, assessment_id, workspace_id, schema_version,
                status, accumulated_active_ns, time_limit_ns, wall_clock_duration_ns,
                created_at, updated_at, terminated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("att-cross-ws", "asmt-ws1", "ws-2", 1, "PAUSED", 0, None, 0, now, now, None),
        )

    # All IDs exist individually, but (att-2, asmt-ws1) crosses assessments.
    with pytest.raises(sqlite3.IntegrityError):
        migrated_conn.execute(
            """
            INSERT INTO evaluations (
                evaluation_id, attempt_id, assessment_id, evaluation_json, created_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            ("eval-cross-asmt", "att-2", "asmt-ws1", "{}", now),
        )

    # consolidated_interactions: mismatched (interaction_id, attempt_id).
    with pytest.raises(sqlite3.IntegrityError):
        migrated_conn.execute(
            """
            INSERT INTO consolidated_interactions (
                consolidation_id, interaction_id, attempt_id,
                assessment_id, workspace_id, evaluation_id, consolidated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            ("cons-bad-int", "int-1", "att-2", "asmt-ws2", "ws-2", "eval-2", now),
        )

    # consolidated_interactions: mismatched (attempt_id, assessment_id, workspace_id).
    with pytest.raises(sqlite3.IntegrityError):
        migrated_conn.execute(
            """
            INSERT INTO consolidated_interactions (
                consolidation_id, interaction_id, attempt_id,
                assessment_id, workspace_id, evaluation_id, consolidated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            ("cons-bad-ws", "int-1", "att-1", "asmt-ws1", "ws-2", "eval-1", now),
        )

    # consolidated_interactions: mismatched (evaluation_id, attempt_id, assessment_id).
    with pytest.raises(sqlite3.IntegrityError):
        migrated_conn.execute(
            """
            INSERT INTO consolidated_interactions (
                consolidation_id, interaction_id, attempt_id,
                assessment_id, workspace_id, evaluation_id, consolidated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            ("cons-bad-eval", "int-1", "att-1", "asmt-ws1", "ws-1", "eval-2", now),
        )

    # Positive control: coherent 4-way link succeeds.
    migrated_conn.execute(
        """
        INSERT INTO consolidated_interactions (
            consolidation_id, interaction_id, attempt_id,
            assessment_id, workspace_id, evaluation_id, consolidated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        ("cons-ok", "int-1", "att-1", "asmt-ws1", "ws-1", "eval-1", now),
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


def _seed_consolidation_chain(conn: sqlite3.Connection) -> None:
    """Extend _seed_base_chain with evaluation, interaction, and consolidation rows."""
    _seed_base_chain(conn)
    now = "2026-12-15T00:00:00Z"
    conn.execute(
        """
        INSERT INTO evaluations (
            evaluation_id, attempt_id, assessment_id, evaluation_json, created_at
        ) VALUES (?, ?, ?, ?, ?)
        """,
        ("eval-1", "att-1", "asmt-1", "{}", now),
    )
    conn.execute(
        """
        INSERT INTO interactions (
            interaction_id, attempt_id, disposition, deferred_at, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        ("int-1", "att-1", "CONSOLIDATED", None, now, now),
    )
    conn.execute(
        """
        INSERT INTO consolidated_interactions (
            consolidation_id, interaction_id, attempt_id,
            assessment_id, workspace_id, evaluation_id, consolidated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        ("cons-1", "int-1", "att-1", "asmt-1", "ws-1", "eval-1", now),
    )


@pytest.mark.parametrize(
    ("seed_consolidation", "sql", "params"),
    [
        pytest.param(
            False,
            """
            INSERT INTO attempts (
                attempt_id, assessment_id, workspace_id, schema_version,
                status, accumulated_active_ns, time_limit_ns, wall_clock_duration_ns,
                created_at, updated_at, terminated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "att-bad-status",
                "asmt-1",
                "ws-1",
                1,
                "INVALID_STATUS",
                0,
                None,
                0,
                "2026-12-15T00:00:00Z",
                "2026-12-15T00:00:00Z",
                None,
            ),
            id="attempts.status",
        ),
        pytest.param(
            False,
            """
            INSERT INTO attempt_responses (
                attempt_id, question_id, response_status, payload_json, updated_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            ("att-1", "q-1", "PENDING", None, "2026-12-15T00:00:00Z"),
            id="attempt_responses.response_status",
        ),
        pytest.param(
            False,
            """
            INSERT INTO debrief_checkpoints (
                attempt_id, stage, summary, open_probes_json, updated_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            ("att-1", "INVALID_STAGE", "summary", "[]", "2026-12-15T00:00:00Z"),
            id="debrief_checkpoints.stage",
        ),
        pytest.param(
            False,
            """
            INSERT INTO interactions (
                interaction_id, attempt_id, disposition, deferred_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                "int-bad",
                "att-1",
                "DEFERRED",
                None,
                "2026-12-15T00:00:00Z",
                "2026-12-15T00:00:00Z",
            ),
            id="interactions.disposition",
        ),
        pytest.param(
            True,
            """
            INSERT INTO consolidated_objective_evidence (
                evidence_id, consolidation_id, objective_id, attainment, rationale, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("ev-bad", "cons-1", "obj-1", "MASTERED", "rationale", "2026-12-15T00:00:00Z"),
            id="consolidated_objective_evidence.attainment",
        ),
        pytest.param(
            False,
            """
            INSERT INTO observations (
                observation_id, workspace_id, objective_id, kind, note, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("obs-bad", "ws-1", "obj-1", "MASTERED", None, "2026-12-15T00:00:00Z"),
            id="observations.kind",
        ),
    ],
)
def test_enum_check_constraints_reject_invalid_values(
    migrated_conn: sqlite3.Connection,
    seed_consolidation: bool,
    sql: str,
    params: tuple[object, ...],
) -> None:
    if seed_consolidation:
        _seed_consolidation_chain(migrated_conn)
    else:
        _seed_base_chain(migrated_conn)
    with pytest.raises(sqlite3.IntegrityError, match=r"CHECK constraint failed"):
        migrated_conn.execute(sql, params)


@pytest.mark.parametrize(
    ("sql", "params"),
    [
        pytest.param(
            """
            INSERT INTO assessments (
                assessment_id, workspace_id, schema_version,
                questionnaire_json, rubric_json, questionnaire_sha256, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            ("asmt-v0", "ws-1", 0, "{}", "{}", None, "2026-12-15T00:00:00Z"),
            id="assessments.schema_version",
        ),
        pytest.param(
            """
            INSERT INTO attempts (
                attempt_id, assessment_id, workspace_id, schema_version,
                status, accumulated_active_ns, time_limit_ns, wall_clock_duration_ns,
                created_at, updated_at, terminated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "att-v0",
                "asmt-1",
                "ws-1",
                0,
                "PAUSED",
                0,
                None,
                0,
                "2026-12-15T00:00:00Z",
                "2026-12-15T00:00:00Z",
                None,
            ),
            id="attempts.schema_version",
        ),
    ],
)
def test_schema_version_check_constraints_reject_zero(
    migrated_conn: sqlite3.Connection,
    sql: str,
    params: tuple[object, ...],
) -> None:
    _seed_base_chain(migrated_conn)
    with pytest.raises(sqlite3.IntegrityError):
        migrated_conn.execute(sql, params)


@pytest.mark.parametrize(
    ("attempt_id", "accumulated_active_ns", "time_limit_ns", "wall_clock_duration_ns"),
    [
        pytest.param("att-neg-ns", -1, None, 0, id="negative_accumulated_active_ns"),
        pytest.param("att-limit-0", 0, 0, 0, id="zero_time_limit_ns"),
        pytest.param("att-neg-wall", 0, None, -1, id="negative_wall_clock_duration_ns"),
    ],
)
def test_attempt_duration_check_constraints_reject_out_of_bounds(
    migrated_conn: sqlite3.Connection,
    attempt_id: str,
    accumulated_active_ns: int,
    time_limit_ns: int | None,
    wall_clock_duration_ns: int,
) -> None:
    _seed_base_chain(migrated_conn)
    now = "2026-12-15T00:00:00Z"
    with pytest.raises(sqlite3.IntegrityError):
        migrated_conn.execute(
            """
            INSERT INTO attempts (
                attempt_id, assessment_id, workspace_id, schema_version,
                status, accumulated_active_ns, time_limit_ns, wall_clock_duration_ns,
                created_at, updated_at, terminated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                attempt_id,
                "asmt-1",
                "ws-1",
                1,
                "PAUSED",
                accumulated_active_ns,
                time_limit_ns,
                wall_clock_duration_ns,
                now,
                now,
                None,
            ),
        )


def test_attempt_time_limit_accepts_positive_minimum(migrated_conn: sqlite3.Connection) -> None:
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
        ("att-limit-1", "asmt-1", "ws-1", 1, "PAUSED", 0, 1, 0, now, now, None),
    )
    row = migrated_conn.execute(
        "SELECT time_limit_ns FROM attempts WHERE attempt_id = ?", ("att-limit-1",)
    ).fetchone()
    assert row == (1,)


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
