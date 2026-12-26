# SPDX-License-Identifier: Apache-2.0

"""The accepted-risk ledger (#6744): the one place every accepted risk is written, read and compared.

An entry says what a person accepted (flaws, a product, a finding, or any subject a signal has: a threat, a device, an
account), where (devices, an asset or asset group, or everywhere), until when, who accepted it, who owns it and in
which words. It comes from a case accepted as a risk or is entered directly, and both are read the same way.

:func:`covering` is the one question the scope gate, the hold on a case and a merge ask: do the entries in force cover
everything a signal names? Every flaw on every device: one that is not covered sends the signal on. Entries add up, so
two acceptances may cover one signal. Only what is exact is compared: this CVE, this device, this date. The ledger
never says which flaw is harmless; the agents judge that, with the entries as precedents.

An entry of a case holds while the case is accepted: :func:`entries_in_force` reads the case's state, so a reopen by
any path ends the hold at once, and :func:`settle` then writes the end on the entry. A demo case has no entry.
The callers commit.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_accepted_risk import ORIGIN_CASE, CtemAcceptedRisk
from app.services.ctem_settled_devices import Devices, devices_covered, named_devices

if TYPE_CHECKING:
    from app.services.ctem_cases import AcceptedFlaws
    from app.services.ctem_decision_devices import Decision, Member

logger = logging.getLogger(__name__)

EVERYWHERE = "everywhere"
#: An asset or an asset group, by name, as a person writes it.
PLACE = "place"
DEVICES = "devices"
#: What the case was about named no device.
NO_DEVICE = "no_device"
#: The kind of a subject a person names in words: a product, a finding.
NAMED = "named"
#: How long one session keeps the entries it read: a pass decides many signals.
KEPT_SECONDS = 30.0
_KEPT = "ctem_accepted_risks"


@dataclass(frozen=True)
class Item:
    """One row of ``covers``: these flaws and subjects, there. *issues* are the source issues that named them."""

    cves: frozenset[str] = frozenset()
    subjects: frozenset[tuple[str, str]] = frozenset()
    issues: frozenset[str] = frozenset()
    where: str = EVERYWHERE
    devices: Devices = Devices()


@dataclass(frozen=True)
class Entry:
    """An entry in force, detached from its row."""

    id: uuid.UUID
    origin: str
    case_id: uuid.UUID | None
    title: str
    keys: frozenset[str]
    items: tuple[Item, ...]
    facts: Mapping[str, Any] | None
    owner_user_id: uuid.UUID | None
    owner_group_id: uuid.UUID | None
    owner_name: str
    expires_at: datetime | None


@dataclass(frozen=True)
class Acceptance:
    """Who accepted a risk, when and how (``VIA_*``), and whose words its reason is (``REASON_*``); ``None``: unknown."""

    by: uuid.UUID | None = None
    at: datetime | None = None
    via: str | None = None
    item: uuid.UUID | None = None
    reason_source: str | None = None


@dataclass(frozen=True)
class Reading:
    """The entries that cover a signal, none when it goes on.

    *compared*: on its devices, not on its subject. *new_device*: only a device sends it on. *unread*: the inventory
    could not be read, so nothing is decided.
    """

    held: tuple[Entry, ...] = ()
    compared: bool = False
    new_device: bool = False
    unread: bool = False


class _InventoryUnreadError(Exception):
    """The devices could not be compared."""


def _fold(value: Any) -> str:
    return " ".join(str(value or "").split()).casefold()


def item_of(raw: Any) -> Item:
    """The :class:`Item` a stored row of ``covers`` is (pure)."""
    row: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
    names = [str(n) for n in row.get("names") or []]
    return Item(
        cves=frozenset(str(c).upper() for c in row.get("cves") or []),
        subjects=frozenset((str(s[0]), str(s[1])) for s in row.get("subjects") or [] if len(s) == 2),
        issues=frozenset(str(i) for i in row.get("issues") or []),
        where=str(row.get("where") or DEVICES),
        devices=Devices(
            tuple(names), tuple(row.get("addresses") or ()), tuple(row.get("ids") or ()), one=row.get("one") is True
        ),
    )


def stored_item(item: Item) -> dict[str, Any]:
    """*item* as a row of ``covers`` holds it: where it applies is always written, an empty list never (pure)."""
    values: dict[str, Any] = {
        "cves": sorted(item.cves),
        "subjects": sorted(list(s) for s in item.subjects),
        "issues": sorted(item.issues),
        "names": list(item.devices.names),
        "addresses": list(item.devices.addresses),
        "ids": list(item.devices.ids),
    }
    kept = {name: value for name, value in values.items() if value}
    return {**kept, **({"one": True} if item.devices.one else {}), "where": item.where}


def entry_of(row: CtemAcceptedRisk) -> Entry:
    return Entry(
        id=row.id,
        origin=row.origin,
        case_id=row.case_id,
        title=row.title,
        keys=frozenset(row.keys or []),
        items=tuple(item_of(raw) for raw in row.covers or []),
        facts=row.facts,
        owner_user_id=row.owner_user_id,
        owner_group_id=row.owner_group_id,
        owner_name=row.owner_name,
        expires_at=row.expires_at,
    )


# ── reading ─────────────────────────────────────────────────────────────


async def entries_in_force(
    db: AsyncSession, organization_id: uuid.UUID, vertical: str, *, now: datetime
) -> tuple[Entry, ...]:
    """The entries that hold at *now*, oldest first; one session reads them again after :data:`KEPT_SECONDS`."""
    from app.models.ctem_case import CtemCase

    kept: dict[Any, Any] = db.info.setdefault(_KEPT, {})
    key = (organization_id, vertical)
    read_at, entries = kept.get(key, (0.0, ()))
    if not read_at or time.monotonic() - read_at > KEPT_SECONDS:
        risk = CtemAcceptedRisk
        rows = await db.execute(
            select(risk)
            .outerjoin(CtemCase, CtemCase.id == risk.case_id)
            .where(
                risk.organization_id == organization_id,
                risk.vertical == vertical,
                risk.ended_at.is_(None),
                or_(risk.case_id.is_(None), CtemCase.state == "accepted_risk"),
            )
            .order_by(risk.created_at, risk.id)
        )
        entries = tuple(entry_of(row) for row in rows.scalars())
        kept[key] = (time.monotonic(), entries)
    return tuple(entry for entry in entries if entry.expires_at is None or entry.expires_at > now)


def _forget(db: AsyncSession) -> None:
    db.info.pop(_KEPT, None)


def weighs(entry: Entry, signal: Any) -> bool:
    """Whether *signal* brings nothing *entry* was accepted without knowing (pure)."""
    from app.services.ctem_settled_relevance import new_relevance_fact

    if entry.facts is None:
        return True
    why = new_relevance_fact(signal, dict(entry.facts))
    if why:
        logger.info("CTEM #6744: signal %s is not held by accepted risk %s (%s)", signal.id, entry.id, why)
    return not why


def reach_of(resolution: Any) -> tuple[frozenset[str], ...]:
    """The places a gate resolution reached, one set of names per asset or group (pure)."""
    places = [{_fold(a.name), _fold(a.group)} - {""} for a in resolution.assets]
    places += [{_fold(name)} for name in (*resolution.groups, *resolution.unmatched_assets)]
    return tuple(frozenset(p) for p in places if p)


def _record(signal: Any) -> Mapping[str, Any]:
    decision = getattr(signal, "decision", None)
    record = decision.get("reconcile") if isinstance(decision, dict) else None
    return record if isinstance(record, dict) else {}


async def covering(
    db: AsyncSession,
    signal: Any,
    *,
    vertical: str,
    now: datetime,
    reach: tuple[frozenset[str], ...] | None = None,
) -> Reading:
    """Which entries in force cover everything *signal* names; writes nothing.

    *signal* is read with its gate decision. *reach* (:func:`reach_of`) is what the gate resolved, with the asset
    groups; without it the names its decision holds are used.
    """
    from app.services import ctem_case_loop as loop
    from app.services.ctem_decided_hold import subject_of
    from app.services.ctem_decision_devices import compares_devices

    entries = await entries_in_force(db, signal.organization_id, vertical, now=now)
    if not entries:
        return Reading()
    fix = loop.fix_of(signal)
    fix_keys = {fix.key, loop.canonical_key(fix.key), *(fix.aliases or ())} - {""}
    subject = subject_of(signal.subject_kind, signal.subject_ref)
    record = _record(signal)
    if reach is None:
        named = [*(record.get(k) or [] for k in ("assets", "asset_groups", "unmatched_assets"))]
        reach = tuple(frozenset({_fold(name)}) for names in named for name in names)
    entries = tuple(entry for entry in entries if weighs(entry, signal))
    rows = [(entry, item) for entry in entries for item in entry.items]
    comparing = _Comparison(
        db, signal, named_devices(signal.subject_kind, signal.subject_ref, signal.evidence, signal.decision), reach
    )

    def naming(name: Any) -> list[tuple[Entry, Item]]:
        wanted = (NAMED, _fold(name))
        return [(e, i) for e, i in rows if wanted in {(kind, _fold(ref)) for kind, ref in i.subjects}]

    # What an entry names in words covers every flaw of it: the subject itself, or each product the signal is about.
    asked = [[naming(signal.subject_ref)], [naming(p) for p in record.get("products") or []]]
    cves = loop.signal_cves(signal)
    fixes = {fix.key} | ({named_fix.key} if (named_fix := loop.device_fix_of(signal)) else set())
    fixes = {key for key in fixes if key.startswith(loop.FIX_KEY_PREFIX)}
    if not compares_devices(signal, fix.key):
        # A threat, a blind spot: the subject is what the person decided on, for this fix.
        about = [(e, i) for e, i in rows if subject[1] and subject in i.subjects and fix_keys & e.keys]
        if about:
            return Reading(held=(about[0][0],))
    elif cves:
        asked.append([[(e, i) for e, i in rows if cve in i.cves] for cve in cves])
    else:
        asked.append([[(e, i) for e, i in rows if subject in i.subjects or fixes & e.keys]])
    try:
        for groups in asked:
            if not groups or not all(groups):
                continue
            held: dict[uuid.UUID, Entry] = {}
            for group in groups:
                by = await comparing.holding(group)
                if not by:
                    break
                held.update({entry.id: entry for entry in by})
            else:
                return Reading(held=tuple(held.values()), compared=comparing.compared)
    except _InventoryUnreadError:
        return Reading(held=(rows[0][0],), compared=True, unread=True)
    return Reading(new_device=any(groups and all(groups) for groups in asked))


class _Comparison:
    """Where a signal is, compared with where groups of items apply, each group once."""

    def __init__(self, db: AsyncSession, signal: Any, devices: Devices, reach: tuple[frozenset[str], ...]) -> None:
        self._db, self._signal, self._devices, self._reach = db, signal, devices, reach
        self._done: dict[tuple[int, ...], tuple[Entry, ...]] = {}
        self.compared = False

    async def holding(self, group: Sequence[tuple[Entry, Item]]) -> tuple[Entry, ...]:
        """The entries of *group* that together cover every device of the signal, none when one is left."""
        key = tuple(id(item) for _, item in group)
        if key not in self._done:
            self._done[key] = await self._read(group)
        return self._done[key]

    async def _read(self, group: Sequence[tuple[Entry, Item]]) -> tuple[Entry, ...]:
        for entry, item in group:
            if item.where == EVERYWHERE:
                return (entry,)
        places = [(entry, {_fold(n) for n in item.devices.names}) for entry, item in group if item.where == PLACE]
        every = {name for _, names in places for name in names}
        if places and self._reach and all(where & every for where in self._reach):
            return tuple(entry for entry, names in places if any(where & names for where in self._reach))
        if not self._devices.names:
            return tuple(entry for entry, item in group if item.where == NO_DEVICE)[:1]
        there = [(entry, item.devices) for entry, item in group if item.where in (DEVICES, PLACE)]
        if not there:
            return ()
        self.compared = True
        covered = await devices_covered(
            self._db, self._signal.organization_id, self._devices, [[devices] for _, devices in there]
        )
        if covered is None:
            raise _InventoryUnreadError
        if not all(covered.values()):
            return ()
        return tuple(there[index][0] for index in dict.fromkeys(i for by in covered.values() for i in by))


def covers_issue(entry: Entry, issue: Any) -> bool:
    """Whether *entry*, of no case here, covers a source issue wherever it lists it (pure)."""
    cve = str(issue.cve or "").strip().upper()
    assets = {_fold(a) for a in issue.assets}
    for item in entry.items:
        if not cve or cve not in item.cves:
            continue
        if item.where == EVERYWHERE or (assets and assets <= {_fold(n) for n in item.devices.names}):
            return True
    return False


def flaws_of(entry: Entry) -> AcceptedFlaws:
    """What *entry* covers for a source recompute: its CVEs, and the issues it was accepted on (pure)."""
    from app.services import ctem_cases as rules

    cves = frozenset(cve for item in entry.items for cve in item.cves)
    return rules.AcceptedFlaws(cves, frozenset(issue for item in entry.items for issue in item.issues))


def members_for(entry: Entry, cves: set[str], subject: tuple[str, str]) -> list[Member]:
    """The devices *entry* covers for all of *cves*, or for *subject* when there is none, as members (pure)."""
    from app.services.ctem_decision_devices import Member

    return [
        Member(subject, item.cves, item.devices, dict(entry.facts or {}))
        for item in entry.items
        if item.where in (DEVICES, PLACE, NO_DEVICE) and (cves <= item.cves if cves else subject in item.subjects)
    ]


async def decisions_on(db: AsyncSession, signal: Any, *, vertical: str, now: datetime) -> list[Decision]:
    """The entries that cover the flaw of *signal* somewhere, beside a close by decision whose devices add up (#6703)."""
    from types import SimpleNamespace

    from app.services import ctem_case_loop as loop
    from app.services.ctem_decided_hold import subject_of
    from app.services.ctem_decision_devices import Decision

    cves, subject = set(loop.signal_cves(signal)), subject_of(signal.subject_kind, signal.subject_ref)
    out: list[Decision] = []
    for entry in await entries_in_force(db, signal.organization_id, vertical, now=now):
        members = members_for(entry, cves, subject)
        if members and weighs(entry, signal):
            stands_for = SimpleNamespace(id=entry.case_id, keys=[])
            out.append(Decision(stands_for, {"members": members, "facts": entry.facts or {}}, accepted=True))
    return out


async def accepted_names(db: AsyncSession, case: Any, names: Iterable[str], *, now: datetime) -> list[str]:
    """The *names* an open case lists that are devices already accepted for every flaw of it (#5935, #6703).

    An entry that did not weigh a fact the signals of *case* bring covers none of them. The inventory folds the names;
    when it cannot be read they are compared as written.
    """
    from app.models.ctem_signal import CtemSignal
    from app.services import ctem_case_loop as loop

    cves = {cve for key in case.keys or [] if isinstance(key, str) and (cve := loop.cve_of_key(key))}
    if not cves:
        return []
    entries = [e for e in await entries_in_force(db, case.organization_id, case.vertical, now=now) if e.items]
    # On its own case an acceptance says which devices are accepted only when it names each of them.
    entries = [e for e in entries if e.case_id != case.id or e.facts is None]
    if not entries:
        return []
    signals = list((await db.execute(select(CtemSignal).where(CtemSignal.case_id == case.id))).scalars())
    entries = [e for e in entries if all(weighs(e, signal) for signal in signals)]
    listed = {fold: name for name in names if (fold := loop._fold(name))}
    left = set(listed)
    for cve in cves:
        held = [i.devices for e in entries for i in e.items if cve in i.cves and i.where in (DEVICES, PLACE)]
        if any(cve in i.cves and i.where == EVERYWHERE for e in entries for i in e.items):
            continue
        found = await devices_covered(db, case.organization_id, Devices(tuple(listed)), [held])
        written = {_fold(name) for devices in held for name in devices.names}
        left &= written if found is None else {fold for fold, by in found.items() if by}
    return [name for fold, name in listed.items() if fold in left]


async def owner_name(db: AsyncSession, entry: Any) -> str:
    """The name of the person or team that owns *entry* (or a case), else the one written on it."""
    from app.models.group import Group
    from app.models.user import User

    for column, model, key in (
        (User.full_name, User, entry.owner_user_id),
        (Group.name, Group, entry.owner_group_id),
    ):
        if key is not None:
            name = (await db.execute(select(column).where(model.id == key))).scalar()
            if name:
                return str(name)
    return str(getattr(entry, "owner_name", "") or "")


# ── writing ─────────────────────────────────────────────────────────────

_TRACKED = ("title", "reason", "reason_source", "expires_at", "owner_user_id", "owner_group_id", "owner_name", "covers")


def _plain(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value) if isinstance(value, uuid.UUID) else value


def _log(row: CtemAcceptedRisk, change: str, *, actor: str, at: datetime, reason: str = "", **more: Any) -> None:
    line = {"at": at.isoformat(), "actor": actor, "change": change, **({"reason": reason} if reason else {}), **more}
    row.history = [*(row.history or []), line]


def amend(db: AsyncSession, row: CtemAcceptedRisk, *, actor: str, at: datetime, reason: str = "", **values: Any) -> bool:
    """Set the fields *values* of *row* and record what they were; whether anything changed."""
    changed = {name: value for name, value in values.items() if name in _TRACKED and getattr(row, name) != value}
    if not changed:
        return False
    before = {name: _plain(getattr(row, name)) for name in changed}
    for name, value in changed.items():
        setattr(row, name, value)
    if "covers" in changed:
        row.recheck_at = at
    elif "expires_at" in changed:
        row.recheck_at = row.expires_at
    after = {name: _plain(value) for name, value in changed.items()}
    _log(row, "edited", actor=actor, at=at, reason=reason, before=before, after=after)
    _forget(db)
    return True


def end(db: AsyncSession, row: CtemAcceptedRisk, *, actor: str, at: datetime, reason: str) -> None:
    """End *row* now: the signals it held go back to the scope gate (``ctem_settled_recheck``)."""
    row.ended_at = row.recheck_at = at
    _log(row, "ended", actor=actor, at=at, reason=reason)
    _forget(db)


async def entry_of_case(db: AsyncSession, case_id: uuid.UUID) -> CtemAcceptedRisk | None:
    """The entry of a case that was not ended, whatever its date."""
    risk = CtemAcceptedRisk
    query = select(risk).where(risk.case_id == case_id, risk.ended_at.is_(None)).limit(1)
    return (await db.execute(query)).scalars().first()


def group_items(members: Iterable[tuple[Member, str]]) -> list[Item]:
    """The ``(member, source issue)`` pairs of a case as items, one per group of devices (pure)."""
    by_devices: dict[Devices, list[tuple[Member, str]]] = {}
    for member, issue in members:
        by_devices.setdefault(member.devices, []).append((member, issue))
    return [
        Item(
            cves=frozenset(cve for m, _ in held for cve in m.cves),
            subjects=frozenset(m.about for m, _ in held if m.about[1]),
            issues=frozenset(issue for _, issue in held if issue),
            where=DEVICES if devices.names else NO_DEVICE,
            devices=devices,
        )
        for devices, held in by_devices.items()
    ]


def case_items(keys: Iterable[str], members: Iterable[tuple[Member, str]], cves: Iterable[str]) -> list[Item]:
    """What a case accepted on *keys* covers: its signals, the devices its keys name, and *cves* it names besides.

    A CVE no signal carries (recorded on the case, or named by a key alone) is on every device of the case (pure).
    """
    from app.services import ctem_case_loop as loop

    keys = [k for k in keys if isinstance(k, str)]
    items = group_items(members)
    every = {cve.upper() for cve in cves} | {cve for k in keys if (cve := loop.cve_of_key(k))}
    every |= {cve for item in items for cve in item.cves}
    named = [k[len(loop.DEVICE_KEY_PREFIX) :] for k in keys if k.startswith(loop.DEVICE_KEY_PREFIX)]
    if every or not items:
        items += [
            Item(cves=frozenset(every), subjects=frozenset({("asset", d)}), where=DEVICES, devices=Devices((d,)))
            for d in named
        ]
    alone = every - {cve for item in items for cve in item.cves}
    if alone:
        names = tuple(dict.fromkeys(name for item in items for name in item.devices.names))
        items.append(Item(cves=frozenset(alone), where=DEVICES if names else NO_DEVICE, devices=Devices(names)))
    return items


def known_facts(members: Iterable[Member]) -> dict[str, Any]:
    """The highest scores and the flags *members* carried (pure)."""
    known: dict[str, Any] = {"kev": False, "pir": False, "cvss": None, "epss": None}
    for member in members:
        for flag in ("kev", "pir"):
            known[flag] = known[flag] or bool(member.facts.get(flag))
        for name in ("cvss", "epss"):
            value = member.facts.get(name)
            if value is not None and (known[name] is None or value > known[name]):
                known[name] = value
    return known


def source_issue_of(signal: Any) -> str:
    """The member id of the source issue *signal* records, ``""`` when it records none (pure)."""
    evidence = getattr(signal, "evidence", None)
    return str(evidence.get("source_issue") or "") if isinstance(evidence, dict) else ""


async def write_for_case(
    db: AsyncSession,
    case: Any,
    *,
    actor: str,
    at: datetime,
    members: Sequence[tuple[Member, str]],
    issues: Iterable[str],
    cves: Iterable[str],
    keys: Iterable[str],
    fix_keys: Iterable[str] = (),
    accepted: Acceptance,
) -> CtemAcceptedRisk:
    """Write the entry of *case*, accepted as a risk: what it held when it was accepted (:func:`accept_case`).

    A case kept on its device (``patch:asset/...``) is accepted until its date whatever a later signal brings (#5935).
    """
    from app.services import ctem_case_loop as loop
    from app.services import ctem_cases as rules

    keys = [k for k in keys if isinstance(k, str)]
    items = case_items(keys, members, cves)
    named = {issue for item in items for issue in item.issues}
    if left := sorted(set(issues) - named):
        items.append(Item(issues=frozenset(left), where=NO_DEVICE))
    of_device = any(k.startswith(loop.DEVICE_KEY_PREFIX) for k in keys)
    row = CtemAcceptedRisk(
        organization_id=case.organization_id,
        vertical=case.vertical,
        origin=ORIGIN_CASE,
        case_id=case.id,
        title=str(case.title or "")[:300],
        keys=list(dict.fromkeys([*keys, *(loop.canonical_key(k) for k in keys), *sorted(fix_keys)])),
        covers=[stored_item(item) for item in items],
        facts=None if of_device else known_facts(m for m, _ in members),
        owner_user_id=case.owner_user_id,
        owner_group_id=case.owner_group_id,
        reason=str(case.accepted_reason or "")[:2000],
        accepted_by_user_id=accepted.by,
        accepted_at=accepted.at,
        accepted_via=accepted.via,
        decision_item_id=accepted.item,
        reason_source=accepted.reason_source,
        expires_at=rules.as_utc(case.accepted_until),
        recheck_at=rules.as_utc(case.accepted_until),
        history=[],
        created_at=at,
        updated_at=at,
    )
    _log(row, "created", actor=actor, at=at, reason=row.reason, after={"case_id": str(case.id)})
    db.add(row)
    _forget(db)
    await db.flush()
    return row


async def accept_case(db: AsyncSession, case: Any, *, actor: str, at: datetime, accepted: Acceptance) -> None:
    """The entry of *case*, just accepted as a risk by a person, with the flaws and devices it holds now.

    An entry still open on it, from an acceptance that ended without this module, is ended first.
    """
    from app.models.ctem_case import CtemCaseEvent, CtemCaseIssue
    from app.models.ctem_signal import CtemSignal
    from app.services import ctem_case_loop as loop
    from app.services.ctem_decision_devices import member_of

    if getattr(case, "demo", False):
        return
    earlier = await entry_of_case(db, case.id)
    if earlier is not None:
        end(db, earlier, actor=actor, at=at, reason="the case was accepted again")
        await db.flush()
    signals = list((await db.execute(select(CtemSignal).where(CtemSignal.case_id == case.id))).scalars())
    held = await db.execute(
        select(CtemCaseIssue.source, CtemCaseIssue.external_id).where(CtemCaseIssue.case_id == case.id)
    )
    recorded = await db.execute(
        select(CtemCaseEvent).where(CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind == loop.CVE_RECORD_KIND)
    )
    await write_for_case(
        db,
        case,
        actor=actor,
        at=at,
        members=[(member_of(s), source_issue_of(s)) for s in signals],
        issues=[f"{source}:{ref}" for source, ref in held.all() if source != loop.SIGNAL_SOURCE],
        cves=loop.recorded_cves(list(recorded.scalars()))["cve_ids"],
        keys=case.keys or [],
        fix_keys={fix.key for s in signals if (fix := loop.device_fix_of(s))},
        accepted=accepted,
    )


async def follow_case(db: AsyncSession, case: Any, *, actor: str, at: datetime) -> None:
    """Give the entry of an accepted *case* the reason, end date and owner the case has now, when they changed."""
    from app.services import ctem_cases as rules

    if getattr(case, "demo", False):
        return
    row = await entry_of_case(db, case.id)
    if row is not None:
        amend(
            db,
            row,
            actor=actor,
            at=at,
            reason=str(case.accepted_reason or "")[:2000],
            expires_at=rules.as_utc(case.accepted_until),
            owner_user_id=case.owner_user_id,
            owner_group_id=case.owner_group_id,
        )


async def end_for_case(db: AsyncSession, case: Any, *, actor: str, at: datetime, reason: str) -> None:
    """End the entry of a *case* that is no longer accepted."""
    if (row := await entry_of_case(db, case.id)) is not None:
        end(db, row, actor=actor, at=at, reason=reason)


async def settle(db: AsyncSession, *, now: datetime) -> int:
    """Write the end of the entries whose case left the accepted state by a path that does not; how many."""
    from app.models.ctem_case import CtemCase

    risk = CtemAcceptedRisk
    rows = await db.execute(
        select(risk)
        .join(CtemCase, CtemCase.id == risk.case_id)
        .where(risk.ended_at.is_(None), CtemCase.state != "accepted_risk")
    )
    ended = 0
    for row in rows.scalars():
        end(db, row, actor="system", at=now, reason="the case is no longer accepted as a risk")
        ended += 1
    return ended


async def rekey_issues(db: AsyncSession, case_id: uuid.UUID, moved: Mapping[str, str]) -> None:
    """Follow the source issues of a case onto their new ids in its entry; no change a person made."""
    row = await entry_of_case(db, case_id)
    if row is None or not any(moved.get(i) for raw in row.covers or [] for i in raw.get("issues") or []):
        return
    row.covers = [
        {**raw, "issues": [moved.get(i) or i for i in raw["issues"]]} if raw.get("issues") else raw
        for raw in row.covers
    ]
    _forget(db)
