"""A pipeline tool ref loads the integration it pins for whoever may use it.

A prepare / finalize tool ref may pin an ``integration_id``. The pin is checked
when it is WRITTEN (``integration_credentials.pipeline_refs_refusal``: a writer
may only pin an integration they can see, ``test_pipeline_ref_writes``). At run
time every run that reached the agent loads the pin by id, as bound, whoever
it acts for: the pin is the agent's own binding. The one opt-out is the
owner's withholding (``Agent.integration_withholding``): a withheld pin builds
nothing for anyone else. Nothing ever replaces a pin with another integration,
the person's own included; a pin naming no connected integration builds
nothing either.
"""

from __future__ import annotations

import logging
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app.models.integration import Integration
from app.services import agent_chat
from app.services.integration_tools import BindingBasis
from app.tools.base import CallableToolExecutor, ToolDefinition
from tests.integration_credential_fakes import (COLLEAGUE_ID, OWNER_ID,
                                                FakeSession, make_integration)

_AGENT = SimpleNamespace(id=uuid.uuid4(), name="Pipeline agent", user_id=OWNER_ID)


def _ref(integration_id: str) -> dict:
    return {
        "source": "integration",
        "provider": "slack",
        "tool_name": "slack_post",
        "integration_id": integration_id,
    }


@pytest.fixture
def _build(monkeypatch):
    definition = ToolDefinition(
        name="slack_post", description="post", input_schema={"type": "object", "properties": {}}
    )
    build = AsyncMock(return_value=([definition], CallableToolExecutor()))
    monkeypatch.setattr("app.services.integration_tools.build_integration_tools", build)
    return build


@pytest.mark.parametrize(
    "user_id",
    [
        pytest.param(str(OWNER_ID), id="the_owner"),
        pytest.param("anonymous", id="anonymous_turn"),
    ],
)
@pytest.mark.parametrize("auth_type", ["api_key", "oauth"])
async def test_the_owner_s_own_run_loads_the_pin_by_id(_build, user_id, auth_type):
    pinned = make_integration(auth_type=auth_type)
    mine = make_integration(user_id=COLLEAGUE_ID, auth_type="api_key")

    loaded = await agent_chat._load_pipeline_tool_standalone(
        FakeSession({Integration: [pinned, mine]}), _ref(str(pinned.id)), user_id, _AGENT
    )

    assert loaded is not None
    assert _build.await_args.args[1] == {"slack": [str(pinned.id)]}
    assert "credential_user_id" not in _build.await_args.kwargs["context"]


@pytest.mark.parametrize("auth_type", ["api_key", "oauth"])
async def test_a_pin_someone_else_cannot_see_is_used_as_bound(_build, auth_type):
    """The owner's pin the turn's user cannot see is the agent's binding: used
    as bound, never swapped for the person's own."""
    pinned = make_integration(auth_type=auth_type)
    mine = make_integration(user_id=COLLEAGUE_ID, auth_type="api_key")

    loaded = await agent_chat._load_pipeline_tool_standalone(
        FakeSession({Integration: [pinned, mine]}), _ref(str(pinned.id)), str(COLLEAGUE_ID), _AGENT
    )

    assert loaded is not None
    assert _build.await_args.args[1] == {"slack": [str(pinned.id)]}


_GROUP_ID = str(uuid.uuid4())


def _shared(**grants) -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), name="Shared agent", user_id=OWNER_ID, **grants)


