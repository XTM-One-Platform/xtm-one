# SPDX-License-Identifier: Apache-2.0

"""Added signal sources (#4686, S1c refinement): the catalog follows the compatibility table, a source
is added once, paused and resumed with its routes kept, and removed with the routes that name it.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.integration import Integration
from app.models.organization import Organization
from app.services.ctem.signals import signal_sources as sources
from app.services.ctem.signals import source_paths, stored_routes
from app.services.ctem.signals.route_maps import NO_INTEGRATION_PROVIDERS
from app.services.ctem.signals.stored_routes import Route, SourceRef
from app.services.ctem.sources import added_sources as added
from app.services.ctem.sources import signal_route_store as store
from tests.scratch_database import ALL_TABLES, scratch_database


def test_the_catalog_lists_every_provider_and_path_of_the_compatibility_table() -> None:
    rows = added.catalog()
    by_provider = {r["provider"]: r for r in rows}
    assert [r["provider"] for r in rows] == sorted(by_provider)
    for path, row in source_paths.PATH_SOURCES.items():
        for s in row:
            entry = by_provider[s.provider]
            assert path in entry["paths"]
            src = next(v for v in entry["sources"] if v["source_key"] == s.key)
            assert path in src["paths"]
            assert (path in src["suggested_paths"]) == s.default_on
    for provider in NO_INTEGRATION_PROVIDERS:
        assert by_provider[provider]["needs_integration"] is False


def test_a_source_state_reads_paused_first_then_its_integration() -> None:
    assert added.source_state(True, "error") == "paused"
    assert added.source_state(False, "error") == "error"
    assert added.source_state(False, "") == "reading"
    assert added.source_state(False, "connected") == "reading"
    assert added.source_state(False, "pending") == "not_connected"
    # B2 of UX round 1 on #4760: a source feeding no path never reads Reading signals.
    assert added.source_state(False, "connected", False) == "unrouted"
    assert added.source_state(True, "connected", False) == "paused"
    assert added.source_state(False, "error", False) == "error"
    assert set(added.SOURCE_STATES) == {
        "reading",
        "paused",
        "error",
        "not_connected",
        "pass_not_set_up",
        "no_organization",
        "unrouted",
    }
    # B2 of UX round 3 on #4760: a routed source fed only by a pass that does not run on it reads Pass not set up.
    assert added.source_state(False, "connected", True, False) == "pass_not_set_up"
    assert added.source_state(True, "connected", True, False) == "paused"
    assert added.source_state(False, "connected", False, False) == "unrouted"
    # UX round 1 on #7512: a source whose every path waits for an organization never reads Reading signals.
    assert added.source_state(False, "connected", nothing_to_watch=True) == "no_organization"
    assert added.source_state(True, "connected", nothing_to_watch=True) == "paused"
    assert added.source_state(False, "error", nothing_to_watch=True) == "error"
    assert added.source_state(False, "connected", read_failed=True, nothing_to_watch=True) == "error"


def test_the_state_filter_accepts_every_state_at_once() -> None:
    """Review of #4760: the Sources tab State filter offers every state; the endpoint takes them all in one request."""
    import inspect

    from annotated_types import MaxLen

    from app.api.v1.ctem_signals import list_ctem_added_sources

    query = inspect.signature(list_ctem_added_sources).parameters["state"].default
    assert [m.max_length for m in query.metadata if isinstance(m, MaxLen)] == [len(added.SOURCE_STATES)]


async def test_adding_answers_the_sources_this_call_added(monkeypatch: pytest.MonkeyPatch) -> None:
    """#6853: the dialog routes the answered sources only, so one already there is never routed again."""
    from unittest.mock import AsyncMock

    from app.api.v1 import ctem_signals as api

    new = SourceRef("aikido", str(uuid.uuid4()))
    monkeypatch.setattr(api, "_require_xtm_one", lambda: None)
    monkeypatch.setattr(api, "_organization_id", AsyncMock(return_value=uuid.uuid4()))
    monkeypatch.setattr(api, "_audit_sources", AsyncMock())
    monkeypatch.setattr(added, "add_sources", AsyncMock(return_value=[new]))
    body = api.AddedSourcesChange.model_validate(
        {"sources": [{"provider": "aikido", "integration_id": i} for i in (new.integration_id, str(uuid.uuid4()))]}
    )
    user = AsyncMock(id=uuid.uuid4())
    assert await api.add_ctem_added_sources(body, db=AsyncMock(), user=user) == {
        "added": 1,
        "sources": [{"provider": "aikido", "integration_id": new.integration_id}],
    }


