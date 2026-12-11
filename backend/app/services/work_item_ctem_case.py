# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""The CTEM case a work item is about, derived by the platform (#2370).

A CTEM gate (review, validation, remediation, a fleet's launch, mobilize or
re-test step) is a work item keyed on its case: ``ctem:validation:<case id>``,
``ctem:f2:retest:<case id>``. The link from the decision back to the case was
left to the agent's ``ask.links`` and was in practice absent, so the person
decided without the case in front of them. The platform defines those keys
(``builtin_agents.CTEM_*_GATE_PREFIXES``, ``case-validation.ts``), so it derives
the case itself:

* :func:`case_id_of`: the case id of an item, from ``payload.case_id`` first,
  else from any ``ctem:`` correlation key whose last segment is a UUID, inside
  the gate catalog or not (``ctem:evidence:<case id>``, #2876), else from
  ``payload.ctem_case_id`` (#4950): the rule the
  case side already reads its decisions by (``ctem_gate_order.pending_decisions``,
  ``ctem_case_gate_records.other_key``). Pure.
* :func:`with_case_link`: the ask a decision card carries, with "Open the case"
  as its first link and any agent link to the same case dropped. Every card
  surface (Teams, Outlook, Slack, Google Chat, the email) reads ``ask.links``.
* :func:`readable_case`: ``{id, title, state, priority, severity, sla_due_at, sla_provisional, path}``
  for the item dialog when
  the reader sees the case under the case page's own rule, else ``None``: no
  link that answers 404.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from app.agents.builtin_agents import CTEM_F1_GATE_PREFIXES, CTEM_F2_GATE_PREFIXES

logger = logging.getLogger(__name__)

#: The work item key prefixes of the gate catalog: every gate key of the two seeded fleets
#: (``builtin_agents.CTEM_F1_GATE_PREFIXES`` / ``CTEM_F2_GATE_PREFIXES``, the single source)
#: and every other key of those fleets. Since #2876 any ``ctem:`` key ending in a case id names
#: its case (:data:`CTEM_KEY_PREFIX`); the catalog stays the documented set of gate keys.
CTEM_CASE_KEY_PREFIXES: tuple[str, ...] = tuple(
    dict.fromkeys((*CTEM_F1_GATE_PREFIXES, *CTEM_F2_GATE_PREFIXES, "ctem:f1:", "ctem:f2:"))
)

#: Every CTEM decision key starts with it: ``ctem:<what it decides>:<case id>``.
CTEM_KEY_PREFIX = "ctem:"

#: The payload field an agent's own card names its case by (``ctem_case_delete.CASE_LINK_FIELD``, #4950).
CASE_LINK_FIELD = "ctem_case_id"

#: The ``kind`` of the derived case link in ``ask.links``: its button is worded from the catalog.
CASE_LINK_KIND = "ctem_case"

#: How long the item read waits for the case visibility check before it leaves the link out.
READ_TIMEOUT_SECONDS = 3.0


def _uuid(value: object) -> uuid.UUID | None:
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value).strip())
    except (TypeError, ValueError, AttributeError):
        return None


def case_id_of(correlation_key: object, payload: object = None) -> uuid.UUID | None:
    """The CTEM case *correlation_key* / *payload* name, ``None`` for any other item.

    ``payload.case_id`` wins when it is a UUID; else a ``ctem:`` key with at
    least one segment between the prefix and a last ``:`` segment that is a UUID,
    whether or not it is a gate of :data:`CTEM_CASE_KEY_PREFIXES`
    (``ctem:evidence:<case id>``, #2876); else ``payload.ctem_case_id``, the case
    link of an agent's own card (the detection desk's gap card, #4950).
    ``ctem:f1:state``, a fleet's own state key, names none. Whether the case
    exists and the reader sees it is :func:`readable_case`'s check.
    """
    if isinstance(payload, dict):
        found = _uuid(payload.get("case_id")) if payload.get("case_id") else None
        if found is not None:
            return found
    from_key = _case_id_of_key(correlation_key)
    if from_key is not None:
        return from_key
    if isinstance(payload, dict) and payload.get(CASE_LINK_FIELD):
        return _uuid(payload.get(CASE_LINK_FIELD))
    return None


