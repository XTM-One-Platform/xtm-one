# SPDX-License-Identifier: Apache-2.0

"""The primary assets a CTEM signal reaches through the asset inventory (#1591, S3).

The scope gate (``scope_gate.decide``) reads criticality from the
organization profile; this module adds the path the profile alone cannot
follow: software named by a signal -> the inventory assets that run it (the
asset's software list, the software an endpoint source such as Intune,
Defender or OpenAEV reports per device, and the operating system family the
device reports) -> the asset groups they belong to -> the primary assets
(primary assets) the record or the group supports through
``organization_primary_asset_links`` (sources ``manual``, ``opencrq``, ``rule``;
a person's removal of a synced link is a tombstone and reaches nothing).

:func:`load_index` reads it once per organization (only the assets that
reach a primary asset are read, so the cost follows the links, not the
fleet); :meth:`PrimaryAssetIndex.reach` is pure and answers each primary
asset reached with its chain (software -> asset or group -> primary asset,
role and source), the decision record's evidence.
"""

from __future__ import annotations

import hashlib
import re
import uuid
import weakref
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import lru_cache, partial
from typing import Any, NamedTuple

from sqlalchemy import String, any_, bindparam, literal, select, union
from sqlalchemy.dialects.postgresql import ARRAY, UUID
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.assets import (
    ambiguous_names,
    device_versions,
    finding_subject,
    longer_products,
    object_references,
    opaque_ids,
    product_keys,
    product_rows,
)
from app.services.ctem.assets import fixed_version as ctem_fixed_version
from app.services.ctem.assets import version_verdict as versions_of
from app.services.ctem.assets.longer_products import EDITION_WORDS
from app.services.ctem.assets.product_identity import DISTRIBUTION_PREFIXES, Software, platform_of, software_named
from app.services.ctem.core import cpu_lanes
from app.services.inventory import lifecycle, systems

#: The order a link source is shown in when several reach the same primary asset: a person's first.
SOURCE_ORDER: tuple[str, ...] = ("manual", "rule", "opencrq")
#: The link sources a person or OpenCRQ recorded (#2396): a primary asset they reach is ``proven``.
PROVEN_SOURCES: frozenset[str] = frozenset({"manual", "opencrq"})


def link_basis(chain: Iterable[Any] | None) -> str:
    """``proven`` when a hop of *chain* is a ``manual`` or ``opencrq`` link, else ``inferred`` (#2396).

    A rule link, a name match or a primary asset named in the evidence is inferred.
    """
    for hop in chain or ():
        if isinstance(hop, dict) and str(hop.get("source") or "") in PROVEN_SOURCES:
            return "proven"
    return "inferred"


def decision_primary_assets(decision: Any) -> list[dict[str, str]]:
    """``[{name, basis}]`` of the primary assets a gate decision's scope names, in order (#2396).

    *basis* is the one the decision recorded; a decision written before #2396 has
    none and is read from its kept chain (no chain: a name match, ``inferred``).
    """
    scope = decision.get("scope") if isinstance(decision, dict) else None
    sources = scope.get("sources") if isinstance(scope, dict) else None
    out: dict[str, str] = {}
    for entry in sources if isinstance(sources, list) else []:
        if not isinstance(entry, dict) or entry.get("from") != "primary_asset" or not entry.get("name"):
            continue
        basis = entry.get("basis")
        if basis not in ("proven", "inferred"):
            basis = link_basis(entry.get("chain"))
        name = str(entry["name"])
        out[name] = "proven" if "proven" in (out.get(name), basis) else "inferred"
    return [{"name": n, "basis": b} for n, b in out.items()]


def proven_hop(hop: Any) -> bool:
    """Whether a chain hop proves its asset is exposed (#4420): a running version verified, or a
    link a person or OpenCRQ recorded (``manual``, ``opencrq``, :data:`PROVEN_SOURCES`).

    A ``rule`` link with no version verified (a name, a CPE or a family met in the inventory, a
    hop recorded before ``version_verified`` existed) is a possible exposure: it stays in the
    decision record as context and is never one of the case's assets.

    #6328: the link source proves the asset reaches its primary asset, never that it runs the
    software: a hop whose software was met by a ``name`` match only (one word of the reference,
    ``cc`` inside ``siemens desigo_cc 10.0``) with no version verified is a possible exposure on
    every link source, ``manual`` and ``opencrq`` included, so it never makes a case member.
    """
    if not isinstance(hop, dict):
        return False
    if hop.get("version_verified"):
        return True
    if str(hop.get("match") or "") == "name":
        return False
    return str(hop.get("source") or "") in PROVEN_SOURCES


def without_misread_names(names: Iterable[Any], keys: Any) -> list[Any]:
    """*names* without the devices a stored decision matched on a piece of their display name (#7272, pure).

    A device named ``sam.doe_AndroidForWork_11/2/2026`` was imported with the hostname ``sam``, so a signal on the
    computer ``Sam`` matched it too. Such a name is dropped when the *keys* the gate looked up hold what stands
    before its first dot and not the name itself. Read at each view build, so the stored decisions need no backfill.
    """
    from app.services.inventory.asset_identity import split_host_name

    looked_up = {str(k).strip().lower() for k in keys} if isinstance(keys, list) else set()

    def misread(name: Any) -> bool:
        text = str(name or "").strip().lower().rstrip(".")
        label, dot, _rest = text.partition(".")
        return bool(dot) and label in looked_up and text not in looked_up and not split_host_name(text)[1]

    return [n for n in names if not misread(n)]


def decision_assets(decision: Any) -> list[str]:
    """The inventory assets a gate decision matched, each name once, in order (#2635).

    The assets the reconcile resolved the subject to (``reconcile.assets``, the hosts the
    evidence names), then the assets of the chains that reached a primary asset
    (``reconcile.primary_assets`` and each scope source's kept ``chain``) whose hop proves
    the exposure (:func:`proven_hop`): the assets a case opened from the signal is about.
    """
    if not isinstance(decision, dict):
        return []
    raw_reconcile = decision.get("reconcile")
    raw_scope = decision.get("scope")
    reconcile: dict[str, Any] = raw_reconcile if isinstance(raw_reconcile, dict) else {}
    scope: dict[str, Any] = raw_scope if isinstance(raw_scope, dict) else {}
    raw_assets = reconcile.get("assets")
    names: list[Any] = list(raw_assets) if isinstance(raw_assets, list) else []
    reached = reconcile.get("primary_assets")
    hops: list[Any] = list(reached) if isinstance(reached, list) else []
    raw_sources = scope.get("sources")
    sources: list[Any] = raw_sources if isinstance(raw_sources, list) else []
    for entry in sources:
        if isinstance(entry, dict) and isinstance(entry.get("chain"), list):
            hops += entry["chain"]
    # #3198, #3949, #4420: on every trigger path, a rule-only hop with no version verified (a name
    # match, ``Python`` met inside ``python-hyper brotlicffi``, an OpenAEV signal's group of
    # workstations) is a possible exposure in the record, never one of the case's assets. Read at
    # each view build, so the cases built before this change are cleaned with no backfill.
    names += [hop.get("asset") for hop in hops if proven_hop(hop)]
    names = without_misread_names(names, reconcile.get("keys"))

    # #4418, #6699: an OpenAEV reference (``openaev finding <id>``) an older decision matched as an inventory
    # row is never an asset of the case; read at each view build, so the stored decisions need no backfill.
    return list(
        dict.fromkeys(
            str(n).strip()
            for n in names
            if isinstance(n, str) and n.strip() and not object_references.object_reference(n)
        )
    )


def decision_assets_cut(decision: Any) -> bool:
    """Whether a gate decision proved its reach on more links than it kept (pure, #6705).

    A record keeps the first links (``scope_gate.PRIMARY_ASSET_HOPS_KEPT``) and counts them all in
    ``primary_assets_total``. It does not say how many of the others are proven: they may be as soon as one
    kept link is, and :func:`decision_assets` then lists only a part of the assets. A record whose kept links
    are all inferred gives the case no asset by its links, so none is missing from what it lists.
    """
    reconcile = decision.get("reconcile") if isinstance(decision, dict) else None
    if not isinstance(reconcile, dict):
        return False
    kept, total = reconcile.get("primary_assets"), reconcile.get("primary_assets_total")
    if not isinstance(kept, list) or not isinstance(total, int):
        return False
    return total > len(kept) and any(proven_hop(hop) for hop in kept)


def _unmatched_and_images(decision: Any, signal: Any) -> tuple[list[str], list[str]]:
    """A gate decision's hosts not in the inventory, and apart the images it could not read (#2890, #6672)."""
    reconcile = decision.get("reconcile") if isinstance(decision, dict) else None
    if not isinstance(reconcile, dict):
        return [], []

    def names(field: str) -> list[str]:
        raw = reconcile.get(field)
        return [str(n).strip() for n in raw if isinstance(n, str) and n.strip()] if isinstance(raw, list) else []

    listed = [n for n in dict.fromkeys(names("unmatched_assets")) if not opaque_ids.is_opaque_identifier(n)]
    images = names("images_not_read")
    if signal is not None:
        if object_references.is_asset_reference(
            getattr(signal, "subject_kind", None), getattr(signal, "subject_ref", None)
        ):
            return [], images  # #6699: every name of the evidence is the one asset the case already lists
        subject = finding_subject.subject_of(
            getattr(signal, "source_provider", None), getattr(signal, "evidence", None)
        )
        if subject is not None:
            listed, unread = finding_subject.split_unmatched(
                subject, listed, looked_up=names("keys"), matched=names("assets")
            )
            images += unread
    return listed, list(dict.fromkeys(images))


def decision_unmatched_assets(decision: Any, signal: Any = None) -> list[str]:
    """The hosts a gate decision's evidence named that the inventory lacks, each once, in order (#2890).

    Read from ``reconcile.unmatched_assets``, apart from :func:`decision_assets`: they are never
    counted as matched assets, only listed on the case as named in evidence, not in inventory.
    #6306: an opaque identifier (a device's directory id an older decision recorded) is never a host:
    left out at each view build, so the stored decisions need no backfill.
    #6672: with the *signal* the decision is about, the source's own ids of one finding are left out the
    same way (:func:`ctem_finding_subject.split_unmatched`, the rule the gate records new decisions with).
    #6699: an OpenAEV asset the signal names by id is one device, already listed: its other names are left out.
    """
    return _unmatched_and_images(decision, signal)[0]


def decision_images_not_read(decision: Any, signal: Any = None) -> list[str]:
    """#6672: the container images of a finding whose repository is held, that no inventory read, in order.

    They are not listed as hosts not in the inventory, but they may still ship the old package: a patch
    case keeps them as unverified members (``case_versions.patch_member_rows``).
    """
    return _unmatched_and_images(decision, signal)[1]


def decision_unmatched_assets_more(decision: Any, signal: Any = None) -> int:
    """How many more hosts the decision's evidence named past the recorded cap (#2890), 0 when none.

    #6672: 0 as well when the *signal*'s rule leaves none of the recorded values listed.
    """
    reconcile = decision.get("reconcile") if isinstance(decision, dict) else None
    raw = reconcile.get("unmatched_assets_more") if isinstance(reconcile, dict) else None
    more = raw if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0 else 0
    if more and signal is not None and decision_unmatched_assets(decision):
        return more if decision_unmatched_assets(decision, signal) else 0
    return more


def decision_scope_kinds(decision: Any) -> list[str]:
    """What put a gate decision in scope, by kind, each once in order (#2635).

    The ``from`` of each scope source (``asset``, ``asset_group``, ``primary_asset``,
    ``owned_domain``, ``risk_scenario``): the reason a case whose members match no
    asset and no primary asset was still opened.
    """
    scope = decision.get("scope") if isinstance(decision, dict) else None
    sources = scope.get("sources") if isinstance(scope, dict) else None
    kinds = [str(s["from"]) for s in sources or [] if isinstance(s, dict) and s.get("from")]
    return list(dict.fromkeys(kinds))


#: Records read at most as members of a linked group (a larger group is cut, said in ``truncated``).
MAX_MEMBERS = 20000
#: Installed software rows read at most for the assets that reach a primary asset.
MAX_SOFTWARE_ROWS = 200000


def _key(value: Any) -> str:
    return " ".join(str(value or "").split()).casefold()


_TOKEN = re.compile(r"[a-z0-9]+")


def _word_char(ch: str) -> bool:
    return ("a" <= ch <= "z") or ("0" <= ch <= "9")


def contains_word(p: str, r: str) -> bool:
    """*p* equal to *r* or found in *r* between non ``[a-z0-9]`` characters (or the ends).

    The whole-word rule the gate states as ``(^|[^a-z0-9])p($|[^a-z0-9])``, checked
    with ``str.find`` so that no pattern is compiled per call (#2032: a regex per
    pair thrashed the ``re`` cache and blocked the event loop for minutes).
    """
    if p == r:
        return True
    size, start = len(p), r.find(p)
    while start != -1:
        end = start + size
        if (start == 0 or not _word_char(r[start - 1])) and (end == len(r) or not _word_char(r[end])):
            return True
        start = r.find(p, start + 1)
    return False


@lru_cache(maxsize=65536)
def _needle(product: str) -> str:
    """*product* as the word :func:`product_matches` looks for."""
    return product.strip().lower().replace("_", " ")


@lru_cache(maxsize=65536)
def _haystack(ref: str) -> str:
    """*ref* as the text :func:`product_matches` looks in (a CPE's product part)."""
    r = ref.strip().lower()
    if r.startswith("cpe:"):
        parts = r.split(":")
        r = parts[4] if len(parts) > 4 else r
    return r.replace("_", " ")


#: #2628: words that name a whole operating system or vendor family, never one product. As the
#: needle of a match they name only themselves: ``windows`` (a device's OS family) is not
#: ``Windows Server 2019``, ``linux`` is not ``Linux Kernel``, ``microsoft`` is not ``Microsoft Excel``.
FAMILY_WORDS: frozenset[str] = systems.FAMILY_WORDS


#: #2679: top-level domains that make a dotted label a host name (``tenant-my.sharepoint.com-1A2B``), not a product.
_HOST_TLDS: frozenset[str] = frozenset(
    {
        "com",
        "net",
        "org",
        "io",
        "co",
        "app",
        "dev",
        "cloud",
        "ai",
        "biz",
        "info",
        "gov",
        "edu",
        "eu",
        "us",
        "uk",
        "fr",
        "de",
    }
)
#: A host of at least three labels (``a.b.com``), so ``ASP.NET`` or ``socket.io`` stay product names.
_HOST = re.compile(r"[a-z0-9][a-z0-9-]*(?:\.[a-z0-9][a-z0-9-]*)+\.([a-z]{2,6})(?![a-z0-9])")


@lru_cache(maxsize=65536)
def is_url_like(value: str) -> bool:
    """Whether *value* is a URL or a host name label (a web-app shortcut row), not a product name (#2679).

    ``https://...``, ``www.`` or a host of three labels or more ending in a known top-level domain
    (``tenant-my.sharepoint.com-1A2B``); a CPE, a version (``4.8.1``) or a product with a dot
    (``node.js``, ``ASP.NET Core``, ``.NET Framework``) is not one.
    """
    text = str(value or "").strip().lower()
    if not text or text.startswith("cpe:"):
        return False
    if "://" in text or text.startswith("www."):
        return True
    return any(m.group(1) in _HOST_TLDS for m in _HOST.finditer(text))


def is_family_word(value: str) -> bool:
    """Whether *value* is a bare OS or vendor family (``Windows``, ``Linux``, ``macOS``), not a product (#2628)."""
    return _needle(str(value or "")) in FAMILY_WORDS


#: #2685: words that name a kind of software, never one product. As a reference alone (a CVE
#: whose OpenCTI software list holds only ``Client``) they name only an equal label: ``Client``
#: is not ``Cisco AnyConnect Secure Mobility Client`` nor ``TrueConf Client``.
GENERIC_PRODUCT_WORDS: frozenset[str] = frozenset(
    {
        "agent",
        "app",
        "application",
        "client",
        "core",
        "daemon",
        "desktop",
        "driver",
        "framework",
        "gateway",
        "helper",
        "installer",
        "launcher",
        "library",
        "manager",
        "module",
        "plugin",
        "runtime",
        "sdk",
        "server",
        "service",
        "tool",
        "tools",
        "update",
        "updater",
    }
)


def is_generic_word(value: str) -> bool:
    """Whether *value* is a bare generic product word (``Client``, ``Agent``, ``Updater``), not a product (#2685)."""
    return _needle(str(value or "")) in GENERIC_PRODUCT_WORDS


@lru_cache(maxsize=65536)
def cpe_vendor_product(ref: str) -> tuple[str, str] | None:
    """``(vendor, product)`` of a CPE reference, ``_`` read as a space; ``None`` for any other reference."""
    text = ref.strip().lower()
    if text.startswith("cpe:2.3:"):
        parts = text.split(":")
        vendor, product = (parts[3], parts[4]) if len(parts) > 4 else ("", "")
    elif text.startswith("cpe:/"):
        parts = text[len("cpe:/") :].split(":")
        vendor, product = (parts[1], parts[2]) if len(parts) > 2 else ("", "")
    else:
        return None
    return vendor.replace("_", " ").strip(), product.replace("_", " ").strip()


@lru_cache(maxsize=65536)
def _generic_cpe(ref: str) -> tuple[str, str] | None:
    """``(vendor, product)`` of a CPE whose product part is a generic word (#2685), else ``None``.

    ``cpe:2.3:a:trueconf:client:...`` names TrueConf's client: an installed label matches it
    only when it names both the vendor and the product, never by the word ``client`` alone.
    """
    parsed = cpe_vendor_product(ref)
    if parsed is None:
        return None
    vendor, product = parsed
    if product not in GENERIC_PRODUCT_WORDS or vendor in {"", "*", "-"}:
        return None
    return vendor, product


def cpe_names_label(ref: str, label: str) -> bool:
    """Whether *label* names both the vendor and the product words of the CPE *ref* (#4212).

    ``Adobe I/O Events 1.2`` names ``cpe:2.3:a:adobe:i\\/o_events``; the npm package ``events`` only
    shares its last product word. A CPE whose vendor is a wildcard needs the product words alone; a
    vendor written as one word of the label's (``nodejs`` in ``Node.js 20``) or equal to the product
    (``nginx:nginx``) is named by the label that names the product.
    """
    parsed = cpe_vendor_product(ref)
    if parsed is None:
        return False
    vendor, product = parsed
    product_words = _TOKEN.findall(product)
    words = _TOKEN.findall(str(label or "").lower())
    label_words = set(words)
    if not product_words or not all(w in label_words for w in product_words):
        return False
    vendor_words = [] if vendor in {"", "*", "-"} else _TOKEN.findall(vendor)
    if all(w in label_words for w in vendor_words):
        return True
    compact = "".join(vendor_words)
    return compact == "".join(product_words) or compact in "".join(words)


#: #2711: a version token that closes a reference (``1.3.0``, ``v2``, ``1.0.0-1.0.4``, ``120``).
_VERSION_TOKEN = re.compile(r"v?\d[0-9a-z.+~:_-]*")
#: #2711: a reference of more name words than this (versions left out) is a long product title.
LONG_TITLE_WORDS = 3


def _compound_token(token: str) -> bool:
    """Whether *token* is a package name joined by ``-`` (two words or more) or ``_`` (three or more).

    ``mail-mcp-bridge``, ``mcp-dnstwist``, ``xcode_mcp_server``; a CPE-style two-word name
    (``nginx_plus``, ``internet_explorer``) and a version or architecture (``x86-64``) are not.
    """
    token = token.strip("()[]{},;")
    if "-" not in token and "_" not in token:
        return False
    words = [w for w in re.split(r"[-_]+", token) if any("a" <= ch <= "z" for ch in w)]
    return len(words) >= (2 if "-" in token else 3)


#: #2711 reopened: the operator that opens a version range of a reference (``hermes-agent >= 0.21.6, < 0.23.2``).
_RANGE_START = re.compile(r"\s*(?:<=|>=|==|!=|<|>|=)\s*v?\d")
#: One bound of a version range: an operator and the version it compares with.
_RANGE_BOUND = re.compile(r"(<=|>=|==|!=|<|>|=)\s*(v?\d[0-9a-z.+~:_-]*)")


def _name_part(value: str) -> str:
    """*value* without the version range that closes it: ``hermes-agent`` of ``hermes-agent >= 0.21.6, < 0.23.2``.

    #4282: a range opened inside a bracket (OpenCTI's ``Windows Server 2019 10.0.17763.0 (<10.0.17763.9487)``)
    is cut at the bracket, never inside it, so no stray ``(`` stays in the name and splits the family.
    """
    text = str(value or "")
    if text.strip().lower().startswith("cpe:"):
        return text
    match = _RANGE_START.search(text)
    if not match:
        return text
    cut = match.start()
    opened = max(text.rfind("(", 0, cut), text.rfind("[", 0, cut))
    if opened >= 0 and not any(ch in text[opened:cut] for ch in ")]"):
        cut = opened
    return text[:cut].rstrip(" ,;")


def _version_core(token: str) -> str:
    """*token* without a closing comma and the brackets that wrap it: ``105.0.5176.1`` of ``(105.0.5176.1)`` (#3188).

    OpenCTI names a software ``google chrome 105.0.5176.1 (105.0.5176.1)``: the bracketed repeat of
    the version is a version token too, so it is dropped with the version it repeats.
    """
    core = token.rstrip(",")
    if len(core) > 2 and core[0] in "([" and core[-1] in ")]":
        core = core[1:-1]
    return core


#: #4367: a commit id OpenCTI names a version by (``linux bbe7bd722bfa...``): 7 to 40 hex characters.
_COMMIT_ID = re.compile(r"[0-9a-f]{7,40}")
#: #4367: the values a source writes for "no version" (``libexpat 0 (<=2.8.3)``), never a release number.
PLACEHOLDER_VERSIONS: frozenset[str] = frozenset({"0", "0.0", "*", "-"})
#: #4438: a bracketed servicing branch OpenCTI names a Microsoft release by (``(gdr)``, ``(cu28)``, ``(sp3)``).
_SERVICING_BRANCH = re.compile(r"[(\[](?:gdr|rtm|qfe|esu|cu\d+|sp\d+)[)\]]")
#: #4438: the architecture a reference names after its product words (``for x64-based systems``, ``x86``).
_ARCHITECTURE = re.compile(
    r"\s+for\s+(?:x64|x86|32-bit|64-bit|arm64|itanium)(?:[- ]based)?\s+systems\b"
    r"|\s+[(\[]?(?:x64|x86|arm64)[)\]]?(?=\s|$)"
)
#: #4549: the bracketed installation type OpenCTI names a Windows release by (``(server core installation)``).
_INSTALLATION_TYPE = re.compile(r"\s*[(\[][a-z -]*\binstallation[)\]]")
#: #4549: the edition phrase that closes a Windows Server name (``, 23h2 edition``); the comma is required,
#: so a product named by its edition year (``office 2016 edition``) keeps it.
_EDITION_PHRASE = re.compile(r",\s*v?\d[0-9a-z.]*\s+edition\b")
#: #4549: a release id written after the word ``version`` (``version 1607``, ``version 22h2``).
_RELEASE_ID = re.compile(r"\d+(?:h\d+)?")
#: #5677: a build tag a vendor feed names a version by (``ggml llama.cpp b3309``): ``b`` and 4 digits or more,
#: so a 3-digit model name (``b200``) stays a product word.
_BUILD_TAG = re.compile(r"b\d{4,}")


