# SPDX-License-Identifier: Apache-2.0

"""The HubSpot workflow tools against mocked HubSpot answers."""

from __future__ import annotations

import copy
import json
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from app.integrations.providers import hubspot
from app.integrations.providers.hubspot_activity import TOOL_SCOPES
from app.integrations.providers.hubspot_definition import DefinitionChangeError
from app.integrations.providers.hubspot_workflow_model import (
    apply_operations,
    connection_warnings,
    flow_problems,
    mask_flow,
    new_flow,
)
from app.integrations.providers.hubspot_workflow_text import Names, describe_flow, references, uses
from app.integrations.providers.hubspot_workflows import changes_text, flow_id_of
from app.tools.base import CallableToolExecutor, ToolDefinition, ToolResult
from app.tools.effects import Effects
from tests.integration_file_fakes import RecordingPersist, call, fake_api, file_context_with

_WRITES = {
    "create_hubspot_workflow": Effects.ADDS,
    "update_hubspot_workflow": Effects.CHANGES,
    "set_hubspot_workflow_status": Effects.CHANGES,
    "delete_hubspot_workflow": Effects.DELETES,
    "set_hubspot_workflow_enrollment": Effects.CHANGES,
}
_READS = {
    "list_hubspot_workflows",
    "get_hubspot_workflow",
    "list_hubspot_workflow_action_types",
    "get_hubspot_workflow_performance",
}
_HIDDEN = (
    "Flow must be accessible via external APIs and contain no sensitive properties unless appropriate sensitive "
    "data scopes are provided"
)


def _edge(action_id: str, kind: str = "STANDARD") -> dict[str, str]:
    return {"edgeType": kind, "nextActionId": action_id}


def _single(action_id: str, type_id: str, fields: dict[str, Any], following: str = "") -> dict[str, Any]:
    action = {
        "actionId": action_id,
        "type": "SINGLE_CONNECTION",
        "actionTypeId": type_id,
        "actionTypeVersion": 0,
        "fields": fields,
    }
    return action | ({"connection": _edge(following)} if following else {})


def _property_filter(name: str, value: str) -> dict[str, Any]:
    operation = {"operator": "IS_ANY_OF", "operationType": "ENUMERATION", "values": [value]}
    return {"filterType": "PROPERTY", "property": name, "operation": operation}


def _flow(**changes: Any) -> dict[str, Any]:
    """Form trigger -> wait -> branch (set a property then webhook | unknown action)."""
    flow = {
        "id": "77",
        "name": "Demo requests",
        "type": "CONTACT_FLOW",
        "flowType": "WORKFLOW",
        "objectTypeId": "0-1",
        "isEnabled": False,
        "revisionId": "5",
        "createdAt": "2026-01-01T00:00:00Z",
        "updatedAt": "2026-02-01T00:00:00Z",
        "startActionId": "1",
        "nextAvailableActionId": "6",
        "enrollmentCriteria": {
            "type": "EVENT_BASED",
            "shouldReEnroll": True,
            "eventFilterBranches": [
                {
                    "filterBranchType": "UNIFIED_EVENTS",
                    "filterBranchOperator": "AND",
                    "eventTypeId": "4-1639801",
                    "operator": "HAS_COMPLETED",
                    "filterBranches": [],
                    "filters": [_property_filter("hs_form_id", "form-1")],
                }
            ],
            "listMembershipFilterBranches": [],
        },
        "suppressionListIds": [12],
        "timeWindows": [],
        "blockedDates": [],
        "customProperties": {},
        "canEnrollFromSalesforce": False,
        "dataSources": [{"name": "ds_1", "type": "ASSOCIATION"}],
        "actions": [
            _single("1", "0-1", {"delta": "3", "time_unit": "DAYS"}, "2"),
            {
                "actionId": "2",
                "type": "LIST_BRANCH",
                "listBranches": [
                    {
                        "branchName": "Leads",
                        "filterBranch": {
                            "filterBranchType": "AND",
                            "filterBranchOperator": "AND",
                            "filterBranches": [],
                            "filters": [_property_filter("lifecyclestage", "lead")],
                        },
                        "connection": _edge("3"),
                    }
                ],
                "defaultBranchName": "Others",
                "defaultBranch": _edge("5"),
            },
            _single("3", "0-5", {"property_name": "hs_lead_status", "value": {"staticValue": "OPEN"}}, "4"),
            {
                "actionId": "4",
                "type": "WEBHOOK",
                "method": "POST",
                "webhookUrl": "https://hooks.example.com/in?token=s3cr3tvalue12345",
                "queryParams": [
                    {"name": "Authorization", "value": {"type": "STATIC_VALUE", "staticValue": "Bearer abcdef"}}
                ],
                "authSettings": {"type": "AUTH_KEY", "name": "X-Key", "location": "HEADER", "secretName": "hook_key"},
            },
            _single("5", "0-999", {"mystery": "kept"}),
        ],
    }
    return flow | changes


class _Portal:
    """A HubSpot account that stores workflows as the API does."""

    def __init__(self, *flows: dict[str, Any]) -> None:
        self.flows = {f["id"]: copy.deepcopy(f) for f in flows}
        self.writes: list[tuple[str, str, Any]] = []
        self.batches: list[int] = []
        self.override: dict[tuple[str, str], httpx.Response] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        if (method, path) in self.override:
            return self.override[method, path]
        body = json.loads(request.content) if request.content else None
        if path.startswith("/automation/v4/flows") and method in ("POST", "PUT", "DELETE") and "batch" not in path:
            self.writes.append((method, path, body))
        return self._answer(method, path, body)

    def _answer(self, method: str, path: str, body: Any) -> httpx.Response:
        flow_id = path.rsplit("/", 1)[-1]
        if path == "/automation/v4/flows" and method == "GET":
            return httpx.Response(200, json={"results": list(self.flows.values())})
        if path == "/automation/v4/flows":
            self.flows["900"] = {**body, "id": "900", "revisionId": "1"}
            return httpx.Response(201, json=self.flows["900"])
        if path == "/automation/v4/flows/batch/read":
            wanted = [i["flowId"] for i in body["inputs"]]
            if len(wanted) > 25:
                message = f"There are too many flows requested. Flows requested: {len(wanted)}, limit: 25"
                return httpx.Response(400, json={"message": message, "category": "VALIDATION_ERROR"})
            self.batches.append(len(wanted))
            return httpx.Response(200, json={"results": [self.flows[i] for i in wanted if i in self.flows]})
        if path.startswith("/automation/v4/flows/"):
            return self._one(method, flow_id, body)
        if path == "/marketing/v3/forms":
            return httpx.Response(200, json={"results": [{"id": "form-1", "name": "Book a demo"}]})
        if path == "/crm/v3/lists":
            return httpx.Response(200, json={"lists": [{"listId": "12", "name": "Employees"}]})
        if path == "/crm/v3/properties/contacts/batch/read":
            definitions = {
                "hs_lead_status": {
                    "name": "hs_lead_status",
                    "label": "Lead status",
                    "type": "enumeration",
                    "options": [{"value": "OPEN", "label": "Open"}],
                },
                "lifecyclestage": {
                    "name": "lifecyclestage",
                    "label": "Lifecycle stage",
                    "type": "enumeration",
                    "options": [{"value": "lead", "label": "Lead"}],
                },
            }
            names = [i["name"] for i in body["inputs"]]
            return httpx.Response(200, json={"results": [definitions[n] for n in names if n in definitions]})
        if path.endswith("/action-types"):
            field = {"name": "channel", "type": "string", "isRequired": True, "label": "Channel"}
            option = {
                "name": "tone",
                "type": "enumeration",
                "isRequired": False,
                "options": [{"value": "w", "label": "Warm"}],
            }
            row = {"actionTypeId": "0-999", "actionName": "Ring a bell", "inputFieldDefinitions": [field, option]}
            return httpx.Response(200, json={"results": [row]})
        return httpx.Response(404, json={"message": f"no route {method} {path}"})

    def _one(self, method: str, flow_id: str, body: Any) -> httpx.Response:
        stored = self.flows.get(flow_id)
        if stored is None:
            return httpx.Response(404, json={"message": "Workflow not found", "category": "OBJECT_NOT_FOUND"})
        if method == "PUT":
            if body["revisionId"] != stored["revisionId"]:
                return httpx.Response(409, json={"message": "Stale revision"})
            stamps = {k: stored[k] for k in ("createdAt", "dataSources") if k in stored}
            revision = str(int(stored["revisionId"]) + 1)
            self.flows[flow_id] = {**body, **stamps, "revisionId": revision, "updatedAt": "2026-03-01T00:00:00Z"}
        elif method == "DELETE":
            del self.flows[flow_id]
            return httpx.Response(204)
        return httpx.Response(200, json=self.flows[flow_id])


