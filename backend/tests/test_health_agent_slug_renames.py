"""The Platform Health fleet's agent slugs (#101 S1): the former Concierge slugs renamed.

The seed specs carry no ``concierge`` slug, handover, assignment slug or tag, and the seed
reads no former slug or assignment name (#5257): the rows still on one are moved by
migration ``n5257legacy01`` (``test_stored_legacy_values_migration_5257.py``).
"""

from __future__ import annotations

from app.agents.seed import SEED_DATA_DIR
from app.services.health import fleet_seed

_FORMER = (
    "concierge",
    "concierge-memory-steward",
    "concierge-quality-analyst",
    "concierge-flow-lab",
    "concierge-experimenter",
    "health-module-analyst",
)


def test_no_seed_spec_carries_a_concierge_slug() -> None:
    slugs = [spec.slug for spec in fleet_seed.FLEET_AGENTS]
    handovers = [slug for spec in fleet_seed.FLEET_AGENTS for slug, _ in spec.handovers]
    assignments = [spec.agent_slug for spec in fleet_seed.FLEET_ASSIGNMENTS]
    assert [slug for slug in (*slugs, *handovers, *assignments) if "concierge" in slug] == []
    assert fleet_seed.ORCHESTRATOR_SLUG == "platform-health"
    assert fleet_seed.FLEET_AGENT_TAG == "health"


def test_the_seed_reads_no_former_slug_or_name() -> None:
    for attr in ("RENAMED_FLEET_AGENT_SLUGS", "FORMER_FLEET_AGENT_TAGS", "_adopt_former_slugs"):
        assert not hasattr(fleet_seed, attr), attr
    assert not any(hasattr(spec, "former_slugs") for spec in fleet_seed.FLEET_AGENTS)
    assert not any(hasattr(spec, "former_names") for spec in fleet_seed.FLEET_ASSIGNMENTS)
    assert all(not spec.name.startswith("Concierge") for spec in fleet_seed.FLEET_ASSIGNMENTS)


def test_the_persona_files_follow_the_slugs() -> None:
    personas = SEED_DATA_DIR / "agent_persona"
    for spec in fleet_seed.FLEET_AGENTS:
        assert (personas / f"{spec.slug}.md").is_file(), spec.slug
    for former in _FORMER:
        assert not (personas / f"{former}.md").exists(), former
