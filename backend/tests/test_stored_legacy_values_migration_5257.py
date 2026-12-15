"""Migration ``n5257legacy01`` (#5257): the stored values still read under a former name.

The pure rewrites are tested here; the readers they replace are gone (each module's own test
asserts it). The maps are frozen in the migration: they must name only values the code no
longer writes.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from app.models.ctem_case import CLOSED_STATES, OPEN_STATES
from app.services.health import audit_actions
from app.services.health.fleet_seed import (FLEET_AGENT_TAG, FLEET_AGENTS,
                                            FLEET_ASSIGNMENTS,
                                            ORCHESTRATOR_SLUG)
from app.services.health.naming import DEFAULT_NAME
from app.services.health.pets import BUILTIN_SLUGS

_PATH = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "n5257legacy01_migrate_stored_legacy_values.py"


@pytest.fixture(scope="module")
def m():
    spec = importlib.util.spec_from_file_location("n5257legacy01", _PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_every_target_is_a_current_value(m) -> None:
    assert set(m.PETS.values()) <= set(BUILTIN_SLUGS)
    assert not set(m.PETS) & set(BUILTIN_SLUGS)
    current_agents = {spec.slug for spec in FLEET_AGENTS}
    assert set(m.AGENT_SLUGS.values()) <= current_agents
    assert not set(m.AGENT_SLUGS) & current_agents
    assert (m.AGENT_TAG, m.ORCHESTRATOR_SLUG, m.DEFAULT_NAME) == (FLEET_AGENT_TAG, ORCHESTRATOR_SLUG, DEFAULT_NAME)
    names = {(spec.agent_slug, spec.name) for spec in FLEET_ASSIGNMENTS}
    assert set(m.ASSIGNMENT_NAMES.values()) <= names
    assert not set(m.ASSIGNMENT_NAMES) & {name for _, name in names}
    assert set(m.AUDIT_ACTIONS.values()) == {
        audit_actions.DATASET_BUILD,
        audit_actions.EVALUATION_LAUNCH,
        audit_actions.DRY_RUN_WRITE,
        audit_actions.SANDBOX_RUN,
    }
    assert set(m.CASE_STATES.values()) <= set(OPEN_STATES) | set(CLOSED_STATES)
    assert not set(m.CASE_STATES) & (set(OPEN_STATES) | set(CLOSED_STATES))


def test_a_preference_on_a_former_pet_moves_and_nothing_else(m) -> None:
    assert m.rewrite_pet({"enabled": True, "pet": "alfred"}) == {"enabled": True, "pet": "butler"}
    assert m.rewrite_pet({"enabled": True, "pet": "butler"}) is None
    assert m.rewrite_pet({"enabled": False}) is None
    assert m.rewrite_pet(None) is None
    assert m.rewrite_pet(m.load_json('{"pet": "alfred"}')) == {"pet": "butler"}


def test_a_skill_on_a_former_slug_is_retagged_in_place(m) -> None:
    assert m.retag_skill(["builtin", "slug:concierge-flow-lab"]) == ["builtin", "slug:health-flow-lab"]
    assert m.retag_skill(["builtin", "slug:health-flow-lab"]) is None
    assert m.retag_skill(None) is None
    assert m.skill_slug(["x", "slug:a"]) == "a"


def test_an_agent_takes_the_fleet_tag_once(m) -> None:
    assert m.retag_agent(["concierge", "kept"]) == ["kept", "health"]
    assert m.retag_agent(["health", "concierge"]) == ["health"]
    assert m.retag_agent(None) == ["health"]


@pytest.mark.parametrize(
    ("stored", "absolute"),
    [
        ("/docs/administration/health#openaev-checks", "https://filigran.io/docs/xtm-one/administer/platform-health/"),
        ("/docs/administration/platform-health#x", "https://filigran.io/docs/xtm-one/administer/platform-health/"),
        ("/docs/xtm-one/use/chat#start", "https://filigran.io/docs/xtm-one/use/chat/#start"),
        ("https://filigran.io/docs/xtm-one/", None),
        ("", None),
    ],
)
def test_a_relative_docs_link_becomes_absolute(m, stored, absolute) -> None:
    assert m.absolute_docs_link(stored) == absolute


def test_a_follow_through_section_becomes_the_impact_it_was_read_as(m) -> None:
    impact = m.follow_through_impact("Brief\n\nFOLLOW-THROUGH (EA): apply it", "agent-1")
    assert impact == {"targets": ["agent-1"], "kind": "capability", "instructions": None}
    assert m.follow_through_impact("Brief", "agent-1") is None
    assert m.follow_through_impact("FOLLOW-THROUGH (EA)", None) is None


def test_the_downgrade_writes_nothing_back(m) -> None:
    import inspect

    source = inspect.getsource(m.downgrade)
    assert "execute" not in source and "op." not in source
