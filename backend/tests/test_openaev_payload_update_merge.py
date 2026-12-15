"""manage_openaev_payload update sends the full payload body (xtm-one #3092).

OpenAEV's PUT /api/payloads/{id} binds PayloadUpdateInput as a full replace:
payload_name is required, payload_platforms must not be empty, and every other
field left out is reset (command, architecture, expectations, parsers,
remediations, arguments, prerequisites, cleanup, tags, attack patterns,
domains). The tool reads the stored payload and lays the caller's fields over
it before the PUT; a 5xx answer is quoted instead of the generic outage line.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from app.integrations.providers.openaev import _common, build_tools
from app.integrations.providers.openaev.testing import payload_update_body
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.openaev.io||test-token"

PARSERS: list[dict[str, Any]] = [
    {
        "output_parser_id": "op1",
        "output_parser_mode": "STDOUT",
        "output_parser_type": "REGEX",
        "output_parser_contract_output_elements": [
            {
                "contract_output_element_id": "e1",
                "contract_output_element_type": "text",
                "contract_output_element_rule": "version (\\S+)",
                "contract_output_element_key": "version",
                "contract_output_element_name": "Version",
                "contract_output_element_is_finding": False,
                "contract_output_element_tags": ["tag-a"],
            }
        ],
    },
    {
        "output_parser_id": "op2",
        "output_parser_mode": "STDERR",
        "output_parser_type": "REGEX",
        "output_parser_contract_output_elements": [
            {
                "contract_output_element_id": "e2",
                "contract_output_element_type": "cve",
                "contract_output_element_rule": "(CVE-\\d+-\\d+)",
                "contract_output_element_key": "cve",
                "contract_output_element_name": "CVE",
                "contract_output_element_is_finding": True,
                "contract_output_element_tags": [{"tag_id": "tag-b"}],
            }
        ],
    },
]

STORED: dict[str, Any] = {
    "payload_id": "p1",
    "payload_type": "Command",
    "payload_name": "Chrome version check",
    "payload_description": "Old text",
    "payload_platforms": ["Windows"],
    "command_executor": "psh",
    "command_content": "Get-Item chrome.exe",
    "payload_execution_arch": "x86_64",
    "payload_expectations": ["VULNERABILITY"],
    "payload_expected_security_platforms": {"DETECTION": ["EDR"]},
    "payload_arguments": [{"key": "path", "type": "text", "default_value": "C:\\"}],
    "payload_prerequisites": [],
    "payload_cleanup_executor": None,
    "payload_cleanup_command": None,
    "payload_output_parsers": PARSERS,
    "payload_detection_remediations": [
        {
            "detection_remediation_id": "dr1",
            "detection_remediation_payload_id": "p1",
            "detection_remediation_security_platform": "sp1",
            "detection_remediation_values": "query",
            "author_rule": "HUMAN",
            "detection_remediation_created_at": "2026-11-01T00:00:00Z",
        }
    ],
    "payload_tags": ["ai-fork-src:src1"],
    "payload_attack_patterns": [{"attack_pattern_id": "ap1"}],
    "payload_domains": ["d1"],
    "payload_status": "VERIFIED",
    "payload_source": "MANUAL",
    "payload_created_at": "2026-11-01T00:00:00Z",
}


class _Resp:
    def __init__(self, data: Any) -> None:
        self._data = data

    def json(self) -> Any:
        return self._data


class _Api:
    """GET answers the stored payload, PUT records the body and answers it saved.

    ``put_answer`` replaces the PUT answer: the old payload (a 200 that applied
    nothing), a new version under another id, or ``{}`` (no payload in the answer).
    """

    def __init__(self, stored: Any, put_answer: Any = None, contracts: Any = None) -> None:
        self.stored = stored
        self.put_answer = put_answer
        self.contracts = contracts if contracts is not None else []
        self.calls: list[dict[str, Any]] = []

    async def __call__(
        self, base_url: str, headers: Any, method: str, path: str, action: str, **kw: Any
    ) -> tuple[_Resp, None]:
        self.calls.append({"method": method, "path": path, "json": kw.get("json"), "kw": kw})
        if method == "get":
            return _Resp(self.stored), None
        if method == "post":
            return _Resp({"content": self.contracts}), None
        if self.put_answer is not None:
            return _Resp(self.put_answer), None
        return _Resp({**(kw.get("json") or {}), "payload_id": "p1"}), None


async def _call(monkeypatch: pytest.MonkeyPatch, api: Any, **arguments: Any) -> Any:
    from app.integrations.providers.openaev import testing

    monkeypatch.setattr(testing, "_api", api)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    return await executor.execute_tool(
        ToolCall(
            id="call-update",
            name="manage_openaev_payload",
            arguments={"action": "update", "payload_id": "p1", **arguments},
        )
    )


def _put(api: _Api) -> dict[str, Any]:
    puts = [c for c in api.calls if c["method"] == "put"]
    assert len(puts) == 1, api.calls
    return puts[0]["json"]


async def test_a_description_change_keeps_every_stored_field(monkeypatch):
    api = _Api(STORED)
    result = await _call(monkeypatch, api, description="New text")
    assert not result.is_error, result.content
    assert api.calls[0]["method"] == "get"
    body = _put(api)
    assert body["payload_description"] == "New text"
    assert body["payload_name"] == "Chrome version check"
    assert body["payload_platforms"] == ["Windows"]
    assert body["command_executor"] == "psh"
    assert body["command_content"] == "Get-Item chrome.exe"
    assert body["payload_execution_arch"] == "x86_64"
    assert body["payload_expectations"] == ["VULNERABILITY"]
    assert body["payload_expected_security_platforms"] == {"DETECTION": ["EDR"]}
    assert body["payload_arguments"] == STORED["payload_arguments"]
    assert body["payload_tags"] == ["ai-fork-src:src1"]
    assert body["payload_attack_patterns"] == ["ap1"]
    assert body["payload_domains"] == ["d1"]
    assert len(body["payload_output_parsers"]) == 2
    tags = [
        element["contract_output_element_tags"]
        for parser in body["payload_output_parsers"]
        for element in parser["output_parser_contract_output_elements"]
    ]
    assert tags == [["tag-a"], ["tag-b"]]
    assert body["payload_detection_remediations"] == [
        {
            "detection_remediation_id": "dr1",
            "detection_remediation_security_platform": "sp1",
            "detection_remediation_values": "query",
            "author_rule": "HUMAN",
        }
    ]
    # Only the description changed against what the payload held.
    changed = {k for k in body if body[k] != STORED.get(k)}
    assert changed <= {
        "payload_description",
        "payload_attack_patterns",
        "payload_detection_remediations",
    }


async def test_an_update_without_name_never_sends_a_blank_name(monkeypatch):
    api = _Api(STORED)
    result = await _call(monkeypatch, api, description="New text")
    assert not result.is_error, result.content
    assert _put(api)["payload_name"] == "Chrome version check"

    nameless = {**STORED, "payload_name": ""}
    api = _Api(nameless)
    result = await _call(monkeypatch, api, description="New text")
    assert "payload_name (pass name)" in result.content
    assert not [c for c in api.calls if c["method"] == "put"]


async def test_the_caller_fields_win_over_the_stored_ones(monkeypatch):
    api = _Api(STORED)
    result = await _call(
        monkeypatch,
        api,
        name="Renamed",
        config='{"command_content": "Get-Item msedge.exe", "payload_tags": []}',
    )
    assert not result.is_error, result.content
    body = _put(api)
    assert body["payload_name"] == "Renamed"
    assert body["command_content"] == "Get-Item msedge.exe"
    assert body["payload_tags"] == []
    assert body["command_executor"] == "psh"


async def test_a_blank_platform_list_keeps_the_stored_platforms(monkeypatch):
    api = _Api(STORED)
    result = await _call(monkeypatch, api, config='{"payload_platforms": []}')
    assert not result.is_error, result.content
    assert _put(api)["payload_platforms"] == ["Windows"]


async def test_a_200_with_the_old_payload_is_reported_as_not_applied(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _Api(STORED, put_answer=STORED)
    result = await _call(monkeypatch, api, description="New text")
    assert result.is_error, result.content
    assert "without applying it" in result.content
    assert "'New text'" in result.content
    assert "'Old text'" in result.content
    assert "Updated payload" not in result.content


async def test_an_answer_without_a_payload_is_checked_by_a_read_back(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _Api(STORED, put_answer={})
    result = await _call(monkeypatch, api, description="New text")
    assert result.is_error, result.content
    assert [c["method"] for c in api.calls] == ["get", "put", "get"]
    assert "'Old text'" in result.content


def _contract(contract_id: str, payload_id: str) -> dict[str, Any]:
    return {"injector_contract_id": contract_id, "injector_contract_payload": {"payload_id": payload_id}}


async def test_a_new_version_names_the_new_payload_id(monkeypatch: pytest.MonkeyPatch) -> None:
    version = {**STORED, "payload_id": "p2", "payload_description": "New text", "payload_version": "1.1.0"}
    api = _Api(STORED, put_answer=version)
    result = await _call(monkeypatch, api, description="New text")
    assert not result.is_error, result.content
    assert "Saved as a new version: payload p2 (version 1.1.0)" in result.content
    assert "Payload p1 and its injector contract are kept unchanged" in result.content
    assert "could not be found" in result.content
    assert "now runs" not in result.content
    assert "Updated payload p1" not in result.content


async def test_a_new_version_names_its_own_injector_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    """xtm-one #3118: the new version runs on a NEW contract, the old contract keeps the old payload."""
    version = {**STORED, "payload_id": "p2", "payload_description": "New text", "payload_version": "1.1.0"}
    contracts = [_contract("c-other", "p9"), _contract("c1", "p1"), _contract("c2", "p2")]
    api = _Api(STORED, put_answer=version, contracts=contracts)
    result = await _call(monkeypatch, api, description="New text")
    assert not result.is_error, result.content
    assert [c["method"] for c in api.calls] == ["get", "put", "post"]
    search = api.calls[2]
    assert search["path"] == "/api/injector_contracts/search"
    assert search["json"]["textSearch"] == "Chrome version check"
    assert "payload p2 (version 1.1.0) runs on injector contract c2" in result.content
    assert "Payload p1 and its injector contract c1 are kept unchanged" in result.content
    assert "delete both payloads (p1 and p2)" in result.content
    assert "now runs" not in result.content
    assert "c-other" not in result.content