def _case_id_of_key(correlation_key: object) -> uuid.UUID | None:
    key = str(correlation_key or "").strip()
    if not key.startswith(CTEM_KEY_PREFIX):
        return None
    head, _, last = key.rpartition(":")
    if len(head) <= len(CTEM_KEY_PREFIX):
        return None
    return _uuid(last)


def case_path(case_id: uuid.UUID) -> str:
    """The case page in the app (``/ctem/cases/:id``)."""
    return f"/ctem/cases/{case_id}"


def names_case(url: object, case_id: uuid.UUID) -> bool:
    """*url* opens the page of *case_id* (``/ctem/cases/<id>`` or the ticketing ``/xtm-one/ctem/cases/<id>``)."""
    return f"/ctem/cases/{case_id}" in str(url or "")


def with_case_link(ask: dict[str, Any], correlation_key: object, payload: object, base_url: str) -> dict[str, Any]:
    """*ask* with "Open the case" as its first link when the item names a case; *ask* unchanged otherwise.

    An agent's link to the same case (any label) is dropped, so the card never
    shows the case twice; its other links keep their order.
    """
    case_id = case_id_of(correlation_key, payload)
    if case_id is None or not base_url:
        return ask
    others = [
        link
        for link in (ask.get("links") or [])
        if not (isinstance(link, dict) and names_case(link.get("url"), case_id))
    ]
    case_link = {"label": "Open the case", "url": f"{base_url.rstrip('/')}{case_path(case_id)}", "kind": CASE_LINK_KIND}
    return {**ask, "links": [case_link, *others]}


CaseReader = Callable[[uuid.UUID, Any], Awaitable[dict[str, Any] | None]]


async def _visible(case_id: uuid.UUID, user: Any) -> dict[str, Any] | None:
    """The case as the case page renders it for *user*, ``None`` when they see none of it."""
    from fastapi import HTTPException

    from app.api.v1.ctem_cases import demo_hidden_from, visible_case
    from app.core.database import async_session
    from app.services import ctem_cases_view as view_of
    from app.services.ctem_verticals import normalize_vertical

    vertical = normalize_vertical(getattr(user, "ctem_vertical", None))
    try:
        async with async_session() as db:
            shown = await visible_case(db, case_id, str(user.id), vertical, read_only=True)
    except (HTTPException, view_of.ViewRebuildingError):
        return None
    if shown is None or demo_hidden_from(shown[0][0], user):
        # A demo copy (#3475) is read by administrators alone, as on the case page.
        return None
    return shown[1]


async def readable_case(item: dict[str, Any], user: Any, read: CaseReader | None = None) -> dict[str, Any] | None:
    """``{id, title, state, priority, severity, sla_due_at, sla_provisional, path}`` of the case *item* names, else ``None``.

    Answered when *user* may read the case; priority, severity and SLA due date
    are the case page's own values (#2876), ``None`` when the case has none.
    ``sla_provisional`` is true while the case is unproven: its SLA is
    indicative, never a countdown (#4312).

    The case page's own rule decides (``ctem_cases.visible_case``): a reader who
    sees none of its issues gets no link. Outside XTM One mode, for an item that
    names no case, or when the check outlasts :data:`READ_TIMEOUT_SECONDS`, ``None``.
    """
    from app.core.config import settings

    if settings.is_copilot_like:
        return None
    case_id = case_id_of(item.get("correlation_key"), item.get("payload"))
    if case_id is None:
        return None
    try:
        rendered = await asyncio.wait_for((read or _visible)(case_id, user), READ_TIMEOUT_SECONDS)
    except TimeoutError:
        logger.info("work item %s: case %s visibility check timed out", item.get("id"), case_id)
        return None
    if not rendered:
        return None
    return {
        "id": str(case_id),
        "title": str(rendered.get("title") or ""),
        "state": rendered.get("state"),
        "priority": rendered.get("priority"),
        "severity": rendered.get("severity"),
        "sla_due_at": rendered.get("sla_due_at"),
        "sla_provisional": bool(rendered.get("sla_provisional")),
        "path": case_path(case_id),
    }
