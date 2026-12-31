# SPDX-License-Identifier: Apache-2.0

"""The monitoring of the tracked organizations (#7464): switched on and off, its real state, its volume.

Monitoring an organization watches, in OpenCTI, the reports and incidents that name it. The trigger is the one the
OpenCTI listener already provisions for the third-party path (``ctem/sources/platform_sources.py``): one for every
monitored organization, created with the first and removed with the last. This module only decides who is watched,
asks for that trigger to be brought up to date at once, and says what is true of it.

``connected`` is never inferred from the switch: the trigger was read in OpenCTI, it watches this organization, and
this deployment records what it delivers.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.organization import Organization
from app.services import organizations as orgs
from app.services.ctem.signals import signal_sources, source_status

logger = logging.getLogger(__name__)

PROVIDER, KIND, PATH = "opencti", "listener", "third_party_event"
#: The window of the volume shown before monitoring is turned on.
PREVIEW_DAYS = 30
#: How long a person waits for OpenCTI before the window says it did not answer.
READ_SECONDS, COUNT_SECONDS = 10, 25

#: What keeps an organization from being watched, and the page that fixes it (``""``: the organization's own window).
REQUIREMENTS: dict[str, str] = {
    "not_recorded": "",
    "opencti_not_connected": "/integrations",
    "source_off": "/ctem/signals/configuration/sources",
    "path_off": "/ctem/signals/configuration/paths/third_party_event",
    "not_linked": "",
}
_REQUIREMENT_TEXT: dict[str, str] = {
    "not_recorded": "this deployment records no exposure events",
    "opencti_not_connected": "OpenCTI is not connected",
    "source_off": "the OpenCTI live listener is off",
    "path_off": "third-party events from OpenCTI are set to not used",
    "not_linked": "the organization is not linked to an OpenCTI organization",
}


def refusal_text(code: str) -> str:
    """A refusal of :func:`switch` in one line, for a caller that shows text."""
    return _REQUIREMENT_TEXT.get(code, "only an active tracked organization is monitored")


class MonitoringRefusedError(ValueError):
    """Monitoring cannot be turned on; ``code`` is one of :data:`REQUIREMENTS`."""

    def __init__(self, code: str) -> None:
        super().__init__(_REQUIREMENT_TEXT[code])
        self.code = code


@dataclass(frozen=True)
class Platform:
    """What the monitoring of every organization depends on, read once."""

    #: Why no organization can be watched, ``""`` when one can.
    blocked: str
    #: The OpenCTI listeners that are on, one per integration.
    rows: tuple[Any, ...]


async def platform_state(db: AsyncSession, rows: Iterable[Any] | None = None) -> Platform:
    """The requirements every organization shares; *rows* are the sources a caller has just written."""
    from app.core.config import settings
    from app.models.integration import Integration
    from app.services.ctem.sources import platform_sources

    found = list(rows) if rows is not None else await platform_sources.rows_of(db, PROVIDER, KIND)
    enabled = tuple(row for row in found if row.enabled)
    if settings.is_copilot_like:
        return Platform("not_recorded", enabled)
    if not enabled:
        connected = await db.execute(select(Integration.id).where(Integration.provider == PROVIDER).limit(1))
        return Platform("source_off" if connected.first() is not None else "opencti_not_connected", ())
    if signal_sources.is_excluded(await signal_sources.excluded_sources(db, None), PATH, PROVIDER, KIND):
        return Platform("path_off", enabled)
    return Platform("", enabled)


def blocked_by(organization: Organization, platform: Platform) -> str:
    """The requirement *organization* does not meet, ``""`` when it can be watched (pure)."""
    return platform.blocked or ("" if organization.opencti_organization_id else "not_linked")


def _watched(row: Any, organization: Organization) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """The third-party objects *row* holds and, among them, what they hold on *organization* (pure)."""
    paths = (row.state or {}).get("paths") if isinstance(row.state, dict) else None
    sub = (paths or {}).get(PATH)
    sub = sub if isinstance(sub, dict) else {}
    entries = sub.get("organizations") or []
    return sub, next((o for o in entries if isinstance(o, dict) and o.get("id") == str(organization.id)), None)


def _error(reason: str, checked_at: Any) -> dict[str, Any]:
    code, params = source_status.reason_code(reason)
    return {
        "state": "error",
        "reason_code": code,
        "reason_params": params,
        "fix_route": source_status.fix_of(code, params)["route"],
        "checked_at": checked_at,
    }


def status_of(organization: Organization, platform: Platform) -> dict[str, Any]:
    """The state of *organization* as last checked (pure).

    ``off``, ``connected``, ``unavailable`` (on, but a requirement is not met: nothing is watched) or ``error`` with
    its reason. ``blocked_by`` names the requirement whatever the state, so the switch can explain itself.
    """
    blocked = blocked_by(organization, platform)
    base: dict[str, Any] = {
        "organization_id": str(organization.id),
        "monitoring": organization.monitoring,
        "blocked_by": blocked or None,
        "blocked_fix_route": REQUIREMENTS.get(blocked) or None,
        "state": "off",
        "reason_code": None,
        "reason_params": {},
        "fix_route": None,
        "checked_at": None,
    }
    states = [_watched(row, organization) for row in platform.rows]
    if organization.monitoring != "on":
        # The trigger of an organization turned off that OpenCTI refused to change still delivers: said, not hidden.
        left = next((sub for sub, entry in states if entry and sub.get("status") == "error"), None)
        return {**base, **_error(str(left.get("error") or ""), left.get("checked_at"))} if left else base
    if blocked:
        return {**base, "state": "unavailable"}
    watching = [sub for sub, entry in states if entry and source_status.is_connected(sub)]
    for sub in watching:
        if str(organization.id) not in (sub.get("unwatched") or []):
            return {**base, "state": "connected", "checked_at": sub.get("checked_at")}
    failed = next((sub for sub, _entry in states if sub.get("status") == "error"), None)
    if failed is not None:
        return {**base, **_error(str(failed.get("error") or ""), failed.get("checked_at"))}
    if watching:
        return {**base, **_error(source_status.TRIGGER_NOT_WATCHING, watching[0].get("checked_at"))}
    return {**base, **_error("not provisioned yet", None)}


async def _read_trigger(db: AsyncSession, row: Any, sub: dict[str, Any]) -> tuple[str | None, list[str]]:
    """The trigger of *sub* read in OpenCTI now: why it could not be, and the organizations it no longer watches."""
    from app.services.ctem.sources import platform_sources
    from app.services.opencti_trigger_provisioning import trigger_misses

    conn = await platform_sources._connection(db, row)
    if isinstance(conn, str):
        return conn, []
    entries = [o for o in sub.get("organizations") or [] if isinstance(o, dict)]
    watched = {str(o.get("id")): list(o.get("identity_ids") or []) for o in entries}
    try:
        async with asyncio.timeout(READ_SECONDS):
            return await trigger_misses(conn[0], str(sub.get("trigger_id")), watched)
    except TimeoutError:
        return source_status.NO_ANSWER, []
    except Exception as exc:
        return str(exc) or type(exc).__name__, []


async def live_status(db: AsyncSession, organization: Organization) -> dict[str, Any]:
    """:func:`status_of`, confirmed by reading the trigger in OpenCTI now.

    A trigger found missing, no longer watching an organization, or back, is kept on the source: the list says the
    same for every organization on it. A read that failed is said here and never kept. The caller commits.
    """
    from app.services.ctem.sources import platform_sources

    platform = await platform_state(db)
    status = status_of(organization, platform)
    if organization.monitoring != "on" or status["blocked_by"]:
        return status
    reasons: list[str] = []
    checked_at = datetime.now(UTC).isoformat()
    for row in platform.rows:
        sub, entry = _watched(row, organization)
        if entry is None or not platform_sources.path_readable(sub):
            continue
        reason, unwatched = await _read_trigger(db, row, sub)
        if reason in (None, source_status.TRIGGER_MISSING):
            trigger_id = str(sub.get("trigger_id"))
            await platform_sources.note_path_read(
                db, row, PATH, trigger_id, missing=reason is not None, unwatched=unwatched
            )
        if reason is None and str(organization.id) not in unwatched:
            found: dict[str, Any] = {"state": "connected", "reason_code": None, "reason_params": {}, "fix_route": None}
            return {**status, **found, "checked_at": checked_at}
        reasons.append(reason or source_status.TRIGGER_NOT_WATCHING)
    return {**status, **_error(reasons[0], checked_at)} if reasons else status


async def reconcile(db: AsyncSession) -> Platform:
    """Bring the trigger to the organizations monitored now; the caller commits."""
    from app.services.ctem.sources import platform_sources

    await db.flush()
    rows = await platform_sources.reconcile_path_objects(db, PROVIDER, KIND)
    return await platform_state(db, rows)


async def switch(db: AsyncSession, organizations: list[Organization], monitoring: str) -> list[dict[str, Any]]:
    """Turn the monitoring of *organizations* ``on`` or ``off``, in one reconcile; one result each, in order.

    One that cannot be watched is left as it is, its result naming why in ``refused``; the others go on. One OpenCTI
    refuses stays on with OpenCTI's error, and the next check tries again. The caller commits.
    """
    platform = await platform_state(db)
    refused: dict[uuid.UUID, str] = {}
    for organization in organizations:
        code = blocked_by(organization, platform) if monitoring == "on" else ""
        if organization.role != "tracked" or organization.archived_at is not None:
            code = "not_tracked"
        if code:
            refused[organization.id] = code
        else:
            organization.monitoring = monitoring
    if len(refused) < len(organizations):
        platform = await reconcile(db)
    return [{**status_of(o, platform), "name": o.name, "refused": refused.get(o.id)} for o in organizations]


async def after_link_change(db: AsyncSession, organization: Organization) -> None:
    """Follow a change of *organization*'s OpenCTI link: without one, nothing can be watched. The caller commits."""
    if organization.monitoring != "on":
        return
    if not organization.opencti_organization_id:
        organization.monitoring = "off"
    await reconcile(db)


