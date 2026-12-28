# SPDX-License-Identifier: Apache-2.0

"""How GitHub connects."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.core.egress import egress_client
from app.integrations.connection_adapter import ConnectionAdapter
from app.integrations.http import bearer_auth_headers

if TYPE_CHECKING:
    from fastapi import Request
    from fastapi.responses import RedirectResponse
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.integration import Integration


async def _app_installed(
    code: str, installation_id: str, db: AsyncSession, request: Request | None
) -> RedirectResponse:
    from app.integrations.providers.github.app_installations import handle_app_install

    return await handle_app_install(code, installation_id, db, request)


async def _read_on_connect(db: AsyncSession, integration: Integration, access_token: str) -> Any:
    from app.integrations.providers.github.app_installations import installations_seen_on_connect

    return await installations_seen_on_connect(db, integration, access_token)


def _record_on_connect(integration: Integration, answer: Any) -> None:
    from app.integrations.providers.github.app_installations import record_installations_seen_on_connect

    record_installations_seen_on_connect(integration, answer)


async def _list_organizations(token: str) -> list[dict[str, Any]]:
    """The accounts the token acts on."""
    from app.integrations.providers.github import GITHUB_API

    headers = bearer_auth_headers(token)
    # List GitHub organizations the authenticated user belongs to,
    # plus the user's own account (for personal repos).
    elements: list[dict[str, Any]] = []
    gh_headers = {**headers, "Accept": "application/vnd.github+json"}
    async with egress_client(timeout=20) as client:
        # List user's installations (GitHub App orgs)
        resp = await client.get(
            f"{GITHUB_API}/user/installations",
            headers=gh_headers,
            params={"per_page": "100"},
        )
        if resp.is_success:
            for inst in resp.json().get("installations", []):
                acct = inst.get("account", {})
                login = acct.get("login", "")
                acct_type = acct.get("type", "User")
                if login:
                    elements.append(
                        {
                            "id": login,
                            "name": login,
                            "group": acct_type,
                            "metadata": {
                                "login": login,
                                "type": acct_type,
                                "installation_id": str(inst.get("id", "")),
                                "avatar_url": acct.get("avatar_url", ""),
                            },
                        }
                    )
        else:
            # Fallback: list orgs via /user/orgs for non-GitHub-App tokens
            orgs_resp = await client.get(
                f"{GITHUB_API}/user/orgs",
                headers=gh_headers,
                params={"per_page": "100"},
            )
            if orgs_resp.is_success:
                for org in orgs_resp.json():
                    elements.append(
                        {
                            "id": org.get("login", ""),
                            "name": org.get("login", ""),
                            "group": "Organization",
                            "metadata": {
                                "login": org.get("login", ""),
                                "type": "Organization",
                                "avatar_url": org.get("avatar_url", ""),
                            },
                        }
                    )
            # Also add the user's own account
            user_resp = await client.get(
                f"{GITHUB_API}/user",
                headers=gh_headers,
            )
            if user_resp.is_success:
                user_data = user_resp.json()
                elements.append(
                    {
                        "id": user_data.get("login", ""),
                        "name": user_data.get("login", ""),
                        "group": "User",
                        "metadata": {
                            "login": user_data.get("login", ""),
                            "type": "User",
                            "avatar_url": user_data.get("avatar_url", ""),
                        },
                    }
                )
    return elements


async def _list_private_repositories(token: str) -> list[dict[str, Any]]:
    """The private repositories the token reads."""
    from app.integrations.providers.github import GITHUB_API

    headers = bearer_auth_headers(token)
    # List PRIVATE repos only — public repos are always accessible and
    # can be added manually by typing the owner/name in the UI.
    elements: list[dict[str, Any]] = []
    gh_headers = {**headers, "Accept": "application/vnd.github+json"}
    page = 1
    async with egress_client(timeout=30) as client:
        while True:
            resp = await client.get(
                f"{GITHUB_API}/user/repos",
                headers=gh_headers,
                params={
                    "per_page": "100",
                    "sort": "updated",
                    "visibility": "private",
                    "page": str(page),
                },
            )
            if resp.status_code >= 400:
                break
            repos = resp.json()
            if not repos:
                break
            for repo in repos:
                owner = repo.get("owner", {}).get("login", "")
                elements.append(
                    {
                        "id": repo.get("full_name", ""),
                        "name": repo.get("name", ""),
                        "group": owner,
                        "metadata": {
                            "full_name": repo.get("full_name", ""),
                            "owner": owner,
                            "private": True,
                            "default_branch": repo.get("default_branch", "main"),
                            "language": repo.get("language") or "",
                        },
                    }
                )
            if len(repos) < 100:
                break
            page += 1
    return elements


ADAPTER = ConnectionAdapter(
    app_installed=_app_installed,
    read_on_connect=_read_on_connect,
    record_on_connect=_record_on_connect,
    element_listers={"organization": _list_organizations, "repository": _list_private_repositories},
)