def _tools(**options: Any) -> tuple[dict[str, ToolDefinition], CallableToolExecutor]:
    executor = CallableToolExecutor()
    definitions = hubspot.build_tools(f"token-{id(executor)}", executor, **options)
    return {d.name: d for d in definitions}, executor


async def _run(portal: _Portal, tool: str, persist: Any = None, **arguments: Any) -> ToolResult:
    _, executor = _tools(persist_file_fn=persist)
    with fake_api(portal):
        result: ToolResult = await call(executor, tool, **arguments)
    return result


# ---------------------------------------------------------------------------
# Tools offered
# ---------------------------------------------------------------------------


def test_the_write_tools_are_marked_as_writes() -> None:
    definitions, _ = _tools()
    assert {name: definitions[name].effects for name in _WRITES} == _WRITES
    assert all(definitions[name].effects == Effects.READ for name in _READS)
    assert all("automation" in TOOL_SCOPES[name] for name in (*_WRITES, *_READS))


def test_an_object_type_selection_withdraws_the_workflow_tools() -> None:
    definitions, _ = _tools(object_type_scope=frozenset({"contact"}))
    assert not (_READS | set(_WRITES)) & set(definitions)


def test_a_workflow_is_named_by_its_id_or_its_editor_link() -> None:
    assert flow_id_of("https://app.hubspot.com/workflows/1/platform/flow/77/edit") == "77"
    assert flow_id_of(" 77 ") == "77"
    assert flow_id_of("Demo requests") == ""


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


async def test_a_workflow_is_described_whole_and_in_order() -> None:
    result = await _run(_Portal(_flow()), "get_hubspot_workflow", workflow_ids="77")
    text = result.content
    expected = [
        "Workflow 77 'Demo requests': off, on contacts (0-1), revision 5",
        "on form submission (event 4-1639801) where form is any of form 'Book a demo' (form-1)",
        "re-enrolment: allowed",
        "never enrolled: list 'Employees' (12)",
        "[action 1] Wait 3 days",
        "[action 2] Branch on filters",
        "Branch 'Leads', if 'Lifecycle stage' (lifecyclestage) is any of \"Lead (lead)\":",
        "[action 3] Set 'Lead status' (hs_lead_status) to \"Open (OPEN)\"",
        "[action 4] Webhook POST https://hooks.example.com/in",
        "Branch 'Others', for every other record:",
        "[action 5] Ring a bell (type 0-999)",
        'mystery: "kept"',
    ]
    positions = [text.find(line) for line in expected]
    assert -1 not in positions, [line for line, at in zip(expected, positions, strict=True) if at < 0] + [text]
    assert positions == sorted(positions)


@pytest.mark.parametrize("definition", [False, True])
async def test_credentials_of_a_workflow_are_never_shown(definition: bool) -> None:
    code = {"actionId": "1", "type": "CUSTOM_CODE", "runtime": "NODE20X", "secretNames": ["API_KEY"]}
    code["sourceCode"] = "const key = 'sk-ant-api03-" + "a1B2" * 20 + "';"
    other = _flow(id="78", startActionId="1", actions=[code])
    result = await _run(_Portal(_flow(), other), "get_hubspot_workflow", workflow_ids="77,78", definition=definition)
    for secret in ("s3cr3tvalue12345", "Bearer abcdef", "sk-ant-api03"):
        assert secret not in result.content
    assert "hook_key" in result.content and "API_KEY" in result.content


async def test_an_unknown_type_is_shown_raw_when_hubspot_does_not_name_it() -> None:
    portal = _Portal(_flow())
    for path in ("/automation/v4/2027-03-beta/action-types", "/automation/2026-09-beta/action-types"):
        portal.override["GET", path] = httpx.Response(404, json={})
    result = await _run(portal, "get_hubspot_workflow", workflow_ids="77")
    assert "[action 5] action type 0-999" in result.content and 'mystery: "kept"' in result.content


async def test_missing_permission_hidden_and_unknown_workflows_are_told_apart() -> None:
    path = "/automation/v4/flows/77"
    portal = _Portal(_flow())
    portal.override["GET", path] = httpx.Response(403, json={"message": "This app hasn't been granted the scopes"})
    missing = await _run(portal, "get_hubspot_workflow", workflow_ids="77")
    portal.override["GET", path] = httpx.Response(403, json={"message": _HIDDEN})
    hidden = await _run(portal, "get_hubspot_workflow", workflow_ids="77")
    unknown = await _run(portal, "get_hubspot_workflow", workflow_ids="404")
    assert missing.is_error and hidden.is_error and unknown.is_error
    assert "automation" in missing.content and "workflows.read" in missing.content
    assert "hides it from this credential" in hidden.content and "sensitive" in hidden.content
    assert "has no workflow 404 in this account" in unknown.content


async def test_one_unreadable_workflow_leaves_the_others_readable() -> None:
    result = await _run(_Portal(_flow()), "get_hubspot_workflow", workflow_ids="77, 404")
    assert not result.is_error
    assert "Demo requests" in result.content and "has no workflow 404" in result.content


async def test_the_list_filters_and_says_it_can_be_incomplete() -> None:
    portal = _Portal(_flow(), _flow(id="78", name="Renewals", objectTypeId="0-3", isEnabled=True))
    result = await _run(portal, "list_hubspot_workflows", status="on", object_type="deals")
    assert [f["id"] for f in result.structured] == ["78"]
    assert "leaves out the workflows it hides" in result.content


