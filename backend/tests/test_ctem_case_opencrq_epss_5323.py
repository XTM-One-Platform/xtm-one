"""A case's max EPSS (and CVSS) reads the OpenCRQ score the scope gate already read (#5323).

The gate reads a signal's scores in order evidence, then OpenCTI, then OpenCRQ (#2966) and
records each in its ``cvss_min`` / ``epss_min`` check with its source. The case member read
only the evidence and OpenCTI, so a CVE whose only EPSS is in OpenCRQ left ``max_epss`` null
and the EPSS floor and ordering never applied to its case.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import case_facts
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import cases_source as source
from app.services.ctem.reporting import cases_view as view_of
from app.services.ctem.risks import signal_facts

NOW = datetime.now(UTC)
CVE = "CVE-2026-5323"


def _decision(*checks: dict[str, Any]) -> dict[str, Any]:
    return {"outcome": "case", "policy_checks": list(checks)}


def _check(rule: str, value: float, src: str) -> dict[str, Any]:
    return {"rule": rule, "value": value, "threshold": 0.01, "passed": True, "source": src}


def _member(evidence: dict[str, Any], decision: dict[str, Any] | None, ext: str = "s1") -> SourceIssue:
    return SourceIssue(
        source="signal",
        external_id=ext,
        name=CVE,
        assets=("web-01",),
        first_seen_at=NOW,
        **signal_facts.signal_own_facts(evidence, decision),
    )


def _summary(issues: list[SourceIssue]) -> dict[str, Any]:
    case = CtemCase(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        vertical="cyber",
        title="Fix CVE-2026-5323",
        remediation_kind="upgrade",
        keys=["upgrade:x@1"],
        pinned_issues=[],
        state="new",
        state_since=NOW,
    )
    rows = [CtemCaseIssue(case_id=case.id, source=i.source, external_id=i.external_id, open=True) for i in issues]
    view = view_of.ViewerView(issues={i.member_id: i for i in issues}, open_ids={i.member_id for i in issues})
    row = view_of.summary(case, rows, view)
    assert row is not None
    return row


def _case(member: SourceIssue, vulns: list[dict[str, Any]]) -> dict[str, Any]:
    return _summary(source.enrich_signal_issues([member], {member.member_id: [CVE]}, vulns))


def test_only_opencrq_holds_the_epss_the_case_carries_it() -> None:
    """No evidence EPSS, OpenCTI holds the CVE with no EPSS, OpenCRQ 0.046: the case reads 0.046."""
    member = _member({"cve_id": CVE}, _decision(_check("epss_min", 0.046, "opencrq")))
    row = _case(member, [{"id": "v1", "name": CVE}])
    assert row["max_epss"] == 0.046
    assert row["max_epss_source"] == "opencrq"


def test_the_opencrq_epss_drives_the_case_priority() -> None:
    """The EPSS ordering applies: a 0.6 OpenCRQ EPSS makes the case high, as an OpenCTI one would."""
    member = _member({"cve_id": CVE}, _decision(_check("epss_min", 0.6, "opencrq")))
    (enriched,) = source.enrich_signal_issues([member], {member.member_id: [CVE]}, [{"id": "v1", "name": CVE}])
    assert rules.default_priority([enriched]) == "high"
    blind = _member({"cve_id": CVE}, None, "s2")
    (unscored,) = source.enrich_signal_issues([blind], {blind.member_id: [CVE]}, [{"id": "v1", "name": CVE}])
    assert rules.default_priority([unscored]) != "high"


def test_opencti_wins_over_opencrq() -> None:
    member = _member({"cve_id": CVE}, _decision(_check("epss_min", 0.046, "opencrq")))
    row = _case(member, [{"id": "v1", "name": CVE, "x_opencti_epss_score": 0.31}])
    assert row["max_epss"] == 0.31
    assert row["max_epss_source"] == "opencti"


def test_the_evidence_wins_over_opencrq() -> None:
    facts = signal_facts.signal_own_facts({"cve_id": CVE, "epss": 0.2}, _decision(_check("epss_min", 0.046, "opencrq")))
    assert (facts["epss"], facts["epss_source"]) == (0.2, "advisory")


def test_no_source_keeps_max_epss_null() -> None:
    member = _member({"cve_id": CVE}, _decision(_check("cvss_min", 7.5, "opencti")))
    row = _case(member, [{"id": "v1", "name": CVE}])
    assert row["max_epss"] is None and row["max_epss_source"] is None


def test_the_opencrq_cvss_fills_the_member_too() -> None:
    member = _member({"cve_id": CVE}, _decision(_check("cvss_min", 8.8, "opencrq"), _check("epss_min", 0.1, "opencrq")))
    row = _case(member, [{"id": "v1", "name": CVE}])
    assert row["max_cvss"] == 8.8 and row["max_cvss_source"] == "opencrq"


def test_only_opencrq_checks_are_read_from_the_decision() -> None:
    """A check from OpenCTI or the evidence is the case's own read, never copied from the decision."""
    decision = _decision(_check("epss_min", 0.4, "opencti"), _check("cvss_min", 9.0, "evidence"))
    assert signal_facts.decision_opencrq_scores(decision) == {}
    assert signal_facts.decision_opencrq_scores(None) == {}
    assert (
        signal_facts.decision_opencrq_scores(
            {"policy_checks": [{"rule": "epss_min", "value": None, "source": "opencrq"}]}
        )
        == {}
    )
    assert (
        signal_facts.decision_opencrq_scores({"policy_checks": [{"rule": "epss_min", "value": 7, "source": "opencrq"}]})
        == {}
    )


def test_a_member_cached_before_epss_source_still_reads() -> None:
    member = _member({"cve_id": CVE}, _decision(_check("epss_min", 0.046, "opencrq")))
    data = case_facts.issue_json(member)
    data.pop("epss_source")
    restored = case_facts.issue_from_json(data)
    assert restored.epss == 0.046 and restored.epss_source is None
