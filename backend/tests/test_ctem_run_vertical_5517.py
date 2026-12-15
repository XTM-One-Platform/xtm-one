"""One vertical per CTEM run (#5517).

A stage or briefing refresh for one vertical stamps ``ctem_vertical`` in its
trigger context, and the stored assessment is filed under it. The run's system
prompt named the person's saved preference instead, so a cyber card refreshed
by a person whose preference was FIMI ran the analyst on FIMI and displayed a
FIMI assessment. The trigger's vertical now wins for the run; a run without
one keeps the preference.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, PropertyMock, patch

import pytest
from app.models.agent import Agent
from app.models.assignment import Assignment
from app.services.assignment_helpers import (_build_system_message,
                                             run_ctem_vertical)
from app.services.builtin_tools.prompting import build_identity_context
from app.services.ctem_verticals import CTEM_STAGE_AGENT_SLUGS
from sqlalchemy.ext.asyncio import AsyncSession

_FIMI_USER = SimpleNamespace(
    full_name="Ada Lovelace",
    email="ada@example.com",
    title=None,
    timezone="Europe/Paris",
    ctem_vertical="fimi",
)


@pytest.fixture(autouse=True)
def _xtm_one() -> Iterator[None]:
    # The vertical line is XTM One's: pinned, whatever mode the suite runs in.
    with patch("app.core.config.Settings.is_xtm_one", new_callable=PropertyMock, return_value=True):
        yield


class _UserDB:
    def __init__(self, user: object) -> None:
        self._user = user

    async def execute(self, *args: Any, **kwargs: Any) -> MagicMock:
        result = MagicMock()
        result.scalar_one_or_none.return_value = self._user
        return result


def _run(context: object) -> SimpleNamespace:
    return SimpleNamespace(trigger_context=context)


async def _prompt(slug: str, ctem_vertical: str | None) -> str:
    return await _build_system_message(
        db=cast(AsyncSession, _UserDB(_FIMI_USER)),
        agent=Agent(name=slug, slug=slug, persona="You are a CTEM stage analyst.", guardrails=""),
        assignment=Assignment(
            agent_id=uuid.uuid4(),
            name="Stage assessment",
            trigger_type="manual",
            trigger_config={},
            prompt="Assess the stage.",
        ),
        user_id=uuid.uuid4(),
        user_memory_text="",
        agent_memory_text="",
        element_bindings={},
        ctem_vertical=ctem_vertical,
    )


@pytest.mark.parametrize("trigger_type", ["stage_refresh", "briefing_refresh"])
def test_the_trigger_names_the_run_vertical(trigger_type: str) -> None:
    assert run_ctem_vertical(_run({"type": trigger_type, "ctem_vertical": "cyber"})) == "cyber"


@pytest.mark.parametrize(
    "context",
    [None, {}, {"type": "schedule"}, {"type": "stage_refresh", "ctem_vertical": ""}, {"ctem_vertical": 3}],
)
def test_a_run_without_a_vertical_keeps_the_preference(context: object) -> None:
    assert run_ctem_vertical(_run(context)) is None


def test_an_unknown_vertical_reads_as_the_default() -> None:
    assert run_ctem_vertical(_run({"ctem_vertical": " FIMI "})) == "fimi"
    assert run_ctem_vertical(_run({"ctem_vertical": "nope"})) == "cyber"


@pytest.mark.asyncio
@pytest.mark.parametrize("slug", sorted(CTEM_STAGE_AGENT_SLUGS.values()))
async def test_every_stage_analyst_reads_the_refreshed_vertical(slug: str) -> None:
    prompt = await _prompt(slug, run_ctem_vertical(_run({"type": "stage_refresh", "ctem_vertical": "cyber"})))

    assert "Active CTEM vertical: cyber (Cyber)." in prompt
    assert "Active CTEM vertical: fimi" not in prompt


@pytest.mark.asyncio
async def test_a_briefing_refresh_reads_the_refreshed_vertical() -> None:
    vertical = run_ctem_vertical(_run({"type": "briefing_refresh", "ctem_vertical": "fraud"}))
    prompt = await _prompt("exposure-briefing-analyst", vertical)

    assert "Active CTEM vertical: fraud (Fraud)." in prompt
    assert "Active CTEM vertical: fimi" not in prompt


@pytest.mark.asyncio
async def test_a_run_without_a_trigger_vertical_keeps_the_preference_line() -> None:
    prompt = await _prompt("ctem-scoping-analyst", run_ctem_vertical(_run({"type": "schedule"})))

    assert "Active CTEM vertical: fimi (FIMI / Disinformation)." in prompt


def test_the_identity_builder_keeps_the_preference_without_an_override() -> None:
    user = cast(Any, _FIMI_USER)
    parts = "".join(build_identity_context(user, role_verb="Acting on behalf of"))
    assert "Active CTEM vertical: fimi" in parts

    parts = "".join(build_identity_context(user, role_verb="Acting on behalf of", ctem_vertical="cyber"))
    assert "Active CTEM vertical: cyber" in parts
    assert "Active CTEM vertical: fimi" not in parts