@pytest.mark.parametrize(
    ("item", "place"),
    [
        ("lifecyclestage", "property in action 2"),
        ("form-1", "form in the enrolment"),
        ("12", "list in the settings"),
        ("hooks.example.com", "webhook in action 4"),
    ],
)
async def test_workflows_are_found_by_what_they_use(item: str, place: str) -> None:
    portal = _Portal(_flow(), _flow(id="78", enrollmentCriteria={}, suppressionListIds=[], actions=[]))
    result = await _run(portal, "list_hubspot_workflows", uses_item=item)
    assert [f["id"] for f in result.structured] == ["77"]
    assert place in result.content


async def test_every_workflow_is_searched_when_there_are_more_than_one_request_reads() -> None:
    unrelated = [_flow(id=str(i), enrollmentCriteria={}, suppressionListIds=[], actions=[]) for i in range(100, 159)]
    portal = _Portal(*unrelated, _flow())
    result = await _run(portal, "list_hubspot_workflows", uses_item="form-1")
    assert not result.is_error, result.content
    assert [f["id"] for f in result.structured] == ["77"]
    assert "could not be read" not in result.content
    assert portal.batches == [25, 25, 10]


async def test_the_workflows_one_workflow_names_are_read_within_the_same_limit() -> None:
    named = [_flow(id=str(i), name=f"Step {i}", actions=[]) for i in range(100, 130)]
    calls = [_single(str(n), "0-15", {"flow_id": flow["id"]}, str(n + 1)) for n, flow in enumerate(named, 1)]
    portal = _Portal(_flow(startActionId="1", actions=calls), *named)
    result = await _run(portal, "get_hubspot_workflow", workflow_ids="77")
    assert "Step 100" in result.content and "Step 129" in result.content
    assert portal.batches == [25, 5]


def test_what_a_definition_refers_to() -> None:
    flow = _flow(
        unEnrollmentSetting={"type": "SELECTIVE", "flowIds": ["81"]},
        actions=[
            _single("1", "0-4", {"content_id": "555"}, "2"),
            _single("2", "0-3", {"subject": "Call {{ enrolled_object.firstname }}"}, "3"),
            _single(
                "3",
                "0-14",
                {
                    "object_type_id": "0-3",
                    "properties": [{"targetProperty": "0-3/dealstage", "value": {"staticValue": "won"}}],
                },
            ),
        ],
    )
    found = {(r.kind, r.id, r.object_type) for r in references(flow)}
    assert {("workflow", "81", ""), ("email", "555", ""), ("property", "firstname", "0-1")} <= found
    assert ("property", "dealstage", "0-3") in found
    assert uses(flow, "81") == ["workflow in the settings (unEnrollmentSetting)"]


def test_every_kind_of_step_and_setting_is_in_the_description() -> None:
    flow = _flow(
        enrollmentCriteria={
            "type": "LIST_BASED",
            "shouldReEnroll": False,
            "unEnrollObjectsNotMeetingCriteria": True,
            "listFilterBranch": {
                "filterBranchType": "OR",
                "filterBranchOperator": "OR",
                "filters": [{"filterType": "IN_LIST", "operator": "IN_LIST", "listId": "9"}],
                "filterBranches": [
                    {
                        "filterBranchType": "ASSOCIATION",
                        "filterBranchOperator": "AND",
                        "objectTypeId": "0-2",
                        "associationTypeId": 1,
                        "associationCategory": "HUBSPOT_DEFINED",
                        "filters": [_property_filter("country", "FR")],
                    }
                ],
            },
        },
        timeWindows=[{"day": "MONDAY", "startTime": {"hour": 9, "minute": 0}, "endTime": {"hour": 17, "minute": 30}}],
        blockedDates=[{"dayOfMonth": 25, "month": "DECEMBER"}],
        enrollmentSchedule={"type": "DAILY", "timeOfDay": {"hour": 8, "minute": 0}},
        startActionId="1",
        actions=[
            {
                "actionId": "1",
                "type": "STATIC_BRANCH",
                "inputValue": {"type": "OBJECT_PROPERTY", "propertyName": "country"},
                "staticBranches": [{"branchValue": "FR", "connection": _edge("2")}],
                "defaultBranch": _edge("2", "GOTO"),
            },
            {
                "actionId": "2",
                "type": "AB_TEST_BRANCH",
                "testBranches": [{"percentage": 40, "connection": _edge("3")}, {"percentage": 60}],
            },
            _single("3", "0-35", {"date": {"type": "OBJECT_PROPERTY", "propertyName": "closedate"}, "delta": "0"}),
            _single("9", "0-3", {"subject": "Alone"}),
        ],
    )
    text = describe_flow(flow, Names())
    for part in (
        "(in list list 9 or an associated record (companies (0-2), association HUBSPOT_DEFINED 1) with country",
        "monday 09:00-17:30",
        "25 december",
        "enrollmentSchedule",
        'if it is equal to "FR"',
        "-> continues at action 2",
        "40% of the records",
        "Wait until the record's closedate",
        "Not reached from the start:",
        '"Alone"',
    ):
        assert part in text, (part, text)


async def test_the_exact_definition_goes_to_the_workspace_when_asked() -> None:
    definitions, _ = _tools()
    assert definitions["get_hubspot_workflow"].workspace_ingest
    persist = RecordingPersist()
    with patch("app.integrations.providers.hubspot_workflows.workspace_ingest_requested", return_value=True):
        result = await _run(_Portal(_flow()), "get_hubspot_workflow", persist, workflow_ids="77")
    assert not result.is_error, result.content
    [(name, data, content_type)] = persist.calls
    assert name == "hubspot-workflow-77.json" and content_type == "application/json"
    assert json.loads(data) == mask_flow(_flow())


async def test_action_types_give_their_input_fields() -> None:
    result = await _run(_Portal(), "list_hubspot_workflow_action_types", query="bell")
    assert "0-999 Ring a bell" in result.content
    assert "channel (string, required): Channel" in result.content and "w (Warm)" in result.content
    documented = await _run(_Portal(), "list_hubspot_workflow_action_types", query="0-5")
    assert "property_name" in documented.content


async def test_daily_enrolment_figures() -> None:
    portal = _Portal(_flow())
    rows = [{"bucket": "2026-01-02", "series": "ENROLLED", "frequency": 4}]
    portal.override["GET", "/automation/v4/flows/performance/77"] = httpx.Response(200, json={"results": rows})
    result = await _run(portal, "get_hubspot_workflow_performance", workflow_id="77", date_from="2026-01-01")
    assert "2026-01-02: enrolled 4" in result.content
    refused = await _run(portal, "get_hubspot_workflow_performance", workflow_id="77", date_from="2999-01-01")
    assert refused.is_error


# ---------------------------------------------------------------------------
# Editing
# ---------------------------------------------------------------------------


async def test_a_change_leaves_every_other_part_of_the_body_identical() -> None:
    portal, persist = _Portal(_flow()), RecordingPersist()
    operations = [{"op": "change_action", "action_id": "1", "set": {"fields/delta": "5"}}]
    result = await _run(portal, "update_hubspot_workflow", persist, workflow_id="77", operations=operations)
    assert not result.is_error, result.content
    [(method, _, body)] = portal.writes
    expected = {k: v for k, v in _flow().items() if k not in ("createdAt", "updatedAt", "dataSources")}
    expected["actions"][0]["fields"]["delta"] = "5"
    assert (method, body) == ("PUT", expected)
    assert "revision 5 -> 6" in result.content
    assert "/fields/delta: '3' -> '5'" in result.content
    assert "stored this differently" not in result.content
    [(name, data, _)] = persist.calls
    assert json.loads(data) == _flow() and name in result.content
    assert result.files and result.files[0].file_id in result.content


