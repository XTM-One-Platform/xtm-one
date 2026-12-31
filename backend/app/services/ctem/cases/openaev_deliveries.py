# SPDX-License-Identifier: Apache-2.0

"""The OpenAEV events that change a case."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from app.integrations.providers.openaev import paths
from app.services.ctem.cases import case_routing, exposure_settle, source_events
from app.services.ctem.cases import openaev_events as ctem_openaev_events
from app.services.ctem.core import loop_stream
from app.services.ctem.scoping import openaev_injects

logger = logging.getLogger(__name__)


async def note_finding_state(event: str, finding_id: str, integration_id: str) -> None:
    """#6858: close or reopen the finding a verified delivery says changed, on what OpenAEV reads of it now.

    Never raises. One that cannot be read keeps its state: the hourly check (``exposure_finding_states``) reads it again.
    """

    from app.integrations.providers.openaev._common import parse_finding

    if not finding_id:
        return
    try:
        body = await ctem_openaev_events._read_object(integration_id, paths.finding(finding_id))
    except Exception:
        logger.warning("OpenAEV finding %s not read for its state", finding_id, exc_info=True)
        return
    if body is openaev_injects.GONE:
        if event == "finding_deleted":
            await source_events.end_at_source(
                ctem_openaev_events.PROVIDER, finding_id, state="deleted", integration_id=integration_id
            )
        return
    finding = parse_finding(body) if isinstance(body, dict) else None
    if finding is None or finding.id != finding_id:
        return
    if finding.closed:
        await source_events.end_at_source(ctem_openaev_events.PROVIDER, finding_id, integration_id=integration_id)
    elif finding.status == "OPEN":
        await source_events.reopen_at_source(ctem_openaev_events.PROVIDER, finding_id, integration_id=integration_id)


async def note_event(
    event: str, payload: Mapping[str, Any], *, verified: bool, integration_id: str | None = None
) -> int:
    """Move the cases an OpenAEV delivery is about; never raises. How many case events were raised.

    XTM One mode only, and only for a delivery verified against the
    integration's webhook secret (a forged delivery never moves a case).
    """
    from app.core.config import settings

    if not verified or settings.is_copilot_like or event not in ctem_openaev_events.CASE_EVENT_KEYS:
        return 0
    from app.core.database import async_session
    from app.services.platform_events import publish

    if integration_id and event in ("finding_updated", "finding_deleted"):
        await note_finding_state(event, ctem_openaev_events.delivered(payload).get("resource_id", ""), integration_id)
    # #6698: a held signal has no case, so a finished scan is noted on it apart from the cases below.
    await exposure_settle.note_finished_scan(event, payload, integration_id=integration_id)
    claims: list[str] = []
    all_raised = False
    try:
        now = datetime.now(UTC)
        demo_ids: set[str] = set()
        async with async_session() as db:
            pending = await ctem_openaev_events.route(
                db, event, payload, now=now, demo_ids=demo_ids, integration_id=integration_id, claims=claims
            )
            if not pending:
                return 0
            await db.commit()
        # The case page, the board and Act now re-read at once (live, no poll).
        await loop_stream.publish_case_updates(ctem_openaev_events.case_frames(pending, now, demo_ids))

        # Exactly one fleet hears each case event: its owner (#1390).
        await case_routing.stamp_owners(data for _name, data, _eid in pending)
        raised = 0
        for name, data, eid in pending:
            if await publish(name, data, event_id=eid):
                raised += 1
        all_raised = raised == len(pending)
        return raised
    except Exception:
        logger.warning("CTEM cases not moved by an OpenAEV %s delivery", event, exc_info=True)
        return 0
    finally:
        # #7536: a delivery cut or failed before its events were raised keeps no claim, so its retry
        # (or OpenAEV's next update) moves the case. Reached on a cancellation too.
        if not all_raised:
            for claim in claims:
                await ctem_openaev_events.release_occurrence(claim)
