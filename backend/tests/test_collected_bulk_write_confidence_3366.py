"""#3366: ``create_opencti_indicators_from_collected`` sets confidence.

Converted rules were stored at confidence 100 (OpenCTI's default, the writing
account's maximum) because the bulk writer never passed one. The call-level
``confidence``, an item's own value (``field_map`` key ``confidence``), the
inherited minimum of the item's ``source_indicator_ids`` and the update-mode
patch are pinned here against a stubbed ``_graphql`` (never real HTTP).
"""

from __future__ import annotations

from typing import Any

import pytest

from app.integrations.providers.opencti import knowledge
from app.integrations.providers.opencti.collected_writes import confidence_value
from app.tools.base import CallableToolExecutor

TOOL = "create_opencti_indicators_from_collected"


def _stub(monkeypatch: pytest.MonkeyPatch, sources: dict[str, int] | None = None) -> list[tuple[str, dict[str, Any]]]:
    """Record every mutation sent; answer source confidence reads from *sources*."""
    sent: list[tuple[str, dict[str, Any]]] = []
    created = iter(range(1, 1000))

    async def graphql(client: Any, base_url: str, headers: Any, query: str, variables: Any = None, **_kw: Any):
        if "indicatorAdd" in query:
            sent.append(("create", variables["input"]))
            return {"indicatorAdd": {"id": f"created-{next(created)}", "name": variables["input"]["name"]}}, None
        if "SourceConfidence" in query:
            sent.append(("read", dict(variables)))
            ids = variables["filters"]["filters"][0]["values"]
            edges = [
                {"node": {"id": source, "confidence": (sources or {})[source]}}
                for source in ids
                if (sources or {}).get(source) is not None
            ]
            return {"stixCoreObjects": {"edges": edges, "pageInfo": {"hasNextPage": False}}}, None
        if "RulesDerivedFrom" in query:
            # #5968: the item's sources have one converted rule, ``rule-r``.
            edges = [
                {"node": {"from": {"id": "rule-r", "entity_type": "Indicator"}, "to": {"id": s}}}
                for s in variables["toId"]
            ]
            return {"stixCoreRelationships": {"edges": edges}}, None
        if "fieldPatch" in query:
            sent.append(("patch", {"id": variables["id"], **variables["input"][0]}))
            return {"stixDomainObjectEdit": {"fieldPatch": {"id": variables["id"], "entity_type": "Indicator"}}}, None
        return {}, "Error: not stubbed"

    monkeypatch.setattr(knowledge, "_graphql", graphql)
    return sent


def _handler() -> Any:
    executor = CallableToolExecutor()
    # Live writes: the draft gate is not under test here (it wraps the handler).
    knowledge.register_knowledge("https://cti.example.test", {}, executor, live_writes=True)
    return executor._handlers[TOOL]


def _rule(i: int, **extra: Any) -> dict[str, Any]:
    return {"name": f"rule-{i}", "pattern": f"title: rule {i}", "source_indicator_ids": [f"src-{i}"], **extra}


def _creates(sent: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
    return [payload for kind, payload in sent if kind == "create"]


@pytest.mark.asyncio
async def test_call_level_confidence_reaches_every_create(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _stub(monkeypatch)
    answer = await _handler()(items=[_rule(0), _rule(1)], pattern_type="sigma", confidence=50)
    assert [c["confidence"] for c in _creates(sent)] == [50, 50]
    assert "created 2" in answer and "confidence 50" in answer
    # A given confidence never reads the sources.
    assert not [kind for kind, _ in sent if kind == "read"]


@pytest.mark.asyncio
async def test_item_confidence_wins_and_an_invalid_one_fails_that_item(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _stub(monkeypatch)
    items = [_rule(0, confidence=40), _rule(1, confidence="abc"), _rule(2, level=30)]
    answer = await _handler()(items=items, pattern_type="sigma", confidence=50, field_map={})
    assert [c["confidence"] for c in _creates(sent)] == [40, 50]
    assert "[1] failed: confidence must be an integer from 0 to 100" in answer
    # field_map names another item key for confidence.
    sent.clear()
    await _handler()(items=[_rule(3, level=30)], pattern_type="sigma", field_map={"confidence": "level"})
    assert [c["confidence"] for c in _creates(sent)] == [30]


@pytest.mark.asyncio
async def test_invalid_call_level_confidence_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _stub(monkeypatch)
    answer = await _handler()(items=[_rule(0)], pattern_type="sigma", confidence=150)
    assert answer.startswith("Error: confidence must be an integer from 0 to 100") and sent == []


@pytest.mark.asyncio
async def test_update_mode_patches_confidence_on_each_target(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _stub(monkeypatch)
    item = {"pattern": "title: fixed", "source_indicator_ids": ["ind-a", "ind-b"]}
    await _handler()(items=[item], mode="update", confidence=50)
    patches = [p for kind, p in sent if kind == "patch" and p["key"] == "confidence"]
    # Matched by its sources, each item patches the rules derived from them (#5968).
    assert [(p["id"], p["value"]) for p in patches] == [("rule-r", ["50"])]
    # No confidence given: update mode leaves it alone.
    sent.clear()
    await _handler()(items=[item], mode="update")
    assert not [p for kind, p in sent if kind == "patch" and p["key"] == "confidence"]


@pytest.mark.asyncio
async def test_unset_confidence_inherits_the_minimum_of_the_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _stub(monkeypatch, sources={"src-a": 60, "src-b": 50})
    item = {"name": "r", "pattern": "title: r", "source_indicator_ids": ["src-a", "src-b"]}
    answer = await _handler()(items=[item], pattern_type="sigma")
    assert [c["confidence"] for c in _creates(sent)] == [50]
    assert "confidence 50 (inherited, min of 2 sources)" in answer


@pytest.mark.asyncio
async def test_unreadable_sources_leave_confidence_unset_and_say_so(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _stub(monkeypatch, sources={})
    answer = await _handler()(items=[_rule(0)], pattern_type="sigma")
    assert "confidence" not in _creates(sent)[0]
    assert "confidence unset (OpenCTI default)" in answer


def test_confidence_value_bounds() -> None:
    assert confidence_value(None) == (None, None)
    assert confidence_value("") == (None, None)
    assert confidence_value(0) == (0, None)
    assert confidence_value("75") == (75, None)
    assert confidence_value(50.0) == (50, None)
    for bad in (101, -1, True, 50.5, "high"):
        value, problem = confidence_value(bad)
        assert value is None and problem
