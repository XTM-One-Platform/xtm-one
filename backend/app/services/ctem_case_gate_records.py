# SPDX-License-Identifier: Apache-2.0

"""One resolved decision record per gate of a CTEM case (#1518).

The case page drew its gate cards from the newest ``gate`` event alone, so an
answered decision read "Waited for a person" until a run wrote the answer on
the case, and the card had nothing to say about the answer itself. Here each
gate of the case is resolved from both sources:

* the ``decisions`` row (dev-docs/human-gates.md G2) of the gate's work item,
  the source of truth of who answered, when, from which surface, which option
  and with which comment;
* the case's ``gate`` events (``ctem_case_loop.record_gate``), which say when
  the gate was asked, whether it passed automatically and why.

An answered decision is answered whether or not the case event was written
(``recorded_on_case`` says which). Pure: no I/O; ``ctem_case_gate_records_view``
does the reads with the viewer's visibility.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

from app.services.ctem_case_audit import GATE_PHASE

#: Record statuses.
WAITING = "waiting"
ANSWERED = "answered"
PASSED_AUTOMATICALLY = "passed_automatically"
EXPIRED = "expired"
CANCELLED = "cancelled"
STATUSES: tuple[str, ...] = (WAITING, ANSWERED, PASSED_AUTOMATICALLY, EXPIRED, CANCELLED)

#: Why a gate ran without a person (or waited), the kinds the backend writes.
REASON_KINDS: tuple[str, ...] = (
    "runbook",
    "within_threshold",
    "above_threshold",
    "loss_unknown",
    "fleet_level",
    "person",
)

#: The correlation keys of the work item a waiting gate opens, by gate key, for one case id
#: (``builtin_agents.CTEM_*_GATE_PREFIXES``: the personas and the "Gate answered" trigger use them).
GATE_ITEM_PREFIXES: dict[str, tuple[str, ...]] = {
    # #2798: the close at scoping of a case proven not affected, apart from the end-of-loop close.
    "ctem.scoping.not_relevant": ("ctem:scoping-not-relevant:",),
    "ctem.analyst_review": ("ctem:review:",),
    "ctem.validation.non_readonly": ("ctem:validation:", "ctem:f2:validate:"),
    "ctem.remediation.decision": ("ctem:remediation:",),
    "ctem.mobilize": ("ctem:f1:case-mobilize:", "ctem:f2:mobilize:"),
    # #2464: every gate of the catalog has its own key, so its record names its item and the page answers it.
    "ctem.production_change": ("ctem:production-change:",),
    "ctem.accept_risk": ("ctem:accept-risk:",),
    "ctem.close_without_retest": ("ctem:close-without-retest:",),
}

_DECISION_STATUS = {"open": WAITING, "answered": ANSWERED, "expired": EXPIRED, "cancelled": CANCELLED}
_EVENT_STATUS = {
    "waited": WAITING,
    "answered": ANSWERED,
    "passed_automatically": PASSED_AUTOMATICALLY,
    # A wait that ended with no answer (#4777): its decision withdrawn or the case closed.
    "cancelled": CANCELLED,
}
_RUNBOOK = re.compile(r"pre-approved runbook (.+?)(?: \([^()]*\))?$", re.I)


def item_keys(case_id: str) -> dict[str, str]:
    """``{correlation key: gate key}`` of every work item a gate of *case_id* may open."""
    return {prefix + case_id: gate for gate, prefixes in GATE_ITEM_PREFIXES.items() for prefix in prefixes}


def other_key(correlation_key: str, case_id: str) -> str | None:
    """The record key of a decision filed outside the gate catalog (#2782): its correlation key without the case id.

    ``ctem:evidence:<case id>`` answers ``ctem:evidence``; a key of the catalog
    (:func:`item_keys`), of another case or outside ``ctem:`` answers ``None``.
    """
    key = str(correlation_key or "")
    if not case_id or not key.startswith("ctem:") or not key.endswith(case_id) or key in item_keys(case_id):
        return None
    return key[: -len(case_id)].rstrip(":") or None


def _parse(at: Any) -> datetime | None:
    if isinstance(at, datetime):
        return at if at.tzinfo else at.replace(tzinfo=UTC)
    if not isinstance(at, str) or not at:
        return None
    try:
        parsed = datetime.fromisoformat(at)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _iso(at: Any) -> str | None:
    parsed = _parse(at)
    return parsed.isoformat() if parsed else None


def reason_kind(reason: str | None, outcome: str | None) -> dict[str, Any] | None:
    """The kind of reason a ``gate`` event carries, ``{kind, runbook?}``; ``person`` for an answer."""
    if outcome == "answered":
        return {"kind": "person"}
    if outcome == CANCELLED:
        # Nobody answered and no policy ran it (#4777): no reason to name.
        return None
    text = (reason or "").strip()
    if not text and outcome != PASSED_AUTOMATICALLY:
        return None
    found = _RUNBOOK.search(text)
    if found:
        return {"kind": "runbook", "runbook": found.group(1).strip()}
    lowered = text.lower()
    if "within the approval threshold" in lowered:
        return {"kind": "within_threshold"}
    if "above the approval threshold" in lowered:
        return {"kind": "above_threshold"}
    if "expected loss is unknown" in lowered:
        return {"kind": "loss_unknown"}
    return {"kind": "fleet_level"}


def option_label(ask: Mapping[str, Any] | None, key: str | None) -> str | None:
    """The label of option *key* in an ask (``None`` when the ask does not list it)."""
    if not key:
        return None
    for option in (ask or {}).get("options") or []:
        if str(option.get("key", "")).casefold() == str(key).casefold():
            return str(option.get("label") or option.get("key"))
    return None


#: An answer the case names by a word, not by a person: the analyst's mark in
#: OpenCTI (``ctem_analyst_mark``) and the tool's default ``by`` ("a person").
_NOT_A_NAME = re.compile(r"analyst'?s? mark|^\s*a person\s*$", re.I)


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


def _person(raw: Any, names: Mapping[str, str]) -> dict[str, Any] | None:
    """``{id, name}`` of who answered; a free-text ``by`` (a person's name, #2256) is its own name.

    The CTEM case tools record a gate answer with ``by`` = the person's name as
    text when the agent knows no user id, so the name is kept rather than left
    as an id nobody resolves (the card then fell back to the recording agent).
    """
    if not raw:
        return None
    ident = str(raw)
    name = names.get(ident)
    if name is None and not _is_uuid(ident) and not _NOT_A_NAME.search(ident):
        name = ident.strip() or None
    return {"id": ident, "name": name}


def _recipient(raw: str | None, names: Mapping[str, str]) -> dict[str, Any] | None:
    """``user:<id>`` / ``group:<id>`` / ``company`` / ``admins`` as ``{type, id?, name?}``."""
    if not raw:
        return None
    kind, _, ident = raw.partition(":")
    if kind == "user":
        return {"type": "user", "id": ident, "name": names.get(ident)}
    if kind == "group":
        return {"type": "group", "id": ident, "name": names.get(ident)}
    return {"type": kind}


def _gate_events(history: Iterable[Mapping[str, Any]], key: str) -> list[Mapping[str, Any]]:
    events = [e for e in history if e.get("kind") == "gate" and e.get("from") == key and e.get("to") in _EVENT_STATUS]
    return sorted(events, key=lambda e: _parse(e.get("at")) or datetime.min.replace(tzinfo=UTC))


def _next_event(history: Iterable[Mapping[str, Any]], after: datetime | None, key: str) -> dict[str, Any] | None:
    """The first event of the case after the answer that is not the same gate: what the answer unblocked."""
    if after is None:
        return None
    best: tuple[datetime, Mapping[str, Any]] | None = None
    for event in history:
        at = _parse(event.get("at"))
        if at is None or at <= after or (event.get("kind") == "gate" and event.get("from") == key):
            continue
        if best is None or at < best[0]:
            best = (at, event)
    if best is None:
        return None
    event = best[1]
    return {
        "at": best[0].isoformat(),
        "kind": event.get("kind"),
        # The words the History timeline draws for the event read these (a state's new value, a gate and its outcome).
        "from": event.get("from"),
        "to": event.get("to"),
        "headline": event.get("headline"),
        "actor_type": event.get("actor_type"),
        "actor_name": event.get("actor_name"),
        "refs": event.get("refs") or [],
    }


_TERMINAL_ITEM_STATUSES = frozenset({"done", "cancelled"})


def open_gate_items(items: Iterable[Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    """The newest open ``needs_human`` item of each gate, ``{gate key: item}`` (#4643).

    *items* are the gate work items the viewer may read, each carrying its gate
    key in ``_gate`` (``ctem_case_gate_records_view._gate_items``). An item is
    open when it waits for a person (``needs_human``) and is not done or
    cancelled, whatever its status otherwise (a blocked item waits all the same):
    the reading of ``ctem_gate_order.pending_decisions``, so the page and
    ``get_ctem_case`` name the same open decisions.
    """
    found: dict[str, Mapping[str, Any]] = {}
    for item in items:
        gate = item.get("_gate")
        if not gate or not item.get("id") or not item.get("needs_human"):
            continue
        if str(item.get("status") or "") in _TERMINAL_ITEM_STATUSES:
            continue
        kept = found.get(gate)
        if kept is None or (_parse(item.get("created_at")) or datetime.min.replace(tzinfo=UTC)) > (
            _parse(kept.get("created_at")) or datetime.min.replace(tzinfo=UTC)
        ):
            found[gate] = item
    return found


def _open_entry(gate: str, item: Mapping[str, Any], by_item: Mapping[str, Mapping[str, Any]]) -> Mapping[str, Any]:
    """The decision entry of a gate's open item: its own ``decisions`` row, else one built from the item.

    An item filed without a ``decisions`` row (the SLA re-file before #4326) is
    still an open decision: its record reads waiting from the item's own dates.
    """
    item_id = str(item.get("id"))
    own = by_item.get(item_id)
    if own is not None:
        return own
    ask = item.get("ask") or {}
    return {
        "gate": gate,
        "work_item_id": item_id,
        "created_by_agent_id": item.get("created_by_agent_id"),
        "decision": {
            "status": "open",
            "ask": ask,
            "created_at": item.get("created_at"),
            # The card's deadline first, as pending_decisions reads it (#4975).
            "deadline": ask.get("deadline") or item.get("due_at"),
        },
    }


def resolve(
    history: list[dict[str, Any]],
    decisions: Iterable[Mapping[str, Any]],
    *,
    names: Mapping[str, str] | None = None,
    now: datetime | None = None,
    filed: Mapping[str, bool] | None = None,
    open_items: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """One record per gate the case met, in the CTEM order of ``GATE_PHASE``.

    *history* is the annotated history (``ctem_case_audit.annotate``);
    *decisions* the decision rows of the case's gate work items the viewer may
    read, each ``{gate, work_item_id, created_by_agent_id?, decision}`` where
    ``decision`` holds the row's ``id, public_id, status, ask, recipient,
    answer, answered_by, answered_at, surface, deadline, created_at``.
    *names* maps the user, group and agent ids the viewer may see to names.
    *filed* says, by gate key, whether an open decision item of the gate exists
    for anyone (``ctem_gate_order.open_gate_item_keys``, #1954); a waiting record
    carries it as ``decision_filed`` (``None`` when unknown).
    *open_items* is :func:`open_gate_items`: a gate with an open item resolves to
    that item and reads waiting (#4643), so an older answered or cancelled row,
    a missing row or an expired one never hides a decision ``get_ctem_case``
    lists in ``pending_decisions``.
    """
    names = names or {}
    now = now or datetime.now(UTC)
    open_items = open_items or {}
    rows: dict[str, Mapping[str, Any]] = {}
    by_item: dict[str, Mapping[str, Any]] = {}
    for entry in decisions:
        gate = entry.get("gate")
        decision = entry.get("decision") or {}
        if not gate:
            continue
        item_id = str(entry.get("work_item_id") or "")
        if item_id:
            kept_row = by_item.get(item_id)
            # The newest row of an item wins (an item asked again opens a new one).
            if kept_row is None or (_parse(decision.get("created_at")) or datetime.min.replace(tzinfo=UTC)) >= (
                _parse((kept_row.get("decision") or {}).get("created_at")) or datetime.min.replace(tzinfo=UTC)
            ):
                by_item[item_id] = entry
        kept = rows.get(gate)
        # The newest decision of a gate wins (a gate asked again opens a new one).
        if kept is None or (_parse(decision.get("created_at")) or datetime.min.replace(tzinfo=UTC)) >= (
            _parse((kept.get("decision") or {}).get("created_at")) or datetime.min.replace(tzinfo=UTC)
        ):
            rows[gate] = entry
    records: list[dict[str, Any]] = []
    for gate in GATE_PHASE:
        events = _gate_events(history, gate)
        chosen = rows.get(gate)
        open_item = open_items.get(gate)
        if open_item is not None:
            # The open item is the decision the case waits on (#4643): never an older row of the gate.
            chosen = _open_entry(gate, open_item, by_item)
        if not events and chosen is None:
            continue
        record = _record(gate, events, chosen, history, names, now, open_item=open_item is not None)
        # A gate can read waiting with no decision anyone can answer (#1954): the page says so.
        record["decision_filed"] = (filed or {}).get(gate) if record["status"] == WAITING else None
        record["title"] = _launch_title(open_item) if record["status"] == WAITING else None
        records.append(record)
    return records


def _launch_title(item: Mapping[str, Any] | None) -> str | None:
    """The title of a gate *item* filed for a launch on another validation platform (#6849), else ``None`` (pure).

    The gate's own label names the OpenAEV action, which such a decision never starts.
    """
    from app.services.ctem_copy_simulation import LAUNCH_KEY

    payload = (item or {}).get("payload")
    if item is None or not isinstance(payload, Mapping) or not payload.get(LAUNCH_KEY):
        return None
    return str(item.get("title") or "") or None


def _record(
    gate: str,
    events: list[Mapping[str, Any]],
    entry: Mapping[str, Any] | None,
    history: list[dict[str, Any]],
    names: Mapping[str, str],
    now: datetime,
    *,
    open_item: bool = False,
) -> dict[str, Any]:
    last = events[-1] if events else None
    asked = next((e for e in reversed(events) if e.get("to") == "waited"), None)
    answered_event = next((e for e in reversed(events) if e.get("to") == "answered"), None)
    decision = (entry or {}).get("decision") or {}
    status = _EVENT_STATUS.get(str(last.get("to")), WAITING) if last else WAITING
    row_status = _DECISION_STATUS.get(decision.get("status") or "")
    last_at = _parse(last.get("at")) if last else None
    row_at = _parse(decision.get("answered_at")) or _parse(decision.get("created_at"))
    # The decision row wins when it says more than the case does: an answer,
    # an expiry or a cancellation the case has not recorded yet, or a newer ask.
    row_newer = bool(row_at and last_at and row_at >= last_at)
    pass_after_ask = bool(
        status == PASSED_AUTOMATICALLY and row_status == WAITING and last_at and row_at and last_at > row_at
    )
    if row_status and (status == WAITING or last is None or row_newer) and not pass_after_ask:
        status = row_status
    # An open item waits for a person whatever the case events or its expired row say (#4643);
    # only its own answer, recorded before the platform cleared the item, reads answered.
    if open_item and row_status != ANSWERED:
        status = WAITING
    answer = decision.get("answer") or {}
    answered_at = _parse(decision.get("answered_at")) or (
        _parse(answered_event.get("at")) if answered_event is not None and status == ANSWERED else None
    )
    answered_by = decision.get("answered_by") or (
        answered_event.get("reason") if answered_event is not None and status == ANSWERED else None
    )
    option_key = answer.get("option") or (
        answered_event.get("evidence") if answered_event is not None and status == ANSWERED else None
    )
    asked_at = _parse(decision.get("created_at")) or (_parse(asked.get("at")) if asked is not None else None)
    end = answered_at if status == ANSWERED else (now if status == WAITING else None)
    wait_seconds = round((end - asked_at).total_seconds(), 1) if end and asked_at and end >= asked_at else None
    policy = last if status == PASSED_AUTOMATICALLY else None
    agent_id = (entry or {}).get("created_by_agent_id") or (
        asked.get("actor") if asked is not None and asked.get("actor_type") == "agent" else None
    )
    return {
        "key": gate,
        "phase": GATE_PHASE.get(gate),
        "status": status,
        "asked_at": asked_at.isoformat() if asked_at else None,
        "asked_of": _recipient(decision.get("recipient"), names),
        "asked_by_agent": {"id": str(agent_id), "name": names.get(str(agent_id))} if agent_id else None,
        "deadline": _iso(decision.get("deadline")),
        "answered_at": answered_at.isoformat() if answered_at and status == ANSWERED else None,
        "answered_by": _person(answered_by, names) if status == ANSWERED else None,
        "surface": decision.get("surface") if status == ANSWERED else None,
        "option": (
            {
                "key": str(option_key),
                "label": answer.get("label") or option_label(decision.get("ask"), option_key),
            }
            if option_key and status == ANSWERED
            else None
        ),
        "comment": (answer.get("text") or None) if status == ANSWERED else None,
        "reason": reason_kind(policy.get("reason"), PASSED_AUTOMATICALLY) if policy is not None else None,
        "passed_at": _iso(policy.get("at")) if policy is not None else None,
        # When a cancelled decision was withdrawn (#4805): the row's last write, so the page dates it like the others.
        "cancelled_at": _iso(decision.get("updated_at")) if status == CANCELLED else None,
        "wait_seconds": wait_seconds,
        "decision_id": decision.get("public_id"),
        "work_item_id": (entry or {}).get("work_item_id"),
        # False while the answer is on the decision but no ``gate answered`` event was written on the case yet.
        "recorded_on_case": status != ANSWERED or answered_event is not None,
        "next": _next_event(history, answered_at or (_parse(policy.get("at")) if policy is not None else None), gate)
        if status in (ANSWERED, PASSED_AUTOMATICALLY)
        else None,
    }


def resolve_others(
    items: Iterable[Mapping[str, Any]],
    decisions: Mapping[str, Mapping[str, Any]],
    *,
    case_id: str,
    names: Mapping[str, str] | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """One record per open decision of the case keyed outside the gate catalog (#2782), oldest asked first.

    *items* are the open ``needs_human`` work items the viewer may read, keyed
    ``ctem:<x>:<case id>``; *decisions* their ``decisions`` rows by work item id
    (the shape :func:`resolve` reads). Each record has the shape of a gate record,
    its ``key`` the item's key without the case id, plus the item's ``title``, so
    the page draws it with the same decision card. A catalog gate's item is never
    listed here: :func:`resolve` already draws it.
    """
    names = names or {}
    now = now or datetime.now(UTC)
    records: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in items:
        key = other_key(str(item.get("correlation_key") or ""), case_id)
        item_id = str(item.get("id") or "")
        if key is None or not item_id or item_id in seen:
            continue
        seen.add(item_id)
        entry = {
            "work_item_id": item_id,
            "created_by_agent_id": item.get("created_by_agent_id"),
            "decision": dict(decisions.get(item_id) or {}),
        }
        record = _record(key, [], entry, [], names, now)
        record["phase"] = None
        record["title"] = item.get("title") or None
        record["decision_filed"] = True if record["status"] == WAITING else None
        record["deadline"] = record["deadline"] or _iso(item.get("due_at"))
        record["asked_at"] = record["asked_at"] or _iso(item.get("created_at"))
        records.append(record)
    return sorted(records, key=lambda r: r.get("asked_at") or "")


def attach(history: list[dict[str, Any]], records: Iterable[Mapping[str, Any]]) -> None:
    """Extend ``answer`` on the newest waiting gate event of each record with the decision record.

    The History timeline (#1490) reads a waiting gate and its answer as one
    story from ``answer``; the record adds what the case event never carried
    (option label, comment, surface, wait) and fills ``answer`` when the case
    event lags the decision. In place.
    """
    for record in records:
        if record.get("status") not in (ANSWERED, EXPIRED, CANCELLED):
            continue
        asked = None
        for event in history:
            if event.get("kind") != "gate" or event.get("from") != record.get("key") or event.get("to") != "waited":
                continue
            if asked is None or (_parse(event.get("at")) or datetime.min.replace(tzinfo=UTC)) >= (
                _parse(asked.get("at")) or datetime.min.replace(tzinfo=UTC)
            ):
                asked = event
        if asked is None:
            continue
        current = dict(asked.get("answer") or {})
        by = record.get("answered_by") or {}
        option = record.get("option") or {}
        current.setdefault("at", record.get("answered_at"))
        current.setdefault("outcome", record.get("status"))
        current.setdefault("by", by.get("id"))
        current.setdefault("option", option.get("key"))
        current.update(
            {
                "by_name": by.get("name"),
                "option_label": option.get("label"),
                "comment": record.get("comment"),
                "surface": record.get("surface"),
                "wait_seconds": record.get("wait_seconds"),
                "recorded_on_case": record.get("recorded_on_case"),
                "decision_id": record.get("decision_id"),
                "work_item_id": record.get("work_item_id"),
            }
        )
        asked["answer"] = current
