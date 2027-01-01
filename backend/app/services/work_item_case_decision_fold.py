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

"""One person, one open decision per CTEM case (#4388).

A case waiting on a person already carries its decision (``ctem:remediation:<case>``,
``ctem:validation:<case>``...). Beside it, two kinds of card asked nothing new and still
landed in "waiting for me":

* the fleet health ``past_due`` advisory about the case's loop item
  (``fleet-health:<fleet>:past_due:<item>``), overdue only because it waits on that very
  decision;
* a card an agent or an assignment files about the case for the same person (an SLA
  briefing, ``sla-brief:<case id>``).

The platform now folds them, whatever writes them:

* :func:`case_of_key`: the case a key names, directly (``work_item_ctem_case.case_id_of``),
  through the item a ``past_due`` card is about, or through a UUID of the key that is a case.
* :func:`waits_for_a_person` / :func:`unowned_dated_clause`: the one definition of a card that
  waits for a person, shared by the fold, the repair and ``work_item._waits_for_person_clause``
  (#4424): a ``needs_human`` card, or an open card with no owner agent and a ``due_at`` (it joins
  the person's queue once due).
* :func:`fold_into_open_decision` (``create_work_item``): a card that waits for a person and is
  not a ``ctem:`` gate, on a case that already has an open decision for the same person, is never
  created; its text lands as a note on that decision and the decision is answered with
  ``folded_into``. The ``ctem:`` gates are the case's own decisions: their grouping (#2451)
  decides them, never this fold.
* :func:`case_decision_waited_on` (``work_item_past_due``, ``fleet_health_signals``): an item
  whose every blocker is an open decision of one open case; its ``work_item.past_due`` carries
  ``waits_on_case_decision`` (the fleet listener leaves it out), the decision gets one note, and
  the weekly check lists no ``past_due`` finding for it.
* :func:`absorb_into_new_decision` (``create_work_item``, #5558): a case decision filed after the
  cards about its case takes them in at its creation, the order the cards and the decision are
  filed in no longer matters.

Which decisions a card folds into (#5558): any open ``needs_human`` ``ctem:`` gate of the case,
found by its key (``ctem:<what>:<case id>``), by its payload (``case_id``, ``ctem_case_id``), or by
the cases a rule's production change decision serves (``ctem:production-change:rule:<rule>``,
``payload.changes``, #5530); the decision for the card's person first, else the case's decision
whoever it is routed to (#5195). A folded card whose technique the decision already judges with
another root cause says so on the decision: the person sees the contradiction, never two cards.

A cancel written here carries :data:`PLATFORM_CANCEL_KEY` in its payload: it is never a
person's cancel under #4312 (``risk_facts.held_decision``, ``ctem_case_stall``).
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import or_, select

from app.core.utils import format_exception_message
from app.services.ctem.core.card_leads import FOLDED_CONTEXT_LEAD, REFILED_LEAD

logger = logging.getLogger(__name__)

#: Payload key of a cancel the platform wrote: never a person's cancel (#4312).
PLATFORM_CANCEL_KEY = "_platform_cancel"
#: Payload key of a decision that already got the "loop item past due" note for a due date.
PAST_DUE_NOTED_KEY = "_case_loop_past_due_noted"
#: What :data:`PLATFORM_CANCEL_KEY` holds on a card the platform cancelled.
UPGRADE_REPAIR_VERSION = "5611-5558-3"
#: The key prefix of a CTEM gate, the case's own decision.
CTEM_GATE_PREFIX = "ctem:"
#: A UUID written in a correlation key.
_UUID_IN_KEY = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
#: Text cap of a folded card's note.
NOTE_CAP = 1500
#: Payload key of a decision: the keys of the cards already folded into it, one note per key.
FOLDED_KEYS_KEY = "_folded_card_keys"
#: How many folded keys a decision remembers.
FOLDED_KEYS_CAP = 50
#: Payload key of a decision: the whole drafted text of each card folded into it (#5558), one entry per key.
FOLDED_ARTEFACTS_KEY = "folded_artefacts"
#: Most characters one folded artefact keeps: a drafted rule is never cut below it.
ARTEFACT_CAP = 20000
#: Ends a Full context cut at its cap, so a draft shown cut on the card is never read as whole.
FULL_CONTEXT_CUT_MARKER = f"\n[truncated, whole text in this decision's payload {FOLDED_ARTEFACTS_KEY}]"
#: The payload fields of a folded card that carry a drafted artefact or what it is about, copied whole.
_ARTEFACT_FIELDS: tuple[str, ...] = (
    "technique",
    "root_cause",
    "rule_language",
    "rule_draft",
    "approved_artefact",
    "ctem_case_id",
    "case_id",
    "asset_id",
)
#: The fields of a folded artefact that make it a drafted change of its own, re-filed when its host
#: decision ends without deciding it (#5611); an entry with none of them (an SLA briefing, a past-due
#: advisory, a re-run card's text) asked nothing new and is only kept.
_CHANGE_FIELDS: tuple[str, ...] = ("technique", "rule_draft", "approved_artefact")
#: Payload key of an ended decision: the folded keys already re-filed or settled, once per key (#5611).
FOLDED_SETTLED_KEY = "folded_settled"
#: Payload key of a re-filed card: the decision it was folded into (#5611).
REFILED_FROM_KEY = "refiled_from_decision"
#: Field of a folded artefact: the card's own ask (question, options with effects, recommendation), so a
#: re-filed card asks what the card asked (#5741), never a generic Apply / Decline.
ARTEFACT_ASK_FIELD = "ask"
#: Field of a folded artefact: the card's own payload (control, scope, remediation, missing...), compact (#5741).
ARTEFACT_PAYLOAD_FIELD = "card_payload"
#: Most characters the card's payload keeps on its artefact; a larger one keeps its drafted fields alone.
ARTEFACT_PAYLOAD_CAP = 8000
#: Payload keys of a card that are the platform's bookkeeping, never copied to its artefact or re-filed card.
_INTERNAL_PAYLOAD_KEYS: frozenset[str] = frozenset(
    {"answer", "_dispatch_attempts", "folded_artefacts", "_folded_card_keys", "folded_settled", "_platform_cancel"}
)
#: The payload field of a grouped gap card holding its other techniques' rules (``decision_artifacts.RULE_DRAFTS_KEY``).
_RULE_DRAFTS_FIELD = "rule_drafts"
#: The rule texts an artefact carries whole as its own fields (#6542): left out of its compact payload, so a
#: long rule never makes the card's control, scope or remediation drop at :data:`ARTEFACT_PAYLOAD_CAP`.
_RULE_TEXT_FIELDS: frozenset[str] = frozenset({"rule_draft", _RULE_DRAFTS_FIELD})
#: The answers of a detection gap that applied its change on the case (``record_ctem_case_detection_gap``
#: action answer): a folded draft of the same change is covered, never asked again (#5741).
APPLIED_GAP_OUTCOMES: frozenset[str] = frozenset({"done", "apply", "applied", "deploy", "deployed"})
#: The root cause of a gap whose detection fired with nothing blocking it: a person's decision, or a control (#7568).
_NO_RESPONSE = "no_response"
_ASK_CONTEXT_CHARS = 800
#: What opens each folded draft in a Full context: written and read back with this one value.
_FOLDED_DRAFT_LEAD = "Folded draft "
#: The key prefix of the one production change decision of a detection rule (#5530): it names no case.
RULE_CHANGE_PREFIX = "ctem:production-change:rule:"
#: #6052: the one production change decision of an endpoint prevention control; it names no case either.
CONTROL_CHANGE_PREFIX = "ctem:production-change:control:"
#: #6100: the kind of a rule change entry filed for a defect found on that rule (``ctem_cases.RULE_DEFECT``).
RULE_DEFECT_KIND = "rule_defect"
#: #6111: the kind of an entry removing an overlapping detection change. None is filed since #6381; those filed
#: before stay readable and answerable.
OVERLAP_REMOVAL_KIND = "overlap_removal"
#: The change entries that decide their rule alone: no card of the case folds into their decision.
_RULE_ALONE_KINDS: frozenset[str] = frozenset({RULE_DEFECT_KIND, OVERLAP_REMOVAL_KIND})
#: The production change decisions that serve the cases their ``payload.changes`` list.
SHARED_CHANGE_PREFIXES: tuple[str, ...] = (RULE_CHANGE_PREFIX, CONTROL_CHANGE_PREFIX)
#: How many open cards a new case decision takes in at its creation, at most.
ABSORB_CAP = 200


def _uuid(value: object) -> uuid.UUID | None:
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value).strip())
    except (TypeError, ValueError, AttributeError):
        return None


def uuids_in_key(key: object) -> list[uuid.UUID]:
    """The UUIDs *key* holds, in order, each once."""
    if not isinstance(key, str):
        return []
    found: list[uuid.UUID] = []
    for raw in _UUID_IN_KEY.findall(key):
        value = uuid.UUID(raw)
        if value not in found:
            found.append(value)
    return found


def is_ctem_gate(key: object) -> bool:
    """Whether *key* is a CTEM gate key (the case's own decision, never folded)."""
    return isinstance(key, str) and key.startswith(CTEM_GATE_PREFIX)


def never_folded(key: object) -> bool:
    """Whether *key* is a CTEM gate or a card that is its own decision and never folds (#5558). Pure.

    An execution fault holds the case's re-run gate behind it (#4334), and its repair item is the
    fault's own follow-up (#5486).
    """
    from app.agents.openaev_detection_desk import EXECUTION_FAILURE_PREFIX
    from app.services.ctem.validation.execution_failure_link import REPAIR_KEY_PREFIX

    return is_ctem_gate(key) or (isinstance(key, str) and key.startswith((EXECUTION_FAILURE_PREFIX, REPAIR_KEY_PREFIX)))


def unowned_dated_clause(now: datetime | None = None) -> Any:
    """SQL: an open card no owner agent acts on, with a due date (#4424).

    Nobody but its person can act on it, so it waits for that person once due: with *now*, the
    cards already past due (``work_item._waits_for_person_clause``); without, every such card,
    due or not yet (the fold, which acts before the due date).
    """
    from sqlalchemy import and_

    from app.models.work_item import WorkItem

    due = WorkItem.due_at.isnot(None) if now is None else WorkItem.due_at < now
    return and_(WorkItem.owner_agent_id.is_(None), WorkItem.status == "open", due)


def waits_for_a_person_clause() -> Any:
    """SQL twin of :func:`waits_for_a_person`: ``needs_human``, or :func:`unowned_dated_clause`."""
    from sqlalchemy import or_

    from app.models.work_item import WorkItem

    return or_(WorkItem.needs_human.is_(True), unowned_dated_clause())


def waits_for_a_person(*, needs_human: object, owner_agent_id: object, status: object, due_at: object) -> bool:
    """Whether a card waits (or will wait, once due) for its person (#4424).

    The two branches of ``work_item._waits_for_person_clause``: a ``needs_human`` card, or an
    ``open`` card with no owner agent and a ``due_at``. An agent-owned card without
    ``needs_human`` is its agent's work, never folded.
    """
    if needs_human:
        return True
    return owner_agent_id is None and status == "open" and due_at is not None


def person_of(item: Any) -> uuid.UUID | None:
    """The person an item waits for: its recipient, else its user (``WorkItem.waits_for_user_id``)."""
    return getattr(item, "waits_for_user_id", None) or getattr(item, "user_id", None)


def note_line(text_: str, now: datetime) -> str:
    """A platform note, stamped like ``work_item.stamped_note``."""
    from app.services.work_item import stamped_note

    return stamped_note(text_, now)


def prepend_note(item: Any, line: str, now: datetime) -> None:
    """Put *line* on top of *item*'s description, as an ``update_work_item`` note does."""
    stamped = note_line(line, now)
    item.description = f"{stamped}\n\n{item.description}" if item.description else stamped
    item.last_activity_at = now


async def case_of_key(db: Any, key: object, payload: object = None) -> uuid.UUID | None:
    """The CTEM case *key* names, ``None`` for any other item.

    In order: the key itself (``work_item_ctem_case.case_id_of``); a fleet health ``past_due``
    card, through the item it is about; else the first UUID of the key that is a case id
    (``sla-brief:<case id>``).
    """
    from app.models.ctem_case import CtemCase
    from app.models.work_item import WorkItem
    from app.services.fleet_health_cards import PAST_DUE_CARD_SEGMENT, is_past_due_card
    from app.services.work_item_ctem_case import case_id_of

    direct = case_id_of(key, payload)
    if direct is not None:
        return direct
    if not isinstance(key, str):
        return None
    if is_past_due_card(key):
        item_id = _uuid(key.rsplit(PAST_DUE_CARD_SEGMENT, 1)[-1])
        if item_id is not None:
            row = (
                await db.execute(select(WorkItem.correlation_key, WorkItem.payload).where(WorkItem.id == item_id))
            ).first()
            if row is not None:
                found = case_id_of(row[0], row[1])
                if found is not None:
                    return found
    ids = uuids_in_key(key)
    if not ids:
        return None
    known = set((await db.execute(select(CtemCase.id).where(CtemCase.id.in_(ids)))).scalars())
    return next((cid for cid in ids if cid in known), None)


def decision_serves_case(key: object, payload: object, case_id: uuid.UUID) -> bool:
    """Whether the ``ctem:`` gate *key* / *payload* is a decision of *case_id* (#5558). Pure.

    Its key or payload names the case (``work_item_ctem_case.case_id_of``), or it is the production
    change decision of a rule whose ``payload.changes`` serve the case (#5530).
    """
    from app.services.work_item_ctem_case import case_id_of

    if not is_ctem_gate(key):
        return False
    if case_id_of(key, payload) == case_id:
        return True
    if not str(key).startswith(SHARED_CHANGE_PREFIXES) or not isinstance(payload, Mapping):
        return False
    served = {str(payload.get("ctem_case_id") or "").strip()}
    changes = payload.get("changes")
    for change in changes if isinstance(changes, list) else []:
        if isinstance(change, Mapping):
            served.add(str(change.get("case_id") or "").strip())
    return str(case_id) in served


async def open_case_decisions(db: Any, case_id: uuid.UUID) -> list[Any]:
    """The open ``needs_human`` gates of *case_id*, oldest first (#5558: :func:`decision_serves_case`).

    Read by the key (``ctem:<what>:<case id>``), the payload naming the case, and the rule production
    change decisions listing it; a decision naming its case only in its payload is found too.
    """
    from sqlalchemy import String, cast, or_

    from app.models.work_item import WORK_ITEM_OPEN_STATUSES, WorkItem

    rows = (
        (
            await db.execute(
                select(WorkItem)
                .where(
                    WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES),
                    WorkItem.needs_human.is_(True),
                    WorkItem.correlation_key.like(f"{CTEM_GATE_PREFIX}%"),
                    or_(
                        WorkItem.correlation_key.like(f"{CTEM_GATE_PREFIX}%{case_id}"),
                        cast(WorkItem.payload, String).like(f"%{case_id}%"),
                    ),
                )
                .order_by(WorkItem.created_at.asc())
            )
        )
        .scalars()
        .all()
    )
    return [row for row in rows if decision_serves_case(row.correlation_key, row.payload, case_id)]