def _bracketed_repeat(tokens: list[str]) -> bool:
    """Whether the last token of *tokens* repeats the one before it in brackets: ``b3309 (b3309)`` (#5677).

    OpenCTI names a software ``<name> <version> (<version>)``: the repeated token is the version, whatever
    its form. It must hold a digit and not be a bare release integer (``2019 (2019)`` stays, #3162), and a
    product word stays before it, so a name is never dropped.
    """
    if len(tokens) < 3:
        return False
    last = tokens[-1].rstrip(",")
    if len(last) < 3 or last[0] not in "([" or last[-1] not in ")]":
        return False
    core = last[1:-1]
    return core == tokens[-2].rstrip(",") and any(ch.isdigit() for ch in core) and not core.isdigit()


def _commit_id(token: str) -> bool:
    """Whether *token* is a hex commit id: 7 to 40 hex characters, digits and letters both (#4367).

    Both are required so a long release integer (``1234567``) or a product word written in hex
    letters alone is never read as a commit.
    """
    return (
        bool(_COMMIT_ID.fullmatch(token))
        and any(ch.isdigit() for ch in token)
        and any("a" <= ch <= "f" for ch in token)
    )


def _family_drops(token: str) -> bool:
    """Whether :func:`software_family` drops *token*, the last word of a reference (#3162, #4367).

    A version (``4.0.249.14``, ``(105.0.5176.1)``), a commit id with or without a range operator or a
    bracket around it (``bbe7bd72...``, ``(<c741433f...)``, ``(b8c56a3f11)``) and a placeholder version
    (``0``, ``0.0``, ``*``, ``-``) are dropped; a bare release integer (``2019``, ``11``) is kept.
    #4438: a bracketed servicing branch (``(gdr)``, ``(cu28)``, ``(sp3)``, ``(rtm)``) is dropped too.
    #5677: a build tag (``b3309``, ``(b3309)``) is a version too.
    """
    core = _version_core(token)
    if core in PLACEHOLDER_VERSIONS or _SERVICING_BRANCH.fullmatch(token.rstrip(",")):
        return True
    if _BUILD_TAG.fullmatch(core):
        return True
    bound = core.lstrip("<>=!~^").strip()
    if _commit_id(bound):
        return True
    return bool(_VERSION_TOKEN.fullmatch(core)) and not core.isdigit()


#: #4514: the words a source writes for "no product" (``n/a n/a (n/a)`` from a CVE record whose vendor,
#: product and version are unknown), never a product name.
PLACEHOLDER_SOFTWARE_WORDS: frozenset[str] = frozenset({"n/a", "na", "unknown", "unspecified", "none", "-", "*"})


def is_placeholder_software(name: str) -> bool:
    """Whether a software reference names no product at all (#4514).

    True when every word, its brackets and trailing commas removed, is a placeholder word
    (:data:`PLACEHOLDER_SOFTWARE_WORDS`) or a placeholder version (:data:`PLACEHOLDER_VERSIONS`), and
    for an empty reference: ``n/a n/a (n/a)``, ``N/A``, ``unknown``, ``unspecified (*)`` and ``""`` are
    placeholders; ``google chrome 4.0.249.14`` is not. A CPE is a placeholder when its vendor and product
    parts are.
    """
    text = str(name or "").strip().lower()
    if text.startswith("cpe:"):
        parts = text.split(":")
        start = 3 if text.startswith("cpe:2.3:") else 2
        text = " ".join(parts[start : start + 2])
    words = [w.strip("()[]{},;") for w in text.split()]
    return all(not w or w in PLACEHOLDER_SOFTWARE_WORDS or w in PLACEHOLDER_VERSIONS for w in words)


def software_family(ref: str) -> str:
    """The product family a software reference names, its version left out, case-folded (#3162).

    ``google chrome 4.0.249.14`` and ``Google Chrome 107.0.5261.0`` are ``google chrome``; a CPE is its
    ``vendor product`` pair. ``""`` when *ref* names nothing. A bare release number stays part of the
    family (``sharepoint server 2019``, ``windows 11``): it names another product, not a version of one,
    and the reference keeps it so :func:`version_basis` still reads it as ``release_named``.

    #4367: a commit id (``linux bbe7bd72...``), a range bound or bracket that is one
    (``linux 42f0d3d8aa (<c741433faa)``) and a placeholder version (``libexpat 0 (<=2.8.3)``) are
    dropped too, so one CVE and product are one family whatever version form the source wrote.

    #4438: a bracketed servicing branch (``(gdr)``, ``(cu28)``) and an architecture phrase
    (``for x64-based systems``, ``x64``) are dropped as well, the release integer kept:
    ``Microsoft SQL Server 2022 for x64-based systems (CU28) 16.0.0`` is ``microsoft sql server 2022``.

    #4514: a placeholder reference (``n/a n/a (n/a)``, :func:`is_placeholder_software`) names no family: ``""``.

    #4549: a Windows release id after the word ``version`` (``version 1607``, ``version 22h2``), the word
    itself, a bracketed installation type (``(server core installation)``) and an edition phrase
    (``, 23h2 edition``) are dropped: ``Windows 10 Version 1607`` and ``Windows 10 Version 22H2`` are
    ``windows 10``. A bare release integer not after ``version`` stays (``windows server 2019``).

    #5677: a build tag (``b3309``) and any token repeated in brackets after itself (``r12 (r12)``,
    OpenCTI's ``<name> <version> (<version>)``) are dropped: ``ggml llama.cpp b3309 (b3309)`` is
    ``ggml llama.cpp``.
    """
    text = str(ref or "").strip()
    if is_placeholder_software(text):
        return ""
    if text.lower().startswith("cpe:"):
        parts = text.lower().split(":")
        start = 3 if text.lower().startswith("cpe:2.3:") else 2
        return " ".join(p.replace("_", " ") for p in parts[start : start + 2] if p not in {"", "*", "-"})
    name = _name_part(text).strip().lower()
    head, _, rest = name.partition(" ")
    if rest:
        rest = _EDITION_PHRASE.sub("", _INSTALLATION_TYPE.sub("", " " + rest))
        rest = _ARCHITECTURE.sub("", rest).strip().rstrip(",;")
    tokens = (head + " " + rest).split() if rest else [head]
    while len(tokens) > 1:
        if _family_drops(tokens[-1]):
            tokens.pop()
        elif _bracketed_repeat(tokens):
            # #5677: ``<version> (<version>)``, whatever the version's form.
            del tokens[-2:]
        elif len(tokens) > 2 and tokens[-2] == "version" and _RELEASE_ID.fullmatch(tokens[-1].rstrip(",")):
            # #4549: ``version 1607`` is a release id, never the bare release integer #3162 keeps.
            del tokens[-2:]
        elif tokens[-1] == "version":
            # #4549: the word left once its release id is dropped (``windows 10 version``).
            tokens.pop()
        else:
            break
    return " ".join(tokens)


@lru_cache(maxsize=65536)
def _name_tokens(value: str) -> tuple[str, ...]:
    """The name tokens of a software name: its version range and closing version tokens left out (#2711)."""
    tokens = _name_part(value).strip().lower().split()
    while len(tokens) > 1 and _VERSION_TOKEN.fullmatch(_version_core(tokens[-1])):
        tokens.pop()
    return tuple(tokens)


@lru_cache(maxsize=65536)
def _name_words(value: str) -> tuple[tuple[str, ...], bool]:
    """``(words, compound)`` of a software name, its version range and closing version tokens left out (#2711)."""
    tokens = list(_name_tokens(value))
    # Only a reference that is one joined package token is a package name (``mail-mcp-bridge``):
    # ``Microsoft Edge (Chromium-based)`` stays a product title.
    return tuple(_TOKEN.findall(" ".join(tokens))), len(tokens) == 1 and _compound_token(tokens[0])


def _named_whole(ref: str) -> bool:
    """Whether *ref* is a joined package name or a long title, which :func:`reference_names` compares by its name."""
    if ref.strip().lower().startswith("cpe:"):
        return False
    words, compound = _name_words(ref)
    return compound or sum(1 for w in words if not w.isdigit()) > LONG_TITLE_WORDS


def reference_names(product: str, ref: str) -> bool | None:
    """Whether a compound package name or long title *ref* names *product*; ``None`` for any other *ref* (#2711).

    A reference that is one joined package name (``mail-mcp-bridge 1.3.0``) names a product only by
    its full name: ``Mail`` is not ``mail-mcp-bridge``, nor ``mcp`` ``mcp-dnstwist``. A title of more
    than :data:`LONG_TITLE_WORDS` name words names a product by its full name, its words after the
    vendor (``AnyConnect Secure Mobility Client`` in ``Cisco AnyConnect Secure Mobility Client``), or a
    run of two words or more that opens it, vendor and product (``Microsoft Office`` in ``Microsoft
    Office 2019 for Mac``); never by one of its words (``analytics`` in a nine-word title) nor by words
    deep inside it. The words after the vendor and the opening run compare the label with its version
    kept (``Windows Server 2022`` is not ``Windows Server 2019 Standard Edition``), and a bare OS or
    vendor family label (:data:`FAMILY_WORDS`, ``Microsoft Windows``) or a generic word names a long
    title only by its full name (#2628, #2685). A CPE, or a short name (``Google Chrome 120``,
    ``nginx_plus``), answers ``None``: the whole-word rule applies.
    """
    text = str(ref or "")
    if not _named_whole(text):
        return None
    words, compound = _name_words(text)
    label = str(product or "")
    named = _name_words(label)[0]
    if not named:
        return False
    label_full, ref_full = tuple(_TOKEN.findall(label.lower())), tuple(_TOKEN.findall(_name_part(text).lower()))
    if named == words or label_full == ref_full:
        return True
    if compound:
        return False
    needle = _needle(label)
    if needle in FAMILY_WORDS or needle in GENERIC_PRODUCT_WORDS:
        return False
    # The label keeps its version: ``Windows Server 2022`` never opens ``Windows Server 2019 ...``.
    size = len(label_full)
    for seq in (words, ref_full):
        if label_full == seq[1:]:
            return True
        if size >= 2 and (seq[:size] == label_full or seq[1 : 1 + size] == label_full):
            return True
    return False


#: #2711 reopened: the packaging suffixes a distribution adds to a product's own package name:
#: ``openssl-libs`` or ``curl-devel`` is still OpenSSL or curl, unlike ``hermes-estree``.
PACKAGE_SUFFIXES: frozenset[str] = frozenset(
    {"bin", "common", "data", "dev", "devel", "doc", "docs", "lib", "libs", "runtime", "utils"}
)
#: The prefixes a distribution puts before a library's own name: ``python3-requests`` is ``requests``.
PACKAGE_PREFIXES: frozenset[str] = frozenset().union(*DISTRIBUTION_PREFIXES.values())


def label_names(ref: str, label: str) -> bool | None:
    """Whether software *ref* names an inventory *label* that is one joined package name; ``None`` otherwise (#2711).

    ``hermes-estree`` or ``@apollo/server-gateway-interface`` is never reduced to one of its words:
    ``Hermes`` or ``Gateway`` names it only by its full name. A distribution package of the product
    itself (``openssl-libs``, :data:`PACKAGE_SUFFIXES`) keeps the whole-word rule only for the product
    part it packages: ``requests`` names ``python3-requests``, ``Python`` never names ``python-dateutil``.
    A CPE answers ``None``.
    """
    if str(label or "").strip().lower().startswith("cpe:") or str(ref or "").strip().lower().startswith("cpe:"):
        return None
    words, compound = _name_words(str(label or ""))
    if not compound:
        return None
    ref_words = _name_words(str(ref or ""))[0]
    if len(words) == 2 and (
        (words[-1] in PACKAGE_SUFFIXES and ref_words == words[:-1])
        or (words[0] in PACKAGE_PREFIXES and ref_words == words[1:])
    ):
        return None
    return ref_words == words


#: #2777: a parenthesised aside of an inventory label (``Krita (git bd6e8d0)``): a build note, not the product.
_ASIDE = re.compile(r"\([^()]*\)")

#: #5321: words of an inventory label that make it a software row built for an OS, never the OS itself
#: (``Windows Software Development Kit - Windows 10.0.19041``, ``Windows App Runtime``).
OS_COMPONENT_WORDS: frozenset[str] = frozenset(
    {"development", "kit", "kits", "redistributable", "runtime", "sdk", "sdks", "symbols", "wdk"}
)


@lru_cache(maxsize=65536)
def is_os_reference(product: str) -> bool:
    """Whether reference *product* names one operating system release (``windows 10``, ``macos sonoma``, #5321).

    An OS family word followed by more words, after an optional vendor word: a bare family
    (``windows``, :func:`is_family_word`) is handled by its own rules and answers False.
    #6118: memoised (pure): the version recheck reached it once per product and reference pair.
    """
    return systems.opens_with_system(" ".join(_TOKEN.findall(_needle(str(product or "")))))


@lru_cache(maxsize=65536)
def is_operating_system(product: str | None) -> bool:
    """Whether *product* names an operating system, one release of it or the family (``Windows``)."""
    family = software_family(str(product or ""))
    return bool(family) and (is_family_word(family) or is_os_reference(family))


def contains_name(p: str, r: str) -> bool:
    """*p* as a whole word of *r* (:func:`contains_word`); an OS release never closed by a dotted version (#5321).

    An OS reference (:func:`is_os_reference`) ending with a number does not match where *r* continues
    that number with ``.digit``: ``windows 10`` is not a word of ``windows 10.0.19041`` (Windows 11 also
    reports ``10.0.x``, and an SDK carries that build in its title), while ``windows 10 22h2`` and
    ``windows 10`` alone still hold it. A product reference keeps the plain rule: ``Google Chrome 120``
    names ``Google Chrome 120.0.1``.
    """
    if p == r:
        return True
    if not p or not p[-1].isdigit() or not is_os_reference(p):
        return contains_word(p, r)
    size, start = len(p), r.find(p)
    while start != -1:
        end = start + size
        dotted = end + 1 < len(r) and r[end] == "." and r[end + 1].isdigit()
        if (start == 0 or not _word_char(r[start - 1])) and (end == len(r) or not _word_char(r[end])) and not dotted:
            return True
        start = r.find(p, start + 1)
    return False


def label_names_word(word: str, label: str) -> bool:
    """Whether inventory *label* names product *word* outside an aside or a package path (#2777).

    ``Krita (git bd6e8d0)`` runs Krita, built from git: ``Git`` is only in its parenthesised aside.
    ``@npmcli/git`` is an npm package of that path: ``Git`` names it only by the whole label.
    A CPE label answers True (its product part is read by the whole-word rule).
    #5321: a name ending with a number is never closed by a dotted version of the label
    (:func:`contains_name`), and an OS reference (:func:`is_os_reference`) never names a software
    row built for that OS (:data:`OS_COMPONENT_WORDS`: an SDK, a runtime, a redistributable): the
    OS is read from the device's OS family and build, or from an OS product row.
    """
    text = str(label or "").strip().lower()
    if text.startswith("cpe:"):
        return True
    bare = " ".join(_ASIDE.sub(" ", text).split())
    if "/" in bare or bare.startswith("@"):
        return _needle(word) == bare
    if not bare:
        return False
    needle = _needle(word)
    if needle != bare and is_os_reference(needle):
        component = OS_COMPONENT_WORDS.intersection(_TOKEN.findall(bare))
        # ``Windows App Runtime`` names ``Windows App Runtime 1.4``: the reference carries the word itself.
        if component - set(_TOKEN.findall(needle)):
            return False
    return contains_name(needle, bare.replace("_", " "))


def tail_word_only(product: str, ref: str) -> bool:
    """Whether *product* is one generic word that only closes a vendor-qualified name *ref* (#2679 reopened).

    ``Gateway`` closes ``Panabit Smart Application Gateway`` and ``JetBrains Gateway``: a generic last
    word (:data:`GENERIC_PRODUCT_WORDS`) of a name of two words or more names a kind of thing, never
    the product. A CPE reference is read by its product part.
    """
    text = str(ref or "").strip()
    if text.lower().startswith("cpe:"):
        text = _haystack(text)
    word = _TOKEN.findall(_needle(str(product or "")))
    words = [w for w in _name_words(text)[0] if not w.isdigit()]
    return (
        len(word) == 1
        and word[0] in GENERIC_PRODUCT_WORDS
        and len(words) >= 2
        and words[-1] == word[0]
        and words[0] != word[0]
    )


def tail_refs(software: Iterable[str]) -> frozenset[str]:
    """The one-word references of *software* that only close a longer reference of the list (#2679 reopened).

    ``Gateway`` beside ``Panabit Smart Application Gateway`` is the generic last word OpenCTI keeps as
    a second Software name: it reaches nothing on its own (``JetBrains Gateway``, a ``Gateway`` app).
    """
    # #4409 sixth reopen: linear, never a pair scan: a CVE OpenCTI relates to a thousand Software read
    # 2 million pairs per resolve (seconds), and the prefetch resolves a row up to three times.
    refs = [str(r) for r in software if str(r or "").strip()]
    words_of: dict[str, str] = {}
    for ref in refs:
        word = _TOKEN.findall(_needle(ref))
        if len(word) == 1 and word[0] in GENERIC_PRODUCT_WORDS:
            words_of[ref] = word[0]
    if not words_of:
        return frozenset()
    closers: dict[str, set[str]] = {}
    for other in dict.fromkeys(refs):
        text = other.strip()
        if text.lower().startswith("cpe:"):
            text = _haystack(text)
        words = [w for w in _name_words(text)[0] if not w.isdigit()]
        if len(words) >= 2 and words[0] != words[-1]:
            closers.setdefault(words[-1], set()).add(other)
    # The same answer as a scan of every pair with :func:`tail_word_only`: another reference closes it.
    return frozenset(ref for ref, word in words_of.items() if closers.get(word, set()) - {ref})


def product_matches(product: str, ref: str, *, family_exact: bool = True, ref_exact: bool = True) -> bool:
    """An installed *product* named by a software reference *ref* (a name, or a CPE's product part).

    The same rule as the gate's software match: equal, or *product* as a whole
    word of *ref* (``Nginx`` in ``nginx_plus``, never ``win`` in ``windows``).
    A bare OS or vendor family (:data:`FAMILY_WORDS`) matches only itself (#2628):
    a device whose OS family is ``Windows`` never runs ``Windows Server 2019`` by that word.
    *family_exact* False lets a family reference name a product of that family (a CVE
    naming only ``Windows`` reaches ``Windows 11``): a family-only match, never proven.
    A compound package name or long title *ref* names *product* only by its full name
    (:func:`reference_names`, #2711); *ref_exact* False skips that rule when *ref* is an
    inventory label and *product* the reference (the reverse direction of a match).
    A URL or host name label (:func:`is_url_like`, a web-app shortcut such as
    ``tenant-my.sharepoint.com-1A2B``) matches only itself (#2679): ``SharePoint`` is a
    word of it, yet the device runs no SharePoint.
    A generic product word (:data:`GENERIC_PRODUCT_WORDS`) matches only itself whatever
    *family_exact* says, and a CPE whose product is one names only a label that also
    names its vendor (#2685).
    """
    p, r = _needle(str(product or "")), _haystack(str(ref or ""))
    if not p or not r:
        return False
    if p != r and (is_url_like(p) or is_url_like(r)):
        return False
    generic = _generic_cpe(str(ref or ""))
    if generic is not None:
        vendor, word = generic
        return contains_word(vendor, p) and contains_word(word, p)
    if ref_exact:
        named = reference_names(str(product or ""), str(ref or ""))
        if named is not None:
            return named
    else:
        named = label_names(str(product or ""), str(ref or ""))
        if named is not None:
            return named
        if p != r and not label_names_word(p, str(ref or "")):
            return False
    if p in GENERIC_PRODUCT_WORDS:
        return p == r
    if family_exact and p in FAMILY_WORDS and p != r:
        return False
    return contains_word(p, r)


@lru_cache(maxsize=4096)
def device_platform(os_family: str) -> str | None:
    """The platform a device's reported *os_family* names, else ``None`` (#2680).

    The import's strings as they come (``Windows``, ``Windows NT``, ``Mac OS X``,
    ``Darwin``, ``macOS Sonoma``) are read to one of the platform names
    :func:`~app.services.ctem.assets.fixed_version.platform_of_software` answers.
    """
    return systems.reported(os_family)


@lru_cache(maxsize=65536)
def _platform_of_ref(ref: str) -> str | None:
    """The platform software *ref* is built for, kept (#7318): each device asked it again for each version."""
    text = str(ref or "")
    cpe = text if text.strip().lower().startswith("cpe:") else ""
    return ctem_fixed_version.platform_of_software("" if cpe else text, None, cpe or None)


def platform_compatible(ref: str, os_family: str) -> bool:
    """Whether software *ref* can run on a device of *os_family* (#2628).

    A reference built for one platform (the CPE ``target_sw``, else one OS named in
    its name: ``Office for Windows``, ``Windows Server``) never matches a device that
    reports another OS family (macOS, Linux). Unknown on either side: compatible.
    """
    if not os_family:
        return True
    built_for = _platform_of_ref(ref)
    device = device_platform(os_family)
    return not built_for or not device or built_for == device


def family_reach_allowed(ref: str, os_family: str, *, repository: bool = False, labels: Iterable[str] = ()) -> bool:
    """Whether a bare family reference *ref* (``Windows``) may reach an asset (#2680).

    A family names no product: it reaches only a device whose reported OS family is
    known and of that family. Never a code repository (a ``windows`` crate or npm
    package in its SBOM is not the OS), never a device of another OS family. A device
    that reports no OS family is of that family only when one of its own *labels*
    names a product of it (``Microsoft Windows 11``), never by a bare family label.
    """
    if repository:
        return False
    family = _platform_of_ref(ref)
    if not family:
        return False
    device = device_platform(os_family)
    if device:
        return device == family
    return any(not is_family_word(label) and _platform_of_ref(label) == family for label in labels)


def _cpe_part(ref: str) -> str:
    """The part letter of a CPE 2.3 *ref* (``a``, ``o``, ``h``), else ``""`` (#5890)."""
    parts = str(ref or "").strip().lower().split(":")
    return parts[2] if len(parts) > 2 and parts[0] == "cpe" and parts[1] == "2.3" else ""


#: #5890: the dotted suffixes that close a package's own name (``Express.js``, ``Vue.js``).
_PACKAGE_SUFFIXES: frozenset[str] = frozenset({"js", "jl", "net", "py", "rs"})


def os_only_refs(software: Iterable[str]) -> bool:
    """Whether *software* names an operating system and no application (#5890).

    A CVE whose CPEs are all of part ``o`` (``cpe:2.3:o:microsoft:windows_11``) is a flaw of an OS
    component (``HTTP.sys``): a code repository runs no operating system, so no name of its list
    reaches one.
    """
    parts = {_cpe_part(ref) for ref in software}
    return "o" in parts and "a" not in parts


