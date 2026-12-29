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
import re
import time
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_accepted_risk import ORIGIN_CASE, ORIGIN_DIRECT, CtemAcceptedRisk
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
_CVE = re.compile(r"CVE-\d{4}-\d{4,}", re.IGNORECASE)
#: What a score the entry never recorded is compared as: nothing is above it.
_UNKNOWN: dict[str, Any] = {"cvss": float("inf"), "epss": float("inf")}
#: The same for a flag nobody read: only proof goes on.
_UNREAD: dict[str, Any] = {"kev": True, "pir": True}


@dataclass(frozen=True)
class Item:
    """One row of ``covers``: these flaws and subjects, there. *issues* are the source issues that named them."""

    cves: frozenset[str] = frozenset()
    subjects: frozenset[tuple[str, str]] = frozenset()
    issues: frozenset[str] = frozenset()
    where: str = EVERYWHERE
    devices: Devices = field(default_factory=Devices)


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
    #: The person said it has no end date.
    no_end_date: bool = False
    #: What the decision card said accepting covers (:func:`offer_of`); ``None``: everything the case holds.
    offer: Mapping[str, Any] | None = None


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


def fold(value: Any) -> str:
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


def unfilled() -> Any:
    """The condition of an accepted case with no entry yet: one accepted before the ledger (``ctem_accepted_risk_fill``)."""
    from app.models.ctem_case import CtemCase

    risk = CtemAcceptedRisk
    known = select(risk.id).where(risk.case_id == CtemCase.id, risk.ended_at.is_(None)).exists()
    return and_(CtemCase.state == "accepted_risk", CtemCase.demo.is_(False), ~known)


async def fill_owed(db: AsyncSession, organization_id: uuid.UUID, vertical: str) -> bool:
    """Whether an acceptance of this organization is not in the ledger yet, or its entry is to be repaired (#6885):
    nothing is opened until it is."""
    from app.models.ctem_case import CtemCase

    scope = (CtemCase.organization_id == organization_id, CtemCase.vertical == vertical)
    for query in (
        select(CtemCase.id).where(*scope, unfilled()),
        select(CtemCase.id).join(CtemAcceptedRisk, CtemAcceptedRisk.case_id == CtemCase.id).where(*scope, unrepaired()),
    ):
        if (await db.execute(query.limit(1))).first() is not None:
            return True
    return False


def unrepaired() -> Any:
    """The condition of an entry of an accepted case written before #6885: it does not say who gave its figures."""
    from app.models.ctem_case import CtemCase
    from app.services.ctem_accepted_risk_facts import SOURCES

    risk = CtemAcceptedRisk
    unread = or_(risk.facts.is_(None), ~risk.facts.has_key(SOURCES))
    return and_(risk.origin == ORIGIN_CASE, risk.ended_at.is_(None), CtemCase.state == "accepted_risk", unread)


def weighs(entry: Entry, signal: Any) -> bool:
    """Whether *signal* brings nothing *entry* was accepted without knowing (pure).

    The same rule for every entry, everywhere included (#5971): proof of exploitation, known exploited, a PIR match or
    a score rise goes on. A figure the entry never recorded, absent or ``None``, is no news: :func:`complete_facts`
    records it (#6885).
    """
    from app.services.ctem_settled_relevance import new_relevance_fact

    known = {name: value for name, value in (entry.facts or {}).items() if value is not None}
    why = new_relevance_fact(signal, {**_UNREAD, **_UNKNOWN, **known})
    if why:
        logger.info("CTEM #6744: signal %s is not held by accepted risk %s (%s)", signal.id, entry.id, why)
    return not why


