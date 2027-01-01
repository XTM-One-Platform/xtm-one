# SPDX-License-Identifier: Apache-2.0

"""The devices recorded on the case of a control."""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import String, cast, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.services.ctem.assets import live_devices
from app.services.ctem.cases import (
    case_open,
    case_rescope,
    coverage_cases,
    decision_titles,
    member_ends,
    sensor_coverage,
    side_finding_record,
    silence_ended,
    silent_sensor_cases,
    source_control_reads,
)
from app.services.ctem.cases import case_side_findings as side
from app.services.ctem.core.deadline import past_deadline
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.risks import case_events, case_keys
from app.services.ctem.scoping import case_fix, control_signals, pending_events, person_choice
from app.services.ctem.signals import signals as ctem_signals
from app.services.ctem.signals.case_link import SIGNAL_SOURCE

logger = logging.getLogger(__name__)


#: #5584 reopen 2: the evidence keys a control reading lists the devices failing it under, first found wins.
_CONTROL_DEVICE_KEYS: tuple[str, ...] = (
    "failing_devices",
    "failing_assets",
    "affected_devices",
    "affected_assets",
    "devices",
    "machines",
)


#: #5584 reopen 2: most devices read from one control reading.
CONTROL_MEMBERS_MAX = 500


#: #5584 reopen 2: most member signals one fold records; the next sweep records the rest (each is deduped).
CONTROL_MEMBERS_PER_FOLD = 200


def control_devices(evidence: Any, depth: int = 0) -> list[str]:
    """The devices a control reading lists as failing its control, in order, at most :data:`CONTROL_MEMBERS_MAX` (pure).

    #5584 reopen 2: a list of names (or of objects with ``name`` / ``device`` / ``hostname``) under
    :data:`_CONTROL_DEVICE_KEYS`, nested readings included (``reading.failing_devices``). A count alone
    ("165 of 165 Macs") names no device: nothing is invented.
    """
    if not isinstance(evidence, dict) or depth > 3:
        return []
    for name in _CONTROL_DEVICE_KEYS:
        raw = evidence.get(name)
        if isinstance(raw, list):
            names: list[str] = []
            for item in raw:
                if isinstance(item, dict):
                    item = item.get("name") or item.get("device") or item.get("hostname") or item.get("asset")
                text_ = " ".join(str(item).split())[:200] if isinstance(item, str) else ""
                if text_:
                    names.append(text_)
            found = list(dict.fromkeys(names))[:CONTROL_MEMBERS_MAX]
            if found:
                return found
    for value in evidence.values():
        nested = value if isinstance(value, list) else [value]
        for item in nested:
            found = control_devices(item, depth + 1) if isinstance(item, dict) else []
            if found:
                return found
    return []


@dataclass(frozen=True)
class MemberMoves:
    """How many devices one control read brought into a case and took out of it (#7550)."""

    joined: int = 0
    #: Recorded as findings of the case, their signal not in it yet (held by the gate, case opening paused).
    recorded: int = 0
    reopened: int = 0
    left: int = 0

    @property
    def came(self) -> int:
        """The devices a decision has to count anew: a device that only left is none of them."""
        return self.joined + self.recorded + self.reopened

    @property
    def total(self) -> int:
        return self.came + self.left

    def words(self) -> str:
        """What happened, as the case history says it; empty when nothing did."""
        said = (
            (self.joined, "joined"),
            (self.recorded, "recorded, not in the case yet"),
            (self.reopened, "reopened"),
            (self.left, "left"),
        )
        return ", ".join(f"{count} device(s) {what}" for count, what in said if count)


#: #5584 reopen: most loose control signals one control fold reads to join its case.
LOOSE_CONTROL_BATCH = 500


def _same_fix(key: str, other: str) -> bool:
    """Whether two control keys are one fix (pure): the states of a silent sensor are (#7319)."""
    return case_keys.canonical_key(key) == case_keys.canonical_key(other)


async def join_loose_control_signals(
    db: AsyncSession,
    organization_id: uuid.UUID,
    case: CtemCase,
    fix: case_fix.CaseFix,
    *,
    events: pending_events.PendingEvents | None,
    now: datetime,
) -> set[str]:
    """Join to *case* the confirmed ``control_decay`` signals of other devices naming its control; the devices joined.

    #5584 reopen: a device whose signal waits outside any case (opening paused, a drain not run yet)
    becomes a member of the control's case at the fold, as a new signal would by the case key. The
    join is :func:`join_case`'s: a signal that opens no case, or a vertical whose opening is paused,
    stays as it is. Never raises (logged); the caller commits.
    """
    try:
        rows = list(
            (
                await db.execute(
                    select(CtemSignal)
                    .where(
                        CtemSignal.organization_id == organization_id,
                        CtemSignal.trigger_path == "control_decay",
                        CtemSignal.state == "confirmed",
                        CtemSignal.case_id.is_(None),
                    )
                    .order_by(CtemSignal.created_at.asc())
                    .limit(LOOSE_CONTROL_BATCH)
                )
            )
            .scalars()
            .all()
        )
        joined: set[str] = set()
        matching = [
            s
            for s in rows
            if (named := control_signals.control_fix_of(s)) is not None and _same_fix(named.key, fix.key)
        ]
        if not matching:
            return joined
        ended = await silence_ended.ended(db, matching, now=now)
        async with db.begin_nested():
            for signal in matching:
                if await case_open.join_case(db, signal, case, events=events, now=now, ended=ended):
                    joined.add(str(signal.subject_ref or "").strip().lower())
        return joined
    except Exception:
        logger.warning("CTEM case %s: loose control signals not joined (#5584)", case.id, exc_info=True)
        return set()


