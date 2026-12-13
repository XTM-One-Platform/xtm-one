# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""The "Not filled" line never contradicts the category index it follows (#2968).

The basic block indexes the categories from their row counts and closed with
a "Not filled" line read from the contract fields alone: a profile with every
contract field filled and empty address ranges said both "address_ranges: not
filled" and "Not filled: none". One status now feeds both parts.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.core.config import settings
from app.services.organization import categories as cats
from app.services.organization import injection as inj
from app.services.organization import profile as oc

COMPLETE = {
    "name": "Acme Energy",
    "sector": "energy",
    "regions": ["FR"],
    "size": "1001-5000",
    "primary_assets": [{"name": "Billing", "criticality": "high"}],
    "software": [{"vendor": "Cisco", "product": "IOS XE"}],
    "pir_ids": ["pir-1"],
    "risk_appetite": {"annual_loss_threshold": 1_000_000, "approval_threshold": 50_000},
    "loaded_hourly_rate": 120,
    "currency": "EUR",
    "ticketing": {"integration": "jira", "project": "SEC"},
}


def _row(profile: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(
        organization_id=None,
        revision=4,
        updated_at=datetime(2026, 11, 29, 6, 0, tzinfo=UTC),
        source="form",
        profile=profile,
    )


@pytest.fixture
def xtm_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "platform_mode", "xtm_one")


@pytest.fixture
def copilot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "platform_mode", "copilot")


def _empty_index_names(text: str) -> list[str]:
    return re.findall(r"^- ([a-z_]+) \([^\n]*\): not filled$", text, flags=re.MULTILINE)


def _tail(text: str) -> str:
    return text.split("Not filled: ", 1)[1].split(". Never guess a missing field.", 1)[0]


def test_a_complete_contract_with_empty_categories_covers_them_in_the_tail(xtm_one: None) -> None:
    profile = oc.parse_profile(COMPLETE)
    assert oc.missing_fields(profile) == [], "every contract field is filled"
    text = inj.render_summary(_row(COMPLETE))
    empty = _empty_index_names(text)
    assert "enterprise_knowledge" in empty
    assert not set(empty) & cats.DOMAIN_CATEGORIES, "#5331: the inventory and CTEM categories are never indexed"
    tail = _tail(text)
    assert tail != "none", "the tail never says none while the index marks a category not filled"
    assert tail == inj.EMPTY_CATEGORIES_PHRASE, "the contract is complete: only the empty categories remain"
    assert "Organization context incomplete" not in text, "the brief notice stays on the contract fields"
    assert len(text) <= inj.SUMMARY_MAX_CHARS


@pytest.mark.parametrize(
    "profile",
    [
        COMPLETE,
        {**COMPLETE, "enterprise_knowledge": [{"knowledge_base_id": "kb-1", "kind": "sop"}]},
        {"name": "Acme"},
        {},
    ],
)
@pytest.mark.parametrize("ctem_work", [True, False])
def test_every_category_the_index_marks_not_filled_is_covered_by_the_tail(
    xtm_one: None, profile: dict[str, Any], ctem_work: bool
) -> None:
    text = inj.render_summary(_row(profile), ctem_work=ctem_work)
    tail = _tail(text)
    if _empty_index_names(text):
        assert inj.EMPTY_CATEGORIES_PHRASE in tail.split(", "), tail
    else:
        assert inj.EMPTY_CATEGORIES_PHRASE not in tail
    assert len(text) <= inj.SUMMARY_MAX_CHARS and not text.endswith("...")


def test_the_tail_follows_the_one_status_helper(xtm_one: None) -> None:
    counts = inj.category_counts(oc.parse_profile(COMPLETE))
    status = inj.indexed_categories(counts)
    assert [category.name for category, _count in status] == [
        category.name
        for category in cats.CATEGORIES
        if category.name not in cats.DOMAIN_CATEGORIES and cats.indexed(category, counts[category.name])
    ]
    text = inj.render_summary(_row(COMPLETE))
    assert [category.name for category, count in status if not count] == _empty_index_names(text)


def test_every_category_and_field_filled_says_none(xtm_one: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(inj, "category_counts", lambda *_a, **_k: dict.fromkeys(cats.CATEGORY_NAMES, 1))
    text = inj.render_summary(_row(COMPLETE))
    assert not _empty_index_names(text)
    assert "Not filled: none." in text


def test_identity_only_mode_is_unchanged(copilot: None) -> None:
    text = inj.render_summary(_row(COMPLETE), ctem_work=False)
    assert "Categories:" not in text
    assert "Not filled: none." in text
    reading = oc.render_for_agent(cast(Any, _row(COMPLETE)), ctem_work=False)
    assert oc.CATEGORY_SCOPE_NOTE not in reading


def test_the_tool_reading_scopes_its_not_filled_line(xtm_one: None) -> None:
    reading = oc.render_for_agent(cast(Any, _row(COMPLETE)))
    assert "Fields not filled: none. " + oc.CATEGORY_SCOPE_NOTE in reading


def test_the_scoped_line_does_not_change_with_the_rows(xtm_one: None) -> None:
    # The scope sentence is the same with or without category rows: the head of the reading stays stable.
    empty = oc.render_for_agent(cast(Any, _row(COMPLETE))).splitlines()[:2]
    filled = oc.render_for_agent(cast(Any, _row({**COMPLETE, "assets_exposure": [{"name": "host-1"}]})))
    assert filled.splitlines()[:2] == empty
