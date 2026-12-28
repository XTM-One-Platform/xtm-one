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

"""The policies of a Drata account as a knowledge base source (Drata API v2)."""

import logging
import re
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.egress import egress_client
from app.core.utils import format_exception_message
from app.integrations.providers.drata import DEFAULT_BASE_URL, resolve_base_url
from app.models.integration import Integration
from app.models.knowledge_base import KnowledgeBase
from app.services.kb_source_reader import KBSource, SyncRequest, SyncResult
from app.services.kb_sync import (
    MAX_FILENAME_LENGTH,
    SyncWriter,
    _get_integration_token,
    _is_permanent_http_status,
)
from app.services.vault import reveal_json_field

_DRATA_PAGE_SIZE = 50

logger = logging.getLogger(__name__)


async def _get_drata_integration(
    db: AsyncSession, user_id: uuid.UUID | str, integration_id: str | None = None
) -> Integration | None:
    """Resolve the Drata integration object (for reading extra_config).

    The bound one as bound, else the user's own, else a company-managed
    one the user may see.
    """
    if integration_id:
        result = await db.execute(
            select(Integration)
            .where(
                Integration.id == uuid.UUID(str(integration_id)),
                Integration.provider == "drata",
            )
            .limit(1)
        )
        return result.scalar_one_or_none()

    # User's own *private* Drata integration first. Exclude company-managed
    # rows (which now preserve ``user_id``) so an admin-owned shared Drata
    # connection doesn't pre-empt the user's private one — the shared row is
    # the explicit fallback below.
    result = await db.execute(
        select(Integration)
        .where(
            Integration.user_id == uuid.UUID(str(user_id)),
            Integration.is_company_managed.is_(False),
            Integration.provider == "drata",
        )
        .limit(1)
    )
    integ = result.scalar_one_or_none()
    if integ:
        return integ

    from app.api.v1.helpers import integration_visible_filter

    visible = await integration_visible_filter(db, user_id)
    result = await db.execute(
        select(Integration)
        .where(
            # access_restricted: honoured through ``visible``.
            Integration.is_company_managed.is_(True),
            visible,
            Integration.provider == "drata",
        )
        .limit(1)
    )
    return result.scalar_one_or_none()


