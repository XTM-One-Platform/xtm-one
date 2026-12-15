# SPDX-License-Identifier: Apache-2.0

"""Every waiting PIR desk card lands in its CTEM case, once per version at boot (#4968, slice 2).

Before #4968 the PIR desk filed its draft validation cards
(``opencti:pir-desk:approval:draft:<draft>``) and its hunt hit cards
(``opencti:pir-desk:followup:hits:<rule>``) with no case: their keys name a draft or a rule,
never a case, so the #4388 fold (``work_item_case_decision_fold``) never saw them. Slice 1 makes
the desk record each top threat's hunt package as a signal keyed on the entity's OpenCTI id, so
the scope gate opens or joins one case per OpenCTI id (#4953).

This repair ends the loose cards filed before it, whatever wrote them, never by answering one:

* :func:`case_of_card`: the case a card belongs to, through the OpenCTI signals of the desk that
  name the card's subject (the draft, the rule or the entity id of its key) and have a case. One
  case per OpenCTI id: the oldest case the subject's signals joined wins.
* An open case: the card names it as ``payload.ctem_case_id`` (``work_item_ctem_case``), so every
  case view and the #4388 fold see it; when the case already has an open decision for the same
  person, the card's text is a note on that decision and the card is cancelled by the platform,
  citing the case and the decision.
* A case resolved ``not_relevant``: a draft card is cancelled by the platform citing the case (no
  second track); a hits card carries a fact the case did not read, so it is linked and kept, and
  the case gets a note naming it for a relevance pass by a person.
* Any other closed case: the card is linked and kept, a note on the case naming it.
* No case yet, but a desk hunt signal on the subject parked with no case (recorded before the
  gate knew the desk, slice 3): it is decided again and opens or joins its case
  (:func:`open_parked_hunt_case`), then the card is handled as above.
* No desk signal at all (#5074: a card filed before slice 1, or a threat case another source
  opened): the card is resolved to the OpenCTI entities it is about, without a desk signal
  (:func:`resolve_by_entities`): the OpenCTI ids its payload, ask and text name, then the threats
  its draft stages or its rule indicates, read from OpenCTI with the card's person's own access
  (:func:`read_card_entities`). The case keyed on one of those ids (#4953), in any state, is the
  card's case; when none exists, a ``pir-desk:hunt:<OpenCTI id>`` signal is recorded for the first
  threat and opens its case through ``open_from_signal`` (reach unproven). The card is then handled
  as above.
* A card whose entities cannot exist any more (its draft is gone, its draft stages no threat, its
  rule indicates none) is recorded ``unresolvable`` with the reason on the card and is never
  retried; it is left for a person, never cancelled.
* No case found for a reason that can change (OpenCTI unreadable, no access, case opening paused):
  the card is left as it is and counted ``unresolved`` with its reason; the version marker is
  written only when none is left, so the next boot folds it once its case can exist.

No OpenCTI draft is applied and no card is answered: every end is a platform cancel
(``work_item_case_decision_fold.platform_cancel``) naming the case.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from app.core.utils import format_exception_message
from sqlalchemy import Text, cast, or_, select, text

logger = logging.getLogger(__name__)

#: The repair runs again when this changes (#5074: the cards filed before the desk recorded signals;
#: #5088: the cases it opened are named from their entity, never keyed on a container; 5088.2: a reader
#: OpenCTI refuses is skipped for the next one, a name another source gave is used, never unresolved forever).
#: #5122 keeps this version on purpose: a customer upgrading from 1.261210.1 never ran this fold, so its first
#: pass already applies the #5122 rules; a bump would only re-run it over what post-tag folds wrote.
UPGRADE_REPAIR_VERSION = "5088.2"
#: Redis marker of a full pass (nothing left unresolved).
UPGRADE_MARKER_KEY = f"ctem:pir-desk-case-fold:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-pir-desk-case-fold"
#: #5122: the last fold report (boot or periodic pass), readable by agents through ``get_ctem_pass_outcomes``.
LAST_REPORT_KEY = "ctem:pir-desk-case-fold:last-report"
#: #5122: the periodic pass runs once per window on one replica (cards that start waiting after the marker).
PERIODIC_WINDOW_SECONDS = 3600
_PERIODIC_KEY = "ctem:pir-desk-case-fold:periodic"
#: #5122: the case key of a desk draft or rule that stages or indicates no threat (one case per subject).
SUBJECT_CASE_KEY = "manual:pir-desk-{kind}/{subject}"
SUBJECT_CASE_TITLES = {
    "draft": "Review PIR desk draft {subject} (no threat staged)",
    "hits": "Review PIR desk hunt hits of rule {subject} (no threat indicated)",
}
#: #5122: the threat a card is about, first: an intrusion set or actor, then a campaign, then a malware.
_THREAT_RANK: tuple[str, ...] = ("intrusion-set", "threat-actor", "campaign", "malware")

#: Namespace of the desk's work items (``opencti_pir_desk.KEY_PREFIX``).
DESK_KEY_PREFIX = "opencti:pir-desk:"
#: The desk keys that are decisions about a draft, a rule or an entity (``opencti_pir_desk``).
DRAFT_PREFIX = f"{DESK_KEY_PREFIX}approval:draft:"
HITS_PREFIX = f"{DESK_KEY_PREFIX}followup:hits:"
FOLLOWUP_PREFIX = f"{DESK_KEY_PREFIX}followup:"
#: Oldest first: the most specific prefix is tried first.
CARD_PREFIXES: tuple[str, ...] = (DRAFT_PREFIX, HITS_PREFIX, FOLLOWUP_PREFIX)
#: The payload field a card names its case by (``work_item_ctem_case.CASE_LINK_FIELD``).
CASE_LINK_FIELD = "ctem_case_id"
#: Payload marker of a card this repair already noted on a closed case.
NOTED_KEY = "_pir_desk_case_noted"
#: Payload marker of a card whose entities cannot exist any more (#5074): ``{version, reason}``.
UNRESOLVABLE_KEY = "_pir_desk_case_unresolvable"
#: Shortest subject a card key may carry: a shorter one would match unrelated evidence.
_MIN_SUBJECT = 8
#: An OpenCTI internal id (a UUID) in a card's payload, ask or text.
_OPENCTI_ID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)
#: Most ids one card is resolved through, and most objects one OpenCTI read lists.
ENTITY_CAP = 20
ENTITY_READ_CAP = 500
#: The OpenCTI entity types whose case a PIR desk hunt opens (``ctem_case_loop.OPENCTI_THREAT_TYPES``).
_THREAT_TYPE_PREFIXES: tuple[str, ...] = ("intrusion-set", "threat-actor", "campaign", "malware")

_DRAFT_STATUS = "query PirDeskFoldDraft($id: String!) { draftWorkspace(id: $id) { id draft_status } }"
_DRAFT_ENTITIES = (
    "query PirDeskFoldDraftEntities($id: String!, $first: Int) {"
    " draftWorkspaceEntities(draftId: $id, first: $first) { edges { node { id entity_type } } } }"
)
_RULE_THREATS = (
    "query PirDeskFoldRuleThreats($id: [String], $first: Int) {"
    ' stixCoreRelationships(fromId: $id, relationship_type: ["indicates"], first: $first) {'
    " edges { node { to { ... on BasicObject { id entity_type } } } } } }"
)
#: #5088: one entity: its type and name, and the objects it holds when it is a container.
_ENTITY = (
    "query PirDeskFoldEntity($id: String!, $first: Int) {"
    " stixCoreObject(id: $id) { id entity_type ... on StixObject { representative { main } }"
    " ... on Container { objects(first: $first) { edges { node {"
    " ... on BasicObject { id entity_type } ... on StixObject { representative { main } } } } } } } }"
)
#: #5088: the CTEM case title of a desk hunt (``ctem_case_loop._TITLES['manual']``).
HUNT_TITLE = "Respond to {subject}"

#: The counts of a pass, in report order.
COUNT_KEYS: tuple[str, ...] = (
    "opened",
    "folded",
    "linked",
    "cancelled_not_relevant",
    "kept_new_fact",
    "kept_closed",
    "subject_cases",
    "agent_owned_linked",
    "unresolvable",
    "unresolved",
    "threat_keys_normalized",
)


@dataclass(frozen=True)
class Card:
    """What a desk key says: its kind and the OpenCTI id it is about."""

    kind: str
    subject: str


def card_of_key(key: object) -> Card | None:
    """The kind (``draft``, ``hits``, ``followup``) and subject of a desk decision key, else ``None`` (pure).

    The subject is the last segment of the key: the draft id, the rule id, or the entity id of a
    follow-up. The desk's shared state key and a key with no usable subject are no card.
    """
    if not isinstance(key, str):
        return None
    for prefix, kind in ((DRAFT_PREFIX, "draft"), (HITS_PREFIX, "hits"), (FOLLOWUP_PREFIX, "followup")):
        if key.startswith(prefix):
            subject = key[len(prefix) :].strip().rsplit(":", 1)[-1].strip()
            if len(subject) < _MIN_SUBJECT:
                return None
            return Card(kind, subject)
    return None


def linked_case(payload: object) -> uuid.UUID | None:
    """The case a card's payload already names (``ctem_case_id``), else ``None`` (pure)."""
    if not isinstance(payload, Mapping):
        return None
    value = payload.get(CASE_LINK_FIELD)
    if not value:
        return None
    try:
        return uuid.UUID(str(value).strip())
    except (TypeError, ValueError, AttributeError):
        return None


