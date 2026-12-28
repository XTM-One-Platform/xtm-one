# SPDX-License-Identifier: Apache-2.0

"""How Facebook connects."""

from __future__ import annotations

import logging
from typing import Any

from app.core.egress import egress_client
from app.core.utils import format_exception_message
from app.integrations.connection_adapter import ConnectionAdapter

logger = logging.getLogger(__name__)


async def _read_pages(target: Any, access_token: str) -> None:
    """The Pages the account manages, when it posts as a Page."""
    from app.services.integration_user_credentials import account_extra, save_account_extra

    try:
        extra = account_extra(target)
        if extra.get("account_type") == "page":
            async with egress_client(timeout=15) as hc:
                pages_resp = await hc.get(
                    "https://graph.facebook.com/v21.0/me/accounts",
                    params={
                        "access_token": access_token,
                        "fields": "id,name,category,access_token",
                    },
                )
                if pages_resp.is_success:
                    pages = pages_resp.json().get("data", [])
                    extra["pages"] = [
                        {
                            "id": p.get("id"),
                            "name": p.get("name"),
                            "category": p.get("category"),
                        }
                        for p in pages
                    ]
                    if pages:
                        first_page = pages[0]
                        extra["page_id"] = first_page.get("id", "")
                        extra["page_name"] = first_page.get("name", "")
                        # Store the page access token (does not expire for long-lived tokens)
                        page_access_token = first_page.get("access_token", "")
                        if page_access_token:
                            extra["page_access_token"] = page_access_token
                    save_account_extra(target, extra)
                else:
                    logger.warning(
                        "Failed to fetch Facebook pages (HTTP %d)",
                        pages_resp.status_code,
                    )
    except Exception as exc:
        logger.warning("Failed to fetch Facebook pages: %s", format_exception_message(exc))


ADAPTER = ConnectionAdapter(after_authorize=_read_pages)
