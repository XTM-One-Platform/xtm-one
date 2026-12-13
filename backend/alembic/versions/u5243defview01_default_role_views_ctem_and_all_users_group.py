"""Default role views CTEM signals and cases; the built-in "All users" group carries it (#5243)

Product rule (Sam, 13 Dec 2026): by default everyone does everything except
decide on CTEM cases. The upgrade, in order:

1. the built-in ``Default`` role (``builtin_key = 'default'``) gains
   ``ctem.signals.view`` and ``ctem.cases.view`` when it lacks them. Only those
   two are added: whatever an administrator set on the role (a narrowed general
   capability, a removed one) is kept as it is, and ``ctem.cases.decide`` is
   never added;
2. the built-in group "All users" (``seed_key = 'default_members'``, kind
   ``access``, ``auto_join`` on) is created when missing (a name already taken
   gets a suffix, as the boot seed does), bound to the Default role, and every
   active account is put in it (``source = 'manual'``, ``ON CONFLICT DO
   NOTHING``). Its later members join at their creation
   (``ctem_groups.join_viewers_at_creation``), never at a sign-in.

Nobody loses a right: the views are added, nothing is taken off. Who gains:
every person whose CTEM rights came from the platform default only (no group
carrying a CTEM role); members of "CTEM Viewers" already held both views.

Bounded: one role row, one group row, one ``INSERT ... SELECT`` over the
active users. Fresh installs run ``create_all`` + ``stamp head`` and get the
same state from the boot seed (``capabilities.seed_builtin_roles``,
``ctem_groups.seed_default_group``).

Downgrade removes the group this revision created (found by its seed key; its
bindings and memberships cascade) and takes the two views off the Default role.

Revision ID: u5243defview01
Revises: t5222tiles01
Create Date: 2026-12-12 23:50:00.000000
"""

import json
import uuid
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa

from alembic import op

revision: str = "u5243defview01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "t5222tiles01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Frozen copies of ``services/capabilities.py`` and ``services/ctem_groups.py`` at this revision.
_VIEWS = ["ctem.signals.view", "ctem.cases.view"]
_DEFAULT_ROLE_KEY = "default"
_GROUP_KEY = "default_members"
_GROUP_NAME = "All users"
_GROUP_DESCRIPTION = (
    "Every account, with the Default role: every general capability and read access to the CTEM "
    "signals and cases. Every account joins it when it is created; an administrator may remove anyone. "
    "Its role counts only for a person no other group gives a role of that kind."
)


def _with_views(held: list[Any]) -> list[Any]:
    """*held* with the two CTEM views appended when missing; nothing else changes."""
    return held + [c for c in _VIEWS if c not in held]


def _without_views(held: list[Any]) -> list[Any]:
    return [c for c in held if c not in _VIEWS]


def _free_group_name(conn: Any, wanted: str) -> str:
    name, suffix = wanted, 2
    while conn.execute(sa.text("SELECT 1 FROM groups WHERE name = :n"), {"n": name}).scalar():
        name = f"{wanted} ({suffix})"
        suffix += 1
    return name


def upgrade() -> None:
    conn = op.get_bind()
    role = conn.execute(
        sa.text("SELECT id, capabilities FROM roles WHERE builtin_key = :k"), {"k": _DEFAULT_ROLE_KEY}
    ).first()
    if role is None:
        # No Default role yet (a database the boot seed has not reached): the seed writes it whole.
        return
    held = list(role[1] or [])
    wanted = _with_views(held)
    if wanted != held:
        conn.execute(
            sa.text("UPDATE roles SET capabilities = CAST(:caps AS json), updated_at = now() WHERE id = :id"),
            {"caps": json.dumps(wanted), "id": role[0]},
        )

    if conn.execute(sa.text("SELECT 1 FROM groups WHERE seed_key = :k"), {"k": _GROUP_KEY}).scalar():
        return
    group_id = uuid.uuid4()
    conn.execute(
        sa.text(
            "INSERT INTO groups (id, name, description, ai_disabled, auto_join, kind, seed_key, created_at, updated_at) "
            "VALUES (:id, :name, :description, false, true, 'access', :key, now(), now())"
        ),
        {
            "id": group_id,
            "name": _free_group_name(conn, _GROUP_NAME),
            "description": _GROUP_DESCRIPTION,
            "key": _GROUP_KEY,
        },
    )
    conn.execute(
        sa.text(
            "INSERT INTO group_roles (id, group_id, role_id, created_at) VALUES (gen_random_uuid(), CAST(:g AS uuid), :r, now())"
        ),
        {"g": group_id, "r": role[0]},
    )
    conn.execute(
        sa.text(
            "INSERT INTO group_members (id, group_id, user_id, source, created_at) "
            "SELECT gen_random_uuid(), CAST(:g AS uuid), u.id, 'manual', now() FROM users u WHERE u.is_active "
            "ON CONFLICT ON CONSTRAINT uq_group_members_group_user DO NOTHING"
        ),
        {"g": group_id},
    )


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(sa.text("DELETE FROM groups WHERE seed_key = :k"), {"k": _GROUP_KEY})
    role = conn.execute(
        sa.text("SELECT id, capabilities FROM roles WHERE builtin_key = :k"), {"k": _DEFAULT_ROLE_KEY}
    ).first()
    if role is None:
        return
    held = list(role[1] or [])
    kept = _without_views(held)
    if kept != held:
        conn.execute(
            sa.text("UPDATE roles SET capabilities = CAST(:caps AS json), updated_at = now() WHERE id = :id"),
            {"caps": json.dumps(kept), "id": role[0]},
        )
