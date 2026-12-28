# SPDX-License-Identifier: Apache-2.0

"""Vulnerability scanners as path 1 CTEM signals: one shared finding model (#3927, slice 2).

A scanner (Tenable, Qualys, Rapid7 InsightVM) reports, per
asset it scanned, the vulnerabilities it found. Each one is normalised to one
:class:`ScannerFinding`: the scanner's asset id, the asset's identity keys
(hostname, FQDN, IPs, MACs), the CVE, the scanner's check id (plugin, QID,
vulnerability key), the installed and fixed versions the scanner wrote in its
own output (never guessed), the first and last seen times and the state.

An open finding is one path 1 signal (``new_vulnerability``, lens ``inside``,
subject the CVE), its key ``<asset id>:<CVE>:<check id>``, recorded through
:func:`ctem_code_findings.record_findings` as the Defender device findings
are. A finding the scanner reports fixed, or no longer reports on an asset it
listed in a complete export, closes its case members. An export that failed or
was cut records and closes nothing. Rules only, no model call; nothing is
written to the scanner.

The scheduled sync (:func:`scheduled_pass`) runs once a day per scanner
provider on the platform's connected integrations, detached from the tick's
pass budget (an export is asynchronous on the scanner's side), with a backoff
after a read that did not complete. It is the ``<provider>:sync`` source of
the signal sources dialog: an administrator who takes it off path 1 stops it.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import re
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem_code_findings import FindingSpec
from app.services.exposure_finding_holds import DeviceActivity, activity_of

logger = logging.getLogger(__name__)

TRIGGER_PATH = "new_vulnerability"
LENS = "inside"
SUBJECT_KIND = "vulnerability"
#: The kind of the scanner sources on the drawer: ``<provider>:sync``.
SOURCE_KIND = "sync"
#: The finding states a scanner reports open; any other state (fixed) closes. Qualys writes ``Re-Opened``.
OPEN_STATES = frozenset({"open", "reopened", "re-opened", "active", "new"})

_CVE = re.compile(r"^CVE-\d{4}-\d{4,}$")
_INSTALLED = re.compile(r"(?im)^\s*installed\s+version\s*:\s*(\S[^\r\n]*)$")
_FIXED = re.compile(r"(?im)^\s*fixed\s+version\s*:\s*(\S[^\r\n]*)$")


@dataclass(frozen=True)
class ScannerFinding:
    """One vulnerability one scanner reports on one asset, in the shape every scanner reader answers."""

    provider: str
    asset_id: str
    cve: str
    check_id: str
    asset_name: str = ""
    identity_keys: tuple[str, ...] = ()
    macs: tuple[str, ...] = ()
    check_name: str = ""
    severity: str = ""
    installed_version: str = ""
    fixed_version: str = ""
    solution: str = ""
    first_seen: str = ""
    last_seen: str = ""
    state: str = "open"

    @property
    def external_id(self) -> str:
        return f"{self.asset_id}:{self.cve}:{self.check_id}"

    @property
    def is_open(self) -> bool:
        return self.state.lower() in OPEN_STATES

    def as_record(self) -> dict[str, Any]:
        """The finding as the mapping :func:`ctem_code_findings.record_findings` reads, its key included."""
        return {**asdict(self), "external_id": self.external_id}


@dataclass
class ScannerRead:
    """What one scanner read answers: open findings per asset id (every asset of a complete read listed)."""

    findings: dict[str, list[ScannerFinding]] = field(default_factory=dict)
    error: str = ""
    #: The cryptographic components the same read states (#3976): certificate, TLS and SSH plugin outputs.
    crypto: list[Any] = field(default_factory=list)
    #: #5219: findings already in the shape of the provider's own :class:`FindingSpec` (Defender), recorded
    #: with the spec :func:`spec_of` names instead of :attr:`findings`, so their keys stay the ones recorded before.
    records: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    #: #5219: the rows the source answered (export rows, findings), said on the source's last run.
    rows: int = 0
    #: #6632: per asset id, its last data, on a source that stops listing the findings of a silent device; ``None``:
    #: the source is not known to, and a finding it no longer lists is fixed.
    activity: dict[str, DeviceActivity] | None = None


def versions_from_output(output: str) -> tuple[str, str]:
    """The installed and fixed versions a scanner check wrote in its output (``Installed version : x``), else ``""``."""
    text = str(output or "")
    installed = _INSTALLED.search(text)
    fixed = _FIXED.search(text)
    return (
        installed.group(1).strip()[:80] if installed else "",
        fixed.group(1).strip()[:80] if fixed else "",
    )


def _cves(values: Any) -> list[str]:
    out = []
    for value in values if isinstance(values, list) else []:
        cve = str(value or "").strip().upper()
        if _CVE.match(cve):
            out.append(cve)
    return list(dict.fromkeys(out))


def _strings(value: Any) -> list[str]:
    items = value if isinstance(value, list) else [value]
    return [str(v).strip() for v in items if str(v or "").strip()]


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
        fqdn = _strings(asset.get("fqdn"))
        name = hostname or (fqdn[0] if fqdn else "") or str(asset.get("netbios_name") or "").strip()
        keys = [hostname, *fqdn, *_strings(asset.get("ipv4")), *_strings(asset.get("ipv6")), asset_id]
        for cve in _cves(plugin.get("cve")):
            finding = ScannerFinding(
                provider="tenable",
                asset_id=asset_id,
                cve=cve,
                check_id=f"plugin-{plugin.get('id')}",
                asset_name=name,
                identity_keys=tuple(dict.fromkeys(k for k in keys if k)),
                macs=tuple(_strings(asset.get("mac_address"))),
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


def scanner_signal_fields(finding: Mapping[str, Any]) -> dict[str, Any] | None:
    """The path 1 signal of one scanner finding (pure), ``None`` when it is not open or has no CVE.

    The subject is the CVE; the evidence names the asset (scanner id, name, identity keys in ``assets``,
    MACs in ``macs``), the scanner's check, and the installed and fixed versions it measured, so the case
    reads a verified running version and an upgrade target the scanner named.
    """
    external_id = str(finding.get("external_id") or "").strip()
    cve = str(finding.get("cve") or "").strip().upper()
    state = str(finding.get("state") or "open").strip().lower()
    if not external_id or not _CVE.match(cve) or state not in OPEN_STATES:
        return None
    provider = str(finding.get("provider") or "scanner")
    evidence: dict[str, Any] = {"event": f"{provider}_scanner_vulnerability", "cve_id": cve}
    facts = {
        k: str(finding.get(k) or "")
        for k in (
            "check_id",
            "check_name",
            "severity",
            "installed_version",
            "fixed_version",
            "solution",
            "first_seen",
            "last_seen",
        )
    }
    evidence.update({k: v for k, v in facts.items() if v and v.lower() != "unknown"})
    macs = _strings(list(finding.get("macs") or []))
    if macs:
        evidence["macs"] = macs
    name = str(finding.get("asset_name") or "").strip()
    assets = [name, *_strings(list(finding.get("identity_keys") or []))]
    evidence["assets"] = list(dict.fromkeys(a for a in assets if a))
    return {"external_id": external_id, "ref": cve, "label": f"{cve} on {name}" if name else cve, "evidence": evidence}


def scanner_spec(provider: str) -> FindingSpec:
    """The :class:`FindingSpec` of one scanner's sync: path 1, lens inside, source ``<provider>:sync``."""
    return FindingSpec(provider, TRIGGER_PATH, LENS, SUBJECT_KIND, scanner_signal_fields, source_kind=SOURCE_KIND)


