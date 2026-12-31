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
import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from typing import Any
from urllib.parse import quote, urlsplit

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.inventory.outbound import OutboundPlan, outbound_row_matches
from app.services.organization.profile import stated_criticality, upgrade_legacy_owner

logger = logging.getLogger(__name__)

#: The OpenCRQ push procedure of opencrq#669: a batch upsert resolved through the identity matcher.
PUSH_PROCEDURE = "supportingAssets.upsertPushedAssets"
#: Its withdrawal: removes XTM One's observation of each asset, never another source's.
WITHDRAW_PROCEDURE = "supportingAssets.withdrawPushedAssets"
#: Where each pushed asset lives now (OpenCRQ-Platform/opencrq#769): a merge moves XTM One's observation
#: onto the survivor, so a stored id merged away is re-pointed from it before the run writes.
RESOLVE_PROCEDURE = "supportingAssets.resolvePushedAssets"
#: Why a run refuses on an instance that does not serve :data:`PUSH_PROCEDURE` taking ``sameAs``.
NEEDS_OPENCRQ = (
    f"needs OpenCRQ with {PUSH_PROCEDURE} taking sameAs (OpenCRQ-Platform/opencrq#669, #767): "
    "the push would otherwise duplicate the assets OpenCRQ already holds"
)
#: Connector records named in ``sameAs`` per pushed asset (the OpenCRQ input caps it at 32).
SAME_AS_MAX = 32
#: The source this module never pushes back (rows read from OpenCRQ, #4193).
OPENCRQ_SOURCE = "opencrq"
#: Assets per push call, supporting assets per list page, list pages read at most (#3923).
PUSH_BATCH = 200
#: Most characters of the encoded ``input`` query string one :data:`RESOLVE_PROCEDURE` call sends (#5223):
#: a tRPC query is a GET, and 200 ids overran the 8 KB request line of OpenCRQ's ingress (HTTP 414).
RESOLVE_QUERY_BUDGET = 4000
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
#: The OS inputs of :data:`PUSH_PROCEDURE` (OpenCRQ-Platform/opencrq#1044) -> the inventory field each carries (#6497).
OS_INPUTS: dict[str, str] = {"operatingSystem": "os_family", "osVersion": "os_version"}
#: The date inputs of :data:`PUSH_PROCEDURE` (OpenCRQ-Platform/opencrq#1097), first then last seen (#7460).
SEEN_INPUTS: tuple[str, str] = ("firstSeenAt", "lastSeenAt")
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
    """``{XTM One asset id: its records' rows}`` from ``(asset id, row)`` pairs, in the order read.

    A device id that is only the own id of a record of the asset (#7442) is left out: never pushed as the directory's.
    """
    from app.services.inventory import asset_identity as identity

    out: dict[str, list[dict[str, Any]]] = {}
    for asset_id, row in records:
        if asset_id:
            out.setdefault(str(asset_id), []).append(dict(row))
    for rows in out.values():
        own = identity.own_record_ids([identity.section_record("assets", row) for row in rows])
        for row in rows:
            if identity.normalize_identifier("device_id", row.get("device_id")) in own:
                row["device_id"] = ""
    return out


def _first(rows: Sequence[Mapping[str, Any]], key: str, *, skip: Iterable[str] = ("",)) -> str:
    skipped = set(skip)
    for row in rows:
        value = _text(row.get(key))
        if value not in skipped:
            return value
    return ""


class MergedAssets(dict[str, list[dict[str, Any]]]):
    """``{XTM One asset id: its records' rows}`` with the per-field source precedence the organization set."""

    def __init__(
        self,
        rows: Mapping[str, list[dict[str, Any]]] | None = None,
        precedence: Mapping[str, Sequence[str]] | None = None,
    ) -> None:
        super().__init__(rows or {})
        self.precedence: dict[str, Sequence[str]] = dict(precedence or {})


