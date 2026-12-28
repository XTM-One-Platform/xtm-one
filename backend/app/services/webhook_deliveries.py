# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""Every inbound webhook call, kept so an administrator reads who called, whether it was verified, what it did.

One :class:`Delivery` is open while a receiving route answers (:func:`observed`).
The code that checks a sender names the proof it accepted (:func:`note_proof`),
the code that starts a run names the run (:func:`link_run`), and the record is
written once the answer is known. An accepted call no check vouched for reads
``unverified``: a route that forgets its check shows, it does not hide.

``webhook_call_store`` keeps the records and their hourly counts beside the audit
log, for as long as it.

A record never holds the body, a header value other than the user agent, a
secret or the URL. The sender address is the one the trusted proxy setting
gives (``request_client_ip``). It is personal data: administrators only.

The request only appends to a bounded queue of this process; one background
task writes the queue in batches, at most about one a second, so a call never
waits for the database and opens no session of its own. A write that fails
loses its records, never a delivery, and what was lost is counted and shown.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException, Request, Response

from app.core.utils import canonical_ip, format_exception_message, redact_secret_text, request_client_ip, safe_uuid

logger = logging.getLogger(__name__)

VERIFIED = "verified"
UNVERIFIED = "unverified"
REFUSED = "refused"
#: A provider checking that the URL answers: replied to, never processed as an event.
URL_CHECK = "url_check"
VERDICTS = (VERIFIED, UNVERIFIED, REFUSED, URL_CHECK)

SIGNATURE = "signature"
TOKEN = "token"  # noqa: S105 - the name of a kind of proof
SUBSCRIPTION = "subscription"
SIGNED_TOKEN = "signed_token"  # noqa: S105 - the name of a kind of proof
PROOFS = (SIGNATURE, TOKEN, SUBSCRIPTION, SIGNED_TOKEN)

#: A run was created, queued, or joined by the event.
STARTED = "runs_started"
#: Something listens to the event, and no run started: busy, paused, or AI unavailable.
NOT_STARTED = "not_started"
#: Handed to a channel conversation or an inbox, or read again shortly.
HANDLED = "handled"
NO_MATCH = "no_match"
FILTERED = "filtered"
DUPLICATE = "duplicate"
FAILED = "failed"
#: Refused, or a URL check: nothing was processed.
NOT_PROCESSED = "not_processed"
OUTCOMES = (STARTED, NOT_STARTED, HANDLED, NO_MATCH, FILTERED, DUPLICATE, FAILED, NOT_PROCESSED)
#: The outcomes a call that is neither refused nor unverified is only counted for.
COUNTED_ONLY = frozenset({NO_MATCH, FILTERED, DUPLICATE, NOT_PROCESSED})

#: The key of a run's trigger context naming the call that started it.
CALL_ID_CONTEXT = "webhook_call_id"
MAX_EVENT_CHARS = 100
MAX_USER_AGENT_CHARS = 200
MAX_REASON_CHARS = 200
MAX_RUNS_PER_CALL = 50

#: Why a call was refused, failed or started nothing: a code, for the page to say in the reader's language.
#: ``reason`` adds the platform's own words when the code is ``not_authenticated``.
NOT_AUTHENTICATED = "not_authenticated"
UNKNOWN_SUBSCRIPTION = "unknown_subscription"
NO_RECEIVER = "no_receiver"
MALFORMED = "malformed"
TOO_LARGE = "too_large"
TOO_MANY_CALLS = "too_many_calls"
NOT_ALLOWED = "not_allowed"
RUNS_BUSY = "runs_busy"
RUNS_OFF = "runs_off"
UNAVAILABLE = "unavailable"
PLATFORM_ERROR = "platform_error"
INTERRUPTED = "interrupted"
REASON_CODES = (
    NOT_AUTHENTICATED,
    UNKNOWN_SUBSCRIPTION,
    NO_RECEIVER,
    MALFORMED,
    TOO_LARGE,
    TOO_MANY_CALLS,
    NOT_ALLOWED,
    RUNS_BUSY,
    RUNS_OFF,
    UNAVAILABLE,
    PLATFORM_ERROR,
    INTERRUPTED,
)
_STATUS_REASONS = {
    400: MALFORMED,
    403: NOT_ALLOWED,
    404: NO_RECEIVER,
    405: NO_RECEIVER,
    410: NO_RECEIVER,
    413: TOO_LARGE,
    415: MALFORMED,
    422: MALFORMED,
    429: TOO_MANY_CALLS,
}
MAX_PENDING = 5_000
_BATCH = 500
#: How long the writer waits for more calls before it writes fewer than a batch.
_GATHER_SECONDS = 1.0
_WRITE_TIMEOUT_SECONDS = 5.0
#: When a run whose call is not stored yet is tried again: another process may be about to write the call.
_RETRY_SECONDS = 5.0
#: How long after a call a background task it left behind may still start a run in its name.
_LATE_RUN_SECONDS = 15 * 60