def pick_decision(decisions: Sequence[Any], person: uuid.UUID | None) -> Any | None:
    """The decision a card folds into: the one for *person* first, else the case's oldest (#5195, #5558). Pure."""
    if not decisions:
        return None
    return next((row for row in decisions if person is not None and person_of(row) == person), decisions[0])


def _judged(payload: object) -> list[tuple[str, str]]:
    """(technique, root cause) pairs a decision's payload judges, its rule ``changes`` included. Pure."""
    if not isinstance(payload, Mapping):
        return []
    entries: list[Mapping[str, Any]] = [payload]
    changes = payload.get("changes")
    entries += [c for c in (changes if isinstance(changes, list) else []) if isinstance(c, Mapping)]
    found: list[tuple[str, str]] = []
    root = str(payload.get("root_cause") or "").strip()
    for entry in entries:
        technique = str(entry.get("technique") or "").strip().upper()
        cause = str(entry.get("root_cause") or root).strip()
        if technique and cause and (technique, cause) not in found:
            found.append((technique, cause))
    return found


def contradiction_line(card_payload: object, decision_payload: object) -> str | None:
    """The line stating that a folded card and its decision judge one technique differently, else ``None``. Pure.

    One verdict per technique (#5558): the detection desk's gap and the case loop's decision may read the
    same simulation differently (detected with no response, or not detected); the person is told on the
    kept decision instead of seeing two cards that disagree.
    """
    if not isinstance(card_payload, Mapping):
        return None
    technique = str(card_payload.get("technique") or "").strip().upper()
    cause = str(card_payload.get("root_cause") or "").strip()
    if not technique or not cause:
        return None
    other = sorted({c for t, c in _judged(decision_payload) if t == technique and c != cause})
    if not other:
        return None
    return (
        f"Contradiction on {technique} (#5558): this decision reads it as {', '.join(other)}, the folded card as "
        f"{cause}. Check the simulation's evidence before deciding."
    )


async def _case_is_open(db: Any, case_id: uuid.UUID) -> bool:
    from app.models.ctem_case import OPEN_STATES, CtemCase

    state = (await db.execute(select(CtemCase.state).where(CtemCase.id == case_id))).scalar_one_or_none()
    return state in OPEN_STATES


@dataclass(frozen=True)
class Fold:
    """The open decision a new card folds into, and the note it gets (``None``: already noted).

    ``title`` and ``status`` are read off the decision row itself, so the answer to the folded
    card names the decision whatever the caller can read (#4931).
    """

    decision_id: uuid.UUID
    note: str | None
    title: str | None = None
    status: str | None = None


def fold_note(title: str | None, description: str | None, key: str | None) -> str:
    """The note a folded card leaves on the open decision: what it would have asked, capped.

    A text cut here is never lost (#5558): the whole of it is in the decision's payload
    :data:`FOLDED_ARTEFACTS_KEY` (:func:`folded_artefact`), and the note says so.
    """
    lead = f"Folded into this decision (#4388): a card about the same case for the same person ({key or 'no key'})"
    body = " ".join(part.strip() for part in (title or "", description or "") if part and part.strip())
    if len(body) > NOTE_CAP:
        body = f"{body[:NOTE_CAP].rstrip()}... (whole text in this decision's payload {FOLDED_ARTEFACTS_KEY})"
    return f"{lead}: {body}" if body else f"{lead}."


