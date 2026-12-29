# SPDX-License-Identifier: Apache-2.0
"""A closed CTEM case still reads the CVE, KEV, CVSS and EPSS of its members (#6304).

Every member of a closed case reads ``open: false`` (#5169), and the decision closes its rows,
so rollups computed on open members only left a closed case with no CVE, ``kev_count`` 0 and
no score: a per-CVE patch case on 7 devices, resolved ``not_relevant``, read ``cve_ids: []``,
``lead_cve: null``, ``max_cvss: null``, ``max_epss: null``, ``kev_count: 0``. A closed case now
computes them on every visible member; an open case keeps the open-members rule, and a member
without details or with unread facts still nulls the aggregates with their reason.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.services.builtin_tools.ctem_cases import _cve_rollups
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.reporting import cases_view as view_of

NOW = datetime(2026, 12, 20, 8, 0, tzinfo=UTC)
CVE = "CVE-2026-6304"
DEVICES = 7


def _case(state: str) -> CtemCase:
    return CtemCase(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        vertical="cyber",
        title=f"Patch {CVE}",
        remediation_kind="patch",
        keys=[f"patch:{CVE}"],
        pinned_issues=[],
        state=state,
        state_since=NOW,
    )


def _issue(n: int) -> SourceIssue:
    return SourceIssue(
        source="opencti",
        external_id=f"vuln-{n}",
        name=CVE,
        cve=CVE,
        cvss=7.5,
        epss=0.74,
        kev=True,
        assets=(f"device-{n}",),
        first_seen_at=NOW,
    )


def _shape(state: str, *, rows_open: bool) -> tuple[CtemCase, list[CtemCaseIssue], view_of.ViewerView]:
    """The #6304 shape: one CVE on 7 devices, each member KEV, CVSS 7.5, EPSS 0.74."""
    case = _case(state)
    issues = [_issue(n) for n in range(DEVICES)]
    rows = [CtemCaseIssue(case_id=case.id, source=i.source, external_id=i.external_id, open=rows_open) for i in issues]
    view = view_of.ViewerView(
        issues={i.member_id: i for i in issues}, open_ids={i.member_id for i in issues} if rows_open else set()
    )
    return case, rows, view


def _hydrated(state: str, *, rows_open: bool) -> dict[str, Any]:
    case, rows, view = _shape(state, rows_open=rows_open)
    out = view_of.hydrate(case, rows, [], view)
    assert out is not None
    return out


@pytest.mark.parametrize("rows_open", [False, True], ids=["rows-closed", "rows-open-at-source"])
def test_a_case_resolved_not_relevant_keeps_its_facts(rows_open: bool) -> None:
    case, rows, view = _shape("resolved", rows_open=rows_open)
    row = view_of.summary(case, rows, view)
    assert row is not None
    # The same facts as the open case: kev_count counts each KEV product member (one per device).
    assert (row["kev_count"], row["max_cvss"], row["max_epss"]) == (DEVICES, 7.5, 0.74)
    assert row["aggregates_restricted"] is False
    # The open counts keep the #2675 rule: a closed case works none of its members.
    assert row["open_issue_count"] == 0


@pytest.mark.parametrize("rows_open", [False, True], ids=["rows-closed", "rows-open-at-source"])
def test_the_case_read_of_a_closed_case_names_its_cve(rows_open: bool) -> None:
    rendered = _hydrated("resolved", rows_open=rows_open)
    # Every member still reads open: false on a closed case (#5169).
    assert all(i.get("open") is False for i in rendered["issues"])
    rollups = _cve_rollups(rendered, rendered["issues"])
    assert rollups["cve_ids"] == [CVE]
    assert rollups["lead_cve"] == CVE


def test_the_same_case_open_reads_the_same_facts() -> None:
    case, rows, view = _shape("analyzing", rows_open=True)
    row = view_of.summary(case, rows, view)
    assert row is not None
    assert (row["kev_count"], row["max_cvss"], row["max_epss"]) == (DEVICES, 7.5, 0.74)
    rendered = _hydrated("analyzing", rows_open=True)
    assert _cve_rollups(rendered, rendered["issues"])["cve_ids"] == [CVE]


def test_an_open_case_still_leaves_out_a_member_closed_at_source() -> None:
    case = _case("analyzing")
    kept = SourceIssue(
        source="opencti", external_id="open-1", name="a", cve="CVE-2026-0001", cvss=5.0, epss=0.1, assets=("h-1",)
    )
    gone = SourceIssue(
        source="opencti",
        external_id="gone-1",
        name="b",
        cve="CVE-2026-0002",
        cvss=9.8,
        epss=0.9,
        kev=True,
        assets=("h-2",),
    )
    rows = [
        CtemCaseIssue(case_id=case.id, source="opencti", external_id="open-1", open=True),
        CtemCaseIssue(case_id=case.id, source="opencti", external_id="gone-1", open=False),
    ]
    view = view_of.ViewerView(issues={kept.member_id: kept, gone.member_id: gone}, open_ids={kept.member_id})
    row = view_of.summary(case, rows, view)
    assert row is not None
    assert (row["kev_count"], row["max_cvss"], row["max_epss"]) == (0, 5.0, 0.1)
    # #6596: the closed member's device is still a device of the case; the open ones have their own count.
    assert (row["asset_count"], row["open_asset_count"]) == (2, 1)
    rendered = view_of.hydrate(case, rows, [], view)
    assert rendered is not None
    assert _cve_rollups(rendered, rendered["issues"])["cve_ids"] == ["CVE-2026-0001"]


def test_a_closed_case_with_a_member_without_details_stays_restricted() -> None:
    case, rows, view = _shape("resolved", rows_open=False)
    hidden = rows[0]
    view.issues.pop(f"{hidden.source}:{hidden.external_id}", None)
    view.unavailable.add(f"{hidden.source}:{hidden.external_id}")
    row = view_of.summary(case, rows, view)
    assert row is not None
    assert row["aggregates_restricted"] is True
    assert (row["max_cvss"], row["max_epss"]) == (None, None)
