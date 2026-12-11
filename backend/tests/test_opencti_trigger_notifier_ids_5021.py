"""#5021: the OpenCTI trigger tools take real notifier ids.

``manage_opencti_notifier list`` reads ``notificationNotifiers`` (stored plus the static
built-ins), and ``manage_opencti_trigger`` refuses a notifier id that is not usable (a
notifier CONNECTOR id included) before anything is written, and never reports an
update whose stored notifiers differ from the request.
"""

import contextlib
from collections.abc import AsyncIterator
from typing import Any

import pytest

import app.integrations.providers.opencti.notifications as notifications_mod
from app.integrations.providers.opencti import build_tools
from app.tools.base import CallableToolExecutor, ToolCall, ToolResult

TOKEN = "https://demo.opencti.io||test-token"
UI_NOTIFIER = "f4ee7b33-006a-4b0d-b57d-411ad288653d"
MAILER = "44fcf1f4-8e31-4b31-8dbc-cd6993e1b822"
UI_CONNECTOR = "f39b8ab2c-8f5c-4167-a249-229f34d9442b"
UI_CONNECTOR_GUESS = "f39b8ab2-8f5c-4167-a249-229f34d9442b"

USABLE = [
    {"id": MAILER, "name": "Default mailer", "notifier_connector_id": "6f5e30a8-56d5-4ff1-8b8d-f90243f771dc"},
    {"id": "n-hook", "name": "SOC webhook", "notifier_connector_id": "08f9f00f-4e52-4466-ae27-be9fa9813a88"},
    {"id": UI_NOTIFIER, "name": "User interface", "notifier_connector_id": UI_CONNECTOR},
]


class _FakeOpenCTI:
    """A trigger store behind a mocked GraphQL client."""

    def __init__(self) -> None:
        self.queries: list[str] = []
        self.writes: list[dict[str, Any]] = []
        self.notifiers: dict[str, list[str]] = {"t1": ["n-hook"]}
        self.patch_drops = False

    def _named(self, ids: list[str]) -> list[dict[str, str]]:
        by_id = {n["id"]: n for n in USABLE}
        return [{"id": i, "name": by_id[i]["name"]} for i in ids if i in by_id]

    async def gql(
        self, _c: Any, _b: Any, _h: Any, query: str, variables: dict[str, Any] | None = None, **_kw: Any
    ) -> tuple[dict[str, Any], str | None]:
        self.queries.append(query)
        variables = variables or {}
        if "notificationNotifiers" in query:
            return {"notificationNotifiers": USABLE}, None
        if "triggerKnowledgeLiveAdd" in query:
            self.writes.append(variables)
            self.notifiers["t2"] = list(variables["input"]["notifiers"])
            return {"triggerKnowledgeLiveAdd": {"id": "t2", "name": variables["input"]["name"]}}, None
        if "triggerKnowledgeFieldPatch" in query:
            self.writes.append(variables)
            for edit in variables["input"]:
                if edit["key"] == "notifiers" and not self.patch_drops:
                    self.notifiers[variables["id"]] = list(edit["value"])
                elif edit["key"] == "notifiers":
                    self.notifiers[variables["id"]] = []
            stored = self.notifiers[variables["id"]]
            return {
                "triggerKnowledgeFieldPatch": {"id": variables["id"], "name": "x", "notifiers": self._named(stored)}
            }, None
        if "triggerKnowledge(" in query:
            tid = variables["id"]
            return {
                "triggerKnowledge": {
                    "id": tid,
                    "name": "x",
                    "trigger_type": "live",
                    "event_types": ["create"],
                    "notifiers": self._named(self.notifiers.get(tid, [])),
                    "recipients": [],
                }
            }, None
        return {}, None


def _build(monkeypatch: pytest.MonkeyPatch) -> tuple[CallableToolExecutor, _FakeOpenCTI]:
    fake = _FakeOpenCTI()

    @contextlib.asynccontextmanager
    async def _client(*_args: Any, **_kwargs: Any) -> AsyncIterator[None]:
        yield None

    monkeypatch.setattr(notifications_mod, "_client", _client)
    monkeypatch.setattr(notifications_mod, "_graphql", fake.gql)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor, live_writes=True)
    return executor, fake


