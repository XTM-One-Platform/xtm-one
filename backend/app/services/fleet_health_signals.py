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

"""Fleet health findings: what an orchestrator advises its fleet's owner on (#11700).

``build_fleet_health`` (:mod:`app.services.fleet_views`) answers one verdict per
member. This module adds the findings an owner acts on, each with the ids it
was read from, so one read tells a fleet orchestrator everything the seeded
``fleet-health-advisory`` skill classifies:

* ``member_failing`` / ``member_disabled``: the member verdicts that are faults.
* ``assignment_failing``: an enabled assignment of a home member whose last
  :data:`FAILING_RUNS` judged runs all failed (a platform interruption is not
  judged, as in :func:`app.services.run_outcome.member_verdict`).
* ``assignment_silent``: an enabled schedule assignment one of whose cron slots
  came due (past :data:`SILENT_GRACE`) since the later of its creation, its last
  enable and its last recorded fire, with nothing recorded for it (#2723): a
  monthly or yearly cron between two slots, or a schedule enabled again after
  its slots, is not silent (:func:`missed_schedule_slots`).
* ``orphaned_claim``: an open item claimed or in progress by a run that ended.
  The one SAFE fix: :func:`apply_safe_fixes` releases it with the platform's own
  sweep (``work_item.release_ended_run_claims``), scoped to those runs.
* ``past_due``, ``blocked_without_blocker``: open items nothing will move.
* ``decision_past_due``: an open decision (``needs_human``) past its due date. Its
  card is the decision and the platform sends no reminder about it (#5292), so the
  fix is ``remind``: mention it with a link to its card, never a second decision
  card about the first one.
* ``not_picked_up``: an open, due item no inbox will take: no owner, an owner
  with no work-item inbox, or an owner whose inboxes all filter it out (its
  correlation prefix or priority), read with the dispatch's own rule
  (:func:`app.services.work_item_context.pickup_state`). An item its owner's
  enabled ``platform_event`` assignment hears on ``work_item.*`` events through a
  ``correlation_key`` filter is worked by that listener and left out.
* ``answered_decision_unapplied``: an open, unclaimed item a person answered
  :data:`UNAPPLIED_AFTER` ago or more that nothing applied, its owner having no
  enabled automation taking it (:mod:`app.services.work_item_answer_consumers`, #3127).
* ``answered_decision_stopped``: an answered item left open for which no further run
  starts: its attempts are used, or a change is already recorded for the decision
  (``work_item_answer_consumers.stop_reason``, #6475). A person settles it.
* ``answered_decision_queued``: the same answered item whose owner's consumer
  was there at answer time and still is (a run for it queued or running, or
  an inbox taking it next): the answer waits on the owner's queue, no
  automation is missing (#5416).
* ``ask_inbox_unclaimed``: an open, unclaimed item a person's Re-check, It's solved
  or Do it sent to its owner's inbox :data:`UNAPPLIED_AFTER` ago or more, nothing
  having moved on it since: no inbox took it (#4111).
* ``decision_card_not_readable``: an open item waiting for a person whose ask
  is missing, incomplete or holds ids and timestamps
  (:func:`app.services.work_item_ask_backfill.card_unreadable`, #776).
* ``decision_recipient_inactive``: an open decision gate whose recipient never
  signed in, not recently, is the seed account, or is a group none of whose members signed in (:mod:`app.services.work_item_decision_reach`, #2390).
* ``wait_cycle``: blocked items waiting on each other, through ``blocked_on`` or a
  pull request a review item gates (:mod:`app.services.work_item_wait_cycles`, #606).
* ``blocked_chain_stalled``: a chain of blocked items waiting on each other, every
  one quiet for two hours and none held by a live run. A chain that ends on a
  person's open decision (a readable card, unanswered, not past its due date) is
  no finding: it is listed under ``waiting_on_people`` with its age and recipient
  (#2326).
* ``disabled_owner``: a disabled member that still owns open items.
* ``oversize_state``: an active shared-state entry of the fleet over the soft
  size limit (``shared_state_value_soft_limit_chars``). An archive (its items
  carry the archive stamp, or another entry's retention names it as
  ``archive_key``) is judged against the hard limit instead (#4338): the
  platform bounds it there and by the archive purge, so between the two
  limits it is working as designed and the fleet could not clear it.
* ``stale_state``: an active shared-state entry of the fleet whose value has not
  changed for ``shared_state_stale_after_days``, or past its ``expires_at`` (#7287).
  A quiet archive is not stale: it waits for the next roll. Both kinds are the
  counts of the fleet's hygiene, whether or not the orchestrator gets its item.
* ``handover_not_allowed``: a handover into a non-exposed member
  (:func:`app.services.fleets.fleet_boundary_violations`).
* ``cost_spike``: a member whose tokens of the last day are over
  :data:`SPIKE_FACTOR` times its own daily average of the week before, once it
  was active on :data:`SPIKE_MIN_ACTIVE_DAYS` days of that week (#7330).
* ``shared_agent_without_lending``: a member shared with groups or people and
  bound to its owner's personal integrations (not company-managed, not
  per-user) it does not lend and that are not already shared with every group
  and person it is shared with: those people run without them (#2719).
  Lending is the owner's choice, never a safe fix.
* ``case_deliveries_dropped``: an enabled automation of a member whose re-raised
  case events were dropped at its queue limit in the last burst (#4021,
  :mod:`app.services.ctem.cases.case_drop_catch_up`); evidence ``assignment_id:dropped``,
  the summary names the cases still waiting for their catch-up.
* ``ctem_pass_cancelled``: a fleet with a case automation (a ``platform_event``
  trigger on ``ctem_case.*``) while a CTEM background pass was cancelled past its
  budget within the hour (#4049, :func:`app.services.ctem.scheduling.background_passes.cancelled_passes`);
  evidence ``pass name:count``, the summary says what the cancellation left.
* ``ctem_pass_stalled``: same fleets, while a CTEM decide pass (the new-signal
  recheck, the lookup retry) decided 0 rows on each of its newest runs and left
  rows waiting every time (#4349, :func:`app.services.ctem.scheduling.pass_runs.stalled_passes`);
  evidence ``pass name:deferred``.
* ``runs_expired_before_start``: member runs of the last :data:`UNSTARTED_WINDOW`
  that ended without any worker starting them (``stop_reason`` ``expired_not_started``
  or ``superseded``, #4347), per assignment with their oldest and newest end;
  evidence the run ids. Severity high when an event-triggered run expired (its
  event is replayed once, else lost), medium for superseded schedule fires. A
  schedule whose every fire of the window ended so is also ``assignment_silent``.
* ``worker_starvation``: while an assignment queue starvation episode is open
  (:mod:`app.services.run_queue_starvation`, #2040), its start alone (the counts span
  every tenant): the platform's workers, not the fleet, are short.

Reads only, on the caller's session and under the caller's visibility (the
runs of ``run_visible_filter``, the work items and entries the caller may
read); a fleet with no finding is healthy and costs no model call when an
activation check gates on it.

Every finding carries a stable ``id`` (:func:`app.services.fleet_health_dismissals.finding_id`);
a finding the fleet's owner dismissed (``Fleet.health_dismissals``, #12014) is left
out of ``findings`` and of ``healthy`` and listed under ``dismissed``.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, func, not_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import next_cron_run, schedule_timezone
from app.models.fleet import Fleet
from app.services.fleet_health_dismissals import finding_id, split_findings
from app.services.run_outcome import OUTCOME_FAILED, OUTCOME_OK, run_outcome

if TYPE_CHECKING:
    from app.models.work_item import WorkItem

#: Judged runs in a row that make an assignment failing.
FAILING_RUNS = 3
#: How late a cron slot may be before its missing fire is reported: the
#: scheduler's tick, a spread delay and a busy pool fit in it.
SILENT_GRACE = timedelta(hours=1)
#: Missed slots in a row from which the finding mentions deleting the assignment.
SILENT_DELETE_HINT_SLOTS = 3
#: A day's tokens over this many times the member's own daily average is a spike.
SPIKE_FACTOR = 3.0
#: Below this many tokens in the day no spike is reported, whatever the ratio.
SPIKE_MIN_TOKENS = 200_000
#: Active days of the week before from which a day can be a spike (#7330). The average is over 7 days, so
#: with fewer (7 / SPIKE_FACTOR = 2.3) a member using the same tokens every day would read as a spike.
SPIKE_MIN_ACTIVE_DAYS = 3
#: Evidence ids kept per finding (the count is always whole).
MAX_EVIDENCE = 20
#: How far back runs ended without a start are read (#4347).
UNSTARTED_WINDOW = timedelta(hours=24)
#: The ``stop_reason`` values of a run no worker ever started (#4347): expired in the queue
#: (``orchestration_adapters.assignment.EXPIRED_NOT_STARTED_STOP_REASON``) or replaced by the next
#: fire of its schedule (``schedule_overlap.SUPERSEDED_STOP_REASON``).
EXPIRED_NOT_STARTED = "expired_not_started"
SUPERSEDED = "superseded"
UNSTARTED_STOP_REASONS = (EXPIRED_NOT_STARTED, SUPERSEDED)
#: The trigger types whose run carries an event nobody re-sends (``assignment_engine.EVENT_RUN_TRIGGER_TYPES``).
EVENT_TRIGGER_TYPES = frozenset({"integration_event", "platform_event", "webhook"})
#: Assignments named in the ``runs_expired_before_start`` summary (the rest are counted).
UNSTARTED_SUMMARY_ASSIGNMENTS = 5

#: How each kind is fixed: ``auto`` (the orchestrator applies it, safe and
#: reversible), ``owner`` (the fleet's owner decides), ``remind`` (the evidence
#: is a person's open decision: its own card is the only decision and the
#: platform sends no reminder (#5292); never a new decision card about it).
FIX_AUTO = "auto"
FIX_OWNER = "owner"
FIX_REMIND = "remind"
FINDING_FIX: dict[str, str] = {
    "member_failing": FIX_OWNER,
    "member_disabled": FIX_OWNER,
    "assignment_failing": FIX_OWNER,
    "assignment_silent": FIX_OWNER,
    "orphaned_claim": FIX_AUTO,
    "past_due": FIX_OWNER,
    "decision_past_due": FIX_REMIND,
    "not_picked_up": FIX_OWNER,
    "answered_decision_unapplied": FIX_AUTO,
    "answered_decision_stopped": FIX_OWNER,
    "answered_decision_queued": FIX_OWNER,
    "ask_inbox_unclaimed": FIX_OWNER,
    "blocked_without_blocker": FIX_OWNER,
    "decision_card_not_readable": FIX_OWNER,
    "decision_recipient_inactive": FIX_REMIND,
    "wait_cycle": FIX_OWNER,
    "blocked_chain_stalled": FIX_OWNER,
    "disabled_owner": FIX_OWNER,
    "oversize_state": FIX_OWNER,
    "stale_state": FIX_OWNER,
    "handover_not_allowed": FIX_OWNER,
    "cost_spike": FIX_OWNER,
    "shared_agent_without_lending": FIX_OWNER,
    "case_deliveries_dropped": FIX_OWNER,
    "ctem_pass_cancelled": FIX_OWNER,
    "ctem_pass_stalled": FIX_OWNER,
    "runs_expired_before_start": FIX_OWNER,
    "worker_starvation": FIX_OWNER,
}

#: The recommendation each kind carries, one line.
FINDING_ADVICE: dict[str, str] = {
    "member_failing": "Open the member's last failed run and fix its cause before the next trigger.",
    "member_disabled": "Enable the member or remove it from the fleet.",
    "assignment_failing": "Read the last failed run of the assignment; fix it or pause the assignment.",
    "assignment_silent": "A due slot did not fire: check the scheduler and the activation gate.",
    "orphaned_claim": "Released by the platform's claim sweep: the item goes back to its owner's inbox.",
    "past_due": "Move the due date or hand the item to someone who can finish it.",
    "decision_past_due": (
        "The decision's own card is the decision: file no decision item about it and send no reminder; "
        "mention it in the advisory with a link to the card."
    ),
    "not_picked_up": (
        "Give it an owner whose work-item inbox takes its correlation key and priority, or widen that "
        "inbox; cancel it when nobody needs it."
    ),
    "answered_decision_unapplied": (
        "The safe fix starts a run of the owner agent for each answer. When the owner is disabled, its account "
        "deactivated or its work item tools denied, fix that or hand the item to another agent; the "
        "answer is applied once, then. Never answer it again."
    ),
    "answered_decision_stopped": (
        "No further run starts, and nothing shows that the answer was carried out in full. Read the item's note "
        "and its last run, check whether the change was made, then complete the item or hand it to another agent."
    ),
    "answered_decision_queued": (
        "Nothing to enable: the owner's run or inbox applies the answer once its queue reaches it. If it "
        "stays, read the owner's queued runs and worker capacity, or raise its inbox concurrency."
    ),
    "ask_inbox_unclaimed": (
        "A person's ask reopened the item for its owner's inbox and no inbox took it: enable the inbox, widen "
        "its correlation prefix or priority to take the item, or send the ask again once it does."
    ),
    "blocked_without_blocker": (
        "Give it an owner and a blocker the platform releases (blocked_on, blocked_on_refs), or park it for a "
        "person with needs_human and an ask card; else reopen it (a deferral is open with not_before)."
    ),
    "decision_card_not_readable": (
        "Rewrite the item's ask for its reader: a plain question, 2 to 4 context lines, 2 options or more; "
        "ids and timestamps go in blocked_reason."
    ),
    "decision_recipient_inactive": (
        "Their recipient never signed in, not recently, or is the seed account: name an active person or group "
        "(update_work_item recipient)."
    ),
    "wait_cycle": "Block the review on the fix item and let the merge wait on the review, or drop one wait.",
    "blocked_chain_stalled": (
        "Read the chain's end: a decision past its due date, name it in the advisory with a link to its card "
        "(no reminder); a decision answered that did not release its chain, reopen it; any other blocker, "
        "unblock it or re-point the waits."
    ),
    "disabled_owner": "Hand the items to an enabled member or cancel them.",
    "oversize_state": (
        "Archive its finished items only (retention_json with archive_key and archive_when, which keeps the open "
        "ones), or split it into one key per object. Archived items are deleted after the platform's archive "
        "retention (shared_state_archive_retention_days; 0 keeps them). An archive key "
        "over the hard limit gets its own retention (keep_last or max_chars) instead."
    ),
    "stale_state": (
        "Resolve the entries that have concluded; give the others what ends them: their work item (work_item_id) "
        "or a date (expires_at)."
    ),
    "handover_not_allowed": (
        "The sources are agents outside this fleet (each named with its home fleet): point their handover at "
        "the fleet's orchestrator, or remove it. Exposing the target lets every other fleet reach it, so "
        "expose it only when that is wanted."
    ),
    "cost_spike": "Read the member's runs of the day for a loop or an oversized read.",
    "shared_agent_without_lending": (
        "Its owner withholds these integrations, so the people it is shared with run without them: the owner "
        "lends them again (update_agent integration_lending='true') or switches the binding to per-user."
    ),
    "case_deliveries_dropped": (
        "The automation's queue was full and case openings were dropped; the platform asks those cases again "
        "within minutes. If bursts repeat, raise its max_concurrent_runs or batch size."
    ),
    "ctem_pass_cancelled": (
        "A CTEM background pass ran past its budget and was cancelled; the case sweep runs again on the next "
        "cycle, any other pass at its next due run. If it repeats, read get_ctem_pass_outcomes with the pass id "
        "of the evidence: its runs, budget and cancellations."
    ),
    "ctem_pass_stalled": (
        "A CTEM decide pass ends every run with rows deferred and none decided, so its backlog waits. Read "
        "get_ctem_pass_outcomes: the phases of its outcome name the step that spends the budget."
    ),
    "runs_expired_before_start": (
        "No worker took these runs in time (a worker outage or a saturated pool): an expired event run is "
        "replayed once, else its event is lost (run.failed says expired_before_start); check the workers and "
        "redo the lost events' work by hand. Superseded schedule fires need nothing once the workers are back."
    ),
    "worker_starvation": (
        "The platform's assignment workers are short right now: an administrator checks the workers and the "
        "queue; nothing in the fleet fixes it, and runs past their queue bound end expired before start."
    ),
}


@dataclass(frozen=True)
class FleetFinding:
    """One thing the fleet's owner should know, with the ids it was read from."""

    kind: str
    summary: str
    evidence: list[str] = field(default_factory=list)
    count: int = 0
    #: Stable per fleet, kind and whole evidence set (#12014); set by the report.
    id: str = ""
    #: Every evidence id, uncapped: what the id is computed on (never answered).
    full_evidence: tuple[str, ...] = field(default=(), repr=False)
    #: ``high`` or ``medium`` for a kind that grades itself (#4347); empty, and not answered, otherwise.
    severity: str = ""

    @property
    def all_evidence(self) -> Sequence[str]:
        return self.full_evidence or self.evidence

    @property
    def fix(self) -> str:
        return FINDING_FIX.get(self.kind, FIX_OWNER)

    @property
    def advice(self) -> str:
        return FINDING_ADVICE.get(self.kind, "")

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("full_evidence", None)
        if not data.get("severity"):
            data.pop("severity", None)
        return {**data, "fix": self.fix, "advice": self.advice}


