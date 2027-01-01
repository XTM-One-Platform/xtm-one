# SPDX-License-Identifier: Apache-2.0

"""One row per asset on a CTEM case (#6307): the case page's single table and the agents' single list.

The case page drew the same facts four times (Issues, Findings, Affected assets, Named in evidence) from
four reads and the angles could contradict each other: every member issue "Closed" while a source still
reported the finding open on three laptops. This module folds them into one view:

- :func:`read` runs a fixed number of statements whatever the number of signals, findings or assets:
  the case's signals (provider and source id, one statement; the ranges they state, one more), their findings (one statement per
  :data:`exposure_findings.CASE_MATCH_BATCH` keys) and the names of the inventory assets they sit on
  (one statement). It never reads per signal or per asset.
- :func:`fold` (pure) joins the affected assets the inventory read already built
  (``case_versions.assets_for_case``) with the findings, per asset: running version and status
  against the fix, the live state per source (open / fixed), last seen, severity, CVSS, EPSS, KEV.
- :func:`provenance` (pure) counts the signals that opened or joined the case per source.
- :func:`row_state` (pure, #6338) is the one rule a row's state comes from (exposed, not proven fixed, fix unknown,
  to check, no data, mitigated, accepted, closed, fixed, not exposed, not affected), with its reason and the date of the
  reading it rests on; the version status, the sources and ``affected`` never contradict it. :func:`closing`
  says what closes the case from the same rows, and ``open_at_source`` is the case's one count of devices a
  source still reports open.
- #6581: a case no version closes (an exposed port, a control to restore) reads each row from the checks
  recorded on the case (``ctem_case_check_evidence``, :func:`check_state`), never from a version.

Nothing is hidden: a finding the read could not load is never a "fixed" source; a source the case
read could not reach is named in ``sources_unread``; a case resolved while a source reports an open
finding carries ``state_conflict`` (the close rule itself is owned by #6302, never re-decided here).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCaseEvent
from app.models.exposure_finding import UNFIXED_STATES
from app.services.ctem.assets import (
    case_assets,
    case_check_evidence,
    case_devices,
    case_findings,
    case_flaw,
    case_versions,
    inventory_rows,
    listed_names,
    object_references,
    old_reading,
    opaque_ids,
    primary_assets,
    settled_devices,
    signal_names,
    validated_versions,
)
from app.services.ctem.assets import case_products as ctem_case_products
from app.services.ctem.assets import fixed_version as fixed_versions
from app.services.ctem.assets import version_verdict as verdicts
from app.services.ctem.assets.case_products import Fix
from app.services.ctem.cases import member_ends, pass_coverage
from app.services.ctem.core import check_results, folded_text, program_names
from app.services.ctem.risks import accepted_risks
from app.services.ctem.scoping import exposure_hold as ctem_exposure_hold
from app.services.ctem.signals.case_link import SIGNAL_SOURCE
from app.services.inventory import systems

logger = logging.getLogger(__name__)

#: ``added_by`` of a row no member of the case names (#6596).
ADDED_BY_FINDING = "finding"
ADDED_BY_VALIDATION = "validation"
#: #6724: what the devices listed beside the case are, said to the agents with their count.
ADDED_NOTE = "not on the case: on none of its issues, not on its ticket, not covered by a risk accepted on it"
#: The most rows the table answers; the rest are counted in ``more``.
MAX_ROWS = 500
#: The most rows an agent's case read carries (``get_ctem_case``), under its answer budget; the rest in ``more``.
AGENT_ROWS = 50
#: The severities of a finding, highest first.
_SEVERITY_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}
#: Case states that read as closed: an open finding at a source contradicts them.
_CLOSED_STATES = frozenset({"resolved"})


def _num(value: Any) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def provenance(signals: Iterable[tuple[Any, Any]]) -> dict[str, Any]:
    """The signals of the case counted per source, largest first (pure).

    *signals* are ``(provider, source external id)`` pairs, one per signal.
    """
    counts: dict[str, int] = {}
    for provider, _external in signals:
        name = str(provider or "").strip().lower() or "unknown"
        counts[name] = counts.get(name, 0) + 1
    by_source = [{"provider": p, "count": n} for p, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
    return {"by_source": by_source, "total": sum(counts.values())}


#: #6386: the candidate ids an ambiguous row keeps, the cap of ``case_assets.AMBIGUOUS_IDS_CAP``.
AMBIGUOUS_IDS_CAP = 10
#: #6338: the one state of a row, as the page and the agents read it, worst first (the sort order).
#: #6581: ``to_check``, ``mitigated`` and ``not_exposed`` are the states only a case led by its checks has.
#: #6632: ``not_proven``: a source stopped listing the finding while the device sent it no newer data.
#: #7240: ``closed``: every issue of the case on the device is closed, on an open case led by its checks. No fix proven.
#: #6723: ``old_reading``: the last version read is below the fix, and that reading is no longer current.
STATES = (
    "exposed",
    "not_proven",
    "old_reading",
    "fix_unknown",
    "to_check",
    "no_data",
    "mitigated",
    "accepted",
    "closed",
    "fixed",
    "not_exposed",
    "not_affected",
)
#: The states that say the device needs nothing more: a row in one of them is never counted affected.
SETTLED_STATES = frozenset({"fixed", "closed", "not_exposed", "not_affected", "accepted"})
#: #6338: a device no source has read for this long is silent: its row says since when, never a guess.
SILENT_DAYS = 14
#: #6694: why a macOS version is not compared: the numbers its source left out (``Tahoe 26.7``) would decide.
VERSION_INCOMPLETE = "version incomplete, the numbers left out decide"
_STATE_RANK = {s: i for i, s in enumerate(STATES)}


def _new_row(name: str, asset_id: str | None) -> dict[str, Any]:
    return {
        #: What tells the row from every other one of the table (#6688), set by :func:`fold`.
        "key": "",
        "name": name,
        "asset_id": asset_id,
        "in_inventory": asset_id is not None,
        # #6386: a name several inventory assets carry (#4417), its match count and a bounded sample of their ids:
        # the row is in the inventory, only the device is not picked; never read as "not in the inventory".
        "ambiguous": False,
        "inventory_matches": None,
        "inventory_candidates": [],
        "running_versions": [],
        # #6694: the versions the row's sources gave, each beside its displayed label; dropped before it is served.
        "_readings": [],
        # #6721: the system builds the inventory reads on the device, whether a build places it at all, and the
        # builds a source closed its finding on; dropped before the row is served.
        "_builds": [],
        "_by_build": False,
        "_closed_on": [],
        # #6858: the readings that are only the version of a finding its source closed. #7280: they are compared with
        # the fix and never served as running versions; dropped before the row is served.
        "_closed_readings": [],
        # #7280: whether ``version_status`` rests on those alone; dropped before the row is served.
        "_status_of_closed": False,
        # #7280: what a "Fix unknown" row misses while the case holds its fix (``_UNCONFIRMED``).
        "unconfirmed_fix": None,
        # #6721: every product of the case was read on the device at this time or later; ``None``: not known.
        "_read_since": None,
        # #6721: the Windows build lines of a "Fix unknown" row the case holds no fix for (``10.0.26300``).
        "missing_fix_lines": [],
        # #6757: the readings (``Acme Agent 1.2``) of a "Fix unknown" row the scope gate proved affected and the case
        # holds no fix for, and those of an exposed row below their own fix, when it runs several products.
        "affected_no_fix": [],
        "below_fix": [],
        "fixed_version": None,
        "version_status": "not_read",
        # #6720: beside a copy on the fix, the older one that keeps the device open: ``{name, where}``.
        "second_copy": None,
        "_second_copy": None,
        # #6705: a name several assets carry, the ones read on the fix and one not read; dropped before it is served.
        "_in_part": False,
        "sources": [],
        "last_seen": None,
        # #6688: when a source last listed a finding on it, said only while no last contact is known.
        "last_listed": None,
        "severity": None,
        "cvss": None,
        "cvss_version": None,
        "epss": None,
        "kev": False,
        "affected": True,
        "apart_reason": None,
        # #6772: why no product is read on an asset the inventory holds: ``no_software_listed``.
        "unread_reason": None,
        # #7056: the version the case's own signal reports on a device the inventory reads no product of the case on.
        "signal_version": None,
        # #6338: the findings of another product than the case's (a bundled Brotli in Visual Studio, Edge
        # WebView2 on a Chrome case), each its own sub-line, never folded into the case product's columns.
        "other_products": [],
        "validated": None,
        # #6581: the newest check that speaks for the asset on a case led by its checks, and whether the row's
        # state rests on it (else on a source or a version, whose rule is unchanged).
        "check": None,
        "by_check": False,
        # #7240: the issues of the case that name the device and the open ones, as ``affected_assets`` counts them; when
        # and why the last one closed (``{at, reason}``), and what ends the open ones (``member_ends.member_end``).
        "issue_count": 0,
        "open_issue_count": 0,
        "closed_on_case": None,
        "ends_by": None,
        "accepted": False,
        # #6338: a device the case's signals do not name, joined from the inventory below the fix.
        "joined": False,
        # #6596: a row no member of the case names, added for a source's finding or for a host a validation ran on.
        "added_by": None,
        # #7484: a device of the case no member names: a check of a case no version closes proved it exposed.
        "proven_only": False,
        # #6724: whether the row is a device of the case, or one only listed beside it (:func:`_mark_case_rows`).
        "on_case": True,
        # #6414: a device the scope gate matched for the case's signals (a name match, not confirmed by an
        # owner), carried when nothing else names a device of the case: never a silent empty table.
        "inferred": False,
        # #7276: a device a pending evidence request of the case asks about, on a case whose issues and validations
        # name none. Nothing proves it exposed: the case waits for the answer.
        "asked": False,
        "reading_at": None,
        # #6723: what a reading below the fix that is no longer current says (``old_reading.judge``).
        "old_reading": None,
        "state": None,
        "state_reason": None,
        "state_at": None,
    }


def _merge_score(
    row: dict[str, Any], *, severity: Any, cvss: Any, epss: Any, kev: Any, cvss_version: Any = None
) -> None:
    sev = str(severity or "").strip().lower()
    if sev in _SEVERITY_RANK and (
        row["severity"] is None or _SEVERITY_RANK[sev] < _SEVERITY_RANK.get(row["severity"], 99)
    ):
        row["severity"] = sev
    score = _num(cvss)
    if score is not None and (row["cvss"] is None or score > row["cvss"]):
        row["cvss"] = score
        row["cvss_version"] = str(cvss_version) if cvss_version else None
    prob = _num(epss)
    if prob is not None and (row["epss"] is None or prob > row["epss"]):
        row["epss"] = prob
    row["kev"] = case_versions.fold_kev(row["kev"], kev)


def _is_version(value: Any) -> bool:
    return fixed_versions.parse_version(str(value or "")) is not None


def _fixes(fix: Any) -> list[str]:
    return fixed_versions.fixes_of_product(fix) if fix else []


def _fix_text(fix: Fix | None) -> str | None:
    """A fix as a person reads it, every release line of it (``26.7.3 or 27.2.1``)."""
    return " or ".join(_fixes(fix)) or None


def _version_of(version: str, system: bool) -> str:
    """The comparable part of a version as its source gave it, or of a reading (pure, #6694).

    The version of an operating system keeps its release name (Defender's ``Tahoe 26.7`` leaves its last number out,
    so it is not compared as 26.7.0); of any other product, a text that is no version is read by its last word.
    """
    if system:
        return " ".join(version.replace("_", " ").split())
    return version if _is_version(version) else version.rsplit(" ", 1)[-1]


def _case_product_of(finding: Mapping[str, Any], case_products: Iterable[str], *, package: bool) -> str | None:
    """The one product of the case a finding is about, ``None`` when it names none or several fit (pure, #6720)."""
    if not str(finding.get("software_product") or "").strip():
        return None
    found = ctem_case_products.named_products(
        finding, [str(p) for p in case_products if str(p or "").strip()], package=package
    )
    return found[0] if len(found) == 1 else None


#: What a source says of a finding, the word that wins first: it reports it open, it stopped listing it with no proof
#: of a fix (#6632, a held finding, ``exposure_finding_holds``), it only lists the asset with nothing read open on it
#: (#6698, ``exposure_hold.flag_listed``), it ignored or deleted it (#6858, no proof of a fix), it reports it
#: fixed.
_SOURCE_RANK = {"open": 0, "not_proven": 1, "listed": 2, "ignored": 3, "deleted": 4, "fixed": 5}


def _source_state(finding: Mapping[str, Any]) -> str:
    if (state := finding.get("state")) != "open":
        return str(state) if state in UNFIXED_STATES else "fixed"
    if finding.get("held_at") or finding.get("not_assessed"):
        return "not_proven"
    return "listed" if finding.get("listed_only") else "open"


def _source_entry(finding: Mapping[str, Any], product: str | None) -> dict[str, Any]:
    return {
        "provider": str(finding.get("source_provider") or "").strip().lower() or "unknown",
        "state": _source_state(finding),
        # #6632: on a finding not proven fixed, since when the device is silent, or when it came back.
        "silent_since": finding.get("silent_since"),
        "returned_at": finding.get("returned_at"),
        # #6688: the finding is on a record its EDR replaced, and the new one is not assessed yet.
        "not_assessed": bool(finding.get("not_assessed")),
        # #6688: the computer runs a version below the fix, read since the replaced record's last contact.
        "below_fix": bool(finding.get("below_fix")),
        # #6688: our rule settled the finding of a replaced record (by "version" or "assessment"), and the date of
        # that evidence. The source never said it fixed, and ``last_seen`` stays the finding's own last listing.
        "settled_by": finding.get("settled_by"),
        "proven_at": finding.get("proven_at"),
        "last_seen": finding.get("last_seen_at"),
        "first_seen": finding.get("first_seen_at"),
        "fixed_at": finding.get("fixed_at"),
        "finding_id": finding.get("id"),
        # #6338: what the drill-down and the tooltip name: the finding at its source, its product and versions.
        "source_link": finding.get("source_link"),
        "title": finding.get("title"),
        "product": product,
        "installed_version": str(finding["installed_version"]) if finding.get("installed_version") else None,
        "fixed_version": str(finding["fixed_version"]) if finding.get("fixed_version") else None,
    }


def _device_build(version: Any, product: str | None) -> str | None:
    """The build a *version* of the device's system reads, ``None`` for a version of another product (pure, #6721)."""
    return verdicts.build_of(version) if not product or ctem_case_products.is_system(product) else None


def _merge_source(sources: list[dict[str, Any]], entry: dict[str, Any]) -> None:
    """*entry* into *sources*, one per provider and product: open at the source wins, newest last seen kept."""
    found = next(
        (s for s in sources if (s["provider"], s.get("product")) == (entry["provider"], entry["product"])), None
    )
    if found is None:
        sources.append(entry)
        return
    if _SOURCE_RANK[entry["state"]] < _SOURCE_RANK[found["state"]]:
        for k in (
            *("state", "finding_id", "source_link", "title", "installed_version", "fixed_version"),
            *("silent_since", "returned_at", "not_assessed", "below_fix", "settled_by", "proven_at", "fixed_at"),
        ):
            found[k] = entry[k]
    elif entry["state"] == found["state"] == "fixed" and (entry["settled_by"] or found["settled_by"]):
        # One of the findings is settled by our rule: the entry never says the source reported them all fixed.
        found["proven_at"] = max((p for p in (_proof_at(found), _proof_at(entry)) if p), default=None)
        found["settled_by"], found["fixed_at"] = found["settled_by"] or entry["settled_by"], None
    seen = entry["last_seen"]
    if seen and (found["last_seen"] is None or str(seen) > str(found["last_seen"])):
        found["last_seen"] = seen
    first = entry.get("first_seen")
    if first and (found.get("first_seen") is None or str(first) < str(found["first_seen"])):
        found["first_seen"] = first


def _has_label(labels: Iterable[str], label: str) -> bool:
    """Whether *label* is already in *labels*, case folded (#6369: "WebView2" and "Webview2" are one reading)."""
    folded = label.casefold()
    return any(str(seen).casefold() == folded for seen in labels)


def _reads_already(shown: str, version: str, finding: Mapping[str, Any]) -> bool:
    """Whether a running version *shown* is *version* of the finding's own product, whatever its spelling (pure)."""
    if not shown.endswith(f" {version}"):
        return False
    # #6688: a version the inventory read is on the row already, under the inventory's product name.
    return bool(finding.get("inventory_version")) or inventory_rows.matches_case(
        shown[: -len(version) - 1],
        finding.get("software_vendor"),
        finding.get("software_product"),
        package=ctem_case_products.names_package(finding),
    )


def _with_source(
    row: dict[str, Any], finding: Mapping[str, Any], case_products: Iterable[str] = (), *, package: bool = False
) -> None:
    products = list(case_products)
    product = ctem_case_products.finding_product(finding)
    entry = _source_entry(finding, product)
    _merge_score(
        row,
        severity=finding.get("severity"),
        cvss=finding.get("cvss"),
        epss=finding.get("epss"),
        # A finding that says nothing on KEV leaves the reading of the case's issues as it is.
        kev=bool(finding.get("kev")),
    )
    if not ctem_case_products.is_case_product(finding, products, package=package):
        # #6338: another product's finding is a sub-line, its version and fix never shown as the case product's.
        sub = next(
            (o for o in row["other_products"] if folded_text.fold(o["product"]) == folded_text.fold(product)), None
        )
        if sub is None:
            sub = {"product": product, "sources": []}
            row["other_products"].append(sub)
        if entry["state"] == "listed":
            entry["state"] = "open"
        _merge_source(sub["sources"], entry)
        return
    _merge_source(row["sources"], entry)
    version = entry["installed_version"]
    if entry["state"] == "fixed":
        row["_closed_on"].append(version)
    if row["_builds"] and ctem_case_products.names_system(finding):
        version = None  # #6721: a device runs one system, the build the inventory reads
    from_source = not finding.get("inventory_version")
    if from_source and entry["state"] in UNFIXED_STATES:
        version = None  # #6858: a finding its source dropped no longer says what the device runs
    if version:
        label = f"{product} {version}" if product and not version.startswith(product) else version
        closed = from_source and entry["state"] == "fixed"
        same = next(
            (
                v
                for v in row["running_versions"]
                if _reads_already(v, version, finding) or _has_label((version, label), v)
            ),
            None,
        )
        if same is None:
            row["running_versions"].append(label)
            row["_readings"].append((label, version, _case_product_of(finding, products, package=package)))
            if closed:
                row["_closed_readings"].append(label)
        elif not closed and same in row["_closed_readings"]:
            # #7280: another finding still says the device runs it, whichever of the two is read first.
            row["_closed_readings"].remove(same)
    # A source's fix is shown only when it is a version of this product (never a KB of another update).
    if not row["fixed_version"] and entry["fixed_version"] and _is_version(entry["fixed_version"]):
        row["fixed_version"] = entry["fixed_version"]


def _older(left: Any, right: Any) -> bool:
    """Whether ISO stamp *left* is strictly before *right* (an unknown side is never older)."""
    return bool(left) and bool(right) and str(left) < str(right)


def _sub_state(sub: Mapping[str, Any]) -> str:
    said = {s["state"] for s in sub.get("sources") or ()}
    if "open" in said:
        return "exposed"
    if "not_proven" in said:
        return "not_proven"
    return next((state for state in UNFIXED_STATES if state in said), "fixed")


def _newest(sources: Iterable[Mapping[str, Any]]) -> str | None:
    return max((str(s["last_seen"]) for s in sources if s.get("last_seen")), default=None)


def _proof_at(source: Mapping[str, Any]) -> str | None:
    """The date a fixed *source* rests on: the evidence of our rule (#6688), else the source's last word (pure)."""
    at = source.get("proven_at") or source.get("last_seen")
    return str(at) if at else None


def _fixed_reason(source: Mapping[str, Any]) -> str:
    """Why a fixed *source* reads fixed (pure): a finding our rule settled is never said reported fixed (#6688)."""
    if source.get("settled_by") == "version":
        return "runs a version at or above the fix"
    if source.get("settled_by"):
        return f"{source['provider']} no longer finds it on the current record of the device"
    return f"{source['provider']} reports it fixed"


def _every_source(row: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [*(row.get("sources") or ()), *(s for o in row.get("other_products") or () for s in o.get("sources") or ())]


def device_seen(row: Mapping[str, Any]) -> str | None:
    """The device's last contact as its findings give it, ``None`` when none does (pure).

    The last listing of a finding is never one (#6688): a source lists a silent device for weeks, and its date is the
    one of our read (:func:`last_listed`). Only a held finding (#6632) carries the device's own date.
    """
    contacts = (s.get("returned_at") or s.get("silent_since") for s in _every_source(row) if s["state"] == "not_proven")
    return max((str(c) for c in contacts if c), default=None)


def last_listed(row: Mapping[str, Any]) -> str | None:
    """When a source last listed a finding on the device (pure): shown under its own label, never as a contact."""
    return _newest(_every_source(row))


def unproven(row: Mapping[str, Any]) -> tuple[str, str, Any] | None:
    """``(state, reason, at)`` of a row a source stopped listing with no proof of a fix (pure, #6632), else ``None``.

    The case product's source speaks first, then another product's. *at* is the date the reason names.
    """
    subs = [(o.get("product"), o.get("sources") or ()) for o in row.get("other_products") or ()]
    for product, sources in [(None, row.get("sources") or ()), *subs]:
        for source in sources:
            if source["state"] != "not_proven":
                continue
            what = f"{product} no longer listed" if product else "no longer listed"
            back, silent = source.get("returned_at"), source.get("silent_since")
            if source.get("not_assessed"):
                about = f"{product}: " if product else ""
                why = f"{about}{source['provider']} replaced the record of this device, the new one is not assessed yet"
                return "not_proven", why, None
            if back:
                why = f"device back since {str(back)[:10]}, not assessed yet"
            elif silent:
                why = f"device silent since {str(silent)[:10]}"
            else:
                why = "no newer data from the device"
            return "not_proven", f"{what} by {source['provider']}, {why}, not proven fixed", back or silent
    return None


def _unsettled_reason(retest: Mapping[str, Any]) -> str:
    """Both facts of a *retest* the inventory's reading differs from with no date to order them (pure, #6749)."""
    if retest.get("cleared"):
        return (
            f"{retest['provider'] or 'a check'} no longer found the exposure on {str(retest['at'])[:10]}, but the "
            f"inventory reads {', '.join(retest['unsettled_by'])} and no date says which is newer: not proven fixed"
        )
    read = f"{retest['provider'] or 'retest'} read {retest['version']} on {str(retest['at'])[:10]}"
    where = "below the fix" if retest["status"] == "below_fixed" else "at or above the fix"
    return (
        f"{read}, {where}, but the inventory reads {', '.join(retest['unsettled_by'])} and no date says which is newer: "
        "not proven fixed"
    )


def _silent_since(row: Mapping[str, Any], now: datetime | None) -> str | None:
    seen = row.get("last_seen")
    if not seen or now is None:
        return None
    try:
        stamp = datetime.fromisoformat(str(seen))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    return str(seen) if now - stamp > timedelta(days=SILENT_DAYS) else None


#: #6581: the reason of a row no check covers, and of the ones whose newest check does not settle them.
TO_CHECK_REASON = "not checked yet: no conclusive check covers this asset"
#: #6698: the same row when a source lists the asset and nothing was read open on it.
LISTED_REASON = "lists it, no open port read on it yet"
UNNAMED_REASON = "failed on the case's assets without naming which one is exposed"
TEST_FAILED_REASON = "ran a test that failed, which does not say whether the asset is still exposed"


def _cleared_state(check: Mapping[str, Any]) -> tuple[str, str, Any]:
    """``(state, reason, at)`` of a row a *check* cleared (pure, #6581, #6839)."""
    by, at = check["provider"] or "a check", check["at"]
    if check["result"] == case_check_evidence.MITIGATED:
        return "mitigated", f"{by} proved a mitigation, not the permanent fix", at
    if check["result"] == case_check_evidence.NOT_EXPOSED:
        return "not_exposed", f"{by} checked it: not exposed", at
    return "fixed", f"{by} checked it: the exposure is gone", at


def check_state(row: Mapping[str, Any]) -> tuple[str, str, Any] | None:
    """``(state, reason, at)`` of a row whose state rests on a check of the case (pure, #6581), else ``None``.

    ``None`` leaves the row to :func:`row_state`: a risk accepted, a source that reports the finding open and
    is not older than a check that cleared the asset, another product still open, or a version read after the
    check keep their own rule.
    """
    check = row.get("check") or None
    if row.get("accepted") or not check:
        return None
    validated = row.get("validated") or {}
    if validated.get("status") and not case_check_evidence.is_before(validated.get("at"), check["recorded_at"]):
        return None
    result, at = check["result"], check["at"]
    by = check["provider"] or "a check"
    # #6632: a source that stopped listing the finding with no proof of a fix keeps its last word. #6698: one that
    # only lists the asset says nothing against a check.
    open_sources = [s for s in row.get("sources") or () if s["state"] in {"open", "not_proven"}]
    if result == case_check_evidence.FAILED:
        if any(s["state"] == "open" for s in open_sources) and not validated.get("status"):
            return None
        if check["test"]:
            return "exposed", f"{by} tested it and the test failed", at
        active = "active check " if check["source_mode"] == "active" else ""
        return "exposed", f"{by} {active}proved the exposure", at
    if any(_sub_state(o) in {"exposed", "not_proven"} for o in row.get("other_products") or ()):
        return None
    if result in case_check_evidence.CLEARED:
        newest_open = _newest(open_sources)
        if open_sources and not case_check_evidence.is_before(newest_open, at):
            return None
        return _cleared_state(check)
    if open_sources or row.get("version_status") == "below_fixed":
        return None
    return "to_check", f"{by} {UNNAMED_REASON if result == case_check_evidence.UNNAMED else TEST_FAILED_REASON}", at


def works_devices(case_state: str | None) -> bool:
    """Whether a case still closes its devices one by one (pure, #7240): any other serves every issue as closed."""
    return case_state is None or case_state in OPEN_STATES


def closed_on_case(row: Mapping[str, Any]) -> tuple[str, str, Any] | None:
    """``(state, reason, at)`` of a device whose every issue is closed on its open case, else ``None`` (pure, #7240).

    It never says fixed: a device leaves a coverage case when it is offline everywhere too. Newer evidence wins: a
    source that reports it open or stopped listing it with no proof, and a check that is not older than the close.
    """
    if not row["issue_count"] or row["open_issue_count"]:
        return None
    if not (row["by_check"] or row["state"] in {"to_check", "no_data"}) or row["state"] in SETTLED_STATES:
        return None
    if any(s["state"] in {"open", "not_proven"} for s in row["sources"]):
        return None
    last = row["closed_on_case"] or {}
    if row["by_check"] and not case_check_evidence.is_before(row["check"]["at"], last.get("at")):
        return None
    why = f": {last['reason']}" if last.get("reason") else ""
    return "closed", f"every issue of the case on it is closed{why}", last.get("at")


#: #6720: how the reason of a row an older copy decides starts (:func:`_other_copy`).
_ALSO_HAS = "also has "
#: The reason of a row a version below the fix exposes, when no product is named.
_BELOW_FIX = "runs a version below the fix"


def _copy_name(copy: Mapping[str, Any]) -> str:
    return " ".join(str(part) for part in (copy.get("product"), copy["version"]) if part)


def _other_copy(copy: Mapping[str, Any]) -> str:
    """The older copy a device runs beside one on the fix, and where it is (pure, #6720)."""
    return f"{_ALSO_HAS}{_copy_name(copy)}{f' in {place}' if (place := copy.get('where')) else ''}"


def _copy_closed(copy: Mapping[str, Any], fixed_sources: Iterable[Mapping[str, Any]], read_at: Any) -> bool:
    """Whether a source closed its finding on that very copy after the inventory read it (pure, #6720)."""
    return any(
        s.get("installed_version") == copy["version"] and (at := _proof_at(s)) and (not read_at or _older(read_at, at))
        for s in fixed_sources
    )


def row_state(
    row: Mapping[str, Any], *, now: datetime | None = None, led_by_checks: bool = False
) -> tuple[str, str, Any]:
    """``(state, reason, at)`` of one asset row (pure, #6338): THE one rule of the table, every column agrees.

    - ``accepted``: a person accepted the risk on this asset.
    - ``exposed``: a source reports the case product open and no newer reading proves it fixed; or the
      newest reading runs it below the fix; or another product on the device is still reported open.
    - ``not_proven`` (#6632): a source stopped listing the case product, or another one, while the device sent it
      no newer data (:func:`unproven`), and no version at or above the fix was read since its last listing. On a
      record its EDR replaced (#6688), a version below the fix read since then makes the row ``exposed``. #6749: also a
      retest and an inventory reading that differ, when no date says which is newer (:func:`_current_retest`).
    - ``old_reading`` (#6723): the newest reading runs it below the fix, but its source no longer returns the device
      or the reading is past the staleness threshold (``ctem_old_reading``). No proof of a fix, no current exposure.
    - ``fixed``: the newest reading runs it at or above the fix, or every source reports it fixed. #6839: also a
      conclusive check that cleared the device with no version to give (the software was removed), under the rules of
      a retest at the fix; ``mitigated`` or ``not_exposed`` when that is what it proved.
    - ``not_affected``: the inventory reads the device and the product is not on it.
    - ``fix_unknown``: a version is read and no fixed version is known for this product or platform; or the device
      runs, beside a copy on the fix, an older one whose release line has no known fix (#6720).
    - ``no_data``: no source reads the case product on the device; the reason says why (not in the
      inventory, only a signal of the case reports a version there (#7056), silent since a date, no software listed
      on it (#6772), no source reports it), or several assets carry its name and one is not read while the others
      are on the fix (#6705).
    - #6581, on a case *led_by_checks* only: ``to_check`` when no check settles the asset, one a source only
      lists with nothing read open on it included (#6698), and the states :func:`check_state` reads from a
      check, asked before this rule.

    *at* is the date of the reading the state rests on, ``None`` when none is dated.
    """
    if row.get("accepted"):
        return "accepted", "risk accepted on this asset", None
    validated = row.get("validated") or None
    # #6749: a retest no date places before or after the inventory's reading decides neither way.
    unsettled = validated if validated and validated.get("unsettled_by") else None
    if unsettled:
        validated = None
    open_sources = [s for s in row.get("sources") or () if s["state"] == "open"]
    held_sources = [s for s in row.get("sources") or () if s["state"] == "not_proven"]
    listed = [*open_sources, *held_sources]
    # Another product on the device still reported open keeps the row exposed, before any "fixed" return:
    # the state, ``affected``, ``open_at_source`` and :func:`closing` must agree (#6338 review). #6632: one no
    # longer listed with no proof of a fix keeps it from reading fixed too.
    others = [o for o in row.get("other_products") or () if _sub_state(o) == "exposed"]
    other_open = None
    if others:
        other_open = ("exposed", f"{others[0]['product'] or 'another product'} still reported open", None)
    kept_open = other_open or unproven({"other_products": row.get("other_products")})
    if not kept_open and row.get("affected_no_fix"):
        # #6757: the gate proved this product affected and the case holds no fix for it: no word on another settles it.
        why = no_product_fix_reason(row["affected_no_fix"])
        if lines := row.get("missing_fix_lines"):
            why = f"{no_line_reason(lines)}; {why}"
        kept_open = ("fix_unknown", why, row.get("reading_at"))
    # #6720: a retest that read the copy on the fix says nothing of the older one beside it.
    copy = row.get("_second_copy")
    same_copy = bool(copy and validated and str(validated.get("version")) in copy["fixed"])
    if (
        validated
        and validated.get("status") == "fixed"
        and not same_copy
        and not row.get("_in_part")
        and (not listed or _older(_newest(listed), validated["at"]))
    ):
        if kept_open:
            return kept_open
        if validated.get("cleared"):
            return _cleared_state(validated["cleared"])
        return (
            "fixed",
            f"{validated['provider'] or 'retest'} read {validated['version']}, at or above the fix",
            validated["at"],
        )
    if validated and validated.get("status") == "below_fixed":
        return (
            "exposed",
            f"{validated['provider'] or 'retest'} read {validated['version']}, below the fix",
            validated["at"],
        )
    status = row.get("version_status")
    # #6757: a device that runs several products names the one below its fix.
    named = ", ".join(row.get("below_fix") or ())
    below = f"runs {named}, below its fix" if named else _BELOW_FIX
    if copy:
        below = f"{_other_copy(copy)}, below the fix"
    shared = bool(row.get("ambiguous")) and not row.get("asset_id")
    if shared:
        below = f"name carried by {_carriers(row.get('inventory_matches'))}, one of them {below}"
    if open_sources:
        first = open_sources[0]
        # #6720: the older copy the source reports is what a person updates, so it is named first.
        reason = below if copy and status == "below_fixed" else f"{first['provider']} reports it open"
        return "exposed", reason, first.get("last_seen")
    fixed_sources = [s for s in row.get("sources") or () if s["state"] == "fixed"]
    newest_fixed = max((at for s in fixed_sources if (at := _proof_at(s))), default=None)
    held = unproven({"sources": held_sources})
    # #6632: only a version at or above the fix, read after the source's last listing, proves it fixed. A version
    # below it says nothing new: the inventory's date is its sync's, on a silent device too.
    old = row.get("old_reading") if status == "below_fixed" else None
    if status == "below_fixed" and any(s.get("below_fix") for s in held_sources):
        # #6688: a computer enrolled again is not silent: its version was read since, and it is below the fix.
        if not old:
            return "exposed", below, row.get("reading_at")
        # #6723: that reading is old now. It still says more than a finding nobody assessed, and holds the close.
        if old["holds_close"]:
            return other_open or ("old_reading", old_reading.reason(old), old["at"])
    if unsettled:
        return other_open or ("not_proven", _unsettled_reason(unsettled), unsettled["at"])
    if held and not (status == "fixed" and _older(_newest(held_sources), row.get("reading_at"))):
        return other_open or held
    # #6694: a retest read a version no known fix can be compared with (a release line the case holds no fix for).
    # A line without a fix overrules an older "fixed"; a version that is only incomplete says nothing against it.
    unplaced = validated if validated and not validated.get("status") and validated.get("status_reason") else None
    if unplaced and unplaced["status_reason"] == VERSION_INCOMPLETE and (status == "fixed" or fixed_sources):
        unplaced = None
    if status == "below_fixed":
        # A source that reports it fixed after the inventory's reading wins: the latest reading is the state.
        # An undated inventory reading is never newer than a dated source.
        fixed_since = newest_fixed and (not row.get("reading_at") or _older(row.get("reading_at"), newest_fixed))
        if fixed_since:
            return kept_open or ("fixed", _fixed_reason(fixed_sources[0]), newest_fixed)
        if old:
            return other_open or ("old_reading", old_reading.reason(old), old["at"])
        return "exposed", below, row.get("reading_at")
    if kept_open:
        return kept_open
    if row.get("_in_part"):
        # #6705: the assets read are on the fix, another of that name is not read: nothing says which the case is about.
        return "no_data", ambiguous_reason(row.get("inventory_matches")), None
    if copy and status == "not_comparable" and not _copy_closed(copy, fixed_sources, row.get("reading_at")):
        # #6720: one copy on the fix never hides another whose release line has no known fix.
        return "fix_unknown", f"{_other_copy(copy)}, no fix known for its release line", row.get("reading_at")
    if unplaced and not any(_older(unplaced["at"], at) for at in (row.get("reading_at"), newest_fixed)):
        read_by = f"{unplaced['provider'] or 'retest'} read {unplaced['version']}"
        return "fix_unknown", f"{read_by}: {unplaced['status_reason']}", unplaced["at"]
    if status == "fixed" and row.get("_status_of_closed") and fixed_sources:
        # #7280: the version compared is the one the closed finding was on: the source's word is what is known today.
        return "fixed", _fixed_reason(fixed_sources[0]), row.get("reading_at") or newest_fixed
    if status == "fixed":
        each = "every inventory asset of this name " if shared else ""
        return "fixed", f"{each}runs a version at or above the fix", row.get("reading_at")
    # #6721: with no fix known for its Windows build, a closed finding settles the row only when the device moved past
    # the build it was found on (:func:`_build_gap`).
    if fixed_sources and not row.get("_unproven"):
        return "fixed", _fixed_reason(fixed_sources[0]), newest_fixed
    if status == "not_affected" or (row.get("in_inventory") and row.get("apart_reason") == "product_not_seen"):
        return "not_affected", "the inventory reads the device and the product is not on it", row.get("reading_at")
    # #6858: neither exposed nor fixed: the source dropped the finding, nothing else reads the asset.
    if dropped := _dropped_reason(row):
        return "no_data", dropped, None
    unnamed = row.get("inferred") or _asked_only(row)
    if led_by_checks and not unnamed and (row.get("asset_id") or not row.get("ambiguous")):
        # #6581: no version closes the case, so what is missing is a check, never a product, a fix or a source.
        by = next((s["provider"] for s in row.get("sources") or () if s["state"] == "listed"), None)
        return "to_check", f"{by} {LISTED_REASON}" if by else TO_CHECK_REASON, None
    if row.get("missing_fix_lines"):
        return "fix_unknown", no_line_reason(row["missing_fix_lines"]), row.get("reading_at")
    if row.get("running_versions"):
        return "fix_unknown", _undecided_reason(row), row.get("reading_at")
    if shared:
        # #6386: tested before "not in the inventory": the name is in the inventory, carried by several records.
        return "no_data", ambiguous_reason(row.get("inventory_matches")), None
    if not row.get("in_inventory"):
        # #6414: a gate name match the inventory does not resolve to one device: a person confirms the device.
        if _asked_only(row):
            return "no_data", ASKED_REASON, None
        reason = INFERRED_REASON if row.get("inferred") else "not in the inventory and no source reports it"
        return "no_data", reason, None
    if row.get("signal_version"):
        return "no_data", signal_version_reason(row["signal_version"]), None
    silent = _silent_since(row, now)
    if silent:
        return "no_data", f"no source has read the device since {silent[:10]}", silent
    if row.get("inferred"):
        return "no_data", INFERRED_REASON, None
    if _asked_only(row):
        return "no_data", ASKED_REASON, None
    if row.get("unread_reason") == "no_software_listed":
        return "no_data", NO_SOFTWARE_REASON, None
    return "no_data", "no source reports this product on the device", None


def _undecided_reason(row: Mapping[str, Any]) -> str:
    """What a "Fix unknown" row on a version misses (pure, #7280): what confirms its fix, else the fix itself."""
    missing = row.get("unconfirmed_fix") or {}
    if missing.get("kind") == "build":
        unread = missing["systems"]
        return f"{', '.join(unread)}: build not read, so {'its' if len(unread) == 1 else 'their'} fix is not confirmed"
    if missing.get("kind") == "range":
        return (
            f"{missing['version']} is later than the fix {missing['fix']}, but no affected range is stated, "
            "so it is not confirmed"
        )
    if missing.get("kind") == "reading":
        return "no current version read on the device, so the fix its source reports is not confirmed"
    return "version read, no fixed version known for this product or platform"


def _dropped_reason(row: Mapping[str, Any]) -> str | None:
    """What a row says when its source ignored or deleted the finding (#6858, pure); ``None`` when none did."""
    source = next((s for s in row.get("sources") or () if s["state"] in UNFIXED_STATES), None)
    return f"{source['provider']} {source['state']} the finding, no fix is proven" if source else None


def no_product_fix_reason(readings: Sequence[str]) -> str:
    """Why a device runs an affected product the case holds no fix for (#6757, pure); *readings* name it."""
    affected = "an affected version" if len(readings) == 1 else "affected versions"
    return f"runs {', '.join(readings)}, {affected} with no fix recorded on the case"


def no_line_reason(lines: list[str]) -> str:
    """The missing fact of a "Fix unknown" row on Windows build *lines* without a fix (#6721, pure)."""
    return f"no fix recorded for Windows build line{'s' if len(lines) != 1 else ''} {', '.join(lines)}"


#: #6414: the reason of a row the scope gate matched by name for the case's signals while no source reads it.
INFERRED_REASON = "matched by name by the scope gate, not confirmed by an owner; no source reports it"
#: #7276: the reason of a row only a pending evidence request of the case names, while no source reads it.
ASKED_REASON = "a pending evidence request of the case asks about it; no source reports it"
#: #7276: what a person does for the devices the case's pending evidence requests ask about.
ASKED_DECISION = "answer the pending evidence requests of the case"
#: #6772: the reason of a row whose asset the inventory holds without any software: absent there proves nothing.
NO_SOFTWARE_REASON = "the inventory lists no software on the device, so it cannot say whether the product is on it"
#: #6414: the blocker and the decision of a case whose table names no device at all.
NO_DEVICE_BLOCKER = "no device on the case"
NO_DEVICE_DECISION = (
    "name the devices of the case (the devices the scope gate matched, or the ones a source reports), "
    "or set the case apart or accept the risk"
)


def signal_version_reason(version: Any) -> str:
    """The reason of a row only the case's own signal reads the product on (#7056, pure): doubt, never "no source"."""
    return (
        f"a signal of the case reports version {version} on the device, the inventory does not list the product there"
    )


def _carriers(matches: Any) -> str:
    count = _num(matches)
    return f"{int(count)} inventory assets" if count and count > 1 else "several inventory assets"


def ambiguous_reason(matches: Any) -> str:
    """The reason of a row whose name several inventory assets carry (#6386, pure): never a guessed device."""
    return f"name carried by {_carriers(matches)}: a person picks the device"


def _is_ambiguous(row: Mapping[str, Any]) -> bool:
    return row.get("state") == "no_data" and bool(row.get("ambiguous")) and not row.get("asset_id")


def _devices(count: int) -> str:
    return f"{count} device{'s' if count != 1 else ''}"


def check_counts(rows: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    """The rows a check decides, per what closes them (pure, #6581): the counts the page writes its line from.

    ``checked`` and ``tested`` are proven exposed by a check or by a failed test, ``unnamed`` belong to a
    failure that names no asset, ``to_check`` have no check that settles them, ``mitigated`` await the fix.
    #7240: a device no check speaks for is counted under what ends its open issues instead (``ends_by``).
    """
    out = dict.fromkeys(
        ("checked", "tested", "unnamed", "evaluation", "control_read", "validation", "to_check", "mitigated"), 0
    )
    for row in rows:
        state, check = row["state"], row.get("check") or {}
        if state == "exposed" and row.get("by_check"):
            out["tested" if check.get("test") else "checked"] += 1
        elif state == "to_check":
            out[
                "unnamed" if check.get("result") == "unnamed" else (not check and row.get("ends_by")) or "to_check"
            ] += 1
        elif state == "mitigated":
            out["mitigated"] += 1
    return out


def _check_parts(counts: Mapping[str, int]) -> list[str]:
    parts: list[str] = []
    if counts["checked"]:
        parts.append(f"a new check no longer finds the exposure on {_devices(counts['checked'])}")
    if counts["tested"]:
        parts.append(f"a new test passes on {_devices(counts['tested'])}")
    if counts["unnamed"]:
        parts.append(
            f"a new check clears {_devices(counts['unnamed'])} (the last one failed without naming which is exposed)"
        )
    if counts["evaluation"]:
        parts.append(f"the daily inventory evaluation finds the gap ended on {_devices(counts['evaluation'])}")
    if counts["control_read"]:
        parts.append(
            f"the read of the control no longer lists {_devices(counts['control_read'])} and a validation confirms it"
        )
    if counts["validation"]:
        parts.append(f"a validation passes on {_devices(counts['validation'])}")
    if counts["to_check"]:
        parts.append(f"a check clears {_devices(counts['to_check'])} still to check")
    if counts["mitigated"]:
        parts.append(f"the permanent fix is proven on {_devices(counts['mitigated'])}, only mitigated today")
    return parts


def _asked_only(row: Mapping[str, Any]) -> bool:
    """Whether only a pending evidence request of the case names *row*: no finding sits on it (pure, #7276)."""
    return bool(row.get("asked")) and row.get("added_by") is None


def _mark_case_rows(rows: Iterable[dict[str, Any]]) -> None:
    """Set ``on_case`` on each row (#6724): the devices of the case are those its members name, and those a check of a
    case no version closes proved exposed (#7484, ``case_check_evidence.proven_devices``).

    A case with none of them is about what is left: the hosts its validations ran on (its device count, #2395),
    else the devices its findings sit on and the ones its evidence requests ask about (#7276), else the ones the
    inventory adds. A table with rows never counts 0 devices.
    """
    rows = list(rows)
    groups = (
        [r for r in rows if not r["joined"] and r["added_by"] is None and not r.get("asked")],
        [r for r in rows if r["added_by"] == ADDED_BY_VALIDATION],
        [r for r in rows if r["added_by"] == ADDED_BY_FINDING or r.get("asked")],
        rows,
    )
    of_case = {id(r) for r in next((g for g in groups if g), [])}
    for row in rows:
        row["on_case"] = id(row) in of_case


def on_case(row: Mapping[str, Any]) -> bool:
    """Whether *row* is a device of the case; a row no fold marked is one (pure, #6724)."""
    return bool(row.get("on_case", True))


def _reported_open(row: Mapping[str, Any]) -> bool:
    """Whether a source still holds a finding open on *row*, on any product (pure)."""
    return any(s["state"] in ("open", "listed") for s in row.get("sources") or ()) or any(
        _sub_state(o) == "exposed" for o in row.get("other_products") or ()
    )


def open_at_source(row: Mapping[str, Any]) -> bool:
    """Whether a source still reports *row* open for the flaw of the case, on any product (pure, #6338)."""
    return row["state"] != "accepted" and (
        (row["state"] == "exposed" and any(s["state"] == "open" for s in row["sources"]))
        or any(o["state"] == "exposed" for o in row["other_products"])
    )


def still_exposed(row: Mapping[str, Any], *, open_member: bool) -> bool:
    """Whether a pass that leaves *row* out may not close the case (pure, #7279).

    A source reports it open, or it is a device of the case and its state is ``exposed``. A device no finding and no
    reading speaks for rests on the member that names it (*open_member*). One a source stopped listing, or whose old
    reading alone is below the fix, is no proof of a current exposure.
    """
    if open_at_source(row):
        return True
    if row["state"] in SETTLED_STATES or not on_case(row) or row.get("inferred"):
        return False
    unread = row["state"] in {"no_data", "to_check", "fix_unknown"} and not row["sources"] and not row["other_products"]
    return row["state"] == "exposed" or (open_member and unread)


def _dropped(row: Mapping[str, Any]) -> bool:
    """Whether *row* has no data only because its source ignored or deleted the finding (#6858, pure)."""
    reason = row.get("state_reason")
    return bool(row["state"] == "no_data" and reason and reason == _dropped_reason(row) and not _reported_open(row))


def _to_act_on(row: Mapping[str, Any], *, closed: bool) -> bool:
    """Whether *row* still asks something of a person; on a *closed* case, not one its source dropped (#6858, pure)."""
    return row["state"] not in SETTLED_STATES and not (closed and _dropped(row))


def holds_close(row: Mapping[str, Any]) -> bool:
    """Whether the close waits for *row*, a device that is not on the case (pure, #6724).

    What ``ctem_case_unaffected_close`` waits for: a device the inventory adds below the fix unless it set it aside
    (#6723), and one a finding of the case is still open on. A host only a validation ran on holds nothing: one a check
    proved exposed is a device of the case (#7484), which :func:`still_exposed` weighs.
    """
    if row["state"] in SETTLED_STATES:
        return False
    if row.get("joined"):
        return row["state"] != "old_reading" or bool((row.get("old_reading") or {}).get("holds_close", True))
    return row.get("added_by") == ADDED_BY_FINDING and _reported_open(row)


#: The counts :func:`_added_sentence` gives of the devices the close waits for, or not.
_ADDED_COUNTS = ("added_holding", "added_joined", "added_finding", "added_free")


def _added_sentence(added: list[Mapping[str, Any]], *, joined_more: int, closed: bool) -> tuple[str, dict[str, int]]:
    """What the closing line says of the devices that are not on the case, and its counts (pure, #6724).

    ``added_holding`` is how many the close waits for, split by what added them (``added_joined``, ``added_finding``);
    ``added_free`` is how many it does not wait for, the old readings set aside left out.
    ``added_left`` is how many are still to act on, whatever they hold.
    """
    left = [r for r in added if _to_act_on(r, closed=closed)]
    counts = {"added_left": len(left) + joined_more, **dict.fromkeys(_ADDED_COUNTS, 0)}
    if closed:
        count = counts["added_left"]
        verb = "is" if count == 1 else "are"
        return (f" {_devices(count)} not on this case {verb} still to act on." if count else ""), counts
    holding = [r for r in left if holds_close(r)]
    counts["added_joined"] = sum(1 for r in holding if r.get("joined")) + joined_more
    counts["added_finding"] = sum(1 for r in holding if r.get("added_by") == ADDED_BY_FINDING)
    why = [
        (counts["added_joined"], "the inventory reads below the fix"),
        (counts["added_finding"], "a finding is still open on"),
    ]
    count = counts["added_holding"] = sum(n for n, _why in why)
    text = ""
    if count:
        reasons = ", ".join(f"{n} {reason}" for n, reason in why if n)
        text = f" The close also waits for {_devices(count)} not on this case: {reasons}."
    # The ones set aside for their old reading have their own sentence.
    free = sum(1 for r in left if r["state"] != "old_reading" or not r.get("joined")) - sum(
        1 for r in holding if r["state"] != "old_reading" or not r.get("joined")
    )
    if free:
        text += f" {_devices(free)} not on this case {'does' if free == 1 else 'do'} not hold the close."
    counts["added_free"] = free
    return text, counts


#: #7569: what keeps a case open whose repository the inventory reads on its default branch alone, and what settles it.
BRANCHES_BLOCKER = "the scoping names repository branches the inventory does not read"
BRANCHES_DECISION = "check the fix on those branches and record a validation, or close the findings at their source"
#: A failed read of those branches is no proof that none is left: the recompute holds the case too.
BRANCHES_UNREAD_BLOCKER = "the repository branches the scoping names could not be read"

#: What a "Fix unknown" device misses when the case holds its fix (#7280, ``unconfirmed_fix``).
_UNCONFIRMED = ("build", "range", "reading")


def _fix_decision(no_fix: int, unconfirmed: Mapping[str, int]) -> str:
    """What settles the "Fix unknown" devices of the case (pure, #7280): a fix already recorded is never asked for."""
    if not any(unconfirmed.values()):
        return "set the fixed version of the product"
    if not no_fix and not unconfirmed["range"]:
        return "read the current version of those devices (inventory sync or a retest)"
    if not no_fix and unconfirmed["range"] == sum(unconfirmed.values()):
        return "have a source state the affected range"
    return "give what the state of each device says is missing"


def _added_decision(no_fix: int, others: int, *, no_range: int = 0) -> str:
    """What a person can do for the devices beside the case no fix alone settles (pure, #6724).

    A new reading never settles a device whose fix is not known, and no screen accepts the risk on a device that is
    not on the case: neither is ever advised.
    """
    if no_range:
        return "give what the state of each device that is not on this case says is missing"
    if not no_fix:
        return "read the devices that are not on this case again"
    if not others:
        return "set the fixed version of the product for the devices that are not on this case"
    return (
        "set the fixed version of the product for the devices that are not on this case and lack one, "
        "and read the others again"
    )


def hold_when_alone(rows: Iterable[dict[str, Any]]) -> None:
    """Make the old readings hold the close when the case has nothing else (#6723).

    A device set aside settles nothing (``case_unaffected_close.settles``): a case left with those alone stays
    open, so each of its rows says it needs a new reading, as the closing line does.
    """
    rows = list(rows)
    if any(r["state"] != "old_reading" or r["old_reading"]["holds_close"] for r in rows):
        return
    for row in rows:
        row["old_reading"] = {**row["old_reading"], "holds_close": True}
        row["state_reason"] = old_reading.reason(row["old_reading"])


def old_reading_counts(rows: Iterable[Mapping[str, Any]]) -> dict[str, int | None]:
    """The ``old_reading`` rows that hold the close and the ones that do not, with the staleness threshold (#6723, pure)."""
    old = [r.get("old_reading") or {} for r in rows if r["state"] == "old_reading"]
    holding = sum(1 for o in old if o.get("holds_close", True))
    days = next((o["stale_after_days"] for o in old if "stale_after_days" in o), None)
    return {"holding": holding, "released": len(old) - holding, "stale_after_days": days}


def closing(
    rows: Iterable[Mapping[str, Any]],
    *,
    ids_only: int = 0,
    fix_label: str | None = None,
    case_state: str | None = None,
    accepted_until: Any = None,
    not_listed: int = 0,
    cap: int | None = None,
    led_by_checks: bool = False,
    joined_more: int = 0,
    asked_more: int = 0,
    matched_at_least: int | None = None,
    branches: Iterable[str] | None = (),
) -> dict[str, Any]:
    """What closes the case, computed from its rows (pure, #6338): counts, one sentence, and what blocks it.

    #6724: the counts and the first sentence are about the devices of the case alone. The devices listed beside it
    (``on_case`` false, *joined_more* of them past the read's cap) are named apart: ``added_holding`` counts the ones
    the close waits for (:func:`holds_close`).

    ``closable`` is false when no path closes it: a device whose fix is not known, or a device no
    source reads, keeps it open until a person decides; ``decision`` names that decision. A device not proven
    fixed (#6632) keeps it open too, until it reports again or a person decides. #6723: so does a device last read
    below the fix whose reading is old, unless nothing can read it again (``old_reading.holds_close`` false): those
    are counted apart and the sentence says they do not hold the close. A case whose
    risk a person accepted (*case_state* ``accepted_risk``) does not close at its next check: the sentence
    says until when the acceptance holds and that the case reopens then (``accepted`` true).

    #6385: *not_listed* devices the case names past the inventory read's *cap* have no row; the sentence
    names them, ``closable`` stays false while any is left, so a count never reads as the whole case.

    #6581: on a case *led_by_checks* a check closes a row, never a version: ``checks`` serves the counts
    (:func:`check_counts`), with ``closed`` true and the ``unproven`` devices once the case is resolved. A
    device proven exposed or still to check is a condition of the close, never a decision to set it apart.

    #6724: a closed case (``closed`` true) waits for nothing: the sentence says it is closed, and ``case_left`` is how
    many of its own devices are still to act on all the same. #6858: the ones whose source ignored or deleted the
    finding are not, ``case_dropped`` counts them and the sentence says nothing proves it fixed there.

    #7276: an open case waits for the answer on each device its evidence requests ask about (``asked``, *asked_more* of
    them past the cap), whatever its row says; the ones with no data (``asked_no_data``) are counted there alone.
    *matched_at_least*: the rows are a sample of the devices the scope gate matched, and the sentence says so.

    #7569: *branches* the scoping names that the inventory did not read keep an open case open, whatever its rows say.
    ``None`` when they could not be read: the case stays open too (``branches_unread``).
    """
    every_row = list(rows)
    rows, added = [r for r in every_row if on_case(r)], [r for r in every_row if not on_case(r)]
    apart_text, added_counts = _added_sentence(added, joined_more=joined_more, closed=case_state in _CLOSED_STATES)
    added_holding = added_counts["added_holding"]
    # #6839: a check can also prove a mitigation on a case its versions close: its permanent fix is still owed.
    owed = case_state not in _CLOSED_STATES and any(r["state"] == "mitigated" for r in rows)
    checks: dict[str, Any] | None = None
    if led_by_checks or owed:
        checks = {**check_counts(rows), "closed": False, "unproven": 0}
    past_cap = max(0, int(not_listed or 0))
    past_cap_blocker = (
        f"{past_cap} device{'s' if past_cap != 1 else ''} not read past the {cap}-device cap"
        if past_cap and cap
        else f"{past_cap} device{'s' if past_cap != 1 else ''} not read past the cap"
    )
    if case_state == "accepted_risk":
        until = str(accepted_until or "")[:10] or None
        counts = {s: sum(1 for r in rows if r["state"] == s) for s in STATES}
        text = (
            f"The risk is accepted until {until}: the case reopens then, unless the devices are fixed."
            if until
            else "The risk is accepted: the case reopens when the acceptance ends, unless the devices are fixed."
        )
        # #6369: a device joined from the inventory below the fix is outside the decision: say so, never hide it.
        # #6723: an old reading below the fix is outside it all the same.
        uncovered = [r for r in every_row if r.get("joined") and r["state"] in ("exposed", "old_reading")]
        outside = len(uncovered) + joined_more
        blockers: list[str] = []
        # #6724: the devices past the cap are the case's own, so the acceptance covers them like the listed ones.
        if past_cap:
            blockers.append(past_cap_blocker)
            text += (
                f" {past_cap_blocker[0].upper()}{past_cap_blocker[1:]}: not listed in this table, "
                f"the acceptance covers {'it' if past_cap == 1 else 'them'} too."
            )
        if outside:
            blocker = (
                f"{outside} device{'s' if outside != 1 else ''} outside the accepted risk "
                f"run{'s' if outside == 1 else ''} below the fix"
            )
            blockers.append(blocker)
            covers = "it" if outside == 1 else "them"
            text += f" {blocker[0].upper()}{blocker[1:]}: the acceptance does not cover {covers}."
        # #6724: nor does it cover any other device that is not on the case.
        if others := sum(1 for r in added if r["state"] not in SETTLED_STATES and r not in uncovered):
            blocker = f"{_devices(others)} not on this case still to act on"
            blockers.append(blocker)
            text += f" {blocker}: the acceptance does not cover {'it' if others == 1 else 'them'}."
        return {
            "counts": counts,
            "closable": False,
            "text": text,
            "blockers": blockers,
            "decision": None,
            "accepted": True,
            "accepted_until": until,
            # An accepted case waits for no device: what it does not cover is still to act on.
            **added_counts,
            **dict.fromkeys(_ADDED_COUNTS, 0),
            "added_unsettled": 0,
            "added_fix_unknown": 0,
            "added_no_range": 0,
            "closed": False,
            "case_left": 0,
            "case_dropped": 0,
            "not_listed": past_cap,
            "asked": 0,
            "asked_no_data": 0,
            "branches_not_read": [],
            "branches_unread": False,
            "checks": checks,
        }
    counts = {s: 0 for s in STATES}
    below = by_source = 0
    for row in rows:
        counts[row["state"]] = counts.get(row["state"], 0) + 1
        if row["state"] == "exposed" and not row.get("by_check"):
            if any(s["state"] == "open" for s in row.get("sources") or ()) or any(
                _sub_state(o) == "exposed" for o in row.get("other_products") or ()
            ):
                by_source += 1
            else:
                below += 1
    # #6386: a device whose name several inventory records carry is counted apart from the devices with no data.
    closed = case_state in _CLOSED_STATES
    asked_rows = [] if closed else [r for r in rows if r.get("asked")]
    asked = 0 if closed else len(asked_rows) + asked_more
    asked_no_data = sum(1 for r in asked_rows if r["state"] == "no_data")
    ambiguous = sum(1 for row in rows if _is_ambiguous(row) and (closed or not row.get("asked")))
    no_data = counts["no_data"] - asked_no_data - ambiguous + ids_only
    parts: list[str] = []
    if below:
        target = f"at or above {fix_label}" if fix_label else "at or above the fix"
        parts.append(f"{below} device{'s' if below != 1 else ''} {'is' if below == 1 else 'are'} {target}")
    if by_source:
        parts.append(f"the sources stop reporting it on {by_source} device{'s' if by_source != 1 else ''}")
    if checks is not None:
        parts += _check_parts(checks)
    blockers: list[str] = []
    if asked:
        blockers.append(f"the case waits for an answer on {_devices(asked)} its evidence requests ask about")
    # #6721: the Windows build lines the case holds no fix for, the missing fact a person or a source must give.
    missing = sorted({line for r in rows for line in r.get("missing_fix_lines") or ()})
    # The "Fix unknown" devices the fixes of those lines do not settle: no build line is known for them, or they also
    # run an affected product (#6757) or an older copy (#6720) with no known fix.
    no_line = sum(
        1
        for r in rows
        if missing
        and r["state"] == "fix_unknown"
        and not r.get("unconfirmed_fix")
        and (not r.get("missing_fix_lines") or r.get("affected_no_fix") or r.get("second_copy"))
    )
    # #7280: the case holds the fix of these: what is missing is a build, a reading of today or an affected range.
    unconfirmed = {
        kind: sum(1 for r in rows if (r.get("unconfirmed_fix") or {}).get("kind") == kind) for kind in _UNCONFIRMED
    }
    no_fix_known = counts["fix_unknown"] - sum(unconfirmed.values())
    if no_fix_known:
        others = f"; {_devices(no_line)} not settled by it" if no_line else ""
        what = f" ({no_line_reason(missing)}{others})" if missing else ""
        blockers.append(f"{_devices(no_fix_known)} with no known fix{what}")
    if any(unconfirmed.values()):
        blockers.append(f"{_devices(sum(unconfirmed.values()))} whose fix is not confirmed")
    if ambiguous:
        blockers.append(f"{ambiguous} device{'s' if ambiguous != 1 else ''} with an ambiguous name")
    unlisted = sum(
        1
        for r in rows
        if r["state"] == "no_data" and r.get("state_reason") == NO_SOFTWARE_REASON and (closed or not r.get("asked"))
    )
    if no_data:
        why = f" (no software listed in the inventory on {unlisted})" if unlisted else ""
        blockers.append(f"{no_data} device{'s' if no_data != 1 else ''} with no data{why}")
    held = counts["not_proven"]
    if held:
        # #6749: a retest and the inventory that differ with no date to order them, apart from a source gone quiet.
        undated = sum(1 for r in rows if r["state"] == "not_proven" and (r.get("validated") or {}).get("unsettled_by"))
        reasons = ["the source gave no newer assessment"] if held > undated else []
        reasons += ["no date says whether the check or the inventory is newer"] if undated else []
        blockers.append(f"{_devices(held)} not proven fixed ({', or '.join(reasons)})")
    # #6723: only a device the inventory adds is set aside, so the ones that do not hold the close are all counted.
    old = {**old_reading_counts(every_row), "holding": old_reading_counts(rows)["holding"]}
    if old["holding"]:
        blockers.append(f"{_devices(old['holding'])} last read below the fix, waiting for a new reading")
    unread_branches = [] if closed else list(branches or ())
    branches_unread = branches is None and not closed
    if unread_branches:
        blockers.append(f"{BRANCHES_BLOCKER} ({', '.join(unread_branches)})")
    if past_cap:
        blockers.append(past_cap_blocker)
    unread_alone = branches_unread and not blockers
    if branches_unread:
        blockers.append(BRANCHES_UNREAD_BLOCKER)
    # #6414: an empty set is never "every device is fixed": a case whose table names no device stays open.
    empty = not rows and not no_data and not past_cap
    if empty:
        blockers.append(NO_DEVICE_BLOCKER)
    # What a closed case leaves to act on among its own devices, the ones without a row included.
    case_left = sum(1 for r in rows if _to_act_on(r, closed=closed)) + ids_only + past_cap
    case_dropped = sum(1 for r in rows if _dropped(r)) if closed else 0
    closable = not (
        counts["fix_unknown"]
        or no_data
        or ambiguous
        or held
        or old["holding"]
        or past_cap
        or empty
        or asked
        or unread_branches
        or branches_unread
    )
    if empty:
        text = "No device is named on the case: a person names them, sets the case apart or accepts the risk."
    elif closed and checks is not None:
        checks.update(closed=True, unproven=case_left)
        text = (
            f"The case is closed, but no check proves it fixed on {_devices(case_left)}."
            if case_left
            else "The case is closed."
            if case_dropped
            else "Every device of the case is fixed, not exposed or accepted: the case is closed."
        )
    elif closed:
        text = (
            f"The case is closed, but {_devices(case_left)} of the case {'is' if case_left == 1 else 'are'} "
            "still to act on."
            if case_left
            else "The case is closed."
            if case_dropped
            else "Every device of the case is fixed, not affected or accepted: the case is closed."
        )
    elif not parts and not blockers and counts["closed"]:
        # #7240: closed on the case proves no fix, so it is never said.
        text = "No device of the case is left to act on."
    elif not parts and not blockers and added_holding:
        text = "Every device of the case is fixed, not affected or accepted."
    elif not parts and not blockers:
        every = "Every other device" if old["released"] else "Every device"
        if added_counts["added_left"]:
            every = "Every device of the case"
        text = f"{every} is fixed, not affected or accepted: the case closes at its next check."
    elif parts:
        alone = checks is not None and checks["evaluation"] and len(parts) == 1 and not blockers and not added_holding
        lead = "Closes by itself when " if alone else "Closes when "
        text = lead + " and ".join(parts) + ("; " + ", ".join(blockers) if blockers else "") + "."
    else:
        lead = "No device left to fix" if checks is None and not asked else "No device is proven exposed"
        # The next read of the branches settles it, not a person.
        end = "the case stays open" if unread_alone else "a person decides"
        text = f"{lead}, but " + ", ".join(blockers) + f": {end}."
    if case_dropped:
        text += (
            f" The source ignored or deleted the finding on {_devices(case_dropped)}: nothing proves it fixed there."
        )
    silence = old["stale_after_days"]
    if old["released"] and silence is not None and not closed:
        one = old["released"] == 1
        text += (
            f" {_devices(old['released'])} last read below the fix {'does' if one else 'do'} not hold the close: "
            f"{'its' if one else 'their'} source no longer returns {'it' if one else 'them'}, "
            f"{old_reading.left_aside(silence, one=one)}."
        )
    if matched_at_least and not closed:
        text += (
            f" The scope gate matched at least {_devices(matched_at_least)} by software name: "
            f"{len(rows)} {'is' if len(rows) == 1 else 'are'} listed."
        )
    text += apart_text
    decision = None
    if counts["fix_unknown"]:
        decision = f"{_fix_decision(no_fix_known, unconfirmed)}, or accept the risk on those devices"
    elif ambiguous or no_data or held or old["holding"]:
        decisions = []
        if ambiguous:
            decisions.append(
                "pick the device among the matching records, merge the same-name records, or set the row apart"
            )
        if no_data:
            # #6772: an asset no source can list software on is never read by a sync: a retest or a person answers.
            never = "; where no source lists software, check the product on the device itself" if unlisted else ""
            decisions.append(f"read those devices (inventory sync or a retest), or set them apart{never}")
        if held:
            decisions.append(
                "have the devices not proven fixed report again or retest them, else set them apart or accept the risk"
            )
        if old["holding"]:
            decisions.append("read the devices with an old reading again, or set them apart")
        decision = "; ".join(decisions)
    elif past_cap:
        decision = "review the devices past the cap (split the case or read them), or set them apart"
    elif empty:
        decision = NO_DEVICE_DECISION
    if unread_branches:
        decision = f"{decision}; {BRANCHES_DECISION}" if decision else BRANCHES_DECISION
    if asked:
        decision = f"{ASKED_DECISION}; {decision}" if decision else ASKED_DECISION
    # #6724: a device beside the case the close waits for, whose state no fix alone settles, needs a person too.
    open_rows = [
        r
        for r in added
        if case_state not in _CLOSED_STATES
        and r["state"] in ("fix_unknown", "no_data", "not_proven", "old_reading")
        and holds_close(r)
    ]
    kinds = [(r.get("unconfirmed_fix") or {}).get("kind") for r in open_rows]
    unsettled, no_range = len(open_rows), kinds.count("range")
    # #7280: a new reading settles the ones whose build or version of today is missing.
    no_fix = sum(1 for r, kind in zip(open_rows, kinds, strict=True) if r["state"] == "fix_unknown" and not kind)
    if unsettled:
        closable = False
        blockers.append(f"{_devices(unsettled)} not on this case to settle")
        decision = decision or _added_decision(no_fix, unsettled - no_fix, no_range=no_range)
    return {
        "counts": counts,
        "closable": closable,
        "text": text,
        "blockers": blockers,
        "missing_fix_lines": missing,
        "fix_unknown_without_line": no_line,
        # #6723: the old readings, the ones that hold the close apart from the ones that do not.
        "old_reading": old,
        "decision": decision,
        "accepted": False,
        "accepted_until": None,
        **added_counts,
        "added_unsettled": unsettled,
        "added_fix_unknown": no_fix,
        "added_no_range": no_range,
        "fix_unconfirmed": unconfirmed,
        "closed": closed,
        "case_left": case_left if closed else 0,
        "case_dropped": case_dropped,
        "not_listed": past_cap,
        "asked": asked,
        "asked_no_data": asked_no_data,
        "branches_not_read": unread_branches,
        "branches_unread": branches_unread,
        "checks": checks,
    }


def own_lines(product: str | None, fixes: Iterable[str] | str | None) -> str | None:
    """The family of an operating system whose *fixes* are release numbers, else ``None`` (pure, #6694, #6750).

    Its versions say their own release line, whatever release a name gives it. Fixes on builds are kept for the release
    each names, and a version takes the one of its build line.
    """
    known = [fixes] if isinstance(fixes, str) else list(fixes or ())
    return None if any(verdicts.on_a_build(f) for f in known) else systems.family_of(product)


def product_fix_keys(products: Iterable[tuple[str, Fix | None]]) -> dict[str, Fix]:
    """Folded product name to its fix, for every name a reading of that product is written under (pure, #6338).

    A map product is written under its own name and its plain name (``Microsoft Edge (Chromium-based)`` is
    ``Microsoft Edge``). #6694: an operating system is written under every name of it.
    """
    out: dict[str, Fix] = {}
    for product, fix in products:
        if not fix or not str(product or "").strip():
            continue
        names = [str(product), case_versions.plain_name(str(product))]
        if family := systems.bare(product) or own_lines(product, _fixes(fix)):
            names += systems.names_of(family)
        for name in names:
            out.setdefault(folded_text.fold(name.replace("_", " ")), fix)
    return out


def _build_line_fix(reading: str, fix_keys: Mapping[str, Fix]) -> Fix | None:
    """The highest fix *fix_keys* hold for the build line of a system's *reading*, else ``None`` (pure, #6721)."""
    of_system, build = case_versions.system_reading(reading)
    if not of_system or build is None:
        return None
    name = reading.replace(build, " ")
    fixes = [f for label, fix in fix_keys.items() if systems.same(label, name) for f in _fixes(fix)]
    own = [f for f in fixes if verdicts.build_line(f) == verdicts.build_line(build)]
    return verdicts.fix_for_line(build, own)


def _build_gap(row: Mapping[str, Any], builds: Iterable[str]) -> bool:
    """Whether no closed finding proves *row* patched on its *builds*, no fix being known there (pure, #6721)."""
    known = list(builds)
    return not known or not all(verdicts.moved_past(b, row["_closed_on"]) for b in known)


def fix_of_reading(reading: Any, fix_keys: Mapping[str, Fix]) -> Fix | None:
    """The fix of the product a reading names (``Microsoft Edge WebView2 Runtime 149.0``), else ``None`` (pure).

    The longest product name the reading starts with wins, so ``Windows 11 23H2`` never takes the fix of
    ``Windows 11``. ``macOS Server 5`` never takes the fix of macOS (#6694). #6721: a system's build takes the fix of
    its own build line, recorded under any name of that system (:func:`_build_line_fix`).
    """
    if (own_line := _build_line_fix(str(reading or ""), fix_keys)) is not None:
        return own_line
    text = folded_text.fold(str(reading or "").replace("_", " "))
    best = _name_of_reading(text, fix_keys)
    if best and systems.named(best) and not systems.named(text.removesuffix(" unknown")):
        return None
    return fix_keys[best] if best else None


def _product_named(reading: str, fix_keys: Mapping[str, Fix]) -> str:
    """The product a *reading* names, without its version, else the reading itself (pure, #6720)."""
    return _name_of_reading(folded_text.fold(reading.replace("_", " ")), fix_keys) or reading


def _name_of_reading(reading: str, names: Iterable[str]) -> str | None:
    """The longest of *names* a folded *reading* starts with, else the one it spells otherwise (pure, #6720)."""
    held = list(names)
    if best := max((n for n in held if reading == n or reading.startswith(n + " ")), key=len, default=None):
        return best
    by_program = {program_names.program_key(n): n for n in reversed(held)}
    words = program_names.program_words(reading).split(" ")
    return next(
        (
            n
            for cut in range(len(words), 0, -1)
            if (n := by_program.get(program_names.program_key(" ".join(words[:cut]))))
        ),
        None,
    )


def _no_line_fix(reading: str, build: str, fix_keys: Mapping[str, Fix]) -> bool:
    """Whether *reading* is of a system at *build* and the case holds no fix for its build line (pure, #6757)."""
    named = reading if build in reading else f"{reading} {build}"
    return ctem_case_products.is_system(reading) and _build_line_fix(named, fix_keys) is None


def _below_own_fix(reading: str, fix_keys: Mapping[str, Fix], flaw: Any = None) -> bool:
    """Whether the version a *reading* names is below the fix of the product it names (pure, #6757)."""
    fix = fix_of_reading(reading, fix_keys)
    return fix is not None and _status_of(reading, [reading], fix, flaw)[0] == "below_fixed"


def _status_of(
    product: str | None, versions: Iterable[str], fix: Any, flaw: Any = None
) -> tuple[str | None, str | None, str | None]:
    """``(status, reason, fix)`` of the *versions* one device runs against *fix* (pure, #6694).

    Each version is compared with the fix of its own release line (``case_versions.status_on_own_line``, the
    rule of the inventory reads). One below its fix is below; with several lines, or on an operating system, one that cannot be
    compared keeps the device from reading fixed, and *reason* says why. The fix is the one of the version that
    decided. ``None`` status: nothing was compared. *flaw*: ``case_flaw.CaseFlaw``.
    """
    fixes = _fixes(fix)
    system = own_lines(product, fixes) is not None
    lined = system or len(fixes) > 1 or any(verdicts.on_a_build(f) for f in fixes)
    read = []
    for given in versions:
        version = _version_of(given, system)
        if fixes and (verdicts.read_version(version)[0] if system else _is_version(version)):
            read.append(case_versions.status_on_own_line(product, version, fixes, flaw or case_flaw.NO_FLAW))
    for wanted in ("below_fixed", "not_comparable", "fixed"):
        hit = next((r for r in read if r[0] == wanted), None)
        if hit is not None and (wanted != "not_comparable" or lined or hit[1]):
            status, reason, own = hit
            return status, (reason or VERSION_INCOMPLETE) if status == "not_comparable" else None, own
    return None, None, None


def _every(fix_keys: Mapping[str, Fix]) -> list[str]:
    return [f for fix in fix_keys.values() for f in _fixes(fix)]


def _validated_by_asset(
    validations: Any,
    products: list[str],
    fix: Any,
    fix_keys: Mapping[str, Fix] | None = None,
    fix_product: str | None = None,
    *,
    package: bool = False,
    flaw: Any = None,
) -> dict[str, dict[str, Any]]:
    """Per asset name key, the newest conclusive reading of the case product a validation recorded (pure).

    #6338: on a case of several products the reading is compared with the fix of the product it names, else with
    *fix*, the one of *fix_product*. #6694: a version no fix can be compared with has no ``status``;
    ``status_reason`` says why.
    """
    out: dict[str, dict[str, Any]] = {}
    for read in validated_versions.validated_versions(validations):
        name = folded_text.fold(read.get("asset"))
        if not name or name in out:
            continue
        product = read.get("product") or ""
        named_as = {"software": product, "software_product": product}
        if product and products and not ctem_case_products.is_case_product(named_as, products, package=package):
            continue
        build = _device_build(read["version"], product)
        # A build a retest names no product for is the one of the system the case is about.
        about = product or (
            only.pop() if len(only := {f for p in products if (f := systems.family_of(p))}) == 1 else ""
        )
        named = f"{about} {build}" if build and about else product
        own = fix_of_reading(named, fix_keys) if fix_keys and named else None
        status, reason, _line = _status_of(product if own else fix_product, [read["version"]], own or fix, flaw)
        if status is None and build and fix_keys and any(verdicts.on_a_build(f) for f in _every(fix_keys)):
            reason = inventory_rows.FIX_NOT_KNOWN_FOR_LINE
        placed = status in {"below_fixed", "fixed"}
        out[name] = {**read, "status": status if placed else None, "status_reason": None if placed else reason}
    return out


def _as_retest(check: Mapping[str, Any]) -> dict[str, Any]:
    """The *check* that cleared a device with no version read, as the retest at the fix it stands for (pure, #6839)."""
    at = str(check["at"] or "")
    said = {"provider": check["provider"], "ref": check["ref"], "at": at}
    return {**said, "version": None, "status": "fixed", "cleared": check}


#: How a reading stands against the fix, and a version on a release line the case holds no fix for.
_PLACED = frozenset({"below_fixed", "fixed"})
_NO_LINE = "no_line"


def _statuses(labels: Iterable[str], fix_keys: Mapping[str, Fix], flaw: Any = None) -> set[str | None]:
    """How each reading stands against the fix of the product it names (pure)."""
    return {_status_of(label, [label], fix_of_reading(label, fix_keys), flaw)[0] for label in labels}


def _current_retest(
    row: Mapping[str, Any],
    builds: Sequence[str],
    *,
    reading: str | None,
    contact: str | None,
    labels: Iterable[str],
    fix_keys: Mapping[str, Fix],
    flaw: Any = None,
) -> dict[str, Any] | None:
    """The retest of *row* as the newest reading leaves it (pure, #6721, #6749), below the fix or at it alike.

    *reading* is how the inventory's reading is placed (:data:`_PLACED`, :data:`_NO_LINE`), ``None`` when it says
    nothing. The answer is ``None`` once a newer reading replaces the retest, or once a source reported fixed later
    what the retest read below the fix. It is the retest itself when it is the newest, when the reading agrees or is
    of another product, and when the device's last *contact* is before it: the inventory's date is then only its
    sync's. When the two differ and no date says which is newer, the retest settles nothing: ``unsettled_by`` holds
    what the inventory reads.

    The row's date is the newest of its products. The reading is newer when every one was read since the retest
    (``_read_since``, the date the close pass reads), or when its system's build is above the retest's: a device never
    goes back to a lower one, so a lower build needs the date.
    """
    retest: dict[str, Any] | None = row.get("validated")
    if not retest or retest.get("status") not in _PLACED:
        return retest
    status, at, read_at = retest["status"], retest["at"], row["reading_at"]
    build, read, every = _device_build(retest["version"], retest.get("product")), list(builds), list(labels)
    cleared = retest.get("cleared")
    if cleared:
        # #6839: a check that read no version is about every product of the case on the device.
        mine = every
    elif build:
        mine = [label for label in every if ctem_case_products.is_system(label)] if read else []
    elif len(set(fix_keys.values())) <= 1:
        mine = every
    else:
        own = fix_of_reading(retest.get("product"), fix_keys)
        mine = [label for label in every if own is not None and fix_of_reading(label, fix_keys) == own]
    others = [label for label in every if label not in mine]
    if status == "fixed" and reading == "below_fixed" and "below_fixed" in _statuses(others, fix_keys, flaw):
        # A retest of one product says nothing of another one of the case the inventory reads below its own fix.
        return None
    if _older(contact, at):
        return retest
    fixed_since = any(s["state"] == "fixed" and _older(at, _proof_at(s)) for s in row["sources"])
    if status == "below_fixed" and fixed_since:
        return None
    if reading is None or (read_at and not _older(at, read_at)):
        return retest
    if not mine:
        return retest
    higher = build is not None and all(fixed_versions.compare_versions(b, build) == 1 for b in read)
    if read_at and (_older(at, row["_read_since"]) or higher):
        # A retest at the fix the newer reading confirms still answers a source that listed the finding before it.
        return retest if status == reading == "fixed" else None
    if reading == status or (status == "fixed" and reading == "below_fixed" and fixed_since and not read_at):
        return retest
    if others and _statuses(mine, fix_keys, flaw) == {status}:
        # The inventory agrees on the product the retest read: another product of the case is what differs.
        return None
    if (copy := row.get("_second_copy")) and str(retest["version"]) in copy["fixed"]:
        # #6720: both read the copy on the fix; the older one beside it is what decides the row.
        return retest
    if cleared and cleared["result"] == "mitigated":
        # A mitigation leaves the version there: the reading below the fix stands until a date says the check is newer.
        return None
    return {**retest, "unsettled_by": mine}


def _builds_unread(
    labels: Iterable[str], built: Iterable[str], fix_keys: Mapping[str, Fix], flaw: Any, *, reported_fixed: bool
) -> list[str]:
    """The systems *labels* read without a build, when only that build is missing (pure, #7280).

    *built* names the systems the case holds the fix of a build for. Only the build is missing when a source reports
    the finding fixed (*reported_fixed*: nothing else keeps the row open), or when every other reading is at its fix.
    """
    read, systems_fixed = list(labels), list(built)
    unread = [
        label
        for label in read
        if case_versions.placed_by_build(label)
        and case_versions.system_reading(label)[1] is None
        and any(systems.same(name, label) for name in systems_fixed)
    ]
    others = [label for label in read if label not in unread]
    return unread if reported_fixed or _statuses(others, fix_keys, flaw) <= {"fixed"} else []


def _past_the_fix(labels: Iterable[str], fix_of: Callable[[str], Fix | None], flaw: Any) -> dict[str, str] | None:
    """The reading later than the one fix of its product that only an affected range can confirm (pure, #7280).

    ``None`` when a range is stated, when another reading is not at its fix, or when the product has several fixes or
    is an operating system: there the fix of the reading's own line is what is missing.
    """
    if flaw is not None and flaw.ranges:
        return None
    past = None
    for label in labels:
        fix = fix_of(label)
        status, reason, _own = _status_of(label, [label], fix, flaw)
        if status == "fixed":
            continue
        fixes = _fixes(fix)
        if reason != inventory_rows.FIX_NOT_KNOWN_FOR_LINE or len(fixes) != 1 or ctem_case_products.is_system(label):
            return None
        if (fixed_versions.compare_versions(_version_of(label, False), fixes[0]) or 0) <= 0:
            return None
        past = past or {"version": label, "fix": fixes[0]}
    return past


def fold(
    *,
    affected: Mapping[str, Any] | None,
    findings: Iterable[Mapping[str, Any]],
    branches: Iterable[str] | None = (),
    case_fixed_version: str | None = None,
    case_state: str | None = None,
    sources_unread: Iterable[str] = (),
    products: Iterable[tuple[str, Any]] = (),
    validations: Any = None,
    accepted_assets: Iterable[str] = (),
    all_accepted: bool = False,
    accepted_until: Any = None,
    now: datetime | None = None,
    remediation_kind: str | None = None,
    contacts: Mapping[str, str] | None = None,
    flaw: Any = None,
) -> dict[str, Any]:
    """The case's assets, one row each (pure).

    *affected* is the inventory read of the case (``case_versions.assets_for_case`` after its
    patch-case passes); *findings* are the case's findings as :func:`exposure_findings.with_asset`
    renders them. A finding joins the row of its inventory asset, else the row of the affected asset
    of the same name (or alias), else a row of its own named by its asset key. #6688: a finding on an inventory
    asset never joins, by its name, the row of another asset nor one several assets may stand for. A host known only by a
    raw device id is never a row: it is counted in ``ids_only``.

    #6338: *products* (``(product, fix)``, :func:`~app.services.ctem.assets.case_products.case_products`) split each row per product: a finding of
    another product is a sub-line (``other_products``); *validations* (the case's) give the newest reading
    a retest made, newer than a source's word (#6721, #6749: dropped once a newer reading replaces it, and settling
    nothing while no date says which is newer, :func:`_current_retest`); *accepted_assets* are the names of the
    assets whose risk a person accepted. Each row then carries ``state``, ``state_reason`` and ``state_at``
    (:func:`row_state`), and the table ``closing`` (:func:`closing`).

    #6581: *remediation_kind* says whether a version can close the case at all
    (``case_check_evidence.led_by_checks``). When none can, each row carries the newest ``check`` that
    speaks for it, ``by_check`` says its state rests on it, and the table is flagged ``led_by_checks``. #6839: on a
    patch or upgrade case only a row a check cleared with no version read carries them
    (``case_check_evidence.clearing_check``), the table keeps its version rules.

    #6688: *contacts* is each inventory asset's last contact, replaced records left out: the row's ``last_seen``.

    #6750: *flaw* is what the sources state on the case (``case_versions.flaw_of_case``).

    #6724: ``rows`` holds every device, ``on_case`` true on the ones of the case. Every count is about those alone, so
    ``total`` is the case's one device count; the others are counted in ``added``. ``open_at_source`` (what contradicts
    a closed case) and ``findings_unread`` alone cover both.
    """
    given = [(p, _fixes(f)) for p, f in products]
    # #6694: every fix of an operating system numbered by its releases, whatever name or release line it was recorded
    # under: a version takes its own line's.
    recorded: dict[str, list[str]] = {}
    for p, own in given:
        if family := own_lines(p, own):
            recorded.setdefault(family, []).extend(own)
    by_family = {family: verdicts.highest_per_system_line(fixes) for family, fixes in recorded.items()}
    product_fixes = [
        (p, ctem_case_products.as_fix(by_family[f] if (f := own_lines(p, own)) else own)) for p, own in given
    ]
    product_names = [p for p, _ in product_fixes]
    # #6338: a case of several products with their own fixes (a multi-product advisory) resolves each row's
    # fix from the product its running version names, never the first product's fix on every row.
    fix_keys = product_fix_keys(product_fixes)
    per_product = len(set(fix_keys.values())) > 1
    held = next(((p, f) for p, f in product_fixes if f), None)
    fix_product = held[0] if held else product_names[0] if product_names else None
    lined = None if per_product else own_lines(fix_product, _fixes(held[1] if held else case_fixed_version))
    fix: Fix | None = None
    if lined:
        fix = ctem_case_products.as_fix(
            verdicts.highest_per_system_line([*by_family.get(lined, ()), *_fixes(case_fixed_version)])
        )
    elif not per_product:
        fix = held[1] if held and isinstance(held[1], tuple) else case_fixed_version or (held[1] if held else None)
    # #6721: whether the case knows the fix of any build line of an operating system.
    built = [
        str(p)
        for p, own in [*given, (fix_product, _fixes(case_fixed_version))]
        if any(_device_build(f, p) for f in own)
    ]
    builds_known = bool(built)
    accepted = {folded_text.fold(a) for a in accepted_assets if folded_text.fold(a)}
    findings = list(findings)
    # #6720: a case whose findings are about packages compares every name as written.
    package = any(ctem_case_products.names_package(f) for f in findings)
    rows: dict[str, dict[str, Any]] = {}
    by_name: dict[str, str] = {}
    ids_only: dict[str, set[str]] = {}
    aliases: dict[str, list[str]] = {}
    # The rows the inventory read a version of; any other row's version comes from a source's finding.
    inventory_read: set[str] = set()

    def _index(key: str, names: Iterable[Any]) -> None:
        for name in names:
            if folded_text.fold(name):
                by_name.setdefault(folded_text.fold(name), key)
                aliases.setdefault(key, []).append(folded_text.fold(name))

    def _name_row(asset: Mapping[str, Any]) -> dict[str, Any]:
        """The row of a device known by its name alone, as the inventory resolved it: the one it has, else a new one."""
        name = str(asset.get("name") or "").strip()
        asset_id = str(asset["asset_id"]) if asset.get("asset_id") else None
        key = f"id:{asset_id}" if asset_id else f"name:{folded_text.fold(name)}"
        if held := rows.get(key) or rows.get(by_name.get(folded_text.fold(name), "")):
            return held
        row = rows[key] = _new_row(name, asset_id)
        row["in_inventory"] = asset_id is not None
        if asset_id is None and asset.get("ambiguous"):
            row["ambiguous"] = True
            matches = _num(asset.get("inventory_matches"))
            row["inventory_matches"] = int(matches) if matches else None
            candidates = [str(c) for c in asset.get("inventory_candidates") or () if c]
            row["inventory_candidates"] = candidates[:AMBIGUOUS_IDS_CAP]
        _index(key, [name])
        return row

    for asset in (affected or {}).get("assets") or []:
        name = str(asset.get("name") or "").strip()
        if not name:
            continue
        asset_id = str(asset["asset_id"]) if asset.get("asset_id") else None
        if asset_id is None and ctem_case_products.is_raw_id(name):
            ids_only.setdefault("inventory", set()).add(name)
            continue
        key = f"id:{asset_id}" if asset_id else f"name:{folded_text.fold(name)}"
        first = key not in rows
        row = rows.setdefault(key, _new_row(name, asset_id))
        joined_here = asset.get("joined_from") == "inventory"
        # #6596: every row but a joined one and an attached host is a device a member of the case names.
        attached_here = (
            not joined_here and asset.get("provenance", case_assets.PROVENANCE_ISSUE) != case_assets.PROVENANCE_ISSUE
        )
        if not joined_here and not attached_here:
            row["joined"], row["added_by"], row["proven_only"] = False, None, False
        elif first and attached_here:
            # #7484: a device a check proved exposed is one of the case, as the ones its members name.
            row["proven_only"] = asset.get("provenance") == case_assets.PROVENANCE_PROVEN
            row["added_by"] = None if row["proven_only"] else ADDED_BY_VALIDATION
        if open_here := int(asset.get("open_issue_count") or 0):
            alike = not row["open_issue_count"] or row["ends_by"] == asset.get("ends_by")
            row["ends_by"] = asset.get("ends_by") if alike else None
        row["issue_count"] += int(asset.get("issue_count") or 0)
        row["open_issue_count"] += open_here
        row["closed_on_case"] = max(
            (c for c in (row["closed_on_case"], asset.get("closed_on_case")) if c), key=lambda c: c["at"], default=None
        )
        row["in_inventory"] = bool(asset.get("in_inventory", asset_id is not None))
        if asset_id is None and asset.get("ambiguous"):
            # #6386: carried from the named-row resolution (#4417), never dropped on the way to the table.
            row["ambiguous"] = True
            matches = _num(asset.get("inventory_matches"))
            row["inventory_matches"] = int(matches) if matches else None
            candidates = [str(c) for c in asset.get("inventory_candidates") or () if c]
            row["inventory_candidates"] = candidates[:AMBIGUOUS_IDS_CAP]
        label = product_names[0] if len(product_names) == 1 else None
        if asset.get("versions"):
            inventory_read.add(key)
        for version in asset.get("versions") or []:
            # #6338: a running version always names its product (a patch case's already do).
            shown = f"{label} {version}" if label and _is_version(version) else str(version)
            if not _has_label(row["running_versions"], shown):
                row["running_versions"].append(shown)
            if case_versions.placed_by_build(shown):
                row["_by_build"] = True
                row["_builds"] += [build] if (build := verdicts.build_of(shown)) else []
        row["affected_no_fix"] = list(asset.get("affected_no_fix") or ())
        status = asset.get("status")
        if status in {"below_fixed", "fixed", "not_comparable", "not_affected"}:
            row["version_status"] = status
        row["_in_part"] = asset.get("status_reason") == case_versions.SHARED_NAME_IN_PART
        if copy := asset.get("second_copy"):
            row["_second_copy"] = {**copy, "product": copy.get("product") or label}
        reading = asset.get("version_reading") or {}
        row["reading_at"] = reading.get("synced_at") if isinstance(reading, Mapping) else None
        row["_read_since"] = asset.get("products_read_at", row["reading_at"])
        row["old_reading"] = asset.get("old_reading")
        if asset.get("affected") is False:
            row["affected"] = False
            row["apart_reason"] = asset.get("apart_reason") or None
        row["unread_reason"] = asset.get("unread_reason") or None
        row["signal_version"] = (asset.get("signal_version") or None) if asset.get("product_read") is False else None
        if asset.get("accepted") or asset.get("apart_reason") == "accepted_risk":
            row["accepted"] = True
        if asset.get("asset_seen") and not row["last_seen"]:
            row["last_seen"] = (asset["asset_seen"][0] or {}).get("seen_at")
        if joined_here and first:
            # #6338: a device the case's signals do not name, joined because the inventory runs it below the fix.
            row["joined"] = True
        _merge_score(
            row,
            severity=None,
            cvss=asset.get("max_cvss"),
            epss=None,
            kev=asset.get("kev", False),
            cvss_version=asset.get("max_cvss_version"),
        )
        _index(key, [name, *(asset.get("aliases") or [])])

    # #6749: what the inventory itself reads, before the versions the findings name are listed beside it.
    inventory_labels = {key: list(rows[key]["running_versions"]) for key in inventory_read}
    for finding in findings:
        asset_id = finding.get("asset_id")
        name = str(finding.get("asset_name") or finding.get("asset_key") or "").strip()
        found: str | None = (
            f"id:{asset_id}" if asset_id and f"id:{asset_id}" in rows else by_name.get(folded_text.fold(name))
        )
        if asset_id and found and found != f"id:{asset_id}" and (rows[found]["asset_id"] or rows[found]["ambiguous"]):
            found = None
        if found is None and asset_id:
            found = f"id:{asset_id}"
        if found is None:
            if not name or ctem_case_products.is_raw_id(name):
                provider = str(finding.get("source_provider") or "").strip().lower() or "unknown"
                ids_only.setdefault(provider, set()).add(name or str(finding.get("id")))
                continue
            found = f"name:{folded_text.fold(name)}"
        key = found
        if key not in rows:
            rows[key] = _new_row(name or str(asset_id), str(asset_id) if asset_id else None)
            rows[key]["added_by"] = ADDED_BY_FINDING
            _index(key, [name])
        _with_source(rows[key], finding, product_names, package=package)
        if finding.get("reading_at") and not rows[key]["reading_at"]:
            # #6688: what the computer runs today, read with the finding of its replaced record.
            rows[key]["reading_at"] = rows[key]["_read_since"] = finding["reading_at"]

    # #7276: the devices the pending evidence requests ask about, on a case whose issues and validations name none:
    # beside the ones its findings sit on, and before the scope gate's matches, which only share a software name.
    asked_more = 0
    if asked_assets := (affected or {}).get("asked_assets") or []:
        asked_more = max(0, int((affected or {}).get("more_asked") or 0))
        for asset in asked_assets:
            _name_row(asset)["asked"] = True

    # #6414: a case whose issues, validations and findings name no device (a software-subject signal) keeps the
    # devices the scope gate matched for its signals, each flagged inferred, never an empty table read as fixed.
    if not rows and not ids_only and not int((affected or {}).get("more_assets") or 0):
        for asset in (affected or {}).get("inferred_assets") or []:
            name = str(asset.get("name") or "").strip()
            if not name or ctem_case_products.is_raw_id(name):
                continue
            _name_row(asset)["inferred"] = True

    validated = _validated_by_asset(
        validations, product_names, fix, fix_keys if per_product else None, fix_product, package=package, flaw=flaw
    )
    ids_count = sum(len(v) for v in ids_only.values())
    # #6385: the inventory read answers at most its cap of rows and counts the rest in ``more_assets``; those
    # devices have no row here, so every total carries them and the closing sentence names them.
    past_cap = max(0, int((affected or {}).get("more_assets") or 0))
    # #6724: the devices the inventory adds past the cap are none of the case's.
    joined_listed = sum(1 for a in (affected or {}).get("assets") or [] if a.get("joined_from") == "inventory")
    joined_more = min(past_cap, max(0, int((affected or {}).get("joined_count") or 0) - joined_listed))
    not_listed = past_cap - joined_more
    led_by_checks = case_check_evidence.led_by_checks(
        remediation_kind,
        versioned=bool(fix or fix_keys or validated)
        or any(
            r["running_versions"] or r["other_products"] or any(s["state"] != "listed" for s in r["sources"])
            for r in rows.values()
        ),
    )
    version_case = str(remediation_kind or "") in check_results.VERSION_REMEDIATIONS
    # #7240: on an open case no version closes, a device whose issues are all closed is settled; not when this reader
    # cannot see every issue. Past the cap, only the devices still open wait.
    closes_devices = led_by_checks and works_devices(case_state) and not (affected or {}).get("issues_hidden")
    waiting = not_listed
    if closes_devices and (past_open := _num((affected or {}).get("more_open_assets"))) is not None:
        waiting = min(not_listed, int(past_open))
    if not led_by_checks:
        # #6698: only a check settles an asset nothing was read open on; any other case keeps its source's word.
        for row in rows.values():
            for source in row["sources"]:
                source["state"] = "open" if source["state"] == "listed" else source["state"]
    _mark_case_rows(rows.values())
    case_total = sum(1 for r in rows.values() if not r["joined"]) + ids_count + not_listed
    for key, row in rows.items():
        row["key"] = key
        names = [folded_text.fold(row["name"]), *aliases.get(key, [])]
        row["validated"] = next((validated[n] for n in names if n in validated), None)
        other_names = sorted({n for n in names if n != folded_text.fold(row["name"])})
        # #6338: a member the inventory holds no reading of, but whose source names the version it runs
        # (an open finding's installed version), is compared with that product's fix. #6694: the version is the one
        # the source gave, never the displayed label.
        by_source = key not in inventory_read
        closed_readings = row["_closed_readings"]
        if by_source and row["sources"] and all(s["state"] in UNFIXED_STATES for s in row["sources"]):
            # #6858: beside a finding its source dropped, the version of one it closed is no reading of today either.
            row["_readings"] = [r for r in row["_readings"] if r[0] not in closed_readings]
            row["running_versions"] = [label for label, _v, _of in row["_readings"]]
        readings = row.pop("_readings") if by_source else [(v, v, None) for v in row["running_versions"]]
        row.pop("_readings", None)
        if per_product and not by_source and row["version_status"] == "below_fixed" and len(readings) > 1:
            # #6757: the reading below its own fix leads the row, which names it.
            row["below_fix"] = [
                v for v, _v, _of in readings if v not in closed_readings and _below_own_fix(v, fix_keys, flaw)
            ]
            readings = sorted(readings, key=lambda r: r[0] not in row["below_fix"])
            row["running_versions"] = [v for v, _v, _of in readings]
        given_readings = readings
        product, target = fix_product, fix
        if per_product:
            # The fix of the product the row runs; none when no map product matches it (fix unknown). Only a
            # reading of the product that fix belongs to is compared.
            # #6720: a source's version is compared with the fix of the product its finding is about.
            fixes = [
                fix_of_reading(label, fix_keys) or (fix_of_reading(of, fix_keys) if of else None)
                for label, _v, of in readings
            ]
            target = next((f for f in fixes if f), None)
            readings = [r for r, own in zip(readings, fixes, strict=True) if target and own == target]
            product = readings[0][2] or _product_named(readings[0][0], fix_keys) if readings else None
        elif lined and row["fixed_version"]:
            # The fix a source names counts for its own release line, beside the case's.
            target = ctem_case_products.as_fix(verdicts.highest_per_system_line([*_fixes(fix), row["fixed_version"]]))
        elif row["fixed_version"] and builds_known and verdicts.on_a_build(row["fixed_version"]):
            # #6721: a Windows fix counts for its own build line, a source's beside the case's.
            target = ctem_case_products.as_fix(dict.fromkeys([*_fixes(fix), row["fixed_version"]]))
        elif row["fixed_version"]:
            target = row["fixed_version"]
        status, reason, line_fix = _status_of(product, [v for _label, v, _of in readings], target, flaw)
        served_status = row["version_status"]
        if by_source and served_status in {"not_read", "not_comparable"} and status:
            row["version_status"] = status
            if closed_readings:
                # #7280: what the versions the row still shows say, those of closed findings apart.
                still = {
                    _status_of(
                        of or label if per_product else product,
                        [v],
                        (fix_of_reading(label, fix_keys) or fix_of_reading(of, fix_keys)) if per_product else target,
                        flaw,
                    )[0]
                    for label, v, of in given_readings
                    if label not in closed_readings
                }
                served_status = next(
                    (s for s in ("below_fixed", "not_comparable", "fixed") if s in still), served_status
                )
                row["_status_of_closed"] = served_status != status
        row["sources"].sort(key=lambda s: (_SOURCE_RANK[s["state"]], s["provider"]))
        # #6369: a case-wide acceptance covers the members the decision named, never a device joined from the
        # inventory (``joined``): a joined row is accepted only by a per-device acceptance that names it. #6724: nor any
        # other device that is not on the case. #7484: a device only a check put on the case is accepted when the entry
        # names it: one proven after the decision is not.
        whole = all_accepted and row["on_case"] and not row["joined"] and not row["proven_only"]
        if whole or any(n in accepted for n in names):
            row["accepted"] = True
        for sub in row["other_products"]:
            sub["sources"].sort(key=lambda s: (_SOURCE_RANK[s["state"]], s["provider"]))
            leading = sub["sources"][0] if sub["sources"] else {}
            sub["installed_version"] = leading.get("installed_version")
            sub["fixed_version"] = leading.get("fixed_version")
            sub["state"] = _sub_state(sub)
        # A source that reports the finding open on the asset keeps it affected, whatever the inventory read; so
        # does one that stopped listing it with no proof of a fix (#6632).
        if any(s["state"] != "fixed" for s in row["sources"]):
            row["affected"], row["apart_reason"] = True, None
        row["last_seen"] = (contacts or {}).get(str(row["asset_id"])) or row["last_seen"] or device_seen(row)
        row["last_listed"] = None if row["last_seen"] else last_listed(row)
        builds, by_build, unproven = row.pop("_builds"), row.pop("_by_build"), False
        if by_source and builds_known:
            # The build a source names is no reading of today, but it says which line the case holds no fix for.
            builds = [
                b
                for label, v, _of in given_readings
                if (b := verdicts.build_of(v)) and ctem_case_products.is_system(label)
            ]
            by_build = bool(builds)
        if by_build and row["version_status"] not in {"below_fixed", "fixed"}:
            unproven = by_source or _build_gap(row, builds)
            # #6757: only a line the case holds no fix for; another product may keep a patched Windows undecided.
            unheld = [
                b
                for label, v, _of in given_readings
                if (b := verdicts.build_of(v)) and _no_line_fix(label, b, fix_keys)
            ]
            lines = sorted({line for b in unheld if (line := verdicts.build_line(b))})
            row["missing_fix_lines"] = [".".join(map(str, line)) for line in lines]
        # #6749: what the inventory reads of the case, placed against its fix. A source's version is no reading of it.
        reading = row["version_status"] if row["version_status"] in _PLACED else None
        # #6757: a build line places the system even when the case holds its fix and another product decides the row.
        on_line = by_build and any(verdicts.build_line(b) for b in builds)
        if reading is None and (on_line or reason == inventory_rows.FIX_NOT_KNOWN_FOR_LINE):
            reading = _NO_LINE
        placed: dict[str, Any] = {
            "reading": reading if not by_source or row["reading_at"] else None,
            "contact": (contacts or {}).get(str(row["asset_id"])),
            "labels": inventory_labels.get(key) or [label for label, _v, _of in given_readings],
            "fix_keys": fix_keys,
            "flaw": flaw,
        }
        row["validated"] = retest = _current_retest(row, builds, **placed)
        if isinstance(target, str) and not own_lines(product, target) and status != "not_comparable":
            row["fixed_version"] = target
        else:
            same = not per_product or (retest and fix_of_reading(retest.get("product"), fix_keys) == target)
            newest = not readings or (retest and not _older(retest["at"], row["reading_at"]))
            if retest and same and newest and not retest.get("unsettled_by"):
                status, _reason, line_fix = _status_of(product or fix_product, [retest["version"]], target, flaw)
            # The fix of the version's own line; every line while no version is read, none on a line without a fix.
            row["fixed_version"] = line_fix or (None if status else _fix_text(target))
        row.pop("_closed_on")
        current = [v for v in row["running_versions"] if v not in closed_readings]
        reported_fixed = any(s["state"] == "fixed" for s in row["sources"])
        if no_build := _builds_unread(current, built, fix_keys, flaw, reported_fixed=reported_fixed):
            row["unconfirmed_fix"] = {"kind": "build", "systems": no_build}
        elif past := _past_the_fix(
            current,
            lambda label: fix_of_reading(label, fix_keys) or (fix if len(product_names) <= 1 else None),
            flaw,
        ):
            row["unconfirmed_fix"] = {"kind": "range", **past}
        elif closed_readings and not current:
            row["unconfirmed_fix"] = {"kind": "reading"}
        checked = None
        if led_by_checks:
            row["aliases"] = other_names
            row["check"] = case_check_evidence.check_of(
                # #7276: a check that names no device says nothing of one the case only asks about.
                validations
                if not _asked_only(row)
                else case_check_evidence.naming(validations, row, case_names=by_name),
                row,
                kind=remediation_kind,
                total=case_total,
                case_names=by_name,
            )
            checked = check_state(row)
            row["by_check"] = checked is not None
            seen = (row["check"] or {}).get("at")
            # The check read the asset itself: its date is a sighting, unless it names no asset.
            sighted = bool(row["check"]) and row["check"]["result"] != case_check_evidence.UNNAMED
            if sighted and (not row["last_seen"] or case_check_evidence.is_before(row["last_seen"], seen)):
                row["last_seen"], row["last_listed"] = seen, None
        row["state"], row["state_reason"], row["state_at"] = checked or row_state(
            {**row, "_unproven": unproven}, now=now, led_by_checks=led_by_checks
        )
        if closes_devices and (ended := closed_on_case(row)):
            row["state"], row["state_reason"], row["state_at"] = ended
            row["by_check"] = False
        if version_case and row["state"] not in SETTLED_STATES:
            # #6839: a check that proves the software was removed has no version to give.
            cleared = case_check_evidence.clearing_check(
                validations, {**row, "aliases": other_names}, total=case_total, case_names=by_name
            )
            if cleared:
                proof = _current_retest({**row, "validated": _as_retest(cleared)}, builds, **placed)
                answer = row_state({**row, "validated": proof, "_unproven": unproven}, now=now)
                decides = answer == _cleared_state(cleared)
                # A mitigation that does not decide says nothing against an older reading of the version.
                if decides or cleared["result"] != case_check_evidence.MITIGATED:
                    row["state"], row["state_reason"], row["state_at"] = answer
                    undated = proof if proof and proof.get("unsettled_by") else {}
                    row["validated"] = {k: v for k, v in undated.items() if k != "cleared"} or None
                if decides:
                    row["check"], row["by_check"], row["aliases"] = cleared, True, other_names
        row.pop("_read_since")
        row.pop("_in_part")
        if row["state"] != "fix_unknown":
            row["missing_fix_lines"], row["affected_no_fix"] = [], []
        elif unfixed := row["affected_no_fix"]:
            # #6757: the product that explains the state leads the row, and another product's fix is never beside it.
            row["running_versions"] = sorted(row["running_versions"], key=lambda v: v not in unfixed)
            row["fixed_version"] = None
        if row["state"] != "exposed":
            row["below_fix"] = []
        if (copy := row.pop("_second_copy")) and row["state_reason"].startswith(_ALSO_HAS):
            row["second_copy"] = {"name": _copy_name(copy), "where": copy["where"]}
        # #6338 S3: ``affected`` follows the state, a reading newer than an open source's word included (a
        # conclusive retest at the fix): the row is not counted affected while its state says fixed.
        # #7276: nor is a device the case only asks about, unless something proves it exposed.
        if row["state"] in SETTLED_STATES or (_asked_only(row) and row["state"] != "exposed"):
            row["affected"] = False
        row.pop("_closed_readings")
        if row["state"] != "fix_unknown" or row["state_reason"] != _undecided_reason(row):
            row["unconfirmed_fix"] = None
        elif (row["unconfirmed_fix"] or {}).get("kind") == "build":
            # #7280: the fix beside a system is its own, never the one of the product a source closed.
            unread = row["unconfirmed_fix"]["systems"]
            own = [f for p, fix_ in product_fixes if any(systems.same(p, s) for s in unread) for f in _fixes(fix_)]
            row["fixed_version"] = " or ".join(dict.fromkeys(own)) or None
        of_closed = row.pop("_status_of_closed")
        # A state that rests on the closed version alone keeps it, so the row never contradicts itself.
        rests_on_it = of_closed and row["state"] == "exposed" and row["state_reason"].endswith(_BELOW_FIX)
        if of_closed and not rests_on_it:
            row["version_status"] = served_status
        if closed_readings and not rests_on_it:
            # #7280: what a closed finding was found on is on its source entry, never what the device runs today.
            row["running_versions"] = [v for v in row["running_versions"] if v not in closed_readings]
        # "Not read" alone never shows next to a version read: the version status follows the state.
        if row["version_status"] == "not_read" and row["running_versions"]:
            row["version_status"] = "not_comparable"
    # A host only a validation ran on is no row of the pass that closes the case.
    hold_when_alone(r for r in rows.values() if r["added_by"] != ADDED_BY_VALIDATION)

    ordered = sorted(
        rows.values(),
        key=lambda r: (
            _STATE_RANK.get(r["state"], 99),
            not any(s["state"] == "open" for s in r["sources"]),
            case_versions.kev_rank(r["kev"]),
            -(r["cvss"] or 0.0),
            folded_text.fold(r["name"]),
        ),
    )
    of_case, added = [r for r in ordered if r["on_case"]], [r for r in ordered if not r["on_case"]]

    # #6338: one count, from the rows: a row a source still reports open for this CVE, on any product.
    def _open_count(group: list[dict[str, Any]]) -> int:
        return sum(1 for r in group if open_at_source(r))

    open_count = _open_count(ordered)
    fix_label = None
    if fix and len(product_names) <= 1:
        fix_label = f"{product_names[0]} {_fix_text(fix)}" if product_names else _fix_text(fix)
    joined = sum(1 for r in ordered if r.get("joined")) + joined_more
    on_findings = sum(1 for r in ordered if r.get("added_by") == ADDED_BY_FINDING)
    on_validations = sum(1 for r in ordered if r.get("added_by") == ADDED_BY_VALIDATION)
    members = sum(1 for r in ordered if not r["joined"] and r["added_by"] is None) + not_listed
    ambiguous = sum(1 for r in of_case if _is_ambiguous(r))
    cap = case_versions.MAX_ASSETS if not_listed else None
    total = len(of_case) + not_listed + asked_more
    asked = sum(1 for r in of_case if r["asked"])
    inferred = sum(1 for r in of_case if r["inferred"])
    matched_at_least = int((affected or {}).get("matched_at_least") or 0) if inferred else 0
    listed = {r["key"] for r in (*of_case[:MAX_ROWS], *added[:MAX_ROWS])}
    case_closed = case_state in _CLOSED_STATES
    unsettled = sum(1 for r in of_case if _to_act_on(r, closed=case_closed))
    return {
        "rows": [r for r in ordered if r["key"] in listed],
        "total": total,
        "more": max(0, total - asked_more - MAX_ROWS) + asked_more,
        "not_listed": not_listed,
        "cap": cap,
        # #6724: the devices of the case nothing settles yet, the ones past the cap included unless a risk accepted on
        # the whole case covers them.
        "to_act_on": unsettled + (0 if all_accepted else waiting + (0 if case_closed else asked_more)),
        "affected_count": sum(1 for r in of_case if r["affected"]),
        # #7276: a device the case only asks about is in neither count until something reads it.
        "not_affected_count": sum(
            1 for r in of_case if not r["affected"] and (r["state"] in SETTLED_STATES or not _asked_only(r))
        ),
        "ids_only": {
            "count": ids_count,
            "providers": sorted(p for p in ids_only if p != "inventory"),
        },
        "sources_unread": sorted({str(s) for s in sources_unread if s}),
        "open_at_source": open_count,
        # #6307: the page never shows a closed case over an open finding without saying so; #6302 owns the rule.
        "state_conflict": bool(case_state in _CLOSED_STATES and open_count > 0),
        "state_counts": {s: sum(1 for r in of_case if r["state"] == s) for s in STATES},
        # #6724: the devices listed beside the case: on none of its issues, not on its ticket, and not covered by a risk
        # accepted on it. ``unread``: the case names more devices than one read holds, so the inventory added none.
        "added": {
            "total": len(added) + joined_more,
            "more": max(0, len(added) - MAX_ROWS) + joined_more,
            "to_act_on": sum(1 for r in added if _to_act_on(r, closed=case_closed)) + joined_more,
            "affected_count": sum(1 for r in added if r["affected"]) + joined_more,
            "open_at_source": _open_count(added),
            "state_counts": {s: sum(1 for r in added if r["state"] == s) for s in STATES},
            "unread": not_listed > 0 and "joined_count" in (affected or {}),
            "note": ADDED_NOTE,
        },
        "closing": closing(
            ordered,
            ids_only=ids_count,
            fix_label=fix_label,
            case_state=case_state,
            accepted_until=accepted_until,
            not_listed=waiting,
            cap=cap,
            led_by_checks=led_by_checks,
            joined_more=joined_more,
            asked_more=asked_more,
            matched_at_least=matched_at_least or None,
            branches=branches,
        ),
        # #6581: no version closes the case: its rows are read from its checks.
        "led_by_checks": led_by_checks,
        # #7240: some issues are not visible to this reader: no device is said closed on the case.
        "issues_hidden": bool((affected or {}).get("issues_hidden")),
        # #6338: rows of devices the case's signals do not name, joined because the inventory runs them below
        # the fix: listed beside the case (#6724), never counted in its running versions.
        "joined_count": joined,
        # #6596: the devices the members of the case name: its device count, as its title, its owner ratio and
        # ``asset_count`` give it. The rows no member names are counted apart, and ``count_note`` says them.
        "member_count": members,
        "finding_only_count": on_findings,
        "validation_only_count": on_validations,
        "count_note": count_note(
            members,
            joined=joined,
            on_findings=on_findings,
            on_validations=on_validations,
            asked=sum(1 for r in ordered if _asked_only(r)),
        ),
        # #6386: the no-data rows whose name several inventory records carry (a person picks the device).
        "ambiguous_count": ambiguous,
        # #6414: the rows carried from the scope gate's name matches (not confirmed by an owner).
        "inferred_count": inferred,
        # #7276: at least how many devices the scope gate matched, when the inferred rows are a sample of them (never
        # an exact number: the matches of two signals may be the same devices); null when every match is listed.
        "matched_at_least": matched_at_least or None,
        # #7276: the devices the pending evidence requests ask about, the ones past the cap (``asked_more``) included.
        "asked_count": asked + asked_more,
        "asked_more": asked_more,
    }


def count_note(
    members: int, *, joined: int = 0, on_findings: int = 0, on_validations: int = 0, asked: int = 0
) -> str | None:
    """What the table lists beside the devices of the case, for the agents (#6596, #6724, pure); ``None``: nothing.

    #7276: *asked* of the *members* are named by no issue: the pending evidence requests ask about them.
    """
    parts = [
        f"{count} {why}"
        for count, why in (
            (joined, "the inventory runs below the fix"),
            (on_findings, "only a source's finding names, on an inventory record no issue of the case names"),
            (on_validations, "only a validation ran on"),
        )
        if count
    ]
    if not parts:
        return None
    by = "pending evidence requests" if asked else "issues"
    head = f"{members} named by the {by} of the case (its device count)" if members else "no issue names a device"
    return f"{head}, plus {', '.join(parts)}"


async def _signals_of(db: AsyncSession, organization_id: uuid.UUID, case_id: uuid.UUID) -> list[tuple[str, str]]:
    from app.models.ctem_signal import CtemSignal as S

    found = await db.execute(
        select(func.lower(S.source_provider), S.source_external_id).where(
            S.organization_id == organization_id, S.case_id == case_id
        )
    )
    return [(str(p or ""), str(e or "")) for p, e in found.all()]


async def _findings_of(
    db: AsyncSession,
    organization_id: uuid.UUID,
    signals: list[tuple[str, str]],
    products: Iterable[tuple[str, str | list[str]]] = (),
    flaw: Any = None,
) -> list[dict[str, Any]]:
    return [
        finding
        for _pairs, finding in await case_findings.findings_by_signal(db, organization_id, signals, products, flaw)
    ]


async def _contacts_of(
    db: AsyncSession, affected: Mapping[str, Any] | None, findings: Iterable[Mapping[str, Any]]
) -> dict[str, str]:
    """Per inventory asset of the table, its last contact over its sources, a replaced record left out (#6688)."""
    from app.models.organization_asset import OrganizationAssetSource as Src
    from app.services.inventory.asset_store import REPLACED

    body = affected or {}
    named = [*(body.get("assets") or ()), *(body.get("inferred_assets") or ()), *findings]
    ids = {i for row in named if (i := _uuid(row.get("asset_id"))) is not None}
    if not ids:
        return {}
    found = await db.execute(
        select(Src.asset_id, func.max(Src.last_seen_at))
        .where(Src.asset_id.in_(sorted(ids)), ~Src.fields.has_key(REPLACED))
        .group_by(Src.asset_id)
    )
    return {str(asset_id): stamp for asset_id, at in found.all() if (stamp := case_findings.stamp(at))}


def _uuid(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value)) if value else None
    except ValueError:
        return None


def known_fix(case: Any) -> str | None:
    """The fix the case knows from anywhere (pure, #6338): its fixed version, else one a validation recorded.

    A manual case keeps ``fixed_versions`` empty while a retest or an operator named the fixed build on a
    validation entry (``fixed_version``); the rows are compared with it too, never left "not read".
    """
    fixed = str(getattr(case, "fixed_version", None) or "").strip()
    if fixed:
        return fixed
    entries = [v for v in getattr(case, "validations", None) or () if isinstance(v, Mapping)]
    for entry in sorted(entries, key=lambda v: str(v.get("at") or ""), reverse=True):
        named = str(entry.get("fixed_version") or "").strip()
        if named and _is_version(named):
            return named
    return None


async def _accepted_assets_of(
    db: AsyncSession, case: Any, names: Iterable[str], assets: Mapping[str, str] | None = None
) -> list[str]:
    """The devices a person accepted as a risk for this case's CVE (#6338, #6703), by name.

    A per-device acceptance names its device in its keys; a case accepted on the CVE holds the devices its signals
    named. *names* are the devices the table lists, *assets* the inventory asset of those the case settled. On an
    accepted case no version closes, its own entry says which of the devices its checks put on it are accepted (#7484).
    """
    own = case.state == "accepted_risk" and case.remediation_kind in case_check_evidence.CHECK_KINDS
    return await accepted_risks.accepted_names(db, case, names, now=datetime.now(UTC), assets=assets, own=own)


#: One reference signal of a case (#6699): ``(object kind, id, the asset names it gives the case)``.
ReferenceSubject = tuple[str, str, tuple[str, ...]]


def _names_a_reference(findings: Iterable[Mapping[str, Any]], accepted: Iterable[str]) -> bool:
    """Whether a finding or an accepted device may name an OpenAEV object by another name than the case (pure)."""
    return any(object_references.object_reference(name) for name in accepted) or any(
        not f.get("asset_id") and str(f.get("source_provider") or "").strip().lower() == "openaev" for f in findings
    )


async def _reference_subjects(
    db: AsyncSession, organization_id: uuid.UUID, case_id: uuid.UUID
) -> list[ReferenceSubject]:
    """The signals of the case whose subject is an OpenAEV reference (#6699): one statement."""
    from app.models.ctem_signal import CtemSignal as S

    found = await db.execute(
        select(S.subject_kind, S.subject_ref, S.decision, S.evidence).where(
            S.organization_id == organization_id, S.case_id == case_id, func.lower(S.subject_ref).like("openaev %")
        )
    )
    return [
        (*reference, listed_names.listed_assets(kind, ref, decision, evidence))
        for kind, ref, decision, evidence in found.all()
        if (reference := object_references.object_reference(ref)) and reference[0] != object_references.FINDING
    ]


def with_subject_names(
    findings: list[dict[str, Any]], accepted: list[str], subjects: Iterable[ReferenceSubject]
) -> tuple[list[dict[str, Any]], list[str]]:
    """The *findings* and *accepted* devices under the names the case lists for their OpenAEV object (#6699, pure).

    The finding of an OpenAEV signal keeps the name its source gave (the asset's name, else the reference),
    the case lists the hostname: read as they are, one server made two rows. A finding of a scenario or a
    simulation that is none of the hosts listed names no device, and makes no row. A finding on an inventory
    asset, or of another signal, is left as it is.
    """
    by_id = {folded_text.fold(external_id): (kind, names) for kind, external_id, names in subjects}
    out: list[dict[str, Any]] = []
    for finding in findings:
        held = by_id.get(folded_text.fold(finding.get("external_id")))
        if held is None or finding.get("asset_id") or folded_text.fold(finding.get("source_provider")) != "openaev":
            out.append(finding)
            continue
        kind, names = held
        if folded_text.fold(finding.get("asset_name") or finding.get("asset_key")) in {
            folded_text.fold(n) for n in names
        }:
            out.append(finding)
        elif names and (kind == object_references.ASSET or len(names) == 1):
            out.append({**finding, "asset_name": names[0]})
    devices: list[str] = []
    for name in accepted:
        reference = object_references.object_reference(name)
        devices += by_id.get(folded_text.fold(reference[1]), ("", (name,)))[1] if reference else (name,)
    return out, devices


async def read(
    db: AsyncSession, case: Any, affected: Mapping[str, Any] | None, *, sources_unread: Iterable[str] = ()
) -> dict[str, Any]:
    """``{asset_table, provenance}`` of *case* (#6307): see the module docstring for the statement bound.

    A findings store that cannot be read answers the inventory rows with ``findings_unread`` true, never
    rows silently stripped of their sources.
    """
    unread = list(sources_unread)
    signals: list[tuple[str, str]] = []
    findings: list[dict[str, Any]] = []
    accepted: list[str] = []
    findings_unread = False
    flaw = await case_versions.flaw_of_case(db, case)
    try:
        async with db.begin_nested():
            signals = await _signals_of(db, case.organization_id, case.id)
            findings = await _findings_of(db, case.organization_id, signals, case_versions.patch_products(case), flaw)
            await ctem_exposure_hold.flag_listed(db, case.organization_id, findings)
    except Exception:  # the case read answers what it holds and says what it could not read
        logger.warning("CTEM case asset table: findings unread for case %s", getattr(case, "id", None), exc_info=True)
        findings_unread = True
    try:
        async with db.begin_nested():
            members = [a for a in (affected or {}).get("assets") or [] if isinstance(a, Mapping)]
            listed = [a.get("name") for a in members] + [f.get("asset_name") for f in findings]
            settled = {str(a["name"]): str(a["asset_id"]) for a in members if a.get("name") and a.get("asset_id")}
            accepted = await _accepted_assets_of(db, case, [n for n in listed if isinstance(n, str)], settled)
    except Exception:  # an unread acceptance never hides a row: it shows its own state
        logger.info("CTEM case asset table: accepted devices unread for case %s", getattr(case, "id", None))
    if _names_a_reference(findings, accepted):
        try:
            async with db.begin_nested():
                subjects = await _reference_subjects(db, case.organization_id, case.id)
            findings, accepted = with_subject_names(findings, accepted, subjects)
        except Exception:  # the rows then keep the names their source gave
            logger.warning(
                "CTEM case asset table: references unread for case %s", getattr(case, "id", None), exc_info=True
            )
    contacts: dict[str, str] = {}
    try:
        async with db.begin_nested():
            contacts = await _contacts_of(db, affected, findings)
    except Exception:  # an unread contact never hides a row: the date of the last listing is shown as such
        logger.info("CTEM case asset table: last contacts unread for case %s", getattr(case, "id", None), exc_info=True)
    state = getattr(case, "state", None)
    branches: list[str] | None = []
    if getattr(case, "remediation_kind", None) == "patch" and state in OPEN_STATES:
        try:
            branches = await case_versions.branches_not_read(db, case)
        except Exception:  # unread branches never hide the table, and never let it say that the case closes
            branches = None
            logger.info("CTEM case asset table: branches unread for case %s", getattr(case, "id", None), exc_info=True)
    table = fold(
        affected=affected,
        findings=findings,
        case_fixed_version=known_fix(case),
        case_state=state,
        sources_unread=unread,
        products=ctem_case_products.case_products(case),
        validations=getattr(case, "validations", None),
        accepted_assets=accepted,
        all_accepted=state == "accepted_risk",
        accepted_until=case_findings.stamp(getattr(case, "accepted_until", None)),
        # #6338 S3: the clock the silent-device rule reads; without it a device no source read for weeks
        # was never said silent on a live read.
        now=datetime.now(UTC),
        remediation_kind=getattr(case, "remediation_kind", None),
        contacts=contacts,
        flaw=flaw,
        branches=branches,
    )
    table["findings_unread"] = findings_unread
    return {"asset_table": table, "provenance": provenance(signals)}


async def _mark_members(
    db: AsyncSession, case: Any, issues: Iterable[Mapping[str, Any]], affected: dict[str, Any]
) -> None:
    """Say on each device of *affected* when and why its last issue closed, and what ends its open ones (#7240, in place).

    On an open case no version closes. Two statements at most: the signals of the open issues, the close events of the
    devices with none left. *issues* are the ones the reader sees, so no reason of a hidden issue is served.
    """
    from app.models.ctem_signal import CtemSignal

    state, kind = getattr(case, "state", None), str(getattr(case, "remediation_kind", None) or "")
    rows = {folded_text.fold(a.get("name")): a for a in affected.get("assets") or () if a.get("issue_count")}
    if not rows or not works_devices(state) or kind in check_results.VERSION_REMEDIATIONS:
        return
    of_row: dict[str, set[tuple[str, str]]] = {}
    for issue in case_versions.naming_issues(issues):
        for name in {folded_text.fold(n) for n in issue.get("assets") or ()} & rows.keys():
            if bool(issue.get("open")) == bool(rows[name]["open_issue_count"]):
                of_row.setdefault(name, set()).add((str(issue.get("source")), str(issue.get("external_id"))))
    opened = {m for name, members in of_row.items() if rows[name]["open_issue_count"] for m in members}
    closed = {f"{s}:{e}" for name, ms in of_row.items() if not rows[name]["open_issue_count"] for s, e in ms}
    ends: dict[tuple[str, str], str | None] = {}
    last: dict[str, dict[str, Any]] = {}
    try:
        async with db.begin_nested():
            ids = [uuid.UUID(e) for s, e in opened if s == SIGNAL_SOURCE]
            if ids:
                for signal in (await db.execute(select(CtemSignal).where(CtemSignal.id.in_(ids)))).scalars():
                    ends[(SIGNAL_SOURCE, str(signal.id))] = member_ends.member_end(case, signal)
            if closed:
                found = await db.execute(
                    select(CtemCaseEvent.issue, CtemCaseEvent.at, CtemCaseEvent.reason)
                    .where(
                        CtemCaseEvent.case_id == case.id,
                        CtemCaseEvent.kind == "issue_closed",
                        CtemCaseEvent.issue.in_(closed),
                    )
                    .order_by(CtemCaseEvent.at.asc())
                )
                last = {str(i): {"at": case_findings.stamp(at), "reason": why} for i, at, why in found.all()}
    except Exception:  # an unread close leaves the device closed with no date, an unread signal asks for a check
        logger.warning("CTEM case asset table: members unread for case %s", getattr(case, "id", None), exc_info=True)
    for name, members in of_row.items():
        if rows[name]["open_issue_count"]:
            # The device waits for the open issue that asks the most.
            asked = {ends.get(m) for m in members}
            rows[name]["ends_by"] = (
                None if None in asked else min(asked, key=lambda e: member_ends.MEMBER_ENDS.index(str(e)))
            )
        elif dated := [last[f"{s}:{e}"] for s, e in members if f"{s}:{e}" in last]:
            rows[name]["closed_on_case"] = max(dated, key=lambda c: c["at"])


async def affected_for_case(
    db: AsyncSession, case: Any, rendered: Mapping[str, Any], *, also: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """The case's affected assets as the case page reads them (#6307), the input of :func:`read`.

    The case page and the agents' case read build it here, so both tables fold the same inventory
    read. *also* (the page's issue-named asset rows) are enriched in the same lookups as the affected
    rows, never in a second pass.
    """
    # The assets its visible issues name, with the version each runs from the inventory (#1176 slice 3b).
    # The hosts a validation ran on, with their provenance, after the issues' own (#2395).
    # #7484: first the devices its checks proved exposed, which are devices of the case.
    validations = getattr(case, "validations", None)
    affected = case_assets.with_attached(
        await case_versions.assets_for_case(db, case, rendered.get("issues") or []),
        [
            *case_assets.proven_assets(validations, getattr(case, "remediation_kind", None)),
            *case_assets.attached_assets(validations),
        ],
    )
    await _mark_members(db, case, rendered.get("issues") or [], affected)
    rows = [*(also or []), *(affected.get("assets") or [])]
    if not affected.get("assets"):
        # #7276: no issue and no validation names a device: the ones the case's pending evidence requests ask about
        # come first, never as exposed: they hold the case open until the answer.
        asked = [
            {"name": a.get("name"), "provenance": case_assets.PROVENANCE_DECISION}
            for a in rendered.get("assets") or []
            if a.get("provenance") == case_assets.PROVENANCE_DECISION
        ]
        if asked:
            affected["asked_assets"] = asked
            affected["more_asked"] = int(rendered.get("more_assets_asked") or 0)
            rows += asked
        else:
            # #6414: nothing names a device of the case: the devices the scope gate matched for its signals, resolved
            # in the same lookups below; :func:`fold` carries them only when nothing else names a device. #6724: read
            # off the table's own input, never off *also*, which the agents' read does not pass.
            names, at_least = await _gate_assets_of(db, case)
            if inferred := [{"name": name, "inferred": True} for name in names]:
                affected["inferred_assets"], affected["matched_at_least"] = inferred, at_least
                rows += inferred
    # The module ids of each attached host, rows stored before #2448 included: asset_id is the inventory id.
    await case_assets.enrich_source_ids(db, rows)
    # The hosts the issues name, resolved to their inventory id and module ids in one lookup (#2492).
    await case_assets.resolve_named_rows(
        db,
        getattr(case, "organization_id", None),
        rows,
        # #5987: a control member resolves by the source device id it carries, never an ambiguous name.
        device_ids=await case_assets.case_device_ids(db, getattr(case, "id", None)),
    )
    # An affected asset the inventory holds opens it, even when it does not run the case's product (#4039).
    case_assets.mark_inventory_rows(affected.get("assets"))
    case_assets.mark_inventory_rows(affected.get("inferred_assets"))
    case_assets.mark_inventory_rows(affected.get("asked_assets"))
    if getattr(case, "remediation_kind", None) == "patch":
        # #4331: a member no affected product runs on is set apart, out of the exposed count;
        # a row with no product reading says when each source last saw the asset.
        # #6264: a member whose own signal reports the product running is never set apart.
        await case_versions.set_apart_with_signals(db, case, affected)
        await case_versions.with_asset_last_seen(db, affected.get("assets") or [])
        # #6723: how old each reading below the fix is, the rule the close pass reads too.
        await old_reading.mark(db, case, affected.get("assets") or [])
        # #5772: the members still affected, so a header can say "N members, 0 affected".
        affected["affected_count"] = sum(1 for a in affected.get("assets") or [] if a.get("affected"))
    return affected


@dataclass(frozen=True)
class CaseDevice:
    """One device of a case, as its asset table reads it (#7279)."""

    name: str
    asset_id: str | None
    #: Its folded names, its own first.
    names: frozenset[str]
    exposed: bool
    #: When a source last listed it: the newest of its open findings and of the open members that name it.
    seen: str | None
    row: Mapping[str, Any]


async def signal_issues(
    db: AsyncSession, case: Any, *, sighted: uuid.UUID | None = None
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """The issues the signals of *case* make with no viewer, and the signals by id: the input of :func:`affected_for_case`.

    One a source closed is closed; *sighted* is a signal its source has just listed.
    """
    from app.models.ctem_case import CtemCaseIssue
    from app.models.ctem_signal import CtemSignal

    signals = (await db.execute(select(CtemSignal).where(CtemSignal.case_id == case.id))).scalars().all()
    named = await signal_names.signal_names(db, case.organization_id, signals)
    member = select(CtemCaseIssue.external_id).where(
        CtemCaseIssue.case_id == case.id, CtemCaseIssue.source == SIGNAL_SOURCE, CtemCaseIssue.open.is_(False)
    )
    closed = set((await db.execute(member)).scalars().all()) - {str(sighted)}
    return [{**issue, "source": SIGNAL_SOURCE} for issue in named.issues(closed)], {str(s.id): s for s in signals}


async def names_of_signals(db: AsyncSession, case: Any, signal_ids: set[str]) -> set[str] | None:
    """Every name of the devices the signals *signal_ids* of *case* are about (#7343); ``None``: one names none."""
    issues, _signals = await signal_issues(db, case)
    about = [issue for issue in issues if issue["external_id"] in signal_ids]
    if not about or signal_ids - {issue["external_id"] for issue in about}:
        return None
    return {n for i in about for n in (*i["assets"], *(a for others in i["asset_aliases"].values() for a in others))}


async def case_input(
    db: AsyncSession, case: Any, *, sighted: uuid.UUID | None = None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """What :func:`affected_for_case` reads of *case* with no viewer, and its signals by id (:func:`signal_issues`).

    #7276: with the hosts its pending evidence requests ask about, as the case read gives them to the page's table.
    """
    issues, signals = await signal_issues(db, case, sighted=sighted)
    asked = select(CtemCaseEvent).where(CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind == "evidence_request")
    events = (await db.execute(asked)).scalars().all()
    attached = [
        *case_assets.proven_assets(case.validations, case.remediation_kind),
        *case_assets.attached_assets(case.validations),
    ]
    rendered = {
        "issues": issues,
        "assets": case_assets.merged_assets(issues, attached, case_assets.decision_hosts(events)),
        "more_assets_asked": case_assets.more_decision_hosts(events),
    }
    return rendered, signals


async def device_rows(db: AsyncSession, case: Any, *, sighted: uuid.UUID | None = None) -> list[CaseDevice] | None:
    """The devices of *case* and which are still exposed (#7279), read off its table with no viewer; ``None``: unread.

    An OpenCTI member names no device: OpenCTI may relate a flaw to a version nobody runs. A host an evidence request
    asks about (#7276) is a device of the case too, exposed only when a source or a reading proves it.
    """

    try:
        async with db.begin_nested():
            rendered, signals = await case_input(db, case, sighted=sighted)
            affected = await affected_for_case(db, case, rendered)
        answer = (await read(db, case, affected))["asset_table"]
    except Exception:  # the caller says the devices were not read, never that none is exposed
        logger.warning("CTEM case devices unread for case %s", getattr(case, "id", None), exc_info=True)
        return None
    if answer["findings_unread"]:
        return None
    listed: dict[str, str] = {}
    aliases: dict[str, set[str]] = {}
    for issue in rendered["issues"]:
        signal = signals[issue["external_id"]]
        for name in issue["assets"]:
            key = folded_text.fold(name)
            aliases.setdefault(key, set()).update(map(folded_text.fold, issue["asset_aliases"].get(name) or ()))
            if issue["open"] and str(signal.source_provider or "").lower() not in case_devices.NAMES_NO_ASSET:
                listed[key] = max(listed.get(key, ""), case_findings.stamp(signal.last_seen_at) or "")
    out: list[CaseDevice] = []
    for row in answer["rows"]:
        own = folded_text.fold(row["name"])
        names = {own, *aliases.get(own, ()), *(folded_text.fold(a) for a in row.get("aliases") or ())}
        dates = [listed[n] for n in names if n in listed]
        dates += [str(s["last_seen"]) for s in _every_source(row) if s["state"] == "open" and s.get("last_seen")]
        out.append(
            CaseDevice(
                name=str(row["name"]),
                asset_id=row["asset_id"],
                names=frozenset(names),
                exposed=still_exposed(row, open_member=any(n in listed for n in names)),
                seen=max(filter(None, dates), default=None),
                row=row,
            )
        )
    return out


async def named_by(
    db: AsyncSession, organization_id: uuid.UUID, devices: Sequence[CaseDevice], entry: Mapping[str, Any]
) -> set[str]:
    """The names of the *devices* that the check *entry* names (#7279), whatever name it gives them.

    The inventory compares them, a hostname and its FQDN included. A name it does not hold is compared as written,
    and a short name with the one device of the case that carries it as its host.
    """

    ids, names = pass_coverage.names_of(entry)
    said = {folded_text.fold(n) for n in names}
    out: set[str] = set()
    for device in devices:
        if case_check_evidence.of_another(entry, device.row, {case_check_evidence.name_key(n) for n in device.names}):
            continue
        if device.asset_id in ids or device.asset_id in said or device.names & said:
            out.add(device.name)
    rest = {folded_text.fold(d.name): d for d in devices if d.name not in out}
    if not rest or not said:
        return out
    pinned = {key: d.asset_id for key, d in rest.items() if d.asset_id}
    found = await settled_devices.devices_covered(
        db,
        organization_id,
        settled_devices.Devices(tuple(rest)),
        [[settled_devices.Devices(tuple(sorted(said)))]],
        pinned=pinned,
    )
    out |= {rest[key].name for key, by in (found or {}).items() if by and key in rest}
    hosts: dict[str, set[str]] = {}
    for device in devices:
        for name in device.names:
            hosts.setdefault(name.partition(".")[0], set()).add(device.name)
    for key, device in rest.items():
        short = key.partition(".")[0]
        alike = any(n.partition(".")[0] == short and ("." not in n or "." not in key) for n in said)
        if alike and len(hosts[short]) == 1:
            out.add(device.name)
    return out


#: #6414: the most signals of one case whose gate decision the table reads for its inferred devices.
_GATE_SIGNALS_READ_LIMIT = 50
#: #6414: the most inferred devices one table carries (the inventory read's own cap).
_GATE_ASSETS_CAP = 200


def gate_assets(decision: Any) -> list[str]:
    """Every asset the scope gate matched in *decision*, proven or not, each name once, in order (#6414, pure).

    The assets the reconcile resolved the subject to (``reconcile.assets``), then the asset of each hop that
    reached a primary asset (``reconcile.primary_assets`` and each scope source's ``chain``). A name match is
    kept: the table flags it inferred and its state stays ``no_data`` until a source reads the device.
    """
    if not isinstance(decision, Mapping):
        return []
    raw_reconcile, raw_scope = decision.get("reconcile"), decision.get("scope")
    reconcile: Mapping[str, Any] = raw_reconcile if isinstance(raw_reconcile, Mapping) else {}
    scope: Mapping[str, Any] = raw_scope if isinstance(raw_scope, Mapping) else {}
    raw = reconcile.get("assets")
    names: list[Any] = list(raw) if isinstance(raw, list) else []
    reached = reconcile.get("primary_assets")
    hops: list[Any] = list(reached) if isinstance(reached, list) else []
    sources = scope.get("sources")
    for entry in sources if isinstance(sources, list) else []:
        if isinstance(entry, Mapping) and isinstance(entry.get("chain"), list):
            hops += entry["chain"]
    names += [hop.get("asset") for hop in hops if isinstance(hop, Mapping)]
    return list(
        dict.fromkeys(
            str(n).strip()
            for n in primary_assets.without_misread_names(names, reconcile.get("keys"))
            if isinstance(n, str)
            and n.strip()
            and not object_references.object_reference(n)
            and not opaque_ids.is_opaque_identifier(n)
        )
    )


def gate_matches(decision: Any) -> tuple[int, bool]:
    """``(devices, cut)`` of *decision* (#7276, pure): at least how many devices it matched, and whether its links are cut.

    A decision keeps its first links (``ctem_scope_gate.PRIMARY_ASSET_HOPS_KEPT``). ``primary_assets_total`` counts
    links, not devices: one device linked to two primary assets counts twice, one link through a group stands for many.
    ``primary_asset_totals`` counts the distinct devices behind each primary asset, so its highest row is a number of
    devices the decision matched at least; two rows may hold the same devices and are never added.
    """
    reconcile = decision.get("reconcile") if isinstance(decision, Mapping) else None
    if not isinstance(reconcile, Mapping):
        return 0, False
    kept, links = reconcile.get("primary_assets"), _num(reconcile.get("primary_assets_total"))
    cut = links is not None and links > (len(kept) if isinstance(kept, list) else 0)
    totals = reconcile.get("primary_asset_totals")
    per_primary_asset = [
        sum(int(_num(row.get(kind)) or 0) for kind in ("assets", "family_only", "not_affected"))
        for row in (totals.values() if isinstance(totals, Mapping) else ())
        if isinstance(row, Mapping)
    ]
    return max(per_primary_asset, default=0), cut


async def _gate_assets_of(db: AsyncSession, case: Any) -> tuple[list[str], int | None]:
    """The assets the scope gate matched for *case*'s signals (#6414): one statement, names only, bounded.

    With at least how many devices it matched when the names are a sample of them (#7276), ``None`` when they are all
    listed: the highest number one decision gives, since two signals may match the same devices.

    A store that cannot be read answers none: the table then says no device is named, never "fixed".
    """
    from app.models.ctem_signal import CtemSignal as S

    organization_id, case_id = getattr(case, "organization_id", None), getattr(case, "id", None)
    if organization_id is None or case_id is None:
        return [], None
    try:
        async with db.begin_nested():
            found = await db.execute(
                select(S.decision)
                .where(S.organization_id == organization_id, S.case_id == case_id)
                .limit(_GATE_SIGNALS_READ_LIMIT)
            )
            decisions = [d for (d,) in found.all()]
    except Exception:  # an unread decision leaves the table empty, which closing() never reads as fixed
        logger.info("CTEM case asset table: gate assets unread for case %s", case_id, exc_info=True)
        return [], None
    names = list(dict.fromkeys(name for decision in decisions for name in gate_assets(decision)))
    listed = names[:_GATE_ASSETS_CAP]
    matches = [gate_matches(decision) for decision in decisions]
    at_least = max([len(names), *(devices for devices, _cut in matches)])
    cut = len(decisions) >= _GATE_SIGNALS_READ_LIMIT or any(links_cut for _devices, links_cut in matches)
    return listed, at_least if cut or at_least > len(listed) else None


def with_head_counts(body: dict[str, Any]) -> dict[str, Any]:
    """*body* (a case read) with its head's ``open_at_source_count`` taken from its table (#6338, in place).

    Before #6338 the head counted the member issues a source reported open, and only on a closed case
    (#2675: 0 on an open one), while the table counted the devices: two numbers for one fact, and a
    member issue's flag is never cleared by a later "fixed" finding of the same device. The head now says
    the table's count on every case; the members' own count stays served as ``open_at_source_issue_count``.
    A read without a table keeps the members' count.
    """
    table = body.get("asset_table")
    if not isinstance(table, Mapping):
        return body
    if "open_at_source_count" in body:
        body["open_at_source_issue_count"] = body["open_at_source_count"]
    body["open_at_source_count"] = int(table.get("open_at_source") or 0)
    # #6414: an unknown count over the scope gate's inferred devices is their count, never null beside N rows. #6724: so
    # is the one of a case whose issues name no device, unless some are hidden from this reader.
    inferred = int(table.get("inferred_count") or 0) > 0
    known = int(table.get("total") or 0) > 0 and not body.get("aggregates_restricted")
    # #7276: a table of the devices the case asks about alone is its count, over the devices the inventory runs the
    # product on: the head, the assets and the table name the same ones, and none of them is proven exposed.
    asked = known and int(table.get("asked_count") or 0) == int(table.get("total") or 0)
    if (body.get("asset_count") is None and (inferred or known)) or asked:
        body["asset_count"] = int(table.get("total") or 0)
        body["asset_count_source"] = "gate_inferred" if inferred else "evidence_request" if asked else "asset_table"
        body.pop("asset_count_as_of", None)
        if inferred and table.get("matched_at_least"):
            # #7276: the count is of the devices listed, a sample of the ones the scope gate matched.
            body["asset_count_matched_at_least"] = int(table["matched_at_least"])
        body.pop("asset_count_reason", None)
    return body


def for_agents(answer: Mapping[str, Any]) -> dict[str, Any]:
    """*answer* (:func:`read`) with at most :data:`AGENT_ROWS` rows, the rest counted in ``more`` (pure).

    #6385: ``more`` counts from ``total``, which carries the devices past the inventory read's cap, and
    ``not_listed`` / ``cap`` stay in the answer, so the cap is never paged away.
    """
    table = dict(answer.get("asset_table") or {})
    rows = list(table.get("rows") or [])
    if len(rows) > AGENT_ROWS:
        shown = rows[:AGENT_ROWS]
        beside = sum(1 for r in shown if not on_case(r))
        table["rows"] = shown
        table["more"] = max(0, int(table.get("total") or len(rows)) - (AGENT_ROWS - beside))
        if added := table.get("added"):
            table["added"] = {**added, "more": max(0, int(added["total"]) - beside)}
    return {"asset_table": table, "provenance": answer.get("provenance")}


async def agent_read(db: AsyncSession, case: Any, rendered: Mapping[str, Any]) -> dict[str, Any]:
    """``{asset_table, provenance}`` of *case* for the agents' case read (#6307), the page's own fold.

    A read that fails answers ``asset_table`` null with ``asset_table_unread`` true, never an empty
    table read as "no asset"; the rest of the case read still answers.

    #6724: the table is built from the issues as the page fills them; the issues this read serves stay as they are.
    """
    try:
        async with db.begin_nested():
            issues = await case_versions.with_running_assets(db, case, rendered.get("issues") or [])
            affected = await affected_for_case(db, case, {**rendered, "issues": issues})
        answer = await read(db, case, affected, sources_unread=rendered.get("details_unavailable") or ())
    except Exception:  # the case read answers what it holds and says what it could not read
        logger.warning("CTEM case asset table unread for case %s", getattr(case, "id", None), exc_info=True)
        return {"asset_table": None, "provenance": None, "asset_table_unread": True}
    return for_agents(answer)
