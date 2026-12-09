# SPDX-License-Identifier: Apache-2.0

"""CTEM Cases: version arithmetic for the version a case must reach (CTEM-11, #894, #946).

Design: ``dev-docs/ctem-cases.md`` section 4.2bis. Pure functions over plain
data. The knowledge itself (which version of a product has a vulnerability,
which version remediates it) lives in OpenCTI: the case reader
(``ctem_cases_source``) reads ``Software has Vulnerability`` and ``Software
remediates Vulnerability`` and only orders the versions it found here.

- :func:`parse_version` and :func:`compare_versions` order versions with a
  generic scheme (numeric parts compare as numbers, a pre-release tag such as
  ``rc1`` sorts before the release, an epoch ``1:`` and a ``v`` prefix are
  read). Distribution backports are not visible to it.
- :func:`smallest_fix_above` picks the smallest remediating version above the
  declared one.
- :func:`version_from_course_of_action` reads the version a course of action
  names when it is a plain upgrade ("Upgrade to 9.0.98"), the fallback.
- :func:`smallest_fixing_every` folds the members of one product onto one
  target. Nothing is guessed.
- :func:`platform_of_software` reads the platform a remediating Software is
  built for (its CPE ``target_sw`` / ``target_hw``, else one operating system
  its name or version names); :func:`fixes_by_platform` keeps the smallest fix
  per platform and :func:`fold_by_platform` folds several of those maps (#1572).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

#: Reason recorded on a member OpenCTI does not relate to the declared version.
NOT_AFFECTED_PREFIX = "not affected: version"
#: Reason recorded on a member whose vulnerable Software names only platforms no asset runs (#2152).
NOT_AFFECTED_PLATFORM_PREFIX = "not affected: platform"
#: Named for a stack entry whose declared version has no Software node in OpenCTI.
VERSION_NOT_KNOWN = "version not known to OpenCTI"
#: Named for a member when neither a remediating Software nor a course of action names a version.
FIXED_VERSION_UNKNOWN = "fixed version unknown"

_PRE_RELEASE = {"dev": -4, "alpha": -3, "a": -3, "beta": -2, "b": -2, "pre": -1, "rc": -1, "c": -1}
_TOKEN = re.compile(r"\d+|[a-z]+")
_EPOCH = re.compile(r"^(\d+):(.+)$")
_UPGRADE_COA = re.compile(
    r"^\s*(?:upgrade|update|patch)\b(?:[\w .+-]*?)\b(?:to|>=)\s*(?:version\s+)?v?(\d+(?:[.\-_]\w+)*)\s*$",
    re.IGNORECASE,
)
_MAX_PARTS = 16
#: Words naming an operating system, and the ``os_family`` the asset inventory
#: stores for it (``organization_context_microsoft.os_family`` names), first match wins.
_PLATFORM_WORDS: tuple[tuple[str, str], ...] = (
    ("ipados", "iPadOS"),
    ("iphone_os", "iOS"),
    ("ios", "iOS"),
    ("android", "Android"),
    ("windows", "Windows"),
    ("macos", "macOS"),
    ("mac_os", "macOS"),
    ("mac os", "macOS"),
    ("os x", "macOS"),
    ("osx", "macOS"),
    ("chrome_os", "ChromeOS"),
    ("chromeos", "ChromeOS"),
    ("linux", "Linux"),
)
#: Words read only in a CPE ``target_sw`` / ``target_hw`` field: in a Software name
#: or version the bare ``ios`` also names Cisco IOS (``Cisco IOS``, ``ios_xe``), not Apple's.
_CPE_ONLY_WORDS = frozenset({"ios"})
_PLATFORM_RES = tuple(
    (re.compile(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])"), f, w in _CPE_ONLY_WORDS) for w, f in _PLATFORM_WORDS
)
#: CPE 2.3 fields: ``cpe:2.3:part:vendor:product:version:update:edition:language:sw_edition:target_sw:target_hw:other``.
_CPE_TARGET_SW, _CPE_TARGET_HW = 10, 11


def parse_version(value: str | None) -> tuple[Any, ...] | None:
    """A sortable key for *value*, ``None`` when it holds no version.

    Each part is ``(rank, number, text)``: a number ranks 1, a pre-release tag
    ranks below 0 so ``1.0rc1`` sorts before ``1.0``, any other word ranks 2
    (a post-release letter such as OpenSSL's ``1.1.1w``). Parts are padded with
    zeros so ``1.2`` equals ``1.2.0`` and the key compares as a plain tuple.
    """
    text = (value or "").strip().lower()
    if not text or text in ("*", "-"):
        return None
    epoch = 0
    match = _EPOCH.match(text)
    if match:
        epoch, text = int(match.group(1)), match.group(2)
    if text.startswith("v") and len(text) > 1 and text[1].isdigit():
        text = text[1:]
    parts: list[tuple[int, int, str]] = []
    for token in _TOKEN.findall(text):
        if token.isdigit():
            parts.append((1, int(token), ""))
        else:
            parts.append((_PRE_RELEASE.get(token, 2), 0, token))
    if not parts or parts[0][0] != 1 or len(parts) > _MAX_PARTS:
        return None
    parts.extend([(1, 0, "")] * (_MAX_PARTS - len(parts)))
    return (epoch, tuple(parts))


def compare_versions(left: str, right: str) -> int | None:
    """-1, 0 or 1; ``None`` when either side is not a version."""
    a, b = parse_version(left), parse_version(right)
    if a is None or b is None:
        return None
    return (a > b) - (a < b)


def same_version(left: str | None, right: str | None) -> bool:
    """True when both sides are the same version (``1.2`` equals ``1.2.0``), else a plain text match."""
    cmp = compare_versions(left or "", right or "")
    if cmp is not None:
        return cmp == 0
    return bool((left or "").strip()) and (left or "").strip().lower() == (right or "").strip().lower()


def smallest_fix_above(versions: Iterable[str | None], installed: str | None) -> str | None:
    """The smallest of *versions* above *installed* (any when nothing is declared), else ``None``."""
    known = [v.strip() for v in versions if v and parse_version(v) is not None]
    if installed and parse_version(installed) is not None:
        known = [v for v in known if (compare_versions(v, installed) or 0) > 0]
    if not known:
        return None
    return min(known, key=lambda v: parse_version(v) or ())


_RANGE_TERM = re.compile(r"(>=|<=|==|!=|>|<|=)?\s*(v?\d[^\s,|]*)")
_RANGE_OPS = {
    ">=": lambda c: c >= 0,
    "<=": lambda c: c <= 0,
    ">": lambda c: c > 0,
    "<": lambda c: c < 0,
    "=": lambda c: c == 0,
    "==": lambda c: c == 0,
    "!=": lambda c: c != 0,
}


def parse_range(text: str | None) -> list[list[tuple[str, str]]] | None:
    """An advisory's vulnerable range as alternatives of ``(operator, version)`` terms, ``None`` when unreadable (#4360).

    Reads the forms Dependabot, the GitHub advisory database and GitLab write: terms joined by a
    comma or a space (``>= 10.0.0, < 10.2.7``, ``>=1.0 <1.2``), alternatives joined by ``||``. A
    bare version is an exact match. Any other form (a Maven ``[1.0,1.2)`` interval) is ``None``,
    so the caller keeps its comparison with the fixed version instead of guessing.
    """
    raw = (text or "").strip()
    if not raw:
        return None
    out: list[list[tuple[str, str]]] = []
    for part in raw.split("||"):
        terms: list[tuple[str, str]] = []
        for op, version in _RANGE_TERM.findall(part):
            if parse_version(version) is None:
                return None
            terms.append((op or "=", version))
        if not terms or _RANGE_TERM.sub("", part).replace(",", "").strip():
            return None
        out.append(terms)
    return out


def in_range(version: str | None, text: str | None) -> bool | None:
    """Whether *version* falls in the vulnerable range *text*; ``None`` when either cannot be read (pure, #4360)."""
    alternatives = parse_range(text)
    if alternatives is None or parse_version(version) is None:
        return None
    for terms in alternatives:
        if all(_RANGE_OPS[op](compare_versions(version or "", bound) or 0) for op, bound in terms):
            return True
    return False


def version_from_course_of_action(name: str | None) -> str | None:
    """The version a course of action names when it is a plain upgrade, else ``None``."""
    match = _UPGRADE_COA.match(name or "")
    if not match:
        return None
    version = match.group(1)
    return version if parse_version(version) is not None else None


def smallest_fixing_every(versions: Iterable[str]) -> str | None:
    """The smallest version that fixes every member: the greatest of their fixed versions."""
    known = [v for v in versions if parse_version(v) is not None]
    if not known:
        return None
    return max(known, key=lambda v: parse_version(v) or ())


def _line_head(key: tuple[Any, ...]) -> tuple[int, int, int | None]:
    """``(epoch, major, minor)`` of a parsed version key; minor ``None`` when its second part is a word."""
    epoch, parts = key
    minor = parts[1][1] if parts[1][0] == 1 else None
    return (epoch, parts[0][1], minor)


def release_lines(versions: Iterable[str]) -> dict[str, tuple[Any, ...]]:
    """The release line of each fixed version of one product (pure, #3954).

    A line is the major version (``22.23.4`` is on line 22); when two fixes share a major
    and differ in their minor (OpenSSL ``3.0.15`` and ``3.1.7``), the line of every fix of
    that major is major.minor. A version that does not parse is a line of its own.
    """
    heads: dict[str, tuple[int, int, int | None]] = {}
    for version in versions:
        key = parse_version(version)
        if key is not None:
            heads[version] = _line_head(key)
    minors: dict[tuple[int, int], set[int | None]] = {}
    for epoch, major, minor in heads.values():
        minors.setdefault((epoch, major), set()).add(minor)
    out: dict[str, tuple[Any, ...]] = {}
    for version in versions:
        head = heads.get(version)
        if head is None:
            out[version] = ("text", version.strip().lower())
        elif len(minors[head[:2]]) > 1:
            out[version] = head
        else:
            out[version] = head[:2]
    return out


def fix_for_line(version: str | None, fixes: Iterable[str]) -> str | None:
    """The fix of *fixes* (several release lines of one product) that applies to *version* (pure, #3954).

    The fix of the version's own release line. ``None`` when *version* does not parse or sits on
    a line no fix names: an unknown applicability is never read as fixed nor as not affected, it
    stays to validate (rule (b) of the CTEM loop). A single fix applies to every version.
    """
    known = [f.strip() for f in fixes if f and parse_version(f) is not None]
    key = parse_version(version)
    if key is None or not known:
        return None
    if len(known) == 1:
        return known[0]
    head = _line_head(key)
    lines = release_lines(known)
    own = [f for f in known if lines[f] == head[: len(lines[f])]]
    return max(own, key=lambda f: parse_version(f) or ()) if own else None


def fixes_of_product(value: Any) -> list[str]:
    """The fixed versions one product's entry of a case's ``fixed_versions`` holds (pure, #3954).

    A string is one fix (every case stored before #3954); a list holds one fix per release line.
    Blank and non-text values are dropped.
    """
    values = value if isinstance(value, (list, tuple)) else [value]
    out = [str(v).strip()[:100] for v in values if isinstance(v, (str, int, float)) and str(v).strip()]
    return list(dict.fromkeys(out))


def _platforms_named(text: str, *, cpe_field: bool = False) -> set[str]:
    low = (text or "").strip().lower()
    found: set[str] = set()
    for pattern, family, cpe_only in _PLATFORM_RES:
        if cpe_only and not cpe_field:
            continue
        if pattern.search(low):
            found.add(family)
    return found


def platform_of_software(name: str | None, version: str | None, cpe: str | None) -> str | None:
    """The platform a Software is built for, else ``None`` (pure, #1572).

    The CPE ``target_sw`` (then ``target_hw``) wins when it names an operating
    system; else the name and the version are read, and a platform counts only
    when exactly one is named ("Chrome for Windows and macOS" names none). The
    bare word ``ios`` counts only in the CPE target fields ("Cisco IOS" is not iOS).
    """
    parts = (cpe or "").strip().lower().split(":")
    if len(parts) > _CPE_TARGET_SW and parts[0] == "cpe" and parts[1] == "2.3":
        for index in (_CPE_TARGET_SW, _CPE_TARGET_HW):
            if index < len(parts) and parts[index] not in ("*", "-", ""):
                named = _platforms_named(parts[index], cpe_field=True)
                if len(named) == 1:
                    return next(iter(named))
    named = _platforms_named(f"{name or ''} {version or ''}")
    return next(iter(named)) if len(named) == 1 else None


def fixes_by_platform(fixes: Iterable[tuple[str | None, str | None]], installed: str | None) -> dict[str, str]:
    """``{platform: smallest fix above installed}`` over *fixes* ``(version, platform)``.

    ``{}`` when one remediating version names no platform: its reach is not
    known, so the fix stays generic (and unverified across several platforms).
    """
    grouped: dict[str, list[str | None]] = {}
    for version, platform in fixes:
        if not platform:
            if smallest_fix_above([version], installed):
                return {}
            continue
        grouped.setdefault(platform, []).append(version)
    out: dict[str, str] = {}
    for platform, versions in sorted(grouped.items()):
        fixed = smallest_fix_above(versions, installed)
        if fixed:
            out[platform] = fixed
    return out


def fold_by_platform(maps: Iterable[Any]) -> dict[str, str]:
    """Per platform, the smallest version fixing every map that names it; ``{}`` when one map is empty.

    A member without a per-platform fix makes the fold generic: its fix is not
    known per platform, so no platform map is claimed for the group.
    """
    grouped: dict[str, list[str]] = {}
    seen = False
    for raw in maps:
        seen = True
        current = dict(raw or {})
        if not current:
            return {}
        for platform, version in current.items():
            grouped.setdefault(str(platform), []).append(str(version))
    if not seen:
        return {}
    out: dict[str, str] = {}
    for platform, versions in sorted(grouped.items()):
        fixed = smallest_fixing_every(versions)
        if fixed:
            out[platform] = fixed
    return out
