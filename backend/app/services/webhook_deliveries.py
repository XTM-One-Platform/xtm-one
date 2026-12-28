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

What is kept, in Redis, for ``WEBHOOK_CALLS_RETENTION_DAYS``:

- one record per call that was refused, accepted unverified, started a run or
  was handed to a channel or an inbox, at most ``WEBHOOK_CALLS_MAX_RECORDS`` of
  each of those kinds (:data:`KINDS`), the oldest leaving first;
- one count per hour, verdict, outcome, target and sender address of every
  call, those kept one by one included. A verified call that matched nothing,
  was filtered or came twice, and a URL check, are kept by their count alone.

A record never holds the body, a header value other than the user agent, a
secret or the URL. The sender address is the one the trusted proxy setting
gives (``request_client_ip``). It is personal data: administrators only.

The request only appends to a bounded queue of this process; one background
task writes the queue in batches, so a burst costs a few Redis round trips and
no database session. A write that fails loses its records, never a delivery,
and what was lost is counted and shown.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import uuid
from collections import Counter, deque
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import HTTPException, Request, Response

from app.core.config import settings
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

#: The kinds of record, each with its own cap so one never evicts another.
KINDS = ("refused", "unverified", "runs", "other")

KEY_PREFIX = "webhook_calls:"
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
#: The distinct (outcome, provider, target, address) counted in one hour and verdict; past it, the outcome alone.
MAX_COUNTERS_PER_HOUR = 500
#: The address of the counter that takes what is past the cap above.
OTHER_ADDRESSES = "*"
MAX_PENDING = 5_000
_BATCH = 500
_REDIS_TIMEOUT_SECONDS = 2.0
#: How long after a call a background task it left behind may still start a run in its name.
_LATE_RUN_SECONDS = 15 * 60

_COUNT_LUA = """
for i = 3, #ARGV, 3 do
  local name = ARGV[i]
  if redis.call('HEXISTS', KEYS[1], name) == 0 and redis.call('HLEN', KEYS[1]) >= tonumber(ARGV[2]) then
    name = ARGV[i + 1]
  end
  redis.call('HINCRBY', KEYS[1], name, ARGV[i + 2])
end
redis.call('EXPIRE', KEYS[1], ARGV[1])
return 1
"""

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


_current: contextvars.ContextVar[Delivery | None] = contextvars.ContextVar("webhook_delivery", default=None)
_pending: deque[Delivery | tuple[str, str, datetime]] = deque()
_lost = 0
#: Whether the last write failed.
_failing = False
_writer: asyncio.Task[None] | None = None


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
        _enqueue((str(call_id), str(run_id), datetime.now(UTC)))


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


def _enqueue(entry: Delivery | tuple[str, str, datetime]) -> None:
    """Queue *entry* and wake the writer: no wait, no error, nothing awaited by the call."""
    global _lost
    if len(_pending) >= MAX_PENDING:
        _lost += 1
        return
    _pending.append(entry)
    _wake()


def _wake() -> asyncio.Task[None] | None:
    """The task emptying the queue, started when none runs on this event loop."""
    global _writer
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    if _writer is None or _writer.done() or _writer.get_loop() is not loop:
        # An empty context: the task outlives the call and must not carry it.
        _writer = loop.create_task(_drain(), name="webhook-calls", context=contextvars.Context())
    return _writer


async def _drain() -> None:
    global _lost, _failing
    while _pending:
        batch = [_pending.popleft() for _ in range(min(len(_pending), _BATCH))]
        lost, _lost = _lost, 0
        try:
            async with asyncio.timeout(_REDIS_TIMEOUT_SECONDS):
                await _write(batch, lost)
            _failing = False
        except Exception as exc:
            _lost += lost + len(batch)
            # Once per outage: a burst while Redis is down must not fill the log. The number lost is on the page.
            if not _failing:
                logger.warning("Webhook calls are not recorded for now: %s", format_exception_message(exc))
            _failing = True


async def flush() -> None:
    """Wait for this process's queued records to be written (bounded): before a read, and at shutdown."""
    if not _pending and (_writer is None or _writer.done()):
        return
    task = _wake()
    if task is not None:
        await asyncio.wait({task}, timeout=2 * _REDIS_TIMEOUT_SECONDS)


def retention_days() -> int:
    return max(1, min(int(settings.webhook_calls_retention_days), 30))


def max_records() -> int:
    return max(100, min(int(settings.webhook_calls_max_records), 100_000))