def with_case(payload: object, case_id: uuid.UUID) -> dict[str, Any]:
    """*payload* naming *case_id* as its case (pure)."""
    out = dict(payload) if isinstance(payload, Mapping) else {}
    out[CASE_LINK_FIELD] = str(case_id)
    return out


async def case_of_card(db: Any, organization_id: uuid.UUID | None, card: Card) -> Any | None:
    """The CTEM case of *card*: the oldest case an OpenCTI signal naming its subject joined, else ``None``.

    The subject is matched on the signal's OpenCTI id (``source_external_id``), its subject
    reference, or anywhere in its evidence (the draft and the rule a hunt package signal names).
    """
    from app.models.ctem_case import CtemCase
    from app.models.ctem_signal import CtemSignal

    subject = card.subject
    query = (
        select(CtemCase)
        .join(CtemSignal, CtemSignal.case_id == CtemCase.id)
        .where(
            CtemSignal.source_provider == "opencti",
            or_(
                CtemSignal.source_external_id == subject,
                CtemSignal.subject_ref == subject,
                cast(CtemSignal.evidence, Text).contains(subject),
            ),
        )
        .order_by(CtemCase.created_at.asc())
        .limit(1)
    )
    if organization_id is not None:
        query = query.where(CtemSignal.organization_id == organization_id)
    return (await db.execute(query)).scalars().first()


async def open_parked_hunt_case(db: Any, organization_id: uuid.UUID | None, card: Card, now: datetime) -> Any | None:
    """The case a parked PIR desk hunt signal naming *card*'s subject opens or joins, else ``None`` (#4968 slice 3).

    A hunt signal recorded before the scope gate knew the desk (``pir-desk:hunt:<OpenCTI id>``)
    was parked ``to_validate`` with no case when its threat reached no asset. It is decided again
    (the gate opens a desk hunt on its OpenCTI id, reach unproven), then its case opened or joined
    through ``open_from_signal``, the single way in. Case opening paused: ``None``, the card waits.
    """
    from app.models.ctem_signal import CtemSignal
    from app.services import ctem_case_loop as loop
    from app.services import ctem_scope_gate_store as gate_store
    from app.services.ctem_scope_gate import PIR_DESK_HUNT_PREFIX

    subject = card.subject
    query = (
        select(CtemSignal)
        .where(
            CtemSignal.source_provider == "opencti",
            CtemSignal.case_id.is_(None),
            CtemSignal.dedupe_key.like(f"{PIR_DESK_HUNT_PREFIX}%"),
            CtemSignal.state.in_(gate_store.GATED_STATES),
            or_(
                CtemSignal.source_external_id == subject,
                CtemSignal.subject_ref == subject,
                cast(CtemSignal.evidence, Text).contains(subject),
            ),
        )
        .order_by(CtemSignal.created_at.asc())
    )
    if organization_id is not None:
        query = query.where(CtemSignal.organization_id == organization_id)
    for signal in (await db.execute(query)).scalars().all():
        if gate_store.dismissed(signal):
            continue
        async with db.begin_nested():
            await gate_store.evaluate(db, signal, now=now, remote_reads=False)
            case = await loop.open_from_signal(db, signal, now=now)
        if case is not None:
            return case
    return None


@dataclass(frozen=True)
class EntityRead:
    """What OpenCTI says a card is about (#5074).

    *threats*: ``(OpenCTI id, entity type)`` of each threat, in OpenCTI's order. *gone*: why the card
    can have no entity any more (terminal). *error*: why the read failed (retried at a next boot).
    """

    threats: tuple[tuple[str, str], ...] = ()
    gone: str = ""
    error: str = ""
    #: #5088: ``(OpenCTI id, name)`` of the threats whose name was read with the reader's access.
    names: tuple[tuple[str, str], ...] = ()
    #: #5088: why a threat's name could not be read (the case is then titled with its id, and says so).
    label_error: str = ""
    #: #5122: the draft stages, or the rule indicates, no threat: the card gets a case on its own subject.
    no_threat: bool = False

    def name_of(self, oid: str) -> str:
        """The name read for *oid*, ``''`` when none was."""
        return next((name for i, name in self.names if i == str(oid).strip().lower()), "")


@dataclass(frozen=True)
class Entity:
    """One OpenCTI object as a reader sees it (#5088).

    *threats*: ``(id, entity type, name)`` of the threat objects it holds when it is a container.
    *missing*: the object does not exist or the reader cannot see it. *error*: the read failed.
    """

    oid: str = ""
    entity_type: str = ""
    name: str = ""
    container: bool = False
    threats: tuple[tuple[str, str, str], ...] = ()
    missing: bool = False
    error: str = ""
    #: The reader holds no OpenCTI access at all: retrying does not help until someone connects one.
    unavailable: bool = False

    @property
    def is_threat(self) -> bool:
        return is_threat_type(self.entity_type)


@dataclass(frozen=True)
class Resolution:
    """The case :func:`resolve_by_entities` found or opened, else why none (*terminal*: never retried)."""

    case: Any = None
    opened: bool = False
    reason: str = ""
    terminal: bool = False
    #: #5122: the case is the card's own subject case (a draft or rule with no threat).
    subject: bool = False


