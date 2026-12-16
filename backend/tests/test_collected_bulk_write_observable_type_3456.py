"""#3456: ``create_opencti_indicators_from_collected`` sets the main observable type per item.

One call-level ``x_opencti_main_observable_type`` used to be stamped on every
indicator of a collected list, so behavioural Sigma rules were typed
``Domain-Name`` like their domain-based neighbours, and update mode could not
patch the field back. Pinned against a stubbed ``_graphql`` (never real HTTP).
"""

from __future__ import annotations

from typing import Any

import pytest

from app.integrations.providers.opencti import knowledge
from app.integrations.providers.opencti.collected_writes import main_observable_type_of
from app.tools.base import CallableToolExecutor

TOOL = "create_opencti_indicators_from_collected"
OBS = "x_opencti_main_observable_type"


def _stub(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    sent: list[tuple[str, dict[str, Any]]] = []
    created = iter(range(1, 1000))

    async def graphql(
        client: Any, base_url: str, headers: Any, query: str, variables: Any = None, **_kw: Any
    ) -> tuple[dict[str, Any], str | None]:
        if "indicatorAdd" in query:
            sent.append(("create", variables["input"]))
            return {"indicatorAdd": {"id": f"created-{next(created)}", "name": variables["input"]["name"]}}, None
        if "SourceConfidence" in query:
            return {f"s{alias[2:]}": None for alias in variables}, None
        if "RulesDerivedFrom" in query:
            # #5968: each source has one converted rule, ``rule-of-<source>``.
            edges = [
                {"node": {"from": {"id": f"rule-of-{s}", "entity_type": "Indicator"}, "to": {"id": s}}}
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
    knowledge.register_knowledge("https://cti.example.test", {}, executor, live_writes=True)
    return executor._handlers[TOOL]


def _creates(sent: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
    return [payload for kind, payload in sent if kind == "create"]


def _sigma_list() -> list[dict[str, Any]]:
    domain = [
        {"name": f"domain-{i}", "pattern": f"title: domain {i}", "main_observable_type": "Domain-Name"}
        for i in range(3)
    ]
    behavioural = [{"name": f"behaviour-{i}", "pattern": f"title: behaviour {i}"} for i in range(6)]
    return domain + behavioural


@pytest.mark.asyncio
async def test_mixed_sigma_list_is_never_typed_by_the_call_level_value(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _stub(monkeypatch)
    answer = await _handler()(
        items=_sigma_list(),
        pattern_type="sigma",
        x_opencti_detection=True,
        x_opencti_main_observable_type="Domain-Name",
    )
    creates = _creates(sent)
    assert len(creates) == 9
    assert [c.get(OBS) for c in creates] == ["Domain-Name"] * 3 + [None] * 6
    assert "created 9" in answer
    assert answer.count("main observable type Domain-Name (item)") == 3
    assert answer.count("main observable type unset (the call-level value is not stamped") == 6


@pytest.mark.asyncio
async def test_item_value_wins_and_field_map_names_the_item_key(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _stub(monkeypatch)
    items = [{"name": "r", "pattern": "title: r", "observable": "Url"}]
    await _handler()(
        items=items,
        pattern_type="sigma",
        x_opencti_main_observable_type="Domain-Name",
        field_map={OBS: "observable"},
    )
    assert _creates(sent)[0][OBS] == "Url"


@pytest.mark.asyncio
async def test_untyped_list_still_takes_the_call_level_value(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _stub(monkeypatch)
    items = [{"name": "a", "pattern": "title: a"}, {"name": "b", "pattern": "title: b"}]
    answer = await _handler()(items=items, pattern_type="sigma", x_opencti_main_observable_type="Hostname")
    assert [c[OBS] for c in _creates(sent)] == ["Hostname", "Hostname"]
    assert "main observable type Hostname (call)" in answer


@pytest.mark.asyncio
async def test_update_mode_patches_the_main_observable_type(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _stub(monkeypatch)
    item = {"pattern": "title: fixed", "source_indicator_ids": ["ind-a"], "main_observable_type": "Url"}
    answer = await _handler()(items=[item], mode="update")
    patches = [p for kind, p in sent if kind == "patch" and p["key"] == OBS]
    assert [(p["id"], p["value"]) for p in patches] == [("rule-of-ind-a", ["Url"])]
    assert "main observable type Url (item)" in answer
    # No type on the item or the call: update mode leaves the field alone.
    sent.clear()
    await _handler()(items=[{"pattern": "title: fixed", "source_indicator_ids": ["ind-a"]}], mode="update")
    assert not [p for kind, p in sent if kind == "patch" and p["key"] == OBS]


@pytest.mark.asyncio
async def test_update_mode_clears_the_type_of_a_mistyped_behavioural_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    """Review of #3460: an explicit empty item value repairs a behavioural rule stamped Domain-Name."""
    sent = _stub(monkeypatch)
    item = {"pattern": "title: behaviour 0", "source_indicator_ids": ["ind-b"], "main_observable_type": ""}
    answer = await _handler()(items=[item], mode="update", x_opencti_main_observable_type="Domain-Name")
    patches = [p for kind, p in sent if kind == "patch" and p["key"] == OBS]
    assert [(p["id"], p["value"]) for p in patches] == [("rule-of-ind-b", [""])]
    assert "main observable type cleared (item)" in answer


@pytest.mark.asyncio
async def test_create_mode_never_stamps_the_call_value_on_an_explicitly_empty_item(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = _stub(monkeypatch)
    items = [{"name": "b", "pattern": "title: b", "main_observable_type": ""}]
    await _handler()(items=items, pattern_type="sigma", x_opencti_main_observable_type="Domain-Name")
    assert _creates(sent)[0].get(OBS) is None


def test_main_observable_type_of_rules() -> None:
    assert main_observable_type_of(" Url ", "Domain-Name", "sigma", True)[0] == "Url"
    assert main_observable_type_of("", "Domain-Name", "sigma", True)[0] == ""
    assert main_observable_type_of("", "Domain-Name", "sigma", False)[0] == "Domain-Name"
    assert main_observable_type_of("", "Domain-Name", "stix", True)[0] == "Domain-Name"
    assert main_observable_type_of("", "", "sigma", False) == ("", "main observable type unset")
