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

"""Integration event poller – checks for new events from integrations.

Handles `integration_event` assignment triggers by polling external APIs
for new data (emails, messages, etc.) and triggering matching assignments.

An assignment whose Graph subscription is active
(``services/graph_event_subscriptions.py``, marked by its ``graph_sub_wf:``
key) is skipped: its events arrive on
``POST /api/v1/integrations/notifications/microsoft``. When the subscription
cannot be created or lapses, the key goes and this poller reads on from the
last event notified (``advance_event_cursor``).

Which events a provider has, how each is read and with which credential is
declared by the provider (``integrations/poll_adapters/<provider>.py``).

Every event goes through the trigger's filter
(``services/integration_event_filters.py``) before a run is created.

Deduplication strategy:
  - Each polled message is tracked by its unique ID in a Redis set
  - Messages already seen are never re-processed
  - The set expires after 7 days to avoid unbounded growth
"""

from __future__ import annotations

import json
import logging
import time
from datetime import UTC, datetime
from typing import Any

import httpx
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.egress import EgressRoute, egress_client, egress_route
from app.core.redis import redis_client
from app.core.security import decrypt_value
from app.integrations.poll_adapter import CredentialRequest, PollRequest, poll_adapter, poll_adapters
from app.models.agent import Agent
from app.models.assignment import Assignment
from app.models.integration import Integration
from app.services import event_coalescing
from app.services.assignment_engine import (
    batched_wakes,
    full_queue_assignment_ids,
    trigger_or_queue_assignment,
)
from app.services.assignment_pause import (
    AssignmentOwnerDeactivatedError,
    owner_not_deactivated,
)
from app.services.event_poll_pages import CURSOR_TTL_SECONDS, HeldCursor, iso_instant, restore_cursor
from app.services.graph_event_subscriptions import CATCH_UP_KEY_PREFIX
from app.services.integration_credentials import agent_acting_user_id
from app.services.integration_event_filters import (
    event_filter_reason,
    needs_mailbox,
    reason_label,
    record_filter_reasons,
    record_filtered_events,
    trigger_filter,
    without_filter_signals,
)
from app.services.integration_user_credentials import connected_for_clause, reader_clause, resolve_token_holder
from app.services.relays import integration_egress_route
from app.services.slack_events import SEEN_SET_TTL_SECONDS, claim_seen, release_seen
from app.services.slack_events import seen_set_key as event_seen_set_key
from app.services.trigger_integration_access import (
    TriggerIntegrationVisibility,
    assignment_acting_user_id,
    log_unseen_trigger_integration,
    trigger_integration_id,
)

logger = logging.getLogger(__name__)

# How often each event type is polled (seconds), as each provider declares it.
POLL_INTERVALS: dict[str, int] = {
    "new_message": 300,
    **{event: seconds for _provider, adapter in poll_adapters() for event, seconds in adapter.intervals.items()},
}

_MAILBOX_TTL_SECONDS = 86400

# Pages one poll reads back to back while the provider has more; past
# them, the next tick reads on.
_MAX_PAGES_PER_POLL = 5
# Past this much of a tick, a poll reads no further page: a slow provider must
# not push the tick past the scheduler's 60 s interval. Every due assignment
# still reads its first page, and one cut short reads on next tick.
_POLL_TICK_BUDGET_SECONDS = 40.0
# When a poll last read a page, a backlog or a catch-up included: the
# ``event_poll:`` stamp is the interval gate and is written only once the poll
# caught up, so ``delivery_mode`` reads this one too and never shows a stale
# last poll while the pages keep creating runs (#1718).
POLL_READ_KEY_PREFIX = "event_poll_read:"


