# SPDX-License-Identifier: Apache-2.0

"""#4418: one-off repair of the OpenAEV finding signals whose subject was the finding id.

Before #4418 the OpenAEV listener recorded a ``finding_created`` signal with the subject
``openaev finding <id>`` on the asset axis, so a case it joined showed the finding id as an
affected asset and held a second exposure key ``<kind>:asset/openaev finding <id>`` next to the
real host's. This repair gives each such signal the asset its own evidence names
(:func:`~app.integrations.providers.openaev.deliveries.finding_subject`: the finding's location, else the
host, IP or URL of its value) and, on the case it belongs to, replaces the pseudo key with the key
the signal now opens (dropped when the case already holds it). A signal whose evidence names no
asset keeps the finding id as its reference, which the case views never show as an asset; its
case key moves to ``<kind>:finding/<id>``. The dedupe key, state, decision and dates never change.

Repair version 2 (#4418 retest): a legacy signal whose stored evidence names no asset (an older
delivery kept only the event line) has its finding's location read once from OpenAEV (the finding,
then the name of each of its first :data:`LOCATION_ASSETS_READ` assets), at most
:data:`MAX_READS_PER_RUN` findings per organization and run; the names found are written on its
evidence as ``assets`` and the first one becomes its subject. The case's ``<kind>:finding/<id>``
key then moves to the asset key too. A finding OpenAEV does not answer is left as is and counted
(``unread``), and so is one past the read cap (``capped``): the boot run records itself done only when
both are zero, so the next boot continues. A finding OpenAEV answered with no location is flagged on
its evidence (:data:`LOCATION_READ_EVIDENCE`) and never read again.

Repair version 3 (#4418 second retest): one read cap per run left most legacy findings for later boots
(2,298 of 2,501 capped on one organization), and a boot only comes with the next deploy. The boot run
now runs passes until no finding is capped, at most :data:`MAX_PASSES_PER_BOOT`, pausing
:data:`PASS_PAUSE_SECONDS` between them, and stops early on a pass that settles nothing (located or
flagged). A finding whose evidence names no integration is flagged without a read and never counts
against the cap.

Idempotent: a second run finds nothing to change. Dry run by default (the counts, no write).
:func:`run_upgrade_repair` runs it once per build of :data:`UPGRADE_REPAIR_VERSION`, at boot, on
every organization (one replica at a time, under an advisory lock).
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.models.ctem_case import CtemCase
from app.models.ctem_signal import CtemSignal

logger = logging.getLogger(__name__)

#: Rows one page reads; a call reads every page.
PAGE = 500
#: The repair version the boot run last ran for; a new rule bumps it so the next boot runs again.
UPGRADE_REPAIR_VERSION = "4418-3"
#: The Redis key that records the boot repair ran for :data:`UPGRADE_REPAIR_VERSION`.
UPGRADE_MARKER_KEY = f"ctem:finding-subject-repair:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-finding-subject-repair"


#: The most findings one organization has read from OpenAEV in one repair run (version 2).
MAX_READS_PER_RUN = 200
#: The most location assets of one finding read for their name.
LOCATION_ASSETS_READ = 3
#: The evidence flag of a finding OpenAEV answered with no named location: never read again.
LOCATION_READ_EVIDENCE = "finding_location_read"
#: The most repair passes one boot runs while findings are left past the read cap (version 3).
MAX_PASSES_PER_BOOT = 30
#: The pause between two passes of one boot, so OpenAEV is never read in one burst.
PASS_PAUSE_SECONDS = 2.0


def pseudo_case_keys(keys: list[str] | None, finding_id: str, *, finding_axis: bool = False) -> list[str]:
    """The keys of *keys* that put *finding_id* on the asset axis (``<kind>:asset/openaev finding <id>``, pure).

    With *finding_axis*, also the ``<kind>:finding/<id>`` key the finding opened while it named no
    asset: the signal now has one, so that key moves to the asset's.
    """
    from app.services.ctem.assets.finding_reference import finding_ref_id

    wanted = finding_id.strip().lower()
    out: list[str] = []
    for key in keys or []:
        head, sep, subject = str(key).partition("/")
        if not sep:
            continue
        on_asset = head.endswith(":asset") and (finding_ref_id(subject) or "").lower() == wanted
        on_finding = finding_axis and head.endswith(":finding") and subject.strip().lower() == wanted
        if on_asset or on_finding:
            out.append(key)
    return out


_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)


def stored_asset_names(evidence: dict[str, Any]) -> list[str]:
    """The asset names of a stored finding evidence, the ones the live path passes as named (pure).

    The live listener takes the named assets of the finding's location before the host its value
    names (:func:`~app.integrations.providers.openaev.deliveries.finding_subject`). The stored evidence keeps
    them in ``assets``, where an asset OpenAEV answered no name for is its id: an id is left out, so
    the repair picks the subject the live path picks. A ``computer`` or ``asset`` finding whose value
    is no host name also has that value in ``assets``, before the location's; the live path never
    passes it as named, so it is left out too (the stored value is cut at 300 characters).
    """
    values = evidence.get("assets")
    kind = str(evidence.get("finding_type") or "").strip().lower()
    own_value = str(evidence.get("finding_value") or "").strip() if kind in {"computer", "asset"} else ""
    out: list[str] = []
    for value in values if isinstance(values, list) else []:
        text_value = str(value or "").strip()
        if own_value and text_value[:300] == own_value:
            continue
        if text_value and not _UUID_RE.match(text_value) and text_value not in out:
            out.append(text_value)
    return out


async def read_location_names(evidence: dict[str, Any], finding_id: str) -> list[str] | None:
    """The names of the assets OpenAEV locates *finding_id* on (version 2 of the repair).

    One ``GET /api/findings/{id}`` (it answers the location assets by id), then each of the first
    :data:`LOCATION_ASSETS_READ` assets read for its name, else its hostname. ``[]`` when OpenAEV
    answers the finding is gone or locates it on no named asset, or when the evidence names no
    integration (it can never be read), ``None`` when OpenAEV was not reached (retried at the next
    boot). Never raises.
    """
    from app.integrations.providers.openaev._common import parse_finding
    from app.services.ctem.cases.openaev_events import read_asset_facts
    from app.services.ctem.repairs.openaev_finding_relabel import _integration_of, _read
    from app.services.ctem.scoping.openaev_injects import GONE

    integration_id = _integration_of(evidence)
    if not integration_id:
        return []
    try:
        body = await _read(integration_id, finding_id)
        if body is GONE:
            return []
        finding = parse_finding(body) if isinstance(body, dict) else None
        if finding is None:
            return None
        names = [n for _i, n in finding.assets if n]
        for asset_id in [i for i, n in finding.assets if i and not n][:LOCATION_ASSETS_READ]:
            facts = await read_asset_facts(integration_id, asset_id)
            name = str((facts or {}).get("asset_name") or (facts or {}).get("asset_hostname") or "").strip()
            if name:
                names.append(name[:300])
    except Exception as exc:
        logger.warning(
            "CTEM #4418 repair: finding %s location not read (%s)", finding_id, format_exception_message(exc)
        )
        return None
    return list(dict.fromkeys(names))


def replaced_keys(keys: list[str] | None, stale: list[str], new: str) -> list[str]:
    """*keys* with every *stale* key gone and *new* in place of the first one, never twice (pure)."""
    out: list[str] = []
    for key in keys or []:
        if key in stale:
            key = new
        if key not in out:
            out.append(key)
    return out


async def repair_finding_subjects(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    dry_run: bool = True,
    page: int = PAGE,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Give the OpenAEV finding signals of *organization_id* their asset subject (#4418). The caller commits."""
    from app.integrations.providers.openaev.deliveries import finding_subject
    from app.services.ctem.assets.finding_reference import FINDING_REF_PREFIX, finding_ref_id
    from app.services.ctem.repairs.openaev_finding_relabel import _integration_of
    from app.services.ctem.scoping.fix_resolution import fix_of
    from app.services.ctem.scoping.open_cases import locked_case

    out: dict[str, Any] = {
        "dry_run": dry_run,
        "scanned": 0,
        "resubjected": 0,
        "no_asset": 0,
        "case_keys": 0,
        "located": 0,
        "unread": 0,
        "capped": 0,
        "settled": 0,
        "verticals": [],
    }
    reads = 0
    verticals: set[str] = set()
    at = now or datetime.now(UTC)
    size = max(1, int(page))
    after: uuid.UUID | None = None
    while True:
        query = select(CtemSignal).where(
            CtemSignal.organization_id == organization_id,
            CtemSignal.source_provider == "openaev",
            CtemSignal.subject_ref.ilike(f"{FINDING_REF_PREFIX}%"),
        )
        if after is not None:
            query = query.where(CtemSignal.id > after)
        rows = list((await db.execute(query.order_by(CtemSignal.id).limit(size))).scalars())
        for row in rows:
            finding = finding_ref_id(row.subject_ref)
            if not finding:
                continue
            out["scanned"] += 1
            evidence = row.evidence if isinstance(row.evidence, dict) else {}
            subject = finding_subject(evidence, stored_asset_names(evidence))
            located: list[str] = []
            nowhere = False
            if not subject and not dry_run and not evidence.get(LOCATION_READ_EVIDENCE):
                if not _integration_of(evidence):
                    # No integration to read it with: flagged, never read, never counted against the cap.
                    nowhere = True
                elif reads >= MAX_READS_PER_RUN:
                    # Past the cap: left for the next boot, which the unset marker lets run.
                    out["capped"] += 1
                else:
                    # Version 2: the stored evidence names no asset; OpenAEV is asked once where the finding is.
                    reads += 1
                    found = await read_location_names(evidence, finding)
                    if found is None:
                        out["unread"] += 1
                    elif found:
                        located = found
                        subject = found[0]
                        out["located"] += 1
                    else:
                        nowhere = True
            if subject:
                out["resubjected"] += 1
            else:
                out["no_asset"] += 1
            case = await db.get(CtemCase, row.case_id) if row.case_id else None
            stale = pseudo_case_keys(case.keys if case else None, finding, finding_axis=bool(subject))
            if stale:
                out["case_keys"] += 1
            if case is not None and (subject or stale):
                verticals.add(str(getattr(case, "vertical", None) or "cyber"))
            if dry_run:
                continue
            if located:
                merged = dict(evidence)
                merged["assets"] = list(dict.fromkeys([*stored_asset_names(evidence), *located]))
                row.evidence = merged
            elif nowhere:
                row.evidence = {**evidence, LOCATION_READ_EVIDENCE: True}
            if located or nowhere:
                out["settled"] += 1
            if subject:
                row.subject_ref = subject
                row.updated_at = at
            # #7243: replaced in the keys the case holds now, read again under its lock.
            if case is not None and stale and (held := await locked_case(db, case.id)) is not None:
                held.keys = replaced_keys(held.keys, stale, fix_of(row).key)
        if not dry_run:
            await db.flush()
        if len(rows) < size:
            break
        after = rows[-1].id
    out["verticals"] = sorted(verticals)
    if not dry_run and verticals:
        from app.services.ctem.cases.view_generation import forget_all_views

        # The cached case views listed the pseudo row: the next read of each viewer rebuilds them.
        for vertical in sorted(verticals):
            await forget_all_views(vertical)
    logger.info("CTEM #4418 finding subject repair: %s", out)
    return out


