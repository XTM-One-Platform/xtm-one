"""Metabase tools act with the rights of the person signed in, and nobody else's."""

from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import jwt
import pytest

from app.core.present_person import bind_present_person
from app.integrations.providers import metabase
from app.llm.base import ToolCall
from app.tools.base import CallableToolExecutor

MODULE = "app.integrations.providers.metabase"
PERSON = str(uuid.uuid4())
SECRET = "0" * 64


@pytest.fixture(autouse=True)
def _nobody_signed_in():
    bind_present_person(None)
    yield
    bind_present_person(None)


def _user(*, sso_provider: str | None = "saml", is_active: bool = True):
    row = SimpleNamespace(email="ana@example.com", is_active=is_active, sso_provider=sso_provider)
    db = MagicMock()
    db.execute = AsyncMock(return_value=MagicMock(one_or_none=MagicMock(return_value=row)))

    @asynccontextmanager
    async def session():
        yield db

    return patch(f"{MODULE}.async_session", session)


def _response(payload):
    return MagicMock(content=b"x", json=MagicMock(return_value=payload))


async def _call(person_id: str = PERSON, *, allow_local_accounts: bool = False, responses=()):
    executor = CallableToolExecutor()
    metabase.build_tools(
        f"https://mb.example.com||{SECRET}",
        executor,
        person_id=person_id,
        allow_local_accounts=allow_local_accounts,
    )
    request = AsyncMock(side_effect=[(_response(payload), None) for payload in responses])
    with patch(f"{MODULE}.safe_request", request):
        result = await executor.execute_tool(ToolCall(id="1", name="list_metabase_databases", arguments={}))
    return result.content, request


DATABASES = [{"data": [{"id": 2, "name": "warehouse", "engine": "postgres"}]}]


async def test_nobody_signed_in_is_refused_without_calling_metabase():
    with _user():
        content, request = await _call()
    assert content.startswith("Error: Metabase is only available to a person signed in")
    request.assert_not_called()


async def test_a_run_in_the_owners_name_never_gets_the_owners_rights():
    bind_present_person(uuid.uuid4())  # somebody else is the one signed in
    with _user():
        content, request = await _call()
    assert content.startswith("Error:")
    request.assert_not_called()


async def test_an_account_without_sso_is_refused_unless_the_integration_allows_it():
    bind_present_person(PERSON)
    with _user(sso_provider=None):
        content, request = await _call()
        assert "signed in through SSO" in content
        request.assert_not_called()
        content, _ = await _call(allow_local_accounts=True, responses=[{"session_token": "s"}, *DATABASES])
    assert json.loads(content)[0]["name"] == "warehouse"


async def test_the_call_runs_with_a_session_signed_for_the_persons_email():
    bind_present_person(PERSON)
    with _user():
        content, request = await _call(responses=[{"session_token": "s-1"}, *DATABASES])
    assert json.loads(content) == [{"id": 2, "name": "warehouse", "engine": "postgres"}]
    exchange, call = request.await_args_list
    assert exchange.args[2] == "https://mb.example.com/auth/sso/to_session"
    claims = jwt.decode(exchange.kwargs["json"]["jwt"], SECRET, algorithms=["HS256"])
    assert claims["email"] == "ana@example.com"
    assert claims["exp"] - claims["iat"] <= 180
    assert call.kwargs["headers"] == {"X-Metabase-Session": "s-1"}


async def test_a_refused_session_is_not_replaced_by_another_credential():
    bind_present_person(PERSON)
    executor = CallableToolExecutor()
    metabase.build_tools(f"https://mb.example.com||{SECRET}", executor, person_id=PERSON)
    request = AsyncMock(return_value=(None, "401"))
    with _user(), patch(f"{MODULE}.safe_request", request):
        result = await executor.execute_tool(ToolCall(id="1", name="list_metabase_databases", arguments={}))
    assert "refused to open a session" in result.content
    assert request.await_count == 1


async def test_a_text_card_keeps_its_place_when_a_card_is_added():
    """Metabase wants every card back on a save, those with no question behind them included."""
    bind_present_person(PERSON)
    text_card = {"id": 10, "card_id": None, "card": None, "row": 3}
    executor = CallableToolExecutor()
    metabase.build_tools(f"https://mb.example.com||{SECRET}", executor, person_id=PERSON)
    payloads = [{"session_token": "s"}, {"dashcards": [text_card], "tabs": []}, {"dashcards": [text_card]}]
    request = AsyncMock(side_effect=[(_response(payload), None) for payload in payloads])
    with _user(), patch(f"{MODULE}.safe_request", request):
        await executor.execute_tool(
            ToolCall(id="1", name="add_card_to_metabase_dashboard", arguments={"dashboard_id": 1, "card_id": 5})
        )
    saved = request.await_args_list[-1].kwargs["json"]["dashcards"]
    assert [(card["id"], card["card_id"]) for card in saved] == [(10, None), (-1, 5)]