def precedence_of(assets: Mapping[str, Any]) -> Mapping[str, Sequence[str]]:
    """The source precedence *assets* were read with; empty (the inventory's defaults) for a plain mapping."""
    return assets.precedence if isinstance(assets, MergedAssets) else {}


def _merged_os(
    rows: Sequence[Mapping[str, Any]], inputs: Collection[str], precedence: Mapping[str, Sequence[str]] | None
) -> dict[str, str]:
    """The :data:`OS_INPUTS` among *inputs*, each the value the inventory's own precedence picks (#6497)."""
    wanted = {target: name for target, name in OS_INPUTS.items() if target in inputs}
    if not wanted:
        return {}
    from app.services.inventory import asset_identity as identity

    resolved = identity.resolve_fields(
        [
            identity.SourceRecord(
                source=_text(row.get("source")),
                external_id=_text(row.get("external_id")) or f"row-{index}",
                fields={name: row[name] for name in wanted.values() if name in row},
                last_seen=identity._row_last_seen(row.get("last_seen")),
            )
            for index, row in enumerate(rows)
        ],
        precedence=precedence,
    )
    out = {target: _text(resolved[name].value, 200) for target, name in wanted.items() if name in resolved}
    return {target: value for target, value in out.items() if value and value != "unknown"}


def _merged_seen(rows: Sequence[Mapping[str, Any]], inputs: Collection[str]) -> dict[str, str]:
    """The :data:`SEEN_INPUTS` among *inputs*: when the sources of *rows* first and last saw the asset (#7460).

    ISO 8601 with its zone: OpenCRQ refuses the whole batch on any other text, so a date nobody can read is left out.
    """
    from app.services.inventory import asset_identity as identity

    span = identity.seen_span((row.get("first_seen"), row.get("last_seen")) for row in rows)
    return {
        target: seen.isoformat() for target, seen in zip(SEEN_INPUTS, span, strict=True) if seen and target in inputs
    }