async def test_a_preview_writes_nothing() -> None:
    portal, persist = _Portal(_flow(isEnabled=True)), RecordingPersist()
    operations = [{"op": "rename", "name": "New"}]
    arguments = {"workflow_id": "77", "operations": operations, "preview": True}
    result = await _run(portal, "update_hubspot_workflow", persist, **arguments)
    assert "Nothing was written" in result.content and "'Demo requests' -> 'New'" in result.content
    assert "It is ON" in result.content and "revision_id 5" in result.content
    assert not portal.writes and not persist.calls


@pytest.mark.parametrize("tool", ["update_hubspot_workflow", "set_hubspot_workflow_status", "delete_hubspot_workflow"])
async def test_a_stale_revision_writes_nothing(tool: str) -> None:
    portal = _Portal(_flow())
    by_tool: dict[str, dict[str, Any]] = {
        "update_hubspot_workflow": {"operations": [{"op": "rename", "name": "New"}]},
        "set_hubspot_workflow_status": {"enabled": True},
    }
    result = await _run(portal, tool, workflow_id="77", revision_id="4", **by_tool.get(tool, {}))
    assert result.is_error and "at revision 5, not 4" in result.content
    assert not portal.writes


async def test_a_revision_that_moves_during_the_edit_is_refused() -> None:
    portal = _Portal(_flow())
    answer = portal._one

    def moved(method: str, flow_id: str, body: Any) -> httpx.Response:
        if method == "PUT":
            portal.flows["77"]["revisionId"] = "6"
        return answer(method, flow_id, body)

    operations = [{"op": "rename", "name": "New"}]
    with patch.object(portal, "_one", moved):
        result = await _run(portal, "update_hubspot_workflow", workflow_id="77", operations=operations)
    assert result.is_error and "at revision 6, not 5" in result.content
    assert portal.flows["77"]["name"] == "Demo requests"


def _event(type_id: str, form: str, *more: dict[str, Any]) -> dict[str, Any]:
    [event] = _flow()["enrollmentCriteria"]["eventFilterBranches"]
    return {**event, "eventTypeId": type_id, "filters": [_property_filter("hs_form_id", form), *more]}


def _events_flow(*events: dict[str, Any], **changes: Any) -> dict[str, Any]:
    sources = [{"name": name, "type": "ASSOCIATION"} for name in ("ds_1", "ds_2", "ds_3")]
    criteria = {**_flow()["enrollmentCriteria"], "eventFilterBranches": list(events)}
    return _flow(**{"dataSources": sources, "enrollmentCriteria": criteria} | changes)


_EVENTS = (_event("4-3", "c"), _event("4-1", "a"), _event("4-1", "b"), _event("4-2", "d"))
_TRIGGERS = "enrollmentCriteria/eventFilterBranches"


class _ShufflingPortal(_Portal):
    """HubSpot as observed: at one revision, each read gives the triggers and the data sources in another order."""

    reads = 0

    def _one(self, method: str, flow_id: str, body: Any) -> httpx.Response:
        answer = super()._one(method, flow_id, body)
        if method != "GET":
            return answer
        self.reads += 1
        flow = answer.json()
        for holder, key in ((flow, "dataSources"), (flow["enrollmentCriteria"], "eventFilterBranches")):
            turn = self.reads % (len(holder[key]) or 1)
            holder[key] = holder[key][turn:] + holder[key][:turn]
        return httpx.Response(200, json=flow)

    def forms(self) -> list[str]:
        events = self.flows["77"]["enrollmentCriteria"]["eventFilterBranches"]
        return sorted(e["filters"][0]["operation"]["values"][0] for e in events)


def _setting(**change: Any) -> list[dict[str, Any]]:
    return [{"op": "change_settings", **change}]


async def test_an_order_hubspot_changes_by_itself_is_no_change() -> None:
    portal = _ShufflingPortal(_events_flow(*_EVENTS))
    operations = [{"op": "change_action", "action_id": "1", "set": {"fields/delta": "5"}}]
    result = await _run(portal, "update_hubspot_workflow", workflow_id="77", operations=operations)
    assert not result.is_error, result.content
    assert "/fields/delta: '3' -> '5'" in result.content
    for word in ("eventFilterBranches", "dataSources", "stored this differently"):
        assert word not in result.content


async def test_a_position_names_the_same_trigger_at_every_read_of_a_revision() -> None:
    for position in range(len(_EVENTS)):
        portal = _ShufflingPortal(_events_flow(*_EVENTS))
        read = await _run(portal, "get_hubspot_workflow", workflow_ids="77", definition=True)
        chosen = json.JSONDecoder().raw_decode(read.content)[0]["enrollmentCriteria"]["eventFilterBranches"][position]
        form = chosen["filters"][0]["operation"]["values"][0]
        arguments = {"workflow_id": "77", "operations": _setting(unset=[f"{_TRIGGERS}/{position}"]), "revision_id": "5"}
        preview = await _run(portal, "update_hubspot_workflow", **arguments, preview=True)
        done = await _run(portal, "update_hubspot_workflow", **arguments)
        assert portal.reads == 4 and not done.is_error, done.content
        for answer in (preview.content, done.content):
            [line] = [row for row in answer.split("\n") if _TRIGGERS in row]
            assert line.startswith(f"- {_TRIGGERS}/{position} (eventTypeId {chosen['eventTypeId']}): ")
            assert f'"values": ["{form}"]' in line and line.endswith(" removed")
        assert portal.forms() == sorted({"a", "b", "c", "d"} - {form})


async def test_a_trigger_is_changed_by_position_at_a_known_revision_only() -> None:
    portal = _ShufflingPortal(_events_flow(*_EVENTS))
    for change in ({"unset": [f"{_TRIGGERS}/1"]}, {"set": {f"{_TRIGGERS}/1/operator": "HAS_NOT_COMPLETED"}}):
        arguments = {"workflow_id": "77", "operations": _setting(**change)}
        refused = await _run(portal, "update_hubspot_workflow", **arguments)
        assert refused.is_error and "pass revision_id" in refused.content and not portal.writes
        assert not (await _run(portal, "update_hubspot_workflow", **arguments, preview=True)).is_error
    added = _setting(set={f"{_TRIGGERS}/-": _event("4-9", "e")})
    done = await _run(portal, "update_hubspot_workflow", workflow_id="77", operations=added)
    assert not done.is_error and portal.forms() == ["a", "b", "c", "d", "e"]
    [line] = [row for row in done.content.split("\n") if _TRIGGERS in row]
    assert "(eventTypeId 4-9): " in line and line.endswith(" added")