async def give_back_polled_event(
    redis: Redis,
    *,
    msg_id: str,
    cursor_key: str,
    cursor_before: str | None,
    seen_set_key: str | None = None,
    assignment_id: object = None,
) -> None:
    """Un-consume a polled event the poll could not dispatch now.

    The event leaves the seen set and the provider cursor this poll advanced
    is put back, so the next poll fetches it - and every event after it in
    this poll, which was never marked seen - again. The events this poll did
    dispatch stay seen and are skipped then: each event runs exactly once.

    An assignment's seen set is the sorted set it shares with the Slack events
    endpoint, released through ``release_seen`` (pass ``assignment_id``); a
    flow's is a plain set (pass ``seen_set_key``).
    """
    if msg_id:
        if assignment_id is not None:
            await release_seen(redis, assignment_id, msg_id)
        elif seen_set_key is not None:
            await redis.srem(seen_set_key, msg_id)
    await restore_cursor(redis, cursor_key, cursor_before)


async def _hand_back_batch(
    redis: Redis,
    *,
    msg_id: str,
    cursor_key: str,
    cursor_before: str | None,
    cursor_after: str | None,
    assignment_id: object,
    replay_unsafe: bool,
) -> None:
    """Give an assignment's polled event back, unless the rewind would run one twice.

    *replay_unsafe*: the batch holds an event without an id, which nothing in the
    seen set could skip on a second fetch. The cursor is left past the
    whole batch (*cursor_after*) instead, which leaves the events not dispatched yet
    unrun: logged, never duplicated.
    """
    if replay_unsafe:
        logger.warning(
            "Integration-event assignment %s: this poll holds an event without an id, so "
            "its events that cannot run now are not fetched again",
            assignment_id,
        )
        await restore_cursor(redis, cursor_key, cursor_after)
        return
    await give_back_polled_event(
        redis,
        msg_id=msg_id,
        cursor_key=cursor_key,
        cursor_before=cursor_before,
        assignment_id=assignment_id,
    )


