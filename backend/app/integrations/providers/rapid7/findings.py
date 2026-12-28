# SPDX-License-Identifier: Apache-2.0

"""The findings of Rapid7 InsightVM: its assets and the definition of each vulnerability (#3927, slice 2)."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any

from app.services.ctem.sources import scanner_findings as scans
from app.services.ctem.sources.scanner_findings import (
    CheckIndex,
    CutReadError,
    ScannerFinding,
    ScannerRead,
    ScannerReading,
    cves_of,
    finding_of,
    strings,
)

logger = logging.getLogger(__name__)

_RAPID7_ASSETS = "/vm/v4/integration/assets"
_RAPID7_VULNS = "/vm/v4/integration/vulnerabilities"
#: Assets (or vulnerability definitions) asked per InsightVM page.
RAPID7_PAGE = 500


def _cursor(body: Mapping[str, Any]) -> str:
    raw = body.get("metadata")
    metadata: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
    return str(metadata.get("cursor") or "").strip()


def rapid7_findings(assets: Sequence[Mapping[str, Any]], checks: CheckIndex) -> dict[str, list[ScannerFinding]]:
    """The InsightVM assets (``new``, ``same`` and ``remediated`` findings) as findings per asset id (pure).

    One finding per CVE of a new or same finding; every asset the read names is listed, one with only
    remediated findings too, so its gone CVEs close.
    """
    out: dict[str, list[ScannerFinding]] = {}
    for asset in assets:
        asset_id = str(asset.get("id") or "").strip()
        if not asset_id:
            continue
        found = out.setdefault(asset_id, [])
        seen = {f.external_id for f in found}
        host, ip = str(asset.get("host_name") or "").strip(), str(asset.get("ip") or "").strip()
        keys = [host, ip, str(asset.get("ipv6") or "").strip(), asset_id]
        open_items = [v for k in ("new", "same") for v in (asset.get(k) or []) if isinstance(v, Mapping)]
        for vuln in open_items:
            vid = str(vuln.get("vulnerability_id") or "").strip()
            cves, title = checks.get(vid, ([], ""))
            for cve in cves:
                finding = finding_of(
                    "rapid7",
                    asset_id,
                    cve,
                    f"vuln-{vid}",
                    name=host or ip,
                    keys=keys,
                    macs=strings(asset.get("mac")),
                    title=title,
                    severity=str(vuln.get("severity") or ""),
                    output=str(vuln.get("proof") or ""),
                    first_seen=str(vuln.get("first_found") or ""),
                    last_seen=str(vuln.get("last_found") or ""),
                    state="open",
                )
                if finding.external_id not in seen:
                    seen.add(finding.external_id)
                    found.append(finding)
    return out


async def read_rapid7(token: str, *, client: Any = None) -> ScannerRead:
    """The open findings of every InsightVM asset page (``base_url||api_key``); never raises."""
    from app.core.egress import egress_client
    from app.integrations.http import parse_compound_token, safe_request
    from app.integrations.providers.rapid7 import build_rapid7_headers, rapid7_api_base

    result = ScannerRead()
    base_url, api_key = (p.strip() for p in parse_compound_token(token, 2))
    if not api_key:
        result.error = "Rapid7: no API key"
        return result
    api = rapid7_api_base(base_url)
    headers = build_rapid7_headers(api_key)
    own = client is None
    http = client or egress_client(timeout=120)

    async def _pages(path: str, what: str, body: dict[str, Any], extra: dict[str, Any]) -> list[Mapping[str, Any]]:
        items: list[Mapping[str, Any]] = []
        cursor = ""
        for page in range(scans.MAX_PAGES + 1):
            if page == scans.MAX_PAGES:
                raise CutReadError(f"Rapid7: {what} cut at {scans.MAX_PAGES} pages")
            params = {"size": RAPID7_PAGE, **extra, **({"cursor": cursor} if cursor else {})}
            resp, err = await safe_request(
                http, "post", f"{api}{path}", "Rapid7", what, headers=headers, params=params, json=body
            )
            if err or resp is None:
                raise CutReadError(err or f"Rapid7: {what} unread")
            answer = resp.json() or {}
            data = answer.get("data") if isinstance(answer, Mapping) else None
            rows = [r for r in (data if isinstance(data, list) else []) if isinstance(r, Mapping)]
            items.extend(rows)
            await scans.page_read(len(items))
            cursor = _cursor(answer) if isinstance(answer, Mapping) else ""
            if not cursor or not rows:
                return items
        return items

    try:
        if own:
            http = await http.__aenter__()
        assets = await _pages(_RAPID7_ASSETS, "read assets", {}, {"includeSame": "true"})
        vids = sorted(
            {
                str(v.get("vulnerability_id") or "").strip()
                for a in assets
                for k in ("new", "same")
                for v in (a.get(k) or [])
                if isinstance(v, Mapping)
            }
            - {""}
        )
        # A vulnerability id is the definition's vulnKey (the filter get_rapid7_vulnerability uses). An id
        # that cannot be queried, or one the answer leaves out, fails the read: skipping it would read as
        # "no CVEs" and close the findings already recorded on every listed asset.
        if any("'" in v for v in vids):
            raise CutReadError("Rapid7: a vulnerability id cannot be queried")
        checks: CheckIndex = {}
        for start in range(0, len(vids), scans.KB_BATCH):
            batch = ", ".join(f"'{v}'" for v in vids[start : start + scans.KB_BATCH])
            rows = await _pages(
                _RAPID7_VULNS,
                "read vulnerability definitions",
                {"vulnerability": f"vulnerability.vulnKey IN [{batch}]"},
                {},
            )
            for row in rows:
                vid = str(row.get("id") or "").strip()
                if vid:
                    checks[vid] = (cves_of(row.get("cves")), str(row.get("title") or ""))
        missing = [v for v in vids if v not in checks]
        if missing:
            raise CutReadError(f"Rapid7: {len(missing)} vulnerability definition(s) missing")
        result.findings = rapid7_findings(assets, checks)
        return result
    except CutReadError as cut:
        result.error = str(cut)
        return result
    except Exception as exc:  # reported, never guessed
        logger.warning("Rapid7 InsightVM read failed: %s", type(exc).__name__)
        result.error = f"Rapid7: {type(exc).__name__}"
        return result
    finally:
        if own:
            await http.__aexit__(None, None, None)


FINDINGS = ScannerReading(read=read_rapid7)
