# SPDX-License-Identifier: Apache-2.0

"""What the simulation and atomic test lists share: status filter, order, count, empty answer.

An agent reads these lists to know whether a device is free before a launch, so
an answer never drops a filter silently, never shows a page as the whole list
and never reports an unmatched text as "nothing is running" (xtm-one #6494).

Both entities sort on their update date, the order of OpenAEV's own screens:
OpenAEV sets it at every launch and status change, while the creation date is
not sortable and a simulation never started has no start date.
"""

from __future__ import annotations

from typing import Any, Final

#: OpenAEV ``ExerciseStatus``.
EXERCISE_STATUSES: Final = ("SCHEDULED", "RUNNING", "PAUSED", "FINISHED", "CANCELED")

#: OpenAEV ``ExecutionStatus.INJECT_EXECUTION_IN_PROGRESS_STATUSES``: one run goes through the three.
IN_PROGRESS: Final = "IN_PROGRESS"
_IN_PROGRESS_STATUSES: Final = ("QUEUING", "EXECUTING", "PENDING")

#: The filter values of the atomic test list. DRAFT is left out: a test never
#: launched has no stored status, so OpenAEV's filter would miss it.
ATOMIC_STATUSES: Final = (IN_PROGRESS, *_IN_PROGRESS_STATUSES, "EXECUTED", "PARTIAL", "ERROR")


def read_status(status: str, allowed: tuple[str, ...]) -> tuple[str, str]:
    """``(status, refusal)``: the status in OpenAEV's case, or why it is not one."""
    value = (status or "").strip().upper()
    if value and value not in allowed:
        return "", f"status must be one of {', '.join(allowed)}."
    return value, ""


def status_filter(key: str, status: str) -> dict[str, Any] | None:
    """The filter group for *status* on *key*, None without a status."""
    if not status:
        return None
    values = _IN_PROGRESS_STATUSES if status == IN_PROGRESS else (status,)
    return {"mode": "and", "filters": [{"key": key, "operator": "eq", "values": list(values)}]}


def newest_first(key: str) -> list[dict[str, str]]:
    return [{"property": key, "direction": "DESC"}]


def list_header(label: str, shown: int, total: Any) -> str:
    """``Simulations (showing 8 of 240 visible to this account, last updated first):``."""
    if not isinstance(total, int):
        return f"{label} ({shown}, last updated first):"
    return f"{label} (showing {shown} of {max(total, shown)} visible to this account, last updated first):"


def status_word_hint(search: str, status: str, allowed: tuple[str, ...]) -> str:
    """The sentence for an empty *search* that is a status word, else empty."""
    word = (search or "").strip().upper()
    if status or word not in allowed:
        return ""
    return f' search matches names, never the status: call again with status="{word}" and no search.'


def empty_list(noun: str, status: str, search: str, allowed: tuple[str, ...], count: str = "") -> str:
    """An empty answer that names the status and the text applied.

    *count* is what a zero means under a partial read scope, empty when the
    scope is full.
    """
    applied = []
    if status:
        detail = " (QUEUING, EXECUTING or PENDING)" if status == IN_PROGRESS else ""
        applied.append(f"the status {status}{detail}")
    if search:
        applied.append(f"a name matching '{search}'")
    head = f"No {noun} has {' and '.join(applied)}" if applied else f"No {noun}s found"
    return f"{head}{': ' + count if count else ''}.{status_word_hint(search, status, allowed)}"
