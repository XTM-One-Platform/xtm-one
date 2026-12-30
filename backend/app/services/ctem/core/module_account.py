# SPDX-License-Identifier: Apache-2.0

"""The state of a module for a read: connected or not, and whether one identity has an account on it (#7323).

Every module is optional. One that is not connected (:func:`module_connected`) settles the reads it would have
answered: nothing waits for it, and its absence is no fault. The account is the module's own answer to "who am I",
read by the preflight of the per-user stage runs (#2042) and by the reads the platform takes for itself. Anything
but a clear "no account" answer is unknown, and an unknown identity is used: a read never stops on a guess.
"""

from __future__ import annotations

import logging
from typing import Final, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.egress import egress_client
from app.core.utils import format_exception_message

logger = logging.getLogger(__name__)

AccountState = Literal["present", "missing", "unknown"]

#: Seconds one identity read may take.
_PROBE_TIMEOUT_SECS: Final = 8.0

#: Substrings of an OpenCTI GraphQL error meaning the identity is not known.
_OCTI_NO_ACCOUNT_MARKERS: Final = ("auth_required", "you must be logged in", "forbidden_access")


async def module_connected(db: AsyncSession, module: str) -> bool:
    """Whether *module* is connected. A state that cannot be read counts as connected: nothing is settled on it."""
    from app.services.integration_state import any_provider_connected

    try:
        async with db.begin_nested():
            return await any_provider_connected(db, module)
    except Exception as exc:
        logger.info("CTEM module state: %s unreadable: %s", module, format_exception_message(exc))
        return True


def classify_status(module: str, status: int, body: object) -> AccountState:
    """An identity read's answer as an account state.

    OpenCTI answers an unknown identity with HTTP 401, or 200 carrying an
    ``AUTH_REQUIRED`` GraphQL error; OpenAEV with 401 or 403. A 200 naming the
    user is an account. Everything else is unknown.
    """
    if status in (401, 403):
        return "missing"
    if status != 200 or not isinstance(body, dict):
        return "unknown"
    if module == "opencti":
        me = (body.get("data") or {}).get("me") if isinstance(body.get("data"), dict) else None
        if isinstance(me, dict) and me.get("id"):
            return "present"
        errors = body.get("errors")
        if isinstance(errors, list):
            text = " ".join(
                f"{e.get('message', '')} {(e.get('extensions') or {}).get('code', '')}".lower()
                for e in errors
                if isinstance(e, dict)
            )
            if any(marker in text for marker in _OCTI_NO_ACCOUNT_MARKERS):
                return "missing"
        return "unknown"
    if module == "openaev":
        return "present" if body.get("user_id") or body.get("user_email") or body.get("id") else "unknown"
    return "unknown"


async def probe_identity(module: str, base_url: str, token: str) -> AccountState:
    """Read the identity of *token* on *module* once; never raises."""
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    try:
        # Through the egress funnel: the probe reads the same module URLs as
        # the module tools, so it follows the run's relay route like them.
        async with egress_client(timeout=_PROBE_TIMEOUT_SECS) as client:
            if module == "opencti":
                resp = await client.post(
                    f"{base_url}/graphql", headers=headers, json={"query": "query XtmOnePreflight { me { id } }"}
                )
            elif module == "openaev":
                resp = await client.get(f"{base_url}/api/me", headers=headers)
            else:
                return "unknown"
        try:
            body: object = resp.json()
        except ValueError:
            body = None
        return classify_status(module, resp.status_code, body)
    except Exception as exc:  # a probe never blocks a read
        logger.info("CTEM module account: %s identity read failed: %s", module, format_exception_message(exc))
        return "unknown"
