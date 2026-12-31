# SPDX-License-Identifier: Apache-2.0

"""What the answer to a gate says and which gates it pairs."""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import decision_group_cards, gate_pairs, open_gates
from app.services.ctem.core import system_actor
from app.services.ctem.scoping import accept_answers

#: The legacy launch key of a validation (``open_gates._EXTRA_GATE_PREFIXES``) names this gate.
_LAUNCH_GATE = "ctem:f1:launch"


_VALIDATION_GATE = "ctem.validation.non_readonly"


#: Option keys that start nothing: the case keeps its status and the run decides (#1675).
STARTS_NOTHING: frozenset[str] = frozenset(
    {"decline", "do_not_run", "reject", "park", "later", "not_now", "no", "keep_waiting", "wait", "cancel"}
)


#: Option keys that accept the risk (#5170): a person's state change, never the work a gate starts.
_ACCEPTS_RISK: frozenset[str] = frozenset({"accept_risk", "accept", "accept_the_risk", "accepted_risk"})


#: The head of a key or label that accepts the risk, separators read as spaces (#5170).
ACCEPT_HEADS: tuple[str, ...] = ("accept the risk", "accept risk")


SEPARATORS = re.compile(r"[\s_-]+")


#: The refusal of an agent's close (dismissed, or without its re-test) applied from a decision that is no person's
#: own answer of this case (#6279): the same provenance check as an accept, the words never re-read.
NO_ANSWERED_CLOSE = (
    "only a person decides this close: an agent applies it only from a decision of this case a person "
    "answered, passed as decision_item_id ({why})"
)


#: The decision statuses that end a gate's wait.
ANSWERED = "answered"


#: The outcome of a gate wait that ended without an answer (#4777): its decision was withdrawn or the case closed.
WITHDRAWN = gate_pairs.CANCELLED


#: The evidence of the end a close writes on a gate still waiting (#4677): nobody answered, the case closed.
CLOSED_WITH_CASE = "closed_with_case"


#: The evidence of the end written when a gate's decision item is cancelled outside a close (#4777).
DECISION_WITHDRAWN = "decision_withdrawn"


#: The evidence of the end a merge writes on a gate the merged case was waiting on (#7441): its card ended with it.
#: On a wait: the merge brought it with its card still open, so it ends with that card alone.
CASE_MERGED = gate_pairs.BROUGHT


#: Who ends a gate a close or a withdrawal ended (#4677).
CLOSED_BY = "the platform"


def gate_key(correlation_key: object) -> tuple[str, str] | None:
    """``(catalog gate key, case id)`` of a CTEM gate decision key, else ``None``. Pure."""
    found = open_gates.gate_of(correlation_key)
    if found is None:
        return None
    gate, case_id = found
    return (_VALIDATION_GATE if gate == _LAUNCH_GATE else gate), case_id


def case_decision_key(correlation_key: object) -> tuple[str, str] | None:
    """``(gate, case id)`` of any decision filed on a case, ``ctem:<what it decides>:<case id>`` (#6506). Pure.

    A key of the gate catalog keeps its gate (:func:`gate_key`); any other names its own
    (``ctem:scoping-unread:<case id>`` is ``ctem.scoping-unread``). ``None`` for a key of another form.
    """
    found = gate_key(correlation_key)
    if found is not None:
        return found
    head, _, case_id = str(correlation_key or "").strip().rpartition(":")
    parts = head.split(":")
    if len(parts) < 2 or parts[0] != "ctem" or not all(part.strip() for part in parts):
        return None
    try:
        return ".".join(parts), str(uuid.UUID(case_id))
    except ValueError:
        return None


def accepts_risk(option: object, label: object = None) -> bool:
    """Whether an answer with *option* (its key, or its *label*) accepts the risk (#5170). Pure."""
    for value in (option, label):
        text = SEPARATORS.sub(" ", str(value or "").strip().casefold()).strip()
        if not text:
            continue
        if text.replace(" ", "_") in _ACCEPTS_RISK or text.startswith(ACCEPT_HEADS):
            return True
    return False