async def _dispatch_poll_page(
    db: AsyncSession,
    redis: Redis,
    http: httpx.AsyncClient,
    *,
    wf: Assignment,
    agent: Agent,
    provider: str,
    event_type: str,
    access_token: str,
    integration_id: object,
    route: EgressRoute | None = None,
) -> tuple[int, str]:
    """Read one page of *wf*'s new events and start or queue a run for each.

    The poll itself follows the integration's *route* (its relay group);
    the runs it starts do not inherit it.

    Returns how many events were dispatched and what the poll does next:
    ``caught_up`` (stamp the poll), ``more`` (the provider has more new events
    past the page: read the next one), ``queue_full`` (the rest was given back,
    polled again once the queue has room), ``owner_paused`` / ``refused`` (given
    back, see below) or ``seeded``.
    """
    from fastapi import HTTPException

    from app.services.agentic_gate import refusal_code

    # Shared with the Slack events endpoint, which claims a message here before
    # triggering it in real time.
    seen_set_key = event_seen_set_key(wf.id)
    # Every provider poller advances this cursor before returning. Held back
    # (``HeldCursor``) and written once the batch was dispatched, so a restart
    # or an error in the middle fetches the rest again and the seen set skips
    # what already ran.
    cursor_key = f"event_cursor:{wf.id}"
    cursor_before = await redis.get(cursor_key)
    held_cursor = HeldCursor(redis, cursor_key, cursor_before)
    with egress_route(route):
        events = await _poll_provider(
            provider,
            event_type,
            access_token,
            wf,
            held_cursor,
            seen_set_key,
            http,
            integration_id=str(integration_id),
        )
    cursor_after = held_cursor.cursor
    # An event without an id could not be skipped on a second fetch: such a
    # batch keeps its cursor from the start and is dispatched -
    # never twice. With no event, the cursor the provider wrote (a first
    # poll's "from now") stands.
    replay_unsafe = any(not e.get("message_id") for e in events)
    cursor_pending = cursor_after != cursor_before
    if cursor_pending and (replay_unsafe or not events):
        await restore_cursor(redis, cursor_key, cursor_after)
        cursor_pending = False

    filter_config = trigger_filter(getattr(wf, "trigger_config", None))
    mailbox: set[str] | None = None
    filtered = 0
    reasons: dict[str, int] = {}
    # A dropped event is counted however the page ends.
    try:
        dispatched = 0
        for event_payload in events:
            msg_id = event_payload.get("message_id", "")
            # Atomic check-and-add to prevent duplicate triggers under concurrent
            # poll cycles
            if msg_id and not await claim_seen(redis, wf.id, msg_id):
                without_filter_signals(event_payload)
                continue

            # The trigger's filter, before any run or gate: a dropped event stays
            # seen and is only counted.
            if filter_config:
                if mailbox is None and needs_mailbox(filter_config):
                    with egress_route(route):
                        mailbox = await mailbox_addresses(redis, http, provider, access_token, str(integration_id))
                reason = event_filter_reason(event_type, event_payload, filter_config, mailbox=mailbox or ())
                if reason is not None:
                    filtered += 1
                    label = reason_label(reason)
                    reasons[label] = reasons.get(label, 0) + 1
                    logger.debug("Integration-event assignment %s: event %s filtered out (%s)", wf.id, msg_id, reason)
                    without_filter_signals(event_payload)
                    continue
            without_filter_signals(event_payload)

            event_trigger_context = {
                "type": "integration_event",
                "provider": provider,
                "event": event_type,
                "integration_id": integration_id,
                "message_id": msg_id or None,
                "triggered_at": datetime.now(UTC).isoformat(),
            }
            # A poller that coalesces its events (``event_coalescing``): the
            # dispatcher folds this one into a queued run of the same key.
            coalesce_key = event_coalescing.payload_key(event_payload)
            if coalesce_key:
                event_trigger_context[event_coalescing.CONTEXT_KEY] = coalesce_key
            try:
                # Started in a free slot, else queued: a polled event has a
                # cursor to fall back on, so it always waits in the queue rather
                # than being refused by the overlap guard, whatever
                # INTEGRATION_EVENT_QUEUE_ENABLED says.
                result = await trigger_or_queue_assignment(
                    wf,
                    agent,
                    event_payload,
                    db=db,
                    trigger_context=event_trigger_context,
                    overflow="reject",
                )
            except HTTPException as exc:
                owner_paused = isinstance(exc, AssignmentOwnerDeactivatedError)
                if refusal_code(exc) is None and not owner_paused:
                    raise
                # Refused in the window since the poll's check, or its owner
                # deactivated since the query picked it: give the event back,
                # and the provider cursor this poll advanced, so everything it
                # returned is fetched again once it may run. The events already
                # dispatched stay in the seen set and are not dispatched twice.
                await _hand_back_batch(
                    redis,
                    msg_id=msg_id,
                    cursor_key=cursor_key,
                    cursor_before=cursor_before,
                    cursor_after=cursor_after,
                    assignment_id=wf.id,
                    replay_unsafe=replay_unsafe,
                )
                return dispatched, "owner_paused" if owner_paused else "refused"
            if result.status == "queue_full":
                # The queue is full: give the event back, and the cursor, so a later
                # poll fetches it again (and what follows it).
                await _hand_back_batch(
                    redis,
                    msg_id=msg_id,
                    cursor_key=cursor_key,
                    cursor_before=cursor_before,
                    cursor_after=cursor_after,
                    assignment_id=wf.id,
                    replay_unsafe=replay_unsafe,
                )
                return dispatched, "queue_full"
            if coalesce_key:
                # Every event the coalesced one stands for is seen now: a page
                # read again past a backed-off cursor starts nothing twice.
                for covered in event_payload.get("covers") or []:
                    covered_id = covered.get("message_id") if isinstance(covered, dict) else None
                    if covered_id and covered_id != msg_id:
                        await claim_seen(redis, wf.id, covered_id)
            dispatched += 1

        # The whole batch was dispatched: the cursor moves past it.
        if cursor_pending:
            await restore_cursor(redis, cursor_key, cursor_after)
        if held_cursor.more and cursor_after != cursor_before:
            return dispatched, "more"
        return dispatched, "caught_up"
    finally:
        await record_filtered_events(wf.id, filtered)
        await record_filter_reasons(wf.id, reasons)


