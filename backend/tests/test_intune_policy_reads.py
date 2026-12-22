"""Intune read tools for Administrative Templates, endpoint security intents and policy device status.

Each tool runs for real (``safe_request``, ``AutoRefreshClient``) against a
fake Microsoft Graph served through ``httpx.MockTransport``. The payloads keep
the shape Graph answers (recorded shape, data invented).
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from app.integrations.providers import intune
from app.integrations.providers.intune_management import SCOPE_CONFIGURATION_READ
from app.services.tool_classification import infer_tool_type
from app.tools.base import CallableToolExecutor, ToolCall

ADMX = "/beta/deviceManagement/groupPolicyConfigurations"
INTENTS = "/beta/deviceManagement/intents"
PROFILES = "/v1.0/deviceManagement/deviceConfigurations"
POLICY_REPORT = "/beta/deviceManagement/reports/getConfigurationPolicyDevicesReport"

NEW_READ_TOOLS = (
    "intune_list_admin_templates",
    "intune_get_admin_template",
    "intune_list_security_intents",
    "intune_get_security_intent",
    "intune_get_policy_device_status",
)

ADMX_PROFILE = {
    "id": "gp-1",
    "displayName": "Office hardening",
    "lastModifiedDateTime": "2026-12-01T10:00:00Z",
}

ADMX_VALUES = [
    {
        "id": "dv-1",
        "enabled": True,
        "definition": {
            "id": "def-1",
            "displayName": "Block macros from running in Office files from the Internet",
            "classType": "user",
            "categoryPath": "\\Microsoft Word 2016\\Word Options\\Security\\Trust Center",
        },
        "presentationValues": [],
    },
    {
        "id": "dv-2",
        "enabled": True,
        "definition": {
            "id": "def-2",
            "displayName": "Trusted Locations",
            "classType": "user",
            "categoryPath": "\\Office",
        },
        "presentationValues": [
            {
                "@odata.type": "#microsoft.graph.groupPolicyPresentationValueList",
                "values": [{"name": "path1", "value": "C:\\Trusted"}],
                "presentation": {"label": "Locations"},
            },
            {
                "@odata.type": "#microsoft.graph.groupPolicyPresentationValueBoolean",
                "value": False,
                "presentation": {"label": "Allow network locations"},
            },
        ],
    },
    {
        "id": "dv-3",
        "enabled": False,
        "definition": {"id": "def-3", "displayName": "VBA macro notification settings", "classType": "user"},
        "presentationValues": [],
    },
]

INTENT = {
    "id": "in-1",
    "displayName": "Defender ASR baseline",
    "templateId": "tpl-asr",
    "isAssigned": True,
    "lastModifiedDateTime": "2026-12-02T10:00:00Z",
}

INTENT_SETTINGS = [
    {
        "id": "s-1",
        "definitionId": "deviceConfiguration--defenderOfficeMacroCodeAllowWin32Imports",
        "valueJson": '"block"',
    },
    {
        "id": "s-2",
        "definitionId": "deviceConfiguration--deviceGuardEnableVirtualizationBasedSecurity",
        "valueJson": "true",
    },
]

PROFILE_STATES = [
    {
        "id": "st-1",
        "deviceDisplayName": "LAPT-0001",
        "userPrincipalName": "a@example.com",
        "status": "succeeded",
        "lastReportedDateTime": "2026-12-03T09:00:00Z",
    }
]

INTENT_STATES = [
    {
        "id": "is-1",
        "deviceId": "d-2",
        "deviceDisplayName": "LAPT-0002",
        "userName": "b@example.com",
        "state": "conflict",
        "lastReportedDateTime": "2026-12-03T10:00:00Z",
    }
]

POLICY_REPORT_ANSWER: dict[str, Any] = {
    "TotalRowCount": 3,
    "Schema": [
        {"Column": "DeviceName", "PropertyType": "String"},
        {"Column": "UPN", "PropertyType": "String"},
        {"Column": "ReportStatus", "PropertyType": "Int32"},
        {"Column": "ReportStatus_loc", "PropertyType": "String"},
        {"Column": "PspdpuLastModifiedTimeUtc", "PropertyType": "DateTime"},
        {"Column": "IntuneDeviceId", "PropertyType": "String"},
    ],
    "Values": [
        ["LAPT-0001", "a@example.com", 2, "Succeeded", "2026-12-03T09:00:00Z", "d-1"],
        ["LAPT-0002", "b@example.com", 5, "Error", "2026-12-03T09:30:00Z", "d-2"],
    ],
}


class FakeGraph:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.forbidden: set[str] = set()
        self.reports: list[Any] = []
        self.summary_status = 200

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        for prefix in self.forbidden:
            if path.startswith(prefix):
                return httpx.Response(403, json={"error": {"code": "Forbidden", "message": "Not authorized."}})
        if path == ADMX:
            return httpx.Response(200, json={"value": [ADMX_PROFILE]})
        if path == f"{ADMX}/gp-1":
            return httpx.Response(200, json=ADMX_PROFILE)
        if path == f"{ADMX}/gp-1/assignments":
            target = {"@odata.type": "#microsoft.graph.groupAssignmentTarget", "groupId": "g-1"}
            return httpx.Response(200, json={"value": [{"id": "a-1", "target": target}]})
        if path == f"{ADMX}/gp-1/definitionValues":
            if "$skiptoken" in request.url.params:
                return httpx.Response(200, json={"value": ADMX_VALUES[2:]})
            assert "presentationValues" in request.url.params.get("$expand", "")
            return httpx.Response(
                200,
                json={"value": ADMX_VALUES[:2], "@odata.nextLink": f"https://graph.microsoft.com{path}?$skiptoken=x"},
            )
        if path == INTENTS:
            return httpx.Response(200, json={"value": [INTENT]})
        if path == f"{INTENTS}/in-1":
            return httpx.Response(200, json=INTENT)
        if path == f"{INTENTS}/in-1/assignments":
            target = {"@odata.type": "#microsoft.graph.allDevicesAssignmentTarget"}
            return httpx.Response(200, json={"value": [{"id": "a-2", "target": target}]})
        if path == f"{INTENTS}/in-1/settings":
            return httpx.Response(200, json={"value": INTENT_SETTINGS})
        if path == f"{INTENTS}/in-1/deviceStates":
            return httpx.Response(200, json={"value": INTENT_STATES})
        if path == f"{INTENTS}/in-1/deviceStateSummary":
            return httpx.Response(200, json={"conflictCount": 1, "errorCount": 0, "notApplicableCount": 2})
        if path == f"{PROFILES}/cp-1/deviceStatuses":
            return httpx.Response(200, json={"value": PROFILE_STATES})
        if path == f"{PROFILES}/cp-1/deviceStatusOverview":
            if self.summary_status != 200:
                return httpx.Response(self.summary_status, json={"error": {"message": "Unavailable"}})
            return httpx.Response(200, json={"id": "x", "successCount": 1, "errorCount": 0, "conflictCount": 0})
        if path == POLICY_REPORT and request.method == "POST":
            body = json.loads(request.content)
            self.reports.append(body)
            return httpx.Response(200, json=POLICY_REPORT_ANSWER)
        return httpx.Response(404, json={"error": {"message": f"no route {request.method} {path}"}})


@pytest.fixture
def graph(monkeypatch: pytest.MonkeyPatch) -> FakeGraph:
    fake = FakeGraph()
    real_client = httpx.AsyncClient

    class _Client(real_client):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = httpx.MockTransport(fake)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    return fake


async def _call(tool: str, /, **arguments: Any) -> str:
    executor = CallableToolExecutor()
    intune.build_tools("tok", executor)
    result = await executor.execute_tool(ToolCall(id="c1", name=tool, arguments=arguments))
    return result.content


def test_the_new_tools_are_reads_so_a_read_only_binding_keeps_them() -> None:
    executor = CallableToolExecutor()
    names = {t.name for t in intune.build_tools("tok", executor)}
    for name in NEW_READ_TOOLS:
        assert name in names, name
        assert infer_tool_type(name) == "read", name


@pytest.mark.asyncio
async def test_admin_templates_are_listed_and_read_with_values(graph: FakeGraph) -> None:
    out = await _call("intune_list_admin_templates", name="office")
    assert "Office hardening (ID: gp-1)" in out, out

    out = await _call("intune_get_admin_template", template_id="gp-1")
    assert "Administrative Templates profile gp-1: Office hardening" in out, out
    assert "group g-1 (include)" in out
    assert "Configured settings: 3" in out
    assert "Block macros from running in Office files from the Internet = Enabled (user," in out
    assert "  Locations: path1=C:\\Trusted" in out
    assert "  Allow network locations: False" in out
    assert "VBA macro notification settings = Disabled" in out
    assert "[End of the settings.]" in out
    assert all(r.method == "GET" for r in graph.requests)


@pytest.mark.asyncio
async def test_admin_template_settings_are_paged_and_filtered(graph: FakeGraph) -> None:
    out = await _call("intune_get_admin_template", template_id="gp-1", limit=1)
    assert "Settings 1-1 of 3:" in out, out
    assert "[2 more settings: intune_get_admin_template(template_id='gp-1', offset=1)]" in out

    out = await _call("intune_get_admin_template", template_id="gp-1", setting_filter="macro", limit=1)
    assert "Settings matching 'macro': 2" in out, out
    assert "offset=1, setting_filter='macro')]" in out


@pytest.mark.asyncio
async def test_security_intents_are_listed_and_read(graph: FakeGraph) -> None:
    out = await _call("intune_list_security_intents")
    assert "Defender ASR baseline (ID: in-1) — template tpl-asr, assigned" in out, out

    out = await _call("intune_get_security_intent", intent_id="in-1")
    assert "Endpoint security policy in-1: Defender ASR baseline" in out, out
    assert "template tpl-asr, modified" in out
    assert "• all devices" in out
    assert 'deviceConfiguration--defenderOfficeMacroCodeAllowWin32Imports = "block"' in out
    assert "deviceConfiguration--deviceGuardEnableVirtualizationBasedSecurity = true" in out


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "base_type"),
    [
        ("settings_catalog", "DeviceManagementConfigurationPolicy"),
        ("admin_template", "DeviceConfigurationAdmxPolicy"),
    ],
)
async def test_policy_device_status_reads_the_reports_api(graph: FakeGraph, kind: str, base_type: str) -> None:
    out = await _call("intune_get_policy_device_status", kind=kind, policy_id="p-1", top=2)
    body = {
        "select": ["DeviceName", "IntuneDeviceId", "UPN", "ReportStatus", "PspdpuLastModifiedTimeUtc"],
        "filter": f"(PolicyBaseTypeName eq '{base_type}') and (PolicyId eq 'p-1')",
        "orderBy": [],
        "top": 2,
        "skip": 0,
    }
    assert graph.reports == [body]
    assert "Statuses on this page: Succeeded 1, Error 1" in out, out
    assert "Device status (devices 1-2 of 3):" in out
    assert "• LAPT-0002 (ID: d-2) — Error, user b@example.com, last report 2026-12-03T09:30:00Z" in out
    assert "More results: call again with skip=2" in out

    await _call("intune_get_policy_device_status", kind=kind, policy_id="p-1", top=2, skip=2)
    assert graph.reports[1] == {**body, "skip": 2}


@pytest.mark.asyncio
async def test_profile_and_intent_device_status_with_summary(graph: FakeGraph) -> None:
    out = await _call("intune_get_policy_device_status", kind="config_profile", policy_id="cp-1")
    assert out.startswith("Summary: success 1, error 0, conflict 0"), out
    assert "• LAPT-0001 (ID: st-1) — succeeded, user a@example.com" in out

    out = await _call("intune_get_policy_device_status", kind="intent", policy_id="in-1")
    assert out.startswith("Summary: conflict 1, error 0, not applicable 2"), out
    assert "• LAPT-0002 (ID: d-2) — conflict, user b@example.com" in out


@pytest.mark.asyncio
async def test_a_failed_summary_never_hides_the_rows(graph: FakeGraph) -> None:
    graph.summary_status = 500
    out = await _call("intune_get_policy_device_status", kind="config_profile", policy_id="cp-1")
    assert out.startswith("Summary unavailable:"), out
    assert "LAPT-0001" in out


@pytest.mark.asyncio
async def test_missing_read_permission_names_the_scope(graph: FakeGraph) -> None:
    graph.forbidden.add(INTENTS)
    out = await _call("intune_list_security_intents")
    assert out.startswith(f"Error: Microsoft Intune admin consent required for scope {SCOPE_CONFIGURATION_READ}"), out
    out = await _call("intune_get_admin_template", template_id="gp-1")
    assert not out.startswith("Error"), out
    graph.forbidden.add(ADMX)
    out = await _call("intune_get_admin_template", template_id="gp-1")
    assert SCOPE_CONFIGURATION_READ in out, out


@pytest.mark.asyncio
async def test_bad_arguments_never_reach_graph(graph: FakeGraph) -> None:
    out = await _call("intune_get_policy_device_status", kind="mobile_app", policy_id="p-1")
    assert out.startswith("Error: kind must be one of settings_catalog, admin_template, config_profile, intent"), out
    out = await _call("intune_get_security_intent", intent_id="../users")
    assert out.startswith("Error: intent_id must be"), out
    out = await _call(
        "intune_get_policy_device_status", kind="intent", policy_id="in-1", next_link="https://evil.example.com/x"
    )
    assert out.startswith("Error: next_link must be a page link"), out
    assert not graph.requests
