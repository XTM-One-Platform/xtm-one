"""platform_settings: image, speech and music fallback models (#3020)

Seven nullable columns: the model (and its provider config, and for speech its
voice) a generation is served by, once, when the model it runs on fails after
its retries. NULL means none (no backfill): the failure is said as before.
Video keeps its own ``video_fallback_models`` list (w10838vidfb1).

Revision ID: t3020mediafb1
Revises: s2971sigrecby1
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

revision: str = "t3020mediafb1"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "s2971sigrecby1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "platform_settings"
_COLUMNS: tuple[tuple[str, str], ...] = (
    ("image_fallback_provider_id", "UUID"),
    ("image_fallback_model", "VARCHAR(100)"),
    ("speech_fallback_provider_id", "UUID"),
    ("speech_fallback_model", "VARCHAR(100)"),
    ("speech_fallback_voice", "VARCHAR(200)"),
    ("music_fallback_provider_id", "UUID"),
    ("music_fallback_model", "VARCHAR(100)"),
)


def _existing(conn: sa.engine.Connection) -> set[str]:
    inspector = sa.inspect(conn)
    if not inspector.has_table(_TABLE):
        return set()
    return {col["name"] for col in inspector.get_columns(_TABLE)}


def upgrade() -> None:
    conn = op.get_bind()
    if not sa.inspect(conn).has_table(_TABLE):
        return
    # Guarded: the migrations CI job runs upgrade twice.
    missing = [(name, kind) for name, kind in _COLUMNS if name not in _existing(conn)]
    if not missing:
        return
    # ALTER TABLE needs ACCESS EXCLUSIVE: platform_settings is read inside long
    # transactions by the previous release's pods during a rollout (w10838vidfb1).
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    adds = ", ".join(f"ADD COLUMN IF NOT EXISTS {name} {kind}" for name, kind in missing)
    op.execute(f"ALTER TABLE {_TABLE} {adds}")


def downgrade() -> None:
    conn = op.get_bind()
    present = [name for name, _kind in _COLUMNS if name in _existing(conn)]
    if not present:
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    drops = ", ".join(f"DROP COLUMN IF EXISTS {name}" for name in present)
    op.execute(f"ALTER TABLE {_TABLE} {drops}")
