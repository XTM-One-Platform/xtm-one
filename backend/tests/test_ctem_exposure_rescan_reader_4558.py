# SPDX-License-Identifier: Apache-2.0

"""#4558: the exposure rescan reads OpenAEV coverage with the #4292 reader, never a removed helper."""

from __future__ import annotations

import ast
import importlib
import inspect
from typing import Any

import pytest

from app.integrations.providers.openaev import _common as aev
from app.services import ctem_exposure_rescan as rescan
from app.services import ctem_openaev_events as events

HOST = "web-01.example.com"
_REFUSED = "Error: OpenAEV authentication failed — the token may be expired or revoked."


class _Resp:
    def __init__(self, body: Any) -> None:
        self._body = body

    def json(self) -> Any:
        return self._body


def _openaev_body(method: str, path: str) -> Any:
    """An OpenAEV holding HOST as asset a-1, scanned by simulation sim-1 of recurring scenario S."""
    if method == "post" and path == "/api/endpoints/search":
        return {"content": [{"asset_id": "a-1", "asset_hostname": HOST, "asset_ips": ["10.0.0.5"]}]}
    if method == "post" and path == "/api/assets/a-1/injects/search":
        return {"content": [{"inject_title": "Nmap SYN port scan", "inject_exercise": "sim-1"}]}
    if method == "get" and path == "/api/exercises/sim-1":
        return {"exercise_id": "sim-1", "exercise_scenario": "S"}
    if method == "get" and path == "/api/scenarios/S":
        return {"scenario_id": "S", "scenario_recurrence": "0 0 3 * * *"}
    return None


def _serve(monkeypatch: pytest.MonkeyPatch, ids: list[str | None], refused: set[str]) -> list[tuple[Any, str, str]]:
    """Readers *ids*; the ones in *refused* get a 401, the others read :func:`_openaev_body`."""
    asked: list[tuple[Any, str, str]] = []

    async def _readers(integration_id: str) -> tuple[str, list[str | None]]:
        return "OpenAEV ctem", list(ids)

    async def _connection(integration_id: str, user_id: str | None) -> tuple[str, Any] | None:
        return ("https://aev.test", {"who": user_id})

    async def _api(
        base_url: str, headers: dict[str, Any], method: str, path: str, action: str, *, json: Any = None, **_: Any
    ) -> tuple[Any, str | None]:
        asked.append((headers["who"], method, path))
        if method == "post":
            assert isinstance(json, dict), "a search read carries its JSON body"
        if headers["who"] in refused:
            return None, _REFUSED
        return _Resp(_openaev_body(method, path)), None

    events._ACCEPTED_READER.clear()
    monkeypatch.setattr(events, "_readers", _readers)
    monkeypatch.setattr(events, "reader_connection", _connection)
    monkeypatch.setattr(aev, "_api", _api)
    return asked


@pytest.mark.asyncio
async def test_the_default_reader_finds_the_recurring_port_scan_covering_the_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#4558, #4563: the real reader (no reader stub), against a mocked OpenAEV HTTP layer only."""
    asked = _serve(monkeypatch, ["analyst"], set())
    assert await rescan.covering_scenarios(rescan._identity_reader, "i", HOST) == ["S"]
    assert ("analyst", "post", "/api/endpoints/search") in asked
    assert ("analyst", "get", "/api/scenarios/S") in asked


@pytest.mark.asyncio
async def test_a_refused_identity_hands_the_coverage_read_to_the_next_one(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _serve(monkeypatch, ["seed", "analyst"], {"seed"})
    assert await rescan.covering_scenarios(rescan._identity_reader, "i", HOST) == ["S"]
    assert asked[:2] == [("seed", "post", "/api/endpoints/search"), ("analyst", "post", "/api/endpoints/search")]
    # Every read the seed account was refused is made next by the analyst, on the same path.
    for at, (who, method, path) in enumerate(asked):
        if who == "seed":
            assert asked[at + 1] == ("analyst", method, path)
    assert events._ACCEPTED_READER["i"] == "analyst"


@pytest.mark.asyncio
async def test_a_not_found_reads_as_unread(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _gone(*_a: Any, **_k: Any) -> Any:
        return events.GONE

    monkeypatch.setattr(events, "_read_object", _gone)
    assert await rescan._identity_reader("i", "get", "/api/scenarios/S", None) is None


def test_every_deferred_import_of_the_rescan_resolves() -> None:
    """#4558: a function-level import of a removed name failed only at run time, swallowed as a warning."""
    tree = ast.parse(inspect.getsource(rescan))
    imports = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("app.")
    ]
    assert imports
    for node in imports:
        module = importlib.import_module(node.module)  # type: ignore[arg-type]
        for alias in node.names:
            assert hasattr(module, alias.name), f"{node.module}.{alias.name} does not exist"
