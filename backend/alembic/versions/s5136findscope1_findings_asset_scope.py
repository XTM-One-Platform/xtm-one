"""organization_context_syncs: the findings push's asset scope replaces the cases-only box (#5136)

#5062 gave a findings push one box, ``finding_cases_only``: on, only the findings whose signal joined a case
leave; off, every finding the other filters select leaves, on an inventory asset or not. Sam, 12 Dec 2026:
the scope is hierarchical, three nested levels, and the default is his original use case, the findings on
the assets of the inventory whether or not they opened a case. Each findings sync (section ``findings``)
gets ``finding_scope``:

- ``cases`` when its box was on;
- ``inventory`` otherwise (the new default).

``finding_cases_only`` is removed. Idempotent: a sync that already names its scope keeps it. Data only, no DDL.

Revision ID: s5136findscope1
Revises: r5115gatestate1
"""

import json
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "s5136findscope1"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "r5115gatestate1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCOPE = "finding_scope"
LEGACY = "finding_cases_only"
SCOPES = ("all", "inventory", "cases")


def migrated(filters: dict) -> dict | None:
    """The filters with their scope named and the legacy box removed; ``None`` when nothing changes (pure)."""
    out = dict(filters)
    legacy = out.pop(LEGACY, None)
    if out.get(SCOPE) not in SCOPES:
        out[SCOPE] = "cases" if legacy in (True, "true", "True", 1) else "inventory"
    return None if out == filters else out


def upgrade() -> None:
    conn = op.get_bind()
    rows = conn.execute(
        sa.text(
            "SELECT id, filters FROM organization_context_syncs WHERE direction = 'outbound' AND section = 'findings'"
        )
    ).all()
    for sync_id, filters in rows:
        new = migrated(dict(filters or {}))
        if new is None:
            continue
        conn.execute(
            sa.text("UPDATE organization_context_syncs SET filters = CAST(:f AS jsonb) WHERE id = :id"),
            {"f": json.dumps(new), "id": sync_id},
        )


def downgrade() -> None:
    conn = op.get_bind()
    rows = conn.execute(
        sa.text(
            "SELECT id, filters FROM organization_context_syncs WHERE direction = 'outbound' AND section = 'findings'"
        )
    ).all()
    for sync_id, filters in rows:
        old = dict(filters or {})
        scope = old.pop(SCOPE, None)
        if scope is None:
            continue
        if scope == "cases":
            old[LEGACY] = True
        conn.execute(
            sa.text("UPDATE organization_context_syncs SET filters = CAST(:f AS jsonb) WHERE id = :id"),
            {"f": json.dumps(old), "id": sync_id},
        )
