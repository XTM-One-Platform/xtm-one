# SPDX-License-Identifier: Apache-2.0

"""Findings to inventory assets: one matcher, and the per-source option "Assets from findings" (#5219 S4).

Sam, 12 Dec 2026: "0 dependencies, the reconciliation is done within our inventory ... if the finding carry an
asset, the asset is created on the fly, or not ... an option during source of signals/findings configuration".

- A findings reader (``ctem_scanner_findings``, ``ctem_code_findings_sync``) keeps what it read in the findings
  layer whatever the inventory holds; no inventory sync is needed and none is called.
- :func:`asset_key_index` and :func:`match_asset` are the one matcher: a finding sits on the one merged asset
  whose identity values name its asset key or one of its identity keys. The distributors (OpenCRQ, OpenAEV,
  OpenCTI) and :func:`reconcile` read it, so a finding lands on the asset every push names.
- Per source integration, :data:`MATCH_ONLY` (the default) keeps an unmatched finding in the layer, pushable,
  with no asset; :data:`CREATE` writes one inventory record per unmatched asset from the finding's identity
  keys, owned by that source (``source`` the provider, ``sync_id`` ``findings:<integration id>``), deduped by
  its asset key, and removed once no open finding of that integration sits on it or another source holds it.

The option lives on the integration's intake row (``exposure_intake.state``), beside its last run: no schema
change. Rules only, no model call; nothing is written to a source.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: The option values: keep an unmatched finding without an asset, or create the asset from the finding.
MATCH_ONLY = "match_only"
CREATE = "create"
MODES: tuple[str, ...] = (MATCH_ONLY, CREATE)
#: The key of the option on ``exposure_intake.state``.
STATE_KEY = "assets_from_findings"
#: The ``sync_id`` prefix of the records this module writes: ``findings:<integration id>``.
SYNC_PREFIX = "findings:"
#: The suffix of the ``source`` of those records (:func:`source_of`).
SOURCE_SUFFIX = "_findings"
#: Row fields whose value names an asset the way a finding's ``asset_key`` does.
ASSET_KEY_FIELDS: tuple[str, ...] = ("cloud_resource_id", "hostname", "fqdn", "serial", "device_id", "external_id")
#: Records one upsert carries (``organization_asset_records.MAX_BATCH`` is the hard cap).
WRITE_BATCH = 2000
#: Assets created per run at most: the rest wait for the next run, counted.
MAX_CREATED = 20_000


def norm(value: Any) -> str:
    """The form an identity value is compared in (pure): trimmed, case-folded, no trailing dot."""
    return str(value or "").strip().casefold().rstrip(".")


def asset_key_index(assets: Mapping[str, Sequence[Mapping[str, Any]]]) -> dict[str, str]:
    """``{normalised key: XTM One asset id}`` of every asset's identity values; a key two assets share is dropped."""
    seen: dict[str, set[str]] = {}
    for asset_id, rows in assets.items():
        for row in rows:
            for name in ASSET_KEY_FIELDS:
                raw = row.get(name)
                for value in raw if isinstance(raw, list) else [raw]:
                    key = norm(value)
                    if key:
                        seen.setdefault(key, set()).add(asset_id)
    return {k: next(iter(v)) for k, v in seen.items() if len(v) == 1}


def finding_keys(finding: Mapping[str, Any]) -> list[str]:
    """The asset key then the identity keys of *finding* (pure)."""
    return [str(finding.get("asset_key") or ""), *[str(k) for k in finding.get("identity_keys") or []]]


def match_asset(finding: Mapping[str, Any], index: Mapping[str, str]) -> tuple[str, str]:
    """``(XTM One asset id, "")`` of the one asset *finding* sits on, else ``("", skip reason)`` (pure).

    No match is ``asset_unresolved``, two assets ``asset_ambiguous``.
    """
    matches = {index[n] for n in (norm(k) for k in finding_keys(finding)) if n in index}
    if len(matches) != 1:
        return "", ("asset_unresolved" if not matches else "asset_ambiguous")
    return next(iter(matches)), ""


def mode_of(state: Any) -> str:
    """The option an intake ``state`` holds (pure): :data:`MATCH_ONLY` unless it says :data:`CREATE`."""
    value = state.get(STATE_KEY) if isinstance(state, Mapping) else None
    return CREATE if value == CREATE else MATCH_ONLY


def sync_id(integration_id: Any) -> str:
    return f"{SYNC_PREFIX}{str(integration_id or '').lower()}"[:64]


def source_of(provider: str) -> str:
    """The ``source`` of a record created from *provider*'s findings: ``<provider>_findings`` (pure).

    Never the provider's own source, so a created record never shares a ``(source, external_id)`` with the
    record that provider's asset sync wrote for the same device (a Defender device id is both).
    """
    return f"{str(provider or '').strip().lower()[:60] or 'source'}{SOURCE_SUFFIX}"


def _is_id(value: str, asset_key: str) -> bool:
    """Whether *value* is the reader's own asset id (its asset key or a UUID), never a host name (pure)."""
    if value == asset_key:
        return True
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


