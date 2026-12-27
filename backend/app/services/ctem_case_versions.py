# SPDX-License-Identifier: Apache-2.0

"""CTEM Cases: the versions a case's product runs on the organization's assets (#1252).

The running version of an upgrade case comes from the asset inventory (the
canonical asset store of #1178, ``organization_asset_software``), never from a
version typed in the software inventory. An operating system case (``Microsoft Windows``)
also reads the assets' ``os_family`` and ``os_version`` fields, where Intune,
Defender and OpenAEV put the OS (#1430). This module answers, for one case:

- the versions of the case's product seen across the assets, with the number
  of assets running each and the sources that report it;
- against the case's fixed version when it is known, how many assets are still
  below it and how many already run it or later (an ``unknown`` or unreadable
  version is counted apart, never guessed below or above); each asset is
  counted once in these totals, even when it runs several versions;
- when the fixed version is unknown, the sources that were checked for it.

Rows are grouped by version and platform (the asset's ``os_family``, #1572):
many products ship a different fixed build per platform, so each asset is
compared with the fixed version of its own platform. A generic fixed version
(no platform named) over assets of several platforms is ``platform_unverified``:
an asset that is not below it reads ``not_comparable`` ("fix not known for this
platform") and the case never leaves scope on the inventory.

:func:`running_versions` is pure (testable); :func:`read_running_versions`
feeds it from the store with one grouped read. Version order is the generic
scheme of ``ctem_fixed_version``.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import TYPE_CHECKING, Any, NamedTuple, cast

from sqlalchemy import ColumnElement, Select, and_, false, func, literal_column, not_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.organization_asset import OrganizationAsset, OrganizationAssetSoftware, OrganizationSoftware
from app.services import ctem_case_gate_products as gate_products
from app.services import ctem_case_plan_reads as plan_reads
from app.services import ctem_fixed_version as fixed_versions
from app.services import ctem_version_verdict as verdicts
from app.services.ctem_program_names import joined, program_key, program_words

if TYPE_CHECKING:
    from app.services.ctem_case_signal_devices import SignalNames

logger = logging.getLogger(__name__)

#: The sources a fixed version is looked for in, in order, named when none answered.
FIXED_VERSION_SOURCES: tuple[str, ...] = (
    "OpenCTI Software that remediates the vulnerabilities",
    "course of action naming a version",
)
#: The most version rows a case answers; the rest are counted in ``more_versions``.
MAX_VERSIONS = 50
#: The most affected asset rows a case answers; the rest are counted in ``more_assets``.
MAX_ASSETS = 500
#: The most software rows the every-asset read of a patch case loads (newest reading per asset and product).
MAX_INVENTORY_JOIN_ROWS = 20_000
#: The most asset ids a version row carries; the rest are counted in ``more_asset_ids``.
MAX_ROW_ASSET_IDS = 20
#: The most other versions one asset lists in ``also_reported`` (#4415).
MAX_ALSO_REPORTED = 20
#: The most assets a patch case answer names in its ``also_reported`` map; the rest are counted in
#: ``more_also_reported`` (#4415).
MAX_ALSO_REPORTED_ASSETS = 50
UNKNOWN = "unknown"
#: #6661: set on a patch case's answer when the products the scope gate verified could not be read.
GATE_NOT_READ = "gate_not_read"
#: Why an asset whose platform has no applicable fixed version is not compared (#1572).
FIX_NOT_KNOWN_FOR_PLATFORM = "fix not known for this platform"
#: Why a version on a release line no fix names is not compared (#3954): it stays to validate.
FIX_NOT_KNOWN_FOR_LINE = "fix not known for this release line"
#: Said on every answer: an asset running several versions is counted in each of their rows.
VERSION_ROWS_NOTE = "version rows may sum above asset_count: an asset running several versions is counted in each row"
_RANK = {"below_fixed": 0, "not_comparable": 1, "fixed": 2, "not_affected": 3}


def _decides(status: str | None, held: str | None, *, defers: bool, held_defers: bool) -> bool:
    """Whether one more product's *status* replaces the one *held* on the device: the worst wins (pure).

    #6757: a product with no known fix (*defers*, ``ctem_case_gate_products``) never replaces the verdict of another
    product, and any other product replaces its own.
    """
    if status not in _RANK:
        return False
    if held is None or defers is not held_defers:
        return held is None or held_defers
    return _RANK[status] < _RANK[held]


#: The status of a version outside every vulnerable range its case's advisories name (#4360).
NOT_AFFECTED = "not_affected"
#: A package identity name: dotted segments, no space (``Microsoft.MicrosoftEdge.Stable``), the
#: ``raw_product`` of a Store package registration (:mod:`app.services.software_names`, #4148).
PACKAGE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*(?:\.[A-Za-z0-9][A-Za-z0-9-]*)+$")


def is_package_identity(value: Any) -> bool:
    """Whether *value* is a package identity name, as a Store package registration reports its product."""
    return bool(PACKAGE_ID.match(str(value or "").strip()))


def asset_verdict(
    seen: Iterable[tuple[str, str, str | None]], *, highest: bool
) -> tuple[str | None, str | None, str | None]:
    """``(status, reason, deciding version)`` of one asset from its ``(version, status, reason)`` readings (pure).

    Without *highest*, the worst status wins (below_fixed, then not_comparable, then fixed): the
    rows come from readings of different dates or sources, and one still below the fix is exposure.
    With *highest* (#4183), the rows are ONE reading of the asset (its newest, :func:`newest_readings`):
    one product reported twice by one sync, such as a Store package registration next to the Win32
    install, is the version that runs, the highest parsed one; the other rows stay listed. An asset
    with no parsed version keeps the worst status. The deciding version is named only under *highest*.
    """
    status: str | None = None
    reason: str | None = None
    rows = list(seen)
    if highest:
        parsed = [(key, r) for r in rows if (key := fixed_versions.parse_version(r[0])) is not None]
        if parsed:
            top = max(parsed, key=lambda p: p[0])[1]
            return top[1], top[2], top[0]
    for _version, row_status, row_reason in rows:
        if status is None or _RANK[row_status] < _RANK[status]:
            status, reason = row_status, row_reason
    return status, reason, None


def _key(value: str | None) -> str:
    return " ".join(str(value or "").split()).casefold()


#: Company-form words a publisher name ends with in device inventories (``Google LLC``,
#: ``Microsoft Corporation``), dropped before a vendor is compared with a case label (#1736).
PUBLISHER_SUFFIXES: frozenset[str] = frozenset(
    {
        "inc",
        "inc.",
        "incorporated",
        "llc",
        "l.l.c.",
        "ltd",
        "ltd.",
        "limited",
        "corp",
        "corp.",
        "corporation",
        "co",
        "co.",
        "company",
        "gmbh",
        "ag",
        "sa",
        "s.a.",
        "sas",
        "bv",
        "b.v.",
        "nv",
        "plc",
        "oy",
        "ab",
        "as",
        "srl",
        "pty",
        "kk",
    }
)


def publisher_key(value: str | None) -> str:
    """A publisher folded without its company form and commas: ``Google, LLC`` reads ``google`` (#1736).

    A package signing certificate subject (``CN=Microsoft Corporation, O=Microsoft Corporation, ...``,
    what Intune reports for a Store app) folds to the publisher it names (#4148): ``microsoft``.
    """
    from app.services.software_names import certificate_vendor

    named = certificate_vendor(value)
    # A row with no publisher has none: ``str(None)`` read as a publisher called "none" (#6694).
    words = _key(str((value if named is None else named) or "").replace(",", " ")).split()
    while len(words) > 1 and words[-1] in PUBLISHER_SUFFIXES:
        words.pop()
    return " ".join(words)


#: Architecture words a device inventory appends to a product name (``Mozilla Firefox (x64 en-US)``, #2748).
_ARCH_WORDS: frozenset[str] = frozenset(
    {
        "x64",
        "x86",
        "x86_64",
        "x86-64",
        "amd64",
        "arm64",
        "aarch64",
        "ia64",
        "win32",
        "win64",
        "32-bit",
        "64-bit",
        "32bit",
        "64bit",
    }
)
#: A dotted version (``7.2.6``), never a bare integer: ``Windows 11`` or ``Office 2019`` name a product (#2748).
_DOTTED_VERSION = re.compile(r"^v?\d+(?:\.\d+){1,3}$")
#: A language tag with its region or script (``en-us``, ``zh-hant``), stripped inside a qualifier group only:
#: a bare trailing ``wi-fi`` is a product word.
_REGION_LOCALE = re.compile(r"^[a-z]{2,3}-(?:[a-z]{2}|[a-z]{4}|\d{3})$")
#: A bare language tag (``fr``), stripped only inside a qualifier group that also names an architecture,
#: a region tag or a version.
_LOCALE = re.compile(r"^[a-z]{2,3}$")
_TRAILING_GROUP = re.compile(r"^(.*\S)\s*\(([^()]*)\)$")
#: A trailing platform suffix, spaced or as one underscore key: ``google chrome for linux``,
#: ``litellm_for_mac`` (#5411). Only the last words: ``teams for work client`` keeps its ``for``.
PLATFORM_WORDS: tuple[str, ...] = ("mac", "macos", "linux", "windows", "win", "android", "ios")
_PLATFORM_SUFFIX = re.compile(r"^(.*[^\s_])[\s_]+for[\s_]+(?:" + "|".join(PLATFORM_WORDS) + r")$")


def _trailing_qualifier(word: str) -> bool:
    """A last word dropped outside a group: an architecture or a dotted version."""
    return word in _ARCH_WORDS or bool(_DOTTED_VERSION.match(word))


#: The word a source writes before the version it puts in a product name (``Ollama version 0.40.21``, #5870).
VERSION_WORDS: frozenset[str] = frozenset({"version", "ver", "ver."})


def _without_version_word(head: str) -> str:
    """*head* without a last ``version`` word that introduced a dropped dotted version (#5870).

    Only when a name is left before it: ``Version 1.2`` keeps its word.
    """
    rest, _, word = head.rpartition(" ")
    if rest.strip(" -") and word in VERSION_WORDS:
        return rest.rstrip(" -")
    return head


def _qualifier_group(content: str) -> bool:
    words = [w for w in re.split(r"[\s,;/]+", content) if w]
    strong = [w for w in words if _trailing_qualifier(w) or _REGION_LOCALE.match(w)]
    if not strong:
        return False
    return all(w in strong or _LOCALE.match(w) for w in words)


def product_match_key(product: str | None) -> str:
    """A product folded without its trailing architecture, locale, version and platform qualifiers (pure, #2748).

    Device inventories put them in the product name, one product per variant:
    ``Mozilla Thunderbird (x64 fr)``, ``Mozilla Firefox (x64 en-US)``, ``Notepad++ (64-bit x64)``,
    ``Oracle VirtualBox 7.2.6 (x64)`` all fold to the product (``mozilla thunderbird``,
    ``oracle virtualbox``). Only qualifiers at the END are dropped: a parenthesised group made of
    architecture words, language tags and dotted versions (with at least one architecture,
    region tag or version), a bare architecture word or a dotted version. A bare integer stays (``Windows 11``, ``Office 2019``, ``Python 3``), an edition
    word stays (``Mozilla Thunderbird ESR`` is its own product), a word inside the name is never
    touched (``Windows Defender``), and the fold never empties a name. A trailing ``for <platform>``
    is a qualifier too (#5411), spaced (``Google Chrome for Linux``) or in an underscore key
    (``litellm_for_mac``). A dotted version introduced by the word ``version`` goes with that word
    (#5870): ``Ollama version 0.40.21`` folds to ``ollama``; ``Version Control Tool`` stays.
    """
    key = _key(product)
    while key:
        group = _TRAILING_GROUP.match(key)
        if group and _qualifier_group(group.group(2)):
            key = group.group(1).rstrip(" -")
            continue
        platform = _PLATFORM_SUFFIX.match(key)
        if platform:
            key = platform.group(1).rstrip(" -")
            continue
        head, _, last = key.rpartition(" ")
        if head and (_trailing_qualifier(last) or last == "-"):
            key = head.rstrip(" -") or head
            if _DOTTED_VERSION.match(last):
                key = _without_version_word(key)
            continue
        break
    return key


def product_keys(product_label: str | None) -> tuple[str, ...]:
    """The product keys a case label may stand for: the whole label, then every word suffix of it.

    ``Microsoft Windows`` matches software stored as product ``Microsoft Windows``
    or as vendor ``Microsoft`` and product ``Windows``; ``Node.js Foundation Node.js``
    matches vendor ``Node.js Foundation`` and product ``Node.js`` (#2450): a vendor of
    several words is stripped too. The whole label stays first (the publisher-prefixed
    pattern of :func:`product_filter` reads it), so the read covers every row
    :func:`matches_case` accepts, which still decides. #6694: a name of macOS stands for every name of it.
    """
    label = _key(product_label)
    if not label:
        return ()
    words = label.split(" ")
    keys = tuple(" ".join(words[start:]) for start in range(len(words)))
    if fixed_versions.names_macos_alone(label):
        return tuple(dict.fromkeys((label, *fixed_versions.MACOS_NAMES)))
    return keys


#: Case product labels (folded) that name an operating system, and the ``os_family`` the
#: assets carry for it (``organization_context_microsoft.os_family`` names). Whole labels
#: only: ``Cisco IOS``, ``Google Chrome`` or ``Linux Kernel`` are not an asset's OS (#1430).
OS_FAMILY_LABELS: dict[str, str] = {
    "windows": "Windows",
    "microsoft windows": "Windows",
    "macos": "macOS",
    "apple macos": "macOS",
    "mac os": "macOS",
    "apple mac os": "macOS",
    "mac os x": "macOS",
    "apple mac os x": "macOS",
    "apple ios": "iOS",
    "iphone os": "iOS",
    "apple iphone os": "iOS",
    "ipados": "iPadOS",
    "apple ipados": "iPadOS",
    "android": "Android",
    "google android": "Android",
    "chromeos": "ChromeOS",
    "chrome os": "ChromeOS",
    "google chromeos": "ChromeOS",
    "google chrome os": "ChromeOS",
}


#: #6302: the words an OS product name may carry after its family name (``Windows 11 Version 25H2``,
#: ``windows_server_2022``, ``Windows 10 for x64-based Systems``, ``(Server Core installation)``): a release,
#: build, edition or architecture word. Any other word names another product (``Windows Defender``,
#: ``Microsoft Windows Server Update Services``).
_OS_TAIL = re.compile(
    r"^(?:\d+(?:\.\d+)*|\d{2}h\d|r\d|sp\d|server|version|edition|ltsc|ltsb|for|based|systems|"
    r"(?:x64|x86|arm64|32-bit|64-bit)(?:-based)?|enterprise|pro|professional|home|education|iot|core|"
    r"installation|datacenter|standard|workstations?)$"
)


@lru_cache(maxsize=16384)
def os_family_of(product_label: str | None) -> str | None:
    """The ``os_family`` an operating system case's product stands for, else ``None`` (#1430).

    #6302: a CPE-style label (``windows_11``, ``apple_macos``) and a per-release product name of a CVE
    case (``Windows 11 Version 25H2``, ``Windows Server 2025 (Server Core installation)``) name their
    family too: the family name, optionally behind its publisher, followed only by release, build,
    edition or architecture words (:data:`_OS_TAIL`). #6694: every label ``names_macos`` reads is macOS, and
    ``macOS Server`` is another product (``server`` is an edition of Windows only).
    """
    key = _key(product_label)
    direct = OS_FAMILY_LABELS.get(key)
    if direct or not key:
        return direct
    words = re.sub(r"[()_,]", " ", key).split()
    for size in range(len(words), 0, -1):
        family = OS_FAMILY_LABELS.get(" ".join(words[:size]))
        if family:
            tail = words[size:]
            if family == "macOS" and "server" in tail:
                return None
            named = all(_OS_TAIL.match(word) for word in tail) or fixed_versions.names_macos(key)
            return family if named else None
    return "macOS" if fixed_versions.names_macos(key) else None


@lru_cache(maxsize=16384)
def windows_release(name: str | None) -> tuple[bool, str] | None:
    """``(whether it is a server, its release number)`` of a product that is Windows itself, else ``None`` (pure, #6721).

    ``windows_11`` and ``Microsoft Windows 11 Version 25H2`` are ``(False, "11")``, ``Windows Server 2012 R2`` is
    ``(True, "2012 r2")``, ``Windows`` is ``(False, "")``. Windows Defender or the Windows SDK are other products.
    """
    key = _key(str(name or "").replace("_", " "))
    if os_family_of(key) != "Windows":
        return None
    words = re.sub(r"[(),]", " ", key).split()
    numbers = [w for w in words if re.fullmatch(r"\d+(?:\.\d+)?", w)][:1]
    service = [w for w in words if re.fullmatch(r"r\d", w)] if numbers else []
    return "server" in words, " ".join([*numbers, *service])


def same_windows(label: str | None, other: str | None) -> bool:
    """Whether two product names are one Windows (pure, #6721): the case's ``Windows`` is every release of it.

    A name that says a release (``Windows 11``) is the same product whatever its version (24H2, 25H2): the build
    says which fix applies. Windows Server and the client releases are two products.
    """
    one, two = windows_release(label), windows_release(other)
    if one is None or two is None:
        return False
    if (False, "") in (one, two):
        return True
    return one[0] == two[0] and ("" in (one[1], two[1]) or one[1] == two[1])


def windows_reading(reading: str | None) -> tuple[bool, str | None]:
    """``(whether a reading is of Windows itself, its build)`` (pure, #6721).

    ``Windows 11 10.0.26300.9974`` is ``(True, "10.0.26300.9974")``; ``Windows 22H2`` and ``Windows unknown`` name no
    build: ``(True, None)``.
    """
    text = str(reading or "")
    build = verdicts.build_of(text)
    name = text.replace(build, " ") if build else re.sub(rf"\s+{UNKNOWN}\s*$", "", text, flags=re.IGNORECASE)
    return windows_release(name) is not None, build


def _build_line(version: Any, width: int) -> tuple[int, ...] | None:
    """The first *width* numeric parts of a dotted *version* (``10.0.26200.9911`` -> ``(10, 0, 26200)``), else ``None``."""
    parts = verdicts.read_version(str(version or ""))[0].split(".")
    if len(parts) < width or not all(p.isdigit() for p in parts[:width]):
        return None
    return tuple(int(p) for p in parts[:width])


def os_assets_by_product(
    assets: Iterable[Mapping[str, Any]], product_fixes: Iterable[tuple[str, Iterable[str]]]
) -> tuple[dict[str, list[Mapping[str, Any]]], list[Mapping[str, Any]]]:
    """#6302: the OS assets of one family placed on the case products whose fix is on their release line (pure).

    *product_fixes* holds ``(product, fixes)`` for the case products of that family. A Windows CVE case keeps
    one fix per release (``Windows 11 Version 24H2`` 10.0.26100.x, ``25H2`` 10.0.26200.x): an asset is
    compared only with the fix of its own build line (the first three parts of a four-part build), so a
    24H2 laptop is never read below the 25H2 fix, nor a 25H2 laptop on the 24H2 fix. An asset on no
    line of the case (another release, an unknown build) is ``unplaced``: its caller reads it not
    comparable, never "product not seen". A single product whose fixes are not builds (macOS 15.7.3)
    takes every asset, as before.
    """
    pairs = [(p, [str(f).strip() for f in fixes if str(f or "").strip()]) for p, fixes in product_fixes]
    every = [f for _p, fixes in pairs for f in fixes]
    builds = any(len(f.split(".")) >= 4 for f in every)
    if len(pairs) < 2 and not builds:
        return {p: list(assets) for p, _f in pairs}, []
    width = 3 if builds else 1
    lines = {p: {line for f in fixes if (line := _build_line(f, width)) is not None} for p, fixes in pairs}
    placed: dict[str, list[Mapping[str, Any]]] = {p: [] for p, _f in pairs}
    unplaced: list[Mapping[str, Any]] = []
    for asset in assets:
        line = _build_line(asset.get("os_version"), width)
        hits = [p for p, own in lines.items() if line is not None and line in own]
        for product in hits:
            placed[product].append(asset)
        if not hits:
            unplaced.append(asset)
    return placed, unplaced


def os_product_fixes(products: Iterable[tuple[str, str | list[str]]]) -> dict[str, list[tuple[str, list[str]]]]:
    """#6302: per ``os_family``, the ``(product, fixes)`` of a patch case's products that name that OS (pure)."""
    out: dict[str, list[tuple[str, list[str]]]] = {}
    for product, fixed in products:
        family = os_family_of(product)
        if family:
            out.setdefault(family, []).append((product, list(fixed) if isinstance(fixed, list) else [fixed]))
    return out


def os_line_filter(products: Iterable[tuple[str, str | list[str]]], product: str) -> tuple[str, ...] | None:
    """#6302: the fixes whose build line an OS asset must be on to count for *product*, ``None`` for no filter (pure)."""
    family = os_family_of(product)
    group = os_product_fixes(products).get(family or "") if family else None
    if not group:
        return None
    fixes = [str(f) for _p, own in group for f in own]
    if len(group) < 2 and not any(len(f.split(".")) >= 4 for f in fixes):
        return None
    return tuple(f for p, own in group if p == product for f in own)


def on_os_lines(assets: Iterable[Mapping[str, Any]], fixes: Iterable[str]) -> list[Mapping[str, Any]]:
    """#6302: the OS *assets* whose build is on the release line of one of *fixes* (pure)."""
    fixes = [str(f).strip() for f in fixes if str(f or "").strip()]
    width = 3 if any(len(f.split(".")) >= 4 for f in fixes) else 1
    lines = {line for f in fixes if (line := _build_line(f, width)) is not None}
    return [a for a in assets if _build_line(a.get("os_version"), width) in lines]


def _platform(value: Any) -> str | None:
    text = " ".join(str(value or "").split())
    return text or None


class CaseFlaw(NamedTuple):
    """What the sources state on the flaws of a case, beside its fixes (#6750)."""

    #: The affected ranges, ``(Software name, version)``, ``()`` unless every flaw of the case states some.
    ranges: tuple[tuple[str, str], ...] = ()
    #: Whether the fix is the version an upgrade asks for: any later one meets it.
    upgrade: bool = False


NO_FLAW = CaseFlaw()
#: The versions one resolver keeps its answer for: the devices of a fleet run far fewer.
_COMPARED_KEPT = 4096


class FixResolver:
    """The fixed version that applies to an asset of one platform (pure, #1572).

    *by_platform* holds ``{platform: version}`` when the remediation names a
    platform; *generic* is the case's single fixed version. With a per-platform
    map, a platform it does not name has no applicable fix. With the generic fix
    alone over assets of several known platforms, the fix is ``unverified``: it
    still tells an asset below it, never one on it.
    """

    def __init__(
        self,
        generic: str | None,
        by_platform: Mapping[str, str] | None,
        platforms: Iterable[str | None],
        *,
        platform_neutral: bool = False,
        lines: Iterable[str] = (),
        ranges: Iterable[Mapping[str, Any]] = (),
        product: str | None = None,
        flaw: CaseFlaw = NO_FLAW,
    ) -> None:
        from app.services.ctem_primary_assets import FlawVersions, is_operating_system

        self._compared: dict[tuple[str, tuple[str, ...]], verdicts.CaseVerdict] = {}
        self.upgrade = flaw.upgrade
        # #6750: the affected ranges stated for the product, read as the gate reads them.
        _fixes, self.stated, self.partial = (
            FlawVersions(ranges=flaw.ranges).of(product) if flaw.ranges and product else ((), {}, False)
        )

        # #6609, #6721: the product is an operating system: its releases are side by side, and the rule is the gate's.
        self.macos = fixed_versions.names_macos(product)
        self.system = self.macos or is_operating_system(product)
        # #4360: the vulnerable ranges of a package case's advisories decide first: a version inside
        # one is below its fix, a version outside every one is not affected, whatever the fix.
        self.ranges = [dict(r) for r in ranges if fixed_versions.parse_range(r.get("range")) is not None]
        # #3954: one fix per release line of the product (Node.js 22.x, 24.x, 26.x); a version is
        # compared with the fix of its own line, and a line no fix names is not comparable.
        self.lines = fixed_versions.fixes_of_product(list(lines))
        if len(self.lines) == 1 and not (generic or "").strip():
            generic = self.lines[0]
        if len(self.lines) < 2:
            self.lines = []
        self.generic = (generic or "").strip() or None if not self.lines else None
        self.by_platform = {
            _key(p): str(v).strip() for p, v in (by_platform or {}).items() if _key(p) and str(v or "").strip()
        }
        known = {_key(p) for p in platforms if p}
        # A patch case's fix is the product's fixed build (#3885): one version whatever the platform.
        self.unverified = (
            bool(self.generic) and not self.by_platform and len(known) > 1 and not platform_neutral and not self.ranges
        )

    @property
    def known(self) -> bool:
        return bool(self.generic or self.by_platform or self.lines or self.ranges)

    @property
    def target(self) -> str | None:
        """The case's upgrade target over its vulnerable ranges (#4441): the highest fix, else ``None``.

        A version on or above it is ``fixed``; a version outside every range but below it is
        :data:`NOT_AFFECTED`, so a row never reads "Fixed or later" beside a fix the case does not target.
        """
        fixes = [str(r.get("fixed_version") or "") for r in self.ranges] + [self.generic or ""]
        known = [f for f in fixes if fixed_versions.parse_version(f) is not None]
        return max(known, key=lambda f: fixed_versions.parse_version(f) or ()) if known else None

    def matching_ranges(self, version: str) -> list[dict[str, Any]]:
        """The vulnerable ranges *version* falls in (#4360), ``[]`` when none or no range is kept."""
        return [r for r in self.ranges if fixed_versions.in_range(version, r.get("range"))]

    def range_fix(self, version: str) -> str | None:
        """The smallest fix that takes *version* out of every vulnerable range (#4360, #4441), else ``None``.

        A fix that another range still names vulnerable is no fix (12.0.1 under ``>= 10.10.1, <= 12.0.1``):
        the row names the next one, so a row never names as its fix a version another row reads below it.
        Without such a fix, the smallest fix of the ranges *version* falls in.
        """
        matching = self.matching_ranges(version)
        if not matching:
            return None
        above = [
            str(r.get("fixed_version") or "")
            for r in self.ranges
            if (fixed_versions.compare_versions(str(r.get("fixed_version") or ""), version) or 0) > 0
        ]
        clear = [f for f in above if not self.matching_ranges(f)]
        return fixed_versions.smallest_fix_above(clear, None) or fixed_versions.smallest_fix_above(
            (r.get("fixed_version") for r in matching), None
        )

    def _past_a_range(self, version: str) -> bool:
        """Whether *version* is on or above the fix of a range whose lower bounds it meets: upgraded out of it."""
        return self.passed_range_fix(version) is not None

    def passed_range_fix(self, version: str) -> str | None:
        """The highest fix of the ranges *version* was upgraded out of (#4360, UX B1), else ``None``.

        A version on or above a range's fix that meets the range's lower bounds is past that range;
        the row names that fix (10.2.8 past ``>=10.0.0,<10.2.7`` names 10.2.7), the highest when
        several ranges are passed (11.0.10 past both 10.x and 11.x names 11.0.10).
        """
        passed: list[str] = []
        for row in self.ranges:
            fix = str(row.get("fixed_version") or "")
            cmp = fixed_versions.compare_versions(version, fix)
            if cmp is None or cmp < 0:
                continue
            lower = [
                (op, bound)
                for terms in fixed_versions.parse_range(row.get("range")) or ()
                for op, bound in terms
                if op in (">=", ">")
            ]
            if all(fixed_versions.in_range(version, f"{op}{bound}") for op, bound in lower):
                passed.append(fix)
        if not passed:
            return None
        return max(passed, key=lambda f: fixed_versions.parse_version(f) or ())

    def line_fix(self, version: str) -> str | None:
        """The fix of *version*'s release line when the fix is kept per line (#3954), else ``None``."""
        return self._verdict(version, self.lines).fix if self.lines else None

    def _verdict(self, version: str, fixes: Iterable[str]) -> verdicts.CaseVerdict:
        asked = (version, tuple(fixes))
        held = self._compared.get(asked)
        if held is None:
            if len(self._compared) >= _COMPARED_KEPT:
                self._compared.clear()
            held = self._compared[asked] = self._compare(*asked)
        return held

    def _compare(self, version: str, fixes: tuple[str, ...]) -> verdicts.CaseVerdict:
        return verdicts.case_verdict(
            version,
            fixes,
            ranges=self.stated,
            partial=self.partial,
            system=self.system,
            own_os=self.macos,
            at_least=self.upgrade,
        )

    @staticmethod
    def build_fix(fixed: str | None) -> bool:
        """Whether *fixed* holds a build number: it applies to its own release line only (#6721)."""
        return verdicts.on_a_build(fixed)

    def status(self, version: str, platform: str | None) -> tuple[str, str | None]:
        """``(status, reason)`` of *version* on *platform*; reason only for a fix not known there."""
        if self.ranges:
            if fixed_versions.parse_version(version) is None:
                return "not_comparable", None
            if self.matching_ranges(version):
                return "below_fixed", None
            # #4441: "fixed" only on or above the case's target; outside every range below it is not affected.
            target = self.target
            on_target = target is not None and (fixed_versions.compare_versions(version, target) or 0) >= 0
            return ("fixed" if on_target and self._past_a_range(version) else NOT_AFFECTED), None
        fixes = self.lines or [self.generic or ""]
        if self.by_platform and not self.lines:
            fixed = self.by_platform.get(_key("macOS" if self.macos else platform))
            if fixed is None:
                return "not_comparable", None if self.macos else FIX_NOT_KNOWN_FOR_PLATFORM
            fixes = [fixed]
        said = self._verdict(version, fixes)
        if said.status == verdicts.UNKNOWN:
            return "not_comparable", FIX_NOT_KNOWN_FOR_LINE if said.no_line else None
        if said.status == verdicts.BELOW:
            return "below_fixed", None
        if self.unverified and not self.macos:
            return "not_comparable", FIX_NOT_KNOWN_FOR_PLATFORM
        return "fixed", None


def status_on_own_line(
    product: str | None, version: str, fixes: Iterable[str], flaw: CaseFlaw = NO_FLAW
) -> tuple[str, str | None, str | None]:
    """``(status, reason, fix)`` of one *version* of *product* against the fix of its own release line (pure, #6694).

    The rule of the inventory reads (:class:`FixResolver`) for a version read elsewhere: a retest, a source's
    finding. *fix* is the one of the version's line, ``None`` when no fix names it: the status is then
    ``not_comparable``, never ``fixed``.
    """
    resolver = _line_resolver(product, tuple(fixes), flaw)
    status, reason = resolver.status(version, None)
    if reason == FIX_NOT_KNOWN_FOR_LINE:
        return status, reason, None
    return status, reason, resolver._verdict(version, resolver.lines or [resolver.generic or ""]).fix


@lru_cache(maxsize=1024)
def _line_resolver(product: str | None, fixes: tuple[str, ...], flaw: CaseFlaw) -> FixResolver:
    """The resolver of one product of a case: its devices share it, with the versions it already compared."""
    known = fixed_versions.fixes_of_product(list(fixes))
    return FixResolver(None, None, (), platform_neutral=True, lines=known, product=product, flaw=flaw)


def os_rows(
    assets: Iterable[Mapping[str, Any]], *, product_label: str | None, skip: Iterable[str] = ()
) -> list[dict[str, Any]]:
    """Software-like rows of the case's OS from the assets' ``os_version`` (pure, #1430).

    *assets* hold ``asset_id``, ``name``, ``os_version``, ``source`` (the source of the
    asset's OS field) and ``seen_at`` (#6723: when the record that gave the build last saw the device).
    An asset in *skip* (already counted by a software row of the product) is left out, so one asset never runs
    the OS twice. #6694: a label naming a macOS release line (``macOS 26``) takes the assets of that line, and
    those whose version cannot be read.
    """
    skipped = {str(a) for a in skip}
    named_line = fixed_versions.macos_named_line(product_label)
    rows: list[dict[str, Any]] = []
    for asset in assets:
        asset_id = str(asset.get("asset_id") or "")
        if not asset_id or asset_id in skipped:
            continue
        if named_line and verdicts.system_line(asset.get("os_version")) not in {None, named_line}:
            continue
        source = str(asset.get("source") or "").strip()
        build = str(asset.get("os_version") or "").strip()
        # #6723: the date of the build; a device whose build is not read has no reading to date.
        dated = {"last_seen": asset["seen_at"]} if build and asset.get("seen_at") else {}
        rows.append(
            {
                "name": asset.get("name"),
                "display": asset.get("display") or asset.get("name"),
                "asset_id": asset_id,
                "asset_ids": [asset_id],
                "vendor": "",
                "product": product_label,
                "version": build or UNKNOWN,
                "platform": _platform(asset.get("os_family")) or os_family_of(product_label),
                "sources": [source] if source else [],
                **dated,
            }
        )
    return rows


def row_matches(product_label: str | None, row: Mapping[str, Any]) -> bool:
    """:func:`matches_case` on an inventory row; ``package`` true (:func:`package_flag`) keeps a package's own name."""
    return matches_case(product_label, row.get("vendor"), row.get("product"), package=bool(row.get("package")))


def matches_case(product_label: str | None, vendor: str | None, product: str | None, *, package: bool = False) -> bool:
    """Whether a software row (vendor, product) is the case's product.

    The publisher is compared without its company form (``Google LLC`` + ``Chrome``
    is ``Google Chrome``), and a product string that starts with its publisher
    (``Google LLC Google Chrome``) is read without it (#1736). The stored product is also read
    without its trailing architecture, locale and version qualifiers (:func:`product_match_key`):
    ``Mozilla Thunderbird (x64 fr)`` and ``Oracle VirtualBox 7.2.6`` are the products
    ``Mozilla Thunderbird`` and ``Oracle VirtualBox`` (#2748). An edition word is not a qualifier:
    ``Mozilla Thunderbird ESR`` stays its own product. The label is never folded: a label that
    names a version (``Python 3.12``) never widens to every row of the product. #6694: a label that names
    macOS and no version is the product of every row that names macOS (``apple`` / ``mac_os``).
    #6720: the name of an installed program is compared without its separators (:mod:`ctem_program_names`:
    ``nodejs`` is ``Node.js``); *package*, a row or a case about a package of a registry, compares it as written.
    """
    label = _key(product_label)
    if not label:
        return False
    return keys_match(label, publisher_key(vendor), _key(product), package=package)


def _publisher_prefixed(label: str, vendor_key: str, product_key: str) -> bool:
    """Whether *product_key* is *label* behind a publisher name (``google llc google chrome``)."""
    if not product_key.endswith(" " + label):
        return False
    prefix = publisher_key(product_key[: -len(label) - 1])
    if not prefix:
        return False
    label_vendor = label.split(" ", 1)[0] if " " in label else ""
    return prefix in {vendor_key, label_vendor} - {""}


def renamed_package_rows(soft: Any) -> tuple[ColumnElement[bool], ...]:
    """Leave out a stored row whose package identity now has another readable name (#4244).

    ``Microsoft.MicrosoftEdge`` (legacy EdgeHTML, 44.x) was stored as ``Microsoft Edge`` before it got
    its own name: until the next sync rewrites it, such a row is not the product its stale name says,
    so it never counts for a Chromium Edge case.
    """
    from app.services.software_names import PACKAGE_NAMES

    stale = [
        and_(func.lower(soft.raw_product) == identity, soft.product_key != _key(name))
        for identity, name in sorted(PACKAGE_NAMES.items())
    ]
    return (not_(or_(*stale)),) if stale else ()


def covered_keys(stored: Iterable[str], keys: tuple[str, ...]) -> tuple[str, ...]:
    """The stored product keys the reads of a case select for *keys* (pure, #6303).

    An exact key, or the label's key behind a word
    (``% key``), before one (``key %``) or between two (``% key %``). #6720: and every stored key that
    writes the program's name otherwise (:func:`_respelled_keys`).
    """
    if not keys:
        return ()
    label = keys[0]
    exact = set(keys)
    tail, head, middle = " " + label, label + " ", " " + label + " "
    macos = fixed_versions.names_macos_alone(label)
    distinct = tuple(dict.fromkeys(stored))
    respelled = _respelled_keys(distinct, keys)
    return tuple(
        k
        for k in distinct
        if k
        and (
            k in exact
            or k in respelled
            or k.endswith(tail)
            or k.startswith(head)
            or middle in k
            or (macos and fixed_versions.names_macos(k))
        )
    )


async def stored_keys_of(db: AsyncSession, organization_id: uuid.UUID, keys: tuple[str, ...]) -> tuple[str, ...]:
    """The organization's stored product keys *keys* stand for (#6303), for :func:`product_filter`.

    The distinct stored keys come from :func:`software_store.stored_product_keys` (one read per
    organization and cache window, shared by concurrent callers, dropped by every writer of the
    installations, #6248), so a case read binds exact keys and never scans the organization's
    software with an unanchored ``LIKE``. A failed read raises: the caller's inventory handling
    says the inventory was not read, never an empty answer.
    """
    from app.services.inventory import software_store

    stored = await software_store.stored_product_keys(db, organization_id)
    return await asyncio.to_thread(covered_keys, stored, keys)


def product_filter(column: Any, stored: tuple[str, ...]) -> ColumnElement[bool]:
    """The product rows a case stands for: those of the *stored* keys :func:`stored_keys_of` answered (#6303).

    An exact ``IN`` the ``(organization_id, product_key, version)`` index serves, never an unanchored ``LIKE``
    that scans every software row of the organization. :func:`matches_case` then keeps only the rows whose
    prefix is a publisher (#1736) and whose trailing words are qualifiers (#2748).
    """
    return column.in_(stored) if stored else false()


def running_versions(
    rows: Iterable[Mapping[str, Any]],
    *,
    product_label: str | None,
    fixed_version: str | None,
    fixed_versions_by_platform: Mapping[str, str] | None = None,
    asset_platforms: Mapping[str, str | None] | None = None,
    with_devices: bool = False,
    platform_neutral: bool = False,
    fixed_lines: Iterable[str] = (),
    one_reading: Iterable[str] = (),
    fixed_ranges: Iterable[Mapping[str, Any]] = (),
    flaw: CaseFlaw = NO_FLAW,
) -> dict[str, Any] | None:
    """The running versions of the case's product (pure); ``None`` when no asset runs it.

    *fixed_ranges* (#4360): ``{range, fixed_version, manifest_path?, scope?}`` per advisory of a
    package case (:func:`signal_fix_ranges`). A version inside a range is ``below_fixed`` (the row
    names the smallest fix of its ranges and the ``manifests`` they come from), a version past a
    range's fix is ``fixed``, any other parsed version is :data:`NOT_AFFECTED`.

    *one_reading* (#4183): the asset ids whose rows are ONE reading (every row tied on the asset's
    newest ``last_seen``, :func:`one_reading_assets`). Such an asset reporting the product at several
    versions takes the status of its highest version (:func:`asset_verdict`); its other versions stay
    in ``versions`` and the device names them in ``also_reported``. Any other asset takes the worst
    status of its versions (#3885).

    *fixed_lines* (#3954): the product's fixes, one per release line; each version is then
    compared with the fix of its own line (the row names it in ``fixed_version``), and a version
    on a line no fix names is ``not_comparable`` with :data:`FIX_NOT_KNOWN_FOR_LINE`.

    *with_devices* adds ``devices``, ``{asset_id: {versions, status, sources}}`` for every
    asset (uncapped): the per-device state :mod:`ctem_case_version_history` compares
    between two recomputes (#1694); it is never served as is.

    *rows* hold one entry per (vendor, product, version) with ``vendor``,
    ``product``, ``version``, ``asset_ids``, ``sources`` and optionally
    ``platform``; *asset_platforms* names the platform (``os_family``) of an
    asset id when the row does not. The answer lists one row per (version,
    platform) with the most assets first and its asset ids (at most
    ``MAX_ROW_ASSET_IDS``); with a fixed version known it counts the assets
    below it, at or above it, and those that cannot be compared. Each asset is
    compared with the fixed version of its own platform (#1572) and counted
    once in those totals: an asset running a version below its fix is below,
    else one that cannot be compared is not comparable, else it is on the fixed
    version, so the totals add up to ``asset_count``, the distinct assets
    running the product.
    """
    platform_of = {str(k): _platform(v) for k, v in (asset_platforms or {}).items()}
    single = {str(a) for a in one_reading}
    merged: dict[tuple[str, str | None], dict[str, Any]] = {}
    for row in rows:
        if not row_matches(product_label, row):
            continue
        version = str(row.get("version") or "").strip() or UNKNOWN
        for asset in (str(a) for a in row.get("asset_ids") or () if a):
            platform = _platform(row.get("platform")) or platform_of.get(asset)
            entry = merged.setdefault(
                (version, platform),
                {"version": version, "platform": platform, "assets": set(), "sources": set(), "manifests": []},
            )
            entry["assets"].add(asset)
            entry["sources"].update(str(s) for s in row.get("sources") or () if s)
            for path in row.get("manifests") or ():
                if path and str(path) not in entry["manifests"]:
                    entry["manifests"].append(str(path))
    if not merged:
        return None
    resolver = FixResolver(
        fixed_version,
        fixed_versions_by_platform,
        (e["platform"] for e in merged.values()),
        platform_neutral=platform_neutral,
        lines=fixed_lines,
        ranges=fixed_ranges,
        product=product_label,
        flaw=flaw,
    )
    # Per asset, its status (:func:`asset_verdict`): the worst of its versions, or within one
    # reading the highest version's.
    asset_seen: dict[str, list[tuple[str, str, str | None]]] = {}
    asset_versions: dict[str, set[str]] = {}
    asset_sources: dict[str, set[str]] = {}
    versions: list[dict[str, Any]] = []
    for entry in merged.values():
        status: str | None = None
        reason: str | None = None
        for asset in entry["assets"]:
            asset_versions.setdefault(asset, set()).add(entry["version"])
            asset_sources.setdefault(asset, set()).update(entry["sources"])
        if resolver.known:
            status, reason = resolver.status(entry["version"], entry["platform"])
            for asset in entry["assets"]:
                asset_seen.setdefault(asset, []).append((entry["version"], status, reason))
        ids = sorted(entry["assets"])
        # #4441: a row outside every range names no fix of its own: the card states the target once.
        row_fix = (
            resolver.range_fix(entry["version"])
            if resolver.ranges
            else resolver.line_fix(entry["version"])
            if resolver.lines
            else resolver.by_platform.get(_key(entry["platform"]))
            if resolver.by_platform
            else None
        )
        versions.append(
            {
                "version": entry["version"],
                "platform": entry["platform"],
                "asset_count": len(ids),
                "asset_ids": ids[:MAX_ROW_ASSET_IDS],
                "more_asset_ids": max(0, len(ids) - MAX_ROW_ASSET_IDS),
                "sources": sorted(entry["sources"]),
                **({"status": status} if status else {}),
                **({"status_reason": reason} if reason else {}),
                **({"fixed_version": row_fix} if row_fix else {}),
                **(_range_row_facts(resolver, entry["version"], entry["manifests"]) if resolver.ranges else {}),
            }
        )
    asset_status: dict[str, str] = {}
    asset_reason: dict[str, str] = {}
    asset_runs: dict[str, str] = {}
    for asset, seen in asset_seen.items():
        verdict, why, runs = asset_verdict(seen, highest=asset in single)
        if verdict:
            asset_status[asset] = verdict
        if why:
            asset_reason[asset] = why
        if runs:
            asset_runs[asset] = runs
    versions.sort(
        key=lambda v: (
            -v["asset_count"],
            fixed_versions.parse_version(v["version"]) is None,
            v["version"],
            v["platform"] or "",
        )
    )
    answer: dict[str, Any] = {
        "product_label": product_label,
        "fixed_version": resolver.generic,
        "versions": versions[:MAX_VERSIONS],
        "more_versions": max(0, len(versions) - MAX_VERSIONS),
        "version_count": len({e["version"] for e in merged.values()}),
        "asset_count": len(asset_versions),
        "assets_multi_version": sum(1 for v in asset_versions.values() if len(v) > 1),
        "version_row_asset_sum": sum(v["asset_count"] for v in versions),
        "version_rows_note": VERSION_ROWS_NOTE,
        "platforms": sorted({e["platform"] for e in merged.values() if e["platform"]}),
        "sources": sorted({s for v in versions for s in v["sources"]}),
    }
    if resolver.lines:
        answer["fixed_lines"] = list(resolver.lines)
    if resolver.ranges:
        answer["fixed_ranges"] = [
            {k: str(r[k]) for k in ("range", "fixed_version", "manifest_path", "scope", "advisory") if r.get(k)}
            for r in resolver.ranges
        ]
        if resolver.target:
            answer["upgrade_target"] = resolver.target
    if resolver.by_platform:
        answer["fixed_versions"] = {
            str(p): str(v).strip()
            for p, v in sorted((fixed_versions_by_platform or {}).items())
            if _key(p) and str(v or "").strip()
        }
    if resolver.known:
        statuses = list(asset_status.values())
        answer["platform_unverified"] = resolver.unverified
        answer["assets_below_fixed"] = statuses.count("below_fixed")
        answer["assets_on_fixed"] = statuses.count("fixed")
        answer["assets_not_comparable"] = statuses.count("not_comparable")
        if resolver.ranges:
            answer["assets_not_affected"] = statuses.count(NOT_AFFECTED)
        answer["assets_fix_not_known_for_platform"] = sum(
            1
            for a, s in asset_status.items()
            if s == "not_comparable" and asset_reason.get(a) == FIX_NOT_KNOWN_FOR_PLATFORM
        )
        if resolver.lines or resolver.build_fix(resolver.generic):
            answer["assets_fix_not_known_for_line"] = sum(
                1
                for a, s in asset_status.items()
                if s == "not_comparable" and asset_reason.get(a) == FIX_NOT_KNOWN_FOR_LINE
            )
    else:
        answer["fixed_version_checked"] = list(FIXED_VERSION_SOURCES)
    if asset_runs:
        answer["assets_status_from_highest_version"] = sum(
            1 for a, v in asset_versions.items() if len(v) > 1 and a in asset_runs
        )
    if with_devices:
        answer["devices"] = {
            asset: {
                "versions": sorted(asset_versions[asset]),
                "status": asset_status.get(asset),
                "sources": sorted(asset_sources.get(asset, ())),
                **_also_reported(asset_versions[asset], asset_runs.get(asset)),
            }
            for asset in sorted(asset_versions)
        }
    return answer


def _range_row_facts(resolver: FixResolver, version: str, own: Iterable[str] = ()) -> dict[str, Any]:
    """The manifests and advisories of one row of a package case (#4360, #4441, #4827).

    *own*: the manifests the inventory row itself names (stored at sync, #4827). A row that names
    them serves them as its ``manifests``, each with the scope of an advisory range of the same
    manifest, and the advisories of the ranges it falls in on those manifests only: a version is
    never attributed to a manifest whose constraint does not resolve to it.

    A row synced before #4827 names none: the advisory-derived manifests are served marked
    ``manifests_inferred`` true, never as the row's source. A version inside ranges names theirs and their
    advisories; a version outside every range names the ranges it was upgraded out of, else every
    manifest of the case's advisories, and no advisory.
    """
    matching = resolver.matching_ranges(version)
    paths = [str(p) for p in own if p]
    if paths:
        scopes = {
            str(r["manifest_path"]): str(r["scope"])
            for r in resolver.ranges
            if r.get("manifest_path") and r.get("scope")
        }
        manifests = [{"manifest_path": p, **({"scope": scopes[p]} if p in scopes else {})} for p in paths]
        mine = [r for r in matching if not r.get("manifest_path") or str(r["manifest_path"]) in paths]
        advisories = list(dict.fromkeys(str(r["advisory"]) for r in mine if r.get("advisory")))
        return {"manifests": manifests, **({"advisories": advisories} if advisories else {})}
    if matching:
        advisories = list(dict.fromkeys(str(r["advisory"]) for r in matching if r.get("advisory")))
        return {**_advisory_manifests(matching), **({"advisories": advisories} if advisories else {})}
    passed = [
        r
        for r in resolver.ranges
        if fixed_versions.compare_versions(version, str(r.get("fixed_version") or "")) in (0, 1)
    ]
    return _advisory_manifests(passed) or _advisory_manifests(resolver.ranges)


def _advisory_manifests(ranges: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """The manifests the advisories name, ``manifests_inferred`` true: a row that names none of its own (#4827)."""
    found = _row_manifests(ranges)
    return {**found, "manifests_inferred": True} if found else {}


def _row_manifests(ranges: Iterable[Mapping[str, Any]]) -> dict[str, list[dict[str, str]]]:
    """``{manifests: [{manifest_path, scope}]}`` of the vulnerable ranges a version falls in (#4360), ``{}`` when none."""
    seen: list[dict[str, str]] = []
    for row in ranges:
        item = {k: str(row[k]) for k in ("manifest_path", "scope") if row.get(k)}
        if item and item not in seen:
            seen.append(item)
    return {"manifests": seen} if seen else {}


def signal_fix_ranges(evidences: Iterable[Mapping[str, Any]]) -> list[dict[str, str]]:
    """One ``{range, fixed_version, manifest_path?, scope?}`` per signal that names a vulnerable range (pure, #4360).

    Dependabot, the GitHub advisory database and GitLab give, per alert, the range of versions
    the advisory affects and its first patched version. The ranges decide only when every
    advisory of the case can be read: as soon as one signal names a fixed version without a
    range, or writes a range no version parser reads (a Maven interval), the answer is ``[]`` and
    the case keeps its comparison with the fixed version, so a version only that advisory covers
    never reads as not affected.
    """
    out: list[dict[str, str]] = []
    for evidence in evidences:
        if not isinstance(evidence, Mapping):
            continue
        text = str(evidence.get("vulnerable_range") or "").strip()
        if not text:
            if str(evidence.get("fixed_version") or "").strip():
                return []
            continue
        if fixed_versions.parse_range(text) is None:
            return []
        row = {"range": text}
        for key in ("fixed_version", "manifest_path", "scope"):
            value = str(evidence.get(key) or "").strip()
            if value:
                row[key] = value
        # #4441: the advisory a below-fix row falls in, its CVE id else its GHSA id.
        advisory = str(evidence.get("cve_id") or evidence.get("ghsa_id") or "").strip()
        if advisory:
            row["advisory"] = advisory
        if row not in out:
            out.append(row)
    return out


def affected_text(ranges: Iterable[Mapping[str, Any]]) -> str | None:
    """The vulnerable ranges in words (``>= 10.0.0, < 10.2.7 (fixed in 10.2.7); ...``), ``None`` when none (#4360)."""
    parts = list(
        dict.fromkeys(
            str(r.get("range") or "") + (f" (fixed in {r['fixed_version']})" if r.get("fixed_version") else "")
            for r in ranges
            if r.get("range")
        )
    )
    return "; ".join(parts) or None


def _bounded_also_reported(versions: Iterable[str]) -> list[str]:
    """The distinct *versions* an asset also reports, sorted, at most :data:`MAX_ALSO_REPORTED` (pure, #4415)."""
    return sorted(dict.fromkeys(str(v) for v in versions if v))[:MAX_ALSO_REPORTED]


def also_reported_map(devices: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """``{also_reported: {asset: [...]}, more_also_reported: N}`` of a patch case's devices (pure, #4415).

    The answer read without devices (the case page's running versions, ``get_ctem_case``) still names,
    per asset, the versions one reading lists beside the one that decided; an empty map when no asset does.
    """
    named = {str(a): list(d["also_reported"]) for a, d in sorted(devices.items()) if d.get("also_reported")}
    shown = dict(list(named.items())[:MAX_ALSO_REPORTED_ASSETS])
    return {"also_reported": shown, "more_also_reported": len(named) - len(shown)}


def _also_reported(versions: Iterable[str], runs: str | None) -> dict[str, list[str]]:
    """``{also_reported: [...]}``: the versions one reading lists beside the one that decided (#4183)."""
    others = sorted(v for v in versions if runs and v != runs)
    return {"also_reported": others} if others else {}


def all_on_fixed(answer: Mapping[str, Any] | None) -> bool:
    """Whether every asset running the product runs the fixed version or later (pure).

    ``False`` without a known fixed version, without any asset, or while one
    asset is below the fix or runs a version that cannot be compared: an
    unknown version is never read as fixed. #6705: nor while the case reaches assets it does not list and
    one asset out of its totals is not on the fix (:func:`with_whole_product`), nor while a name of the case
    is several assets and only some of them were read (:func:`with_shared_names`).
    """
    if not answer or not (
        answer.get("fixed_version")
        or answer.get("fixed_versions")
        or answer.get("fixed_lines")
        or answer.get("fixed_ranges")
    ):
        return False
    if answer.get("platform_unverified") or answer.get("product_on_fixed") is False or answer.get(SHARED_NAME_UNREAD):
        return False
    if answer.get("fixed_ranges"):
        # #4360: an asset outside every vulnerable range is not exposed, as one on the fix.
        return (
            int(answer.get("assets_on_fixed") or 0) + int(answer.get("assets_not_affected") or 0) > 0
            and int(answer.get("assets_below_fixed") or 0) == 0
            and int(answer.get("assets_not_comparable") or 0) == 0
        )
    return (
        int(answer.get("assets_on_fixed") or 0) > 0
        and int(answer.get("assets_below_fixed") or 0) == 0
        and int(answer.get("assets_not_comparable") or 0) == 0
    )


def every_running_version(answer: Mapping[str, Any] | None) -> tuple[str, ...] | None:
    """Every version the inventory shows running, from a ``with_devices`` answer (pure, #2047).

    ``None`` when the answer carries no device (not read, or no asset runs the product). An asset
    whose version is not reported counts as :data:`UNKNOWN`, which compares with nothing, so an
    issue is never settled over an asset whose version nobody knows.
    """
    devices = (answer or {}).get("devices") or {}
    if not devices:
        return None
    versions: set[str] = set()
    for device in devices.values():
        versions.update(str(v) for v in device.get("versions") or () if str(v or "").strip())
        if not device.get("versions"):
            versions.add(UNKNOWN)
    versions.update(str(v) for v in (answer or {}).get("versions_elsewhere") or ())
    return tuple(sorted(versions)) or None


def with_whole_product(
    answer: dict[str, Any], every: Mapping[str, Any] | None, elsewhere: Iterable[str], *, with_devices: bool
) -> None:
    """*answer*, the totals of a case that reaches more assets than it lists, told of the whole product (#6705).

    *every* is the product read on every asset, *elsewhere* the assets out of the totals. One of them may be a
    device of the case nobody listed, so ``product_on_fixed`` says whether all of them are on the fix
    (:func:`all_on_fixed` asks for it) and, *with_devices*, ``versions_elsewhere`` what they run
    (:func:`every_running_version` counts it). The totals keep the listed devices.
    """
    answer["product_on_fixed"] = all_on_fixed(every)
    if with_devices:
        devices = (every or {}).get("devices") or {}
        outside = every_running_version({"devices": {a: devices[a] for a in elsewhere if a in devices}})
        answer["versions_elsewhere"] = list(outside or ())


#: #6705: a name of the case is several assets, and the product is read on some of them only.
SHARED_NAME_UNREAD = "shared_name_unread"


def with_shared_names(
    answer: dict[str, Any], shared: Iterable[Collection[str]], counted: Collection[str], *, with_devices: bool
) -> None:
    """*answer* told of a name several assets carry when *counted*, the assets read, holds only some of them (#6705, pure).

    *shared* are the assets of each such name (:func:`_case_scope`). Nobody knows which of them the case is about,
    so the ones read never prove it fixed (:func:`all_on_fixed`) nor, *with_devices*, one of its issues
    (:func:`every_running_version`). A patch case holds the same way: ``assets_product_not_read``.
    """
    if any(0 < sum(i in counted for i in ids) < len(ids) for ids in shared):
        answer[SHARED_NAME_UNREAD] = True
        if with_devices:
            answer["versions_elsewhere"] = sorted({*(answer.get("versions_elsewhere") or ()), UNKNOWN})


#: The remediation kinds whose running versions the inventory reads: an upgrade, and a patch with a known fix (#3885).
VERSION_KINDS: tuple[str, ...] = ("upgrade", "patch")


def tracks_versions(kind: str | None) -> bool:
    """Whether a case of remediation *kind* reads its running versions from the inventory (pure, #3885)."""
    return kind in VERSION_KINDS


def patch_products(case: Any) -> list[tuple[str, str | list[str]]]:
    """The ``(product, fixed version)`` pairs a patch *case* is compared with (pure, #3885).

    A CVE case keeps one fix per product in ``fixed_versions`` (#2883, ``{product: version}``,
    never per platform); a product fixed on several release lines keeps the list of its fixes
    (#3954, ``{product: [version, ...]}``), served here as that list. Without it, its
    ``product_label`` and single ``fixed_version``. ``[]`` for any other case, or a patch case
    whose fix is not known: nothing to compare with.
    """
    if getattr(case, "remediation_kind", None) != "patch":
        return []
    pairs: list[tuple[str, str | list[str]]] = []
    for product, fixes in fixed_versions.product_fixes(getattr(case, "fixed_versions", None)).items():
        if fixes:
            pairs.append((product, fixes[0] if len(fixes) == 1 else fixes))
    if pairs:
        return sorted(pairs, key=lambda pair: _key(pair[0]))
    label = str(getattr(case, "product_label", None) or "").strip()
    fixed = str(getattr(case, "fixed_version", None) or "").strip()
    return [(label, fixed)] if label and fixed else []


#: #6325: the products that ship on another product's build numbers, by the folded name of that product.
#: The Edge WebView2 Runtime follows Microsoft Edge's builds, so it is read against Edge's fix. Read only
#: on a case whose own label or signals name the follower (:func:`patch_read_plan`).
FOLLOWS_BUILDS_OF: dict[str, tuple[str, frozenset[str]]] = {
    "microsoft edge": (
        "Microsoft Edge WebView2 Runtime",
        frozenset(
            {"microsoft edge webview2 runtime", "edge webview2 runtime", "microsoft edge webview2", "webview2 runtime"}
        ),
    ),
}
#: #6325: the qualifier an advisory writes after a product name that is the same product (``Microsoft Edge (Chromium-based)``).
_SAME_PRODUCT_QUALIFIER = re.compile(r"\s*\(chromium-based\)\s*$", re.IGNORECASE)


def _follower_key(name: str | None) -> str:
    return _key(str(name or "").replace("_", " "))


def read_group(label: str) -> str:
    """The product a read *label* reports under: a follower's canonical name for any of its spellings (pure, #6325)."""
    folded = _follower_key(label)
    for canonical, aliases in FOLLOWS_BUILDS_OF.values():
        if folded in aliases:
            return canonical
    return label


def patch_read_plan(
    products: Iterable[tuple[str, str | list[str]]], named: Iterable[str | None] = ()
) -> list[tuple[str, str | list[str]]]:
    """The ``(label, fix)`` reads of a patch case: each map product, then what follows its builds (pure, #6325).

    An advisory name with a same-product qualifier (``Microsoft Edge (Chromium-based)``) is read under
    its plain name too, which is what an inventory stores. A product that follows another one's
    builds (:data:`FOLLOWS_BUILDS_OF`) is read against that product's fix when the case's own label or
    signals (*named*) name it: under the name they write and under its canonical name. One read per
    label, first fix kept.
    """
    plan: list[tuple[str, str | list[str]]] = []
    seen: set[str] = set()
    named_list = [str(n) for n in named if str(n or "").strip()]

    def add(label: str, fixed: str | list[str]) -> None:
        if label.strip() and _key(label) not in seen:
            seen.add(_key(label))
            plan.append((label, fixed))

    for product, fixed in products:
        add(product, fixed)
        base = _SAME_PRODUCT_QUALIFIER.sub("", product).strip()
        if base and base != product:
            add(base, fixed)
        follower = FOLLOWS_BUILDS_OF.get(_key(base or product))
        if follower is None:
            continue
        canonical, aliases = follower
        written = [n for n in named_list if _follower_key(n) in aliases]
        if written:
            add(canonical, fixed)
            for name in written:
                add(name, fixed)
    return plan


def merge_product_answers(
    answers: Iterable[tuple[str, str | list[str] | None, Mapping[str, Any] | None]],
    *,
    with_devices: bool = False,
    member_ids: frozenset[str] | None = None,
) -> dict[str, Any] | None:
    """One running-versions answer over the products of a patch case (pure, #3885).

    *answers* hold ``(product, fixed version, answer)``, each answer read ``with_devices``
    against its product's own fix. An asset running several of the products counts once,
    with the worst status of them (below the fix, then not comparable, then fixed), so the
    totals add up to ``asset_count`` as :func:`running_versions` counts them. #6757: a product that defers
    (:func:`_decides`) counts only on an asset no other product is read on. ``None`` when
    no product could be read; an inventory that answers with no asset running any of them is
    ``{"devices": {}}`` with *with_devices*, else ``None``.

    *member_ids* (#6325, the inventory ids of the case's own assets, the answers read on them
    alone): a member no product is read on counts as not comparable (``assets_product_not_read``),
    never dropped, and the assets outside the case that run a product are ``same_product_elsewhere``.
    """
    collected = list(answers)
    read = False
    fixes: dict[str, str | list[str]] = {}
    devices: dict[str, dict[str, Any]] = {}
    rows: list[dict[str, Any]] = []
    elsewhere: set[str] = set()
    #: The assets only products that defer are read on.
    deferred: set[str] = set()
    for product, fixed, read_one in collected:
        if read_one is None:
            continue
        read = True
        outside = read_one.get("devices_elsewhere") or (read_one.get("same_product_elsewhere") or {}).get("asset_ids")
        elsewhere.update(str(a) for a in outside or ())
        shown = read_group(product)
        for asset, device in (read_one.get("devices") or {}).items():
            # #6661: a product only the scope gate names may have no known fix.
            if fixed is not None:
                fixes[shown] = fixed
            entry = devices.setdefault(str(asset), {"versions": [], "status": None, "sources": [], "also_reported": []})
            # #6325: one product read under two spellings (a follower) lists its version once.
            entry["versions"] = list(
                dict.fromkeys([*entry["versions"], *(f"{shown} {v}" for v in device.get("versions") or ())])
            )
            # #4415: the versions one reading lists beside the one that decided, named per product.
            entry["also_reported"] = _bounded_also_reported(
                [*entry["also_reported"], *(f"{shown} {v}" for v in device.get("also_reported") or ())]
            )
            entry["sources"] = sorted({*entry["sources"], *(str(s) for s in device.get("sources") or ())})
            status, defers = device.get("status"), bool(device.get("defers"))
            if _decides(status, entry["status"], defers=defers, held_defers=str(asset) in deferred):
                entry["status"] = status
                (deferred.add if defers else deferred.discard)(str(asset))
        # A product fixed per release line (#3954): each row already names the fix of its own line.
        rows += [
            {**row, "product": shown, "fixed_version": row.get("fixed_version") if isinstance(fixed, list) else fixed}
            for row in read_one.get("versions") or ()
            if not any(
                r["product"] == shown
                and r.get("version") == row.get("version")
                and r.get("asset_ids") == row.get("asset_ids")
                for r in rows
            )
        ]
    if not read:
        return None
    unread = sorted(set(member_ids or ()) - set(devices))
    elsewhere -= set(devices) | set(member_ids or ())
    if not devices and not unread:
        return {"devices": {}} if with_devices else None
    if not fixes:
        # #6325: no product read on any member: the answer still names the fixes the members are held to.
        fixes = {read_group(p): f for p, f, read_one in collected if read_one is not None and f is not None}
    rows.sort(key=lambda r: (-int(r.get("asset_count") or 0), _key(r["product"]), str(r.get("version") or "")))
    statuses = [d["status"] for d in devices.values()]
    lined = any(isinstance(v, list) for v in fixes.values())
    shared = {v for v in fixes.values() if isinstance(v, str)}
    ordered = sorted(fixes.items(), key=lambda pair: _key(pair[0]))
    answer: dict[str, Any] = {
        "product_label": ", ".join(sorted(fixes, key=_key)),
        "fixed_version": next(iter(shared)) if len(shared) == 1 and not lined else None,
        # One text per product (the lines joined), so a reader of ``{product: version}`` keeps working.
        "fixed_versions": {p: ", ".join(v) if isinstance(v, list) else v for p, v in ordered},
        "fix_per": "release_line" if lined else "product",
        "versions": rows[:MAX_VERSIONS],
        "more_versions": max(0, len(rows) - MAX_VERSIONS),
        "version_count": len({(r["product"], r.get("version")) for r in rows}),
        "asset_count": len(devices) + len(unread),
        "assets_multi_version": sum(1 for d in devices.values() if len(d["versions"]) > 1),
        "version_row_asset_sum": sum(int(r.get("asset_count") or 0) for r in rows),
        "version_rows_note": VERSION_ROWS_NOTE,
        "platforms": sorted({str(r["platform"]) for r in rows if r.get("platform")}),
        "sources": sorted({s for d in devices.values() for s in d["sources"]}),
        "platform_unverified": False,
        "assets_below_fixed": statuses.count("below_fixed"),
        "assets_on_fixed": statuses.count("fixed"),
        "assets_not_comparable": sum(1 for s in statuses if s not in ("below_fixed", "fixed")) + len(unread),
        "assets_fix_not_known_for_platform": 0,
        **also_reported_map(devices),
    }
    if member_ids is not None:
        answer["inventory_scope"] = "case"
    if unread:
        # #6325: doubt stays exposure: a member whose product is not read is counted, never dropped.
        answer["assets_product_not_read"] = {"asset_count": len(unread), "asset_ids": unread[:MAX_ROW_ASSET_IDS]}
    if elsewhere:
        ordered_elsewhere = sorted(elsewhere)
        answer["same_product_elsewhere"] = {
            "asset_count": len(ordered_elsewhere),
            "asset_ids": ordered_elsewhere[:MAX_ROW_ASSET_IDS],
        }
        if with_devices:
            # Uncapped, for the history only (#3940): never served, like ``devices``.
            answer["devices_elsewhere"] = ordered_elsewhere
    if lined:
        # #3954: the fixes of each product fixed on several release lines, lowest line first.
        answer["fixed_lines"] = {p: list(v) for p, v in ordered if isinstance(v, list)}
        answer["assets_fix_not_known_for_line"] = sum(
            int((read_one or {}).get("assets_fix_not_known_for_line") or 0) for _p, _f, read_one in collected
        )
    if with_devices:
        answer["devices"] = {asset: devices[asset] for asset in sorted(devices)}
    return answer


async def patch_case_members(db: AsyncSession, case: Any) -> tuple[list[str], list[str], frozenset[str] | None]:
    """``(names, products, member ids)`` of a patch *case*: what its own signals name (#6325).

    *names* are the asset names the case page reads (:func:`ctem_case_owner.case_signal_asset_names`),
    *products* the products the signals report (``ctem_case_loop.signal_products``), *member ids* the
    inventory ids of those names: the assets the running versions count. ``None`` ids when the signals
    name no asset or cannot be read: the read then keeps the product-wide view.
    """
    case_id, organization_id = getattr(case, "id", None), getattr(case, "organization_id", None)
    if case_id is None or organization_id is None:
        return [], [], None
    try:
        from app.models.ctem_signal import CtemSignal
        from app.services.ctem_case_loop import signal_products
        from app.services.ctem_case_signal_devices import signal_names

        async with db.begin_nested():
            signals = list((await db.execute(select(CtemSignal).where(CtemSignal.case_id == case_id))).scalars())
            named = await signal_names(db, organization_id, signals)
            names = named.every()[:MAX_ASSETS]
            # #6688: a device its source names by id is read on its own asset, never on every asset of its name.
            pinned = {named.asset_ids[n] for n in names if n in named.asset_ids}
            asked = [n for n in names if n not in named.asset_ids]
            ids = {*pinned, *(await _read_scope_ids(db, organization_id, asked) if asked else ())}
    except Exception:  # the signals never break a case read
        logger.info("CTEM patch case members unavailable", exc_info=True)
        return [], [], None
    products = list(dict.fromkeys(p for s in signals for p in signal_products(s)))
    return names, products, frozenset(ids) if names else None


async def patch_versions(db: AsyncSession, case: Any, *, with_devices: bool = False) -> dict[str, Any] | None:
    """The running versions of a patch *case*'s products, each against its own fix (#3885), else ``None``.

    #6325: read on the case's own assets (:func:`patch_case_members`); the other assets running a
    product are ``same_product_elsewhere``, never in the totals. A product that follows another's
    builds and that the case names is read against that product's fix (:func:`patch_read_plan`).
    """
    products = patch_products(case)
    if not products:
        return None
    names, named, member_ids = await patch_case_members(db, case)
    flaw = await flaw_of_case(db, case)
    plan = patch_read_plan(products, [*named, getattr(case, "product_label", None)])
    case_id = getattr(case, "id", None)
    # #6303: the products are read together, never one statement after the other per product.
    reads = await plan_reads.running(db, case.organization_id, [label for label, _fixed in plan], case_id=case_id)
    # #6302: an OS product is read on the assets' OS build, each asset against its own release's fix.
    answers: list[tuple[str, str | list[str] | None, dict[str, Any] | None]] = [
        (
            label,
            fixed,
            await read_running_versions(
                db,
                case.organization_id,
                product_label=label,
                fixed_version=fixed if isinstance(fixed, str) else None,
                with_devices=True,
                case_id=case_id,
                platform_neutral=True,
                newest_reading=True,
                fixed_lines=tuple(fixed) if isinstance(fixed, list) else (),
                os_fixes=os_line_filter(products, label),
                member_ids=member_ids,
                reads=reads,
                flaw=flaw,
            ),
        )
        for label, fixed in plan
    ]
    gate_read = True
    if names:
        # #6661: the products the scope gate verified are read on the members too, as :func:`_patch_assets` does.
        try:
            verified = await gate_products.read_on_members(
                db,
                case,
                await gate_products.of_case(db, case),
                names=names,
                products=products,
                plan=[label for label, _fixed in plan],
                seen=[str(a) for _l, _f, read in answers for a in (read or {}).get("devices") or ()],
                flaw=flaw,
            )
            answers += [(label, fixed, gate_products.as_answer(states)) for label, fixed, states in verified]
        except Exception:  # the inventory never breaks a case read
            logger.info("CTEM patch case gate products unread", exc_info=True)
            gate_read = False
    merged = merge_product_answers(answers, with_devices=True, member_ids=member_ids)
    if merged is not None and not gate_read:
        # The answer is not whole: it never proves every asset on the fix (:func:`all_on_fixed`) nor a member apart.
        merged["platform_unverified"] = merged[GATE_NOT_READ] = True
    if with_devices or merged is None:
        return merged
    merged.pop("devices", None)
    merged.pop("devices_elsewhere", None)
    merged.pop(GATE_NOT_READ, None)
    return merged or None


def reading_rows(found: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The per-asset readings *found* (:func:`_read_asset_rows`) folded into :func:`running_versions` rows (pure).

    One row per (vendor, product, version, platform) with its distinct asset ids and the sources
    that reported it, so the versions are counted from the newest reading of each asset only.
    """
    grouped: dict[tuple[str, str, str, str, bool], dict[str, Any]] = {}
    for row in found:
        version = str(row.get("version") or "")
        platform = str(row.get("platform") or "")
        package = bool(row.get("package"))
        key = (_key(row.get("vendor")), _key(row.get("product")), version, platform, package)
        entry = grouped.setdefault(
            key,
            {
                "vendor": row.get("vendor"),
                "product": row.get("product"),
                "version": version,
                "platform": row.get("platform"),
                "asset_ids": set(),
                "sources": set(),
                **({"package": True} if package else {}),
            },
        )
        if row.get("asset_id"):
            entry["asset_ids"].add(str(row["asset_id"]))
        entry["sources"].update(str(s) for s in row.get("sources") or () if s)
    return [
        {**e, "asset_ids": sorted(e["asset_ids"]), "sources": sorted(e["sources"])} for _k, e in sorted(grouped.items())
    ]


#: Why an asset of a case keyed on one file or bundle is not compared (#4872): no reading names that copy.
COMPONENT_NOT_READ = "version of this component not read"
#: A file path a case names (#4872): a Windows drive or UNC path (spaces allowed, cut at `` (`` or
#: `` to ``), or an absolute POSIX path of at least two segments (``/opt/tool/bin/7z``).
_COMPONENT_PATH = re.compile(r"(?:[A-Za-z]:[\\/]|\\\\)[^\"<>|*?\r\n]+|(?<![\w.])/(?:[\w.+-]+/)+[\w.+-]+")
#: Where a path written in a title ends: the bundle note or the target version.
_PATH_END = re.compile(r"\s+(?:\(|to\s)")
#: The evidence keys a signal names the file or bundle of its component with (#4872).
_COMPONENT_KEYS: tuple[str, ...] = ("component_path", "file_path", "install_path", "path")


def _fold_path(value: Any) -> str:
    """*value* as a path compared case- and separator-insensitively (pure, #4872)."""
    return str(value or "").strip().strip("'\"").replace("\\", "/").rstrip("/").casefold()


def component_path_of(title: Any, evidences: Iterable[Mapping[str, Any]] = ()) -> str | None:
    """The file or bundle an upgrade case is keyed on, as written, ``None`` for a product-wide case (pure, #4872).

    A signal's evidence that names it (``component_path``, ``file_path``, ``install_path``, ``path``)
    wins; else the case title's path ("Upgrade C:\\ProgramData\\tool\\7z.exe (tool bundle) to 24.09").
    """
    for evidence in evidences:
        for key in _COMPONENT_KEYS:
            raw = evidence.get(key)
            if isinstance(raw, str) and _COMPONENT_PATH.fullmatch(raw.strip()):
                return raw.strip()
    found = _COMPONENT_PATH.search(str(title or ""))
    if found is None:
        return None
    return _PATH_END.split(found.group(0), maxsplit=1)[0].strip() or None


def covers_component(component: str, install_paths: Iterable[Any]) -> bool:
    """Whether one of *install_paths* is the *component* file, or a file inside the *component* folder (pure, #4872)."""
    target = _fold_path(component)
    if not target:
        return False
    return any((p := _fold_path(path)) == target or p.startswith(target + "/") for path in install_paths)


def install_paths(row: Mapping[str, Any]) -> list[str]:
    """The install paths an inventory row names (stored one per line, #4872), ``[]`` when none."""
    raw = row.get("install_path")
    items = raw.splitlines() if isinstance(raw, str) else raw if isinstance(raw, (list, tuple)) else ()
    return [str(p).strip() for p in items if str(p or "").strip()]


def component_rows(
    found: Iterable[Mapping[str, Any]], component: str, product_label: str | None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """*found* kept to the readings of the case's *component*, and the product's other installs (pure, #4872).

    A row of the case's product counts only when one of its install paths is the component (or
    lies inside the component's folder); a row naming no path, or another path, is another install
    (the main one, most often): it never decides the asset. An asset running the product with no
    reading of the component gets one row at :data:`UNKNOWN` (``component_unread``), so it is never
    read as fixed from another install's version. The other installs come back as
    ``{asset_id, asset_name, version, install_paths}``, context only.
    """
    kept: list[dict[str, Any]] = []
    others: list[dict[str, Any]] = []
    seen_component: set[str] = set()
    product_assets: dict[str, dict[str, Any]] = {}
    for raw in found:
        row = dict(raw)
        asset = str(row.get("asset_id") or "")
        if not row_matches(product_label, row):
            kept.append(row)
            continue
        product_assets.setdefault(asset, row)
        if covers_component(component, install_paths(row)):
            kept.append(row)
            seen_component.add(asset)
        else:
            others.append(
                {
                    "asset_id": asset,
                    "asset_name": str(row.get("display") or row.get("name") or asset),
                    "version": str(row.get("version") or "") or UNKNOWN,
                    "install_paths": install_paths(row),
                }
            )
    for asset, row in product_assets.items():
        if asset not in seen_component:
            kept.append({**row, "version": UNKNOWN, "install_path": "", "component_unread": True})
    return kept, others


def with_component(
    answer: dict[str, Any],
    component: str,
    newest: Iterable[Mapping[str, Any]],
    others: Iterable[Mapping[str, Any]],
    counted: set[str],
) -> None:
    """#4872: *answer* names the case's component, the assets whose copy is unread and the other installs (pure).

    The unread assets' row (version :data:`UNKNOWN`) says why (:data:`COMPONENT_NOT_READ`); the other
    installs of the counted assets are context (``other_installs``, at most :data:`MAX_ROW_ASSET_IDS`),
    never a status.
    """
    unread = sorted({str(r.get("asset_id") or "") for r in newest if r.get("component_unread")} & counted)
    answer["component_path"] = component
    answer["component_unread"] = {"asset_count": len(unread), "asset_ids": unread[:MAX_ROW_ASSET_IDS]}
    if unread:
        for row in answer.get("versions") or ():
            if row.get("version") == UNKNOWN and row.get("status") == "not_comparable":
                row["status_reason"] = COMPONENT_NOT_READ
    shown = [dict(o) for o in others if str(o.get("asset_id") or "") in counted]
    shown.sort(key=lambda o: (_key(o["asset_name"]), o["version"]))
    answer["other_installs"] = shown[:MAX_ROW_ASSET_IDS]
    answer["more_other_installs"] = max(0, len(shown) - MAX_ROW_ASSET_IDS)


#: #5928: why a patch case row blocks the inventory closure.
UNVERIFIED_NOT_IN_INVENTORY = "not_in_inventory"
#: #6672: the container image of a finding whose repository the inventory holds: no source read the image.
UNVERIFIED_IMAGE_NOT_READ = "image_not_read"
UNVERIFIED_AMBIGUOUS = "ambiguous"
UNVERIFIED_PRODUCT_NOT_COMPARED = "product_not_compared"
UNVERIFIED_PRODUCT_NOT_READ = "product_not_read_on_asset"
#: The most unverified rows an answer lists; the count stays whole.
MAX_UNVERIFIED = 50


def _product_compared(named: str, compared: Iterable[str]) -> bool:
    """Whether the product a signal *named* is one of the *compared* products of the case (pure, #5928)."""
    key = _key(named)
    if fixed_versions.names_macos_alone(key):
        # #6694: the fix of one release line (``macOS 26``) is not the fix of the product a signal names.
        return any(fixed_versions.names_macos_alone(c) for c in compared)
    return bool(key) and any(
        key == _key(c) or keys_match(_key(c), "", key) or keys_match(key, "", _key(c)) for c in compared
    )


def patch_unverified(
    answer: Mapping[str, Any] | None,
    *,
    products: Iterable[str],
    compared: Iterable[str],
    rows: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    """What a patch case's inventory read leaves unchecked, row by row (pure, #5928).

    *answer* is the ``with_devices`` read of the case's products (:func:`patch_versions`), *products*
    the products the member signals name, *compared* the products the case holds a fix for, *rows*
    the member rows ``{name, asset_id?, ambiguous?, asset_ids?, image?}`` as the name lookup resolved them.
    A named product without a fix is ``product_not_compared``; a row with no inventory asset is
    ``not_in_inventory``, or ``image_not_read`` for a finding's container image (#6672); a name
    several records carry is ``ambiguous`` unless exactly one of them holds a reading of the case's
    products (then that record is used, ``chosen_asset_id``); an asset absent from the product read is
    ``product_not_read_on_asset``. Installs of the product outside
    the members never decide alone: a case whose members all have an asset and none is in the read
    is unverified on every member. ``{count, assets, chosen}``; ``count`` 0 keeps today's closure.
    """
    devices = set(((answer or {}).get("devices") or {}).keys())
    compared = list(compared)
    out: list[dict[str, Any]] = [
        {"name": p, "reason": UNVERIFIED_PRODUCT_NOT_COMPARED}
        for p in dict.fromkeys(products)
        if not _product_compared(p, compared)
    ]
    chosen: list[dict[str, Any]] = []
    for row in rows:
        name = str(row.get("name") or "")
        if row.get("ambiguous"):
            held = [i for i in row.get("asset_ids") or () if str(i) in devices]
            if len(held) == 1:
                others = [str(i) for i in row.get("asset_ids") or () if str(i) != str(held[0])]
                chosen.append({"name": name, "chosen_asset_id": str(held[0]), "other_asset_ids": others})
            else:
                out.append(
                    {"name": name, "reason": UNVERIFIED_AMBIGUOUS, "asset_ids": list(row.get("asset_ids") or ())}
                )
        elif not row.get("asset_id"):
            reason = UNVERIFIED_IMAGE_NOT_READ if row.get("image") else UNVERIFIED_NOT_IN_INVENTORY
            out.append({"name": name, "reason": reason})
        elif str(row["asset_id"]) not in devices:
            out.append({"name": name, "reason": UNVERIFIED_PRODUCT_NOT_READ, "asset_id": str(row["asset_id"])})
    return {"count": len(out), "assets": out[:MAX_UNVERIFIED], "chosen": chosen[:MAX_UNVERIFIED]}


async def patch_member_rows(db: AsyncSession, case: Any) -> tuple[list[str], list[dict[str, Any]]] | None:
    """``(products, rows)`` the member signals of a patch *case* name, resolved by name (#5928), else ``None``.

    The names are the case page's (:func:`ctem_case_owner.case_signal_asset_names`) plus the hosts the
    gate found missing from the inventory; each is looked up as :func:`ctem_case_assets.lookup_names`
    does. ``None`` when the signals or the inventory cannot be read: the caller never closes then.
    #6672: the container image of an Aikido finding whose repository is held is a row too (``image``) until
    the inventory reads it or its source closes the finding: it may still ship the old package.
    """
    from app.models.ctem_signal import CtemSignal
    from app.services import ctem_case_assets
    from app.services.ctem_case_issue_fold import CLOSED_AT_SOURCE
    from app.services.ctem_case_loop import signal_products
    from app.services.ctem_case_signal_devices import signal_names
    from app.services.ctem_primary_assets import decision_images_not_read, decision_unmatched_assets

    case_id = getattr(case, "id", None)
    if case_id is None:
        return None
    try:
        async with db.begin_nested():
            signals = list((await db.execute(select(CtemSignal).where(CtemSignal.case_id == case_id))).scalars())
            named = await signal_names(db, getattr(case, "organization_id", None), signals, strict=True)
    except Exception:  # the signals never break a case read
        logger.info("CTEM patch case signals unavailable", exc_info=True)
        return None
    products = list(dict.fromkeys(p for s in signals for p in signal_products(s)))
    names: list[str] = []
    images: list[str] = []
    for s in signals:
        names += named.of(s)
        decision = getattr(s, "decision", None)
        if named.asset_of(s) is None:  # else every name it gives is that one device
            names += [ctem_case_assets.asset_key(n) for n in decision_unmatched_assets(decision, s)]
        if not (isinstance(decision, dict) and decision.get(CLOSED_AT_SOURCE)):
            images += [ctem_case_assets.asset_key(n) for n in decision_images_not_read(decision, s)]
    unread = set(images) - set(names)
    names = list(dict.fromkeys(n for n in [*images, *names] if n))[:MAX_ASSETS]
    if not names:
        return products, []
    found = await ctem_case_assets.lookup_names(db, getattr(case, "organization_id", None), names)
    if found is None:
        return None
    single, ambiguous = found
    rows: list[dict[str, Any]] = []
    for name in names:
        key = ctem_case_assets.asset_key(name)[:300]
        if name in named.asset_ids:
            rows.append({"name": name, "asset_id": named.asset_ids[name]})
        elif key in single:
            rows.append({"name": name, "asset_id": single[key]["asset_id"]})
        elif key in ambiguous:
            rows.append({"name": name, "ambiguous": True, "asset_ids": ambiguous[key]["asset_ids"]})
        else:
            rows.append({"name": name, "image": True} if name in unread else {"name": name})
    return products, rows


async def patch_case_unverified(db: AsyncSession, case: Any, answer: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """:func:`patch_unverified` of a patch *case* over its *answer*, ``None`` when its members cannot be read."""
    members = await patch_member_rows(db, case)
    if members is None:
        return None
    products, rows = members
    # #6325: a product that follows a compared product's builds (WebView2 Runtime with Edge) is compared too.
    plan = patch_read_plan(patch_products(case), [*products, getattr(case, "product_label", None)])
    return patch_unverified(answer, products=products, compared=[p for p, _f in plan], rows=rows)


async def patch_fixed_in_inventory(db: AsyncSession, case: Any, answer: Mapping[str, Any] | None) -> bool:
    """Whether a patch *case* is fixed in the inventory on *answer*: every asset on its fix and no row unchecked.

    #5928: a product a signal names without a fix, a member the inventory does not hold, holds twice
    with no reading to choose, or holds without the product read on it keeps the case open.
    """
    if not patch_products(case) or not all_on_fixed(answer):
        return False
    unverified = await patch_case_unverified(db, case, answer)
    return unverified is not None and unverified["count"] == 0


async def fixed_in_inventory(db: AsyncSession, case: Any) -> bool:
    """Whether the inventory shows an upgrade or patch *case* fixed on every asset (it leaves the case scope)."""
    kind = getattr(case, "remediation_kind", None)
    if kind == "patch":
        if not patch_products(case):
            return False
        return await patch_fixed_in_inventory(db, case, await for_case(db, case, with_devices=True))
    if kind != "upgrade" or not getattr(case, "fixed_version", None):
        return False
    return all_on_fixed(await for_case(db, case))


def without_devices(answer: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """An answer of :func:`for_case` read ``with_devices``, as it reads without them (pure, #6705)."""
    inner = {"devices", "devices_elsewhere", "versions_elsewhere", GATE_NOT_READ, BUILDS_OFF_LINE}
    served = {k: v for k, v in (answer or {}).items() if k not in inner}
    return served or None


#: #6721: per asset id, the ``[product, build]`` pairs of an OS asset on no release line of its patch case.
BUILDS_OFF_LINE = "builds_off_line"


async def with_builds_off_line(db: AsyncSession, case: Any, answer: dict[str, Any] | None) -> dict[str, Any] | None:
    """*answer* (:func:`for_case`) with the OS builds of the members on no release line of the case (#6721).

    For the "version not read" marker alone: the build of such a device is read (the asset table shows it), only
    its fix is not known. :func:`for_case` leaves it out of ``devices``, which the close pass reads.
    """
    if getattr(case, "remediation_kind", None) != "patch":
        return answer
    products = patch_products(case)
    by_family = {f: pairs for f, pairs in os_product_fixes(products).items() if os_line_filter(products, pairs[0][0])}
    if not by_family:
        return answer
    _names, _named, member_ids = await patch_case_members(db, case)
    members = None if member_ids is None else {str(i) for i in member_ids}
    found: dict[str, list[list[str]]] = {}
    for family, pairs in by_family.items():
        _placed, off_line = os_assets_by_product(await _read_os_assets(db, case.organization_id, family), pairs)
        for asset in off_line:
            asset_id, build = str(asset.get("asset_id") or ""), str(asset.get("os_version") or "").strip()
            if asset_id and build and (members is None or asset_id in members):
                found[asset_id] = [[product, build] for product, _fixes in pairs]
    return {**(answer or {}), BUILDS_OFF_LINE: found} if found else answer


async def versions_without_fix(db: AsyncSession, case: Any) -> dict[str, Any] | None:
    """The running versions of a patch *case* whose fix is not known, read ``with_devices``, else ``None`` (#6705).

    For the "version not read" marker alone. :func:`patch_products` stays empty for such a case: it also decides
    whether the case has a known fix, and what the close pass reads.
    """
    if getattr(case, "remediation_kind", None) != "patch" or patch_products(case):
        return None
    _names, named, member_ids = await patch_case_members(db, case)
    own = [*fixed_versions.product_fixes(getattr(case, "fixed_versions", None)), getattr(case, "product_label", None)]
    labels = {_key(label): str(label) for label in ([p for p in own if p] or named)}
    answers = [
        (
            label,
            None,
            await read_running_versions(
                db,
                case.organization_id,
                product_label=label,
                fixed_version=None,
                with_devices=True,
                case_id=getattr(case, "id", None),
                platform_neutral=True,
                newest_reading=True,
                member_ids=member_ids,
            ),
        )
        for label in labels.values()
    ]
    return merge_product_answers(answers, with_devices=True)


async def for_case(db: AsyncSession, case: Any, *, with_devices: bool = False) -> dict[str, Any] | None:
    """The running versions of an upgrade *case* (its product, its fixed version), else ``None``.

    *with_devices*: see :func:`running_versions`; an inventory that answers but where no
    asset runs the product is then ``{"devices": {}}`` (``None`` stays "not read").
    A case opened with no product label reads the package its signals name (#3485).
    A patch case with a known fix reads each of its products against its own fix (#3885).
    A package case reads only the rows of its own ecosystem, and a repository dependency case
    counts only its own repositories (#3891, :func:`package_case_scope`).
    """
    if getattr(case, "remediation_kind", None) == "patch":
        return await patch_versions(db, case, with_devices=with_devices)
    if getattr(case, "remediation_kind", None) != "upgrade":
        return None
    evidences = await _signal_evidences(db, case) or []
    label = getattr(case, "product_label", None)
    ecosystems, scope = package_case_scope(evidences)
    # A package case keeps its grouped read: its ecosystem and manifest facts are conditions of that read.
    product_case = scope is None and not ecosystems
    members: CaseMembers | None = None
    if product_case:
        # #4871, #6705: the totals count the case's own assets, the ones its page lists; the other assets
        # running the product are ``same_product_elsewhere``. Signals naming no asset keep the product-wide view.
        members = await case_members(db, case)
        scope = members.names or None
    # #4360: read at view time, so an open case is corrected without a new joining signal.
    ranges = signal_fix_ranges(evidences)
    # #4872: a case keyed on one file or bundle reads that copy only, never the main install.
    component = component_path_of(getattr(case, "title", None), evidences) if product_case else None
    return await read_running_versions(
        db,
        case.organization_id,
        product_label=label if isinstance(label, str) and label else product_label_of(evidences),
        fixed_version=case.fixed_version,
        fixed_versions_by_platform=_case_platform_fixes(case),
        with_devices=with_devices,
        case_id=getattr(case, "id", None),
        ecosystems=ecosystems,
        scope_names=scope,
        members=members,
        fixed_ranges=tuple(ranges),
        flaw=CaseFlaw(upgrade=True),
        # #4871: per asset only its newest reading counts, as a patch case's (#3895).
        newest_reading=product_case,
        case_view=True,
        component=component,
    )


class CaseMembers(NamedTuple):
    """The devices an upgrade case counts, the ones its page lists (#6705)."""

    #: The names to find in the inventory, first spelling kept.
    names: list[str]
    #: The assets a source device id decided (#6688): read by id, their name in the case may be no inventory name.
    ids: frozenset[str]
    #: The signals reach more assets than they list.
    cut: bool
    #: The names of the devices whose source id the inventory does not hold (#6688): never settled on an asset.
    unknown: frozenset[str] = frozenset()


async def case_members(db: AsyncSession, case: Any) -> CaseMembers:
    """#4871, #6705: the devices the signals of *case* name or that their gate decision proved (one list for the
    totals, the "version not read" marker and the closes, :func:`signal_member_issues` ``matched``).
    """
    issues = await signal_member_issues(db, case, matched=True)
    pinned: dict[str, str] = {}
    for issue in issues:
        pinned.update(issue.get("asset_ids") or {})
    names = dict.fromkeys(str(n) for issue in issues for n in issue.get("assets") or () if n and n not in pinned)
    return CaseMembers(
        list(names),
        frozenset(pinned.values()),
        any(i.get("assets_cut") for i in issues),
        frozenset(n for i in issues for n in i.get("unknown_devices") or ()),
    )


def _case_platform_fixes(case: Any) -> dict[str, str]:
    """The ``{platform: version}`` fixes a case keeps (#1572), ``{}`` when none."""
    raw = getattr(case, "fixed_versions", None)
    return {str(p): str(v) for p, v in raw.items() if p and v} if isinstance(raw, dict) else {}


async def read_running_versions(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    product_label: str | None,
    fixed_version: str | None,
    fixed_versions_by_platform: Mapping[str, str] | None = None,
    with_devices: bool = False,
    case_id: uuid.UUID | None = None,
    platform_neutral: bool = False,
    newest_reading: bool = False,
    ecosystems: frozenset[str] = frozenset(),
    scope_names: list[str] | None = None,
    members: CaseMembers | None = None,
    fixed_lines: tuple[str, ...] = (),
    fixed_ranges: tuple[Mapping[str, Any], ...] = (),
    case_view: bool = False,
    component: str | None = None,
    os_fixes: tuple[str, ...] | None = None,
    member_ids: frozenset[str] | None = None,
    reads: plan_reads.PlanReads | None = None,
    flaw: CaseFlaw = NO_FLAW,
) -> dict[str, Any] | None:
    """:func:`running_versions` over the organization's asset software (one grouped read).

    *reads* (#6303, a patch case): the rows of its products read together (:func:`plan_reads.running`);
    a label they do not hold is read here.

    *member_ids* (#6325, a patch case's own assets, :func:`patch_case_members`): the totals count only
    those asset ids, the other assets running the product are ``same_product_elsewhere``; an empty set
    counts none (the case's assets are not in the inventory), never every asset.

    *os_fixes* (#6302, a patch case keeping one fix per OS release): only the assets whose OS build is
    on the release line of one of them count the OS (:func:`on_os_lines`).

    *component* (#4872): the file or bundle an upgrade case is keyed on (:func:`component_path_of`).
    Only the readings installed there count (:func:`component_rows`); an asset with none is not
    comparable (:data:`COMPONENT_NOT_READ`), and the read is ``None`` when the per-asset read cannot
    answer, never the grouped read that folds every install of the product.

    *case_view* (an upgrade case, #4871): the answer says whether its totals count the case's own
    assets (``inventory_scope`` ``case``) or every asset running the product (``product``), and the
    newest-reading read names the assets of each row and the older readings that disagree.

    *fixed_lines* (#3954): the product's fixes per release line, see :func:`running_versions`.
    *fixed_ranges* (#4360): the vulnerable ranges of a package case's advisories, idem.

    ``None`` when the case names no product, no asset runs it, or the store
    cannot be read (a case read never fails on the inventory). With *case_id*, a
    language package row counts only for a package case (:func:`package_case_rows`, #2223).
    *newest_reading* (a patch case, #3895): per asset and product only the newest inventory
    reading counts, whichever source sent it (:func:`_read_newest_versions`).
    *ecosystems* (#3891): a language package row counts only when its purl type is one of them
    (:func:`ecosystem_rows`). *scope_names*: the totals count only the assets of those names, the
    other assets running the product are ``same_product_elsewhere`` (:func:`scoped_rows`).
    *members* (#6705, :func:`case_members`): the assets of the case known by id are counted with the ones
    *scope_names* finds; when the case reaches more assets than it lists, the answer also says how the product
    runs outside its totals (:func:`with_whole_product`); when a name is several assets, whether all of them
    were read (:func:`with_shared_names`).
    """
    keys = product_keys(product_label)
    if not keys:
        return None
    family = os_family_of(product_label)
    if newest_reading and not family:
        newest = await _read_newest_versions(
            db,
            organization_id,
            keys,
            product_label=product_label,
            fixed_version=fixed_version,
            with_devices=with_devices,
            case_id=case_id,
            platform_neutral=platform_neutral,
            fixed_lines=fixed_lines,
            fixed_versions_by_platform=fixed_versions_by_platform,
            fixed_ranges=fixed_ranges,
            flaw=flaw,
            scope_names=scope_names,
            members=members,
            case_view=case_view,
            component=component,
            member_ids=member_ids,
            read_together=reads.newest.get(product_label or "") if reads else None,
        )
        if newest is not _NOT_READ:
            return cast("dict[str, Any] | None", newest)
        if component:
            return None
    in_scope: set[str] | None = None
    shared: list[frozenset[str]] = []
    system = reads.systems.get(product_label or "") if reads else None
    if system is not None:
        read, os_assets, platforms = system.rows, system.assets, system.platforms
    else:
        try:
            # A savepoint, so a failed read never leaves the caller's transaction aborted.
            async with db.begin_nested():
                by_ecosystem: dict[str, Any] = {"ecosystems": ecosystems} if ecosystems else {}
                read = await _read_rows(db, organization_id, keys, family, case_id, **by_ecosystem)
                os_assets = await _read_os_assets(db, organization_id, family) if family else []
                platforms = await _read_platforms(db, organization_id, keys) if read[0] else {}
                if read[0]:
                    in_scope, shared = await _case_scope(db, organization_id, scope_names, members)
        except Exception:  # the inventory never breaks a case read
            logger.info("CTEM case running versions unavailable", exc_info=True)
            return None
    counted, named = read[0], read[1]
    # #4827: the manifests each (vendor, product, version) row names, when its sync stored them.
    manifests_of: dict[tuple[str, str, str], list[str]] = read[2] if len(read) > 2 else {}
    if os_fixes is not None:
        os_assets = [dict(a) for a in on_os_lines(os_assets, os_fixes)]
    if member_ids is not None:
        in_scope = set(member_ids)
    if not counted and not os_assets:
        return {"devices": {}} if with_devices else None
    rows: list[dict[str, Any]] = [
        {
            "vendor": vendor,
            "product": product,
            "version": version,
            "asset_ids": [str(a) for a in asset_ids or ()],
            "sources": sorted(named.get((vk, pk, version), ())),
            **({"manifests": manifests_of[(vk, pk, version)]} if manifests_of.get((vk, pk, version)) else {}),
            **({"package": True} if any(package) else {}),
        }
        for vk, pk, version, vendor, product, asset_ids, *package in counted
    ]
    counted_assets = {a for row in rows if row_matches(product_label, row) for a in row["asset_ids"]}
    rows += os_rows(os_assets, product_label=product_label, skip=counted_assets)
    all_rows = rows
    rows, elsewhere_ids = split_scope(all_rows, in_scope, product_label=product_label, strict=member_ids is not None)
    elsewhere = (
        {"asset_count": len(elsewhere_ids), "asset_ids": elsewhere_ids[:MAX_ROW_ASSET_IDS]} if elsewhere_ids else None
    )
    answer = running_versions(
        rows,
        product_label=product_label,
        fixed_version=fixed_version,
        fixed_versions_by_platform=fixed_versions_by_platform,
        asset_platforms=platforms,
        with_devices=with_devices,
        platform_neutral=platform_neutral,
        fixed_lines=fixed_lines,
        fixed_ranges=fixed_ranges,
        flaw=flaw,
    )
    if answer is None and with_devices:
        answer = {"devices": {}}
        if elsewhere_ids:
            answer["devices_elsewhere"] = elsewhere_ids
        return answer
    if answer is not None:
        if with_devices and elsewhere_ids:
            # Uncapped, for the history only (#3940): never served, like ``devices``.
            answer["devices_elsewhere"] = elsewhere_ids
        if ecosystems:
            answer["ecosystems"] = sorted(ecosystems)
        if elsewhere_ids and members and members.cut:
            every = running_versions(
                all_rows,
                product_label=product_label,
                fixed_version=fixed_version,
                fixed_versions_by_platform=fixed_versions_by_platform,
                asset_platforms=platforms,
                with_devices=True,
                platform_neutral=platform_neutral,
                fixed_lines=fixed_lines,
                fixed_ranges=fixed_ranges,
                flaw=flaw,
            )
            with_whole_product(answer, every, elsewhere_ids, with_devices=with_devices)
        with_shared_names(answer, shared, _assets_running(rows, product_label), with_devices=with_devices)
        if elsewhere:
            answer["same_product_elsewhere"] = elsewhere
        if case_view:
            answer["inventory_scope"] = "case" if in_scope else "product"
    return answer


#: :func:`_read_newest_versions` could not answer whole: the grouped read answers instead.
_NOT_READ: Any = object()


async def _read_newest_versions(
    db: AsyncSession,
    organization_id: uuid.UUID,
    keys: tuple[str, ...],
    *,
    product_label: str | None,
    fixed_version: str | None,
    with_devices: bool,
    case_id: uuid.UUID | None,
    platform_neutral: bool,
    fixed_lines: tuple[str, ...] = (),
    fixed_versions_by_platform: Mapping[str, str] | None = None,
    fixed_ranges: tuple[Mapping[str, Any], ...] = (),
    scope_names: list[str] | None = None,
    members: CaseMembers | None = None,
    case_view: bool = False,
    component: str | None = None,
    member_ids: frozenset[str] | None = None,
    read_together: list[dict[str, Any]] | None = None,
    flaw: CaseFlaw = NO_FLAW,
) -> Any:
    """:func:`running_versions` from the newest reading of each asset (#3895), else :data:`_NOT_READ`.

    *member_ids* (#6325): see :func:`read_running_versions`.
    *members* (#6705): see :func:`read_running_versions`.
    *read_together* (#6303): the rows of the product, when the case's products were read in one statement.

    *component* (#4872): only the readings of that file or bundle count, before the newest reading
    is picked (:func:`component_rows`); the answer names it (``component_path``), the assets whose
    copy no reading names (``component_unread``) and the product's other installs (``other_installs``).

    *case_view* (an upgrade case, #4871): the reading before the newest is read too, so an asset whose
    older source disagrees is named in ``disagreements`` (:func:`reading_disagreements`); with
    *scope_names* the totals count the case's own assets and the others are ``same_product_elsewhere``;
    each row names its assets (``asset_names``, :func:`with_row_asset_names`).

    Two sources may report one product on one asset at different versions (one synced after
    the upgrade, one before): only the newest reading counts, so an asset patched since never
    stays below the fix because an older source still lists its old version. A read cut at
    :data:`MAX_INVENTORY_JOIN_ROWS` is partial and could read a case fixed while an asset past
    the cap is still exposed: it answers :data:`_NOT_READ`, and so does a failed read.
    """
    in_scope: set[str] | None = None
    shared: list[frozenset[str]] = []
    if read_together is not None:
        found = read_together
    else:
        try:
            async with db.begin_nested():
                found = await _read_asset_rows(
                    db, organization_id, keys, None, None, case_id, readings=2 if case_view else 1
                )
                if found:
                    in_scope, shared = await _case_scope(db, organization_id, scope_names, members)
        except Exception:  # the inventory never breaks a case read
            logger.info("CTEM case newest running versions unavailable", exc_info=True)
            return _NOT_READ
    if member_ids is not None:
        in_scope = set(member_ids)
    if len(found) >= MAX_INVENTORY_JOIN_ROWS:
        return _NOT_READ
    others: list[dict[str, Any]] = []
    if component:
        found, others = component_rows(found, component, product_label)
    newest = newest_readings(found)
    all_rows = await asyncio.to_thread(reading_rows, newest)
    rows, elsewhere_ids = split_scope(all_rows, in_scope, product_label=product_label, strict=member_ids is not None)
    answer = running_versions(
        rows,
        product_label=product_label,
        fixed_version=fixed_version,
        fixed_versions_by_platform=fixed_versions_by_platform,
        with_devices=with_devices,
        platform_neutral=platform_neutral,
        fixed_lines=fixed_lines,
        one_reading=one_reading_assets(newest, product_label),
        fixed_ranges=fixed_ranges,
        flaw=flaw,
    )
    if answer is None and with_devices:
        answer = {"devices": {}}
        if elsewhere_ids:
            answer["devices_elsewhere"] = elsewhere_ids
        return answer
    if answer is not None and case_view:
        counted = {a for row in rows for a in row["asset_ids"]}
        with_row_asset_names(answer, found)
        conflicts = reading_disagreements([r for r in found if str(r.get("asset_id") or "") in counted], product_label)
        answer["disagreements"] = conflicts[:MAX_ALSO_REPORTED_ASSETS]
        answer["more_disagreements"] = max(0, len(conflicts) - MAX_ALSO_REPORTED_ASSETS)
        answer["inventory_scope"] = "case" if in_scope else "product"
    if answer is not None and component:
        with_component(answer, component, newest, others, {a for row in rows for a in row["asset_ids"]})
    if answer is not None and elsewhere_ids and members and members.cut:
        every = running_versions(
            all_rows,
            product_label=product_label,
            fixed_version=fixed_version,
            fixed_versions_by_platform=fixed_versions_by_platform,
            with_devices=True,
            platform_neutral=platform_neutral,
            fixed_lines=fixed_lines,
            one_reading=one_reading_assets(newest, product_label),
            fixed_ranges=fixed_ranges,
            flaw=flaw,
        )
        with_whole_product(answer, every, elsewhere_ids, with_devices=with_devices)
    if answer is not None:
        with_shared_names(answer, shared, _assets_running(rows, product_label), with_devices=with_devices)
    if answer is not None and elsewhere_ids:
        if with_devices:
            # Uncapped, for the history only (#3940): never served, like ``devices``.
            answer["devices_elsewhere"] = elsewhere_ids
        answer["same_product_elsewhere"] = {
            "asset_count": len(elsewhere_ids),
            "asset_ids": elsewhere_ids[:MAX_ROW_ASSET_IDS],
            **({"asset_names": _names_of(found, elsewhere_ids[:MAX_ROW_ASSET_IDS])} if case_view else {}),
        }
    return answer


def _names_of(found: Iterable[Mapping[str, Any]], ids: Iterable[str]) -> list[str]:
    """The display names of the asset *ids* among the read rows *found*, in the order of *ids* (pure, #4871)."""
    names: dict[str, str] = {}
    for row in found:
        asset = str(row.get("asset_id") or "")
        if asset and asset not in names:
            names[asset] = str(row.get("display") or row.get("name") or asset)
    return [names.get(str(a), str(a)) for a in ids]


def with_row_asset_names(answer: dict[str, Any], found: Iterable[Mapping[str, Any]]) -> None:
    """#4871: each version row of *answer* names its assets (``asset_names``, aligned with ``asset_ids``)."""
    rows = list(found)
    for row in answer.get("versions") or ():
        row["asset_names"] = _names_of(rows, row.get("asset_ids") or ())


def reading_disagreements(found: Iterable[Mapping[str, Any]], product_label: str | None) -> list[dict[str, Any]]:
    """#4871: per asset, the older reading of another version that the newest reading overrides (pure).

    *found* holds the newest and the previous reading of each asset (:func:`_read_asset_rows`
    ``readings=2``). An asset whose older reading lists a version the newest does not is named,
    ``{asset_id, asset_name, version, sources, synced_at, older: {versions, sources, synced_at}}``:
    the newest decides the status (:func:`newest_readings`), the older one is shown, never counted.
    Assets sorted by name.
    """
    by_asset: dict[str, list[Mapping[str, Any]]] = {}
    for row in found:
        asset = str(row.get("asset_id") or "")
        if asset and row_matches(product_label, row):
            by_asset.setdefault(asset, []).append(row)
    out: list[dict[str, Any]] = []
    for asset, rows in by_asset.items():
        newest = newest_readings(rows)
        top = reading_provenance(newest)
        if top is None:
            continue
        current = sorted({str(r.get("version") or "") for r in newest if r.get("version")})
        older = [o for o in older_readings(rows, top) if set(o["versions"]) - set(current)]
        if not older:
            continue
        out.append(
            {
                "asset_id": asset,
                "asset_name": str(rows[0].get("display") or rows[0].get("name") or asset),
                "versions": current,
                "sources": top["sources"],
                "synced_at": top["synced_at"],
                "older": older[0],
            }
        )
    return sorted(out, key=lambda d: (_key(d["asset_name"]), d["asset_id"]))


def _row_index(rows: list[Any]) -> tuple[list[tuple[str, str]], dict[str, list[int]]]:
    """Fold each row's (vendor, product) once and index the rows by every label they may match (#2038).

    A row matches a label (:func:`matches_case`) only when the label is its product key, its
    ``vendor product`` key, or a word suffix of its product key (a publisher-prefixed product), so
    those keys index it; :func:`matches_case` is still the rule, applied to the candidates only.
    """
    keys: list[tuple[str, str]] = []
    index: dict[str, list[int]] = {}
    for i, (vendor, product, *_rest) in enumerate(rows):
        vendor_key, product_key = publisher_key(vendor), _key(product)
        keys.append((vendor_key, product_key))
        candidates: set[str] = set()
        # The row's own key and its form without qualifiers (#2748) index it alike.
        for form in {product_key, product_match_key(product_key)}:
            candidates.add(form)
            if vendor_key:
                candidates.add(f"{vendor_key} {form}")
            words = form.split(" ")
            for start in range(1, len(words)):
                candidates.add(" ".join(words[start:]))
        if _is_macos_row(vendor_key, product_key):
            candidates.update(fixed_versions.MACOS_NAMES)
        # #6720: and the name compared without its separators, marked apart from a name as written.
        candidates.update(_RESPELLED + program for program in _program_candidates(vendor_key, product_key))
        for candidate in candidates:
            if candidate:
                index.setdefault(candidate, []).append(i)
    return keys, index


def _is_macos_row(vendor_key: str | None, product_key: str) -> bool:
    """Whether a stored (vendor, product) is macOS under any of its names (pure, #6694)."""
    return (not vendor_key or vendor_key.split(" ")[0] == "apple") and fixed_versions.names_macos(product_key)


#: Marks an index entry of :func:`_row_index` as a :func:`program_key`, never a name as written.
_RESPELLED = "\0"


@lru_cache(maxsize=65536)
def _program_forms(product_key: str) -> tuple[str, ...]:
    """The :func:`program_words` of a stored program, as written then without its trailing qualifiers (pure, #6720)."""
    names = (product_key, product_match_key(product_key), product_match_key(product_key.replace("_", " ")))
    return tuple(dict.fromkeys(words for name in names if (words := program_words(name))))


def _program_candidates(vendor_key: str, product_key: str) -> set[str]:
    """The :func:`program_key` of every label a stored (vendor, product) may stand for (pure, #6720)."""
    out: set[str] = set()
    for form in _program_forms(product_key):
        words = form.split(" ")
        out.update(joined(" ".join(words[start:])) for start in range(len(words)))
        if vendor_key:
            out.add(program_key(f"{vendor_key} {form}"))
    return out


@lru_cache(maxsize=8)
def _program_index(stored: tuple[str, ...]) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """*stored* product keys by the :func:`program_key` of their name, and of what follows each of its words (#6720).

    Kept for the last few lists of stored keys: ``software_store.stored_product_keys`` answers one list per
    organization and minute, so a case page never folds an organization's software again.
    """
    named: dict[str, list[str]] = {}
    behind: dict[str, list[str]] = {}
    for key in stored:
        forms = _program_forms(key)
        for program in {joined(form) for form in forms}:
            named.setdefault(program, []).append(key)
        for program in _program_candidates("", key):
            behind.setdefault(program, []).append(key)
    return named, behind


def _respelled_keys(stored: tuple[str, ...], keys: tuple[str, ...]) -> set[str]:
    """The *stored* keys that write one of *keys* otherwise, or the whole label behind a publisher (pure, #6720).

    ``nodejs`` for ``node.js``, ``visual_studio_code`` for ``microsoft visual studio code``. The words *keys* are
    cut at are the label's own, so ``node.js`` never stands for ``js``.
    """
    if not keys:
        return set()
    named, behind = _program_index(stored)
    out = {found for key in keys for found in named.get(program_key(key), ())}
    return out.union(behind.get(program_key(keys[0]), ()))


def _same_program(label: str, vendor_key: str, product_key: str) -> bool:
    """The rule of :func:`keys_match` on names compared without their separators (pure, #6720)."""
    wanted = program_key(label)
    if not wanted:
        return False
    publishers = {vendor_key, label.split(" ", 1)[0] if " " in label else ""} - {""}
    for form in _program_forms(product_key):
        if joined(form) == wanted or (vendor_key and program_key(f"{vendor_key} {form}") == wanted):
            return True
        words = form.split(" ")
        for cut in range(1, len(words)):
            if joined(" ".join(words[cut:])) == wanted and publisher_key(" ".join(words[:cut])) in publishers:
                return True
    return False


def keys_match(label: str, vendor_key: str, product_key: str, *, package: bool = False) -> bool:
    """:func:`matches_case` on keys already folded (*label* folded with :func:`_key`).

    The product is tried as stored, then without its trailing qualifiers (:func:`product_match_key`,
    #2748); the label is compared as given. #6720: then without separators, unless it is a *package*.
    """
    for prod in dict.fromkeys((product_key, product_match_key(product_key))):
        if prod == label or (vendor_key and f"{vendor_key} {prod}" == label):
            return True
        if _publisher_prefixed(label, vendor_key, prod):
            return True
    if fixed_versions.names_macos_alone(label) and _is_macos_row(vendor_key, product_key):
        return True
    return not package and _same_program(label, vendor_key, product_key)


def _label_candidates(index: Mapping[str, list[int]], folded: str) -> list[int]:
    """The rows :func:`_row_index` indexed under a folded label."""
    if not folded:
        return []
    return sorted({*index.get(folded, ()), *index.get(_RESPELLED + program_key(folded), ())})


def inventory_version_counts(
    rows: Iterable[Any], os_assets: Mapping[str, list[dict[str, Any]]], labels: Iterable[str]
) -> dict[str, dict[str, int]]:
    """Per product label, each known version the device inventory reports and its distinct assets (pure, #2038).

    *rows* are ``(vendor, product, version, asset_ids)`` groups of the asset software, true after them for a
    package compared by its own name (#6720); *os_assets*
    the assets of each ``os_family`` (:func:`_read_os_assets`). A row counts for a label by the
    rule :func:`running_versions` reads (:func:`matches_case`), and an OS label also counts the
    assets' ``os_version`` (an asset already counted by a software row is not counted twice). An
    ``unknown`` version is left out: it names nothing OpenCTI could place. A label no asset runs
    is absent. Each row is folded once and indexed, so the cost is linear in rows plus labels.
    """
    rows = list(rows)
    keys, index = _row_index(rows)
    out: dict[str, dict[str, int]] = {}
    for label in dict.fromkeys(labels):
        on_version: dict[str, set[str]] = {}
        counted: set[str] = set()
        folded = _key(label)
        for i in _label_candidates(index, folded):
            vendor_key, product_key = keys[i]
            _vendor, _product, version, asset_ids, *package = rows[i]
            if not keys_match(folded, vendor_key, product_key, package=any(package)):
                continue
            ids = {str(a) for a in asset_ids or ()}
            counted |= ids
            text = str(version or "").strip()
            if text and text != UNKNOWN:
                on_version.setdefault(text, set()).update(ids)
        family = os_family_of(label)
        for row in os_rows(os_assets.get(family) or [], product_label=label, skip=counted) if family else []:
            if row["version"] != UNKNOWN:
                on_version.setdefault(row["version"], set()).update(row["asset_ids"])
        if on_version:
            out[label] = {v: len(ids) for v, ids in on_version.items()}
    return out


#: Product keys per grouped inventory read of :func:`inventory_versions` (bounded bind parameters).
_INVENTORY_KEYS_CHUNK = 500


def matching_product_keys(stored: Iterable[str], labels: Iterable[str]) -> list[str]:
    """The stored product keys a grouped inventory read of *labels* covers (pure, #2232).

    A key is covered when it is one of a label's :func:`product_keys`, or ends with ``" " +`` the
    label's whole key (a publisher-prefixed product, ``google llc google chrome``): the rule the
    unanchored ``LIKE '% key'`` of the read applied in the database, which no index serves.
    Each stored key is indexed by its word suffixes once, so the cost is linear in keys plus labels.
    A stored key with trailing qualifiers (``mozilla thunderbird (x64 fr)``) is also indexed by its
    :func:`product_match_key` form, so it is covered by the label of its product (#2748).
    #6720: and every stored key that writes the program otherwise (:func:`_respelled_keys`).
    """
    stored = list(dict.fromkeys(k for k in stored if k))
    distinct = tuple(stored)
    by_form: dict[str, list[str]] = {}
    by_suffix: dict[str, list[str]] = {}
    for key in stored:
        for form in dict.fromkeys((key, product_match_key(key))):
            by_form.setdefault(form, []).append(key)
            rest = form
            while " " in rest:
                rest = rest.split(" ", 1)[1]
                by_suffix.setdefault(rest, []).append(key)
    out: dict[str, None] = {}
    for label in dict.fromkeys(labels):
        keys = product_keys(label)
        if not keys:
            continue
        if fixed_versions.names_macos_alone(label):
            out.update(dict.fromkeys(key for key in stored if fixed_versions.names_macos(key)))
        for key in keys:
            for found in by_form.get(key, ()):
                out[found] = None
        for found in by_suffix.get(keys[0], ()):
            out[found] = None
        out.update(dict.fromkeys(_respelled_keys(distinct, keys)))
    return sorted(out)


async def _covered_product_keys(db: AsyncSession, organization_id: uuid.UUID, labels: list[str]) -> list[str]:
    """The organization's stored product keys *labels* cover (:func:`matching_product_keys`).

    The distinct stored keys are read once per organization and minute, shared by concurrent callers
    and dropped by every writer of the installations (:func:`software_store.stored_product_keys`,
    #6248), then matched in a thread.
    """
    from app.services.inventory import software_store

    stored = await software_store.stored_product_keys(db, organization_id)
    return await asyncio.to_thread(matching_product_keys, list(stored), labels)


#: Seconds an :func:`inventory_versions` answer is reused for the same organization and labels, so
#: the cases list does not re-read and re-count the inventory on every read (#2072).
INVENTORY_CACHE_TTL_SECONDS = 120.0
_INVENTORY_CACHE_SIZE = 64
#: Per (organization, labels): when it was read, then the answer without the language package rows
#: and the answer with them (#2375).
_INVENTORY_CACHE: dict[
    tuple[uuid.UUID, tuple[str, ...]], tuple[float, tuple[dict[str, dict[str, int]], dict[str, dict[str, int]]]]
] = {}


def inventory_version_answers(
    rows: Iterable[Any], os_assets: Mapping[str, list[dict[str, Any]]], labels: Iterable[str]
) -> tuple[dict[str, dict[str, int]], dict[str, dict[str, int]]]:
    """The :func:`inventory_version_counts` answers without and with the language package rows (pure, #2375).

    *rows* are ``(vendor, product, version, asset_ids, language_package)`` groups: a row whose purl
    names a language ecosystem (:func:`language_package_row`, the MinIO SDK of a repository) is
    left out of the first answer, which a CVE of a server or OS product reads, and kept in the
    second, which a CVE of a language package reads: the rule :func:`package_case_rows` applies
    to a case's running versions (#2223), so the issue and the case count the same rows.
    """
    labels = list(labels)
    # #6720: a CVE of a language package names a package, compared as written; so is any row that carries a purl.
    every = [(*row[:4], True) for row in rows]
    server = [(*row[:4], any(row[5:])) for row in rows if not row[4]]
    return inventory_version_counts(server, os_assets, labels), inventory_version_counts(every, os_assets, labels)


async def inventory_versions(
    db: AsyncSession, organization_id: uuid.UUID, labels: Iterable[str], *, language_packages: bool = False
) -> dict[str, dict[str, int]]:
    """Per product label, the known versions the device inventory reports with their asset counts (#2038).

    The same rows :func:`read_running_versions` reads for a case, so the CVE matcher checks every
    version a case shows as running: language package rows (``pkg:pypi/minio`` of a repository)
    count only with *language_packages*, the answer a CVE of a language package reads (#2375, the
    rule of :func:`package_case_rows`). Both answers come from one read and are cached together.
    ``{}`` when the store cannot be read (the matcher then keeps the versions of the software
    entities and the profile).
    """
    wanted = [label for label in dict.fromkeys(labels) if product_keys(label)]
    if not wanted:
        return {}
    cache_key = (organization_id, tuple(sorted(wanted)))
    cached = _INVENTORY_CACHE.get(cache_key)
    if cached is not None and time.monotonic() - cached[0] < INVENTORY_CACHE_TTL_SECONDS:
        return cached[1][1 if language_packages else 0]
    soft = OrganizationAssetSoftware
    package, carried = language_package_row(soft), carried_by_package(soft)
    rows: list[Any] = []
    os_assets: dict[str, list[dict[str, Any]]] = {}
    try:
        async with db.begin_nested():
            covered = await _covered_product_keys(db, organization_id, wanted)
            for start in range(0, len(covered), _INVENTORY_KEYS_CHUNK):
                keys = covered[start : start + _INVENTORY_KEYS_CHUNK]
                rows.extend(
                    (
                        await db.execute(
                            select(
                                func.min(soft.vendor),
                                func.min(soft.product),
                                soft.version,
                                func.array_agg(func.distinct(soft.asset_id)),
                                package,
                                carried,
                            )
                            .where(soft.organization_id == organization_id, soft.product_key.in_(keys))
                            .group_by(soft.vendor_key, soft.product_key, soft.version, package, carried)
                        )
                    ).all()
                )
            for family in sorted({f for f in (os_family_of(label) for label in wanted) if f}):
                os_assets[family] = await _read_os_assets(db, organization_id, family)
    except Exception:  # the inventory never breaks the issues read
        logger.info("CTEM inventory versions unavailable", exc_info=True)
        return {}
    # Pure and CPU-bound on a large inventory: off the event loop so no request waits on it.
    answers = await asyncio.to_thread(inventory_version_answers, rows, os_assets, wanted)
    _INVENTORY_CACHE[cache_key] = (time.monotonic(), answers)
    while len(_INVENTORY_CACHE) > _INVENTORY_CACHE_SIZE:
        _INVENTORY_CACHE.pop(next(iter(_INVENTORY_CACHE)))
    return answers[1 if language_packages else 0]


def inventory_platform_sets(rows: Iterable[Any], labels: Iterable[str]) -> dict[str, tuple[str, ...]]:
    """Per product label, the platforms (``os_family``) of every asset running it (pure, #2152).

    *rows* are ``(vendor, product, asset_count, platforms)`` groups of the asset software, joined
    to their asset; a row matches a label by :func:`matches_case` (the rule
    :func:`inventory_version_counts` reads). A label is answered only when every asset running it
    reports a platform: one asset with none (``None`` or blank) leaves the label out, so the
    platform is never guessed. Platforms are sorted and named as the inventory stores them.
    """
    rows = list(rows)
    keys, index = _row_index(rows)
    out: dict[str, tuple[str, ...]] = {}
    for label in dict.fromkeys(labels):
        folded = _key(label)
        found: set[str] = set()
        unknown = False
        for i in _label_candidates(index, folded):
            vendor_key, product_key = keys[i]
            if not keys_match(folded, vendor_key, product_key, package=any(rows[i][4:])):
                continue
            for platform in rows[i][3] or (None,):
                named = _platform(platform)
                if named is None:
                    unknown = True
                else:
                    found.add(named)
        if found and not unknown:
            out[label] = tuple(sorted(found))
    return out


async def inventory_platforms(
    db: AsyncSession, organization_id: uuid.UUID, labels: Iterable[str]
) -> dict[str, tuple[str, ...]]:
    """Per product label, the platforms of every asset running it, when all are known (#2152).

    One grouped read per chunk of the stored product keys the labels cover
    (:func:`matching_product_keys`), joined on the asset row (bind parameters are the
    organization and the product keys). A language package row (the SDK of a repository) is not
    the product running on an asset and gives no platform (#2375). ``{}`` when the store cannot be
    read: the CVE matcher then evaluates no platform, as before.
    """
    wanted = [label for label in dict.fromkeys(labels) if product_keys(label)]
    if not wanted:
        return {}
    soft = OrganizationAssetSoftware
    asset = OrganizationAsset
    carried = carried_by_package(soft)
    rows: list[Any] = []
    try:
        async with db.begin_nested():
            covered = await _covered_product_keys(db, organization_id, wanted)
            for start in range(0, len(covered), _INVENTORY_KEYS_CHUNK):
                keys = covered[start : start + _INVENTORY_KEYS_CHUNK]
                rows.extend(
                    (
                        await db.execute(
                            select(
                                func.min(soft.vendor),
                                func.min(soft.product),
                                func.count(func.distinct(soft.asset_id)),
                                func.array_agg(func.distinct(asset.fields["os_family"]["value"].astext)),
                                carried,
                            )
                            .join(asset, asset.id == soft.asset_id)
                            .where(
                                soft.organization_id == organization_id,
                                asset.organization_id == organization_id,
                                soft.product_key.in_(keys),
                                ~language_package_row(soft),
                            )
                            .group_by(soft.vendor_key, soft.product_key, carried)
                        )
                    ).all()
                )
    except Exception:  # the inventory never breaks the issues read
        logger.info("CTEM inventory platforms unavailable", exc_info=True)
        return {}
    return await asyncio.to_thread(inventory_platform_sets, rows, wanted)


async def software_asset_count(db: AsyncSession, organization_id: uuid.UUID, product_label: str | None) -> int:
    """The assets the organization software named *product_label* counts (#2450), ``0`` when none or unreadable.

    The profile's software row whose shown name (``vendor product``) is the case's label, read on its
    own ``vendor_key`` / ``product_key``: a language package row (the SDK of a repository) is not the
    product running (#2223). When it counts assets and the case read none, the match failed: the
    case says so, never that no asset runs the product.
    """
    label = _key(product_label)
    if not label:
        return 0
    software, soft = OrganizationSoftware, OrganizationAssetSoftware
    try:
        async with db.begin_nested():
            count = (
                await db.execute(
                    select(func.count(func.distinct(soft.asset_id)))
                    .join(
                        software,
                        and_(
                            software.organization_id == soft.organization_id,
                            software.vendor_key == soft.vendor_key,
                            software.product_key == soft.product_key,
                        ),
                    )
                    .where(
                        soft.organization_id == organization_id,
                        software.name_key == label[:300],
                        ~language_package_row(soft),
                    )
                )
            ).scalar()
    except Exception:  # the inventory never breaks a case read
        logger.info("CTEM software asset count unavailable", exc_info=True)
        return 0
    return int(count or 0)


async def inventory_sources(db: AsyncSession, organization_id: uuid.UUID) -> list[str] | None:
    """The sources the organization's asset software was imported from, sorted (#1736).

    Named when a case's product runs on no asset, so an ask never asks a person
    what an imported source already answered. ``None`` when the store cannot be read.
    """
    soft = OrganizationAssetSoftware
    source = func.jsonb_array_elements_text(soft.sources).label("source")
    try:
        async with db.begin_nested():
            result = await db.execute(select(source).where(soft.organization_id == organization_id).distinct())
    except Exception:  # the inventory never breaks a case read
        logger.info("CTEM inventory sources unavailable", exc_info=True)
        return None
    return sorted({str(name) for (name,) in result.all() if name})


def affected_assets(issues: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """The assets the visible issues of a case name, one row per asset (pure).

    *issues* are the rendered issues of the case read (restricted rows carry no
    asset and are skipped). Each row counts the issues naming the asset, the open
    ones, whether one of them is known exploited and the highest CVSS; the rows
    most exposed come first (open issues, then KEV, then CVSS, then the name).
    Names fold case and spaces, the first spelling met is shown. KEV and CVSS
    are the facts of the issue's CVE folded across every visible source: an
    asset named by an OpenAEV finding of a CVE that OpenCTI marks known
    exploited reads KEV yes (UX r1 B3 on #1324).
    """
    visible = [issue for issue in issues if not issue.get("restricted")]
    cve_kev: dict[str, bool] = {}
    cve_cvss: dict[str, float] = {}
    #: #4442: the CVSS version of the score kept per CVE, when the issue giving it names one.
    cve_version: dict[str, str | None] = {}
    for issue in visible:
        cve = str(issue.get("cve") or "").strip().upper()
        if not cve:
            continue
        cve_kev[cve] = cve_kev.get(cve, False) or bool(issue.get("kev"))
        cvss = issue.get("cvss")
        if isinstance(cvss, int | float) and cvss > cve_cvss.get(cve, -1.0):
            cve_cvss[cve] = float(cvss)
            cve_version[cve] = issue.get("cvss_version") or None
    rows: dict[str, dict[str, Any]] = {}
    for issue in visible:
        cve = str(issue.get("cve") or "").strip().upper()
        kev = bool(issue.get("kev")) or cve_kev.get(cve, False)
        cvss = cve_cvss.get(cve, issue.get("cvss")) if cve else issue.get("cvss")
        version = cve_version.get(cve) if cve in cve_cvss else (issue.get("cvss_version") or None)
        for name in dict.fromkeys(str(a).strip() for a in issue.get("assets") or () if str(a).strip()):
            row = rows.setdefault(
                _key(name),
                {"name": name, "issue_count": 0, "open_issue_count": 0, "kev": False, "max_cvss": None},
            )
            # #4295: the other names the issue gives this inventory asset (hostname, FQDN), on its one row.
            found = issue.get("asset_aliases")
            if isinstance(found, Mapping) and found.get(name):
                from app.services.ctem_case_assets import add_aliases

                add_aliases(row, found[name])
            # #6688: the inventory asset of a name a device id decided, whatever that name matches.
            if name in (known := issue.get("asset_ids") or {}):
                row["asset_id"] = str(known[name])
            row["issue_count"] += 1
            row["open_issue_count"] += 1 if issue.get("open") else 0
            row["kev"] = row["kev"] or kev
            if isinstance(cvss, int | float) and (row["max_cvss"] is None or cvss > row["max_cvss"]):
                row["max_cvss"] = float(cvss)
                # #4442: the version of that highest score, dropped when the issue giving it names none.
                if version:
                    row["max_cvss_version"] = str(version)
                else:
                    row.pop("max_cvss_version", None)
    ordered = sorted(
        rows.values(),
        key=lambda r: (-r["open_issue_count"], not r["kev"], -(r["max_cvss"] or 0.0), _key(r["name"])),
    )
    return {
        "assets": ordered[:MAX_ASSETS],
        "asset_count": len(ordered),
        "more_assets": max(0, len(ordered) - MAX_ASSETS),
    }


def copy_place(row: Mapping[str, Any]) -> str | None:
    """Where an inventory row's copy is (pure, #6720): the product it ships in, else its first path, else ``None``."""
    return str(row.get("bundled_in") or "").strip() or next(iter(install_paths(row)), None)


def second_copy(copies: Iterable[Mapping[str, Any]], verdict: str | None) -> dict[str, Any] | None:
    """The copy that keeps an asset from reading fixed, when the asset also runs one on the fix (pure, #6720).

    *copies* are the asset's ``{version, status, where}``, *verdict* its status. ``{version, where, fixed}``: the
    lowest version of that status, where it is when the inventory says it, and the versions read on the fix. ``None``
    when no copy is on the fix, or when the other one's version cannot be read.
    """
    held = list(copies)
    fixed = sorted({str(c["version"]) for c in held if c["status"] == "fixed"})
    if not fixed or verdict not in {"below_fixed", "not_comparable"}:
        return None
    behind = [c for c in held if c["status"] == verdict and fixed_versions.parse_version(c["version"]) is not None]
    if not behind:
        return None
    lowest = min(behind, key=lambda c: (fixed_versions.parse_version(c["version"]) or (), not c["where"]))
    return {"version": lowest["version"], "where": lowest["where"], "fixed": fixed}


def versions_on_assets(
    rows: Iterable[Mapping[str, Any]],
    *,
    product_label: str | None,
    fixed_version: str | None,
    fixed_versions_by_platform: Mapping[str, str] | None = None,
    platform_neutral: bool = False,
    fixed_lines: Iterable[str] = (),
    one_reading: Iterable[str] = (),
    fixed_ranges: Iterable[Mapping[str, str]] = (),
    flaw: CaseFlaw = NO_FLAW,
) -> dict[str, dict[str, Any]]:
    """Per asset name key, the versions of the case's product it runs (pure).

    *fixed_lines* (#3954): one fix per release line, each version compared with its own line's.
    *fixed_ranges* (#4360): the vulnerable ranges of a package case (:func:`signal_fix_ranges`), so an
    asset gets the same status as its row of :func:`running_versions`: ``below_fixed`` only inside a
    range, :data:`NOT_AFFECTED` outside every range.
    *one_reading* (#4183): the asset ids whose rows are one reading; such an asset takes the status
    of its highest version and lists the others in ``also_reported``, as :func:`running_versions`.

    *rows* hold ``name``, ``asset_id``, ``vendor``, ``product``, ``version``,
    ``sources`` and optionally ``platform`` (one software entry of one asset).
    With a fixed version known, each asset gets the worst status of its
    versions against the fix of its platform, as :func:`running_versions`
    counts it (``status_reason`` when the fix is not known for its platform).
    *platform_neutral* (a patch case, #3885): the fixed build holds on every
    platform, so assets of several platforms are compared with it, never
    ``not_comparable``.
    """
    kept = [r for r in rows if row_matches(product_label, r)]
    resolver = FixResolver(
        fixed_version,
        fixed_versions_by_platform,
        (_platform(r.get("platform")) for r in kept),
        platform_neutral=platform_neutral,
        lines=fixed_lines,
        ranges=fixed_ranges,
        product=product_label,
        flaw=flaw,
    )
    single = {str(a) for a in one_reading}
    out: dict[str, dict[str, Any]] = {}
    seen: dict[str, list[tuple[str, str, str | None]]] = {}
    copies: dict[str, list[dict[str, Any]]] = {}
    for row in kept:
        version = str(row.get("version") or "").strip() or UNKNOWN
        platform = _platform(row.get("platform"))
        name = _key(row.get("name"))
        entry = out.setdefault(name, {"asset_id": str(row.get("asset_id") or ""), "versions": [], "sources": []})
        if platform and not entry.get("platform"):
            entry["platform"] = platform
        if version not in entry["versions"]:
            entry["versions"].append(version)
        for source in row.get("sources") or ():
            if source and str(source) not in entry["sources"]:
                entry["sources"].append(str(source))
        if resolver.known:
            status, reason = resolver.status(version, platform)
            seen.setdefault(name, []).append((version, status, reason))
            copies.setdefault(name, []).append({"version": version, "status": status, "where": copy_place(row)})
    for name, entry in out.items():
        if name in seen:
            verdict, why, runs = asset_verdict(seen[name], highest=entry["asset_id"] in single)
            entry["status"] = verdict
            if why:
                entry["status_reason"] = why
            entry.update(_also_reported(entry["versions"], runs))
            if copy := second_copy(copies[name], verdict):
                entry["second_copy"] = copy
        entry["versions"].sort(key=lambda v: (fixed_versions.parse_version(v) is None, v))
        entry["sources"].sort()
    return out


#: How an issue's asset list was filled when its source names none (#2047).
ASSETS_FROM_INVENTORY = "inventory"


def attribute_assets(issues: list[dict[str, Any]], names: Iterable[str]) -> int:
    """Give each visible issue that names no asset the assets running the case's product (pure, #2047).

    A CVE read from OpenCTI on a product names no host: on an upgrade case every asset running the
    product is exposed to it, so its list is the inventory's. An issue with assets of its own keeps
    them; a restricted row is left as is. Answers how many issues were filled.
    """
    running = list(dict.fromkeys(str(n).strip() for n in names if str(n or "").strip()))
    if not running:
        return 0
    filled = 0
    for issue in issues:
        if issue.get("restricted") or issue.get("assets"):
            continue
        issue["assets"] = list(running)
        issue["assets_from"] = ASSETS_FROM_INVENTORY
        filled += 1
    return filled


async def running_asset_names(db: AsyncSession, case: Any) -> list[str]:
    """The names of the assets running an upgrade *case*'s product (software or OS rows), ``[]`` when none."""
    if getattr(case, "remediation_kind", None) != "upgrade":
        return []
    # A case opened with no product label is named by its signals' package (#3485).
    label = await signal_product_label(db, case)
    keys = product_keys(label)
    if not keys:
        return []
    family = os_family_of(label)
    try:
        async with db.begin_nested():
            rows = await _read_running_names(db, case.organization_id, keys, getattr(case, "id", None))
            os_assets = await _read_os_assets(db, case.organization_id, family) if family else []
    except Exception:  # the inventory never breaks a case read
        logger.info("CTEM case running assets unavailable", exc_info=True)
        return []
    names = [name for name, row in rows if row_matches(label, row)]
    names += [str(a.get("name") or "") for a in os_assets]
    return sorted(dict.fromkeys(n for n in names if n), key=_key)


async def assets_for_case(db: AsyncSession, case: Any, issues: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """The affected assets of a case as its reader sees them, with the version each runs (#1176 slice 3b).

    The assets come from the visible issues only; an upgrade case adds, per
    asset, the versions of its product the inventory reports (``versions``,
    ``sources``, ``status`` against the fixed version) and ``version_source``
    ``inventory``; any other case, or an inventory that cannot be read, answers
    ``version_source`` ``none``, never a version typed in the software inventory.
    """
    answer = affected_assets(issues)
    answer["version_source"] = "none"
    if getattr(case, "remediation_kind", None) == "patch" and answer["assets"]:
        return await _patch_assets(db, case, answer)
    if getattr(case, "remediation_kind", None) != "upgrade" or not answer["assets"]:
        return answer
    # A case opened with no product label is named by its signals' package (#3485).
    label = await signal_product_label(db, case)
    keys = product_keys(label)
    if not keys:
        return answer
    names = [_key(a["name"]) for a in answer["assets"]]
    family = os_family_of(label)
    try:
        shared = await names_of_several(db, case, answer["assets"])
        pinned = {str(a["asset_id"]): _key(a["name"]) for a in answer["assets"] if a.get("asset_id")}
        by_id: dict[str, Any] = {"asset_ids": list(pinned)} if pinned else {}
        async with db.begin_nested():
            found = await _read_asset_rows(
                db, case.organization_id, keys, names, family, getattr(case, "id", None), **by_id
            )
            os_assets = await _read_os_assets(db, case.organization_id, family, names, **by_id) if family else []
            found, os_assets = on_own_names(found, pinned, shared), on_own_names(os_assets, pinned, shared)
    except Exception:  # the inventory never breaks a case read
        logger.info("CTEM case asset versions unavailable", exc_info=True)
        return answer
    counted_assets = {str(r["asset_id"]) for r in found if row_matches(label, r)}
    found = [*found, *os_rows(os_assets, product_label=label, skip=counted_assets)]
    # #4360: the same vulnerable ranges as the Running versions card, read at view time.
    ranges = signal_fix_ranges(await _signal_evidences(db, case) or [])
    by_asset = versions_on_assets(
        found,
        product_label=label,
        fixed_version=case.fixed_version,
        fixed_versions_by_platform=_case_platform_fixes(case),
        fixed_ranges=tuple(ranges),
        flaw=CaseFlaw(upgrade=True),
    )
    fold_shared_names(by_asset, answer["assets"])
    answer["platform_unverified"] = any(s.get("status_reason") == FIX_NOT_KNOWN_FOR_PLATFORM for s in by_asset.values())
    answer["version_source"] = "inventory"
    for row in answer["assets"]:
        seen = by_asset.get(_key(row["name"]))
        # #4039: whether the inventory reads the case's product on the asset; ``in_inventory`` (the asset
        # exists) is settled by the read's name lookup (ctem_case_assets.mark_inventory_rows).
        row["product_read"] = row["in_inventory"] = seen is not None
        if seen:
            row.update(seen)
        if row.get("ambiguous"):
            row["in_inventory"] = False  # #4417: no one asset is picked
    return answer


#: Between a name several assets carry and the id of one of them, while what each runs is read apart (#6705).
_ONE_OF = "\x00"
#: #6705: the ``status_reason`` of a name several assets carry whose assets read are fixed, the others not read.
SHARED_NAME_IN_PART = "the inventory reads the product on some of the assets of this name only"


async def names_of_several(db: AsyncSession, case: Any, rows: Iterable[dict[str, Any]]) -> frozenset[str]:
    """The names of the affected-asset *rows* several inventory assets carry and the case settles on none (#6705).

    One statement; the rest only when a name is shared. A name the case settles (:func:`_case_names`, the rule of the
    totals and of the closes, then the device id of ``ctem_case_assets.resolve_named_rows``) gives its row that
    ``asset_id``; any other marks its row ``ambiguous``. Raises when the inventory cannot be read.
    """
    from app.services import ctem_case_assets as case_assets

    organization_id = getattr(case, "organization_id", None)
    by_name = {_key(r["name"]): r for r in rows if not r.get("asset_id")}
    if not by_name or organization_id is None:
        return frozenset()
    asset = OrganizationAsset
    several = (
        select(asset.name_key)
        .where(asset.organization_id == organization_id, asset.name_key.in_([n[:300] for n in by_name]))
        .group_by(asset.name_key)
        .having(func.count() > 1)
    )
    async with db.begin_nested():
        names = [n for n in (await db.execute(several)).scalars() if n in by_name]
    if not names:
        return frozenset()
    members = await case_members(db, case)
    asked = [*members.names, *(a for n in names for a in (n, *(by_name[n].get("aliases") or ())))]
    async with db.begin_nested():
        _ids, _found, settled = await _case_names(db, organization_id, asked, members)
    for name in names:
        if hit := settled.get(case_assets.asset_key(name)):
            by_name[name]["asset_id"] = hit[0]
    left = [by_name[n] for n in names if not by_name[n].get("asset_id")]
    if left:
        device_ids = await case_assets.case_device_ids(db, getattr(case, "id", None))
        await case_assets.resolve_named_rows(db, organization_id, left, device_ids=device_ids)
    for row in left:
        if not row.get("asset_id"):
            row["ambiguous"] = True
    return frozenset(n for n in names if not by_name[n].get("asset_id"))


def fold_shared_names(by_name: dict[str, dict[str, Any]], rows: Iterable[Mapping[str, Any]]) -> None:
    """The entries :func:`on_own_names` kept apart, one per shared name again, in place (pure, #6705)."""
    held: dict[str, list[dict[str, Any]]] = {}
    for key in [k for k in by_name if _ONE_OF in k]:
        held.setdefault(key.partition(_ONE_OF)[0], []).append(by_name.pop(key))
    matches = {_key(r["name"]): r.get("inventory_matches") for r in rows}
    for name, entries in held.items():
        by_name[name] = _one_of_several(entries, matches.get(name))


def _one_of_several(entries: list[dict[str, Any]], matches: Any) -> dict[str, Any]:
    """What is read of the assets of one name, never as one computer's (pure, #6705): no asset, the worst status.

    *matches* is how many assets carry the name: with one of them not read, it is never on the fix.
    """
    statuses = [e.get("status") for e in entries]
    settled = {"fixed", "not_affected"}
    worst = next((s for s in ("below_fixed", *statuses) if s in statuses and s not in settled), None)
    out: dict[str, Any] = {
        key: list(dict.fromkeys(v for e in entries for v in e.get(key) or ()))
        for key in ("versions", "sources", "also_reported", "affected_no_fix")
        if any(e.get(key) for e in entries)
    }
    if worst:
        out["status"] = worst
        if why := next((e.get("status_reason") for e in entries if e.get("status") == worst), None):
            out["status_reason"] = why
    elif any(statuses):
        if len(entries) == matches:
            out["status"] = "fixed" if "fixed" in statuses else "not_affected"
        else:
            out["status"], out["status_reason"] = "not_comparable", SHARED_NAME_IN_PART
    # The newest reading below the fix says it is exposed; every reading, so the oldest, says it is not.
    deciding = [e for e in entries if e.get("status") == worst] if worst else entries
    pick = max if worst == "below_fixed" else min
    if all(e.get("version_reading") for e in deciding):
        out["version_reading"] = pick((e["version_reading"] for e in deciding), key=lambda r: r["synced_at"])
    if all(e.get("products_read_at") for e in deciding):
        out["products_read_at"] = pick(e["products_read_at"] for e in deciding)
    return out


def on_own_names(
    rows: list[dict[str, Any]], pinned: Mapping[str, str], shared: Collection[str] = ()
) -> list[dict[str, Any]]:
    """The inventory *rows* under the name the case gives their asset (pure, #6688).

    *pinned* maps the assets a device id decided to that name. Another asset of the same name keeps one of its own,
    so what one computer runs is never said of the other. #6705: nor is it for the assets of a *shared* name, each
    kept apart until :func:`fold_shared_names`.
    """
    if not pinned and not shared:
        return rows
    taken = set(pinned.values())
    out = []
    for row in rows:
        asset_id, name = str(row.get("asset_id") or ""), _key(row.get("name"))
        if name in shared:
            out.append({**row, "name": f"{name}{_ONE_OF}{asset_id}"})
        if asset_id in pinned:
            out.append({**row, "name": pinned[asset_id]})
        elif name in taken and name not in shared:
            own = f"({asset_id[:8]})"
            out.append({**row, "name": f"{name} {own}", "display": f"{row.get('display') or row.get('name')} {own}"})
        elif name not in shared:
            out.append(row)
    return out


def exposed_first(answer: dict[str, Any]) -> dict[str, Any]:
    """*answer* (:func:`assets_for_case`) with the assets still exposed first and ``exposed_count`` (pure, #3885).

    An asset the inventory reads at or above the fix (``status`` ``fixed``) is not exposed and
    goes after the others, its order kept; an asset not read, or not comparable, stays exposed:
    doubt counts as exposure.
    """
    assets = answer.get("assets") or []
    answer["assets"] = [a for a in assets if a.get("status") != "fixed"] + [
        a for a in assets if a.get("status") == "fixed"
    ]
    fixed = sum(1 for a in assets if a.get("status") == "fixed")
    answer["fixed_count"] = fixed
    answer["exposed_count"] = max(0, int(answer.get("asset_count") or len(assets)) - fixed)
    return answer


#: How an asset the case's issues do not name joined a patch case: the inventory runs it below the fix.
JOINED_FROM_INVENTORY = "inventory"


def _seen_at(value: Any) -> str | None:
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def newest_readings(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Per asset and product, only the rows of its newest inventory reading (pure, #3885 point 3).

    Two sources may report the same product on one asset at different versions (one synced
    after an upgrade, one before): the newest ``last_seen`` wins, whichever source it is. A
    row without a date counts only when no dated row reads that product on that asset.
    """
    kept = [dict(r) for r in rows]
    newest: dict[tuple[str, str, str], str] = {}
    for row in kept:
        seen = _seen_at(row.get("last_seen"))
        key = (str(row.get("asset_id") or row.get("name") or ""), _key(row.get("vendor")), _key(row.get("product")))
        if seen and seen > newest.get(key, ""):
            newest[key] = seen
    out = []
    for row in kept:
        key = (str(row.get("asset_id") or row.get("name") or ""), _key(row.get("vendor")), _key(row.get("product")))
        top = newest.get(key)
        if top is None or _seen_at(row.get("last_seen")) == top:
            out.append(row)
    return out


def one_reading_assets(rows: Iterable[Mapping[str, Any]], product_label: str | None) -> list[str]:
    """The asset ids whose rows of the case's product are ONE reading of one install (pure, #4183).

    *rows* are already cut to each asset's newest reading (:func:`newest_readings`). An asset counts
    when every row of the product on it is dated with the same ``last_seen`` (one sync), exactly one
    row is an install and every other row is a Store package registration (``raw_product`` a package
    identity such as ``Microsoft.MicrosoftEdge.Stable``), and the install holds the highest parsed
    version: the registration lags the install that runs. Two installs of one sync (a side-by-side
    install of an older version), rows of different dates, an undated row, or a registration above
    the install keep the worst status (#3885, #3895): an older install still present is exposure.
    """
    grouped: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        asset = str(row.get("asset_id") or "")
        if asset and row_matches(product_label, row):
            grouped.setdefault(asset, []).append(row)
    return sorted(a for a, found in grouped.items() if _one_install_with_registrations(found))


def _one_install_with_registrations(found: list[Mapping[str, Any]]) -> bool:
    """Whether *found* (one asset's rows of one product) is one dated sync of ONE install and its Store registrations."""
    dates = {_seen_at(r.get("last_seen")) for r in found}
    if len(found) < 2 or len(dates) != 1 or None in dates:
        return False
    # #6720: a name with a dot that is the product's own (``Node.js``) is an install, never a Store registration.
    installs = [
        r
        for r in found
        if not is_package_identity(r.get("raw_product")) or _key(r.get("raw_product")) == _key(r.get("product"))
    ]
    if len(installs) != 1:
        return False
    top = fixed_versions.parse_version(str(installs[0].get("version") or ""))
    if top is None:
        return False
    for row in found:
        key = fixed_versions.parse_version(str(row.get("version") or ""))
        if key is not None and key > top:
            return False
    return True


def reading_provenance(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any] | None:
    """``{sources, synced_at}`` of the newest reading among *rows*, ``None`` when none is dated (pure)."""
    dated = [(s, r) for r in rows if (s := _seen_at(r.get("last_seen")))]
    if not dated:
        return None
    top = max(s for s, _r in dated)
    sources = sorted({str(x) for s, r in dated if s == top for x in r.get("sources") or () if x})
    return {"sources": sources, "synced_at": top}


async def _patch_assets(db: AsyncSession, case: Any, answer: dict[str, Any]) -> dict[str, Any]:
    """The affected assets of a patch *case* with the versions of its products each runs (#3885).

    Each product is compared with its own fix; an asset running several of them takes the
    worst status; per asset and product the newest inventory reading wins (:func:`newest_readings`)
    and the row names it (``version_reading``: sources and sync date). An inventory asset the
    issues do not name but that runs a product below its fix joins the case (``joined_from``
    ``inventory``) instead of staying outside it. A patch case whose fix is not known, or an
    inventory that cannot be read, keeps ``version_source`` ``none``.
    """
    products = patch_products(case)
    if not products:
        return answer
    try:
        shared = await names_of_several(db, case, answer["assets"])
    except Exception:  # the inventory never breaks a case read
        logger.info("CTEM patch case names unavailable", exc_info=True)
        return answer
    # #6325: a product the case names that follows a map product's builds (WebView2 Runtime with Edge) is read too,
    # so its member is never set apart as running no affected product.
    _names, named, _ids = await patch_case_members(db, case)
    flaw = await flaw_of_case(db, case)
    plan = patch_read_plan(products, [*named, getattr(case, "product_label", None)])
    merged: dict[str, dict[str, Any]] = {}
    shown: dict[str, str] = {}
    # #6302: the assets of each OS family the case's products name, read once, placed on their release's fix.
    by_family = os_product_fixes(products)
    placed: dict[str, list[Mapping[str, Any]]] = {}
    unplaced: list[Mapping[str, Any]] = []
    pinned = {str(a["asset_id"]): _key(a["name"]) for a in answer["assets"] if a.get("asset_id")}
    try:
        for family, product_fixes in by_family.items():
            async with db.begin_nested():
                family_assets = on_own_names(await _read_os_assets(db, case.organization_id, family), pinned, shared)
            on_product, off_line = os_assets_by_product(family_assets, product_fixes)
            placed.update(on_product)
            unplaced += [{**a, "family": family} for a in off_line]
        case_id = getattr(case, "id", None)
        read: dict[str, list[dict[str, Any]]] = {}
        # #6303: the products of one family (or of none) are one statement, never one per product.
        for group_family, group in plan_reads.by_family(label for label, _fixed in plan).items():
            try:
                async with db.begin_nested():
                    read |= await plan_reads.asset_rows(
                        db, case.organization_id, group, family=group_family, case_id=case_id, readings=2
                    )
            except Exception:  # each product then reads its own rows
                logger.info("CTEM patch case products not read together", exc_info=True)
        for product, fixed in plan:
            keys = product_keys(product)
            if not keys:
                continue
            if product in read:
                found = read[product]
            else:  # the read of every product failed, or reached the cap each product has for itself
                async with db.begin_nested():
                    found = await _read_asset_rows(
                        db, case.organization_id, keys, None, os_family_of(product), case_id, readings=2
                    )
            found = on_own_names(found, pinned, shared)
            if product in placed:
                counted = {str(r["asset_id"]) for r in found if row_matches(product, r)}
                found = [*found, *os_rows(placed[product], product_label=product, skip=counted)]
            states = await asyncio.to_thread(patch_product_states, product, fixed, found, flaw)
            _fold_product_states(merged, shown, product, states)
    except Exception:  # the inventory never breaks a case read
        logger.info("CTEM patch case asset versions unavailable", exc_info=True)
        return answer
    for name, entry in os_unplaced_entries(unplaced).items():
        if name not in merged:
            merged[name] = entry
            shown.setdefault(name, str(entry.pop("display", "") or name))
    # #6661: then the products the scope gate verified, on the case's members alone: never an asset that joins.
    try:
        gate = await gate_products.of_case(db, case)
    except Exception:  # the signals never break a case read; no member is set apart on this one
        logger.info("CTEM patch case gate products unavailable", exc_info=True)
        gate, answer[GATE_NOT_READ] = gate_products.GateProducts(), True
    members = {_key(row["name"]) for row in answer["assets"]}
    try:
        verified = await gate_products.read_on_members(
            db,
            case,
            gate,
            names=sorted(members),
            products=products,
            plan=[label for label, _fixed in plan],
            seen=[str(entry.get("asset_id") or "") for name, entry in merged.items() if name in members],
            flaw=flaw,
            **({"pinned": {name: asset_id for asset_id, name in pinned.items()}} if pinned else {}),
        )
    except Exception:  # the inventory never breaks a case read
        logger.info("CTEM patch case gate products unread on its members", exc_info=True)
        return answer
    for label, _fixed, states in verified:
        _fold_product_states(merged, shown, label, states)
    fold_shared_names(merged, answer["assets"])
    return exposed_first(join_patch_assets(answer, merged, shown))


def _fold_product_states(
    merged: dict[str, dict[str, Any]], shown: dict[str, str], product: str, states: Mapping[str, dict[str, Any]]
) -> None:
    """Add the *states* of one *product* (:func:`patch_product_states`) to the entries of :func:`_patch_assets`, in place."""
    for name, state in states.items():
        seen = state["seen"]
        shown.setdefault(name, state["shown"])
        defers = bool(seen.get("defers"))
        beside = defers and name in merged and not merged[name].get("defers")
        read_at = (state["reading"] or {}).get("synced_at")
        if name in merged:
            before = merged[name].get("products_read_at")
            read_at = min(before, read_at) if before and read_at else None
        entry = merged.setdefault(
            name, {"asset_id": seen.get("asset_id"), "versions": [], "sources": [], "also_reported": []}
        )
        named_as = read_group(product)
        entry["versions"] = list(
            dict.fromkeys([*entry["versions"], *(f"{named_as} {v}" for v in seen.get("versions") or ())])
        )
        # #4415: the versions one reading lists beside the one that decided, named per product.
        entry["also_reported"] = _bounded_also_reported(
            [*entry["also_reported"], *(f"{named_as} {v}" for v in seen.get("also_reported") or ())]
        )
        entry["sources"] = sorted({*entry["sources"], *(seen.get("sources") or ())})
        # #6661: every product was read at this time or later; ``None`` while one reading is undated.
        # #6757: a product that defers to one already read on the device dates nothing: its reading proves no fix.
        if not beside:
            entry["products_read_at"] = read_at
        reading = None if beside else state["reading"]
        if reading and (
            entry.get("version_reading") is None or reading["synced_at"] > entry["version_reading"]["synced_at"]
        ):
            entry["version_reading"] = reading
        # #4331: the readings the newest one won over, so the row names the disagreement.
        if state.get("older") and not beside:
            entry["older_readings"] = sorted(
                [*entry.get("older_readings", []), *state["older"]],
                key=lambda r: r["synced_at"],
                reverse=True,
            )[:3]
        status = seen.get("status")
        if _decides(status, entry.get("status"), defers=defers, held_defers=bool(entry.get("defers"))):
            entry.pop("status_reason", None)
            entry["status"], entry["defers"] = status, defers
            # #6720: the older copy that decides, named by its product.
            copy = seen.get("second_copy")
            entry["second_copy"] = {**copy, "product": named_as} if copy else None
        if seen.get("status_reason") and entry.get("status") == status and (not defers or entry["defers"]):
            entry["status_reason"] = seen["status_reason"]
        if seen.get("affected_no_fix"):
            # #6757: the product that keeps the device off the fix, named with its versions.
            named = (f"{named_as} {v}" for v in seen.get("versions") or ())
            entry["affected_no_fix"] = list(dict.fromkeys([*entry.get("affected_no_fix", []), *named]))


def os_unplaced_entries(assets: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """#6302: per asset name key, the entry of an OS asset on no release line of the case (pure).

    The inventory reads the OS on the asset, so the product is seen: the row names the build it runs and
    is ``not_comparable`` (:data:`FIX_NOT_KNOWN_FOR_LINE`; ``unknown`` when no build is read), never
    "product not seen". Doubt counts as exposure.
    """
    out: dict[str, dict[str, Any]] = {}
    for asset in assets:
        name = _key(asset.get("name"))
        if not name:
            continue
        build = str(asset.get("os_version") or "").strip() or UNKNOWN
        source = str(asset.get("source") or "").strip()
        out[name] = {
            "asset_id": str(asset.get("asset_id") or ""),
            "display": asset.get("display") or asset.get("name"),
            "versions": [f"{asset.get('family') or 'OS'} {build}"],
            "sources": [source] if source else [],
            "also_reported": [],
            "platform": asset.get("family"),
            "status": "not_comparable",
            "status_reason": FIX_NOT_KNOWN_FOR_LINE,
        }
        if build != UNKNOWN and (read_at := _seen_at(asset.get("seen_at"))):
            out[name]["version_reading"] = {"sources": [source] if source else [], "synced_at": read_at}
    return out


def patch_product_states(
    product: str,
    fixed: str | list[str] | None,
    rows: Iterable[Mapping[str, Any]],
    flaw: CaseFlaw = NO_FLAW,
) -> dict[str, dict[str, Any]]:
    """Per asset name key, the inventory state of *product* against its *fixed* version (pure, run off the loop).

    Each value holds ``seen`` (the :func:`versions_on_assets` row), ``shown`` (the asset's display
    name, ``OrganizationAsset.name``), ``reading`` (:func:`reading_provenance`) and ``older`` (#4331:
    the older readings the newest one won over, :func:`older_readings`). The rows are grouped by
    asset once, so the cost is linear in the rows read.
    """
    matching = [r for r in rows if row_matches(product, r)]
    found = newest_readings(matching)
    every: dict[str, list[Mapping[str, Any]]] = {}
    for row in matching:
        every.setdefault(_key(row.get("name")), []).append(row)
    # A product fixed on several release lines (#3954): each asset against its own line's fix.
    lines = tuple(fixed) if isinstance(fixed, list) else ()
    by_asset = versions_on_assets(
        found,
        product_label=product,
        fixed_version=None if lines or isinstance(fixed, list) else fixed,
        platform_neutral=True,
        fixed_lines=lines,
        one_reading=one_reading_assets(found, product),
        flaw=flaw,
    )
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in found:
        grouped.setdefault(_key(row.get("name")), []).append(row)
    states: dict[str, dict[str, Any]] = {}
    for name, seen in by_asset.items():
        group = grouped.get(name, [])
        reading = reading_provenance(group)
        states[name] = {
            "seen": seen,
            "shown": next((str(r.get("display") or r.get("name") or name) for r in group), name),
            "reading": reading,
            "older": older_readings(every.get(name, []), reading),
        }
    return states


def older_readings(rows: Iterable[Mapping[str, Any]], newest: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """#4331: the dated readings of *rows* older than *newest*, newest first, one per date (pure).

    Two sources may disagree on one asset: the newest reading wins (:func:`newest_readings`) and the
    other is named here, ``{sources, synced_at, versions}``, so the row's tooltip can show it.
    """
    top = (newest or {}).get("synced_at")
    by_date: dict[str, dict[str, Any]] = {}
    for row in rows:
        seen = _seen_at(row.get("last_seen"))
        if not seen or (top and seen >= top):
            continue
        entry = by_date.setdefault(seen, {"sources": set(), "synced_at": seen, "versions": set()})
        entry["sources"].update(str(s) for s in row.get("sources") or () if s)
        if row.get("version"):
            entry["versions"].add(str(row["version"]))
    return [
        {**e, "sources": sorted(e["sources"]), "versions": sorted(e["versions"])}
        for _d, e in sorted(by_date.items(), reverse=True)
    ][:3]


#: #4331: why a member of a patch case is set apart: the inventory reads none of the case's products on it.
APART_PRODUCT_NOT_SEEN = "product_not_seen"
#: #6772: why a member no product is read on stays affected: the inventory lists no software on it at all.
NO_SOFTWARE_LISTED = "no_software_listed"
#: #6772: on a row, whether the inventory could have seen the case's product on the asset (:func:`mark_software_known`).
_SOFTWARE_KNOWN = "_software_known"


async def assets_with_known_software(db: AsyncSession, case: Any, asset_ids: Iterable[str]) -> set[str]:
    """The *asset_ids* on which "product not seen" is an answer for *case*: something was read there (#6772).

    The inventory lists software on the asset, whatever it is. A case about operating systems alone is read on the
    asset's own OS, so there an asset whose OS family is known is answered too (#6302). Raises when the inventory
    cannot be read.
    """
    ids = list(dict.fromkeys(str(a) for a in asset_ids if a))
    organization_id = getattr(case, "organization_id", None)
    async with db.begin_nested():
        known = await gate_products.with_software_listed(db, organization_id, ids)
        left = [uuid.UUID(a) for a in ids if a not in known]
        products = patch_products(case)
        if left and products and all(os_family_of(product) for product, _fixed in products):
            asset = OrganizationAsset
            family = func.lower(func.trim(asset.fields["os_family"]["value"].astext))
            found = await db.execute(
                select(asset.id).where(
                    asset.organization_id == organization_id, asset.id.in_(left), family.not_in(("", UNKNOWN))
                )
            )
            known |= {str(asset_id) for (asset_id,) in found.all()}
    return known


def _product_unseen(row: Any) -> bool:
    """Whether the inventory holds the asset of *row* and reads none of the case's products on it (pure)."""
    return isinstance(row, Mapping) and bool(row.get("in_inventory")) and row.get("product_read") is False


async def mark_software_known(db: AsyncSession, case: Any, answer: dict[str, Any]) -> None:
    """Tell :func:`set_apart_unaffected` which rows of *answer* it may set apart (#6772): one read, for those rows only.

    A read that fails leaves the fact unknown on each of them: none is then set apart.
    """
    if answer.get("version_source") != "inventory":
        return
    rows = [r for r in answer.get("assets") or [] if _product_unseen(r)]
    if not rows:
        return
    known: set[str] | None = None
    try:
        known = await assets_with_known_software(db, case, [str(r.get("asset_id") or "") for r in rows])
    except Exception:  # the inventory never breaks a case read
        logger.info("CTEM case software lists unread for case %s", getattr(case, "id", None), exc_info=True)
    for row in rows:
        row[_SOFTWARE_KNOWN] = None if known is None else str(row.get("asset_id") or "") in known


def set_apart_unaffected(answer: dict[str, Any], signal_versions: Mapping[str, str] | None = None) -> dict[str, Any]:
    """*answer* (a patch case's :func:`assets_for_case`) with the members no affected product runs on set apart (#4331, pure).

    Run after the inventory rows are marked (``ctem_case_assets.mark_inventory_rows``). A member the
    inventory holds but reads none of the case's products on is not affected: ``affected`` false,
    ``apart_reason`` :data:`APART_PRODUCT_NOT_SEEN`, listed after the exposed rows and before the
    fixed ones, counted in ``not_affected_count`` and out of ``exposed_count``. An asset outside the
    inventory, or one whose version is unknown or not comparable, stays affected: doubt counts as
    exposure. Nothing is removed from the case's members.

    #6264: *signal_versions* (:func:`signal_versions_of`, by asset key) are the running versions the
    case's own signals report. A member the inventory lists without the product but whose signal
    reports it running stays affected, its ``signal_version`` set: the inventory and the signal
    disagree, and doubt counts as exposure.

    #6772: "product not seen" says nothing of an asset on which nothing was read. A row
    :func:`mark_software_known` found without any software stays affected, its ``unread_reason``
    :data:`NO_SOFTWARE_LISTED`; one whose software list could not be read stays affected too.
    """
    # #6661: what the scope gate verified could not be read, so an unseen product proves nothing.
    gate_not_read = answer.pop(GATE_NOT_READ, False)
    if answer.get("version_source") != "inventory":
        return answer
    from app.services.ctem_case_assets import asset_key

    assets = answer.get("assets") or []
    apart = []
    for row in assets:
        reported = signal_versions or {}
        version = reported.get(f"id:{row.get('asset_id')}") or reported.get(asset_key(row.get("name")))
        if version and not row.get("signal_version"):
            row["signal_version"] = version
        known = row.pop(_SOFTWARE_KNOWN, True)
        unseen = _product_unseen(row) and not row.get("signal_version")
        if unseen and known is False:
            row["unread_reason"] = NO_SOFTWARE_LISTED
        unaffected = unseen and known is True and not gate_not_read
        row["affected"] = not unaffected and row.get("status") != "fixed"
        if unaffected:
            row["apart_reason"] = APART_PRODUCT_NOT_SEEN
            apart.append(row)
    answer["assets"] = (
        [a for a in assets if a["affected"]] + apart + [a for a in assets if not a["affected"] and a not in apart]
    )
    answer["not_affected_count"] = len(apart)
    if "exposed_count" in answer:
        answer["exposed_count"] = max(0, int(answer["exposed_count"] or 0) - len(apart))
    return answer


def signal_versions_of(signals: Iterable[Any], named: SignalNames | None = None) -> dict[str, str]:
    """#6264: per asset key, the running version the first of *signals* naming that asset reports (pure).

    Read with ``ctem_cases_source.signal_running_version`` off each signal's evidence; a signal
    that reports none names no asset here. #6688: *named* gives the names of the case, a device its source
    names by id under its own name and under ``id:<asset>``.
    """
    from app.services.ctem_case_assets import asset_key
    from app.services.ctem_case_owner import case_signal_asset_names
    from app.services.ctem_cases_source import signal_running_version

    out: dict[str, str] = {}
    for signal in signals:
        version = signal_running_version(getattr(signal, "evidence", None))
        if not version:
            continue
        for name in named.of(signal) if named is not None else case_signal_asset_names(signal):
            if named is not None and (asset_id := named.asset_ids.get(name)):
                out.setdefault(f"id:{asset_id}", version)
            out.setdefault(asset_key(name), version)
    return out


async def set_apart_with_signals(db: AsyncSession, case: Any, answer: dict[str, Any]) -> dict[str, Any]:
    """#6264: :func:`set_apart_unaffected` with the running versions the case's own signals report.

    The signals are read only when a row could be set apart (held by the inventory, no product
    read); a read that fails sets the rows apart on the inventory alone, as before.
    """
    rows = answer.get("assets") or []
    case_id = getattr(case, "id", None)
    could = answer.get("version_source") == "inventory" and any(_product_unseen(r) for r in rows)
    await mark_software_known(db, case, answer)
    if not could or case_id is None:
        return set_apart_unaffected(answer)
    from app.models.ctem_signal import CtemSignal
    from app.services.ctem_case_signal_devices import signal_names

    try:
        async with db.begin_nested():
            signals = (await db.execute(select(CtemSignal).where(CtemSignal.case_id == case_id))).scalars().all()
            named = await signal_names(db, getattr(case, "organization_id", None), signals, former=True)
    except Exception:  # the signals never break a case read
        logger.info("CTEM case signal versions unavailable for case %s", case_id, exc_info=True)
        return set_apart_unaffected(answer)
    return set_apart_unaffected(answer, signal_versions_of(signals, named))


#: #4331: most affected asset names a ticket lists; the rest are counted.
MAX_TICKET_ASSETS = 50


def exposed_device_ids(answer: Mapping[str, Any] | None) -> list[str]:
    """#4331: the asset ids a patch case's running versions read below a fix or not comparable (pure).

    *answer* is :func:`patch_versions` read ``with_devices``: an asset that runs an affected product on
    or above its fix is not exposed, and a member no affected product runs on is not in the answer.
    """
    devices = (answer or {}).get("devices") or {}
    return sorted(str(a) for a, d in devices.items() if isinstance(d, dict) and d.get("status") != "fixed")


async def signal_member_issues(db: AsyncSession, case: Any, *, matched: bool = False) -> list[dict[str, Any]]:
    """#4835: the case's own members as issue rows, from the signals attached to it (no viewer needed).

    One open row per signal naming the assets the signal names (its subject, its scope's asset
    sources), what the case opening routed on. A store that cannot be read answers ``[]``.
    *matched* (#6705) adds the assets its gate decision matched, the list the case page reads
    (``ctem_case_owner.case_signal_asset_names``); each row then carries ``assets_cut`` when a signal of
    the case reaches more assets than it lists (``ctem_case_owner.case_signal_assets_cut``), and
    ``unknown_devices``, its names of devices whose source id the inventory does not hold (#6688). Without it, a
    computer renamed since is named as the case page names it (#6773); the totals look the names up themselves.
    """
    from app.models.ctem_signal import CtemSignal
    from app.services.ctem_case_owner import asset_names, case_signal_asset_names, case_signal_assets_cut
    from app.services.ctem_case_signal_devices import signal_names

    case_id = getattr(case, "id", None)
    if case_id is None:
        return []
    names_of = case_signal_asset_names if matched else asset_names
    try:
        async with db.begin_nested():
            signals = (await db.execute(select(CtemSignal).where(CtemSignal.case_id == case_id))).scalars().all()
            named = await signal_names(
                db, getattr(case, "organization_id", None), signals, names_of=names_of, former=not matched
            )
    except Exception:  # the store never breaks a ticket
        logger.info("CTEM case signal members unavailable for case %s", case_id, exc_info=True)
        return []
    issues = named.issues()
    if matched and any(case_signal_assets_cut(s) for s in signals):
        issues = [{**issue, "assets_cut": True} for issue in issues]
    if matched and named.unknown:
        issues = [{**i, "unknown_devices": [n for n in i["assets"] if n in named.unknown]} for i in issues]
    return issues


def ticket_scope_of(answer: Mapping[str, Any]) -> dict[str, Any]:
    """#4835: what a patch case's ticket lists from its :func:`assets_for_case` *answer* (pure).

    The case's own members only: a member read on or above every fix is left out, a member
    below a fix, not comparable or with no reading at all is listed (doubt counts as exposure).
    An inventory asset the version read found below a fix that is not a member
    (``joined_from`` ``inventory``) is never listed: it is named in ``joined`` so the caller
    records the disagreement on the case. ``unread`` names the listed members with no reading.
    """
    rows = [r for r in answer.get("assets") or () if isinstance(r, Mapping)]
    members = [r for r in rows if r.get("joined_from") != JOINED_FROM_INVENTORY]
    # #4904: a member the ticketing policy set apart (``policy_apart``) stays a member, never listed.
    open_members = [r for r in members if r.get("status") != "fixed"]
    listed = [r for r in open_members if not r.get("policy_apart")]
    apart = [
        {"name": str(r.get("name") or ""), "reason": str(r["policy_apart"])}
        for r in open_members
        if r.get("policy_apart") and r.get("name")
    ]
    names = sorted(dict.fromkeys(str(r.get("name") or "") for r in listed if r.get("name")), key=_key)
    joined = sorted(
        dict.fromkeys(
            str(r.get("name") or "") for r in rows if r.get("joined_from") == JOINED_FROM_INVENTORY and r.get("name")
        ),
        key=_key,
    )
    unread = [
        n for n in names if not any(_key(n) == _key(str(r.get("name") or "")) and r.get("product_read") for r in listed)
    ]
    # The members past the read's cap are not known by name: counted, never dropped.
    more = max(0, int(answer.get("asset_count") or 0) - int(answer.get("joined_count") or 0) - len(members))
    shown = names[:MAX_TICKET_ASSETS]
    return {
        "names": shown,
        "more": len(names) - len(shown) + more,
        "joined": joined,
        "unread": unread,
        "apart": sorted(apart, key=lambda a: _key(a["name"])),
    }


#: #4904: why the ticketing policy sets a member apart from the ticket, in the order the rules are read.
POLICY_STALE = "stale"
POLICY_OWNER_DISABLED = "owner_disabled"
POLICY_UNMANAGED = "unmanaged"


def policy_active(policy: Any) -> bool:
    """#4904: whether the ticketing settings hold an asset eligibility rule (``require_steps`` is not one)."""
    return bool(
        getattr(policy, "max_asset_age_days", None)
        or getattr(policy, "require_enabled_owner", False)
        or getattr(policy, "require_managed", False)
    )


def policy_reason(facts: Mapping[str, Any] | None, policy: Any, now: datetime) -> str | None:
    """#4904: why the policy sets an asset apart from the ticket, ``None`` to keep it (pure).

    *facts* (:func:`eligibility_facts`) are ``last_seen`` (a datetime), ``owner_enabled`` and
    ``managed`` (``True``, ``False`` or ``None``). A fact the inventory does not hold keeps the
    asset: doubt counts as exposure, never a silent drop.
    """
    facts = facts or {}
    days = getattr(policy, "max_asset_age_days", None)
    seen = facts.get("last_seen")
    if days and isinstance(seen, datetime) and now - seen > timedelta(days=int(days)):
        return POLICY_STALE
    if getattr(policy, "require_enabled_owner", False) and facts.get("owner_enabled") is False:
        return POLICY_OWNER_DISABLED
    if getattr(policy, "require_managed", False) and facts.get("managed") is False:
        return POLICY_UNMANAGED
    return None


def apply_policy(
    answer: dict[str, Any], facts: Mapping[str, Mapping[str, Any]], policy: Any, now: datetime
) -> dict[str, Any]:
    """#4904: *answer* (:func:`assets_for_case`) with the members the policy sets apart marked (pure).

    Each set-apart member keeps its row and gets ``policy_apart`` (its reason); ``policy_apart_count``
    counts them. *facts* maps an asset id to its :func:`eligibility_facts`. Nothing is removed.
    """
    count = 0
    for row in answer.get("assets") or ():
        if not isinstance(row, dict) or row.get("joined_from") == JOINED_FROM_INVENTORY:
            continue
        reason = policy_reason(facts.get(str(row.get("asset_id") or "")), policy, now)
        if reason:
            row["policy_apart"] = reason
            count += 1
    answer["policy_apart_count"] = count
    return answer


def _bool_of(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    text = str(value or "").strip().casefold()
    if text in {"true", "yes", "1", "managed", "enrolled", "company", "corporate"}:
        return True
    if text in {"false", "no", "0", "unmanaged", "not_enrolled", "personal"}:
        return False
    return None


def _field(fields: Any, name: str) -> Any:
    entry = (fields or {}).get(name) if isinstance(fields, Mapping) else None
    return entry.get("value") if isinstance(entry, Mapping) else None


def managed_of(fields: Mapping[str, Any] | None) -> bool | None:
    """#4904: whether the inventory reads a device managed: ``managed``, else ``ownership``; ``None`` unknown."""
    managed = _bool_of(_field(fields, "managed"))
    return managed if managed is not None else _bool_of(_field(fields, "ownership"))


async def eligibility_facts(
    db: AsyncSession, organization_id: Any, asset_ids: Iterable[str]
) -> dict[str, dict[str, Any]]:
    """#4904: per asset id, what the ticketing policy reads: ``last_seen``, ``owner_enabled``, ``managed``.

    ``last_seen``: the newest ``last_seen_at`` across the asset's sources. ``owner_enabled``: the
    device's ``primary_user`` (else ``owner``) found as an identity of the inventory (its name),
    ``False`` when every identity of that name is ``inactive``, ``None`` when none is held.
    ``managed``: :func:`managed_of`. A store that cannot be read answers ``{}``: every member kept.
    """
    from app.models.organization_asset import OrganizationAssetSource

    ids: list[uuid.UUID] = []
    for value in asset_ids:
        try:
            ids.append(uuid.UUID(str(value)))
        except ValueError:
            continue
    ids = list(dict.fromkeys(ids))
    if not ids:
        return {}
    try:
        async with db.begin_nested():
            seen = (
                await db.execute(
                    select(OrganizationAssetSource.asset_id, func.max(OrganizationAssetSource.last_seen_at))
                    .where(OrganizationAssetSource.asset_id.in_(ids))
                    .group_by(OrganizationAssetSource.asset_id)
                )
            ).all()
            assets = (
                await db.execute(
                    select(OrganizationAsset.id, OrganizationAsset.fields).where(OrganizationAsset.id.in_(ids))
                )
            ).all()
            people: dict[str, str] = {}
            for asset_id, fields in assets:
                person = (
                    str(
                        _field(fields, "primary_user")
                        or _field(fields, "device_user")
                        or _field(fields, "asset_owner")
                        or ""
                    )
                    .strip()
                    .casefold()
                )
                if person:
                    people[str(asset_id)] = person
            statuses: dict[str, set[str]] = {}
            if people:
                found = (
                    await db.execute(
                        select(OrganizationAsset.name_key, OrganizationAsset.fields).where(
                            OrganizationAsset.organization_id == organization_id,
                            OrganizationAsset.name_key.in_(sorted(set(people.values()))),
                        )
                    )
                ).all()
                for name_key, fields in found:
                    if str(_field(fields, "category") or "") == "identity":
                        status = str(_field(fields, "status") or "").casefold()
                        statuses.setdefault(str(name_key).casefold(), set()).add(status)
    except Exception:  # the inventory never breaks a ticket: every member kept
        logger.info("CTEM ticket eligibility facts unavailable", exc_info=True)
        return {}
    out: dict[str, dict[str, Any]] = {str(i): {"last_seen": None, "owner_enabled": None, "managed": None} for i in ids}
    for asset_id, at in seen:
        if isinstance(at, datetime):
            out[str(asset_id)]["last_seen"] = at if at.tzinfo else at.replace(tzinfo=UTC)
    for asset_id, fields in assets:
        entry = out[str(asset_id)]
        entry["managed"] = managed_of(fields)
        held = statuses.get(people.get(str(asset_id), ""))
        if held:
            entry["owner_enabled"] = not held <= {"inactive", "disabled"}
    return out


async def ticket_scope(
    db: AsyncSession,
    case: Any,
    issues: Iterable[Mapping[str, Any]] | None = None,
    *,
    policy: Any = None,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """#4835: the affected assets a patch case's ticket lists (:func:`ticket_scope_of`), ``None`` when none.

    Built from the case's own assets exactly as the case page builds them (:func:`assets_for_case`
    over the case's issues, then :func:`set_apart_unaffected`), never from an organization-wide
    inventory read. *issues* are the rendered issues when the caller has them (the agent's tool);
    without them the members are the assets the case's signals name (:func:`signal_member_issues`).
    Any other case kind answers ``None`` and the ticket lists no asset (unchanged).
    """
    if getattr(case, "remediation_kind", None) != "patch":
        return None
    rows = [dict(i) for i in issues] if issues is not None else []
    if not any(i.get("assets") for i in rows if not i.get("restricted")):
        rows = await signal_member_issues(db, case)
    answer = await assets_for_case(db, case, rows)
    await set_apart_with_signals(db, case, answer)
    if policy_active(policy):
        # #4904: the members the ticketing policy sets apart stay members, never listed on the ticket.
        wanted = [str(r["asset_id"]) for r in answer.get("assets") or () if isinstance(r, dict) and r.get("asset_id")]
        facts = await eligibility_facts(db, getattr(case, "organization_id", None), wanted)
        apply_policy(answer, facts, policy, now or datetime.now(UTC))
    scope = ticket_scope_of(answer)
    return scope if scope["names"] or scope["joined"] or scope["apart"] else None


async def ticket_assets(
    db: AsyncSession, case: Any, issues: Iterable[Mapping[str, Any]] | None = None
) -> tuple[list[str], int] | None:
    """#4331, #4835: the affected asset names a patch case's ticket lists, and how many more; ``None`` when none.

    The case's own members (:func:`ticket_scope`): never an asset outside the case, never a
    member dropped because the inventory holds no reading of the product on it.
    """
    scope = await ticket_scope(db, case, issues)
    if scope is None or not scope["names"]:
        return None
    return list(scope["names"]), int(scope["more"])


async def with_asset_last_seen(db: AsyncSession, rows: Iterable[dict[str, Any]]) -> None:
    """#4331: on each *row* no product reading dates (``version_reading`` absent), when each source last saw the asset.

    ``asset_seen`` is ``[{source, seen_at}]``, newest first, from the inventory's source records, so a
    stale asset is visible even when no source reads the case's product on it. A store that cannot
    be read leaves the rows as they are.
    """
    from app.models.organization_asset import OrganizationAssetSource

    targets = [r for r in rows if r.get("asset_id") and not r.get("version_reading")]
    ids: list[uuid.UUID] = []
    for row in targets:
        try:
            ids.append(uuid.UUID(str(row["asset_id"])))
        except ValueError:
            continue
    if not ids:
        return
    try:
        async with db.begin_nested():
            found = (
                await db.execute(
                    select(
                        OrganizationAssetSource.asset_id,
                        OrganizationAssetSource.source,
                        func.max(OrganizationAssetSource.last_seen_at),
                    )
                    .where(OrganizationAssetSource.asset_id.in_(list(dict.fromkeys(ids))))
                    .group_by(OrganizationAssetSource.asset_id, OrganizationAssetSource.source)
                )
            ).all()
    except Exception:  # the inventory never breaks a case read
        logger.info("CTEM case asset last seen unavailable", exc_info=True)
        return
    seen: dict[str, list[dict[str, str]]] = {}
    for asset_id, source, at in found:
        if source and (stamp := _seen_at(at)):
            seen.setdefault(str(asset_id), []).append({"source": str(source), "seen_at": stamp})
    for row in targets:
        if entries := seen.get(str(row["asset_id"])):
            row["asset_seen"] = sorted(entries, key=lambda e: e["seen_at"], reverse=True)


def join_patch_assets(
    answer: dict[str, Any], merged: Mapping[str, Mapping[str, Any]], shown: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """*answer* with the inventory state of each asset, and the inventory assets below the fix it lacks (pure).

    *merged* maps an asset name key to its inventory entry (versions, sources, status,
    ``version_reading``). A named asset takes its entry; an asset the issues do not name joins
    only when the inventory reads it ``below_fixed`` (``joined_from`` ``inventory``): one already
    on the fix never was affected and is not counted. When the issues name more assets than
    :data:`MAX_ASSETS` (``more_assets`` above 0), the rows past the cap are not known here, so no
    inventory asset joins: it could be one of them and would be counted twice.
    """
    answer["platform_unverified"] = False
    answer["version_source"] = "inventory"
    named = set()
    for row in answer["assets"]:
        key = _key(row["name"])
        named.add(key)
        held = merged.get(key)
        # #4039: the product reading; the asset's own presence is settled by the read's name lookup.
        row["product_read"] = row["in_inventory"] = held is not None
        if held:
            row.update(held)
        if row.get("ambiguous"):
            row["in_inventory"] = False  # #4417: no one asset is picked
    joined = [
        {
            "name": (shown or {}).get(key, key),
            "issue_count": 0,
            "open_issue_count": 0,
            "kev": False,
            "max_cvss": None,
            "in_inventory": True,
            "product_read": True,
            "joined_from": JOINED_FROM_INVENTORY,
            **entry,
        }
        for key, entry in sorted(merged.items())
        if key not in named and entry.get("status") == "below_fixed" and not int(answer.get("more_assets") or 0)
    ]
    room = max(0, MAX_ASSETS - len(answer["assets"]))
    answer["assets"] = [*answer["assets"], *joined[:room]]
    answer["asset_count"] = int(answer.get("asset_count") or 0) + len(joined)
    answer["more_assets"] = max(0, answer["asset_count"] - len(answer["assets"]))
    answer["joined_count"] = len(joined)
    return answer


def os_case_rows(soft: Any, asset: Any, family: str | None) -> list[ColumnElement[bool]]:
    """The conditions an operating system case puts on software rows (#2036), ``[]`` for any other case.

    A package (a row with a purl: the Rust ``windows`` crate of a repository) is
    never the OS, and an asset whose known ``os_family`` is another OS (a macOS
    laptop) never runs it; an asset with no OS family known keeps its row.
    """
    if not family:
        return []
    os_family = asset.fields["os_family"]["value"].astext
    return [soft.purl == "", or_(os_family.is_(None), os_family == "", os_family == family)]


def language_package_row(soft: Any) -> ColumnElement[bool]:
    """A software row whose purl names a language ecosystem (``pkg:pypi``, ``pkg:maven``, ...), #2223.

    Distribution packages (``pkg:deb``, ``pkg:rpm``) and rows with no purl are not.
    """
    from app.services.ctem_product_identity import ECOSYSTEM_TARGETS

    return or_(*(func.lower(soft.purl).like(f"pkg:{kind}/%") for kind in sorted(ECOSYSTEM_TARGETS)))


def carried_by_package(soft: Any) -> ColumnElement[bool]:
    """A software row a package manager or a manifest names (a purl, a manifest path): its name is its own (#6720)."""
    return or_(soft.purl != "", soft.manifest_path != "")


def package_flag(soft: Any, case_id: uuid.UUID | None) -> ColumnElement[bool]:
    """Whether a row, or the case that reads it, is about a package: names are then compared as written (#6720)."""
    carried = carried_by_package(soft)
    return carried if case_id is None else or_(carried, _is_package_case(case_id))


def _is_package_case(case_id: uuid.UUID) -> ColumnElement[bool]:
    """Whether a signal of the case names a language package (#2223, :func:`package_case_rows`)."""
    from app.models.ctem_signal import CtemSignal
    from app.services.ctem_product_identity import ECOSYSTEM_TARGETS

    flag = CtemSignal.evidence["case_fix"]["language_package"].astext
    purl = func.lower(CtemSignal.evidence["purl"].astext)
    package_purl = or_(*(purl.like(f"pkg:{kind}/%") for kind in sorted(ECOSYSTEM_TARGETS)))
    names_package = or_(flag == "true", CtemSignal.trigger_path == DEPENDENCY_TRIGGER_PATH, package_purl)
    return select(CtemSignal.id).where(CtemSignal.case_id == case_id, names_package).limit(1).exists()


def package_case_rows(soft: Any, case_id: uuid.UUID | None) -> list[ColumnElement[bool]]:
    """The condition a product case puts on language package rows (#2223), ``[]`` without a case.

    A repository's ``pkg:maven/io.minio/minio`` is the MinIO SDK, not the MinIO server a
    CVE affects: such a row counts as a running version only when a signal of the case says
    the case is about a language package: the vulnerable OpenCTI Software is itself a package
    (``evidence.case_fix.language_package``, written by ``ctem_source_signals``), or the signal
    is a repository dependency finding (trigger path ``code_flaw``: the OpenCTI purl match of
    ``ctem_dependency_matches``, GitLab, Dependabot) or names a language ecosystem purl in its
    evidence (#3244). A server or OS case, with none of those signals, still leaves the rows out.
    """
    if case_id is None:
        return []
    return [or_(~language_package_row(soft), _is_package_case(case_id))]


#: Dependabot ``ecosystem`` names that differ from the purl type of :data:`ECOSYSTEM_TARGETS` (#3891).
_ECOSYSTEM_ALIASES = {"pip": "pypi", "rubygems": "gem", "go": "golang", "rust": "cargo", "erlang": "hex"}


def package_case_scope(evidences: Iterable[Mapping[str, Any]]) -> tuple[frozenset[str], list[str] | None]:
    """The ecosystems and the repositories the signals of a package case name (pure, #3891).

    The ecosystem is the purl type of a signal's ``purl`` (``pkg:npm/tar@7.5.22`` is ``npm``),
    else its Dependabot ``ecosystem`` (``rust`` is ``cargo``): an npm case never counts the Rust
    crate of the same name. The repositories are the ``repository`` of the signals that name a
    package (``affected_package``): a repository dependency case counts only its repositories.
    ``(frozenset(), None)`` for a case whose signals name neither (a server or OS case): unchanged.
    """
    from app.services.ctem_product_identity import ECOSYSTEM_TARGETS, ecosystem

    kinds: set[str] = set()
    repositories: dict[str, None] = {}
    for evidence in evidences:
        if not isinstance(evidence, Mapping):
            continue
        raw = str(evidence.get("ecosystem") or "").strip().lower()
        kind = ecosystem(str(evidence.get("purl") or "")) or _ECOSYSTEM_ALIASES.get(raw, raw)
        if kind in ECOSYSTEM_TARGETS:
            kinds.add(kind)
        repository = str(evidence.get("repository") or "").strip()
        if repository and str(evidence.get("affected_package") or "").strip():
            repositories[repository] = None
    return frozenset(kinds), (list(repositories) or None)


def ecosystem_rows(soft: Any, ecosystems: frozenset[str]) -> list[ColumnElement[bool]]:
    """The condition a package case of *ecosystems* puts on language package rows (#3891), ``[]`` when none known.

    A language package row of another ecosystem (``pkg:cargo/tar`` on an npm ``tar`` case) is a
    different package that shares the name: it is left out. Rows with no language purl are kept.
    """
    if not ecosystems:
        return []
    same = or_(*(func.lower(soft.purl).like(f"pkg:{kind}/%") for kind in sorted(ecosystems)))
    return [or_(~language_package_row(soft), same)]


def scoped_rows(
    rows: Iterable[Mapping[str, Any]], in_scope: set[str] | None, *, product_label: str | None
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """*rows* kept to the case's assets, and the other assets running the product (pure, #3891).

    *in_scope* is the asset ids of the case's repositories (``None`` or empty: the case is not
    scoped, or the inventory names none of them, every row kept). An asset outside it is not
    counted in the totals: it is reported apart as ``same_product_elsewhere``
    ``{asset_count, asset_ids}``, ``None`` when there is none.
    """
    kept, ordered = split_scope(rows, in_scope, product_label=product_label)
    if not ordered:
        return kept, None
    return kept, {"asset_count": len(ordered), "asset_ids": ordered[:MAX_ROW_ASSET_IDS]}


def split_scope(
    rows: Iterable[Mapping[str, Any]],
    in_scope: set[str] | None,
    *,
    product_label: str | None,
    strict: bool = False,
) -> tuple[list[dict[str, Any]], list[str]]:
    """*rows* kept to the case's assets, and every other asset running the product, sorted and uncapped (pure).

    :func:`scoped_rows` serves the second part capped; the per-device history needs it whole
    (#3940), so an asset that only left the case's scope is never written as gone from the inventory.
    *strict* (#6325, a patch case's members): an empty *in_scope* keeps no row, never every row.
    """
    copied = [dict(r) for r in rows]
    if in_scope is None or (not in_scope and not strict):
        # not scoped, or no asset of the inventory bears the case's names: every row counts
        return copied, []
    kept: list[dict[str, Any]] = []
    elsewhere: set[str] = set()
    for row in copied:
        ids = [str(a) for a in row.get("asset_ids") or () if a]
        inside = [a for a in ids if a in in_scope]
        if row_matches(product_label, row):
            elsewhere.update(a for a in ids if a not in in_scope)
        if inside:
            kept.append({**row, "asset_ids": inside})
    elsewhere -= {a for row in kept for a in row["asset_ids"]}
    return kept, sorted(elsewhere)


def _assets_running(rows: Iterable[Mapping[str, Any]], product_label: str | None) -> set[str]:
    """The assets *rows* read the product on (pure)."""
    return {str(a) for row in rows if row_matches(product_label, row) for a in row.get("asset_ids") or ()}


async def _case_scope(
    db: AsyncSession, organization_id: uuid.UUID, names: list[str] | None, members: CaseMembers | None
) -> tuple[set[str] | None, list[frozenset[str]]]:
    """``(the asset ids a case counts, the assets of each of its names that is several)`` (#6705).

    ``None`` ids: the case names no asset. Every asset of a shared name is counted. A name the case settles on one
    of them (``ctem_case_assets.settle_ambiguous``, the rule of the page) is left out of the second part.
    """
    if members is None:
        return (await _read_scope_ids(db, organization_id, names) if names else None), []
    if not names and not members.ids:
        return None, []
    ids, found, settled = await _case_names(db, organization_id, names or [], members)
    return {*members.ids, *ids}, [frozenset(i) for n, i in found.items() if len(i) > 1 and n not in settled]


async def _case_names(
    db: AsyncSession, organization_id: uuid.UUID, names: list[str], members: CaseMembers
) -> tuple[set[str], dict[str, list[str]], dict[str, tuple[str, str]]]:
    """``(ids, the assets of each of the case's names, the asset of each shared name the case settles)`` (#6705)."""
    from app.services.ctem_case_assets import asset_key, settle_ambiguous

    found: dict[str, list[str]] = {}
    ids = await _read_scope_ids(db, organization_id, names, found=found) if names else set()
    several = {n: [(i, n) for i in hits] for n, hits in found.items() if len(hits) > 1}
    certain = {n: (hits[0], n) for n, hits in found.items() if len(hits) == 1}
    certain |= {f"id:{i}": (i, i) for i in members.ids}
    unknown = {asset_key(n) for n in members.unknown}
    settled = settle_ambiguous([*found, *certain], certain, {n: v for n, v in several.items() if n not in unknown})
    return ids, found, settled


async def _read_scope_ids(
    db: AsyncSession, organization_id: uuid.UUID, names: list[str], *, found: dict[str, list[str]] | None = None
) -> set[str]:
    """The ids of the organization's assets *names* name (#3891), as the case page finds them (#6705).

    ``ctem_case_assets.matches_of_names``: one read when every name is one an asset shows, two more for the names
    left (a former name, another spelling). *found*, when given, takes the ids of each folded name. Raises when
    the inventory cannot be read.
    """
    from app.services.ctem_case_assets import matches_of_names

    by_name = await matches_of_names(db, organization_id, names, shown_first=True, strict=True)
    ids = {name: [str(row[0]) for row in rows] for name, rows in by_name.items()}
    if found is not None:
        found.update(ids)
    return {i for hits in ids.values() for i in hits}


#: The trigger path of a repository dependency finding (#3244): its case is a language package case.
DEPENDENCY_TRIGGER_PATH = "code_flaw"
#: The ``sources`` entry of a running version read from the case's own signals (#3244).
SIGNAL_SOURCE = "signal"


def signal_running_versions(
    evidences: Iterable[Mapping[str, Any]],
    *,
    product_label: str | None,
    fixed_version: str | None,
    fixed_versions_by_platform: Mapping[str, str] | None = None,
) -> dict[str, Any] | None:
    """The running versions the case's own signals report (``installed_version``), pure (#3244).

    The fallback of the version match when the inventory answers nothing: each signal
    evidence with an ``installed_version`` is one running version on its repository (its
    ``repository``, else its first asset), source ``signal``. The signals are the case's own,
    so they name its product. ``None`` when no signal reports a version.
    """
    rows: list[dict[str, Any]] = []
    for index, evidence in enumerate(evidences):
        if not isinstance(evidence, Mapping):
            continue
        version = str(evidence.get("installed_version") or "").strip()
        if not version or version == UNKNOWN:
            continue
        assets = [str(a) for a in evidence.get("assets") or () if a]
        holder = str(evidence.get("repository") or "").strip() or (assets[0] if assets else f"signal {index + 1}")
        rows.append(
            {
                "vendor": "",
                "product": product_label,
                "version": version,
                "asset_ids": [holder],
                "sources": [SIGNAL_SOURCE],
                "package": True,
            }
        )
    if not rows:
        return None
    answer = running_versions(
        rows,
        product_label=product_label,
        fixed_version=fixed_version,
        fixed_versions_by_platform=fixed_versions_by_platform,
    )
    if answer is not None:
        answer["version_source"] = SIGNAL_SOURCE
    return answer


def stated_ranges(signals: Iterable[Any]) -> tuple[tuple[str, str], ...]:
    """#6750: the affected ranges the *signals* of a case state, ``()`` when one of its CVEs states none (pure).

    Those the scope gate decided on, else the evidence's. A version past the ranges of one flaw may still be affected
    by another, so a flaw without a range leaves the case on its fixes alone.
    """
    from app.services.ctem_case_loop import signal_cve
    from app.services.ctem_scope_gate import evidence_ranges

    per_cve: dict[str, dict[tuple[str, str], None]] = {}
    for signal in signals:
        cve = signal_cve(signal)
        if not cve:
            continue
        decision = signal.decision if isinstance(signal.decision, Mapping) else {}
        kept = (decision.get("reconcile") or {}).get("affected_ranges") or ()
        found = [(str(p[0]), str(p[1])) for p in kept if isinstance(p, (list, tuple)) and len(p) == 2]
        evidence = dict(signal.evidence) if isinstance(signal.evidence, Mapping) else {}
        per_cve.setdefault(cve, {}).update(dict.fromkeys(found or evidence_ranges(evidence)))
    if not per_cve or not all(per_cve.values()):
        return ()
    return tuple(dict.fromkeys(pair for pairs in per_cve.values() for pair in pairs))


async def flaw_of_case(db: AsyncSession, case: Any) -> CaseFlaw:
    """What the versions of *case* are compared on beside its fixes (#6750): one read, never an OpenCTI call."""
    return (await flaws_of_cases(db, [case])).get(getattr(case, "id", None), NO_FLAW)


async def flaws_of_cases(db: AsyncSession, cases: Iterable[Any]) -> dict[Any, CaseFlaw]:
    """Per case id, :func:`flaw_of_case`: one read for all of the *cases*."""
    from app.models.ctem_signal import CtemSignal as S

    kinds = {getattr(c, "id", None): getattr(c, "remediation_kind", None) for c in cases}
    out = {case_id: CaseFlaw(upgrade=kind == "upgrade") for case_id, kind in kinds.items()}
    patches = [case_id for case_id, kind in kinds.items() if kind == "patch" and case_id is not None]
    if not patches:
        return out
    signals: dict[Any, list[Any]] = {}
    try:
        async with db.begin_nested():
            read = await db.execute(
                select(S.case_id, S.subject_kind, S.subject_ref, S.subject_label, S.evidence, S.decision).where(
                    S.case_id.in_(patches)
                )
            )
            for row in read.all():
                signals.setdefault(row.case_id, []).append(row)
    except Exception:  # the cases then read their fixes alone
        logger.info("CTEM case affected ranges unavailable", exc_info=True)
        return out
    return {**out, **{case_id: CaseFlaw(stated_ranges(rows)) for case_id, rows in signals.items()}}


def same_flaw(flaws: Iterable[CaseFlaw]) -> CaseFlaw:
    """What the sources state for a finding on several cases: their ranges, none when one of them has none (pure)."""
    known = list(flaws)
    if not known or not all(f.ranges for f in known):
        return NO_FLAW
    return CaseFlaw(tuple(dict.fromkeys(pair for f in known for pair in f.ranges)))


async def _signal_evidences(db: AsyncSession, case: Any) -> list[Mapping[str, Any]] | None:
    """The evidences of the signals of an upgrade *case* (one read), ``None`` when not read."""
    case_id = getattr(case, "id", None)
    if getattr(case, "remediation_kind", None) != "upgrade" or case_id is None:
        return None
    from app.models.ctem_signal import CtemSignal

    try:
        async with db.begin_nested():
            result = await db.execute(select(CtemSignal.evidence).where(CtemSignal.case_id == case_id))
            return [e for (e,) in result.all() if isinstance(e, Mapping)]
    except Exception:  # the signals never break a case read
        logger.info("CTEM case signal evidences unavailable", exc_info=True)
        return None


def product_label_of(evidences: Iterable[Mapping[str, Any]]) -> str | None:
    """The package the first dependency signal names (``affected_package``, scope kept), else ``None`` (#3485, pure)."""
    from app.services.ctem_case_loop import affected_package

    for evidence in evidences:
        if label := affected_package(evidence)[:200]:
            return label
    return None


async def signal_product_label(db: AsyncSession, case: Any) -> str | None:
    """The product of an upgrade *case* opened without one, read off its signals (#3485), else ``None``.

    A dependency case opened from a Dependabot alert before #3485 has no ``product_label``: its
    version match would read no inventory row and report the running side blind.
    """
    label = getattr(case, "product_label", None)
    if isinstance(label, str) and label:
        return label
    evidences = await _signal_evidences(db, case)
    return product_label_of(evidences) if evidences else None


async def signal_versions_for_case(db: AsyncSession, case: Any) -> dict[str, Any] | None:
    """:func:`signal_running_versions` over the signals of an upgrade *case* (one read), else ``None``.

    A read that fails answers ``None``: the version match never fails on it. A case opened with
    no product label is named by its signals' package (#3485).
    """
    evidences = await _signal_evidences(db, case)
    if evidences is None:
        return None
    return signal_running_versions(
        evidences,
        product_label=case.product_label or product_label_of(evidences),
        fixed_version=case.fixed_version,
        fixed_versions_by_platform=_case_platform_fixes(case),
    )


def _named_assets(names: Sequence[str], asset_ids: Sequence[str]) -> ColumnElement[bool]:
    asset = OrganizationAsset
    by_name = asset.name_key.in_([n[:300] for n in names])
    return or_(by_name, asset.id.in_([uuid.UUID(a) for a in asset_ids])) if asset_ids else by_name


async def _read_asset_rows(
    db: AsyncSession,
    organization_id: uuid.UUID,
    keys: tuple[str, ...],
    names: list[str] | None,
    family: str | None = None,
    case_id: uuid.UUID | None = None,
    readings: int = 1,
    *,
    stored: tuple[str, ...] | None = None,
    asset_ids: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """The software entries of the case's product on the named assets, every asset when *names* is ``None`` (one read).

    *asset_ids* are assets read beside the named ones, whatever their name (#6688).

    The every-asset read (a patch case, #3895) keeps in SQL only the newest reading per asset and
    product (a window over ``last_seen_at``; an undated row only when none is dated), so it reads
    about one row per asset running the product, and at most :data:`MAX_INVENTORY_JOIN_ROWS`.
    *readings* 2 (the case page, #4331) also keeps the reading before it, so a source that
    disagrees with the newest one is named; the caller still counts the newest only.
    *stored* (#6303): the stored product keys to read when the caller resolved them already, for
    several products at once (:mod:`app.services.ctem_case_plan_reads`); *keys* is then not read.
    """
    soft, asset = OrganizationAssetSoftware, OrganizationAsset
    named = [_named_assets(names, asset_ids)] if names is not None else []
    if stored is None:
        stored = await stored_keys_of(db, organization_id, keys)
    if not stored:
        return []
    columns = (
        asset.name_key.label("name_key"),
        asset.name.label("display"),
        asset.id.label("asset_id"),
        soft.vendor.label("vendor"),
        soft.product.label("product"),
        soft.version.label("version"),
        soft.sources.label("sources"),
        asset.fields["os_family"]["value"].astext.label("platform"),
        soft.last_seen_at.label("last_seen"),
        soft.raw_product.label("raw_product"),
        # #4872: where the version is installed, so a case keyed on one file reads that copy only.
        soft.install_path.label("install_path"),
        soft.product_key.label("product_key"),
        soft.bundled_in.label("bundled_in"),
        package_flag(soft, case_id).label("package"),
    )
    where = (
        soft.organization_id == organization_id,
        asset.organization_id == organization_id,
        *named,
        product_filter(soft.product_key, stored),
        *renamed_package_rows(soft),
        *os_case_rows(soft, asset, family),
        *package_case_rows(soft, case_id),
    )
    if names is not None:
        query: Select[Any] = select(*columns).join(asset, asset.id == soft.asset_id).where(*where)
    else:
        partition = (soft.asset_id, func.lower(soft.vendor), func.lower(soft.product))
        newest = func.max(soft.last_seen_at).over(partition_by=partition).label("newest")
        extra = (
            [
                func.dense_rank()
                .over(partition_by=partition, order_by=soft.last_seen_at.desc().nulls_last())
                .label("reading_rank")
            ]
            if readings > 1
            else []
        )
        ranked = select(*columns, newest, *extra).join(asset, asset.id == soft.asset_id).where(*where).subquery()
        kept = (
            ranked.c.last_seen == ranked.c.newest
            if readings <= 1
            else and_(ranked.c.last_seen.is_not(None), ranked.c.reading_rank <= readings)
        )
        query = (
            select(*(ranked.c[c.name] for c in columns))
            .where(or_(ranked.c.newest.is_(None), kept))
            .order_by(ranked.c.asset_id)
            .limit(MAX_INVENTORY_JOIN_ROWS)
        )
    result = await db.execute(query)
    return [
        {
            "name": name,
            "display": display,
            "asset_id": asset_id,
            "vendor": vendor,
            "product": product,
            "version": version,
            "sources": sources,
            "platform": _platform(platform),
            "last_seen": last_seen,
            "raw_product": raw_product,
            "install_path": install_path or "",
            "product_key": product_key,
            "bundled_in": more[0] if more else "",
            "package": bool(more[1]) if more else False,
        }
        for (
            name,
            display,
            asset_id,
            vendor,
            product,
            version,
            sources,
            platform,
            last_seen,
            raw_product,
            install_path,
            product_key,
            *more,
        ) in result.all()
    ]


async def _read_running_names(
    db: AsyncSession, organization_id: uuid.UUID, keys: tuple[str, ...], case_id: uuid.UUID | None = None
) -> list[tuple[str, dict[str, Any]]]:
    """The asset name and the row (vendor, product, package) of every asset with a software row of *keys* (one read, #2047)."""
    soft, asset = OrganizationAssetSoftware, OrganizationAsset
    stored = await stored_keys_of(db, organization_id, keys)
    if not stored:
        return []
    result = await db.execute(
        select(asset.name, soft.vendor, soft.product, package_flag(soft, case_id))
        .join(asset, asset.id == soft.asset_id)
        .where(
            soft.organization_id == organization_id,
            asset.organization_id == organization_id,
            product_filter(soft.product_key, stored),
        )
        .distinct()
    )
    return [
        (str(name or ""), {"vendor": vendor, "product": product, "package": package})
        for name, vendor, product, package in result.all()
    ]


def _platforms_query(organization_id: uuid.UUID, stored: tuple[str, ...]) -> Select[Any]:
    """The platform (``os_family``) of every asset running a product of the *stored* keys (#1572).

    A join on the software rows, never a list of asset ids: the bind parameters
    are the organization and the product keys, so a product installed on more
    assets than the driver's parameter cap still reads.
    """
    asset = OrganizationAsset
    soft = OrganizationAssetSoftware
    return (
        select(asset.id, asset.fields["os_family"]["value"].astext)
        .join(soft, soft.asset_id == asset.id)
        .where(
            asset.organization_id == organization_id,
            soft.organization_id == organization_id,
            product_filter(soft.product_key, stored),
        )
        .distinct()
    )


async def _read_platforms(
    db: AsyncSession, organization_id: uuid.UUID, keys: tuple[str, ...], *, stored: tuple[str, ...] | None = None
) -> dict[str, str | None]:
    """The platform (``os_family``) of each asset running the case's product, one read (#1572)."""
    if stored is None:
        stored = await stored_keys_of(db, organization_id, keys) if keys else ()
    if not stored:
        return {}
    result = await db.execute(_platforms_query(organization_id, stored))
    return {str(asset_id): _platform(platform) for asset_id, platform in result.all()}


def build_record() -> ColumnElement[bool]:
    """The source record that gave an asset its OS build, joined to the asset (#6723): the build's date is its last contact.

    An asset can hold two records of one source (a computer enrolled again): the field names its record by source
    and external id, so the date is never the other record's.
    """
    from app.models.organization_asset import OrganizationAssetSource as Src

    field = OrganizationAsset.fields["os_version"]
    return and_(
        Src.asset_id == OrganizationAsset.id,
        Src.source == field["source"].astext,
        Src.external_id == func.left(field["external_id"].astext, 200),
    )


async def _read_os_assets(
    db: AsyncSession,
    organization_id: uuid.UUID,
    family: str,
    names: list[str] | None = None,
    asset_ids: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """The assets whose ``os_family`` is *family*, with their ``os_version``, its source and its date (one read)."""
    from app.models.organization_asset import OrganizationAssetSource

    asset = OrganizationAsset
    fields = asset.fields
    where = [asset.organization_id == organization_id, fields["os_family"]["value"].astext == family]
    if names is not None:
        where.append(_named_assets(names, asset_ids))
    result = await db.execute(
        select(
            asset.id,
            asset.name_key,
            fields["os_version"]["value"].astext,
            func.coalesce(fields["os_version"]["source"].astext, fields["os_family"]["source"].astext),
            asset.name,
            OrganizationAssetSource.last_seen_at,
        )
        .outerjoin(OrganizationAssetSource, build_record())
        .where(*where)
    )
    return [
        {
            "asset_id": asset_id,
            "name": name,
            "os_version": version,
            "source": source,
            "display": display,
            "seen_at": seen_at,
        }
        for asset_id, name, version, source, display, seen_at in result.all()
    ]


async def windows_builds(db: AsyncSession, organization_id: uuid.UUID) -> list[str]:
    """#6721: the distinct Windows builds the organization's devices run, ``[]`` when they cannot be read.

    A patch case takes every device below the fix, so these are the releases its fixes must cover first.
    """
    fields = OrganizationAsset.fields
    try:
        async with db.begin_nested():
            result = await db.execute(
                select(fields["os_version"]["value"].astext.distinct()).where(
                    OrganizationAsset.organization_id == organization_id,
                    fields["os_family"]["value"].astext == "Windows",
                )
            )
            return sorted({build for (version,) in result.all() if (build := verdicts.build_of(version))})
    except Exception:  # the order of the kept fixes then follows the order received
        logger.info("CTEM Windows builds of the organization unread", exc_info=True)
        return []


async def _read_rows(
    db: AsyncSession,
    organization_id: uuid.UUID,
    keys: tuple[str, ...],
    family: str | None = None,
    case_id: uuid.UUID | None = None,
    *,
    ecosystems: frozenset[str] = frozenset(),
    stored: tuple[str, ...] | None = None,
) -> tuple[list[Any], dict[tuple[str, str, str], set[str]], dict[tuple[str, str, str], list[str]]]:
    """The (vendor, product, version) groups with their distinct asset ids, the sources and the manifests of each.

    An operating system case (*family*) keeps only the rows :func:`os_case_rows` allows (#2036);
    a case (*case_id*) keeps a language package row only as :func:`package_case_rows` says (#2223),
    and only of its own *ecosystems* (:func:`ecosystem_rows`, #3891). *stored*: see :func:`_read_asset_rows`.
    """
    soft, asset = OrganizationAssetSoftware, OrganizationAsset
    if stored is None:
        stored = await stored_keys_of(db, organization_id, keys)
    if not stored:
        return [], {}, {}
    where = (
        soft.organization_id == organization_id,
        product_filter(soft.product_key, stored),
        *renamed_package_rows(soft),
        *os_case_rows(soft, asset, family),
        *package_case_rows(soft, case_id),
        *ecosystem_rows(soft, ecosystems),
    )
    source = func.jsonb_array_elements_text(soft.sources).label("source")
    package = package_flag(soft, case_id)
    grouped = select(
        soft.vendor_key,
        soft.product_key,
        soft.version,
        func.min(soft.vendor),
        func.min(soft.product),
        func.array_agg(func.distinct(soft.asset_id)),
        package.label("package"),
    )
    sourced = select(soft.vendor_key, soft.product_key, soft.version, source)
    listed = select(soft.vendor_key, soft.product_key, soft.version, soft.manifest_path)
    if family is not None:
        # Plain statements joined here (not through a helper) so the route commit analysis reads them as SELECTs.
        grouped = grouped.join(asset, asset.id == soft.asset_id)
        sourced = sourced.join(asset, asset.id == soft.asset_id)
        listed = listed.join(asset, asset.id == soft.asset_id)

    counted = list(
        (
            await db.execute(
                grouped.where(*where).group_by(
                    soft.vendor_key, soft.product_key, soft.version, literal_column("package")
                )
            )
        ).all()
    )
    named: dict[tuple[str, str, str], set[str]] = {}
    manifests: dict[tuple[str, str, str], list[str]] = {}
    if not counted:
        return counted, named, manifests
    for vk, pk, version, name in (await db.execute(sourced.where(*where).distinct())).all():
        named.setdefault((vk, pk, version), set()).add(str(name))
    # #4827: the manifests each version's rows name (one path per line), stored at the code sync.
    for vk, pk, version, text in (await db.execute(listed.where(*where, soft.manifest_path != "").distinct())).all():
        paths = manifests.setdefault((vk, pk, version), [])
        for path in str(text or "").splitlines():
            if path.strip() and path.strip() not in paths:
                paths.append(path.strip())
    return counted, named, manifests
