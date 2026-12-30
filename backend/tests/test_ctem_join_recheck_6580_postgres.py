# SPDX-License-Identifier: Apache-2.0

"""#6580 on PostgreSQL: a signal the scope gate joins to a case that waits for a decision asks for the re-check.

The gate joins hunt hits and held signals itself, on every path that decides a signal. The request is raised once,
after the commit, whatever the path, and only with the join it speaks of.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import func, select

from app.models.ctem_case import CtemCaseEvent
from app.models.ctem_signal import CtemSignal
from app.models.work_item import WorkItem
from app.services.ctem.cases import case_open, case_publish, signal_admission, signal_record
from app.services.ctem.scoping import commit_events, loop_requests, scope_gate, scope_gate_store, stale_decisions
from app.services.ctem.signals import signals
from tests.test_ctem_held_close_6580_postgres import _decision
from tests.test_ctem_hunt_priority_7180_postgres import COUNTS, HITS, World, _world

pytestmark = pytest.mark.integration

TRIAGE = f"{HITS}:triage"
RESCOPE = loop_requests.CASE_RESCOPE_REQUESTED
CVE = "CVE-2026-4242"


@pytest.fixture(autouse=True)
def raised(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The name of each event published."""
    names: list[str] = []

    async def publish(events: Any) -> int:
        names.extend(name for name, _data, _event_id in events.items)
        return len(events.items)

    monkeypatch.setattr(case_publish, "publish_pending", publish)
    return names


class Waiting:
    """The threat's case, waiting for a person's decision."""

    def __init__(self, world: World, item: WorkItem) -> None:
        self.world, self.db, self.item = world, world.db, item

    async def stored(self, key: str = TRIAGE, **kw: Any) -> tuple[CtemSignal, bool]:
        values: dict[str, Any] = {
            "trigger_path": "relevant_threat",
            "source_provider": "opencti",
            "subject_kind": "threat",
            "subject_ref": "f1e2d3c4-b5a6-4978-8a6b-5c4d3e2f1a0b",
            "lens": "inside",
            "evidence": {**COUNTS, "rule": "r", "verdict": "benign"},
            **kw,
        }
        return await signal_record.record_signal(
            self.db,
            organization_id=self.world.org,
            signal=signals.SignalInput(**values, dedupe_key=key),
            recorded_via="tool",
            recorded_by=signals.SYSTEM_ACTOR,
            now=datetime.now(UTC),
        )

    async def record(self, key: str = TRIAGE, **kw: Any) -> CtemSignal:
        """Recorded as a tool call does it: the gate, the commit, then the events the gate answered."""
        row, created = await self.stored(key, **kw)
        pending = await signal_admission.evaluate_after_record(self.db, row, created=created)
        await self.commit()
        await case_publish.publish_pending(pending)
        await self.db.refresh(row)
        return row

    async def commit(self) -> None:
        await self.db.commit()
        await asyncio.gather(*commit_events._in_flight)

    async def requests(self) -> int:
        query = select(func.count(CtemCaseEvent.id)).where(
            CtemCaseEvent.case_id == self.world.case.id, CtemCaseEvent.kind == loop_requests.LOOP_REQUESTED
        )
        return int(await self.db.scalar(query) or 0)

    async def flagged(self) -> list[str]:
        await self.db.refresh(self.item)
        return stale_decisions.joined_signals(self.item.payload)


@asynccontextmanager
async def _waiting() -> AsyncIterator[Waiting]:
    async with _world() as world:
        world.case.state = "waiting_decision"
        _, item = await _decision(world.db, world.case)
        await world.db.commit()
        yield Waiting(world, item)


async def _parked(case: Waiting) -> CtemSignal:
    """A hunt hit recorded before its threat's case could take it."""
    keys, case.world.case.keys = case.world.case.keys, ["manual:other"]
    row = await case.record()
    assert row.case_id is None and row.state == "to_validate"
    case.world.case.keys = keys
    await case.db.commit()
    return row


def _decided(monkeypatch: pytest.MonkeyPatch, state: str, reason_code: str) -> None:
    """The gate's decision, with another outcome."""
    decide = scope_gate.decide

    def forced(*args: Any, **kw: Any) -> Any:
        decision = decide(*args, **kw)
        record = {**decision.record, "outcome": state, "state": state, "reason_code": reason_code}
        record.pop("incomplete", None)
        return replace(decision, outcome=state, record=record)

    monkeypatch.setattr(scope_gate, "decide", forced)


