"""A "Re-test due" run that stops at the validation gate leaves its item blocked on it (#4920).

The run files the ``ctem:validation:<case_id>`` decision (or finds it open) and ends. Released
back to ``open``, its re-test item was dispatched again a minute later, run after run, while the
gate still waited. The seeded prompts now tell the run to block the item on the decision, and the
inbox settlement blocks it there when the run did not: one dispatch per gate wait.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

import app.services.work_item as wi_service
from app.agents import builtin_agents as ba
from app.services.company_managed_writes import agent_writer

AGENT = agent_writer(is_company_managed=False)
CASE = str(uuid.uuid4())


def _retest_prompts() -> dict[str, str]:
    out: dict[str, str] = {}
    for assignment in ba.BUILTIN_ASSIGNMENTS:
        prefix = (assignment.get("trigger_config") or {}).get("correlation_prefix")
        if assignment.get("name") == "Re-test due" and prefix in ("ctem:f1:retest:", "ctem:f2:retest:"):
            out[prefix] = assignment["prompt"]
    return out


def test_both_retest_prompts_block_the_item_on_the_gate() -> None:
    prompts = _retest_prompts()
    assert set(prompts) == {"ctem:f1:retest:", "ctem:f2:retest:"}
    for prompt in prompts.values():
        assert ba.CTEM_RETEST_GATE_BLOCK_RULE in prompt
    rule = ba.CTEM_RETEST_GATE_BLOCK_RULE
    # First run and re-entry alike: block on the decision; an open one is reused, never filed twice.
    assert "already open, file nothing" in rule
    assert "update_work_item (status blocked" in rule and "blocked_on its id" in rule


def _item(**overrides: Any) -> Any:
    now = datetime.now(UTC)
    base = dict(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        is_company_managed=False,
        workspace_id=None,
        owner_agent_id=uuid.uuid4(),
        created_by_agent_id=None,
        title="Re-test due",
        description="brief",
        payload={},
        attachment_file_ids=None,
        status="in_progress",
        priority="high",
        correlation_key=f"ctem:f2:retest:{CASE}",
        due_at=None,
        not_before=None,
        claimed_by_agent_id=uuid.uuid4(),
        claimed_by_run_id=uuid.uuid4(),
        claim_notes=None,
        claimed_at=now - timedelta(minutes=5),
        source="agent",
        result=None,
        action_mode=None,
        blocked_on=None,
        blocked_on_refs=None,
        blocked_reason=None,
        last_activity_at=now,
        created_at=now,
        updated_at=now,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


class _Result:
    def __init__(self, one: Any) -> None:
        self._one = one

    def scalar_one_or_none(self) -> Any:
        return self._one


class _Session:
    def __init__(self, item: Any) -> None:
        self._item = item
        self.committed = False

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    async def execute(self, _statement: Any, *_a: Any, **_k: Any) -> _Result:
        return _Result(self._item)

    async def commit(self) -> None:
        self.committed = True


@pytest.fixture
def settle(monkeypatch: pytest.MonkeyPatch) -> Any:
    async def _tiers(db: Any, user_id: Any) -> tuple[list[Any], list[Any]]:
        return [], []

    async def _gate(db: Any, writer: Any, item: Any, action: Any) -> object:
        return object()

    async def _publish(events: Any) -> None:
        return None

    async def _no_live_ci(bindings: Any, user_id: Any) -> dict[Any, Any]:
        return {}

    monkeypatch.setattr(wi_service, "_workspace_tiers", _tiers)
    monkeypatch.setattr(wi_service, "_gate_write", _gate)
    monkeypatch.setattr(wi_service, "_publish", _publish)
    monkeypatch.setattr(wi_service, "update_events", lambda item, **kw: [("status", item.status)])
    monkeypatch.setattr("app.services.work_item_pull_requests.read_live_ci", _no_live_ci)

    async def _run(item: Any, gate: str | None, **kwargs: Any) -> str | None:
        asked: list[str] = []

        async def _open_gate(db: Any, held: Any) -> str | None:
            asked.append(str(held.correlation_key))
            return gate

        monkeypatch.setattr(wi_service, "_open_validation_gate", _open_gate)
        session = _Session(item)
        monkeypatch.setattr("app.core.database.async_session", lambda: session)
        out = await wi_service.settle_inbox_work_item(
            str(item.id), user_id=str(item.user_id), result="Run summary.", writer=AGENT, **kwargs
        )
        _run.asked = asked  # type: ignore[attr-defined]
        return out

    return _run


@pytest.mark.asyncio
async def test_a_retest_run_ended_at_the_gate_is_blocked_on_the_decision_not_released(settle: Any) -> None:
    gate = str(uuid.uuid4())
    item = _item()
    out = await settle(item, gate, may_complete=False, release_reason="it did not call complete_work_item")
    assert out == "blocked"
    assert item.status == "blocked"
    assert item.blocked_on == [gate]
    assert gate in item.blocked_reason
    # Not a release: no dispatch attempt counted, the claim freed, nothing to re-dispatch now.
    assert "_dispatch_attempts" not in (item.payload or {})
    assert item.claimed_by_run_id is None and item.not_before is None
    assert "validation gate" in item.claim_notes[-1]["text"]


@pytest.mark.asyncio
async def test_a_reentry_run_keeps_the_item_blocked_on_the_same_decision_once(settle: Any) -> None:
    gate = str(uuid.uuid4())
    item = _item(blocked_on=[gate])
    out = await settle(item, gate, may_complete=False)
    assert out == "blocked"
    assert item.blocked_on == [gate]


@pytest.mark.asyncio
async def test_a_retest_with_no_open_gate_is_released_as_before(settle: Any) -> None:
    item = _item()
    out = await settle(item, None, may_complete=False, release_reason="it did not call complete_work_item")
    assert out == "released"
    assert item.status == "open"
    assert item.payload["_dispatch_attempts"] == 1


@pytest.mark.asyncio
async def test_a_run_that_blocked_the_item_itself_is_kept_and_no_gate_is_read(settle: Any) -> None:
    gate = str(uuid.uuid4())
    item = _item(status="blocked", blocked_on=[gate])
    out = await settle(item, gate, may_complete=False)
    assert out == "blocked"
    assert settle.asked == []


@pytest.mark.asyncio
async def test_a_completed_retest_reads_no_gate(settle: Any) -> None:
    item = _item()
    out = await settle(item, str(uuid.uuid4()), may_complete=True)
    assert out == "completed"
    assert item.status == "done"
    assert settle.asked == []


class _GateDb:
    def __init__(self, gate_id: Any = None, fail: bool = False) -> None:
        self.gate_id = gate_id
        self.fail = fail
        self.statements: list[Any] = []

    async def execute(self, statement: Any) -> _Result:
        self.statements.append(statement)
        if self.fail:
            raise RuntimeError("boom")
        return _Result(self.gate_id)


@pytest.mark.asyncio
async def test_the_gate_is_read_by_the_case_of_a_retest_key_only() -> None:
    gate = uuid.uuid4()
    db = _GateDb(gate)
    assert await wi_service._open_validation_gate(db, _item(correlation_key=f"ctem:f1:retest:{CASE}")) == str(gate)
    compiled = str(db.statements[0].compile(compile_kwargs={"literal_binds": True}))
    assert f"ctem:validation:{CASE}" in compiled
    # Any other key reads nothing.
    other = _GateDb(gate)
    assert await wi_service._open_validation_gate(other, _item(correlation_key="dev:thing")) is None
    assert await wi_service._open_validation_gate(other, _item(correlation_key="ctem:f2:retest:not-a-case")) is None
    assert other.statements == []


@pytest.mark.asyncio
async def test_an_unreadable_gate_is_no_gate() -> None:
    assert await wi_service._open_validation_gate(_GateDb(fail=True), _item()) is None
    assert await wi_service._open_validation_gate(_GateDb(None), _item()) is None
