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

"""Platform events: what happens inside the platform, as assignment triggers.

An assignment with ``trigger_type = "platform_event"`` reacts to an event the
platform itself raises - a work item getting a note, changing status, being
claimed, released or completed; a run failing or being orphaned (its holder
gone with its worker); a background task ending - instead of polling for it
on a schedule::

    trigger_config = {
        "event": "work_item.note_added",      # one name, or a list of names
        "filter": {"correlation_key": "dev:x"},  # optional, dotted paths
        "scope": "own",                        # "own" (default), "fleet" or "all"
        "once": False,                         # True: a one-off watch
        "expires_at": "2026-11-02T09:00:00Z",  # optional deadline
        "role": "observer",                    # optional: watches, never works the object
    }

**Role.** ``role = "observer"`` declares that the assignment watches the
objects of its events (a supervisor reading a case lifecycle) without working
them. Delivery is unchanged; readers that ask who works an object (the CTEM
case page) leave observers out. Absent (or ``"worker"``), the assignment works
what it hears.

**One-off watch.** ``once = true`` makes the trigger a watch: the first event
that matches starts one run, and the subscription ends there. The delivery
writes ``fired_event_id`` and ``fired_at`` into the trigger config in the
same transaction as the run (under a row lock, so two events raised together
start one run), and the dispatcher skips a fired watch. Saving the trigger
config again (without ``fired_event_id``) arms it again.

**Deadline.** ``expires_at`` (an ISO 8601 date-time with its offset, ``Z``
for UTC) ends a subscription at that time: an event raised after it never
starts a run, standing trigger or one-off watch, and the check is made again
under the row lock at delivery. Saving the trigger with a later deadline (or
without one) brings it back.

**Publish.** :func:`publish` stamps an ``event_id`` and the event name on the
payload and emits it on the in-process :data:`~app.services.event_bus.event_bus`
(fire-and-forget, after the writer's commit). Every name of
:data:`PLATFORM_EVENTS` has one listener, :func:`dispatch`, registered by
:func:`register_listeners` on the first publish of the process (the web
workers, the scheduler and the task workers all raise events).

**Scope.** By default an assignment receives only the events of objects its
own agent takes part in: the agent created, owns, holds or is the parent of
the object (``participant_agent_ids`` of the payload). ``scope = "fleet"``
widens it to the events of every home member of the assignment agent's
fleet (the event's ``agent_id`` or one of its participants is a member),
membership read once per dispatch, so a member added or removed is honoured
without editing the trigger; an agent with no home fleet is refused at save
(:func:`fleet_scope_error`). ``scope = "all"`` is honoured only when the
assignment's owner is a platform administrator.

**Filter.** ``filter`` has the semantics of the ``integration_event`` payload
filter (:func:`~app.services.integration_event_filters.payload_filter_reason`):
each key a payload field (dotted path), each value the value wanted (list =
any of, object = subset). A plain value against a list-valued field holds when
it is one of the list's elements: ``{"fleet_impact.targets": "<agent
id>"}`` or ``["<agent id>", ...]`` matches an item whose targets include it.

**Platform-wide events.** ``platform.release.deployed`` is about the
platform itself, not an object an agent takes part in: every subscriber hears
it whatever its scope (:data:`PLATFORM_WIDE_EVENTS`). It is raised once per
build, by the process whose boot first recorded it (``services/platform_builds``),
with a stable event id.

**Task watches.** A one-off watch can also wake a background task of an
agent instead of an assignment run (``services/platform_event_task_watches``):
:func:`dispatch_event` delivers each event to the armed task watches after
the assignments.

**Flows.** A flow's ``trigger.platform_event`` node takes the same events
(``flow_triggers.dispatch_flow_platform_event``, after the assignments and
the task watches): one run per node and event, scoped to the flow owner's
objects and the objects its agent nodes take part in.

**Dispatch.** At once, through
:func:`~app.services.assignment_engine.trigger_or_queue_assignment` (the
integration-event path: bounded queue when every slot is taken). Dedupe per
(assignment, event id): the run carries ``dedup_key = platform_event:<event
id>:<assignment id>`` and a second delivery of the same event is refused as a
duplicate. An event about a work item that a live run of the same assignment
already holds is not a second run: a dated note goes on that item's
``claim_notes`` instead (the live-holder pattern of
``services/work_item_pull_requests.py``).

Everything here is best-effort: a failure is logged and never fails the
write that raised the event. A delivery to an assignment that errors (the
database pool exhausted, a dropped connection), or subscriptions that cannot
be read, is kept and delivered again with back-off by the scheduler tick
(``services/platform_event_retry``, #2101), and counted on the assignment
with its reason once abandoned: never lost without a trace.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from app.core.scopes import (
    ASSIGNMENT_SUBSCRIPTION_SCOPES,
    SUBSCRIPTION_SCOPE_ALL,
    SUBSCRIPTION_SCOPE_FLEET,
    SUBSCRIPTION_SCOPE_OWN,
)
from app.core.utils import format_exception_message, safe_uuid

logger = logging.getLogger(__name__)

#: The assignment trigger type.
TRIGGER_TYPE = "platform_event"
#: ``trigger_context.type`` of a run a platform event started.
CONTEXT_TYPE = "platform_event"
#: ``trigger_config.scope`` values (the subscription vocabulary of ``app.core.scopes``).
SCOPE_OWN = SUBSCRIPTION_SCOPE_OWN
SCOPE_ALL = SUBSCRIPTION_SCOPE_ALL
SCOPE_FLEET = SUBSCRIPTION_SCOPE_FLEET
#: ``trigger_config`` keys of a one-off watch: the flag, and the marks the first delivery writes.
ONCE_KEY = "once"
FIRED_EVENT_KEY = "fired_event_id"
FIRED_AT_KEY = "fired_at"
#: ``trigger_config`` key of the subscription's deadline (ISO 8601 date-time with its offset).
EXPIRES_AT_KEY = "expires_at"
#: ``trigger_config`` key of the assignment's role on its events, and its values.
ROLE_KEY = "role"
ROLE_OBSERVER = "observer"
ROLE_WORKER = "worker"
TRIGGER_ROLES: frozenset[str] = frozenset({ROLE_OBSERVER, ROLE_WORKER})
#: Dedupe window of a platform event's run (seconds).
DEDUP_WINDOW_SECONDS = 24 * 3600
#: Bound of a note text carried in a payload.
_NOTE_MAX_CHARS = 2000
#: Bound of a work item's blocked_reason carried in a payload.
_BLOCKED_REASON_MAX_CHARS = 500
#: Bound of an outcome preview carried in a payload.
_PREVIEW_MAX_CHARS = 500

_WORK_ITEM_KEYS = (
    "work_item_id",
    "correlation_key",
    "title",
    "status",
    "previous_status",
    "priority",
    "owner_agent_id",
    "created_by_agent_id",
    "claimed_by_agent_id",
    "holder_run_id",
    "note",
    "actor_agent_id",
    "actor_run_id",
    # The agents the item's completion concerns: filter on
    # fleet_impact.targets (an agent id, one of the list's elements)
    # and fleet_impact.kind.
    "fleet_impact.targets",
    "fleet_impact.kind",
    "fleet_impact.instructions",
    "result",
    # What a blocked item waits for, so a listener drops at zero tokens the
    # blocks that already name their release: blocked_reason (bounded),
    # blocked_on (the work item ids, null when none) and blocked_on_refs (the
    # kinds of the references not satisfied yet, null when none), e.g.
    # {"status": "blocked", "blocked_on_refs": {"exists": false}}.
    "blocked_reason",
    "blocked_on",
    "blocked_on_refs",
    # true on the status change a person's answer made (answer_work_item):
    # a decision listener hears the answer, not another release of the item.
    "answered",
    # The CTEM case the item is about, from its key or payload (null for any other item).
    "ctem_case_id",
)
_FRICTION_KEYS = (
    "friction_id",
    "kind",
    "tool",
    "run_id",
    "agent_id",
    "assignment_id",
    "work_item_id",
)
_RUN_KEYS = (
    "run_id",
    "agent_id",
    "assignment_id",
    "parent_run_id",
    "work_item_ids",
    "reason",
    "stop_reason",
    "partial",
    "lost_to_restarts",
    "resumed",
)
_TASK_KEYS = ("task_id", "agent_id", "parent_run_id", "work_item_id", "outcome_preview")
_A2A_DELEGATION_KEYS = (
    "delegation_id",
    "agent_id",
    "run_id",
    "assignment_id",
    "partner",
    "partner_task_id",
    "outcome",
    "succeeded",
    "work_item_id",
)

#: An A2A delegation whose calling run had ended got its answer (#12079).
A2A_DELEGATION_COMPLETED = "a2a.delegation.completed"
#: A partner told us a ticket a delegated task filed changed status (#2276).
A2A_TICKET_STATUS_CHANGED = "a2a.ticket.status_changed"
_A2A_TICKET_KEYS = (
    "delegation_id",
    "agent_id",
    "run_id",
    "partner",
    "partner_task_id",
    "work_item_id",
    "status",
    "previous_status",
)
_AGENT_ACCOUNT_KEYS = (
    "account_id",
    "provider",
    "agent_id",
    "conversation_id",
    "thread_id",
    "message_id",
    "internet_message_id",
    "sent_at",
)
_RELEASE_KEYS = (
    "version",
    "git_sha",
    "previous_version",
    "previous_git_sha",
    "first_seen_at",
    "release",
    "rollout_complete",
    "follow_up",
)
#: A CTEM case event carries the case id and its routing only (#11613, #857, #933): the
#: run reads the rest with get_ctem_case, under its own user's view of the case.
_CTEM_CASE_KEYS = (
    "case_id",
    "vertical",
    "state",
    "trigger_path",
    # The fleet that runs the case (#1390, services/ctem/cases/case_routing.py): the CTEM loop
    # unless an active use-case fleet takes the case's path.
    "owner_fleet",
)
#: ctem_case.validation_finished adds the OpenAEV delivery it reports (#918) and the window it closes (#3620).
_CTEM_CASE_VALIDATION_KEYS = (
    *_CTEM_CASE_KEYS,
    "openaev.event",
    "openaev.resource_type",
    "openaev.resource_id",
    # #6849: the re-test a case waited on, on another validation platform.
    "validation.provider",
    "validation.integration_id",
    "validation.result",
    "simulation_id",
    "scenario_id",
)
#: ctem_case.validation_started: the declared window of a validation or re-test run (#3620).
_CTEM_CASE_WINDOW_KEYS = (*_CTEM_CASE_KEYS, "simulation_id", "scenario_id", "agent_ids", "launched_by.agent_id")
#: A CTEM signal event carries the signal id and its routing only (#1409): the run reads the
#: read the signal with list_ctem_signals signal_id, under its own permissions.
_CTEM_SIGNAL_KEYS = (
    "signal_id",
    "trigger_path",
    "lens",
    "source_provider",
    "subject_kind",
    "verdict",
    "case_id",
    "pir_floor_met",
    "facts",
)
#: A training job event carries the job's plan fields and routing (``dev-docs/training.md`` >
#: Planning board): the run reads the whole item with get_training_job, as an administrator.
_TRAINING_JOB_KEYS = (
    "job_id",
    "name",
    "status",
    "previous_status",
    "stage",
    "priority",
    "runner_id",
    "base_model",
    "method",
    "evaluation_id",
    "planned_start_at",
    "verdict",
    "accepted",
)
_VIDEO_KEYS = (
    "job_kind",
    "job_id",
    "video_id",
    "scene_id",
    "title",
    "revision",
    "quality",
    "status",
    "findings_count",
    "file_id",
    "owner_user_id",
)

#: Every platform event an assignment may subscribe to, with the payload keys
#: its ``filter`` may name. Read by ``list_platform_events`` and the API.
PLATFORM_EVENTS: dict[str, dict[str, Any]] = {
    "work_item.note_added": {
        "description": "A progress note was added to a work item.",
        "filter_keys": _WORK_ITEM_KEYS,
    },
    "work_item.status_changed": {
        "description": "A work item's status changed (open, claimed, in_progress, blocked, done, cancelled).",
        "filter_keys": _WORK_ITEM_KEYS,
    },
    "work_item.claimed": {
        "description": "A work item was claimed by an agent or a run.",
        "filter_keys": _WORK_ITEM_KEYS,
    },
    "work_item.claim_released": {
        "description": "A work item's claim was released (its holder ended or gave it back).",
        "filter_keys": _WORK_ITEM_KEYS,
    },
    "work_item.completed": {
        "description": (
            "A work item reached done or cancelled. Also delivered to the agents its fleet_impact "
            "names (scope own: an impacted agent takes part); the payload carries fleet_impact and result."
        ),
        "filter_keys": _WORK_ITEM_KEYS,
    },
    "work_item.released": {
        "description": (
            "A blocked work item went back to open because the pull requests or issues "
            "it waited for (blocked_on_refs) merged or closed."
        ),
        "filter_keys": _WORK_ITEM_KEYS,
    },
    "work_item.wait_cycle": {
        "description": (
            "Blocked work items waited on each other (through blocked_on or a pull request a review item "
            "gates): the platform released the one blocked most recently. The payload's cycle names the "
            "items, the pull requests and the item released."
        ),
        "filter_keys": _WORK_ITEM_KEYS,
    },
    "work_item.release_exhausted": {
        "description": (
            "Inbox runs ended without completing a work item work_item_max_dispatch_attempts times: it is "
            "blocked and no longer dispatched. The payload names the runs (released_by_runs), the attempts and "
            "what still releases it (release_conditions, empty when nothing does): the owner's fleet decides."
        ),
        "filter_keys": _WORK_ITEM_KEYS,
    },
    "work_item.past_due": {
        "description": (
            "An open work item crossed its due date (services/work_item_past_due.py): raised once per item "
            "and due date by the scheduler tick (a new due_at crossed raises again); scheduled one-offs are "
            "left out. The payload carries due_at, overdue_seconds and needs_human (an open decision: nobody "
            "is reminded, its card raised at filing is the only notification; never ask again) and "
            "waits_on_case_decision (it waits on an open "
            "decision of its CTEM case alone, which got a note: file no card, #4388). Filter on owner_agent_id, "
            "correlation_key (starts_with), priority, needs_human or waits_on_case_decision."
        ),
        "filter_keys": (*_WORK_ITEM_KEYS, "due_at", "overdue_seconds", "needs_human", "waits_on_case_decision"),
    },
    "work_item.needs_human": {
        "description": (
            "A work item started waiting for a person: needs_human became true, or the blocked_reason "
            "of an item no agent owns changed. Raised once per transition; the payload carries "
            "blocked_reason and waiting_since."
        ),
        "filter_keys": _WORK_ITEM_KEYS,
    },
    "run.completed": {
        "description": (
            "A run completed: an assignment run, or a delegated child run (no assignment; parent_run_id "
            "names the run that delegated it). stop_reason names why a run stopped before its task was done "
            "(deadline, budget_exhausted, max_iterations, timeout, waiting_on_tasks...): the run still "
            "completes with a partial result; null when it ended on its own terms. partial is true exactly "
            "when stop_reason is set. resumes counts its resumes after worker restarts, resumed is true when "
            "it resumed at least once, completed_calls counts the tool calls its earlier attempts completed "
            "(replayed on resume; 0 for a run that never resumed, never its own call count); "
            "a resume alone never makes it partial or lost_to_restarts. actions counts every tool call the run "
            "made, its replayed calls included, and acted is true when it made at least one: filter acted "
            "to tell a working run from an idle one without get_run."
        ),
        "filter_keys": (*_RUN_KEYS, "actions", "acted"),
    },
    "run.failed": {
        "description": (
            "A run failed: an assignment run, or a delegated child run (no assignment; parent_run_id "
            "names the run that delegated it). A delegated child run whose background task was "
            "cancelled (by its parent run, the user or an administrator) is stored cancelled and "
            "raises it with reason cancelled and cancelled true; filter cancelled false for failures only. "
            "One cancelled after its task had started (its parent ended while it ran) carries partial true "
            "and completed_calls. "
            "A run whose deadline was reached after worker restarts, once it had worked, carries "
            "lost_to_restarts true, partial true, resumes and completed_calls (partial work may be staged); "
            "it is queued once more with a fresh budget. "
            "Any failed or cancelled run carries resumes, resumed and completed_calls from its resume history "
            "(completed_calls: the calls its earlier attempts completed, or a cancelled run's calls), and "
            "actions and acted: every tool call it made, as on run.completed. "
            "A run the engine dead-lettered after it worked (its deadline blown mid-run, its worker lost "
            "with no attempt left) keeps its log and actions and carries partial true, completed_calls "
            "and stop_reason (deadline when its deadline stopped it). "
            "An event-triggered run that expired in the queue before any worker started it is replayed once; "
            "when it is not (the assignment's replay_expired_runs is false, or it was already a replay) it "
            "says expired_before_start true: its event is lost."
        ),
        "filter_keys": (*_RUN_KEYS, "error", "cancelled", "expired_before_start", "actions", "acted"),
    },
    "run.orphaned": {
        "description": "A run or background task ended without finishing (its worker gone) while holding work items.",
        "filter_keys": _RUN_KEYS,
    },
    "run.suppressed": {
        "description": (
            "A pushed delivery (a webhook, a provider notification) found its assignment busy with a run already "
            "started while the event queue is off, so it did not run. It is recorded as a skipped run carrying "
            "its payload (run_id, stop_reason overlap_suppressed), listed with the lost runs of Platform Health "
            "and re-run from there. A delivery behind runs no worker has started yet is queued, never suppressed."
        ),
        "filter_keys": _RUN_KEYS,
    },
    "run.friction_recorded": {
        "description": (
            "A friction of a run was first recorded (a tool error, an approval pause, a resumed turn, or the "
            "agent's own record_friction): the fleet's orchestrator classifies and disposes of it."
        ),
        "filter_keys": _FRICTION_KEYS,
    },
    "run.completed_with_undisposed_frictions": {
        "description": "An assignment run ended leaving frictions with no disposition (their ids, count and kinds).",
        "filter_keys": (*_RUN_KEYS, "count", "kinds"),
    },
    A2A_DELEGATION_COMPLETED: {
        "description": (
            "An A2A partner finished work an agent delegated from a run that has since ended (the tool had "
            "handed back still_running): the answer is no longer resumed into that run. Heard by the "
            "delegating agent's assignments (scope own) for the person it ran for; the payload carries the "
            "partner, the task id, the outcome and a bounded preview. Collect the whole answer with the "
            "partner's tool, continue_task_id = partner_task_id and no message."
        ),
        "filter_keys": _A2A_DELEGATION_KEYS,
    },
    A2A_TICKET_STATUS_CHANGED: {
        "description": (
            "A partner pushed that a ticket (a work item on its side) filed by a task this agent delegated "
            "changed status. Heard by the delegating agent's assignments (scope own) for the person it ran "
            "for; ids and statuses only: read the ticket from the partner with its own tool."
        ),
        "filter_keys": _A2A_TICKET_KEYS,
    },
    "background_task.completed": {
        "description": "A background task completed.",
        "filter_keys": _TASK_KEYS,
    },
    "background_task.failed": {
        "description": "A background task failed.",
        "filter_keys": (*_TASK_KEYS, "error"),
    },
    "video.render.finished": {
        "description": "A whole render of a video ended ready (with its checks' findings count).",
        "filter_keys": _VIDEO_KEYS,
    },
    "video.render.failed": {
        "description": "A whole render of a video failed.",
        "filter_keys": (*_VIDEO_KEYS, "error"),
    },
    "video.scene_preview.finished": {
        "description": "A scene preview of a video ended ready.",
        "filter_keys": _VIDEO_KEYS,
    },
    "video.scene_preview.failed": {
        "description": "A scene preview of a video failed.",
        "filter_keys": (*_VIDEO_KEYS, "error"),
    },
    "video.clip.ready": {
        "description": "An AI shot ended ready.",
        "filter_keys": _VIDEO_KEYS,
    },
    "video.clip.failed": {
        "description": "An AI shot failed.",
        "filter_keys": (*_VIDEO_KEYS, "error"),
    },
    "video.music.ready": {
        "description": "An AI music track ended ready.",
        "filter_keys": _VIDEO_KEYS,
    },
    "video.music.failed": {
        "description": "An AI music track failed.",
        "filter_keys": (*_VIDEO_KEYS, "error"),
    },
    "agent_account.owner_sent": {
        "description": (
            "The owner of a mailbox agent account sent an email from that mailbox themselves (not the agent): "
            "clear the flag or star of the thread it answers. Heard by the account's agent (scope own) and its "
            "fleet (scope fleet), for the account's owner only; once per message."
        ),
        "filter_keys": _AGENT_ACCOUNT_KEYS,
    },
    "agent_account.message_failed": {
        "description": (
            "An agent account (mailbox or chat) failed on a message it was to handle: the agent's answer could "
            "not be read, the turn failed, the reply was refused or the email could not be flagged. Payload adds "
            "error. Heard by the account's agent (scope own) and its fleet (scope fleet), for the account's "
            "owner only; once per message."
        ),
        "filter_keys": (*_AGENT_ACCOUNT_KEYS, "error"),
    },
    "platform.release.deployed": {
        "description": (
            "A new build of the platform was first seen serving (once per build, whatever the number of "
            "pods): wait for a deployment on it instead of polling the release history. Payload adds "
            "covered_builds (builds first seen since the previous release and never released) and "
            "still_seen_builds (older builds still answering at the release) and rollout_complete (false "
            "when still_seen_builds is not empty: filter on rollout_complete true to retest only a build "
            "no older process serves beside). Every web and worker process keeps its build seen, so the "
            "event waits until no older build answers, at most 10 minutes; a build released with "
            "rollout_complete false raises a follow-up (follow_up true, rollout_complete true) once none "
            "does. Platform-wide: "
            "heard by every subscriber whatever its scope."
        ),
        "filter_keys": _RELEASE_KEYS,
    },
    "integration.version.changed": {
        "description": (
            "A connected OpenCTI, OpenAEV or OpenCRQ platform reported a version other than the one recorded, "
            "on its registration heartbeat (once per platform and upgrade; not on a first registration): wait "
            "for a module upgrade instead of polling its version. Payload: provider, platform_identifier, "
            "integration_id, previous_version, version, first_seen_at. Also raised when a connector of a "
            "connected OpenCTI reports another version (read every 5 minutes while a subscriber exists): "
            "the payload then adds component_kind, component_id, component_name, component_slug. "
            "Platform-wide: heard by every subscriber whatever its scope."
        ),
        "filter_keys": (
            "provider",
            "platform_identifier",
            "integration_id",
            "previous_version",
            "version",
            "first_seen_at",
            "component_kind",
            "component_id",
            "component_name",
            "component_slug",
        ),
    },
    "integration.connected": {
        "description": (
            "The person a sign-in handoff designated signed an integration in with their own account "
            "(once per sign-in; their sign-in access is already removed): run an acceptance test or enable "
            "what waited for the account. Payload: integration_id, integration_name, provider, signer "
            "(user id), requested_by (user id). Heard by the requesting agent's assignments."
        ),
        "filter_keys": ("integration_id", "provider", "signer", "requested_by"),
    },
    "platform.default_model_route.changed": {
        "description": (
            "A default model route of Settings > AI and models > Models (agent_default, routing, fallback, "
            "decision, image, embedding) changed provider or model, once per route and change, whatever the "
            "cause (settings_page, agent_tool, provider_deleted, env_provider_prune, system): watch the "
            "platform defaults without polling get_platform_ai_settings. Payload: route, before and after "
            "{provider_id, provider, model}, cause, actor_user_id; no credential. Platform-wide: heard by "
            "every subscriber whatever its scope."
        ),
        "filter_keys": (
            "route",
            "cause",
            "actor_user_id",
            "before.provider_id",
            "before.provider",
            "before.model",
            "after.provider_id",
            "after.provider",
            "after.model",
        ),
    },
    "ctem_case.opened": {
        "description": (
            "A CTEM case was opened from a confirmed, in-scope exposure signal (services/ctem/cases/case_open.py): "
            "start a fleet run from the case. Payload: case_id, vertical, state, trigger_path, owner_fleet "
            "(the fleet that runs it); read the "
            "case with get_ctem_case. Heard only when the user the subscription runs as sees the case "
            "(an administrator's scope all assignment running as itself hears every case)."
        ),
        "filter_keys": _CTEM_CASE_KEYS,
    },
    "ctem_case.reopened": {
        "description": (
            "A resolved or watched CTEM case reopened because a re-test failed: restart the remediation. "
            "Payload: case_id, vertical, state, trigger_path. Heard only by readers of the case."
        ),
        "filter_keys": _CTEM_CASE_KEYS,
    },
    "ctem_case.resolved": {
        "description": (
            "A CTEM case resolved, whatever the way (#3979): a passing validation, the source recompute, a "
            "retired asset or member, a rollback, a person or an agent; once per close, so a bulk close raises "
            "one per case. Payload: case_id, vertical, state, trigger_path, resolution_kind (fixed, not_exposed, "
            "mitigated, accepted_risk, dismissed, not_relevant, closed_by_decision, closed_at_source, retired). "
            'Filter on it, e.g. {"resolution_kind": "fixed"}. Heard only by readers of the case.'
        ),
        "filter_keys": (*_CTEM_CASE_KEYS, "resolution_kind"),
    },
    "ctem_case.sla_breached": {
        "description": (
            "An open CTEM case passed its SLA (once per case): escalate. Payload: case_id, vertical, "
            "state, trigger_path. Heard only by readers of the case."
        ),
        "filter_keys": _CTEM_CASE_KEYS,
    },
    "ctem_case.stalled": {
        "description": (
            "An open CTEM case waits on nobody (#1736): no open gate work item of the case, no armed "
            "ctem-loop-reminder timer and no case activity for CTEM_CASE_STALL_HOURS; raised by the case sweep "
            "once per stall window. Re-run the loop and end it on an ask to a named person with a due date, "
            "an armed reminder, or a terminal state. Payload: case_id, vertical, state, trigger_path. Heard only "
            "by readers of the case."
        ),
        "filter_keys": _CTEM_CASE_KEYS,
    },
    "ctem_case.retargeted": {
        "description": (
            "An upgrade CTEM case moved to a higher fixed version and its open decisions filed for the old "
            "one were flagged stale (#3484, #3882): cancel each with a note naming its replacement and file it "
            "again for the new version. Raised once per case and new version, only when a decision was "
            "flagged. Payload: case_id, vertical, state, trigger_path, from_version, to_version, decision_ids. "
            "Heard only by readers of the case."
        ),
        "filter_keys": (*_CTEM_CASE_KEYS, "from_version", "to_version"),
    },
    "ctem_case.deadline_at_risk": {
        "description": (
            "An open post-quantum readiness case covers a compliance requirement whose deadline is at risk "
            "(within a year) or passed while its endpoints still owe it (#3975): file one decision on the case. "
            "Raised by the case sweep once per case, requirement and status. Payload: case_id, vertical, state, "
            "trigger_path, requirement, requirement_status, deadline. Heard only by readers of the case."
        ),
        "filter_keys": (*_CTEM_CASE_KEYS, "requirement", "requirement_status"),
    },
    "ctem_case.owner_changed": {
        "description": (
            "A CTEM case changed owner (#4053): a person clicked Start, was assigned or "
            "cleared (owner_kind person, user ids; from_team and to_team the owning group ids, #5246), or "
            "the fleet running it switched under fleet case ownership (owner_kind fleet, owner tokens). Raised "
            "once per change, never for an owner written unchanged. Payload: case_id, vertical, state, "
            "trigger_path, owner_fleet, from_owner, to_owner, owner_kind, from_team, to_team. Heard only by "
            "readers of the case."
        ),
        "filter_keys": (*_CTEM_CASE_KEYS, "owner_kind", "from_owner", "to_owner", "from_team", "to_team"),
    },
    "ctem_case.rescope_requested": {
        "description": (
            "A person, a supervising run or the platform (a ticket detached, #5114) asked the loop to run again "
            "on one open CTEM case (#4353): a loop request, not a re-scope despite the name. update_ctem_case "
            "request_loop with a reason, written on the case history (loop_requested), once per case within "
            "10 minutes. Read the reason and the newest scoping note, "
            "run the loop from its next step. Payload: case_id, vertical, state, trigger_path, requested_by. "
            "Heard only by readers of the case."
        ),
        "filter_keys": (*_CTEM_CASE_KEYS, "requested_by"),
    },
    "ctem_case.check_requested": {
        "description": (
            "A person asked for a check of one open CTEM case from its page (#7377), once per case within 10 "
            "minutes: read the source again and record what it says. Its run reads and records only; what the case "
            "needs next is asked with update_ctem_case request_loop. Payload: case_id, vertical, state, "
            "trigger_path, requested_by. Heard only by readers of the case."
        ),
        "filter_keys": (*_CTEM_CASE_KEYS, "requested_by"),
    },
    "ctem_case.validation_started": {
        "description": (
            "A CTEM validation or re-test simulation was launched in OpenAEV (manage_openaev_scenario launch, "
            "services/ctem/validation/validation_window.py, #3620): the declared activity window, once per case waiting on "
            "the scenario or simulation, else once with case_id null; also written on the case history "
            "(validation_window). Match an EDR alert to it by device and time. Payload: the case fields (or "
            "case_id null), simulation_id, scenario_id, platform_url, assets [{id, name, hostname, agent_ids}], "
            "agent_ids, started_at, planned_end (UTC), launched_by {agent_id, run_id}. Heard only by readers of "
            "the case; a caseless window by holders of a CTEM right."
        ),
        "filter_keys": _CTEM_CASE_WINDOW_KEYS,
    },
    "ctem_case.validation_finished": {
        "description": (
            "An OpenAEV result a CTEM case waits on arrived (a simulation it references finished, a finding it "
            "holds changed or was deleted; services/ctem/cases/openaev_events.py), once per case and occurrence: read "
            "the result and write it on the case with record_ctem_case_validation. Payload: the case fields and "
            "openaev {event, resource_type, resource_id, platform_url}; for a simulation whose launch declared "
            "its window (#3620) also simulation_id, scenario_id, assets, started_at and finished_at, and raised "
            "with case_id null for a caseless launch. A re-test on another validation platform "
            "(services/ctem/validation/retest.py) carries validation {provider, integration_id, ref, result: passed | "
            "failed | inconclusive, detail} instead of openaev. Heard only by readers of the case."
        ),
        "filter_keys": _CTEM_CASE_VALIDATION_KEYS,
    },
    "ctem_case.retest_requested": {
        "description": (
            "The remediation ticket of an open CTEM case reached done in the declared ticketing system "
            "(services/ctem/ticketing/ticketing.py): run the re-test; the case closes on its result, never on the ticket. "
            "Payload: the case fields, ticket_integration, ticket_key. Heard only by readers of the case."
        ),
        "filter_keys": _CTEM_CASE_KEYS,
    },
    "ctem_case.opening_changed": {
        "description": (
            "An administrator turned CTEM case opening on or off (#1951, services/ctem/cases/case_opening.py). "
            "Off: no confirmed signal opens a case, they wait; on: the waiting signals open their cases "
            "at once. Payload: vertical, on, changed_by (user id), waiting (confirmed signals with no case)."
        ),
        "filter_keys": ("vertical", "on", "changed_by"),
    },
    "ctem_signal.recorded": {
        "description": (
            "A CTEM signal was seen for the first time (services/ctem/signals/signals.py), after the scope gate gave it "
            "its first verdict; a re-sighting raises nothing. Payload: signal_id, trigger_path, lens, "
            "source_provider, subject_kind, verdict (confirmed, to_validate, watchlist, discarded, or null when "
            "the gate did not run), case_id, pir_floor_met (a PIR score reached the policy threshold), "
            "facts (kev, epss_high, sighted, software_named, pir_flagged: true when the source's evidence says so, "
            "false is not a check); "
            "read the signal with list_ctem_signals signal_id. Heard only when the user the "
            "subscription runs as holds a CTEM view right or more (or is an administrator), read at delivery."
        ),
        "filter_keys": _CTEM_SIGNAL_KEYS,
    },
    "ctem_signal.triaged": {
        "description": (
            "The scope gate changed the verdict of a CTEM signal after its first sighting (an on-demand or "
            "bulk evaluation, services/ctem/scoping/scope_gate_store.py): confirmed, to_validate, watchlist or "
            "discarded. Payload: the signal fields, verdict and previous_verdict; facts.kev is also true when "
            "the gate knows the CVE as exploited from OpenCTI or OpenCRQ. Heard only by readers of "
            "the signal."
        ),
        "filter_keys": (*_CTEM_SIGNAL_KEYS, "previous_verdict"),
    },
    "training_job.planned": {
        "description": (
            "A training job was planned (created or duplicated as a draft) on the Training planning board "
            "(services/evaluation/training/plan.py): read it with get_training_job, which carries everything "
            "needed to deliver it (objective, model, data, runner and GPUs, evaluation, next action). Payload: "
            "the job fields (job_id, name, status, stage, priority, runner_id, base_model, method, "
            "evaluation_id, planned_start_at). Heard only by administrators (training jobs are theirs)."
        ),
        "filter_keys": _TRAINING_JOB_KEYS,
    },
    "training_job.due": {
        "description": (
            "A planned training job reached its planned start (raised once per planned start by the "
            "scheduler sweep): start it with start_training_job when its runner is free, else wait for "
            "training_job.status_changed on that runner. Payload: the job fields. Heard only by administrators."
        ),
        "filter_keys": _TRAINING_JOB_KEYS,
    },
    "training_job.status_changed": {
        "description": (
            "A training job changed status: queued (sent to its runner), running, completed, failed or "
            "cancelled; an ending frees its runner for the next planned job (next_training_job). Payload: the "
            "job fields, status and previous_status. Heard only by administrators."
        ),
        "filter_keys": _TRAINING_JOB_KEYS,
    },
    "training_job.scored": {
        "description": (
            "The evaluation finished scoring a completed job's held-out answers (once per job): the verdict "
            "(much_better, better, similar, worse, chaotic, or null when the scoring failed) and accepted "
            "(the verdict meets the job's acceptance verdict): deliver it with deliver_training_job, or plan "
            "another run. Payload: the job fields, verdict and accepted. Heard only by administrators."
        ),
        "filter_keys": _TRAINING_JOB_KEYS,
    },
    "training_job.delivered": {
        "description": (
            "A completed training job was delivered (its adapter handed over, with a delivery note): the plan "
            "item is done. Payload: the job fields. Heard only by administrators."
        ),
        "filter_keys": _TRAINING_JOB_KEYS,
    },
    "timer.due": {
        "description": (
            "A timer an agent armed with arm_timer reached its due time (services/platform_timers.py): "
            "act later on one object without a cron. Heard by the arming agent's assignments (scope own) "
            "for the person it ran for; never raised when its unless condition was met, at most once."
        ),
        "filter_keys": ("correlation_key", "timer_id", "due_at", "armed_by_run_id", "payload.*"),
    },
    "assignment.paused": {
        "description": (
            "An assignment was switched off (services/assignment_pause.py), raised once the pause is "
            "committed: reason auth_quarantine (repeated integration auth failures), stale_reference (a "
            "resource its integration reports missing), invalid_schedule (a cron that does not parse), and "
            "the other pause reasons (user_toggle, agent_tool, panic_stop, fleet_pause...). system is true for "
            "a pause nobody decided; a copy born switched off or a seeded row raises nothing. provider, "
            "integration_id, consecutive_failures and run_id are set when the engine knows them. Heard by "
            "the assignment's agent and, with scope fleet, by its fleet's orchestrator: filter reason or "
            "system true to watch the platform's own pauses."
        ),
        "filter_keys": (
            "assignment_id",
            "agent_id",
            "reason",
            "system",
            "provider",
            "integration_id",
            "consecutive_failures",
            "run_id",
            "is_company_managed",
        ),
    },
}

#: The events about the platform itself rather than an object someone takes
#: part in: a build belongs to no one and its version is shown to every user,
#: so a ``scope: own`` subscriber hears them too.
PLATFORM_WIDE_EVENTS: frozenset[str] = frozenset(
    {
        "platform.release.deployed",
        "platform.default_model_route.changed",
        "integration.version.changed",
        "ctem_case.opening_changed",
    }
)

#: The events about a training job (Training planning board).
TRAINING_JOB_EVENTS: tuple[str, ...] = (
    "training_job.planned",
    "training_job.due",
    "training_job.status_changed",
    "training_job.scored",
    "training_job.delivered",
)

#: The events about an object whose readers only the object's own view decides
#: (#933): a CTEM case is shared, its visibility is per viewer
#: (``services/ctem/reporting/cases_view``); a CTEM signal is read by administrators and
#: its recorder (#1409). Any scope may subscribe; each delivery is then
#: checked by :func:`can_read_object` with the identity the run executes as.
VIEWER_CHECKED_EVENTS: frozenset[str] = frozenset(
    {
        "ctem_case.opened",
        "ctem_case.reopened",
        "ctem_case.resolved",
        "ctem_case.sla_breached",
        "ctem_case.stalled",
        "ctem_case.retargeted",
        "ctem_case.deadline_at_risk",
        "ctem_case.owner_changed",
        "ctem_case.rescope_requested",
        "ctem_case.check_requested",
        "ctem_case.validation_started",
        "ctem_case.validation_finished",
        "ctem_case.retest_requested",
        "ctem_signal.recorded",
        "ctem_signal.triaged",
        # A training job is an administrator's object (dev-docs/training.md > Access).
        *TRAINING_JOB_EVENTS,
    }
)


def event_names(config: Mapping[str, Any] | None) -> list[str]:
    """The event names a ``platform_event`` trigger subscribes to."""
    raw = (config or {}).get("event")
    names = [raw] if isinstance(raw, str) else list(raw) if isinstance(raw, list) else []
    return [n for n in names if isinstance(n, str) and n in PLATFORM_EVENTS]


def trigger_config_error(trigger_type: object, trigger_config: object) -> str | None:
    """The refusal for a ``platform_event`` trigger as it will be saved, else ``None``."""
    if trigger_type != TRIGGER_TYPE:
        return None
    if not isinstance(trigger_config, dict):
        return "Invalid trigger_config: a platform_event trigger takes a JSON object."
    raw = trigger_config.get("event")
    names = [raw] if isinstance(raw, str) else raw if isinstance(raw, list) else None
    if not names:
        return "Invalid trigger_config: 'event' must name a platform event (see list_platform_events)."
    unknown = [n for n in names if not isinstance(n, str) or n not in PLATFORM_EVENTS]
    if unknown:
        return (
            f"Invalid trigger_config: unknown platform event(s) {unknown!r}; "
            f"known: {', '.join(sorted(PLATFORM_EVENTS))}."
        )
    flt = trigger_config.get("filter")
    if flt is not None and not isinstance(flt, dict):
        return "Invalid trigger_config: 'filter' must be a JSON object."
    scope = trigger_config.get("scope")
    if scope is not None and scope not in ASSIGNMENT_SUBSCRIPTION_SCOPES:
        return "Invalid trigger_config: 'scope' must be 'own', 'fleet' or 'all'."
    if not isinstance(trigger_config.get(ONCE_KEY, False), bool):
        return "Invalid trigger_config: 'once' must be true or false."
    role = trigger_config.get(ROLE_KEY)
    if role is not None and not (isinstance(role, str) and role in TRIGGER_ROLES):
        return "Invalid trigger_config: 'role' must be 'observer' or 'worker'."
    deadline = trigger_config.get(EXPIRES_AT_KEY)
    if deadline is not None and parse_deadline(deadline) is None:
        return (
            "Invalid trigger_config: 'expires_at' must be an ISO 8601 date-time with its offset, "
            "for example 2026-11-02T09:00:00Z."
        )
    return None


async def fleet_scope_error(trigger_type: object, trigger_config: object, agent_id: object) -> str | None:
    """The refusal for a ``scope: fleet`` trigger on an agent with no home fleet, else ``None``.

    Judged on the trigger as it will be saved, after :func:`trigger_config_error`.
    """
    if trigger_type != TRIGGER_TYPE or not isinstance(trigger_config, dict):
        return None
    if trigger_config.get("scope") != SCOPE_FLEET:
        return None
    from app.services.coordination_scope import read_home_fleet

    aid = safe_uuid(str(agent_id)) if agent_id else None
    if aid is not None and await read_home_fleet(aid) is not None:
        return None
    return (
        f"Invalid trigger_config: scope 'fleet' needs an agent with a home fleet; "
        f"agent {agent_id} is in none (use 'own', or add the agent to a fleet)."
    )


def parse_deadline(value: object) -> datetime | None:
    """*value* as an aware date-time, ``None`` when it is not an ISO 8601 date-time with an offset."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def expired(config: Mapping[str, Any] | None, now: datetime | None = None) -> bool:
    """Whether *config*'s deadline has passed (no deadline: never).

    A deadline that does not parse counts as passed: it was refused on save,
    so only a hand-edited row carries one, and a subscription with an unknown
    end is not delivered.
    """
    raw = (config or {}).get(EXPIRES_AT_KEY)
    if raw is None:
        return False
    deadline = parse_deadline(raw)
    return deadline is None or deadline <= (now or datetime.now(UTC))


