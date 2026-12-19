# SPDX-License-Identifier: Apache-2.0

"""CTEM Cases: the order in which a case's decisions wait for a person (#1606).

A case moves scoping -> validation -> mobilization. Under human in the loop
each phase that waits is one ``needs_human`` work item keyed by its gate
(``ctem_case_gate_records.GATE_ITEM_PREFIXES``).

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
exists (:func:`open_gate_item_keys`), so a case never reads "waiting for a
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

from app.services.ctem_case_gate_records import GATE_ITEM_PREFIXES

logger = logging.getLogger(__name__)

MOBILIZE = "ctem.mobilize"
#: The decisions a mobilize decision waits behind, for the same case.
MOBILIZE_PREREQUISITES: tuple[str, ...] = ("ctem.analyst_review", "ctem.validation.non_readonly")
#: The gate keys of builtin_agents.CTEM_*_GATE_PREFIXES the case page does not draw.
_EXTRA_GATE_PREFIXES: tuple[str, ...] = ("ctem:f1:launch:",)
_RUN_POINTER = re.compile(
    r"\b(?:see|read|open|check|view|consult|look at|look in|refer to|details in|more in|full detail in)\s+"
    r"(?:the\s+|this\s+|that\s+|its\s+|my\s+)?(?:agent(?:'s)?\s+|assignment\s+|loop\s+|run\s+)?"
    r"(?:run|trace|transcript|logs?|conversation|chat|output)\b",
    re.I,
)


def _key(correlation_key: object) -> str:
    return correlation_key.strip() if isinstance(correlation_key, str) else ""


def gate_of(correlation_key: object) -> tuple[str, str] | None:
    """``(gate key, subject id)`` of a CTEM gate item key, else ``None``. Pure."""
    key = _key(correlation_key)
    for gate, prefixes in GATE_ITEM_PREFIXES.items():
        for prefix in prefixes:
            if key.startswith(prefix) and key[len(prefix) :].strip():
                return gate, key[len(prefix) :].strip()
    for prefix in _EXTRA_GATE_PREFIXES:
        if key.startswith(prefix) and key[len(prefix) :].strip():
            return prefix.rstrip(":"), key[len(prefix) :].strip()
    return None


def prerequisite_keys(case_id: str) -> list[str]:
    """The keys of the review and validation decisions a mobilize decision of *case_id* waits behind. Pure."""
    return [prefix + case_id for gate in MOBILIZE_PREREQUISITES for prefix in GATE_ITEM_PREFIXES[gate]]


#: Keys a gate's decision may also be filed under, past ``GATE_ITEM_PREFIXES`` (the F1 launch key of a validation).
_WAITED_EXTRA_PREFIXES: dict[str, tuple[str, ...]] = {"ctem.validation.non_readonly": _EXTRA_GATE_PREFIXES}


def waited_item_keys(gate: str, case_id: str) -> list[str]:
    """The decision item keys a ``waited`` event of *gate* on *case_id* may rest on; empty: any ``ctem:`` key of the case. Pure."""
    prefixes = (*GATE_ITEM_PREFIXES.get(gate, ()), *_WAITED_EXTRA_PREFIXES.get(gate, ()))
    return [prefix + case_id for prefix in prefixes]


def waited_refusal(gate: str, case_id: str, open_keys: set[str]) -> str | None:
    """Why a ``waited`` gate event of *case_id* is refused, else ``None``. Pure.

    *open_keys* are the correlation keys of the open ``needs_human`` items of the
    case (:func:`open_gate_item_keys`). A gate with keys of its own (every gate of
    the catalog since #2464) needs one of them, so ``decision_filed`` is per gate;
    a gate outside the catalog needs any open ``ctem:`` decision of the case.
    """
    keys = waited_item_keys(gate, case_id)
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
    item keyed ``ctem:<x>:<case id>`` (*open_keys*, :func:`open_gate_item_keys`).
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


def announced_wait_refusal(note: object, case_id: str, open_keys: set[str]) -> str | None:
    """Why an agent's case note announcing a person's decision is refused, else ``None`` (#5873). Pure.

    A loop run that writes "this waits for a person" and files no decision card leaves the
    case with nobody asked: the note is refused until one open ``needs_human`` item keyed
    ``ctem:<x>:<case id>`` exists (*open_keys*, :func:`open_gate_item_keys`), so the run
    files the card or fails visibly, never ends on the prose alone.
    """
    if not announces_person_wait(note):
        return None
    if any(key.startswith("ctem:") and key.endswith(case_id) for key in open_keys):
        return None
    return (
        "the note says the next step waits for a person, and no open decision item of this case exists: file "
        f"it first with create_work_item (correlation_key ctem:, then what it decides, then :{case_id}, for "
        f"instance ctem:mobilize:{case_id}; needs_human true, an ask with its question, options and "
        "recommendation, addressed to the person or team who decides), then write the note; nothing was written"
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
    from app.services.ctem_decision_retarget import decision_version

    if state in CLOSED_STATES:
        return []

    faults = await _open_execution_faults(case_id, user_id=user_id, fixed_version=fixed_version)
    # #5875 F: a PIR desk hunt draft card is a decision of its hunting case; a filing draft card (or a legacy card
    # with no ``draft_scope``) decides an OpenCTI filing outside any case, so it never counts here.
    pir_cards = await _open_pir_desk_cards(case_id, user_id=user_id, fixed_version=fixed_version)
    faults += [card for card in pir_cards if card.pop("scope", None) == PIR_HUNT_SCOPE]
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
            **decision_version(item.get("payload"), fixed_version),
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
    case page, ``ctem_case_decisions``) also keeps a card answered and not yet done or cancelled: the
    list it reads is ``open_only``, so a finished card is never in it.
    """
    return bool(item.get("needs_human")) or answered


def _waiting(item: Mapping[str, Any]) -> dict[str, Any]:
    """``waiting`` and ``asked_at`` of a listed card (#5740): whether it still waits for a person, and since when."""
    return {"waiting": bool(item.get("needs_human")), "asked_at": item.get("created_at")}


async def _open_execution_faults(
    case_id: str, *, user_id: str, fixed_version: str | None, answered: bool = False
) -> list[dict[str, Any]]:
    """The open OpenAEV execution faults of *case_id* (#4682): its next re-run waits on each.

    Keyed on the injector, never on the case, so the ``ctem:`` read misses them; the case is
    in their payload. Never raises: an unreadable list answers ``[]``. *answered*: :func:`_asks`.
    """
    from app.agents.openaev_detection_desk import EXECUTION_FAILURE_PREFIX
    from app.services import work_item as work_item_service
    from app.services.ctem_decision_retarget import decision_version
    from app.services.ctem_execution_failure_link import failure_cases

    try:
        found = await work_item_service.list_work_items(
            user_id=user_id, correlation_key_prefix=EXECUTION_FAILURE_PREFIX, open_only=True, limit=50
        )
    except Exception:
        logger.warning("CTEM case execution faults unreadable; the case read answers without them", exc_info=True)
        return []
    return [
        {
            "work_item_id": item.get("id"),
            "key": item.get("correlation_key"),
            "title": item.get("title"),
            "deadline": decision_deadline_of(item),
            **decision_version(item.get("payload"), fixed_version),
            # The case's next re-run gate is parked behind it until it is answered fixed or accepted.
            "blocks": "validation",
            **({"family": "execution_fault", **_waiting(item)} if answered else {}),
            "_at": item.get("created_at") or "",
        }
        for item in found
        # One fault on one asset lists every case it hits (#5558).
        if case_id in failure_cases(item.get("correlation_key"), item.get("payload"))
    ]


#: #5088: the namespace of the PIR desk's cards (``opencti_pir_desk.KEY_PREFIX``).
PIR_DESK_PREFIX = "opencti:pir-desk:"
#: #5875: the ``draft_scope`` of a PIR desk card about one hunted threat's package: a decision of its case.
PIR_HUNT_SCOPE = "hunt"
#: #5875: any other PIR desk card (a rolling filing draft, a legacy card with no ``draft_scope``): outside cases.
PIR_FILING_SCOPE = "filing"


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
    if scope in (PIR_HUNT_SCOPE, PIR_FILING_SCOPE):
        return scope
    text = str(key or "").strip()
    if text.startswith(_PIR_THREAT_CARD_PREFIXES):
        return PIR_HUNT_SCOPE
    if text.startswith(_PIR_DRAFT_CARD_PREFIX) and _legacy_single_threat(payload):
        return PIR_HUNT_SCOPE
    return PIR_FILING_SCOPE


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
    case_id: str, *, user_id: str, fixed_version: str | None, answered: bool = False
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
    from app.services import work_item as work_item_service
    from app.services.ctem_decision_retarget import decision_version
    from app.services.work_item_ctem_case import DerivedBatch, derived_cases, payload_case_ids

    try:
        found = await work_item_service.list_work_items(
            user_id=user_id, correlation_key_prefix=PIR_DESK_PREFIX, open_only=True, limit=200
        )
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
                **decision_version(payload, fixed_version),
                **({"family": "pir_desk", **_waiting(item)} if answered else {}),
                "scope": pir_card_scope(payload, item.get("correlation_key")),
                "_at": item.get("created_at") or "",
            }
        )
    return out


