# SPDX-License-Identifier: Apache-2.0

"""No agent-facing text reports or advertises an inventory or CTEM category as organization context (#5929).

Since #5251 / #5261 the software lives in the Software store and since #5188 / #5331
``get_organization`` refuses the inventory and CTEM categories (``DOMAIN_CATEGORIES``).
The missing-fields list still named ``software``, so every CTEM run on a platform whose
software comes from inventory syncs was told to add "Organization context incomplete:
missing software" to its briefs. One list now decides what is missing: the summary tail,
the brief notice, the agent reading, the profile API and the Settings box read it alike.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.core.config import settings
from app.services.organization import categories as cats
from app.services.organization import injection as inj
from app.services.organization import profile as oc

#: Every organization field filled, no inline software: the software is in the Software store.
FILLED: dict[str, Any] = {
    "name": "Acme Energy",
    "sector": "energy",
    "regions": ["FR"],
    "size": "1001-5000",
    "primary_assets": [{"name": "Billing", "criticality": "high"}],
    "pir_ids": ["pir-1"],
    "risk_appetite": {"annual_loss_threshold": 1_000_000, "approval_threshold": 50_000},
    "loaded_hourly_rate": 120,
    "currency": "EUR",
}

#: Names that are never organization context: the domain categories and the removed field names.
NEVER_REPORTED = sorted(cats.DOMAIN_CATEGORIES | {"tech_stack", "crown_jewels"})

PROFILES: list[dict[str, Any]] = [
    FILLED,
    {**FILLED, "software": [{"vendor": "Cisco", "product": "IOS XE"}]},
    {"name": "Acme"},
    {},
]


def _row(profile: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(
        organization_id=None,
        revision=1,
        updated_at=datetime(2026, 12, 16, 14, 0, tzinfo=UTC),
        source="form",
        profile=profile,
    )


@pytest.fixture(autouse=True)
def _xtm_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "platform_mode", "xtm_one")


def _tail(text: str) -> str:
    return text.split("Not filled: ", 1)[1].split(". Never guess a missing field.", 1)[0]


def _notice_fields(text: str) -> list[str]:
    found = re.search(r"Organization context incomplete: missing (.+?)\. The analysis", text)
    return found.group(1).split(", ") if found else []


def test_a_filled_profile_with_software_in_the_store_reports_nothing_missing() -> None:
    profile = oc.parse_profile(FILLED)
    assert profile.software == [], "the software is in the store, not the profile JSON"
    assert oc.missing_fields(profile) == [], "the profile API and the Settings box read this list"
    text = inj.render_summary(_row(FILLED), ctem_work=True, asset_counts={"software": 10657})
    assert "Organization context incomplete" not in text
    assert "software" not in _tail(text)
    reading = oc.render_for_agent(cast(Any, _row(FILLED)), ctem_work=True)
    assert "Organization context incomplete" not in reading
    assert "Fields not filled: none." in reading


def test_the_registry_never_holds_a_domain_category() -> None:
    reported = {path for path, _label in oc.reported_fields()}
    assert not reported & cats.DOMAIN_CATEGORIES
    assert "software" not in reported


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize("ctem_work", [True, False])
def test_no_domain_category_is_ever_reported_missing(profile: dict[str, Any], ctem_work: bool) -> None:
    missing = oc.missing_fields(oc.parse_profile(profile))
    assert not set(missing) & set(NEVER_REPORTED), missing
    labels = dict(oc.CONTRACT_FIELDS)
    text = inj.render_summary(_row(profile), ctem_work=ctem_work)
    tail = _tail(text).split(", ")
    notice = _notice_fields(text)
    for name in NEVER_REPORTED:
        assert name not in tail and name not in notice, (name, text)
    assert "software" not in notice
    # The notice can never name a field the tail does not (#5929): a subset, by label.
    assert set(notice) <= set(tail) | {labels[path] for path in missing if path in {c.field for c in cats.CATEGORIES}}
    reading = oc.render_for_agent(cast(Any, _row(profile)), ctem_work=ctem_work)
    assert "missing software" not in reading


def test_the_notice_names_only_fields_the_tail_names() -> None:
    # Fields outside the category index (sector, currency...) are named in the tail and the notice alike.
    profile = {"name": "Acme", "primary_assets": [{"name": "Billing"}], "pir_ids": ["pir-1"]}
    text = inj.render_summary(_row(profile), ctem_work=True)
    tail = set(_tail(text).split(", "))
    notice = _notice_fields(text)
    assert notice, "the contract is incomplete: the notice is asked"
    assert set(notice) <= tail, (notice, tail)


def test_no_profile_saved_names_no_domain_category() -> None:
    text = oc.render_for_agent(None, ctem_work=True)
    for name in ("software", "assets_exposure", "asset_groups"):
        assert f" {name}," not in text and f" {name}." not in text


def _listed_categories() -> set[str]:
    return set(cats.available_names())


def _agent_facing_texts() -> list[str]:
    """Tool and parameter descriptions of get_organization, the summary, the agent reading, the exposure line."""
    from app.services.builtin_tools import organization as tool_module

    texts: list[str] = []
    source = Path(tool_module.__file__).read_text(encoding="utf-8")
    texts.append(source.split("definition = ToolDefinition(", 1)[1].split("source=_SOURCE", 1)[0])
    full: dict[str, Any] = {
        **FILLED,
        "assets_exposure": [{"name": "host-1"}],
        "asset_groups": [{"name": "dmz"}],
        "prioritization_policy": {"cvss_min": 7},
    }
    every: list[dict[str, Any]] = [*PROFILES, full]
    for profile in every:
        texts.append(inj.render_summary(_row(profile), ctem_work=True))
        texts.append(oc.exposure_line(oc.parse_profile(profile)))
        if not profile.get("software"):
            # A legacy inline software row is quoted data in the reading, not a category it names.
            texts.append(oc.render_for_agent(cast(Any, _row(profile)), ctem_work=True))
    texts.append(oc.render_for_agent(None, ctem_work=True))
    return texts


def test_no_agent_facing_text_names_a_category_get_organization_does_not_list() -> None:
    refused = cats.DOMAIN_CATEGORIES - _listed_categories()
    assert refused, "the domain categories are refused by get_organization"
    call = re.compile(r'get_organization\(category="?([a-z_]+)"?\)')
    for text in _agent_facing_texts():
        for named in call.findall(text):
            assert named in _listed_categories() or named == "NAME", (named, text)
        for name in refused:
            # A refused category is never named, as an identifier, in any agent-facing text.
            assert not re.search(rf"(?<![a-z_]){re.escape(name)}(?![a-z_])", text), (name, text)
