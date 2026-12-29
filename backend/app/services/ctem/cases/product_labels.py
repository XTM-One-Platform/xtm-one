# SPDX-License-Identifier: Apache-2.0

"""The product label of a case."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase
from app.models.ctem_signal import CtemSignal
from app.services.ctem.assets import signal_facts
from app.services.ctem.cases import case_cves
from app.services.ctem.core.folded_text import fold
from app.services.ctem.scoping import fix_resolution


def product_label(signal: CtemSignal) -> str | None:
    """The product a case opened from *signal* is about (the inventory version check reads it, #1252).

    A source reader's fix names it (``case_fix.product_label``); a signal recorded without one
    (a tool call, #2755) gives it by its evidence's ``software`` / ``products``, else by the
    software subject when that is a plain name, never a composite reference. A dependency
    alert (Dependabot, #3485) names none of them: its ``affected_package`` is the product,
    an npm scope (``@scope/name``) kept as is.
    """
    evidence = getattr(signal, "evidence", None)
    fix = evidence.get("case_fix") if isinstance(evidence, dict) else None
    label = str(fix.get("product_label") or "").strip() if isinstance(fix, dict) else ""
    label = label or case_cves.cve_evidence_product(signal)
    return (label or fix_resolution.signal_product(signal) or signal_facts.affected_package(evidence))[:200] or None


def replaces_label(case: CtemCase, weighted: str) -> bool:
    """Whether a joining signal's evidence product replaces *case*'s label (#3949, pure).

    Only when the case's fix map names the weighted product and not the current label: the
    label then disagrees with the fixed versions the case reads, so it came from an outlier.
    A label that lists the products of the map (#4331, :func:`products_label`) already agrees.
    """
    keys = {fold(k) for k in (case.fixed_versions or {})}
    keys |= {fold(shown) for shown in _label_names(case.fixed_versions or {}).values()}
    parts = {fold(p) for p in str(case.product_label or "").split(PRODUCTS_LABEL_SEPARATOR)} - {""}
    return (
        fold(weighted) != fold(case.product_label)
        and fold(weighted) in keys
        and fold(case.product_label) not in keys
        and not (len(parts) > 1 and parts <= keys)
    )


#: #4331: how a patch case's label lists the products it fixes.
PRODUCTS_LABEL_SEPARATOR = ", "


def _label_names(fixes: Mapping[str, Any]) -> dict[str, str]:
    """Per product of a fix map, the name a label says: a system once for several releases of it (#6721, pure)."""
    from app.services.ctem.assets.product_keys import os_family_of

    products = [str(p) for p in fixes if str(p).strip()]
    families = {p: family for p in products if (family := os_family_of(p))}
    said = list(families.values())
    return {p: families[p] if said.count(families.get(p, "")) > 1 else p for p in products}


def products_label(fixes: Mapping[str, Any], current: str | None) -> str | None:
    """The label of a patch case whose fix map names *fixes* (#4331, pure).

    One product keeps *current*; several are listed, *current* first when it is one of them and
    the others in the map's order, cut to the column (200), so the label, the title and the map
    agree. A *current* label the map does not name is kept: the #3949 rule replaces it. #6721: several
    releases of one operating system are said once (``Windows``), never listed.
    """
    names = _label_names(fixes)
    products = list(names)
    folded = {fold(p): shown for p, shown in names.items()}
    folded |= {fold(shown): shown for shown in names.values()}
    # A label that already lists products leads with its first one.
    lead = fold(str(current or "").split(PRODUCTS_LABEL_SEPARATOR)[0])
    if len(products) < 2 or lead not in folded:
        return current
    ordered = list(dict.fromkeys([folded[lead], *names.values()]))
    label = ""
    for product in ordered:
        candidate = f"{label}{PRODUCTS_LABEL_SEPARATOR}{product}" if label else product
        if len(candidate) > 200:
            break
        label = candidate
    return label or current


#: Most open upgrade cases one sweep labels from their signals (#3485).
LABEL_BACKFILL_BATCH = 200


async def backfill_product_labels(db: AsyncSession, *, batch: int = LABEL_BACKFILL_BATCH) -> int:
    """Name the product of the open upgrade cases opened without one, from their signals (#3485).

    A dependency case opened from a Dependabot alert before #3485 has ``product_label`` null, so
    its version match reads no inventory row. Only a case with a signal that names an
    ``affected_package`` is read (capped at *batch*); the label is that package, scope kept.
    Answers how many cases were labelled. The caller commits.
    """
    from app.services.ctem.assets.case_versions import product_label_of

    package = CtemSignal.evidence["affected_package"]
    # Only a JSON string with content names a package: a malformed value never holds a batch slot.
    names_package = (
        select(CtemSignal.id)
        .where(
            CtemSignal.case_id == CtemCase.id,
            func.json_typeof(package) == "string",
            func.btrim(package.astext) != "",
        )
        .exists()
    )
    cases = (
        (
            await db.execute(
                select(CtemCase)
                .where(
                    CtemCase.state.in_(OPEN_STATES),
                    CtemCase.remediation_kind == "upgrade",
                    CtemCase.product_label.is_(None),
                    names_package,
                )
                .order_by(CtemCase.created_at, CtemCase.id)
                .limit(batch)
            )
        )
        .scalars()
        .all()
    )
    if not cases:
        return 0
    evidences: dict[uuid.UUID, list[Mapping[str, Any]]] = {}
    rows = await db.execute(
        select(CtemSignal.case_id, CtemSignal.evidence).where(CtemSignal.case_id.in_([c.id for c in cases]))
    )
    for case_id, evidence in rows.all():
        if isinstance(evidence, Mapping):
            evidences.setdefault(case_id, []).append(evidence)
    labelled = 0
    for case in cases:
        if label := product_label_of(evidences.get(case.id, [])):
            case.product_label = label
            labelled += 1
    return labelled
