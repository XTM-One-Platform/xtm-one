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

"""GitHub webhook management — create, list, and delete repository webhooks.

Allows users to programmatically manage GitHub repository webhooks from the
integration detail page and assignment trigger configuration.  Managed webhook
references are persisted in the integration's ``extra_config_enc`` under the
``managed_webhooks`` key so the UI can display them without polling the GitHub
API every time.

Endpoints
---------
  GET  /integrations/{id}/github-webhooks          – list managed webhooks (``with_status``: each one's last delivery, read on GitHub)
  POST /integrations/{id}/github-webhooks          – create a repo webhook
  DELETE /integrations/{id}/github-webhooks/{hook_id} – remove a repo webhook
  POST /integrations/{id}/github-webhooks/{hook_id}/ping – ask GitHub for a test delivery
  POST /integrations/{id}/github-webhooks/{hook_id}/events – add the events the CTEM sources read and it lacks (#6860)
  POST /integrations/{id}/github-webhooks/secret – generate the webhook secret, answered once
  POST /integrations/{id}/github-webhooks/{hook_id}/secret – send GitHub the integration's webhook secret again (#7523)

A webhook is created on a repository, or on an organization (``org``); ``ensure_secret`` generates
the integration's ``webhook_secret`` first when it has none, so the deliveries are signed (#2822).
An integration that already receives deliveries without a secret (a webhook this route made, or an
assignment trigger pinned to it) stops accepting them once the secret exists: ``ensure_secret`` is
then refused with 409 ``webhook_secret_breaks_unsigned`` unless ``confirm_unsigned_impact`` (#2854).

One integration holds any number of webhooks, one per organization or repository, all on its one payload URL and
signed with its one secret (#2962): the CTEM source drawer lists them with their last delivery (``with_status``),
adds one at any time with the secret already set, and removes one without touching the others.

A new secret saved on the integration is sent to every managed webhook (#7523). The two sides cannot change together:
the secret is stored first, every webhook marked ``pending`` in the same commit (:func:`_follow_secret`), then GitHub is
asked (:func:`send_webhook_secret`) and each webhook keeps its own result, so what stopped half way still shows and is
sent again. A webhook made by hand on GitHub is not known here and is never touched.
"""

import asyncio
import json
import logging
import secrets
import uuid
from collections.abc import Collection
from datetime import UTC, datetime
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel
from sqlalchemy import cast, func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.api.v1.helpers import can_manage, get_user_group_ids, get_user_integration
from app.core import database
from app.core.config import settings
from app.core.database import get_db
from app.core.egress import egress_client
from app.core.json_sql import when_json_parseable
from app.core.security import decrypt_json, decrypt_value, encrypt_value
from app.integrations.lifecycle import IntegrationUpdate, register_lifecycle
from app.integrations.providers.github import GITHUB_API
from app.models.assignment import Assignment
from app.models.integration import Integration
from app.models.user import User
from app.services.audit import log_audit
from app.services.ctem.signals.signal_listeners import webhook_events
from app.services.integration_credentials import require_oauth_credentials_usable
from app.services.relays import integration_egress_route
from app.services.vault import reveal_field, reveal_json_field

logger = logging.getLogger(__name__)

github_webhook_router = APIRouter()

_MANAGED_KEY = "managed_webhooks"

#: The 409 ``detail.code`` of an ``ensure_secret`` that would stop unsigned deliveries being accepted (#2854).
UNSIGNED_IMPACT_CODE = "webhook_secret_breaks_unsigned"


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class CreateGitHubWebhookRequest(BaseModel):
    repo: str  # "owner/name", or the organization login when ``org`` is true
    events: list[str] = ["push"]
    target: str = "integration"  # "integration" | "assignment"
    assignment_id: str | None = None
    # An organization webhook (``POST /orgs/{org}/hooks``): every repository of the organization delivers (#2822).
    org: bool = False
    # Generate the integration's ``webhook_secret`` when it has none, so the deliveries are signed and trusted (#2822).
    ensure_secret: bool = False
    # The caller read that the integration's unsigned deliveries stop being accepted once the secret exists (#2854).
    confirm_unsigned_impact: bool = False


class ManagedWebhook(BaseModel):
    hook_id: int
    repo: str
    events: list[str]
    target: str
    assignment_id: str | None = None
    webhook_url: str
    created_at: str
    org: bool = False
    #: Whether GitHub was sent the integration's current secret (#7523): ``pending``, ``sent`` or ``failed``; ``None``
    #: for a webhook whose secret never changed.
    secret_state: str | None = None
    #: Why it was not (:data:`SECRET_ERRORS`), GitHub's own words, and when it was tried.
    secret_error: str | None = None
    secret_detail: str | None = None
    secret_at: str | None = None


class ManagedWebhookStatus(ManagedWebhook):
    """A managed webhook with its last delivery as GitHub reports it (``with_status``, #2962).

    ``github_state``: ``ok`` (read), ``missing`` (GitHub no longer knows the hook) or ``unreadable`` (any other
    answer); never set without ``with_status``.
    """

    last_delivery_at: str | None = None
    last_delivery_code: int | None = None
    github_state: str | None = None


