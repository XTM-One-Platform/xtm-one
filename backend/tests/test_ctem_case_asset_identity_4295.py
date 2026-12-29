# SPDX-License-Identifier: Apache-2.0

"""#4295: a case lists one inventory asset once, whatever names its issues give it.

A signal whose subject is a host's hostname and whose gate matched the inventory record of that
host named both strings, and the case listed and counted two assets where the inventory holds
one. The names are folded by inventory identity at the view build (``ctem_case_assets.fold_issue``):
one entry per inventory asset, under its inventory name, the other names as aliases on the same
row; a name the inventory does not answer stays its own row, never merged on a guess. Counts,
the affected-assets table, the validation scopes and the CSV all read the folded list.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.services.ctem.assets import case_assets
from app.services.ctem.assets import case_versions as versions
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import case_facts
from app.services.ctem.reporting import cases_view as view_of
from app.services.ctem.validation import validation_scopes as scopes

NOW = datetime.now(UTC)
HOST = "3b328d59-d131-4de2-8ad8-e04f2a0402ee"
OTHER = "7c0e1a2b-0000-4000-8000-000000000002"
RECORD = "eu-west-worker-015"
FQDN = "worker-015.eu-west.filigran.io"


def _case() -> CtemCase:
    return CtemCase(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        vertical="cyber",
        title="Surface drift on a worker",
        remediation_kind="mitigate",
        keys=["drift:worker"],
        pinned_issues=[],
        state="new",
        state_since=NOW,
        severity="P2",
    )


def _signal(external_id: str, *assets: str, unmatched: tuple[str, ...] = ()) -> SourceIssue:
    return SourceIssue(
        source="signal", external_id=external_id, name=FQDN, assets=assets, assets_not_in_inventory=unmatched
    )


def _read(*issues: SourceIssue) -> dict[str, Any]:
    case = _case()
    rows = [CtemCaseIssue(case_id=case.id, source=i.source, external_id=i.external_id, open=True) for i in issues]
    view = view_of.ViewerView(issues={i.member_id: i for i in issues}, open_ids={i.member_id for i in issues})
    rendered = view_of.hydrate(case, rows, [], view)
    assert rendered is not None
    return rendered


def test_the_same_inventory_id_under_two_names_is_one_asset_with_an_alias() -> None:
    resolved = {FQDN: (HOST, RECORD), RECORD: (HOST, RECORD)}
    issue = case_assets.fold_issue(_signal("s-1", FQDN, RECORD), resolved)
    assert issue.assets == (RECORD,)
    assert issue.asset_aliases == ((RECORD, (FQDN,)),)
    rendered = _read(issue)
    assert rendered["asset_count"] == 1
    assert rendered["assets"] == [{"name": RECORD, "provenance": "issue", "aliases": [FQDN]}]
    affected = versions.affected_assets(rendered["issues"])
    assert affected["asset_count"] == 1
    assert [(r["name"], r.get("aliases")) for r in affected["assets"]] == [(RECORD, [FQDN])]
    # The validation scope counts the one asset, never "2 targets".
    assert scopes.candidate_scopes(rendered["assets"], [], {})["case_asset_count"] == 1


def test_two_inventory_assets_stay_two() -> None:
    resolved = {FQDN: (HOST, RECORD), "db-01": (OTHER, "db-01")}
    issue = case_assets.fold_issue(_signal("s-1", FQDN, "db-01"), resolved)
    assert issue.assets == (RECORD, "db-01")
    assert _read(issue)["asset_count"] == 2


def test_an_unresolved_name_stays_its_own_row_and_is_never_merged() -> None:
    resolved = {FQDN: (HOST, RECORD)}
    issue = case_assets.fold_issue(_signal("s-1", FQDN, "ghost-01", unmatched=("ghost-02",)), resolved)
    assert issue.assets == (RECORD, "ghost-01")
    rendered = _read(issue)
    assert rendered["asset_count"] == 2
    assert rendered["assets_not_in_inventory"] == ["ghost-02"]
    affected = versions.affected_assets(rendered["issues"])
    rows = {r["name"]: r for r in affected["assets"]}
    case_assets.mark_inventory_rows(affected["assets"])
    assert "aliases" not in rows["ghost-01"] and rows["ghost-01"].get("in_inventory") is not True


def test_two_assets_of_one_name_are_not_merged() -> None:
    resolved = {"web": (HOST, "web"), "web.corp.example": (OTHER, "web")}
    names, aliases = case_assets.fold_names(["web", "web.corp.example"], resolved)
    assert len(names) == 2 and names[0] == "web"
    assert aliases == {}


def test_two_issues_naming_one_host_differently_count_it_once() -> None:
    resolved = {FQDN: (HOST, RECORD), RECORD: (HOST, RECORD)}
    first = case_assets.fold_issue(_signal("s-1", FQDN), resolved)
    second = case_assets.fold_issue(_signal("s-2", RECORD), resolved)
    rendered = _read(first, second)
    assert rendered["asset_count"] == 1
    assert rendered["assets"][0]["name"] == RECORD and rendered["assets"][0]["aliases"] == [FQDN]


def test_nothing_resolved_leaves_the_issue_as_it_was() -> None:
    issue = _signal("s-1", "a", "b")
    assert case_assets.fold_issue(issue, {}) is issue


def test_the_aliases_survive_the_view_cache() -> None:
    resolved = {FQDN: (HOST, RECORD), RECORD: (HOST, RECORD)}
    issue = case_assets.fold_issue(_signal("s-1", FQDN, RECORD), resolved)
    back = case_facts.issue_from_json(case_facts.issue_json(issue))
    assert back.assets == (RECORD,) and back.asset_aliases == ((RECORD, (FQDN,)),)
    # A view cached before #4295 carries none.
    old = case_facts.issue_json(_signal("s-2", FQDN))
    old.pop("asset_aliases")
    assert case_facts.issue_from_json(old).asset_aliases == ()


def test_a_host_recorded_not_in_inventory_that_the_inventory_now_holds_folds_to_one_alias() -> None:
    # UX round 1 B1 on #4310: the gate recorded the host as not in the inventory; the inventory
    # now resolves it to an asset the issue already names. One row, one alias, 0 not in inventory.
    resolved = {RECORD: (HOST, RECORD), FQDN: (HOST, RECORD)}
    issue = case_assets.fold_issue(_signal("s-1", RECORD, unmatched=(FQDN, "ghost-02")), resolved)
    assert issue.assets == (RECORD,)
    assert issue.asset_aliases == ((RECORD, (FQDN,)),)
    assert issue.assets_not_in_inventory == ("ghost-02",)
    rendered = _read(issue)
    assert rendered["asset_count"] == 1
    assert rendered["assets_not_in_inventory"] == ["ghost-02"]


def test_an_alias_of_a_matched_asset_is_never_listed_not_in_inventory() -> None:
    issues = [{"assets": [RECORD], "asset_aliases": [[RECORD, [FQDN]]], "assets_not_in_inventory": [FQDN]}]
    assert case_assets.not_in_inventory(issues) == []
    assert case_assets.more_not_in_inventory(issues) == 0
    as_mapping = [{"assets": [RECORD], "asset_aliases": {RECORD: [FQDN]}, "assets_not_in_inventory": [FQDN]}]
    assert case_assets.not_in_inventory(as_mapping) == []


@pytest.mark.asyncio
async def test_fold_issues_reads_the_inventory_once_and_folds_every_member(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[set[str]] = []

    async def fake(_db: Any, _org: Any, names: Any, **_kw: Any) -> dict[str, tuple[str, str]]:
        calls.append(set(names))
        return {FQDN: (HOST, RECORD), RECORD: (HOST, RECORD)}

    monkeypatch.setattr(case_assets, "inventory_names", fake)
    issues = {"signal:s-1": _signal("s-1", FQDN, RECORD), "signal:s-2": _signal("s-2", "ghost")}
    changed = await case_assets.fold_issues(object(), uuid.uuid4(), issues)  # type: ignore[arg-type]
    assert changed == 1 and len(calls) == 1 and calls[0] == {FQDN, RECORD, "ghost"}
    assert issues["signal:s-1"].assets == (RECORD,) and issues["signal:s-2"].assets == ("ghost",)


@pytest.mark.asyncio
async def test_an_unreadable_inventory_folds_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake(_db: Any, _org: Any, _names: Any, **_kw: Any) -> dict[str, tuple[str, str]]:
        return {}

    monkeypatch.setattr(case_assets, "inventory_names", fake)
    issues = {"signal:s-1": _signal("s-1", FQDN, RECORD)}
    assert await case_assets.fold_issues(object(), uuid.uuid4(), issues) == 0  # type: ignore[arg-type]
    assert issues["signal:s-1"].assets == (FQDN, RECORD)