def test_a_real_change_of_the_triggers_stays_visible() -> None:
    one, two, _, four = _EVENTS
    before = _events_flow(*_EVENTS)
    replaced = changes_text(before, _events_flow(four, _event("4-7", "z"), two, one))
    assert [line.partition(": ")[0] for line in replaced] == [
        f"- {_TRIGGERS}/2 (eventTypeId 4-1)",
        f"- {_TRIGGERS}/1 (eventTypeId 4-7)",
    ]
    assert replaced[0].endswith(" removed") and replaced[1].endswith(" added")
    [twice] = changes_text(_events_flow(one, two, two), _events_flow(two, one))
    assert "(eventTypeId 4-1): " in twice and twice.endswith(" removed")
    edited = _event("4-1", "b2")
    assert changes_text(before, _events_flow(edited, four, one, two)) == [
        f"- {_TRIGGERS}/2 (eventTypeId 4-1)/filters/0/operation/values/0: 'b' -> 'b2'"
    ]


def test_a_trigger_added_where_another_changed_hides_neither() -> None:
    before = _events_flow(_event("4-1", "a"), _event("4-1", "b"))
    changed = {**_event("4-1", "b"), "operator": "HAS_NOT_COMPLETED"}
    added = {**_event("4-1", "z"), "operator": "HAS_STARTED", "filterBranchOperator": "OR"}
    lines = changes_text(before, _events_flow(_event("4-1", "a"), added, changed))
    assert lines[0] == f"- {_TRIGGERS}/1 (eventTypeId 4-1)/operator: 'HAS_COMPLETED' -> 'HAS_NOT_COMPLETED'"
    assert len(lines) == 2 and lines[1].startswith(f"- {_TRIGGERS}/1 (eventTypeId 4-1), new: ")
    assert '"values": ["z"]' in lines[1] and lines[1].endswith(" added")


def test_a_filter_added_to_a_long_trigger_is_shown_and_not_the_whole_list() -> None:
    long = [_property_filter(f"property_{n}", "x" * 80) for n in range(5)]
    before = _events_flow(_EVENTS[0], _event("4-1", "a", *long))
    after = _events_flow(_event("4-1", "a", *long, _property_filter("country", "fr")), _EVENTS[0])
    [line] = changes_text(before, after)
    assert line.startswith(f"- {_TRIGGERS}/1 (eventTypeId 4-1)/filters/6 (property country): ")
    assert '"values": ["fr"]' in line and line.endswith(" added") and "property_0" not in line


def test_a_hidden_value_that_changed_in_a_moved_trigger_is_named_without_it() -> None:
    def calling(token: str) -> dict[str, Any]:
        operation = {"operator": "IS_EQUAL_TO", "value": f"https://hooks.example.com/in?token={token}"}
        return _event("4-1", "a", {"filterType": "PROPERTY", "property": "page", "operation": operation})

    old, new = "s3cr3tvalue12345", "n3wsecret9912345"
    lines = changes_text(_events_flow(*_EVENTS, calling(old)), _events_flow(calling(new), *_EVENTS[1:]))
    assert lines[-1] == (f"- {_TRIGGERS}/4 (eventTypeId 4-1)/filters/1/operation/value: a hidden value changed")
    assert len(lines) == 2 and lines[0].endswith(" removed")
    assert old not in str(lines) and new not in str(lines)


def test_the_order_of_branches_is_a_change() -> None:
    def branching(*names: str) -> dict[str, Any]:
        action = {"actionId": "1", "type": "LIST_BRANCH", "listBranches": [{"branchName": n} for n in names]}
        return _flow(startActionId="1", actions=[action])

    assert len(changes_text(branching("A", "B"), branching("B", "A"))) == 2


async def test_nothing_is_written_when_the_previous_definition_cannot_be_kept() -> None:
    async def failing(*_args: Any) -> None:
        raise RuntimeError("storage down")

    portal = _Portal(_flow())
    result = await _run(portal, "delete_hubspot_workflow", failing, workflow_id="77")
    assert result.is_error and "nothing was written" in result.content
    assert not portal.writes


async def test_hubspots_error_is_passed_on_whole_with_its_field_and_without_the_credential() -> None:
    portal = _Portal(_flow())
    error = {
        "message": "Invalid input",
        "category": "VALIDATION_ERROR",
        "errors": [{"message": "bad value " + "x" * 400 + " end", "in": "fields.delta", "context": {"id": ["1"]}}],
        "context": {"url": ["https://hooks.example.com/in?token=s3cr3tvalue12345"]},
    }
    portal.override["PUT", "/automation/v4/flows/77"] = httpx.Response(400, json=error)
    operations = [{"op": "change_action", "action_id": "1", "set": {"fields/delta": "x"}}]
    result = await _run(portal, "update_hubspot_workflow", workflow_id="77", operations=operations)
    assert result.is_error
    assert " end (fields.delta; id: 1)" in result.content and "Nothing was changed" in result.content
    assert "s3cr3tvalue12345" not in result.content


async def test_a_refusal_without_a_field_says_what_to_check() -> None:
    portal = _Portal(_flow())
    refusal = httpx.Response(400, json={"message": "Invalid request to flow update"})
    portal.override["PUT", "/automation/v4/flows/77"] = refusal
    result = await _run(portal, "set_hubspot_workflow_status", workflow_id="77", enabled=True)
    assert result.is_error and "internal value" in result.content


@pytest.mark.parametrize(
    ("tool", "method", "arguments"),
    [
        ("set_hubspot_workflow_status", "PUT", {"enabled": True}),
        ("update_hubspot_workflow", "PUT", {"operations": [{"op": "rename", "name": "New"}]}),
        ("delete_hubspot_workflow", "DELETE", {}),
    ],
)
async def test_an_unanswered_write_is_unknown_and_names_the_kept_definition(
    tool: str, method: str, arguments: dict[str, Any]
) -> None:
    portal, persist = _Portal(_flow()), RecordingPersist()
    portal.override[method, "/automation/v4/flows/77"] = httpx.Response(500, json={})
    result = await _run(portal, tool, persist, workflow_id="77", **arguments)
    assert result.is_error and "is unknown" in result.content
    assert "hubspot-workflow-77-revision-5.json" in result.content and result.files
    assert json.loads(persist.calls[0][1]) == _flow()


async def test_a_hidden_value_is_never_written_back() -> None:
    portal = _Portal(_flow())
    shown = mask_flow(_flow())["actions"][3]["webhookUrl"]
    operations = [{"op": "change_action", "action_id": "4", "set": {"webhookUrl": shown}}]
    result = await _run(portal, "update_hubspot_workflow", workflow_id="77", operations=operations)
    assert result.is_error and "hide" in result.content and not portal.writes
    changed = [
        {"op": "change_action", "action_id": "4", "set": {"webhookUrl": shown.split("?")[0] + "?token=n3wsecret99"}}
    ]
    result = await _run(portal, "update_hubspot_workflow", workflow_id="77", operations=changed)
    assert not result.is_error, result.content
    assert "a hidden value changed" in result.content and "n3wsecret99" not in result.content


_KEY = "sk-ant-api03-" + "a1B2" * 20
_CODE = "\n".join(
    [f"// step {n}: " + "x" * 30 for n in range(20)]
    + ["const accessToken = process.env.TOKEN_OF_APP;", f"const key = '{_KEY}';", 'const FORMS = ["form-1"];', "run();"]
    + [f"// after {n}" for n in range(20)]
    + ["run();"]
)