async def poll_integration_events(db: AsyncSession) -> int:
    """Poll for new integration events and trigger matching assignments.

    Called by the autonomous scheduler every 60 seconds. Tracks last-polled
    timestamps per assignment in Redis to respect poll intervals.

    Performance: uses a single shared httpx client for all external API
    calls within one tick, avoiding the overhead of creating/destroying
    TCP connections per assignment.
    """
    tick_started = time.monotonic()
    # Find all enabled integration_event assignments. One of a deactivated
    # owner (not company-managed) is not polled, so its cursor stays where it was.
    result = await db.execute(
        select(Assignment).where(
            Assignment.trigger_type == "integration_event",
            Assignment.enabled.is_(True),
            owner_not_deactivated(),
        )
    )
    assignments = result.scalars().all()
    triggered = 0
    redis = await redis_client()

    # Batch-load agents for all event assignments (avoid N+1)
    agent_ids = {wf.agent_id for wf in assignments if wf.agent_id}
    agents_map: dict = {}
    if agent_ids:
        agent_result = await db.execute(select(Agent).where(Agent.id.in_(agent_ids)))
        agents_map = {a.id: a for a in agent_result.scalars().all()}

    from app.services.agentic_gate import agentic_refusal, group_verdict

    visibility = TriggerIntegrationVisibility()
    # Read once per tick, by the first assignment due for a poll. One
    # whose queue fills during the tick hands its events back on the spot.
    full_queue_ids: set | None = None
    async with egress_client() as http:
        for wf in assignments:
            # Asked again per assignment (a cached read), before anything is
            # polled or claimed: an edition change mid-tick then leaves the
            # provider's events unread - polled once AI is back - instead of
            # marked seen with no run behind them.
            if await agentic_refusal(db) is not None:
                break
            # The person it runs as (``_execution_identity`` with no trigger):
            # with AI off for their group, nothing is polled for it - polled,
            # its events would only be handed back on every tick - and the
            # other assignments go on.
            owner = getattr(wf, "run_as_user_id", None) or getattr(wf, "user_id", None)
            if (await group_verdict(db, owner)).refusal is not None:
                continue
            try:
                config = wf.trigger_config or {}
                provider = config.get("provider", "")
                event_type = config.get("event", "")

                # A list of events (a webhook trigger such as GitHub's alerts) has no poller, which reads one
                # event type: skipped, never a dict lookup on a list (TypeError on every tick).
                if not provider or not event_type or not isinstance(event_type, str):
                    continue

                # Skip if a Graph subscription is active (real-time mode),
                # unless Graph said it missed notifications: then one poll
                # reads them back, the seen set skipping what already ran.
                sub_key = f"graph_sub_wf:{wf.id}"
                catch_up_key = f"{CATCH_UP_KEY_PREFIX}{wf.id}"
                catch_up = False
                if await redis.get(sub_key):
                    if not await redis.get(catch_up_key):
                        continue
                    catch_up = True

                # Check poll interval
                poll_key = f"event_poll:{wf.id}"
                last_poll = await redis.get(poll_key)
                interval = POLL_INTERVALS.get(event_type, 300)
                adapter = poll_adapter(provider)
                if adapter is not None and adapter.interval is not None:
                    interval = await adapter.interval(redis, wf.id, interval)
                if last_poll and not catch_up:
                    elapsed = datetime.now(UTC).timestamp() - float(last_poll)
                    if elapsed < interval:
                        continue

                # Its delivery queue is full: every event this poll read would be
                # handed back. Left unpolled and unstamped, the provider keeps
                # them for the first tick that finds room.
                if full_queue_ids is None:
                    full_queue_ids = await full_queue_assignment_ids(db, [a.id for a in assignments])
                if wf.id in full_queue_ids:
                    continue

                # Get the agent (batch-loaded)
                agent = agents_map.get(wf.agent_id)
                if not agent or not agent.enabled:
                    continue

                # Get the integration — prefer explicit binding from trigger config,
                # else the agent's binding, else its template binding resolved for
                # the user the automation runs as (#1378).
                integration_id, reader_id, skip = await _poll_integration(db, wf, agent, config)
                if not integration_id:
                    await note_poll_skip(redis, wf.id, skip)
                    continue

                # OAuth tokens are personal to whoever connected them: a bound
                # integration is polled on behalf of the agent, its owner the
                # acting identity for the ownership check; a template-resolved one
                # on behalf of the user it was resolved for.
                int_result = await db.execute(
                    select(Integration).where(
                        Integration.id == integration_id,
                        connected_for_clause(reader_id),
                        reader_clause(reader_id),
                    )
                )
                integration = int_result.scalar_one_or_none()
                # The owner's own account on a per_user integration.
                holder = await resolve_token_holder(db, integration, reader_id) if integration is not None else None
                access_token = (
                    await _poll_credential(provider, integration, holder, db=db, user_id=reader_id)
                    if integration is not None and holder is not None
                    else None
                )
                if not access_token:
                    await note_poll_skip(
                        redis,
                        wf.id,
                        f"no usable credential on integration {integration_id} for its reader"
                        if integration is not None
                        else f"integration {integration_id} is not connected or not readable for its reader",
                    )
                    continue
                await note_poll_skip(redis, wf.id, None)
                # The events go to a run acting as this user: delivered even
                # when they cannot see the integration they come from, and
                # said so. No acting user (an owner-less
                # company-managed assignment): the gate above alone.
                acting_user_id = assignment_acting_user_id(wf, agent)
                if acting_user_id is not None and not await visibility.sees(db, acting_user_id, integration.id):
                    log_unseen_trigger_integration(
                        "assignment",
                        wf.id,
                        integration_id=integration.id,
                        acting_user_id=acting_user_id,
                    )

                route = await integration_egress_route(db, integration)

                # Hand the pooled connection back before the external poll
                # HTTP call — this loop runs every scheduler tick and the
                # reads above would otherwise pin the tick session's
                # connection across sequential Graph/Slack/Google requests.
                # ``trigger_assignment`` below commits its
                # own writes.
                from app.core.database import release_db_connection_before_loop

                await release_db_connection_before_loop(db)

                # Page after page, oldest first, while the provider has more new
                # events than a page. The poll is stamped only once it
                # caught up: a backlog is read on the next tick, never a poll
                # interval later, and so is a page past the tick's budget.
                # The reconciler is woken once per page, not once per run.
                outcome = "more"
                for page in range(_MAX_PAGES_PER_POLL):
                    if page and time.monotonic() - tick_started >= _POLL_TICK_BUDGET_SECONDS:
                        break
                    async with batched_wakes():
                        dispatched, outcome = await _dispatch_poll_page(
                            db,
                            redis,
                            http,
                            wf=wf,
                            agent=agent,
                            provider=provider,
                            event_type=event_type,
                            access_token=access_token,
                            integration_id=integration_id,
                            route=route,
                        )
                    triggered += dispatched
                    if outcome in ("more", "caught_up", "seeded"):
                        await redis.set(f"{POLL_READ_KEY_PREFIX}{wf.id}", str(datetime.now(UTC).timestamp()), ex=86400)
                    if outcome != "more":
                        break
                if outcome == "refused":
                    break
                if outcome in ("caught_up", "seeded"):
                    await redis.set(poll_key, str(datetime.now(UTC).timestamp()), ex=86400)
                    if catch_up:
                        await redis.delete(catch_up_key)
                # ``owner_paused``: only this assignment is paused, and its poll
                # stamp is left alone like its cursor. ``queue_full`` / ``more``:
                # left unstamped, so the next tick reads on.

            except Exception as e:
                logger.warning("Event poll error for assignment %s: %r", wf.id, e, exc_info=True)

    return triggered


