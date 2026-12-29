# SPDX-License-Identifier: Apache-2.0

"""Demo copies of CTEM cases (#3475): staged for a walkthrough, outside the loop.

An administrator clones a case (:func:`clone_case`, the ``clone_ctem_case`` tool
and ``POST /ctem-cases/{id}/clone``) into a new case flagged ``demo``. The clone
holds a copy of the members (the same ``source:external_id`` references: the
source issues and signals are not touched), the state, owner, SLA, evidence and
the whole history of the source, whatever its state (a resolved case included),
with no note of its own (#3528): it reads as its source. The source case is never changed.

A demo case is outside the loop:

- the loop passes, the SLA sweep, the stall sweep, the ticket sync, the owner
  routing, the acceptance expiry and the recompute skip it (``CtemCase.demo``
  in their reads, :data:`NOT_DEMO`);
- no ``ctem_case.*`` platform event is raised for it
  (``ctem_case_loop.publish_pending`` drops them, :func:`drop_demo_events`), and
  a run started on one is skipped (``ctem_case_run_start.case_start``);
- it is in no count and not in the Cases list or board unless the
  ``include_demo`` filter is on;
- a gate card may be filed on it; its answer is recorded on the case history
  as a ``gate`` event and the item ends ``done``: nothing is dispatched
  (:func:`record_demo_answer`, called by ``work_item.answer_work_item``);
- deleting it cascades its rows and cancels its own items and timers, but never
  sends a signal back to the gate and never turns off the source's threat
  package coverage: those belong to the source case (``ctem_case_delete``).

A copy may also start on a pending gate (#3517, *reset_to_gate*: one of
:data:`RESET_GATES`): its history stops before the source last waited on that
gate, the later phase artefacts are dropped (tickets, resolution, accepted
risk, and the validation results before a validation or scoping gate), the copy
waits on a person and gets its own gate card keyed on the copy, copied from the
source's card as it was asked (its decision row once answered, #3528), every
mention of the source re-pointed at the copy (or a plain approve / reject card). Its answer is
worked as in production (#3528, :func:`takes_production_answer`): the copy goes live
(``demo_live``, :func:`go_live`), the item reopens to its owner and the Gate answered run
applies it; from then on the copy's runs, case events, OpenCTI and OpenAEV objects and
validation results follow the production path, keyed by the copy alone. The sweeps, the
counts, the signal matching and external tickets keep skipping it.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import cast, false, func, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import ColumnElement

from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.services.ctem_accepted_risks import OFFER_KEY
from app.services.ctem_decision_retarget import FILED_FOR_KEY, RETARGETED_TO_KEY, STALE_KEY

#: The read clause every loop pass adds: a demo case is never worked.
NOT_DEMO = CtemCase.demo.is_(False)
#: The case columns a clone copies from its source (ids, timestamps and the flag are its own).
COPIED_COLUMNS: tuple[str, ...] = (
    "organization_id",
    "vertical",
    "title",
    "remediation_kind",
    "product_label",
    "fixed_version",
    "fixed_versions",
    "keys",
    "pinned_issues",
    "state",
    "state_since",
    "owner_user_id",
    "owner_group_id",
    "owner_routed",
    "due_at",
    "due_set_by",
    "accepted_reason",
    "accepted_until",
    "trigger_path",
    "risk_scenario_ids",
    "risk_expected_loss",
    "risk_currency",
    "severity",
    "sla_due_at",
    "sla_breached_at",
    "sla_provisional",
    "tickets",
    "validations",
    "validation_plan",
    "resolution_kind",
    "exploitation",
    "attack_path",
)
#: The result of a gate item answered on a demo case.
DEMO_ANSWER_RESULT = "Answer recorded on case {case_id}."
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
#: A stamped note's first line (``stamped_note``): ``YYYY-MM-DD HH:MMZ[ (run <id>)]: ``.
_STAMPED_NOTE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}Z(?: \(run [^)]+\))?: ")


def brief_of(description: str | None) -> str | None:
    """*description* without the stamped notes on top of it (pure, #3528).

    Notes are prepended paragraphs (an ``ANSWERED`` note among them): a reset copy
    waits again, so it carries the brief the card was filed with, not the source's history.
    """
    if not description:
        return description
    parts = description.split("\n\n")
    while parts and _STAMPED_NOTE.match(parts[0]):
        parts.pop(0)
    return "\n\n".join(parts) or None


#: The gates a demo copy can be reset to (#3517): the name a caller gives, the gate of the catalog.
RESET_GATES: dict[str, str] = {
    "scoping": "ctem.scoping.not_relevant",
    "mobilize": "ctem.mobilize",
    "validation": "ctem.validation.non_readonly",
}
#: The payload key of a reset copy's gate card: what its answer replays on the copy.
RESET_PAYLOAD_KEY = "demo_reset"
#: The payload flag of a demo copy's gate card (#4385): in no person queue, no stale or waiting count.
#: A card filed before the flag existed carries :data:`RESET_PAYLOAD_KEY`, which marks it the same way.
DEMO_CARD_KEY = "ctem_demo"
#: How long a demo copy's gate card waits unanswered before the sweep cancels it (#4385).
DEMO_CARD_LIFETIME = timedelta(days=7)
#: The result of a demo gate card the sweep cancelled, and the note it leaves on the copy.
DEMO_CARD_EXPIRED_RESULT = "Cancelled: demo gate card left unanswered for {days} days."
DEMO_CARD_EXPIRED_NOTE = "Demo gate card left unanswered for {days} days: cancelled."
#: Most demo cards one sweep cancels.
DEMO_CARD_EXPIRY_BATCH = 200
#: The reason of the ``gate`` ``waited`` event a reset copy starts on when its source never waited there:
#: none, so its timeline reads as a production wait (#3528).
RESET_REASON = None
#: Labels of an option that declines the gate: the copy goes back to analysis instead of the next step.
_DECLINE = re.compile(r"^\s*(reject|decline|deny|no\b|do not|don't|cancel|skip|keep open)", re.I)


class ResetGateError(ValueError):
    """An unknown gate name for a demo copy reset."""


def reset_gate_key(name: str | None) -> str | None:
    """The catalog gate of a reset name (``None`` for none); :class:`ResetGateError` for an unknown one (pure)."""
    wanted = (name or "").strip().lower()
    if not wanted:
        return None
    if wanted in RESET_GATES.values():
        return wanted
    if wanted not in RESET_GATES:
        raise ResetGateError(f"reset_to_gate must be one of {', '.join(RESET_GATES)}")
    return RESET_GATES[wanted]


def reset_cut(events: list[Any], gate: str) -> int:
    """How many of *events* (oldest first) a copy reset to *gate* keeps (pure).

    Up to the last time the source waited on the gate, else its first record of
    the gate, else the whole history (the source never reached it).
    """
    waited = [i for i, e in enumerate(events) if e.kind == "gate" and e.from_value == gate and e.to_value == "waited"]
    if waited:
        return waited[-1]
    seen = [i for i, e in enumerate(events) if e.kind == "gate" and e.from_value == gate]
    return seen[0] if seen else len(events)


def next_state(gate: str, source: Any) -> dict[str, Any]:
    """What the answer of a reset copy's card replays (pure): the state the gate leads to.

    The gate's next step (``ctem_case_status.GATE_NEXT``); for a close at
    scoping, the source's own close when it closed there, else analysis.
    """
    from app.services.ctem_case_status import GATE_NEXT

    target = GATE_NEXT.get(gate)
    if target:
        return {"gate": gate, "state": target, "resolution_kind": None}
    if source.state == "resolved" and source.resolution_kind == "not_relevant":
        return {"gate": gate, "state": "resolved", "resolution_kind": "not_relevant"}
    return {"gate": gate, "state": "analyzing", "resolution_kind": None}


#: The ask fields a copied card drops: the source's deadline and its group addressing are not the copy's.
_ASK_DROPPED = ("deadline", "recipient_groups")


def repoint(value: Any, source_id: str, copy_id: str) -> Any:
    """*value* with every mention of *source_id* rewritten to *copy_id* (pure; dicts and lists copied).

    A copied card names the copy, never the source (#3528): its links, its payload
    (``case_id`` first, which the card's case link reads) and its texts.
    """
    if isinstance(value, str):
        return value.replace(source_id, copy_id)
    if isinstance(value, dict):
        return {repoint(k, source_id, copy_id): repoint(v, source_id, copy_id) for k, v in value.items()}
    if isinstance(value, list):
        return [repoint(v, source_id, copy_id) for v in value]
    return value


def copied_ask(ask: Any, source_id: str, copy_id: str) -> dict[str, Any] | None:
    """The source card's ask as it was asked, re-pointed at the copy; ``None`` when it has no options (pure)."""
    if not isinstance(ask, dict) or not ask.get("options"):
        return None
    kept = {k: v for k, v in ask.items() if k not in _ASK_DROPPED}
    return repoint(kept, source_id, copy_id)


async def asked_of(db: AsyncSession, card: Any) -> dict[str, Any] | None:
    """The ask *card* was asked with: its own while it still holds one, else its newest decision row's.

    Answering an item clears ``item.ask`` (#762); the ``decisions`` row (G2) keeps
    the question, the context, the options, the recommendation and the links (#3528).
    """
    if card is None:
        return None
    if isinstance(card.ask, dict) and card.ask.get("options"):
        return dict(card.ask)
    from app.models.decision import Decision

    row = (
        await db.execute(
            select(Decision.ask)
            .where(Decision.source_type == "work_item", Decision.source_id == card.id)
            .order_by(Decision.created_at.desc())
            .limit(1)
        )
    ).scalar()
    return dict(row) if isinstance(row, dict) and row.get("options") else None


def default_ask(gate: str, title: str) -> dict[str, Any]:
    """The card of a reset copy whose source has none to copy (pure)."""
    return {
        "question": f"Approve gate {gate} for {title}?"[:500],
        "context": "The case waits on this gate: the answer moves it to the gate's next step.",
        "options": [
            {"key": "A", "label": "Approve", "effect": "The copy moves to the gate's next step."},
            {"key": "B", "label": "Reject", "effect": "The copy goes back to analysis."},
        ],
        "recommendation": "A",
    }


#: Why a clone is refused while a signal purge runs (#3475).
PURGE_BUSY = "a signal purge is running: clone the case once it has finished"


class CloneBusyError(RuntimeError):
    """A signal purge runs: a clone now could copy module objects the purge is about to remove."""


async def _refuse_during_purge() -> None:
    """Raise :class:`CloneBusyError` while a signal purge job runs on any pod.

    The purge keeps the module objects a committed demo case records
    (``ctem_signal_purge.demo_held_artifact_ids``); a clone committed while it
    runs could miss that read, so none is made then.
    """
    from app.services import ctem_signal_purge as purge

    if await purge.job_running():
        raise CloneBusyError(PURGE_BUSY)


def _copy(value: Any) -> Any:
    """A list or dict column copied, never shared with the source row."""
    if isinstance(value, list):
        return [dict(v) if isinstance(v, dict) else v for v in value]
    if isinstance(value, dict):
        return dict(value)
    return value


async def clone_case(
    db: AsyncSession,
    source: CtemCase,
    *,
    actor: str,
    title: str | None = None,
    now: datetime | None = None,
    reset_to_gate: str | None = None,
    user_id: uuid.UUID | None = None,
) -> CtemCase:
    """A demo copy of *source* with its members and history; the caller commits.

    The members are copied as references (same source and external id, same
    open flag), the history as new rows of the clone in their original order
    and times, then one ``note`` naming the source. *source* is not written.
    *reset_to_gate* (#3517, :data:`RESET_GATES`) starts the copy on that gate
    pending (:func:`_reset`); *user_id* owns its card when the source has none.
    Raises :class:`ResetGateError` for an unknown gate, and
    :class:`CloneBusyError` while a signal purge runs, checked before the
    copy and again after its flush, right before the caller's commit.
    """
    gate = reset_gate_key(reset_to_gate)
    await _refuse_during_purge()
    now = now or datetime.now(UTC)
    clone = CtemCase(id=uuid.uuid4(), demo=True, created_at=now, updated_at=now)
    for column in COPIED_COLUMNS:
        setattr(clone, column, _copy(getattr(source, column)))
    if title and title.strip():
        clone.title = title.strip()[:300]
    db.add(clone)
    await db.flush()
    members = (await db.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == source.id))).scalars().all()
    for member in members:
        db.add(CtemCaseIssue(case_id=clone.id, source=member.source, external_id=member.external_id, open=member.open))
    events = (
        (
            await db.execute(
                select(CtemCaseEvent).where(CtemCaseEvent.case_id == source.id).order_by(CtemCaseEvent.at.asc())
            )
        )
        .scalars()
        .all()
    )
    asked = None
    if gate is not None:
        cut = reset_cut(list(events), gate)
        # The source's own wait on the gate: the copy waits as it did, by the same agent, with its reason (#3528).
        found = events[cut] if cut < len(events) else None
        asked = found if found is not None and found.kind == "gate" and found.to_value == "waited" else None
        events = events[:cut]
    for row in events:
        db.add(
            CtemCaseEvent(
                case_id=clone.id,
                at=row.at,
                actor=row.actor,
                kind=row.kind,
                issue=row.issue,
                from_value=row.from_value,
                to_value=row.to_value,
                reason=row.reason,
                evidence=row.evidence,
            )
        )
    latest = max((row.at for row in events if row.at is not None), default=now)
    noted = max(now, latest + timedelta(microseconds=1))
    if gate is not None:
        # A copy reads as its source (#3528): no note on its timeline, the demo flag stays on
        # the case row alone; the source id stays in the clone's answer and in the audit.
        await _reset(db, source, clone, gate=gate, actor=actor, at=noted, user_id=user_id, asked=asked)
    await db.flush()
    await _refuse_during_purge()
    return clone


async def _reset(
    db: AsyncSession,
    source: CtemCase,
    clone: CtemCase,
    *,
    gate: str,
    actor: str,
    at: datetime,
    user_id: uuid.UUID | None,
    asked: Any = None,
) -> None:
    """Put *clone* on *gate* pending (#3517): later artefacts dropped, one ``waited`` event, its own card.

    *asked* is the source's own ``waited`` event of the gate: the copy's carries its
    actor, reason and evidence, re-pointed at the copy (#3528).
    """
    from app.models.work_item import WorkItem
    from app.services.ctem_case_gate_records import GATE_ITEM_PREFIXES

    clone.state = "waiting_decision"
    clone.state_since = at
    clone.tickets = []
    clone.resolution_kind = None
    clone.accepted_reason = None
    clone.accepted_until = None
    clone.sla_breached_at = None
    if gate != "ctem.mobilize":
        clone.validations = []
    db.add(
        CtemCaseEvent(
            case_id=clone.id,
            at=at + timedelta(microseconds=1),
            actor=(asked.actor if asked is not None and asked.actor else actor)[:64],
            kind="gate",
            issue=asked.issue if asked is not None else None,
            from_value=gate,
            to_value="waited",
            reason=repoint(asked.reason, str(source.id), str(clone.id)) if asked is not None else RESET_REASON,
            evidence=repoint(asked.evidence, str(source.id), str(clone.id)) if asked is not None else None,
        )
    )
    prefixes = GATE_ITEM_PREFIXES.get(gate) or ()
    card = (
        (
            await db.execute(
                select(WorkItem)
                .where(WorkItem.correlation_key.in_([p + str(source.id) for p in prefixes]))
                .order_by(WorkItem.created_at.desc())
                .limit(1)
            )
        )
        .scalars()
        .first()
    )
    prefix = next((p for p in prefixes if card is not None and str(card.correlation_key).startswith(p)), prefixes[0])
    payload = dict((card.payload if card is not None else None) or {})
    # The copy's card starts clean: no answer, no dispatch count, and no retarget
    # flag of the source (#3496), which would keep the copy's answer from applying.
    for stale_key in ("answer", "_dispatch_attempts", STALE_KEY, RETARGETED_TO_KEY, FILED_FOR_KEY, OFFER_KEY):
        payload.pop(stale_key, None)
    # The card is inserted here, past the creation hook: stamp the copy's version as it would (#3484).
    if clone.fixed_version:
        payload[FILED_FOR_KEY] = clone.fixed_version
    payload["ctem_case_id"] = str(clone.id)
    payload[RESET_PAYLOAD_KEY] = next_state(gate, source)
    # #4385: the card is a demo's, in no person queue and no count; the flag is never shown.
    payload[DEMO_CARD_KEY] = True
    source_id, copy_id = str(source.id), str(clone.id)
    # The decision as the source was asked it (#3528), never the placeholder when one exists.
    ask = copied_ask(await asked_of(db, card), source_id, copy_id)
    payload = repoint(payload, source_id, copy_id)
    owner = card.user_id if card is not None and card.user_id is not None else user_id
    if owner is None and not (card is not None and card.is_company_managed):
        return
    db.add(
        WorkItem(
            # Its id is set here so the decision hook opens its ``decisions`` row in this
            # flush: the case page and the inbox read the card by that row (#3528).
            id=uuid.uuid4(),
            user_id=owner,
            is_company_managed=bool(card.is_company_managed) if card is not None else False,
            workspace_id=card.workspace_id if card is not None else None,
            # A demo copy is an administrator's (#3528): the source's recipients never see or
            # answer it; it waits for the administrator who cloned it, else its owner's default.
            waits_for_user_id=user_id,
            waits_for_group_ids=None,
            owner_agent_id=card.owner_agent_id if card is not None else None,
            created_by_agent_id=card.created_by_agent_id if card is not None else None,
            # The card reads as the source's did (#3528): the demo flag stays on the case, never on screen.
            title=(repoint(card.title, source_id, copy_id) if card is not None else f"{clone.title}")[:200],
            description=repoint(brief_of(card.description), source_id, copy_id) if card is not None else None,
            payload=payload,
            status="blocked",
            priority=card.priority if card is not None else "medium",
            correlation_key=prefix + str(clone.id),
            needs_human=True,
            # The technical details of the source card, when it still holds them.
            blocked_reason=repoint(card.blocked_reason, source_id, copy_id) if card is not None else None,
            ask=ask or default_ask(gate, clone.title),
            source="agent",
            last_activity_at=at,
        )
    )


def case_ids_in(text: object) -> list[uuid.UUID]:
    """The case UUIDs a correlation key names, in order (pure)."""
    if not isinstance(text, str):
        return []
    return [uuid.UUID(found) for found in dict.fromkeys(_UUID.findall(text))]


async def demo_ids(db: AsyncSession, case_ids: list[uuid.UUID], *, live: bool = True) -> set[uuid.UUID]:
    """Which of *case_ids* are demo cases, in one read; ``live=False`` leaves out a copy gone live (#3528)."""
    if not case_ids:
        return set()
    wanted = select(CtemCase.id).where(CtemCase.id.in_(case_ids), CtemCase.demo.is_(True))
    if not live:
        wanted = wanted.where(CtemCase.demo_live.is_(False))
    rows = await db.execute(wanted)
    return set(rows.scalars().all())


def takes_production_answer(case: CtemCase, payload: object) -> bool:
    """Whether a gate card's answer on demo *case* runs the production step (#3528, pure).

    A copy reset to a gate (its card carries :data:`RESET_PAYLOAD_KEY`) and a copy
    already gone live are worked as in production: the item reopens to its owner,
    the Gate answered run applies the answer, and everything downstream runs on
    the copy alone. A plain copy keeps the recorded answer of #3475.
    """
    if bool(getattr(case, "demo_live", False)):
        return True
    return isinstance(payload, dict) and isinstance(payload.get(RESET_PAYLOAD_KEY), dict)


def go_live(case: CtemCase) -> None:
    """Mark demo *case* as worked from now on (#3528); the caller commits.

    Its runs, case events and live frames, its OpenCTI and OpenAEV objects and the
    validation results that name it follow the production path, keyed by the copy.
    The sweeps, the counts, the signal matching and the external tickets keep
    skipping it, so the source and the organisation's figures are never touched.
    """
    case.demo_live = True


async def demo_case_of_key(db: AsyncSession, correlation_key: object) -> CtemCase | None:
    """The demo case a CTEM gate item's key names, else ``None`` (a live case, another key)."""
    from app.services.ctem_gate_options import is_gate_key

    if not is_gate_key(correlation_key):
        return None
    ids = case_ids_in(correlation_key)
    found = await demo_ids(db, ids)
    for case_id in ids:
        if case_id in found:
            return await db.get(CtemCase, case_id)
    return None


def demo_card_clause() -> ColumnElement[bool]:
    """SQL: the work item is a demo copy's gate card (#4385); never NULL.

    Its payload carries :data:`DEMO_CARD_KEY`, or :data:`RESET_PAYLOAD_KEY` (every reset copy's
    card since #3517, so the cards filed before #4385 stop counting on upgrade). The person
    queues, the stale count and the decisions inbox leave it out; the copy's page still shows
    it and its answer still follows #3528.
    """
    from app.core.json_sql import when_json_parseable
    from app.models.work_item import WorkItem

    stored = cast(WorkItem.payload, JSONB)
    marked = or_(stored.has_key(DEMO_CARD_KEY), stored.has_key(RESET_PAYLOAD_KEY))
    return func.coalesce(when_json_parseable(WorkItem.payload, marked), false())


async def expire_demo_cards(db: AsyncSession, *, now: datetime | None = None) -> int:
    """Cancel the demo gate cards left unanswered past :data:`DEMO_CARD_LIFETIME`; how many (#4385).

    Each is cancelled with ``needs_human`` cleared (its decision row closes with it) and a note on
    its copy. The caller commits.
    """
    from app.models.work_item import WORK_ITEM_OPEN_STATUSES, WorkItem

    now = now or datetime.now(UTC)
    filed = func.coalesce(WorkItem.created_at, WorkItem.last_activity_at)
    items = (
        (
            await db.execute(
                select(WorkItem)
                .where(
                    WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES),
                    WorkItem.needs_human.is_(True),
                    demo_card_clause(),
                    filed < now - DEMO_CARD_LIFETIME,
                )
                .order_by(filed.asc())
                .limit(DEMO_CARD_EXPIRY_BATCH)
            )
        )
        .scalars()
        .all()
    )
    days = DEMO_CARD_LIFETIME.days
    for item in items:
        item.status = "cancelled"
        item.needs_human = False
        item.completed_at = now
        item.last_activity_at = now
        item.result = DEMO_CARD_EXPIRED_RESULT.format(days=days)
        raw = (item.payload or {}).get("ctem_case_id") if isinstance(item.payload, dict) else None
        case_id = next(iter(case_ids_in(str(raw or ""))), None) or next(iter(case_ids_in(item.correlation_key)), None)
        if case_id is not None and await db.get(CtemCase, case_id) is not None:
            db.add(
                CtemCaseEvent(
                    case_id=case_id,
                    at=now,
                    actor="system",
                    kind="note",
                    reason=DEMO_CARD_EXPIRED_NOTE.format(days=days),
                )
            )
    return len(items)


