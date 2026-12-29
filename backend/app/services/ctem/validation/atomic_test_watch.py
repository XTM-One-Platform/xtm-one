# SPDX-License-Identifier: Apache-2.0

"""The atomic tests a CTEM case waits on, read by the platform itself (#4879).

A one-off validation runs as an OpenAEV atomic test (#4628): the case records the
inject id as its validation ref, ``result: pending``, and the provisioned trigger
``atomic_test_finished`` is meant to move it when the inject closes. On ctem.one
(11 Dec 2026) the inject closed at 06:56Z and no delivery ever came: the case
woke only on ``ctem_case.stalled``, 45 minutes later.

This pass is the safety net: every :data:`CHECK_SECONDS` per ref, each open case
whose OpenAEV validation is still ``pending`` has its ref read at
``/api/atomic-testings/{id}`` through an enabled OpenAEV listener source. Once the
inject status is closed (``openaev_injects.CLOSED_INJECT_STATUSES``) with an
end date, the same delivery the trigger would have made goes through
``openaev_deliveries.note_event``: one ``source_event`` history entry, one
``ctem_case.validation_finished``, keyed by the run's end date (``occurrence``), so
the webhook arriving late, or this pass running twice, raises nothing more
(``ctem_openaev_events.first_move``). A ref that is not an atomic test (a
simulation, a scenario) answers not found and is left to its own event.

dev-docs/ctem-cases.md section 9bis.3 lists it with the other passes.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from sqlalchemy import select

logger = logging.getLogger(__name__)

#: Seconds between two reads of one ref (Redis slot per ref).
CHECK_SECONDS = 120
#: Most refs one pass reads.
MAX_REFS_PER_PASS = 50
#: The event the pass stands in for.
EVENT = "atomic_test_finished"
#: The validation result of a run not finished yet (``record_ctem_case_validation``).
PENDING = "pending"


def pending_refs(cases: list[Any]) -> list[str]:
    """The OpenAEV validation refs still ``pending`` on *cases*, once each, in case order. Pure."""
    seen: dict[str, None] = {}
    for case in cases:
        for validation in getattr(case, "validations", None) or []:
            if not isinstance(validation, dict):
                continue
            if str(validation.get("provider") or "").strip().casefold() != "openaev":
                continue
            if str(validation.get("result") or "").strip().casefold() != PENDING:
                continue
            ref = str(validation.get("ref") or "").strip()
            if ref and "/" not in ref and ":" not in ref:
                seen.setdefault(ref, None)
    return list(seen)


def delivery(inject_id: str, status: str, end: str) -> dict[str, Any]:
    """The normalized delivery the ``atomic_test_finished`` trigger would have made. Pure."""
    return {
        "_openaev_event": {
            "event_type": EVENT,
            "operation": "UPDATE",
            "resource_type": "INJECT",
            "resource_id": inject_id,
            "occurrence": end,
            "message": f"Atomic test {inject_id} ended {status} at {end} (read by XTM One, #4879)",
        }
    }


async def _due(ref: str) -> bool:
    """Take the read slot of *ref* for :data:`CHECK_SECONDS`; ``True`` when this pass reads it. Fails open."""
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        return bool(await client.set(f"ctem:atomic-test-watch:{ref}", "1", nx=True, ex=CHECK_SECONDS))
    except Exception:
        return True


async def _listener_integrations(db: Any) -> list[str]:
    """The integrations of the enabled OpenAEV listener sources, oldest first."""
    from app.models.ctem_signal_source import CtemSignalSource

    rows = (
        await db.execute(
            select(CtemSignalSource.integration_id)
            .where(
                CtemSignalSource.provider == "openaev",
                CtemSignalSource.kind == "listener",
                CtemSignalSource.enabled.is_(True),
            )
            .order_by(CtemSignalSource.created_at)
        )
    ).all()
    return [str(row[0]) for row in rows]


async def _waiting_cases(db: Any) -> list[Any]:
    from app.models.ctem_case import OPEN_STATES, CtemCase

    return list(
        (
            await db.execute(
                select(CtemCase)
                .where(CtemCase.state.in_(OPEN_STATES), CtemCase.demo.is_(False) | CtemCase.demo_live.is_(True))
                .order_by(CtemCase.updated_at.desc())
            )
        )
        .scalars()
        .all()
    )


async def check(deadline: float) -> dict[str, int]:
    """Read the pending atomic tests and move the cases of the finished ones; the counts. Stops at *deadline*."""
    from app.core.config import settings
    from app.core.database import async_session
    from app.services.ctem.cases import openaev_deliveries
    from app.services.ctem.cases import openaev_events as aev
    from app.services.ctem.scoping import openaev_injects

    counts = {"refs": 0, "read": 0, "finished": 0, "events": 0}
    if settings.is_copilot_like:
        return counts
    async with async_session() as db:
        integrations = await _listener_integrations(db)
        if not integrations:
            return counts
        refs = pending_refs(await _waiting_cases(db))
    counts["refs"] = len(refs)
    read = 0
    for ref in refs:
        if read >= MAX_REFS_PER_PASS or time.monotonic() >= deadline:
            break
        if not await _due(ref):
            continue
        read += 1
        for integration_id in integrations:
            body = await aev.read_atomic_test(integration_id, ref)
            if body is None or body is openaev_injects.GONE:
                continue
            status, end = openaev_injects.atomic_test_end(body)
            if status in openaev_injects.CLOSED_INJECT_STATUSES and end:
                counts["finished"] += 1
                counts["events"] += await openaev_deliveries.note_event(
                    EVENT, delivery(ref, status, end), verified=True, integration_id=integration_id
                )
            break
    counts["read"] = read
    return counts


__all__ = ["CHECK_SECONDS", "check", "delivery", "pending_refs"]
