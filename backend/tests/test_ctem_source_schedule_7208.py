# SPDX-License-Identifier: Apache-2.0

"""#7208: one schedule for every detached CTEM read, each with the slot, cadence and retry it always had."""

from __future__ import annotations

import asyncio
import importlib
import inspect
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.core import database
from app.core import redis as core_redis
from app.core.config import settings
from app.services import exposure_findings, organizations
from app.services.ctem.scheduling import background_passes as ctem_background_passes
from app.services.ctem.signals import deliveries, source_paths
from app.services.ctem.signals import signal_listeners as ctem_signal_listeners
from app.services.ctem.signals import signal_sources as sources
from app.services.ctem.sources import code_findings_sync as ctem_code_findings_sync
from app.services.ctem.sources import crypto_schedule, reads, schedule
from app.services.ctem.sources import scanner_findings_sync as ctem_scanner_findings
from app.services.ctem.surface import crypto_sync as ctem_crypto_sync

ORG = uuid.UUID("00000000-0000-0000-0000-0000000007c8")
HOUR = 3600


class _Redis:
    def __init__(self) -> None:
        self.slots: dict[str, int] = {}

    async def set(self, key: str, _value: str, *, nx: bool = False, ex: int = 0) -> bool | None:
        if nx and key in self.slots:
            return None
        self.slots[key] = ex
        return True


@pytest.fixture
def slots(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """A platform with a primary organization, every source on; the slots held in Redis, with their seconds."""
    redis = _Redis()

    async def _client() -> _Redis:
        return redis

    @asynccontextmanager
    async def _session() -> Any:
        yield object()

    async def _primary(_db: Any) -> Any:
        return SimpleNamespace(id=ORG)

    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)
    monkeypatch.setattr(core_redis, "redis_client", _client)
    monkeypatch.setattr(database, "async_session", _session)
    monkeypatch.setattr(organizations, "get_primary", _primary)
    monkeypatch.setattr(sources, "cached_exclusions", lambda: (ORG, {}))
    return redis.slots


def _read(answer: dict[str, int] | Exception, seen: list[tuple[str, ...]], **options: Any) -> schedule.ScheduledRead:
    async def _run(_db: Any, organization_id: uuid.UUID, paths: tuple[str, ...]) -> dict[str, int]:
        assert organization_id == ORG
        seen.append(paths)
        if isinstance(answer, Exception):
            raise answer
        return answer

    return schedule.ScheduledRead("Acme", "acme", ("a", "b"), "ctem:acme", "ctem-acme", 6 * HOUR, _run, **options)


async def _finish() -> None:
    await asyncio.gather(*list(schedule.RUNNING))


def test_every_read_keeps_its_slot_its_cadence_and_its_retry() -> None:
    declared = [
        *(reads.declared(provider) for provider in sources.SCHEDULED_READERS),
        *(ctem_scanner_findings.schedule_of(p) for p in ctem_scanner_findings.READERS),
        *(crypto_schedule.schedule_of(p) for p in sources.CRYPTO_READERS),
    ]
    scanners = ("tenable", "qualys", "rapid7", "crowdstrike", "sentinelone", "defender")
    assert {r.slot: (r.cadence, r.backoff, r.lease, r.on_demand) for r in declared} == {
        "ctem:snyk-issues-sync": (6 * HOUR, None, None, False),
        "ctem:okta-risk-sync": (HOUR, None, None, False),
        "ctem:prisma-cloud-alerts-sync": (6 * HOUR, None, None, False),
        "ctem:identity-risk-sync:entra": (24 * HOUR, HOUR, None, False),
        "ctem:supplier-ratings-sync:securityscorecard": (24 * HOUR, HOUR, None, False),
        **{f"ctem:scanner-sync:{p}": (24 * HOUR, HOUR, 2 * HOUR, True) for p in scanners},
        **{
            f"ctem:crypto-sync:{p}": (24 * HOUR, HOUR, None, False)
            for p in ("wiz", "crowdstrike", "cloudflare", "openaev")
        },
        **{f"ctem:{p}-findings-sync": (6 * HOUR, None, None, False) for p in ("horizon3", "picus", "attackiq")},
    }
    assert len({r.task for r in declared}) == len(declared), "two reads under one name: one would never start"


