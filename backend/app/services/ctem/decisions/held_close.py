# SPDX-License-Identifier: Apache-2.0

"""CTEM Cases: a close held because a signal joined the case is applied once the re-check changed nothing (#6580).

A close answered on a decision a joined signal outdated is recorded, never applied (#5169): the case is
analysed again first. When that re-check finds no new fact, asking the same question again is noise, so the
platform applies the recorded answer as the person gave it. Every condition is required:

- a person gave the held answer (a user id, no component on their behalf) and it is the not-relevant close
  of the case (:func:`is_not_relevant_close`): never an accepted risk, a resolve or a typed answer;
- a relevance record newer than the last join names every joined signal in its ``signals`` and scores the
  threat under its bar;
- the joined signals bring no new advisory, package or installed version, asset, file or branch, and nothing
  was recorded on the case since the first join that weighs on relevance (:func:`_history_changes`). A hunt
  result has none of these fields: a clean triage (``signals.clean_triage``) brings nothing, any other hunt
  result recorded since the decision was filed keeps the close held, flagged at its join or not.

What is not known counts as changed. A branch is known in two ways: the source entry (repository or branch id)
is one an earlier signal of the case carries, or the re-check names the signal's branch and the last score
before the join already covered it (``branches`` and ``signals`` of the two relevance records).

* :func:`assess`: what the re-check says of one decision (:class:`Assessment`).
* :func:`settled_by_recheck`: read where a person answers (``work_item.answer_work_item``), for a new answer
  and for the held one sent again by the platform.
* :func:`apply_held_answers`: called once a relevance record is committed (``update_ctem_case``).
* :func:`refuse_withdrawal`: an agent never cancels a decision whose held close the re-check can still settle.
* :func:`with_previous_answer`: the card filed instead shows that answer and what changed.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from app.services.ctem.assets import primary_assets, signal_facts
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import scoping_verdicts
from app.services.ctem.cases.decision_recheck import NOT_APPLIED_KEY
from app.services.ctem.core import system_actor
from app.services.ctem.core.card_leads import PREVIOUS_ANSWER_LEAD
from app.services.ctem.decisions import decision_retarget
from app.services.ctem.decisions.decision_retarget import NOT_APPLIED_EVIDENCE
from app.services.ctem.risks import case_events, close_reasons, new_facts
from app.services.ctem.scoping import (
    advisory_members,
    case_history,
    case_relevance,
    scope_gate,
    settled_relevance,
    stale_decisions,
)
from app.services.ctem.scoping.stale_decisions import DECISION_PREFIX, JOINED_AT_KEY, joined_signals
from app.services.ctem.signals import case_link
from app.services.ctem.signals import signals as signal_rules

logger = logging.getLogger(__name__)

#: What a hunt result that is no clean triage brings: rows about the threat, unexplained or not reviewed.
_HUNT_NOT_CLEARED = "a hunt result that does not clear the threat"
#: The payload key of the held answer a new card replaces, with what changed since.
PREVIOUS_ANSWER_KEY = "previous_answer"
#: Changes a card line names; the rest are counted.
_CHANGES_SHOWN = 3
_CHANGE_MAX = 80
#: Decisions of one case read, newest first, to find the answer a new card replaces.
_DECISIONS_READ = 20


@dataclass(frozen=True)
class Assessment:
    """What the re-check of a case says of one decision signals outdated."""

    #: What the joined signals or the re-check changed, in plain words; empty when nothing did.
    changes: tuple[str, ...]
    #: Joined signals the newest record after the last join does not name (all of them without such a record).
    uncounted: tuple[str, ...]
    #: Whether a re-check naming every joined signal can still find that nothing changed.
    open_question: bool
    recheck_at: datetime | None = None
    score: Any = None
    bar: Any = None

    @property
    def settled(self) -> bool:
        return not self.changes and not self.uncounted and self.recheck_at is not None


def is_not_relevant_close(option: object, label: object = None) -> bool:
    """Whether the option a person chose is the not-relevant close of the case (pure).

    A narrower reading than ``closes_on_answer``, which holds a close: that one also covers an accepted risk
    and a resolve, never applied without the person.
    """
    key = str(option or "").strip()
    if not key or not rules.chooses_close(key, label):
        return False
    words = " ".join(f"{key} {label or ''}".replace("_", " ").replace("-", " ").casefold().split())
    return key.casefold() == rules.CLOSE_OPTION or "not relevant" in words


def held_close_of(payload: object) -> dict[str, Any] | None:
    """The not-relevant close a person gave that *payload* holds for joined signals, else ``None`` (pure)."""
    from app.services.work_item_answer_consumers import BY_USER_KEY

    answer = payload.get("answer") if isinstance(payload, dict) else None
    if not isinstance(answer, dict) or answer.get(NOT_APPLIED_KEY) != NOT_APPLIED_EVIDENCE:
        return None
    if not answer.get(BY_USER_KEY) or answer.get("actor") or not answer.get("answered_at"):
        return None
    return answer if is_not_relevant_close(answer.get("option"), answer.get("label")) else None


def _text(value: object) -> str:
    return " ".join(str(value or "").split()).casefold()


def _evidence(signal: Any) -> dict[str, Any]:
    evidence = getattr(signal, "evidence", None)
    return evidence if isinstance(evidence, dict) else {}


def _utc(at: datetime) -> datetime:
    return at if at.tzinfo is not None else at.replace(tzinfo=UTC)


def _entry(signal: Any) -> str:
    return _text(_evidence(signal).get(advisory_members.SOURCE_ENTRY_EVIDENCE))


def _version(signal: Any) -> tuple[str, str]:
    evidence = _evidence(signal)
    return _text(signal_facts.affected_package(evidence)), _text(evidence.get("installed_version"))


def _assets(signal: Any) -> set[str]:
    evidence = _evidence(signal)
    named = [evidence.get("code_repo_name"), evidence.get("container_repo_name")]
    return {_text(a) for a in (*primary_assets.decision_assets(getattr(signal, "decision", None)), *named) if _text(a)}


def _hunt_result(signal: Any) -> bool:
    """Whether *signal* is what a PIR desk hunt found, its hits or their triage (pure)."""
    return scope_gate.pir_desk_hits(
        getattr(signal, "source_provider", None),
        getattr(signal, "subject_kind", None),
        getattr(signal, "dedupe_key", None),
    )


def _clears_the_threat(signal: Any) -> bool:
    return signal_rules.clean_triage(getattr(signal, "dedupe_key", None), _evidence(signal))


def signal_changes(signal: Any, earlier: Sequence[Any]) -> list[str]:
    """What *signal* brings that no *earlier* signal of the case carried, its branch left aside (pure)."""
    fact = new_facts.new_relevance_fact(
        signal,
        settled_relevance.known_facts((s.evidence, s.decision, s.trigger_path, s.source_provider) for s in earlier),
    )
    if _hunt_result(signal):
        found = [] if _clears_the_threat(signal) else [_HUNT_NOT_CLEARED]
        return [*found, fact] if fact else found
    changes: list[str] = []
    ids = advisory_members.advisory_ids(signal)
    new = sorted(ids - {i for s in earlier for i in advisory_members.advisory_ids(s)})
    if new or not ids:
        changes.append(f"new advisory {', '.join(new)}" if new else "an advisory that is not known")
    package, version = _version(signal)
    if not package or not version:
        changes.append("a package version that is not known")
    elif (package, version) not in {_version(s) for s in earlier}:
        changes.append(f"new vulnerable version {package} {version}")
    assets = _assets(signal)
    unseen = sorted(assets - {a for s in earlier for a in _assets(s)})
    if unseen or not assets:
        changes.append(f"new asset {', '.join(unseen)}" if unseen else "an asset that is not known")
    file = _text(_evidence(signal).get("affected_file"))
    if file not in {_text(_evidence(s).get("affected_file")) for s in earlier}:
        changes.append(f"new file {file}" if file else "a file that is not known")
    return [*changes, fact] if fact else changes


def counted_signals(record: object) -> dict[str, str]:
    """``{signal id: branch}`` of the signals a relevance record names, ``""`` for a branch it does not (pure)."""
    rows = record.get("signals") if isinstance(record, dict) else None
    return {str(r["id"]): _text(r.get("branch")) for r in rows or [] if isinstance(r, dict) and r.get("id")}


def covered_branches(record: object) -> set[str]:
    """Every branch a relevance record says its score covers (pure)."""
    named = record.get("branches") if isinstance(record, dict) else None
    listed = {_text(b) for b in named} if isinstance(named, list) else set()
    return {b for b in (*listed, *counted_signals(record).values()) if b}


def _history_changes(history: Iterable[Any], *, since: datetime) -> list[str]:
    """What was recorded on the case since the first join that weighs on its relevance (pure).

    The newest scoping verdict counts, whether or not a score came with it.
    """
    changes: list[str] = []
    affected_before = affected_now = False
    for event in sorted(history, key=lambda e: _utc(e.at)):
        at = _utc(event.at)
        if event.kind == "exploitation" and at >= since:
            changes.append("a new exploitation report")
        elif event.kind == case_relevance.CVE_RECORD_KIND and at >= since:
            changes.append("a new CVE on the case")
        elif event.kind == "note" and scoping_verdicts.scoping_verdict(event.reason) is not None:
            affected = scoping_verdicts.scoping_verdict(event.reason) == scoping_verdicts.SCOPING_AFFECTED
            affected_before = affected if at < since else affected_before
            affected_now = affected
    if affected_now and not affected_before:
        changes.append("the exposure is now proven")
    return list(dict.fromkeys(changes))


def _uncleared_since(filed: datetime, signals: dict[str, Any], history: Iterable[Any]) -> bool:
    """Whether a hunt result that is no clean triage joined, or was recorded again, since *filed* (pure).

    Read on every signal of the case: one that repeats what the members say flags no decision (#7328), and a
    triage recorded again on the same key joins nothing.
    """
    joined = {str(e.issue).partition(":")[2] for e in history if case_link.signal_joined(e) and _utc(e.at) >= filed}
    return any(
        (sid in joined or s.last_seen_at is None or _utc(s.last_seen_at) >= filed) and not _clears_the_threat(s)
        for sid, s in signals.items()
        if _hunt_result(s)
    )


async def assess(db: Any, item: Any) -> Assessment | None:
    """What the case of *item* learned since signals joined it, or ``None`` when *item* is no flagged decision.

    Read against the signals the decision was filed on and the last score before the first join. Reads only.
    """
    from app.models.ctem_case import OPEN_STATES, CtemCase
    from app.models.ctem_signal import CtemSignal
    from app.services.work_item_ctem_case import case_id_of

    joined = joined_signals(getattr(item, "payload", None))
    key = str(getattr(item, "correlation_key", None) or "")
    case_id = case_id_of(key) if joined and key.startswith(DECISION_PREFIX) else None
    case = await db.get(CtemCase, case_id) if case_id is not None else None
    if case is None or case.state not in OPEN_STATES or getattr(case, "demo", False):
        return None
    # An event a merge moved in names the folded case in ``from_value`` (#6450): it says nothing of this one,
    # but for an exploitation or a CVE record, whose ``from_value`` is its own.
    moved = ("signal", "note", case_relevance.RELEVANCE_KIND)
    history = [
        e
        for e in (await case_history.events_of(db, [case.id])).get(case.id, [])
        if e.at is not None and not (e.kind in moved and e.from_value)
    ]
    signals = {
        str(s.id): s for s in (await db.execute(select(CtemSignal).where(CtemSignal.case_id == case.id))).scalars()
    }
    wanted = {f"{close_reasons.SIGNAL_SOURCE}:{sid}": sid for sid in joined}
    times = [(wanted[str(e.issue)], _utc(e.at)) for e in history if case_link.signal_joined(e) and e.issue in wanted]
    if {sid for sid, _ in times} != set(joined) or not set(joined) <= set(signals):
        return Assessment(("a signal that can no longer be read",), tuple(joined), False)
    first, last = min(at for _, at in times), max(at for _, at in times)
    with suppress(ValueError):  # flagged without that time: the history rows say when they joined
        last = max(last, _utc(datetime.fromisoformat(str((item.payload or {}).get(JOINED_AT_KEY)))))
    records = sorted(
        (
            (_utc(e.at), case_relevance.relevance_of(e.evidence) or {})
            for e in history
            if e.kind == case_relevance.RELEVANCE_KIND
        ),
        key=lambda pair: pair[0],
    )
    before = next((record for at, record in reversed(records) if at < first), None)
    recheck_at, recheck = next(((at, record) for at, record in reversed(records) if at > last), (None, None))

    folded = {f"{close_reasons.SIGNAL_SOURCE}:{sid}" for sid in joined}
    earlier = [
        s
        for sid, s in signals.items()
        if sid not in joined
        and not (isinstance(s.decision, dict) and s.decision.get(advisory_members.FOLDED_INTO) in folded)
    ]
    entries = {e for s in earlier if (e := _entry(s))}
    covered = covered_branches(before)
    counted = counted_signals(recheck)
    uncounted = tuple(sid for sid in joined if sid not in counted)
    changes = [c for sid in joined for c in signal_changes(signals[sid], earlier)]
    changes += _history_changes(history, since=first)
    if _uncleared_since(min(first, _utc(item.created_at or first)), signals, history):
        changes.append(_HUNT_NOT_CLEARED)
    unplaced = [sid for sid in joined if _entry(signals[sid]) not in entries and not _hunt_result(signals[sid])]
    open_question = bool(uncounted) and not changes and (not unplaced or bool(covered))
    if not uncounted:
        for sid in unplaced:
            branch = counted[sid]
            if not branch:
                changes.append("a branch that is not known")
            elif branch not in covered:
                changes.append(f"branch {branch}, not covered by the last score")
    score, bar = (recheck or {}).get("score"), (recheck or {}).get("bar")
    if recheck is not None and (recheck.get("relevant") is True or score is None or bar is None or score >= bar):
        changes.append(f"the relevance score is {score} against a bar of {bar}")
    return Assessment(tuple(dict.fromkeys(changes)), uncounted, open_question, recheck_at, score, bar)


async def settled_by_recheck(
    db: Any, item: Any, *, option: object, label: object, by_person: bool
) -> Assessment | None:
    """The re-check that lets the close *option* apply on *item* although signals joined it, else ``None``.

    Never raises: a read that fails leaves the close held, as before.
    """
    if not by_person or not is_not_relevant_close(option, label):
        return None
    try:
        async with db.begin_nested():
            found = await assess(db, item)
    except Exception:
        logger.warning("CTEM decision %s: re-check unreadable, its close stays held", item.id, exc_info=True)
        return None
    return found if found is not None and found.settled else None


def _when(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%d %b %Y %H:%M UTC")


def applied_words(found: Assessment, *, answered_at: datetime) -> str:
    """The words an answer applied after a re-check is recorded with on its item (pure)."""
    recheck = _when(found.recheck_at) if found.recheck_at is not None else "the case"
    return (
        f"answered {_when(answered_at)}; applied by the platform after the re-check of {recheck}: score {found.score} "
        f"under the bar of {found.bar}, nothing material changed"
    )


def record_on_case(
    db: Any, item: Any, found: Assessment, *, label: object, who: str | None, answered_at: datetime, now: datetime
) -> None:
    """Write on the case history who closed it, when, the re-check and that the platform applied the answer."""
    from app.services.work_item_ctem_case import case_id_of

    case_id = case_id_of(str(item.correlation_key))
    if case_id is None or found.recheck_at is None:
        return
    count = len(joined_signals(item.payload))
    joined = "1 signal that joined" if count == 1 else f"{count} signals that joined"
    reason = (
        f'Recorded answer applied by the platform: {who or "a person"} chose "{label}" on {_when(answered_at)}. '
        f"The re-check of {_when(found.recheck_at)} counts the {joined} the case: relevance score {found.score} under "
        f"the bar of {found.bar}, no new advisory, asset, branch, vulnerable version or exploitation report."
    )
    db.add(case_events.case_event(case_id, system_actor.SYSTEM_ACTOR, "note", now, reason=reason))


async def apply_held_answers(case_id: uuid.UUID) -> list[dict[str, Any]]:
    """Apply each close held on *case_id* that its newest re-check settles; what became of each held close.

    Called once a relevance record is committed. ``{decision_id, answer, answered_by, applied}`` per held
    close, with ``changed`` (what a new card must name) and ``signals_not_counted`` when it is not applied.
    The answer goes through ``work_item.answer_work_item`` as the person who gave it, so the access rules,
    the decisions row and the owner's run are those of any answer. Never raises.
    """
    from app.core.database import async_session
    from app.models.work_item import WorkItem
    from app.services import work_item as items
    from app.services.company_managed_writes import person_writer
    from app.services.work_item_answer_consumers import BY_USER_KEY

    out: list[dict[str, Any]] = []
    try:
        async with async_session() as db:
            held = [
                (i.id, answer)
                for i in await stale_decisions.open_decisions(db, str(case_id))
                if (answer := held_close_of(i.payload))
            ]
        for item_id, answer in held:
            async with async_session() as db:
                item = await db.get(WorkItem, item_id)
                found = await assess(db, item) if item is not None else None
                person = uuid.UUID(str(answer[BY_USER_KEY]))
                writer = person_writer(is_admin=await items._answerer_is_admin(db, person), user_id=person)
            if found is None:
                continue
            row = {
                "decision_id": str(item_id),
                "answer": answer.get("label") or answer.get("option"),
                "answered_by": answer.get("answered_by"),
                "applied": False,
            }
            if found.settled:
                view = await items.answer_work_item(
                    str(item_id),
                    user_id=str(person),
                    option=answer.get("option"),
                    text=answer.get("text"),
                    answered_by=answer.get("answered_by"),
                    writer=writer,
                    held_since=datetime.fromisoformat(str(answer["answered_at"])),
                )
                row["applied"] = view is not None and not view.get("answer_warning")
            if not row["applied"]:
                row["changed"] = list(found.changes) or None
                row["signals_not_counted"] = list(found.uncounted) or None
            out.append({k: v for k, v in row.items() if v is not None})
    except Exception:
        # The answer stays held and shown on its card; the next re-check reads it again.
        logger.warning("CTEM case %s: held answers not applied after its re-check", case_id, exc_info=True)
    return out


async def refuse_withdrawal(db: Any, item: Any, *, by_agent: bool) -> None:
    """``ValueError`` when an agent cancels a decision whose held close the re-check can still settle.

    Only while the case is not re-checked on every joined signal and nothing is known to have changed: once
    something changed, or once a person withdraws it, the decision is cancelled as before.
    """
    held = held_close_of(getattr(item, "payload", None)) if by_agent else None
    if held is None:
        return
    found = await assess(db, item)
    if found is None or not found.open_question:
        return
    raise ValueError(
        f'this decision holds "{held.get("label") or held.get("option")}", answered by '
        f"{held.get('answered_by') or 'a person'}: re-score the case before cancelling it. Write the scoping note with "
        "update_ctem_case, its relevance naming in signals each joined signal, with its branch when it has one: "
        f"{', '.join(found.uncounted)}. The platform applies the answer when nothing changed; otherwise cancel this "
        "decision and file one new card"
    )


def previous_answer_line(previous: dict[str, Any]) -> str:
    """The card line showing the answer a new card replaces and what changed since (pure)."""
    changed = [str(c)[:_CHANGE_MAX] for c in previous.get("changed") or []]
    more = len(changed) - _CHANGES_SHOWN
    named = "; ".join(changed[:_CHANGES_SHOWN]) + (f"; {more} more" if more > 0 else "")
    count = int(previous.get("joined") or 0)
    since = f"{count} signal{'s' if count != 1 else ''} joined the case after it was asked"
    who = previous.get("answered_by") or "a person"
    said = f'{PREVIOUS_ANSWER_LEAD} "{previous.get("label")}" by {who}, not applied'
    return f"{said}: {since}. What changed: {named}." if named else f"{said}: {since}."


async def with_previous_answer(db: Any, key: object, ask: Any, payload: Any) -> tuple[Any, Any]:
    """*ask* and *payload* of a new decision, showing the held close it replaces and what changed since.

    Read on the case's newest decision that carries an answer: one applied since leaves the card as it is.
    A card filed again without an answer in between keeps the line. Never fails the filing.
    """
    from app.models.work_item import WorkItem
    from app.services.decision_ask import MAX_CONTEXT_CHARS, full_context, lead_full_context
    from app.services.work_item_ctem_case import case_id_of

    text = str(key or "")
    case_id = case_id_of(text) if text.startswith(DECISION_PREFIX) else None
    if case_id is None or not isinstance(ask, dict) or not ask.get("options"):
        return ask, payload
    previous: dict[str, Any] | None = None
    try:
        async with db.begin_nested():
            rows = await db.execute(
                select(WorkItem)
                .where(WorkItem.correlation_key.like(f"{DECISION_PREFIX}%{case_id}"))
                .order_by(WorkItem.created_at.desc())
                .limit(_DECISIONS_READ)
            )
            for item in rows.scalars():
                data = item.payload if isinstance(item.payload, dict) else {}
                held = decision_retarget.held_answer(data)
                if held is not None and held["reason"] == NOT_APPLIED_EVIDENCE and item.status == "cancelled":
                    found = await assess(db, item)
                    previous = {**held, "decision_id": str(item.id), "changed": list(found.changes) if found else []}
                elif not data.get("answer") and isinstance(data.get(PREVIOUS_ANSWER_KEY), dict):
                    previous = data[PREVIOUS_ANSWER_KEY]
                elif not data.get("answer"):
                    continue
                break
    except Exception:
        logger.warning("CTEM case %s: the answer a new decision replaces was not read", case_id, exc_info=True)
        return ask, payload
    if previous is None:
        return ask, payload
    line = previous_answer_line(previous)
    if PREVIOUS_ANSWER_LEAD not in full_context(ask):
        ask = lead_full_context(ask, line, full_context(ask), MAX_CONTEXT_CHARS)
    return ask, {**(payload if isinstance(payload, dict) else {}), PREVIOUS_ANSWER_KEY: previous}


__all__ = [
    "PREVIOUS_ANSWER_KEY",
    "Assessment",
    "applied_words",
    "apply_held_answers",
    "assess",
    "counted_signals",
    "covered_branches",
    "held_close_of",
    "is_not_relevant_close",
    "previous_answer_line",
    "record_on_case",
    "refuse_withdrawal",
    "settled_by_recheck",
    "signal_changes",
    "with_previous_answer",
]
