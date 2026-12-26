"""add the accepted-risk ledger and move the accepted risks of the exposure policy into it (#6744)

One new table, ``ctem_accepted_risks`` (``models/ctem_accepted_risk.py``): every risk a person
accepted, on a CTEM case or entered directly. The list the policy settings held
(``exposure_policy_settings.settings.prioritization_policy.accepted_risks``) becomes one row each and
leaves the settings JSON, so it has one home. A row whose subject or end date cannot be read stays in
the JSON. The risks accepted on cases are written by the application
(``services/ctem_accepted_risk_fill.py``), once per case: what they cover is read from the case history.

Safety contract (backend/AGENTS.md > "Database migrations (safety)"):

* Idempotent - the table is guarded by a probe; the copy runs only for an organization with no direct
  entry, and the strip only when every row of the list was readable. A list an old pod saves again
  during the rollout is moved by the application (``ctem_accepted_risk_fill``).
* Lock-safe - the foreign keys install triggers on ``organizations``, ``ctem_cases``, ``users`` and
  ``groups``: their lock holders are cleared and the lock timeout set first. The copy touches one
  settings row per organization.
* ``ix_ctem_signals_accepted_hold`` is built in its own ``autocommit_block`` with
  ``create_index_in_place``: the signals held by an accepted risk, for the recheck and the count.
* Reversible - the downgrade writes the direct entries still in force back into the settings JSON, then
  drops the table. A risk accepted on a case keeps its state, reason and date on the case itself.

Revision ID: a6744ledger01
Revises: a6768consult1
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from app.core.migration_ddl import create_index_in_place, set_lock_timeout, terminate_lock_holders

revision: str = "a6744ledger01"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "a6768consult1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "ctem_accepted_risks"
_SETTINGS = "exposure_policy_settings"
_RULE = "ck_ctem_cases_accepted_risk_complete"
_HOLD_INDEX = "ix_ctem_signals_accepted_hold"
_HOLD_DEFINITION = (
    "(organization_id, coalesce(gate_attempted_at, updated_at))"
    " WHERE (state = 'watchlist' AND (decision ->> 'reason_code')"
    " IN ('accepted_risk', 'accepted_same_devices', 'accepted_no_new_fact'))"
)

# The rows of one stored list that hold a subject and a date, in order.
_ROWS = """
    jsonb_array_elements(
        CASE WHEN jsonb_typeof(s.settings #> '{prioritization_policy,accepted_risks}') = 'array'
             THEN s.settings #> '{prioritization_policy,accepted_risks}' ELSE '[]'::jsonb END
    ) WITH ORDINALITY AS e(value, ord)
"""
_READABLE = (
    "btrim(coalesce(e.value ->> 'subject', '')) <> ''"
    " AND coalesce(e.value ->> 'expires_on', '') ~ '^[0-9]{4}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])$'"
)

# The end of the day the list names; a day past the end of its month falls on the next month's first days.
_END = (
    "((left(e.value ->> 'expires_on', 8) || '01')::date + (right(e.value ->> 'expires_on', 2)::int - 1)"
    " + time '23:59:59') AT TIME ZONE 'UTC'"
)

_COPY = f"""
    INSERT INTO {_TABLE} (id, organization_id, vertical, origin, title, covers, owner_name, reason, accepted_via,
                          expires_at, recheck_at, history)
    SELECT gen_random_uuid(), s.organization_id, 'cyber', 'direct', left(btrim(e.value ->> 'subject'), 300),
           jsonb_build_array(jsonb_build_object(
               'cves', CASE WHEN btrim(e.value ->> 'subject') ~* '^CVE-[0-9]{{4}}-[0-9]{{4,}}$'
                            THEN jsonb_build_array(upper(btrim(e.value ->> 'subject'))) ELSE '[]'::jsonb END,
               'subjects', CASE WHEN btrim(e.value ->> 'subject') ~* '^CVE-[0-9]{{4}}-[0-9]{{4,}}$'
                                THEN '[]'::jsonb
                                ELSE jsonb_build_array(jsonb_build_array('named', btrim(e.value ->> 'subject'))) END,
               'where', CASE WHEN btrim(coalesce(e.value ->> 'scope', '')) = '' THEN 'everywhere' ELSE 'place' END,
               'names', CASE WHEN btrim(coalesce(e.value ->> 'scope', '')) = '' THEN '[]'::jsonb
                             ELSE jsonb_build_array(btrim(e.value ->> 'scope')) END)),
           left(coalesce(e.value ->> 'owner', ''), 200), left(coalesce(e.value ->> 'reason', ''), 2000), 'policy',
           {_END}, {_END},
           jsonb_build_array(jsonb_build_object('at', to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"+00:00"'),
                                                'actor', 'system', 'change', 'created',
                                                'reason', 'moved from the exposure policy'))
    FROM {_SETTINGS} s, {_ROWS}
    WHERE {_READABLE}
      AND NOT EXISTS (SELECT 1 FROM {_TABLE} r WHERE r.organization_id = s.organization_id AND r.origin = 'direct')
"""  # noqa: S608 - no input: every name is a module constant

# Then the list leaves the JSON, unless one of its rows could not be read.
_STRIP = f"""
    UPDATE {_SETTINGS} s SET settings = s.settings #- '{{prioritization_policy,accepted_risks}}'
    WHERE s.settings #> '{{prioritization_policy,accepted_risks}}' IS NOT NULL
      AND NOT EXISTS (SELECT 1 FROM {_ROWS} WHERE NOT ({_READABLE}))
"""  # noqa: S608 - no input: every name is a module constant

_RESTORE = f"""
    UPDATE {_SETTINGS} s
    SET settings = jsonb_set(s.settings, '{{prioritization_policy,accepted_risks}}', held.rows)
    FROM (SELECT r.organization_id, jsonb_agg(jsonb_build_object(
              'subject', r.title, 'scope', coalesce(r.covers #>> '{{0,names,0}}', ''), 'owner', r.owner_name,
              'expires_on', to_char(r.expires_at AT TIME ZONE 'UTC', 'YYYY-MM-DD'), 'reason', left(r.reason, 1000))
              ORDER BY r.created_at, r.id) AS rows
          FROM {_TABLE} r WHERE r.origin = 'direct' AND r.ended_at IS NULL GROUP BY r.organization_id) held
    WHERE held.organization_id = s.organization_id AND s.settings ? 'prioritization_policy'
"""  # noqa: S608 - no input: every name is a module constant


def _account(name: str, table: str) -> sa.Column[uuid.UUID]:
    return sa.Column(
        name, postgresql.UUID(as_uuid=True), sa.ForeignKey(f"{table}.id", ondelete="SET NULL"), nullable=True
    )


def _json(name: str) -> sa.Column[object]:
    return sa.Column(name, postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb"))


def _case_rule(more: str) -> None:
    op.execute(sa.text(f"ALTER TABLE ctem_cases DROP CONSTRAINT IF EXISTS {_RULE}"))
    op.execute(
        sa.text(
            f"ALTER TABLE ctem_cases ADD CONSTRAINT {_RULE} CHECK (state <> 'accepted_risk' OR"
            f" ((owner_user_id IS NOT NULL OR owner_group_id IS NOT NULL) AND accepted_reason IS NOT NULL{more}))"
            " NOT VALID"
        )
    )
    op.execute(sa.text(f"ALTER TABLE ctem_cases VALIDATE CONSTRAINT {_RULE}"))


def upgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    if not inspector.has_table("ctem_cases"):
        # Fresh install: create_all builds the table with the others.
        return
    if not inspector.has_table(_TABLE):
        for table in ("organizations", "ctem_cases", "users", "groups"):
            terminate_lock_holders(conn, table)
        set_lock_timeout(conn)
        op.create_table(
            _TABLE,
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column(
                "organization_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey("organizations.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("vertical", sa.String(20), nullable=False, server_default="cyber"),
            sa.Column("origin", sa.String(10), nullable=False),
            _account("case_id", "ctem_cases"),
            sa.Column("title", sa.String(300), nullable=False),
            _json("keys"),
            _json("covers"),
            sa.Column("facts", postgresql.JSONB(), nullable=True),
            _account("owner_user_id", "users"),
            _account("owner_group_id", "groups"),
            sa.Column("owner_name", sa.String(200), nullable=False, server_default=""),
            _account("accepted_by_user_id", "users"),
            sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("accepted_via", sa.String(10), nullable=True),
            sa.Column("decision_item_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("reason_source", sa.String(10), nullable=True),
            sa.Column("reason", sa.String(2000), nullable=False, server_default=""),
            _json("to_confirm"),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
            _json("history"),
            sa.Column("recheck_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
            sa.CheckConstraint("origin IN ('case', 'direct')", name="ck_ctem_accepted_risks_origin_valid"),
            if_not_exists=True,
        )
    op.create_index("ix_ctem_accepted_risks_org_expires", _TABLE, ["organization_id", "expires_at"], if_not_exists=True)
    op.create_index("ix_ctem_accepted_risks_case", _TABLE, ["case_id"], if_not_exists=True)
    op.create_index(
        "uq_ctem_accepted_risks_case_active",
        _TABLE,
        ["case_id"],
        unique=True,
        postgresql_where=sa.text("ended_at IS NULL AND case_id IS NOT NULL"),
        if_not_exists=True,
    )
    # A person may say an accepted risk has no end date. The new rule allows more, so every row already meets it.
    terminate_lock_holders(conn, "ctem_cases")
    set_lock_timeout(conn)
    _case_rule("")
    if inspector.has_table(_SETTINGS):
        op.execute(sa.text(_COPY))
        op.execute(sa.text(_STRIP))
    if inspector.has_table("ctem_signals"):
        with op.get_context().autocommit_block():
            create_index_in_place(conn, _HOLD_INDEX, "ctem_signals", _HOLD_DEFINITION)


def downgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    if not inspector.has_table(_TABLE):
        return
    terminate_lock_holders(conn, "ctem_cases")
    set_lock_timeout(conn)
    # An acceptance with no end date gets the default horizon back: the former rule requires one.
    op.execute(
        sa.text(
            "UPDATE ctem_cases SET accepted_until = now() + interval '90 days'"
            " WHERE state = 'accepted_risk' AND accepted_until IS NULL"
        )
    )
    _case_rule(" AND accepted_until IS NOT NULL")
    if inspector.has_table(_SETTINGS):
        op.execute(sa.text(_RESTORE))
    op.execute(sa.text(f"DROP INDEX IF EXISTS {_HOLD_INDEX}"))
    op.drop_table(_TABLE, if_exists=True)
