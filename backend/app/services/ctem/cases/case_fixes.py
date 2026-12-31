# SPDX-License-Identifier: Apache-2.0

"""The fixes of a case and whether they changed."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import Any

from app.services.ctem.assets import fixed_version, signal_facts
from app.services.ctem.assets.fixed_version import fixes_of_product
from app.services.ctem.risks import case_events
from app.services.ctem.scoping import case_fix, fix_resolution


def merged_product_fixes(held: Any, offered: Any, runs: Iterable[str] = ()) -> dict[str, Any]:
    """The ``{product: version | [version, ...]}`` fixes of a CVE case with those a joining signal offers (#3954, pure).

    Per product, every release line either side names is kept, the higher fix of a line wins, so a
    case stored with one collapsed fix (the highest line) takes the other lines when a signal names
    them. ``{}`` when neither side holds a fix. What the case holds comes first when the products are bounded, after
    the releases of *runs*, the builds its devices run (#6721).
    """
    entries: list[dict[str, Any]] = []
    for side in (held, offered):
        for product, value in (side or {}).items() if isinstance(side, dict) else ():
            entries += [{"product": str(product), "fixed_version": v} for v in fixed_version.fixes_of_product(value)]
    fixes = signal_facts.signal_fixes_of({"fixes": entries}, runs)
    out: dict[str, list[str]] = {}
    for f in fixes:
        out.setdefault(f["product"], []).append(f["fixed_version"])
    return {p: v[0] if len(v) == 1 else v for p, v in out.items()}


def case_product_fixes(
    held: Any, signals: list[Any], opencti: Mapping[str, Any] | None = None, runs: Iterable[str] = ()
) -> dict[str, Any]:
    """The per-product fixes of a CVE patch case: what it holds, its signals' and OpenCTI's (#4331, pure).

    *held* is the case's ``fixed_versions``; each of *signals* offers the products its
    ``evidence.fixes`` names (#2883); *opencti* maps a CVE id to the ``{product, fixed_version}``
    entries of the Software OpenCTI says ``remediates`` it, and only the CVEs the signals name are
    read from it. Every product keeps one fix per release line (#3954), bounded by
    :data:`~app.services.ctem.assets.signal_facts.MAX_FIXED_PLATFORMS`; the products the case holds come first, so a bound never drops one, except for a
    Windows release of *runs*, the builds the devices run (#6721).
    """
    fixes = dict(held) if isinstance(held, dict) else {}
    cves: list[str] = []
    for signal in signals:
        evidence = getattr(signal, "evidence", None)
        if isinstance(evidence, dict) and signal_facts.signal_fixes_of(evidence):
            offered = fix_resolution.with_product_fixes(
                case_fix.CaseFix(key="", kind="patch", title=""), evidence, runs
            ).fixed_versions
            fixes = merged_product_fixes(fixes, offered, runs)
        if (cve := signal_facts.signal_cve(signal)) and cve not in cves:
            cves.append(cve)
    entries = [e for cve in cves for e in (opencti or {}).get(cve) or () if isinstance(e, dict)]
    if entries:
        offered = fix_resolution.with_product_fixes(
            case_fix.CaseFix(key="", kind="patch", title=""), {"fixes": entries}, runs
        ).fixed_versions
        fixes = merged_product_fixes(fixes, offered, runs)
    # #7491: a product fixed on one branch gets the fix of each other branch its CVE states a range of.
    for signal in signals if fixes else ():
        named = {"fixes": [{"product": p, "fixed_version": v} for p, vs in fixes.items() for v in fixes_of_product(vs)]}
        if (stated := fix_resolution.with_range_fixes(signal, named, add=False)) is not named:
            offered = fix_resolution.with_product_fixes(
                case_fix.CaseFix(key="", kind="patch", title=""), stated, runs
            ).fixed_versions
            fixes = merged_product_fixes(fixes, offered, runs)
    return fixes


def fix_count(fixes: Any) -> int:
    """How many fixes a ``{product: version | [version, ...]}`` map holds, one per product and release line (pure)."""
    return sum(len(fixed_version.fixes_of_product(v)) for v in fixes.values()) if isinstance(fixes, Mapping) else 0


def fixes_change(before: Any, after: Any, *, labels: tuple[str | None, str | None] | None = None) -> tuple[str, str]:
    """The ``(before, after)`` values of a history note on a change of a case's fixes (pure).

    Both maps as JSON when they fit the column; #6721: else how many fixes each holds and how many were added,
    never a cut JSON. *labels*: the case's product label before and after, said first.
    """
    heads = [f"{label or '-'}: " for label in labels] if labels else ["", ""]
    values = [head + json.dumps(held, sort_keys=True) for head, held in zip(heads, (before, after), strict=True)]
    if all(len(v) <= case_events.COLUMN_MAX for v in values):
        return values[0], values[1]

    def pairs(held: Any) -> set[tuple[str, str]]:
        return {(str(p), f) for p, v in held.items() for f in fixed_version.fixes_of_product(v)}

    def said(held: Any) -> str:
        return f"{fix_count(held)} fixes on {len(held)} products"

    added = len(pairs(after) - pairs(before))
    heads = [h if len(h) <= case_events.COLUMN_MAX - 80 else f"{h[: case_events.COLUMN_MAX - 83]}...: " for h in heads]
    return heads[0] + said(before), f"{heads[1]}{said(after)}, {added} added or raised"


def shares_one_fix(fixes: Mapping[str, Any]) -> bool:
    """#4331: whether every product of a fix map has one line and they share one version (pure)."""
    if any(isinstance(v, list) for v in fixes.values()):
        return False
    return len({str(v) for v in fixes.values()}) <= 1