#: How a card's entities are read: ``(db, card item, card) -> EntityRead`` (a test passes its own).
EntityReader = Callable[[Any, Any, Card], Awaitable[EntityRead]]
#: How one OpenCTI object is read as a person: ``(db, reader user id, OpenCTI id) -> Entity`` (#5088).
EntityLookup = Callable[[Any, uuid.UUID, str], Awaitable[Entity]]

#: #5088: the OpenCTI container types: a card on one of them is about the threats it holds.
_CONTAINER_TYPES = frozenset({"report", "grouping", "note", "opinion", "observed-data"})
_CONTAINER_PREFIXES: tuple[str, ...] = ("case-", "feedback", "task")


def is_threat_type(entity_type: object) -> bool:
    """An OpenCTI threat type (intrusion set, threat actor, campaign, malware) (pure, #5088)."""
    return str(entity_type or "").strip().lower().startswith(_THREAT_TYPE_PREFIXES)


def is_container_type(entity_type: object) -> bool:
    """An OpenCTI container type (report, grouping, case, note...) (pure, #5088)."""
    kind = str(entity_type or "").strip().lower()
    return kind in _CONTAINER_TYPES or kind.startswith(_CONTAINER_PREFIXES)


def entity_of(oid: str, data: object) -> Entity:
    """The :class:`Entity` an OpenCTI ``stixCoreObject`` answer describes (pure, #5088)."""
    node = (data or {}).get("stixCoreObject") if isinstance(data, Mapping) else None
    if not isinstance(node, Mapping):
        return Entity(oid=oid, missing=True)
    kind = str(node.get("entity_type") or "").strip().lower()
    rep = node.get("representative")
    name = str(rep.get("main") or "").strip() if isinstance(rep, Mapping) else ""
    objects = node.get("objects")
    threats: list[tuple[str, str, str]] = []
    if isinstance(objects, Mapping):
        for edge in objects.get("edges") or []:
            inner = (edge or {}).get("node") if isinstance(edge, Mapping) else None
            if not isinstance(inner, Mapping):
                continue
            iid = str(inner.get("id") or "").strip().lower()
            itype = str(inner.get("entity_type") or "").strip().lower()
            irep = inner.get("representative")
            iname = str(irep.get("main") or "").strip() if isinstance(irep, Mapping) else ""
            if iid and is_threat_type(itype) and iid not in {t[0] for t in threats}:
                threats.append((iid, itype, iname))
    return Entity(
        oid=str(node.get("id") or oid).strip().lower(),
        entity_type=kind,
        name=name,
        container=isinstance(objects, Mapping) or is_container_type(kind),
        threats=tuple(threats[:ENTITY_CAP]),
    )


