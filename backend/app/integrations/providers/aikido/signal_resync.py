# SPDX-License-Identifier: Apache-2.0

"""Aikido's route of the CTEM signal resync (#2578): the open issues, whatever their age unless a window is set."""

from __future__ import annotations

import functools
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from app.services.ctem.cases import source_events
from app.services.ctem.scheduling import signal_resync as resync

from ._client import AikidoClient, parse_aikido_token

_KEY = "aikido"
_NAME = "Aikido"


async def resync_signals(
    sessions: Any,
    *,
    actor_id: Any = None,
    windows: dict[str, int | None] | None = None,
    now: datetime | None = None,
    note: Callable[..., Awaitable[bool]] | None = None,
) -> dict[str, Any]:
    """Paths 3 and 10: the open issues of every Aikido integration, as their ``issue.open.created`` delivery."""
    notify = note or source_events.note_event
    windows = windows or resync.default_spans()
    out = resync.route_counts(_KEY, windows)
    since = resync.window_start(now or datetime.now(UTC), windows.get(_KEY))
    integrations = await resync.visible_integrations(sessions, _KEY, actor_id)
    if not integrations:
        out["skipped"] = "no Aikido integration is visible to the administrator who started the purge"
        return out
    for integration in integrations:
        label = resync.integration_label(_NAME, integration)
        token = await resync.starter_token(sessions, integration, _KEY, actor_id)
        if not token:
            out["errors"].append(f"{label}: no credential ({resync.PURGE_STARTER_CREDENTIAL})")
            continue
        client = AikidoClient(parse_aikido_token(token))
        resp, err = await client.request(
            "GET", "/issues/export", "export the open issues", params={"filter_status": "open", "format": "json"}
        )
        if err or resp is None:
            out["errors"].append(f"{label}: {err or 'no answer'} ({resync.PURGE_STARTER_CREDENTIAL})"[:300])
            continue
        issues = resp.data if isinstance(resp.data, list) else []
        async with resync.Batch() as batch:
            for issue in issues[: resync.MAX_PER_ROUTE]:
                if not isinstance(issue, dict) or not resync.in_window(
                    issue, since, ("first_detected_at", "created_at", "detected_at")
                ):
                    continue
                out["read"] += 1
                await resync.tick()
                payload = {"event_type": "issue.open.created", "payload": issue}
                # #3040: each Aikido integration's issues are attributed to it, as its live deliveries are.
                call = functools.partial(
                    notify,
                    _KEY,
                    "issue_open_created",
                    payload,
                    verified=True,
                    integration_id=str(integration.id),
                )
                await batch.add(f"aikido:{issue.get('id') or ''}", out, call)
    return out


async def check_signals(sessions: Any, actor_id: Any) -> list[str]:
    """Whether a token resolves for the administrator on each Aikido integration they may see."""
    found = []
    for integration in await resync.visible_integrations(sessions, _KEY, actor_id):
        token = await resync.starter_token(sessions, integration, _KEY, actor_id)
        label = resync.integration_label(_NAME, integration)
        found.append("ok" if token else f"{label}: no credential ({resync.PURGE_STARTER_CREDENTIAL})")
    return found
