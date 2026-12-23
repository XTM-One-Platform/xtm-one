# SPDX-License-Identifier: Apache-2.0

"""Sign-in handoffs: one designated person signs an integration in (#6106).

An integration's owner, or an administrator, names one user to run its OAuth
sign-in with their own account (``request_handoff``). The pending row is that
user's only access to the integration: :func:`signer_handoff` lets
``GET /integrations/{id}``, ``/authorize`` and the OAuth callback serve them
the integration's name and its Connect action; every other route reads the
integration through the visibility filter, which the handoff does not widen,
so its tools, configuration, credentials, bindings and sharing stay refused.

The sign-in that succeeds as that user (:func:`complete_on_sign_in`, called
by the callback before its commit) deletes the row in the same transaction,
records the signer as the holder of the stored token
(``oauth_token_owner_id``), audits it and notifies the requester; the caller
then raises ``integration.connected`` (:func:`publish_connected`). A cancel,
a replacing request and the expiry (:func:`expire_due_handoffs`, the
autonomous tick) delete the row and notify too. Nothing here ever carries a
credential. Contract: ``dev-docs/integration-sign-in-handoff.md``.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.models.integration_sign_in_handoff import IntegrationSignInHandoff
from app.models.user import User

logger = logging.getLogger(__name__)

#: The default life of a handoff, and its bounds (days).
DEFAULT_EXPIRY_DAYS = 7
MAX_EXPIRY_DAYS = 30
MESSAGE_MAX_CHARS = 1000
NOTIFICATION_SOURCE = "integration_sign_in_handoff"
SOURCE_LABEL = "Integrations"
INTEGRATION_CONNECTED_EVENT = "integration.connected"


class HandoffRefusedError(ValueError):
    """A request the rules refuse; its message is safe to show."""


@dataclass(frozen=True)
class ConnectedSignIn:
    """What :func:`publish_connected` raises once the sign-in is committed."""

    integration_id: str
    integration_name: str
    provider: str
    signer_user_id: str
    requested_by_user_id: str
    requested_by_agent_id: str | None


def _uuid(value: Any) -> uuid.UUID | None:
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


def may_request(actor: Any, integration: Any) -> bool:
    """Whether *actor* may hand *integration*'s sign-in to someone: its owner or an administrator."""
    if actor is None:
        return False
    if getattr(actor, "role", None) == "admin" or getattr(actor, "is_admin", False) is True:
        return True
    owner = _uuid(getattr(integration, "user_id", None))
    return owner is not None and owner == _uuid(getattr(actor, "id", None))


def expiry_days(value: Any) -> int:
    """The life of a request in days: the default when not given, refused outside 1..30."""
    if value in (None, ""):
        return DEFAULT_EXPIRY_DAYS
    try:
        days = int(value)
    except (TypeError, ValueError) as exc:
        raise HandoffRefusedError("expires_in_days must be a whole number of days") from exc
    if not 1 <= days <= MAX_EXPIRY_DAYS:
        raise HandoffRefusedError(f"expires_in_days must be between 1 and {MAX_EXPIRY_DAYS}")
    return days


def _clean_message(message: Any) -> str | None:
    text = str(message or "").strip()
    if len(text) > MESSAGE_MAX_CHARS:
        raise HandoffRefusedError(f"the message is limited to {MESSAGE_MAX_CHARS} characters")
    return text or None


async def pending_handoff(db: AsyncSession, integration_id: Any) -> IntegrationSignInHandoff | None:
    """The pending, unexpired handoff of an integration, if any."""
    iid = _uuid(integration_id)
    if iid is None:
        return None
    row = (
        await db.execute(select(IntegrationSignInHandoff).where(IntegrationSignInHandoff.integration_id == iid))
    ).scalar_one_or_none()
    if row is None or _expired(row):
        return None
    return row


async def signer_handoff(db: AsyncSession, user_id: Any, integration_id: Any) -> IntegrationSignInHandoff | None:
    """The handoff that makes *user_id* the designated signer of *integration_id*, if any.

    Every OAuth callback asks it, so a row that carries no signer is read as no handoff.
    """
    row = await pending_handoff(db, integration_id)
    uid = _uuid(user_id)
    if row is None or uid is None or getattr(row, "signer_user_id", None) != uid:
        return None
    return row