async def _open_detection_gap_cards(
    case_id: str, *, user_id: str, fixed_version: str | None, answered: bool = False
) -> list[dict[str, Any]]:
    """The open detection desk gap cards waiting for a person that were filed for *case_id* (#5206).

    Keyed ``openaev:detection-desk:gap:<case id>:<asset>:<technique>:<root cause>``, so the
    ``ctem:`` read misses them; the case is their payload ``ctem_case_id``, so an item of another
    case with the same gap is never listed here. Never raises: an unreadable list answers ``[]``.
    """
    from app.agents.openaev_detection_desk import REMEDIATION_PREFIX
    from app.services import work_item as work_item_service
    from app.services.ctem_decision_retarget import decision_version

    try:
        found = await work_item_service.list_work_items(
            user_id=user_id, correlation_key_prefix=f"{REMEDIATION_PREFIX}{case_id}:", open_only=True, limit=200
        )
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
                **decision_version(payload, fixed_version),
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
    case_id: str, *, user_id: str, fixed_version: str | None, answered: bool = False
) -> list[dict[str, Any]]:
    """The open production change decisions of a detection rule that list *case_id* among their changes (#5530).

    One decision per rule may serve several cases: it is listed on each case its ``payload.changes``
    names, as the per-case gap card it replaces was (#5206). Never raises: an unreadable list answers ``[]``.
    """
    from app.services import work_item as work_item_service
    from app.services.ctem_decision_retarget import decision_version

    prefixes = (PRODUCTION_CHANGE_RULE_PREFIX, PRODUCTION_CHANGE_CONTROL_PREFIX)
    found: list[dict[str, Any]] = []
    try:
        for prefix in prefixes:
            found += await work_item_service.list_work_items(
                user_id=user_id, correlation_key_prefix=prefix, open_only=True, limit=200
            )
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
                **decision_version(payload, fixed_version),
                **({"family": "rule_change", **_waiting(item)} if answered else {}),
                "_at": item.get("created_at") or "",
            }
        )
    return out


