# SPDX-License-Identifier: Apache-2.0

"""The inventory rows of a product, and the versions they run against a fix."""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Iterable, Mapping, Sequence
from functools import lru_cache
from typing import Any

from sqlalchemy import ColumnElement, Select, and_, false, func, literal_column, not_, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.organization_asset import OrganizationAsset, OrganizationAssetSoftware
from app.services.ctem.assets import case_flaw
from app.services.ctem.assets import fixed_version as fixed_versions
from app.services.ctem.assets import product_keys as ctem_product_keys
from app.services.ctem.assets import version_verdict as verdicts
from app.services.ctem.core.program_names import joined, program_key, program_words
from app.services.inventory import systems
from app.services.inventory.asset_platforms import asset_platforms, os_fields

#: The most software rows the every-asset read of a patch case loads (newest reading per asset and product).
MAX_INVENTORY_JOIN_ROWS = 20_000


UNKNOWN = "unknown"


#: Why an asset whose platform has no applicable fixed version is not compared (#1572).
FIX_NOT_KNOWN_FOR_PLATFORM = "fix not known for this platform"


#: Why a version on a release line no fix names is not compared (#3954): it stays to validate.
FIX_NOT_KNOWN_FOR_LINE = "fix not known for this release line"


RANK = {"below_fixed": 0, "not_comparable": 1, "fixed": 2, "not_affected": 3}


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
        if status is None or RANK[row_status] < RANK[status]:
            status, reason = row_status, row_reason
    return status, reason, None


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
    words = ctem_product_keys.folded_key(str((value if named is None else named) or "").replace(",", " ")).split()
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
_PLATFORM_SUFFIX = re.compile(r"^(.*[^\s_])[\s_]+for[\s_]+(?:" + "|".join(systems.PLATFORM_WORDS) + r")$")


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
    key = ctem_product_keys.folded_key(product)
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


def platform_text(value: Any) -> str | None:
    text = " ".join(str(value or "").split())
    return text or None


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
        flaw: case_flaw.CaseFlaw = case_flaw.NO_FLAW,
    ) -> None:
        from app.services.ctem.assets.primary_assets import FlawVersions, is_operating_system

        self._compared: dict[tuple[str, tuple[str, ...]], verdicts.CaseVerdict] = {}
        self.upgrade = flaw.upgrade
        # #6750: the affected ranges stated for the product, read as the gate reads them.
        _fixes, self.stated, self.partial = (
            FlawVersions(ranges=flaw.ranges).of(product) if flaw.ranges and product else ((), {}, False)
        )

        # #6609, #6721: the product is an operating system: its releases are side by side, and the rule is the gate's.
        self.family = systems.family_of(product)
        self.system = self.family is not None or is_operating_system(product)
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
            ctem_product_keys.folded_key(p): str(v).strip()
            for p, v in (by_platform or {}).items()
            if ctem_product_keys.folded_key(p) and str(v or "").strip()
        }
        known = {ctem_product_keys.folded_key(p) for p in platforms if p}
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
            own_os=self.family is not None,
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
            # A system runs on no other platform than itself, whatever platform the source gives the version.
            fixed = self.by_platform.get(ctem_product_keys.folded_key(self.family or platform))
            if fixed is None:
                return "not_comparable", None if self.family else FIX_NOT_KNOWN_FOR_PLATFORM
            fixes = [fixed]
        said = self._verdict(version, fixes)
        if said.status == verdicts.UNKNOWN:
            return "not_comparable", FIX_NOT_KNOWN_FOR_LINE if said.no_line else None
        if said.status == verdicts.BELOW:
            return "below_fixed", None
        if self.unverified and not self.family:
            return "not_comparable", FIX_NOT_KNOWN_FOR_PLATFORM
        return "fixed", None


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
    return _names_product(str(product_label or ""), str(vendor or ""), str(product or ""), bool(package))


@lru_cache(maxsize=65536)
def _names_product(product_label: str, vendor: str, product: str, package: bool) -> bool:
    """The rule of :func:`matches_case` (pure), kept: a case page asks it of a few names on tens of thousands of rows."""
    label = ctem_product_keys.folded_key(product_label)
    if not label:
        return False
    return keys_match(label, publisher_key(vendor), ctem_product_keys.folded_key(product), package=package)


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
        and_(func.lower(soft.raw_product) == identity, soft.product_key != ctem_product_keys.folded_key(name))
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
    family = systems.bare(label)
    distinct = tuple(dict.fromkeys(stored))
    respelled = respelled_keys(distinct, keys)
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
            or (family and is_system_row(family, "", k))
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


