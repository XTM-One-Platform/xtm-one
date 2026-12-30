# SPDX-License-Identifier: Apache-2.0

"""The state of the OpenAEV findings held as findings (#6858).

The open findings are listed (``POST /api/findings/search``), then each open one the list does not name is read by its
id (``GET /api/findings/{id}``), which answers its status. The first identity OpenAEV accepts makes every read of the
integration (``openaev_events.reader_ids``).

The listed ones are handed over as the deliveries they would be (#6867), dated by OpenAEV. A list cut by an error or by
:data:`MAX_PAGES` goes on, at the next read, from the creation time of the last finding it named: findings are listed in
the order they were created, which no later scan moves. One XTM One pushed and OpenAEV never proved is none of its own.

A finding OpenAEV does not know is deleted only when that identity listed findings, so it is proven able to read them,
and only when its id is a finding's: OpenAEV also reports scenarios and simulations, unknown to its findings.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from app.integrations.finding_states import (
    DELETED,
    FIXED,
    OPEN,
    PUSHED,
    HeldFinding,
    ListedFinding,
    StateRead,
    compare,
)
from app.integrations.http import is_not_found_error

from ._common import OBSERVATION_STAMPED_TYPES, Finding, _api, _search_body, parse_finding

PAGE = 200
MAX_PAGES = 100
#: Oldest first; the type and the value part the findings of one instant (OpenAEV sorts on no id).
_SORTS = [{"property": name, "direction": "ASC"} for name in ("finding_created_at", "finding_type", "finding_value")]
_EVENT = "finding_created"
_OPEN = {"key": "finding_status", "mode": "or", "operator": "eq", "values": ["OPEN"]}


def _when(value: str | None) -> datetime | None:
    try:
        at = datetime.fromisoformat(value or "")
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


async def _page(base_url: str, headers: Any, page: int, created_from: str = "") -> tuple[dict[str, Any], str]:
    filters: list[dict[str, Any]] = [_OPEN]
    if created_from:
        filters.append({"key": "finding_created_at", "mode": "and", "operator": "gte", "values": [created_from]})
    body = _search_body(page=page, size=PAGE, filter_group={"mode": "and", "filters": filters}, sorts=_SORTS)
    resp, err = await _api(
        base_url, headers, "post", "/api/findings/search", "list the open findings", json=body, retry_transient=True
    )
    if err or resp is None:
        return {}, err or "no answer"
    answer = resp.json()
    return (answer, "") if isinstance(answer, dict) else ({}, "no list of the open findings")


async def _is_finding(finding: HeldFinding) -> bool:
    """Whether its id is an OpenAEV finding's: it was listed as one or names a CVE, else its signal says what it is."""
    if finding.listed or finding.finding_key.startswith("CVE-"):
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


def _source_decides(finding: Finding) -> bool:
    """#7331: whether only the injector of a finding tells a weakness from a passive lookup (``Finding.passive``)."""
    from app.services.ctem.scoping.scope_gate import WEAKNESS_FINDING_TYPES

    stamped = finding.observation_reported and finding.type in OBSERVATION_STAMPED_TYPES
    return finding.type in WEAKNESS_FINDING_TYPES and not stamped


def _delivery(raw: Any, base_url: str, source: str = "") -> tuple[dict[str, Any], bool]:
    """The delivery of one finding OpenAEV answers, and whether XTM One pushed it there and OpenAEV never proved it."""
    from app.services.ctem.signals.signal_listeners import delivery_is_xtm_one_authored

    from .signal_resync import finding_delivery

    payload = finding_delivery(raw, base_url, source) or {}
    return payload, delivery_is_xtm_one_authored("openaev", payload)


async def read_states(
    integration_id: str, held: Sequence[HeldFinding], *, after: str = "", limit: int = 100, listed_after: str = ""
) -> StateRead:
    """The state of *held*, read as the first identity OpenAEV accepts on the integration that delivered them."""
    from app.services.ctem.cases import openaev_events as events

    from .signal_resync import _inject_source

    found = await events._readers(integration_id)
    connection, err = None, "no credential"
    first: dict[str, Any] = {}
    for user_id in (found[1] if found else [])[: events.MAX_READERS]:
        connection = await events.reader_connection(integration_id, user_id)
        if connection is None:
            continue
        first, err = await _page(*connection, 0, listed_after)
        if not events.refused(err):
            break
    if connection is None or err:
        return StateRead(after=after, error=err, listed_after=listed_after)
    base_url, headers = connection

    named: dict[str, ListedFinding] = {}
    pushed: set[str] = set()
    injectors: dict[str, str] = {}
    goes_on = listed_after
    answer, page = first, 0
    while True:
        rows = [(raw, f) for raw in answer.get("content") or [] if (f := parse_finding(raw)) is not None]
        for raw, finding in rows:
            source = ""
            if _source_decides(finding):
                source = await _inject_source(_api, base_url, headers, finding.inject_id, injectors)
            payload, own = _delivery(raw, base_url, source)
            named[finding.id] = ListedFinding(
                finding.id, _EVENT, payload, _when(finding.first_seen), _when(finding.last_seen)
            )
            if own:
                pushed.add(finding.id)
            if created := _when(finding.created_at):
                goes_on = created.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        page += 1
        if not err and (not rows or page >= int(answer.get("totalPages") or 0)):
            goes_on = ""
            break
        if err or page >= MAX_PAGES:
            break
        answer, err = await _page(base_url, headers, page, listed_after)

    async def read_one(finding: HeldFinding) -> tuple[str, str]:
        path = f"/api/findings/{quote(finding.id, safe='')}"
        resp, failed = await _api(base_url, headers, "get", path, "read a finding", retry_transient=True)
        if failed and is_not_found_error(failed):
            return (DELETED if named and await _is_finding(finding) else ""), ""
        if failed or resp is None:
            return "", failed or "no answer"
        body = resp.json()
        read = parse_finding(body)
        if read is None or read.id != finding.id:
            return "", ""
        if _delivery(body, base_url)[1]:
            return PUSHED, ""
        return (FIXED if read.closed else OPEN if read.status == "OPEN" else ""), ""

    out = await compare(held, named, is_same=lambda *_: True, read_one=read_one, after=after, limit=limit)
    out.states.update({f.id: PUSHED for f in held if f.id in pushed})
    out.listed = [finding for finding_id, finding in named.items() if finding_id not in pushed]
    out.listed_after = goes_on
    out.error = out.error or err
    return out