#: The route a target kind is called through, when the path parameters do not say more.
_TARGET_PARAMS = (
    ("flow_id", "flow"),
    ("assignment_id", "assignment"),
    ("integration_id", "integration"),
)


@dataclass
class Delivery:
    """One inbound call while it is answered, then its record."""

    id: str
    at: datetime
    route: str
    target: str
    provider: str = ""
    address: str | None = None
    user_agent: str = ""
    size: int | None = None
    event: str = ""
    proofs: list[str] = field(default_factory=list)
    verdict: str = ""
    outcome: str = ""
    reason_code: str = ""
    reason: str = ""
    runs: list[str] = field(default_factory=list)
    #: What the record says when nothing noted an outcome.
    default_outcome: str = NO_MATCH
    matched: bool = False
    filtered: bool = False
    #: Something of the call was taken without a proof, whatever proved the rest.
    unproven: bool = False
    recorded: bool = False


@dataclass(frozen=True)
class LateRun:
    """A run started once its call was answered and recorded."""

    call_id: str
    run_id: str
    retried: bool = False


_current: contextvars.ContextVar[Delivery | None] = contextvars.ContextVar("webhook_delivery", default=None)
_pending: deque[Delivery | LateRun] = deque()
_lost = 0
#: Whether the last write failed.
_failing = False
_writer: asyncio.Task[None] | None = None
#: Ends the wait of the writer: a batch is full, or a reader waits for it.
_hurry: asyncio.Event | None = None
_flushing = 0


# -- what a call is, read off its route --------------------------------------


def _describe(path_params: Mapping[str, Any], path: str) -> tuple[str, str, str]:
    """``(route, target, provider)`` of a call: ids and known names only, never a piece of the URL."""
    if "source_id" in path_params:
        route = "signal_source"
    elif "flow_id" in path_params:
        route = "flow"
    elif "provider" in path_params:
        route = "provider"
    elif "provider_key" in path_params:
        route = "agent_account"
    elif "/integrations/notifications/" in path:
        route = "notification"
    elif "/channels/" in path:
        route = "channel"
    elif "assignment_id" in path_params:
        route = "assignment"
    else:
        route = "integration"
    # Only a provider the platform knows: a caller cannot write a name of its own.
    if route == "provider":
        from app.api.v1.integration_catalog import PROVIDER_CATALOG

        name = str(path_params["provider"])
        return (route, f"{route}:{name}", name) if name in PROVIDER_CATALOG else (route, "", "")
    if route == "agent_account":
        # Keys of their own (``microsoft_teams``), not those of the integration catalog.
        from app.services.agent_accounts.providers import get_provider

        name = str(path_params["provider_key"])
        return (route, f"{route}:{name}", name) if get_provider(name) is not None else (route, "", "")
    if route == "notification":
        name = path.rpartition("/")[2]
        return route, f"notification:{name}", name
    if route == "channel" and "integration_id" not in path_params:
        # A static route: its path is the platform's, not the caller's.
        name = path.partition("/channels/")[2].partition("/")[0]
        return route, f"channel:{name}", name
    for param, kind in _TARGET_PARAMS:
        if param in path_params:
            target_id = safe_uuid(str(path_params[param]))
            return route, f"{kind}:{target_id}" if target_id else "", ""
    source_id = safe_uuid(str(path_params.get("source_id")))
    return route, f"ctem_source:{source_id}" if source_id else "", ""


