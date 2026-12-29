# SPDX-License-Identifier: Apache-2.0

"""CTEM Cases: the hosts a case is validated on, recorded as case assets (#2395).

A case's assets came only from its member issues. When the loop validates a
case on hosts it chose itself (a hostname matched on the product name), the
validation's ``run_order`` named them as free text and the case read answered
no asset while its validation and remediation options named two. This module
records them with their provenance:

- :func:`resolve_names`: the canonical assets (``organization_assets``) a
  ``run_order`` name resolves to, by the folded name, with their sources;
- :func:`attach_run_order`: the validation entry's ``assets`` (each with
  ``provenance`` ``name_match_inferred``) and ``unresolved`` names;
- :func:`attached_assets`: the assets every validation of a case attached,
  newest first, one per asset;
- :func:`merged_assets` and :func:`with_attached`: the case read's ``assets``
  and the case page's affected assets, the issues' own assets first;
- :func:`complete_gate_ask`: the ``Assets:`` line of a remediation or mobilize
  gate card, so a hostname match is shown as inferred;
- :func:`enrich_source_ids`: the module ids of rows stored before #2448;
- :func:`enrich_owners`: the inventory ``asset_owner`` (and ``device_user`` when a
  source reports it) of each inventory row, read at answer time (#4829);
- :func:`resolve_named_rows`: the inventory id and module ids of the rows the
  issues name (#2492), resolved at read time; a name several inventory assets
  carry is marked ``ambiguous`` with its match count, never guessed (#4417);
- :func:`drop_ambiguous_names`: the case-level "not in the inventory" hosts
  without those several inventory assets carry (#4417);
- :func:`inventory_names`, :func:`fold_names` and :func:`fold_issue` (#4295): the
  names an issue gives one host (its record name, its hostname, its FQDN) folded
  to that inventory asset, once, with the other names as ``asset_aliases``;
- :func:`name_candidates` (#6596): the assets a name matches, the one lookup behind the
  title, the owner ratio and the asset list of a case;
- :func:`repair_case_asset_aliases`: how many open cases fold one inventory
  asset named twice at read (nothing is stored), the cached views refreshed
  (apply) and a post-state check of the fold (#4351).

A row's ``asset_id`` is the CTEM inventory id (``organization_assets.id``,
``id_space`` ``inventory``), never a module id: the module ids are its
``source_ids`` ``[{source, external_id}]`` (#2448), so an agent compares an
OpenAEV or OpenCTI id with ``source_ids[].external_id``.

Never a guessed asset: a name that matches no asset, or several, is kept as
unresolved and attaches nothing.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections import ChainMap
from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.core.card_leads import ASSETS_LEAD

logger = logging.getLogger(__name__)

#: Where a case asset comes from.
PROVENANCE_ISSUE = "issue"
PROVENANCE_INVENTORY = "inventory"
PROVENANCE_INFERRED = "name_match_inferred"
PROVENANCE_ANALYST = "analyst"
#: #6306: a host the case's own evidence requests name, which no member issue names.
PROVENANCE_DECISION = "decision"
#: The id space of a row's ``asset_id`` (#2448): the CTEM inventory, never a module.
ID_SPACE = "inventory"
#: ``asset_count_source`` when the attached assets are the only count.
ATTACHED_SOURCE = "attached"
#: The most attached assets a case read serves.
MAX_ATTACHED = 50
_WORDS: dict[str, str] = {
    PROVENANCE_ISSUE: "named by an issue",
    PROVENANCE_INVENTORY: "running the product in the inventory",
    PROVENANCE_INFERRED: "inferred from a name match",
    PROVENANCE_ANALYST: "attached by an analyst",
    PROVENANCE_DECISION: "named in a decision of the case",
}
_MAX_LINE_ASSETS = 10
_MAX_CONTEXT_CHARS = 800


def asset_key(value: object) -> str:
    """A name folded as ``organization_assets.name_key`` stores it (pure).

    The one identity of an asset name: the case's ``assets`` list and its counts
    (``ctem_cases.aggregates``) both fold with it, so they never disagree (#2860).
    """
    return " ".join(str(value or "").split()).casefold()


#: The most inventory ids an ambiguous name keeps (#4417): the count is whole, the ids are a sample.
AMBIGUOUS_IDS_CAP = 10

#: #5928: the characters a loose name match drops: apostrophes (straight and curly), hyphens, spaces.
_LOOSE_DROPPED: tuple[str, ...] = (" ", "'", "\u2019", "\u2018", "`", "-", "\u2010", "\u2011")


def loose_key(value: object) -> str:
    """*value* folded as :func:`asset_key`, without apostrophes, hyphens or spaces (pure, #5928).

    ``X\u2019s Laptop`` and ``Xs-Laptop`` are one host written two ways (a free-text display name
    against a hostname): both fold to ``xslaptop``. Used only when the exact name matches nothing.
    """
    folded = asset_key(value)
    for char in _LOOSE_DROPPED:
        folded = folded.replace(char, "")
    return folded


def _loose_column(column: Any) -> Any:
    """The SQL of :func:`loose_key` over a stored ``name_key`` (already folded)."""
    from sqlalchemy import func

    for char in _LOOSE_DROPPED:
        column = func.replace(column, char, "")
    return column


async def lookup_names(
    db: AsyncSession, organization_id: uuid.UUID | None, names: Iterable[str]
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]] | None:
    """Per folded name, the one asset it names, and apart the names several assets carry (#4417).

    ``(single, ambiguous)``: *single* maps a name to ``{asset_id, name, sources, source_ids}`` as
    :func:`resolve_names` answers it; *ambiguous* maps a name that matches several assets to
    ``{count, asset_ids}`` (``asset_ids`` capped at :data:`AMBIGUOUS_IDS_CAP`), never one guessed
    match. A name no asset carries is in neither. ``None`` when the store cannot be read.

    #5928: a name no asset carries exactly is matched again without apostrophes, hyphens and
    spaces (:func:`loose_key`), so ``X\u2019s Laptop`` resolves to ``Xs-Laptop``; the answer stays
    keyed by the name as asked, and several loose matches are ambiguous, never guessed.

    #6627: a name no asset shows is matched on the source records' names, so a case opened on the name a
    computer had before its EDR recorded it again still finds its asset (:func:`matches_of_names`).
    """
    keys = _name_keys(names)
    if not keys or organization_id is None:
        return None
    try:
        async with db.begin_nested():
            by_key = await matches_of_names(db, organization_id, keys)
            single = {k: v[0] for k, v in by_key.items() if len(v) == 1}
            ids = await _source_ids(db, [r[0] for r in single.values()]) if single else {}
    except Exception:  # the store never breaks a validation write
        logger.info("CTEM case asset resolution unavailable", exc_info=True)
        return None
    resolved = {
        k: {
            "asset_id": str(r[0]),
            "name": str(r[1]),
            "sources": sorted({s["source"] for s in ids.get(str(r[0]), [])}),
            "source_ids": ids.get(str(r[0]), []),
        }
        for k, r in single.items()
    }
    ambiguous = {
        k: {"count": len(v), "asset_ids": sorted(str(r[0]) for r in v)[:AMBIGUOUS_IDS_CAP]}
        for k, v in by_key.items()
        if len(v) > 1
    }
    return resolved, ambiguous


def _name_keys(names: Iterable[str]) -> list[str]:
    """The folded *names*, each once (pure)."""
    return list(dict.fromkeys(asset_key(n)[:300] for n in names if asset_key(n)))


async def matches_of_names(
    db: AsyncSession,
    organization_id: uuid.UUID,
    names: Iterable[str],
    *,
    shown_first: bool = False,
    strict: bool = False,
) -> dict[str, list[Any]]:
    """Per folded name, every asset it names, ``(id, name, ...)`` each: the one rule of a case's names (#6705).

    The page, the running versions, the "version not read" marker and the closes all read it. The name an asset
    shows wins, then that name without apostrophes, hyphens and spaces (#5928), then the names of its source
    records (#6627): a former name another computer shows today is that computer's.

    *shown_first* reads the shown names alone first, on their index, and the rest only for the names left: the
    same answer, in one light statement for a case whose devices kept their names. *strict* raises when the source
    records cannot be read, for a caller that closes: a device not found is never one the inventory does not hold.
    """
    from app.models.organization_asset import OrganizationAsset

    asset = OrganizationAsset
    columns = select(asset.id, asset.name, asset.name_key).where(asset.organization_id == organization_id)
    left = _name_keys(names)
    by_key: dict[str, list[Any]] = {}
    if left and shown_first:
        for row in (await db.execute(columns.where(asset.name_key.in_(left)))).all():
            by_key.setdefault(str(row[2]), []).append(row)
        left = [k for k in left if k not in by_key]
    if not left:
        return by_key
    loose_keys = list(dict.fromkeys(k for k in (loose_key(key) for key in left) if k))
    # One read for the exact and the loose keys: the page stays at one name lookup (#2492).
    rows = await db.execute(columns.where(or_(asset.name_key.in_(left), _loose_column(asset.name_key).in_(loose_keys))))
    by_key |= _matches_by_key(left, rows.all())
    if left := [k for k in left if k not in by_key]:
        by_key |= await _record_names(db, organization_id, left, strict=strict)
    return by_key


def _matches_by_key(keys: list[str], rows: Iterable[Any]) -> dict[str, list[Any]]:
    """Per asked name key, the assets it names: exact ``name_key`` first, else its :func:`loose_key` (#5928, pure)."""
    rows = list(rows)
    by_key: dict[str, list[Any]] = {}
    asked = set(keys)
    for row in rows:
        if str(row[2]) in asked:
            by_key.setdefault(str(row[2]), []).append(row)
    wanted: dict[str, list[str]] = {}
    for key in keys:
        if key not in by_key and (loose := loose_key(key)):
            wanted.setdefault(loose, []).append(key)
    if not wanted:
        return by_key
    seen: set[tuple[str, str]] = set()
    for row in rows:
        for key in wanted.get(loose_key(row[2]), ()):
            if (key, str(row[0])) not in seen:
                seen.add((key, str(row[0])))
                by_key.setdefault(key, []).append(row)
    return by_key


async def resolve_names(
    db: AsyncSession, organization_id: uuid.UUID | None, names: Iterable[str]
) -> dict[str, dict[str, Any]] | None:
    """Per folded name, the one canonical asset it names: ``{asset_id, name, sources, source_ids}``.

    A name that matches several assets is left out (ambiguous, never guessed; :func:`lookup_names`
    names them apart). ``None`` when the store cannot be read: the caller then flags nothing.
    """
    found = await lookup_names(db, organization_id, names)
    return None if found is None else found[0]


async def drop_ambiguous_names(
    db: AsyncSession, organization_id: uuid.UUID | None, names: Iterable[Any] | None
) -> list[str]:
    """The *names* without those several inventory assets carry (#4417).

    The case-level "not in the inventory" list names hosts the inventory lacks: a host two
    unreconciled source records carry is held, so it is never listed missing. The order and
    spelling are kept; a store that cannot be read keeps every name.
    """
    listed = [str(n) for n in names or () if str(n or "").strip()]
    if not listed:
        return listed
    found = await lookup_names(db, organization_id, listed)
    if found is None or not found[1]:
        return listed
    return [n for n in listed if asset_key(n)[:300] not in found[1]]


async def _source_ids(db: AsyncSession, asset_ids: Iterable[Any]) -> dict[str, list[dict[str, str]]]:
    """Per inventory asset id, its source records ``[{source, external_id}]``, sorted (#2448)."""
    from app.models.organization_asset import OrganizationAssetSource

    wanted = list(asset_ids)
    if not wanted:
        return {}
    found = (
        await db.execute(
            select(
                OrganizationAssetSource.asset_id, OrganizationAssetSource.source, OrganizationAssetSource.external_id
            ).where(OrganizationAssetSource.asset_id.in_(wanted))
        )
    ).all()
    out: dict[str, list[dict[str, str]]] = {}
    for asset_id, source, external_id in found:
        if not source or not external_id:
            continue
        pair = {"source": str(source), "external_id": str(external_id)}
        kept = out.setdefault(str(asset_id), [])
        if pair not in kept:
            kept.append(pair)
    return {k: sorted(v, key=lambda p: (p["source"], p["external_id"])) for k, v in out.items()}


async def enrich_source_ids(db: AsyncSession, rows: Iterable[Any] | None) -> None:
    """Fill ``source_ids`` and ``id_space`` on the *rows* with an ``asset_id`` stored without them (#2448).

    A validation written before #2448 kept the source names only: its module ids
    are read from the inventory at read time, so no stored validation is migrated.
    Never fails a read: a store that cannot be read leaves the rows as they are.
    """
    targets = [r for r in rows or () if isinstance(r, dict) and r.get("asset_id")]
    for row in targets:
        row.setdefault("id_space", ID_SPACE)
    missing: list[uuid.UUID] = []
    for row in targets:
        if "source_ids" in row:
            continue
        try:
            missing.append(uuid.UUID(str(row["asset_id"])))
        except ValueError:
            row["source_ids"] = []
    if not missing:
        return
    try:
        async with db.begin_nested():
            ids = await _source_ids(db, list(dict.fromkeys(missing)))
    except Exception:  # a read is served whatever the inventory answers
        logger.info("CTEM case asset source ids unavailable", exc_info=True)
        return
    for row in targets:
        if "source_ids" not in row:
            row["source_ids"] = ids.get(str(row["asset_id"]), [])
            row.setdefault("sources", sorted({s["source"] for s in row["source_ids"]}))


async def enrich_owners(db: AsyncSession, rows: Iterable[Any] | None) -> None:
    """Set ``asset_owner`` and ``device_user`` on the inventory *rows* (#4829, #5583).

    Read from the asset at answer time, so the step that drafts an owner notice has the people in the
    record it reads, never only in an earlier note. ``asset_owner`` is the person or group accountable
    for the asset (``None`` when none is recorded, never "not known in the inventory"); ``device_user``
    is the person using the device, added when a source reports one. Each comes with its inventory
    identity (``asset_owner_identity``, ``device_user_identity``: ``{id, name, status}``) when one of
    the same name exists. Both are informational: the CTEM owner routes the case, never these.
    A row without an ``asset_id`` is left as it is. Never fails a read: a store that cannot be read
    leaves the rows.
    """
    targets = [
        r for r in rows or () if isinstance(r, dict) and r.get("asset_id") and r.get("id_space", ID_SPACE) == ID_SPACE
    ]
    wanted: list[uuid.UUID] = []
    for row in targets:
        try:
            wanted.append(uuid.UUID(str(row["asset_id"])))
        except ValueError:
            continue
    if not wanted:
        return
    from app.models.organization_asset import OrganizationAsset
    from app.services.inventory import asset_people
    from app.services.inventory.asset_store import field_value

    try:
        async with db.begin_nested():
            found = (
                await db.execute(
                    select(
                        OrganizationAsset.id,
                        OrganizationAsset.organization_id,
                        field_value(OrganizationAsset.fields, "asset_owner"),
                        field_value(OrganizationAsset.fields, "device_user"),
                    ).where(OrganizationAsset.id.in_(list(dict.fromkeys(wanted))))
                )
            ).all()
    except Exception:  # a read is served whatever the inventory answers
        logger.info("CTEM case asset owners unavailable", exc_info=True)
        return
    people = {str(asset_id): (str(owner or "").strip(), str(user or "").strip()) for asset_id, _o, owner, user in found}
    identities: dict[str, dict[str, Any]] = {}
    orgs = {org for _a, org, _o, _u in found if org is not None}
    names = [t for pair in people.values() for t in pair if t]
    if names and len(orgs) == 1:
        try:
            async with db.begin_nested():
                identities = await asset_people.identities_by_name(db, next(iter(orgs)), names)
        except Exception:  # the link is a help: the text stands without it
            logger.info("CTEM case asset identities unavailable", exc_info=True)
    for row in targets:
        hit = people.get(str(row["asset_id"]))
        if hit is None:
            continue
        owner, user = hit
        row["asset_owner"] = owner or None
        if owner and (identity := identities.get(asset_people.name_key(owner))):
            row["asset_owner_identity"] = identity
        if user:
            row["device_user"] = user
            if identity := identities.get(asset_people.name_key(user)):
                row["device_user_identity"] = identity


#: The provenances whose rows carry a name only until the read resolves them (#2492).
_NAMED_PROVENANCES = frozenset({PROVENANCE_ISSUE, PROVENANCE_INVENTORY, PROVENANCE_DECISION})


async def case_device_ids(db: AsyncSession, case_id: Any) -> dict[str, str]:
    """Per folded asset name, the source device id a member signal of the case carries (#5987).

    A control member read from its source keeps its machine id (``evidence.device_id``), and a finding of an
    inventory pass the record it was raised on (``ctem_case_signal_devices.record_ref``, #6854), so a name two
    inventory assets carry still resolves to the one asset that source record belongs to. Never raises.
    """
    from app.models.ctem_signal import CtemSignal
    from app.services.ctem_case_signal_devices import record_ref

    if case_id is None:
        return {}
    try:
        async with db.begin_nested():
            found = (
                await db.execute(
                    select(
                        CtemSignal.organization_id,
                        CtemSignal.source_provider,
                        CtemSignal.subject_ref,
                        CtemSignal.evidence,
                    ).where(CtemSignal.case_id == case_id, CtemSignal.subject_kind == "asset")
                )
            ).all()
            out: dict[str, set[str]] = {}
            for _org, provider, ref, evidence in found:
                held = evidence.get("device_id") if isinstance(evidence, dict) else None
                device = str(held or "") or record_ref(provider, evidence)
                if ref and device:
                    out.setdefault(asset_key(ref)[:300], set()).add(device)
            several = {name: ids for name, ids in out.items() if len(ids) > 1}
            # #6854: several ids of one inventory asset (two findings on one device) are that one device.
            asked = {d for ids in several.values() for d in ids}
            assets = await _assets_by_device_id(db, found[0][0], asked) if asked else {}
    except Exception:
        logger.info("CTEM case device ids unavailable", exc_info=True)
        return {}
    # #6688: a name several devices of the case carry says nothing of one row; each has its own (``asset_ids``).
    return {
        name: min(ids)
        for name, ids in out.items()
        if len(ids) == 1 or (ids <= assets.keys() and len({assets[d][0] for d in ids}) == 1)
    }


async def _assets_by_device_id(
    db: AsyncSession, organization_id: uuid.UUID, device_ids: Iterable[str]
) -> dict[str, Any]:
    """Per source device id, the ``(id, name)`` of its inventory asset (#5987), by the one rule of #6688."""
    from app.services.ctem_case_signal_devices import assets_by_device

    found = await assets_by_device(db, organization_id, device_ids)
    return {device: (uuid.UUID(asset.id), asset.name) for device, asset in found.items()}


async def resolve_named_rows(
    db: AsyncSession,
    organization_id: uuid.UUID | None,
    rows: Iterable[Any] | None,
    device_ids: Mapping[str, str] | None = None,
) -> None:
    """Resolve the issue-named *rows* (no ``asset_id``) to the one inventory asset each names (#2492).

    One lookup for every row of the read (:func:`resolve_names`). A row whose
    name matches exactly one asset gets ``asset_id``, ``id_space``, ``sources``
    and ``source_ids``, its ``name`` and ``provenance`` kept; a name that matches
    none or several stays name-only with ``resolved: false``, never guessed. A name
    several assets carry also gets ``ambiguous: true`` and ``inventory_matches`` (the
    count), so the page never says it is not in the inventory (#4417). A store that
    cannot be read leaves the rows as they are. No stored data changes.
    """
    targets = [
        r
        for r in rows or ()
        if isinstance(r, dict)
        and not r.get("asset_id")
        and asset_key(r.get("name"))
        and r.get("provenance", PROVENANCE_ISSUE) in _NAMED_PROVENANCES
    ]
    if not targets:
        return
    found = await lookup_names(db, organization_id, [str(r["name"]) for r in targets])
    if found is None:
        return
    resolved, ambiguous = found
    # #5987: a name several assets carry resolves by the source device id its member signal carries.
    held = {k: device_ids[k] for k in ambiguous if device_ids and device_ids.get(k)}
    if held and organization_id is not None:
        try:
            async with db.begin_nested():
                by_device = await _assets_by_device_id(db, organization_id, held.values())
                ids = await _source_ids(db, [a for a, _n in by_device.values()]) if by_device else {}
        except Exception:
            logger.info("CTEM case asset resolution by device id unavailable", exc_info=True)
            by_device, ids = {}, {}
        for key, device in held.items():
            asset = by_device.get(device)
            if asset is None:
                continue
            resolved[key] = {
                "asset_id": str(asset[0]),
                "name": str(asset[1]),
                "sources": sorted({s["source"] for s in ids.get(str(asset[0]), [])}),
                "source_ids": ids.get(str(asset[0]), []),
            }
    for row in targets:
        key = asset_key(row["name"])[:300]
        hit = resolved.get(key)
        if hit is None:
            row["resolved"] = False
            several = ambiguous.get(key)
            if several is not None:
                row["ambiguous"] = True
                row["inventory_matches"] = int(several["count"])
                # #6386: a bounded sample of the matching records, so the page can link them (never a pick).
                row["inventory_candidates"] = [str(a) for a in several.get("asset_ids") or ()][:AMBIGUOUS_IDS_CAP]
            continue
        row["asset_id"] = hit["asset_id"]
        row["id_space"] = ID_SPACE
        row["sources"] = list(hit.get("sources") or [])
        row["source_ids"] = [dict(p) for p in hit.get("source_ids") or ()]


async def resolve_case_rows(db: AsyncSession, case: Any, rows: Iterable[Any] | None) -> None:
    """Resolve a case read's asset *rows* in place, the steps ``get_ctem_case`` runs (#2448, #2492, #5987).

    Each attached host's module ids, then the issue-named rows to their inventory asset, a name two
    inventory assets carry by the source device id a member signal carries. The validation gate's
    target guard (``ctem_validation_targets``, #6172) resolves the case's rows with it, so it holds
    the set the case page and ``validation_scopes`` count.
    """
    listed = [r for r in rows or () if isinstance(r, dict)]
    await enrich_source_ids(db, listed)
    await resolve_named_rows(
        db,
        getattr(case, "organization_id", None),
        listed,
        device_ids=await case_device_ids(db, getattr(case, "id", None)),
    )


def mark_inventory_rows(rows: Iterable[Any] | None) -> None:
    """Set ``in_inventory`` on affected-asset *rows* from the asset itself, not the product read (#4039, pure).

    Run after :func:`resolve_named_rows`: a row that carries an ``asset_id`` names an inventory asset, so it
    is ``in_inventory`` and opens that asset, whether or not the inventory reads the case's product on it
    (``product_read`` says that). A row whose name matched no asset, or several, keeps ``in_inventory``
    false and no link: never guessed; one that matched several carries ``ambiguous`` (#4417).
    """
    for row in rows or ():
        if isinstance(row, dict) and row.get("asset_id"):
            # A row no product read reached (an attached host) says so instead of inheriting the asset's presence.
            row.setdefault("product_read", bool(row.get("in_inventory")))
            row["in_inventory"] = True


def attach_run_order(
    entry: dict[str, Any], order: list[str], resolved: Mapping[str, Mapping[str, Any]], *, actor: str, at: str
) -> None:
    """Write on the validation *entry* the assets its *order* resolves to and the names it does not (pure)."""
    assets: list[dict[str, Any]] = []
    unresolved: list[str] = []
    for name in order:
        hit = resolved.get(asset_key(name)[:300])
        if hit is None:
            unresolved.append(name)
            continue
        if any(a["asset_id"] == hit["asset_id"] for a in assets):
            continue
        assets.append(
            {
                "asset_id": hit["asset_id"],
                "name": hit["name"],
                "id_space": ID_SPACE,
                "sources": list(hit.get("sources") or []),
                "source_ids": [dict(p) for p in hit.get("source_ids") or ()],
                "provenance": PROVENANCE_INFERRED,
                "matched": name,
                "attached_by": actor,
                "at": at,
            }
        )
    if assets:
        entry["assets"] = assets
    if unresolved:
        entry["unresolved"] = unresolved


def attached_assets(validations: Iterable[Any] | None) -> list[dict[str, Any]]:
    """The assets a case's *validations* attached, newest first, one per asset (pure)."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in reversed(list(validations or [])):
        if not isinstance(entry, dict):
            continue
        for asset in entry.get("assets") or ():
            if not isinstance(asset, dict) or not asset.get("asset_id") or str(asset["asset_id"]) in seen:
                continue
            seen.add(str(asset["asset_id"]))
            out.append(dict(asset))
    return out[:MAX_ATTACHED]


#: #6306: one host name as an evidence request writes it (a hostname, an FQDN, an IP): no space, at most 253 characters.
_HOST_SHAPE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,252}")
_HOST_SPLIT = re.compile(r"[,;\n]+|\s+and\s+")
#: The most hosts the case's decisions add to its assets (#6306).
MAX_DECISION_HOSTS = 10


def evidence_host_parts(text: Any) -> tuple[list[str], list[str]]:
    """The host names one evidence request's ``assets`` text gives, and the parts not read as hosts (#6430, pure).

    The text is split on commas, semicolons, new lines and "and"; a part kept is one host name (no space),
    never an opaque device id (``ctem_primary_assets.is_opaque_identifier``, left out as #6306 decided). A
    part with words (``developer laptops host-a``, ``all developer laptops``) is never read as a host, never
    guessed: it is returned in the second list so the caller is told and can rewrite it, never dropped silently.
    """
    from app.services.ctem_primary_assets import is_opaque_identifier

    hosts: list[str] = []
    not_read: list[str] = []
    for part in _HOST_SPLIT.split(str(text or "")):
        name = part.strip().strip(".")
        if not name:
            continue
        if not _HOST_SHAPE.fullmatch(name):
            not_read.append(" ".join(name.split())[:200])
            continue
        if not is_opaque_identifier(name):
            hosts.append(name)
    return hosts, not_read


def _hosts_by_key(events: Iterable[Any]) -> dict[str, str]:
    """Every host the case's pending evidence requests ask about, by folded name, oldest request first (pure)."""
    from app.services.ctem_gate_order import open_evidence_request_events

    out: dict[str, str] = {}
    for event in open_evidence_request_events(events):
        for name in evidence_host_parts(getattr(event, "evidence", ""))[0]:
            out.setdefault(asset_key(name), name)
    return out


def decision_hosts(events: Iterable[Any]) -> list[str]:
    """The hosts the case's pending evidence requests ask about, oldest first, each once (#6306, pure).

    *events* are the case events in any order (``kind``, ``to_value``, ``reason``, ``evidence``, ``at``). The
    ``evidence`` of each request still pending (the assets the fact is confirmed on, free text) is read by
    :func:`evidence_host_parts`; a sentence is never read as a host: never guessed, and
    :func:`decision_parts_not_read` names it (#6430). #7276: an answered request gives none, by the one rule of what
    is pending (``ctem_gate_order.open_evidence_request_events``). :func:`more_decision_hosts` counts the ones past
    the cap.
    """
    return list(_hosts_by_key(events).values())[:MAX_DECISION_HOSTS]


def more_decision_hosts(events: Iterable[Any]) -> int:
    """How many more hosts the pending evidence requests ask about past :data:`MAX_DECISION_HOSTS` (#7276, pure)."""
    return max(0, len(_hosts_by_key(events)) - MAX_DECISION_HOSTS)


def hosts_asked(request: Any) -> list[str] | None:
    """The hosts one evidence *request* is about, ``None`` when its text does not say them all (#6661, pure).

    Unlike :func:`decision_hosts`, one part that is no host name (a sentence, an opaque device id) makes the
    whole answer unknown: the caller closes nothing on it.
    """
    text = str(getattr(request, "evidence", "") or "")
    hosts, _not_read = evidence_host_parts(text)
    parts = [part for part in _HOST_SPLIT.split(text) if part.strip().strip(".")]
    return hosts if hosts and len(hosts) == len(parts) else None


def decision_parts_not_read(events: Iterable[Any]) -> list[str]:
    """The parts of the open evidence requests' assets not read as hosts, oldest first, each once (#6430, pure)."""
    from app.services.ctem_gate_order import open_evidence_request_events

    out: dict[str, str] = {}
    for event in open_evidence_request_events(events):
        for part in evidence_host_parts(getattr(event, "evidence", ""))[1]:
            out.setdefault(part.lower(), part)
    return list(out.values())[:MAX_DECISION_HOSTS]


def merged_assets(
    issues: Iterable[Mapping[str, Any]], attached: Iterable[Mapping[str, Any]], decided: Iterable[str] = ()
) -> list[dict[str, Any]]:
    """The case's assets: those its visible issues name, then the attached ones they do not (pure).

    #6306: then the *decided* hosts (:func:`decision_hosts`) neither names, provenance ``decision``.
    """
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    ids: set[str] = set()
    for issue in issues:
        if issue.get("restricted"):
            continue
        # #6688: the inventory asset of a name a device id decided.
        known = issue.get("asset_ids") or {}
        provenance = PROVENANCE_INVENTORY if issue.get("assets_from") == PROVENANCE_INVENTORY else PROVENANCE_ISSUE
        for name in issue.get("assets") or ():
            if asset_key(name) and asset_key(name) not in seen:
                seen.add(asset_key(name))
                held = {"asset_id": str(known[name]), "id_space": ID_SPACE} if name in known else {}
                ids.update(filter(None, [held.get("asset_id")]))
                out.append({"name": str(name).strip(), "provenance": provenance, **held})
            # #4295: the other names the issue gives this inventory asset, on its one row.
            row = next((r for r in out if asset_key(r["name"]) == asset_key(name)), None)
            if row is not None:
                add_aliases(row, _aliases_of(issue, str(name)))
    for asset in attached:
        if asset_key(asset.get("name")) not in seen and str(asset.get("asset_id") or "") not in ids:
            seen.add(asset_key(asset.get("name")))
            out.append(dict(asset))
    for name in decided:
        if asset_key(name) and asset_key(name) not in seen:
            seen.add(asset_key(name))
            out.append({"name": str(name).strip(), "provenance": PROVENANCE_DECISION})
    return out


def _aliases_of(issue: Mapping[str, Any], name: str) -> list[str]:
    """The other names *issue* gives the inventory asset it names *name* (#4295, pure)."""
    found = issue.get("asset_aliases") if isinstance(issue.get("asset_aliases"), Mapping) else {}
    return [str(a) for a in found.get(name) or () if asset_key(a)]


def add_aliases(row: dict[str, Any], aliases: Iterable[str]) -> None:
    """Add *aliases* to the row's ``aliases``, each once and never its own name (#4295, pure)."""
    kept = row.get("aliases") or []
    keys = {asset_key(row.get("name")), *(asset_key(a) for a in kept)}
    for alias in aliases:
        if asset_key(alias) and asset_key(alias) not in keys:
            keys.add(asset_key(alias))
            kept.append(str(alias).strip())
    if kept:
        row["aliases"] = kept


async def inventory_names(
    db: AsyncSession,
    organization_id: uuid.UUID | None,
    names: Iterable[str],
    *,
    index: Any = None,
    ambiguous: dict[str, list[tuple[str, str]]] | None = None,
    strict: bool = False,
) -> dict[str, tuple[str, str]]:
    """Per name as given, ``(inventory id, inventory name)`` of the one asset the inventory matcher answers (#4295).

    The matcher of ``lookup_assets`` (exact FQDN, name, hostname, IP, MAC, then the exact device id,
    serial and bare source id, #5614): a name it answers ambiguous
    or not at all is left out, never guessed. Up to ``MAX_LOOKUP_KEYS`` names are looked up as asked;
    more read the inventory's identifier index once, or use *index* when the caller already read it
    (#4152: a view build reads it beside its product reads). #6303: *index* also answers fewer names:
    the lookup as asked reads every source record of the organization, about 3 s on ctem.one for the
    handful of names of one case. The index holds no reference, so those values are looked up on their
    own index (``assets_by_reference``) and answer first. ``{}`` when the store cannot be read.
    #6306: when *ambiguous* is given, each name the matcher answers ambiguous is written there with the
    ``(id, name)`` of its candidates, for :func:`settle_ambiguous`; it is still left out of the answer.
    #6682: *strict* raises when the store cannot be read, instead of ``{}``.
    """
    from app.services.inventory import asset_store as store

    wanted = list(dict.fromkeys(str(n).strip() for n in names if str(n or "").strip()))
    if not wanted or organization_id is None:
        return {}
    out: dict[str, tuple[str, str]] = {}
    try:
        async with db.begin_nested():
            if len(wanted) <= store.MAX_LOOKUP_KEYS and index is None:
                looked = await store.match_assets_by_identifier(db, organization_id, wanted)
                for value, hit in looked.found.items():
                    if hit.get("id") and not hit.get("ambiguous"):
                        out[value] = (str(hit["id"]), str(hit.get("name") or value))
                if ambiguous is not None:
                    ambiguous.update({v: list(c) for v, c in looked.candidates.items() if v not in out})
            else:
                if index is None:
                    index = await store.identifier_index(db, organization_id)
                referenced = await store.assets_by_reference(db, organization_id, wanted)
                for value in wanted:
                    assets = [index.assets[i] for i in referenced.get(value, ()) if i in index.assets]
                    if not assets:
                        _kind, assets = index.match(value, exact_ids=True)
                    if len(assets) == 1:
                        out[value] = (str(assets[0].id), assets[0].name or value)
                    elif len(assets) > 1 and ambiguous is not None:
                        # #6596: every candidate, never a sample: a cut list could settle on a wrong one.
                        ambiguous[value] = [(str(a.id), a.name or value) for a in assets]
    except Exception:  # a read is served unfolded whatever the inventory answers
        if strict:
            raise
        logger.info("CTEM case asset identities unavailable", exc_info=True)
        return {}
    return out


def fold_names(names: Iterable[str], resolved: Mapping[str, tuple[str, str]]) -> tuple[list[str], dict[str, list[str]]]:
    """*names* with one entry per inventory asset, and the other names of each (#4295, pure).

    A name *resolved* maps to an inventory asset is replaced by that asset's name, the first time
    the asset is met; its other names become its aliases. A name that resolves to nothing stays
    its own entry, folded by :func:`asset_key` only: never merged on a guess.
    """
    out: list[str] = []
    # Each entry's folded name, and the inventory id it stands for ("" for a name no asset answers).
    owner: dict[str, str] = {}
    by_id: dict[str, str] = {}
    aliases: dict[str, list[str]] = {}
    for raw in names:
        name = str(raw or "").strip()
        if not asset_key(name):
            continue
        hit = resolved.get(name)
        if hit is None:
            if asset_key(name) not in owner:
                owner[asset_key(name)] = ""
                out.append(name)
            continue
        asset_id, canonical = hit
        if asset_id not in by_id:
            # Two assets of one name stay two entries: the second keeps the name the issue gave it.
            taken = owner.get(asset_key(canonical))
            if taken is not None and taken != asset_id:
                canonical = name if owner.get(asset_key(name)) in (None, asset_id) else f"{name} ({asset_id[:8]})"
            by_id[asset_id] = canonical
            if asset_key(canonical) not in owner:
                owner[asset_key(canonical)] = asset_id
                out.append(canonical)
        canonical = by_id[asset_id]
        if asset_key(name) != asset_key(canonical):
            kept = aliases.setdefault(canonical, [])
            if all(asset_key(a) != asset_key(name) for a in kept):
                kept.append(name)
    return out, aliases


def settle_ambiguous(
    names: Iterable[str],
    resolved: Mapping[str, tuple[str, str]],
    ambiguous: Mapping[str, list[tuple[str, str]]],
) -> dict[str, tuple[str, str]]:
    """The ambiguous names of one issue (#6306) or one case (#6596), settled on an asset it names itself (pure).

    A device's directory id two inventory records hold (two unreconciled records of one laptop) is
    ambiguous to the matcher; when exactly one of its candidates is an asset *names* already names
    with certainty, the id is that asset's, so it folds as its alias. Any other ambiguous name stays
    unresolved: never guessed. The one rule of the fold and of the host count
    (:func:`~app.services.ctem.assets.signal_assets.affected_hosts`).
    """
    listed = [str(n or "").strip() for n in names]
    own = {resolved[n][0]: resolved[n] for n in listed if n in resolved}
    out: dict[str, tuple[str, str]] = {}
    for name in listed:
        if name in resolved or name not in ambiguous:
            continue
        hits = {asset_id for asset_id, _ in ambiguous[name] if asset_id in own}
        if len(hits) == 1:
            out[name] = own[next(iter(hits))]
    return out


def fold_issue(
    issue: Any, resolved: Mapping[str, tuple[str, str]], ambiguous: Mapping[str, list[tuple[str, str]]] | None = None
) -> Any:
    """*issue* (a ``SourceIssue``) with its ``assets`` folded by inventory identity (#4295, pure).

    A host its evidence recorded as not in the inventory that the inventory now answers joins the
    assets (as that asset, or as one of its aliases) and leaves ``assets_not_in_inventory``, so one
    host is never an inventory asset and "not in the inventory" at once. #6306: such a name the matcher
    answered *ambiguous* folds onto the one candidate the issue already names (:func:`settle_ambiguous`): one
    finding paired them. An ambiguous name among the ``assets`` is settled over its whole case, before
    (:func:`fold_issues`, #6596).
    """
    from dataclasses import replace

    unmatched = tuple(getattr(issue, "assets_not_in_inventory", ()) or ())
    if ambiguous and unmatched:
        listed = {str(n or "").strip() for n in issue.assets}
        paired = settle_ambiguous([*issue.assets, *unmatched], resolved, ambiguous)
        settled = {n: hit for n, hit in paired.items() if n not in listed}
        if settled:
            resolved = {**resolved, **settled}
    now_known = [n for n in unmatched if str(n or "").strip() in resolved]
    names, aliases = fold_names([*issue.assets, *now_known], resolved)
    if not now_known and not aliases and list(issue.assets) == names:
        return issue
    changes: dict[str, Any] = {
        "assets": tuple(names),
        "asset_aliases": tuple((k, tuple(v)) for k, v in aliases.items()),
    }
    if now_known:
        changes["assets_not_in_inventory"] = tuple(n for n in unmatched if str(n or "").strip() not in resolved)
    return replace(issue, **changes)


async def fold_issues(
    db: AsyncSession,
    organization_id: uuid.UUID | None,
    issues: dict[str, Any],
    *,
    index: Any = None,
    cases: Mapping[str, Sequence[str]] | None = None,
) -> int:
    """Fold the assets of every issue of *issues* (member id to ``SourceIssue``) in place, one lookup (#4295).

    *index* is the inventory's identifier index when the caller already read it (#4152). *cases* are the cases
    each member is on (#6596): an ambiguous name folds only onto an asset its own case names, so the list and
    the case page answer the same; ``None`` when *issues* are one case, and a member it does not hold is read
    alone. Answers how many issues changed. Never fails a view build: an unreadable inventory folds nothing.
    """
    assets = list(dict.fromkeys(a for issue in issues.values() for a in issue.assets))
    recorded = [a for issue in issues.values() for a in getattr(issue, "assets_not_in_inventory", ()) or ()]
    if not assets and not recorded:
        return 0
    held = {} if index is None else {"index": index}
    found = await name_candidates(db, organization_id, assets, recorded=recorded, **held)
    return fold_found(issues, found, cases, await _devices_of(db, organization_id, issues))


async def _devices_of(
    db: AsyncSession, organization_id: uuid.UUID | None, issues: Mapping[str, Any]
) -> dict[str, tuple[str, str]] | None:
    """Per device id the signals of *issues* carry, its inventory asset (#6688); ``None`` when it cannot be read."""
    from app.services.ctem_case_signal_devices import assets_by_device

    wanted = {d for issue in issues.values() if (d := getattr(issue, "device_id", ""))}
    if not wanted or organization_id is None:
        return {}
    try:
        async with db.begin_nested():
            return dict(await assets_by_device(db, organization_id, wanted))
    except Exception:  # a read is served on the names alone
        logger.info("CTEM case devices unavailable", exc_info=True)
        return None


def fold_found(
    issues: dict[str, Any],
    found: Mapping[str, list[tuple[str, str]]],
    cases: Mapping[str, Sequence[str]] | None = None,
    devices: Mapping[str, tuple[str, str]] | None = None,
) -> int:
    """Fold *issues* in place on what :func:`name_candidates` *found*, as :func:`fold_issues` (pure); how many changed.

    #6688: *devices* maps the device ids of the signals (``SourceIssue.device_id``) to the ``(id, name)`` of their
    inventory asset. A signal about a device it holds is about that asset, whatever its names match; one whose id it
    does not hold keeps an ambiguous name as it is. ``None``: the ids were not read, names alone decide.

    #6773: an asset found by a name it does not show any more keeps its id too, on every issue of its case that names it.
    """
    certain = {n: hits[0] for n, hits in found.items() if len(hits) == 1}
    ambiguous = {n: hits for n, hits in found.items() if len(hits) > 1}
    pins: dict[str, tuple[str, str]] = {}
    unknown: set[str] = set()
    for member_id, issue in issues.items():
        device = getattr(issue, "device_id", "")
        if devices is not None and device and issue.assets:
            if device in devices:
                pins[member_id] = tuple(devices[device])  # type: ignore[assignment]
            else:
                unknown.add(member_id)
    if not certain and not pins:
        return 0
    scopes = {m: ("",) if cases is None else tuple(cases.get(m) or (m,)) for m in issues}
    settled = _settled_by_case(issues, scopes, certain, ambiguous, pins, unknown) if ambiguous else {}
    hits: dict[str, dict[str, tuple[str, str]]] = {}
    for member_id, issue in issues.items():
        first, *others = ({} if member_id in unknown else settled.get(s, {}) for s in scopes[member_id])
        # A member of several cases folds one way: only a name every one of them settles alike.
        own = {n: hit for n, hit in first.items() if all(o.get(n) == hit for o in others)} if first else {}
        hits[member_id] = {n: hit for n in _names_of(issue) if (hit := own.get(n) or certain.get(n)) is not None}
    labels = _labels_by_case(issues, scopes, hits, ambiguous, pins)
    changed = 0
    for member_id, issue in list(issues.items()):
        named = _named_in(labels, scopes[member_id])
        if member_id in pins:
            folded = _fold_pinned(issue, pins[member_id], found, named)
        else:
            again = {n: (hit[0], named[hit[0]]) for n, hit in hits[member_id].items() if hit[0] in named}
            folded = fold_issue(issue, {**hits[member_id], **again}, None if member_id in unknown else ambiguous)
            if again:
                folded = _with_asset_ids(folded, {label: asset_id for asset_id, label in again.values()})
        if folded is not issue:
            issues[member_id] = folded
            changed += 1
    return changed


def _names_of(issue: Any) -> list[str]:
    """Every name *issue* gives, the hosts recorded as not in the inventory included, as the matcher reads them (pure)."""
    names = [*issue.assets, *(getattr(issue, "assets_not_in_inventory", ()) or ())]
    return [t for n in names if (t := str(n or "").strip())]


def _with_asset_ids(issue: Any, asset_ids: Mapping[str, str]) -> Any:
    """*issue* with the inventory asset of each listed name in *asset_ids* (#6688, pure).

    An alias another device of the case answers to is dropped: a word said of that name is about none for certain.
    """
    from dataclasses import replace

    from app.services.ctem_case_signal_devices import plain_name

    shared = {asset_key(plain_name(label, asset_id)) for label, asset_id in asset_ids.items()}
    aliases = (
        (n, tuple(a for a in given if n not in asset_ids or asset_key(a) not in shared))
        for n, given in issue.asset_aliases
    )
    return replace(
        issue,
        asset_aliases=tuple((n, given) for n, given in aliases if given),
        asset_ids=tuple((n, asset_ids[n]) for n in issue.assets if n in asset_ids),
    )


def _fold_pinned(
    issue: Any, asset: tuple[str, str], found: Mapping[str, list[tuple[str, str]]], named: Mapping[str, str]
) -> Any:
    """*issue*, about the one device *asset* its source names by id, folded onto it (#6688, pure)."""
    asset_id, name = asset
    label = named.get(asset_id) or name
    names = _names_of(issue)
    folded = fold_issue(issue, dict.fromkeys(names, (asset_id, label)))
    if label == name and all([hit[0] for hit in found.get(n, ())] == [asset_id] for n in names):
        return folded  # its names say the same: nothing the id adds
    return _with_asset_ids(folded, {label: asset_id})


def _named_in(labels: Mapping[str, Mapping[str, str]], scopes: Sequence[str]) -> dict[str, str]:
    """Per asset, its name in the *scopes* of one member (pure): the one that tells it apart when a case needs it.

    Of two names as long, the last in order: the same one whatever the order of the cases, so :func:`_one_label` ends.
    """
    out: dict[str, str] = {}
    for scope in scopes:
        for asset_id, label in labels.get(scope, {}).items():
            held = out.get(asset_id, "")
            if (len(label), label) > (len(held), held):
                out[asset_id] = label
    return out


def _labels_by_case(
    issues: Mapping[str, Any],
    scopes: Mapping[str, Sequence[str]],
    hits: Mapping[str, Mapping[str, tuple[str, str]]],
    ambiguous: Mapping[str, list[tuple[str, str]]],
    pins: Mapping[str, tuple[str, str]],
) -> dict[str, dict[str, str]]:
    """Per case, the name of each asset it decided or that shares one's name (#6688, pure).

    A device id (*pins*) decides an asset, and so does a name that leads to it alone and is not the one it shows (a
    computer renamed since, #6773): looked up again by the name it shows, it could be another one's. *hits* are the
    assets the names of each member lead to.
    """
    from app.services.ctem_case_signal_devices import label_assets

    given: dict[str, dict[str, tuple[str, list[str]]]] = {}
    by_name: dict[str, dict[str, str]] = {}
    apart: dict[str, set[str]] = {}
    decided: dict[str, set[str]] = {}
    for member_id, asset in pins.items():
        for scope in scopes[member_id]:
            decided.setdefault(scope, set()).add(asset[0])
            given.setdefault(scope, {}).setdefault(asset[0], (asset[1], []))[1].extend(_names_of(issues[member_id]))
    for member_id, issue in issues.items():
        if member_id in pins:
            continue
        known = hits[member_id]
        for scope in scopes[member_id]:
            for name in _names_of(issue):
                if (hit := known.get(name)) is not None:
                    by_name.setdefault(scope, {})[hit[0]] = hit[1]
                    if asset_key(name) != asset_key(hit[1]):
                        decided.setdefault(scope, set()).add(hit[0])
                elif name in ambiguous:
                    apart.setdefault(scope, set()).add(asset_key(name))
    out: dict[str, dict[str, str]] = {}
    for scope, ids in decided.items():
        assets: dict[str, tuple[str, Sequence[str]]] = dict(given.get(scope, {}))
        assets.update({i: (name, ()) for i, name in by_name.get(scope, {}).items()})
        labels = label_assets(assets, pinned=ids, apart=apart.get(scope, ()))
        out[scope] = {i: label for i, label in labels.items() if i in ids or label != assets[i][0]}
    return _one_label(out, {tuple(s) for s in scopes.values() if len(s) > 1})


def _one_label(labels: dict[str, dict[str, str]], linked: Collection[tuple[str, ...]]) -> dict[str, dict[str, str]]:
    """*labels* with one name per asset over the cases a member links: it folds one way in all of them (#6773, pure)."""
    moved = bool(labels)
    while moved:
        moved = False
        for scopes in linked:
            longest = _named_in(labels, scopes)
            for scope in scopes:
                if longest and labels.get(scope, {}) != longest:
                    labels[scope] = dict(longest)
                    moved = True
    return labels


def _settled_by_case(
    issues: Mapping[str, Any],
    scopes: Mapping[str, Sequence[str]],
    certain: Mapping[str, tuple[str, str]],
    ambiguous: Mapping[str, list[tuple[str, str]]],
    pins: Mapping[str, tuple[str, str]],
    unknown: Collection[str],
) -> dict[str, dict[str, tuple[str, str]]]:
    """Per case, its ambiguous names settled on an asset the case itself names (:func:`settle_ambiguous`, #6596, pure).

    An asset a device id names is one of them, its own signals' names are not (#6688).
    """
    named: dict[str, list[str]] = {}
    by_id = {f"id:{asset[0]}": asset for asset in pins.values()}
    for member_id, issue in issues.items():
        names = [f"id:{pins[member_id][0]}"] if member_id in pins else () if member_id in unknown else issue.assets
        for scope in scopes[member_id]:
            named.setdefault(scope, []).extend(names)
    resolved = ChainMap(by_id, dict(certain)) if by_id else certain
    return {s: hits for s, names in named.items() if (hits := settle_ambiguous(names, resolved, ambiguous))}


#: Most names one statement of :func:`_record_candidates` looks up (#6596): more names are read in more statements.
NAMES_PER_READ = 1000


async def name_candidates(
    db: AsyncSession,
    organization_id: uuid.UUID | None,
    names: Iterable[str],
    *,
    recorded: Iterable[str] = (),
    index: Any = None,
    strict: bool = False,
) -> dict[str, list[tuple[str, str]]]:
    """Per name, the ``(id, name)`` of every inventory asset it matches: the one lookup of a case's hosts (#6596).

    One asset is a certain answer, several an ambiguous one, a name matching nothing is left out. The first
    lookup that answers a name wins, so its title, its owner ratio and its page rest on the same answer: the
    inventory matcher (:func:`inventory_names`), the source records of that name, then the name without
    apostrophes, hyphens and spaces (:func:`loose_key`), as :func:`lookup_names` reads a row of the page.
    *recorded* are names read by the matcher alone: the hosts an evidence recorded as not in the inventory.
    Whatever the number of names, the answer is the same. A lookup that cannot be read answers nothing.
    *index*: the inventory's identifier index the caller already holds (#6303), else it is read once.
    *strict* (#6682) raises on a lookup that cannot be read, so "not read" is never taken for "matches nothing".
    """
    from app.services.inventory import asset_store

    listed = list(dict.fromkeys(str(n).strip() for n in names if str(n or "").strip()))
    if organization_id is None:
        return {}
    if index is None:
        try:
            async with db.begin_nested():
                index = await asset_store.identifier_index(db, organization_id)
        except Exception:  # the inventory never breaks a read
            if strict:
                raise
            logger.info("CTEM case asset index unavailable", exc_info=True)
    ambiguous: dict[str, list[tuple[str, str]]] = {}
    held = {} if index is None else {"index": index}
    asked = {"strict": True} if strict else {}
    resolved = await inventory_names(db, organization_id, [*listed, *recorded], ambiguous=ambiguous, **held, **asked)
    out = {n: [hit] for n, hit in resolved.items()}
    out.update({n: hits for n, hits in ambiguous.items() if n not in out})
    if left := [n for n in listed if n not in out]:
        out.update(await _record_candidates(db, organization_id, left, **asked))
    if index is not None and (left := [n for n in listed if n not in out]):
        out.update(_loose_candidates(left, index))
    return out


async def _record_names(
    db: AsyncSession, organization_id: uuid.UUID, keys: Sequence[str], *, strict: bool = False
) -> dict[str, list[tuple[uuid.UUID, str]]]:
    """Per folded name, the ``(id, name)`` of the assets whose source records carry it (#6627)."""
    found = await _record_candidates(db, organization_id, keys, strict=strict)
    return {k: [(uuid.UUID(asset_id), name) for asset_id, name in hits] for k, hits in found.items()}


async def _record_candidates(
    db: AsyncSession, organization_id: uuid.UUID, names: Sequence[str], *, strict: bool = False
) -> dict[str, list[tuple[str, str]]]:
    """Per name, the assets whose source records carry exactly that name (#5924, #6596); *strict* raises unread."""
    from app.models.organization_asset import OrganizationAsset
    from app.models.organization_asset_record import OrganizationAssetRecord

    record, asset = OrganizationAssetRecord, OrganizationAsset
    keys = {n: asset_key(n)[:200] for n in names}
    wanted = list(dict.fromkeys(keys.values()))
    found: dict[str, dict[str, str]] = {}
    try:
        async with db.begin_nested():
            for start in range(0, len(wanted), NAMES_PER_READ):
                rows = await db.execute(
                    select(record.name_key, asset.id, asset.name)
                    .join(asset, asset.id == record.asset_id)
                    .where(
                        record.organization_id == organization_id,
                        record.name_key.in_(wanted[start : start + NAMES_PER_READ]),
                    )
                )
                for key, asset_id, name in rows.all():
                    found.setdefault(str(key), {})[str(asset_id)] = str(name or "")
    except Exception:  # the inventory never breaks a read
        if strict:
            raise
        logger.info("CTEM case asset records unavailable", exc_info=True)
        return {}
    return {n: sorted((i, label or n) for i, label in found[k].items()) for n, k in keys.items() if k in found}


def _loose_candidates(names: Sequence[str], index: Any) -> dict[str, list[tuple[str, str]]]:
    """Per name, the assets of *index* that carry it without apostrophes, hyphens and spaces (#5928, #6596, pure)."""
    wanted = {loose for n in names if (loose := loose_key(n))}
    by_loose: dict[str, list[tuple[str, str]]] = {}
    for asset in index.assets.values():
        if (loose := loose_key(asset.name)) in wanted:
            by_loose.setdefault(loose, []).append((str(asset.id), str(asset.name)))
    return {n: sorted(by_loose[k]) for n in names if (k := loose_key(n)) in by_loose}


#: The case ids a repair answer names, at most.
_REPAIR_IDS = 50
#: What the ``case_asset_aliases`` repair stores: nothing (#4351).
REPAIR_ALIASES_NOTE = (
    "nothing is stored; cases fold by inventory identity at read; apply only refreshes the cached views"
)
#: What a view cache refresh does (#4351): a generation bump, never a removal.
VIEW_REFRESH_NOTE = (
    "view_cache_refreshed: the cached case views of these verticals were marked stale; the next read of "
    "each viewer rebuilds them folded; nothing was removed"
)


async def _signal_names_by_case(
    db: AsyncSession, organization_id: uuid.UUID
) -> tuple[dict[str, list[str]], dict[str, str]]:
    """Per open case, the asset names its open signal members give, and its vertical (read only)."""
    from sqlalchemy import String, cast

    from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseIssue
    from app.models.ctem_signal import CtemSignal
    from app.services.ctem_case_devices import listed_assets
    from app.services.ctem_object_references import reference_evidence

    rows = (
        await db.execute(
            select(
                CtemCase.id,
                CtemCase.vertical,
                CtemSignal.subject_kind,
                CtemSignal.subject_ref,
                CtemSignal.decision,
                reference_evidence(),
            )
            .join(CtemCaseIssue, CtemCaseIssue.case_id == CtemCase.id)
            .join(
                CtemSignal,
                (CtemCaseIssue.source == "signal") & (CtemCaseIssue.external_id == cast(CtemSignal.id, String)),
            )
            .where(
                CtemCase.organization_id == organization_id,
                CtemCase.state.in_(OPEN_STATES),
                CtemCaseIssue.open.is_(True),
            )
        )
    ).all()
    names_by_case: dict[str, list[str]] = {}
    verticals: dict[str, str] = {}
    for case_id, vertical, kind, ref, decision, evidence in rows:
        names_by_case.setdefault(str(case_id), []).extend(listed_assets(kind, ref, decision, evidence))
        verticals[str(case_id)] = str(vertical or "cyber")
    return names_by_case, verticals


def listed_duplicates(names: Iterable[str], resolved: Mapping[str, tuple[str, str]]) -> int:
    """How many inventory assets the folded *names* still list more than once (#4351, pure).

    The fold the view uses (:func:`fold_names`); each listed name is mapped back to the inventory
    asset it stands for (the name as resolved, else the one asset whose inventory name it is). 0 when
    every inventory asset is listed once.
    """
    folded, _aliases = fold_names(names, resolved)
    by_canonical: dict[str, set[str]] = {}
    for asset_id, canonical in resolved.values():
        by_canonical.setdefault(asset_key(canonical), set()).add(asset_id)
    seen: dict[str, int] = {}
    for name in folded:
        hit = resolved.get(name)
        ids = {hit[0]} if hit else by_canonical.get(asset_key(name), set())
        if len(ids) == 1:
            only = next(iter(ids))
            seen[only] = seen.get(only, 0) + 1
    return sum(1 for count in seen.values() if count > 1)


async def repair_case_asset_aliases(
    db: AsyncSession, organization_id: uuid.UUID, *, dry_run: bool = True
) -> dict[str, Any]:
    """The open cases that fold one inventory asset named twice at read, and their views refreshed (#4295, #4351).

    No case stores its assets: a case read builds them from its members (#2635), and since #4295
    folds them by inventory identity. Nothing here writes to the database (``stored_changes`` 0).
    The dry run counts the open cases whose signal members name an inventory asset under more than
    one name (``cases_folded_at_read``) and the duplicate names the read folds (``assets_merged``);
    those counts come from the stored signal names, so they are the same before and after an apply.
    The apply refreshes the cached views of their verticals (``view_cache_refreshed``: a generation
    bump, the next read of each viewer rebuilds folded, nothing removed) and answers ``post_check``:
    the listed cases read again through the same fold, ``cases_still_listing_duplicates`` 0 when the
    fold holds. Product members (OpenCTI, OpenAEV) are read with a viewer's own credentials and are
    not counted here; they fold the same way at the next view build.
    """
    names_by_case, verticals = await _signal_names_by_case(db, organization_id)
    resolved = await inventory_names(db, organization_id, {n for names in names_by_case.values() for n in names})
    folded_cases: list[str] = []
    merged = 0
    for case_id, names in names_by_case.items():
        folded, _aliases = fold_names(names, resolved)
        distinct = len({asset_key(n) for n in names if asset_key(n)})
        if distinct > len(folded):
            folded_cases.append(case_id)
            merged += distinct - len(folded)
    answer: dict[str, Any] = {
        "dry_run": dry_run,
        "open_cases_read": len(names_by_case),
        "cases_folded_at_read": len(folded_cases),
        "assets_merged": merged,
        "case_ids": sorted(folded_cases)[:_REPAIR_IDS],
        "stored_changes": 0,
        "note": REPAIR_ALIASES_NOTE,
        "members": "signal members only; product members fold at the next view build",
    }
    if not dry_run and folded_cases:
        from app.services.ctem_cases_view import forget_all_views

        refreshed = sorted({verticals[c] for c in folded_cases})
        for vertical in refreshed:
            await forget_all_views(vertical)
        answer["view_cache_refreshed"] = refreshed
        answer["view_cache_note"] = VIEW_REFRESH_NOTE
    if not dry_run:
        answer["post_check"] = await _post_check(db, organization_id, folded_cases)
    return answer


async def _post_check(db: AsyncSession, organization_id: uuid.UUID, case_ids: list[str]) -> dict[str, int]:
    """The *case_ids* read again through the view's fold: how many still list one asset twice (#4351)."""
    names_by_case, _verticals = await _signal_names_by_case(db, organization_id)
    wanted = {c: names_by_case[c] for c in case_ids if c in names_by_case}
    resolved = await inventory_names(db, organization_id, {n for names in wanted.values() for n in names})
    still = sum(1 for names in wanted.values() if listed_duplicates(names, resolved))
    return {"cases_read": len(wanted), "cases_still_listing_duplicates": still}


def _alias_names(found: Any) -> list[str]:
    """Every alias of an issue's ``asset_aliases``, a mapping or a list of [name, aliases] pairs (pure)."""
    if isinstance(found, Mapping):
        groups: Iterable[Any] = found.values()
    elif isinstance(found, (list, tuple)):
        groups = (pair[1] for pair in found if isinstance(pair, (list, tuple)) and len(pair) == 2)
    else:
        return []
    return [str(a) for group in groups if isinstance(group, (list, tuple)) for a in group]


def _not_in_inventory_all(issues: Iterable[Mapping[str, Any]]) -> list[str]:
    visible = [i for i in issues if not i.get("restricted")]
    matched = {asset_key(n) for i in visible for n in i.get("assets") or ()}
    # An alias of a matched asset is that asset (#4295): never listed as not in the inventory.
    matched |= {asset_key(a) for i in visible for a in _alias_names(i.get("asset_aliases"))}
    out: dict[str, str] = {}
    for issue in visible:
        for name in issue.get("assets_not_in_inventory") or ():
            key = asset_key(name)
            if key and key not in matched:
                out.setdefault(key, str(name).strip())
    return list(out.values())


def not_in_inventory(issues: Iterable[Mapping[str, Any]]) -> list[str]:
    """The hosts the visible issues' evidence named that the inventory lacks, each once (#2890, pure).

    Folded by :func:`asset_key`, first spelling kept; a host also among the issues' matched assets
    is left out, so the two lists never overlap and the matched count stays honest.
    """
    return _not_in_inventory_all(issues)[:MAX_ATTACHED]


def more_not_in_inventory(issues: Iterable[Mapping[str, Any]]) -> int:
    """How many hosts not in the inventory :func:`not_in_inventory` does not list (#2890, pure).

    The case-level overflow past :data:`MAX_ATTACHED`, plus each visible signal's
    ``assets_not_in_inventory_more``: the hosts its decision counted past its own cap, never named.
    """
    issues = list(issues)
    overflow = max(0, len(_not_in_inventory_all(issues)) - MAX_ATTACHED)
    past_caps = sum(int(i.get("assets_not_in_inventory_more") or 0) for i in issues if not i.get("restricted"))
    return overflow + past_caps


def with_attached(answer: dict[str, Any], attached: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """The case page's affected assets with the attached ones the issues do not name (pure)."""
    rows = answer.setdefault("assets", [])
    for row in rows:
        row.setdefault("provenance", PROVENANCE_ISSUE)
    names = {asset_key(r.get("name")) for r in rows}
    ids = {str(r["asset_id"]) for r in rows if r.get("asset_id")}
    added = 0
    for asset in attached:
        if asset_key(asset.get("name")) in names or str(asset.get("asset_id") or "") in ids:
            continue
        names.add(asset_key(asset.get("name")))
        rows.append(
            {
                "name": asset.get("name"),
                "asset_id": asset.get("asset_id"),
                "id_space": ID_SPACE,
                "sources": list(asset.get("sources") or []),
                **({"source_ids": [dict(p) for p in asset["source_ids"]]} if "source_ids" in asset else {}),
                "provenance": asset.get("provenance") or PROVENANCE_INFERRED,
                "issue_count": 0,
                "open_issue_count": 0,
                "kev": False,
                "max_cvss": None,
            }
        )
        added += 1
    answer["asset_count"] = int(answer.get("asset_count") or 0) + added
    return answer


def card_line(attached: Iterable[Mapping[str, Any]]) -> str | None:
    """``Assets: web-1 (inferred from a name match), ...``, ``None`` when nothing is attached (pure)."""
    shown = list(attached)
    if not shown:
        return None
    parts = [
        f"{a.get('name')} ({_WORDS.get(str(a.get('provenance')), str(a.get('provenance')))})"
        for a in shown[:_MAX_LINE_ASSETS]
    ]
    more = len(shown) - _MAX_LINE_ASSETS
    tail = f", and {more} more" if more > 0 else ""
    return f"{ASSETS_LEAD} {', '.join(parts)}{tail}."


def has_line(ask: Mapping[str, Any] | None) -> bool:
    """Whether an ask already states the assets line (its context names it)."""
    return ASSETS_LEAD.casefold() in str((ask or {}).get("context") or "").casefold()


async def complete_gate_ask(
    db: AsyncSession, correlation_key: object, ask: Mapping[str, Any] | None
) -> Mapping[str, Any] | None:
    """*ask* with the ``Assets:`` line after the agent's subject when its case has attached assets.

    Only the remediation and mobilize gates of a case (``ctem_version_match.GATE_KEY_PREFIXES``).
    Never fails a work item write: a case that cannot be read leaves the ask as given.
    """
    if not ask or has_line(ask):
        return ask
    from app.services.ctem_version_match import case_id_of

    case_id = case_id_of(correlation_key)
    if case_id is None:
        return ask
    from app.models.ctem_case import CtemCase

    try:
        case = await db.get(CtemCase, case_id)
    except Exception:  # the card is written whatever the case read answers
        logger.info("CTEM case assets unavailable for %s", case_id, exc_info=True)
        return ask
    line = card_line(attached_assets(getattr(case, "validations", None))) if case is not None else None
    if line is None:
        return ask
    from app.services.decision_ask import full_context, lead_full_context

    return lead_full_context(dict(ask), line, full_context(ask), _MAX_CONTEXT_CHARS)
