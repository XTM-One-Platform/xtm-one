# SPDX-License-Identifier: Apache-2.0
"""A multi-value OpenAEV filter is sent with ``mode: "or"`` (xtm-one #3566).

OpenAEV's ``Filter.mode`` defaults to ``and``, so ``asset_status eq
[INACTIVE, AGENTLESS]`` sent without a mode of its own matched nothing
(``x = A AND x = B``) and answered a total of 0 with a 200. Every caller-supplied
filter group is now normalised before it leaves: a multi-value filter with a
positive operator and no mode gets the UI's ``mode: "or"``.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from app.integrations.providers.openaev._common import (
    _headers,
    _normalize_filter_group,
    _search_body,
    _validate_filter_group,
    describe_filter_group,
)
from app.integrations.providers.openaev.core import register_core
from app.tools.base import CallableToolExecutor, ToolCall

BASE = "https://demo.openaev.io"


def _group(*filters: dict[str, Any], mode: str = "and") -> dict[str, Any]:
    return {"mode": mode, "filters": list(filters)}


def _status(values: list[str], **extra: Any) -> dict[str, Any]:
    return {"key": "asset_status", "operator": "eq", "values": values, **extra}


async def _search(filter_group: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    sent: list[dict[str, Any]] = []

    async def _fake_request(self: httpx.AsyncClient, method: str, url: Any, **kwargs: Any) -> httpx.Response:
        sent.append({"path": httpx.URL(str(url)).path, "json": kwargs.get("json")})
        return httpx.Response(200, request=httpx.Request(method, str(url)), json={"content": [], "totalElements": 0})

    executor = CallableToolExecutor()
    register_core(BASE, _headers("token"), executor)
    with patch.object(httpx.AsyncClient, "request", _fake_request):
        result = await executor.execute_tool(
            ToolCall(
                id="1",
                name="search_openaev_assets",
                arguments={"filter_group": json.dumps(filter_group), "limit": 1},
            )
        )
    return sent, result.content


@pytest.mark.asyncio
async def test_search_assets_sends_or_on_a_multi_value_eq() -> None:
    group = _group(
        {"key": "asset_category", "operator": "eq", "values": ["HOST"]},
        _status(["INACTIVE", "AGENTLESS"]),
    )
    sent, content = await _search(group)

    filters = sent[0]["json"]["filterGroup"]["filters"]
    assert "mode" not in filters[0]
    assert filters[1]["mode"] == "or"
    assert "asset_status in [INACTIVE, AGENTLESS]" in content


@pytest.mark.asyncio
async def test_an_unknown_per_filter_mode_is_refused_before_any_call() -> None:
    sent, content = await _search(_group(_status(["INACTIVE", "AGENTLESS"], mode="xor")))

    assert sent == []
    assert "Unknown filter mode 'xor' at filters[0]" in content


def test_an_explicit_mode_is_kept() -> None:
    group = _group(_status(["INACTIVE", "AGENTLESS"], mode="and"))
    assert _validate_filter_group(group) == ""
    assert group["filters"][0]["mode"] == "and"
    assert describe_filter_group(group) == "asset_status eq all of [INACTIVE, AGENTLESS]"


def test_a_single_value_and_a_negative_operator_are_unchanged() -> None:
    single = _status(["ACTIVE"])
    negative = {"key": "asset_status", "operator": "not_eq", "values": ["ACTIVE", "STALE"]}
    group = _normalize_filter_group(_group(single, negative))
    assert "mode" not in group["filters"][0]
    assert "mode" not in group["filters"][1]


def test_nested_groups_are_normalised() -> None:
    nested = _group({"key": "asset_name", "operator": "contains", "values": ["web", "db"]}, mode="or")
    group = _group({"key": "nested", "filterGroup": nested})
    body = _search_body(size=1, filter_group=group)
    assert body["filterGroup"]["filters"][0]["filterGroup"]["filters"][0]["mode"] == "or"


def test_normalising_twice_changes_nothing() -> None:
    group = _group(_status(["INACTIVE", "AGENTLESS"]))
    once = json.dumps(_normalize_filter_group(group), sort_keys=True)
    assert json.dumps(_normalize_filter_group(group), sort_keys=True) == once