def _compact_payload(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """*payload* without the platform's bookkeeping, ``None`` when it does not fit :data:`ARTEFACT_PAYLOAD_CAP`. Pure."""
    import json

    left_out = _INTERNAL_PAYLOAD_KEYS | _RULE_TEXT_FIELDS
    kept = {k: v for k, v in payload.items() if isinstance(k, str) and k not in left_out}
    if not kept:
        return None
    try:
        size = len(json.dumps(kept, default=str))
    except (TypeError, ValueError):
        return None
    return kept if size <= ARTEFACT_PAYLOAD_CAP else None


def folded_artefact(
    key: str, payload: object, title: str | None, description: str | None, ask: object = None
) -> dict[str, Any]:
    """The whole drafted text of a folded card (#5558): its title, description and drafted fields. Pure.

    A folded ``no_rule`` card carries its drafted rule (KQL, SPL...) in its description; a
    ``no_response`` card its response action. The kept decision keeps them by value, so the
    person approves and the delegate applies the exact text (#5453), never a cut note.
    Its own ask and payload are kept too (#5741): a change re-filed later asks what the card asked,
    with the fields it carried.
    """
    entry: dict[str, Any] = {"key": key, "title": str(title or "")[:300], "text": str(description or "")[:ARTEFACT_CAP]}
    if isinstance(payload, Mapping):
        for name in _ARTEFACT_FIELDS:
            value = payload.get(name)
            if value not in (None, "", [], {}):
                entry[name] = value if isinstance(value, int | float | bool) else str(value)[:ARTEFACT_CAP]
        drafts = payload.get(_RULE_DRAFTS_FIELD)
        if isinstance(drafts, list) and drafts:
            entry[_RULE_DRAFTS_FIELD] = list(drafts)
        compact = _compact_payload(payload)
        if compact is not None:
            entry[ARTEFACT_PAYLOAD_FIELD] = compact
    if isinstance(ask, Mapping) and isinstance(ask.get("options"), list) and ask.get("options"):
        entry[ARTEFACT_ASK_FIELD] = dict(ask)
    return entry


def is_refiled(payload: object) -> bool:
    """Whether a card is a folded change the platform already re-filed (#5611): never folded again (#5741). Pure."""
    return isinstance(payload, Mapping) and bool(payload.get(REFILED_FROM_KEY))


def folded_context_line(artefacts: Sequence[Mapping[str, Any]]) -> str | None:
    """The card line naming the drafts a decision also decides (#5558), else ``None``. Pure."""
    if not artefacts:
        return None
    names = []
    for entry in artefacts:
        what = " ".join(str(entry.get(n) or "").strip() for n in ("technique", "root_cause")).strip()
        names.append(what or str(entry.get("title") or entry.get("key") or "a card").strip())
    shown = ", ".join(dict.fromkeys(names))
    count = len(artefacts)
    noun = "folded card" if count == 1 else "folded cards"
    return (
        f"{FOLDED_CONTEXT_LEAD}{count} {noun} ({shown}), each drafted text kept whole on this decision; "
        "a drafted change this answer does not decide is asked again on its own card when it ends (#5611)."
    )


def _without_folded_lines(text_: object) -> list[str]:
    return [part for part in str(text_ or "").split("\n") if not part.startswith(FOLDED_CONTEXT_LEAD)]


def _without_folded_drafts(text_: str) -> str:
    """*text_* up to its first folded draft: a paragraph opened by :data:`_FOLDED_DRAFT_LEAD`."""
    own, _, _ = f"\n\n{text_}".partition(f"\n\n{_FOLDED_DRAFT_LEAD}")
    return own


def _folded_draft_text(entry: Mapping[str, Any]) -> str:
    """What Full context says of one folded entry: a reference line when the card shows it as an artifact (#5742)."""
    from app.services.decision_artifacts import artifact_of, reference_line

    artifact = artifact_of(entry)
    if artifact is not None:
        return reference_line(artifact)
    return str(entry.get("text") or "").strip()


def _card_text(ask: Mapping[str, Any], whole: str) -> str:
    """The text a decision's card context is rebuilt from, without its folded-drafts line (#6517). Pure.

    *whole*, the uncut context, when the visible one was cut out of it: a second fold, or a redrafted
    card, never starts from a text already cut. Else the visible text: what a writer put under Full
    context alone (a moved recommendation, #6185) stays there.
    """
    from app.services.decision_ask import CUT_MARK, compose_context

    def flat(text_: str) -> str:
        return " ".join(text_.split())

    context = str(ask.get("context") or "")
    shown = "\n".join(_without_folded_lines(context)).strip()
    line = next((part for part in context.split("\n") if part.startswith(FOLDED_CONTEXT_LEAD)), "")
    if flat(compose_context(line, whole, _ASK_CONTEXT_CHARS)[0]) == flat(context):
        return whole
    if not flat(whole).startswith(flat(shown.removesuffix(CUT_MARK))):
        return shown
    cut = (
        shown.endswith(CUT_MARK)
        # A context sliced at the cap before #6517, mid-word and unmarked.
        or len(context) >= _ASK_CONTEXT_CHARS
    )
    return whole if cut else shown


def _with_folded_line(ask: object, artefacts: Sequence[Mapping[str, Any]]) -> object:
    """*ask* with its folded-drafts line in the context and the drafts under Full context. Pure.

    The card's context keeps its cap in whole sentences (#6517); ``context_full`` (#2800) carries the
    decision's own whole context with the line, then each folded draft, so the person reads the texts
    they approve.
    """
    from app.services.decision_ask import FULL_CONTEXT_FIELD, MAX_FULL_CONTEXT_CHARS, compose_context

    line = folded_context_line(artefacts)
    if not isinstance(ask, Mapping) or line is None:
        return ask
    unfolded = "\n".join(_without_folded_lines(ask.get(FULL_CONTEXT_FIELD) or ask.get("context")))
    whole = _without_folded_drafts(unfolded).replace(FULL_CONTEXT_CUT_MARKER, "").strip()
    drafts = [f"{_FOLDED_DRAFT_LEAD}{entry.get('key')}:\n{_folded_draft_text(entry)}" for entry in artefacts]
    _, own = compose_context(line, whole, _ASK_CONTEXT_CHARS)
    full = "\n\n".join(p for p in (own, *drafts) if p)
    if len(full) > MAX_FULL_CONTEXT_CHARS:
        # Never a silent cut: the person approving the card is told the shown draft stops here.
        full = full[: MAX_FULL_CONTEXT_CHARS - len(FULL_CONTEXT_CUT_MARKER)] + FULL_CONTEXT_CUT_MARKER
    return {
        **ask,
        "context": compose_context(line, _card_text(ask, whole), _ASK_CONTEXT_CHARS)[0],
        FULL_CONTEXT_FIELD: full,
    }


def keep_artefact(decision: Any, entry: Mapping[str, Any], *, replace: bool = False) -> bool:
    """Record *entry* in *decision*'s :data:`FOLDED_ARTEFACTS_KEY`, once per key; whether it was added.

    *replace*: a key already kept takes *entry* in place (#6051), so a card redrafted while the
    decision is open leaves its current draft on the decision, never the superseded one.
    """
    stored = dict(decision.payload or {})
    kept = [a for a in stored.get(FOLDED_ARTEFACTS_KEY) or [] if isinstance(a, Mapping)]
    if any(a.get("key") == entry.get("key") for a in kept):
        if not replace:
            return False
        kept = [dict(entry) if a.get("key") == entry.get("key") else a for a in kept]
        stored[FOLDED_ARTEFACTS_KEY] = kept
        decision.payload = stored
        decision.ask = _with_folded_line(getattr(decision, "ask", None), kept)
        return False
    kept = [*kept, dict(entry)][-FOLDED_KEYS_CAP:]
    stored[FOLDED_ARTEFACTS_KEY] = kept
    decision.payload = stored
    decision.ask = _with_folded_line(getattr(decision, "ask", None), kept)
    return True


async def fold_into_open_decision(
    db: Any,
    *,
    key: str | None,
    payload: object,
    title: str | None,
    description: str | None,
    person: uuid.UUID | None,
    now: datetime,
    ask: object = None,
) -> Fold | None:
    """Fold a new card that waits for a person into the open decision of its case, ``None`` to create it.

    The caller checks :func:`waits_for_a_person`. Only a card that is not a ``ctem:`` gate, on an open case that already has an open decision
    for *person*. The decision gets the note in the caller's transaction; the caller commits.
    A card re-filed under a key already folded into the decision leaves no second note.
    A card the platform re-filed from an ended decision (#5611) is its own card: it never folds
    into the next decision of the case, so it is never re-filed twice (#5741).
    """
    if not key or never_folded(key) or person is None or is_refiled(payload):
        return None
    case_id = await case_of_key(db, key, payload)
    if case_id is None or not await _case_is_open(db, case_id):
        return None
    # A card that drafts another change than the decision's own is its own card (#5611).
    decisions = [row for row in await open_case_decisions(db, case_id) if decides_card(row.payload, payload)]
    decision = pick_decision(decisions, person)
    if decision is None:
        return None
    if await _refiled_before(db, key, case_id) is not None:
        # Once per case and key (#5741): a key the platform re-filed for this case stays its own card.
        return None
    return note_folded_card(decision, key=key, payload=payload, title=title, description=description, now=now, ask=ask)


def note_folded_card(
    decision: Any,
    *,
    key: str,
    payload: object,
    title: str | None,
    description: str | None,
    now: datetime,
    ask: object = None,
) -> Fold:
    """Write a folded card's note on *decision*, once per key; the contradiction line first when there is one."""
    stored = dict(decision.payload or {})
    folded = [k for k in stored.get(FOLDED_KEYS_KEY) or [] if isinstance(k, str)]
    if key in folded:
        # No second note, but the redrafted card's text and fields replace the superseded ones (#6051).
        keep_artefact(decision, folded_artefact(key, payload, title, description, ask), replace=True)
        return Fold(decision.id, None, getattr(decision, "title", None), getattr(decision, "status", None))
    note = fold_note(title, description, key)
    contradiction = contradiction_line(payload, stored)
    if contradiction:
        note = f"{contradiction} {note}"
    prepend_note(decision, note, now)
    stored[FOLDED_KEYS_KEY] = [*folded, key][-FOLDED_KEYS_CAP:]
    decision.payload = stored
    keep_artefact(decision, folded_artefact(key, payload, title, description, ask))
    return Fold(decision.id, note, getattr(decision, "title", None), getattr(decision, "status", None))


def _lower(value: object) -> str:
    return str(value or "").strip().lower()


def _changes(payload: object) -> list[Mapping[str, Any]]:
    changes = payload.get("changes") if isinstance(payload, Mapping) else None
    return [c for c in changes if isinstance(c, Mapping)] if isinstance(changes, list) else []


def decides_card(decision_payload: object, card_payload: object) -> bool:
    """Whether a decision may take in a card about its case (#5611). Pure.

    A decision whose ``payload.changes`` name the techniques it changes decides those alone: a card
    drafting a change on another technique stays its own card. A card naming no technique, or a
    decision naming none (the case's remediation or validation decision), folds as before (#5558);
    its drafted change is re-filed when the decision ends without deciding it.
    A rule's production change filed for a defect found on that rule (#6100, every change of kind
    ``rule_defect``) decides the rule alone: no card of the case folds into it, nor into the removal of a
    duplicate detection change (#6111, kind ``overlap_removal``).
    """
    changes = _changes(decision_payload)
    if changes and all(_lower(c.get("kind")) in _RULE_ALONE_KINDS for c in changes):
        return False
    technique = _lower(card_payload.get("technique")) if isinstance(card_payload, Mapping) else ""
    if not technique:
        return True
    named = {_lower(c.get("technique")) for c in _changes(decision_payload)} - {""}
    return not named or technique in named


def is_drafted_change(entry: Mapping[str, Any]) -> bool:
    """Whether a folded artefact drafts a change of its own (#5611), not a briefing or advisory. Pure."""
    return any(entry.get(name) not in (None, "", [], {}) for name in _CHANGE_FIELDS)


def covered_by_decision(entry: Mapping[str, Any], decision_payload: object) -> bool:
    """Whether the decision's own change is the folded artefact's change (#5611). Pure.

    Covered: the decision's ``approved_artefact`` is the artefact's own, or one of its ``changes``
    has the artefact's technique, or its parent technique (#6051: ``T1016`` covers ``T1016.001``),
    and root cause (a missing root cause on either side matches).
    Anything else is another change, which the answer to the decision did not decide.
    """
    if not is_drafted_change(entry):
        return True
    own = decision_payload.get("approved_artefact") if isinstance(decision_payload, Mapping) else None
    if own and entry.get("approved_artefact") and str(own).strip() == str(entry["approved_artefact"]).strip():
        return True
    technique, cause = _technique(entry.get("technique")), _lower(entry.get("root_cause"))
    if not technique:
        return False
    for change in _changes(decision_payload):
        if not technique_covers(_technique(change.get("technique")), technique):
            continue
        theirs = _lower(change.get("root_cause"))
        if not cause or not theirs or cause == theirs:
            return True
    return False


def has_folded_artefacts(key: object, payload: object) -> bool:
    """Whether an item is a ``ctem:`` decision holding folded artefacts, the ones to settle at its end. Pure."""
    return is_ctem_gate(key) and isinstance(payload, Mapping) and bool(payload.get(FOLDED_ARTEFACTS_KEY))


def _answer_words(decision: Any) -> str:
    answer = (decision.payload or {}).get("answer") if isinstance(decision.payload, Mapping) else None
    if not isinstance(answer, Mapping):
        return f"ended {decision.status} with no answer recorded"
    said = " ".join(str(answer.get(n) or "").strip() for n in ("option", "label")).strip()
    return f"answered [{said}]" if said else "answered"


@dataclass(frozen=True)
class Applied:
    """A change the case already applied (#5741): its technique, root cause and the evidence that says so.

    ``detection_only``: a detection rule known from its ``applied_change`` alone, which brings no prevention (#7568).
    """

    technique: str
    root_cause: str
    evidence: str
    detection_only: bool = False


def _technique(value: object) -> str:
    from app.services.ctem.cases.case_facts import normalised_technique

    return normalised_technique(str(value or ""))


def technique_covers(applied: str, drafted: str) -> bool:
    """Whether a change on the *applied* technique covers a draft on the *drafted* one (#6051). Pure.

    Both normalised. The same technique covers; a parent technique covers its sub-techniques
    (``T1016`` covers ``T1016.001``); a sub-technique never covers its parent or a sibling.
    """
    if not applied or not drafted:
        return False
    return applied == drafted or drafted.startswith(f"{applied}.")


def applied_cover(entry: Mapping[str, Any], applied: Sequence[Applied]) -> Applied | None:
    """The applied change of the case that is the folded *entry*'s own change, else ``None`` (#5741). Pure.

    Same technique (normalised, ``t1059.001 PowerShell`` is ``T1059.001``) or its parent technique
    (#6051), and same root cause, a missing root cause on either side matching, as
    :func:`covered_by_decision` reads a decision's changes.

    A ``no_response`` draft is the exception (#7568): the detection fired and nothing blocked, so a
    detection rule deployed on the case is what revealed the gap, never its fix. The gap's own
    answer covers it, or an applied production change (a response action on the rule, whose entry
    names no root cause, or a prevention control).
    """
    technique = _technique(entry.get("technique"))
    if not technique or not is_drafted_change(entry):
        return None
    cause = _lower(entry.get("root_cause"))
    for change in applied:
        if not technique_covers(change.technique, technique):
            continue
        if change.detection_only and cause == _NO_RESPONSE:
            continue
        if not cause or not change.root_cause or cause == change.root_cause:
            return change
    return None


def applied_overlaps(entry: Mapping[str, Any], applied: Sequence[Applied]) -> list[Applied]:
    """The applied changes of the case on the *entry*'s technique that do not cover it (#5741). Pure."""
    technique = _technique(entry.get("technique"))
    if not technique:
        return []
    return [a for a in applied if technique_covers(a.technique, technique)]


#: The case event ``update_ctem_case`` writes for a change pushed through an integration (#2061).
APPLIED_CHANGE_EVENT = "applied_change"
#: The ``applied_change`` kind of a deployed detection rule, the one that covers a folded rule draft (#6051).
APPLIED_RULE_KIND = "detection_rule"


async def _applied_rules(db: Any, case_id: uuid.UUID) -> list[Applied]:
    """The detection rules *case_id* recorded with ``update_ctem_case`` ``applied_change`` (#6051), oldest first."""
    from app.models.ctem_case import CtemCaseEvent

    rows = (
        (
            await db.execute(
                select(CtemCaseEvent)
                .where(
                    CtemCaseEvent.case_id == case_id,
                    CtemCaseEvent.kind == APPLIED_CHANGE_EVENT,
                    CtemCaseEvent.to_value == APPLIED_RULE_KIND,
                )
                .order_by(CtemCaseEvent.at.asc())
            )
        )
        .scalars()
        .all()
    )
    found: list[Applied] = []
    for row in rows:
        found.extend(applied_rule_changes(row.reason, row.from_value, row.at))
    return found


def applied_rule_changes(pushed: object, integration: object = None, at: object = None) -> list[Applied]:
    """The applied changes one ``applied_change`` detection rule stands for (#6051). Pure.

    One per distinct ATT&CK technique its pushed text names (``T1016`` and ``T1016.001`` both kept),
    no root cause: :func:`applied_cover` reads it as the fix of any cause but ``no_response``, the
    missing prevention a detection rule never brings (#7568). A pushed text naming no technique
    covers nothing.
    """
    from app.services.ctem.cases.case_facts import normalised_technique

    found = re.findall(r"\bT\d{4}(?:\.\d{3})?\b", str(pushed or ""), re.IGNORECASE)
    techniques = list(dict.fromkeys(normalised_technique(t) for t in found))
    via = str(integration or "").strip()
    when = f" at {at.isoformat() if isinstance(at, datetime) else at}" if at else ""
    evidence = "detection rule applied on the case" + (f" via {via}" if via else "") + when
    return [Applied(technique, "", evidence, detection_only=True) for technique in techniques]


def _applied_answer(payload: object) -> bool:
    answer = payload.get("answer") if isinstance(payload, Mapping) else None
    return isinstance(answer, Mapping) and _lower(answer.get("option")) in APPLIED_GAP_OUTCOMES


async def applied_on_case(db: Any, case_id: uuid.UUID) -> list[Applied]:
    """What the case already applied, read before a folded change is asked again (#5741).

    Three records, no new one: the case's detection gaps answered with an applied outcome
    (``record_ctem_case_detection_gap`` action answer: done, apply, deploy), the rule production
    change decisions (#5530) serving the case that ended done on an apply answer, each change they
    list for the case, and the detection rules the case recorded with ``update_ctem_case``
    ``applied_change`` (#6051), one per ATT&CK technique their pushed text names. Oldest first.
    """
    from sqlalchemy import String, cast

    from app.models.ctem_case import CtemCaseEvent
    from app.models.work_item import WorkItem
    from app.services.ctem.reporting.cases_view import DETECTION_GAP_KIND, detection_gaps_of, rule_title_of

    found: list[Applied] = []
    events = (
        (
            await db.execute(
                select(CtemCaseEvent).where(CtemCaseEvent.case_id == case_id, CtemCaseEvent.kind == DETECTION_GAP_KIND)
            )
        )
        .scalars()
        .all()
    )
    for gap in detection_gaps_of(list(events)):
        answer = gap.get("answer") or {}
        outcome = _lower(answer.get("outcome"))
        technique = _technique(gap.get("technique") or [*str(gap.get("key") or "").split(":"), "", ""][1])
        if outcome not in APPLIED_GAP_OUTCOMES or not technique:
            continue
        rule = rule_title_of(str(gap.get("rule_draft") or ""))
        found.append(
            Applied(
                technique,
                _lower(gap.get("root_cause")),
                f"detection gap {gap.get('key')} answered {outcome}"
                + (f', rule "{rule}"' if rule else "")
                + (f" at {answer.get('at')}" if answer.get("at") else ""),
            )
        )
    found.extend(await _applied_rules(db, case_id))
    rules = (
        (
            await db.execute(
                select(WorkItem).where(
                    WorkItem.status == "done",
                    or_(*(WorkItem.correlation_key.like(f"{p}%") for p in SHARED_CHANGE_PREFIXES)),
                    cast(WorkItem.payload, String).like(f"%{case_id}%"),
                )
            )
        )
        .scalars()
        .all()
    )
    for rule in rules:
        if not decision_serves_case(rule.correlation_key, rule.payload, case_id) or not _applied_answer(rule.payload):
            continue
        name = str(rule.correlation_key).removeprefix(RULE_CHANGE_PREFIX).removeprefix(CONTROL_CHANGE_PREFIX)
        own = str((rule.payload or {}).get("ctem_case_id") or "").strip()
        for change in _changes(rule.payload):
            served = str(change.get("case_id") or own).strip()
            technique = _technique(change.get("technique"))
            if served != str(case_id) or not technique:
                continue
            found.append(
                Applied(
                    technique, _lower(change.get("root_cause")), f"rule change decision {rule.id} (rule {name}) applied"
                )
            )
    return found


#: #6043: the answers of a case's Mobilize decision that approve its change.
MOBILIZE_APPROVING_OPTIONS: frozenset[str] = APPLIED_GAP_OUTCOMES | frozenset(
    {"approve", "approved", "approve_all", "approve_selected", "yes"}
)


def mobilize_change(payload: object) -> dict[str, Any] | None:
    """The detection change an answered Mobilize decision approved (#6043), else ``None``. Pure.

    Approved: its ``payload.answer.option`` is one of :data:`MOBILIZE_APPROVING_OPTIONS`. Its
    techniques are those its ``changes`` and ``technique`` name, else the ids its
    ``approved_artefact`` carries; its asset scope ``asset_id`` (``None``: tenant-wide). A decision
    naming no technique approved no detection change this module can match.
    """
    from app.services.ctem.cases.case_facts import techniques_in

    if not isinstance(payload, Mapping):
        return None
    answer = payload.get("answer")
    if not isinstance(answer, Mapping) or _lower(answer.get("option")) not in MOBILIZE_APPROVING_OPTIONS:
        return None
    named = [payload.get("technique"), *[c.get("technique") for c in _changes(payload)]]
    techniques = techniques_in(named) or techniques_in(payload.get("approved_artefact"))
    if not techniques:
        return None
    return {
        "kind": "approved",
        "techniques": techniques,
        "asset": str(payload.get("asset_id") or "").strip() or None,
        "pushed": str(payload.get("approved_artefact") or "")[:300],
        "at": str(answer.get("at") or "") or None,
    }


async def approved_mobilize_changes(db: Any, case_id: uuid.UUID) -> list[dict[str, Any]]:
    """The detection changes a person approved in *case_id*'s Mobilize decision (#6043), oldest first.

    Read before a detection gap of the case files a card: the change approved there may not be
    deployed yet (the ``applied_change`` event follows its deploy), and a gap recorded in between
    must not ask for a second rule. A cancelled decision approved nothing. Never raises.
    """
    from sqlalchemy import or_

    from app.models.work_item import WorkItem
    from app.services.ctem.ticketing.mobilize_premise import MOBILIZE_PREFIXES

    try:
        rows = (
            (
                await db.execute(
                    select(WorkItem)
                    .where(
                        WorkItem.status != "cancelled",
                        or_(*[WorkItem.correlation_key == f"{p}{case_id}" for p in MOBILIZE_PREFIXES]),
                    )
                    .order_by(WorkItem.created_at.asc())
                )
            )
            .scalars()
            .all()
        )
    except Exception:
        logger.info("CTEM case %s: its Mobilize decisions unreadable", case_id, exc_info=True)
        return []
    found: list[dict[str, Any]] = []
    for row in rows:
        change = mobilize_change(getattr(row, "payload", None))
        if change is not None:
            found.append({**change, "decision_item_id": str(row.id)})
    return found


async def settle_gaps_covered_by_applied(db: Any, case_id: uuid.UUID, *, now: datetime) -> list[Any]:
    """Settle the open ``no_rule`` gap cards of *case_id* a deployed detection change now covers (#6043).

    A gap recorded seconds before the change's ``applied_change`` filed its card "Deploy the drafted
    detection rule?": once the change is recorded, each open desk gap card of the case whose
    technique and asset it covers is cancelled by the platform, naming the change, and the gap is
    answered ``covered`` on the case, so nobody deploys a second rule for it. A card in hand
    (answered, held by a run) is left to its run. The caller commits. Returns the closed cards.
    """
    from app.models.ctem_case import CtemCaseEvent
    from app.models.work_item import WORK_ITEM_OPEN_STATUSES, WorkItem
    from app.services.ctem.cases import case_facts
    from app.services.ctem.cases.detection_gap_merge import GAP_PREFIX
    from app.services.ctem.reporting import cases_view as view_of
    from app.services.fleet_health_cards import card_in_hand

    rows = (
        (
            await db.execute(
                select(WorkItem).where(
                    WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES),
                    WorkItem.correlation_key.like(f"{GAP_PREFIX}{case_id}:%"),
                )
            )
        )
        .scalars()
        .all()
    )
    cards = [r for r in rows if not card_in_hand(r) and _lower((r.payload or {}).get("root_cause")) == "no_rule"]
    if not cards:
        return []
    events = list((await db.execute(select(CtemCaseEvent).where(CtemCaseEvent.case_id == case_id))).scalars().all())
    changes = view_of.applied_detection_changes_of(events)
    gaps = {g["key"]: g for g in view_of.detection_gaps_of(events)}
    closed: list[Any] = []
    for card in cards:
        payload = card.payload or {}
        asset = str(payload.get("asset_id") or "").strip()
        # A fix card may hold several techniques of one asset (#5659): settled only when each is covered.
        named = [t for t in [*(payload.get("techniques") or []), payload.get("technique")] if t]
        techniques = list(dict.fromkeys(case_facts.normalised_technique(str(t)) for t in named))
        per_technique = [view_of.covering_changes(changes, t, asset) for t in techniques]
        if not techniques or not all(per_technique):
            continue
        cover = per_technique[0][-1]
        words = (
            f"the {str(cover.get('kind') or 'change').replace('_', ' ')} deployed via {cover.get('integration')} "
            f"for {', '.join(cover.get('techniques') or [])}"
            + (f" (ids {', '.join(cover.get('ids') or [])})" if cover.get("ids") else "")
        )
        platform_cancel(
            card,
            f"Settled (#6043): the case already deployed {words}; no second rule is deployed for this gap. "
            "Re-test the gap against that change.",
            now,
        )
        for key, gap in gaps.items():
            ends = [f":{t}:no_rule" for t in techniques]
            if gap.get("answer") or not any(key.endswith(e) for e in ends):
                continue
            if asset and not any(key == f"{asset}{e}" for e in ends):
                continue
            db.add(
                CtemCaseEvent(
                    case_id=case_id,
                    actor="system",
                    kind=view_of.DETECTION_GAP_KIND,
                    at=now,
                    from_value=key,
                    to_value=f"answered:{view_of.COVERED_OUTCOME}",
                    reason=f"covered by {words}"[:300],
                )
            )
        closed.append(card)
    return closed