async def test_every_declared_read_is_started_by_one_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    """A provider that declares a read no pass starts would never be read, and nothing would say so."""
    started: list[str] = []

    async def _start(read: schedule.ScheduledRead) -> bool:
        started.append(read.provider)
        return True

    async def _none(*_args: Any) -> list[str]:
        return []

    async def _open() -> bool:
        return False

    monkeypatch.setattr(schedule, "start", _start)
    monkeypatch.setattr(ctem_background_passes, "_paused", _open)
    for module in (ctem_scanner_findings, ctem_code_findings_sync, ctem_crypto_sync):
        monkeypatch.setattr(module, "scheduled_pass", _none)
    passes = dict(ctem_background_passes.PASSES)
    for name in ("scanner sync", "okta risk events", "snyk issues", "prisma cloud alerts", "validation platforms"):
        await passes[name](0.0)
    assert sorted(started) == sorted(sources.SCHEDULED_READERS)


async def test_the_pass_read_and_the_asset_write_read_run_the_module_declared(monkeypatch: pytest.MonkeyPatch) -> None:
    """Wiz reads inside its pass, to the deadline; runZero runs after an asset write. Both through the registry."""
    assert set(sources.PASS_READERS) == {"github", "wiz"} and set(sources.ASSET_WRITE_READERS) == {"runzero"}
    calls: list[tuple[Any, ...]] = []
    db = object()

    async def _pass(session: Any, *, deadline: float | None = None) -> dict[str, Any]:
        calls.append(("wiz", session, deadline))
        return {"read": 1}

    async def _evaluate(session: Any, organization_id: uuid.UUID) -> dict[str, int]:
        calls.append(("runzero", session, organization_id))
        return {}

    monkeypatch.setattr(importlib.import_module(sources.PASS_READERS["wiz"]), "scheduled_pass", _pass)
    monkeypatch.setattr(importlib.import_module(sources.ASSET_WRITE_READERS["runzero"]), "evaluate", _evaluate)
    assert await reads.read_in_pass("wiz", db, 12.0) == {"read": 1}  # type: ignore[arg-type]
    await reads.after_asset_writes(db, ORG)  # type: ignore[arg-type]
    assert calls == [("wiz", db, 12.0), ("runzero", db, ORG)]


def test_every_module_declared_for_deliveries_serves_them() -> None:
    """A delivery reaches its provider's module through the registry; a provider that declares none acts on nothing."""
    assert set(source_paths.DELIVERY_READERS) == {"aikido", "github", "openaev", "opencti", "wiz"}
    assert set(source_paths.DELIVERY_READERS) == {row.provider for row in ctem_signal_listeners.LISTENERS}
    for provider in source_paths.DELIVERY_READERS:
        declared = deliveries.of(provider)
        assert declared.signal is not None, provider
        assert (declared.act is None) is (not declared.acts_on and declared.acts_when is None), provider
        assert (declared.reopened_id is None) is (not declared.reopens_on), provider
        assert not set(declared.acts_on) & set(declared.reopens_on), provider
        assert (declared.complete is None) is (not declared.completes), provider
        assert all(ctem_signal_listeners.records_event(provider, key) for key in declared.acts_on), provider
        assert all(ctem_signal_listeners.records_event(provider, key) for key in declared.reopens_on), provider
    assert deliveries.of("snyk") == deliveries.SourceDeliveries()


def test_a_source_that_words_its_events_acts_and_queues_by_their_form() -> None:
    """Wiz names a delivery after its rule's trigger: a closing one is known by its ending, any one is queued."""
    wiz = deliveries.of("wiz")
    assert wiz.acts("wiz_issue_resolved") and not wiz.acts("wiz_issue_created")
    assert ctem_signal_listeners.records_event("wiz", "wiz_issue_escalated")
    assert not ctem_signal_listeners.records_event("wiz", "issue_created")
    assert not deliveries.SourceDeliveries(acts_on=("closed",)).acts("closed")  # nothing to run


def test_only_a_source_xtm_one_writes_to_names_the_delivered_object() -> None:
    named = {p for p in source_paths.DELIVERY_READERS if deliveries.of(p).delivered_object is not None}
    assert named == {"opencti", "openaev"}


def test_every_module_declared_for_cryptography_reads_it() -> None:
    """The reads start in this order: a source that declares one is placed by its ``order``, never by an import."""
    assert list(sources.CRYPTO_READERS) == ["wiz", "crowdstrike", "cloudflare", "openaev"]
    for provider, module in sources.CRYPTO_READERS.items():
        assert inspect.iscoroutinefunction(importlib.import_module(module).read_crypto), provider


def test_every_scanner_declared_is_read_and_recorded_under_its_own_name() -> None:
    """The sync reaches a scanner through the registry: the module it names answers how it is read."""
    assert set(sources.SCANNER_READERS) == {"tenable", "qualys", "rapid7", "crowdstrike", "sentinelone", "defender"}
    exchanged = {p for p in sources.SCANNER_READERS if ctem_scanner_findings.reading_of(p).exchange is not None}
    assert exchanged == {"defender"}, "every other credential is read with as stored"
    for provider in sources.SCANNER_READERS:
        assert ctem_scanner_findings.spec_of(provider).provider == provider


