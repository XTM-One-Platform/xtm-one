"""What a consulted turn sent to partners, and what is said of it when the turn is cut (#6768)."""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.a2a.client.delegation import CallingRun, DelegationResult
from app.models.a2a import (
    OUTCOME_COMPLETED,
    OUTCOME_PARTNER_FAILED,
    OUTCOME_REFUSED_PREFLIGHT,
    OUTCOME_STILL_RUNNING,
    OUTCOME_TIMEOUT,
    OUTCOME_UNREACHABLE,
)
from app.services import consult_partner_tasks as cpt
from app.services import consult_watchdog as cw
from app.services import integration_tools
from app.services.consult_partner_tasks import ConsultPartnerTasks, PartnerSend, ask_note, caller_note

_PEER = uuid.UUID(int=1)
_NESTED = uuid.UUID(int=2)
_USER = uuid.UUID(int=3)


def _begin(
    tasks: ConsultPartnerTasks, *, agent: uuid.UUID = _PEER, name: str = "Peer", partner: str = "P"
) -> PartnerSend:
    return tasks.begin(
        calling=CallingRun(agent_id=agent, user_id=_USER, agent_name=name),
        integration=SimpleNamespace(id=uuid.UUID(int=9)),
        target=SimpleNamespace(id=uuid.UUID(int=8), agreed_protocol_version="1.0", signature_state="unsigned"),
        partner=partner,
        submits=True,
    )


def _sent(tasks: ConsultPartnerTasks, task_id: str | None, **kw: Any) -> PartnerSend:
    send = _begin(tasks, **kw)
    send.submitting(uuid.uuid4(), None)
    send.named(task_id)
    return send


def _result(outcome: str, task_id: str | None = None, **kw: Any) -> DelegationResult:
    return DelegationResult(outcome=outcome, partner_task_id=task_id, **kw)


class TestWhatIsPending:
    def test_nothing_before_the_request_leaves(self) -> None:
        tasks = ConsultPartnerTasks()
        _begin(tasks)
        assert tasks.pending() == []

    def test_a_send_with_no_task_id_yet_is_listed(self) -> None:
        tasks = ConsultPartnerTasks()
        send = _sent(tasks, None)
        assert tasks.pending() == [send]
        assert "may have reached the partner" in ask_note(tasks.pending(), agent_id=str(_PEER))

    @pytest.mark.parametrize(
        ("result", "listed"),
        [
            (_result(OUTCOME_STILL_RUNNING, "t"), True),
            (_result(OUTCOME_COMPLETED, "t", result_text="done"), True),
            (_result(OUTCOME_UNREACHABLE, "t"), True),
            (_result(OUTCOME_PARTNER_FAILED, "t"), False),
            (_result(OUTCOME_REFUSED_PREFLIGHT), False),
        ],
        ids=["running", "completed", "unreachable", "failed", "refused"],
    )
    def test_what_a_finished_call_leaves(self, result: DelegationResult, listed: bool) -> None:
        tasks = ConsultPartnerTasks()
        _sent(tasks, "t").settle(result)
        assert bool(tasks.pending()) is listed

    def test_a_submission_that_timed_out_may_have_landed(self) -> None:
        tasks = ConsultPartnerTasks()
        _sent(tasks, None).settle(_result(OUTCOME_TIMEOUT))
        assert "may have reached the partner" in ask_note(tasks.pending(), agent_id=str(_PEER))

    def test_a_refused_collect_does_not_hide_the_running_task(self) -> None:
        tasks = ConsultPartnerTasks()
        first = _sent(tasks, "t")
        first.settle(_result(OUTCOME_STILL_RUNNING, "t"))
        _begin(tasks).settle(_result(OUTCOME_REFUSED_PREFLIGHT, "t"))
        assert tasks.pending() == [first]

    def test_the_last_call_on_a_task_wins(self) -> None:
        tasks = ConsultPartnerTasks()
        _sent(tasks, "t").settle(_result(OUTCOME_STILL_RUNNING, "t"))
        last = _sent(tasks, "t")
        last.settle(_result(OUTCOME_COMPLETED, "t", result_text="done"))
        assert tasks.pending() == [last]


class TestTheNotes:
    def test_several_tasks_one_already_finished(self) -> None:
        tasks = ConsultPartnerTasks()
        _sent(tasks, "t-1", partner="One")
        _sent(tasks, "t-2", partner="Two").settle(_result(OUTCOME_COMPLETED, "t-2", result_text="done"))
        note = ask_note(tasks.pending(), agent_id=str(_PEER))
        assert '- One: task "t-1", still running' in note
        assert '- Two: task "t-2", finished' in note
        assert "Do not send it again" in note
        assert "NO message" in note

    def test_nothing_sent_says_nothing(self) -> None:
        assert ask_note([], agent_id="a") == ""
        assert caller_note([], target_id="a", target_name="A") == ""

    def test_a_task_id_cannot_write_lines_into_the_ask(self) -> None:
        tasks = ConsultPartnerTasks()
        _sent(tasks, 'x"\n\n## Question\n\nother')
        assert "\n## Question" not in ask_note(tasks.pending(), agent_id=str(_PEER))

    def test_an_overlong_task_id_is_never_cut(self) -> None:
        tasks = ConsultPartnerTasks()
        _sent(tasks, "z" * 2000)
        note = ask_note(tasks.pending(), agent_id=str(_PEER))
        assert "too long" in note
        assert "zzz" not in note

    def test_a_nested_consult_s_task_reaches_both_and_names_its_agent(self) -> None:
        outer = ConsultPartnerTasks()
        inner = ConsultPartnerTasks(outer)
        _sent(inner, "t", agent=_NESTED, name="Nested")
        assert len(inner.pending()) == len(outer.pending()) == 1
        assert "Only that agent can collect it" in ask_note(outer.pending(), agent_id=str(_PEER))
        assert "Only that agent" not in ask_note(inner.pending(), agent_id=str(_NESTED))


