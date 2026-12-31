# SPDX-License-Identifier: Apache-2.0

"""What the case's own checks say about each of its assets (#6581, pure).

A case with no version to reach (an exposed port, a control to restore, a leaked credential) is proven and
closed by the validations recorded on it, never by an installed version. :func:`check_of` reads them for one
asset and answers the newest entry that speaks for it, as ``ctem_case_asset_table`` draws it and as
``ctem_case_consistency`` checks it. Nothing here moves a case: ``validation_record.record_validation`` does.

The rules, each one the counterpart of what the entry did to the case:

- *What counts* (:func:`reading_of`). A pass counts unless ``conclusive`` is false, a missing value included
  (a source closing its finding), exactly as it resolves the case. A pass of a mitigation is ``mitigated``,
  never fixed. A failure counts under the same rule, but a failed detection or behaviour test proves the
  exposure only where the control itself is the remediation (:data:`TEST_KINDS`); elsewhere it is
  ``test_failed``: it proves nothing open and unsettles an earlier pass. Pending and inconclusive entries
  never count.
- *Which assets* (:func:`covers`). The assets the entry names, only those. With no name, the whole case when
  the entry ran on the case's assets (or states no scope: a source close) and its count is not lower than
  the case's; a sample, a group or a lower count says nothing about any row. A failure over several assets
  that names none is ``unnamed``: at least one is exposed, no row is told to be the one.
- *Which is newest* (:func:`check_of`). The evidence's own time (``observed_at``, else ``at``) decides, so an
  old observation recorded late never hides a newer one; at the same time (or the same day when one side only
  carries a day) the entry written last wins, as it does for the case state.
- *A pass that closed nothing* (#7279). One that left a device out while it was still exposed is kept with these
  devices (:data:`LEFT_OPEN`): it speaks for the ones it names, never for the whole case.
- *A pass the case was reopened after* (#7343) says nothing of a device the reopening is about
  (``core.reopened_proof``).

Which devices the checks put on the case (#7484) is one rule too, :func:`proven_devices`: every reader of the devices of
a case (its table, its counts, its ticket, its title, its owner, what a pass left out) asks it.

A patch or upgrade case is read from versions, but a check that proves the software was removed has no version to
give: :func:`clearing_check` (#6839) reads that one pass with the same rules, and asks more of its coverage.
"""

from __future__ import annotations

import sys
from collections.abc import Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any

from app.services.ctem.core import check_results, reopened_proof
from app.services.ctem.core.reopened_proof import name_key

#: The remediation kinds no version ever closes: their rows are read from the checks, a product label or not.
CHECK_KINDS: frozenset[str] = frozenset(
    {
        "close_exposure",
        "restore_control",
        "restore_coverage",
        "migrate_cryptography",
        "rotate_credential",
        "decommission",
        "supplier_action",
    }
)
#: The kinds whose remediation IS the control: a failed detection or behaviour test proves the gap itself.
TEST_KINDS: frozenset[str] = frozenset({"restore_control", "restore_coverage"})

#: What the newest entry says of an asset.
FAILED = "failed"
UNNAMED = "unnamed"
TEST_FAILED = "test_failed"
PASSED = "passed"
NOT_EXPOSED = "not_exposed"
MITIGATED = "mitigated"
#: The readings that say the asset needs nothing more, or nothing more than watching.
CLEARED: frozenset[str] = frozenset({PASSED, NOT_EXPOSED, MITIGATED})

#: #7279: the devices a pass left out, and the devices it named that its stored rows lost.
LEFT_OPEN = "left_open"
CHECKED_ASSETS = "checked_assets"


def assets_of_table(table: Mapping[str, Any]) -> int:
    """How many assets a check of the whole case must cover: every row of its asset *table* but the joined ones."""
    counts = ("member_count", "finding_only_count", "validation_only_count")
    return sum(int(table.get(c) or 0) for c in counts) + int((table.get("ids_only") or {}).get("count") or 0)


def _time(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=UTC)


def is_before(left: Any, right: Any) -> bool:
    """Whether ISO time *left* is strictly before *right*; an unknown side never is.

    A time at midnight sharp is a day alone (``observed_at`` accepts one): the two are then compared by day.
    """
    a, b = _time(left), _time(right)
    if a is None or b is None:
        return False
    a, b = a.astimezone(UTC), b.astimezone(UTC)
    if any((t.hour, t.minute, t.second, t.microsecond) == (0, 0, 0, 0) for t in (a, b)):
        return a.date() < b.date()
    return a < b


