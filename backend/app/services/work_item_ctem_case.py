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
* :func:`derived_cases` (#5680): a PIR desk draft card that names no CTEM case
  in its payload serves, at read time, the open case of its ``ctem_signal_id``
  and every open case keyed on a threat it names (``payload.threat_ids``, else
  the OpenCTI ids of its payload, ask and text), with no agent write; with
  none, the reason the platform knows. :func:`without_concluded_scoping_wait`
  drops a "wait for scoping" option once every case served has its verdict.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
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

#: #5680: the platform-owned list of the OpenCTI threat ids a PIR desk card is about, read before its text.
THREAT_IDS_FIELD = "threat_ids"

#: #5680: the payload field a PIR desk hunt card names its ``pir-desk:hunt:`` signal by.
SIGNAL_FIELD = "ctem_signal_id"

#: #5680: the payload fields that name objects other than a threat (never read as a threat id).
_NOT_THREAT_FIELDS: tuple[str, ...] = ("case_id", "standing_case_id", PIR_FIELD, SIGNAL_FIELD, "draft_id")

#: #5680: most threat ids one card is resolved through (``pir_desk_case_fold.ENTITY_CAP``).
THREAT_CAP = 20

#: An OpenCTI internal id (a UUID) in a card's payload, ask or text (``pir_desk_case_fold._OPENCTI_ID``).
_OPENCTI_ID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)

#: #5680: a case key naming a threat by its OpenCTI id (``<kind>:threat/opencti:<id>``, #4953).
_THREAT_KEY = re.compile(r"threat/opencti:([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$", re.I)

#: #5680: why a PIR desk draft card serves no CTEM case, strongest first (``ctem_no_case.reason``).
REASON_SCOPING_PENDING = "scoping_pending"
REASON_BELOW_BAR = "below_relevance_bar"
REASON_CASE_CLOSED = "case_closed"
REASON_NO_CASE_YET = "no_case_yet"
REASON_NO_THREAT = "no_threat_named"
_REASON_ORDER: tuple[str, ...] = (REASON_SCOPING_PENDING, REASON_BELOW_BAR, REASON_CASE_CLOSED, REASON_NO_CASE_YET)

#: #5680: the signal states a reason reads: parked for scoping, or under the relevance bar.
_SCOPING_STATES = frozenset({"new", "to_validate"})
_BELOW_BAR_STATES = frozenset({"watchlist"})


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
    # #5740: the cases a rule's production change serves (``payload.changes[].case_id``, #5530) and an execution
    # fault hits (``payload.case_ids``, #5558): the case page lists these cards, so each links back to its case.
    for found in _served_case_ids(payload):
        if found not in out:
            out.append(found)
    return out[:MAX_CASES]


def _served_case_ids(payload: object) -> list[uuid.UUID]:
    """``payload.case_ids`` then each ``payload.changes[].case_id`` that is a UUID, in order (#5740). Pure."""
    if not isinstance(payload, dict):
        return []
    raw: list[object] = []
    listed = payload.get("case_ids")
    if isinstance(listed, list | tuple):
        raw.extend(listed)
    changes = payload.get("changes")
    for change in changes if isinstance(changes, list | tuple) else []:
        if isinstance(change, dict):
            raw.append(change.get("case_id"))
    return [found for value in raw if value and (found := _uuid(value)) is not None]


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
        # #5680: the case's newest scoping verdict, so a "wait for scoping" option is dropped once it is recorded.
        "scoping_verdict": (rendered.get("scoping") or {}).get("verdict")
        if isinstance(rendered.get("scoping"), dict)
        else None,
    }


