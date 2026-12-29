# SPDX-License-Identifier: Apache-2.0

"""Whether two signals ask for the same upgrade."""

from __future__ import annotations

from typing import Any

#: An agent closing a case as out of scope at scoping (#2675): no validation is owed then.
NOT_RELEVANT = "not_relevant"


def upgrade_key_parts(key: str) -> tuple[str, str, str] | None:
    """``(vendor, product, version)`` of an upgrade key, lower-cased as keys are; ``None`` for another key."""
    if not key.startswith("upgrade:") or "@" not in key or "/" not in key:
        return None
    head, version = key[len("upgrade:") :].rsplit("@", 1)
    vendor, product = head.split("/", 1)
    return vendor.strip().casefold(), product.strip().casefold(), version.strip().casefold()


def same_product_key(left: str, right: str) -> bool:
    """Whether two upgrade keys name one fix of one product under two spellings (#2037).

    Same version, and the product named the same once the vendor is set apart:
    ``-/minio`` and ``minio/minio``, ``-/windows``, ``-/microsoft windows`` and
    ``microsoft/windows``. Two known vendors that differ never match; two
    vendor-less names match only when equal (nothing tells their vendor).
    """
    if left == right:
        return True
    a, b = upgrade_key_parts(left), upgrade_key_parts(right)
    if a is None or b is None or a[2] != b[2]:
        return False
    (va, pa, _), (vb, pb, _) = a, b
    if va != "-" and vb != "-" and va != vb:
        return False

    def bare(vendor: str, product: str) -> str:
        if vendor != "-" and product.startswith(vendor + " "):
            return product[len(vendor) + 1 :].strip()
        return product

    def full(vendor: str, product: str) -> str:
        if vendor == "-" or product == vendor or product.startswith(vendor + " "):
            return product
        return f"{vendor} {product}"

    if va == "-" and vb == "-":
        return pa == pb
    return bare(va, pa) == bare(vb, pb) or full(va, pa) == full(vb, pb)


def decision_of_signal(signal: Any) -> dict[str, Any]:
    decision = getattr(signal, "decision", None)
    return decision if isinstance(decision, dict) else {}


def other_fix(signal: Any, case: Any) -> str | None:
    """The key of *signal*'s own fix when the scoped join put it on *case*, which does not hold that fix (pure)."""
    from app.services.ctem.risks.case_keys import canonical_key
    from app.services.ctem.scoping.fix_resolution import fix_of
    from app.services.ctem.scoping.scoped_join import JOINED_SCOPED_CASE_CODE, scoped_path

    joined = decision_of_signal(signal).get("joined_case")
    if not isinstance(joined, dict) or joined.get("reason_code") != JOINED_SCOPED_CASE_CODE:
        return None
    params = joined.get("reason_params")
    if not isinstance(params, dict) or params.get("case_id") != str(case.id) or scoped_path(signal):
        return None
    fix = fix_of(signal)
    held = {canonical_key(str(k)) for k in case.keys or []}
    return None if held & {canonical_key(k) for k in (fix.key, *fix.aliases)} else fix.key
