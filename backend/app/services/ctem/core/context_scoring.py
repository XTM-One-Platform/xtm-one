# SPDX-License-Identifier: Apache-2.0

"""The qualitative CTEM scores: the posture read against the organization context.

The quantitative score of a stage (``ctem_scoring.score_stage``) reads the
connected modules' metrics alone. The qualitative score says how far that
score holds for THIS organization, from the organization context
(``services/organization/profile.py``: the profile of Settings, the inventory
and the intelligence policy of CTEM; the only source of company context).
Pure: no I/O, so the endpoint applies it to a cached payload too.

Formula (documented in the PR and pinned by ``tests/test_ctem_context_scoring.py``):

1. Each stage reads a set of context fields (``STAGE_CONTEXT_FIELDS``): the
   ones an analyst needs to judge that stage for the organization. The stage's
   context coverage ``C`` is the share of them that is filled (0 to 1). An
   optional setting is never one of them (#6843): no escalation threshold
   means "decided by policy" (``ctem_remediation_decision.decide``).
2. The stage's evidence score ``E`` is its quantitative score ``Q``, except
   for Prioritization when the software narrowed the known-exploited count
   (``kev_tailored_count``): ``E = (Q + T) / 2`` with
   ``T = max(0, 100 - 20 * kev_tailored_count)`` (each known-exploited CVE in
   software the organization runs costs 20 points).
3. ``qualitative = round(E * (0.4 + 0.6 * C))``: a stage judged with none of
   its context keeps 40% of its evidence, one judged with all of it keeps all.
   ``C == 0`` or an unreadable context: no qualitative score (never a number
   nobody grounded).
4. The composite qualitative posture is the weighted average of the stages
   that have one, with the same per-vertical weights as the quantitative one.

``context.state`` is ``missing`` (every field the stages read is empty),
``partial`` (some are, named in ``missing_fields``), ``complete``, or
``unknown`` (the context could not be read: nothing is claimed missing).

``context.gaps`` are the missing fields worth asking an administrator for
(#6843): a stage that reads the field has a measured score, so filling it
changes something, and its source is there (``FIELD_PRODUCT``: the PIRs come
from OpenCTI). Each stage carries its own in ``context_gaps``.
"""

from __future__ import annotations

from typing import Any

from app.services.ctem.core.scoring import band

#: The context fields each stage is judged against, by contract path
#: (``organization_context.CONTRACT_FIELDS``).
STAGE_CONTEXT_FIELDS: dict[str, tuple[str, ...]] = {
    "scoping": ("primary_assets", "software", "sector", "regions"),
    "discovery": ("pir_ids", "sector", "regions"),
    "prioritization": ("software", "primary_assets", "pir_ids"),
    "validation": ("primary_assets", "software"),
    "remediation": ("primary_assets",),
}

#: The product a field is chosen from: not connected, nobody can fill the field, so it is never asked for.
FIELD_PRODUCT: dict[str, str] = {"pir_ids": "opencti"}

#: Every field a stage reads, in stage order.
CONTEXT_FIELDS: tuple[str, ...] = tuple(
    dict.fromkeys(field for fields in STAGE_CONTEXT_FIELDS.values() for field in fields)
)

#: Points one known-exploited CVE in the organization's own stack costs.
TAILORED_KEV_PENALTY = 20
#: Share of its evidence a stage judged with no context keeps.
CONTEXT_FLOOR = 0.4


def stage_coverage(stage: str, missing: set[str]) -> float:
    """Share (0 to 1) of the context fields *stage* reads that are filled."""
    fields = STAGE_CONTEXT_FIELDS.get(stage, ())
    if not fields:
        return 0.0
    return sum(1 for field in fields if field not in missing) / len(fields)


def tailored_kev_score(kev_tailored_count: Any) -> float | None:
    """``T``: 100 with no known-exploited CVE in the stack, minus 20 per CVE."""
    if not isinstance(kev_tailored_count, (int, float)) or isinstance(kev_tailored_count, bool):
        return None
    return max(0.0, 100.0 - TAILORED_KEV_PENALTY * float(kev_tailored_count))


def qualitative_stage_score(
    stage: str, quantitative: int | None, missing: set[str], kev_tailored_count: Any = None
) -> int | None:
    """The qualitative score of one stage, ``None`` without a quantitative score or any context."""
    if quantitative is None:
        return None
    coverage = stage_coverage(stage, missing)
    if coverage == 0:
        return None
    evidence = float(quantitative)
    if stage == "prioritization":
        tailored = tailored_kev_score(kev_tailored_count)
        if tailored is not None:
            evidence = (evidence + tailored) / 2
    return round(evidence * (CONTEXT_FLOOR + (1 - CONTEXT_FLOOR) * coverage))


def context_state(missing: set[str] | None) -> dict[str, Any]:
    """``{state, missing_fields}``: missing, partial (fields named), complete, or unknown (*missing* unread)."""
    if missing is None:
        return {"state": "unknown", "missing_fields": []}
    empty = [field for field in CONTEXT_FIELDS if field in missing]
    if len(empty) == len(CONTEXT_FIELDS):
        return {"state": "missing", "missing_fields": empty}
    return {"state": "partial" if empty else "complete", "missing_fields": empty}


def _askable(field: str, products: dict[str, Any]) -> bool:
    """Whether somebody can fill *field*: the product it is chosen from, if any, is connected."""
    product = FIELD_PRODUCT.get(field)
    return product is None or bool((products.get(product) or {}).get("present"))


def with_context_scores(
    payload: dict[str, Any], *, missing_fields: list[str] | None, inventory_fed: bool = False
) -> dict[str, Any]:
    """A copy of a posture payload with the qualitative scores and the context state.

    Adds ``qualitative_score``, ``qualitative_band`` and ``context`` to the
    payload and ``qualitative_score``, ``qualitative_band``,
    ``context_missing`` (the empty fields that stage reads) and
    ``context_gaps`` (those worth asking for) to each stage. The quantitative
    fields are never changed. *missing_fields* ``None``: the context could not
    be read. *inventory_fed*: a source fills the inventory, so the page of an
    empty software list is the list itself, not the sources.
    """
    missing = set(missing_fields or ())
    products = payload.get("products") or {}
    headline = payload.get("headline") or {}
    weights = payload.get("weights") or {}
    stages: list[dict[str, Any]] = []
    asked: set[str] = set()
    weighted = 0.0
    total = 0.0
    for stage in payload.get("stages") or []:
        key = stage.get("key", "")
        score = (
            qualitative_stage_score(key, stage.get("score"), missing, headline.get("kev_tailored_count"))
            if missing_fields is not None
            else None
        )
        empty = [f for f in STAGE_CONTEXT_FIELDS.get(key, ()) if f in missing]
        gaps = [f for f in empty if _askable(f, products)] if stage.get("score") is not None else []
        asked.update(gaps)
        stages.append(
            {
                **stage,
                "qualitative_score": score,
                "qualitative_band": band(score),
                "context_missing": empty,
                "context_gaps": gaps,
            }
        )
        weight = weights.get(key)
        if score is not None and isinstance(weight, (int, float)):
            weighted += score * weight
            total += weight
    composite = round(weighted / total) if total else None
    return {
        **payload,
        "stages": stages,
        "qualitative_score": composite,
        "qualitative_band": band(composite),
        "context": {
            **context_state(None if missing_fields is None else missing),
            "gaps": [field for field in CONTEXT_FIELDS if field in asked],
            "inventory_fed": inventory_fed,
        },
    }
