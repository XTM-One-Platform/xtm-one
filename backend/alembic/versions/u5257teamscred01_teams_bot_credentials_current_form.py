"""Teams bot credentials: the former two-part form moved to the current form

#5257 (release 1212, no legacy): the Teams bot integration reads its credential
as ``tenant_id||client_id||client_secret`` only; the former two-part
``client_id||client_secret`` form (no tenant) is refused from this release.
This data migration rewrites every stored ``teams_bot`` credential still in the
two-part form as ``||client_id||client_secret`` (an empty tenant: the
``botframework.com`` tenant endpoint, what the two-part form meant).

Idempotent: a credential already in three parts, empty, or unreadable under the
current SECRET_KEY is left as it is (logged by id, never its value); a re-run
finds nothing to change. Rows are read by keyset in batches of ``BATCH`` in
an ``autocommit_block`` (each statement commits on its own, backend/AGENTS.md
rule 4) under the session ``lock_timeout``; only
``integrations.access_token_enc`` of ``provider = 'teams_bot'`` rows changes, a
row update that takes no catalog lock.

Downgrade moves a credential whose tenant is empty back to the two-part form,
the one the previous release read.

Revision ID: u5257teamscred01
Revises: u5257dashviews01
Create Date: 2026-12-13 16:00:00.000000
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import DEFAULT_LOCK_TIMEOUT

revision: str = "u5257teamscred01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "u5257dashviews01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

#: Rows one batch reads and rewrites, each batch committed on its own (rule 4).
BATCH = 5000

_SELECT = sa.text(
    """
    SELECT id, access_token_enc FROM integrations
     WHERE provider = 'teams_bot' AND access_token_enc IS NOT NULL AND id > :after
     ORDER BY id
     LIMIT :batch
    """
)
_UPDATE = sa.text("UPDATE integrations SET access_token_enc = :enc WHERE id = :id")


def to_current_form(token: str) -> str | None:
    """The three-part form of a two-part credential, ``None`` when nothing changes."""
    parts = token.split("||")
    if len(parts) == 2 and all(parts):
        return f"||{parts[0]}||{parts[1]}"
    return None


def to_former_form(token: str) -> str | None:
    """The two-part form of a credential with an empty tenant, ``None`` when nothing changes."""
    parts = token.split("||")
    if len(parts) == 3 and not parts[0] and parts[1] and parts[2]:
        return f"{parts[1]}||{parts[2]}"
    return None


def _rewrite(rewrite: Callable[[str], str | None]) -> None:
    from app.core.security import decrypt_value, encrypt_value

    changed = skipped = 0
    after = "00000000-0000-0000-0000-000000000000"
    # Commits what ran before: the batches never run inside one long transaction.
    with op.get_context().autocommit_block():
        conn = op.get_bind()
        if not sa.inspect(conn).has_table("integrations"):
            return
        previous = conn.execute(sa.text("SELECT current_setting('lock_timeout')")).scalar()
        conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": DEFAULT_LOCK_TIMEOUT})
        try:
            while True:
                rows = conn.execute(_SELECT, {"after": after, "batch": BATCH}).fetchall()
                if not rows:
                    break
                for row_id, enc in rows:
                    try:
                        token = decrypt_value(enc)
                    except Exception:
                        skipped += 1
                        logger.warning("teams_bot integration %s: credential unreadable, left as it is", row_id)
                        continue
                    new = rewrite(token or "")
                    if new is not None:
                        conn.execute(_UPDATE, {"enc": encrypt_value(new), "id": row_id})
                        changed += 1
                after = str(rows[-1][0])
        finally:
            conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": previous})
    logger.info("#5257: teams_bot credentials: %d rewritten, %d unreadable", changed, skipped)


def upgrade() -> None:
    _rewrite(to_current_form)


def downgrade() -> None:
    _rewrite(to_former_form)
