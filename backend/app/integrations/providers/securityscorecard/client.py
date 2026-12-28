# SPDX-License-Identifier: Apache-2.0

"""The SecurityScorecard client: the host and the headers, for the agent tools and the signals."""

from __future__ import annotations

SECURITYSCORECARD_API = "https://api.securityscorecard.io"


def build_securityscorecard_headers(api_token: str) -> dict[str, str]:
    """The one header builder, shared with the connectivity test."""
    return {
        "Authorization": f"Token {(api_token or '').strip()}",
        "Accept": "application/json",
    }
