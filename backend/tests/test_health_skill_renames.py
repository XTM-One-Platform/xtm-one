"""Platform Health S1 (#101): the seeded skills ``concierge-*`` are ``health-*``.

The seed reads no former slug (#5257): a row still tagged ``slug:<former>`` is retagged in
place by migration ``n5257legacy01`` (``test_stored_legacy_values_migration_5257.py``).
"""

from __future__ import annotations

from pathlib import Path

from app.agents import builtin_agents, seed
from app.agents.builtin_agents import BUILTIN_SKILLS
from app.services.health.fleet_seed import FLEET_AGENTS

_SKILL_CONTENT = Path(seed.__file__).parent / "seed_data" / "skill_content"
_FORMER = ("concierge-quality-analyst", "concierge-experimenter", "concierge-flow-lab", "health-opencti-checks")


def test_no_former_skill_slug_is_seeded_or_read() -> None:
    slugs = {skill["slug"] for skill in BUILTIN_SKILLS}
    for former in _FORMER:
        assert former not in slugs
        assert not (_SKILL_CONTENT / f"{former}.md").exists()
    assert not hasattr(builtin_agents, "RENAMED_BUILTIN_SKILL_SLUGS")
    assert not hasattr(seed, "_adopt_renamed_skills")


def test_no_seeded_skill_keeps_a_concierge_slug_or_tag() -> None:
    for skill in BUILTIN_SKILLS:
        assert not skill["slug"].startswith("concierge-")
        assert "concierge" not in skill.get("tags", [])


def test_fleet_agents_carry_seeded_skill_slugs() -> None:
    slugs = {skill["slug"] for skill in BUILTIN_SKILLS}
    for spec in FLEET_AGENTS:
        for slug in spec.skill_slugs:
            assert slug in slugs, (spec.slug, slug)
            assert (_SKILL_CONTENT / f"{slug}.md").is_file()
