"""add the cost department of an agent and of a fleet (#6349)

LLM analytics attributes the usage with no acting person behind it (a run no
person triggered, a webhook, a channel bot, the sub-agents of such a run) to
the agent's owner, then counts it for the owner's department. One owner of
several fleets serving several departments put all of it in one department.

* ``agents.cost_department_id`` and ``fleets.cost_department_id``: the
  department the agent (or the home members of the fleet) serves, read first
  for that usage (``services/tracing/attribution.py``);
* ``llm_traces.department_basis`` and ``llm_daily_stats.department_basis``:
  which rule placed the department (``person``, ``agent_department``,
  ``fleet_department``, ``owner``), part of the rollup grain so a read can
  group by it;
* ``trace_attribution_backfill.department_rewrite_from``: the first day an
  administrator's re-attribution resolves again (NULL: every day).

Every added column is nullable, so each ``ADD COLUMN`` is metadata-only, and
each ALTER follows the canonical recipe; the two foreign keys to
``departments`` take a SHARE ROW EXCLUSIVE lock on it, under
``set_lock_timeout``. The rollup's unique constraint keeps its name and is
moved onto a new unique index built in place first, as ``d6623dept0001``
did; the downgrade merges the rows the older grain would see twice first.

Revision ID: c6349costdept1
Revises: e6303intidx01
Create Date: 2026-12-20
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import create_index_in_place, set_lock_timeout, terminate_lock_holders

revision: str = "c6349costdept1"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "e6303intidx01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ROLLUP = "llm_daily_stats"
_GRAIN_CONSTRAINT = "uq_llm_daily_stats_date_agent_model_source_user"
_OLD_GRAIN = ("date", "agent_id", "model", "source", "user_id", "attributed_user_id", "attribution", "department_id")
_NEW_GRAIN = (*_OLD_GRAIN, "department_basis")
_NEW_GRAIN_INDEX = "uq_llm_daily_stats_grain_6349"
_OLD_GRAIN_INDEX = "uq_llm_daily_stats_grain_6623"

#: Columns added to existing tables, with their DDL type.
_COLUMNS: dict[str, dict[str, str]] = {
    "agents": {"cost_department_id": "UUID REFERENCES departments(id) ON DELETE SET NULL"},
    "fleets": {"cost_department_id": "UUID REFERENCES departments(id) ON DELETE SET NULL"},
    "llm_traces": {"department_basis": "VARCHAR(20)"},
    _ROLLUP: {"department_basis": "VARCHAR(20)"},
    "trace_attribution_backfill": {"department_rewrite_from": "DATE"},
}


def _columns(conn: sa.engine.Connection, table: str) -> set[str]:
    inspector = sa.inspect(conn)
    if not inspector.has_table(table):
        return set()
    return {column["name"] for column in inspector.get_columns(table)}


def _grain(conn: sa.engine.Connection) -> tuple[str, ...] | None:
    """The columns of the rollup's unique constraint, in order; None without one."""
    row = conn.execute(
        sa.text(
            """
            SELECT array_agg(a.attname ORDER BY k.ordinality)
            FROM pg_constraint c
            JOIN LATERAL unnest(c.conkey) WITH ORDINALITY AS k(attnum, ordinality) ON true
            JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum
            WHERE c.conname = :name AND c.conrelid = to_regclass(:table)
            """
        ),
        {"name": _GRAIN_CONSTRAINT, "table": _ROLLUP},
    ).scalar()
    return tuple(row) if row else None


def _move_grain(conn: sa.engine.Connection, columns: tuple[str, ...], index: str) -> None:
    """Put the rollup's unique constraint on *columns*: build *index* in place, then move the constraint onto it."""
    if _grain(conn) == columns:
        return
    with op.get_context().autocommit_block():
        create_index_in_place(
            conn,
            index,
            _ROLLUP,
            f"({', '.join(columns)}) NULLS NOT DISTINCT",
            unique=True,
            required=True,
        )
    terminate_lock_holders(conn, _ROLLUP)
    set_lock_timeout(conn)
    op.execute(
        f"ALTER TABLE {_ROLLUP} DROP CONSTRAINT IF EXISTS {_GRAIN_CONSTRAINT}, "
        f"ADD CONSTRAINT {_GRAIN_CONSTRAINT} UNIQUE USING INDEX {index}"
    )