#: #5584 reopen 2: the source of the member signals a control reading's device list records.
CONTROL_MEMBER_SOURCE = "ctem-control-reading"


def control_member_evidence(evidence: dict[str, Any]) -> dict[str, Any]:
    """The evidence of one member signal recorded from a control reading (#5584 reopen 2, pure).

    The reading's evidence without its device lists (each member names itself), marked as taken
    from the reading: :func:`control_fix_of` reads the same control, fix or health state from it,
    so the member lands on the control's case by its key. The case the reading itself was found on is
    left out too (#6543): the member names the case that records it.
    """

    def strip(value: Any, depth: int = 0) -> Any:
        if isinstance(value, dict) and depth <= 3:
            return {k: strip(v, depth + 1) for k, v in value.items() if k not in _CONTROL_DEVICE_KEYS}
        if isinstance(value, list) and depth <= 3:
            return [strip(v, depth + 1) for v in value]
        return value

    kept: dict[str, Any] = {k: strip(v, 1) for k, v in evidence.items() if k not in _CONTROL_DEVICE_KEYS}
    kept.pop("found_on_case", None)
    kept["member_of_control_reading"] = True
    return kept


def read_keys(key: str) -> tuple[str, ...]:
    """The control keys whose source reads list the devices of a case keyed on *key* (pure)."""
    silent = case_keys.canonical_key(key) == case_keys.SILENT_SENSOR_KEY
    return case_keys.SILENT_SENSOR_CONTROLS if silent else (key,)


async def _members_held_elsewhere(
    db: AsyncSession, case: CtemCase, fix: case_fix.CaseFix, recorded: dict[str, list[uuid.UUID]]
) -> set[str]:
    """The devices of *recorded* (device: the signals its side findings name) to record again on *case* (#6543).

    A device recorded on the case is a member of it only when its signal is: one whose every signal is
    attached to another case, none of them under the key of this control, was taken by another control's
    case before the key named the control. A signal in no case yet (the gate, the opening) still counts,
    and so does one already recorded under this control's key: recording it again would change nothing
    and add one more history event each sweep. A signal withdrawn before it joined (#7436, its sensor sent data again)
    no longer counts: the device the read lists again is a new finding. No read when *recorded* is empty.
    """
    ids = {signal_id for named in recorded.values() for signal_id in named}
    if not ids:
        return set()
    rows = (
        await db.execute(
            select(CtemSignal.id, CtemSignal.case_id, CtemSignal.dedupe_key, CtemSignal.state).where(
                CtemSignal.organization_id == case.organization_id, CtemSignal.id.in_(ids)
            )
        )
    ).all()
    stored = {signal_id: (case_id, key, state) for signal_id, case_id, key, state in rows}
    controls = [key.partition(":")[2] for key in read_keys(fix.key)]
    out: set[str] = set()
    for device, named in recorded.items():
        own_keys = {ctem_signals.control_member_key(device, control) for control in controls}
        held = [stored[signal_id] for signal_id in named if signal_id in stored]
        if held and all(
            (at is None and state == "discarded" and case_rescope.key_freed(key))
            or (at is not None and at != case.id and key not in own_keys)
            for at, key, state in held
        ):
            out.add(device)
    return out


def _signal_ref_id(ref: Any) -> uuid.UUID | None:
    """The signal id of a ``signal:<id>`` history reference, else ``None`` (pure)."""
    kind, _, value = str(ref or "").partition(":")
    try:
        return uuid.UUID(value) if kind == SIGNAL_SOURCE else None
    except ValueError:
        return None


#: #5584 reopen 4: member records one control fold still tries past its deadline, so a late source read moves.
CONTROL_MEMBERS_PAST_DEADLINE = 20


#: #5584 reopen 4: the floor the member records of one control case get after its source read.
CONTROL_MEMBER_SECONDS = 4.0


