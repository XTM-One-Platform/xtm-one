# SPDX-License-Identifier: Apache-2.0

"""The CVEs a text names and the product a CVE is about."""

from __future__ import annotations

import re
from typing import Any

from app.services.ctem.assets.signal_facts import CVE_ID
from app.services.ctem.core.folded_text import fold
from app.services.ctem.scoping import fix_resolution


def text_cves(evidence: Any) -> list[str]:
    """The CVE ids written anywhere in the text of *evidence* (nested values included), in order (#5572, pure)."""

    def walk(value: Any, depth: int) -> list[str]:
        if isinstance(value, str):
            return [m.group(0).upper() for m in CVE_ID.finditer(value)]
        if depth > 3:
            return []
        items = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
        return [cve for item in items for cve in walk(item, depth + 1)]

    return list(dict.fromkeys(walk(evidence, 0)))


def cve_evidence_product(signal: Any) -> str:
    """The product a ``new_vulnerability`` signal's CVE evidence points at in inventory, ``""`` when none (#3949, pure).

    The scope gate records the typed software rows the CVE's references resolved to
    (``decision.reconcile.products``) and the software OpenCTI says has the CVE
    (``reconcile.cve_software``). The triggering relation's source (``evidence.software``) is
    one reference among them: it names the case only when it is itself one of the resolved
    products. Otherwise the resolved product most of the CVE's references name wins (ties
    keep the gate's order), so one low-confidence ``has`` relation never labels the case.
    """
    if getattr(signal, "trigger_path", None) != "new_vulnerability":
        return ""
    decision = getattr(signal, "decision", None)
    reconcile = decision.get("reconcile") if isinstance(decision, dict) else None
    if not isinstance(reconcile, dict):
        return ""
    raw_products = reconcile.get("products")
    products = (
        [" ".join(p.split()) for p in raw_products if isinstance(p, str) and p.strip()]
        if isinstance(raw_products, list)
        else []
    )
    from app.services.ctem.assets.primary_assets import is_family_word

    products = [p for p in dict.fromkeys(products) if not is_family_word(p)]
    if not products:
        return ""
    reported = fold(fix_resolution.signal_product(signal))
    for product in products:
        if fold(product) == reported:
            return product
    raw_refs = reconcile.get("cve_software")
    refs = [r for r in raw_refs if isinstance(r, str) and r.strip()] if isinstance(raw_refs, list) else []
    if not refs:
        return products[0]
    from app.services.ctem.scoping.scope_gate import _product_matches

    weights = [sum(1 for ref in refs if _product_matches(product, ref)) for product in products]
    best = max(range(len(products)), key=lambda i: (weights[i], -i))
    return products[best]


#: A whole CVE id (#5355), apart from the case-insensitive search ``_CVE_ID`` of #2558.
CVE_ID_WHOLE = re.compile(r"^CVE-\d{4}-\d{4,}$")