def led_by_checks(kind: Any, *, versioned: bool) -> bool:
    """Whether the rows of a case of *kind* are read from its checks.

    A patch or upgrade case never is, and a case of an unknown kind keeps the version rules. A kind no
    version closes always is, whatever product label it carries; any other kind (``manual``) only when it is
    not *versioned*: no fix known, no version read and no finding on any of its assets.
    """
    name = str(kind or "").strip()
    if not name or name in check_results.VERSION_REMEDIATIONS:
        return False
    return name in CHECK_KINDS or not versioned


def _is_test(entry: Mapping[str, Any]) -> bool:
    """Whether *entry* is a detection or behaviour test, by the rule ``record_validation`` types one with."""
    evidence = entry.get("evidence_type")
    if evidence:
        return bool(evidence == check_results.VALIDATION_EVIDENCE)
    return entry.get("conclusive") is not True and entry.get("kind") != check_results.RESCAN_KIND


def reading_of(entry: Mapping[str, Any], kind: Any) -> str | None:
    """What *entry* says of the assets it covers on a case of *kind*; ``None`` when it proves nothing."""
    if entry.get("conclusive") is False:
        return None
    result = entry.get("result")
    if result in check_results.PASSING_RESULTS:
        if entry.get("mitigation_only"):
            return MITIGATED
        return NOT_EXPOSED if result == "not_exposed" else PASSED
    if result != "failed":
        return None
    return TEST_FAILED if _is_test(entry) and str(kind or "") not in TEST_KINDS else FAILED


def proves_exposure(entry: Mapping[str, Any]) -> bool:
    """Whether *entry* failed and proves the exposure itself, whatever the kind of the case (#6646).

    A detection or behaviour test (``evidence_type`` ``validation``) says a control missed, never that the threat
    applies. An entry that states no type proves it when it is a provider's re-scan, a check its writer marked
    conclusive or found a weakness with, or one that ran against the host (``source_mode`` ``active``).
    """
    if entry.get("result") != "failed" or entry.get("conclusive") is False:
        return False
    evidence = entry.get("evidence_type")
    if evidence:
        return bool(evidence != check_results.VALIDATION_EVIDENCE)
    return (
        entry.get("kind") == check_results.RESCAN_KIND
        or entry.get("conclusive") is True
        or entry.get("weakness") is True
        or entry.get("source_mode") == check_results.ACTIVE_SOURCE
    )


def open_exposure(validations: Any) -> list[Mapping[str, Any]]:
    """The checks that proved the exposure since the last conclusive pass, first to newest; empty when none holds.

    The evidence's own time orders them, as in :func:`check_of`. A pass of a mitigation leaves the exposure there.
    """
    found: list[Mapping[str, Any]] = []
    newest: Any = None
    for entry in validations or ():
        if not isinstance(entry, Mapping):
            continue
        clears = check_results.passing(dict(entry)) and not entry.get("mitigation_only")
        at = entry.get("observed_at") or entry.get("at")
        if not (clears or proves_exposure(entry)) or is_before(at, newest):
            continue
        newest = at
        found = [] if clears else [*found, entry]
    return found


def own_date(entry: Mapping[str, Any]) -> Any:
    """The date of the evidence *entry* holds: when it was observed, else when it was written."""
    return entry.get("observed_at") or entry.get("at")


def named(entry: Mapping[str, Any]) -> tuple[set[str], set[str]]:
    """``(inventory ids, folded names)`` of the assets *entry* says it ran on."""
    ids: set[str] = set()
    names = {_folded(str(n or "")) for field in ("run_order", "unresolved") for n in entry.get(field) or ()}
    for asset in entry.get("assets") or ():
        if isinstance(asset, Mapping):
            if asset.get("asset_id"):
                ids.add(str(asset["asset_id"]))
            names |= {_folded(str(asset.get("name") or "")), _folded(str(asset.get("matched") or ""))}
        else:
            names.add(_folded(str(asset or "")))
    return ids, {n for n in names if n}


def read_names(entry: Mapping[str, Any]) -> set[str]:
    """The folded names of the devices *entry* read, a version kept for each or not."""
    read = [v.get("asset") for v in entry.get("running_versions") or () if isinstance(v, Mapping)]
    return {n for n in map(name_key, [*read, *(entry.get(CHECKED_ASSETS) or ())]) if n}


