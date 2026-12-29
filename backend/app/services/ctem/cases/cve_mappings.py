# SPDX-License-Identifier: Apache-2.0

"""The CVEs a finding maps to, as evidence states them."""

from __future__ import annotations

from typing import Any

from app.services.ctem.cases import case_cves
from app.services.ctem.cases import cases as rules

#: The CVEs one write may map an advisory to (#6263).
MAPPED_CVES_MAX = 20


_MAPPING_BASIS_MAX = 300


_MAPPING_SOURCE_MAX = 100


def cve_mappings(value: Any, field: str = "cves") -> list[dict[str, str]]:
    """The CVEs a vendor advisory id maps to (#6263), checked: ``[{cve, basis, source}]``, CVE ids only.

    ``basis`` says why the advisory is that CVE (an alias read in OpenCTI, the advisory's own page),
    ``source`` where it was read. An advisory id (``GHSA-...``, ``AIKIDO-...``) is refused: the case
    records the CVE it maps to, never the advisory. Raises :class:`ctem_cases.CaseRuleError`.
    """
    if not isinstance(value, list) or not value:
        raise rules.CaseRuleError(f"{field} must be a list of {{cve, basis, source}}")
    if len(value) > MAPPED_CVES_MAX:
        raise rules.CaseRuleError(f"{field} holds at most {MAPPED_CVES_MAX} CVEs per write")
    out: list[dict[str, str]] = []
    for entry in value:
        cve = entry.get("cve") if isinstance(entry, dict) else None
        if not isinstance(cve, str) or not case_cves.CVE_ID_WHOLE.match(cve.strip().upper()):
            raise rules.CaseRuleError(
                f"{field} entries name a CVE id (CVE-YYYY-NNNN); {cve!r} is not one: record the CVE the "
                "advisory maps to, never the advisory id"
            )
        basis = entry.get("basis")
        if not isinstance(basis, str) or not basis.strip():
            raise rules.CaseRuleError(f"{field} {cve.strip().upper()} needs a basis (why the advisory is this CVE)")
        source = entry.get("source")
        if source is not None and not isinstance(source, str):
            raise rules.CaseRuleError(f"{field} {cve.strip().upper()} source must be a string")
        mapping = {
            "cve": cve.strip().upper(),
            "basis": " ".join(basis.split())[:_MAPPING_BASIS_MAX],
            "source": " ".join((source or "").split())[:_MAPPING_SOURCE_MAX],
        }
        # #6263 point 6: the fix the advisory names (product and fixed version), learned after opening.
        product, fixed = entry.get("product"), entry.get("fixed_version")
        if fixed is not None or product is not None:
            if not (isinstance(product, str) and product.strip() and isinstance(fixed, str) and fixed.strip()):
                raise rules.CaseRuleError(f"{field} {mapping['cve']}: product and fixed_version go together")
            mapping["product"] = " ".join(product.split())[:200]
            mapping["fixed_version"] = fixed.strip()[:_MAPPING_SOURCE_MAX]
        out.append(mapping)
    # #6694: one entry per CVE and fix, so an advisory fixed on two release lines keeps both; the first basis wins.
    kept: list[dict[str, str]] = []
    for mapping in out:
        same = [m for m in kept if m["cve"] == mapping["cve"]]
        fix = {k: mapping[k] for k in ("product", "fixed_version") if k in mapping}
        if not same:
            kept.append(mapping)
        elif fix and "product" not in same[0]:
            same[0].update(fix)
        elif fix and not any(fix.items() <= m.items() for m in same):
            kept.append(mapping)
    return kept
