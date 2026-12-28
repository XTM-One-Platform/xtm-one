# SPDX-License-Identifier: Apache-2.0

"""One OpenAEV scenario, simulation or inject, as the CTEM code reads it: one function per endpoint.

Each answers ``(response, error)`` as OpenAEV gave it. The caller names the read (*action*, the words of its
error text) and decides what an unread or empty answer means.
"""

from __future__ import annotations

from typing import Any

from app.integrations.providers.openaev import _common


async def scenario(base_url: str, headers: dict[str, str], scenario_id: str, action: str) -> tuple[Any, str | None]:
    """The scenario itself."""
    return await _common._api(base_url, headers, "get", f"/api/scenarios/{scenario_id}", action)


async def delete_scenario(base_url: str, headers: dict[str, str], scenario_id: str) -> tuple[Any, str | None]:
    """Delete a scenario; whether it may be is the caller's decision."""
    return await _common._api(base_url, headers, "delete", f"/api/scenarios/{scenario_id}", "delete scenario")


async def scenario_injects(
    base_url: str, headers: dict[str, str], scenario_id: object, action: str
) -> tuple[Any, str | None]:
    """The injects of a scenario."""
    return await _common._api(base_url, headers, "get", f"/api/scenarios/{scenario_id}/injects", action)


async def scenario_healthchecks(
    base_url: str, headers: dict[str, str], scenario_id: object, action: str
) -> tuple[Any, str | None]:
    """The healthchecks of a scenario."""
    return await _common._api(base_url, headers, "get", f"/api/scenarios/{scenario_id}/healthchecks", action)


async def simulation_injects(
    base_url: str, headers: dict[str, str], simulation_id: str, action: str
) -> tuple[Any, str | None]:
    """The injects of a simulation."""
    return await _common._api(base_url, headers, "get", f"/api/exercises/{simulation_id}/injects", action)


async def inject(base_url: str, headers: dict[str, str], inject_ref: str, action: str) -> tuple[Any, str | None]:
    """One inject; *inject_ref* is its id as the path takes it (quoted by a caller given an untrusted one)."""
    return await _common._api(base_url, headers, "get", f"/api/injects/{inject_ref}", action)


def inject_rows(response: Any, error: str | None) -> list[dict[str, Any]]:
    """The inject rows of an answer (a list, a page or one inject), ``[]`` when unread or empty (pure)."""
    if error or response is None or not response.content:
        return []
    data = response.json()
    items = data.get("content") if isinstance(data, dict) and "content" in data else data
    if isinstance(items, dict):
        items = [items]
    return [r for r in items if isinstance(r, dict) and r.get("inject_id")] if isinstance(items, list) else []
