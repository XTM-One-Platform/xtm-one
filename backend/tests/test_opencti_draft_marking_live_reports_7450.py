"""#7450: the draft marking check lists what a draft introduces, never what was already live.

The check listed live public reports a draft only linked to, because they
already held a stricter object, and told the agent to raise them: public
reports became TLP:RED in the live graph. A mismatch is now told from the live
data: the draft created the object, added the reference, lowered the object or
raised the reference; else it is informative. Pinned against a stubbed
``_graphql`` (never real HTTP) holding a live graph and a draft of it.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents import opencti_pir_desk as pir
from app.agents.builtin_agents import BUILTIN_ASSIGNMENTS
from app.integrations.providers.opencti import knowledge
from app.tools.base import CallableToolExecutor


def _marking(name: str, order: int) -> dict[str, Any]:
    return {
        "id": f"m-{name.lower()}",
        "standard_id": "",
        "definition": f"TLP:{name}",
        "definition_type": "TLP",
        "x_opencti_order": order,
    }


CLEAR, GREEN, AMBER_STRICT, RED = (
    _marking("CLEAR", 1),
    _marking("GREEN", 2),
    _marking("AMBER+STRICT", 4),
    _marking("RED", 5),
)


def _page(ids: list[str], after: str | None, first: int) -> dict[str, Any]:
    start = int(after or 0)
    end = min(start + first, len(ids))
    return {
        "pageInfo": {"hasNextPage": end < len(ids), "endCursor": str(end), "globalCount": len(ids)},
        "edges": [{"node": {"id": i}} for i in ids[start:end]],
    }


class _Graph:
    """A live graph (markings and container members) and the objects a draft holds of it."""

    def __init__(self, live: dict[str, dict[str, Any]], live_members: dict[str, list[str]] | None = None) -> None:
        self.live = live
        self.live_members = live_members or {}
        self.entities: list[dict[str, Any]] = []
        self.relationships: list[dict[str, Any]] = []
        self.patches: dict[str, dict[str, Any]] = {}
        self.failing: set[str] = set()
        self.reads: list[tuple[str, str]] = []

    def entity(
        self, oid: str, marking: dict[str, Any], operation: str | None, members: list[str] | None = None, name: str = ""
    ) -> _Graph:
        node: dict[str, Any] = {"id": oid, "entity_type": "Report", "objectMarking": [marking]}
        node["draftVersion"] = {"draft_operation": operation} if operation else None
        if name:
            node["representative"] = {"main": name}
        if members is not None:
            node["objects"] = _page(members, None, 500)
        self.entities.append(node)
        return self

    def relationship(self, oid: str, src: str, dst: str, kind: str, marking: dict[str, Any], operation: str) -> _Graph:
        self.relationships.append(
            {
                "id": oid,
                "relationship_type": kind,
                "fromId": src,
                "toId": dst,
                "objectMarking": [marking],
                "draftVersion": {"draft_operation": operation},
            }
        )
        return self

    async def graphql(
        self, client: Any, base_url: str, headers: Any, query: str, variables: Any = None, **_kw: Any
    ) -> tuple[dict[str, Any], str | None]:
        variables = variables or {}
        name = query.split("(")[0].removeprefix("query ").strip()
        draft = headers.get("opencti-draft-id")
        self.reads.append((name, draft))
        if name in self.failing or f"{name}:{draft}" in self.failing:
            return {}, f"Timeout on {name}"
        if name == "DraftMarkingsEntities":
            return {"draftWorkspaceEntities": {"edges": [{"node": n} for n in self.entities]}}, None
        if name == "DraftMarkingsRelationships":
            return {"draftWorkspaceRelationships": {"edges": [{"node": n} for n in self.relationships]}}, None
        if name == "DraftMarkingsMembers":
            assert draft == "", "only the live members are read past the first page here"
            ids = self.live_members.get(variables["id"], [])
            return {"container": {"objects": _page(ids, variables.get("after"), variables["first"])}}, None
        root = next(
            (r for r in ("stixObjectOrStixRelationships", "stixCoreObjects", "stixCoreRelationships") if r in query), ""
        )
        if not root:
            return {}, None
        ids = variables["filters"]["filters"][0]["values"]
        if name == "DraftPatches":
            nodes = [
                {"id": i, "draftVersion": {"draft_updates_patch": json.dumps(self.patches[i])}}
                for i in ids
                if i in self.patches
            ]
        else:
            nodes = [{"id": i, "objectMarking": [self.live[i]]} for i in ids if i in self.live]
        return {root: {"edges": [{"node": n} for n in nodes], "pageInfo": {"hasNextPage": False}}}, None

    async def check(self, monkeypatch: pytest.MonkeyPatch) -> str:
        monkeypatch.setattr(knowledge, "_graphql", self.graphql)
        executor = CallableToolExecutor()
        knowledge.register_knowledge("https://cti.example.test", {}, executor, live_writes=True)
        return str(await executor._handlers["check_opencti_draft_markings"](draft_id="d-1"))


PASS = "Markings checked: no downgrade."


@pytest.mark.asyncio
async def test_a_linked_live_report_that_already_held_a_red_technique_is_not_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    graph = _Graph({"rep": CLEAR, "ap": RED}, {"rep": ["x", "ap"]})
    graph.entity("rep", CLEAR, "update_linked", ["x", "ap"], name="Public article")
    graph.entity("grp", CLEAR, "create", ["rep"])
    graph.live["x"] = CLEAR
    answer = await graph.check(monkeypatch)
    assert PASS in answer and "Partial check" not in answer
    assert "already in the live data, not changed by this draft, nothing to raise" in answer
    assert "[Report] Public article (rep)" in answer
    # Neither the report nor the Grouping that cites it is to be raised.
    assert "raise it to" not in answer and "add_opencti_marking" not in answer and "grp" not in answer


@pytest.mark.asyncio
async def test_a_created_grouping_with_a_strict_member_is_still_a_downgrade(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph({"src": AMBER_STRICT}).entity("grp", CLEAR, "create", ["src"])
    answer = await graph.check(monkeypatch)
    assert "1 downgrade(s) on objects this draft creates" in answer
    assert "grp is marked TLP:CLEAR, lower than src (TLP:AMBER+STRICT); raise it to TLP:AMBER+STRICT" in answer
    assert "DraftMarkingsMembers" not in [name for name, _draft in graph.reads], "no live read for a new object"


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["update", "update_linked"])
async def test_a_strict_object_the_draft_adds_to_a_live_container_is_listed(
    monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    """Point 2 and 3a: said to be added; raising stays open for the desk's own standing case."""
    graph = _Graph({"case": CLEAR, "old": CLEAR, "new": RED}, {"case": ["old"]})
    graph.entity("case", CLEAR, operation, ["old", "new"])
    answer = await graph.check(monkeypatch)
    assert PASS not in answer
    assert "1 downgrade(s) this draft introduces on live objects" in answer
    assert "never source content written by others" in answer
    assert "the draft adds this reference: remove it, or for your own case or package, raise it to TLP:RED" in answer


