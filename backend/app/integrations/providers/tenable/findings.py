# SPDX-License-Identifier: Apache-2.0

"""The findings of Tenable Vulnerability Management: its vulnerability export (#3927, slice 2)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from app.services.ctem.sources import scanner_findings as scans
from app.services.ctem.sources.scanner_findings import (
    OPEN_STATES,
    ScannerFinding,
    ScannerRead,
    ScannerReading,
    cves_of,
    strings,
    versions_from_output,
)

logger = logging.getLogger(__name__)

#: The Tenable export asked: open, reopened and fixed findings (a fixed one lists its asset so it closes).
_TENABLE_EXPORT = {"num_assets": 500, "filters": {"state": ["open", "reopened", "fixed"]}}
EXPORT_POLLS = 60
EXPORT_POLL_SECONDS = 5.0
#: Chunks read at most per sync: past it the export is cut and records and closes nothing.
MAX_CHUNKS = 200


def tenable_findings(rows: list[Mapping[str, Any]]) -> dict[str, list[ScannerFinding]]:
    """The Tenable vulnerability export chunks as findings per asset uuid (pure).

    One finding per CVE of a plugin on an asset; a plugin with no CVE is no path 1 signal. Every asset the
    export names is listed, a fixed-only asset with no finding, so its gone CVEs close.
    """
    out: dict[str, list[ScannerFinding]] = {}
    seen: set[str] = set()
    for row in rows:
        raw_asset, raw_plugin = row.get("asset"), row.get("plugin")
        asset: Mapping[str, Any] = raw_asset if isinstance(raw_asset, Mapping) else {}
        plugin: Mapping[str, Any] = raw_plugin if isinstance(raw_plugin, Mapping) else {}
        asset_id = str(asset.get("uuid") or "").strip()
        if not asset_id:
            continue
        found = out.setdefault(asset_id, [])
        state = str(row.get("state") or "open").strip().lower()
        if state not in OPEN_STATES:
            continue
        installed, fixed = versions_from_output(str(row.get("output") or ""))
        hostname = str(asset.get("hostname") or "").strip()
        fqdn = strings(asset.get("fqdn"))
        name = hostname or (fqdn[0] if fqdn else "") or str(asset.get("netbios_name") or "").strip()
        keys = [hostname, *fqdn, *strings(asset.get("ipv4")), *strings(asset.get("ipv6")), asset_id]
        for cve in cves_of(plugin.get("cve")):
            finding = ScannerFinding(
                provider="tenable",
                asset_id=asset_id,
                cve=cve,
                check_id=f"plugin-{plugin.get('id')}",
                asset_name=name,
                identity_keys=tuple(dict.fromkeys(k for k in keys if k)),
                macs=tuple(strings(asset.get("mac_address"))),
                check_name=str(plugin.get("name") or "")[:200],
                severity=str(row.get("severity") or ""),
                installed_version=installed,
                fixed_version=fixed,
                solution=str(plugin.get("solution") or "")[:300],
                first_seen=str(row.get("first_found") or ""),
                last_seen=str(row.get("last_found") or ""),
                state=state,
            )
            if finding.external_id not in seen:
                seen.add(finding.external_id)
                found.append(finding)
    return out


def tenable_crypto(rows: list[Mapping[str, Any]]) -> list[Any]:
    """The cryptographic components the export's certificate, TLS and SSH plugin outputs state (pure, #3976)."""
    from app.services.ctem_crypto_inventory import from_tenable, unique

    return unique(
        c for row in rows if str(row.get("state") or "open").strip().lower() in OPEN_STATES for c in from_tenable(row)
    )


async def read_tenable(
    token: str, *, client: Any = None, sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep
) -> ScannerRead:
    """The open findings of a Tenable vulnerability export (``base_url||access_key||secret_key``); never raises."""
    from app.core.egress import egress_client
    from app.integrations.http import parse_compound_token, safe_request
    from app.integrations.providers.tenable import build_tenable_headers, tenable_api_base

    result = ScannerRead()
    base_url, access_key, secret_key = (p.strip() for p in parse_compound_token(token, 3, greedy_last=True))
    if not access_key or not secret_key:
        result.error = "Tenable: no API keys"
        return result
    api = tenable_api_base(base_url)
    headers = build_tenable_headers(access_key, secret_key)
    own = client is None
    http = client or egress_client(timeout=120)
    try:
        if own:
            http = await http.__aenter__()
        resp, err = await safe_request(
            http,
            "post",
            f"{api}/vulns/export",
            "Tenable",
            "start vulnerability export",
            headers=headers,
            json=_TENABLE_EXPORT,
        )
        if err or resp is None:
            result.error = err or "Tenable: export not started"
            return result
        export_uuid = str((resp.json() or {}).get("export_uuid") or "")
        if not export_uuid:
            result.error = "Tenable: export answered no id"
            return result
        status: dict[str, Any] = {}
        for _ in range(EXPORT_POLLS):
            resp, err = await safe_request(
                http,
                "get",
                f"{api}/vulns/export/{export_uuid}/status",
                "Tenable",
                "read export status",
                headers=headers,
            )
            if err or resp is None:
                result.error = err or "Tenable: export status unread"
                return result
            status = resp.json() or {}
            if str(status.get("status") or "").upper() in {"FINISHED", "ERROR", "CANCELLED"}:
                break
            await scans.page_read(0)
            await sleep(EXPORT_POLL_SECONDS)
        if str(status.get("status") or "").upper() != "FINISHED":
            result.error = f"Tenable: export {status.get('status') or 'not finished'}"
            return result
        chunks = list(status.get("chunks_available") or [])
        if len(chunks) > MAX_CHUNKS:
            result.error = f"Tenable: export cut at {MAX_CHUNKS} chunks"
            return result
        rows: list[Mapping[str, Any]] = []
        for chunk in chunks:
            resp, err = await safe_request(
                http,
                "get",
                f"{api}/vulns/export/{export_uuid}/chunks/{chunk}",
                "Tenable",
                "read export chunk",
                headers=headers,
            )
            if err or resp is None:
                result.error = err or f"Tenable: chunk {chunk} unread"
                return result
            body = resp.json()
            rows.extend(r for r in (body if isinstance(body, list) else []) if isinstance(r, Mapping))
            await scans.page_read(len(rows))
        result.findings = tenable_findings(rows)
        result.crypto = tenable_crypto(rows)
        return result
    except Exception as exc:  # reported, never guessed
        logger.warning("Tenable vulnerability export failed: %s", type(exc).__name__)
        result.error = f"Tenable: {type(exc).__name__}"
        return result
    finally:
        if own:
            await http.__aexit__(None, None, None)


FINDINGS = ScannerReading(read=read_tenable)
