"""A Dependabot signal's CVE id, severity and CVSS reach its case (#4362).

The Dependabot listener stores the advisory CVE as ``evidence.cve_id``, which the
case's CVE map never read, and kept no CVSS: every Dependabot case read
``cve_ids = []`` and Max CVSS "Not scored". The CVE map now reads ``cve_id`` /
``cve_ids`` (a signal stored before is read at the next view, no re-ingest), the
listener keeps the advisory's CVSS and EPSS, the member falls back to its own
score when OpenCTI holds none, and the case carries the highest advisory
severity and whether every member is a development dependency.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from app.integrations.providers.github import deliveries as github
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import case_facts
from app.services.ctem.cases import cases_source as source
from app.services.ctem.reporting import cases_view as view_of
from app.services.ctem.risks import signal_facts
from app.services.ctem.scoping.scope_gate import case_cve_ids, signal_cve_ids
from app.services.ctem.signals import signal_listeners as listeners

NOW = datetime.now(UTC)


def _alert(*, cve: str = "", score: float | None = None, severity: str = "medium", scope: str = "") -> dict[str, Any]:
    advisory: dict[str, Any] = {"ghsa_id": f"GHSA-{cve or 'none'}", "severity": severity}
    if cve:
        advisory["cve_id"] = cve
    if score is not None:
        advisory["cvss"] = {"score": score, "vector_string": "CVSS:3.1/AV:N"}
    dependency: dict[str, Any] = {"package": {"ecosystem": "npm", "name": "tar"}, "manifest_path": "package.json"}
    if scope:
        dependency["scope"] = scope
    return {
        "action": "created",
        "alert": {
            "number": 7,
            "dependency": dependency,
            "security_advisory": advisory,
            "security_vulnerability": {"severity": severity, "first_patched_version": {"identifier": "7.5.2"}},
        },
        "repository": {"id": 991, "full_name": "filigran/xtm-one"},
    }


def _evidence(payload: dict[str, Any]) -> dict[str, Any]:
    found = listeners.match("github", "dependabot_alert.created", payload)
    assert found is not None
    return found[1]["evidence"]


def _member(external_id: str, evidence: dict[str, Any]) -> tuple[SourceIssue, list[str]]:
    issue = SourceIssue(
        source="signal",
        external_id=external_id,
        name="tar",
        assets=("filigran/xtm-one",),
        first_seen_at=NOW,
        **signal_facts.signal_own_facts(evidence),
    )
    return issue, case_cve_ids("tar", "CVE-X: tar in xtm-one", evidence)


def _summary(issues: list[SourceIssue], state: str = "new") -> dict[str, Any]:
    case = CtemCase(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        vertical="cyber",
        title="Upgrade tar to 7.5.2 in filigran/xtm-one",
        remediation_kind="upgrade",
        keys=["upgrade:tar@7.5.2"],
        pinned_issues=[],
        state=state,
        state_since=NOW,
    )
    rows = [CtemCaseIssue(case_id=case.id, source=i.source, external_id=i.external_id, open=True) for i in issues]
    view = view_of.ViewerView(issues={i.member_id: i for i in issues}, open_ids={i.member_id for i in issues})
    row = view_of.summary(case, rows, view)
    assert row is not None
    return row


def _case(alerts: list[dict[str, Any]], vulns: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    members, cves = [], {}
    for n, payload in enumerate(alerts):
        issue, named = _member(f"s{n}", _evidence(payload))
        members.append(issue)
        if named:
            cves[issue.member_id] = named
    return _summary(source.enrich_signal_issues(members, cves, vulns or []))


def test_the_listener_keeps_the_advisory_cve_cvss_and_epss() -> None:
    evidence = _evidence(_alert(cve="CVE-2026-0001", score=5.3, scope="development"))
    assert evidence["cve_id"] == "CVE-2026-0001"
    assert evidence["cvss_base_score"] == 5.3
    assert evidence["scope"] == "development"
    payload = _alert(cve="CVE-2026-0001")
    payload["alert"]["security_advisory"]["cvss_severities"] = {
        "cvss_v3": {"score": 6.1},
        "cvss_v4": {"score": 6.9},
    }
    payload["alert"]["security_advisory"]["epss"] = [{"percentage": 0.0123, "percentile": 0.4}]
    rich = _evidence(payload)
    assert rich["cvss_base_score"] == 6.9 and rich["epss"] == 0.0123


def test_an_unscored_advisory_keeps_no_cvss() -> None:
    """GitHub writes a score of 0 for an advisory it did not score: read as none."""
    assert "cvss_base_score" not in _evidence(_alert(cve="CVE-2026-0001", score=0.0))
    assert github.dependabot_cvss({}) is None and github.dependabot_epss({"epss": None}) is None


def test_a_signal_stored_before_the_fix_names_its_cve() -> None:
    """Evidence ``cve_id`` only, the display label flagged: the CVE is read at the next view."""
    stored = {"cve_id": "cve-2026-0002", "display_label": True, "severity": "medium"}
    assert case_cve_ids("tar", "CVE-2026-0002: tar in xtm-one", stored) == ["CVE-2026-0002"]
    # #4125: the gate's software CVEs stay off the advisory cve_id; the case reads it.
    assert signal_cve_ids("tar", "CVE-2026-0002: tar in xtm-one", stored) == []
    assert case_cve_ids("tar", None, {"cve_ids": ["CVE-2026-0003", "CVE-2026-0004"]}) == [
        "CVE-2026-0003",
        "CVE-2026-0004",
    ]


def test_three_scored_dependabot_members_unknown_to_opencti_give_the_cves_and_max_cvss() -> None:
    row = _case(
        [
            _alert(cve="CVE-2026-0001", score=5.3),
            _alert(cve="CVE-2026-0002", score=6.1),
            _alert(cve="CVE-2026-0003", score=3.1, severity="low"),
        ]
    )
    assert row["max_cvss"] == 6.1
    # OpenCTI was not read: KEV stays unknown, never 0 (#2225); the scores are the advisories' own.
    assert row["kev_count"] is None and row["members_facts_unread"] == 3
    assert row["max_severity"] == "medium"


def test_the_members_name_their_cve_as_lead() -> None:
    issue, named = _member("s1", _evidence(_alert(cve="CVE-2026-0001", score=5.3)))
    (enriched,) = source.enrich_signal_issues([issue], {issue.member_id: named}, [])
    assert enriched.cve == "CVE-2026-0001" and enriched.cvss == 5.3


def test_without_a_numeric_score_the_case_carries_the_advisory_severity() -> None:
    row = _case(
        [
            _alert(cve="CVE-2026-0001", severity="medium"),
            _alert(cve="CVE-2026-0002", severity="moderate"),
            _alert(cve="CVE-2026-0003", severity="low"),
        ]
    )
    assert row["max_cvss"] is None
    assert row["max_severity"] == "medium"


def test_opencti_scores_win_when_present() -> None:
    vulns = [{"id": "v1", "name": "CVE-2026-0001", "x_opencti_cvss_base_score": 9.1, "x_opencti_epss_score": 0.5}]
    row = _case([_alert(cve="CVE-2026-0001", score=5.3)], vulns)
    assert row["max_cvss"] == 9.1 and row["max_epss"] == 0.5
    assert row["kev_count"] == 0 and row["members_facts_unread"] == 0


def test_development_only_is_set_only_when_every_member_is_development() -> None:
    dev = _case([_alert(cve="CVE-2026-0001", scope="development"), _alert(cve="CVE-2026-0002", scope="development")])
    assert dev["development_only"] is True
    mixed = _case([_alert(cve="CVE-2026-0001", scope="development"), _alert(cve="CVE-2026-0002", scope="runtime")])
    assert mixed["development_only"] is False
    unknown = _case([_alert(cve="CVE-2026-0001")])
    assert unknown["development_only"] is False


def test_a_member_cached_before_the_new_fields_still_reads() -> None:
    issue, _ = _member("s1", _evidence(_alert(cve="CVE-2026-0001", scope="development")))
    data = case_facts.issue_json(issue)
    data.pop("advisory_severity")
    data.pop("dependency_scope")
    restored = case_facts.issue_from_json(data)
    assert restored.advisory_severity is None and restored.dependency_scope is None
    assert case_facts.issue_from_json(case_facts.issue_json(issue)).dependency_scope == "development"


def test_the_case_detail_names_the_gate_it_waits_on_as_the_list_rows_do() -> None:
    """UX r1 B1 on #4370: the case page's why line reads ``waiting_on.gate``, which only the list served."""
    issue, _ = _member("s1", _evidence(_alert(cve="CVE-2026-0001", score=7.5)))
    case = CtemCase(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        vertical="cyber",
        title="Upgrade tar to 7.5.2 in filigran/xtm-one",
        remediation_kind="upgrade",
        keys=["upgrade:tar@7.5.2"],
        pinned_issues=[],
        state="waiting_decision",
        state_since=NOW,
    )
    rows = [CtemCaseIssue(case_id=case.id, source=issue.source, external_id=issue.external_id, open=True)]
    view = view_of.ViewerView(issues={issue.member_id: issue}, open_ids={issue.member_id})
    waited = CtemCaseEvent(
        case_id=case.id,
        at=NOW,
        actor="system",
        kind="gate",
        from_value="ctem.remediation.decision",
        to_value="waited",
        reason="policy",
    )
    detail = view_of.hydrate(case, rows, [waited], view)
    assert detail is not None
    assert detail["waiting_on"]["gate"] == "ctem.remediation.decision"
    assert detail["waiting_on"] == view_of.case_position([waited], view, case.owner_user_id)["waiting_on"]
    assert "phase" in detail and "stalled_since" in detail
