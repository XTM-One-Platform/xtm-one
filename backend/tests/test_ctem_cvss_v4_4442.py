"""A case's max CVSS reads CVSS v4, from the advisory and from OpenCTI, with its version and source (#4442).

Recent GitHub CNA advisories score only in CVSS v4 (``cvss.score`` and ``cvss_v3`` at 0), and
the OpenCTI CVE connector stores NVD ``cvssMetricV40`` as ``x_opencti_cvss_v4_base_score``, which
no case query selected: such a case read "Not scored". A score of 0 is no score in any version.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from app.integrations.providers.github import deliveries as github
from app.integrations.providers.github import dependabot_gone as gone
from app.integrations.providers.opencti import vulnerability_reads
from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import cases_source as source
from app.services.ctem.reporting import cases_view as view_of
from app.services.ctem.risks import signal_facts
from app.services.ctem.scoping.scope_gate import case_cve_ids
from app.services.ctem.signals import signal_listeners as listeners

NOW = datetime.now(UTC)


def _v4_advisory(cve: str, v4: float, *, epss: float | None = None) -> dict[str, Any]:
    advisory: dict[str, Any] = {
        "ghsa_id": f"GHSA-{cve}",
        "cve_id": cve,
        "severity": "high",
        "cvss": {"score": 0.0, "vector_string": None},
        "cvss_severities": {"cvss_v3": {"score": 0.0}, "cvss_v4": {"score": v4, "vector_string": "CVSS:4.0/AV:N"}},
    }
    if epss is not None:
        advisory["epss"] = [{"percentage": epss, "percentile": 0.5}]
    return advisory


def _alert(advisory: dict[str, Any], number: int = 7) -> dict[str, Any]:
    return {
        "action": "created",
        "alert": {
            "number": number,
            "dependency": {"package": {"ecosystem": "npm", "name": "tar"}, "manifest_path": "package.json"},
            "security_advisory": advisory,
            "security_vulnerability": {"severity": "high", "first_patched_version": {"identifier": "7.5.2"}},
        },
        "repository": {"id": 991, "full_name": "filigran/xtm-one"},
    }


def _evidence(payload: dict[str, Any]) -> dict[str, Any]:
    found = listeners.match("github", "dependabot_alert.created", payload)
    assert found is not None
    evidence: dict[str, Any] = found[1]["evidence"]
    return evidence


def _member(external_id: str, evidence: dict[str, Any]) -> tuple[SourceIssue, list[str]]:
    issue = SourceIssue(
        source="signal",
        external_id=external_id,
        name="tar",
        assets=("filigran/xtm-one",),
        first_seen_at=NOW,
        **signal_facts.signal_own_facts(evidence),
    )
    return issue, case_cve_ids("tar", None, evidence)


def _summary(issues: list[SourceIssue]) -> dict[str, Any]:
    case = CtemCase(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        vertical="cyber",
        title="Upgrade tar to 7.5.2 in filigran/xtm-one",
        remediation_kind="upgrade",
        keys=["upgrade:tar@7.5.2"],
        pinned_issues=[],
        state="new",
        state_since=NOW,
    )
    rows = [CtemCaseIssue(case_id=case.id, source=i.source, external_id=i.external_id, open=True) for i in issues]
    view = view_of.ViewerView(issues={i.member_id: i for i in issues}, open_ids={i.member_id for i in issues})
    row = view_of.summary(case, rows, view)
    assert row is not None
    return row


def _case(evidences: list[dict[str, Any]], vulns: list[dict[str, Any]]) -> dict[str, Any]:
    members, cves = [], {}
    for n, evidence in enumerate(evidences):
        issue, named = _member(f"s{n}", evidence)
        members.append(issue)
        if named:
            cves[issue.member_id] = named
    return _summary(source.enrich_signal_issues(members, cves, vulns))


def test_the_advisory_v4_score_is_kept_with_its_version_when_v3_is_zero() -> None:
    evidence = _evidence(_alert(_v4_advisory("CVE-2026-0101", 8.2, epss=0.0052)))
    assert evidence["cvss_base_score"] == 8.2
    assert evidence["cvss_version"] == "4"
    assert evidence["epss"] == 0.0052


def test_two_v4_advisories_give_max_cvss_8_4_labelled_v4_from_the_advisory() -> None:
    """OpenCTI holds the CVEs with no CVSS at all (NVD without a v3 metric): the advisories' v4 scores win."""
    evidences = [
        _evidence(_alert(_v4_advisory("CVE-2026-0101", 8.2, epss=0.0052), 1)),
        _evidence(_alert(_v4_advisory("CVE-2026-0102", 8.4), 2)),
    ]
    vulns = [
        {"id": "v1", "name": "CVE-2026-0101", "x_opencti_epss_score": 0.0052},
        {"id": "v2", "name": "CVE-2026-0102", "x_opencti_cvss_base_score": 0.0},
    ]
    row = _case(evidences, vulns)
    assert row["max_cvss"] == 8.4
    assert row["max_cvss_version"] == "4" and row["max_cvss_source"] == "advisory"
    assert row["max_epss"] == 0.0052


