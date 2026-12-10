# SPDX-License-Identifier: Apache-2.0

"""Outbound ``assets`` sync to OpenCRQ (#4230): the XTM One inventory pushed as supporting assets, deduplicated.

XTM One is the master of the assets it pushes; OpenCRQ stays the master of its own. One write per
merged XTM One asset (the records the identity merge folded into one ``asset_id``), keyed in
``OrganizationContextSync.outbound_ids`` on that asset id, never on the name: a rename updates the
same OpenCRQ asset.

Deduplication, two guards:

1. The write goes through OpenCRQ's push procedure (:data:`PUSH_PROCEDURE`, OpenCRQ-Platform/opencrq#669),
   which resolves each pushed asset with OpenCRQ's identity matcher and answers the canonical
   ``supportingAssetId`` with ``matched | created | updated``. An instance that does not serve it is
   refused with :data:`NEEDS_OPENCRQ`; the run never falls back to ``createSupportingAsset``, which
   always inserts a new canonical row.
2. Before any create, :func:`plan_opencrq_assets_outbound` links an asset to an existing OpenCRQ
   supporting asset when a strong identity key matches (:data:`STRONG_KEYS`); a name alone never links,
   and a key two OpenCRQ assets share links neither.

A merged asset whose every record comes from OpenCRQ is never pushed back (the inbound side, #4193).
Only what this sync wrote is updated or withdrawn; a withdrawal removes XTM One's observation only.
The plan is pure (no I/O) and tested; :func:`run_opencrq_assets_outbound` reads and writes.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Iterable, Mapping, Sequence
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.organization_context_outbound import OutboundPlan, outbound_row_matches

logger = logging.getLogger(__name__)

#: The OpenCRQ push procedure of opencrq#669: a batch upsert resolved through the identity matcher.
PUSH_PROCEDURE = "supportingAssets.upsertPushedAssets"
#: Its withdrawal: removes XTM One's observation of each asset, never another source's.
WITHDRAW_PROCEDURE = "supportingAssets.withdrawPushedAssets"
#: Why a run refuses on an instance that does not serve :data:`PUSH_PROCEDURE`.
NEEDS_OPENCRQ = (
    f"needs OpenCRQ with {PUSH_PROCEDURE} (OpenCRQ-Platform/opencrq#669): "
    "the push would otherwise duplicate the assets OpenCRQ already holds"
)
#: The source this module never pushes back (rows read from OpenCRQ, #4193).
OPENCRQ_SOURCE = "opencrq"
#: Assets per push call, supporting assets per list page, list pages read at most (#3923).
PUSH_BATCH = 200
PAGE_SIZE = 500
MAX_PAGES = 200
#: Supporting asset details read at once, for the identity pre-check.
DETAIL_CONCURRENCY = 8
#: Identity keys strong enough to link to an existing OpenCRQ asset; ``name`` is never one.
STRONG_KEYS: tuple[str, ...] = ("hostname", "fqdn", "cloud_resource_id", "device_id", "serial", "url")
#: XTM One ``internet_facing`` -> OpenCRQ exposure (``unknown`` is never sent).
EXPOSURE: dict[str, str] = {"yes": "internet_facing", "no": "internal"}
#: XTM One criticality values OpenCRQ takes as a statement (``unknown`` is never one).
CRITICALITIES: frozenset[str] = frozenset({"low", "medium", "high", "very_high"})
#: OpenCRQ detail property -> the XTM One identity key it carries.
_OPENCRQ_PROPERTIES: dict[str, str] = {
    "hostname": "hostname",
    "fqdn": "fqdn",
    "cloudResourceId": "cloud_resource_id",
    "directoryDeviceId": "device_id",
    "hardwareUuid": "serial",
    "url": "url",
    "endpointUrl": "url",
}


def _text(value: Any, cap: int = 500) -> str:
    return str(value or "").strip()[:cap]


def _texts(values: Iterable[Any], cap: int = 10) -> list[str]:
    return list(dict.fromkeys(t for t in (_text(v, 255) for v in values or []) if t))[:cap]


def normalise_identity(kind: str, value: Any) -> str:
    """One identity value as both sides compare it: case-folded, a host without its trailing dot, a URL as host+path."""
    text = _text(value).casefold()
    if not text:
        return ""
    if kind == "url":
        parts = urlsplit(text if "://" in text else f"https://{text}")
        host = (parts.hostname or "").rstrip(".")
        return f"{host}{parts.path.rstrip('/')}" if host else ""
    if kind in ("hostname", "fqdn"):
        return text.rstrip(".")
    return text


def identity_keys(row: Mapping[str, Any]) -> set[tuple[str, str]]:
    """The strong ``(kind, value)`` keys of one XTM One row; a hostname and an FQDN compare as one kind."""
    keys: set[tuple[str, str]] = set()
    for kind in STRONG_KEYS:
        value = normalise_identity(kind, row.get(kind))
        if value:
            keys.add(("host" if kind in ("hostname", "fqdn") else kind, value))
    return keys


def asset_rows_by_asset(records: Iterable[tuple[str, Mapping[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    """``{XTM One asset id: its records' rows}`` from ``(asset id, row)`` pairs, in the order read."""
    out: dict[str, list[dict[str, Any]]] = {}
    for asset_id, row in records:
        if asset_id:
            out.setdefault(str(asset_id), []).append(dict(row))
    return out


def _first(rows: Sequence[Mapping[str, Any]], key: str, *, skip: Iterable[str] = ("",)) -> str:
    skipped = set(skip)
    for row in rows:
        value = _text(row.get(key))
        if value not in skipped:
            return value
    return ""


def push_body(asset_id: str, rows: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """One merged XTM One asset as a :data:`PUSH_PROCEDURE` entry; ``None`` when OpenCRQ is its only source.

    The rows of the asset's other sources come first, so a value OpenCRQ itself reported never
    outranks what XTM One holds from elsewhere. ``unknown`` is never sent as a statement.
    """
    own = [r for r in rows if _text(r.get("source")).casefold() != OPENCRQ_SOURCE]
    if not own:
        return None
    name = _first(own, "name")
    if not name:
        return None
    body: dict[str, Any] = {"sourceAssetId": asset_id, "name": name[:200]}
    category = _first(own, "category", skip=("", "generic_asset"))
    body["categoryId"] = category or "generic_asset"
    subcategory = _first(own, "subcategory")
    if subcategory and category:
        body["subcategoryId"] = subcategory
    criticality = _first(own, "criticality", skip=("", "unknown"))
    if criticality in CRITICALITIES:
        body["criticality"] = criticality
    exposure = _first(own, "internet_facing", skip=("", "unknown"))
    if exposure in EXPOSURE:
        body["exposure"] = EXPOSURE[exposure]
    if owner := _first(own, "owner"):
        body["ownerName"] = owner[:200]
    url = _first(own, "url")
    if url.lower().startswith(("http://", "https://")):
        body["url"] = url
    tags = _texts(t for r in own for t in (r.get("tags") or []))
    if tags:
        body["tags"] = tags
    groups = _texts(r.get("group") for r in own)
    if groups:
        body["groups"] = groups
    properties: dict[str, Any] = {}
    for key, target in (
        ("hostname", "hostname"),
        ("fqdn", "fqdn"),
        ("cloud_resource_id", "cloudResourceId"),
        ("device_id", "directoryDeviceId"),
        ("serial", "hardwareUuid"),
        ("ai_target_endpoint", "endpointUrl"),
    ):
        if value := _first(own, key):
            properties[target] = value
    if mac := _texts(m for r in own for m in (r.get("mac") or [])):
        properties["macAddresses"] = mac
    if ip := _texts(i for r in own for i in (r.get("ip") or [])):
        properties["ipAddresses"] = ip
    if properties:
        body["properties"] = properties
    return body


def opencrq_identity_index(assets: Iterable[Mapping[str, Any]]) -> dict[tuple[str, str], str]:
    """``{strong identity key: OpenCRQ supporting asset id}``; a key two OpenCRQ assets share is dropped."""
    seen: dict[tuple[str, str], set[str]] = {}
    for asset in assets:
        asset_id = _text(asset.get("id"))
        if not asset_id:
            continue
        props: dict[str, Any] = {}
        for block in ("properties", "manualProperties"):
            if isinstance(asset.get(block), Mapping):
                props.update({k: v for k, v in asset[block].items() if v not in (None, "", [])})
        if url := _text(asset.get("url")):
            props.setdefault("url", url)
        row = {target: props.get(source) for source, target in _OPENCRQ_PROPERTIES.items() if props.get(source)}
        for key in identity_keys(row):
            seen.setdefault(key, set()).add(asset_id)
    return {key: next(iter(ids)) for key, ids in seen.items() if len(ids) == 1}


def plan_opencrq_assets_outbound(
    assets: Mapping[str, Sequence[Mapping[str, Any]]],
    ids: Mapping[str, str],
    index: Mapping[tuple[str, str], str],
    filters: Mapping[str, Any] | None = None,
    names: Mapping[str, str] | None = None,
) -> OutboundPlan:
    """What a run writes (pure): ``bodies`` keyed on the XTM One asset id, each to create, update or link.

    - ``update``: the asset this sync already pushed (``ids``), whatever its name now;
    - ``linked``: a new asset whose strong identity key names exactly one OpenCRQ asset, pushed onto it;
    - ``create``: the rest, which OpenCRQ's matcher still resolves before inserting;
    - ``delete``: an asset this sync pushed that left XTM One or the filter (XTM One's observation only);
    - ``skipped``: an asset OpenCRQ is the only source of.

    A ``delete`` entry is keyed on the XTM One asset id; its preview name is the XTM One name when the
    asset only left the filter, else the OpenCRQ name of the supporting asset (*names*), else the id.
    """
    plan = OutboundPlan(platform="opencrq")
    wanted: set[str] = set()
    for asset_id, rows in assets.items():
        body = push_body(asset_id, rows)
        if body is None:
            plan.skipped.append(_first(rows, "name") or asset_id)
            continue
        if not any(outbound_row_matches(_RowView(r), dict(filters or {})) for r in rows if r.get("source") != OPENCRQ_SOURCE):
            continue
        wanted.add(asset_id)
        criticality = str(body.get("criticality") or "unknown")
        known = ids.get(asset_id)
        if known:
            body["supportingAssetId"] = known
            plan.update.append((known, body["name"], criticality))
        else:
            keys = sorted({k for r in rows for k in identity_keys(r)})
            matches = {index[k] for k in keys if k in index}
            if len(matches) == 1:
                target = next(iter(matches))
                body["supportingAssetId"] = target
                plan.update.append((target, body["name"], criticality))
                plan.linked.append((asset_id, target))
            else:
                plan.create.append((body["name"], criticality))
        plan.bodies[asset_id] = body
    for asset_id, supporting_id in ids.items():
        if asset_id not in wanted:
            plan.delete.append((asset_id, supporting_id))
            name = _first(assets.get(asset_id) or [], "name") or _text((names or {}).get(supporting_id))
            if name:
                plan.delete_names[asset_id] = name
    return plan


def opencrq_asset_names(assets: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """``{supporting asset id: name}`` of the OpenCRQ assets read, for the withdrawal preview."""
    return {i: n for a in assets if (i := _text(a.get("id"))) and (n := _text(a.get("name"), 200))}


class _RowView:
    """Attribute access on a record row, for :func:`outbound_row_matches` (it reads attributes)."""

    def __init__(self, row: Mapping[str, Any]) -> None:
        self._row = row

    def __getattr__(self, name: str) -> Any:
        if name in self._row:
            return self._row[name]
        raise AttributeError(name)


def push_input(bodies: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    return {"origin": "xtm_one", "assets": [dict(b) for b in bodies]}


def push_answers(result: Any) -> dict[str, tuple[str, str]]:
    """``{sourceAssetId: (supportingAssetId, outcome)}`` of one push answer; an entry with no id is dropped."""
    items = result.get("items") if isinstance(result, Mapping) else result
    out: dict[str, tuple[str, str]] = {}
    for item in items or []:
        if not isinstance(item, Mapping):
            continue
        source_id, supporting_id = _text(item.get("sourceAssetId")), _text(item.get("supportingAssetId"))
        if source_id and supporting_id:
            out[source_id] = (supporting_id, _text(item.get("outcome"), 20))
    return out


async def _served(base_url: str, headers: Any) -> tuple[bool, bool]:
    """``(asset push served, evidence push served)`` of the connected OpenCRQ, one manifest read (fail closed)."""
    from app.integrations.providers.opencrq.procedure_manifest import read_manifest
    from app.services.exposure_distribution_opencrq import EVIDENCE_PROCEDURE, EVIDENCE_WITHDRAW_PROCEDURE

    manifest = await read_manifest(base_url, headers)
    if manifest is None:
        return False, False
    assets = manifest.serves(PUSH_PROCEDURE) and manifest.serves(WITHDRAW_PROCEDURE)
    return assets, assets and manifest.serves(EVIDENCE_PROCEDURE) and manifest.serves(EVIDENCE_WITHDRAW_PROCEDURE)


async def _read_supporting_assets(base_url: str, headers: Any, tenant: str) -> tuple[list[dict[str, Any]], str | None]:
    """Every supporting asset of the tenant with its detail (identity properties), for the pre-check."""
    from app.integrations.providers.opencrq._common import _trpc

    items: list[dict[str, Any]] = []
    for page in range(1, MAX_PAGES + 1):
        result, err = await _trpc(
            base_url,
            headers,
            "supportingAssets.listSupportingAssets",
            "list supporting assets",
            input={"page": page, "limit": PAGE_SIZE, "sortDesc": False},
            tenant_id=tenant,
        )
        if err:
            return [], str(err)
        batch = [i for i in ((result or {}).get("items") or []) if isinstance(i, dict)]
        items.extend(batch)
        if len(batch) < PAGE_SIZE:
            break
    semaphore = asyncio.Semaphore(DETAIL_CONCURRENCY)

    async def one(item: dict[str, Any]) -> dict[str, Any]:
        async with semaphore:
            detail, err = await _trpc(
                base_url,
                headers,
                "supportingAssets.getSupportingAsset",
                "get supporting asset",
                input={"id": item.get("id")},
                tenant_id=tenant,
            )
        return {**item, **detail} if not err and isinstance(detail, dict) else item

    return list(await asyncio.gather(*(one(i) for i in items if i.get("id")))), None


async def _xtm_one_assets(db: AsyncSession, organization_id: uuid.UUID) -> dict[str, list[dict[str, Any]]]:
    """Every record of the organization grouped by its merged asset (a record not yet merged is its own asset)."""
    from app.services import organization_asset_records as records

    pairs: list[tuple[str, dict[str, Any]]] = []
    after: tuple[str, uuid.UUID] | None = None
    while True:
        batch = await records.asset_rows(db, organization_id, limit=records.MAX_BATCH, after=after)
        pairs.extend((str(r.asset_id or r.id), records.record_row(r)) for r in batch)
        if len(batch) < records.MAX_BATCH:
            break
        after = (batch[-1].name_key, batch[-1].id)
    return asset_rows_by_asset(pairs)


async def run_opencrq_assets_outbound(
    db: AsyncSession, sync: Any, ids: dict[str, str], *, user_id: uuid.UUID, apply: bool
) -> tuple[OutboundPlan, dict[str, str]]:
    """Plan and, with *apply*, push; refused with :data:`NEEDS_OPENCRQ` until the instance serves opencrq#669.

    With ``filters.findings`` on, the findings on the pushed assets follow them as OpenCRQ evidence
    (#4646, :mod:`app.services.exposure_distribution_opencrq`), written with *user_id*'s token (run as).
    """
    from app.integrations.providers.opencrq._common import _resolve_tenant, _trpc
    from app.services import exposure_distribution_opencrq as evidence
    from app.services import organization_context as org_context
    from app.services.organization_context_opencrq import _opencrq_connection

    connection = await _opencrq_connection(db, str(user_id))
    if isinstance(connection, str):
        return OutboundPlan(error=f"OpenCRQ: {connection}"), ids
    base_url, headers = connection
    serves_assets, serves_evidence = await _served(base_url, headers)
    if not serves_assets:
        return OutboundPlan(error=NEEDS_OPENCRQ), ids
    all_ids = ids
    ids, evidence_ids = evidence.split_ids(all_ids)
    filters = dict(getattr(sync, "filters", None) or {})
    tenant, err = await _resolve_tenant(base_url, headers, str(filters.get("tenant_id") or ""))
    if err:
        return OutboundPlan(error=f"OpenCRQ: {err}"[:500]), all_ids
    existing, err = await _read_supporting_assets(base_url, headers, tenant or "")
    if err:
        return OutboundPlan(error=f"OpenCRQ: {err}"[:500]), all_ids
    row = await org_context.current_version(db)
    organization_id = getattr(row, "organization_id", None) if row is not None else None
    assets = await _xtm_one_assets(db, organization_id) if organization_id else {}
    plan = plan_opencrq_assets_outbound(
        assets, ids, opencrq_identity_index(existing), filters, opencrq_asset_names(existing)
    )

    async def call(procedure: str, label: str, body: dict[str, Any]) -> tuple[Any, Any]:
        return await _trpc(base_url, headers, procedure, label, input=body, mutation=True, tenant_id=tenant or "")

    findings_on = evidence.enabled(filters)
    if not apply:
        if findings_on:
            planned = {a: str(b.get("supportingAssetId") or "") for a, b in plan.bodies.items()}
            ev_plan, _ = await evidence.run_evidence(
                db,
                organization_id=organization_id,
                filters=filters,
                assets=assets,
                pushed_assets=planned,
                previous=evidence_ids,
                trpc=call,
                serves=serves_evidence,
                apply=False,
            )
            plan.evidence = ev_plan.summary()
        return plan, all_ids

    out = dict(ids)
    errors: list[str] = []
    bodies = list(plan.bodies.values())
    for start in range(0, len(bodies), PUSH_BATCH):
        result, err = await _trpc(
            base_url,
            headers,
            PUSH_PROCEDURE,
            "push supporting assets",
            input=push_input(bodies[start : start + PUSH_BATCH]),
            mutation=True,
            tenant_id=tenant or "",
        )
        if err:
            errors.append(str(err))
            break
        for source_id, (supporting_id, _outcome) in push_answers(result).items():
            out[source_id] = supporting_id
    gone = [asset_id for asset_id, _ in plan.delete]
    if gone and not errors:
        _, err = await _trpc(
            base_url,
            headers,
            WITHDRAW_PROCEDURE,
            "withdraw pushed supporting assets",
            input={"origin": "xtm_one", "sourceAssetIds": gone},
            mutation=True,
            tenant_id=tenant or "",
        )
        if err:
            errors.append(str(err))
        else:
            for asset_id in gone:
                out.pop(asset_id, None)
    if errors:
        plan.error = "; ".join(errors)[:500]
    if findings_on and not errors:
        pushed = {a: out.get(a, "") for a in plan.bodies if a in out}
        ev_plan, evidence_ids = await evidence.run_evidence(
            db,
            organization_id=organization_id,
            filters=filters,
            assets=assets,
            pushed_assets=pushed,
            previous=evidence_ids,
            trpc=call,
            serves=serves_evidence,
            apply=True,
        )
        plan.evidence = ev_plan.summary()
    elif evidence_ids and not findings_on and not errors and serves_evidence:
        # Findings switched off: XTM One withdraws what it pushed, never another source's report.
        ev_plan = evidence.EvidencePlan(withdraw=list(evidence_ids))
        for start in range(0, len(ev_plan.withdraw), evidence.PUSH_BATCH):
            keys = ev_plan.withdraw[start : start + evidence.PUSH_BATCH]
            _, err = await call(
                evidence.EVIDENCE_WITHDRAW_PROCEDURE,
                "withdraw evidence",
                {"origin": "xtm_one", "findings": [evidence.withdraw_item(k) for k in keys]},
            )
            if err:
                ev_plan.error = str(err)[:500]
                break
            for key in keys:
                evidence_ids.pop(key, None)
        plan.evidence = ev_plan.summary()
    return plan, {**out, **evidence_ids}
