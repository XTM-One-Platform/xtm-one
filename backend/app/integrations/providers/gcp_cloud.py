# SPDX-License-Identifier: Apache-2.0

"""Google Cloud integration: read-only cloud resource reads for agents (#3928).

Cloud Asset Inventory (``https://cloudasset.googleapis.com/v1``) with a service account
JSON key (OAuth2 JWT-bearer grant, scope ``cloud-platform``). Reads only:

- The projects the service account sees under the scope (an organization, a folder or a
  project).
- Resources of the scope by asset type and free-text query (``searchAllResources``), paged by
  ``page_token``.
- IAM policies of the scope by query (``searchAllIamPolicies``).

The integration never writes: Google Cloud is read with the Cloud Asset Viewer role.

Authentication: the compound ``scope||service_account_json`` assembled by
``integration_tools._get_token``: the scope from extra config (``organizations/ID``,
``folders/ID`` or ``projects/ID``; default the service account's own project) and the JSON
key from the API key column. The access token is cached in-process until shortly before it
expires.
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

import httpx
import jwt

from app.core.egress import egress_client
from app.core.utils import format_exception_message
from app.integrations.http import (
    TRANSIENT_RETRY_STATUSES,
    app_token_cache_key,
    get_cached_app_token,
    parse_compound_token,
    safe_request,
    set_cached_app_token,
)
from app.tools.base import CallableToolExecutor, ToolDefinition

logger = logging.getLogger(__name__)

_PROVIDER = "Google Cloud"
_SOURCE = "integration:gcp_cloud"
ASSET_API = "https://cloudasset.googleapis.com/v1"
SCOPE = "https://www.googleapis.com/auth/cloud-platform"
_DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"  # noqa: S105 - an endpoint, not a secret
_TIMEOUT = 30
_MAX_PAGE = 500
_DEFAULT_PAGE = 100
PROJECT_TYPE = "cloudresourcemanager.googleapis.com/Project"
_SCOPE_RE = re.compile(r"^(organizations|folders|projects)/[A-Za-z0-9._:-]{1,100}$")

#: Why an access token could not be minted: the key was refused or unusable, or Google was not reached.
MINT_REFUSED = "refused"
MINT_UNREACHABLE = "unreachable"
_REFUSED_STATUSES = frozenset({400, 401, 403})


def _auth_error() -> str:
    return (
        "Error: Google Cloud refused the service account key. Check the JSON key, that the key is not "
        "disabled, and that the service account holds Cloud Asset Viewer on the scope."
    )


def _unreachable_error() -> str:
    return "Error: Could not reach Google (oauth2.googleapis.com). Check the network or the relay group set in Route through."


def token_error(failure: str) -> str:
    """The error naming the real cause of a token failure (``MINT_REFUSED`` or ``MINT_UNREACHABLE``)."""
    return _unreachable_error() if failure == MINT_UNREACHABLE else _auth_error()


def service_account(sa_json: str) -> dict[str, Any]:
    """The parsed service account key, {} when it is not a JSON object."""
    try:
        data = json.loads(sa_json or "")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def scope_ok(scope: str) -> bool:
    """Whether a value is a Cloud Asset scope: organizations/ID, folders/ID or projects/ID."""
    return bool(_SCOPE_RE.match((scope or "").strip()))


def split_token(token: str) -> tuple[str, str]:
    """``(scope, service_account_json)`` of the compound token; the scope defaults to the key's project."""
    scope, sa_json = parse_compound_token(token or "", 2, greedy_last=True)
    scope, sa_json = (scope or "").strip(), (sa_json or "").strip()
    if not scope and (project := str(service_account(sa_json).get("project_id") or "").strip()):
        scope = f"projects/{project}"
    return scope, sa_json


async def access_token(sa_json: str) -> tuple[str | None, str]:
    """A ``cloud-platform`` access token for the service account (cached in-process).

    ``(token, "")`` or ``(None, failure)``: ``MINT_REFUSED`` for an unusable key or a 400/401/403 of
    the token endpoint, ``MINT_UNREACHABLE`` on a transport error or any other status.
    """
    sa = service_account(sa_json)
    email, key = str(sa.get("client_email") or ""), str(sa.get("private_key") or "")
    if not (email and key):
        return None, MINT_REFUSED
    cache_key = app_token_cache_key("gcp_cloud", email, key, SCOPE)
    if cached := get_cached_app_token(cache_key):
        return cached, ""
    token_uri = str(sa.get("token_uri") or _DEFAULT_TOKEN_URI)
    if not token_uri.startswith("https://"):
        return None, MINT_REFUSED
    now = int(time.time())
    headers = {"kid": str(sa["private_key_id"])} if sa.get("private_key_id") else None
    try:
        assertion = jwt.encode(
            {"iss": email, "scope": SCOPE, "aud": token_uri, "iat": now, "exp": now + 3600},
            key,
            algorithm="RS256",
            headers=headers,
        )
    except Exception as exc:  # an unreadable private key is a refused key, said as such
        logger.warning("Google Cloud: the JWT assertion could not be signed: %s", format_exception_message(exc))
        return None, MINT_REFUSED
    try:
        async with egress_client(timeout=15) as client:
            resp = await client.post(
                token_uri,
                data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion},
            )
        if resp.is_success:
            data = resp.json()
            access = str(data.get("access_token") or "")
            if access:
                set_cached_app_token(cache_key, access, data.get("expires_in"))
                return access, ""
            return None, MINT_REFUSED
        logger.warning("Google Cloud token request refused (HTTP %s)", resp.status_code)
        return None, MINT_REFUSED if resp.status_code in _REFUSED_STATUSES else MINT_UNREACHABLE
    except httpx.HTTPError as exc:
        logger.warning("Google Cloud token request error: %s", format_exception_message(exc))
        return None, MINT_UNREACHABLE
    except ValueError as exc:
        logger.warning("Google Cloud token answer unreadable: %s", format_exception_message(exc))
        return None, MINT_UNREACHABLE


