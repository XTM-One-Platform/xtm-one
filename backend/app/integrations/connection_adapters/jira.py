# SPDX-License-Identifier: Apache-2.0

"""How Jira connects."""

from __future__ import annotations

import logging
from typing import Any

from app.core.egress import egress_client
from app.core.utils import format_exception_message
from app.integrations.connection_adapter import ConnectionAdapter, UnusableCredentialError
from app.integrations.http import bearer_auth_headers, parse_compound_token

logger = logging.getLogger(__name__)


async def _read_sites(target: Any, access_token: str) -> None:
    """The sites the grant reaches; the first one is the default."""
    from app.services.integration_user_credentials import account_extra, save_account_extra

    try:
        async with egress_client(timeout=15) as hc:
            res_resp = await hc.get(
                "https://api.atlassian.com/oauth/token/accessible-resources",
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Accept": "application/json",
                },
            )
            if res_resp.is_success:
                extra = account_extra(target)
                # Store all accessible sites; use the first as default
                sites = [
                    {
                        "id": r["id"],
                        "name": r.get("name", ""),
                        "url": r.get("url", ""),
                    }
                    for r in res_resp.json()
                ]
                extra["sites"] = sites
                if sites:
                    extra["cloud_id"] = sites[0]["id"]
                    # The site a person opens (#3924): ticket links are built on it, never
                    # on the API gateway the REST calls use.
                    extra["site_url"] = str(sites[0].get("url") or "").strip().rstrip("/")
                save_account_extra(target, extra)
            else:
                logger.warning(
                    "Failed to fetch Jira accessible resources (HTTP %d)",
                    res_resp.status_code,
                )
    except Exception as exc:
        logger.warning("Failed to fetch Jira accessible resources: %s", format_exception_message(exc))


async def _element_token(integration: Any, token: str) -> str:
    """The ``cloud_id||access_token`` form of the credential.

    The access token is stored alone and the site (``cloud_id``) in
    ``extra_config``, as ``services/integration_tools.py`` reads them.
    """
    from app.services.vault import reveal_json_field

    cloud_id = ""
    if integration.extra_config_enc:
        try:
            extra = await reveal_json_field(integration, "extra_config_enc") or {}
            cloud_id = (extra.get("cloud_id") or "").strip()
        except Exception as exc:
            # Treat any decrypt/parse failure as a missing cloud_id.
            logger.warning(
                "Failed to read cloud_id from extra_config for Jira integration '%s': %s",
                integration.name,
                format_exception_message(exc),
            )
            cloud_id = ""
    if not cloud_id:
        raise UnusableCredentialError("Jira site (cloud_id) is missing. Please re-authorize the Jira integration.")
    return f"{cloud_id}||{token}"


async def _list_projects(token: str) -> list[dict[str, Any]]:
    """The projects of the site a ``cloud_id||access_token`` credential reads."""
    cloud_id, jira_token = parse_compound_token(token, 2)
    # Normalize both halves once and use the stripped values consistently
    # below. Checking emptiness on a stripped value while still building the
    # URL / ``Authorization`` header from the raw value would let a token
    # with leading/trailing whitespace or control chars pass the guard and
    # then produce an illegal header (httpx LocalProtocolError → HTTP 500).
    cloud_id = (cloud_id or "").strip()
    jira_token = (jira_token or "").strip()
    if not cloud_id or not jira_token:
        # Never build an empty ``Bearer `` header (httpx raises
        # LocalProtocolError → HTTP 500). A missing cloud_id or access token
        # means the integration needs re-authorizing; degrade gracefully to
        # an empty list so the scope picker renders instead of crashing.
        logger.warning("Jira integration missing cloud_id or access token — cannot list projects")
        return []
    base_url = f"https://api.atlassian.com/ex/jira/{cloud_id}"
    # Build through the shared guard too (jira_token is already non-blank
    # past the check above) so this path carries no hand-rolled Bearer
    # header - keeping the guard inseparable from header construction
    # everywhere, which is the whole point of this change.
    jira_headers = bearer_auth_headers(jira_token, extra={"Accept": "application/json"})
    elements: list[dict[str, Any]] = []
    start_at = 0
    async with egress_client(timeout=20) as client:
        while True:
            resp = await client.get(
                f"{base_url}/rest/api/3/project/search",
                headers=jira_headers,
                params={
                    "startAt": str(start_at),
                    "maxResults": "50",
                    "orderBy": "name",
                },
            )
            if resp.status_code >= 400:
                detail = ""
                try:
                    detail = resp.json().get("message", resp.text[:300])
                except Exception:
                    detail = resp.text[:300]
                logger.warning(
                    "Jira project/search returned HTTP %s: %s",
                    resp.status_code,
                    detail,
                )
                return elements
            data = resp.json()
            for proj in data.get("values", []):
                category = proj.get("projectCategory", {})
                elements.append(
                    {
                        "id": proj.get("key", ""),
                        "name": f"{proj.get('key', '')} — {proj.get('name', '')}",
                        "group": category.get("name", ""),
                        "metadata": {
                            "project_id": proj.get("id", ""),
                            "key": proj.get("key", ""),
                            "name": proj.get("name", ""),
                            "project_type": proj.get("projectTypeKey", ""),
                            "style": proj.get("style", ""),
                        },
                    }
                )
            if data.get("isLast", True):
                break
            start_at += len(data.get("values", []))
    return elements


ADAPTER = ConnectionAdapter(
    # 3LO names the API the token is for, and answers a refresh token on consent only.
    authorize_params={"audience": "api.atlassian.com", "prompt": "consent"},
    after_authorize=_read_sites,
    element_token=_element_token,
    element_listers={"jira_project": _list_projects},
)
