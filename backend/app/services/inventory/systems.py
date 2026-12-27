# SPDX-License-Identifier: Apache-2.0

"""Inventory: the operating systems an asset's ``os_family`` holds, and the names sources write them under (pure, #6750).

:data:`SYSTEMS` is the one place that knows these names. It normalises what a source writes, as the inventory stores
it. Every reader asks which system a name is (:func:`named`) and applies one rule to all of them: no caller tests for
one system.
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import NamedTuple


class System(NamedTuple):
    #: The ``os_family`` the inventory stores.
    family: str
    #: Its names: lower case, words apart, no version, no publisher.
    names: tuple[str, ...]
    #: Who publishes it: a name behind another publisher is another product (Cisco's ``ios``).
    publishers: tuple[str, ...]
    #: The names of its server edition, a product of its own.
    servers: tuple[str, ...] = ()
    #: Words that name it only where a platform is expected (``for mac``, a device's ``darwin``).
    platform_words: tuple[str, ...] = ()
    #: Its names another publisher uses too: they name it only behind its own publisher, or in a CPE.
    shared: tuple[str, ...] = ()
    #: Whether its devices report one numbering. The distributions built on one kernel each have their own, so no
    #: product name is that system (:func:`named`): ``linux`` is a kernel or a family, whose version a device's OS
    #: version does not say.
    one_numbering: bool = True
    #: Whether the publisher's name alone stands for a family too, left out by those who write its products
    #: (``Office 2019`` for Microsoft Office).
    publisher_family: bool = False


SYSTEMS: tuple[System, ...] = (
    System(
        "macOS",
        ("macos", "mac os", "mac os x", "os x", "osx", "macosx"),
        ("apple",),
        platform_words=("mac", "darwin"),
        publisher_family=True,
    ),
    System(
        "Windows",
        ("windows",),
        ("microsoft",),
        servers=("windows server",),
        platform_words=("win",),
        publisher_family=True,
    ),
    System("Linux", ("linux",), ("gnu", "linux"), one_numbering=False),
    System("Android", ("android",), ("google",)),
    System("iOS", ("ios", "iphone os"), ("apple",), shared=("ios",)),
    System("iPadOS", ("ipados",), ("apple",)),
    System("ChromeOS", ("chromeos", "chrome os"), ("google",)),
)

#: What may follow a system's name and still name it (``Windows 11 Version 25H2``, ``for x64-based Systems``, ``(Server
#: Core installation)``): a release, a build, an edition or an architecture. Any other word names another product.
_TAIL = re.compile(
    r"\d+(?:\.\d+)*|\d{2}h\d|r\d|sp\d|version|edition|ltsc|ltsb|for|based|systems|"
    r"(?:x64|x86|arm64|32-bit|64-bit)(?:-based)?|enterprise|pro|professional|home|education|iot|core|"
    r"installation|datacenter|standard|workstations?"
)
_SERVER = "server"
_RELEASE = re.compile(r"\d+(?:\.\d+)*")
_SERVICE = re.compile(r"r\d")
_LONG_NUMBER = re.compile(r"\d{4,}")


class Named(NamedTuple):
    """An operating system a name says, whatever the source that writes it."""

    family: str
    #: Whether it is the server edition.
    server: bool = False
    #: The release it says (``11``, ``2012 r2``, ``26.5``), ``""`` when it says none. A build is no release.
    release: str = ""
    #: Whether it says the system and nothing else.
    bare: bool = False


def key(text: object) -> str:
    """*text* as these names compare: lower case, one space between words, an underscore being one."""
    return " ".join(str(text or "").lower().replace("_", " ").split())


def _names(system: System) -> tuple[str, ...]:
    return (*system.names, *system.servers)


@lru_cache(maxsize=65536)
def named(name: str | None) -> Named | None:
    """The operating system *name* (or an ``o`` part CPE) names, ``None`` for any other product.

    ``mac_os``, ``Apple macOS 26.5`` and ``Windows Server 2025 (Server Core installation)`` name one. ``Windows
    Defender``, ``macOS Server`` and Cisco's ``ios`` do not. A closing range (``macOS (< 26.7.2)``) is left out.
    """
    text = str(name or "").strip().lower()
    vendor = ""
    if text.startswith("cpe:"):
        parts = text.removeprefix("cpe:2.3:").removeprefix("cpe:/").split(":")
        if len(parts) < 3 or parts[0] != "o":
            return None
        vendor, text = key(parts[1]), parts[2]
    words = re.sub(r"[()\[\],]", " ", key(text)).split()
    cut = next((n for n, word in enumerate(words) if word[0] in "<>="), len(words))
    words = words[:cut]
    if vendor:
        return _read(words, vendor)
    return (_read(words[1:], words[0]) if len(words) > 1 else None) or _read(words, "")


def _read(words: list[str], publisher: str) -> Named | None:
    for size in range(len(words), 0, -1):
        said = " ".join(words[:size])
        for system in SYSTEMS:
            if said not in _names(system) or (publisher and publisher not in system.publishers):
                continue
            if not system.one_numbering:
                return None
            if said in system.shared and not publisher:
                return None
            tail = words[size:]
            if not all(_TAIL.fullmatch(word) or (word == _SERVER and system.servers) for word in tail):
                return None
            server = said in system.servers or _SERVER in tail
            return Named(system.family, server, _release(tail), not tail and not server)
    return None


def _release(tail: list[str]) -> str:
    number = next((word for word in tail if _RELEASE.fullmatch(word)), "")
    if not number or (number.count(".") > 1 and _LONG_NUMBER.search(number)):
        return ""
    service = [word for word in tail if _SERVICE.fullmatch(word)][:1]
    return " ".join([number, *service])


def family_of(name: str | None) -> str | None:
    """The ``os_family`` *name* names, else ``None``."""
    found = named(name)
    return found.family if found else None


def bare(name: str | None) -> str | None:
    """The ``os_family`` *name* names when it says no release, version nor edition, else ``None``."""
    found = named(name)
    return found.family if found and found.bare else None


def same(one: str | None, other: str | None) -> bool:
    """Whether two names are one operating system: a name with no release is every release of it.

    A server edition and the other releases are two products, and so are two releases (``11`` and ``10``).
    """
    left, right = named(one), named(other)
    if left is None or right is None or left.family != right.family:
        return False
    if left.bare or right.bare:
        return True
    return left.server == right.server and ("" in (left.release, right.release) or left.release == right.release)


@lru_cache(maxsize=64)
def names_of(family: str) -> tuple[str, ...]:
    """Every name a source writes *family* under, behind its publisher or not, its words apart or joined by ``_``."""
    out: list[str] = []
    for system in SYSTEMS:
        if system.family == family:
            for prefix in ("", *(p + joint for p in system.publishers for joint in (" ", "_"))):
                for name in system.names:
                    out += [prefix + name, prefix + name.replace(" ", "_")]
    return tuple(dict.fromkeys(out))


def published_by(family: str, vendor: str | None) -> bool:
    """Whether *vendor* publishes *family*, or is not said."""
    first = key(vendor).split(" ")[0]
    return not first or any(first in system.publishers for system in SYSTEMS if system.family == family)


#: The names that say a whole system or its publisher, never one product: ``windows``, ``microsoft windows``, ``apple``.
#: ``unix`` says a family of systems, none of which an ``os_family`` holds.
FAMILY_WORDS: frozenset[str] = frozenset(
    word
    for system in SYSTEMS
    for word in (
        *system.names,
        *(system.publishers if system.publisher_family else ()),
        *(f"{p} {n}" for p in system.publishers for n in system.names if n not in system.shared),
    )
) | {"unix"}
#: The words that open the name of a system or of one of its releases, its publisher left out.
_HEADS: tuple[str, ...] = tuple(name + " " for system in SYSTEMS for name in system.names)
_PUBLISHERS: tuple[str, ...] = tuple(p + " " for system in SYSTEMS for p in system.publishers if p not in system.names)


def without_publisher(name: str) -> str:
    """*name* without the publisher a source writes first (``Microsoft Windows 11`` is ``Windows 11``)."""
    low = name.lower()
    return name[len(next((p for p in _PUBLISHERS if low.startswith(p)), "")) :]


def opens_with_system(text: str) -> bool:
    """Whether *text* (folded) opens with a system's name, behind its publisher or not, and goes on (``windows 10``)."""
    lead = next((p for p in _PUBLISHERS if text.startswith(p)), "")
    return text[len(lead) :].startswith(_HEADS)