async def case_decisions(
    case_id: str, *, user_id: str, state: str | None = None, fixed_version: str | None = None
) -> list[dict[str, Any]]:
    """The open decision cards of *case_id* keyed outside ``ctem:<x>:<case id>`` that *user_id* may read (#5740).

    The three readers of :func:`pending_decisions` whose keys never end in the case id (an execution
    fault, a detection gap card, a rule's production change), plus the PIR desk cards linked to the case,
    with the viewer's own work-item visibility, oldest first. A PIR desk card (family ``pir_desk``) carries
    ``scope`` (:func:`pir_card_scope`, #5875): a ``hunt`` card is a decision of the case; a ``filing`` card
    decides an OpenCTI filing outside cases, so :func:`decisions_wait` never counts it and the case page
    lists it apart as related intelligence, with a link. Each row is a
    :func:`pending_decisions` row plus ``family``, ``waiting`` (true while the card waits for a person)
    and ``asked_at``. A card answered and not yet done or cancelled stays listed with ``waiting`` false: the case page reads it "being applied" until
    its item finishes. The ``ctem:<x>:<case id>`` cards stay the gate records and ``other_decisions``.
    A case in a closed *state* answers ``[]``. Never raises.
    """
    from app.models.ctem_case import CLOSED_STATES

    if state in CLOSED_STATES:
        return []
    found = await _open_execution_faults(case_id, user_id=user_id, fixed_version=fixed_version, answered=True)
    found += await _open_pir_desk_cards(case_id, user_id=user_id, fixed_version=fixed_version, answered=True)
    found += await _open_detection_gap_cards(case_id, user_id=user_id, fixed_version=fixed_version, answered=True)
    found += await _open_rule_change_cards(case_id, user_id=user_id, fixed_version=fixed_version, answered=True)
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
        d for d in decisions if d.get("waiting") and (d.get("family") != "pir_desk" or d.get("scope") == PIR_HUNT_SCOPE)
    ]
    if not open_cards:
        return dict(waiting_on) if waiting_on is not None else None
    asked = sorted(str(d.get("asked_at")) for d in open_cards if d.get("asked_at"))
    by = (waiting_on or {}).get("by") or (str(owner) if owner else None)
    return {"gate": None, "by": by, "since": asked[0] if asked else None, "decisions": len(open_cards)}