def watch_fired(config: Mapping[str, Any] | None) -> bool:
    """Whether *config* is a one-off watch that already started its run."""
    config = config or {}
    return config.get(ONCE_KEY) is True and bool(config.get(FIRED_EVENT_KEY))


def rearm_watch(config: Any) -> Any:
    """*config* without the fired mark of its one-off watch: a copy's watch starts armed.

    A value that is not an object is returned unchanged.
    """
    if not isinstance(config, Mapping):
        return config
    return {k: v for k, v in config.items() if k not in (FIRED_EVENT_KEY, FIRED_AT_KEY)}


#: The platform events about CTEM signals and cases (#2441): offered and saved
#: only for a person with a CTEM view right or more.
CTEM_EVENT_PREFIXES: tuple[str, ...] = ("ctem_signal.", "ctem_case.")


def is_ctem_event(name: object) -> bool:
    """Whether *name* is a CTEM signal or case event (#2441)."""
    return isinstance(name, str) and name.startswith(CTEM_EVENT_PREFIXES)


def catalog(*, ctem: bool = True) -> list[dict[str, Any]]:
    """The platform events, sorted, each with its description and filter keys.

    *ctem* false leaves out the CTEM signal and case events (#2441): the catalog
    of a person with no CTEM right.
    """
    return [
        {"event": name, "description": spec["description"], "filter_keys": list(spec["filter_keys"])}
        for name, spec in sorted(PLATFORM_EVENTS.items())
        if ctem or not is_ctem_event(name)
    ]


