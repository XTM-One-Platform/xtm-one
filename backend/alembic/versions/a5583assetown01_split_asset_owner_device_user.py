"""split the retired asset ``owner`` text into the asset owner and the device user; clear the echo suggestions

#5583: the inventory held one ``owner`` text per asset record, mixing the person
accountable for the asset, the device user an endpoint manager or an EDR reports
(Intune's primary user, the account Defender saw logged on) and what OpenCRQ or
OpenAEV answered back after XTM One pushed that text to them. The CTEM owner
(``organization_asset_owners``, a platform user or team) is what routes a case;
the text never did, but it filled "Suggested owners to map" with device users.

This migration, data only:

* every asset record's ``fields.owner`` moves to ``fields.device_user`` for an
  endpoint source (intune, tanium, defender, crowdstrike, sentinelone) and to
  ``fields.asset_owner`` for any other; a value already there is kept;
* every merged asset's ``fields.owner`` (the merged field object) moves to
  ``fields.asset_owner`` or ``fields.device_user`` by the source that won it,
  and an ``owner`` field rule in the identity settings (precedence, local
  fields) is renamed ``asset_owner``; the next sync or rebuild recomputes both
  with the precedence of #5583;
* every unresolved CTEM owner suggestion from OpenCRQ or OpenAEV (``origin``
  suggestion, no user, no group) is deleted: a name those platforms answer that
  resolves to nobody is never one to map, and was most often a device user
  XTM One had pushed. A resolved suggestion and every owner a person set stay.

The record column ``owner`` keeps its name (the ORM reads it as
``asset_owner``), so the previous release still runs against it.

Idempotent: a field already moved, or a suggestion already gone, is left as it is.

Downgrade: the moved text is copied back to ``fields.owner`` (asset owner first,
device user else) so the previous release shows it; the deleted echo suggestions
are not restored (the previous release suggests them again from its next sync).

Revision ID: a5583assetown01
Revises: s5257quota1
"""

import logging
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a5583assetown01"
down_revision: str | None = "s5257quota1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

# The SQL lists below are profile.DEVICE_USER_SOURCES and asset_owners.ECHO_SOURCES as of #5583, frozen here.


def upgrade() -> None:
    bind = op.get_bind()
    # Records: owner -> device_user for an endpoint source, asset_owner for any other (a value already set kept).
    moved_device = bind.execute(
        sa.text(
            """
            UPDATE organization_asset_records
               SET fields = (fields - 'owner')
                   || CASE WHEN coalesce(fields->>'device_user', '') = ''
                           THEN jsonb_build_object('device_user', fields->'owner') ELSE '{}'::jsonb END,
                   owner = ''
             WHERE fields ? 'owner' AND lower(source) IN ('intune', 'tanium', 'defender', 'crowdstrike', 'sentinelone')
            """
        )
    ).rowcount
    moved_owner = bind.execute(
        sa.text(
            """
            UPDATE organization_asset_records
               SET fields = (fields - 'owner')
                   || CASE WHEN coalesce(fields->>'asset_owner', '') = ''
                           THEN jsonb_build_object('asset_owner', fields->'owner') ELSE '{}'::jsonb END,
                   owner = coalesce(nullif(fields->>'asset_owner', ''), fields->>'owner', '')
             WHERE fields ? 'owner' AND lower(source) NOT IN ('intune', 'tanium', 'defender', 'crowdstrike', 'sentinelone')
            """
        )
    ).rowcount
    # The column of a record that never had the field reads its asset owner alone.
    bind.execute(
        sa.text(
            """
            UPDATE organization_asset_records SET owner = ''
             WHERE owner <> '' AND lower(source) IN ('intune', 'tanium', 'defender', 'crowdstrike', 'sentinelone')
            """
        )
    )
    # Merged assets: the field object follows the source that won it.
    assets = bind.execute(
        sa.text(
            """
            UPDATE organization_assets
               SET fields = (fields - 'owner')
                   || jsonb_build_object(
                        CASE WHEN lower(coalesce(fields->'owner'->>'source', '')) IN ('intune', 'tanium', 'defender', 'crowdstrike', 'sentinelone')
                             THEN 'device_user' ELSE 'asset_owner' END,
                        fields->'owner')
             WHERE fields ? 'owner'
            """
        )
    ).rowcount
    # Echo suggestions: an unresolved CTEM owner suggestion from OpenCRQ or OpenAEV is no name to map.
    echoes = bind.execute(
        sa.text(
            """
            DELETE FROM organization_asset_owners
             WHERE origin = 'suggestion' AND owner_user_id IS NULL AND owner_group_id IS NULL
               AND lower(suggested_by) IN ('opencrq', 'openaev')
            """
        )
    ).rowcount
    logger.info(
        "#5583: %s endpoint record owners moved to device_user, %s record owners to asset_owner, "
        "%s merged assets moved, %s OpenCRQ/OpenAEV echo suggestions deleted",
        moved_device,
        moved_owner,
        assets,
        echoes,
    )


def downgrade() -> None:
    bind = op.get_bind()
    bind.execute(
        sa.text(
            """
            UPDATE organization_asset_records
               SET fields = fields || jsonb_build_object(
                     'owner', coalesce(nullif(fields->>'asset_owner', ''), fields->>'device_user', ''))
             WHERE NOT fields ? 'owner' AND (fields ? 'asset_owner' OR fields ? 'device_user')
            """
        )
    )
    bind.execute(
        sa.text(
            """
            UPDATE organization_assets
               SET fields = fields || jsonb_build_object('owner', coalesce(fields->'asset_owner', fields->'device_user'))
             WHERE NOT fields ? 'owner' AND (fields ? 'asset_owner' OR fields ? 'device_user')
            """
        )
    )
