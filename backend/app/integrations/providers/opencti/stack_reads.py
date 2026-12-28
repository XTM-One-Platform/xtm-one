# SPDX-License-Identifier: Apache-2.0

"""The Software observables OpenCTI holds for a software stack, read in batches under its clause limit (#1811)."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from app.integrations.providers.opencti import _common
from app.integrations.providers.opencti.filters import filter_group

# Software observables matching the organization profile's software inventory (by CPE or
# product name), the anchor of the tailored KEV count (Software -has-> Vulnerability).
_OCTI_STACK_SOFTWARE = """
query CtemStackSoftware($filters: FilterGroup, $first: Int, $after: ID) {
  stixCyberObservables(types: ["Software"], filters: $filters, first: $first, after: $after) {
    pageInfo { hasNextPage endCursor }
    edges { node { id ... on Software { name vendor cpe x_opencti_purl } } }
  }
}
"""

#: Most Software observables one stack lookup keeps (past it the read is incomplete, never failed).
_STACK_SOFTWARE_CAP = 500

#: Names or CPEs per OR filter of a stack lookup (#1811): Elasticsearch refuses a
#: query past its maxClauseCount (7182 on a production tenant), which one filter
#: carrying a whole synced software inventory exceeds.
_STACK_FILTER_CHUNK = 200

#: Stack lookup batches sent to OpenCTI at once.
_STACK_LOOKUP_CONCURRENCY = 4


def _stack_filter_batches(stack: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The OR filter groups a stack lookup sends: names then CPEs, :data:`_STACK_FILTER_CHUNK` values each."""
    names = sorted({e["product"] for e in stack if e.get("product")})
    cpes = sorted({e["cpe"] for e in stack if e.get("cpe")})
    batches: list[dict[str, Any]] = []
    for key, values in ((["name"], names), (["cpe"], cpes)):
        for start in range(0, len(values), _STACK_FILTER_CHUNK):
            batches.append(
                filter_group([{"key": key, "values": values[start : start + _STACK_FILTER_CHUNK]}], mode="or")
            )
    return batches


async def _read_stack_software(
    client: httpx.AsyncClient,
    base_url: str,
    headers: dict[str, str],
    query: str,
    stack: list[dict[str, Any]],
    *,
    cap: int = _STACK_SOFTWARE_CAP,
    graphql: Any = None,
    concurrency: int = _STACK_LOOKUP_CONCURRENCY,
) -> tuple[list[dict[str, Any]], bool, str | None]:
    """The Software observables *query* finds for *stack*, read in batches under the clause limit.

    Answers ``(nodes, complete, error)``: the nodes deduplicated by id in batch
    order, at most *cap*; ``complete`` False when the cap stopped the read (the
    caller then resolves nothing from it); ``error`` the first failure, with no
    node. *query* takes ``$filters``, ``$first`` and ``$after`` and answers
    ``stixCyberObservables`` with its ``pageInfo``. *graphql* is the caller's
    GraphQL sender (its module's ``_graphql``), this module's by default.

    At most *concurrency* batches are in flight, a finished one starting the next (#4152): in
    fixed waves one slow batch held the whole wave, and an 8,189-row stack (82 batches) read
    3 to 6 s on ctem.one. The answers are still taken in batch order, and the batches left are
    cancelled once the cap or an error decides the read.
    """
    send = graphql or _common._graphql
    gate = asyncio.Semaphore(max(1, concurrency))

    async def one(filters: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None, bool]:
        nodes: list[dict[str, Any]] = []
        after: str | None = None
        async with gate:
            while len(nodes) < cap:
                variables = {"filters": filters, "first": cap, "after": after}
                data, err = await send(client, base_url, headers, query, variables)
                if err:
                    return [], err, False
                conn = (data or {}).get("stixCyberObservables") or {}
                nodes.extend((e or {}).get("node") or {} for e in conn.get("edges") or [])
                info = conn.get("pageInfo") or {}
                after = info.get("endCursor")
                if not info.get("hasNextPage") or not after:
                    return nodes, None, True
        return nodes, None, False

    batches = _stack_filter_batches(stack)
    found: dict[str, dict[str, Any]] = {}
    complete = True
    tasks = [asyncio.ensure_future(one(f)) for f in batches]
    try:
        for index, task in enumerate(tasks):
            nodes, err, done = await task
            if err:
                return [], False, err
            complete = complete and done
            for node in nodes:
                node_id = node.get("id")
                if node_id and node_id not in found:
                    found[node_id] = node
            if len(found) >= cap:
                more = len(found) > cap or index + 1 < len(tasks)
                return list(found.values())[:cap], complete and not more, None
        return list(found.values()), complete, None
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
