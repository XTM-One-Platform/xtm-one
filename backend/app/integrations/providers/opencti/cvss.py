"""One effective CVSS base score: CVSS v4, then v3, then v2, with its version and source.

OpenCTI stores each CVSS version of a Vulnerability in its own field (the CVE connector maps
NVD ``cvssMetricV40`` / ``cvssMetricV31`` / ``cvssMetricV2`` to them), and GitHub advisories
give a score per version too. Every reader that turns these into one score (the CTEM case
read, the CTEM scope gate, the OpenCTI tools' entity text) goes through :func:`effective_cvss`
so they agree: the newest version that holds a score wins, and a score of 0 (written when a
source does not score a version) is no score.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, NamedTuple

#: The OpenCTI Vulnerability field of each CVSS major version, newest first.
OPENCTI_CVSS_FIELDS: tuple[tuple[str, str], ...] = (
    ("4", "x_opencti_cvss_v4_base_score"),
    ("3", "x_opencti_cvss_base_score"),
    ("2", "x_opencti_cvss_v2_base_score"),
)
#: The OpenCTI vector field of each CVSS major version, newest first.
OPENCTI_CVSS_VECTORS: tuple[tuple[str, str], ...] = (
    ("4", "x_opencti_cvss_v4_vector_string"),
    ("3", "x_opencti_cvss_vector_string"),
    ("2", "x_opencti_cvss_v2_vector_string"),
)
#: The order :func:`effective_cvss` reads the versions in.
VERSION_ORDER: tuple[str, ...] = ("4", "3", "2")

SOURCE_OPENCTI = "opencti"


class Cvss(NamedTuple):
    """An effective CVSS base score, its major version (``"4"``, ``"3"``, ``"2"``) and its source."""

    score: float | None
    version: str | None
    source: str | None


NO_CVSS = Cvss(None, None, None)


def cvss_number(value: Any) -> float | None:
    """A CVSS base score in (0, 10], ``None`` for a missing, zero, boolean or out-of-range value (pure)."""
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if 0 < number <= 10 else None


def effective_cvss(by_version: Mapping[str, Any], source: str | None) -> Cvss:
    """The score of the newest version *by_version* scores (v4, then v3, then v2), with *source* (pure).

    *by_version* maps a major version to its score; a version absent, at 0 or out of range is no
    score. :data:`NO_CVSS` when no version holds one.
    """
    for version in VERSION_ORDER:
        score = cvss_number(by_version.get(version))
        if score is not None:
            return Cvss(score, version, source)
    return NO_CVSS


def opencti_cvss(node: Mapping[str, Any]) -> Cvss:
    """The effective CVSS of an OpenCTI Vulnerability *node* (pure)."""
    return effective_cvss({version: node.get(field) for version, field in OPENCTI_CVSS_FIELDS}, SOURCE_OPENCTI)


def highest_cvss(scores: Iterable[Cvss]) -> Cvss:
    """The highest of *scores*, the first one on a tie (pure); :data:`NO_CVSS` when none is scored."""
    best = NO_CVSS
    for item in scores:
        if item.score is not None and (best.score is None or item.score > best.score):
            best = item
    return best


def opencti_cvss_lines(node: Mapping[str, Any]) -> list[str]:
    """One text line per CVSS version an OpenCTI Vulnerability holds, newest first (pure).

    ``CVSS v4: 8.4 (HIGH) CVSS:4.0/AV:N/...``; the v3 line keeps the base severity OpenCTI stores
    for it. A version with no score is left out.
    """
    vectors = dict(OPENCTI_CVSS_VECTORS)
    severities = {"4": "x_opencti_cvss_v4_base_severity", "3": "x_opencti_cvss_base_severity"}
    lines: list[str] = []
    for version, field in OPENCTI_CVSS_FIELDS:
        score = cvss_number(node.get(field))
        if score is None:
            continue
        line = f"CVSS v{version}: {score:g}"
        severity = node.get(severities.get(version, ""))
        if severity:
            line += f" ({severity})"
        vector = node.get(vectors[version])
        if vector:
            line += f" {vector}"
        lines.append(line)
    return lines
