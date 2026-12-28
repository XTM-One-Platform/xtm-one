# SPDX-License-Identifier: Apache-2.0

"""Package names and versions as the sources write them, compared (#4207)."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any


def package_key(name: str) -> str:
    """A package name compared across ecosystems: lower case, runs of ``-``, ``_`` and ``.`` read as one ``-``."""
    return re.sub(r"[-_.]+", "-", (name or "").strip().lower())


def version_text(version: Any) -> str:
    return str(version or "").strip().lstrip("=v").strip()


def still_listed(evidence: Mapping[str, Any], software: Iterable[Mapping[str, Any]]) -> str | None:
    """The version a dependency list still holds for a finding no longer reported, ``None`` when gone or bumped (pure).

    A source dropping a vulnerability while its dependency list still holds the package at
    the version the finding was recorded on is the same contradiction as a wrong ``fixed``.
    """
    package = package_key(str(evidence.get("affected_package") or ""))
    version = version_text(evidence.get("installed_version"))
    if not package:
        return None
    for row in software:
        listed = version_text(row.get("version"))
        if package_key(str(row.get("product") or "")) == package and (not version or listed == version):
            return listed or "unknown"
    return None
