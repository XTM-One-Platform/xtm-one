# SPDX-License-Identifier: Apache-2.0

"""How the findings a source delivers one by one end (#6858).

A source read whole closes what it no longer lists. One whose findings arrive by delivery alone never says what is
missing, so its provider declares here, when its package is imported, how its findings end: the module that reads
their state at the source, a pass of its own that reads its closed ones, or nothing. ``exposure_finding_states`` (the
hourly pass) and the Sources page read these declarations and name no source.

Light on purpose (no service import): the module is named, and only imported when the pass reads. It holds one
coroutine, ``read_states(integration_id, held, *, after, limit) -> StateRead``, which reads with the credential of
*integration_id* and no other. :func:`compare` is its body once the open findings are listed.

The rule every reader keeps: a finding ends on the source's own word about that finding. Being absent from a list
proves nothing (the list may be cut, filtered or shifted), and a state that cannot be read is no state.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

OPEN = "open"
FIXED = "fixed"
IGNORED = "ignored"
DELETED = "deleted"
#: Failed reads in a row after which a reader stops: the source is down or refuses the credential.
MAX_FAILURES = 3


@dataclass(frozen=True)
class FindingStates:
    """How the findings of one provider end."""

    #: The module reading their state at the source.
    module: str = ""
    #: A pass of the provider's own reads the findings it closed.
    closed_read: bool = False

    @property
    def how(self) -> str:
        """``check`` (the hourly pass), ``read`` (a read of its own) or ``none`` (nothing closes them)."""
        return "check" if self.module else "read" if self.closed_read else "none"


@dataclass(frozen=True)
class HeldFinding:
    """One finding as the platform holds it, so a reader can tell whether an answer is about the same one."""

    id: str
    open: bool
    finding_key: str = ""
    title: str = ""


@dataclass
class StateRead:
    """What one read answers: the state of each finding it could read. A finding left out is unknown."""

    states: dict[str, str] = field(default_factory=dict)
    #: The last finding read by its id, where the next read goes on; empty once all were read.
    after: str = ""
    error: str = ""


#: Reads one finding by its id: ``(state, error)``, both empty when the source's answer says nothing of it.
ReadOne = Callable[[HeldFinding], Awaitable[tuple[str, str]]]


async def compare(
    held: Sequence[HeldFinding],
    listed: Mapping[str, Any],
    *,
    is_same: Callable[[HeldFinding, Any], bool],
    read_one: ReadOne,
    after: str = "",
    limit: int,
) -> StateRead:
    """The states of *held* against the open findings the source lists (id to its row).

    A listed one is open; one held as ended is only when *is_same* recognizes the row. An open one the list does not
    name is read by its id, at most *limit* per call, from *after* on.
    """
    out = StateRead()
    for finding in held:
        if finding.id in listed and (finding.open or is_same(finding, listed[finding.id])):
            out.states[finding.id] = OPEN
    missing = sorted((f for f in held if f.open and f.id not in listed), key=lambda f: f.id)
    ordered = [*(f for f in missing if f.id > after), *(f for f in missing if f.id <= after)]
    failures = 0
    for finding in ordered[:limit]:
        state, error = await read_one(finding)
        out.after = finding.id
        failures = failures + 1 if error else 0
        if state:
            out.states[finding.id] = state
        if failures >= MAX_FAILURES:
            out.error = error
            return out
    if len(ordered) <= limit:
        out.after = ""
    return out


_PROVIDERS: dict[str, FindingStates] = {}


def register_finding_states(provider: str, declared: FindingStates) -> None:
    """Declare how *provider*'s findings end. Idempotent (last wins)."""
    _PROVIDERS[provider] = declared


def finding_states() -> dict[str, FindingStates]:
    """Every declaration by provider, sorted."""
    return dict(sorted(_PROVIDERS.items()))
