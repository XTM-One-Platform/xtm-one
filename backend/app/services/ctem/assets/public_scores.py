# SPDX-License-Identifier: Apache-2.0

"""The public CISA KEV and FIRST EPSS data on CVEs (#5380), and the scope gate's read of them (#7338).

Every module is optional: a score no connected module holds is read here, so a platform with no OpenCTI and no
OpenCRQ decides its CVE signals. Nothing here raises: a platform with no internet access gets no score, and the
policy's ``missing_score`` applies.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Sequence
from typing import Any, Final
from urllib.parse import quote

from app.core.egress import egress_client

logger = logging.getLogger(__name__)

KEV_FEED_URL: Final = "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json"
EPSS_BASE: Final = "https://api.first.org/data/v1/epss"

#: The CVEs per EPSS call.
EPSS_BATCH: Final = 100
#: How the gate names these scores (``policy_checks[].source``).
SOURCE: Final = "public"
#: Seconds a KEV catalog is served for: CISA publishes a few times a week, and the file is over 1 MB.
KEV_CACHE_SECONDS: Final = 6 * 3600.0
#: Seconds a feed that did not answer is not asked again, so a platform with no internet access does not
#: spend a timeout per signal.
UNREACHABLE_SECONDS: Final = 600.0

LOOKUP_READ: Final = "read"
LOOKUP_FAILED: Final = "the public KEV and EPSS data did not answer"

_kev_cache: list[tuple[float, frozenset[str]]] = []
_unreachable: dict[str, float] = {}


def forget() -> None:
    """Drop what this process holds of the feeds (tests)."""
    _kev_cache.clear()
    _unreachable.clear()


async def feed_json(http: Any, url: str) -> Any:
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


async def kev_catalog(http: Any, url: str) -> frozenset[str] | None:
    """The CVEs of the CISA KEV catalog, upper case; ``None`` when it was not read."""
    feed = await feed_json(http, url)
    listed = feed.get("vulnerabilities") if isinstance(feed, dict) else None
    if not isinstance(listed, list):
        return None
    return frozenset(str((e or {}).get("cveID") or "").upper() for e in listed if isinstance(e, dict))


async def epss_scores(http: Any, url: str, cves: Sequence[str]) -> tuple[dict[str, float], bool]:
    """The FIRST EPSS of *cves* by upper-case id, and whether every call answered (it stops at the first that did not)."""
    epss: dict[str, float] = {}
    for start in range(0, len(cves), EPSS_BATCH):
        body = await feed_json(http, f"{url}?cve={quote(','.join(cves[start : start + EPSS_BATCH]))}")
        if not isinstance(body, dict):
            return epss, False
        for row in body.get("data") or []:
            row = row if isinstance(row, dict) else {}
            try:
                score = float(str(row.get("epss")))
            except ValueError:
                continue
            if 0 <= score <= 1:
                epss[str(row.get("cve") or "").upper()] = score
    return epss, True


def _resting(url: str) -> bool:
    since = _unreachable.get(url)
    return since is not None and time.monotonic() - since < UNREACHABLE_SECONDS


def _answered(url: str, ok: bool) -> None:
    if ok:
        _unreachable.pop(url, None)
    else:
        _unreachable[url] = time.monotonic()


async def public_scores(cves: Sequence[str], *, timeout: float) -> tuple[tuple[float | None, bool], str]:
    """#7338: ``((highest EPSS, any CVE in KEV), how the read went)`` for the CVEs of one signal; never raises.

    ``read`` only when both feeds answered: a CVE EPSS does not score is then unscored, not unread.
    """
    asked = list(dict.fromkeys(str(c).strip().upper() for c in cves))
    if not asked:
        return (None, False), LOOKUP_READ
    now = time.monotonic()
    kev = next((held for at, held in _kev_cache if now - at < KEV_CACHE_SECONDS), None)
    epss: dict[str, float] = {}
    scored = False
    try:
        async with egress_client(timeout=timeout) as http:
            if kev is None and not _resting(KEV_FEED_URL):
                kev = await kev_catalog(http, KEV_FEED_URL)
                _answered(KEV_FEED_URL, kev is not None)
                if kev is not None:
                    _kev_cache[:] = [(time.monotonic(), kev)]
            if not _resting(EPSS_BASE):
                epss, scored = await epss_scores(http, EPSS_BASE, asked)
                _answered(EPSS_BASE, scored)
    except Exception as exc:  # the gate never fails on a public feed
        logger.info("Public CVE scores not read: %s", type(exc).__name__)
    found = (max(epss.values()) if epss else None, bool(kev and kev.intersection(asked)))
    return found, LOOKUP_READ if scored and kev is not None else LOOKUP_FAILED