async def _poll_provider(
    provider: str,
    event_type: str,
    access_token: str,
    wf: Assignment,
    redis: Redis,
    seen_set_key: str,
    http: httpx.AsyncClient | None = None,
    *,
    integration_id: str | None = None,
) -> list[dict]:
    """Poll a specific provider for new events. Returns list of event payloads."""

    adapter = poll_adapter(provider)
    poll = adapter.polls.get(event_type) if adapter is not None else None
    if poll is not None:
        return await poll(
            PollRequest(
                event=event_type,
                credential=access_token,
                assignment=wf,
                redis=redis,
                http=http,
                integration_id=integration_id,
            )
        )

    # Unsupported provider/event — return empty
    logger.debug("No poller for %s/%s", provider, event_type)
    return []


#: Why the last poll of an assignment read nothing (a key per assignment, a day).
POLL_SKIP_KEY_PREFIX = "event_poll_skip:"
_POLL_SKIP_TTL_SECONDS = 86400


async def note_poll_skip(redis: Any, assignment_id: Any, reason: str | None) -> None:
    """Record (or clear, *reason* ``None``) why the poller skipped the assignment.

    ``graph_event_subscriptions.delivery_mode`` shows it next to the last poll,
    so a poll that never runs says why instead of "Last poll: never" alone.
    """
    key = f"{POLL_SKIP_KEY_PREFIX}{assignment_id}"
    try:
        if reason:
            await redis.set(key, reason[:300], ex=_POLL_SKIP_TTL_SECONDS)
        else:
            await redis.delete(key)
    except Exception as exc:
        logger.debug("Could not record the poll skip of assignment %s: %r", assignment_id, exc)


