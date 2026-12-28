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

"""What the recorded webhook calls reached: named by the writer, merged, and read back.

The call notes ids (``webhook_deliveries.note_reached``). Here, on the
background writer's own session, each gets the name it has now, which stays
readable once the object is deleted, and what it belongs to is added: the agent
of an assignment or an agent account, the integration of an account or a
signal source. An id nothing has (an address nobody created) reached nothing.

Stored as ``{"objects": [...], "cut": bool}``, at most :data:`MAX_REACHED`
objects, the most telling outcome first. In the hourly counts each object also
carries ``calls``, how many of the calls counted there reached it: the count
keeps its key, so saying what was reached adds no row.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.webhook_deliveries import (
    AGENT,
    AGENT_ACCOUNT,
    ASSIGNMENT,
    CHANNEL_BOT,
    CONVERSATION,
    DUPLICATE,
    FAILED,
    FILTERED,
    FLOW,
    HANDLED,
    INTEGRATION,
    MAX_RUNS_PER_CALL,
    NO_MATCH,
    NOT_PROCESSED,
    NOT_STARTED,
    REACHED_KINDS,
    SIGNAL_SOURCE,
    STARTED,
    WEBHOOK_SOURCE,
    Reached,
)

#: The objects one record, or one hourly count, names.
MAX_REACHED = 50
MAX_NAME_CHARS = 200

#: The most telling outcome first: what an object reached twice shows, and what stays when the list is cut.
_TELLING = (STARTED, HANDLED, NOT_STARTED, FAILED, DUPLICATE, FILTERED, NO_MATCH, NOT_PROCESSED, "")


def key_of(entry: Mapping[str, Any]) -> str:
    return f"{entry['kind']}:{entry['id']}"


def keys_of(reached: Mapping[str, Any] | None) -> list[str]:
    """``kind:id`` of each object, what a filter looks for."""
    return [key_of(entry) for entry in (reached or {}).get("objects", ())]


def _models() -> dict[str, tuple[Any, str]]:
    """The table of each kind, and the attribute that names its rows."""
    from app.models.agent import Agent
    from app.models.agent_account import AgentAccount
    from app.models.assignment import Assignment
    from app.models.channel_bot import ChannelBot
    from app.models.chat import Conversation
    from app.models.ctem_signal_source import CtemSignalSource
    from app.models.ctem_webhook_source import CtemWebhookSource
    from app.models.flow import Flow
    from app.models.integration import Integration

    return {
        INTEGRATION: (Integration, "name"),
        AGENT_ACCOUNT: (AgentAccount, "name"),
        CHANNEL_BOT: (ChannelBot, "name"),
        AGENT: (Agent, "name"),
        ASSIGNMENT: (Assignment, "name"),
        FLOW: (Flow, "name"),
        # Its channel: a title is written from what was said in it.
        CONVERSATION: (Conversation, "channel"),
        SIGNAL_SOURCE: (CtemSignalSource, "provider"),
        WEBHOOK_SOURCE: (CtemWebhookSource, "name"),
    }


#: What a kind belongs to, read with it: the kind of the owner and the column naming it.
_BELONGS_TO: dict[str, tuple[tuple[str, str], ...]] = {
    ASSIGNMENT: ((AGENT, "agent_id"),),
    AGENT_ACCOUNT: ((AGENT, "agent_id"), (INTEGRATION, "integration_id")),
    SIGNAL_SOURCE: ((INTEGRATION, "integration_id"),),
}
#: The kinds that belong to another are read before those they belong to.
_READ_ORDER = (*_BELONGS_TO, *(kind for kind in REACHED_KINDS if kind not in _BELONGS_TO))


async def live(db: AsyncSession, keys: Iterable[str]) -> dict[str, dict[str, Any]]:
    """Each object of *keys* that exists: its ``name`` and ``owners`` (``kind:id``). One query per kind."""
    wanted: dict[str, set[uuid.UUID]] = {}
    for key in keys:
        kind, _, value = key.partition(":")
        wanted.setdefault(kind, set()).add(uuid.UUID(value))
    models = _models()
    found: dict[str, dict[str, Any]] = {}
    for kind in _READ_ORDER:
        if not wanted.get(kind):
            continue
        model, name = models[kind]
        belongs = _BELONGS_TO.get(kind, ())
        columns = [model.id, getattr(model, name), *(getattr(model, column) for _owner, column in belongs)]
        for object_id, label, *owner_ids in (
            await db.execute(select(*columns).where(model.id.in_(wanted[kind])))
        ).all():
            owners = []
            for (owner, _column), owner_id in zip(belongs, owner_ids, strict=True):
                if owner_id is not None:
                    owners.append(f"{owner}:{owner_id}")
                    wanted.setdefault(owner, set()).add(uuid.UUID(str(owner_id)))
            found[f"{kind}:{object_id}"] = {"name": str(label or "")[:MAX_NAME_CHARS], "owners": owners}
    return found


async def named(db: AsyncSession, groups: Sequence[tuple[Collection[Reached], bool]]) -> list[dict[str, Any]]:
    """What each call of *groups* reached, as stored: its objects named, with those they belong to."""
    objects = await live(db, {reached.key for group, _cut in groups for reached in group})
    stored = []
    for group, cut in groups:
        entries: list[dict[str, Any]] = []
        for reached in group:
            facts = objects.get(reached.key)
            if facts is None:
                continue
            for key in (reached.key, *(owner for owner in facts["owners"] if owner in objects)):
                kind, _, object_id = key.partition(":")
                entries.append(
                    {
                        "kind": kind,
                        "id": object_id,
                        "name": objects[key]["name"],
                        "outcome": reached.outcome,
                        "reason_code": reached.reason_code,
                        "runs": list(reached.runs),
                    }
                )
        stored.append(merged({"objects": entries, "cut": cut}))
    return stored


def merged(*parts: Mapping[str, Any] | None) -> dict[str, Any]:
    """One list of the objects of *parts*, each once with its most telling outcome, cut to :data:`MAX_REACHED`.

    ``calls`` is added up where a part has it; an object no call is left for goes.
    """
    objects: dict[str, dict[str, Any]] = {}
    cut = False
    for part in parts:
        if part is None:
            continue
        cut = cut or bool(part.get("cut"))
        for entry in part.get("objects", ()):
            known = objects.get(key_of(entry))
            if known is None:
                objects[key_of(entry)] = dict(entry)
                continue
            if _TELLING.index(entry["outcome"]) < _TELLING.index(known["outcome"]):
                known.update(outcome=entry["outcome"], reason_code=entry["reason_code"])
            known["name"] = entry["name"] or known["name"]
            if "runs" in entry:
                known["runs"] = list(dict.fromkeys([*known.get("runs", ()), *entry["runs"]]))[:MAX_RUNS_PER_CALL]
            if "calls" in entry:
                known["calls"] = known.get("calls", 0) + entry["calls"]
    kept = [entry for entry in objects.values() if entry.get("calls", 1) > 0]
    kept.sort(key=lambda entry: (_TELLING.index(entry["outcome"]), REACHED_KINDS.index(entry["kind"])))
    return {"objects": kept[:MAX_REACHED], "cut": cut or len(kept) > MAX_REACHED}


def counted(reached: Mapping[str, Any] | None, calls: int) -> dict[str, Any] | None:
    """*reached* as an hourly count adds it for *calls* calls: a tally in place of the runs."""
    if reached is None:
        return None
    objects = [
        {**{name: value for name, value in entry.items() if name != "runs"}, "calls": calls}
        for entry in reached.get("objects", ())
    ]
    return {"objects": objects, "cut": bool(reached.get("cut"))}
