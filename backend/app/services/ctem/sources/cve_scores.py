# SPDX-License-Identifier: Apache-2.0

"""The CISA KEV and FIRST EPSS scores of the CVEs a source read names without them (#5380)."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import quote

from app.services.ctem.sources.scanner_findings import CVE_ID

logger = logging.getLogger(__name__)

#: #5380: the distinct CVEs of one Defender read scored with CISA KEV and FIRST EPSS, and the CVEs per EPSS call.
MAX_SCORED_CVES = 5_000
EPSS_BATCH = 100


async def _json(http: Any, url: str) -> Any:
    """The JSON body of a GET on *url*, ``None`` on any failure (#5380; never raises).

    Redirects followed and the platform User-Agent sent per request, as the Vulnerability Intelligence
    reader asks the same feeds, so a CDN redirect or a default-UA refusal never leaves the scores unknown.
    """
    from app.integrations.http import PLATFORM_USER_AGENT

    try:
        resp = await http.get(
            url,
            headers={"Accept": "application/json", "User-Agent": PLATFORM_USER_AGENT},
            follow_redirects=True,
        )
        return resp.json() if getattr(resp, "status_code", 0) == 200 else None
    except Exception as exc:  # a score source that fails leaves the scores unknown, never the read
        logger.info("CVE score read failed: %s", type(exc).__name__)
        return None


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
    feed = await _json(http, kev_feed)
    listed = (feed or {}).get("vulnerabilities") if isinstance(feed, dict) else None
    kev = (
        frozenset(str((e or {}).get("cveID") or "").upper() for e in listed if isinstance(e, dict))
        if isinstance(listed, list)
        else None
    )
    epss: dict[str, float] = {}
    for start in range(0, len(asked), EPSS_BATCH):
        body = await _json(http, f"{epss_api}?cve={quote(','.join(asked[start : start + EPSS_BATCH]))}")
        if not isinstance(body, dict):
            break  # EPSS unreachable: the rest is not asked
        for row in body.get("data") or []:
            row = row if isinstance(row, dict) else {}
            try:
                score = float(str(row.get("epss")))
            except ValueError:
                continue
            if 0 <= score <= 1:
                epss[str(row.get("cve") or "").upper()] = score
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