async def readable_cases(
    item: dict[str, Any],
    user: Any,
    read: CaseReader | None = None,
    derived: list[uuid.UUID] | None = None,
) -> list[dict[str, Any]]:
    """The lead of every case *item* names (:func:`case_ids_of`), in order (#5627).

    Each lead is ``{id, title, state, priority, severity, sla_due_at,
    sla_provisional, path, pending}``; priority, severity and SLA due date are
    the case page's own values (#2876), ``sla_provisional`` true while the case
    is unproven (#4312). The case page's own rule decides
    (``ctem_cases.visible_case``): a case the reader does not see is left out
    (no link that answers 404). A case that cannot be read now (past
    :data:`READ_TIMEOUT_SECONDS`, a rebuilding view, an HTTP error other than
    403 or 404) keeps its lead, ``pending`` true, never dropped silently.
    Outside XTM One mode, or for an item that names no case, ``[]``. *derived*
    (#5680, :func:`derived_cases`) are the cases a PIR desk draft card serves
    without naming them, read after the ones it names.
    """
    from app.core.config import settings

    if settings.is_copilot_like:
        return []
    ids = case_ids_of(item.get("correlation_key"), item.get("payload"))
    ids = [*ids, *(c for c in derived or [] if c not in ids)][:MAX_CASES]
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


def no_case_block(
    item: dict[str, Any],
    leads: list[dict[str, Any]],
    opencti_url: str | None,
    derived: Derived | None = None,
) -> dict[str, Any] | None:
    """``{pir_id, pir_url}`` for a PIR desk draft card that names no CTEM case, else ``None`` (#5627).

    The card then says "No CTEM case" with its PIR instead of an empty lead. A
    card that names a case the reader does not see is not a card with no case.
    #5680: a card that serves a case it does not name (*derived*) is not one
    either; with *derived* the block adds ``reason`` (``scoping_pending``,
    ``below_relevance_bar``, ``case_closed``, ``no_case_yet``, ``no_threat_named``)
    and ``resolution`` (the resolution of a closed case), when the platform knows.
    """
    if leads or draft_id_of(item.get("correlation_key")) is None:
        return None
    if case_ids_of(item.get("correlation_key"), item.get("payload")):
        return None
    if derived is not None and derived.case_ids:
        return None
    raw = item.get("payload")
    payload: dict[str, Any] = raw if isinstance(raw, dict) else {}
    pir = str(payload.get(PIR_FIELD) or "").strip()
    pir_url = f"{opencti_url.rstrip('/')}/dashboard/pirs/{pir}" if pir and opencti_url and "/" not in pir else None
    block: dict[str, Any] = {"pir_id": pir or None, "pir_url": pir_url}
    if derived is not None and derived.reason:
        block["reason"] = derived.reason
        if derived.resolution:
            block["resolution"] = derived.resolution
    return block


# -- #5680: the cases a PIR desk draft card serves without naming them ------------------------------


@dataclass(frozen=True)
class Derived:
    """What the platform reads for a PIR desk draft card with no explicit CTEM link (#5680).

    ``case_ids``: the open cases it serves (its signal's, then each named threat's, in the
    order named); ``reason``: why it serves none, when the platform knows; ``resolution``:
    the resolution of a closed case of a named threat.
    """

    case_ids: list[uuid.UUID] = field(default_factory=list)
    reason: str | None = None
    resolution: str | None = None


def _texts(item: dict[str, Any]) -> Iterable[str]:
    raw = item.get("payload")
    if isinstance(raw, dict):
        rest = {k: v for k, v in raw.items() if k not in (*_NOT_THREAT_FIELDS, CASE_LINK_FIELD, CASE_LINKS_FIELD)}
        if rest:
            yield json.dumps(rest, default=str)
    if item.get("ask"):
        yield json.dumps(item.get("ask"), default=str)
    for name in ("title", "description", "blocked_reason"):
        if item.get(name):
            yield str(item.get(name))


