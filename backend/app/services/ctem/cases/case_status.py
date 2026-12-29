# SPDX-License-Identifier: Apache-2.0

"""The status a CTEM case is in, moved by the loop itself (#1503).

A case walks a fixed set of statuses (``models/ctem_case.CASE_STATES``):
``new`` -> ``analyzing`` -> ``waiting_decision`` -> ``remediating`` ->
``validating`` -> ``mitigated_watching`` / ``resolved`` (or ``accepted_risk``
by a person). No person has to move a case for its status to stay true: every
loop step that changes where the case stands writes the move itself, as one
``state`` event with its actor (the agent id, a user id or ``system``), so the
case history shows who moved it and why.

Rules here, no I/O; the writers (``ctem/cases``, ``ctem_cases_store``)
call :func:`move` and add the event it answers:

- :func:`after_triage`: a triage write (exploitation, attack path, threat
  package) moves a ``new`` case to ``analyzing``.
- :func:`after_gate`: a gate that waits on a person moves an open case to
  ``waiting_decision``; the answer (or an automatic pass) moves it to the
  status the gate's next step implies (:data:`GATE_NEXT`).
- :func:`after_ticket`: a ticket or a remediation plan moves the case to
  ``remediating``; the ticket done on a case with a re-test plan moves it to
  ``validating``. Neither a ticket, a plan nor an applied change takes a case
  out of ``waiting_decision`` while it waits on an open gate (#4974, #5115):
  state and ``waiting_on`` never disagree.
- :func:`after_validation`: a pending re-test moves it to ``validating``; a
  failed one sends an open case back to ``remediating``.

A move only goes forward through the open statuses (:data:`RANK`), except the
moves out of ``waiting_decision`` and back from ``validating`` on a failed
re-test: a late event never rewinds a case.

- :func:`after_evidence_request`: a case in scoping whose only next step is an
  open evidence request a person answers (a fact a person must confirm) waits
  on that person: it moves to ``waiting_decision`` with the reason
  :data:`EVIDENCE_WAIT_LEAD`, and back to ``analyzing`` once the last such
  request is answered, so the Analyzing column holds only the cases the loop
  works on. A request an agent of the fleet reads itself (``reader`` agent,
  #4849) owes no decision: the case stays in ``analyzing`` (or goes back
  there), its wait the agent read (:data:`AGENT_READ_LEAD`).
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime

from app.models.ctem_case import CLOSED_STATES, OPEN_STATES, CtemCase, CtemCaseEvent

#: Lifecycle order of the open statuses; a loop move never goes back in it (but see the module doc).
RANK: dict[str, int] = {state: index for index, state in enumerate(OPEN_STATES)}

#: The status a gate's next step implies once it is answered or passed (CTEM gate catalog,
#: ``builtin_fleet_docs.CTEM_GATE_KEYS``). ``None``: the gate does not move the case by itself
#: (accepting risk and closing without a re-test are a person's state change). An answer that
#: accepts the risk on any gate starts nothing either (``gate_answers.starts_work``, #5170).
GATE_NEXT: dict[str, str | None] = {
    # #2798: the close at scoping is the agent's own state change, recorded with its reason.
    "ctem.scoping.not_relevant": None,
    "ctem.analyst_review": "analyzing",
    "ctem.remediation.decision": "remediating",
    "ctem.mobilize": "remediating",
    "ctem.production_change": "remediating",
    "ctem.validation.non_readonly": "validating",
    "ctem.accept_risk": None,
    "ctem.close_without_retest": None,
}

#: The head of the reason of a move to ``waiting_decision`` on an open evidence request: the move back reads it.
EVIDENCE_WAIT_LEAD = "waits on evidence: "
#: The head of the reason of a move back to ``analyzing`` when only agent reads are open (#4849): no decision owed.
AGENT_READ_LEAD = "waiting on evidence: agent read "
#: The statuses an open evidence request parks a case from (scoping).
EVIDENCE_PARK_FROM: tuple[str, ...] = ("new", "analyzing")
#: The reason of a move back to ``analyzing`` when no open decision item asks the person (#6222): a case
#: never waits for a decision nobody was asked.
NO_DECISION_ITEM_REASON = "no open decision item asks the evidence request: scoping resumes"

#: Ticket statuses that say the change is in flight, and the one that says it landed.
TICKET_ACTIVE = ("open", "in_progress")
TICKET_DONE = "done"


def move(
    case: CtemCase,
    target: str,
    at: datetime,
    *,
    actor: str,
    reason: str | None = None,
    evidence: str | None = None,
) -> CtemCaseEvent | None:
    """Move *case* to *target* and answer its ``state`` event; ``None`` when it already is there.

    The caller adds the event to the session. Accepted-risk fields are cleared
    on any status but ``accepted_risk``.
    """
    if case.state == target:
        return None
    row = CtemCaseEvent(
        case_id=case.id,
        actor=actor,
        kind="state",
        at=at,
        from_value=case.state,
        to_value=target,
        reason=(reason or "").strip()[:1000] or None,
        evidence=(evidence or "").strip()[:1000] or None,
    )
    case.state = target
    case.state_since = at
    if target != "accepted_risk":
        case.accepted_reason = None
        case.accepted_until = None
    return row


def _forward(current: str, target: str) -> bool:
    """True when *target* is later than *current* in the open lifecycle (both open)."""
    return current in RANK and target in RANK and RANK[target] > RANK[current]


def after_triage(case: CtemCase, at: datetime, *, actor: str, what: str) -> CtemCaseEvent | None:
    """A triage write (*what*: exploitation, attack path, threat package) starts the analysis of a new case."""
    if case.state != "new":
        return None
    return move(case, "analyzing", at, actor=actor, reason=f"triage started: {what}")


def after_gate(case: CtemCase, at: datetime, *, key: str, outcome: str, by: str, actor: str) -> CtemCaseEvent | None:
    """The status a gate event implies: waited parks the case on a person, passed moves it on.

    A person's answer never moves the case by code (#1675): approve, reject or a
    free-text answer, the Gate answered run reads it and sets the next state
    itself with update_ctem_case (back to analysis, validation again, remediate,
    close with evidence). Only the bookkeeping stays here: waited parks the case
    on the person, and a gate that passed without a person moves it on.
    """
    if case.state not in OPEN_STATES:
        return None
    if outcome == "waited":
        return move(case, "waiting_decision", at, actor=actor, reason=f"waits on {by or 'a person'} at gate {key}")
    if outcome in ("answered", "cancelled"):
        # An answer moves nothing by code (#1675); a withdrawn wait moves nothing either (#4777).
        return None
    target = GATE_NEXT.get(key)
    if case.state == "waiting_decision":
        # Passed without a person: the gate's next step, else the analysis it paused.
        return move(case, target or "analyzing", at, actor=actor, reason=f"gate {key} passed")
    if target is not None and _forward(case.state, target):
        return move(case, target, at, actor=actor, reason=f"gate {key} passed automatically")
    return None


def parked_on_evidence(case: CtemCase, events: Iterable[object]) -> bool:
    """Whether *case* waits for a decision because of an evidence request: its newest move there says so. Pure.

    *events* are the case events (``kind``, ``to_value``, ``reason``, ``at``), any order.
    """
    if case.state != "waiting_decision":
        return False
    moves = [
        e for e in events if getattr(e, "kind", None) == "state" and getattr(e, "to_value", None) == "waiting_decision"
    ]
    if not moves:
        return False
    newest = max(moves, key=lambda e: getattr(e, "at", None) or datetime.min.replace(tzinfo=UTC))
    return str(getattr(newest, "reason", "") or "").startswith(EVIDENCE_WAIT_LEAD)


def evidence_wait_reason(pending: list[str]) -> str:
    """The reason of the move to ``waiting_decision`` on *pending* evidence requests (non-empty). Pure."""
    more = f" (and {len(pending) - 1} more)" if len(pending) > 1 else ""
    return f"{EVIDENCE_WAIT_LEAD}{pending[0].strip()[:300]}{more}"


def agent_read_reason(read: dict[str, object]) -> str:
    """The reason of a move back to ``analyzing`` on an agent read (#4849): the read, the agent, the next try. Pure."""
    what = str(read.get("what") or "").strip()[:300]
    agent = str(read.get("agent") or "").strip()
    when = str(read.get("next_try_at") or "").strip()
    by = f" by {agent}" if agent else ""
    then = f", next try {when}" if when else ""
    return f"{AGENT_READ_LEAD}{what}{by}{then}"


def after_evidence_request(
    case: CtemCase,
    at: datetime,
    *,
    pending: list[str],
    parked: bool,
    actor: str,
    agent_read: dict[str, object] | None = None,
    unreadable: dict[str, object] | None = None,
    routed: bool = True,
) -> CtemCaseEvent | None:
    """The status the case's open evidence requests imply (*pending*, oldest first); ``None``: no move.

    *pending* are the open requests a person answers (#4849: an agent read never parks a case).
    A case in scoping with one waits on the person asked: ``waiting_decision``.
    A case *parked* there by an evidence request goes back to ``analyzing`` once none is open; when
    the requests left are agent reads (*agent_read*: the oldest, ``evidence_requests.agent_evidence_wait``)
    the reason names the read, its agent and next try instead of a decision. When the requests left are
    facts no connected source reads (*unreadable*, ``evidence_requests.unreadable_evidence``, #4877), the
    reason says so with the sources checked and the remediation proposed: no person is asked to collect it.
    A case waiting on a gate, or past scoping, is never moved here.

    *routed* (#6222) says an open decision item asks the person (or the park is still inside its grace):
    a case is parked only then, and a case parked on requests no open item asks goes back to
    ``analyzing`` with :data:`NO_DECISION_ITEM_REASON`, so ``waiting_decision`` always has a decision item.
    """
    if pending and case.state in EVIDENCE_PARK_FROM:
        if not routed:
            return None
        return move(case, "waiting_decision", at, actor=actor, reason=evidence_wait_reason(pending))
    if pending and not routed and parked and case.state == "waiting_decision":
        return move(case, "analyzing", at, actor=actor, reason=NO_DECISION_ITEM_REASON)
    if not pending and parked and case.state == "waiting_decision":
        from app.services.ctem.cases.evidence_requests import unreadable_reason

        if agent_read:
            reason = agent_read_reason(agent_read)
        elif unreadable:
            reason = unreadable_reason(unreadable)
        else:
            reason = "every evidence request answered: scoping resumes"
        return move(case, "analyzing", at, actor=actor, reason=reason)
    return None


def after_ticket(
    case: CtemCase,
    at: datetime,
    *,
    status: str,
    actor: str,
    evidence: str | None = None,
    gated: bool = False,
) -> CtemCaseEvent | None:
    """A ticket in flight means the remediation is under way; a ticket done hands a re-test plan to validation.

    A case in ``waiting_decision`` that waits on an open gate (*gated*: an open decision item of the
    case, ``ctem_gate_order.waits_on_gate``) is never moved here (#4974): the ticket event is recorded
    by the caller, and the gate's answer, read by the Gate answered run, sets the next state (#1675).
    """
    if case.state not in OPEN_STATES:
        return None
    if gated and case.state == "waiting_decision":
        return None
    if status in TICKET_ACTIVE and (case.state == "waiting_decision" or _forward(case.state, "remediating")):
        return move(case, "remediating", at, actor=actor, reason="remediation ticket in flight", evidence=evidence)
    if status == TICKET_DONE and case.validation_plan and case.state in ("new", "analyzing", "remediating"):
        return move(case, "validating", at, actor=actor, reason="ticket done, re-test pending", evidence=evidence)
    return None


def after_remediation_plan(
    case: CtemCase, at: datetime, *, actor: str, evidence: str | None, gated: bool = False
) -> CtemCaseEvent | None:
    """A treatment plan attached to the case records the remediation decided.

    *gated* (#5115): the case waits on an open gate (``ctem_gate_order.waits_on_gate``); it stays in
    ``waiting_decision`` and the gate's answer sets the next state, as for a ticket (#4974).
    """
    if gated and case.state == "waiting_decision":
        return None
    if case.state not in OPEN_STATES or not (case.state == "waiting_decision" or _forward(case.state, "remediating")):
        return None
    return move(case, "remediating", at, actor=actor, reason="remediation decided", evidence=evidence)


def after_applied_change(
    case: CtemCase, at: datetime, *, actor: str, evidence: str, gated: bool = False
) -> CtemCaseEvent | None:
    """A change applied through an integration (#2061) means the remediation is under way.

    *gated* (#5115): a case in ``waiting_decision`` on an open gate is never moved here (#4974).
    """
    if gated and case.state == "waiting_decision":
        return None
    if case.state not in OPEN_STATES or not (case.state == "waiting_decision" or _forward(case.state, "remediating")):
        return None
    return move(case, "remediating", at, actor=actor, reason="change applied through an integration", evidence=evidence)


def after_validation(case: CtemCase, at: datetime, *, result: str, actor: str, evidence: str) -> CtemCaseEvent | None:
    """A pending re-test puts an open case in validation; a failed one on an open case sends it back to remediation.

    Passes and the reopen of a closed case stay with ``validation_record.record_validation``.
    """
    if case.state not in OPEN_STATES:
        return None
    if result == "pending" and case.state != "validating":
        return move(case, "validating", at, actor=actor, reason="re-test pending", evidence=evidence)
    if result == "failed" and case.state == "validating":
        return move(case, "remediating", at, actor=actor, reason=f"re-test failed: {evidence}")
    return None


def reopen_target(case: CtemCase) -> str:
    """Where a closed case goes when it reopens: back to remediation when a fix was in flight, else new."""
    if case.state in CLOSED_STATES and (case.tickets or []):
        return "remediating"
    return "new"
