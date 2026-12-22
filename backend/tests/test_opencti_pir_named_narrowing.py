"""The PIR query tools name the arguments that narrowed a result (xtm-one #6512).

An empty result under a search or a filter answered "No entities are flagged into
PIR ...", a false statement about the whole PIR, and the header of a non-empty one
let its total read as the size of the PIR.
"""

import json
from typing import Any

import pytest

import app.integrations.providers.opencti.pir as pir_mod
from app.tools.base import CallableToolExecutor, ToolCall, ToolDefinition

ENTITIES = "query_opencti_pir_entities"
RELATIONSHIPS = "query_opencti_pir_relationships"
WHOLE_PIR_EMPTY = {
    ENTITIES: "No entities are flagged into PIR pir-1.",
    RELATIONSHIPS: "No flagged relationships found for PIR pir-1.",
}
FILTERS = json.dumps(
    {"mode": "and", "filters": [{"key": ["name"], "values": ["CVE-2024-28545"]}], "filterGroups": []},
)
EMPTY_FILTERS = json.dumps({"mode": "and", "filters": [], "filterGroups": []})
NODES = {
    ENTITIES: {"id": "e1", "entity_type": "Malware", "representative": {"main": "Emotet"}},
    RELATIONSHIPS: {"id": "r1", "pir_score": 80, "fromId": "e1", "fromType": "Malware", "created_at": "2026-11-01"},
}


def _register(executor: CallableToolExecutor) -> list[ToolDefinition]:
    return pir_mod.register("https://demo.opencti.io", {}, executor)


async def _query(monkeypatch: pytest.MonkeyPatch, tool: str, *, matches: bool, **arguments: Any) -> str:
    async def fake(*_args: Any) -> tuple[dict[str, Any], None]:
        edges = [{"node": NODES[tool]}] if matches else []
        page = {"edges": edges, "pageInfo": {"globalCount": 12 if matches else 0}}
        return {"stixDomainObjects": page, "pirRelationships": page}, None

    monkeypatch.setattr(pir_mod, "_graphql", fake)
    executor = CallableToolExecutor()
    _register(executor)
    result = await executor.execute_tool(ToolCall(id="q", name=tool, arguments={"pir_id": "pir-1", **arguments}))
    return result.content


@pytest.mark.parametrize(
    ("tool", "argument", "value", "named"),
    [
        (ENTITIES, "search", "xyz", "search 'xyz'"),
        (ENTITIES, "entity_types", ["Campaign", "Malware"], "entity_types Campaign, Malware"),
        (ENTITIES, "filters", FILTERS, f"filters {FILTERS}"),
        (RELATIONSHIPS, "search", "xyz", "search 'xyz'"),
        (RELATIONSHIPS, "from_types", ["Campaign"], "from_types Campaign"),
        (RELATIONSHIPS, "from_id", ["e9"], "from_id e9"),
        (RELATIONSHIPS, "confidences", [80, 90], "confidences 80, 90"),
        (RELATIONSHIPS, "filters", FILTERS, f"filters {FILTERS}"),
        (RELATIONSHIPS, "start_date", "2026-12-01", "start_date '2026-12-01'"),
        (RELATIONSHIPS, "end_date", "2026-12-02", "end_date '2026-12-02'"),
        (RELATIONSHIPS, "after", "CUR2", "after 'CUR2'"),
    ],
)
async def test_an_empty_result_names_the_argument_that_matched_nothing(
    monkeypatch: pytest.MonkeyPatch, tool: str, argument: str, value: Any, named: str
) -> None:
    out = await _query(monkeypatch, tool, matches=False, **{argument: value})
    assert f"of PIR pir-1 matches {named}. This does not mean the PIR is empty" in out
    assert f"call again without {argument} to list" in out
    assert WHOLE_PIR_EMPTY[tool] not in out


async def test_every_argument_given_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    out = await _query(monkeypatch, ENTITIES, matches=False, search="xyz", entity_types=["Campaign"])
    assert out == (
        "No flagged entity of PIR pir-1 matches search 'xyz' and entity_types Campaign. This does not mean "
        "the PIR is empty: call again without search, entity_types to list its flagged entities."
    )


@pytest.mark.parametrize("tool", [ENTITIES, RELATIONSHIPS])
@pytest.mark.parametrize("arguments", [{}, {"search": ""}, {"filters": EMPTY_FILTERS}])
async def test_an_empty_pir_keeps_its_sentence(
    monkeypatch: pytest.MonkeyPatch, tool: str, arguments: dict[str, Any]
) -> None:
    assert await _query(monkeypatch, tool, matches=False, **arguments) == WHOLE_PIR_EMPTY[tool]


@pytest.mark.parametrize("tool", [ENTITIES, RELATIONSHIPS])
async def test_the_header_names_the_search(monkeypatch: pytest.MonkeyPatch, tool: str) -> None:
    narrowed = (await _query(monkeypatch, tool, matches=True, search="xyz")).splitlines()[0]
    assert "(1 shown of 12 matching search 'xyz'" in narrowed
    whole = (await _query(monkeypatch, tool, matches=True)).splitlines()[0]
    assert "1 shown of 12" in whole and "matching" not in whole


async def test_a_long_value_is_cut(monkeypatch: pytest.MonkeyPatch) -> None:
    out = await _query(monkeypatch, ENTITIES, matches=False, search="x" * 5000)
    assert "xxx..." in out and len(out) < 600


@pytest.mark.parametrize("tool", [ENTITIES, RELATIONSHIPS])
def test_the_search_argument_says_it_is_full_text(tool: str) -> None:
    definition = next(d for d in _register(CallableToolExecutor()) if d.name == tool)
    description = definition.input_schema["properties"]["search"]["description"]
    assert "full-text" in description and "use filters" in description
