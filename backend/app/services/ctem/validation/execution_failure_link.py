# SPDX-License-Identifier: Apache-2.0

"""One OpenAEV execution fault, one decision for the person (#4334).

A validation simulation of a CTEM case whose injects end ``ERROR`` or
``TIMEOUT`` reached two fleets at once: the CTEM loop filed its re-run gate
``ctem:validation:<case id>`` and the Detection validation desk filed
``openaev:detection-desk:execution-failure:<injector id>:<case id>`` (fix the
injector or accept the failure). Two cards for one fault, unlinked, and a re-run
approved before the fix times out again.

The desk's item is keyed by injector AND asset (#5558): one implant that cannot
start on one asset is one fault, whatever number of cases it fails the validation
of. :func:`scoped_key` writes ``<prefix><injector>:asset:<asset id>`` when the
payload names the asset (``asset_id``); the item's payload lists every case it
hits (``case_ids``, :func:`~app.services.ctem.decisions.execution_failure_cases.failure_cases`), and a later filing of the same injector
and asset for another case is joined to the open item (:func:`join_case`): the
case is added to the list, a line says so, and that case's re-run gate parks
behind the same fault, silently. A payload with no asset keeps the case scope of
#5197 (``<prefix><injector>:<case id>``), and the items filed before in either
former shape (the injector alone, or injector and case) stay readable: a
recurrence of their own case still notes them (:func:`former_keys`).

The platform links them where the items are written, whichever comes first:

- :func:`link_at_create`: a re-run gate filed while an execution-failure item
  of the same case is open waits on it (``blocked_on``) without a card of its
  own; an execution-failure item filed for a case whose re-run gate waits for a
  person parks that gate behind it the same way. Each item's payload names the
  other (``execution_failure_item_ids``, ``ctem_validation_gate_id``) and its
  description says so in one line.
- :func:`release_on_answer`: the fault answered ``fixed`` or ``accept`` gives
  the gate its card back; ``accept`` records the failed steps in the gate's
  ``excluded_inject_ids`` (#5646), ``accept_injector`` the whole injector in
  ``excluded_injectors``; the card says how many injects leave the re-run, and a
  gate with nothing left to run is closed, never offered. ``retry`` and ``fixed``
  (#7551) put the failed steps the gate was not filed for in its question and its
  ``approved_inject_ids`` (:func:`ask_failed_steps`): one approval covers both, and
  nothing runs before it. A card that cannot take them, or none waiting, leaves them
  to the case's next validation card (:func:`_pending_retries`).
- :func:`restore_parked`: the backstop of the dependency sweep: a parked gate
  whose faults were all finished another way (done, cancelled) gets its card
  back instead of reopening to its owner with no card.
- :func:`recommendation_at_create`: an execution fault is filed the moment it is
  seen, so it is never fixed yet (#4591): a card filed recommending ``fixed`` is
  rewritten to recommend ``route`` (the repair goes to an owner, the card keeps
  waiting), else ``accept``; answering ``fixed`` later still releases the gate.
- A fault filed while no re-run gate of its case waits (the gate done, the next
  validation not asked yet, #4682) is linked to the case all the same: its payload
  says ``ctem_next_validation_waits``, its description says the next validation
  waits on it, the case lists it among its pending decisions, and the next
  ``ctem:validation:<case>`` gate is parked behind it at its write (a gate that
  would join a decision group stays out of it while the fault is open).

A parked gate is a decision the case still waits on: :data:`~app.services.ctem.cases.decision_notes.PARKED_REASON_LEAD`
is read by the stall sweep and the gate-order check like a grouped decision's.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import cast, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.openaev_detection_desk import (
    EXECUTION_FAILURE_ACCEPT,
    EXECUTION_FAILURE_ACCEPT_INJECTOR,
    EXECUTION_FAILURE_FIXED,
    EXECUTION_FAILURE_PREFIX,
    EXECUTION_FAILURE_REPAIR_PAYLOAD,
    EXECUTION_FAILURE_RETRY,
    EXECUTION_FAILURE_ROUTE,
    FAULT_KIND_EXECUTOR,
    FAULT_KIND_KEY,
    FAULT_KIND_PAYLOAD,
    FAULT_KINDS,
    PAYLOAD_CHANGE_KEY,
    RETRY_EVIDENCE,
    RETRY_EVIDENCE_KEY,
)
from app.core.config import settings
from app.core.json_sql import when_json_parseable
from app.models.work_item import WORK_ITEM_OPEN_STATUSES, WorkItem
from app.services.ctem.cases import decision_notes
from app.services.ctem.core import product_credentials
from app.services.ctem.core.card_leads import (
    ACCEPT_UNAVAILABLE_LINE,
    CASES_LINE_LEAD,
    DRAFTED_CHANGE_LEAD,
    NARROWED_LEAD,
    NOT_RETRIED_LEAD,
    REPAIR_ENDED_LEAD,
    RESTORED_CARD_LINE,
    RETRIED_LEAD,
    ROUTE_UNAVAILABLE_LINE,
    WAITS_REPAIR_LEAD,
)
from app.services.ctem.decisions import execution_failure_cases
from app.services.ctem.decisions.validation_leads import LAUNCH_KEY
from app.services.ctem.scoping import case_history
from app.services.ctem.validation import copy_simulation, validation_scenario
from app.services.decision_ask import (
    MAX_EFFECT_CHARS,
    MAX_OPTIONS,
    MAX_QUESTION_CHARS,
    REVISION_FIELD,
    card_revision,
    fit,
    normalize_ask,
    unreadable_reasons,
)

logger = logging.getLogger(__name__)

#: The CTEM re-run gate of a case, followed by the case id.
VALIDATION_GATE_PREFIX = "ctem:validation:"
#: The payload key of an execution-failure item naming the re-run gate it holds.
GATE_ID_KEY = "ctem_validation_gate_id"
#: The payload key of a re-run gate naming the execution-failure items it waits on.
FAILURE_IDS_KEY = "execution_failure_item_ids"
#: The payload key of a re-run gate naming the injectors whose failure was accepted.
EXCLUDED_INJECTORS_KEY = "excluded_injectors"
#: The payload key of a re-run gate naming the injects whose failure was accepted (#5646): the failed
#: steps alone, so the injector's other steps stay in the re-run.
EXCLUDED_INJECTS_KEY = "excluded_inject_ids"
#: The payload keys of an execution-failure item naming the injects that failed and the scenario's enabled
#: injects on its injector (#5646): what ``accept`` and ``accept_injector`` exclude.
FAILED_INJECTS_KEY = "failed_inject_ids"
INJECTOR_INJECTS_KEY = "injector_inject_ids"
#: The payload key keeping the simulation inject ids the desk read the failure on (#5670): OpenAEV copies the
#: scenario's injects into a simulation with new ids, so ``failed_inject_ids`` holds their scenario ids once
#: resolved, and these the ids the card's wording and the trace name.
FAILED_SIMULATION_INJECTS_KEY = "failed_simulation_inject_ids"
#: The payload key listing the failed simulation injects no scenario inject matched (#5670): the card then
#: offers no "leave out the failed step" accept, which would remove nothing.
UNRESOLVED_INJECTS_KEY = "unresolved_failed_inject_ids"
#: The payload keys naming the simulation the failure was read in and the case scenario it copies (#5670).
SIMULATION_ID_KEY = "simulation_id"
SCENARIO_ID_KEY = "scenario_id"
#: At most this many failed simulation injects are read in OpenAEV per filing (#5670).
_MAX_RESOLVED_READS = 20
#: The payload key of a re-run gate approving its injects (mirrors ctem_validation_scenario, #5431).
APPROVED_INJECTS_KEY = "approved_inject_ids"
#: The payload key of an execution-failure item naming the case scenario's enabled injects (#5646): what an
#: accept option counts against to say how many injects it removes and how many are left.
SCENARIO_INJECTS_KEY = "scenario_inject_ids"
#: The result of a re-run gate whose every inject was excluded (#5646): nothing is left to run.
NOTHING_LEFT_LEAD = "Nothing left to run"
#: The payload key of a fault filed while no re-run gate of its case waits (#4682): the next one will.
NEXT_VALIDATION_KEY = "ctem_next_validation_waits"
#: The payload key of an execution-failure item naming the asset it fails on (#5558).
ASSET_ID_KEY = "asset_id"
#: The payload key of an execution-failure item listing every re-run gate it holds (#5558).
GATE_IDS_KEY = "ctem_validation_gate_ids"
#: The scope of an execution-failure key keyed by asset (#5558): ``<prefix><injector>:asset:<asset id>``.
ASSET_SCOPE = "asset:"
_ASSET_CHARS = 200
#: The answers to an execution fault that release the re-run gate.
RELEASING_ANSWERS: tuple[str, ...] = (
    EXECUTION_FAILURE_RETRY,
    EXECUTION_FAILURE_FIXED,
    EXECUTION_FAILURE_ACCEPT,
    EXECUTION_FAILURE_ACCEPT_INJECTOR,
)
#: The answers that narrow the re-run (#5646): the failed steps, or the whole injector.
ACCEPT_ANSWERS: tuple[str, ...] = (EXECUTION_FAILURE_ACCEPT, EXECUTION_FAILURE_ACCEPT_INJECTOR)
#: The answers after which the re-run asks for the failed steps too (#7551).
RETRYING_ANSWERS: tuple[str, ...] = (EXECUTION_FAILURE_RETRY, EXECUTION_FAILURE_FIXED)
#: The payload key of a fault naming its failed injects in words, by scenario inject id (#7551).
FAILED_NAMES_KEY = "failed_inject_names"
ASSET_NAME_KEY = "asset_name"
#: The failed steps of the filings that joined a fault, by case (#7551): each case has its own scenario.
JOINED_STEPS_KEY = "joined_failed_steps"
#: The payload key of an answered fault listing the cases whose re-run must ask for its failed steps (#7551).
RETRY_CASES_KEY = "retry_case_ids"
#: The payload key of a re-run gate naming the faults whose failed steps it asks for (#7551): once such a gate
#: is answered, no later card asks for them again.
RETRIED_FAULTS_KEY = "retried_execution_failure_item_ids"
#: The correlation key prefix of the repair item a ``route`` answer files (#5447), followed by the fault id.
REPAIR_KEY_PREFIX = "openaev:detection-desk:execution-repair:"
#: The payload key of a fault naming its repair item, and of the repair naming its fault.
REPAIR_ITEM_KEY = "execution_repair_item_id"
REPAIR_OF_KEY = "execution_failure_item_id"
#: Where a fault keeps the ``route`` answer once its repair ended and the card asks again.
ROUTED_ANSWER_KEY = "routed_answer"
#: Where a fault keeps the question and the recommendation it was filed with while its card asks whether
#: the injector runs again (#7183); a new ``route`` puts them back, so the next repair names the fault.
FILED_ASK_KEY = "ask_before_repaired"
#: The leads of the lines a card carries about its repair, replaced as one when the card changes (#5487).
_REPAIR_ENDED_LEADS: tuple[str, ...] = (REPAIR_ENDED_LEAD, "The repair of the ")
#: The payload key the desk may fill with the injector's name as OpenAEV shows it (#5487).
INJECTOR_NAME_KEY = "injector_name"
FALLBACK_INJECTOR = "the injector"
#: The answers of a repair item's card (#5486): the repair is done, or it cannot be done.
REPAIRED = "repaired"
CANNOT_REPAIR = "cannot_repair"
#: The blocked reason of a repair item waiting on the person who repairs (#5486).
REPAIR_WAITS_LEAD = "Waits for a person to repair the execution fault "
_FILED_ASK_FIELDS: tuple[str, ...] = ("question", "recommendation")
_CONTEXT_CHARS = 800
_MAX_LINKS = 6
_REPAIR_BRIEF_CHARS = 4000


@dataclass(frozen=True)
class CreateLink:
    """What :func:`link_at_create` changes on the item being created."""

    payload: dict[str, Any]
    note: str
    park_on: tuple[str, ...] = ()
    #: What the caller is told about the link (#4682): the case, the gate linked (or ``None``) and
    #: whether the case's next validation waits on the new fault.
    report: dict[str, Any] | None = None
    #: The card of a new re-run gate that also asks for earlier failed steps (#7551), else ``None``.
    ask: dict[str, Any] | None = None

    def note_for(self, parked: bool) -> str:
        """The line the new item's description opens with: a gate that runs without a person is linked, not parked."""
        if self.park_on and not parked:
            return f"The execution fault {', '.join(self.park_on)} is open on this case (#4334)."
        return self.note


def gate_case(correlation_key: object) -> str | None:
    """The case id of a ``ctem:validation:<case id>`` key, else ``None``. Pure."""
    key = str(correlation_key or "").strip()
    return (
        execution_failure_cases.uuid_text(key[len(VALIDATION_GATE_PREFIX) :])
        if key.startswith(VALIDATION_GATE_PREFIX)
        else None
    )


