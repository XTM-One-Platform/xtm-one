# SPDX-License-Identifier: Apache-2.0

"""Readable software names from what endpoint inventories report (#4148; pure, testable).

Intune ``detectedApps`` (and any source listing Microsoft Store / MSIX packages)
reports a packaged app with the **package signing certificate subject** as its
publisher (``CN=Microsoft Corporation, O=Microsoft Corporation, L=Redmond, S=Washington,
C=US``, or a Store publisher id ``CN=EB51A5DA-0E72-4863-82E4-EA21C1F8DFE3``) and the
**package identity name** as its display name (``Microsoft.BingNews``,
``AppUp.IntelArcSoftware``). Stored as is, the vendor is a certificate, the product an
identifier, no CPE resolves and the record never folds with the Win32 install of the
same product.

- :func:`certificate_vendor` reads the publisher out of an X.500 subject: ``O=``, else
  ``CN=``; a CN that is a GUID (a Store publisher id) names nobody and answers empty.
- :func:`normalize_software` turns one reported ``vendor`` / ``product`` pair into the
  stored one: the vendor out of the certificate (or, for a Store publisher id, from the
  package identity prefix through :data:`PACKAGE_VENDORS`), a readable product derived
  from the package identity (``Bing News``, ``Microsoft Edge``), and the raw strings kept
  as ``raw_vendor`` / ``raw_product`` so nothing reported is lost. A pair whose publisher
  is not a certificate subject is answered unchanged.

Every function is idempotent: a normalized pair normalizes to itself, so the sync and the
store rebuild can both apply it.
"""

from __future__ import annotations

import re
from typing import Any

from app.services.ctem.assets.inventory_rows import PACKAGE_ID as _PACKAGE_ID
from app.services.ctem.assets.inventory_rows import PUBLISHER_SUFFIXES

#: The attribute types an X.500 subject of a code signing certificate carries.
_DN_ATTRS = "CN|O|OU|L|S|ST|C|E|DC|STREET|SERIALNUMBER|POSTALCODE"
#: One ``TYPE=value`` of a subject; a value ends at a comma, or at the next ``TYPE=`` (a subject
#: whose commas a key fold removed: ``cn=microsoft corporation o=microsoft corporation``).
_DN_PART = re.compile(
    rf'(?:^|,|\s)\s*({_DN_ATTRS})\s*=\s*("(?:[^"\\]|\\.)*"|.*?)\s*(?=,|$|\s(?:{_DN_ATTRS})\s*=)',
    re.IGNORECASE,
)
_DN_START = re.compile(rf"^\s*(?:{_DN_ATTRS})\s*=", re.IGNORECASE)
_GUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
#: The words of a CamelCase segment: ``NVIDIAControlPanel`` -> NVIDIA, Control, Panel; a number stays
#: with the word before it (``VP9VideoExtensions`` -> VP9, Video, Extensions).
_WORDS = re.compile(r"[A-Z]+\d*(?=[A-Z][a-z])|[A-Z]?[a-z]+\d*|[A-Z]+\d*|\d+")

#: The vendor of a Store package whose certificate names only a Store publisher id, by the
#: prefix of its package identity name (case-folded). A prefix absent here leaves the vendor
#: empty, so the publisher fold joins the one known record of the same product.
PACKAGE_VENDORS: dict[str, str] = {
    "appup": "Intel",
    "dellinc": "Dell",
    "nvidiacorp": "NVIDIA",
    "dolbylaboratories": "Dolby",
    "clipchamp": "Clipchamp",
    "realteksemiconductorcorp": "Realtek",
    "advancedmicrodevicesinc-2": "AMD",
    "spotifyab": "Spotify",
    "hp": "HP",
    "ad2f1837": "HP",
    "e046963f": "Lenovo",
}
#: Package identities whose readable name the identity does not spell (``MSTeams``: the new Teams).
#: ``Microsoft.MicrosoftEdge`` (no channel segment) is the legacy EdgeHTML in-box app (version
#: 44.<Windows build>), another product than Chromium ``Microsoft.MicrosoftEdge.Stable``: it never
#: folds into ``Microsoft Edge`` (#4244).
PACKAGE_NAMES: dict[str, str] = {
    "msteams": "Microsoft Teams",
    "microsoft.microsoftedge": "Microsoft Edge Legacy",
}
#: Release channel segments a package identity ends with (``Microsoft.MicrosoftEdge.Stable``).
_CHANNELS = frozenset({"stable", "beta", "dev", "canary", "preview"})


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        value = re.sub(r"\\(.)", r"\1", value[1:-1])
    return value.strip()


def is_certificate_subject(value: Any) -> bool:
    """Whether *value* reads as an X.500 subject (``CN=...``, ``O=...``)."""
    return bool(_DN_START.match(str(value or "")))


def certificate_vendor(value: Any) -> str | None:
    """The publisher an X.500 subject names: its ``O=``, else its ``CN=``; ``None`` when not a subject.

    A CN that is a GUID (a Microsoft Store publisher id) names nobody: answered empty.
    """
    text = str(value or "").strip()
    if not is_certificate_subject(text):
        return None
    parts: dict[str, str] = {}
    for match in _DN_PART.finditer(text):
        parts.setdefault(match.group(1).upper(), _unquote(match.group(2)))
    organization = parts.get("O", "")
    if organization:
        return organization
    common = parts.get("CN", "")
    return "" if _GUID.match(common) else common


def _readable_segment(segment: str) -> str:
    return " ".join(_WORDS.findall(segment)) or segment


