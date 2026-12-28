# SPDX-License-Identifier: Apache-2.0

"""The page of an XTM One finding in OpenAEV, when OpenAEV holds the same finding (the finding page's pivot).

OpenAEV keeps one CVE finding per CVE and asset (``POST /api/findings/search``, ``finding_type`` ``cve``,
``finding_value`` the CVE, ``finding_assets`` its assets), whether XTM One pushed it there (#4647) or one of
OpenAEV's own injects found it. The same finding is the one whose value is the finding's CVE and whose assets name
the inventory asset the XTM One finding sits on (``asset_name``), read as the viewing user (their OpenAEV rights
apply): links only, no fact.

:func:`openaev_finding_url` gives that page, or ``None``: not a CVE finding, no asset name, OpenAEV not connected,
no finding on that asset, any failed read. No link is better than a guessed one, and the finding page never fails
on it. Answers are kept a few minutes per user and finding, so a page reload does not call OpenAEV again.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.providers.openaev import cve_findings

logger = logging.getLogger(__name__)

#: Seconds an answer (a link or none) is kept per user and finding, and the most answers kept.
CACHE_SECONDS = 300
CACHE_SIZE = 512
_cache: dict[tuple[str, str], tuple[float, str | None]] = {}
_CVE = re.compile(r"^CVE-\d{4}-\d{4,}$", re.IGNORECASE)


def cve_of(finding: dict[str, Any]) -> str:
    """The CVE a finding is about (upper case), or ``""`` (pure)."""
    for value in (finding.get("finding_key"), finding.get("main_value")):
        text = str(value or "").strip().upper()
        if _CVE.match(text):
            return text
    return ""


def _remember(key: tuple[str, str], url: str | None) -> str | None:
    if len(_cache) >= CACHE_SIZE:
        _cache.pop(next(iter(_cache)))
    _cache[key] = (time.monotonic() + CACHE_SECONDS, url)
    return url


async def openaev_finding_url(db: AsyncSession, finding: dict[str, Any], user_id: str) -> str | None:
    """The page of *finding* (a :func:`exposure_findings.get_finding` row) in OpenAEV for *user_id*, or ``None``."""
    finding_id = str(finding.get("id") or "")
    cve = cve_of(finding)
    asset_name = str(finding.get("asset_name") or "").strip()
    if not finding_id or not cve or not asset_name or not user_id:
        return None
    key = (user_id, finding_id)
    held = _cache.get(key)
    if held is not None and held[0] > time.monotonic():
        return held[1]
    try:
        url = await _lookup(db, user_id, cve, asset_name)
    except Exception as exc:  # the finding page never fails on a link
        logger.info("OpenAEV finding link unreadable: %s", exc)
        url = None
    return _remember(key, url)


async def _lookup(db: AsyncSession, user_id: str, cve: str, asset_name: str) -> str | None:
    from app.integrations.providers.openaev._common import _api, aev_ui_url
    from app.services.ctem_metrics_collector import _user_creds
    from app.services.inventory.asset_links import safe_http_url

    # release=False: the route still reads nothing after, but a GET never commits a session under its caller.
    creds = await _user_creds(db, user_id, "openaev", release=False)
    if creds is None:
        return None
    base_url, headers = creds
    resp, err = await _api(
        base_url, headers, "post", cve_findings.SEARCH_PATH, "search CVE findings", json=cve_findings.search_body(cve)
    )
    if err or resp is None:
        return None
    body = resp.json() or {}
    found = cve_findings.matching_id(body.get("content") if isinstance(body, dict) else None, cve, asset_name)
    return safe_http_url(aev_ui_url(base_url, "finding", found)) if found else None