def _payload_case(payload: object) -> str | None:
    if not isinstance(payload, Mapping):
        return None
    return execution_failure_cases.uuid_text(payload.get("case_id")) or execution_failure_cases.uuid_text(
        payload.get("ctem_case_id")
    )


def _asset_text(value: object) -> str | None:
    text = str(value or "").strip()
    return (
        text if text and len(text) <= _ASSET_CHARS and ":" not in text and not any(c.isspace() for c in text) else None
    )


def _payload_asset(payload: object) -> str | None:
    return _asset_text(payload.get(ASSET_ID_KEY)) if isinstance(payload, Mapping) else None


def failure_case(correlation_key: object, payload: object) -> str | None:
    """The first case an execution-failure item is about (``case_id``, else ``ctem_case_id``), else ``None``. Pure.

    Read from the payload alone: the scope of the key is the simulation id when the
    simulation validates no case (#5197), never a case. :func:`~app.services.ctem.decisions.execution_failure_cases.failure_cases` lists them all.
    """
    return _payload_case(payload) if execution_failure_cases.key_parts(correlation_key) is not None else None


def asset_of(correlation_key: object, payload: object = None) -> str | None:
    """The asset an execution-failure item fails on (#5558): ``payload.asset_id``, else the key's asset scope. Pure."""
    parts = execution_failure_cases.key_parts(correlation_key)
    if parts is None:
        return None
    if (asset := _payload_asset(payload)) is not None:
        return asset
    scope = parts[1]
    return _asset_text(scope[len(ASSET_SCOPE) :]) if scope.startswith(ASSET_SCOPE) else None


def injector_of(correlation_key: object) -> str | None:
    """The injector id of an execution-failure key, in both shapes (#5197), else ``None``. Pure."""
    parts = execution_failure_cases.key_parts(correlation_key)
    return parts[0] if parts else None


def scoped_key(correlation_key: str | None, payload: object) -> str | None:
    """*correlation_key* scoped to the asset, else the case, its payload names, for an execution-failure key. Pure.

    A payload naming the asset (``asset_id``) writes ``<prefix><injector>:asset:<asset>``
    (#5558), whatever scope it was filed with: the same injector failing on the same
    asset for another case is the same fault, one item. Without an asset, a payload
    naming a case writes ``<prefix><injector>:<case>`` (#5197), unless the key is
    already scoped to an asset. A payload with neither keeps the key as filed (the
    simulation id scopes it). Any other key is returned as given.
    """
    parts = execution_failure_cases.key_parts(correlation_key)
    if parts is None:
        return correlation_key
    asset = _payload_asset(payload)
    if asset is not None:
        return f"{EXECUTION_FAILURE_PREFIX}{parts[0]}:{ASSET_SCOPE}{asset}"
    case_id = _payload_case(payload)
    if case_id and not parts[1].startswith(ASSET_SCOPE):
        return f"{EXECUTION_FAILURE_PREFIX}{parts[0]}:{case_id}"
    return correlation_key


def legacy_key(correlation_key: object) -> str | None:
    """The former injector-only key of a scoped execution-failure key, else ``None``. Pure."""
    parts = execution_failure_cases.key_parts(correlation_key)
    return f"{EXECUTION_FAILURE_PREFIX}{parts[0]}" if parts and parts[1] else None


def former_keys(correlation_key: object, payload: object) -> list[str]:
    """The keys an open item of the same fault was filed under before #5558, else ``[]``. Pure.

    The injector alone (before #5197), and for an asset-scoped key the injector and
    the case the payload names (#5197): an item still open under either takes a
    recurrence of its own case (:func:`same_case`).
    """
    former = legacy_key(correlation_key)
    if former is None:
        return []
    parts = execution_failure_cases.key_parts(correlation_key)
    case_id = _payload_case(payload)
    if parts and parts[1].startswith(ASSET_SCOPE) and case_id:
        return [former, f"{former}:{case_id}"]
    return [former]


def same_case(correlation_key: object, payload: object, existing_key: object, existing_payload: object) -> bool:
    """Whether an open item of the former shape is about the case a new filing names (#5197). Pure.

    Both name the same case, or neither names one: a fault of another case, or of a
    simulation that validates no case, is never folded into a case's item.
    """
    return failure_case(existing_key, existing_payload) == failure_case(correlation_key, payload)


def asset_key(correlation_key: object, payload: object) -> str | None:
    """The ``<prefix><injector>:asset:<asset>`` key of an execution-failure item whose asset is known, else ``None``. Pure.

    Whatever shape the item was filed under (the injector alone, injector and case, or
    already the asset key): the key every filing of the same injector on the same asset
    writes since #5558, so the item is found again by key.
    """
    injector = injector_of(correlation_key)
    asset = asset_of(correlation_key, payload)
    return f"{EXECUTION_FAILURE_PREFIX}{injector}:{ASSET_SCOPE}{asset}" if injector and asset else None


def same_asset(correlation_key: object, payload: object, existing_key: object, existing_payload: object) -> bool:
    """Whether an open fault of any key shape is the same injector on the same asset as a new filing (#5558). Pure.

    Both must name the injector and the asset (the payload's ``asset_id`` or the key's asset
    scope): an item that recorded no asset is never matched here, it may be another host.
    """
    wanted = asset_key(correlation_key, payload)
    return wanted is not None and asset_key(existing_key, existing_payload) == wanted


def cases_line(count: int) -> str:
    """The card line of a fault covering *count* cases (#5558). Pure."""
    return (
        f"{CASES_LINE_LEAD}{count} cases: the same injector fails on the same asset for each of them; "
        "one answer covers every case listed."
    )


def with_cases_line(ask: Any, count: int) -> Any:
    """*ask* whose context carries :func:`cases_line` for *count* cases, replacing a former one. Pure.

    A fault of one case keeps its ask as written.
    """
    if not isinstance(ask, Mapping) or count < 2:
        return ask
    lines = [line for line in str(ask.get("context") or "").split("\n") if not line.startswith(CASES_LINE_LEAD)]
    return _with_context_line({**ask, "context": "\n".join(lines).strip()}, cases_line(count))


def is_parked(blocked_reason: object) -> bool:
    """Whether a blocked reason is the one of a re-run gate parked behind a fault. Pure."""
    return isinstance(blocked_reason, str) and blocked_reason.startswith(decision_notes.PARKED_REASON_LEAD)


def parked_reason(failure_ids: Sequence[str]) -> str:
    """The blocked reason of a re-run gate waiting on *failure_ids*. Pure."""
    return (
        f"{decision_notes.PARKED_REASON_LEAD}{', '.join(failure_ids)}: a re-run now would fail on the same injector; "
        "the re-run is asked once the fault is answered retry, fixed or accepted."
    )


def _merged(values: object, extra: Sequence[str]) -> list[str]:
    kept = [str(v) for v in values] if isinstance(values, list) else []
    return list(dict.fromkeys([*kept, *extra]))


def _prepend(item: Any, line: str) -> None:
    item.description = f"{line}\n\n{item.description}" if item.description else line


def _with_context_line(ask: object, line: str, *, detail: str = "") -> object:
    """*ask* with the platform's *line* after the agent's subject, capped as an ask context is.

    The card keeps whole sentences, never a raw slice (#6099); the context as it was stays under the full
    context when the card cuts it, with *detail*, what the line leaves out.
    """
    if not isinstance(ask, Mapping):
        return ask
    from app.services.decision_ask import FULL_CONTEXT_FIELD, compose_context, with_full_context

    context = str(ask.get("context") or "")
    shown, _ = compose_context(line, context, _CONTEXT_CHARS)
    _, whole = compose_context(line, str(ask.get(FULL_CONTEXT_FIELD) or context), _CONTEXT_CHARS, detail=detail)
    return with_full_context({**ask, "context": shown}, whole)


def _park(gate: Any, failure_id: str, now: datetime) -> None:
    """Park a re-run gate that waits for a person behind *failure_id*: no card until the fault is answered."""
    blockers = _merged(gate.blocked_on, [failure_id])
    gate.needs_human = None
    gate.status = "blocked"
    gate.blocked_on = blockers
    gate.blocked_reason = parked_reason(blockers)
    stored = gate.payload or {}
    gate.payload = {**stored, FAILURE_IDS_KEY: _merged(stored.get(FAILURE_IDS_KEY), [failure_id])}
    gate.claimed_by_agent_id = None
    gate.claimed_by_run_id = None
    gate.claimed_at = None
    gate.last_activity_at = now
    _prepend(gate, f"Parked behind the execution fault {failure_id}: one decision for one fault (#4334).")


def _restore(gate: Any, line: str, now: datetime, card_line: str | None = None) -> None:
    """Give a parked re-run gate its card back, its ask kept.

    *line* (it may name the fault by id) goes to the description; the card shows *card_line*, the
    same news in plain words with no id (#6099).
    """
    gate.needs_human = True
    gate.status = "blocked"
    gate.blocked_on = None
    gate.blocked_reason = None
    gate.ask = _with_context_line(gate.ask, card_line or line)
    gate.last_activity_at = now
    _prepend(gate, line)


def recommendation_at_create(correlation_key: object, ask: object) -> tuple[object, str | None]:
    """*ask* of a new execution-failure item with a ``fixed`` recommendation rewritten, and the warning. Pure.

    The fault was just seen, so it is not repaired (#4591): following a ``fixed``
    recommendation would release the case's re-run gate onto the same failure.
    The recommendation becomes ``route`` when the card offers it, else ``accept``,
    else none. A ``route`` option always keeps the card waiting: the gate stays
    parked until the answer is ``fixed``. Any other item is returned as given.
    """
    if not str(correlation_key or "").startswith(EXECUTION_FAILURE_PREFIX) or not isinstance(ask, Mapping):
        return ask, None
    options = [
        {**o, "keeps_waiting": True}
        if isinstance(o, Mapping) and str(o.get("key") or "").strip().casefold() == EXECUTION_FAILURE_ROUTE
        else o
        for o in ask.get("options") or []
    ]
    if options:
        ask = {**ask, "options": options}
    if str(ask.get("recommendation") or "").strip().casefold() != EXECUTION_FAILURE_FIXED:
        return ask, None
    keys = {
        str(o.get("key") or "").strip().casefold(): o.get("key")
        for o in ask.get("options") or []
        if isinstance(o, Mapping)
    }
    # A payload fault's own repair comes first (#5724): the loop applies the drafted change.
    chosen = (
        keys.get(EXECUTION_FAILURE_REPAIR_PAYLOAD)
        or keys.get(EXECUTION_FAILURE_ROUTE)
        or keys.get(EXECUTION_FAILURE_ACCEPT)
    )
    logger.info(
        "execution-failure item %s filed recommending %s: rewritten to %s (#4591)",
        correlation_key,
        EXECUTION_FAILURE_FIXED,
        chosen,
    )
    warning = (
        f"Recommendation {EXECUTION_FAILURE_FIXED} rewritten to {chosen} (#4591): the fault was just seen, "
        f"so it is not repaired yet; {EXECUTION_FAILURE_FIXED} is answered once the repair is done."
        if chosen
        else f"Recommendation {EXECUTION_FAILURE_FIXED} removed (#4591): the fault was just seen, so it is "
        "not repaired yet."
    )
    return {**ask, "recommendation": chosen}, warning


#: The lead of the line a route option gains when it names no target (#5724).
ROUTE_TARGET_LEAD = "Repair target: "
#: A longer change is cut on the card, which leaves room for the agent's subject, and read whole under Full context.
_CHANGE_CHARS = 400


def _option_key(option: object) -> str:
    return str(option.get("key") or "").strip().casefold() if isinstance(option, Mapping) else ""


def fault_kind(payload: object) -> str:
    """``payload`` or ``executor``: what failed, as the desk classified it (#5724). Pure.

    The desk writes ``fault_kind``; a fault that carries a drafted payload change and
    no kind is a payload fault, any other an executor fault.
    """
    data = payload if isinstance(payload, Mapping) else {}
    given = str(data.get(FAULT_KIND_KEY) or "").strip().casefold()
    if given in FAULT_KINDS:
        return given
    return FAULT_KIND_PAYLOAD if drafted_change(data) else FAULT_KIND_EXECUTOR


def drafted_change(payload: object) -> str:
    """The exact payload change a payload fault carries (``payload_change.change``), else ``""``. Pure."""
    data = payload if isinstance(payload, Mapping) else {}
    change = data.get(PAYLOAD_CHANGE_KEY)
    if isinstance(change, Mapping):
        return str(change.get("change") or "").strip()
    return str(change or "").strip()


def _payload_name(payload: Mapping[str, Any]) -> str:
    change = payload.get(PAYLOAD_CHANGE_KEY)
    name = " ".join(str(change.get("payload_name") or "").split())[:120] if isinstance(change, Mapping) else ""
    return name if _readable_name(name) else "the payload"


def _readable_name(text: str) -> bool:
    return bool(text) and not unreadable_reasons(text)


