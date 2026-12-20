# SPDX-License-Identifier: Apache-2.0

"""#6306: a device id the inventory matcher answers ambiguous folds onto the issue's own asset.

Two unreconciled inventory records of one laptop both hold its directory (Entra) device id: the
matcher answers the id ambiguous, so the case read left it under "not in inventory" beside the
laptop it names. When exactly one of its candidates is an asset the same issue already names, the
finding paired them: the id folds as that asset's alias. Otherwise it stays unresolved.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.services import ctem_case_assets as case_assets
from app.services import ctem_cases as rules

LAPTOP = "5f0a1c2e-0000-4000-8000-000000000001"
OTHER = "5f0a1c2e-0000-4000-8000-000000000002"
THIRD = "5f0a1c2e-0000-4000-8000-000000000003"
DEVICE_ID = "d08d26c6-e8ed-4e75-8669-a944b6b9a806"


def _signal(*assets: str, unmatched: tuple[str, ...] = ()) -> rules.SourceIssue:
    return rules.SourceIssue(
        source="signal", external_id="s-1", name="lapt-x", assets=assets, assets_not_in_inventory=unmatched
    )


def test_an_ambiguous_id_with_one_candidate_on_the_issue_folds_as_its_alias() -> None:
    resolved = {"lapt-x": (LAPTOP, "lapt-x")}
    ambiguous = {DEVICE_ID: [(LAPTOP, "lapt-x"), (OTHER, "lapt-x-intune")]}
    issue = case_assets.fold_issue(_signal("lapt-x", unmatched=(DEVICE_ID,)), resolved, ambiguous)
    assert issue.assets == ("lapt-x",)
    assert issue.asset_aliases == (("lapt-x", (DEVICE_ID,)),)
    assert issue.assets_not_in_inventory == ()


def test_an_ambiguous_id_with_no_candidate_on_the_issue_stays_unresolved() -> None:
    resolved = {"lapt-x": (LAPTOP, "lapt-x")}
    ambiguous = {DEVICE_ID: [(OTHER, "a"), (THIRD, "b")]}
    issue = case_assets.fold_issue(_signal("lapt-x", unmatched=(DEVICE_ID,)), resolved, ambiguous)
    assert issue.assets_not_in_inventory == (DEVICE_ID,)


def test_an_ambiguous_id_two_of_whose_candidates_are_on_the_issue_is_never_guessed() -> None:
    resolved = {"lapt-x": (LAPTOP, "lapt-x"), "lapt-y": (OTHER, "lapt-y")}
    ambiguous = {DEVICE_ID: [(LAPTOP, "lapt-x"), (OTHER, "lapt-y")]}
    assert case_assets.settle_ambiguous(["lapt-x", "lapt-y", DEVICE_ID], resolved, ambiguous) == {}


@pytest.mark.asyncio
async def test_fold_issues_settles_the_ambiguous_answer_of_the_matcher(monkeypatch: pytest.MonkeyPatch) -> None:
    async def matcher(_db: Any, _org: Any, names: Any, *, ambiguous: Any = None, **_kw: Any) -> Any:
        if ambiguous is not None:
            ambiguous[DEVICE_ID] = [(LAPTOP, "lapt-x"), (OTHER, "lapt-x-intune")]
        return {"lapt-x": (LAPTOP, "lapt-x")}

    async def no_join(*_a: Any, **_kw: Any) -> dict[str, tuple[str, str]]:
        return {}

    monkeypatch.setattr(case_assets, "inventory_names", matcher)
    monkeypatch.setattr(case_assets, "host_identities", no_join)
    issues = {"signal:s-1": _signal("lapt-x", unmatched=(DEVICE_ID,))}
    assert await case_assets.fold_issues(object(), uuid.uuid4(), issues) == 1  # type: ignore[arg-type]
    assert issues["signal:s-1"].assets_not_in_inventory == ()
    assert issues["signal:s-1"].asset_aliases == (("lapt-x", (DEVICE_ID,)),)
