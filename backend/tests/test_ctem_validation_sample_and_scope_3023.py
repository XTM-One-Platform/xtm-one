# SPDX-License-Identifier: Apache-2.0
"""The validation sample group setting and the validation scope record (#3023, Sam, 29 Nov 2026).

Pinned without a database:
- the organization profile names one OpenAEV asset group per platform as the
  validation sample (``validation_sample_groups``); no setting is today's profile;
- the setting is read by category, never dumped into the always-on block;
- ``record_validation`` keeps the scope, the asset count and the label on the
  validation entry; an unknown scope or a negative count is refused;
- the tool's ``scope`` object maps to those keywords.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from app.services import ctem_case_loop as loop
from app.services import ctem_cases as rules
from app.services import organization_context as oc
from app.services.builtin_tools.ctem_cases import _validation_scope


def test_no_sample_group_is_the_default() -> None:
    assert oc.OrganizationProfile().validation_sample_groups == []


def test_one_sample_group_per_platform_the_last_wins() -> None:
    profile = oc.parse_profile(
        {
            "name": "Acme",
            "validation_sample_groups": [
                {"platform": "Windows", "asset_group_id": "old", "name": "Old"},
                {"platform": "Windows", "asset_group_id": "8f3bda94", "name": "Windows sample"},
                {"platform": "Linux", "asset_group_id": "lin"},
            ],
        }
    )
    groups = {g.platform: g for g in profile.validation_sample_groups}
    assert set(groups) == {"Windows", "Linux"}
    assert groups["Windows"].asset_group_id == "8f3bda94"
    assert groups["Windows"].name == "Windows sample"


def test_an_unknown_platform_or_an_empty_group_id_is_refused() -> None:
    with pytest.raises(ValidationError):
        oc.OrganizationProfile.model_validate(
            {"validation_sample_groups": [{"platform": "Solaris", "asset_group_id": "x"}]}
        )
    with pytest.raises(ValidationError):
        oc.OrganizationProfile.model_validate(
            {"validation_sample_groups": [{"platform": "Windows", "asset_group_id": ""}]}
        )


def test_the_setting_is_never_in_the_always_on_block() -> None:
    assert "validation_sample_groups" in oc.EXPOSURE_FIELDS
    assert "validation_sample_groups" not in dict(oc.CONTRACT_FIELDS)
    profile = oc.parse_profile(
        {"name": "Acme", "validation_sample_groups": [{"platform": "Windows", "asset_group_id": "g"}]}
    )
    assert "validation_sample_groups" not in oc.legacy_dump(profile)


class _Db:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)


def _case() -> Any:
    return SimpleNamespace(
        id="00000000-0000-0000-0000-000000000001",
        organization_id=None,
        state="validating",
        remediation_kind="",
        validations=[],
        validation_plan=False,
        resolution_kind=None,
    )


async def test_record_validation_keeps_the_scope_the_count_and_the_label() -> None:
    case = _case()
    await loop.record_validation(
        _Db(),
        case,
        provider="openaev",
        kind="validation",
        ref="sim-1",
        result="pending",
        scope="sample",
        asset_count=1,
        scope_label="Windows sample",
    )
    entry = case.validations[-1]
    assert entry["scope"] == "sample"
    assert entry["asset_count"] == 1
    assert entry["scope_label"] == "Windows sample"


async def test_record_validation_without_a_scope_writes_none_of_its_keys() -> None:
    case = _case()
    await loop.record_validation(_Db(), case, provider="openaev", kind="validation", ref="sim-2", result="pending")
    entry = case.validations[-1]
    assert not {"scope", "asset_count", "scope_label"} & set(entry)


@pytest.mark.parametrize("kwargs", [{"scope": "everything"}, {"asset_count": -1}])
async def test_an_unknown_scope_or_a_negative_count_is_refused(kwargs: dict[str, Any]) -> None:
    with pytest.raises(rules.CaseRuleError):
        await loop.record_validation(
            _Db(), _case(), provider="openaev", kind="validation", ref="sim-3", result="pending", **kwargs
        )


def test_the_tool_scope_object_maps_to_the_record_keywords() -> None:
    assert _validation_scope(None) == {}
    assert _validation_scope({"kind": "case_assets", "assets": ["a", "b", "c", "d"]}) == {
        "scope": "case_assets",
        "asset_count": 4,
        "scope_label": None,
    }
    assert _validation_scope({"kind": "default", "assets": 84, "label": "All Windows x86_64"}) == {
        "scope": "default",
        "asset_count": 84,
        "scope_label": "All Windows x86_64",
    }
