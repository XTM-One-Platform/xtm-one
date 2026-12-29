# SPDX-License-Identifier: Apache-2.0

"""What a case records of its techniques, exposure reads and threat package."""

from __future__ import annotations

import re
from dataclasses import asdict
from datetime import datetime
from typing import Any

from app.models.ctem_case import CtemCaseEvent
from app.services.ctem.assets import source_issue
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import review_gate
from app.services.ctem.cases.case_scoping_origin import current_scoping


def issue_json(issue: SourceIssue) -> dict[str, Any]:
    out = asdict(issue)
    out["assets"] = list(issue.assets)
    out["primary_assets"] = list(issue.primary_assets)
    out["inferred_primary_assets"] = list(issue.inferred_primary_assets)
    out["scope_kinds"] = list(issue.scope_kinds)
    out["assets_not_in_inventory"] = list(issue.assets_not_in_inventory)
    out["asset_aliases"] = [[name, list(aliases)] for name, aliases in issue.asset_aliases]
    out["asset_ids"] = [list(pair) for pair in issue.asset_ids]
    out["first_seen_at"] = issue.first_seen_at.isoformat() if issue.first_seen_at else None
    return out


def issue_from_json(data: dict[str, Any]) -> SourceIssue:
    data = dict(data)
    data["assets"] = tuple(data.get("assets") or ())
    data["primary_assets"] = tuple(data.get("primary_assets") or ())
    data["inferred_primary_assets"] = tuple(data.get("inferred_primary_assets") or ())
    data["scope_kinds"] = tuple(data.get("scope_kinds") or ())
    data["assets_not_in_inventory"] = tuple(data.get("assets_not_in_inventory") or ())
    data["assets_not_in_inventory_more"] = int(data.get("assets_not_in_inventory_more") or 0)
    # #4295: a view cached before it carries no aliases.
    data["asset_aliases"] = tuple(
        (str(pair[0]), tuple(str(a) for a in pair[1] or ()))
        for pair in data.get("asset_aliases") or ()
        if isinstance(pair, list | tuple) and len(pair) == 2
    )
    data["asset_ids"] = tuple(
        (str(pair[0]), str(pair[1]))
        for pair in data.get("asset_ids") or ()
        if isinstance(pair, list | tuple) and len(pair) == 2
    )
    seen = data.get("first_seen_at")
    data["first_seen_at"] = datetime.fromisoformat(seen) if seen else None
    # Typed facts (#2038); a view cached before it holds (version, outcome) pairs, read the same way.
    data["version_outcomes"] = source_issue.version_facts(data.get("version_outcomes"))
    data["kev_cves"] = tuple(data.get("kev_cves") or ())
    data["unknown_cves"] = tuple(data.get("unknown_cves") or ())
    data["products"] = tuple(data.get("products") or ())
    data["cves"] = tuple(data.get("cves") or ())
    # #4152: the ``(platform, version)`` pairs come back as JSON lists: typed as read.
    data["fixed_versions"] = tuple(
        (str(pair[0]), str(pair[1]))
        for pair in data.get("fixed_versions") or ()
        if isinstance(pair, list | tuple) and len(pair) == 2
    )
    return SourceIssue(**data)


#: An ATT&CK technique id (``T1059`` or ``T1059.001``) inside whatever the analyst wrote (#4380).
TECHNIQUE_ID = re.compile(r"\bT\d{4}(?:\.\d{3})?\b", re.IGNORECASE)


def normalised_technique(technique: str | None) -> str:
    """The technique a gap is keyed by (#4380): its first ATT&CK id upper-cased, else its words lower-cased.

    ``"t1059.001 PowerShell"`` and ``"T1059.001"`` give ``T1059.001``; no id gives the text with its
    spaces and colons collapsed to ``-`` (``""`` when empty). Pure.
    """
    text = str(technique or "").strip()
    found = TECHNIQUE_ID.search(text)
    if found:
        return found.group(0).upper()
    return re.sub(r"[\s:]+", "-", text.lower()).strip("-")[:80]


def detection_gap_key(asset: str, technique: str | None, root_cause: str) -> str:
    """The identity of a detection gap (#4380): what a person fixes, one detection on one host.

    ``<asset>:<technique>:<root cause>``, the technique normalised; the inject and the simulation
    that showed it are evidence, never part of the key, so every simulation of the same technique
    on the same host with the same cause lands on the same gap. Pure.
    """
    return f"{str(asset).strip()}:{normalised_technique(technique)}:{str(root_cause).strip()}"


def techniques_in(text: object) -> list[str]:
    """The ATT&CK technique ids written in *text* (a list or a string), upper-cased, in order, once each (#6043). Pure."""
    values = text if isinstance(text, list | tuple) else [text]
    found: list[str] = []
    for value in values:
        for match in TECHNIQUE_ID.finditer(str(value or "")):
            tid = match.group(0).upper()
            if tid not in found:
                found.append(tid)
    return found[:50]


def exposure_read_of(events: list[CtemCaseEvent]) -> dict[str, Any] | None:
    """What the agent read for the newest exposure verdict (#5355): ``{recorded, sources, unreadable, at}``.

    The ``exposure_read`` event written with the case's current ``Verdict scoping:`` note (the one
    :func:`scoping_of` serves), at the same instant. A verdict with no such record (a case scoped before
    #5355) serves ``recorded`` false and empty lists: the panel says the sources were not recorded, never
    reads them from the note.
    ``None`` before any scoping verdict. A read path: nothing is written.
    """
    from app.services.ctem.cases import exposure_read_record, scoping_verdicts

    current = current_scoping(row for row in events if row.at is not None)
    if current is None:
        return None
    newest, written = current
    at = review_gate.aware(newest.at)
    records = [
        row for row in written if row.kind == scoping_verdicts.EXPOSURE_READ_KIND and row.at is not None and review_gate.aware(row.at) == at
    ]
    record = exposure_read_record.exposure_read_of(records[-1].evidence) if records else None
    if record is None:
        return {"recorded": False, "sources": [], "unreadable": [], "at": at.isoformat()}
    return {"recorded": True, **record, "at": at.isoformat()}


def threat_package_of(events: list[CtemCaseEvent]) -> dict[str, Any] | None:
    """The threat package attached to the case: its newest ``threat_package`` event (#1115), whatever the order."""
    packages = [row for row in events if row.kind == "threat_package" and row.at is not None]
    newest = max(packages, key=lambda row: row.at) if packages else None
    if newest is None or not newest.to_value:
        return None
    from app.services.ctem.core.case_header_text import clean_header_text

    return {
        "grouping_id": newest.to_value,
        # The threat by its name (#5284): never "CTEM threat package - ... (case <id>)".
        "name": clean_header_text(newest.reason) or None,
        "url": newest.evidence,
        "coverage_id": newest.from_value,
        "at": newest.at.isoformat() if newest.at else None,
    }
