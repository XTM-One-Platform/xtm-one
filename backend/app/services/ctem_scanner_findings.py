# SPDX-License-Identifier: Apache-2.0

"""Vulnerability scanners as path 1 CTEM signals: one shared finding model (#3927, slice 2).

A scanner (Tenable first; Qualys and Rapid7 on the same model) reports, per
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
import logging
import re
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem_code_findings import FindingSpec

logger = logging.getLogger(__name__)

TRIGGER_PATH = "new_vulnerability"
LENS = "inside"
SUBJECT_KIND = "vulnerability"
#: The kind of the scanner sources on the drawer: ``<provider>:sync``.
SOURCE_KIND = "sync"
#: The finding states a scanner reports open; any other state (fixed) closes.
OPEN_STATES = frozenset({"open", "reopened", "active", "new"})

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


Reader = Callable[[str], Awaitable[ScannerRead]]

#: The scanner readers by provider key; Qualys and Rapid7 join on the same model.
READERS: dict[str, Reader] = {"tenable": read_tenable}


# ── the schedule ────────────────────────────────────────────────────────

CADENCE_HOURS = 24
BACKOFF_SECONDS = 3600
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
    """Read every connected integration of *provider* and record its findings; the counts. Commits."""
    from app.models.integration import Integration
    from app.services import ctem_code_findings
    from app.services.ctem_signal_sources import excluded_integrations, integration_excluded, platform_connected_ids
    from app.services.integration_tools import _get_token

    counts = {"recorded": 0, "closed": 0, "failed": 0}
    crypto: list[Any] = []
    reader = READERS[provider]
    connected = await platform_connected_ids(db, (provider,))
    # #2736: an integration taken off ``<provider>:sync`` in the drawer is never exported nor recorded.
    taken_off = await excluded_integrations(db, organization_id)
    for integration_id in sorted(connected.get(provider) or set()):
        if integration_excluded(taken_off, provider, SOURCE_KIND, "", integration_id):
            continue
        integration = await db.get(Integration, uuid.UUID(integration_id))
        if integration is None:
            continue
        owner = str(integration.user_id) if integration.user_id else None
        token = await _get_token(db, integration_id, provider, user_id=owner, integ=integration)
        if not token:
            counts["failed"] += 1
            continue
        read = await reader(str(token).strip())
        if read.error:
            logger.info("CTEM %s scanner sync unread on %s: %s", provider, integration_id, read.error)
            counts["failed"] += 1
            continue
        findings = {asset: [f.as_record() for f in items] for asset, items in read.findings.items()}
        done = await ctem_code_findings.record_findings(
            db, findings, organization_id=organization_id, spec=scanner_spec(provider)
        )
        await db.commit()
        counts["recorded"] += done["recorded"]
        counts["closed"] += done["closed"]
        crypto.extend(read.crypto or [])
    # One store per pass, every integration's components together: with every integration read the
    # source's refs no longer reported (or on an integration taken off) are cleared; with one unread,
    # the refs it carried are kept and only the refs read are replaced.
    await _store_crypto(db, provider, organization_id, crypto, complete=counts["failed"] == 0)
    return counts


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
    from app.services.organizations import get_primary

    try:
        async with async_session() as db:
            primary = await get_primary(db)
            if primary is None:
                return
            counts = await sync_provider(db, provider, primary.id)
        if counts["failed"]:
            await _keep_slot(provider, BACKOFF_SECONDS)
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
            continue
        if not await _take_slot(provider, CADENCE_HOURS * 3600):
            continue
        task = asyncio.create_task(_run(provider), name=f"ctem-scanner-sync:{provider}")
        _RUNNING.add(task)
        task.add_done_callback(_RUNNING.discard)
        started.append(provider)
    return started