async def open_gate_item_keys(db: Any, case_id: str) -> set[str]:
    """The correlation keys of the open ``needs_human`` ``ctem:`` items of *case_id*, whoever reads them.

    Read without the viewer's visibility on purpose: it answers whether a decision
    exists (a key, never its content), the same read as the stall sweep
    (``ctem_case_stall._waits_on_someone``).
    """
    from sqlalchemy import or_, select

    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem
    from app.services.ctem_decision_groups import GROUPED_REASON_LEAD
    from app.services.ctem_execution_failure_link import PARKED_REASON_LEAD

    rows = await db.execute(
        select(WorkItem.correlation_key).where(
            # A grouped decision waits on its group's card (#2451), a re-run parked behind its injector
            # fault waits on that card (#4334): each is filed all the same.
            or_(
                WorkItem.needs_human.is_(True),
                WorkItem.blocked_reason.like(f"{GROUPED_REASON_LEAD}%"),
                WorkItem.blocked_reason.like(f"{PARKED_REASON_LEAD}%"),
            ),
            WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES),
            WorkItem.correlation_key.like("ctem:%" + case_id),
        )
    )
    return {str(key) for key in rows.scalars().all() if key}


async def waits_on_gate(db: Any, case: Any) -> bool:
    """Whether *case* waits on a person at an open gate (#4974): ``waiting_decision`` with an open decision item.

    A ticket write reads it before moving the case: a ticket that moves under an open gate never
    takes the case out of ``waiting_decision``. Any other state answers ``False`` with no read.
    """
    if getattr(case, "state", None) != "waiting_decision":
        return False
    return bool(await open_gate_item_keys(db, str(case.id)))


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
    found = gate_of(correlation_key)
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
    found = gate_of(correlation_key)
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
    if not waiting or gate_of(correlation_key) is None:
        return
    before, after = _question(stored_ask), _question(new_ask)
    if before and after and before != after:
        raise ValueError(
            "the question of a waiting CTEM gate is never changed in place: cancel this item with a note "
            "naming its replacement and file the new decision as a new item; nothing was written"
        )


SCOPING_GATE = "ctem.scoping.not_relevant"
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
        f"Close it as not relevant with the gate {SCOPING_GATE} when the scoping "
        "verdict is proven not affected (every relevance factor read); when a fact could not be read, record an "
        "evidence request on the case instead of any close gate. Nothing was changed."
    )


def open_evidence_requests(events: Iterable[Any]) -> list[str]:
    """What the case's open evidence requests ask (#2798), oldest first. Pure.

    *events* are the case events in history order (``kind``, ``to_value``, ``reason``). A request ``open``
    is cleared by a later ``answered`` one naming the same thing (case and spaces ignored).
    """
    pending: dict[str, str] = {}
    for event in (e for e in events if getattr(e, "kind", None) == "evidence_request"):
        what = str(getattr(event, "reason", "") or "").strip()
        key = " ".join(what.lower().split())
        if getattr(event, "to_value", None) == "answered":
            pending.pop(key, None)
        elif key:
            pending[key] = what
    return list(pending.values())


def _evidence_key(what: str) -> str:
    return " ".join(what.lower().split())


