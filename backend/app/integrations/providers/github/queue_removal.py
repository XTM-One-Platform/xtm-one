"""When GitHub removed a pull request from its merge queue, read for a ``dequeued`` delivery.

The delivery does not carry that time, and ``pull_request.updated_at`` does not
move when a pull request enters or leaves the queue (#7031): the pull request's
timeline is the only place it is written. The delivery alone proves the removal,
so this read only dates it: unlike the polling fallback
(``reference_state.dequeued_from_timeline``), it answers for a pull request
already back in the queue or closed since.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from app.core.egress import egress_client
from app.integrations.pull_request_events import PullRequestEvent

from . import _common
from ._common import _headers, parse_repo
from .pr_events import removed_at_time

REQUEST_TIMEOUT_SECONDS = 4.0
#: How far GitHub's clock may run ahead of the platform's.
_CLOCK_SKEW = timedelta(seconds=5)

_REMOVED = "RemovedFromMergeQueueEvent"
_QUEUE_EVENTS_QUERY = (
    "query($owner: String!, $name: String!, $number: Int!) {"
    " repository(owner: $owner, name: $name) { pullRequest(number: $number) {"
    " timelineItems(last: 50, itemTypes: [ADDED_TO_MERGE_QUEUE_EVENT, REMOVED_FROM_MERGE_QUEUE_EVENT]) {"
    " nodes { __typename ... on AddedToMergeQueueEvent { createdAt }"
    " ... on RemovedFromMergeQueueEvent { createdAt } } } } } }"
)


def _time(value: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    if parsed is None:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def removal_time(data: Any, received_at: str | None) -> str | None:
    """The time of the removal a delivery received at *received_at* reports, ``None`` when not known. Pure.

    The last queue event before the reception. When that is an entry, the timeline
    does not show this removal yet, or the pull request was queued again before a
    late delivery came: an earlier removal is not taken for it.
    """
    received = _time(received_at)
    repo_data = data.get("repository") if isinstance(data, dict) else None
    pull = repo_data.get("pullRequest") if isinstance(repo_data, dict) else None
    timeline = pull.get("timelineItems") if isinstance(pull, dict) else None
    nodes = timeline.get("nodes") if isinstance(timeline, dict) else None
    if received is None or not isinstance(nodes, list):
        return None
    last: tuple[datetime, str, bool] | None = None
    for node in nodes:
        when = _time(node.get("createdAt")) if isinstance(node, dict) else None
        if when is None or when > received + _CLOCK_SKEW:
            continue
        if last is None or when >= last[0]:
            last = (when, str(node["createdAt"]), node.get("__typename") == _REMOVED)
    return last[1] if last is not None and last[2] else None


async def date_queue_removal(event: PullRequestEvent, token: str) -> PullRequestEvent | None:
    """The delivered ``dequeued`` *event* with GitHub's own removal time, ``None`` when it cannot be read."""
    owner, name, invalid = parse_repo(event.repo)
    if invalid or not event.pr_numbers:
        return None
    number = event.pr_numbers[0]
    async with egress_client(timeout=REQUEST_TIMEOUT_SECONDS) as client:
        data, err = await _common.gh_graphql(
            client,
            _headers(token),
            _QUEUE_EVENTS_QUERY,
            {"owner": owner, "name": name, "number": number},
            action=f"read the merge queue events of {event.repo}#{number}",
        )
    when = None if err else removal_time(data, event.received_at)
    return removed_at_time(event, when) if when else None