def _line(value: object, limit: int, *, redact: bool = False) -> str:
    """*value* as one printable line of at most *limit* characters."""
    text = "".join(char if char.isprintable() else " " for char in str(value or ""))
    text = " ".join(text.split())
    if redact:
        text = str(redact_secret_text(text))
    return text if len(text) <= limit else f"{text[: limit - 3]}..."


def _clean(value: object, limit: int) -> str:
    """What the sender wrote, as one line, without a secret it may hold."""
    return _line(value, limit, redact=True)


def _address(request: Request) -> str | None:
    raw = request_client_ip(request)
    return (canonical_ip(raw) or raw) if raw else None


def _open(request: Request, default_outcome: str) -> Delivery:
    route, target, provider = _describe(request.scope.get("path_params") or {}, request.scope.get("path") or "")
    return Delivery(
        id=str(uuid.uuid7()),
        at=datetime.now(UTC),
        route=route,
        target=target,
        provider=provider,
        address=_address(request),
        user_agent=_clean(request.headers.get("user-agent"), MAX_USER_AGENT_CHARS),
        default_outcome=default_outcome,
    )


def _size(request: Request) -> int | None:
    body = getattr(request, "_body", None)
    if isinstance(body, bytes):
        return len(body)
    declared = request.headers.get("content-length", "")
    return int(declared) if declared.isascii() and declared.isdigit() and len(declared) < 12 else None


# -- what the receiving code says about the call it handles ------------------


def _noting() -> Delivery | None:
    delivery = _current.get()
    return None if delivery is None or delivery.recorded else delivery


def note_proof(proof: str) -> None:
    """The sender of the call being handled is authenticated by *proof* (:data:`PROOFS`)."""
    delivery = _noting()
    if delivery is not None and proof not in delivery.proofs:
        delivery.proofs.append(proof)


def note_unproven() -> None:
    """Something of the call is taken with nothing to prove its sender: it reads unverified, whatever proved the rest."""
    delivery = _noting()
    if delivery is not None:
        delivery.unproven = True


def note_event(event_key: object, provider: str = "") -> None:
    """The event of the call, named once its sender passed the checks set up for it."""
    delivery = _noting()
    if delivery is None:
        return
    if event_key:
        delivery.event = _clean(event_key, MAX_EVENT_CHARS)
    if provider:
        delivery.provider = provider


def note_filtered() -> None:
    """A trigger filter dropped the event."""
    delivery = _noting()
    if delivery is not None:
        delivery.filtered = True


def note_duplicate() -> None:
    """The same delivery was already taken: nothing is processed again."""
    note_outcome(DUPLICATE)


def note_outcome(outcome: str) -> None:
    """What became of the call, when neither a run nor the route's own answer says it."""
    delivery = _noting()
    if delivery is not None:
        delivery.outcome = outcome


def note_url_check() -> None:
    """The provider checks the URL: the call is no event."""
    delivery = _noting()
    if delivery is not None:
        delivery.verdict = URL_CHECK


def note_refused(code: str, reason: object = "") -> None:
    """The call is refused for *code* (:data:`REASON_CODES`), whatever its sender is told; the first one stays.

    *reason* is a sentence of the platform, never a piece of the call: it is kept
    as written, where the redaction would cut the name of a header it asks for.
    """
    delivery = _noting()
    if delivery is not None and delivery.verdict != REFUSED:
        delivery.verdict = REFUSED
        delivery.reason_code = code
        words = _line(reason, MAX_REASON_CHARS)
        delivery.reason = words[:1].upper() + words[1:]


def note_not_started(code: str) -> None:
    """The event was for something that starts no run now, for *code*: :data:`RUNS_OFF` or :data:`RUNS_BUSY`."""
    delivery = _noting()
    if delivery is not None:
        delivery.outcome = NOT_STARTED
        delivery.reason_code = code


