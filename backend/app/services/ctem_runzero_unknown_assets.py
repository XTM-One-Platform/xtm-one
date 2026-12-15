# SPDX-License-Identifier: Apache-2.0

"""runZero assets no other inventory source knows, as path 7 CTEM signals (#3929, runZero slice).

runZero discovers what answers on the network (``organization_context_runzero``).
An asset it found that no other source of the inventory knows (no EDR, MDM,
cloud, CMDB, scanner or hand record merged into the same asset by the identity
engine) is a host on the attack surface that nobody declared: one path 7 signal
(``surface_drift``, lens ``outside``, subject ``asset``), its key
``unknown:<runZero asset id>``, recorded through
:func:`ctem_code_findings.record_findings` as the scanner findings are.

The evaluation runs after every asset write of the records
(:func:`organization_context_import.apply_record_import`), whatever the source:
a runZero sync that adds an asset records it, and the sync of another source
that now knows it closes its case members, as an asset runZero no longer lists
does. Above :data:`MAX_UNKNOWN` unknown assets nothing is recorded: that is a
coverage problem of the inventory, never a list of drifts, and it is logged.

It is the ``runzero:sync`` source of path 7 in the signal sources dialog, off
by default (#2436: a new source that mirrors no default-on source); an
administrator includes it. Rules only, no model call; nothing is written to runZero.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from typing import Any

from app.services.ctem_code_findings import FindingSpec
from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

logger = logging.getLogger(__name__)

PROVIDER = "runzero"
TRIGGER_PATH = "surface_drift"
LENS = "outside"
SUBJECT_KIND = "asset"
SOURCE_KIND = "sync"
#: The one "project" of the findings: every key is ``unknown:<runZero asset id>``.
GROUP = "unknown"
#: Above this many unknown assets the evaluation records nothing (a coverage problem, not drift).
MAX_UNKNOWN = 1000
_IDENTIFIER_CAP = 10


def _values(raw: Any) -> list[str]:
    if isinstance(raw, str):
        return [raw] if raw.strip() else []
    if isinstance(raw, list | tuple):
        return [str(v) for v in raw if str(v or "").strip()]
    return []


def unknown_asset_fields(finding: Mapping[str, Any]) -> dict[str, Any] | None:
    """The path 7 signal of one runZero asset no other source knows (pure), ``None`` without its key.

    The evidence names the asset by its runZero id, name and identity keys (``assets``), so the
    scope gate resolves it to the inventory asset, plus what runZero saw (addresses, type, OS, last seen).
    """
    external_id = str(finding.get("external_id") or "").strip()
    runzero_id = str(finding.get("runzero_id") or "").strip()
    if not external_id or not runzero_id:
        return None
    name = str(finding.get("name") or "").strip() or runzero_id
    evidence: dict[str, Any] = {"event": "runzero_unknown_asset", "runzero_asset_id": runzero_id}
    facts = {
        "hostname": str(finding.get("hostname") or ""),
        "os_family": str(finding.get("os_family") or ""),
        "last_seen": str(finding.get("last_seen") or ""),
    }
    evidence.update({k: v for k, v in facts.items() if v})
    if ips := _values(finding.get("ip"))[:_IDENTIFIER_CAP]:
        evidence["addresses"] = ips
    keys = [str(k) for k in finding.get("identity_keys") or []][:_IDENTIFIER_CAP]
    evidence["assets"] = list(dict.fromkeys(a for a in (name, runzero_id, *keys) if a))
    return {"external_id": external_id, "ref": name, "label": name, "evidence": evidence}


#: The unknown runZero assets of the records: path 7, lens outside, source ``runzero:sync``.
UNKNOWN_ASSETS = FindingSpec(PROVIDER, TRIGGER_PATH, LENS, SUBJECT_KIND, unknown_asset_fields, source_kind=SOURCE_KIND)


def finding_of(
    external_id: str, name: str, identifiers: Mapping[str, Any], fields: Mapping[str, Any]
) -> dict[str, Any]:
    """One unknown asset as the mapping :func:`unknown_asset_fields` reads (pure)."""
    keys: list[str] = []
    for kind in sorted(identifiers or {}):
        keys.extend(f"{kind}:{v}" for v in _values(identifiers[kind]))
    return {
        "external_id": f"{GROUP}:{external_id}",
        "runzero_id": external_id,
        "name": name or str((fields or {}).get("name") or ""),
        "hostname": (fields or {}).get("hostname") or "",
        "ip": (fields or {}).get("ip") or [],
        "os_family": (fields or {}).get("os_family") or "",
        "last_seen": (fields or {}).get("last_seen") or "",
        "identity_keys": keys,
    }


async def unknown_assets(db: AsyncSession, organization_id: uuid.UUID) -> list[dict[str, Any]]:
    """The runZero source records whose inventory asset no other source record joins, as findings."""
    from app.models.organization_asset import (OrganizationAsset,
                                               OrganizationAssetSource)

    other = aliased(OrganizationAssetSource)
    known_elsewhere = exists().where(
        other.organization_id == organization_id,
        other.asset_id == OrganizationAssetSource.asset_id,
        other.source != PROVIDER,
    )
    rows = await db.execute(
        select(
            OrganizationAssetSource.external_id,
            OrganizationAsset.name,
            OrganizationAssetSource.identifiers,
            OrganizationAssetSource.fields,
        )
        .join(OrganizationAsset, OrganizationAsset.id == OrganizationAssetSource.asset_id)
        .where(
            OrganizationAssetSource.organization_id == organization_id,
            OrganizationAssetSource.source == PROVIDER,
            ~known_elsewhere,
        )
        .order_by(OrganizationAssetSource.external_id)
    )
    return [finding_of(r[0], r[1], r[2] or {}, r[3] or {}) for r in rows.all()]


async def evaluate(db: AsyncSession, organization_id: uuid.UUID) -> dict[str, int]:
    """Record the unknown runZero assets and close the ones now known or gone; the counts. Never raises.

    The caller commits. Nothing is read when the source is off path 7 (the default).
    """
    from app.core.config import settings
    from app.services import ctem_code_findings
    from app.services.ctem_signal_sources import excluded_sources, is_excluded

    counts = {"recorded": 0, "closed": 0, "unknown": 0}
    if settings.is_copilot_like:
        return counts
    try:
        excluded = await excluded_sources(db, organization_id)
        if is_excluded(excluded, TRIGGER_PATH, PROVIDER, SOURCE_KIND):
            return counts
        await db.flush()
        found = await unknown_assets(db, organization_id)
        counts["unknown"] = len(found)
        if len(found) > MAX_UNKNOWN:
            logger.info(
                "CTEM runZero unknown assets: %d over %d, nothing recorded (an inventory coverage gap)",
                len(found),
                MAX_UNKNOWN,
            )
            return counts
        done = await ctem_code_findings.record_findings(
            db, {GROUP: found}, organization_id=organization_id, spec=UNKNOWN_ASSETS
        )
        counts["recorded"], counts["closed"] = done["recorded"], done["closed"]
    except Exception:
        logger.warning("CTEM runZero unknown assets not evaluated", exc_info=True)
    return counts