async def _upgrade_done() -> bool | None:
    """Whether the boot repair already ran for this version; ``None`` when Redis cannot say."""
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.exists(UPGRADE_MARKER_KEY))
    except Exception as exc:
        logger.warning("CTEM finding subject repair: marker not read (%s)", format_exception_message(exc))
        return None


async def _mark_upgrade_done() -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
    except Exception as exc:
        logger.warning("CTEM finding subject repair: marker not written (%s)", format_exception_message(exc))


async def _repair_organization(org_id: uuid.UUID) -> dict[str, int]:
    """One organization repaired in passes until no finding is past the read cap (version 3).

    At most :data:`MAX_PASSES_PER_BOOT` passes, :data:`PASS_PAUSE_SECONDS` apart; a pass that
    settles nothing stops the loop (what is left is unread, retried at the next boot). Each pass
    commits. Answers the counts of the first pass for ``scanned`` and ``no_asset`` and the sums
    of every pass for what changed; ``capped`` and ``unread`` are the last pass's.
    """
    import asyncio

    from app.core.database import async_session

    summed = ("resubjected", "case_keys", "located", "settled")
    out: dict[str, int] = {"passes": 0}
    for _ in range(MAX_PASSES_PER_BOOT):
        async with async_session() as db:
            one = await repair_finding_subjects(db, org_id, dry_run=False)
            await db.commit()
        out["passes"] += 1
        if out["passes"] == 1:
            out["scanned"] = int(one.get("scanned") or 0)
            out["no_asset"] = int(one.get("no_asset") or 0)
        for name in summed:
            out[name] = out.get(name, 0) + int(one.get(name) or 0)
        out["unread"] = int(one.get("unread") or 0)
        out["capped"] = int(one.get("capped") or 0)
        if not out["capped"] or not int(one.get("settled") or 0):
            break
        await asyncio.sleep(PASS_PAUSE_SECONDS)
    return out


