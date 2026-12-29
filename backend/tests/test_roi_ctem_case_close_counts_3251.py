"""A CTEM case closed by a close counts its decision (#3251 reopen).

A person's (or a retired asset's) close cancels the case's ``<key>:case:<id>`` loop
item (``ctem_case_delete.cancel_case_work``, #2494). Only a transition into ``done``
used to write the ROI record, so a case taken to a decision by a close never counted.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.services import roi_backfill, roi_records
from app.services.ctem.cases import case_delete as ctem_case_delete

_NOW = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


async def _no_cards(*_args, **_kwargs):
    return []


def _item(key: str, *, owner: uuid.UUID | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        owner_agent_id=owner if owner is not None else uuid.uuid4(),
        correlation_key=key,
        status="open",
        claimed_by_run_id=None,
        blocked_reason=None,
        blocked_on=[],
    )


async def test_a_close_records_the_cancelled_case_loop_item(monkeypatch):
    case_id = uuid.uuid4()
    loop_item = _item(f"ctem:f1:case:{case_id}")
    other = _item(f"ctem:f1:case:{case_id}:evidence")
    no_owner = _item(f"ctem:f2:case:{case_id}")
    no_owner.owner_agent_id = None
    calls: list[dict] = []

    async def _open_items(_db, _case):
        return [loop_item, other, no_owner]

    async def _armed_timers(_db, _case):
        return []

    async def _record(_db, **kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(ctem_case_delete, "_open_items", _open_items)
    monkeypatch.setattr(ctem_case_delete, "_armed_timers", _armed_timers)
    monkeypatch.setattr(roi_records, "record_work_item_units", _record)
    # No session: the past_due card read of the close (#4383) is not this test's subject.
    monkeypatch.setattr(ctem_case_delete, "_cancel_past_due_cards", _no_cards)

    items, _ = await ctem_case_delete.cancel_case_work(
        None,
        SimpleNamespace(id=case_id),
        item_result="Cancelled: closed",
        timer_outcome="cancelled",
        now=_NOW,
        count_decision=True,
    )

    assert {i.status for i in items} == {"cancelled"}
    assert [(c["work_item_id"], c["cancelled_by_close"]) for c in calls] == [(loop_item.id, True)]
    assert calls[0]["correlation_key"] == loop_item.correlation_key


async def test_a_delete_records_nothing(monkeypatch):
    case_id = uuid.uuid4()
    calls: list[dict] = []

    async def _open_items(_db, _case):
        return [_item(f"ctem:f1:case:{case_id}")]

    async def _armed_timers(_db, _case):
        return []

    async def _record(_db, **kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(ctem_case_delete, "_open_items", _open_items)
    monkeypatch.setattr(ctem_case_delete, "_armed_timers", _armed_timers)
    monkeypatch.setattr(roi_records, "record_work_item_units", _record)
    # No session: the past_due card read of the close (#4383) is not this test's subject.
    monkeypatch.setattr(ctem_case_delete, "_cancel_past_due_cards", _no_cards)

    await ctem_case_delete.cancel_case_work(
        None, SimpleNamespace(id=case_id), item_result="Cancelled: deleted", timer_outcome="cancelled", now=_NOW
    )

    assert calls == []


@pytest.mark.parametrize("key", ["dev:xtm-one-3251", None, "ctem:f1:case:not-a-uuid"])
async def test_a_cancelled_item_that_names_no_case_never_counts(key):
    # Returns before any database read: no session needed.
    assert (
        await roi_records.record_work_item_units(
            None, work_item_id=uuid.uuid4(), agent_id=uuid.uuid4(), correlation_key=key, cancelled_by_close=True
        )
        is None
    )


def test_the_backfill_reads_cancelled_items_and_says_so():
    # The retroactive pass applies the same rule: the docstring states it and the query reads both statuses.
    assert "cancelled" in (roi_backfill.__doc__ or "")
    source = roi_backfill._backfill_work_items.__code__.co_consts
    assert any(isinstance(c, tuple) and set(c) == {"done", "cancelled"} for c in source)