async def record_control_members(
    db: AsyncSession, case: CtemCase, fix: case_fix.CaseFix, *, now: datetime, deadline: float | None = None
) -> MemberMoves:
    """Record one member signal per device the control reading of *case* lists as failing (#5584 reopen 2).

    Answers the devices that came apart from those that left (#7550): a leave alone is nothing to decide.

    The reading is the evidence of a signal of the case, or of a side finding in its history, that
    names *fix* (:func:`control_fix_of`) and lists devices (:func:`control_devices`). Each device
    with no signal yet is recorded as a side finding of the case (a ``control_decay`` signal on
    the asset, the reading's control in its evidence): the gate decides it and it joins the case
    by the control's key, as a new device of the source would. A device already recorded is a
    re-sighting and adds nothing, unless its signal is attached to another control's case
    (:func:`_members_held_elsewhere`, #6543): it is then recorded again, as this control's own.
    A count with no device list adds nothing. Never raises (logged).

    #5584 reopen 4: with *deadline* (a ``time.monotonic()`` value) the recording stops once it and a
    floor of :data:`CONTROL_MEMBER_SECONDS` have passed and :data:`CONTROL_MEMBERS_PAST_DEADLINE`
    members were tried, so the fold ends inside
    the sweep's budget and its commit keeps them; the next sweep records the rest.
    """
    try:
        readings: list[dict[str, Any]] = []
        signals = (
            await db.execute(select(CtemSignal.evidence, CtemSignal.subject_ref).where(CtemSignal.case_id == case.id))
        ).all()
        members = {str(ref or "").strip().lower() for _evidence, ref in signals}
        readings += [e for e, _ref in signals if isinstance(e, dict)]
        history = (
            await db.execute(
                select(CtemCaseEvent.reason, CtemCaseEvent.to_value, CtemCaseEvent.issue).where(
                    CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind == side.EVENT_KIND
                )
            )
        ).all()
        attached = set(members)
        elsewhere: dict[str, list[uuid.UUID]] = {}
        refused: dict[str, int] = {}
        for reason, *rest in history:
            to_value = rest[0] if rest else side.RECORDED
            try:
                data = json.loads(reason or "{}")
            except ValueError:
                continue
            if not isinstance(data, dict):
                continue
            if str(data.get("source") or "") == CONTROL_MEMBER_SOURCE:
                # #5584 reopen 4: only a RECORDED member counts; a refused one is tried again here, at
                # most CONTROL_MEMBER_RETRIES times, so a device the intake keeps refusing adds no event each sweep.
                subject = str(data.get("subject") or "").strip().lower()
                if to_value != side.UNRECORDED:
                    members.add(subject)
                    signal_id = _signal_ref_id(rest[1] if len(rest) > 1 else None)
                    if signal_id is not None and subject not in attached:
                        elsewhere.setdefault(subject, []).append(signal_id)
                else:
                    refused[subject] = refused.get(subject, 0) + 1
            elif isinstance(data.get("evidence"), dict):
                readings.append(data["evidence"])
        members -= await _members_held_elsewhere(db, case, fix, elsewhere)
        from types import SimpleNamespace

        reopened = left = 0
        details: dict[str, dict[str, str]] = {}
        listed: list[tuple[list[str], dict[str, Any]]] = []
        for evidence in readings:
            devices = control_devices(evidence)
            named = control_signals.control_fix_of(SimpleNamespace(trigger_path="control_decay", evidence=evidence))
            if devices and named is not None and _same_fix(named.key, fix.key):
                listed.append((devices, control_member_evidence(evidence)))
                break
        if not listed:
            # #5584 reopen 3: no reading lists its devices (a count alone): they are read from the source.
            answers: list[tuple[str, source_control_reads.SourceRead]] = []
            for key in read_keys(fix.key):
                answer = await source_control_reads.read_source(db, key)
                if answer is not None and answer.lookback_days:
                    # #6852: the kept answer holds the activity; the threshold is this organization's own.
                    stale_days = await live_devices.stale_after_days(db, case.organization_id)
                    answer = source_control_reads.within_threshold(answer, key, stale_days, now=now)
                if answer is not None and not answer.pending:
                    answers.append((key, answer))
            if answers:
                await _note_source_read(db, case, *answers[0], now=now, also=answers[1:])
            for key, answer in answers:
                if not answer.read:
                    continue
                await _retitle_control_case(db, case, key, answer, now=now)
                devices = list(answer.devices)
                if source_control_reads.silence_not_read(answer, key):
                    # #7531: no activity read, no silence: nobody joins or reopens, and the open members stay.
                    if len(read_keys(fix.key)) == 1:
                        moved = await _reconcile_control_members(db, case, key, answer, now=now)
                        reopened, left = reopened + moved.reopened, left + moved.left
                    continue
                if len(read_keys(fix.key)) > 1:
                    # #7319: the daily evaluation ends a silent sensor; the read lists the devices and brings one back.
                    devices = await _not_replaced(db, case, answer, now=now)
                    reopened += await _reopen_silent_members(db, case, key, devices, answer, now=now)
                    left += await _leave_never_silent(db, case, key, devices, answer, now=now)
                else:
                    # #5987: the read is the members' truth: recovered members close, returning ones reopen.
                    moved = await _reconcile_control_members(db, case, key, answer, now=now)
                    reopened, left = reopened + moved.reopened, left + moved.left
                if key in case_keys.SENSOR_STATE_CONTROLS and devices:
                    followed = await silent_sensor_cases.followed_devices(db, case.organization_id)
                    devices = [d for d in devices if d.strip().lower() not in followed]
                source_evidence = source_control_reads.member_evidence(key)
                if devices and source_evidence is not None:
                    listed.append((devices, source_evidence))
                    details.update(getattr(answer, "details", None) or {})
        recorded: set[str] = set()
        outcomes: list[dict[str, Any]] = []
        tried = 0
        # A source read can spend the fold's floor waiting: the members get a short floor of their own.
        members_deadline = None if deadline is None else max(deadline, time.monotonic() + CONTROL_MEMBER_SECONDS)
        for devices, member_evidence in listed:
            for device in devices:
                if len(recorded) >= CONTROL_MEMBERS_PER_FOLD:
                    break
                if tried >= CONTROL_MEMBERS_PAST_DEADLINE and past_deadline(members_deadline):
                    logger.info(
                        "CTEM case %s: %s member device(s) recorded before the fold deadline; the next sweep "
                        "records the rest (#5584)",
                        case.id,
                        len(recorded),
                    )
                    break
                if device.lower() in members or refused.get(device.lower(), 0) >= CONTROL_MEMBER_RETRIES:
                    continue
                members.add(device.lower())
                tried += 1
                finding = side.SideFinding(
                    subject=device,
                    subject_kind="asset",
                    trigger_path="control_decay",
                    source=CONTROL_MEMBER_SOURCE,
                    evidence=control_device_facts(member_evidence, details.get(device.lower()), now=now),
                )
                _event_row, why = await side_finding_record.record(
                    db, case, finding, actor=SYSTEM_ACTOR, now=now, report=outcomes
                )
                if why is None:
                    recorded.add(device.lower())
        joined = {str(o["subject"]).lower() for o in outcomes if o["recorded"] and o.get("case_id") == str(case.id)}
        if recorded:
            # #5987: a device newly listed joins the case now (the gate confirmed it), not only as a side finding.
            joined |= await join_loose_control_signals(db, case.organization_id, case, fix, events=None, now=now)
        return MemberMoves(joined=len(joined), recorded=len(recorded - joined), reopened=reopened, left=left)
    except Exception:
        logger.warning("CTEM case %s: control reading members not recorded (#5584)", case.id, exc_info=True)
        return MemberMoves()


