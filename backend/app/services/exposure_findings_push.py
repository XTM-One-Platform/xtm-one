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
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.organization_context_outbound import FINDINGS_SECTION, OutboundPlan

logger = logging.getLogger(__name__)

#: The ``outbound_ids`` key prefix of an asset the OpenCRQ findings push upserted (its identity only).
OPENCRQ_ASSET_PREFIX = "asset:"
#: The fields of a :func:`~app.services.organization_context_opencrq_outbound.push_body` the findings push keeps:
#: the key, the name, the classification OpenCRQ requires (``categoryId`` is mandatory in ``upsertPushedAssets``)
#: the identity properties its matcher resolves on, and the connector records it joins first (``sameAs``, #5186:
#: without them the findings push creates the asset the inventory push would have joined). Owner, criticality,
#: exposure, tags and groups stay the inventory push's (#5082).
MINIMAL_ASSET_FIELDS: tuple[str, ...] = ("sourceAssetId", "name", "categoryId", "subcategoryId", "properties", "sameAs")
#: How much of an OpenCRQ refusal the run keeps: a validation answer lists the accepted values before the
#: field it names, so a 500-character cut hid the field (#5082 retest).
ERROR_CAP = 4000


def minimal_asset_body(asset_id: str, rows: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """The OpenCRQ upsert of the asset a finding sits on: its name, type and identity keys, nothing else.

    The same ``sourceAssetId`` (the XTM One asset id) as the inventory push, so OpenCRQ's matcher resolves
    both to one supporting asset; ``None`` when OpenCRQ is the asset's only source.
    """
    from app.services.organization_context_opencrq_outbound import push_body

    body = push_body(asset_id, rows)
    if body is None:
        return None
    return {k: v for k, v in body.items() if k in MINIMAL_ASSET_FIELDS and v not in (None, "", [], {})}


async def _organization_id(db: AsyncSession) -> uuid.UUID | None:
    from app.services import organization_context as org_context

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
) -> OutboundPlan:
    """The OpenCTI plan of a findings push (pure): Vulnerability + ``has`` or Note, and the finding's System.

    The System of a finding is the one System of its merged asset (the inventory push's canonical name and
    standard id, so both pushes land on one entity), or one named by the finding's asset key when no XTM One
    asset matches. It is created minimal (name, aliases) when OpenCTI does not hold it yet; OpenCTI upserts
    on the standard id, so an inventory System already there is enriched, never duplicated.
    """
    from app.services import exposure_distribution_opencrq as crq
    from app.services import organization_context_opencti_outbound as cti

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
    plan = OutboundPlan(platform="opencti")
    # Every finding takes the asset-key path of #5062 (a System of its own) when no merged asset names it.
    cti.plan_opencti_findings(plan, findings, selected, current, ids, filters, partial=partial, inventory=frozenset())
    # The System of each matched finding: created minimal by this push when it holds no key for it yet.
    aliases = {s.name: s.aliases for s in systems.values()}
    wanted_systems = {parent for _key, parent, _f in plan.findings if parent.startswith(cti.SYSTEM_PREFIX)}
    for parent in sorted(wanted_systems):
        name = next((n for n in selected.values() if cti.system_key(n) == parent), "")
        if not name:
            continue
        own = f"{cti.FINDING_SYSTEM_PREFIX}{parent.removeprefix(cti.SYSTEM_PREFIX)}"
        if ids.get(own) in current:
            continue
        plan.finding_systems.append((own, name))
        plan.bodies[name] = {"name": name, **({"x_opencti_aliases": list(aliases[name])} if aliases.get(name) else {})}
    plan.findings = [
        (key, f"{cti.FINDING_SYSTEM_PREFIX}{parent.removeprefix(cti.SYSTEM_PREFIX)}", f)
        if parent.startswith(cti.SYSTEM_PREFIX)
        else (key, parent, f)
        for key, parent, f in plan.findings
    ]
    # Withdrawing a finding never deletes an asset the inventory owns (#5082): the System of a merged XTM One
    # asset (the inventory's standard id) is only forgotten by this push; a System named by a finding's asset
    # key alone (no XTM One asset) is still deleted once no finding sits on it.
    kept = {f"{cti.FINDING_SYSTEM_PREFIX}{p.removeprefix(cti.SYSTEM_PREFIX)}" for p in wanted_systems}
    owned_names = set(by_name)
    drop: list[tuple[str, str]] = []
    for key, object_id in plan.finding_systems_delete:
        if key in kept:
            continue
        if key.removeprefix(cti.FINDING_SYSTEM_PREFIX) in owned_names:
            plan.released.append(key)
            continue
        drop.append((key, object_id))
    plan.finding_systems_delete = drop
    if unmatched:
        logger.info(
            "OpenCTI findings push: %d finding(s) on no XTM One asset, sent on their own System", len(unmatched)
        )
    return plan