def _own_names(row: Mapping[str, Any]) -> set[str]:
    return {n for n in (name_key(row.get("name")), *(name_key(a) for a in row.get("aliases") or ())) if n}


def _whole_case(entry: Mapping[str, Any], total: int) -> bool:
    """Whether *entry* says it ran on every asset of a case of *total* assets."""
    if entry.get("scope") not in (None, "", "case_assets"):
        return False
    count = entry.get("asset_count")
    return count is None or int(count) >= total


def covers(
    entry: Mapping[str, Any], row: Mapping[str, Any], *, total: int, case_names: Iterable[str] = ()
) -> str | None:
    """``named`` when *entry* names the asset of *row*, ``all`` when it ran on the whole case, else ``None``.

    *total* is the number of assets of the case and *case_names* the folded names of all of them: names that
    are none of the case's assets are groups, not assets, and leave the scope and the count to say.
    """
    own = _own_names(row)
    ids, names = named(entry)
    if (row.get("asset_id") and str(row["asset_id"]) in ids) or own & names:
        return "named"
    if ids or names:
        # The list keeps its first names only: a full one may be cut.
        cut = len(entry.get("run_order") or ()) >= check_results.RUN_ORDER_MAX
        groups = not ids and not names & set(case_names)
        if not cut and not groups:
            return None
    if own & read_names(entry):
        return "named"
    if (entry.get(LEFT_OPEN) or {}).get("held"):
        return None
    return "all" if _whole_case(entry, total) else None


def _answer(entry: Mapping[str, Any], result: str) -> dict[str, Any]:
    return {
        "result": result,
        "provider": str(entry.get("provider") or "").strip().lower() or None,
        "ref": entry.get("ref"),
        # The date of the evidence, as a person reads it; when it was written only orders it.
        "at": own_date(entry),
        "recorded_at": entry.get("at"),
        "source_mode": entry.get("source_mode"),
        "test": _is_test(entry),
    }


def naming(validations: Any, row: Mapping[str, Any], *, case_names: Iterable[str] = ()) -> list[Mapping[str, Any]]:
    """The checks of *validations* that name the asset of *row*, never one that ran on the whole case (#7276)."""
    names = list(case_names)
    return [
        entry
        for entry in validations or ()
        if isinstance(entry, Mapping) and covers(entry, row, total=sys.maxsize, case_names=names) == "named"
    ]


def check_of(
    validations: Any, row: Mapping[str, Any], *, kind: Any, total: int, case_names: Iterable[str] = ()
) -> dict[str, Any] | None:
    """The newest check that speaks for the asset of *row*, ``None`` when none does.

    ``{result, provider, ref, at, recorded_at, source_mode, test}``. A failure that proves nothing about this
    asset (``unnamed``, ``test_failed``) never clears a proven exposure, and unsettles an earlier pass.
    """
    own, names = _own_names(row), list(case_names)
    newest: dict[str, Any] | None = None
    for entry in validations or ():
        if not isinstance(entry, Mapping) or reopened_proof.overruled_for(entry, own):
            continue
        result = reading_of(entry, kind)
        scope = covers(entry, row, total=total, case_names=names) if result else None
        if result is None or scope is None:
            continue
        if result == FAILED and scope == "all" and total > 1:
            result = UNNAMED
        found = _answer(entry, result)
        if newest is not None:
            if is_before(found["at"], newest["at"]):
                continue
            if newest["result"] == FAILED and result in (UNNAMED, TEST_FAILED):
                continue
        newest = found
    return newest


#: What :func:`reading_on` says of an asset no check of the case settles.
PENDING = "pending"
INCONCLUSIVE = "inconclusive"
#: The reading a list row shows when several assets asked for were checked: what is still exposed comes first.
_WORST_FIRST = (FAILED, UNNAMED, TEST_FAILED, INCONCLUSIVE, PENDING, MITIGATED, PASSED, NOT_EXPOSED)
RAN_ON_IT = "a check ran on it; no issue you can see names it"
PLANNED_ON_IT = "a check is planned on it; no issue you can see names it"


