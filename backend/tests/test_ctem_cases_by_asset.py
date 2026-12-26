"""The cases on one asset (#1178, CTEM > Inventory asset page): ``GET /ctem-cases?asset=`` and ``?asset_id=``.

A case is listed for a name when an issue the viewer sees names that asset, case and spaces folded, and for an
inventory asset when such an issue holds it by id, else names it (#6688); an issue the viewer cannot see never
reveals a case.
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime

from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.services import ctem_cases as rules
from app.services import ctem_cases_view as view_of

NOW = datetime.now(UTC)


def _case(title: str) -> CtemCase:
    return CtemCase(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        vertical="cyber",
        title=title,
        remediation_kind="upgrade",
        keys=[f"upgrade:{title}"],
        pinned_issues=[],
        state="new",
        state_since=NOW,
    )


WEB = rules.SourceIssue(source="openaev", external_id="f-1", name="CVE-2026-1", assets=("Web-01",))
DB = rules.SourceIssue(source="openaev", external_id="f-2", name="CVE-2026-2", assets=("db-01",))
HIDDEN = rules.SourceIssue(source="opencti", external_id="v-9", name="CVE-2026-9", assets=("web-01",))


def _rows(case: CtemCase, *issues: rules.SourceIssue) -> list[CtemCaseIssue]:
    return [CtemCaseIssue(case_id=case.id, source=i.source, external_id=i.external_id, open=True) for i in issues]


def _view(*issues: rules.SourceIssue) -> view_of.ViewerView:
    return view_of.ViewerView(issues={i.member_id: i for i in issues}, open_ids={i.member_id for i in issues})


def test_a_case_whose_seen_issue_names_the_asset_is_listed_whatever_the_case_and_spaces() -> None:
    web, db = _case("nginx"), _case("postgres")
    view = _view(WEB, DB)
    rows, counts = view_of.list_for_viewer([(web, _rows(web, WEB)), (db, _rows(db, DB))], view, asset="  web-01 ")
    assert [r["id"] for r in rows] == [str(web.id)]
    assert counts == {"new": 1}


def test_an_issue_the_viewer_cannot_see_never_lists_the_case() -> None:
    case = _case("tomcat")
    assert view_of.names_asset(_rows(case, HIDDEN), _view(WEB), "web-01") is False
    rows, _ = view_of.list_for_viewer([(case, _rows(case, HIDDEN))], _view(WEB), asset="web-01")
    assert rows == []


def test_an_asset_group_lists_each_case_on_any_of_its_assets_once_and_open_only_drops_resolved() -> None:
    """#5204: the asset group page's open cases, one row per case even when it names two of the group's assets."""
    both, db, done = _case("nginx"), _case("postgres"), _case("old")
    done.state = "resolved"
    cases = [(both, _rows(both, WEB, DB)), (db, _rows(db, DB)), (done, _rows(done, WEB))]
    view = _view(WEB, DB)
    rows, counts = view_of.list_for_viewer(cases, view, assets=[("a-1", "WEB-01"), ("a-2", "db-01")], open_only=True)
    assert sorted(r["id"] for r in rows) == sorted([str(both.id), str(db.id)])
    assert counts == {"new": 2, "resolved": 1}
    nobody, _ = view_of.list_for_viewer(cases, view, assets=[])
    assert nobody == []


def test_an_asset_an_issue_holds_by_id_is_never_matched_by_name() -> None:
    """#6688: two devices of one name, one of them on the case under the name that tells it apart."""
    case = _case("macos")
    label = "macbook-pro (aaaa1111)"
    issue = replace(WEB, assets=(label, "db-01"), asset_ids=((label, "aaaa1111-1"),))
    held, namesake, named = ("aaaa1111-1", "macbook-pro"), ("bbbb2222-2", "macbook-pro"), ("cccc3333-3", "DB-01")
    for asset, count in ((held, 1), (namesake, 0), (named, 1)):
        rows, _ = view_of.list_for_viewer([(case, _rows(case, issue))], _view(issue), assets=[asset])
        assert len(rows) == count, asset


def test_no_asset_filters_nothing() -> None:
    web, db = _case("nginx"), _case("postgres")
    rows, _ = view_of.list_for_viewer([(web, _rows(web, WEB)), (db, _rows(db, DB))], _view(WEB, DB), asset="")
    assert len(rows) == 2