@pytest.mark.asyncio
async def test_a_live_object_is_never_asked_to_rise_to_what_it_already_held(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph({"rep": CLEAR, "red": RED, "new": AMBER_STRICT}, {"rep": ["red"]})
    graph.entity("rep", CLEAR, "update", ["red", "new"])
    answer = await graph.check(monkeypatch)
    assert "lower than new (TLP:AMBER+STRICT)" in answer
    assert "raise it to TLP:AMBER+STRICT" in answer and "TLP:RED" not in answer
    assert "nothing to raise: 1 live object(s)" in answer


@pytest.mark.asyncio
async def test_a_marking_the_draft_lowers_is_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Point 3b."""
    graph = _Graph({"rep": AMBER_STRICT, "obj": AMBER_STRICT}, {"rep": ["obj"]})
    graph.entity("rep", CLEAR, "update", ["obj"])
    graph.patches["rep"] = {"objectMarking": {"added_value": ["x"]}}
    answer = await graph.check(monkeypatch)
    assert "the draft lowers it from TLP:AMBER+STRICT: put that marking back" in answer
    assert PASS not in answer


@pytest.mark.asyncio
async def test_a_member_the_draft_raises_above_its_container_is_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Point 3b, and point 5 for the member itself."""
    graph = _Graph({"rep": CLEAR, "obj": CLEAR}, {"rep": ["obj"]})
    graph.entity("rep", CLEAR, "update_linked", ["obj"]).entity("obj", RED, "update")
    answer = await graph.check(monkeypatch)
    assert "rep is marked TLP:CLEAR, lower than obj (TLP:RED); the draft raises obj from TLP:CLEAR" in answer
    assert "raises the marking of 1 live object(s)" in answer


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["delete", "delete_linked"])
async def test_an_object_the_draft_deletes_is_not_to_be_raised(monkeypatch: pytest.MonkeyPatch, operation: str) -> None:
    """Point 3c: neither the deleted object, nor what refers to it."""
    graph = _Graph({"rep": CLEAR, "red": RED, "gone": RED})
    graph.entity("rep", CLEAR, operation, ["red"]).entity("gone", RED, operation).entity(
        "grp", CLEAR, "create", ["gone"]
    )
    answer = await graph.check(monkeypatch)
    assert PASS in answer and "raise" not in answer


