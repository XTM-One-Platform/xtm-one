"""``collect_task_results`` names what it leaves out and reads unfinished tasks (#7048).

A task whose loop stopped early ends ``incomplete`` with its answer kept, and
collection read ``completed`` tasks only: finished items were lost, and nothing
in the answer said that a requested task had been left out.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services import sub_agent
from app.services.builtin_tools import build_sub_agent_tools
from app.services.builtin_tools.handover import _collected_summary
from app.tools.agent_loop import (
    UNCOLLECTED_FIELDS_KEY,
    _resolve_session_reference,
    collected_literal_check,
    uncollected_literal_error,
)

_DETAIL = "tools withdrawn after repeated failures of one tool"
_PERSONAS = Path(__file__).resolve().parents[1] / "app/agents/seed_data/agent_persona"


class _Lab:
    """The real tools over the real ``get_task_result``, on in-memory task rows."""

    def __init__(self) -> None:
        self.user = uuid.uuid4()
        self.rows: dict[uuid.UUID, SimpleNamespace] = {}
        self.store: dict[str, Any] = {}
        built = build_sub_agent_tools(
            MagicMock(),
            user_id=str(self.user),
            parent_agent_id=str(uuid.uuid4()),
            handover_agents=[SimpleNamespace(id=uuid.uuid4(), name="W", slug="w", handover_types={})],
            parent_run_id=str(uuid.uuid4()),
            session_vars=self.store,
        )
        assert built is not None
        self.tools = built[1]._handlers

    # The fake ``async_session``: the rows the statement's id and owner name.
    def __call__(self) -> _Lab:
        return self

    async def __aenter__(self) -> _Lab:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def execute(self, stmt: Any) -> Any:
        values: list[object] = []
        for value in stmt.compile().params.values():
            values.extend(value if isinstance(value, (list, tuple, set)) else [value])
        found = [r for r in self.rows.values() if r.id in values and r.user_id in values]
        return SimpleNamespace(
            scalar_one_or_none=lambda: found[0] if found else None,
            scalars=lambda: SimpleNamespace(all=lambda: found),
        )

    def task(self, answer: object, status: str = "completed", **over: Any) -> str:
        meta = {"stop_reason": "tool_failures", "stop_detail": _DETAIL} if status == "incomplete" else {}
        row = SimpleNamespace(
            id=uuid.uuid4(),
            user_id=self.user,
            target_agent_id=uuid.uuid4(),
            task_description="convert",
            status=status,
            result=answer if isinstance(answer, str) or answer is None else json.dumps(answer),
            error=None,
            metadata_json=meta,
            created_at=None,
            started_at=None,
            completed_at=None,
        )
        vars(row).update(over)
        self.rows[row.id] = row
        return str(row.id)

    async def collect(self, *ids: str, item_key: str = "rules") -> str:
        out = await self.tools["collect_task_results"](",".join(ids), output_key="rules", item_key=item_key)
        assert isinstance(out, str)
        return out

    @property
    def rules(self) -> list[dict[str, Any]]:
        return list(self.store["$collected"]["rules"].values())


@pytest.fixture
def lab() -> Iterator[_Lab]:
    instance = _Lab()
    with patch("app.core.database.async_session", instance):
        yield instance


def _rules(*names: str) -> dict[str, Any]:
    return {"rules": [{"name": n} for n in names]}


async def test_incomplete_tasks_are_collected_and_their_items_named(lab: _Lab) -> None:
    done, cut = lab.task(_rules("a", "b")), lab.task(_rules("c", "d"), "incomplete")
    done2, cut2 = lab.task(_rules("e")), lab.task(_rules("f"), "incomplete")
    out = await lab.collect(done, cut, done2, cut2)
    assert [r["name"] for r in lab.rules] == ["a", "b", "c", "d", "e", "f"]
    assert "Collected 6 items from 4 tasks" in out
    assert f"- {cut}: incomplete ({_DETAIL}): items [2-3]\n" in out
    assert f"- {cut2}: incomplete ({_DETAIL}): items [5]\n" in out
    assert done not in out and done2 not in out
    # The mark is in the answer alone: the items reach the write tools as given.
    assert all(set(r) == {"name"} for r in lab.rules)


async def test_an_incomplete_task_alone_is_collected_and_marked(lab: _Lab) -> None:
    cut = lab.task(_rules("a", "b"), "incomplete")
    out = await lab.collect(cut)
    assert len(lab.rules) == 2
    assert "Collected 2 items from 1 tasks" in out
    assert f"- {cut}: incomplete ({_DETAIL}): items [0-1]\n" in out


@pytest.mark.parametrize(
    ("answer", "status", "over", "reason"),
    [
        ("Here are the rules.", "completed", {}, "completed, its answer is not JSON"),
        ({"rules": []}, "completed", {}, "completed, no item in its answer"),
        ('"text"', "completed", {}, "completed, no item in its answer"),
        (None, "completed", {}, "completed, it stored no answer"),
        (None, "failed", {"error": "boom\nat line 2"}, "failed: boom at line 2"),
        (_rules("x"), "cancelled", {"error": "stopped by its parent"}, "cancelled: stopped by its parent"),
        (None, "running", {}, "still running"),
        (None, "pending", {}, "still pending"),
        ("Tools withdrawn.", "incomplete", {}, f"incomplete ({_DETAIL}), its answer is not JSON"),
        (None, "incomplete", {}, f"incomplete ({_DETAIL}), it stored no answer"),
        (
            _rules("x"),
            "incomplete",
            {"metadata_json": {"stop_reason": "waiting_on_tasks"}},
            "still waiting on its own background tasks, its answer is not final",
        ),
    ],
)
async def test_a_task_that_gave_no_item_is_named_and_not_counted(
    lab: _Lab, answer: object, status: str, over: dict[str, Any], reason: str
) -> None:
    done, other = lab.task(_rules("a", "b")), lab.task(answer, status, **over)
    out = await lab.collect(done, other)
    assert "Collected 2 items from 1 tasks" in out
    assert f"- {other}: {reason}" in out
    assert [r["name"] for r in lab.rules] == ["a", "b"]
    # Alone, nothing is stored and the reason is the same.
    lab.store.clear()
    out = await lab.collect(other)
    assert out.startswith("No items could be extracted") and f"- {other}: {reason}" in out
    assert "$collected" not in lab.store


async def test_another_users_task_reads_not_found_like_a_missing_one(lab: _Lab) -> None:
    foreign, missing = lab.task(_rules("x"), user_id=uuid.uuid4()), str(uuid.uuid4())
    out = await lab.collect(foreign, missing)
    assert f"- {foreign}: not found" in out and f"- {missing}: not found" in out
    assert "$collected" not in lab.store


async def test_completed_tasks_that_all_give_items_add_no_line(lab: _Lab) -> None:
    out = await lab.collect(lab.task(_rules("a")), lab.task(_rules("b")))
    assert out == _collected_summary(lab.store["$collected"]["rules"], 2, "rules")
    assert out.split("\n")[1].startswith("Keys of the items:")


async def test_a_short_id_is_resolved_and_a_refused_one_is_named(lab: _Lab) -> None:
    done, cut = lab.task(_rules("a")), lab.task(_rules("b"), "incomplete")

    async def _resolve(value: str, _user: str, **_kw: object) -> tuple[str | None, str | None]:
        return next(((i, None) for i in (done, cut) if i.startswith(value)), (None, f"no task starts with {value}"))

    with patch.object(sub_agent, "resolve_task_id_prefix", new=AsyncMock(side_effect=_resolve)):
        # The short and the full id of one task are read once.
        out = await lab.collect(done[:12], done, cut[:12], "0123456789ab")
    assert [r["name"] for r in lab.rules] == ["a", "b"]
    assert "Collected 2 items from 2 tasks" in out
    assert f"- {cut}: incomplete ({_DETAIL}): items [1]\n" in out
    assert "- no task starts with 0123456789ab" in out


@pytest.mark.parametrize("finished_first", [True, False])
async def test_a_finished_item_is_never_replaced_by_an_unfinished_one(lab: _Lab, finished_first: bool) -> None:
    done = lab.task({"rules": [{"id": "r2", "name": "finished"}]})
    cut = lab.task({"rules": [{"id": i, "name": "draft"} for i in ("r1", "r2", "r3")]}, "incomplete")
    out = await lab.collect(*((done, cut) if finished_first else (cut, done)))
    assert {r["id"]: r["name"] for r in lab.rules} == {"r1": "draft", "r2": "finished", "r3": "draft"}
    assert "Collected 3 items from 2 tasks" in out
    # The indexes named are those of the stored set, contiguous or not.
    indexes = "1-2" if finished_first else "0, 2"
    assert f"items [{indexes}]; left out, another task's item with the same id is kept: r2" in out
    for index, rule in enumerate(lab.rules):
        assert _resolve_session_reference(f"$collected.rules[{index}].name", lab.store)[2] == rule["name"]


async def test_an_unfinished_task_whose_items_are_all_held_elsewhere_is_not_counted(lab: _Lab) -> None:
    done = lab.task({"rules": [{"id": "r1", "name": "finished"}]})
    cut = lab.task({"rules": [{"id": "r1", "name": "draft"}]}, "incomplete")
    out = await lab.collect(cut, done)
    assert "Collected 1 items from 1 tasks" in out
    assert f"- {cut}: incomplete ({_DETAIL}), none of its items is stored; left out" in out
    assert "Unfinished items" not in out


async def test_nothing_collected_says_the_earlier_set_is_not_this_calls(lab: _Lab) -> None:
    await lab.collect(lab.task(_rules("a")))
    out = await lab.collect(lab.task(None, "running"))
    assert "`$collected` still holds what an earlier call stored" in out
    assert [r["name"] for r in lab.rules] == ["a"]


@pytest.mark.parametrize(
    ("status", "meta", "protected"),
    [
        ("completed", {}, True),
        ("incomplete", {"stop_reason": "tool_failures", "stop_detail": _DETAIL}, True),
        ("incomplete", {"stop_reason": "waiting_on_tasks"}, False),
    ],
)
async def test_the_fields_protected_are_those_of_a_task_collection_reads(
    lab: _Lab, status: str, meta: dict[str, Any], protected: bool
) -> None:
    tid = lab.task({"rules": [{"name": "a", "pattern": "p" * 80}]}, status, metadata_json=meta)
    await lab.tools["check_task_status"](tid)
    assert (UNCOLLECTED_FIELDS_KEY in lab.store) is protected
    refusal = uncollected_literal_error("create_opencti_indicator", {"pattern": "p" * 80}, lab.store)
    assert (refusal is not None) is protected
    await lab.collect(tid)
    assert ("$collected" in lab.store) is protected
    assert UNCOLLECTED_FIELDS_KEY not in lab.store


_SCORED = {
    "case_id": "case-other",
    "title": "Patch the exposed file transfer gateway before the weekend",
    "reason": "The gateway is reachable from the internet and its exploit has been public for three weeks.",
}
_OWN_REASON = "Closed as a duplicate: both tickets follow one laptop, and the older one carries the work."
_OWN_TITLE = "Renew the certificates of the staging cluster in January"


@pytest.mark.parametrize("answer", [_SCORED, [_SCORED], {"scores": [_SCORED]}])
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("update_ctem_case", {"case_id": "case-mine", "reason": _OWN_REASON}),
        ("create_work_item", {"title": _OWN_TITLE, "priority": "low"}),
    ],
)
async def test_own_text_passes_before_the_collect(
    lab: _Lab, answer: object, tool: str, arguments: dict[str, Any]
) -> None:
    """#7549: a field that only shares its name with one of the task's fields is the agent's own."""
    await lab.tools["check_task_status"](lab.task(answer))
    assert uncollected_literal_error(tool, arguments, lab.store) is None


