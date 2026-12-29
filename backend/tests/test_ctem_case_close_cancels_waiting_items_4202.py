"""#4202: a case close also cancels the open items that wait on the case's own items.

A fleet health ``past_due`` card keyed on the case's loop item, or a gate-release
item keyed on the gate, names no case: ``_belongs_to`` never selected it, and the
``blocked_on`` release of its cancelled blocker reopened it with ``needs_human``
still true. ``_open_items`` now follows ``blocked_on`` from the case's own items
(bounded depth), so every path that goes through ``cancel_case_work`` (a close, a
delete, a retired-asset resolve) cancels them together. An item that also waits on
something outside the case's work, or only on another case's item, is untouched.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import case_delete as ctem_case_delete

NOW = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)


def _item(key: str, *, blocked_on: list[Any] | None = None, status: str = "blocked") -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        owner_agent_id=uuid.uuid4(),
        correlation_key=key,
        status=status,
        needs_human=True,
        claimed_by_run_id=None,
        blocked_reason=None,
        blocked_on=[str(b) for b in blocked_on or []],
        completed_at=None,
        result=None,
        created_at=None,
        payload={},
    )


class _Db:
    """Answers the case's own items to the ``_belongs_to`` read (no database)."""

    def __init__(self, own: list[Any]) -> None:
        self.own = own

    async def execute(self, _statement: Any) -> Any:
        own = list(self.own)
        return SimpleNamespace(scalars=lambda: iter(own))


