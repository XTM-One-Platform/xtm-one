# SPDX-License-Identifier: Apache-2.0
"""#4442: the issue rows and the affected asset rows of a case name the CVSS version of their score.

The case header already says "CVSS v4 (OpenCTI)" under its Max CVSS; an issue row gave the
score alone and the Affected assets "Max CVSS" column too (UX advisory A1 of round 1 on #4463).
A row now carries the version (and the source) its score was read in, only when it knows them
and only with a score, so an older row or an unscored one keeps its shape.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.services.ctem.assets import case_versions as versions
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.reporting import cases_view as view_of

NOW = datetime.now(UTC)


def _case() -> CtemCase:
    return CtemCase(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        vertical="cyber",
        title="Code flaw in a dependency",
        remediation_kind="patch",
        keys=["cve:web"],
        pinned_issues=[],
        state="new",
        state_since=NOW,
        severity="P2",
    )


def _read(*issues: SourceIssue) -> dict[str, Any]:
    case = _case()
    rows = [CtemCaseIssue(case_id=case.id, source=i.source, external_id=i.external_id, open=True) for i in issues]
    view = view_of.ViewerView(issues={i.member_id: i for i in issues}, open_ids={i.member_id for i in issues})
    rendered = view_of.hydrate(case, rows, [], view)
    assert rendered is not None
    return rendered


def _issue(external_id: str, cve: str, cvss: float | None, version: str | None, source: str | None, *assets: str):
    return SourceIssue(
        source="opencti",
        external_id=external_id,
        name=cve,
        cve=cve,
        cvss=cvss,
        cvss_version=version,
        cvss_source=source,
        assets=assets,
    )


def test_an_issue_row_names_the_version_and_source_of_its_score() -> None:
    rendered = _read(_issue("v-1", "CVE-2026-114604", 8.4, "4", "opencti", "web-01"))
    (row,) = rendered["issues"]
    assert row["cvss"] == 8.4
    assert row["cvss_version"] == "4"
    assert row["cvss_source"] == "opencti"


def test_an_unscored_or_unversioned_row_keeps_its_shape() -> None:
    rendered = _read(
        _issue("v-1", "CVE-2026-0001", None, "4", "opencti", "web-01"),
        _issue("v-2", "CVE-2026-0002", 7.5, None, None, "db-01"),
    )
    rows = {r["external_id"]: r for r in rendered["issues"]}
    assert "cvss_version" not in rows["v-1"] and "cvss_source" not in rows["v-1"]
    assert rows["v-2"]["cvss"] == 7.5
    assert "cvss_version" not in rows["v-2"] and "cvss_source" not in rows["v-2"]


def test_an_affected_asset_row_names_the_version_of_its_max_cvss() -> None:
    rendered = _read(
        _issue("v-1", "CVE-2026-114604", 8.4, "4", "opencti", "web-01"),
        _issue("v-2", "CVE-2026-104852", 8.2, "3", "opencti", "web-01", "db-01"),
        _issue("v-3", "CVE-2026-0003", 6.1, None, None, "app-01"),
    )
    rows = {r["name"]: r for r in versions.affected_assets(rendered["issues"])["assets"]}
    assert (rows["web-01"]["max_cvss"], rows["web-01"]["max_cvss_version"]) == (8.4, "4")
    assert (rows["db-01"]["max_cvss"], rows["db-01"]["max_cvss_version"]) == (8.2, "3")
    assert rows["app-01"]["max_cvss"] == 6.1
    assert "max_cvss_version" not in rows["app-01"]


def test_a_higher_unversioned_score_drops_the_lower_scores_version() -> None:
    rendered = _read(
        _issue("v-1", "CVE-2026-0001", 5.0, "4", "opencti", "web-01"),
        _issue("v-2", "CVE-2026-0002", 9.0, None, None, "web-01"),
    )
    (row,) = versions.affected_assets(rendered["issues"])["assets"]
    assert row["max_cvss"] == 9.0
    assert "max_cvss_version" not in row