def asset_row(provider: str, integration_id: Any, finding: Mapping[str, Any]) -> dict[str, Any] | None:
    """The inventory record a finding's asset is created as (pure); ``None`` when it names nothing usable.

    The name is its first host-like key (FQDN, then hostname), else its asset key. A key that reads as a code
    repository makes a ``source_code`` / ``code_repository`` record with its URL; a host key or an address a
    ``host``; anything else a ``generic_asset``. Only identity the finding carries is written.
    """
    from app.services.inventory import asset_identity as identity

    asset_key = str(finding.get("asset_key") or "").strip()
    if not asset_key:
        return None
    # The reader's own asset key (a device id, a scanner uuid) is never read as a host name: only the
    # identity keys the source gave name the host; a repository may be named by either.
    keys = [k for k in (str(v).strip() for v in finding.get("identity_keys") or []) if k and not _is_id(k, asset_key)]
    fqdns = list(dict.fromkeys(f for k in keys if (f := identity.normalize_identifier("fqdn", k))))
    hosts = list(dict.fromkeys(h for k in keys if (h := identity.normalize_identifier("hostname", k))))
    ips = list(dict.fromkeys(i for k in keys if (i := identity.normalize_identifier("ip", k))))[:10]
    repos = list(dict.fromkeys(r for k in [*keys, asset_key] if (r := identity.normalize_identifier("repository", k))))
    row: dict[str, Any] = {
        "source": source_of(provider),
        "external_id": asset_key[:200],
        "sync_id": sync_id(integration_id),
    }
    if repos and str(finding.get("kind") or "") == "code_flaw":
        row.update(
            name=repos[0].split("/", 1)[1][:200],
            category="source_code",
            subcategory="code_repository",
            url=f"https://{repos[0]}"[:500],
        )
        return row
    name = (fqdns[0] if fqdns else "") or next((k for k in keys if identity.normalize_identifier("hostname", k)), "")
    row["name"] = (name or asset_key)[:200]
    if fqdns or hosts or ips:
        row["category"] = "host"
        if fqdns:
            row["fqdn"] = fqdns[0][:255]
        if hosts:
            row["hostname"] = hosts[0][:255]
        if ips:
            row["ip"] = ips
    else:
        row["category"] = "generic_asset"
    return row


@dataclass
class Reconciled:
    """What :func:`reconcile` did on one integration's open findings."""

    matched: int = 0
    unmatched: int = 0
    assets_created: int = 0
    assets_removed: int = 0
    error: str = ""

    def as_run(self) -> dict[str, int]:
        return {
            "matched": self.matched,
            "unmatched": self.unmatched,
            "assets_created": self.assets_created,
            "assets_removed": self.assets_removed,
        }


async def _open_assets(
    db: AsyncSession, organization_id: uuid.UUID, provider: str, integration_id: str
) -> list[dict[str, Any]]:
    """One open finding per asset key of *integration_id*: its asset key, identity keys and kind."""
    from app.models.exposure_finding import ExposureFinding as F
    from app.services.exposure_findings import provider_key

    rows = (
        await db.execute(
            select(F.asset_key, F.identity_keys, F.kind)
            .where(
                F.organization_id == organization_id,
                F.source_provider == provider_key(provider),
                F.integration_id == integration_id,
                F.state == "open",
            )
            .distinct(F.asset_key)
            .order_by(F.asset_key)
        )
    ).all()
    return [{"asset_key": a, "identity_keys": list(k or []), "kind": kind} for a, k, kind in rows]


async def _own_count(db: AsyncSession, organization_id: uuid.UUID, source: str, own: str) -> int:
    from app.models.organization_asset_record import OrganizationAssetRecord as R

    return int(
        (
            await db.execute(
                select(func.count()).where(R.organization_id == organization_id, R.source == source, R.sync_id == own)
            )
        ).scalar()
        or 0
    )


def plan(
    findings: Iterable[Mapping[str, Any]],
    others: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    provider: str,
    integration_id: Any,
    mode: str,
) -> tuple[Reconciled, list[dict[str, Any]]]:
    """``(counts, rows to keep)``: each asset matched on the inventory *others* hold, and in :data:`CREATE`
    mode the record of each unmatched asset (pure).

    *others* is the inventory without the records this integration created, so an asset another source now
    holds is matched and its created record leaves.
    """
    index = asset_key_index(others)
    out = Reconciled()
    rows: list[dict[str, Any]] = []
    for finding in findings:
        asset_id, _reason = match_asset(finding, index)
        if asset_id:
            out.matched += 1
            continue
        out.unmatched += 1
        if mode == CREATE and len(rows) < MAX_CREATED and (row := asset_row(provider, integration_id, finding)):
            rows.append(row)
    return out, rows


