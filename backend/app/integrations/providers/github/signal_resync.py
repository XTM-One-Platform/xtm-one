# SPDX-License-Identifier: Apache-2.0

"""GitHub's route of the CTEM signal resync (#2578, #3193): the open Dependabot alerts of what each integration listens on."""

from __future__ import annotations

import functools
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from app.core import egress
from app.services.ctem.cases import source_events
from app.services.ctem.scheduling import signal_resync as resync

from . import _common as github

logger = logging.getLogger(__name__)

_KEY = "github"
_NAME = "GitHub"


async def organizations(integration: Any) -> list[str]:
    """The organization logins a GitHub token holder records installations on, read per installation.

    Each installation's login and account type are read together (the binding metadata
    sorts the two lists apart, so pairing them would mismatch); ``[]`` on any read failure.
    The column may hold vault references, so it is read through ``reveal_json_field``; a
    person's own credential (``per_user``) reads its account's extra, as the OAuth callback
    writes it (#3157).
    """
    from app.services.integration_user_credentials import account_extra, is_user_credential
    from app.services.vault import reveal_json_field

    if not getattr(integration, "extra_config_enc", None):
        return []
    try:
        if is_user_credential(integration):
            extra = account_extra(integration)
        else:
            extra = await reveal_json_field(integration, "extra_config_enc")
        installs = (extra.get("installations") if isinstance(extra, dict) else None) or []
    except Exception:
        logger.info("CTEM resync: GitHub installations not read", exc_info=True)
        return []
    logins = [
        str(inst.get("account_login") or "").strip()
        for inst in installs
        if isinstance(inst, dict) and str(inst.get("account_type") or "").lower() == "organization"
    ]
    return list(dict.fromkeys(login for login in logins if login))


#: Pages of ``GET /user/installations`` or ``GET /user/orgs`` the route reads at most.
_ORG_PAGES = 10


async def _pages(client: Any, url: str, token: str, action: str) -> tuple[list[Any] | None, str | None]:
    """Every page of a GitHub list (bounded), or ``(None, error)`` when the first page is refused."""
    items: list[Any] = []
    next_url: str | None = f"{url}?per_page=100"
    for _ in range(_ORG_PAGES):
        if not next_url:
            break
        resp, err = await github.safe_request(
            client, "get", next_url, github._PROVIDER, action, headers=github._headers(token)
        )
        if err or resp is None:
            if not items:
                return None, err or "no answer"
            break
        body = resp.json()
        page = body.get("installations") if isinstance(body, dict) else body
        if not isinstance(page, list):
            return (items, None) if items else (None, "an unexpected answer")
        items.extend(page)
        next_url = (getattr(resp, "links", None) or {}).get("next", {}).get("url")
    return items, None


async def token_organizations(client: Any, token: str) -> tuple[list[str], str, str | None]:
    """The organization logins *token* reaches, the sources asked, and the read error (#3157).

    As the agents' ``list_github_organizations`` tool: the organizations of the GitHub App
    installations the token sees (``GET /user/installations``, account type
    ``Organization``), else, for a token outside a GitHub App or one that sees none, its
    organizations (``GET /user/orgs``). The error is set only when no source answered.
    """
    asked = ["GET /user/installations"]
    installs, err = await _pages(client, f"{github._BASE_URL}/user/installations", token, "list installations")
    logins = [
        str((inst.get("account") or {}).get("login") or "").strip()
        for inst in installs or []
        if isinstance(inst, dict) and str((inst.get("account") or {}).get("type") or "").lower() == "organization"
    ]
    found = list(dict.fromkeys(login for login in logins if login))
    if found:
        return found, asked[0], None
    asked.append("GET /user/orgs")
    orgs, org_err = await _pages(client, f"{github._BASE_URL}/user/orgs", token, "list organizations")
    if orgs is None and installs is None:
        return [], " and ".join(asked), str(org_err or err)
    logins = [str(org.get("login") or "").strip() for org in orgs or [] if isinstance(org, dict)]
    return list(dict.fromkeys(login for login in logins if login)), " and ".join(asked), None


#: Where the route's targets came from (#3193): the integration's managed webhooks, the
#: holder's recorded installations, or the organizations its token reaches (only when neither).
SCOPE_WEBHOOKS = "webhooks"
SCOPE_INSTALLATIONS = "installations"
SCOPE_TOKEN = "token"  # noqa: S105 - a scope name, not a secret


async def webhook_targets(integration: Any) -> list[str]:
    """The organizations and repositories the integration's managed webhooks listen on (#3193).

    ``extra_config["managed_webhooks"]`` as ``integration_github_webhooks`` writes it: an
    organization webhook (``org`` true) gives its login, a repository webhook ``owner/name``.
    Every managed webhook delivers to ``note_event`` with this integration's id, whatever its
    target, so each one is a live scope. ``[]`` when none is recorded or on a read failure.
    """
    from app.services.vault import reveal_json_field

    if not getattr(integration, "extra_config_enc", None):
        return []
    try:
        extra = await reveal_json_field(integration, "extra_config_enc")
        hooks = (extra.get("managed_webhooks") if isinstance(extra, dict) else None) or []
    except Exception:
        logger.info("CTEM resync: GitHub managed webhooks not read", exc_info=True)
        return []
    targets = [str(hook.get("repo") or "").strip().strip("/") for hook in hooks if isinstance(hook, dict)]
    return list(dict.fromkeys(target for target in targets if target))


