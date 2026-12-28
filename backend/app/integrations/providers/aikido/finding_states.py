# SPDX-License-Identifier: Apache-2.0

"""The state of the Aikido issues held as findings (#6858).

The open and the snoozed issues are listed (``GET /issues/export``), then each open finding they do not name is read
by its id (``GET /issues/{issue_id}``): Aikido's own ``status`` ends it, never its absence. A snoozed issue stays open.

A delivery that names only an issue group leaves the group's id as the finding's (``deliveries.issue_id``), and the two
kinds of id share one number range. An answer counts only when it is about the flaw the finding names; else its state
stays unknown. So does an id Aikido does not know, which may be a group's.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from app.integrations.finding_states import FIXED, IGNORED, OPEN, HeldFinding, StateRead, compare
from app.integrations.http import is_not_found_error

from ._client import AikidoClient, parse_aikido_token, seg

PAGE = 5000
MAX_PAGES = 20
_STATES = {"open": OPEN, "snoozed": OPEN, "ignored": IGNORED, "closed": FIXED}


def _names(finding: HeldFinding, fact: str) -> bool:
    text = f"{finding.finding_key} {finding.title}"
    return bool(re.search(rf"(?<![\w-]){re.escape(fact)}(?![\w-])", text, re.IGNORECASE))


def is_same(finding: HeldFinding, issue: Mapping[str, Any]) -> bool:
    """Whether *issue* is about the flaw *finding* names: its CVE, else its rule, package or file (pure)."""
    cve = str(issue.get("cve_id") or "").strip()
    facts = [cve] if cve else [str(issue.get(k) or "").strip() for k in ("rule", "affected_package", "affected_file")]
    return any(fact and _names(finding, fact) for fact in facts)


async def _client(integration_id: str) -> AikidoClient | None:
    from app.core.database import async_session
    from app.models.integration import Integration
    from app.services.integration_tools import _get_token

    async with async_session() as db:
        integration = await db.get(Integration, uuid.UUID(integration_id))
        if integration is None or integration.provider != "aikido":
            return None
        owner = str(integration.user_id) if integration.user_id else None
        token = await _get_token(db, integration_id, "aikido", user_id=owner, integ=integration)
    return AikidoClient(parse_aikido_token(token)) if token else None


async def _listed(client: AikidoClient) -> tuple[dict[str, Mapping[str, Any]], str]:
    """The open and snoozed issues by id, and the error that cut the list."""
    found: dict[str, Mapping[str, Any]] = {}
    for status in ("open", "snoozed"):
        for page in range(MAX_PAGES):
            params = {"filter_status": status, "format": "json", "page": page, "per_page": PAGE}
            resp, err = await client.request("GET", "/issues/export", f"list the {status} issues", params=params)
            if err or resp is None or not isinstance(resp.data, list):
                return found, err or f"no list of the {status} issues"
            found.update({str(row["id"]): row for row in resp.data if isinstance(row, dict) and row.get("id")})
            if len(resp.data) < PAGE:
                break
    return found, ""


async def read_states(
    integration_id: str, held: Sequence[HeldFinding], *, after: str = "", limit: int = 100
) -> StateRead:
    """The state of *held*, read with the credential of the Aikido integration that delivered them."""
    client = await _client(integration_id)
    if client is None:
        return StateRead(after=after, error="no credential")
    listed, cut = await _listed(client)
    if cut and not listed:
        return StateRead(after=after, error=cut)

    async def read_one(finding: HeldFinding) -> tuple[str, str]:
        if not finding.id.isdigit():
            return "", ""
        resp, err = await client.request("GET", f"/issues/{seg(finding.id)}", "read an issue")
        if err:
            return "", "" if is_not_found_error(err) else err
        issue = resp.data if resp is not None and isinstance(resp.data, dict) else {}
        same = str(issue.get("id")) == finding.id and is_same(finding, issue)
        return (_STATES.get(str(issue.get("status") or "").lower(), "") if same else ""), ""

    read = await compare(
        held,
        listed,
        # An ignored issue that comes back snoozed waits for the end of its snooze.
        is_same=lambda finding, issue: issue.get("status") == "open" and is_same(finding, issue),
        read_one=read_one,
        after=after,
        limit=limit,
    )
    read.error = read.error or cut
    return read
