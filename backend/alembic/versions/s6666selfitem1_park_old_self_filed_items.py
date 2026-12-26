"""park the old work items an agent filed for itself out of its own reach, and record who created a shared entry

From #6666 an agent reads, claims and settles the items it filed for itself
while acting for a person who cannot open it. Its inbox would then start every
unfinished one at the deploy, on a brief that may be weeks old. Each unfinished
item that only this new grant reaches is parked once: ``blocked`` on a decision
card (put it back, or cancel), its reason stated, so the owner agent reads and
closes it at once and nothing starts until someone decides. An item its agent
already reached is left alone: its person owns the agent or may open it, or the
agent's owner may write the workspace it is filed in.

What the item waited on (items, references) is moved with its previous status
into ``payload._parked_by_s6666``: a reference satisfied later would reopen it.
A claim is kept, so a run still working the item finishes it. The downgrade puts
every item still parked back as it was. The number of rows is logged.

``shared_states.created_by_agent_id``: nullable, no default, no backfill (who
created an entry was not recorded). A metadata-only ``ADD COLUMN``.

Revision ID: s6666selfitem1
Revises: h6632fhold01
Create Date: 2026-12-26 09:00:00.000000
"""

import logging
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

revision: str = "s6666selfitem1"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "h6632fhold01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

_STATES = "shared_states"
_COLUMN = "created_by_agent_id"
_STASH = "_parked_by_s6666"
_WRITE_TIERS = ("config", "config_with_chats")
_REASON = (
    "Parked: this agent filed the item for itself while acting for a person who cannot open it, and its own runs "
    "could not see it until now. Its brief may be out of date, so it is not started by itself."
)

_UUID = postgresql.UUID(as_uuid=True)
_JSON = sa.JSON(none_as_null=True)
_items = sa.table(
    "work_items",
    *(sa.column(n, _UUID) for n in ("id", "user_id", "workspace_id", "owner_agent_id", "created_by_agent_id")),
    *(sa.column(n, sa.Boolean) for n in ("is_company_managed", "needs_human")),
    *(sa.column(n, sa.Text) for n in ("status", "blocked_reason", "action_mode")),
    *(sa.column(n, _JSON) for n in ("payload", "claim_notes", "blocked_on", "blocked_on_refs", "ask")),
    *(sa.column(n, sa.DateTime(timezone=True)) for n in ("created_at", "last_activity_at")),
)
_SHARES = ("shared_user_ids", "shared_user_permissions", "shared_group_ids", "shared_group_permissions")
_agents = sa.table(
    "agents",
    *(sa.column(n, _UUID) for n in ("id", "user_id")),
    *(sa.column(n, sa.Boolean) for n in ("is_company_managed", "access_restricted")),
    *(sa.column(n, _JSON) for n in _SHARES),
)
_workspaces = sa.table(
    "workspaces",
    *(sa.column(n, _UUID) for n in ("id", "user_id")),
    *(sa.column(n, sa.Boolean) for n in ("is_company_managed", "is_archived")),
    *(sa.column(n, _JSON) for n in _SHARES),
)
_users = sa.table("users", sa.column("id", _UUID), sa.column("role", sa.Text))
_group_members = sa.table("group_members", sa.column("user_id", _UUID), sa.column("group_id", _UUID))


def _groups_of(conn: Any, user_id: Any) -> set[str]:
    rows = conn.execute(sa.select(_group_members.c.group_id).where(_group_members.c.user_id == user_id))
    return {str(group_id) for group_id in rows.scalars()}


def _may_open(conn: Any, agent: Any, user_id: Any) -> bool:
    """The person was given the agent: company-managed and not narrowed, or shared with them or their group."""
    if agent.is_company_managed and not agent.access_restricted:
        return True
    if str(user_id) in (agent.shared_user_ids or []):
        return True
    return bool(_groups_of(conn, user_id) & set(agent.shared_group_ids or []))


def _may_write(conn: Any, workspace_id: Any, user_id: Any) -> bool:
    """The agent's owner may write the workspace the item is filed in: their runs already reach it."""
    if workspace_id is None or user_id is None:
        return False
    workspace = conn.execute(sa.select(_workspaces).where(_workspaces.c.id == workspace_id)).first()
    if workspace is None or workspace.is_archived:
        return False
    if conn.execute(sa.select(_users.c.role).where(_users.c.id == user_id)).scalar() == "admin":
        return True
    if workspace.is_company_managed:
        return False
    if workspace.user_id == user_id:
        return True
    if (workspace.shared_user_permissions or {}).get(str(user_id)) in _WRITE_TIERS:
        return True
    tiers = workspace.shared_group_permissions or {}
    return any(tiers.get(group_id) in _WRITE_TIERS for group_id in _groups_of(conn, user_id))