@pytest.fixture
def graph(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Every open item of the platform; ``_waiting_on`` reads it as the ``blocked_on`` query would."""
    found: dict[str, Any] = {"items": [], "reads": []}

    async def _waiting_on(_db: Any, blocker_ids: list[str], *, lock: bool = False) -> list[Any]:
        found["reads"].append((sorted(blocker_ids), lock))
        wanted = set(blocker_ids)
        return [
            i
            for i in found["items"]
            if i.status not in ("done", "cancelled") and wanted.intersection(i.blocked_on or [])
        ]

    async def _armed_timers(_db: Any, _case: Any) -> list[Any]:
        return []

    monkeypatch.setattr(ctem_case_delete, "_waiting_on", _waiting_on)
    monkeypatch.setattr(ctem_case_delete, "_armed_timers", _armed_timers)
    return found


def _scenario(graph: dict[str, Any]) -> dict[str, Any]:
    case_id = uuid.uuid4()
    other_case = uuid.uuid4()
    loop_item = _item(f"ctem:f1:case:{case_id}", status="open")
    gate = _item(f"ctem:gate:{case_id}", status="open")
    advisory = _item(f"fleet-health:{uuid.uuid4()}:past_due:{loop_item.id}", blocked_on=[loop_item.id])
    release = _item(f"gate-release:{gate.id}", blocked_on=[gate.id])
    # Two levels: a card about the gate-release item.
    card_on_release = _item(f"fleet-health:{uuid.uuid4()}:past_due:{release.id}", blocked_on=[release.id])
    other_loop = _item(f"ctem:f1:case:{other_case}", status="open")
    unrelated = _item(f"fleet-health:{uuid.uuid4()}:past_due:{other_loop.id}", blocked_on=[other_loop.id])
    alive = _item("dev:something-else", status="open")
    mixed = _item("dev:waits-on-two", blocked_on=[loop_item.id, alive.id])
    graph["items"] = [loop_item, gate, advisory, release, card_on_release, other_loop, unrelated, alive, mixed]
    return {
        "case": SimpleNamespace(id=case_id, validations=[], attack_path=None),
        "own": [loop_item, gate],
        "waiting": [advisory, release, card_on_release],
        "untouched": [other_loop, unrelated, alive, mixed],
    }


async def test_a_close_cancels_the_advisory_and_the_gate_release_waiting_on_the_case(graph: dict[str, Any]) -> None:
    s = _scenario(graph)
    items, _ = await ctem_case_delete.cancel_case_work(
        _Db(s["own"]),  # type: ignore[arg-type]
        s["case"],
        item_result=f"Cancelled: CTEM case {s['case'].id} moved to resolved by the platform.",
        timer_outcome="cancelled",
        now=NOW,
    )
    assert {i.id for i in items} == {i.id for i in s["own"] + s["waiting"]}
    for item in s["waiting"]:
        assert item.status == "cancelled" and item.needs_human is False and item.completed_at == NOW
        assert str(s["case"].id) in item.result and "resolved" in item.result


async def test_an_item_of_another_case_or_with_a_live_blocker_is_untouched(graph: dict[str, Any]) -> None:
    s = _scenario(graph)
    await ctem_case_delete.cancel_case_work(
        _Db(s["own"]),  # type: ignore[arg-type]
        s["case"],
        item_result="Cancelled: closed",
        timer_outcome="cancelled",
        now=NOW,
    )
    for item in s["untouched"]:
        assert item.status != "cancelled" and item.needs_human is True and item.result is None


async def test_a_delete_cancels_the_waiting_items_too(graph: dict[str, Any]) -> None:
    s = _scenario(graph)
    items, _ = await ctem_case_delete.cancel_case_work(
        _Db(s["own"]),  # type: ignore[arg-type]
        s["case"],
        item_result=ctem_case_delete.CANCELLED_ITEM_RESULT.format(case_id=s["case"].id, actor="admin", reason=""),
        timer_outcome=ctem_case_delete.CANCELLED_TIMER_OUTCOME.format(case_id=s["case"].id),
        now=NOW,
    )
    assert {i.id for i in s["waiting"]} <= {i.id for i in items}
    assert all("was deleted" in i.result for i in s["waiting"])


async def test_a_retired_asset_cleanup_reads_the_waiting_items_locked(graph: dict[str, Any]) -> None:
    # The bounded cleanup of an earlier close (retired asset, recompute) reads every row locked (#3560).
    s = _scenario(graph)
    items, _ = await ctem_case_delete.cancel_case_work(
        _Db(s["own"]),  # type: ignore[arg-type]
        s["case"],
        item_result="Cancelled: asset retired",
        timer_outcome="cancelled",
        now=NOW,
        filed_before=NOW,
    )
    assert {i.id for i in s["waiting"]} <= {i.id for i in items}
    assert graph["reads"] and all(lock for _ids, lock in graph["reads"])


async def test_the_walk_is_bounded(graph: dict[str, Any]) -> None:
    case_id = uuid.uuid4()
    own = _item(f"ctem:f1:case:{case_id}", status="open")
    chain = [own]
    for n in range(ctem_case_delete.WAITING_DEPTH + 2):
        chain.append(_item(f"dev:chain-{n}", blocked_on=[chain[-1].id]))
    graph["items"] = chain
    found = await ctem_case_delete._waiting_items(None, [own])  # type: ignore[arg-type]
    assert [i.id for i in found] == [i.id for i in chain[1 : ctem_case_delete.WAITING_DEPTH + 1]]


async def test_no_waiting_read_without_own_items(graph: dict[str, Any]) -> None:
    assert await ctem_case_delete._waiting_items(None, []) == []  # type: ignore[arg-type]
    assert graph["reads"] == []


async def test_the_waiting_query_compiles_on_postgres() -> None:
    from sqlalchemy.dialects import postgresql

    captured: list[Any] = []

    class _Capture:
        async def execute(self, statement: Any) -> Any:
            captured.append(statement)
            return SimpleNamespace(scalars=lambda: iter(()))

    await ctem_case_delete._waiting_on(_Capture(), [str(uuid.uuid4())])  # type: ignore[arg-type]
    sql = str(captured[0].compile(dialect=postgresql.dialect()))
    assert "@>" in sql and "blocked_on" in sql
