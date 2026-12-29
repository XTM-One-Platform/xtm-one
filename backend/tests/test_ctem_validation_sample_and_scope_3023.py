# SPDX-License-Identifier: Apache-2.0
"""The validation sample group setting and the validation scope record (#3023, Sam, 29 Nov 2026).

Pinned without a database:
- the organization profile names one OpenAEV asset group per platform as the
  validation sample (``validation_sample_groups``); no setting is today's profile;
- the setting is read by category, never dumped into the always-on block;
- ``record_validation`` keeps the scope, the asset count and the label on the
  validation entry; an unknown scope or a negative count is refused;
- the tool's ``scope`` object maps to those keywords;
- the sample run a bounded case's card offers (#6272) answers the same keywords.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from app.services.builtin_tools.ctem_cases import _validation_scope
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import validation_record
from app.services.organization import profile as oc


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
    assert "validation_sample_groups" not in oc.agent_dump(profile)


def test_the_index_names_the_sample_groups_only_once_set() -> None:
    from app.services.organization import categories as cats

    category = cats.get("validation_sample_groups")
    assert category is not None
    assert not cats.indexed(category, 0), "an organization without a sample group keeps its block size"
    assert cats.indexed(category, 1)


def test_a_profile_filling_every_category_keeps_its_not_filled_line(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import UTC, datetime

    from app.core.config import settings
    from app.services.organization import categories as cats
    from app.services.organization import injection as inj

    monkeypatch.setattr(settings, "platform_mode", "xtm_one")
    monkeypatch.setattr(inj, "category_counts", lambda *_a, **_k: dict.fromkeys(cats.CATEGORY_NAMES, 1))
    row = SimpleNamespace(
        organization_id=None,
        revision=1,
        updated_at=datetime(2026, 11, 29, tzinfo=UTC),
        source="form",
        profile={"name": "Acme"},
    )
    text = inj.render_summary(row)
    assert len(text) <= inj.SUMMARY_MAX_CHARS and not text.endswith("...")
    # #5331: the inventory categories are read with their domain tools, never listed in the index.
    assert "- validation_sample_groups (" not in text
    assert "- tracked_organizations (tracked organizations): 1 row" in text
    assert "Not filled: " in text and "Never guess a missing field." in text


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
    await validation_record.record_validation(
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
    await validation_record.record_validation(
        _Db(), case, provider="openaev", kind="validation", ref="sim-2", result="pending"
    )
    entry = case.validations[-1]
    assert not {"scope", "asset_count", "scope_label"} & set(entry)


@pytest.mark.parametrize("kwargs", [{"scope": "everything"}, {"asset_count": -1}])
async def test_an_unknown_scope_or_a_negative_count_is_refused(kwargs: dict[str, Any]) -> None:
    with pytest.raises(rules.CaseRuleError):
        await validation_record.record_validation(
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


async def test_the_sample_run_answered_on_a_bounded_case_records_scope_sample() -> None:
    """#6272: the scope stamped on the answer of the card's sample run is what the validation entry keeps."""
    from app.services.ctem.validation.validation_scope_card import answer_scope

    stamped = answer_scope({"key": "SAMPLE", "label": "Run on the sample (Windows sample, 1 device)"})
    assert stamped is not None
    assert _validation_scope(
        {"kind": stamped["scope"], "assets": stamped["asset_count"], "label": stamped["scope_label"]}
    ) == {
        "scope": "sample",
        "asset_count": 1,
        "scope_label": "Windows sample",
    }
    case = _case()
    await validation_record.record_validation(
        _Db(),
        case,
        provider="openaev",
        kind="validation",
        ref="sim-4",
        result="pending",
        **_validation_scope(
            {"kind": stamped["scope"], "assets": stamped["asset_count"], "label": stamped["scope_label"]}
        ),
    )
    assert case.validations[-1]["scope"] == "sample"
    assert case.validations[-1]["scope_label"] == "Windows sample"