#: One word names a platform after ``for`` (``google chrome for linux``, ``litellm_for_mac``).
PLATFORM_WORDS: tuple[str, ...] = tuple(
    word for system in SYSTEMS for word in (*system.names, *system.platform_words) if " " not in word
)
_IN_TEXT: tuple[tuple[re.Pattern[str], str, bool], ...] = tuple(
    (re.compile(rf"(?<![a-z0-9]){name.replace(' ', '[ _]')}(?![a-z0-9])"), system.family, name in system.shared)
    for system in SYSTEMS
    for name in system.names
)


def platforms_in(text: str | None, *, cpe_field: bool = False) -> set[str]:
    """The families a text names as whole words. A shared name counts in the target field of a CPE only."""
    low = str(text or "").strip().lower()
    return {family for pattern, family, shared in _IN_TEXT if (cpe_field or not shared) and pattern.search(low)}


def says_shared_name(text: str | None) -> bool:
    """Whether *text* says a name two publishers use (``iOS and iPadOS``, ``Cisco IOS``): which one is not known."""
    low = str(text or "").strip().lower()
    return any(shared and pattern.search(low) for pattern, _family, shared in _IN_TEXT)


@lru_cache(maxsize=4096)
def platform(value: str | None) -> str | None:
    """The family a platform value of a source is (``MacOS``, ``darwin``, ``win``), ``None`` when it is none alone."""
    text = key(value)
    return next((s.family for s in SYSTEMS if text in (*_names(s), *s.platform_words)), None) or bare(text)


