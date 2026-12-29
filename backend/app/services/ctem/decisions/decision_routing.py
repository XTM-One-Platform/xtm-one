# SPDX-License-Identifier: Apache-2.0

"""Who a decision card of a CTEM case goes to (#5151, Sam 12 Dec 2026).

Every decision card of a case goes to the case owner. The chain, first match wins:

1. the case owner is a team (``owner_group_id``, #5271: no person owner) whose group
   grants decide: every member of the group gets the card (``group:<id>``), the first
   answer decides for all;
2. the case owner is a person who may decide (``ctem.cases.decide``): that person;
3. the owning team does not grant decide: its members who hold decide (the team's
   only decider, or the group when several of its members decide);
4. else the **Decision fallback** of the Response tab (a user or a group holding
   decide; ``case_decision_fallback`` on the organization profile);
5. else the CTEM Operators (the groups granting decide, ``ctem_access.gate_recipient``).

From step 3 on the case is flagged "owner can't decide" (:attr:`DecisionRoute.owner_cannot_decide`).

An administrator's pin of the case owner (an ``owner`` event by a person) is kept
by every re-route: the routing never moves a pinned owner, it only routes its cards.
An owner change moves the pending cards of the case to the new recipient, damped:
a card that moved less than :data:`~app.services.ctem.cases.decision_route.DAMPING` ago stays where it is, so a flapping
owner never bounces a card between inboxes.

The pure functions decide; :func:`~app.services.ctem.cases.decision_route.route_decision` reads the facts and answers the
``recipient`` text ``create_work_item`` takes.

Every case gate follows the route (#6033), not only the remediation card the platform files: a
``needs_human`` item keyed by one of :data:`~app.services.ctem.cases.decision_route.CASE_GATE_PREFIXES` and a case id waits for the case's
route whatever recipient the agent named (:func:`gate_route`, read by ``create_work_item`` and
``update_work_item``); a person the agent named is kept on the card as context. An owner change
re-addresses every open case gate of the case, and a boot repair (``ctem_case_gate_route_repair``)
moves the gates filed before the fix.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Sequence
from typing import Any

from app.services.ctem.cases import decision_route

logger = logging.getLogger(__name__)

#: The capability that lets a person answer a case decision (role capability of #5157; today the ``decide`` right).
DECIDE_CAPABILITY = "ctem.cases.decide"
#: The case flag of a case whose owner cannot decide.
OWNER_CANNOT_DECIDE = "owner_cannot_decide"












def owner_pinned(events: Iterable[Any], *, system_actor: str = "system") -> bool:
    """Whether a person set the case owner (pure): an ``owner`` event by another actor than the system.

    A pinned owner survives every re-route: the sweep never rewrites it (``route_open_cases``), and its
    decision cards follow it.
    """
    for event in events:
        if getattr(event, "kind", None) == "owner" and str(getattr(event, "actor", "") or "") not in ("", system_actor):
            return True
    return False




def first_answer_closes(answers: Sequence[Any]) -> Any:
    """The answer that decides a card sent to a group (pure): the earliest by its ``at``; ``None`` without one."""
    dated = [a for a in answers if getattr(a, "at", None) is not None]
    return min(dated, key=lambda a: a.at) if dated else None












def gate_case_id(correlation_key: object) -> uuid.UUID | None:
    """The case id of a case gate key (one of :data:`~app.services.ctem.cases.decision_route.CASE_GATE_PREFIXES`, then a case id), else ``None`` (pure)."""
    key = str(correlation_key or "").strip()
    for prefix in decision_route.CASE_GATE_PREFIXES:
        if key.startswith(prefix):
            try:
                return uuid.UUID(key[len(prefix) :].strip())
            except ValueError:
                return None
    return None


def routed_note(route: decision_route.DecisionRoute, named: str | None = None) -> str:
    """The note of a case gate the route addressed (pure): who it waits for and why, and who the agent named."""
    line = f"Decision routed to the case owner: {route.recipient} ({route.via}, #5151)."
    if named and named.strip():
        line += f" Named by the agent: {named.strip()} (context only, #6033)."
    return line


async def gate_route(db: Any, correlation_key: object) -> decision_route.DecisionRoute | None:
    """The route a case gate keyed *correlation_key* waits for (#6033); ``None`` for any other key.

    ``None`` too when the case is not found or its route names nobody: the write keeps the recipient it
    resolved. A failed read is logged and answers ``None`` (in a savepoint, so the caller's transaction
    stays usable): routing never fails a gate.
    """
    case_id = gate_case_id(correlation_key)
    if case_id is None:
        return None
    try:
        from app.models.ctem_case import CtemCase

        async with db.begin_nested():
            case = await db.get(CtemCase, case_id)
    except Exception:
        logger.info("CTEM gate route: case %s unreadable", case_id, exc_info=True)
        return None
    if case is None:
        return None
    route = await decision_route.route_decision(db, case)
    return route if route.recipient else None










