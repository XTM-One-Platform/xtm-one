# SPDX-License-Identifier: Apache-2.0

"""Close the per-CVE patch cases no member of which is exposed any more (#5772).

The case page sets apart the members of a patch case no affected product runs on
(``ctem_case_versions.set_apart_unaffected``, #4331), but that verdict only fed the
page and the ticket scope: a case whose every member read "Not affected: product
not seen", or whose assets no source had seen for weeks, stayed open with a
remediation card asking a person to patch. This pass, run by the scheduled case
sweep (:func:`app.services.ctem.scheduling.case_sweep.sweep`), reads each open patch case the
way its page reads it and decides, rules only:

- a member whose source still reports its finding open (the exposure findings store, #6302) is
  exposed, whatever the inventory reads;
- a member is ``not_affected`` when the inventory holds its asset and reads none of
  the case's products on it (``product_not_seen``), under the fix map's names nor under
  the names the scope gate verified (:mod:`app.services.ctem_case_gate_products`, #6661),
  while its own signal reports no running version (#6264), or reads it on or above the
  fix (``status`` ``fixed``). An asset the inventory lists no software on is not such a
  member (#6772): nothing was read there, so it is ``stale`` or exposed;
- a member is ``stale`` when the inventory holds its asset, no product reading
  dates it, and no source has seen it for more than the organization's
  ``attack_surface.stale_after_days``, with no live record of the same device id
  (#5625: a re-onboarded twin keeps it live);
- any other member is exposed: an asset outside the inventory, one named by
  several assets, a version below the fix, unknown or not comparable. Doubt counts
  as exposure, unchanged. However old, a reading below the fix is never ``stale`` (#6723): the line says its date;
- a device no member names, that a finding of the case is still open on, is exposed (#6724, :func:`_open_beside`): the
  case's table says the close waits for it;
- a device no issue names, that the inventory alone added below the fix, is ``left_aside`` once its source no
  longer returns it, nothing saw it since that reading and it is silent past the same threshold (#6723,
  :mod:`app.services.ctem_old_reading`): it is no member, so it neither holds the close nor settles anything.

A case is resolved ``not_relevant`` only when every open member is a signal and
every member is ``not_affected`` or ``stale``, and no open evidence request asks about
a host no member is (#6306: the pass never closes such a request unweighed). What holds an agent's
not-relevant close holds this one (#6661, :func:`close_hold`): a verdict ``proven affected`` or a failed check
that proves the exposure is answered only by every member read on the fix since, never by a product not seen or
a stale device; a scoping not settled below the bar only when its question is known to be about members read
since. A held case is left as it is, with one history line per reason. Its members close with one evidence
line each (asset, verdict, source, last seen, days, signal id), its open decisions
and timers are cancelled as a platform action with that evidence (never answered
in a person's name), and ``ctem_case.resolved`` is raised. A gate that waits for a
person (``full_gates``) is closed through only when every verdict is the
inventory's own read (``not_affected``); a stale member or a device left aside there is proposed to the
gate and the person decides (#3802). A case with an option preconditions name, a
validation plan or side findings that cannot be recorded first stays open. No
stored data is migrated: open cases are re-decided by the next sweep.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.services import ctem_old_reading as old_reading

if TYPE_CHECKING:
    from app.services.ctem_case_signal_devices import SignalNames
    from app.services.ctem_sweep_round import PassRun

logger = logging.getLogger(__name__)

#: The verdicts of a member (pure :func:`member_verdict`).
NOT_AFFECTED = "not_affected"
STALE = "stale"
EXPOSED = "exposed"
#: #6723: a device the inventory alone added, last read below the fix, that no source returns or sees any more: it says
#: nothing of a fix and does not hold the close (``ctem_old_reading.judge``).
LEFT_ASIDE = "left_aside"
#: The evidence written on the closed members and the resolved case.
EVIDENCE = "no member affected"
#: Most open patch cases one pass reads.
PASS_BATCH = 200
#: The resolution of such a case.
RESOLUTION = "not_relevant"
#: How the history line of a held close starts (#6661).
HELD = "no member affected, not closed"
#: What still holds the close (#6661).
HELD_AFFECTED = "the scoping says proven affected and not every member is read on the fix since"
HELD_UNSETTLED = (
    "the scoping is below the relevance bar but not settled, and its open question is not known to be about "
    "members read since"
)
HELD_CHECK = "a check proved the exposure and not every member is read on the fix since"


@dataclass(frozen=True)
class Verdict:
    """What one member of a patch case is, and the line that says why."""

    name: str
    verdict: str
    line: str
    asset_id: str = ""
    #: Whether the inventory reads every product of the case on the fix, and since when at the latest.
    on_fix: bool = False
    read_at: datetime | None = None
    #: When its sources last said the case product's finding fixed, none of them holding it open (#6749).
    source_fixed_at: datetime | None = None
    #: The Windows builds the inventory reads, and the newest date of its readings (#6749).
    builds: tuple[str, ...] = ()
    newest_at: datetime | None = None
    #: The other names the case gives it (#6688).
    aliases: tuple[str, ...] = ()
    #: Exposed only because the inventory lists no software on it (#6772): unknown, not proven.
    never_read: bool = False
    #: Not affected only because the inventory reads no product of the case on it, and what proves that one it listed
    #: was removed (#6862, asked of an accepted case alone).
    not_seen: bool = False
    removed: str = ""
    #: Exposed only by the version its own signal reports, and when a signal last reported it (#6862).
    by_signal: bool = False
    reported_at: datetime | None = None


def _aware(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, str) and value:
        try:
            return _aware(datetime.fromisoformat(value))
        except ValueError:
            return None
    return None


def member_verdict(
    row: Mapping[str, Any],
    *,
    now: datetime,
    stale_days: int,
    seen: Mapping[str, tuple[str, datetime]] | None = None,
    live: Iterable[str] = (),
    signal_id: str = "",
) -> Verdict:
    """The verdict of one affected-asset *row* of a patch case read by :func:`read_case_rows` (pure).

    *seen* maps an asset id to the source and time that saw it last, *live* holds the asset ids
    a live record of the same device keeps (#5625).
    """
    from app.services.ctem_case_versions import system_reading

    name = str(row.get("name") or "")
    asset_id = str(row.get("asset_id") or "")
    last = (seen or {}).get(asset_id)
    days = (now - last[1]).days if last else None
    seen_text = f"last seen {last[1]:%Y-%m-%d} by {last[0]} ({days} days)" if last else "last seen unknown"
    tail = f"; signal {signal_id}" if signal_id else ""
    # #6705: a name several assets carry, read on the fix on every one of them.
    every_one = bool(row.get("ambiguous")) and not asset_id and row.get("status") == "fixed"
    if not every_one and (not asset_id or not row.get("in_inventory")):
        return Verdict(name, EXPOSED, f"{name}: exposed, not held by the inventory{tail}")
    # #6302: a source that still reports the finding open on the asset outweighs every inventory read.
    open_at = str(row.get("open_at_source") or "")
    if open_at:
        return Verdict(name, EXPOSED, f"{name}: exposed, finding open at {open_at}{tail}", asset_id)
    if every_one:
        # No date: the last contact of each asset is not read here, so it never answers a hold of the close.
        line = f"{name}: not affected, every inventory asset of this name is on the fix{tail}"
        return Verdict(name, NOT_AFFECTED, line, on_fix=True)
    signal_version = str(row.get("signal_version") or "")
    # #6264: "product not seen" is the inventory's read only; a member whose own signal reports the
    # product running is exposed, never not affected (the disagreement counts as doubt).
    if row.get("apart_reason") == "product_not_seen" and not signal_version:
        line = f"{name}: not affected, product not seen; {seen_text}{tail}"
        return Verdict(name, NOT_AFFECTED, line, asset_id, not_seen=True)
    status = row.get("status")
    if status == "fixed":
        line = f"{name}: not affected, on the fix; {seen_text}{tail}"
        # #6721: a reading dated by its sync says nothing newer than the device's last contact, as in the case's table.
        read_at, contact = _aware(row.get("products_read_at")), _aware(row.get("contact_at"))
        if read_at and contact:
            read_at = min(read_at, contact)
        # #6749: a source's word on a device silent since says nothing newer either.
        source_fixed = _aware(row.get("source_fixed_at"))
        if source_fixed and contact:
            source_fixed = min(source_fixed, contact)
        newest = _aware((row.get("version_reading") or {}).get("synced_at"))
        if newest and contact:
            newest = min(newest, contact)
        builds = tuple(b for v in row.get("versions") or () if (b := system_reading(v)[1]))
        return Verdict(name, NOT_AFFECTED, line, asset_id, True, read_at, source_fixed, builds, newest)
    # #6721: the device runs a system build the case holds no fix for. Its source's word alone never settles it: only
    # a build above the one the finding was closed on does (the rule of the case's table, ``moved_past``).
    if row.get("moved_past") and not row.get("affected_no_fix"):
        line = f"{name}: not affected, runs a build above the one its source closed the finding on; {seen_text}{tail}"
        return Verdict(name, NOT_AFFECTED, line, asset_id)
    # #6688: every finding of the member is on a record its EDR replaced, and the current one settles it. #6757: never
    # while a product the gate proved affected has no fix on the case.
    settled = row.get("settled_by_current") if not (build_gap(row) or row.get("affected_no_fix")) else None
    if settled and status != "below_fixed":
        line = f"{name}: not affected, {settled[0]} no longer finds it on the current record; {seen_text}{tail}"
        return Verdict(name, NOT_AFFECTED, line, asset_id, True, _aware(settled[1]))
    old = row.get("old_reading") if status == "below_fixed" else None
    if old and not old["holds_close"] and not signal_version:
        return Verdict(name, LEFT_ASIDE, f"{name}: {old_reading.reason(old)}; {seen_text}", asset_id)
    # #6143: a running version the member's own signal reports is a version reading.
    unread = not status and not row.get("version_reading") and not signal_version
    limit = now - timedelta(days=stale_days)
    if unread and last is not None and last[1] < limit and asset_id not in set(live):
        return Verdict(name, STALE, f"{name}: stale past {stale_days} days, {seen_text}{tail}")
    never_read = unread and row.get("unread_reason") == "no_software_listed"
    unknown = "no software listed in the inventory" if never_read else "version not read"
    read = status or (f"version {signal_version} read by its signal" if signal_version else unknown)
    if old:  # judged exposed here, so the case waits for it whatever the reading alone says
        read = old_reading.reason({**old, "holds_close": True})
    by_signal = bool(signal_version) and not status and not row.get("affected_no_fix")
    line = f"{name}: exposed ({read}){tail}"
    return Verdict(name, EXPOSED, line, asset_id, never_read=never_read, by_signal=by_signal)


def build_gap(row: Mapping[str, Any]) -> bool:
    """Whether a build places the member's system and no fix of the case is on its line (pure, #6721)."""
    from app.services.ctem_case_versions import placed_by_build

    return row.get("status") == "not_comparable" and any(placed_by_build(v) for v in row.get("versions") or ())


def unweighed_hosts(events: Iterable[Any], verdicts: Iterable[Verdict]) -> list[str]:
    """The hosts an open evidence request of the case asks about that no member verdict weighed (#6306, pure).

    *events* are the case's ``evidence_request`` events. A case whose decision waits on a fact about such a
    host is never resolved on its members alone: the pass keeps it open and names the host.
    """
    from app.services.ctem_case_assets import asset_key, decision_hosts
    from app.services.ctem_gate_order import open_evidence_requests

    events = list(events)
    pending = {" ".join(w.lower().split()) for w in open_evidence_requests(events)}
    if not pending:
        return []
    still_open = [e for e in events if " ".join(str(getattr(e, "reason", "") or "").lower().split()) in pending]
    # #6723: a device left aside answers no question about it.
    weighed = {asset_key(n) for v in verdicts if v.verdict != LEFT_ASIDE for n in (v.name, *v.aliases)}
    return [h for h in decision_hosts(still_open) if asset_key(h) not in weighed]


def _newer(read: datetime | None, bound: datetime) -> bool:
    return read is not None and read > bound


def question_answered(rows: list[Any], since: datetime, read: Mapping[str, datetime | None]) -> bool:
    """Whether what an unsettled scoping of *since* left open is about members read since alone (#6661, pure).

    *rows* are the case's events, *read* when each member was last read, by asset key. The record says which
    hosts the question is about only when evidence requests asked since name them all, no source was recorded
    unreadable with the verdict and no decision was left without an answer. Otherwise it is not answered.
    """
    from app.services import ctem_cases_view as view
    from app.services.ctem_case_assets import asset_key, hosts_asked
    from app.services.ctem_case_scoping_origin import event_time
    from app.services.ctem_gate_answer import WITHDRAWN

    gates: dict[str, str] = {}
    for row in rows:
        # A wait the platform ended (a close, a withdrawn card) got no answer.
        if row.kind == "gate" and row.to_value != WITHDRAWN:
            gates[str(row.from_value)] = str(row.to_value)
    if "waited" in gates.values() or (view.exposure_read_of(rows) or {}).get("unreadable"):
        return False
    asked = [r for r in rows if r.kind == "evidence_request" and r.to_value != "answered" and event_time(r) >= since]
    for request in asked:
        hosts = hosts_asked(request)
        if hosts is None or not all(_newer(read.get(asset_key(h)), event_time(request)) for h in hosts):
            return False
    return bool(asked)


async def _read_times(db: AsyncSession, case: Any, verdicts: list[Verdict]) -> dict[str, datetime | None]:
    """By asset key, when the inventory read behind each not affected member was made (#6661).

    A member on the fix carries its product reading's date. An operating system build has none: its date is the
    last time the record that gave the build saw the device (``ctem_case_versions.build_record``, the date the case's
    table shows). A product not seen is dated by the asset's software reading.
    """
    from app.models.organization_asset import OrganizationAsset as Asset
    from app.models.organization_asset import OrganizationAssetSource as Src
    from app.services import ctem_case_versions as versions
    from app.services.ctem_case_assets import asset_key
    from app.services.ctem_case_gate_products import software_read_at

    settled = [v for v in verdicts if v.verdict == NOT_AFFECTED and v.asset_id]
    builds: dict[str, datetime] = {}
    undated = [uuid.UUID(v.asset_id) for v in settled if v.on_fix and v.read_at is None]
    if undated and versions.os_product_fixes(versions.patch_products(case)):
        found = await db.execute(
            select(Asset.id, Src.last_seen_at).join(Src, versions.build_record()).where(Asset.id.in_(undated))
        )
        builds = {str(asset_id): at for asset_id, seen in found.all() if (at := _aware(seen)) is not None}
    unseen = await software_read_at(db, case.organization_id, [v.asset_id for v in settled if not v.on_fix])
    return {
        asset_key(name): (v.read_at or builds.get(v.asset_id)) if v.on_fix else unseen.get(v.asset_id)
        for v in settled
        for name in (*v.aliases, v.name)
    }


async def close_hold(
    db: AsyncSession, case: Any, rows: list[Any], verdicts: list[Verdict], *, now: datetime
) -> str | None:
    """What holds the not-relevant close of a *case* no member of which is exposed, ``None`` when nothing does (#6661).

    The holds are those of an agent's close (``ctem_not_relevant_close.holds_of``) on the case's events *rows*,
    oldest first. This pass has a read an agent's word does not: each member's inventory state. A person's
    decision that chose this close on the current facts lifts them, as it does an agent's.
    """
    from app.services import ctem_case_loop as loop
    from app.services import ctem_not_relevant_close as not_relevant
    from app.services.ctem_case_asset_table import _device_build
    from app.services.ctem_case_assets import asset_key
    from app.services.ctem_close_decision import not_relevant_answer
    from app.services.ctem_fixed_version import compare_versions
    from app.services.ctem_version_match import validated_versions

    found = not_relevant.holds_of(case, rows, now=now)
    if not found:
        return None
    # #6723: what holds the close is weighed on the case's members, never on a device left aside.
    verdicts = [v for v in verdicts if v.verdict != LEFT_ASIDE]
    read = await _read_times(db, case, verdicts)
    # #6749: the version the newest check read on each member. The case's table compares that check with the date of
    # the inventory's reading itself, so the pass does too: a build with no date never answers it.
    checked: dict[str, dict[str, Any]] = {}
    for row in validated_versions(getattr(case, "validations", None)):
        if row["asset"]:
            checked.setdefault(asset_key(row["asset"]), row)

    def fixed_since(bound: datetime) -> bool:
        # #6862: a product proven removed is as gone as a fixed one.
        return all((v.on_fix or v.removed) and _newer(read.get(asset_key(v.name)), bound) for v in verdicts)

    def answered(v: Verdict, bound: datetime) -> bool:
        """Whether *v* is on the fix and read, or reported fixed by its source, since the check of *bound*."""
        check = next((checked[k] for n in (v.name, *v.aliases) if (k := asset_key(n)) in checked), None)
        at = read.get(asset_key(v.name)) if check is None else v.read_at
        # A Windows build above the one checked came after it: a device never goes back to a lower one.
        build = _device_build(check["version"], check.get("product")) if check else None
        higher = build is not None and bool(v.builds) and all(compare_versions(b, build) == 1 for b in v.builds)
        return v.on_fix and (
            _newer(at, bound) or _newer(v.source_fixed_at, bound) or (higher and _newer(v.newest_at, bound))
        )

    affected = (not_relevant.scoping_of(rows) or {}).get("verdict") == loop.SCOPING_AFFECTED
    left: list[tuple[str, datetime]] = []
    for hold in found:
        if hold.fact == not_relevant.CHECK_FACT:
            since = max(hold.since, hold.proven_at or hold.since)
            if not all(answered(v, since) for v in verdicts):
                left.append((HELD_CHECK, hold.since))
        elif affected:
            if not fixed_since(hold.since):
                left.append((HELD_AFFECTED, hold.since))
        elif not question_answered(rows, hold.since, read):
            left.append((HELD_UNSETTLED, hold.since))
    if not left:
        return None
    closes, answer = await not_relevant_answer(db, case, history=rows)
    if closes and answer is not None and answer.at >= max(since for _why, since in left):
        return None
    return "; ".join(why for why, _since in left)


async def _note_held(db: AsyncSession, case: CtemCase, why: str, *, now: datetime) -> None:
    """One history line per reason that holds the close, never one per sweep (#6661)."""
    from app.services import ctem_case_loop as loop
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR

    text = f"{HELD}: {why}"
    known = await db.execute(
        select(CtemCaseEvent.id)
        .where(CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind == "note", CtemCaseEvent.reason == text)
        .limit(1)
    )
    if known.first() is None:
        db.add(loop._event(case.id, SYSTEM_ACTOR, "note", now, reason=text))


def settles(verdicts: list[Verdict]) -> bool:
    """Whether a case with these member verdicts has nothing left to fix (pure): one member at least, none exposed.

    A device left aside (#6723) is no member: alone, it settles nothing.
    """
    members = [v for v in verdicts if v.verdict != LEFT_ASIDE]
    return bool(members) and all(v.verdict in (NOT_AFFECTED, STALE) for v in members)


async def _last_seen(db: AsyncSession, asset_ids: list[str]) -> dict[str, tuple[str, datetime]]:
    """Per asset id, the source and time any source saw it last."""
    from app.models.organization_asset import OrganizationAssetSource as Src

    ids: list[uuid.UUID] = []
    for value in asset_ids:
        try:
            ids.append(uuid.UUID(value))
        except ValueError:
            continue
    if not ids:
        return {}
    rows = await db.execute(
        select(Src.asset_id, Src.source, func.max(Src.last_seen_at))
        .where(Src.asset_id.in_(list(dict.fromkeys(ids))))
        .group_by(Src.asset_id, Src.source)
    )
    out: dict[str, tuple[str, datetime]] = {}
    for asset_id, source, at in rows.all():
        stamp = _aware(at)
        if stamp is None:
            continue
        best = out.get(str(asset_id))
        if best is None or stamp > best[1]:
            out[str(asset_id)] = (str(source or ""), stamp)
    return out


async def _live_assets(
    db: AsyncSession, organization_id: uuid.UUID, asset_ids: list[str], *, since: datetime
) -> set[str]:
    """The *asset_ids* a record of the same device id, seen since *since*, keeps live (#5625)."""
    from app.models.organization_asset import OrganizationAssetSource as Src
    from app.services.ctem.assets import live_devices

    ids: list[uuid.UUID] = []
    for value in asset_ids:
        try:
            ids.append(uuid.UUID(value))
        except ValueError:
            continue
    if not ids:
        return set()
    sources = list((await db.execute(select(Src).where(Src.asset_id.in_(ids)))).scalars().all())
    live = await live_devices.live_devices(db, organization_id, sources, since=since)
    if not live:
        return set()
    return {str(s.asset_id) for s in sources if live_devices.live_twin(s, live, since) is not None}


async def _read_members(db: AsyncSession, case: Any, named: SignalNames) -> dict[str, Any]:
    """The inventory's answer on the members of a patch case, ready for ``ctem_case_versions.set_apart_unaffected``."""
    from app.services import ctem_case_assets as case_assets
    from app.services import ctem_case_versions as versions

    answer = await versions.assets_for_case(db, case, named.issues())
    rows = answer.get("assets") or []
    await case_assets.resolve_named_rows(
        db,
        getattr(case, "organization_id", None),
        rows,
        # #6688: resolved as the case page resolves them (#5987), so both judge the same device.
        device_ids=await case_assets.case_device_ids(db, getattr(case, "id", None)),
    )
    case_assets.mark_inventory_rows(rows)
    # #6772: nor is one the inventory lists no software on.
    await versions.mark_software_known(db, case, answer)
    return answer


async def set_apart_members(db: AsyncSession, case: Any, signals: list[Any]) -> list[str] | None:
    """The inventory names of the members the table of a patch case sets apart (#7056), the "set apart" note's list.

    One rule for the table and the note: ``ctem_case_versions.set_apart_unaffected`` with the versions *signals* report,
    then the case's table, where a finding still open keeps its device affected. ``None`` when the case names no asset
    or when a read is not whole: the note then says nothing, never a device the next read takes back. Raises when the
    devices of the signals cannot be told.
    """
    from app.models.organization_asset import OrganizationAsset
    from app.services import ctem_case_asset_table as asset_table
    from app.services import ctem_case_versions as versions

    named = await _names_of(db, case, signals)
    if not named.issues():
        return None
    answer = await _read_members(db, case, named)
    if not versions.set_apart_is_whole(answer):
        return None
    versions.set_apart_unaffected(answer, versions.signal_versions_of(signals, named))
    apart = {
        str(row["asset_id"]): str(row["name"])
        for row in answer.get("assets") or ()
        if row.get("apart_reason") == versions.APART_PRODUCT_NOT_SEEN
    }
    if not apart:
        return []
    table = (await asset_table.read(db, case, answer))["asset_table"]
    if table["findings_unread"]:
        return None
    for row in table["rows"]:
        if row["apart_reason"] != versions.APART_PRODUCT_NOT_SEEN:
            apart.pop(str(row["asset_id"]), None)
    asset = OrganizationAsset
    shown = await db.execute(select(asset.id, asset.name).where(asset.id.in_([uuid.UUID(a) for a in apart])))
    apart |= {str(asset_id): str(name) for asset_id, name in shown.all() if name}
    return sorted(apart.values())


async def read_case_rows(
    db: AsyncSession, case: Any, signals: list[Any], named: SignalNames | None = None
) -> list[dict[str, Any]]:
    """The affected-asset rows of a patch case as its page reads them, from its open signals (#4331 path).

    #6688: *named* are the names of the signals, a device its source names by id under its own name.
    """
    from app.services import ctem_case_versions as versions

    named = named or await _names_of(db, case, signals)
    if not named.issues():
        return []
    answer = await _read_members(db, case, named)
    # #6264: a member whose own signal reports a running version is never set apart.
    versions.set_apart_unaffected(answer, versions.signal_versions_of(signals, named))
    if int(answer.get("more_assets") or 0):
        # Rows past the cap are not read: one of them could be exposed.
        return [*answer["assets"], {"name": "more assets than read", "in_inventory": False}]
    return list(answer.get("assets") or [])


async def _names_of(db: AsyncSession, case: Any, signals: list[Any]) -> SignalNames:
    """The names of the case's *signals* (#6688, #6773); raises when a device cannot be told: nothing closes on a guess."""
    from app.services.ctem_case_signal_devices import signal_names

    return await signal_names(db, getattr(case, "organization_id", None), signals, strict=True, former=True)


def _given(signal: Any, named: SignalNames | None) -> Iterable[str]:
    """The names *signal* gives its case, as *named* when the devices were read."""
    from app.services.ctem.assets.signal_assets import case_signal_asset_names

    return case_signal_asset_names(signal) if named is None else named.of(signal)


def _signal_sightings(
    signals: list[Any], named: SignalNames | None = None
) -> dict[str, tuple[str, datetime | None, str]]:
    """Per asset key, the newest sighting the case's own signals give it (#6143, pure).

    ``(provider, newest observed_at / last_seen_at, running version)``: a signal that names a device
    proves its source saw that device then, whatever the inventory sync last wrote.
    """
    from app.services.ctem.assets.signal_facts import signal_running_version
    from app.services.ctem_case_assets import asset_key

    out: dict[str, tuple[str, datetime | None, str]] = {}
    for signal in signals:
        stamps = [
            s
            for s in (_aware(getattr(signal, "observed_at", None)), _aware(getattr(signal, "last_seen_at", None)))
            if s is not None
        ]
        at = max(stamps) if stamps else None
        version = signal_running_version(getattr(signal, "evidence", None)) or ""
        provider = str(getattr(signal, "source_provider", "") or "")
        for name in _given(signal, named):
            key = asset_key(name)
            best = out.get(key)
            if best is None:
                out[key] = (provider, at, version)
                continue
            newer = at is not None and (best[1] is None or at > best[1])
            out[key] = (provider if newer else best[0], at if newer else best[1], best[2] or version)
    return out


def fold_sightings(
    rows: list[dict[str, Any]],
    seen: dict[str, tuple[str, datetime]],
    sightings: Mapping[str, tuple[str, datetime | None, str]],
) -> list[dict[str, Any]]:
    """The *rows* with their signal's running version; *seen* takes the newest of inventory and signal reads (#6143)."""
    from app.services.ctem_case_assets import asset_key

    out: list[dict[str, Any]] = []
    for row in rows:
        sighting = sightings.get(asset_key(row.get("name")))
        if sighting is None:
            out.append(row)
            continue
        provider, at, version = sighting
        asset_id = str(row.get("asset_id") or "")
        if asset_id and at is not None:
            best = seen.get(asset_id)
            if best is None or at > best[1]:
                seen[asset_id] = (provider, at)
        out.append({**row, "signal_version": version} if version else row)
    return out


async def _open_at_source(
    db: AsyncSession,
    organization_id: Any,
    signals: list[Any],
    products: Any = (),
    named: SignalNames | None = None,
    flaw: Any = None,
) -> tuple[dict[str, str], dict[str, tuple[str, datetime | None]], dict[str, datetime]]:
    """#6302: per asset key, the source whose finding behind a case signal is still open there.

    The finding a signal came from (``source_provider``, ``source_external_id``) is read in the exposure
    findings store; an open one means the source reports the vulnerability on that device today.

    #6688: one on a replaced EDR record says what the current record makes of it, the rule of the case's table
    (``exposure_replaced_records``). The second answer is the assets whose every finding it settles, with the source
    and the date of its evidence. The third (#6749) is when a source last said the case product's finding fixed, on
    the assets no source holds one open on: the date the case's table reads (``_proof_at``).
    """
    from app.models.exposure_finding import UNFIXED_STATES
    from app.models.exposure_finding import ExposureFinding as F
    from app.services.ctem.assets.case_products import is_case_product
    from app.services.ctem_case_assets import asset_key
    from app.services.exposure_finding_issues import views
    from app.services.exposure_findings import of_signals
    from app.services.exposure_replaced_records import current_findings

    by_pair: dict[tuple[str, str], list[Any]] = {}
    for signal in signals:
        provider = str(getattr(signal, "source_provider", "") or "").lower()
        external = str(getattr(signal, "source_external_id", "") or "")
        if provider and external:
            by_pair.setdefault((provider, external), []).append(signal)
    if not by_pair or organization_id is None:
        return {}, {}, {}
    found = await db.execute(select(F).where(F.organization_id == organization_id, *of_signals(by_pair)))
    rows = views(found.scalars().all(), by_pair)
    out: dict[str, str] = {}
    settled: dict[str, tuple[str, datetime | None]] = {}
    unsettled: set[str] = set()
    fixed: dict[str, datetime] = {}
    labels = [product for product, _fix in products]
    for row, now in zip(rows, await current_findings(db, organization_id, rows, products, flaw), strict=True):
        provider = str(row.source_provider or "")
        named_as = {k: getattr(row, k, None) for k in ("software_vendor", "software_product", "installed_version")}
        closed_at = None
        if not now.open and is_case_product(named_as, labels):
            by_rule = now.judgement.at if now.judgement and now.judgement.settled else None
            # #6858: a source that ignored or deleted the finding never said it fixed.
            dropped = getattr(now.row, "state", None) in UNFIXED_STATES
            closed_at = _aware(by_rule or (None if dropped else getattr(now.row, "last_seen_at", None)))
        for signal in by_pair.get((provider.lower(), str(row.external_id)), ()):
            for name in map(asset_key, _given(signal, named)):
                if now.open:
                    out.setdefault(name, provider)
                if closed_at and (name not in fixed or closed_at > fixed[name]):
                    fixed[name] = closed_at
                if now.judgement is None or not now.judgement.settled:
                    unsettled.add(name)
                    continue
                at = now.judgement.at
                known = settled.get(name, (provider, at))[1]
                settled[name] = (provider, min(known, at) if known and at else None)
    return (
        out,
        {name: why for name, why in settled.items() if name not in unsettled},
        {name: at for name, at in fixed.items() if name not in out},
    )


async def _moved_past(
    db: AsyncSession, case: Any, signals: list[Any], rows: list[dict[str, Any]], named: SignalNames | None = None
) -> set[str]:
    """#6721: the asset keys of the members on a build line without a fix whose device left the closed build.

    The findings behind the member's own signals are read, only when a member is in that case
    (``ctem_version_verdict.moved_past``): the rule of the case's table, so the page and this pass agree. *named* are the
    names of the signals: a device that shares its name is read on its own findings (#6688).
    """
    from app.models.exposure_finding import UNFIXED_STATES
    from app.models.exposure_finding import ExposureFinding as F
    from app.services.ctem_case_assets import asset_key
    from app.services.ctem_case_versions import system_reading
    from app.services.ctem_version_verdict import moved_past
    from app.services.exposure_finding_issues import views
    from app.services.exposure_findings import of_signals

    builds = {
        asset_key(row.get("name")): [system_reading(v)[1] for v in row.get("versions") or () if system_reading(v)[0]]
        for row in rows
        if build_gap(row)
    }
    organization_id = getattr(case, "organization_id", None)
    if not builds or organization_id is None:
        return set()
    by_pair: dict[tuple[str, str], set[str]] = {}
    for signal in signals:
        provider, external = str(signal.source_provider or "").lower(), str(signal.source_external_id or "")
        if provider and external:
            by_pair.setdefault((provider, external), set()).update(map(asset_key, _given(signal, named)))
    if not by_pair:
        return set()
    found = await db.execute(select(F).where(F.organization_id == organization_id, *of_signals(by_pair)))
    closed: dict[str, list[str | None]] = {}
    still_open: set[str] = set()
    for row in views(found.scalars().all(), by_pair):
        if row.state in UNFIXED_STATES:
            continue  # #6858: ignored or deleted at its source, never closed on a build
        for name in by_pair.get((str(row.source_provider or "").lower(), str(row.external_id)), ()):
            closed.setdefault(name, []).append(row.installed_version)
            if row.state == "open":
                still_open.add(name)
    return {
        name
        for name, runs in builds.items()
        if runs and name not in still_open and all(moved_past(b, closed.get(name, ())) for b in runs)
    }


def fold_open_at_source(rows: list[dict[str, Any]], open_at: Mapping[str, str]) -> list[dict[str, Any]]:
    """#6302: the *rows* with ``open_at_source`` set where a source still reports the finding open (pure)."""
    from app.services.ctem_case_assets import asset_key

    return [
        {**row, "open_at_source": open_at[key]} if (key := asset_key(row.get("name"))) in open_at else row
        for row in rows
    ]


def _signal_of_name(signals: list[Any], named: SignalNames | None = None) -> dict[str, str]:
    from app.services.ctem_case_assets import asset_key

    out: dict[str, str] = {}
    for signal in signals:
        for name in _given(signal, named):
            out.setdefault(asset_key(name), str(signal.id))
    return out


async def decide_case(
    db: AsyncSession, case: Any, signals: list[Any], *, now: datetime, stale_days: int
) -> list[Verdict]:
    """The verdict of every member of a patch case (one per affected-asset row)."""
    from app.services.ctem_case_assets import asset_key
    from app.services.ctem_case_versions import flaw_of_case, patch_products

    named = await _names_of(db, case, signals)
    rows = await read_case_rows(db, case, signals, named)
    # #6723: how old each reading below the fix is, the rule of the case's table.
    await old_reading.mark(db, case, rows, now=now, stale_days=stale_days)
    ids = [str(r["asset_id"]) for r in rows if r.get("asset_id")]
    seen = await _last_seen(db, ids)
    contacts = {asset_id: at for asset_id, (_source, at) in seen.items()}
    # #6143: the member's own signal is a sighting and its running version a reading; a stalled
    # inventory sync never makes a device its source reported today look stale.
    rows = fold_sightings(rows, seen, _signal_sightings(signals, named))
    open_at, settled, source_fixed = await _open_at_source(
        db,
        getattr(case, "organization_id", None),
        signals,
        patch_products(case),
        named,
        await flaw_of_case(db, case),
    )
    rows = fold_open_at_source(rows, open_at)
    moved = await _moved_past(db, case, signals, rows, named)
    rows = [
        {
            **r,
            "settled_by_current": settled.get(key),
            "moved_past": key in moved,
            "source_fixed_at": source_fixed.get(key),
            "contact_at": contacts.get(str(r.get("asset_id") or "")),
        }
        for r in rows
        for key in (asset_key(r.get("name")),)
    ]
    limit = now - timedelta(days=stale_days)
    old = [a for a in ids if a in seen and seen[a][1] < limit]
    live = await _live_assets(db, case.organization_id, old, since=limit) if old else set()
    by_name = _signal_of_name(signals, named)
    verdicts = [
        member_verdict(
            r, now=now, stale_days=stale_days, seen=seen, live=live, signal_id=by_name.get(asset_key(r.get("name")), "")
        )
        for r in rows
    ]
    verdicts = [replace(v, aliases=tuple(r.get("aliases") or ())) for v, r in zip(verdicts, rows, strict=True)]
    return [*verdicts, *await _open_beside(db, case, rows)] if settles(verdicts) else verdicts


async def _open_beside(db: AsyncSession, case: Any, rows: list[dict[str, Any]]) -> list[Verdict]:
    """#6724: the devices no member names that a finding of the case is still open on, each exposed.

    The rows of the case's own table, so its closing line and this pass wait for the same devices. Findings that cannot
    be read hold the close: not read is never "not open".
    """
    from app.services import ctem_case_asset_table as table

    answer = (await table.read(db, case, {"assets": rows}))["asset_table"]
    if answer["findings_unread"]:
        return [Verdict("findings of the case", EXPOSED, "findings of the case: exposed, not read")]
    return [
        Verdict(r["name"], EXPOSED, f"{r['name']}: exposed, a finding of the case is open on it", r["asset_id"] or "")
        for r in answer["rows"]
        if r["added_by"] == table.ADDED_BY_FINDING and table.holds_close(r)
    ]


async def _stale_days(db: AsyncSession, organization_id: uuid.UUID, cache: dict[uuid.UUID, int]) -> int:
    from app.services.ctem.assets.live_devices import stale_after_days

    if organization_id not in cache:
        cache[organization_id] = await stale_after_days(db, organization_id)
    return cache[organization_id]


async def close_unaffected_patch_cases(
    db: AsyncSession,
    *,
    events: Any = None,
    now: datetime | None = None,
    deadline: float | None = None,
    run: PassRun | None = None,
) -> int:
    """Resolve the open patch cases no member of which is exposed (#5772); how many were resolved.

    The caller commits and publishes *events* (a ``ctem_case_loop.PendingEvents``). With *deadline*
    (a ``time.monotonic()`` value) the pass stops before the next case past it. The cases are read in
    id order, PASS_BATCH at a time, each batch after the last id read (as #4335 does for the retired
    close), so the cases a pass leaves open never hide the ones past the first batch. *run* (#6914) says
    after which case to start and is told where the pass stopped.
    """
    from app.services.ctem.core.deadline import past_deadline
    from app.services.ctem_sweep_round import PassRun, cases_left

    now = now or datetime.now(UTC)
    run = run or PassRun()
    resolved = 0
    cache: dict[uuid.UUID, int] = {}
    while True:
        cases = await _case_batch(db, run.after)
        for case in cases:
            if past_deadline(deadline):
                run.cut = True
                logger.info(
                    "CTEM unaffected close: the sweep reached its deadline; %d case(s) left wait for the next sweep",
                    await cases_left(db, _open_patch_cases(run.after), CtemCase.id),
                )
                return resolved
            # Read from here on, a failure included: a case that fails is met again at the next round.
            run.after = case.id
            try:
                async with db.begin_nested():
                    done = await _settle_case(db, case, events=events, now=now, cache=cache)
            except Exception:  # one case never stops the pass
                logger.warning("CTEM unaffected close of case %s failed", run.after, exc_info=True)
                continue
            resolved += 1 if done else 0
        if len(cases) < PASS_BATCH:
            return resolved


async def _case_batch(db: AsyncSession, after: uuid.UUID | None) -> list[CtemCase]:
    """One batch of :func:`_open_patch_cases`."""
    return list((await db.execute(_open_patch_cases(after).limit(PASS_BATCH))).scalars().all())


def _open_patch_cases(after: uuid.UUID | None) -> Select[tuple[CtemCase]]:
    """The open non-demo patch cases, in id order after *after*."""
    query = select(CtemCase).where(
        CtemCase.remediation_kind == "patch",
        # #6841: an accepted risk too, on a stricter proof (:func:`_accepted_hold`).
        CtemCase.state.in_((*OPEN_STATES, "accepted_risk")),
        CtemCase.demo.is_(False),
        CtemCase.validation_plan.is_(False),
    )
    if after is not None:
        query = query.where(CtemCase.id > after)
    return query.order_by(CtemCase.id)


async def case_history(db: AsyncSession, case_id: uuid.UUID) -> list[CtemCaseEvent]:
    """The events of a case :func:`close_hold` and :func:`unweighed_hosts` read, oldest first."""
    from app.services import ctem_case_loop as loop
    from app.services.ctem_case_scoping_origin import event_time

    kinds = ("note", loop.RELEVANCE_KIND, loop.EXPOSURE_READ_KIND, "gate", "validation", "evidence_request")
    query = select(CtemCaseEvent).where(CtemCaseEvent.case_id == case_id, CtemCaseEvent.kind.in_(kinds))
    return sorted((await db.execute(query)).scalars().all(), key=event_time)


async def _accepted_hold(db: AsyncSession, case: CtemCase, verdicts: list[Verdict], *, now: datetime) -> str | None:
    """What keeps an accepted *case* no member of which is exposed (#6841), ``None`` when the fix is proven.

    Every device must be read whole after the acceptance, and seen by a source since: a stale device, one its source
    no longer returns, or a reading older than the decision says nothing of the fix. A product not seen says nothing
    either unless a source listed it there before (#6862, :mod:`app.services.ctem_accepted_presence`).
    """
    from app.services import ctem_accepted_risk_fixed as fixed
    from app.services.ctem_case_assets import asset_key

    since = _aware(case.state_since)
    if since is None or any(v.verdict != NOT_AFFECTED or not v.asset_id for v in verdicts):
        return "a device is not proven fixed"
    if unproven := next((v.name for v in verdicts if v.not_seen and not v.removed), None):
        return f"no source that listed the product on {unproven} was read without it since"
    read = await _read_times(db, case, verdicts)
    seen = await _last_seen(db, [v.asset_id for v in verdicts])
    for v in verdicts:
        contact = seen.get(v.asset_id)
        bound = max(since, v.reported_at or since)
        if not _newer(read.get(asset_key(v.name)), bound) or contact is None or not _newer(contact[1], bound):
            return f"{v.name} was not read since the risk was accepted"
    return await fixed.left_open(db, case, now=now, checked=True) or await fixed.unproven_closes(db, case)


async def _settle_case(
    db: AsyncSession, case: CtemCase, *, events: Any, now: datetime, cache: dict[uuid.UUID, int]
) -> bool:
    from app.services import ctem_accepted_presence as presence
    from app.services import ctem_case_asset_retire as retire
    from app.services import ctem_case_loop as loop
    from app.services import ctem_case_side_findings as side
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem.signals.case_link import SIGNAL_SOURCE
    from app.services.ctem_case_rescope import clip_at_word

    members = list(
        (await db.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == case.id, CtemCaseIssue.open.is_(True))))
        .scalars()
        .all()
    )
    if not members or any(m.source != SIGNAL_SOURCE for m in members):
        return False
    ids: list[uuid.UUID] = []
    for member in members:
        try:
            ids.append(uuid.UUID(member.external_id))
        except ValueError:
            return False
    signals = list((await db.execute(select(CtemSignal).where(CtemSignal.id.in_(ids)))).scalars().all())
    if len(signals) != len(members):
        return False
    stale_days = await _stale_days(db, case.organization_id, cache)
    verdicts = await decide_case(db, case, signals, now=now, stale_days=stale_days)
    accepted = case.state == "accepted_risk"
    if accepted:
        verdicts = await presence.weigh(db, case, verdicts, signals, now=now)
        if settles(verdicts) and any(v.by_signal for v in verdicts):
            verdicts += await _open_beside(db, case, await read_case_rows(db, case, signals))
    if not settles(verdicts):
        return False
    if accepted and (why := await _accepted_hold(db, case, verdicts, now=now)):
        logger.info("CTEM case %s stays accepted: %s", case.id, why)
        return False
    rows = await case_history(db, case.id)
    # #6306: an open evidence request about a host outside the members keeps the case open.
    if hosts := unweighed_hosts([e for e in rows if e.kind == "evidence_request"], verdicts):
        logger.info("CTEM case %s stays open: an evidence request about %s is unanswered", case.id, ", ".join(hosts))
        return False
    if why := await close_hold(db, case, rows, verdicts, now=now):
        logger.info("CTEM case %s stays open: %s", case.id, why)
        if not accepted:
            await _note_held(db, case, why, now=now)
        return False
    if await retire._preconditions_owed(db, case.id):
        return False
    lines = [v.line for v in verdicts]
    aside = sum(v.verdict == LEFT_ASIDE for v in verdicts)
    reason = clip_at_word(
        f"{EVIDENCE}: {sum(v.verdict == NOT_AFFECTED for v in verdicts)} not affected, "
        f"{sum(v.verdict == STALE for v in verdicts)} stale past {stale_days} days"
        # #6723: said on the close: these devices were never read on the fix.
        + (f", {aside} last read below the fix and no longer returned by their source" if aside else ""),
        300,
    )
    evidence = clip_at_word(f"{reason}; read {now:%Y-%m-%dT%H:%M:%SZ}: " + "; ".join(lines), 4000)
    held = await retire._gate_holds(db, case)
    if held and any(v.verdict in (STALE, LEFT_ASIDE) for v in verdicts):
        # #3802: a staleness inference never bypasses a gate that waits for a person: the close is proposed.
        await retire.propose_close(db, case, reason=reason, evidence=EVIDENCE, resolution=RESOLUTION, now=now)
        return False
    locked = await loop.locked_case(db, case.id)
    if locked is None or locked.validation_plan:
        return False
    if locked.state not in OPEN_STATES and not (accepted and locked.state == "accepted_risk"):
        return False
    recorded: list[Any] = []
    unrecorded = await side.record_pending_before_close(db, locked, actor=SYSTEM_ACTOR, now=now, pending=recorded)
    side.merge_pending(events, recorded)
    if unrecorded and accepted:
        return False  # #6841: an accepted risk files no card; the next sweep tries again.
    if unrecorded:
        await retire.propose_close(
            db,
            locked,
            reason=f"{side.held_close_message(unrecorded)}; {reason}"[:300],
            evidence=EVIDENCE,
            resolution=RESOLUTION,
            now=now,
        )
        return False
    for member in members:
        member.open = False
        db.add(
            loop._event(
                locked.id,
                SYSTEM_ACTOR,
                "issue_closed",
                now,
                issue=f"{SIGNAL_SOURCE}:{member.external_id}",
                evidence=EVIDENCE,
                reason=reason,
            )
        )
    db.add(loop._transition(locked, "resolved", now, reason=reason, evidence=evidence))
    locked.resolution_kind = RESOLUTION
    if accepted:
        from app.services.ctem_accepted_risk_fixed import end_entry

        await end_entry(db, locked, actor=SYSTEM_ACTOR, at=now, evidence=evidence)
    cancelled = await retire._cancel_decisions(db, locked, evidence=evidence[:1000], subject=reason, now=now)
    logger.info("CTEM case %s resolved: %s, %d decision(s) cancelled", locked.id, reason, cancelled)
    if events is not None:
        events.add(
            loop.CASE_RESOLVED,
            loop.case_data(locked),
            loop._event_id(loop.CASE_RESOLVED, locked, f"unaffected:{now.isoformat()}"),
        )
        events.verticals.add(locked.vertical)
        events.frame(locked, "state", now)
    return True
