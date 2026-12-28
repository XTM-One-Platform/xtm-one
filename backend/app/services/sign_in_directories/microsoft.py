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

"""Microsoft Entra ID as a sign-in directory: it sends a person's groups by object id, named through Microsoft Graph."""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING

import httpx
from sqlalchemy import select

from app.core.security import decrypt_value
from app.core.utils import format_exception_message
from app.models.integration import Integration
from app.services.sign_in_directory import SignInDirectory
from app.services.vault import reveal_field, reveal_json_field

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.core.sso_helpers import ResolvedSSOConfig

logger = logging.getLogger(__name__)

_GRAPH_BASE = "https://graph.microsoft.com/v1.0"
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_TENANT_RE = re.compile(
    r"login\.microsoftonline\.com/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}"
    r"-[0-9a-f]{4}-[0-9a-f]{12})",
    re.I,
)


def _extract_tenant_id(cfg: ResolvedSSOConfig) -> str | None:
    """Extract Microsoft Entra tenant ID from OIDC discovery or SAML metadata URL."""
    for url in (cfg.oidc_discovery_url, cfg.saml_idp_metadata_url):
        if url:
            m = _TENANT_RE.search(url)
            if m:
                return m.group(1)
    return None


async def _get_graph_app_token(tenant_id: str, client_id: str, client_secret: str) -> str | None:
    """Acquire an app-only token via the OAuth2 client_credentials grant."""
    url = f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token"
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(
                url,
                data={
                    "grant_type": "client_credentials",
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "scope": "https://graph.microsoft.com/.default",
                },
            )
            resp.raise_for_status()
            token: str | None = resp.json().get("access_token")
            return token
    except Exception as exc:
        logger.warning("Failed to acquire Graph app token: %s", format_exception_message(exc))
        return None


async def _find_graph_credentials(db: AsyncSession, cfg: ResolvedSSOConfig) -> tuple[str, str, str] | None:
    """Find Microsoft Graph API credentials (tenant_id, client_id, secret).

    Resolution order:
    1. OIDC client credentials from SSO config (same app registration)
    2. Any Microsoft integration with OAuth client credentials + tenant_id
    """
    tenant_id = _extract_tenant_id(cfg)

    # 1. Try OIDC SSO credentials
    if tenant_id and cfg.oidc_client_id and cfg.oidc_client_secret:
        logger.info("Using OIDC SSO credentials for Graph group resolution")
        return tenant_id, cfg.oidc_client_id, cfg.oidc_client_secret

    # 2. Fall back to a Microsoft integration with client credentials
    result = await db.execute(
        select(Integration).where(
            Integration.provider == "microsoft",
            Integration.client_id_enc.is_not(None),
            Integration.client_secret_enc.is_not(None),
        )
    )
    for integ in result.scalars().all():
        try:
            client_id = decrypt_value(integ.client_id_enc or "")
            client_secret = await reveal_field(integ, "client_secret_enc") or ""
            extra = await reveal_json_field(integ, "extra_config_enc") or {}
            integ_tenant = extra.get("tenant_id", "")

            effective_tenant = integ_tenant or tenant_id
            if effective_tenant and client_id and client_secret:
                logger.info(
                    "Using Microsoft integration '%s' credentials for Graph group resolution",
                    integ.name,
                )
                return effective_tenant, client_id, client_secret
        except Exception:
            logger.debug(
                "Skipping Microsoft integration %s during Graph credential resolution",
                integ.name,
                exc_info=True,
            )
            continue

    logger.info(
        "No Microsoft credentials available for Graph group resolution "
        "(configure OIDC SSO or add a Microsoft integration with "
        "client credentials)"
    )
    return None


async def _resolve_group_names(group_values: list[str], cfg: ResolvedSSOConfig, db: AsyncSession) -> dict[str, str]:
    """Resolve Entra ID group Object IDs to display names via Microsoft Graph.

    Returns a mapping ``{object_id: display_name}`` for every value that
    looks like a UUID and could be resolved.  Non-UUID values and values
    that fail resolution are silently skipped.

    Requires the app registration to have ``Group.Read.All`` (Application)
    permission in Entra ID.
    """
    uuid_values = [v for v in group_values if _UUID_RE.match(v)]
    if not uuid_values:
        return {}

    creds = await _find_graph_credentials(db, cfg)
    if not creds:
        return {}

    tenant_id, client_id, client_secret = creds
    token = await _get_graph_app_token(tenant_id, client_id, client_secret)
    if not token:
        return {}

    resolved: dict[str, str] = {}
    headers = {"Authorization": f"Bearer {token}"}

    # Batch in chunks of 15 (Graph $filter `in` operator limit is 15)
    for i in range(0, len(uuid_values), 15):
        chunk = uuid_values[i : i + 15]
        id_list = ",".join(f"'{gid}'" for gid in chunk)
        url = f"{_GRAPH_BASE}/groups?$filter=id in ({id_list})&$select=id,displayName&$top=15"
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.get(url, headers=headers)
                resp.raise_for_status()
                data = resp.json()
                for entry in data.get("value", []):
                    oid = entry.get("id", "")
                    name = entry.get("displayName", "")
                    if oid and name:
                        resolved[oid] = name
        except Exception as exc:
            logger.warning("Graph group resolution failed for chunk %d: %s", i, format_exception_message(exc))

    if resolved:
        logger.info(
            "Resolved %d/%d group IDs to display names via Graph API",
            len(resolved),
            len(uuid_values),
        )
    return resolved


ADAPTER = SignInDirectory(
    group_claims=("http://schemas.microsoft.com/ws/2008/06/identity/claims/groups",),
    resolve_group_names=_resolve_group_names,
)