def repository_reach_allowed(ref: str, label: str) -> bool:
    """Whether software *ref* may reach a code repository through its SBOM *label* (#5890).

    A reference built for an OS platform (an OS CPE, a target platform, an OS named in its name)
    never does, unless it is one joined package name (``react-native-android``). A one-word SBOM
    package names a dotted reference only before an ecosystem suffix (``express`` for
    ``Express.js``): ``http`` is not ``HTTP.sys``. A multi-word title keeps the rules of #2711.
    """
    text = str(ref or "").strip()
    if text.lower().startswith("cpe:"):
        return _cpe_part(text) != "o" and not _platform_of_ref(text)
    words, compound = _name_words(text)
    if compound:
        return True
    if _platform_of_ref(text):
        return False
    named = _name_words(str(label or ""))[0]
    if len(named) != 1 or len(words) < 2:
        return True
    if len(_name_tokens(text)) > 1:
        # A multi-word title keeps the whole-word and long-title rules of #2711 and #2780.
        return True
    # A dotted name (``HTTP.sys``): only an ecosystem suffix (``Express.js``) leaves the package its name.
    return len(words) == 2 and words[0] == named[0] and words[1] in _PACKAGE_SUFFIXES


def one_word_in_title(label: str, ref: str) -> bool:
    """Whether a one-word *label* only names one word of a multi-word title *ref* (#2780).

    ``analytics`` (an npm package) is a word of ``Citrix Analytics``, ``react`` of ``React Server
    Components``, ``open`` of ``NGINX Open Source``: a one-word label carries no vendor, so it never
    names a vendor-qualified title by one of its words. A CPE, a one-token package name (``nginx_plus``,
    the compound rules of #2711) or a title of one name word (``Safari 0``, its version left out)
    answers False, and so does the product word of a title closed by edition words only (#3198:
    ``nginx`` names ``NGINX Open Source``; ``open`` names nothing, an edition word is no product).
    """
    text = str(ref or "").strip()
    if not text or text.lower().startswith("cpe:") or is_url_like(text):
        return False
    tokens = _name_tokens(text)
    if len(tokens) < 2:
        return False
    words = [w for w in _name_words(text)[0] if not w.isdigit()]
    named = _name_words(str(label or ""))[0]
    if len(named) != 1 or len(words) < 2 or named[0] not in words:
        return False
    product_word = words[0] == named[0] and named[0] not in EDITION_WORDS
    return not (product_word and all(w in EDITION_WORDS for w in words[1:]))


def match_kind(ref: str, label: str) -> str:
    """How software *ref* named the inventory *label* (#2780): ``cpe``, ``vendor_product`` or ``name``.

    ``vendor_product``: the reference's name words, two or more, are the label's or open it after
    nothing but a vendor word (``Citrix Analytics`` names ``Citrix Analytics 2.1``). Any other name
    match is ``name``: one shared word (``analytics`` for ``Citrix Analytics``), a one-word name
    (``Safari 0``), or a reference met after ``for`` (``Office`` in ``Teams Meeting Add-in for
    Microsoft Office``): a possible exposure, never proof.
    ``cpe`` (#4212): the label names both the CPE's vendor and product words
    (:func:`cpe_names_label`); a CPE met by its product word alone (``events`` for Adobe I/O
    Events) is a ``name`` match.
    """
    text = str(ref or "").strip()
    if text.lower().startswith("cpe:"):
        return "cpe" if cpe_names_label(text, label) else "name"
    words = _name_words(text)[0]
    if len(words) < 2 or is_family_word(text):
        return "name"
    label_words = _TOKEN.findall(_name_part(str(label or "")).lower())
    size = len(words)
    for start in (0, 1):
        if tuple(label_words[start : start + size]) == words:
            return "vendor_product"
    return "name"


def names_product(ref: str, label: str) -> bool:
    """Whether *label* carries the product name software *ref* gives, so a version may be compared (#5309).

    A name match opens a case wide; a version verdict (verified below the fix, or proven not affected)
    compares the label's installed version with the reference's range or the CVE's fix, so it needs the
    same product on both sides. *label* carries it when every name word of *ref* is one of its words
    (``Firefox`` in ``Mozilla Firefox``, ``Citrix Analytics`` in ``Citrix Analytics 2.1``), apart from
    a leading word that is a vendor family (``Microsoft Office`` in ``Office 2019``), an ecosystem
    prefix (``python3-requests`` in ``requests``) or a vendor before a product of two words or more
    (``Cisco AnyConnect Secure Mobility Client``). It also carries it when its own words, two or more,
    open *ref*, alone or after one vendor word: the label that opens a long title (``Microsoft Edge`` for
    ``Microsoft Edge (Chromium-based)``, ``Windows 10`` for ``Windows 10 Version 1607``), unless the
    label is a bare vendor or OS family or a generic word (``Microsoft Windows``). A CPE is named as
    :func:`cpe_label_names_product` says (#6075). One shared word never does: ``Automator`` is not
    ``Uncanny Automator``, ``ninja`` not ``invoice ninja``, ``http`` not ``mattn http-server``,
    ``Console`` not ``cpe:2.3:a:veeam:veeam_service_provider_console``.
    """
    text = str(ref or "").strip()
    if not text or not label:
        return False
    if text.lower().startswith("cpe:"):
        return cpe_label_names_product(text, str(label))
    # #5792: the release number is part of an OS product name (``Windows 10`` is not ``Windows 11``),
    # and a label whose OS words follow ``for`` (``Dell Command | Update for Windows 10``) never names the OS.
    family = software_family(text)
    os_ref = is_os_reference(family)
    words = _TOKEN.findall(family) if os_ref else [w for w in _name_words(text)[0] if not w.isdigit()]
    if not words:
        return False
    label_text = label_before_for(str(label)) if os_ref else str(label)
    label_words = set(_TOKEN.findall(label_text.lower()))
    if all(w in label_words for w in words):
        return True
    if _label_names_reference(text, label_text):
        return True
    lead, rest = words[0], words[1:]
    if not rest or not all(w in label_words for w in rest):
        return False
    return lead in FAMILY_WORDS or lead in PACKAGE_PREFIXES or len(rest) >= 2


def cpe_label_names_product(ref: str, label: str) -> bool:
    """Whether *label* carries the product of the CPE *ref*, so a version may be compared (#6075).

    The #4212 rule first (:func:`cpe_names_label`: the label names the vendor and every product word,
    ``Mozilla Firefox`` for ``mozilla:firefox``, ``Veeam Service Provider Console 9.2``). Without the
    vendor, the label still carries the product when it holds every product word but a leading one
    that is the vendor (``Service Provider Console`` for ``veeam:veeam_service_provider_console``,
    two words or more left) or a token of two characters at most (``VirtualBox`` for
    ``oracle:vm_virtualbox``), unless the words left are only generic ones (``Agent``). A product of
    one word is the whole product: a label holding it carries it (``Firefox`` for ``mozilla:firefox``),
    unless that word is generic. One product word of several never does: ``Console`` is not
    ``veeam_service_provider_console``, ``events`` not ``i/o_events``.
    """
    if cpe_names_label(ref, label):
        return True
    parsed = cpe_vendor_product(ref)
    if parsed is None:
        return False
    vendor, product = parsed
    product_words = _TOKEN.findall(product)
    label_words = set(_TOKEN.findall(str(label or "").lower()))
    if len(product_words) == 1:
        word = product_words[0]
        return word in label_words and word not in GENERIC_PRODUCT_WORDS
    if not product_words:
        return False
    lead, rest = product_words[0], product_words[1:]
    if not all(w in label_words for w in rest) or all(w in GENERIC_PRODUCT_WORDS for w in rest):
        return False
    vendor_words = set(_TOKEN.findall(vendor))
    return (lead in vendor_words and len(rest) >= 2) or len(lead) <= 2


def _product_words(name: str) -> tuple[str, ...]:
    """The words of the product *name* gives, its version, its asides and numbers left out; those of a CPE's product."""
    parsed = cpe_vendor_product(name)
    words = _TOKEN.findall(parsed[1]) if parsed else _name_words(_ASIDE.sub(" ", name))[0]
    return tuple(w for w in words if not w.isdigit())


@lru_cache(maxsize=65536)
def another_product(ref: str, label: str) -> bool:
    """Whether *label* carries the product *ref* names and goes on with other product words (#7547).

    ``Microsoft Edge Game Assist`` for ``Microsoft Edge``: it keeps the name match, and a version of it is compared
    with the product's fix only when a source names it (:class:`NamedProducts`). A joined package name keeps the rule
    of :func:`label_names`, and an operating system its own: ``Windows Server 2019 Datacenter`` is that system.
    """
    if is_operating_system(ref) or _name_words(label)[1] or not names_product(ref, label):
        return False
    return bool(longer_products.words_after(_product_words(ref), _product_text(label)))


def _product_text(label: str) -> str:
    parsed = cpe_vendor_product(label)
    return parsed[1] if parsed else label


class NamedProducts:
    """The products the sources of a flaw name, asked of the labels that are another product than its reference (#7547)."""

    def __init__(self, names: Iterable[str]) -> None:
        self._names = names
        self._words: list[tuple[str, ...]] | None = None
        self._held: dict[str, bool] = {}

    def __contains__(self, label: str) -> bool:
        held = self._held.get(label)
        if held is None:
            if self._words is None:
                # A flaw lists one product in many versions: its words are read once.
                self._words = list(dict.fromkeys(_product_words(name) for name in self._names if name))
            text = _product_text(label)
            held = self._held[label] = any(longer_products.is_whole_name(words, text) for words in self._words)
        return held


_FOR_PHRASE = re.compile(r"\s+for\s+")


def label_before_for(label: str) -> str:
    """*label* cut before its first ``for`` (#5792): ``Dell Command | Update`` of ``Dell Command | Update for Windows 10``.

    The words after ``for`` name the platform a third-party product is built for, never the product itself.
    """
    return _FOR_PHRASE.split(str(label or ""), maxsplit=1)[0]


def _label_names_reference(ref: str, label: str) -> bool:
    """Whether *label*'s own words, two or more, open *ref* (#5309 review).

    The label keeps its version, as in :func:`reference_names`: ``Windows Server 2022`` never opens
    ``Windows Server 2019 Standard Edition``, and ``Windows 10`` is two words, never a lone word.
    The words open the reference, alone or after one vendor word, as :func:`reference_names`
    opens a long title: ``Microsoft Office`` met after ``for`` in
    ``Teams Meeting Add-in for Microsoft Office`` never does, nor a vendor or OS family label
    (``Microsoft Windows``) or a generic word (``Client 2``).
    """
    ref_words = tuple(_TOKEN.findall(_name_part(ref).lower()))
    candidate = tuple(_TOKEN.findall(_name_part(label).lower()))
    size = len(candidate)
    if size < 2 or all(w.isdigit() for w in candidate):
        return False
    if " ".join(candidate) in FAMILY_WORDS:
        return False
    bare = " ".join(w for w in candidate if not w.isdigit())
    if bare in GENERIC_PRODUCT_WORDS or (bare in FAMILY_WORDS and len(bare.split()) >= 2):
        return False
    return ref_words[:size] == candidate or ref_words[1 : 1 + size] == candidate


class _SameName(NamedTuple):
    """#7318: the values of one name, versions left out, by position."""

    #: Package names and long titles (:func:`_named_whole`).
    whole: list[int]
    short: list[int]
    #: CPEs and host names: never named by their name words alone.
    other: list[int]


class _ValueNames:
    """#7318: the values of a :class:`ProductIndex` by what a match reads of them, so versions cost no comparison."""

    def __init__(self, values: list[str]) -> None:
        #: The values with no ``[a-z0-9]`` word, and the generic CPEs whose product part reads as nothing or a host.
        self.unworded: list[int] = []
        self.by_name: dict[tuple[str, ...], _SameName] = {}
        #: Every word of the CPEs alone: the index's own words are those of their product part.
        self.cpe_tokens: dict[str, list[int]] = {}
        #: (vendor, product) of a generic CPE -> the values naming both (:meth:`ProductIndex._holding_generic`).
        self.generic_holders: dict[tuple[str, str], frozenset[int]] = {}
        self._runs: dict[tuple[str, ...], list[int]] = {}
        #: First word -> the lengths of the values it opens.
        self._lengths: dict[str, set[int]] = {}
        #: Generic product word -> vendor -> the CPEs of that product.
        self._generic: dict[str, dict[str, list[int]]] = {}
        for i, value in enumerate(values):
            needle = _needle(value)
            words = tuple(_TOKEN.findall(needle))
            if not words:
                self.unworded.append(i)
                continue
            self._runs.setdefault(words, []).append(i)
            self._lengths.setdefault(words[0], set()).add(len(words))
            cpe = needle.startswith("cpe:")
            if cpe:
                for word in set(words):
                    self.cpe_tokens.setdefault(word, []).append(i)
            generic = _generic_cpe(value)
            if generic is not None:
                part = _haystack(value)
                if part and not is_url_like(part):
                    self._generic.setdefault(generic[1], {}).setdefault(generic[0], []).append(i)
                else:
                    self.unworded.append(i)
            name = _name_words(value)[0]
            if name:
                same = self.by_name.setdefault(name, _SameName([], [], []))
                if cpe or is_url_like(needle):
                    same.other.append(i)
                else:
                    (same.whole if _named_whole(value) else same.short).append(i)

    def in_run(self, words: list[str]) -> Iterator[int]:
        """The values whose words are consecutive *words*."""
        for start, word in enumerate(words):
            for size in self._lengths.get(word, ()):
                if start + size <= len(words):
                    yield from self._runs.get(tuple(words[start : start + size]), ())

    def generic_named(self, needle: str, words: list[str]) -> Iterator[int]:
        """The generic CPEs whose vendor and product are both words of *needle*."""
        for product in self._generic.keys() & set(words):
            if contains_word(product, needle):
                for vendor, held in self._generic[product].items():
                    if contains_word(vendor, needle):
                        yield from held


class ProductIndex:
    """Software names matched against references in either direction, by token (#2032).

    :meth:`matching` answers the values *v* for which ``product_matches(v, ref)``
    or ``product_matches(ref, v)`` holds, as a scan of every value would, but
    reads only the values that share a word with *ref*: a whole-word match
    keeps every ``[a-z0-9]`` token of the needle a token of the haystack.
    """

    def __init__(self, values: Iterable[Any], *, values_are_refs: bool = False) -> None:
        """*values_are_refs* True: the values are software references and :meth:`matching` reads
        inventory products, so a family value (``Windows``) may name a product of it (#2628)."""
        self.values: list[str] = list(dict.fromkeys(str(v) for v in values if str(v or "").strip()))
        self._values_are_refs = values_are_refs
        self._by_token: dict[str, list[int]] = {}
        #: #7318: the words of the package names and long titles alone (:func:`_named_whole`), for :meth:`sharing`.
        self._by_title_token: dict[str, list[int]] = {}
        #: The titles holding every word of a name, kept: the versions of one product ask for the same ones.
        self._titles: dict[frozenset[str], list[int]] = {}
        self._untokened: list[int] = []
        self._by_text: dict[str, list[int]] = {}
        #: #7318: what :meth:`matching` reads, built at its first call (:meth:`sharing` alone needs none of it).
        self._names: _ValueNames | None = None
        for i, value in enumerate(self.values):
            self._by_text.setdefault(_key(value), []).append(i)
            # #2685: a generic CPE matches a label by its vendor, whatever word the label starts with.
            if _generic_cpe(value) is not None or not _TOKEN.search(_needle(value)):
                self._untokened.append(i)
            tokens = set(_TOKEN.findall(_haystack(value)))
            for token in tokens:
                self._by_token.setdefault(token, []).append(i)
            if _named_whole(value):
                for token in tokens:
                    self._by_title_token.setdefault(token, []).append(i)

    @staticmethod
    def _holding_all(postings: dict[str, list[int]], words: frozenset[str]) -> set[int]:
        """The values holding every one of *words*, rarest word first; none for no word."""
        lists = sorted((postings.get(word, ()) for word in words), key=len)
        found = set(lists[0]) if lists else set()
        for posting in lists[1:]:
            if not found:
                break
            found.intersection_update(posting)
        return found

    def sharing(self, text: Any) -> Iterator[str]:
        """#4409 sixth reopen: the values that may be named by *text*, the untokened ones and the generic CPEs.

        Each once, read as they are asked for: a caller stops at the first match. *text* is the product side
        of the match (``product_matches(text, value)``, the gate's ``_product_matches(text, value)``): the
        posting lists of its words are intersected, rarest first, so a word the whole list shares
        (``windows``, ``tool``) brings no value back alone.
        #7318: *text* is a whole word of the value, its version included, so every word of *text* is one
        of the value's: ``OpenSSL 1.0.2`` reads no other version of OpenSSL. Only a package name or a long
        title (:func:`_named_whole`) is named with the versions left out: those are read on the name words.
        A CPE names only itself this way: the value written as *text* is always read.
        """
        text = str(text or "")
        if not text.strip():
            return
        found = self._holding_all(self._by_token, frozenset(_TOKEN.findall(_needle(text))))
        found.update(self._untokened, self._by_text.get(_key(text), ()))
        for i in sorted(found):
            yield self.values[i]
        if not self._by_title_token:
            return
        name = frozenset(_name_words(text)[0])
        titles = self._titles.get(name)
        if titles is None:
            titles = self._titles[name] = sorted(self._holding_all(self._by_title_token, name))
        for i in titles:
            if i not in found:
                yield self.values[i]

    def matching(self, ref: Any) -> list[str]:
        """The values matching *ref* in either direction, in insertion order."""
        text = str(ref or "")
        if not text.strip():
            return []
        sure, possible = self._candidates(text)
        return [self.values[i] for i in sorted(sure | possible) if i in sure or self._match(self.values[i], text)]

    def _candidates(self, text: str) -> tuple[set[int], set[int]]:
        """#7318: ``(sure, possible)``: the values *text* matches whatever its version, and those left to compare.

        Every other value is ruled out by its words, so the thousands of versions of one product are not each
        compared with every value sharing its first word (``Microsoft``). A value matches *text* only when:

        - its words are a run of the words of *text*, or it holds every word of *text*, version included;
        - or both have the same name words, versions left out, and one is a package name or a long title
          (:func:`_named_whole`): sure, unless one is a CPE or a host name;
        - or one is a CPE of a generic product (``trueconf:client``) and the other holds its vendor and product: sure.
        """
        needle = _needle(text)
        words = _TOKEN.findall(needle)
        if not words:
            return set(), set(range(len(self.values)))
        if self._names is None:
            self._names = _ValueNames(self.values)
        names = self._names
        haystack = _haystack(text)
        possible = self._holding_all(self._by_token, frozenset(words))
        possible.update(names.unworded, names.in_run(_TOKEN.findall(haystack)))
        sure: set[int] = set()
        host = is_url_like(needle)
        if not host:
            sure.update(names.generic_named(needle, words))
        generic = _generic_cpe(text)
        if generic is not None and haystack and not is_url_like(haystack):
            sure.update(self._holding_generic(names, generic))
        same = names.by_name.get(_name_words(text)[0])
        if same is not None:
            named = same.whole + same.short if _named_whole(text) else same.whole
            (possible if host or needle.startswith("cpe:") else sure).update(named)
            possible.update(same.other)
        return sure, possible - sure

    def _holding_generic(self, names: _ValueNames, generic: tuple[str, str]) -> frozenset[int]:
        """#7318: the values naming the vendor and the product of a *generic* CPE, kept: its versions ask for the same."""
        held = names.generic_holders.get(generic)
        if held is None:
            vendor, product = generic
            words = frozenset(_TOKEN.findall(f"{vendor} {product}"))
            found = self._holding_all(self._by_token, words) | self._holding_all(names.cpe_tokens, words)
            held = names.generic_holders[generic] = frozenset(
                i
                for i in found
                if contains_word(vendor, needle := _needle(self.values[i]))
                and contains_word(product, needle)
                and not is_url_like(needle)
            )
        return held

    def _match(self, value: str, text: str) -> bool:
        # #2711: the reference is always the haystack the compound rule reads, never the label.
        # #2628: an inventory label that is a bare family (a device's ``Windows``) names only itself; a family
        # reference (a CVE naming only ``Windows``) may name a product of it.
        if self._values_are_refs:
            return product_matches(value, text, family_exact=False, ref_exact=False) or product_matches(text, value)
        return product_matches(value, text) or product_matches(text, value, family_exact=False, ref_exact=False)

    def any_match(self, ref: Any) -> bool:
        """Whether one value matches *ref* in either direction."""
        text = str(ref or "")
        if not text.strip():
            return False
        sure, possible = self._candidates(text)
        return bool(sure) or any(self._match(self.values[i], text) for i in possible)


@dataclass(frozen=True)
class Link:
    """One link of a record or a group to a primary asset."""

    primary_asset_key: str
    source: str
    roles: tuple[str, ...] = ()
    via: str = ""


class Membership(NamedTuple):
    """What says which asset groups a record belongs to (``profile.groups_of``)."""

    name: str
    group: str
    category: str
    tags: tuple[str, ...]


@dataclass
class Reacher:
    """An inventory asset that reaches at least one primary asset, with what it runs."""

    name: str
    #: #6614: the names, external ids and hostnames of every record of the merged asset, not only the linked one.
    keys: set[str] = field(default_factory=set)
    #: #6614: its external ids, device ids, serials and MACs: they tell it from another asset of the same name
    #: (:meth:`PrimaryAssetIndex.named`), and never reach it on their own.
    identifiers: set[str] = field(default_factory=set)
    #: product key -> product label (installed software, the asset's own list, the OS family).
    products: dict[str, str] = field(default_factory=dict)
    #: #2628: the OS family the device reports (empty: unknown); software built for another never matches it.
    os_family: str = ""
    #: #2628: the product labels an installed software row reports with a version (a running version known).
    versioned: set[str] = field(default_factory=set)
    #: #2711 reopened: label -> the versions its installed rows report, so a hop is verified only when one
    #: of them is the version or in the range the reference names. A label absent here has no version read.
    versions: dict[str, set[str]] = field(default_factory=dict)
    #: #4282: the full OS builds the device reports (``10.0.17763.9000``: Intune ``osVersion``, an endpoint's
    #: ``os_build``), so a bare family reference (``Windows``) is compared with the CVE's fix of its release line.
    os_builds: set[str] = field(default_factory=set)
    #: #5700: CVE id (upper case) -> the running versions an endpoint source's open vulnerability finding on this
    #: asset recorded (Defender ``installed_version``): a version below the CVE's fix verifies the hop.
    cve_versions: dict[str, set[str]] = field(default_factory=dict)
    #: #2680 / #2685: a code repository record: a bare family reference never reaches it, and its
    #: SBOM dependencies never run a bare generic word (``client``).
    repository: bool = False
    #: #7389: the level the merged asset states, never a derived one (``unknown``: none), and what says which groups
    #: give it one when it states none.
    stated: str = "unknown"
    memberships: set[Membership] = field(default_factory=set)
    #: (link, through kind ``asset`` or ``asset_group``, through name)
    links: list[tuple[Link, str, str]] = field(default_factory=list)

    @property
    def ended(self) -> bool:
        """#7561: whether every record of the asset is marked retired, archived or decommissioned."""
        return bool(self.memberships) and all(lifecycle.marks(m.tags) for m in self.memberships)

    def digest(self) -> bytes:
        """#4152, #6299: a digest of what the asset holds, in no read order."""
        row = (
            self.name,
            sorted(self.keys),
            sorted(self.identifiers),
            sorted(self.products.items()),
            self.os_family,
            sorted(self.versioned),
            sorted((label, sorted(found)) for label, found in self.versions.items()),
            sorted(self.os_builds),
            sorted((cve, sorted(found)) for cve, found in self.cve_versions.items()),
            self.repository,
            self.stated,
            sorted(self.memberships),
            sorted(
                (link.primary_asset_key, link.source, link.roles, link.via, kind, through)
                for link, kind, through in self.links
            ),
        )
        return hashlib.blake2b(repr(row).encode(), digest_size=16).digest()


