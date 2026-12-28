# SPDX-License-Identifier: Apache-2.0

"""The runZero client: the console URL and the headers, for the agent tools and the inventory."""

from __future__ import annotations

from urllib.parse import urlparse

DEFAULT_BASE_URL = "https://console.runzero.com"


def runzero_base_url(base_url: str) -> str:
    """The console host with no path: empty gives ``https://console.runzero.com``.

    Shared by the tools and the connectivity test. An ``http://`` URL keeps its
    scheme so the call fails visibly instead of being upgraded silently.
    """
    raw = (base_url or "").strip()
    if not raw:
        return DEFAULT_BASE_URL
    if "://" not in raw:
        raw = f"https://{raw}"
    parsed = urlparse(raw)
    if not parsed.netloc:
        return DEFAULT_BASE_URL
    return f"{parsed.scheme}://{parsed.netloc}"


def build_runzero_headers(api_token: str) -> dict[str, str]:
    """The one header builder, shared with the connectivity test."""
    return {
        "Authorization": f"Bearer {api_token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