def reach_of(resolution: Any) -> tuple[frozenset[str], ...]:
    """The places a gate resolution reached, one set of names per asset or group (pure)."""
    places = [{fold(a.name), fold(a.group)} - {""} for a in resolution.assets]
    places += [{fold(name)} for name in (*resolution.groups, *resolution.unmatched_assets)]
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
    entries: Sequence[Entry] | None = None,
) -> Reading:
    """Which entries in force cover everything *signal* names; writes nothing.

    *signal* is read with its gate decision. *reach* (:func:`reach_of`) is what the gate resolved, with the asset
    groups; without it the names its decision holds are used. *entries*: ask these instead of those in force, to
    tell what a change would do.
    """
    from app.services import ctem_case_loop as loop
    from app.services.ctem_decided_hold import subject_of
    from app.services.ctem_decision_devices import compares_devices

    if entries is None:
        entries = await entries_in_force(db, signal.organization_id, vertical, now=now)
    if not entries:
        return Reading()
    fix = loop.fix_of(signal)
    fix_keys = {fix.key, loop.canonical_key(fix.key), *(fix.aliases or ())} - {""}
    subject = subject_of(signal.subject_kind, signal.subject_ref)
    record = _record(signal)
    if reach is None:
        named = [*(record.get(k) or [] for k in ("assets", "asset_groups", "unmatched_assets"))]
        reach = tuple(frozenset({fold(name)}) for names in named for name in names)
    entries = tuple(entry for entry in entries if weighs(entry, signal))
    rows = [(entry, item) for entry in entries for item in entry.items]
    comparing = _Comparison(
        db, signal, named_devices(signal.subject_kind, signal.subject_ref, signal.evidence, signal.decision), reach
    )

    def naming(name: Any) -> list[tuple[Entry, Item]]:
        wanted = (NAMED, fold(name))
        return [(e, i) for e, i in rows if wanted in {(kind, fold(ref)) for kind, ref in i.subjects}]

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
        places = [(entry, {fold(n) for n in item.devices.names}) for entry, item in group if item.where == PLACE]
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


def flaws_of(entry: Entry) -> AcceptedFlaws:
    """What *entry* covers for a source recompute: its CVEs, and the issues it was accepted on (pure)."""
    from app.services import ctem_cases as rules

    places: dict[str, frozenset[str] | None] = {}
    for item in entry.items:
        for cve in item.cves:
            held = places.get(cve, frozenset())
            if item.where == EVERYWHERE or held is None:
                places[cve] = None
            else:
                places[cve] = held | {fold(name) for name in item.devices.names}
    return rules.AcceptedFlaws(places, frozenset(issue for item in entry.items for issue in item.issues))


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
            stands_for = SimpleNamespace(id=entry.case_id, keys=sorted(entry.keys))
            out.append(Decision(stands_for, {"members": members, "facts": entry.facts or {}}, accepted=True))
    return out


async def accepted_names(
    db: AsyncSession, case: Any, names: Iterable[str], *, now: datetime, assets: Mapping[str, str] | None = None
) -> list[str]:
    """The *names* an open case lists that are devices already accepted for every flaw of it (#5935, #6703).

    An entry that did not weigh a fact the signals of *case* bring covers none of them. The inventory folds the names;
    when it cannot be read they are compared as written. *assets* are the names the case already settled on one asset: the
    name it gives a device of a shared name, or a renamed one, is not the inventory's (#6688).
    """
    from app.models.ctem_signal import CtemSignal
    from app.services import ctem_case_loop as loop
    from app.services.ctem.core import folded_text

    cves = {cve for key in case.keys or [] if isinstance(key, str) and (cve := loop.cve_of_key(key))}
    if not cves:
        return []
    entries = [e for e in await entries_in_force(db, case.organization_id, case.vertical, now=now) if e.items]
    # On its own case an acceptance says which devices are accepted only when it names each of them.
    entries = [e for e in entries if e.case_id != case.id or any(k.startswith(loop.DEVICE_KEY_PREFIX) for k in e.keys)]
    if not entries:
        return []
    signals = list((await db.execute(select(CtemSignal).where(CtemSignal.case_id == case.id))).scalars())
    entries = [e for e in entries if all(weighs(e, signal) for signal in signals)]
    listed = {folded: name for name in names if (folded := folded_text.fold(name))}
    pinned = {folded: asset_id for name, asset_id in (assets or {}).items() if (folded := folded_text.fold(name))}
    left = set(listed)
    for cve in cves:
        held = [i.devices for e in entries for i in e.items if cve in i.cves and i.where in (DEVICES, PLACE)]
        if any(cve in i.cves and i.where == EVERYWHERE for e in entries for i in e.items):
            continue
        found = await devices_covered(db, case.organization_id, Devices(tuple(listed)), [held], pinned=pinned)
        written = {fold(name) for devices in held for name in devices.names}
        left &= written if found is None else {folded for folded, by in found.items() if by}
    return [name for folded, name in listed.items() if folded in left]


