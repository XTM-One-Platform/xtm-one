# SPDX-License-Identifier: Apache-2.0

"""The findings push of a module, apart from its inventory push (#5082).

Sam, 11 Dec 2026: "proper push of the full inventory. And proper push of all findings, as separate
things". A module (OpenCTI, OpenCRQ, OpenAEV) has two outbound syncs, each with its own switch,
filters and run history:

- the inventory push, section ``assets``: every selected asset (OpenCTI Systems, Software, ``uses``;
  OpenCRQ supporting assets; OpenAEV AI targets). It never carries a finding;
- the findings push, section ``findings`` (this module): the findings its ``finding_*`` filters keep
  and, for each, the ONE asset it sits on, with the minimal identity the module needs to resolve it to
  the entity the inventory push writes (same OpenCTI System standard id, same OpenCRQ ``sourceAssetId``,
  same OpenAEV endpoint), whichever runs first. No Software, no ``uses``, no other asset.

Enabling, editing or disabling one never reads or writes the other's settings. Withdrawing a finding
never deletes an asset the inventory push owns: the OpenCTI findings push deletes only the Systems it
created itself and no inventory run holds, and the OpenCRQ findings push never withdraws an asset.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Collection, Mapping, Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.failures import FailureKind, failure
from app.services.inventory.outbound import FINDINGS_SECTION, OutboundPlan

logger = logging.getLogger(__name__)

#: The ``outbound_ids`` key prefix of an asset the OpenCRQ findings push upserted (its identity only).
OPENCRQ_ASSET_PREFIX = "asset:"
#: The fields of a :func:`~app.services.inventory.outbound_opencrq.push_body` the findings push keeps:
#: the key, the name, the classification OpenCRQ requires (``categoryId`` is mandatory in ``upsertPushedAssets``)
#: the identity properties its matcher resolves on, and the connector records it joins first (``sameAs``, #5186:
#: without them the findings push creates the asset the inventory push would have joined). ``properties`` carries the
#: OS name and version too (#6497): OpenCRQ writes the block whole, so leaving them out would erase the inventory
#: push's. The first and last seen dates too (#7460): OpenCRQ clears the ones a push leaves out.
#: Owner, criticality, exposure, tags and groups stay the inventory push's (#5082).
MINIMAL_ASSET_FIELDS: tuple[str, ...] = (
    "sourceAssetId",
    "name",
    "categoryId",
    "subcategoryId",
    "properties",
    "sameAs",
    "firstSeenAt",
    "lastSeenAt",
)
#: How much of an OpenCRQ refusal the run keeps: a validation answer lists the accepted values before the
#: field it names, so a 500-character cut hid the field (#5082 retest).
ERROR_CAP = 4000


def minimal_asset_body(
    asset_id: str,
    rows: Sequence[Mapping[str, Any]],
    inputs: Collection[str] = (),
    precedence: Mapping[str, Sequence[str]] | None = None,
) -> dict[str, Any] | None:
    """The OpenCRQ upsert of the asset a finding sits on: its name, type, identity keys and declared inputs.

    The same ``sourceAssetId`` (the XTM One asset id) as the inventory push, so OpenCRQ's matcher resolves
    both to one supporting asset; ``None`` when OpenCRQ is the asset's only source.
    """
    from app.services.inventory.outbound_opencrq import push_body

    body = push_body(asset_id, rows, inputs, precedence)
    if body is None:
        return None
    return {k: v for k, v in body.items() if k in MINIMAL_ASSET_FIELDS and v not in (None, "", [], {})}


async def _organization_id(db: AsyncSession) -> uuid.UUID | None:
    from app.services.organization import profile as org_context

    row = await org_context.current_version(db)
    return getattr(row, "organization_id", None) if row is not None else None


# --------------------------------------------------------------------------- OpenCTI


def plan_opencti_findings_only(
    findings: Sequence[Mapping[str, Any]],
    assets: Mapping[str, Sequence[Mapping[str, Any]]],
    current: Mapping[str, Mapping[str, Any]],
    ids: Mapping[str, str],
    filters: Mapping[str, Any],
    *,
    partial: bool = False,
    wanted: set[str] | None = None,
) -> OutboundPlan:
    """The OpenCTI plan of a findings push (pure): Vulnerability + ``has`` or Note, and the finding's System.

    #5592: a paged run passes one *wanted* set to every page (*partial*), then plans the withdrawals of a whole
    read with no finding and *partial* false; the Systems a page kept are added to *wanted* so that pass keeps them.

    The System of a finding is the one System of its merged asset (the inventory push's canonical name and
    standard id, so both pushes land on one entity), or one named by the finding's asset key when no XTM One
    asset matches. It is created minimal (name, aliases) when OpenCTI does not hold it yet; OpenCTI upserts
    on the standard id, so an inventory System already there is enriched, never duplicated.
    """
    from app.services import exposure_distribution_opencrq as crq
    from app.services.inventory import outbound_opencti as cti
    from app.services.inventory.outbound_opencti_deletions import deletion_attempts

    systems = cti.canonical_systems(assets)
    index = crq.asset_key_index(assets)
    by_name = cti.name_index(systems)
    selected: dict[str, str] = {}
    unmatched: list[Mapping[str, Any]] = []
    for finding in findings:
        asset_id, _reason = crq.match_asset(finding, index)
        system = systems.get(asset_id) if asset_id else None
        if system is None:
            keys = [str(finding.get("asset_key") or ""), *(str(k) for k in finding.get("identity_keys") or [])]
            system = next((by_name[cti._fold(k)] for k in keys if cti._fold(k) in by_name), None)
        if system is None:
            unmatched.append(finding)
            continue
        for key in [str(finding.get("asset_key") or ""), *(str(k) for k in finding.get("identity_keys") or [])]:
            if key.strip():
                selected.setdefault(cti._fold(key), system.name)
        selected.setdefault(cti._fold(system.name), system.name)
    if not partial:
        # Withdrawing a finding never deletes an asset the inventory owns (#5082): the System of a merged XTM One asset
        # is only forgotten by this push. #7292: named here, so its ``has`` are withdrawn by this same run, where a
        # System about to be deleted would have taken them with it.
        for folded, system in by_name.items():
            selected.setdefault(folded, system.name)
    plan = OutboundPlan(platform="opencti")
    # Every finding takes the asset-key path of #5062 (a System of its own) when no merged asset names it.
    cti.plan_opencti_findings(
        plan, findings, selected, current, ids, filters, partial=partial, inventory=frozenset(), wanted=wanted
    )
    # The System of each matched finding: created minimal by this push when it holds no key for it yet.
    aliases = {s.name: s.aliases for s in systems.values()}
    leaving = deletion_attempts(ids)  # #7292: a System whose deletion is on its way is sent again
    wanted_systems = {parent for _key, parent, _f in plan.findings if parent.startswith(cti.SYSTEM_PREFIX)}
    for parent in sorted(wanted_systems):
        name = next((n for n in selected.values() if cti.system_key(n) == parent), "")
        if not name:
            continue
        own = f"{cti.FINDING_SYSTEM_PREFIX}{parent.removeprefix(cti.SYSTEM_PREFIX)}"
        if ids.get(own) in current and own not in leaving:
            continue
        plan.finding_systems.append((own, name))
        plan.bodies[name] = {"name": name, **({"x_opencti_aliases": list(aliases[name])} if aliases.get(name) else {})}
    plan.findings = [
        (key, f"{cti.FINDING_SYSTEM_PREFIX}{parent.removeprefix(cti.SYSTEM_PREFIX)}", f)
        if parent.startswith(cti.SYSTEM_PREFIX)
        else (key, parent, f)
        for key, parent, f in plan.findings
    ]
    # A System named by a finding's asset key alone (no XTM One asset) is deleted once no finding sits on it.
    kept = {f"{cti.FINDING_SYSTEM_PREFIX}{p.removeprefix(cti.SYSTEM_PREFIX)}" for p in wanted_systems}
    if wanted is not None:
        wanted.update(kept)
        kept = {k for k in wanted if k.startswith(cti.FINDING_SYSTEM_PREFIX)}
    plan.finding_systems_delete = [(k, o) for k, o in plan.finding_systems_delete if k not in kept]
    plan.released = [k for k in plan.released if k not in kept]
    if unmatched:
        logger.info(
            "OpenCTI findings push: %d finding(s) on no XTM One asset, sent on their own System", len(unmatched)
        )
    return plan


async def _run_opencti(
    db: AsyncSession, sync: Any, ids: dict[str, str], *, user_id: uuid.UUID, apply: bool
) -> tuple[OutboundPlan, dict[str, str]]:
    from app.api.v1.platform_settings_helpers import get_platform_settings
    from app.services.exposure_findings_opencti_orphans import adopt_orphans
    from app.services.inventory import outbound_opencti as cti
    from app.services.inventory import outbound_opencti_deletions as deletions_of
    from app.services.inventory.outbound_opencrq import _xtm_one_assets
    from app.services.organization.opencti import opencti_gql

    gql = await opencti_gql(db, str(user_id))
    if isinstance(gql, str):
        return cti.failed_plan(gql), ids
    if apply:
        await db.commit()  # #6495: no connection is held while OpenCTI's side is read
    taxonomy, err = await cti._taxonomy(gql)
    if err:
        return cti.failed_plan(err), ids
    current: dict[str, dict[str, Any]] = {}
    if ids:
        current, err = await cti._read_current(gql, sorted(set(ids.values())), taxonomy)
    if err:
        return cti.failed_plan(err), ids
    filters = dict(getattr(sync, "filters", None) or {})
    organization_id = await _organization_id(db)
    confirmed = deletions_of.forget_gone(ids, current)
    cti._to_stix_ids(ids, current)
    connector = ""
    if apply:
        settings_row = await get_platform_settings(db)
        connector, err = await cti._register(gql, cti.connector_id(str(settings_row.id)))
        if err:
            return cti.failed_plan(err), ids
    total = OutboundPlan(platform="opencti", deletions_confirmed=confirmed)
    if organization_id is None or not cti.pushes_findings(filters):
        return total, ids
    from app.services.exposure_distribution import PushProgress, encode_cursor, gate_filter, keep_finding, resume_cursor

    assets = await _xtm_one_assets(db, organization_id)
    # #5533: every open finding is read (only the time budget cuts a read, and a cut read withdraws nothing);
    # #4645 purge by source; #5136 asset scope (all / on inventory assets / opened a case). #5592: one page at a
    # time, planned and sent before the next is read, from where a run cut by its budget stopped.
    pager = cti.finding_pages(db, organization_id, filters, start=resume_cursor(sync))
    wanted: set[str] = set()
    writing = apply
    async with PushProgress(db, sync, apply=apply) as progress:
        async for page in pager.pages_iter():
            kept, scope_skips = await gate_filter(
                db, organization_id, [f for f in page if keep_finding(f, filters)], filters, assets=assets
            )
            part = plan_opencti_findings_only(kept, assets, current, ids, filters, partial=True, wanted=wanted)
            part.findings_in_scope += sum(scope_skips.values())
            for reason, count in scope_skips.items():
                part.findings_skipped[reason] = part.findings_skipped.get(reason, 0) + count
            if writing:
                await progress.release()
                if err := await cti.mark_shared(gql, part, ids, current):
                    part.error, part.error_kind = f"OpenCTI: {err}"[:500], cti.error_kind(err)
                    part.findings_failed = len(part.findings)
                else:
                    ids = await cti._apply(gql, part, ids, connector=connector, current=current)
                progress.track(ids)  # #6495: kept if the run is cut, past a lost bundle too
                # A run that could not reach OpenCTI at all (no bundle sent) stops writing; a lost bundle does not.
                writing = not (part.error and not part.bundles_total)
            _add_page(total, part)
            if writing and not total.error:  # #6495: a run cut later resumes after the last page OpenCTI took whole
                await progress.page_done(ids, pager.next_cursor)
            del page, kept, part  # nothing of the page outlives it but the counters, the sample and the keys
    total.findings_matched = len([k for k in wanted if not k.startswith(cti.FINDING_SYSTEM_PREFIX)])
    total.findings_waiting = pager.waiting
    total.findings_cursor = encode_cursor(pager.cursor)
    total.findings_partial = not pager.whole
    if pager.whole:
        # Only a whole read from the first finding withdraws: what no page wanted is fixed, gone or filtered out.
        if writing and not total.error:
            last = getattr(sync, "last_result", None) or {}
            total.orphans = await adopt_orphans(
                db,
                gql,
                organization_id,
                assets,
                ids,
                current,
                wanted=wanted,
                previous=(last.get("distribution") or {}).get("orphans"),
            )

        def make() -> OutboundPlan:
            return plan_opencti_findings_only([], assets, current, ids, filters, partial=False, wanted=wanted)

        withdraw, err = await cti.plan_owned(gql, make, ids, current)
        if err:
            # Whose the objects are is not known: nothing is withdrawn, the next run plans it again.
            withdraw = cti.failed_plan(err)
        elif writing:
            ids = await cti._apply(gql, withdraw, ids, connector=connector, current=current)
        _add_page(total, withdraw, withdrawals=True)
    return total, ids


#: The findings a paged OpenCTI run keeps as the sample of its summary (#5592).
SAMPLE = 20


def _add_page(total: OutboundPlan, part: OutboundPlan, *, withdrawals: bool = False) -> None:
    """Fold one page's plan (or the withdrawal pass) into the run's: counters summed, a sample kept (#5592)."""
    total.markings = part.markings or total.markings
    total.findings_planned += len(part.findings)
    total.findings.extend(part.findings[: max(0, SAMPLE - len(total.findings))])
    total.finding_systems.extend(part.finding_systems[: max(0, SAMPLE - len(total.finding_systems))])
    if withdrawals:
        total.findings_delete = list(part.findings_delete)
        total.finding_systems_delete = list(part.finding_systems_delete)
        total.released = list(part.released)
        total.shared = list(part.shared)
        total.findings_delete_resent = part.findings_delete_resent
    else:
        total.findings_in_scope += part.findings_in_scope
        for reason, count in part.findings_skipped.items():
            total.findings_skipped[reason] = total.findings_skipped.get(reason, 0) + count
        total.findings_skipped = dict(sorted(total.findings_skipped.items()))
    total.bundles_total += part.bundles_total
    total.bundles_failed += part.bundles_failed
    total.bundle_errors.extend(part.bundle_errors[: max(0, 5 - len(total.bundle_errors))])
    total.findings_failed += part.findings_failed
    total.findings_delete_failed += part.findings_delete_failed
    total.deletions_sent += part.deletions_sent
    total.deletions_refused += part.deletions_refused
    total.push_objects += part.push_objects
    total.push_bytes += part.push_bytes
    for group, counts in (part.push_volume or {}).items():
        into = total.push_volume.setdefault(group, {})
        for name, count in counts.items():
            into[name] = into.get(name, 0) + count
    if part.error and not total.error:
        total.error, total.error_kind = part.error, part.error_kind


# --------------------------------------------------------------------------- OpenCRQ


async def _run_opencrq(
    db: AsyncSession, sync: Any, ids: dict[str, str], *, user_id: uuid.UUID, apply: bool
) -> tuple[OutboundPlan, dict[str, str]]:
    from app.integrations.providers.opencrq._common import _resolve_tenant, _trpc
    from app.services import exposure_distribution_opencrq as crq
    from app.services.inventory import outbound_opencrq as ocrq_out
    from app.services.inventory.opencrq_primary_assets import _opencrq_connection

    connection = await _opencrq_connection(db, str(user_id))
    if isinstance(connection, str):
        return OutboundPlan(error=f"OpenCRQ: {connection}"), ids
    base_url, headers = connection
    serves_assets, serves_evidence, evidence_inputs, asset_inputs = await ocrq_out.served_features(base_url, headers)
    plan = OutboundPlan(platform="opencrq")
    if not serves_evidence or not serves_assets:
        plan.evidence = crq.EvidencePlan(error=crq.NEEDS_OPENCRQ_EVIDENCE).summary()
        plan.error = crq.NEEDS_OPENCRQ_EVIDENCE
        return plan, ids
    filters = dict(getattr(sync, "filters", None) or {})
    tenant, err = await _resolve_tenant(base_url, headers, str(filters.get("tenant_id") or ""))
    if err:
        return OutboundPlan(error=f"OpenCRQ: {err}"[:500]), ids

    async def send(procedure: str, label: str, body: dict[str, Any]) -> tuple[Any, Any]:
        return await _trpc(base_url, headers, procedure, label, input=body, mutation=True, tenant_id=tenant or "")

    # #6357: the asset upserts, the evidence push and the withdrawals all retry a transport failure in the run.
    call = crq.retrying(send)

    organization_id = await _organization_id(db)
    asset_ids = {k.removeprefix(OPENCRQ_ASSET_PREFIX): v for k, v in ids.items() if k.startswith(OPENCRQ_ASSET_PREFIX)}
    evidence_ids = {k: v for k, v in ids.items() if k.startswith(crq.EVIDENCE_PREFIX)}
    assets = await ocrq_out._xtm_one_assets(db, organization_id) if organization_id else {}
    run_filters = filters if crq.enabled(filters) else {**filters, "finding_kinds": ["none"]}
    index = crq.asset_key_index(assets)
    # The assets of the findings this push sends, each upserted with its identity only (never withdrawn), page by
    # page before that page's evidence (#5592): the run never reads the whole set to collect them first.
    pushed: dict[str, str] = {}

    async def prepare(page: Sequence[Mapping[str, Any]]) -> str | None:
        needed = sorted({a for f in page if (a := crq.match_asset(f, index)[0]) and a not in pushed})
        order = ocrq_out.precedence_of(assets)
        bodies = [
            b for a in needed if (b := minimal_asset_body(a, assets.get(a) or [], asset_inputs, order)) is not None
        ]
        failure: str | None = None
        if apply and bodies:
            for begin in range(0, len(bodies), ocrq_out.PUSH_BATCH):
                result, err = await call(
                    ocrq_out.PUSH_PROCEDURE,
                    "push finding assets",
                    ocrq_out.push_input(bodies[begin : begin + ocrq_out.PUSH_BATCH]),
                )
                if err:
                    failure = err  # #6357: the TrpcError itself, so the run tells a dropped connection apart
                    break
                for source_id, (supporting_id, _outcome) in ocrq_out.push_answers(result).items():
                    asset_ids[source_id] = supporting_id
        pushed.update({a: asset_ids.get(a, "") for a in needed})
        return failure

    from app.services.exposure_distribution import PushProgress, resume_cursor

    def row_ids(evidence: Mapping[str, str]) -> dict[str, str]:
        return {**{f"{OPENCRQ_ASSET_PREFIX}{a}": s for a, s in asset_ids.items() if s}, **evidence}

    async with PushProgress(db, sync, apply=apply, compose=row_ids) as progress:
        ev_plan, evidence_ids = await crq.run_evidence(
            db,
            organization_id=organization_id,
            filters=run_filters,
            assets=assets,
            pushed_assets=pushed,
            previous=evidence_ids,
            trpc=call,
            serves=True,
            apply=apply,
            inputs=evidence_inputs,
            start=resume_cursor(sync),
            prepare=prepare,
            progress=progress,
        )
    if ev_plan.error:
        ev_plan.error = ev_plan.error[:ERROR_CAP]
    plan.evidence = ev_plan.summary()
    plan.error = ev_plan.error
    return plan, row_ids(evidence_ids) if apply else ids


# --------------------------------------------------------------------------- OpenAEV


async def _run_openaev(
    db: AsyncSession, sync: Any, ids: dict[str, str], *, user_id: uuid.UUID, apply: bool
) -> tuple[OutboundPlan, dict[str, str]]:
    from app.services import exposure_distribution_openaev as aev
    from app.services.ctem.core.product_credentials import user_creds
    from app.services.inventory.outbound import _run_openaev_findings
    from app.services.organization import profile as org_context

    creds = await user_creds(db, str(user_id), "openaev")
    if creds is None:
        return OutboundPlan(
            platform="openaev",
            error=failure("OpenAEV: not connected, or no token for this administrator", FailureKind.NO_CREDENTIAL),
        ), ids
    base_url, headers = creds
    filters = dict(getattr(sync, "filters", None) or {})
    _other, finding_ids = aev.split_ids(ids)
    current = await org_context.current_version(db)
    plan = OutboundPlan(platform="openaev")
    # #4647 already sends a finding with its asset identity only (the target shape): no AI target is written.
    from app.services.exposure_distribution import PushProgress, resume_cursor

    async with PushProgress(db, sync, apply=apply) as progress:
        aev_plan, finding_ids = await _run_openaev_findings(
            db,
            current,
            filters,
            finding_ids,
            base_url,
            headers,
            apply=apply,
            start=resume_cursor(sync),
            progress=progress,
        )
    plan.evidence = aev_plan.summary()
    return plan, finding_ids if apply else ids


_RUNNERS = {"opencti": _run_opencti, "opencrq": _run_opencrq, "openaev": _run_openaev}


async def run_findings_outbound(
    db: AsyncSession, sync: Any, ids: dict[str, str], *, user_id: uuid.UUID, apply: bool
) -> tuple[OutboundPlan, dict[str, str]]:
    """Plan and, with *apply*, write the findings push of ``sync.source`` (section ``findings``)."""
    runner = _RUNNERS.get(str(getattr(sync, "source", "")))
    if runner is None or getattr(sync, "section", "") != FINDINGS_SECTION:
        return OutboundPlan(error="no findings push for this module"), ids
    return await runner(db, sync, ids, user_id=user_id, apply=apply)
