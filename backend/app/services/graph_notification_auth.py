# SPDX-License-Identifier: Apache-2.0

"""Sender authentication of Microsoft Graph's notification endpoint.

A change notification to ``POST /api/v1/integrations/notifications/microsoft`` echoes the
``clientState`` its subscription was created with. The record of which
assignment a subscription feeds holds it Fernet-encrypted; :func:`new_graph_client_state`
and :func:`store_graph_subscription` are the only way to write one. A legacy record
holding only the assignment id keeps serving it, with a warning, unless
``INTEGRATION_NOTIFICATIONS_REQUIRE_VERIFICATION`` is set.
"""

from __future__ import annotations

import json
import logging
import secrets
from typing import Any

from redis.asyncio import Redis

from app.core.security import decrypt_value, encrypt_value, timing_safe_str_eq
from app.core.utils import format_exception_message, is_valid_uuid
from app.services import webhook_deliveries
from app.services.integration_notification_auth import log_across_processes, log_rate_limited, verification_required

GRAPH_NOTIFICATION_PATH = "/api/v1/integrations/notifications/microsoft"

GRAPH_SUBSCRIPTION_KEY_PREFIX = "graph_sub:"
# Graph refuses a clientState longer than 128 characters.
GRAPH_CLIENT_STATE_MAX_LENGTH = 128


def graph_subscription_key(subscription_id: str) -> str:
    """The Redis key of the record for a Graph subscription."""
    return f"{GRAPH_SUBSCRIPTION_KEY_PREFIX}{subscription_id}"


def new_graph_client_state() -> str:
    """A fresh ``clientState`` to create a Graph subscription with (256 random bits)."""
    return secrets.token_urlsafe(32)


async def store_graph_subscription(
    redis: Redis,
    subscription_id: str,
    assignment_id: str,
    client_state: str,
    *,
    ttl_seconds: int,
) -> None:
    """Record the assignment a Graph subscription feeds, with the clientState it was created with.

    A caller creating a subscription whose ``notificationUrl`` is the Graph endpoint
    sends ``new_graph_client_state()`` as its ``clientState``, then stores it here with
    the id Graph returns; the notification endpoint refuses every notification that
    does not echo it. A renewal (``PATCH`` of ``expirationDateTime``) cannot change a
    clientState - Graph lets a PATCH set only ``expirationDateTime`` and
    ``notificationUrl`` - so it only extends the record's TTL, and a subscription
    created without one can only gain one by being recreated (create and store the
    new subscription before deleting the old one, so no notification is lost).
    """
    if not subscription_id:
        raise ValueError("a Graph subscription record needs the subscription id")
    if not client_state or len(client_state) > GRAPH_CLIENT_STATE_MAX_LENGTH:
        raise ValueError(f"a Graph clientState is 1 to {GRAPH_CLIENT_STATE_MAX_LENGTH} characters")
    if not is_valid_uuid(str(assignment_id)):
        raise ValueError("a Graph subscription record names an assignment by its id")
    record = {"assignment_id": str(assignment_id), "client_state": encrypt_value(client_state)}
    await redis.set(graph_subscription_key(subscription_id), json.dumps(record), ex=ttl_seconds)


def _parse_graph_record(raw: str | bytes) -> tuple[str, str] | None:
    """``(assignment_id, encrypted clientState)`` from a stored record, if it holds both."""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    try:
        record = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(record, dict):
        return None
    assignment_id = record.get("assignment_id")
    client_state_enc = record.get("client_state")
    if not (
        isinstance(assignment_id, str)
        and is_valid_uuid(assignment_id)
        and isinstance(client_state_enc, str)
        and client_state_enc
    ):
        return None
    return assignment_id, client_state_enc


async def graph_notification_assignment(
    redis: Redis, notification: dict[str, Any], *, require_verification: bool | None = None
) -> str | None:
    """The assignment a Graph change notification may trigger, or ``None`` to discard it.

    ``None`` whatever is wrong - no subscription id, no record, an unusable record, an
    unreadable clientState, or a notification that does not echo it - so the endpoint
    answers the same in every case and a caller cannot tell a known subscription id
    from an unknown one. A legacy record holding only the assignment id (the shape
    this endpoint read before notifications were authenticated; no platform code
    writes one) still serves its assignment unless
    ``INTEGRATION_NOTIFICATIONS_REQUIRE_VERIFICATION`` (or *require_verification*) is
    set, with a warning.
    """
    subscription_id = _subscription_id(notification)
    if subscription_id is None:
        return None
    raw = await redis.get(graph_subscription_key(subscription_id))
    return _matched_assignment(notification, _expected_client_state(raw, _strict(require_verification)))


def _strict(require_verification: bool | None) -> bool:
    if require_verification is None:
        return verification_required()
    return require_verification


# One MGET per this many distinct subscriptions of a batch.
GRAPH_RECORD_FETCH_CHUNK = 500


