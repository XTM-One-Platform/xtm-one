# SPDX-License-Identifier: Apache-2.0

"""#6299: the scope gate's resolve memo never keeps a profile or link index generation alive for hours.

On ctem.one (19-20 Dec 2026) the single worker grew from about 1.9 GB to 6.1 GB in 1 to 3 hours and was
OOMKilled, while whole-heap collections found almost nothing to free: the memory was held, not garbage.
``_resolve_task`` keeps up to RESOLVE_MEMO_SIZE resolves and each entry holds its profile and link index
strongly; the drain builds both again every few minutes, so a count bound alone kept every generation of
the last 1,024 resolves alive. The soak below rebuilds the generation many times, as the passes do, and
asserts that only the recent generations stay reachable.
"""

from __future__ import annotations

import asyncio
import gc
import weakref
from collections import OrderedDict
from typing import Any

from app.services.ctem.scoping import read_cache
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store

#: Rebuilds of the profile and index the soak runs (about 2.5 hours of ctem.one passes at 5 minutes each).
GENERATIONS = 30
#: Resolves each generation runs (one pass of the drain decides tens of rows).
RESOLVES_PER_GENERATION = 20


class _Held:
    """A stand-in for a profile or link index: weakly referenceable, as the real ones."""

    def __init__(self, size: int = 1000) -> None:
        self.payload = list(range(size))


def _facts(n: int) -> gate.SignalFacts:
    return gate.SignalFacts(trigger_path="cve", lens="exposure", subject_kind="software", subject_ref=f"s{n}")


async def _soak(monkeypatch: Any, window: float, pause: float) -> list[weakref.ref[_Held]]:
    monkeypatch.setattr(gate, "resolve", lambda *_a, **_k: gate.Resolution())
    monkeypatch.setattr(store, "_RESOLVE_MEMO", OrderedDict())
    monkeypatch.setattr(store, "_RESOLVE_GENERATIONS", {})
    monkeypatch.setattr(store, "RESOLVE_GENERATION_SECONDS", window)
    refs: list[weakref.ref[_Held]] = []
    for _generation in range(GENERATIONS):
        profile, index = _Held(), _Held()
        refs += [weakref.ref(profile), weakref.ref(index)]
        await asyncio.gather(*(store._resolve_task(profile, _facts(n), index) for n in range(RESOLVES_PER_GENERATION)))
        del profile, index
        await asyncio.sleep(pause)
    gc.collect()
    return refs


async def test_old_generations_are_released_after_the_window(monkeypatch: Any) -> None:
    refs = await _soak(monkeypatch, window=0.05, pause=0.03)
    alive = sum(1 for ref in refs if ref() is not None)
    # The last generation (and at most the one before it) is held; the 28 older ones are freed with their resolves.
    assert alive <= 4, f"{alive} of {len(refs)} profiles and indexes still held"
    assert len(store._RESOLVE_MEMO) <= 2 * RESOLVES_PER_GENERATION
    assert len(store._RESOLVE_GENERATIONS) <= 2


async def test_growth_is_bounded_whatever_the_number_of_generations(monkeypatch: Any) -> None:
    refs = await _soak(monkeypatch, window=0.05, pause=0.03)
    held_first_half = sum(1 for ref in refs[: len(refs) // 2] if ref() is not None)
    # Flat after warm-up: nothing of the first half of the soak is reachable at its end.
    assert held_first_half == 0


async def test_a_generation_in_use_keeps_its_resolves(monkeypatch: Any) -> None:
    monkeypatch.setattr(gate, "resolve", lambda *_a, **_k: gate.Resolution())
    monkeypatch.setattr(store, "_RESOLVE_MEMO", OrderedDict())
    monkeypatch.setattr(store, "_RESOLVE_GENERATIONS", {})
    profile, index = _Held(), _Held()
    first = store._resolve_task(profile, _facts(1), index)
    await first
    # Within the window the same resolve is answered by the same task (#4409), never started again.
    assert store._resolve_task(profile, _facts(1), index) is first


async def test_the_window_covers_a_pass_started_on_the_previous_generation() -> None:
    assert store.RESOLVE_GENERATION_SECONDS >= read_cache.READ_CACHE_SECONDS