#: #5584 reopen 4: how many times a member the intake refused is recorded again before it is left out.
CONTROL_MEMBER_RETRIES = 3


#: #5987: the ``reason`` lead of a member closed because the control read shows it healthy.
CONTROL_MEMBER_RECOVERED = "recovered on the control read"


#: #6852: the ``reason`` lead of a sensor health member the read closed: its sensor sent activity within the
#: threshold, or its health state changed. Neither says the sensor reports now, so it is never called recovered.
SENSOR_MEMBER_LEFT = "left the case on the control read"


#: #5987: the ``reason`` lead of a closed member the control read lists failing again.
CONTROL_MEMBER_FAILING_AGAIN = "failing again on the control read"


#: #6544: the ``reason`` lead of a coverage gap an earlier control read closed without measuring it.
COVERAGE_GAP_NOT_MEASURED = "reopened, a control read does not measure coverage"


def _days_since(value: str, now: datetime) -> int | None:
    """Whole days from the ISO 8601 *value* to *now*, ``None`` when it is not a time (#5987, pure)."""
    try:
        at = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    return max(0, (now - at).days)


#: What the evidence of a device says when its sensor activity was not read.
ACTIVITY_NOT_KNOWN = "not known"


def control_device_facts(evidence: dict[str, Any], info: dict[str, str] | None, *, now: datetime) -> dict[str, Any]:
    """*evidence* with what the control read knows of one device (#5987, pure).

    ``device_id`` (the source's machine id, the asset is resolved by it), ``last_seen`` (a check-in),
    ``sensor_last_event`` (its last sensor activity), ``days_silent`` since that activity and, on a sensor
    health control, the line saying the stale-device policy does not apply. With no activity known,
    ``sensor_activity`` says so and no silence is counted: a check-in is no activity (#6852).
    """
    out = dict(evidence)
    info = info or {}
    for key in ("device_id", "last_seen", "sensor_last_event"):
        if info.get(key):
            out[key] = str(info[key])[:100]
    since = out.get("sensor_last_event")
    days = _days_since(str(since), now) if since else None
    if days is not None:
        out["days_silent"] = days
        out.pop("sensor_activity", None)
    elif info:
        out.pop("days_silent", None)
        none_in = info.get("no_activity_days")
        out["sensor_activity"] = f"none in the last {none_in} days" if none_in else ACTIVITY_NOT_KNOWN
    if out.get("health_status"):
        out["stale_policy"] = source_control_reads.STALE_POLICY_LINE
    return out


async def _closed_by_control_reconcile(db: AsyncSession, case: CtemCase, issues: list[str]) -> set[str]:
    """The member *issues* of *case* whose latest close or reopen event is a control reconcile's close (#5987).

    Only those may reopen: when a read lists their device again, or once for a coverage gap the read
    never measured (#6544). A member another pass closed (the retired-asset pass of
    ``ctem_case_asset_retire`` for an archived, retired or decommissioned asset, a person) stays closed
    even when the source still lists the device. One read, none when *issues* is empty.
    """
    latest = await _latest_reasons(db, case, issues)
    return {i for i, reason in latest.items() if reason.startswith((CONTROL_MEMBER_RECOVERED, SENSOR_MEMBER_LEFT))}


