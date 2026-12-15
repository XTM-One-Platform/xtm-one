"""#3883: every OpenCTI write tool floors its markings to its sources; drafts are checked before a gate.

#3821 raised the markings of hunt-package rules only. A relationship, note,
indicator, container or entity created citing a TLP:AMBER+STRICT object with
TLP:CLEAR now ends TLP:AMBER+STRICT and says so; a stricter given marking is
kept. ``check_opencti_draft_markings`` lists a draft object marked lower than
an object it references, and the PIR desk runs it before filing a draft's
approval item. Pinned against a stubbed ``_graphql`` (never real HTTP).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from app.agents import opencti_pir_desk as pir
from app.agents.builtin_agents import BUILTIN_ASSIGNMENTS
from app.integrations.providers.opencti import knowledge
from app.integrations.providers.opencti.markings import (
    draft_marking_downgrades, statements_not_carried)
from app.tools.base import CallableToolExecutor

CLEAR = {"id": "m-clear", "standard_id": "", "definition": "TLP:CLEAR", "definition_type": "TLP", "x_opencti_order": 1}
AMBER_STRICT = {
    "id": "m-amber-strict",
    "standard_id": "",
    "definition": "TLP:AMBER+STRICT",
    "definition_type": "TLP",
    "x_opencti_order": 3,
}
RED = {"id": "m-red", "standard_id": "", "definition": "TLP:RED", "definition_type": "TLP", "x_opencti_order": 4}

_ADDS = ("stixCoreRelationshipAdd", "noteAdd", "indicatorAdd", "reportAdd", "malwareAdd")


class _Graph:
    """A stub OpenCTI: markings per object id, the inputs of every create, a draft's content."""

    def __init__(self, marked: dict[str, list[dict[str, Any]]], draft: dict[str, Any] | None = None) -> None:
        self.marked = marked
        self.draft = draft or {}
        self.created: dict[str, dict[str, Any]] = {}
        self.draft_headers: list[str | None] = []

    async def graphql(
        self, client: Any, base_url: str, headers: Any, query: str, variables: Any = None, **_kw: Any
    ) -> tuple[dict[str, Any], str | None]:
        variables = variables or {}
        if "markingDefinitions(" in query:
            return {"markingDefinitions": {"edges": [{"node": n} for n in (CLEAR, AMBER_STRICT, RED)]}}, None
        if "ObjectMarkings" in query:
            self.draft_headers.append((headers or {}).get("opencti-draft-id"))
            ids = variables["filters"]["filters"][0]["values"]
            edges = [
                {"node": {"id": ident, "objectMarking": self.marked[ident]}} for ident in ids if ident in self.marked
            ]
            return {"stixObjectOrStixRelationships": {"edges": edges, "pageInfo": {"hasNextPage": False}}}, None
        if "DraftMarkings" in query:
            self.draft_headers.append((headers or {}).get("opencti-draft-id"))
            return self.draft, None
        for root in _ADDS:
            if f"{root}(" in query:
                self.created[root] = variables["input"]
                return {root: {"id": f"new-{root}", "entity_type": "X", "name": "n"}}, None
        return {}, None


def _tools(monkeypatch: pytest.MonkeyPatch, graph: _Graph) -> dict[str, Any]:
    monkeypatch.setattr(knowledge, "_graphql", graph.graphql)
    executor = CallableToolExecutor()
    knowledge.register_knowledge("https://cti.example.test", {}, executor, live_writes=True)
    return executor._handlers


_CASES = [
    (
        "create_opencti_relationship",
        "stixCoreRelationshipAdd",
        {"from_id": "src-strict", "to_id": "src-clear", "relationship_type": "related-to"},
    ),
    ("create_opencti_note", "noteAdd", {"content": "quotes src-strict", "object_ids": ["src-strict"]}),
    (
        "create_opencti_indicator",
        "indicatorAdd",
        {"name": "i", "pattern": "[ipv4-addr:value = '1.2.3.4']", "based_on": ["src-strict"]},
    ),
    (
        "create_opencti_container",
        "reportAdd",
        {"container_type": "Report", "name": "r", "published": "2026-12-05T00:00:00Z", "object_ids": ["src-strict"]},
    ),
    ("create_opencti_entity", "malwareAdd", {"type": "Malware", "name": "m", "source_ids": ["src-strict"]}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "root", "args"), _CASES, ids=[c[0] for c in _CASES])