def kind_of(verdict: str, outcome: str) -> str | None:
    """The kind of record of such a call, ``None`` when it is only counted."""
    if verdict in (REFUSED, UNVERIFIED):
        return verdict
    if outcome in COUNTED_ONLY:
        return None
    return "runs" if outcome == STARTED else "other"


def _hour(at: datetime) -> datetime:
    return at.replace(minute=0, second=0, microsecond=0)


def _counts_key(verdict: str, hour: datetime) -> str:
    return f"{KEY_PREFIX}counts:{verdict}:{hour:%Y%m%d%H}"


def _lost_key(hour: datetime) -> str:
    return f"{KEY_PREFIX}lost:{hour:%Y%m%d%H}"


def _record_key(kind: str) -> str:
    return f"{KEY_PREFIX}records:{kind}"


def _payload(delivery: Delivery) -> str:
    return json.dumps(
        {
            "id": delivery.id,
            "at": delivery.at.isoformat(),
            "route": delivery.route,
            "target": delivery.target,
            "provider": delivery.provider,
            "event": delivery.event,
            "address": delivery.address,
            "user_agent": delivery.user_agent,
            "size": delivery.size,
            "verdict": delivery.verdict,
            "proofs": delivery.proofs,
            "reason_code": delivery.reason_code,
            "reason": delivery.reason,
            "outcome": delivery.outcome,
            "runs": delivery.runs,
        },
        separators=(",", ":"),
    )


async def _write(batch: Iterable[Delivery | tuple[str, str, datetime]], lost: int) -> None:
    from app.core.redis import redis_client

    retention = retention_days() * 86_400
    cap = max_records()
    records: dict[str, list[str]] = {}
    counts: dict[str, Counter[tuple[str, str]]] = {}
    for entry in batch:
        if isinstance(entry, tuple):
            call_id, run_id, at = entry
            line = json.dumps({"link": call_id, "run": run_id, "at": at.isoformat()}, separators=(",", ":"))
            records.setdefault("runs", []).append(line)
            continue
        kind = kind_of(entry.verdict, entry.outcome)
        if kind is not None:
            records.setdefault(kind, []).append(_payload(entry))
        name = json.dumps([entry.outcome, entry.provider, entry.target, entry.address or ""], separators=(",", ":"))
        other = json.dumps([entry.outcome, "", "", OTHER_ADDRESSES], separators=(",", ":"))
        counts.setdefault(_counts_key(entry.verdict, _hour(entry.at)), Counter())[(name, other)] += 1

    redis: Any = await redis_client()
    now = datetime.now(UTC)
    oldest = int((now - timedelta(seconds=retention)).timestamp() * 1000)
    pipe = redis.pipeline(transaction=False)
    for kind, lines in records.items():
        key = _record_key(kind)
        for line in lines[-cap:]:
            pipe.xadd(key, {"v": line}, maxlen=cap, approximate=False)
        pipe.xtrim(key, minid=oldest, approximate=False)
        pipe.expire(key, retention)
    for key, counter in counts.items():
        arguments = [part for (name, other), count in counter.items() for part in (name, other, count)]
        # An hour more than the retention: its last call may be that much younger than the hour.
        pipe.eval(_COUNT_LUA, 1, key, retention + 3600, MAX_COUNTERS_PER_HOUR, *arguments)
    if lost:
        pipe.incrby(_lost_key(_hour(now)), lost)
        pipe.expire(_lost_key(_hour(now)), retention + 3600)
    await pipe.execute()


async def purge() -> None:
    """Drop the records past the retention, for a kind nothing was written to since (best effort)."""
    from app.core.redis import redis_client

    oldest = int((datetime.now(UTC) - timedelta(days=retention_days())).timestamp() * 1000)
    try:
        async with asyncio.timeout(_REDIS_TIMEOUT_SECONDS):
            redis: Any = await redis_client()
            for kind in KINDS:
                await redis.xtrim(_record_key(kind), minid=oldest, approximate=False)
    except Exception as exc:
        logger.warning("Webhook calls past their retention not purged: %s", format_exception_message(exc))


# -- reading ------------------------------------------------------------------


#: What the rows sort on, and the field each reads.
SORT_COLUMNS = {"time": "at", "address": "address", "verdict": "verdict", "outcome": "outcome", "provider": "provider"}


class CallsUnavailableError(RuntimeError):
    """The records cannot be read now: said, never shown as an empty list."""


