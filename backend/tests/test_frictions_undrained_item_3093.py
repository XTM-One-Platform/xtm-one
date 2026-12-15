"""A friction disposed to a work item no inbox drains (#3093).

A ``harness`` friction disposed ``work_item`` to an open item whose owner has
no work-item inbox (pickup state ``manual``) or none that takes it
(``filtered_out``) is refused and stays undisposed; another class is accepted
with a warning in the tool's answer; an item an inbox takes, or a finished
one, is accepted as before.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from app.services import frictions, work_item_context
from app.services.builtin_tools import build_friction_tools
from app.tools.base import ToolCall
from tests.test_frictions import (AGENT, RUN, USER,  # noqa: F401  (fixtures)
                                  published, store)

OWNER = str(uuid.uuid4())


@pytest.fixture
def item_world(monkeypatch):
    """One work item, its status and its pickup state, as the tests set them."""
    world = {"item": {"id": str(uuid.uuid4()), "owner_agent_id": OWNER, "status": "open"}, "state": "manual"}
    reads: list[str] = []

    async def fake_get_work_item(ref, *, user_id=None, reader=None):
        return dict(world["item"]) if ref == world["item"]["id"] else None

    async def fake_pickup_state(item):
        reads.append(item["id"])
        return world["state"]

    import app.services.work_item as wi

    monkeypatch.setattr(wi, "get_work_item", fake_get_work_item)
    monkeypatch.setattr(work_item_context, "new_item_pickup_state", fake_pickup_state)
    world["reads"] = reads
    return world


def _dispose(store, friction_class: str, ref: str) -> tuple[str, object]:  # noqa: F811
    _, executor = build_friction_tools(str(USER), str(AGENT), run_id=RUN)

    async def call(name, **arguments):
        return (await executor.execute_tool(ToolCall(id=name, name=name, arguments=arguments))).content

    async def go():
        await call("record_friction", what="a module tool returned a partial body", where="update_x")
        fid = str(store.rows[-1].id)
        return await call("dispose_friction", id=fid, friction_class=friction_class, disposition="work_item", ref=ref)

    answer = asyncio.run(go())
    return answer, store.rows[-1].disposed_at


@pytest.mark.parametrize("state", ["manual", "filtered_out"])
def test_a_harness_friction_to_an_item_no_inbox_takes_is_refused(store, item_world, state):  # noqa: F811
    item_world["state"] = state
    answer, disposed_at = _dispose(store, "harness", item_world["item"]["id"])
    assert answer.startswith("Error:")
    assert f"no inbox takes work item {item_world['item']['id']}" in answer
    assert "an item whose owner has a work-item inbox" in answer and "shared_state" in answer
    assert "gaps register" in answer
    assert disposed_at is None
    assert store.rows[-1].disposition_kind is None


def test_a_harness_friction_to_an_item_an_inbox_takes_is_accepted(store, item_world):  # noqa: F811
    item_world["state"] = "automatic"
    answer, disposed_at = _dispose(store, "harness", item_world["item"]["id"])
    assert answer.startswith("Disposed")
    assert "Warning" not in answer
    assert disposed_at is not None and store.rows[-1].disposition_kind == "work_item"


def test_another_class_is_accepted_with_a_warning(store, item_world):  # noqa: F811
    answer, disposed_at = _dispose(store, "procedure", item_world["item"]["id"])
    assert answer.startswith("Disposed")
    assert "Warning: no inbox takes work item" in answer and "never done" in answer
    assert disposed_at is not None and store.rows[-1].friction_class == "procedure"


@pytest.mark.parametrize("status", ["done", "cancelled"])
def test_a_finished_item_is_accepted_with_no_warning_and_no_pickup_read(store, item_world, status):  # noqa: F811
    item_world["item"]["status"] = status
    answer, disposed_at = _dispose(store, "harness", item_world["item"]["id"])
    assert answer.startswith("Disposed") and "Warning" not in answer
    assert disposed_at is not None
    assert item_world["reads"] == []


def test_an_item_waiting_for_a_person_is_accepted(store, item_world):  # noqa: F811
    item_world["item"].update(status="blocked", needs_human=True)
    answer, disposed_at = _dispose(store, "harness", item_world["item"]["id"])
    assert answer.startswith("Disposed") and disposed_at is not None
    assert item_world["reads"] == []


def test_an_unreadable_pickup_state_leaves_the_disposition_as_written(store, item_world):  # noqa: F811
    item_world["state"] = None
    answer, disposed_at = _dispose(store, "harness", item_world["item"]["id"])
    assert answer.startswith("Disposed") and "Warning" not in answer
    assert disposed_at is not None


def test_the_service_returns_the_warning_field(store, item_world):  # noqa: F811
    scope = frictions.make_scope(AGENT, user_id=USER, run_id=RUN)
    friction, _ = asyncio.run(frictions.record_friction(scope, kind="manual", evidence="x"))
    out = asyncio.run(
        frictions.dispose_friction(
            friction["id"],
            agent_id=AGENT,
            user_id=USER,
            friction_class="knowledge",
            disposition="work_item",
            ref=item_world["item"]["id"],
        )
    )
    assert "no inbox takes work item" in out["warning"]
