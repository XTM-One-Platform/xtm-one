# SPDX-License-Identifier: Apache-2.0

"""Horizon3 NodeZero: autonomous pentests, their weaknesses and attack paths, 1-Click Verify and tripwires.

One GraphQL endpoint per region (``us``, ``eu``, ``au``), an API key exchanged for a one-hour token. The
stored key and the region of ``extra_config`` reach :func:`build_tools` as ``region||api_key``.

- ``_common``: login, calls, errors, and the captured secrets that are never asked for nor shown;
- ``reads``: the read tools, and a query-only GraphQL tool;
- ``writes``: the write tools; the ones that start a test wait for a person (``services/launch_consent``);
- ``webhooks``: the token header and the event of a tripwire delivery;
- ``signals``: the findings read on the CTEM schedule;
- ``retest``: the 1-Click Verify of a weakness a CTEM case holds.
"""

from __future__ import annotations

from typing import Any

from app.integrations.file_delivery import PersistFileFn
from app.integrations.signal_sources import SignalSource, register_signal_sources
from app.integrations.validation_platforms import ValidationPlatform, register_validation_platform
from app.integrations.webhook_senders import TokenSender, register_token_sender
from app.tools.base import CallableToolExecutor, ToolDefinition

from . import reads, webhooks, writes
from ._common import NodeZeroClient, region_error, request_token

register_validation_platform(
    ValidationPlatform(
        "horizon3",
        "Horizon3 NodeZero",
        module=f"{__name__}.retest",
        launch_tool="verify_nodezero_weaknesses",
    )
)

register_token_sender("horizon3", TokenSender("NodeZero", webhooks.TOKEN_HEADER, webhooks.event_key))

# #6849: off until an administrator includes them, as every source added since #2436. A tripwire alert is
# no signal: no trigger path fits it, so its webhook only starts the assignments listening to it.
register_signal_sources(
    "horizon3",
    SignalSource(
        "proven_exploitable",
        "sync",
        "The NodeZero read finds a weakness with proof of exploitation on an asset",
        default_on=False,
    ),
    SignalSource(
        "new_vulnerability",
        "sync",
        "The NodeZero read finds a weakness without proof of exploitation on an asset",
        default_on=False,
    ),
    SignalSource(
        "credential_leak",
        "sync",
        "The NodeZero read finds a credential a pentest captured and used",
        default_on=False,
    ),
    scheduled_read=f"{__name__}.signals",
)


def build_tools(
    token: str, executor: CallableToolExecutor, persist_file_fn: PersistFileFn | None = None, **_kwargs: Any
) -> list[ToolDefinition]:
    """Register the NodeZero tools of one account."""
    client = NodeZeroClient(token)
    return [*reads.register(client, executor, persist_file_fn), *writes.register(client, executor)]


async def validate_connection(region: str, api_key: str) -> tuple[bool, str]:
    """Log in, then read the account of the key: proves the key and its region."""
    if err := region_error(region):
        return False, err.removeprefix("Error: ")
    if not (api_key or "").strip():
        return False, "Enter the NodeZero API key."
    client = NodeZeroClient(f"{region or ''}||{api_key.strip()}")
    jwt, reason = await request_token(client.region, api_key.strip())
    if not jwt:
        return False, f"Login to Horizon3 NodeZero failed ({reason}). Check the API key and the region."
    result = await client.call(reads.ACCOUNT_DOCUMENT, None, "read the account")
    if result.error or result.data is None:
        return False, (result.error or "The account could not be read.").removeprefix("Error: ")
    name = str((result.data.get("session_user_account") or {}).get("name") or "").strip()
    return True, f"Connected to Horizon3 NodeZero{f' as {name}' if name else ''}."


__all__ = ["NodeZeroClient", "build_tools", "validate_connection"]