def test_a_source_fed_by_a_pass_that_does_not_run_on_it_is_not_set_up() -> None:
    """B2 of UX round 3 on #4760: the Sources row, the source page and the path page read the pass's own state."""
    runs_on = {"shodan": {"S-1"}, "opencrq": set()}
    assert added.pass_set_up(["shodan:pass"], "shodan", "s-1", runs_on)
    assert not added.pass_set_up(["shodan:pass"], "shodan", "s-2", runs_on)
    assert not added.pass_set_up(["opencrq:pass"], "opencrq", "q-1", runs_on)
    # A source with a route that is not a pass, a provider with no pass, or maps not read is never demoted.
    assert added.pass_set_up(["shodan:pass", "shodan:listener"], "shodan", "s-2", runs_on)
    assert added.pass_set_up(["wiz:sync"], "wiz", "w-1", runs_on)
    assert added.pass_set_up(["shodan:pass"], "shodan", "s-2", None)
    assert added.pass_set_up([], "shodan", "s-2", runs_on)


def test_the_pass_runs_on_the_integrations_the_profile_declares_when_on() -> None:
    from types import SimpleNamespace

    surface = SimpleNamespace(enabled=True, integration="s-1", integrations=["c-1", "x-9"])
    health = SimpleNamespace(enabled=None, integration="")
    profile = SimpleNamespace(attack_surface=surface, evidence_health=health)
    platform = {"shodan": {"s-1", "s-2"}, "censys": {"c-1"}, "opencrq": {"q-1"}}
    runs = added.pass_runs_on(profile, platform, ["q-1"])
    assert runs["shodan"] == {"s-1"}
    assert runs["censys"] == {"c-1"}
    assert runs["gti"] == set()
    assert runs["opencrq"] == {"q-1"}
    # The attack surface pass switched off runs on nothing: every Shodan source reads Pass not set up.
    off = SimpleNamespace(
        attack_surface=SimpleNamespace(enabled=False, integration="s-1", integrations=[]), evidence_health=health
    )
    assert added.pass_runs_on(off, platform, ["q-1"])["shodan"] == set()


def test_a_route_the_path_settings_take_off_feeds_nothing() -> None:
    """B1 of UX round 2 on #4760: the source page and the Sources row read the recorders' maps."""
    routes = [("p1", "wiz:listener", None), ("p2", "wiz:listener", None), ("p3", "wiz:sync:issues", "i-1")]
    assert added.used_paths(routes, "I-1", {}, {}) == {"p1", "p2", "p3"}
    # The path map takes the key off p1; a named key is matched on its three parts.
    off: dict[str, set[tuple[str, ...]]] = {"p1": {("wiz", "listener")}, "p3": {("wiz", "sync", "issues")}}
    assert added.used_paths(routes, "i-1", off, {}) == {"p2"}
    # The integration map takes this integration off the key: every route of that key records nothing for it.
    assert added.used_paths(routes, "i-1", {}, {"wiz:listener": {"i-1"}}) == {"p3"}
    assert added.used_paths(routes, "i-2", {}, {"wiz:listener": {"i-1"}}) == {"p1", "p2", "p3"}
    # Excluded on every routed path: the state reads Feeds no path, never Reading signals.
    every: dict[str, set[tuple[str, ...]]] = {"p1": {("wiz", "listener")}, "p2": {("wiz", "listener")}}
    assert not added.used_paths(routes[:2], "i-1", every, {})
    assert added.source_state(False, "connected", bool(added.used_paths(routes[:2], "i-1", every, {}))) == "unrouted"


def test_a_source_has_nothing_to_watch_only_when_every_path_it_feeds_waits() -> None:
    waiting = {("opencti", "listener", "i-1"): {"third_party_event"}}
    third = ("third_party_event", "opencti:listener", None)
    assert added.nothing_to_watch([third], "I-1", waiting)
    assert not added.nothing_to_watch([third], "i-2", waiting)
    for path, key in (("new_vulnerability", "opencti:listener"), ("relevant_threat", "opencti:pir_playbook")):
        assert not added.nothing_to_watch([third, (path, key, "i-1")], "i-1", waiting)
    assert not added.nothing_to_watch([], "i-1", waiting)


