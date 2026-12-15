"""The raw ``odata_filter`` of the MDE list tools is checked before any call (#5427).

The machines, vulnerabilities, software and recommendations endpoints accept
only a fixed set of filterable properties and the comparison / logical
operators; anything else gets a bare 400 from Defender that names nothing. The
tools refuse such a filter without calling Defender, name the rejected part,
the allowed properties and operators and the alternative, and pass a valid
filter through unchanged.
"""

from __future__ import annotations

from typing import Any

import pytest
from app.integrations.providers import defender as df
from app.integrations.providers.defender import (_odata_filter_error,
                                                 build_tools)
from app.tools.base import CallableToolExecutor, ToolCall


class _StubResponse:
    def __init__(self, payload: dict[str, Any]):
        self._payload = payload

    def json(self) -> dict[str, Any]:
        return self._payload


class _Recorder:
    def __init__(self, rows: list[dict[str, Any]] | None = None):
        self.calls: list[dict[str, Any]] = []
        self.rows = rows or []

    async def __call__(self, _client, method, url, provider, op, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        return _StubResponse({"value": self.rows}), None


async def _token(*_a, **_k) -> str:
    return "dummy-token"


async def _run(monkeypatch, tool: str, arguments: dict[str, Any], rows=None):
    recorder = _Recorder(rows)
    monkeypatch.setattr(df, "safe_request", recorder)
    monkeypatch.setattr(df, "_get_token", _token)
    executor = CallableToolExecutor()
    build_tools(token="tenant||client||secret", executor=executor)
    result = await executor.execute_tool(ToolCall(id="c1", name=tool, arguments=arguments))
    return result, recorder


@pytest.mark.asyncio
async def test_contains_on_recommendations_is_refused_without_a_defender_call(monkeypatch):
    result, recorder = await _run(
        monkeypatch,
        "list_defender_security_recommendations",
        {"odata_filter": "contains(recommendationName,'JavaScript')"},
    )

    assert recorder.calls == []
    assert result.is_error
    assert "function 'contains()' is not supported" in result.content
    assert "property 'recommendationName' cannot be filtered on" in result.content
    assert "productName" in result.content and "severityScore" in result.content
    assert "eq, ne, gt, ge, lt, le, and, or" in result.content
    assert "name_contains" in result.content


@pytest.mark.asyncio
async def test_os_build_on_machines_is_named_with_the_device_info_pointer(monkeypatch):
    result, recorder = await _run(monkeypatch, "list_defender_machines", {"odata_filter": "osBuild eq 19045"})

    assert recorder.calls == []
    assert result.is_error
    assert "property 'osBuild' cannot be filtered on" in result.content
    assert "run_defender_hunting_query" in result.content
    assert "DeviceInfo" in result.content


@pytest.mark.asyncio
async def test_exploit_in_kit_on_vulnerabilities_is_named(monkeypatch):
    result, recorder = await _run(
        monkeypatch, "list_defender_vulnerabilities", {"odata_filter": "exploitInKit eq true"}
    )

    assert recorder.calls == []
    assert result.is_error
    assert "property 'exploitInKit' cannot be filtered on" in result.content
    assert "DeviceTvmSoftwareVulnerabilitiesKB" in result.content


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "expression"),
    [
        ("list_defender_vulnerabilities", "severity eq 'Critical'"),
        ("list_defender_vulnerabilities", "cvssV3 ge 8 and publishedOn gt 2024-01-01T00:00:00Z"),
        ("list_defender_machines", "healthStatus eq 'Active'"),
        ("list_defender_machines", "startswith(computerDnsName,'mymachine')"),
        ("list_defender_machines", "machineTags/any(t: t eq 'prod')"),
        ("list_defender_software", "vendor eq 'microsoft'"),
        ("list_defender_security_recommendations", "status eq 'Active' or severityScore ge 5"),
        ("list_defender_vulnerabilities", "severity eq 'High' and (cvssV3 ge 8 or cvssV3 le 2)"),
    ],
)
async def test_a_valid_filter_passes_through_unchanged(monkeypatch, tool, expression):
    result, recorder = await _run(monkeypatch, tool, {"odata_filter": expression})

    assert not result.is_error
    assert recorder.calls[0]["params"]["$filter"] == expression


def test_property_names_are_case_insensitive_and_quoted_values_are_not_names():
    assert _odata_filter_error("machines", "ComputerDnsName eq 'osBuild contains(x)'") is None
    assert _odata_filter_error("vulnerabilities", "name eq 'O''Brien'") is None


def test_and_or_before_a_parenthesised_group_are_operators_not_functions():
    assert _odata_filter_error("vulnerabilities", "severity eq 'High' and (cvssV3 ge 8 or cvssV3 le 2)") is None
    assert _odata_filter_error("machines", "(healthStatus eq 'Active') or(riskScore eq 'High')") is None
    refusal = _odata_filter_error("vulnerabilities", "severity eq 'High' and (exploitInKit eq true)")
    assert refusal is not None and "property 'exploitInKit' cannot be filtered on" in refusal
    assert "function 'and()'" not in refusal


def test_unsupported_operators_are_named():
    refusal = _odata_filter_error("software", "not (vendor eq 'microsoft')")
    assert refusal is not None and "operator 'not' is not supported" in refusal


@pytest.mark.asyncio
async def test_vulnerability_rows_print_the_exploit_flags_when_present(monkeypatch):
    rows = [
        {"id": "CVE-1", "severity": "High", "publicExploit": True, "exploitVerified": True, "exploitInKit": False},
        {"id": "CVE-2", "severity": "Low", "publicExploit": False},
    ]
    result, _ = await _run(monkeypatch, "list_defender_vulnerabilities", {}, rows=rows)

    assert not result.is_error
    first, _, second = result.content.partition("CVE-2")
    assert "Exploit verified: True" in first and "Exploit in kit: False" in first
    assert "Exploit verified" not in second and "Exploit in kit" not in second


@pytest.mark.asyncio
async def test_name_contains_filters_recommendations_after_paging(monkeypatch):
    rows = [
        {"id": "a", "recommendationName": "Block obfuscated JavaScript"},
        {"id": "b", "recommendationName": "Update Microsoft Edge"},
    ]
    result, recorder = await _run(
        monkeypatch, "list_defender_security_recommendations", {"name_contains": "javascript"}, rows=rows
    )

    assert not result.is_error
    assert "$filter" not in recorder.calls[0]["params"]
    assert "Block obfuscated JavaScript" in result.content
    assert "Update Microsoft Edge" not in result.content
