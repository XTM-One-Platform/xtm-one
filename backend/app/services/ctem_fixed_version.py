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
from functools import lru_cache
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


#: #6721: a Windows build: ``10.0.26200.10251`` (Windows 10, 11 and Server from 2016) or ``6.3.9600.23003`` (the
#: releases before them). The shape alone says it: ``10.0.4`` or ``6.0.36`` of another product is no build.
_WINDOWS_BUILD = re.compile(
    r"(?<![\w.])(?:10\.0\.\d{5}|6\.(?:0\.600\d|1\.760\d|2\.9200|3\.9600))(?:\.\d+)*(?![\w.]*\w)"
)


@lru_cache(maxsize=65536)
def windows_build(value: str | None) -> str | None:
    """The Windows build *value* reads (``Microsoft Windows 11 10.0.26200.9911``), ``None`` without one (pure, #6721)."""
    found = _WINDOWS_BUILD.search(str(value or ""))
    return found[0] if found else None


def windows_build_line(value: str | None) -> tuple[int, ...] | None:
    """The release line of a Windows build, its first three parts, else ``None`` (pure, #6721).

    Each Windows release (24H2 on 10.0.26100, 25H2 on 10.0.26200) has its own fix, and a higher build number is a
    later release, not a later fix: a build is compared with the fix of its own line only.
    """
    build = windows_build(value)
    return tuple(int(p) for p in build.split(".")[:3]) if build else None


def moved_past(build: str | None, closed_on: Iterable[str | None]) -> bool:
    """Whether a device on Windows *build* left every build its source closed the finding on (pure, #6721).

    *closed_on* are the builds the closed findings name. Proven only by a finding closed on a lower build of the same
    release line, and by none closed on this build or a higher one: a source that stops reporting a device still on
    the build it was found on, or a device moved to another release, proves nothing.
    """
    line = windows_build_line(build)
    same = [b for given in closed_on if (b := windows_build(given)) and windows_build_line(b) == line]
    return line is not None and bool(same) and all(compare_versions(str(windows_build(build)), b) == 1 for b in same)