@pytest.mark.integration
async def test_a_listener_waiting_on_its_only_path_never_reads_reading_signals() -> None:
    """UX round 1 on #7512: the source reads the word of its path rows, and its State filter finds it."""
    from app.models.ctem_signal_source import CtemSignalSource
    from app.services.ctem.signals import source_status

    key, path = "opencti:listener", "third_party_event"
    async with _database() as sessions, sessions() as session:
        org = Organization(id=uuid.uuid4(), name="Org", role="primary")
        octi = Integration(id=uuid.uuid4(), provider="opencti", name="OpenCTI", status="connected")
        session.add_all([org, octi])
        await session.flush()
        listener = CtemSignalSource(
            id=uuid.uuid4(),
            provider="opencti",
            kind="listener",
            integration_id=octi.id,
            enabled=True,
            state={"status": source_status.IDLE, "own_paths_used": [path]},
        )
        session.add(listener)
        await added.add_sources(session, org.id, [SourceRef("opencti", str(octi.id))])
        await store.add_routes(session, org.id, [Route(path, key)])
        await session.commit()

        async def states(*wanted: str) -> list[str]:
            return [r["state"] for r in (await added.list_sources(session, org.id, states=wanted))["sources"]]

        assert await states() == ["no_organization"] == await states("no_organization")
        assert await states("reading") == []
        # The first monitored organization makes the trigger: the source reads.
        held = {"status": "provisioned", "trigger_id": "t-1"}
        listener.state = {**listener.state, "paths": {path: held}}
        await session.commit()
        assert await states() == ["reading"]
        # A second path that does not depend on an organization: the source reads through it.
        listener.state = {"status": source_status.IDLE, "own_paths_used": [path]}
        await store.add_routes(session, org.id, [Route("new_vulnerability", key)])
        await session.commit()
        assert await states() == ["reading"]


def _row(name: str, **kw: object) -> dict[str, object]:
    base: dict[str, object] = {
        "name": name,
        "provider": "p",
        "integration_id": name,
        "kinds": [],
        "paths": [],
        "findings_30d": 0,
        "last_seen_at": None,
        "state": "reading",
        "created_at": None,
    }
    return {**base, **kw}


def test_the_list_sorts_every_column_both_ways_the_name_breaking_ties() -> None:
    rows = [
        _row("beta", paths=["a"], findings_30d=5, state="paused", created_at="2026-12-02"),
        _row("Alpha", paths=["a", "b"], findings_30d=1, state="not_connected", created_at="2026-12-03"),
        _row("gamma", paths=[], findings_30d=5, state="reading", created_at="2026-12-01"),
    ]
    names = lambda sort: [r["name"] for r in added.sort_rows(rows, sort)]  # noqa: E731
    assert names("name:asc") == ["Alpha", "beta", "gamma"]
    assert names("name:desc") == ["gamma", "beta", "Alpha"]
    assert names("paths:desc") == ["Alpha", "beta", "gamma"]
    assert names("findings:desc") == ["beta", "gamma", "Alpha"]
    assert names("state:asc") == ["gamma", "beta", "Alpha"]
    assert names("created:asc") == ["gamma", "beta", "Alpha"]
    assert names("nonsense:asc") == names("name:asc")
    assert added.parse_sort("paths:desc") == ("paths", True)


def test_the_last_read_column_sorts_reads_then_errors_then_never_read() -> None:
    """#5219, UX r1 B3 on #5220: Last read sorts on the reader's end time; failed reads and unread sources group."""
    rows = [
        _row("never", findings_reader=True, last_run=None),
        _row("old", findings_reader=True, last_run={"finished_at": "2026-12-10T00:00:00Z", "error": ""}),
        _row("failed", findings_reader=True, last_run={"finished_at": "2026-12-12T00:00:00Z", "error": "403"}),
        _row("webhook", findings_reader=False, last_run=None),
        _row("new", findings_reader=True, last_run={"finished_at": "2026-12-11T00:00:00Z", "error": ""}),
    ]
    names = [r["name"] for r in added.sort_rows(rows, "last_read:desc")]
    assert names[:3] == ["new", "old", "failed"]
    assert set(names[3:]) == {"never", "webhook"}
    assert [r["name"] for r in added.sort_rows(rows, "last_read:asc")][-3:] == ["failed", "old", "new"]
    assert added.parse_sort("last_read:desc") == ("last_read", True)


