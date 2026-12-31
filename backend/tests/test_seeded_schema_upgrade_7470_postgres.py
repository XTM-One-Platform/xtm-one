# SPDX-License-Identifier: Apache-2.0

"""#7470 on PostgreSQL: a seeded platform gets the new schemas at boot, a person's copy keeps its own."""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select

from app.agents import seed
from app.agents.builtin_agents import BUILTIN_AGENTS
from app.models.agent import Agent
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.test_work_item_workspace_scope_postgres import _make_user

pytestmark = pytest.mark.integration

_ANALYST = "ctem-threat-relevance-analyst"
_QUANTIFIER = "ctem-risk-quantifier"
_FORMER: dict[str, Any] = {"type": "object", "properties": {"threats": {"type": "array"}}}


async def test_the_next_boot_writes_the_new_schemas_and_leaves_a_copy_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    entries = [
        {**a, "handover_agent_slugs": [], "handover_type_slugs": {}}
        for a in BUILTIN_AGENTS
        if a["slug"] in (_ANALYST, _QUANTIFIER)
    ]
    monkeypatch.setattr(seed, "_seeded_builtin_agents", lambda: [dict(e) for e in entries])

    async with scratch_database("seedschema7470", tables=ALL_TABLES, extensions=("vector",)) as db:

        async def boot() -> None:
            async with db.sessions() as session:
                await seed.seed_builtin_agents(session, platform_mode="xtm_one")
                await session.commit()

        async def schemas() -> dict[str, Any]:
            async with db.sessions() as session:
                rows = (await session.execute(select(Agent.slug, Agent.output_schema))).all()
            return {slug: schema for slug, schema in rows}

        await boot()
        async with db.sessions() as session:
            # The platform as the previous release left it, and a copy a person made of the analyst.
            for agent in (await session.execute(select(Agent))).scalars():
                agent.output_schema = _FORMER
            person = await _make_user(session, email="person@example.com")
            session.add(Agent(user_id=person.id, slug="my-analyst", name="My analyst", output_schema=_FORMER))
            await session.commit()
        before = await schemas()
        assert set(before) == {_ANALYST, _QUANTIFIER, "my-analyst"}
        assert all(schema == _FORMER for schema in before.values())

        await boot()
        upgraded = await schemas()
        await boot()
        assert await schemas() == upgraded

    threat = upgraded[_ANALYST]["properties"]["threats"]["items"]
    assert {"pir_id", "pir_score", "pir_bar", "name_match_cves"} <= set(threat["properties"])
    assert "pir_id" in threat["required"]
    assert {"proposed_scenario", "proposed_control_level"} <= set(upgraded[_QUANTIFIER]["properties"])
    assert upgraded["my-analyst"] == _FORMER
