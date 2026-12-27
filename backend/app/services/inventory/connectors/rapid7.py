# SPDX-License-Identifier: Apache-2.0

"""Rapid7 InsightVM as an inventory source (#3928, slice 2b).

Reads the cloud assets, read-only and without their vulnerabilities (``POST /vm/v4/integration/assets``,
every cursor page): each asset a row (:mod:`scanner_rows`), its tags the asset groups. The list carries no
installed software. The mapping is pure and tested on recorded pages.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from app.core.failures import failure
from app.core.utils import format_exception_message
from app.services.inventory.connectors.microsoft import EndpointRead, _seen, _text
from app.services.inventory.connectors.reading import GroupRead, SourceAccess
from app.services.inventory.connectors.scanner_rows import (
    COVERAGE_FILTER_VALUES,
    MAX_PAGES,
    TagGroups,
    as_list,
    listed_assets,
    mac_strings,
    scanner_row,
    strings,
    tag_groups_read,
)

logger = logging.getLogger(__name__)

RAPID7 = "rapid7"
LABEL = "Rapid7 InsightVM"
ACCESS = SourceAccess(RAPID7, LABEL, scope="an Insight platform API key with read access to InsightVM")
credential = ACCESS.credential
connection_status = ACCESS.connection_status

FILTER_VALUES: dict[str, tuple[str, ...]] = dict(COVERAGE_FILTER_VALUES)
#: The name its tag groups open with, which its other messages use too.
GROUP_LABEL = "Rapid7"
#: Assets asked per page.
PAGE = 500

# ── Mapping (no I/O) ──────────────────────────────────────────────────


def coverage(asset: Mapping[str, Any]) -> str:
    """How InsightVM sees an asset: its Insight Agent, a scan with working credentials, or a network scan only."""
    if _text(asset.get("agent_id"), 64):
        return "agent"
    for check in as_list(asset.get("credential_assessments")):
        if isinstance(check, Mapping) and "SUCCESS" in str(check.get("status") or "").upper():
            return "authenticated"
    return "unauthenticated"


def tag_groups(asset: Mapping[str, Any]) -> TagGroups:
    """The InsightVM tags of an asset as (``type:name``, ``name``) pairs."""
    out: TagGroups = []
    for tag in as_list(asset.get("tags")):
        if not isinstance(tag, Mapping):
            continue
        name = _text(tag.get("name"), 100)
        if name:
            out.append((f"{_text(tag.get('type'), 40).lower() or 'custom'}:{name}", name))
    return out


def asset_row(asset: Mapping[str, Any]) -> dict[str, Any]:
    """An InsightVM asset (``/vm/v4/integration/assets``) as an asset row; ``{}`` without an asset id."""
    asset_id = _text(asset.get("id"), 120)
    if not asset_id:
        return {}
    os_name = _text(asset.get("os_description"), 120) or " ".join(
        p for p in (_text(asset.get("os_name"), 60), _text(asset.get("os_version"), 40)) if p
    )
    seen = [_seen(asset.get(k)) for k in ("last_assessed_for_vulnerabilities", "last_scan_end")]
    return scanner_row(
        RAPID7,
        asset_id,
        names=strings(asset.get("host_name")),
        ips=strings([asset.get("ip"), *as_list(asset.get("ipv6"))], 64),
        macs=mac_strings(asset.get("mac")),
        os_name=os_name,
        seen_by=coverage(asset),
        groups=tag_groups(asset),
        cloud_id=_text(asset.get("azure_resource_id"), 300),
        last_seen=max((s for s in seen if s), default=""),
    )


# ── Reading (I/O) ─────────────────────────────────────────────────────


async def list_assets(token: str, *, client: Any = None) -> tuple[list[Mapping[str, Any]], str]:
    """Every InsightVM asset (``base_url||api_key``), or the error; never raises."""
    from app.core.egress import egress_client
    from app.integrations.http import parse_compound_token, safe_request
    from app.integrations.providers.rapid7 import build_rapid7_headers, rapid7_api_base

    base_url, api_key = (p.strip() for p in parse_compound_token(token, 2))
    if not api_key:
        return [], ACCESS.no_token()
    api = rapid7_api_base(base_url)
    headers = build_rapid7_headers(api_key)
    own = client is None
    http = client or egress_client(timeout=120)
    try:
        if own:
            http = await http.__aenter__()
        assets: list[Mapping[str, Any]] = []
        cursor = ""
        for _page in range(MAX_PAGES):
            params: dict[str, Any] = {"size": PAGE, **({"cursor": cursor} if cursor else {})}
            resp, err = await safe_request(
                http,
                "post",
                f"{api}/vm/v4/integration/assets",
                GROUP_LABEL,
                "read the asset list",
                headers=headers,
                params=params,
                json={},
                expected_statuses={401, 403},
            )
            if resp is not None and resp.status_code in (401, 403):
                return [], ACCESS.refused(resp.status_code)
            if err or resp is None:
                return [], err or "Rapid7: no answer"
            answer = resp.json() or {}
            data = answer.get("data") if isinstance(answer, Mapping) else None
            if not isinstance(data, list):
                return [], "Rapid7: asset page unreadable"
            rows = [r for r in data if isinstance(r, Mapping)]
            assets.extend(rows)
            metadata = answer.get("metadata")
            cursor = _text(metadata.get("cursor"), 400) if isinstance(metadata, Mapping) else ""
            if not cursor or not rows:
                return assets, ""
        return [], f"Rapid7: asset list cut at {MAX_PAGES} pages"
    except Exception as exc:  # reported, never guessed
        logger.warning("Rapid7 asset list read failed: %s", format_exception_message(exc))
        return [], failure(f"{LABEL}: {type(exc).__name__}", exc)
    finally:
        if own:
            await http.__aexit__(None, None, None)


async def _listed(token: str, client: Any) -> tuple[list[tuple[dict[str, Any], TagGroups]], str]:
    """The rows of the asset list with each row's tag groups, or the error."""
    assets, err = await list_assets(token, client=client)
    return [(asset_row(a), tag_groups(a)) for a in assets], err


async def read_assets(token: str, filters: Mapping[str, Any], *, limit: int, client: Any = None) -> EndpointRead:
    """The assets, ``limit`` rows at most; the list carries no installed software."""
    listed, err = await _listed(token, client)
    return listed_assets(listed, err, filters, limit=limit)


async def read_groups(token: str, filters: Mapping[str, Any], *, limit: int, client: Any = None) -> GroupRead:
    """The tags as asset groups, each holding the assets it tags."""
    listed, err = await _listed(token, client)
    tagged = [(row["external_id"], groups) for row, groups in listed if row]
    return tag_groups_read(RAPID7, GROUP_LABEL, tagged, err, filters, limit=limit)
