# SPDX-License-Identifier: Apache-2.0

"""#4292: the one-off relabel of the OpenAEV finding signals recorded with no finding read.

Until #4292 the receiver read a live ``finding_created`` finding with the integration
owner's credential; on a ``platform_managed`` row owned by the seed account OpenAEV
refused every read (401), so the signal kept OpenAEV's generic line with the finding id
(``[finding] ipv4 created (<id>)``, the #4211 unread label) and no host, IP or asset: the
scope gate had nothing to resolve it on (``subject_unresolved``). A text finding read
before #4292 was labelled with its whole composite DNS line.

This repair reads each such finding again (``ctem_openaev_events._read_object``, the
identities OpenAEV knows), writes the label the live path now composes
(``app.integrations.providers.openaev.deliveries.finding_label``) and the finding facts on the evidence, then
decides the signal again (``ctem_scope_gate_store.evaluate_one``). An administrator starts
it, never startup. ``dry_run`` (the default) reads nothing from OpenAEV and writes nothing:
it counts, over every finding signal, the ones that would be read again. Idempotent: a
relabelled signal carries its ``finding_type`` and is no candidate any more. An apply reads
one page per call (``next_cursor``).
"""

from __future__ import annotations

import logging
import re
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_signal import CtemSignal

logger = logging.getLogger(__name__)

#: OpenAEV's generic event line (``[finding] ipv4 created``) and the #4211 unread label (``Finding <id>``).
_GENERIC_LABEL = re.compile(r"^(?:\[finding\]\s.*\bcreated\b|finding\s+\S+$)", re.IGNORECASE)
#: The part separator of a composite text finding value: a label holding it is the whole value.
_COMPOSITE = "|"
#: Signals one page reads from the database (an apply reads at most this many from OpenAEV per call).
PAGE = 100
#: Pages a dry run counts at most (every finding signal of an organization up to 50,000).
DRY_RUN_PAGES = 500
#: How many relabels an answer lists.
SAMPLE = 20


def is_candidate(label: str | None, evidence: Any) -> bool:
    """Whether a stored OpenAEV finding signal needs the read again (pure).

    No ``finding_type`` (the finding was never read: the label is OpenAEV's line), a label
    that is still that line, or a ``text`` finding with no ``finding_name`` whose label is
    still the whole composite value (``host | A: ip``). A nameless text finding already
    relabelled (``TEXT <first host>``) is no candidate: a second pass finds nothing to do.
    """
    facts = evidence if isinstance(evidence, dict) else {}
    kind = str(facts.get("finding_type") or "").strip().lower()
    text = str(label or "").strip()
    if not kind or _GENERIC_LABEL.match(text):
        return True
    return kind == "text" and not str(facts.get("finding_name") or "").strip() and _COMPOSITE in text


def _integration_of(evidence: dict[str, Any]) -> str | None:
    from app.services.ctem.signals.signals import INTEGRATION_EVIDENCE, INTEGRATIONS_EVIDENCE

    first = evidence.get(INTEGRATION_EVIDENCE)
    if first:
        return str(first)
    seen = evidence.get(INTEGRATIONS_EVIDENCE)
    return str(seen[0]) if isinstance(seen, list) and seen else None


async def _read(integration_id: str, finding_id: str) -> Any:
    from urllib.parse import quote

    from app.services.ctem.cases.openaev_events import _read_object

    return await _read_object(integration_id, f"/api/findings/{quote(finding_id, safe='')}")


def relabelled(finding: Any, evidence: dict[str, Any], label: str | None) -> tuple[str, dict[str, Any]]:
    """The label and evidence a read finding gives a stored signal (pure): the live path's.

    The facts and asset keys of ``app.integrations.providers.openaev.deliveries.signal``; the label the
    signal carried is kept as ``openaev_message`` when it was OpenAEV's line.
    """
    from app.integrations.providers.openaev.deliveries import finding_evidence, finding_label, finding_meta
    from app.services.ctem.signals.signal_listeners import DISPLAY_LABEL

    facts = finding_meta(finding)
    merged = dict(evidence)
    for key in ("finding_type", "finding_value", "finding_name"):
        if facts.get(key):
            merged[key] = str(facts[key])[:300]
    merged.update(finding_evidence(facts))
    old = str(label or "").strip()
    if old and _GENERIC_LABEL.match(old) and not merged.get("openaev_message"):
        merged["openaev_message"] = old[:300]
    name = finding_label(finding.type, finding.value, finding.asset_labels, finding.name)[:300]
    merged["message"] = name
    merged[DISPLAY_LABEL] = True
    return name, merged


