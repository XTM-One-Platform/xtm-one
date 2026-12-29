# SPDX-License-Identifier: Apache-2.0

"""The products of a case, and the findings of a device that are about one of them."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from app.services.ctem.core import folded_text
from app.services.inventory import systems

#: The fix of a product as the table holds it: one version, or one per release line (#6694), never a joined text.
Fix = str | tuple[str, ...]


#: A GUID, or a long hex machine id: an identifier, never a host name a person reads (#5614).
RAW_ID = re.compile(r"^(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{16,})$", re.I)


def as_fix(fixes: Iterable[str]) -> Fix | None:
    known = tuple(fixes)
    return (known[0] if len(known) == 1 else known) or None


def is_system(reading: str) -> bool:
    from app.services.ctem.assets.case_versions import system_reading

    return system_reading(reading)[0]


def names_package(finding: Mapping[str, Any]) -> bool:
    """Whether *finding* is about a package of a registry, whose name is compared as written (pure, #6720)."""
    return any(str(finding.get(k) or "").strip() for k in ("software_purl", "software_ecosystem"))


def finding_product(finding: Mapping[str, Any]) -> str | None:
    """The product a finding names, readable (``software``, else vendor and product), else ``None`` (pure)."""
    shown = str(finding.get("software") or "").strip()
    if shown:
        return shown
    parts = [str(finding.get(k) or "").strip() for k in ("software_vendor", "software_product")]
    return " ".join(p for p in parts if p) or None


def is_raw_id(name: Any) -> bool:
    """Is *name* a raw device id (a GUID or a long hex id) rather than a host name a person reads?"""
    return bool(RAW_ID.match(str(name or "").strip()))


def _names_the_map(label: str, stored: Iterable[str]) -> bool:
    """Whether *label* lists products of the fix map, several releases of a system said once (``Windows``) (pure, #6721)."""
    products = list(stored)
    families = [family for p in products if (family := systems.family_of(p))]
    keys = {folded_text.fold(p) for p in products} | {folded_text.fold(f) for f in families if families.count(f) > 1}
    return len(products) > 1 and all(folded_text.fold(part) in keys for part in label.split(","))


def case_products(case: Any) -> list[tuple[str, Fix | None]]:
    """``(product, fix)`` pairs the case is about, its map of fixes first, else its label and fix (pure, #6338).

    #6694: a product fixed on several release lines keeps them as a tuple, and every name of a system is one product
    (``product_fixes.product_fixes``), in the label too (``mac_os, macOS``). #6721: a label that only names
    the products of the map, ``Windows`` standing for its releases (``product_labels.products_label``), adds none.
    """
    from app.services.ctem.assets import product_fixes

    stored = product_fixes.product_fixes(getattr(case, "fixed_versions", None))
    out: list[tuple[str, Fix | None]] = [(product, as_fix(fixes)) for product, fixes in stored.items()]
    label = str(getattr(case, "product_label", None) or "").strip()
    same = any(folded_text.fold(p) == folded_text.fold(label) for p in stored) or (
        bool(held := {f for p in stored if (f := systems.bare(p))})
        and all(systems.bare(part) in held for part in label.split(","))
    )
    if label and not same and not _names_the_map(label, stored):
        out.append((label, str(getattr(case, "fixed_version", None) or "").strip() or None))
    return out


def names_system(finding: Mapping[str, Any]) -> str | None:
    """The name a finding gives an operating system (``windows_11``), ``None`` for any other product (pure, #6721)."""
    vendor, product = (str(finding.get(k) or "").strip() for k in ("software_vendor", "software_product"))
    names = (product, f"{vendor} {product}".strip(), str(finding.get("software") or "").strip())
    return next((n for n in names if n and is_system(n)), None)


def named_products(finding: Mapping[str, Any], labels: Iterable[str], *, package: bool) -> list[str]:
    """The *labels* a finding that names a software is about (pure): the one it names, else those it is a word of."""
    from app.services.ctem.assets import version_verdict as verdicts
    from app.services.ctem.assets.inventory_rows import matches_case

    vendor, product = finding.get("software_vendor"), finding.get("software_product")
    package = package or names_package(finding)
    system = names_system(finding)
    named: list[str] = []
    loosely: list[str] = []
    for label in labels:
        if system and systems.same(label, system):
            # #6694: a label naming a release (``macOS 26``) takes the devices on it, never every one. A finding whose
            # version says no release stays the case's: nothing says it is on another one.
            release = said.release if (said := systems.named(label)) else ""
            if not verdicts.on_another_release(finding.get("installed_version"), release):
                named.append(label)
            continue
        if matches_case(label, vendor, product, package=package) or matches_case(
            label, None, finding.get("software"), package=package
        ):
            named.append(label)
        # A product named without its publisher (``chrome`` for Google Chrome, #5293) is still the case's. #6720: a
        # word of the label as written, so ``node`` is never a word of ``node-fetch``.
        elif folded_text.fold(product) and folded_text.fold(product) in folded_text.fold(label).split():
            loosely.append(label)
    return named or loosely


def is_case_product(finding: Mapping[str, Any], case_products: Iterable[str], *, package: bool = False) -> bool:
    """Whether *finding* is about one of the case's products (pure, #6338).

    A finding that names no software is read as the case's (nothing says otherwise); a case that names no
    product takes every finding as its own. #6721: a finding on an operating system is the case's when the case is
    about that system or that release of it (``systems.same``), whatever name each gives it. #6720: an
    installed program is the case's under any spelling of its name (``nodejs``), a *package* under its own only.
    """
    labels = [str(p) for p in case_products if str(p or "").strip()]
    if not labels or not any(str(finding.get(k) or "").strip() for k in ("software_vendor", "software_product")):
        return True
    return bool(named_products(finding, labels, package=package))