def _routable_provider() -> tuple[str, str, str]:
    """A provider needing an integration, one path its first source feeds, and that source's key."""
    for path, row in source_paths.PATH_SOURCES.items():
        for s in row:
            if s.provider not in NO_INTEGRATION_PROVIDERS:
                return s.provider, path, s.key
    raise AssertionError("no provider needs an integration")


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("ctemaddedsources", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


@pytest.mark.integration
async def test_a_source_is_added_once_paused_resumed_and_removed_with_its_routes() -> None:
    provider, path, key = _routable_provider()
    async with _database() as sessions, sessions() as session:
        org = Organization(id=uuid.uuid4(), name="Org", role="primary")
        first = Integration(id=uuid.uuid4(), provider=provider, name="Alpha", status="connected")
        second = Integration(id=uuid.uuid4(), provider=provider, name="Beta", status="connected")
        session.add_all([org, first, second])
        await session.flush()
        a, b = str(first.id), str(second.id)

        new = await added.add_sources(
            session, org.id, [SourceRef(provider, a.upper()), SourceRef(provider, b)], created_by="u1"
        )
        assert sorted(new) == sorted([SourceRef(provider, a), SourceRef(provider, b)])
        assert await added.add_sources(session, org.id, [SourceRef(provider, a)]) == []
        await store.add_routes(session, org.id, [Route(path, key), Route(path, key, a)])
        await session.commit()

        page = await added.list_sources(session, org.id, q="alp")
        assert page["total"] == 1
        row = page["sources"][0]
        assert (row["name"], row["integration_id"], row["paused"], row["paths"]) == ("Alpha", a, False, [path])
        assert row["excluded_paths"] == [] and row["state"] == "reading"

        # B2 of UX round 2 on #4760: once routes are stored, the path page reads them, as the recorders do: a
        # path of the source with no route there is taken off it, never listed as fed by it.
        routed = await sources.routed_maps(session, org.id)
        assert routed is not None
        others = [p for p, row_ in source_paths.PATH_SOURCES.items() if p != path and any(s.key == key for s in row_)]
        for other in others:
            assert tuple(key.split(":", 2)) in routed[0].get(other, set())
        assert tuple(key.split(":", 2)) not in routed[0].get(path, set())

        assert await added.set_paused(session, org.id, [SourceRef(provider, a)], True) == 1
        assert await added.set_paused(session, org.id, [SourceRef(provider, a)], True) == 0
        await session.commit()
        state = await stored_routes.load_sources(session, org.id)
        assert state[SourceRef(provider, a)] is True and state[SourceRef(provider, b)] is False
        assert len(await stored_routes.load_routes(session, org.id)) == 2  # pausing keeps the routes

        # Removing one integration takes its own route; the route of every integration stays while
        # another integration of the provider is still added.
        out = await added.remove_sources(session, org.id, [SourceRef(provider, a)])
        assert out == {"sources": 1, "routes": 1}
        assert await stored_routes.load_routes(session, org.id) == {Route(path, key)}
        out = await added.remove_sources(session, org.id, [SourceRef(provider, b)])
        assert out == {"sources": 1, "routes": 1}
        await session.commit()
        assert await stored_routes.load_routes(session, org.id) == set()
        assert await stored_routes.load_sources(session, org.id) == {}


@pytest.mark.integration
async def test_a_source_outside_the_catalog_or_of_another_provider_writes_nothing() -> None:
    provider, _, _ = _routable_provider()
    async with _database() as sessions, sessions() as session:
        org = Organization(id=uuid.uuid4(), name="Org", role="primary")
        other = Integration(id=uuid.uuid4(), provider="not-a-signal-provider", name="X", status="connected")
        session.add_all([org, other])
        await session.flush()
        with pytest.raises(added.AddedSourceError, match="produces no signal"):
            await added.add_sources(session, org.id, [SourceRef("not-a-signal-provider", str(other.id))])
        with pytest.raises(added.AddedSourceError, match="is not a"):
            await added.add_sources(session, org.id, [SourceRef(provider, str(other.id))])
        with pytest.raises(added.AddedSourceError, match="Unknown webhook source"):
            await added.add_sources(session, org.id, [SourceRef("webhook", str(uuid.uuid4()))])
        assert await stored_routes.load_sources(session, org.id) == {}


@pytest.mark.integration
async def test_the_list_filters_on_every_provider_and_names_xtm_one_by_its_product() -> None:
    """B6, B7 on #4736: several providers kept at once; XTM One's own source never reads as its key."""
    provider, _, _ = _routable_provider()
    own = next(iter(NO_INTEGRATION_PROVIDERS))
    async with _database() as sessions, sessions() as session:
        org = Organization(id=uuid.uuid4(), name="Org", role="primary")
        first = Integration(id=uuid.uuid4(), provider=provider, name="Alpha", status="connected")
        session.add_all([org, first])
        await session.flush()
        await added.add_sources(session, org.id, [SourceRef(provider, str(first.id)), SourceRef(own)])
        await session.commit()

        both = await added.list_sources(session, org.id, providers=[provider, own.upper()])
        assert both["total"] == 2
        assert {r["name"] for r in both["sources"]} == {"Alpha", added.NO_INTEGRATION_NAMES[own]}
        assert own not in {r["name"] for r in both["sources"]}
        mine = await added.list_sources(session, org.id, providers=[own])
        assert [r["provider"] for r in mine["sources"]] == [own]
        assert (await added.list_sources(session, org.id, providers=[]))["total"] == 2
        # B4 of UX round 1 on #4760: the source page reads its one source by key, never a first page.
        one = await added.list_sources(session, org.id, providers=[provider], integration_id=str(first.id), limit=1)
        assert one["total"] == 1
        assert [r["integration_id"] for r in one["sources"]] == [str(first.id)]
        other = await added.list_sources(session, org.id, providers=[provider], integration_id=str(uuid.uuid4()))
        assert other["total"] == 0
