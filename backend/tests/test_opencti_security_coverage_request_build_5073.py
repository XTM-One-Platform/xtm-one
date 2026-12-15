"""#5073: the fallback scenario of a coverage that built none is OpenAEV's own build from that coverage.

A scenario built by hand is never linked to the OpenCTI security coverage (OpenAEV sets the link only
when it builds from the coverage), so its results never flow back. ``manage_opencti_security_coverage``
``request_build`` sends the live coverage to its enrichment connectors again instead:

- the binding path: the coverage is read, the Security-Coverage enrichment connectors listed, and
  ``askEnrichments`` sent on the coverage with every connector id;
- idempotence: a coverage that already shows its scenario link is never sent again, so a re-send
  never builds a second scenario;
- refusals: in a draft, with no connector, with no coverage id, and with a periodicity while the
  validation gate waits;
- the capability pre-check and the orchestrator persona match what the tool does.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import app.integrations.providers.opencti.security_coverage as sc_mod
import pytest
from app.integrations.providers.opencti.capabilities import \
    required_capabilities
from app.tools.base import CallableToolExecutor, ToolCall

TOOL = "manage_opencti_security_coverage"
_COVERAGE = "c0ffee00-0000-4000-8000-000000000001"


class _Recorder:
    def __init__(self, answers: dict[str, dict[str, Any]]) -> None:
        self.answers = answers
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __call__(
        self, _client: Any, _base_url: str, _headers: Any, query: str, variables: dict[str, Any] | None = None, **_: Any
    ) -> tuple[dict[str, Any], None]:
        operation = query.split("(")[0].split()[-1]
        self.calls.append((operation, variables or {}))
        return self.answers.get(operation, {}), None


def _build(
    monkeypatch: pytest.MonkeyPatch,
    answers: dict[str, dict[str, Any]],
    *,
    headers: dict[str, str] | None = None,
    gate: str = "",
) -> tuple[CallableToolExecutor, _Recorder]:
    recorder = _Recorder(answers)

    @contextlib.asynccontextmanager
    async def _client(*_args: Any, **_kwargs: Any) -> AsyncIterator[None]:
        yield None

    monkeypatch.setattr(sc_mod, "_client", _client)
    monkeypatch.setattr(sc_mod, "_graphql", recorder)
    executor = CallableToolExecutor()
    sc_mod.register("https://demo.opencti.io", headers or {}, executor, waiting_validation_gate=gate)
    return executor, recorder


async def _run(executor: CallableToolExecutor, **arguments: Any) -> str:
    result = await executor.execute_tool(ToolCall(id="call-1", name=TOOL, arguments=arguments))
    return result.content


def _state(**fields: Any) -> dict[str, Any]:
    coverage = {"id": _COVERAGE, "name": "APT29 package", "periodicity": None, "auto_enrichment_disable": False}
    coverage.update(fields)
    return {"SecurityCoverageBuildState": {"securityCoverage": coverage}}


_CONNECTORS = {"SecurityCoverageConnectors": {"enrichmentConnectors": [{"id": "conn-a", "name": "OpenAEV"}]}}


async def test_request_build_sends_the_coverage_to_every_coverage_connector(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = {
        **_state(),
        "SecurityCoverageConnectors": {
            "enrichmentConnectors": [{"id": "conn-a", "name": "OpenAEV"}, {"id": "conn-b", "name": "OpenAEV EU"}]
        },
    }
    executor, rec = _build(monkeypatch, answers)
    content = await _run(executor, action="request_build", coverage_id=_COVERAGE)
    assert [c[0] for c in rec.calls] == [
        "SecurityCoverageBuildState",
        "SecurityCoverageConnectors",
        "SecurityCoverageAskEnrichments",
    ]
    assert rec.calls[1][1] == {"type": "Security-Coverage"}
    assert rec.calls[2][1] == {"id": _COVERAGE, "connectorIds": ["conn-a", "conn-b"]}
    assert "Asked OpenAEV, OpenAEV EU to build the scenario" in content
    assert "never build one by hand" in content


async def test_request_build_says_the_auto_enrichment_stays_off(monkeypatch: pytest.MonkeyPatch) -> None:
    executor, rec = _build(monkeypatch, {**_state(auto_enrichment_disable=True), **_CONNECTORS})
    content = await _run(executor, action="request_build", coverage_id=_COVERAGE)
    assert rec.calls[-1][0] == "SecurityCoverageAskEnrichments"
    assert "auto enrichment stays off" in content


async def test_a_coverage_that_already_has_its_scenario_is_never_sent_again(monkeypatch: pytest.MonkeyPatch) -> None:
    uri = "https://openaev.example/admin/scenarios/5b1d2c3e-0000-4000-8000-000000000002"
    executor, rec = _build(monkeypatch, {**_state(external_uri=uri), **_CONNECTORS})
    first = await _run(executor, action="request_build", coverage_id=_COVERAGE)
    second = await _run(executor, action="request_build", coverage_id=_COVERAGE)
    assert [c[0] for c in rec.calls] == ["SecurityCoverageBuildState", "SecurityCoverageBuildState"]
    for content in (first, second):
        assert uri in content
        assert "Nothing was sent" in content


async def test_request_build_is_refused_in_a_draft(monkeypatch: pytest.MonkeyPatch) -> None:
    executor, rec = _build(monkeypatch, {**_state(), **_CONNECTORS}, headers={"opencti-draft-id": "draft-1"})
    content = await _run(executor, action="request_build", coverage_id=_COVERAGE)
    assert content.startswith("Error: refused: OpenCTI draft draft-1")
    assert rec.calls == []


async def test_request_build_is_refused_with_a_periodicity_while_the_gate_waits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executor, rec = _build(
        monkeypatch, {**_state(periodicity="P1D"), **_CONNECTORS}, gate="ctem.validation.non_readonly"
    )
    content = await _run(executor, action="request_build", coverage_id=_COVERAGE)
    assert "validation gate ctem.validation.non_readonly waits" in content
    assert [c[0] for c in rec.calls] == ["SecurityCoverageBuildState"]


async def test_a_periodicity_is_sent_when_no_gate_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    executor, rec = _build(monkeypatch, {**_state(periodicity="P1D"), **_CONNECTORS})
    await _run(executor, action="request_build", coverage_id=_COVERAGE)
    assert rec.calls[-1][0] == "SecurityCoverageAskEnrichments"


async def test_request_build_without_a_connector_sends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    executor, rec = _build(monkeypatch, {**_state(), "SecurityCoverageConnectors": {"enrichmentConnectors": []}})
    content = await _run(executor, action="request_build", coverage_id=_COVERAGE)
    assert "no enrichment connector" in content
    assert "SecurityCoverageAskEnrichments" not in [c[0] for c in rec.calls]


async def test_request_build_on_an_unknown_coverage_sends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    executor, rec = _build(monkeypatch, {"SecurityCoverageBuildState": {"securityCoverage": None}})
    content = await _run(executor, action="request_build", coverage_id=_COVERAGE)
    assert content == f"Error: security coverage {_COVERAGE} not found; nothing was sent."
    assert len(rec.calls) == 1


async def test_request_build_needs_a_coverage_id(monkeypatch: pytest.MonkeyPatch) -> None:
    executor, rec = _build(monkeypatch, {})
    assert "coverage_id is required for action 'request_build'" in await _run(executor, action="request_build")
    assert rec.calls == []


def test_the_schema_offers_request_build() -> None:
    executor = CallableToolExecutor()
    (tool,) = sc_mod.register("https://demo.opencti.io", {}, executor)
    assert "request_build" in tool.input_schema["properties"]["action"]["enum"]
    assert "request_build" in tool.description


def test_request_build_needs_the_enrichment_capability() -> None:
    needed = required_capabilities(TOOL, {"action": "request_build", "coverage_id": _COVERAGE})
    assert "KNOWLEDGE_KNENRICHMENT" in str(needed)


def test_the_orchestrator_never_asks_for_a_scenario_no_tool_can_link() -> None:
    from app.agents import builtin_agents as ba

    persona = Path(ba.__file__).parent / "seed_data" / "agent_persona" / "ctem-threat-response-orchestrator.md"
    text = persona.read_text(encoding="utf-8")
    assert "never build one by hand" in text
    assert "`request_build`" in text
    assert "you build one yourself" not in text