def pending_evidence_requests(events: Iterable[Any]) -> list[dict[str, str | None]]:
    """The case's open evidence requests with a stable id (#6286), oldest first. Pure.

    ``{id, what}`` each: ``id`` the id of the request's newest ``open`` event (``None`` for a row not flushed
    yet), ``what`` its full text, paired as :func:`open_evidence_requests` pairs them. The case read serves
    them whatever its history page, so an ``answered`` request can name one by its id.
    """
    pending: dict[str, dict[str, str | None]] = {}
    for event in (e for e in events if getattr(e, "kind", None) == "evidence_request"):
        what = str(getattr(event, "reason", "") or "").strip()
        key = _evidence_key(what)
        if getattr(event, "to_value", None) == "answered":
            pending.pop(key, None)
        elif key:
            event_id = getattr(event, "id", None)
            pending[key] = {"id": str(event_id) if event_id else None, "what": what}
    return list(pending.values())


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

    *events* are the case events in history order. ``(what, None)`` when *request* names one open request: by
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
    key = _evidence_key(text)
    exact = [p for p in pending if key and _evidence_key(p["what"] or "") == key]
    if exact:
        return exact[0]["what"], None
    head = _evidence_key(text.removesuffix("\u2026").removesuffix("..."))
    if len(head) >= EVIDENCE_PREFIX_MIN:
        found = [p for p in pending if _evidence_key(p["what"] or "").startswith(head)]
        if len(found) == 1:
            return found[0]["what"], None
        if found:
            return None, _unmatched_answer("the text answered starts more than one open evidence request", pending)
    return None, _unmatched_answer("the text answered matches no open evidence request", pending)


#: Who answers an evidence request (#4849): a person confirms the fact (the default, a decision owed), an agent of
#: the fleet reads it through a bound integration (a machine read, retried by the loop: no decision owed), or none:
#: no connected source reads it (#4877), so the loop proposes a remediation whose proof a source reads instead.
EVIDENCE_READERS: tuple[str, ...] = ("person", "agent", "none")
#: The ``from_value`` head of an ``evidence_request`` event an agent reads: ``agent|<agent>|<next try ISO>``.
AGENT_READER = "agent"
#: The ``from_value`` head of a request no connected source reads (#4877): ``none|<sources checked>|<remediation>``.
NO_READER = "none"


def _field(value: object, size: int) -> str:
    return " ".join(str(value or "").replace("|", " ").split())[:size]


def evidence_reader_value(
    reader: str,
    agent: str | None = None,
    next_try_at: str | None = None,
    *,
    sources: str | None = None,
    remediation: str | None = None,
) -> str | None:
    """The ``from_value`` an ``evidence_request`` event stores for its reader (#4849); ``None`` for a person. Pure.

    A request no source reads (#4877) stores the sources checked and the remediation proposed, within the column's
    300 characters.
    """
    if reader == NO_READER:
        return f"{NO_READER}|{_field(sources, 120)}|{_field(remediation, 170)}"
    if reader != AGENT_READER:
        return None
    name = _field(agent, 120)
    when = str(next_try_at or "").strip()[:40]
    return f"{AGENT_READER}|{name}|{when}" if (name or when) else AGENT_READER


def evidence_reader(from_value: object) -> dict[str, str | None]:
    """The reader an ``evidence_request`` event's ``from_value`` names (#4849): ``{reader, agent, next_try_at}``. Pure.

    No value (every request written before #4849) is a person, today's behaviour. A request no source reads
    (#4877) also carries ``sources`` (checked) and ``remediation`` (proposed).
    """
    text = str(from_value or "").strip()
    if text.startswith(f"{NO_READER}|"):
        parts = [*text.split("|"), "", ""][1:3]
        return {
            "reader": NO_READER,
            "agent": None,
            "next_try_at": None,
            "sources": parts[0] or None,
            "remediation": parts[1] or None,
        }
    if text != AGENT_READER and not text.startswith(f"{AGENT_READER}|"):
        return {"reader": "person", "agent": None, "next_try_at": None}
    parts = [*text.split("|"), "", ""][1:3]
    return {"reader": AGENT_READER, "agent": parts[0] or None, "next_try_at": parts[1] or None}