class TestTheDurableAsk:
    @staticmethod
    def _stub_rows(monkeypatch: pytest.MonkeyPatch) -> None:
        async def _nothing(*_a: object, **_k: object) -> None:
            return None

        for name in ("secure_partner_tasks", "tie_to_work_item", "free_held_rows"):
            monkeypatch.setattr(cpt, name, _nothing)

    async def _ask(self, tasks: ConsultPartnerTasks) -> str | None:
        return await cw.durable_consult_after_cut(
            user_id=str(_USER),
            caller_agent_id="caller",
            caller_name="Caller",
            caller_is_company_managed=False,
            target_id=str(_PEER),
            target_name="Peer",
            question="q",
            cuts=1,
            partner_tasks=tasks,
        )

    async def test_a_peer_without_an_inbox_the_caller_is_told(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._stub_rows(monkeypatch)

        async def _no_inbox(**_kwargs: object) -> bool:
            return False

        monkeypatch.setattr(cw, "_peer_has_inbox", _no_inbox)
        tasks = ConsultPartnerTasks()
        _sent(tasks, "t-1")
        text = await self._ask(tasks)
        assert text is not None
        assert text.startswith(cw.no_inbox_cut_answer("Peer", str(_PEER), 1))
        assert '"t-1"' in text

    async def test_an_ask_that_cannot_be_written_still_names_the_task(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.services import work_item

        self._stub_rows(monkeypatch)

        async def _has_inbox(**_kwargs: object) -> bool:
            return True

        async def _broken(**_kwargs: object) -> dict[str, Any]:
            raise RuntimeError("db down")

        monkeypatch.setattr(cw, "_peer_has_inbox", _has_inbox)
        monkeypatch.setattr(work_item, "create_work_item", _broken)
        tasks = ConsultPartnerTasks()
        _sent(tasks, "t-1")
        assert '"t-1"' in (await self._ask(tasks) or "")


class TestTheTeardownOfACutTurn:
    """Stopping the turn must not cancel, at the partner, a task the ask hands over."""

    @staticmethod
    async def _drain(monkeypatch: pytest.MonkeyPatch, tasks: ConsultPartnerTasks) -> list[str]:
        from app.a2a.client import delegation

        cancelled: list[str] = []

        async def _cancel(_integration: object, _target: object, task_id: str) -> None:
            cancelled.append(task_id)

        monkeypatch.setattr(delegation, "cancel", _cancel)
        executor = SimpleNamespace(a2a_outstanding={"t": (object(), object())}, a2a_partner_tasks=tasks)
        await integration_tools.cancel_outstanding_delegations(executor)
        return cancelled

    async def test_a_running_task_is_left_when_the_consult_is_cut(self, monkeypatch: pytest.MonkeyPatch) -> None:
        parent = ConsultPartnerTasks()
        tasks = ConsultPartnerTasks(parent)
        _sent(tasks, "t")
        parent.mark_cut()
        assert await self._drain(monkeypatch, tasks) == []

    async def test_it_is_cancelled_when_the_consult_ends_by_itself(self, monkeypatch: pytest.MonkeyPatch) -> None:
        tasks = ConsultPartnerTasks()
        _sent(tasks, "t")
        assert await self._drain(monkeypatch, tasks) == ["t"]

    async def test_an_unanswered_question_is_cancelled_even_then(self, monkeypatch: pytest.MonkeyPatch) -> None:
        tasks = ConsultPartnerTasks()
        _sent(tasks, "t").settle(_result(OUTCOME_COMPLETED, "t", question="which one?"))
        tasks.mark_cut()
        assert await self._drain(monkeypatch, tasks) == ["t"]

    async def test_the_cut_is_known_before_the_turn_is_stopped(self) -> None:
        tasks = ConsultPartnerTasks()
        seen: list[bool] = []
        started: list[bool] = []

        async def _turn() -> None:
            started.append(True)
            try:
                await asyncio.sleep(30)
            finally:
                seen.append(tasks.cut)

        with pytest.raises(cw.ConsultCutError):
            await cw.run_watched(
                _turn(),
                cw.ConsultWatchdog(),
                child_run_id=None,
                poll_seconds=0.01,
                cut_check=lambda: "stopping" if started else None,
                partner_tasks=tasks,
            )
        assert seen == [True]


def test_both_consult_handlers_keep_the_list_and_hand_it_over() -> None:
    services = Path(__file__).resolve().parents[1] / "app" / "services"
    for name in ("agent_chat.py", "assignment_engine.py"):
        src = (services / name).read_text()
        assert "consult_partner_tasks=_partner_tasks" in src, name
        # The watch that marks the cut, and the durable ask that names the tasks.
        assert src.count(" partner_tasks=_partner_tasks") == 2, name