async def _latest_reasons(db: AsyncSession, case: CtemCase, issues: list[str]) -> dict[str, str]:
    """The reason of the latest close or reopen of each of *issues* on *case*; no read when there is none."""
    if not issues:
        return {}
    rows = (
        await db.execute(
            select(CtemCaseEvent.issue, CtemCaseEvent.reason)
            .where(
                CtemCaseEvent.case_id == case.id,
                CtemCaseEvent.kind.in_(("issue_closed", "issue_reopened")),
                CtemCaseEvent.issue.in_(issues),
            )
            .order_by(CtemCaseEvent.at.asc())
        )
    ).all()
    latest: dict[str, str] = {}
    for issue, reason in rows:
        latest[str(issue)] = str(reason or "")
    return latest


async def _not_replaced(
    db: AsyncSession, case: CtemCase, answer: source_control_reads.SourceRead, *, now: datetime
) -> list[str]:
    """The devices *answer* lists, without an old enrolment another record replaced (#6616, #7319)."""
    ids = {d: str((answer.details.get(d.lower()) or {}).get("device_id") or "").lower() for d in answer.devices}
    stale_days = await live_devices.stale_after_days(db, case.organization_id)
    gone = await sensor_coverage.replaced_devices(
        db, case.organization_id, [i for i in ids.values() if i], now - timedelta(days=stale_days)
    )
    return [device for device, device_id in ids.items() if device_id not in gone]


#: #7319: the ``reason`` leads of a closed silent-sensor member a later read may open again: its sensor was back.
_SENSOR_WAS_BACK: tuple[str, ...] = (
    CONTROL_MEMBER_RECOVERED,
    SENSOR_MEMBER_LEFT,
    "no longer holds: seen_again",
    "no longer holds: under_threshold",
)


async def _reopen_silent_members(
    db: AsyncSession, case: CtemCase, key: str, devices: list[str], answer: Any, *, now: datetime
) -> int:
    """Refresh the members of the *devices* a read finds silent, and reopen one per device that has none open (#7319).

    How many reopened. Only a member that closed because its sensor was back reopens: one a person, a retired asset or a
    newer reading of the device closed stays closed.
    """
    names = {device.strip().lower() for device in devices}
    rows = (
        await db.execute(
            select(CtemSignal, CtemCaseIssue)
            .join(CtemCaseIssue, CtemCaseIssue.external_id == cast(CtemSignal.id, String))
            .where(
                CtemSignal.case_id == case.id,
                CtemSignal.subject_kind == "asset",
                CtemCaseIssue.case_id == case.id,
                CtemCaseIssue.source == SIGNAL_SOURCE,
            )
            .order_by(CtemSignal.last_seen_at.desc(), CtemSignal.id)
        )
    ).all()
    held: dict[str, list[tuple[CtemSignal, CtemCaseIssue]]] = {}
    for signal, member in rows:
        name = str(signal.subject_ref or "").strip().lower()
        if name not in names:
            continue
        held.setdefault(name, []).append((signal, member))
        if signal.trigger_path == "control_decay":
            evidence = signal.evidence if isinstance(signal.evidence, dict) else {}
            refreshed = control_device_facts(evidence, answer.details.get(name), now=now)
            if refreshed != evidence:
                signal.evidence = refreshed
    closed = {name: found for name, found in held.items() if not any(member.open for _signal, member in found)}
    latest = await _latest_reasons(
        db, case, [f"{SIGNAL_SOURCE}:{s.id}" for found in closed.values() for s, _m in found]
    )
    reopened = 0
    for found in closed.values():
        back = next(
            ((s, m) for s, m in found if latest.get(f"{SIGNAL_SOURCE}:{s.id}", "").startswith(_SENSOR_WAS_BACK)), None
        )
        if back is None:
            continue
        signal, member = back
        member.open = True
        reopened += 1
        control = key.removeprefix(control_signals.CONTROL_KEY_PREFIX)
        reason = (
            f"{CONTROL_MEMBER_FAILING_AGAIN}: {source_control_reads.SOURCE_LABEL} read at "
            f"{answer.tried_at or now.isoformat()} lists {signal.subject_ref} for {control}"
        )
        issue = f"{SIGNAL_SOURCE}:{signal.id}"
        db.add(case_events.case_event(case.id, SYSTEM_ACTOR, "issue_reopened", now, issue=issue, reason=reason[:300]))
    return reopened


#: #7531: the evidence key of a member a read with no activity brought in, once a later read found it silent.
SILENCE_READ_AT = "silence_read_at"


