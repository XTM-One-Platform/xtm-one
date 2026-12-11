"""The XTM Hub origins the SPA document may connect to (``services/xtm_hub_connect_origins.py``).

No database: the registered Hub is read through a fake session, the way
``test_registered_platform_origins`` style tests stand in for it. The header the
catch-all builds from them is pinned in ``test_spa_catchall_api_404.py``.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import pytest

from app.core.config import settings
from app.services import xtm_hub_connect_origins as service

_DEFAULT = "https://hub.default.example.com"
_REGISTERED = "https://registered-hub.example.com"


@pytest.fixture(autouse=True)
def fresh_service(monkeypatch):
    """Flag on, XTM One mode, an empty fresh snapshot: state is module-level, so every test starts clean."""
    monkeypatch.setattr(settings, "enabled_features", "FILIGRAN_EXPERIENCE")
    monkeypatch.setattr(settings, "platform_mode", "xtm_one")
    monkeypatch.setattr(settings, "xtm_hub_default_url", _DEFAULT)
    monkeypatch.setattr(service, "_registered_origin", None)
    monkeypatch.setattr(service, "_refreshed_at", 10**12)
    monkeypatch.setattr(service, "_refresh_task", None)
    monkeypatch.setattr(service, "_started_generation", 0)
    monkeypatch.setattr(service, "_applied_generation", 0)


def _stored_hub(monkeypatch, hub_url):
    """A session that reads *hub_url* (an exception instance is raised instead)."""

    class Result:
        def scalar_one_or_none(self):
            return hub_url

    class Db:
        async def execute(self, _query):
            if isinstance(hub_url, Exception):
                raise hub_url
            return Result()

    @asynccontextmanager
    async def session():
        yield Db()

    monkeypatch.setattr("app.core.database.async_session", session)


def test_the_default_hub_is_always_named(monkeypatch):
    assert service.xtm_hub_connect_origins() == (_DEFAULT,)


def test_the_origin_is_the_bare_scheme_host_and_port_of_the_default_hub(monkeypatch):
    monkeypatch.setattr(settings, "xtm_hub_default_url", "https://hub.default.example.com:8443/some/path/")
    assert service.xtm_hub_connect_origins() == ("https://hub.default.example.com:8443",)


@pytest.mark.parametrize("default", ["not a url", "ftp://hub.example.com", "https://[::1]:3000", ""])
def test_a_default_hub_that_is_not_a_web_origin_names_nothing(monkeypatch, default):
    monkeypatch.setattr(settings, "xtm_hub_default_url", default)
    assert service.xtm_hub_connect_origins() == ()


@pytest.mark.parametrize("platform_mode", ["copilot", "dev"])
def test_copilot_like_modes_name_no_origin_and_read_nothing(monkeypatch, platform_mode):
    monkeypatch.setattr(settings, "platform_mode", platform_mode)
    monkeypatch.setattr(service, "_refreshed_at", None)
    monkeypatch.setattr(service, "_registered_origin", _REGISTERED)

    assert service.xtm_hub_connect_origins() == ()
    assert service._refresh_task is None


@pytest.mark.parametrize("enabled", ["", "FLOW_BUILDER"])
def test_the_flag_off_names_no_origin_and_schedules_no_read(monkeypatch, enabled):
    monkeypatch.setattr(settings, "enabled_features", enabled)
    monkeypatch.setattr(service, "_refreshed_at", None)
    monkeypatch.setattr(service, "_registered_origin", _REGISTERED)

    assert service.xtm_hub_connect_origins() == ()
    assert service._refresh_task is None


@pytest.mark.asyncio
async def test_the_flag_off_refresh_reads_nothing(monkeypatch):
    monkeypatch.setattr(settings, "enabled_features", "")

    def boom():
        raise AssertionError("no session while the flag is off")

    monkeypatch.setattr("app.core.database.async_session", boom)
    assert await service.refresh_xtm_hub_connect_origins() == ()


def test_the_wildcard_flag_enables_it(monkeypatch):
    monkeypatch.setattr(settings, "enabled_features", "*")
    assert service.xtm_hub_connect_origins() == (_DEFAULT,)


@pytest.mark.asyncio
async def test_the_registered_hub_is_named_after_the_default_one(monkeypatch):
    _stored_hub(monkeypatch, _REGISTERED + "/")

    assert await service.refresh_xtm_hub_connect_origins() == (_DEFAULT, _REGISTERED)
    assert service.xtm_hub_connect_origins() == (_DEFAULT, _REGISTERED)


@pytest.mark.asyncio
async def test_the_registered_hub_that_is_the_default_one_collapses_to_one_origin(monkeypatch):
    _stored_hub(monkeypatch, _DEFAULT)
    assert await service.refresh_xtm_hub_connect_origins() == (_DEFAULT,)


@pytest.mark.asyncio
async def test_at_most_two_origins_are_ever_named(monkeypatch):
    _stored_hub(monkeypatch, "https://a-hub.example.com")
    await service.refresh_xtm_hub_connect_origins()
    assert len(service.xtm_hub_connect_origins()) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", ["javascript:alert(1)", "https://[::1]:3000", "", "not a url", None])
async def test_a_stored_address_that_is_not_a_web_origin_adds_none(monkeypatch, stored):
    _stored_hub(monkeypatch, stored)
    assert await service.refresh_xtm_hub_connect_origins() == (_DEFAULT,)


@pytest.mark.asyncio
async def test_a_forgotten_registration_leaves_the_header(monkeypatch):
    _stored_hub(monkeypatch, _REGISTERED)
    await service.refresh_xtm_hub_connect_origins()
    assert _REGISTERED in service.xtm_hub_connect_origins()

    _stored_hub(monkeypatch, None)
    await service.refresh_xtm_hub_connect_origins()
    assert service.xtm_hub_connect_origins() == (_DEFAULT,)


@pytest.mark.asyncio
async def test_a_stale_snapshot_is_returned_at_once_and_one_refresh_is_scheduled(monkeypatch):
    monkeypatch.setattr(service, "_refreshed_at", None)
    monkeypatch.setattr(service, "_registered_origin", _REGISTERED)
    started = []
    release = asyncio.Event()

    async def refresh():
        started.append(1)
        await release.wait()
        return ()

    monkeypatch.setattr(service, "refresh_xtm_hub_connect_origins", refresh)

    for _ in range(5):
        assert service.xtm_hub_connect_origins() == (_DEFAULT, _REGISTERED)
    await asyncio.sleep(0)

    assert started == [1]
    release.set()
    await service._refresh_task


@pytest.mark.asyncio
async def test_a_snapshot_older_than_the_interval_is_refreshed_and_a_fresh_one_is_not(monkeypatch):
    calls = []

    async def refresh():
        calls.append(1)
        return ()

    monkeypatch.setattr(service, "refresh_xtm_hub_connect_origins", refresh)
    now = service.time.monotonic()

    monkeypatch.setattr(service, "_refreshed_at", now - service.REFRESH_SECONDS + 60)
    service.xtm_hub_connect_origins()
    await asyncio.sleep(0)
    assert calls == []

    monkeypatch.setattr(service, "_refreshed_at", now - service.REFRESH_SECONDS - 1)
    service.xtm_hub_connect_origins()
    await asyncio.sleep(0)
    assert calls == [1]


def test_a_stale_snapshot_with_no_running_loop_still_answers(monkeypatch):
    monkeypatch.setattr(service, "_refreshed_at", None)
    assert service.xtm_hub_connect_origins() == (_DEFAULT,)
    assert service._refresh_task is None


@pytest.mark.asyncio
async def test_a_failing_read_keeps_the_last_snapshot_and_never_raises(monkeypatch):
    _stored_hub(monkeypatch, _REGISTERED)
    await service.refresh_xtm_hub_connect_origins()

    _stored_hub(monkeypatch, RuntimeError("database down"))
    assert await service.refresh_xtm_hub_connect_origins() == (_DEFAULT, _REGISTERED)
    # The failure is stamped like a read: an unreachable database is retried once per interval.
    assert service._refreshed_at is not None and service._refreshed_at < 10**12


@pytest.mark.asyncio
async def test_a_read_that_times_out_keeps_the_last_snapshot(monkeypatch):
    _stored_hub(monkeypatch, _REGISTERED)
    await service.refresh_xtm_hub_connect_origins()
    monkeypatch.setattr(service, "REFRESH_TIMEOUT_SECONDS", 0.01)

    class Slow:
        async def execute(self, _query):
            await asyncio.sleep(1)

    @asynccontextmanager
    async def session():
        yield Slow()

    monkeypatch.setattr("app.core.database.async_session", session)

    assert await service.refresh_xtm_hub_connect_origins() == (_DEFAULT, _REGISTERED)


@pytest.mark.asyncio
async def test_an_older_refresh_never_overwrites_a_newer_one(monkeypatch):
    """The first read starts before a registration and lands after the second one, which saw it: it is dropped."""
    first_may_land = asyncio.Event()
    reads = iter(["https://old-hub.example.com", _REGISTERED])

    class Result:
        def __init__(self, value):
            self.value = value

        def scalar_one_or_none(self):
            return self.value

    class Db:
        async def execute(self, _query):
            value = next(reads)
            if value == "https://old-hub.example.com":
                await first_may_land.wait()
            return Result(value)

    @asynccontextmanager
    async def session():
        yield Db()

    monkeypatch.setattr("app.core.database.async_session", session)

    first = asyncio.create_task(service.refresh_xtm_hub_connect_origins())
    await asyncio.sleep(0)
    second = await service.refresh_xtm_hub_connect_origins()
    first_may_land.set()
    await first

    assert second == (_DEFAULT, _REGISTERED)
    assert service.xtm_hub_connect_origins() == (_DEFAULT, _REGISTERED)