def _code_flow(code: str = _CODE) -> dict[str, Any]:
    action = {
        "actionId": "1",
        "type": "CUSTOM_CODE",
        "runtime": "NODE20X",
        "secretNames": ["API_KEY"],
        "sourceCode": code,
    }
    return _flow(startActionId="1", actions=[action])


def _replacing(find: str, new: str, **more: Any) -> list[dict[str, Any]]:
    return [{"op": "replace_text", "action_id": "1", "path": "sourceCode", "find": find, "replace": new, **more}]


async def test_a_text_found_once_is_replaced_in_the_stored_script_and_the_hidden_value_stays() -> None:
    portal, persist = _Portal(_code_flow()), RecordingPersist()
    operations = _replacing('["form-1"]', '["form-1", "form-2"]')
    arguments = {"workflow_id": "77", "operations": operations}
    preview = await _run(portal, "update_hubspot_workflow", persist, **arguments, preview=True)
    assert not preview.is_error and not portal.writes and not persist.calls
    done = await _run(portal, "update_hubspot_workflow", persist, **arguments)
    [(_, _, body)] = portal.writes
    assert body["actions"][0]["sourceCode"] == _CODE.replace('["form-1"]', '["form-1", "form-2"]')
    assert json.loads(persist.calls[0][1]) == _code_flow()
    for answer in (preview.content, done.content):
        assert '- const FORMS = ["form-1"];' in answer and '+ const FORMS = ["form-1", "form-2"];' in answer
        assert "line 21:" in answer and "process.env.TOKEN_OF_APP" in answer and "<redacted-" in answer
        assert "step 3" not in answer and _KEY not in answer
    assert "stored this differently" not in done.content


async def test_a_text_there_several_times_needs_all() -> None:
    portal = _Portal(_code_flow())
    refused = await _run(
        portal, "update_hubspot_workflow", workflow_id="77", operations=_replacing("run();", "await run();")
    )
    assert refused.is_error and "is there 2 times" in refused.content and not portal.writes
    done = await _run(
        portal, "update_hubspot_workflow", workflow_id="77", operations=_replacing("run();", "await run();", all=True)
    )
    assert not done.is_error, done.content
    assert portal.flows["77"]["actions"][0]["sourceCode"] == _CODE.replace("run();", "await run();")


@pytest.mark.parametrize(
    ("find", "new", "problem"),
    [
        ("nowhere", "x", "is not in 'sourceCode'"),
        (_KEY[:20], "x", "is not in 'sourceCode'"),
        ("<redacted-token>", "x", "never matched"),
        ("const FORMS", "const accessToken = [REDACTED:generic_password]", "stands for a hidden value"),
        ("const FORMS", "const k = '<redacted-token>'; const FORMS", "stands for a hidden value"),
        ("const key = '", "const key = 'x_", "would be shown"),
        ("", "x", "pass find"),
    ],
)
async def test_a_replacement_that_cannot_be_made_writes_and_uncovers_nothing(find: str, new: str, problem: str) -> None:
    portal = _Portal(_code_flow(_CODE.replace(_KEY, "sk-aaaabbbbccccddddeeee")) if new.endswith("x_") else _code_flow())
    result = await _run(portal, "update_hubspot_workflow", workflow_id="77", operations=_replacing(find, new))
    assert result.is_error and problem in result.content and "Nothing was changed" in result.content
    assert not portal.writes and _KEY not in result.content and "sk-aaaa" not in result.content


async def test_all_leaves_the_hidden_values_as_they_are() -> None:
    portal = _Portal(_code_flow(f"let a1B2 = 1;\nconst key = '{_KEY}';\nlog(a1B2);"))
    operations = _replacing("a1B2", "count", all=True)
    result = await _run(portal, "update_hubspot_workflow", workflow_id="77", operations=operations)
    assert not result.is_error, result.content
    stored = portal.flows["77"]["actions"][0]["sourceCode"]
    assert stored == f"let count = 1;\nconst key = '{_KEY}';\nlog(count);"


async def test_a_credential_is_not_shown_by_changing_the_name_beside_it() -> None:
    portal = _Portal(_flow())
    path = "queryParams/0/name"
    for operation in (
        {"op": "change_action", "action_id": "4", "set": {path: "Plain"}},
        {"op": "replace_text", "action_id": "4", "path": path, "find": "Authorization", "replace": "Plain"},
        {"op": "replace_text", "action_id": "4", "path": "webhookUrl", "find": "token=", "replace": "page="},
        {"op": "change_action", "action_id": "4", "set": {"webhookUrl": "https://hooks.example.com/s3cr3tvalue12345"}},
    ):
        result = await _run(portal, "update_hubspot_workflow", workflow_id="77", operations=[operation], preview=True)
        assert result.is_error, result.content
        assert "Bearer abcdef" not in result.content and "s3cr3tvalue12345" not in result.content


async def test_a_workflow_is_switched_on_and_off() -> None:
    portal = _Portal(_flow())
    on = await _run(portal, "set_hubspot_workflow_status", workflow_id="77", enabled=True)
    again = await _run(portal, "set_hubspot_workflow_status", workflow_id="77", enabled=True)
    off = await _run(portal, "set_hubspot_workflow_status", workflow_id="77", enabled=False)
    assert "on, revision 5 -> 6" in on.content and "already on" in again.content and "off, revision" in off.content
    assert [body["isEnabled"] for _, _, body in portal.writes] == [True, False]


# ---------------------------------------------------------------------------
# Internal emails to teams: an audience setting HubSpot's API does not return
# ---------------------------------------------------------------------------

_HIDDEN_SETTING = "Notify default team members only"
_CHECK = "check it on each of these actions in the HubSpot editor"
_RENAME = [{"op": "rename", "name": "Renamed"}]


def _emails_flow() -> dict[str, Any]:
    """Two internal emails to teams (1 and 3), one to a user only (2)."""
    text = {"subject": "News", "body": "<p>Hello</p>"}
    actions = [
        _single("1", "0-8", {"team_ids": ["10"], "user_ids": [], **text}, "2"),
        _single("2", "0-8", {"team_ids": [], "user_ids": ["20"], **text}, "3"),
        _single("3", "0-8", {"team_ids": ["11"], **text}),
    ]
    return _flow(actions=actions, nextAvailableActionId="4")


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("update_hubspot_workflow", {"workflow_id": "77", "operations": _RENAME, "preview": True}),
        ("update_hubspot_workflow", {"workflow_id": "77", "operations": _RENAME}),
        ("set_hubspot_workflow_status", {"workflow_id": "77", "enabled": True}),
        ("create_hubspot_workflow", {"copy_from": "77", "preview": True}),
        ("create_hubspot_workflow", {"copy_from": "77"}),
        ("create_hubspot_workflow", {"name": "A", "definition": _emails_flow()}),
    ],
)
async def test_a_write_names_the_team_emails_whose_audience_it_can_change(tool: str, arguments: dict[str, Any]) -> None:
    result = await _run(_Portal(_emails_flow()), tool, **arguments)
    assert not result.is_error, result.content
    assert f"(action 1, 3): HubSpot's API does not show whether '{_HIDDEN_SETTING}' is on" in result.content
    assert result.content.count(_CHECK) == 1
    without = await _run(_Portal(_flow()), tool, **{k: v for k, v in arguments.items() if k != "definition"})
    assert _HIDDEN_SETTING not in without.content


