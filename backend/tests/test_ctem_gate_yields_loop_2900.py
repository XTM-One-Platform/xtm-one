# SPDX-License-Identifier: Apache-2.0

"""#2900: re-deciding signals (a case delete's released ones, the bulk passes) hands the event
loop back between rows, so a batch of CPU-bound ``gate.resolve`` calls never blocks the web pod."""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store

ROWS = 5


def _facts() -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="new_threat",
        lens="world",
        subject_kind="threat",
        subject_ref="report--1",
        subject_label="Metabase pre-auth RCE CVE-2023-38646",
        source_provider="opencti",
        evidence={"stix_type": "report"},
    )


def _row() -> Any:
    return SimpleNamespace(
        id=str(uuid.uuid4()), organization_id="org", state="new", recorded_by=str(uuid.uuid4()), decision=None
    )


class _Ticker:
    """A concurrent task counting how often the loop let it run while the pass works."""

    def __init__(self) -> None:
        self.ticks = 0
        self.seen: list[int] = []

    async def run(self) -> None:
        while True:
            self.ticks += 1
            await asyncio.sleep(0)


@pytest.fixture
def no_io(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none(*_a: Any, **_kw: Any) -> None:
        return None

    async def _scenarios(_db: Any, *, user_id: Any, **_kw: Any) -> gate.ScenarioIndex:
        return gate.ScenarioIndex()

    monkeypatch.setattr(store, "_profile", _none)
    monkeypatch.setattr(store, "_primary_assets", _none)
    monkeypatch.setattr(store, "default_scenario_reader", _none)
    monkeypatch.setattr(store, "read_scenarios", _scenarios)


async def test_decide_again_yields_between_rows(no_io: None, monkeypatch: pytest.MonkeyPatch) -> None:
    ticker = _Ticker()

    async def _evaluate(_db: Any, _row: Any, **_kw: Any) -> None:
        # A cached decision: CPU work only, no suspension point of its own.
        ticker.seen.append(ticker.ticks)

    async def _prepared(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(store, "evaluate", _evaluate)
    monkeypatch.setattr(store, "prepare_cve_reads", _prepared)
    task = asyncio.create_task(ticker.run())
    await asyncio.sleep(0)
    try:
        await store._decide_again(SimpleNamespace(info={}), [_row() for _ in range(ROWS)])
    finally:
        task.cancel()
    assert len(ticker.seen) == ROWS
    assert all(later > earlier for earlier, later in zip(ticker.seen, ticker.seen[1:], strict=False))


async def test_prepare_cve_reads_yields_between_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    ticker = _Ticker()

    async def _software(*_a: Any, **_kw: Any) -> gate.SignalFacts:
        # A cached read: gate.resolve only, CPU-bound.
        ticker.seen.append(ticker.ticks)
        return _facts()

    monkeypatch.setattr(store, "facts_of", lambda _row: _facts())
    monkeypatch.setattr(store, "_with_remote_software", _software)
    db = SimpleNamespace(info={}, in_nested_transaction=lambda: False)
    task = asyncio.create_task(ticker.run())
    await asyncio.sleep(0)
    try:
        await store.prepare_cve_reads(
            db, [_row() for _ in range(ROWS)], profiles={"org": None}, links={"org": None}, release=False
        )
    finally:
        task.cancel()
    assert len(ticker.seen) == ROWS
    assert all(later > earlier for earlier, later in zip(ticker.seen, ticker.seen[1:], strict=False))
