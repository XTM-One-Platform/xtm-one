# SPDX-License-Identifier: Apache-2.0

"""How Microsoft Defender XDR connects."""

from __future__ import annotations

import httpx

from app.core.egress import egress_client
from app.core.utils import format_exception_message
from app.integrations.connection_adapter import ConnectionAdapter


def audience_report(name: str, results: list[tuple[str, bool, str]]) -> dict[str, str]:
    """One verdict over the Defender audiences, each reported on its own (#2386).

    *results* holds (audience, ok, detail). All ok: ok. Some ok: error naming
    the failing audience, the working one said to work (its tools are usable).
    """
    lines = [f"{audience}: {'OK' if ok else detail}" for audience, ok, detail in results]
    if all(ok for _, ok, _ in results):
        return {"status": "ok", "message": f"{name} is connected. " + " | ".join(lines)}
    return {"status": "error", "message": f"{name}: " + " | ".join(lines)}


async def _delegated_test(check: tuple[str, dict[str, str]], holder: str, name: str) -> dict[str, str]:
    """Delegated Defender: the Graph token on the incidents endpoint, then a
    fresh token for the Defender for Endpoint audience (#2386).

    The MDE audience has its own admin consent; a grant that covers Graph only
    used to pass this test and fail every MDE tool with "re-authorize".
    """
    from app.api.v1.integration_testing import CONNECTIVITY_TIMEOUT
    from app.integrations.providers.defender import _MDE_SCOPE, token_failure_message
    from app.integrations.providers.entra_delegated_tokens import redeem_delegated_audience

    url, headers = check
    try:
        async with egress_client(timeout=CONNECTIVITY_TIMEOUT) as client:
            resp = await client.get(url, headers=headers)
        if resp.status_code == 200:
            graph = ("Microsoft Graph", True, "")
        elif resp.status_code == 401:
            graph = ("Microsoft Graph", False, "authentication failed, the token may be expired or revoked")
        elif resp.status_code == 403:
            graph = (
                "Microsoft Graph",
                False,
                "access denied, SecurityIncident.Read.All (or ReadWrite) is not granted",
            )
        else:
            graph = ("Microsoft Graph", False, f"HTTP {resp.status_code}")
    except httpx.HTTPError as exc:
        graph = ("Microsoft Graph", False, f"unreachable ({format_exception_message(exc)})")
    mde_token, failure = await redeem_delegated_audience(holder, _MDE_SCOPE)
    if mde_token:
        mde = ("Defender for Endpoint", True, "")
    else:
        detail = token_failure_message(_MDE_SCOPE, failure, delegated=True).removeprefix("Error: ")
        mde = ("Defender for Endpoint", False, detail)
    return audience_report(name, [graph, mde])


async def _forget_delegated_tokens(holder: str) -> None:
    from app.integrations.providers.entra_delegated_tokens import forget_delegated_tokens

    await forget_delegated_tokens(holder)


ADAPTER = ConnectionAdapter(forget_delegated_tokens=_forget_delegated_tokens, delegated_test=_delegated_test)
