# SPDX-License-Identifier: Apache-2.0

"""Which risk acceptance covers a case."""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.assets.settled_devices import Devices, devices_covered, named_devices
from app.services.ctem.risks import accepted_risks as ctem_accepted_risks
from app.services.ctem.risks import case_keys, decision_subject
from app.services.ctem.scoping import case_relevance, decision_devices, fix_resolution
from app.services.ctem.signals import case_link


async def covering(
    db: AsyncSession,
    signal: Any,
    *,
    vertical: str,
    now: datetime,
    reach: tuple[frozenset[str], ...] | None = None,
    entries: Sequence[ctem_accepted_risks.Entry] | None = None,
) -> ctem_accepted_risks.Reading:
    """Which entries in force cover everything *signal* names; writes nothing.

    *signal* is read with its gate decision. *reach* (:func:`reach_of`) is what the gate resolved, with the asset
    groups; without it the names its decision holds are used. *entries*: ask these instead of those in force, to
    tell what a change would do.
    """
    if entries is None:
        entries = await ctem_accepted_risks.entries_in_force(db, signal.organization_id, vertical, now=now)
    if not entries:
        return ctem_accepted_risks.Reading()
    fix = fix_resolution.fix_of(signal)
    fix_keys = {fix.key, case_keys.canonical_key(fix.key), *(fix.aliases or ())} - {""}
    subject = decision_subject.subject_of(signal.subject_kind, signal.subject_ref)
    record = ctem_accepted_risks._record(signal)
    if reach is None:
        named = [*(record.get(k) or [] for k in ("assets", "asset_groups", "unmatched_assets"))]
        reach = tuple(frozenset({ctem_accepted_risks.fold(name)}) for names in named for name in names)
    entries = tuple(entry for entry in entries if ctem_accepted_risks.weighs(entry, signal))
    rows = [(entry, item) for entry in entries for item in entry.items]
    comparing = ctem_accepted_risks._Comparison(
        db, signal, named_devices(signal.subject_kind, signal.subject_ref, signal.evidence, signal.decision), reach
    )

    def naming(name: Any) -> list[tuple[ctem_accepted_risks.Entry, ctem_accepted_risks.Item]]:
        wanted = (ctem_accepted_risks.NAMED, ctem_accepted_risks.fold(name))
        return [
            (e, i) for e, i in rows if wanted in {(kind, ctem_accepted_risks.fold(ref)) for kind, ref in i.subjects}
        ]

    # What an entry names in words covers every flaw of it: the subject itself, or each product the signal is about.
    asked = [[naming(signal.subject_ref)], [naming(p) for p in record.get("products") or []]]
    cves = case_keys.signal_cves(signal)
    fixes = {fix.key} | ({named_fix.key} if (named_fix := fix_resolution.device_fix_of(signal)) else set())
    fixes = {key for key in fixes if key.startswith(fix_resolution.FIX_KEY_PREFIX)}
    if not decision_devices.compares_devices(signal, fix.key):
        # A threat, a blind spot: the subject is what the person decided on, for this fix.
        about = [(e, i) for e, i in rows if subject[1] and subject in i.subjects and fix_keys & e.keys]
        if about:
            return ctem_accepted_risks.Reading(held=(about[0][0],))
    elif cves:
        asked.append([[(e, i) for e, i in rows if cve in i.cves] for cve in cves])
    else:
        asked.append([[(e, i) for e, i in rows if subject in i.subjects or fixes & e.keys]])
    try:
        for groups in asked:
            if not groups or not all(groups):
                continue
            held: dict[uuid.UUID, ctem_accepted_risks.Entry] = {}
            for group in groups:
                by = await comparing.holding(group)
                if not by:
                    break
                held.update({entry.id: entry for entry in by})
            else:
                return ctem_accepted_risks.Reading(held=tuple(held.values()), compared=comparing.compared)
    except ctem_accepted_risks._InventoryUnreadError:
        return ctem_accepted_risks.Reading(held=(rows[0][0],), compared=True, unread=True)
    return ctem_accepted_risks.Reading(new_device=any(groups and all(groups) for groups in asked))


