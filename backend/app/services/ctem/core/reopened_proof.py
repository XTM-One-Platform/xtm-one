# SPDX-License-Identifier: Apache-2.0

"""The passes a reopening overrules (#7343, pure).

A case reopened after a pass is open because that pass no longer holds. The pass stays in the history and is marked
with :data:`BEFORE_REOPENING`: it no longer closes the case, nor proves a device the reopening is about. The writer of
the reopening marks it (``case_history.transition``), so every reader of the validations answers the same thing.

The mark is ``{at}``, with ``devices`` when the reopening is about these only: the other devices keep their proof.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

from app.services.ctem.core.check_results import BEFORE_REOPENING, PASSING_RESULTS


def name_key(value: Any) -> str:
    """*value* as the device names of a check are compared."""
    return " ".join(str(value or "").split()).casefold()


def mark(at: datetime, devices: Iterable[str] | None = None) -> dict[str, Any]:
    """The mark of a reopening at *at* about *devices*; no device: about the whole case."""
    names = sorted({key for d in devices or () if (key := name_key(d))})
    return {"at": at.isoformat(), **({"devices": names} if names else {})}


def _merged(old: Mapping[str, Any] | None, new: Mapping[str, Any]) -> dict[str, Any]:
    """Both reopenings of one pass: the newest date, and every device either is about."""
    if not old:
        return dict(new)
    out = {"at": new["at"]}
    if old.get("devices") and new.get("devices"):
        out["devices"] = sorted({*old["devices"], *new["devices"]})
    return out


def overrule(validations: Any, new: Mapping[str, Any]) -> list[Any]:
    """*validations* with every pass that proves something marked with *new*."""
    return [
        {**v, BEFORE_REOPENING: _merged(v.get(BEFORE_REOPENING), new)}
        if isinstance(v, Mapping) and v.get("result") in PASSING_RESULTS and v.get("conclusive") is not False
        else v
        for v in validations or ()
    ]


def overruled_for(entry: Mapping[str, Any], names: Iterable[str]) -> bool:
    """Whether a reopening overruled *entry* for the device that answers to *names*."""
    marked = entry.get(BEFORE_REOPENING)
    if not marked:
        return False
    devices = marked.get("devices")
    return not devices or not {name_key(n) for n in names}.isdisjoint(devices)


__all__ = ["mark", "name_key", "overrule", "overruled_for"]
