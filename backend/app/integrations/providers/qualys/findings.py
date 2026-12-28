# SPDX-License-Identifier: Apache-2.0

"""The findings of Qualys VMDR: its host detections and the KnowledgeBase entry of each (#3927, slice 2)."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from typing import Any

from app.services.ctem.sources import scanner_findings as scans
from app.services.ctem.sources.scanner_findings import (
    OPEN_STATES,
    CheckIndex,
    ScannerFinding,
    ScannerRead,
    ScannerReading,
    cves_of,
    finding_of,
)

logger = logging.getLogger(__name__)

_QUALYS_DETECTION = "/api/2.0/fo/asset/host/vm/detection/"
_QUALYS_KB = "/api/2.0/fo/knowledge_base/vuln/"
#: Hosts asked per detection page (Qualys ``truncation_limit``).
QUALYS_PAGE = 1000
_ID_MIN = re.compile(r"[?&]id_min=(\d+)")
_DETECTION_TAGS = ("QID", "TYPE", "STATUS", "SEVERITY", "RESULTS", "FIRST_FOUND_DATETIME", "LAST_FOUND_DATETIME")


def _xml(content: str) -> Any | None:
    import defusedxml.ElementTree as DefusedET  # type: ignore[import-untyped]

    try:
        return DefusedET.fromstring(content)
    except Exception:  # unparseable or refused (entities): no page
        return None


def _text(elem: Any, path: str) -> str:
    child = elem.find(path) if elem is not None else None
    return str(child.text or "").strip() if child is not None else ""


def qualys_page(content: str) -> tuple[list[dict[str, Any]], str, str]:
    """One host detection page (pure): the hosts, the ``id_min`` of the next page (``""`` on the last), an error."""
    root = _xml(content)
    if root is None:
        return [], "", "Qualys: detection page unreadable"
    code = _text(root.find("RESPONSE"), "CODE")
    if code:
        return [], "", f"Qualys: API error {code}"
    hosts = []
    for host in root.findall(".//HOST_LIST/HOST"):
        hosts.append(
            {
                "id": _text(host, "ID"),
                "ip": _text(host, "IP"),
                "ipv6": _text(host, "IPV6"),
                "dns": _text(host, "DNS"),
                "fqdn": _text(host, "DNS_DATA/FQDN"),
                "netbios": _text(host, "NETBIOS"),
                "detections": [
                    {tag.lower(): _text(det, tag) for tag in _DETECTION_TAGS}
                    for det in host.findall("DETECTION_LIST/DETECTION")
                ],
            }
        )
    url = _text(root.find(".//WARNING"), "URL")
    match = _ID_MIN.search(url)
    if url and not match:
        return [], "", "Qualys: next detection page unreadable"
    return hosts, match.group(1) if match else "", ""


def qualys_checks(content: str) -> tuple[CheckIndex, str]:
    """The CVEs and title of each QID of one KnowledgeBase answer (pure), and an error.

    A body that is not XML or an API error envelope is an error, never an empty index: an empty index
    would read as "no CVEs" and close the findings already recorded on every listed host.
    """
    root = _xml(content)
    if root is None:
        return {}, "Qualys: KnowledgeBase answer unreadable"
    code = _text(root.find("RESPONSE"), "CODE")
    if code:
        return {}, f"Qualys: KnowledgeBase API error {code}"
    out: CheckIndex = {}
    for vuln in root.findall(".//VULN_LIST/VULN"):
        qid = _text(vuln, "QID")
        if qid:
            out[qid] = (cves_of([_text(c, "ID") for c in vuln.findall("CVE_LIST/CVE")]), _text(vuln, "TITLE"))
    return out, ""


def qualys_findings(hosts: Sequence[Mapping[str, Any]], checks: CheckIndex) -> dict[str, list[ScannerFinding]]:
    """The Qualys host detections as findings per host id (pure).

    One finding per CVE of a confirmed detection (a potential detection is no measurement); every host the
    read names is listed, one with only fixed detections too, so its gone CVEs close.
    """
    out: dict[str, list[ScannerFinding]] = {}
    for host in hosts:
        asset_id = str(host.get("id") or "").strip()
        if not asset_id:
            continue
        found = out.setdefault(asset_id, [])
        seen = {f.external_id for f in found}
        dns, fqdn, netbios, ip = (str(host.get(k) or "") for k in ("dns", "fqdn", "netbios", "ip"))
        name = dns or fqdn or netbios or ip
        keys = [dns, fqdn, netbios, ip, str(host.get("ipv6") or ""), asset_id]
        for det in host.get("detections") or []:
            state = str(det.get("status") or "").strip().lower()
            if state not in OPEN_STATES or str(det.get("type") or "").strip().lower() != "confirmed":
                continue
            qid = str(det.get("qid") or "").strip()
            cves, title = checks.get(qid, ([], ""))
            for cve in cves:
                finding = finding_of(
                    "qualys",
                    asset_id,
                    cve,
                    f"qid-{qid}",
                    name=name,
                    keys=keys,
                    macs=[],
                    title=title,
                    severity=str(det.get("severity") or ""),
                    output=str(det.get("results") or ""),
                    first_seen=str(det.get("first_found_datetime") or ""),
                    last_seen=str(det.get("last_found_datetime") or ""),
                    state=state,
                )
                if finding.external_id not in seen:
                    seen.add(finding.external_id)
                    found.append(finding)
    return out


async def read_qualys(token: str, *, client: Any = None) -> ScannerRead:
    """The open findings of every Qualys host detection page (``base_url||username||password``); never raises."""
    from app.core.egress import egress_client
    from app.integrations.http import parse_compound_token, safe_request
    from app.integrations.providers.qualys import build_qualys_headers, qualys_api_base
    from app.services.branding import get_cached_branding

    result = ScannerRead()
    base_url, username, password = (p.strip() for p in parse_compound_token(token, 3, greedy_last=True))
    if not username or not password:
        result.error = "Qualys: no credentials"
        return result
    api = qualys_api_base(base_url)
    headers = build_qualys_headers(username, password, get_cached_branding().name)
    own = client is None
    http = client or egress_client(timeout=120)
    try:
        if own:
            http = await http.__aenter__()
        hosts: list[dict[str, Any]] = []
        id_min = ""
        for page in range(scans.MAX_PAGES + 1):
            if page == scans.MAX_PAGES:
                result.error = f"Qualys: detections cut at {scans.MAX_PAGES} pages"
                return result
            params: dict[str, Any] = {
                "action": "list",
                "show_results": "1",
                "status": "New,Active,Re-Opened,Fixed",
                "truncation_limit": QUALYS_PAGE,
            }
            if id_min:
                params["id_min"] = id_min
            resp, err = await safe_request(
                http,
                "get",
                f"{api}{_QUALYS_DETECTION}",
                "Qualys",
                "read host detections",
                headers=headers,
                params=params,
            )
            if err or resp is None:
                result.error = err or "Qualys: detection page unread"
                return result
            found, id_min, error = qualys_page(resp.text)
            if error:
                result.error = error
                return result
            hosts.extend(found)
            await scans.page_read(len(hosts))
            if not id_min:
                break
        qids = sorted({str(d.get("qid") or "") for h in hosts for d in h["detections"]} - {""})
        checks: CheckIndex = {}
        for start in range(0, len(qids), scans.KB_BATCH):
            resp, err = await safe_request(
                http,
                "get",
                f"{api}{_QUALYS_KB}",
                "Qualys",
                "read vulnerability definitions",
                headers=headers,
                params={"action": "list", "ids": ",".join(qids[start : start + scans.KB_BATCH]), "details": "Basic"},
            )
            if err or resp is None:
                result.error = err or "Qualys: KnowledgeBase unread"
                return result
            found_checks, error = qualys_checks(resp.text)
            if error:
                result.error = error
                return result
            checks.update(found_checks)
            await scans.page_read(len(hosts))
        missing = [q for q in qids if q not in checks]
        if missing:
            # A QID left out reads as "no CVEs" and would close what its hosts recorded: no partial read.
            result.error = f"Qualys: {len(missing)} KnowledgeBase definition(s) missing"
            return result
        result.findings = qualys_findings(hosts, checks)
        return result
    except Exception as exc:  # reported, never guessed
        logger.warning("Qualys host detection read failed: %s", type(exc).__name__)
        result.error = f"Qualys: {type(exc).__name__}"
        return result
    finally:
        if own:
            await http.__aexit__(None, None, None)


FINDINGS = ScannerReading(read=read_qualys)