async def test_a_write_citing_a_stricter_source_takes_its_marking_and_says_so(
    monkeypatch: pytest.MonkeyPatch, tool: str, root: str, args: dict[str, Any]
) -> None:
    graph = _Graph({"src-strict": [AMBER_STRICT], "src-clear": [CLEAR]})
    answer = await _tools(monkeypatch, graph)[tool](object_marking=["TLP:CLEAR"], **args)
    text = answer if isinstance(answer, str) else answer.content
    assert graph.created[root]["objectMarking"] == ["m-clear", "m-amber-strict"]
    assert "marking raised to TLP:AMBER+STRICT (source src-strict)" in text


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "root", "args"), _CASES, ids=[c[0] for c in _CASES])
async def test_a_stricter_given_marking_is_kept(
    monkeypatch: pytest.MonkeyPatch, tool: str, root: str, args: dict[str, Any]
) -> None:
    graph = _Graph({"src-strict": [AMBER_STRICT], "src-clear": [CLEAR]})
    answer = await _tools(monkeypatch, graph)[tool](object_marking=["TLP:RED"], **args)
    text = answer if isinstance(answer, str) else answer.content
    assert graph.created[root]["objectMarking"] == ["m-red"]
    assert "marking raised" not in text


@pytest.mark.asyncio
async def test_an_unreadable_source_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph({})
    answer = await _tools(monkeypatch, graph)["create_opencti_note"](
        content="c", object_ids=["gone"], object_marking=["TLP:CLEAR"]
    )
    assert "markings of 1 source(s) not read: not found: 1 (gone)" in answer
    assert graph.created["noteAdd"]["objectMarking"] == ["m-clear"]


def _draft() -> dict[str, Any]:
    return {
        "draftWorkspaceEntities": {
            "pageInfo": {"hasNextPage": False},
            "edges": [
                {
                    "node": {
                        "id": "grouping-1",
                        "objectMarking": [CLEAR],
                        "objects": {"edges": [{"node": {"id": "rel-strict"}}]},
                    }
                },
                {"node": {"id": "ind-clear", "objectMarking": [CLEAR]}},
            ],
        },
        "draftWorkspaceRelationships": {"pageInfo": {"hasNextPage": False}, "edges": []},
    }


@pytest.mark.asyncio
async def test_the_draft_check_lists_a_clear_container_holding_a_strict_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    graph = _Graph({"rel-strict": [AMBER_STRICT]}, draft=_draft())
    answer = await _tools(monkeypatch, graph)["check_opencti_draft_markings"](draft_id="d-1")
    assert "1 downgrade(s)" in answer
    assert "grouping-1 is marked TLP:CLEAR, lower than rel-strict (TLP:AMBER+STRICT)" in answer
    assert "no downgrade" not in answer
    # Read inside the draft, never in the live graph.
    assert graph.draft_headers and set(graph.draft_headers) == {"d-1"}