def upgrade() -> None:
    conn = op.get_bind()
    for table, columns in _COLUMNS.items():
        existing = _columns(conn, table)
        if not existing:
            continue
        missing = [name for name in columns if name not in existing]
        if not missing:
            continue
        terminate_lock_holders(conn, table)
        set_lock_timeout(conn)
        additions = ", ".join(f"ADD COLUMN IF NOT EXISTS {name} {columns[name]}" for name in missing)
        op.execute(f"ALTER TABLE {table} {additions}")

    if "department_basis" in _columns(conn, _ROLLUP):
        _move_grain(conn, _NEW_GRAIN, _NEW_GRAIN_INDEX)


_OLD_KEY = ", ".join(_OLD_GRAIN)
_SAME_OLD_KEY = " AND ".join(f"s.{column} IS NOT DISTINCT FROM m.{column}" for column in _OLD_GRAIN)
#: The rows the older grain would hold twice (one group under two bases), merged
#: into one each. Built from module constants, never from input.
_MERGE_OLD_GRAIN_SQL = (
    f"""
    CREATE TEMP TABLE merged_rollup_6349 ON COMMIT DROP AS
    SELECT
        {_OLD_KEY}, sum(trace_count) AS trace_count, sum(error_count) AS error_count,
        sum(total_input_tokens) AS total_input_tokens, sum(total_output_tokens) AS total_output_tokens,
        sum(total_cached_input_tokens) AS total_cached_input_tokens, sum(total_cost) AS total_cost,
        sum(avg_duration_ms * trace_count)
            / nullif(sum(trace_count) FILTER (WHERE avg_duration_ms IS NOT NULL), 0) AS avg_duration_ms,
        max(p50_duration_ms) AS p50_duration_ms, max(p95_duration_ms) AS p95_duration_ms,
        sum(avg_feedback_score * trace_count)
            / nullif(sum(trace_count) FILTER (WHERE avg_feedback_score IS NOT NULL), 0) AS avg_feedback_score,
        bool_or(department_backfilled) AS department_backfilled, max(agent_name_snapshot) AS agent_name_snapshot,
        min(created_at) AS created_at
    FROM {_ROLLUP}
    GROUP BY {_OLD_KEY} HAVING count(*) > 1
    """,  # noqa: S608
    f"DELETE FROM {_ROLLUP} s USING merged_rollup_6349 m WHERE {_SAME_OLD_KEY}",  # noqa: S608
    f"""
    INSERT INTO {_ROLLUP} (
        id, {_OLD_KEY}, trace_count, error_count, total_input_tokens, total_output_tokens,
        total_cached_input_tokens, total_cost, avg_duration_ms, p50_duration_ms, p95_duration_ms,
        avg_feedback_score, department_backfilled, agent_name_snapshot, created_at
    )
    SELECT
        gen_random_uuid(), {_OLD_KEY}, trace_count, error_count, total_input_tokens, total_output_tokens,
        total_cached_input_tokens, total_cost, avg_duration_ms, p50_duration_ms, p95_duration_ms,
        avg_feedback_score, department_backfilled, agent_name_snapshot, created_at
    FROM merged_rollup_6349
    """,  # noqa: S608
)


def downgrade() -> None:
    conn = op.get_bind()
    if "department_basis" in _columns(conn, _ROLLUP):
        set_lock_timeout(conn)
        for statement in _MERGE_OLD_GRAIN_SQL:
            op.execute(statement)
        _move_grain(conn, _OLD_GRAIN, _OLD_GRAIN_INDEX)

    for table, columns in reversed(_COLUMNS.items()):
        existing = _columns(conn, table)
        present = [name for name in columns if name in existing]
        if not present:
            continue
        terminate_lock_holders(conn, table)
        set_lock_timeout(conn)
        removals = ", ".join(f"DROP COLUMN IF EXISTS {name}" for name in present)
        op.execute(f"ALTER TABLE {table} {removals}")