def search_params(asset_types: list[str], query: str, page_size: int, page_token: str = "") -> dict[str, Any]:
    """The query string of ``searchAllResources`` (asset types repeated, as the API reads them)."""
    params: dict[str, Any] = {"pageSize": max(1, min(int(page_size or _DEFAULT_PAGE), _MAX_PAGE))}
    if asset_types:
        params["assetTypes"] = asset_types
    if query:
        params["query"] = query
    if page_token:
        params["pageToken"] = page_token
    return params


async def search_resources(
    scope: str, access: str, asset_types: list[str], query: str, page_size: int, page_token: str = ""
) -> tuple[dict[str, Any] | None, str]:
    """One ``searchAllResources`` page: ``(answer, "")`` or ``(None, error)``."""
    async with egress_client(timeout=_TIMEOUT) as client:
        resp, err = await safe_request(
            client,
            "get",
            f"{ASSET_API}/{scope}:searchAllResources",
            _PROVIDER,
            "search resources",
            headers={"Authorization": f"Bearer {access}", "Accept": "application/json"},
            params=search_params(asset_types, query, page_size, page_token),
            retry_statuses=TRANSIENT_RETRY_STATUSES,
        )
    if err or resp is None:
        return None, err or "Error: Cloud Asset Inventory returned no response."
    try:
        data = resp.json()
    except ValueError:
        return None, "Error: Cloud Asset Inventory answered something that is not JSON."
    return (data if isinstance(data, dict) else {}), ""


def _csv(value: str) -> list[str]:
    return [v.strip() for v in str(value or "").split(",") if v.strip()]


def _short(value: Any, n: int = 200) -> str:
    text = str(value if value is not None else "").replace("\n", " ").strip()
    return text if len(text) <= n else text[: n - 1] + "…"


def _resource_line(row: dict[str, Any]) -> str:
    raw = row.get("labels")
    labels: dict[str, Any] = raw if isinstance(raw, dict) else {}
    label_text = ", ".join(f"{k}={v}" for k, v in list(labels.items())[:8])
    parts = [
        f"**{_short(row.get('displayName'), 120)}**",
        _short(row.get("assetType"), 80),
        _short(row.get("location"), 40),
        _short(row.get("project"), 60),
        _short(row.get("state"), 30),
        f"labels {label_text}" if label_text else "",
    ]
    return "- " + " · ".join(p for p in parts if p) + f"\n  name: `{_short(row.get('name'), 400)}`"