def fault_card_at_create(correlation_key: object, ask: Any, payload: object) -> tuple[Any, Any, list[str]]:
    """The card of a new execution fault: shaped by what failed (:func:`_shaped_fault_card`), then ``retry`` (#7551). Pure.

    An executor fault whose failed steps are all known in its case's scenario offers
    ``retry``, its effect written here. It is recommended on the evidence the desk wrote
    (``retry_evidence``) and never without it. Any other fault never offers it: the answer
    could not put the step back in a re-run.
    """
    ask, data, warnings = _shaped_fault_card(correlation_key, ask, payload)
    if not str(correlation_key or "").startswith(EXECUTION_FAILURE_PREFIX) or not isinstance(ask, Mapping):
        return ask, data, warnings
    options = list(ask.get("options") or [])
    own = next((o for o in options if _option_key(o) == EXECUTION_FAILURE_RETRY), None)
    others = [o for o in options if o is not own]
    keys = {_option_key(o): o.get("key") for o in others if isinstance(o, Mapping)}
    recommended = str(ask.get("recommendation") or "").strip().casefold()
    effect = retry_effect(correlation_key, data) if fault_kind(data) == FAULT_KIND_EXECUTOR else ""
    if not effect or (own is None and len(options) >= MAX_OPTIONS):
        if own is None:
            return ask, data, warnings
        warnings.append(
            f"Option {EXECUTION_FAILURE_RETRY} dropped (#7551): it needs an executor fault of a case whose every "
            "failed step is found in the case scenario."
        )
        out = {**ask, "options": others}
        if recommended == EXECUTION_FAILURE_RETRY:
            out["recommendation"] = (
                keys.get(EXECUTION_FAILURE_REPAIR_PAYLOAD)
                or keys.get(EXECUTION_FAILURE_ROUTE)
                or keys.get(EXECUTION_FAILURE_ACCEPT)
            )
        return out, data, warnings
    retry = {"key": EXECUTION_FAILURE_RETRY, "label": "Run the failed step again", **(own or {}), "effect": effect}
    at = next((n + 1 for n, o in enumerate(others) if _option_key(o) == EXECUTION_FAILURE_ROUTE), 0)
    out = {**ask, "options": [*others[:at], retry, *others[at:]]}
    if str(data.get(RETRY_EVIDENCE_KEY) or "").strip().casefold() in RETRY_EVIDENCE:
        # An accept the desk recommends beside a route is its own judgement; any other one only replaced a route.
        if recommended not in ACCEPT_ANSWERS or EXECUTION_FAILURE_ROUTE not in keys:
            out["recommendation"] = retry["key"]
    elif recommended == EXECUTION_FAILURE_RETRY:
        out["recommendation"] = keys.get(EXECUTION_FAILURE_ROUTE) or keys.get(EXECUTION_FAILURE_ACCEPT)
        warnings.append(
            f"Recommendation {EXECUTION_FAILURE_RETRY} rewritten to {out['recommendation']} (#7551): nothing in the "
            f"payload shows the executor works again; write {RETRY_EVIDENCE_KEY} ({' or '.join(RETRY_EVIDENCE)})."
        )
    return out, data, warnings


def _shaped_fault_card(correlation_key: object, ask: Any, payload: object) -> tuple[Any, Any, list[str]]:
    """*ask* and *payload* of a new execution fault shaped by what failed (#5724), and the warnings. Pure.

    The payload gains ``fault_kind``. A ``payload`` fault carrying its drafted change
    is repaired by the loop: the card offers ``repair_payload`` (added when the desk
    left it out) and recommends it, its context carries the change word for word,
    and ``route`` (a repair with no owner) is dropped. Any other fault keeps ``route``
    only when it names a target in words: the injector as OpenAEV shows it is added to
    its effect when neither its label nor its effect names it, and with no readable
    name the option is dropped and the card says why; a recommendation of a dropped
    option moves to ``accept``, else none. Any other item is returned as given.
    """
    if not str(correlation_key or "").startswith(EXECUTION_FAILURE_PREFIX) or not isinstance(ask, Mapping):
        return ask, payload, []
    data: dict[str, Any] = dict(payload) if isinstance(payload, Mapping) else {}
    kind = fault_kind(data)
    data[FAULT_KIND_KEY] = kind
    change = drafted_change(data)
    options = [o for o in ask.get("options") or []]
    keys = [_option_key(o) for o in options]
    out: dict[str, Any] = dict(ask)
    warnings: list[str] = []
    recommendation = str(ask.get("recommendation") or "").strip().casefold()
    if kind == FAULT_KIND_PAYLOAD and change:
        name = _payload_name(data)
        if EXECUTION_FAILURE_REPAIR_PAYLOAD not in keys:
            options.insert(
                0,
                {
                    "key": EXECUTION_FAILURE_REPAIR_PAYLOAD,
                    "label": f"Apply the drafted fix to {name}",
                    "effect": "The desk applies the drafted change, keeps its rollback, and the case re-runs on "
                    "the corrected payload.",
                },
            )
        kept = [o for o in options if _option_key(o) != EXECUTION_FAILURE_ROUTE]
        if len(kept) != len(options):
            warnings.append(
                f"Option {EXECUTION_FAILURE_ROUTE} dropped (#5724): a payload fault is repaired by the loop "
                f"({EXECUTION_FAILURE_REPAIR_PAYLOAD}), never sent to an owner."
            )
        out["options"] = kept
        if recommendation != EXECUTION_FAILURE_REPAIR_PAYLOAD:
            out["recommendation"] = next(
                o.get("key") for o in kept if _option_key(o) == EXECUTION_FAILURE_REPAIR_PAYLOAD
            )
        long = len(change) > _CHANGE_CHARS
        cut = f"{change[:_CHANGE_CHARS].rstrip()}... (whole under Full context)" if long else change
        context = str(out.get("context") or "")
        context = context.replace("Drafted payload change, applied on repair_payload: ", DRAFTED_CHANGE_LEAD)
        out["context"] = context
        if change[:80] not in context:
            led = _with_context_line(out, f"{DRAFTED_CHANGE_LEAD}{cut}", detail=change if long else "")
            out = dict(led) if isinstance(led, Mapping) else out
        return out, data, warnings
    fault = type("_Fault", (), {"payload": data, "correlation_key": correlation_key})()
    target = injector_label(fault)
    shaped: list[Any] = []
    dropped = False
    for option in options:
        if _option_key(option) != EXECUTION_FAILURE_ROUTE or not isinstance(option, Mapping):
            shaped.append(option)
            continue
        if target == FALLBACK_INJECTOR:
            dropped = True
            continue
        said = f"{option.get('label') or ''} {option.get('effect') or ''}".casefold()
        if target.casefold() in said:
            shaped.append(option)
            continue
        effect = str(option.get("effect") or "").strip()
        line = f"{ROUTE_TARGET_LEAD}{target}."
        shaped.append({**option, "effect": f"{effect} {line}".strip() if effect else line})
    if shaped == options and not dropped:
        return ask, data, warnings
    out["options"] = shaped
    if dropped:
        warnings.append(
            f"Option {EXECUTION_FAILURE_ROUTE} dropped (#5724): the card names no injector or integration to "
            "send the repair to; write injector_name in the payload."
        )
        led = _with_context_line(out, ROUTE_UNAVAILABLE_LINE)
        out = dict(led) if isinstance(led, Mapping) else out
        if recommendation == EXECUTION_FAILURE_ROUTE:
            out["recommendation"] = next(
                (o.get("key") for o in shaped if _option_key(o) == EXECUTION_FAILURE_ACCEPT), None
            )
    return out, data, warnings


@dataclass(frozen=True)
class FailedSteps:
    """The failed steps of a fault for one case, in the id space of that case's scenario (#7551)."""

    ids: tuple[str, ...] = ()
    names: Mapping[str, str] = field(default_factory=dict)
    #: The scenario injects the filing read: an id outside them is the simulation's own.
    known: frozenset[str] = frozenset()
    scenario: str = ""
    #: Whether a failed step matched no scenario inject.
    unmatched: bool = False


def _filed_steps(payload: Mapping[str, Any]) -> FailedSteps:
    """The failed steps one filing names, as :func:`resolve_failed_injects_at_create` resolved them. Pure."""
    raw = payload.get(FAILED_NAMES_KEY)
    names = {str(k): str(v) for k, v in raw.items()} if isinstance(raw, Mapping) else {}
    return FailedSteps(
        ids=tuple(_ids(payload.get(FAILED_INJECTS_KEY))),
        names=names,
        known=frozenset([*names, *_ids(payload.get(SCENARIO_INJECTS_KEY))]),
        scenario=str(payload.get(SCENARIO_ID_KEY) or "").strip(),
        unmatched=bool(_ids(payload.get(UNRESOLVED_INJECTS_KEY))),
    )


def failed_steps(correlation_key: object, payload: object, case_id: str) -> FailedSteps:
    """The steps a fault failed for *case_id*: its own filing's, and those of the filings that joined it (#7551). Pure."""
    data = payload if isinstance(payload, Mapping) else {}
    own = _filed_steps(data) if failure_case(correlation_key, data) == case_id else FailedSteps()
    stored = data.get(JOINED_STEPS_KEY)
    joined = stored.get(case_id) if isinstance(stored, Mapping) else None
    if not isinstance(joined, Mapping):
        return own
    more = _filed_steps(joined)
    return FailedSteps(
        ids=tuple(dict.fromkeys([*own.ids, *more.ids])),
        names={**own.names, **more.names},
        known=own.known | more.known,
        scenario=own.scenario or more.scenario,
        unmatched=own.unmatched or more.unmatched,
    )


def _with_joined_steps(
    correlation_key: object, stored: Mapping[str, Any], payload: Mapping[str, Any] | None
) -> dict[str, Any]:
    """*stored* keeping the failed steps a deduplicated filing names for its own case (#7551). Pure."""
    out = dict(stored)
    case_id = _payload_case(payload)
    if case_id is None or payload is None:
        return out
    have, new = failed_steps(correlation_key, stored, case_id), _filed_steps(payload)
    on_injector = _ids(payload.get(INJECTOR_INJECTS_KEY))
    listed = failure_case(correlation_key, stored) == case_id or case_id in (stored.get(JOINED_STEPS_KEY) or {})
    had = _ids(_case_fault(correlation_key, stored, case_id).get(INJECTOR_INJECTS_KEY)) if listed else []
    if set(new.ids) <= set(have.ids) and (have.unmatched or not new.unmatched) and set(on_injector) <= set(had):
        return out
    raw = stored.get(JOINED_STEPS_KEY)
    joined = dict(raw) if isinstance(raw, Mapping) else {}
    before = _filed_steps(joined.get(case_id) or {})
    joined[case_id] = {
        FAILED_INJECTS_KEY: list(dict.fromkeys([*before.ids, *new.ids])),
        FAILED_NAMES_KEY: {**before.names, **new.names},
        SCENARIO_INJECTS_KEY: sorted(before.known | new.known),
        SCENARIO_ID_KEY: before.scenario or new.scenario,
        UNRESOLVED_INJECTS_KEY: _merged(
            (joined.get(case_id) or {}).get(UNRESOLVED_INJECTS_KEY), _ids(payload.get(UNRESOLVED_INJECTS_KEY))
        ),
        INJECTOR_INJECTS_KEY: _merged((joined.get(case_id) or {}).get(INJECTOR_INJECTS_KEY), on_injector),
    }
    out[JOINED_STEPS_KEY] = joined
    return out


def _case_fault(correlation_key: object, payload: Mapping[str, Any], case_id: str | None) -> Mapping[str, Any]:
    """The inject lists of a shared fault for *case_id*, whose scenario has its own ids (#7551). Pure.

    A case whose filing recorded no list of its own reads the fault's.
    """
    stored = payload.get(JOINED_STEPS_KEY)
    joined = stored.get(case_id) if isinstance(stored, Mapping) else None
    if not isinstance(joined, Mapping):
        return payload
    if failure_case(correlation_key, payload) != case_id:
        return joined
    lists = (FAILED_INJECTS_KEY, UNRESOLVED_INJECTS_KEY, INJECTOR_INJECTS_KEY, SCENARIO_INJECTS_KEY)
    return {**payload, **{key: _merged(payload.get(key), _ids(joined.get(key))) for key in lists}}


#: The failed steps a card names before it counts the rest, and the room one name takes.
_MAX_STEP_NAMES = 3
_STEP_NAME_CHARS = 80


def _steps_words(ids: Sequence[str], names: Mapping[str, str]) -> str:
    """The failed steps as a person reads them: their names quoted, else how many. Pure."""
    said = [" ".join(str(names.get(i) or "").replace('"', "").replace("`", "").split()) for i in ids]
    if not said or not all(_readable_name(name) for name in said):
        return "the failed step" if len(ids) < 2 else f"the {len(ids)} failed steps"
    quoted = [f'"{fit(name, _STEP_NAME_CHARS)}"' for name in said[:_MAX_STEP_NAMES]]
    if len(said) > _MAX_STEP_NAMES:
        quoted.append(f"{len(said) - _MAX_STEP_NAMES} more")
    return quoted[0] if len(quoted) == 1 else f"{', '.join(quoted[:-1])} and {quoted[-1]}"