async def test_a_write_whose_outcome_is_unknown_names_the_team_emails_too() -> None:
    portal = _Portal(_emails_flow())
    portal.override["PUT", "/automation/v4/flows/77"] = httpx.Response(503, json={"message": "down"})
    result = await _run(portal, "set_hubspot_workflow_status", workflow_id="77", enabled=True)
    assert result.is_error and "is unknown" in result.content and _CHECK in result.content


async def test_a_removed_team_email_is_not_named() -> None:
    operations = [{"op": "remove_action", "action_id": "3"}]
    result = await _run(_Portal(_emails_flow()), "update_hubspot_workflow", workflow_id="77", operations=operations)
    assert "(action 1): HubSpot's API" in result.content


@pytest.mark.parametrize("definition", [False, True])
async def test_a_read_says_the_audience_setting_is_not_visible(definition: bool) -> None:
    portal = _Portal(_emails_flow(), _flow(id="78"))
    result = await _run(portal, "get_hubspot_workflow", workflow_ids="77,78", definition=definition)
    assert "Workflow 77. Internal email to teams (action 1, 3)" in result.content and _CHECK not in result.content
    assert result.content.count(_HIDDEN_SETTING) == 1


def test_the_descriptions_name_the_setting_the_api_hides() -> None:
    definitions, _ = _tools()
    assert _HIDDEN_SETTING in definitions["get_hubspot_workflow"].description
    for name in ("create_hubspot_workflow", "update_hubspot_workflow", "set_hubspot_workflow_status"):
        assert "limited to default team members" in definitions[name].description


async def test_a_deleted_workflow_leaves_its_definition() -> None:
    portal, persist = _Portal(_flow()), RecordingPersist()
    result = await _run(portal, "delete_hubspot_workflow", persist, workflow_id="77")
    assert "HubSpot no longer has it" in result.content and "77" not in portal.flows
    assert json.loads(persist.calls[0][1]) == _flow() and result.files


# ---------------------------------------------------------------------------
# Creating
# ---------------------------------------------------------------------------


async def test_a_workflow_is_created_switched_off_from_a_simple_definition() -> None:
    portal = _Portal()
    definition = {
        "enrollmentCriteria": {"type": "MANUAL", "shouldReEnroll": False},
        "actions": [
            {"actionTypeId": "0-1", "fields": {"delta": "1", "time_unit": "DAYS"}},
            {"type": "WEBHOOK", "method": "GET", "webhookUrl": "https://example.com", "queryParams": []},
        ],
    }
    result = await _run(portal, "create_hubspot_workflow", name="Fresh", definition=definition)
    assert "Created workflow 900, switched off" in result.content
    [(_, _, body)] = portal.writes
    assert body["isEnabled"] is False and body["type"] == "CONTACT_FLOW" and body["startActionId"] == "1"
    assert body["actions"][0]["connection"] == _edge("2") and "connection" not in body["actions"][1]


async def test_a_copy_is_changed_on_the_way_and_keeps_its_source() -> None:
    portal = _Portal(_flow(isEnabled=True))
    operations = [{"op": "remove_action", "action_id": "1"}]
    result = await _run(portal, "create_hubspot_workflow", copy_from="77", operations=operations)
    assert not result.is_error, result.content
    [(method, _, body)] = portal.writes
    assert method == "POST" and body["name"] == "Copy of Demo requests" and body["isEnabled"] is False
    assert body["startActionId"] == "2" and not {"id", "revisionId", "dataSources"} & set(body)
    assert portal.flows["77"] == _flow(isEnabled=True)


async def test_a_kept_definition_makes_a_workflow_again() -> None:
    portal = _Portal()
    _, executor = _tools()
    context, file_id = file_context_with(json.dumps(_flow()).encode(), "kept.json", "application/json")
    executor.file_context = context
    with fake_api(portal):
        result = await call(executor, "create_hubspot_workflow", definition_file_id=file_id)
    assert not result.is_error, result.content
    assert portal.flows["900"]["actions"] == _flow()["actions"]


@pytest.mark.parametrize(
    ("arguments", "problem"),
    [
        ({}, "pass name"),
        ({"name": "A", "definition": "{"}, "not valid JSON"),
        ({"name": "A", "copy_from": "404"}, "has no workflow 404"),
        ({"copy_from": "77", "object_type": "deals"}, "cannot become one"),
        ({"copy_from": "77", "definition": {"name": "x"}}, "only one of"),
        ({"name": "A", "definition": {"startActionId": "9", "actions": [{"actionId": "1"}]}}, "not one of the actions"),
    ],
)
async def test_a_creation_that_cannot_work_creates_nothing(arguments: dict[str, Any], problem: str) -> None:
    portal = _Portal(_flow())
    result = await _run(portal, "create_hubspot_workflow", **arguments)
    assert result.is_error and problem in result.content and not portal.writes


async def test_a_creation_can_be_previewed_and_its_refusal_is_explained() -> None:
    portal = _Portal()
    preview = await _run(portal, "create_hubspot_workflow", name="A", object_type="deals", preview=True)
    assert "Nothing was created" in preview.content and "deals (0-3)" in preview.content and not portal.writes
    portal.override["POST", "/automation/v4/flows"] = httpx.Response(403, json={"message": "no scope"})
    refused = await _run(portal, "create_hubspot_workflow", name="A")
    assert refused.is_error and "workflows.write" in refused.content and "Nothing was created" in refused.content


# ---------------------------------------------------------------------------
# Enrolment
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("enrolled", "method"), [(True, "POST"), (False, "DELETE")])
async def test_a_contact_is_enrolled_and_removed_through_the_legacy_id(enrolled: bool, method: str) -> None:
    portal = _Portal(_flow())
    mapping = {"results": [{"flowId": 77, "workflowId": 31}]}
    portal.override["POST", "/automation/v4/workflow-id-mappings/batch/read"] = httpx.Response(200, json=mapping)
    path = "/automation/v2/workflows/31/enrollments/contacts/a@example.com"
    portal.override[method, path] = httpx.Response(204)
    arguments = {"workflow_id": "77", "email": "a@example.com", "enrolled": enrolled}
    result = await _run(portal, "set_hubspot_workflow_enrollment", **arguments)
    assert not result.is_error, result.content
    assert ("The workflow is off" in result.content) is enrolled


async def test_what_hubspot_cannot_enrol_is_said_plainly() -> None:
    deals = _Portal(_flow(objectTypeId="0-3"))
    arguments = {"workflow_id": "77", "email": "a@example.com", "enrolled": True}
    result = await _run(deals, "set_hubspot_workflow_enrollment", **arguments)
    assert result.is_error and "enrols contacts only" in result.content
    contacts = _Portal(_flow())
    empty = httpx.Response(200, json={"results": []})
    contacts.override["POST", "/automation/v4/workflow-id-mappings/batch/read"] = empty
    result = await _run(contacts, "set_hubspot_workflow_enrollment", **arguments)
    assert result.is_error and "no legacy id" in result.content