def card_threat_ids(item: dict[str, Any]) -> list[str]:
    """The OpenCTI ids a PIR desk draft card is about, first named first, lower-case (#5680). Pure.

    ``payload.threat_ids`` when the platform stamped it; else every OpenCTI id its payload
    (the standing case, PIR, signal and case links left out), ask and text name, the draft
    and the item itself left out (``pir_desk_case_fold.ids_in_card``). An id that is no
    threat matches no threat case key, so it is harmless. At most :data:`THREAT_CAP`.
    """
    payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
    stamped = payload.get(THREAT_IDS_FIELD) if isinstance(payload, dict) else None
    if isinstance(stamped, list | tuple):
        out = [str(v).strip().lower() for v in stamped if _OPENCTI_ID.fullmatch(str(v).strip())]
        return list(dict.fromkeys(out))[:THREAT_CAP]
    skip = {str(draft_id_of(item.get("correlation_key")) or "").lower(), str(item.get("id") or "").lower()}
    if isinstance(payload, dict):
        skip |= {str(payload.get(k) or "").strip().lower() for k in _NOT_THREAT_FIELDS}
        skip |= {str(c) for c in payload_case_ids(payload)}
    found: list[str] = []
    for chunk in _texts(item):
        for match in _OPENCTI_ID.findall(chunk):
            value = match.lower()
            if value not in skip and value not in found:
                found.append(value)
                if len(found) >= THREAT_CAP:
                    return found
    return found


def threat_of_key(key: object) -> str | None:
    """The OpenCTI id of a case key ``<kind>:threat/opencti:<id>``, lower-case, else ``None`` (#5680). Pure."""
    found = _THREAT_KEY.search(str(key or "").strip())
    return found.group(1).lower() if found else None


def derive_from(
    threat_ids: list[str],
    signal_case: Any | None,
    cases: Iterable[Any],
    signals: Iterable[Any],
) -> Derived:
    """The cases and the reason of a card, from what was read (#5680). Pure.

    *signal_case*: the case of the card's own signal; *cases*: the cases keyed on one of
    *threat_ids*; *signals*: the threat signals of those ids and the card's own. Only an
    open case is served: the signal's first, then each threat's in the order named (the
    oldest case first for one threat), capped at :data:`MAX_CASES`. With none, the reason
    strongest first: a signal parked for scoping, under the relevance bar, a closed case,
    a threat with no case yet; ``no_threat_named`` when the card names no threat and no signal.
    """
    from app.models.ctem_case import OPEN_STATES

    order = {oid: i for i, oid in enumerate(threat_ids)}
    served: list[uuid.UUID] = []
    if signal_case is not None and getattr(signal_case, "state", None) in OPEN_STATES:
        served.append(signal_case.id)
    ranked: list[tuple[int, Any]] = []
    closed: list[Any] = []
    for case in cases:
        ranks = [order[t] for t in (threat_of_key(k) for k in case.keys or []) if t in order]
        if not ranks:
            continue
        if getattr(case, "state", None) in OPEN_STATES:
            ranked.append((min(ranks), case))
        else:
            closed.append(case)
    for _rank, case in sorted(ranked, key=lambda pair: pair[0]):
        if case.id not in served:
            served.append(case.id)
    if served:
        return Derived(case_ids=served[:MAX_CASES])
    signal_list = list(signals)
    if not threat_ids and not signal_list and signal_case is None:
        return Derived(reason=REASON_NO_THREAT)
    states = {str(getattr(s, "state", "") or "") for s in signal_list}
    if states & _SCOPING_STATES:
        return Derived(reason=REASON_SCOPING_PENDING)
    if states & _BELOW_BAR_STATES:
        return Derived(reason=REASON_BELOW_BAR)
    if closed or signal_case is not None:
        last = closed[-1] if closed else signal_case
        return Derived(reason=REASON_CASE_CLOSED, resolution=getattr(last, "resolution_kind", None))
    return Derived(reason=REASON_NO_CASE_YET)


def _derivable(item: dict[str, Any]) -> bool:
    """A PIR desk draft card with no explicit CTEM link in its payload (#5680). Pure."""
    return draft_id_of(item.get("correlation_key")) is not None and not payload_case_ids(item.get("payload"))


