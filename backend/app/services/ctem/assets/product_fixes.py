# SPDX-License-Identifier: Apache-2.0

"""The fixes stated for a product."""

from __future__ import annotations

from typing import Any

from app.services.ctem.assets import fixed_version as ctem_fixed_version
from app.services.inventory import systems


def product_fixes(raw: Any) -> dict[str, list[str]]:
    """A case's stored ``fixed_versions`` as ``{product: fixes}``, every name of one system on one product (pure, #6694).

    A map stored with both ``mac_os`` and ``macOS`` holds the release lines of one product: it reads as the first of
    those names with every line, so no stored case needs an edit. Any other product is returned as stored.
    """
    from app.services.ctem.assets.version_verdict import highest_per_system_line

    out: dict[str, list[str]] = {}
    first: dict[str, str] = {}
    for name, value in raw.items() if isinstance(raw, dict) else ():
        product, fixes = str(name or "").strip(), ctem_fixed_version.fixes_of_product(value)
        if not product:
            continue
        if family := systems.bare(product):
            held = first.setdefault(family, product)
            if held in out:
                product, fixes = held, highest_per_system_line([*out[held], *fixes])
        out[product] = fixes
    return out