async def _silence_never_read(db: AsyncSession, case: CtemCase, signals: Sequence[CtemSignal]) -> set[uuid.UUID]:
    """The *signals* a control read brought into *case* without reading their activity, none found silent since (#7531).

    Such a read recorded the device with its activity not known, or reopened it at that same time. A later reading
    that found the device silent, or a later close or reopen for another reason, settles it.
    """
    rows = (
        await db.execute(
            select(CtemCaseEvent.kind, CtemCaseEvent.issue, CtemCaseEvent.reason, CtemCaseEvent.at)
            .where(
                CtemCaseEvent.case_id == case.id,
                CtemCaseEvent.kind.in_((side.EVENT_KIND, "issue_closed", "issue_reopened")),
            )
            .order_by(CtemCaseEvent.at.asc())
        )
    ).all()
    unread: set[str] = set()
    read: set[str] = set()
    unread_at: set[datetime] = set()
    latest: dict[str, tuple[str, str, datetime]] = {}
    for kind, issue, reason, at in rows:
        if kind != side.EVENT_KIND:
            latest[str(issue)] = (kind, str(reason or ""), at)
            continue
        try:
            data = json.loads(reason or "{}")
        except ValueError:
            continue
        if not isinstance(data, dict) or data.get("source") != CONTROL_MEMBER_SOURCE:
            continue
        evidence = data.get("evidence")
        if (
            isinstance(evidence, dict)
            and evidence.get("sensor_activity") == ACTIVITY_NOT_KNOWN
            and evidence.get("health_status") in source_control_reads.SILENT_STATES
        ):
            unread.add(str(issue))
            unread_at.add(at)
        else:
            read.add(str(issue))
    out: set[uuid.UUID] = set()
    for signal in signals:
        evidence = signal.evidence if isinstance(signal.evidence, dict) else {}
        if evidence.get(SILENCE_READ_AT):
            continue
        issue = f"{SIGNAL_SOURCE}:{signal.id}"
        if issue in latest:
            kind, reason, at = latest[issue]
            doubtful = kind == "issue_reopened" and reason.startswith(CONTROL_MEMBER_FAILING_AGAIN) and at in unread_at
        else:
            # Its evidence holds an activity, or the days with none, only when a later read found the device silent.
            known = evidence.get("sensor_last_event") or evidence.get("sensor_activity") != ACTIVITY_NOT_KNOWN
            doubtful = issue in unread - read and not known
        if doubtful:
            out.add(signal.id)
    return out


async def _leave_never_silent(
    db: AsyncSession, case: CtemCase, key: str, devices: list[str], answer: Any, *, now: datetime
) -> int:
    """Close the open members whose silence was never read and whose sensor is active; how many (#7531).

    Whatever the case's validation: it proves the repair of a sensor that was silent, and theirs never was. One the read
    finds silent is marked and ends as any other. One the read no longer lists ends on the inventory's own reading
    (``silence_ended``). A member a person opened the case on stays, and a case never loses its last open member here.
    """
    if not answer.threshold_days:
        return 0
    members = (
        (await db.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == case.id, CtemCaseIssue.open.is_(True))))
        .scalars()
        .all()
    )
    held = {m.external_id: m for m in members if m.source == SIGNAL_SOURCE}
    if not held:
        return 0
    signals = (
        (
            await db.execute(
                select(CtemSignal).where(CtemSignal.case_id == case.id, cast(CtemSignal.id, String).in_(list(held)))
            )
        )
        .scalars()
        .all()
    )
    doubtful = await _silence_never_read(db, case, signals)
    silent = {device.strip().lower() for device in devices}
    active = {device.strip().lower() for device in answer.left_out}
    leaving: list[tuple[CtemSignal, str]] = []
    unlisted: list[CtemSignal] = []
    for signal in signals:
        if signal.id not in doubtful or person_choice.opened_by_person(signal):
            continue
        name = str(signal.subject_ref or "").strip().lower()
        if name in silent:
            signal.evidence = {**(signal.evidence or {}), SILENCE_READ_AT: answer.tried_at or now.isoformat()}
        elif name in active:
            last = answer.details[name]["sensor_last_event"]
            leaving.append((signal, f"last sensor activity {last}, within the {answer.threshold_days}-day threshold"))
        else:
            unlisted.append(signal)
    ended = await silence_ended.ended(db, unlisted, now=now) if unlisted else {}
    leaving += [(signal, ended[signal.id].evidence) for signal in unlisted if signal.id in ended]
    if not leaving or len(leaving) >= len(members):
        return 0
    for signal, why in leaving:
        held[str(signal.id)].open = False
        reason = f"{SENSOR_MEMBER_LEFT}: it was never read as silent, {why}, {signal.subject_ref}"
        issue = f"{SIGNAL_SOURCE}:{signal.id}"
        db.add(case_events.case_event(case.id, SYSTEM_ACTOR, "issue_closed", now, issue=issue, reason=reason[:300]))
    await coverage_cases.settle_coverage_case(db, case, now=now)
    logger.info("CTEM case %s: %s member(s) never read as silent left it (#7531)", case.id, len(leaving))
    return len(leaving)


