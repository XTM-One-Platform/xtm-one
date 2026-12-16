"""#5970: a converted rule is never named after its pattern.

The Detection Rule Converter answers items with ``rule_name`` / ``converted_rule``
while ``create_opencti_indicators_from_collected`` reads ``name`` / ``pattern`` by
default; an item without a name was created with its rule text as its name. The
seeded Threat Hunt Creator now passes the converter's keys as ``field_map``, the
tool reads those keys when unmapped and says so, and an item with no name fails
naming the key, nothing written. Pinned against a stubbed ``_graphql``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app.integrations.providers.opencti import knowledge
from app.tools.base import CallableToolExecutor

TOOL = "create_opencti_indicators_from_collected"
_KQL = "DeviceNetworkEvents | where RemoteUrl has 'evil.example' | project Timestamp"
_PERSONAS = Path(__file__).resolve().parents[1] / "app" / "agents" / "seed_data" / "agent_persona"
_CONTRACT = '`field_map: {"name": "rule_name", "pattern": "converted_rule"}`'


def _stub(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    created: list[dict[str, Any]] = []

    async def graphql(client: Any, base_url: str, headers: Any, query: str, variables: Any = None, **_kw: Any):
        if "indicatorAdd" in query:
            created.append(variables["input"])
            return {"indicatorAdd": {"id": f"created-{len(created)}", "name": variables["input"]["name"]}}, None
        if "SourceConfidence" in query:
            return {"stixCoreObjects": {"edges": [], "pageInfo": {"hasNextPage": False}}}, None
        return {}, "Error: not stubbed"

    monkeypatch.setattr(knowledge, "_graphql", graphql)
    return created


def _handler() -> Any:
    executor = CallableToolExecutor()
    knowledge.register_knowledge("https://cti.example.test", {}, executor, live_writes=True)
    return executor._handlers[TOOL]


def _item(**extra: Any) -> dict[str, Any]:
    return {"rule_name": "R1", "converted_rule": _KQL, "source_indicator_ids": ["S"], **extra}


@pytest.mark.asyncio
async def test_converter_keys_without_field_map_are_read_and_named(monkeypatch: pytest.MonkeyPatch) -> None:
    created = _stub(monkeypatch)
    answer = await _handler()(items=[_item()], pattern_type="kql", link_sources=False)
    assert [(c["name"], c["pattern"]) for c in created] == [("R1", _KQL)]
    assert "name read from 'rule_name'" in answer and "pattern read from 'converted_rule'" in answer


@pytest.mark.asyncio
async def test_field_map_creates_the_rule_under_its_name(monkeypatch: pytest.MonkeyPatch) -> None:
    created = _stub(monkeypatch)
    answer = await _handler()(
        items=[_item()],
        pattern_type="kql",
        field_map={"name": "rule_name", "pattern": "converted_rule"},
        link_sources=False,
    )
    assert [(c["name"], c["pattern"]) for c in created] == [("R1", _KQL)]
    assert "read from" not in answer and "created 1" in answer


@pytest.mark.asyncio
async def test_an_item_with_no_name_fails_naming_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    created = _stub(monkeypatch)
    items = [{"converted_rule": _KQL, "source_indicator_ids": ["S"]}, {"title": "T", "query": _KQL}]
    answer = await _handler()(items=items, pattern_type="kql", link_sources=False)
    assert created == []
    assert "[0] failed: no 'name' on the item (keys: converted_rule, source_indicator_ids)" in answer
    assert "[1] failed: no 'name' / 'pattern' on the item (keys: query, title)" in answer
    # A mapped key that is absent is named as mapped, and no alias stands in for it.
    answer = await _handler()(items=[_item()], pattern_type="kql", field_map={"name": "title"}, link_sources=False)
    assert created == [] and "[0] failed: no 'title' on the item" in answer


@pytest.mark.asyncio
async def test_no_rule_is_named_after_its_pattern(monkeypatch: pytest.MonkeyPatch) -> None:
    created = _stub(monkeypatch)
    items = [_item(), {"converted_rule": _KQL}, {"name": "N", "pattern": _KQL}]
    await _handler()(items=items, pattern_type="kql", link_sources=False)
    assert [c["name"] for c in created] == ["R1", "N"]
    assert all(c["name"] != c["pattern"] for c in created)


def test_both_seeds_agree_on_the_converter_keys() -> None:
    hunt = (_PERSONAS / "opencti-threat-hunt-creator.md").read_text(encoding="utf-8")
    converter = (_PERSONAS / "opencti-detection-rule-converter.md").read_text(encoding="utf-8")
    # The hunt creator maps the converter's keys at create and in the repair.
    assert hunt.count(_CONTRACT) >= 2
    assert "`converted_rule`, `rule_name`" in hunt
    # The converter documents the same keys and the same mapping.
    for key in ("`converted_rule`", "`rule_name`", _CONTRACT):
        assert key in converter
    assert knowledge._CONVERTER_ALIASES == {"name": "rule_name", "pattern": "converted_rule"}
