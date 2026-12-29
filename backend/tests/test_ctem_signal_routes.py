# SPDX-License-Identifier: Apache-2.0

"""Explicit signal routes (#4686): the routes written from a profile record exactly what the
exclusion lists record today, per path, per source and per integration (zero behaviour change).
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
import sqlalchemy as sa

from app.models.ctem_signal_route import ALL_INTEGRATIONS, CtemSignalRoute
from app.services.ctem.signals import signal_sources as sources
from app.services.ctem.signals import source_paths
from app.services.ctem.signals.route_maps import NO_INTEGRATION_PROVIDERS
from app.services.ctem.signals.stored_routes import Route
from app.services.ctem.sources import signal_routes as routes_mod
from app.services.organization import profile as oc

_A = "11111111-1111-4111-8111-111111111111"
_B = "22222222-2222-4222-8222-222222222222"


def _connected() -> dict[str, set[str]]:
    providers = {s.provider for row in source_paths.PATH_SOURCES.values() for s in row}
    return {p: {_A, _B} for p in providers if p not in NO_INTEGRATION_PROVIDERS}


def _first(predicate: Callable[[source_paths.Source], bool]) -> tuple[str, source_paths.Source]:
    for path, row in source_paths.PATH_SOURCES.items():
        for s in row:
            if predicate(s):
                return path, s
    raise AssertionError("no source matches")


def _profiles() -> list[oc.OrganizationProfile]:
    on_path, on_source = _first(lambda s: s.default_on and s.provider not in NO_INTEGRATION_PROVIDERS)
    off_path, off_source = _first(lambda s: not s.default_on)
    return [
        oc.parse_profile({}),
        oc.parse_profile({"signal_sources": {"excluded": {on_path: [on_source.key]}}}),
        oc.parse_profile({"signal_sources": {"included": {off_path: [off_source.key]}}}),
        oc.parse_profile({"signal_sources": {"excluded_integrations": {on_source.key: [_A]}}}),
        oc.parse_profile(
            {
                "signal_sources": {
                    "excluded": {on_path: [on_source.key]},
                    "included": {off_path: [off_source.key]},
                    "excluded_integrations": {off_source.key: [_B]},
                    "pirs": {"relevant_threat": []},
                }
            }
        ),
    ]


@pytest.mark.parametrize("index", range(5))
def test_the_routes_of_a_profile_record_what_the_exclusions_record(index: int) -> None:
    profile = _profiles()[index]
    connected = _connected()
    routes = routes_mod.routes_from_profile(profile, connected)
    excluded = sources.parse_excluded(profile)
    taken_off = sources.parse_excluded_integrations(profile)
    for path, row in source_paths.PATH_SOURCES.items():
        for s in row:
            ids = [None] if s.provider in NO_INTEGRATION_PROVIDERS else sorted(connected[s.provider])
            for iid in ids:
                before = not sources.is_excluded(excluded, path, s.provider, s.kind, s.name) and not (
                    sources.integration_excluded(taken_off, s.provider, s.kind, s.name, iid)
                )
                after = routes_mod.is_routed(routes, path, s.provider, s.kind, s.name, iid)
                assert after == before, (index, path, s.key, iid)


def test_a_source_with_no_integration_taken_off_keeps_one_route_for_every_integration() -> None:
    path, source = _first(lambda s: s.default_on and s.provider not in NO_INTEGRATION_PROVIDERS)
    routes = routes_mod.routes_from_profile(oc.parse_profile({}), _connected())
    assert Route(path, source.key, ALL_INTEGRATIONS) in routes
    # An integration connected after the upgrade keeps feeding, as it did before.
    later = "33333333-3333-4333-8333-333333333333"
    assert routes_mod.is_routed(routes, path, source.provider, source.kind, source.name, later)


def test_an_integration_taken_off_a_source_leaves_one_route_per_integration_still_used() -> None:
    path, source = _first(lambda s: s.default_on and s.provider not in NO_INTEGRATION_PROVIDERS)
    profile = oc.parse_profile({"signal_sources": {"excluded_integrations": {source.key: [_A]}}})
    routes = routes_mod.routes_from_profile(profile, _connected())
    mine = {r for r in routes if r.trigger_path == path and r.source_key == source.key}
    assert mine == {Route(path, source.key, _B)}


def test_a_provider_with_no_connected_integration_gets_no_route() -> None:
    routes = routes_mod.routes_from_profile(oc.parse_profile({}), {})
    providers = {r.source_key.split(":", 1)[0] for r in routes}
    assert providers <= NO_INTEGRATION_PROVIDERS
    # XTM One's own inventory evaluation needs no integration and keeps recording.
    key = source_paths.source_key(*source_paths.INVENTORY_PASS)
    assert any(r.source_key == key for r in routes)


def test_a_default_off_source_is_routed_only_when_included() -> None:
    path, source = _first(lambda s: not s.default_on)
    assert not routes_mod.is_routed(
        routes_mod.routes_from_profile(oc.parse_profile({}), _connected()),
        path,
        source.provider,
        source.kind,
        source.name,
        _A,
    )
    included = oc.parse_profile({"signal_sources": {"included": {path: [source.key]}}})
    assert routes_mod.is_routed(
        routes_mod.routes_from_profile(included, _connected()), path, source.provider, source.kind, source.name, _A
    )


def test_every_route_written_from_a_profile_is_compatible_and_fits_its_columns() -> None:
    routes = routes_mod.routes_from_profile(oc.parse_profile({}), _connected())
    assert routes
    path_type = CtemSignalRoute.__table__.c.trigger_path.type
    key_type = CtemSignalRoute.__table__.c.source_key.type
    assert isinstance(path_type, sa.String) and isinstance(key_type, sa.String)
    path_len, key_len = path_type.length or 0, key_type.length or 0
    for r in routes:
        assert routes_mod.compatible(r.trigger_path, r.source_key), r
        assert len(r.trigger_path) <= path_len and len(r.source_key) <= key_len, r
    assert routes_mod.routed_sources(routes, "new_vulnerability") == sorted(
        routes_mod.routed_sources(routes, "new_vulnerability")
    )
