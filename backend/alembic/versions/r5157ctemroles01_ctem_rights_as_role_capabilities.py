"""CTEM rights as role capabilities: built-in CTEM roles, drop groups.ctem_access and groups.ctem_notify (#5157)

CTEM rights move from a group field to role capabilities (``ctem.signals.view``,
``ctem.cases.view``, ``ctem.cases.decide``; ``services/capabilities.py``). The
upgrade, in order:

1. the built-in roles "CTEM Viewer" (both views) and "CTEM Operator" (both
   views and decide) are created when missing (found by ``builtin_key``; a
   name already taken gets a suffix, as the boot seed does);
2. the built-in Administrator role gets the three capabilities (the boot seed
   keeps it whole anyway);
3. each group's former right maps to the matching role: ``view`` -> CTEM
   Viewer, ``decide`` -> CTEM Operator (``ON CONFLICT DO NOTHING``). The
   ``Default`` role carries no CTEM capability, so a person reaches CTEM
   exactly through the groups that granted it before: nobody gains or loses
   access. ``ctem_notify`` off on a decide group dropped its members from the
   decision routing only; with case-owner routing a card is one item that the
   first answer closes, so the flag goes with no mapping (Sam, item 4ee95493,
   12 Dec 2026);
4. the two columns are dropped (lock-safe recipe, rule 5).

Bounded: the mapping is one ``INSERT ... SELECT`` over ``groups`` (a few
hundred rows at most). Fresh installs run ``create_all`` + ``stamp head`` and
get the roles and their bindings from the boot seed (``ctem_groups.py``).

Downgrade re-adds the two columns (``ctem_notify`` true, its default), writes
back each group's strongest right from its CTEM roles, removes the CTEM
bindings and roles it created by key, and takes the CTEM capabilities off the
Administrator role.

Revision ID: r5157ctemroles01
Revises: o5188orgcats01
Create Date: 2026-12-12 13:30:00.000000
"""

import json
import uuid
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

revision: str = "r5157ctemroles01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "o5188orgcats01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Frozen copies of ``services/capabilities.py`` at this revision.
_VIEW = ["ctem.signals.view", "ctem.cases.view"]
_DECIDE = "ctem.cases.decide"
_ROLES = (
    # (builtin_key, name, description, capabilities, the former group right it maps)
    (
        "ctem_viewer",
        "CTEM Viewer",
        "View the CTEM signals and cases of the organization, read only.",
        _VIEW,
        "view",
    ),
    (
        "ctem_operator",
        "CTEM Operator",
        "View the CTEM signals and cases and decide on them: triage signals, change cases, answer decisions.",
        [*_VIEW, _DECIDE],
        "decide",
    ),
)
_CTEM = [*_VIEW, _DECIDE]
_TABLE = "groups"
_COLUMNS = (("ctem_access", "VARCHAR(20)"), ("ctem_notify", "BOOLEAN NOT NULL DEFAULT true"))


def _has_column(conn: Any, table: str, column: str) -> bool:
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = :t AND column_name = :c"
            ),
            {"t": table, "c": column},
        ).scalar()
    )


def _role_id(conn: Any, key: str) -> Any:
    return conn.execute(sa.text("SELECT id FROM roles WHERE builtin_key = :k"), {"k": key}).scalar()


def _free_role_name(conn: Any, wanted: str) -> str:
    name, suffix = wanted, 2
    while conn.execute(sa.text("SELECT 1 FROM roles WHERE name = :n"), {"n": name}).scalar():
        name = f"{wanted} ({suffix})"
        suffix += 1
    return name


def upgrade() -> None:
    conn = op.get_bind()
    for key, name, description, caps, _right in _ROLES:
        if _role_id(conn, key) is None:
            conn.execute(
                sa.text(
                    "INSERT INTO roles (id, name, description, capabilities, builtin_key, platform_default, "
                    "created_at, updated_at) "
                    "VALUES (:id, :name, :description, CAST(:caps AS json), :key, false, now(), now())"
                ),
                {
                    "id": uuid.uuid4(),
                    "name": _free_role_name(conn, name),
                    "description": description,
                    "caps": json.dumps(caps),
                    "key": key,
                },
            )

    admin = conn.execute(sa.text("SELECT id, capabilities FROM roles WHERE builtin_key = 'administrator'")).first()
    if admin is not None:
        held = list(admin[1] or [])
        wanted = held + [c for c in _CTEM if c not in held]
        if wanted != held:
            conn.execute(
                sa.text("UPDATE roles SET capabilities = CAST(:caps AS json) WHERE id = :id"),
                {"caps": json.dumps(wanted), "id": admin[0]},
            )

    if _has_column(conn, _TABLE, "ctem_access"):
        for key, _name, _description, _caps, right in _ROLES:
            conn.execute(
                sa.text(
                    "INSERT INTO group_roles (id, group_id, role_id, created_at) "
                    "SELECT gen_random_uuid(), g.id, CAST(:role AS uuid), now() FROM groups g WHERE g.ctem_access = :right "
                    "ON CONFLICT ON CONSTRAINT uq_group_roles_group_role DO NOTHING"
                ),
                {"role": _role_id(conn, key), "right": right},
            )

    present = [c for c, _ in _COLUMNS if _has_column(conn, _TABLE, c)]
    if not present:
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    for column in present:
        op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {column}")


def downgrade() -> None:
    conn = op.get_bind()
    missing = [(c, ddl) for c, ddl in _COLUMNS if not _has_column(conn, _TABLE, c)]
    if missing:
        terminate_lock_holders(conn, _TABLE)
        set_lock_timeout(conn)
        for column, ddl in missing:
            op.execute(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {column} {ddl}")

    # Weakest first, so decide overwrites view on a group carrying both.
    for key, _name, _description, _caps, right in _ROLES:
        role = _role_id(conn, key)
        if role is None:
            continue
        conn.execute(
            sa.text(
                "UPDATE groups SET ctem_access = :right "
                "WHERE id IN (SELECT group_id FROM group_roles WHERE role_id = CAST(:role AS uuid))"
            ),
            {"right": right, "role": role},
        )
        conn.execute(sa.text("DELETE FROM group_roles WHERE role_id = CAST(:role AS uuid)"), {"role": role})
        conn.execute(sa.text("DELETE FROM roles WHERE id = CAST(:role AS uuid)"), {"role": role})

    admin = conn.execute(sa.text("SELECT id, capabilities FROM roles WHERE builtin_key = 'administrator'")).first()
    if admin is not None:
        held = list(admin[1] or [])
        kept = [c for c in held if c not in _CTEM]
        if kept != held:
            conn.execute(
                sa.text("UPDATE roles SET capabilities = CAST(:caps AS json) WHERE id = :id"),
                {"caps": json.dumps(kept), "id": admin[0]},
            )
