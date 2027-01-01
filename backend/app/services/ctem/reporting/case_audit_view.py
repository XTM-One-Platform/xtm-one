# SPDX-License-Identifier: Apache-2.0

"""The audit trail of a CTEM case as one viewer reads it (#1490).

Wraps the pure ``ctem_case_audit`` with the names it needs (``case_names``, read once for the
whole page, #6303): which actor ids are people (#5355) and the names of the agents the viewer
may see (``caller_visible_filter``: own, shared with them or a group, company-wide). Any other
agent stays an unnamed ``agent`` actor: a name is never served to a viewer who could not open
that agent elsewhere.

#5355: an ``owner`` event's ``from`` and ``to`` are named (``from_name``,
``to_name``: a person's name, a team's name), and ``workers`` lists the agents
that wrote to the case, most active first, so the page never shows a raw id.
"""

from __future__ import annotations

import json
from collections import Counter
from typing import Any

from app.services.ctem.cases import case_audit as audit
from app.services.ctem.reporting.case_names import Names, Refs

#: The prefix of a team owner in an ``owner`` event value (``case_owner.owner_value``, #5271).
TEAM_PREFIX = "group:"
#: The history kind of an edit of an accepted case's reason (``close_reasons.ACCEPTED_REASON_KIND``, #6126).
ACCEPTED_REASON_KIND = "accepted_reason"


def owner_refs(history: list[dict[str, Any]]) -> tuple[set[str], set[str]]:
    """The person ids and team ids the ``owner`` events of *history* name (pure, #5355)."""
    people: set[str] = set()
    teams: set[str] = set()
    for event in history:
        if event.get("kind") != "owner":
            continue
        for value in (event.get("from"), event.get("to")):
            text = str(value or "")
            if text.startswith(TEAM_PREFIX):
                teams.add(text[len(TEAM_PREFIX) :])
            elif text:
                people.add(text)
    return people, teams


def owner_name(value: object, people: dict[str, str], teams: dict[str, str]) -> str | None:
    """The name of an ``owner`` event value (pure, #5355): a person's or a team's, ``None`` when unknown."""
    text = str(value or "")
    if text.startswith(TEAM_PREFIX):
        return teams.get(text[len(TEAM_PREFIX) :])
    return people.get(text) if text else None


def workers(history: list[dict[str, Any]], agents: dict[str, str]) -> list[dict[str, Any]]:
    """The agents that wrote to the case, most active first (pure, #5355).

    Only the agents this viewer may see (*agents*, id to name); ties go to the latest writer,
    then the name. ``{agent_id, name, events, last_at}`` each.
    """
    counts: Counter[str] = Counter()
    last: dict[str, str] = {}
    for event in history:
        actor = str(event.get("actor") or "")
        if actor not in agents:
            continue
        counts[actor] += 1
        at = str(event.get("at") or "")
        if at > last.get(actor, ""):
            last[actor] = at
    ordered = sorted(counts, key=lambda a: (-counts[a], _desc(last.get(a, "")), agents[a].casefold()))
    return [{"agent_id": a, "name": agents[a], "events": counts[a], "last_at": last.get(a) or None} for a in ordered]


def _desc(text: str) -> tuple[int, ...]:
    """A sort key that orders ISO times newest first."""
    return tuple(-ord(c) for c in text)


def relayed_by(event: dict[str, Any]) -> str | None:
    """The agent id an ``accepted_reason`` event says relayed the words (pure, #6126), else ``None``."""
    if event.get("kind") != ACCEPTED_REASON_KIND:
        return None
    try:
        value = json.loads(str(event.get("evidence") or ""))
    except ValueError:
        return None
    agent = value.get("relayed_by") if isinstance(value, dict) else None
    return str(agent) if agent else None


def refs(history: list[dict[str, Any]]) -> Refs:
    """The ids :func:`audit_trail` names (pure): an actor is a person or an agent, only the read says which."""
    actors = {str(e["actor"]) for e in history if e.get("actor") and e["actor"] != "system"}
    actors |= {a for a in (relayed_by(e) for e in history) if a}
    owner_people, owner_teams = owner_refs(history)
    return Refs(users=actors | owner_people, groups=owner_teams, agents=actors)


def audit_trail(history: list[dict[str, Any]], read: Names) -> dict[str, Any]:
    """``{history, phases, current_phase, workers}``: the served history annotated with the names *read* (pure)."""
    names, agents, teams = read.people, read.agents, read.teams
    people = {str(e["actor"]) for e in history if e.get("actor")} & set(names)
    annotated = audit.annotate(history, people=people)
    for event in annotated:
        actor = event.get("actor") or ""
        kind = event.get("actor_type")
        event["actor_name"] = (
            agents.get(actor) if kind == audit.ACTOR_AGENT else names.get(actor) if kind == audit.ACTOR_PERSON else None
        )
        # #6126 (UX round 1 on #6132, B2): the agent that relayed an edited reason, by name, never its id.
        relay = relayed_by(event)
        if relay:
            event["relayed_by_name"] = agents.get(relay)
        if event.get("kind") == "owner":
            event["from_name"] = owner_name(event.get("from"), names, teams)
            event["to_name"] = owner_name(event.get("to"), names, teams)
    summary = audit.phases(annotated)
    return {
        "history": annotated,
        "phases": summary["phases"],
        "current_phase": summary["current"],
        "workers": workers(annotated, agents),
    }
