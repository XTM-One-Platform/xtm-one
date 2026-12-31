# SPDX-License-Identifier: Apache-2.0

"""What joined a case since an agent read it (#7456).

``get_ctem_case`` answers ``signals_read``, a value that stands for the exact set of open signals it showed. The agent
gives it back with its write: the answer names what joined since, and the agent's own close over a signal it never saw
is refused with the names and the value to pass next.

A set, never a count or a time: one signal leaves while another joins, a merge moves joins that keep their old time,
and a pass that resumes stamps its joins with the time it started.

The value is a digest, so an unchanged case is recognised with no store. The ids behind it are kept in Redis to name
only what is new; when they are gone, every open signal the agent may not have seen is named instead.

A signal that repeats what the signals read already say (:mod:`join_facts`) is named to nobody and refuses nothing.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select

from app.models.ctem_case import CLOSED_STATES
from app.services.ctem.cases import view_generation
from app.services.ctem.scoping import join_facts
from app.services.ctem.signals.case_link import SIGNAL_SOURCE

logger = logging.getLogger(__name__)

#: How long the ids behind a value are kept: longer than any run that holds one.
KEEP_SECONDS = 7 * 24 * 3600
#: The joined signals one answer names, and the devices of one of them; the rest is counted.
NAMED_MAX = 50
DEVICES_MAX = 10
#: Ids per ``IN`` list.
_CHUNK = 900


def open_signals(rows: Iterable[Any]) -> set[str]:
    """The ids of the open signal members among the case members *rows* (pure)."""
    return {str(r.external_id) for r in rows if r.source == SIGNAL_SOURCE and r.open}


def value_of(case_id: Any, ids: Collection[str]) -> str:
    """The value that stands for the signals *ids* of a case (pure): their count, then a digest of the set."""
    text = "\n".join([str(case_id), *sorted(ids)])
    return f"{len(ids)}-{hashlib.sha256(text.encode()).hexdigest()[:12]}"


def _key(case_id: Any, value: str) -> str:
    return f"ctem:case:signals-read:{case_id}:{value}"


async def _keep(case_id: Any, ids: Collection[str]) -> tuple[str, bool]:
    """The value of *ids*, and whether the ids are kept behind it."""
    value = value_of(case_id, ids)
    client = await view_generation.redis()
    if client is None:
        return value, False
    try:
        await client.set(_key(case_id, value), json.dumps(sorted(ids)), ex=KEEP_SECONDS)
        return value, True
    except Exception:
        logger.info("CTEM case %s: the signals read are not kept", case_id, exc_info=True)
        return value, False


async def _kept(case_id: Any, value: str) -> set[str] | None:
    """The ids behind *value*; ``None`` when they are not known (any more)."""
    client = await view_generation.redis()
    if client is None:
        return None
    try:
        raw = await client.get(_key(case_id, value))
        ids = json.loads(raw) if raw else None
    except Exception:
        logger.info("CTEM case %s: the signals read cannot be read back", case_id, exc_info=True)
        return None
    return {str(i) for i in ids} if isinstance(ids, list) else None


async def shown(case_id: Any, rows: Iterable[Any]) -> str:
    """The value for a read that showed the members *rows*."""
    return (await _keep(case_id, open_signals(rows)))[0]


def devices_of(issue: Mapping[str, Any]) -> list[str]:
    """The devices a rendered member names, those the inventory lacks included (pure)."""
    names = [*(issue.get("assets") or ()), *(issue.get("assets_not_in_inventory") or ())]
    return list(dict.fromkeys(str(n) for n in names if n))


@dataclass(frozen=True)
class Joined:
    """What joined a case since the read a caller names."""

    #: The value for the signals read and those named here: what the next write passes.
    value: str
    #: The joined signals that bring something new, ``{id, name, devices}``, at most :data:`NAMED_MAX`.
    signals: list[dict[str, Any]] = field(default_factory=list)
    #: How many more there are that are not named.
    more: int = 0
    #: How many of them the acting person may not see.
    restricted: int = 0
    #: Whether what the caller had read is not known: the open signals are then all named.
    unknown: bool = False

    @property
    def count(self) -> int:
        return len(self.signals) + self.more + self.restricted

    def answer(self) -> dict[str, Any]:
        """The fields a write answers to a caller that said what it read."""
        out: dict[str, Any] = {"signals_read": self.value}
        if self.count:
            out["joined_since_read"] = {
                "count": self.count,
                "signals": self.signals,
                **({"not_named": self.more} if self.more else {}),
                **({"restricted": self.restricted} if self.restricted else {}),
                "note": (
                    "What you had read is not known any more: these are the open signals of the case."
                    if self.unknown
                    else "These signals joined the case after your read: nothing you wrote speaks for them yet."
                ),
            }
        return out

    def refusal(self) -> str | None:
        """Why the caller's own close is refused, ``None`` when it read all there is to read."""
        if not self.count:
            return None
        lead = (
            f"what you had read of this case is not known any more, and it holds {self.count} open signal(s)"
            if self.unknown
            else f"{self.count} signal(s) joined this case after your read, and closing it closes them too"
        )
        named = "; ".join(_words(s) for s in self.signals)
        rest = [
            f"{self.more} more not named here" if self.more else "",
            f"{self.restricted} the acting person may not see" if self.restricted else "",
        ]
        listed = "; ".join(part for part in (named, *rest) if part)
        return (
            f"{lead}: {listed}. Judge each of them first. When the close holds for them too, make the same call with "
            f"signals_read {self.value}; else leave the case open"
        )


