# SPDX-License-Identifier: Apache-2.0

"""CTEM Cases: one comparison form for the name of an installed program (#6720, pure).

Two sources write one program differently: Microsoft Defender says ``nodejs`` and ``visual_studio_code``, a case
or Intune ``Node.js`` and ``Visual Studio Code``. The separators of a program's name (a space, ``_``, ``-``,
``.``) are how a source writes it, never what it names, so they are left out of the comparison, except where they
do say something:

- between two digits (``Windows 1.1`` is not ``Windows 11``, ``Python 3.12`` is not ``Python 312``);
- a dot that opens a word (``.NET`` is not ``net``).

Any other sign stays (``Notepad++``, ``C#``). Never used for a package of a registry (npm, PyPI, Maven): there the
separator is part of the name, and ``crossenv`` is not ``cross-env``. Each caller says which of the two it compares.
"""

from __future__ import annotations

import re
from functools import lru_cache

_SEPARATORS = re.compile(r"[\s_.\-]+")
#: A space that does not stand between two digits.
_JOINING_SPACE = re.compile(r"(?<!\d) | (?!\d)")


@lru_cache(maxsize=65536)
def program_words(name: str) -> str:
    """*name* case folded, its separators written as one space, the ones that say something kept."""
    text = " ".join(name.split()).casefold()

    def fold(match: re.Match[str]) -> str:
        gap, start, end = match[0], match.start(), match.end()
        if end == len(text):
            return ""
        if start and text[start - 1].isdigit() and text[end].isdigit():
            return "." if "." in gap else " "
        if gap.endswith(".") and (not start or len(gap) > 1):
            return " ." if start else "."
        return " " if start else ""

    return _SEPARATORS.sub(fold, text)


def program_key(name: str) -> str:
    """The form two names of one program share: :func:`program_words` with no space left but between two digits."""
    return joined(program_words(name))


def joined(words: str) -> str:
    """:func:`program_key` of *words* that :func:`program_words` already wrote, whole or cut at a space."""
    return _JOINING_SPACE.sub("", words)