def open_evidence_reads(events: Iterable[Any]) -> list[dict[str, str | None]]:
    """The case's open evidence requests with their reader (#4849), oldest first. Pure.

    ``{what, reader, agent, next_try_at}`` each; the newest ``open`` event of a request names its reader, a later
    ``answered`` one clears it, as :func:`open_evidence_requests` pairs them.
    """
    pending: dict[str, dict[str, str | None]] = {}
    for event in (e for e in events if getattr(e, "kind", None) == "evidence_request"):
        what = str(getattr(event, "reason", "") or "").strip()
        key = " ".join(what.lower().split())
        if getattr(event, "to_value", None) == "answered":
            pending.pop(key, None)
        elif key:
            pending.pop(key, None)
            pending[key] = {"what": what, **evidence_reader(getattr(event, "from_value", None))}
    return list(pending.values())


def person_evidence_requests(events: Iterable[Any]) -> list[str]:
    """What the open evidence requests a person answers ask (#4849), oldest first: the ones that park a case. Pure.

    A request no connected source reads (#4877) is never a person's: it goes to a remediation, not a question.
    """
    return [r["what"] or "" for r in open_evidence_reads(events) if r["reader"] not in (AGENT_READER, NO_READER)]


def agent_evidence_wait(events: Iterable[Any]) -> dict[str, Any] | None:
    """The agent read a case waits on (#4849): every open request is an agent read; ``None`` otherwise. Pure.

    ``{what, agent, next_try_at, count}``: the oldest read, its agent and next attempt, and how many reads are open.
    """
    reads = open_evidence_reads(events)
    if not reads or any(r["reader"] != AGENT_READER for r in reads):
        return None
    first = reads[0]
    return {"what": first["what"], "agent": first["agent"], "next_try_at": first["next_try_at"], "count": len(reads)}


def unreadable_evidence(events: Iterable[Any]) -> dict[str, Any] | None:
    """The open requests no connected source reads (#4877), when no person is asked any; ``None`` otherwise. Pure.

    ``{what, sources, remediation, count}``: the oldest such request, the sources checked, the remediation
    proposed and how many are open. A case holding only these waits on its remediation, never on a person.
    """
    reads = open_evidence_reads(events)
    unreadable = [r for r in reads if r["reader"] == NO_READER]
    if not unreadable or any(r["reader"] not in (AGENT_READER, NO_READER) for r in reads):
        return None
    first = unreadable[0]
    return {
        "what": first["what"],
        "sources": first.get("sources"),
        "remediation": first.get("remediation"),
        "count": len(unreadable),
    }


#: #5986: the line a ``ctem.mobilize`` card on an unconfirmed exposure starts its context with.
UNCONFIRMED_LEAD = "Exposure not confirmed"


def unconfirmed_exposure(events: Iterable[Any]) -> dict[str, Any] | None:
    """``{score, bar}`` when the case's newest scoping verdict is ``unproven`` and its newest relevance record is
    below the bar (#5986), else ``None``. Pure: reads the ``note`` and ``relevance`` events given.
    """
    from app.services.ctem_case_loop import RELEVANCE_KIND, SCOPING_UNPROVEN, relevance_of, scoping_verdict
    from app.services.ctem_settled_relevance import settled_score

    def _at(row: Any) -> datetime:
        return _utc(getattr(row, "at", None)) or datetime.min.replace(tzinfo=UTC)

    rows = sorted(events, key=_at)
    verdicts = [scoping_verdict(getattr(r, "reason", None)) for r in rows if getattr(r, "kind", None) == "note"]
    verdicts = [v for v in verdicts if v]
    if not verdicts or verdicts[-1] != SCOPING_UNPROVEN:
        return None
    records = [relevance_of(getattr(r, "evidence", None)) for r in rows if getattr(r, "kind", None) == RELEVANCE_KIND]
    records = [r for r in records if r]
    if not records:
        return None
    below, score, bar = settled_score(records[-1])
    return {"score": score, "bar": bar} if below else None


def unconfirmed_lead(found: Mapping[str, Any]) -> str:
    """``Exposure not confirmed, relevance X/Y`` for :func:`unconfirmed_exposure`'s answer (#5986). Pure."""
    return f"{UNCONFIRMED_LEAD}, relevance {found.get('score')}/{found.get('bar')}"


