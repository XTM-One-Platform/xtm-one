# SPDX-License-Identifier: Apache-2.0

"""Vulnerability scanners as path 1 CTEM signals: one shared finding model (#3927, slice 2).

A scanner (Tenable, Qualys, Rapid7 InsightVM) reports, per
asset it scanned, the vulnerabilities it found. Each one is normalised to one
:class:`~app.services.ctem.sources.scanner_findings.ScannerFinding`: the scanner's asset id, the asset's identity keys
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

import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.providers.crowdstrike.findings import read_crowdstrike
from app.integrations.providers.defender.findings import exchange_token, read_defender
from app.integrations.providers.qualys.findings import read_qualys
from app.integrations.providers.rapid7.findings import read_rapid7
from app.integrations.providers.sentinelone.findings import read_sentinelone
from app.integrations.providers.tenable.findings import read_tenable
from app.services.ctem.sources import schedule
from app.services.ctem.sources.scanner_findings import CVE_ID, ON_PAGE, OPEN_STATES, ScannerRead, strings
from app.services.ctem_code_findings import FindingSpec

logger = logging.getLogger(__name__)

TRIGGER_PATH = "new_vulnerability"
LENS = "inside"
SUBJECT_KIND = "vulnerability"
#: The kind of the scanner sources on the drawer: ``<provider>:sync``.
SOURCE_KIND = "sync"


def scanner_signal_fields(finding: Mapping[str, Any]) -> dict[str, Any] | None:
    """The path 1 signal of one scanner finding (pure), ``None`` when it is not open or has no CVE.

    The subject is the CVE; the evidence names the asset (scanner id, name, identity keys in ``assets``,
    MACs in ``macs``), the scanner's check, and the installed and fixed versions it measured, so the case
    reads a verified running version and an upgrade target the scanner named.
    """
    external_id = str(finding.get("external_id") or "").strip()
    cve = str(finding.get("cve") or "").strip().upper()
    state = str(finding.get("state") or "open").strip().lower()
    if not external_id or not CVE_ID.match(cve) or state not in OPEN_STATES:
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
    macs = strings(list(finding.get("macs") or []))
    if macs:
        evidence["macs"] = macs
    name = str(finding.get("asset_name") or "").strip()
    assets = [name, *strings(list(finding.get("identity_keys") or []))]
    evidence["assets"] = list(dict.fromkeys(a for a in assets if a))
    return {"external_id": external_id, "ref": cve, "label": f"{cve} on {name}" if name else cve, "evidence": evidence}


def scanner_spec(provider: str) -> FindingSpec:
    """The :class:`FindingSpec` of one scanner's sync: path 1, lens inside, source ``<provider>:sync``."""
    return FindingSpec(provider, TRIGGER_PATH, LENS, SUBJECT_KIND, scanner_signal_fields, source_kind=SOURCE_KIND)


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

#: #5219: the providers whose stored credential is exchanged before the read (Defender: delegated or app).
TOKEN_EXCHANGES: dict[str, TokenExchange] = {"defender": exchange_token}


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
            await schedule.keep_slot(_SLOT_KEY.format(provider=provider), RUN_LEASE_SECONDS)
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
        hook = ON_PAGE.set(_page)
        try:
            read = await reader(bearer)
        finally:
            ON_PAGE.reset(hook)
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
            await schedule.keep_slot(_SLOT_KEY.format(provider=provider), RUN_LEASE_SECONDS)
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


def schedule_of(provider: str) -> schedule.ScheduledRead:
    """The daily sync of *provider*: under a lease while it runs (#5314), read on demand with path 1 off (#4642)."""
    return schedule.ScheduledRead(
        label=f"{provider} scanner",
        provider=provider,
        paths=(TRIGGER_PATH,),
        slot=_SLOT_KEY.format(provider=provider),
        task=f"ctem-scanner-sync:{provider}",
        cadence=CADENCE_HOURS * 3600,
        backoff=BACKOFF_SECONDS,
        lease=RUN_LEASE_SECONDS,
        on_demand=True,
        long_job=True,
        run=lambda db, organization_id, _paths: sync_provider(db, provider, organization_id),
    )


async def scheduled_pass(_deadline: float = 0.0) -> list[str]:
    """Start, detached, the sync of each scanner provider whose daily slot is free; the providers started."""
    return [provider for provider in READERS if await schedule.start(schedule_of(provider))]
