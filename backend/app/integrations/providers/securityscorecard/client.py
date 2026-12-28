# SPDX-License-Identifier: Apache-2.0

"""The SecurityScorecard client: the host, the headers, the portfolio paths and one GET, for the agent tools and the signals."""

from __future__ import annotations

import re

import httpx

from app.integrations.http import TRANSIENT_RETRY_STATUSES, safe_request

PROVIDER = "SecurityScorecard"
SECURITYSCORECARD_API = "https://api.securityscorecard.io"

#: The portfolios the token sees.
PORTFOLIOS = "/portfolios"
#: A portfolio id goes in the path.
PORTFOLIO_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")


def build_securityscorecard_headers(api_token: str) -> dict[str, str]:
    """The one header builder, shared with the connectivity test."""
    return {
        "Authorization": f"Token {(api_token or '').strip()}",
        "Accept": "application/json",
    }


def portfolio_companies(portfolio_id: str) -> str:
    """The path of the companies of one portfolio."""
    return f"{PORTFOLIOS}/{portfolio_id}/companies"


async def get(
    client: httpx.AsyncClient, api_token: str, path: str, action: str
) -> tuple[httpx.Response | None, str | None]:
    """One GET, a transient 5xx retried: ``(response, error)``."""
    return await safe_request(
        client,
        "get",
        f"{SECURITYSCORECARD_API}{path}",
        PROVIDER,
        action,
        headers=build_securityscorecard_headers(api_token),
        retry_statuses=TRANSIENT_RETRY_STATUSES,
    )