def unconfirmed_reader_none_refusal(events: Iterable[Any]) -> str | None:
    """Why an unreadable fact (``reader: none``) is refused on a below-bar case with unconfirmed exposure (#5986).

    #4877 sends a fact no source reads to the ``ctem.mobilize`` gate; on a case whose scoping is ``unproven`` and
    below the relevance bar that turns an unknown into a change request. The lightest step comes first. Pure.
    """
    found = unconfirmed_exposure(events)
    if found is None:
        return None
    return (
        f"{unconfirmed_lead(found)}: a fact no connected source reads is not sent to the ctem.mobilize gate on this "
        "case. Take the lightest step: ask the owning team for the fact (reader person, a read-only request such as "
        "'report the build'), or settle the case below the bar (watchlist or close not relevant) when no source can "
        "ever read it. Nothing was written."
    )


_UNCONDITIONAL_CHANGE = re.compile(
    r"^\s*(?:ask\s+\S+(?:\s+\S+){0,4}\s+to\s+)?(?:install|patch|upgrade|update|apply)\b", re.I
)


def unconfirmed_mobilize_refusal(correlation_key: object, ask: object, events: Iterable[Any]) -> str | None:
    """Why a ``ctem.mobilize`` card on a below-bar case with unconfirmed exposure is refused (#5986), else ``None``.

    Such a card is a conditional suggestion, never a change request: its context starts with
    ``Exposure not confirmed, relevance X/Y``, its question says to act only if the read shows the asset affected
    (``only if``), and it never opens on an install, patch, upgrade or update. Pure.
    """
    found = gate_of(correlation_key)
    if found is None or found[0] != MOBILIZE or not isinstance(ask, Mapping):
        return None
    exposure = unconfirmed_exposure(events)
    if exposure is None:
        return None
    lead = unconfirmed_lead(exposure)
    question = str(ask.get("question") or "")
    context = str(ask.get("context") or "").strip()
    if (
        context.lower().startswith(UNCONFIRMED_LEAD.lower())
        and "only if" in question.lower()
        and not _UNCONDITIONAL_CHANGE.search(question)
    ):
        return None
    return (
        f"the case's exposure is not confirmed (scoping unproven, relevance {exposure['score']}/{exposure['bar']}): "
        "prefer a read-only evidence request to the owning team or a below-bar settle. A mobilize card on it is a "
        f"conditional suggestion: the context starts with '{lead}' and why a person is asked, the question reads "
        "like 'Check the build of the named host, and patch only if it is below the fixed build?', the recommended "
        "option is the read-only one; nothing was written"
    )


async def refuse_unconfirmed_mobilize(db: Any, correlation_key: object, ask: object) -> None:
    """``ValueError`` with :func:`unconfirmed_mobilize_refusal`'s reason (#5986). One case events read."""
    found = gate_of(correlation_key)
    if found is None or found[0] != MOBILIZE or not isinstance(ask, Mapping):
        return
    try:
        case_id = uuid.UUID(found[1])
    except ValueError:
        return
    from app.services import ctem_cases_store as store

    try:
        events = (await store.events_of(db, [case_id])).get(case_id, [])
    except Exception:  # the card is written when the case cannot be read: the check never blocks on a fault
        logger.info("CTEM case events unavailable for %s", case_id, exc_info=True)
        return
    reason = unconfirmed_mobilize_refusal(correlation_key, ask, events)
    if reason:
        raise ValueError(reason)


def unreadable_reason(read: dict[str, Any]) -> str:
    """The plain line a case holding only unreadable facts shows (#4877). Pure."""
    what = str(read.get("what") or "").strip()[:200]
    sources = str(read.get("sources") or "").strip() or "none named"
    remediation = str(read.get("remediation") or "").strip() or "none named"
    return (
        f"{what}: not readable by any connected source (sources checked: {sources}); "
        f"remediation proposed: {remediation}"
    )


def open_evidence_requests_asked_by(events: Iterable[Any], bound: datetime | None) -> list[str]:
    """The open evidence requests of *events* last asked at or before *bound* (#3560, #4847). Pure.

    :func:`open_evidence_requests`, less every request whose newest ``open`` event is after *bound*:
    a question asked later is new and stays open. *bound* ``None``: every open request.
    """
    history = list(events)
    pending = open_evidence_requests(history)
    if bound is None:
        return pending
    limit = _utc(bound)
    opened: dict[str, datetime | None] = {}
    for event in history:
        if getattr(event, "kind", None) == "evidence_request" and getattr(event, "to_value", None) != "answered":
            opened[" ".join(str(getattr(event, "reason", "") or "").lower().split())] = _utc(getattr(event, "at", None))
    return [
        what
        for what in pending
        if (at := opened.get(" ".join(what.lower().split()))) is None or limit is None or at <= limit
    ]