def _on_asset(payload: object) -> str:
    """`` on <asset>`` when the fault names its asset in words, else ``""``. Pure."""
    name = " ".join(str(payload.get(ASSET_NAME_KEY) or "").split()) if isinstance(payload, Mapping) else ""
    return f" on {fit(name, _STEP_NAME_CHARS)}" if _readable_name(name) else ""


def retry_effect(correlation_key: object, payload: object) -> str:
    """What ``retry`` does, or ``""`` when it could not put every failed step back in a re-run (#7551). Pure."""
    cases = execution_failure_cases.failure_cases(correlation_key, payload)
    steps = [s for s in (failed_steps(correlation_key, payload, case) for case in cases) if s.ids or s.unmatched]
    if not steps or any(s.unmatched or not set(s.ids) <= s.known for s in steps):
        return ""
    ids = list(dict.fromkeys(i for s in steps for i in s.ids))
    words = _steps_words(ids, {k: v for s in steps for k, v in s.names.items()})
    where = "the re-run card of each case listed" if len(cases) > 1 else "the case's re-run card"
    return fit(
        f"Adds {words}{_on_asset(payload)} to the question of {where}. Nothing runs until that card is approved.",
        MAX_EFFECT_CHARS,
    )


def _with_retry_effect(correlation_key: object, ask: Any, payload: object) -> Any:
    """*ask* whose ``retry`` option names the steps the fault holds now, kept as written when it cannot. Pure."""
    effect = retry_effect(correlation_key, payload)
    if not effect or not isinstance(ask, Mapping):
        return ask
    options = [
        {**o, "effect": effect} if isinstance(o, Mapping) and _option_key(o) == EXECUTION_FAILURE_RETRY else o
        for o in ask.get("options") or []
    ]
    return {**ask, "options": options}


def _not_asked_because(
    payload: Mapping[str, Any], ask: object, injector: str | None, ids: Sequence[str], *, same_scenario: bool
) -> str:
    """Why a re-run gate cannot ask for the failed steps *ids*, else ``""`` (#7551). Pure.

    An explicit accept is never undone by another fault's answer. A gate naming no inject
    plays the whole scenario, unless its scope says otherwise or the step is disabled there;
    it must be known to hold the step (its filed activations, or *same_scenario*).
    """
    if set(ids) & set(_ids(payload.get(EXCLUDED_INJECTS_KEY))) or injector in _ids(payload.get(EXCLUDED_INJECTORS_KEY)):
        return "an earlier answer left it out"
    if validation_scenario.approved_inject_ids(payload) is not None:
        return ""
    activations = validation_scenario.filed_activations_of(payload) or {}
    other = validation_scenario.is_atomic_gate(payload) or validation_scenario.is_scoped_gate(payload, ask)
    if other or payload.get(LAUNCH_KEY) or any(activations.get(i) is False for i in ids):
        return "this card does not launch it"
    if not same_scenario and not all(activations.get(i) for i in ids):
        return "this card does not say which scenario it runs"
    return ""


def ask_failed_steps(ask: Any, payload: object, failure: Any, case_id: str) -> tuple[Any, dict[str, Any], bool]:
    """A waiting re-run gate's (*ask*, *payload*) asking for the failed steps of *failure* too (#7551), and whether it does. Pure.

    Steps the gate already runs change nothing on the card. Missing ones join its question and
    its ``approved_inject_ids``, with a higher revision: an answer on the card as it was before
    is refused. Steps the card cannot take are said, never silently left out. Nothing is
    launched, and a gate with no question or already answered is never widened.
    """
    stored = dict(payload) if isinstance(payload, Mapping) else {}
    fault = failure.payload if isinstance(getattr(failure, "payload", None), Mapping) else {}
    steps = failed_steps(failure.correlation_key, fault, case_id)
    answered = copy_simulation.is_answered("blocked", None, stored)
    if not isinstance(ask, Mapping) or answered or not (steps.ids or steps.unmatched):
        return ask, stored, False
    if str(failure.id) in _ids(stored.get(RETRIED_FAULTS_KEY)):
        return ask, stored, True
    gate_scenario = validation_scenario.gate_scenario_id(stored)
    both = bool(gate_scenario and steps.scenario)
    same = both and str(gate_scenario).casefold() == steps.scenario.casefold()
    another = both and not same
    known = frozenset(validation_scenario.filed_activations_of(stored) or ()) or steps.known
    ids = [] if another else [i for i in steps.ids if i in known]
    if len(ids) < len(steps.ids) or steps.unmatched:
        lost = [i for i in steps.ids if i not in ids]
        line = (
            f"{NOT_RETRIED_LEAD} {_steps_words(lost, steps.names)}, whose execution failed: no matching step in the "
            "scenario of this re-run, so ask for it separately."
        )
        ask = _with_context_line(ask, line)
    if not ids:
        return ask, stored, False
    why = _not_asked_because(stored, ask, injector_of(failure.correlation_key), ids, same_scenario=same)
    if why:
        line = (
            f"{NOT_RETRIED_LEAD} {_steps_words(ids, steps.names)}, whose execution failed: {why}. The case's next "
            "validation card asks for it."
        )
        return _with_context_line(ask, line), stored, False
    stored[RETRIED_FAULTS_KEY] = _merged(stored.get(RETRIED_FAULTS_KEY), [str(failure.id)])
    approved = validation_scenario.approved_inject_ids(stored)
    missing = [i for i in ids if i not in approved] if approved is not None else []
    if approved is None or not missing:
        return ask, stored, True
    stored[APPROVED_INJECTS_KEY] = [*approved, *missing]
    words = _steps_words(missing, steps.names)
    more = f"Also run again {words}, whose execution failed{_on_asset(fault)}?"
    question = fit(str(ask.get("question") or ""), MAX_QUESTION_CHARS - len(more) - 1)
    runs = len(set(stored[APPROVED_INJECTS_KEY]) - set(_ids(stored.get(EXCLUDED_INJECTS_KEY))))
    line = (
        f"{RETRIED_LEAD} {words} added, so one approval runs {runs} {'step' if runs == 1 else 'steps'}. "
        "Nothing runs before it."
    )
    widened: Any = _with_context_line({**ask, "question": f"{question} {more}".strip()}, line)
    return {**widened, REVISION_FIELD: card_revision(dict(ask)) + 1}, stored, True


async def _pending_retries(db: AsyncSession, case_id: str) -> list[Any]:
    """The faults answered ``retry`` or ``fixed`` whose failed steps *case_id* still has to ask for (#7551).

    A gate filed again after a cancelled one asks again: only an answered gate that asked for
    them settles a fault.
    """
    asked = cast(WorkItem.payload, JSONB)[RETRY_CASES_KEY].astext
    rows = await db.execute(
        select(WorkItem)
        .where(
            WorkItem.correlation_key.like(f"{EXECUTION_FAILURE_PREFIX}%"),
            when_json_parseable(WorkItem.payload, asked.contains(case_id, autoescape=True)),
        )
        .order_by(WorkItem.created_at.asc())
    )
    faults = [f for f in rows.scalars().all() if case_id in _ids((f.payload or {}).get(RETRY_CASES_KEY))]
    if not faults:
        return []
    gates = await db.execute(select(WorkItem).where(WorkItem.correlation_key == f"{VALIDATION_GATE_PREFIX}{case_id}"))
    settled = {
        fault_id
        for gate in gates.scalars().all()
        if copy_simulation.is_answered(str(gate.status or ""), gate.needs_human, gate.payload)
        for fault_id in _ids((gate.payload or {}).get(RETRIED_FAULTS_KEY))
    }
    return [f for f in faults if str(f.id) not in settled]


async def asks_failed_steps_again(db: AsyncSession, case_id: object) -> bool:
    """Whether the next re-run card of *case_id* asks for earlier failed steps (#7551): it keeps its own card."""
    case = execution_failure_cases.uuid_text(case_id)
    return case is not None and bool(await _pending_retries(db, case))


async def _open_failures(db: AsyncSession, case_id: str) -> list[Any]:
    rows = await db.execute(
        select(WorkItem).where(
            WorkItem.correlation_key.like(f"{EXECUTION_FAILURE_PREFIX}%"),
            WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES),
        )
    )
    # A fault of one asset lists every case it hits (#5558): each of them waits on it.
    return [
        f
        for f in rows.scalars().all()
        if case_id in execution_failure_cases.failure_cases(f.correlation_key, f.payload)
    ]


async def _waiting_gates(db: AsyncSession, case_id: str) -> list[Any]:
    rows = await db.execute(
        select(WorkItem).where(
            WorkItem.correlation_key == f"{VALIDATION_GATE_PREFIX}{case_id}",
            WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES),
        )
    )
    # A grouped gate waits on its group's card (#2451) and stays there.
    return [g for g in rows.scalars().all() if g.needs_human or is_parked(g.blocked_reason)]


async def open_failure_ids(db: AsyncSession, case_id: object) -> list[str]:
    """The ids of the open execution-failure items of *case_id* (#4682): what its next re-run waits on."""
    case = execution_failure_cases.uuid_text(case_id)
    if case is None:
        return []
    return [str(f.id) for f in await _open_failures(db, case)]


def next_validation_note(case_id: str) -> str:
    """The line of a fault filed while no re-run gate of its case waits (#4682). Pure."""
    return (
        f"No re-run gate of case {case_id} waits now: the case's next validation is parked behind this fault "
        "until it is answered retry, fixed or accepted (#4682)."
    )


async def link_at_create(
    db: AsyncSession,
    *,
    correlation_key: object,
    payload: Mapping[str, Any] | None,
    new_item_id: uuid.UUID,
    now: datetime,
    ask: Mapping[str, Any] | None = None,
) -> CreateLink | None:
    """Link a re-run gate and an execution-failure item of the same case at the write, else ``None``.

    The caller writes the returned payload and note on the new item and, when
    ``park_on`` is set, files the new gate blocked on those items with
    :func:`parked_reason` and no card. The other side's rows are changed in
    *db*, committed with the new item. *ask* is the card of a gate a person answers
    (``None`` for one that waits for nobody): it also asks for the steps of an earlier
    fault answered ``retry`` or ``fixed`` (#7551).
    """
    new_id = str(new_item_id)
    case_id = gate_case(correlation_key)
    if case_id is not None:
        gate_payload: dict[str, Any] = dict(payload or {})
        card: Any = None
        if ask is not None:
            card = ask
            for fault in await _pending_retries(db, case_id):
                card, gate_payload, _ = ask_failed_steps(card, gate_payload, fault, case_id)
        failures = await _open_failures(db, case_id)
        if not failures:
            if card is ask and gate_payload == dict(payload or {}):
                return None
            return CreateLink(
                payload=gate_payload, note="An earlier step of this case failed to execute (#7551).", ask=card
            )
        ids = tuple(str(f.id) for f in failures)
        for failure in failures:
            stored = failure.payload or {}
            failure.payload = {**stored, GATE_ID_KEY: new_id, GATE_IDS_KEY: _merged(stored.get(GATE_IDS_KEY), [new_id])}
            failure.last_activity_at = now
            _prepend(failure, f"The re-run gate {new_id} of case {case_id} waits on this fault (#4334).")
        return CreateLink(
            payload={**gate_payload, FAILURE_IDS_KEY: list(ids)},
            note=f"Parked behind the execution fault {', '.join(ids)}: one decision for one fault (#4334).",
            park_on=ids,
            report={"case_id": case_id, "execution_failure_item_ids": list(ids)},
            ask=card,
        )
    cases = execution_failure_cases.failure_cases(correlation_key, payload)
    if not cases:
        return None
    case_id = cases[0]
    # Every case the fault hits (#5558): each waiting re-run gate parks behind it, silently.
    gates = [gate for case in cases for gate in await _waiting_gates(db, case)]
    listed = {execution_failure_cases.CASE_IDS_KEY: cases}
    if not gates:
        # No gate to park now (#4682): the case and its next gate are linked instead, never nothing.
        stored = {k: v for k, v in (payload or {}).items() if k not in (GATE_ID_KEY, GATE_IDS_KEY)}
        return CreateLink(
            payload={**stored, **listed, NEXT_VALIDATION_KEY: True},
            note=next_validation_note(case_id),
            report={"case_id": case_id, **listed, GATE_ID_KEY: None, NEXT_VALIDATION_KEY: True},
        )
    for gate in gates:
        _park(gate, new_id, now)
    gate_id = str(gates[0].id)
    gate_ids = [str(g.id) for g in gates]
    return CreateLink(
        payload={**(payload or {}), **listed, GATE_ID_KEY: gate_id, GATE_IDS_KEY: gate_ids},
        note=f"The re-run gate {gate_id} of case {case_id} waits on this fault (#4334).",
        report={"case_id": case_id, **listed, GATE_ID_KEY: gate_id, GATE_IDS_KEY: gate_ids, NEXT_VALIDATION_KEY: False},
    )


