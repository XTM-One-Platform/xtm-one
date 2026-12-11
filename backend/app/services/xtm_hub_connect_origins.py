# SPDX-License-Identifier: Apache-2.0

"""The XTM Hub origins the SPA document may connect to.

The Filigran Experience card probes the Hub from the browser (a ``HEAD`` to its
``/health``, ``frontend/src/hooks/useXtmHubBrowserReachable.ts``), and that
request is governed by the page's ``connect-src``, which names the platform
itself and nothing else (``app/core/csp.py``). Once the Content-Security-Policy
is enforced, the probe would be refused and read as an unreachable Hub. So the
SPA document - and only it, through ``add_response_sources`` in the catch-all
that serves it - allows the origins of the Hub the card talks to: the default
one (``XTM_HUB_DEFAULT_URL``) and the one the platform is registered with.

Behind the ``FILIGRAN_EXPERIENCE`` flag and in XTM One mode only: with either
off, no origin is named and no policy changes. Remove the flag gate with the
flag.

The catch-all asks on every page load and must never wait on the database, so
the registered Hub's origin is a per-process snapshot (shape of
``services/registered_platform_origins.py``): primed at startup, refreshed
after a change of the registration that can move the origin (a registration,
the registration being forgotten, deleted by a check or by the heartbeat), and
re-read in the background at most every :data:`REFRESH_SECONDS` for a change
another replica made. A Hub registered from the page in the open tab is named
by the document loaded after it (a reload), which only matters once the policy
is enforced.
"""

from __future__ import annotations

import asyncio
import logging
import time

from sqlalchemy import select

from app.core.config import settings
from app.core.csp import origin_source
from app.core.feature_flags import is_feature_enabled

logger = logging.getLogger(__name__)

REFRESH_SECONDS = 300
REFRESH_TIMEOUT_SECONDS = 5.0
"""A read that takes longer keeps the last snapshot: a registration awaits the refresh."""

_registered_origin: str | None = None
_refreshed_at: float | None = None
_refresh_task: asyncio.Task | None = None
# Refreshes overlap (a background re-read and the one a registration starts
# after its commit): each takes a number when it starts, and a result only
# lands when no refresh started later has landed already.
_started_generation = 0
_applied_generation = 0


def _active() -> bool:
    """Whether any origin is named: the flag is on and this is XTM One, not Copilot."""
    return is_feature_enabled("FILIGRAN_EXPERIENCE") and not settings.is_copilot_like


async def refresh_xtm_hub_connect_origins() -> tuple[str, ...]:
    """Re-read the registered Hub's origin on a session of its own.

    Never raises - a failure keeps the last snapshot - and never touches a
    caller's session, so a request handler may call it after its commit. A
    read that resolves after a refresh started later has landed is dropped: it
    may predate a change of the registration. Reads nothing while the flag is
    off or in Copilot mode.
    """
    global _registered_origin, _refreshed_at, _started_generation, _applied_generation
    if not _active():
        return ()
    from app.core.database import async_session
    from app.models.xtm_hub_registration import SINGLETON_ID, XtmHubRegistration

    _started_generation += 1
    generation = _started_generation
    query = select(XtmHubRegistration.hub_url).where(XtmHubRegistration.id == SINGLETON_ID)
    try:
        async with asyncio.timeout(REFRESH_TIMEOUT_SECONDS), async_session() as db:
            hub_url = (await db.execute(query)).scalar_one_or_none()
    except Exception:
        logger.debug("The registered XTM Hub origin could not be refreshed", exc_info=True)
    else:
        if generation > _applied_generation:
            _applied_generation = generation
            _registered_origin = origin_source(hub_url)
    # Stamped on failure too, so an unreachable database is retried once per
    # interval rather than on every page.
    _refreshed_at = time.monotonic()
    return _origins()


def _origins() -> tuple[str, ...]:
    """The default Hub's origin, then the registered one: at most two, each a bare origin."""
    default = origin_source(settings.xtm_hub_default_url)
    return tuple(dict.fromkeys(origin for origin in (default, _registered_origin) if origin))


def xtm_hub_connect_origins() -> tuple[str, ...]:
    """The origins the SPA document's ``connect-src`` may name, scheduling a background refresh when the snapshot is stale.

    Synchronous and never blocking: it is called while a page is served. Empty
    while the flag is off or in Copilot mode.
    """
    global _refresh_task
    if not _active():
        return ()
    stale = _refreshed_at is None or time.monotonic() - _refreshed_at >= REFRESH_SECONDS
    if stale and (_refresh_task is None or _refresh_task.done()):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return _origins()
        _refresh_task = loop.create_task(refresh_xtm_hub_connect_origins())
    return _origins()
