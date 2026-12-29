"""The exposure briefing links a CTEM case on the XTM One host (#3063).

The Exposure Briefing Analyst composed a ``ctem_case`` finding's link from "the platform
base URL in your context", and the only base URLs in its run are the products': the case
page landed on the OpenCTI host, where it does not exist. The case reads now serve the
case page built from ``FRONTEND_URL`` and the prompt and schema tell the analyst to copy it.
"""

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents.builtin_agents import _EXPOSURE_BRIEFING_PROMPT, _EXPOSURE_BRIEFING_SCHEMA
from app.core.config import settings
from app.services.builtin_tools import ctem_cases

CASE = uuid.UUID("11111111-2222-3333-4444-555555555555")


def test_the_case_page_is_built_on_the_xtm_one_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "frontend_url", "https://one.example/")
    assert ctem_cases.case_page_url(CASE) == f"https://one.example/ctem/cases/{CASE}"
    assert ctem_cases.case_page_url(str(CASE)) == f"https://one.example/ctem/cases/{CASE}"


def test_no_frontend_url_serves_no_case_page(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "frontend_url", "")
    assert ctem_cases.case_page_url(CASE) == ""


@pytest.mark.asyncio
async def test_get_ctem_case_serves_the_case_page(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.cases import case_routing as ctem_case_routing
    from app.services.ctem.decisions import gate_order as ctem_gate_order
    from app.services.ctem.validation import validation_scopes as ctem_validation_scopes

    async def _places(_db: Any, _ids: Any) -> dict[str, Any]:
        return {}

    async def _decisions(_case_id: str, *, user_id: str, **_kwargs: Any) -> list[dict[str, Any]]:
        return []

    async def _scopes(_db: Any, _case: Any, _rendered: Any) -> None:
        return None

    monkeypatch.setattr(ctem_case_routing, "catch_up_places", _places)
    monkeypatch.setattr(ctem_gate_order, "pending_decisions", _decisions)
    monkeypatch.setattr(ctem_validation_scopes, "for_case", _scopes)
    monkeypatch.setattr(settings, "frontend_url", "https://one.example")
    case = SimpleNamespace(id=CASE, validations=[], remediation_kind="config", product_label=None, fixed_version=None)
    extra = await ctem_cases.case_read_extra(None, case, {"issues": []}, None, user_id="u-1")  # type: ignore[arg-type]
    assert extra["url"] == f"https://one.example/ctem/cases/{CASE}"


def test_the_prompt_links_a_case_finding_with_the_case_tool_url() -> None:
    text = " ".join(_EXPOSURE_BRIEFING_PROMPT.split())
    assert "the `url` that `list_ctem_cases` or `get_ctem_case` returned for that case, copied as is" in text
    assert "never composed and never on an OpenCTI or OpenAEV host" in text
    # "The platform base URL" named two hosts: it no longer appears anywhere in the prompt.
    assert "platform base URL" not in text
    assert "never built from a base URL and an id" in text
    assert "from that product's base URL" not in text


def test_the_schema_tells_the_analyst_to_copy_the_case_url() -> None:
    item = _EXPOSURE_BRIEFING_SCHEMA["properties"]["key_findings"]["items"]
    description = " ".join(item["properties"]["source_ref"]["properties"]["url"]["description"].split())
    assert "the `link` or `url` a tool returned for it in this run, copied as is" in description
    assert "CTEM case" in description
    assert "platform base URL" not in description