def _utc(value: Any) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def evidence_pending_refusal(gate: str, state: str | None, pending: list[Any]) -> str | None:
    """Why a close at scoping is refused while an evidence request is open (#2798), else ``None``. Pure.

    A case parked on its open request waits for a decision (``ctem_case_status.after_evidence_request``):
    the refusal holds there too. *pending* is :func:`pending_evidence_requests` (or texts): every request is
    named by its id and its full text (#6286), never a cut, so the answer can name it.
    """
    if gate not in (SCOPING_GATE, CLOSE_WITHOUT_RETEST) or (state or "") not in EVIDENCE_HOLD_STATES or not pending:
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
    found = gate_of(correlation_key)
    if found is None or found[0] not in (CLOSE_WITHOUT_RETEST, SCOPING_GATE):
        return
    try:
        case_id = uuid.UUID(found[1])
    except ValueError:
        return
    from sqlalchemy import select

    from app.models.ctem_case import CtemCase
    from app.services import ctem_cases_store as store

    state = (await db.execute(select(CtemCase.state).where(CtemCase.id == case_id))).scalars().first()
    if state is None:
        return
    events = (await store.events_of(db, [case_id])).get(case_id, [])
    refusal = close_at_scoping_refusal(found[0], state, {str(getattr(e, "kind", "")) for e in events})
    refusal = refusal or evidence_pending_refusal(found[0], state, pending_evidence_requests(events))
    if refusal:
        raise ValueError(refusal.removesuffix("Nothing was changed.").rstrip() + " " + NOTHING_SENT)


async def case_names(db: Any, correlation_key: object) -> list[str]:
    """The names the case of a CTEM gate already carries (#5356): its title and product, its threat package and
    its scenario, as the case page shows them. Empty for a key that is not a gate or a case that cannot be read.

    The card quality check reads a token one of them holds as the case's own name (an all-caps threat), never an
    acronym the card must spell out. One case read and one events read.
    """
    found = gate_of(correlation_key)
    if found is None:
        return []
    try:
        case_id = uuid.UUID(found[1])
    except ValueError:
        return []
    from app.models.ctem_case import CtemCase
    from app.services import ctem_cases_store as store
    from app.services.ctem_cases_view import threat_package_of
    from app.services.ctem_validation_scenario import scenario_of

    try:
        case = await db.get(CtemCase, case_id)
        if case is None:
            return []
        events = (await store.events_of(db, [case.id])).get(case.id, [])
    except Exception:  # the card is checked against its question alone when the case cannot be read
        logger.info("CTEM case names unavailable for %s", case_id, exc_info=True)
        return []
    names = [getattr(case, "title", None), getattr(case, "product_label", None)]
    names += [(threat_package_of(events) or {}).get("name"), (scenario_of(events) or {}).get("name")]
    return [name for name in names if isinstance(name, str) and name.strip()]


def refuse_run_pointer(correlation_key: object, ask: object) -> None:
    """``ValueError`` when a CTEM gate card sends the person to a run instead of carrying its evidence. Pure."""
    if gate_of(correlation_key) is None or not isinstance(ask, Mapping):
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
    "SCOPING_GATE",
    "SCOPING_STATES",
    "UNCHECKED_CASE_CLAIM_MESSAGE",
    "answered_evidence_request",
    "case_names",
    "case_reference_warnings",
    "claims_other_case",
    "close_at_scoping_refusal",
    "evidence_pending_refusal",
    "gate_of",
    "missing_case_message",
    "mobilize_before_review_warning",
    "mobilize_blocked_message",
    "open_evidence_requests",
    "open_gate_item_keys",
    "pending_decisions",
    "pending_evidence_requests",
    "prerequisite_keys",
    "refuse_close_out_of_phase",
    "refuse_question_change",
    "refuse_run_pointer",
    "refuse_unconfirmed_mobilize",
    "rule_change_cases",
    "unconfirmed_exposure",
    "unconfirmed_mobilize_refusal",
    "unconfirmed_reader_none_refusal",
    "waited_item_keys",
    "waited_refusal",
    "waiting_state_refusal",
]
