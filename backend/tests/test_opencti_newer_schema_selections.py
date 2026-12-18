"""OpenCTI fields newer than the oldest supported platform never break a read.

The Vulnerability fragment selects the SSVC decision points, which OpenCTI
added after the 7.260811 LTS. A platform without them refuses the whole
document ("Cannot query field"), so ``_graphql`` sends it again without that
selection, remembers the refusal for the platform, and the agent still gets the
entity. A platform with them shows the SSVC values in the entity details.
"""

from typing import Any

import pytest

from app.integrations.providers.opencti import _common as opencti_common
from app.integrations.providers.opencti import build_tools
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://octi.test||token"
SSVC = opencti_common._NEWER_SCHEMA_SELECTIONS[0]
REFUSAL = 'Cannot query field "x_opencti_ssvc_exploitation" on type "Vulnerability".'

VULNERABILITY = {
    "id": "v1",
    "entity_type": "Vulnerability",
    "standard_id": "vulnerability--0b4ac5b4-3c9f-5f8e-9f5c-1d2c3b4a5e6f",
    "name": "CVE-2026-12345",
    "x_opencti_cvss_base_score": 9.8,
    "x_opencti_cvss_base_severity": "CRITICAL",
    "x_opencti_epss_score": 0.91,
    "x_opencti_cisa_kev": True,
}


class _Resp:
    def __init__(self, payload: dict, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code

    def json(self) -> dict:
        return self._payload


@pytest.fixture(autouse=True)
def _no_remembered_refusals(monkeypatch):
    monkeypatch.setattr(opencti_common, "_refused_selections", {})


def _stub(monkeypatch, *, knows_ssvc: bool, refusal_as_http_400: bool = False) -> list[str]:
    """Answer GetEntity like an OpenCTI with or without the SSVC fields; returns the queries sent."""
    sent: list[str] = []

    async def _fake_safe_request(client, method, url, provider, action, **kwargs):
        query = kwargs["json"]["query"]
        sent.append(query)
        if SSVC in query and not knows_ssvc:
            if refusal_as_http_400:
                return _Resp({}, 400), f"Error: OpenCTI rejected the request to {action} - bad request. {REFUSAL}"
            return _Resp({"errors": [{"message": REFUSAL}]}), None
        node: dict[str, Any] = dict(VULNERABILITY)
        if knows_ssvc:
            node |= {
                "x_opencti_ssvc_exploitation": "active",
                "x_opencti_ssvc_automatable": "yes",
                "x_opencti_ssvc_technical_impact": "total",
            }
        return _Resp({"data": {"stixCoreObject": node}}), None

    monkeypatch.setattr(opencti_common, "safe_request", _fake_safe_request)
    return sent


async def _get_entity() -> Any:
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor, autonomous=False)
    return await executor.execute_tool(ToolCall(id="c1", name="get_opencti_entity", arguments={"entity_id": "v1"}))


def test_every_newer_selection_is_spelled_as_in_the_fragment():
    for selection in opencti_common._NEWER_SCHEMA_SELECTIONS:
        assert selection in opencti_common._SDO_INLINE_FIELDS


async def test_a_platform_with_ssvc_shows_the_decision_points(monkeypatch):
    sent = _stub(monkeypatch, knows_ssvc=True)
    result = await _get_entity()
    assert not result.is_error, result.content
    assert "SSVC: Exploitation active, Automatable yes, Technical Impact total" in result.content
    assert len(sent) == 1


@pytest.mark.parametrize("as_http_400", [False, True], ids=["graphql-error", "http-400"])
async def test_a_platform_without_ssvc_still_answers_the_entity(monkeypatch, as_http_400):
    sent = _stub(monkeypatch, knows_ssvc=False, refusal_as_http_400=as_http_400)
    result = await _get_entity()
    assert not result.is_error, result.content
    assert "CVE-2026-12345" in result.content
    assert "CISA KEV: Yes" in result.content
    assert "SSVC" not in result.content
    assert [SSVC in q for q in sent] == [True, False]

    # The refusal is remembered: the next read goes out without the selection at once.
    sent.clear()
    result = await _get_entity()
    assert not result.is_error, result.content
    assert [SSVC in q for q in sent] == [False]


async def test_a_refusal_naming_another_field_is_reported_not_retried(monkeypatch):
    sent: list[str] = []

    async def _fake_safe_request(client, method, url, provider, action, **kwargs):
        sent.append(kwargs["json"]["query"])
        return _Resp(
            {"errors": [{"message": 'Cannot query field "x_opencti_cvss_base_score" on type "Vulnerability".'}]}
        ), None

    monkeypatch.setattr(opencti_common, "safe_request", _fake_safe_request)
    result = await _get_entity()
    assert "Cannot query field" in result.content
    assert len(sent) == 1
    assert opencti_common._refused_selections == {}
