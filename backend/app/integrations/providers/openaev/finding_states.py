# SPDX-License-Identifier: Apache-2.0

"""The state of the OpenAEV findings held as findings (#6858).

The open findings are listed (``POST /api/findings/search``), then each open one the list does not name is read by its
id (``GET /api/findings/{id}``), which answers its status. The first identity OpenAEV accepts makes every read of the
integration (``ctem_openaev_events.reader_ids``).

A finding OpenAEV does not know is deleted only when that identity listed findings, so it is proven able to read them,
and only when its id is a finding's: OpenAEV also reports scenarios and simulations, unknown to its findings.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from urllib.parse import quote

from app.integrations.finding_states import DELETED, FIXED, OPEN, HeldFinding, StateRead, compare
from app.integrations.http import is_not_found_error

from ._common import _api, _search_body, parse_finding

PAGE = 200
MAX_PAGES = 100
_OPEN = {"key": "finding_status", "mode": "or", "operator": "eq", "values": ["OPEN"]}


async def _page(base_url: str, headers: Any, page: int) -> tuple[dict[str, Any], str]:
    body = _search_body(page=page, size=PAGE, filter_group={"mode": "and", "filters": [_OPEN]})
    resp, err = await _api(
        base_url, headers, "post", "/api/findings/search", "list the open findings", json=body, retry_transient=True
    )
    if err or resp is None:
        return {}, err or "no answer"
    answer = resp.json()
    return (answer, "") if isinstance(answer, dict) else ({}, "no list of the open findings")


async def _is_finding(finding: HeldFinding) -> bool:
    """Whether its id is an OpenAEV finding's: only one names a CVE, else its signal says which object was reported."""
    if finding.finding_key.startswith("CVE-"):
        return True
    from sqlalchemy import select

    from app.core.database import async_session
    from app.models.ctem_signal import CtemSignal

    reported = select(CtemSignal.id).where(
        CtemSignal.source_provider == "openaev",
        CtemSignal.source_external_id == finding.id,
        CtemSignal.evidence["resource_type"].as_string() == "finding",
    )
    async with async_session() as db:
        return (await db.execute(reported.limit(1))).first() is not None


async def read_states(
    integration_id: str, held: Sequence[HeldFinding], *, after: str = "", limit: int = 100
) -> StateRead:
    """The state of *held*, read as the first identity OpenAEV accepts on the integration that delivered them."""
    from app.services import ctem_openaev_events as events

    found = await events._readers(integration_id)
    connection, err = None, "no credential"
    first: dict[str, Any] = {}
    for user_id in (found[1] if found else [])[: events.MAX_READERS]:
        connection = await events.reader_connection(integration_id, user_id)
        if connection is None:
            continue
        first, err = await _page(*connection, 0)
        if not events.refused(err):
            break
    if connection is None or err:
        return StateRead(after=after, error=err)
    base_url, headers = connection

    listed: dict[str, Any] = {}
    answer, page = first, 0
    while True:
        rows = [f for f in map(parse_finding, answer.get("content") or []) if f is not None]
        listed.update({f.id: f for f in rows})
        page += 1
        if err or not rows or page >= min(int(answer.get("totalPages") or 0), MAX_PAGES):
            break
        answer, err = await _page(base_url, headers, page)

    async def read_one(finding: HeldFinding) -> tuple[str, str]:
        path = f"/api/findings/{quote(finding.id, safe='')}"
        resp, failed = await _api(base_url, headers, "get", path, "read a finding", retry_transient=True)
        if failed and is_not_found_error(failed):
            return (DELETED if listed and await _is_finding(finding) else ""), ""
        if failed or resp is None:
            return "", failed or "no answer"
        read = parse_finding(resp.json())
        if read is None or read.id != finding.id:
            return "", ""
        return (FIXED if read.closed else OPEN if read.status == "OPEN" else ""), ""

    out = await compare(held, listed, is_same=lambda *_: True, read_one=read_one, after=after, limit=limit)
    out.error = out.error or err
    return out