def _card(created_at: datetime | None) -> dict[str, Any]:
    filed = f" on {created_at:%d %b %Y}" if created_at else ""
    return {
        "question": "Put this old work item back in the queue, or cancel it?",
        "context": (
            f"An agent filed it for itself{filed} while working on your request, and could not see it since.\n"
            "The agent can work it now, but its brief may be out of date.\n"
            "Cancel it if it is no longer needed; put it back only if it still is."
        ),
        "options": [
            {
                "key": "requeue",
                "label": "Put it back in the queue",
                "effect": "Its owner agent takes it again, with your answer in its context.",
            },
            {"key": "cancel", "label": "Cancel it", "effect": "Its owner agent closes it as no longer needed."},
        ],
        "recommendation": "cancel",
    }


def park_unseen_items(conn: Any) -> int:
    """Park every unfinished item only the new grant reaches; returns how many."""
    rows = conn.execute(
        sa.select(_items)
        .where(
            _items.c.status.in_(("open", "claimed", "in_progress", "blocked")),
            _items.c.owner_agent_id == _items.c.created_by_agent_id,
            _items.c.user_id.is_not(None),
            _items.c.is_company_managed.is_not(True),
            _items.c.action_mode.is_(None),
        )
        .with_for_update()
    ).all()
    now = datetime.now(UTC)
    agents: dict[Any, Any] = {}
    parked = 0
    for row in rows:
        if row.owner_agent_id not in agents:
            agents[row.owner_agent_id] = conn.execute(
                sa.select(_agents).where(_agents.c.id == row.owner_agent_id)
            ).first()
        agent = agents[row.owner_agent_id]
        payload = row.payload if isinstance(row.payload, dict) else {}
        if agent is None or row.user_id == agent.user_id or _STASH in payload:
            continue
        if _may_open(conn, agent, row.user_id) or _may_write(conn, row.workspace_id, agent.user_id):
            continue
        before = {
            name: getattr(row, name)
            for name in ("status", "blocked_reason", "blocked_on", "blocked_on_refs", "needs_human", "ask")
        }
        # A card already asking a person something keeps its question.
        asked = bool(row.needs_human and row.ask)
        conn.execute(
            sa.update(_items)
            .where(_items.c.id == row.id)
            .values(
                status="blocked",
                needs_human=True,
                ask=row.ask if asked else _card(row.created_at),
                blocked_reason=row.blocked_reason if asked else _REASON,
                blocked_on=None,
                blocked_on_refs=None,
                payload={**payload, _STASH: before},
                claim_notes=[*(row.claim_notes or []), {"at": now.isoformat(), "text": _REASON}],
                last_activity_at=now,
            )
        )
        parked += 1
    return parked


def restore_parked_items(conn: Any) -> int:
    """Put back as they were the items still parked; one answered or closed since keeps its state."""
    rows = conn.execute(
        sa.select(_items)
        .where(_items.c.status == "blocked", sa.cast(_items.c.payload, sa.Text).contains(_STASH))
        .with_for_update()
    ).all()
    for row in rows:
        payload = dict(row.payload)
        before = payload.pop(_STASH)
        conn.execute(sa.update(_items).where(_items.c.id == row.id).values(**before, payload=payload))
    return len(rows)


def _has_column(conn: Any) -> bool:
    return any(c["name"] == _COLUMN for c in sa.inspect(conn).get_columns(_STATES))


def upgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    if inspector.has_table(_STATES) and not _has_column(conn):
        terminate_lock_holders(conn, _STATES)
        set_lock_timeout(conn)
        op.execute(f"ALTER TABLE {_STATES} ADD COLUMN IF NOT EXISTS {_COLUMN} UUID")
    if inspector.has_table("work_items"):
        set_lock_timeout(conn)
        logger.info("s6666selfitem1: parked %d work item(s) their agent filed for itself", park_unseen_items(conn))


def downgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    if inspector.has_table("work_items"):
        set_lock_timeout(conn)
        restore_parked_items(conn)
    if inspector.has_table(_STATES) and _has_column(conn):
        terminate_lock_holders(conn, _STATES)
        set_lock_timeout(conn)
        op.execute(f"ALTER TABLE {_STATES} DROP COLUMN IF EXISTS {_COLUMN}")