@dataclass(frozen=True)
class Held:
    """What a case holds: its signals, each with its member and source issue, and what an entry of all of it covers.

    *by_subject* are the signals decided on their subject alone (a threat, a silent device), whatever device they name.
    *closed* are those whose source closed them.
    """

    signals: tuple[tuple[Any, decision_subject.Member, str], ...]
    issues: tuple[str, ...]
    cves: tuple[str, ...]
    keys: tuple[str, ...]
    fix_keys: frozenset[str]
    items: tuple[ctem_accepted_risks.Item, ...]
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

    signals = list((await db.execute(select(CtemSignal).where(CtemSignal.case_id == case.id))).scalars())
    rows = await db.execute(
        select(CtemCaseIssue.source, CtemCaseIssue.external_id, CtemCaseIssue.open).where(
            CtemCaseIssue.case_id == case.id
        )
    )
    linked = [(str(source), str(ref), bool(is_open)) for source, ref, is_open in rows.all()]
    recorded = await db.execute(
        select(CtemCaseEvent).where(
            CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind == case_relevance.CVE_RECORD_KIND
        )
    )
    read = tuple((s, decision_subject.member_of(s), ctem_accepted_risks.source_issue_of(s)) for s in signals)
    issues = tuple(f"{source}:{ref}" for source, ref, _ in linked if source != case_link.SIGNAL_SOURCE)
    cves = tuple(case_relevance.recorded_cves(list(recorded.scalars()))["cve_ids"])
    keys = tuple(k for k in case.keys or [] if isinstance(k, str))
    shut = {ref for source, ref, is_open in linked if source == case_link.SIGNAL_SOURCE and not is_open}
    return Held(
        signals=read,
        issues=issues,
        cves=cves,
        keys=keys,
        fix_keys=frozenset(fix.key for s in signals if (fix := fix_resolution.device_fix_of(s))),
        items=tuple(ctem_accepted_risks.all_items(keys, [(m, issue) for _, m, issue in read], cves, issues)),
        by_subject=frozenset(
            s.id for s in signals if not decision_devices.compares_devices(s, fix_resolution.fix_of(s).key)
        ),
        closed=frozenset(s.id for s in signals if str(s.id) in shut),
    )


@dataclass(frozen=True)
class Proven:
    """A device a check of the case proved exposed (#7465): its folded names, its own first.

    *references* are the subjects its sources give a signal about it (``openaev asset <id>``), *keys* the case keys such
    a signal opens on: what is accepted on the device holds it by both.
    """

    name: str
    names: tuple[str, ...]
    asset_id: str | None = None
    references: tuple[str, ...] = ()
    keys: tuple[str, ...] = ()

    @property
    def item(self) -> ctem_accepted_risks.Item:
        """The device as an acceptance that covers it by name holds it."""
        return ctem_accepted_risks.Item(
            subjects=frozenset(
                decision_subject.subject_of("asset", name) for name in dict.fromkeys((*self.names, *self.references))
            ),
            where=ctem_accepted_risks.DEVICES,
            devices=Devices(self.names, one=True),
        )


async def left_out(
    db: AsyncSession,
    organization_id: uuid.UUID,
    items: Iterable[ctem_accepted_risks.Item],
    proven: Sequence[Proven],
) -> list[Proven]:
    """The devices of *proven* that *items* do not cover, whatever name either gives them (#7465).

    An inventory that cannot be read covers only what is written the same.
    """
    items = list(items)
    if not proven or any(item.where == ctem_accepted_risks.EVERYWHERE for item in items):
        return []
    there = [item.devices for item in items if item.devices.names]
    written = {ctem_accepted_risks.fold(v) for d in there for v in (*d.names, *d.addresses, *d.ids)}
    rest = [one for one in proven if written.isdisjoint(one.names)]
    if not rest or not there:
        return rest
    asked = Devices(tuple(dict.fromkeys(name for one in rest for name in one.names)))
    pinned = {name: one.asset_id for one in rest if one.asset_id for name in one.names}
    covered = await devices_covered(db, organization_id, asked, [there], pinned=pinned) or {}
    return [one for one in rest if not any(covered.get(name) for name in one.names)]