def gate_of_key(correlation_key: str) -> str:
    """The gate a ``ctem:...:<case id>`` key stands for, as the history records it (pure)."""
    head = _UUID.split(correlation_key, maxsplit=1)[0].rstrip(":")
    return head[:300] or correlation_key[:300]


def record_demo_answer(
    db: AsyncSession,
    case: CtemCase,
    *,
    correlation_key: str,
    said: str,
    by: str,
    now: datetime,
    replay: object = None,
    label: str = "",
) -> None:
    """The answer of a gate item on a demo case, written on its history alone; the caller commits.

    One ``gate`` event (from the gate key, to ``answered``, reason who answered,
    evidence the option): no step runs. The case status does not move, except
    on the card of a reset copy (#3517): *replay* (its payload's
    :data:`RESET_PAYLOAD_KEY`) moves the copy to the gate's next step, or back
    to analysis when the chosen option's *label* declines it.
    """
    db.add(
        CtemCaseEvent(
            case_id=case.id,
            at=now,
            actor=(by or "system")[:64],
            kind="gate",
            from_value=gate_of_key(correlation_key),
            to_value="answered",
            reason=(by or "").strip()[:300] or None,
            evidence=(said or "").strip()[:300] or None,
        )
    )
    if not isinstance(replay, dict) or case.state not in ("waiting_decision",):
        return
    from app.models.ctem_case import CASE_STATES
    from app.services import ctem_case_status as case_status

    target = str(replay.get("state") or "")
    kind = replay.get("resolution_kind")
    if _DECLINE.match(label or ""):
        target, kind = "analyzing", None
    if target not in CASE_STATES:
        return
    moved = case_status.move(
        case, target, now + timedelta(microseconds=1), actor=(by or "system")[:64], reason="gate answered"
    )
    if moved is not None:
        db.add(moved)
    case.resolution_kind = kind if target == "resolved" else None


