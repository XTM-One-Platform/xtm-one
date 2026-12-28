# SPDX-License-Identifier: Apache-2.0

"""The findings of SentinelOne: the CVEs of the applications on its agents (#3927, slice 4)."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from typing import Any

from app.services.ctem.sources import scanner_findings as scans
from app.services.ctem.sources.scanner_findings import (
    CutReadError,
    ScannerFinding,
    ScannerRead,
    ScannerReading,
    cves_of,
    mapping,
    strings,
)

logger = logging.getLogger(__name__)

_S1_API = "/web/api/v2.1"
#: Agents (or application CVEs) asked per SentinelOne page.
S1_PAGE = 1000


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")[:60]


def sentinelone_findings(
    agents: Sequence[Mapping[str, Any]], cves: Sequence[Mapping[str, Any]]
) -> dict[str, list[ScannerFinding]]:
    """The application CVEs of the SentinelOne agents as findings per agent id (pure).

    Every agent read is listed, one with no CVE too, so a CVE no longer reported on it closes; a CVE
    on an agent the read did not list is left out. The installed version is the application version the
    agent reported; no fixed version is written (never guessed).
    """
    out: dict[str, list[ScannerFinding]] = {}
    known: dict[str, Mapping[str, Any]] = {}
    for agent in agents:
        agent_id = str(agent.get("id") or "").strip()
        if agent_id:
            out.setdefault(agent_id, [])
            known[agent_id] = agent
    for row in cves:
        agent_id = str(row.get("endpointId") or row.get("agentId") or "").strip()
        if agent_id not in known:
            continue
        agent = known[agent_id]
        name = str(agent.get("computerName") or row.get("endpointName") or "").strip()
        domain = str(agent.get("domain") or "").strip()
        fqdn = f"{name}.{domain}" if name and "." in domain and "." not in name else ""
        ips: list[str] = []
        macs: list[str] = []
        for nic in agent.get("networkInterfaces") or []:
            ips.extend(strings(mapping(nic).get("inet")))
            macs.extend(strings(mapping(nic).get("physical")))
        keys = [name, fqdn, str(agent.get("lastIpToMgmt") or "").strip(), *ips, agent_id]
        app = str(row.get("applicationName") or "").strip()
        found = out[agent_id]
        seen = {f.external_id for f in found}
        for cve_id in cves_of([row.get("cveId") or row.get("nvdId")]):
            finding = ScannerFinding(
                provider="sentinelone",
                asset_id=agent_id,
                cve=cve_id,
                check_id=f"app-{_slug(app)}" if app else "app",
                asset_name=name,
                identity_keys=tuple(dict.fromkeys(k for k in keys if k)),
                macs=tuple(dict.fromkeys(m for m in macs if m)),
                check_name=app[:200],
                severity=str(row.get("severity") or ""),
                installed_version=str(row.get("applicationVersion") or "").strip()[:80],
                first_seen=str(row.get("detectionDate") or ""),
                last_seen=str(row.get("lastScanDate") or ""),
            )
            if finding.external_id not in seen:
                seen.add(finding.external_id)
                found.append(finding)
    return out


async def read_sentinelone(token: str, *, client: Any = None) -> ScannerRead:
    """The application CVEs of every SentinelOne agent (``base_url||api_token``); never raises."""
    from app.core.egress import egress_client
    from app.integrations.http import parse_compound_token, safe_request

    result = ScannerRead()
    base_url, api_token = (p.strip() for p in parse_compound_token(token, 2))
    if not base_url or not api_token:
        result.error = "SentinelOne: no console URL or API token"
        return result
    api = f"{base_url.rstrip('/')}{_S1_API}"
    headers = {"Authorization": f"ApiToken {api_token}", "Accept": "application/json"}
    own = client is None
    http = client or egress_client(timeout=120)

    async def _pages(path: str, what: str, extra: dict[str, Any]) -> list[Mapping[str, Any]]:
        items: list[Mapping[str, Any]] = []
        cursor = ""
        for page in range(scans.MAX_PAGES + 1):
            if page == scans.MAX_PAGES:
                raise CutReadError(f"SentinelOne: {what} cut at {scans.MAX_PAGES} pages")
            params = {"limit": S1_PAGE, **extra, **({"cursor": cursor} if cursor else {})}
            resp, err = await safe_request(
                http, "get", f"{api}{path}", "SentinelOne", what, headers=headers, params=params
            )
            if err or resp is None:
                raise CutReadError(err or f"SentinelOne: {what} unread")
            body = mapping(resp.json())
            if body.get("errors"):
                raise CutReadError(f"SentinelOne: {what} answered an error")
            data = body.get("data")
            rows = [r for r in (data if isinstance(data, list) else []) if isinstance(r, Mapping)]
            items.extend(rows)
            await scans.page_read(len(items))
            cursor = str(mapping(body.get("pagination")).get("nextCursor") or "")
            if not cursor or not rows:
                return items
        return items

    try:
        if own:
            http = await http.__aenter__()
        agents = await _pages("/agents", "read agents", {"isDecommissioned": "false"})
        cves = await _pages("/installed-applications/cves", "read application CVEs", {})
        result.findings = sentinelone_findings(agents, cves)
        return result
    except CutReadError as cut:
        result.error = str(cut)
        return result
    except Exception as exc:  # reported, never guessed
        logger.warning("SentinelOne application CVE read failed: %s", type(exc).__name__)
        result.error = f"SentinelOne: {type(exc).__name__}"
        return result
    finally:
        if own:
            await http.__aexit__(None, None, None)


FINDINGS = ScannerReading(read=read_sentinelone)