async def graph_notification_assignments(
    redis: Redis, notifications: list[dict[str, Any]], *, require_verification: bool | None = None
) -> list[str | None]:
    """``graph_notification_assignment`` for every notification of a batch, in order.

    Graph documents no batch size, so none is refused; what a batch costs is bounded
    instead: each distinct subscription id is read once, through chunked MGETs, and
    its clientState decrypted once, however many notifications repeat it.
    """
    strict = _strict(require_verification)
    distinct: list[str] = []
    distinct_set: set[str] = set()
    for notification in notifications:
        subscription_id = _subscription_id(notification)
        if subscription_id is not None and subscription_id not in distinct_set:
            distinct_set.add(subscription_id)
            distinct.append(subscription_id)
    expected: dict[str, tuple[str, str | None] | None] = {}
    for start in range(0, len(distinct), GRAPH_RECORD_FETCH_CHUNK):
        chunk = distinct[start : start + GRAPH_RECORD_FETCH_CHUNK]
        raws = await redis.mget([graph_subscription_key(s) for s in chunk])
        for subscription_id, raw in zip(chunk, raws, strict=True):
            expected[subscription_id] = _expected_client_state(raw, strict)
    return [
        _matched_assignment(notification, expected.get(_subscription_id(notification) or ""))
        for notification in notifications
    ]


def _subscription_id(notification: dict[str, Any]) -> str | None:
    subscription_id = notification.get("subscriptionId")
    return subscription_id if isinstance(subscription_id, str) and subscription_id else None


def _legacy_graph_assignment(raw: str | bytes) -> str | None:
    """The assignment id of a legacy record, which holds nothing else."""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    raw = raw.strip()
    return raw if is_valid_uuid(raw) else None


async def legacy_graph_subscription_assignments(redis: Redis) -> tuple[int, list[str]]:
    """How many records are stored, and the assignments of those holding only an assignment id, sorted and unique.

    A notification for such a subscription is accepted without a ``clientState``
    unless verification is required (:func:`_expected_client_state`). Read for the
    Security Audit.
    """
    found: set[str] = set()
    total = 0

    async def _read(keys: list[str | bytes]) -> None:
        for raw in await redis.mget(keys):
            if isinstance(raw, (str, bytes)) and _parse_graph_record(raw) is None:
                legacy = _legacy_graph_assignment(raw)
                if legacy is not None:
                    found.add(legacy)

    chunk: list[str | bytes] = []
    async for key in redis.scan_iter(match=f"{GRAPH_SUBSCRIPTION_KEY_PREFIX}*", count=1000):
        total += 1
        chunk.append(key)
        if len(chunk) >= GRAPH_RECORD_FETCH_CHUNK:
            await _read(chunk)
            chunk = []
    if chunk:
        await _read(chunk)
    return total, sorted(found)


def _expected_client_state(raw: str | bytes | None, strict: bool) -> tuple[str, str | None] | None:
    """``(assignment id, clientState)`` of a subscription record, ``None`` when unusable.

    The clientState is ``None`` for a legacy record accepted for compatibility.
    """
    if raw is None:
        return None
    record = _parse_graph_record(raw)
    if record is None:
        legacy = _legacy_graph_assignment(raw)
        if legacy is not None and not strict:
            log_across_processes(
                "graph-legacy",
                logging.WARNING,
                "Graph change notification on %s accepted without a clientState: the "
                "record of its subscription holds only the assignment id, as records did "
                "before notifications were authenticated, so anyone who knows the "
                "subscription id can trigger it. Recreate the subscription through "
                "store_graph_subscription(), or set "
                "INTEGRATION_NOTIFICATIONS_REQUIRE_VERIFICATION=true to refuse it.",
                GRAPH_NOTIFICATION_PATH,
            )
            return legacy, None
        log_rate_limited(
            "graph-record",
            logging.WARNING,
            "Graph change notification discarded on %s: the record of its subscription "
            "carries no clientState, so the notification cannot be authenticated. "
            "Recreate the subscription through store_graph_subscription().",
            GRAPH_NOTIFICATION_PATH,
        )
        return None
    assignment_id, client_state_enc = record
    try:
        expected = decrypt_value(client_state_enc)
    except Exception as exc:
        log_rate_limited(
            "graph-unreadable",
            logging.ERROR,
            "Graph change notification discarded on %s: the clientState of its "
            "subscription cannot be decrypted (%s). Restore the SECRET_KEY it was "
            "encrypted with, or recreate the subscription.",
            GRAPH_NOTIFICATION_PATH,
            format_exception_message(exc),
        )
        return None
    return assignment_id, expected


def _matched_assignment(notification: dict[str, Any], record: tuple[str, str | None] | None) -> str | None:
    """The record's assignment when *notification* echoes its clientState, else ``None``."""
    if record is None:
        return None
    assignment_id, expected = record
    if expected is None:
        webhook_deliveries.note_unproven()
        return assignment_id
    provided = notification.get("clientState")
    if not isinstance(provided, str) or not timing_safe_str_eq(provided, expected):
        log_rate_limited(
            "graph-mismatch",
            logging.WARNING,
            "Graph change notification discarded on %s: its clientState does not match "
            "the one its subscription was created with; it did not come from Microsoft "
            "Graph for that subscription.",
            GRAPH_NOTIFICATION_PATH,
        )
        return None
    webhook_deliveries.note_proof(webhook_deliveries.SUBSCRIPTION)
    return assignment_id
