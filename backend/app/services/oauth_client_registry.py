# SPDX-License-Identifier: Apache-2.0

"""The registered clients of the platform authorization server, for an administrator.

``mcp_oauth_clients`` holds three kinds of client (:func:`client_kind`), and only
one of them may be removed on its own: the clients that registered themselves
(``POST /mcp/oauth/register``). An A2A partner credential goes with its
integration, a product's sign-in client with its platform registration.
:func:`self_registered` is the one filter that says which rows those are; the
cap on dynamic registration (``api/v1/mcp_oauth.py``) evicts through it too.

A client named by a metadata document (``services/mcp_oauth_clients.py``) has no
row here, so it is neither listed nor removed.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import and_, func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.core.json_sql import when_json_parseable
from app.core.url_identity import redact_url
from app.models.audit_log import AuditLog
from app.models.oauth_client import OAuthClient
from app.models.user import User
from app.services.audit import log_audit
from app.services.platform_sign_in_clients import PLATFORM_CLIENT_PREFIX

SELF_REGISTERED = "self_registered"
A2A_PARTNER = "a2a_partner"
PRODUCT_SIGN_IN = "product_sign_in"

#: Clients one removal names at most.
MAX_REMOVED = 100

#: What an answer shows of one registration: nothing bounds what a client declares.
_MAX_TEXT = 300
_MAX_REDIRECT_URIS = 10

#: What removes the kinds this module does not.
_REMOVED_WITH = {
    A2A_PARTNER: "an A2A partner credential, removed with its integration",
    PRODUCT_SIGN_IN: "a product's sign-in client, removed when the product is unregistered",
}


class ClientRemovalError(ValueError):
    """A removal refused as a whole: nothing was removed."""


def self_registered() -> ColumnElement[bool]:
    """The rows a client made itself, by dynamic registration."""
    return and_(OAuthClient.a2a_integration_id.is_(None), ~OAuthClient.client_id.startswith(PLATFORM_CLIENT_PREFIX))


def client_kind(client: OAuthClient) -> str:
    """The kind of *client*: :func:`self_registered`, read on a loaded row."""
    if client.a2a_integration_id is not None:
        return A2A_PARTNER
    return PRODUCT_SIGN_IN if client.client_id.startswith(PLATFORM_CLIENT_PREFIX) else SELF_REGISTERED


def _text(value: str | None) -> str | None:
    return value if value is None or len(value) <= _MAX_TEXT else f"{value[:_MAX_TEXT]}..."


def _describe(client: OAuthClient, authorization: dict[str, Any] | None) -> dict[str, Any]:
    """The registration as an answer and an audit entry carry it: never the secret's hash."""
    uris = client.redirect_uris or []
    described: dict[str, Any] = {
        "client_id": client.client_id,
        "client_name": _text(client.client_name),
        # A declared URL may carry credentials or a token in its query.
        "client_uri": _text(redact_url(client.client_uri)) if client.client_uri else None,
        "redirect_uris": [_text(redact_url(uri)) for uri in uris[:_MAX_REDIRECT_URIS]],
        "kind": client_kind(client),
        "created_at": client.created_at.isoformat(),
        "last_authorization": authorization,
    }
    if len(uris) > _MAX_REDIRECT_URIS:
        described["redirect_uris_total"] = len(uris)
    return described


async def _last_authorizations(db: AsyncSession, client_ids: list[str]) -> dict[str, dict[str, Any]]:
    """The newest authorization the audit log holds per client: when, and by whom."""
    if not client_ids:
        return {}
    recorded = (
        select(
            when_json_parseable(AuditLog.details, AuditLog.details["client_id"].as_string(), otherwise=None).label(
                "client_id"
            ),
            AuditLog.created_at,
            AuditLog.user_email,
        )
        # Written into the SQL, never bound: the predicate of ``ix_audit_logs_sign_ins``.
        .where(
            AuditLog.action == literal("login", literal_execute=True),
            AuditLog.entity_type == literal("user", literal_execute=True),
        )
        .subquery()
    )
    rows = await db.execute(
        select(recorded.c.client_id, recorded.c.created_at, recorded.c.user_email)
        .where(recorded.c.client_id.in_(client_ids))
        .distinct(recorded.c.client_id)
        .order_by(recorded.c.client_id, recorded.c.created_at.desc())
    )
    return {client_id: {"at": at.isoformat(), "user_email": email} for client_id, at, email in rows}


async def _described(db: AsyncSession, clients: list[OAuthClient]) -> list[dict[str, Any]]:
    authorizations = await _last_authorizations(db, [client.client_id for client in clients])
    return [_describe(client, authorizations.get(client.client_id)) for client in clients]


async def list_clients(
    db: AsyncSession,
    *,
    name: str = "",
    client_id: str = "",
    created_from: datetime | None = None,
    created_before: datetime | None = None,
    limit: int,
    offset: int,
) -> tuple[int, list[dict[str, Any]]]:
    """How many registered clients match, and one page of them, the newest first."""
    filters: list[ColumnElement[bool]] = []
    if name:
        filters.append(OAuthClient.client_name.icontains(name, autoescape=True))
    if client_id:
        filters.append(OAuthClient.client_id.icontains(client_id, autoescape=True))
    if created_from is not None:
        filters.append(OAuthClient.created_at >= created_from)
    if created_before is not None:
        filters.append(OAuthClient.created_at < created_before)
    total = await db.scalar(select(func.count()).select_from(OAuthClient).where(*filters)) or 0
    clients = (
        await db.execute(
            select(OAuthClient)
            .where(*filters)
            .order_by(OAuthClient.created_at.desc(), OAuthClient.id)
            .limit(limit)
            .offset(offset)
        )
    ).scalars()
    return total, await _described(db, list(clients))


async def remove_clients(db: AsyncSession, client_ids: list[str], *, user: User, dry_run: bool) -> list[dict[str, Any]]:
    """Remove self-registered clients by id, each audited; the registrations removed.

    All or nothing: an unknown id, or a client of another kind, refuses the whole
    list (:class:`ClientRemovalError`). With *dry_run* the same checks run and
    nothing is written. The caller commits.
    """
    wanted = list(dict.fromkeys(client_ids))
    if not 1 <= len(wanted) <= MAX_REMOVED:
        raise ClientRemovalError(f"name 1 to {MAX_REMOVED} client ids")
    query = select(OAuthClient).where(OAuthClient.client_id.in_(wanted)).order_by(OAuthClient.id)
    clients = list((await db.execute(query if dry_run else query.with_for_update())).scalars())
    kinds = {client.client_id: client_kind(client) for client in clients}
    refused = [f"{client_id} is not a registered client" for client_id in wanted if client_id not in kinds]
    refused += [f"{client_id} is {_REMOVED_WITH[kind]}" for client_id, kind in kinds.items() if kind in _REMOVED_WITH]
    if refused:
        raise ClientRemovalError("; ".join(refused))
    described = await _described(db, clients)
    if not dry_run:
        for client, registration in zip(clients, described, strict=True):
            await log_audit(
                db,
                user=user,
                action="delete",
                entity_type="mcp_oauth_client",
                entity_id=client.id,
                entity_name=client.client_name or client.client_id,
                summary=f"Removed the self-registered MCP client {client.client_id}",
                details=registration,
            )
            await db.delete(client)
        await db.flush()
    return described
