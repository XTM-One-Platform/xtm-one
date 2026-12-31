# SPDX-License-Identifier: Apache-2.0

"""add the GitLab integrations read today to the signal sources (#7468)

GitLab becomes a source a person adds, as GitHub is. Its findings were read for every connected integration whose
intake is on, with no added source: once GitLab is in the catalog, adding one integration would stop the read of the
others. This writes, for each organization that already chose its sources, what is read today:

* one added source per GitLab integration, paused when its intake is off, so no read starts;
* the route of the GitLab findings to the code flaw path, for every added integration.

An organization that holds no source nor route is left to the first write of its sources
(``ctem/repairs/signal_routes_upgrade``), which now includes GitLab: a row here would make it skip the others.

Safety contract (backend/AGENTS.md > "Database migrations (safety)"):

* Idempotent - a row already there is kept as it is (``ON CONFLICT DO NOTHING``).
* Lock-safe - a few inserted rows, no DDL.
* Reversible - the downgrade removes the GitLab rows this wrote; the code before it read GitLab without them.

Revision ID: g7468gitlabsrc1
Revises: h7389policy1
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "g7468gitlabsrc1"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "h7389policy1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("organizations", "integrations", "exposure_intake", "ctem_added_sources", "ctem_signal_routes")

#: The organizations that chose their sources: the only ones with rows to complete.
_CHOSEN = "SELECT organization_id FROM ctem_added_sources UNION SELECT organization_id FROM ctem_signal_routes"

_ADD_SOURCES = f"""
INSERT INTO ctem_added_sources
    (id, organization_id, provider, integration_id, paused, origin, created_at, updated_at)
SELECT gen_random_uuid(), o.organization_id, 'gitlab', lower(i.id::text), COALESCE(NOT e.enabled, false),
       'migration', now(), now()
FROM ({_CHOSEN}) o
CROSS JOIN integrations i
LEFT JOIN exposure_intake e ON lower(e.integration_id::text) = lower(i.id::text)
WHERE i.provider = 'gitlab'
ON CONFLICT ON CONSTRAINT uq_ctem_added_sources_provider_integration DO NOTHING
"""  # noqa: S608 - constant SQL

_ADD_ROUTES = """
INSERT INTO ctem_signal_routes
    (id, organization_id, trigger_path, source_key, integration_id, origin, created_at)
SELECT gen_random_uuid(), s.organization_id, 'code_flaw', 'gitlab:sync', '', 'migration', now()
FROM (SELECT DISTINCT organization_id FROM ctem_added_sources WHERE provider = 'gitlab') s
ON CONFLICT ON CONSTRAINT uq_ctem_signal_routes_path_source_integration DO NOTHING
"""


def _ready(conn: sa.Connection) -> bool:
    """Whether every table is there (a fresh install builds them whole, with nothing to write)."""
    inspector = sa.inspect(conn)
    return all(inspector.has_table(name) for name in _TABLES)


def upgrade() -> None:
    if not _ready(op.get_bind()):
        return
    op.execute(_ADD_SOURCES)
    op.execute(_ADD_ROUTES)


def downgrade() -> None:
    if not _ready(op.get_bind()):
        return
    op.execute("DELETE FROM ctem_signal_routes WHERE source_key = 'gitlab:sync' AND origin = 'migration'")
    op.execute("DELETE FROM ctem_added_sources WHERE provider = 'gitlab' AND origin = 'migration'")