class DerivedBatch:
    """The derived cases of a page of cards, read once in one session at the first ask (#5694).

    Passed as ``db`` to :func:`derived_cases`: the first card asked loads every derivable card
    of the page with a bounded number of queries (:func:`_derive_many`), whatever their
    number; the next cards are answered from memory. Nothing is read when no card is asked.
    An unreadable store answers ``None`` for every card, as :func:`derived_cases` does.
    """

    def __init__(self, items: Iterable[dict[str, Any]]) -> None:
        self._items = [item for item in items if _derivable(item)]
        self._found: dict[int, Derived] | None = None
        self._lock = asyncio.Lock()

    async def derived(self, item: dict[str, Any]) -> Derived | None:
        async with self._lock:
            if self._found is None:
                self._found = await self._load()
        found = self._found.get(id(item))
        if found is None and not any(item is known for known in self._items):
            return await derived_cases(item)
        return found

    async def _load(self) -> dict[int, Derived]:
        if not self._items:
            return {}
        from app.core.database import async_session

        try:
            async with async_session() as session:
                derived = await _derive_many(self._items, session)
        except Exception:
            logger.warning("%d PIR desk cards: derived CTEM cases unreadable", len(self._items), exc_info=True)
            return {}
        return {id(item): found for item, found in zip(self._items, derived, strict=True)}


async def derived_cases(item: dict[str, Any], db: Any | None = None) -> Derived | None:
    """What a PIR desk draft card with no explicit CTEM link serves (#5680), ``None`` for any other item.

    Read at every item read, nothing written: the open case of its ``ctem_signal_id``, then
    the open cases keyed ``<kind>:threat/opencti:<id>`` on the threats it names
    (:func:`card_threat_ids`), so the card's lead, "No CTEM case" and the cases' pending
    decisions follow the threats without an agent write or the hourly fold. Never raises:
    an unreadable store answers ``None`` (the card keeps what its payload names). *db* may be
    a :class:`DerivedBatch` of the page the card belongs to (#5694).
    """
    if not _derivable(item):
        return None
    if isinstance(db, DerivedBatch):
        return await db.derived(item)
    try:
        if db is None:
            from app.core.database import async_session

            async with async_session() as session:
                return await _derive(item, session)
        return await _derive(item, db)
    except Exception:
        logger.warning("work item %s: derived CTEM cases unreadable", item.get("id"), exc_info=True)
        return None


async def _derive(item: dict[str, Any], db: Any) -> Derived:
    return (await _derive_many([item], db))[0]