async def _reconcile_control_members(
    db: AsyncSession, case: CtemCase, key: str, answer: Any, *, now: datetime
) -> MemberMoves:
    """Close the members *answer* (a control read) shows healthy, reopen those it lists again; how many of each (#5987).

    A member is an asset signal of *case* the read measures (``member_ends.control_read_measures``, #6544): a
    coverage gap or a signal of another control that joined by scope is left to its own source or a
    person, and never counts as a member. One the read no longer lists closes its member issue with the
    read as evidence (source, time, status), and so does one whose sensor sent activity within the silence
    threshold, with the time of that activity (#6852); a closed one the read lists again reopens. A read cut at
    the source's page cap, or one that would close every open member (the control passing: the
    validation decides that), closes nothing. A closed member reopens only when this reconcile closed
    it (:func:`_closed_by_control_reconcile`): a retired asset the source still lists stays closed.
    A ``blind_spot`` issue an earlier reconcile closed reopens once, whatever the read lists (#6544).
    Each member listed gets the read's facts on its evidence. A read whose sensor activity is unknown neither
    reopens nor refreshes a member (#7531). Never raises (logged); the caller commits.
    """
    try:
        failing = {str(d).strip().lower() for d in answer.devices}
        details = dict(getattr(answer, "details", None) or {})
        unread = source_control_reads.silence_not_read(answer, key)
        signals = (
            (
                await db.execute(
                    select(CtemSignal).where(CtemSignal.case_id == case.id, CtemSignal.subject_kind == "asset")
                )
            )
            .scalars()
            .all()
        )
        issues = {
            str(m.external_id): m
            for m in (
                await db.execute(
                    select(CtemCaseIssue).where(CtemCaseIssue.case_id == case.id, CtemCaseIssue.source == SIGNAL_SOURCE)
                )
            )
            .scalars()
            .all()
        }
        held = [(s, issues[str(s.id)]) for s in signals if str(s.id) in issues]
        rows = [(s, m) for s, m in held if member_ends.control_read_measures(s, case, key)]
        gaps = [(s, m) for s, m in held if s.trigger_path == "blind_spot" and not m.open]
        recovered = [(s, m) for s, m in rows if m.open and str(s.subject_ref or "").strip().lower() not in failing]
        open_count = sum(1 for _s, m in rows if m.open)
        # #6852: the cap is on what the source lists, the devices left out of the members included.
        capped = answer.listed >= source_control_reads.MAX_DEVICES
        if capped or (recovered and len(recovered) >= open_count):
            recovered = []
        control = (
            key[len(control_signals.CONTROL_KEY_PREFIX) :]
            if key.startswith(control_signals.CONTROL_KEY_PREFIX)
            else key
        )
        read_at = getattr(answer, "tried_at", "") or now.isoformat()
        left_out = {d.strip().lower() for d in answer.left_out}
        reopened = 0
        for signal, member in recovered:
            member.open = False
            name = str(signal.subject_ref or "").strip().lower()
            read = f"{source_control_reads.SOURCE_LABEL} read at {read_at}"
            if name in left_out:
                reason = (
                    f"{SENSOR_MEMBER_LEFT}: last sensor activity {details[name]['sensor_last_event']}, within the "
                    f"{answer.threshold_days}-day silence threshold of {control}, {read}, {signal.subject_ref}"
                )
            elif control.startswith(source_control_reads.SENSOR_HEALTH_CONTROL):
                reason = (
                    f"{SENSOR_MEMBER_LEFT}: {read} no longer lists it for {control}, which alone does not show "
                    f"sensor activity, {signal.subject_ref}"
                )
            else:
                reason = f"{CONTROL_MEMBER_RECOVERED}: {read} shows {signal.subject_ref} not listed for {control}"
            db.add(
                case_events.case_event(
                    case.id,
                    SYSTEM_ACTOR,
                    "issue_closed",
                    now,
                    issue=f"{SIGNAL_SOURCE}:{signal.id}",
                    reason=reason[:300],
                )
            )
        reopenable = await _closed_by_control_reconcile(
            db,
            case,
            [
                f"{SIGNAL_SOURCE}:{s.id}"
                for s, m in rows
                if not m.open and str(s.subject_ref or "").strip().lower() in failing
            ]
            + [f"{SIGNAL_SOURCE}:{s.id}" for s, _m in gaps],
        )
        for signal, member in gaps:
            if f"{SIGNAL_SOURCE}:{signal.id}" not in reopenable:
                continue
            member.open = True
            reopened += 1
            reason = (
                f"{COVERAGE_GAP_NOT_MEASURED}: the {source_control_reads.SOURCE_LABEL} read of {control} that closed "
                f"this issue says nothing about the coverage gap of {signal.subject_ref}"
            )
            db.add(
                case_events.case_event(
                    case.id,
                    SYSTEM_ACTOR,
                    "issue_reopened",
                    now,
                    issue=f"{SIGNAL_SOURCE}:{signal.id}",
                    reason=reason[:300],
                )
            )
        for signal, member in rows:
            name = str(signal.subject_ref or "").strip().lower()
            if name not in failing or unread:
                continue
            evidence = signal.evidence if isinstance(signal.evidence, dict) else {}
            refreshed = control_device_facts(evidence, details.get(name), now=now)
            if refreshed != evidence:
                signal.evidence = refreshed
            if member.open or f"{SIGNAL_SOURCE}:{signal.id}" not in reopenable:
                continue
            member.open = True
            reopened += 1
            reason = f"{CONTROL_MEMBER_FAILING_AGAIN}: {source_control_reads.SOURCE_LABEL} read at {read_at} lists {signal.subject_ref} for {control}"
            db.add(
                case_events.case_event(
                    case.id,
                    SYSTEM_ACTOR,
                    "issue_reopened",
                    now,
                    issue=f"{SIGNAL_SOURCE}:{signal.id}",
                    reason=reason[:300],
                )
            )
        moves = MemberMoves(reopened=reopened, left=len(recovered))
        if moves.total:
            logger.info("CTEM case %s: %s on the control read of %s (#5987)", case.id, moves.words(), control)
        return moves
    except Exception:
        logger.warning("CTEM case %s: control members not reconciled (#5987)", case.id, exc_info=True)
        return MemberMoves()