@pytest.mark.asyncio
async def test_a_consistent_draft_reads_no_downgrade(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph({"rel-strict": [CLEAR]}, draft=_draft())
    answer = await _tools(monkeypatch, graph)["check_opencti_draft_markings"](draft_id="d-1")
    assert "Markings checked: no downgrade." in answer


def test_a_citing_relationship_source_is_compared_with_its_target() -> None:
    found = draft_marking_downgrades(
        {"rule": [CLEAR], "src": [AMBER_STRICT], "rel": [AMBER_STRICT]},
        [("rel", "rule", "end"), ("rel", "src", "end"), ("rule", "src", "derived-from")],
    )
    assert [(o, h["definition"] if h else None, r, n["definition"]) for o, h, r, n in found] == [
        ("rule", "TLP:CLEAR", "src", "TLP:AMBER+STRICT")
    ]


# #3913: a statement (the MITRE ATT&CK copyright carried by every imported
# attack pattern) is not a classification level: never floored, never a downgrade.
MITRE = {
    "id": "m-mitre",
    "standard_id": "",
    "definition": "Copyright 2015-2026, The MITRE Corporation",
    "definition_type": "statement",
    "x_opencti_order": 0,
}
AMBER = {"id": "m-amber", "standard_id": "", "definition": "TLP:AMBER", "definition_type": "TLP", "x_opencti_order": 2}

_STATEMENT_CASES = [
    (
        "create_opencti_relationship",
        "stixCoreRelationshipAdd",
        {"from_id": "src-clear", "to_id": "attack-pattern", "relationship_type": "uses"},
    ),
    ("create_opencti_note", "noteAdd", {"content": "quotes attack-pattern", "object_ids": ["attack-pattern"]}),
    (
        "create_opencti_indicator",
        "indicatorAdd",
        {"name": "i", "pattern": "[ipv4-addr:value = '1.2.3.4']", "based_on": ["attack-pattern"]},
    ),
    (
        "create_opencti_container",
        "reportAdd",
        {
            "container_type": "Report",
            "name": "r",
            "published": "2026-12-05T00:00:00Z",
            "object_ids": ["attack-pattern"],
        },
    ),
    ("create_opencti_entity", "malwareAdd", {"type": "Malware", "name": "m", "source_ids": ["attack-pattern"]}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "root", "args"), _STATEMENT_CASES, ids=[c[0] for c in _STATEMENT_CASES])
async def test_a_write_never_copies_a_source_statement(
    monkeypatch: pytest.MonkeyPatch, tool: str, root: str, args: dict[str, Any]
) -> None:
    graph = _Graph({"attack-pattern": [CLEAR, MITRE], "src-clear": [CLEAR]})
    answer = await _tools(monkeypatch, graph)[tool](object_marking=["TLP:CLEAR"], **args)
    text = answer if isinstance(answer, str) else answer.content
    assert graph.created[root]["objectMarking"] == ["m-clear"]
    assert "marking raised" not in text
    assert "MITRE" not in text


@pytest.mark.asyncio
async def test_a_write_still_floors_the_tlp_of_a_source_carrying_a_statement(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph({"attack-pattern": [AMBER_STRICT, MITRE], "src-clear": [CLEAR]})
    answer = await _tools(monkeypatch, graph)["create_opencti_relationship"](
        object_marking=["TLP:CLEAR"], from_id="src-clear", to_id="attack-pattern", relationship_type="uses"
    )
    assert graph.created["stixCoreRelationshipAdd"]["objectMarking"] == ["m-clear", "m-amber-strict"]
    assert "marking raised to TLP:AMBER+STRICT (source attack-pattern)" in answer
    assert "MITRE" not in answer


def test_a_statement_on_a_cited_object_is_no_downgrade() -> None:
    found = draft_marking_downgrades(
        {"report": [AMBER], "attack-pattern": [CLEAR, MITRE]},
        [("report", "attack-pattern", "member")],
    )
    assert found == []


def test_a_real_tlp_downgrade_is_still_reported_beside_a_statement() -> None:
    found = draft_marking_downgrades(
        {"obj": [AMBER_STRICT], "red": [RED, MITRE]},
        [("obj", "red", "end")],
    )
    assert [(o, h["definition"] if h else None, r, n["definition"]) for o, h, r, n in found] == [
        ("obj", "TLP:AMBER+STRICT", "red", "TLP:RED")
    ]


def test_statements_not_carried_is_informative_only() -> None:
    found = statements_not_carried(
        {"report": [AMBER], "ap-1": [CLEAR, MITRE], "ap-2": [MITRE], "carrier": [MITRE]},
        [("report", "ap-1", "member"), ("report", "ap-2", "member"), ("carrier", "ap-1", "member")],
    )
    assert [(o, r, n["id"]) for o, r, n in found] == [("report", "ap-1", "m-mitre")]


@pytest.mark.asyncio
async def test_the_draft_check_reports_statements_apart_from_downgrades(monkeypatch: pytest.MonkeyPatch) -> None:
    draft = {
        "draftWorkspaceEntities": {
            "pageInfo": {"hasNextPage": False},
            "edges": [
                {
                    "node": {
                        "id": "report-1",
                        "objectMarking": [AMBER],
                        "objects": {"edges": [{"node": {"id": "attack-pattern"}}]},
                    }
                },
            ],
        },
        "draftWorkspaceRelationships": {"pageInfo": {"hasNextPage": False}, "edges": []},
    }
    graph = _Graph({"attack-pattern": [CLEAR, MITRE]}, draft=draft)
    answer = await _tools(monkeypatch, graph)["check_opencti_draft_markings"](draft_id="d-1")
    assert "Markings checked: no downgrade." in answer
    assert "downgrade(s)" not in answer
    assert "no STATEMENT marking" not in answer
    assert "Informative, not a downgrade: 1 object(s)" in answer


def _seeded(name: str) -> dict[str, Any]:
    return next(a for a in BUILTIN_ASSIGNMENTS if a["agent_slug"] == pir.ORCHESTRATOR and a["name"] == name)


@pytest.mark.parametrize("name", ("PIR match created", pir.REPORT_CONTAINED, pir.FOLLOWUP_DUE))
def test_the_desk_checks_markings_before_filing_a_draft_approval(name: str) -> None:
    prompt = _seeded(name)["prompt"]
    check = prompt.index("run check_opencti_draft_markings on that draft")
    assert check < prompt.index(f"{pir.DRAFT_APPROVAL_PREFIX} followed by the draft id, created with dedupe true")
    assert "add_opencti_marking" in prompt
    assert "file the item only once the check says no downgrade" in prompt
    assert "markings checked: no downgrade" in prompt


def test_the_gate_answered_listener_checks_before_applying() -> None:
    prompt = _seeded("Gate answered")["prompt"]
    assert prompt.index("check_opencti_draft_markings") < prompt.index("apply_opencti_draft")


def test_the_persona_carries_the_marking_check() -> None:
    path = Path(pir.__file__).resolve().parent / "seed_data" / "agent_persona" / f"{pir.ORCHESTRATOR}.md"
    text = path.read_text(encoding="utf-8")
    assert "`check_opencti_draft_markings`" in text
    assert '"markings checked: no downgrade"' in text