@dataclass(frozen=True)
class CallFilter:
    """What a reader asks for; an empty value filters nothing."""

    since: datetime | None = None
    until: datetime | None = None
    providers: tuple[str, ...] = ()
    targets: tuple[str, ...] = ()
    verdicts: tuple[str, ...] = ()
    outcomes: tuple[str, ...] = ()
    addresses: tuple[str, ...] = ()
    #: A part of the sender address, as typed in a search box.
    address_part: str = ""
    run_id: str = ""
    call_id: str = ""

    def keeps_verdict(self, row: Mapping[str, Any]) -> bool:
        return (not self.verdicts or row["verdict"] in self.verdicts) and (
            not self.outcomes or row["outcome"] in self.outcomes
        )

    def keeps(self, row: Mapping[str, Any]) -> bool:
        checks = (
            (self.providers, row["provider"]),
            (self.targets, row["target"]),
            (self.addresses, row["address"]),
        )
        if not self.keeps_verdict(row) or any(wanted and value not in wanted for wanted, value in checks):
            return False
        if self.address_part and self.address_part not in (row["address"] or ""):
            return False
        if self.call_id and row["id"] != self.call_id:
            return False
        return not self.run_id or self.run_id in row["runs"]


@dataclass(frozen=True)
class Calls:
    """The calls of a period: rows newest first, and the counts of all of them."""

    since: datetime
    until: datetime
    #: The counts are per hour: they start with the hour of ``since``.
    counts_since: datetime
    rows: list[dict[str, Any]]
    total: int
    verdicts: dict[str, int]
    outcomes: dict[str, int]
    #: Per provider and per target, for the choices of a filter.
    providers: dict[str, int]
    targets: dict[str, int]
    senders: list[dict[str, Any]]
    #: Every sender address of the period, those past the limit of ``senders`` included.
    senders_total: int
    #: Calls that should have a record of their own and no longer do: past the cap.
    left_out: int
    #: Calls counted past the counters of their hour, which a provider, target or address filter cannot place.
    not_attributed: int
    #: Calls this platform could not record at all.
    not_recorded: int


def _hours(since: datetime, until: datetime) -> list[datetime]:
    hours, hour = [], _hour(since)
    while hour <= until:
        hours.append(hour)
        hour += timedelta(hours=1)
    return hours


