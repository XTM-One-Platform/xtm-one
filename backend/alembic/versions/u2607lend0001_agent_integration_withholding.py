"""agents.integration_withholding: a shared agent lends its owner's integrations unless withheld

Sharing an agent now lends the owner's personal integrations it binds to the
people it is shared with on every path, chats included; the owner withholds
one explicitly (``integration_withholding``, the same
``{integration_ids, set_by, set_at}`` shape the former opt-in had). NULL
withholds nothing: no backfill, so a chat with a shared agent whose owner did
not lend now uses the owner's integrations, as its runs already did.

Each owner of such an agent gets one notification-bell entry naming the agents
and integrations now lent, linking to the first agent's settings where each
one can be withheld. ``integration_lending`` (the former opt-in) is no longer
read; it stays so the downgrade gives the previous release its data back.

Revision ID: u2607lend0001
Revises: u3158sigidx1
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

revision: str = "u2607lend0001"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "u3158sigidx1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "agents"
_COLUMN = "integration_withholding"
#: ``Activity.extra_data["notification_source"]`` of the notice (``notification_feed``).
NOTICE_SOURCE = "shared_agent_lending"
_PER_USER = "per_user"
#: Agents and integrations named in one summary before "and N more".
_SUMMARY_NAMES = 8


def _has_column(conn: sa.engine.Connection) -> bool:
    inspector = sa.inspect(conn)
    return inspector.has_table(_TABLE) and _COLUMN in {c["name"] for c in inspector.get_columns(_TABLE)}


def _ids(value: object) -> set[str]:
    """Canonical integration ids of a bindings mapping or a list."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return set()
    raw: list = []
    if isinstance(value, dict):
        for ids in value.values():
            raw.extend(ids if isinstance(ids, list) else [ids])
    elif isinstance(value, list):
        raw = value
    out: set[str] = set()
    for item in raw:
        try:
            out.add(str(uuid.UUID(str(item))))
        except (TypeError, ValueError):
            continue
    return out


def _list(value: object) -> set[str]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return set()
    return {str(v) for v in value} if isinstance(value, list) else set()


def _more(names: list[str]) -> str:
    shown = ", ".join(names[:_SUMMARY_NAMES])
    return f"{shown} and {len(names) - _SUMMARY_NAMES} more" if len(names) > _SUMMARY_NAMES else shown