async def settle_gaps_after_applied_change(case_id: object, *, now: datetime | None = None) -> int:
    """Run :func:`settle_gaps_covered_by_applied` in its own session after a change is recorded. Never raises."""
    from app.core.database import async_session

    cid = _uuid(case_id)
    if cid is None:
        return 0
    try:
        async with async_session() as db:
            closed = await settle_gaps_covered_by_applied(db, cid, now=now or datetime.now(UTC))
            await db.commit()
        return len(closed)
    except Exception:
        logger.warning("CTEM case %s: its gap cards covered by an applied change were not settled", cid, exc_info=True)
        return 0


async def settle_refiled_by_applied(db: Any, case_id: uuid.UUID, *, now: datetime) -> list[Any]:
    """Close the open re-filed cards of *case_id* whose change the case has now applied (#5741). The caller commits.

    A decision's apply is recorded on the case after the decision ended (the detection desk records
    the gap answer once the change is deployed), so a folded change re-filed at the end may be
    applied a moment later. Each open card the platform re-filed (#5611) for this case whose
    technique and root cause an applied change covers is cancelled by the platform, naming the
    evidence; a card in hand (answered, held by a run) is left to its run. Returns the closed cards.
    """
    from sqlalchemy import String, cast

    from app.models.work_item import WORK_ITEM_OPEN_STATUSES, WorkItem
    from app.services.fleet_health_cards import card_in_hand

    rows = (
        (
            await db.execute(
                select(WorkItem).where(
                    WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES),
                    cast(WorkItem.payload, String).like(f"%{REFILED_FROM_KEY}%"),
                    cast(WorkItem.payload, String).like(f"%{case_id}%"),
                )
            )
        )
        .scalars()
        .all()
    )
    cards = [
        r
        for r in rows
        if is_refiled(r.payload)
        and not card_in_hand(r)
        and _uuid((r.payload or {}).get("ctem_case_id") or (r.payload or {}).get("case_id")) == case_id
    ]
    if not cards:
        return []
    applied = await applied_on_case(db, case_id)
    closed: list[Any] = []
    for card in cards:
        entry = {**(card.payload or {}), "text": card.description or ""}
        cover = applied_cover(entry, applied)
        if cover is None:
            continue
        platform_cancel(
            card,
            f"Settled (#5741): the case already applied this change ({cover.evidence}); it is not asked again.",
            now,
        )
        closed.append(card)
    return closed


