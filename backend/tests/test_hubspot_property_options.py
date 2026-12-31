# SPDX-License-Identifier: Apache-2.0

"""The options of a HubSpot property: added and relabelled, never removed."""

from __future__ import annotations

import copy
import json
from typing import Any

import httpx
import pytest

from app.integrations.providers import hubspot
from app.tools.base import CallableToolExecutor, ToolResult
from app.tools.effects import Effects
from tests.integration_file_fakes import RecordingPersist, call, fake_api

TOOL = "update_hubspot_property_options"
PATH = "/crm/v3/properties/contacts/call_to_action"


def _property(**changes: Any) -> dict[str, Any]:
    return {
        "name": "call_to_action",
        "label": "Call to action",
        "type": "enumeration",
        "fieldType": "select",
        "updatedAt": "2026-02-01T00:00:00Z",
        "options": [
            {"label": "Demo", "value": "demo", "displayOrder": 0, "hidden": False, "description": None},
            {"label": "Trial", "value": "trial", "displayOrder": 3, "hidden": True, "description": "Old"},
        ],
    } | changes


class _Portal:
    """A HubSpot account that stores one property, its options replaced whole at a write as the API does."""

    def __init__(self, **changes: Any) -> None:
        self.stored = _property(**changes)
        self.writes: list[Any] = []
        self.override: dict[str, httpx.Response] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        if method == "PATCH":
            self.writes.append(json.loads(request.content))
        if method in self.override:
            return self.override[method]
        if path == "/crm/v3/properties/contacts":
            return httpx.Response(200, json={"results": [self.stored]})
        if path != PATH:
            return httpx.Response(404, json={"message": "Property does not exist"})
        if method == "PATCH":
            self.stored = {**self.stored, **copy.deepcopy(self.writes[-1]), "updatedAt": "2026-03-01T00:00:00Z"}
        return httpx.Response(200, json=self.stored)


def _executor(**options: Any) -> tuple[dict[str, Any], CallableToolExecutor]:
    executor = CallableToolExecutor()
    return {d.name: d for d in hubspot.build_tools(f"token-{id(executor)}", executor, **options)}, executor


async def _run(portal: _Portal, persist: Any = None, scope: Any = None, **arguments: Any) -> ToolResult:
    _, executor = _executor(persist_file_fn=persist, object_type_scope=scope)
    with fake_api(portal):
        result: ToolResult = await call(
            executor, TOOL, **({"object_type": "contact", "property_name": "call_to_action"} | arguments)
        )
    return result


def test_the_tool_is_a_write() -> None:
    definitions, _ = _executor()
    assert definitions[TOOL].effects == Effects.CHANGES


async def test_options_are_added_and_relabelled_and_every_other_one_is_sent_back() -> None:
    portal, persist = _Portal(), RecordingPersist()
    asked = {"add": [{"label": "Website - Trial"}], "relabel": [{"option": "demo", "label": "Book a demo"}]}
    preview = await _run(portal, persist, **asked, preview=True)
    assert "Nothing was written" in preview.content and not portal.writes and not persist.calls
    assert "updated_at 2026-02-01T00:00:00Z" in preview.content
    done = await _run(portal, persist, **asked, updated_at="2026-02-01T00:00:00Z")
    assert not done.is_error, done.content
    assert portal.writes == [
        {
            "options": [
                {"label": "Book a demo", "value": "demo", "displayOrder": 0, "hidden": False},
                {"label": "Trial", "value": "trial", "displayOrder": 3, "hidden": True, "description": "Old"},
                {"label": "Website - Trial", "value": "Website - Trial", "displayOrder": 4, "hidden": False},
            ]
        }
    ]
    for answer in (preview.content, done.content):
        assert "- option 'demo': label 'Demo' -> 'Book a demo'" in answer
        assert "- option 'Website - Trial' added, label 'Website - Trial'" in answer
    assert "differently" not in done.content
    assert json.loads(persist.calls[0][1]) == _property() and done.files


