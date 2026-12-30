# SPDX-License-Identifier: Apache-2.0

"""Which devices of a case a passed check speaks for, and the ones it leaves out (#7279, pure).

A pass closes a case only when no device it leaves out is still exposed. The devices, and what is still exposed on
each, are the rows of the case's asset table (``case_asset_table.device_rows``), so the page and the close agree.

- A pass that names devices covers these only, whatever count it states. One that names none covers the case.
- Several passes add up: a device an earlier pass named stays covered until a source lists it after that pass, or a
  later check proves it exposed. The pass being recorded covers every device it names.
- A pass kept without closing its case holds what it left out in :data:`LEFT_OPEN`. It never clears those devices.
- A pass the case was reopened after closes nothing (#7343), and neither does older evidence recorded since
  (:func:`overruled_by`).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from app.services.ctem.assets import case_check_evidence as evidence
from app.services.ctem.core.check_results import BEFORE_REOPENING, PASSING_RESULTS, RESCAN_KIND

#: The field of a pass that names the devices it left out: ``{devices, count, held}``, ``unread`` when not known.
LEFT_OPEN = evidence.LEFT_OPEN
#: The fields that say what a pass ran on, kept together when a later answer on the same reference names no device.
_NAMING = ("running_versions", evidence.CHECKED_ASSETS, "run_order", "assets", "unresolved")
#: How many device names a sentence, an answer or an entry lists; the rest is counted.
SHOWN = 20
#: How many device names left out of the stored rows one entry keeps.
_CHECKED_MAX = 500


def dropped_names(running_versions: Any, run_order: Any, entry: Mapping[str, Any]) -> list[str]:
    """The devices the writer named that the stored *entry* lost: a row with no version, or past a cap."""
    given = [v.get("asset") for v in running_versions or () if isinstance(v, Mapping)] + list(run_order or ())
    kept = {evidence.name_key(v.get("asset")) for v in entry.get("running_versions") or ()}
    kept |= {evidence.name_key(n) for n in entry.get("run_order") or ()}
    out: dict[str, str] = {}
    for name in given:
        said = " ".join(str(name or "").split())[:120]
        if (key := evidence.name_key(said)) and key not in kept:
            out.setdefault(key, said)
    return list(out.values())[:_CHECKED_MAX]


def names_of(entry: Mapping[str, Any]) -> tuple[set[str], set[str]]:
    """``(inventory ids, folded names)`` of everything *entry* says it ran on."""
    ids, names = evidence.named(entry)
    return ids, names | evidence.read_names(entry)


def names_a_device(entry: Mapping[str, Any]) -> bool:
    """Whether *entry* names a device for sure: a run order alone may hold the names of groups."""
    ids, _names = evidence.named(entry)
    return bool(ids or evidence.read_names(entry))


def proves(entry: Any, *, mitigation: bool = False) -> bool:
    """Whether *entry* is a pass that counts toward a close; one of a mitigation, for a *mitigation* alone."""
    return (
        isinstance(entry, Mapping)
        and entry.get("result") in PASSING_RESULTS
        and entry.get("conclusive") is not False
        and (mitigation or not entry.get("mitigation_only"))
    )


def is_held(entry: Mapping[str, Any]) -> bool:
    return bool((entry.get(LEFT_OPEN) or {}).get("held"))


def left_open(names: Iterable[str], *, held: bool) -> dict[str, Any]:
    """The :data:`LEFT_OPEN` field of a pass that left the devices *names* out."""
    every = sorted(set(names), key=str.casefold)
    return {"devices": every[:SHOWN], "count": len(every), "held": held}


def device_list(left: Mapping[str, Any]) -> str:
    """The devices of *left* as a sentence names them."""
    shown = list(left.get("devices") or ())
    more = int(left.get("count") or 0) - len(shown)
    return ", ".join(shown) + (f" and {more} more" if more > 0 else "")


def history_line(left: Mapping[str, Any]) -> str:
    """What the case history says of a pass that closed nothing."""
    if left.get("unread"):
        return "case kept open: the devices of the case could not be read, so nothing says this check covers them all"
    return f"case kept open, still exposed and not named by this check: {device_list(left)}"


def reopened_line(mark: Mapping[str, Any]) -> str:
    """What the history and the writer of a pass older than the reopening are told (#7343)."""
    return (
        f"this evidence is older than the reopening of {str(mark['at'])[:16].replace('T', ' ')} UTC, so it closes "
        "nothing: only a check made since does"
    )


def answer(left: Mapping[str, Any]) -> dict[str, Any]:
    """What the writer of a pass is told of the devices it left out."""
    if left.get("unread"):
        why = "The devices of the case could not be read, so the case stays open. Record the same pass again."
    elif left.get("held"):
        why = (
            "The pass is recorded and the case stays open: these devices are still exposed and the pass does not name "
            "them. Check each one and record a pass that names it in running_versions (several passes add up), set it "
            "apart, or ask a person."
        )
    else:
        why = "The pass names no device, so it closed the case. These devices are still exposed: check them."
    return {"devices": left.get("devices") or [], "count": left.get("count") or 0, "note": why}


def same_reference(validations: Any, entry: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The newest entry already recorded under the provider and reference of *entry*."""
    key = (entry["provider"], entry["ref"])
    for v in reversed(validations or []):
        if isinstance(v, Mapping) and (v.get("provider"), v.get("ref")) == key:
            return v
    return None


def keep_names(before: Mapping[str, Any] | None, entry: dict[str, Any]) -> None:
    """Give *entry* the devices of the held pass it repeats when it names none itself (in place)."""
    if before is None or not is_held(before) or before.get("result") != entry["result"] or any(names_of(entry)):
        return
    entry.update({field: before[field] for field in _NAMING if before.get(field)})


def overruled_by(validations: Any, before: Mapping[str, Any] | None, entry: Mapping[str, Any]) -> Any:
    """The mark of the reopening the pass *entry* is older than (#7343), ``None`` when it is newer or none is known.

    Its own observation date decides. With none, the same answer again on the reference *before* already gave is the
    same evidence, unless it names a device more, or is a source re-scan: the source closed its finding again.
    """
    if not proves(entry, mitigation=True):
        return None
    if observed := entry.get("observed_at"):
        marks = [m for v in validations or () if isinstance(v, Mapping) and (m := v.get(BEFORE_REOPENING))]
        last = max(marks, key=lambda m: str(m["at"]), default=None)
        return last if last and evidence.is_before(observed, last["at"]) else None
    if before is None or before.get("result") != entry["result"] or entry.get("kind") == RESCAN_KIND:
        return None
    return None if adds_names(before, entry) else before.get(BEFORE_REOPENING)


def adds_names(before: Mapping[str, Any], entry: Mapping[str, Any]) -> bool:
    """Whether *entry* names a device the entry *before* did not."""
    (ids, names), (new_ids, new_names) = names_of(before), names_of(entry)
    return bool(new_names - names or new_ids - ids)


def closing_pass(validations: Any, said: str | None) -> Mapping[str, Any] | None:
    """The pass the evidence *said* of a close names (``validation_record.record_validation``), else ``None``."""
    for v in reversed(validations or []):
        if proves(v, mitigation=True) and said == close_evidence(v):
            return v if isinstance(v, Mapping) else None
    return None


def close_evidence(entry: Mapping[str, Any]) -> str:
    """The evidence of the state event a check wrote."""
    return f"validation {entry['provider']} {entry['ref']}: {entry['result']}"


__all__ = [
    "LEFT_OPEN",
    "SHOWN",
    "adds_names",
    "answer",
    "close_evidence",
    "closing_pass",
    "device_list",
    "dropped_names",
    "history_line",
    "is_held",
    "keep_names",
    "left_open",
    "names_a_device",
    "names_of",
    "overruled_by",
    "proves",
    "reopened_line",
    "same_reference",
]
