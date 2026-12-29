# SPDX-License-Identifier: Apache-2.0

"""#3139 reopen: the purge resync shares the gate's per-organization reads across its sessions.

Each resynced entity records in a session of its own (``note_event``), so without the shared
cache every one rebuilt the software profile and the link index: CPU-bound work that the
concurrent gate could not overlap, and the resync stayed at about 13 entities a minute.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.aikido import signal_resync as aikido_resync
from app.integrations.providers.github import signal_resync as github_resync
from app.integrations.providers.openaev import signal_resync as openaev_resync
from app.integrations.providers.opencti import signal_resync as opencti_resync
from app.services.ctem.scheduling import signal_resync as resync
from app.services.ctem.scoping import read_cache
from app.services.ctem.scoping import scope_gate_store as store


def _session() -> Any:
    return SimpleNamespace(info={})


class _Loads:
    def __init__(self) -> None:
        self.count = 0

    async def __call__(self) -> str:
        self.count += 1
        return f"value-{self.count}"


@pytest.mark.asyncio
async def test_the_profile_is_built_once_for_every_session_of_the_block() -> None:
    load = _Loads()
    with store.shared_reads():
        first = await store._session_cached(_session(), ("profile", "org-1"), load)
        second = await store._session_cached(_session(), ("profile", "org-1"), load)
        links = await store._session_cached(_session(), ("links", "org-1"), load)
    assert (first, second, links) == ("value-1", "value-1", "value-2")
    assert load.count == 2


@pytest.mark.asyncio
async def test_outside_the_block_each_session_reads_its_own() -> None:
    load = _Loads()
    await store._session_cached(_session(), ("profile", "org-1"), load)
    await store._session_cached(_session(), ("profile", "org-1"), load)
    assert load.count == 2
    assert store._SHARED_READS.get() is None


@pytest.mark.asyncio
async def test_a_signal_s_own_reads_are_never_shared() -> None:
    """A CVE software read depends on the signal and may fail: it stays in its session."""
    load = _Loads()
    with store.shared_reads():
        await store._session_cached(_session(), ("cve_software", "reader", ("CVE-1",)), load)
        await store._session_cached(_session(), ("cve_software", "reader", ("CVE-1",)), load)
    assert load.count == 2


@pytest.mark.asyncio
async def test_a_stale_shared_read_is_read_again(monkeypatch: pytest.MonkeyPatch) -> None:
    load = _Loads()
    with store.shared_reads():
        await store._session_cached(_session(), ("profile", "org-1"), load)
        monkeypatch.setattr(read_cache, "READ_CACHE_SECONDS", -1.0)
        await store._session_cached(_session(), ("profile", "org-1"), load)
    assert load.count == 2


@pytest.mark.asyncio
async def test_a_failed_link_index_is_never_shared() -> None:
    """#3139 review: an unreadable index (empty, loaded false) stays in its session; a loaded one is shared."""
    from app.services.ctem.assets import primary_assets as ctem_primary_assets

    answers = [ctem_primary_assets.PrimaryAssetIndex(), ctem_primary_assets.PrimaryAssetIndex(loaded=True)]
    calls: list[int] = []

    async def load() -> Any:
        calls.append(1)
        return answers[min(len(calls), len(answers)) - 1]

    with store.shared_reads():
        failed = await store._session_cached(_session(), ("links", "org-1"), load)
        read = await store._session_cached(_session(), ("links", "org-1"), load)
        again = await store._session_cached(_session(), ("links", "org-1"), load)
    assert (failed.loaded, read.loaded, again.loaded) == (False, True, True)
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_a_failed_opencrq_read_is_never_shared() -> None:
    """#3139 review: an OpenCRQ read that did not answer (connected false) is read again by the next session."""
    from app.services.ctem.scoping import scope_gate as gate

    answers = [
        gate.ScenarioIndex(note="OpenCRQ not read: the read failed"),
        gate.ScenarioIndex(connected=True, note=""),
    ]
    calls: list[int] = []

    async def load() -> Any:
        calls.append(1)
        return answers[min(len(calls), len(answers)) - 1]

    with store.shared_reads():
        failed = await store._session_cached(_session(), ("scenarios", "reader"), load)
        read = await store._session_cached(_session(), ("scenarios", "reader"), load)
        again = await store._session_cached(_session(), ("scenarios", "reader"), load)
    assert (failed.connected, read.connected, again.connected) == (False, True, True)
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_the_resync_runs_its_routes_inside_the_shared_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[bool] = []

    async def _step(sessions: Any, *, windows: Any, **_kw: Any) -> dict[str, Any]:
        seen.append(store._SHARED_READS.get() is not None)
        return {"read": 0, "recorded": 0, "errors": []}

    async def _world(sessions: Any, *, windows: Any, on_route: Any = None, **_kw: Any) -> dict[str, Any]:
        seen.append(store._SHARED_READS.get() is not None)
        return {}

    async def _empty(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    async def _progress(_key: str, _recorded: int) -> None:
        return None

    monkeypatch.setattr(opencti_resync, "resync_world", _world)
    for name in ("resync_pir", "resync_third_party"):
        monkeypatch.setattr(opencti_resync, name, _step)
    for source in (aikido_resync, github_resync, openaev_resync):
        monkeypatch.setattr(source, "resync_signals", _step)
    monkeypatch.setattr(resync, "resync_passes", _empty)
    monkeypatch.setattr(resync, "by_trigger_path", _empty)

    await resync.resync(sessions=None, actor_id="admin-1", progress=_progress)  # type: ignore[arg-type]
    assert seen and all(seen)
    assert store._SHARED_READS.get() is None
