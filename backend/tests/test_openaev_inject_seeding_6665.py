# SPDX-License-Identifier: Apache-2.0
"""#6665: an inject created with a content and no expectations stores the contract's predefined ones.

OpenAEV seeds a contract's defaults only on an inject whose WHOLE content is empty, so with any other key in
the content the create tools write the predefined set themselves, and the answer says what is stored. One test
per case of the issue, on both create tools, plus ``replace`` and the results read of a finished run.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.integrations.providers.openaev import _common, build_tools, injects, simulations
from app.integrations.providers.openaev import expectation_coverage as cov
from app.integrations.providers.openaev.simulations import inject_decides
from app.tools.base import CallableToolExecutor, ToolCall
from tests.test_openaev_inject_expectations import (
    EMAIL_CONTRACT,
    NUCLEI_CVE_CONTRACT,
    TCP_SCAN_PREDEFINED,
    _content,
    _expectation,
    _install,
    _Recorder,
    _types,
)
from tests.test_openaev_inject_replace_3075 import FORK_CONTRACT, STORED, _Api, _Resp

CONTENT = json.dumps({"ports": "22,443", "timing_template": "T3"})
EVERY_PLATFORM = ["EDR", "XDR", "NDR", "SIEM"]
VULNERABILITY_ONLY = [_expectation("DETECTION"), _expectation("VULNERABILITY", predefined=True)]
MANUAL_ONLY = [_expectation("MANUAL", predefined=True)]
PORT_SCAN = ["DETECTION", "PREVENTION", "LOGGING"]

TOOLS = ["add_openaev_inject_to_scenario", "manage_openaev_inject"]


async def _create(executor: CallableToolExecutor, tool: str, content: str = CONTENT) -> str:
    args: dict[str, Any] = {"title": "Step", "injector_contract_id": "c1"}
    if content:
        args["content"] = content
    if tool == "manage_openaev_inject":
        args |= {"action": "create", "scope": "scenario", "parent_id": "s1"}
    else:
        args["scenario_id"] = "s1"
    result = await executor.execute_tool(ToolCall(id="c", name=tool, arguments=args))
    assert not result.is_error, result.content
    return result.content


def _served(recorder: _Recorder) -> None:
    """Every platform registered, each with a collector that answers every type."""
    recorder.security_platform_types = EVERY_PLATFORM
    recorder.platforms_with_collectors = [
        {"asset_id": f"p-{t}", "security_platform_type": t, "security_platform_collectors": ["col"]}
        for t in EVERY_PLATFORM
    ]
    recorder.collectors = [
        {"collector_id": "col", "collector_supported_expectation_types": ["DETECTION", "PREVENTION", "LOGGING"]}
    ]


@pytest.mark.parametrize("tool", TOOLS)
@pytest.mark.parametrize(
    ("contract", "stored"),
    [
        (TCP_SCAN_PREDEFINED, PORT_SCAN),
        (NUCLEI_CVE_CONTRACT, ["DETECTION", "PREVENTION", "VULNERABILITY"]),
        (VULNERABILITY_ONLY, ["VULNERABILITY"]),
        (MANUAL_ONLY, ["MANUAL"]),
    ],
    ids=["port-scan", "vulnerability-scan", "vulnerability-only", "manual-only"],
)
async def test_every_platform_registered_stores_the_whole_set(
    monkeypatch: pytest.MonkeyPatch, tool: str, contract: list[Any], stored: list[str]
) -> None:
    recorder, executor = _install(monkeypatch)
    recorder.available_expectations = contract
    _served(recorder)
    out = await _create(executor, tool)
    written = _content(recorder)
    assert _types(written["expectations"]) == stored
    assert written["ports"] == "22,443"
    assert f"Expectations stored: {', '.join(stored)}." in out
    assert inject_decides({"inject_content": written})


@pytest.mark.parametrize("tool", TOOLS)
async def test_nothing_measurable_stores_the_whole_set(monkeypatch: pytest.MonkeyPatch, tool: str) -> None:
    recorder, executor = _install(monkeypatch)
    recorder.available_expectations = TCP_SCAN_PREDEFINED
    recorder.security_platform_types = ["EDR"]
    out = await _create(executor, tool)
    written = _content(recorder)
    assert _types(written["expectations"]) == PORT_SCAN
    assert "cannot be met (kept" in out
    assert "Expectations stored: DETECTION, PREVENTION, LOGGING." in out
    # The approved step runs at the case launch.
    assert inject_decides({"inject_content": written})


@pytest.mark.parametrize("tool", TOOLS)
async def test_unreadable_platforms_store_the_whole_set_and_say_so(monkeypatch: pytest.MonkeyPatch, tool: str) -> None:
    recorder, executor = _install(monkeypatch)
    recorder.available_expectations = NUCLEI_CVE_CONTRACT
    out = await _create(executor, tool)
    assert _types(_content(recorder)["expectations"]) == ["DETECTION", "PREVENTION", "VULNERABILITY"]
    assert "security platforms of this OpenAEV could not be read" in out


@pytest.mark.parametrize("tool", TOOLS)
async def test_an_unreadable_contract_is_never_silent(monkeypatch: pytest.MonkeyPatch, tool: str) -> None:
    recorder, executor = _install(monkeypatch)
    recorder.contract_error = "OpenAEV error (HTTP 503): Service Unavailable"
    out = await _create(executor, tool)
    assert "expectations" not in _content(recorder)
    assert "No expectation stored: the injector contract could not be read" in out
    assert cov.NO_EXPECTATION_COST in out


@pytest.mark.parametrize("tool", TOOLS)
@pytest.mark.parametrize("contract", [[], EMAIL_CONTRACT], ids=["offers-none", "offers-manual"])
async def test_a_contract_that_predefines_none_gets_none_and_says_so(
    monkeypatch: pytest.MonkeyPatch, tool: str, contract: list[Any]
) -> None:
    recorder, executor = _install(monkeypatch)
    recorder.available_expectations = contract
    out = await _create(executor, tool)
    assert "expectations" not in _content(recorder)
    assert "this injector contract predefines none" in out
    assert cov.NO_EXPECTATION_COST in out


@pytest.mark.parametrize("tool", TOOLS)
async def test_an_empty_content_is_left_to_openaev(monkeypatch: pytest.MonkeyPatch, tool: str) -> None:
    # A written key would suppress the other default fields OpenAEV seeds on an empty content.
    recorder, executor = _install(monkeypatch)
    recorder.available_expectations = VULNERABILITY_ONLY
    await _create(executor, tool, content="")
    assert "expectations" not in (recorder.bodies[-1].get("inject_content") or {})


async def _replace(monkeypatch: pytest.MonkeyPatch, content: dict[str, Any]) -> tuple[dict[str, Any], str]:
    contract = {
        **FORK_CONTRACT,
        "injector_contract_content": json.dumps(
            {"fields": [{"key": "obfuscator"}, {"key": "expectations", "availableExpectations": VULNERABILITY_ONLY}]}
        ),
    }
    api = _Api()

    async def served(base_url: str, headers: Any, method: str, path: str, action: str, **kw: Any) -> Any:
        if method == "get" and path == "/api/scenarios/s1/injects/i1":
            return _Resp({**STORED, "inject_content": content}), None
        if method == "get" and path == "/api/injector_contracts/c-fork":
            return _Resp(contract), None
        return await api(base_url, headers, method, path, action, **kw)

    monkeypatch.setattr(injects, "_api", served)
    out = await injects.replace_inject(
        "https://aev", {}, "/api/scenarios/s1", "i1", {"inject_injector_contract": "c-fork"}
    )
    return api.of("post", "/api/scenarios/s1/injects")[0]["json"]["inject_content"], out


async def test_replace_of_an_inject_without_expectations_writes_the_new_contracts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    content, out = await _replace(monkeypatch, {"obfuscator": "plain"})
    assert content["obfuscator"] == "plain"
    assert _types(content["expectations"]) == ["VULNERABILITY"]
    assert "Expectations stored: VULNERABILITY." in out


async def test_replace_keeps_a_list_a_person_emptied_and_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    content, out = await _replace(monkeypatch, {"obfuscator": "plain", "expectations": []})
    assert content["expectations"] == []
    assert cov.NO_EXPECTATION_COST in out


# ── The results of a run: an expectation nothing registered can score proves nothing ──


def _step(title: str, *expectations: dict[str, Any]) -> dict[str, Any]:
    return {"inject_id": title, "inject_title": title, "inject_content": {"expectations": list(expectations)}}


def test_reads_findings_only() -> None:
    scan = _step("Port scan", *TCP_SCAN_PREDEFINED)
    assert cov.reads_findings_only(scan, {"EDR"})
    assert not cov.reads_findings_only(scan, {"SIEM"})
    # One answerable expectation beside them: the step is judged as before (#6171).
    assert not cov.reads_findings_only(_step("Scan", *NUCLEI_CVE_CONTRACT), {"EDR"})
    # No scope is any platform: a silent collector is a fault, not an unmeasurable control.
    assert not cov.reads_findings_only(_step("Scan", _expectation("DETECTION")), {"EDR"})
    # No security platform at all is a fault of the whole run (#5302).
    assert not cov.reads_findings_only(scan, set())
    assert not cov.reads_findings_only(_step("None"), {"EDR"})


@pytest.mark.parametrize(
    ("registered", "said"), [(["EDR"], True), (EVERY_PLATFORM, False), (None, False)], ids=["edr", "all", "unread"]
)
async def test_the_results_say_which_expectations_prove_nothing(
    monkeypatch: pytest.MonkeyPatch, registered: list[str] | None, said: bool
) -> None:
    async def api(_base: str, _headers: Any, _method: str, path: str, _action: str, **_kw: Any) -> Any:
        if path == "/api/exercises/x-1/injects":
            return _Resp([_step("Port scan", *TCP_SCAN_PREDEFINED)]), None
        if path == "/api/security_platforms/search":
            if registered is None:
                return None, "HTTP 503"
            return _Resp({"content": [{"security_platform_type": t} for t in registered]}), None
        return _Resp(
            [{"type": "DETECTION", "avgResult": "FAILED", "distribution": [{"id": "FAILED", "value": 1}]}]
        ), None

    monkeypatch.setattr(simulations, "_api", api)
    executor = CallableToolExecutor()
    build_tools("https://aev||t", executor)
    result = await executor.execute_tool(
        ToolCall(id="r", name="manage_openaev_simulation", arguments={"action": "results", "exercise_id": "x-1"})
    )
    assert ("Not measurable on this OpenAEV: Port scan" in result.content) is said
    assert ("never a failed validation, a proven exposure or a detection gap" in result.content) is said


async def test_an_unreadable_inject_list_adds_nothing_to_the_results() -> None:
    async def api(*_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("down")

    assert await cov.unmeasurable_results_line(api, "https://aev", {}, "x-1") == ""


async def test_a_gap_reads_which_controls_nothing_can_score(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import database
    from app.services.ctem.cases import validation_state
    from app.services.ctem.core import product_credentials
    from app.services.ctem.validation import validation_healthcheck as healthcheck
    from app.services.ctem.validation import validation_window as window

    class _Session:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *_exc: object) -> None:
            return None

    async def _creds(*_a: Any, **_kw: Any) -> tuple[str, dict[str, str]]:
        return "https://aev", {}

    async def _scoped(*_a: Any) -> None:
        return None

    class _Full(_Resp):
        content = b"{}"

    async def api(_base: str, _headers: Any, _method: str, path: str, _action: str, **_kw: Any) -> Any:
        if path == "/api/security_platforms/search":
            return _Full({"content": [{"security_platform_type": "EDR"}]}), None
        assert path == "/api/injects/i-1"
        return _Full(_step("Scan", *NUCLEI_CVE_CONTRACT)), None

    monkeypatch.setattr(database, "async_session", _Session)
    monkeypatch.setattr(product_credentials, "user_creds", _creds)
    monkeypatch.setattr(healthcheck, "_scope_like_the_tools", _scoped)
    monkeypatch.setattr(_common, "_api", api)
    assert await window.control_measurability("u-1", "i-1") == (set(), set())  # off in the unit suite
    monkeypatch.setattr(validation_state, "ACTIVE", True)
    assert await window.control_measurability("u-1", "i-1") == ({"vulnerability"}, {"detection", "prevention"})