def assets_checked(entry: Mapping[str, Any]) -> Iterator[tuple[str, str, set[str]]]:
    """Each asset *entry* names, as ``(inventory id or "", name, folded names)`` (#7472).

    The ones the inventory resolved, then every other name :func:`covers` reads. A name one of the first answers to
    is that asset and no other one of its name.
    """
    rows = [a if isinstance(a, Mapping) else {"name": a} for a in entry.get("assets") or ()]
    known: set[str] = set()
    for asset in rows:
        if asset.get("asset_id"):
            keys = {name_key(asset.get("name")), name_key(asset.get("matched"))} - {""}
            known |= keys
            yield (
                str(asset["asset_id"]),
                str(asset.get("name") or asset.get("matched") or asset["asset_id"]).strip(),
                keys,
            )
    others = [asset.get("name") or asset.get("matched") for asset in rows if not asset.get("asset_id")]
    for field in ("run_order", "unresolved", CHECKED_ASSETS):
        others += entry.get(field) or ()
    others += [v.get("asset") for v in entry.get("running_versions") or () if isinstance(v, Mapping)]
    for name in others:
        if (key := name_key(name)) and key not in known:
            known.add(key)
            yield "", str(name).strip(), {key}


@lru_cache(maxsize=50_000)
def _folded(name: str) -> str:
    return name_key(name)


def _may_name(entry: Mapping[str, Any], names: Collection[str], ids: Collection[str] | None) -> bool:
    """A quick look at the raw names of *entry*, never false when :func:`assets_checked` holds an asset asked for.

    A list reads every check of every case the viewer sees; the few that pass here are then read in full.
    """
    for asset in entry.get("assets") or ():
        if not isinstance(asset, Mapping):
            if _folded(str(asset or "")) in names:
                return True
        elif ids is not None and asset.get("asset_id"):
            if str(asset["asset_id"]) in ids:
                return True
        elif _folded(str(asset.get("name") or "")) in names or _folded(str(asset.get("matched") or "")) in names:
            return True
    for field in ("run_order", "unresolved", CHECKED_ASSETS):
        if any(_folded(str(name or "")) in names for name in entry.get(field) or ()):
            return True
    read = entry.get("running_versions") or ()
    return any(isinstance(v, Mapping) and _folded(str(v.get("asset") or "")) in names for v in read)


def reading_on(
    validations: Any, *, kind: Any, names: Collection[str], ids: Collection[str] | None = None
) -> dict[str, Any] | None:
    """What the case's checks say of the assets asked for, ``None`` when none names one of them (#7472).

    *names* are folded names, *ids* inventory ids. With *ids*, an asset a check holds by id is compared by id alone, so
    a device never answers for another one of its name; without, a name answers for every device that has it. Every
    recorded check is read, not only the assets the case read shows. ``{why, asset, asset_id, result, at}``: the result
    is the newest one that settles the asset (:func:`check_of`), a check of the whole case included, else ``pending`` or
    ``inconclusive``, so a pass a reopening overruled is never told as a pass. Of several assets, the one still exposed
    is told.
    """
    held: dict[tuple[str, str], tuple[str, set[str], list[Mapping[str, Any]]]] = {}
    unplaced: list[tuple[str, set[str], Mapping[str, Any]]] = []
    for entry in validations or ():
        if not isinstance(entry, Mapping) or not _may_name(entry, names, ids):
            continue
        for asset_id, name, keys in assets_checked(entry):
            if not (asset_id in ids if asset_id and ids is not None else not keys.isdisjoint(names)):
                continue
            if asset_id:
                _name, known, entries = held.setdefault((asset_id, ""), (name, set(), []))
                known |= keys
                entries.append(entry)
            else:
                unplaced.append((name, keys, entry))
    if not held and not unplaced:
        return None
    for name, keys, entry in unplaced:
        # A check that only names the asset speaks for each device of that name, else for the name alone.
        same = [entries for _name, known, entries in held.values() if known & keys]
        for entries in same or [held.setdefault(("", min(keys)), (name, set(keys), []))[2]]:
            if not any(e is entry for e in entries):
                entries.append(entry)
    checks = [entry for entry in validations if isinstance(entry, Mapping)]
    order = {id(entry): n for n, entry in enumerate(checks)}
    whole = [entry for entry in checks if next(assets_checked(entry), None) is None]
    readings: list[dict[str, Any]] = []
    for (asset_id, _key), (name, known, entries) in held.items():
        entries.sort(key=lambda e: order[id(e)])
        row = {"name": name, "asset_id": asset_id, "aliases": sorted(known)}
        # The number of assets of the case is not read here: a check of the whole case that states a count settles none.
        said = check_of(
            sorted([*entries, *whole], key=lambda e: order[id(e)]),
            row,
            kind=kind,
            total=sys.maxsize,
            case_names=known,
        )
        if said is None:
            newest = entries[0]
            for entry in entries[1:]:
                if not is_before(own_date(entry), own_date(newest)):
                    newest = entry
            result = PENDING if newest.get("result") == PENDING else INCONCLUSIVE
            said = {"result": result, "at": own_date(newest)}
        why = PLANNED_ON_IT if all(e.get("result") == PENDING for e in entries) else RAN_ON_IT
        readings.append(
            {"why": why, "asset": name, "asset_id": asset_id or None, "result": said["result"], "at": said["at"]}
        )
        if said["result"] == _WORST_FIRST[0]:
            # Nothing worse to find: a large asset group is not read to its end.
            return readings[-1]
    return min(readings, key=lambda r: _WORST_FIRST.index(r["result"]))


