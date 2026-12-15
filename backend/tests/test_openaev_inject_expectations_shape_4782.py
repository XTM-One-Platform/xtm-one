# SPDX-License-Identifier: Apache-2.0

"""The inject tools refuse expectations that are not objects (xtm-one #4782).

OpenAEV stores ``inject_content`` as free JSON at create and update and reads
``expectations`` as ``Expectation`` objects only at execution, so a list of
type names such as ``["VULNERABILITY"]`` was accepted and the inject failed
when it ran. ``manage_openaev_inject`` (create, update, replace) and
``manage_openaev_atomic_testing`` (create, update) now refuse it before any
call, and their ``content`` description states the shape.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from app.integrations.providers.openaev import build_tools
from app.integrations.providers.openaev._common import \
    inject_content_expectations_refusal
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.openaev.io||test-token"

STRING_LIST = json.dumps({"expectations": ["VULNERABILITY"]})
UNKNOWN_TYPE = json.dumps({"expectations": [{"expectation_type": "FOO", "expectation_name": "Foo"}]})
OBJECT = {
    "expectation_type": "VULNERABILITY",
    "expectation_name": "Not vulnerable",
    "expectation_description": "",
    "expectation_score": 100,
    "expectation_expectation_group": False,
    "expectation_expected_security_platform_types": [],
}
OBJECT_LIST = json.dumps({"expectations": [OBJECT]})


class _Resp:
    def __init__(self, data: Any) -> None:
        self._data = data
        self.content = b"x"

    def json(self) -> Any:
        return self._data


class _Api:
    """OpenAEV double recording every call and its JSON body."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any]] = []

    async def __call__(
        self, base_url: str, headers: Any, method: str, path: str, action: str, **kw: Any
    ) -> tuple[_Resp | None, str | None]:
        self.calls.append((method, path, kw.get("json")))
        return _Resp(
            {
                "inject_id": "i1",
                "inject_title": "T",
                "inject_injector_contract": {"injector_contract_id": "c1"},
                "inject_assets": [],
                "inject_asset_groups": [],
                "inject_teams": [],
                "inject_tags": [],
                "inject_content": {},
            }
        ), None


async def _run(name: str, arguments: dict[str, Any]) -> str:
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(ToolCall(id=f"call-{name}", name=name, arguments=arguments))
    return result.content


_INJECT_CASES = [
    {"action": "create", "scope": "scenario", "parent_id": "s1", "title": "T", "injector_contract_id": "c1"},
    {"action": "update", "scope": "scenario", "parent_id": "s1", "inject_id": "i1"},
    {"action": "replace", "scope": "scenario", "parent_id": "s1", "inject_id": "i1", "injector_contract_id": "c2"},
]
_ATOMIC_CASES = [
    {"action": "create", "title": "T", "injector_contract_id": "c1"},
    {"action": "update", "inject_id": "i1"},
]


@pytest.mark.parametrize("content", [STRING_LIST, UNKNOWN_TYPE])
@pytest.mark.parametrize("arguments", _INJECT_CASES, ids=lambda a: a["action"])
async def test_inject_refuses_malformed_expectations_before_any_call(
    monkeypatch: pytest.MonkeyPatch, arguments: dict[str, Any], content: str
) -> None:
    from app.integrations.providers.openaev import injects

    api = _Api()
    monkeypatch.setattr(injects, "_api", api)
    answer = await _run("manage_openaev_inject", {**arguments, "content": content})
    assert api.calls == []
    assert "content.expectations must be an array of objects" in answer
    assert "expectation_type" in answer and "VULNERABILITY" in answer


@pytest.mark.parametrize("content", [STRING_LIST, UNKNOWN_TYPE])
@pytest.mark.parametrize("arguments", _ATOMIC_CASES, ids=lambda a: a["action"])
async def test_atomic_testing_refuses_malformed_expectations_before_any_call(
    monkeypatch: pytest.MonkeyPatch, arguments: dict[str, Any], content: str
) -> None:
    from app.integrations.providers.openaev import testing

    api = _Api()
    monkeypatch.setattr(testing, "_api", api)
    answer = await _run("manage_openaev_atomic_testing", {**arguments, "content": content})
    assert api.calls == []
    assert "content.expectations must be an array of objects" in answer


async def test_inject_create_sends_object_expectations_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.integrations.providers.openaev import injects

    api = _Api()
    monkeypatch.setattr(injects, "_api", api)
    await _run("manage_openaev_inject", {**_INJECT_CASES[0], "content": OBJECT_LIST})
    posts = [body for method, _, body in api.calls if method == "post"]
    assert posts and posts[0]["inject_content"]["expectations"] == [OBJECT]


async def test_atomic_testing_create_sends_object_expectations_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.integrations.providers.openaev import testing

    api = _Api()
    monkeypatch.setattr(testing, "_api", api)
    await _run("manage_openaev_atomic_testing", {**_ATOMIC_CASES[0], "content": OBJECT_LIST})
    posts = [body for method, _, body in api.calls if method == "post"]
    assert posts and posts[0]["inject_content"]["expectations"] == [OBJECT]


def test_content_without_expectations_passes() -> None:
    assert inject_content_expectations_refusal({"target_selector": "assets"}) is None
    assert inject_content_expectations_refusal({"content": "not json"}) is None
    assert inject_content_expectations_refusal(None) is None


def test_a_non_list_expectations_is_refused() -> None:
    refusal = inject_content_expectations_refusal({"expectations": "VULNERABILITY"})
    assert refusal is not None and "Got str" in refusal


def test_the_tool_descriptions_state_the_shape() -> None:
    executor = CallableToolExecutor()
    tools = {t.name: t for t in build_tools(TOKEN, executor)}
    for name in ("manage_openaev_inject", "manage_openaev_atomic_testing"):
        description = tools[name].input_schema["properties"]["content"]["description"]
        assert "array of objects" in description and "expectation_type" in description
