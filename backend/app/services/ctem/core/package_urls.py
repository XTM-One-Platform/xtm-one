# SPDX-License-Identifier: Apache-2.0

"""Package URLs (PURL)."""

from __future__ import annotations

from urllib.parse import unquote


def purl_parts(purl: str | None) -> tuple[str, str]:
    """``(base, version)`` of a PURL: ``pkg:type/namespace/name`` lower-cased, and its version.

    Qualifiers and subpath are left out; a value that is not a PURL answers ``("", "")``.
    """
    text = (purl or "").strip()
    if not text.lower().startswith("pkg:"):
        return "", ""
    text = text.split("#", 1)[0].split("?", 1)[0]
    base, _, version = text.rpartition("@") if "@" in text[4:] else (text, "", "")
    if not base.lower().startswith("pkg:") or "/" in version or base.endswith("/"):
        base, version = text, ""  # an unencoded scope (pkg:npm/@babel/core) is not a version
    return unquote(base).lower().rstrip("/"), unquote(version).strip()
