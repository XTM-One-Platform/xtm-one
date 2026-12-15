"""ticket behaviours per team, out of the cases settings (#5258)

Adds ``ticket_behaviors`` (``models/ticket_behaviors.py``): one Default per
organization and at most one behaviour per team. The ticketing of the cases settings
(``cases_settings.settings.ticketing``) moves into it, organization by organization:

- the Default takes the organization's ticket behaviour and eligibility (``sync``) and
  where its tickets went: the legacy single target (``integration``, ``project``), else
  the named target ``default_target`` names, else the first named target. The legacy
  target's tickets keep the case's own correlation, so a ticket opened before is found
  again and no second ticket is opened. A named target that becomes the Default (and is
  no team's behaviour) has its tickets moved onto the Default on every case of the
  organization: ``sync.target`` is dropped and the stored ``sync.correlation`` (the
  remote ticket's ``xtm-ctem-<case16>-<id>``) is kept, so the sync finds the same ticket;
- each named target with an owning team becomes that team's behaviour (the first one
  per team), its id kept as ``slug`` so its tickets keep their correlation
  (``xtm-ctem-<case16>-<id>``); a team that is no longer a platform group is left out;
- every organization holding a profile gets a Default, empty when nothing was declared
  (an empty Default opens no ticket).

The routing rules and the named targets without a team have no home in the new
model: they are counted in the migration log. Then ``ticketing`` leaves the cases
settings.

Bounded (rule 4): one statement per organization, each committed on its own. Lock
profile (rule 5): the CREATE TABLE runs under ``terminate_lock_holders`` and
``set_lock_timeout``.

Downgrade writes each organization's behaviours back as ``ticketing`` in its cases
settings (the Default as the single target, the team behaviours as named targets),
then drops the table.

Revision ID: t5258tbeh01
Revises: f5292nodr01
Create Date: 2026-12-13 09:05:00.000000
"""

import json
import logging
import uuid
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op
from app.core.migration_ddl import (DEFAULT_LOCK_TIMEOUT, set_lock_timeout,
                                    terminate_lock_holders)
from sqlalchemy.dialects import postgresql

revision: str = "t5258tbeh01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "f5292nodr01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.t5258tbeh01")

_TABLE = "ticket_behaviors"
_CASES = "cases_settings"


def _has_table(conn: sa.engine.Connection, name: str) -> bool:
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() AND table_name = :n"
            ),
            {"n": name},
        ).scalar()
    )


def _str(value: Any, limit: int) -> str:
    return str(value or "").strip()[:limit]


def behaviors_of(ticketing: Any, group_ids: set[str]) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, int]]:
    """The Default and the team behaviours one organization's ``ticketing`` JSON becomes, and what was left out.

    Pure, so the migration test reads it without a database. ``group_ids`` are the platform
    groups that exist: a target owned by another id is left out (``dropped_teams``).
    """
    t = ticketing if isinstance(ticketing, dict) else {}
    targets = [x for x in (t.get("targets") or []) if isinstance(x, dict)]
    rules = [x for x in (t.get("rules") or []) if isinstance(x, dict)]
    legacy_integration = _str(t.get("integration"), 100)
    default: dict[str, Any] = {
        "integration": legacy_integration,
        "project": _str(t.get("project"), 200),
        "repository_mode": "fixed",
        "repository": "",
        "sync": t.get("sync") if isinstance(t.get("sync"), dict) else {},
    }
    chosen: dict[str, Any] | None = None
    if not legacy_integration and targets:
        wanted = _str(t.get("default_target"), 48)
        chosen = next((x for x in targets if wanted and x.get("id") == wanted), None) or targets[0]
        default = {
            "integration": _str(chosen.get("integration"), 100),
            "project": _str(chosen.get("project"), 200),
            "repository_mode": chosen.get("repository_mode") if chosen.get("repository_mode") == "finding" else "fixed",
            "repository": _str(chosen.get("repository"), 200),
            "sync": chosen.get("sync") if isinstance(chosen.get("sync"), dict) else {},
        }
    teams: list[dict[str, Any]] = []
    seen: set[str] = set()
    counts = {"rules": len(rules), "untargeted": 0, "dropped_teams": 0, "duplicate_teams": 0}
    for target in targets:
        owner = _str(target.get("owner_group"), 100)
        if not owner:
            if target is not chosen:
                counts["untargeted"] += 1
            continue
        if owner not in group_ids:
            counts["dropped_teams"] += 1
            continue
        if owner in seen:
            counts["duplicate_teams"] += 1
            continue
        seen.add(owner)
        teams.append(
            {
                "owner_group_id": owner,
                "slug": _str(target.get("id"), 48),
                "name": _str(target.get("name"), 120),
                "integration": _str(target.get("integration"), 100),
                "project": _str(target.get("project"), 200),
                "repository_mode": "finding" if target.get("repository_mode") == "finding" else "fixed",
                "repository": _str(target.get("repository"), 200),
                "sync": target.get("sync") if isinstance(target.get("sync"), dict) else {},
            }
        )
    return default, teams, counts