def joined_case_line(case_id: str, gate_ids: Sequence[str]) -> str:
    """The line a fault gains when another case it hits joins it (#5558). Pure."""
    waits = (
        f"its re-run gate {', '.join(gate_ids)} waits on this fault"
        if gate_ids
        else "its next validation waits on this fault"
    )
    return f"Also fails the validation of case {case_id} (#5558): {waits}, asked once it is answered retry, fixed or accepted."


async def join_case(
    db: AsyncSession, failure_id: object, *, payload: Mapping[str, Any] | None, now: datetime
) -> dict[str, Any] | None:
    """Join the cases a deduplicated filing names to the open fault *failure_id* (#5558); what was joined, else ``None``.

    One injector failing on one asset is one fault card: a filing for another case
    adds that case to the fault's ``case_ids``, a line to its description, and parks
    that case's waiting re-run gate behind the fault (no card of its own). A case
    already listed changes nothing. The fault's card, answer and recommendation are
    never touched. The caller commits.
    """
    fid = execution_failure_cases.uuid_text(failure_id)
    if fid is None:
        return None
    failure = (await db.execute(select(WorkItem).where(WorkItem.id == uuid.UUID(fid)))).scalars().first()
    if failure is None or failure.status not in WORK_ITEM_OPEN_STATUSES:
        return None
    have = execution_failure_cases.failure_cases(failure.correlation_key, failure.payload)
    new_cases = [c for c in execution_failure_cases.payload_cases(payload) if c not in have]
    if execution_failure_cases.key_parts(failure.correlation_key) is None:
        return None
    before = dict(failure.payload or {})
    stored = _with_joined_steps(failure.correlation_key, before, payload)
    if not new_cases:
        if stored == before:
            return None
        # The same fault failed another step of a case already listed (#7551): a retry asks for it too.
        failure.payload = stored
        failure.ask = _with_retry_effect(failure.correlation_key, failure.ask, stored)
        failure.last_activity_at = now
        return {"case_ids": have, "joined_case_ids": [], GATE_IDS_KEY: []}
    stored[execution_failure_cases.CASE_IDS_KEY] = [*have, *new_cases]
    asset = _payload_asset(payload)
    if asset is not None and _payload_asset(stored) is None:
        stored[ASSET_ID_KEY] = asset
    if not have:
        stored.setdefault("case_id", new_cases[0])
    parked: list[str] = []
    for case in new_cases:
        gates = await _waiting_gates(db, case)
        for gate in gates:
            _park(gate, fid, now)
        ids = [str(g.id) for g in gates]
        parked += ids
        _prepend(failure, joined_case_line(case, ids))
    if parked:
        stored[GATE_IDS_KEY] = _merged(stored.get(GATE_IDS_KEY), parked)
        stored.setdefault(GATE_ID_KEY, parked[0])
    # A fault filed under a former key (injector, or injector and case) takes the asset key once
    # its asset is known, so the next filing on that asset finds it by key (#5558).
    rekeyed = asset_key(failure.correlation_key, stored)
    if rekeyed is not None and rekeyed != failure.correlation_key:
        failure.correlation_key = rekeyed
    asked = _with_retry_effect(failure.correlation_key, failure.ask, stored)
    failure.ask = with_cases_line(asked, len(stored[execution_failure_cases.CASE_IDS_KEY]))
    failure.payload = stored
    failure.last_activity_at = now
    return {
        "case_ids": stored[execution_failure_cases.CASE_IDS_KEY],
        "joined_case_ids": new_cases,
        GATE_IDS_KEY: parked,
    }


async def _parked_on(db: AsyncSession, failure_id: str) -> list[Any]:
    rows = await db.execute(
        select(WorkItem).where(
            WorkItem.correlation_key.like(f"{VALIDATION_GATE_PREFIX}%"),
            WorkItem.status == "blocked",
            WorkItem.blocked_reason.like(f"{decision_notes.PARKED_REASON_LEAD}%"),
        )
    )
    return [g for g in rows.scalars().all() if failure_id in [str(b) for b in g.blocked_on or []]]


def _ids(value: object) -> list[str]:
    """The non-empty string ids of a payload list, in order, deduplicated. Pure."""
    if not isinstance(value, list | tuple):
        return []
    return list(dict.fromkeys(str(v).strip() for v in value if isinstance(v, str) and v.strip()))


def _injects_word(count: int) -> str:
    return f"{count} inject" if count == 1 else f"{count} injects"


def accept_exclusion(failure: Any, answer: str, case_id: str | None = None) -> tuple[list[str], bool]:
    """(inject ids an accept answer excludes, whether the whole injector leaves the re-run) (#5646). Pure.

    ``accept`` excludes the failed steps the fault names (``failed_inject_ids``);
    ``accept_injector`` excludes the injector's enabled injects (``injector_inject_ids``)
    and the injector itself. A fault filed before #5646 names no failed step: its
    ``accept`` keeps the injector-wide exclusion it always had. A fault whose failed
    steps resolved to no scenario inject (#5670) excludes nothing on ``accept``: never
    the whole injector by default. With *case_id*, the lists are that case's (#7551).
    """
    payload = failure.payload if isinstance(getattr(failure, "payload", None), Mapping) else {}
    if case_id is not None:
        payload = _case_fault(failure.correlation_key, payload, case_id)
    failed = _ids(payload.get(FAILED_INJECTS_KEY))
    if answer == EXECUTION_FAILURE_ACCEPT and failed:
        return failed, False
    if answer == EXECUTION_FAILURE_ACCEPT and _ids(payload.get(UNRESOLVED_INJECTS_KEY)):
        return [], False
    return list(dict.fromkeys([*_ids(payload.get(INJECTOR_INJECTS_KEY)), *failed])), True


def exclusion_counts(scope: Sequence[str], excluded: Sequence[str]) -> tuple[int, int] | None:
    """(injects removed, injects left) of a re-run *scope* after *excluded*, else ``None`` (#5646). Pure.

    ``None`` when the scope is unknown (no approved or enabled inject list).
    """
    if not scope:
        return None
    gone = set(excluded)
    removed = sum(1 for i in scope if i in gone)
    return removed, len(scope) - removed


def accept_effect(removed: int, left: int | None, *, whole_injector: bool) -> str:
    """The effect an accept option states on the fault card (#5646). Pure."""
    what = "every inject of this injector" if whole_injector else "the failed steps only"
    lead = f"The re-run excludes {what}: {_injects_word(removed)} removed"
    if left is None:
        return f"{lead}; the controls they measure stay unmeasured for this case's validation."
    if left <= 0:
        return f"{lead}, {NOTHING_LEFT_LEAD.lower()}: the case's re-run is closed, not offered."
    return f"{lead}, {left} left to run; the controls they measure stay unmeasured for this case's validation."


def _step_unavailable(data: Mapping[str, Any], scope: Sequence[str], excluded: Sequence[str]) -> bool:
    """Whether ``accept`` (the failed steps alone) cannot leave out every failed step (#5670). Pure.

    True when a failed step resolved to no scenario inject (it would stay in the re-run while the
    option says the failed steps leave it), or when the exclusion removes nothing from a known scope.
    """
    if _ids(data.get(UNRESOLVED_INJECTS_KEY)):
        return True
    if not excluded:
        return False
    counts = exclusion_counts(scope, excluded)
    return counts is not None and counts[0] == 0


def accept_effects_at_create(correlation_key: object, ask: Any, payload: object) -> Any:
    """*ask* of a new execution fault with each accept option's effect counting what it removes (#5646). Pure.

    Counts against the scenario's enabled injects (``scenario_inject_ids``) when the
    payload names them. An option the payload gives nothing to count keeps its effect;
    any other item is returned as given. ``accept`` (leave out the failed step) is
    never offered with an effect of 0 injects removed (#5670): when its failed steps
    are not in the scenario it is dropped, the card says why in its context, and a
    recommendation of it moves to ``route`` (else none).
    """
    if not str(correlation_key or "").startswith(EXECUTION_FAILURE_PREFIX) or not isinstance(ask, Mapping):
        return ask
    data = payload if isinstance(payload, Mapping) else {}
    scope = _ids(data.get(SCENARIO_INJECTS_KEY))
    fault = type("_Fault", (), {"payload": data})()
    options: list[object] = []
    changed = False
    dropped = False
    for option in ask.get("options") or []:
        key = str(option.get("key") or "").strip().casefold() if isinstance(option, Mapping) else ""
        if key not in ACCEPT_ANSWERS:
            options.append(option)
            continue
        excluded, whole = accept_exclusion(fault, key)
        if key == EXECUTION_FAILURE_ACCEPT and not whole and _step_unavailable(data, scope, excluded):
            dropped = changed = True
            continue
        if not excluded:
            options.append(option)
            continue
        counts = exclusion_counts(scope, excluded)
        removed, left = counts if counts else (len(excluded), None)
        options.append({**option, "effect": accept_effect(removed, left, whole_injector=whole)})
        changed = True
    if not changed:
        return ask
    out: dict[str, Any] = {**ask, "options": options}
    if dropped:
        led = _with_context_line(out, ACCEPT_UNAVAILABLE_LINE)
        out = dict(led) if isinstance(led, Mapping) else out
        if str(ask.get("recommendation") or "").strip().casefold() == EXECUTION_FAILURE_ACCEPT:
            keys = {str(o.get("key") or "").strip().casefold(): o.get("key") for o in options if isinstance(o, Mapping)}
            out["recommendation"] = keys.get(EXECUTION_FAILURE_ROUTE)
    return out


def _contract_id(raw: object) -> str:
    """The injector contract id of an inject's ``inject_injector_contract`` (an id or an object). Pure."""
    if isinstance(raw, Mapping):
        raw = raw.get("injector_contract_id")
    return str(raw or "").strip()


def _injector_id(row: Mapping[str, Any]) -> str:
    """The injector id of an OpenAEV inject row (``inject_injector``, else its contract's injector), else ''. Pure."""
    raw: object = row.get("inject_injector")
    if not raw:
        contract = row.get("inject_injector_contract")
        raw = contract.get("injector_contract_injector") if isinstance(contract, Mapping) else None
    if isinstance(raw, Mapping):
        raw = raw.get("injector_id")
    return str(raw or "").strip()


def _signature(row: Mapping[str, Any]) -> tuple[str, str]:
    """What a simulation keeps of the scenario inject it copies: title and injector contract. Pure."""
    return (
        " ".join(str(row.get("inject_title") or "").split()).casefold(),
        _contract_id(row.get("inject_injector_contract")),
    )


def _delay(row: Mapping[str, Any]) -> int:
    try:
        return int(row.get("inject_depends_duration") or 0)
    except (TypeError, ValueError):
        return 0