async def test_a_control_is_read_with_the_bearer_of_each_connected_integration(monkeypatch: pytest.MonkeyPatch) -> None:
    """The case side reaches the source through the registry: its exchange, then its read; an intake off is skipped."""
    from app.services import integration_tools
    from app.services.ctem.cases import source_control_reads
    from app.services.ctem.sources import control_source_members as members

    assert set(sources.CONTROL_READERS) == {"defender"}
    module = importlib.import_module(sources.CONTROL_READERS["defender"])
    first, off = str(uuid.UUID(int=1)), str(uuid.UUID(int=2))
    asked: list[tuple[str, ...]] = []

    async def _exchange(token: str, integration_id: str) -> tuple[str | None, str]:
        asked.append((token, integration_id))
        return "bearer", ""

    async def _devices(bearer: str, kind: str, value: str) -> source_control_reads.SourceRead:
        asked.append((bearer, kind, value))
        return source_control_reads.SourceRead(devices=["mac-1"])

    monkeypatch.setattr(module, "CONTROL", source_control_reads.ControlReading(read=_devices, exchange=_exchange))
    monkeypatch.setattr(sources, "platform_connected_ids", AsyncMock(return_value={"defender": {first, off}}))
    monkeypatch.setattr(exposure_findings, "intake_states", AsyncMock(return_value={off: False}))
    monkeypatch.setattr(integration_tools, "_get_token", AsyncMock(return_value=" stored "))
    monkeypatch.setattr(source_control_reads, "_CACHE", {})
    db = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(user_id=None)))
    assert await members.failing_devices(db, "restore_control:control/scid-5091") == ["mac-1"]  # type: ignore[arg-type]
    assert asked == [("stored", first), ("bearer", "scid", "scid-5091")]


async def test_a_read_starts_once_per_slot_with_the_paths_that_are_on(
    slots: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[str, ...]] = []
    monkeypatch.setattr(sources, "cached_exclusions", lambda: (ORG, {"a": {("acme", "sync")}}))
    read = _read({"failed": 0}, seen)
    assert await schedule.start(read) is True
    assert await schedule.start(read) is False  # still running
    await _finish()
    assert await schedule.start(read) is False  # the slot is held for the cadence
    assert seen == [("b",)] and slots == {"ctem:acme": 6 * HOUR}


async def test_a_source_that_is_off_takes_no_slot_unless_a_destination_asks(
    slots: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[str, ...]] = []
    off = {"a": {("acme", "sync")}, "b": {("acme", "sync")}}
    monkeypatch.setattr(sources, "cached_exclusions", lambda: (ORG, off))
    monkeypatch.setattr(exposure_findings, "source_in_demand", lambda key, *, routed: key == "acme:sync" and not routed)
    assert await schedule.start(_read({}, seen)) is False and slots == {}
    assert await schedule.start(_read({}, seen, on_demand=True)) is True
    await _finish()
    assert seen == [()]


@pytest.mark.parametrize("answer", [{"failed": 1}, RuntimeError("the vendor is down")])
async def test_a_failed_read_is_retried_after_its_backoff_or_at_the_next_cadence(
    slots: dict[str, int], answer: dict[str, int] | Exception
) -> None:
    assert await schedule.start(_read(answer, [], backoff=HOUR)) is True
    await _finish()
    assert slots == {"ctem:acme": HOUR}
    slots.clear()
    assert await schedule.start(_read(answer, [])) is True
    await _finish()
    assert slots == {"ctem:acme": 6 * HOUR}


async def test_a_leased_slot_is_kept_for_the_cadence_only_once_the_run_ended(slots: dict[str, int]) -> None:
    read = _read({"failed": 0}, [], lease=2 * HOUR, backoff=HOUR)
    assert await schedule.start(read) is True
    assert slots == {"ctem:acme": 2 * HOUR}
    await _finish()
    assert slots == {"ctem:acme": 6 * HOUR}


async def test_nothing_is_read_without_redis_nor_on_copilot(
    slots: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _down() -> Any:
        raise ConnectionError("no Redis")

    seen: list[tuple[str, ...]] = []
    with monkeypatch.context() as patch:
        patch.setattr(core_redis, "redis_client", _down)
        assert await schedule.start(_read({}, seen)) is False
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: True), raising=False)
    assert await schedule.start(_read({}, seen)) is False
    assert seen == [] and slots == {}