def build_tools(token: str, executor: CallableToolExecutor, **_kwargs: Any) -> list[ToolDefinition]:
    """Build the read-only Google Cloud tools from the compound ``scope||service_account_json``."""
    default_scope, sa_json = split_token(token)

    def _missing(picked: str = "") -> str | None:
        if not service_account(sa_json):
            return "Error: Google Cloud is not configured. Edit the integration and paste the service account JSON key."
        if not scope_ok(picked or default_scope):
            return "Error: the scope must be organizations/ID, folders/ID or projects/ID."
        return None

    async def _search(picked: str, asset_types: list[str], query: str, count: int, page_token: str) -> tuple[Any, str]:
        if err := _missing(picked):
            return None, err
        access, failure = await access_token(sa_json)
        if not access:
            return None, token_error(failure)
        return await search_resources(picked or default_scope, access, asset_types, query, count, page_token)

    async def list_gcp_projects(count: int = _MAX_PAGE, page_token: str = "") -> str:
        """The projects of the scope the service account can see."""
        data, err = await _search("", [PROJECT_TYPE], "", count, page_token)
        if err:
            return err
        rows = [r for r in (data or {}).get("results") or [] if isinstance(r, dict)]
        if not rows:
            return "No project is visible: give the service account Cloud Asset Viewer on the scope."
        lines = [
            f"- **{_short(r.get('displayName'), 120)}** · `{_short(r.get('project'), 60)}` · {r.get('state', '')}"
            for r in rows
        ]
        nxt = (data or {}).get("nextPageToken")
        tail = f"\nNext page: page_token={nxt}" if nxt else ""
        return f"{len(lines)} project(s):\n" + "\n".join(lines) + tail

    async def search_gcp_resources(
        asset_types: str = "", query: str = "", scope: str = "", count: int = _DEFAULT_PAGE, page_token: str = ""
    ) -> str:
        """Search the resources of the scope by asset type and Cloud Asset query."""
        data, err = await _search(scope.strip(), _csv(asset_types), query.strip(), count, page_token)
        if err:
            return err
        rows = [r for r in (data or {}).get("results") or [] if isinstance(r, dict)]
        if not rows:
            return "No resource matches."
        nxt = (data or {}).get("nextPageToken")
        tail = f"\nNext page: page_token={nxt}" if nxt else ""
        return f"{len(rows)} resource(s):\n" + "\n".join(_resource_line(r) for r in rows) + tail

    async def search_gcp_iam_policies(query: str = "", scope: str = "", count: int = _DEFAULT_PAGE) -> str:
        """Search the IAM policies of the scope (who holds which role on which resource)."""
        picked = scope.strip()
        if err := _missing(picked):
            return err
        access, failure = await access_token(sa_json)
        if not access:
            return token_error(failure)
        params: dict[str, Any] = {"pageSize": max(1, min(int(count or _DEFAULT_PAGE), _MAX_PAGE))}
        if query.strip():
            params["query"] = query.strip()
        async with egress_client(timeout=_TIMEOUT) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{ASSET_API}/{picked or default_scope}:searchAllIamPolicies",
                _PROVIDER,
                "search IAM policies",
                headers={"Authorization": f"Bearer {access}", "Accept": "application/json"},
                params=params,
                retry_statuses=TRANSIENT_RETRY_STATUSES,
            )
        if err or resp is None:
            return err or "Error: Cloud Asset Inventory returned no response."
        try:
            rows = [r for r in (resp.json() or {}).get("results") or [] if isinstance(r, dict)]
        except ValueError:
            return "Error: Cloud Asset Inventory answered something that is not JSON."
        if not rows:
            return "No IAM policy matches."
        lines = [json.dumps(r, separators=(",", ":"), default=str)[:2000] for r in rows]
        return f"{len(lines)} policy binding set(s):\n" + "\n".join(lines)

    for tool_name, fn in (
        ("list_gcp_projects", list_gcp_projects),
        ("search_gcp_resources", search_gcp_resources),
        ("search_gcp_iam_policies", search_gcp_iam_policies),
    ):
        executor.register(tool_name, fn)

    count_prop = {"type": "integer", "description": f"Rows per page, 1 to {_MAX_PAGE} (default {_DEFAULT_PAGE})."}
    scope_prop = {
        "type": "string",
        "description": "organizations/ID, folders/ID or projects/ID (default: the integration's).",
    }

    def _def(name: str, description: str, properties: dict[str, Any]) -> ToolDefinition:
        return ToolDefinition(
            name=name,
            description=description,
            input_schema={"type": "object", "properties": properties, "required": []},
            source=_SOURCE,
            read_only=True,
            writes=False,
        )

    return [
        _def(
            "list_gcp_projects",
            "List the Google Cloud projects the service account can see.",
            {"count": count_prop, "page_token": {"type": "string", "description": "Token of the next page."}},
        ),
        _def(
            "search_gcp_resources",
            "Search Google Cloud resources (Cloud Asset Inventory) by asset type and query.",
            {
                "asset_types": {
                    "type": "string",
                    "description": "Comma list, e.g. compute.googleapis.com/Instance.",
                },
                "query": {"type": "string", "description": "Cloud Asset query, e.g. labels.env:prod."},
                "scope": scope_prop,
                "count": count_prop,
                "page_token": {"type": "string", "description": "Token of the next page."},
            },
        ),
        _def(
            "search_gcp_iam_policies",
            "Search Google Cloud IAM policies (who holds which role on which resource).",
            {
                "query": {"type": "string", "description": "e.g. policy:roles/owner."},
                "scope": scope_prop,
                "count": count_prop,
            },
        ),
    ]


async def validate_connection(scope: str, sa_json: str) -> tuple[bool, str]:
    """Mint an access token and list the projects of the scope (Test Connection)."""
    picked, key = split_token(f"{scope}||{sa_json}")
    if not service_account(key):
        return False, "Paste the service account JSON key."
    if not scope_ok(picked):
        return False, "Set the scope: organizations/ID, folders/ID or projects/ID."
    access, failure = await access_token(key)
    if not access:
        return False, token_error(failure).removeprefix("Error: ")
    data, err = await search_resources(picked, access, [PROJECT_TYPE], "", _MAX_PAGE)
    if err or data is None:
        return False, err.removeprefix("Error: ") or "No answer from Cloud Asset Inventory."
    count = len(data.get("results") or [])
    if not count:
        return True, f"Connected to {picked}, but no project is visible: give the service account Cloud Asset Viewer."
    return True, f"Connected: {count} project(s) visible under {picked}."