def _words(signal: Mapping[str, Any]) -> str:
    devices = list(signal.get("devices") or ())
    more = int(signal.get("more_devices") or 0)
    on = f" on {', '.join(devices)}{f' and {more} more' if more else ''}" if devices else ""
    return f"{signal.get('name') or 'a signal'}{on} (signal {signal['id']})"


def _named(signal_id: str, issue: Mapping[str, Any]) -> dict[str, Any]:
    devices = devices_of(issue)
    label = str(issue.get("name") or issue.get("trigger_path_label") or "")
    path = str(issue.get("trigger_path_label") or "")
    name = f"{path}: {label}" if path and path != label else label
    out: dict[str, Any] = {"id": signal_id, "name": name[:200], "devices": devices[:DEVICES_MAX]}
    if len(devices) > DEVICES_MAX:
        out["more_devices"] = len(devices) - DEVICES_MAX
    return out


async def _bring_something(db: Any, case_id: Any, read: Collection[str], joined: Sequence[str]) -> list[str]:
    """Those of *joined* that say something the signals *read* did not. Doubt keeps them all."""
    from app.models.ctem_signal import CtemSignal

    wanted: list[uuid.UUID] = []
    for signal_id in {*read, *joined}:
        try:
            wanted.append(uuid.UUID(signal_id))
        except ValueError:
            continue
    found: dict[str, Any] = {}
    try:
        async with db.begin_nested():
            for start in range(0, len(wanted), _CHUNK):
                query = select(*join_facts.fact_columns()).where(CtemSignal.id.in_(wanted[start : start + _CHUNK]))
                found.update({str(row.id): row for row in (await db.execute(query)).all()})
        known = join_facts.Known(found[i] for i in read if i in found)
        return [i for i in joined if i not in found or known.new_fact(found[i])]
    except Exception:
        logger.warning("CTEM case %s: joined signals unreadable, read as new facts", case_id, exc_info=True)
        return list(joined)


async def joined_since(
    db: Any, case_id: Any, value: str, rows: Iterable[Any], rendered: Mapping[str, Any]
) -> Joined | None:
    """What joined the case since the read *value* stands for; ``None`` when the caller gave none.

    *rows* are the members read under the case lock and *rendered* the case as the acting person is served it: a
    signal they may not see is counted, never named.
    """
    value = str(value or "").strip()
    if not value:
        return None
    current = open_signals(rows)
    if value == value_of(case_id, current):
        return Joined(value)
    read = await _kept(case_id, value)
    joined = sorted(current - (read or set()))
    new = set(joined) if read is None else set(await _bring_something(db, case_id, read, joined))
    return await _naming(case_id, current, new, rendered, unknown=read is None)


async def brought(case_id: Any, before: Collection[str], rows: Iterable[Any], rendered: Mapping[str, Any]) -> Joined:
    """What a merge brought to a case that held the open signals *before*: every one of them, named."""
    current = open_signals(rows)
    return await _naming(case_id, current, current - set(before), rendered)


async def _naming(
    case_id: Any, current: set[str], new: set[str], rendered: Mapping[str, Any], *, unknown: bool = False
) -> Joined:
    """The signals *new* of a case that holds *current*, named as *rendered* serves them, with the next value."""
    issues = {
        str(issue["external_id"]): issue
        for issue in rendered.get("issues") or ()
        if issue.get("source") == SIGNAL_SOURCE and issue.get("external_id")
    }
    visible = [i for i in issues if i in new]
    more = visible[NAMED_MAX:]
    next_value, kept = await _keep(case_id, current - set(more))
    if more and not kept:
        # Nothing remembers a part of the case: the value stands for all of it, and the count says what is not named.
        next_value = value_of(case_id, current)
    return Joined(
        value=next_value,
        signals=[_named(i, issues[i]) for i in visible[:NAMED_MAX]],
        more=len(more),
        restricted=len(new - set(visible)),
        unknown=unknown,
    )


def is_close(before: str | None, after: str | None) -> bool:
    """Whether a move from *before* to *after* closes the case (pure)."""
    return after in CLOSED_STATES and after != before


def closed_with(rows: Iterable[Any], rendered: Mapping[str, Any]) -> dict[str, Any]:
    """How wide a close is (pure): the open members it closes and the devices they name, read before the close."""
    members = sum(1 for r in rows if r.open)
    names = [n for i in rendered.get("issues") or () if i.get("open") for n in devices_of(i)]
    devices = list(dict.fromkeys(names))
    return {
        "members": members,
        "devices": len(devices),
        "names": devices[:NAMED_MAX],
        **({"restricted": rendered["restricted_count"]} if rendered.get("restricted_count") else {}),
    }


__all__ = [
    "DEVICES_MAX",
    "NAMED_MAX",
    "Joined",
    "brought",
    "closed_with",
    "devices_of",
    "is_close",
    "joined_since",
    "open_signals",
    "shown",
    "value_of",
]
