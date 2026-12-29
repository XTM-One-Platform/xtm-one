# SPDX-License-Identifier: Apache-2.0

"""#6885: what was known of a flaw when its risk was accepted, and what was only read later (pure).

An entry of the ledger holds a signal that brings nothing it was accepted without knowing. That asks for the figures
known at the acceptance, and a signal seen again since says what is known now:

- :func:`said_at`: what one signal said at the acceptance, where that can be read: the record its case kept of it
  (``covered_devices``), the signal itself when it was not seen again since, else what the scope gate read when it
  decided it before the acceptance;
- :func:`baseline`: the figures of an entry. One that cannot be dated is recorded all the same, so the signals stay held
  and a later rise is still told, and is named in a doubt (:data:`LATER_FACTS`) for a person to confirm.

A figure nobody read is absent or ``None``, never ``False`` or zero.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.services.ctem.risks.decision_subject import Member

FLAGS, SCORES = ("kev", "pir"), ("cvss", "epss")
FIGURES = (*FLAGS, *SCORES)
#: The highest of each score per source; its presence says who gave the figures was asked.
SOURCES = "by_source"
#: The doubt of an entry whose figures may have appeared after the acceptance: ``facts`` them, ``signals`` who says so.
LATER_FACTS = "later_facts"
#: The signals one doubt names at most.
NAMED_MAX = 50
_LABELS = {"kev": "known exploited", "pir": "PIR match", "cvss": "CVSS", "epss": "EPSS"}


@dataclass(frozen=True)
class Said:
    """What one signal says: *now*, and *then*, at the acceptance, the figures that can be dated."""

    now: Mapping[str, Any]
    then: Mapping[str, Any] = field(default_factory=dict)
    label: str = ""


def said_at(signal: Any, record: Member | None, since: datetime) -> Said:
    """What *signal*, held by its case at *since*, said then; *record* is what the case kept of it."""
    from app.services.ctem.core import clock
    from app.services.ctem.risks.decision_subject import member_of
    from app.services.ctem.risks.new_facts import signal_facts

    now, label = member_of(signal).facts, str(signal.subject_label or signal.subject_ref)
    if record is not None:
        then = dict(record.facts)
        for name in SCORES:
            # A record written before #6885 names no source for a score read on the signal.
            if not then.get(f"{name}_source") and then.get(name) == now[name]:
                then[f"{name}_source"] = now[f"{name}_source"]
        return Said(now, then, label)
    if signal.seen_count <= 1 or (clock.as_utc(signal.last_seen_at) or since) <= since:
        return Said(now, now, label)
    decision = signal.decision if isinstance(signal.decision, dict) else {}
    decided = _time(decision.get("decided_at"))
    if decided is None or decided > since:
        return Said(now, {}, label)
    read = signal_facts({}, decision, "", signal.source_provider)
    gate = decision.get("reconcile")
    then = {"kev": read["kev"]} if isinstance(gate, dict) and isinstance(gate.get("exploited_in_wild"), bool) else {}
    for name in SCORES:
        if read[name] is not None:
            then |= {name: read[name], f"{name}_source": read[f"{name}_source"]}
    return Said(now, then, label)


def _time(value: Any) -> datetime | None:
    from app.services.ctem.core import clock

    try:
        return clock.as_utc(datetime.fromisoformat(str(value)))
    except ValueError:
        return None


def baseline(said: Sequence[Said], names: Collection[str] = FIGURES) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """The figures of an entry whose signals *said* this, and the doubt about those of *names* that cannot be dated.

    What was said at the acceptance wins over what is said now. No signal: no flag, so nothing says it was a "no".
    """
    from app.services.ctem.risks.new_facts import add_up, new_score

    dated, facts = add_up(s.then for s in said), add_up({**s.now, **s.then} for s in said)
    late: dict[str, Any] = {flag: True for flag in FLAGS if flag in names and facts[flag] and not dated[flag]}
    for name in SCORES:
        found = [v for source, v in facts[SOURCES][name].items() if new_score(dated, name, v, source)]
        if found and name in names:
            late[name] = max(found)
    if not said:
        facts = {name: value for name, value in facts.items() if name not in FLAGS}
    if not late:
        return facts, None
    by = [s.label for s in said if any(name not in s.then and s.now.get(name) == late[name] for name in late)]
    return facts, {"code": LATER_FACTS, "facts": late, "signals": list(dict.fromkeys(by))[:NAMED_MAX]}


def missing(facts: Mapping[str, Any] | None) -> tuple[str, ...]:
    """The figures *facts* does not hold (pure)."""
    return tuple(name for name in FIGURES if (facts or {}).get(name) is None)


def completed(facts: Mapping[str, Any] | None, read: Mapping[str, Any], names: Iterable[str]) -> dict[str, Any]:
    """*facts* with the figures *names* as *read* gives them; every other one is kept, with its sources (pure)."""
    out = dict(facts or {})
    sources = dict(out.get(SOURCES) or {})
    for name in names:
        if read.get(name) is not None:
            out[name] = read[name]
            if name in SCORES:
                sources[name] = read[SOURCES][name]
    return {**out, SOURCES: sources}


def with_doubt(to_confirm: Sequence[Mapping[str, Any]], doubt: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """*to_confirm* with *doubt*, one doubt of this kind at most: what an earlier one named is kept (pure)."""
    kept = [dict(one) for one in to_confirm]
    if doubt is None:
        return kept
    earlier = next((one for one in kept if one.get("code") == LATER_FACTS), {})
    signals = list(dict.fromkeys([*(earlier.get("signals") or []), *doubt["signals"]]))[:NAMED_MAX]
    joined = {**doubt, "facts": {**(earlier.get("facts") or {}), **doubt["facts"]}, "signals": signals}
    return [*(one for one in kept if one.get("code") != LATER_FACTS), joined]


def doubt_text(doubt: Mapping[str, Any]) -> str:
    """The sentence the history of the entry gives *doubt* (pure)."""
    said = [_LABELS[n] if n in FLAGS else f"{_LABELS[n]} {v:g}" for n, v in doubt["facts"].items()]
    return f"Not known to be there when the risk was accepted, to be confirmed: {', '.join(said)}."


__all__ = [
    "FIGURES",
    "FLAGS",
    "LATER_FACTS",
    "SOURCES",
    "Said",
    "baseline",
    "completed",
    "doubt_text",
    "missing",
    "said_at",
    "with_doubt",
]