async def _poll_integration(db: Any, wf: Any, agent: Any, config: dict[str, Any]) -> tuple[Any, Any, str]:
    """``(integration_id, reader_id, "")`` the assignment is polled through, else ``(None, None, reason)``.

    The trigger's pinned integration or the agent's binding is read as the
    agent's owner, as before. An agent that reaches the provider only by
    template binding (the seeded agents) is polled through the integration
    its run-as user resolves at run time, read as that user; a seeded fleet
    automation with no run-as is never polled as the seed owner (#9188).
    """
    integration_id = trigger_integration_id(config, agent)
    if integration_id:
        return integration_id, agent_acting_user_id(agent), ""
    provider = str(config.get("provider") or "")
    from app.services.fleet_run_as import NO_RUN_AS_REASON, provisioning_user_id
    from app.services.trigger_provisioning import template_integration_id, uses_template

    if not uses_template(agent, provider):
        return None, None, f"no {provider} integration bound to the trigger or its agent"
    user_id = provisioning_user_id(wf, agent)
    if user_id is None:
        return None, None, NO_RUN_AS_REASON
    adapter = poll_adapter(provider)
    label = (adapter.label if adapter is not None else "") or provider
    resolved, reason = await template_integration_id(db, agent, provider, label, user_id)
    if not resolved:
        return None, None, reason
    return resolved, user_id, ""


async def _poll_credential(
    provider: str,
    integration: Integration,
    holder: Any,
    *,
    db: AsyncSession,
    user_id: Any = None,
) -> str | None:
    """The credential a poll of *provider* reads with; ``None`` when there is none.

    The holder's access token, unless the provider reads another one
    (``PollAdapter.credential``).
    """

    def access_token() -> str | None:
        return decrypt_value(holder.access_token_enc) if holder.access_token_enc else None

    adapter = poll_adapter(provider)
    if adapter is None or adapter.credential is None:
        return access_token()
    return await adapter.credential(
        CredentialRequest(provider=provider, integration=integration, access_token=access_token, db=db, user_id=user_id)
    )