@pytest.mark.asyncio
async def test_a_citing_link_is_the_drafts_only_when_the_draft_creates_it(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph({"a": CLEAR, "b": CLEAR, "red": RED, "rel-old": RED})
    graph.entity("a", CLEAR, "update_linked").entity("b", CLEAR, "update_linked")
    graph.relationship("rel-old", "a", "red", "related-to", RED, "update_linked")
    graph.relationship("rel-new", "b", "red", "related-to", RED, "create")
    answer = await graph.check(monkeypatch)
    assert "- b is marked TLP:CLEAR, lower than red (TLP:RED); the draft adds this reference" in answer
    assert "- a is marked" not in answer
    assert "hold or cite a stricter object: a." in answer


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["LiveObjects", "DraftMarkingsMembers"])
async def test_a_live_side_not_read_is_partial_and_raises_nothing(
    monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """Point 4: neither a pass nor an instruction."""
    graph = _Graph({"rep": CLEAR, "red": RED}, {"rep": ["red"]}).entity("rep", CLEAR, "update", ["red"])
    graph.failing.add(failing)
    answer = await graph.check(monkeypatch)
    assert "Partial check" in answer and f"Timeout on {failing}" in answer
    assert "no downgrade" not in answer and "raise it to" not in answer
    assert "1 mismatch(es) not told from the live data" in answer


@pytest.mark.asyncio
async def test_the_deadline_during_the_live_read_is_partial(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph({"rep": CLEAR, "red": RED}, {"rep": ["red"]}).entity("rep", CLEAR, "update", ["red"])
    clock = {"now": 0.0}
    monkeypatch.setattr(knowledge, "time", SimpleNamespace(monotonic=lambda: clock["now"]))
    answer_of = graph.graphql

    async def _slow(*args: Any, **kwargs: Any) -> tuple[dict[str, Any], str | None]:
        out = await answer_of(*args, **kwargs)
        if graph.reads[-1][0] == "DraftMarkingsRelationships":
            clock["now"] = 1_000.0
        return out

    monkeypatch.setattr(graph, "graphql", _slow)
    answer = await graph.check(monkeypatch)
    assert "deadline of 150 s reached" in answer and "Partial check" in answer
    assert "no downgrade" not in answer and "raise it to" not in answer


@pytest.mark.asyncio
async def test_a_known_live_object_absent_from_the_live_read_is_unread_not_new(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph({"red": RED}).entity("rep", CLEAR, "update", ["red"])
    answer = await graph.check(monkeypatch)
    assert "not found in the live data: 1 (rep)" in answer and "Partial check" in answer
    assert "raise it to" not in answer


@pytest.mark.asyncio
async def test_an_object_with_no_draft_operation_is_told_by_the_live_graph(monkeypatch: pytest.MonkeyPatch) -> None:
    """OpenCTI may answer no ``draftVersion``: live there = live, absent = the draft creates it."""
    graph = _Graph({"rep": CLEAR, "red": RED}, {"rep": ["red"]})
    graph.entity("rep", CLEAR, None, ["red"]).entity("grp", CLEAR, None, ["red"])
    answer = await graph.check(monkeypatch)
    assert "grp is marked TLP:CLEAR, lower than red (TLP:RED); raise it to TLP:RED" in answer
    assert "- rep is marked" not in answer and "nothing to raise: 1 live object(s)" in answer
    assert ("LiveObjects", "") in graph.reads, "read in the live graph, not in the draft"


@pytest.mark.asyncio
async def test_a_raise_already_staged_on_a_live_report_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    """Point 5: a draft staged before the fix holds the raise; the check passes and names it."""
    graph = _Graph({"rep": CLEAR, "red": RED}, {"rep": ["red"]})
    graph.entity("rep", RED, "update", ["red"], name="Public article")
    graph.patches["rep"] = {"objectMarking": {"replaced_value": ["x"]}}
    answer = await graph.check(monkeypatch)
    assert PASS in answer
    assert "raises the marking of 1 live object(s), applied with it" in answer
    assert "[Report] Public article (rep): TLP:CLEAR (id m-clear) to TLP:RED (id m-red)" in answer


@pytest.mark.asyncio
async def test_a_marking_that_moved_live_since_the_draft_is_not_the_drafts(monkeypatch: pytest.MonkeyPatch) -> None:
    """The draft keeps a copy: a report put back to TLP:CLEAR live is no raise by a draft that never touched it."""
    graph = _Graph({"rep": CLEAR}).entity("rep", RED, "update")
    graph.patches["rep"] = {"description": {"replaced_value": ["d"]}}
    assert "raises the marking" not in await graph.check(monkeypatch)
    # The patch not read: the difference is said, never hidden.
    graph.failing.add("DraftPatches")
    assert "raises the marking of 1 live object(s)" in await graph.check(monkeypatch)


@pytest.mark.asyncio
async def test_live_members_are_read_only_for_a_live_container_with_a_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    members = [f"m-{n}" for n in range(1200)]
    graph = _Graph({m: CLEAR for m in members}, {"big": members, "calm": members})
    graph.live |= {"m-3": RED, "m-700": RED}
    graph.entity("calm", CLEAR, "update_linked", ["m-1"]).entity("big", CLEAR, "update_linked", ["m-3", "m-700"])
    answer = await graph.check(monkeypatch)
    assert PASS in answer
    # Two pages find both members: the third is not read, and the calm container not at all.
    assert [read for read in graph.reads if read[0] == "DraftMarkingsMembers"] == [("DraftMarkingsMembers", "")] * 2


def _seeded(name: str) -> str:
    return next(
        str(a["prompt"]) for a in BUILTIN_ASSIGNMENTS if a["agent_slug"] == pir.ORCHESTRATOR and a["name"] == name
    )


@pytest.mark.parametrize("name", ("PIR match created", pir.REPORT_CONTAINED, pir.FOLLOWUP_DUE, "Gate answered"))
def test_every_desk_prompt_that_checks_markings_carries_the_raise_rule(name: str) -> None:
    """Points 1 and 2: the same rule everywhere, the desk's own standing case still raisable."""
    prompt = _seeded(name)
    assert "Never raise the marking of a live object written by others" in prompt
    assert "only when the draft creates it or when it is the desk's own work (a standing case of a PIR" in prompt
    assert "Each object it lists as marked lower" not in prompt
    assert "correct any downgrade it lists (add_opencti_marking)" not in prompt


def test_the_persona_carries_the_raise_rule_in_both_places() -> None:
    path = Path(pir.__file__).resolve().parent / "seed_data" / "agent_persona" / f"{pir.ORCHESTRATOR}.md"
    text = path.read_text(encoding="utf-8")
    assert "Never raise a live object written by others" in text
    assert "or when it is the desk's own work (a standing case of a PIR" in text
    assert "correct what it lists by the same rule" in text
    assert "raise every object it lists" not in text
