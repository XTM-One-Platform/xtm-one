# SPDX-License-Identifier: Apache-2.0

"""What the stored routes leave out of each trigger path (#4686)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from app.models.ctem_signal_route import ALL_INTEGRATIONS
from app.services.ctem.signals.stored_routes import Route
from app.services.ctem_signal_sources import INVENTORY_PASS, PATH_SOURCES, _key_tuple

#: The providers whose sources need no integration: XTM One's own records (the inventory evaluation).
NO_INTEGRATION_PROVIDERS: frozenset[str] = frozenset({INVENTORY_PASS[0]})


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
