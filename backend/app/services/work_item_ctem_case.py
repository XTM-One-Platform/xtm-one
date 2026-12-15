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
* :func:`case_ids_of` / :func:`readable_cases` (#5627): every case an item
  serves (a PIR desk draft can hold content of several), each read as above;
  a read that times out, meets a rebuilding view or an HTTP error answers a
  ``pending`` lead instead of nothing, and every drop is logged as a warning.
* :func:`draft_link` / :func:`no_case_block` (#5627): a PIR desk draft card
  always carries "Open the draft", derived from its key at read time, and a
  draft card that serves no case says so with its PIR.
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

#: The payload field a card serving several cases names them by (#5627), read before ``ctem_case_id``.
CASE_LINKS_FIELD = "ctem_case_ids"

#: The payload field a PIR desk card names its PIR by (#5627): the "No CTEM case" line links it.
PIR_FIELD = "pir_id"

#: The ``kind`` of the derived draft link in ``ask.links`` (#5627).
DRAFT_LINK_KIND = "opencti_draft"

#: The PIR desk's draft approval keys (``opencti_pir_desk.DRAFT_APPROVAL_PREFIX``): ``<prefix><draft id>``.
PIR_DESK_DRAFT_PREFIX = "opencti:pir-desk:approval:draft:"

#: Cases one item names at most: a card is a decision, never a case list.
MAX_CASES = 10

#: How long the item read waits for the case visibility check before it answers a pending lead.
READ_TIMEOUT_SECONDS = 3.0


class CasePendingError(Exception):
    """The case could not be read now (view rebuilding, busy, HTTP error): its lead shows pending (#5627)."""


def _uuid(value: object) -> uuid.UUID | None:
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value).strip())
    except (TypeError, ValueError, AttributeError):
        return None


def case_id_of(correlation_key: object, payload: object = None) -> uuid.UUID | None:
    """The CTEM case *correlation_key* / *payload* name first, ``None`` for any other item.

    The first of :func:`case_ids_of`. ``ctem:f1:state``, a fleet's own state key,
    names none. Whether the case exists and the reader sees it is
    :func:`readable_case`'s check.
    """
    found = case_ids_of(correlation_key, payload)
    return found[0] if found else None


def payload_case_ids(payload: object) -> list[uuid.UUID]:
    """The cases an agent's card names in its payload, in order, deduplicated (#4950, #5627). Pure.

    ``ctem_case_ids`` (a list: a draft serving several cases) first, then
    ``ctem_case_id``, the explicit case link of an agent's own card. A value
    that is not a UUID is skipped.
    """
    if not isinstance(payload, dict):
        return []
    raw: list[object] = []
    many = payload.get(CASE_LINKS_FIELD)
    if isinstance(many, list | tuple):
        raw.extend(many)
    if payload.get(CASE_LINK_FIELD):
        raw.append(payload.get(CASE_LINK_FIELD))
    out: list[uuid.UUID] = []
    for value in raw:
        found = _uuid(value) if value else None
        if found is not None and found not in out:
            out.append(found)
    return out[:MAX_CASES]