def alerts_path(target: str) -> str:
    """The Dependabot alerts path of one target: ``owner/name`` a repository, else an organization."""
    return f"/repos/{target}/dependabot/alerts" if "/" in target else f"/orgs/{target}/dependabot/alerts"


async def read_targets(
    sessions: Any, integration: Any, actor_id: Any, client: Any
) -> tuple[str | None, list[str], str | None, str | None]:
    """The token, the targets, the error when there is nothing to read, and the scope of one integration.

    A target is an organization login or an ``owner/name`` repository. The scope of a replay
    is the scope of live intake (#3193): the integration's managed webhooks first, else the
    holder's recorded installations, else, only when it has neither, the organizations the
    token of the holder the agents use for the purge's administrator reaches (#3157).
    """
    label = resync.integration_label(_NAME, integration)
    holder, token = await resync.starter_credential(sessions, integration, _KEY, actor_id)
    if not token:
        return None, [], f"{label}: no credential ({resync.PURGE_STARTER_CREDENTIAL})", None
    targets = await webhook_targets(integration)
    if targets:
        return token, targets, None, SCOPE_WEBHOOKS
    logins = await organizations(holder)
    if logins:
        return token, logins, None, SCOPE_INSTALLATIONS
    logins, asked, err = await token_organizations(client, token)
    if logins:
        return token, logins, None, SCOPE_TOKEN
    if err:
        return (
            None,
            [],
            f"{label}: the token's organizations were not read ({asked}: {err}; {resync.PURGE_STARTER_CREDENTIAL})"[
                :300
            ],
            SCOPE_TOKEN,
        )
    return (
        None,
        [],
        f"{label}: no webhook, no organization recorded and the token reaches no organization "
        f"(asked {asked}; {resync.PURGE_STARTER_CREDENTIAL})",
        SCOPE_TOKEN,
    )


async def resync_signals(
    sessions: Any,
    *,
    actor_id: Any = None,
    windows: dict[str, int | None] | None = None,
    now: datetime | None = None,
    note: Callable[..., Awaitable[bool]] | None = None,
) -> dict[str, Any]:
    """Path 3: the open Dependabot alerts of each target an integration listens on (#3193).

    The targets and their scope (:func:`read_targets`) are reported in ``targets`` and
    ``scope``; every replayed delivery is marked a replay (``replay=True``) so its signal does
    not read as a live delivery, the listener's source key kept for the exclusions.
    """
    notify = note or source_events.note_event
    windows = windows or resync.default_spans()
    out = resync.route_counts(_KEY, windows)
    since = resync.window_start(now or datetime.now(UTC), windows.get(_KEY))
    integrations = await resync.visible_integrations(sessions, _KEY, actor_id)
    if not integrations:
        out["skipped"] = "no GitHub integration is visible to the administrator who started the purge"
        return out
    out["targets"] = []
    scopes: list[str] = []
    for integration in integrations:
        label = resync.integration_label(_NAME, integration)
        async with egress.egress_client(timeout=30) as client:
            token, targets, problem, scope = await read_targets(sessions, integration, actor_id, client)
            if scope and scope not in scopes:
                scopes.append(scope)
                out["scope"] = ", ".join(scopes)
            if problem or not token:
                out["errors"].append(problem or f"{label}: no credential")
                continue
            for target in targets:
                if target not in out["targets"]:
                    out["targets"].append(target)
                url: str | None = f"{github._BASE_URL}{alerts_path(target)}?state=open&per_page=100"
                while url and out["read"] < resync.MAX_PER_ROUTE:
                    resp, err = await github.safe_request(
                        client,
                        "get",
                        url,
                        github._PROVIDER,
                        f"list the Dependabot alerts of {target}",
                        headers=github._headers(token),
                    )
                    if err or resp is None:
                        out["errors"].append(
                            f"{label}, {target}: {err or 'no answer'} ({resync.PURGE_STARTER_CREDENTIAL})"[:300]
                        )
                        break
                    async with resync.Batch() as batch:
                        for alert in resp.json() or []:
                            if not isinstance(alert, dict) or not resync.in_window(alert, since, ("created_at",)):
                                continue
                            out["read"] += 1
                            await resync.tick()
                            repository = alert.get("repository") or {}
                            payload = {"action": "reopened", "alert": alert, "repository": repository}
                            call = functools.partial(
                                notify,
                                _KEY,
                                "dependabot_alert.reopened",
                                payload,
                                verified=True,
                                integration_id=str(integration.id),
                                replay=True,
                            )
                            subject = f"github:{(repository or {}).get('id') or ''}:{alert.get('number') or ''}"
                            await batch.add(subject, out, call)
                    url = (getattr(resp, "links", None) or {}).get("next", {}).get("url")
    return out


async def check_signals(sessions: Any, actor_id: Any) -> list[str]:
    """Whether each GitHub integration the administrator may see has a token and a target to read."""
    found = []
    for integration in await resync.visible_integrations(sessions, _KEY, actor_id):
        async with egress.egress_client(timeout=15) as client:
            problem = (await read_targets(sessions, integration, actor_id, client))[2]
        found.append(problem or "ok")
    return found
