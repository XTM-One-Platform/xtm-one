"""exposure findings: re-key the rows keyed on their own asset

#5242: an OpenAEV finding (a port, a service, a host it found) carries no CVE, no
check and no rule, so its finding key fell back to the signal's subject, the
asset it is on: ``finding_key == asset_key``. Every exposure of one host then
folded into ONE row, each delivery overwriting the last. From this release the
key is the source's own finding id (``id:<external_id>``).

This migration gives each row keyed on its own asset that key, from the
``external_id`` the row kept (the last finding delivered: the earlier ones were
overwritten and come back as their own rows at their next delivery or sync). A
row with no external id, or whose new key another row of the same source and
asset already holds, is left as it is. State, sightings, use and asset links are
kept: only ``finding_key`` changes. The count re-keyed is logged.

Downgrade is a no-op: the old key carried nothing the new one does not.

Revision ID: f5242fkey01
Revises: t5222tiles01
Create Date: 2026-12-13 00:10:00.000000
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "f5242fkey01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "t5222tiles01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

#: Written out: a migration never imports a constant later releases may change.
SOURCE_ID_PREFIX = "id:"
#: The longest finding key the column holds.
KEY_MAX = 300

REKEY = sa.text(
    """
    UPDATE exposure_findings AS f
       SET finding_key = LEFT(:prefix || f.external_id, :key_max)
     WHERE lower(f.finding_key) = lower(f.asset_key)
       AND f.external_id IS NOT NULL
       AND f.external_id <> ''
       AND NOT EXISTS (
           SELECT 1 FROM exposure_findings AS o
            WHERE o.organization_id = f.organization_id
              AND o.source_provider = f.source_provider
              AND o.integration_id = f.integration_id
              AND o.asset_key = f.asset_key
              AND o.finding_key = LEFT(:prefix || f.external_id, :key_max)
       )
    """
)


def upgrade() -> None:
    done = op.get_bind().execute(REKEY, {"prefix": SOURCE_ID_PREFIX, "key_max": KEY_MAX})
    logger.info("#5242: %s exposure finding(s) keyed on their asset re-keyed on their source id", done.rowcount)


def downgrade() -> None:
    """No-op: the asset key the rows held named nothing the source id does not."""
