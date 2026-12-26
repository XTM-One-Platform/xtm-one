# SPDX-License-Identifier: Apache-2.0

"""XTM One's registration with the XTM Hub.

An administrator registers the platform from Administration > Filigran Experience: the XTM Hub page
``/redirect/register-xtmone`` (the Hub's own login and organization choice)
creates the registration and posts the platform token back to the window
that opened it, which sends it here. The token is stored only once the Hub
confirms it (``refreshPlatformRegistrationConnectivityStatus`` answers
``active``), encrypted, bound to that Hub and to this platform's id.

Every hour the heartbeat asks the Hub again, declaring the platform's
edition as its contract (``EE`` or ``CE``, as the manual registration does),
so the Hub follows a licence installed or removed after the registration.
``active`` keeps it registered, ``inactive`` or an unreachable Hub marks it
``lost_connectivity`` (kept, retried), ``not_found`` (the registration was
removed on the Hub) forgets it.
A platform id that changed since the registration (``PLATFORM_ID`` set later,
a restored or cloned database) marks it ``needs_reregistration`` and sends
nothing; the heartbeat and the manual check both look again, and once the id
matches again the Hub's answer decides. Every write is a compare-and-set on ``generation``, so a heartbeat
that started before a new registration never overwrites or deletes it.

A platform the XTM Platform deployed in a Hub trial is registered without an
administrator: the deployer hands ``auto_register()`` the platform token the
Hub issued for it, and XTM One calls the Hub's ``autoRegisterPlatform`` with
it (``XTM-Hub-Platform-Id`` / ``XTM-Hub-Platform-Token``) at
``XTM_HUB_DEFAULT_URL``, like OpenCTI's ``autoRegisterOpenCTI`` and OpenAEV's
``/api/xtmhub/auto-register``. The Hub knows the platform by the id the
deployer reported, so ``PLATFORM_ID`` must be that id.

In XTM One mode the registration also records who connected the platform (the
administrator of the session that registered it; nobody for the deployer's
automatic registration) and the name of the Hub organization it is linked to:
the Hub names it in every answer to the connectivity refresh, the latest name
is kept (an answer without one keeps the last known name), and a registration
is refreshed once right after it is stored (without ever downgrading it) so the name is there at once. Both
go with the row when it is forgotten. In Copilot mode nothing of this is read,
written or asked: the check is the legacy one.

In XTM One mode ``last_check_at`` is the last SUCCESSFUL check: only an ``active``
answer stamps it (a failed check leaves it, ``last_check_result`` keeps the latest
answer), and the same answer arms the connectivity-loss email again. When the Hub
then does not answer ``active`` and 24 hours have passed since that check, the
administrators get one email (``services/xtm_hub_connectivity_email.py``), from
the heartbeat or the manual check alike, once thanks to the armed flag. The
legacy Copilot check keeps stamping every check and sends nothing.

The Hub's answers go through ``xtm_hub_graphql()`` (bounded, redirect-free,
fixed error sentences); nothing here ever logs, audits or serves the token.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import async_session
from app.core.log_once import fingerprint, log_once
from app.core.redis import redis_client
from app.core.security import decrypt_value, encrypt_value
from app.core.utils import format_exception_message
from app.core.xtm_hub_key import PLATFORM_IDENTIFIER
from app.integrations.providers import xtm_hub as hub
from app.models.user import User
from app.models.xtm_hub_registration import (
    SINGLETON_ID,
    STATUS_LOST_CONNECTIVITY,
    STATUS_NEEDS_REREGISTRATION,
    STATUS_REGISTERED,
    XtmHubRegistration,
)
from app.services import xtm_hub_connectivity_email as connectivity_email

logger = logging.getLogger(__name__)

HEARTBEAT_INTERVAL_SECONDS = 3600
HEARTBEAT_LEASE_KEY = "xtm_hub:registration_heartbeat"
_SYSTEM_ACTOR = "xtm_hub_heartbeat"
_VERSION_CORE_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)")

REFRESH_MUTATION = """
mutation XtmOneRegistrationStatus($input: RefreshPlatformRegistrationConnectivityStatusInput!) {
  refreshPlatformRegistrationConnectivityStatus(input: $input) { status }
}
"""

#: What the check asks in XTM One mode: the status and the Hub organization's name.
REFRESH_MUTATION_WITH_ORGANIZATION = """
mutation XtmOneRegistrationStatus($input: RefreshPlatformRegistrationConnectivityStatusInput!) {
  refreshPlatformRegistrationConnectivityStatus(input: $input) { status organizationName }
}
"""

AUTO_REGISTER_MUTATION = """
mutation XtmOneAutoRegister($input: AutoRegisterPlatformInput) {
  autoRegisterPlatform(input: $input) { success }
}
"""

CheckResult = Literal["active", "inactive", "not_found", "unreachable", "refused"]
Contract = Literal["EE", "CE"]

#: The width of the two name columns (``connected_by_name``, ``hub_organization_name``).
_NAME_COLUMN_WIDTH = 255

#: Why a registration is not connected (``RegistrationView.not_connected_reason``).
REASON_PLATFORM_ID_CHANGED = "platform_id_changed"
REASON_CONNECTIVITY_LOST = "connectivity_lost"
_NOT_CONNECTED_REASONS = {
    STATUS_NEEDS_REREGISTRATION: REASON_PLATFORM_ID_CHANGED,
    STATUS_LOST_CONNECTIVITY: REASON_CONNECTIVITY_LOST,
}

_running: set[asyncio.Task] = set()


class RegistrationRefusedError(Exception):
    """A registration that was not stored; ``str()`` is safe to show an admin."""


@dataclass(frozen=True)
class RegistrationView:
    """What the API serves about the registration: never the token."""

    status: str
    hub_url: str | None
    registered_at: datetime | None
    last_check_at: datetime | None
    last_check_result: str | None
    # XTM One mode only (``None`` in Copilot mode): whether the Hub confirms the
    # registration, why not, who connected the platform and the Hub organization.
    connected: bool | None = None
    not_connected_reason: str | None = None
    connected_by_name: str | None = None
    connected_by_id: uuid.UUID | None = None
    hub_organization_name: str | None = None


UNREGISTERED = RegistrationView("unregistered", None, None, None, None)


@dataclass(frozen=True)
class HubAnswer:
    """What the Hub answered to a check: the result and, when it named one, the organization."""

    result: CheckResult | Literal["platform_changed"]
    organization_name: str | None = None


def registration_platform_version() -> str:
    """The ``x.y.z`` core of the application version, as the Hub requires.

    The Hub refuses anything but ``x.y.z`` (or ``x.y.z-ltsN``); a development
    build (``0.0.0-dev``, ``1.260513.0-dev.abc1234``) is sent as its core.
    """
    match = _VERSION_CORE_RE.match((settings.app_version or "").strip())
    if not match:
        return "0.0.0"
    return ".".join(str(int(part)) for part in match.groups())


def registration_hub_url(raw: object) -> str:
    """The Hub URL a registration may be bound to, ``""`` when refused.

    Absolute http(s) without credentials, query or fragment
    (``xtm_hub_base_url``), and HTTPS unless the Hub runs on this machine:
    the token travels to that address on every heartbeat.
    """
    return hub.xtm_hub_token_url(raw)


#: How long a reachability answer is reused: the status is read by every member
#: on every page, and a Hub that is down must not hold each read for the timeout.
REACHABILITY_TTL_SECONDS = 30
_reachability: dict[str, tuple[float, bool]] = {}
#: The probe in flight per address: concurrent reads share it instead of each
#: sending their own (bounded by the addresses, emptied as each probe ends).
_probing: dict[str, asyncio.Task[bool]] = {}


def forget_reachability(server_url: str | None = None) -> None:
    """Drop the kept reachability answer of *server_url* (every address when ``None``)."""
    if server_url is None:
        _reachability.clear()
        _probing.clear()
    else:
        _reachability.pop(server_url, None)


async def _probe_and_keep(server_url: str) -> bool:
    try:
        reachable = await hub.xtm_hub_is_reachable(server_url)
        _reachability[server_url] = (time.monotonic(), reachable)
        return reachable
    finally:
        _probing.pop(server_url, None)


async def hub_reachable(hub_url: str | None) -> bool | None:
    """Whether the backend reaches the Hub (``HEAD /health``); ``None`` in Copilot mode, where nothing is sent.

    Probes ``hub.xtm_hub_server_url(hub_url)`` (the default Hub when *hub_url*
    is ``None``): an address the guard refuses is not called and reads
    unreachable. The answer is kept for ``REACHABILITY_TTL_SECONDS`` per address,
    and reads that arrive while it is being asked share one probe; the address
    itself is never served.
    """
    if settings.is_copilot_like:
        return None
    server_url = hub.xtm_hub_server_url(hub_url)
    if not server_url:
        return False
    now = time.monotonic()
    cached = _reachability.get(server_url)
    if cached is not None and now - cached[0] < REACHABILITY_TTL_SECONDS:
        return cached[1]
    probe = _probing.get(server_url)
    if probe is None:
        probe = _probing[server_url] = asyncio.ensure_future(_probe_and_keep(server_url))
    # Shielded: a read that goes away does not cancel the probe the others wait on.
    return await asyncio.shield(probe)


async def registration_contract(db: AsyncSession) -> Contract:
    """The contract this platform declares to the Hub: ``EE`` in Enterprise Edition, else ``CE``.

    The edition the platform reports everywhere (``get_deployment_edition``),
    as the Settings card sends it to the Hub's register page.
    """
    from app.api.v1.platform import EDITION_ENTERPRISE, get_deployment_edition

    return "EE" if await get_deployment_edition(db) == EDITION_ENTERPRISE else "CE"


def _organization_name(answer: dict) -> str | None:
    """The Hub organization the answer names; ``None`` when it names none (blank, not a string)."""
    name = answer.get("organizationName")
    if not isinstance(name, str):
        return None
    return name.strip()[:_NAME_COLUMN_WIDTH] or None


async def check_registration(hub_url: str, platform_id: uuid.UUID, token: str, contract: Contract) -> HubAnswer:
    """What the Hub says about this platform's registration under *token*.

    *contract* is declared with it: the Hub records a move between ``CE`` and
    ``EE`` and keeps the contract of a trial as it is. In XTM One mode the
    Hub is also asked for the name of the organization the platform is linked to.
    The call goes to ``hub.xtm_hub_server_url(hub_url)`` (``XTM_HUB_API_URL`` when
    set); an address the guard refuses is not called and reads ``unreachable`` (a
    setting to fix, not an answer of the Hub: the registration is kept).
    """
    server_url = hub.xtm_hub_server_url(hub_url)
    if not server_url:
        return HubAnswer("unreachable")
    variables = {
        "input": {
            "platformId": str(platform_id),
            "token": token,
            "platformVersion": registration_platform_version(),
            "platformIdentifier": PLATFORM_IDENTIFIER,
            "platformContract": contract,
        }
    }
    data, err = await hub.xtm_hub_graphql(
        server_url,
        REFRESH_MUTATION_WITH_ORGANIZATION if settings.is_xtm_one else REFRESH_MUTATION,
        variables,
        "check the platform registration",
    )
    if hub.is_transient_error(err):
        return HubAnswer("unreachable")
    if err:
        return HubAnswer("refused")
    answer = (data or {}).get("refreshPlatformRegistrationConnectivityStatus")
    status = answer.get("status") if isinstance(answer, dict) else None
    if status in ("active", "inactive", "not_found"):
        return HubAnswer(status, _organization_name(answer))
    logger.warning("XTM Hub registration check: unexpected status %r", str(status)[:40])
    return HubAnswer("refused")


async def current_platform_id(db: AsyncSession) -> uuid.UUID:
    """This platform's id: the ``PlatformSettings`` row's (``PLATFORM_ID`` when set)."""
    from app.api.v1.platform_settings_helpers import get_platform_settings

    return (await get_platform_settings(db)).id


async def load_registration(db: AsyncSession) -> XtmHubRegistration | None:
    return await db.get(XtmHubRegistration, SINGLETON_ID)


def view_of(registration: XtmHubRegistration | None) -> RegistrationView:
    xtm_one = settings.is_xtm_one
    if registration is None:
        return replace(UNREGISTERED, connected=False) if xtm_one else UNREGISTERED
    view = RegistrationView(
        status=registration.status,
        hub_url=registration.hub_url,
        registered_at=registration.registered_at,
        last_check_at=registration.last_check_at,
        last_check_result=registration.last_check_result,
    )
    if not xtm_one:
        # Copilot mode: the new columns are never read.
        return view
    return replace(
        view,
        connected=registration.status == STATUS_REGISTERED,
        not_connected_reason=_NOT_CONNECTED_REASONS.get(registration.status),
        connected_by_name=registration.connected_by_name,
        connected_by_id=registration.connected_by_id,
        hub_organization_name=registration.hub_organization_name,
    )


async def register(
    db: AsyncSession, *, hub_url: str, token: str, connected_by: User | None = None
) -> XtmHubRegistration:
    """Verify *token* with the Hub, then store it; the caller audits and commits.

    *connected_by* is the administrator of the authenticated session, recorded
    as who connected the platform in XTM One mode; it never comes from the request.

    Raises ``RegistrationRefusedError`` (a sentence safe to show) when the Hub URL is
    refused or the Hub does not confirm an active registration; nothing is
    written then.
    """
    bound_url = registration_hub_url(hub_url)
    if not bound_url:
        raise RegistrationRefusedError("The XTM Hub URL must be an https URL (http only for a Hub on this machine).")
    platform_id = await current_platform_id(db)
    answer = await check_registration(bound_url, platform_id, token, await registration_contract(db))
    if answer.result == "unreachable":
        raise RegistrationRefusedError("The XTM Hub could not be reached. Retry shortly.")
    if answer.result != "active":
        raise RegistrationRefusedError(
            "The XTM Hub did not confirm this registration. Register again from the XTM Hub page."
        )
    return await _store_registration(
        db,
        hub_url=bound_url,
        platform_id=platform_id,
        token=token,
        connected_by=connected_by,
        organization_name=answer.organization_name,
    )


async def existing_users_count(db: AsyncSession) -> int:
    """The accounts the Hub counts for a new registration: every user, active or not, but the bootstrap admin.

    ``ADMIN_EMAIL`` is the account the deployer creates, not a person of the
    organization. The one place to leave out other non-human accounts.
    """
    count = await db.scalar(
        select(func.count()).select_from(User).where(func.lower(User.email) != settings.admin_email)
    )
    return int(count or 0)


async def auto_register_contract(db: AsyncSession) -> str:
    """The contract an automatic registration declares: the Filigran licence's type, sent as is.

    As OpenCTI's ``autoRegisterOpenCTI``. Only the deployer of a Hub trial
    calls it, whose licence is a ``trial`` one; the Hub refuses a type it does
    not know (``standard``, ``lts``...). Without a valid licence, ``CE``.
    """
    from app.api.v1.platform_settings_helpers import get_platform_settings
    from app.services.xtm_license import resolve_xtm_license

    info = resolve_xtm_license(await get_platform_settings(db))
    return info.license_type if info.license_validated else "CE"


async def auto_register(db: AsyncSession, *, token: str) -> XtmHubRegistration:
    """Register this platform with ``XTM_HUB_DEFAULT_URL`` under the Hub's *token*; the caller audits and commits.

    Raises ``RegistrationRefusedError`` (a sentence safe to show) when the
    default Hub URL cannot carry a token, the Hub cannot be reached or does
    not accept the registration; nothing is written then. Once stored, the
    hourly heartbeat checks it like a manual registration.
    """
    from app.services.branding import get_cached_branding

    bound_url = registration_hub_url(settings.xtm_hub_default_url)
    if not bound_url:
        raise RegistrationRefusedError(
            "XTM_HUB_DEFAULT_URL must be an https URL (http only for an XTM Hub on this machine)."
        )
    server_url = hub.xtm_hub_server_url(bound_url)
    if not server_url:
        raise RegistrationRefusedError(
            "XTM_HUB_API_URL must be an https URL (http only for an XTM Hub on this machine)."
        )
    platform_id = await current_platform_id(db)
    variables = {
        "input": {
            "platform": {
                "id": str(platform_id),
                "url": settings.base_url,
                "title": get_cached_branding().name,
                "contract": await auto_register_contract(db),
                "version": registration_platform_version(),
            },
            "existing_users_count": await existing_users_count(db),
        }
    }
    data, err = await hub.xtm_hub_graphql(
        server_url,
        AUTO_REGISTER_MUTATION,
        variables,
        "register the platform automatically",
        platform_token=(str(platform_id), token),
    )
    if hub.is_transient_error(err):
        raise RegistrationRefusedError("The XTM Hub could not be reached. Retry shortly.")
    answer = (data or {}).get("autoRegisterPlatform")
    if err or not isinstance(answer, dict) or answer.get("success") is not True:
        raise RegistrationRefusedError(
            "The XTM Hub did not accept this registration: check the platform token and PLATFORM_ID."
        )
    return await _store_registration(db, hub_url=bound_url, platform_id=platform_id, token=token)


async def _store_registration(
    db: AsyncSession,
    *,
    hub_url: str,
    platform_id: uuid.UUID,
    token: str,
    connected_by: User | None = None,
    organization_name: str | None = None,
) -> XtmHubRegistration:
    """Store a registration the Hub just confirmed, replacing any other.

    In XTM One mode it records who connected the platform (*connected_by*, none
    for the deployer's automatic registration) and the organization the Hub
    named in its confirmation (*organization_name*, none when it named none or
    the confirmation was not a check): the name of a registration it replaces is
    never kept.
    """
    now = datetime.now(UTC)
    values = {
        "hub_url": hub_url,
        "platform_id": platform_id,
        "token_enc": encrypt_value(token),
        "status": STATUS_REGISTERED,
        "registered_at": now,
        "last_check_at": now,
        "last_check_result": "active",
    }
    if settings.is_xtm_one:
        # A new registration starts armed, with a fresh clock (``last_check_at`` above).
        values["xtm_hub_should_send_connectivity_email"] = True
        values["connected_by_id"] = None
        values["connected_by_name"] = None
        if connected_by is not None:
            values["connected_by_id"] = connected_by.id
            values["connected_by_name"] = _connected_by_name(connected_by)
        values["hub_organization_name"] = organization_name
    # One atomic upsert: two registrations at once each get their own
    # generation (the row lock orders them), so a heartbeat that snapshotted
    # one can never match, and overwrite or delete, the other.
    statement = pg_insert(XtmHubRegistration).values(id=SINGLETON_ID, generation=1, **values)
    statement = statement.on_conflict_do_update(
        index_elements=[XtmHubRegistration.id],
        set_={
            **{key: statement.excluded[key] for key in values},
            "generation": XtmHubRegistration.generation + 1,
        },
    )
    await db.execute(statement)
    registration = await db.get(XtmHubRegistration, SINGLETON_ID, populate_existing=True)
    if registration is None:  # pragma: no cover - the upsert just wrote it
        raise RuntimeError("the XTM Hub registration was not stored")
    return registration


async def forget(db: AsyncSession) -> bool:
    """Drop the local registration; the caller audits and commits. Whether there was one."""
    result = await db.execute(delete(XtmHubRegistration).where(XtmHubRegistration.id == SINGLETON_ID))
    return bool(result.rowcount)


def status_after(result: CheckResult) -> str | None:
    """The status a check result leads to; ``None`` = forget the registration."""
    if result == "active":
        return STATUS_REGISTERED
    if result == "not_found":
        return None
    return STATUS_LOST_CONNECTIVITY


def _connected_by_name(user: User) -> str | None:
    """The name stored for who connected the platform: the full name, else the email, bounded; ``None`` when blank."""
    name = (user.full_name or "").strip() or (user.email or "").strip()
    return name[:_NAME_COLUMN_WIDTH] or None


async def refresh_after_registration(db: AsyncSession) -> None:
    """Ask the Hub once more right after a registration is stored, only to fill in its organization name.

    XTM One mode only (Copilot mode stores no organization). Unlike
    ``check_now()`` it never changes the status or forgets the registration the
    Hub confirmed a moment ago: a transient failure, an inactive or a
    ``not_found`` answer leaves it as it is (the hourly heartbeat judges it), and
    only an ``active`` answer that names an organization is written. The caller
    has committed the registration and commits after.
    """
    if settings.is_copilot_like:
        return
    registration = await load_registration(db)
    if registration is None:
        return
    snapshot = _Snapshot.of(registration)
    platform_id = await current_platform_id(db)
    contract = await registration_contract(db)
    await db.commit()
    answer = await _check_snapshot(snapshot, platform_id, contract)
    if answer.result == "active" and answer.organization_name:
        await db.execute(
            update(XtmHubRegistration)
            .where(XtmHubRegistration.generation == snapshot.generation)
            .values(hub_organization_name=answer.organization_name)
        )


async def refresh_after_registration_in_background() -> None:
    """``refresh_after_registration()`` in its own session, for a task that runs after the response.

    Only the deployer's automatic registration needs it: the Hub's answer to
    ``autoRegisterPlatform`` names no organization, and a manual registration
    already stores the name from its own confirmation. The registration is
    stored and committed: a failure here is logged and the name is filled in
    by the next check, never an error for the caller.
    """
    try:
        async with async_session() as db:
            await refresh_after_registration(db)
            await db.commit()
    except Exception as exc:
        logger.warning("XTM Hub registration: the organization refresh failed: %s", format_exception_message(exc))


async def check_now(db: AsyncSession) -> RegistrationView:
    """Ask the Hub now and record its answer (compare-and-set); the caller commits.

    Like the heartbeat, no transaction is open while the Hub answers: once
    the registration and the platform id are read, the read transaction is
    committed (the caller holds no pending write; the session does not
    expire on commit, so what it loaded stays readable) and the answer is
    recorded in a new one.
    """
    registration = await load_registration(db)
    if registration is None:
        # Nothing to check, but the admin just asked: the next status read asks the Hub again.
        forget_reachability(hub.xtm_hub_server_url(None))
        return UNREGISTERED
    snapshot = _Snapshot.of(registration)
    platform_id = await current_platform_id(db)
    contract = await registration_contract(db)
    await db.commit()
    answer = await _check_snapshot(snapshot, platform_id, contract)
    # The admin just asked: the next status read asks the Hub again.
    forget_reachability(hub.xtm_hub_server_url(snapshot.hub_url))
    # A miss means a newer registration replaced this one: show it as it is.
    _, _, notice = await _apply(db, snapshot, answer)
    if notice is not None:
        # The claim is committed before the email goes, and the email leaves in
        # the background: SMTP's timeout must never hold the page.
        await db.commit()
        _run_in_background(connectivity_email.deliver(notice), "xtm-hub-connectivity-email")
    return view_of(await db.get(XtmHubRegistration, SINGLETON_ID, populate_existing=True))


@dataclass(frozen=True)
class _Snapshot:
    generation: int
    hub_url: str
    platform_id: uuid.UUID
    token_enc: str
    status: str

    @classmethod
    def of(cls, registration: XtmHubRegistration) -> _Snapshot:
        return cls(
            registration.generation,
            registration.hub_url,
            registration.platform_id,
            registration.token_enc,
            registration.status,
        )


async def _check_snapshot(snapshot: _Snapshot, platform_id: uuid.UUID, contract: Contract) -> HubAnswer:
    """The Hub's answer for *snapshot*, read with no database access.

    *platform_id* is this platform's current id: a registration made for
    another one sends nothing. *contract* is the one it declares.
    """
    if snapshot.platform_id != platform_id:
        return HubAnswer("platform_changed")
    if not registration_hub_url(snapshot.hub_url):
        return HubAnswer("refused")
    try:
        token = decrypt_value(snapshot.token_enc)
    except Exception as exc:  # pragma: no cover - a corrupted ciphertext
        logger.warning("XTM Hub registration token unreadable: %s", format_exception_message(exc))
        return HubAnswer("refused")
    return await check_registration(snapshot.hub_url, snapshot.platform_id, token, contract)


async def _apply(
    db: AsyncSession, snapshot: _Snapshot, answer: HubAnswer
) -> tuple[bool, str | None, connectivity_email.Notice | None]:
    """Record *answer* unless a newer registration replaced *snapshot*.

    ``(applied, new_status, notice)``; ``new_status`` ``None`` = forgotten. When a
    newer registration replaced the snapshot nothing is written: ``applied`` is
    False and the status is not this check's to report. In XTM One mode only an
    ``active`` answer stamps ``last_check_at`` and arms the connectivity-loss
    email again; a result that leaves the registration ``lost_connectivity``
    may claim that email (``notice``: the caller commits, then delivers it).
    """
    current = XtmHubRegistration.generation == snapshot.generation
    now = datetime.now(UTC)
    outcome = answer.result
    xtm_one = settings.is_xtm_one
    if outcome == "platform_changed":
        new_status: str | None = STATUS_NEEDS_REREGISTRATION
    else:
        new_status = status_after(outcome)
    notice = None
    if new_status is None:
        # The Hub forgot the registration: the row goes with who connected and the organization.
        result = await db.execute(delete(XtmHubRegistration).where(current))
    else:
        values: dict[str, object] = {
            "status": new_status,
            "last_check_result": outcome if outcome != "platform_changed" else None,
        }
        if not xtm_one or outcome == "active":
            # XTM One mode: the last SUCCESSFUL check; Copilot mode: every check, as before.
            values["last_check_at"] = now
        if xtm_one and outcome == "active":
            values["xtm_hub_should_send_connectivity_email"] = True
        # The organization the Hub names now replaces the stored one; an answer
        # that names none (or no answer at all) keeps the last known name.
        if xtm_one and outcome == "active" and answer.organization_name:
            values["hub_organization_name"] = answer.organization_name
        result = await db.execute(update(XtmHubRegistration).where(current).values(**values))
        if result.rowcount and new_status == STATUS_LOST_CONNECTIVITY and connectivity_email.email_wanted():
            notice = await connectivity_email.claim(db, snapshot.generation, now)
    return bool(result.rowcount), new_status, notice


async def heartbeat_if_due() -> bool:
    """Start the hourly heartbeat when this process takes the lease; whether it did.

    The check runs in the background: the scheduler tick must never wait on
    the Hub. A Redis failure skips this tick (the next one asks again).
    """
    try:
        redis = await redis_client()
        if not await redis.set(HEARTBEAT_LEASE_KEY, "1", nx=True, ex=HEARTBEAT_INTERVAL_SECONDS):
            return False
    except Exception as exc:
        logger.debug("XTM Hub heartbeat lease not taken: %s", format_exception_message(exc))
        return False
    task = asyncio.create_task(_heartbeat_logged(), name="xtm-hub-registration-heartbeat")
    _running.add(task)
    task.add_done_callback(_running.discard)
    return True


def _run_in_background(coroutine, name: str) -> None:
    """Run *coroutine* as a task the module keeps a reference to until it ends."""
    task = asyncio.create_task(coroutine, name=name)
    _running.add(task)
    task.add_done_callback(_running.discard)


async def _heartbeat_logged() -> None:
    try:
        await heartbeat()
    except Exception as exc:
        logger.error("XTM Hub registration heartbeat error: %s", format_exception_message(exc), exc_info=True)


async def heartbeat() -> str | None:
    """One heartbeat: check the registration and record the answer; the status it left, if any."""
    async with async_session() as db:
        registration = await load_registration(db)
        if registration is None:
            return None
        snapshot = _Snapshot.of(registration)
        platform_id = await current_platform_id(db)
        contract = await registration_contract(db)
        # Everything the check needs is read: the session holds no
        # transaction across the network call.
        await db.rollback()
        answer = await _check_snapshot(snapshot, platform_id, contract)
        if answer.result == "unreachable":
            await log_once(
                logger,
                logging.WARNING,
                f"xtm_hub:heartbeat_unreachable:{fingerprint(snapshot.hub_url)}",
                "The XTM Hub at %s could not be reached to check this platform's registration.",
                snapshot.hub_url,
                interval=6 * HEARTBEAT_INTERVAL_SECONDS,
            )
        applied, new_status, notice = await _apply(db, snapshot, answer)
        if not applied:
            # A newer registration replaced the one checked: nothing was
            # written, so there is no transition to audit; report the row as
            # it now is.
            await db.commit()
            current = await load_registration(db)
            return current.status if current is not None else None
        if new_status != snapshot.status:
            await _audit_transition(db, snapshot, new_status, answer.result)
        await db.commit()
    if notice is not None:
        # The claim is committed: the email never fails the heartbeat (``deliver`` raises nothing).
        await connectivity_email.deliver(notice)
    return new_status


async def _audit_transition(db: AsyncSession, snapshot: _Snapshot, new_status: str | None, outcome: str) -> None:
    from app.services.audit import log_system_audit

    anchor = (
        await db.execute(select(User.id).where(User.role == "admin").order_by(User.created_at, User.id).limit(1))
    ).scalar_one_or_none()
    if anchor is None:
        return
    if new_status is None:
        summary = "The XTM Hub no longer knows this platform's registration: forgot it locally"
    else:
        summary = f"XTM Hub registration is now {new_status.replace('_', ' ')}"
    await log_system_audit(
        db,
        actor=_SYSTEM_ACTOR,
        anchor_user_id=anchor,
        action="update" if new_status else "delete",
        entity_type="xtm_hub_registration",
        entity_name="XTM Hub registration",
        summary=summary,
        details={"previous_status": snapshot.status, "status": new_status, "hub_answer": outcome},
    )
