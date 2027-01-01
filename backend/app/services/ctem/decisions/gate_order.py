# SPDX-License-Identifier: Apache-2.0

"""CTEM Cases: the order in which a case's decisions wait for a person (#1606).

A case moves scoping -> validation -> mobilization. Under human in the loop
each phase that waits is one ``needs_human`` work item keyed by its gate
(``gate_keys.GATE_ITEM_PREFIXES``).

The order of the decisions is the agent's judgement, stated in its persona,
never a refusal (#1675): :func:`mobilize_before_review_warning` answers a
warning when a ``ctem.mobilize`` decision is filed while a
``ctem.analyst_review`` or ``ctem.validation.non_readonly`` decision of the
same case still waits, and the item is written.

Two card-hygiene rules hold at the write, whatever the prompt says, because
they protect what a person reads, not the order of the work:

- :func:`refuse_question_change`: an open gate whose question changes is
  cancelled with a note naming its replacement and filed again, never edited
  in place: the stored decision and the cards already sent keep the question
  they were written for.
- :func:`refuse_run_pointer`: a gate card carries its question, evidence and
  options; it never sends the person to a run, a trace or a transcript.

Autonomous mode files no gate item, so nothing here holds it: the case moves
from phase to phase by itself. Pure checks plus one read of the open items.

One rule holds at the case write (#1954): a gate reaches ``waited`` only
through its decision. :func:`waited_refusal` refuses a ``waited`` gate event
while no open ``needs_human`` decision item keyed for that gate and case
exists (:func:`~app.services.ctem.cases.open_gates.open_gate_item_keys`), so a case never reads "waiting for a
person" with nothing in anyone's Waiting for you list. The same holds for an
agent's bare state move to ``waiting_decision`` (#2782):
:func:`waiting_state_refusal` refuses it while no open decision of the case,
whatever its key, exists.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

from app.services.ctem.cases import case_scoping_origin, decision_titles, open_gates, scoping_verdicts
from app.services.ctem.cases.gate_keys import GATE_ITEM_PREFIXES
from app.services.ctem.core.evidence_requests import pending_asks, request_key
from app.services.ctem.decisions import case_gate_records, decision_retarget, execution_failure_cases
from app.services.ctem.scoping import case_history, case_relevance, settled_relevance

logger = logging.getLogger(__name__)

MOBILIZE = "ctem.mobilize"
#: The decisions a mobilize decision waits behind, for the same case.
MOBILIZE_PREREQUISITES: tuple[str, ...] = ("ctem.analyst_review", "ctem.validation.non_readonly")
_RUN_POINTER = re.compile(
    r"\b(?:see|read|open|check|view|consult|look at|look in|refer to|details in|more in|full detail in)\s+"
    r"(?:the\s+|this\s+|that\s+|its\s+|my\s+)?(?:agent(?:'s)?\s+|assignment\s+|loop\s+|run\s+)?"
    r"(?:run|trace|transcript|logs?|conversation|chat|output)\b",
    re.I,
)


def prerequisite_keys(case_id: str) -> list[str]:
    """The keys of the review and validation decisions a mobilize decision of *case_id* waits behind. Pure."""
    return [prefix + case_id for gate in MOBILIZE_PREREQUISITES for prefix in GATE_ITEM_PREFIXES[gate]]


def waited_refusal(gate: str, case_id: str, open_keys: set[str]) -> str | None:
    """Why a ``waited`` gate event of *case_id* is refused, else ``None``. Pure.

    *open_keys* are the correlation keys of the open ``needs_human`` items of the
    case (:func:`~app.services.ctem.cases.open_gates.open_gate_item_keys`). A gate with keys of its own (every gate of
    the catalog since #2464) needs one of them, so ``decision_filed`` is per gate;
    a gate outside the catalog needs any open ``ctem:`` decision of the case.
    """
    keys = open_gates.waited_item_keys(gate, case_id)
    if keys and any(key in open_keys for key in keys):
        return None
    if not keys and any(key.startswith("ctem:") and key.endswith(case_id) for key in open_keys):
        return None
    named = ", ".join(keys) if keys else f"a ctem: key of the gate ending in {case_id}"
    return (
        f"the gate {gate} waits only on its decision, and no open decision item keyed {named} exists for this "
        "case: file it first with create_work_item (that correlation_key, needs_human true, an ask with its "
        "question, options and recommendation, addressed to the person or team who decides), then write the "
        "gate outcome waited"
    )


def waiting_state_refusal(case_id: str, open_keys: set[str]) -> str | None:
    """Why an agent may not move *case_id* to ``waiting_decision`` without a waited gate (#2782), else ``None``. Pure.

    The case then waits on a decision the page can show: one open ``needs_human``
    item keyed ``ctem:<x>:<case id>`` (*open_keys*, :func:`~app.services.ctem.cases.open_gates.open_gate_item_keys`).
    A person moving the state by hand with a reason is not bound (UX r1 B2 on #1515).
    """
    if any(key.startswith("ctem:") and key.endswith(case_id) for key in open_keys):
        return None
    return (
        f"the case waits only on a decision, and no open decision item of this case exists: file it first with "
        f"create_work_item (correlation_key ctem:, then what it decides, then :{case_id}, for instance "
        f"ctem:evidence:{case_id}; needs_human true, an ask with "
        "its question, options and recommendation, addressed to the person or team who decides), then move the "
        "case to waiting_decision; nothing was written"
    )


#: A case note that says its next step waits on a person (#5873): "waits for a person", "waiting on a decider".
_ANNOUNCED_PERSON_WAIT = re.compile(
    r"\b(?:waits?|waiting)\s+(?:for|on)\s+(?:a|the|one)\s+(?:person|human|decider|approver)\b", re.IGNORECASE
)


def announces_person_wait(note: object) -> bool:
    """Whether a case note says its next step waits on a person (#5873). Pure.

    The caller reads the case's open decision keys only for such a note, so a plain
    note costs no read.
    """
    return isinstance(note, str) and bool(_ANNOUNCED_PERSON_WAIT.search(note))


def announced_wait_warning(note: object, case_id: str, open_keys: set[str]) -> str | None:
    """The warning of a case note announcing a person's decision with no open card (#5873, #7190), else ``None``. Pure.

    A loop run that writes "this waits for a person" and files no decision card may leave the case with
    nobody asked. The note is written as the agent wrote it; the answer says that no open ``needs_human``
    item keyed ``ctem:<x>:<case id>`` exists (*open_keys*, :func:`~app.services.ctem.cases.open_gates.open_gate_item_keys`).
    """
    if not announces_person_wait(note):
        return None
    if any(key.startswith("ctem:") and key.endswith(case_id) for key in open_keys):
        return None
    return (
        "the note is written and says the next step waits for a person, but no decision card of this case is "
        "open, so nobody is asked: when a person has to decide, file one with create_work_item (correlation_key "
        f"ctem:, then what it decides, then :{case_id}, for instance ctem:mobilize:{case_id}; needs_human true)"
    )


def decision_deadline_of(item: Mapping[str, Any]) -> Any:
    """The deadline a decision item's card shows: ``ask.deadline``, else ``due_at`` (#4975).

    One source for the card and ``pending_decisions``: the write already folds an
    earlier ``due_at`` into ``ask.deadline`` (#2924), so the ask's deadline is the
    one the card shows; an ask without one falls back to the due date (#2453).
    """
    ask = item.get("ask")
    return ((ask if isinstance(ask, Mapping) else {}).get("deadline")) or item.get("due_at")


def deadline_passed(deadline: Any, now: datetime | None = None) -> bool:
    """Whether a decision's *deadline* (a datetime or ISO-8601 text) is behind *now* (#5115). Pure.

    The case read surfaces it as ``overdue`` on each pending decision; an unreadable or absent
    deadline is never overdue.
    """
    if deadline in (None, ""):
        return False
    if isinstance(deadline, datetime):
        parsed = deadline
    else:
        try:
            parsed = datetime.fromisoformat(str(deadline).strip().replace("Z", "+00:00"))
        except ValueError:
            return False
    parsed = parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return parsed < (now or datetime.now(UTC))


async def pending_decisions(
    case_id: str, *, user_id: str, state: str | None = None, fixed_version: str | None = None
) -> list[dict[str, Any]]:
    """The open decisions *case_id* waits on that *user_id* may read (#2782), oldest first.

    One ``{work_item_id, key, title, deadline, overdue, filed_for_version, stale}`` per open
    ``needs_human`` item keyed ``ctem:<x>:<case id>``, read with the user's own
    work-item visibility: ``overdue`` true when its deadline passed (#5115),
    ``filed_for_version`` the case's fixed version when the
    decision was filed, ``stale`` true when the case moved to another one since
    (*fixed_version*, #3484). Never raises: an unreadable list answers ``[]``, so a
    case read never fails on it. A case in a closed *state* waits on nobody and
    answers ``[]`` (#3337).
    """
    from app.models.ctem_case import CLOSED_STATES
    from app.services import work_item as work_item_service

    if state in CLOSED_STATES:
        return []

    faults = await _open_execution_faults(case_id, user_id=user_id, fixed_version=fixed_version)
    # #5875 F: a PIR desk hunt draft card is a decision of its hunting case; a filing draft card (or a legacy card
    # with no ``draft_scope``) decides an OpenCTI filing outside any case, so it never counts here.
    pir_cards = await _open_pir_desk_cards(case_id, user_id=user_id, fixed_version=fixed_version)
    faults += [card for card in pir_cards if card.pop("scope", None) == open_gates.PIR_HUNT_SCOPE]
    faults += await _open_detection_gap_cards(case_id, user_id=user_id, fixed_version=fixed_version)
    faults += await _open_rule_change_cards(case_id, user_id=user_id, fixed_version=fixed_version)
    try:
        found = await work_item_service.list_work_items(
            user_id=user_id, correlation_key_prefix="ctem:", search=case_id, open_only=True, limit=50
        )
    except Exception:
        logger.warning("CTEM case pending decisions unreadable; the case read answers without them", exc_info=True)
        found = []
    pending = [*faults] + [
        {
            "work_item_id": item.get("id"),
            "key": item.get("correlation_key"),
            "title": item.get("title"),
            "deadline": decision_deadline_of(item),
            "overdue": deadline_passed(decision_deadline_of(item)),
            **decision_retarget.decision_version(item.get("payload"), fixed_version),
            "_at": item.get("created_at") or "",
        }
        for item in found
        if item.get("needs_human") and str(item.get("correlation_key") or "").endswith(case_id)
    ]
    pending.sort(key=lambda p: str(p.pop("_at")))
    return pending


def _asks(item: Mapping[str, Any], answered: bool) -> bool:
    """Whether a card read by the readers below is listed: waiting for a person, or answered and open (#5740).

    *answered* false (``pending_decisions``) keeps the cards that wait for a person alone; true (the
    case page, ``case_decisions``) also keeps a card answered and not yet done or cancelled: the
    list it reads is ``open_only``, so a finished card is never in it. An open item that waits for
    nobody and stores no answer is an agent's own work, never a decision (#7396).
    """
    if item.get("needs_human"):
        return True
    return answered and decision_titles.stored_answer(item.get("payload")) is not None


#: How an answer given by an agent on a person's behalf names it (``decision_delegation.answer_as_delegate``).
_AGENT_ACTOR = "agent "


def _waiting(item: Mapping[str, Any]) -> dict[str, Any]:
    """What the case page says of a listed card (#5740): whether it still waits for a person, and since when.

    A card that no longer waits also says when it was answered and by whom (#7396), as the gate records
    do (``{id, name}``, ``name`` ``None`` for a raw id); ``acted_by`` is who gave the answer on that
    person's behalf, ``None`` when the person answered.
    """
    waiting = bool(item.get("needs_human"))
    answer = (None if waiting else decision_titles.stored_answer(item.get("payload"))) or {}
    actor = str(answer.get("actor") or "").removeprefix(_AGENT_ACTOR).strip()
    return {
        "waiting": waiting,
        "asked_at": item.get("created_at"),
        "answered_at": answer.get("answered_at"),
        "answered_by": case_gate_records.person_of(answer.get("answered_by"), {}),
        "acted_by": case_gate_records.person_of(actor, {}),
    }


#: The most open items of each family of cards a case read lists: the execution faults, then every other.
FAULTS_MAX = 50
CARDS_MAX = 200


async def _open_items(
    prefix: str, limit: int, user_id: str, listed: list[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    """The open items keyed *prefix* that *user_id* reads, newest first; from *listed* when the caller holds them."""
    from app.services import work_item as work_item_service

    if listed is not None:
        return [item for item in listed if str(item.get("correlation_key") or "").startswith(prefix)]
    return await work_item_service.list_work_items(
        user_id=user_id, correlation_key_prefix=prefix, open_only=True, limit=limit
    )


async def _open_execution_faults(
    case_id: str,
    *,
    user_id: str,
    fixed_version: str | None,
    answered: bool = False,
    listed: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """The open OpenAEV execution faults of *case_id* (#4682): its next re-run waits on each.

    Keyed on the injector, never on the case, so the ``ctem:`` read misses them; the case is
    in their payload. Never raises: an unreadable list answers ``[]``. *answered*: :func:`_asks`.
    """
    from app.agents.openaev_detection_desk import EXECUTION_FAILURE_PREFIX

    try:
        found = await _open_items(EXECUTION_FAILURE_PREFIX, FAULTS_MAX, user_id, listed)
    except Exception:
        logger.warning("CTEM case execution faults unreadable; the case read answers without them", exc_info=True)
        return []
    return [
        {
            "work_item_id": item.get("id"),
            "key": item.get("correlation_key"),
            "title": item.get("title"),
            "deadline": decision_deadline_of(item),
            **decision_retarget.decision_version(item.get("payload"), fixed_version),
            # The case's next re-run gate is parked behind it until it is answered fixed or accepted.
            "blocks": "validation",
            **({"family": "execution_fault", **_waiting(item)} if answered else {}),
            "_at": item.get("created_at") or "",
        }
        for item in found
        # One fault on one asset lists every case it hits (#5558).
        if _asks(item, answered)
        and case_id in execution_failure_cases.failure_cases(item.get("correlation_key"), item.get("payload"))
    ]


#: #5088: the namespace of the PIR desk's cards (``opencti_pir_desk.KEY_PREFIX``).
PIR_DESK_PREFIX = "opencti:pir-desk:"


#: #5875: the PIR desk keys that are about one threat by construction (a hunt rule's hits, a threat's follow-up).
_PIR_THREAT_CARD_PREFIXES: tuple[str, ...] = (f"{PIR_DESK_PREFIX}followup:",)
#: #5875: the PIR desk draft approval keys (``opencti_pir_desk.DRAFT_APPROVAL_PREFIX``).
_PIR_DRAFT_CARD_PREFIX = f"{PIR_DESK_PREFIX}approval:draft:"


def pir_card_scope(payload: object, key: object = None) -> str:
    """Whether a PIR desk card is a decision of its case (``hunt``) or outside cases (``filing``), #5875. Pure.

    Read from the card's own ``payload.draft_scope``: ``hunt`` or ``filing`` when it says so. A legacy card
    with no ``draft_scope`` (rule E of #5875, read time, nothing rewritten): a hits or follow-up card
    (*key* under ``opencti:pir-desk:followup:``) is about one threat and stays ``hunt``; a draft card is
    ``hunt`` only when it names exactly one case and exactly one threat (``threat_id`` or a one-entry
    ``threat_ids``), else ``filing``. Anything unreadable answers ``filing``, so no card borrows a case's
    priority, SLA or wait by default. The one place the rule lives: the case read, ``pending_decisions``,
    ``decisions_wait`` and the stall sweep all ask it.
    """
    if not isinstance(payload, Mapping):
        payload = {}
    scope = str(payload.get("draft_scope") or "").strip().lower()
    if scope in (open_gates.PIR_HUNT_SCOPE, open_gates.PIR_FILING_SCOPE):
        return scope
    text = str(key or "").strip()
    if text.startswith(_PIR_THREAT_CARD_PREFIXES):
        return open_gates.PIR_HUNT_SCOPE
    if text.startswith(_PIR_DRAFT_CARD_PREFIX) and _legacy_single_threat(payload):
        return open_gates.PIR_HUNT_SCOPE
    return open_gates.PIR_FILING_SCOPE


def _legacy_single_threat(payload: Mapping[str, Any]) -> bool:
    """A legacy draft card naming exactly one case and exactly one threat (#5875 E). Pure."""
    from app.services.work_item_ctem_case import payload_case_ids

    threats: set[str] = set()
    if payload.get("threat_id"):
        threats.add(str(payload.get("threat_id")).strip().lower())
    listed = payload.get("threat_ids")
    if isinstance(listed, list | tuple):
        threats |= {str(v).strip().lower() for v in listed if v}
    return len(threats) == 1 and len(payload_case_ids(dict(payload))) == 1


async def _open_pir_desk_cards(
    case_id: str,
    *,
    user_id: str,
    fixed_version: str | None,
    answered: bool = False,
    listed: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """The open PIR desk cards waiting for a person that name *case_id* as their case (#5088).

    Keyed on a draft, a rule or an entity, never on the case, so the ``ctem:`` read misses them;
    the cases are their payload ``ctem_case_ids`` / ``ctem_case_id`` (``pir_desk_case_fold``,
    ``opencti_pir_desk``): a draft serving several cases is listed on each of them (#5627).
    #5680: a draft card with no explicit link is listed on the cases it serves without naming
    them (``work_item_ctem_case.derived_cases``: its signal's, its threats'), as its lead reads;
    #5694: those cards are derived together, in one session and a bounded number of queries
    (``work_item_ctem_case.DerivedBatch``), never one session per card.
    Never raises: an unreadable list answers ``[]``.
    """
    from app.services.work_item_ctem_case import DerivedBatch, derived_cases, payload_case_ids

    try:
        found = await _open_items(PIR_DESK_PREFIX, CARDS_MAX, user_id, listed)
    except Exception:
        logger.warning("CTEM case PIR desk cards unreadable; the case read answers without them", exc_info=True)
        return []
    waiting = [item for item in found if _asks(item, answered)]
    batch = DerivedBatch(waiting)
    out: list[dict[str, Any]] = []
    for item in waiting:
        payload = item.get("payload")
        linked = {str(linked_id) for linked_id in payload_case_ids(payload)}
        if not linked:
            derived = await derived_cases(item, batch)
            linked = {str(c) for c in derived.case_ids} if derived is not None else set()
        if case_id.strip().lower() not in linked:
            continue
        out.append(
            {
                "work_item_id": item.get("id"),
                "key": item.get("correlation_key"),
                "title": item.get("title"),
                "deadline": decision_deadline_of(item),
                **decision_retarget.decision_version(payload, fixed_version),
                **({"family": "pir_desk", **_waiting(item)} if answered else {}),
                "scope": pir_card_scope(payload, item.get("correlation_key")),
                "_at": item.get("created_at") or "",
            }
        )
    return out


async def _open_detection_gap_cards(
    case_id: str,
    *,
    user_id: str,
    fixed_version: str | None,
    answered: bool = False,
    listed: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """The open detection desk gap cards waiting for a person that were filed for *case_id* (#5206).

    Keyed ``openaev:detection-desk:gap:<case id>:<asset>:<technique>:<root cause>``, so the
    ``ctem:`` read misses them; the case is their payload ``ctem_case_id``, so an item of another
    case with the same gap is never listed here. Never raises: an unreadable list answers ``[]``.
    """
    from app.agents.openaev_detection_desk import REMEDIATION_PREFIX

    try:
        found = await _open_items(f"{REMEDIATION_PREFIX}{case_id}:", CARDS_MAX, user_id, listed)
    except Exception:
        logger.warning("CTEM case detection gap cards unreadable; the case read answers without them", exc_info=True)
        return []
    out: list[dict[str, Any]] = []
    for item in found:
        payload = item.get("payload")
        linked = str(payload.get("ctem_case_id") or "").strip() if isinstance(payload, dict) else ""
        key = str(item.get("correlation_key") or "")
        if not _asks(item, answered) or linked != case_id or not key.startswith(REMEDIATION_PREFIX):
            continue
        out.append(
            {
                "work_item_id": item.get("id"),
                "key": key,
                "title": item.get("title"),
                "deadline": decision_deadline_of(item),
                "overdue": deadline_passed(decision_deadline_of(item)),
                **decision_retarget.decision_version(payload, fixed_version),
                **({"family": "detection_gap", **_waiting(item)} if answered else {}),
                "_at": item.get("created_at") or "",
            }
        )
    return out


#: #5530: the key of the one production change decision of a detection rule. Keyed on the rule, never on
#: the case, so the ``ctem:<x>:<case id>`` read misses it; the cases it serves are its ``payload.changes``.
PRODUCTION_CHANGE_RULE_PREFIX = "ctem:production-change:rule:"
#: #6052: the one production change decision of an endpoint prevention control, read the same way.
PRODUCTION_CHANGE_CONTROL_PREFIX = "ctem:production-change:control:"


def rule_change_cases(payload: object) -> set[str]:
    """The case ids a rule's production change decision serves (#5530): ``ctem_case_id`` and each ``changes[].case_id``. Pure."""
    if not isinstance(payload, Mapping):
        return set()
    found = {str(payload.get("ctem_case_id") or "").strip()}
    changes = payload.get("changes")
    for change in changes if isinstance(changes, list) else []:
        if isinstance(change, Mapping):
            found.add(str(change.get("case_id") or "").strip())
    found.discard("")
    return found


async def _open_rule_change_cards(
    case_id: str,
    *,
    user_id: str,
    fixed_version: str | None,
    answered: bool = False,
    listed: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """The open production change decisions of a detection rule that list *case_id* among their changes (#5530).

    One decision per rule may serve several cases: it is listed on each case its ``payload.changes``
    names, as the per-case gap card it replaces was (#5206). Never raises: an unreadable list answers ``[]``.
    """

    prefixes = (PRODUCTION_CHANGE_RULE_PREFIX, PRODUCTION_CHANGE_CONTROL_PREFIX)
    found: list[dict[str, Any]] = []
    try:
        for prefix in prefixes:
            found += await _open_items(prefix, CARDS_MAX, user_id, listed)
    except Exception:
        logger.warning("CTEM case rule change decisions unreadable; the case read answers without them", exc_info=True)
        return []
    out: list[dict[str, Any]] = []
    for item in found:
        payload = item.get("payload")
        key = str(item.get("correlation_key") or "")
        if not _asks(item, answered) or not key.startswith(prefixes):
            continue
        if case_id not in rule_change_cases(payload):
            continue
        out.append(
            {
                "work_item_id": item.get("id"),
                "key": key,
                "title": item.get("title"),
                "deadline": decision_deadline_of(item),
                "overdue": deadline_passed(decision_deadline_of(item)),
                **decision_retarget.decision_version(payload, fixed_version),
                **({"family": "rule_change", **_waiting(item)} if answered else {}),
                "_at": item.get("created_at") or "",
            }
        )
    return out


async def case_decisions(
    case_id: str,
    *,
    user_id: str,
    state: str | None = None,
    fixed_version: str | None = None,
    readable: list[uuid.UUID] | None = None,
) -> list[dict[str, Any]]:
    """The open decision cards of *case_id* keyed outside ``ctem:<x>:<case id>`` that *user_id* may read (#5740).

    The three readers of :func:`pending_decisions` whose keys never end in the case id (an execution
    fault, a detection gap card, a rule's production change), plus the PIR desk cards linked to the case,
    with the viewer's own work-item visibility, oldest first. A PIR desk card (family ``pir_desk``) carries
    ``scope`` (:func:`pir_card_scope`, #5875): a ``hunt`` card is a decision of the case; a ``filing`` card
    decides an OpenCTI filing outside cases, so :func:`decisions_wait` never counts it and the case page
    lists it apart as related intelligence, with a link. Each row is a
    :func:`pending_decisions` row plus ``family`` and what :func:`_waiting` says. A card answered and not
    yet done or cancelled stays listed with ``waiting`` false, who answered and when: the case page reads it
    "being applied" until its item finishes. An open item that asked nobody is never listed (#7396). The ``ctem:<x>:<case id>`` cards stay the gate records and ``other_decisions``.
    A case in a closed *state* answers ``[]``. *readable* is ``work_item.readable_workspaces_of`` of the viewer
    when the caller read it already (#6303). Never raises.
    """
    from app.agents.openaev_detection_desk import EXECUTION_FAILURE_PREFIX, REMEDIATION_PREFIX
    from app.models.ctem_case import CLOSED_STATES
    from app.services import work_item as work_item_service

    if state in CLOSED_STATES:
        return []

    # #6303: the five families in one statement, each with its own limit, never one listing and one session each.
    try:
        if readable is None:
            readable = await work_item_service.readable_workspaces_of(user_id)
        listed = await work_item_service.list_open_by_prefix(
            user_id=user_id,
            limits={
                EXECUTION_FAILURE_PREFIX: FAULTS_MAX,
                PIR_DESK_PREFIX: CARDS_MAX,
                f"{REMEDIATION_PREFIX}{case_id}:": CARDS_MAX,
                PRODUCTION_CHANGE_RULE_PREFIX: CARDS_MAX,
                PRODUCTION_CHANGE_CONTROL_PREFIX: CARDS_MAX,
            },
            readable_workspaces=readable,
        )
    except Exception:
        logger.warning("CTEM case decision cards unreadable; the case read answers without them", exc_info=True)
        return []
    asked: dict[str, Any] = {"user_id": user_id, "fixed_version": fixed_version, "answered": True, "listed": listed}
    found = [
        *await _open_execution_faults(case_id, **asked),
        *await _open_pir_desk_cards(case_id, **asked),
        *await _open_detection_gap_cards(case_id, **asked),
        *await _open_rule_change_cards(case_id, **asked),
    ]
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for row in sorted(found, key=lambda r: str(r.get("_at") or "")):
        row.pop("_at", None)
        item_id = str(row.get("work_item_id") or "")
        if item_id and item_id in seen:
            continue
        seen.add(item_id)
        out.append(row)
    return out


def decisions_wait(
    waiting_on: Mapping[str, Any] | None, decisions: list[dict[str, Any]], owner: object = None
) -> dict[str, Any] | None:
    """What a case waits on once its open decision cards are counted (#5740). Pure.

    A gate the case waits on keeps the answer. With no gate waited (*waiting_on* ``None`` or its
    ``gate`` ``None``), the cards of :func:`case_decisions` still waiting for a person, a PIR desk
    filing card excepted (#5875), answer it:
    ``{gate: None, by, since, decisions: N}``, ``since`` the oldest card's ``asked_at``, ``by`` the
    wait's own person, else the case *owner*. No card waiting: *waiting_on* unchanged.
    """
    if waiting_on is not None and waiting_on.get("gate"):
        return dict(waiting_on)
    # #5875: a PIR desk filing card decides an OpenCTI filing outside cases: it never names what the case waits on.
    open_cards = [
        d
        for d in decisions
        if d.get("waiting") and (d.get("family") != "pir_desk" or d.get("scope") == open_gates.PIR_HUNT_SCOPE)
    ]
    if not open_cards:
        return dict(waiting_on) if waiting_on is not None else None
    asked = sorted(str(d.get("asked_at")) for d in open_cards if d.get("asked_at"))
    by = (waiting_on or {}).get("by") or (str(owner) if owner else None)
    return {"gate": None, "by": by, "since": asked[0] if asked else None, "decisions": len(open_cards)}


async def waits_on_gate(db: Any, case: Any) -> bool:
    """Whether *case* waits on a person at an open gate (#4974): ``waiting_decision`` with an open decision item.

    A ticket write reads it before moving the case: a ticket that moves under an open gate never
    takes the case out of ``waiting_decision``. Any other state answers ``False`` with no read.
    """
    if getattr(case, "state", None) != "waiting_decision":
        return False
    return bool(await open_gates.open_gate_item_keys(db, str(case.id)))


def mobilize_blocked_message(waiting: list[str]) -> str:
    """The warning on a mobilize decision filed before its review and validation are answered. Pure."""
    return (
        "this ctem.mobilize decision was filed while the review and validation of its case still wait: "
        f"{', '.join(waiting)}. The person may answer mobilize before knowing what validation proves; "
        "if that was not your intent, cancel it and file it again once they are answered"
    )


async def mobilize_before_review_warning(
    db: Any,
    correlation_key: object,
    needs_human: object,
    *,
    user_id: uuid.UUID | None,
    workspace_id: uuid.UUID | None,
) -> str | None:
    """The warning when a mobilize decision is parked ahead of its review or validation, else ``None``.

    Never a refusal (#1675): the agent decides the order; the item is written.
    """
    if not needs_human:
        return None
    found = open_gates.gate_of(correlation_key)
    if found is None or found[0] != MOBILIZE:
        return None
    from sqlalchemy import or_, select

    from app.models.work_item import WORK_ITEM_OPEN_STATUSES, WorkItem

    scopes = [WorkItem.user_id == user_id] if user_id is not None else []
    if workspace_id is not None:
        scopes.append(WorkItem.workspace_id == workspace_id)
    if not scopes:
        return None
    waiting = (
        (
            await db.execute(
                select(WorkItem.correlation_key).where(
                    WorkItem.correlation_key.in_(prerequisite_keys(found[1])),
                    WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES),
                    WorkItem.needs_human.is_(True),
                    or_(*scopes),
                )
            )
        )
        .scalars()
        .all()
    )
    return mobilize_blocked_message(sorted({str(k) for k in waiting})) if waiting else None


#: An option or context saying another case holds part of the exposure (#2778).
_OTHER_CASE_CLAIM = re.compile(
    r"\b(?:tracked|held|followed|covered|handled|kept)\b[^.\n]{0,60}?\b(?:its own|own|a separate|separate|"
    r"another|a new|new|other|a different|different)\s+case\b",
    re.I,
)
_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)


def claims_other_case(ask: object) -> bool:
    """Whether a gate card says another case tracks part of the exposure. Pure."""
    if not isinstance(ask, Mapping):
        return False
    texts = [ask.get("context")]
    texts += [o.get(f) for o in ask.get("options") or [] if isinstance(o, Mapping) for f in ("label", "effect")]
    return any(isinstance(text, str) and _OTHER_CASE_CLAIM.search(text) for text in texts)


def _case_ids(text: object) -> set[uuid.UUID]:
    return {uuid.UUID(found) for found in _UUID.findall(text)} if isinstance(text, str) else set()


def missing_case_message(subject: str) -> str:
    """The warning on a gate whose key names no case. Pure."""
    return (
        f"this gate's key names the case {subject}, and no such case exists: the decision will not show on any "
        "case page and its answer resumes nothing. Check the case id and file the decision under the right key"
    )


UNCHECKED_CASE_CLAIM_MESSAGE = (
    "this gate card says another case tracks part of the exposure, and no existing case id is cited in "
    "blocked_reason: the platform cannot check that case exists. Cite its id in blocked_reason, or, when "
    "record_ctem_signal was refused or not yet recorded, write the exposure as pending "
    "instead of tracked in a case"
)


async def case_reference_warnings(db: Any, correlation_key: object, ask: object, blocked_reason: object) -> list[str]:
    """What a CTEM gate card states about cases that the platform could not find (#2778). Never a refusal.

    (1) The case the gate key names must exist. (2) A card saying another case
    tracks part of the exposure must cite that case's id in *blocked_reason*
    (the card itself carries no id, #776), and that case must exist. One read of
    ``ctem_cases``; a key that is not a CTEM gate reads nothing.
    """
    found = open_gates.gate_of(correlation_key)
    if found is None:
        return []
    try:
        subject = uuid.UUID(found[1])
    except ValueError:
        subject = None
    claim = claims_other_case(ask)
    cited = _case_ids(blocked_reason) - ({subject} if subject else set())
    wanted = ({subject} if subject else set()) | (cited if claim else set())
    if not wanted:
        return [UNCHECKED_CASE_CLAIM_MESSAGE] if claim else []
    from sqlalchemy import select

    from app.models.ctem_case import CtemCase

    rows = await db.execute(select(CtemCase.id).where(CtemCase.id.in_(sorted(wanted, key=str))))
    existing = {uuid.UUID(str(row)) for row in rows.scalars().all() if row}
    warnings: list[str] = []
    if subject is not None and subject not in existing:
        warnings.append(missing_case_message(found[1]))
    if claim and not (cited & existing):
        warnings.append(UNCHECKED_CASE_CLAIM_MESSAGE)
    return warnings


def _question(ask: object) -> str:
    if not isinstance(ask, Mapping):
        return ""
    return " ".join(str(ask.get("question") or "").split()).casefold()


def refuse_question_change(correlation_key: object, stored_ask: object, new_ask: object, *, waiting: bool) -> None:
    """``ValueError`` when the question of a waiting CTEM gate is changed in place. Pure."""
    if not waiting or open_gates.gate_of(correlation_key) is None:
        return
    before, after = _question(stored_ask), _question(new_ask)
    if before and after and before != after:
        raise ValueError(
            "the question of a waiting CTEM gate is never changed in place: cancel this item with a note "
            "naming its replacement and file the new decision as a new item; nothing was written"
        )


CLOSE_WITHOUT_RETEST = "ctem.close_without_retest"
#: Event kinds that say a case left scoping: a validation ran or was asked, or a remediation started.
PAST_SCOPING_KINDS: frozenset[str] = frozenset(
    {
        "validation",
        "scenario",
        "retest_requested",
        "treatment_plan",
        "ticket",
        "applied_change",
    }
)
#: The statuses a case is still scoped in.
SCOPING_STATES: frozenset[str] = frozenset({"new", "analyzing"})
#: The statuses an open evidence request holds every close gate in: scoping, and the wait it parks the case in.
EVIDENCE_HOLD_STATES: frozenset[str] = SCOPING_STATES | {"waiting_decision"}


def close_at_scoping_refusal(gate: str, state: str | None, kinds: set[str]) -> str | None:
    """Why ``ctem.close_without_retest`` is refused on a case still in scoping (#2798), else ``None``. Pure.

    *kinds* are the event kinds of the case. ``ctem.close_without_retest`` is the end-of-loop close (a case
    past validation or remediation); a case still ``new`` or ``analyzing`` with no validation and no
    remediation event closes as not relevant through ``ctem.scoping.not_relevant``. An answer to a decision
    already filed is never refused (the caller checks only ``waited`` and ``passed_automatically``).
    """
    if gate != CLOSE_WITHOUT_RETEST or (state or "") not in SCOPING_STATES or kinds & PAST_SCOPING_KINDS:
        return None
    return (
        f"the gate {CLOSE_WITHOUT_RETEST} closes a case at the end of the loop (past validation or remediation); "
        "this case is still in discovery or scoping (status new or analyzing). "
        f"Close it as not relevant with the gate {open_gates.SCOPING_GATE} when the scoping "
        "verdict is proven not affected (every relevance factor read); when a fact could not be read, record an "
        "evidence request on the case instead of any close gate. Nothing was changed."
    )


def pending_evidence_requests(events: Iterable[Any]) -> list[dict[str, str | None]]:
    """The case's open evidence requests with a stable id (#6286), oldest first. Pure.

    ``{id, what}`` each: ``id`` the id of the request's newest ``open`` event (``None`` for a row not flushed
    yet), ``what`` its full text, paired as :func:`~app.services.ctem.cases.evidence_requests.open_evidence_requests` pairs them. The case read serves
    them whatever its history page, so an ``answered`` request can name one by its id.
    """
    newest = [asks[-1] for asks in pending_asks(events).values()]
    return [
        {"id": str(event_id) if (event_id := getattr(e, "id", None)) else None, "what": str(e.reason).strip()}
        for e in newest
    ]


#: The shortest refusal prefix an answer may name its request by (#6286); a shorter text is a guess.
EVIDENCE_PREFIX_MIN = 20
#: The shortest id prefix an answer may name its request by (#6286), as a case id prefix (#4245).
EVIDENCE_ID_PREFIX_MIN = 8


def _listed(pending: list[Any]) -> str:
    """Every open request by id and full text (#6286), never cut: the agent copies what it answers from here."""
    return "; ".join(
        f"id {p.get('id') or 'not saved yet'}: {p.get('what') or ''}" if isinstance(p, dict) else str(p)
        for p in pending
    )


def _unmatched_answer(why: str, pending: list[dict[str, str | None]]) -> str:
    if not pending:
        return f"{why}: this case has no open evidence request, so there is nothing to answer"
    return f"{why}; name the request answered by its id (evidence_request.id): {_listed(pending)}"


def answered_evidence_request(events: Iterable[Any], request: dict[str, Any]) -> tuple[str | None, str | None]:
    """The full text of the open request an ``answered`` evidence_request names (#6286), or why it names none. Pure.

    *events* are the case events in any order. ``(what, None)`` when *request* names one open request: by
    ``id`` (its open event's id, or a unique prefix of 8 characters or more), else by its text (case and spaces
    ignored), else by a prefix of that text, such as the one an older refusal quoted (a trailing ellipsis
    ignored, 20 characters or more), when one open request alone starts with it. ``(None, refusal)``
    otherwise: the refusal lists every open request by id and full text, and no orphan answer is written.
    """
    pending = pending_evidence_requests(events)
    wanted_id = str(request.get("id") or "").strip().lower()
    if wanted_id:
        found = [
            p
            for p in pending
            if p["id"]
            and (
                p["id"].lower() == wanted_id
                or (len(wanted_id) >= EVIDENCE_ID_PREFIX_MIN and p["id"].lower().startswith(wanted_id))
            )
        ]
        if len(found) == 1:
            return found[0]["what"], None
        return None, _unmatched_answer(f"no single open evidence request has the id {wanted_id}", pending)
    text = str(request.get("what") or "").strip()
    key = request_key(text)
    exact = [p for p in pending if key and request_key(p["what"] or "") == key]
    if exact:
        return exact[0]["what"], None
    head = request_key(text.removesuffix("\u2026").removesuffix("..."))
    if len(head) >= EVIDENCE_PREFIX_MIN:
        found = [p for p in pending if request_key(p["what"] or "").startswith(head)]
        if len(found) == 1:
            return found[0]["what"], None
        if found:
            return None, _unmatched_answer("the text answered starts more than one open evidence request", pending)
    return None, _unmatched_answer("the text answered matches no open evidence request", pending)


def unconfirmed_exposure(events: Iterable[Any]) -> dict[str, Any] | None:
    """``{score, bar}`` when the case's current scoping verdict is ``unproven`` and its newest relevance record is
    below the bar (#5986), else ``None``. Pure: reads the ``note`` and ``relevance`` events given, the case's own
    before those of a case folded into it (#6450).
    """
    current = case_scoping_origin.current_scoping(events)
    if current is None or scoping_verdicts.scoping_verdict(current[0].reason) != scoping_verdicts.SCOPING_UNPROVEN:
        return None
    records = [
        case_relevance.relevance_of(getattr(r, "evidence", None))
        for r in current[1]
        if getattr(r, "kind", None) == case_relevance.RELEVANCE_KIND
    ]
    records = [r for r in records if r]
    if not records:
        return None
    below, score, bar = settled_relevance.settled_score(records[-1])
    return {"score": score, "bar": bar} if below else None


def unconfirmed_warning(events: Iterable[Any]) -> str | None:
    """The write warning of a change asked on an unconfirmed, below-bar exposure (#5986, #6474), else ``None``. Pure."""
    found = unconfirmed_exposure(events)
    if found is None:
        return None
    return (
        f"Exposure not confirmed on this case: scoping is unproven and relevance is {found['score']}, below the bar "
        f"of {found['bar']}. Written as asked; make sure the reader knows the exposure is not confirmed."
    )


async def unconfirmed_mobilize_warnings(db: Any, correlation_key: object, ask: object) -> list[str]:
    """:func:`unconfirmed_warning` of a ``ctem.mobilize`` card's case. One case events read."""
    found = open_gates.gate_of(correlation_key)
    if found is None or found[0] != MOBILIZE or not isinstance(ask, Mapping):
        return []

    try:
        case_id = uuid.UUID(found[1])
        events = (await case_history.events_of(db, [case_id])).get(case_id, [])
    except Exception:  # the card is written whatever the case read answers
        logger.info("CTEM case events unavailable for %s", found[1], exc_info=True)
        return []
    warning = unconfirmed_warning(events)
    return [warning] if warning else []


def evidence_pending_refusal(gate: str, state: str | None, pending: list[Any]) -> str | None:
    """Why a close at scoping is refused while an evidence request is open (#2798), else ``None``. Pure.

    A case parked on its open request waits for a decision (``case_status.after_evidence_request``):
    the refusal holds there too. *pending* is :func:`pending_evidence_requests` (or texts): every request is
    named by its id and its full text (#6286), never a cut, so the answer can name it.
    """
    if (
        gate not in (open_gates.SCOPING_GATE, CLOSE_WITHOUT_RETEST)
        or (state or "") not in EVIDENCE_HOLD_STATES
        or not pending
    ):
        return None
    return (
        f"this case waits on {len(pending)} open evidence request(s) ({_listed(pending)}); "
        "it goes to no close gate until each is answered: record the fact read with an evidence_request whose "
        "status is answered and whose id names the request, then score again. Nothing was changed."
    )


#: The ending of a phase refusal answered at the decision item's write (#5092): the card never went out.
NOTHING_SENT = "Nothing was written; no card was sent."


async def refuse_close_out_of_phase(db: Any, correlation_key: object, needs_human: object) -> None:
    """``ValueError`` when a close decision is parked on a case its gate write would refuse (#5092).

    :func:`close_at_scoping_refusal` and :func:`evidence_pending_refusal` hold at the gate write
    (``update_ctem_case``); run here too, at the write that parks the ``needs_human`` decision item
    keyed for ``ctem.close_without_retest`` or ``ctem.scoping.not_relevant``, so a card that could
    never be applied is never written nor sent. One read of the case and its history; a key that
    is not one of those two gates, a park that is not a person's decision, or a case that does not
    exist (warned by :func:`case_reference_warnings`) reads or refuses nothing. The gate write keeps
    its own check as the backstop.
    """
    if not needs_human:
        return
    found = open_gates.gate_of(correlation_key)
    if found is None or found[0] not in (CLOSE_WITHOUT_RETEST, open_gates.SCOPING_GATE):
        return
    try:
        case_id = uuid.UUID(found[1])
    except ValueError:
        return
    from sqlalchemy import select

    from app.models.ctem_case import CtemCase

    state = (await db.execute(select(CtemCase.state).where(CtemCase.id == case_id))).scalars().first()
    if state is None:
        return
    events = (await case_history.events_of(db, [case_id])).get(case_id, [])
    refusal = close_at_scoping_refusal(found[0], state, {str(getattr(e, "kind", "")) for e in events})
    refusal = refusal or evidence_pending_refusal(found[0], state, pending_evidence_requests(events))
    if refusal:
        raise ValueError(refusal.removesuffix("Nothing was changed.").rstrip() + " " + NOTHING_SENT)


def refuse_run_pointer(correlation_key: object, ask: object) -> None:
    """``ValueError`` when a CTEM gate card sends the person to a run instead of carrying its evidence. Pure."""
    if open_gates.gate_of(correlation_key) is None or not isinstance(ask, Mapping):
        return
    texts = [ask.get("question"), ask.get("context")]
    texts += [o.get(f) for o in ask.get("options") or [] if isinstance(o, Mapping) for f in ("label", "effect")]
    for text in texts:
        if isinstance(text, str) and _RUN_POINTER.search(text):
            raise ValueError(
                "a CTEM gate card carries its question, evidence and options itself: write the evidence in the "
                "context instead of sending the person to a run, trace or transcript; nothing was written"
            )


__all__ = [
    "CLOSE_WITHOUT_RETEST",
    "EVIDENCE_HOLD_STATES",
    "MOBILIZE",
    "MOBILIZE_PREREQUISITES",
    "NOTHING_SENT",
    "PAST_SCOPING_KINDS",
    "SCOPING_STATES",
    "UNCHECKED_CASE_CLAIM_MESSAGE",
    "answered_evidence_request",
    "case_reference_warnings",
    "claims_other_case",
    "close_at_scoping_refusal",
    "evidence_pending_refusal",
    "missing_case_message",
    "mobilize_before_review_warning",
    "mobilize_blocked_message",
    "pending_decisions",
    "pending_evidence_requests",
    "prerequisite_keys",
    "refuse_close_out_of_phase",
    "refuse_question_change",
    "refuse_run_pointer",
    "rule_change_cases",
    "unconfirmed_exposure",
    "unconfirmed_mobilize_warnings",
    "unconfirmed_warning",
    "waited_refusal",
    "waiting_state_refusal",
]
