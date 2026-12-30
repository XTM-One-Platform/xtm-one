"""Why a merge queue removed a head, read from the queue commits it tested.

GitHub gives a removal the reason ``failed_checks`` both when a check failed and
when a required check was only cancelled. The two need opposite answers: a head
whose check failed would fail again, a head whose check was cancelled has nothing
to fix and may go back in the queue as it is.

:func:`unchanged_ejection` reads the removals of the current head from the pull
request's timeline; :func:`cancelled_removals` reads the check runs of the queue
commits GitHub names on them (``RemovedFromMergeQueueEvent.beforeCommit``).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from . import _common

#: Removals in a row for a cancelled check after which the same head is no longer queued again.
MAX_CANCELLED_REMOVALS = 3

#: Check run conclusions that say the head may be at fault.
_FAILED_CONCLUSIONS = frozenset({"FAILURE", "TIMED_OUT", "STARTUP_FAILURE", "ACTION_REQUIRED"})
#: Commit status states (external CI) that say the same.
_FAILED_STATES = frozenset({"FAILURE", "ERROR"})
_CHECK_NAME_CHARS = 100

_CHECKS_QUERY = (
    "query($ids: [ID!]!) { nodes(ids: $ids) { ... on Commit {"
    " status { contexts { state } }"
    " checkSuites(first: 100) { pageInfo { hasNextPage } nodes {"
    " checkRuns(first: 50, filterBy: {conclusions:"
    " [CANCELLED, FAILURE, TIMED_OUT, STARTUP_FAILURE, ACTION_REQUIRED]}) {"
    " pageInfo { hasNextPage } nodes { name conclusion } } } } } } }"
)


@dataclass(frozen=True)
class Ejection:
    """The queue's latest removals of the current head for its checks, no head change since."""

    #: When the latest one happened.
    at: str
    #: Node ids of the queue commits removed, newest first ('' when GitHub names none).
    commits: tuple[str, ...]


@dataclass(frozen=True)
class CancelledRemovals:
    """Removals that only a cancelled check explains."""

    #: The checks cancelled on the latest removal.
    checks: tuple[str, ...]
    #: How many removals in a row, the latest included (at most :data:`MAX_CANCELLED_REMOVALS`).
    in_a_row: int

    @property
    def names(self) -> str:
        return ", ".join(f"'{name}'" for name in self.checks)


def unchanged_ejection(pr: dict[str, Any]) -> Ejection | None:
    """The removals for failed checks that are the PR's latest head events, else None.

    The timeline holds commits, force-pushes and queue removals; when its last
    node is a removal for failed checks, the head the queue removed is still the
    head (#2010).
    """
    timeline = pr.get("timelineItems")
    nodes = timeline.get("nodes") if isinstance(timeline, dict) else None
    at = ""
    commits: list[str] = []
    for node in reversed(nodes if isinstance(nodes, list) else []):
        if (
            not isinstance(node, dict)
            or node.get("__typename") != "RemovedFromMergeQueueEvent"
            or str(node.get("reason") or "").lower() != "failed_checks"
        ):
            break
        at = at or str(node.get("createdAt") or "unknown time")
        commit = node.get("beforeCommit")
        commits.append(str(commit.get("id") or "") if isinstance(commit, dict) else "")
    return Ejection(at=at, commits=tuple(commits)) if commits else None


def _only_cancelled(commit: Any) -> tuple[str, ...]:
    """The checks cancelled on a queue commit when none failed; () otherwise.

    A list GitHub cut short may hide a failure, so it reads as unreadable: ().
    """
    suites = commit.get("checkSuites") if isinstance(commit, dict) else None
    if not isinstance(suites, dict) or (suites.get("pageInfo") or {}).get("hasNextPage"):
        return ()
    for context in (commit.get("status") or {}).get("contexts") or []:
        if str(context.get("state") or "").upper() in _FAILED_STATES:
            return ()
    cancelled: dict[str, None] = {}
    for suite in suites.get("nodes") or []:
        runs = (suite or {}).get("checkRuns") or {}
        if (runs.get("pageInfo") or {}).get("hasNextPage"):
            return ()
        for run in runs.get("nodes") or []:
            conclusion = str(run.get("conclusion") or "").upper()
            if conclusion in _FAILED_CONCLUSIONS:
                return ()
            if conclusion == "CANCELLED":
                cancelled[_common.one_line(run.get("name"), _CHECK_NAME_CHARS) or "unnamed check"] = None
    return tuple(cancelled)


async def cancelled_removals(
    client: Any, headers: dict[str, str], ejection: Ejection, action: str
) -> CancelledRemovals | None:
    """What was cancelled when that alone explains the latest removal, else None.

    None when a check failed or timed out, when nothing was cancelled, or when
    the checks cannot be read: the caller then keeps the head out of the queue.
    """
    asked = ejection.commits[:MAX_CANCELLED_REMOVALS]
    if not asked[0]:
        return None
    ids = [commit for commit in asked if commit]
    data, err = await _common.gh_graphql(client, headers, _CHECKS_QUERY, {"ids": ids}, action=action)
    nodes = data.get("nodes") if not err and isinstance(data, dict) else None
    if not isinstance(nodes, list) or len(nodes) != len(ids):
        return None
    read = dict(zip(ids, nodes, strict=True))
    latest = _only_cancelled(read[asked[0]])
    if not latest:
        return None
    in_a_row = 1
    for commit in asked[1:]:
        if not _only_cancelled(read.get(commit)):
            break
        in_a_row += 1
    return CancelledRemovals(checks=latest, in_a_row=in_a_row)
