# SPDX-License-Identifier: Apache-2.0

"""The findings of a case by signal, read from the current record of each device (#6688)."""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


def stamp(value: Any) -> str | None:
    if value is None:
        return None
    iso = getattr(value, "isoformat", None)
    return str(iso()) if callable(iso) else str(value)


def as_current(finding: Mapping[str, Any], judgement: Any) -> dict[str, Any]:
    """A rendered *finding* of a replaced record as the computer's current record makes it (pure, #6688).

    The version it runs is today's, never the one the old record ran; ``None`` when the inventory reads none. The date
    of the evidence is ``proven_at``: the finding keeps its own last listing, and no date its source reported it fixed.
    """
    out = {
        **finding,
        "asset_id": str(judgement.asset_id) if judgement.asset_id else finding.get("asset_id"),
        "installed_version": ", ".join(judgement.reading.versions) or None,
        "inventory_version": True,
    }
    if judgement.settled:
        out |= {"state": "fixed", "held_at": None, "silent_since": None, "returned_at": None}
        out |= {"settled_by": judgement.why, "proven_at": stamp(judgement.at), "fixed_at": None}
        out["reading_at"] = stamp(judgement.reading.read_at)
    elif finding.get("state") == "open":
        out |= {"not_assessed": True, "silent_since": None, "returned_at": None}
        if judgement.reading.below_fix:
            out |= {"below_fix": True, "reading_at": stamp(judgement.reading.read_at)}
    return out


async def findings_by_signal(
    db: AsyncSession,
    organization_id: uuid.UUID,
    signals: list[tuple[str, str]],
    products: Iterable[tuple[str, str | list[str]]] = (),
    flaw: Any = None,
) -> list[tuple[list[tuple[str, str]], dict[str, Any]]]:
    """The findings of *signals* (``(provider, source external id)`` pairs), each with the pairs that name it.

    #6705: the pairs tell the cases of a whole list page apart after one read of their findings.
    """
    from app.models.exposure_finding import ExposureFinding as F
    from app.services import exposure_findings as ef
    from app.services import exposure_replaced_records as replaced
    from app.services.exposure_finding_issues import views

    keys = list(dict.fromkeys((p, e) for p, e in signals if p and e))
    rows: list[Any] = []
    for start in range(0, len(keys), ef.CASE_MATCH_BATCH):
        batch = keys[start : start + ef.CASE_MATCH_BATCH]
        found = await db.execute(
            select(F).where(F.organization_id == organization_id, *ef.of_signals(batch), ef.on_an_asset())
        )
        # #6859: one row per issue of the signals: the version and product each one names, not the lead's.
        rows.extend(views(found.scalars().all(), set(batch)))
    # #6688: a finding of a replaced EDR record says what its computer's current record makes of it, each once.
    current = await replaced.current_findings(db, organization_id, rows, list(products), flaw)
    unique = list({id(c.row): c for c in current}.values())
    named_by: dict[int, list[tuple[str, str]]] = {}
    for row, c in zip(rows, current, strict=True):
        named_by.setdefault(id(c.row), []).append((str(row.source_provider or "").lower(), str(row.external_id or "")))
    names = await ef.asset_names(db, organization_id, [c.row for c in unique])
    return [
        (
            named_by[id(c.row)],
            as_current(ef.with_asset(c.row, names), c.judgement) if c.judgement else ef.with_asset(c.row, names),
        )
        for c in unique
    ]