def _expired(row: Any, now: datetime | None = None) -> bool:
    expires = getattr(row, "expires_at", None)
    if expires is None:
        return False
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    return expires <= (now or datetime.now(UTC))


async def describe(db: AsyncSession, integration_id: Any, viewer_id: Any) -> dict | None:
    """The pending handoff as the integration page and ``get_integration`` show it, or ``None``."""
    row = await pending_handoff(db, integration_id)
    if row is None:
        return None
    names = await _names(db, row.signer_user_id, row.requested_by_user_id)
    return _described(row, names, viewer_id)


async def describe_many(db: AsyncSession, integration_ids: Any, viewer_id: Any) -> dict[str, dict[str, Any]]:
    """The pending handoffs of several integrations in two queries, keyed by integration id.

    The integrations list carries them for the rows its reader manages, so the
    Overview card shows the pending request the page reads from that list.
    """
    ids = [i for i in (_uuid(x) for x in integration_ids) if i is not None]
    if not ids:
        return {}
    rows = [
        row
        for row in (
            await db.execute(select(IntegrationSignInHandoff).where(IntegrationSignInHandoff.integration_id.in_(ids)))
        ).scalars()
        if not _expired(row)
    ]
    if not rows:
        return {}
    people = {u for row in rows for u in (row.signer_user_id, row.requested_by_user_id)}
    names = await _names(db, *people)
    return {str(row.integration_id): _described(row, names, viewer_id) for row in rows}


def shown_to_viewer(entry: dict[str, Any] | None, *, manages: bool) -> dict[str, Any] | None:
    """The described handoff a reader of the integration row is shown, or ``None``.

    Its managers (owner, manage share, administrator) see it, and so does its
    designated signer when they can already read the row (a company-managed
    integration, a read-only share): the request card and Connect sit there.
    """
    if entry is None or not (manages or entry.get("is_viewer_signer")):
        return None
    return entry


def _described(row: Any, names: dict[uuid.UUID, str], viewer_id: Any) -> dict[str, Any]:
    return {
        "signer_user_id": str(row.signer_user_id),
        "signer_name": names.get(row.signer_user_id),
        "requested_by_user_id": str(row.requested_by_user_id),
        "requested_by_name": names.get(row.requested_by_user_id),
        "message": row.message,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "expires_at": row.expires_at.isoformat() if row.expires_at else None,
        "is_viewer_signer": _uuid(viewer_id) == row.signer_user_id,
    }


async def _names(db: AsyncSession, *user_ids: Any) -> dict[uuid.UUID, str]:
    ids = [u for u in (_uuid(x) for x in user_ids) if u is not None]
    if not ids:
        return {}
    rows = (await db.execute(select(User.id, User.full_name, User.email).where(User.id.in_(ids)))).all()
    return {r[0]: (r[1] or r[2] or str(r[0])) for r in rows}


async def _audit(db: AsyncSession, actor: Any, integration: Any, summary: str, details: dict) -> None:
    from app.services.audit import log_audit

    if actor is None:
        return
    await log_audit(
        db,
        user=actor,
        action="update",
        entity_type="integration",
        entity_id=integration.id,
        entity_name=getattr(integration, "name", None),
        summary=summary,
        details={"sign_in_handoff": True, **details},
    )


async def _notify(
    db: AsyncSession, user_id: Any, *, title: str, summary: str, integration: Any, kind: str, path: str | None = None
) -> None:
    """One bell entry, opening *path* (the integration's page by default)."""
    from app.services.notify import notify_web_user

    try:
        await notify_web_user(
            db,
            str(user_id),
            title=title,
            summary=summary,
            source_label=SOURCE_LABEL,
            extra_data={
                "notification_source": NOTIFICATION_SOURCE,
                "handoff_event": kind,
                "integration_id": str(integration.id),
                "path": path or f"/integrations/{integration.id}",
            },
        )
    except Exception as exc:  # a notice never fails the write
        logger.warning("Sign-in handoff notice (%s) not sent: %s", kind, format_exception_message(exc))