async def settle_refiled_after_answer(case_id: object, *, now: datetime | None = None) -> int:
    """Run :func:`settle_refiled_by_applied` in its own session after a gap answer; how many closed. Never raises."""
    from app.core.database import async_session

    cid = _uuid(case_id)
    if cid is None:
        return 0
    try:
        async with async_session() as db:
            closed = await settle_refiled_by_applied(db, cid, now=now or datetime.now(UTC))
            await db.commit()
        return len(closed)
    except Exception:
        logger.warning("CTEM case %s: its re-filed folded changes were not settled", cid, exc_info=True)
        return 0


async def _refiled_before(db: Any, key: str, case_id: uuid.UUID) -> Any | None:
    """The card the platform already re-filed for *key* on *case_id* (#5741), whatever its status, else ``None``."""
    from sqlalchemy import String, cast

    from app.models.work_item import WorkItem

    rows = (
        (
            await db.execute(
                select(WorkItem)
                .where(
                    WorkItem.correlation_key == key,
                    cast(WorkItem.payload, String).like(f"%{REFILED_FROM_KEY}%"),
                )
                .order_by(WorkItem.created_at.asc())
            )
        )
        .scalars()
        .all()
    )
    for row in rows:
        if not is_refiled(row.payload):
            continue
        named = _uuid((row.payload or {}).get("ctem_case_id") or (row.payload or {}).get("case_id"))
        if named is None or named == case_id:
            return row
    return None


