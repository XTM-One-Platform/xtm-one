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

"""The seeded listener that resumes a fleet's work when a person answers its decision item (#1388).

A seeded fleet parks a decision for a person as a ``needs_human`` work item its
orchestrator owns, keyed by a prefix the fleet declares. The answer sets the
item from blocked back to open; this assignment hears exactly that transition on
exactly those prefixes, so the decision is applied without waiting for the next
scheduled run (which does not read it).
"""

from __future__ import annotations

from typing import Any

GATE_ANSWERED = "Gate answered"
#: The seed key naming the assignment of the same agent whose switch and run-as a
#: new row takes when the seed creates it (``seed.seed_builtin_assignments``): a
#: fleet already switched on gets the listener on upgrade.
INHERIT_SWITCH_FROM_KEY = "inherit_switch_from"
#: Answers of different decisions run side by side, up to this many at once: the
#: seeded event default (``assignment_dispatch.SEEDED_EVENT_CONCURRENCY``, one run)
#: made the answer of one case wait for the run applying another case's answer.
GATE_ANSWERED_CONCURRENCY = 5
#: The payload path the runs are ordered by: two answers on one decision key run
#: one at a time, in arrival order; answers on other keys run beside them.
GATE_ANSWERED_ORDERING_KEY = "correlation_key"

#: The key of the reminder the CTEM loop hands to a fleet member that owns a waiting gate's
#: decision item (#5605, #5969): ``ctem:f1:reminder:CASE_ID:DECISION_ITEM_ID``. The loop reads
#: its peers' items through the fleet read tier and never writes on them, so every member
#: that owns gate decision items carries :func:`gate_reminder_assignment`, whose inbox takes it.
GATE_REMINDER_PREFIX = "ctem:f1:reminder:"
GATE_REMINDER = "Gate reminder"

#: The listener that works an own item a dependency release set back to open (#6433).
RELEASED_ITEM = "Work item released"

_CLAIM_FIRST = (
    "Claim it first with claim_work_item; when the claim is refused another run already "
    "applies this answer: stop there. Read it with get_work_item: payload.answer holds the "
    "option and label chosen (or a free text). "
)


def gate_answered_assignment(
    common: dict[str, Any],
    *,
    prefixes: tuple[str, ...],
    inherit_switch_from: str,
    description: str,
    apply: str,
    answered_only: bool = False,
) -> dict[str, Any]:
    """The "Gate answered" assignment of an orchestrator whose decision items carry *prefixes*.

    *apply* says what the run does with the answer, after the claim and the read.
    *answered_only* hears only the status change a person's answer made (the
    event's ``answered`` flag), so *prefixes* may be a fleet's whole namespace:
    a decision keyed outside its catalog resumes the work too, and a dependency
    release of another item under the same namespace wakes nothing.
    """
    match: dict[str, Any] = {
        "previous_status": "blocked",
        "status": "open",
        "correlation_key": {"starts_with": list(prefixes)},
    }
    if answered_only:
        match["answered"] = True
    return {
        **common,
        "name": GATE_ANSWERED,
        "description": description,
        "trigger_type": "platform_event",
        "trigger_config": {
            "event": "work_item.status_changed",
            "filter": match,
            "scope": "own",
            # Named here, so the seed keeps it over the one-run event default and
            # rewrites it on the row of an existing install at the next boot.
            "max_concurrent_runs": GATE_ANSWERED_CONCURRENCY,
            "ordering_key": GATE_ANSWERED_ORDERING_KEY,
        },
        INHERIT_SWITCH_FROM_KEY: inherit_switch_from,
        "prompt": (
            "A person answered a decision this fleet waits on: the work item in the trigger below "
            "went from blocked to open. " + _CLAIM_FIRST + apply + " Complete the decision item with "
            "the outcome. A rejection or a deferral runs nothing the decision covered."
        ),
    }


def released_item_assignment(
    common: dict[str, Any],
    *,
    prefixes: tuple[str, ...],
    inbox_prefixes: tuple[str, ...],
    inherit_switch_from: str,
    ordering_key: str,
    max_concurrent_runs: int,
    description: str,
    work: str,
) -> dict[str, Any]:
    """The "Work item released" listener: an own item under *prefixes* freed by what it waited on (#6433).

    The dependency sweep sets an item blocked on other items back to open once
    they end, done or cancelled, with no ``answered`` mark: the "Gate answered"
    listener (``answered_only``) never hears it, and an agent with no work-item
    inbox for that key never picks it up, so the step it carries never ran.
    This listener hears exactly that release: the same transition, not
    answered (a person's answer stays the Gate answered run's alone, never
    two runs), minus *inbox_prefixes*, which an inbox of the same agent
    already dispatches. Its own writes wake nothing (``ignore_self_triggered_events``):
    a run that reopens its own item is working it.
    """
    match: dict[str, Any] = {
        "previous_status": "blocked",
        "status": "open",
        "correlation_key": {"starts_with": list(prefixes)},
        "answered": {"ne": True},
    }
    event_filter: dict[str, Any] = (
        {"all": [match, {"not": {"correlation_key": {"starts_with": list(inbox_prefixes)}}}]}
        if inbox_prefixes
        else match
    )
    return {
        **common,
        "name": RELEASED_ITEM,
        "description": description,
        "trigger_type": "platform_event",
        "trigger_config": {
            "event": "work_item.status_changed",
            "filter": event_filter,
            "scope": "own",
            "max_concurrent_runs": max_concurrent_runs,
            "ordering_key": ordering_key,
        },
        "ignore_self_triggered_events": True,
        INHERIT_SWITCH_FROM_KEY: inherit_switch_from,
        "prompt": (
            "A work item you own went from blocked back to open because what it waited on ended (a hold "
            "or another member's decision done, a gate or a blocker cancelled): the trigger below names it "
            "(work_item_id, correlation_key, ctem_case_id, and the note saying what released it). No other "
            "run picks it up: this run owns it, never leave it to whichever run goes first. Claim it first "
            "with claim_work_item; when the claim is refused another run already works it: stop there. Read "
            "it with get_work_item. " + work
        ),
    }


def gate_reminder_assignment(common: dict[str, Any], *, inherit_switch_from: str) -> dict[str, Any]:
    """The work-item inbox that relays the CTEM loop's reminder on a decision this member owns (#5969).

    The loop files the reminder for the decision item's owner keyed
    :data:`GATE_REMINDER_PREFIX`; without an inbox taking that prefix the item
    was never picked up and the person never reminded.
    """
    return {
        **common,
        "name": GATE_REMINDER,
        "description": (
            "The CTEM loop asks to remind a person of a decision this agent owns: the reminder is "
            "written on the decision item, where its person answers it."
        ),
        "trigger_type": "work_item",
        "trigger_config": {"correlation_prefix": GATE_REMINDER_PREFIX},
        INHERIT_SWITCH_FROM_KEY: inherit_switch_from,
        "max_iterations": 15,
        "timeout_seconds": 300,
        "prompt": (
            "The CTEM loop asks you to remind a person of a decision you own: the work item below is keyed "
            f"`{GATE_REMINDER_PREFIX}CASE_ID:DECISION_ITEM_ID` and names the decision item and its SLA. "
            "Read the decision item with get_work_item. When it still waits on a person (open or blocked, "
            "needs_human), add one note on it naming the decision, the case and the SLA, so the person sees "
            "the reminder on the decision card. When it is already answered, done or cancelled, write "
            "nothing on it. Never answer the decision yourself and never change its priority, its ask or "
            "its key. Complete the reminder item with what you did: the note added on the decision item, "
            "or nothing to remind and why."
        ),
    }