@dataclass(frozen=True)
class Namesake:
    """#6614: an inventory asset out of the index's reachers that holds a name of one of them."""

    name: str
    keys: frozenset[str]
    identifiers: frozenset[str] = frozenset()
    #: Whether it reaches a primary asset the index was not read for (an index narrowed to one primary asset).
    linked: bool = False

    def digest(self) -> bytes:
        """A digest of what the namesake holds, in no read order, never equal to a :meth:`Reacher.digest`."""
        row = ("namesake", self.name, sorted(self.keys), sorted(self.identifiers), self.linked)
        return hashlib.blake2b(repr(row).encode(), digest_size=16).digest()


@dataclass(frozen=True)
class SharedName:
    """#6614: a name several assets hold that lends the link of none (:meth:`PrimaryAssetIndex.named`)."""

    assets: int
    primary_asset_keys: tuple[str, ...]


#: #6299: the references (or case members) one index keeps the matching of, per cache: an unchanged index is shared
#: for as long as a reader holds it, so its caches start again past this instead of growing with every CVE read.
INDEX_CACHE_MAX = 20_000


def keep_in_index_cache[K, V](cache: dict[K, V], key: K, value: V) -> None:
    """#6299: *value* kept under *key*, *cache* emptied first when it holds :data:`INDEX_CACHE_MAX` entries."""
    if len(cache) >= INDEX_CACHE_MAX:
        cache.clear()
    cache[key] = value


@dataclass
class PrimaryAssetIndex:
    """The assets that reach a primary asset, read once per organization.

    Read-only once :func:`load_index` answered it (#6299): an unchanged index, and each unchanged
    :class:`Reacher`, is the same object for every reader of the process.
    """

    loaded: bool = False
    reachers: list[Reacher] = field(default_factory=list)
    #: #6614: the assets that reach nothing and share a name with a reacher: such a name lends no link by itself.
    namesakes: list[Namesake] = field(default_factory=list)
    truncated: bool = False
    #: #6247: why the index could not be read (a statement timeout, a session that did not open), else
    #: None. An unread index reaches nothing, and the case list says so instead of a silent empty reach.
    unread: str | None = None
    _cache: dict[str, frozenset[int]] = field(default_factory=dict, repr=False)
    _labels: tuple[ProductIndex, dict[str, set[int]]] | None = field(default=None, repr=False)
    _label_cache: dict[str, frozenset[str]] = field(default_factory=dict, repr=False)
    #: #4409 fifth reopen: subject key -> indexes of the reachers holding it, built once (the reachers are set once).
    _by_key: dict[str, list[int]] | None = field(default=None, repr=False)
    _all_keys: frozenset[str] | None = field(default=None, repr=False)
    #: #7561: :meth:`ended`, built once.
    _ended: frozenset[int] | None = field(default=None, repr=False)
    #: #6614: :meth:`_shared`, built once.
    _shared_holders: tuple[dict[str, tuple[int, ...]], dict[str, tuple[int, ...]]] | None = field(
        default=None, repr=False
    )
    #: #4152: (profile names, software, asset keys) -> what a case member reaches, kept with the index so a
    #: view build that reads an unchanged index answers its members from the last build's matching.
    member_reach: dict[Any, tuple[tuple[str, ...], tuple[str, ...]]] = field(default_factory=dict, repr=False)
    #: #6299: :meth:`fingerprint`, computed once.
    _fingerprint: str | None = field(default=None, repr=False, compare=False)

    def fingerprint(self) -> str:
        """#4152: a digest of what the index holds, in no read order, so two reads of unchanged links,
        records and installed software answer the same one (the matching caches stay valid across them)."""
        if self._fingerprint is None:
            self._fingerprint = self._digest_of([r.digest() for r in self.reachers])
        return self._fingerprint

    def _digest_of(self, rows: list[bytes]) -> str:
        """:meth:`fingerprint` of the reachers whose :meth:`Reacher.digest` are *rows*, and of the namesakes."""
        digest = hashlib.blake2b(repr((self.loaded, self.truncated)).encode(), digest_size=16)
        for row in sorted([*rows, *(n.digest() for n in self.namesakes)]):
            digest.update(row)
        return digest.hexdigest()

    def share_reachers(self, organization_id: uuid.UUID) -> None:
        """#6299: each reacher replaced by the equal one another index of *organization_id* holds, when there is one."""
        rows = [r.digest() for r in self.reachers]
        self.reachers = [
            _SHARED_REACHERS.setdefault((organization_id, row), r) for row, r in zip(rows, self.reachers, strict=True)
        ]
        self._fingerprint = self._digest_of(rows)

    def all_keys(self) -> frozenset[str]:
        """#4409 fifth reopen: every key of every reacher, built once: the resolve read the union per signal."""
        if self._all_keys is None:
            self._all_keys = frozenset(k for r in self.reachers for k in r.keys)
        return self._all_keys

    def ended(self) -> frozenset[int]:
        """#7561: the indexes of the reachers whose life ended: what they run reaches nothing for another asset."""
        if self._ended is None:
            self._ended = frozenset(i for i, r in enumerate(self.reachers) if r.ended)
        return self._ended

    def _holding(self, keys: set[str]) -> set[int]:
        """#4409 fifth reopen: the indexes of the reachers holding one of *keys*."""
        if not keys:
            return set()
        if self._by_key is None:
            by_key: dict[str, list[int]] = {}
            for i, r in enumerate(self.reachers):
                for k in r.keys:
                    by_key.setdefault(k, []).append(i)
            self._by_key = by_key
        return {i for k in keys for i in self._by_key.get(k, ())}

    def _shared(self) -> tuple[dict[str, tuple[int, ...]], dict[str, tuple[int, ...]]]:
        """#6614: ``(shared, marks)``, built once: the keys several assets hold, and who holds each key or identifier
        of the assets that share one. An asset is its position, the reachers first, then the namesakes."""
        if self._shared_holders is None:
            assets: list[Reacher | Namesake] = [*self.reachers, *self.namesakes]
            by_key: dict[str, list[int]] = {}
            for i, asset in enumerate(assets):
                for k in asset.keys:
                    by_key.setdefault(k, []).append(i)
            shared = {k: tuple(held) for k, held in by_key.items() if len(held) > 1}
            sharing = {i for held in shared.values() for i in held}
            marks: dict[str, list[int]] = {}
            for i, asset in enumerate(assets if sharing else []):
                for k in {*asset.keys, *asset.identifiers}:
                    marks.setdefault(k, []).append(i)
            self._shared_holders = (shared, {k: tuple(h) for k, h in marks.items() if sharing.intersection(h)})
        return self._shared_holders

    def named(self, keys: Iterable[str] | None) -> tuple[frozenset[int], dict[str, SharedName]]:
        """The reachers *keys* name, by index, and the shared names that name none of theirs (#6614, pure).

        A key one asset holds names it. A key several assets hold is ambiguous: it names the one the other keys
        name with certainty (the one rule of the host join, #6596: ``ambiguous_names.settle_ambiguous``), and
        when they single out none it names its holders only if every one of them reaches a primary asset.
        """
        wanted = {k for k in keys or () if k}
        holding = self._holding(wanted)
        shared, marks = self._shared() if holding else ({}, {})
        contested = wanted & shared.keys()
        if not contested:
            return frozenset(holding), {}

        sure = {k: (str(marks[k][0]), k) for k in wanted if len(marks.get(k, ())) == 1}
        own = {int(asset) for asset, _ in sure.values()}
        settled = ambiguous_names.settle_ambiguous(
            sorted(wanted), sure, {k: [(str(i), k) for i in shared[k]] for k in contested}
        )
        linked = len(self.reachers)
        named = {i for i in holding if (wanted - contested) & self.reachers[i].keys}
        for k in contested:
            hits = {int(settled[k][0])} if k in settled else own.intersection(shared[k])
            if not hits and all(i < linked or self.namesakes[i - linked].linked for i in shared[k]):
                hits = set(shared[k])
            named |= {i for i in hits if i < linked}
        lent: dict[str, SharedName] = {}
        for k in sorted(contested):
            left_out = [i for i in shared[k] if i < linked]
            if left_out and not named.intersection(left_out):
                keys_of = {link.primary_asset_key for i in left_out for link, _, _ in self.reachers[i].links}
                lent[k] = SharedName(len(shared[k]), tuple(sorted(keys_of)))
        return frozenset(named), lent

    def _running(self, ref: str, *, titles_by_word: bool = True) -> frozenset[int]:
        """Indexes of the reachers running software *ref*, cached per reference.

        *titles_by_word* False (#3198, the threat path): a one-word label met only as one word of a
        multi-word title (:func:`one_word_in_title`: ``open`` or ``react`` for ``NGINX Open Source``
        or ``React Server Components``) runs nothing that *ref* names.
        """
        cache_key = ref if titles_by_word else f"\x00strict\x00{ref}"
        hit = self._cache.get(cache_key)
        if hit is None:
            labels = self._labels_of(ref, titles_by_word=titles_by_word)
            holders = self._labels[1] if self._labels else {}
            hit = frozenset(i for label in labels for i in holders[label])
            keep_in_index_cache(self._cache, cache_key, hit)
        return hit

    def _labels_of(self, ref: str, *, titles_by_word: bool = True) -> frozenset[str]:
        """The inventory labels software *ref* names, cached per reference (#2711).

        *titles_by_word* False (#3198) leaves out a one-word label that only names one word of *ref*.
        """
        hit = self._label_cache.get(ref)
        if hit is None:
            if self._labels is None:
                holders: dict[str, set[int]] = {}
                for i, r in enumerate(self.reachers):
                    for label in r.products.values():
                        holders.setdefault(str(label), set()).add(i)
                self._labels = (ProductIndex(holders), holders)
            hit = frozenset(self._labels[0].matching(ref))
            keep_in_index_cache(self._label_cache, ref, hit)
        if titles_by_word:
            return hit
        return frozenset(label for label in hit if not one_word_in_title(label, ref))

    def identity_keys(self, refs: Iterable[str]) -> dict[str, tuple[str, ...]]:
        """Per reference of *refs*, the :func:`identity_keys` of the inventory labels it names (#7466)."""
        found = {ref: identity_keys(ref, self._labels_of(ref)) for ref in refs}
        return {ref: keys for ref, keys in found.items() if keys}

    def _label(self, reacher: Reacher, ref: str, *, titles_by_word: bool = True) -> str:
        """The label *reacher* runs that *ref* names (#2711: the hop says what the asset runs), else ``""``."""
        if not ref:
            return ""
        named = self._labels_of(ref, titles_by_word=titles_by_word)
        return next((str(label) for label in reacher.products.values() if str(label) in named), "")

    def _cited_label(
        self, reacher: Reacher, ref: str, proven: Sequence[str], seen: Iterable[str], *, titles_by_word: bool = True
    ) -> str:
        """#6558: the installed row a hop cites for *ref*, whatever the inventory order, ``""`` when none matches.

        A row that gave the version verdict (*proven*, :func:`proven_rows`) when there is one, else any row *ref*
        names. Among several: one that carries the product (:func:`names_product`), the product itself before a longer
        name of another (:func:`another_product`), then one at a version of *seen* (what the signal or an endpoint finding read, a citation choice, never a proof), then a ``cpe`` or
        ``vendor_product`` match over a ``name`` one, then the inventory order.
        """
        rows = list(proven)
        if not rows:
            named = self._labels_of(ref, titles_by_word=titles_by_word)
            rows = [str(label) for label in reacher.products.values() if str(label) in named]
        if len(rows) < 2:
            return rows[0] if rows else ""
        return min(
            rows,
            key=lambda label: (
                not names_product(ref, label),
                another_product(ref, label),
                not _same_version(reacher.versions.get(label, ()), seen),
                match_kind(ref, label) == "name",
            ),
        )

    def _matching(
        self,
        software: list[str],
        keys: list[str] | None,
        *,
        keys_only: bool = False,
        titles_by_word: bool = True,
    ) -> list[tuple[Reacher, str]]:
        """The reachers *software* or subject *keys* name, each with the software reference it runs.

        A named product is preferred over a bare family reference; a family reference
        reaches only a device of that known OS family, never a repository (#2680).
        With *keys_only* (#2701: the evidence names its assets), only the reachers *keys*
        name are kept; *software* still says which reference each of them runs.
        *titles_by_word* False (#3198): see :meth:`_running`.
        """
        wanted = {k for k in (keys or []) if k}
        tails = tail_refs(software)
        refs = [(ref, is_family_word(ref)) for ref in software if ref and ref not in tails]
        # #6610: the references when each is a bare OS family; beside a product, an unmatched device may run either.
        os_refs = [ref for ref, _is_family in refs] if all(is_family for _ref, is_family in refs) else []
        out: list[tuple[Reacher, str]] = []
        # #4409 fifth reopen: only the reachers a reference runs or a key names can match; the loop read
        # every reacher of the inventory per reference, twice per resolve, seconds a signal on a large one.
        # #6614: a name several assets share names the one the other keys single out, never another's link.
        by_name = self.named(wanted)[0]
        candidates = set(by_name)
        # #5890: a CVE of an OS component reaches no repository by name (an SBOM package is no OS).
        os_only = os_only_refs(software)
        # #4671: the references each reacher runs, in reference order, read once: the loop below asked
        # every reference whether it ran each candidate, a CVE's thousand references times thousands of
        # candidates (40 million lookups for 20 signals, 18 s of a 46 s profile on 5,000 assets).
        runs: dict[int, list[int]] = {}
        # #7318: OS family -> whether each reference runs on it, read once: a device of another OS passes over
        # every version of a product built for one platform.
        compatible: dict[str, list[bool]] = {}
        for n, (ref, _is_family) in enumerate(refs):
            running = self._running(ref, titles_by_word=titles_by_word)
            if not keys_only:
                candidates |= running
            for i in running:
                runs.setdefault(i, []).append(n)
        # #7561: a retired asset is reached by its own name alone, never by a product another asset runs.
        candidates -= self.ended() - by_name
        for i in sorted(candidates):
            reacher = self.reachers[i]
            if keys_only and i not in by_name:
                continue
            named = family = ""
            fits = compatible.get(reacher.os_family)
            if fits is None:
                fits = [_fits_platform(ref, reacher.os_family) for ref, _is_family in refs]
                compatible[reacher.os_family] = fits
            for n in runs.get(i, ()):
                ref, is_family = refs[n]
                if family if is_family else named:
                    continue
                if is_family:
                    if family_reach_allowed(
                        ref, reacher.os_family, repository=reacher.repository, labels=reacher.products.values()
                    ):
                        family = ref
                elif fits[n] and not (
                    reacher.repository
                    and (
                        is_generic_word(ref)
                        or os_only
                        or not repository_reach_allowed(ref, self._label(reacher, ref, titles_by_word=titles_by_word))
                    )
                ):
                    named = ref
                    break
            matched = named or family
            if not matched and os_refs and i in by_name:
                # #6610: the source writes the OS as ``mac_os``, the record as ``macOS``: the named device runs it.
                matched = next(
                    (
                        ref
                        for ref in os_refs
                        if family_reach_allowed(
                            ref, reacher.os_family, repository=reacher.repository, labels=reacher.products.values()
                        )
                    ),
                    "",
                )
            if matched or i in by_name:
                out.append((reacher, matched))
        return out

    def may_run(self, reacher: Reacher, ref: str, *, os_only: bool = False, titles_by_word: bool = True) -> bool:
        """Whether *ref* names a product *reacher* runs, on its platform, as :meth:`_matching` asks (#7491)."""
        if not _fits_platform(ref, reacher.os_family):
            return False
        label = self._label(reacher, ref, titles_by_word=titles_by_word)
        return bool(label) and not (reacher.repository and (os_only or not repository_reach_allowed(ref, label)))

    def reach(
        self,
        software: list[str],
        keys: list[str] | None = None,
        *,
        keys_only: bool = False,
        fixed_version: Fixes = None,
        titles_by_word: bool = True,
        cves: Sequence[str] | None = None,
        running_versions: Sequence[str] | None = None,
        on_hop: Callable[[Reacher, dict[str, Any]], None] | None = None,
    ) -> list[dict[str, Any]]:
        """The primary assets *software* (names, CPEs, products) or subject *keys* reach.

        One entry per (primary asset key, through, source), best source first:
        ``{primary_asset_key, software, reference, version_verified, family_only, asset, through,
        through_kind, source, roles, via}``: ``software`` is the inventory label the asset runs,
        ``reference`` the software reference (a CVE's software) that named it (#2711).
        ``version_verified`` holds over every asset the chain reaches (a group of many devices
        included), not only the first one met: one versioned installed row is enough.
        ``version_not_affected`` (#5238) holds when every asset of the chain runs the named product
        only at versions proven outside the CVE (at or above its fix, outside its range).
        ``family_only`` (#2680) holds when every asset of the chain is reached only by a bare OS
        family reference (``Windows``): a possible exposure, never a running product. #6610: a device *keys* name is
        not family-only, unless its reported OS version is at or above the CVE's fix of its line: the source and the
        inventory then disagree, and the hop carries ``fixed_build`` (absent otherwise) when every asset does.
        *fixed_version* (#2747) is the CVE's fix, the only bound a reference naming no version is checked on.
        *titles_by_word* False (#3198, the threat path): a one-word label never reaches a multi-word
        title by one of its words (:func:`one_word_in_title`), so the asset gets no hop at all.
        *cves* (#5700): the signal's CVE ids; a hop no installed row verified is verified ``below_fix`` by the
        running version an endpoint source's finding on the same CVE and asset recorded below the CVE's fix.
        #6558: ``software``, ``reference``, ``match`` and ``asset`` are the installed row and the asset the version
        verdict comes from (:meth:`_cited_label`), never the first one met. *running_versions* (what the signal says
        runs) only chooses the row to cite when several match: it never verifies a hop.
        #6609: a reference to macOS is compared on the device's OS version. A Mac at or above the fix of its release
        line gives a hop ``version_not_affected``; a Windows device at its fix still gives none (#4282).
        #6750: *fixed_version* is a :class:`FlawVersions` when the fixes and ranges keep the product they are of.
        #7110: a one-word reference (``Workspace``) that ends a longer product of the same flaw (``OnlyOffice
        Workspace``) gives no version verdict, neither way, on another product's label (:func:`longer_names`).
        #7389: *on_hop* is given each asset with its own hop, before the assets of a chain are folded into one.
        #7466: nor does an installed row *fixed_version* holds as another product's (:attr:`FlawVersions.other_rows`).
        #7491: a product the CVE states several ranges of is judged on all of them (:class:`_Judge`), and ``reference`` is
        the one that covers the installed version.
        """
        if not self.reachers:
            return []

        cve_ids = [str(c).strip().upper() for c in cves or () if str(c or "").strip()]
        flaw = flaw_versions(fixed_version)
        judge = _Judge(self, software, flaw, titles_by_word=titles_by_word)
        generic = judge.generic
        # The specific references first, so a device matched by both reports the specific one.
        ordered = [r for r in software if r not in generic] + [r for r in software if r in generic]
        found: dict[tuple[str, str, str], dict[str, Any]] = {}
        named_assets = {id(self.reachers[i]) for i in self.named(keys)[0]}
        alone = _one_system(software)
        for reacher, matched in self._matching(ordered, keys, keys_only=keys_only, titles_by_word=titles_by_word):
            family = bool(matched) and is_family_word(matched)
            own_os = bool(matched) and (family or _own_system(matched, reacher.os_builds))
            fixes = flaw
            named = id(reacher) in named_assets
            # #4282, #6609: the device reports its OS at or above the CVE's fix of its line: a hop not affected.
            fixed_os = os_at_fix(reacher, matched, fixed_version=fixes)
            fixed_build = fixed_os and named
            # #6075: a row that does not carry the reference's product (one shared word, as ``Console`` for a
            # multi-word CPE) gives no version verdict (:func:`proven_rows`); #6558: nor does it stop another row's.
            # The #5700 endpoint-finding basis on the same CVE and asset still may verify the hop.
            # #6609: a system named beside its CPE is one reference: the OS version decides both.
            versionable = own_os or matched not in generic
            # #7491: every reference of the product decides, and the hop cites the one that did.
            said = judge.verdict(reacher, matched) if versionable else VersionVerdict("", [], matched, False)
            basis, proven, matched = said.basis, said.rows, said.reference
            if family:
                label = self._label(reacher, matched, titles_by_word=titles_by_word) or matched
            else:
                seen = [*(running_versions or ()), *(v for c in cve_ids for v in reacher.cve_versions.get(c, ()))]
                label = self._cited_label(reacher, matched, proven, seen, titles_by_word=titles_by_word) or matched
            # #6609: a finding verifies an OS reference too, unless the device's own version says it is fixed. It names
            # no product, so a release number is the OS's only when the CVE names nothing else (Safari 26.5.2 is no
            # macOS version).
            if not basis and versionable and not fixed_os:
                basis = finding_version_basis(reacher, cve_ids, fixed_version=fixes, ref=matched, alone=alone)
            verified = bool(basis)
            if family and verified and not product_keys.os_family_of(label):
                # #6757: the device's OS build verified the family, never an installed product whose name holds its word.
                label = matched
            # #5238: the asset's versions of the named product are all proven outside the CVE (at or above
            # its fix, outside its range): not affected, apart from an unknown version.
            not_affected = not verified and ((fixed_os and not named) if own_os else not family and said.not_affected)
            # #4282: a family reference the device's OS build verified below the fix is a running product.
            # #6610: nor is a device the evidence names reached by the family word: the source names it, so its link to
            # a primary asset stands, version unproven. Not when its own OS is at or above the fix (``fixed_build``),
            # however the source writes the OS (macOS or its CPE).
            family_only = not verified and (fixed_build or (family and not named))
            for link, kind, through in reacher.links:
                key = (link.primary_asset_key, through, link.source)
                hop = {
                    "primary_asset_key": link.primary_asset_key,
                    "software": label,
                    "reference": matched,
                    "version_verified": verified,
                    # #3162: what verified it; ``below_fix`` means the CVE's fix, not the reference's version.
                    "version_basis": basis or None,
                    # #5238: every asset of the chain runs the named product at a version proven not affected.
                    "version_not_affected": not_affected,
                    "family_only": family_only,
                    # #2780: how the reference named the label (cpe, vendor_product, name).
                    "match": match_kind(matched, label) if matched else "",
                    "asset": reacher.name,
                    "through": through,
                    "through_kind": kind,
                    "source": link.source,
                    "roles": list(link.roles),
                    "via": link.via,
                }
                if fixed_build:
                    hop["fixed_build"] = True
                if on_hop is not None:
                    on_hop(reacher, hop)
                held = found.get(key)
                if held is None:
                    found[key] = hop
                    continue
                # #5238: a chain is not affected only when every asset it reaches is.
                every_not_affected = held["version_not_affected"] and not_affected
                every_fixed_build = bool(held.get("fixed_build")) and fixed_build
                if _better_hop(hop, held):
                    # #6558: the whole hop is taken, so the asset and row cited are the ones the verdict comes from.
                    found[key] = held = hop
                held["version_not_affected"] = every_not_affected
                if not every_fixed_build:
                    held.pop("fixed_build", None)
        rank = {s: n for n, s in enumerate(SOURCE_ORDER)}
        return sorted(
            found.values(), key=lambda h: (h["primary_asset_key"], rank.get(h["source"], 9), h["through"], h["asset"])
        )

    def supporting(
        self,
        software: list[str],
        keys: list[str] | None,
        primary_asset_key: str,
        *,
        keys_only: bool = False,
        titles_by_word: bool = True,
    ) -> list[dict[str, Any]]:
        """Every inventory asset *software* or *keys* name that reaches *primary_asset_key*, one entry per asset.

        Unlike :meth:`reach`, which keeps one chain per (through, source), this lists each
        supporting asset, its best link first: ``{asset, software, through, through_kind,
        source, roles}``, sorted by asset name. The loop trace pages it (#1979).
        """
        rank = {s: n for n, s in enumerate(SOURCE_ORDER)}
        out: list[dict[str, Any]] = []
        for reacher, matched in self._matching(software, keys, keys_only=keys_only, titles_by_word=titles_by_word):
            links = [
                (link, kind, through)
                for link, kind, through in reacher.links
                if link.primary_asset_key == primary_asset_key
            ]
            if not links:
                continue
            link, kind, through = min(links, key=lambda e: (rank.get(e[0].source, 9), e[1] != "asset", e[2]))
            out.append(
                {
                    "asset": reacher.name,
                    "software": matched,
                    "through": through,
                    "through_kind": kind,
                    "source": link.source,
                    "roles": sorted({r for lk, _, _ in links for r in lk.roles}),
                }
            )
        return sorted(out, key=lambda e: (e["asset"].casefold(), e["asset"]))

    def totals(
        self,
        software: list[str],
        keys: list[str] | None = None,
        *,
        keys_only: bool = False,
        titles_by_word: bool = True,
        fixed_version: Fixes = None,
        cves: Sequence[str] | None = None,
    ) -> dict[str, dict[str, int]]:
        """Per primary asset key, how many inventory assets reach it: ``{assets, direct, via_group}``.

        The decision record stores these next to the first chains, so a primary asset
        reached by 10,000 workstations reads 10,000, never the five chains kept (#1979).
        An asset reached only by a bare OS family reference is counted apart, in
        ``family_only``, never in ``assets`` (#2680): it inflates no scope.
        #4282: with *fixed_version*, a device whose OS is below the fix of its line counts in ``assets``.
        #6609: one at or above it counts in ``not_affected``, the hop :meth:`reach` marks so.
        *cves* as :meth:`reach`.
        #6610: a device *keys* name counts in ``assets``, or in ``family_only`` when its OS is at or above the fix.
        """
        cve_ids = [str(c).strip().upper() for c in cves or () if str(c or "").strip()]
        alone = _one_system(software)
        out: dict[str, dict[str, int]] = {}
        named_assets = {id(self.reachers[i]) for i in self.named(keys)[0]}
        for reacher, matched in self._matching(software, keys, keys_only=keys_only, titles_by_word=titles_by_word):
            family = bool(matched) and is_family_word(matched)
            fixes = fixed_version
            named = id(reacher) in named_assets
            fixed_os = os_at_fix(reacher, matched, fixed_version=fixes)
            if named:
                family_only = fixed_os
            elif family:
                build = family_build_basis(reacher, matched, fixed_version=fixes)
                if not build:
                    build = finding_version_basis(reacher, cve_ids, fixed_version=fixes, ref=matched, alone=alone)
                family_only = build != "below_fix"
            else:
                family_only = False
            fixed = fixed_os and not named
            kinds: dict[str, set[str]] = {}
            for link, kind, _through in reacher.links:
                kinds.setdefault(link.primary_asset_key, set()).add(kind)
            for primary_asset_key, seen in kinds.items():
                row = out.setdefault(primary_asset_key, {"assets": 0, "direct": 0, "via_group": 0})
                if fixed:
                    row["not_affected"] = row.get("not_affected", 0) + 1
                    continue
                if family_only:
                    row["family_only"] = row.get("family_only", 0) + 1
                    continue
                row["assets"] += 1
                if "asset" in seen:
                    row["direct"] += 1
                else:
                    row["via_group"] += 1
        return out


