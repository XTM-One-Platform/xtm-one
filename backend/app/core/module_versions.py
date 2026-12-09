# SPDX-License-Identifier: Apache-2.0

"""The version XTM One registered for each connected module, the one source of a build baseline.

A module (OpenCTI, OpenAEV, OpenCRQ) sends its version on every registration,
which is also its heartbeat; XTM One stores it on ``PlatformRegistration.platform_version``
and the CTEM Command Center chips show that string (``7.261119.0-dev.d736806``).
A module's own version read (GraphQL ``about``, ``/api/settings/version``, tRPC
``health``) can differ from it: without the ``-dev.<sha>`` suffix, or behind or
ahead of the last heartbeat. An agent that judges whether a build carries a fix
reads the registered string; the live answer is a fallback, and a disagreement
between the two is said with both values, never read as an upgrade or a downgrade
(xtm-one #888).

* :func:`registered_modules`: every registration as ``get_platform_overview`` answers it.
* :func:`registered_version_for_integration` and :func:`registered_version_reader`: the
  registration that owns an integration, read when a module's version tool runs.
* :func:`version_answer`: a module version tool's answer with the registered version beside
  the live one.
* :func:`record_live_version` and :func:`live_versions`: every build the module's processes
  heartbeated inside :data:`LIVE_VERSION_WINDOW` (``PlatformRegistration.live_versions``), so a
  module whose processes run two builds (a rollout, a worker role on another image) reads
  ``mixed`` instead of alternating with the last heartbeat (xtm-one #4164).
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.models.platform_registration import PlatformRegistration

logger = logging.getLogger(__name__)

#: The commit a development build names after ``-dev.`` (``0.261121.0-dev.dd18c51``).
_DEV_COMMIT = re.compile(r"-dev\.([0-9a-f]{7,40})$", re.IGNORECASE)
#: Longest version shown: the column holds 50 characters.
_MAX_SHOWN = 80

#: The oldest release of each module XTM One supports: the first release that
#: registers with XTM One (``POST /api/v1/platform/register``). The range is XTM
#: One's knowledge, not the module's: no module API exposes it, so the module
#: checker's ``platform_version`` checks judge the version against this floor
#: (xtm-one #2997). OpenCTI 7.260306.0 carries the registration of opencti
#: 6329d8fa (#14798), OpenAEV 2.4.0 the XTM One JWT client of openaev 516dc681
#: (#5205), OpenCRQ 0.261120.0 is its first release.
SUPPORTED_MINIMUM: dict[str, str] = {
    "opencti": "7.260306.0",
    "openaev": "2.4.0",
    "opencrq": "0.261120.0",
}
_VERSION_PARTS = re.compile(r"^[vV]?(\d+)\.(\d+)(?:\.(\d+))?")


def parse_version(version: str | None) -> tuple[int, int, int] | None:
    """``"7.261119.0-dev.d736806"`` -> ``(7, 261119, 0)``; ``None`` when it does not read."""
    match = _VERSION_PARTS.match(version.strip()) if isinstance(version, str) else None
    if not match:
        return None
    return int(match[1]), int(match[2]), int(match[3] or 0)


def supported_range_line(module: str, version: str | None, *, quote: bool = True) -> str:
    """One line judging *version* of *module* against :data:`SUPPORTED_MINIMUM`.

    Says ``within`` or ``behind`` the supported range, or why it cannot judge.
    ``quote=False`` judges without repeating the version (a provider that
    quarantines its live answer).
    """
    key = "openaev" if module.lower() == "openbas" else module.lower()
    floor = SUPPORTED_MINIMUM.get(key)
    floor_parts = parse_version(floor)
    if floor is None or floor_parts is None:
        return f"XTM One holds no supported range for {module}."
    parsed = parse_version(version)
    if parsed is None:
        return f"XTM One supports {module} {floor} or later; no version read to judge it against."
    verdict = "within" if parsed >= floor_parts else "behind"
    shown = json.dumps(_clean(version)) if quote else "read above"
    return (
        f"XTM One supports {module} {floor} or later (its own range, not the module's): "
        f"version {shown} is {verdict} the supported range."
    )


def build_commit(version: str | None) -> str | None:
    """The commit a version string names after ``-dev.``, ``None`` for a release or no version."""
    if not isinstance(version, str):
        return None
    match = _DEV_COMMIT.search(version.strip())
    return match.group(1).lower() if match else None


def _clean(version: object) -> str:
    return version.strip()[:_MAX_SHOWN] if isinstance(version, str) else ""


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat() if moment is not None else None


#: How long a build a heartbeat reported stays live: twice the modules' heartbeat
#: cadence (5 minutes), so one missed heartbeat keeps a running process listed and a
#: process gone for two cycles drops out.
LIVE_VERSION_WINDOW = timedelta(minutes=10)
#: Most senders kept per registration: a bound on the stored map, whatever the senders send.
_MAX_LIVE_SENDERS = 20
#: Longest sender id kept.
_MAX_SENDER = 100


@dataclass(frozen=True)
class LiveVersion:
    """One build a process of the module heartbeated inside :data:`LIVE_VERSION_WINDOW`."""

    version: str
    last_seen_at: datetime
    instance: str | None = None
    #: When a newer build replaced this one on a version-keyed entry (no ``instance_id``):
    #: kept inside the window only to tell a flip (it is seen again) from an upgrade.
    superseded_at: datetime | None = None

    @property
    def commit(self) -> str | None:
        return build_commit(self.version)

    def payload(self) -> dict[str, object]:
        return {
            "version": self.version,
            "commit": self.commit,
            "instance": self.instance,
            "last_seen_at": self.last_seen_at.isoformat(),
        }


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _seen(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return _aware(datetime.fromisoformat(value))
    except ValueError:
        return None


def _entries(stored: object, now: datetime) -> dict[str, LiveVersion]:
    """The stored senders still live at *now*, by sender key; anything that does not read is dropped."""
    if not isinstance(stored, dict):
        return {}
    now = _aware(now)
    live: dict[str, LiveVersion] = {}
    for key, entry in stored.items():
        if not isinstance(key, str) or not isinstance(entry, dict):
            continue
        version = _clean(entry.get("version"))
        seen = _seen(entry.get("last_seen_at"))
        if not version or seen is None or now - seen > LIVE_VERSION_WINDOW:
            continue
        instance = entry.get("instance")
        live[key] = LiveVersion(
            version,
            seen,
            instance if isinstance(instance, str) and instance else None,
            _seen(entry.get("superseded_at")),
        )
    return live


def live_versions(
    stored: object, now: datetime | None = None, *, include_superseded: bool = False
) -> list[LiveVersion]:
    """The builds live at *now*, one per version (the latest sighting), newest first.

    A superseded version-keyed entry is not live: a build replaced by a newer one is
    live again only once it is seen again after it.
    """
    by_version: dict[str, LiveVersion] = {}
    for entry in _entries(stored, now or datetime.now(UTC)).values():
        if entry.superseded_at is not None and not include_superseded:
            continue
        kept = by_version.get(entry.version)
        if kept is None or entry.last_seen_at > kept.last_seen_at:
            by_version[entry.version] = entry
    return sorted(by_version.values(), key=lambda e: (e.last_seen_at, e.version), reverse=True)


def version_live(stored: object, version: str | None, now: datetime | None = None) -> bool:
    """Whether *version* was heartbeated inside the window, by any process of the module.

    A superseded build counts: without instance ids, the first heartbeat of an older
    build seen again inside the window cannot be told from a second process still on
    it, so it is compared as a flip (see :func:`compared_version`).
    """
    wanted = _clean(version)
    return bool(wanted) and any(e.version == wanted for e in live_versions(stored, now, include_superseded=True))


def record_live_version(
    stored: object, version: str | None, now: datetime, *, instance: str | None = None
) -> dict[str, dict[str, str]]:
    """The map to store after a heartbeat reporting *version*: a new dict, stale senders pruned.

    Keyed by the sender's *instance* id when the module sends one (a restarted process
    replaces its own entry at once), else by the version (one entry per build). Without
    an instance id, a version not seen inside the window is an upgrade: the other
    version-keyed builds are marked superseded, so a single process moving from A to B
    is not mixed. A superseded build seen again after the newer one is live again: two
    processes alternating, which is what mixed means without instance ids.
    """
    live = _entries(stored, now)
    shown = _clean(version)
    sender = instance.strip()[:_MAX_SENDER] if isinstance(instance, str) and instance.strip() else None
    if shown:
        key = f"instance:{sender}" if sender else f"version:{shown}"
        if not sender and key not in live:
            live = {
                other: replace(entry, superseded_at=entry.superseded_at or _aware(now))
                if other.startswith("version:")
                else entry
                for other, entry in live.items()
            }
        live[key] = LiveVersion(shown, _aware(now), sender)
    newest = sorted(live.items(), key=lambda item: item[1].last_seen_at, reverse=True)[:_MAX_LIVE_SENDERS]
    return {
        key: {
            "version": entry.version,
            "last_seen_at": entry.last_seen_at.isoformat(),
            **({"instance": entry.instance} if entry.instance else {}),
            **({"superseded_at": entry.superseded_at.isoformat()} if entry.superseded_at else {}),
        }
        for key, entry in newest
    }


def compared_version(stored: object, previous: str | None, version: str | None, now: datetime) -> str | None:
    """The version a heartbeat is compared with for a restart and ``integration.version.changed``.

    *previous* (the last heartbeat's) unless *version* is already live from another
    process of the module: then the heartbeat is a flip between two running builds,
    not an upgrade, and is compared with itself (no change). Known limit without an
    ``instance_id``: a rollback to a build seen inside the window reads as a flip (no
    restart, no ``integration.version.changed``) and the module reads mixed until the
    newer build ages out of the window; a module that sends ``instance_id`` has neither.
    """
    if previous is not None and _clean(previous) != _clean(version) and version_live(stored, version, now):
        return version
    return previous


@dataclass(frozen=True)
class RegisteredVersion:
    """What a module's registration says of the build it runs."""

    platform_identifier: str
    version: str
    status: str
    registered_at: datetime | None
    last_heartbeat_at: datetime | None
    #: Every build heartbeated inside :data:`LIVE_VERSION_WINDOW`, newest first.
    live: tuple[LiveVersion, ...] = ()

    @property
    def commit(self) -> str | None:
        return build_commit(self.version)

    @property
    def mixed(self) -> bool:
        """Whether the module's processes run more than one build right now."""
        return len(self.live) > 1


def _row_version(row: PlatformRegistration, now: datetime | None = None) -> RegisteredVersion:
    return RegisteredVersion(
        platform_identifier=row.platform_identifier,
        version=_clean(row.platform_version),
        status=row.status,
        registered_at=row.registered_at,
        last_heartbeat_at=row.last_heartbeat_at or row.registered_at,
        live=tuple(live_versions(row.live_versions, now)),
    )


async def registered_modules(db: AsyncSession) -> list[dict[str, object]]:
    """Every module registration, the rows the Command Center chips read, oldest first.

    ``version`` is the string the chips show (the last heartbeat's), ``commit`` the one it
    names after ``-dev.`` (``None`` for a release build); ``versions_live`` every build a
    process heartbeated inside :data:`LIVE_VERSION_WINDOW` and ``mixed`` whether there are
    several (#4164).
    """
    rows = (await db.execute(select(PlatformRegistration).order_by(PlatformRegistration.created_at))).scalars().all()
    now = datetime.now(UTC)
    modules: list[dict[str, object]] = []
    for row in rows:
        registered = _row_version(row, now)
        modules.append(
            {
                # OpenAEV registered under its former identifier is one module (as the chips read it).
                "module": "openaev" if row.platform_identifier == "openbas" else row.platform_identifier,
                "title": row.platform_title,
                "version": registered.version,
                "commit": registered.commit,
                "status": row.status,
                "healthy": row.is_healthy(),
                "versions_live": [entry.payload() for entry in registered.live],
                "mixed": registered.mixed,
                "registered_at": _iso(registered.registered_at),
                "last_heartbeat_at": _iso(registered.last_heartbeat_at),
            }
        )
    return modules


async def registered_version_for_integration(
    db: AsyncSession, integration_id: uuid.UUID | str
) -> RegisteredVersion | None:
    """The registration that owns *integration_id*, active and most recently seen first; ``None`` when none does."""
    try:
        wanted = integration_id if isinstance(integration_id, uuid.UUID) else uuid.UUID(str(integration_id))
    except ValueError:
        return None
    row = (
        await db.execute(
            select(PlatformRegistration)
            .where(PlatformRegistration.integration_id == wanted)
            .order_by(
                case((PlatformRegistration.status == "active", 0), else_=1),
                PlatformRegistration.last_heartbeat_at.desc().nulls_last(),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    return _row_version(row) if row is not None else None


#: What a module provider is handed to read its registered version when its version tool runs.
RegisteredVersionFn = Callable[[], Awaitable[RegisteredVersion | None]]


def registered_version_reader(integration_id: str) -> RegisteredVersionFn:
    """A reader of the registration owning *integration_id*, on its own session, at call time.

    Read when the tool runs, not when it is built: a run outlives several heartbeats.
    A registration that cannot be read answers ``None``: the tool then says it has
    the live answer only.
    """

    async def _read() -> RegisteredVersion | None:
        from app.core.database import async_session

        try:
            async with async_session() as db:
                return await registered_version_for_integration(db, integration_id)
        except Exception as exc:
            logger.warning(
                "Could not read the registration of integration %s for its registered version: %s",
                integration_id,
                format_exception_message(exc),
            )
            return None

    return _read


def _same(registered: str, live: str) -> bool:
    return registered.strip().lstrip("vV") == live.strip().lstrip("vV")


def version_answer(
    module: str,
    live_answer: str,
    live_version: str,
    registered: RegisteredVersion | None,
    *,
    quote_live: bool = True,
) -> str:
    """*live_answer* (the module's own version read) with the version XTM One registered beside it.

    The registered version is the source of a build baseline; the live read is a
    fallback, labelled so. When both exist and differ, both are named and no
    direction is inferred from the live read. ``quote_live=False`` names the live
    value as "the live answer above" for a provider that quarantines it.
    """
    if registered is None or not registered.version:
        return (
            f"{live_answer}\n"
            f"Source: {module}'s own live answer. XTM One holds no registered version for this integration, "
            "so this live answer is the only source (a fallback, not the Command Center value).\n"
            + supported_range_line(module, live_version, quote=quote_live)
        )
    commit = f", commit {registered.commit}" if registered.commit else ""
    lines = [
        live_answer,
        f"Registered in XTM One (the version the CTEM Command Center shows; read this one for a build baseline): "
        f"{json.dumps(registered.version)}{commit}, registration {registered.status}, "
        f"last heartbeat {_iso(registered.last_heartbeat_at) or 'unknown'}.",
    ]
    if registered.mixed:
        builds = ", ".join(
            f"{json.dumps(entry.version)} (last seen {entry.last_seen_at.isoformat()})" for entry in registered.live
        )
        lines.append(
            f"Mixed builds: {module}'s processes heartbeated {len(registered.live)} builds in the last "
            f"{int(LIVE_VERSION_WINDOW.total_seconds() // 60)} minutes: {builds}. The registered version is "
            "the last heartbeat's, not every process's: a fix is carried only once a single build is live."
        )
    live = _clean(live_version)
    if not live:
        lines.append(f"{module} gave no live version: the registered version is the only source.")
    elif _same(registered.version, live):
        lines.append("The live answer above (a fallback) agrees with the registered version.")
    else:
        lines.append(
            f"The two sources disagree: registered {json.dumps(registered.version)}, "
            f"{module}'s live answer {json.dumps(live) if quote_live else 'above'} (a fallback). "
            "Judge which build runs on the registered "
            "version; the live answer alone tells no upgrade or downgrade."
        )
    lines.append(supported_range_line(module, registered.version))
    return "\n".join(lines)