def also_reported(versions: Iterable[str], runs: str | None) -> dict[str, list[str]]:
    """``{also_reported: [...]}``: the versions one reading lists beside the one that decided (#4183)."""
    others = sorted(v for v in versions if runs and v != runs)
    return {"also_reported": others} if others else {}


def install_paths(row: Mapping[str, Any]) -> list[str]:
    """The install paths an inventory row names (stored one per line, #4872), ``[]`` when none."""
    raw = row.get("install_path")
    items = raw.splitlines() if isinstance(raw, str) else raw if isinstance(raw, (list, tuple)) else ()
    return [str(p).strip() for p in items if str(p or "").strip()]


def is_system_row(family: str, vendor_key: str | None, product_key: str) -> bool:
    """Whether a stored (vendor, product) is the operating system *family*, a release of it included (pure, #6694)."""
    return system_of_row(vendor_key, product_key) == family


@lru_cache(maxsize=65536)
def system_of_row(vendor_key: str | None, product_key: str) -> str | None:
    """The family a stored (vendor, product) names under any of its names, its server edition left out (pure)."""
    name = product_match_key(product_key)
    said = systems.named(name) or systems.named(f"{vendor_key} {name}" if vendor_key else None)
    return said.family if said and not said.server and systems.published_by(said.family, vendor_key) else None


@lru_cache(maxsize=65536)
def _program_forms(product_key: str) -> tuple[str, ...]:
    """The :func:`program_words` of a stored program, as written then without its trailing qualifiers (pure, #6720)."""
    names = (product_key, product_match_key(product_key), product_match_key(product_key.replace("_", " ")))
    return tuple(dict.fromkeys(words for name in names if (words := program_words(name))))


def program_candidates(vendor_key: str, product_key: str) -> set[str]:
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
        for program in program_candidates("", key):
            behind.setdefault(program, []).append(key)
    return named, behind