def release_lines(versions: Iterable[str]) -> dict[str, tuple[Any, ...]]:
    """The release line of each fixed version of one product (pure, #3954).

    A line is the major version (``22.23.4`` is on line 22); when two fixes share a major
    and differ in their minor (OpenSSL ``3.0.15`` and ``3.1.7``), the line of every fix of
    that major is major.minor. A version that does not parse is a line of its own. The line of a
    Windows build is its first three parts (#6721, :func:`windows_build_line`).
    """
    versions = list(versions)
    builds = {v: line for v in versions if (line := windows_build_line(v)) is not None}
    heads: dict[str, tuple[int, int, int | None]] = {}
    for version in versions:
        key = parse_version(version)
        if key is not None and version not in builds:
            heads[version] = _line_head(key)
    minors: dict[tuple[int, int], set[int | None]] = {}
    for epoch, major, minor in heads.values():
        minors.setdefault((epoch, major), set()).add(minor)
    out: dict[str, tuple[Any, ...]] = {}
    for version in versions:
        head = heads.get(version)
        if version in builds:
            out[version] = ("windows", *builds[version])
        elif head is None:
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
    stays to validate (rule (b) of the CTEM loop). A single fix applies to every version, except a
    Windows build (#6721): even alone it applies to its own build line, and to no text that is not a build.
    """
    known = [f.strip() for f in fixes if f and parse_version(f) is not None]
    key = parse_version(version)
    if key is None or not known:
        return None
    if builds := {f: line for f in known if (line := windows_build_line(f)) is not None}:
        line = windows_build_line(version)
        if own_builds := [f for f, on in builds.items() if on == line]:
            return max(own_builds, key=lambda f: parse_version(f) or ())
        known = [f for f in known if f not in builds]
        if line is not None or not known:
            return None
    if len(known) == 1:
        return known[0]
    head = _line_head(key)
    lines = release_lines(known)
    own = [f for f in known if lines[f] == head[: len(lines[f])]]
    return max(own, key=lambda f: parse_version(f) or ()) if own else None


#: #6609: the marketing names of macOS releases an OpenCTI Software or a Defender label may carry, and the release
#: line each one names (#6694). A longer name comes before the one it ends with.
_MACOS_RELEASE_LINES: dict[str, tuple[int, ...]] = {
    "tahoe": (26,),
    "sequoia": (15,),
    "sonoma": (14,),
    "ventura": (13,),
    "monterey": (12,),
    "big sur": (11,),
    "catalina": (10, 15),
    "mojave": (10, 14),
    "high sierra": (10, 13),
    "sierra": (10, 12),
    "el capitan": (10, 11),
    "yosemite": (10, 10),
    "mavericks": (10, 9),
}
MACOS_RELEASES: tuple[str, ...] = tuple(_MACOS_RELEASE_LINES)
_MACOS_RELEASES = "|".join(MACOS_RELEASES)
_MACOS_WORDS = r"(?:apple\s+)?(?:mac\s?os(?:\s+x)?|os\s+x)"
#: #6609: a reference naming macOS itself: a release name, a version or a closing range may follow, no other word
#: (``macOS Server`` and ``Safari for macOS`` are other products).
_MACOS_PRODUCT = re.compile(
    rf"{_MACOS_WORDS}(?:\s+(?P<release>{_MACOS_RELEASES}))?(?:\s+(?P<version>\d+(?:\.\d+)*))?(?:\s*[(\[<>=].*)?"
)
#: #6694: the folded names a source writes macOS under, no version named. ``macos`` first: the name they stand for.
MACOS_NAMES: tuple[str, ...] = tuple(
    prefix + name
    for prefix in ("", "apple ", "apple_")
    for name in ("macos", "mac os", "mac_os", "mac os x", "mac_os_x", "os x")
)
#: #6609: ``26.5.2``, ``27.0.1 (26A434)`` (Intune), ``Tahoe 26.5`` (Defender), ``macOS 26.5.2``.
_MACOS_VERSION = re.compile(
    rf"(?:{_MACOS_WORDS}\s+)?(?P<name>[a-z]+(?:\s[a-z]+)?\s+)?(?P<version>\d+(?:\.\d+){{0,3}})(?:\s*\([^()]*\))?"
)
#: #6609: what :func:`macos_status` answers for a version below the fix of its release line, or at or above it.
MACOS_BELOW_FIX = "below_fix"
MACOS_FIXED = "fixed"


@lru_cache(maxsize=65536)
def names_macos(product: str | None) -> bool:
    """Whether *product* (a name or a CPE) is macOS itself, whatever its version (pure, #6609)."""
    text = str(product or "").strip().lower()
    if text.startswith("cpe:"):
        parts = text.removeprefix("cpe:2.3:").removeprefix("cpe:/").split(":")
        return parts[:2] == ["o", "apple"] and len(parts) > 2 and parts[2] in {"macos", "mac_os", "mac_os_x"}
    return _MACOS_PRODUCT.fullmatch(" ".join(text.replace("_", " ").split())) is not None


def _macos_text(value: str | None) -> str:
    return " ".join(str(value or "").lower().replace("_", " ").split())


@lru_cache(maxsize=65536)
def names_macos_alone(product: str | None) -> bool:
    """Whether *product* is a name of macOS that says no version, release or range (pure, #6694).

    ``macOS``, ``mac_os`` and ``Apple Mac OS X`` are one product; ``macOS 26`` and ``macOS Tahoe`` name a release
    line (:func:`macos_named_line`) and never stand for every macOS device.
    """
    return _macos_text(product) in _MACOS_ALONE


_MACOS_ALONE = frozenset(name.replace("_", " ") for name in MACOS_NAMES)


def macos_named_line(product: str | None) -> tuple[int, ...] | None:
    """The release line a macOS product name says (``macOS 26``, ``macOS Tahoe 26.5``), else ``None`` (pure, #6694)."""
    match = _MACOS_PRODUCT.fullmatch(_macos_text(product))
    if match is None:
        return None
    if match["version"]:
        return _macos_line(match["version"])
    return _MACOS_RELEASE_LINES.get(match["release"] or "")


def macos_release_line(version: str | None) -> tuple[int, ...] | None:
    """The release line of a reported macOS *version*, ``None`` when it is unreadable (pure, #6694)."""
    read = macos_version(version)
    return _macos_line(read[0]) if read is not None else None


def macos_line_fixes(versions: Iterable[str]) -> list[str]:
    """The macOS fixes *versions* with one per release line, the highest, lowest line first (pure, #6694).

    A value that is no macOS version is kept as given, last: it is never compared, never dropped silently.
    """
    values = list(dict.fromkeys(versions))
    highest = {fix for v in values if (fix := macos_line_fix(v, values)) is not None}
    known = sorted(highest, key=lambda v: parse_version((macos_version(v) or (v, True))[0]) or ())
    return known + [v for v in values if macos_version(v) is None]


@lru_cache(maxsize=4096)
def macos_version(value: str | None) -> tuple[str, bool] | None:
    """``(dotted version, whether it is complete)`` of a reported macOS version, ``None`` when unreadable (pure, #6609).

    The build in brackets is left out: ``26.7 (25G56)`` is 26.7, never 26.7.25. A named form of fewer than three
    numbers (Defender's ``Tahoe 26.7``) and a bare major leave numbers out: they are not complete.
    """
    match = _MACOS_VERSION.fullmatch(" ".join(str(value or "").lower().split()))
    if match is None:
        return None
    version = match["version"]
    numbers = version.count(".") + 1
    return version, numbers >= 3 or (numbers == 2 and not match["name"])


def _macos_line(version: str) -> tuple[int, ...]:
    """The release line of a dotted macOS version: its major number, ``10.x`` for the releases before macOS 11."""
    parts = tuple(int(p) for p in version.split("."))
    return parts[:2] if parts[0] == 10 else parts[:1]


def macos_line_fix(version: str | None, fixes: Iterable[str]) -> str | None:
    """The fix of *fixes* on the release line of a macOS *version*, ``None`` when no fix names it (pure, #6609).

    ``26.5.2`` takes ``26.7.2``, never ``27.2`` nor ``15.8.4``. Several fixes of one line (several CVEs) are all
    needed: the highest one.
    """
    read = macos_version(version)
    if read is None:
        return None
    line = _macos_line(read[0])
    own = {f: known[0] for f in fixes if (known := macos_version(f)) is not None and _macos_line(known[0]) == line}
    return max(own, key=lambda f: parse_version(own[f]) or ()) if own else None


def macos_status(version: str | None, fixes: Iterable[str]) -> str:
    """How a reported macOS *version* stands on the fix of its release line (pure, #6609).

    :data:`MACOS_BELOW_FIX`, :data:`MACOS_FIXED`, or ``""`` when it is not known: an unreadable version, a line
    no fix names, or an incomplete version whose missing number would change the answer (``Tahoe 26.7``
    against ``26.7.2``).
    """
    read = macos_version(version)
    fix = macos_line_fix(version, fixes)
    known = macos_version(fix) if fix is not None else None
    if read is None or known is None:
        return ""
    number, complete = read
    if (compare_versions(number, known[0]) or 0) >= 0:
        return MACOS_FIXED
    if complete:
        return MACOS_BELOW_FIX
    # The numbers left out may be anything: below only when they cannot reach the fix.
    given = [int(p) for p in number.split(".")]
    return MACOS_BELOW_FIX if given < [int(p) for p in known[0].split(".")][: len(given)] else ""


def macos_versions(versions: Iterable[str]) -> list[str]:
    """The readable macOS *versions* one device reports, the incomplete ones left out when a complete one is known."""
    read = [(v, known[1]) for v in versions if (known := macos_version(v)) is not None]
    return [v for v, complete in read if complete] or [v for v, _complete in read]


def macos_device_status(versions: Iterable[str], fixes: Iterable[str]) -> str:
    """:func:`macos_status` of a device over every version its sources report (pure, #6609).

    One version below its fix is below; fixed only when every version is at or above its fix; else ``""``.
    """
    known = list(fixes)
    states = {macos_status(v, known) for v in macos_versions(versions)}
    if MACOS_BELOW_FIX in states:
        return MACOS_BELOW_FIX
    return MACOS_FIXED if states == {MACOS_FIXED} else ""


#: #6750: a name of .NET Framework itself, a release, an architecture or a closing range after it. Not its SDK nor its
#: targeting packs, which are other products.
_NET_FRAMEWORK = re.compile(
    r"(?:microsoft )?\.net framework(?: (?:v(?:ersion )?)?\d(?!.*\b(?:sdk|targeting|developer|language)\b).*| ?[(\[<>=].*)?"
)
#: #6750: each dotted number a fix holds: ``2.0.50727.9077 AND 4.7.4152.0`` is two.
_DOTTED = re.compile(r"\d+(?:\.\d+)+")
#: #6750: a release name of .NET Framework, with or without trailing zeros: ``3.5.0.0``, ``4.7.2``, ``4.8.1.0``.
_NET_RELEASE_NAME = re.compile(r"v?\d(?:\.\d)*")
#: #6750: what :func:`net_framework_status` answers for a build below the fix of its release, or at or above it.
NET_BELOW_FIX = "below_fix"
NET_FIXED = "fixed"


@lru_cache(maxsize=65536)
def names_net_framework(product: str | None) -> bool:
    """Whether *product* (a name or a CPE) is .NET Framework itself, whatever its release (pure, #6750)."""
    text = " ".join(str(product or "").lower().replace("\\", "").replace("_", " ").split())
    if text.startswith("cpe:"):
        parts = text.removeprefix("cpe:2.3:").removeprefix("cpe:/").split(":")
        return parts[:3] == ["a", "microsoft", ".net framework"]
    return _NET_FRAMEWORK.fullmatch(text) is not None


def net_framework_build(value: str | None) -> tuple[str, int] | None:
    """``(release, build)`` of a .NET Framework *value* that shows its patch level, else ``None`` (pure, #6750).

    A release name (``4.8.1.0``) stays the same after the update, so it is no build. The releases that share a fix are
    one (4.7 to 4.7.2, with 4.6.2). 4.8 and 4.8.1 both start with ``4.8``: the MSRC security updates number the builds
    of 4.8 ``4.8.4xxx`` and those of 4.8.1 ``4.8.9xxx``. Any other number is on no known release.
    """
    text = str(value or "").strip().lower().removeprefix("v")
    if _DOTTED.fullmatch(text) is None:
        return None
    numbers = [int(p) for p in text.split(".")]
    if numbers[0] == 4 and len(numbers) > 3 and numbers[2] in {1, 2} and numbers[3] >= 1000:
        del numbers[2]  # ``4.8.1.9256.3`` and ``4.7.2.4101.3``: MSRC also writes the release before the build.
    if len(numbers) > 3 and tuple(numbers[:3]) in {(2, 0, 50727), (3, 0, 6920), (3, 5, 30729)} and numbers[3]:
        return f"{numbers[0]}.{numbers[1]}", numbers[3]
    if len(numbers) < 3:
        return None
    build = numbers[2]
    if numbers[:2] == [4, 7] and build >= 1000:
        return "4.7", build
    if numbers[:2] == [4, 8] and build // 1000 in {4, 9}:
        return ("4.8" if build < 5000 else "4.8.1"), build
    return None


def net_framework_fix(version: str | None, fixes: Iterable[str]) -> str | None:
    """The fix of *fixes* that decides for a .NET Framework *version*, ``None`` when none does (pure, #6750).

    The highest fix of its release, each part of a joined fix read alone. One release may have several fixes, one per
    Windows release it is part of: a build between them is on neither side for certain, so no fix decides.
    """
    own = net_framework_build(version)
    if own is None:
        return None
    parts = [part for fix in fixes for part in _DOTTED.findall(str(fix))]
    same = {known[1]: part for part in parts if (known := net_framework_build(part)) is not None and known[0] == own[0]}
    return same[max(same)] if same and not min(same) <= own[1] < max(same) else None


def net_framework_status(version: str | None, fixes: Iterable[str]) -> str:
    """:data:`NET_BELOW_FIX`, :data:`NET_FIXED`, or ``""`` when *version* does not show it (pure, #6750)."""
    own, fix = net_framework_build(version), net_framework_build(net_framework_fix(version, fixes))
    if own is None or fix is None:
        return ""
    return NET_BELOW_FIX if own[1] < fix[1] else NET_FIXED


def net_framework_versions(versions: Iterable[str]) -> list[str]:
    """The *versions* one device reports, less the release names a build answers for (pure, #6750).

    4.x is updated in place, so its build says which 4.x runs; 2.0, 3.0 and 3.5 run beside it. A name with no build
    of its side is kept: it is unknown, and the device is then never read fixed.
    """
    given = [str(v) for v in versions]
    built = {build[0][0] == "4" for v in given if (build := net_framework_build(v)) is not None}
    names = {v for v in given if _NET_RELEASE_NAME.fullmatch(v.strip().lower())}
    return [v for v in given if v not in names or v.strip().lower().startswith(("4", "v4")) not in built]


def net_framework_device_status(versions: Iterable[str], fixes: Iterable[str]) -> str:
    """:func:`net_framework_status` over every version one device reports (pure, #6750).

    One build below its fix is below; fixed only when every version is at or above its fix; else ``""``.
    """
    known = list(fixes)
    states = {net_framework_status(v, known) for v in net_framework_versions(versions)}
    if NET_BELOW_FIX in states:
        return NET_BELOW_FIX
    return NET_FIXED if states == {NET_FIXED} else ""


def fixes_of_product(value: Any) -> list[str]:
    """The fixed versions one product's entry of a case's ``fixed_versions`` holds (pure, #3954).

    A string is one fix (every case stored before #3954); a list holds one fix per release line.
    Blank and non-text values are dropped.
    """
    values = value if isinstance(value, (list, tuple)) else [value]
    out = [str(v).strip()[:100] for v in values if isinstance(v, (str, int, float)) and str(v).strip()]
    return list(dict.fromkeys(out))


def product_fixes(raw: Any) -> dict[str, list[str]]:
    """A case's stored ``fixed_versions`` as ``{product: fixes}``, every name of macOS on one product (pure, #6694).

    A map stored with both ``mac_os`` and ``macOS`` holds the release lines of one product: it reads as the first of
    those names with every line, so no stored case needs an edit. Any other product is returned as stored.
    """
    out: dict[str, list[str]] = {}
    macos: str | None = None
    for name, value in raw.items() if isinstance(raw, dict) else ():
        product, fixes = str(name or "").strip(), fixes_of_product(value)
        if not product:
            continue
        if names_macos_alone(product):
            if macos is None:
                macos = product
            else:
                product, fixes = macos, macos_line_fixes([*out[macos], *fixes])
        out[product] = fixes
    return out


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