async def _run_opencti(
    db: AsyncSession, sync: Any, ids: dict[str, str], *, user_id: uuid.UUID, apply: bool
) -> tuple[OutboundPlan, dict[str, str]]:
    from app.api.v1.platform_settings_helpers import get_platform_settings
    from app.services import organization_context_opencti_outbound as cti
    from app.services.organization_context_opencrq_outbound import _xtm_one_assets
    from app.services.organization_opencti import opencti_gql

    gql = await opencti_gql(db, str(user_id))
    if isinstance(gql, str):
        return OutboundPlan(platform="opencti", error=f"OpenCTI: {gql}"), ids
    taxonomy, err = await cti._taxonomy(gql)
    if err:
        return OutboundPlan(platform="opencti", error=f"OpenCTI: {err}"[:500]), ids
    current: dict[str, dict[str, Any]] = {}
    if ids:
        current, err = await cti._read_current(gql, sorted(set(ids.values())), taxonomy)
    if err:
        return OutboundPlan(platform="opencti", error=f"OpenCTI: {err}"[:500]), ids
    filters = dict(getattr(sync, "filters", None) or {})
    organization_id = await _organization_id(db)
    findings: list[dict[str, Any]] = []
    complete = True
    scope_skips: dict[str, int] = {}
    assets: dict[str, list[dict[str, Any]]] = {}
    if organization_id is not None:
        assets = await _xtm_one_assets(db, organization_id)
        if cti.pushes_findings(filters):
            from app.services.exposure_distribution import gate_filter, keep_finding

            # #4944: OpenCTI's read stays bounded at MAX_FINDINGS (a cut read withdraws nothing); #4645 purge by
            # source; #5136 asset scope (all / on inventory assets / opened a case).
            read, partial = await cti._open_vulnerabilities(db, organization_id, filters)
            complete = not partial
            findings, scope_skips = await gate_filter(
                db, organization_id, [f for f in read if keep_finding(f, filters)], filters, assets=assets
            )
    plan = plan_opencti_findings_only(findings, assets, current, ids, filters, partial=not complete)
    if scope_skips:
        plan.findings_in_scope += sum(scope_skips.values())
        merged = dict(plan.findings_skipped)
        for reason, count in scope_skips.items():
            merged[reason] = merged.get(reason, 0) + count
        plan.findings_skipped = dict(sorted(merged.items()))
    for key in [k for k, v in ids.items() if v not in current]:
        ids.pop(key, None)
    cti._to_stix_ids(ids, current)
    if not apply:
        return plan, ids
    settings_row = await get_platform_settings(db)
    connector, err = await cti._register(gql, cti.connector_id(str(settings_row.id)))
    if err:
        plan.error = f"OpenCTI: {err}"[:500]
        return plan, ids
    return plan, await cti._apply(gql, plan, ids, connector=connector, current=current)


# --------------------------------------------------------------------------- OpenCRQ