def readable_package_name(identity: str, *, keep_prefix: bool = False) -> str:
    """A readable product name from a package identity name (``Microsoft.BingNews`` -> ``Bing News``).

    The first segment is the publisher's prefix and is dropped unless *keep_prefix*, as is a trailing
    release channel (``Microsoft.MicrosoftEdge.Stable`` -> ``Microsoft Edge``); a name that is not a
    package identity is answered as is.
    """
    text = identity.strip()
    named = PACKAGE_NAMES.get(text.casefold())
    if named:
        return named
    if not _PACKAGE_ID.match(text):
        return text
    segments = text.split(".")
    rest = segments if keep_prefix else segments[1:]
    while len(rest) > 1 and rest[-1].casefold() in _CHANNELS:
        rest.pop()
    if not rest or (len(rest) == 1 and rest[0].casefold() in _CHANNELS):
        rest = segments[:1]
    return " ".join(_readable_segment(s) for s in rest)


def short_publisher(vendor: str) -> str:
    """*vendor* without its company form, as spelled (``Microsoft Corporation`` -> ``Microsoft``)."""
    words = vendor.replace(",", " ").split()
    while len(words) > 1 and words[-1].casefold() in PUBLISHER_SUFFIXES:
        words.pop()
    return " ".join(words)


def _product_name(identity: str, vendor: str) -> str:
    """The readable product of a package identity, led by the publisher when it does not already say it.

    ``Microsoft.BingNews`` of ``Microsoft Corporation`` reads ``Microsoft Bing News``;
    ``Microsoft.MicrosoftEdge.Stable`` reads ``Microsoft Edge`` (the prefix is not repeated), the name
    a Win32 install of the same product reports, so both fold into one software.
    """
    short = short_publisher(vendor)
    # With no publisher known, the prefix is the only name of it left: kept (``Contoso Widget``).
    name = readable_package_name(identity, keep_prefix=not short)
    if name == identity or identity.casefold() in PACKAGE_NAMES:
        return name
    if short and not name.casefold().startswith(short.casefold()):
        return f"{short} {name}"
    return name


#: A product name that ends with the version it reports, introduced by the word ``version``
#: (``Ollama version 0.40.21``, what Intune shows for some Windows apps, #5870).
_VERSION_SUFFIX = re.compile(r"^(.*?\S)[\s-]+(?:version|ver\.?)\s+v?(\d+(?:\.\d+){1,3})$", re.IGNORECASE)


def version_suffix(product: str) -> str:
    """The version a product name ends with after the word ``version`` (#5870), ``""`` when none.

    ``Ollama version 0.40.21`` reads ``0.40.21``: the version of an installation reported
    without one of its own.
    """
    found = _VERSION_SUFFIX.match(str(product or "").strip())
    return found.group(2) if found else ""


def without_version_suffix(product: str) -> str:
    """*product* without a trailing ``version <x.y.z>`` (#5870); unchanged when no name is left before it.

    ``Ollama version 0.40.21`` reads ``Ollama``; ``Version Control Tool`` and ``Python 3`` stay.
    """
    found = _VERSION_SUFFIX.match(product)
    return found.group(1) if found else product


def normalize_software(vendor: Any, product: Any) -> dict[str, str]:
    """The stored ``vendor`` and ``product`` of one reported pair, and the raw strings it replaced.

    Answers ``vendor``, ``product``, ``raw_vendor`` and ``raw_product``; the raw keys are empty
    when nothing changed. A pair whose publisher is a certificate subject is rewritten (#4148),
    and a product that ends with ``version <x.y.z>`` loses that suffix (#5870): the version is
    the installation's own, so every version of the product is one software.
    """
    vendor_text = str(vendor or "").strip()
    product_text = str(product or "").strip()
    from_certificate = certificate_vendor(vendor_text)
    if from_certificate is None:
        short = without_version_suffix(product_text)
        return {
            "vendor": vendor_text,
            "product": short,
            "raw_vendor": "",
            "raw_product": product_text if short != product_text else "",
        }
    new_vendor = from_certificate
    if not new_vendor and _PACKAGE_ID.match(product_text):
        new_vendor = PACKAGE_VENDORS.get(product_text.split(".", 1)[0].casefold(), "")
    new_product = _product_name(product_text, new_vendor) if product_text else product_text
    return {
        "vendor": new_vendor,
        "product": new_product,
        "raw_vendor": vendor_text,
        "raw_product": product_text if new_product != product_text else "",
    }


#: A lower-case word with no vowel reads as an acronym (``vlc`` -> ``VLC``, ``jdk`` -> ``JDK``).
_VOWELS = frozenset("aeiouy")


def _readable_id(text: str) -> str:
    """A lower-case software id as words (``vlc_media_player`` -> ``VLC Media Player``); any other text as spelled.

    Defender vulnerability management names software by lower-case ids (``google`` / ``chrome``); a name the
    source already capitalised is its own spelling and is kept.
    """
    if not text or text != text.lower():
        return text
    words = [w for w in re.split(r"[_\s]+", text) if w]
    out = []
    for word in words:
        letters = [c for c in word if c.isalpha()]
        if letters and not _VOWELS.intersection(letters):
            out.append(word.upper())
        else:
            out.append(word[:1].upper() + word[1:])
    return " ".join(out)


def display_software(vendor: Any, product: Any) -> str:
    """#5293: the software a finding hits, as a reader names it (``google`` / ``chrome`` -> ``Google Chrome``).

    The product as words, led by the vendor unless the product already starts with it; empty without a
    product (a vendor alone names no software). A product with no vendor (a dependency's package) is a
    package name and keeps its spelling (``lodash``).
    """
    raw = str(product or "").strip()
    vendor_text = str(vendor or "").strip()
    if not raw or not vendor_text:
        return raw
    name = _readable_id(raw)
    maker = short_publisher(_readable_id(vendor_text))
    if name.casefold().startswith(maker.casefold()):
        return name
    return f"{maker} {name}"