def _send_notices(conn: sa.engine.Connection) -> None:
    """One bell entry per owner whose shared agents now lend integrations they did not lend."""
    inspector = sa.inspect(conn)
    if not (inspector.has_table("activities") and inspector.has_table("integrations")):
        return
    agent_columns = {c["name"] for c in inspector.get_columns(_TABLE)}
    if "integration_lending" not in agent_columns:
        return
    agents = conn.execute(
        sa.text(
            "SELECT id, name, user_id, integration_bindings, integration_lending, "
            "shared_user_ids, shared_group_ids FROM agents "
            "WHERE user_id IS NOT NULL AND is_company_managed IS NOT TRUE "
            "AND integration_bindings IS NOT NULL"
        )
    ).all()
    candidates = []
    for row in agents:
        people, groups = _list(row.shared_user_ids), _list(row.shared_group_ids)
        if not (people or groups):
            continue
        lending = row.integration_lending
        if isinstance(lending, str):
            try:
                lending = json.loads(lending)
            except ValueError:
                lending = None
        lent = _ids((lending or {}).get("integration_ids")) if isinstance(lending, dict) else set()
        unlent = _ids(row.integration_bindings) - lent
        if unlent:
            candidates.append((row, people, groups, unlent))
    if not candidates:
        return
    wanted = sorted({i for *_rest, unlent in candidates for i in unlent})
    integrations = {
        str(r.id): r
        for r in conn.execute(
            sa.text(
                "SELECT id, name, provider, user_id, is_company_managed, credential_mode, status, "
                "shared_user_ids, shared_group_ids FROM integrations WHERE id = ANY(CAST(:ids AS uuid[]))"
            ),
            {"ids": wanted},
        ).all()
    }
    by_owner: dict[str, list[dict]] = {}
    for row, people, groups, unlent in candidates:
        named = []
        for integration_id in sorted(unlent):
            integ = integrations.get(integration_id)
            # The owner's own connected personal integration (the one a chat
            # now uses with their account), not one each person
            # already connects their own account to, and not one every
            # person and group the agent reaches already holds.
            if (
                integ is None
                or integ.status != "connected"
                or str(integ.user_id) != str(row.user_id)
                or integ.is_company_managed
                or integ.credential_mode == _PER_USER
                or (people <= _list(integ.shared_user_ids) and groups <= _list(integ.shared_group_ids))
            ):
                continue
            named.append({"id": integration_id, "name": integ.name, "provider": integ.provider})
        if named:
            by_owner.setdefault(str(row.user_id), []).append(
                {"agent_id": str(row.id), "name": row.name, "integrations": named}
            )
    if not by_owner:
        return
    already = {
        str(r.user_id)
        for r in conn.execute(
            sa.text(
                "SELECT DISTINCT user_id FROM activities WHERE activity_type = 'notification' "
                "AND CAST(extra_data AS jsonb) ->> 'notification_source' = :source"
            ),
            {"source": NOTICE_SOURCE},
        ).all()
    }
    now = datetime.now(UTC)
    for owner_id, entries in by_owner.items():
        if owner_id in already:
            continue
        entries.sort(key=lambda e: ((e["name"] or "").lower(), e["agent_id"]))
        agent_names = [f"'{e['name']}'" for e in entries]
        integration_names = sorted({i["name"] for e in entries for i in e["integrations"]})
        title = (
            f"Agent '{entries[0]['name']}' now lends your integrations in the chats of the people it is shared with"
            if len(entries) == 1
            else f"{len(entries)} of your shared agents now lend your integrations in their chats"
        )
        summary = (
            f"A shared agent now uses its owner's integrations for the people it is shared with on every path, "
            f"chats included, as its assignments and flows already did. {_more(agent_names)} "
            f"{'uses' if len(entries) == 1 else 'use'} {_more(integration_names)} with your account in their chats. "
            "To keep one out of their chats and runs, turn it off under Lent to the people this agent is shared "
            "with, in the agent's settings."
        )
        extra = {
            "notification_source": NOTICE_SOURCE,
            "agents": entries,
            "path": f"/agents/{entries[0]['agent_id']}/config/general",
        }
        conn.execute(
            sa.text(
                "INSERT INTO activities (id, user_id, activity_type, agent_id, agent_name, title, summary, "
                "extra_data, created_at) VALUES (:id, :user_id, 'notification', :agent_id, :agent_name, :title, "
                ":summary, CAST(:extra AS json), :created_at)"
            ),
            {
                "id": uuid.uuid4(),
                "user_id": uuid.UUID(owner_id),
                "agent_id": uuid.UUID(entries[0]["agent_id"]) if len(entries) == 1 else None,
                "agent_name": "Sharing",
                "title": title[:500],
                "summary": summary,
                "extra": json.dumps(extra),
                "created_at": now,
            },
        )


def upgrade() -> None:
    conn = op.get_bind()
    if not sa.inspect(conn).has_table(_TABLE):
        return
    # Not gated on the column: on an existing install the startup create_all
    # adds it before this body runs. The notices are idempotent on their own.
    if not _has_column(conn):
        terminate_lock_holders(conn, _TABLE)
        set_lock_timeout(conn)
        op.execute(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {_COLUMN} JSON")
    _send_notices(conn)


def downgrade() -> None:
    conn = op.get_bind()
    if sa.inspect(conn).has_table("activities"):
        conn.execute(
            sa.text(
                "DELETE FROM activities WHERE activity_type = 'notification' "
                "AND CAST(extra_data AS jsonb) ->> 'notification_source' = :source"
            ),
            {"source": NOTICE_SOURCE},
        )
    if not _has_column(conn):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {_COLUMN}")