def starts_work(option: object, label: object = None) -> bool:
    """Whether an answer with *option* starts the gate's next step. Pure.

    A free-text answer (no option), a decline, a park, the close option or an
    accept (its key, or its *label* when given: "Accept the risk: ...", #5170)
    starts nothing: the "Gate answered" run reads it and decides (#1675).
    """
    key = str(option or "").strip().casefold()
    if not key:
        return False
    if key in STARTS_NOTHING or key in {k.casefold() for k in decision_group_cards.DECLINE_KEYS}:
        return False
    if accepts_risk(key, label):
        return False
    return not rules.closes_case(key)


def unpaired_waited(events: Iterable[Any], gate: str, work_item_id: str | None = None) -> Any | None:
    """The newest ``gate`` event of *gate* when it is ``waited`` (no later event of that gate), else ``None``. Pure.

    *events* carry ``kind``, ``from_value``, ``to_value`` and ``at``, any order. With *work_item_id*
    (#6055), several gates of one key on one case (re-tests, a refiled gate) each pair their own wait:
    once an event names that decision item, its own events alone decide (an answer already written for it
    is never written again); before, an answer naming another item of the key is left out, so the answer
    of one gate never hides the wait of the next (a wait asked once for several items of the key still
    counts, #4839). Events with no item id (written before #6055, or by a run) are read as before.
    The wait of another item a merge ended is no wait of this gate (#7441, ``gate_pairs``).
    """
    of_gate = [e for e in events if getattr(e, "kind", None) == "gate" and getattr(e, "from_value", None) == gate]
    if work_item_id:
        own = [e for e in of_gate if getattr(e, "work_item_id", None) == work_item_id]
        if own and getattr(max(own, key=lambda e: utc(getattr(e, "at", None))), "to_value", None) != "waited":
            return None
    of_gate = gate_pairs.without_item_ends(of_gate)
    if work_item_id:
        of_gate = [e for e in of_gate if not _of_another_item(e, work_item_id)]
    if not of_gate:
        return None
    newest = max(of_gate, key=lambda e: utc(getattr(e, "at", None)))
    return newest if getattr(newest, "to_value", None) == "waited" else None


def _of_another_item(event: Any, work_item_id: str) -> bool:
    """Whether *event* ended the wait of another decision item than *work_item_id* (#6055). Pure."""
    other = getattr(event, "work_item_id", None)
    return bool(other) and other != work_item_id and getattr(event, "to_value", None) != "waited"


def utc(value: datetime | None) -> datetime:
    if value is None:
        return datetime.min.replace(tzinfo=UTC)
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def unpaired_gates(events: Iterable[Any]) -> list[Any]:
    """The ``waited`` event of every gate whose newest event is that wait, oldest first. Pure."""
    rows = list(events)
    gates = {getattr(e, "from_value", None) for e in rows if getattr(e, "kind", None) == "gate"}
    found = [w for g in gates if g and (w := unpaired_waited(rows, g)) is not None]
    return sorted(found, key=lambda e: utc(getattr(e, "at", None)))


def end_waits(case: Any, waits: list[Any], at: datetime, *, evidence: str, work_item_id: str | None = None) -> Any:
    """The one event that ends *waits*, open waits of one gate (#7441).

    With *work_item_id*, the decision item they rest on, each wait names it and the end stops them alone; without it
    the end is the gate's, and stops every wait open on it.
    """
    if work_item_id:
        for wait in waits:
            wait.work_item_id = work_item_id
    newest = max(waits, key=lambda e: utc(getattr(e, "at", None)))
    return closing_answer(case, newest, at, evidence=evidence, work_item_id=work_item_id)


def closing_answer(
    case: Any, waited: Any, at: datetime, *, evidence: str = CLOSED_WITH_CASE, work_item_id: str | None = None
) -> Any:
    """The :data:`WITHDRAWN` gate event that ends *waited* with no answer (#4677, #4777).

    *evidence* says why: :data:`CLOSED_WITH_CASE` at a close, :data:`DECISION_WITHDRAWN`
    when the decision item was cancelled, :data:`CASE_MERGED` when its case was merged away. *work_item_id*: the
    decision item whose waits alone it ends. Never ``answered``: nobody answered (#4777).
    Written as an event, never through ``threat_package.record_gate``: the gate key of an old
    wait may have left the catalog, and an ended wait moves no status anyway.
    """
    from app.models.ctem_case import CtemCaseEvent

    return CtemCaseEvent(
        case_id=case.id,
        actor=system_actor.SYSTEM_ACTOR,
        kind="gate",
        from_value=waited.from_value,
        to_value=WITHDRAWN,
        reason=CLOSED_BY,
        evidence=evidence,
        work_item_id=work_item_id,
        at=max(at, utc(getattr(waited, "at", None))),
    )


