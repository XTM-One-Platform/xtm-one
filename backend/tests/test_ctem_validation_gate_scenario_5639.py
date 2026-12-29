# SPDX-License-Identifier: Apache-2.0
"""#5639: a validation gate card reads the scenario the gate re-tests, not the case's newest scenario.

On a merged multi-threat case each threat's coverage records a ``scenario`` event; the newest may be
another threat's. Pinned without a database and without OpenAEV:
- a payload naming S1 (older) on a case whose newest scenario is S2: links, partial figures and the
  healthcheck read S1 and S1's threat package, and one line says the gate re-tests S1, not S2;
- a payload naming no scenario (a gate filed before #5639): unchanged, S2, no mismatch line;
- a one-scenario case: unchanged, and the filing records its scenario id on the payload;
- a payload naming an id the case never recorded falls back to the newest scenario.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.core import card_leads
from app.services.ctem.validation import scenario_ask
from app.services.ctem.validation import validation_healthcheck as healthcheck
from app.services.ctem.validation import validation_scenario as scenario_mod

_NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
_S1 = "11111111-1111-4111-8111-111111111111"
_S2 = "22222222-2222-4222-8222-222222222222"

_ASK: dict[str, Any] = {
    "question": "Launch the re-test of threat A?",
    "context": "Re-run of scenario S1 with its approved injects.",
    "options": [
        {"key": "A", "label": "Launch on the case's own assets", "effect": "Runs on 4 assets."},
        {"key": "B", "label": "Do not run", "effect": "Nothing runs."},
    ],
    "recommendation": "A",
}


def _scenario(scenario_id: str, name: str, figures: str, hours_ago: int) -> SimpleNamespace:
    return SimpleNamespace(
        kind="scenario",
        at=_NOW - timedelta(hours=hours_ago),
        from_value=figures,
        to_value=scenario_id,
        reason=name,
        evidence=f"https://aev.example.com/admin/scenarios/{scenario_id}",
    )


def _package(grouping: str, name: str, hours_ago: int) -> SimpleNamespace:
    return SimpleNamespace(
        kind="threat_package",
        at=_NOW - timedelta(hours=hours_ago),
        from_value=f"cov-{grouping}",
        to_value=grouping,
        reason=name,
        evidence=f"https://cti.example.com/dashboard/analyses/groupings/{grouping}",
    )


_MERGED = [
    _package("pkg-a", "Threat A", 10),
    _scenario(_S1, "Scenario S1", "12/17", 9),
    _package("pkg-c", "Threat C", 3),
    _scenario(_S2, "Scenario S2", "13/18", 2),
]


class _Db:
    def __init__(self, case: Any) -> None:
        self.case = case

    async def get(self, _model: Any, _id: Any) -> Any:
        return self.case


async def _gate(monkeypatch: pytest.MonkeyPatch, events: list[Any], payload: Any) -> tuple[Any, list[object]]:
    from app.services.ctem.scoping import case_history

    case = SimpleNamespace(id=uuid.uuid4(), validations=[], remediation_kind=None)
    read: list[object] = []

    async def _events_of(_db: Any, ids: list[Any]) -> dict[Any, list[Any]]:
        return {ids[0]: list(events)}

    async def _errors(_db: Any, _user: object, scenario_id: object) -> list[str]:
        read.append(scenario_id)
        return []

    monkeypatch.setattr(case_history, "events_of", _events_of)
    monkeypatch.setattr(healthcheck, "scenario_errors", _errors)
    out = await scenario_ask.complete_gate_ask(
        _Db(case),  # type: ignore[arg-type]
        f"ctem:validation:{case.id}",
        _ASK,
        payload=payload,
        user_id="u-1",
    )
    return out, read


def _links(out: Any) -> list[str]:
    return [str(link["label"]) for link in out.get("links") or []]


def _context(out: Any) -> str:
    return str(out.get("context_full") or out.get("context") or "")


async def test_a_gate_naming_the_older_scenario_reads_it_and_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    out, read = await _gate(monkeypatch, _MERGED, {"validation_scenario_id": _S1, "approved_inject_ids": ["i1"]})
    assert _links(out) == ["Scenario: Scenario S1", "Threat package: Threat A"]
    context = _context(out)
    assert "12 of 17 techniques are playable" in context
    assert "13 of 18" not in context
    assert read == [_S1]
    assert "This gate re-tests Scenario S1, not the case's latest scenario Scenario S2." in context
    # Idempotent: a re-completed card keeps one mismatch line.
    again, _ = await _gate(monkeypatch, _MERGED, {"validation_scenario_id": _S1})
    assert _context(again).count(card_leads.OTHER_SCENARIO_LEAD) == 1


async def test_a_gate_naming_no_scenario_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    out, read = await _gate(monkeypatch, _MERGED, {"approved_inject_ids": ["i1"]})
    assert _links(out) == ["Scenario: Scenario S2", "Threat package: Threat C"]
    assert "13 of 18 techniques are playable" in _context(out)
    assert read == [_S2]
    assert card_leads.OTHER_SCENARIO_LEAD not in _context(out)


async def test_a_gate_naming_the_newest_or_an_unknown_scenario_has_no_mismatch_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for named in (_S2, str(uuid.uuid4())):
        out, read = await _gate(monkeypatch, _MERGED, {"validation_scenario_id": named})
        assert read == [_S2]
        assert card_leads.OTHER_SCENARIO_LEAD not in _context(out)


async def test_a_one_scenario_case_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    events = [_package("pkg-a", "Threat A", 10), _scenario(_S1, "Scenario S1", "12/17", 9)]
    plain, read_plain = await _gate(monkeypatch, events, None)
    named, read_named = await _gate(monkeypatch, events, {"validation_scenario_id": _S1})
    assert plain == named
    assert read_plain == read_named == [_S1]
    assert _links(plain) == ["Scenario: Scenario S1", "Threat package: Threat A"]


def test_gate_scenario_reads_the_payload_id() -> None:
    assert scenario_mod.gate_scenario_id({"validation_scenario_id": f" {_S1} "}) == _S1
    assert scenario_mod.gate_scenario_id({"validation_scenario_id": 3}) is None
    assert scenario_mod.gate_scenario_id(None) is None
    found, latest = scenario_mod.gate_scenario(_MERGED, {"validation_scenario_id": _S1.upper()})
    assert (found or {})["scenario_id"] == _S1 and (latest or {})["scenario_id"] == _S2


async def test_the_filing_records_the_scenario_of_a_one_scenario_case(monkeypatch: pytest.MonkeyPatch) -> None:
    case_id = uuid.uuid4()
    events_by_case = {"one": [_scenario(_S1, "Scenario S1", "12/17", 9)], "merged": _MERGED}
    current = {"events": events_by_case["one"]}
    paths: list[str] = []

    class _Resp:
        content = b"[]"

        def json(self) -> Any:
            return [{"inject_id": "a", "inject_enabled": True}]

    async def events_of(_db: Any, ids: list[Any]) -> dict[Any, list[Any]]:
        return {case_id: current["events"]}

    async def creds(_db: Any, _user: str, _provider: str, *, release: bool = True) -> Any:
        return "https://demo.openaev.io", {}

    async def api(_base: str, _headers: Any, _method: str, path: str, _action: str, **_kw: Any) -> Any:
        paths.append(path)
        return _Resp(), None

    from app.integrations.providers.openaev import _common
    from app.services.ctem.core import product_credentials
    from app.services.ctem.scoping import case_history

    monkeypatch.setattr(case_history, "events_of", events_of)
    monkeypatch.setattr(product_credentials, "user_creds", creds)
    monkeypatch.setattr(_common, "_api", api)
    key = f"ctem:validation:{case_id}"
    filed = await scenario_mod.with_filed_activations(None, key, {}, "u1")  # type: ignore[arg-type]
    assert filed["validation_scenario_id"] == _S1
    # A merged case: the platform never guesses which scenario the agent meant; the named one is read.
    current["events"] = events_by_case["merged"]
    filed = await scenario_mod.with_filed_activations(None, key, {}, "u1")  # type: ignore[arg-type]
    assert "validation_scenario_id" not in filed
    filed = await scenario_mod.with_filed_activations(None, key, {"validation_scenario_id": _S1}, "u1")  # type: ignore[arg-type]
    assert paths[-1] == f"/api/scenarios/{_S1}/injects"


def test_the_retest_prompts_ask_for_the_scenario_id() -> None:
    from pathlib import Path

    from app.agents import builtin_agents

    source = Path(builtin_agents.__file__).read_text(encoding="utf-8")
    assert source.count("with the scenario id as validation_scenario_id") == 2