def _finding(kind: str, summary: str, ids: Sequence[object], *, severity: str = "") -> FleetFinding:
    names = [str(i) for i in ids]
    return FleetFinding(
        kind=kind,
        summary=summary,
        evidence=names[:MAX_EVIDENCE],
        count=len(names),
        full_evidence=tuple(names),
        severity=severity,
    )


# ── Pure rules (unit-tested without a database) ─────────────────────────────


def assignment_is_failing(runs: Sequence[Sequence[Any]]) -> bool:
    """Whether the newest :data:`FAILING_RUNS` judged runs, newest first, all failed.

    *runs* are the arguments of :func:`~app.services.run_outcome.run_outcome`, from ``(status, interrupted)`` on.
    """
    judged = [o for o in (run_outcome(*run) for run in runs) if o in (OUTCOME_OK, OUTCOME_FAILED)]
    return len(judged) >= FAILING_RUNS and all(o == OUTCOME_FAILED for o in judged[:FAILING_RUNS])


@dataclass
class UnstartedRuns:
    """The runs of one assignment that ended with no worker starting them in the window (#4347)."""

    run_ids: list[str] = field(default_factory=list)
    expired: int = 0
    superseded: int = 0
    #: Event-triggered runs among the expired ones: their event was replayed once, else lost.
    expired_events: int = 0
    oldest: datetime | None = None
    newest: datetime | None = None


