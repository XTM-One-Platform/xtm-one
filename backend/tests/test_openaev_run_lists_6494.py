# SPDX-License-Identifier: Apache-2.0
"""The simulation and atomic test lists answer "is something running?" (xtm-one #6494).

An agent that checks a device is free before a launch read "No simulations
found." while one was running: ``status`` was ignored, ``search`` matches names
only, and a page in id order gave no total. The stub below filters, sorts, cuts
and counts the way OpenAEV's search endpoints do, id order when no sort is sent.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.integrations.providers.openaev import _common, build_tools
from app.tools.base import CallableToolExecutor, ToolCall

BASE = "https://demo.openaev.io"
FULL = {"user_admin": True}
LIMITED = {"user_admin": False, "user_is_admin_or_bypass": False, "user_capabilities": []}


def _simulation(number: int, status: str, minute: int) -> dict[str, Any]:
    return {
        "exercise_id": f"x-{number:02d}",
        "exercise_name": f"Detection test {number:02d}",
        "exercise_status": status,
        "exercise_updated_at": f"2026-12-22T09:{minute:02d}:00Z",
    }


def _atomic(number: int, status: str | None, minute: int) -> dict[str, Any]:
    return {
        "inject_id": f"i-{number:02d}",
        "inject_title": f"Atomic {number:02d}",
        "inject_status": {"status_name": status} if status else None,
        "inject_updated_at": f"2026-12-22T09:{minute:02d}:00Z",
    }


# The running one is the newest and has the last id, so an id-ordered page misses it.
SIMULATIONS = [_simulation(n, "FINISHED", n) for n in range(1, 13)] + [_simulation(99, "RUNNING", 50)]
ATOMICS = [_atomic(n, "EXECUTED", n) for n in range(1, 13)] + [_atomic(99, "EXECUTING", 50)]


class _Resp:
    status_code = 200
    content = b"{}"
    text = "{}"
    headers: dict[str, str] = {}

    def __init__(self, data: Any) -> None:
        self._data = data

    def json(self) -> Any:
        return self._data


def _value(row: dict[str, Any], key: str) -> Any:
    value = row.get(key)
    return value.get("status_name") if isinstance(value, dict) else value


class _OpenAEV:
    def __init__(self, me: dict[str, Any], simulations: list[dict[str, Any]], atomics: list[dict[str, Any]]) -> None:
        self.me = me
        self.rows = {
            "/exercises/search": (simulations, "exercise_name"),
            "/atomic-testings/search": (atomics, "inject_title"),
        }
        self.bodies: list[dict[str, Any]] = []

    async def __call__(
        self, client: Any, method: str, url: str, provider: str, action: str, **kwargs: Any
    ) -> tuple[_Resp, None]:
        if url.endswith("/api/me"):
            return _Resp(self.me), None
        for path, (stored, name) in self.rows.items():
            if url.endswith(path):
                return _Resp(self._page(kwargs["json"], stored, name)), None
        return _Resp({}), None

    def _page(self, body: dict[str, Any], stored: list[dict[str, Any]], name: str) -> dict[str, Any]:
        self.bodies.append(body)
        rows = list(stored)
        for clause in (body.get("filterGroup") or {}).get("filters", []):
            assert clause["operator"] == "eq"
            assert len(clause["values"]) == 1 or clause["mode"] == "or"
            rows = [r for r in rows if _value(r, clause["key"]) in clause["values"]]
        text = body.get("textSearch", "").lower()
        rows = [r for r in rows if text in r[name].lower()]
        for sort in reversed(body.get("sorts") or []):
            # The two date keys OpenAEV marks sortable on these entities.
            assert sort["property"] in {"exercise_updated_at", "inject_updated_at"}
            rows.sort(key=lambda r, key=sort["property"]: r[key], reverse=sort["direction"] == "DESC")
        return {"content": rows[: body["size"]], "totalElements": len(rows)}


async def _call(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    arguments: dict[str, Any],
    *,
    me: dict[str, Any] | None = None,
    simulations: list[dict[str, Any]] | None = None,
    atomics: list[dict[str, Any]] | None = None,
) -> tuple[str, _OpenAEV]:
    api = _OpenAEV(
        FULL if me is None else me,
        SIMULATIONS if simulations is None else simulations,
        ATOMICS if atomics is None else atomics,
    )
    monkeypatch.setattr(_common, "safe_request", api)
    executor = CallableToolExecutor()
    build_tools(f"{BASE}||test-token", executor)
    result = await executor.execute_tool(ToolCall(id="call", name=name, arguments=arguments))
    return result.content, api


async def _simulations(monkeypatch: pytest.MonkeyPatch, **arguments: Any) -> str:
    content, _ = await _call(monkeypatch, "manage_openaev_simulation", {"action": "list", **arguments})
    return content


async def _atomics(monkeypatch: pytest.MonkeyPatch, **arguments: Any) -> str:
    content, _ = await _call(monkeypatch, "manage_openaev_atomic_testing", {"action": "list", **arguments})
    return content


# ── Simulations ──────────────────────────────────────────────────────


@pytest.mark.parametrize("status", ["RUNNING", " running "])
async def test_status_returns_the_running_simulation_only(monkeypatch: pytest.MonkeyPatch, status: str) -> None:
    content = await _simulations(monkeypatch, status=status, limit=3)
    assert "x-99" in content
    assert content.count("[Simulation]") == 1
    assert "FINISHED" not in content


async def test_without_status_the_newest_is_first_with_the_total(monkeypatch: pytest.MonkeyPatch) -> None:
    content = await _simulations(monkeypatch, limit=3)
    header, first = content.splitlines()[:2]
    assert "showing 3 of 13" in header
    assert first == "[Simulation] Detection test 99"


async def test_a_status_word_in_search_is_never_a_bare_none(monkeypatch: pytest.MonkeyPatch) -> None:
    content = await _simulations(monkeypatch, search="RUNNING")
    assert "No simulations found" not in content
    assert "'RUNNING'" in content
    assert "search matches names" in content
    assert 'status="RUNNING"' in content


async def test_an_empty_text_search_names_the_text(monkeypatch: pytest.MonkeyPatch) -> None:
    content = await _simulations(monkeypatch, search="nothing like it")
    assert content == "No simulation has a name matching 'nothing like it'."


async def test_a_status_with_no_match_says_so_and_keeps_the_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    content = await _simulations(monkeypatch, status="PAUSED")
    assert content == "No simulation has the status PAUSED."
    limited, _ = await _call(
        monkeypatch, "manage_openaev_simulation", {"action": "list", "status": "PAUSED"}, me=LIMITED
    )
    assert limited.startswith("Scope: this OpenAEV identity reads only what it holds a grant on")
    assert "No simulation has the status PAUSED" in limited
    assert "not proof the platform is empty" in limited


async def test_status_and_search_combine(monkeypatch: pytest.MonkeyPatch) -> None:
    content = await _simulations(monkeypatch, status="FINISHED", search="test 99")
    assert content == "No simulation has the status FINISHED and a name matching 'test 99'."


async def test_an_unknown_status_is_refused_before_any_read(monkeypatch: pytest.MonkeyPatch) -> None:
    content, api = await _call(monkeypatch, "manage_openaev_simulation", {"action": "list", "status": "ACTIVE"})
    assert "SCHEDULED, RUNNING, PAUSED, FINISHED, CANCELED" in content
    assert api.bodies == []


async def test_an_empty_platform_still_answers_none_found(monkeypatch: pytest.MonkeyPatch) -> None:
    content, _ = await _call(monkeypatch, "manage_openaev_simulation", {"action": "list"}, simulations=[])
    assert content == "No simulations found."


async def test_search_exercises_takes_the_same_status(monkeypatch: pytest.MonkeyPatch) -> None:
    running, _ = await _call(monkeypatch, "search_openaev_exercises", {"status": "RUNNING", "limit": 3})
    assert "x-99" in running
    assert running.count("[Exercise]") == 1
    newest, _ = await _call(monkeypatch, "search_openaev_exercises", {"limit": 3})
    assert newest.splitlines()[1] == "[Exercise] Detection test 99"
    paused, _ = await _call(monkeypatch, "search_openaev_exercises", {"status": "PAUSED"})
    assert paused == "No exercises visible to this account with the status PAUSED."
    word, _ = await _call(monkeypatch, "search_openaev_exercises", {"search": "running"})
    assert 'status="RUNNING"' in word
    refused, api = await _call(monkeypatch, "search_openaev_exercises", {"status": "ACTIVE"})
    assert "status must be one of" in refused
    assert api.bodies == []


# ── Atomic tests ─────────────────────────────────────────────────────


async def test_the_atomic_test_in_progress_is_first_with_its_status(monkeypatch: pytest.MonkeyPatch) -> None:
    content = await _atomics(monkeypatch, limit=3)
    header, first = content.splitlines()[:2]
    assert "showing 3 of 13" in header
    assert first.startswith("- Atomic 99 (id: i-99)")
    assert "status: EXECUTING" in first
    assert content.count("status: EXECUTED") == 2


async def test_an_atomic_test_never_launched_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    content, _ = await _call(
        monkeypatch, "manage_openaev_atomic_testing", {"action": "list"}, atomics=[_atomic(1, None, 1)]
    )
    assert "status: none (never launched)" in content


async def test_in_progress_covers_the_three_statuses_of_a_run(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        _atomic(1, "QUEUING", 1),
        _atomic(2, "EXECUTING", 2),
        _atomic(3, "PENDING", 3),
        _atomic(4, "EXECUTED", 4),
        _atomic(5, "DRAFT", 5),
    ]
    content, _ = await _call(
        monkeypatch, "manage_openaev_atomic_testing", {"action": "list", "status": "IN_PROGRESS"}, atomics=rows
    )
    assert [line.split("id: ")[1][:4] for line in content.splitlines()[1:]] == ["i-03", "i-02", "i-01"]


async def test_an_empty_atomic_list_names_what_it_applied(monkeypatch: pytest.MonkeyPatch) -> None:
    assert await _atomics(monkeypatch, status="ERROR") == "No atomic test has the status ERROR."
    idle, _ = await _call(
        monkeypatch,
        "manage_openaev_atomic_testing",
        {"action": "list", "status": "IN_PROGRESS"},
        atomics=ATOMICS[:-1],
    )
    assert idle == "No atomic test has the status IN_PROGRESS (QUEUING, EXECUTING or PENDING)."
    word = await _atomics(monkeypatch, search="executing")
    assert 'status="EXECUTING"' in word
    refused = await _atomics(monkeypatch, status="RUNNING")
    assert "status must be one of IN_PROGRESS" in refused