def default_slug(ticketing: Any, teams: list[dict[str, Any]]) -> str:
    """The id of the named target that becomes the Default, when its tickets must move onto it, else ``""``.

    Only with no legacy ``integration`` and named targets declared; a chosen target that is
    also a team's behaviour keeps its tickets there (same slug, same correlation).
    """
    t = ticketing if isinstance(ticketing, dict) else {}
    targets = [x for x in (t.get("targets") or []) if isinstance(x, dict)]
    if _str(t.get("integration"), 100) or not targets:
        return ""
    wanted = _str(t.get("default_target"), 48)
    chosen = next((x for x in targets if wanted and x.get("id") == wanted), None) or targets[0]
    slug = _str(chosen.get("id"), 48)
    if not slug or slug == "default" or any(team.get("slug") == slug for team in teams):
        return ""
    return slug


def retarget_tickets(tickets: Any, slug: str) -> list[dict[str, Any]] | None:
    """*tickets* with the entries of target *slug* moved onto the Default (``sync.target`` dropped), else ``None``.

    The stored ``sync.correlation`` is kept: it is the one the remote ticket carries.
    """
    if not slug or not isinstance(tickets, list):
        return None
    out: list[Any] = []
    changed = False
    for ticket in tickets:
        sync = ticket.get("sync") if isinstance(ticket, dict) else None
        if isinstance(sync, dict) and str(sync.get("target") or "") == slug:
            ticket = {**ticket, "sync": {k: v for k, v in sync.items() if k != "target"}}
            changed = True
        out.append(ticket)
    return out if changed else None


_CASES_PAGE = 5000


def _retarget_cases(conn: sa.engine.Connection, org: Any, slug: str) -> int:
    """Move the tickets of named target *slug* onto the Default on every case of *org*, by pages of 5000."""
    if not slug or not _has_table(conn, "ctem_cases"):
        return 0
    moved, last = 0, None
    while True:
        page = conn.execute(
            sa.text(
                "SELECT id, tickets FROM ctem_cases WHERE organization_id = :org "
                "AND (CAST(:last AS uuid) IS NULL OR id > CAST(:last AS uuid)) ORDER BY id LIMIT :n"
            ),
            {"org": org, "last": None if last is None else str(last), "n": _CASES_PAGE},
        ).all()
        for case_id, tickets in page:
            value = json.loads(tickets) if isinstance(tickets, str) else tickets
            rewritten = retarget_tickets(value, slug)
            if rewritten is not None:
                conn.execute(
                    sa.text("UPDATE ctem_cases SET tickets = CAST(:t AS json) WHERE id = :id"),
                    {"t": json.dumps(rewritten, default=str), "id": case_id},
                )
                moved += 1
        if len(page) < _CASES_PAGE:
            return moved
        last = page[-1][0]


def ticketing_of(default: dict[str, Any] | None, teams: list[dict[str, Any]]) -> dict[str, Any]:
    """Downgrade: the ``ticketing`` JSON of one organization's behaviours (the Default as the single target)."""
    d = default or {}
    return {
        "integration": d.get("integration") or "",
        "project": d.get("project") or "",
        "sync": d.get("sync") or {},
        "targets": [
            {
                "id": t.get("slug") or str(t.get("id"))[:8],
                "name": t.get("name") or "",
                "integration": t.get("integration") or "",
                "project": t.get("project") or "",
                "repository_mode": t.get("repository_mode") or "fixed",
                "repository": t.get("repository") or "",
                "owner_group": str(t.get("owner_group_id") or ""),
                "sync": t.get("sync") or {},
            }
            for t in teams
        ],
        "rules": [],
        "default_target": "",
    }


_INSERT = sa.text(
    """
    INSERT INTO ticket_behaviors (id, organization_id, is_default, owner_group_id, slug, name, integration, project,
                                  repository_mode, repository, sync, revision)
    VALUES (:id, :org, :is_default, :group, :slug, :name, :integration, :project, :mode, :repository,
            CAST(:sync AS jsonb), 1)
    ON CONFLICT DO NOTHING
    """
)


def _insert(conn: sa.engine.Connection, org: Any, row: dict[str, Any], *, is_default: bool) -> None:
    conn.execute(
        _INSERT,
        {
            "id": uuid.uuid4(),
            "org": org,
            "is_default": is_default,
            "group": None if is_default else row["owner_group_id"],
            "slug": "" if is_default else row.get("slug", ""),
            "name": "" if is_default else row.get("name", ""),
            "integration": row.get("integration", ""),
            "project": row.get("project", ""),
            "mode": row.get("repository_mode", "fixed"),
            "repository": row.get("repository", ""),
            "sync": json.dumps(row.get("sync") or {}),
        },
    )