async def request_handoff(
    db: AsyncSession,
    *,
    integration: Any,
    actor: Any,
    signer: Any,
    message: Any = None,
    expires_in_days: Any = None,
    agent_id: Any = None,
) -> IntegrationSignInHandoff:
    """Hand *integration*'s sign-in to *signer* (flushed, the caller commits).

    A pending handoff is replaced (its signer is told it was withdrawn). The
    signer is notified with the requester's message and a link to the
    integration. Refused (:class:`HandoffRefusedError`) for a caller who is
    neither the owner nor an administrator, an integration that does not
    sign in with OAuth, and a deactivated signer.
    """
    if not may_request(actor, integration):
        raise HandoffRefusedError("only the integration's owner or an administrator can hand its sign-in to someone")
    if getattr(integration, "auth_type", None) != "oauth":
        raise HandoffRefusedError("only an integration that signs in with OAuth can be handed to someone to sign in")
    if signer is None or getattr(signer, "is_active", True) is False:
        raise HandoffRefusedError("the person named has no active account on this platform")
    days = expiry_days(expires_in_days)
    text = _clean_message(message)
    previous = (
        await db.execute(
            select(IntegrationSignInHandoff).where(IntegrationSignInHandoff.integration_id == integration.id)
        )
    ).scalar_one_or_none()
    if previous is not None:
        await _withdraw(db, previous, integration, actor, reason="replaced")
    now = datetime.now(UTC)
    row = IntegrationSignInHandoff(
        id=uuid.uuid4(),
        integration_id=integration.id,
        signer_user_id=signer.id,
        requested_by_user_id=actor.id,
        requested_by_agent_id=_uuid(agent_id),
        message=text,
        created_at=now,
        expires_at=now + timedelta(days=days),
    )
    db.add(row)
    await db.flush()
    requester = getattr(actor, "full_name", None) or getattr(actor, "email", None) or "A colleague"
    name = getattr(integration, "name", None) or "an integration"
    summary = (
        f"{requester} asks you to sign in to '{name}' with your own account. Open the integration and "
        f"select Connect. You only get the sign-in: nothing else of the integration is shared with you, "
        f"and this access ends when you are signed in or in {days} day(s)."
    )
    if text:
        summary += f" Their message: {text}"
    await _notify(
        db, signer.id, title=f"Sign in to '{name}'", summary=summary, integration=integration, kind="requested"
    )
    await _audit(
        db,
        actor,
        integration,
        f"Asked {getattr(signer, 'email', None) or signer.id} to sign in to '{name}'",
        {"step": "requested", "signer_user_id": str(signer.id), "expires_at": row.expires_at.isoformat()},
    )
    return row


async def _withdraw(db: AsyncSession, row: Any, integration: Any, actor: Any, *, reason: str) -> None:
    name = getattr(integration, "name", None) or "an integration"
    await db.execute(delete(IntegrationSignInHandoff).where(IntegrationSignInHandoff.id == row.id))
    await _notify(
        db,
        row.signer_user_id,
        title=f"Sign-in to '{name}' no longer needed",
        summary=f"The request to sign in to '{name}' was {reason}; you no longer have access to it.",
        integration=integration,
        kind=reason,
        path="/integrations",
    )
    if reason != "replaced" and _uuid(getattr(actor, "id", None)) != row.requested_by_user_id:
        await _notify(
            db,
            row.requested_by_user_id,
            title=f"Sign-in request for '{name}' {reason}",
            summary=f"The request to sign in to '{name}' was {reason} before anyone signed in.",
            integration=integration,
            kind=reason,
        )
    await _audit(
        db,
        actor,
        integration,
        f"Sign-in request for '{name}' {reason}",
        {"step": reason, "signer_user_id": str(row.signer_user_id)},
    )


async def cancel_handoff(db: AsyncSession, *, integration: Any, actor: Any) -> bool:
    """Withdraw *integration*'s pending handoff (flushed); whether there was one."""
    if not may_request(actor, integration):
        raise HandoffRefusedError("only the integration's owner or an administrator can cancel its sign-in request")
    row = (
        await db.execute(
            select(IntegrationSignInHandoff).where(IntegrationSignInHandoff.integration_id == integration.id)
        )
    ).scalar_one_or_none()
    if row is None:
        return False
    await _withdraw(db, row, integration, actor, reason="cancelled")
    return True