def group_unstarted_runs(
    rows: Iterable[tuple[object, object, str | None, str | None, datetime | None]],
) -> dict[str, UnstartedRuns]:
    """Group ``(assignment_id, run_id, stop_reason, trigger type, completed_at)`` rows by assignment.

    Only the stop reasons of :data:`UNSTARTED_STOP_REASONS` count; any other row is ignored.
    """
    out: dict[str, UnstartedRuns] = {}
    for aid, run_id, reason, trigger, ended in rows:
        if reason not in UNSTARTED_STOP_REASONS:
            continue
        group = out.setdefault(str(aid), UnstartedRuns())
        group.run_ids.append(str(run_id))
        if reason == EXPIRED_NOT_STARTED:
            group.expired += 1
            if trigger in EVENT_TRIGGER_TYPES:
                group.expired_events += 1
        else:
            group.superseded += 1
        if isinstance(ended, datetime):
            group.oldest = ended if group.oldest is None or ended < group.oldest else group.oldest
            group.newest = ended if group.newest is None or ended > group.newest else group.newest
    return out


def unstarted_severity(groups: dict[str, UnstartedRuns]) -> str:
    """``high`` when an event-triggered run expired (its event may be lost), ``medium`` otherwise."""
    return "high" if any(g.expired_events for g in groups.values()) else "medium"


