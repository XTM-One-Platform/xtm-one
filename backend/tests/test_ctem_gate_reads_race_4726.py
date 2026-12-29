# SPDX-License-Identifier: Apache-2.0

"""Two passes waiting on the same gate-reads build both resume without error (#4726).

At worker start there is no kept copy, so the signal inbox drain and a decide pass
(``lookup_retry``, ``new_signal_recheck``) both waited on the module-global build task. The first
caller to resume cleared the global; the second then read ``.done()`` on ``None`` and the pass was
recorded failed with ``AttributeError: 'NoneType' object has no attribute 'done'``. No DB: the
organization read and the build are doubles.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any

import pytest

from app.services.ctem.scoping import gate_reads
from app.services.ctem.signals import signal_inbox as inbox


def _doubles(monkeypatch: pytest.MonkeyPatch, release: asyncio.Event, builds: list[Any]) -> Any:
    org = uuid.uuid4()

    async def primary() -> Any:
        return org

    async def prepare(organization_id: Any) -> None:
        builds.append(organization_id)
        await release.wait()
        inbox._SHARED_GATE_READS[("profile", organization_id)] = (time.monotonic(), "profile")

    monkeypatch.setattr(inbox, "_SHARED_GATE_READS", {})
    monkeypatch.setattr(gate_reads, "_prepare_task", None)
    monkeypatch.setattr(inbox, "_primary_organization_id", primary)
    monkeypatch.setattr(gate_reads, "_prepare", prepare)
    return org


async def test_two_passes_waiting_on_one_build_both_answer_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    release = asyncio.Event()
    builds: list[Any] = []
    org = _doubles(monkeypatch, release, builds)
    deadline = time.monotonic() + 5.0
    drain_pass = asyncio.ensure_future(gate_reads.cached_reads_ready(deadline))
    decide_pass = asyncio.ensure_future(gate_reads.gate_reads_ready(deadline))
    await asyncio.sleep(0.01)
    # Both passes wait on the one build, neither has resumed yet.
    assert not drain_pass.done() and not decide_pass.done()
    release.set()
    results = await asyncio.gather(drain_pass, decide_pass)
    assert list(results) == [True, True]
    assert builds == [org]
    assert gate_reads._prepare_task is None


async def test_a_waiter_never_clears_a_newer_build(monkeypatch: pytest.MonkeyPatch) -> None:
    release = asyncio.Event()
    builds: list[Any] = []
    _doubles(monkeypatch, release, builds)
    deadline = time.monotonic() + 5.0
    waiter = asyncio.ensure_future(gate_reads.cached_reads_ready(deadline))
    await asyncio.sleep(0.01)
    first = gate_reads._prepare_task
    assert first is not None
    # Another caller took the result and a newer build started before this waiter resumes.
    newer: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    monkeypatch.setattr(gate_reads, "_prepare_task", newer)
    release.set()
    await first
    assert await waiter is True
    assert gate_reads._prepare_task is newer
    newer.set_result(None)