def _overlap_line(overlaps: Sequence[Applied]) -> str:
    if not overlaps:
        return ""
    named = "; ".join(f"{a.evidence} ({' '.join(p for p in (a.technique, a.root_cause) if p)})" for a in overlaps[:5])
    return f" Already applied on this technique on the case: {named}; check the overlap before applying."


def _refiled_ask(
    entry: Mapping[str, Any], decision: Any, said: str, overlaps: Sequence[Applied] = ()
) -> dict[str, Any]:
    """The ask of a re-filed folded change: the card's own ask when the artefact kept it (#5741).

    The question, the options with their effects (an Accept as residual risk included) and the
    recommendation the card was filed with are kept. The card's context is its own, never cut: a
    short line saying why it is asked again (and the changes of the same technique the case already
    applied) follows its subject only when both fit whole (#6099). The provenance naming the source decision
    by id goes to the full context, the blocked reason and the description note, never to the card
    a person reads. An artefact folded before #5741 kept no ask: the generic Apply / Decline ask of #5611.
    """
    from app.services.decision_artifacts import artifact_of, reference_line
    from app.services.decision_ask import FULL_CONTEXT_FIELD, compose_context, fit, fit_sentences, with_full_context

    what = " ".join(str(entry.get(n) or "").strip() for n in ("technique", "root_cause")).strip()
    title = str(entry.get("title") or what or "a folded card").strip()
    artifact = artifact_of(entry)
    # A draft the card shows as an artifact is named by one line, never repeated as text (#5742).
    draft = reference_line(artifact) if artifact is not None else str(entry.get("text") or "").strip()
    where = "shown as an artifact on this card" if artifact is not None else "kept whole under Full context"
    overlap = _overlap_line(overlaps)
    # #6099: the card's lead names no id; the source decision is named in the full context only.
    lead = (
        f"{REFILED_LEAD}{what or title}) was folded into another decision, which {said}; that answer "
        f"did not decide it, so it is asked again here. The drafted text is {where}." + overlap
    )
    provenance = (
        f"Re-filed from decision {decision.id} ({str(decision.title or '')[:120]}), which {said}: that answer "
        "did not decide this drafted change."
    )
    own = entry.get(ARTEFACT_ASK_FIELD)
    if isinstance(own, Mapping) and isinstance(own.get("options"), list) and own.get("options"):
        from app.services.ctem.cases.detection_gap_merge import corrected_gap_ask

        stored = entry.get(ARTEFACT_PAYLOAD_FIELD)
        card = dict(stored) if isinstance(stored, Mapping) else {}
        if artifact is not None:
            # #7546: the rule is kept beside the compact payload; the card must not read as having none.
            card["rule_draft"] = artifact["code"]
        # #6054: a no_response card filed with no drafted control is never asked again recommending Done.
        own = corrected_gap_ask(dict(own), card, entry.get("root_cause"))
        kept = {k: v for k, v in own.items() if k != FULL_CONTEXT_FIELD}
        original = str(own.get(FULL_CONTEXT_FIELD) or own.get("context") or "").strip()
        shown = str(own.get("context") or "").strip()
        if len(lead) + 1 + len(shown) <= _ASK_CONTEXT_CHARS:
            kept["context"], _ = compose_context(lead, shown, _ASK_CONTEXT_CHARS)
        else:
            # The card's own context wins the room: whole sentences, never a raw slice (#6099).
            kept["context"] = fit_sentences(shown, _ASK_CONTEXT_CHARS, lambda _s: False) or fit(
                shown, _ASK_CONTEXT_CHARS
            )
        _, whole = compose_context(lead, original, _ASK_CONTEXT_CHARS, detail=provenance)
        full = "\n\n".join(p for p in (whole, f"Drafted text:\n{draft}" if draft else "") if p)
        return with_full_context(kept, full)
    ask = {
        "question": f"Apply the drafted change of {title}?"[:300],
        "context": fit(lead, _ASK_CONTEXT_CHARS),
        "options": [
            {"key": "done", "label": "Apply the drafted change"},
            {"key": "declined", "label": "Decline it"},
        ],
        "recommendation": "done",
    }
    full = "\n\n".join(p for p in (provenance, lead, f"Drafted text:\n{draft}" if draft else "") if p)
    return with_full_context(ask, full)


async def _refile_as_control_change(
    db: Any,
    key: str,
    payload: dict[str, Any],
    entry: Mapping[str, Any],
    card: Any,
    decision: Any,
    said: str,
    now: datetime,
) -> Any | None:
    """Re-file a folded ``no_response`` change carrying a prevention control as its production change (#6052).

    The change is the decision ``record_ctem_case_detection_gap`` files for that control
    (``ctem:production-change:control:...``, the same key, ask and payload): an open decision of the
    same control is joined (its ``changes`` take this case and gap, one note), else it is created
    for the folded card's person, never a ``needs_human`` gap card under the original key. ``None``
    when the change carries no valid prevention control: the caller re-files the card as before.
    """
    from app.models.work_item import WORK_ITEM_OPEN_STATUSES, WorkItem
    from app.services.builtin_tools.ctem_cases import (
        control_change_decision,
        merge_rule_changes,
        normalize_prevention_change,
        production_change_control_key,
    )

    if _lower(payload.get("root_cause") or entry.get("root_cause")) != _NO_RESPONSE:
        return None
    prevention, _why = normalize_prevention_change(payload.get("prevention_change"))
    control_key = production_change_control_key(prevention) if prevention is not None else ""
    if prevention is None or not control_key:
        return None
    case_id = str(payload.get("ctem_case_id") or payload.get("case_id") or "")
    change: dict[str, Any] = {
        "case_id": case_id,
        "gap": str(payload.get("gap") or key),
        "gap_item_key": key,
        "asset_id": payload.get("asset_id"),
        "technique": payload.get("technique") or entry.get("technique"),
        "root_cause": _NO_RESPONSE,
        "inject_id": payload.get("inject_id"),
        "simulation_id": payload.get("simulation_id"),
        "missing": [str(m) for m in payload.get("missing") or [] if m],
    }
    why = (
        f"Re-filed (#5611, #6052): this endpoint prevention change was folded into decision {decision.id}, which "
        f"{said}; that answer did not decide it, so it is asked again as its production change."
    )
    open_one = (
        (
            await db.execute(
                select(WorkItem)
                .where(WorkItem.correlation_key == control_key, WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES))
                .order_by(WorkItem.created_at.asc())
            )
        )
        .scalars()
        .first()
    )
    if open_one is not None:
        stored = dict(open_one.payload or {})
        changes, _new = merge_rule_changes(stored.get("changes"), change)
        open_one.payload = {**stored, "changes": changes}
        prepend_note(open_one, f"{why} Joined: case {case_id}, gap {change['gap']}.", now)
        open_one.last_activity_at = now
        return open_one
    remediation = str((card.description if card is not None else "") or entry.get("text") or "")
    title, description, control_payload, ask = control_change_decision(
        prevention, change, entry.get("case_title") or None, remediation
    )
    control_payload[REFILED_FROM_KEY] = str(decision.id)
    source = card if card is not None else decision
    new = WorkItem(
        id=uuid.uuid4(),
        user_id=source.user_id,
        is_company_managed=bool(getattr(source, "is_company_managed", False)),
        workspace_id=getattr(source, "workspace_id", None),
        owner_agent_id=source.owner_agent_id,
        created_by_agent_id=getattr(card, "created_by_agent_id", None) if card is not None else None,
        title=title[:500],
        description=f"{note_line(why, now)}\n\n{description}".strip(),
        payload=control_payload,
        status="blocked",
        priority=(card.priority if card is not None else None) or decision.priority or "high",
        correlation_key=control_key,
        needs_human=True,
        waits_for_user_id=(card.waits_for_user_id if card is not None else None) or person_of(decision),
        waits_for_group_ids=getattr(card, "waits_for_group_ids", None) if card is not None else None,
        ask=ask,
        blocked_reason=f"Re-filed from decision {decision.id}: the production change of its control (#6052)"[:2000],
        source="agent",
        last_activity_at=now,
    )
    db.add(new)
    return new