def unstarted_summary(groups: dict[str, UnstartedRuns], *, window: timedelta = UNSTARTED_WINDOW) -> str:
    """The ``runs_expired_before_start`` summary: totals, then the assignments with the most such runs."""
    total = sum(len(g.run_ids) for g in groups.values())
    events = sum(g.expired_events for g in groups.values())
    hours = int(window.total_seconds() // 3600)
    summary = f"{total} run(s) of {len(groups)} assignment(s) ended with no worker starting them in the last {hours}h"
    if events:
        summary += f", {events} of them event-triggered (each replayed once, else its event is lost)"
    ranked = sorted(groups.items(), key=lambda kv: (-len(kv[1].run_ids), kv[0]))
    parts = []
    for aid, g in ranked[:UNSTARTED_SUMMARY_ASSIGNMENTS]:
        kinds = ", ".join(
            text for n, text in ((g.expired, f"{g.expired} expired"), (g.superseded, f"{g.superseded} superseded")) if n
        )
        span = ""
        if g.oldest is not None and g.newest is not None:
            span = f", {g.oldest:%d %b %H:%M}Z to {g.newest:%d %b %H:%M}Z"
        parts.append(f"assignment {aid}: {kinds}{span}")
    summary += ": " + "; ".join(parts)
    if len(ranked) > UNSTARTED_SUMMARY_ASSIGNMENTS:
        summary += f"; +{len(ranked) - UNSTARTED_SUMMARY_ASSIGNMENTS} more assignment(s)"
    return summary


def fires_never_started(fired: int, unstarted: int) -> bool:
    """A schedule whose every fire of the window (*fired*, at least one) ended with no start (#4347).

    Every superseded or expired fire stamps ``last_triggered_at``, so :func:`missed_schedule_slots`
    never sees such a schedule; a fire that never started is not a pass.
    """
    return fired > 0 and unstarted >= fired


def missed_schedule_slots(
    *,
    trigger_config: object,
    created_at: datetime | None,
    last_triggered_at: datetime | None,
    resumed_at: datetime | None,
    now: datetime,
    cap: int = SILENT_DELETE_HINT_SLOTS,
) -> int:
    """The cron slots of an enabled schedule that came due with nothing recorded (#2723), at most *cap*.

    The slots are those of ``trigger_config.cron`` (read in its ``timezone``,
    :func:`app.core.utils.schedule_timezone`) after the later of *created_at*,
    *resumed_at* (``schedule_resumed_at``, stamped each time the schedule is
    enabled again) and *last_triggered_at* (stamped by every fire the scheduler
    records: a run, a gate skip, a recorded missed window), and at or before
    *now* minus :data:`SILENT_GRACE`. A slot while the schedule was disabled is
    before its resume, so it never counts; a monthly or yearly cron between two
    slots has none. No cron, or an unreadable one: 0 (the scheduler disables an
    invalid cron itself).
    """
    config = trigger_config if isinstance(trigger_config, dict) else {}
    cron = config.get("cron")
    anchors = [v for v in (created_at, last_triggered_at, resumed_at) if isinstance(v, datetime)]
    if not isinstance(cron, str) or not cron.strip() or not anchors:
        return 0
    zone, _ = schedule_timezone(config)
    horizon = now - SILENT_GRACE
    count = 0
    slot = next_cron_run(cron, max(anchors), tz=zone)
    while slot is not None and slot <= horizon and count < cap:
        count += 1
        slot = next_cron_run(cron, slot, tz=zone)
    return count


def schedule_is_silent(
    *,
    trigger_config: object,
    created_at: datetime | None,
    last_triggered_at: datetime | None,
    resumed_at: datetime | None = None,
    now: datetime,
) -> bool:
    """Whether an enabled schedule missed at least one due slot (:func:`missed_schedule_slots`)."""
    return (
        missed_schedule_slots(
            trigger_config=trigger_config,
            created_at=created_at,
            last_triggered_at=last_triggered_at,
            resumed_at=resumed_at,
            now=now,
            cap=1,
        )
        > 0
    )


def silent_summary(missed: Sequence[int]) -> str:
    """The ``assignment_silent`` summary for schedules that missed *missed* slots each (capped)."""
    summary = f"{len(missed)} schedule(s) missed a due slot with nothing recorded"
    stuck = sum(1 for m in missed if m >= SILENT_DELETE_HINT_SLOTS)
    if stuck:
        summary += (
            f"; {stuck} missed {SILENT_DELETE_HINT_SLOTS} or more slots in a row: once the scheduler and the gate "
            "are ruled out, delete the assignment if its work is over"
        )
    return summary


@dataclass(frozen=True)
class DailyTokens:
    """An agent's tokens of the last 24 hours and of the 7 days before them."""

    today: int = 0
    week: int = 0
    #: How many of those 7 days used tokens.
    active_days: int = 0


def is_cost_spike(usage: DailyTokens) -> bool:
    """Whether a day's tokens spike over the member's own daily average of the week before.

    With fewer than :data:`SPIKE_MIN_ACTIVE_DAYS` active days before there is no usual activity to
    compare with: no spike (#7330). A very large first day stays bounded by the budget limits.
    """
    if usage.today < SPIKE_MIN_TOKENS or usage.active_days < SPIKE_MIN_ACTIVE_DAYS:
        return False
    return usage.today > SPIKE_FACTOR * usage.week / 7


def blocked_without_blocker(
    *,
    blocked_on: object,
    blocked_on_refs: object,
    blocked_reason: str | None = None,
    needs_human: bool | None,
    owner_agent_id: object = None,
    ask: object = None,
    cancelled_blockers: Iterable[str] | None = None,
    payload: object = None,
) -> bool:
    """Whether a blocked item is not black or white (#762).

    No owner, no blocker the platform releases (``blocked_reason`` alone is
    free text), ``needs_human`` without an ask card, or every ``blocked_on``
    entry cancelled or gone (*cancelled_blockers*: those ids) with nothing
    else to release it. An open pull request bound in *payload* is a blocker
    the platform releases (its CI completion or its closing hands it back).
    """
    from app.services.work_item_blocked_refs import blocked_defects, bound_open_pull_request

    bound = bound_open_pull_request(payload)
    if blocked_defects(
        owner_agent_id=owner_agent_id,
        blocked_on=blocked_on,
        blocked_on_refs=blocked_on_refs,
        needs_human=needs_human,
        ask=ask,
        bound_open_pull_request=bound,
    ):
        return True
    lost = set(cancelled_blockers or ())
    waits = [str(b) for b in blocked_on] if isinstance(blocked_on, list) else []
    return bool(waits) and set(waits) <= lost and not (blocked_on_refs or needs_human or bound)


# ── The read ─────────────────────────────────────────────────────────────────


@dataclass
class FleetHealthReport:
    fleet_id: str
    fleet_name: str
    status: str
    members: list[dict[str, Any]]
    findings: list[FleetFinding]
    #: The live dismissals of the fleet (#12014), each with ``hides``.
    dismissed: list[dict[str, Any]] = field(default_factory=list)
    #: Chains waiting on a person's open decision (#2326): informational, no finding.
    waiting_on_people: list[dict[str, Any]] = field(default_factory=list)

    @property
    def healthy(self) -> bool:
        return not self.findings

    def structured(self) -> dict[str, Any]:
        """What an activation check reads: ``healthy`` false is the red signal."""
        return {
            "fleet_id": self.fleet_id,
            "healthy": self.healthy,
            "status": self.status,
            "findings": [f.as_dict() for f in self.findings],
            "dismissed": [dict(d) for d in self.dismissed],
            "waiting_on_people": [dict(w) for w in self.waiting_on_people],
        }


async def build_fleet_health_report(
    db: AsyncSession,
    fleet: Fleet,
    *,
    user_id: str,
    run_scope: Any,
    now: datetime | None = None,
) -> FleetHealthReport:
    """The member verdicts plus every finding of the module docstring."""
    from app.services.fleet_views import build_fleet_health

    now = now or datetime.now(UTC)
    status, members, _in_workspace = await build_fleet_health(db, fleet, user_id=user_id, run_scope=run_scope, now=now)
    ids = [m.agent_id for m in members]
    findings: list[FleetFinding] = []
    person_waits: list[dict[str, Any]] = []

    failing = [m.agent_id for m in members if m.status == "failing"]
    if failing:
        findings.append(_finding("member_failing", f"{len(failing)} member(s) failing", failing))
    disabled = [m.agent_id for m in members if not m.enabled]
    if disabled:
        findings.append(_finding("member_disabled", f"{len(disabled)} member(s) disabled", disabled))
    held = [m.agent_id for m in members if not m.enabled and m.open_work_items > 0]
    if held:
        findings.append(_finding("disabled_owner", f"{len(held)} disabled member(s) still own open work items", held))

    findings += await _assignment_findings(db, ids, run_scope=run_scope, now=now)
    findings += await _starvation_findings(db, now=now)
    findings += await _work_item_findings(db, fleet, ids, user_id=user_id, now=now, person_waits=person_waits)
    findings += await _shared_state_findings(db, fleet, user_id=user_id, now=now)
    findings += await _handover_findings(db, fleet)
    findings += await _cost_findings(db, ids, run_scope=run_scope, now=now)
    findings += await _lending_findings(db, ids)
    findings = with_ids(fleet.id, findings)
    active, dismissed = split_findings(findings, getattr(fleet, "health_dismissals", None), now)

    return FleetHealthReport(
        fleet_id=str(fleet.id),
        fleet_name=fleet.name,
        status=status,
        members=[
            {
                "agent_id": str(m.agent_id),
                "status": m.status,
                "open_work_items": m.open_work_items,
                "stale_work_items": m.stale_work_items,
            }
            for m in members
        ],
        findings=active,
        dismissed=dismissed,
        waiting_on_people=person_waits,
    )


def with_ids(fleet_id: object, findings: Sequence[FleetFinding]) -> list[FleetFinding]:
    """*findings* with their stable id (#12014), computed on the whole evidence set."""
    return [replace(f, id=finding_id(fleet_id, f.kind, f.all_evidence)) for f in findings]


async def _assignment_findings(
    db: AsyncSession, agent_ids: Sequence[uuid.UUID], *, run_scope: Any, now: datetime
) -> list[FleetFinding]:
    from app.models.assignment import Assignment, AssignmentRun

    if not agent_ids:
        return []
    rows = (
        await db.execute(
            select(
                Assignment.id,
                Assignment.trigger_type,
                Assignment.trigger_config,
                Assignment.created_at,
                Assignment.last_triggered_at,
                Assignment.schedule_resumed_at,
            ).where(Assignment.agent_id.in_(list(agent_ids)), Assignment.enabled.is_(True))
        )
    ).all()
    if not rows:
        return []
    missed_by: dict[uuid.UUID, int] = {}
    for aid, trigger, config, created, last, resumed in rows:
        if trigger != "schedule":
            continue
        missed = missed_schedule_slots(
            trigger_config=config, created_at=created, last_triggered_at=last, resumed_at=resumed, now=now
        )
        if missed:
            missed_by[aid] = missed
    unstarted = await _unstarted_runs(db, rows, run_scope=run_scope, now=now)
    for aid in await _schedules_never_started(db, rows, unstarted, run_scope=run_scope, now=now):
        # #4347: every fire of the window superseded or expired; reported as one missed slot.
        missed_by.setdefault(aid, 1)
    silent = list(missed_by)
    rank = (
        func.row_number()
        .over(
            partition_by=AssignmentRun.assignment_id,
            order_by=(AssignmentRun.created_at.desc(), AssignmentRun.id.desc()),
        )
        .label("rank")
    )
    ranked = (
        select(
            AssignmentRun.assignment_id,
            AssignmentRun.status,
            AssignmentRun.interrupted,
            AssignmentRun.stop_reason,
            AssignmentRun.result_delivered,
            rank,
        )
        .where(AssignmentRun.assignment_id.in_([r[0] for r in rows]), run_scope)
        .subquery()
    )
    # A window wide enough to find FAILING_RUNS judged runs among interruptions.
    run_rows: Sequence[Any] = (
        await db.execute(
            select(
                ranked.c.assignment_id,
                ranked.c.status,
                ranked.c.interrupted,
                ranked.c.stop_reason,
                ranked.c.result_delivered,
            )
            .where(ranked.c.rank <= FAILING_RUNS * 3)
            .order_by(ranked.c.assignment_id, ranked.c.rank)
        )
    ).all()
    by_assignment: dict[uuid.UUID, list[Sequence[Any]]] = {}
    for aid, *ending in run_rows:
        by_assignment.setdefault(aid, []).append(ending)
    failing = [aid for aid, runs in by_assignment.items() if assignment_is_failing(runs)]
    out: list[FleetFinding] = []
    if failing:
        out.append(
            _finding(
                "assignment_failing",
                f"{len(failing)} assignment(s) failed their last {FAILING_RUNS} runs",
                failing,
            )
        )
    if silent:
        out.append(
            _finding(
                "assignment_silent",
                silent_summary(list(missed_by.values())),
                silent,
            )
        )
    if unstarted:
        out.append(
            _finding(
                "runs_expired_before_start",
                unstarted_summary(unstarted),
                [run_id for _aid, group in sorted(unstarted.items()) for run_id in group.run_ids],
                severity=unstarted_severity(unstarted),
            )
        )
    out += await _dropped_delivery_findings([r[0] for r in rows])
    if any(_hears_case_events(trigger, config) for _aid, trigger, config, *_rest in rows):
        out += await _cancelled_pass_findings()
        out += await _stalled_pass_findings()
    return out


async def _unstarted_runs(
    db: AsyncSession, rows: Sequence[Any], *, run_scope: Any, now: datetime
) -> dict[str, UnstartedRuns]:
    """#4347: the members' runs ended in :data:`UNSTARTED_WINDOW` with no worker starting them, by assignment."""
    from app.models.assignment import AssignmentRun

    trigger_of = {str(aid): trigger for aid, trigger, *_rest in rows}
    found = (
        await db.execute(
            select(AssignmentRun.assignment_id, AssignmentRun.id, AssignmentRun.stop_reason, AssignmentRun.completed_at)
            .where(
                AssignmentRun.assignment_id.in_([r[0] for r in rows]),
                AssignmentRun.stop_reason.in_(UNSTARTED_STOP_REASONS),
                AssignmentRun.completed_at >= now - UNSTARTED_WINDOW,
                run_scope,
            )
            .order_by(AssignmentRun.completed_at, AssignmentRun.id)
        )
    ).all()
    return group_unstarted_runs(
        (aid, run_id, reason, trigger_of.get(str(aid)), ended) for aid, run_id, reason, ended in found
    )


async def _schedules_never_started(
    db: AsyncSession, rows: Sequence[Any], unstarted: dict[str, UnstartedRuns], *, run_scope: Any, now: datetime
) -> list[uuid.UUID]:
    """#4347: the schedules with unstarted fires whose every run of the window ended with no start."""
    from app.models.assignment import AssignmentRun

    candidates = [aid for aid, trigger, *_rest in rows if trigger == "schedule" and str(aid) in unstarted]
    if not candidates:
        return []
    fired = dict(
        (
            await db.execute(
                select(AssignmentRun.assignment_id, func.count())
                .where(
                    AssignmentRun.assignment_id.in_(candidates),
                    AssignmentRun.created_at >= now - UNSTARTED_WINDOW,
                    run_scope,
                )
                .group_by(AssignmentRun.assignment_id)
            )
        ).all()
    )
    return [
        aid for aid in candidates if fires_never_started(int(fired.get(aid) or 0), len(unstarted[str(aid)].run_ids))
    ]


async def _starvation_findings(db: AsyncSession, *, now: datetime) -> list[FleetFinding]:
    """#4347: the open assignment queue starvation episode (#2040), as a platform-level finding.

    The episode's counts span every tenant, so the finding answers only that the workers are short
    and since when: no queue depth, oldest wait or expiry count reaches a fleet owner.
    """
    from app.services.run_queue_starvation import open_starvation_episode

    episode = await open_starvation_episode(db, now=now)
    if not episode:
        return []
    summary = f"The platform's assignment workers are short since {episode['since']}: due runs wait for a free worker"
    return [_finding("worker_starvation", summary, [f"since:{episode['since']}"], severity="high")]


def _hears_case_events(trigger: object, config: object) -> bool:
    """#4049: an automation the CTEM case passes feed (a ``platform_event`` trigger on a ``ctem_case.*`` event)."""
    from app.services.platform_events import TRIGGER_TYPE, event_names

    if trigger != TRIGGER_TYPE or not isinstance(config, dict):
        return False
    return any(name.startswith("ctem_case.") for name in event_names(config))


async def _cancelled_pass_findings() -> list[FleetFinding]:
    """#4049, #4076: the CTEM passes cancelled past their budget in the rolling hour, each with its count and last time."""
    from app.services.ctem.scheduling.background_passes import cancel_note, cancelled_passes, pass_id

    cancelled = await cancelled_passes()
    if not cancelled:
        return []
    parts = [
        f"'{name}' x{c['count']}{_last_at_text(c.get('last_at'))} ({cancel_note(name)})"
        for name, c in sorted(cancelled.items())
    ]
    summary = f"{len(cancelled)} CTEM pass(es) cancelled past their budget in the last hour: " + "; ".join(parts)
    # #4703: the evidence names each pass by the id get_ctem_pass_outcomes(name=...) takes as is.
    evidence = [f"{pass_id(name)}:{c['count']}" for name, c in sorted(cancelled.items())]
    return [_finding("ctem_pass_cancelled", summary, evidence)]


async def _stalled_pass_findings() -> list[FleetFinding]:
    """#4349: the CTEM decide passes whose newest runs decided nothing while rows waited for them."""
    from app.services.ctem.scheduling.pass_runs import stalled_passes

    stalled = await stalled_passes()
    if not stalled:
        return []
    parts = [
        f"'{name}' decided 0 rows on its last {s['runs']} runs, {s['deferred']} left waiting"
        for name, s in sorted(stalled.items())
    ]
    summary = f"{len(stalled)} CTEM decide pass(es) stalled: " + "; ".join(parts)
    return [_finding("ctem_pass_stalled", summary, [f"{name}:{s['deferred']}" for name, s in sorted(stalled.items())])]


def _last_at_text(last_at: object) -> str:
    """#4076: ', last at HH:MMZ' for a cancellation's epoch seconds, so a reader sees when they stopped."""
    try:
        moment = datetime.fromtimestamp(int(str(last_at)), tz=UTC)
    except (TypeError, ValueError, OverflowError, OSError):
        return ""
    return f", last at {moment:%H:%M}Z"


async def _dropped_delivery_findings(assignment_ids: Sequence[uuid.UUID]) -> list[FleetFinding]:
    """#4021: the automations whose re-raised case events were dropped at their queue limit this burst."""
    from app.services.ctem.cases.case_drop_catch_up import dropped_bursts

    bursts = await dropped_bursts(assignment_ids)
    if not bursts:
        return []
    dropped = sum(b["count"] for b in bursts.values())
    waiting = sum(b["waiting"] or 0 for b in bursts.values())
    summary = f"{dropped} case delivery(ies) dropped at the queue limit of {len(bursts)} automation(s)"
    if waiting:
        summary += f", {waiting} case(s) still waiting for their catch-up"
    return [_finding("case_deliveries_dropped", summary, [f"{aid}:{b['count']}" for aid, b in sorted(bursts.items())])]


async def _work_item_findings(
    db: AsyncSession,
    fleet: Fleet,
    agent_ids: Sequence[uuid.UUID],
    *,
    user_id: str,
    now: datetime,
    person_waits: list[dict[str, Any]] | None = None,
) -> list[FleetFinding]:
    from app.core.utils import safe_uuid
    from app.models.work_item import WORK_ITEM_OPEN_STATUSES, WorkItem
    from app.services.work_item import (
        CLAIM_HELD_STATUSES,
        _holder_alive_clause,
        _visible_clause,
        _workspace_tiers,
        fleet_work_item_clause,
    )

    readable, _ = await _workspace_tiers(db, user_id)
    scope = and_(
        _visible_clause(safe_uuid(user_id) if user_id else None, readable),
        fleet_work_item_clause(agent_ids, fleet.workspace_id),
        WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES),
    )
    out: list[FleetFinding] = []
    orphaned = (
        (
            await db.execute(
                select(WorkItem.id).where(
                    scope,
                    WorkItem.status.in_(CLAIM_HELD_STATUSES),
                    WorkItem.claimed_by_run_id.isnot(None),
                    not_(_holder_alive_clause(WorkItem.claimed_by_run_id)),  # type: ignore[no-untyped-call]
                )
            )
        )
        .scalars()
        .all()
    )
    if orphaned:
        out.append(_finding("orphaned_claim", f"{len(orphaned)} item(s) held by a run that ended", orphaned))
    overdue = (
        await db.execute(
            select(WorkItem.id, WorkItem.needs_human).where(scope, WorkItem.due_at.isnot(None), WorkItem.due_at < now)
        )
    ).all()
    past_due = [wid for wid, human in overdue if not human]
    if past_due:
        # Late only because it waits on its case's open decision: not an owner's question (#4388).
        from app.services.work_item_case_decision_fold import items_waiting_on_case_decision

        behind = await items_waiting_on_case_decision(db, past_due)
        past_due = [wid for wid in past_due if wid not in behind]
    if past_due:
        out.append(_finding("past_due", f"{len(past_due)} open item(s) past their due date", past_due))
    # A person's open decision past its due date: its card is the decision (remind, never a new card).
    decisions_due = [wid for wid, human in overdue if human]
    if decisions_due:
        out.append(
            _finding(
                "decision_past_due",
                f"{len(decisions_due)} open decision(s) past their due date",
                decisions_due,
            )
        )
    stranded = await _not_picked_up(db, scope, now)
    if stranded:
        out.append(
            _finding(
                "not_picked_up",
                f"{len(stranded)} open item(s) no inbox will take: no owner, an owner with no work-item "
                "inbox, or inboxes that filter them out",
                stranded,
            )
        )
    unapplied, queued = await _answered_unapplied(db, scope, now)
    stopped = await _stopped_answers(db, unapplied)
    out.extend(answered_findings([wid for wid in unapplied if wid not in stopped], queued, stopped))
    asked = await _asked_unclaimed(db, scope, now)
    if asked:
        out.append(
            _finding(
                "ask_inbox_unclaimed",
                f"{len(asked)} item(s) a person sent to their owner's inbox "
                f"{int(UNAPPLIED_AFTER.total_seconds() // 60)} minutes ago or more that no inbox took",
                asked,
            )
        )
    blocked = (
        await db.execute(
            select(
                WorkItem.id,
                WorkItem.blocked_on,
                WorkItem.blocked_on_refs,
                WorkItem.blocked_reason,
                WorkItem.needs_human,
                WorkItem.owner_agent_id,
                WorkItem.ask,
                WorkItem.payload,
            )
            # A scheduled one-off blocked or missed is released by its own reschedule
            # and cancel actions, outside the black-or-white rule (#862).
            .where(scope, WorkItem.status == "blocked", WorkItem.action_mode.is_(None))
        )
    ).all()
    waited = {safe_uuid(str(b)) for row in blocked for b in (row[1] or [])} - {None}
    live = (
        {
            str(i)
            for i in (
                await db.execute(select(WorkItem.id).where(WorkItem.id.in_(waited), WorkItem.status != "cancelled"))
            )
            .scalars()
            .all()
        }
        if waited
        else set()
    )
    bare = [
        wid
        for wid, on, refs, reason, human, owner, ask, payload in blocked
        if blocked_without_blocker(
            blocked_on=on,
            blocked_on_refs=refs,
            blocked_reason=reason,
            needs_human=human,
            owner_agent_id=owner,
            ask=ask,
            cancelled_blockers={str(b) for b in on or []} - live,
            payload=payload,
        )
    ]
    if bare:
        out.append(
            _finding(
                "blocked_without_blocker",
                f"{len(bare)} blocked item(s) not black or white: no owner, no real blocker, "
                "or a person's decision without its ask card",
                bare,
            )
        )
    from app.services.work_item_ask_backfill import card_unreadable

    waiting = (await db.execute(select(WorkItem.id, WorkItem.ask).where(scope, WorkItem.needs_human.is_(True)))).all()
    unreadable = [wid for wid, ask in waiting if card_unreadable(ask)]
    if unreadable:
        out.append(
            _finding(
                "decision_card_not_readable",
                f"{len(unreadable)} item(s) wait for a person on a card they cannot read",
                unreadable,
            )
        )
    out += await _decision_reach_findings(db, scope, now)
    out += await _wait_graph_findings(db, scope, now, person_waits=person_waits)
    return out