async def test_two_triages_that_join_a_waiting_case_ask_for_one_re_check(raised: list[str]) -> None:
    async with _waiting() as case:
        other = {**COUNTS, "rule": "other", "verdict": "benign: our own tests"}
        rows = [await case.record(), await case.record(TRIAGE.replace("c0ffee00", "c0ffee01"), evidence=other)]
        assert {r.case_id for r in rows} == {case.world.case.id}
        assert await case.flagged() == [str(r.id) for r in rows]
        assert await case.requests() == 1
        assert sorted(raised) == [RESCOPE, signals.SIGNAL_RECORDED, signals.SIGNAL_RECORDED]


async def test_a_signal_held_on_a_threshold_that_joins_its_covering_case_asks_too(
    raised: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _waiting() as case:
        case.world.case.remediation_kind = "patch"
        case.world.case.keys = [f"patch:vulnerability/{CVE.lower()}"]
        await case.db.commit()
        _decided(monkeypatch, "watchlist", "score_missing")
        row = await case.record(
            "held",
            trigger_path="new_vulnerability",
            subject_kind="vulnerability",
            subject_ref=CVE,
            evidence={"cve": CVE},
        )
        assert row.case_id == case.world.case.id and (row.decision or {})["reason_params"]["held_on"] == "score_missing"
        assert await case.flagged() == [str(row.id)]
        assert await case.requests() == 1 and raised.count(RESCOPE) == 1


async def test_a_gate_attempt_that_fails_after_the_join_leaves_no_second_request(
    raised: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    evaluate, attempts = scope_gate_store.evaluate, 0

    async def flaky(*args: Any, **kw: Any) -> Any:
        nonlocal attempts
        attempts += 1
        done = await evaluate(*args, **kw)
        if attempts == 1:
            raise RuntimeError("after the join")
        return done

    async with _waiting() as case:
        monkeypatch.setattr(scope_gate_store, "evaluate", flaky)
        row = await case.record()
        assert attempts == 2 and await case.flagged() == [str(row.id)]
        assert await case.requests() == 1 and raised.count(RESCOPE) == 1


async def test_a_gate_that_fails_twice_after_the_join_asks_nothing(
    raised: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    evaluate = scope_gate_store.evaluate

    async def broken(*args: Any, **kw: Any) -> Any:
        await evaluate(*args, **kw)
        raise RuntimeError("after the join")

    async with _waiting() as case:
        monkeypatch.setattr(scope_gate_store, "evaluate", broken)
        row = await case.record()
        assert row.case_id is None and await case.flagged() == []
        assert await case.requests() == 0 and raised == [signals.SIGNAL_RECORDED]


async def test_a_case_step_that_fails_after_the_join_keeps_the_request(
    raised: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fails(*_args: Any, **_kw: Any) -> Any:
        raise RuntimeError("no case step")

    async with _waiting() as case:
        monkeypatch.setattr(case_open, "open_from_signal", fails)
        row = await case.record()
        assert row.case_id == case.world.case.id
        assert await case.requests() == 1 and raised.count(RESCOPE) == 1


async def _pass(case: Waiting, row: CtemSignal) -> None:
    await scope_gate_store._decide_again(case.db, [row], isolate=True)


async def _recheck(case: Waiting, row: CtemSignal) -> None:
    await scope_gate_store.triage(case.db, [row], action="recheck", actor="a", evaluator_id=None)


@pytest.mark.parametrize("decide", [_pass, _recheck])
async def test_a_parked_hit_that_joins_in_a_later_pass_asks_after_the_commit(
    raised: list[str], decide: Callable[[Waiting, CtemSignal], Any]
) -> None:
    async with _waiting() as case:
        row = await _parked(case)
        raised.clear()
        await decide(case, row)
        assert row.case_id == case.world.case.id
        await asyncio.sleep(0)
        assert raised == [], "nothing before the commit"
        await case.commit()
        assert await case.flagged() == [str(row.id)]
        assert await case.requests() == 1 and raised == [RESCOPE], "the request alone, no ctem_signal.triaged"
        await case.commit()
        assert raised == [RESCOPE], "raised once"


async def test_a_pass_rolled_back_asks_nothing(raised: list[str]) -> None:
    async with _waiting() as case:
        row = await _parked(case)
        raised.clear()
        await _recheck(case, row)
        await case.db.rollback()
        await case.db.refresh(case.world.case)
        await case.commit()
        assert await case.requests() == 0 and raised == []


async def test_a_sighting_or_a_pass_that_changes_a_verdict_raises_no_triaged(
    raised: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _waiting() as case:
        await _parked(case)
        _decided(monkeypatch, "watchlist", "held")
        case.world.case.keys = ["manual:other"]
        await case.db.commit()
        row = await case.record()
        assert row.state == "watchlist", "decided again"
        _decided(monkeypatch, "to_validate", "held")
        await _pass(case, row)
        await case.commit()
        assert row.state == "to_validate"
        assert signals.SIGNAL_TRIAGED not in raised