async def mailbox_addresses(
    redis: Redis, http: httpx.AsyncClient | None, provider: str, token: str, integration_id: str
) -> set[str]:
    """The mailbox owner's addresses, for a ``to_me`` / ``cc_me`` filter (cached a day).

    Empty when they cannot be read: the filter then lets every mail through.
    """
    key = f"event_mailbox:{integration_id}"
    try:
        cached = await redis.get(key)
        if cached:
            return {str(a).lower() for a in json.loads(cached) if a}
    except Exception as exc:
        logger.debug("Could not read the mailbox addresses of integration %s: %r", integration_id, exc)
    client = http or egress_client()
    addresses: set[str] = set()
    try:
        adapter = poll_adapter(provider)
        if adapter is not None and adapter.mailbox_addresses is not None:
            addresses = await adapter.mailbox_addresses(client, token)
    except Exception as exc:
        logger.warning("Could not read the mailbox addresses of integration %s: %r", integration_id, exc)
    finally:
        if not http:
            await client.aclose()
    addresses = {a.strip().lower() for a in addresses if a.strip()}
    if addresses:
        try:
            await redis.set(key, json.dumps(sorted(addresses)), ex=_MAILBOX_TTL_SECONDS)
        except Exception as exc:
            logger.debug("Could not keep the mailbox addresses of integration %s: %r", integration_id, exc)
    return addresses


async def advance_event_cursor(redis: Redis, assignment_id: object, instant: object) -> None:
    """Move a Graph poll cursor up to *instant*, never back (a notified event).

    While a subscription delivers, the poller skips the assignment; a lapse
    then polls from the last event notified rather than from when the
    subscription started, and the seen set skips what already ran.
    """
    if not isinstance(instant, str) or not instant:
        return
    key = f"event_cursor:{assignment_id}"
    try:
        current = await redis.get(key)
        if isinstance(current, bytes):
            current = current.decode()
        if current and iso_instant(current) >= iso_instant(instant):
            return
        await redis.set(key, instant, ex=CURSOR_TTL_SECONDS)
    except Exception as exc:
        logger.debug("Could not advance the event cursor of assignment %s: %r", assignment_id, exc)


async def seed_event_cursor(redis: Redis, assignment_id: object) -> None:
    """Start a cursor from now unless one exists, so polling resumed after a
    subscription reads on from it instead of replaying the latest page."""
    try:
        await redis.set(
            f"event_cursor:{assignment_id}",
            datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            ex=CURSOR_TTL_SECONDS,
            nx=True,
        )
    except Exception as exc:
        logger.debug("Could not seed the event cursor of assignment %s: %r", assignment_id, exc)


async def merge_event_positions(redis: Redis, assignment_id: object, replaced_ids: list[Any]) -> None:
    """Let *assignment_id* poll on from where the assignments it replaces stopped (#6825).

    For cursors that are instants. It reads from the oldest cursor of them all, so
    an event one of them had not polled yet is fetched, and takes their claims, so
    one they already ran is skipped. The claims are written first: a failure in
    between leaves the cursor where it was.
    """
    key = f"event_cursor:{assignment_id}"
    cursors = []
    for value in [await redis.get(key), *[await redis.get(f"event_cursor:{replaced}") for replaced in replaced_ids]]:
        if value:
            cursors.append(value.decode() if isinstance(value, bytes) else str(value))
    claims: dict[Any, float] = {}
    for replaced in replaced_ids:
        claims.update(await redis.zrange(event_seen_set_key(replaced), 0, -1, withscores=True))
    if claims:
        await redis.zadd(event_seen_set_key(assignment_id), claims, nx=True)
        await redis.expire(event_seen_set_key(assignment_id), SEEN_SET_TTL_SECONDS)
    if cursors:
        await redis.set(key, min(cursors, key=iso_instant), ex=CURSOR_TTL_SECONDS)
