"""an external subject for evaluations: a bare model (#2508)

An evaluation's subject is an agent, a flow or, now, an external subject the
evaluation defines itself (``evaluation_external_subjects``): a bare model,
called once per entry with the entry alone. ``evaluation_agents`` and
``evaluation_runs`` gain ``external_subject_id`` (``ON DELETE CASCADE``, like
``agent_id`` and ``flow_id``), and ``ck_*_one_subject`` widens to three columns.

Both tables are existing and can be hot (the run dispatcher polls
``evaluation_runs``), so every statement follows the lock-safe recipe:
idempotency probe and early return, ``terminate_lock_holders``,
``set_lock_timeout``, guarded DDL. As in ``c4cnc8254042``, foreign keys and
CHECKs are added ``NOT VALID`` then validated, and the indexes are built in
place. The new table carries a foreign key to ``evaluations``, so its
``CREATE TABLE`` runs under the lock timeout too (rule 5).

Downgrade deletes the external-subject rows (they cannot exist before this
revision), puts the two-column CHECK back and drops the columns and the table.

Revision ID: e2508bare01
Revises: d2878decdeleg1
Create Date: 2026-11-26 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import (
    create_index_in_place,
    set_lock_timeout,
    terminate_lock_holders,
)

revision: str = "e2508bare01"
down_revision: str | Sequence[str] | None = "d2878decdeleg1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("evaluation_agents", "evaluation_runs")
_SUBJECTS_TABLE = "evaluation_external_subjects"
_THREE_SUBJECTS = "num_nonnulls(agent_id, flow_id, external_subject_id) = 1"
_TWO_SUBJECTS = "num_nonnulls(agent_id, flow_id) = 1"


def _has_table(conn, table: str) -> bool:
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.tables "
                "WHERE table_schema = current_schema() AND table_name = :t"
            ),
            {"t": table},
        ).scalar()
    )


def _has_column(conn, table: str, column: str) -> bool:
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = current_schema() "
                "AND table_name = :t AND column_name = :c"
            ),
            {"t": table, "c": column},
        ).scalar()
    )


def _has_constraint(conn, name: str) -> bool:
    return bool(
        conn.execute(sa.text("SELECT 1 FROM pg_constraint WHERE conname = :n"), {"n": name}).scalar()
    )


def _constraint_validated(conn, name: str) -> bool:
    return bool(
        conn.execute(
            sa.text("SELECT convalidated FROM pg_constraint WHERE conname = :n"), {"n": name}
        ).scalar()
    )


def _check_names_external(conn, name: str) -> bool:
    """Whether the CHECK *name* already counts ``external_subject_id``."""
    definition = conn.execute(
        sa.text("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :n"),
        {"n": name},
    ).scalar()
    return definition is not None and "external_subject_id" in definition


def _locked(conn, table: str) -> None:
    terminate_lock_holders(conn, table)
    set_lock_timeout(conn)


def _fk_name(table: str) -> str:
    """The name ``create_all`` gives the model's unnamed ForeignKey."""
    return f"{table}_external_subject_id_fkey"


def _check_name(table: str) -> str:
    return f"ck_{table}_one_subject"


def _replace_check(conn, table: str, expression: str) -> None:
    """Swap ``ck_<table>_one_subject`` for *expression*, validated without a blocking scan."""
    _locked(conn, table)
    op.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {_check_name(table)}")
    op.execute(f"ALTER TABLE {table} ADD CONSTRAINT {_check_name(table)} CHECK ({expression}) NOT VALID")
    op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {_check_name(table)}")


def upgrade() -> None:
    conn = op.get_bind()

    if not _has_table(conn, _SUBJECTS_TABLE):
        # The key to ``evaluations`` locks it: bounded, never queued forever.
        set_lock_timeout(conn)
        op.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {_SUBJECTS_TABLE} (
                id UUID PRIMARY KEY,
                evaluation_id UUID NOT NULL REFERENCES evaluations(id) ON DELETE CASCADE,
                kind VARCHAR(32) NOT NULL,
                name VARCHAR(255) NOT NULL,
                system_prompt TEXT,
                temperature DOUBLE PRECISION,
                created_at TIMESTAMP WITH TIME ZONE
            )
            """
        )

    for table in _TABLES:
        if not _has_column(conn, table, "external_subject_id"):
            _locked(conn, table)
            op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS external_subject_id UUID")
        if not _has_constraint(conn, _fk_name(table)):
            _locked(conn, table)
            op.execute(
                f"ALTER TABLE {table} ADD CONSTRAINT {_fk_name(table)} FOREIGN KEY "
                f"(external_subject_id) REFERENCES {_SUBJECTS_TABLE}(id) ON DELETE CASCADE NOT VALID"
            )
        if not _constraint_validated(conn, _fk_name(table)):
            op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {_fk_name(table)}")
        if not _check_names_external(conn, _check_name(table)):
            _replace_check(conn, table, _THREE_SUBJECTS)
        elif not _constraint_validated(conn, _check_name(table)):
            op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {_check_name(table)}")

    with op.get_context().autocommit_block():
        create_index_in_place(
            conn,
            "ix_evaluation_external_subjects_evaluation_id",
            _SUBJECTS_TABLE,
            "(evaluation_id)",
        )
        create_index_in_place(
            conn, "ix_evaluation_runs_external_subject_id", "evaluation_runs", "(external_subject_id)"
        )
        create_index_in_place(
            conn,
            "uq_eval_external_subject",
            "evaluation_agents",
            "(evaluation_id, external_subject_id) WHERE external_subject_id IS NOT NULL",
            unique=True,
        )


def downgrade() -> None:
    conn = op.get_bind()

    for index, table in (
        ("uq_eval_external_subject", "evaluation_agents"),
        ("ix_evaluation_runs_external_subject_id", "evaluation_runs"),
    ):
        _locked(conn, table)
        op.execute(f"DROP INDEX IF EXISTS {index}")

    for table in _TABLES:
        if not _has_column(conn, table, "external_subject_id"):
            continue
        # An external subject cannot exist before this revision: its runs (and
        # their results, by CASCADE) and its links go with it.
        op.execute(f"DELETE FROM {table} WHERE external_subject_id IS NOT NULL")  # noqa: S608 - table from _TABLES
        if _check_names_external(conn, _check_name(table)):
            _replace_check(conn, table, _TWO_SUBJECTS)
        if _has_constraint(conn, _fk_name(table)):
            _locked(conn, table)
            op.execute(f"ALTER TABLE {table} DROP CONSTRAINT {_fk_name(table)}")
        _locked(conn, table)
        op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS external_subject_id")

    if _has_table(conn, _SUBJECTS_TABLE):
        # Dropping the table takes a lock on ``evaluations`` through its key.
        _locked(conn, _SUBJECTS_TABLE)
        op.execute(f"DROP TABLE IF EXISTS {_SUBJECTS_TABLE}")