async def cves_everywhere(db: AsyncSession, organization_id: uuid.UUID, vertical: str, *, now: datetime) -> list[str]:
    """The CVEs the entries in force cover everywhere: what the prioritization funnel leaves out."""
    entries = await entries_in_force(db, organization_id, vertical, now=now)
    return sorted({cve for e in entries for item in e.items if item.where == EVERYWHERE for cve in item.cves})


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

_TRACKED = (
    "title",
    "reason",
    "reason_source",
    "expires_at",
    "owner_user_id",
    "owner_group_id",
    "owner_name",
    "covers",
    "to_confirm",
    "facts",
)


def _plain(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value) if isinstance(value, uuid.UUID) else value


def _log(row: CtemAcceptedRisk, change: str, *, actor: str, at: datetime, reason: str = "", **more: Any) -> None:
    line = {"at": at.isoformat(), "actor": actor, "change": change, **({"reason": reason} if reason else {}), **more}
    row.history = [*(row.history or []), line]


def amend(
    db: AsyncSession,
    row: CtemAcceptedRisk,
    *,
    actor: str,
    at: datetime,
    why: str = "",
    trace: Mapping[str, Any] | None = None,
    **values: Any,
) -> bool:
    """Set the fields *values* of *row* and record what they were and *why*; whether anything changed.

    *trace* is written on the history line as is: the decision a change applies, the agent that applied it.
    """
    changed = {name: value for name, value in values.items() if name in _TRACKED and getattr(row, name) != value}
    if not changed:
        return False
    before = {name: _plain(getattr(row, name)) for name in changed}
    for name, value in changed.items():
        setattr(row, name, value)
    if "covers" in changed:
        row.recheck_at = at
    elif "expires_at" in changed and (row.recheck_at is None or row.recheck_at > at):
        # A re-read already due stays due; the end date follows it (``ctem_settled_recheck.accepted_due``).
        row.recheck_at = row.expires_at
    after = {name: _plain(value) for name, value in changed.items()}
    _log(row, "edited", actor=actor, at=at, reason=why, before=before, after=after, **(trace or {}))
    _forget(db)
    return True


def end(
    db: AsyncSession,
    row: CtemAcceptedRisk,
    *,
    actor: str,
    at: datetime,
    reason: str,
    trace: Mapping[str, Any] | None = None,
) -> None:
    """End *row* now: the signals it held go back to the scope gate (``ctem_settled_recheck``)."""
    row.ended_at = row.recheck_at = at
    _log(row, "ended", actor=actor, at=at, reason=reason, **(trace or {}))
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


def all_items(
    keys: Iterable[str], members: Iterable[tuple[Member, str]], cves: Iterable[str], issues: Iterable[str]
) -> list[Item]:
    """:func:`case_items`, and the source *issues* no signal names (pure)."""
    items = case_items(keys, members, cves)
    named = {issue for item in items for issue in item.issues}
    if left := sorted(set(issues) - named):
        items.append(Item(issues=frozenset(left), where=NO_DEVICE))
    return items


def known_facts(members: Iterable[Member]) -> dict[str, Any]:
    """The highest scores, by source too, and the flags *members* carried; no flag without a member (pure)."""
    from app.services.ctem_accepted_risk_facts import Said, baseline

    return baseline([Said(m.facts, m.facts) for m in members])[0]