@pytest.mark.parametrize(
    ("arguments", "matched"),
    [
        ({"case_id": "case-mine", "reason": _SCORED["reason"]}, "the text resembles task {tid}.scores[0].reason"),
        (
            {"case_id": "case-mine", "reason": _SCORED["reason"].replace("three weeks", "a month")},
            "the text resembles task {tid}.scores[0].reason",
        ),
        (
            {"case_id": "case-other", "reason": _OWN_REASON},
            "argument 'case_id' ('case-other') names the uncollected item task {tid}.scores[0]",
        ),
        (
            {"case_id": "case-other", "key": "reason", "value": _OWN_REASON},
            "argument 'case_id' ('case-other') names the uncollected item task {tid}.scores[0]",
        ),
    ],
)
async def test_a_copy_or_a_named_item_is_refused_before_the_collect(
    lab: _Lab, arguments: dict[str, Any], matched: str
) -> None:
    tid = lab.task({"scores": [_SCORED]})
    await lab.tools["check_task_status"](tid)
    error = uncollected_literal_error("update_ctem_case", arguments, lab.store)
    assert error is not None and "collect_task_results first" in error
    assert f"What matched: {matched.format(tid=tid)}." in error


async def test_every_finished_task_is_protected_and_a_second_check_adds_nothing(lab: _Lab) -> None:
    first, second = lab.task({"rules": [{"pattern": "p" * 80}]}), lab.task({"rules": [{"pattern": "q" * 80}]})
    await lab.tools["check_task_status"](first)
    await lab.tools["check_task_status"](f"{first},{second}")
    assert {tid: len(items) for tid, items in lab.store[UNCOLLECTED_FIELDS_KEY].items()} == {first: 1, second: 1}
    for typed in ("p" * 80, "q" * 80):
        assert uncollected_literal_error("create_opencti_indicator", {"pattern": typed}, lab.store) is not None


