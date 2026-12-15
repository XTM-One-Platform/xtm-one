# SPDX-License-Identifier: Apache-2.0

"""Explicit signal routes: a source feeds a CTEM trigger path only when a person routed it (#4686).

The model of #4686 (distribution S1c) inverts the exclusion lists of the
organization profile. Before it, every connected source fed every path it could
and an administrator took sources off (``signal_sources.excluded``, ``included``
for a source off by default, ``excluded_integrations`` per source). A route
(``models/ctem_signal_route.CtemSignalRoute``) names one path, one source
(``provider:kind[:name]``) and one integration, or every integration of the
source (:data:`~app.models.ctem_signal_route.ALL_INTEGRATIONS`).

This module is pure: no database, no model call.

- :func:`routes_from_profile` writes the routes effective under a profile, so the
  upgrade keeps every signal it records today (zero behaviour change): a source
  routed to a path when it is not excluded there (a source off by default counts
  only when included), its provider is connected (or needs no integration), and
  per integration unless the profile takes it off the source.
- :func:`is_routed` is the question a recording point asks once it reads routes.
- :func:`maps_from_routes` answers the exclusion maps the recording points read from the stored
  routes and added sources (slice 2b-ii), so every reader of ``excluded_sources`` and
  ``excluded_integrations`` follows the routes without a change of its own.

``PATH_SOURCES`` stays the compatibility table: which sources can feed which path.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from app.models.ctem_signal_route import ALL_INTEGRATIONS
from app.services.ctem_signal_sources import (INVENTORY_PASS, PATH_SOURCES,
                                              _key_tuple, parse_excluded,
                                              parse_excluded_integrations,
                                              source_key)

#: The providers whose sources need no integration: XTM One's own records (the inventory evaluation).
NO_INTEGRATION_PROVIDERS: frozenset[str] = frozenset({INVENTORY_PASS[0]})


@dataclass(frozen=True, order=True)
class Route:
    """One route: *source_key* feeds *trigger_path* for *integration_id* (``""``: every integration)."""

    trigger_path: str
    source_key: str
    integration_id: str = ALL_INTEGRATIONS


def compatible(path: str, key: str) -> bool:
    """Whether the source *key* can feed *path* at all (``PATH_SOURCES``, the compatibility table)."""
    return any(s.key == key for s in PATH_SOURCES.get(path, ()))


def routes_from_profile(profile: Any, connected: Mapping[str, Iterable[str]]) -> set[Route]:
    """The routes effective under *profile* with the *connected* integration ids per provider. Pure.

    A source of a path is routed when :func:`parse_excluded` does not exclude it there (an exclusion,
    or a source off by default that ``included`` does not name) and its provider is connected or
    needs no integration. With no integration taken off the source, one route covers every
    integration (so an integration connected later keeps feeding, as before); otherwise one route
    per connected integration still used.
    """
    excluded = parse_excluded(profile)
    taken_off = parse_excluded_integrations(profile)
    ids = {provider: {str(i).lower() for i in values} for provider, values in connected.items()}
    out: set[Route] = set()
    for path, sources in PATH_SOURCES.items():
        off = excluded.get(path, set())
        for s in sources:
            if _key_tuple(s.key) in off:
                continue
            if s.provider in NO_INTEGRATION_PROVIDERS:
                out.add(Route(path, s.key))
                continue
            provider_ids = ids.get(s.provider, set())
            if not provider_ids:
                continue
            removed = taken_off.get(s.key, set())
            if not removed:
                out.add(Route(path, s.key))
                continue
            out.update(Route(path, s.key, iid) for iid in sorted(provider_ids - removed))
    return out


def is_routed(
    routes: Iterable[Route], path: str, provider: str, kind: str, name: str = "", integration_id: str | None = None
) -> bool:
    """Whether a delivery of *integration_id* for ``provider:kind[:name]`` records on *path*.

    Routed when a route of that path and source covers every integration, or names this one. A
    delivery with no integration id (a scheduled pass of XTM One) needs a route for every integration.
    """
    key = source_key(provider, kind, name)
    wanted = {ALL_INTEGRATIONS}
    if integration_id:
        wanted.add(str(integration_id).lower())
    return any(r.trigger_path == path and r.source_key == key and r.integration_id in wanted for r in routes)


def routed_sources(routes: Iterable[Route], path: str) -> list[str]:
    """The source keys routed to *path*, sorted, each once."""
    return sorted({r.source_key for r in routes if r.trigger_path == path})


def maps_from_routes(
    routes: Iterable[Route],
    added: Mapping[tuple[str, str], bool],
    connected: Mapping[str, Iterable[str]],
) -> tuple[dict[str, set[tuple[str, ...]]], dict[str, set[str]]]:
    """The two maps the recording points read, answered from the stored routes and added sources. Pure.

    *added* maps each added source ``(provider, integration_id)`` (``""`` for a provider that needs
    none) to its paused flag; *connected* the connected integration ids per provider.

    - the path map (the shape of ``parse_excluded``): every source of a path in ``PATH_SOURCES`` with no
      route on that path, and every source of a provider that needs no integration when that provider
      is not added or is paused;
    - the integration map (the shape of ``parse_excluded_integrations``): per source key, the connected
      integrations that feed nothing for it: not added, paused, or named by no route of the key while
      the key has no route for every integration.

    The integration map is per source key, as its readers ask it; a key routed per integration on one
    path and for every integration on another counts every integration as used.
    """
    stored = list(routes)
    ids = {provider: {str(i).lower() for i in values} for provider, values in connected.items()}
    feeding = {(p, i) for (p, i), paused in added.items() if not paused}
    excluded: dict[str, set[tuple[str, ...]]] = {}
    for path, sources in PATH_SOURCES.items():
        on = {r.source_key for r in stored if r.trigger_path == path}
        off = {
            _key_tuple(s.key)
            for s in sources
            if s.key not in on or (s.provider in NO_INTEGRATION_PROVIDERS and (s.provider, "") not in feeding)
        }
        if off:
            excluded[path] = off
    taken_off: dict[str, set[str]] = {}
    keys = {s.key: s.provider for sources in PATH_SOURCES.values() for s in sources}
    for key, provider in keys.items():
        if provider in NO_INTEGRATION_PROVIDERS:
            continue
        of_key = [r for r in stored if r.source_key == key]
        if not of_key:
            continue
        every = any(r.integration_id == ALL_INTEGRATIONS for r in of_key)
        named = {r.integration_id for r in of_key}
        off_ids = {
            iid
            for iid in ids.get(provider, set())
            if (provider, iid) not in feeding or (not every and iid not in named)
        }
        if off_ids:
            taken_off[key] = off_ids
    return excluded, taken_off


__all__ = [
    "NO_INTEGRATION_PROVIDERS",
    "Route",
    "compatible",
    "is_routed",
    "maps_from_routes",
    "routed_sources",
    "routes_from_profile",
]
