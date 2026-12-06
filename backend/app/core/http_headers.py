# SPDX-License-Identifier: Apache-2.0

"""What an HTTP header may be called and hold: the one rule.

A name or a value outside it is not refused by the remote server: the HTTP
stack refuses to write the request, after the TLS handshake, and the server
only sees a connection that closes. So a header is checked where it is saved,
and where a connection is tested.

A header value is a credential more often than not: nothing here ever returns
one, and a name that looks like a whole header line pasted into the name field
is cut before the part that would be the value.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

from app.core.secret_refs import holds_secret_reference

#: RFC 9110 token: the characters of a header name (and of a method name).
#: Apply with ``fullmatch``: ``$`` alone also matches before a trailing newline.
HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")

_NAME_CHAR_RE = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]")
#: Longest part of a header name an error message quotes.
_QUOTED_NAME_MAX = 64


def _quoted_name(name: str) -> str:
    """*name* as an error message may show it: up to its first invalid character.

    What follows that character is not shown: in ``Authorization: Bearer ...``
    typed as a name, it is the secret.
    """
    end = next((i for i, char in enumerate(name) if not _NAME_CHAR_RE.match(char)), len(name))
    # The invalid character itself helps ("Authorization:"), when it can be read.
    shown_end = end + 1 if end < len(name) and "!" <= name[end] <= "~" else end
    shown = name[: min(shown_end, _QUOTED_NAME_MAX)]
    return f'"{shown}{"..." if len(shown) < len(name) else ""}"'


def _character_label(char: str) -> str:
    if char == " ":
        return "a space"
    if char in "\r\n":
        return "a line break"
    if char < " " or char == "\x7f":
        return "a control character"
    if char > "\x7f":
        return "a non-ASCII character"
    return f"the character '{char}'"


def header_name_problem(name: str) -> str | None:
    """Why *name* cannot be an HTTP header name, or ``None``."""
    if HEADER_NAME_RE.fullmatch(name):
        return None
    if not name:
        return "An HTTP header name cannot be empty."
    bad = next(char for char in name if not _NAME_CHAR_RE.match(char))
    return (
        f"Invalid HTTP header name {_quoted_name(name)}: it contains {_character_label(bad)}. "
        "A header name takes letters, digits and hyphens, with no colon or space "
        "(for example Authorization)."
    )


def header_value_problem(name: str, value: object) -> str | None:
    """Why *value* cannot be sent in header *name*, or ``None``; never quotes the value.

    Printable ASCII and inner tabs: the HTTP client encodes a header as ASCII,
    and refuses control characters and surrounding whitespace. A vault
    reference is not the value sent, so it is judged once resolved.
    """
    if not isinstance(value, str):
        return f"Invalid value for HTTP header {_quoted_name(name)}: it must be a string."
    if holds_secret_reference(value):
        return None
    if value != value.strip(" \t"):
        reason = "starts or ends with a space or a tab"
    else:
        bad = next((char for char in value if char != "\t" and not " " <= char <= "~"), None)
        if bad is None:
            return None
        reason = f"contains {_character_label(bad)}"
    return f"Invalid value for HTTP header {_quoted_name(name)}: it {reason}."


def headers_problem(headers: Mapping[str, object] | None) -> str | None:
    """The first reason *headers* cannot be sent, or ``None``."""
    for name, value in (headers or {}).items():
        if problem := header_name_problem(name) or header_value_problem(name, value):
            return problem
    return None