#: #5584 reopen 4: the ``from_value`` of the one note a control case keeps about its source read.
SOURCE_READ_NOTE = "control source read"


def source_read_text(key: str, answer: Any) -> str:
    """The plain words a control case shows about its source read (#5584 reopen 4, pure)."""
    control = (
        key[len(control_signals.CONTROL_KEY_PREFIX) :] if key.startswith(control_signals.CONTROL_KEY_PREFIX) else key
    )
    label = source_control_reads.SOURCE_LABEL
    tried = f" Last tried {answer.tried_at}." if getattr(answer, "tried_at", "") else ""
    if answer.read:
        count = len(answer.devices)
        noun = "device" if count == 1 else "devices"
        text_ = f"{label} reports {count} {noun} failing {control}"
        if source_control_reads.silence_not_read(answer, key):
            # In the first sentence: the history row shows that one alone.
            return (
                f"{label} lists {count} {noun} for {control}, {count} not judged as the last sensor activity was not "
                f"read: {answer.telemetry_error}.{tried}"
            )
        if answer.telemetry_error:
            return f"{text_}, none left out as the last sensor activity was not read: {answer.telemetry_error}.{tried}"
        if not answer.threshold_days:
            return f"{text_}.{tried}"
        # #6852: what the source lists, what was left out and why.
        window = min(answer.threshold_days, answer.lookback_days)
        text_ += (
            f": {answer.listed} listed, {len(answer.left_out)} left out with sensor activity in the last {window} days, "
            f"{count} silent."
        )
        if window < answer.threshold_days:
            text_ += (
                f" The silence threshold is {answer.threshold_days} days, but only {window} days of activity are kept: "
                f"a device with none in that time counts as silent."
            )
        return f"{text_}{tried}"
    return f"The failing devices of {control} could not be read from {label}: {answer.error}.{tried}"


async def _note_source_read(
    db: AsyncSession,
    case: CtemCase,
    key: str,
    answer: Any,
    *,
    now: datetime,
    also: Sequence[tuple[str, Any]] = (),
) -> None:
    """Keep ONE note on *case* saying how its source was last read (#5584 reopen 4). Never raises.

    The note is written once and refreshed in place (its time and words), so the case page shows the
    source, the failing count or the reason it was not read, and when it was last tried, without one
    more history line per sweep. *also*: the other controls of the case (#7319), named when they list a device.
    """
    try:
        named = [(k, a) for k, a in also if a.read and a.listed]
        text_ = " ".join(source_read_text(k, a) for k, a in [(key, answer), *named])
        row = (
            (
                await db.execute(
                    select(CtemCaseEvent).where(
                        CtemCaseEvent.case_id == case.id,
                        CtemCaseEvent.kind == "note",
                        CtemCaseEvent.from_value == SOURCE_READ_NOTE,
                    )
                )
            )
            .scalars()
            .first()
        )
        state = "read" if answer.read else "not read"
        if row is None:
            db.add(
                case_events.case_event(
                    case.id, SYSTEM_ACTOR, "note", now, from_value=SOURCE_READ_NOTE, to_value=state, reason=text_
                )
            )
        elif row.reason != text_ or row.to_value != state:
            row.reason, row.to_value, row.at = text_, state, now
    except Exception:
        logger.warning("CTEM case %s: source read note not written (#5584)", case.id, exc_info=True)


def control_case_title(key: str, answer: Any) -> str:
    """The readable title of a control case read from its source (#5584 reopen 4, pure).

    The control's name (the source's configuration name) and its failing device count; the control id
    stands in only when the source names nothing. Never a device alias.
    """
    control = (
        key[len(control_signals.CONTROL_KEY_PREFIX) :] if key.startswith(control_signals.CONTROL_KEY_PREFIX) else key
    )
    name = " ".join(str(getattr(answer, "name", "") or "").split()) or control
    count = len(getattr(answer, "devices", None) or [])
    noun = "device" if count == 1 else "devices"
    return f"Restore the control {name} ({count} {noun} failing)"[: case_events.COLUMN_MAX]


async def _retitle_control_case(db: AsyncSession, case: CtemCase, key: str, answer: Any, *, now: datetime) -> None:
    """Retitle a configuration control case from its source read, and its open card (#5584 reopen 4). Never raises.

    Only a Defender configuration check (``scid-NNNN``) is retitled: its name and count come from the
    source. The open decision cards are rewritten on the new title (:func:`refresh_open_decisions`).
    """
    found = source_control_reads.source_control(key)
    if found is None or found[0] != "scid":
        return
    title = control_case_title(key, answer)
    old = case.title or ""
    if title == old:
        return
    try:
        case.title = title
        await decision_titles.refresh_open_decisions(db, case.id, old, title)
    except Exception:
        logger.warning("CTEM case %s: control title not refreshed (#5584)", case.id, exc_info=True)
