"""A case counts one host once whatever spelling its members use (#2860).

The case's ``assets`` list folds each name (whitespace collapsed, casefold) while ``aggregates()``
counted the raw strings, so two members naming ``LAPT-X`` and ``lapt-x`` doubled ``asset_count``.
Both now fold with ``asset_keys.asset_key``: the count and the list agree.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.services.ctem.assets import case_version_history as version_history
from app.services.ctem.assets.asset_keys import asset_key
from app.services.ctem.assets.case_assets import merged_assets
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import cases as rules
from app.services.ctem.reporting import cases_view as view_of

NOW = datetime.now(UTC)
UPPER = tuple(f"LAPT-FILI-000{i}" for i in range(1, 8))
LOWER = (*(f"lapt-fili-000{i}" for i in range(1, 8)), "lapt-fili-0060")


def _case() -> CtemCase:
    return CtemCase(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        vertical="cyber",
        title="Upgrade Acme Browser",
        remediation_kind="upgrade",
        keys=["upgrade:acme-browser"],
        pinned_issues=[],
        state="new",
        state_since=NOW,
        severity="P2",
    )


def _issue(
    external_id: str,
    *,
    assets: tuple[str, ...],
    primary: tuple[str, ...] = (),
    inferred: tuple[str, ...] = (),
) -> SourceIssue:
    return SourceIssue(
        source="opencti",
        external_id=external_id,
        name=f"CVE-2026-{external_id}",
        cve=f"CVE-2026-{external_id}",
        cvss=8.1,
        epss=0.2,
        kev=False,
        assets=assets,
        primary_assets=primary,
        inferred_primary_assets=inferred,
        first_seen_at=NOW,
    )


def test_two_members_spelling_the_same_hosts_differently_count_them_once() -> None:
    agg = rules.aggregates([_issue("1", assets=UPPER), _issue("2", assets=LOWER)])
    assert agg["asset_count"] == 8


def test_spacing_and_blank_names_never_add_an_asset() -> None:
    agg = rules.aggregates([_issue("1", assets=("srv  a", " SRV A ", "", "   "))])
    assert agg["asset_count"] == 1


def test_the_case_read_count_matches_its_assets_list() -> None:
    case = _case()
    rows = [
        CtemCaseIssue(case_id=case.id, source="opencti", external_id="1", open=True),
        CtemCaseIssue(case_id=case.id, source="opencti", external_id="2", open=True),
    ]
    issues = {"opencti:1": _issue("1", assets=UPPER), "opencti:2": _issue("2", assets=LOWER)}
    view = view_of.ViewerView(issues=issues, open_ids=set(issues))
    rendered = version_history.with_asset_count(view_of.hydrate(case, rows, [], view) or {}, [])
    assert rendered["asset_count"] == len(rendered["assets"]) == 8
    assert rendered["asset_count_source"] == "issues"


def test_primary_assets_in_two_cases_are_counted_once() -> None:
    agg = rules.aggregates(
        [
            _issue("1", assets=("DC-01",), primary=("DC-01",)),
            _issue("2", assets=("dc-01",), primary=("dc-01",)),
        ]
    )
    assert agg["primary_asset_count"] == 1 and agg["inferred_primary_asset_count"] == 0


def test_a_primary_asset_proven_by_one_spelling_is_not_also_inferred_by_another() -> None:
    agg = rules.aggregates(
        [
            _issue("1", assets=("DC-01",), primary=("DC-01",)),
            _issue("2", assets=("dc-01",), primary=("dc-01",), inferred=("dc-01",)),
            _issue("3", assets=("Web-02",), primary=("Web-02",), inferred=("WEB-02",)),
        ]
    )
    assert agg["primary_asset_count"] == 1 and agg["inferred_primary_asset_count"] == 1


def test_list_and_count_share_one_folding() -> None:
    names = [*UPPER, *LOWER, " LAPT-FILI-0001 "]
    listed = merged_assets([{"assets": names}], [])
    assert len(listed) == len({asset_key(n) for n in names}) == 8
