# SPDX-License-Identifier: Apache-2.0

"""The MCP clients a person authorized, and the end of one client's access.

An authorization at ``/mcp/oauth`` lives in Redis as a refresh token stored
under its hash. This module keeps, beside it and per person:

* **grants**: one entry per authorization (a *grant*: the tokens that descend
  from one consent), rewritten at each refresh, which is what the person's list
  reads. A refresh token stored before this index existed joins it at its next
  refresh;
* **used**: when each client last presented an accepted access token;
* **ended**: when the person ended a client's access. Every token of a grant
  given at or before that moment is refused, access tokens included, whether or
  not the index knew the grant. Authorizing the client again starts a new grant.

Three security options, off by default, end an access without the person's
click: :func:`grant_deadline`, :func:`ended_by_password_change` and
:func:`resource_missing` each read one.

All three hashes expire with the longest-lived token they describe, so they live
in the same store as the tokens and need no cleanup.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
from datetime import UTC, datetime
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.redis import redis_client
from app.core.security_options import security_option
from app.core.suite_products import PRODUCT_IDS
from app.core.utils import format_exception_message
from app.models.oauth_client import OAuthClient
from app.models.user import User
from app.services.mcp_oauth_clients import displayed_client_name, document_host, is_metadata_document_url
from app.services.oauth_client_registry import registered_by_hand

logger = logging.getLogger(__name__)

GRANTS_KEY: Final = "mcp_oauth_grants:{user_id}"
USED_KEY: Final = "mcp_oauth_used:{user_id}"
ENDED_KEY: Final = "mcp_oauth_ended:{user_id}"

#: How long the three hashes outlive their last write: longer than any refresh
#: token (30 days) and the access token minted with it (one hour).
RETENTION_SECONDS: Final = 31 * 86400

#: How long one authorization can be refreshed, where a limit applies. A
#: metadata-document client has no row to delete, so it always has one.
GRANT_LIMIT_DAYS: Final = 90

#: An accepted request waits this long at most for Redis before it is served.
_REDIS_TIMEOUT_SECONDS: Final = 1.0

#: The access token claim carrying the grant's start.
GRANTED_AT_CLAIM: Final = "granted_at"

#: The MCP endpoints that accept an access token of ``/mcp/oauth``, by path segment.
MCP_ENDPOINTS: Final[tuple[str, ...]] = ("user", "global", "xtm", *PRODUCT_IDS)

#: A ``resource`` that names no MCP endpoint of this platform.
UNKNOWN_ENDPOINT: Final = "unknown"


@dataclass(frozen=True)
class ClientGrant:
    """One authorization of one client, as its refresh token carries it."""

    grant_id: str
    client_name: str
    redirect_host: str

    @classmethod
    def new(cls, client_name: str | None, redirect_host: str | None) -> ClientGrant:
        return cls(uuid.uuid4().hex, displayed_client_name(client_name), redirect_host or "")

    @classmethod
    def of(cls, token_data: Mapping[str, Any]) -> ClientGrant | None:
        """The grant a stored refresh token names; ``None`` for one stored before grants were."""
        raw = token_data.get("grant")
        if not isinstance(raw, dict) or not all(isinstance(raw.get(f.name), str) for f in fields(cls)):
            return None
        return cls(**{f.name: raw[f.name] for f in fields(cls)})

    def as_dict(self) -> dict[str, str]:
        return asdict(self)


@dataclass(frozen=True)
class AuthorizedClient:
    """One client of a person's list, its live grants taken together."""

    client_id: str
    client_name: str
    #: The host its metadata document is served from; ``None`` for a registered client.
    client_host: str | None
    #: An administrator registered it by hand, so its name is not the client's own claim.
    registered_by_administrator: bool
    redirect_hosts: list[str]
    #: Path segments of :data:`MCP_ENDPOINTS` (or ``unknown``); ``None``: every endpoint.
    endpoints: list[str] | None
    authorized_at: datetime
    last_used_at: datetime