async def _folded_card(db: Any, key: str, decision_id: object) -> Any:
    """The card the platform cancelled when it folded *key* into the decision, else ``None``."""
    from app.models.work_item import WorkItem

    cards = (
        (
            await db.execute(
                select(WorkItem)
                .where(
                    WorkItem.correlation_key == key,
                    WorkItem.status == "cancelled",
                    WorkItem.result.like(f"%{decision_id}%"),
                )
                .order_by(WorkItem.completed_at.desc())
            )
        )
        .scalars()
        .all()
    )
    return next((c for c in cards if is_platform_cancel(c.payload)), None)


async def refile_folded_changes(db: Any, decision: Any, *, now: datetime) -> list[Any]:
    """Re-file the folded changes an ended decision did not decide (#5611); the new cards. The caller commits.

    A card folded into a ``ctem:`` decision (#4388, #5558) keeps its drafted change only in the
    decision's :data:`FOLDED_ARTEFACTS_KEY`; the answer applies the decision's own change. When
    the decision is done or cancelled and its case is still open, each folded drafted change it
    did not cover (:func:`covered_by_decision`) is filed again as its own card: the key it had,
    its drafted text by value, a note naming the decision and its answer. The case gets one note
    listing what the answer decided and what was re-filed. Once per key
    (:data:`FOLDED_SETTLED_KEY`); a key already open as a card is left to it.
    """
    from app.models.work_item import WORK_ITEM_OPEN_STATUSES, WORK_ITEM_TERMINAL_STATUSES, WorkItem

    if decision is None or decision.status not in WORK_ITEM_TERMINAL_STATUSES:
        return []
    if not has_folded_artefacts(decision.correlation_key, decision.payload):
        return []
    stored = dict(decision.payload)
    settled = [k for k in stored.get(FOLDED_SETTLED_KEY) or [] if isinstance(k, str)]
    pending = [
        a
        for a in stored.get(FOLDED_ARTEFACTS_KEY) or []
        if isinstance(a, Mapping) and isinstance(a.get("key"), str) and a["key"] not in settled
    ]
    if not pending:
        return []
    case_id = await case_of_key(db, decision.correlation_key, stored)
    if case_id is None:
        case_id = next(
            (
                _uuid(a.get("ctem_case_id") or a.get("case_id"))
                for a in pending
                if a.get("ctem_case_id") or a.get("case_id")
            ),
            None,
        )
    if case_id is None or not await _case_is_open(db, case_id):
        return []
    said = _answer_words(decision)
    decided: list[str] = []
    applied_lines: list[str] = []
    once: list[str] = []
    refiled: list[Any] = []
    applied: list[Applied] | None = None
    for entry in pending:
        key = entry["key"]
        settled.append(key)
        if covered_by_decision(entry, stored):
            if is_drafted_change(entry):
                decided.append(key)
            continue
        if applied is None:
            applied = await applied_on_case(db, case_id)
        cover = applied_cover(entry, applied)
        if cover is not None:
            # What the case already applied is never asked again (#5741): the folded card, already a
            # platform cancel, says which applied change settled it.
            applied_lines.append(f"{key} ({cover.evidence})")
            folded = await _folded_card(db, key, decision.id)
            if folded is not None:
                prepend_note(
                    folded,
                    f"Settled (#5741): decision {decision.id} {said}; the case already applied this change "
                    f"({cover.evidence}), so it is not asked again.",
                    now,
                )
            continue
        already = (
            await db.execute(
                select(WorkItem.id).where(WorkItem.correlation_key == key, WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES))
            )
        ).first()
        if already is not None:
            continue
        before = await _refiled_before(db, key, case_id)
        if before is not None:
            # Once per case and key (#5741): a change already re-filed for this case is never asked a third time.
            once.append(f"{key} (re-filed before as {before.id})")
            continue
        card = await _folded_card(db, key, decision.id)
        payload = {
            k: v
            for k, v in (card.payload.items() if card is not None and isinstance(card.payload, Mapping) else ())
            if k not in _INTERNAL_PAYLOAD_KEYS
        }
        # The artefact is the current draft (#6051): its fields win over a cancelled card's older ones.
        kept_payload = entry.get(ARTEFACT_PAYLOAD_FIELD)
        for name, value in kept_payload.items() if isinstance(kept_payload, Mapping) else ():
            if name not in _INTERNAL_PAYLOAD_KEYS:
                payload[name] = value
        for name in (*_ARTEFACT_FIELDS, _RULE_DRAFTS_FIELD):
            if name in entry:
                payload[name] = entry[name]
        payload[REFILED_FROM_KEY] = str(decision.id)
        control = await _refile_as_control_change(db, key, payload, entry, card, decision, said, now)
        if control is not None:
            # #6052: an endpoint prevention control comes back as its production change decision, never a card.
            refiled.append(control)
            continue
        note = note_line(
            f"Re-filed (#5611): this drafted change was folded into decision {decision.id}, which {said}; "
            "that answer did not decide it, so it is asked again. Folded is never handled.",
            now,
        )
        text_ = str(entry.get("text") or (card.description if card is not None else "") or "")
        new = WorkItem(
            id=uuid.uuid4(),
            user_id=card.user_id if card is not None else decision.user_id,
            is_company_managed=bool(getattr(card if card is not None else decision, "is_company_managed", False)),
            workspace_id=getattr(card if card is not None else decision, "workspace_id", None),
            owner_agent_id=card.owner_agent_id if card is not None else decision.owner_agent_id,
            created_by_agent_id=getattr(card, "created_by_agent_id", None) if card is not None else None,
            title=str(entry.get("title") or (card.title if card is not None else "") or key)[:500],
            description=f"{note}\n\n{text_}".strip(),
            payload=payload,
            status="blocked",
            priority=(card.priority if card is not None else None) or decision.priority or "high",
            correlation_key=key,
            needs_human=True,
            waits_for_user_id=(card.waits_for_user_id if card is not None else None) or person_of(decision),
            waits_for_group_ids=getattr(card, "waits_for_group_ids", None) if card is not None else None,
            ask=_refiled_ask(entry, decision, said, applied_overlaps(entry, applied)),
            blocked_reason=f"Re-filed from decision {decision.id}: asks its own drafted change (#5611)"[:2000],
            source="agent",
            last_activity_at=now,
        )
        db.add(new)
        refiled.append(new)
    stored[FOLDED_SETTLED_KEY] = settled[-FOLDED_KEYS_CAP:]
    decision.payload = stored
    if decided or refiled or applied_lines or once:
        _case_note(
            db,
            case_id,
            decision,
            f"Folded changes of decision {decision.id}, which {said} (#5611): "
            f"decided by that answer: {', '.join(decided) or 'none'}; "
            + (
                f"already applied on the case, not asked again (#5741): {', '.join(applied_lines)}; "
                if applied_lines
                else ""
            )
            + (f"already re-filed once for the case (#5741): {', '.join(once)}; " if once else "")
            + f"re-filed as their own cards: {', '.join(str(r.correlation_key) for r in refiled) or 'none'}.",
            now,
        )
    await db.flush()
    return refiled


def _case_note(db: Any, case_id: uuid.UUID, decision: Any, reason: str, now: datetime) -> None:
    from app.models.ctem_case import CtemCaseEvent

    db.add(
        CtemCaseEvent(
            case_id=case_id,
            actor="system",
            kind="note",
            at=now,
            issue=None,
            to_value=str(decision.id),
            reason=reason[:4000],
        )
    )


async def publish_refiled(items: Sequence[Any]) -> None:
    """Raise the creation events of re-filed cards after the commit, so their recipients hear them; never raises."""
    if not items:
        return
    from app.services.platform_events import publish_many
    from app.services.work_item import created_events

    try:
        await publish_many([event for item in items for event in created_events(item)])
    except Exception as exc:  # best-effort: the write already landed
        logger.warning("Re-filed folded cards: events not published (%s)", format_exception_message(exc))


async def refile_after_decision(decision_id: object, *, now: datetime | None = None) -> int:
    """Settle the folded changes of the decision *decision_id* that just ended (#5611); how many re-filed.

    Opens and commits its own session; never raises.
    """
    from app.core.database import async_session
    from app.models.work_item import WorkItem

    did = _uuid(decision_id)
    if did is None:
        return 0
    try:
        async with async_session() as db:
            decision = await db.get(WorkItem, did)
            refiled = await refile_folded_changes(db, decision, now=now or datetime.now(UTC))
            await db.commit()
        await publish_refiled(refiled)
        return len(refiled)
    except Exception:
        logger.warning("CTEM decision %s: its folded changes were not settled", did, exc_info=True)
        return 0


