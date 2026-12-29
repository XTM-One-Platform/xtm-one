# SPDX-License-Identifier: Apache-2.0

"""The findings closed before OpenCTI applied their withdrawal (#7292): their objects found again and withdrawn.

Until #7292 a deletion left ``outbound_ids`` as soon as OpenCTI took its bundle, and the deletion of a relationship
was never applied: the ``has`` of a fixed finding stayed in OpenCTI with no key to delete it by (its Note and its
System too, where the OpenCTI lost the whole bundle). The ids are deterministic, so the closed findings the store
still holds give them back. :func:`adopt_orphans` asks OpenCTI which exist and puts the ones XTM One alone wrote back
in ``outbound_ids``; the withdrawal pass of the same run then deletes them, confirmed like any other.

It runs once per findings push, after a whole read, page by page within :data:`ORPHAN_BUDGET_SECONDS` a run, and goes
on at the next run from the cursor it stopped at. An object that carries someone else's trace, or none of XTM One's,
is left and counted. A Vulnerability or a Software is never a candidate.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import Any

from app.services.inventory import outbound_opencti as cti
from app.services.inventory import outbound_opencti_deletions as deletions_of

logger = logging.getLogger(__name__)

#: How long one run looks for them, reads of OpenCTI included; the page in hand is always finished.
ORPHAN_BUDGET_SECONDS = 120.0


def candidates(
    findings: Iterable[Mapping[str, Any]],
    assets: Mapping[str, Sequence[Mapping[str, Any]]],
    tracked: Mapping[str, str],
    wanted: Collection[str],
) -> dict[str, str]:
    """``{outbound key: STIX id}`` of what a push of *findings* may have left in OpenCTI (pure).

    A finding was pushed on the System of its merged asset, under any of its names (one System per record name before
    #5082), or on one of its own. What the push still tracks, or an open finding still wants, is no candidate.
    """
    from app.services import exposure_distribution_opencrq as crq

    systems = cti.canonical_systems(assets)
    index = crq.asset_key_index(assets)
    by_name = cti.name_index(systems)
    out: dict[str, str] = {}
    for finding in findings:
        raw_key = str(finding.get("finding_key") or "").strip()
        if not raw_key or finding.get("kind") == "secret":
            continue
        keys = [str(finding.get("asset_key") or ""), *(str(k) for k in finding.get("identity_keys") or [])]
        asset_id, _reason = crq.match_asset(finding, index)
        system = systems.get(asset_id) if asset_id else None
        if system is None:
            system = next((by_name[cti._fold(k)] for k in keys if cti._fold(k) in by_name), None)
        own = cti._finding_asset_name(keys)
        names = {name for name in (own, *((system.name, *system.aliases) if system else ())) if name}
        for name in names:
            if cti.is_cve_finding(finding):
                has = cti.relationship_stix_id(
                    cti.FINDING_RELATIONSHIP, cti.system_stix_id(name), cti.vulnerability_stix_id(raw_key)
                )
                out[cti.finding_key(name, raw_key)] = has
            else:
                out[cti.note_key(name, raw_key)] = cti.note_stix_id(name, raw_key)
        if own and cti._fold(own) not in by_name:
            out[cti.finding_system_key(own)] = cti.system_stix_id(own)
    held = set(tracked.values())
    return {k: v for k, v in out.items() if k not in wanted and k not in tracked and v not in held}


def _provable(key: str, node: Mapping[str, Any]) -> bool:
    """Whether *node* is proven to be what a findings push wrote under *key*: its mark, and nobody else's trace."""
    if node.get("shared") or not deletions_of.marked_ours(node):
        return False
    if key.startswith(cti.FINDING_SYSTEM_PREFIX):
        # The System of an inventory asset carries another description: it is the inventory push's to delete.
        return cti._fold(node.get("description")) == cti._fold(cti.FINDING_SYSTEM_DESCRIPTION)
    return True


async def adopt_orphans(
    db: Any,
    gql: Any,
    organization_id: uuid.UUID,
    assets: Mapping[str, Sequence[Mapping[str, Any]]],
    ids: dict[str, str],
    current: dict[str, dict[str, Any]],
    *,
    wanted: Collection[str],
    previous: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Put the orphans of the closed findings back in *ids* and *current*; where the clean-up stands after this run.

    *wanted* holds what the open findings of a whole read keep; *previous* is where the last run left it. An error of
    OpenCTI ends the pass on the page in hand, which the next run reads again.
    """
    from app.models.exposure_finding import FINDING_STATES
    from app.services.exposure_distribution import encode_cursor
    from app.services.exposure_findings import parse_cursor

    state = {"cursor": "", "done": False, "found": 0, "left": 0, **dict(previous or {})}
    if state["done"]:
        return state
    try:
        start = parse_cursor(str(state["cursor"])) if state["cursor"] else None
    except ValueError:
        start = None
    closed = tuple(s for s in FINDING_STATES if s != "open")
    pager = cti.finding_pages(db, organization_id, start=start, states=closed)
    began = time.monotonic()
    async for page in pager.pages_iter():
        await db.commit()  # #6495: no connection is held while OpenCTI's side is read
        asked = candidates(page, assets, ids, wanted)
        owners, err = await deletions_of.read_owners(gql, asked.values())
        if err:
            logger.warning("OpenCTI orphans of closed findings not read, tried again next run: %s", err)
            return state
        for key, object_id in asked.items():
            node = owners.get(object_id)
            if node is None or node.get("is_inferred"):
                continue
            if _provable(key, node):
                ids[key] = str(node.get("standard_id") or object_id)
                current[ids[key]] = node
                state["found"] += 1
            else:
                state["left"] += 1
        state["cursor"] = encode_cursor(pager.next_cursor)
        state["done"] = pager.next_cursor is None
        if state["done"] or time.monotonic() - began >= ORPHAN_BUDGET_SECONDS:
            break
    logger.info("OpenCTI orphans of closed findings: %s", state)
    return state