async def complete_on_sign_in(db: AsyncSession, integration: Any, user_id: Any) -> ConnectedSignIn | None:
    """Close the handoff the sign-in of *user_id* answers (before the caller's commit).

    Only the designated signer completes it: anyone else's sign-in leaves it
    pending. The row is deleted in the caller's transaction, the stored token
    is recorded as the signer's (``oauth_token_owner_id``, when the signer is
    not the owner), the requester is notified and the connect is audited.
    """
    row = await signer_handoff(db, user_id, integration.id)
    if row is None:
        return None
    owner = _uuid(getattr(integration, "user_id", None))
    integration.oauth_token_owner_id = None if owner == row.signer_user_id else row.signer_user_id
    await db.execute(delete(IntegrationSignInHandoff).where(IntegrationSignInHandoff.id == row.id))
    signer = await db.get(User, row.signer_user_id)
    names = await _names(db, row.signer_user_id)
    name = getattr(integration, "name", None) or "an integration"
    who = names.get(row.signer_user_id, "The person you asked")
    await _notify(
        db,
        row.requested_by_user_id,
        title=f"'{name}' is signed in",
        summary=f"{who} signed in to '{name}'. Their sign-in access was removed.",
        integration=integration,
        kind="connected",
    )
    await _audit(
        db,
        signer,
        integration,
        f"Signed in to '{name}' as asked; the sign-in access was removed",
        {"step": "connected_and_revoked", "requested_by_user_id": str(row.requested_by_user_id)},
    )
    return ConnectedSignIn(
        integration_id=str(integration.id),
        integration_name=name,
        provider=str(getattr(integration, "provider", "") or ""),
        signer_user_id=str(row.signer_user_id),
        requested_by_user_id=str(row.requested_by_user_id),
        requested_by_agent_id=str(row.requested_by_agent_id) if row.requested_by_agent_id else None,
    )


def connected_data(done: ConnectedSignIn) -> dict:
    """The payload of ``integration.connected``."""
    agents = [done.requested_by_agent_id] if done.requested_by_agent_id else []
    return {
        "integration_id": done.integration_id,
        "integration_name": done.integration_name,
        "provider": done.provider,
        "signer": done.signer_user_id,
        "requested_by": done.requested_by_user_id,
        "object_type": "integration",
        "object_id": done.integration_id,
        "participant_agent_ids": agents,
    }


async def publish_connected(done: ConnectedSignIn | None) -> str | None:
    """Raise ``integration.connected`` once, after the sign-in's commit. Never raises."""
    if done is None:
        return None
    try:
        from app.services.platform_events import publish

        return await publish(
            INTEGRATION_CONNECTED_EVENT,
            connected_data(done),
            event_id=f"integration-connected-{done.integration_id}-{uuid.uuid4().hex[:12]}",
        )
    except Exception as exc:
        logger.warning(
            "integration.connected not raised for %s: %s", done.integration_id, format_exception_message(exc)
        )
        return None


async def expire_due_handoffs(session_factory: Any, *, limit: int = 100) -> int:
    """Delete the expired handoffs, telling each signer and requester; how many. Never raises."""
    from app.models.integration import Integration

    try:
        async with session_factory() as db:
            rows = (
                (
                    await db.execute(
                        select(IntegrationSignInHandoff)
                        .where(IntegrationSignInHandoff.expires_at <= datetime.now(UTC))
                        .limit(limit)
                    )
                )
                .scalars()
                .all()
            )
            for row in rows:
                integration = await db.get(Integration, row.integration_id)
                if integration is None:
                    continue
                # The requester is told by _withdraw (no actor: nobody cancelled it);
                # the audit entry is anchored on the requester.
                requester = await db.get(User, row.requested_by_user_id)
                await _withdraw(db, row, integration, None, reason="expired")
                await _audit(
                    db,
                    requester,
                    integration,
                    f"Sign-in request for '{integration.name}' expired",
                    {"step": "expired", "signer_user_id": str(row.signer_user_id)},
                )
            if rows:
                await db.commit()
            return len(rows)
    except Exception as exc:
        logger.warning("Sign-in handoff expiry sweep failed: %s", format_exception_message(exc))
        return 0
