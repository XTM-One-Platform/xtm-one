# SPDX-License-Identifier: Apache-2.0

"""An Aikido webhook storm never holds the web pods (#6119).

* a verified delivery a CTEM listener records (Aikido, GitHub, Wiz) is queued to the signal inbox and answered,
  never recorded on the request; OpenCTI and OpenAEV keep their inline recorders; anything else only stamps;
* a delivery's finding write (``close_gone`` false) never reads the inventory to link its asset;
* the garbage collection policy freezes nothing under memory pressure and never backs off a memory thaw.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1 import webhooks
from app.core import gc_policy
from app.core.gc_policy import GcPolicy
from app.services import exposure_findings as ef
from app.services.ctem.cases import source_events
from app.services.ctem.signals import signal_inbox as inbox
from app.services.ctem.signals import signal_listeners as listeners

pytestmark = pytest.mark.asyncio


def _wire(monkeypatch: pytest.MonkeyPatch, *, accept_fails: bool = False) -> dict[str, list[Any]]:
    calls: dict[str, list[Any]] = {"accept": [], "inline": []}

    async def accept(provider: str, integration_id: str, event_key: str, payload: Any, *, verified: bool) -> None:
        if accept_fails:
            raise RuntimeError("inbox down")
        calls["accept"].append((provider, integration_id, event_key, verified))

    async def note_event(
        provider: str, event_key: str, payload: Any, *, verified: bool, integration_id: str | None = None, **_kw: Any
    ) -> bool:
        calls["inline"].append((provider, event_key, verified, integration_id))
        return False

    monkeypatch.setattr(inbox, "accept", accept)
    monkeypatch.setattr(source_events, "note_event", note_event)
    from app.core.config import settings

    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _self: False), raising=False)
    return calls


async def test_a_verified_aikido_issue_delivery_is_queued_never_recorded_on_the_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _wire(monkeypatch)
    await webhooks._note_ctem_delivery("aikido", "issue_open_created", {}, verified=True, integration_id="i-1")
    assert calls == {"accept": [("aikido", "i-1", "issue_open_created", True)], "inline": []}


async def test_closing_and_wiz_and_dependabot_deliveries_are_queued(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _wire(monkeypatch)
    for provider, key in (
        ("aikido", "issue_closed"),
        ("github", "dependabot_alert.created"),
        ("github", "dependabot_alert.fixed"),
        ("wiz", "wiz_issue_created"),
    ):
        await webhooks._note_ctem_delivery(provider, key, {}, verified=True, integration_id="i")
    assert [c[2] for c in calls["accept"]] == [
        "issue_closed",
        "dependabot_alert.created",
        "dependabot_alert.fixed",
        "wiz_issue_created",
    ]
    assert calls["inline"] == []


async def test_opencti_openaev_and_unlistened_events_stay_inline(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _wire(monkeypatch)
    await webhooks._note_ctem_delivery("opencti", "create", {}, verified=True, integration_id="i")
    await webhooks._note_ctem_delivery("openaev", "expectation", {}, verified=True, integration_id="i")
    # A GitHub push names no listener: only the integration's delivery stamp, inline as before.
    await webhooks._note_ctem_delivery("github", "push", {}, verified=True, integration_id="i")
    assert calls["accept"] == []
    assert [c[0] for c in calls["inline"]] == ["opencti", "openaev", "github"]


async def test_an_unverified_delivery_queues_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _wire(monkeypatch)
    await webhooks._note_ctem_delivery("aikido", "issue_open_created", {}, verified=False, integration_id="i")
    assert calls == {"accept": [], "inline": []}


async def test_a_failed_queue_write_falls_back_to_the_inline_recording(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _wire(monkeypatch, accept_fails=True)
    await webhooks._note_ctem_delivery("aikido", "issue_open_created", {}, verified=True, integration_id="i")
    assert calls["inline"] == [("aikido", "issue_open_created", True, "i")]


async def test_records_event_names_the_listened_keys_only() -> None:
    assert listeners.records_event("aikido", "issue_open_created")
    assert listeners.records_event("aikido", "issue_sla_breached")
    assert listeners.records_event("aikido", "issue_closed")
    assert not listeners.records_event("aikido", "something_else")
    assert listeners.records_event("github", "code_scanning_alert.fixed")
    assert not listeners.records_event("github", "pull_request.opened")
    assert not listeners.records_event("slack", "message")


async def test_the_three_routes_hand_deliveries_to_the_queueing_helper() -> None:
    import inspect

    for route in (
        webhooks.receive_integration_webhook,
        webhooks.receive_assignment_webhook,
        webhooks.receive_provider_webhook,
    ):
        source = inspect.getsource(route)
        assert "_note_ctem_delivery(" in source
        assert "source_events.note_event(" not in source


# ── the finding write of one delivery ───────────────────────────────────────


class _Db:
    def __init__(self) -> None:
        self.statements: list[Any] = []

    @asynccontextmanager
    async def begin_nested(self) -> AsyncIterator[None]:
        yield

    async def execute(self, stmt: Any) -> Any:
        self.statements.append(stmt)
        return SimpleNamespace(rowcount=1, all=list)


async def test_a_delivery_write_never_reads_the_inventory(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import exposure_finding_assets

    linked: list[Any] = []

    async def link_read(*args: Any, **kwargs: Any) -> int:
        linked.append(kwargs.get("assets"))
        return 0

    monkeypatch.setattr(exposure_finding_assets, "link_read", link_read)
    row = ef.FindingRow(asset_key="repo", finding_key="CVE-2026-0001", kind="vulnerability", external_id="a:1")
    db = _Db()
    done = await ef.record(
        cast(AsyncSession, db),
        organization_id=uuid.uuid4(),
        provider="aikido",
        source_kind="listener",
        integration_id="i",
        rows={"repo": [row]},
        close_gone=False,
    )
    assert done.written == 1 and linked == []
    # A whole read still links its assets at record time (#5204).
    await ef.record(
        cast(AsyncSession, _Db()),
        organization_id=uuid.uuid4(),
        provider="aikido",
        source_kind="sync",
        integration_id="i",
        rows={"repo": [row]},
    )
    assert linked == [["repo"]]


# ── the garbage collection policy under memory pressure ────────────────────


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class _Collector:
    def __init__(self, cpu: _Clock) -> None:
        self.callbacks: list[Any] = []
        self.calls: list[str] = []
        self.cpu = cpu
        self.enabled = True

    def isenabled(self) -> bool:
        return self.enabled

    def disable(self) -> None:
        self.enabled = False

    def enable(self) -> None:
        self.enabled = True

    def get_threshold(self) -> tuple[int, ...]:
        return (2000, 10, 10)

    def set_threshold(self, *_values: int) -> None:
        return None

    def freeze(self) -> None:
        self.calls.append("freeze")

    def unfreeze(self) -> None:
        self.calls.append("unfreeze")

    def collect(self) -> int:
        self.calls.append("collect")
        for callback in list(self.callbacks):
            callback("start", {"generation": 2})
        for callback in list(self.callbacks):
            callback("stop", {"generation": 2})
        return 0


def _gc(used: dict[str, int]) -> tuple[GcPolicy, _Collector, _Clock, _Clock]:
    wall, cpu = _Clock(), _Clock()
    collector = _Collector(cpu)
    policy = GcPolicy(
        "test",
        collector=collector,
        clock=wall,
        cpu_clock=cpu,
        thaw_interval_seconds=1800,
        memory=lambda: (used["bytes"], 1000),
    )
    policy.install()
    return policy, collector, wall, cpu


def _slow(policy: GcPolicy, cpu: _Clock) -> None:
    policy.on_collection("start", {"generation": 2})
    cpu.now += 1.0
    policy.on_collection("stop", {"generation": 2})


async def test_a_slow_collection_under_memory_pressure_freezes_nothing() -> None:
    used = {"bytes": 100}
    policy, collector, wall, cpu = _gc(used)
    policy.maintain()
    _slow(policy, cpu)
    assert collector.calls == ["freeze"] and policy.freezes == 1
    used["bytes"] = 900
    wall.now += gc_policy.MEMORY_READ_EVERY_SECONDS
    policy.maintain()  # reads the pressure; the thaw it starts freezes the heap once, after collecting it
    collector.calls.clear()
    _slow(policy, cpu)
    assert collector.calls == [] and policy.pressure_skips == 1


async def test_a_skipped_freeze_keeps_the_next_memory_thaw_reachable() -> None:
    """Review of #6121: after a memory thaw froze the heap again, slow collections skipped under pressure leave
    ``freezes`` unchanged; they must still make the next whole-heap collection due, or pressure never clears."""
    used = {"bytes": 100}
    policy, _collector, wall, cpu = _gc(used)
    _slow(policy, cpu)
    used["bytes"] = 900
    wall.now = gc_policy.MEMORY_THAW_SPACING_SECONDS
    policy.maintain()  # memory thaw: the heap is collected whole and frozen again
    assert policy.thaws == 1
    wall.now += gc_policy.MEMORY_THAW_SPACING_SECONDS
    assert policy.thaw_reason() is None, "nothing frozen and nothing skipped since the thaw"
    _slow(policy, cpu)
    assert policy.pressure_skips == 1 and policy.freezes == 1
    assert policy.thaw_reason() == "memory"
    policy.maintain()
    assert policy.thaws == 2
    assert policy.thaw_reason() is None


async def test_a_memory_thaw_is_never_backed_off() -> None:
    used = {"bytes": 100}
    policy, _collector, wall, cpu = _gc(used)
    policy.thaw_backoff = gc_policy.MAX_THAW_BACKOFF
    _slow(policy, cpu)
    used["bytes"] = 900
    wall.now = gc_policy.MEMORY_THAW_SPACING_SECONDS
    assert policy.thaw_reason() == "memory"