async def _run_opencrq(
    db: AsyncSession, sync: Any, ids: dict[str, str], *, user_id: uuid.UUID, apply: bool
) -> tuple[OutboundPlan, dict[str, str]]:
    from app.integrations.providers.opencrq._common import _resolve_tenant, _trpc
    from app.services import exposure_distribution_opencrq as crq
    from app.services import organization_context_opencrq_outbound as ocrq_out
    from app.services.organization_context_opencrq import _opencrq_connection

    connection = await _opencrq_connection(db, str(user_id))
    if isinstance(connection, str):
        return OutboundPlan(error=f"OpenCRQ: {connection}"), ids
    base_url, headers = connection
    serves_assets, serves_evidence, serves_weakness = await ocrq_out.served_features(base_url, headers)
    plan = OutboundPlan(platform="opencrq")
    if not serves_evidence or not serves_assets:
        plan.evidence = crq.EvidencePlan(error=crq.NEEDS_OPENCRQ_EVIDENCE).summary()
        plan.error = crq.NEEDS_OPENCRQ_EVIDENCE
        return plan, ids
    filters = dict(getattr(sync, "filters", None) or {})
    tenant, err = await _resolve_tenant(base_url, headers, str(filters.get("tenant_id") or ""))
    if err:
        return OutboundPlan(error=f"OpenCRQ: {err}"[:500]), ids

    async def call(procedure: str, label: str, body: dict[str, Any]) -> tuple[Any, Any]:
        return await _trpc(base_url, headers, procedure, label, input=body, mutation=True, tenant_id=tenant or "")

    organization_id = await _organization_id(db)
    asset_ids = {k.removeprefix(OPENCRQ_ASSET_PREFIX): v for k, v in ids.items() if k.startswith(OPENCRQ_ASSET_PREFIX)}
    evidence_ids = {k: v for k, v in ids.items() if k.startswith(crq.EVIDENCE_PREFIX)}
    assets = await ocrq_out._xtm_one_assets(db, organization_id) if organization_id else {}
    run_filters = filters if crq.enabled(filters) else {**filters, "finding_kinds": ["none"]}
    # The assets of the findings this push sends, each upserted with its identity only (never withdrawn).
    findings, _complete = await crq.read_findings(db, organization_id, run_filters) if organization_id else ([], True)
    index = crq.asset_key_index(assets)
    needed = sorted({a for f in findings if (a := crq.match_asset(f, index)[0])})
    bodies = [b for a in needed if (b := minimal_asset_body(a, assets.get(a) or [])) is not None]
    errors: list[str] = []
    if apply and bodies:
        for start in range(0, len(bodies), ocrq_out.PUSH_BATCH):
            result, err = await call(
                ocrq_out.PUSH_PROCEDURE,
                "push finding assets",
                ocrq_out.push_input(bodies[start : start + ocrq_out.PUSH_BATCH]),
            )
            if err:
                errors.append(str(err))
                break
            for source_id, (supporting_id, _outcome) in ocrq_out.push_answers(result).items():
                asset_ids[source_id] = supporting_id
    pushed = {a: asset_ids.get(a, "") for a in needed}
    ev_plan, evidence_ids = await crq.run_evidence(
        db,
        organization_id=organization_id,
        filters=run_filters,
        assets=assets,
        pushed_assets=pushed,
        previous=evidence_ids,
        trpc=call,
        serves=True,
        apply=apply and not errors,
        weakness=serves_weakness,
    )
    if errors:
        ev_plan.error = "; ".join(errors)[:ERROR_CAP]
    plan.evidence = ev_plan.summary()
    plan.error = ev_plan.error
    out = {**{f"{OPENCRQ_ASSET_PREFIX}{a}": s for a, s in asset_ids.items() if s}, **evidence_ids}
    return plan, out if apply else ids


# --------------------------------------------------------------------------- OpenAEV


async def _run_openaev(
    db: AsyncSession, sync: Any, ids: dict[str, str], *, user_id: uuid.UUID, apply: bool
) -> tuple[OutboundPlan, dict[str, str]]:
    from app.services import exposure_distribution_openaev as aev
    from app.services import organization_context as org_context
    from app.services.ctem_metrics_collector import _user_creds
    from app.services.organization_context_outbound import _run_openaev_findings

    creds = await _user_creds(db, str(user_id), "openaev")
    if creds is None:
        return OutboundPlan(platform="openaev", error="OpenAEV: not connected, or no token for this administrator"), ids
    base_url, headers = creds
    filters = dict(getattr(sync, "filters", None) or {})
    _other, finding_ids = aev.split_ids(ids)
    current = await org_context.current_version(db)
    plan = OutboundPlan(platform="openaev")
    # #4647 already sends a finding with its asset identity only (the target shape): no AI target is written.
    aev_plan, finding_ids = await _run_openaev_findings(
        db, current, filters, finding_ids, base_url, headers, apply=apply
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