async def ctem_event_error(trigger_type: object, trigger_config: object, user_id: object) -> str | None:
    """The refusal for a trigger naming a CTEM event when *user_id* holds no CTEM right (#2441).

    Judged on the trigger as it will be saved, after :func:`trigger_config_error`.
    """
    if trigger_type != TRIGGER_TYPE or not isinstance(trigger_config, dict):
        return None
    if not any(is_ctem_event(n) for n in event_names(trigger_config)):
        return None
    from app.services.ctem.core import access as ctem_access

    if await ctem_access.wires_ctem(user_id):
        return None
    return (
        "Invalid trigger_config: the CTEM signal and case events need a CTEM view right or more "
        f"for the person the assignment runs for. {ctem_access.NO_ACCESS_MESSAGE}"
    )


# -- Payload builders ------------------------------------------------------------


def _str(value: object) -> str | None:
    return str(value) if value is not None else None


def work_item_data(
    item: Any,
    *,
    previous_status: str | None = None,
    note: str | None = None,
    actor_agent_id: object = None,
    actor_run_id: object = None,
    actor_flow_id: object = None,
    completed: bool = False,
) -> dict[str, Any]:
    """The payload of a ``work_item.*`` event for *item* (a ``WorkItem`` row).

    *completed* builds the ``work_item.completed`` payload: the agents
    the item's fleet impact targets join its participants, so that event (and
    only that one) reaches them, and the payload carries the impact and the
    item's result.
    """
    from app.services.work_item_fleet_impact import effective_fleet_impact

    participants = {
        _str(getattr(item, "created_by_agent_id", None)),
        _str(getattr(item, "owner_agent_id", None)),
        _str(getattr(item, "claimed_by_agent_id", None)),
    }
    impact = effective_fleet_impact(item) if completed else None
    if impact:
        participants.update(impact["targets"])
    participants.discard(None)
    return {
        **_blocker_data(item),
        "work_item_id": _str(item.id),
        "correlation_key": getattr(item, "correlation_key", None),
        "title": getattr(item, "title", None),
        "status": getattr(item, "status", None),
        "previous_status": previous_status,
        "priority": getattr(item, "priority", None),
        "owner_agent_id": _str(getattr(item, "owner_agent_id", None)),
        "created_by_agent_id": _str(getattr(item, "created_by_agent_id", None)),
        "claimed_by_agent_id": _str(getattr(item, "claimed_by_agent_id", None)),
        "holder_run_id": _str(getattr(item, "claimed_by_run_id", None)),
        "note": (note or "")[:_NOTE_MAX_CHARS] or None,
        "actor_agent_id": _str(actor_agent_id),
        "actor_run_id": _str(actor_run_id),
        # The flow whose node wrote it: that flow's platform-event trigger
        # never hears it (no flow re-triggers itself on its own writes).
        "actor_flow_id": _str(actor_flow_id),
        "participant_agent_ids": sorted(participants),
        "fleet_impact": impact,
        "result": ((getattr(item, "result", None) or "")[:_NOTE_MAX_CHARS] or None) if completed else None,
        "object_type": "work_item",
        "object_id": _str(item.id),
        "user_id": _str(getattr(item, "user_id", None)),
        # Set for a personal item only: a company-managed or workspace item is shared.
        "personal_owner_id": (
            _str(getattr(item, "user_id", None))
            if not getattr(item, "is_company_managed", False) and getattr(item, "workspace_id", None) is None
            else None
        ),
        # A workspace item reaches only assignments whose owner can read the workspace.
        "workspace_id": _str(getattr(item, "workspace_id", None)),
        # The CTEM case the item is about (#6433): a listener orders one case's items by it.
        "ctem_case_id": _ctem_case_id(item),
    }