async def drop_demo_events(items: list[tuple[str, dict[str, Any], str]]) -> list[tuple[str, dict[str, Any], str]]:
    """The pending case events without those of a demo case (one read, its own session)."""
    wanted: list[uuid.UUID] = []
    for _name, data, _eid in items:
        raw = data.get("case_id") if data.get("object_type", "ctem_case") == "ctem_case" else None
        if not raw:
            continue
        try:
            wanted.append(uuid.UUID(str(raw)))
        except ValueError:
            continue
    if not wanted:
        return items
    from app.core.database import async_session

    async with async_session() as db:
        # A copy gone live (#3528) raises its events as in production.
        demo = await demo_ids(db, list(dict.fromkeys(wanted)), live=False)
    if not demo:
        return items
    dropped = {str(d) for d in demo}
    return [item for item in items if str(item[1].get("case_id")) not in dropped]


__all__ = [
    "COPIED_COLUMNS",
    "DEMO_ANSWER_RESULT",
    "DEMO_CARD_KEY",
    "DEMO_CARD_LIFETIME",
    "NOT_DEMO",
    "RESET_GATES",
    "RESET_PAYLOAD_KEY",
    "ResetGateError",
    "asked_of",
    "case_ids_in",
    "clone_case",
    "copied_ask",
    "default_ask",
    "demo_card_clause",
    "demo_case_of_key",
    "demo_ids",
    "drop_demo_events",
    "expire_demo_cards",
    "gate_of_key",
    "go_live",
    "next_state",
    "record_demo_answer",
    "repoint",
    "reset_cut",
    "reset_gate_key",
    "takes_production_answer",
]
