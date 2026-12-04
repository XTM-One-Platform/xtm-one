"""Decision delegations (#2878): an administrator lets a named agent answer decisions.

Unit tests of the scope rule, the refusals and the delegated answer tool; the
answer itself is the router's (``decision_router.answer_decision``), stubbed here.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from app.models.decision_delegation import DecisionDelegation
from app.services import decision_delegation as delegation
from app.services.builtin_tools import decision_delegate
from app.services.decision_router import SURFACES
from app.tools.base import ToolCall


def _row(scope_type: str, scope_id: uuid.UUID, *, revoked: bool = False) -> DecisionDelegation:
    return DecisionDelegation(
        id=uuid.uuid4(),
        scope_type=scope_type,
        scope_id=scope_id,
        delegate_agent_id=uuid.uuid4(),
        on_behalf_of_user_id=uuid.uuid4(),
        note="",
        granted_at=datetime.now(UTC),
        revoked_at=datetime.now(UTC) if revoked else None,
    )


def test_the_delegate_surface_is_a_router_surface() -> None:
    assert delegation.DELEGATE_SURFACE in SURFACES


def test_a_fleet_delegation_covers_its_home_members_decisions() -> None:
    fleet, workspace = uuid.uuid4(), uuid.uuid4()
    scope = delegation.DecisionScope(workspace_id=None, agent_id=uuid.uuid4())
    assert delegation.covers(_row("fleet", fleet), scope, [(fleet, workspace)])
    assert not delegation.covers(_row("fleet", uuid.uuid4()), scope, [(fleet, workspace)])


def test_a_workspace_delegation_covers_its_items_and_its_fleets_members() -> None:
    workspace = uuid.uuid4()
    item_scope = delegation.DecisionScope(workspace_id=workspace, agent_id=None)
    assert delegation.covers(_row("workspace", workspace), item_scope, [])
    run_scope = delegation.DecisionScope(workspace_id=None, agent_id=uuid.uuid4())
    assert delegation.covers(_row("workspace", workspace), run_scope, [(uuid.uuid4(), workspace)])
    assert not delegation.covers(_row("workspace", uuid.uuid4()), item_scope, [])


def test_a_revoked_delegation_covers_nothing() -> None:
    workspace = uuid.uuid4()
    scope = delegation.DecisionScope(workspace_id=workspace, agent_id=None)
    assert not delegation.covers(_row("workspace", workspace, revoked=True), scope, [])


@pytest.mark.asyncio
async def test_only_an_administrator_grants_or_revokes() -> None:
    person = SimpleNamespace(id=uuid.uuid4(), is_admin=False)
    with pytest.raises(delegation.DelegationError, match="administrator"):
        await delegation.grant(
            None,  # type: ignore[arg-type]
            person,
            scope_type="fleet",
            scope_id=uuid.uuid4(),
            delegate_agent_id=uuid.uuid4(),
        )
    with pytest.raises(delegation.DelegationError, match="administrator"):
        await delegation.revoke(None, person, uuid.uuid4())  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_a_grant_names_a_known_scope_type() -> None:
    admin = SimpleNamespace(id=uuid.uuid4(), is_admin=True)
    with pytest.raises(delegation.DelegationError, match="scope_type"):
        await delegation.grant(
            None,  # type: ignore[arg-type]
            admin,
            scope_type="company",
            scope_id=uuid.uuid4(),
            delegate_agent_id=uuid.uuid4(),
        )


@pytest.mark.asyncio
async def test_no_covering_delegation_answers_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none(*_a: Any, **_k: Any) -> None:
        return None

    answered: list[Any] = []

    async def _answer(*a: Any, **k: Any) -> dict[str, Any]:
        answered.append((a, k))
        return {}

    monkeypatch.setattr(delegation, "covering_delegation", _none)
    monkeypatch.setattr("app.services.decision_router.answer_decision", _answer)
    with pytest.raises(delegation.DelegationError, match="no active decision delegation"):
        await delegation.answer_as_delegate(
            None,  # type: ignore[arg-type]
            agent_id=uuid.uuid4(),
            raw_id=f"work_item:{uuid.uuid4()}",
            option="A",
        )
    assert answered == []


@pytest.mark.asyncio
async def test_an_answer_needs_an_option() -> None:
    with pytest.raises(delegation.DelegationError, match="option"):
        await delegation.answer_as_delegate(
            None,  # type: ignore[arg-type]
            agent_id=uuid.uuid4(),
            raw_id=f"work_item:{uuid.uuid4()}",
            option=" ",
        )


class _Db:
    """The few session calls answer_as_delegate makes, over a dict of rows."""

    def __init__(self, rows: dict[Any, Any]) -> None:
        self.rows = rows
        self.committed = False

    async def get(self, _model: Any, key: Any) -> Any:
        return self.rows.get(key)

    async def commit(self) -> None:
        self.committed = True


@pytest.mark.asyncio
async def test_the_answer_goes_through_the_router_as_the_administrator_and_is_stamped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = _row("fleet", uuid.uuid4())
    admin = SimpleNamespace(
        id=row.on_behalf_of_user_id, is_admin=True, is_active=True, full_name="Ada Admin", email="a@x"
    )
    agent = SimpleNamespace(id=row.delegate_agent_id, name="CTEM Orchestrator")
    db = _Db({row.on_behalf_of_user_id: admin, row.delegate_agent_id: agent})
    calls: list[dict[str, Any]] = []
    audits: list[dict[str, Any]] = []

    async def _covering(*_a: Any, **_k: Any) -> DecisionDelegation:
        return row

    async def _answer(_db: Any, raw_id: str, user: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append({"raw_id": raw_id, "user": user, **kwargs})
        return {"decision_id": raw_id, "status": "answered"}

    async def _audit(_db: Any, **kwargs: Any) -> None:
        audits.append(kwargs)

    monkeypatch.setattr(delegation, "covering_delegation", _covering)
    monkeypatch.setattr("app.services.decision_router.answer_decision", _answer)
    monkeypatch.setattr("app.services.audit.log_system_audit", _audit)
    raw = f"work_item:{uuid.uuid4()}"
    result = await delegation.answer_as_delegate(db, agent_id=agent.id, raw_id=raw, option="A")  # type: ignore[arg-type]
    assert calls[0]["user"] is admin
    assert calls[0]["option"] == "A"
    assert calls[0]["surface"] == "delegate"
    # #2891: the item trail names the agent as the actor, on behalf of the administrator.
    assert calls[0]["acting_as"] == "agent CTEM Orchestrator"
    assert "answered by agent CTEM Orchestrator on behalf of Ada Admin" in calls[0]["text"]
    assert result["answered_by"] == "answered by agent CTEM Orchestrator on behalf of Ada Admin"
    assert audits[0]["action"] == delegation.ANSWER_ACTION
    assert audits[0]["anchor_user_id"] == admin.id
    assert db.committed


@pytest.mark.asyncio
async def test_a_tool_approval_keeps_the_stamp_off_its_rejection_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    row = _row("fleet", uuid.uuid4())
    admin = SimpleNamespace(id=row.on_behalf_of_user_id, is_admin=True, is_active=True, full_name="A", email="a@x")
    db = _Db({row.on_behalf_of_user_id: admin})
    calls: list[dict[str, Any]] = []

    async def _covering(*_a: Any, **_k: Any) -> DecisionDelegation:
        return row

    async def _answer(_db: Any, raw_id: str, user: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return {}

    async def _audit(_db: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(delegation, "covering_delegation", _covering)
    monkeypatch.setattr("app.services.decision_router.answer_decision", _answer)
    monkeypatch.setattr("app.services.audit.log_system_audit", _audit)
    await delegation.answer_as_delegate(db, agent_id=uuid.uuid4(), raw_id=f"run:{uuid.uuid4()}", option="approve")  # type: ignore[arg-type]
    assert calls[0]["text"] is None


@pytest.mark.asyncio
async def test_a_former_administrator_answers_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    row = _row("fleet", uuid.uuid4())
    db = _Db({row.on_behalf_of_user_id: SimpleNamespace(id=row.on_behalf_of_user_id, is_admin=False, is_active=True)})

    async def _covering(*_a: Any, **_k: Any) -> DecisionDelegation:
        return row

    monkeypatch.setattr(delegation, "covering_delegation", _covering)
    with pytest.raises(delegation.DelegationError, match="no longer an active administrator"):
        await delegation.answer_as_delegate(db, agent_id=uuid.uuid4(), raw_id=f"run:{uuid.uuid4()}", option="A")  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_the_tool_reports_a_refusal_and_answers_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _refuse(*_a: Any, **_k: Any) -> dict[str, Any]:
        raise delegation.DelegationError("no active decision delegation lets this agent answer this decision")

    class _Session:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *_a: Any) -> None:
            return None

    monkeypatch.setattr(delegation, "answer_as_delegate", _refuse)
    monkeypatch.setattr("app.core.database.async_session", _Session)
    definitions, executor = decision_delegate.build_decision_delegate_tools(str(uuid.uuid4()))
    assert [d.name for d in definitions] == [decision_delegate.DELEGATE_TOOL]
    out = await executor.execute_tool(
        ToolCall(id="1", name=decision_delegate.DELEGATE_TOOL, arguments={"decision_id": "run:x", "option": "A"})
    )
    assert "Nothing was answered" in str(out.content)


@pytest.mark.asyncio
async def test_the_tool_reports_an_engine_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _refuse(*_a: Any, **_k: Any) -> dict[str, Any]:
        raise HTTPException(status_code=409, detail="This decision is no longer waiting")

    class _Session:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *_a: Any) -> None:
            return None

    monkeypatch.setattr(delegation, "answer_as_delegate", _refuse)
    monkeypatch.setattr("app.core.database.async_session", _Session)
    _defs, executor = decision_delegate.build_decision_delegate_tools(str(uuid.uuid4()))
    out = await executor.execute_tool(
        ToolCall(id="1", name=decision_delegate.DELEGATE_TOOL, arguments={"decision_id": "run:x", "option": "A"})
    )
    assert "no longer waiting" in str(out.content)