def endpoint_of(resource: str | None) -> str | None:
    """The MCP endpoint a ``resource`` names; ``None`` without one, which covers them all."""
    if not resource:
        return None
    base = f"{settings.base_url.rstrip('/')}/mcp/"
    segment = resource.rstrip("/").removeprefix(base)
    return segment if segment in MCP_ENDPOINTS else UNKNOWN_ENDPOINT


def grant_deadline(client_id: str, granted_at: float) -> float | None:
    """When a grant can no longer be refreshed, if ever.

    Always for a metadata-document client; for a registered one, by itself or by
    an administrator, only with the ``mcp_registered_client_access_limit`` option.
    """
    if is_metadata_document_url(client_id) or security_option("mcp_registered_client_access_limit"):
        return granted_at + GRANT_LIMIT_DAYS * 86400
    return None


def ended_by_password_change(granted_at: float | None, password_changed_at: datetime | None) -> bool:
    """Whether a password change ended a grant (``mcp_end_access_on_password_change``).

    A grant whose start is unknown is taken as given before the change.
    """
    if password_changed_at is None or not security_option("mcp_end_access_on_password_change"):
        return False
    return granted_at is None or granted_at <= password_changed_at.timestamp()


def resource_missing(resource: str | None) -> bool:
    """Whether a request must name the MCP server it is for and does not (``mcp_require_resource``)."""
    return not resource and bool(security_option("mcp_require_resource"))


async def _password_changed_at(db: AsyncSession, user_id: str) -> datetime | None:
    """Read only while a password change ends anything."""
    if not security_option("mcp_end_access_on_password_change"):
        return None
    return await db.scalar(select(User.password_changed_at).where(User.id == uuid.UUID(user_id)))


async def grant_refused(
    db: AsyncSession, user_id: str, client_id: str, *, resource: str | None, granted_at: float | None
) -> bool:
    """Whether the token endpoint gives a grant no further token."""
    return (
        resource_missing(resource)
        or ended_by_password_change(granted_at, await _password_changed_at(db, user_id))
        or await access_ended(user_id, client_id, granted_at)
    )


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def _number(value: Any) -> float | None:
    try:
        return float(_text(value)) if value is not None else None
    except ValueError:
        return None


async def record_grant(
    user_id: str,
    grant: ClientGrant,
    *,
    client_id: str,
    resource: str | None,
    granted_at: float,
    expires_at: float,
) -> None:
    """Write *grant* as its current refresh token leaves it, and drop the expired ones."""
    redis = await redis_client()
    key = GRANTS_KEY.format(user_id=user_id)
    now = time.time()
    expired = [
        field
        for field, raw in (await redis.hgetall(key)).items()
        if (_number(json.loads(_text(raw)).get("expires_at")) or 0) <= now
    ]
    if expired:
        await redis.hdel(key, *expired)
    entry = {
        **grant.as_dict(),
        "client_id": client_id,
        "resource": resource,
        "granted_at": granted_at,
        "renewed_at": now,
        "expires_at": expires_at,
    }
    await redis.hset(key, grant.grant_id, json.dumps(entry))
    await redis.expire(key, RETENTION_SECONDS)


async def forget_grant(user_id: str, grant: ClientGrant) -> None:
    """Take *grant* off the list: its client gave up its refresh token."""
    redis = await redis_client()
    await redis.hdel(GRANTS_KEY.format(user_id=user_id), grant.grant_id)


async def access_ended(user_id: str, client_id: str, granted_at: float | None) -> bool:
    """Whether the person ended this client's access since *granted_at*.

    A token whose start is unknown predates the record of it, so it predates
    any end too. Fails open: with Redis unreachable no refresh token can be read
    at all, and an access token lives an hour.
    """
    try:
        async with asyncio.timeout(_REDIS_TIMEOUT_SECONDS):
            redis = await redis_client()
            ended_at = _number(await redis.hget(ENDED_KEY.format(user_id=user_id), client_id))
    except Exception as exc:
        logger.warning("Could not read whether an MCP client's access was ended: %s", format_exception_message(exc))
        return False
    return ended_at is not None and (granted_at is None or granted_at <= ended_at)