def case_ids_of(correlation_key: object, payload: object = None) -> list[uuid.UUID]:
    """Every CTEM case *correlation_key* / *payload* name, in order, deduplicated; ``[]`` for any other item.

    The explicit case links of the payload first (:func:`payload_case_ids`:
    ``ctem_case_ids``, then ``ctem_case_id``; #5627: they won over
    ``payload.case_id`` nowhere before, so a card naming both led to the wrong
    case); then ``payload.case_id`` when it is a UUID (#5680: on a PIR desk draft
    card naming no explicit link it is the OpenCTI standing case, never a CTEM
    case, so it is not read: :func:`no_case_block` then says "No CTEM case");
    then a ``ctem:`` key with at least one segment between the prefix and a last
    ``:`` segment that is a UUID, inside the gate catalog or not
    (``ctem:evidence:<case id>``, #2876).
    """
    out = payload_case_ids(payload)
    opencti_case_only = not out and draft_id_of(correlation_key) is not None
    if isinstance(payload, dict) and payload.get("case_id") and not opencti_case_only:
        found = _uuid(payload.get("case_id"))
        if found is not None and found not in out:
            out.append(found)
    from_key = _case_id_of_key(correlation_key)
    if from_key is not None and from_key not in out:
        out.append(from_key)
    return out[:MAX_CASES]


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
    """*ask* with "Open the case" first, once per case the item names (#5627); *ask* unchanged otherwise.

    An agent's link to one of those cases (any label) is dropped, so the card
    never shows a case twice; its other links keep their order.
    """
    case_ids = case_ids_of(correlation_key, payload)
    if not case_ids or not base_url:
        return ask
    others = [
        link
        for link in (ask.get("links") or [])
        if not (isinstance(link, dict) and any(names_case(link.get("url"), c) for c in case_ids))
    ]
    base = base_url.rstrip("/")
    case_links = [{"label": "Open the case", "url": f"{base}{case_path(c)}", "kind": CASE_LINK_KIND} for c in case_ids]
    return {**ask, "links": [*case_links, *others]}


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
    except view_of.ViewRebuildingError as exc:
        # #5627: the view rebuilds after a drain; the case is there, its lead shows pending.
        raise CasePendingError("case view rebuilding") from exc
    except HTTPException as exc:
        if exc.status_code in (403, 404):
            return None
        raise CasePendingError(f"case read answered HTTP {exc.status_code}") from exc
    if shown is None or demo_hidden_from(shown[0][0], user):
        # A demo copy (#3475) is read by administrators alone, as on the case page.
        return None
    return shown[1]


def _pending_lead(case_id: uuid.UUID) -> dict[str, Any]:
    """The lead of a case that could not be read now (#5627): a plain link, retried on reload."""
    return {
        "id": str(case_id),
        "title": "",
        "state": None,
        "priority": None,
        "severity": None,
        "sla_due_at": None,
        "sla_provisional": False,
        "path": case_path(case_id),
        "pending": True,
    }


async def _read_one(item: dict[str, Any], case_id: uuid.UUID, user: Any, read: CaseReader) -> dict[str, Any] | None:
    """The lead of *case_id* for *user*: rendered, pending when unreadable now, ``None`` when hidden."""
    try:
        rendered = await asyncio.wait_for(read(case_id, user), READ_TIMEOUT_SECONDS)
    except TimeoutError:
        logger.warning("work item %s: case %s visibility check timed out, lead shown pending", item.get("id"), case_id)
        return _pending_lead(case_id)
    except CasePendingError as exc:
        logger.warning("work item %s: case %s unreadable now (%s), lead shown pending", item.get("id"), case_id, exc)
        return _pending_lead(case_id)
    if not rendered:
        logger.warning("work item %s: case %s not shown: the reader does not see it", item.get("id"), case_id)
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
        "pending": False,
    }


async def readable_cases(item: dict[str, Any], user: Any, read: CaseReader | None = None) -> list[dict[str, Any]]:
    """The lead of every case *item* names (:func:`case_ids_of`), in order (#5627).

    Each lead is ``{id, title, state, priority, severity, sla_due_at,
    sla_provisional, path, pending}``; priority, severity and SLA due date are
    the case page's own values (#2876), ``sla_provisional`` true while the case
    is unproven (#4312). The case page's own rule decides
    (``ctem_cases.visible_case``): a case the reader does not see is left out
    (no link that answers 404). A case that cannot be read now (past
    :data:`READ_TIMEOUT_SECONDS`, a rebuilding view, an HTTP error other than
    403 or 404) keeps its lead, ``pending`` true, never dropped silently.
    Outside XTM One mode, or for an item that names no case, ``[]``.
    """
    from app.core.config import settings

    if settings.is_copilot_like:
        return []
    ids = case_ids_of(item.get("correlation_key"), item.get("payload"))
    if not ids:
        return []
    reader = read or _visible
    found = await asyncio.gather(*(_read_one(item, case_id, user, reader) for case_id in ids))
    return [lead for lead in found if lead is not None]


async def readable_case(item: dict[str, Any], user: Any, read: CaseReader | None = None) -> dict[str, Any] | None:
    """The first lead of :func:`readable_cases`, ``None`` when there is none (#2370)."""
    leads = await readable_cases(item, user, read)
    return leads[0] if leads else None


