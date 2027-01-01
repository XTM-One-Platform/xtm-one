# SPDX-License-Identifier: Apache-2.0

"""A name that carries a product's name and goes on with other product words is another product (#7547).

``Edge Game Assist`` is no Edge and ``Visual Studio Code`` no Visual Studio: each has its own numbering, so its version
says nothing against the other's fix. The rule is on the words alone, never on a list of products: what follows the
name is either a qualifier (a version, an architecture, a language, a platform, an edition, a release channel) or the
name of something else.
"""

from __future__ import annotations

import re
from functools import lru_cache

from app.services.inventory import systems

_WORD = re.compile(r"[a-z0-9]+")
#: An aside (``(x64 en-US)``) qualifies the product, unless it says a kind of add-on.
_ASIDE = re.compile(r"\(([^()]*)\)")
_ADD_ON_WORDS: frozenset[str] = frozenset(
    {"add", "addin", "addon", "component", "extension", "module", "plugin", "theme"}
)
#: Architecture words a device inventory appends to a product name (``Mozilla Firefox (x64 en-US)``, #2748).
ARCHITECTURE_WORDS: frozenset[str] = frozenset(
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
#: #3198: the edition words that close a product's own name (``NGINX Open Source``, ``Redis Community
#: Edition``): a one-word label that is the product word before them still names the product.
EDITION_WORDS: frozenset[str] = frozenset(
    {"community", "edition", "enterprise", "free", "lts", "open", "oss", "pro", "professional", "source", "standard"}
)
_OTHER_EDITION_WORDS: frozenset[str] = frozenset(
    {"datacenter", "education", "esr", "essentials", "evaluation", "home", "light", "lite", "ltsc", "personal", "plus"}
    | {"portable", "premium", "starter", "trial", "ultimate"}
)
_CHANNEL_WORDS: frozenset[str] = frozenset(
    {"alpha", "beta", "canary", "dev", "insider", "insiders", "nightly", "preview", "stable"}
)
_LANGUAGE_WORDS: frozenset[str] = frozenset(
    {"arabic", "chinese", "czech", "danish", "dutch", "english", "finnish", "french", "german", "greek", "hebrew"}
    | {"hungarian", "italian", "japanese", "korean", "multilingual", "norwegian", "polish", "portuguese", "russian"}
    | {"spanish", "swedish", "turkish", "ukrainian"}
)
#: Words that join a qualifier to the name, or say how the same product ships (``Node.js``, ``MySQL Server``).
_JOINING_WORDS: frozenset[str] = frozenset(
    {"and", "based", "bit", "by", "for", "js", "runtime", "server", "systems", "the", "version"}
)
_QUALIFIERS: frozenset[str] = frozenset().union(
    ARCHITECTURE_WORDS,
    EDITION_WORDS,
    _OTHER_EDITION_WORDS,
    _CHANNEL_WORDS,
    _LANGUAGE_WORDS,
    _JOINING_WORDS,
    systems.PLATFORM_WORDS,
)
#: The words that introduce a number of the release. ``Update`` names a product as often (``Edge Update 1.3``), so it
#: counts between two numbers only (``8 Update 381``).
_NUMBERED = re.compile(
    r"\b(?:service pack|build|patch|release|rev|revision|ver)\.?\s+(?=v?\d)|(?<=\d)\s+update\s+(?=\d)"
)
#: A dotted version closes the name: what follows says which part of that product was installed
#: (``ASP.NET Core 7.0.7 - Shared Framework``). A bare number does not (``Visual Studio 2010 Tools for Office``).
_DOTTED = re.compile(r"v?\d+\.\d.*")
#: A number, a release id or a servicing tag, or a commit id. ``3D`` is a word of a name.
_RELEASE = re.compile(
    r"[<>=~^]*(?:v?\d+(?:[+~:_-]\d+)*|\d+h\d+|b\d{4,}|(?:cu|r|rc|rev|sp|u|v)\d+)"
    r"|(?=[a-f]*\d)(?=\d*[a-f])[0-9a-f]{7,40}"
)
_REGION = re.compile(r"[a-z]{2,3}-(?:[a-z]{2}|[a-z]{4}|\d{3})")


@lru_cache(maxsize=65536)
def _read(label: str) -> tuple[tuple[tuple[str, bool], ...], frozenset[str]]:
    """Each word of *label* in order, with whether it is a word of a product name, and the words of an add-on aside."""
    text = label.lower()
    asides = [_WORD.findall(aside) for aside in _ASIDE.findall(text)]
    added = frozenset(word for words in asides if not _ADD_ON_WORDS.isdisjoint(words) for word in words)
    out: list[tuple[str, bool]] = []
    closed = False
    for piece in _NUMBERED.sub(" ", _ASIDE.sub(" ", text)).split():
        token = piece.strip("()[]{},;")
        closed = closed or _DOTTED.fullmatch(token.lstrip("<>=~^")) is not None
        qualifies = closed or token in _QUALIFIERS or _RELEASE.fullmatch(token) or _REGION.fullmatch(token)
        for word in _WORD.findall(token):
            out.append((word, not (qualifies or word.isdigit() or word in _QUALIFIERS)))
    return tuple(out), added


def words_after(name: tuple[str, ...], label: str) -> frozenset[str]:
    """The product words *label* adds to *name*, after its words or between them; empty when it is that product (pure).

    The words of *name* that *label* leaves out (a vendor) are passed over. Empty when *label* holds none of them.
    What follows a name's first word is not read when that word opens the label: it is most often the vendor, then its
    company form or its suite (``Google LLC Google Chrome``, ``Microsoft Office Word``).
    """
    words, added = _read(label)
    first: dict[str, int] = {}
    for at, (word, _own) in enumerate(words):
        first.setdefault(word, at)
    held = sorted({first[word] for word in name if word in first})
    if not held:
        return frozenset()
    opens = not any(own for _word, own in words[: held[0]])
    start = held[1] if opens and len(held) > 1 else held[0]
    return (added | {word for word, own in words[start + 1 :] if own}) - set(name)


def is_whole_name(name: tuple[str, ...], label: str) -> bool:
    """Whether *name* and *label* say the same product words, a vendor in front of either apart (pure).

    ``edge webview2 runtime`` is the whole of ``Microsoft Edge WebView2 Runtime``; ``code`` is a word cut from
    ``Microsoft Visual Studio Code``, and ``visual studio code extensions`` is a longer product than it.
    """
    words, added = _read(label)
    left = [word for word, own in words[1:] if own and word not in name]
    said = added | {word for word, _own in words}
    start = next((at for at, word in enumerate(name) if word in said), len(name))
    missing = [word for word in name[start:] if word not in said and word not in _QUALIFIERS]
    return bool(words) and not left and not missing and added <= set(name)
