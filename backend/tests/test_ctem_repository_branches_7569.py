# SPDX-License-Identifier: Apache-2.0

"""#7569: which branches a relevance record names that the inventory, read on the default branch, did not read."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.github import code_host
from app.services.ctem.assets import case_versions as versions
from app.services.ctem.assets import repository_branches
from app.services.ctem.cases import case_asset_table
from app.services.ctem.core import relevance_records

AT = datetime(2026, 12, 20, tzinfo=UTC)
A, B = "asset-a", "asset-b"


def _signal(name: str, *, closed: bool = False) -> Any:
    return SimpleNamespace(id=name, decision={"closed_at_source": AT.isoformat()} if closed else {})


def _record(*branches: str, **signals: str | None) -> dict[str, Any]:
    return {"branches": list(branches), "signals": [{"id": k, "branch": v} for k, v in signals.items()]}


def _event(record: dict[str, Any] | None, *, days: int = 0, merged: bool = False) -> Any:
    return SimpleNamespace(
        kind="relevance",
        at=AT + timedelta(days=days),
        evidence=json.dumps(record) if record is not None else "not json",
        from_value="merged:other" if merged else None,
    )


@pytest.mark.parametrize(
    ("record", "signals", "left"),
    [
        pytest.param(_record("lts/1", "lts/2"), [_signal("s")], ["lts/1", "lts/2"], id="support branches"),
        pytest.param(_record("Main"), [_signal("s")], [], id="the default branch alone"),
        pytest.param(_record("main", "lts/1"), [_signal("s")], ["lts/1"], id="both"),
        pytest.param(_record(), [_signal("s")], [], id="none"),
        pytest.param(_record(s="lts/1"), [_signal("s")], ["lts/1"], id="named by its signal"),
        pytest.param(_record("lts/1"), [_signal("s", closed=True)], [], id="closed at source"),
        pytest.param(
            _record("lts/1", "lts/2", s="lts/1", t="lts/2"),
            [_signal("s", closed=True), _signal("t")],
            ["lts/2"],
            id="one branch closed at source",
        ),
        pytest.param(
            _record("lts/1", s="lts/1", t=None),
            [_signal("s", closed=True), _signal("t")],
            ["lts/1"],
            id="the open one on a branch not known",
        ),
    ],
)
def test_the_branches_left_on_one_repository(record: dict[str, Any], signals: list[Any], left: list[str]) -> None:
    found = repository_branches.branches_not_read(record, {A: {"main"}}, {A: signals})
    assert found == ({A: left} if left else {})


def test_a_signal_branch_is_compared_with_its_own_repository() -> None:
    repositories = {A: {"main"}, B: {"develop"}}
    signals = {A: [_signal("s")], B: [_signal("t")]}
    listed = _record("main", "develop")
    assert repository_branches.branches_not_read(listed, repositories, signals) == {}, "each may be a default branch"
    placed = _record("main", "develop", s="main", t="main")
    assert repository_branches.branches_not_read(placed, repositories, signals) == {B: ["main"]}


def test_a_repository_whose_default_branch_is_not_known_reads_no_branch() -> None:
    assert repository_branches.branches_not_read(_record("main"), {A: set()}, {A: [_signal("s")]}) == {A: ["main"]}


def test_the_default_branch_is_read_as_the_code_host_import_writes_it() -> None:
    row = code_host.github_repo_row({"full_name": "acme/portal", "default_branch": "Release/2.x"})
    fields = {k: {"value": v} for k, v in row.items()}
    assert repository_branches.default_branches(fields) == {"release/2.x"}
    repository = {"category": {"value": "source_code"}, "subcategory": {"value": "code_repository"}}
    assert repository_branches.default_branches(repository) == set()
    assert repository_branches.default_branches({"os_family": {"value": "Linux"}}) is None


def test_a_branch_that_shares_a_long_prefix_with_the_default_one_is_not_read() -> None:
    stem = "release/" + "x" * 120
    row = code_host.github_repo_row({"full_name": "acme/portal", "default_branch": f"{stem}-main"})
    defaults = repository_branches.default_branches({k: {"value": v} for k, v in row.items()})
    assert defaults == {f"{stem}-main"}
    signals = {A: [_signal("s")]}
    assert repository_branches.branches_not_read(_record(f"{stem}-main"), {A: defaults}, signals) == {}
    assert repository_branches.branches_not_read(_record(f"{stem}-lts"), {A: defaults}, signals) == {A: [f"{stem}-lts"]}


def test_a_default_branch_the_inventory_may_have_cut_reads_no_branch() -> None:
    tag = (repository_branches.DEFAULT_BRANCH_TAG + "x" * 200)[: repository_branches.TAG_CHARS]
    assert repository_branches.default_branches({"tags": {"value": [tag]}}) == set()


@pytest.mark.parametrize("state", ["investigating", "resolved"])
def test_branches_that_could_not_be_read_keep_an_open_case_open(state: str) -> None:
    affected: dict[str, list[str]] = {"assets": [], "versions": []}
    closing = case_asset_table.fold(affected=affected, findings=[], branches=None, case_state=state)["closing"]
    is_open = state != "resolved"
    assert closing["branches_unread"] is is_open
    assert (case_asset_table.BRANCHES_UNREAD_BLOCKER in closing["blockers"]) is is_open
    assert closing["branches_not_read"] == []
    assert "closes at its next check" not in closing["text"]


def test_the_record_that_holds_is_the_newest_of_the_case_then_of_a_merge() -> None:
    own, folded = _record("lts/1"), _record("lts/2")
    newest = relevance_records.newest_record([_event(own), _event(None, days=1), _event(folded, days=2, merged=True)])
    assert newest == (AT, own)
    assert relevance_records.newest_record([_event(own), _event(folded, days=1)]) == (AT + timedelta(days=1), folded)
    assert relevance_records.newest_record([_event(folded, merged=True)]) == (AT, folded)
    assert relevance_records.newest_record([]) is None


def test_a_row_on_the_fix_with_branches_not_read_is_unverified_and_names_them() -> None:
    rows = [{"name": "acme/portal", "asset_id": A, "branches": ["lts/1", "lts/2"]}]
    found = versions.patch_unverified({"devices": {A: {"status": "fixed"}}}, products=[], compared=[], rows=rows)
    reason = {"name": "acme/portal", "reason": versions.UNVERIFIED_BRANCH_NOT_READ, "branches": ["lts/1", "lts/2"]}
    assert found["count"] == 1 and found["assets"] == [reason]
