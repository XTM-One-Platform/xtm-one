# SPDX-License-Identifier: Apache-2.0

"""The findings of Qualys VMDR: its host detections and the KnowledgeBase entry of each (#3927, slice 2)."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any

from app.integrations.providers.qualys import client as vmdr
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

#: Hosts asked per detection page (Qualys ``truncation_limit``).
QUALYS_PAGE = 1000
_DETECTION_TAGS = ("QID", "TYPE", "STATUS", "SEVERITY", "RESULTS", "FIRST_FOUND_DATETIME", "LAST_FOUND_DATETIME")


def qualys_page(content: str) -> tuple[list[dict[str, Any]], str, str]:
    """One host detection page (pure): the hosts, the ``id_min`` of the next page (``""`` on the last), an error."""
    root = vmdr.parse_xml(content)
    if root is None:
        return [], "", "Qualys: detection page unreadable"
    code = vmdr.text_of(root.find("RESPONSE"), "CODE")
    if code:
        return [], "", f"Qualys: API error {code}"
    hosts = []
    for host in root.findall(".//HOST_LIST/HOST"):
        hosts.append(
            {
                "id": vmdr.text_of(host, "ID"),
                "ip": vmdr.text_of(host, "IP"),
                "ipv6": vmdr.text_of(host, "IPV6"),
                "dns": vmdr.text_of(host, "DNS"),
                "fqdn": vmdr.text_of(host, "DNS_DATA/FQDN"),
                "netbios": vmdr.text_of(host, "NETBIOS"),
                "detections": [
                    {tag.lower(): vmdr.text_of(det, tag) for tag in _DETECTION_TAGS}
                    for det in host.findall("DETECTION_LIST/DETECTION")
                ],
            }
        )
    id_min = vmdr.next_id_min(root)
    if id_min is None:
        return [], "", "Qualys: next detection page unreadable"
    return hosts, id_min, ""


def qualys_checks(content: str) -> tuple[CheckIndex, str]:
    """The CVEs and title of each QID of one KnowledgeBase answer (pure), and an error.

    A body that is not XML or an API error envelope is an error, never an empty index: an empty index
    would read as "no CVEs" and close the findings already recorded on every listed host.
    """
    root = vmdr.parse_xml(content)
    if root is None:
        return {}, "Qualys: KnowledgeBase answer unreadable"
    code = vmdr.text_of(root.find("RESPONSE"), "CODE")
    if code:
        return {}, f"Qualys: KnowledgeBase API error {code}"
    out: CheckIndex = {}
    for vuln in root.findall(".//VULN_LIST/VULN"):
        qid = vmdr.text_of(vuln, "QID")
        if qid:
            out[qid] = (
                cves_of([vmdr.text_of(c, "ID") for c in vuln.findall("CVE_LIST/CVE")]),
                vmdr.text_of(vuln, "TITLE"),
            )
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
        async for found in vmdr.each_page(
            http,
            api,
            headers,
            vmdr.DETECTIONS,
            action="read host detections",
            params={
                "action": "list",
                "show_results": "1",
                "status": "New,Active,Re-Opened,Fixed",
                "truncation_limit": QUALYS_PAGE,
            },
            read_page=qualys_page,
            max_pages=scans.MAX_PAGES,
            unread="Qualys: detection page unread",
            cut=f"Qualys: detections cut at {scans.MAX_PAGES} pages",
        ):
            hosts.extend(found)
            await scans.page_read(len(hosts))
        qids = sorted({str(d.get("qid") or "") for h in hosts for d in h["detections"]} - {""})
        checks: CheckIndex = {}
        for start in range(0, len(qids), scans.KB_BATCH):
            resp, err = await safe_request(
                http,
                "get",
                f"{api}{vmdr.KNOWLEDGE_BASE}",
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
    except scans.CutReadError as cut:
        result.error = cut.args[0]
        return result
    except Exception as exc:  # reported, never guessed
        logger.warning("Qualys host detection read failed: %s", type(exc).__name__)
        result.error = f"Qualys: {type(exc).__name__}"
        return result
    finally:
        if own:
            await http.__aexit__(None, None, None)


FINDINGS = ScannerReading(read=read_qualys)