async def test_an_update_in_place_searches_no_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _Api(STORED, contracts=[_contract("c1", "p1")])
    result = await _call(monkeypatch, api, description="New text")
    assert result.content == "Updated payload p1."
    assert [c["method"] for c in api.calls] == ["get", "put"]


def test_the_outcome_never_says_the_old_contract_runs_the_new_payload() -> None:
    from app.integrations.providers.openaev.testing import \
        payload_update_outcome

    answered = {"payload_id": "p2"}
    text = payload_update_outcome("p1", {}, answered, contracts={"p1": "c1", "p2": "c2"})
    assert text.startswith("Saved as a new version: payload p2 runs on injector contract c2.")
    assert "its injector contract c1 are kept unchanged" in text
    assert "now runs" not in text
    assert payload_update_outcome("p1", {}, {"payload_id": "p1"}) == "Updated payload p1."


async def test_an_applied_update_in_place_reports_the_same_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _Api(STORED)
    result = await _call(monkeypatch, api, description="New text")
    assert not result.is_error, result.content
    assert result.content == "Updated payload p1."


def test_a_threat_arsenal_update_names_the_new_payload_version() -> None:
    from app.integrations.providers.openaev.threat_arsenal import \
        _new_payload_version_line

    before = {"injector_contract_id": "a1", "action_payload": {"payload_id": "p1"}}
    after = {"injector_contract_id": "a2", "action_payload": {"payload_id": "p2"}}
    line = _new_payload_version_line(before, after)
    assert "payload p2 runs on the new action a2" in line
    assert "the action id changed from a1 to a2" in line
    assert "action a1 and payload p1 are kept unchanged" in line
    assert "now runs" not in line
    same_id = _new_payload_version_line(before, {**after, "injector_contract_id": "a1"})
    assert "its own new action" in same_id
    assert _new_payload_version_line(before, before) == ""
    assert _new_payload_version_line({}, after) == ""


