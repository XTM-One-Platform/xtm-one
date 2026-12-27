# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""What the draft cards of the OpenCTI PIR desk say about OpenCTI: their key, their links, their threats.

The desk files one work item per draft to validate (``agents/opencti_pir_desk.py``). Reading the draft
out of its key, the pages of OpenCTI it links to and the threat a CTEM case key names is this module's;
which CTEM case such a card serves is ``work_item_ctem_case``, which asks here.
"""

from __future__ import annotations

import logging
import re
import uuid
from typing import Any

logger = logging.getLogger(__name__)

#: The ``kind`` of the derived draft link in ``ask.links`` (#5627).
DRAFT_LINK_KIND = "opencti_draft"

#: The PIR desk's draft approval keys (``opencti_pir_desk.DRAFT_APPROVAL_PREFIX``): ``<prefix><draft id>``.
PIR_DESK_DRAFT_PREFIX = "opencti:pir-desk:approval:draft:"

#: #5680: a case key naming a threat by its OpenCTI id (``<kind>:threat/opencti:<id>``, #4953).
_THREAT_KEY = re.compile(r"threat/opencti:([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$", re.I)


def draft_id_of(correlation_key: object) -> str | None:
    """The OpenCTI draft id of a PIR desk draft approval key, else ``None`` (#5627). Pure."""
    key = str(correlation_key or "").strip()
    if not key.startswith(PIR_DESK_DRAFT_PREFIX):
        return None
    draft = key[len(PIR_DESK_DRAFT_PREFIX) :].strip()
    return draft if draft and "/" not in draft and not any(ch.isspace() for ch in draft) else None


def draft_link(opencti_url: str, draft_id: str) -> dict[str, Any]:
    """The link to the draft's page in OpenCTI (the integration's own deep link, ``knowledge.py``)."""
    url = f"{opencti_url.rstrip('/')}/dashboard/data/import/draft/{draft_id}"
    return {"label": "Open the draft", "url": url, "kind": DRAFT_LINK_KIND}


def links_draft(link: dict[str, Any], draft_id: str) -> bool:
    """Whether *link* already opens the draft, whoever wrote it."""
    return f"/import/draft/{draft_id}" in str(link.get("url") or "")


def pir_url(opencti_url: str | None, pir_id: str) -> str | None:
    """The PIR's page in OpenCTI, ``None`` without a URL or for an id that is no path segment."""
    if not pir_id or not opencti_url or "/" in pir_id:
        return None
    return f"{opencti_url.rstrip('/')}/dashboard/pirs/{pir_id}"


def threat_key_tail(opencti_id: str) -> str:
    """How the key of the case of the threat *opencti_id* ends (:func:`threat_of_key` reads it back)."""
    return f"threat/opencti:{opencti_id}"


def threat_of_key(key: object) -> str | None:
    """The OpenCTI id of a case key ``<kind>:threat/opencti:<id>``, lower-case, else ``None`` (#5680). Pure."""
    found = _THREAT_KEY.search(str(key or "").strip())
    return found.group(1).lower() if found else None


async def opencti_public_url(user_id: str) -> str | None:
    """The web UI URL of the OpenCTI *user_id* reaches (its own, else the company's), ``None`` when none (#5627).

    Read through ``get_integration_public_url`` (secret-free, scheme-checked),
    on the platform's registered URL when XTM One reaches it internally. Never raises.
    """
    from sqlalchemy import select

    from app.api.v1.helpers import integration_visible_filter
    from app.core.database import async_session
    from app.core.platform_identity import platforms_reached_internally
    from app.models.integration import Integration
    from app.services.integration_tools import get_integration_public_url

    try:
        owner = uuid.UUID(str(user_id))
        async with async_session() as db:
            rows = (
                (
                    await db.execute(
                        select(Integration).where(
                            Integration.provider == "opencti",
                            # The OpenCTI integrations the reader sees (own, shared, company-managed it may use).
                            await integration_visible_filter(db, owner),
                        )
                    )
                )
                .scalars()
                .all()
            )
            rows = sorted(rows, key=lambda r: (r.user_id != owner, str(r.id)))
            platforms = await platforms_reached_internally(db, [r.id for r in rows])
        for row in rows:
            url = get_integration_public_url(row, platforms.get(str(row.id)))
            if url:
                return url
    except Exception as exc:  # a link never fails the item read
        logger.warning("work item draft link: OpenCTI URL unreadable: %s", exc)
    return None