def respelled_keys(stored: tuple[str, ...], keys: tuple[str, ...]) -> set[str]:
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
    if (family := systems.bare(label)) and is_system_row(family, vendor_key, product_key):
        return True
    return not package and _same_program(label, vendor_key, product_key)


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
    flaw: case_flaw.CaseFlaw = case_flaw.NO_FLAW,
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
        (platform_text(r.get("platform")) for r in kept),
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
        platform = platform_text(row.get("platform"))
        name = ctem_product_keys.folded_key(row.get("name"))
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
            entry.update(also_reported(entry["versions"], runs))
            if copy := second_copy(copies[name], verdict):
                entry["second_copy"] = copy
        entry["versions"].sort(key=lambda v: (fixed_versions.parse_version(v) is None, v))
        entry["sources"].sort()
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
    dates = {case_flaw.reading_time(r.get("last_seen")) for r in found}
    if len(found) < 2 or len(dates) != 1 or None in dates:
        return False
    # #6720: a name with a dot that is the product's own (``Node.js``) is an install, never a Store registration.
    installs = [
        r
        for r in found
        if not is_package_identity(r.get("raw_product"))
        or ctem_product_keys.folded_key(r.get("raw_product")) == ctem_product_keys.folded_key(r.get("product"))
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
    dated = [(s, r) for r in rows if (s := case_flaw.reading_time(r.get("last_seen")))]
    if not dated:
        return None
    top = max(s for s, _r in dated)
    sources = sorted({str(x) for s, r in dated if s == top for x in r.get("sources") or () if x})
    return {"sources": sources, "synced_at": top}


def patch_product_states(
    product: str,
    fixed: str | list[str] | None,
    rows: Iterable[Mapping[str, Any]],
    flaw: case_flaw.CaseFlaw = case_flaw.NO_FLAW,
) -> dict[str, dict[str, Any]]:
    """Per asset name key, the inventory state of *product* against its *fixed* version (pure, run off the loop).

    Each value holds ``seen`` (the :func:`versions_on_assets` row), ``shown`` (the asset's display
    name, ``OrganizationAsset.name``), ``reading`` (:func:`reading_provenance`) and ``older`` (#4331:
    the older readings the newest one won over, :func:`older_readings`). The rows are grouped by
    asset once, so the cost is linear in the rows read.
    """
    matching = [r for r in rows if row_matches(product, r)]
    found = case_flaw.newest_readings(matching)
    every: dict[str, list[Mapping[str, Any]]] = {}
    for row in matching:
        every.setdefault(ctem_product_keys.folded_key(row.get("name")), []).append(row)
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
        grouped.setdefault(ctem_product_keys.folded_key(row.get("name")), []).append(row)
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
        seen = case_flaw.reading_time(row.get("last_seen"))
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


def os_case_rows(purl: Any, platform: Any, family: str | None) -> list[ColumnElement[bool]]:
    """The conditions an operating system case puts on software rows (#2036), ``[]`` for any other case.

    *purl* is the row's, *platform* its asset's OS family (:func:`asset_platforms`).

    A package (a row with a purl: the Rust ``windows`` crate of a repository) is
    never the OS, and an asset whose known ``os_family`` is another OS (a macOS
    laptop) never runs it; an asset with no OS family known keeps its row.
    """
    if not family:
        return []
    return [purl == "", or_(platform.is_(None), platform == "", platform == family)]


def language_package_row(soft: Any) -> ColumnElement[bool]:
    """A software row whose purl names a language ecosystem (``pkg:pypi``, ``pkg:maven``, ...), #2223.

    Distribution packages (``pkg:deb``, ``pkg:rpm``) and rows with no purl are not.
    """
    from app.services.ctem.assets.product_identity import ECOSYSTEM_TARGETS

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
    from app.services.ctem.assets.product_identity import ECOSYSTEM_TARGETS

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


def ecosystem_rows(soft: Any, ecosystems: frozenset[str]) -> list[ColumnElement[bool]]:
    """The condition a package case of *ecosystems* puts on language package rows (#3891), ``[]`` when none known.

    A language package row of another ecosystem (``pkg:cargo/tar`` on an npm ``tar`` case) is a
    different package that shares the name: it is left out. Rows with no language purl are kept.
    """
    if not ecosystems:
        return []
    same = or_(*(func.lower(soft.purl).like(f"pkg:{kind}/%") for kind in sorted(ecosystems)))
    return [or_(~language_package_row(soft), same)]


#: The trigger path of a repository dependency finding (#3244): its case is a language package case.
DEPENDENCY_TRIGGER_PATH = "code_flaw"


def _named_assets(names: Sequence[str], asset_ids: Sequence[str]) -> ColumnElement[bool]:
    asset = OrganizationAsset
    by_name = asset.name_key.in_([n[:300] for n in names])
    return or_(by_name, asset.id.in_([uuid.UUID(a) for a in asset_ids])) if asset_ids else by_name


async def read_asset_rows(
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
    several products at once (:mod:`app.services.ctem.assets.case_plan_reads`); *keys* is then not read.
    The platform is one value per asset, read once for each (:func:`asset_platforms`), never per row.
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
        soft.last_seen_at.label("last_seen"),
        soft.raw_product.label("raw_product"),
        # #4872: where the version is installed, so a case keyed on one file reads that copy only.
        soft.install_path.label("install_path"),
        soft.product_key.label("product_key"),
        soft.bundled_in.label("bundled_in"),
        package_flag(soft, case_id).label("package"),
        soft.purl.label("purl"),
    )
    where = (
        soft.organization_id == organization_id,
        asset.organization_id == organization_id,
        *named,
        product_filter(soft.product_key, stored),
        *renamed_package_rows(soft),
        *package_case_rows(soft, case_id),
    )
    installed = select(*columns).join(asset, asset.id == soft.asset_id).where(*where).cte("installed")
    known = asset_platforms(organization_id, select(installed.c.asset_id))
    row = installed.c
    # The order the rows are answered in below.
    answered = (
        *(row.name_key, row.display, row.asset_id, row.vendor, row.product, row.version, row.sources),
        *(known.c.platform, row.last_seen, row.raw_product, row.install_path, row.product_key),
        *(row.bundled_in, row.package),
    )
    of_family = os_case_rows(row.purl, known.c.platform, family)
    if names is not None:
        query: Select[Any] = select(*answered).join(known, known.c.id == row.asset_id).where(*of_family)
    else:
        partition = (row.asset_id, func.lower(row.vendor), func.lower(row.product))
        newest = func.max(row.last_seen).over(partition_by=partition).label("newest")
        extra = (
            [
                func.dense_rank()
                .over(partition_by=partition, order_by=row.last_seen.desc().nulls_last())
                .label("reading_rank")
            ]
            if readings > 1
            else []
        )
        ranked = select(*answered, newest, *extra).join(known, known.c.id == row.asset_id).where(*of_family).subquery()
        kept = (
            ranked.c.last_seen == ranked.c.newest
            if readings <= 1
            else and_(ranked.c.last_seen.is_not(None), ranked.c.reading_rank <= readings)
        )
        query = (
            select(*(ranked.c[c.name] for c in answered))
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
            "platform": platform_text(platform),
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


def _platforms_query(organization_id: uuid.UUID, stored: tuple[str, ...]) -> Select[Any]:
    """The platform (``os_family``) of every asset running a product of the *stored* keys (#1572).

    A subquery on the software rows, never a list of asset ids: the bind parameters
    are the organization and the product keys, so a product installed on more
    assets than the driver's parameter cap still reads.
    """
    known = asset_platforms(organization_id, _assets_running_keys(organization_id, stored))
    return select(known.c.id, known.c.platform)


def _assets_running_keys(organization_id: uuid.UUID, stored: tuple[str, ...]) -> Select[Any]:
    """The ids of the assets with an installation of one of the *stored* product keys."""
    soft = OrganizationAssetSoftware
    return select(soft.asset_id).where(
        soft.organization_id == organization_id, product_filter(soft.product_key, stored)
    )


async def read_platforms(
    db: AsyncSession, organization_id: uuid.UUID, keys: tuple[str, ...], *, stored: tuple[str, ...] | None = None
) -> dict[str, str | None]:
    """The platform (``os_family``) of each asset running the case's product, one read (#1572)."""
    if stored is None:
        stored = await stored_keys_of(db, organization_id, keys) if keys else ()
    if not stored:
        return {}
    result = await db.execute(_platforms_query(organization_id, stored))
    return {str(asset_id): platform_text(platform) for asset_id, platform in result.all()}


def build_record(os_version: Any = None) -> ColumnElement[bool]:
    """The source record that gave an asset its OS build, joined to the asset (#6723): the build's date is its last contact.

    An asset can hold two records of one source (a computer enrolled again): the field names its record by source
    and external id, so the date is never the other record's. *os_version*: the field, when the read holds it already.
    """
    from app.models.organization_asset import OrganizationAssetSource as Src

    field = OrganizationAsset.fields["os_version"] if os_version is None else os_version
    return and_(
        Src.asset_id == OrganizationAsset.id,
        Src.source == field["source"].astext,
        Src.external_id == func.left(field["external_id"].astext, 200),
    )


async def read_os_assets(
    db: AsyncSession,
    organization_id: uuid.UUID,
    family: str,
    names: list[str] | None = None,
    asset_ids: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """The assets whose ``os_family`` is *family*, with their ``os_version``, its source and its date (one read)."""
    from app.models.organization_asset import OrganizationAssetSource

    asset = OrganizationAsset
    system = os_fields()
    os_family, os_version = system.c.os_family, system.c.os_version
    where = [asset.organization_id == organization_id, os_family["value"].astext == family]
    if names is not None:
        where.append(_named_assets(names, asset_ids))
    result = await db.execute(
        select(
            asset.id,
            asset.name_key,
            os_version["value"].astext,
            func.coalesce(os_version["source"].astext, os_family["source"].astext),
            asset.name,
            OrganizationAssetSource.last_seen_at,
        )
        .select_from(asset)
        .join(system, true())
        .outerjoin(OrganizationAssetSource, build_record(os_version))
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


async def read_rows(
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
    soft = OrganizationAssetSoftware
    if stored is None:
        stored = await stored_keys_of(db, organization_id, keys)
    if not stored:
        return [], {}, {}
    known = asset_platforms(organization_id, _assets_running_keys(organization_id, stored))
    where = (
        soft.organization_id == organization_id,
        product_filter(soft.product_key, stored),
        *renamed_package_rows(soft),
        *os_case_rows(soft.purl, known.c.platform, family),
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
        grouped = grouped.join(known, known.c.id == soft.asset_id)
        sourced = sourced.join(known, known.c.id == soft.asset_id)
        listed = listed.join(known, known.c.id == soft.asset_id)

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
