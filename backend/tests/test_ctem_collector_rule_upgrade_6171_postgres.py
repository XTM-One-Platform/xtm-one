# SPDX-License-Identifier: Apache-2.0
"""#6171: the corrected collector rule reaches the CTEM agents an upgraded platform already has.

The boot seed rewrites the persona of a built-in agent and the prompt of its built-in assignments, so an install
that carries the former sentence holds the new rule after the upgrade. A person cannot edit the persona of a
built-in agent (``BUILTIN_WRITABLE_AGENT_FIELDS``); a copy of it is their own agent and keeps its text. The
vulnerability orchestrator is not read here: its fleet is not seeded (``UNSEEDED_FLEET_AGENT_SLUGS``).
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select

import app.models  # noqa: F401 - registers every mapper
from app.agents import seed
from app.agents.builtin_agents import CTEM_COLLECTOR_REPAIR_RULE
from app.models.agent import Agent
from app.models.assignment import Assignment
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

_SLUGS = ("ctem-threat-response-orchestrator",)
_FORMER = "Offer and recommend an option that checks or repairs the collector first."


async def _boot(sessions: Any) -> None:
    async with sessions() as session:
        await seed.seed_builtin_agents(session, platform_mode="xtm_one")
        await seed.seed_builtin_assignments(session, platform_mode="xtm_one")
        await session.commit()


async def _texts(sessions: Any) -> tuple[dict[str, str], dict[str, str]]:
    """The personas by slug, and the prompts holding the rule or the former sentence by assignment name."""
    async with sessions() as session:
        agents = (await session.execute(select(Agent).where(Agent.slug.in_(_SLUGS)))).scalars().all()
        rows = (
            (await session.execute(select(Assignment).where(Assignment.agent_id.in_([a.id for a in agents]))))
            .scalars()
            .all()
        )
    prompts = {r.name: r.prompt for r in rows if CTEM_COLLECTOR_REPAIR_RULE in r.prompt or _FORMER in r.prompt}
    return {a.slug: a.persona for a in agents}, prompts


async def test_an_upgraded_platform_gets_the_corrected_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    shipped = [a for a in seed._seeded_builtin_agents() if a["slug"] in _SLUGS]
    monkeypatch.setattr(seed, "_seeded_builtin_agents", lambda: [dict(a) for a in shipped])
    async with scratch_database("collectorrule", tables=ALL_TABLES, extensions=("vector",)) as db:
        await _boot(db.sessions)
        personas, prompts = await _texts(db.sessions)
        assert set(personas) == set(_SLUGS) and prompts
        # The platform as the former release left it, and a person's copy of the agent.
        async with db.sessions() as session:
            for agent in (await session.execute(select(Agent).where(Agent.slug.in_(_SLUGS)))).scalars():
                agent.persona = _FORMER
                copy = Agent(user_id=None, slug=f"{agent.slug}-copy", name="A copy", persona=_FORMER)
                session.add(copy)
            for row in (await session.execute(select(Assignment).where(Assignment.name.in_(prompts)))).scalars():
                row.prompt = _FORMER
            await session.commit()

        await _boot(db.sessions)
        assert await _texts(db.sessions) == (personas, prompts)
        async with db.sessions() as session:
            copies = (await session.execute(select(Agent.persona).where(Agent.name == "A copy"))).scalars().all()

    assert all(CTEM_COLLECTOR_REPAIR_RULE in text for text in (*personas.values(), *prompts.values()))
    assert copies == [_FORMER] * len(_SLUGS)