async def organization_reader(db: Any) -> uuid.UUID | None:
    """#5088: whose OpenCTI access reads for a card with no person: who connected the organization's OpenCTI.

    The owner of the oldest company-managed OpenCTI integration, ``None`` when there is none.
    """
    from app.models.integration import Integration

    owner: uuid.UUID | None = (
        await db.execute(
            select(Integration.user_id)
            .where(
                Integration.provider == "opencti",
                # access_restricted: bypass - picks the owner of the organization's OpenCTI, whose own access then reads; no caller is served.
                Integration.is_company_managed.is_(True),
                Integration.user_id.is_not(None),
            )
            .order_by(Integration.created_at.asc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return owner


#: #5088 reopen: most people one card or signal is tried with before its read is given up.
READER_CAP = 6
#: #5088 reopen: the readers OpenCTI refused in this pass (its token rejected), so each is asked once.
_REFUSED: ContextVar[set[uuid.UUID] | None] = ContextVar("pir_desk_fold_refused", default=None)


def auth_refused(error: object) -> bool:
    """OpenCTI refused the reader's identity itself (``AUTH_REQUIRED``, HTTP 401), not the object (pure)."""
    text_ = str(error or "")
    return "AUTH_REQUIRED" in text_ or '"http_status": 401' in text_ or "token was rejected" in text_


async def reader_candidates(db: Any, person: uuid.UUID | None) -> list[uuid.UUID]:
    """Whose OpenCTI access a card or a fold case is read with, in order (#5088 reopen).

    The card's person, then every owner of a company-managed OpenCTI integration (oldest first),
    then the people the open PIR desk cards wait for. A reader OpenCTI refused in this pass is left
    out. At most :data:`READER_CAP`.
    """
    from app.models.integration import Integration
    from app.models.work_item import WORK_ITEM_OPEN_STATUSES, WorkItem

    refused = _REFUSED.get() or set()
    found: list[uuid.UUID] = [person] if person is not None else []
    if db is None:
        return [r for r in found if r not in refused]
    owners = (
        await db.execute(
            select(Integration.user_id)
            .where(
                Integration.provider == "opencti",
                # access_restricted: bypass - picks people whose own OpenCTI access then reads; no caller is served.
                Integration.is_company_managed.is_(True),
                Integration.user_id.is_not(None),
            )
            .order_by(Integration.created_at.asc())
            .limit(READER_CAP)
        )
    ).scalars()
    found.extend(owners.all())
    waiting = (
        await db.execute(
            select(WorkItem.waits_for_user_id)
            .where(
                WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES),
                WorkItem.correlation_key.like(f"{DESK_KEY_PREFIX}%"),
                WorkItem.waits_for_user_id.is_not(None),
            )
            .order_by(WorkItem.created_at.asc())
            .limit(READER_CAP * 4)
        )
    ).scalars()
    found.extend(waiting.all())
    out: list[uuid.UUID] = []
    for reader in found:
        if reader is not None and reader not in refused and reader not in out:
            out.append(reader)
    return out[:READER_CAP]


def _refuse(reader: uuid.UUID) -> None:
    refused = _REFUSED.get()
    if refused is not None:
        refused.add(reader)


async def lookup_as_anyone(
    db: Any, readers: Iterable[uuid.UUID], oid: str, lookup: EntityLookup | None = None
) -> Entity:
    """*oid* read as the first of *readers* OpenCTI does not refuse (#5088 reopen); never raises.

    A reader whose identity OpenCTI rejects (``AUTH_REQUIRED``) is skipped and remembered for the
    pass; any other answer (the entity, missing, another error) is the answer. Every reader refused,
    or none: ``unavailable``, so the caller ends the read instead of retrying it at every boot.
    """
    refused, unreachable = "", ""
    for reader in readers:
        entity = await (lookup or lookup_entity)(db, reader, oid)
        if entity.error and auth_refused(entity.error):
            _refuse(reader)
            refused = entity.error
            continue
        if entity.unavailable:
            unreachable = entity.error or unreachable
            continue
        return entity
    if refused:
        return Entity(oid=oid, error=f"OpenCTI refused every reader tried: {refused}"[:300], unavailable=True)
    return Entity(oid=oid, error=(unreachable or "nobody to read OpenCTI as")[:300], unavailable=True)


async def known_name(db: Any, oid: str) -> tuple[str, str]:
    """The name another source already gave the OpenCTI threat *oid*, and its type; ``('', '')`` (#5088 reopen).

    An OpenCTI signal on the same id that a listener (never this fold) named with something other
    than the id: the case is named without an OpenCTI read.
    """
    from app.models.ctem_signal import CtemSignal

    ref = str(oid or "").strip().lower()
    if not ref or db is None:
        return "", ""
    rows = (
        await db.execute(
            select(CtemSignal.subject_label, CtemSignal.evidence)
            .where(
                CtemSignal.source_provider == "opencti",
                CtemSignal.subject_kind == "threat",
                CtemSignal.subject_label.is_not(None),
                or_(CtemSignal.subject_ref == ref, CtemSignal.source_external_id == ref),
                ~cast(CtemSignal.evidence, Text).contains('"recorded_by": "pir-desk-case-fold'),
            )
            .order_by(CtemSignal.created_at.asc())
            .limit(20)
        )
    ).all()
    for label, evidence in rows:
        name = str(label or "").strip()
        if name and name.lower() != ref:
            kind = evidence.get("stix_type") if isinstance(evidence, Mapping) else ""
            return name, str(kind or "")
    return "", ""


async def lookup_entity(db: Any, reader: uuid.UUID, oid: str) -> Entity:
    """One OpenCTI object read with *reader*'s own access, markings included (#5088); never raises."""
    import httpx
    from app.integrations.providers.opencti._common import (_DRAFT_HEADER,
                                                            _graphql)
    from app.integrations.providers.opencti.capabilities import attach_probe
    from app.services.ctem_metrics_collector import _user_creds

    try:
        cred = await _user_creds(db, str(reader), "opencti", release=False)
    except Exception as exc:
        return Entity(oid=oid, error=f"OpenCTI access unreadable: {format_exception_message(exc)}"[:300])
    if cred is None:
        return Entity(oid=oid, error="no OpenCTI access for the reader", unavailable=True)
    base_url, headers = cred
    live = {k: v for k, v in dict(headers).items() if k != _DRAFT_HEADER}
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            data, err = await _graphql(
                client,
                base_url,
                attach_probe(live, base_url),
                _ENTITY,
                {"id": oid, "first": ENTITY_READ_CAP},
                live=True,
            )
    except Exception as exc:
        return Entity(oid=oid, error=f"OpenCTI read failed: {format_exception_message(exc)}"[:300])
    if err:
        return Entity(oid=oid, error=f"entity {oid} unread: {err}"[:300])
    return entity_of(oid, data)


def _texts(item: Any) -> Iterable[str]:
    for value in (getattr(item, "payload", None), getattr(item, "ask", None)):
        if value:
            yield json.dumps(value, default=str)
    for value in (getattr(item, "title", None), getattr(item, "description", None)):
        if value:
            yield str(value)


def ids_in_card(item: Any, card: Card) -> list[str]:
    """The OpenCTI ids a card names in its payload, ask, title and text, first seen first (pure, #5074).

    The card's own id and its key's subject (a draft or a rule, never a threat) are left out; at
    most :data:`ENTITY_CAP`. An id that is no threat matches no case key, so it is harmless.
    """
    skip = {card.subject.lower(), str(getattr(item, "id", "") or "").lower()}
    found: list[str] = []
    for chunk in _texts(item):
        for match in _OPENCTI_ID.findall(chunk):
            value = match.lower()
            if value not in skip and value not in found:
                found.append(value)
                if len(found) >= ENTITY_CAP:
                    return found
    return found


def threat_rank(entity_type: object) -> int:
    """#5122: how much a threat of *entity_type* is what a card is about: an intrusion set or actor first, then a
    campaign, then a malware (a card staging a group and the malware it uses is about the group) (pure)."""
    kind = str(entity_type or "").strip().lower()
    return next((i for i, prefix in enumerate(_THREAT_RANK) if kind.startswith(prefix)), len(_THREAT_RANK))


def ranked_threats(threats: Iterable[tuple[str, str]]) -> tuple[tuple[str, str], ...]:
    """*threats* ordered by :func:`threat_rank`, OpenCTI's order kept within a rank (pure, #5122)."""
    return tuple(sorted(threats, key=lambda t: threat_rank(t[1])))


def threats_of(nodes: Iterable[Any]) -> tuple[tuple[str, str], ...]:
    """The ``(id, entity type)`` of the threat objects among OpenCTI *nodes*, once each, the card's own threat
    first (:func:`ranked_threats`, #5122) (pure, #5074)."""
    out: list[tuple[str, str]] = []
    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        oid = str(node.get("id") or "").strip().lower()
        kind = str(node.get("entity_type") or "").strip().lower()
        if oid and kind.startswith(_THREAT_TYPE_PREFIXES) and oid not in {o for o, _ in out}:
            out.append((oid, kind))
    return ranked_threats(out[:ENTITY_CAP])


def name_key_tail(name: object) -> str:
    """#5122: the tail ``threat/<name>`` of a threat case keyed on the threat's name (the form before #4953), ``''``."""
    from app.services.ctem_case_loop import _bounded_key, _norm

    norm = _norm(str(name or ""))
    return _bounded_key(f"x:threat/{norm}")[2:] if norm else ""


@dataclass(frozen=True)
class CaseMatch:
    """#5122: a case keyed on a threat: the threat's place in the ids asked, its id, and whether only its name matched."""

    rank: int
    oid: str
    case: Any
    by_name: bool


async def case_matches(
    db: Any, organization_id: uuid.UUID | None, ids: Iterable[str], names: Mapping[str, str] | None = None
) -> list[CaseMatch]:
    """Every CTEM case keyed on one of the OpenCTI *ids*, any state, best first (#5074, #5122).

    A case matches on ``<kind>:threat/opencti:<id>`` (#4953) or, #5122, on ``<kind>:threat/<name>``, the key a
    case opened before #4953 carries, for each id whose name *names* gives. Best first: the earlier the id in
    *ids* (the card's own threat first), then the older the case; one row per case.
    """
    from app.models.ctem_case import CtemCase

    order = list(dict.fromkeys(str(i).strip().lower() for i in ids if str(i).strip()))
    id_tails = {f"threat/opencti:{oid}": oid for oid in order}
    name_tails: dict[str, str] = {}
    for oid, name in (names or {}).items():
        tail = name_key_tail(name)
        oid = str(oid).strip().lower()
        if tail and oid in order and tail not in name_tails:
            name_tails[tail] = oid
    tails = [*id_tails, *name_tails]
    if not tails:
        return []
    query = (
        select(CtemCase)
        .where(or_(*(cast(CtemCase.keys, Text).contains(tail) for tail in tails)))
        .order_by(CtemCase.created_at.asc())
    )
    if organization_id is not None:
        query = query.where(CtemCase.organization_id == organization_id)
    found: list[CaseMatch] = []
    for case in (await db.execute(query)).scalars().all():
        best: CaseMatch | None = None
        for key in case.keys or []:
            text_ = str(key).lower()
            # The text match is a pre-filter: the key itself must end with the id, or be the name key.
            hits = [(oid, False) for tail, oid in id_tails.items() if text_.endswith(tail)]
            hits += [(oid, True) for tail, oid in name_tails.items() if text_.split(":", 1)[-1] == tail]
            for oid, by_name in hits:
                rank = order.index(oid)
                if best is None or rank < best.rank or (rank == best.rank and best.by_name and not by_name):
                    best = CaseMatch(rank=rank, oid=oid, case=case, by_name=by_name)
        if best is not None:
            found.append(best)
    # sorted() is stable: within a rank the older case stays first.
    return sorted(found, key=lambda m: m.rank)


def keyed_on_id(match: CaseMatch) -> Any:
    """#5122: the case of *match*, with the id key ``<kind>:threat/opencti:<id>`` added when only its name matched,
    so the next reading of the threat, by any writer, finds it on its id. The case is returned."""
    case = match.case
    if match.by_name:
        keys = list(case.keys or [])
        kind = next((str(k).split(":", 1)[0] for k in keys if ":threat/" in str(k)), "manual")
        key = f"{kind}:threat/opencti:{match.oid}"
        if key not in keys:
            case.keys = [*keys, key]
    return case


async def case_of_entities(
    db: Any, organization_id: uuid.UUID | None, ids: Iterable[str], names: Mapping[str, str] | None = None
) -> Any | None:
    """The case of the first of the OpenCTI *ids* that has one (:func:`case_matches`), any state, else ``None``."""
    matches = await case_matches(db, organization_id, ids, names)
    return keyed_on_id(matches[0]) if matches else None


async def threat_names(db: Any, got: EntityRead) -> dict[str, str]:
    """#5122: the names of *got*'s threats: the ones read, else the one another source gave (no OpenCTI read)."""
    names: dict[str, str] = {}
    for oid, _kind in got.threats[:ENTITY_CAP]:
        name = got.name_of(oid) or (await known_name(db, oid))[0]
        if name:
            names[oid] = name
    return names


async def _draft_threats(client: Any, base_url: str, headers: Any, draft_id: str) -> EntityRead:
    from app.integrations.providers.opencti._common import (_DRAFT_HEADER,
                                                            _graphql)
    from app.integrations.providers.opencti.capabilities import attach_probe

    live = {k: v for k, v in dict(headers).items() if k != _DRAFT_HEADER}
    data, err = await _graphql(
        client, base_url, attach_probe(live, base_url), _DRAFT_STATUS, {"id": draft_id}, live=True
    )
    if err:
        return EntityRead(error=f"draft {draft_id} unread: {err}"[:300])
    draft = (data or {}).get("draftWorkspace")
    if not draft:
        return EntityRead(gone=f"draft {draft_id} is gone (validated or deleted)")
    status = str(draft.get("draft_status") or "").strip().lower()
    if status and status != "open":
        return EntityRead(gone=f"draft {draft_id} is {status}: nothing is left to validate")
    staged = {**live, _DRAFT_HEADER: draft_id}
    data, err = await _graphql(
        client, base_url, attach_probe(staged, base_url), _DRAFT_ENTITIES, {"id": draft_id, "first": ENTITY_READ_CAP}
    )
    if err:
        return EntityRead(error=f"draft {draft_id} entities unread: {err}"[:300])
    edges = ((data or {}).get("draftWorkspaceEntities") or {}).get("edges") or []
    threats = threats_of((edge or {}).get("node") for edge in edges)
    if not threats:
        return EntityRead(gone=f"draft {draft_id} stages no threat", no_threat=True)
    return EntityRead(threats=threats)


async def _rule_threats(client: Any, base_url: str, headers: Any, rule_id: str) -> EntityRead:
    from app.integrations.providers.opencti._common import (_DRAFT_HEADER,
                                                            _graphql)
    from app.integrations.providers.opencti.capabilities import attach_probe

    live = {k: v for k, v in dict(headers).items() if k != _DRAFT_HEADER}
    data, err = await _graphql(
        client,
        base_url,
        attach_probe(live, base_url),
        _RULE_THREATS,
        {"id": [rule_id], "first": ENTITY_READ_CAP},
        live=True,
    )
    if err:
        return EntityRead(error=f"rule {rule_id} relations unread: {err}"[:300])
    edges = ((data or {}).get("stixCoreRelationships") or {}).get("edges") or []
    threats = threats_of(((edge or {}).get("node") or {}).get("to") for edge in edges)
    if not threats:
        return EntityRead(gone=f"rule {rule_id} indicates no threat", no_threat=True)
    return EntityRead(threats=threats)


async def _named(db: Any, readers: Iterable[uuid.UUID], got: EntityRead, lookup: EntityLookup | None) -> EntityRead:
    """*got* with the name of its first threat, known or read as the first reader OpenCTI accepts (#5088)."""
    if not got.threats:
        return got
    oid = got.threats[0][0]
    if got.name_of(oid):
        return got
    name, _ = await known_name(db, oid)
    if name:
        return replace(got, names=(*got.names, (oid, name)))
    entity = await lookup_as_anyone(db, readers, oid, lookup)
    if entity.name:
        return replace(got, names=(*got.names, (oid, entity.name)))
    reason = entity.error or ("entity not visible to the reader" if entity.missing else "entity has no name")
    return replace(got, label_error=reason)


async def read_card_entities(db: Any, item: Any, card: Card, *, lookup: EntityLookup | None = None) -> EntityRead:
    """The threats *card* is about, read from OpenCTI with its person's own access (#5074, #5088); never raises.

    The reader is the card's person, else whoever connected the organization's OpenCTI (#5088). A
    follow-up card's subject is read for its type (#5088): a threat is its own subject; a container
    (a report, a grouping, a case) is about the threats it holds, and one holding none is gone (never
    a case keyed on a container). A draft card reads the threats its draft stages, a hits card the
    threats its rule ``indicates``. The first threat's name is read too, so its case is titled with it.
    """
    import httpx
    from app.services import work_item_case_decision_fold as fold

    person = fold.person_of(item)
    readers = await reader_candidates(db, person)
    if not readers:
        return EntityRead(gone="no person and no organization OpenCTI access to read the card's entities as")
    if card.kind == "followup":
        entity = await lookup_as_anyone(db, readers, card.subject.lower(), lookup)
        if entity.unavailable and (person is None or auth_refused(entity.error)):
            # 5088.2: OpenCTI refused every reader tried (or the card has no person and no reader works):
            # terminal for this version, never unresolved forever.
            return EntityRead(gone=f"no reader OpenCTI accepts: {entity.error}"[:300])
        if entity.unavailable:
            # Nobody holds an OpenCTI access yet: retried at a next boot, once someone connects one.
            return EntityRead(error=entity.error)
        if entity.error:
            return EntityRead(error=entity.error)
        if entity.missing:
            return EntityRead(gone=f"entity {card.subject} is gone or not visible to the card's reader")
        if entity.is_threat:
            names = ((entity.oid, entity.name),) if entity.name else ()
            return EntityRead(
                threats=((entity.oid, entity.entity_type),),
                names=names,
                label_error="" if names else "entity has no name",
            )
        if entity.container:
            if not entity.threats:
                return EntityRead(gone=f"{entity.entity_type or 'container'} {card.subject} holds no threat")
            return EntityRead(
                threats=tuple((oid, kind) for oid, kind, _ in entity.threats),
                names=tuple((oid, name) for oid, _, name in entity.threats if name),
            )
        return EntityRead(gone=f"entity {card.subject} is a {entity.entity_type or 'non-threat'}, not a threat")

    from app.services.ctem_metrics_collector import _user_creds

    refused = ""
    for reader in readers:
        try:
            cred = await _user_creds(db, str(reader), "opencti", release=False)
        except Exception as exc:
            return EntityRead(error=f"OpenCTI access unreadable: {format_exception_message(exc)}"[:300])
        if cred is None:
            continue
        base_url, headers = cred
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                if card.kind == "draft":
                    got = await _draft_threats(client, base_url, headers, card.subject)
                else:
                    got = await _rule_threats(client, base_url, headers, card.subject)
        except Exception as exc:
            return EntityRead(error=f"OpenCTI read failed: {format_exception_message(exc)}"[:300])
        if got.error and auth_refused(got.error):
            # 5088.2: OpenCTI rejected this reader's identity: the next reader is asked.
            _refuse(reader)
            refused = got.error
            continue
        return await _named(db, readers, got, lookup)
    if refused or person is None:
        # 5088.2: OpenCTI refused every reader (or no person and no reader works): terminal for this version.
        return EntityRead(gone=f"no reader OpenCTI accepts: {refused or 'no OpenCTI access'}"[:300])
    return EntityRead(error="no OpenCTI access for the card's person")


async def open_hunt_case(
    db: Any,
    organization_id: uuid.UUID | None,
    item: Any,
    card: Card,
    threat: tuple[str, str],
    now: datetime,
    *,
    name: str = "",
    label_error: str = "",
) -> Resolution:
    """Record ``pir-desk:hunt:<OpenCTI id>`` for *threat* and open or join its case (#5074).

    The signal is the one the desk records since #4968 slice 1, so the scope gate decides it as a
    desk hunt (reach unproven) and ``open_from_signal``, the single way in, opens the case. Its
    ``subject_label`` is the threat's *name* read with the reader's access (#5088), as the listener
    sets it, so the case is titled with the name; with no name the id is the label and the evidence
    says why (*label_error*). Intake or case opening paused: no case, the reason answered, the card
    retried at a next boot.
    """
    from app.models.ctem_case import CtemCase
    from app.services import ctem_case_loop as loop
    from app.services import ctem_scope_gate_store as gate_store
    from app.services import ctem_signals as signals
    from app.services.ctem_scope_gate import PIR_DESK_HUNT_PREFIX

    if organization_id is None:
        return Resolution(reason="no primary organization to record the hunt signal in")
    threat_id, entity_type = threat
    if entity_type and not is_threat_type(entity_type):
        # #5088: never a case keyed on a container or any other non-threat.
        return Resolution(reason=f"{threat_id} is a {entity_type}, not a threat", terminal=True)
    evidence: dict[str, Any] = {
        "pir_desk_card": item.correlation_key,
        ("draft" if card.kind == "draft" else "rule" if card.kind == "hits" else "entity"): card.subject,
        "recorded_by": f"pir-desk-case-fold {UPGRADE_REPAIR_VERSION}",
    }
    if entity_type:
        evidence["stix_type"] = entity_type
    if not name:
        evidence["label_unread"] = (label_error or "name not read")[:300]
    try:
        async with db.begin_nested():
            row, _ = await signals.record_signal(
                db,
                organization_id=organization_id,
                signal=signals.SignalInput(
                    trigger_path="relevant_threat",
                    source_provider="opencti",
                    subject_kind="threat",
                    subject_ref=threat_id,
                    subject_label=name or None,
                    lens="world",
                    source_external_id=threat_id,
                    evidence=evidence,
                    dedupe_key=f"{PIR_DESK_HUNT_PREFIX}{threat_id}",
                ),
                recorded_via="listener",
                recorded_by=signals.SYSTEM_ACTOR,
                now=now,
            )
            case = None
            if row.case_id is None and not gate_store.dismissed(row):
                await gate_store.evaluate(db, row, now=now, remote_reads=False)
                case = await loop.open_from_signal(db, row, now=now)
            if case is None and row.case_id is not None:
                case = await db.get(CtemCase, row.case_id)
    except Exception as exc:
        # A refused or paused intake, or a failed gate step: the savepoint is rolled back, the card retried.
        logger.info("PIR desk case fold: hunt signal for %s not recorded: %s", threat_id, format_exception_message(exc))
        return Resolution(reason=f"hunt signal not recorded: {type(exc).__name__}")
    if case is None:
        return Resolution(reason=f"no case opened for threat {threat_id} (case opening paused, or the signal parked)")
    return Resolution(case=case, opened=True)


async def open_subject_case(
    db: Any, organization_id: uuid.UUID | None, item: Any, card: Card, reason: str, now: datetime
) -> Resolution:
    """#5122: the case of a desk draft that stages, or a rule that indicates, no threat: one case per subject.

    Keyed :data:`SUBJECT_CASE_KEY` (``manual:pir-desk-<kind>/<OpenCTI id>``), any state: a second card on the
    same draft or rule joins it, and a draft whose case was closed not relevant is ended as for a threat. The
    case says why it exists (*reason*), so the waiting decision is visible on a case, never on none.
    """
    from app.models.ctem_case import CtemCase
    from app.services import ctem_case_loop as loop

    if organization_id is None or card.kind not in SUBJECT_CASE_TITLES:
        return Resolution(reason=reason, terminal=True)
    key = SUBJECT_CASE_KEY.format(kind=card.kind, subject=card.subject.lower())
    await loop.hold_key_lock(db, organization_id, "cyber", key)
    query = (
        select(CtemCase)
        .where(CtemCase.organization_id == organization_id, cast(CtemCase.keys, Text).contains(key))
        .order_by(CtemCase.created_at.asc())
    )
    for case in (await db.execute(query)).scalars().all():
        if key in (case.keys or []):
            return Resolution(case=case)
    case = CtemCase(
        id=uuid.uuid4(),
        organization_id=organization_id,
        vertical="cyber",
        title=SUBJECT_CASE_TITLES[card.kind].format(subject=card.subject)[:300],
        remediation_kind="manual",
        trigger_path="relevant_threat",
        keys=[key],
        pinned_issues=[],
        state="new",
        state_since=now,
    )
    db.add(case)
    await db.flush()
    db.add(
        loop._event(
            case.id,
            "system",
            "created",
            now,
            to_value="manual",
            reason=f"PIR desk card {item.correlation_key}: {reason} (#5122)"[:1000],
        )
    )
    return Resolution(case=case, opened=True, subject=True)


async def resolve_by_entities(
    db: Any, organization_id: uuid.UUID | None, item: Any, card: Card, now: datetime, read: EntityReader
) -> Resolution:
    """The case of a card no desk signal names (#5074): through the OpenCTI entities it is about.

    #5122: the threats OpenCTI says the card is about come first, the card's own threat first
    (:func:`threat_rank`): the case keyed on it, by id or by its name (the key before #4953), closed
    included; else the case of the next threat; else the case the first threat's desk hunt signal opens,
    titled with its name (#5088). Only when OpenCTI cannot be read are the ids the card names in its
    payload, ask and text used, and only the first of them that has a case. A draft or rule with no
    threat gets its own subject case (:func:`open_subject_case`).
    """
    got = await read(db, item, card)
    if got.threats:
        threats = ranked_threats(got.threats)
        names = await threat_names(db, got)
        matches = await case_matches(db, organization_id, [oid for oid, _ in threats], names)
        if matches:
            return Resolution(case=keyed_on_id(matches[0]))
        first = threats[0]
        return await open_hunt_case(
            db, organization_id, item, card, first, now, name=got.name_of(first[0]), label_error=got.label_error
        )
    case = await case_of_entities(db, organization_id, ids_in_card(item, card))
    if case is not None:
        return Resolution(case=case)
    if got.no_threat:
        return await open_subject_case(db, organization_id, item, card, got.gone, now)
    if got.gone:
        return Resolution(reason=got.gone, terminal=True)
    return Resolution(reason=got.error or "no OpenCTI entity found")


def _unresolvable_reason(payload: object) -> str:
    """The reason this version recorded the card unresolvable, ``''`` when it did not (pure)."""
    marker = payload.get(UNRESOLVABLE_KEY) if isinstance(payload, Mapping) else None
    if isinstance(marker, Mapping) and marker.get("version") == UPGRADE_REPAIR_VERSION:
        return str(marker.get("reason") or "unresolvable")
    return ""


#: #5236: the reasons a fold before #5138 stamped on a draft that staged, or a rule that indicated, no threat.
_NO_THREAT_REASONS: tuple[str, ...] = ("stages no threat", "indicates no threat")


def stamped_no_threat(payload: object, card: Card) -> bool:
    """Whether *card* was stamped unresolvable only because its draft or rule held no threat (pure, #5236).

    Before #5138 such a card was terminal; it now has a subject case (:func:`open_subject_case`), so the
    stamp is read again instead of skipping the card. Every other unresolvable reason stays terminal.
    """
    if card.kind not in SUBJECT_CASE_TITLES:
        return False
    reason = _unresolvable_reason(payload)
    return bool(reason) and any(reason.endswith(tail) for tail in _NO_THREAT_REASONS)


def _case_note(db: Any, case: Any, card: Any, reason: str, now: datetime) -> None:
    from app.models.ctem_case import CtemCaseEvent

    db.add(
        CtemCaseEvent(
            case_id=case.id,
            actor="system",
            kind="note",
            at=now,
            issue=None,
            to_value=str(card.id),
            reason=f"{reason} ({card.correlation_key}): {card.title or ''}"[:1000],
        )
    )


async def fold_pir_desk_cards(
    db: Any, *, now: datetime | None = None, read: EntityReader | None = None
) -> dict[str, Any]:
    """One pass over the waiting PIR desk cards; the counts and the unresolved card ids. The caller commits.

    A card held by a run or carrying an answer (``fleet_health_cards.card_in_hand``) is left to it.
    *read* reads a card's OpenCTI entities (default :func:`read_card_entities`).
    Idempotent: a second pass changes nothing. A reader OpenCTI refuses is asked once per pass (5088.2).
    """
    token = _REFUSED.set(set())
    try:
        return await _fold_pass(db, now=now, read=read)
    finally:
        _REFUSED.reset(token)


async def _fold_pass(db: Any, *, now: datetime | None, read: EntityReader | None) -> dict[str, Any]:
    from app.models.ctem_case import OPEN_STATES
    from app.models.work_item import WORK_ITEM_OPEN_STATUSES, WorkItem
    from app.services import work_item_case_decision_fold as fold
    from app.services.fleet_health_cards import card_in_hand
    from app.services.organizations import get_primary

    now = now or datetime.now(UTC)
    read = read or read_card_entities
    counts: dict[str, Any] = {name: 0 for name in COUNT_KEYS}
    unresolved: list[str] = []
    reasons: dict[str, int] = {}
    primary = await get_primary(db)
    organization_id = getattr(primary, "id", None)
    cards = (
        (
            await db.execute(
                # #5122: every open desk card, an agent-owned one included: a card on a threat sits on that
                # threat's case whoever owns it (it is only linked, never folded or ended, while no person waits).
                select(WorkItem)
                .where(
                    WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES),
                    WorkItem.correlation_key.like(f"{DESK_KEY_PREFIX}%"),
                )
                .order_by(WorkItem.created_at.asc())
            )
        )
        .scalars()
        .all()
    )
    for item in cards:
        card = card_of_key(item.correlation_key)
        if card is None or card_in_hand(item):
            continue
        waits = fold.waits_for_a_person(
            needs_human=item.needs_human, owner_agent_id=item.owner_agent_id, status=item.status, due_at=item.due_at
        )
        if (
            linked_case(item.payload) is None
            and _unresolvable_reason(item.payload)
            and not stamped_no_threat(item.payload, card)
        ):
            # #5074: recorded unresolvable by this version: its entities cannot exist any more.
            # #5236: a no-threat draft or rule stamped before #5138 is read again for its subject case.
            counts["unresolvable"] += 1
            continue
        case = None
        known = linked_case(item.payload)
        if known is not None:
            from app.models.ctem_case import CtemCase

            case = await db.get(CtemCase, known)
        if case is None:
            case = await case_of_card(db, organization_id, card)
        if case is None:
            # Slice 3: a hunt signal the gate parked with no case opens or joins it now.
            case = await open_parked_hunt_case(db, organization_id, card, now)
            if case is not None:
                counts["opened"] += 1
        if case is None:
            # #5074: a card filed before the desk recorded signals, through the entities it is about.
            found = await resolve_by_entities(db, organization_id, item, card, now, read)
            case = found.case
            if found.subject and case is not None:
                counts["subject_cases"] += 1
                if isinstance(item.payload, Mapping) and UNRESOLVABLE_KEY in item.payload:
                    # #5236: the pre-#5138 no-threat stamp gives way to the subject case.
                    item.payload = {k: v for k, v in item.payload.items() if k != UNRESOLVABLE_KEY}
            if found.opened:
                counts["opened"] += 1
            elif case is None and found.terminal:
                payload = dict(item.payload) if isinstance(item.payload, Mapping) else {}
                payload[UNRESOLVABLE_KEY] = {"version": UPGRADE_REPAIR_VERSION, "reason": found.reason}
                item.payload = payload
                fold.prepend_note(
                    item,
                    f"No CTEM case at upgrade (#5074): {found.reason}. This card is left "
                    f"{'for a person' if waits else 'to its agent'}; no OpenCTI draft was applied.",
                    now,
                )
                counts["unresolvable"] += 1
                continue
            elif case is None:
                reasons[found.reason] = reasons.get(found.reason, 0) + 1
        if case is None:
            counts["unresolved"] += 1
            unresolved.append(str(item.id))
            continue
        if not waits:
            # #5122: an agent-owned card nobody waits on yet is linked to its case and left to its agent.
            if known != case.id:
                item.payload = with_case(item.payload, case.id)
                fold.prepend_note(item, f"Linked to CTEM case {case.id} (#5122): this card is about its threat.", now)
                counts["agent_owned_linked"] += 1
            continue
        if case.state in OPEN_STATES:
            folded = await fold.fold_into_open_decision(
                db,
                key=item.correlation_key,
                payload=with_case(item.payload, case.id),
                title=item.title,
                description=item.description,
                person=fold.person_of(item),
                now=now,
            )
            if folded is not None:
                item.payload = with_case(item.payload, case.id)
                fold.platform_cancel(
                    item,
                    f"Cancelled at upgrade (#4968): this PIR desk card belongs to CTEM case {case.id}, which already "
                    f"has the open decision {folded.decision_id} for the same person; this card's question is a "
                    "note on it. No OpenCTI draft was applied.",
                    now,
                )
                counts["folded"] += 1
            elif known != case.id:
                item.payload = with_case(item.payload, case.id)
                fold.prepend_note(item, f"Linked to CTEM case {case.id} at upgrade (#4968).", now)
                counts["linked"] += 1
            continue
        noted = isinstance(item.payload, Mapping) and item.payload.get(NOTED_KEY) == str(case.id)
        if case.resolution_kind == "not_relevant" and card.kind == "draft":
            _case_note(db, case, item, "PIR desk card ended at upgrade, the case is not relevant (#4968)", now)
            item.payload = with_case(item.payload, case.id)
            fold.platform_cancel(
                item,
                f"Cancelled at upgrade (#4968): CTEM case {case.id} of this threat was closed not relevant; a second "
                "track on the same threat is not opened. A new fact on the threat reopens the case. No OpenCTI "
                "draft was applied.",
                now,
            )
            counts["cancelled_not_relevant"] += 1
            continue
        if noted:
            continue
        payload = with_case(item.payload, case.id)
        payload[NOTED_KEY] = str(case.id)
        item.payload = payload
        if case.resolution_kind == "not_relevant":
            _case_note(
                db, case, item, "Hunt hits after the not-relevant close: a new fact for a relevance pass (#4968)", now
            )
            fold.prepend_note(
                item,
                f"Linked to CTEM case {case.id} at upgrade (#4968): the case was closed not relevant before these "
                "hits; they are a new fact, so this card stays for a person and the case names it.",
                now,
            )
            counts["kept_new_fact"] += 1
        else:
            _case_note(db, case, item, "PIR desk card still waiting, linked at upgrade (#4968)", now)
            fold.prepend_note(item, f"Linked to CTEM case {case.id} (closed: {case.state}) at upgrade (#4968).", now)
            counts["kept_closed"] += 1
    counts["threat_keys_normalized"] = await normalize_threat_keys(db, organization_id)
    counts["unresolved_ids"] = unresolved[:50]
    counts["unresolved_reasons"] = dict(sorted(reasons.items(), key=lambda kv: -kv[1])[:10])
    return counts


async def normalize_threat_keys(db: Any, organization_id: uuid.UUID | None) -> int:
    """#5088: every case key ``<kind>:threat/<OpenCTI id>`` rewritten ``<kind>:threat/opencti:<id>``; how many cases.

    The key every OpenCTI writer uses since #4953. A case that then shares its key with another is
    merged by the loop's duplicate sweep (one case per fix), never here.
    """
    from app.models.ctem_case import CtemCase
    from app.services.ctem_case_loop import normalized_threat_key

    query = select(CtemCase).where(cast(CtemCase.keys, Text).contains(":threat/"))
    if organization_id is not None:
        query = query.where(CtemCase.organization_id == organization_id)
    changed = 0
    for case in (await db.execute(query)).scalars().all():
        keys = list(dict.fromkeys(normalized_threat_key(k) for k in case.keys or []))
        if keys != list(case.keys or []):
            case.keys = keys
            changed += 1
    return changed


async def _upgrade_done() -> bool:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.get(UPGRADE_MARKER_KEY))
    except Exception as exc:
        logger.warning("PIR desk case fold: marker not read (%s)", format_exception_message(exc))
        return False