def _ctem_case_id(item: Any) -> str | None:
    """The CTEM case *item* names (``work_item_ctem_case.case_id_of``), ``None`` for any other item.

    Read from the key and the payload only, no query; never raises.
    """
    try:
        from app.services.work_item_ctem_case import case_id_of

        found = case_id_of(getattr(item, "correlation_key", None), getattr(item, "payload", None))
    except Exception:
        return None
    return str(found) if found is not None else None


def _blocker_data(item: Any) -> dict[str, Any]:
    """What *item* waits for, bounded: ``blocked_reason``, ``blocked_on``, ``blocked_on_refs``.

    ``blocked_on`` is the list of work item ids it waits for and
    ``blocked_on_refs`` the sorted kinds of its references not satisfied yet
    (``pull_request``, ``issue``, ``deployment``, ``workflow_run``); each is
    ``None`` when empty, so a filter's ``exists: false`` holds on an item that
    names no release. A malformed column reads as absent, never raises.
    """
    from app.services.work_item_blocked_refs import open_refs

    reason = getattr(item, "blocked_reason", None)
    reason = reason.strip()[:_BLOCKED_REASON_MAX_CHARS] if isinstance(reason, str) else ""
    raw_on = getattr(item, "blocked_on", None)
    blocked_on = [str(i) for i in raw_on if i] if isinstance(raw_on, list) else []
    raw_refs = getattr(item, "blocked_on_refs", None)
    pending = open_refs(raw_refs if isinstance(raw_refs, list) else None)
    kinds = sorted({str(r.get("kind") or "pull_request") for r in pending})
    return {
        "blocked_reason": reason or None,
        "blocked_on": blocked_on or None,
        "blocked_on_refs": kinds or None,
    }


