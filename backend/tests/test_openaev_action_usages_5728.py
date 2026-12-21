# SPDX-License-Identifier: Apache-2.0
"""Find the injects that run a threat arsenal action (xtm-one #5728).

An agent retiring a dangerous action matched injects by title, so an inject
with an unrelated title that runs the action was silently missed. Two reads
now answer it by the action id: ``manage_openaev_threat_arsenal`` action
``usages`` (OpenAEV ``GET /api/threat_arsenals/{id}/usages``) and
``manage_openaev_inject`` ``list`` with ``injector_contract_id``, compared with
the contract each row carries: OpenAEV's ``inject_injector_contract`` filter
compares with the INJECTOR id (``Inject.java``, ``path = "injector.id"``), so it
answered that nothing runs an action a running simulation does run.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.integrations.providers.openaev import build_tools
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.openaev.io||test-token"
ACTION = "contract-dangerous"

IMPLANT = "injector-implant"


def _inject(inject_id: str, title: str, contract: str, injector: str = IMPLANT) -> dict[str, Any]:
    """A row of the simple search (OpenAEV ``InjectOutput``): the contract comes as an object."""
    return {
        "inject_id": inject_id,
        "inject_title": title,
        "inject_enabled": True,
        "inject_injector_contract": {"injector_contract_id": contract},
        "injector": injector,
    }


_INJECTS = [
    _inject("i1", "Dump credentials", ACTION),
    _inject("i2", "Quarterly hygiene check", ACTION),
    _inject("i3", "Phishing mail", "contract-mail", "injector-mail"),
]

#: 105 injects of one injector; the only one on ``ACTION`` is on the second page of 100.
_TWO_PAGES = [_inject(f"n{n}", f"step {n}", "contract-other") for n in range(104)]
_TWO_PAGES.insert(102, _inject("late", "Cleanup", ACTION))


class _Resp:
    def __init__(self, data: Any) -> None:
        self._data = data

    def json(self) -> Any:
        return self._data


class _Api:
    """A simulation holding *injects*; like OpenAEV, the contract key filters on the injector id."""

    def __init__(self, injects: list[dict[str, Any]] | None = None, failing_page: int | None = None) -> None:
        self.injects = _INJECTS if injects is None else injects
        self.failing_page = failing_page
        self.bodies: list[dict[str, Any]] = []
        self.paths: list[str] = []

    async def __call__(self, base_url, headers, method, path, action, **kw):
        self.paths.append(path)
        if method == "get" and path == f"/api/threat_arsenals/{ACTION}/usages":
            return _Resp(
                {
                    "payload_usages": [
                        {
                            "usage_id": "i1",
                            "usage_type": "inject",
                            "usage_name": "Dump credentials",
                            "usage_scenario_id": "s1",
                            "usage_scenario_name": "Ransomware drill",
                        },
                        {
                            "usage_id": "i9",
                            "usage_type": "inject",
                            "usage_name": "Quarterly hygiene check",
                            "usage_scenario_id": "s2",
                            "usage_scenario_name": "Insider threat",
                        },
                    ],
                    "payload_usages_hidden_count": 1,
                }
            ), None
        if method == "get" and path == "/api/threat_arsenals/unused/usages":
            return _Resp({"payload_usages": [], "payload_usages_hidden_count": 0}), None
        if method == "get":  # the full read of a disabled row (#5478)
            return _Resp({"inject_id": path.rsplit("/", 1)[-1], "inject_description": ""}), None
        assert (method, path) == ("post", "/api/exercises/e1/injects/simple"), path
        body = kw["json"]
        self.bodies.append(body)
        if body["page"] == self.failing_page:
            return None, "list injects failed: HTTP 500"
        rows = self.injects
        group = body.get("filterGroup")
        if group:
            (clause,) = group["filters"]
            assert clause["key"] == "inject_injector_contract" and clause["operator"] == "eq"
            rows = [r for r in rows if r["injector"] in clause["values"]]
        start = body["page"] * body["size"]
        total = len({r["inject_id"] for r in rows})  # OpenAEV counts injects, not joined rows
        return _Resp({"content": rows[start : start + body["size"]], "totalElements": total}), None


async def _call(
    monkeypatch: pytest.MonkeyPatch, name: str, arguments: dict[str, Any], api: _Api | None = None
) -> tuple[str, _Api]:
    from app.integrations.providers.openaev import injects, threat_arsenal

    api = api or _Api()
    monkeypatch.setattr(injects, "_api", api)
    monkeypatch.setattr(threat_arsenal, "_api", api)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(ToolCall(id="c1", name=name, arguments=arguments))
    assert not result.is_error, result.content
    return result.content, api


async def test_usages_lists_every_scenario_inject_the_unrelated_title_included(monkeypatch: pytest.MonkeyPatch) -> None:
    content, api = await _call(monkeypatch, "manage_openaev_threat_arsenal", {"action": "usages", "action_id": ACTION})
    assert api.paths == [f"/api/threat_arsenals/{ACTION}/usages"]
    lines = content.splitlines()
    assert lines[0] == f"3 usage(s) of the action {ACTION}:"
    assert "scenario inject i1 'Dump credentials', scenario Ransomware drill (s1)" in lines[1]
    assert "scenario inject i9 'Quarterly hygiene check', scenario Insider threat (s2)" in lines[2]
    assert "payload_usages_hidden_count=1" in lines[3]
    assert "injector_contract_id" in lines[-1] and "simulation" in lines[-1]


async def test_usages_says_when_nothing_runs_the_action(monkeypatch: pytest.MonkeyPatch) -> None:
    content, _ = await _call(monkeypatch, "manage_openaev_threat_arsenal", {"action": "usages", "action_id": "unused"})
    assert content == "No scenario inject, atomic testing or scenario step uses the action unused."


async def test_usages_needs_the_action_id(monkeypatch: pytest.MonkeyPatch) -> None:
    content, api = await _call(monkeypatch, "manage_openaev_threat_arsenal", {"action": "usages"})
    assert content == "action_id is required for action 'usages'."
    assert api.paths == []


async def _list(monkeypatch: pytest.MonkeyPatch, api: _Api, **arguments: Any) -> str:
    arguments = {"action": "list", "scope": "simulation", "parent_id": "e1", **arguments}
    content, _ = await _call(monkeypatch, "manage_openaev_inject", arguments, api)
    return content


async def test_list_with_the_contract_returns_exactly_the_injects_on_that_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    content = await _list(monkeypatch, _Api(), injector_contract_id=ACTION)
    lines = content.splitlines()
    assert lines[0] == "Injects 1-2 of 2:"
    assert "(id: i1)" in lines[1] and "(id: i2)" in lines[2]
    assert "i3" not in content


async def test_the_one_inject_on_the_action_is_found_on_the_second_page(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _Api(_TWO_PAGES)
    content = await _list(monkeypatch, api, injector_contract_id=ACTION)
    assert content.splitlines() == ["Injects 1-1 of 1:", "- Cleanup (id: late) enabled=True"]
    assert [b["page"] for b in api.bodies] == [0, 1]
    assert all("filterGroup" not in b for b in api.bodies)


async def test_offset_limit_and_total_count_the_injects_on_the_action(monkeypatch: pytest.MonkeyPatch) -> None:
    content = await _list(monkeypatch, _Api(_TWO_PAGES), injector_contract_id="contract-other", limit=2, offset=100)
    lines = content.splitlines()
    assert lines[0] == "Injects 101-102 of 104, offset=102 for the next page:"
    assert "(id: n100)" in lines[1] and "(id: n101)" in lines[2]
    past = await _list(monkeypatch, _Api(_TWO_PAGES), injector_contract_id=ACTION, offset=5)
    assert past == "offset 5 is past the last inject: 1 inject(s) in all."


async def test_joined_rows_count_once_and_never_end_the_read_early(monkeypatch: pytest.MonkeyPatch) -> None:
    # 60 injects with two dependencies each fill 120 rows: the total (61) is reached on page 1.
    rows = [_inject(f"n{n // 2}", "step", "contract-other") for n in range(120)]
    rows += [_inject("late", "Cleanup", ACTION)] * 2
    content = await _list(monkeypatch, _Api(rows), injector_contract_id=ACTION)
    assert content.splitlines() == ["Injects 1-1 of 1:", "- Cleanup (id: late) enabled=True"]


@pytest.mark.parametrize("failing_page", [0, 1])
async def test_a_page_not_read_never_answers_that_nothing_runs_the_action(
    monkeypatch: pytest.MonkeyPatch, failing_page: int
) -> None:
    content = await _list(monkeypatch, _Api(_TWO_PAGES, failing_page), injector_contract_id=ACTION)
    assert content.startswith(f"INCOMPLETE: page {failing_page + 1} not read (list injects failed: HTTP 500)")
    assert "No injects" not in content


async def test_a_page_not_read_still_lists_what_was_found(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [_inject("early", "Dump", ACTION), *_TWO_PAGES]
    lines = (await _list(monkeypatch, _Api(rows, 1), injector_contract_id=ACTION)).splitlines()
    assert lines[0].startswith("INCOMPLETE: ") and lines[1] == "Injects 1-1 of 1:"
    assert "(id: early)" in lines[2]


async def test_the_read_stops_at_its_cap_and_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.integrations.providers.openaev import injects

    monkeypatch.setattr(injects, "_CONTRACT_SCAN_MAX", 100)
    content = await _list(monkeypatch, _Api(_TWO_PAGES), injector_contract_id=ACTION)
    assert content.startswith("INCOMPLETE: stopped after 100 row(s)")


async def test_list_with_a_contract_no_inject_runs_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    content = await _list(monkeypatch, _Api(), injector_contract_id="contract-none")
    assert content == "No injects run the action contract-none here."
    # The injector id is not an action: OpenAEV's own filter would have matched it.
    content = await _list(monkeypatch, _Api(), injector_contract_id=IMPLANT)
    assert content == f"No injects run the action {IMPLANT} here."


async def test_list_without_the_contract_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    content, api = await _call(
        monkeypatch, "manage_openaev_inject", {"action": "list", "scope": "simulation", "parent_id": "e1"}
    )
    assert api.bodies == [{"page": 0, "size": 20}]
    assert content.splitlines()[0] == "Injects 1-3 of 3:"


def test_the_tool_descriptions_name_the_where_used_path() -> None:
    executor = CallableToolExecutor()
    tools = {t.name: t for t in build_tools(TOKEN, executor)}
    arsenal = tools["manage_openaev_threat_arsenal"]
    assert "usages" in arsenal.input_schema["properties"]["action"]["enum"]
    assert "simulations keep their own inject copies" in arsenal.description
    inject = tools["manage_openaev_inject"]
    assert "inject copies made at launch" in inject.description
    assert "'usages'" in inject.description