def _ordered(rows: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """*rows* by start delay, their order kept on a tie: an inject's position in its scenario. Pure."""
    return [r for _, r in sorted(enumerate(rows), key=lambda pair: (_delay(pair[1]), pair[0]))]


def resolve_simulation_injects(
    failed: Sequence[Mapping[str, Any]],
    scenario_rows: Sequence[Mapping[str, Any]],
    simulation_rows: Sequence[Mapping[str, Any]] = (),
) -> dict[str, str | None]:
    """``{failed simulation inject id: its scenario inject id, else None}`` (#5670). Pure.

    OpenAEV copies a scenario's injects into the simulation with new ids. A failed id
    that is already a scenario inject id is kept. Else the scenario inject with the
    same title and injector contract; several of them are told apart by delay, then by
    position among the injects of that signature (*simulation_rows*, the simulation's
    injects, give the failed one's position). No match, or an ambiguity the position
    cannot settle: ``None``, never a guess.
    """
    scenario_ids = {str(r.get("inject_id")) for r in scenario_rows if r.get("inject_id")}
    by_signature: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for row in _ordered(scenario_rows):
        if row.get("inject_id"):
            by_signature.setdefault(_signature(row), []).append(row)
    sim_by_signature: dict[tuple[str, str], list[str]] = {}
    for row in _ordered(simulation_rows):
        if row.get("inject_id"):
            sim_by_signature.setdefault(_signature(row), []).append(str(row["inject_id"]))
    out: dict[str, str | None] = {}
    for row in failed:
        sim_id = str(row.get("inject_id") or "").strip()
        if not sim_id:
            continue
        if sim_id in scenario_ids:
            out[sim_id] = sim_id
            continue
        signature = _signature(row)
        candidates = by_signature.get(signature, []) if signature[0] or signature[1] else []
        if len(candidates) > 1:
            same_delay = [c for c in candidates if _delay(c) == _delay(row)]
            candidates = same_delay if len(same_delay) == 1 else candidates
        if len(candidates) > 1:
            siblings = sim_by_signature.get(signature, [])
            index = siblings.index(sim_id) if sim_id in siblings else -1
            candidates = [candidates[index]] if len(siblings) == len(candidates) and index >= 0 else []
        out[sim_id] = str(candidates[0]["inject_id"]) if len(candidates) == 1 else None
    return out


def injector_inject_ids_of(scenario_rows: Sequence[Mapping[str, Any]], injector: str) -> list[str] | None:
    """The enabled scenario injects on *injector* (#5670), else ``None`` when one's injector is unreadable. Pure.

    *injector* is the fault key's injector id, else the inject contract id the desk keyed it by.
    """
    out: list[str] = []
    for row in scenario_rows:
        if not row.get("inject_id") or row.get("inject_enabled") is False:
            continue
        found = _injector_id(row)
        if injector in (found, _contract_id(row.get("inject_injector_contract"))):
            out.append(str(row["inject_id"]))
        elif not found:
            return None
    return out


def with_resolved_injects(
    payload: Mapping[str, Any],
    mapping: Mapping[str, str | None],
    scenario_rows: Sequence[Mapping[str, Any]],
    injector: str | None,
) -> dict[str, Any]:
    """*payload* with its failed injects in the scenario's id space (#5670). Pure.

    ``failed_inject_ids`` holds the scenario inject ids the failures resolve to; the
    ids read on the simulation stay in ``failed_simulation_inject_ids``; those no
    scenario inject matched in ``unresolved_failed_inject_ids``. With the scenario's
    rows read, ``scenario_inject_ids`` is its enabled injects and, when every enabled
    inject's injector is readable, ``injector_inject_ids`` the ones on *injector*.
    """
    out = dict(payload)
    given = _ids(payload.get(FAILED_INJECTS_KEY))
    if mapping:
        resolved = [mapping[i] for i in given if mapping.get(i)]
        out[FAILED_INJECTS_KEY] = list(dict.fromkeys(i for i in resolved if i))
        simulation = [i for i in given if mapping.get(i) != i]
        if simulation:
            out[FAILED_SIMULATION_INJECTS_KEY] = _merged(payload.get(FAILED_SIMULATION_INJECTS_KEY), simulation)
        titles = {str(r.get("inject_id")): " ".join(str(r.get("inject_title") or "").split()) for r in scenario_rows}
        if named := {i: titles[i] for i in out[FAILED_INJECTS_KEY] if i in titles}:
            out[FAILED_NAMES_KEY] = named
        unresolved = [i for i in given if i in mapping and not mapping[i]]
        if unresolved:
            out[UNRESOLVED_INJECTS_KEY] = unresolved
    enabled = [
        str(r["inject_id"]) for r in scenario_rows if r.get("inject_id") and r.get("inject_enabled") is not False
    ]
    if enabled:
        out[SCENARIO_INJECTS_KEY] = enabled
    if injector and scenario_rows:
        on_injector = injector_inject_ids_of(scenario_rows, injector)
        # Empty: the key names a contract or an injector the rows spell otherwise; the desk's list stays.
        if on_injector:
            out[INJECTOR_INJECTS_KEY] = on_injector
    return out


async def resolve_failed_injects_at_create(
    db: AsyncSession, correlation_key: object, payload: dict[str, Any] | None, user_id: object = None
) -> Any:
    """*payload* of a new execution fault with its failed injects resolved to scenario ids (#5670).

    The desk reads the failure on the simulation, whose injects OpenAEV copied from the
    case scenario with new ids, while the re-run gate excludes and launches scenario
    injects. Read in OpenAEV as *user_id*: each failed inject not already a scenario
    inject, the case scenario's injects (``scenario_id``, else the case's recorded
    scenario) and, when needed for a tie, the simulation's injects. Any other key, a
    payload with no failed inject, no scenario or an OpenAEV that does not answer: the
    failed ids not in a known ``scenario_inject_ids`` are marked unresolved, so the card
    never offers an accept that removes nothing. Never fails the filing.
    """
    given = payload if isinstance(payload, dict) else None
    if given is None or execution_failure_cases.key_parts(correlation_key) is None:
        return payload
    failed = _ids(given.get(FAILED_INJECTS_KEY))
    if not failed:
        return payload
    scope = set(_ids(given.get(SCENARIO_INJECTS_KEY)))
    injector = injector_of(correlation_key)
    unknown = [i for i in failed if i not in scope]
    try:
        rows, sim_rows, reads = await _read_scenario_side(db, given, unknown, user_id)
    except Exception:  # the fault is filed whatever OpenAEV answers
        logger.info("execution fault %s: failed injects not resolved at filing", correlation_key, exc_info=True)
        rows, sim_rows, reads = [], [], []
    if rows:
        mapping = resolve_simulation_injects(
            [*reads, *({"inject_id": i} for i in failed if i not in {str(r.get("inject_id")) for r in reads})],
            rows,
            sim_rows,
        )
        return with_resolved_injects(given, mapping, rows, injector)
    if not unknown or not scope:
        return payload
    # The scenario was not read: an id outside the known scope is the simulation's, never matched.
    return with_resolved_injects(given, {i: (i if i in scope else None) for i in failed}, [], None)


async def _read_scenario_side(
    db: AsyncSession, payload: Mapping[str, Any], unknown: Sequence[str], user_id: object
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """(scenario inject rows, simulation inject rows, failed simulation inject reads) in OpenAEV (#5670)."""
    if not user_id:
        return [], [], []
    from app.integrations.providers.openaev import scenario_reads

    scenario_id = str(payload.get(SCENARIO_ID_KEY) or "").strip() or await _case_scenario(db, payload)
    if not scenario_id:
        return [], [], []
    # release False: the work item write's transaction stays open under these reads.
    cred = await product_credentials.user_creds(db, str(user_id), "openaev", release=False)
    if cred is None:
        return [], [], []
    base_url, headers = cred

    rows = scenario_reads.inject_rows(
        *await scenario_reads.scenario_injects(
            base_url, headers, scenario_id, "scenario injects at execution fault filing"
        )
    )
    if not rows:
        return [], [], []
    known = {str(r["inject_id"]) for r in rows}
    reads: list[dict[str, Any]] = []
    for inject_id in [i for i in unknown if i not in known][:_MAX_RESOLVED_READS]:
        reads += scenario_reads.inject_rows(
            *await scenario_reads.inject(
                base_url, headers, inject_id, "failed simulation inject at execution fault filing"
            )
        )
    simulation_id = str(payload.get(SIMULATION_ID_KEY) or "").strip() or next(
        (_exercise_id(r) for r in reads if _exercise_id(r)), ""
    )
    sim_rows: list[dict[str, Any]] = []
    signatures = [_signature(r) for r in rows]
    if simulation_id and any(signatures.count(_signature(r)) > 1 for r in reads):
        sim_rows = scenario_reads.inject_rows(
            *await scenario_reads.simulation_injects(
                base_url, headers, simulation_id, "simulation injects at execution fault filing"
            )
        )
    return rows, sim_rows, reads


def _exercise_id(row: Mapping[str, Any]) -> str:
    raw: object = row.get("inject_exercise")
    if isinstance(raw, Mapping):
        raw = raw.get("exercise_id")
    return str(raw or "").strip()


async def _case_scenario(db: AsyncSession, payload: Mapping[str, Any]) -> str:
    """The scenario the fault's first case recorded (#5670), else ''."""
    case = _payload_case(payload)
    if case is None:
        return ""
    case_id = uuid.UUID(case)
    events = (await case_history.events_of(db, [case_id])).get(case_id, [])
    found = validation_scenario.scenario_of(events) or {}
    return str(found.get("scenario_id") or "").strip()


def _close_empty(gate: Any, line: str, now: datetime) -> None:
    """Close a re-run gate whose every inject was excluded: no card offers an empty re-run (#5646)."""
    gate.needs_human = None
    gate.status = "cancelled"
    gate.blocked_on = None
    gate.blocked_reason = None
    gate.ask = None
    gate.result = line
    gate.last_activity_at = now
    if hasattr(gate, "completed_at"):
        gate.completed_at = now
    _prepend(gate, line)


async def release_on_answer(db: AsyncSession, failure: Any, *, option: object, now: datetime) -> int:
    """Release the re-run gates parked behind *failure* when it is answered retry, fixed or accepted; how many.

    ``retry`` and ``fixed`` (#7551): each gate also asks for the failed steps of its case
    (:func:`ask_failed_steps`), and the fault keeps the cases still to ask, for the next
    validation card when none waits now.

    ``accept`` (#5646): the gate's ``excluded_inject_ids`` gains the failed steps the
    fault names, the injector's other steps stay in the re-run; ``accept_injector``
    (and ``accept`` on a fault naming no failed step) also adds the injector to
    ``excluded_injectors``. The card says how many injects leave the re-run and how
    many are left; a gate with nothing left to run is closed, never offered. A gate
    that still waits on another fault keeps waiting. The caller commits.
    """
    answer = str(option or "").strip().casefold()
    if answer not in RELEASING_ANSWERS or not str(failure.correlation_key or "").startswith(EXECUTION_FAILURE_PREFIX):
        return 0
    failure_id = str(failure.id)
    injector = injector_of(failure.correlation_key)
    name = injector_label(failure)
    fault_payload = failure.payload if isinstance(failure.payload, Mapping) else {}
    if answer in RETRYING_ANSWERS:
        cases = execution_failure_cases.failure_cases(failure.correlation_key, fault_payload)
        if retried := [c for c in cases if failed_steps(failure.correlation_key, fault_payload, c).ids]:
            failure.payload = {**fault_payload, RETRY_CASES_KEY: retried}
    released = 0
    for gate in await _parked_on(db, failure_id):
        stored = gate.payload or {}
        empty = False
        case = gate_case(gate.correlation_key)
        if answer in ACCEPT_ANSWERS:
            injects, whole = accept_exclusion(failure, answer, case)
            case_fault = _case_fault(failure.correlation_key, fault_payload, case)
            excluded = _merged(stored.get(EXCLUDED_INJECTS_KEY), injects)
            update: dict[str, Any] = {EXCLUDED_INJECTS_KEY: excluded} if excluded else {}
            if whole and injector:
                update[EXCLUDED_INJECTORS_KEY] = _merged(stored.get(EXCLUDED_INJECTORS_KEY), [injector])
            gate.payload = {**stored, **update}
            scope = _ids(stored.get(APPROVED_INJECTS_KEY)) or _ids(case_fault.get(SCENARIO_INJECTS_KEY))
            counts = exclusion_counts(scope, excluded)
            what = f"every inject of {name}" if whole else "the failed steps only"
            if counts is None:
                removed_part = f" ({_injects_word(len(excluded))} removed)" if excluded else ""
                line = (
                    f"{NARROWED_LEAD} the failure of {name} was accepted on {failure_id}; the re-run excludes "
                    f"{what}{removed_part}."
                )
            else:
                removed, left = counts
                empty = left <= 0
                tail = f"{NOTHING_LEFT_LEAD.lower()}" if empty else f"{left} left to run"
                line = (
                    f"{NARROWED_LEAD} the failure of {name} was accepted on {failure_id}; the re-run excludes "
                    f"{what}: {_injects_word(removed)} removed, {tail}."
                )
        else:
            line = f"The execution fault {failure_id} was answered {answer}: the re-run can run."
            if case is not None:
                gate.ask, gate.payload, _ = ask_failed_steps(gate.ask, stored, failure, case)
        remaining = [str(b) for b in gate.blocked_on or [] if str(b) != failure_id]
        if empty:
            _close_empty(gate, f"{NOTHING_LEFT_LEAD}: {line}", now)
            continue
        if remaining:
            gate.blocked_on = remaining
            gate.blocked_reason = parked_reason(remaining)
            gate.last_activity_at = now
            _prepend(gate, line)
            continue
        # #6099: the card names the fault in plain words; its id stays in the description.
        _restore(gate, line, now, line.replace(f" on {failure_id}", "").replace(f" {failure_id}", ""))
        released += 1
    return released


def repair_key(failure_id: object) -> str:
    """The correlation key of the repair item a ``route`` answer files for fault *failure_id* (#5447). Pure."""
    return f"{REPAIR_KEY_PREFIX}{failure_id}"


def is_waiting_repair(blocked_reason: object) -> bool:
    """Whether a blocked reason is the one of a fault card waiting on its repair item (#5447). Pure."""
    return isinstance(blocked_reason, str) and blocked_reason.startswith(WAITS_REPAIR_LEAD)


def _repair_line(repair: Any) -> str:
    """The blocked reason of a routed fault and its notes: ids welcome, never shown on the card (#5487)."""
    return (
        f"{WAITS_REPAIR_LEAD}{repair.id} ({repair.title}): this card comes back when it ends, "
        f"to answer {EXECUTION_FAILURE_FIXED} or {EXECUTION_FAILURE_ACCEPT}."
    )


def _readable(text: str) -> bool:
    from app.services.decision_ask import unreadable_reasons

    return bool(text) and not unreadable_reasons(text)


def injector_label(failure: Any) -> str:
    """The injector of a fault in words a person reads (#5487). Pure.

    The name the desk wrote in the payload (``injector_name``), else the injector
    key when it is a readable word (never a UUID or a hexadecimal id), else
    "the injector".
    """
    payload = failure.payload if isinstance(getattr(failure, "payload", None), Mapping) else {}
    for candidate in (payload.get(INJECTOR_NAME_KEY), injector_of(getattr(failure, "correlation_key", None))):
        text = " ".join(str(candidate or "").split())[:120]
        if _readable(text):
            return text
    return FALLBACK_INJECTOR


def _execution_of(name: str) -> str:
    return "the injector's execution" if name == FALLBACK_INJECTOR else f"the {name} execution"


def waits_repair_context(name: str) -> str:
    """The card's line while the fault waits on its repair: no id, the repair is one of its links (#5487). Pure."""
    return (
        f"{WAITS_REPAIR_LEAD}of {_execution_of(name)}: this card comes back when it ends, "
        f"to answer {EXECUTION_FAILURE_FIXED} or {EXECUTION_FAILURE_ACCEPT}."
    )


def repair_ended_context(name: str) -> str:
    """The card's line once its repair ended: no id (#5487). Pure."""
    return (
        f"The repair of {_execution_of(name)} ended: answer {EXECUTION_FAILURE_FIXED} if the injector runs "
        f"again, {EXECUTION_FAILURE_ACCEPT} to re-run without it, or {EXECUTION_FAILURE_ROUTE} again."
    )


def repaired_question(name: str) -> str:
    """What the fault card asks once a person said its repair is done: no id (#7183). Pure."""
    return f"The repair of {_execution_of(name)} was reported done: does the injector run again?"


def _ask_after_repaired(failure: Any) -> None:
    """The fault card asks whether the injector runs again and recommends ``fixed`` when offered (#7183).

    ``fixed`` is not recommended at filing because the fault was just seen
    (:func:`recommendation_at_create`); a person attested the repair since, and
    the re-run checks it. ``route`` stays an option and is never recommended
    here: it would file a second repair for the fault just repaired.
    """
    if not isinstance(failure.ask, Mapping):
        return
    ask = dict(failure.ask)
    filed = {key: ask.pop(key) for key in _FILED_ASK_FIELDS if key in ask}
    ask["question"] = repaired_question(injector_label(failure))
    fixed = next(
        (
            o.get("key")
            for o in ask.get("options") or []
            if isinstance(o, Mapping) and str(o.get("key") or "").strip().casefold() == EXECUTION_FAILURE_FIXED
        ),
        None,
    )
    if fixed:
        ask["recommendation"] = fixed
    failure.ask = ask
    failure.payload = {**(failure.payload or {}), FILED_ASK_KEY: filed}


def _with_filed_ask(failure: Any) -> None:
    """The question and the recommendation :func:`_ask_after_repaired` set aside, back on the card (#7183)."""
    payload = dict(failure.payload or {})
    filed = payload.pop(FILED_ASK_KEY, None)
    if not isinstance(filed, Mapping) or not isinstance(failure.ask, Mapping):
        return
    kept = {key: value for key, value in failure.ask.items() if key not in _FILED_ASK_FIELDS}
    failure.ask = {**kept, **filed}
    failure.payload = payload


def _is_repair_line(line: str) -> bool:
    return line.startswith(WAITS_REPAIR_LEAD) or line.startswith(_REPAIR_ENDED_LEADS)


def _with_repair_context(ask: object, line: str) -> object:
    """*ask* with *line* in its context, every former repair line of the card dropped (#5487)."""
    if not isinstance(ask, Mapping):
        return ask
    kept = [x for x in str(ask.get("context") or "").split("\n") if not _is_repair_line(x.strip())]
    return _with_context_line({**ask, "context": "\n".join(kept).strip()}, line)


def repair_context_unreadable(ask: object) -> bool:
    """Whether a fault card's context holds a repair line a person cannot read (written before #5487). Pure."""
    if not isinstance(ask, Mapping):
        return False
    return any(
        _is_repair_line(x.strip()) and not _readable(x.strip()) for x in str(ask.get("context") or "").split("\n")
    )


def _repair_link(repair_id: object) -> dict[str, str]:
    base = str(settings.frontend_url or "").rstrip("/")
    return {"label": "Repair work item", "url": f"{base}/tasks/work-items/{repair_id}"}


def _with_link(ask: object, link: dict[str, str]) -> object:
    if not isinstance(ask, Mapping):
        return ask
    links = [x for x in ask.get("links") or [] if isinstance(x, Mapping) and x.get("url") != link["url"]]
    return {**ask, "links": [link, *links][:_MAX_LINKS]}


async def _case_title(db: AsyncSession, case_id: str | None) -> str | None:
    """The title of CTEM case *case_id* when it reads as words, else ``None``."""
    if not case_id:
        return None
    from app.models.ctem_case import CtemCase

    try:
        case = await db.get(CtemCase, uuid.UUID(case_id))
    except (TypeError, ValueError):
        return None
    title = " ".join(str(getattr(case, "title", "") or "").split())[:200]
    return title if _readable(title) else None


async def _open_repair(db: AsyncSession, failure: Any) -> Any:
    repair_id = (failure.payload or {}).get(REPAIR_ITEM_KEY)
    if not repair_id:
        return None
    try:
        repair = await db.get(WorkItem, uuid.UUID(str(repair_id)))
    except (TypeError, ValueError):
        return None
    return repair if repair is not None and repair.status in WORK_ITEM_OPEN_STATUSES else None


def _route_option(ask: object) -> Mapping[str, Any] | None:
    if not isinstance(ask, Mapping):
        return None
    for option in ask.get("options") or []:
        if isinstance(option, Mapping) and str(option.get("key") or "").casefold() == EXECUTION_FAILURE_ROUTE:
            return option
    return None


def repair_brief(failure: Any) -> str:
    """What the repair item asks, worded from the fault's own card (#5474). Pure.

    The fault's fix is not always the implant or the EDR integration (an inject
    refused for a missing asset group is fixed in the scenario's targeting): the
    brief repeats the card's question, its context and the ``route`` option's
    label and effect, never a fixed sentence.
    """
    ask = failure.ask if isinstance(failure.ask, Mapping) else {}
    option = _route_option(ask) or {}
    parts = [
        f"The execution fault {failure.id} ({failure.title}) was answered {EXECUTION_FAILURE_ROUTE}.",
    ]
    question = str(ask.get("question") or "").strip()
    if question:
        parts.append(f"The card asked: {question}")
    context = str(ask.get("context") or "").strip()
    if context:
        parts.append(f"Its context: {context}")
    chosen = "; ".join(
        s for s in (str(option.get("label") or "").strip(), str(option.get("effect") or "").strip()) if s
    )
    if chosen:
        parts.append(f"The answer chosen: {chosen}")
    parts.append(
        "Repair what the fault names with its owner, then complete this item. The fault's card comes back "
        f"when this item ends, to answer {EXECUTION_FAILURE_FIXED} or {EXECUTION_FAILURE_ACCEPT}; "
        "the case's re-run waits until then."
    )
    return "\n\n".join(parts)


def _fault_link(failure_id: object) -> dict[str, str]:
    base = str(settings.frontend_url or "").rstrip("/")
    return {"label": "Execution fault", "url": f"{base}/tasks/work-items/{failure_id}"}


def _readable(text: object) -> str:
    """*text* stripped, or ``""`` when a person should not read it on a card (an id, a key)."""
    value = str(text or "").strip()
    return value if value and not unreadable_reasons(value) else ""


def repair_ask(failure: Any) -> dict[str, Any]:
    """The decision card of the repair item a ``route`` answer files (#5486). Pure.

    The person who repairs says it is done (:data:`REPAIRED`) or cannot be
    done (:data:`CANNOT_REPAIR`); both end the repair and give the fault its
    card back. An attestation: the agent does not know whether the repair was
    made, so nothing is recommended. The context repeats the fault card's
    question and the ``route`` option the person chose, when they read as plain
    words.
    """
    ask = failure.ask if isinstance(failure.ask, Mapping) else {}
    option = _route_option(ask) or {}
    lines = ["The execution fault was routed for repair: repair what it names with its owner, then answer here."]
    question = _readable(ask.get("question"))
    if question:
        lines.append(f"The fault card asked: {question}")
    chosen = "; ".join(s for s in (_readable(option.get("label")), _readable(option.get("effect"))) if s)
    if chosen:
        lines.append(f"Routed to: {chosen}")
    lines.append("The case's re-test waits until the fault is answered fixed or accept.")
    value = {
        "question": "Is the execution fault repaired, so the case can be re-tested?",
        "context": "\n".join(lines),
        "kind": "attestation",
        "options": [
            {
                "key": REPAIRED,
                "label": "Repaired",
                "effect": "Ends this repair; the fault card comes back to answer fixed, accept or route again.",
            },
            {
                "key": CANNOT_REPAIR,
                "label": "Cannot repair",
                "effect": "Ends this repair; the fault card comes back recommending accept, so the re-test runs "
                "without this injector.",
                "confirm": True,
            },
        ],
        "links": [_fault_link(failure.id)],
    }
    try:
        return normalize_ask(value) or value
    except ValueError:
        # A card text the checks refuse: the fixed wording alone, still a decision for a person.
        return normalize_ask({**value, "context": lines[0]}) or value


def _with_audience(repair: Any, failure: Any, now: datetime) -> None:
    """*repair* waits for the fault card's recipients with its decision card (#5486)."""
    repair.user_id = failure.user_id
    repair.waits_for_user_id = getattr(failure, "waits_for_user_id", None)
    repair.waits_for_group_ids = getattr(failure, "waits_for_group_ids", None)
    repair.status = "blocked"
    repair.needs_human = True
    repair.ask = repair_ask(failure)
    repair.blocked_reason = f"{REPAIR_WAITS_LEAD}{failure.id} ({failure.title})"[:2000]
    repair.claimed_by_agent_id = None
    repair.claimed_by_run_id = None
    repair.claimed_at = None
    repair.last_activity_at = now


def is_repair_item(correlation_key: object) -> bool:
    """Whether *correlation_key* is the one of a repair item a ``route`` answer files. Pure."""
    return str(correlation_key or "").startswith(REPAIR_KEY_PREFIX)


async def route_on_answer(db: AsyncSession, failure: Any, *, option: object, now: datetime) -> Any:
    """A fault answered ``route`` files its repair item and waits on it (#5447); the repair item, else ``None``.

    The repair item is owned by the fault's owner, linked to the fault and its
    case, and waits for the fault card's recipients with a decision card
    (#5486, :func:`repair_ask`): no agent inbox takes that prefix, so a repair
    filed open reached nobody. The fault keeps its card and its kept answer
    (off the person's lists) and is blocked on the repair: the repair answered
    gives the card back (:func:`end_repair_on_answer`), and so does the
    dependency sweep when it ends another way (:func:`restore_after_repair`).
    A repair still open is reused. The case's re-run gate stays parked. Any
    other item or answer changes nothing. The caller commits.
    """
    if str(option or "").strip().casefold() != EXECUTION_FAILURE_ROUTE:
        return None
    if not str(failure.correlation_key or "").startswith(EXECUTION_FAILURE_PREFIX):
        return None
    # Routed again after a repair: the new repair is worded from the fault, not from "does it run again".
    _with_filed_ask(failure)
    repair = await _open_repair(db, failure)
    name = injector_label(failure)
    if repair is None:
        injector = injector_of(failure.correlation_key)
        case_id = failure_case(failure.correlation_key, failure.payload)
        case_title = await _case_title(db, case_id)
        about = f" on the case {case_title}" if case_title else ""
        repair = WorkItem(
            id=uuid.uuid4(),
            user_id=failure.user_id,
            is_company_managed=bool(failure.is_company_managed),
            workspace_id=failure.workspace_id,
            owner_agent_id=failure.owner_agent_id,
            created_by_agent_id=failure.owner_agent_id,
            title=f"Repair the execution of {name}{about}"[:500],
            description=(
                f"{repair_brief(failure)}"
                f"\n\nThe fault, as filed:\n{str(failure.description or '')[-_REPAIR_BRIEF_CHARS:]}"
            ),
            payload={
                REPAIR_OF_KEY: str(failure.id),
                **({"case_id": case_id} if case_id else {}),
                **({"injector_id": injector} if injector else {}),
            },
            status="blocked",
            priority=failure.priority or "medium",
            correlation_key=repair_key(failure.id),
            source="agent",
            last_activity_at=now,
        )
        _with_audience(repair, failure, now)
        db.add(repair)
        await db.flush()
    elif stranded_repair(repair):
        # A repair filed before #5486 with nobody to answer it: it waits for the card's recipients now.
        _with_audience(repair, failure, now)
    line = _repair_line(repair)
    failure.payload = {**(failure.payload or {}), REPAIR_ITEM_KEY: str(repair.id)}
    failure.status = "blocked"
    failure.blocked_on = _merged(failure.blocked_on, [str(repair.id)])
    failure.blocked_reason = line
    failure.ask = _with_link(_with_repair_context(failure.ask, waits_repair_context(name)), _repair_link(repair.id))
    failure.last_activity_at = now
    _prepend(failure, f"Routed: repair item {repair.id} filed; {line}")
    return repair


def routed_without_repair(item: Any) -> bool:
    """Whether an open fault holds a ``route`` answer and names no repair item (#5474). Pure.

    A fault answered ``route`` before :func:`route_on_answer` existed kept its
    answer with nothing routed; the tick sweep routes it.
    """
    if not str(getattr(item, "correlation_key", None) or "").startswith(EXECUTION_FAILURE_PREFIX):
        return False
    if getattr(item, "status", None) not in WORK_ITEM_OPEN_STATUSES:
        return False
    payload = item.payload if isinstance(item.payload, Mapping) else {}
    answer = payload.get("answer")
    if not isinstance(answer, Mapping) or str(answer.get("option") or "").casefold() != EXECUTION_FAILURE_ROUTE:
        return False
    return not payload.get(REPAIR_ITEM_KEY)


async def route_unrouted_answers(*, now: datetime | None = None, limit: int = 50) -> int:
    """The tick sweep: route every fault answered ``route`` that has no repair item (#5474); how many.

    The faults answered before the routing shipped are routed as an answer
    given now would be (:func:`route_on_answer`); a fault routed once names its
    repair and is never routed again here. Run by the scheduler tick before the
    kept-answer backstop. A system write.
    """
    from app.core.database import async_session

    now = now or datetime.now(UTC)
    routed = 0
    filed: list[Any] = []
    async with async_session() as db:
        option = cast(WorkItem.payload, JSONB)["answer"]["option"].astext
        rows = (
            (
                await db.execute(
                    select(WorkItem)
                    .where(
                        WorkItem.correlation_key.startswith(EXECUTION_FAILURE_PREFIX, autoescape=True),
                        WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES),
                        when_json_parseable(WorkItem.payload, option == EXECUTION_FAILURE_ROUTE),
                    )
                    .order_by(WorkItem.created_at.asc())
                    .limit(max(int(limit), 1))
                )
            )
            .scalars()
            .all()
        )
        for item in rows:
            if not routed_without_repair(item):
                continue
            repair = await route_on_answer(db, item, option=EXECUTION_FAILURE_ROUTE, now=now)
            if repair is not None:
                routed += 1
                filed.append(repair)
        await db.commit()
    # The repairs wait for a person: their recipients hear it now (#5486).
    await publish_waiting(filed)
    return routed


async def restore_after_repair(db: AsyncSession, item_id: uuid.UUID, *, note: str, now: datetime) -> bool:
    """The dependency sweep: a fault whose repair item ended gets its card back on the person's list (#5447).

    The kept ``route`` answer is set aside (``routed_answer``), so the card asks
    again for ``fixed`` or ``accept``; whether it did. The caller commits.
    """
    failure: Any = await db.get(WorkItem, item_id)
    if failure is None or failure.status != "blocked" or not is_waiting_repair(failure.blocked_reason):
        return False
    payload = dict(failure.payload or {})
    answer = payload.pop("answer", None)
    if answer is not None:
        payload[ROUTED_ANSWER_KEY] = answer
    failure.payload = payload
    failure.blocked_on = None
    failure.blocked_reason = None
    failure.needs_human = True
    line = repair_ended_context(injector_label(failure))
    failure.ask = _with_repair_context(failure.ask, line)
    failure.last_activity_at = now
    # The description keeps what the sweep said, ids included; the card does not (#5487).
    _prepend(failure, f"{line} ({note})")
    return True


async def rewrite_routed_contexts(*, limit: int = 200) -> int:
    """The tick sweep: the repair line of a fault card written with ids before #5487 rewritten; how many.

    A card routed or restored before the fix showed the repair item id and the
    raw injector id in its context: the line is replaced by the id-free one of
    its state (waiting on the repair, or the repair ended). Idempotent: a card
    whose repair lines are readable is never written. A system write.
    """
    from app.core.database import async_session

    rewritten = 0
    async with async_session() as db:
        rows = (
            (
                await db.execute(
                    select(WorkItem)
                    .where(
                        WorkItem.correlation_key.startswith(EXECUTION_FAILURE_PREFIX, autoescape=True),
                        WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES),
                    )
                    .order_by(WorkItem.created_at.asc())
                    .limit(max(int(limit), 1))
                )
            )
            .scalars()
            .all()
        )
        for item in rows:
            if not repair_context_unreadable(item.ask):
                continue
            name = injector_label(item)
            waiting = is_waiting_repair(item.blocked_reason)
            ask: Any = _with_repair_context(
                item.ask, waits_repair_context(name) if waiting else repair_ended_context(name)
            )
            item.ask = ask
            rewritten += 1
        if rewritten:
            await db.commit()
    return rewritten