#: The scopes of a check whose names are devices, never groups.
DEVICE_SCOPES: tuple[str | None, ...] = (None, "", "case_assets")


@dataclass(frozen=True)
class ProvenDevice:
    """One device a check of the case proved exposed, whatever a later check says of it (#7484)."""

    name: str
    #: Its inventory asset, ``""`` when the inventory held none for the name.
    asset_id: str
    #: Its folded names.
    names: frozenset[str]

    def is_one_of(self, devices: Mapping[str, str]) -> bool:
        """Whether *devices*, folded name to inventory asset (``""`` unknown), hold this one: two assets that share a
        name are two devices."""
        if self.asset_id and self.asset_id in devices.values():
            return True
        return any(n in devices and not (self.asset_id and devices[n]) for n in self.names)


def _proven_names(entry: Mapping[str, Any]) -> Iterator[tuple[str, str, set[str]]]:
    """The devices the proving check *entry* names; the ``run_order`` alone may hold groups, so it names none."""
    for asset_id, name, keys in assets_checked({**entry, "run_order": ()}):
        if asset_id or entry.get("scope") in DEVICE_SCOPES:
            yield asset_id, name, keys


def proven_devices(validations: Any, kind: Any) -> list[ProvenDevice]:
    """The devices the checks of a case of *kind* put on it: those a conclusive failed exposure check names (#7484).

    One stays a device of the case once a later pass clears it, so the count does not drop as servers are fixed. A
    host a check only ran on, or that an inconclusive check or a failed test names, is none. A case a version closes
    has none. In the order the checks named them; a name alone is the asset of that name when a check holds one.
    """
    if str(kind or "") not in CHECK_KINDS:
        return []
    held: dict[str, tuple[str, set[str]]] = {}
    alone: dict[str, str] = {}
    for entry in validations or ():
        if not isinstance(entry, Mapping) or not proves_exposure(entry):
            continue
        for asset_id, name, keys in _proven_names(entry):
            if asset_id:
                held.setdefault(asset_id, (name, set()))[1].update(keys)
            else:
                alone.setdefault(min(keys), name)
    known = {key for _name, keys in held.values() for key in keys}
    return [
        *(ProvenDevice(name, asset_id, frozenset(keys)) for asset_id, (name, keys) in held.items()),
        *(ProvenDevice(name, "", frozenset({key})) for key, name in alone.items() if key not in known),
    ]


def devices_named(issues: Iterable[Any]) -> dict[str, str]:
    """The devices the ``SourceIssue`` of a case name: each folded name, aliases included, to its asset or ``""``."""
    out: dict[str, str] = {}
    for issue in issues:
        known = {name_key(name): str(asset_id) for name, asset_id in issue.asset_ids}
        others = {name_key(name): aliases for name, aliases in issue.asset_aliases}
        for name in map(name_key, issue.assets):
            for spelled in (name, *map(name_key, others.get(name, ()))):
                out[spelled] = known.get(name) or out.get(spelled, "")
    out.pop("", None)
    return out


