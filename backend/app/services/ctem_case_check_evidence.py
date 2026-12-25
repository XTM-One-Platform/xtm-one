# SPDX-License-Identifier: Apache-2.0

"""What the case's own checks say about each of its assets (#6581, pure).

A case with no version to reach (an exposed port, a control to restore, a leaked credential) is proven and
closed by the validations recorded on it, never by an installed version. :func:`check_of` reads them for one
asset and answers the newest entry that speaks for it, as ``ctem_case_asset_table`` draws it and as
``ctem_case_consistency`` checks it. Nothing here moves a case: ``ctem_case_loop.record_validation`` does.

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
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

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


def _key(value: Any) -> str:
    return " ".join(str(value or "").split()).casefold()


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
    from app.services.ctem_case_loop import VERSION_REMEDIATIONS

    name = str(kind or "").strip()
    if not name or name in VERSION_REMEDIATIONS:
        return False
    return name in CHECK_KINDS or not versioned


def _is_test(entry: Mapping[str, Any]) -> bool:
    """Whether *entry* is a detection or behaviour test, by the rule ``record_validation`` types one with."""
    from app.services.ctem_case_loop import RESCAN_KIND, VALIDATION_EVIDENCE

    evidence = entry.get("evidence_type")
    if evidence:
        return bool(evidence == VALIDATION_EVIDENCE)
    return entry.get("conclusive") is not True and entry.get("kind") != RESCAN_KIND


def reading_of(entry: Mapping[str, Any], kind: Any) -> str | None:
    """What *entry* says of the assets it covers on a case of *kind*; ``None`` when it proves nothing."""
    from app.services.ctem_cases import PASSING_RESULTS

    if entry.get("conclusive") is False:
        return None
    result = entry.get("result")
    if result in PASSING_RESULTS:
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
    from app.services.ctem_case_loop import ACTIVE_SOURCE, RESCAN_KIND, VALIDATION_EVIDENCE

    if entry.get("result") != "failed" or entry.get("conclusive") is False:
        return False
    evidence = entry.get("evidence_type")
    if evidence:
        return bool(evidence != VALIDATION_EVIDENCE)
    return (
        entry.get("kind") == RESCAN_KIND
        or entry.get("conclusive") is True
        or entry.get("weakness") is True
        or entry.get("source_mode") == ACTIVE_SOURCE
    )


def open_exposure(validations: Any) -> list[Mapping[str, Any]]:
    """The checks that proved the exposure since the last conclusive pass, first to newest; empty when none holds.

    The evidence's own time orders them, as in :func:`check_of`. A pass of a mitigation leaves the exposure there.
    """
    from app.services.ctem_cases import passing

    found: list[Mapping[str, Any]] = []
    newest: Any = None
    for entry in validations or ():
        if not isinstance(entry, Mapping):
            continue
        clears = passing(dict(entry)) and not entry.get("mitigation_only")
        at = entry.get("observed_at") or entry.get("at")
        if not (clears or proves_exposure(entry)) or is_before(at, newest):
            continue
        newest = at
        found = [] if clears else [*found, entry]
    return found


def _named(entry: Mapping[str, Any]) -> tuple[set[str], set[str]]:
    """``(inventory ids, folded names)`` of the assets *entry* says it ran on."""
    ids: set[str] = set()
    names = {_key(n) for field in ("run_order", "unresolved") for n in entry.get(field) or ()}
    for asset in entry.get("assets") or ():
        if isinstance(asset, Mapping):
            if asset.get("asset_id"):
                ids.add(str(asset["asset_id"]))
            names |= {_key(asset.get("name")), _key(asset.get("matched"))}
        else:
            names.add(_key(asset))
    return ids, {n for n in names if n}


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
    from app.services.ctem_case_loop import RUN_ORDER_MAX

    own = {n for n in (_key(row.get("name")), *(_key(a) for a in row.get("aliases") or ())) if n}
    ids, names = _named(entry)
    if (row.get("asset_id") and str(row["asset_id"]) in ids) or own & names:
        return "named"
    if ids or names:
        # The list keeps its first names only: a full one may be cut.
        cut = len(entry.get("run_order") or ()) >= RUN_ORDER_MAX
        groups = not ids and not names & set(case_names)
        if not cut and not groups:
            return None
    if any(isinstance(v, Mapping) and _key(v.get("asset")) in own for v in entry.get("running_versions") or ()):
        return "named"
    return "all" if _whole_case(entry, total) else None


def _answer(entry: Mapping[str, Any], result: str) -> dict[str, Any]:
    return {
        "result": result,
        "provider": str(entry.get("provider") or "").strip().lower() or None,
        "ref": entry.get("ref"),
        # The date of the evidence, as a person reads it; when it was written only orders it.
        "at": entry.get("observed_at") or entry.get("at"),
        "recorded_at": entry.get("at"),
        "source_mode": entry.get("source_mode"),
        "test": _is_test(entry),
    }


def check_of(
    validations: Any, row: Mapping[str, Any], *, kind: Any, total: int, case_names: Iterable[str] = ()
) -> dict[str, Any] | None:
    """The newest check that speaks for the asset of *row*, ``None`` when none does.

    ``{result, provider, ref, at, recorded_at, source_mode, test}``. A failure that proves nothing about this
    asset (``unnamed``, ``test_failed``) never clears a proven exposure, and unsettles an earlier pass.
    """
    names = list(case_names)
    newest: dict[str, Any] | None = None
    for entry in validations or ():
        if not isinstance(entry, Mapping):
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
