# SPDX-License-Identifier: Apache-2.0

"""The keys a signal joins a case by."""

from __future__ import annotations

from typing import Any

from app.services.ctem.assets import signal_facts
from app.services.ctem.assets.signal_facts import PRODUCT_KEYS
from app.services.ctem.core.folded_text import fold
from app.services.ctem.risks import case_keys
from app.services.ctem.scoping import pending_events

#: The evidence keys that name a signal's assets and products (the scope gate reads the same, #2171).
ASSET_KEYS: tuple[str, ...] = ("assets", "asset", "hostnames", "urls", "ips")


def signal_exposure(signal: Any) -> tuple[str, list[str], list[str]]:
    """``(cve, products, assets)`` a signal reports, folded; empty parts when it names none (#2700, pure)."""
    evidence = getattr(signal, "evidence", None)
    evidence = evidence if isinstance(evidence, dict) else {}
    products = signal_facts.evidence_values(evidence, PRODUCT_KEYS)
    if getattr(signal, "subject_kind", None) == "software" and fold(getattr(signal, "subject_ref", None)):
        products.insert(0, fold(signal.subject_ref))
    return (
        signal_facts.signal_cve(signal),
        list(dict.fromkeys(products)),
        signal_facts.evidence_values(evidence, ASSET_KEYS),
    )


def manual_exposure_key(signal: Any) -> str:
    """``manual:vulnerability/<cve>:<products>:<assets>`` of a CVE signal, ``""`` when it names no CVE (#2700)."""
    cve, products, assets = signal_exposure(signal)
    if not cve:
        return ""
    return pending_events.bounded_key(
        f"manual:vulnerability/{cve.lower()}:{','.join(sorted(products))}:{','.join(sorted(assets))}"
    )


def join_keys(case: Any) -> list[str]:
    """The keys a signal may join *case* through (#5572 addendum point 3, pure).

    A case that holds a CVE or fix key besides the ``patch:asset/<device>`` keys it took in a fold
    is joined through those keys only: a later device signal about another product on a folded
    device opens its own case instead of landing on this one. A case keyed on devices alone keeps them.
    """
    keys = [k for k in getattr(case, "keys", None) or [] if isinstance(k, str)]
    kept = [k for k in keys if not k.startswith(case_keys.DEVICE_KEY_PREFIX)]
    return kept or keys
