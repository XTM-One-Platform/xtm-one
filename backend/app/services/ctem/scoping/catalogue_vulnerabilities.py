# SPDX-License-Identifier: Apache-2.0

"""The OpenCTI vulnerabilities another catalogue than CVE names: an EUVD id, an advisory id, a common name (#7333).

The scope gate reads the software of a vulnerability by its CVE. A signal whose subject names none is read by the
OpenCTI id of the vulnerability instead: the CVE ids among its aliases join the signal's evidence, so the signal is
then decided as that CVE, and its software joins the software of the CVE. Nothing here knows a catalogue by name.
"""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import String, and_, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.ctem_signal import CtemSignal
from app.services.ctem.assets.cve_software import RECORD_SOURCE
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping.lens_verdict import UNRESOLVED_REASON
from app.services.ctem.signals import signals

#: How long a watched vulnerability with no known product waits before its OpenCTI record is read again.
RECORD_REST = timedelta(days=1)
#: The states a signal may leave because another signal follows the same vulnerability.
OPEN_STATES: tuple[str, ...] = ("to_validate", "watchlist")
_CVE = r"CVE-[0-9]{4}-[0-9]{4,}"


def vulnerability_id(facts: gate.SignalFacts) -> str:
    """The OpenCTI id of the vulnerability *facts* is about when its subject names no CVE, else ``""`` (pure).

    A relationship naming its own software is decided on that software alone (#6301) and is none of these.
    """
    evidence = facts.evidence if isinstance(facts.evidence, dict) else {}
    if facts.source_provider != RECORD_SOURCE or gate.is_coverage_path(facts):
        return ""
    if re.search(_CVE, facts.subject_ref or "", re.IGNORECASE) or gate.relationship_software(facts):
        return ""
    if str(evidence.get("stix_type") or "").strip().lower() == "vulnerability":
        return str(facts.source_external_id or evidence.get("stix_id") or "").strip()
    target = str(evidence.get("target_ref") or "").strip()
    return target if target.startswith("vulnerability--") else ""


def read_names(facts: gate.SignalFacts) -> list[str]:
    """The names the fixed versions of *facts* are read under: its CVEs, and the name of a vulnerability without one."""
    names = gate.matched_cve_ids(facts)
    name = (facts.subject_ref or "").strip()
    if vulnerability_id(facts) and name and not name.startswith("vulnerability--"):
        names.append(name)
    return names


def known(facts: gate.SignalFacts, record: Any, how: str) -> gate.SignalFacts:
    """*facts* with what the OpenCTI *record* of its vulnerability says: its CVE ids and its software (pure)."""
    cves, software = record if isinstance(record, tuple) and len(record) == 2 else ((), ())
    named = gate.signal_cve_ids(None, None, facts.evidence)
    evidence = facts.evidence
    if any(cve not in named for cve in cves):
        evidence = {**evidence, "cves": list(dict.fromkeys([*named, *cves]))}
    merged = tuple(dict.fromkeys([*facts.cve_software, *software]))
    return replace(facts, evidence=evidence, cve_software=merged, vulnerability_lookup=how)


def _subject_names_no_cve() -> Any:
    return ~CtemSignal.subject_ref.op("~*")(_CVE)


def parked_unread() -> Any:
    """One an earlier build parked without reading its record. Its next decision says how the read went, so once."""
    evidence = CtemSignal.evidence
    named = (evidence[key].as_string().is_(None) for key in gate.SOFTWARE_EVIDENCE_KEYS)
    return and_(
        CtemSignal.source_provider == RECORD_SOURCE,
        CtemSignal.state == "to_validate",
        signals.reason_code_condition(UNRESOLVED_REASON),
        _subject_names_no_cve(),
        CtemSignal.trigger_path.notin_(sorted(gate.COVERAGE_PATHS)),
        or_(
            func.lower(evidence["stix_type"].as_string()) == "vulnerability",
            and_(evidence["target_ref"].as_string().like("vulnerability--%"), *named),
        ),
        CtemSignal.decision[("reconcile", "vulnerability_lookup")].as_string().is_(None),
    )


def without_product() -> Any:
    """A vulnerability no CVE and no product was known for. Never NULL, so it can be negated."""
    return func.coalesce(CtemSignal.decision["reason_code"].as_string(), "") == gate.NO_PRODUCT_CODE


def watched() -> Any:
    """One of them on the watchlist."""
    return and_(CtemSignal.state == "watchlist", signals.reason_code_condition(gate.NO_PRODUCT_CODE))


def record_due(clock: Any, at: datetime) -> Any:
    """A watched one whose OpenCTI record is due another read."""
    return and_(watched(), clock < at - RECORD_REST)


def _same_recorder(other: Any, signal: Any) -> Any:
    """*other* is an OpenCTI signal of the same organization, path and recorder: whoever reads one reads the other."""
    return and_(
        other.organization_id == signal.organization_id,
        other.recorded_by == signal.recorded_by,
        other.source_provider == RECORD_SOURCE,
        other.trigger_path == signal.trigger_path,
        other.subject_kind == signal.subject_kind,
        other.id != signal.id,
    )


def followed_by_its_cve() -> Any:
    """An open signal whose record named a CVE that a signal of its own follows since."""
    other = aliased(CtemSignal)
    named = select(func.lower(func.unnest(CtemSignal.named_cves))).correlate(CtemSignal).scalar_subquery()
    listed = cast(CtemSignal.evidence["cves"], String)
    return and_(
        CtemSignal.source_provider == RECORD_SOURCE,
        CtemSignal.state.in_(OPEN_STATES),
        CtemSignal.case_id.is_(None),
        _subject_names_no_cve(),
        func.cardinality(CtemSignal.named_cves) > 0,
        CtemSignal.decision[("reconcile", "vulnerability_lookup")].as_string().is_not(None),
        select(other.id)
        .where(
            _same_recorder(other, CtemSignal),
            func.lower(other.subject_ref).in_(named),
            func.strpos(func.upper(listed), func.concat('"', func.upper(other.subject_ref), '"')) > 0,
        )
        .correlate(CtemSignal)
        .exists(),
    )


async def followed_as(db: AsyncSession, row: CtemSignal, facts: gate.SignalFacts) -> str:
    """The CVE under which another signal follows the vulnerability of *row*, ``""`` when none does."""
    if not vulnerability_id(facts) or row.case_id is not None:
        return ""
    cves = gate.matched_cve_ids(facts)
    if not cves:
        return ""
    found = await db.execute(
        select(CtemSignal.subject_ref)
        .where(
            _same_recorder(CtemSignal, row),
            func.lower(CtemSignal.subject_ref).in_([cve.lower() for cve in cves]),
        )
        .order_by(CtemSignal.first_seen_at)
        .limit(1)
    )
    return str(found.scalar_one_or_none() or "").upper()