class ManagedWebhookList(BaseModel):
    webhooks: list[ManagedWebhookStatus]


#: The managed webhooks whose last delivery one list reads on GitHub, in parallel (#2962).
STATUS_READ_LIMIT = 20


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _get_extra_config(integration) -> dict:
    """The stored extra_config as written (a vault reference kept), for the managed-hooks merge; {} on failure."""
    cfg = decrypt_json(integration.extra_config_enc)
    return cfg if isinstance(cfg, dict) else {}


async def _webhook_secret(integration) -> str:
    """The ``webhook_secret`` GitHub signs deliveries with, a vault reference resolved (#6080)."""
    cfg = await reveal_json_field(integration, "extra_config_enc") if integration.extra_config_enc else None
    return str((cfg if isinstance(cfg, dict) else {}).get("webhook_secret") or "")


async def _unsigned_receivers(db: AsyncSession, integration_id: str, cfg: dict) -> dict[str, int]:
    """What already receives this integration's deliveries without a secret (#2854).

    ``managed_webhooks``: the webhooks this route made on GitHub, signed with nothing while the integration has no
    secret. ``assignment_triggers``: the enabled assignments whose integration-event trigger is pinned to it. A secret
    makes the webhook routes refuse every delivery that does not carry it, so both stop until they do.
    """
    managed = cfg.get(_MANAGED_KEY)
    pinned = cast(Assignment.trigger_config, JSONB)["integration_id"].as_string() == integration_id
    triggers = (
        await db.execute(
            select(func.count())
            .select_from(Assignment)
            .where(
                Assignment.trigger_type == "integration_event",
                Assignment.enabled.is_(True),
                when_json_parseable(Assignment.trigger_config, pinned),
            )
        )
    ).scalar_one()
    return {
        "managed_webhooks": len(managed) if isinstance(managed, list) else 0,
        "assignment_triggers": int(triggers or 0),
    }


def _unsigned_impact_line(receivers: dict[str, int]) -> str:
    """One sentence naming what stops accepting unsigned deliveries (#2854)."""
    return (
        f"{receivers['managed_webhooks']} existing webhook(s) and {receivers['assignment_triggers']} assignment "
        "trigger(s) receive this integration's deliveries without a secret; they stop being accepted until they "
        "carry the new secret."
    )


def _save_extra_config(integration, cfg: dict) -> None:
    """Encrypt and persist extra_config back to the integration."""
    integration.extra_config_enc = encrypt_value(json.dumps(cfg))


async def _resolve_token(integration, user: User) -> str:
    # The token acts on GitHub as its owner: a personal OAuth one only for
    # them, unless they shared it.
    require_oauth_credentials_usable(integration, user.id, is_admin=user.is_admin)
    if integration.access_token_enc:
        return decrypt_value(integration.access_token_enc)
    token = await reveal_field(integration, "api_key_enc")
    if token:
        return token
    raise HTTPException(
        status_code=400,
        detail="GitHub integration has no credentials — connect it first",
    )


def _github_message(resp: httpx.Response) -> str:
    try:
        body = resp.json()
    except ValueError:
        return resp.text[:300]
    return str(body.get("message", "")) if isinstance(body, dict) else ""


_APP_FIX_STEPS = (
    "How to fix:\n"
    "1. GitHub → Settings → Developer settings → GitHub Apps → your app → Permissions & events: "
    "set Repository permissions → Webhooks to 'Read and write', then Save changes.\n"
    "2. GitHub → Settings → Applications → Installed GitHub Apps → Configure (use the organization's "
    "settings for an organization repository): accept the pending permission request and check that "
    "'{repo}' is in Repository access.\n"
    "3. Make sure the GitHub account that authorized this integration is an administrator of '{repo}'.\n"
    "4. Re-authorize this integration, then retry."
)


def _forbidden_detail(resp: httpx.Response, repo: str, token: str) -> str:
    """Turn a GitHub 403 on webhook creation into the one fix that applies."""
    message = _github_message(resp)
    lowered = message.lower()
    said = f'\n\nGitHub said: "{message}"' if message else ""

    if resp.headers.get("x-ratelimit-remaining") == "0" or "rate limit" in lowered:
        return f"GitHub API rate limit reached. Wait a few minutes, then retry.{said}"

    sso = resp.headers.get("x-github-sso", "")
    if sso or "saml" in lowered:
        sso_url = sso.split("url=", 1)[1].strip() if "url=" in sso else ""
        where = f" at {sso_url}" if sso_url else " (GitHub → Settings → Applications)"
        return (
            f"The organization that owns '{repo}' enforces SAML single sign-on. "
            f"Authorize this integration's credential for SSO{where}, then retry.{said}"
        )

    if "ip allow list" in lowered:
        return (
            f"The organization that owns '{repo}' restricts API access with an IP allow list that does "
            "not include this server. An organization owner must add this server's outbound IP, or allow "
            f"installed GitHub Apps in the IP allow list settings.{said}"
        )

    if "oauth app access restrictions" in lowered:
        return (
            f"The organization that owns '{repo}' restricts third-party OAuth apps. An organization owner "
            "must approve this app in Organization settings → Third-party access → OAuth app policy, "
            f"or use a GitHub App instead.{said}"
        )

    if "must have admin rights" in lowered:
        return (
            f"The GitHub account that authorized this integration is not an administrator of '{repo}', "
            "and creating a webhook requires admin access. Ask a repository admin to grant it, or "
            f"re-authorize the integration with an admin account.{said}"
        )

    if "personal access token" in lowered or token.startswith("github_pat_"):
        return (
            f"The fine-grained personal access token cannot manage webhooks on '{repo}'. Edit it in "
            "GitHub → Settings → Developer settings → Personal access tokens: include the repository in "
            f"Repository access and set Repository permissions → Webhooks to 'Read and write'.{said}"
        )

    if token.startswith(("ghp_", "gho_")):
        return (
            f"The token is not allowed to create webhooks on '{repo}'. It needs the 'admin:repo_hook' "
            "scope, and its GitHub account must be an administrator of the repository. Update the token "
            f"scopes (or re-authorize the integration), then retry.{said}"
        )

    return f"The GitHub App cannot create webhooks on '{repo}'.\n\n" + _APP_FIX_STEPS.format(repo=repo) + said


