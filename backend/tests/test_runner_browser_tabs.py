"""``browser_control`` on several tabs: ``open_tab``, ``close_tab`` and ``tab_id``.

The runner and the platform ship separately. A runner build that predates
several tabs ignores the ``tab_id`` of most actions and acts on the tab it
drives, so the platform refuses such a command before it is sent, unless the
runner reports the ``browser_tabs`` host fact.
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.services import runner_activity
from app.services.builtin_tools import computer_use
from app.services.runners import BROWSER_TABS_FACT, browser_tabs_refusal
from tests.test_runner_activity import _call, _runner, _wire

_NEEDS_TABS: list[dict[str, Any]] = [
    {"action": "open_tab"},
    {"action": "open_tab", "url": "https://app.example/", "background": True},
    {"action": "close_tab", "tab_id": "TAB-2"},
    {"action": "evaluate", "expression": "document.visibilityState", "tab_id": "TAB-2"},
    {"action": "navigate", "url": "https://app.example/", "tab_id": "TAB-2"},
    {"action": "screenshot", "tab_id": "TAB-2"},
]

_AS_BEFORE: list[dict[str, Any]] = [
    {"action": "navigate", "url": "https://app.example/"},
    {"action": "evaluate", "expression": "document.title"},
    {"action": "click", "selector": "#go", "tab_id": " "},
    {"action": "list_tabs"},
    {"action": "select_tab"},
    {"action": "select_tab", "tab_id": "TAB-2"},
]


def _result(landed: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "cmd-9",
        "status": "completed",
        "result": landed,
        "error": None,
        "result_file_id": None,
        "kind": "browser_control",
    }


@pytest.mark.parametrize("payload", _NEEDS_TABS)
@pytest.mark.parametrize("facts", [None, {}, {"runner_flavor": "desktop"}, {BROWSER_TABS_FACT: False}])
def test_an_older_runner_is_refused_and_sent_nothing(monkeypatch, facts, payload):
    owner = uuid.uuid4()
    laptop = _runner(owner, name="DESKTOP-OLD", agent_version="1.261229.15817", host_facts=facts)
    _wire(monkeypatch, [laptop])
    dispatch = AsyncMock(return_value=("cmd-9", "pending"))
    monkeypatch.setattr(computer_use, "dispatch_command", dispatch)
    result, frames = _call(owner, laptop, "browser_control", **payload)
    dispatch.assert_not_awaited()
    assert "'DESKTOP-OLD' (version 1.261229.15817) is too old" in result.content
    assert payload["action"] in result.content
    assert "Check for updates" in result.content
    assert frames[-1]["command"]["status"] == runner_activity.STATUS_REFUSED


@pytest.mark.parametrize("payload", _AS_BEFORE)
def test_a_command_an_older_runner_understands_still_reaches_it(payload):
    laptop = _runner(uuid.uuid4(), agent_version="1.261229.15817", host_facts=None)
    assert browser_tabs_refusal(laptop, "browser_control", payload) is None


def test_other_commands_are_never_held_to_tabs():
    laptop = _runner(uuid.uuid4(), host_facts=None)
    assert browser_tabs_refusal(laptop, "run_shell", {"command": "ls", "tab_id": "T"}) is None
    assert browser_tabs_refusal(laptop, "browser_control", None) is None


@pytest.mark.parametrize("payload", _NEEDS_TABS)
def test_a_runner_that_reports_tabs_is_sent_the_command_as_asked(monkeypatch, payload):
    owner = uuid.uuid4()
    laptop = _runner(owner, host_facts={BROWSER_TABS_FACT: True})
    _wire(monkeypatch, [laptop], result=_result({"action": payload["action"], "tab_id": "TAB-2"}))
    dispatch = AsyncMock(return_value=("cmd-9", "pending"))
    monkeypatch.setattr(computer_use, "dispatch_command", dispatch)
    result, _frames = _call(owner, laptop, "browser_control", **payload)
    assert not result.is_error
    assert dispatch.await_args.kwargs["payload"] == payload


def test_the_approval_card_names_the_tab_a_page_would_open_in():
    summary = computer_use.approval_summary
    assert summary("browser_control", _NEEDS_TABS[4]) == "navigate https://app.example/ (in tab TAB-2)"
    assert summary("browser_control", _NEEDS_TABS[2]) == "close_tab TAB-2"
    assert summary("browser_control", _NEEDS_TABS[0]) == "open_tab"


def test_the_tool_offers_the_tab_actions():
    defs, _ = computer_use.build_computer_use_tools(
        user_id=str(uuid.uuid4()),
        is_admin=False,
        user_group_ids=[],
        agent_runner_ids=None,
        agent_runner_labels=None,
    )
    schema = {d.name: d for d in defs}["browser_control"].input_schema["properties"]
    assert {"open_tab", "close_tab"} <= set(schema["action"]["enum"])
    assert schema["background"]["type"] == "boolean"