async def _mark_upgrade_done() -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
    except Exception as exc:
        logger.warning("PIR desk case fold: marker not written (%s)", format_exception_message(exc))


async def write_last_report(counts: Mapping[str, Any], *, source: str, marker: bool) -> None:
    """#5122: keep the last fold report where agents read it (``get_ctem_pass_outcomes``); never raises."""
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        report = {
            "version": UPGRADE_REPAIR_VERSION,
            "source": source,
            "at": datetime.now(UTC).isoformat(),
            "marker_written": marker,
            "counts": {k: v for k, v in counts.items() if k in COUNT_KEYS},
            "unresolved_ids": list(counts.get("unresolved_ids") or [])[:50],
            "unresolved_reasons": dict(counts.get("unresolved_reasons") or {}),
        }
        await client.set(LAST_REPORT_KEY, json.dumps(report, default=str))
    except Exception as exc:
        logger.warning("PIR desk case fold: report not written (%s)", format_exception_message(exc))


async def last_report() -> dict[str, Any] | None:
    """#5122: the last fold report, with whether this version's marker is written; ``None`` before any pass."""
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        raw = await client.get(LAST_REPORT_KEY)
        if not raw:
            return None
        report = json.loads(raw)
        report["marker_set"] = bool(await client.get(UPGRADE_MARKER_KEY))
        return report if isinstance(report, dict) else None
    except Exception as exc:
        logger.warning("PIR desk case fold: report not read (%s)", format_exception_message(exc))
        return None


