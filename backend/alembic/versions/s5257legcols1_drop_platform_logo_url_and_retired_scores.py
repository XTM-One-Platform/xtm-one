"""drop platform_logo_url and the retired evaluation speed and overall scores

#5257, slice S7d: the last deprecated columns go.

``platform_settings.platform_logo_url`` was the absolute-URL logo kept beside
``platform_logo``. A row whose ``platform_logo`` is empty takes the URL into
``platform_logo`` (which accepts an absolute http(s) URL), then the column is
dropped. A row holding both keeps its ``platform_logo``, which the resolver
already preferred.

``evaluation_runs`` and ``evaluation_results`` carried the retired
``speed_score`` and ``overall_score``, never written since the three headlines
replaced them. A historical value is kept under the ``legacy_scores`` key of the
row's JSON (``headline_details`` of a run, ``execution_details`` of a result),
then the columns are dropped. ``evaluation_results`` is large: its move runs in
batches, each committed on its own, and a moved row's columns are cleared in the
same statement so the loop ends.

Lock profile: each DROP COLUMN is metadata-only but takes ACCESS EXCLUSIVE on
its table. Canonical pre-flight per table: idempotency probe ->
terminate_lock_holders -> set_lock_timeout -> guarded DDL.

Downgrade adds the columns back (nullable) and restores the values from the
JSON keys; the logo URL moved into ``platform_logo`` stays there, which the
previous release reads natively.

Revision ID: s5257legcols1
Revises: z4494stepwarn1
"""

import logging
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from app.core.migration_ddl import (DEFAULT_LOCK_TIMEOUT, column_exists,
                                    set_lock_timeout, terminate_lock_holders)

# revision identifiers, used by Alembic.
revision: str = "s5257legcols1"
down_revision: str | None = "z4494stepwarn1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

#: Rows one batch of ``evaluation_results`` rewrites, each batch committed on its own.
BATCH = 5000

_SCORES = ("speed_score", "overall_score")

#: The JSON column each table keeps its historical scores in.
_JSON_COLUMN = {"evaluation_runs": "headline_details", "evaluation_results": "execution_details"}

_LEGACY_SCORES = (
    "jsonb_strip_nulls(jsonb_build_object("
    "'speed_score', to_jsonb(speed_score), 'overall_score', to_jsonb(overall_score)))"
)


def _move_scores_statement(table: str) -> sa.TextClause:
    """One batch: the scores into ``<json>.legacy_scores``, the columns cleared."""
    json_column = _JSON_COLUMN[table]
    return sa.text(
        f"UPDATE {table} SET "  # noqa: S608 - no input: table and column are module constants
        f"{json_column} = (COALESCE({json_column}::jsonb, '{{}}'::jsonb) "
        f"|| jsonb_build_object('legacy_scores', {_LEGACY_SCORES}))::json, "
        "speed_score = NULL, overall_score = NULL "
        f"WHERE id IN (SELECT id FROM {table} "
        "WHERE speed_score IS NOT NULL OR overall_score IS NOT NULL LIMIT :batch)"
    )


def _run_in_batches(conn: sa.engine.Connection, statement: sa.TextClause) -> int:
    previous = conn.execute(sa.text("SELECT current_setting('lock_timeout')")).scalar()
    conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": DEFAULT_LOCK_TIMEOUT})
    total = 0
    try:
        while True:
            updated = conn.execute(statement, {"batch": BATCH}).rowcount
            if not updated:
                return total
            total += updated
    finally:
        conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": previous})


def _drop_columns(conn: sa.engine.Connection, table: str, columns: Sequence[str]) -> None:
    present = [column for column in columns if column_exists(conn, table, column)]
    if not present:
        return
    terminate_lock_holders(conn, table)
    set_lock_timeout(conn)
    drops = ", ".join(f"DROP COLUMN IF EXISTS {column}" for column in present)
    op.execute(f"ALTER TABLE {table} {drops}")


def _add_columns(conn: sa.engine.Connection, table: str, columns: Sequence[tuple[str, str]]) -> None:
    missing = [(column, kind) for column, kind in columns if not column_exists(conn, table, column)]
    if not missing:
        return
    terminate_lock_holders(conn, table)
    set_lock_timeout(conn)
    adds = ", ".join(f"ADD COLUMN IF NOT EXISTS {column} {kind}" for column, kind in missing)
    op.execute(f"ALTER TABLE {table} {adds}")


def upgrade() -> None:
    conn = op.get_bind()

    if column_exists(conn, "platform_settings", "platform_logo_url"):
        moved = conn.execute(
            sa.text(
                "UPDATE platform_settings SET platform_logo = platform_logo_url "
                "WHERE (platform_logo IS NULL OR platform_logo = '') "
                "AND platform_logo_url IS NOT NULL AND platform_logo_url <> ''"
            )
        ).rowcount
        logger.info("#5257: %s platform logo URL(s) moved into platform_logo", moved)
        _drop_columns(conn, "platform_settings", ["platform_logo_url"])

    if column_exists(conn, "evaluation_runs", "speed_score"):
        moved = _run_in_batches(conn, _move_scores_statement("evaluation_runs"))
        logger.info("#5257: %s evaluation run(s) kept their retired scores as legacy_scores", moved)
        _drop_columns(conn, "evaluation_runs", _SCORES)

    if column_exists(conn, "evaluation_results", "speed_score"):
        with op.get_context().autocommit_block():
            moved = _run_in_batches(op.get_bind(), _move_scores_statement("evaluation_results"))
        logger.info("#5257: %s evaluation result(s) kept their retired scores as legacy_scores", moved)
        _drop_columns(op.get_bind(), "evaluation_results", _SCORES)


def downgrade() -> None:
    conn = op.get_bind()
    _add_columns(conn, "platform_settings", [("platform_logo_url", "TEXT")])
    for table, json_column in _JSON_COLUMN.items():
        _add_columns(conn, table, [(score, "DOUBLE PRECISION") for score in _SCORES])
        conn.execute(
            sa.text(
                f"UPDATE {table} SET "  # noqa: S608 - no input: table and column are module constants
                f"speed_score = ({json_column}::jsonb -> 'legacy_scores' ->> 'speed_score')::double precision, "
                f"overall_score = ({json_column}::jsonb -> 'legacy_scores' ->> 'overall_score')::double precision, "
                f"{json_column} = ({json_column}::jsonb - 'legacy_scores')::json "
                f"WHERE {json_column} IS NOT NULL AND {json_column}::jsonb ? 'legacy_scores'"
            )
        )
