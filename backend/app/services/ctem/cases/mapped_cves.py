# SPDX-License-Identifier: Apache-2.0

"""Recording the CVEs mapped to a case and their fixes."""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.assets import fixed_version, product_fixes, version_verdict
from app.services.ctem.cases import case_cves
from app.services.ctem.cases import case_fixes as ctem_case_fixes
from app.services.ctem.core.folded_text import fold
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.risks import case_events
from app.services.ctem.scoping import case_relevance


def one_product(left: str | None, right: str | None) -> bool:
    """Whether two labels are one product: the same name, or two names of one operating system (pure, #6694)."""
    from app.services.inventory import systems

    family = systems.bare(left)
    return bool(left and right) and (fold(left) == fold(right) or bool(family and family == systems.bare(right)))


def with_fixes(
    case: Any, mappings: list[dict[str, str]], runs: Iterable[str] = ()
) -> tuple[dict[str, Any], str | None]:
    """The ``fixed_versions`` and the one ``fixed_version`` of a patch *case* once *mappings* are folded in (pure)."""
    offered = [(m["product"], m["fixed_version"]) for m in mappings if m.get("product") and m.get("fixed_version")]
    held = dict(case.fixed_versions or {})
    runs = [*runs, *(fixed for _product, fixed in offered)]  # what a person or an agent records is kept first
    fixes = ctem_case_fixes.merged_product_fixes(held, {}, runs)
    # The case's one fix when it is of a product the map does not hold: it is never replaced by another product's.
    apart = case.fixed_version if case.fixed_version not in held.values() else None
    if not held and apart and any(one_product(p, case.product_label) for p, _fix in offered):
        # The fix the case keeps beside its label is a line of the same product: it stays (#6694).
        fixes, apart = {case.product_label: apart}, None
    for product, fixed in offered:
        # One fold per entry (#6694): two fixes of one product in one call are two release lines, never the last one.
        fixes = ctem_case_fixes.merged_product_fixes(fixes, {product: fixed}, runs)
    return fixes, (apart or next(iter(fixes.values()))) if ctem_case_fixes.shares_one_fix(fixes) else None


def record_mapped_fixes(
    db: AsyncSession,
    case: Any,
    mappings: list[dict[str, str]],
    *,
    actor: str | None,
    now: datetime,
    runs: Iterable[str] = (),
) -> bool:
    """Fold the fixes a patch *case*'s advisory mappings name into its ``fixed_versions`` (#6263, point 6).

    So the inventory read of the Affected assets card runs once the loop learned the fix after opening.
    Merged per product and release line (:func:`merged_product_fixes`, never lowered), one ``note``
    event with the before and after map; ``False`` when nothing changed or the case is not a patch case.
    :func:`refused_fixes` then says which fix was not stored, and why. *runs*: see :func:`~app.services.ctem.assets.signal_facts.signal_fixes_of`.
    """
    if getattr(case, "remediation_kind", None) != "patch":
        return False
    if not any(m.get("product") and m.get("fixed_version") for m in mappings):
        return False
    held = dict(case.fixed_versions or {})
    fixes, single = with_fixes(case, mappings, runs)
    if fixes == held:
        return False
    case.fixed_versions, case.fixed_version = fixes, single
    before, after = ctem_case_fixes.fixes_change(held, fixes)
    db.add(
        case_events.case_event(
            case.id,
            actor or SYSTEM_ACTOR,
            "note",
            now,
            from_value=before,
            to_value=after,
            reason="fixed version of the case's advisory, learned after opening",
        )
    )
    return True


def refused_fixes(case: Any, mappings: list[dict[str, str]]) -> list[dict[str, str]]:
    """The fixes of *mappings* a *case* does not hold after :func:`record_mapped_fixes`, each with why (pure, #6721).

    ``[{product, fixed_version, reason}]``: never a fix dropped without a word. A fix the case holds is not listed.
    """
    held = product_fixes.product_fixes(getattr(case, "fixed_versions", None))
    out: list[dict[str, str]] = []
    for mapping in mappings:
        product, fixed = mapping.get("product"), mapping.get("fixed_version")
        if not product or not fixed:
            continue
        named = " ".join(product.split())[:80]
        own = [f for p, fixes in held.items() if one_product(p, named) for f in fixes]
        if any(f == fixed or fixed_version.same_version(f, fixed) for f in own):
            continue
        if getattr(case, "remediation_kind", None) != "patch":
            reason = f"a {getattr(case, 'remediation_kind', None) or 'manual'} case holds no fix per product"
        elif not own:
            reason = f"the case already holds the fixes of {len(held)} products, its limit"
        elif higher := version_verdict.fix_for_line(fixed, own):
            reason = f"a higher fix of this release line is recorded: {higher}"
        else:
            reason = f"the case already holds {len(own)} release lines of this product, its limit"
        entry = {"product": product, "fixed_version": fixed, "reason": reason}
        if entry not in out:
            out.append(entry)
    return out


def mapped_cves(evidence: str | None) -> list[str]:
    """The CVE ids a ``cve_record`` event maps an advisory to (#6263), ``[]`` for a re-key record (pure)."""
    try:
        record = json.loads(evidence or "")
    except (TypeError, ValueError):
        return []
    mapped = record.get("mapped") if isinstance(record, dict) else None
    if not isinstance(mapped, list):
        return []
    return list(
        dict.fromkeys(
            str(m["cve"]).upper()
            for m in mapped
            if isinstance(m, dict) and isinstance(m.get("cve"), str) and case_cves.CVE_ID_WHOLE.match(m["cve"].upper())
        )
    )


def record_mapped_cves(
    db: AsyncSession,
    case: Any,
    mappings: list[dict[str, str]],
    *,
    actor: str | None,
    history: list[Any],
    now: datetime,
    reason: str = "CVEs the case's advisory id maps to",
) -> list[str]:
    """Record on *case* the CVEs its advisory maps to as one ``cve_record`` event (#6263); the CVEs written.

    A CVE the case already records is not written again, so a retry or a repair records once. The
    case read adds them to ``cve_ids`` and its signal members are enriched from OpenCTI with them.
    #6694: a CVE given with several fixes is one entry of the event, its fixes listed under ``fixes``.
    """
    held = set(case_relevance.recorded_cves(history)["cve_ids"])
    by_cve: dict[str, dict[str, Any]] = {}
    for m in mappings:
        if m["cve"] in held:
            continue
        entry = by_cve.setdefault(m["cve"], dict(m))
        fix = {k: m[k] for k in ("product", "fixed_version") if k in m}
        if fix and "product" not in entry:
            entry.update(fix)
        elif fix and not fix.items() <= entry.items():
            first = {k: entry[k] for k in ("product", "fixed_version")}
            fixes = entry.setdefault("fixes", [first])
            if fix not in fixes:
                fixes.append(fix)
    if not by_cve:
        return []
    ids, new = list(by_cve), list(by_cve.values())
    db.add(
        case_events.case_event(
            case.id,
            actor or SYSTEM_ACTOR,
            case_relevance.CVE_RECORD_KIND,
            now,
            to_value=",".join(ids)[:300],
            reason=reason[:1000],
            evidence=json.dumps({"cve_ids": ids, "kev_cve_ids": [], "mapped": new}),
        )
    )
    return ids