def _loads(value: object) -> Any:
    try:
        return json.loads(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


async def read_calls(
    wanted: CallFilter,
    *,
    limit: int = 50,
    offset: int = 0,
    senders: int = 100,
    sort: str = "time",
    descending: bool = True,
) -> Calls:
    """The calls *wanted* keeps, and their counts per verdict, outcome and sender address.

    A row is one call, or an hour of verified calls that were only counted
    (``count`` above one, no ``id``). Raises :class:`CallsUnavailableError` when
    Redis does not answer.
    """
    from app.core.redis import redis_client

    await flush()
    now = datetime.now(UTC)
    until = min(wanted.until or now, now)
    longest = timedelta(days=retention_days())
    # A call named by its id or its run is looked for in all that is kept.
    span = longest if wanted.run_id or wanted.call_id else timedelta(hours=24)
    since = max(wanted.since or until - span, now - longest)
    hours = _hours(since, until)
    # From the hour of ``since``, as the counts: what is left out is the difference of the two.
    first = int(_hour(since).timestamp() * 1000) if hours else 0
    try:
        async with asyncio.timeout(5 * _REDIS_TIMEOUT_SECONDS):
            redis: Any = await redis_client()
            pipe = redis.pipeline(transaction=False)
            for kind in KINDS:
                pipe.xrange(_record_key(kind), first, "+")
            for verdict in VERDICTS:
                for hour in hours:
                    pipe.hgetall(_counts_key(verdict, hour))
            for hour in hours:
                pipe.get(_lost_key(hour))
            answers = await pipe.execute()
    except Exception as exc:
        raise CallsUnavailableError(format_exception_message(exc)) from exc

    counters_end = len(KINDS) + len(VERDICTS) * len(hours)
    lost = sum(int(value or 0) for value in answers[counters_end:])
    # Tens of thousands of rows at the caps: off the event loop.
    return await asyncio.to_thread(
        _calls,
        wanted,
        since,
        until,
        hours,
        *_records(answers[: len(KINDS)]),
        answers[len(KINDS) : counters_end],
        lost,
        limit,
        offset,
        senders,
        sort,
        descending,
    )


def _records(streams: Iterable[Any]) -> tuple[list[dict[str, Any]], dict[str, list[str]]]:
    records: list[dict[str, Any]] = []
    late_runs: dict[str, list[str]] = {}
    for stream in streams:
        for _entry_id, fields in stream or []:
            value = _loads(fields.get("v", fields.get(b"v")))
            if not isinstance(value, dict):
                continue
            if "link" in value:
                late_runs.setdefault(value["link"], []).append(value["run"])
            else:
                records.append(value)
    return records, late_runs


def _calls(
    wanted: CallFilter,
    since: datetime,
    until: datetime,
    hours: list[datetime],
    records: list[dict[str, Any]],
    late_runs: dict[str, list[str]],
    counted: list[Any],
    lost: int,
    limit: int,
    offset: int,
    sender_limit: int,
    sort: str,
    descending: bool,
) -> Calls:
    rows: list[dict[str, Any]] = []
    kept = 0
    counts_end = hours[-1] + timedelta(hours=1) if hours else until
    for record in records:
        at = datetime.fromisoformat(record["at"])
        # Compared with the counts, which hold whole hours and the outcome the call was answered with.
        if wanted.keeps(record) and _hour(since) <= at < counts_end:
            kept += 1
        if late := late_runs.get(record["id"]):
            record = {**record, "runs": [*record["runs"], *late], "outcome": STARTED}
        if since <= at <= until and wanted.keeps(record):
            rows.append({**record, "others": False, "count": 1, "window_seconds": None})

    # A run or a call is named by its record: the counts, which name neither, say nothing of it.
    named = bool(wanted.run_id or wanted.call_id)
    verdicts: Counter[str] = Counter()
    outcomes: Counter[str] = Counter()
    providers: Counter[str] = Counter()
    targets: Counter[str] = Counter()
    by_address: dict[str, Counter[str]] = {}
    expected = not_attributed = 0
    for position, answer in enumerate(counted if not named else []):
        verdict, hour = VERDICTS[position // len(hours)], hours[position % len(hours)]
        for name, value in (answer or {}).items():
            parts = _loads(name)
            if not isinstance(parts, list) or len(parts) != 4:
                continue
            outcome, provider, target, address = parts
            row = {
                "id": None,
                "at": hour.isoformat(),
                "route": "",
                "target": target,
                "provider": provider,
                "event": "",
                "address": None if address in ("", OTHER_ADDRESSES) else address,
                # Counted together, past the counters of the hour: many senders and targets, none named.
                "others": address == OTHER_ADDRESSES,
                "user_agent": "",
                "size": None,
                "verdict": verdict,
                "proofs": [],
                "reason_code": "",
                "reason": "",
                "outcome": outcome,
                "runs": [],
                "count": int(value),
                "window_seconds": 3600,
            }
            if not wanted.keeps(row):
                if address == OTHER_ADDRESSES and wanted.keeps_verdict(row):
                    not_attributed += row["count"]
                continue
            verdicts[verdict] += row["count"]
            outcomes[outcome] += row["count"]
            providers[provider] += row["count"]
            targets[target] += row["count"]
            by_address.setdefault(address, Counter())[verdict] += row["count"]
            if kind_of(verdict, outcome) is None:
                rows.append(row)
            else:
                expected += row["count"]
    if named:
        verdicts.update(row["verdict"] for row in rows)
        outcomes.update(row["outcome"] for row in rows)
        for row in rows:
            by_address.setdefault(row["address"] or "", Counter())[row["verdict"]] += 1

    # Newest first within equal values of another column.
    rows.sort(key=lambda row: (row["at"], row["id"] or ""), reverse=descending or sort != "time")
    if sort != "time":
        rows.sort(key=lambda row: row[SORT_COLUMNS[sort]] or "", reverse=descending)
    ranked = sorted(by_address.items(), key=lambda item: (-item[1].total(), item[0]))
    return Calls(
        since=since,
        until=until,
        counts_since=hours[0] if hours else since,
        rows=rows[offset : offset + limit],
        total=len(rows),
        verdicts={verdict: verdicts[verdict] for verdict in VERDICTS},
        outcomes={outcome: outcomes[outcome] for outcome in OUTCOMES if outcomes[outcome]},
        providers={name: count for name, count in providers.most_common() if name},
        targets={name: count for name, count in targets.most_common() if name},
        senders=[
            {
                "address": None if address in ("", OTHER_ADDRESSES) else address,
                # Past the counters of one hour, an address is no longer told apart.
                "others": address == OTHER_ADDRESSES,
                "total": counter.total(),
                **{verdict: counter[verdict] for verdict in VERDICTS},
            }
            for address, counter in ranked[:sender_limit]
        ],
        senders_total=len(ranked),
        left_out=max(0, expected - kept),
        not_attributed=not_attributed,
        not_recorded=lost + _lost,
    )