@pytest.mark.parametrize(
    "agent",
    [
        pytest.param(_shared(shared_user_ids=[str(COLLEAGUE_ID)]), id="shared_with_the_person"),
        pytest.param(_shared(shared_group_ids=[_GROUP_ID]), id="shared_with_their_group"),
        pytest.param(_shared(is_company_managed=True), id="published_to_everyone"),
    ],
)
@pytest.mark.parametrize("auth_type", ["api_key", "oauth"])
async def test_a_person_the_agent_is_shared_with_loads_the_pin_as_bound(_build, monkeypatch, caplog, agent, auth_type):
    """Sharing an agent lends what it binds (#2568): the exact pinned integration,
    lent or not, never the person's own and never withheld."""
    monkeypatch.setattr("app.api.v1.helpers.get_user_group_ids", AsyncMock(return_value=[_GROUP_ID]))
    pinned = make_integration(auth_type=auth_type)
    mine = make_integration(user_id=COLLEAGUE_ID, auth_type="api_key")

    with caplog.at_level(logging.INFO, logger=agent_chat.logger.name):
        loaded = await agent_chat._load_pipeline_tool_standalone(
            FakeSession({Integration: [pinned, mine]}), _ref(str(pinned.id)), str(COLLEAGUE_ID), agent
        )

    assert loaded is not None
    bindings = _build.await_args.args[1]
    assert bindings == {"slack": [str(pinned.id)]}
    assert bindings.basis is BindingBasis.SHARED_AS_BOUND
    assert "withheld" not in caplog.text


async def test_a_pin_the_owner_withholds_builds_nothing_for_anyone_else(_build, monkeypatch):
    """The owner's withholding is the one opt-out: nothing stands in for it."""
    from app.services import integration_credentials

    async def withhold(_db, _agent, bindings, origins=None, **_kw):
        dropped = sorted(bindings)
        bindings.clear()
        return dropped

    monkeypatch.setattr(integration_credentials, "drop_withheld_bindings", withhold)
    pinned = make_integration(auth_type="oauth")
    mine = make_integration(user_id=COLLEAGUE_ID, auth_type="api_key")
    agent = _shared(integration_withholding={"integration_ids": [str(pinned.id)]})

    loaded = await agent_chat._load_pipeline_tool_standalone(
        FakeSession({Integration: [pinned, mine]}), _ref(str(pinned.id)), str(COLLEAGUE_ID), agent
    )

    assert loaded is None
    _build.assert_not_awaited()


async def test_the_owner_s_pin_keeps_the_owner_run_basis_with_no_person(_build):
    pinned = make_integration(auth_type="oauth")

    await agent_chat._load_pipeline_tool_standalone(
        FakeSession({Integration: [pinned]}),
        _ref(str(pinned.id)),
        "anonymous",
        _shared(shared_user_ids=[str(COLLEAGUE_ID)]),
    )

    assert _build.await_args.args[1].basis is BindingBasis.OWNER_RUN


async def test_a_pin_naming_no_connected_integration_is_not_replaced_by_the_user_s_own(_build):
    gone = make_integration(auth_type="api_key", status="disconnected")
    mine = make_integration(user_id=COLLEAGUE_ID)

    loaded = await agent_chat._load_pipeline_tool_standalone(
        FakeSession({Integration: [gone, mine]}),
        _ref(str(gone.id)),
        str(COLLEAGUE_ID),
        _AGENT,
    )

    assert loaded is None
    _build.assert_not_awaited()


async def test_a_pin_naming_nothing_with_nothing_of_the_user_s_own_builds_nothing(_build):
    loaded = await agent_chat._load_pipeline_tool_standalone(
        FakeSession({Integration: []}), _ref(str(uuid.uuid4())), str(COLLEAGUE_ID), _AGENT
    )

    assert loaded is None
    _build.assert_not_awaited()


async def test_an_openapi_pin_is_used_as_bound_for_someone_else(_build):
    """Each OpenAPI integration is a different API: the pinned one is used, never the person's own."""
    from app.services.openapi_import.service import OPENAPI_PROVIDER

    pinned = make_integration(auth_type="api_key", provider=OPENAPI_PROVIDER)
    mine = make_integration(user_id=COLLEAGUE_ID, auth_type="api_key", provider=OPENAPI_PROVIDER)
    ref = {**_ref(str(pinned.id)), "provider": OPENAPI_PROVIDER}

    loaded = await agent_chat._load_pipeline_tool_standalone(
        FakeSession({Integration: [pinned, mine]}), ref, str(COLLEAGUE_ID), _AGENT
    )

    assert loaded is not None
    assert _build.await_args.args[1] == {OPENAPI_PROVIDER: [str(pinned.id)]}
