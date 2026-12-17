# SPDX-License-Identifier: Apache-2.0

"""Carta: the company's cap table, equity and valuations as tools.

One integration per Carta app (company settings > API access): the app's
client id and client secret are exchanged for a bearer (OAuth 2.0 client
credentials, the full company account, not a user). The tools read the
Issuer API (issuers, cap table, share classes, stakeholders, securities,
409A valuations, exercises, transactions); the one documented write, a draft
option grant, asks a person on every call and a read-only binding withholds it.

``_client.py``: credential, environments, bearer and pacing. ``_tools.py``:
the operation table and sanitising.
"""

from __future__ import annotations

from typing import Any

from app.tools.base import CallableToolExecutor, ToolDefinition

from ._client import (
    DEFAULT_ENVIRONMENT,
    DEFAULT_SCOPES,
    ENVIRONMENTS,
    PROVIDER,
    CartaClient,
    build_carta_token,
    parse_carta_token,
    token_from_config,
)
from ._tools import build_operation_tools, operations

__all__ = [
    "DEFAULT_ENVIRONMENT",
    "DEFAULT_SCOPES",
    "ENVIRONMENTS",
    "build_carta_token",
    "build_tools",
    "operations",
    "parse_carta_token",
    "token_from_config",
    "validate_connection",
]


async def validate_connection(token: str) -> tuple[bool, str]:
    """Test Connection: sign in and list the issuers the app reaches. Never echoes a secret."""
    creds = parse_carta_token(token)
    missing = creds.missing()
    if missing:
        return False, f"Missing {', '.join(missing)}."
    resp, err = await CartaClient(creds).request("GET", "/issuers", "list the issuers", params={"pageSize": 10})
    if err or resp is None:
        return False, (err or "No answer").removeprefix("Error: ")
    data: dict[str, Any] = resp.data if isinstance(resp.data, dict) else {}
    raw = data.get("issuers")
    issuers = raw if isinstance(raw, list) else []
    names = [str(i.get("legalName") or i.get("name") or i.get("id")) for i in issuers if isinstance(i, dict)]
    if not names:
        return True, f"{PROVIDER} ({creds.environment}) is connected; the app reaches no issuer yet"
    return True, f"{PROVIDER} ({creds.environment}) is connected to {', '.join(names[:3])}"


def build_tools(token: str, executor: CallableToolExecutor, **kwargs: Any) -> list[ToolDefinition]:
    """Every Carta tool for the compound token.

    The tools are built whatever the credential holds; a missing part is
    named at call time, so a half-configured integration says what to fix.
    """
    return build_operation_tools(CartaClient(parse_carta_token(token)), executor)
