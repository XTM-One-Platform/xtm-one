"""A JSON answer never gets the turn's figures, charts or cards written into it (#6545).

A mailbox turn of an agent account answers in JSON. A figure the agent drew to
read a PDF page was appended to that answer, which then could not be read, and
the reply was lost.

These drive the real ``run_agent_chat``; the model loop and the tool builders
are scripted, the loop filling the sinks the real tools fill.
"""

from __future__ import annotations

import contextlib
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.services.agent_chat as agent_chat_mod
from app.llm.base import ChatResponse
from app.services.agent_accounts import triage
from app.services.chat_charts import ChatChart
from tests.test_agent_chat_evaluation import _caller_trace
from tests.test_agent_chat_smoke import _FakeRedis
from tests.test_handover_consult_chain import _ChainDB, _desk

_USER = "7d1d3c5e-3f0b-4c39-9a5e-0a4f7a6f2b11"
_CONVERSATION = "2f7f7e0a-7f1c-4a0e-8b57-8d2f3b0b9c22"
_ITEM = "5b0f8a34-9d3b-4c55-8a0e-6f0b3d1e7a33"
_DASHBOARD = "9c2e4b16-1a7d-4e88-b0c4-7e5a2f9d8b44"
_CHART = "0123456789ab"
_FIGURE_URL = "/api/v1/chat/files/fig/download"


class _DB(_ChainDB):
    no_autoflush = contextlib.nullcontext()


async def _drawing_turn(answer: str, **run_kwargs) -> tuple[str, list[str]]:
    """The text of a turn that drew a figure and a chart, scheduled an item and built a dashboard; the figures stored."""
    agent = _desk("Clerk")
    agent.output_format = "markdown"
    agent.builtin_tool_ids = ["code_interpreter", "custom_dashboards"]
    sinks: dict[str, list] = {}
    stored: list[str] = []

    def _builder(name: str):
        def _build(*_args, **kwargs):
            sinks[name] = kwargs[name]
            return [], MagicMock()

        return _build

    async def _loop(**_kwargs):
        sinks["image_sink"].append("aW1n")
        sinks["chart_sink"].append(ChatChart(id=_CHART, block={"type": "chart"}))
        sinks["item_sink"].append(_ITEM)
        sinks["dashboard_sink"].append(_DASHBOARD)
        return ChatResponse(content=answer, model="fake-model", stop_reason="end_turn")

    async def _store(img, *_args, **_kwargs):
        stored.append(img)
        return _FIGURE_URL

    with (
        patch("app.services.quota.check_agentic_quota", new=AsyncMock()),
        patch("app.services.quota.increment_agentic_usage", new=AsyncMock()),
        patch("app.core.redis.redis_client", new=AsyncMock(return_value=_FakeRedis())),
        patch(
            "app.services.langfuse_tracing.trace_llm_call", new=AsyncMock(side_effect=lambda *a, **k: _caller_trace())
        ),
        patch("app.services.langfuse_tracing.end_trace", new=MagicMock()),
        patch(
            "app.llm.router.get_llm_for_user",
            new=AsyncMock(return_value=(SimpleNamespace(provider_name="fake"), "fake-model")),
        ),
        patch("app.core.database.async_session", new=lambda: _DB([agent], [])),
        patch("app.services.prompt_guards.guard_chat_message", new=AsyncMock(return_value=None)),
        patch("app.services.prompt_guards.guard_model_output", new=AsyncMock(side_effect=lambda text, **_k: text)),
        patch("app.services.builtin_tools.build_code_interpreter_tool", new=_builder("image_sink")),
        patch("app.services.builtin_tools.build_scheduling_tools", new=_builder("item_sink")),
        patch("app.services.builtin_tools.build_custom_dashboard_tools", new=_builder("dashboard_sink")),
        patch("app.services.code_interpreter._store_chart_image", new=_store),
        patch.object(agent_chat_mod, "is_feature_enabled", new=lambda _flag: True),
        patch.object(agent_chat_mod, "security_option", new=lambda _option: False),
        patch.object(agent_chat_mod, "_add_platform_builder_tools", new=_builder("chart_sink")),
        patch.object(agent_chat_mod, "run_agent_loop", new=_loop),
    ):
        text, _transfer = await agent_chat_mod.run_agent_chat(
            _DB([agent], []),
            _USER,
            agent,
            [],
            "Read the attached contract.",
            conversation_id=_CONVERSATION,
            **run_kwargs,
        )
    return text, stored


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["reply", "no_reply", "needs_owner"])
async def test_a_triage_answer_stays_readable_and_the_figure_is_still_stored(decision):
    answer = {
        "decision": decision,
        "reply": f"Signed on page 3. [[CHART:{_CHART}]]" if decision == "reply" else "",
        "note": "Read the signature block.",
    }
    text, stored = await _drawing_turn(json.dumps(answer), session_output_schema=triage.output_schema(must_reply=False))

    assert json.loads(text)["decision"] == decision
    read = triage.read(text, must_reply=False)
    assert read is not None and read.decision == decision
    if decision == "reply":
        # Neither the picture nor the chart's marker reaches the email.
        assert read.reply.strip() == "Signed on page 3."
    assert stored == ["aW1n"]


@pytest.mark.asyncio
async def test_a_turn_without_a_schema_still_shows_everything_it_made():
    text, stored = await _drawing_turn("Signed on page 3.")

    assert text.startswith("Signed on page 3.")
    assert f"![Figure 1]({_FIGURE_URL})" in text
    assert "```xtm-chart" in text
    assert str(uuid.UUID(_ITEM)) in text and f"[[DASHBOARD:{_DASHBOARD}]]" in text
    assert stored == ["aW1n"]