def note_ignored(code: str) -> None:
    """The call is answered as ignored, for *code*: nothing receives it (:data:`NO_RECEIVER`), or no run starts now."""
    delivery = _noting()
    if delivery is None:
        return
    if code != NO_RECEIVER:
        note_not_started(code)
    elif delivery.proofs:
        delivery.outcome = NO_MATCH
        delivery.reason_code = code
    else:
        note_refused(code)


def note_result(result: object) -> None:
    """Read what a receiver answers inside the platform: that it wrote the event to an inbox."""
    delivery = _noting()
    if delivery is None or delivery.outcome or not isinstance(result, dict):
        return
    if result.get("queued") is True or result.get("signal_id"):
        delivery.outcome = HANDLED


def note_error(status_code: int, reason: object) -> None:
    """The receiver answers an error: a refusal, or a failure once the sender was verified.

    Only the words of a sender check (401) are the platform's own for sure:
    others may quote what was sent, so the status alone gives the reason.
    """
    delivery = _noting()
    # Noted already by a route that rewords what it tells the sender.
    if delivery is None or delivery.reason_code:
        return
    code = _STATUS_REASONS.get(status_code, UNAVAILABLE if status_code >= 500 else PLATFORM_ERROR)
    if status_code == 401:
        note_refused(NOT_AUTHENTICATED, reason.get("message") if isinstance(reason, dict) else reason)
    elif not delivery.proofs and not delivery.matched:
        note_refused(code)
    elif status_code in (403, 429):
        # The call was taken; the platform would not start a run now: AI unavailable, busy.
        note_not_started(RUNS_OFF if status_code == 403 else RUNS_BUSY)
    else:
        delivery.outcome = FAILED
        delivery.reason_code = code


def _add_run(delivery: Delivery, run_id: object) -> None:
    text = str(run_id or "")
    if text and text not in delivery.runs and len(delivery.runs) < MAX_RUNS_PER_CALL:
        delivery.runs.append(text)


def with_call(trigger_context: dict[str, Any] | None) -> dict[str, Any] | None:
    """*trigger_context* naming the call being handled, so its run leads back to it."""
    delivery = _current.get()
    if delivery is None or not trigger_context or trigger_context.get("type") not in ("webhook", "integration_event"):
        return trigger_context
    if (datetime.now(UTC) - delivery.at).total_seconds() > _LATE_RUN_SECONDS:
        return trigger_context
    delivery.matched = True
    if not delivery.recorded:
        if not delivery.event:
            note_event(trigger_context.get("event_key") or trigger_context.get("event"))
        if not delivery.provider:
            delivery.provider = str(trigger_context.get("provider") or "")
    return {**trigger_context, CALL_ID_CONTEXT: delivery.id}


def link_run(trigger_context: Mapping[str, Any] | None, run_id: object) -> None:
    """The run *run_id* was created for the call its trigger context names (:func:`with_call`)."""
    call_id = (trigger_context or {}).get(CALL_ID_CONTEXT)
    if not call_id:
        return
    delivery = _noting()
    if delivery is not None and delivery.id == call_id:
        _add_run(delivery, run_id)
    else:
        # Started once the call was answered and recorded: by a background task, or on another process.
        _enqueue(LateRun(str(call_id), str(run_id)))


async def observed(request: Request, answer: Callable[[], Awaitable[Any]], *, default_outcome: str = NO_MATCH) -> Any:
    """``await answer()``, with one record of the call written whatever it answers or raises."""
    if request.method != "POST" or _current.get() is not None:
        return await answer()
    try:
        delivery = _open(request, default_outcome)
    except Exception as exc:
        _note_unrecorded(exc)
        return await answer()
    token = _current.set(delivery)
    try:
        result = await answer()
        if isinstance(result, Response) and result.status_code >= 400:
            note_error(result.status_code, "")
        else:
            note_result(result)
        return result
    except HTTPException as exc:
        note_error(exc.status_code, exc.detail)
        raise
    except BaseException as exc:
        # A request cut by a shutdown included.
        delivery.outcome = FAILED
        # Never the class of the error: the application logs hold it, the page says who to ask.
        delivery.reason_code = PLATFORM_ERROR if isinstance(exc, Exception) else INTERRUPTED
        delivery.reason = ""
        raise
    finally:
        _current.reset(token)
        try:
            _conclude(delivery, request)
        except Exception as exc:
            _note_unrecorded(exc)