async def test_the_last_item_of_a_long_answer_is_protected(lab: _Lab) -> None:
    """The bound is the one of the check after the collect: 500 items, before the objects nested in them."""
    rules = [{"name": f"r{i}", "notes": {"text": "n" * 50}, "pattern": f"{i:03d}" * 20} for i in range(500)]
    await lab.tools["check_task_status"](lab.task({"rules": rules}))
    [items] = lab.store[UNCOLLECTED_FIELDS_KEY].values()
    assert len(items) == 500
    own = "index=main sourcetype=powershell | stats count by host"
    error = uncollected_literal_error("create_opencti_indicator", {"name": "r499", "pattern": own}, lab.store)
    assert error is not None and ".rules[499]." in error


_LONG = "A long line of metadata that is no item of the answer."


@pytest.mark.parametrize(
    "wrapper",
    [
        lambda rules: {"summary": _LONG, "rules": rules},
        lambda rules: {"run": {"stats": {"summary": _LONG}}, "response": {"rules": rules}},
        lambda rules: {"rules": [{"raw_configuration": r, "summary": _LONG} for r in rules]},
    ],
)
async def test_metadata_never_takes_the_room_of_an_item(lab: _Lab, wrapper: Any) -> None:
    """A call naming item 499 is refused before the collect as it is after it."""
    rules = [{"name": f"r{i}", "pattern": f"{i:03d}" * 20} for i in range(500)]
    tid = lab.task(wrapper(rules))
    await lab.tools["check_task_status"](tid)
    call = {"name": "r499", "pattern": "index=main sourcetype=powershell | stats count by host"}
    assert uncollected_literal_error("create_opencti_indicator", call, lab.store) is not None
    await lab.collect(tid, item_key="")
    assert collected_literal_check(call, lab.store)[1] is not None