def added_devices(validations: Any, kind: Any, devices: Mapping[str, str]) -> list[tuple[ProvenDevice, bool]]:
    """The :func:`proven_devices` that no issue names, each with whether its newest check leaves it exposed (#7484).

    *devices* are the ones the issues name: folded name, aliases included, to inventory asset or ``""``.
    """
    proven = proven_devices(validations, kind)
    added = [d for d in proven if not d.is_one_of(devices)]
    if not added:
        return []
    case_names = {*devices, *(n for d in proven for n in d.names)}
    # The cases list asks this of every case: each check is read once, then a device reads the few that may speak for it.
    checks = [entry for entry in validations if isinstance(entry, Mapping)]
    whole: set[int] = set()
    naming_it: dict[tuple[str, str], set[int]] = {}
    for n, entry in enumerate(checks):
        # A check of the whole case states how many devices it covered: at least the ones the checks proved.
        if covers(entry, {}, total=len(proven), case_names=case_names):
            whole.add(n)
        ids, names = named(entry)
        for key in (*(("id", i) for i in ids), *(("name", name) for name in names | read_names(entry))):
            naming_it.setdefault(key, set()).add(n)
    out: list[tuple[ProvenDevice, bool]] = []
    for device in added:
        row = {"name": device.name, "asset_id": device.asset_id, "aliases": sorted(device.names)}
        keys = (("id", device.asset_id), *(("name", name) for name in _own_names(row)))
        about = whole.union(*(naming_it.get(key, ()) for key in keys))
        said = check_of([checks[n] for n in sorted(about)], row, kind=kind, total=len(proven), case_names=case_names)
        out.append((device, said is None or said["result"] not in CLEARED))
    return out


def _reads_version(entry: Mapping[str, Any], names: set[str]) -> bool:
    """Whether *entry* proves a version it read on an asset of *names* (an empty name: tied to no asset)."""
    return entry.get("conclusive") is True and any(
        isinstance(v, Mapping) and str(v.get("version") or "").strip() and name_key(v.get("asset")) in names
        for v in entry.get("running_versions") or ()
    )


def of_another(entry: Mapping[str, Any], row: Mapping[str, Any], own: set[str]) -> bool:
    """Whether *entry* names a device of the same name as *row* that is another inventory asset (#6688)."""
    mine = str(row.get("asset_id") or "")
    same = {
        str(a["asset_id"])
        for a in entry.get("assets") or ()
        if isinstance(a, Mapping) and a.get("asset_id") and {name_key(a.get("name")), name_key(a.get("matched"))} & own
    }
    return bool(mine and same and mine not in same)


def _clears(entry: Mapping[str, Any], row: Mapping[str, Any], scope: str, total: int | None) -> bool:
    """Whether a pass of *scope* (:func:`covers`) says enough to clear the asset of *row* with no version read.

    It names the device, or it ran on the whole case and states a count that covers it. On a case of one device, a
    check of the case's assets that names nothing else needs no count. A name several assets carry is no one device.
    """
    if row.get("ambiguous") and not row.get("asset_id"):
        return False
    if scope == "named":
        return True
    if total is None or not row.get("on_case", True) or row.get("inferred") or row.get("asked"):
        return False
    if entry.get("asset_count") is not None:
        return True
    return total == 1 and entry.get("scope") == "case_assets" and not any(named(entry))


def clearing_check(
    validations: Any, row: Mapping[str, Any], *, total: int | None, case_names: Iterable[str] = ()
) -> dict[str, Any] | None:
    """The pass that clears the asset of *row* on a patch or upgrade case with no version read, else ``None`` (#6839).

    The answer has the shape of :func:`check_of`. Only a pass marked conclusive counts, so a source that closed its
    finding never does: it read no device, and its finding carries its own state and date. Nor does a detection or
    behaviour test, whatever it answered: it says nothing of the software installed. The newest evidence decides: a
    version read on the device, or an exposure proven on it, that is not older than the pass leaves the row to its
    versions. *total* ``None``: the size of the case is not known, and only a pass that names the device counts.
    """
    own, names = _own_names(row), list(case_names)
    newest: dict[str, Any] | None = None
    for entry in validations or ():
        if not isinstance(entry, Mapping) or reopened_proof.overruled_for(entry, own):
            continue
        result = reading_of(entry, None)
        scope = covers(entry, row, total=total if total is not None else sys.maxsize, case_names=names)
        if _reads_version(entry, {*own, ""} if scope else own):
            found = {"result": None, "at": own_date(entry)}
        elif scope is None or result is None or of_another(entry, row, own):
            continue
        elif result in CLEARED:
            if entry.get("conclusive") is not True or _is_test(entry) or not _clears(entry, row, scope, total):
                continue
            found = _answer(entry, result)
        elif proves_exposure(entry):
            found = {"result": None, "at": own_date(entry)}
        else:
            continue
        if newest is None or not is_before(found["at"], newest["at"]):
            newest = found
    return newest if newest and newest["result"] else None