def primary_asset_key(name: Any) -> str:
    """The key a link stores for the primary asset *name*: its words, case-folded, cut at 200."""
    return _key(name)[:200]


def member_primary_assets(
    index: PrimaryAssetIndex, names: dict[str, str], *, software: list[str], keys: list[str]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """``(reached, inferred)``: the primary assets a product case member reaches, by name (#2563).

    *software* is what the member runs (an OpenCTI member's product), *keys* the
    assets it was found on (an OpenAEV member's asset names, folded with
    :func:`_key`); *names* maps a link key to the primary asset's name in the
    profile (a link to a primary asset the profile no longer names keeps its key).
    A primary asset is inferred unless a manual or OpenCRQ link supports it, as
    the gate records it for a signal member (#2396).
    """
    chains: dict[str, list[dict[str, Any]]] = {}
    for hit in index.reach(software, keys):
        chains.setdefault(str(hit["primary_asset_key"]), []).append(hit)
    reached = tuple(names.get(key, key) for key in chains)
    inferred = tuple(names.get(key, key) for key, chain in chains.items() if link_basis(chain) == "inferred")
    return reached, inferred


def generic_refs(software: list[str]) -> frozenset[str]:
    """The references of *software* that a more specific reference of the same list names (#2679).

    ``SharePoint`` beside ``SharePoint Server 2019``: the short row is the product family the
    CVE record repeats, not an affected product, so a match through it alone is never version-verified.
    """
    refs = [str(r) for r in software if str(r or "").strip()]
    if len(refs) < 2:
        return frozenset()
    # #4409 sixth reopen: only the references sharing a word with *ref* are read (ProductIndex), never every
    # pair: a CVE with a thousand Software names cost a million product matches per resolve.
    index = ProductIndex(refs)
    out: set[str] = set()
    for ref in dict.fromkeys(refs):
        needle = _needle(ref)
        for other in index.sharing(ref):
            if _needle(other) != needle and product_matches(ref, other):
                out.add(ref)
                break
    return frozenset(out)


def _short_forms(refs: list[str]) -> frozenset[str]:
    """:func:`generic_refs`, less the versions and ranges listed for one product by its whole name (#7491).

    A joined package name or a long title is compared by its name alone, so each range of ``mail-mcp-bridge`` named
    every other and none was ever read. A range is no short form of another. One that a longer name of the list names
    stays, as does a listed version another one goes on from (``1.0`` beside ``1.0.2``) and an operating system.
    """
    generic = generic_refs(refs)
    stated = {
        ref: _name_words(ref)[0]
        for ref in generic
        if _named_whole(ref) and reference_versions(ref) is not None and not is_operating_system(ref)
    }
    if not stated:
        return generic
    first = {words: ref for ref, words in stated.items()}
    rest = [r for r in refs if r not in stated and (r.lower().startswith("cpe:") or _name_words(r)[0] not in first)]
    shorter = generic_refs([*rest, *first.values()])
    begun: set[tuple[tuple[str, ...], tuple[str, ...]]] = set()
    listed: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {}
    for ref, words in stated.items():
        bounds = reference_versions(ref) or ()
        if len(bounds) == 1 and bounds[0][0] in {"=", "=="}:
            tokens = tuple(_release_tokens(bounds[0][1]))
            listed[ref] = (words, tokens)
            begun.update((words, tokens[:size]) for size in range(1, len(tokens)))
    return generic - {
        ref for ref, words in stated.items() if first[words] not in shorter and listed.get(ref) not in begun
    }


def _full_name_words(name: str) -> tuple[str, ...]:
    """The words of the product *name* gives, numbers left out (#7110); a CPE of one product word keeps its vendor."""
    parsed = cpe_vendor_product(name)
    if parsed is None:
        words = list(_name_words(label_before_for(name.lower()))[0])
    else:
        vendor, product = parsed
        words = _TOKEN.findall(product)
        if len(words) == 1 and vendor not in {"", "*", "-"}:
            words = _TOKEN.findall(vendor) + words
    return tuple(w for w in words if not w.isdigit())


#: #7466: the words a product name ends with that say what kind of thing it is, never which (``Forms extension``).
_TYPE_WORDS: frozenset[str] = frozenset({"extension", "plugin", "addon", "module", "component", "theme"})


def _without_vendor(name: str, vendors: Iterable[str]) -> str:
    """*name* without the vendor a source writes before it (``websockets ws``, ``debug-js debug``)."""
    text = name.strip().lower()
    return next((text[len(v) + 1 :] for v in vendors if text.startswith(f"{v} ")), text)


def longer_names(
    software: Iterable[str], flaw: FlawVersions, *, packages: bool = False
) -> dict[str, tuple[frozenset[str], ...]]:
    """Per one-word reference of *software*, the longer products of the same flaw that end with its word (#7110).

    ``Workspace`` is the end of ``OnlyOffice Workspace``, ``CLI`` of ``@react-native-community/cli``: the word a
    source cut from the name, so a version is compared only on a label :func:`_same_name` accepts. The longer name is
    one the signal lists, or the product a fix or an affected range is stated for. :func:`generic_refs` reads the list
    alone, and never sees a package name or a long title there (:func:`reference_names`). A CPE, an operating system
    and a generic word keep their own rules.
    #7466: a type word may follow (``Balbooa Forms extension``). *packages*: the names a language package is compared
    with, whose own name is whole (:func:`_same_name`), so the vendor written before a product's name is left out.
    """
    refs = [str(r) for r in software if str(r or "").strip()]
    word_of: dict[str, str] = {}
    for ref in dict.fromkeys(refs):
        if cpe_vendor_product(ref) is not None or is_generic_word(ref):
            continue
        own = [w for w in _name_words(ref)[0] if not w.isdigit()]
        if len(own) == 1 and not is_operating_system(ref):
            word_of[ref] = own[0]
    if not word_of:
        return {}
    wanted = set(word_of.values())
    stated = [name for name, _version in (*flaw.named, *flaw.ranges)]
    longer: dict[str, dict[frozenset[str], None]] = {}
    vendors = sorted({p.vendor.lower() for p in flaw.products if p.vendor}, key=len, reverse=True) if packages else []
    # What the signal itself names: a product of the organization's profile is no name of the flaw.
    for name in dict.fromkeys([*(flaw.software or refs), *stated]):
        words = _full_name_words(_without_vendor(str(name), vendors) if packages else str(name))
        while len(words) > 1 and words[-1] in _TYPE_WORDS and words[-1] not in wanted:
            words = words[:-1]
        # A package's own project before its name (``debug-js debug``) makes no longer name of it.
        if words and words[-1] in wanted and len(set(words)) > 1 and not (packages and words[-1] in words[:-1]):
            longer.setdefault(words[-1], {})[frozenset(words)] = None
    return {ref: tuple(longer[word]) for ref, word in word_of.items() if word in longer}


@lru_cache(maxsize=65536)
def _label_name(label: str) -> tuple[frozenset[str], frozenset[str], bool]:
    """``(every word, name words, package)`` of an inventory label (#7110).

    The name words leave out its asides, architecture, version and numbers: ``Firefox 120.0 (x64 en-US)`` is
    ``firefox``. *package*: it is one joined package name (``openssl-libs``).
    """
    text = label.lower()
    name = _ARCHITECTURE.sub("", _ASIDE.sub(" ", text))
    words = frozenset(w for w in _name_words(name)[0] if not w.isdigit())
    return frozenset(_TOKEN.findall(text)), words, _name_words(text)[1]


def _same_name(label: str, longer: Sequence[frozenset[str]], *, package: bool = False) -> bool:
    """Whether *label*, named by a one-word reference, may be one of the products *longer* names (#7110).

    With no longer name known, any label may. Else it carries one of them whole (``Mozilla Firefox ESR``), or adds no
    word to it (``Firefox`` for ``Mozilla Firefox``): ``Zoom Workspace`` is not ``OnlyOffice Workspace``. A joined
    package name is reached by one word only when it packages that very product (:func:`label_names`).
    #7466: the name of a language *package* is whole: ``validator`` is not ``Nu.Validator``.
    """
    if not longer:
        return True
    every, words, joined = _label_name(label)
    if package:
        return any(full <= every for full in longer)
    return joined or any(full <= every or words <= full for full in longer)


def _other_products(
    refs: Iterable[str], flaw: FlawVersions, longer: dict[str, tuple[frozenset[str], ...]], named: NamedProducts
) -> frozenset[str]:
    """The profile products of *refs* that only a reference to another product of the signal names (#7110, #7547).

    The gate adds the profile products a signal's software names to its references: ``Zoom Workspace``, met by
    ``Workspace`` alone, is no more ``OnlyOffice Workspace`` than the installed row of that name. So is a longer product
    no source names (:func:`another_product`): ``Visual Studio Code`` met by ``Visual Studio``.
    """
    if not flaw.software:
        return frozenset()
    signal = set(flaw.software)
    added = [ref for ref in refs if ref not in signal]
    if not added:
        return frozenset()
    index = ProductIndex(flaw.software)
    out: set[str] = set()
    for ref in added:
        naming = list(index.matching(ref))
        if naming and all(
            (by in longer and not _same_name(ref, longer[by])) or (another_product(by, ref) and ref not in named)
            for by in naming
        ):
            out.add(ref)
    return frozenset(out)


def runs_versioned(reacher: Reacher, ref: str, *, fixed_version: Fixes = None) -> bool:
    """Whether *reacher* runs software *ref* from an installed row that reports its version (#2628).

    A bare family reference (``Windows``) names no product to version: it is verified only by
    the device's reported OS build below the CVE's fix of the same release line (#4282); a bare
    generic word (``Client``, #2685) never is. A reference with no version is compared with
    *fixed_version* (#2747).
    """
    return bool(running_version_basis(reacher, ref, fixed_version=fixed_version))


#: #3162: the strongest basis first, so a device verified two ways reports the reference's own version.
_BASIS_RANK = {basis: n for n, basis in enumerate(("exact", "range", "release_named", "below_fix", "unread"))}


def _better_hop(hop: dict[str, Any], held: dict[str, Any]) -> bool:
    """Whether *hop* of another asset of the same chain is the one to cite in place of *held* (#6558, pure).

    The stronger version verdict first, then a running product over a bare OS family (#2680), then a ``cpe`` or
    ``vendor_product`` match over a ``name`` one (#2780); on a tie the first asset met stays.
    """
    own, other = (_BASIS_RANK.get(h["version_basis"], len(_BASIS_RANK)) for h in (hop, held))
    if own != other:
        return own < other
    if held["family_only"] != hop["family_only"]:
        return bool(held["family_only"])
    return held["match"] == "name" and hop["match"] not in {"", "name"}


def _same_version(installed: Iterable[str], seen: Iterable[str]) -> bool:
    """Whether one *installed* version equals one of *seen* (``7.0.7`` is ``7.0.7.0``, #6558, pure)."""
    wanted = [str(v) for v in seen]
    return any(ctem_fixed_version.compare_versions(str(have), want) == 0 for have in installed for want in wanted)


#: #4282: a full OS build (``10.0.17763.9000``): four dotted numbers, so its revision is known.
_OS_BUILD = re.compile(r"(?<![\d.])\d+\.\d+\.\d+\.\d+(?![\d.])")
#: #4282: the fields of an inventory record that carry the OS build (Intune ``osVersion``, an endpoint's build).
_OS_BUILD_FIELDS: tuple[str, ...] = ("os_version", "os_build")
#: #4282: what :func:`family_build_basis` answers for a device whose build is at or above the fix of its line.
BUILD_FIXED = "fixed"


def os_builds_of(fields: dict[str, Any]) -> set[str]:
    """What an inventory record reports of its OS (#4282): its full builds, else its ``os_version`` as written (#6609).

    ``27.0.1 (26A434)`` and ``Tahoe 26.5`` are read as written. A bare build number (Defender's ``osBuild``
    ``17763``) or a release name (``1809``) carries no revision: beside a full build it says nothing more. The version
    of a system whose distributions are each numbered on their own compares with no fix of it.
    """
    texts = {name: _field_text(fields.get(name)) for name in _OS_BUILD_FIELDS}
    out = {build for text in texts.values() for build in _OS_BUILD.findall(text)}
    if out or not systems.one_numbering(device_platform(_field_text(fields.get("os_family")))):
        return out
    return {texts["os_version"]} - {""}


def _field_text(value: Any) -> str:
    """The text of a record field, written alone or with its source (``{value, source}``)."""
    if isinstance(value, dict):
        value = value.get("value")
    return str(value if value is not None else "").strip()


def os_at_fix(reacher: Reacher, ref: str, *, fixed_version: Fixes = None) -> bool:
    """Whether *ref* is the operating system of *reacher* and it reports it at or above the CVE's fix of its line.

    A bare OS family (#4282), or the system named by its word or its CPE (#6609).
    """
    return family_build_basis(reacher, ref, fixed_version=fixed_version) == BUILD_FIXED


def _one_system(software: Iterable[str]) -> bool:
    """Whether every reference of a CVE names one same operating system (#6609)."""
    families = {systems.family_of(ref) for ref in software}
    return len(families) == 1 and None not in families


def _own_system(ref: str | None, versions: Iterable[str]) -> bool:
    """Whether *ref* names an operating system the OS *versions* a device reports decide on alone (#6609, #6750).

    A name that says no release does (``macOS``, ``cpe:2.3:o:apple:macos``). One that says a release does when the
    device numbers its system by releases (26.7.1), so the version says which one it runs. Numbered by builds, the
    releases are products side by side (``Windows 10``), each read as one.
    """
    if systems.bare(ref):
        return True
    if not systems.named(ref):
        return False
    read = [text for v in versions if "." in (text := versions_of.read_version(v)[0])]
    return bool(read) and not any(map(versions_of.on_a_build, read))


def family_build_basis(reacher: Reacher, ref: str, *, fixed_version: Fixes = None) -> str:
    """How a reference to the device's own operating system stands on the version *reacher* reports (#4282, #6609).

    A bare family (``Windows``), its CPE included, whose installed rows report the version too. ``below_fix``
    when one version is below the fix of its line, :data:`BUILD_FIXED` when every one is at or above it, ``""`` when
    nothing is known. With no fix nor range known, an exact affected version the device runs is ``exact``.
    """
    if not ref or not (_own_system(ref, reacher.os_builds) or is_family_word(ref)):
        return ""
    running = set(reacher.os_builds)
    if family := systems.family_of(ref):
        for label in reacher.versioned:
            if systems.bare(label) == family:
                running |= reacher.versions.get(label, set())
    return _own_os_basis(running, ref, flaw_versions(fixed_version))


def _own_os_basis(running: Iterable[str], ref: str, flaw: FlawVersions) -> str:
    fixes, ranges, partial = flaw.of(ref)
    reported = versions_of.complete_first(sorted(running))
    if not versions_of.parts_of(fixes) and not ranges:
        bounds = reference_versions(ref)
        if not bounds or not all(op in {"=", "=="} for op, _ in bounds):
            return ""
        return "exact" if any(all(_satisfies(v, op, want) for op, want in bounds) for v in reported) else ""
    # Fixes numbered by builds say nothing of a version that leaves its revision out (``22H2``, ``10.0.26200``).
    builds = any(map(versions_of.on_a_build, (*versions_of.parts_of(fixes), *versions_of.range_ends(ranges))))
    states = {
        versions_of.system_reading(versions_of.verdict(v, fixes, ranges=ranges, partial=partial), v)
        if not builds or versions_of.says_revision(v)
        else versions_of.UNKNOWN
        for v in reported
    }
    if versions_of.BELOW in states:
        return "below_fix"
    return BUILD_FIXED if states and versions_of.UNKNOWN not in states else ""


def running_version_basis(reacher: Reacher, ref: str, *, fixed_version: Fixes = None) -> str:
    """How :func:`runs_versioned` verified *ref* on *reacher* (:data:`VERSION_BASES`), ``""`` when it did not (#3162).

    #4282: a bare OS family reference is verified only by the device's OS build below the fix of its line.
    """
    return proven_rows(reacher, ref, fixed_version=fixed_version)[0]


def proven_rows(
    reacher: Reacher,
    ref: str,
    *,
    fixed_version: Fixes = None,
    longer: Sequence[frozenset[str]] = (),
    named: NamedProducts | None = None,
) -> tuple[str, list[str]]:
    """``(basis, labels)``: the strongest :func:`running_version_basis` and the installed rows that gave it (#6558).

    The rows are in inventory order; none for a bare OS family reference, verified by the device's OS build.
    #6609: nor for the device's own system, named by a CPE or not: the device's OS version decides.
    #7110: *longer* are the longer names of a one-word *ref* (:func:`longer_names`).
    #7466: a version *fixed_version* holds as another product's (:meth:`FlawVersions.own_versions`) proves nothing.
    #7547: nor does one of :func:`another_product`, unless a source names it (*named*, else those of *fixed_version*).
    """
    if ref and (_own_system(ref, reacher.os_builds) or is_family_word(ref)):
        basis = family_build_basis(reacher, ref, fixed_version=fixed_version)
        return (basis if basis != BUILD_FIXED else ""), []
    if not ref or is_generic_word(ref):
        return "", []
    flaw = flaw_versions(fixed_version)
    named = named or flaw.named_products()
    # #5309: a version is compared only on a label that carries the reference's product name.
    bases = {
        label: basis
        for label in reacher.versioned
        if product_matches(label, ref) or product_matches(ref, label, ref_exact=False)
        if names_product(ref, label) and _same_name(label, longer, package=reacher.repository)
        if not another_product(ref, label) or label in named
        if (own := flaw.own_versions(ref, label, reacher)) is None or own
        if (basis := version_basis(label, own, ref, fixed_version=flaw))
    }
    if not bases:
        return "", []
    best = min(bases.values(), key=lambda b: _BASIS_RANK.get(b, 9))
    rows = [label for label, basis in bases.items() if basis == best]
    if len(rows) > 1:
        # ``versioned`` is a set: the inventory order is the one of ``products``.
        order = {str(label): n for n, label in enumerate(reacher.products.values())}
        rows.sort(key=lambda label: (order.get(label, len(order)), label))
    return best, rows


def finding_version_basis(
    reacher: Reacher, cves: Iterable[str], *, fixed_version: Fixes = None, ref: str = "", alone: bool = False
) -> str:
    """``below_fix`` when an endpoint finding on *reacher* for one of *cves* recorded a version below the fix (#5700).

    The running version a Defender (or another endpoint source's) vulnerability finding read on the device for
    the same CVE is compared with the CVE's fix as :func:`below_fix` does for an installed row. A version at or
    above the fix, one that does not compare, or no fix known: ``""`` (the #5238 path reads the installed rows).
    #6609: *ref* an operating system compares the OS version of the finding with the fix of its release line. A
    finding names no product: unless the CVE names that system *alone*, only a full OS build is surely the system's.
    """
    flaw = flaw_versions(fixed_version)
    if not reacher.cve_versions or not flaw.known(ref):
        return ""
    system = is_family_word(ref) or _own_system(ref, reacher.os_builds)
    for cve in cves:
        versions = reacher.cve_versions.get(cve)
        if versions and system and not alone:
            versions = {v for v in versions if _OS_BUILD.fullmatch(v)}
        if versions and (
            _own_os_basis(versions, ref, flaw) == "below_fix" if system else below_fix(versions, flaw, ref=ref)
        ):
            return "below_fix"
    return ""


def _own_rows(
    reacher: Reacher, ref: str, flaw: FlawVersions, named: NamedProducts | None = None
) -> dict[str, set[str] | None]:
    """The labels *reacher* runs that *ref* names, each with its versions, those known to be another product's left out.

    #7547: with *named*, a longer product no source names (:func:`another_product`) is one of these.
    """
    own = {
        str(label): flaw.own_versions(ref, str(label), reacher)
        for label in reacher.products.values()
        if product_matches(str(label), ref) or product_matches(ref, str(label), ref_exact=False)
        if named is None or not another_product(ref, str(label)) or str(label) in named
    }
    return {label: versions for label, versions in own.items() if versions is None or versions}


class SameProduct:
    """The references a flaw lists for one product, often one affected range per release branch (#7491).

    An installed version is affected when any of them covers it, and not affected only when every one excludes it. The
    listed versions are looked up, never scanned: a CVE can list thousands of one product (#7318).
    """

    def __init__(self, refs: Iterable[str]) -> None:
        self.refs = list(refs)
        self.system = any(is_operating_system(ref) for ref in self.refs)
        self.ranges: list[tuple[str, tuple[tuple[str, str], ...]]] = []
        #: One reference with no range per way of writing the product and per release line it names (``PowerShell 7.6``):
        #: all of one line read the same fixes and ranges.
        self.unranged: dict[tuple[str, str], str] = {}
        self._listed: dict[tuple[str, ...], list[str]] = {}
        self._covering: dict[str, tuple[str, ...]] = {}
        self._unread: dict[str, tuple[str, ...]] = {}
        self._lines: dict[tuple[int, ...], SameProduct] = {}
        self._releases: dict[tuple[str, ...], SameProduct] = {}
        #: The release line each reference names in its product: ``PowerShell 7.6 7.6.0`` is of 7.6.
        self._release_of = {ref: line for ref in self.refs if (line := _named_release(ref))}
        unranged: list[str] = []
        for ref in self.refs:
            bounds = reference_versions(ref)
            if bounds is not None and any(op not in {"=", "=="} for op, _ in bounds):
                self.ranges.append((ref, bounds))
                continue
            unranged.append(ref)
            if bounds is not None and len(bounds) == 1 and (tokens := tuple(_release_tokens(bounds[0][1]))):
                self._listed.setdefault(tokens, []).append(ref)
        #: The versions another listed one goes on from: beside ``7.6.1``, ``7.6`` is that version, never its line.
        self._begun = {tokens[:size] for tokens in self._listed for size in range(1, len(tokens))}
        self.short = {ref for tokens in self._begun for ref in self._listed.get(tokens, ())}
        for ref in sorted(unranged, key=self.short.__contains__):
            self.unranged.setdefault((_family(ref), _stated_product(ref)), ref)

    def covering(self, version: str) -> tuple[str, ...]:
        """The references that list *version* or state a range that holds it, read once per version."""
        held = self._covering.get(version)
        if held is None:
            have = tuple(_release_tokens(version))
            named = [
                have[:size]
                for size in range(len(have), 0, -1)
                if have[:size] not in self._begun or not any(t.strip("0") for t in have[size:])
            ]
            listed = [ref for tokens in named for ref in self._listed.get(tokens, ())]
            stated = (ref for ref, bounds in self.ranges if _in_range(version, bounds))
            held = self._covering[version] = (*listed, *stated)
        return held

    def unread(self, version: str) -> tuple[str, ...]:
        """The references whose range *version* does not compare with, read once per version."""
        held = self._unread.get(version)
        if held is None:
            held = tuple(ref for ref, bounds in self.ranges if not _comparable(version, bounds))
            self._unread[version] = held
        return held

    def on_release_of(self, versions: Iterable[str]) -> SameProduct:
        """Without the references of the other release lines, when one names the line of every one of *versions*.

        ``PowerShell 7.7`` below 7.7.0 says nothing of an installed 7.6.11 when ``PowerShell 7.6`` is listed too.
        """
        have = [tuple(_release_tokens(v)) for v in versions]
        own = {line for line in set(self._release_of.values()) if have and all(v[: len(line)] == line for v in have)}
        if not own:
            return self
        line = max(own, key=len)
        held = self._releases.get(line)
        if held is None:
            kept = [ref for ref in self.refs if self._release_of.get(ref, line) in own]
            held = self._releases[line] = SameProduct(kept) if len(kept) < len(self.refs) else self
        return held

    def on_line_of(self, versions: Iterable[str]) -> SameProduct:
        """For an operating system whose releases are builds side by side: without the ranges of the other builds.

        ``Windows 10 1809 (<10.0.17763.9487)`` says nothing of a device on 10.0.14393 when a range of that build is
        stated. With none for the device's build, every range is kept.
        """
        lines = {versions_of.build_line(v) for v in versions} if self.system else set()
        line = lines.pop() if len(lines) == 1 else None
        if line is None:
            return self
        held = self._lines.get(line)
        if held is None:
            others = {r for r, bounds in self.ranges if all(versions_of.build_line(v) != line for _op, v in bounds)}
            own = [ref for ref in self.refs if ref not in others]
            held = self._lines[line] = SameProduct(own) if others and len(others) < len(self.ranges) else self
        return held


@lru_cache(maxsize=65536)
def _stated_product(ref: str) -> str:
    """The product *ref* names, a release line in it kept; ``""`` for a CPE, whose fields tell them apart."""
    return "" if ref.lower().startswith("cpe:") else versions_of.stated_ranges(ref, "*")[0].lower()


def _named_release(ref: str) -> tuple[str, ...]:
    """The dotted release line that closes the product of *ref* (``7.6`` of ``PowerShell 7.6 7.6.0``), else ``()``."""
    last = _stated_product(ref).rpartition(" ")[2]
    return tuple(_release_tokens(last)) if _DOTTED_RELEASE.fullmatch(last) else ()


_DOTTED_RELEASE = re.compile(r"v?\d+(?:\.\d+)+")


@lru_cache(maxsize=65536)
def _fits_platform(ref: str, os_family: str) -> bool:
    """:func:`platform_compatible`, kept: the match and the verdict ask it of the same references (#7318, #7491)."""
    return platform_compatible(ref, os_family)


@lru_cache(maxsize=65536)
def _family(ref: str) -> str:
    """:func:`software_family`, kept: every version of a product asks it on each resolve (#7318)."""
    return " ".join(software_family(ref).replace("\\", "").split())


def same_products(refs: Iterable[str], flaw: FlawVersions) -> dict[str, SameProduct]:
    """Per reference of *refs*, the references of its product, itself included; none for one alone (#7491, pure).

    One product is one :func:`software_family`. A CPE and a name written without the vendor are one product too, when
    the flaw knows a single vendor for that name.
    """
    listed = list(dict.fromkeys(refs))
    vendors: dict[str, set[str]] = {}
    pairs = [pair for ref in listed if (pair := cpe_vendor_product(ref))]
    pairs += [cpe_vendor_product(s.cpe) or (s.vendor, s.name) for s in flaw.products]
    for vendor, product in pairs:
        if vendor not in {"", "*", "-"}:
            vendors.setdefault(_plain_words(product), set()).add(_plain_words(vendor))
    groups: dict[str, list[str]] = {}
    for ref in listed:
        family = _family(ref)
        if len(known := vendors.get(family, ())) == 1:
            family = " ".join([*known, family])
        if family:
            groups.setdefault(family, []).append(ref)
    return {ref: same for own in groups.values() if len(own) > 1 for same in (SameProduct(own),) for ref in own}


def _plain_words(text: str) -> str:
    return " ".join(text.lower().replace("\\", "").replace("_", " ").split())


class VersionVerdict(NamedTuple):
    """How an asset stands on the product a reference names, and the reference and installed rows that say it."""

    basis: str
    rows: list[str]
    reference: str
    not_affected: bool


class _Judge:
    """The one rule of an installed version against the references of a flaw (#7491).

    :meth:`PrimaryAssetIndex.reach` and :func:`judge_groups` both read it, so a device linked to a primary asset and
    one that is not get the same answer.
    """

    def __init__(
        self, index: PrimaryAssetIndex, refs: list[str], flaw: FlawVersions, *, titles_by_word: bool = True
    ) -> None:
        self.index, self.flaw, self.titles_by_word = index, flaw, titles_by_word
        self.generic = _short_forms(refs)
        # #7110: a one-word reference that ends a longer product of the flaw is compared on that product's labels only.
        self.longer, self.whole = longer_names(refs, flaw), longer_names(refs, flaw, packages=True)
        #: #7547: the longer products a source names. The profile's own are no name of the flaw.
        self.named = flaw.named_products(refs)
        self.others = _other_products(refs, flaw, self.longer, self.named)
        self.silent = self.generic | self.others
        self.os_only = os_only_refs(refs)
        spoken = (r for r in refs if r and r not in self.silent and not is_family_word(r) and not is_generic_word(r))
        self.products = same_products(spoken, flaw)

    def _runs(self, reacher: Reacher, matched: str, ref: str) -> bool:
        """Whether *reacher* may run *ref*; *matched*, the one the index matched, is known to."""
        return ref == matched or self.index.may_run(
            reacher, ref, os_only=self.os_only, titles_by_word=self.titles_by_word
        )

    def _full(self, reacher: Reacher, ref: str) -> tuple[frozenset[str], ...]:
        return (self.whole if reacher.repository else self.longer).get(ref, ())

    def _proven(self, reacher: Reacher, ref: str) -> tuple[str, list[str]]:
        longer = self._full(reacher, ref)
        return proven_rows(reacher, ref, fixed_version=self.flaw, longer=longer, named=self.named)

    def _excluded(self, reacher: Reacher, ref: str) -> bool:
        longer = self._full(reacher, ref)
        return running_version_not_affected(reacher, ref, fixed_version=self.flaw, longer=longer, named=self.named)

    def verdict(self, reacher: Reacher, ref: str) -> VersionVerdict:
        """*reacher* on every reference of the product *ref* names; the order of the references never changes it."""
        if ref in self.others:
            return VersionVerdict("", [], ref, False)
        same = self.products.get(ref)
        if same is None or _own_system(ref, reacher.os_builds):
            basis, rows = self._proven(reacher, ref)
            return VersionVerdict(basis, rows, ref, not basis and self._excluded(reacher, ref))
        installed = sorted({v for own in _own_rows(reacher, ref, self.flaw, self.named).values() for v in own or ()})
        same = same.on_release_of(installed).on_line_of(installed)
        runs = partial(self._runs, reacher, ref)
        covering = [r for r in dict.fromkeys(r for v in installed for r in same.covering(v)) if runs(r)]
        unranged = [r for r in same.unranged.values() if runs(r)]
        if ref not in same.refs or ref in same.short:
            ref = next((r for r in (*(r for r, _bounds in same.ranges), *same.unranged.values()) if runs(r)), ref)
        best = VersionVerdict("", [], ref, False)
        for one in dict.fromkeys([*covering, ref, *unranged]):
            basis, rows = self._proven(reacher, one)
            if basis and (not best.basis or _BASIS_RANK[basis] < _BASIS_RANK[best.basis]):
                best = VersionVerdict(basis, rows, one, False)
                if basis in {"exact", "range"}:
                    # The listed versions are read before the ranges, and nothing else is as strong.
                    return best
        if best.basis or covering or any(runs(r) for v in installed for r in same.unread(v)):
            return best
        # A reference with no range proves something only where a fix or a range is known for it.
        stated = [next((r for r, _bounds in same.ranges if runs(r)), ""), *filter(self.flaw.known, unranged)]
        proving = [r for r in stated if r]
        return best._replace(not_affected=bool(proving) and all(self._excluded(reacher, r) for r in proving))


def running_version_not_affected(
    reacher: Reacher,
    ref: str,
    *,
    fixed_version: Fixes = None,
    longer: Sequence[frozenset[str]] = (),
    named: NamedProducts | None = None,
) -> bool:
    """Whether every version *reacher* reports for the labels *ref* names is proven not affected (#5238).

    The opposite proof of :func:`running_version_basis`: each label the asset runs that *ref* names
    reports installed versions, and each of them compares with the reference's range or the CVE's fix
    and is outside it (at or above the fix of its branch). A label run with no version read, a version
    that does not compare, a bare family or generic reference, or no fix and no range: ``False``
    (unknown, never not affected). #6609: a reference to the device's own system is read on its OS version.
    #7110: *longer* as :func:`proven_rows`; a label of another product proves nothing.
    #7466: a label whose every version is known to be another product's is not the product: the others decide, and
    with none left the product was never found.
    #7547: a longer product no source names (*named*) proves nothing either, nor does the product beside it: it may
    ship the same flaw under the same numbering, and no source says it does not.
    """
    if _own_system(ref, reacher.os_builds):
        return os_at_fix(reacher, ref, fixed_version=fixed_version)
    if not ref or is_family_word(ref) or is_generic_word(ref):
        return False
    flaw = flaw_versions(fixed_version)
    named = named or flaw.named_products()
    own = _own_rows(reacher, ref, flaw)
    if not own:
        return False
    for label, installed in own.items():
        if not names_product(ref, label) or not _same_name(label, longer, package=reacher.repository):
            # #5309: a label named by one shared word proves nothing about the product's version.
            return False
        if another_product(ref, label) and label not in named:
            return False
        if label not in reacher.versioned or not installed:
            return False
        if version_basis(label, installed, ref, fixed_version=fixed_version):
            return False
        if not versions_not_affected(installed, ref, fixed_version=fixed_version):
            return False
    return True


def versions_not_affected(installed: Iterable[str], ref: str, *, fixed_version: Fixes = None) -> bool:
    """Whether every *installed* version is proven outside what *ref* and the CVE's fix name (#5238, pure).

    A range reference (``< 2.4.1``, ``>= 1.0, < 1.3``): every version compares with each bound and none
    satisfies them all. A reference naming no version, or exact versions only: every version compares
    with the fixes and ranges of the CVE (#6750, :meth:`FlawVersions.reading`) and none is below nor unknown. With no
    fix nor range known, an exact or versionless reference proves nothing: ``False``.
    """
    versions = [str(v).strip() for v in installed if str(v or "").strip()]
    if not versions:
        return False
    flaw = flaw_versions(fixed_version)
    if _own_system(ref, versions) and flaw.known(ref):
        return _own_os_basis(versions, ref, flaw) == BUILD_FIXED
    bounds = reference_versions(ref)
    if bounds is not None and not all(op in {"=", "=="} for op, _ in bounds):
        return all(_comparable(v, bounds) and not _in_range(v, bounds) for v in versions)
    if not flaw.known(ref):
        return False
    # An exact affected version the asset runs is affected, whatever the fix says.
    if bounds is not None and any(all(_satisfies(v, op, version) for op, version in bounds) for v in versions):
        return False
    return all(flaw.reading(ref, v) in {versions_of.FIXED, versions_of.NOT_AFFECTED} for v in versions)


def reference_versions(ref: str) -> tuple[tuple[str, str], ...] | None:
    """The version constraint a software reference names, ``None`` when it names none (#2711 reopened).

    ``(operator, version)`` bounds: ``hermes-agent >= 0.21.6, < 0.23.2`` is ``((">=", "0.21.6"), ("<", "0.23.2"))``;
    a closing version (``FFmpeg 8.0``) or a CPE version field is ``(("=", "8.0"),)``.
    """
    text = str(ref or "").strip()
    if text.lower().startswith("cpe:"):
        parts = text.lower().split(":")
        index = 5 if text.lower().startswith("cpe:2.3:") else 4
        version = parts[index] if len(parts) > index else ""
        if version in {"", "*", "-"}:
            return None
        update = parts[index + 1] if len(parts) > index + 1 else ""
        # #7491: ``7.6:preview4`` is a build before 7.6, never the 7.6 line.
        return (("=", f"{version}-{update}" if _PRE_RELEASE.fullmatch(update) else version),)
    rest = text[len(_name_part(text)) :]
    bounds = tuple((op, version.rstrip(",;")) for op, version in _RANGE_BOUND.findall(rest.lower()))
    if bounds:
        return bounds
    tokens = text.lower().split()
    if len(tokens) > 1 and _VERSION_TOKEN.fullmatch(tokens[-1]):
        span = _VERSION_SPAN.fullmatch(tokens[-1])
        if span:
            return ((">=", span.group(1)), ("<=", span.group(2)))
        return (("=", tokens[-1]),)
    return None


#: The update field of a CPE that names a build before the release.
_PRE_RELEASE = re.compile(r"(?:dev|alpha|beta|preview|pre|rc)[0-9._-]*")
#: A closing version span ``1.3.0-1.3.3`` (both sides dotted, so ``1.0.0-1`` stays one version).
_VERSION_SPAN = re.compile(r"(v?\d+(?:\.[0-9a-z]+)+)-(v?\d+(?:\.[0-9a-z]+)+)")


_EPOCH_PREFIX = re.compile(r"^\d+:(.+)$")


def _release_tokens(value: str) -> list[str]:
    """The release tokens of a version, its epoch (``7:4.4.2-0ubuntu0``) and ``v`` prefix left out."""
    text = value.strip().lower()
    epoch = _EPOCH_PREFIX.match(text)
    if epoch:
        text = epoch.group(1)
    if text.startswith("v") and text[1:2].isdigit():
        text = text[1:]
    return _TOKEN.findall(text)


def _satisfies(installed: str, op: str, version: str) -> bool:
    if op in {"=", "=="}:
        # ``8.0`` names the 8.0 release line: 8.0 and 8.0.2, never 9.0 nor 8.01.
        want, have = _release_tokens(version), _release_tokens(installed)
        return bool(want) and have[: len(want)] == want
    cmp = ctem_fixed_version.compare_versions(installed, version)
    if cmp is None:
        return False
    return {"<": cmp < 0, "<=": cmp <= 0, ">": cmp > 0, ">=": cmp >= 0, "!=": cmp != 0}.get(op, False)


def version_in_reference(label: str, installed: Iterable[str] | None, ref: str, *, fixed_version: Fixes = None) -> bool:
    """Whether :func:`version_basis` verifies one *installed* version of *label* against *ref*."""
    return bool(version_basis(label, installed, ref, fixed_version=fixed_version))


#: #3162: what verified a hop's version: the reference's own version, its range, the CVE's fix
#: (an installed version below it, for a reference naming no version or an exact one nothing runs),
#: the release the label names, or no version read for the label.
VERSION_BASES: tuple[str, ...] = ("exact", "range", "below_fix", "release_named", "unread")


def _in_range(version: str, bounds: Iterable[tuple[str, str]]) -> bool:
    """Whether *version* is in the range *bounds* state, on one numbering only."""
    return all(_satisfies(version, op, bound) and not versions_of.other_scale(version, bound) for op, bound in bounds)


def _comparable(version: str, bounds: Iterable[tuple[str, str]]) -> bool:
    """Whether *version* compares with each of *bounds*: only then does being outside them prove anything."""
    return all(
        ctem_fixed_version.compare_versions(version, bound) is not None and not versions_of.other_scale(version, bound)
        for _op, bound in bounds
    )


def version_basis(label: str, installed: Iterable[str] | None, ref: str, *, fixed_version: Fixes = None) -> str:
    """How one *installed* version of *label* is the version or in the range *ref* names (#2711 reopened, #3162).

    One of :data:`VERSION_BASES`, ``""`` when none is.

    #2747: a reference that names no version (``Firefox``, ``nginx_plus``) is verified only against
    the CVE's *fixed_version*: an installed version below it. With no fixed version known, nothing
    is compared, so nothing is verified (a KEV CVE never opens a P1 case on a version nobody placed).
    With none, a label that names the reference's version itself (``Microsoft SharePoint Server 2019`` for
    ``SharePoint Server 2019``) is the release named. *installed* ``None``: no version read for the label.
    """
    bounds = reference_versions(ref)
    flaw = flaw_versions(fixed_version)
    known = flaw.known(ref)
    if bounds is None and not known:
        return ""
    if installed is None:
        return "unread"
    versions = [str(v) for v in installed]
    named = bounds is not None and any(op not in {"=", "=="} for op, _ in bounds)
    if named:
        # A range the reference itself states decides, on one numbering only.
        return "range" if any(_in_range(v, bounds or ()) for v in versions) else ""
    runs = [v for v in versions if bounds and all(_satisfies(v, op, version) for op, version in bounds)]
    if known:
        # #6750: the version a reference or a label names is a release, not a patch level: the comparison decides.
        if _own_system(ref, versions):
            return "below_fix" if _own_os_basis(versions, ref, flaw) == "below_fix" else ""
        below = [v for v in versions if flaw.reading(ref, v) == versions_of.BELOW]
        # #3044, #3162: an old exact reference nothing runs says nothing of the running version: ``below_fix`` says so.
        return ("exact" if any(v in runs for v in below) else "below_fix") if below else ""
    if bounds is not None and len(bounds) == 1 and _label_is_release(label, bounds[0][1]):
        return "release_named"
    return "exact" if runs else ""


def _label_is_release(label: str, version: str) -> bool:
    """Whether *label* is the referenced product itself, naming the release *version* (#3162, #5792).

    ``Microsoft SharePoint Server 2019`` is ``SharePoint Server 2019``; a third-party label that only
    mentions the release after ``for`` (``Dell Command | Update for Windows 10``) is never ``Windows 10``.
    The product side is checked by :func:`names_product` before any version is compared.
    """
    return contains_word(version.lower(), label_before_for(str(label or "")).lower())


def below_fix(installed: Iterable[str], fixed_version: Fixes, *, ref: str = "") -> bool:
    """Whether one *installed* version is below the fix of its own release line (#2747, #2777, #6750).

    *ref* is the reference the versions are compared for: its own fixes and ranges alone count.
    """
    flaw = flaw_versions(fixed_version)
    if ref and (_own_system(ref, installed := list(installed)) or is_family_word(ref)):
        return _own_os_basis(installed, ref, flaw) == "below_fix"
    return any(flaw.reading(ref, str(v)) == versions_of.BELOW for v in installed)


@dataclass(frozen=True)
class FlawVersions:
    """The versions the sources state on one flaw, each with the product it is of (#6750).

    *fixes* are every fix known, *named* the ``(product, fix)`` pairs of those a source names the product of, *ranges*
    the ``(name, version)`` of the affected Software (:func:`ctem_version_verdict.stated_ranges`). *software* are the
    references of the signal: they say which other products the flaw is in.
    #7466: *products* are what OpenCTI identifies the affected Software by, *other_rows* the ``(reference, product key,
    version)`` whose installed rows are another product that shares the name (:mod:`product_rows`).
    """

    fixes: tuple[str, ...] = ()
    named: tuple[tuple[str, str], ...] = ()
    ranges: tuple[tuple[str, str], ...] = ()
    software: tuple[str, ...] = ()
    products: tuple[Software, ...] = ()
    other_rows: frozenset[tuple[str, str, str]] = frozenset()
    _read: dict[str, Stated] = field(default_factory=dict, compare=False, repr=False)
    _named: dict[str, tuple[Software, ...]] = field(default_factory=dict, compare=False, repr=False)

    def named_software(self, ref: str) -> tuple[Software, ...]:
        """The identified Software *ref* stands for; read once per reference (#7466).

        A product of the organization's profile stands for the Software of the signal's references that name it.
        """
        held = self._named.get(ref)
        if held is None:
            refs = [ref]
            if self.software and ref not in self.software:
                refs = list(ProductIndex(self.software).matching(ref))
            cpes = [r for r in self.software if r.lower().startswith("cpe:")]
            found = (s for r in refs for s in software_named(r, self.products, cpes))
            held = self._named[ref] = tuple(dict.fromkeys(found))
        return held

    def named_products(self, refs: Iterable[str] = ()) -> NamedProducts:
        """The products the sources name on the flaw (#7547); *refs* are its references when it holds none itself."""
        stated = (name for name, _version in (*self.named, *self.ranges))
        return NamedProducts([*(self.software or refs), *stated, *(s.name for s in self.products)])

    def own_versions(self, ref: str, label: str, reacher: Reacher) -> set[str] | None:
        """The versions *reacher* reports of *label* that may be *ref*'s product; ``None``: no version was read.

        Empty when each is known to be another product's: by its row, or because every Software of *ref* runs on an
        operating system the device does not have.
        """
        versions = reacher.versions.get(label)
        if not versions:
            return versions
        if (system := device_platform(reacher.os_family)) and (named := self.named_software(ref)):
            platforms = {platform_of(s.cpe) for s in named}
            if None not in platforms and system not in platforms:
                return set()
        if not self.other_rows:
            return versions
        key = _key(label)
        return {v for v in versions if (ref, key, v) not in self.other_rows}

    def of(self, ref: str) -> Stated:
        """``(fixes, ranges per product, partial)`` that speak of *ref*; read once per reference.

        *partial*: *ref* covers several of the products (``Windows`` for each of its releases), so a range may be the
        one of another. With no fix known, the version a range ends before is one.
        """
        held = self._read.get(ref)
        if held is None:
            held = self._read[ref] = self._of(ref)
        return held

    def _of(self, ref: str) -> Stated:
        stated: dict[str, list[str]] = {}
        for name, version in self.ranges:
            product, texts = versions_of.stated_ranges(name, version)
            if texts:
                stated.setdefault(product, []).extend(t for t in texts if t not in stated.get(product, ()))
        own, partial = _own_products(ref, list(stated)) if ref else ([], False)
        ranges = {p: stated[p] for p in own}
        fixes = self._fixes(ref) or versions_of.range_ends(ranges)
        return tuple(fixes), ranges, partial

    def _fixes(self, ref: str) -> list[str]:
        if not ref or not (self.named or self.software):
            return list(self.fixes)
        products = list(dict.fromkeys(p for p, _fix in self.named))
        own = set(_own_products(ref, products)[0])
        if own:
            return list(dict.fromkeys(fix for p, fix in self.named if p in own))
        # A fix of another product the flaw is in says nothing of this one.
        system = is_family_word(ref) or systems.bare(ref) is not None
        elsewhere = [r for r in self.software if r != ref]
        others = {p for p in products if system or any(_own_products(r, [p])[0] for r in elsewhere)}
        taken = {fix for p, fix in self.named if p in others}
        left = [fix for fix in self.fixes if fix not in taken]
        if system and any(_product_key(r) != _product_key(ref) for r in elsewhere):
            # #6609: a fix that names no product may be the one of an application: only a build is an OS's own.
            left = [fix for fix in left if versions_of.on_a_build(fix)]
        return left

    def known(self, ref: str) -> bool:
        """Whether a fix or a range that reads as a version speaks of *ref*."""
        fixes, ranges, _partial = self.of(ref)
        return bool(ranges or versions_of.parts_of(fixes))

    def reading(self, ref: str, version: str) -> str:
        """How *version* stands on the flaw for *ref*: the statuses of :mod:`ctem_version_verdict` (pure)."""
        fixes, ranges, partial = self.of(ref)
        system = is_operating_system(ref)
        builds = [v for _op, v in reference_versions(ref) or () if versions_of.on_a_build(v)] if system else []
        if builds and all(versions_of.on_another_build(version, b) for b in builds):
            # #5792: a device on another build does not run the release the reference names.
            return versions_of.NOT_AFFECTED
        release = bool(builds) or (not partial and versions_of.names_release(ranges))
        said = versions_of.verdict(version, fixes, ranges=ranges, partial=partial)
        return versions_of.gate_reading(said, version, fixes, system=system, release=release)


type Stated = tuple[tuple[str, ...], dict[str, list[str]], bool]
#: What a version is compared with: a fix, the fixes, or the fixes and ranges with their products.
type Fixes = str | Sequence[str] | FlawVersions | None


def flaw_versions(fixed_version: Fixes) -> FlawVersions:
    """*fixed_version* as a :class:`FlawVersions`: a bare fix or list names no product."""
    return fixed_version if isinstance(fixed_version, FlawVersions) else FlawVersions(tuple(_fix_list(fixed_version)))


def _product_key(name: str) -> str:
    """The words *name* gives a product, its release kept: the products of one flaw are told apart by it."""
    if family := systems.bare(name):
        return family.casefold()
    text = str(name or "").strip()
    return software_family(text) if text.lower().startswith("cpe:") else " ".join(_TOKEN.findall(text.lower()))


def _own_products(ref: str, products: list[str]) -> tuple[list[str], bool]:
    """``(products, partial)``: those of *products* that *ref* names, and whether it covers several of them.

    The same name first, its release included (``Windows 10 Version 1809``). Else the products *ref* covers
    (``Windows 10`` for each of its releases), else the one it is a longer name of.
    """
    if not products:
        return [], False
    keys = {_product_key(ref), _product_key(versions_of.stated_ranges(ref, "*")[0])}
    same = [p for p in products if _product_key(p) in keys]
    family = software_family(ref)
    wide = is_family_word(family) or (is_os_reference(family) and family in keys)
    if same and not wide:
        return same, False
    sharing = [p for p in products if _shares_word(ref, p)]
    covered = [p for p in sharing if p in same or names_product(ref, p)]
    if covered:
        return covered, len({_product_key(p) for p in covered}) > 1 or not same
    return [p for p in sharing if names_product(p, ref)], False


def _shares_word(ref: str, product: str) -> bool:
    return not set(_TOKEN.findall(ref.lower().replace("_", " "))).isdisjoint(_TOKEN.findall(product.lower()))


def _fix_list(fixed_version: Any) -> list[str]:
    """The fixed versions *fixed_version* holds: one string, or a list of one fix per branch (#2777)."""
    values = fixed_version if isinstance(fixed_version, (list, tuple)) else [fixed_version]
    return list(dict.fromkeys(str(v).strip() for v in values if str(v or "").strip()))


#: Versions an installed software row stores when the source reported none.
_UNKNOWN_VERSIONS: frozenset[str] = frozenset({"", "unknown", "-", "*"})


def _is_repository(category: Any, fields: dict[str, Any]) -> bool:
    """A code repository record (#2628): it runs nothing but the dependencies its SBOM declares."""
    return str(category or "").strip().lower() == "source_code" or (
        str(fields.get("subcategory") or "").strip().lower() == "code_repository"
    )


def _record_products(fields: dict[str, Any], *, category: Any = "") -> dict[str, str]:
    """What a record says it runs: its own software list and the OS family a device reports.

    A code repository runs no product by its own list or a family word (#2628): only the
    dependencies its SBOM declares (the installed software rows ``load_index`` reads).
    """
    out: dict[str, str] = {}
    if _is_repository(category, fields):
        return out
    for item in fields.get("products") or []:
        label = str(item or "").strip()
        if label:
            out.setdefault(_key(label), label)
    os_family = str(fields.get("os_family") or "").strip()
    if os_family:
        out.setdefault(_key(os_family), os_family)
    return out


#: #6299: the reachers and whole indexes in use, by organization and content. Every reader (the gate's shared reads,
#: their resolves, each session, the case views) built its own from the same rows: ctem.one's worker processes
#: held five to ten copies each of an unchanged fleet. Weak: what no reader holds any more goes with the last one.
_SHARED_REACHERS: weakref.WeakValueDictionary[tuple[uuid.UUID, bytes], Reacher] = weakref.WeakValueDictionary()
_SHARED_INDEXES: weakref.WeakValueDictionary[tuple[uuid.UUID, str], PrimaryAssetIndex] = weakref.WeakValueDictionary()


def _shared_index(organization_id: uuid.UUID, index: PrimaryAssetIndex) -> PrimaryAssetIndex:
    """#6299: the index a reader already holds with the content of *index*, else *index* over the shared reachers.

    An unchanged fleet is one index, its matching caches included; a changed one costs the changed assets alone.
    """
    index.share_reachers(organization_id)
    return _SHARED_INDEXES.setdefault((organization_id, index.fingerprint()), index)


async def load_index(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    primary_asset_key: str | None = None,
    software: list[str] | None = None,
) -> PrimaryAssetIndex:
    """Read the assets of *organization_id* that reach a primary asset. Never raises on empty data.

    The loop trace's supporting asset list (UX r2 B4 on #1995) reads a narrower index:
    *primary_asset_key* keeps the links of that primary asset alone, and *software*
    keeps the installed software rows of the products those references name (the
    distinct products are matched first, then only their rows are read), so a cold
    read of 10,000 supporting assets does not pull every installed product of the fleet.
    """
    from app.models.organization_asset import OrganizationAssetSoftware
    from app.models.organization_asset_record import (
        OrganizationAssetGroup,
        OrganizationAssetGroupMember,
        OrganizationAssetRecord,
        OrganizationPrimaryAssetLink,
    )

    link = OrganizationPrimaryAssetLink
    rows = (
        await db.execute(
            select(link.record_id, link.group_id, link.primary_asset_key, link.source, link.roles, link.via).where(
                link.organization_id == organization_id,
                link.removed.is_(False),
                *([link.primary_asset_key == primary_asset_key] if primary_asset_key is not None else []),
            )
        )
    ).all()
    index = PrimaryAssetIndex(loaded=True)
    if not rows:
        return index
    record_links: dict[uuid.UUID, list[tuple[Link, str, str]]] = {}
    group_links: dict[uuid.UUID, list[Link]] = {}
    for record_id, group_id, linked_key, source, roles, via in rows:
        item = Link(str(linked_key), str(source or "manual"), tuple(str(r) for r in roles or ()), str(via or ""))
        if record_id is not None:
            record_links.setdefault(record_id, []).append((item, "asset", ""))
        elif group_id is not None:
            group_links.setdefault(group_id, []).append(item)
    if group_links:
        grp, member = OrganizationAssetGroup, OrganizationAssetGroupMember
        group_rows = (
            await db.execute(
                select(grp.id, grp.name).where(
                    grp.organization_id == organization_id, grp.id == any_(_ids_param("group_ids", group_links))
                )
            )
        ).all()
        names: dict[uuid.UUID, str] = {gid: str(name) for gid, name in group_rows}
        members = (
            await db.execute(
                select(member.group_id, member.record_id)
                .where(member.group_id == any_(_ids_param("member_group_ids", group_links)))
                .limit(MAX_MEMBERS + 1)
            )
        ).all()
        if len(members) > MAX_MEMBERS:
            index.truncated, members = True, members[:MAX_MEMBERS]
        for group_id, record_id in members:
            for item in group_links[group_id]:
                record_links.setdefault(record_id, []).append((item, "asset_group", str(names.get(group_id) or "")))
    rec = OrganizationAssetRecord
    records = (
        await db.execute(
            select(rec.id, rec.asset_id, rec.name, rec.external_id, rec.fields, rec.category).where(
                rec.organization_id == organization_id, rec.id == any_(_ids_param("record_ids", record_links))
            )
        )
    ).all()

    # #5235: the index is built in the CPU lane, never on the event loop: on ctem.one this build (thousands of
    # records, up to MAX_SOFTWARE_ROWS installed rows) held the worker loop 2.5 to 3 s and the signal
    # inbox's recordings, waiting on that loop, ran past their 5 s budget and were left for a retry.
    by_asset, asset_ids = await cpu_lanes.run_in_cpu_lane(
        partial(_reachers_of_records, list(records), record_links), lane="bulk"
    )
    if asset_ids:
        await _read_asset_names(db, organization_id, index, by_asset, asset_ids, narrow=primary_asset_key is not None)
        soft = OrganizationAssetSoftware
        # #6247: ONE array parameter, never an IN list of one bind per asset: on ctem.one the list held
        # about 2,470 ids and the read hit the primary's statement timeout (57014). The array is read
        # through ix_organization_asset_software_org_asset (organization_id, asset_id), which carries the
        # read columns, so the index answers it alone.
        scope = [soft.organization_id == organization_id, soft.asset_id == any_(_ids_param("asset_ids", asset_ids))]
        if software is not None:
            refs = ProductIndex((r for r in software if r), values_are_refs=True)
            products = (await db.execute(select(soft.product_key, soft.product).where(*scope).distinct())).all()
            wanted = sorted({str(key) for key, product in products if product and refs.any_match(str(product))})
            scope.append(
                soft.product_key == any_(bindparam("product_keys", wanted, type_=ARRAY(soft.product_key.type)))
            )
        installed = await _installed_rows(db, organization_id, asset_ids, scope[2:])
        if len(installed) > MAX_SOFTWARE_ROWS:
            index.truncated, installed = True, installed[:MAX_SOFTWARE_ROWS]
        await cpu_lanes.run_in_cpu_lane(partial(_add_installed, by_asset, list(installed)), lane="bulk")
        _add_finding_versions(by_asset, await _endpoint_finding_versions(db, organization_id, asset_ids))
    index.reachers = [r for r in by_asset.values() if r.links]
    # #6299: in the bulk lane, as the build: the digest reads every installed row again.
    return await cpu_lanes.run_in_cpu_lane(partial(_shared_index, organization_id, index), lane="bulk")


#: #6303: the assets one installed software statement reads at most. On ctem.one one statement over
#: about 2,470 assets (a ``SELECT DISTINCT`` sorting every installed row) ran past the statement
#: timeout; a batch is an index-only range scan of ``ix_organization_asset_software_org_asset``.
SOFTWARE_ASSET_BATCH = 250


async def _installed_rows(
    db: AsyncSession, organization_id: uuid.UUID, asset_ids: list[uuid.UUID], extra: list[Any]
) -> list[Any]:
    """#6303: ``(asset_id, product_key, product, version)`` of *asset_ids*, read by batches of
    :data:`SOFTWARE_ASSET_BATCH` assets, at most :data:`MAX_SOFTWARE_ROWS` + 1 rows in all.

    No ``DISTINCT``: the rows differ only by vendor and :func:`_add_installed` folds them, so each
    batch streams from the covering index instead of sorting the fleet's installed rows first. A
    statement that fails raises: the caller says the index is unread, never a partial reach.
    """
    from app.models.organization_asset import OrganizationAssetSoftware

    soft = OrganizationAssetSoftware
    out: list[Any] = []
    for start in range(0, len(asset_ids), SOFTWARE_ASSET_BATCH):
        left = MAX_SOFTWARE_ROWS + 1 - len(out)
        if left <= 0:
            break
        batch = asset_ids[start : start + SOFTWARE_ASSET_BATCH]
        rows = (
            await db.execute(
                select(soft.asset_id, soft.product_key, soft.product, soft.version)
                .where(
                    soft.organization_id == organization_id,
                    soft.asset_id == any_(_ids_param("asset_ids", batch)),
                    *extra,
                )
                .limit(left)
            )
        ).all()
        out.extend(rows)
    return out


def _ids_param(name: str, ids: Iterable[uuid.UUID]) -> Any:
    """#6247: *ids* as one ``uuid[]`` bind parameter (``= ANY(:name)``), so a statement carries one
    parameter whatever the number of assets, groups or records it reads."""
    return bindparam(name, list(ids), type_=ARRAY(UUID(as_uuid=True)))


def _reachers_of_records(
    records: list[Any], record_links: dict[uuid.UUID, list[tuple[Link, str, str]]]
) -> tuple[dict[Any, Reacher], list[uuid.UUID]]:
    """#5235: the reachers of :func:`load_index` built from its record rows, and their asset ids in order. Pure."""
    by_asset: dict[Any, Reacher] = {}
    asset_ids: list[uuid.UUID] = []
    for record_id, asset_id, name, external_id, fields, category in records:
        if asset_id is not None and asset_id not in by_asset:
            asset_ids.append(asset_id)
        holder = by_asset.setdefault(asset_id or record_id, Reacher(name=str(name)))
        holder.keys |= {k for k in (_key(name), _key(external_id), _key((fields or {}).get("hostname"))) if k}
        holder.products.update(_record_products(dict(fields or {}), category=category))
        if _is_repository(category, dict(fields or {})):
            holder.repository = True
        elif not holder.os_family:
            holder.os_family = str((fields or {}).get("os_family") or "").strip()
        holder.os_builds |= os_builds_of(dict(fields or {}))
        for item, kind, through in record_links.get(record_id, []):
            entry = (item, kind, through or str(name))
            if entry not in holder.links:
                holder.links.append(entry)
    return by_asset, asset_ids


#: #6614: the assets one read takes at most as holders of the names of the assets that reach a primary asset
#: (more: said in ``truncated``).
MAX_NAME_HOLDERS = 50000


async def _read_asset_names(
    db: AsyncSession,
    organization_id: uuid.UUID,
    index: PrimaryAssetIndex,
    by_asset: dict[Any, Reacher],
    asset_ids: list[uuid.UUID],
    *,
    narrow: bool = False,
) -> None:
    """#6614: every name of the merged assets *asset_ids*, and the other assets that hold one of them.

    A link sits on one record of a merged asset; a renamed device's other records carry its other names. At most
    three statements whatever the number of assets, each with one array parameter (#6247): the records of the
    assets, the assets holding one of their names (``ix_organization_asset_records_org_name`` and
    ``ix_organization_asset_identifiers_key``), and the records of those that reach no primary asset.
    *narrow*: the index holds the links of one primary asset alone, so a fourth statement says which of the others
    reach another one, and a shared name is read as the whole index reads it.
    """
    from app.models.organization_asset_record import OrganizationAssetIdentifier, OrganizationAssetRecord

    rows = await _asset_record_rows(db, organization_id, asset_ids)
    names = await cpu_lanes.run_in_cpu_lane(partial(_add_asset_records, by_asset, rows), lane="bulk")
    if not names:
        return
    rec, ident = OrganizationAssetRecord, OrganizationAssetIdentifier
    wanted = bindparam("asset_names", names, type_=ARRAY(String))
    holders = (
        await db.execute(
            union(
                select(rec.asset_id).where(
                    rec.organization_id == organization_id, rec.name_key == any_(wanted), rec.asset_id.is_not(None)
                ),
                select(rec.asset_id)
                .join(ident, ident.record_id == rec.id)
                .where(
                    ident.organization_id == organization_id,
                    ident.kind.in_(("fqdn", "hostname")),
                    ident.value == any_(wanted),
                    rec.asset_id.is_not(None),
                ),
            ).limit(MAX_NAME_HOLDERS + 1)
        )
    ).all()
    if len(holders) > MAX_NAME_HOLDERS:
        index.truncated, holders = True, holders[:MAX_NAME_HOLDERS]
    others = [asset_id for (asset_id,) in holders if asset_id not in by_asset]
    if others:
        rows = await _asset_record_rows(db, organization_id, others)
        linked = await _linked_assets(db, organization_id, others) if narrow else set()
        index.namesakes = await cpu_lanes.run_in_cpu_lane(partial(_namesakes_of, rows, linked), lane="bulk")


async def _linked_assets(db: AsyncSession, organization_id: uuid.UUID, asset_ids: list[uuid.UUID]) -> set[uuid.UUID]:
    """#6614: the assets of *asset_ids* a live link reaches, directly or through an asset group."""
    from app.models.organization_asset_record import (
        OrganizationAssetGroupMember,
        OrganizationAssetRecord,
        OrganizationPrimaryAssetLink,
    )

    rec, member, link = OrganizationAssetRecord, OrganizationAssetGroupMember, OrganizationPrimaryAssetLink
    live = (link.organization_id == organization_id, link.removed.is_(False))
    among = rec.asset_id == any_(_ids_param("namesake_asset_ids", asset_ids))
    rows = await db.execute(
        union(
            select(rec.asset_id).join(link, link.record_id == rec.id).where(*live, among),
            select(rec.asset_id)
            .join(member, member.record_id == rec.id)
            .join(link, link.group_id == member.group_id)
            .where(*live, among),
        )
    )
    return {asset_id for (asset_id,) in rows.all()}


async def _asset_record_rows(db: AsyncSession, organization_id: uuid.UUID, asset_ids: list[uuid.UUID]) -> list[Any]:
    """#6614: what names and dates every record of the merged assets *asset_ids*, never its whole ``fields``."""
    from app.models.organization_asset import OrganizationAsset
    from app.models.organization_asset_record import OrganizationAssetRecord

    rec, asset = OrganizationAssetRecord, OrganizationAsset
    return list(
        (
            await db.execute(
                select(
                    rec.asset_id,
                    asset.name.label("asset_name"),
                    asset.fields["criticality"].label("settled_criticality"),
                    rec.name,
                    rec.external_id,
                    rec.last_seen_at,
                    *(rec.fields[name].label(name) for name in _NAMING_FIELDS),
                )
                .join(asset, asset.id == rec.asset_id)
                .where(
                    rec.organization_id == organization_id,
                    rec.asset_id == any_(_ids_param("named_asset_ids", asset_ids)),
                )
            )
        ).all()
    )


#: #6614: the fields :func:`_asset_record_rows` reads, in the order of its rows.
_NAMING_FIELDS: tuple[str, ...] = (
    *("hostname", "device_id", "serial", "mac", "os_family", *_OS_BUILD_FIELDS),
    # #7389: the asset's own level.
    *("criticality", "criticality_derived", "group", "category", "tags"),
)


def _record_names(row: Any) -> tuple[set[str], set[str]]:
    """``(names, identifiers)`` of one row of :func:`_asset_record_rows` (#6614, pure).

    The names are the record's name and hostname. The identifiers are those that tell two assets of one name
    apart: its external id, directory device id, serial and MAC addresses, folded as the gate folds evidence.
    """
    from app.services.inventory.asset_identity import normalize_identifier

    macs = row.mac if isinstance(row.mac, (list, tuple)) else [row.mac]
    found = {f"mac:{m}" for m in (normalize_identifier("mac", v) for v in macs) if m}
    return (
        {_key(row.name), _key(row.hostname)} - {""},
        ({_key(row.external_id), _key(row.device_id), _key(row.serial)} - {""}) | found,
    )


def _add_asset_records(by_asset: dict[Any, Reacher], rows: list[Any]) -> list[str]:
    """#6614: every record of a merged asset read into its reacher, in place; answers the names they hold.

    The keys are those of every record, the name is the merged asset's current one. The OS build is that of the
    most recently seen record that reports one (the records seen at that same moment together), and an OS family
    the linked records lack is read the same way. Links and installed software are left as they are.
    """
    oldest = datetime.min.replace(tzinfo=UTC)
    names: set[str] = set()
    renamed: set[uuid.UUID] = set()
    built: dict[uuid.UUID, datetime] = {}
    newest = sorted(rows, key=lambda r: (r.last_seen_at or oldest, str(r.external_id)), reverse=True)
    for row in newest:
        holder, family = by_asset.get(row.asset_id), _field_text(row.os_family)
        if holder is not None and family and not holder.os_family and not holder.repository:
            holder.os_family = family
            holder.products.setdefault(_key(family), family)
    for row in newest:
        holder = by_asset.get(row.asset_id)
        if holder is None:
            continue
        own, identifiers = _record_names(row)
        names |= own
        holder.keys |= own | ({_key(row.external_id)} - {""})
        holder.identifiers |= identifiers
        _add_level(holder, row)
        if row.asset_name and row.asset_id not in renamed:
            renamed.add(row.asset_id)
            holder.name = str(row.asset_name)
            holder.links = list(
                dict.fromkeys((k, kind, holder.name if kind == "asset" else t) for k, kind, t in holder.links)
            )
        if holder.repository:
            continue
        # #6609: a version is read as its OS writes it, so with the record's OS family, else the asset's.
        fields = {f: getattr(row, f) for f in _OS_BUILD_FIELDS}
        fields["os_family"] = _field_text(row.os_family) or holder.os_family
        seen, builds = row.last_seen_at or oldest, os_builds_of(fields)
        if builds and row.asset_id not in built:
            built[row.asset_id], holder.os_builds = seen, builds
        elif builds and built[row.asset_id] == seen:
            holder.os_builds |= builds
    return sorted(names | _short_hostnames(names))


def _add_level(holder: Reacher, row: Any) -> None:
    """#7389: the level the asset of one record *row* states, read into *holder*.

    The one the field precedence settled for the merged asset; when a derived level is shown over it (#7321), the
    highest its records state.
    """
    from app.services.organization.profile import higher_criticality, stated_criticality

    settled = row.settled_criticality if isinstance(row.settled_criticality, dict) else {}
    if settled and not settled.get("derived"):
        holder.stated = higher_criticality(_field_text(settled))
    else:
        level = {"criticality": _field_text(row.criticality), "criticality_derived": row.criticality_derived}
        holder.stated = higher_criticality(holder.stated, stated_criticality(level))
    tags = tuple(sorted(str(t) for t in row.tags)) if isinstance(row.tags, (list, tuple)) else ()
    category = _field_text(row.category)
    holder.memberships.add(Membership(str(row.name or ""), _field_text(row.group), category, tags))


def _short_hostnames(names: Iterable[str]) -> set[str]:
    """#6614: *names* as the inventory's identifiers store a hostname (``lapt-1`` of ``lapt-1.corp.example``)."""
    from app.services.inventory.asset_identity import normalize_identifier

    return {normalize_identifier("hostname", n) for n in names} - {""}


def _namesakes_of(rows: list[Any], linked: set[uuid.UUID]) -> list[Namesake]:
    """#6614: the :class:`Namesake` of each asset of *rows*, in no read order. Pure."""
    found: dict[uuid.UUID, tuple[str, set[str], set[str]]] = {}
    for row in rows:
        _name, keys, identifiers = found.setdefault(row.asset_id, (str(row.asset_name or row.name), set(), set()))
        own, ids = _record_names(row)
        keys |= own | _short_hostnames([_key(row.hostname)]) | ({_key(row.external_id)} - {""})
        identifiers |= ids
    return [
        Namesake(name, frozenset(keys), frozenset(ids), asset_id in linked)
        for asset_id, (name, keys, ids) in found.items()
    ]


def _add_installed(by_asset: dict[Any, Reacher], installed: list[Any]) -> None:
    """#5235: the installed software rows of :func:`load_index` added to their reachers, in place."""
    for asset_id, product_key, product, version in installed:
        owner = by_asset.get(asset_id)
        if owner is not None and product:
            owner.products.setdefault(str(product_key or _key(product)), str(product))
            if str(version or "").strip().lower() not in _UNKNOWN_VERSIONS:
                owner.versioned.add(str(product))
                owner.versions.setdefault(str(product), set()).add(str(version).strip())


#: What an inventory runs, by name: the installed products, the declared ones and the operating systems.
type NameIndexes = tuple[ProductIndex, ProductIndex, ProductIndex]


def _name_indexes(names: tuple[list[str], list[str], list[str]]) -> NameIndexes:
    installed, declared, reported = names
    return ProductIndex(installed), ProductIndex(declared), ProductIndex(reported)


def inventory_labels(indexes: NameIndexes, refs: Iterable[str]) -> device_versions.Labels:
    """The names of the inventory *refs* may name, by where they are read (#7269, pure)."""
    installed, declared, reported = indexes
    products: dict[str, None] = {}
    listed: dict[str, None] = {}
    families: dict[str, None] = {}
    by_ref: dict[str, frozenset[str]] = {}
    system = False
    for ref in dict.fromkeys(r for r in refs if str(r or "").strip()):
        family = is_family_word(ref)
        system = system or family or systems.named(ref) is not None
        own: list[str] = []
        for index, into in ((installed, products), (declared, listed)):
            # A bare system runs by what the device reports of it, never by a product whose name holds its word.
            kept = [label for label in index.matching(ref) if not family or systems.named(label) is not None]
            into.update(dict.fromkeys(kept))
            own += kept
        found = reported.matching(ref)
        families.update(dict.fromkeys(found))
        if own or found:
            by_ref[ref] = frozenset([*own, *found])
    return device_versions.Labels(
        tuple(sorted(products)), tuple(sorted(listed)), tuple(sorted(families)), system, by_ref
    )


def identity_keys(ref: str, labels: Iterable[str]) -> tuple[str, ...]:
    """The product keys of the inventory *labels* whose identity decides whether *ref* names them (#7466, pure).

    None for an operating system or a generic word, which have their own rules, nor for a label that names both the
    vendor and the product of a CPE.
    """
    if not ref or is_family_word(ref) or is_generic_word(ref) or systems.named(ref) is not None:
        return ()
    return tuple(sorted({_key(label)[:200] for label in labels if match_kind(ref, label) != "cpe"}))


def _group_reacher(number: int, group: device_versions.DeviceGroup) -> Reacher:
    """*group* as one device of the index, so the rule of a linked device judges it."""
    out = Reacher(name=str(number), repository=group.repository)
    installed = [(number, label, label, v) for kind, label, v in group.rows if kind == device_versions.INSTALLED]
    _add_installed({number: out}, installed)
    if not group.repository:
        for kind, label, _version in group.rows:
            if kind == device_versions.DECLARED:
                out.products.setdefault(_key(label), label)
        if group.os_family:
            out.os_family = group.os_family
            out.products.setdefault(_key(group.os_family), group.os_family)
        out.os_builds = os_builds_of(
            {"os_family": group.os_family, "os_version": group.os_version, "os_build": group.os_build}
        )
    out.links = [(Link("device", "manual"), "asset", str(number))]
    return out


type _Groups = list[device_versions.DeviceGroup]


def judge_groups(
    groups: Sequence[device_versions.DeviceGroup], refs: list[str], flaw: Fixes, by_ref: Mapping[str, frozenset[str]]
) -> tuple[_Groups, _Groups, _Groups]:
    """``(below the fix, not proven, fixed)``: the *groups* that run what *refs* name (#7269, pure).

    A device is judged on the first product of the CVE it runs, as :meth:`PrimaryAssetIndex.reach` judges a linked one;
    one below the fix of any other product of the CVE is below the fix too.
    """
    index = PrimaryAssetIndex(loaded=True, reachers=[_group_reacher(n, g) for n, g in enumerate(groups)])
    first = {int(hop["through"]): hop for hop in index.reach(refs, fixed_version=flaw)}
    below = {n for n, hop in first.items() if hop["version_verified"]}
    if len(by_ref) > 1:
        judge = _Judge(index, refs, flaw_versions(flaw))
        # #7491: one reading per product and set of inventory names, on every reference of the product.
        products: dict[tuple[frozenset[str], int | str], list[str]] = {}
        for ref, labels in by_ref.items():
            if ref not in judge.silent:
                same = judge.products.get(ref)
                products.setdefault((labels, id(same) if same else ref), []).append(ref)
        for named in products.values():
            for reacher, matched in index._matching(named, None):
                n = int(reacher.name)
                if n in below or not matched or (judge.os_only and reacher.repository):
                    continue
                if judge.verdict(reacher, matched).basis:
                    below.add(n)
    fixed = {n for n, hop in first.items() if n not in below and hop["version_not_affected"]}
    return (
        [groups[n] for n in sorted(below)],
        [groups[n] for n in sorted(first.keys() - below - fixed)],
        [groups[n] for n in sorted(fixed)],
    )


async def compare_devices(
    db: AsyncSession,
    organization_id: uuid.UUID,
    held: device_versions.InventoryDevices,
    refs: list[str],
    flaw: Fixes,
    *,
    only: dict[uuid.UUID, str] | None = None,
) -> tuple[device_versions.DeviceCheck, tuple[Any, ...]]:
    """The check of every inventory device running what *refs* name, and the profile rows of those below the fix (#7269).

    *only*: the devices the signal names, by asset id: they alone are compared, and one whose product the inventory
    does not list is not proven.
    """
    if held.cut:
        return device_versions.DeviceCheck(unread=f"more than {device_versions.MAX_NAMES} product names"), ()
    if held.indexes is None:
        held.indexes = await cpu_lanes.run_in_cpu_lane(partial(_name_indexes, held.names_read), lane="bulk")
    labels = await cpu_lanes.run_in_cpu_lane(partial(inventory_labels, held.indexes, refs), lane="bulk")
    groups = await device_versions.read_groups(
        db, organization_id, held, labels, tuple(only) if only is not None else None
    )
    if isinstance(flaw, FlawVersions):
        # #7466: the devices linked to no primary asset run products the link index does not hold.
        keys_of = {ref: identity_keys(ref, names) for ref, names in labels.by_ref.items()}
        named = {ref: flaw.named_software(ref) for ref, keys in keys_of.items() if keys}
        others = await product_rows.other_products(db, organization_id, keys_of, named)
        flaw = replace(flaw, other_rows=flaw.other_rows | frozenset(others))
    most = device_versions.MAX_GROUPS
    below, unproven, fixed = await cpu_lanes.run_in_cpu_lane(
        partial(judge_groups, groups[:most], refs, flaw, labels.by_ref), lane="bulk"
    )
    total = sum(g.count for g in unproven)
    names = await device_versions.names_of(
        db, held, device_versions.first_devices(unproven, device_versions.NAMES_KEPT)
    )
    if only is not None:
        judged = {asset_id for g in (*below, *unproven, *fixed) for _rank, asset_id in g.devices}
        silent = [name for asset_id, name in only.items() if asset_id not in judged]
        names, total = [*names, *silent], total + len(silent)
    entries = await device_versions.entries_of(
        db, organization_id, held, device_versions.first_devices(below, device_versions.DEVICES_KEPT)
    )
    check = device_versions.DeviceCheck(
        exposed=tuple(dict.fromkeys(str(entry.name) for entry in entries)),
        exposed_total=sum(g.count for g in below),
        unproven=tuple(names),
        unproven_total=total,
        unread=f"more than {most} groups of devices" if len(groups) > most else "",
        compared=sum(g.count for g in (*below, *unproven, *fixed)),
    )
    return check, entries


#: #5700: the endpoint finding versions :func:`load_index` reads at most (open CVE findings with a version).
MAX_FINDING_VERSIONS = 20000


def endpoint_finding_providers() -> frozenset[str]:
    """#5700: the sources whose vulnerability findings read the running version on the device (``mdm``, ``edr``)."""
    from app.services.inventory.asset_identity import BUILTIN_SOURCE_CLASSES

    return frozenset(s for s, cls in BUILTIN_SOURCE_CLASSES.items() if cls in {"mdm", "edr"})


async def _endpoint_finding_versions(
    db: AsyncSession, organization_id: uuid.UUID, asset_ids: list[uuid.UUID]
) -> list[Any]:
    """#5700: ``(asset_id, cve, installed_version)`` of the open endpoint CVE findings on *asset_ids*.

    #6303: read by batches of :data:`SOFTWARE_ASSET_BATCH` assets with no ``DISTINCT``
    (:func:`_add_finding_versions` folds the rows). The batch and its share of the cap bound each statement;
    ``ix_exposure_findings_open_versions`` answers it, from the index alone where VACUUM has passed since the
    last sync (a sync rewrites every open row, whose versions are then read in the table).
    One ``DISTINCT`` over about 2,470 assets read every finding of the fleet's devices and hit the
    statement timeout on ctem.one. The cap is shared out: a batch takes at most an equal part of what
    is left, so a capped read holds some versions of every batch, never all of the first assets' alone.
    """
    from app.models.exposure_finding import ExposureFinding

    ef = ExposureFinding
    providers = sorted(endpoint_finding_providers())
    batches = [asset_ids[i : i + SOFTWARE_ASSET_BATCH] for i in range(0, len(asset_ids), SOFTWARE_ASSET_BATCH)]
    out: list[Any] = []
    for done, batch in enumerate(batches):
        share = -(-(MAX_FINDING_VERSIONS - len(out)) // (len(batches) - done))
        rows = (
            await db.execute(
                select(ef.asset_id, ef.finding_key, ef.installed_version)
                .where(
                    ef.organization_id == organization_id,
                    ef.asset_id == any_(_ids_param("finding_asset_ids", batch)),
                    # Written in the statement, never bound: the partial index serves a generic plan too.
                    ef.kind == literal("vulnerability", literal_execute=True),
                    ef.state == literal("open", literal_execute=True),
                    ef.source_provider.in_(providers),
                    ef.installed_version.is_not(None),
                    ef.finding_key.like("CVE-%"),
                )
                .limit(share)
            )
        ).all()
        out.extend(rows)
    return out


def _add_finding_versions(by_asset: dict[Any, Reacher], rows: list[Any]) -> None:
    """#5700: the running versions endpoint findings recorded, added to their reachers by CVE, in place."""
    for asset_id, cve, version in rows:
        owner = by_asset.get(asset_id)
        text = str(version or "").strip()
        if owner is None or not cve or text.lower() in _UNKNOWN_VERSIONS:
            continue
        owner.cve_versions.setdefault(str(cve).strip().upper(), set()).add(text)


#: Largest page of supporting assets one read answers.
SUPPORTERS_PAGE_MAX = 200
#: The asset criticality scale, lowest first: a descending sort on criticality reads the highest first.
_CRITICALITY_RANK: tuple[str, ...] = ("unknown", "low", "medium", "high", "very_high")
#: The orders a page of supporting assets can be read in.
SUPPORTERS_SORTS: tuple[str, ...] = ("name", "criticality")


async def primary_asset_supporters(
    db: AsyncSession,
    organization_id: uuid.UUID,
    primary_asset: str,
    *,
    q: str = "",
    offset: int = 0,
    limit: int = 50,
    through: tuple[str, ...] = (),
    sources: tuple[str, ...] = (),
    sort: str = "name",
    descending: bool = False,
) -> dict[str, Any]:
    """The inventory records that support *primary_asset*, paged, searched, filtered and sorted on the server (#1980 S2).

    ``through`` keeps the rows reaching it that way (``asset``, ``asset_group``),
    ``sources`` the rows of those link sources; ``sort`` is ``name`` or
    ``criticality`` (``descending`` reads the highest first).

    One row per (record, link): a record linked directly (``through_kind``
    ``asset``) or as a member of a linked group (``asset_group``, ``through``
    the group's name), with the link's source, roles, inherited security needs
    and ``via``. A person's removal (``removed``) is left out. ``total`` is the
    count of every row the search keeps; ``counts`` splits the rows of the whole
    primary asset (search ignored) by how they reach it and by source.
    """
    from sqlalchemy import case, func, literal, or_, union_all

    from app.models.organization_asset import OrganizationAsset
    from app.models.organization_asset_record import (
        OrganizationAssetGroup,
        OrganizationAssetGroupMember,
        OrganizationAssetRecord,
        OrganizationPrimaryAssetLink,
    )

    rec, link, member, grp = (
        OrganizationAssetRecord,
        OrganizationPrimaryAssetLink,
        OrganizationAssetGroupMember,
        OrganizationAssetGroup,
    )
    key = _key(primary_asset)[:200]
    limit, offset = max(1, min(int(limit or 50), SUPPORTERS_PAGE_MAX)), max(0, int(offset or 0))
    live = (link.organization_id == organization_id, link.primary_asset_key == key, link.removed.is_(False))
    # #7321: a derived level is read as the merge settled it for the asset, so a typed one stands.
    asset = OrganizationAsset
    derived = rec.fields["criticality_derived"]["declared"].astext.is_not(None)
    level = case((derived, asset.fields["criticality"]["value"].astext), else_=rec.criticality)
    direct = (
        select(
            rec.id.label("record_id"),
            rec.asset_id.label("asset_id"),
            rec.name.label("name"),
            rec.name_key.label("name_key"),
            rec.category.label("category"),
            level.label("criticality"),
            literal("asset").label("through_kind"),
            literal("").label("through"),
            link.source.label("source"),
            link.roles.label("roles"),
            link.inherited_needs.label("inherited_needs"),
            link.via.label("via"),
        )
        .join(rec, rec.id == link.record_id)
        .outerjoin(asset, asset.id == rec.asset_id)
        .where(*live, rec.organization_id == organization_id)
    )
    grouped = (
        select(
            rec.id.label("record_id"),
            rec.asset_id.label("asset_id"),
            rec.name.label("name"),
            rec.name_key.label("name_key"),
            rec.category.label("category"),
            level.label("criticality"),
            literal("asset_group").label("through_kind"),
            grp.name.label("through"),
            link.source.label("source"),
            link.roles.label("roles"),
            link.inherited_needs.label("inherited_needs"),
            link.via.label("via"),
        )
        .join(grp, grp.id == link.group_id)
        .join(member, member.group_id == grp.id)
        .join(rec, rec.id == member.record_id)
        .outerjoin(asset, asset.id == rec.asset_id)
        .where(*live, rec.organization_id == organization_id)
    )
    rows = union_all(direct, grouped).subquery()
    by = (
        await db.execute(
            select(rows.c.through_kind, rows.c.source, func.count()).group_by(rows.c.through_kind, rows.c.source)
        )
    ).all()
    counts: dict[str, dict[str, int]] = {"through": {}, "source": {}}
    for kind, source, count in by:
        counts["through"][str(kind)] = counts["through"].get(str(kind), 0) + int(count)
        counts["source"][str(source or "manual")] = counts["source"].get(str(source or "manual"), 0) + int(count)
    page = select(rows)
    wanted = _key(q)
    if wanted:
        like = f"%{wanted.replace('%', '').replace('_', '')}%"
        page = page.where(or_(rows.c.name_key.like(like), func.lower(rows.c.through).like(like)))
    if through:
        page = page.where(rows.c.through_kind.in_(list(through)))
    if sources:
        page = page.where(func.coalesce(rows.c.source, "manual").in_(list(sources)))
    total = (await db.execute(select(func.count()).select_from(page.subquery()))).scalar() or 0
    name_order: list[Any] = [rows.c.name_key, rows.c.through_kind, rows.c.through, rows.c.record_id]
    order: list[Any]
    if sort == "criticality":
        rank = case(
            {level: index for index, level in enumerate(_CRITICALITY_RANK)},
            value=func.coalesce(rows.c.criticality, "unknown"),
            else_=0,
        )
        order = [rank.desc() if descending else rank.asc(), *name_order]
    else:
        order = [c.desc() for c in name_order] if descending else name_order
    items = (await db.execute(page.order_by(*order).offset(offset).limit(limit))).all()
    return {
        "items": [
            {
                "record_id": str(r.record_id),
                "asset_id": str(r.asset_id) if r.asset_id else None,
                "name": str(r.name),
                "category": str(r.category or ""),
                "criticality": str(r.criticality or "unknown"),
                "through_kind": str(r.through_kind),
                "through": str(r.through or ""),
                "source": str(r.source or "manual"),
                "roles": [str(x) for x in r.roles or ()],
                "inherited_needs": {str(k): str(v) for k, v in (r.inherited_needs or {}).items()},
                "via": str(r.via or ""),
            }
            for r in items
        ],
        "total": int(total),
        "offset": offset,
        "limit": limit,
        "counts": {"total": sum(counts["through"].values()), **counts},
    }


async def asset_primary_assets(
    db: AsyncSession, organization_id: uuid.UUID, asset_id: uuid.UUID
) -> list[dict[str, Any]]:
    """The primary assets an inventory asset supports, with the role and how (#1591, S3).

    Each entry: ``{primary_asset, through, through_kind, source, roles, via}``;
    the agent tools and the asset page read it.
    """
    from app.models.organization_asset_record import (
        OrganizationAssetGroup,
        OrganizationAssetGroupMember,
        OrganizationAssetRecord,
        OrganizationPrimaryAssetLink,
    )

    rec, link, member, grp = (
        OrganizationAssetRecord,
        OrganizationPrimaryAssetLink,
        OrganizationAssetGroupMember,
        OrganizationAssetGroup,
    )
    direct = (
        await db.execute(
            select(link.primary_asset_key, link.source, link.roles, link.via, rec.name)
            .join(rec, rec.id == link.record_id)
            .where(link.organization_id == organization_id, rec.asset_id == asset_id, link.removed.is_(False))
        )
    ).all()
    grouped = (
        await db.execute(
            select(link.primary_asset_key, link.source, link.roles, link.via, grp.name)
            .join(grp, grp.id == link.group_id)
            .join(member, member.group_id == grp.id)
            .join(rec, rec.id == member.record_id)
            .where(link.organization_id == organization_id, rec.asset_id == asset_id, link.removed.is_(False))
        )
    ).all()
    out: dict[tuple[str, str, str], dict[str, Any]] = {}
    for kind, rows in (("asset", direct), ("asset_group", grouped)):
        for primary_asset_key, source, roles, via, through in rows:
            out.setdefault(
                (str(primary_asset_key), str(through), str(source)),
                {
                    "primary_asset": str(primary_asset_key),
                    "through": str(through),
                    "through_kind": kind,
                    "source": str(source),
                    "roles": [str(r) for r in roles or ()],
                    "via": str(via or ""),
                },
            )
    return sorted(out.values(), key=lambda e: (e["primary_asset"], e["through_kind"], e["through"]))
