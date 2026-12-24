"""raise the stored module check token ceilings that hold their old default

The Module Analyst's token ceilings now count the prompt cache (issue #6576), and
their defaults moved with the count. Saving the settings page stores the whole
settings object, so a platform that saved it once holds the old defaults in
``platform_settings.health_settings``: with the spend limits unlocked, a stored
80,000 tokens per cycle would stop every healthy round. A stored
``module_analyst`` value is replaced only when it equals its old default; any
other value is an administrator's and stays.

The downgrade writes the old defaults back where the new ones are stored.

Lock profile: row updates of the one-row ``platform_settings`` table, no DDL.
Fresh installs run ``create_all`` + ``stamp head``: the body never executes there.

Revision ID: h6576mccap01
Revises: q6572licyear1
Create Date: 2026-12-24 10:40:00.000000
"""

import json
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout

revision: str = "h6576mccap01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "q6572licyear1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: ``module_analyst`` field: (old default, new default), frozen on the day it ran.
_DEFAULTS: dict[str, tuple[int, int]] = {
    "cycle_tokens": (80_000, 600_000),
    "day_tokens": (500_000, 4_000_000),
    "month_tokens": (10_000_000, 60_000_000),
}


def _moved(stored: Any, defaults: dict[str, tuple[int, int]]) -> dict[str, Any] | None:
    """*stored* with each ``module_analyst`` value equal to its first default moved to the second, else ``None``."""
    analyst = stored.get("module_analyst") if isinstance(stored, dict) else None
    if not isinstance(analyst, dict):
        return None
    changed = {key: after for key, (before, after) in defaults.items() if analyst.get(key) == before}
    return {**stored, "module_analyst": {**analyst, **changed}} if changed else None


def _move_stored(defaults: dict[str, tuple[int, int]]) -> None:
    conn = op.get_bind()
    set_lock_timeout(conn)
    rows = conn.execute(
        sa.text("SELECT id, health_settings FROM platform_settings WHERE health_settings IS NOT NULL")
    ).all()
    for row_id, raw in rows:
        moved = _moved(json.loads(raw) if isinstance(raw, str) else raw, defaults)
        if moved is None:
            continue
        conn.execute(
            sa.text("UPDATE platform_settings SET health_settings = CAST(:stored AS JSON) WHERE id = :id"),
            {"stored": json.dumps(moved), "id": row_id},
        )


def upgrade() -> None:
    _move_stored(_DEFAULTS)


def downgrade() -> None:
    _move_stored({key: (after, before) for key, (before, after) in _DEFAULTS.items()})
