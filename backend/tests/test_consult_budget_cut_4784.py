"""A consult cut by its caller's budget keeps the question and names the bound (#4784).

A consult runs inside the caller's tool call, whose timeout is the agent-tool
ceiling or what is left of the caller's run. Before #4784 that timeout
cancelled the consulted turn, lost its work and answered "Try a simpler
query". Now the consult stops a reserve before the deadline and becomes the
durable ask a rollout cut already became, and the loop's timeout text names
the bound.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest
from app.services import consult_watchdog as cw
from app.services.consult_watchdog import (ConsultBudgetCutError,
                                           ConsultCutError, ConsultWatchdog,
                                           consult_budget_cut_reason,
                                           run_watched)
from app.tools import agent_loop as al
from app.tools.base import timing_tool_call
from app.tools.tool_events import bind_tool_event_sink, reset_tool_event_sink


class TestConsultBudgetCutReason:
    def test_none_outside_a_tool_call(self) -> None:
        assert consult_budget_cut_reason() is None

    def test_none_while_the_call_has_time(self) -> None:
        binding = bind_tool_event_sink(None, tool_name="consult_agent", iteration=1, timeout=600)
        try:
            with timing_tool_call(600):
                assert consult_budget_cut_reason() is None
        finally:
            reset_tool_event_sink(binding)

    def test_names_the_run_deadline_when_the_call_was_capped(self) -> None:
        binding = bind_tool_event_sink(None, tool_name="consult_agent", iteration=1, timeout=20)
        try:
            with timing_tool_call(20):
                reason = consult_budget_cut_reason()
        finally:
            reset_tool_event_sink(binding)
        assert reason is not None
        assert "run deadline" in reason
        assert "20s" in reason
        assert "simpler" not in reason

    def test_names_the_ceiling_when_the_call_ran_its_full_limit(self) -> None:
        start = time.monotonic()
        binding = bind_tool_event_sink(None, tool_name="consult_agent", iteration=1, timeout=al._AGENT_TOOL_TIMEOUT)
        try:
            with timing_tool_call(al._AGENT_TOOL_TIMEOUT):
                reason = consult_budget_cut_reason(clock=lambda: start + al._AGENT_TOOL_TIMEOUT - 1)
        finally:
            reset_tool_event_sink(binding)
        assert reason is not None
        assert f"ceiling of {al._AGENT_TOOL_TIMEOUT}s" in reason


class TestRunWatchedBudget:
    async def test_a_budget_cut_stops_the_turn_and_raises_a_cut_error(self) -> None:
        cancelled = asyncio.Event()
        late = {"now": False}

        async def turn() -> str:
            late["now"] = True
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled.set()
                raise
            return "never"

        def budget() -> str | None:
            return "stopped at the caller's run deadline" if late["now"] else None

        with pytest.raises(ConsultBudgetCutError) as caught:
            await asyncio.wait_for(
                run_watched(turn(), ConsultWatchdog(), child_run_id="c9", poll_seconds=0.01, budget_check=budget),
                timeout=5,
            )
        # A subclass of the rollout cut: both callers' durable branch takes it.
        assert isinstance(caught.value, ConsultCutError)
        assert caught.value.cause == "stopped at the caller's run deadline"
        assert "c9" in str(caught.value)
        assert "rollout" not in str(caught.value)
        assert cancelled.is_set()

    async def test_no_consult_starts_with_no_time_left(self) -> None:
        started = asyncio.Event()

        async def turn() -> str:
            started.set()
            return "answer"

        with pytest.raises(ConsultBudgetCutError):
            await run_watched(turn(), ConsultWatchdog(), child_run_id=None, budget_check=lambda: "no time")
        assert not started.is_set()


class TestDurableAskAfterBudgetCut:
    @pytest.fixture(autouse=True)
    def _peer_has_an_inbox(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def has_inbox(**_kwargs: object) -> bool:
            return True

        async def no_twin(**_kwargs: object) -> None:
            return None

        monkeypatch.setattr(cw, "_peer_has_inbox", has_inbox)
        monkeypatch.setattr(cw, "open_twin_ask", no_twin)

    async def test_the_question_survives_and_the_text_names_the_budget(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.services import work_item

        created: list[dict] = []

        async def fake_create(**kwargs: object) -> dict:
            created.append(dict(kwargs))
            return {"id": f"item-{len(created)}"}

        monkeypatch.setattr(work_item, "create_work_item", fake_create)
        cause = "stopped at the caller's run deadline: the run had 120s left for this call"
        text = await cw.durable_consult_after_cut(
            user_id="u-1",
            caller_agent_id="caller",
            caller_name="Caller",
            caller_is_company_managed=False,
            target_id="peer-0001",
            target_name="Peer",
            question="a long question",
            cuts=1,
            source_work_item_id="held-1",
            parent_run_id="run-1",
            cause=cause,
        )
        assert len(created) == 2
        ask, follow = created
        assert ask["owner_agent_id"] == "peer-0001"
        assert "a long question" in str(ask["description"])
        assert cause in str(ask["description"])
        assert "rollout" not in str(ask["description"])
        assert follow["blocked_on"] == ["item-1"]
        assert text is not None
        assert cause in text and "item-1" in text and "item-2" in text
        assert "not too hard" in text
        assert "simpler" not in text

    async def test_no_inbox_answer_names_the_budget(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def no_inbox(**_kwargs: object) -> bool:
            return False

        monkeypatch.setattr(cw, "_peer_has_inbox", no_inbox)
        text = await cw.durable_consult_after_cut(
            user_id="u-1",
            caller_agent_id="caller",
            caller_name="Caller",
            caller_is_company_managed=False,
            target_id="peer-0001",
            target_name="Peer",
            question="q",
            cuts=1,
            cause="stopped at the consult ceiling of 900s",
        )
        assert text is not None
        assert "ceiling of 900s" in text
        assert "spawn_background_task" in text
        assert "rollout" not in text


class TestLoopTimeoutText:
    def test_a_capped_agent_call_names_the_run_deadline_not_the_query(self) -> None:
        text = al._tool_timeout_text("consult_agent", 120, al._AGENT_TOOL_TIMEOUT)
        assert "timed out after 120s" in text
        assert "run's deadline" in text
        assert f"{al._AGENT_TOOL_TIMEOUT}s" in text
        assert "spawn_background_task" in text
        assert "simpler query" not in text

    def test_a_full_limit_names_the_limit(self) -> None:
        text = al._tool_timeout_text("web_fetch", 300, 300)
        assert "timed out after 300s, its own limit" in text
        assert "run's deadline" not in text
        assert "simpler query" not in text

    def test_both_loop_paths_use_the_shared_text(self) -> None:
        src = Path(al.__file__).read_text(encoding="utf-8")
        assert "Try a simpler query" not in src
        # The sequential and the parallel branch.
        assert src.count("content = _tool_timeout_text(") == 2


def test_both_consult_handlers_pass_the_budget_check_and_the_cause() -> None:
    root = Path(__file__).resolve().parents[1] / "app" / "services"
    for name in ("agent_chat.py", "assignment_engine.py"):
        src = (root / name).read_text(encoding="utf-8")
        assert "budget_check=consult_budget_cut_reason" in src, name
        assert "e.cause if isinstance(e, ConsultBudgetCutError) else None" in src, name
