# SPDX-License-Identifier: Apache-2.0

"""Whose OpenCTI account reads for a signal nobody recorded as themself (#7323).

A ``system`` signal is recorded by a listener or a pass, so the scope gate has no person to read OpenCTI as. The
identities the platform already tries for a read of its own are tried in order (``organization.pirs``): the run-as
user of the source that recorded the signal, the run-as users of the OpenCTI signal sources, the administrators, the
integration's owner. The owner of the OpenCRQ asset sync, who was the only one before, comes last. The first one
OpenCTI accepts reads; one it refuses is not a failure of OpenCTI. Such a signal is shown to administrators only,
so nothing read here reaches a person who could not see it.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.services.ctem.assets import cve_software
from app.services.integration_state import INTEGRATION_CONNECTED

logger = logging.getLogger(__name__)

PROVIDER = "opencti"


async def _source_run_as(db: AsyncSession, integration_id: str, kind: str) -> uuid.UUID | None:
    """The run-as user of the OpenCTI signal source *kind* of *integration_id*, else of another source of it."""
    from app.models.ctem_signal_source import CtemSignalSource as Source

    try:
        integration = uuid.UUID(integration_id)
    except ValueError:
        return None
    found: uuid.UUID | None = (
        await db.execute(
            select(Source.run_as_user_id)
            .where(
                Source.provider == PROVIDER,
                Source.integration_id == integration,
                Source.run_as_user_id.is_not(None),
            )
            .order_by(case((Source.kind == kind, 0), else_=1), Source.enabled.desc(), Source.created_at)
            .limit(1)
        )
    ).scalar_one_or_none()
    return found


async def company_integration(db: AsyncSession) -> Any:
    """The connected company-wide OpenCTI the platform's own reads go through, ``None`` when there is none."""
    from app.models.integration import Integration

    return (
        (
            await db.execute(
                select(Integration)
                .where(
                    Integration.provider == PROVIDER,
                    Integration.status == INTEGRATION_CONNECTED,
                    # access_restricted: bypass - picks whom to try; each identity's own access is checked.
                    Integration.is_company_managed.is_(True),
                )
                .order_by(case((Integration.auth_type == "platform_managed", 0), else_=1), Integration.created_at)
                .limit(1)
            )
        )
        .scalars()
        .first()
    )


async def _candidates(db: AsyncSession, integration_id: str, kind: str, last: uuid.UUID | None) -> list[uuid.UUID]:
    """The identities to try, in order, each once; only *last* when they cannot be read."""
    from app.services.organization.pirs import read_identities

    found: list[uuid.UUID] = []
    try:
        async with db.begin_nested():
            integration = await company_integration(db)
            if integration is not None:
                own = await _source_run_as(db, integration_id, kind) if integration_id else None
                found = [person.id for person in await read_identities(db, integration, own)]
    except Exception as exc:
        logger.warning("CTEM scope gate: OpenCTI identities not read: %s", format_exception_message(exc))
    return list(dict.fromkeys([*found, *([last] if last is not None else [])]))


async def system_reader(
    db: AsyncSession, *, integration_id: str, kind: str, last: uuid.UUID | None, release: bool = False
) -> uuid.UUID | None:
    """The first identity that can read OpenCTI, ``None`` when none can or OpenCTI is not connected.

    An identity whose access could not be read is kept in case no other has one: the read then says why.
    *release* as :func:`cve_software.opencti_access`.
    """
    unread: uuid.UUID | None = None
    for identity in await _candidates(db, integration_id, kind, last):
        try:
            if await cve_software.opencti_access(db, identity, release=release) is not None:
                return identity
        except Exception as exc:
            logger.info("CTEM scope gate: an OpenCTI access is unreadable: %s", format_exception_message(exc))
            unread = unread or identity
    return unread
