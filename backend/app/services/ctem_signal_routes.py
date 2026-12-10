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

``PATH_SOURCES`` stays the compatibility table: which sources can feed which path.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from app.models.ctem_signal_route import ALL_INTEGRATIONS
from app.services.ctem_signal_sources import (
    INVENTORY_PASS,
    PATH_SOURCES,
    _key_tuple,
    parse_excluded,
    parse_excluded_integrations,
    source_key,
)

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


__all__ = [
    "NO_INTEGRATION_PROVIDERS",
    "Route",
    "compatible",
    "is_routed",
    "routed_sources",
    "routes_from_profile",
]
