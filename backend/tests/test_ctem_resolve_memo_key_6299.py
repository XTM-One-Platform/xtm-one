# SPDX-License-Identifier: Apache-2.0

"""#6299: a finished resolve is kept under a digest of its facts, never under their text.

The scope gate keeps up to ``RESOLVE_MEMO_SIZE`` resolves. The facts of a signal carry the inventory records its
evidence hosts name past the profile's cap, 400 at most, and the memo keyed each resolve by their ``repr``: a text of
several hundred KB per entry, that neither a heap census nor the interpreter's block count shows. On ctem.one the
process of the organization syncs kept about 620 MiB more after them, with fewer blocks and no more objects than before.
"""

from __future__ import annotations

import gc
import tracemalloc
from collections import OrderedDict
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.organization import profile as org_context

#: Signals the soak resolves on one profile, each naming the most records one signal reads.
SIGNALS = 40


class _Held:
    """A stand-in for a profile or link index."""


def _row(n: int) -> dict[str, Any]:
    return {
        "name": f"laptop-{n}",
        "external_id": f"device-{n}",
        "source": "intune",
        "hostname": f"laptop-{n}.corp.example",
        "ip": [f"10.0.{n // 250}.{n % 250}"],
    }


def _facts(signal: int, records: tuple[Any, ...]) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="cve",
        lens="exposure",
        subject_kind="software",
        subject_ref=f"signal-{signal}",
        evidence_inventory=records,
    )


@pytest.fixture(autouse=True)
def _own_memo(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "_RESOLVE_MEMO", OrderedDict())
    monkeypatch.setattr(store, "_RESOLVE_GENERATIONS", {})
    monkeypatch.setattr(gate, "resolve", lambda *_a, **_k: gate.Resolution())


async def test_the_memo_does_not_keep_the_text_of_the_facts() -> None:
    records = tuple(org_context.shared_asset_entry(_row(n)) for n in range(store.EVIDENCE_INVENTORY_ROWS_MAX))
    one_text = len(repr(_facts(0, records)))
    assert one_text > 100_000  # the soak stands for something: one signal's facts are a large text
    profile, index = _Held(), _Held()
    # The first resolves start the threads of the CPU lane and import what they need: not what the memo keeps.
    for signal in range(SIGNALS):
        await store._resolve_task(profile, _facts(-1 - signal, records), index)
    gc.collect()
    tracemalloc.start()
    try:
        before = tracemalloc.take_snapshot()
        for signal in range(SIGNALS):
            await store._resolve_task(profile, _facts(signal, records), index)
        gc.collect()
        grown = tracemalloc.take_snapshot().compare_to(before, "lineno")
    finally:
        tracemalloc.stop()
    kept = sum(stat.size_diff for stat in grown)
    assert len(store._RESOLVE_MEMO) == 2 * SIGNALS
    assert kept < one_text, f"{SIGNALS} resolves keep {kept:,} bytes; the text of one is {one_text:,}"


async def test_the_same_facts_are_resolved_once_and_other_facts_apart() -> None:
    profile, index = _Held(), _Held()
    records = tuple(org_context.shared_asset_entry(_row(n)) for n in range(3))
    first = store._resolve_task(profile, _facts(1, records), index)
    await first
    assert store._resolve_task(profile, _facts(1, records), index) is first
    assert store._resolution_held(profile, _facts(1, records), index) is first.result()
    # A field the resolve reads makes another key, a record of the evidence included.
    for other in (_facts(2, records), _facts(1, records[:2]), replace(_facts(1, records), cve_software=("openssl",))):
        assert store._resolution_held(profile, other, index) is None
        assert store._resolve_task(profile, other, index) is not first


async def test_two_signals_naming_the_same_record_hold_one_entry() -> None:
    """The records read past the profile's cap are the shared entries, as the profile's own are."""

    record = SimpleNamespace(
        fields={"name": "laptop-1", "hostname": "laptop-1.corp.example"},
        source="intune",
        external_id="device-1",
        sync_id="",
    )

    class _Nested:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *_exc: object) -> None:
            return None

    class _Db:
        def begin_nested(self) -> _Nested:
            return _Nested()

        async def execute(self, _statement: Any) -> Any:
            return SimpleNamespace(scalars=lambda: [record])

    org: Any = "00000000-0000-0000-0000-000000006299"
    db: Any = _Db()
    first = await store._evidence_inventory_rows(db, org, ["laptop-1"])
    second = await store._evidence_inventory_rows(db, org, ["laptop-1.corp.example"])
    assert first[0].name == "laptop-1"
    assert first[0] is second[0]