async def _fold_once(source: str) -> dict[str, Any]:
    """One locked pass (a session advisory lock: one replica at a time); ``{}`` when another holds it."""
    from app.core.database import async_session

    counts: dict[str, Any] = {}
    async with async_session() as lock_db:
        taken = await lock_db.scalar(text("SELECT pg_try_advisory_lock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        if not taken:
            return counts
        try:
            async with async_session() as db:
                counts = await fold_pir_desk_cards(db)
                await db.commit()
            marker = not counts.get("unresolved")
            if marker:
                await _mark_upgrade_done()
            await write_last_report(counts, source=source, marker=marker)
        finally:
            await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
    return counts


async def run_periodic_pass() -> dict[str, Any]:
    """#5122: the fold once per :data:`PERIODIC_WINDOW_SECONDS` on one replica, after the boot repair too.

    A desk card that starts waiting for a person after the marker is written (an agent-owned card
    turned ``needs_human``), or one filed without its case, is linked at the next window, not only at a
    new repair version. Never raises; answers the counts (``{}`` when the window is taken).
    """
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        if not await client.set(_PERIODIC_KEY, datetime.now(UTC).isoformat(), nx=True, ex=PERIODIC_WINDOW_SECONDS):
            return {}
        counts = await _fold_once("periodic")
        if any(counts.get(k) for k in COUNT_KEYS if k not in ("unresolvable",)):
            logger.info("PIR desk case fold (periodic, #5122): %s", counts)
        return counts
    except Exception as exc:
        logger.error("PIR desk case fold periodic pass not run: %s", format_exception_message(exc))
        return {}


async def run_upgrade_repair() -> dict[str, Any]:
    """#4968: :func:`fold_pir_desk_cards` at boot until a pass leaves no card unresolved.

    One replica at a time (a session advisory lock). The marker is written only after a pass with
    nothing unresolved (a card recorded ``unresolvable`` is terminal and does not hold it, #5074), so
    a card whose case does not exist yet is folded at a later boot. Never
    raises; answers the counts (the fold report, logged).
    """
    counts: dict[str, Any] = {}
    try:
        if await _upgrade_done():
            return counts
        counts = await _fold_once("boot")
        logger.info("PIR desk case fold at upgrade (#4968): %s", counts)
    except Exception as exc:
        logger.error("PIR desk case fold at upgrade not run: %s", format_exception_message(exc))
    return counts


__all__ = [
    "CARD_PREFIXES",
    "CASE_LINK_FIELD",
    "COUNT_KEYS",
    "HUNT_TITLE",
    "LAST_REPORT_KEY",
    "SUBJECT_CASE_KEY",
    "UNRESOLVABLE_KEY",
    "UPGRADE_MARKER_KEY",
    "UPGRADE_REPAIR_VERSION",
    "Card",
    "CaseMatch",
    "Entity",
    "EntityLookup",
    "EntityRead",
    "Resolution",
    "card_of_key",
    "case_matches",
    "case_of_card",
    "case_of_entities",
    "entity_of",
    "fold_pir_desk_cards",
    "ids_in_card",
    "is_container_type",
    "is_threat_type",
    "keyed_on_id",
    "last_report",
    "linked_case",
    "lookup_entity",
    "name_key_tail",
    "open_hunt_case",
    "open_parked_hunt_case",
    "open_subject_case",
    "organization_reader",
    "ranked_threats",
    "read_card_entities",
    "resolve_by_entities",
    "run_periodic_pass",
    "run_upgrade_repair",
    "threat_names",
    "threat_rank",
    "threats_of",
    "with_case",
    "write_last_report",
]
