# SPDX-License-Identifier: Apache-2.0

"""#3164: the scope gate's CPU-bound ``resolve`` and ``decide`` run in a worker thread.

On ctem.one (build e45ec92) the loop watchdog caught ``gate.resolve`` holding the web event
loop 2.5 s at a time while the signal inbox pass recorded signals; every concurrent read
(cases list, case detail, posture) stalled with it. The store now calls both off the loop.
"""

from __future__ import annotations

import threading
from typing import Any

import pytest

from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.organization.profile import parse_profile


def _facts() -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref="CVE-2026-0001",
        subject_label="CVE-2026-0001",
        source_provider="opencti",
        evidence={},
    )


async def test_resolve_off_loop_runs_in_a_worker_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    loop_thread = threading.get_ident()
    seen: list[int] = []
    real = gate.resolve

    def _resolve(*args: Any, **kwargs: Any) -> Any:
        seen.append(threading.get_ident())
        return real(*args, **kwargs)

    monkeypatch.setattr(gate, "resolve", _resolve)
    profile = parse_profile({})
    resolution = await store.resolve_off_loop(profile, _facts(), None)
    assert seen and seen[0] != loop_thread
    assert resolution == real(profile, _facts(), None)


async def test_needs_fixes_awaits_the_off_loop_resolve(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    async def _off_loop(_profile: Any, _facts: Any, _index: Any) -> Any:
        calls.append("off-loop")
        return gate.Resolution()

    def _on_loop(*_a: Any, **_kw: Any) -> Any:  # pragma: no cover - the test fails if reached
        raise AssertionError("gate.resolve ran on the event loop")

    monkeypatch.setattr(store, "resolve_off_loop", _off_loop)
    monkeypatch.setattr(gate, "resolve", _on_loop)
    assert await store._needs_fixes(None, _facts(), None) == []
    assert calls == ["off-loop"]
