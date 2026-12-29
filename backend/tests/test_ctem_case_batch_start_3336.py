# SPDX-License-Identifier: Apache-2.0

"""A batched CTEM case run keeps its live cases when one was merged or deleted (#3336).

The #2570 gate read only the first event of a batch and counted a merged case
as gone, so one merged or deleted case ended the whole batch. Now every event
is read: the deleted cases are dropped, a merged case is followed to its
survivor, the context is re-headed on the first event left, and the run is
skipped only when no case remains.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import assignment_engine as ae
from app.services import event_batching
from app.services.ctem.cases import case_run_start as run_start
from app.services.ctem.cases import cases_store as store

pytestmark = pytest.mark.asyncio


class _Result:
    def __init__(self, ids: set[uuid.UUID], *, scalar: bool = False) -> None:
        self._ids = ids
        self._scalar = scalar

    def scalars(self) -> _Result:
        return _Result(self._ids, scalar=True)

    def all(self) -> list[Any]:
        # The existence read answers (id, demo) rows since #3475; none of these cases is a demo copy.
        return list(self._ids) if self._scalar else [(case_id, False) for case_id in self._ids]


class _Db:
    """Answers the existence read with the live ids it was given."""

    def __init__(self, live: set[uuid.UUID]) -> None:
        self.live = live

    async def execute(self, _stmt: Any) -> _Result:
        return _Result(self.live)


def _merges(monkeypatch: pytest.MonkeyPatch, merged: dict[uuid.UUID, uuid.UUID]) -> None:
    async def _into(_db: Any, case_id: uuid.UUID, *, organization_id: Any) -> store.MergedCase | None:
        survivor = merged.get(case_id)
        if survivor is None:
            return None
        return store.MergedCase(case_id=case_id, survivor_id=survivor, at=datetime(2026, 12, 1, tzinfo=UTC), actor="x")

    monkeypatch.setattr(store, "merged_into", _into)


def _event(case_id: uuid.UUID) -> dict[str, Any]:
    return {
        "event": "ctem_case.opened",
        "event_id": f"e-{case_id}",
        "object_type": "ctem_case",
        "object_id": str(case_id),
        "occurred_at": f"t-{case_id}",
    }


def _batch_run(*case_ids: uuid.UUID) -> SimpleNamespace:
    payload = event_batching.batch_payload(_event(case_ids[0]), 60)
    for case_id in case_ids[1:]:
        payload = event_batching.merged_payload(payload, _event(case_id))
    head = _event(case_ids[0])
    context = {
        "type": "platform_event",
        "event": "ctem_case.opened",
        "event_id": head["event_id"],
        "object_type": "ctem_case",
        "object_id": head["object_id"],
        "occurred_at": head["occurred_at"],
        event_batching.WINDOW_CONTEXT: 60,
    }
    return SimpleNamespace(id=uuid.uuid4(), trigger_context=context, trigger_payload=payload)


async def test_a_batch_keeps_its_live_case_and_follows_the_merged_one(monkeypatch: pytest.MonkeyPatch) -> None:
    a, b, c, s = (uuid.uuid4() for _ in range(4))
    _merges(monkeypatch, {a: s})
    run = _batch_run(a, b, c)

    assert await ae._ctem_case_gone(_Db({b}), run) is False

    kept = event_batching.events_of(run.trigger_payload)
    assert [e["object_id"] for e in kept] == [str(a), str(b)]
    assert kept[0][run_start.MERGED_INTO_KEY]["case_id"] == str(s)
    assert run.trigger_payload["event_count"] == 2
    # The context still opens with A, now carrying its survivor for the #2289 check.
    assert run.trigger_context["object_id"] == str(a)
    assert run.trigger_context[run_start.MERGED_INTO_KEY]["case_id"] == str(s)
    notes = " | ".join(run.trigger_context[run_start.DROPPED_KEY])
    assert f"case {c} dropped: deleted" in notes and f"case {a} merged into {s}" in notes


async def test_a_dropped_first_event_re_heads_the_context(monkeypatch: pytest.MonkeyPatch) -> None:
    a, b, c = (uuid.uuid4() for _ in range(3))
    _merges(monkeypatch, {})
    run = _batch_run(a, b, c)

    assert await ae._ctem_case_gone(_Db({b, c}), run) is False

    assert [e["object_id"] for e in event_batching.events_of(run.trigger_payload)] == [str(b), str(c)]
    for key in ("event_id", "object_id", "occurred_at"):
        assert run.trigger_context[key] == _event(b)[key]
    assert run_start.MERGED_INTO_KEY not in run.trigger_context
    # The #2289 start check now reads the live case B.
    assert run_start.case_of(run.trigger_context) == b


async def test_a_merged_case_whose_survivor_is_listed_is_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    _merges(monkeypatch, {a: b})
    run = _batch_run(a, b)

    assert await ae._ctem_case_gone(_Db({b}), run) is False

    assert [e["object_id"] for e in event_batching.events_of(run.trigger_payload)] == [str(b)]
    assert "already works" in run.trigger_context[run_start.DROPPED_KEY][0]


async def test_a_batch_of_deleted_cases_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    _merges(monkeypatch, {})
    run = _batch_run(a, b)
    before = dict(run.trigger_payload)

    assert await ae._ctem_case_gone(_Db(set()), run) is True
    assert run.trigger_payload == before


async def test_a_live_batch_is_left_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    _merges(monkeypatch, {})
    run = _batch_run(a, b)
    before_payload, before_context = dict(run.trigger_payload), dict(run.trigger_context)

    assert await ae._ctem_case_gone(_Db({a, b}), run) is False
    assert (run.trigger_payload, run.trigger_context) == (before_payload, before_context)


async def test_a_single_merged_case_proceeds_with_its_survivor(monkeypatch: pytest.MonkeyPatch) -> None:
    a, s = uuid.uuid4(), uuid.uuid4()
    _merges(monkeypatch, {a: s})
    context = {"type": "platform_event", "event": "ctem_case.opened", "object_type": "ctem_case", "object_id": str(a)}
    run = SimpleNamespace(id=uuid.uuid4(), trigger_context=context, trigger_payload=_event(a))

    assert await ae._ctem_case_gone(_Db(set()), run) is False
    assert run.trigger_context[run_start.MERGED_INTO_KEY]["case_id"] == str(s)
    assert run.trigger_context["object_id"] == str(a)
    assert run.trigger_payload == _event(a)


async def test_a_single_deleted_case_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    a = uuid.uuid4()
    _merges(monkeypatch, {})
    context = {"type": "platform_event", "event": "ctem_case.opened", "object_type": "ctem_case", "object_id": str(a)}
    run = SimpleNamespace(id=uuid.uuid4(), trigger_context=context, trigger_payload=_event(a))

    assert await ae._ctem_case_gone(_Db(set()), run) is True


async def test_the_remainder_of_a_split_batch_still_carries_the_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    a, b, c, s = (uuid.uuid4() for _ in range(4))
    _merges(monkeypatch, {a: s})
    run = _batch_run(a, b, c)

    assert await ae._ctem_case_gone(_Db({b, c}), run) is False

    first, remainder = event_batching.split_batch(run.trigger_payload)
    assert first["object_id"] == str(a) and first[run_start.MERGED_INTO_KEY]["case_id"] == str(s)
    assert remainder is not None
    assert [e["object_id"] for e in event_batching.events_of(remainder)] == [str(b), str(c)]
    context = event_batching.remainder_context(run.trigger_context, remainder, str(run.id))
    # The remainder opens with B and never inherits the first event's survivor or drop notes.
    assert context["object_id"] == str(b)
    assert run_start.MERGED_INTO_KEY not in context and run_start.DROPPED_KEY not in context
