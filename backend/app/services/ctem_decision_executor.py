# SPDX-License-Identifier: Apache-2.0

"""CTEM Cases: agent-based decisions of a coverage case flagged when OpenAEV does not use its agent (#4391).

An organisation that runs OpenAEV injects through another executor (an EDR executor such as
Microsoft Defender for Endpoint) deploys no OpenAEV simulation agent. Its ``blind_spot``
agent-heartbeat cases were filed with "reinstall the OpenAEV agent" options; a ruling given on
one card never reached the sibling cases.

The re-scope reads how OpenAEV reaches endpoints (``ctem_case_rescope.executor_mode``, from
``/api/executors``). When the agent is not in use, every open decision of a kept agent-gap case
is flagged here, the way a retarget flags a decision (#3484, #3882): a stamped note naming the
executor and the options to file instead, ``payload.agent_not_in_use`` set, and one loop run
requested for the case, which cancels the card and files it again with executor options. A
decision already flagged is never flagged twice, and a decision filed after the case's newest
refile request (:data:`REFILE_MARKER` in its ``loop_requested`` row) is the refiled card: it is
never flagged, so the daily pass writes nothing new once the loop refiled the case.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

logger = logging.getLogger(__name__)

#: The payload key set on a decision filed for the OpenAEV agent while OpenAEV uses another executor.
FLAG_KEY = "agent_not_in_use"
#: The executors OpenAEV uses, recorded beside the flag.
EXECUTORS_KEY = "executors_in_use"

NOTE = (
    "OpenAEV runs injects on endpoints through {executors}, not through its own agent: an option to install "
    "or reinstall the OpenAEV agent does not apply. Cancel this decision with a note naming its replacement and "
    "file it again with executor options: restore the EDR sensor of the device, confirm the device retired, "
    "or accept the gap (#4391)."
)
#: The end of the ``loop_requested`` reason the re-scope writes when it asks the loop to refile (#4391).
REFILE_MARKER = "to refile with executor options (#4391)"


def refile_reason(executors: str, count: int) -> str:
    """The ``loop_requested`` reason of a refile request; ends with :data:`REFILE_MARKER`."""
    return (
        f"OpenAEV runs endpoints through {executors}, not its agent: {count} agent-based decision(s) " + REFILE_MARKER
    )


def newest_refile_request(history: list[Any]) -> datetime | None:
    """When the newest refile request of a case history was written (:data:`REFILE_MARKER`), else None. Pure."""
    newest: datetime | None = None
    for event in history:
        at = getattr(event, "at", None)
        if getattr(event, "kind", None) != "loop_requested" or not isinstance(at, datetime):
            continue
        if REFILE_MARKER not in str(getattr(event, "reason", None) or ""):
            continue
        if newest is None or at > newest:
            newest = at
    return newest


async def _refiled_at(db: Any, case: Any) -> datetime | None:
    from app.services import ctem_cases_store as store

    try:
        history = (await store.events_of(db, [case.id])).get(case.id, [])
    except SQLAlchemyError:
        logger.warning("CTEM case %s: history unreadable; refile time unknown", case.id, exc_info=True)
        return None
    return newest_refile_request(history)


async def flag_agent_decisions(db: Any, case: Any, *, executors: tuple[str, ...], now: datetime) -> list[Any]:
    """Note and flag every open decision of *case* not yet flagged; answers the decisions flagged now.

    A decision created after the case's newest refile request is the card the loop filed again
    with executor options: it is skipped, so a kept case is not flagged and refiled every pass.
    """
    from app.services.ctem_decision_retarget import _case_id, open_decisions
    from app.services.work_item import stamped_note

    case_id = str(case.id)
    try:
        found = await open_decisions(db, case_id)
    except SQLAlchemyError:
        logger.warning("CTEM case %s: open decisions unreadable; none flagged for the executor", case_id, exc_info=True)
        return []
    refiled_at = await _refiled_at(db, case) if found else None
    names = ", ".join(executors) or "another executor"
    flagged: list[Any] = []
    for item in found:
        if str(_case_id(getattr(item, "correlation_key", None)) or "") != case_id:
            continue
        payload = dict(getattr(item, "payload", None) or {})
        if payload.get(FLAG_KEY):
            continue
        created = getattr(item, "created_at", None)
        if refiled_at is not None and isinstance(created, datetime) and created >= refiled_at:
            continue  # filed again by the loop after the refile request: never flagged again
        item.payload = {**payload, FLAG_KEY: True, EXECUTORS_KEY: list(executors)}
        note = stamped_note(NOTE.format(executors=names), now)
        item.description = f"{note}\n\n{item.description}" if item.description else note
        item.last_activity_at = now
        flagged.append(item)
    return flagged


__all__ = [
    "EXECUTORS_KEY",
    "FLAG_KEY",
    "NOTE",
    "REFILE_MARKER",
    "flag_agent_decisions",
    "newest_refile_request",
    "refile_reason",
]
