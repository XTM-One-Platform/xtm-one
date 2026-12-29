"""GET /ctem-metrics/stage-agents and /my-stage-agents read the agents in two
queries (#3164): the seeded analysts by slug, every override candidate by id.

The rows keep their contract: an override whose agent exists is reported (a
disabled one too, never effective), a deleted one is dropped, the user scope's
default is the enabled platform pick or the seeded analyst.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

from app.api.v1 import ctem_metrics
from app.services.ctem.core.scoring import STAGE_KEYS
from app.services.ctem.core.verticals import CTEM_STAGE_AGENT_SLUGS


def _agent(slug: str | None = None, *, enabled: bool = True):
    return SimpleNamespace(id=uuid.uuid4(), slug=slug, name=f"agent {slug or 'custom'}", enabled=enabled)


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return iter(self._rows)


class _FakeDb:
    """Answers the two agent reads from a registry; counts every query."""

    def __init__(self, agents):
        self.agents = agents
        self.queries = 0

    async def execute(self, statement):
        self.queries += 1
        compiled = statement.compile()
        params = list(compiled.params.values())
        values = params[0] if params else []
        text = str(compiled)
        if "agents.slug IN" in text:
            return _Result([a for a in self.agents if a.slug in values])
        wanted = {str(v) for v in values}
        return _Result([a for a in self.agents if str(a.id) in wanted])


def _patch_settings(monkeypatch, stage_map=None, brief_map=None):
    async def fake_ps(db):
        return SimpleNamespace(ctem_stage_agent_ids=stage_map, ctem_briefing_agent_ids=brief_map)

    monkeypatch.setattr(ctem_metrics, "get_platform_settings", fake_ps)


async def test_platform_scope_two_agent_reads_and_override_semantics(monkeypatch):
    seeded = {stage: _agent(slug) for stage, slug in CTEM_STAGE_AGENT_SLUGS.items()}
    brief_seeded = _agent("exposure-briefing-analyst")
    custom = _agent()
    disabled = _agent(enabled=False)
    deleted_id = str(uuid.uuid4())
    first, second, third = STAGE_KEYS[0], STAGE_KEYS[1], STAGE_KEYS[2]
    _patch_settings(
        monkeypatch,
        stage_map={"cyber": {first: str(custom.id).upper(), second: str(disabled.id), third: deleted_id}},
        brief_map={"cyber": str(custom.id)},
    )
    db = _FakeDb([*seeded.values(), brief_seeded, custom, disabled])

    out = await ctem_metrics._stage_agents_response(db, "cyber", user=None)

    assert db.queries == 2
    rows = {row["stage"]: row for row in out["stages"]}
    assert rows[first]["override_agent_id"] == str(custom.id).upper()
    assert rows[first]["effective_agent_id"] == str(custom.id)
    assert rows[second]["override_agent_id"] == str(disabled.id)
    assert rows[second]["effective_agent_id"] == str(seeded[second].id)
    assert rows[third]["override_agent_id"] is None
    assert rows[third]["effective_agent_id"] == str(seeded[third].id)
    for stage in STAGE_KEYS[3:]:
        assert rows[stage]["default_agent_id"] == str(seeded[stage].id)
        assert rows[stage]["override_agent_id"] is None
    assert out["briefing"]["default_agent_id"] == str(brief_seeded.id)
    assert out["briefing"]["effective_agent_id"] == str(custom.id)


async def test_user_scope_default_is_the_enabled_platform_pick(monkeypatch):
    seeded = {stage: _agent(slug) for stage, slug in CTEM_STAGE_AGENT_SLUGS.items()}
    platform_pick = _agent()
    platform_disabled = _agent(enabled=False)
    mine = _agent()
    first, second = STAGE_KEYS[0], STAGE_KEYS[1]
    _patch_settings(
        monkeypatch,
        stage_map={"cyber": {first: str(platform_pick.id), second: str(platform_disabled.id)}},
    )
    user = SimpleNamespace(
        ctem_stage_agent_ids={"cyber": {first: str(mine.id)}},
        ctem_briefing_agent_ids=None,
    )
    db = _FakeDb([*seeded.values(), platform_pick, platform_disabled, mine])

    out = await ctem_metrics._stage_agents_response(db, "cyber", user=user)

    assert db.queries == 2
    rows = {row["stage"]: row for row in out["stages"]}
    assert rows[first]["default_agent_id"] == str(platform_pick.id)
    assert rows[first]["effective_agent_id"] == str(mine.id)
    assert rows[second]["default_agent_id"] == str(seeded[second].id)
    assert rows[second]["override_agent_id"] is None
    assert out["briefing"]["default_agent_id"] is None
    assert out["briefing"]["default_agent_slug"] == "exposure-briefing-analyst"


async def test_no_override_reads_the_seeded_analysts_only(monkeypatch):
    seeded = {stage: _agent(slug) for stage, slug in CTEM_STAGE_AGENT_SLUGS.items()}
    _patch_settings(monkeypatch)
    db = _FakeDb(list(seeded.values()))

    out = await ctem_metrics._stage_agents_response(db, "cyber", user=None)

    assert db.queries == 1
    assert [row["effective_agent_id"] for row in out["stages"]] == [str(seeded[stage].id) for stage in STAGE_KEYS]