# ── Tenable reader ──────────────────────────────────────────────────────


def tenable_crypto(rows: list[Mapping[str, Any]]) -> list[Any]:
    """The cryptographic components the export's certificate, TLS and SSH plugin outputs state (pure, #3976)."""
    from app.services.ctem_crypto_inventory import from_tenable, unique

    return unique(
        c for row in rows if str(row.get("state") or "open").strip().lower() in OPEN_STATES for c in from_tenable(row)
    )


#: The Tenable export asked: open, reopened and fixed findings (a fixed one lists its asset so it closes).
_TENABLE_EXPORT = {"num_assets": 500, "filters": {"state": ["open", "reopened", "fixed"]}}
EXPORT_POLLS = 60
EXPORT_POLL_SECONDS = 5.0
#: Chunks read at most per sync: past it the export is cut and records and closes nothing.
MAX_CHUNKS = 200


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
            await _page_read(0)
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
            await _page_read(len(rows))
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


#: Pages read at most per sync for the paged scanners (Qualys, Rapid7): past it the read is cut.
MAX_PAGES = 200
#: Vulnerability definitions asked per knowledge-base read (the CVEs of a check).
KB_BATCH = 200

#: A check's CVEs and title, by the scanner's check id (QID, vulnerability id).
CheckIndex = dict[str, tuple[list[str], str]]


def _finding(
    provider: str,
    asset_id: str,
    cve: str,
    check_id: str,
    *,
    name: str,
    keys: list[str],
    macs: list[str],
    title: str,
    severity: str,
    output: str,
    first_seen: str,
    last_seen: str,
    state: str,
) -> ScannerFinding:
    installed, fixed = versions_from_output(output)
    return ScannerFinding(
        provider=provider,
        asset_id=asset_id,
        cve=cve,
        check_id=check_id,
        asset_name=name,
        identity_keys=tuple(dict.fromkeys(k for k in keys if k)),
        macs=tuple(macs),
        check_name=title[:200],
        severity=severity,
        installed_version=installed,
        fixed_version=fixed,
        first_seen=first_seen,
        last_seen=last_seen,
        state=state,
    )