#: Decision gates read per fleet for ``decision_recipient_inactive``.
DECISION_REACH_SCAN = 200


async def _decision_reach_findings(db: AsyncSession, scope: Any, now: datetime) -> list[FleetFinding]:
    """``decision_recipient_inactive`` over the fleet's open gates (#2390)."""
    from app.models.work_item import WorkItem
    from app.services.work_item_decision_reach import inactive_reasons

    gates = (
        await db.execute(
            select(
                WorkItem.id,
                WorkItem.waits_for_user_id,
                WorkItem.waits_for_group_ids,
                WorkItem.user_id,
            )
            .where(scope, WorkItem.needs_human.is_(True))
            .order_by(WorkItem.last_activity_at.desc())
            .limit(DECISION_REACH_SCAN)
        )
    ).all()
    if not gates:
        return []
    out: list[FleetFinding] = []
    reasons = await inactive_reasons(db, [(g[1] or g[3], g[2]) for g in gates], now=now)
    inactive = [g[0] for g, reason in zip(gates, reasons, strict=True) if reason]
    if inactive:
        out.append(
            _finding(
                "decision_recipient_inactive",
                f"{len(inactive)} decision(s) wait for a recipient that is unlikely to see them",
                inactive,
            )
        )
    return out


#: How long an answered, open, unclaimed decision waits before ``answered_decision_queued``.
UNAPPLIED_AFTER = timedelta(minutes=15)
#: How long an answer nothing applied waits before ``answered_decision_unapplied`` (#5996): minutes, not a quarter.
ANSWER_UNAPPLIED_AFTER = timedelta(minutes=2)