def push_body(
    asset_id: str,
    rows: Sequence[Mapping[str, Any]],
    inputs: Collection[str] = (),
    precedence: Mapping[str, Sequence[str]] | None = None,
) -> dict[str, Any] | None:
    """One merged XTM One asset as a :data:`PUSH_PROCEDURE` entry; ``None`` when OpenCRQ is its only source.

    The rows of the asset's other sources come first, so a value OpenCRQ itself reported never
    outranks what XTM One holds from elsewhere. ``unknown`` is never sent as a statement.

    *inputs*: the :data:`OS_INPUTS` and :data:`SEEN_INPUTS` the connected OpenCRQ declares
    (:func:`served_features`), sent only then: the OS name and version picked with the inventory's source
    precedence (*precedence* over its defaults, #6497), the dates merged over the same rows (#7460).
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
    criticality = _first([{"criticality": stated_criticality(r)} for r in own], "criticality", skip=("", "unknown"))
    if criticality in CRITICALITIES:
        body["criticality"] = criticality
    exposure = _first(own, "internet_facing", skip=("", "unknown"))
    if exposure in EXPOSURE:
        body["exposure"] = EXPOSURE[exposure]
    # The asset owner alone (#5583): never a device user, never the retired ``owner`` text of an endpoint source.
    if owner := _first([upgrade_legacy_owner(dict(r)) for r in own], "asset_owner"):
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
    body.update(_merged_seen(own, inputs))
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
    properties.update(_merged_os(own, inputs, precedence))
    if properties:
        body["properties"] = properties
    if same_as := same_as_records(own):
        body["sameAs"] = same_as
    return body


def same_as_records(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, str]]:
    """The connector records behind a merged asset, as ``sameAs`` entries (#5186, OpenCRQ-Platform/opencrq#767).

    XTM One reads the same OpenAEV (and other) assets OpenCRQ's connectors read: a record's ``source`` and
    ``external_id`` are the connector family and that connector's own id, the join OpenCRQ resolves before
    any matcher tier. A record with no ``external_id`` (typed by hand) names nothing.
    """
    out: dict[tuple[str, str], dict[str, str]] = {}
    for row in rows:
        source = _text(row.get("source"), 64).casefold()
        external_id = _text(row.get("external_id"), 256)
        if source and external_id and source != OPENCRQ_SOURCE:
            out.setdefault((source, external_id), {"source": source, "sourceAssetId": external_id})
    return list(out.values())[:SAME_AS_MAX]


def opencrq_identity_index(assets: Iterable[Mapping[str, Any]]) -> dict[tuple[str, str], str]:
    """``{strong identity key: OpenCRQ supporting asset id}``; a key two OpenCRQ assets share is dropped.

    Besides the identity properties, each connector source of the asset is a key
    ``("record:<source>", <its id>)`` (#5186): the OpenAEV record OpenCRQ holds under the same id XTM One
    read it under, the one deterministic join between the two.
    """
    seen: dict[tuple[str, str], set[str]] = {}
    for asset in assets:
        asset_id = _text(asset.get("id"))
        if not asset_id:
            continue
        for source in asset.get("sources") or []:
            # A connector source names its family (``source``); XTM One's and a person's own carry none.
            if not isinstance(source, Mapping):
                continue
            slug = _text(source.get("source"), 64).casefold()
            source_asset_id = _text(source.get("sourceAssetId"), 256)
            if slug and source_asset_id:
                seen.setdefault((f"record:{slug}", source_asset_id), set()).add(asset_id)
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
    inputs: Collection[str] = (),
) -> OutboundPlan:
    """What a run writes (pure): ``bodies`` keyed on the XTM One asset id, each to create, update or link.

    - ``update``: the asset this sync already pushed (``ids``), whatever its name now;
    - ``linked``: a new asset whose strong identity key names exactly one OpenCRQ asset, pushed onto it;
    - ``create``: the rest, which OpenCRQ's matcher still resolves before inserting;
    - ``delete``: an asset this sync pushed that left XTM One or the filter (XTM One's observation only);
    - ``skipped``: an asset OpenCRQ is the only source of.

    A ``delete`` entry is keyed on the XTM One asset id; its preview name is the XTM One name when the
    asset only left the filter, else the OpenCRQ name of the supporting asset (*names*), else the id.
    *inputs* are the optional inputs OpenCRQ declares (:func:`push_body`).
    """
    precedence = precedence_of(assets)
    plan = OutboundPlan(platform="opencrq")
    wanted: set[str] = set()
    for asset_id, rows in assets.items():
        body = push_body(asset_id, rows, inputs, precedence)
        if body is None:
            plan.skipped.append(_first(rows, "name") or asset_id)
            continue
        if not any(
            outbound_row_matches(_RowView(r), dict(filters or {})) for r in rows if r.get("source") != OPENCRQ_SOURCE
        ):
            continue
        wanted.add(asset_id)
        criticality = str(body.get("criticality") or "unknown")
        known = ids.get(asset_id)
        if known:
            body["supportingAssetId"] = known
            plan.update.append((known, body["name"], criticality))
        else:
            records = [(f"record:{s['source']}", s["sourceAssetId"]) for s in body.get("sameAs") or []]
            by_record = {index[k] for k in records if k in index}
            keys = sorted({k for r in rows for k in identity_keys(r)})
            # The connector record OpenCRQ holds is the join; a strong key only when no record names one.
            matches = by_record or {index[k] for k in keys if k in index}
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


def repoint_stored_ids(
    ids: Mapping[str, str], held: Iterable[str], resolved: Mapping[str, str]
) -> tuple[dict[str, str], list[tuple[str, str, str]], list[tuple[str, str]]]:
    """The stored ids as OpenCRQ holds them now (pure): ``(ids, repointed, missing)``.

    *held* is every supporting asset id OpenCRQ holds; *resolved* is ``{XTM One asset id: supporting asset id}``
    as :data:`RESOLVE_PROCEDURE` answers it (empty on an OpenCRQ that does not serve it). A stored id
    OpenCRQ merged into another asset is re-pointed to it (``repointed``); one OpenCRQ no longer holds and
    no redirect names is dropped (``missing``), so the plan matches the asset again instead of updating
    an id that is gone and the run never creates before that match.
    """
    held_ids = set(held)
    out: dict[str, str] = {}
    repointed: list[tuple[str, str, str]] = []
    missing: list[tuple[str, str]] = []
    for asset_id, stored in ids.items():
        now = resolved.get(asset_id)
        if now and now != stored and now in held_ids:
            out[asset_id] = now
            repointed.append((asset_id, stored, now))
        elif stored in held_ids:
            out[asset_id] = stored
        else:
            missing.append((asset_id, stored))
    return out, repointed, missing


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


def accepts_same_as(manifest: Any) -> bool:
    """Whether the OpenCRQ *manifest*'s :data:`PUSH_PROCEDURE` input takes ``sameAs`` (OpenCRQ-Platform/opencrq#767).

    An OpenCRQ without it cannot join a pushed application onto the asset its OpenAEV connector holds, and
    the push would duplicate it (#5186): such an instance is refused like one without the procedure.
    """
    procedures = getattr(manifest, "procedures", None) or {}
    entry = procedures.get(PUSH_PROCEDURE) if isinstance(procedures, Mapping) else None
    return isinstance(entry, Mapping) and _schema_names(entry.get("input"), "sameAs", 0)


def _schema_names(schema: Any, name: str, depth: int) -> bool:
    """Whether a JSON schema declares property *name* anywhere within a dozen levels."""
    if depth > 12:
        return False
    if isinstance(schema, Mapping):
        props = schema.get("properties")
        if isinstance(props, Mapping) and name in props:
            return True
        return any(_schema_names(v, name, depth + 1) for v in schema.values())
    if isinstance(schema, list):
        return any(_schema_names(v, name, depth + 1) for v in schema)
    return False


async def _serves(base_url: str, headers: Any, procedure: str) -> bool:
    """Whether the connected OpenCRQ serves *procedure* (fail closed)."""
    from app.integrations.providers.opencrq.procedure_manifest import read_manifest

    manifest = await read_manifest(base_url, headers)
    return manifest is not None and manifest.serves(procedure)


def asset_inputs(manifest: Any) -> frozenset[str]:
    """The :data:`OS_INPUTS` and :data:`SEEN_INPUTS` the *manifest*'s :data:`PUSH_PROCEDURE` input declares."""
    procedures = getattr(manifest, "procedures", None) or {}
    entry = procedures.get(PUSH_PROCEDURE) if isinstance(procedures, Mapping) else None
    if not isinstance(entry, Mapping):
        return frozenset()
    return frozenset(name for name in (*OS_INPUTS, *SEEN_INPUTS) if _schema_names(entry.get("input"), name, 0))


async def served_features(base_url: str, headers: Any) -> tuple[bool, bool, frozenset[str], frozenset[str]]:
    """``(asset push, evidence push, optional evidence inputs, optional asset inputs)`` OpenCRQ serves, one read.

    Fail closed. The third is the optional inputs its evidence push names (``weakness``, opencrq#762; ``cwes`` and
    the versions, opencrq#788): an older OpenCRQ refuses an input it does not know, and one refused item fails the
    whole batch, so only those are sent. The fourth is the same for its asset push (:func:`asset_inputs`).
    """
    from app.integrations.providers.opencrq.procedure_manifest import read_manifest
    from app.services.exposure_distribution_opencrq import (
        EVIDENCE_PROCEDURE,
        EVIDENCE_WITHDRAW_PROCEDURE,
        evidence_inputs,
    )

    manifest = await read_manifest(base_url, headers)
    if manifest is None:
        return False, False, frozenset(), frozenset()
    assets = manifest.serves(PUSH_PROCEDURE) and manifest.serves(WITHDRAW_PROCEDURE) and accepts_same_as(manifest)
    evidence = assets and manifest.serves(EVIDENCE_PROCEDURE) and manifest.serves(EVIDENCE_WITHDRAW_PROCEDURE)
    return (
        assets,
        evidence,
        evidence_inputs(manifest) if evidence else frozenset(),
        asset_inputs(manifest) if assets else frozenset(),
    )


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


def _resolve_input(asset_ids: Sequence[str]) -> dict[str, Any]:
    return {"origin": "xtm_one", "sourceAssetIds": list(asset_ids)}


def resolve_query_length(asset_ids: Sequence[str]) -> int:
    """Characters of the ``input`` query parameter a :data:`RESOLVE_PROCEDURE` call for *asset_ids* sends.

    Every character outside the unreserved set counts percent-encoded (a space as ``%20``), the longest
    form any client sends, so the measure never undercounts.
    """
    return len(quote(json.dumps(_resolve_input(asset_ids), default=str), safe=""))


def resolve_batches(asset_ids: Sequence[str], budget: int = RESOLVE_QUERY_BUDGET) -> list[list[str]]:
    """*asset_ids* cut so each call's encoded query stays within *budget* and :data:`PUSH_BATCH` (#5223).

    Pure. Every id lands in exactly one batch, in order; an id too long for the budget alone still
    goes, alone, so nothing is silently skipped.
    """
    batches: list[list[str]] = []
    current: list[str] = []
    for asset_id in asset_ids:
        # Measured on the exact input _trpc encodes; a batch holds at most PUSH_BATCH ids, so this stays cheap.
        if current and (len(current) >= PUSH_BATCH or resolve_query_length([*current, asset_id]) > budget):
            batches.append(current)
            current = []
        current.append(asset_id)
    if current:
        batches.append(current)
    return batches


async def _resolve_pushed(
    base_url: str, headers: Any, tenant: str, asset_ids: Sequence[str]
) -> tuple[dict[str, str], str | None]:
    """``{XTM One asset id: supporting asset id}`` OpenCRQ answers for *asset_ids* (:data:`RESOLVE_PROCEDURE`).

    The procedure is a tRPC query (a GET), so the ids go in batches sized by :func:`resolve_batches`.
    """
    from app.integrations.providers.opencrq._common import _trpc

    out: dict[str, str] = {}
    for batch in resolve_batches(asset_ids):
        result, err = await _trpc(
            base_url,
            headers,
            RESOLVE_PROCEDURE,
            "resolve pushed supporting assets",
            input=_resolve_input(batch),
            tenant_id=tenant,
        )
        if err:
            return {}, str(err)
        for source_id, (supporting_id, _outcome) in push_answers(result).items():
            out[source_id] = supporting_id
    return out, None


async def _withdraw_assets(
    call: Callable[[str, str, dict[str, Any]], Awaitable[tuple[Any, Any]]],
    gone: Sequence[str],
    out: dict[str, str],
    plan: OutboundPlan,
) -> str:
    """Withdraw *gone* in slices of :data:`PUSH_BATCH` (#5577: OpenCRQ caps ``sourceAssetIds`` at 200).

    Each slice's ids leave *out* once its call succeeds and count in ``plan.withdrawn``; the first failed
    slice stops the withdrawal and its error is answered, so *out* keeps only the ids still to withdraw.
    """
    for start in range(0, len(gone), PUSH_BATCH):
        batch = list(gone[start : start + PUSH_BATCH])
        _, err = await call(
            WITHDRAW_PROCEDURE, "withdraw pushed supporting assets", {"origin": "xtm_one", "sourceAssetIds": batch}
        )
        if err:
            return str(err)
        for asset_id in batch:
            out.pop(asset_id, None)
        plan.withdrawn += len(batch)
    return ""


async def _xtm_one_assets(db: AsyncSession, organization_id: uuid.UUID) -> MergedAssets:
    """Every record of the organization grouped by its merged asset (a record not yet merged is its own asset),
    with the organization's source precedence."""
    from app.services.inventory import asset_records as records

    pairs: list[tuple[str, dict[str, Any]]] = []
    after: tuple[str, uuid.UUID] | None = None
    while True:
        batch = await records.asset_rows(db, organization_id, limit=records.MAX_BATCH, after=after)
        pairs.extend((str(r.asset_id or r.id), records.record_row(r)) for r in batch)
        if len(batch) < records.MAX_BATCH:
            break
        after = (batch[-1].name_key, batch[-1].id)
    _key_order, precedence = await records._settings(db, organization_id)
    return MergedAssets(asset_rows_by_asset(pairs), precedence)


async def run_opencrq_assets_outbound(
    db: AsyncSession, sync: Any, ids: dict[str, str], *, user_id: uuid.UUID, apply: bool
) -> tuple[OutboundPlan, dict[str, str]]:
    """Plan and, with *apply*, push; refused with :data:`NEEDS_OPENCRQ` until the instance serves opencrq#669.

    The inventory push carries no finding (#5082): the findings go out with the module's findings push
    (:mod:`app.services.exposure_findings_push`), a sync of its own.
    """
    from app.integrations.providers.opencrq._common import _resolve_tenant, _trpc
    from app.services import exposure_distribution_opencrq as evidence
    from app.services.inventory.opencrq_primary_assets import _opencrq_connection
    from app.services.organization import profile as org_context

    connection = await _opencrq_connection(db, str(user_id))
    if isinstance(connection, str):
        return OutboundPlan(error=f"OpenCRQ: {connection}"), ids
    base_url, headers = connection
    serves_assets, serves_evidence, _evidence_inputs, inputs = await served_features(base_url, headers)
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
    resolved: dict[str, str] = {}
    if ids and await _serves(base_url, headers, RESOLVE_PROCEDURE):
        resolved, err = await _resolve_pushed(base_url, headers, tenant or "", list(ids))
        if err:
            return OutboundPlan(error=f"OpenCRQ: {err}"[:500]), all_ids
    stored = ids
    ids, repointed, missing = repoint_stored_ids(stored, (_text(a.get("id")) for a in existing), resolved)
    row = await org_context.current_version(db)
    organization_id = getattr(row, "organization_id", None) if row is not None else None
    assets = await _xtm_one_assets(db, organization_id) if organization_id else MergedAssets()
    plan = plan_opencrq_assets_outbound(
        assets, ids, opencrq_identity_index(existing), filters, opencrq_asset_names(existing), inputs
    )
    plan.repointed, plan.missing = repointed, missing

    async def call(procedure: str, label: str, body: dict[str, Any]) -> tuple[Any, Any]:
        return await _trpc(base_url, headers, procedure, label, input=body, mutation=True, tenant_id=tenant or "")

    if not apply:
        return plan, all_ids

    out = dict(ids)
    errors: list[str] = []
    pushed = True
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
            pushed = False
            break
        for source_id, (supporting_id, _outcome) in push_answers(result).items():
            out[source_id] = supporting_id
    if pushed:
        err = await _withdraw_assets(call, [asset_id for asset_id, _ in plan.delete], out, plan)
        if err:
            errors.append(err)
    if errors:
        plan.error = "; ".join(errors)[:500]
    # #5577: a failed asset withdrawal no longer skips the evidence withdrawal; only a failed push does.
    if evidence_ids and pushed and serves_evidence:
        # #5082: evidence an inventory sync pushed before the findings push was its own sync (the migration moves
        # these keys to the findings sync; any left here is withdrawn), never another source's report.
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