def test_opencti_v4_only_gives_the_member_its_score() -> None:
    assert source.opencti_cvss({"x_opencti_cvss_v4_base_score": 9.3}) == (9.3, "4")
    vulns = [{"id": "v1", "name": "CVE-2026-0201", "x_opencti_cvss_v4_base_score": 9.3}]
    row = _case([{"cve_id": "CVE-2026-0201"}], vulns)
    assert row["max_cvss"] == 9.3
    assert row["max_cvss_version"] == "4" and row["max_cvss_source"] == "opencti"


def test_opencti_reads_v4_then_v3_then_v2_and_zero_is_no_score() -> None:
    """Owner requirement on #4442: one effective CVSS everywhere, v4 first, then v3, then v2."""
    assert source.opencti_cvss({"x_opencti_cvss_base_score": 7.5, "x_opencti_cvss_v4_base_score": 8.7}) == (8.7, "4")
    assert source.opencti_cvss({"x_opencti_cvss_base_score": 7.5, "x_opencti_cvss_v4_base_score": 0}) == (7.5, "3")
    assert source.opencti_cvss({"x_opencti_cvss_base_score": 0.0, "x_opencti_cvss_v4_base_score": 8.7}) == (8.7, "4")
    assert source.opencti_cvss({"x_opencti_cvss_v2_base_score": 5.0, "x_opencti_cvss_base_score": 0}) == (5.0, "2")
    assert source.opencti_cvss({"x_opencti_cvss_base_score": 0, "x_opencti_cvss_v4_base_score": 0}) == (None, None)
    assert source.opencti_cvss({}) == (None, None)


def test_a_zero_score_never_hides_a_v4_score_nor_reads_as_zero() -> None:
    advisory = _v4_advisory("CVE-2026-0301", 0.0)
    assert github.dependabot_cvss(advisory) is None
    assert "cvss_base_score" not in _evidence(_alert(advisory))
    row = _case([_evidence(_alert(advisory))], [{"id": "v1", "name": "CVE-2026-0301", "x_opencti_cvss_base_score": 0}])
    assert row["max_cvss"] is None and row["max_cvss_version"] is None and row["max_cvss_source"] is None


def test_a_legacy_advisory_score_takes_its_version_from_the_vector() -> None:
    assert github.dependabot_cvss_scored({"cvss": {"score": 6.1, "vector_string": "CVSS:3.1/AV:N"}}) == (6.1, "3")
    assert github.dependabot_cvss_scored({"cvss": {"score": 6.1}}) == (6.1, None)


def test_the_opencti_read_queries_select_the_v4_score() -> None:
    for query in (
        vulnerability_reads._OCTI_STACK_VULNS,
        vulnerability_reads._OCTI_CASE_VULNS,
        vulnerability_reads._OCTI_VULNS_BY_ID,
        vulnerability_reads._OCTI_VULNS_BY_NAME,
    ):
        assert "x_opencti_cvss_v4_base_score" in query


def test_the_daily_pass_fills_the_scores_of_a_signal_stored_before_the_fix() -> None:
    """A signal stored before #4370 holds no score; its open alert's advisory fills it in."""
    stored = {"event": "dependabot_alert.created", "repository": "filigran/xtm-one", "ghsa_id": "GHSA-x"}
    member = gone.member_of("github:filigran/xtm-one:7", stored)
    assert member is not None and member.scores == ()
    alert = _alert(_v4_advisory("CVE-2026-0101", 8.2, epss=0.0052))["alert"]
    assert gone.score_refresh(member, alert) == {"cvss_base_score": 8.2, "cvss_version": "4", "epss": 0.0052}
    current = gone.member_of(
        "github:filigran/xtm-one:7", {**stored, "cvss_base_score": 8.2, "cvss_version": "4", "epss": 0.0052}
    )
    assert current is not None and gone.score_refresh(current, alert) == {}
    # An advisory that no longer gives a score never erases the one kept.
    assert gone.score_refresh(current, {"security_advisory": {}}) == {}