async def _run(executor: CallableToolExecutor, tool: str, arguments: dict[str, Any]) -> ToolResult:
    return await executor.execute_tool(ToolCall(id="call-1", name=tool, arguments=arguments))


async def test_notifier_list_shows_the_built_in_user_interface_notifier(monkeypatch: pytest.MonkeyPatch) -> None:
    executor, fake = _build(monkeypatch)
    result = await _run(executor, "manage_opencti_notifier", {"action": "list"})
    assert f"User interface [built-in] [User interface] (id: {UI_NOTIFIER})" in result.content, result.content
    assert f"(id: {MAILER})" in result.content
    assert "SOC webhook" in result.content
    assert any("notificationNotifiers" in q for q in fake.queries)


async def test_notifier_list_search_filters_by_name(monkeypatch: pytest.MonkeyPatch) -> None:
    executor, _fake = _build(monkeypatch)
    result = await _run(executor, "manage_opencti_notifier", {"action": "list", "search": "mailer"})
    assert "Default mailer" in result.content, result.content
    assert "SOC webhook" not in result.content


async def test_create_live_with_the_user_interface_notifier_is_read_back(monkeypatch: pytest.MonkeyPatch) -> None:
    executor, _fake = _build(monkeypatch)
    created = await _run(
        executor, "manage_opencti_trigger", {"action": "create_live", "name": "alerts", "notifier_ids": [UI_NOTIFIER]}
    )
    assert "Created live knowledge trigger" in created.content, created.content
    got = await _run(executor, "manage_opencti_trigger", {"action": "get", "trigger_id": "t2"})
    assert "notifiers: User interface" in got.content, got.content


@pytest.mark.parametrize("bad_id", [UI_CONNECTOR, UI_CONNECTOR_GUESS])
async def test_update_with_a_connector_id_is_refused_and_keeps_the_notifiers(
    monkeypatch: pytest.MonkeyPatch, bad_id: str
) -> None:
    executor, fake = _build(monkeypatch)
    result = await _run(
        executor, "manage_opencti_trigger", {"action": "update", "trigger_id": "t1", "notifier_ids": [bad_id]}
    )
    assert "Unknown notifier id(s)" in result.content, result.content
    assert "Nothing was written" in result.content
    assert "notifier CONNECTOR id" in result.content
    assert f"use: User interface (id: {UI_NOTIFIER})" in result.content
    assert "Usable notifiers:" in result.content and "Default mailer" in result.content
    assert fake.writes == []
    assert fake.notifiers["t1"] == ["n-hook"]


async def test_create_live_with_a_connector_id_is_refused_before_opencti(monkeypatch: pytest.MonkeyPatch) -> None:
    executor, fake = _build(monkeypatch)
    result = await _run(
        executor, "manage_opencti_trigger", {"action": "create_live", "name": "alerts", "notifier_ids": [UI_CONNECTOR]}
    )
    assert "Unknown notifier id(s)" in result.content, result.content
    assert "BAD_USER_INPUT" not in result.content
    assert fake.writes == []


async def test_create_digest_with_an_unknown_id_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    executor, fake = _build(monkeypatch)
    result = await _run(
        executor,
        "manage_opencti_trigger",
        {"action": "create_digest", "name": "daily", "trigger_ids": ["t1"], "notifier_ids": ["nope"]},
    )
    assert "Unknown notifier id(s): nope" in result.content, result.content
    assert fake.writes == []


async def test_update_reports_a_stored_mismatch_instead_of_success(monkeypatch: pytest.MonkeyPatch) -> None:
    executor, fake = _build(monkeypatch)
    fake.patch_drops = True
    result = await _run(
        executor, "manage_opencti_trigger", {"action": "update", "trigger_id": "t1", "notifier_ids": [UI_NOTIFIER]}
    )
    assert "Updated knowledge trigger" not in result.content, result.content
    assert "do not match the request" in result.content


async def test_update_with_a_usable_notifier_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    executor, fake = _build(monkeypatch)
    result = await _run(
        executor, "manage_opencti_trigger", {"action": "update", "trigger_id": "t1", "notifier_ids": [UI_NOTIFIER]}
    )
    assert result.content == "Updated knowledge trigger t1.", result.content
    assert fake.notifiers["t1"] == [UI_NOTIFIER]