def _note_unrecorded(exc: Exception) -> None:
    """A record that cannot be made is counted as lost: the call is answered as if there were none."""
    global _lost
    _lost += 1
    logger.warning("A webhook call is not recorded: %s", format_exception_message(exc))


def _conclude(delivery: Delivery, request: Request) -> None:
    delivery.size = _size(request)
    if delivery.unproven:
        delivery.proofs = []
    delivery.verdict = delivery.verdict or (VERIFIED if delivery.proofs else UNVERIFIED)
    if delivery.verdict in (REFUSED, URL_CHECK):
        delivery.outcome = NOT_PROCESSED
    elif delivery.runs:
        delivery.outcome = STARTED
    elif not delivery.outcome:
        if delivery.matched:
            delivery.outcome = NOT_STARTED
        else:
            delivery.outcome = FILTERED if delivery.filtered else delivery.default_outcome
    delivery.recorded = True
    _enqueue(delivery)


# -- writing ------------------------------------------------------------------


def _enqueue(entry: Delivery | LateRun) -> None:
    """Queue *entry* and wake the writer: no wait, no error, nothing awaited by the call."""
    global _lost
    if len(_pending) >= MAX_PENDING:
        _lost += 1
        return
    _pending.append(entry)
    _wake()
    if _hurry is not None and len(_pending) >= _BATCH:
        _hurry.set()


def _wake() -> asyncio.Task[None] | None:
    """The task emptying the queue, started when none runs on this event loop."""
    global _writer, _hurry
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    if _writer is None or _writer.done() or _writer.get_loop() is not loop:
        _hurry = asyncio.Event()
        # An empty context: the task outlives the call and must not carry it.
        _writer = loop.create_task(_drain(_hurry), name="webhook-calls", context=contextvars.Context())
    return _writer


async def _gather(hurry: asyncio.Event) -> None:
    """Let a batch fill, for a second at most, unless a reader waits."""
    if _flushing or len(_pending) >= _BATCH:
        return
    hurry.clear()
    try:
        async with asyncio.timeout(_GATHER_SECONDS):
            await hurry.wait()
    except TimeoutError:
        return


async def _drain(hurry: asyncio.Event) -> None:
    from app.services import webhook_call_store

    global _lost, _failing
    while _pending:
        await _gather(hurry)
        batch = [_pending.popleft() for _ in range(min(len(_pending), _BATCH))]
        lost, _lost = _lost, 0
        try:
            async with asyncio.timeout(_WRITE_TIMEOUT_SECONDS):
                orphans = await webhook_call_store.write(batch, lost, timeout=_WRITE_TIMEOUT_SECONDS)
            _failing = False
        except Exception as exc:
            _lost += lost + len(batch)
            # Once per outage: a burst while the database is down must not fill the log. The number lost is on the page.
            if not _failing:
                logger.warning("Webhook calls are not recorded for now: %s", format_exception_message(exc))
            _failing = True
            continue
        for late in orphans:
            if not late.retried:
                asyncio.get_running_loop().call_later(_RETRY_SECONDS, _enqueue, replace(late, retried=True))


def unwritten() -> int:
    """The calls this process lost and has not counted in the store yet."""
    return _lost


async def flush() -> None:
    """Wait for this process's queued records to be written (bounded): before a read, and at shutdown."""
    global _flushing
    if not _pending and (_writer is None or _writer.done()):
        return
    task = _wake()
    if task is None:
        return
    _flushing += 1
    try:
        if _hurry is not None:
            _hurry.set()
        await asyncio.wait({task}, timeout=_WRITE_TIMEOUT_SECONDS)
    finally:
        _flushing -= 1