def draft_id_of(correlation_key: object) -> str | None:
    """The OpenCTI draft id of a PIR desk draft approval key, else ``None`` (#5627). Pure."""
    key = str(correlation_key or "").strip()
    if not key.startswith(PIR_DESK_DRAFT_PREFIX):
        return None
    draft = key[len(PIR_DESK_DRAFT_PREFIX) :].strip()
    return draft if draft and "/" not in draft and not any(ch.isspace() for ch in draft) else None


def draft_url(opencti_url: str, draft_id: str) -> str:
    """The draft's page in OpenCTI (the integration's own deep link, ``knowledge.py``)."""
    return f"{opencti_url.rstrip('/')}/dashboard/data/import/draft/{draft_id}"


def with_draft_link(
    ask: dict[str, Any] | None, correlation_key: object, opencti_url: str | None
) -> dict[str, Any] | None:
    """*ask* with "Open the draft" in its links for a PIR desk draft card, *ask* unchanged otherwise (#5627).

    Served at read time, so a card filed before the fix carries it too. A link
    the agent wrote to the same draft is kept as the draft link (no second
    button); the derived one goes right after the case links.
    """
    draft = draft_id_of(correlation_key)
    if not isinstance(ask, dict) or draft is None or not opencti_url:
        return ask
    links = [link for link in (ask.get("links") or []) if isinstance(link, dict)]
    if any(f"/import/draft/{draft}" in str(link.get("url") or "") for link in links):
        return ask
    derived = {"label": "Open the draft", "url": draft_url(opencti_url, draft), "kind": DRAFT_LINK_KIND}
    cases = [link for link in links if link.get("kind") == CASE_LINK_KIND]
    others = [link for link in links if link.get("kind") != CASE_LINK_KIND]
    return {**ask, "links": [*cases, derived, *others]}


def no_case_block(item: dict[str, Any], leads: list[dict[str, Any]], opencti_url: str | None) -> dict[str, Any] | None:
    """``{pir_id, pir_url}`` for a PIR desk draft card that names no CTEM case, else ``None`` (#5627).

    The card then says "No CTEM case" with its PIR instead of an empty lead. A
    card that names a case the reader does not see is not a card with no case.
    """
    if leads or draft_id_of(item.get("correlation_key")) is None:
        return None
    if case_ids_of(item.get("correlation_key"), item.get("payload")):
        return None
    raw = item.get("payload")
    payload: dict[str, Any] = raw if isinstance(raw, dict) else {}
    pir = str(payload.get(PIR_FIELD) or "").strip()
    pir_url = f"{opencti_url.rstrip('/')}/dashboard/pirs/{pir}" if pir and opencti_url and "/" not in pir else None
    return {"pir_id": pir or None, "pir_url": pir_url}


async def opencti_public_url(user_id: str) -> str | None:
    """The web UI URL of the OpenCTI *user_id* reaches (its own, else the company's), ``None`` when none (#5627).

    Read through ``get_integration_public_url`` (secret-free, scheme-checked),
    on the platform's registered URL when XTM One reaches it internally. Never raises.
    """
    from sqlalchemy import select

    from app.api.v1.helpers import integration_visible_filter
    from app.core.database import async_session
    from app.core.platform_identity import platforms_reached_internally
    from app.models.integration import Integration
    from app.services.integration_tools import get_integration_public_url

    try:
        owner = uuid.UUID(str(user_id))
        async with async_session() as db:
            rows = (
                (
                    await db.execute(
                        select(Integration).where(
                            Integration.provider == "opencti",
                            # The OpenCTI integrations the reader sees (own, shared, company-managed it may use).
                            await integration_visible_filter(db, owner),
                        )
                    )
                )
                .scalars()
                .all()
            )
            rows = sorted(rows, key=lambda r: (r.user_id != owner, str(r.id)))
            platforms = await platforms_reached_internally(db, [r.id for r in rows])
        for row in rows:
            url = get_integration_public_url(row, platforms.get(str(row.id)))
            if url:
                return url
    except Exception as exc:  # a link never fails the item read
        logger.warning("work item draft link: OpenCTI URL unreadable: %s", exc)
    return None