def person_id(value: Any) -> uuid.UUID | None:
    """The user id *value* is, ``None`` for the system or an unreadable one (pure)."""
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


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
    facts: dict[str, Any] | None = None,
    items: Sequence[Item] | None = None,
) -> CtemAcceptedRisk:
    """Write the entry of *case*, accepted as a risk: what it held when it was accepted (:func:`accept_case`).

    *facts*: what was known then, when it is not what the *members* carry. *items*: what is accepted, when it is not
    all of it.
    """
    from app.services import ctem_case_loop as loop
    from app.services import ctem_cases as rules

    keys = [k for k in keys if isinstance(k, str)]
    if items is None:
        items = all_items(keys, members, cves, issues)
    row = CtemAcceptedRisk(
        organization_id=case.organization_id,
        vertical=case.vertical,
        origin=ORIGIN_CASE,
        case_id=case.id,
        title=str(case.title or "")[:300],
        keys=list(dict.fromkeys([*keys, *(loop.canonical_key(k) for k in keys), *sorted(fix_keys)])),
        covers=[stored_item(item) for item in items],
        facts=facts if facts is not None else known_facts(m for m, _ in members),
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


@dataclass(frozen=True)
class Held:
    """What a case holds: its signals, each with its member and source issue, and what an entry of all of it covers.

    *by_subject* are the signals decided on their subject alone (a threat, a silent device), whatever device they name.
    *closed* are those whose source closed them.
    """

    signals: tuple[tuple[Any, Member, str], ...]
    issues: tuple[str, ...]
    cves: tuple[str, ...]
    keys: tuple[str, ...]
    fix_keys: frozenset[str]
    items: tuple[Item, ...]
    by_subject: frozenset[uuid.UUID]
    closed: frozenset[uuid.UUID]

    @property
    def on_any_device(self) -> frozenset[tuple[str, str]]:
        """The subjects that hold their later signals on whatever device: a silent device is its own subject."""
        return frozenset(m.about for s, m, _ in self.signals if s.id in self.by_subject and m.about[0] != "asset")


async def held_by(db: AsyncSession, case: Any) -> Held:
    """What *case* holds now."""
    from app.models.ctem_case import CtemCaseEvent, CtemCaseIssue
    from app.models.ctem_signal import CtemSignal
    from app.services import ctem_case_loop as loop
    from app.services.ctem.signals.case_link import SIGNAL_SOURCE
    from app.services.ctem_decision_devices import compares_devices, member_of

    signals = list((await db.execute(select(CtemSignal).where(CtemSignal.case_id == case.id))).scalars())
    rows = await db.execute(
        select(CtemCaseIssue.source, CtemCaseIssue.external_id, CtemCaseIssue.open).where(
            CtemCaseIssue.case_id == case.id
        )
    )
    linked = [(str(source), str(ref), bool(is_open)) for source, ref, is_open in rows.all()]
    recorded = await db.execute(
        select(CtemCaseEvent).where(CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind == loop.CVE_RECORD_KIND)
    )
    read = tuple((s, member_of(s), source_issue_of(s)) for s in signals)
    issues = tuple(f"{source}:{ref}" for source, ref, _ in linked if source != SIGNAL_SOURCE)
    cves = tuple(loop.recorded_cves(list(recorded.scalars()))["cve_ids"])
    keys = tuple(k for k in case.keys or [] if isinstance(k, str))
    shut = {ref for source, ref, is_open in linked if source == SIGNAL_SOURCE and not is_open}
    return Held(
        signals=read,
        issues=issues,
        cves=cves,
        keys=keys,
        fix_keys=frozenset(fix.key for s in signals if (fix := loop.device_fix_of(s))),
        items=tuple(all_items(keys, [(m, issue) for _, m, issue in read], cves, issues)),
        by_subject=frozenset(s.id for s in signals if not compares_devices(s, loop.fix_of(s).key)),
        closed=frozenset(s.id for s in signals if str(s.id) in shut),
    )


#: The payload key of a decision that says, as data, what accepting on its card covers (#7282). The platform's own.
OFFER_KEY = "accept_covers"


async def offer_of(db: AsyncSession, case: Any) -> tuple[dict[str, Any], Held]:
    """What accepting *case* now would cover, as its decision card stores it, and what the case holds (#7282).

    On a case accepted already an accept corrects the reason, the date and the owner of its entry, never what it
    covers (:func:`follow_case`): the offer is then the entry itself.
    """
    held = await held_by(db, case)
    row = await entry_of_case(db, case.id) if case.state == "accepted_risk" else None
    items = held.items if row is None else entry_of(row).items
    keys = {*held.keys, *held.fix_keys} if row is None else set(row.keys or [])
    named = {subject for item in items for subject in item.subjects}
    offer: dict[str, Any] = {
        "items": [stored_item(item) for item in items],
        "keys": sorted(keys),
        "on_any_device": sorted(list(s) for s in held.on_any_device & named),
    }
    return {**offer, **({"accepted_already": True} if row is not None else {})}, held


def offered_in(payload: Any) -> Mapping[str, Any] | None:
    """What the card of a decision with *payload* said accepting covers; ``None`` for one that did not say (pure)."""
    offer = payload.get(OFFER_KEY) if isinstance(payload, Mapping) else None
    return offer if isinstance(offer, Mapping) else None


def carry_offer(payload: Any, previous: Any) -> Any:
    """*payload*, rewritten by anyone, with the offer *previous* stored and no other (pure)."""
    if not isinstance(payload, Mapping):
        return payload
    kept = {k: v for k, v in payload.items() if k != OFFER_KEY}
    offer = offered_in(previous)
    return {**kept, OFFER_KEY: offer} if offer is not None else kept


def offers_more(offer: Mapping[str, Any], earlier: Mapping[str, Any]) -> bool:
    """Whether *offer* covers a flaw, a subject or a device that *earlier* does not name (pure)."""

    def pairs(given: Mapping[str, Any]) -> set[tuple[Any, str]]:
        items = [item_of(raw) for raw in given.get("items") or []]
        return {(about, fold(n)) for i in items for about in (*i.cves, *i.subjects) for n in i.devices.names or ("",)}

    return bool(pairs(offer) - pairs(earlier))


class _Offered:
    """The part of what a case holds that its decision card listed."""

    def __init__(self, db: AsyncSession, organization_id: uuid.UUID, offer: Mapping[str, Any]) -> None:
        self._db, self._organization_id = db, organization_id
        self.items = tuple(item_of(raw) for raw in offer.get("items") or [])
        self.keys = {str(k) for k in offer.get("keys") or []}
        self.cves = {cve for item in self.items for cve in item.cves}
        self.subjects = {subject for item in self.items for subject in item.subjects}
        self.issues = {issue for item in self.items for issue in item.issues}
        self._wide = {(str(s[0]), str(s[1])) for s in offer.get("on_any_device") or [] if len(s) == 2}
        self._done: dict[tuple[Devices, tuple[Devices, ...]], tuple[str, ...]] = {}

    async def part(self, devices: Devices, about: str | tuple[str, str]) -> Devices | None:
        """The *devices* the card listed for *about*, a CVE or a subject; ``None`` when it did not list it there."""
        group = [i for i in self.items if (about in i.cves if isinstance(about, str) else about in i.subjects)]
        if not group:
            return None
        if any(item.where == EVERYWHERE for item in group):
            return devices
        wide = about in self._wide
        if not devices.names:
            return devices if wide or any(item.where == NO_DEVICE for item in group) else None
        names = await self._names(devices, tuple(item.devices for item in group if item.devices.names))
        if len(names) == len(devices.names):
            return devices
        return Devices(names) if names or wide else None

    async def _names(self, devices: Devices, listed: tuple[Devices, ...]) -> tuple[str, ...]:
        """The names of *devices* that are a device of *listed*, as written or by the inventory asset they stand for.

        An inventory that cannot be read covers only what is written the same.
        """
        if (devices, listed) not in self._done:
            written = {fold(name) for one in listed for name in one.names}
            same = {name for name in devices.names if fold(name) in written}
            if same and devices.one:
                same = set(devices.names)
            if listed and len(same) < len(devices.names):
                covered = await devices_covered(self._db, self._organization_id, devices, [listed])
                same |= {name for name, by in (covered or {}).items() if by}
            self._done[devices, listed] = tuple(name for name in devices.names if name in same)
        return self._done[devices, listed]

    def keeps(self, key: str) -> bool:
        """Whether the case *key* names nothing the card did not list (pure)."""
        from app.services import ctem_case_loop as loop

        if (cve := loop.cve_of_key(key)) is not None:
            return cve.upper() in self.cves
        if key.startswith(loop.DEVICE_KEY_PREFIX):
            return ("asset", key.removeprefix(loop.DEVICE_KEY_PREFIX)) in self.subjects
        return key in self.keys or not key.startswith(loop.FIX_KEY_PREFIX)

    async def of(self, item: Item, issues: set[str]) -> list[Item]:
        """The part of *item* the card listed, with those of its source issues that are in *issues*."""
        parts: dict[Devices, tuple[set[str], set[tuple[str, str]]]] = {}
        for cve in sorted(item.cves):
            if (there := await self.part(item.devices, cve)) is not None:
                parts.setdefault(there, (set(), set()))[0].add(cve)
        for subject in sorted(item.subjects):
            if (there := await self.part(item.devices, subject)) is not None:
                parts.setdefault(there, (set(), set()))[1].add(subject)
        kept = item.issues & issues
        if not item.cves and not item.subjects:
            return [replace(item, issues=kept)] if kept else []
        return [
            Item(frozenset(cves), frozenset(subjects), kept, DEVICES if there.names else NO_DEVICE, there)
            for there, (cves, subjects) in parts.items()
        ]


@dataclass(frozen=True)
class NotListed:
    """A signal of an accepted case the decision card did not list whole, and the *devices* it did not list."""

    signal: Any
    devices: tuple[str, ...] = ()


async def accept_case(
    db: AsyncSession, case: Any, *, actor: str, at: datetime, accepted: Acceptance
) -> list[NotListed]:
    """The entry of *case*, just accepted as a risk by a person, with the flaws and devices it holds now.

    Accepted on a decision card that said what it covers (*accepted*.offer, #7282), the entry covers what the card
    listed and the case still holds. The open signals that bring anything else are answered: the caller sends them
    back to the scope gate. An entry still open on the case, from an acceptance that ended without this module, is
    ended first.
    """
    if getattr(case, "demo", False):
        return []
    earlier = await entry_of_case(db, case.id)
    if earlier is not None:
        if status_of(earlier, at) == "expired":
            expire(db, earlier)
        else:
            end(db, earlier, actor=actor, at=at, reason="the case was accepted again")
        await db.flush()
    held = await held_by(db, case)
    items, keys, fix_keys = list(held.items), list(held.keys), set(held.fix_keys)
    kept, left = [m for _, m, _ in held.signals], []
    if accepted.offer is not None:
        offered = _Offered(db, case.organization_id, accepted.offer)
        kept, partly, issues = [], [], set(offered.issues)
        for signal, member, issue in held.signals:
            if signal.id in held.by_subject:
                whole, some = member.about in offered.subjects, False
                outside: tuple[str, ...] = ()
            else:
                asked: list[str | tuple[str, str]] = [*sorted(member.cves)] or [member.about]
                parts = [await offered.part(member.devices, about) for about in asked]
                whole = all(part == member.devices for part in parts)
                listed = [set(part.names) if part is not None else set() for part in parts]
                outside = tuple(n for n in member.devices.names if not all(n in names for names in listed))
                some = any(part is not None for part in parts)
            if whole:
                kept.append(member)
                continue
            issues.discard(issue)
            partly += [member] if some else []
            if signal.id not in held.closed:
                left.append(NotListed(signal, outside))
        kept = kept or partly
        items = [part for item in items for part in await offered.of(item, issues)]
        keys = [key for key in keys if offered.keeps(key)]
        fix_keys &= offered.keys
    await write_for_case(
        db,
        case,
        actor=actor,
        at=at,
        members=[(member, "") for member in kept],
        issues=(),
        cves=(),
        keys=keys,
        fix_keys=fix_keys,
        accepted=accepted,
        items=items,
    )
    return left


def named_item(subject: str, places: Sequence[str]) -> Item:
    """What a person accepts by name (pure): a CVE exactly, else a product or a finding; everywhere without *places*."""
    named = " ".join(subject.split())
    names = tuple(p.strip() for p in places if p.strip())
    cve = _CVE.fullmatch(named)
    return Item(
        cves=frozenset({named.upper()}) if cve else frozenset(),
        subjects=frozenset() if cve else frozenset({(NAMED, named)}),
        where=PLACE if names else EVERYWHERE,
        devices=Devices(names),
    )


def add_direct(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    vertical: str,
    title: str,
    items: Sequence[Item],
    facts: dict[str, Any] | None,
    owner: tuple[uuid.UUID | None, uuid.UUID | None, str],
    reason: str,
    expires_at: datetime | None,
    accepted: Acceptance,
    actor: str,
    at: datetime,
    trace: Mapping[str, Any] | None = None,
) -> CtemAcceptedRisk:
    """Write an entry of no case; *owner* is a person, a team, or a name; *trace* as in :func:`amend`."""
    row = CtemAcceptedRisk(
        organization_id=organization_id,
        vertical=vertical,
        origin=ORIGIN_DIRECT,
        title=title[:300],
        keys=[],
        covers=[stored_item(item) for item in items],
        facts=facts,
        owner_user_id=owner[0],
        owner_group_id=owner[1],
        owner_name=owner[2][:200],
        reason=reason[:2000],
        accepted_by_user_id=accepted.by,
        accepted_at=accepted.at,
        accepted_via=accepted.via,
        decision_item_id=accepted.item,
        reason_source=accepted.reason_source,
        expires_at=expires_at,
        recheck_at=expires_at,
        history=[],
        created_at=at,
        updated_at=at,
    )
    _log(row, "created", actor=actor, at=at, reason=row.reason, **(trace or {}))
    db.add(row)
    _forget(db)
    return row


async def rows_of(db: AsyncSession, organization_id: uuid.UUID, vertical: str) -> list[CtemAcceptedRisk]:
    """Every entry of an organization and vertical, whatever its status, oldest first."""
    risk = CtemAcceptedRisk
    query = select(risk).where(risk.organization_id == organization_id, risk.vertical == vertical)
    return list((await db.execute(query.order_by(risk.created_at, risk.id))).scalars())


def place_of(row: CtemAcceptedRisk) -> str:
    """The first asset or group *row* names, folded, empty for everywhere (pure)."""
    names = [name for raw in row.covers or [] if raw.get("where") == PLACE for name in raw.get("names") or []]
    return fold(names[0]) if names else ""


async def follow_case(
    db: AsyncSession, case: Any, *, actor: str, at: datetime, accepted: Acceptance | None = None
) -> bool:
    """Give the entry of an accepted *case* its reason, end date and owner of now; whether it has an entry.

    *accepted* is a new acceptance of the same case: whose words its reason is then changes too.
    """
    from app.services import ctem_cases as rules

    if getattr(case, "demo", False):
        return True
    row = await entry_of_case(db, case.id)
    if row is None:
        return False
    source: dict[str, Any] = {"reason_source": accepted.reason_source} if accepted else {}
    amend(
        db,
        row,
        actor=actor,
        at=at,
        reason=str(case.accepted_reason or "")[:2000],
        expires_at=rules.as_utc(case.accepted_until),
        owner_user_id=case.owner_user_id,
        owner_group_id=case.owner_group_id,
        **source,
    )
    return True


async def end_for_case(db: AsyncSession, case: Any, *, actor: str, at: datetime, reason: str) -> None:
    """End the entry of a *case* that is no longer accepted."""
    if (row := await entry_of_case(db, case.id)) is not None:
        end(db, row, actor=actor, at=at, reason=reason)


def expire(db: AsyncSession, row: CtemAcceptedRisk) -> None:
    """Close *row* at its end date, which it reached: ``ended_at`` is then that date (:func:`status_of`)."""
    if row.expires_at is not None:
        row.ended_at = row.expires_at
        _log(row, "expired", actor="system", at=row.expires_at)
        _forget(db)


def status_of(row: CtemAcceptedRisk, now: datetime) -> str:
    """``active``, ``ended`` (before its date, by someone) or ``expired`` (its date came); pure."""
    if row.expires_at is not None and row.expires_at <= min(now, row.ended_at or now):
        return "expired"
    return "ended" if row.ended_at is not None else "active"


async def settle(db: AsyncSession, *, now: datetime) -> int:
    """Close the entries past their end date, and those whose case left the accepted state by a path that does not
    write it; how many."""
    from app.models.ctem_case import CtemCase

    risk = CtemAcceptedRisk
    rows = await db.execute(
        select(risk)
        .outerjoin(CtemCase, CtemCase.id == risk.case_id)
        .where(risk.ended_at.is_(None), or_(risk.expires_at <= now, CtemCase.state != "accepted_risk"))
    )
    ended = 0
    for row in rows.scalars():
        if row.expires_at is not None and row.expires_at <= now:
            expire(db, row)
        else:
            end(db, row, actor="system", at=now, reason="the case is no longer accepted as a risk")
        ended += 1
    return ended


async def complete_facts(db: AsyncSession, *, now: datetime | None = None) -> int:
    """Record the figures the entries miss, from the signals held on their flaws; how many entries changed.

    An entry keeps every figure it has, so a later rise is still told from it. On the entry of a case, a figure first
    read after the acceptance is recorded with a doubt for a person (#6885): it may be news. An entry still to be
    repaired waits for it (``ctem_accepted_risk_fill.repair_entries``).
    """
    from app.models.ctem_signal import ACCEPTED_HOLD_WHERE, CtemSignal
    from app.services import ctem_accepted_risk_facts as figures
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem_decision_devices import member_of

    risk = CtemAcceptedRisk
    owed = or_(risk.facts.is_(None), *(risk.facts[name].astext.is_(None) for name in figures.FIGURES))
    query = select(risk).where(risk.ended_at.is_(None), owed).order_by(risk.created_at, risk.id)
    signals: dict[uuid.UUID, list[Any]] = {}
    changed = 0
    for row in list((await db.execute(query.with_for_update(skip_locked=True))).scalars()):
        of_case = row.origin == ORIGIN_CASE
        if of_case and row.case_id is not None and figures.SOURCES not in (row.facts or {}):
            continue
        if row.organization_id not in signals:
            held = select(CtemSignal).where(
                CtemSignal.organization_id == row.organization_id, text(ACCEPTED_HOLD_WHERE)
            )
            signals[row.organization_id] = list((await db.execute(held)).scalars())
        entry, names = entry_of(row), figures.missing(row.facts)
        named = [s for s in signals[row.organization_id] if names_flaw_of(entry, s)]
        said = [figures.Said(member_of(s).facts, label=str(s.subject_label or s.subject_ref)) for s in named]
        read, doubt = figures.baseline(said, names)
        if not of_case:
            # A person named it, with no figure: there was none to know, and no signal is no flag.
            read, doubt = {**dict.fromkeys(figures.FLAGS, False), **read}, None
        facts = figures.completed(row.facts, read, names)
        if facts == row.facts:
            continue
        if doubt is None:
            row.facts = facts
        else:
            amend(
                db,
                row,
                actor=SYSTEM_ACTOR,
                at=now or datetime.now(UTC),
                why=figures.doubt_text(doubt),
                facts=facts,
                to_confirm=figures.with_doubt(row.to_confirm or [], doubt),
            )
        changed += 1
    if changed:
        _forget(db)
    return changed


async def takes(db: AsyncSession, case: Any, signal: Any, *, now: datetime) -> bool:
    """Whether the accepted *case* may hold *signal*: the entry of the case alone covers everything it names.

    Devices an unreadable inventory leaves uncompared are not covered: the gate waits for them.
    """
    entries = await entries_in_force(db, case.organization_id, case.vertical, now=now)
    own = [entry for entry in entries if entry.case_id == case.id]
    if not own:
        return True  # Not in the ledger yet, or past its date: decided there, not here.
    issue = source_issue_of(signal)
    if issue and any(issue in item.issues for entry in own for item in entry.items):
        return True
    reading = await covering(db, signal, vertical=case.vertical, now=now, entries=own)
    return bool(reading.held) and not reading.unread


def names_flaw_of(entry: Entry, signal: Any) -> bool:
    """Whether *signal* is about something *entry* names, wherever it is (pure)."""
    from app.services import ctem_case_loop as loop
    from app.services.ctem_decided_hold import subject_of

    cves = set(loop.signal_cves(signal))
    refs = {fold(signal.subject_ref), *(fold(p) for p in _record(signal).get("products") or [])}
    subject = subject_of(signal.subject_kind, signal.subject_ref)
    return any(
        cves & item.cves
        or subject in item.subjects
        or refs & {fold(ref) for kind, ref in item.subjects if kind == NAMED}
        for item in entry.items
    )


async def rekey_issues(db: AsyncSession, case_id: uuid.UUID, moved: Mapping[str, str | None]) -> None:
    """Follow the source issues of a case onto their new ids in its entry; no change a person made."""
    row = await entry_of_case(db, case_id)
    if row is None or not any(moved.get(i) for raw in row.covers or [] for i in raw.get("issues") or []):
        return
    row.covers = [
        {**raw, "issues": [moved.get(i) or i for i in raw["issues"]]} if raw.get("issues") else raw
        for raw in row.covers
    ]
    _forget(db)