def move_ticketing(conn: sa.engine.Connection) -> dict[str, int]:
    """Each organization's ``ticketing`` into its behaviours, then the key out of its cases settings."""
    totals = {
        "organizations": 0,
        "teams": 0,
        "rules": 0,
        "untargeted": 0,
        "dropped_teams": 0,
        "duplicate_teams": 0,
        "retargeted_cases": 0,
    }
    if not _has_table(conn, _TABLE):
        return totals
    previous = conn.execute(sa.text("SELECT current_setting('lock_timeout')")).scalar()
    conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": DEFAULT_LOCK_TIMEOUT})
    try:
        group_ids = {str(g) for (g,) in conn.execute(sa.text("SELECT id FROM groups")).all()}
        orgs = [org for (org,) in conn.execute(sa.text("SELECT id FROM organizations ORDER BY 1")).all()]
        for org in orgs:
            ticketing: Any = None
            if _has_table(conn, _CASES):
                ticketing = conn.execute(
                    sa.text("SELECT settings -> 'ticketing' FROM cases_settings WHERE organization_id = :org"),
                    {"org": org},
                ).scalar()
            default, teams, counts = behaviors_of(ticketing, group_ids)
            _insert(conn, org, default, is_default=True)
            for team in teams:
                _insert(conn, org, team, is_default=False)
            totals["retargeted_cases"] += _retarget_cases(conn, org, default_slug(ticketing, teams))
            if _has_table(conn, _CASES):
                conn.execute(
                    sa.text(
                        "UPDATE cases_settings SET settings = settings - 'ticketing' "
                        "WHERE organization_id = :org AND settings ? 'ticketing'"
                    ),
                    {"org": org},
                )
            totals["organizations"] += 1
            totals["teams"] += len(teams)
            for key, value in counts.items():
                totals[key] += value
    finally:
        conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": previous})
    logger.info("ticket behaviours moved: %s", totals)
    return totals


def move_back(conn: sa.engine.Connection) -> int:
    """Downgrade: each organization's behaviours written back as ``ticketing`` in its cases settings."""
    if not _has_table(conn, _TABLE) or not _has_table(conn, _CASES):
        return 0
    written = 0
    orgs = [org for (org,) in conn.execute(sa.text("SELECT DISTINCT organization_id FROM ticket_behaviors")).all()]
    for org in orgs:
        rows = [
            dict(r._mapping)
            for r in conn.execute(
                sa.text("SELECT * FROM ticket_behaviors WHERE organization_id = :org"), {"org": org}
            ).all()
        ]
        default = next((r for r in rows if r["is_default"]), None)
        teams = [r for r in rows if not r["is_default"]]
        written += (
            conn.execute(
                sa.text(
                    "UPDATE cases_settings SET settings = settings || jsonb_build_object('ticketing', CAST(:t AS jsonb)) "
                    "WHERE organization_id = :org"
                ),
                {"org": org, "t": json.dumps(ticketing_of(default, teams), default=str)},
            ).rowcount
            or 0
        )
    return written


def _create() -> None:
    op.create_table(
        _TABLE,
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE", name="fk_ticket_behaviors_organization_id"),
            nullable=False,
        ),
        sa.Column("is_default", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column(
            "owner_group_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("groups.id", ondelete="CASCADE", name="fk_ticket_behaviors_owner_group_id"),
            nullable=True,
        ),
        sa.Column("slug", sa.String(48), nullable=False, server_default=""),
        sa.Column("name", sa.String(120), nullable=False, server_default=""),
        sa.Column("integration", sa.String(100), nullable=False, server_default=""),
        sa.Column("project", sa.String(200), nullable=False, server_default=""),
        sa.Column("repository_mode", sa.String(10), nullable=False, server_default="fixed"),
        sa.Column("repository", sa.String(200), nullable=False, server_default=""),
        sa.Column("sync", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("revision", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column(
            "author_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint("is_default = (owner_group_id IS NULL)", name="ck_ticket_behaviors_default_has_no_team"),
    )
    op.create_index(
        "uq_ticket_behaviors_default", _TABLE, ["organization_id"], unique=True, postgresql_where=sa.text("is_default")
    )
    op.create_index(
        "uq_ticket_behaviors_team",
        _TABLE,
        ["organization_id", "owner_group_id"],
        unique=True,
        postgresql_where=sa.text("owner_group_id IS NOT NULL"),
    )


def upgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn, _TABLE):
        terminate_lock_holders(conn, "organizations")
        set_lock_timeout(conn)
        _create()
    # Commits the CREATE TABLE first: each organization's move is its own short transaction.
    with op.get_context().autocommit_block():
        move_ticketing(op.get_bind())


def downgrade() -> None:
    with op.get_context().autocommit_block():
        move_back(op.get_bind())
    conn = op.get_bind()
    if _has_table(conn, _TABLE):
        terminate_lock_holders(conn, _TABLE)
        set_lock_timeout(conn)
        op.execute(f"DROP TABLE IF EXISTS {_TABLE}")