# ── Qualys reader ───────────────────────────────────────────────────────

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
            out[qid] = (_cves([_text(c, "ID") for c in vuln.findall("CVE_LIST/CVE")]), _text(vuln, "TITLE"))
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
                finding = _finding(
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
        for page in range(MAX_PAGES + 1):
            if page == MAX_PAGES:
                result.error = f"Qualys: detections cut at {MAX_PAGES} pages"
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
            await _page_read(len(hosts))
            if not id_min:
                break
        qids = sorted({str(d.get("qid") or "") for h in hosts for d in h["detections"]} - {""})
        checks: CheckIndex = {}
        for start in range(0, len(qids), KB_BATCH):
            resp, err = await safe_request(
                http,
                "get",
                f"{api}{_QUALYS_KB}",
                "Qualys",
                "read vulnerability definitions",
                headers=headers,
                params={"action": "list", "ids": ",".join(qids[start : start + KB_BATCH]), "details": "Basic"},
            )
            if err or resp is None:
                result.error = err or "Qualys: KnowledgeBase unread"
                return result
            found_checks, error = qualys_checks(resp.text)
            if error:
                result.error = error
                return result
            checks.update(found_checks)
            await _page_read(len(hosts))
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


# ── Rapid7 InsightVM reader ─────────────────────────────────────────────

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
                finding = _finding(
                    "rapid7",
                    asset_id,
                    cve,
                    f"vuln-{vid}",
                    name=host or ip,
                    keys=keys,
                    macs=_strings(asset.get("mac")),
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
        for page in range(MAX_PAGES + 1):
            if page == MAX_PAGES:
                raise _CutReadError(f"Rapid7: {what} cut at {MAX_PAGES} pages")
            params = {"size": RAPID7_PAGE, **extra, **({"cursor": cursor} if cursor else {})}
            resp, err = await safe_request(
                http, "post", f"{api}{path}", "Rapid7", what, headers=headers, params=params, json=body
            )
            if err or resp is None:
                raise _CutReadError(err or f"Rapid7: {what} unread")
            answer = resp.json() or {}
            data = answer.get("data") if isinstance(answer, Mapping) else None
            rows = [r for r in (data if isinstance(data, list) else []) if isinstance(r, Mapping)]
            items.extend(rows)
            await _page_read(len(items))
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
            raise _CutReadError("Rapid7: a vulnerability id cannot be queried")
        checks: CheckIndex = {}
        for start in range(0, len(vids), KB_BATCH):
            batch = ", ".join(f"'{v}'" for v in vids[start : start + KB_BATCH])
            rows = await _pages(
                _RAPID7_VULNS,
                "read vulnerability definitions",
                {"vulnerability": f"vulnerability.vulnKey IN [{batch}]"},
                {},
            )
            for row in rows:
                vid = str(row.get("id") or "").strip()
                if vid:
                    checks[vid] = (_cves(row.get("cves")), str(row.get("title") or ""))
        missing = [v for v in vids if v not in checks]
        if missing:
            raise _CutReadError(f"Rapid7: {len(missing)} vulnerability definition(s) missing")
        result.findings = rapid7_findings(assets, checks)
        return result
    except _CutReadError as cut:
        result.error = str(cut)
        return result
    except Exception as exc:  # reported, never guessed
        logger.warning("Rapid7 InsightVM read failed: %s", type(exc).__name__)
        result.error = f"Rapid7: {type(exc).__name__}"
        return result
    finally:
        if own:
            await http.__aexit__(None, None, None)


class _CutReadError(Exception):
    """A paged read that failed or was cut: it records and closes nothing."""


# ── EDR readers: CrowdStrike Spotlight, SentinelOne (slice 4) ───────────

_SPOTLIGHT = "/spotlight/combined/vulnerabilities/v1"
#: Spotlight vulnerabilities asked per page.
SPOTLIGHT_PAGE = 400
#: Open, reopened and closed records: a closed one lists its host so its CVE closes.
_SPOTLIGHT_FILTER = "status:['open','reopen','closed']"


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _spotlight_installed(apps: Any) -> str:
    """The version Falcon measured: an app's ``product_name_version`` past its normalised name, else ``""``."""
    for app in apps if isinstance(apps, list) else []:
        full = str(_mapping(app).get("product_name_version") or "").strip()
        name = str(_mapping(app).get("product_name_normalized") or "").strip()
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
        cve, host = _mapping(row.get("cve")), _mapping(row.get("host_info"))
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
        entities = [_mapping(e) for e in _mapping(row.get("remediation")).get("entities") or []]
        solution = next((str(e.get("action") or e.get("title") or "") for e in entities if e), "")
        seen = {f.external_id for f in found}
        for cve_id in _cves([cve.get("id")]):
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
    from app.integrations.http import parse_compound_token, safe_request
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
            raise _CutReadError("CrowdStrike: authentication failed")
        headers = {"Authorization": f"Bearer {bearer}", "Accept": "application/json"}
        rows: list[Mapping[str, Any]] = []
        after = ""
        for page in range(MAX_PAGES + 1):
            if page == MAX_PAGES:
                raise _CutReadError(f"CrowdStrike: Spotlight read cut at {MAX_PAGES} pages")
            params: dict[str, Any] = {
                "filter": _SPOTLIGHT_FILTER,
                "limit": SPOTLIGHT_PAGE,
                "facet": ["cve", "host_info", "remediation"],
                **({"after": after} if after else {}),
            }
            resp, err = await safe_request(
                http,
                "get",
                f"{api}{_SPOTLIGHT}",
                "CrowdStrike Falcon",
                "read Spotlight vulnerabilities",
                headers=headers,
                params=params,
            )
            if err or resp is None:
                raise _CutReadError(err or "CrowdStrike: Spotlight vulnerabilities unread")
            body = _mapping(resp.json())
            if body.get("errors"):
                raise _CutReadError("CrowdStrike: Spotlight answered an error")
            page_rows = [r for r in body.get("resources") or [] if isinstance(r, Mapping)]
            rows.extend(page_rows)
            await _page_read(len(rows))
            after = str(_mapping(_mapping(body.get("meta")).get("pagination")).get("after") or "")
            if not after or not page_rows:
                break
        result.findings = spotlight_findings(rows)
        return result
    except _CutReadError as cut:
        result.error = str(cut)
        return result
    except Exception as exc:  # reported, never guessed
        logger.warning("CrowdStrike Spotlight read failed: %s", type(exc).__name__)
        result.error = f"CrowdStrike: {type(exc).__name__}"
        return result
    finally:
        if own:
            await http.__aexit__(None, None, None)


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
            ips.extend(_strings(_mapping(nic).get("inet")))
            macs.extend(_strings(_mapping(nic).get("physical")))
        keys = [name, fqdn, str(agent.get("lastIpToMgmt") or "").strip(), *ips, agent_id]
        app = str(row.get("applicationName") or "").strip()
        found = out[agent_id]
        seen = {f.external_id for f in found}
        for cve_id in _cves([row.get("cveId") or row.get("nvdId")]):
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
        for page in range(MAX_PAGES + 1):
            if page == MAX_PAGES:
                raise _CutReadError(f"SentinelOne: {what} cut at {MAX_PAGES} pages")
            params = {"limit": S1_PAGE, **extra, **({"cursor": cursor} if cursor else {})}
            resp, err = await safe_request(
                http, "get", f"{api}{path}", "SentinelOne", what, headers=headers, params=params
            )
            if err or resp is None:
                raise _CutReadError(err or f"SentinelOne: {what} unread")
            body = _mapping(resp.json())
            if body.get("errors"):
                raise _CutReadError(f"SentinelOne: {what} answered an error")
            data = body.get("data")
            rows = [r for r in (data if isinstance(data, list) else []) if isinstance(r, Mapping)]
            items.extend(rows)
            await _page_read(len(items))
            cursor = str(_mapping(body.get("pagination")).get("nextCursor") or "")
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
    except _CutReadError as cut:
        result.error = str(cut)
        return result
    except Exception as exc:  # reported, never guessed
        logger.warning("SentinelOne application CVE read failed: %s", type(exc).__name__)
        result.error = f"SentinelOne: {type(exc).__name__}"
        return result
    finally:
        if own:
            await http.__aexit__(None, None, None)


# ── Microsoft Defender XDR reader (#5219) ───────────────────────────────

#: Machines asked for identity at most: a device of the export past it is kept with the export's own name.
DEFENDER_MACHINES = 100_000
#: #5380: the distinct CVEs of one Defender read scored with CISA KEV and FIRST EPSS, and the CVEs per EPSS call.
MAX_SCORED_CVES = 5_000
EPSS_BATCH = 100


async def _json(http: Any, url: str) -> Any:
    """The JSON body of a GET on *url*, ``None`` on any failure (#5380; never raises).

    Redirects followed and the platform User-Agent sent per request, as the Vulnerability Intelligence
    reader asks the same feeds, so a CDN redirect or a default-UA refusal never leaves the scores unknown.
    """
    from app.integrations.http import PLATFORM_USER_AGENT

    try:
        resp = await http.get(
            url,
            headers={"Accept": "application/json", "User-Agent": PLATFORM_USER_AGENT},
            follow_redirects=True,
        )
        return resp.json() if getattr(resp, "status_code", 0) == 200 else None
    except Exception as exc:  # a score source that fails leaves the scores unknown, never the read
        logger.info("CVE score read failed: %s", type(exc).__name__)
        return None


async def kev_and_epss(http: Any, cves: Sequence[str]) -> tuple[frozenset[str] | None, dict[str, float]]:
    """#5380: the CVEs in CISA KEV (``None``: catalog unread) and the FIRST EPSS of *cves* (never raises).

    The sources the Vulnerability Intelligence integration reads, so a Defender finding carries the KEV and EPSS
    a GitHub advisory carries; a source that does not answer leaves its scores unknown.
    """
    from urllib.parse import quote

    from app.integrations.providers.vuln_intel import EPSS_BASE, KEV_FEED_URL

    asked = list(dict.fromkeys(c for c in cves if _CVE.match(c)))[:MAX_SCORED_CVES]
    if not asked:
        return None, {}
    feed = await _json(http, KEV_FEED_URL)
    listed = (feed or {}).get("vulnerabilities") if isinstance(feed, dict) else None
    kev = (
        frozenset(str((e or {}).get("cveID") or "").upper() for e in listed if isinstance(e, dict))
        if isinstance(listed, list)
        else None
    )
    epss: dict[str, float] = {}
    for start in range(0, len(asked), EPSS_BATCH):
        body = await _json(http, f"{EPSS_BASE}?cve={quote(','.join(asked[start : start + EPSS_BATCH]))}")
        if not isinstance(body, dict):
            break  # EPSS unreachable: the rest is not asked
        for row in body.get("data") or []:
            row = row if isinstance(row, dict) else {}
            try:
                score = float(str(row.get("epss")))
            except ValueError:
                continue
            if 0 <= score <= 1:
                epss[str(row.get("cve") or "").upper()] = score
    return kev, epss


def with_cve_scores(
    records: dict[str, list[dict[str, Any]]], kev: frozenset[str] | None, epss: Mapping[str, float]
) -> None:
    """#5380: each Defender record gets ``kev`` (when the catalog was read) and ``epss`` (when scored), in place."""
    for items in records.values():
        for record in items:
            cve = str(record.get("cve_id") or "").upper()
            if kev is not None:
                record["kev"] = cve in kev
            if cve in epss:
                record["epss"] = epss[cve]


#: #5403: what a read calls after each page or poll (the rows read so far), set by the sync that runs it.
_ON_PAGE: contextvars.ContextVar[Callable[[int], Awaitable[None]] | None] = contextvars.ContextVar(
    "ctem_scanner_on_page", default=None
)


async def _page_read(rows: int) -> None:
    """#5403: the sync's page hook (its run lease renewed, its run kept moving), when one is set; a failing hook
    never cuts the read. #7158: every reader calls it, so a long export is never shown as interrupted."""
    hook = _ON_PAGE.get()
    if hook is None:
        return
    try:
        await hook(rows)
    except Exception:
        logger.debug("CTEM scanner page hook failed", exc_info=True)


async def read_defender(token: str, *, client: Any = None) -> ScannerRead:
    """The Defender Vulnerability Management export of every device, with no asset sync (#5219); never raises.

    *token* is a Defender for Endpoint bearer (:func:`organization_context_microsoft.mde_token`). The
    ``/machines`` list gives each device its identity keys (Entra device id, hostname, FQDN); every device of
    the export is kept, whether an inventory imported it or not, under the keys the Defender asset sync wrote
    (``<deviceId>:<CVE>:<vendor>/<software>``), so nothing reopens or closes on the switch. A failed or cut
    export records and closes nothing.
    """
    from app.core.egress import egress_client
    from app.services.inventory.connectors import microsoft as mde

    result = ScannerRead()
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    own = client is None
    http = client or egress_client(timeout=120)
    try:
        if own:
            http = await http.__aenter__()
        machines, _cut, err = await mde._paged(
            http, f"{mde.MDE_BASE}/machines", headers, mde.DEFENDER, DEFENDER_MACHINES
        )
        if err:
            result.error = err
            return result
        rows = [mde.defender_machine_row(m) for m in machines]
        identity = {r["external_id"]: r for r in rows if r["external_id"]}
        # #6632: Defender stops listing the vulnerabilities of a device silent for up to 30 days, never the device.
        result.activity = {machine: activity_of(row) for machine, row in identity.items()}
        del machines, rows
        # #5403: the export streamed page by page, each page mapped to findings then dropped: the read holds one
        # raw page and the findings, never the whole raw export beside them (OOM-killed on a 2 GiB worker).
        found: dict[str, dict[str, dict[str, Any]]] = {machine: {} for machine in identity}
        read_rows = 0
        try:
            async for page in mde.each_page(http, mde.VULNERABILITIES_URL, headers, mde.DEFENDER):
                read_rows += len(page)
                if read_rows > mde.MAX_VULNERABILITY_ROWS:
                    result.error = f"{mde.DEFENDER}: vulnerability export cut at {mde.MAX_VULNERABILITY_ROWS} rows"
                    return result
                mde.add_defender_vulnerabilities(found, page, identity, keep_unlisted=True)
                del page
                await _page_read(read_rows)
        except mde.PageError as cut:
            result.error = str(cut)
            return result
        result.rows = read_rows
        result.records = {machine: list(items.values()) for machine, items in found.items()}
        del found
        # #5380: Defender's export gives a CVSS score but no KEV nor EPSS: read once per pass for its CVEs.
        # #5403: the distinct CVE ids only, never a list of every finding's.
        cves = sorted({str(r.get("cve_id") or "") for items in result.records.values() for r in items})
        with_cve_scores(result.records, *await kev_and_epss(http, cves))
        return result
    except Exception as exc:  # reported, never guessed
        logger.warning("Defender vulnerability read failed: %s", type(exc).__name__)
        result.error = f"{mde.DEFENDER}: {type(exc).__name__}"
        return result
    finally:
        if own:
            await http.__aexit__(None, None, None)


Reader = Callable[[str], Awaitable[ScannerRead]]
#: The exchange of a stored credential for the bearer a reader reads with: ``(bearer, reason)``.
TokenExchange = Callable[[str, str], Awaitable[tuple[str | None, str]]]

#: The scanner and EDR readers by provider key, every one on the same finding model.
READERS: dict[str, Reader] = {
    "tenable": read_tenable,
    "qualys": read_qualys,
    "rapid7": read_rapid7,
    "crowdstrike": read_crowdstrike,
    "sentinelone": read_sentinelone,
    "defender": read_defender,
}


def _mde_token(token: str, integration_id: str) -> Awaitable[tuple[str | None, str]]:
    from app.services.inventory.connectors.microsoft import mde_token

    return mde_token(token, integration_id)


#: #5219: the providers whose stored credential is exchanged before the read (Defender: delegated or app).
TOKEN_EXCHANGES: dict[str, TokenExchange] = {"defender": _mde_token}


def spec_of(provider: str) -> FindingSpec:
    """The finding spec a provider's read is recorded with: Defender keeps its own (#3927), else the scanner one."""
    from app.services.ctem_code_findings import DEFENDER_TVM

    return DEFENDER_TVM if provider == "defender" else scanner_spec(provider)


# ── the schedule ────────────────────────────────────────────────────────

CADENCE_HOURS = 24
BACKOFF_SECONDS = 3600
#: #5314: the slot a run holds while it runs (the read, then each routed batch renews it); only a run that ends
#: keeps it for the cadence (or the backoff), so a worker killed mid-run frees it and the read runs again.
RUN_LEASE_SECONDS = 2 * 3600
#: #5314: findings routed per committed batch: memory bounded by the batch, not by the read (~158,000 Defender rows).
ROUTE_BATCH = 1000
_SLOT_KEY = "ctem:scanner-sync:{provider}"
_RUNNING: set[asyncio.Task[Any]] = set()


async def _take_slot(provider: str, seconds: int) -> bool:
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        return bool(await client.set(_SLOT_KEY.format(provider=provider), "1", nx=True, ex=seconds))
    except Exception:  # no Redis: no slot, no run (an export is too costly to run every tick)
        return False


async def _keep_slot(provider: str, seconds: int) -> None:
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        await client.set(_SLOT_KEY.format(provider=provider), "1", ex=seconds)
    except Exception:
        logger.debug("CTEM scanner sync slot not kept: Redis unavailable")


async def sync_provider(db: AsyncSession, provider: str, organization_id: uuid.UUID) -> dict[str, int]:
    """Read every connected integration of *provider* and record its findings; the counts. Commits.

    #5219: each integration's run (started, rows read, written, skipped, error) is kept on its intake row, so
    the Sources row says what the reader did, never "on, 0, no error" when nothing ran.
    """
    from datetime import UTC, datetime

    from app.models.integration import Integration
    from app.services import ctem_code_findings, exposure_finding_inventory, exposure_findings
    from app.services.ctem_signal_sources import excluded_integrations, integration_excluded, platform_connected_ids
    from app.services.integration_tools import _get_token

    counts = {"recorded": 0, "closed": 0, "failed": 0}
    crypto: list[Any] = []
    # #5219 S4: each integration's "Assets from findings" option (match only unless set to create).
    options = await exposure_finding_inventory.modes(db)
    reader = READERS[provider]
    exchange = TOKEN_EXCHANGES.get(provider)
    spec = spec_of(provider)
    connected = await platform_connected_ids(db, (provider,))
    # #2736: an integration taken off ``<provider>:sync`` in the drawer is never exported nor recorded.
    taken_off = await excluded_integrations(db, organization_id)
    # #4642: an integration whose intake is off is never read and keeps nothing.
    intake = await exposure_findings.intake_states(db)
    # #5382: the last run of each integration, read before this pass overwrites it: a cut read is continued.
    previous = await exposure_findings.last_runs(db)
    for integration_id in sorted(connected.get(provider) or set()):
        if integration_excluded(taken_off, provider, SOURCE_KIND, "", integration_id):
            continue
        if not intake.get(str(integration_id).lower(), True):
            continue
        integration = await db.get(Integration, uuid.UUID(integration_id))
        if integration is None:
            continue
        started = datetime.now(UTC).isoformat()
        owner = str(integration.user_id) if integration.user_id else None
        token = await _get_token(db, integration_id, provider, user_id=owner, integ=integration)
        bearer, reason = (str(token).strip(), "") if token else (None, "no credential stored")
        if bearer and exchange is not None:
            bearer, reason = await exchange(bearer, integration_id)
        if not bearer:
            counts["failed"] += 1
            await exposure_findings.record_run(
                db, integration_id, provider, exposure_findings.run_status(started, error=reason or "no token")
            )
            continue
        resume = exposure_findings.resume_point(previous.get(str(integration_id).lower()))
        resume_from = resume.isoformat() if resume is not None else ""
        exported = {"rows": 0}

        async def _page(
            rows: int,
            _iid: str = integration_id,
            _started: str = started,
            _resume: str = resume_from,
            _exported: dict[str, int] = exported,
        ) -> None:
            # A reader counts each of its lists on its own: the run never reads fewer rows than it said.
            _exported["rows"] = max(_exported["rows"], rows)
            # #5403: a long read renews the run lease page by page, so a read that outlives it is never run twice.
            await _keep_slot(provider, RUN_LEASE_SECONDS)
            await exposure_findings.record_run(
                db,
                _iid,
                provider,
                exposure_findings.run_status(
                    _started, read=_exported["rows"], running=True, routed=0, resume_from=_resume
                ),
            )

        # #7158: the run is kept before its export, then at each page: a worker killed in the export leaves it
        # running, never the read before it as the last one, and the cut read it continues is still continued.
        await _page(0)
        hook = _ON_PAGE.set(_page)
        try:
            read = await reader(bearer)
        finally:
            _ON_PAGE.reset(hook)
        if read.error:
            logger.info("CTEM %s scanner sync unread on %s: %s", provider, integration_id, read.error)
            counts["failed"] += 1
            await exposure_findings.record_run(
                db, integration_id, provider, exposure_findings.run_status(started, error=read.error)
            )
            continue
        findings = read.records or {asset: [f.as_record() for f in items] for asset, items in read.findings.items()}
        found = sum(len(items) for items in findings.values())
        progress = {"routed": 0}
        # #5314: the run is on the Sources row before the routing, then after each batch; a worker killed
        # mid-routing leaves it running, and the row shows "reader interrupted" once it stops moving.
        await exposure_findings.record_run(
            db,
            integration_id,
            provider,
            exposure_findings.run_status(
                started, read=read.rows or found, written=0, running=True, routed=0, resume_from=resume_from
            ),
        )

        async def _batch(
            routed: int,
            _iid: str = integration_id,
            _started: str = started,
            _found: int = found,
            _rows: int = read.rows,
            _resume: str = resume_from,
            _progress: dict[str, int] = progress,
        ) -> None:
            _progress["routed"] = routed
            await _keep_slot(provider, RUN_LEASE_SECONDS)
            await exposure_findings.record_run(
                db,
                _iid,
                provider,
                exposure_findings.run_status(
                    _started, read=_rows or _found, running=True, routed=routed, resume_from=_resume
                ),
            )

        done = await ctem_code_findings.record_findings(
            db,
            findings,
            organization_id=organization_id,
            spec=spec,
            integration_id=integration_id,
            # #5136, #5219: the layer is kept once read, committed apart from the routing; its counts are the run's.
            layer_committed=True,
            # #5314: routed and committed by batches; the gone findings close only once all were routed.
            batch_size=ROUTE_BATCH,
            on_batch=_batch,
            # #5382: a read cut mid-routing is continued: the findings it routed are not routed again.
            resume_after=resume,
            # #5403: written to the layer and routed chunk by chunk, each chunk's findings released once routed.
            consume=True,
            activity=read.activity,
        )
        del findings
        if done.get("error"):
            # #5314: the batches committed are kept; the batch cut by the error is routed again after the backoff.
            await db.rollback()
            counts["failed"] += 1
        else:
            await db.commit()
        counts["recorded"] += done["recorded"]
        counts["closed"] += done["closed"]
        crypto.extend(read.crypto or [])
        # #5219 S4: the findings kept, then matched on the inventory (and assets created per the option).
        reconciled = await exposure_finding_inventory.reconcile(
            db,
            organization_id,
            provider,
            integration_id,
            mode=options.get(str(integration_id).lower(), exposure_finding_inventory.MATCH_ONLY),
        )
        await exposure_findings.record_run(
            db,
            integration_id,
            provider,
            exposure_findings.run_status(
                started,
                read=read.rows or found,
                written=int(done.get("layer_written", found)),
                skipped=int(done.get("layer_skipped", 0)),
                error=str(done.get("error") or done.get("layer_error") or reconciled.error),
                reconciled=reconciled.as_run(),
                # #5382: a run that ends on an error keeps what its batches routed, and is continued from its start.
                routed=done.get("routed", progress["routed"] if done.get("error") else None),
                resume_from=_continued_from(bool(done.get("error")), resume_from, started, progress["routed"]),
            ),
        )
    # One store per pass, every integration's components together: with every integration read the
    # source's refs no longer reported (or on an integration taken off) are cleared; with one unread,
    # the refs it carried are kept and only the refs read are replaced. A provider whose cryptography
    # the crypto sync reads (CrowdStrike) is never stored here: an empty store would clear it.
    from app.services.ctem_crypto_sync import READERS as CRYPTO_READERS

    if provider not in CRYPTO_READERS:
        await _store_crypto(db, provider, organization_id, crypto, complete=counts["failed"] == 0)
    return counts


def _continued_from(failed: bool, resume_from: str, started: str, routed: int) -> str:
    """#5382: the start the next read continues from, kept on a run that failed after it routed something (pure).

    A completed run continues nothing. A failed run keeps the start of the read it was continuing, else its own
    start once a batch was committed; a run that failed before any batch is read and routed whole again.
    """
    if not failed:
        return ""
    return resume_from or (started if routed else "")


async def _store_crypto(
    db: AsyncSession, provider: str, organization_id: uuid.UUID, components: list[Any], *, complete: bool
) -> None:
    """Store the cryptographic inventory read in a pass (#3976); a failure leaves the findings recorded."""
    from app.services import ctem_crypto_store

    try:
        stored = await ctem_crypto_store.store_inventory(db, organization_id, provider, components, complete=complete)
        await db.commit()
        logger.info("CTEM %s crypto inventory: %s", provider, stored)
    except Exception:
        await db.rollback()
        logger.warning("CTEM %s crypto inventory not stored", provider, exc_info=True)


async def source_off(provider: str) -> bool:
    """Whether ``<provider>:sync`` is excluded from path 1: then no slot is taken and Tenable is not read.

    The exclusion map is the one the recorders trust (30 s cache, else the primary organization's profile).
    """
    from app.core.database import async_session
    from app.services.ctem_signal_sources import cached_exclusions, excluded_sources, is_excluded, remember_exclusions
    from app.services.organizations import get_primary

    cached = cached_exclusions()
    if cached is None:
        async with async_session() as db:
            primary = await get_primary(db)
            if primary is None:
                return True
            excluded = await excluded_sources(db, primary.id)
        remember_exclusions(primary.id, excluded)
    else:
        excluded = cached[1]
    return is_excluded(excluded, TRIGGER_PATH, provider, SOURCE_KIND)


async def _run(provider: str) -> None:
    from app.core.database import async_session
    from app.core.gc_policy import long_job
    from app.services.organizations import get_primary

    try:
        with long_job():
            async with async_session() as db:
                primary = await get_primary(db)
                if primary is None:
                    return
                counts = await sync_provider(db, provider, primary.id)
        # #5314: the slot was a lease while the run ran; only a run that ended keeps it for the cadence.
        await _keep_slot(provider, BACKOFF_SECONDS if counts["failed"] else CADENCE_HOURS * 3600)
        logger.info("CTEM %s scanner sync: %s", provider, counts)
    except Exception:
        await _keep_slot(provider, BACKOFF_SECONDS)
        logger.warning("CTEM %s scanner sync failed", provider, exc_info=True)


async def scheduled_pass(_deadline: float = 0.0) -> list[str]:
    """Start, detached, the sync of each scanner provider whose daily slot is free; the providers started."""
    from app.core.config import settings

    if settings.is_copilot_like:
        return []
    started = []
    for provider in READERS:
        if any(t.get_name() == f"ctem-scanner-sync:{provider}" and not t.done() for t in _RUNNING):
            continue
        if await source_off(provider):
            from app.services.exposure_findings import source_in_demand

            # #4642: demand-driven: a source off path 1 is still read when a destination asks for it.
            if not source_in_demand(f"{provider}:{SOURCE_KIND}", routed=False):
                continue
        # #5314: a lease, not the 24 h slot: a run killed before it ends frees it and the provider is read again.
        if not await _take_slot(provider, RUN_LEASE_SECONDS):
            continue
        task = asyncio.create_task(_run(provider), name=f"ctem-scanner-sync:{provider}")
        _RUNNING.add(task)
        task.add_done_callback(_RUNNING.discard)
        started.append(provider)
    return started