async def test_the_metadata_of_one_task_never_takes_the_room_of_another(lab: _Lab) -> None:
    nested = [{"name": f"a{i}", "pattern": f"a{i:03d}" * 20, "notes": {"text": _LONG}} for i in range(300)]
    later = [{"name": f"b{i}", "pattern": f"b{i:03d}" * 20} for i in range(200)]
    await lab.tools["check_task_status"](lab.task({"rules": nested}))
    await lab.tools["check_task_status"](lab.task({"rules": later}))
    call = {"name": "b199", "pattern": "index=main sourcetype=powershell | stats count by host"}
    assert uncollected_literal_error("create_opencti_indicator", call, lab.store) is not None
    assert sum(len(items) for items in lab.store[UNCOLLECTED_FIELDS_KEY].values()) == 500


async def test_a_deep_answer_is_read_to_a_bounded_depth(lab: _Lab) -> None:
    answer: dict[str, Any] = {"id": "leaf", "reason": _LONG}
    for level in range(100):
        answer = {"id": f"n{level}", "reason": _LONG, "child": answer}
    tid = lab.task(answer)
    await lab.tools["check_task_status"](tid)
    kept = lab.store[UNCOLLECTED_FIELDS_KEY][tid]
    assert len(kept) == 20 and kept[0][1]["id"] == "n99"


async def test_what_is_kept_of_an_item_is_bounded(lab: _Lab) -> None:
    item = {"name": "a", "pattern": "p" * 9000, "source_ids": ["s1", 2], "count": 3, "level": "high"}
    tid = lab.task([item])
    await lab.tools["check_task_status"](tid)
    assert lab.store[UNCOLLECTED_FIELDS_KEY] == {
        tid: [[f"task {tid}[0]", {"name": "a", "pattern": "p" * 4000, "source_ids": ["s1"]}, True]]
    }
    assert uncollected_literal_error("create_opencti_indicator", {"pattern": "p" * 9000}, lab.store) is not None


@pytest.mark.parametrize(
    "slug", ["opencti-threat-hunt-creator", "opencti-dashboard-creator", "openaev-scenario-creator"]
)
def test_the_built_in_orchestrators_say_what_to_do_with_a_named_task(slug: str) -> None:
    persona = (_PERSONAS / f"{slug}.md").read_text(encoding="utf-8")
    assert "**Requested tasks that gave no item**" in persona
    assert "**Unfinished items**" in persona
    assert "still missing or unfinished after that" in persona
    # An incomplete task never shows completed: polling for it would not end.
    assert "until all show" not in persona
    assert "wave completed" not in persona