def _as_utc(at: datetime) -> datetime:
    return at if at.tzinfo is not None else at.replace(tzinfo=UTC)


#: Open items read per fleet for ``not_picked_up``, newest first.
NOT_PICKED_UP_SCAN = 500
#: The pickup states that mean nothing will ever take the item by itself.
STRANDED_PICKUP_STATES = frozenset({"unassigned", "manual", "filtered_out"})


async def _not_picked_up(db: AsyncSession, scope: Any, now: datetime) -> list[uuid.UUID]:
    """The open, unscheduled items of *scope* in a :data:`STRANDED_PICKUP_STATES` state.

    The pickup is the dispatch's own rule (``work_item_context.pickup_inboxes``
    then ``pickup_state``), so an item whose pull request CI runs, or that is
    deferred by ``not_before`` to an inbox that takes it, is never reported.
    """
    from app.models.work_item import WorkItem
    from app.services.work_item_context import pickup_inboxes, pickup_state

    rows = (
        await db.execute(
            select(
                WorkItem.id, WorkItem.owner_agent_id, WorkItem.not_before, WorkItem.payload, WorkItem.correlation_key
            )
            .where(scope, WorkItem.status == "open", WorkItem.action_mode.is_(None))
            .order_by(WorkItem.created_at.desc())
            .limit(NOT_PICKED_UP_SCAN)
        )
    ).all()
    items = [_open_item(wid, owner, not_before, payload) for wid, owner, not_before, payload, _key in rows]
    if not items:
        return []
    inboxes = await pickup_inboxes(db, items)
    stranded = [
        row
        for row, item in zip(rows, items, strict=True)
        if pickup_state(item, inboxes.get(row[0], []), now) in STRANDED_PICKUP_STATES
    ]
    listeners = await _work_item_listeners(db, {row[1] for row in stranded if row[1]})
    return [row[0] for row in stranded if not _heard_by_listener(row[1], row[4], listeners, status="open")]


def _open_item(item_id: object, owner: object, not_before: Any, payload: Any) -> dict[str, Any]:
    """An open, unscheduled item as ``pickup_state`` reads it."""
    return {
        "id": str(item_id),
        "status": "open",
        "owner_agent_id": str(owner) if owner else None,
        "not_before": not_before.isoformat() if not_before else None,
        "payload": payload or {},
        "scheduled": None,
    }


async def new_item_not_picked_up(db: AsyncSession, item: WorkItem, now: datetime) -> bool:
    """Whether *item*, built and not stored, would be a ``not_picked_up`` finding once filed open (#7287).

    The answer of :func:`_not_picked_up`, on the item's own values.
    """
    from app.services.work_item_context import new_item_inboxes, pickup_state

    owner = item.owner_agent_id
    read = _open_item(item.id, owner, item.not_before, item.payload)
    if pickup_state(read, await new_item_inboxes(db, item), now) not in STRANDED_PICKUP_STATES:
        return False
    listeners = await _work_item_listeners(db, {owner} if owner else set())
    return not _heard_by_listener(owner, item.correlation_key, listeners, status="open")


async def _stopped_answers(db: AsyncSession, unapplied: list[uuid.UUID]) -> list[uuid.UUID]:
    """The *unapplied* items for which the platform starts no further run (#6475), in their order."""
    from app.models.work_item import WorkItem
    from app.services.work_item_answer_consumers import pending_answer, stop_reason

    if not unapplied:
        return []
    rows = (await db.execute(select(WorkItem.id, WorkItem.payload).where(WorkItem.id.in_(unapplied)))).all()
    ended = {wid for wid, payload in rows if stop_reason(pending_answer(payload) or {})}
    return [wid for wid in unapplied if wid in ended]