async def end_repair_on_answer(db: AsyncSession, repair: Any, *, option: object, now: datetime) -> Any:
    """A repair item answered on its card ends, and its fault gets its card back (#5486); that fault, else ``None``.

    :data:`REPAIRED` ends it done, :data:`CANNOT_REPAIR` cancelled; the fault
    the repair names is given its card back at once (:func:`restore_after_repair`).
    After :data:`REPAIRED` it asks whether the injector runs again and recommends
    ``fixed``, or nothing on a card without it (#7183); after
    :data:`CANNOT_REPAIR` it recommends ``accept``. The case's re-run gate stays
    parked until the fault is answered ``fixed`` or ``accept``. Any other item or
    answer changes nothing. The caller commits.
    """
    answer = str(option or "").strip().casefold()
    if answer not in (REPAIRED, CANNOT_REPAIR) or not is_repair_item(repair.correlation_key):
        return None
    repaired = answer == REPAIRED
    repair.status = "done" if repaired else "cancelled"
    repair.completed_at = now
    repair.result = (
        "Repaired, said by the person: the execution fault's card is back to answer fixed, accept or route."
        if repaired
        else "Cannot repair, said by the person: the execution fault's card is back, recommending accept."
    )
    repair.needs_human = None
    repair.blocked_on = None
    repair.blocked_on_refs = None
    repair.blocked_reason = None
    repair.claimed_by_agent_id = None
    repair.claimed_by_run_id = None
    repair.claimed_at = None
    repair.last_activity_at = now
    failure_id = execution_failure_cases.uuid_text((repair.payload or {}).get(REPAIR_OF_KEY))
    if failure_id is None:
        return None
    # Read on the card: the words of the answer, never the repair's id.
    note = "the person answered repaired" if repaired else "the person answered it cannot be repaired"
    if not await restore_after_repair(db, uuid.UUID(failure_id), note=note, now=now):
        return None
    failure: Any = await db.get(WorkItem, uuid.UUID(failure_id))
    if repaired:
        _ask_after_repaired(failure)
        return failure
    ask = getattr(failure, "ask", None)
    if isinstance(ask, Mapping) and any(
        isinstance(o, Mapping) and str(o.get("key") or "").casefold() == EXECUTION_FAILURE_ACCEPT
        for o in ask.get("options") or []
    ):
        failure.ask = {**ask, "recommendation": EXECUTION_FAILURE_ACCEPT}
    return failure