def agent_account_message_data(account: Any, event: Any) -> dict[str, Any]:
    """The payload of an ``agent_account.*`` event: *account* (an ``AgentAccount``), *event* (an ``AccountEvent``).

    The account is personal: only its owner's assignments hear it, and its
    agent is the participant a ``scope: own`` subscriber matches.
    """
    agent_id = _str(getattr(account, "agent_id", None))
    created = getattr(event, "created_at", None)
    return {
        "account_id": _str(account.id),
        "provider": getattr(account, "provider", None),
        "agent_id": agent_id,
        "conversation_id": getattr(event, "conversation_id", None),
        "thread_id": getattr(event, "thread_id", None),
        "message_id": getattr(event, "message_id", None),
        "internet_message_id": getattr(event, "internet_message_id", None),
        "subject": getattr(event, "conversation_name", None),
        "sent_at": created.isoformat() if isinstance(created, datetime) else None,
        "participant_agent_ids": [agent_id] if agent_id else [],
        "object_type": "agent_account",
        "object_id": _str(account.id),
        "user_id": _str(getattr(account, "user_id", None)),
        "personal_owner_id": _str(getattr(account, "user_id", None)),
    }


def run_data(
    *,
    run_id: object,
    agent_id: object,
    assignment_id: object = None,
    parent_run_id: object = None,
    parent_agent_id: object = None,
    work_item_ids: Iterable[object] = (),
    reason: str | None = None,
    error: str | None = None,
    stop_reason: str | None = None,
    participant_agent_ids: Iterable[object] = (),
    workspace_ids: Iterable[object] = (),
    personal_owner_ids: Iterable[object] = (),
    lost_to_restarts: Mapping[str, Any] | None = None,
    cancelled_after_work: Mapping[str, Any] | None = None,
    cancelled_completed_calls: int | None = None,
    prior_work: tuple[int, int] | None = None,
    expired_before_start: bool = False,
    actions: int | None = None,
    dead_letter_work: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The payload of a ``run.*`` event.

    *actions*: the tool calls the run recorded (``AssignmentRun.actions_taken``, or the calls of a
    delegated child run's log, :func:`actions_in_log`), #4547. A resumed attempt replays its earlier
    attempts' history before its loop, so its record already holds their calls: the event says
    ``actions`` = the larger of the record and ``completed_calls``, never their sum, and ``acted``
    true when it is above zero. ``completed_calls`` keeps its meaning: the calls of the earlier
    attempts (or of a cancelled run), never the run's own count.

    *expired_before_start*: a failed event run that expired in the queue before any worker started it
    and was not replayed (#4347): its event is lost, said ``expired_before_start`` true.

    *prior_work*: ``(resumes, completed calls)`` of the run's earlier attempts, read off its record
    whatever ended it (#4228, #4266): ``resumes``, ``resumed`` and ``completed_calls`` say them on a
    completed, failed or cancelled run alike, so a resumed run never reads ``resumes: 0``. On a failed
    run ``partial`` is also true when calls completed; a completed or cancelled run is never marked
    partial (nor lost to restarts) only because it resumed.

    *lost_to_restarts*: a failed run whose deadline was reached after worker restarts, once it had
    worked (#3378): ``{"resumes": N, "completed_calls": N}``. The event then says ``lost_to_restarts``
    true, ``partial`` true (its earlier attempts may have staged work), ``resumes`` and
    ``completed_calls``, so a listener tells it from a run that never ran.

    *cancelled_after_work*: a delegated child run cancelled after its task had started, its parent
    ended while it was running (#3574): ``{"completed_calls": N}``. The event says ``partial`` true
    and ``completed_calls``, never the zero of a task that never ran.

    *cancelled_completed_calls*: a run ended ``cancelled`` after its task's turn
    had started (#3568): the tool calls it completed. The event carries them as
    ``completed_calls``, with ``partial`` true when at least one completed (its
    work so far is kept on the task).

    *dead_letter_work*: a run the orchestration engine dead-lettered after its attempt
    worked (#5133): ``{"completed_calls": N, "stop_reason": "deadline" | None}``. The event
    says ``partial`` true, those ``completed_calls`` (its own attempt's, kept on its record)
    and its ``stop_reason``, so a run its deadline stopped mid-work never reads idle.
    """
    lost = dict(lost_to_restarts) if isinstance(lost_to_restarts, Mapping) else None
    worked = dict(cancelled_after_work) if isinstance(cancelled_after_work, Mapping) else None
    cancelled_calls = (
        max(0, int(cancelled_completed_calls or 0)) if reason == "cancelled" and cancelled_completed_calls else 0
    )
    if lost is not None:
        completed_calls = int(lost.get("completed_calls") or 0)
    elif worked is not None:
        completed_calls = max(int(worked.get("completed_calls") or 0), cancelled_calls)
    else:
        completed_calls = cancelled_calls
    prior_resumes, prior_calls = prior_work if prior_work is not None else (0, 0)
    prior_resumes, prior_calls = max(0, int(prior_resumes or 0)), max(0, int(prior_calls or 0))
    completed_calls = max(completed_calls, prior_calls)
    dead = dict(dead_letter_work) if isinstance(dead_letter_work, Mapping) and reason == "failed" else None
    dead_calls = max(0, int(dead.get("completed_calls") or 0)) if dead is not None else 0
    completed_calls = max(completed_calls, dead_calls)
    if dead is not None and not stop_reason and isinstance(dead.get("stop_reason"), str):
        stop_reason = dead["stop_reason"]
    total_actions = max(max(0, int(actions or 0)), completed_calls)
    resumes = max(int(lost.get("resumes") or 0) if lost is not None else 0, prior_resumes)
    participants = {_str(a) for a in (agent_id, parent_agent_id, *participant_agent_ids)}
    participants.discard(None)
    return {
        "run_id": _str(run_id),
        "agent_id": _str(agent_id),
        "assignment_id": _str(assignment_id),
        "parent_run_id": _str(parent_run_id),
        "work_item_ids": [str(i) for i in work_item_ids],
        "reason": reason,
        "error": (error or "")[:_PREVIEW_MAX_CHARS] or None,
        # Why a completed run stopped before its task was done (the run's
        # stop_reason: deadline, budget, iteration cap...); None otherwise.
        "stop_reason": stop_reason,
        # A completed run that stopped before its task was done, said outright:
        # a listener never has to know the list of unfinished stop reasons. A
        # run failed on a deadline lost to restarts after it worked too (#3378).
        # A cancelled run that had worked (#3574) or completed calls (#3568) too.
        "partial": bool(stop_reason)
        or lost is not None
        or worked is not None
        or cancelled_calls > 0
        or dead_calls > 0
        or (reason == "failed" and prior_calls > 0),
        "lost_to_restarts": lost is not None,
        # An event run that expired before any worker started it, not replayed (#4347).
        "expired_before_start": bool(expired_before_start),
        "resumes": resumes,
        # The run was resumed at least once after a worker restart (#4266): filter on it.
        "resumed": resumes > 0,
        "completed_calls": completed_calls,
        # Every tool call the run made, replayed ones included (#4547): an idle run says 0.
        "actions": total_actions,
        "acted": total_actions > 0,
        # A run stopped on purpose (its task cancelled, #2721), not a failure.
        "cancelled": reason == "cancelled",
        # The agent whose run it is raised the event (ignore_self_triggered_events).
        "actor_agent_id": _str(agent_id),
        "participant_agent_ids": sorted(participants),
        "object_type": "run",
        "object_id": _str(run_id),
        # The workspaces of the items the run held: visibility is checked on each.
        "workspace_ids": sorted({str(w) for w in workspace_ids if w}),
        # The owners of the personal items the run held: only their assignments see it.
        "personal_owner_ids": sorted({str(u) for u in personal_owner_ids if u}),
    }


def actions_in_log(messages: Iterable[Any] | None) -> int:
    """The tool calls a serialised run log holds (``AssignmentRun.messages``), #4547.

    Each answered call counts once; a call the tool-call budget cut (its answer tagged
    ``not_run``) never ran and is not counted, as :func:`assignment_engine._actions_taken` reads it.
    """
    count = 0
    for message in messages or ():
        if isinstance(message, Mapping) and message.get("role") == "tool" and not message.get("not_run"):
            count += 1
    return count


def friction_data(friction: Mapping[str, Any], *, user_id: object = None) -> dict[str, Any]:
    """The payload of ``run.friction_recorded``, from a serialised friction (``services/frictions.py``).

    *user_id* is the person the friction was recorded for: only that person's
    assignments hear it (the evidence may quote what the run read).
    """
    agent_id = _str(friction.get("agent_id"))
    return {
        "friction_id": _str(friction.get("id")),
        "kind": friction.get("kind"),
        "tool": friction.get("tool") or "",
        "evidence": (friction.get("evidence") or "")[:_PREVIEW_MAX_CHARS],
        "run_id": _str(friction.get("run_id")),
        "agent_id": agent_id,
        "assignment_id": _str(friction.get("assignment_id")),
        "work_item_id": _str(friction.get("work_item_id")),
        "actor_agent_id": agent_id,
        "participant_agent_ids": [agent_id] if agent_id else [],
        "object_type": "friction",
        "object_id": _str(friction.get("id")),
        "personal_owner_ids": [str(user_id)] if user_id else [],
    }


def undisposed_frictions_data(
    *,
    run_id: object,
    agent_id: object,
    assignment_id: object = None,
    friction_ids: Iterable[object] = (),
    kinds: Iterable[object] = (),
    run_keys: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The payload of ``run.completed_with_undisposed_frictions``; ``kinds`` lists the undisposed kinds.

    *run_keys*: the run keys of the run's own ``run.completed`` / ``run.failed`` payload
    (``assignment_engine.run_event_data``), so this event says the same ``actions``, ``resumes``,
    ``partial``, ``stop_reason`` and scope as they do (#4797). Without them (the run could not be
    read) the run keys are those of :func:`run_data` with no counter.
    """
    ids = [str(i) for i in friction_ids]
    if run_keys is not None:
        data = dict(run_keys)
    else:
        data = run_data(run_id=run_id, agent_id=agent_id, assignment_id=assignment_id)
    data["reason"] = "undisposed_frictions"
    data["error"] = None
    data["count"] = len(ids)
    data["friction_ids"] = ids
    data["kinds"] = sorted({str(k) for k in kinds})
    return data


def a2a_delegation_data(
    *,
    delegation_id: object,
    agent_id: object,
    user_id: object,
    run_id: object = None,
    assignment_id: object = None,
    partner: str | None = None,
    partner_task_id: str | None = None,
    outcome: str | None = None,
    succeeded: bool = False,
    detail: str | None = None,
    result_preview: str | None = None,
    work_item_id: object = None,
) -> dict[str, Any]:
    """The payload of ``a2a.delegation.completed``: a personal object of the delegating person.

    *work_item_id* is the durable ask of a consult that was cut (#6768): the run
    dispatched for it collects the task.
    """
    agent = _str(agent_id)
    return {
        "delegation_id": _str(delegation_id),
        "agent_id": agent,
        "run_id": _str(run_id),
        "assignment_id": _str(assignment_id),
        "partner": (partner or "")[:200] or None,
        "partner_task_id": partner_task_id,
        "outcome": outcome,
        "succeeded": bool(succeeded),
        "detail": (detail or "")[:_PREVIEW_MAX_CHARS] or None,
        "result_preview": (result_preview or "")[:_PREVIEW_MAX_CHARS] or None,
        "work_item_id": _str(work_item_id),
        # Raised by the platform on the partner's behalf, not by the agent:
        # its own assignments must hear it (ignore_self_triggered_events).
        "actor_agent_id": None,
        "participant_agent_ids": [agent] if agent else [],
        "object_type": "a2a_delegation",
        "object_id": _str(delegation_id),
        "user_id": _str(user_id),
        "personal_owner_id": _str(user_id),
    }


def a2a_ticket_status_data(
    *,
    delegation_id: object,
    agent_id: object,
    user_id: object,
    run_id: object = None,
    partner: str | None = None,
    partner_task_id: str | None = None,
    work_item_id: str,
    status: str,
    previous_status: str | None = None,
) -> dict[str, Any]:
    """The payload of ``a2a.ticket.status_changed``: ids and statuses, a personal object of the delegating person."""
    agent = _str(agent_id)
    return {
        "delegation_id": _str(delegation_id),
        "agent_id": agent,
        "run_id": _str(run_id),
        "partner": (partner or "")[:200] or None,
        "partner_task_id": partner_task_id,
        "work_item_id": work_item_id,
        "status": status,
        "previous_status": previous_status,
        # Raised on the partner's behalf: the agent's own assignments must hear it.
        "actor_agent_id": None,
        "participant_agent_ids": [agent] if agent else [],
        "object_type": "a2a_delegation",
        "object_id": _str(delegation_id),
        "user_id": _str(user_id),
        "personal_owner_id": _str(user_id),
    }


def background_task_data(
    *,
    task_id: object,
    agent_id: object,
    parent_run_id: object = None,
    parent_agent_id: object = None,
    outcome: str | None = None,
    error: str | None = None,
    work_item_id: object = None,
) -> dict[str, Any]:
    """The payload of a ``background_task.*`` event.

    *work_item_id* is the work item the spawning run was dispatched for, when
    it was an inbox run (#2215): a listener filters on it.
    """
    participants = {_str(agent_id), _str(parent_agent_id)}
    participants.discard(None)
    return {
        "task_id": _str(task_id),
        "agent_id": _str(agent_id),
        "parent_run_id": _str(parent_run_id),
        "work_item_id": _str(work_item_id),
        "outcome_preview": (outcome or "")[:_PREVIEW_MAX_CHARS] or None,
        "error": (error or "")[:_PREVIEW_MAX_CHARS] or None,
        # The agent that ran the task raised the event (ignore_self_triggered_events).
        "actor_agent_id": _str(agent_id),
        "participant_agent_ids": sorted(participants),
        "object_type": "background_task",
        "object_id": _str(task_id),
    }


def assignment_paused_data(
    *,
    assignment_id: object,
    assignment_name: str | None,
    agent_id: object,
    reason: str,
    system: bool,
    details: str | None = None,
    paused_by_label: str | None = None,
    owner_user_id: object = None,
    is_company_managed: bool = False,
    provider: str | None = None,
    integration_id: object = None,
    consecutive_failures: int | None = None,
    run_id: object = None,
) -> dict[str, Any]:
    """The payload of ``assignment.paused`` (#4416): the assignment, its agent, why and by whom.

    A personal assignment's pause reaches only its owner's assignments; a
    company-managed one has no personal owner. The platform raises it, never
    the agent: ``actor_agent_id`` is ``None`` so the agent's own listeners hear
    it under ``ignore_self_triggered_events``.
    """
    agent = _str(agent_id)
    return {
        "assignment_id": _str(assignment_id),
        "assignment_name": (assignment_name or "")[:200] or None,
        "agent_id": agent,
        "reason": reason,
        "system": bool(system),
        "details": (details or "")[:_PREVIEW_MAX_CHARS] or None,
        "paused_by_label": (paused_by_label or "")[:200] or None,
        "is_company_managed": bool(is_company_managed),
        "provider": provider or None,
        "integration_id": _str(integration_id),
        "consecutive_failures": int(consecutive_failures) if consecutive_failures is not None else None,
        "run_id": _str(run_id),
        "actor_agent_id": None,
        "participant_agent_ids": [agent] if agent else [],
        "object_type": "assignment",
        "object_id": _str(assignment_id),
        "user_id": _str(owner_user_id),
        "personal_owner_id": None if is_company_managed else _str(owner_user_id),
    }


# -- Publish ---------------------------------------------------------------------


async def publish(name: str, data: Mapping[str, Any], *, event_id: str | None = None) -> str | None:
    """Raise platform event *name* with *data*; its ``event_id``, ``None`` when unknown.

    Call it after the write that raised it is committed. Never raises. A
    publisher that may report the same occurrence twice passes a stable
    *event_id* (derived from the object and its state): the dispatcher's
    dedupe per (assignment, event id) then starts one run.
    """
    if name not in PLATFORM_EVENTS:
        logger.warning("Platform event %r is not in the catalog: not published", name)
        return None
    from app.services.event_bus import event_bus

    # The bus is in-process and events are raised in every process that writes
    # (web, scheduler, workers): the process that publishes dispatches.
    register_listeners()
    event_id = event_id or str(uuid.uuid4())
    payload = {
        **dict(data),
        "event": name,
        "event_id": event_id,
        # A publisher that raises an event after its commit may name when the fact happened (a case's
        # creation, pending_events.case_data): that time wins over the time it is raised.
        "occurred_at": str(data.get("occurred_at") or datetime.now(UTC).isoformat()),
    }
    try:
        await event_bus.emit(name, payload)
    except Exception as exc:  # the bus never raises, but a publisher must not fail its writer
        logger.warning("Platform event %s not published: %s", name, format_exception_message(exc))
        return None
    return event_id


async def publish_many(events: Iterable[tuple[str, Mapping[str, Any]]]) -> None:
    """:func:`publish` each ``(name, data)`` in order."""
    for name, data in events:
        await publish(name, data)


# -- Scope and match -------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Subscription:
    """What dispatch needs of one subscribed assignment."""

    assignment_id: uuid.UUID
    agent_id: uuid.UUID
    events: tuple[str, ...]
    filter: Mapping[str, Any]
    scope_all: bool
    #: The assignment's owner: a personal object's events reach only its owner's assignments.
    user_id: uuid.UUID | None = None
    #: The user the assignment runs as, when not its owner: must read a workspace object too.
    run_as_user_id: uuid.UUID | None = None
    #: A one-off watch: the first matching event starts one run, then the subscription ends.
    once: bool = False
    #: ``scope: fleet``: the home members of the agent's fleet, read at dispatch
    #: (:func:`_fleet_members`); empty for any other scope or an agent in no fleet.
    fleet_agent_ids: frozenset[str] = frozenset()


def is_platform_wide(payload: Mapping[str, Any]) -> bool:
    """Whether *payload* is a platform-wide event (:data:`PLATFORM_WIDE_EVENTS`): every scope hears it."""
    return payload.get("event") in PLATFORM_WIDE_EVENTS


def personal_owners(payload: Mapping[str, Any]) -> set[str]:
    """The users a personal object of *payload* belongs to (empty: a shared object)."""
    return {str(o) for o in (payload.get("personal_owner_id"), *(payload.get("personal_owner_ids") or ())) if o}


def touched_workspaces(payload: Mapping[str, Any]) -> set[str]:
    """The workspaces an event with *payload* touches: its reader must read each one."""
    return {str(w) for w in (payload.get("workspace_id"), *(payload.get("workspace_ids") or ())) if w}


def is_viewer_checked(payload: Mapping[str, Any]) -> bool:
    """Whether *payload* is about an object whose own view decides its readers (:data:`VIEWER_CHECKED_EVENTS`)."""
    return payload.get("event") in VIEWER_CHECKED_EVENTS


def in_scope(sub: Subscription, payload: Mapping[str, Any]) -> bool:
    """Whether *sub* may see an event with *payload*.

    A viewer-checked event passes here whatever the scope: :func:`can_read_object`
    then decides with the identity the run executes as.
    """
    if sub.scope_all or is_platform_wide(payload) or is_viewer_checked(payload):
        return True
    # A personal object (a work item filed by a user) reaches only that user's
    # assignments: naming another user's agent as its owner does not wake it,
    # unless a grant lets that person hand it the item (:func:`handed_agents`).
    owners = personal_owners(payload)
    if owners and owners != {str(sub.user_id)}:
        return False
    participants = {str(a) for a in payload.get("participant_agent_ids") or ()}
    if sub.fleet_agent_ids:
        agent = payload.get("agent_id")
        return bool(sub.fleet_agent_ids & (participants | ({str(agent)} if agent else set())))
    return str(sub.agent_id) in participants


def is_handed(sub: Subscription, handed: Mapping[str, str]) -> bool:
    """Whether *sub* listens for an agent the work item was handed to (:func:`handed_agents`).

    *handed* maps each such agent to its owner: only the automations of that
    owner, run as them, hear it. Under ``scope: fleet`` the agent may be any
    home member of the subscriber's fleet the same person owns.
    """
    if sub.run_as_user_id and sub.run_as_user_id != sub.user_id:
        return False
    listening = sub.fleet_agent_ids or {str(sub.agent_id)}
    return any(handed.get(agent) == str(sub.user_id) for agent in listening)


async def handed_agents(payload: Mapping[str, Any]) -> dict[str, str]:
    """``{agent: its owner}`` of the participants another person's work item was handed to.

    The item carries the person who filed it, so its events reached that
    person's automations alone: an agent of a connected fleet with another
    owner could claim the item from its inbox and never heard a note or its
    completion. The grants are the ones that let that agent read the item
    (``work_item.agents_reached_by_hand_off``). Empty for any other event, and
    when they cannot be read: refused, never leaked.
    """
    person = safe_uuid(payload.get("user_id"))
    if payload.get("object_type") != "work_item" or person is None:
        return {}
    from app.core.database import async_session
    from app.services.work_item import agents_reached_by_hand_off

    participants = [a for a in map(safe_uuid, payload.get("participant_agent_ids") or ()) if a is not None]
    try:
        async with async_session() as db:
            return await agents_reached_by_hand_off(
                db,
                user_id=person,
                created_by_agent_id=safe_uuid(payload.get("created_by_agent_id")),
                agent_ids=participants,
                owner_agent_id=safe_uuid(payload.get("owner_agent_id")),
            )
    except Exception as exc:
        logger.warning(
            "Platform event: the agents work item %s was handed to are unreadable: %s",
            payload.get("object_id"),
            format_exception_message(exc),
        )
        return {}


def mismatch_reason(
    sub: Subscription, name: str, payload: Mapping[str, Any], *, scope_checked: bool = True
) -> str | None:
    """Why *sub* does not take event *name*, ``None`` when it does.

    *scope_checked* false leaves the scope to the caller (the dispatcher, which
    also admits an agent the item was handed to).
    """
    from app.services.integration_event_filters import payload_filter_reason

    if name not in sub.events:
        return "not subscribed to this event"
    if scope_checked and not in_scope(sub, payload):
        return "outside the assignment's scope"
    return payload_filter_reason(payload, sub.filter)


def dedup_key(event_id: str, assignment_id: object) -> str:
    """The run dedupe key of event *event_id* for one assignment."""
    return f"platform_event:{event_id}:{assignment_id}"


def standing_dedup_key(context: Mapping[str, Any] | None) -> str | None:
    """The dedupe key the engine checks again under its assignment lock (#7536), ``None`` for any other run.

    A one-off watch has none: its row lock and its fired mark already make it start once.
    """
    from app.services.event_run_dedup import DEDUP_KEY_CONTEXT

    if not isinstance(context, Mapping) or context.get("type") != CONTEXT_TYPE or context.get(ONCE_KEY) is True:
        return None
    key = context.get(DEDUP_KEY_CONTEXT)
    return key if isinstance(key, str) and key else None


def trigger_context(
    name: str, payload: Mapping[str, Any], assignment_id: object, *, once: bool = False
) -> dict[str, Any]:
    """The ``trigger_context`` of the run event *name* starts.

    Platform event runs share their assignment's slots up to its cap
    (``assignment_dispatch.SHARED_SLOT_TRIGGER_TYPES``): the ordering key
    ``<object_type>:<object_id>`` keeps two events about one object in order,
    one at a time, while events about other objects run beside them. A
    configured ``trigger_config.ordering_key`` that resolves on the payload wins.
    """
    from app.services.assignment_dispatch import ORDERING_KEY_CONTEXT
    from app.services.event_run_dedup import DEDUP_KEY_CONTEXT

    object_key = object_ordering_key(payload)
    return {
        "type": CONTEXT_TYPE,
        "event": name,
        "event_id": payload.get("event_id"),
        "object_type": payload.get("object_type"),
        "object_id": payload.get("object_id"),
        # Ids only: every text field (correlation key, title, note) stays in the
        # payload, which the run reads quarantined.
        # When the event was raised and when it was delivered: with the run's own
        # start time, the event-to-run latency is a measure, not a bound.
        "occurred_at": payload.get("occurred_at"),
        "triggered_at": datetime.now(UTC).isoformat(),
        **({ONCE_KEY: True} if once else {}),
        **({ORDERING_KEY_CONTEXT: object_key} if object_key else {}),
        DEDUP_KEY_CONTEXT: dedup_key(str(payload.get("event_id")), assignment_id),
    }


def object_ordering_key(payload: Mapping[str, Any]) -> str | None:
    """``<object_type>:<object_id>`` of the object event *payload* is about, ``None`` without one."""
    object_type, object_id = payload.get("object_type"), payload.get("object_id")
    if not object_type or not object_id:
        return None
    return f"{object_type}:{object_id}"[:200]


def live_note(name: str, payload: Mapping[str, Any], run_id: object, now: datetime) -> dict[str, Any]:
    """The claim note left on a work item a live run of the subscriber holds."""
    stamp = now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    detail = payload.get("note") or payload.get("status") or ""
    text = f"Platform event {name} ({stamp}); the live run {run_id} holding the item is told"
    if detail:
        text += f": {str(detail)[:300]}"
    return {"at": now.isoformat(), "text": text}


# -- Dispatch --------------------------------------------------------------------


async def _subscriptions(db: Any, name: str) -> list[tuple[Subscription, Any, Any]]:
    """Every enabled ``platform_event`` assignment subscribed to *name*, with its row and agent."""
    from sqlalchemy import select

    from app.models.agent import Agent
    from app.models.assignment import Assignment
    from app.models.user import User

    rows = (
        await db.execute(
            select(Assignment, Agent, User.role)
            .join(Agent, Agent.id == Assignment.agent_id)
            .outerjoin(User, User.id == Assignment.user_id)
            .where(
                Assignment.trigger_type == TRIGGER_TYPE,
                Assignment.enabled.is_(True),
                Agent.enabled.is_(True),
            )
        )
    ).all()
    live = []
    for assignment, agent, role in rows:
        config = assignment.trigger_config if isinstance(assignment.trigger_config, dict) else {}
        names = event_names(config)
        if name not in names or watch_fired(config) or expired(config):
            continue
        live.append((assignment, agent, role, config, names))
    fleet_scoped = {agent.id for _, agent, _, config, _ in live if config.get("scope") == SCOPE_FLEET}
    fleets = await _fleet_members(db, fleet_scoped)
    out = []
    for assignment, agent, role, config, names in live:
        raw_filter = config.get("filter")
        flt: dict[str, Any] = raw_filter if isinstance(raw_filter, dict) else {}
        sub = Subscription(
            assignment_id=assignment.id,
            agent_id=agent.id,
            events=tuple(names),
            filter=flt,
            scope_all=config.get("scope") == SCOPE_ALL and role == "admin",
            user_id=assignment.user_id,
            run_as_user_id=getattr(assignment, "run_as_user_id", None),
            once=config.get(ONCE_KEY) is True,
            fleet_agent_ids=fleets.get(agent.id, frozenset()) if agent.id in fleet_scoped else frozenset(),
        )
        out.append((sub, assignment, agent))
    return out


async def live_subscriptions(name: str) -> list[Subscription]:
    """Every live subscription to event *name*: the ones :func:`dispatch_event` would test.

    For a publisher that must know, before or as it raises the event, whether
    any assignment can take it (a timer armed under a key no listener hears).
    Assignments only: task watches and flows read their own subscriptions.
    """
    from app.core.database import async_session

    async with async_session() as db:
        return [sub for sub, _assignment, _agent in await _subscriptions(db, name)]


async def _fleet_members(db: Any, agent_ids: set[uuid.UUID]) -> dict[uuid.UUID, frozenset[str]]:
    """The home members of each agent's home fleet, for the ``scope: fleet`` subscribers of one dispatch.

    Two indexed reads for the whole batch, whatever its size: the agents' home
    rows, then every home member of those fleets. An agent no longer in any
    fleet maps to nothing, and its subscription falls back to ``own``
    (``in_scope``): it never widens to every agent.
    """
    if not agent_ids:
        return {}
    from sqlalchemy import select

    from app.models.fleet import FLEET_ROLE_MEMBER, FleetMember

    homes = (
        await db.execute(
            select(FleetMember.agent_id, FleetMember.fleet_id).where(
                FleetMember.agent_id.in_(list(agent_ids)), FleetMember.role == FLEET_ROLE_MEMBER
            )
        )
    ).all()
    fleet_of = {agent_id: fleet_id for agent_id, fleet_id in homes}
    if not fleet_of:
        return {}
    rows = (
        await db.execute(
            select(FleetMember.fleet_id, FleetMember.agent_id).where(
                FleetMember.fleet_id.in_(set(fleet_of.values())),
                FleetMember.role == FLEET_ROLE_MEMBER,
                FleetMember.agent_id.isnot(None),
            )
        )
    ).all()
    members: dict[uuid.UUID, set[str]] = {}
    for fleet_id, member_id in rows:
        members.setdefault(fleet_id, set()).add(str(member_id))
    return {agent_id: frozenset(members.get(fleet_id, ())) for agent_id, fleet_id in fleet_of.items()}


async def _note_live_holder(
    db: Any, assignment_id: uuid.UUID, name: str, payload: Mapping[str, Any], *, pending: bool = False
) -> str | None:
    """Note the event on the work item a live run of the assignment holds; the run id, else ``None``.

    *pending*: the caller's transaction carries a write (a one-off watch's
    fired mark) that must land with the note or with the run, so nothing is
    rolled back here; the note's commit commits it too.
    """
    from sqlalchemy import select

    from app.models.assignment import AssignmentRun
    from app.models.work_item import WorkItem
    from app.services.assignment_engine import ACTIVE_RUN_STATUSES

    if payload.get("object_type") != "work_item":
        return None
    item_id = safe_uuid(payload.get("object_id"))
    if item_id is None:
        return None
    item = (await db.execute(select(WorkItem).where(WorkItem.id == item_id).with_for_update())).scalar_one_or_none()
    holder_id = item.claimed_by_run_id if item is not None else None
    # The holder itself, whichever of the assignment's live runs it is.
    live = (
        (
            await db.execute(
                select(AssignmentRun.id).where(
                    AssignmentRun.id == holder_id,
                    AssignmentRun.assignment_id == assignment_id,
                    AssignmentRun.status.in_(list(ACTIVE_RUN_STATUSES)),
                )
            )
        ).scalar_one_or_none()
        if holder_id is not None
        else None
    )
    if item is None or live is None:
        if not pending:
            await db.rollback()
        return None
    marker = f"[event {payload.get('event_id')}]"
    notes = list(item.claim_notes or [])
    if any(marker in str((n or {}).get("text", "")) for n in notes if isinstance(n, dict)):
        # The same event, delivered again: noted once.
        await (db.commit() if pending else db.rollback())
        return str(live)
    now = datetime.now(UTC)
    note = live_note(name, payload, live, now)
    note["text"] = f"{note['text']} {marker}"
    item.claim_notes = [*notes, note]
    item.last_activity_at = now
    await db.commit()
    return str(live)


async def _lock_current(
    db: Any, assignment_id: uuid.UUID, name: str, payload: Mapping[str, Any], *, lock: bool = True
) -> tuple[Any, bool] | None:
    """Lock the subscriber's row and check it still takes event *name*; (row, once), ``None`` when it does not.

    Every delivery goes through it, standing or one-off: the subscriptions were
    read before the lock, so the locked row must still be an enabled
    platform_event trigger on *name* whose filter matches the payload, before
    its deadline, and a one-off watch must not have fired. An edit made in
    between wins. A
    one-off watch is marked fired by this event; nothing is committed here:
    the caller commits the mark with the run (or with the live holder's note),
    and a failure rolls both back, so the watch stays armed.

    *lock* False (a standing subscription) reads the row without ``FOR UPDATE``:
    a burst of one event (a case-opening drain raising ``ctem_case.opened`` per
    case) then never queues every delivery on one row lock. A row read that way
    which turned into a one-off watch since the snapshot is read again locked.
    """
    from sqlalchemy import select

    from app.models.assignment import Assignment
    from app.services.integration_event_filters import payload_filter_reason

    query = select(Assignment).where(Assignment.id == assignment_id)
    row = (await db.execute(query if not lock else query.with_for_update())).scalar_one_or_none()
    config = row.trigger_config if row is not None and isinstance(row.trigger_config, dict) else None
    if not lock and config is not None and config.get(ONCE_KEY) is True:
        row = (await db.execute(query.with_for_update())).scalar_one_or_none()
        config = row.trigger_config if row is not None and isinstance(row.trigger_config, dict) else None
    if (
        row is None
        or not row.enabled
        or config is None
        or watch_fired(config)
        or expired(config)
        # The subscription read before the lock may predate an edit: the locked
        # row must still be a platform_event trigger on this event and filter.
        or row.trigger_type != TRIGGER_TYPE
        or str(name) not in event_names(config)
        or payload_filter_reason(payload, config.get("filter") if isinstance(config.get("filter"), dict) else {})
        is not None
    ):
        await db.rollback()
        return None
    once = config.get(ONCE_KEY) is True
    if once:
        row.trigger_config = {
            **config,
            FIRED_EVENT_KEY: str(payload.get("event_id")),
            FIRED_AT_KEY: datetime.now(UTC).isoformat(),
        }
    return row, once


async def _deliver(name: str, payload: Mapping[str, Any], sub: Subscription, assignment: Any, agent: Any) -> str:
    """Start (or note, or queue) one subscriber; what happened."""
    from app.a2a.partner_scope import reopened_partner_scope
    from app.core.database import async_session
    from app.services.assignment_engine import duplicate_event_run, trigger_or_queue_assignment
    from app.services.work_item import stored_partner_scope, withdraw_revoked_partner_item

    async with async_session() as db:
        # Dedupe first: an event a run already took is never noted or run again. Read without a
        # lock, so ``trigger_or_queue_assignment`` asks again under the assignment's (#7536).
        original = await duplicate_event_run(
            db,
            sub.agent_id,
            dedup_key(str(payload.get("event_id")), sub.assignment_id),
            window_seconds=DEDUP_WINDOW_SECONDS,
        )
        if original is not None:
            return f"duplicate of run {original}"
        # Every delivery re-reads its row under lock: the locked config, not the
        # snapshot, decides. A one-off watch is consumed by its first matching
        # event, before the live-holder shortcut: in the same transaction as the
        # run it starts, or as the note told to the live run holding the object.
        current = await _lock_current(db, sub.assignment_id, name, payload, lock=sub.once)
        if current is None:
            # Fired, past its deadline, disabled or edited since the snapshot.
            return "watch already fired or changed"
        assignment, once = current
        context = trigger_context(name, payload, sub.assignment_id, once=once)
        # A live holder gets a note tagged with the event id, which is that
        # event's consumed mark: the same event is never noted twice.
        live = await _note_live_holder(db, sub.assignment_id, name, payload, pending=True)
        if live is not None:
            return f"noted for live run {live}"
        scope = None
        if payload.get("object_type") == "work_item":
            item_id = str(payload.get("object_id"))
            if await withdraw_revoked_partner_item(item_id):
                return "not run: the exposure of the item's partner was revoked"
            scope = await stored_partner_scope(item_id)
        # A run about a partner's item acts on its text: it keeps its scope.
        with reopened_partner_scope(scope):
            result = await trigger_or_queue_assignment(
                assignment,
                agent,
                payload={"trigger_type": TRIGGER_TYPE, **dict(payload)},
                db=db,
                trigger_context=context,
                overflow=delivery_overflow(name),
            )
    if result.status == "dropped" and is_re_raised_event(name) and getattr(result, "reason", None) is None:
        await _record_queue_full(sub.assignment_id)
        # #4021: its source raises it again within minutes, and the burst is surfaced.
        from app.services.ctem.cases.case_drop_catch_up import record_drop

        await record_drop(sub.assignment_id, name, payload)
        return f"dropped: {QUEUE_FULL_OUTCOME}"
    if result.status == "duplicate":
        return f"duplicate of run {result.run_id}"
    return f"{result.status} run {result.run_id}"


#: The outcome of a CTEM delivery past its assignment's queue limit (#2570).
QUEUE_FULL_OUTCOME = "skipped: queue full"

#: The platform events a source raises again when a delivery is lost (#2570): an unrun
#: ``ctem_case.opened`` is caught up by ``ctem_case_routing``, a case still waiting on nobody is
#: raised ``ctem_case.stalled`` again. Every other CTEM event (``ctem_case.sla_breached``,
#: ``resolved``, ``reopened``, ``opening_changed``, ``ctem_signal.*``) is raised once.
RE_RAISED_EVENTS: frozenset[str] = frozenset({"ctem_case.opened", "ctem_case.stalled"})


def is_re_raised_event(name: object) -> bool:
    """Whether a lost delivery of *name* is raised again by its source (#2570)."""
    return isinstance(name, str) and name in RE_RAISED_EVENTS


def delivery_overflow(name: str) -> str:
    """What a delivery of *name* does at its assignment's queue limit (#2570).

    An event its source raises again (:data:`RE_RAISED_EVENTS`) is dropped there
    (``drop_newest``): a storm of case openings queued past the limit kept a platform down after
    every restart. Every other platform event, the once-only CTEM ones included (an SLA breach,
    a resolution, a reopening, a signal), has no sender that would raise it again: queued past
    the limit.
    """
    return "drop_newest" if is_re_raised_event(name) else "persist"


async def _record_queue_full(assignment_id: object) -> None:
    """Count one delivery dropped at the queue limit on its assignment, summarised (best effort)."""
    from app.services.integration_event_filters import record_filter_reasons, record_filtered_events

    try:
        await record_filtered_events(assignment_id, 1)
        await record_filter_reasons(assignment_id, {QUEUE_FULL_OUTCOME: 1})
    except Exception as exc:  # a counter never blocks a delivery decision
        logger.debug("Could not count the queue-full drop of assignment %s: %r", assignment_id, exc)


async def dispatch_event(name: str, payload: Mapping[str, Any]) -> list[str]:
    """Deliver event *name* to every subscribed assignment in scope; one outcome per delivery."""
    if name not in PLATFORM_EVENTS:
        return []
    outcomes = await _dispatch_assignments(name, payload)
    # The one-off watches that wake a background task instead of a run.
    from app.services import platform_event_task_watches

    outcomes.extend(await platform_event_task_watches.dispatch_event(name, payload))
    # The flows whose platform-event trigger takes it.
    from app.services.flow_triggers import dispatch_flow_platform_event

    outcomes.extend(await dispatch_flow_platform_event(name, dict(payload)))
    # The dashboard sources read again on it, and the pages drawing an assignment's answers (no run started).
    from app.services.dashboard_refresh import hear_platform_event

    await hear_platform_event(name, payload)
    if outcomes:
        logger.info("Platform event %s %s: %s", name, payload.get("event_id"), outcomes)
    return outcomes


async def redeliver(name: str, payload: Mapping[str, Any], *, assignment_id: object, attempt: int) -> int:
    """Deliver again an event whose delivery errored (``platform_event_retry``); the deliveries made.

    *assignment_id* names the one subscriber whose delivery raised, ``None``
    when the subscriptions were unreadable (every subscriber is tried again;
    the run dedupe answers the ones already served). Through the same bounded
    gate as a first dispatch (#2084).
    """
    if name not in PLATFORM_EVENTS:
        return 0
    async with _gate():
        outcomes = await _dispatch_assignments(
            name, payload, only=str(assignment_id) if assignment_id else None, attempt=attempt
        )
    if outcomes:
        logger.info("Platform event %s %s delivered again: %s", name, payload.get("event_id"), outcomes)
    return len(outcomes)


async def _dispatch_assignments(
    name: str, payload: Mapping[str, Any], *, only: str | None = None, attempt: int = 0
) -> list[str]:
    """Deliver *name* to the subscribed assignments in scope (*only*: that one); one outcome per delivery.

    A delivery that raises, or subscriptions that cannot be read, is never
    dropped: it is kept for a further try (``platform_event_retry``), *attempt*
    being the tries already made, and counted on the assignment once abandoned.
    """
    from app.core.database import async_session
    from app.services import platform_event_retry

    try:
        async with async_session() as db:
            subs = await _subscriptions(db, name)
    except Exception as exc:
        # The assignments only: the task watches and the flows read their own.
        # Unreadable is not "no subscriber": the whole delivery is tried again.
        await platform_event_retry.schedule(
            name,
            payload,
            assignment_id=only,
            attempt=attempt + 1,
            error=f"subscriptions unreadable: {format_exception_message(exc)}",
        )
        return []
    outcomes: list[str] = []
    readable: dict[str, set[str]] = {}
    object_readers: dict[str, bool] = {}
    handed: dict[str, str] | None = None
    for sub, assignment, agent in subs:
        if only is not None and str(sub.assignment_id) != only:
            continue
        if mismatch_reason(sub, name, payload, scope_checked=False) is not None:
            continue
        if not (in_scope(sub, payload) and await can_read_workspace(sub, payload, readable)):
            # Read once per event, and only when a subscriber depends on it.
            if handed is None:
                handed = await handed_agents(payload)
            if not is_handed(sub, handed):
                continue
        if not await can_read_object(sub, payload, object_readers):
            continue
        # An assignment never wakes on the end of one of its own runs: a
        # run.completed subscriber would otherwise start itself forever.
        if name.startswith("run.") and payload.get("assignment_id") == str(sub.assignment_id):
            continue
        # Never wake the run that raised the event about itself.
        if (
            payload.get("actor_agent_id")
            and payload.get("actor_agent_id") == str(sub.agent_id)
            and (getattr(assignment, "ignore_self_triggered_events", False))
        ):
            continue
        try:
            outcomes.append(await _deliver(name, payload, sub, assignment, agent))
        except Exception as exc:
            # Kept and tried again: the run dedupe makes a second delivery of
            # an event that did get its run a duplicate, never a second run.
            await platform_event_retry.schedule(
                name,
                payload,
                assignment_id=sub.assignment_id,
                attempt=attempt + 1,
                error=format_exception_message(exc),
            )
    return outcomes


async def can_read_workspace(sub: Subscription, payload: Mapping[str, Any], cache: dict[str, set[str]]) -> bool:
    """Whether the subscriber can read every workspace the event touches (none: yes).

    Both the assignment's owner and the user it runs as must read each one: a
    work item event names its ``workspace_id``, a run event the
    ``workspace_ids`` of the items it held. An administrator's ``scope: all``
    assignment skips the owner's check, never the run-as user's: the run, and
    the payload it reads, belong to the identity it executes as.
    """
    wanted = touched_workspaces(payload)
    if not wanted:
        return True
    if sub.scope_all:
        if not sub.run_as_user_id or str(sub.run_as_user_id) == str(sub.user_id):
            return True
        users = {str(sub.run_as_user_id)}
    else:
        users = {str(u) for u in (sub.user_id, sub.run_as_user_id) if u}
    if not users:
        return False
    from app.core.database import async_session
    from app.services.workspaces import workspace_scope_tiers

    for key in users:
        if key not in cache:
            try:
                async with async_session() as db:
                    readable_ids, _ = await workspace_scope_tiers(db, key)
                cache[key] = {str(w) for w in readable_ids}
            except Exception as exc:  # unreadable: refuse, never leak
                logger.warning("Platform event: workspaces of %s unreadable: %s", key, format_exception_message(exc))
                cache[key] = set()
        if not wanted <= cache[key]:
            return False
    return True


def object_identities(sub: Subscription) -> set[str]:
    """The users who must read the object of a viewer-checked event for *sub* to hear it.

    The workspace rule (:func:`can_read_workspace`): the owner and the user the
    run executes as; an administrator's ``scope: all`` subscription skips the
    owner's check, never the run-as user's. Empty: nothing to check.
    """
    if sub.scope_all:
        if not sub.run_as_user_id or str(sub.run_as_user_id) == str(sub.user_id):
            return set()
        return {str(sub.run_as_user_id)}
    return {str(u) for u in (sub.user_id, sub.run_as_user_id) if u}


async def user_reads_object(user_id: str, payload: Mapping[str, Any]) -> bool:
    """Whether *user_id* reads the object of a viewer-checked event; any failure refuses."""
    kind = payload.get("object_type")
    if kind not in ("ctem_case", "ctem_signal", "openaev_simulation", "training_job"):
        return False  # a viewer-checked event of no known object reaches no one
    from app.core.database import async_session

    try:
        async with async_session() as db:
            if kind == "training_job":
                # Training jobs are administrators' only, as the Training page.
                from app.models.user import User

                user = await db.get(User, uuid.UUID(str(user_id)))
                return bool(user is not None and user.is_active and user.is_admin)
            if kind == "openaev_simulation":
                # A caseless validation window (#3620): no case decides its readers, a CTEM right does.
                from app.services.ctem.core import access as ctem_access

                return await ctem_access.level(db, str(user_id)) is not None
            if kind == "ctem_signal":
                from app.services.ctem.signals.signals import user_reads_signal

                return await user_reads_signal(db, user_id, payload.get("signal_id"))
            from app.services.ctem.reporting.cases_view import user_sees_case

            return await user_sees_case(db, user_id, payload.get("case_id"), payload.get("vertical"))
    except Exception as exc:  # unreadable: refuse, never leak
        logger.warning(
            "Platform event: %s visibility of %s unreadable: %s", kind, user_id, format_exception_message(exc)
        )
        return False


def _dropped_counter() -> Any:
    from app.core.metrics import get_or_create_counter

    return get_or_create_counter(
        "xtmone_platform_event_object_dropped_total",
        "Viewer-checked platform event deliveries dropped because a user of the subscription "
        "does not read the object (a CTEM right withdrawn included, #2441), by object type.",
        ["object_type", "reason"],
    )


async def can_read_object(sub: Subscription, payload: Mapping[str, Any], cache: dict[str, bool]) -> bool:
    """Whether *sub* may hear a viewer-checked event (#933); any other event: yes.

    Each user of :func:`object_identities` must read the object, decided by
    the object's own per-viewer view; *cache* keeps one answer per user and
    event across the subscriptions of one dispatch. The run-as user's CTEM
    right is read at delivery time (#2441): a delivery dropped here is counted
    with its reason and logged.
    """
    if not is_viewer_checked(payload):
        return True
    for user in object_identities(sub):
        if user not in cache:
            cache[user] = await user_reads_object(user, payload)
        if not cache[user]:
            kind = str(payload.get("object_type") or "unknown")
            try:
                _dropped_counter().labels(object_type=kind, reason="not_readable_by_run_as").inc()
            except Exception:  # a metric never blocks a delivery decision
                logger.debug("Platform event: the dropped-delivery counter is unavailable", exc_info=True)
            logger.info(
                "Platform event: %s delivery to subscription %s dropped: %s does not read the object",
                kind,
                getattr(sub, "assignment_id", None),
                user,
            )
            return False
    return True


#: Most platform event dispatches one process runs at once (#2084); see :func:`dispatch_limit`.
DISPATCH_LIMIT_MAX = 4
#: One gate per event loop (a test runs several loops in one process).
_dispatch_gates: dict[int, asyncio.Semaphore] = {}


def dispatch_limit() -> int:
    """How many platform events one process dispatches at once: a tenth of its DB pool, 1 to 4.

    Every dispatch opens sessions (subscriptions, task watches, flows, the run it starts): a burst
    of events (a case-opening drain raising ``ctem_case.opened`` for 500 cases) dispatched all at
    once took every pooled connection and starved request handling (#2084). The rest wait their
    turn in memory, holding no connection.
    """
    from app.core.config import settings

    capacity = int(settings.db_pool_size) + int(settings.db_max_overflow)
    return max(1, min(DISPATCH_LIMIT_MAX, capacity // 10))


def _gate() -> asyncio.Semaphore:
    loop_id = id(asyncio.get_running_loop())
    gate = _dispatch_gates.get(loop_id)
    if gate is None:
        _dispatch_gates.clear()  # a process runs one loop at a time: an older loop's gate is dead
        gate = _dispatch_gates[loop_id] = asyncio.Semaphore(dispatch_limit())
    return gate


async def dispatch(event: Any) -> None:
    """Event-bus listener: deliver a platform event to its subscribers, a bounded few at a time."""
    async with _gate():
        await dispatch_event(event.name, event.data)


_registered = False


def register_listeners() -> None:
    """Register :func:`dispatch` on every platform event name (idempotent)."""
    global _registered
    if _registered:
        return
    from app.services.event_bus import event_bus

    for name in PLATFORM_EVENTS:
        event_bus.add_listener(name, dispatch)
    _registered = True