async def reconcile(
    db: AsyncSession, organization_id: uuid.UUID, provider: str, integration_id: Any, *, mode: str
) -> Reconciled:
    """Match the open findings of *integration_id* on the inventory, and apply its option; commits, never raises.

    Called by a findings reader after a complete read only. A busy inventory (another writer holds the lock)
    leaves the findings as they are and says so in ``error``: the next run reconciles.
    """
    from app.services.inventory import asset_records as records
    from app.services.inventory.outbound_opencrq import asset_rows_by_asset

    iid = str(integration_id or "").lower()
    own = sync_id(iid)
    source = source_of(provider)
    result = Reconciled()
    try:
        findings = await _open_assets(db, organization_id, provider, iid)
        pairs: list[tuple[str, dict[str, Any]]] = []
        after: tuple[str, uuid.UUID] | None = None
        while True:
            batch = await records.asset_rows(db, organization_id, limit=records.MAX_BATCH, after=after)
            pairs.extend(
                (str(r.asset_id or r.id), records.record_row(r))
                for r in batch
                if not (r.source == source and r.sync_id == own)
            )
            if len(batch) < records.MAX_BATCH:
                break
            after = (batch[-1].name_key, batch[-1].id)
        result, rows = plan(findings, asset_rows_by_asset(pairs), provider=provider, integration_id=iid, mode=mode)
        if not rows and not await _own_count(db, organization_id, source, own):
            return result
        actor = f"findings:{source}"
        for start in range(0, len(rows), WRITE_BATCH):
            written = await records.upsert_records(
                db, organization_id, rows[start : start + WRITE_BATCH], origin=f"sync:{own}", actor=actor
            )
            result.assets_created += len(written.created)
        removed = await records.remove_gone(
            db,
            organization_id,
            source=source,
            sync_id=own,
            seen_external_ids=[r["external_id"] for r in rows],
            actor=actor,
        )
        result.assets_removed = len(removed)
        await db.commit()
    except Exception as exc:  # the findings stay kept; the inventory step says why it did not run
        logger.warning("assets from findings of %s %s not reconciled", provider, iid, exc_info=True)
        try:
            await db.rollback()
        except Exception:
            logger.debug("rollback after a lost reconcile failed", exc_info=True)
        result.error = f"assets from findings: {type(exc).__name__}: {str(exc)[:160]}"
    return result


def reader_providers() -> frozenset[str]:
    """The providers whose findings reader reconciles here, so their "Assets from findings" option applies.

    The scanner and EDR readers (``ctem_scanner_findings.READERS``) and the code readers
    (``ctem_code_findings_sync.PROVIDERS``); the Sources page offers the option on those sources alone.
    """
    from app.services.ctem.sources.code_findings_sync import PROVIDERS
    from app.services.ctem.sources.scanner_findings_sync import READERS

    return frozenset({*READERS, *PROVIDERS})


def reader_covers(provider: str, path: str, name: str) -> bool:
    """#7158: whether the findings reader of *provider* reads its signal source *name* on trigger path *path* (pure).

    Read from the specs the reader records under: a source no spec takes (one that only comes by webhook) is not
    covered, so the reader's run says nothing of it.
    """
    from app.services.ctem.sources import code_findings as ctem_code_findings
    from app.services.ctem.sources import code_findings_sync as ctem_code_findings_sync
    from app.services.ctem.sources import scanner_findings_sync as ctem_scanner_findings

    specs: tuple[ctem_code_findings.FindingSpec, ...]
    if provider in ctem_scanner_findings.READERS:
        specs = (ctem_scanner_findings.spec_of(provider),)
    elif provider in ctem_code_findings_sync.PROVIDERS:
        specs = ctem_code_findings.specs_of(provider)
    else:
        return False
    return any(spec.trigger_path == path and name in (spec.source_name, *spec.lists) for spec in specs)


async def modes(db: AsyncSession) -> dict[str, str]:
    """Integration id to its option; an integration with no row or no option is :data:`MATCH_ONLY` (absent)."""
    from app.models.exposure_finding import ExposureIntake

    try:
        rows = (await db.execute(select(ExposureIntake.integration_id, ExposureIntake.state))).all()
    except Exception:  # an unread option never stops a reader: match only
        logger.debug("assets from findings options not read", exc_info=True)
        return {}
    return {str(iid).lower(): CREATE for iid, state in rows if mode_of(state) == CREATE}


async def set_mode(
    db: AsyncSession, integration_id: uuid.UUID, *, provider: str, mode: str, actor: str | None = None
) -> dict[str, Any]:
    """Set one integration's option; the caller commits. The intake switch and the last run are kept."""
    from app.models.exposure_finding import ExposureIntake

    if mode not in MODES:
        raise ValueError(f"mode must be one of {', '.join(MODES)}")
    row = (
        await db.execute(select(ExposureIntake).where(ExposureIntake.integration_id == integration_id))
    ).scalar_one_or_none()
    if row is None:
        row = ExposureIntake(integration_id=integration_id, provider=provider[:40], enabled=True, state={})
        db.add(row)
    row.state = {**(row.state if isinstance(row.state, dict) else {}), STATE_KEY: mode}
    row.changed_by = (actor or "")[:64] or None
    await db.flush()
    return {"integration_id": str(integration_id), "provider": row.provider, STATE_KEY: mode}
