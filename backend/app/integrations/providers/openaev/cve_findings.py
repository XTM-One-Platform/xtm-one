# SPDX-License-Identifier: Apache-2.0

"""The CVE findings of OpenAEV: the filters of ``/api/findings/search`` and the match of a row."""

from __future__ import annotations

from typing import Any

from app.integrations.providers.openaev import _common, paths
from app.integrations.providers.openaev._common import _search_body, parse_finding

_AEV_CVE_FINDINGS_FILTER = {
    "mode": "and",
    "filters": [{"key": "finding_type", "mode": "or", "operator": "eq", "values": ["cve"]}],
}

#: The server-side window of ``/api/findings/search``: ``finding_updated_at`` is the queryable
#: time (OpenAEV #9233 moves it on each occurrence). Any later write moves it too, so the rows it
#: keeps are a superset; :func:`~app.services.ctem.cases.cases_source._seen_since` then keeps a finding by its last detection,
#: ``finding_last_seen``, when OpenAEV answers it (OpenAEV #9846).
_AEV_FINDING_UPDATED_AT = "finding_updated_at"

#: Only the findings still open at source join a case (``finding_status`` is ``@Queryable``).
_AEV_OPEN_FINDING = {"key": "finding_status", "mode": "or", "operator": "eq", "values": ["OPEN"]}

#: The CVE findings still open at source (OpenAEV #9233: ``finding_status`` is filterable).
_AEV_OPEN_CVE_FILTER = {
    "mode": "and",
    "filters": [
        *_AEV_CVE_FINDINGS_FILTER["filters"],
        _AEV_OPEN_FINDING,
    ],
}

SEARCH_PATH = paths.FINDINGS_SEARCH


async def search(
    base_url: str, headers: dict[str, str], body: dict[str, Any], **options: Any
) -> tuple[Any, str | None]:
    """One page of the findings *body* asks for; *options* (``client``, ``retry_transient``) are the caller's."""
    return await _common._api(base_url, headers, "post", SEARCH_PATH, "search CVE findings", json=body, **options)


async def finding(
    base_url: str, headers: dict[str, str], finding_id: str, *, client: Any = None
) -> tuple[Any, str | None]:
    """One finding by id, its re-test status included."""
    return await _common._api(
        base_url,
        headers,
        "get",
        f"/api/findings/{finding_id}",
        "get finding",
        client=client,
        retry_transient=True,
    )


def value_filter(cve: str) -> dict[str, Any]:
    """The filter of every CVE finding of value *cve*, whatever its status (pure)."""
    return {
        "mode": "and",
        "filters": [
            *_AEV_CVE_FINDINGS_FILTER["filters"],
            {"key": "finding_value", "mode": "or", "operator": "eq", "values": [cve]},
        ],
    }


def search_body(cve: str) -> dict[str, Any]:
    """The search of every CVE finding of value *cve* (pure)."""
    return _search_body(page=0, size=100, filter_group=value_filter(cve))


def matching_id(rows: Any, cve: str, asset_name: str) -> str | None:
    """The id of the finding of *cve* whose assets name *asset_name* (case-insensitive), else ``None`` (pure)."""
    wanted = asset_name.strip().lower()
    if not wanted:
        return None
    for raw in rows if isinstance(rows, list) else []:
        found = parse_finding(raw)
        if found is None or found.value.upper() != cve:
            continue
        if any(label.strip().lower() == wanted for label in found.asset_labels):
            return found.id
    return None