def answer_event(
    case: Any, gate: str, *, by: str | None, option: str, at: datetime, work_item_id: str | None = None
) -> Any:
    """The ``answered`` event of *gate*, as ``threat_package.record_gate`` writes it, with no move of the case."""
    from app.models.ctem_case import CtemCaseEvent

    return CtemCaseEvent(
        case_id=case.id,
        actor=by or system_actor.SYSTEM_ACTOR,
        kind="gate",
        from_value=gate,
        to_value=ANSWERED,
        reason=(by or "").strip()[:300] or None,
        evidence=(option or "").strip()[:300] or None,
        work_item_id=work_item_id,
        at=at,
    )


async def pair_waits_on_close(db: AsyncSession, case: Any, *, now: datetime) -> int:
    """End every gate of *case* still waiting, as its close does (#4677); answers how many.

    A closed case waits on nobody: each unpaired ``waited`` gate event gets a
    :data:`WITHDRAWN` event at *now*, by the platform, evidence :data:`CLOSED_WITH_CASE`
    (never ``answered``: nobody answered, #4777); a gate already ended stays untouched,
    so ``case_audit.open_wait`` and the History tell the same story. The
    caller commits; a demo case is left as it is.
    """
    from app.models.ctem_case import CtemCaseEvent

    if getattr(case, "demo", False):
        return 0
    result = await db.execute(
        select(CtemCaseEvent).where(CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind == "gate")
    )
    waits = unpaired_gates(list(result.scalars()))
    for waited in waits:
        db.add(closing_answer(case, waited, now))
    return len(waits)


async def person_answered_decision(
    db: AsyncSession, case: Any, decision_item_id: object, *, template: str
) -> tuple[uuid.UUID, Any, Any, str, str, Any, str | None]:
    """``(person, item, decision, gate, option, label, words)`` of a decision of *case* a person answered (#6279).

    The provenance check every agent write that applies a person's answer shares: *decision_item_id* names any
    decision of this case (:func:`case_decision_key`, #6506), its ``decisions`` row is
    answered, ``answered_by`` a user id, no component answered on the person's behalf, and the answer carries an
    option or words. What the words mean is the reading agent's, never checked here. Raises
    :class:`CaseRuleError` with *template* (a ``{why}`` slot) naming what is missing. Reads only.
    """
    from app.models.decision import Decision
    from app.models.work_item import WorkItem

    def refused(why: str) -> rules.CaseRuleError:
        return rules.CaseRuleError(template.format(why=why))

    try:
        item_id = uuid.UUID(str(decision_item_id or "").strip())
    except (ValueError, TypeError):
        raise refused(
            "no decision_item_id given" if not decision_item_id else "decision_item_id is not an id"
        ) from None
    item = (await db.execute(select(WorkItem).where(WorkItem.id == item_id))).scalar_one_or_none()
    found = case_decision_key(getattr(item, "correlation_key", None)) if item is not None else None
    if item is None or found is None:
        raise refused(f"decision {item_id} is not a CTEM gate decision")
    gate, case_ref = found
    if case_ref != str(case.id):
        raise refused(f"decision {item_id} belongs to another case")
    decision = (
        (
            await db.execute(
                select(Decision)
                .where(Decision.source_type == "work_item", Decision.source_id == item_id)
                .order_by(Decision.created_at.desc())
                .limit(1)
            )
        )
        .scalars()
        .first()
    )
    said: dict[str, Any] = dict((item.payload or {}).get("answer") or {})
    person = accept_answers.person_id(getattr(decision, "answered_by", None)) if decision is not None else None
    if decision is None or decision.status != ANSWERED or person is None:
        raise refused(f"decision {item_id} was not answered by a person")
    if said.get("actor") or (decision.answer or {}).get("actor"):
        raise refused(f"decision {item_id} was answered by a component on a person's behalf")
    option = str(said.get("option") or (decision.answer or {}).get("option") or "")
    label = said.get("label") or (decision.answer or {}).get("label")
    words = str(said.get("text") or (decision.answer or {}).get("text") or "") or None
    if not option.strip() and not " ".join((words or "").split()):
        raise refused(f"decision {item_id} was answered with no option and no words")
    return person, item, decision, gate, option, label, words