def answered_findings(
    unapplied: list[uuid.UUID], queued: list[uuid.UUID], stopped: list[uuid.UUID] | None = None
) -> list[FleetFinding]:
    """The findings of answered decisions left open: nothing applied them, their runs are
    stopped (#6475), or they wait on a queue (#5416)."""
    minutes = int(UNAPPLIED_AFTER.total_seconds() // 60)
    out: list[FleetFinding] = []
    if unapplied:
        out.append(
            _finding(
                "answered_decision_unapplied",
                f"{len(unapplied)} answered decision(s) open for "
                f"{int(ANSWER_UNAPPLIED_AFTER.total_seconds() // 60)} minutes or more that nothing applied: "
                "no run of their owner is applying them",
                unapplied,
            )
        )
    if stopped:
        out.append(
            _finding(
                "answered_decision_stopped",
                f"{len(stopped)} answered decision(s) left open for which no further run starts: their runs ended "
                "without completing them, or a change is already recorded for the decision",
                stopped,
            )
        )
    if queued:
        out.append(
            _finding(
                "answered_decision_queued",
                f"{len(queued)} answered decision(s) open for {minutes} minutes or more waiting behind their "
                "owner's queue: a run for them is queued or running, or the owner's inbox takes them next; "
                "no automation is missing",
                queued,
            )
        )
    return out


async def _answered_unapplied(db: AsyncSession, scope: Any, now: datetime) -> tuple[list[uuid.UUID], list[uuid.UUID]]:
    """Open, unclaimed answered items left idle: (unapplied, queued) (#3127, #5416, #5996).

    Unapplied, idle :data:`ANSWER_UNAPPLIED_AFTER` or more: an answer the
    platform still owes (``unapplied`` stamped, or a run of the owner started
    for it that ended without applying it) with no run in flight for the
    item; or, idle :data:`UNAPPLIED_AFTER`, a consumer was there and none is
    left now with no run in flight. Queued, idle :data:`UNAPPLIED_AFTER`: a
    consumer was there at answer time and a run for the item is queued or
    running, or an enabled inbox of the owner still takes it: the answer
    waits behind the owner's queue, no automation is missing.
    """
    from app.models.work_item import WorkItem
    from app.services.work_item_answer_consumers import (
        has_answer_consumer,
        held_for_ai,
        items_with_runs_in_flight,
        pending_answer,
        waiting_answer,
    )

    rows = (
        await db.execute(
            select(WorkItem.id, WorkItem.payload, WorkItem.last_activity_at)
            .where(
                scope,
                WorkItem.status == "open",
                WorkItem.claimed_by_agent_id.is_(None),
                WorkItem.action_mode.is_(None),
                WorkItem.last_activity_at < now - ANSWER_UNAPPLIED_AFTER,
            )
            .order_by(WorkItem.created_at.desc())
            .limit(NOT_PICKED_UP_SCAN)
        )
    ).all()
    # An answer held while AI is off is applied by the platform tick (#7346): no automation is missing.
    owed = [wid for wid, payload, _at in rows if pending_answer(payload) and not held_for_ai(payload)]
    if owed:
        running = await items_with_runs_in_flight(db, owed)
        owed = [wid for wid in owed if wid not in running]
    unapplied = owed
    settled = now - UNAPPLIED_AFTER
    waiting = [
        wid
        for wid, payload, at in rows
        if waiting_answer(payload) and not pending_answer(payload) and (at is None or _as_utc(at) < settled)
    ]
    if not waiting:
        return unapplied, []
    in_flight = await items_with_runs_in_flight(db, waiting)
    queued: list[uuid.UUID] = []
    for wid in waiting:
        if wid in in_flight:
            queued.append(wid)
            continue
        item = await db.get(WorkItem, wid)
        if item is not None and await has_answer_consumer(db, item, previous_status="blocked"):
            queued.append(wid)
        else:
            unapplied.append(wid)
    return unapplied, queued


def ask_left_unclaimed(payload: Any, *, last_activity_at: datetime | None, now: datetime) -> bool:
    """Whether an ask sent through the inbox (``payload._ask.via`` "inbox") waits since
    :data:`UNAPPLIED_AFTER` or more with nothing moved on the item since (#4111)."""
    sent = (payload or {}).get("_ask") if isinstance(payload, dict) else None
    if not isinstance(sent, dict) or sent.get("via") != "inbox":
        return False
    try:
        at = datetime.fromisoformat(str(sent.get("at")))
    except ValueError:
        return False
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    if now - at < UNAPPLIED_AFTER:
        return False
    if last_activity_at is None:
        return True
    last = last_activity_at if last_activity_at.tzinfo else last_activity_at.replace(tzinfo=UTC)
    return last <= at + timedelta(seconds=1)


async def _asked_unclaimed(db: AsyncSession, scope: Any, now: datetime) -> list[uuid.UUID]:
    """Open, unclaimed items an ask sent to their owner's inbox that no inbox took (#4111)."""
    from app.models.work_item import WorkItem

    rows = (
        await db.execute(
            select(WorkItem.id, WorkItem.payload, WorkItem.last_activity_at)
            .where(
                scope,
                WorkItem.status == "open",
                WorkItem.claimed_by_agent_id.is_(None),
                WorkItem.action_mode.is_(None),
                WorkItem.last_activity_at < now - UNAPPLIED_AFTER,
            )
            .order_by(WorkItem.created_at.desc())
            .limit(NOT_PICKED_UP_SCAN)
        )
    ).all()
    return [wid for wid, payload, last in rows if ask_left_unclaimed(payload, last_activity_at=last, now=now)]


#: The key of a CTEM case loop's own item (``ctem:f1:case:<case id>``): the loop is run by its
#: ``ctem_case.*`` listener ("Case opened or reopened"), which never names the item's key.
_CASE_LOOP_ITEM_KEY = re.compile(r"^ctem:f\d+:case:")
#: Stand-in for an owner that hears ``ctem_case.*`` events in :func:`_work_item_listeners`.
_CASE_EVENTS = "ctem_case.*"
#: The filter keys judged against the item's current status (#6208).
_STATUS_FILTER_KEYS = ("status", "previous_status")


async def _work_item_listeners(db: AsyncSession, owners: set[uuid.UUID]) -> dict[uuid.UUID, list[Any]]:
    """Per owner, the filters of its enabled ``platform_event`` assignments that hear
    ``work_item.*`` events on a filtered ``correlation_key``, plus :data:`_CASE_EVENTS`
    when one hears ``ctem_case.*`` events.

    Such an assignment works the items its filter can match (#1680), so an open item
    it hears is not stranded though no work-item inbox takes it; a CTEM case loop's
    own item is worked by the loop's ``ctem_case.*`` listener.
    """
    from app.models.assignment import Assignment
    from app.services.integration_event_filters import trigger_filter

    if not owners:
        return {}
    rows = (
        await db.execute(
            select(Assignment.trigger_type, Assignment.agent_id, Assignment.trigger_config).where(
                Assignment.agent_id.in_(list(owners)),
                Assignment.enabled.is_(True),
                Assignment.trigger_type == "platform_event",
            )
        )
    ).all()
    out: dict[uuid.UUID, list[Any]] = {}
    for trigger, agent_id, config in rows:
        if _hears_case_events(trigger, config):
            out.setdefault(agent_id, []).append(_CASE_EVENTS)
        event = (config or {}).get("event") if isinstance(config, dict) else None
        events = [event] if isinstance(event, str) else list(event or [])
        if not any(isinstance(e, str) and e.startswith("work_item.") for e in events):
            continue
        conditions = trigger_filter(config)
        if conditions.get("correlation_key") is not None:
            out.setdefault(agent_id, []).append(conditions)
    return out


def _listener_can_hear(conditions: Any, key: str, status: str | None) -> bool:
    """Whether a listener filter can match an item keyed *key* in its current *status* (#6208).

    The key must match, and a ``status`` or ``previous_status`` the filter names must match
    the item's current status: a listener for a blocked item answered (``previous_status``
    blocked) never hears an item that is open and has no blocker.
    """
    from app.services.integration_event_filters import field_matches

    if not isinstance(conditions, dict):
        return False
    item = {"correlation_key": key}
    if not field_matches(item, "correlation_key", conditions.get("correlation_key")):
        return False
    for name in _STATUS_FILTER_KEYS:
        if name in conditions and not field_matches({name: status}, name, conditions[name]):
            return False
    return True


def _heard_by_listener(
    owner: uuid.UUID | None,
    key: str | None,
    listeners: dict[uuid.UUID, list[Any]],
    *,
    status: str | None = "open",
) -> bool:
    """Whether an event listener of *owner* can hear the item keyed *key* in its current *status*.

    An item with no owner or no key is never heard: it stays stranded.
    """
    if owner is None or not key:
        return False
    for conditions in listeners.get(owner, []):
        if conditions == _CASE_EVENTS:
            if _CASE_LOOP_ITEM_KEY.match(key):
                return True
            continue
        if _listener_can_hear(conditions, key, status):
            return True
    return False


async def _wait_graph_findings(
    db: AsyncSession, scope: Any, now: datetime, *, person_waits: list[dict[str, Any]] | None = None
) -> list[FleetFinding]:
    """``wait_cycle`` and ``blocked_chain_stalled`` over the fleet's open items (#606).

    The chains waiting on a person's open decision go to *person_waits* (#2326).
    """
    from app.services.work_item_wait_cycles import (
        find_cycles,
        load_nodes,
        person_wait_chains,
        stalled_chains,
    )

    nodes = await load_nodes(db, scope=scope)
    cycles = find_cycles(nodes)
    out: list[FleetFinding] = []
    in_cycles = sorted({i for cycle in cycles for _, i in cycle})
    if in_cycles:
        out.append(
            _finding("wait_cycle", f"{len(cycles)} wait cycle(s): blocked items waiting on each other", in_cycles)
        )
    chains = stalled_chains(nodes, now, in_cycles=in_cycles)
    stalled = [i for chain in chains for i in chain]
    if stalled:
        out.append(
            _finding(
                "blocked_chain_stalled",
                f"{len(chains)} blocked chain(s) with no activity on any item for 2 hours or more, "
                "not waiting on a person's open decision",
                stalled,
            )
        )
    if person_waits is not None:
        person_waits.extend(person_wait_rows(nodes, person_wait_chains(nodes, now, in_cycles=in_cycles), now))
    return out


def person_wait_rows(nodes: dict[str, Any], chains: Sequence[Sequence[str]], now: datetime) -> list[dict[str, Any]]:
    """One row per chain waiting on people: its items, the decisions, their recipients and age (#2326). Pure."""
    from app.services.work_item_wait_cycles import chain_ends

    rows: list[dict[str, Any]] = []
    for chain in chains:
        ends = chain_ends(chain, nodes)
        since = [s for s in (nodes[i].created_at or nodes[i].last_activity_at for i in ends) if s is not None]
        oldest = min((s if s.tzinfo else s.replace(tzinfo=UTC)) for s in since) if since else None
        rows.append(
            {
                "items": list(chain),
                "decisions": ends,
                "recipients": sorted({nodes[i].recipient or "administrators" for i in ends}),
                "age_hours": round((now - oldest).total_seconds() / 3600, 1) if oldest else None,
            }
        )
    return rows


async def _shared_state_findings(db: AsyncSession, fleet: Fleet, *, user_id: str, now: datetime) -> list[FleetFinding]:
    """``oversize_state`` and ``stale_state``: the entries the fleet's hygiene counts count (#7287).

    One definition and one population with ``GET /fleets/{id}/health`` and the
    hourly sweep's item (``services/shared_state.py``, ``_hygiene_clauses``).
    """
    from app.core.config import settings
    from app.services.coordination_scope import fleet_shared_states_clause
    from app.services.shared_state import visible_shared_state_hygiene_keys

    keys = await visible_shared_state_hygiene_keys(
        db, user_id=user_id, scope=fleet_shared_states_clause(fleet.id), now=now
    )
    oversize, stale = keys["oversize_keys"], keys["stale_keys"]
    out: list[FleetFinding] = []
    if oversize:
        limit = int(settings.shared_state_value_soft_limit_chars)
        out.append(
            _finding("oversize_state", f"{len(oversize)} shared-state entr(y/ies) over {limit:,} characters", oversize)
        )
    if stale:
        days = settings.shared_state_stale_after_days
        out.append(
            _finding(
                "stale_state",
                f"{len(stale)} shared-state entr(y/ies) unchanged for {days} days, or past the date that ends them",
                stale,
            )
        )
    return out


async def _handover_findings(db: AsyncSession, fleet: Fleet) -> list[FleetFinding]:
    from app.services.fleets import fleet_boundary_violations

    violations = await fleet_boundary_violations(db, fleet)
    if not violations:
        return []
    pairs = [f"{v.source_agent_id}->{v.target_agent_id}" for v in violations]
    return [
        _finding(
            "handover_not_allowed",
            f"{len(pairs)} handover(s) into a member the fleet does not expose: "
            + await _handover_lines(db, violations),
            pairs,
        )
    ]


async def _lending_findings(db: AsyncSession, ids: Sequence[uuid.UUID]) -> list[FleetFinding]:
    """Shared members bound to their owner's personal integrations the owner withholds."""
    from app.models.agent import Agent
    from app.models.integration import Integration
    from app.services.integration_credentials import (
        PER_USER_CREDENTIAL_MODE,
        canonical_integration_ids,
        flatten_binding_ids,
        lent_integration_ids,
    )

    if not ids:
        return []
    agents = (await db.execute(select(Agent).where(Agent.id.in_(list(ids))))).scalars().all()
    wanted: list[tuple[Any, set[str]]] = []
    for agent in agents:
        if not (agent.shared_group_ids or agent.shared_user_ids) or agent.is_company_managed:
            continue
        unlent = canonical_integration_ids(flatten_binding_ids(agent.integration_bindings)) - lent_integration_ids(
            agent
        )
        if unlent and agent.user_id is not None:
            wanted.append((agent, unlent))
    if not wanted:
        return []
    all_ids = sorted({i for _agent, unlent in wanted for i in unlent})
    rows = (
        await db.execute(
            select(
                Integration.id,
                Integration.user_id,
                Integration.shared_group_ids,
                Integration.shared_user_ids,
            ).where(
                Integration.id.in_([uuid.UUID(i) for i in all_ids]),
                Integration.is_company_managed.is_(False),
                or_(Integration.credential_mode.is_(None), Integration.credential_mode != PER_USER_CREDENTIAL_MODE),
            )
        )
    ).all()
    by_id = {str(row[0]): row for row in rows}
    pairs = [
        f"{agent.id}:{iid}"
        for agent, unlent in sorted(wanted, key=lambda kv: str(kv[0].id))
        for iid in sorted(unlent)
        if iid in by_id and by_id[iid][1] == agent.user_id and not _audience_holds(agent, by_id[iid])
    ]
    if not pairs:
        return []
    members = len({p.split(":", 1)[0] for p in pairs})
    return [
        _finding(
            "shared_agent_without_lending",
            f"{members} shared member(s) bound to {len(pairs)} personal integration(s) of their owner they do not lend",
            pairs,
        )
    ]


def _audience_holds(agent: Any, row: Any) -> bool:
    """True when the integration *row* is already shared with every group and
    person *agent* is shared with: they use it as their own, nothing to lend
    (the rule of ``shared_agent_personal_integrations``, the settings banner)."""
    groups = {str(g) for g in (agent.shared_group_ids or [])}
    people = {str(u) for u in (agent.shared_user_ids or [])}
    return groups <= {str(g) for g in (row[2] or [])} and people <= {str(u) for u in (row[3] or [])}


#: Handovers named one by one in the summary (the evidence keeps every id).
MAX_NAMED_HANDOVERS = 5


async def _handover_lines(db: AsyncSession, violations: Sequence[Any]) -> str:
    """Each handover as 'source (home fleet or no fleet, outside this one) -> target' (#2132).

    The ask read from ``source->target`` ids alone suggested the sources were
    members; naming them with their home fleet shows they are outside it.
    """
    from app.models.agent import Agent
    from app.services.fleets import home_fleets_of

    shown = list(violations)[:MAX_NAMED_HANDOVERS]
    ids = {v.source_agent_id for v in shown} | {v.target_agent_id for v in shown}
    names = dict((await db.execute(select(Agent.id, Agent.name).where(Agent.id.in_(list(ids))))).all())
    homes = await home_fleets_of(db, [v.source_agent_id for v in shown])

    def where(agent_id: uuid.UUID) -> str:
        home = homes.get(agent_id)
        return f"fleet {home.fleet_name}" if home else "no fleet"

    lines = [
        f"{names.get(v.source_agent_id, v.source_agent_id)} ({where(v.source_agent_id)}) -> "
        f"{names.get(v.target_agent_id, v.target_agent_id)}"
        for v in shown
    ]
    more = len(violations) - len(shown)
    return "; ".join(lines) + (f"; +{more} more" if more > 0 else "")


async def read_daily_tokens(
    db: AsyncSession, agent_ids: Sequence[uuid.UUID], *, now: datetime, run_scope: Any = None
) -> dict[uuid.UUID, DailyTokens]:
    """Per agent, what :func:`is_cost_spike` compares; an agent with no run in the 8 days is absent."""
    from sqlalchemy import distinct, extract

    from app.models.assignment import AssignmentRun

    day = now - timedelta(days=1)
    week = now - timedelta(days=8)
    tokens = func.coalesce(AssignmentRun.total_input_tokens, 0) + func.coalesce(AssignmentRun.total_output_tokens, 0)
    # The 24-hour slice before *day* the run falls in, 0 to 6: calendar days would split one night's work in two.
    slice_before = func.floor(extract("epoch", day - AssignmentRun.created_at) / 86_400)
    query = select(
        AssignmentRun.agent_id,
        func.sum(tokens).filter(AssignmentRun.created_at >= day),
        func.sum(tokens).filter(AssignmentRun.created_at < day),
        func.count(distinct(slice_before)).filter(AssignmentRun.created_at < day, tokens > 0),
    ).where(AssignmentRun.agent_id.in_(list(agent_ids)), AssignmentRun.created_at >= week)
    if run_scope is not None:
        query = query.where(run_scope)
    rows = (await db.execute(query.group_by(AssignmentRun.agent_id))).all()
    return {
        aid: DailyTokens(today=int(today or 0), week=int(before or 0), active_days=int(active or 0))
        for aid, today, before, active in rows
    }


async def _cost_findings(
    db: AsyncSession, agent_ids: Sequence[uuid.UUID], *, run_scope: Any, now: datetime
) -> list[FleetFinding]:
    if not agent_ids:
        return []
    usage = await read_daily_tokens(db, agent_ids, now=now, run_scope=run_scope)
    spikes = [aid for aid, tokens in usage.items() if is_cost_spike(tokens)]
    if not spikes:
        return []
    return [
        _finding(
            "cost_spike",
            f"{len(spikes)} member(s) used over {SPIKE_FACTOR:g}x their daily tokens in the last day",
            spikes,
        )
    ]


# ── The safe fixes ───────────────────────────────────────────────────────────


async def apply_safe_fixes(report: FleetHealthReport) -> dict[str, int]:
    """Apply the ``auto`` fixes of *report*; ``{kind: rows changed}``.

    The release of orphaned claims, through the platform's own sweep scoped
    to the items' ended runs: it never touches a claim a live run holds. And
    the answers nothing applied (#5996), through
    ``work_item_answer_consumers.apply_unapplied_answers``: a run of the owner
    agent per answer, never one while a run for the item is in flight. A stopped
    answer (#6475) is no fix: only the note saying so is written on its item.
    """
    from app.core import database
    from app.models.work_item import WorkItem
    from app.services.work_item import release_ended_run_claims

    applied: dict[str, int] = {}
    for finding in report.findings:
        if finding.kind == "answered_decision_unapplied" and finding.evidence:
            from app.services.work_item_answer_consumers import apply_unapplied_answers

            # The answer is applied by a run of its owner, or replayed to a consumer now there (#5996).
            done = await apply_unapplied_answers(item_ids=[uuid.UUID(i) for i in finding.evidence])
            applied["answered_decision_unapplied"] = len(done["replayed"]) + len(done["started"])
            continue
        if finding.kind == "answered_decision_stopped" and finding.evidence:
            from app.services.work_item_answer_consumers import apply_unapplied_answers

            # A last run that was killed left no note: written here, nothing starts.
            await apply_unapplied_answers(item_ids=[uuid.UUID(i) for i in finding.evidence])
            continue
        if finding.kind != "orphaned_claim" or not finding.evidence:
            continue
        item_ids = [uuid.UUID(i) for i in finding.evidence]
        async with database.async_session() as db:
            run_ids = (
                (await db.execute(select(WorkItem.claimed_by_run_id).where(WorkItem.id.in_(item_ids)))).scalars().all()
            )
        runs = [r for r in run_ids if r is not None]
        applied["orphaned_claim"] = await release_ended_run_claims(run_ids=runs) if runs else 0
    return applied


def format_report(report: FleetHealthReport, *, applied: dict[str, int] | None = None) -> str:
    """The report as the agent reads it: one line per finding, evidence ids, fix and advice."""
    head = f"Fleet **{report.fleet_name}** ({report.fleet_id}): status {report.status}, "
    lines = [head + ("healthy: no finding." if report.healthy else f"{len(report.findings)} finding(s).")]
    for f in report.findings:
        more = f" (+{f.count - len(f.evidence)} more)" if f.count > len(f.evidence) else ""
        lines.append(f"  • `{f.id}` [{f.kind}] {f.summary}; fix: {f.fix}; {f.advice}")
        lines.append(f"    evidence: {', '.join(f.evidence)}{more}")
    if applied:
        lines.append("Applied: " + ", ".join(f"{k} {v}" for k, v in applied.items()))
    if report.waiting_on_people:
        waits = report.waiting_on_people
        lines.append(f"Waiting on a person's decision ({len(waits)} chain(s), no finding):")
        for w in waits[:MAX_EVIDENCE]:
            age = f"{w['age_hours']} h" if w.get("age_hours") is not None else "age unknown"
            lines.append(
                f"  • decision {', '.join(w['decisions'])} for {', '.join(w['recipients'])}, {age}; "
                f"{len(w['items'])} item(s) wait"
            )
        if len(waits) > MAX_EVIDENCE:
            lines.append(f"  (+{len(waits) - MAX_EVIDENCE} more)")
    if report.dismissed:
        lines.append(f"Dismissed ({len(report.dismissed)}, restore with dismiss_fleet_health_findings):")
        for d in report.dismissed:
            who = d.get("by_name") or d.get("by") or "?"
            lapse = f", until {d['until']}" if d.get("until") else ""
            scope = "every finding of the kind" if d.get("scope") == "kind" else d.get("kind")
            lines.append(
                f"  • `{d['id']}` {scope}: {d.get('reason')} (by {who} at {d.get('at')}{lapse}; hides {d.get('hides', 0)})"
            )
    return "\n".join(lines)
