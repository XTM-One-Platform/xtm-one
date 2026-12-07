"""#3914: a draft marking check names why each reference was not read, and a partial check is not a pass.

One failing alias used to mark its whole batch of 50 ids unread, with the
error dropped; ``check_opencti_draft_markings`` then printed at most 5 ids and
still said ``Markings checked: no downgrade.``. A failing batch is now split
until each error is pinned to its own id, every unread id carries a reason, and
an incomplete check says ``Partial check`` instead of ``no downgrade``. Pinned
against a stubbed ``_graphql`` (never real HTTP).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app.agents import opencti_pir_desk as pir
from app.integrations.providers.opencti import knowledge
from app.tools.base import CallableToolExecutor

CLEAR = {"id": "m-clear", "standard_id": "", "definition": "TLP:CLEAR", "definition_type": "TLP", "x_opencti_order": 1}


class _Graph:
    """A stub OpenCTI: markings per id, ids whose alias fails the document, a draft."""

    def __init__(
        self,
        marked: dict[str, list[dict[str, Any]]],
        failing: set[str] | None = None,
        plain: set[str] | None = None,
        draft: dict[str, Any] | None = None,
    ) -> None:
        self.marked = marked
        self.failing = failing or set()
        self.plain = plain or set()
        self.draft = draft or {}
        self.batches: list[int] = []

    async def graphql(
        self, client: Any, base_url: str, headers: Any, query: str, variables: Any = None, **_kw: Any
    ) -> tuple[dict[str, Any], str | None]:
        variables = variables or {}
        if "markingDefinitions(" in query:
            return {"markingDefinitions": {"edges": [{"node": CLEAR}]}}, None
        if "noteAdd(" in query:
            return {"noteAdd": {"id": "new-note", "entity_type": "Note", "name": "n"}}, None
        if "ObjectMarkings" in query:
            ids = variables["filters"]["filters"][0]["values"]
            self.batches.append(len(ids))
            if bad := [v for v in ids if v in self.failing]:
                return {}, f"Forbidden: cannot read {bad[0]}"
            edges: list[dict[str, Any]] = []
            for ident in ids:
                if ident in self.plain:
                    edges.append({"node": {"id": ident, "standard_id": ident}})
                elif (nodes := self.marked.get(ident)) is not None:
                    edges.append({"node": {"id": ident, "standard_id": ident, "objectMarking": nodes}})
            page = {"hasNextPage": False, "endCursor": None}
            return {"stixObjectOrStixRelationships": {"edges": edges, "pageInfo": page}}, None
        if "DraftMarkings" in query:
            return self.draft, None
        return {}, None


def _tools(monkeypatch: pytest.MonkeyPatch, graph: _Graph) -> dict[str, Any]:
    monkeypatch.setattr(knowledge, "_graphql", graph.graphql)
    executor = CallableToolExecutor()
    knowledge.register_knowledge("https://cti.example.test", {}, executor, live_writes=True)
    return executor._handlers


def _draft(members: list[str], more: bool = False) -> dict[str, Any]:
    return {
        "draftWorkspaceEntities": {
            "pageInfo": {"hasNextPage": more},
            "edges": [
                {
                    "node": {
                        "id": "grouping-1",
                        "objectMarking": [CLEAR],
                        "objects": {"edges": [{"node": {"id": m}} for m in members]},
                    }
                },
            ],
        },
        "draftWorkspaceRelationships": {"pageInfo": {"hasNextPage": False}, "edges": []},
    }


@pytest.mark.asyncio
async def test_one_failing_alias_costs_only_its_own_id(monkeypatch: pytest.MonkeyPatch) -> None:
    ids = [f"obj-{n}" for n in range(50)]
    graph = _Graph({i: [CLEAR] for i in ids}, failing={"obj-17"}, draft=_draft(ids))
    answer = await _tools(monkeypatch, graph)["check_opencti_draft_markings"](draft_id="d-1")
    assert "Markings of 1 referenced object(s) not read" in answer
    assert "error: Forbidden: cannot read obj-17: 1 (obj-17)" in answer
    assert "obj-16" not in answer and "obj-18" not in answer


@pytest.mark.asyncio
async def test_a_null_node_without_error_reads_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph({"kept": [CLEAR]}, plain={"plain"}, draft=_draft(["kept", "gone", "plain"]))
    answer = await _tools(monkeypatch, graph)["check_opencti_draft_markings"](draft_id="d-1")
    assert "not found: 1 (gone)" in answer
    assert "not a core object or relationship: 1 (plain)" in answer


@pytest.mark.asyncio
async def test_an_unread_reference_makes_the_check_partial_not_a_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph({"kept": [CLEAR]}, draft=_draft(["kept", "gone"]))
    answer = await _tools(monkeypatch, graph)["check_opencti_draft_markings"](draft_id="d-1")
    assert "Partial check: 1 reference(s) not read; not a pass." in answer
    assert "no downgrade" not in answer


@pytest.mark.asyncio
async def test_a_draft_read_beyond_the_limit_is_not_a_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph({"kept": [CLEAR]}, draft=_draft(["kept"], more=True))
    answer = await _tools(monkeypatch, graph)["check_opencti_draft_markings"](draft_id="d-1")
    assert "Partial check" in answer
    assert "no downgrade" not in answer


@pytest.mark.asyncio
async def test_unread_ids_are_listed_up_to_twenty_per_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    ids = [f"gone-{n:02d}" for n in range(23)]
    graph = _Graph({}, draft=_draft(ids))
    answer = await _tools(monkeypatch, graph)["check_opencti_draft_markings"](draft_id="d-1")
    assert "not found: 23 (" in answer
    assert "gone-19" in answer and "gone-20" not in answer
    assert ", 3 more)" in answer


@pytest.mark.asyncio
async def test_a_write_receipt_names_why_a_source_was_not_read(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph({"ok": [CLEAR]}, failing={"denied"})
    answer = await _tools(monkeypatch, graph)["create_opencti_note"](
        content="c", object_ids=["ok", "denied"], object_marking=["TLP:CLEAR"]
    )
    assert "markings of 1 source(s) not read: error: Forbidden: cannot read denied: 1 (denied)" in answer


def test_the_desk_prompt_says_a_partial_check_is_not_a_pass() -> None:
    assert "A partial check" in pir._MARKING_CHECK
    assert "is not a pass" in pir._MARKING_CHECK
    assert "naming the unread references and their reasons" in pir._MARKING_CHECK


def test_the_persona_says_a_partial_check_is_not_a_pass() -> None:
    path = Path(pir.__file__).resolve().parent / "seed_data" / "agent_persona" / f"{pir.ORCHESTRATOR}.md"
    text = path.read_text(encoding="utf-8")
    assert "A partial check" in text
    assert "is not a pass" in text
    assert "naming the unread references and their reasons" in text