async def sync_drata_policies(
    db: AsyncSession,
    kb: KnowledgeBase,
    user_id: uuid.UUID | str,
    statuses: list[str] | None = None,
    integration_id: str | None = None,
    *,
    sync_source_id: str | None = None,
    statement_timeout_secs: int | None = None,
) -> list[str]:
    """Sync policies from Drata into a knowledge base (full-refresh).

    For each published policy, fetches the current version's HTML content
    and stores it as a markdown document in the KB.

    Args:
        statuses: Optional list of policy statuses to include (default: ACTIVE only).
        integration_id: Explicit integration to use (optional).
        sync_source_id: The :class:`KBSyncSource` behind this sync, owner
            of the documents it imports.
        statement_timeout_secs: The raised ``statement_timeout`` of each
            transaction of the sync; None keeps the pool's.

    Returns list of all synced document IDs.
    """
    token = await _get_integration_token(db, user_id, "drata", integration_id=integration_id)
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }

    if not statuses:
        statuses = ["ACTIVE"]

    writer = SyncWriter(
        db,
        kb,
        "drata",
        item_label="Drata policy",
        sync_source_id=sync_source_id,
        statement_timeout_secs=statement_timeout_secs,
    )

    # Resolve region-specific base URL from the integration's extra_config
    drata_base_url = DEFAULT_BASE_URL
    try:
        integ = await _get_drata_integration(db, user_id, integration_id)
        if integ and integ.extra_config_enc:
            extra = await reveal_json_field(integ, "extra_config_enc") or {}
            region = extra.get("region", "").strip()
            if region:
                drata_base_url = resolve_base_url(region)
    except Exception as exc:
        logger.warning(
            "Could not resolve Drata region — using default US endpoint: %s",
            format_exception_message(exc),
        )

    async with egress_client(timeout=60) as client:
        # 1. Fetch all policies (paginated)
        policies: list[dict] = []
        cursor: str | None = None
        while True:
            params: dict = {
                "size": _DRATA_PAGE_SIZE,
                "expand[]": ["owner"],
                "statuses[]": statuses,
            }
            if cursor:
                params["cursor"] = cursor
            resp = await client.get(f"{drata_base_url}/policies", headers=headers, params=params)
            resp.raise_for_status()
            data = resp.json()
            policies.extend(data.get("data", []))
            cursor = data.get("pagination", {}).get("cursor")
            if not cursor:
                break

        logger.info("Drata sync: found %d policies", len(policies))

        # 2. For each policy, fetch the current version content
        for policy in policies:
            policy_id = policy.get("id")
            policy_name = policy.get("name", "Untitled")
            current_version_id = policy.get("currentVersionId")

            if not policy_id:
                continue

            # Use a stable source_url
            source_url = f"https://app.drata.com/policy-center/{policy_id}"

            filename = f"{policy_name}.md"
            if len(filename) > MAX_FILENAME_LENGTH:
                filename = filename[:147] + ".md"

            try:
                # Build policy metadata header
                owner = policy.get("owner", {})
                owner_name = f"{owner.get('firstName', '')} {owner.get('lastName', '')}".strip() if owner else "N/A"

                meta_lines = [
                    f"# {policy_name}",
                    "",
                    f"**Status:** {policy.get('status', 'N/A')}",
                    f"**Version:** {policy.get('version', '?')}.{policy.get('subVersion', '0')}",
                    f"**Owner:** {owner_name}",
                    f"**Scope:** {policy.get('scope', 'N/A')}",
                    f"**Published:** {policy.get('publishedAt', 'N/A')}",
                    f"**Approved:** {policy.get('approvedAt', 'N/A')}",
                    f"**Renewal Date:** {policy.get('renewalDate', 'N/A')}",
                    "",
                    "---",
                    "",
                ]

                # Try to fetch the HTML content of the current version
                body_content = ""
                if current_version_id:
                    # A fetch that may work next time fails the policy: its
                    # document keeps the text it has, instead of losing it to
                    # the placeholder below.
                    content_resp = await client.get(
                        f"{drata_base_url}/policies/{policy_id}/policy-versions/{current_version_id}",
                        headers={**headers, "Accept": "text/html"},
                    )
                    if content_resp.status_code >= 400 and not _is_permanent_http_status(content_resp.status_code):
                        content_resp.raise_for_status()
                    try:
                        if content_resp.status_code == 200:
                            content_type = content_resp.headers.get("content-type", "")
                            if "text/html" in content_type:
                                # Convert HTML to readable text
                                html = content_resp.text
                                # Basic HTML → markdown-ish text
                                text = re.sub(r"<br\s*/?>", "\n", html)
                                text = re.sub(r"<h[1-6][^>]*>", "\n## ", text)
                                text = re.sub(r"</h[1-6]>", "\n", text)
                                text = re.sub(r"<li[^>]*>", "- ", text)
                                text = re.sub(r"<p[^>]*>", "\n", text)
                                text = re.sub(r"</p>", "\n", text)
                                text = re.sub(r"<[^>]+>", "", text)
                                text = re.sub(r"\n{3,}", "\n\n", text)
                                body_content = text.strip()
                            else:
                                # JSON fallback — try description field
                                version_data = content_resp.json()
                                body_content = version_data.get("description", "")
                    except Exception as e:
                        logger.warning(
                            "Failed to read the content of policy %s version %s: %s",
                            policy_id,
                            current_version_id,
                            format_exception_message(e),
                        )

                content = "\n".join(meta_lines) + (body_content or "(Policy content not available)")

            except Exception as e:
                logger.warning(
                    "Failed to sync Drata policy %s (%s): %s",
                    policy_id,
                    policy_name,
                    format_exception_message(e),
                )
                # Listed as a policy a moment ago: it still exists.
                writer.unread(source_url, filename=filename)
                continue

            await writer.add(f"{policy_id} ({policy_name})", filename, content, source_url=source_url)

    deleted = await writer.finish()

    if deleted:
        logger.info("Drata sync: removed %d stale document(s) from KB '%s'", deleted, kb.name)
    logger.info(
        "Drata sync for KB '%s': %d policies total, %d new/updated, %d removed",
        kb.name,
        len(writer.synced_ids),
        len(writer.changed_ids),
        deleted,
    )
    return list(writer.synced_ids)


class DrataSource(KBSource):
    source_type = "drata"
    label = "Drata"
    provider = "drata"

    async def sync(self, request: SyncRequest) -> SyncResult:
        statuses = [s.strip() for s in request.config.get("statuses", "ACTIVE").split(",") if s.strip()]
        return SyncResult(
            await sync_drata_policies(
                request.db,
                request.kb,
                request.user_id,
                statuses=statuses or None,
                integration_id=request.integration_id,
                sync_source_id=request.source_id,
                statement_timeout_secs=request.statement_timeout_secs,
            )
        )


DRATA = DrataSource()
