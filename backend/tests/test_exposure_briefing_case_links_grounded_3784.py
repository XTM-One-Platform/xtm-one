"""The exposure briefing's CTEM case links are built, not trusted (#3784).

A ``ctem_case`` finding published ``https://ctem.ctem.<host>/ctem/cases/<id>".replace("ctem.ctem``
in ``source_ref.url``, with an unknown ``ctem`` key beside it: the model wrote the link by hand and
nothing after it checked an XTM One case page. The platform now writes the case page from the run's
own case reads, the link guard covers the XTM One case route, and the schema closes ``source_ref``.
"""

import json
import uuid
from typing import Any

import pytest
from jsonschema import ValidationError, validate

from app.agents.builtin_agents import _EXPOSURE_BRIEFING_SCHEMA
from app.core.config import settings
from app.llm.base import ChatMessage
from app.services.builtin_tools import ctem_cases
from app.services.structured_output import emit_repaired_json
from app.services.url_guard import guard_json_urls

CASE = "11111111-2222-3333-4444-555555555555"
OTHER = "66666666-7777-8888-9999-000000000000"
MANGLED = f'https://ctem.ctem.one.example/ctem/cases/{CASE}".replace("ctem.ctem'


@pytest.fixture(autouse=True)
def _frontend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "frontend_url", "https://one.example")
    monkeypatch.setattr(settings, "url_guard_enabled", True)


def _briefing(*findings: dict[str, Any]) -> dict[str, Any]:
    return {
        "headline": "h",
        "summary": "s",
        "posture_trend": "stable",
        "coverage": {"opencti": False, "openaev": False},
        "key_findings": list(findings),
        "recommended_focus": "f",
    }


def _case_reads() -> list[ChatMessage]:
    listed = {
        "cases": [{"id": CASE, "title": "Patch the VPN gateway", "url": f"https://one.example/ctem/cases/{CASE}"}]
    }
    return [
        ChatMessage(role="assistant", content=""),
        ChatMessage(role="tool", name="list_ctem_cases", tool_call_id="c1", content=json.dumps(listed)),
    ]


def _finding(ref: dict[str, Any], source: str = "ctem_case") -> dict[str, Any]:
    return {"title": "Respond to the case", "severity": "high", "source": source, "source_ref": ref}


def _publish(payload: dict[str, Any], messages: list[ChatMessage]) -> dict[str, Any]:
    repaired = emit_repaired_json(json.dumps(payload), _EXPOSURE_BRIEFING_SCHEMA, log_context="test")
    assert repaired is not None
    grounded = ctem_cases.ground_case_links(repaired, _EXPOSURE_BRIEFING_SCHEMA, messages)
    out: dict[str, Any] = json.loads(grounded or "")
    return out


def test_a_mangled_case_link_is_published_as_the_case_page() -> None:
    out = _publish(_briefing(_finding({"label": "Patch the VPN gateway", "url": MANGLED})), _case_reads())
    assert out["key_findings"][0]["source_ref"]["url"] == ctem_cases.case_page_url(CASE)


def test_a_case_link_found_by_its_title_is_the_case_page() -> None:
    out = _publish(_briefing(_finding({"label": " patch the  VPN gateway", "url": "https://x/y"})), _case_reads())
    assert out["key_findings"][0]["source_ref"]["url"] == f"https://one.example/ctem/cases/{CASE}"


def test_a_case_not_read_in_the_run_has_no_url() -> None:
    ref = {"label": "Some other case", "url": f"https://one.example/ctem/cases/{OTHER}"}
    out = _publish(_briefing(_finding(ref)), _case_reads())
    assert "url" not in out["key_findings"][0]["source_ref"]
    assert out["key_findings"][0]["source_ref"]["label"] == "Some other case"


def test_a_product_finding_keeps_its_link() -> None:
    ref = {"label": "APT29", "url": f"https://cti.example/dashboard/id/{OTHER}"}
    out = _publish(_briefing(_finding(ref, source="opencti")), _case_reads())
    assert out["key_findings"][0]["source_ref"] == ref


def test_an_unknown_source_ref_key_is_dropped() -> None:
    ref = {"label": "x", "url": f"https://one.example/ctem/cases/{CASE}", "ctem": ""}
    out = _publish(_briefing(_finding(ref)), _case_reads())
    assert set(out["key_findings"][0]["source_ref"]) == {"label", "url"}


def test_the_schema_closes_source_ref_and_takes_one_link() -> None:
    ok = _finding({"label": "x", "url": f"https://one.example/ctem/cases/{CASE}"})
    validate(_briefing(ok), _EXPOSURE_BRIEFING_SCHEMA)
    with pytest.raises(ValidationError):
        validate(_briefing(_finding({"label": "x", "url": "u", "ctem": ""})), _EXPOSURE_BRIEFING_SCHEMA)
    with pytest.raises(ValidationError):
        validate(_briefing(_finding({"label": "x", "url": MANGLED})), _EXPOSURE_BRIEFING_SCHEMA)


def test_the_case_reads_are_found_under_a_prefixed_tool_name() -> None:
    read = {"id": OTHER.upper(), "title": "Rotate keys", "url": ""}
    messages = [ChatMessage(role="tool", name="ctem__get_ctem_case", tool_call_id="c2", content=json.dumps(read))]
    assert ctem_cases.cases_read(messages) == {OTHER: "Rotate keys"}


def test_a_schema_without_the_keyword_is_left_alone() -> None:
    text = json.dumps(_briefing(_finding({"label": "x", "url": MANGLED})))
    assert ctem_cases.ground_case_links(text, {"type": "object"}, _case_reads()) == text


def test_the_guard_repairs_a_doubled_case_host() -> None:
    text = json.dumps({"source_ref": {"url": f"https://ctem.ctem.one.example/ctem/cases/{CASE}"}})
    out = json.loads(guard_json_urls(text, []))
    assert out["source_ref"]["url"] == f"https://one.example/ctem/cases/{CASE}"


def test_the_guard_drops_a_malformed_case_link_from_a_structured_field() -> None:
    text = json.dumps({"source_ref": {"label": "x", "url": MANGLED}})
    out = json.loads(guard_json_urls(text, []))
    assert out == {"source_ref": {"label": "x"}}


def test_the_guard_keeps_a_well_formed_case_link_and_other_hosts() -> None:
    good = f"https://one.example/ctem/cases/{CASE}"
    foreign = f"https://elsewhere.example/ctem/cases/{CASE}"
    text = json.dumps({"a": good, "b": foreign})
    assert guard_json_urls(text, []) == text


def test_without_frontend_url_the_case_route_is_not_guarded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "frontend_url", "")
    text = json.dumps({"source_ref": {"url": MANGLED}})
    assert guard_json_urls(text, []) == text


def test_a_relative_case_path_is_put_on_the_xtm_one_host() -> None:
    text = json.dumps({"url": f"/ctem/cases/{str(uuid.UUID(CASE)).upper()}"})
    assert json.loads(guard_json_urls(text, []))["url"] == f"https://one.example/ctem/cases/{CASE}"