async def record_use(user_id: str, client_id: str) -> None:
    """Note that *client_id* presented an accepted access token. Best effort."""
    key = USED_KEY.format(user_id=user_id)
    try:
        async with asyncio.timeout(_REDIS_TIMEOUT_SECONDS):
            redis = await redis_client()
            await redis.hset(key, client_id, str(time.time()))
            await redis.expire(key, RETENTION_SECONDS)
    except Exception as exc:
        logger.debug("Could not record the use of an MCP client: %s", format_exception_message(exc))


async def _live_grants(user_id: str) -> list[dict[str, Any]]:
    """The entries whose refresh token can still be used, whatever their client."""
    redis = await redis_client()
    entries = [json.loads(_text(raw)) for raw in (await redis.hgetall(GRANTS_KEY.format(user_id=user_id))).values()]
    ended = {
        _text(client_id): _number(at)
        for client_id, at in (await redis.hgetall(ENDED_KEY.format(user_id=user_id))).items()
    }
    now = time.time()
    return [
        entry
        for entry in entries
        if entry["expires_at"] > now and entry["granted_at"] > (ended.get(entry["client_id"]) or 0)
    ]


async def list_authorized_clients(db: AsyncSession, user_id: str) -> list[AuthorizedClient]:
    """The clients holding a live grant of this person, the last used first."""
    password_changed_at = await _password_changed_at(db, user_id)
    now = time.time()
    by_client: dict[str, list[dict[str, Any]]] = {}
    for entry in await _live_grants(user_id):
        deadline = grant_deadline(entry["client_id"], entry["granted_at"])
        # An option turned on since the last refresh already ended these.
        if (
            resource_missing(entry["resource"])
            or ended_by_password_change(entry["granted_at"], password_changed_at)
            or (deadline is not None and deadline <= now)
        ):
            continue
        by_client.setdefault(entry["client_id"], []).append(entry)
    if not by_client:
        return []

    # A registration an administrator removed refuses every refresh: not an access any more.
    registered = [client_id for client_id in by_client if not is_metadata_document_url(client_id)]
    kept = set(
        (await db.execute(select(OAuthClient.client_id).where(OAuthClient.client_id.in_(registered)))).scalars()
        if registered
        else ()
    )
    redis = await redis_client()
    used = {
        _text(client_id): _number(at) or 0
        for client_id, at in (await redis.hgetall(USED_KEY.format(user_id=user_id))).items()
    }

    clients = []
    for client_id, grants in by_client.items():
        from_document = is_metadata_document_url(client_id)
        if not from_document and client_id not in kept:
            continue
        latest = max(grants, key=lambda entry: entry["granted_at"])
        reached = {endpoint_of(entry["resource"]) for entry in grants}
        clients.append(
            AuthorizedClient(
                client_id=client_id,
                client_name=latest["client_name"],
                client_host=document_host(client_id) if from_document else None,
                registered_by_administrator=registered_by_hand(client_id),
                redirect_hosts=sorted({entry["redirect_host"] for entry in grants if entry["redirect_host"]}),
                endpoints=None if None in reached else sorted(name for name in reached if name),
                authorized_at=datetime.fromtimestamp(latest["granted_at"], UTC),
                last_used_at=datetime.fromtimestamp(
                    max(used.get(client_id, 0), *(entry["renewed_at"] for entry in grants)), UTC
                ),
            )
        )
    return sorted(clients, key=lambda client: client.last_used_at, reverse=True)


async def end_client_access(user_id: str, client_id: str) -> str | None:
    """Refuse every token *client_id* holds for this person, from now on.

    Returns the client's name, or ``None`` when it holds no live grant.
    """
    grants = [entry for entry in await _live_grants(user_id) if entry["client_id"] == client_id]
    if not grants:
        return None
    redis = await redis_client()
    key = ENDED_KEY.format(user_id=user_id)
    # The end first: from here on nothing the client holds is accepted.
    await redis.hset(key, client_id, str(time.time()))
    await redis.expire(key, RETENTION_SECONDS)
    await redis.hdel(GRANTS_KEY.format(user_id=user_id), *(entry["grant_id"] for entry in grants))
    return max(grants, key=lambda entry: entry["granted_at"])["client_name"]