def stranded_repair(item: Any) -> bool:
    """Whether *item* is a repair item filed before #5486 with no person to answer it. Pure."""
    if not is_repair_item(getattr(item, "correlation_key", None)):
        return False
    return getattr(item, "status", None) == "open" and not getattr(item, "needs_human", None)


async def publish_waiting(items: Sequence[Any]) -> None:
    """Raise ``work_item.needs_human`` for repair items that now wait for a person (#5486); never raises.

    Called after the commit, so the recipients are told within the tick.
    """
    if not items:
        return
    from app.services.platform_events import publish_many
    from app.services.work_item import created_events

    events = [event for item in items for event in created_events(item)]
    try:
        await publish_many(events)
    except Exception as exc:  # best-effort: the write already landed
        logger.warning("Repair item events not published: %s", exc)


async def give_repairs_an_audience(*, now: datetime | None = None, limit: int = 50) -> int:
    """The tick sweep: an open repair item filed before #5486 waits for its fault's recipients; how many.

    Its fault still waiting on it: the repair gets the fault card's recipients
    and its decision card (:func:`repair_ask`), as a repair filed now does. Its
    fault gone or finished: nothing is left to repair, it is cancelled.
    Idempotent: a repair already waiting for a person is never touched. A
    system write.
    """
    from app.core.database import async_session

    now = now or datetime.now(UTC)
    carried: list[Any] = []
    changed = 0
    async with async_session() as db:
        rows = (
            (
                await db.execute(
                    select(WorkItem)
                    .where(
                        WorkItem.correlation_key.startswith(REPAIR_KEY_PREFIX, autoescape=True),
                        WorkItem.status == "open",
                    )
                    .order_by(WorkItem.created_at.asc())
                    .limit(max(int(limit), 1))
                )
            )
            .scalars()
            .all()
        )
        for repair in rows:
            if not stranded_repair(repair):
                continue
            failure_id = execution_failure_cases.uuid_text((repair.payload or {}).get(REPAIR_OF_KEY))
            failure = await db.get(WorkItem, uuid.UUID(failure_id)) if failure_id else None
            if failure is None or failure.status not in WORK_ITEM_OPEN_STATUSES:
                repair.status = "cancelled"
                repair.completed_at = now
                repair.result = "The execution fault this repair was filed for is no longer open: nothing to repair."
                repair.last_activity_at = now
                changed += 1
                continue
            _with_audience(repair, failure, now)
            _prepend(repair, "Carried over (#5486): this repair now waits for the fault card's recipients.")
            carried.append(repair)
            changed += 1
        await db.commit()
    await publish_waiting(carried)
    return changed


async def restore_parked(db: AsyncSession, item_id: uuid.UUID, *, note: str, now: datetime) -> bool:
    """The dependency sweep's backstop: a parked gate whose faults all ended gets its card back; whether it did.

    The caller commits.
    """
    gate = await db.get(WorkItem, item_id)
    if gate is None or gate.status != "blocked" or not is_parked(gate.blocked_reason):
        return False
    if (case := gate_case(gate.correlation_key)) is not None:
        # A gate filed while its fault was being answered asks for the failed steps like any other (#7551).
        for fault in await _pending_retries(db, case):
            gate.ask, gate.payload, _ = ask_failed_steps(gate.ask, gate.payload, fault, case)
    _restore(
        gate,
        f"The execution fault this re-run waited on ended ({note}): the re-run is asked again.",
        now,
        RESTORED_CARD_LINE,
    )
    return True


__all__ = [
    "ACCEPT_ANSWERS",
    "APPROVED_INJECTS_KEY",
    "ASSET_ID_KEY",
    "ASSET_NAME_KEY",
    "ASSET_SCOPE",
    "CANNOT_REPAIR",
    "EXCLUDED_INJECTORS_KEY",
    "EXCLUDED_INJECTS_KEY",
    "FAILED_INJECTS_KEY",
    "FAILED_NAMES_KEY",
    "FAILED_SIMULATION_INJECTS_KEY",
    "FAILURE_IDS_KEY",
    "FILED_ASK_KEY",
    "GATE_IDS_KEY",
    "GATE_ID_KEY",
    "INJECTOR_INJECTS_KEY",
    "INJECTOR_NAME_KEY",
    "JOINED_STEPS_KEY",
    "NEXT_VALIDATION_KEY",
    "NOTHING_LEFT_LEAD",
    "RELEASING_ANSWERS",
    "REPAIRED",
    "REPAIR_ITEM_KEY",
    "REPAIR_KEY_PREFIX",
    "REPAIR_WAITS_LEAD",
    "RETRIED_FAULTS_KEY",
    "RETRYING_ANSWERS",
    "RETRY_CASES_KEY",
    "ROUTE_TARGET_LEAD",
    "SCENARIO_ID_KEY",
    "SCENARIO_INJECTS_KEY",
    "SIMULATION_ID_KEY",
    "UNRESOLVED_INJECTS_KEY",
    "VALIDATION_GATE_PREFIX",
    "CreateLink",
    "FailedSteps",
    "accept_effect",
    "accept_effects_at_create",
    "accept_exclusion",
    "ask_failed_steps",
    "asks_failed_steps_again",
    "asset_of",
    "drafted_change",
    "end_repair_on_answer",
    "exclusion_counts",
    "failed_steps",
    "failure_case",
    "fault_card_at_create",
    "fault_kind",
    "former_keys",
    "gate_case",
    "give_repairs_an_audience",
    "injector_inject_ids_of",
    "injector_label",
    "injector_of",
    "is_parked",
    "is_repair_item",
    "is_waiting_repair",
    "join_case",
    "joined_case_line",
    "legacy_key",
    "link_at_create",
    "next_validation_note",
    "open_failure_ids",
    "parked_reason",
    "publish_waiting",
    "recommendation_at_create",
    "release_on_answer",
    "repair_ask",
    "repair_brief",
    "repair_context_unreadable",
    "repair_ended_context",
    "repair_key",
    "repaired_question",
    "resolve_failed_injects_at_create",
    "resolve_simulation_injects",
    "restore_after_repair",
    "restore_parked",
    "retry_effect",
    "rewrite_routed_contexts",
    "route_on_answer",
    "route_unrouted_answers",
    "routed_without_repair",
    "same_case",
    "scoped_key",
    "stranded_repair",
    "waits_repair_context",
    "with_resolved_injects",
]