async def test_an_option_already_there_is_no_change() -> None:
    portal = _Portal()
    result = await _run(portal, add=[{"label": "Demo", "value": "demo"}])
    assert "Nothing to change" in result.content and not portal.writes


@pytest.mark.parametrize(
    ("arguments", "problem"),
    [
        ({}, "pass add and/or relabel"),
        ({"add": [{"label": "Other", "value": "demo"}]}, "there is already an option 'demo'"),
        ({"add": [{"label": "Demo", "value": "demo_2"}]}, "two options would have the label 'Demo'"),
        ({"add": [{"value": ""}]}, "add is a list"),
        ({"relabel": [{"option": "none", "label": "X"}]}, "there is no option 'none'. The options are 'demo', 'trial'"),
        ({"relabel": [{"option": "demo"}]}, "relabel is a list"),
        ({"add": [{"label": "X"}], "updated_at": "2026-01-01T00:00:00Z"}, "changed in HubSpot"),
        ({"add": [{"label": "X"}], "property_name": "nope"}, "HubSpot has no property nope of contacts"),
    ],
)
async def test_a_change_that_cannot_be_made_writes_nothing(arguments: dict[str, Any], problem: str) -> None:
    portal = _Portal()
    result = await _run(portal, **arguments)
    assert result.is_error and problem in result.content, result.content
    assert not portal.writes


@pytest.mark.parametrize(
    ("changes", "problem"),
    [
        ({"type": "string"}, "has no options of its own"),
        ({"externalOptions": True}, "fills its options itself"),
        ({"modificationMetadata": {"readOnlyOptions": True}}, "does not let"),
    ],
)
async def test_a_property_whose_options_are_not_editable_is_refused(changes: dict[str, Any], problem: str) -> None:
    portal = _Portal(**changes)
    result = await _run(portal, add=[{"label": "X"}])
    assert result.is_error and problem in result.content and not portal.writes


async def test_the_missing_permission_is_named() -> None:
    portal = _Portal()
    portal.override["PATCH"] = httpx.Response(403, json={"message": "This app hasn't been granted the scopes"})
    result = await _run(portal, add=[{"label": "X"}])
    assert result.is_error and "private app scope crm.schemas.contacts.write." in result.content
    assert "Nothing was changed" in result.content


async def test_an_unanswered_write_is_unknown_and_names_the_kept_definition() -> None:
    portal = _Portal()
    portal.override["PATCH"] = httpx.Response(500, json={})
    result = await _run(portal, RecordingPersist(), add=[{"label": "X"}])
    assert result.is_error and "is unknown" in result.content and result.files


async def test_an_option_hubspot_did_not_keep_is_said() -> None:
    portal = _Portal()
    portal.override["PATCH"] = httpx.Response(200, json=_property())
    result = await _run(portal, add=[{"label": "X"}])
    assert "nothing: HubSpot kept the options" in result.content and "option 'X' removed" in result.content


async def test_the_new_option_is_listed_at_once() -> None:
    portal = _Portal()
    _, executor = _executor()
    with fake_api(portal):
        await call(executor, "list_hubspot_properties", object_type="contacts")
        await call(
            executor, TOOL, object_type="contacts", property_name="call_to_action", add=[{"label": "New", "value": "n"}]
        )
        listed = await call(executor, "list_hubspot_properties", object_type="contacts")
    assert "New=n" in (listed if isinstance(listed, str) else listed.content)


async def test_an_object_type_selection_bounds_the_tool() -> None:
    portal = _Portal()
    refused = await _run(portal, scope=frozenset({"deal"}), add=[{"label": "X"}])
    assert refused.is_error and "outside the Scope(s)" in refused.content and not portal.writes
    done = await _run(portal, scope=frozenset({"contact"}), add=[{"label": "X"}])
    assert not done.is_error, done.content