async def preview(db: AsyncSession, organization: Organization) -> dict[str, Any]:
    """How many reports and incidents would have been recorded for *organization* over the last days.

    Read as the user the listener provisions as, with the selection of the live trigger: the count is what that user
    is sent. ``ValueError`` names why it cannot be counted, ``RuntimeError`` carries OpenCTI's answer.
    """
    from app.integrations.providers.opencti.signal_resync import count_third_party
    from app.services.ctem.sources import platform_sources

    platform = await platform_state(db)
    if (code := blocked_by(organization, platform)) and code != "path_off":
        raise MonitoringRefusedError(code)
    since = datetime.now(UTC) - timedelta(days=PREVIEW_DAYS)
    total: dict[str, Any] = {"reports": 0, "incidents": 0, "capped": False}
    for row in platform.rows:
        conn = await platform_sources._connection(db, row)
        if isinstance(conn, str):
            raise RuntimeError(conn)
        try:
            async with asyncio.timeout(COUNT_SECONDS):
                counted = await count_third_party(conn[0], str(organization.opencti_organization_id), since)
        except TimeoutError:
            raise RuntimeError(source_status.NO_ANSWER) from None
        total["reports"] += counted["reports"]
        total["incidents"] += counted["incidents"]
        total["capped"] = total["capped"] or counted["capped"]
    return {"window_days": PREVIEW_DAYS, **total}


async def held_events(db: AsyncSession, organization: Organization) -> int:
    """The events of *organization* on the watchlist because no primary asset is linked to it: a link decides them again."""
    from app.models.ctem_signal import CtemSignal

    primary_id = await orgs.primary_organization_id(db)
    if primary_id is None:
        return 0
    counted = await db.execute(
        select(func.count())
        .select_from(CtemSignal)
        .where(
            CtemSignal.organization_id == primary_id,
            CtemSignal.subject_kind == "third_party",
            func.lower(CtemSignal.subject_ref) == organization.name.lower(),
            CtemSignal.state == "watchlist",
            CtemSignal.reason_code == "no_dependency",
        )
    )
    return int(counted.scalar_one())


async def primary_asset_names(db: AsyncSession) -> list[str]:
    """The names of the platform's primary assets, in their list order."""
    from app.services.inventory import primary_asset_store

    primary_id = await orgs.primary_organization_id(db)
    return [asset.name for asset in await primary_asset_store.load(db, primary_id)] if primary_id is not None else []