async def absorb_into_new_decision(db: Any, decision: Any, *, now: datetime) -> int:
    """Fold the open cards of *decision*'s case into it at its creation (#5558); how many. The caller commits.

    A case decision filed after cards about the same case (a detection gap card, an SLA briefing)
    left them beside it: the fold at create only ran for the card filed second. Each open card that
    waits for a person, is no ``ctem:`` gate and names the case is cancelled by the platform
    (:func:`platform_cancel`, never a person's answer) with its text noted on the new decision.
    A card in hand (answered, or held by a run) is left to its run. A rule's production change
    decision takes in the cards of every case it serves.
    """
    key = getattr(decision, "correlation_key", None)
    if not is_ctem_gate(key) or not getattr(decision, "needs_human", None):
        return 0
    served: list[uuid.UUID] = []
    first = await case_of_key(db, key, decision.payload)
    if first is not None:
        served.append(first)
    changes = decision.payload.get("changes") if isinstance(decision.payload, Mapping) else None
    for change in changes if isinstance(changes, list) else []:
        found = _uuid(change.get("case_id")) if isinstance(change, Mapping) else None
        if found is not None and found not in served:
            served.append(found)
    absorbed = 0
    for case_id in served:
        if await _case_is_open(db, case_id):
            absorbed += await _absorb_case(db, decision, case_id, now)
    return absorbed


async def absorb_joined_case(decision_id: object, case_id: object, *, now: datetime | None = None) -> int:
    """Fold the open cards of *case_id* into the open decision *decision_id* it just joined (#5558); how many.

    A rule's production change decision gains a case when a later gap joins it (``changes``,
    #5530): the cards of that case filed before the join fold then, as they would at the
    decision's creation. Opens and commits its own session; never raises.
    """
    from app.core.database import async_session
    from app.models.work_item import WORK_ITEM_OPEN_STATUSES, WorkItem

    did, cid = _uuid(decision_id), _uuid(case_id)
    if did is None or cid is None:
        return 0
    try:
        async with async_session() as db:
            decision = await db.get(WorkItem, did)
            if (
                decision is None
                or decision.status not in WORK_ITEM_OPEN_STATUSES
                or not decision.needs_human
                or not decision_serves_case(decision.correlation_key, decision.payload, cid)
                or not await _case_is_open(db, cid)
            ):
                return 0
            absorbed = await _absorb_case(db, decision, cid, now or datetime.now(UTC))
            await db.commit()
            return absorbed
    except Exception:
        logger.warning("CTEM decision %s: the cards of joined case %s were not folded", did, cid, exc_info=True)
        return 0


async def _absorb_case(db: Any, decision: Any, case_id: uuid.UUID, now: datetime) -> int:
    """The open cards of *case_id* folded into *decision*; how many (:func:`absorb_into_new_decision`)."""
    from sqlalchemy import String, cast

    from app.models.work_item import WORK_ITEM_OPEN_STATUSES, WorkItem
    from app.services.fleet_health_cards import card_in_hand

    rows = (
        (
            await db.execute(
                select(WorkItem)
                .where(
                    WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES),
                    waits_for_a_person_clause(),
                    WorkItem.correlation_key.isnot(None),
                    ~WorkItem.correlation_key.like(f"{CTEM_GATE_PREFIX}%"),
                    WorkItem.id != decision.id,
                    (
                        WorkItem.correlation_key.like(f"%{case_id}%")
                        | cast(WorkItem.payload, String).like(f"%{case_id}%")
                    ),
                )
                .order_by(WorkItem.created_at.asc())
                .limit(ABSORB_CAP)
            )
        )
        .scalars()
        .all()
    )
    absorbed = 0
    for card in rows:
        if never_folded(card.correlation_key) or card_in_hand(card) or is_refiled(card.payload):
            continue
        if await case_of_key(db, card.correlation_key, card.payload) != case_id:
            continue
        if await _refiled_before(db, card.correlation_key, case_id) is not None:
            continue
        if not decides_card(decision.payload, card.payload):
            continue
        fold = note_folded_card(
            decision,
            key=card.correlation_key,
            payload=card.payload,
            title=card.title,
            description=card.description,
            now=now,
            ask=card.ask,
        )
        platform_cancel(
            card,
            f"Folded (#5558): the case's decision {fold.decision_id} was filed after this card; its text is a note "
            "on that decision, which the person answers once.",
            now,
        )
        absorbed += 1
    return absorbed


async def case_decision_waited_on(db: Any, item: Any) -> Any | None:
    """The open decision *item* waits on alone, else ``None``.

    Every blocker of *item* is an open ``needs_human`` gate of one open case (the case's loop
    item behind its decision): the decision is the case's only owed step, so the item's lateness
    asks nothing of its owner. An item with no blocker, a blocker that is no decision, or
    decisions of several cases, answers ``None``.
    """
    from app.models.work_item import WORK_ITEM_OPEN_STATUSES, WorkItem
    from app.services.work_item_ctem_case import case_id_of

    blocker_ids = [b for b in (_uuid(v) for v in (getattr(item, "blocked_on", None) or [])) if b is not None]
    if not blocker_ids or getattr(item, "blocked_on_refs", None):
        return None
    rows = (await db.execute(select(WorkItem).where(WorkItem.id.in_(blocker_ids)))).scalars().all()
    if len(rows) != len(set(blocker_ids)):
        return None
    cases: set[uuid.UUID] = set()
    for row in rows:
        if row.status not in WORK_ITEM_OPEN_STATUSES or not row.needs_human or not is_ctem_gate(row.correlation_key):
            return None
        case_id = case_id_of(row.correlation_key, row.payload)
        if case_id is None:
            return None
        cases.add(case_id)
    if len(cases) != 1 or not await _case_is_open(db, next(iter(cases))):
        return None
    return min(rows, key=lambda r: r.created_at or datetime.now(UTC))


def past_due_note(item: Any, due_iso: str | None) -> str:
    """The note the waited-on decision gets when the case's loop item crosses its due date."""
    return (
        f"The case's loop item {item.id} is past its due date ({due_iso or 'unknown'}) because it waits on "
        "this decision (#4388); no other card is filed."
    )


def note_past_due_on_decision(decision: Any, item: Any, due_iso: str | None, now: datetime) -> bool:
    """One note per loop item and due date on *decision*; whether it was written."""
    payload = dict(decision.payload or {})
    noted = dict(payload.get(PAST_DUE_NOTED_KEY) or {})
    if noted.get(str(item.id)) == due_iso:
        return False
    noted[str(item.id)] = due_iso
    payload[PAST_DUE_NOTED_KEY] = noted
    decision.payload = payload
    prepend_note(decision, past_due_note(item, due_iso), now)
    return True


async def items_waiting_on_case_decision(db: Any, item_ids: Sequence[object]) -> set[uuid.UUID]:
    """The ids among *item_ids* whose every blocker is an open decision of one open case."""
    from app.models.work_item import WorkItem

    ids = [i for i in (_uuid(v) for v in item_ids) if i is not None]
    if not ids:
        return set()
    rows = (await db.execute(select(WorkItem).where(WorkItem.id.in_(ids), WorkItem.blocked_on.isnot(None)))).scalars()
    out: set[uuid.UUID] = set()
    for row in rows:
        if await case_decision_waited_on(db, row) is not None:
            out.add(row.id)
    return out


def platform_cancel(item: Any, result: str, now: datetime) -> None:
    """Cancel *item* as the platform: ``needs_human`` and ask cleared, never a person's cancel (#4312)."""
    payload = dict(item.payload or {})
    payload[PLATFORM_CANCEL_KEY] = UPGRADE_REPAIR_VERSION
    item.payload = payload
    item.status = "cancelled"
    item.needs_human = None
    item.ask = None
    item.result = result
    item.completed_at = now
    item.last_activity_at = now
    item.claimed_by_agent_id = None
    item.claimed_by_run_id = None
    item.claimed_at = None


def is_platform_cancel(payload: object) -> bool:
    """Whether a cancelled item's *payload* says the platform cancelled it (#4388)."""
    return isinstance(payload, Mapping) and payload.get(PLATFORM_CANCEL_KEY) is not None


__all__ = [
    "PLATFORM_CANCEL_KEY",
    "UPGRADE_REPAIR_VERSION",
    "Applied",
    "Fold",
    "absorb_into_new_decision",
    "absorb_joined_case",
    "applied_cover",
    "applied_on_case",
    "case_decision_waited_on",
    "case_of_key",
    "contradiction_line",
    "covered_by_decision",
    "decides_card",
    "decision_serves_case",
    "fold_into_open_decision",
    "fold_note",
    "has_folded_artefacts",
    "is_ctem_gate",
    "is_platform_cancel",
    "is_refiled",
    "items_waiting_on_case_decision",
    "never_folded",
    "note_folded_card",
    "note_past_due_on_decision",
    "open_case_decisions",
    "person_of",
    "pick_decision",
    "platform_cancel",
    "publish_refiled",
    "refile_after_decision",
    "refile_folded_changes",
    "settle_gaps_after_applied_change",
    "settle_gaps_covered_by_applied",
    "settle_refiled_after_answer",
    "settle_refiled_by_applied",
    "unowned_dated_clause",
    "uuids_in_key",
    "waits_for_a_person",
    "waits_for_a_person_clause",
]