async def offer_of(
    db: AsyncSession, case: Any, *, proven: Sequence[Proven] = (), now: datetime
) -> tuple[dict[str, Any], Held]:
    """What accepting *case* now would cover, as its decision card stores it, and what the case holds (#7282).

    On a case accepted already an accept corrects the reason, the date and the owner of its entry, never what it
    covers (:func:`~app.services.ctem.risks.accepted_risks.follow_case`): the offer is then the entry itself.

    A device a check proved exposed (*proven*) and no signal of the case names is left out, and the offer names it
    (#7465). Once the rest is accepted, or when the case names no device of its own, these devices are what is left to
    decide: the offer covers them, by name.
    """
    held = await held_by(db, case)
    row = await ctem_accepted_risks.entry_of_case(db, case.id) if case.state == "accepted_risk" else None
    items = list(held.items if row is None else ctem_accepted_risks.entry_of(row).items)
    left = [] if row is not None else await left_out(db, case.organization_id, items, proven)
    keys = {*held.keys, *held.fix_keys} if row is None else set(row.keys or [])
    if left and (
        not any(item.devices.names for item in items)
        or await ctem_accepted_risks.part_of_case(db, case.id, now=now) is not None
    ):
        keys |= {key for one in left for key in one.keys}
        items, left = [*items, *(one.item for one in left)], []
    named = {subject for item in items for subject in item.subjects}
    offer: dict[str, Any] = {
        "items": [ctem_accepted_risks.stored_item(item) for item in items],
        "keys": sorted(keys),
        "on_any_device": sorted(list(s) for s in held.on_any_device & named),
    }
    if left:
        offer[NOT_COVERED] = [one.name for one in left]
    return {**offer, **({"accepted_already": True} if row is not None else {})}, held


#: The devices of an offer a check proved exposed and accepting does not cover, by name (#7465).
NOT_COVERED = "not_covered"


async def left_open(
    db: AsyncSession, case: Any, *, accepted: ctem_accepted_risks.Acceptance, proven: Sequence[Proven]
) -> list[Proven]:
    """The devices of *proven* the acceptance *accepted* of an open *case* leaves with no decision (#7465).

    An answered card accepts what it listed. A case accepted on its own page is accepted whole: the page lists its
    devices, the proven ones included.
    """
    if not proven or (accepted.offer is None and accepted.item is None):
        return []
    if accepted.offer is not None:
        listed = [ctem_accepted_risks.item_of(raw) for raw in accepted.offer.get("items") or []]
        return await left_out(db, case.organization_id, listed, proven)
    held = await held_by(db, case)
    return await left_out(db, case.organization_id, held.items, proven)


