"""A CVE signal's version facts reach its case (#2883).

A ``new_vulnerability`` signal on a CVE affecting two products carried its fixed and
running versions as text: the case showed no fixed version and stayed "no running
version reported". The ``fixes`` fact (``[{product, fixed_version, running_versions}]``)
and ``installed_version`` are now read; text stays text.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import cast

from app.models.ctem_signal import CtemSignal
from app.services import ctem_version_match as version_match
from app.services.builtin_tools import ctem_signals as tools
from app.services.ctem.assets import signal_facts
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.scoping import fix_resolution

NOW = datetime.now(UTC)
CVE = "CVE-2026-125350"
FIXES = [
    {"product": "Google Chrome", "fixed_version": "140.0.7339.80", "running_versions": ["139.0.7258.66"]},
    {
        "product": "Microsoft Edge",
        "fixed_version": "140.0.3485.54",
        "running_versions": ["139.0.3405.86", "139.0.3405.111"],
    },
]


def _signal(evidence: dict[str, object], **kw: object) -> CtemSignal:
    base: dict[str, object] = {
        "id": uuid.uuid4(),
        "trigger_path": "new_vulnerability",
        "subject_kind": "vulnerability",
        "subject_ref": CVE,
        "subject_label": CVE,
        "evidence": evidence,
    }
    base.update(kw)
    return cast("CtemSignal", SimpleNamespace(**base))


def _member(evidence: Mapping[str, object]) -> SourceIssue:
    return SourceIssue(
        source="signal",
        external_id="s1",
        name=CVE,
        cve=CVE,
        first_seen_at=NOW,
        installed_version=signal_facts.signal_running_version(evidence),
    )


def test_a_cve_signal_with_fixes_carries_the_fixed_version_of_each_product() -> None:
    fix = fix_resolution.fix_of(_signal({"cve": CVE, "fixes": FIXES}))
    assert fix.key == f"patch:vulnerability/{CVE.lower()}"
    assert fix.fixed_versions == {"Google Chrome": "140.0.7339.80", "Microsoft Edge": "140.0.3485.54"}
    # Two products, two versions: no single fixed version is claimed.
    assert fix.fixed_version is None


def test_one_shared_fixed_version_is_the_case_fixed_version() -> None:
    fixes = [{"product": "A", "fixed_version": "2.0"}, {"product": "B", "fixed_version": "2.0"}]
    assert fix_resolution.fix_of(_signal({"cve": CVE, "fixes": fixes})).fixed_version == "2.0"


def test_the_highest_fixed_version_of_one_product_wins() -> None:
    fixes = [
        {"product": "Google Chrome", "fixed_version": "140.0.1", "running_versions": "139.0"},
        {"product": "google  chrome", "fixed_version": "140.0.10", "running_versions": ["138.0"]},
        {"product": "", "fixed_version": "1.0"},
        {"product": "No fix"},
        "text",
    ]
    (kept,) = signal_facts.signal_fixes_of({"fixes": fixes})
    assert kept == {"product": "Google Chrome", "fixed_version": "140.0.10", "running_versions": ["139.0", "138.0"]}


def test_without_fixes_the_cve_case_is_unchanged() -> None:
    fix = fix_resolution.fix_of(_signal({"cve": CVE, "notes": "fixed in 140.0.7339.80, running 139"}))
    assert fix.fixed_versions == {} and fix.fixed_version is None
    assert signal_facts.signal_fixes_of({"fixes": "fixed in 140"}) == []
    assert signal_facts.signal_fixes_of(None) == []


def test_every_running_version_given_clears_the_unverified_marker() -> None:
    evidence = {"cve": CVE, "fixes": FIXES}
    assert signal_facts.signal_running_version(evidence) == "139.0.7258.66, 139.0.3405.86, 139.0.3405.111"
    assert version_match.unverified_reason([_member(evidence)]) is None


def test_a_product_without_its_running_version_stays_to_validate() -> None:
    fixes = [FIXES[0], {"product": "Microsoft Edge", "fixed_version": "140.0.3485.54"}]
    evidence = {"cve": CVE, "fixes": fixes}
    assert signal_facts.signal_running_version(evidence) is None
    assert version_match.unverified_reason([_member(evidence)]) == version_match.UNVERIFIED_NOT_REPORTED


def test_installed_version_is_read_as_the_running_version() -> None:
    assert signal_facts.signal_running_version({"installed_version": "1.2"}) == "1.2"
    assert signal_facts.signal_running_version({"running_version": "1.1", "installed_version": ["1.2"]}) == "1.1, 1.2"


def test_versions_in_text_are_never_parsed() -> None:
    evidence = {"cve": CVE, "summary": "running 139.0.7258.66, fixed in 140.0.7339.80"}
    assert signal_facts.signal_running_version(evidence) is None
    assert version_match.unverified_reason([_member(evidence)]) == version_match.UNVERIFIED_NOT_REPORTED


def test_the_record_answer_names_the_fact_keys_read() -> None:
    evidence = {"cve": CVE, "products": ["Google Chrome"], "fixes": FIXES, "summary": "text"}
    read = tools.facts_read(evidence)
    assert "fixes" in read and "cve" in read and "products" in read
    assert "summary" not in read
    assert "fixes" not in tools.facts_read({"fixes": [{"product": "A"}]})
    assert tools.facts_read(None) == []


def test_the_evidence_description_names_every_version_fact() -> None:
    for key in ("fixed_version", "running_version", "affected_package", "fixes", "running_versions"):
        assert key in tools.EVIDENCE_DESCRIPTION
