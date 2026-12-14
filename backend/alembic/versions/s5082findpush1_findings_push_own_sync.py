"""organization_context_syncs: the findings push becomes its own sync per module (#5082)

Until #5082 a module's findings push was a flag on its outbound inventory sync (section ``assets``):
``push_findings`` for OpenCTI, ``findings`` for OpenCRQ and OpenAEV. Turning findings on pushed the
whole inventory. Each outbound ``assets`` sync to opencti, opencrq or openaev whose flag is set, or
that holds keys of pushed findings, gets a new sync of section ``findings`` for the same module:

- the same owner, schedule, enabled state and pause reason;
- the switch, the ``finding_*`` filters and the OpenCTI markings moved from the inventory sync;
- the ``outbound_ids`` of the findings (and of the Systems created for their assets) moved with them,
  so a later run of the findings push still withdraws what was pushed.

The inventory sync keeps its row, id, schedule, state and every other filter; only the moved keys
leave it. Idempotent: a module that already has a findings sync is left as it is. Data only, no DDL.

Revision ID: s5082findpush1
Revises: s5043primaryorg1
"""

import json
import uuid
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "s5082findpush1"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "s5043primaryorg1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SWITCH = {"opencti": "push_findings", "opencrq": "findings", "openaev": "findings"}
MOVED_FILTERS = (
    "finding_kinds",
    "finding_providers",
    "finding_severities",
    "finding_kev",
    "finding_min_cvss",
    "finding_min_epss",
    "finding_cases_only",
    "finding_excluded_providers",
    "markings",
    "marking_labels",
)
#: outbound_ids key prefixes of findings per module (OpenCTI: has, Note, a finding's own System).
MOVED_ID_PREFIXES = {
    "opencti": ("finding:", "finding-note:", "finding-system:"),
    "opencrq": ("ev:",),
    "openaev": ("aevf:",),
}


def split(source: str, filters: dict, ids: dict) -> tuple[dict, dict, dict, dict] | None:
    """``(inventory filters, findings filters, inventory ids, findings ids)``, or ``None`` when nothing moves."""
    switch = SWITCH[source]
    prefixes = MOVED_ID_PREFIXES[source]
    moved_ids = {k: v for k, v in ids.items() if k.startswith(prefixes)}
    on = filters.get(switch) in (True, "true", "True", 1)
    if not on and not moved_ids:
        return None
    findings = {k: filters[k] for k in MOVED_FILTERS if k in filters}
    findings[switch] = on
    if "tenant_id" in filters:
        findings["tenant_id"] = filters["tenant_id"]
    inventory = {k: v for k, v in filters.items() if k not in MOVED_FILTERS and k != switch}
    kept_ids = {k: v for k, v in ids.items() if k not in moved_ids}
    return inventory, findings, kept_ids, moved_ids


_COLUMNS = "frequency, hour, minute, weekday, timezone, enabled, paused_reason, owner_user_id, next_run_at"


def upgrade() -> None:
    conn = op.get_bind()
    rows = conn.execute(
        sa.text(
            "SELECT id, source, filters, outbound_ids FROM organization_context_syncs "
            "WHERE direction = 'outbound' AND section = 'assets' AND source IN ('opencti', 'opencrq', 'openaev') "
            "ORDER BY created_at"
        )
    ).all()
    done: set[str] = {
        str(s)
        for (s,) in conn.execute(
            sa.text("SELECT source FROM organization_context_syncs WHERE section = 'findings'")
        ).all()
    }
    for sync_id, source, filters, ids in rows:
        if source in done:
            continue
        parts = split(source, dict(filters or {}), dict(ids or {}))
        if parts is None:
            continue
        inventory, findings, kept_ids, moved_ids = parts
        new_id = str(uuid.uuid4())
        conn.execute(
            sa.text(
                f"INSERT INTO organization_context_syncs (id, section, source, direction, filters, outbound_ids, "  # noqa: S608
                f"batch_type, remove_gone, excluded_external_ids, created_at, {_COLUMNS}) "
                f"SELECT CAST(:new_id AS uuid), 'findings', source, 'outbound', CAST(:filters AS jsonb), "
                f"CAST(:ids AS jsonb), '', true, '[]'::jsonb, now(), {_COLUMNS} "
                "FROM organization_context_syncs WHERE id = :id"
            ),
            {"new_id": new_id, "filters": json.dumps(findings), "ids": json.dumps(moved_ids), "id": sync_id},
        )
        conn.execute(
            sa.text(
                "UPDATE organization_context_syncs SET filters = CAST(:filters AS jsonb), "
                "outbound_ids = CAST(:ids AS jsonb) WHERE id = :id"
            ),
            {"filters": json.dumps(inventory), "ids": json.dumps(kept_ids), "id": sync_id},
        )
        done.add(source)


def downgrade() -> None:
    conn = op.get_bind()
    rows = conn.execute(
        sa.text(
            "SELECT id, source, filters, outbound_ids FROM organization_context_syncs "
            "WHERE direction = 'outbound' AND section = 'findings' ORDER BY created_at"
        )
    ).all()
    for sync_id, source, filters, ids in rows:
        target = conn.execute(
            sa.text(
                "SELECT id, filters, outbound_ids FROM organization_context_syncs "
                "WHERE direction = 'outbound' AND section = 'assets' AND source = :s ORDER BY created_at LIMIT 1"
            ),
            {"s": source},
        ).first()
        if target is None:
            continue
        merged_filters = {**dict(target.filters or {}), **dict(filters or {})}
        merged_ids = {**dict(target.outbound_ids or {}), **dict(ids or {})}
        conn.execute(
            sa.text(
                "UPDATE organization_context_syncs SET filters = CAST(:f AS jsonb), outbound_ids = CAST(:i AS jsonb) "
                "WHERE id = :id"
            ),
            {"f": json.dumps(merged_filters), "i": json.dumps(merged_ids), "id": target.id},
        )
        conn.execute(sa.text("DELETE FROM organization_context_syncs WHERE id = :id"), {"id": sync_id})