def test_a_stored_null_expectation_list_is_sent_empty():
    body, refusal = payload_update_body({**STORED, "payload_expectations": None}, {})
    assert not refusal
    assert body["payload_expectations"] == []


def test_an_unreadable_stored_payload_refuses_the_update():
    body, refusal = payload_update_body(None, {"payload_description": "x"})
    assert body == {}
    assert "Nothing was written" in refusal


async def test_a_server_error_quotes_the_openaev_answer(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=STORED)
        return httpx.Response(
            500,
            json={"message": "Command executor cannot be null for a Command payload"},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def api(base_url, headers, method, path, action, **kw):
        return await _common._api(base_url, {}, method, path, action, client=client, **kw)

    result = await _call(monkeypatch, api, description="New text")
    await client.aclose()
    assert "Command executor cannot be null for a Command payload" in result.content
    assert "temporarily unavailable" not in result.content


@pytest.mark.parametrize("status", [502, 503, 504])
async def test_a_gateway_error_keeps_the_generic_outage_line(monkeypatch, status):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=STORED)
        return httpx.Response(status, json={"message": "upstream connect error"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def api(base_url, headers, method, path, action, **kw):
        return await _common._api(base_url, {}, method, path, action, client=client, **kw)

    result = await _call(monkeypatch, api, description="New text")
    await client.aclose()
    assert "upstream connect error" not in result.content
    assert "change what is sent" not in result.content
