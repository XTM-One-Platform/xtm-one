# SPDX-License-Identifier: Apache-2.0

"""The accepted-risk ledger (#6744): the one place every accepted risk is written, read and compared.

An entry says what a person accepted (flaws, a product, a finding, or any subject a signal has: a threat, a device, an
account), where (devices, an asset or asset group, or everywhere), until when, who accepted it, who owns it and in
which words. It comes from a case accepted as a risk or is entered directly, and both are read the same way.

:func:`~app.services.ctem.scoping.acceptance_cover.covering` is the one question the scope gate, the hold on a case and a merge ask: do the entries in force cover
everything a signal names? Every flaw on every device: one that is not covered sends the signal on. Entries add up, so
two acceptances may cover one signal. Only what is exact is compared: this CVE, this device, this date. The ledger
never says which flaw is harmless; the agents judge that, with the entries as precedents.

An entry of a case holds while the case is accepted: :func:`entries_in_force` reads the case's state, so a reopen by
any path ends the hold at once, and :func:`settle` then writes the end on the entry. A demo case has no entry.
The part of a case accepted while it stays open on the rest (#7465, :func:`part_of_case`) names its case and is an
entry of its own: it holds until its date, or until someone ends it, whatever the state of the case.
The callers commit.
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_accepted_risk import ORIGIN_CASE, ORIGIN_DIRECT, CtemAcceptedRisk
from app.services.ctem.assets.object_references import object_reference
from app.services.ctem.assets.settled_devices import Devices, devices_covered, stored_devices
from app.services.ctem.core import clock, folded_text, system_actor
from app.services.ctem.risks import accepted_risk_facts as figures
from app.services.ctem.risks import case_keys, decision_subject, new_facts

if TYPE_CHECKING:
    from app.services.ctem.risks.decision_subject import Decision, Member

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
    #: What the decision card said accepting covers (:func:`~app.services.ctem.scoping.acceptance_cover.offer_of`);
    #: ``None``: everything the case holds.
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
        devices=stored_devices(names, row.get("addresses") or (), row.get("ids") or (), one=row.get("one") is True),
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
                or_(risk.case_id.is_(None), risk.origin == ORIGIN_DIRECT, CtemCase.state == "accepted_risk"),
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

    risk = CtemAcceptedRisk
    unread = or_(risk.facts.is_(None), ~risk.facts.has_key(figures.SOURCES))
    return and_(risk.origin == ORIGIN_CASE, risk.ended_at.is_(None), CtemCase.state == "accepted_risk", unread)


def weighs(entry: Entry, signal: Any) -> bool:
    """Whether *signal* brings nothing *entry* was accepted without knowing (pure).

    The same rule for every entry, everywhere included (#5971): proof of exploitation, known exploited, a PIR match or
    a score rise goes on. A figure the entry never recorded, absent or ``None``, is no news: :func:`complete_facts`
    records it (#6885).
    """
    known = {name: value for name, value in (entry.facts or {}).items() if value is not None}
    why = new_facts.new_relevance_fact(signal, {**_UNREAD, **_UNKNOWN, **known})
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


def members_for(entry: Entry, cves: set[str], subject: tuple[str, str]) -> list[Member]:
    """The devices *entry* covers for all of *cves*, or for *subject* when there is none, as members (pure)."""
    return [
        decision_subject.Member(subject, item.cves, item.devices, dict(entry.facts or {}))
        for item in entry.items
        if item.where in (DEVICES, PLACE, NO_DEVICE) and (cves <= item.cves if cves else subject in item.subjects)
    ]


async def decisions_on(db: AsyncSession, signal: Any, *, vertical: str, now: datetime) -> list[Decision]:
    """The entries that cover the flaw of *signal* somewhere, beside a close by decision whose devices add up (#6703)."""
    from types import SimpleNamespace

    cves, subject = (
        set(case_keys.signal_cves(signal)),
        decision_subject.subject_of(signal.subject_kind, signal.subject_ref),
    )
    out: list[decision_subject.Decision] = []
    for entry in await entries_in_force(db, signal.organization_id, vertical, now=now):
        members = members_for(entry, cves, subject)
        if members and weighs(entry, signal):
            stands_for = SimpleNamespace(id=entry.case_id, keys=sorted(entry.keys))
            out.append(
                decision_subject.Decision(stands_for, {"members": members, "facts": entry.facts or {}}, accepted=True)
            )
    return out


async def accepted_names(
    db: AsyncSession,
    case: Any,
    names: Iterable[str],
    *,
    now: datetime,
    assets: Mapping[str, str] | None = None,
    own: bool = False,
) -> list[str]:
    """The *names* an open case lists that are devices already accepted for every flaw of it (#5935, #6703).

    An entry that did not weigh a fact the signals of *case* bring covers none of them. The inventory folds the names;
    when it cannot be read they are compared as written. *assets* are the names the case already settled on one asset: the
    name it gives a device of a shared name, or a renamed one, is not the inventory's (#6688). *own*: the entry of the
    case itself is read whole, for a case accepted whose devices its checks named too (#7484).
    """
    from app.models.ctem_signal import CtemSignal

    cves = {cve for key in case.keys or [] if isinstance(key, str) and (cve := case_keys.cve_of_key(key))}
    entries = [e for e in await entries_in_force(db, case.organization_id, case.vertical, now=now) if e.items]
    # On its own case an acceptance says which devices are accepted only when it names each of them, or when it is the
    # accepted part of a case still open on the rest (#7465).
    part = [e for e in entries if e.case_id == case.id and (own or e.origin == ORIGIN_DIRECT)]
    entries = (
        [
            e
            for e in entries
            if e.case_id != case.id or e in part or any(k.startswith(case_keys.DEVICE_KEY_PREFIX) for k in e.keys)
        ]
        if cves
        else part
    )
    if not entries:
        return []
    signals = list((await db.execute(select(CtemSignal).where(CtemSignal.case_id == case.id))).scalars())
    entries = [e for e in entries if all(weighs(e, signal) for signal in signals)]
    listed = {folded: name for name in names if (folded := folded_text.fold(name))}
    pinned = {folded: asset_id for name, asset_id in (assets or {}).items() if (folded := folded_text.fold(name))}
    left = set(listed)
    for cve in cves or (None,):
        about = [i for e in entries for i in e.items if cve is None or cve in i.cves]
        held = [i.devices for i in about if i.where in (DEVICES, PLACE)]
        if any(i.where == EVERYWHERE for i in about):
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
        # A re-read already due stays due; the end date follows it (``settled_recheck.accepted_due``).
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


async def part_of_case(db: AsyncSession, case_id: uuid.UUID, *, now: datetime) -> CtemAcceptedRisk | None:
    """The entry in force of the part of a case accepted while the case stayed open on the rest (#7465)."""
    row = await entry_of_case(db, case_id)
    return row if row is not None and row.origin == ORIGIN_DIRECT and status_of(row, now) == "active" else None


def _parts_of(case_id: Any, item_id: Any) -> Any:
    """SQL: the entries of the parts of a case, open on the rest, that the answer to *item_id* accepted (#7465)."""
    risk = CtemAcceptedRisk
    return select(risk.id).where(
        risk.case_id == case_id, risk.origin == ORIGIN_DIRECT, risk.decision_item_id == item_id
    )


def accepted_part(case_id: Any, item_id: Any) -> Any:
    """SQL: the answer to the decision *item_id* accepted a part of the case, which stayed open on the rest (#7465)."""
    # The case and the decision may come from a query further out than the one around this.
    return _parts_of(case_id, item_id).correlate_except(CtemAcceptedRisk).exists()


async def part_accepted_by(db: AsyncSession, case_id: uuid.UUID, item_id: uuid.UUID) -> bool:
    """Whether :func:`accepted_part` holds for the decision *item_id*."""
    return bool((await db.execute(_parts_of(case_id, item_id))).scalars().all())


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
    keys = [k for k in keys if isinstance(k, str)]
    items = group_items(members)
    every = {cve.upper() for cve in cves} | {cve for k in keys if (cve := case_keys.cve_of_key(k))}
    every |= {cve for item in items for cve in item.cves}
    named = [k[len(case_keys.DEVICE_KEY_PREFIX) :] for k in keys if k.startswith(case_keys.DEVICE_KEY_PREFIX)]
    if items:
        # #7465: the reference of an object its signals name already is no device more.
        named = [d for d in named if object_reference(d) is None]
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
    return figures.baseline([figures.Said(m.facts, m.facts) for m in members])[0]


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
    part: tuple[str, datetime | None] | None = None,
) -> CtemAcceptedRisk:
    """Write the entry of *case*, accepted as a risk: what it held when it was accepted (:func:`~app.services.ctem.scoping.acceptance_cover.accept_case`).

    *facts*: what was known then, when it is not what the *members* carry. *items*: what is accepted, when it is not
    all of it. *part*: the reason and the end date of a part accepted on a case that stays open (#7465).
    """
    reason, until = part if part is not None else (case.accepted_reason, case.accepted_until)
    keys = [k for k in keys if isinstance(k, str)]
    if items is None:
        items = all_items(keys, members, cves, issues)
    row = CtemAcceptedRisk(
        organization_id=case.organization_id,
        vertical=case.vertical,
        origin=ORIGIN_CASE if part is None else ORIGIN_DIRECT,
        case_id=case.id,
        title=str(case.title or "")[:300],
        keys=list(dict.fromkeys([*keys, *(case_keys.canonical_key(k) for k in keys), *sorted(fix_keys)])),
        covers=[stored_item(item) for item in items],
        facts=facts if facts is not None else known_facts(m for m, _ in members),
        owner_user_id=case.owner_user_id,
        owner_group_id=case.owner_group_id,
        reason=str(reason or "")[:2000],
        accepted_by_user_id=accepted.by,
        accepted_at=accepted.at,
        accepted_via=accepted.via,
        decision_item_id=accepted.item,
        reason_source=accepted.reason_source,
        expires_at=clock.as_utc(until),
        recheck_at=clock.as_utc(until),
        history=[],
        created_at=at,
        updated_at=at,
    )
    _log(row, "created", actor=actor, at=at, reason=row.reason, after={"case_id": str(case.id)})
    db.add(row)
    _forget(db)
    await db.flush()
    return row


#: The payload key of a decision that says, as data, what accepting on its card covers (#7282). The platform's own.
OFFER_KEY = "accept_covers"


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
        expires_at=clock.as_utc(case.accepted_until),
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
        .where(
            risk.ended_at.is_(None),
            or_(risk.expires_at <= now, and_(risk.origin == ORIGIN_CASE, CtemCase.state != "accepted_risk")),
        )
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
    repaired waits for it (``acceptance_fill.repair_entries``).
    """
    from app.models.ctem_signal import ACCEPTED_HOLD_WHERE, CtemSignal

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
        said = [
            figures.Said(decision_subject.member_of(s).facts, label=str(s.subject_label or s.subject_ref))
            for s in named
        ]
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
                actor=system_actor.SYSTEM_ACTOR,
                at=now or datetime.now(UTC),
                why=figures.doubt_text(doubt),
                facts=facts,
                to_confirm=figures.with_doubt(row.to_confirm or [], doubt),
            )
        changed += 1
    if changed:
        _forget(db)
    return changed


def names_flaw_of(entry: Entry, signal: Any) -> bool:
    """Whether *signal* is about something *entry* names, wherever it is (pure)."""
    cves = set(case_keys.signal_cves(signal))
    refs = {fold(signal.subject_ref), *(fold(p) for p in _record(signal).get("products") or [])}
    subject = decision_subject.subject_of(signal.subject_kind, signal.subject_ref)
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