# ---------------------------------------------------------------------------
# Operations on the definition
# ---------------------------------------------------------------------------


def _by_id(flow: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {a["actionId"]: a for a in flow["actions"]}


def test_an_added_action_takes_a_new_id_and_keeps_what_followed() -> None:
    action = {"actionTypeId": "0-4", "fields": {"content_id": "1"}}
    flow = apply_operations(_flow(), [{"op": "add_action", "after": "2", "branch": "Leads", "action": action}])
    actions = _by_id(flow)
    assert actions["2"]["listBranches"][0]["connection"] == _edge("6")
    assert actions["6"]["connection"] == _edge("3") and flow["nextAvailableActionId"] == "7"
    first = apply_operations(_flow(), [{"op": "add_action", "after": "start", "action": action}])
    assert first["startActionId"] == "6" and _by_id(first)["6"]["connection"] == _edge("1")


def test_a_removed_or_moved_action_leaves_its_neighbours_connected() -> None:
    removed = apply_operations(_flow(), [{"op": "remove_action", "action_id": "3"}])
    assert _by_id(removed)["2"]["listBranches"][0]["connection"] == _edge("4")
    moved = apply_operations(_flow(), [{"op": "move_action", "action_id": "1", "after": "5"}])
    assert moved["startActionId"] == "2" and _by_id(moved)["5"]["connection"] == _edge("1")
    assert "connection" not in _by_id(moved)["1"]


def test_removing_a_branching_action_or_a_branch_never_drops_actions_unasked() -> None:
    with pytest.raises(DefinitionChangeError, match="remove_actions"):
        apply_operations(_flow(), [{"op": "remove_branch", "action_id": "2", "branch": "Leads"}])
    dropped = apply_operations(
        _flow(), [{"op": "remove_branch", "action_id": "2", "branch": "Leads", "remove_actions": True}]
    )
    assert set(_by_id(dropped)) == {"1", "2", "5"}
    kept = apply_operations(
        _flow(), [{"op": "remove_action", "action_id": "2", "keep_branch": "Leads", "remove_actions": True}]
    )
    assert _by_id(kept)["1"]["connection"] == _edge("3") and set(_by_id(kept)) == {"1", "3", "4"}


def test_branches_are_added_changed_and_reordered() -> None:
    flow = apply_operations(
        _flow(),
        [
            {"op": "add_branch", "action_id": "2", "definition": {"branchName": "VIP", "filterBranch": {}}},
            {"op": "move_branch", "action_id": "2", "branch": "VIP", "position": 1},
            {"op": "change_branch", "action_id": "2", "branch": "Leads", "set": {"branchName": "All leads"}},
            {"op": "connect", "action_id": "2", "branch": "VIP", "to": "4"},
        ],
    )
    branches = _by_id(flow)["2"]["listBranches"]
    assert [b["branchName"] for b in branches] == ["VIP", "All leads"]
    assert not connection_warnings(flow) and not flow_problems(flow)
    entering = [branches[0]["connection"], _by_id(flow)["3"]["connection"]]
    assert sorted(edge["edgeType"] for edge in entering) == ["GOTO", "STANDARD"]


def test_a_new_branching_action_says_where_the_rest_goes() -> None:
    action = {
        "type": "LIST_BRANCH",
        "listBranches": [{"branchName": "A", "filterBranch": {}}],
        "defaultBranchName": "B",
    }
    flow = apply_operations(_flow(), [{"op": "add_action", "after": "1", "action": action, "rest_to": "A"}])
    assert _by_id(flow)["6"]["listBranches"][0]["connection"] == _edge("2")
    moved = apply_operations(flow, [{"op": "move_action", "action_id": "6", "after": "start"}])
    assert moved["startActionId"] == "6" or flow_problems(moved)


@pytest.mark.parametrize(
    ("operation", "problem"),
    [
        ({"op": "explode"}, "op must be one of"),
        ({"op": "rename"}, "pass name"),
        ({"op": "change_settings", "set": {"isEnabled": True}}, "set_hubspot_workflow_status"),
        ({"op": "change_settings", "set": {"actions": []}}, "action and branch operations"),
        ({"op": "change_action", "action_id": "99", "set": {"a": 1}}, "there is no action"),
        ({"op": "change_action", "action_id": "1", "set": {"connection/nextActionId": "3"}}, "move_action"),
        ({"op": "change_action", "action_id": "1", "unset": ["fields/nothing"]}, "there is no 'nothing'"),
        ({"op": "change_action", "action_id": "1"}, "pass set"),
        ({"op": "replace_text", "action_id": "1", "path": "fields", "find": "3", "replace": "4"}, "is not a text"),
        (
            {"op": "replace_text", "action_id": "1", "path": "fields/no", "find": "3", "replace": "4"},
            "there is no 'no'",
        ),
        ({"op": "replace_text", "action_id": "1", "path": "connection/nextActionId"}, "move_action"),
        ({"op": "replace_text", "action_id": "1", "find": "3", "replace": "4"}, "is not a path"),
        ({"op": "add_action", "after": "2", "action": {"actionTypeId": "0-4"}}, "pass branch"),
        ({"op": "add_action", "action": {"actionTypeId": "0-4"}}, "pass after"),
        ({"op": "add_action", "after": "1", "action": {}}, "pass action"),
        ({"op": "add_branch", "action_id": "1", "definition": {"branchName": "x"}}, "does not branch"),
        ({"op": "remove_branch", "action_id": "2", "branch": "default"}, "always exists"),
        ({"op": "move_action", "action_id": "2", "after": "3"}, "is behind action 2"),
        ({"op": "connect", "action_id": "1", "to": "4"}, "can no longer be reached"),
    ],
)
def test_an_operation_that_cannot_be_applied_says_why(operation: dict[str, Any], problem: str) -> None:
    before = _flow()
    with pytest.raises(DefinitionChangeError, match=problem):
        apply_operations(before, [operation])
    assert before == _flow()


def test_list_positions_are_settable_and_bounded() -> None:
    window = {"day": "MONDAY"}
    flow = apply_operations(_flow(), [{"op": "change_settings", "set": {"timeWindows/-": window}}])
    assert flow["timeWindows"] == [window]
    with pytest.raises(DefinitionChangeError, match="not a position"):
        apply_operations(_flow(), [{"op": "change_settings", "set": {"suppressionListIds/4": 1}}])


def test_a_definition_whose_actions_branch_needs_ids() -> None:
    actions = [{"listBranches": []}, {"actionTypeId": "0-4"}]
    with pytest.raises(DefinitionChangeError, match="only the last can branch"):
        new_flow({"actions": actions}, name="A", object_type_id="", enabled=False)


def test_a_data_source_a_token_names_is_sent_with_a_copy() -> None:
    named = {"name": "ds_1", "type": "ASSOCIATION"}
    actions = [_single("1", "0-5", {"value": "{{ fetched_objects.ds_1.name }}"})]
    flow = new_flow(_flow(actions=actions), name="A", object_type_id="", enabled=False)
    assert flow["dataSources"] == [named]
