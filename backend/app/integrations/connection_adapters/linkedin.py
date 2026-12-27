# SPDX-License-Identifier: Apache-2.0

"""How LinkedIn connects."""

from __future__ import annotations

import logging
from typing import Any

from app.core.egress import egress_client
from app.core.utils import format_exception_message
from app.integrations.connection_adapter import ConnectionAdapter

logger = logging.getLogger(__name__)


async def _read_organizations(target: Any, access_token: str) -> None:
    """The organizations the account administers, when it posts as a Page."""
    from app.services.integration_user_credentials import account_extra, save_account_extra

    try:
        extra = account_extra(target)
        if extra.get("account_type") == "page":
            async with egress_client(timeout=15) as hc:
                orgs_resp = await hc.get(
                    "https://api.linkedin.com/rest/organizationAcls",
                    params={
                        "q": "roleAssignee",
                        "role": "ADMINISTRATOR",
                        "count": "50",
                    },
                    headers={
                        "Authorization": f"Bearer {access_token}",
                        "LinkedIn-Version": "202402",
                        "X-Restli-Protocol-Version": "2.0.0",
                    },
                )
                if orgs_resp.is_success:
                    elements = orgs_resp.json().get("elements", [])
                    organizations = []
                    for e in elements:
                        org_urn = e.get("organization", "")
                        org_id = org_urn.split(":")[-1] if ":" in org_urn else org_urn
                        organizations.append({"id": org_id, "role": e.get("role", "")})
                    extra["organizations"] = organizations
                    if organizations:
                        extra["organization_id"] = organizations[0]["id"]
                    save_account_extra(target, extra)
                else:
                    logger.warning(
                        "Failed to fetch LinkedIn organizations (HTTP %d)",
                        orgs_resp.status_code,
                    )
    except Exception as exc:
        logger.warning("Failed to fetch LinkedIn organizations: %s", format_exception_message(exc))


ADAPTER = ConnectionAdapter(after_authorize=_read_organizations, signs_with_client_secret=True)
