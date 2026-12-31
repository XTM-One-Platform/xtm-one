# SPDX-License-Identifier: Apache-2.0

"""CTEM reconcile: product identity before a bare-name match (#2036).

The CVE matcher links what the organization runs (a stack entry of
``organization_software_store.matcher_entries``) to the OpenCTI Software a
vulnerability is related to. A product name alone says little: ``minio`` is the
MinIO server and the Python SDK, ``Installer`` is an Apple macOS tool and an
Autodesk Windows product. This module compares the identity of both sides field
by field, and only a field KNOWN ON BOTH SIDES can reject a match:

1. vendor: both known and different (``vendor``, else the vendor the CPE names);
2. ecosystem: the entry is a package of a language ecosystem (its purl is
   ``pkg:pypi``, ``pkg:npm``, ``pkg:maven``, ...) and the OpenCTI Software is
   identified as something else: another purl, an operating system or hardware
   CPE, or an application CPE whose ``target_sw`` does not name that ecosystem
   (the vendor agreeing is not enough: the MinIO server CPE is
   ``minio:minio`` too). Package CVEs reach a repository through the purl match
   of ``ctem_dependency_matches``; distribution packages (``pkg:deb``,
   ``pkg:rpm``, ...) are not a language ecosystem and keep the CPE match;
3. CPE: both known and their ``vendor:product`` differ;
4. platform: the OpenCTI Software names one operating system (an ``o`` CPE,
   or its CPE ``target_sw`` / ``target_hw``) and every asset running the entry
   reports another OS family.

A field unknown on either side never rejects: with no purl, no CPE, no vendor
and no OS, the bare product name still matches (Sam, 25 Nov 2026). One
exception (#2375): an entry that is a language package never matches a
Software OpenCTI knows by its name alone (no purl and no CPE), since the
package carries an identity the name cannot confirm; an entry with no
identity of its own keeps the bare-name match. Pure functions over plain
data; the version, priority and SLA logic are elsewhere.

A version verdict (#7466) asks a narrower question of a match already made: is the
installed row another product that shares the name? ``conflict(..., verdict=True)``
reads the same fields and only what both sides say: an unknown field, a Software
known by its name alone included, never removes a verdict.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from functools import lru_cache
from typing import Any, NamedTuple

from app.services.ctem.assets import fixed_version as fixed_versions
from app.services.ctem.assets import version_verdict
from app.services.ctem.core.package_urls import purl_parts

#: Language package ecosystems (purl type) and the CPE ``target_sw`` words that name them.
ECOSYSTEM_TARGETS: dict[str, frozenset[str]] = {
    "pypi": frozenset({"python", "pypi"}),
    "npm": frozenset({"node.js", "nodejs", "node", "npm"}),
    "maven": frozenset({"java", "maven"}),
    "gradle": frozenset({"java", "gradle"}),
    "gem": frozenset({"ruby", "rubygems", "gem"}),
    "cargo": frozenset({"rust", "cargo"}),
    "golang": frozenset({"go", "golang"}),
    "nuget": frozenset({".net", "asp.net", "nuget", ".net_core", ".net_framework"}),
    "composer": frozenset({"php", "composer"}),
    "hex": frozenset({"elixir", "erlang", "hex"}),
    "pub": frozenset({"dart", "flutter", "pub"}),
    "cocoapods": frozenset({"cocoapods", "swift"}),
    "swift": frozenset({"swift"}),
    "conda": frozenset({"python", "conda"}),
}
#: The prefixes a Linux distribution writes before a library's own name (``python3-requests``, ``golang-x-net``), by
#: ecosystem. Not the words of :data:`ECOSYSTEM_TARGETS`: ``Java Runtime`` or ``go-git`` is a full product name (#6810).
DISTRIBUTION_PREFIXES: dict[str, frozenset[str]] = {
    "pypi": frozenset({"py", "python", "python2", "python3"}),
    "npm": frozenset({"node"}),
    "gem": frozenset({"ruby"}),
    "cargo": frozenset({"rust"}),
    "golang": frozenset({"golang"}),
    "composer": frozenset({"php"}),
    "cpan": frozenset({"perl"}),
    "generic": frozenset({"lib"}),
}
_UNSET = frozenset({"", "*", "-"})
_WORDS = re.compile(r"[a-z0-9]+")
#: The words of a vendor's name that name no vendor: its company form, and what many of them call themselves.
_VENDOR_FORMS: frozenset[str] = frozenset(
    _WORDS.findall(
        "ab ag as bv co company corp corporation gmbh inc incorporated kk limited llc ltd nv oy plc pty sa sas srl "
        "and the of com net org io dev www team group foundation project software systems technologies technology labs"
    )
)


def _word(value: Any) -> str:
    return " ".join(str(value or "").split()).casefold()


def _token(value: Any) -> str:
    return "".join(ch for ch in str(value or "").lower() if ch.isalnum())


def cpe_fields(cpe: str | None) -> dict[str, str] | None:
    """``part``, ``vendor``, ``product``, ``target_sw``, ``target_hw`` of a CPE 2.3 or 2.2 name, else ``None``."""
    value = (cpe or "").strip().lower()
    if value.startswith("cpe:2.3:"):
        parts = value.split(":")
    elif value.startswith("cpe:/"):
        parts = ["cpe", "2.2", *value[5:].split(":")]
    else:
        return None
    parts += [""] * (12 - len(parts))

    def field(index: int) -> str:
        return "" if parts[index] in _UNSET else parts[index]

    return {
        "part": field(2),
        "vendor": field(3),
        "product": field(4),
        "target_sw": field(10),
        "target_hw": field(11),
    }


def purl_fields(purl: str | None) -> tuple[str, str] | None:
    """``(type, namespace/name)`` of a Package URL, lower-cased and percent-decoded, without version or qualifiers.

    Read through :func:`package_urls.purl_parts`, so ``pkg:npm/%40babel/core`` and
    ``pkg:npm/@babel/core`` (an unencoded scope, with or without a version) give the same path; else ``None``.
    """
    base, _version = purl_parts(purl)
    if not base:
        return None
    kind, _, path = base[4:].partition("/")
    return (kind, path.strip("/")) if kind and path.strip("/") else None


def ecosystem(purl: str | None) -> str | None:
    """The language ecosystem a purl names (a key of :data:`ECOSYSTEM_TARGETS`), else ``None``."""
    found = purl_fields(purl)
    return found[0] if found and found[0] in ECOSYSTEM_TARGETS else None


def software_ecosystem(node: Mapping[str, Any]) -> str | None:
    """The language ecosystem an OpenCTI Software is a package of (#2223), else ``None``.

    Its purl names one (``pkg:pypi``, ``pkg:maven``, ...), else its application CPE's
    ``target_sw`` names one (``cpe:2.3:a:minio:minio:*:*:*:*:*:python:*:*``). A server
    CPE with no ``target_sw`` (``cpe:2.3:a:minio:minio:*``) is no package.
    """
    kind = ecosystem(str(node.get("x_opencti_purl") or node.get("purl") or ""))
    if kind:
        return kind
    fields = cpe_fields(str(node.get("cpe") or ""))
    if fields and fields["part"] == "a" and fields["target_sw"]:
        for name, targets in ECOSYSTEM_TARGETS.items():
            if fields["target_sw"] in targets:
                return name
    return None


def platform_of(cpe: str | None) -> str | None:
    """The one OS family a CPE names: the product of an ``o`` CPE, else its ``target_sw`` / ``target_hw``."""
    fields = cpe_fields(cpe)
    if not fields:
        return None
    if fields["part"] == "o" and fields["product"]:
        named = fixed_versions.platform_of_software(fields["product"].replace("_", " "), None, None)
        if named:
            return named
    return fixed_versions.platform_of_software(None, None, cpe) if (cpe or "").lower().startswith("cpe:2.3:") else None


class Software(NamedTuple):
    """What identifies one Software a flaw is in (#7466): its name without a version, and what OpenCTI says of it."""

    name: str
    vendor: str = ""
    cpe: str = ""
    purl: str = ""


class InstalledRow(NamedTuple):
    """One installed product of the inventory that a source identifies by more than its name (#7466)."""

    product_key: str
    version: str
    vendor: str = ""
    cpe: str = ""
    purl: str = ""


@lru_cache(maxsize=65536)
def name_key(text: str) -> str:
    """The words of the product a Software or a reference names, its version and range left out."""
    name = re.split(r"[<>=]", str(text or ""), maxsplit=1)[0].strip()
    return " ".join(_WORDS.findall(version_verdict.stated_ranges(name, "*")[0].lower()))


def identity_of(node: Mapping[str, Any]) -> Software | None:
    """The :class:`Software` of an OpenCTI node, its versions left out; ``None`` when only its name is known."""
    vendor = " ".join(str(node.get("vendor") or "").split())[:200]
    fields = cpe_fields(str(node.get("cpe") or ""))
    cpe = ""
    if fields and fields["product"]:
        named = [fields["part"], fields["vendor"], fields["product"], "", "", "", "", ""]
        cpe = ":".join(["cpe:2.3", *(f or "*" for f in (*named, fields["target_sw"], fields["target_hw"], ""))])
    purl = purl_parts(str(node.get("x_opencti_purl") or node.get("purl") or ""))[0] or ""
    name = name_key(str(node.get("name") or ""))[:200]
    return Software(name, vendor, cpe, purl) if name and (vendor or cpe or purl) else None


def software_named(ref: str, products: Iterable[Software], cpes: Iterable[str] = ()) -> tuple[Software, ...]:
    """The Software *ref* stands for among *products* (what OpenCTI identifies) and *cpes* (the signal's own CPEs)."""
    if own := cpe_fields(ref):
        pair = (own["vendor"], own["product"])
        said = [p for p in products if (f := cpe_fields(p.cpe)) and (f["vendor"], f["product"]) == pair]
        return tuple(said) or tuple(s for s in (identity_of({"name": own["product"], "cpe": ref}),) if s)
    key = name_key(ref)
    stated = (identity_of({"name": (cpe_fields(c) or {}).get("product", ""), "cpe": c}) for c in cpes)
    return tuple(dict.fromkeys(p for p in (*products, *(s for s in stated if s)) if key and p.name == key))


def rows_of_other_products(
    rows: Iterable[InstalledRow], keys_of: Mapping[str, Iterable[str]], named: Mapping[str, Sequence[Software]]
) -> tuple[tuple[str, str, str], ...]:
    """The ``(reference, product key, version)`` whose installed rows are another product than the reference's.

    *keys_of*: the installed product keys each reference names; *named*: the Software it stands for. A version of a
    product is one thing whoever reports it: it is another product when no source and no Software agree on it.
    """
    held: dict[str, dict[str, list[InstalledRow]]] = {}
    for row in rows:
        if row.vendor or row.cpe or row.purl:
            held.setdefault(row.product_key, {}).setdefault(row.version, []).append(row)
    out: set[tuple[str, str, str]] = set()
    for ref, keys in keys_of.items():
        nodes = [{"name": s.name, "vendor": s.vendor, "cpe": s.cpe, "purl": s.purl} for s in named.get(ref, ())]
        if not nodes:
            continue
        for key in keys:
            for version, same in held.get(key, {}).items():
                entries = [{"product": r.product_key, "vendor": r.vendor, "cpe": r.cpe, "purl": r.purl} for r in same]
                if all(conflict(entry, node, verdict=True) for entry in entries for node in nodes):
                    out.add((ref, key, version))
    return tuple(sorted(out))


def _vendor_words(vendor: str) -> set[str]:
    return set(_WORDS.findall(vendor.lower())) - _VENDOR_FORMS


def _other_vendor(entry_vendor: str, product: str, node_vendor: str, name: str) -> bool:
    """Whether two vendors, as an inventory and a CVE record write them, are two vendors.

    ``Mozilla Corporation`` is ``mozilla``, ``Node.js Foundation`` is ``nodejs``. A vendor written in the other side's
    product name is its vendor too: ``7-Zip`` published by a person, ``Citrix Workspace`` by Citrix's owner.
    """
    own, other = _vendor_words(entry_vendor), _vendor_words(node_vendor)
    if not own or not other or own & other:
        return False
    if other <= set(_WORDS.findall(product.lower())) or own <= set(_WORDS.findall(name.lower())):
        return False
    short, long = sorted((_token(entry_vendor), _token(node_vendor)), key=len)
    return len(short) < 3 or short not in long


def _other_package(kind: str, path: str, node_vendor: str, name: str) -> bool:
    """Whether a language package is not the product *name* of *node_vendor*: its name is whole, never a part of one.

    ``relay-runtime`` is not ``Relay``. The words its namespace (``org.apache.logging.log4j``), its ecosystem
    (``node-forge``) or the vendor (``apache-airflow``) explain add nothing.
    """
    if not node_vendor:
        return False
    namespace, _, own = path.rpartition("/")
    product, vendor = set(_WORDS.findall(name)), _vendor_words(node_vendor)
    added = set(_WORDS.findall(own)) - product - vendor - {"js"} - DISTRIBUTION_PREFIXES.get(kind, frozenset())
    around = set(_WORDS.findall(namespace))
    return bool(added) and not (product <= around or vendor & around)


def _vendor(vendor: Any, cpe: str | None) -> str:
    fields = cpe_fields(cpe)
    return _token(vendor) or _token(fields["vendor"] if fields else "")


def conflict(entry: Mapping[str, Any], node: Mapping[str, Any], *, verdict: bool = False) -> str | None:
    """Why *node* (an OpenCTI Software) is not *entry*'s product, or ``None`` when nothing known contradicts.

    *entry* holds ``vendor``, ``cpe``, and optionally ``purl`` and ``os_families``
    (the OS families of every asset running it; empty when one is not known).
    *node* holds ``vendor``, ``cpe`` and optionally ``x_opencti_purl``.

    *verdict* (#7466): the match is made and a version is about to be compared, so only what both sides say counts.
    *entry* then holds its ``product`` and *node* its ``name``. The vendors are read as two sources write them, a
    package is told by its purl and its whole name, never by a vendor its registry does not know, and a Software with
    neither purl nor CPE is no other ecosystem.
    """
    if verdict:
        return _verdict_conflict(entry, node)
    entry_cpe, node_cpe = str(entry.get("cpe") or ""), str(node.get("cpe") or "")
    entry_vendor, node_vendor = _vendor(entry.get("vendor"), entry_cpe), _vendor(node.get("vendor"), node_cpe)
    if entry_vendor and node_vendor and entry_vendor != node_vendor:
        return "vendor"
    entry_fields, node_fields = cpe_fields(entry_cpe), cpe_fields(node_cpe)
    if (
        entry_fields
        and node_fields
        and entry_fields["vendor"]
        and entry_fields["product"]
        and node_fields["vendor"]
        and node_fields["product"]
        and (entry_fields["vendor"], entry_fields["product"]) != (node_fields["vendor"], node_fields["product"])
    ):
        return "cpe"
    kind = ecosystem(str(entry.get("purl") or ""))
    if kind:
        node_purl = purl_fields(str(node.get("x_opencti_purl") or node.get("purl") or ""))
        entry_purl = purl_fields(str(entry.get("purl") or ""))
        if node_purl and node_purl != entry_purl:
            return "ecosystem"
        if not node_purl and not node_fields:
            # A package named like a server product (the MinIO SDK) is never that product on its
            # name alone (#2375): a package CVE reaches the repository by its purl instead.
            return "ecosystem"
        if (
            not node_purl
            and node_fields
            and node_fields["part"]
            and (node_fields["part"] != "a" or node_fields["target_sw"] not in ECOSYSTEM_TARGETS[kind])
        ):
            return "ecosystem"
    platform = platform_of(node_cpe)
    families = {_word(f) for f in entry.get("os_families") or () if _word(f)}
    if platform and families and _word(platform) not in families:
        return "platform"
    return None


def _verdict_conflict(entry: Mapping[str, Any], node: Mapping[str, Any]) -> str | None:
    node_cpe, name = str(node.get("cpe") or ""), str(node.get("name") or "")
    node_fields = cpe_fields(node_cpe) or {}
    node_vendor = str(node.get("vendor") or "") or node_fields.get("vendor", "").replace("_", " ")
    purl = purl_fields(str(entry.get("purl") or ""))
    if purl and purl[0] in ECOSYSTEM_TARGETS:
        if node_purl := purl_fields(str(node.get("x_opencti_purl") or node.get("purl") or "")):
            return "ecosystem" if node_purl != purl else None
        target = node_fields.get("target_sw")
        if node_fields.get("part") in {"o", "h"} or (target and target not in ECOSYSTEM_TARGETS[purl[0]]):
            return "ecosystem"
        return "package" if _other_package(purl[0], purl[1], node_vendor, name) else None
    entry_fields = cpe_fields(str(entry.get("cpe") or "")) or {}
    entry_vendor = str(entry.get("vendor") or "") or entry_fields.get("vendor", "").replace("_", " ")
    if _other_vendor(entry_vendor, str(entry.get("product") or ""), node_vendor, name):
        return "vendor"
    products = {entry_fields.get("product"), node_fields.get("product")}
    return "cpe" if len(products) == 2 and all(products) else None


def os_families(values: Iterable[Any]) -> list[str]:
    """The OS families of the assets running a software, sorted; ``[]`` when one of them is not known."""
    found: set[str] = set()
    for value in values:
        text = " ".join(str(value or "").split())
        if not text:
            return []
        found.add(text)
    return sorted(found)