def _webhook_url(integration_id: str, assignment_id: str | None) -> str:
    base = settings.base_url.rstrip("/")
    if assignment_id:
        return f"{base}/api/hooks/integrations/{integration_id}/assignments/{assignment_id}"
    return f"{base}/api/hooks/integrations/{integration_id}"


# ---------------------------------------------------------------------------
# List managed webhooks
# ---------------------------------------------------------------------------


@github_webhook_router.get(
    "/{integration_id}/github-webhooks",
    response_model=ManagedWebhookList,
)
async def list_github_webhooks(
    integration_id: str,
    with_status: bool = False,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return the list of GitHub webhooks managed by this integration.

    ``with_status``: each one's last delivery read on GitHub (``GET .../hooks/{id}/deliveries``), the first
    :data:`STATUS_READ_LIMIT` in parallel, so the CTEM source drawer says which organization delivers (#2962). A
    GitHub answer never fails the list: a hook GitHub no longer knows reads ``missing``, any other ``unreadable``.
    """
    integration = await get_user_integration(db, user.id, integration_id, is_admin=user.is_admin)
    if integration.provider != "github":
        raise HTTPException(status_code=400, detail="Not a GitHub integration")

    cfg = _get_extra_config(integration)
    hooks = [ManagedWebhookStatus(**h) for h in cfg.get(_MANAGED_KEY, [])]
    if with_status and hooks:
        try:
            token = await _resolve_token(integration, user)
        except HTTPException:
            # The credential cannot act on GitHub for this caller: the list stands, its states unread.
            for hook in hooks:
                hook.github_state = "unreadable"
            return ManagedWebhookList(webhooks=hooks)
        route = await integration_egress_route(db, integration)
        async with egress_client(timeout=15, route=route) as client:
            await asyncio.gather(*(_read_last_delivery(client, token, hook) for hook in hooks[:STATUS_READ_LIMIT]))
    return ManagedWebhookList(webhooks=hooks)


async def _read_last_delivery(client: httpx.AsyncClient, token: str, hook: ManagedWebhookStatus) -> None:
    """Fill *hook*'s last delivery from GitHub's newest delivery of it (#2962); never raises."""
    owner_path = "orgs" if hook.org else "repos"
    try:
        resp = await client.get(
            f"{GITHUB_API}/{owner_path}/{hook.repo}/hooks/{hook.hook_id}/deliveries",
            params={"per_page": "1"},
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
        )
    except httpx.HTTPError:
        logger.warning("GitHub webhook deliveries of hook=%s not read", hook.hook_id, exc_info=True)
        hook.github_state = "unreadable"
        return
    if resp.status_code == 404:
        hook.github_state = "missing"
        return
    if resp.status_code >= 400:
        hook.github_state = "unreadable"
        return
    hook.github_state = "ok"
    try:
        deliveries = resp.json()
    except ValueError:
        return
    newest = deliveries[0] if isinstance(deliveries, list) and deliveries and isinstance(deliveries[0], dict) else None
    if newest:
        hook.last_delivery_at = str(newest.get("delivered_at") or "") or None
        code = newest.get("status_code")
        hook.last_delivery_code = code if isinstance(code, int) else None


# ---------------------------------------------------------------------------
# Create a webhook on a GitHub repository
# ---------------------------------------------------------------------------


@github_webhook_router.post(
    "/{integration_id}/github-webhooks",
    response_model=ManagedWebhook,
    status_code=status.HTTP_201_CREATED,
)
async def create_github_webhook(
    integration_id: str,
    body: CreateGitHubWebhookRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Create a GitHub repository webhook pointing to this integration (or a
    specific assignment).

    Requires the GitHub App to have *Webhooks: Read & Write* permission
    on the target repository.
    """
    user_group_ids = await get_user_group_ids(db, user.id)
    integration = await get_user_integration(db, user.id, integration_id, user_group_ids, is_admin=user.is_admin)
    if integration.provider != "github":
        raise HTTPException(status_code=400, detail="Not a GitHub integration")

    if body.target == "assignment" and not body.assignment_id:
        raise HTTPException(
            status_code=400,
            detail="assignment_id is required when target is 'assignment'",
        )

    # Validate repo format: owner/name, or an organization login alone for an organization webhook.
    if body.org:
        if not body.repo or "/" in body.repo:
            raise HTTPException(status_code=400, detail="repo must be the organization login when org is true")
    elif "/" not in body.repo or body.repo.count("/") != 1:
        raise HTTPException(
            status_code=400,
            detail="repo must be in 'owner/name' format",
        )

    token = await _resolve_token(integration, user)
    url = _webhook_url(str(integration.id), body.assignment_id)

    # The stored config as written (merged back below) and the webhook secret it names, resolved.
    cfg = _get_extra_config(integration)
    # One webhook per organization or repository and target: a second one would deliver every event twice (#2962).
    if any(
        str(h.get("repo", "")).lower() == body.repo.lower()
        and bool(h.get("org")) == body.org
        and h.get("target", "integration") == body.target
        and h.get("assignment_id") == body.assignment_id
        for h in cfg.get(_MANAGED_KEY, [])
    ):
        raise HTTPException(
            status_code=409,
            detail=f"This integration already has a webhook on '{body.repo}'.",
        )
    secret = await _webhook_secret(integration)
    # No secret: a delivery is not trusted. Generated here, kept in the integration's encrypted config only, never
    # logged or answered (#2822).
    generated_secret = not secret and body.ensure_secret
    receivers = {"managed_webhooks": 0, "assignment_triggers": 0}
    if generated_secret:
        # Unsigned deliveries already reach it: the secret would make them refused, so the caller confirms (#2854).
        receivers = await _unsigned_receivers(db, str(integration.id), cfg)
        if any(receivers.values()) and not body.confirm_unsigned_impact:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": UNSIGNED_IMPACT_CODE,
                    "message": _unsigned_impact_line(receivers)
                    + " Confirm to sign it, or set the webhook up by hand with the secret.",
                    **receivers,
                },
            )
        secret = secrets.token_hex(32)
        cfg["webhook_secret"] = secret
        # The webhooks made before it sign nothing: their rows say so and offer to send it (#7523).
        _mark_secret_pending(cfg)

    # Create webhook via GitHub API
    gh_url = f"{GITHUB_API}/orgs/{body.repo}/hooks" if body.org else f"{GITHUB_API}/repos/{body.repo}/hooks"
    gh_payload: dict = {
        "name": "web",
        "active": True,
        "events": body.events,
        "config": {
            "url": url,
            "content_type": "json",
            "insecure_ssl": "0",
        },
    }
    if secret:
        gh_payload["config"]["secret"] = secret

    route = await integration_egress_route(db, integration)
    async with egress_client(timeout=20, route=route) as client:
        resp = await client.post(
            gh_url,
            json=gh_payload,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
            },
        )

    if resp.status_code in (403, 404):
        logger.warning(
            "GitHub webhook create returned %s for repo=%s: %s",
            resp.status_code,
            body.repo,
            _github_message(resp),
        )
    if resp.status_code == 404:
        # GitHub answers 404, not 403, when the credential cannot see the repository at all.
        raise HTTPException(
            status_code=404,
            detail=f"Repository '{body.repo}' was not found or is not visible to this integration. "
            "Check the owner/name spelling, that the GitHub App is installed on it (Installed GitHub "
            "Apps → Configure → Repository access), and that the authorizing account can access it.",
        )
    if resp.status_code == 403:
        raise HTTPException(
            status_code=422,
            detail=_forbidden_detail(resp, body.repo, token),
        )
    if resp.status_code == 422:
        detail = resp.json().get("message", resp.text[:300])
        errors = resp.json().get("errors", [])
        if any("already exists" in str(e).lower() for e in errors):
            raise HTTPException(
                status_code=409,
                detail=f"A webhook already exists for this URL on '{body.repo}'.",
            )
        raise HTTPException(
            status_code=422,
            detail=f"GitHub rejected the webhook: {detail}",
        )
    if resp.status_code == 401:
        raise HTTPException(
            status_code=422,
            detail="GitHub rejected the integration's credential (expired or revoked). "
            "Re-authorize this integration, then retry.",
        )
    if resp.status_code >= 500:
        raise HTTPException(
            status_code=502,
            detail=f"GitHub API error ({resp.status_code}): {resp.text[:300]}",
        )
    # Not 502: the frontend treats a 502 as "backend down" and drops the message.
    if resp.status_code >= 400:
        raise HTTPException(
            status_code=422,
            detail=f"GitHub API error ({resp.status_code}): {_github_message(resp) or resp.text[:300]}",
        )

    hook_data = resp.json()
    hook_id = hook_data.get("id")

    managed = ManagedWebhook(
        hook_id=hook_id,
        repo=body.repo,
        events=body.events,
        target=body.target,
        assignment_id=body.assignment_id,
        webhook_url=url,
        created_at=datetime.now(UTC).isoformat(),
        org=body.org,
    )

    # Persist to extra_config
    hooks_list = cfg.get(_MANAGED_KEY, [])
    hooks_list.append(managed.model_dump())
    cfg[_MANAGED_KEY] = hooks_list
    _save_extra_config(integration, cfg)
    await db.flush()

    await log_audit(
        db,
        user=user,
        action="update",
        entity_type="integration",
        entity_id=integration.id,
        entity_name=integration.name,
        summary=f"Created GitHub webhook on {body.repo} → {body.target}"
        + (f". Secret generated: {_unsigned_impact_line(receivers)}" if any(receivers.values()) else ""),
        request=request,
        details={
            "repo": body.repo,
            "org": body.org,
            "events": body.events,
            "target": body.target,
            "secret_generated": generated_secret,
            "unsigned_receivers": receivers,
        },
    )
    # Commit before answering: the get_db teardown only commits after the response is sent.
    await db.commit()

    return managed


# ---------------------------------------------------------------------------
# Generate the webhook secret for a webhook made by hand on GitHub
# ---------------------------------------------------------------------------


class GeneratedWebhookSecret(BaseModel):
    webhook_secret: str


@github_webhook_router.post(
    "/{integration_id}/github-webhooks/secret",
    response_model=GeneratedWebhookSecret,
    status_code=status.HTTP_201_CREATED,
)
async def generate_github_webhook_secret(
    integration_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Generate the integration's webhook secret and answer it once, for a webhook created by hand on GitHub (#2822).

    Refused when a secret is already set: answering it again would reveal it, and the webhooks made by hand would
    keep signing with the old one (a new secret is saved on the integration page, which sends it to the managed
    ones, #7523). The secret is kept in the integration's encrypted config only, never logged.
    """
    user_group_ids = await get_user_group_ids(db, user.id)
    integration = await get_user_integration(db, user.id, integration_id, user_group_ids, is_admin=user.is_admin)
    if integration.provider != "github":
        raise HTTPException(status_code=400, detail="Not a GitHub integration")
    if await _webhook_secret(integration):
        raise HTTPException(
            status_code=409,
            detail="A webhook secret is already set on this integration: paste it on GitHub, or rotate it on the integration page.",
        )
    cfg = _get_extra_config(integration)
    secret = secrets.token_hex(32)
    cfg["webhook_secret"] = secret
    _mark_secret_pending(cfg)
    _save_extra_config(integration, cfg)
    await db.flush()
    await log_audit(
        db,
        user=user,
        action="update",
        entity_type="integration",
        entity_id=integration.id,
        entity_name=integration.name,
        summary="Generated the GitHub webhook secret",
        request=request,
        details={"secret_generated": True},
    )
    await db.commit()
    return GeneratedWebhookSecret(webhook_secret=secret)


# ---------------------------------------------------------------------------
# Ask GitHub to send a test delivery (ping) on a managed webhook
# ---------------------------------------------------------------------------


@github_webhook_router.post(
    "/{integration_id}/github-webhooks/{hook_id}/ping",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def ping_github_webhook(
    integration_id: str,
    hook_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Ask GitHub to send a ping to a managed webhook, so its first delivery shows without waiting for an alert (#2822)."""
    user_group_ids = await get_user_group_ids(db, user.id)
    integration = await get_user_integration(db, user.id, integration_id, user_group_ids, is_admin=user.is_admin)
    if integration.provider != "github":
        raise HTTPException(status_code=400, detail="Not a GitHub integration")
    hook_entry = next(
        (h for h in _get_extra_config(integration).get(_MANAGED_KEY, []) if h.get("hook_id") == hook_id), None
    )
    if not hook_entry:
        raise HTTPException(status_code=404, detail="Webhook not found in managed list")
    token = await _resolve_token(integration, user)
    owner_path = "orgs" if hook_entry.get("org") else "repos"
    route = await integration_egress_route(db, integration)
    async with egress_client(timeout=15, route=route) as client:
        resp = await client.post(
            f"{GITHUB_API}/{owner_path}/{hook_entry.get('repo', '')}/hooks/{hook_id}/pings",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
        )
    if resp.status_code >= 400:
        raise HTTPException(
            status_code=422,
            detail=f"GitHub did not send the test delivery ({resp.status_code}): {_github_message(resp) or resp.text[:300]}",
        )


# ---------------------------------------------------------------------------
# Add the missing CTEM events to a managed webhook
# ---------------------------------------------------------------------------


@github_webhook_router.post(
    "/{integration_id}/github-webhooks/{hook_id}/events",
    response_model=ManagedWebhook,
)
async def complete_github_webhook_events(
    integration_id: str,
    hook_id: int,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ManagedWebhook:
    """Add to a managed webhook the events the CTEM GitHub sources read and it does not send (#6860).

    Administrators only. The events it sends are read on GitHub first and all kept, the ones a person ticked there
    included; its URL, secret and state are never sent, so GitHub leaves them as they are.
    """
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="Only an administrator can update this webhook")
    user_group_ids = await get_user_group_ids(db, user.id)
    integration = await get_user_integration(db, user.id, integration_id, user_group_ids, is_admin=user.is_admin)
    if integration.provider != "github":
        raise HTTPException(status_code=400, detail="Not a GitHub integration")
    cfg = _get_extra_config(integration)
    hook_entry = next((h for h in cfg.get(_MANAGED_KEY, []) if h.get("hook_id") == hook_id), None)
    if not hook_entry:
        raise HTTPException(status_code=404, detail="Webhook not found in managed list")
    if hook_entry.get("target", "integration") != "integration":
        raise HTTPException(status_code=400, detail="This webhook feeds an assignment, not the CTEM sources")

    repo = str(hook_entry.get("repo") or "")
    token = await _resolve_token(integration, user)
    gh_url = f"{GITHUB_API}/{'orgs' if hook_entry.get('org') else 'repos'}/{repo}/hooks/{hook_id}"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    route = await integration_egress_route(db, integration)
    async with egress_client(timeout=20, route=route) as client:
        resp = await client.get(gh_url, headers=headers)
        _raise_for_update(resp, repo, token)
        sent = [str(e) for e in resp.json().get("events") or []]
        added = [] if "*" in sent else [e for e in webhook_events("github") if e not in sent]
        if added:
            # GitHub replaces the list it is sent: the whole of it, the present ones first.
            resp = await client.patch(gh_url, json={"events": [*sent, *added]}, headers=headers)
            _raise_for_update(resp, repo, token)

    hook_entry["events"] = [*sent, *added]
    _save_extra_config(integration, cfg)
    await db.flush()
    await log_audit(
        db,
        user=user,
        action="update",
        entity_type="integration",
        entity_id=integration.id,
        entity_name=integration.name,
        summary=f"Updated GitHub webhook events on {repo}",
        request=request,
        details={"repo": repo, "hook_id": hook_id, "added": added},
    )
    # Commit before answering: the get_db teardown only commits after the response is sent.
    await db.commit()
    return ManagedWebhook(**hook_entry)


def _raise_for_update(resp: httpx.Response, repo: str, token: str) -> None:
    """Refuse with the one fix that applies when GitHub did not read or update a webhook (#6860)."""
    if resp.status_code < 400:
        return
    if resp.status_code == 404:
        raise HTTPException(
            status_code=404,
            detail=f"GitHub no longer has this webhook on '{repo}', or the integration cannot see it. "
            "Remove it here and create it again, or check the integration's access.",
        )
    if resp.status_code == 403:
        raise HTTPException(status_code=422, detail=_forbidden_detail(resp, repo, token))
    if resp.status_code == 401:
        raise HTTPException(
            status_code=422,
            detail="GitHub rejected the integration's credential (expired or revoked). "
            "Re-authorize this integration, then retry.",
        )
    # Not 502: the frontend treats a 502 as "backend down" and drops the message.
    raise HTTPException(
        status_code=422,
        detail=f"GitHub did not update the webhook ({resp.status_code}): {_github_message(resp) or resp.text[:300]}",
    )


# ---------------------------------------------------------------------------
# Send GitHub the integration's webhook secret (#7523)
# ---------------------------------------------------------------------------

#: Why GitHub was not given the secret, for the page to say in the reader's language.
SECRET_ERRORS = ("missing", "forbidden", "credential", "rate_limited", "no_answer", "unreadable", "refused")
#: The webhooks updated at once, the seconds one answer and all of them may take: the edit waits for them.
_SECRET_PARALLEL = 5
_SECRET_TIMEOUT = 15
_SECRET_BUDGET_SECONDS = 40.0
#: The times a secret replaced while it was being sent is sent again.
_SECRET_ROUNDS = 3
_MAX_DETAIL_CHARS = 300

_Outcome = tuple[str, str]
_SECRET_FIELDS = ("secret_state", "secret_error", "secret_detail", "secret_at")


def _managed(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    return [h for h in cfg.get(_MANAGED_KEY) or [] if isinstance(h, dict)]


def _mark_secret_pending(cfg: dict[str, Any]) -> bool:
    """Say on every managed webhook of *cfg* that GitHub does not have its secret yet; whether there is one."""
    hooks = _managed(cfg)
    for hook in hooks:
        for name in _SECRET_FIELDS:
            hook.pop(name, None)
        hook["secret_state"] = "pending"  # noqa: S105 - a state, not a secret
    return bool(hooks)


async def _follow_secret(db: AsyncSession, integration: Integration, update: IntegrationUpdate) -> None:
    """``on_update``: a new webhook secret is sent to the managed webhooks once the edit is committed.

    Read as stored: the mask sent back or the same reference changes nothing and asks GitHub nothing. A cleared secret
    is no rotation: GitHub is left as it is, and nothing is pending any more. The list of webhooks is this module's:
    the copy an edit form sends back may be older than the result of the last send, so the stored one stays.
    """
    if update.previous_extra_config is None:
        return
    cfg = _get_extra_config(integration)
    kept = update.previous_extra_config.get(_MANAGED_KEY)
    stale = kept is not None and cfg.get(_MANAGED_KEY) != kept
    if stale:
        cfg[_MANAGED_KEY] = kept
    secret = str(cfg.get("webhook_secret") or "")
    if secret == str(update.previous_extra_config.get("webhook_secret") or ""):
        if stale:
            _save_extra_config(integration, cfg)
            await db.flush()
        return
    if not secret:
        for hook in _managed(cfg):
            for name in _SECRET_FIELDS:
                hook.pop(name, None)
    elif _mark_secret_pending(cfg):
        update.after_commit.add(send_webhook_secret, integration.id, update.actor.id, update.request)
    _save_extra_config(integration, cfg)
    await db.flush()


register_lifecycle("github", on_update=_follow_secret)


async def send_webhook_secret(
    integration_id: uuid.UUID, actor_id: uuid.UUID, request: Request | None = None, hook_id: int | None = None
) -> None:
    """Send GitHub the secret of the integration for its managed webhooks, *hook_id* alone when given.

    One failure never stops the others: each webhook keeps its own result. No session is held while GitHub answers. A
    secret replaced meanwhile is sent again, to them all, so the last one saved is the one GitHub keeps.
    """
    for _round in range(_SECRET_ROUNDS):
        async with database.async_session() as db:
            integration = await db.get(Integration, integration_id)
            actor = await db.get(User, actor_id)
            if integration is None or actor is None:
                return
            cfg = _get_extra_config(integration)
            stored = str(cfg.get("webhook_secret") or "")
            hooks = [h for h in _managed(cfg) if hook_id is None or h.get("hook_id") == hook_id]
            if not stored or not hooks:
                return
            secret, token, refused = await _secret_and_token(integration, actor)
            route = await integration_egress_route(db, integration)
        if refused:
            outcomes = {h["hook_id"]: (refused, "") for h in hooks}
        else:
            async with egress_client(timeout=_SECRET_TIMEOUT, route=route) as client:
                outcomes = await _send_all(client, token, secret, hooks)
        if await _keep_outcomes(integration_id, actor_id, request, stored, outcomes):
            return
        hook_id = None
    logger.warning("GitHub webhook secret of integration=%s replaced again while it was sent", integration_id)


async def _secret_and_token(integration: Integration, actor: User) -> tuple[str, str, str]:
    """``(secret, token, why neither can be used)``: a vault reference resolved, the token the *actor* may use."""
    try:
        secret = await _webhook_secret(integration)
    except Exception as exc:
        logger.warning("GitHub webhook secret of integration=%s not read: %s", integration.id, type(exc).__name__)
        secret = ""
    if not secret:
        return "", "", "unreadable"
    try:
        return secret, await _resolve_token(integration, actor), ""
    except Exception as exc:
        logger.warning("GitHub credential of integration=%s not usable: %s", integration.id, type(exc).__name__)
        return "", "", "credential"


async def _send_all(
    client: httpx.AsyncClient, token: str, secret: str, hooks: Collection[dict[str, Any]]
) -> dict[int, _Outcome]:
    """What GitHub answered per webhook, ``(error, its words)``; the ones past the budget read ``no_answer``."""
    gate = asyncio.Semaphore(_SECRET_PARALLEL)

    async def send(hook: dict[str, Any]) -> _Outcome:
        async with gate:
            return await _send_one(client, token, secret, hook)

    tasks = {hook["hook_id"]: asyncio.create_task(send(hook)) for hook in hooks}
    _done, late = await asyncio.wait(tasks.values(), timeout=_SECRET_BUDGET_SECONDS)
    for task in late:
        task.cancel()
    await asyncio.gather(*late, return_exceptions=True)
    return {found: ("no_answer", "") if task in late else task.result() for found, task in tasks.items()}


async def _send_one(client: httpx.AsyncClient, token: str, secret: str, hook: dict[str, Any]) -> _Outcome:
    """Change the secret of one webhook alone; never raises.

    GitHub's webhook configuration endpoint changes the properties it is given. The webhook's own endpoint would
    replace the whole ``config``, its URL included.
    """
    owner_path = "orgs" if hook.get("org") else "repos"
    try:
        resp = await client.patch(
            f"{GITHUB_API}/{owner_path}/{hook.get('repo', '')}/hooks/{hook['hook_id']}/config",
            json={"secret": secret},
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
        )
    except httpx.HTTPError as exc:
        logger.warning("GitHub webhook secret not sent to hook=%s: %s", hook["hook_id"], type(exc).__name__)
        return "no_answer", ""
    if resp.status_code < 400:
        return "", ""
    said = _github_message(resp).replace(secret, "***")[:_MAX_DETAIL_CHARS]
    logger.warning("GitHub webhook secret refused for hook=%s: %s", hook["hook_id"], resp.status_code)
    if resp.status_code == 429 or resp.headers.get("x-ratelimit-remaining") == "0" or "rate limit" in said.lower():
        return "rate_limited", said
    return {401: "credential", 403: "forbidden", 404: "missing"}.get(resp.status_code, "refused"), said


async def _keep_outcomes(
    integration_id: uuid.UUID,
    actor_id: uuid.UUID,
    request: Request | None,
    sent: str,
    outcomes: dict[int, _Outcome],
) -> bool:
    """Store each webhook's result and audit them; ``False``, nothing stored, when the secret changed meanwhile."""
    async with database.async_session() as db:
        integration = (
            await db.execute(select(Integration).where(Integration.id == integration_id).with_for_update())
        ).scalar_one_or_none()
        actor = await db.get(User, actor_id)
        if integration is None or actor is None:
            return True
        cfg = _get_extra_config(integration)
        current = str(cfg.get("webhook_secret") or "")
        if current != sent:
            return not current
        updated: list[str] = []
        failed: list[dict[str, str]] = []
        for hook in _managed(cfg):
            if (outcome := outcomes.get(hook.get("hook_id", 0))) is None:
                continue
            error, said = outcome
            repo = str(hook.get("repo") or "")
            hook["secret_state"] = "failed" if error else "sent"
            hook["secret_error"], hook["secret_detail"] = error or None, said or None
            hook["secret_at"] = datetime.now(UTC).isoformat()
            if error:
                failed.append({"repo": repo, "reason": error})
            else:
                updated.append(repo)
        _save_extra_config(integration, cfg)
        await log_audit(
            db,
            user=actor,
            action="update",
            entity_type="integration",
            entity_id=integration.id,
            entity_name=integration.name,
            summary=f"Sent the webhook secret to GitHub: {len(updated)} webhook(s) updated, {len(failed)} not updated",
            request=request,
            details={"updated": updated, "failed": failed},
        )
        await db.commit()
    return True


@github_webhook_router.post("/{integration_id}/github-webhooks/{hook_id}/secret", response_model=ManagedWebhook)
async def send_github_webhook_secret(
    integration_id: str,
    hook_id: int,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ManagedWebhook:
    """Send GitHub the integration's webhook secret for one managed webhook, nobody typing it again (#7523).

    Its other settings stay as they are. The answer is the webhook with its result, a refusal of GitHub included.
    """
    user_group_ids = await get_user_group_ids(db, user.id)
    integration = await get_user_integration(db, user.id, integration_id, user_group_ids, is_admin=user.is_admin)
    if integration.provider != "github":
        raise HTTPException(status_code=400, detail="Not a GitHub integration")
    if not can_manage(user, integration, user_group_ids):
        raise HTTPException(status_code=403, detail="You don't have permission to edit this integration.")
    cfg = _get_extra_config(integration)
    if not any(h.get("hook_id") == hook_id for h in _managed(cfg)):
        raise HTTPException(status_code=404, detail="Webhook not found in managed list")
    if not cfg.get("webhook_secret"):
        raise HTTPException(status_code=409, detail="This integration has no webhook secret: set one first.")
    await send_webhook_secret(integration.id, user.id, request, hook_id)
    await db.refresh(integration)
    hook = next((h for h in _managed(_get_extra_config(integration)) if h.get("hook_id") == hook_id), None)
    if hook is None:
        raise HTTPException(status_code=404, detail="Webhook not found in managed list")
    return ManagedWebhook(**hook)


# ---------------------------------------------------------------------------
# Delete a managed webhook
# ---------------------------------------------------------------------------


@github_webhook_router.delete(
    "/{integration_id}/github-webhooks/{hook_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_github_webhook(
    integration_id: str,
    hook_id: int,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete a managed GitHub repository webhook."""
    user_group_ids = await get_user_group_ids(db, user.id)
    integration = await get_user_integration(db, user.id, integration_id, user_group_ids, is_admin=user.is_admin)
    if integration.provider != "github":
        raise HTTPException(status_code=400, detail="Not a GitHub integration")

    cfg = _get_extra_config(integration)
    hooks_list: list[dict] = cfg.get(_MANAGED_KEY, [])

    # Find the webhook in the managed list
    hook_entry = next((h for h in hooks_list if h.get("hook_id") == hook_id), None)
    if not hook_entry:
        raise HTTPException(status_code=404, detail="Webhook not found in managed list")

    repo = hook_entry.get("repo", "")
    token = await _resolve_token(integration, user)

    # Delete from GitHub (best-effort — the hook may already be gone)
    owner_path = "orgs" if hook_entry.get("org") else "repos"
    gh_url = f"{GITHUB_API}/{owner_path}/{repo}/hooks/{hook_id}"
    route = await integration_egress_route(db, integration)
    async with egress_client(timeout=15, route=route) as client:
        resp = await client.delete(
            gh_url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
            },
        )
    if resp.status_code not in (204, 404):
        logger.warning(
            "GitHub webhook delete returned %s for repo=%s hook=%s: %s",
            resp.status_code,
            repo,
            hook_id,
            resp.text[:200],
        )

    # Remove from persisted list
    cfg[_MANAGED_KEY] = [h for h in hooks_list if h.get("hook_id") != hook_id]
    _save_extra_config(integration, cfg)
    await db.flush()

    await log_audit(
        db,
        user=user,
        action="update",
        entity_type="integration",
        entity_id=integration.id,
        entity_name=integration.name,
        summary=f"Deleted GitHub webhook on {repo}",
        request=request,
        details={"repo": repo, "hook_id": hook_id},
    )
    # Commit before answering: the get_db teardown only commits after the response is sent.
    await db.commit()
