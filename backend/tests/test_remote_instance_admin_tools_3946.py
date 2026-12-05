"""An administrator's agent of another instance reviews proposals, tests an integration and runs a CTEM pass (#3946).

Recorded data only: the session, the user and the proposal service are stubs.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.builtin_tools import ctem as ctem_tools
from app.services.builtin_tools.integration_connection_test import (
    TEST_INTEGRATION_TOOL,
    build_integration_connection_test_tool,
)
from app.services.builtin_tools.organization_proposal_review import (
    DECIDE_PROPOSAL_TOOL,
    LIST_PROPOSALS_TOOL,
    NOT_ADMIN,
    build_organization_proposal_review_tools,
)

PROPOSAL_ID = uuid.uuid4()


class _Db:
    def __init__(self, user: Any, proposal: Any = None) -> None:
        self.user = user
        self.proposal = proposal
        self.committed = False
        self.rolled_back = False

    async def get(self, model: Any, _key: Any, **_kw: Any) -> Any:
        return self.proposal if model.__name__ == "OrganizationContextProposal" else self.user

    async def commit(self) -> None:
        self.committed = True

    async def rollback(self) -> None:
        self.rolled_back = True

    async def __aenter__(self) -> _Db:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None


def _proposal(status: str = "pending") -> Any:
    return SimpleNamespace(
        id=PROPOSAL_ID,
        organization_id=uuid.uuid4(),
        kind="fields",
        status=status,
        proposals=[{"field": "exposure_policy.providers", "value": ["shodan", "censys"], "basis": "chat"}],
        based_on_version=3,
        created_at="2026-12-05T20:00:00Z",
    )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Any:
    from app.core import database
    from app.services import audit
    from app.services import organization_context_proposals as proposals

    state = SimpleNamespace(db=None, decided=[], audited=[])

    def _session(user: Any, proposal: Any = None) -> None:
        state.db = _Db(user, proposal)
        monkeypatch.setattr(database, "async_session", lambda: state.db)

    async def _decide(_db: Any, row: Any, *, admin_user_id: Any, accept: list[str]) -> Any:
        state.decided.append((row.id, admin_user_id, accept))
        if accept == ["not_in_it"]:
            raise proposals.ProposalError("Not in this proposal: not_in_it.")
        row.status = "accepted" if accept else "rejected"
        return {"status": row.status, "version": 4 if accept else None, "created": []}

    async def _list(_db: Any, *, status: str, limit: int) -> list[Any]:
        return [_proposal(status)]

    async def _audit(_db: Any, **kwargs: Any) -> None:
        state.audited.append(kwargs)

    monkeypatch.setattr(proposals, "decide", _decide)
    monkeypatch.setattr(proposals, "list_proposals", _list)
    monkeypatch.setattr(audit, "log_audit", _audit)
    state.session = _session
    return state


def _admin() -> Any:
    return SimpleNamespace(id=uuid.uuid4(), is_admin=True)


def _handler(executor: Any, name: str) -> Any:
    handler = executor.handler(name)
    assert handler is not None
    return handler


def test_the_list_is_read_only_and_the_decision_asks() -> None:
    defs, _ = build_organization_proposal_review_tools(user_id=str(uuid.uuid4()))
    by_name = {d.name: d for d in defs}
    assert by_name[LIST_PROPOSALS_TOOL].read_only
    assert not by_name[DECIDE_PROPOSAL_TOOL].read_only and by_name[DECIDE_PROPOSAL_TOOL].always_ask


async def test_an_administrator_accepts_a_proposal_and_it_is_audited(world: Any) -> None:
    admin = _admin()
    world.session(admin, _proposal())
    _, executor = build_organization_proposal_review_tools(user_id=str(admin.id))

    answer = json.loads(
        await _handler(executor, DECIDE_PROPOSAL_TOOL)(
            proposal_id=str(PROPOSAL_ID), accept=["exposure_policy.providers"]
        )
    )

    assert answer == {"proposal_id": str(PROPOSAL_ID), "status": "accepted", "version": 4, "created": []}
    assert world.decided == [(PROPOSAL_ID, admin.id, ["exposure_policy.providers"])]
    assert world.db.committed
    (entry,) = world.audited
    assert entry["user"] is admin and entry["entity_type"] == "organization_context"


async def test_a_non_administrator_is_refused_and_nothing_is_decided(world: Any) -> None:
    person = SimpleNamespace(id=uuid.uuid4(), is_admin=False)
    world.session(person, _proposal())
    _, executor = build_organization_proposal_review_tools(user_id=str(person.id))

    assert await _handler(executor, DECIDE_PROPOSAL_TOOL)(proposal_id=str(PROPOSAL_ID), accept=["x"]) == NOT_ADMIN
    assert await _handler(executor, LIST_PROPOSALS_TOOL)() == NOT_ADMIN
    assert world.decided == []


async def test_a_decided_proposal_and_an_unknown_entry_change_nothing(world: Any) -> None:
    admin = _admin()
    world.session(admin, _proposal("accepted"))
    _, executor = build_organization_proposal_review_tools(user_id=str(admin.id))
    decide = _handler(executor, DECIDE_PROPOSAL_TOOL)

    assert "already accepted" in await decide(proposal_id=str(PROPOSAL_ID), accept=["x"])
    world.session(admin, _proposal())
    refused = await decide(proposal_id=str(PROPOSAL_ID), accept=["not_in_it"])
    assert refused.startswith("Not decided: Not in this proposal") and world.db.rolled_back
    assert world.audited == []


async def test_the_list_answers_the_pending_proposals(world: Any) -> None:
    admin = _admin()
    world.session(admin)
    _, executor = build_organization_proposal_review_tools(user_id=str(admin.id))

    answer = json.loads(await _handler(executor, LIST_PROPOSALS_TOOL)())

    assert answer["count"] == 1 and answer["proposals"][0]["id"] == str(PROPOSAL_ID)


async def test_the_connection_test_runs_the_route_for_the_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api.v1 import integrations
    from app.core import database

    person = SimpleNamespace(id=uuid.uuid4(), is_admin=True)
    seen: list[tuple[str, Any]] = []

    async def _route(integration_id: str, *, user: Any, db: Any) -> dict[str, str]:
        seen.append((integration_id, user))
        return {"status": "ok", "message": "Connected"}

    monkeypatch.setattr(database, "async_session", lambda: _Db(person))
    monkeypatch.setattr(integrations, "test_integration", _route)
    defs, executor = build_integration_connection_test_tool(user_id=str(person.id))

    assert [d.name for d in defs] == [TEST_INTEGRATION_TOOL]
    answer = json.loads(await _handler(executor, TEST_INTEGRATION_TOOL)(integration_id=" abc "))
    assert answer["status"] == "ok" and seen == [("abc", person)]


def test_the_ctem_pass_tools_are_offered_in_xtm_one_mode_and_nothing_else(monkeypatch: pytest.MonkeyPatch) -> None:
    # The administrator check is ctem_admin._admin's, at the call (test_ctem_admin_tools_2830).
    from app.core.config import settings

    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False))
    offered = ctem_tools.ctem_mcp_admin_tools(str(uuid.uuid4()))
    assert offered is not None
    defs, executor = offered
    assert sorted(d.name for d in defs) == sorted(ctem_tools.CTEM_MCP_ADMIN_TOOLS)
    assert executor.handler("purge_ctem_signals") is None, "no other administrator function is reachable"


def test_no_ctem_pass_tools_in_copilot_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings

    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: True))
    assert ctem_tools.ctem_mcp_admin_tools(str(uuid.uuid4())) is None