async def _derive_many(items: list[dict[str, Any]], db: Any) -> list[Derived]:
    """What each card of *items* serves, read with at most four statements whatever their number (#5694).

    The organization, then one read of the signals (every card's own and threat signals),
    one of their cases, one of the cases keyed on any threat named; each card then keeps
    what is its own and :func:`derive_from` answers it, as a read of the card alone would.
    """
    from sqlalchemy import Text, cast, func, or_, select

    from app.models.ctem_case import CtemCase
    from app.models.ctem_signal import CtemSignal
    from app.services.organizations import get_primary

    cards: list[tuple[list[str], uuid.UUID | None]] = []
    for item in items:
        payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
        signal_id = (
            _uuid(payload.get(SIGNAL_FIELD)) if isinstance(payload, dict) and payload.get(SIGNAL_FIELD) else None
        )
        cards.append((card_threat_ids(item), signal_id))
    threat_ids = list(dict.fromkeys(oid for named, _signal in cards for oid in named))
    signal_ids = list(dict.fromkeys(signal_id for _named, signal_id in cards if signal_id is not None))
    organization_id = getattr(await get_primary(db), "id", None)

    signals: list[Any] = []
    clauses = []
    if signal_ids:
        clauses.append(CtemSignal.id.in_(signal_ids))
    if threat_ids:
        clauses.append(_threat_signal_clause(CtemSignal, func, threat_ids))
    if clauses:
        query = select(CtemSignal).where(or_(*clauses))
        if organization_id is not None:
            query = query.where(CtemSignal.organization_id == organization_id)
        signals = list((await db.execute(query)).scalars().all())
    by_id = {signal.id: signal for signal in signals}
    own_case_ids = list(
        dict.fromkeys(
            by_id[signal_id].case_id
            for _named, signal_id in cards
            if signal_id in by_id and by_id[signal_id].case_id is not None
        )
    )
    signal_cases: dict[Any, Any] = {}
    if own_case_ids:
        own_query = select(CtemCase).where(CtemCase.id.in_(own_case_ids))
        signal_cases = {case.id: case for case in (await db.execute(own_query)).scalars().all()}

    cases: list[Any] = []
    if threat_ids:
        tails = [f"threat/opencti:{oid}" for oid in threat_ids]
        case_query = (
            select(CtemCase)
            .where(or_(*(cast(CtemCase.keys, Text).contains(tail) for tail in tails)))
            .order_by(CtemCase.created_at.asc())
        )
        if organization_id is not None:
            case_query = case_query.where(CtemCase.organization_id == organization_id)
        cases = list((await db.execute(case_query)).scalars().all())

    out: list[Derived] = []
    for named, signal_id in cards:
        named_set = set(named)
        own = by_id.get(signal_id) if signal_id is not None else None
        signal_case = signal_cases.get(own.case_id) if own is not None and own.case_id is not None else None
        card_signals = [
            signal
            for signal in signals
            if (signal_id is not None and signal.id == signal_id)
            or (
                getattr(signal, "subject_kind", None) == "threat"
                and str(getattr(signal, "subject_ref", "") or "").lower() in named_set
            )
        ]
        card_cases = [case for case in cases if any(threat_of_key(k) in named_set for k in case.keys or [])]
        out.append(derive_from(named, signal_case, card_cases, card_signals))
    return out


def _threat_signal_clause(model: Any, func: Any, threat_ids: list[str]) -> Any:
    """The clause of a threat signal on one of *threat_ids* (``subject_kind`` threat, its ref lower-cased)."""
    from sqlalchemy import and_

    return and_(model.subject_kind == "threat", func.lower(model.subject_ref).in_(threat_ids))


#: #5680: an ask option that waits for a CTEM scoping verdict (``wait for scoping``, ``wait for the scoping verdict``).
_SCOPING_WAIT = re.compile(r"\bwait\w*\b[^.;]{0,60}\bscoping\b", re.IGNORECASE)


def without_concluded_scoping_wait(ask: dict[str, Any] | None, leads: list[dict[str, Any]]) -> dict[str, Any] | None:
    """*ask* without its "wait for scoping" options once every case the card serves has its verdict (#5680). Pure.

    Served at read time: the stored card is never rewritten and never answered for its
    owner. A recommendation that named a dropped option is cleared. Unchanged when a case
    has no verdict yet (or is pending), when no option waits for scoping, or when dropping
    them would leave fewer than two options.
    """
    if not isinstance(ask, dict) or not leads:
        return ask
    if any(lead.get("pending") or not lead.get("scoping_verdict") for lead in leads):
        return ask
    options = [o for o in (ask.get("options") or []) if isinstance(o, dict)]

    def waits(option: dict[str, Any]) -> bool:
        text_ = " ".join(str(option.get(k) or "") for k in ("key", "label", "effect"))
        return bool(_SCOPING_WAIT.search(text_.replace("_", " ")))

    kept = [o for o in options if not waits(o)]
    if len(kept) == len(options) or len(kept) < 2:
        return ask
    out = {**ask, "options": kept}
    if ask.get("recommendation") not in {o.get("key") for o in kept}:
        out.pop("recommendation", None)
    return out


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
