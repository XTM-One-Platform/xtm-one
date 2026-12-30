# SPDX-License-Identifier: Apache-2.0

"""The findings of CrowdStrike Falcon: its Spotlight vulnerabilities (#3927, slice 4)."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any

from app.integrations.providers.crowdstrike import client as falcon
from app.services.ctem.sources import scanner_findings as scans
from app.services.ctem.sources.scanner_findings import (
    OPEN_STATES,
    CutReadError,
    ScannerFinding,
    ScannerRead,
    ScannerReading,
    cves_of,
    mapping,
)

logger = logging.getLogger(__name__)

#: Spotlight vulnerabilities asked per page.
SPOTLIGHT_PAGE = 400
#: #7331: the answer to a refused read, with the API scope the client needs.
SPOTLIGHT_REFUSED = (
    "CrowdStrike Falcon refused the read (HTTP 403): grant the API client the scope Spotlight Vulnerabilities (Read)"
)
#: Open, reopened and closed records: a closed one lists its host so its CVE closes.
_SPOTLIGHT_FILTER = "status:['open','reopen','closed']"


def _spotlight_installed(apps: Any) -> str:
    """The version Falcon measured: an app's ``product_name_version`` past its normalised name, else ``""``."""
    for app in apps if isinstance(apps, list) else []:
        full = str(mapping(app).get("product_name_version") or "").strip()
        name = str(mapping(app).get("product_name_normalized") or "").strip()
        if name and len(full) > len(name) and full.lower().startswith(name.lower()):
            return full[len(name) :].strip()[:80]
    return ""


def spotlight_findings(rows: Sequence[Mapping[str, Any]]) -> dict[str, list[ScannerFinding]]:
    """The Spotlight vulnerability records as findings per Falcon host id (``aid``, pure).

    One finding per open or reopened CVE on a host; every host the read names is listed, one with only
    closed records too, so its gone CVEs close. No fixed version is written: Spotlight names a remediation
    action, never a version, and a version is never guessed.
    """
    out: dict[str, list[ScannerFinding]] = {}
    for row in rows:
        aid = str(row.get("aid") or "").strip()
        if not aid:
            continue
        found = out.setdefault(aid, [])
        state = str(row.get("status") or "open").strip().lower()
        state = "reopened" if state == "reopen" else state
        if state not in OPEN_STATES:
            continue
        cve, host = mapping(row.get("cve")), mapping(row.get("host_info"))
        hostname = str(host.get("hostname") or "").strip()
        domain = str(host.get("machine_domain") or "").strip()
        fqdn = f"{hostname}.{domain}" if hostname and domain and "." not in hostname else ""
        keys = [
            hostname,
            fqdn,
            str(host.get("local_ip") or "").strip(),
            str(host.get("external_ip") or "").strip(),
            aid,
        ]
        entities = [mapping(e) for e in mapping(row.get("remediation")).get("entities") or []]
        solution = next((str(e.get("action") or e.get("title") or "") for e in entities if e), "")
        seen = {f.external_id for f in found}
        for cve_id in cves_of([cve.get("id")]):
            finding = ScannerFinding(
                provider="crowdstrike",
                asset_id=aid,
                cve=cve_id,
                check_id="spotlight",
                asset_name=hostname,
                identity_keys=tuple(dict.fromkeys(k for k in keys if k)),
                check_name=str(cve.get("description") or "")[:200],
                severity=str(cve.get("severity") or ""),
                installed_version=_spotlight_installed(row.get("apps")),
                solution=solution[:300],
                first_seen=str(row.get("created_timestamp") or ""),
                last_seen=str(row.get("updated_timestamp") or ""),
                state=state,
            )
            if finding.external_id not in seen:
                seen.add(finding.external_id)
                found.append(finding)
    return out


async def read_crowdstrike(token: str, *, client: Any = None) -> ScannerRead:
    """The open Spotlight vulnerabilities of every Falcon host (``base_url||client_id||secret``); never raises."""
    from app.core.egress import egress_client
    from app.integrations.http import is_access_denied_error, parse_compound_token, safe_request
    from app.integrations.providers.crowdstrike import request_falcon_token, resolve_base_url

    result = ScannerRead()
    base_url, client_id, client_secret = (p.strip() for p in parse_compound_token(token, 3, greedy_last=True))
    if not client_id or not client_secret:
        result.error = "CrowdStrike: no API client"
        return result
    api = resolve_base_url(base_url)
    own = client is None
    http = client or egress_client(timeout=120)
    try:
        if own:
            http = await http.__aenter__()
        bearer, _ttl = await request_falcon_token(api, client_id, client_secret)
        if not bearer:
            raise CutReadError("CrowdStrike: authentication failed")
        headers = {"Authorization": f"Bearer {bearer}", "Accept": "application/json"}
        rows: list[Mapping[str, Any]] = []
        after = ""
        for page in range(scans.MAX_PAGES + 1):
            if page == scans.MAX_PAGES:
                raise CutReadError(f"CrowdStrike: Spotlight read cut at {scans.MAX_PAGES} pages")
            params: dict[str, Any] = {
                "filter": _SPOTLIGHT_FILTER,
                "limit": SPOTLIGHT_PAGE,
                "facet": ["cve", "host_info", "remediation"],
                **({"after": after} if after else {}),
            }
            resp, err = await safe_request(
                http,
                "get",
                f"{api}{falcon.SPOTLIGHT}",
                "CrowdStrike Falcon",
                "read Spotlight vulnerabilities",
                headers=headers,
                params=params,
            )
            if is_access_denied_error(err):
                raise CutReadError(SPOTLIGHT_REFUSED)
            if err or resp is None:
                raise CutReadError(err or "CrowdStrike: Spotlight vulnerabilities unread")
            body = mapping(resp.json())
            if body.get("errors"):
                raise CutReadError("CrowdStrike: Spotlight answered an error")
            page_rows = [r for r in body.get("resources") or [] if isinstance(r, Mapping)]
            rows.extend(page_rows)
            await scans.page_read(len(rows))
            after = str(mapping(mapping(body.get("meta")).get("pagination")).get("after") or "")
            if not after or not page_rows:
                break
        result.findings = spotlight_findings(rows)
        return result
    except CutReadError as cut:
        result.error = str(cut)
        return result
    except Exception as exc:  # reported, never guessed
        logger.warning("CrowdStrike Spotlight read failed: %s", type(exc).__name__)
        result.error = f"CrowdStrike: {type(exc).__name__}"
        return result
    finally:
        if own:
            await http.__aexit__(None, None, None)


FINDINGS = ScannerReading(read=read_crowdstrike)