class _Offered:
    """The part of what a case holds that its decision card listed."""

    def __init__(self, db: AsyncSession, organization_id: uuid.UUID, offer: Mapping[str, Any]) -> None:
        self._db, self._organization_id = db, organization_id
        self.items = tuple(ctem_accepted_risks.item_of(raw) for raw in offer.get("items") or [])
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
        if any(item.where == ctem_accepted_risks.EVERYWHERE for item in group):
            return devices
        wide = about in self._wide
        if not devices.names:
            return devices if wide or any(item.where == ctem_accepted_risks.NO_DEVICE for item in group) else None
        names = await self._names(devices, tuple(item.devices for item in group if item.devices.names))
        if len(names) == len(devices.names):
            return devices
        return Devices(names) if names or wide else None

    async def _names(self, devices: Devices, listed: tuple[Devices, ...]) -> tuple[str, ...]:
        """The names of *devices* that are a device of *listed*, as written or by the inventory asset they stand for.

        An inventory that cannot be read covers only what is written the same.
        """
        if (devices, listed) not in self._done:
            written = {ctem_accepted_risks.fold(name) for one in listed for name in one.names}
            same = {name for name in devices.names if ctem_accepted_risks.fold(name) in written}
            if same and devices.one:
                same = set(devices.names)
            if listed and len(same) < len(devices.names):
                covered = await devices_covered(self._db, self._organization_id, devices, [listed])
                same |= {name for name, by in (covered or {}).items() if by}
            self._done[devices, listed] = tuple(name for name in devices.names if name in same)
        return self._done[devices, listed]

    def keeps(self, key: str) -> bool:
        """Whether the case *key* names nothing the card did not list (pure)."""
        if (cve := case_keys.cve_of_key(key)) is not None:
            return cve.upper() in self.cves
        if key.startswith(case_keys.DEVICE_KEY_PREFIX):
            return ("asset", key.removeprefix(case_keys.DEVICE_KEY_PREFIX)) in self.subjects
        return key in self.keys or not key.startswith(fix_resolution.FIX_KEY_PREFIX)

    async def of(self, item: ctem_accepted_risks.Item, issues: set[str]) -> list[ctem_accepted_risks.Item]:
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
            ctem_accepted_risks.Item(
                frozenset(cves),
                frozenset(subjects),
                kept,
                ctem_accepted_risks.DEVICES if there.names else ctem_accepted_risks.NO_DEVICE,
                there,
            )
            for there, (cves, subjects) in parts.items()
        ]


@dataclass(frozen=True)
class NotListed:
    """A signal of an accepted case the decision card did not list whole, and the *devices* it did not list."""

    signal: Any
    devices: tuple[str, ...] = ()


async def accept_case(
    db: AsyncSession,
    case: Any,
    *,
    actor: str,
    at: datetime,
    accepted: ctem_accepted_risks.Acceptance,
    proven: Sequence[Proven] = (),
    part: tuple[str, datetime | None] | None = None,
) -> list[NotListed]:
    """The entry of *case*, just accepted as a risk by a person, with the flaws and devices it holds now.

    Accepted on a decision card that said what it covers (*accepted*.offer, #7282), the entry covers what the card
    listed and the case still holds. The open signals that bring anything else are answered: the caller sends them
    back to the scope gate. An entry still open on the case, from an acceptance that ended without this module or of a
    part of it (#7465), is ended first.

    *proven* are the devices a check proved exposed: the entry names the ones this acceptance covers. *part*: the
    reason and the end date, when the case stays open on the ones it does not (:func:`left_open`).
    """
    if getattr(case, "demo", False):
        return []
    earlier = await ctem_accepted_risks.entry_of_case(db, case.id)
    if earlier is not None:
        if ctem_accepted_risks.status_of(earlier, at) == "expired":
            ctem_accepted_risks.expire(db, earlier)
        else:
            ctem_accepted_risks.end(db, earlier, actor=actor, at=at, reason="the case was accepted again")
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
    if proven:
        left_with_none = await left_open(db, case, accepted=accepted, proven=proven)
        taken = [one for one in proven if one not in left_with_none]
        by_name = await left_out(db, case.organization_id, items, taken)
        items += [one.item for one in by_name]
        fix_keys |= {key for one in by_name for key in one.keys}
    await ctem_accepted_risks.write_for_case(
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
        part=part,
    )
    return left


async def takes(db: AsyncSession, case: Any, signal: Any, *, now: datetime) -> bool:
    """Whether the accepted *case* may hold *signal*: the entry of the case alone covers everything it names.

    Devices an unreadable inventory leaves uncompared are not covered: the gate waits for them.
    """
    entries = await ctem_accepted_risks.entries_in_force(db, case.organization_id, case.vertical, now=now)
    own = [entry for entry in entries if entry.case_id == case.id]
    if not own:
        return True  # Not in the ledger yet, or past its date: decided there, not here.
    issue = ctem_accepted_risks.source_issue_of(signal)
    if issue and any(issue in item.issues for entry in own for item in entry.items):
        return True
    reading = await covering(db, signal, vertical=case.vertical, now=now, entries=own)
    return bool(reading.held) and not reading.unread