def reported(os_family: str | None) -> str | None:
    """The one family a device's reported ``os_family`` names (``Mac OS X``, ``Darwin Kernel``), else ``None``."""
    text = key(os_family)
    found = platforms_in(text, cpe_field=True) or {
        system.family for system in SYSTEMS for word in system.platform_words if word in text.split()
    }
    return next(iter(found)) if len(found) == 1 else None


def one_numbering(family: str | None) -> bool:
    """Whether the ``os_version`` of the devices of *family* is on one numbering, so a fix of it compares."""
    return any(system.one_numbering for system in SYSTEMS if system.family == family)


def of_product(product: str, vendor: str = "", cpe: str = "") -> str | None:
    """The family *product* (and *vendor*) or an ``o`` part *cpe* names, else ``None`` (#4602).

    ``Mac OS X``, ``Apple macOS 27`` and ``cpe:2.3:o:apple:macos`` name ``macOS``. ``Windows Terminal`` names no
    system, nor does ``ios`` published by Cisco. A closing version number is left out.
    """
    if cpe.strip():
        parts = cpe.strip().lower().split(":")
        if len(parts) < 5 or parts[2] != "o":
            return None
        vendor, product = parts[3], parts[4]
    words = key(product).split()
    while words and words[-1].replace(".", "").isdigit():
        words.pop()
    publishers = {p for system in SYSTEMS for p in system.publishers}
    if len(words) > 1 and words[0] in publishers:
        vendor = vendor if vendor.strip() else words[0]
        words = words[1:]
    said, publisher = " ".join(words), key(vendor)
    return next(
        (s.family for s in SYSTEMS if said in every_name(s.family) and (not publisher or publisher in s.publishers)),
        None,
    )


@lru_cache(maxsize=64)
def every_name(family: str) -> frozenset[str]:
    """Every word or name ``os_family`` may hold for *family*, its publisher before it or not."""
    return frozenset(
        name
        for system in SYSTEMS
        if system.family == family
        for name in (
            *_names(system),
            *system.platform_words,
            *(f"{p} {n}" for p in system.publishers for n in system.names),
        )
    )
