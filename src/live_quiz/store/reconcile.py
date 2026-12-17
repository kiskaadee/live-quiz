"""Startup reconciliation for stale ACTIVE assessment attempts in lmsd."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime


def reconcile_startup_attempts(
    conn: sqlite3.Connection,
    *,
    now: str | None = None,
) -> list[str]:
    """Transition all stale ``ACTIVE`` attempts to ``PAUSED`` on daemon startup.

    Raises ``RuntimeError`` without mutating the database if ``conn`` already has
    an open transaction. Runs atomically inside a ``BEGIN IMMEDIATE`` transaction,
    preserving ``accumulated_active_ns``, ``time_limit_ns``,
    ``wall_clock_duration_ns``, and ``terminated_at`` while updating ``status``
    and ``updated_at``. Non-``ACTIVE`` rows are left untouched. Returns the
    reconciled ``attempt_id`` values in deterministic order.
    """
    if conn.in_transaction:
        raise RuntimeError(
            "reconcile_startup_attempts() cannot run inside an already-open transaction"
        )

    timestamp = now if now is not None else datetime.now(UTC).isoformat()

    # Why: BEGIN IMMEDIATE acquires a write lock up front so concurrent writers
    # cannot interleave between reading ACTIVE rows and transitioning them to PAUSED.
    conn.execute("BEGIN IMMEDIATE")
    try:
        rows = conn.execute(
            "SELECT attempt_id FROM attempts WHERE status = 'ACTIVE' ORDER BY attempt_id"
        ).fetchall()
        attempt_ids = [str(row[0]) for row in rows]
        if attempt_ids:
            # Why: Only status and updated_at are mutated; accumulated_active_ns is
            # preserved as-is because monotonic clocks do not survive process restarts.
            conn.execute(
                "UPDATE attempts SET status = 'PAUSED', updated_at = ? "
                "WHERE status = 'ACTIVE'",
                (timestamp,),
            )
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise

    return attempt_ids