async def relabel_openaev_finding_signals(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    dry_run: bool = True,
    evaluator_id: uuid.UUID | None = None,
    cursor: str | None = None,
    limit: int | None = None,
    events: Any = None,
) -> dict[str, Any]:
    """One page of the OpenAEV finding signals read again, relabelled and decided again. The caller commits.

    Answers ``scanned`` (finding signals of the page), ``candidates`` (needing the read),
    on an apply ``relabelled``, ``re_decided`` (by state after), ``unread`` (OpenAEV did
    not answer, left as is), ``gone`` (OpenAEV no longer has it), ``no_integration``,
    ``undecided`` (#7021: its related signals were not all read in time, left as is),
    then ``next_cursor`` (``None`` at the end) and a sample.
    """
    after: uuid.UUID | None = None
    if cursor:
        try:
            after = uuid.UUID(str(cursor))
        except ValueError:
            raise ValueError("cursor must be the next_cursor a previous call answered") from None
    size = max(1, min(int(limit or PAGE), PAGE))
    if dry_run:
        return await _count(db, organization_id, after)
    rows, more = await _page(db, organization_id, after, size)
    counts = await _apply(db, rows, evaluator_id=evaluator_id, events=events)
    logger.info("CTEM OpenAEV finding labels (applied): %s", {k: v for k, v in counts.items() if k != "sample"})
    next_cursor = str(rows[-1].id) if rows and more else None
    return {"dry_run": False, **counts, "next_cursor": next_cursor}


async def _page(
    db: AsyncSession, organization_id: uuid.UUID, after: uuid.UUID | None, size: int
) -> tuple[list[CtemSignal], bool]:
    """The next *size* OpenAEV finding signals after *after*, oldest id first, and whether more follow."""
    statement = select(CtemSignal).where(
        CtemSignal.organization_id == organization_id,
        CtemSignal.source_provider == "openaev",
        CtemSignal.evidence["resource_type"].astext == "finding",
    )
    if after is not None:
        statement = statement.where(CtemSignal.id > after)
    rows = list((await db.execute(statement.order_by(CtemSignal.id).limit(size + 1))).scalars().all())
    return rows[:size], len(rows) > size


async def _count(db: AsyncSession, organization_id: uuid.UUID, after: uuid.UUID | None) -> dict[str, Any]:
    """The dry run: every finding signal counted, nothing read from OpenAEV, nothing written."""
    scanned = candidates = 0
    by_state: dict[str, int] = {}
    sample: list[dict[str, str]] = []
    more = True
    for _ in range(DRY_RUN_PAGES):
        rows, more = await _page(db, organization_id, after, PAGE)
        for row in rows:
            scanned += 1
            if not is_candidate(row.subject_label, row.evidence):
                continue
            candidates += 1
            by_state[row.state] = by_state.get(row.state, 0) + 1
            if len(sample) < SAMPLE:
                sample.append({"id": str(row.id), "label": row.subject_label or "", "state": row.state})
        if not rows or not more:
            break
        after = rows[-1].id
    logger.info("CTEM OpenAEV finding labels (dry run): %d of %d to read again", candidates, scanned)
    return {
        "dry_run": True,
        "scanned": scanned,
        "candidates": candidates,
        "candidates_by_state": by_state,
        "truncated": bool(more),
        "sample": sample,
    }


async def _apply(
    db: AsyncSession, rows: list[CtemSignal], *, evaluator_id: uuid.UUID | None, events: Any
) -> dict[str, Any]:
    """One page read again, relabelled and decided again."""
    from app.integrations.providers.openaev._common import parse_finding
    from app.services.ctem.scoping import scope_gate_store as scope_gate
    from app.services.ctem.scoping.openaev_injects import GONE

    reader = evaluator_id or await scope_gate.default_scenario_reader(db)
    counts: dict[str, Any] = {
        "scanned": len(rows),
        "candidates": 0,
        "relabelled": 0,
        "unread": 0,
        "gone": 0,
        "no_integration": 0,
        "undecided": 0,
        "re_decided": {},
    }
    sample: list[dict[str, str]] = []
    for row in rows:
        evidence = row.evidence if isinstance(row.evidence, dict) else {}
        if not is_candidate(row.subject_label, evidence):
            continue
        counts["candidates"] += 1
        integration_id = _integration_of(evidence)
        if not integration_id or not row.source_external_id:
            counts["no_integration"] += 1
            continue
        body = await _read(integration_id, row.source_external_id)
        if body is GONE:
            counts["gone"] += 1
            continue
        finding = parse_finding(body) if isinstance(body, dict) else None
        if finding is None:
            counts["unread"] += 1
            continue
        held = (row.subject_label, row.evidence)
        name, merged = relabelled(finding, evidence, row.subject_label)
        row.subject_label = name
        row.evidence = merged
        try:
            decision = await scope_gate.evaluate_one(db, row, evaluator_id=reader, events=events)
        except scope_gate.RelatedReadUnfinishedError:
            # #7021: relabelled but undecided, it would be no candidate any more: put back, a later run takes it.
            row.subject_label, row.evidence = held
            counts["undecided"] += 1
            continue
        counts["relabelled"] += 1
        if len(sample) < SAMPLE:
            sample.append({"id": str(row.id), "from": held[0] or "", "to": name})
        if decision is not None:
            counts["re_decided"][row.state] = counts["re_decided"].get(row.state, 0) + 1
    counts["sample"] = sample
    return counts
