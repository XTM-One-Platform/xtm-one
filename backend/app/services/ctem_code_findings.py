# SPDX-License-Identifier: Apache-2.0

"""Vulnerabilities an asset sync reads as CTEM signals: GitLab dependencies (#1331, slice 3), Defender devices (#3927).

The GitLab asset source reads each project's dependency list
(``organization_context_code``); GitLab lists the vulnerabilities of each
dependency there when the token may read the project's security dashboard.
After a sync saved, each one is recorded once through the one CTEM intake as a
path 3 signal (``code_flaw``, lens ``inside``, subject ``code``) on the
repository asset, as a GitHub Dependabot alert is (slice 2): its evidence
names the package, version, PURL, manifest, severity and link, and writes the
repository's name, id and identity key (``<host>:repository:<id>``) to
``evidence.assets`` so the scope gate resolves it to the repository.

A vulnerability the project no longer lists (fixed or dismissed in GitLab)
closes its case members, as Dependabot's ``fixed`` does, but only for a
project whose dependency list was read whole in this run, and only when that
list no longer holds the package at the version the finding was recorded on
(#4207): a package still pinned there keeps its members open and records a
``source_contradiction`` event on the case. Rules only, no model call; nothing
is written to GitLab.

The Defender asset sync (``organization_context_microsoft``, #3927) reads the
Defender Vulnerability Management export with the devices: each CVE on a
device is a path 1 signal (``new_vulnerability``, lens ``inside``, subject the
CVE) with the device in ``evidence.assets`` and the version Defender measured
in ``installed_version``; a CVE a device read whole no longer lists closes its
case members once the device sent newer data (#6632). It is the ``defender:sync``
source of the signal sources dialog: an administrator who takes it off the path
stops it. Nothing is written to Defender.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from collections.abc import Awaitable, Callable, Collection, Mapping, MutableMapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.exposure_finding_holds import DeviceActivity
from app.services.inventory.connectors.code import CODE_SCANNING, DEPENDABOT, SECRET_SCANNING, alert_scope

logger = logging.getLogger(__name__)

PROVIDER = "gitlab"
TRIGGER_PATH = "code_flaw"
LENS = "inside"
SUBJECT_KIND = "code"


@dataclass(frozen=True)
class FindingSpec:
    """How a sync's findings become signals: the provider, path, lens, subject kind and the pure reading of one.

    ``source_kind`` names the signal source (``ctem_signal_sources.PATH_SOURCES``) whose exclusion on the
    path stops the recording; empty for a source the signal sources dialog does not list (GitLab).
    """

    provider: str
    trigger_path: str
    lens: str
    subject_kind: str
    fields: Callable[[Mapping[str, Any]], dict[str, Any] | None]
    source_kind: str = ""
    #: #5173: the read feeds the findings layer only; the source's deliveries own its signals.
    layer_only: bool = False
    #: #6849: the asset a finding is about, for a read whose groups are the findings themselves (``<id>:1`` alone in
    #: the group ``<id>``, so one never closes another). The findings layer then files each under that asset, never
    #: under its group; a finding that names none is not written there. ``None``: the group is the asset.
    asset_of: Callable[[Mapping[str, Any]], str] | None = None
    #: #6860: the ``name`` of the signal source, when its provider has several of one kind on the path.
    source_name: str = ""
    #: #6860: the alert lists of the read this spec takes; empty for a source read as one list.
    lists: tuple[str, ...] = ()
    #: #6860: the findings one commit of the routing holds; ``0``: one transaction.
    batch_size: int = 0


def signal_fields(finding: Mapping[str, Any]) -> dict[str, Any] | None:
    """The signal of one GitLab dependency finding, ``None`` without its key (pure)."""
    external_id = str(finding.get("external_id") or "").strip()
    if not external_id:
        return None
    package = str(finding.get("package") or "").strip()
    repository = str(finding.get("repository") or "").strip()
    evidence: dict[str, Any] = {"event": "gitlab_dependency_vulnerability"}
    facts = {
        "affected_package": package,
        "installed_version": str(finding.get("version") or ""),
        "purl": str(finding.get("purl") or ""),
        "manifest_path": str(finding.get("manifest_path") or ""),
        "severity": str(finding.get("severity") or ""),
        "summary": str(finding.get("name") or "")[:300],
        "repository": repository,
        "finding_url": str(finding.get("url") or ""),
    }
    evidence.update({k: v for k, v in facts.items() if v and v != "unknown"})
    assets = [repository, str(finding.get("repository_id") or ""), str(finding.get("identity_key") or "")]
    evidence["assets"] = list(dict.fromkeys(a for a in assets if a))
    ref = package or repository or f"gitlab finding {external_id}"
    return {"external_id": external_id, "ref": ref, "label": ref, "evidence": evidence}


#: The GitLab dependency findings of a GitLab asset sync.
GITLAB = FindingSpec(PROVIDER, TRIGGER_PATH, LENS, SUBJECT_KIND, signal_fields)


def defender_signal_fields(finding: Mapping[str, Any]) -> dict[str, Any] | None:
    """The path 1 signal of one Defender vulnerability on one device (#3927, pure), ``None`` without its key.

    The subject is the CVE; the evidence names the device (its Defender id, name and identity keys in
    ``assets``), the software and the version Defender measured (``installed_version``, which the cases
    read as the running version, so a workstation case reads a verified version, never an inferred one).
    """
    external_id = str(finding.get("external_id") or "").strip()
    cve = str(finding.get("cve_id") or "").strip().upper()
    if not external_id or not cve:
        return None
    product = str(finding.get("product") or "").strip()
    device = str(finding.get("device_name") or "").strip()
    evidence: dict[str, Any] = {"event": "defender_device_vulnerability", "cve_id": cve}
    facts = {
        "vendor": str(finding.get("vendor") or ""),
        "installed_version": str(finding.get("version") or ""),
        "severity": str(finding.get("severity") or ""),
        "exploitability": str(finding.get("exploitability") or ""),
        "recommended_update": str(finding.get("recommended_update") or ""),
        # #5380: a KB id or a version only; Defender's advisory text stays in recommended_update.
        "fixed_version": str(finding.get("fixed_version") or ""),
        "first_seen": str(finding.get("first_seen") or ""),
    }
    evidence.update({k: v for k, v in facts.items() if v and v.lower() != "unknown"})
    # #5380: the export's CVSS and update flag, and the KEV and EPSS the reader added for the CVE.
    for key in ("fix_available", "kev"):
        if isinstance(finding.get(key), bool):
            evidence[key] = finding[key]
    for key in ("cvss", "epss"):
        value = finding.get(key)
        if isinstance(value, int | float) and not isinstance(value, bool):
            evidence[key] = float(value)
    if product:
        evidence["software"] = [product]
    assets = [device, str(finding.get("device_id") or ""), *(str(k) for k in finding.get("identity_keys") or [])]
    evidence["assets"] = list(dict.fromkeys(a for a in assets if a))
    return {
        "external_id": external_id,
        "ref": cve,
        "label": f"{cve} on {device}" if device else cve,
        "evidence": evidence,
    }


#: The Microsoft Defender XDR vulnerability findings of a Defender asset sync (#3927): path 1, lens inside;
#: stored and shown under the integration key ``defender`` (#5629), never a TVM name.
DEFENDER_TVM = FindingSpec(
    "defender", "new_vulnerability", "inside", "vulnerability", defender_signal_fields, source_kind="sync"
)


def github_signal_fields(finding: Mapping[str, Any]) -> dict[str, Any] | None:
    """#5173: one open GitHub alert the asset sync read (``{kind, alert, repository}``), mapped by the webhook
    listener's own builders, so a synced alert and a delivered one are the same finding (pure)."""
    from app.integrations.providers.github import deliveries
    from app.services import ctem_signal_listeners as listeners

    payload = {"action": "open", "alert": finding.get("alert") or {}, "repository": finding.get("repository") or {}}
    kind = finding.get("kind")
    if kind == CODE_SCANNING:
        return deliveries.code_scanning_signal(payload)
    if kind == SECRET_SCANNING:
        return deliveries.secret_scanning_signal(payload)
    if kind == DEPENDABOT:
        row = next(r for r in listeners.LISTENERS if r.provider == "github" and r.trigger_path == TRIGGER_PATH)
        return deliveries.dependabot_signal(row, payload)
    raise ValueError(f"unknown GitHub alert kind: {kind!r}")


#: The open Dependabot and code scanning alerts of a GitHub asset sync (#5173): the layer only.
GITHUB = FindingSpec(
    "github",
    TRIGGER_PATH,
    LENS,
    SUBJECT_KIND,
    github_signal_fields,
    source_kind="sync",
    layer_only=True,
    lists=(DEPENDABOT, CODE_SCANNING),
)
#: #6860: the open secret scanning alerts, recorded as their webhook deliveries are: the same source, path and lens,
#: so its switch stops both, an alert older than the webhook opens its case and a delivered one no second.
GITHUB_SECRETS = FindingSpec(
    "github",
    "credential_leak",
    "world",
    SUBJECT_KIND,
    github_signal_fields,
    source_kind="listener",
    source_name=SECRET_SCANNING,
    lists=(SECRET_SCANNING,),
    batch_size=100,
)


def spec_of(source: str) -> FindingSpec:
    """The finding spec of a findings reader *source* (GitLab by default)."""
    return {"defender": DEFENDER_TVM, "github": GITHUB}.get(source, GITLAB)


def specs_of(source: str) -> tuple[FindingSpec, ...]:
    """#6860: every spec the read of *source* is recorded under, one record each."""
    return (GITHUB, GITHUB_SECRETS) if source == "github" else (spec_of(source),)


def of_spec(read: Any, spec: FindingSpec) -> tuple[dict[str, list[dict[str, Any]]], Callable[[str], bool] | None]:
    """#6860: the findings of *read* (a ``CodeFindingsRead``) *spec* takes, and which source ids they speak of (pure).

    A repository is there only when one of the spec's lists was read whole on it, and an id the predicate refuses is
    from a list that was not: it is never closed by this read. ``None``: the read is one list, it speaks of all.
    """
    if not spec.lists:
        return read.findings, None
    findings: dict[str, list[dict[str, Any]]] = {}
    covered: set[str] = set()
    for repository, scopes in read.scopes.items():
        mine = {scope for scope in scopes if scope.rpartition(":")[2] in spec.lists}
        if mine:
            covered |= mine
            findings[repository] = [f for f in read.findings.get(repository) or [] if f["kind"] in spec.lists]
    return findings, lambda external_id: alert_scope(external_id) in covered


def gone_ids(stored: set[str], current: set[str], read_projects: set[str]) -> set[str]:
    """Stored finding keys of a project (or device) read whole in this run that it no longer lists (pure)."""
    return {key for key in stored - current if key.split(":", 1)[0] in read_projects}


async def _stored_ids(db: AsyncSession, organization_id: uuid.UUID, projects: set[str], provider: str) -> set[str]:
    if not projects:
        return set()
    ids = await _ids_in_a_case(db, organization_id, provider)
    return {key for key in ids if key.split(":", 1)[0] in projects}


async def _ids_in_a_case(db: AsyncSession, organization_id: uuid.UUID, provider: str) -> set[str]:
    """The source ids of the signals of *provider* that are in a case."""
    from app.models.ctem_signal import CtemSignal

    rows = await db.execute(
        select(CtemSignal.source_external_id).where(
            CtemSignal.organization_id == organization_id,
            CtemSignal.source_provider == provider,
            CtemSignal.case_id.is_not(None),
        )
    )
    return {key for key in rows.scalars().all() if key}


def _publish_after_commit(db: AsyncSession, pending: Any) -> None:
    """Raise the case events and live frames once the caller's commit lands."""
    from sqlalchemy import event

    from app.services import ctem_case_loop

    def _after_commit(_session: Any) -> None:
        try:
            asyncio.get_running_loop().create_task(ctem_case_loop.publish_pending(pending))
        except RuntimeError:  # no loop: the scheduled sweep raises them
            logger.debug("CTEM sync finding events left to the sweep")

    event.listen(db.sync_session, "after_commit", _after_commit, once=True)


async def _commit_batch(
    db: AsyncSession,
    organization_id: uuid.UUID,
    provider: str,
    layer_keys: Mapping[str, str],
    routed_ids: list[str],
    pending: Any,
) -> Any:
    """Commit one routed batch (#5314): its layer rows stamped used, its case events raised, the session released.

    Returns the fresh :class:`PendingEvents` the next batch collects into. The identity map is emptied after the
    commit, so a read of 150,000 findings holds at most one batch of signals in memory, never the whole read.
    """
    from app.services import ctem_case_loop, exposure_findings

    await exposure_findings.mark_used(
        db,
        organization_id=organization_id,
        provider=provider,
        finding_keys=(layer_keys[i] for i in routed_ids if i in layer_keys),
    )
    _publish_after_commit(db, pending)
    await db.commit()
    db.expunge_all()
    return ctem_case_loop.PendingEvents()


async def _routed_since(db: AsyncSession, organization_id: uuid.UUID, provider: str, since: datetime) -> set[str]:
    """#5382: the finding keys a sync of *provider* already routed since *since* (their signal seen at or after it).

    A read cut mid-routing (a rollout, a worker taken back) committed its first batches: each of their signals moved
    ``last_seen_at`` to that read. The next read skips them, so a cut read continues instead of restarting.
    """
    from app.models.ctem_signal import CtemSignal
    from app.services.ctem_signals import SYSTEM_ACTOR

    rows = await db.execute(
        select(CtemSignal.source_external_id).where(
            CtemSignal.organization_id == organization_id,
            CtemSignal.source_provider == provider,
            CtemSignal.recorded_by == SYSTEM_ACTOR,
            CtemSignal.last_seen_at >= since,
        )
    )
    return {key for key in rows.scalars().all() if key}


def _bulk_gate(enabled: bool) -> contextlib.AbstractContextManager[Any]:
    """#5382: a large read's record-time gate, as the signal inbox runs it (#4152, #4280): the organization's reads
    shared across the batches, and no OpenCTI read per finding (a new CVE signal is decided by ``drain_new``)."""
    if not enabled:
        return contextlib.nullcontext()
    from app.services.ctem_scope_gate_store import local_record_time_gate, shared_reads

    stack = contextlib.ExitStack()
    stack.enter_context(shared_reads())
    stack.enter_context(local_record_time_gate())
    return stack


async def _still_pinned(
    db: AsyncSession, organization_id: uuid.UUID, provider: str, key: str, rows: list[dict[str, Any]]
) -> tuple[str, dict[str, Any]] | None:
    """``(reason, facts)`` when the dependency list still pins the package of the gone finding *key* (#4207)."""
    from app.models.ctem_signal import CtemSignal
    from app.services.ctem.sources.packages import still_listed

    evidence = (
        await db.execute(
            select(CtemSignal.evidence)
            .where(
                CtemSignal.organization_id == organization_id,
                CtemSignal.source_provider == provider,
                CtemSignal.source_external_id == key,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    evidence = evidence if isinstance(evidence, dict) else {}
    version = still_listed(evidence, rows)
    if version is None:
        return None
    package = str(evidence.get("affected_package") or "")
    manifest = str(evidence.get("manifest_path") or "the dependency list")
    facts = {"finding": key, "package": package, "pinned": version, "manifest": manifest}
    return f"GitLab no longer lists {key} but {manifest} still pins {package} {version}"[:300], facts


#: #5403: findings one layer write and its routing hold at once. A read is written to the layer, routed and released
#: chunk by chunk (each asset whole), so its peak is the layer rows of one chunk, never those of the whole read: the
#: rows of a ~150,000-finding Defender read built in one pass OOM-killed a 2 GiB worker on builds carrying #5421.
LAYER_CHUNK = 10_000


def asset_chunks(findings: Mapping[str, list[dict[str, Any]]], size: int = LAYER_CHUNK) -> list[list[str]]:
    """#5403: the asset keys of *findings* in chunks of at most *size* findings, each asset whole (pure).

    An asset holding more than *size* findings is a chunk of its own: an asset's findings are written, and its
    gone ones closed, from one read of it.
    """
    chunks: list[list[str]] = []
    chunk: list[str] = []
    held = 0
    for asset, items in findings.items():
        if chunk and held + len(items) > size:
            chunks.append(chunk)
            chunk, held = [], 0
        chunk.append(asset)
        held += len(items)
    if chunk:
        chunks.append(chunk)
    return chunks


async def _by_asset(
    db: AsyncSession,
    chunk: Mapping[str, list[dict[str, Any]]],
    *,
    organization_id: uuid.UUID,
    spec: FindingSpec,
    integration_id: str | None,
) -> dict[str, list[dict[str, Any]]]:
    """#6849: *chunk*, whose groups are findings, by the asset each finding names (``FindingSpec.asset_of``).

    The rows of the findings the source proved gone (an empty group) are marked fixed here, with those an earlier
    read filed under another name of the asset: the write that follows only adds.
    """
    from app.models.exposure_finding import ExposureFinding as F
    from app.services import exposure_finding_issues, exposure_findings

    by_asset: dict[str, list[dict[str, Any]]] = {}
    named: dict[str, str] = {}
    for items in chunk.values():
        for finding in items:
            if spec.asset_of is not None and (asset := spec.asset_of(finding).strip()):
                by_asset.setdefault(asset, []).append(finding)
                named[str(finding["external_id"])] = asset
    ended = {f"{group}:1" for group, items in chunk.items() if not items}
    if named:
        stored = await db.execute(
            select(F.asset_key, F.external_id, F.other_issues).where(
                F.organization_id == organization_id,
                F.source_provider == exposure_findings.provider_key(spec.provider),
                F.integration_id == str(integration_id or "").lower()[:64],
                F.state == "open",
                exposure_finding_issues.names_issue(named),
            )
        )
        for row in stored.all():
            ended |= {i for i in exposure_finding_issues.issue_ids(row) if named.get(i, row.asset_key) != row.asset_key}
    if ended:
        await exposure_findings.mark_fixed_at_source(
            db, organization_id=organization_id, provider=spec.provider, external_ids=sorted(ended)
        )
    return by_asset


async def _write_layer(
    db: AsyncSession,
    chunk: Mapping[str, list[dict[str, Any]]],
    *,
    organization_id: uuid.UUID,
    spec: FindingSpec,
    integration_id: str | None,
    layer_committed: bool,
    totals: dict[str, Any],
    activity: Mapping[str, DeviceActivity] | None = None,
    settled: Mapping[str, Collection[str]] | None = None,
    covers: Callable[[str], bool] | None = None,
) -> dict[str, str]:
    """#5403: one chunk of a read written to the findings layer (#4642); each external id's finding key.

    *totals* carries the read's running counts (``written``, ``skipped``, ``errors``, ``error``): the cap of one
    read (``exposure_findings.MAX_FINDINGS_PER_READ``) counts every chunk before, and once a finding was skipped no
    later chunk closes a gone finding, as a read written in one pass did.
    """
    from app.services import exposure_finding_assets, exposure_findings

    if spec.asset_of is not None:
        chunk = await _by_asset(db, chunk, organization_id=organization_id, spec=spec, integration_id=integration_id)
    rows, keys = exposure_findings.rows_of_read(chunk, spec.fields, trigger_path=spec.trigger_path)
    args: dict[str, Any] = {
        "organization_id": organization_id,
        "provider": spec.provider,
        "source_kind": spec.source_kind or "sync",
        "integration_id": integration_id,
        "rows": rows,
        # #6849: findings filed by asset are not all the source knows of that asset, so none closes another.
        "close_gone": totals["skipped"] == 0 and spec.asset_of is None,
        "written_before": totals["written"],
        "activity": activity,
        "settled": settled,
        "covers": covers,
    }
    layer = (
        await exposure_findings.record_committed(**args)
        if layer_committed
        else await exposure_findings.record(db, **args)
    )
    if spec.asset_of is not None and rows:
        # A write that closes nothing leaves its links to the hourly pass; this one is a whole scheduled read.
        await exposure_finding_assets.link_read(
            db,
            organization_id=organization_id,
            provider=exposure_findings.provider_key(spec.provider),
            integration_id=str(integration_id or "").lower()[:64],
            rows=rows,
            assets=list(rows),
        )
    del args, rows
    totals["written"] += layer.written
    totals["skipped"] += layer.skipped
    totals["errors"] += layer.errors
    totals["error"] = totals["error"] or layer.error
    return keys


async def record_findings(
    db: AsyncSession,
    findings: Mapping[str, list[dict[str, Any]]],
    *,
    organization_id: uuid.UUID | None = None,
    spec: FindingSpec = GITLAB,
    software: Mapping[str, list[dict[str, Any]]] | None = None,
    integration_id: str | None = None,
    layer_committed: bool = False,
    batch_size: int = 0,
    on_batch: Callable[[int], Awaitable[None]] | None = None,
    resume_after: datetime | None = None,
    consume: bool = False,
    activity: Mapping[str, DeviceActivity] | None = None,
    covers: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    """Record the findings of a sync (per project or device id, each read whole) and close the gone ones.

    Never raises. #4642: every finding is first written to the exposure findings layer
    (``services/exposure_findings``) for *integration_id*, whatever the routing; then a source
    the administrator took off its path records and closes no signal, as before.
    *software* (#4207, GitLab): the dependency list each project was read with; a gone
    finding whose package that list still holds at the recorded version is not closed,
    its case records a ``source_contradiction``. The caller commits; the case events are
    raised after that commit.

    #5136: *layer_committed* writes the findings layer in a transaction of its own, committed before the
    routing (a sync's read is kept even when a rollout cuts the routing); the counts carry what the layer
    took (``layer_written``, ``layer_errors``, ``layer_error``), so the reader's last run says it.

    #5314: with *batch_size*, the routing commits every *batch_size* findings (their layer rows stamped used,
    their case events raised after that commit, the session's identity map released) and awaits *on_batch* with
    the findings routed so far; memory is bounded by the batch, not the read, and the batches committed survive a
    worker killed later in the run. The gone findings are closed only once every finding was routed; the counts
    carry ``routed``. Without it, one transaction as before and the caller commits.

    #5382: with *batch_size*, the routing runs under the bulk gate (:func:`_bulk_gate`: shared organization reads,
    no OpenCTI read per finding, a new CVE signal left ``new`` for the scope gate's bulk pass), so a read of
    150,000 findings is no longer about 0.5 s a finding. *resume_after* (the start of a read that was cut): the
    findings whose signal was already seen since then are not routed again (counted ``resumed``), still counted as
    current, so a cut read continues where it stopped and the gone findings close as for a whole read.

    #5403: the read is written to the layer and routed by chunks of :data:`LAYER_CHUNK` findings (each asset
    whole, :func:`asset_chunks`): a chunk's layer rows are built, written, its findings routed, then released.
    *consume* (the caller hands its own mapping over): each chunk's assets are also taken out of *findings* once
    routed, so the findings read are released as the routing goes, never held until its end.

    #6632: *activity* is what the read says of each device's last data, for a source that drops the findings of a
    silent device (Defender): a gone finding it does not prove gone closes nothing (counted ``held``), one decision
    with the layer's (``exposure_finding_holds``). For every source, a member a source close closed reopens once its
    finding is listed again, or held (``ctem_source_reopen``, counted ``reopened``): asked after the routing, from
    every key the read lists, so a read continued from a cut one misses none.

    #6688: a finding on an EDR record a later one replaced is judged on the current record, before anything is
    written (``exposure_replaced_records``): settled, it is stored fixed, not routed, and its member closes, although
    the source still lists it.

    #6860: *covers* tells the source ids the read speaks of (:func:`of_spec`): a finding or a signal from a list it
    did not read whole is left as it is.
    """
    from app.core.config import settings

    counts: dict[str, Any] = {"recorded": 0, "closed": 0}
    if settings.is_copilot_like or not findings:
        return counts
    from app.services import ctem_case_loop, ctem_scope_gate_store, ctem_source_reopen, exposure_finding_holds
    from app.services.organizations import get_primary

    try:
        if organization_id is None:
            primary = await get_primary(db)
            if primary is None:
                return counts
            organization_id = primary.id
        from app.services import exposure_findings, exposure_replaced_records

        route = not spec.layer_only
        if route and spec.source_kind:
            from app.services.ctem_signal_sources import (
                excluded_integrations,
                excluded_sources,
                integration_excluded,
                is_excluded,
            )

            excluded = await excluded_sources(db, organization_id)
            route = not is_excluded(excluded, spec.trigger_path, spec.provider, spec.source_kind, spec.source_name)
            if route and spec.source_name:
                # #6860: the caller asked for its own source, never for the one this spec records under.
                taken_off = await excluded_integrations(db, organization_id)
                route = not integration_excluded(
                    taken_off, spec.provider, spec.source_kind, spec.source_name, integration_id
                )
        projects = set(findings)
        settled = await exposure_replaced_records.settled_of_read(
            db,
            findings,
            organization_id=organization_id,
            provider=spec.provider,
            integration_id=integration_id,
            fields_of=spec.fields,
            trigger_path=spec.trigger_path,
            activity=activity,
        )
        chunks = asset_chunks(findings)
        totals: dict[str, Any] = {"written": 0, "skipped": 0, "errors": 0, "error": ""}
        batched = route and batch_size > 0
        pending = ctem_case_loop.PendingEvents()
        current: set[str] = set()
        in_batch: list[str] = []
        done_before: set[str] = set()
        routed = 0
        if batched and resume_after is not None:
            done_before = await _routed_since(db, organization_id, spec.provider, resume_after)
            counts["resumed"] = 0
        with _bulk_gate(batched):
            if batched:
                # #4172: the profile, link index and OpenCRQ reads built once for the whole read, never per finding.
                unread = await ctem_scope_gate_store.prepare_shared_reads(db, organization_id)
                if unread:
                    # #6248: the pass result says which shared reads failed; each finding reads them again.
                    counts["gate_reads_not_prepared"] = list(unread)
            for assets in chunks:
                chunk = settled.without({asset: findings[asset] for asset in assets}, spec.fields)
                # #4642: the findings layer first, routing or not; the caller passes only a read that completed.
                layer_keys = await _write_layer(
                    db,
                    chunk,
                    organization_id=organization_id,
                    spec=spec,
                    integration_id=integration_id,
                    layer_committed=layer_committed,
                    totals=totals,
                    activity=activity,
                    settled=settled.keys,
                    covers=covers,
                )
                if route:
                    routed = await _route(
                        db,
                        chunk,
                        organization_id=organization_id,
                        spec=spec,
                        layer_keys=layer_keys,
                        current=current,
                        in_batch=in_batch,
                        done_before=done_before,
                        counts=counts,
                        batch_size=batch_size,
                        on_batch=on_batch,
                        pending=pending,
                        routed_before=routed,
                        integration_id=integration_id,
                    )
                    pending = counts.pop("_pending")
                    if not batched:
                        # #4642: the findings this path routed are in use: the retention keeps them.
                        await exposure_findings.mark_used(
                            db,
                            organization_id=organization_id,
                            provider=spec.provider,
                            finding_keys=(key for i, key in layer_keys.items() if i in current),
                        )
                # #5403: the chunk's layer keys and findings released before the next chunk is built.
                del chunk, layer_keys
                if consume and isinstance(findings, MutableMapping):
                    for asset in assets:
                        findings.pop(asset, None)
        if layer_committed:
            # The sync's own read: what the layer took is said on its last result (#5136).
            counts["layer_written"] = totals["written"]
            if totals["skipped"]:
                counts["layer_skipped"] = totals["skipped"]
            if totals["errors"]:
                counts["layer_errors"] = totals["errors"]
                counts["layer_error"] = totals["error"]
        if not route:
            return counts
        if batched:
            counts["routed"] = routed
        if covers is None:
            stored = await _stored_ids(db, organization_id, projects, spec.provider)
            gone = gone_ids(stored, current, projects)
        else:
            stored = {key for key in await _ids_in_a_case(db, organization_id, spec.provider) if covers(key)}
            gone = stored - current
        held_back: set[str] = set()
        if activity is not None and gone:
            held_back = await exposure_finding_holds.held_ids(
                db,
                gone,
                organization_id=organization_id,
                provider=spec.provider,
                integration_id=integration_id,
                activity=activity,
            )
            held_back = {key for key in held_back if not settled.covers(key)}
            if held_back:
                counts["held"] = len(held_back)
        listed = stored & current
        if listed or held_back:
            # Before the closes: a finding listed again must count as open for the member it was folded into.
            reopened = await ctem_source_reopen.reopen_listed(
                db,
                organization_id=organization_id,
                provider=spec.provider,
                listed=listed,
                held=held_back,
                events=pending,
            )
            if reopened:
                counts["reopened"] = reopened
        for key in sorted(gone - held_back):
            rows = (software or {}).get(key.split(":", 1)[0])
            held = await _still_pinned(db, organization_id, spec.provider, key, rows) if rows else None
            if held is not None:
                logger.info("CTEM %s finding %s gone but still pinned: kept open", spec.provider, key)
                await ctem_case_loop.record_source_contradiction(
                    db,
                    organization_id=organization_id,
                    provider=spec.provider,
                    external_id=key,
                    reason=held[0],
                    evidence=held[1],
                )
                continue
            counts["closed"] += await ctem_case_loop.close_signal_members(
                db, organization_id=organization_id, provider=spec.provider, external_id=key, events=pending
            )
        _publish_after_commit(db, pending)
    except Exception as exc:
        logger.warning("CTEM %s sync findings not recorded", spec.provider, exc_info=True)
        counts.pop("_pending", None)
        counts["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
    return counts


async def _route(
    db: AsyncSession,
    findings: Mapping[str, list[dict[str, Any]]],
    *,
    organization_id: uuid.UUID,
    spec: FindingSpec,
    layer_keys: Mapping[str, str],
    current: set[str],
    in_batch: list[str],
    done_before: set[str],
    counts: dict[str, Any],
    batch_size: int,
    on_batch: Callable[[int], Awaitable[None]] | None,
    pending: Any,
    routed_before: int = 0,
    integration_id: str | None = None,
) -> int:
    """The routing loop of :func:`record_findings`: one signal per finding, committed by batches; the findings routed.

    The case events still held at the end are left in ``counts["_pending"]`` for the caller's gone-finding step.
    #5403: called once per chunk; *routed_before* is what the earlier chunks routed, and a batch left open at the
    end of a chunk is committed with it, so no finding of a released chunk stays held.
    """
    from app.services import ctem_scope_gate_store, ctem_signals

    source = ""
    if spec.source_kind:
        from app.services.ctem_signal_sources import source_key

        source = source_key(spec.provider, spec.source_kind, spec.source_name)
    routed = routed_before
    for items in findings.values():
        for finding in items:
            fields = spec.fields(finding)
            if fields is None:
                continue
            current.add(fields["external_id"])
            if fields["external_id"] in done_before:
                # #5382: routed by the read that was cut; this read continues after it.
                counts["resumed"] += 1
                continue
            if source:
                # #2436: the source that recorded it, so the signal sources view counts it apart.
                fields["evidence"][ctem_signals.SOURCE_KEY_EVIDENCE] = source
            if spec.source_name and integration_id:
                # #6860: a source the deliveries feed too says which integration saw it, as they do (#3040).
                fields["evidence"][ctem_signals.INTEGRATION_EVIDENCE] = str(integration_id)
            async with db.begin_nested():
                signal, created = await ctem_signals.record_signal(
                    db,
                    organization_id=organization_id,
                    signal=ctem_signals.SignalInput(
                        trigger_path=spec.trigger_path,
                        lens=spec.lens,
                        source_provider=spec.provider,
                        source_external_id=fields["external_id"],
                        subject_kind=spec.subject_kind,
                        subject_ref=fields["ref"],
                        subject_label=fields["label"],
                        evidence=fields["evidence"],
                        whole_device_list=True,
                    ),
                    recorded_via="listener",
                    recorded_by=ctem_signals.SYSTEM_ACTOR,
                )
            found = await ctem_scope_gate_store.evaluate_after_record(db, signal, created=created)
            pending.items.extend(found.items)
            pending.verticals |= found.verticals
            pending.frames.extend(found.frames)
            counts["recorded"] += int(created)
            if batch_size > 0:
                in_batch.append(fields["external_id"])
                if len(in_batch) >= batch_size:
                    routed += len(in_batch)
                    pending = await _commit_batch(db, organization_id, spec.provider, layer_keys, in_batch, pending)
                    in_batch.clear()
                    if on_batch is not None:
                        await on_batch(routed)
    if batch_size > 0 and in_batch:
        routed += len(in_batch)
        pending = await _commit_batch(db, organization_id, spec.provider, layer_keys, in_batch, pending)
        in_batch.clear()
        if on_batch is not None:
            await on_batch(routed)
    counts["_pending"] = pending
    return routed
