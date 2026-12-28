"""clear a stored "on" of MCP client self-registration, off by default now (#7117)

``mcp_dcr_enabled`` is off by default from this release, on an upgraded
installation too: a ``true`` an administrator stored before
(``platform_settings.security_options``) goes back to the default. A stored
``false`` and every other option stay as they are, and so do the clients
already registered.

It runs once: an administrator who turns the option on again afterwards keeps
it on through later upgrades. ``MCP_DCR_ENABLED`` in the environment wins over
the stored value and is not touched.

Revision ID: w7117dcroff1
Revises: w7063blockat1
"""

import json
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout

revision: str = "w7117dcroff1"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "w7063blockat1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OPTION = "mcp_dcr_enabled"


def upgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    if not inspector.has_table("platform_settings"):
        return
    if "security_options" not in {c["name"] for c in inspector.get_columns("platform_settings")}:
        return
    set_lock_timeout(conn)
    rows = conn.execute(
        sa.text("SELECT id, security_options FROM platform_settings WHERE security_options IS NOT NULL FOR UPDATE")
    ).all()
    for row_id, raw in rows:
        try:
            values = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            continue
        if not isinstance(values, dict) or values.get(_OPTION) is not True:
            continue
        kept = {key: value for key, value in values.items() if key != _OPTION}
        conn.execute(
            sa.text("UPDATE platform_settings SET security_options = CAST(:values AS JSON) WHERE id = :id"),
            {"values": json.dumps(kept) if kept else None, "id": row_id},
        )


def downgrade() -> None:
    """Nothing to restore: the former release reads an absent value as its own default, on."""
