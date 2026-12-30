# SPDX-License-Identifier: Apache-2.0

"""The CISA KEV and FIRST EPSS scores of the CVEs a source read names without them (#5380)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from app.services.ctem.assets import public_scores
from app.services.ctem.sources.scanner_findings import CVE_ID

#: #5380: the distinct CVEs of one Defender read scored with CISA KEV and FIRST EPSS.
MAX_SCORED_CVES = 5_000


async def kev_and_epss(
    http: Any, cves: Sequence[str], *, kev_feed: str, epss_api: str
) -> tuple[frozenset[str] | None, dict[str, float]]:
    """#5380: the CVEs in CISA KEV (``None``: catalog unread) and the FIRST EPSS of *cves* (never raises).

    The sources the Vulnerability Intelligence integration reads, so a Defender finding carries the KEV and EPSS
    a GitHub advisory carries; a source that does not answer leaves its scores unknown.
    """
    asked = list(dict.fromkeys(c for c in cves if CVE_ID.match(c)))[:MAX_SCORED_CVES]
    if not asked:
        return None, {}
    kev = await public_scores.kev_catalog(http, kev_feed)
    epss, _answered = await public_scores.epss_scores(http, epss_api, asked)
    return kev, epss


def with_cve_scores(
    records: dict[str, list[dict[str, Any]]], kev: frozenset[str] | None, epss: Mapping[str, float]
) -> None:
    """#5380: each Defender record gets ``kev`` (when the catalog was read) and ``epss`` (when scored), in place."""
    for items in records.values():
        for record in items:
            cve = str(record.get("cve_id") or "").upper()
            if kev is not None:
                record["kev"] = cve in kev
            if cve in epss:
                record["epss"] = epss[cve]