async def run_upgrade_repair() -> dict[str, int]:
    """#4418: repair the finding subjects of every organization once per repair version, at boot.

    One replica at a time (a session advisory lock); a run already recorded for
    :data:`UPGRADE_REPAIR_VERSION` is skipped. Each organization runs in passes until no finding
    is past the read cap (:func:`_repair_organization`). The run is recorded only when no finding
    was left unread or past the read cap, so the next boot continues where this one stopped. The
    repair is idempotent, so a marker Redis could not read only costs a scan that finds nothing.
    Never raises; answers the summed counts.
    """
    from app.core.database import async_session
    from app.models.organization import Organization

    counted = ("scanned", "resubjected", "no_asset", "case_keys", "located", "settled", "unread", "capped", "passes")
    totals: dict[str, int] = {"organizations": 0, **dict.fromkeys(counted, 0)}
    try:
        if await _upgrade_done():
            return totals
        async with async_session() as lock_db:
            taken = await lock_db.scalar(
                text("SELECT pg_try_advisory_lock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY}
            )
            if not taken:
                return totals
            try:
                org_ids = list((await lock_db.execute(select(Organization.id))).scalars())
                for org_id in org_ids:
                    out = await _repair_organization(org_id)
                    totals["organizations"] += 1
                    for name in counted:
                        totals[name] += int(out.get(name) or 0)
                if not totals["unread"] and not totals["capped"]:
                    await _mark_upgrade_done()
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.info("CTEM #4418 finding subject repair at upgrade: %s", totals)
    except Exception as exc:
        logger.error("CTEM finding subject repair at upgrade not run: %s", format_exception_message(exc))
    return totals


__all__ = [
    "pseudo_case_keys",
    "read_location_names",
    "repair_finding_subjects",
    "replaced_keys",
    "run_upgrade_repair",
    "stored_asset_names",
]
