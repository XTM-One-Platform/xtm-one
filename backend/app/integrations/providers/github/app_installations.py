# SPDX-License-Identifier: Apache-2.0

"""The GitHub App installations an integration records, learned while it connects.

Two moments: an install made from GitHub's own pages, whose callback names no
user and no integration (:func:`handle_app_install`), and a Connect whose new
token sees installations the integration does not record yet
(:func:`installations_seen_on_connect`). Reached through the provider's
connection adapter; ``api/oauth_callbacks.py`` names no provider.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from collections.abc import Awaitable

from fastapi import Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import release_db_connection_before_loop
from app.core.egress import egress_client
from app.core.rate_limit import enforce_rate_limit
from app.core.security import decrypt_value
from app.core.utils import format_exception_message
from app.models.integration import Integration
from app.models.oauth_default import OAuthDefault
from app.models.user import User
from app.services.audit import log_system_audit
from app.services.integration_state import INTEGRATION_CONNECTED
from app.services.integration_user_credentials import account_extra, save_account_extra
from app.services.vault import SecretUnavailableError, reveal_field

from ._common import GITHUB_API

logger = logging.getLogger(__name__)

# A state-less install proves ownership by comparing GitHub accounts.
# Bounded: a sluggish GitHub costs the redirect a moment, not a minute.
_INSTALL_PROOF_TIMEOUT_SECS = 10
_INSTALL_PROOF_BUDGET_SECS = 20.0
_INSTALL_PROOF_CONCURRENCY = 5
_INSTALL_PROOF_MAX_CANDIDATES = 50
_INSTALLATIONS_PER_PAGE = 100
_INSTALLATIONS_MAX_PAGES = 10
# One paged ``GET /user/installations`` while a Connect waits on its redirect.
_CONNECT_INSTALLATIONS_BUDGET_SECS = 20.0
# A legitimate install is one callback, a retried one a few.
_INSTALL_CALLBACK_WINDOW_SECS = 600
_INSTALL_CALLBACKS_PER_CLIENT = 30
_INSTALL_CALLBACKS_PER_INSTALLATION = 10
# GitHub installation ids are integers; anything else is a crafted callback.
_GITHUB_INSTALLATION_ID = re.compile(r"[0-9]{1,20}")


async def handle_app_install(
    code: str,
    installation_id: str,
    db: AsyncSession,
    request: Request | None = None,
) -> RedirectResponse:
    """Handle GitHub App installation callback (no state parameter).

    When a user installs a GitHub App from the GitHub UI, GitHub redirects to
    the callback URL with ``code``, ``installation_id``, and
    ``setup_action=install`` — but **no** ``state`` parameter: nothing names
    the XTM One user who installed it, nor an integration. This handler used
    to write the installer's token and the installation onto whichever GitHub
    integration it found first, possibly another user's. It now
    exchanges the code only to learn, from GitHub, whose account installed
    and whether that account sees the installation, and records the
    installation on the integrations proven to be that account's
    (``_installer_integrations``). The installer's token is stored nowhere:
    each of them already holds a working token of the same account. A
    waiting integration is connected from its page, whose flow carries a
    ``state`` naming it (``api.oauth_callbacks``).
    """

    if not _GITHUB_INSTALLATION_ID.fullmatch(installation_id):
        logger.warning("GitHub App install callback with a malformed installation id: nothing recorded")
        return RedirectResponse(url=f"{settings.frontend_url}/integrations?github_installed=true")

    # Each accepted callback asks GitHub once per candidate integration. The
    # installation bucket is keyed on the id checked numeric just above.
    if request is not None:
        await enforce_rate_limit(
            request,
            "github-app-install",
            limit=_INSTALL_CALLBACKS_PER_CLIENT,
            window_seconds=_INSTALL_CALLBACK_WINDOW_SECS,
        )
    await enforce_rate_limit(
        None,
        "github-app-install-installation",
        limit=_INSTALL_CALLBACKS_PER_INSTALLATION,
        window_seconds=_INSTALL_CALLBACK_WINDOW_SECS,
        bucket=installation_id,
    )

    # 1. Find GitHub OAuth credentials ---------------------------------
    #    Prefer admin-configured OAuthDefault, then fall back to any
    #    GitHub integration that has client_id_enc set.
    client_id: str | None = None
    client_secret: str = ""

    default_result = await db.execute(select(OAuthDefault).where(OAuthDefault.provider == "github"))
    oauth_default = default_result.scalar_one_or_none()
    if oauth_default:
        client_id = decrypt_value(oauth_default.client_id_enc)
        # The secret may be a vault reference: resolved here, and an
        # unreadable vault ends the install like missing credentials would.
        try:
            client_secret = await reveal_field(oauth_default, "client_secret_enc") or ""
        except SecretUnavailableError as exc:
            logger.error(
                "GitHub App install callback: the GitHub OAuth default's client secret "
                "cannot be read from its vault (%s)",
                exc,
            )
            return RedirectResponse(url=f"{settings.frontend_url}/integrations?error=github_token_exchange_failed")

    if not client_id:
        result = await db.execute(
            select(Integration)
            .where(
                Integration.provider == "github",
                Integration.client_id_enc.isnot(None),
            )
            .order_by(Integration.created_at.desc())
        )
        any_gh = result.scalars().first()
        if any_gh and any_gh.client_id_enc:
            client_id = decrypt_value(any_gh.client_id_enc)
            client_secret = await reveal_field(any_gh, "client_secret_enc") or ""

    if not client_id:
        logger.warning("GitHub App install callback but no GitHub integration with OAuth credentials found")
        return RedirectResponse(url=f"{settings.frontend_url}/integrations?error=no_github_credentials")

    # Only GitHub is asked until the candidates are read: no pooled
    # connection is held across the exchange and the proof below.
    await release_db_connection_before_loop(db)

    # 2. Exchange the code for tokens -----------------------------------
    token_url = "https://github.com/login/oauth/access_token"  # noqa: S105
    # OAuth endpoint URL, not a credential.
    redirect_uri = f"{settings.base_url}/api/oauth/callback"

    try:
        async with egress_client(timeout=30) as client:
            resp = await client.post(
                token_url,
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "code": code,
                    "redirect_uri": redirect_uri,
                },
                headers={"Accept": "application/json"},
            )
            resp.raise_for_status()
            tokens = resp.json()
    except Exception as exc:
        logger.error("Failed to exchange GitHub App install code: %s", format_exception_message(exc))
        return RedirectResponse(url=f"{settings.frontend_url}/integrations?error=github_token_exchange_failed")

    access_token = tokens.get("access_token", "")
    if not access_token:
        error = tokens.get("error_description") or tokens.get("error", "unknown")
        logger.warning("GitHub App install: no access_token in response: %s", error)
        return RedirectResponse(url=f"{settings.frontend_url}/integrations?error=github_no_token")

    # 3. What the installer's own token proves -----------------
    #    No state names the XTM One user or the integration: GitHub's answers
    #    about the exchanged token are the only proof. The installation must
    #    be one the installer sees - the query string alone proves nothing.
    #    One deadline bounds every proof call, whatever the pages.
    deadline = time.monotonic() + _INSTALL_PROOF_BUDGET_SECS
    installer_account = await _before(deadline, _github_account_id(access_token))
    install_entry = await _before(deadline, _installation_seen_by(access_token, installation_id))
    if installer_account is None or install_entry is None:
        logger.warning(
            "GitHub App installed (installation_id=%s) but the installer's token does not "
            "show %s: the installation is recorded on no integration",
            installation_id,
            "whose account it is" if installer_account is None else "this installation",
        )
        return RedirectResponse(url=f"{settings.frontend_url}/integrations?github_installed=true")

    # 4. Record it on the installer's own integrations ------------------
    proven = await _installer_integrations(db, client_id, installer_account, deadline)
    targets, token_changed = await _record_on_proven(db, proven, client_id, install_entry)
    for target in targets:
        await _audit_recorded_installation(db, target, install_entry)
    if token_changed:
        targets += await _record_after_token_change(
            db, token_changed, client_id, installer_account, install_entry, deadline
        )
    if not targets:
        logger.info(
            "GitHub App installed (installation_id=%s): no integration of this app connected "
            "with the installer's GitHub account records installations; none updated",
            installation_id,
        )
        await db.rollback()
        return RedirectResponse(url=f"{settings.frontend_url}/integrations?github_installed=true")
    await db.commit()

    logger.info(
        "GitHub App installed: integrations=%s installation_id=%s",
        [str(target.id) for target in targets],
        installation_id,
    )

    # Nothing says whose browser this is, and a row proven to be the
    # installer's GitHub account may be another XTM One user's: no id.
    return RedirectResponse(url=f"{settings.frontend_url}/integrations?connected=github")


def _github_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}


async def _before[AnswerT](deadline: float, call: Awaitable[AnswerT]) -> AnswerT | None:
    """*call*'s answer, or None once *deadline* (``time.monotonic``) has passed."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        if asyncio.iscoroutine(call):
            call.close()
        return None
    try:
        return await asyncio.wait_for(call, timeout=remaining)
    except TimeoutError:
        logger.warning("GitHub App install: GitHub did not answer within the proof budget")
        return None


async def _github_account_id(token: str) -> str | None:
    """The GitHub account a user token acts as (``GET /user``), or None."""
    try:
        async with egress_client(timeout=_INSTALL_PROOF_TIMEOUT_SECS) as gh_client:
            resp = await gh_client.get(f"{GITHUB_API}/user", headers=_github_headers(token))
        data = resp.json() if resp.is_success else None
    except Exception as exc:
        logger.debug("Could not read a GitHub account: %s", format_exception_message(exc))
        return None
    account_id = data.get("id") if isinstance(data, dict) else None
    if account_id is None or isinstance(account_id, bool):
        return None
    return str(account_id)


async def _installation_seen_by(token: str, installation_id: str) -> dict[str, str] | None:
    """The installation's entry when *token* sees it (``GET /user/installations``)."""
    try:
        async with egress_client(timeout=_INSTALL_PROOF_TIMEOUT_SECS) as gh_client:
            for page in range(1, _INSTALLATIONS_MAX_PAGES + 1):
                resp = await gh_client.get(
                    f"{GITHUB_API}/user/installations",
                    headers=_github_headers(token),
                    params={"per_page": str(_INSTALLATIONS_PER_PAGE), "page": str(page)},
                )
                if not resp.is_success:
                    return None
                data = resp.json()
                entries = data.get("installations") if isinstance(data, dict) else None
                if not isinstance(entries, list):
                    return None
                for inst in entries:
                    if isinstance(inst, dict) and str(inst.get("id")) == str(installation_id):
                        account = inst.get("account")
                        acct = account if isinstance(account, dict) else {}
                        return {
                            "id": installation_id,
                            "account_login": acct.get("login", ""),
                            "account_type": acct.get("type", ""),
                        }
                if len(entries) < _INSTALLATIONS_PER_PAGE:
                    return None
    except Exception as exc:
        logger.debug("Could not read GitHub installations: %s", format_exception_message(exc))
    return None


async def _installations_seen(token: str) -> list[dict[str, str]] | None:
    """Every installation of the token's app it sees (``GET /user/installations``), or None."""
    seen: list[dict[str, str]] = []
    try:
        async with egress_client(timeout=_INSTALL_PROOF_TIMEOUT_SECS) as gh_client:
            for page in range(1, _INSTALLATIONS_MAX_PAGES + 1):
                resp = await gh_client.get(
                    f"{GITHUB_API}/user/installations",
                    headers=_github_headers(token),
                    params={"per_page": str(_INSTALLATIONS_PER_PAGE), "page": str(page)},
                )
                if not resp.is_success:
                    return None
                data = resp.json()
                entries = data.get("installations") if isinstance(data, dict) else None
                if not isinstance(entries, list):
                    return None
                for inst in entries:
                    inst_id = inst.get("id") if isinstance(inst, dict) else None
                    if isinstance(inst_id, bool) or not _GITHUB_INSTALLATION_ID.fullmatch(str(inst_id)):
                        continue
                    account = inst.get("account")
                    acct = account if isinstance(account, dict) else {}
                    seen.append(
                        {
                            "id": str(inst_id),
                            "account_login": acct.get("login", ""),
                            "account_type": acct.get("type", ""),
                        }
                    )
                if len(entries) < _INSTALLATIONS_PER_PAGE:
                    return seen
    except Exception as exc:
        logger.debug("Could not read GitHub installations: %s", format_exception_message(exc))
        return None
    return seen


def _lists_installations_on_connect(integration: Integration) -> bool:
    """Whether a Connect of *integration* records the installations its new token sees.

    Under "Require verified integration notifications" the admin app's
    deliveries reach an integration only for the installations it records
    (``webhooks._reaches_installation``), and an install made from GitHub is
    recorded only on integrations connected with the installer's own account:
    one connected with another account (a bot) never learned of it. Its
    Connect adds every installation of its app the token it just received
    sees - on this integration only, never one the token cannot see, and only
    when it already records installations (one recording none is narrowed by
    what its own token sees, not by a record). With the option off
    nothing is asked and nothing changes.
    """
    from app.services.integration_notification_auth import admin_app_scoping_required

    return (
        integration.auth_type == "oauth"
        and admin_app_scoping_required()
        and _records_installations(account_extra(integration))
    )


async def installations_seen_on_connect(
    db: AsyncSession, integration: Integration, access_token: str
) -> list[dict[str, str]] | None:
    """The installations the Connect's new token sees, asked before anything is written.

    No pooled connection is held while GitHub is asked; the integration is
    read again afterwards, so an edit made meanwhile is the one extended.
    """
    if not _lists_installations_on_connect(integration):
        return None
    await release_db_connection_before_loop(db)
    deadline = time.monotonic() + _CONNECT_INSTALLATIONS_BUDGET_SECS
    seen = await _before(deadline, _installations_seen(access_token))
    await db.refresh(integration)
    if seen is None:
        logger.info(
            "GitHub Connect: the installations of integration %s could not be read; "
            "those it records are kept as they are",
            integration.id,
        )
    return seen


def record_installations_seen_on_connect(integration: Integration, seen: list[dict[str, str]]) -> None:
    """Add *seen* to the installations *integration* records, if it still records some."""
    if not _records_installations(account_extra(integration)):
        return
    added = _add_installations(integration, seen)
    if added:
        logger.info(
            "GitHub Connect: integration %s now records installation(s) %s its token sees",
            integration.id,
            added,
        )


def _add_installations(target: Integration, entries: list[dict[str, str]]) -> list[str]:
    """Add the *entries* *target* does not record yet; the ones it records stay as they are."""
    extra = account_extra(target)
    installations = [i for i in extra.get("installations") or [] if isinstance(i, dict)]
    if not installations and extra.get("installation_id"):
        installations.append({"id": str(extra["installation_id"])})
    known = {str(i.get("id")) for i in installations}
    added: list[dict[str, str]] = []
    for entry in entries:
        if entry["id"] not in known:
            known.add(entry["id"])
            added.append(entry)
    if not added:
        return []
    installations.extend(added)
    extra["installations"] = installations
    extra.pop("installation_id", None)
    save_account_extra(target, extra)
    return [entry["id"] for entry in added]


def _decrypt_or_none(value_enc: str | None) -> str | None:
    if not value_enc:
        return None
    try:
        return decrypt_value(value_enc) or None
    except Exception:
        return None


def _records_installations(extra: object) -> bool:
    if not isinstance(extra, dict):
        return False
    installations = extra.get("installations")
    return bool(extra.get("installation_id")) or (isinstance(installations, list) and bool(installations))


def _may_record_on(integration: Integration, client_id: str) -> bool:
    """Whether a state-less install of *client_id*'s app may land on *integration*.

    A connected OAuth GitHub integration of that app that already records
    installations; whose account its token is, is for GitHub to answer.
    """
    return (
        integration.provider == "github"
        and integration.auth_type == "oauth"
        and integration.status == INTEGRATION_CONNECTED
        and _decrypt_or_none(integration.client_id_enc) == client_id
        and _records_installations(account_extra(integration))
    )


async def _installer_integrations(
    db: AsyncSession, client_id: str, installer_account: str, deadline: float
) -> list[tuple[Integration, str]]:
    """The integrations a state-less install provably belongs to.

    Those of the same app (the client id the code was exchanged with),
    connected with the installer's own GitHub account (``GET /user`` on their
    stored token answers the installer's account) and already recording
    installations. One recording none is not scoped to installations - adding
    one would narrow the events it receives - and one that is not connected
    (waiting, or marked ``error`` / ``reauthorize`` with its old token still
    stored) is connected from its page, whose flow carries a ``state``. Each
    comes with the token ciphertext the proof was made with.
    """
    result = await db.execute(
        select(Integration)
        .where(
            Integration.provider == "github",
            Integration.auth_type == "oauth",
            Integration.status == INTEGRATION_CONNECTED,
            Integration.access_token_enc.isnot(None),
        )
        .order_by(Integration.created_at.desc())
    )
    # (integration, its token, the ciphertext that token was read from)
    candidates: list[tuple[Integration, str, str]] = []
    for integration in result.scalars().all():
        if not _may_record_on(integration, client_id):
            continue
        token = _decrypt_or_none(integration.access_token_enc)
        if token and integration.access_token_enc:
            candidates.append((integration, token, integration.access_token_enc))
    if len(candidates) > _INSTALL_PROOF_MAX_CANDIDATES:
        logger.warning(
            "GitHub App install: %d integrations record installations; only the %d most "
            "recent are compared with the installer's account",
            len(candidates),
            _INSTALL_PROOF_MAX_CANDIDATES,
        )
        candidates = candidates[:_INSTALL_PROOF_MAX_CANDIDATES]
    if not candidates:
        return []

    # Every read is done: hand the pooled connection back before asking GitHub.
    await release_db_connection_before_loop(db)
    return await _prove_accounts(candidates, installer_account, deadline)


async def _prove_accounts(
    candidates: list[tuple[Integration, str, str]], installer_account: str, deadline: float
) -> list[tuple[Integration, str]]:
    """The *candidates* (integration, token, token ciphertext) whose token is *installer_account*.

    Asked of GitHub (``GET /user``) with no pooled connection held, all within
    *deadline*; a token GitHub does not answer for in time proves nothing.
    """
    if not candidates:
        return []
    if deadline - time.monotonic() <= 0:
        logger.warning("GitHub App install: GitHub did not answer within the proof budget")
        return []
    semaphore = asyncio.Semaphore(_INSTALL_PROOF_CONCURRENCY)

    async def _account(token: str) -> str | None:
        async with semaphore:
            return await _github_account_id(token)

    tasks = [asyncio.ensure_future(_account(token)) for _integration, token, _enc in candidates]
    done, pending = await asyncio.wait(tasks, timeout=max(0.0, deadline - time.monotonic()))
    for task in pending:
        task.cancel()
    if pending:
        # Their clients close before the rows are read again.
        await asyncio.gather(*pending, return_exceptions=True)
        logger.warning(
            "GitHub App install: %d integration account(s) could not be read in time; they are not updated",
            len(pending),
        )
    proven: list[tuple[Integration, str]] = []
    for (integration, _token, token_enc), task in zip(candidates, tasks, strict=True):
        if task not in done or task.cancelled() or task.exception() is not None:
            continue
        if task.result() == installer_account:
            proven.append((integration, token_enc))
    return proven


async def _record_on_proven(
    db: AsyncSession,
    proven: list[tuple[Integration, str]],
    client_id: str,
    install_entry: dict[str, str],
) -> tuple[list[Integration], list[Integration]]:
    """Record the installation on the proven integrations, as they are NOW.

    The proof ran with no row locked: each integration is read again under
    ``FOR UPDATE`` and its current configuration is the one extended, so an
    edit made meanwhile is kept. One whose status, app or recorded
    installations changed since the proof is left alone. One whose token
    changed (a refresh, a reconnection) is returned apart, untouched: the
    proof was about the token it held.
    """
    if not proven:
        return [], []
    proven_tokens = {integration.id: token_enc for integration, token_enc in proven}
    result = await db.execute(
        select(Integration)
        .where(Integration.id.in_(list(proven_tokens)))
        .order_by(Integration.created_at.desc())
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    updated: list[Integration] = []
    token_changed: list[Integration] = []
    for integration in result.scalars().all():
        if not _may_record_on(integration, client_id):
            logger.info(
                "GitHub App install: integration %s is no longer a connected integration of "
                "this app recording installations; installation %s not recorded on it",
                integration.id,
                install_entry["id"],
            )
            continue
        if integration.access_token_enc != proven_tokens.get(integration.id):
            token_changed.append(integration)
            continue
        _record_installation(integration, install_entry)
        updated.append(integration)
    return updated, token_changed


async def _record_after_token_change(
    db: AsyncSession,
    token_changed: list[Integration],
    client_id: str,
    installer_account: str,
    install_entry: dict[str, str],
    deadline: float,
) -> list[Integration]:
    """Prove once more the integrations whose token changed during the proof.

    A refresh replaces the token between GitHub's answer and the write. The
    new token is asked who it is, within the same deadline and with no pooled
    connection or row lock held (``release_db_connection_before_loop`` commits
    what was written so far, audit entries included),
    and the row is recorded if it is still the installer's account on the same
    app - read again under ``FOR UPDATE``. Once: a token that changed again is
    left alone, with a logged reason, like every row not recorded.
    """
    candidates: list[tuple[Integration, str, str]] = []
    for integration in token_changed:
        token = _decrypt_or_none(integration.access_token_enc)
        if token and integration.access_token_enc:
            candidates.append((integration, token, integration.access_token_enc))
        else:
            logger.info(
                "GitHub App install: integration %s no longer holds a readable token; "
                "installation %s not recorded on it",
                integration.id,
                install_entry["id"],
            )
    await release_db_connection_before_loop(db)
    reproven = await _prove_accounts(candidates, installer_account, deadline)
    reproven_ids = {integration.id for integration, _enc in reproven}
    for integration, _token, _enc in candidates:
        if integration.id not in reproven_ids:
            logger.info(
                "GitHub App install: the new token of integration %s is not the installer's "
                "GitHub account, or GitHub did not say in time; installation %s not recorded on it",
                integration.id,
                install_entry["id"],
            )
    recorded, changed_again = await _record_on_proven(db, reproven, client_id, install_entry)
    for integration in changed_again:
        logger.info(
            "GitHub App install: the token of integration %s changed again while GitHub was "
            "asked; installation %s not recorded on it",
            integration.id,
            install_entry["id"],
        )
    for integration in recorded:
        await _audit_recorded_installation(db, integration, install_entry)
    return recorded


async def _existing_user_id(db: AsyncSession, candidate: uuid.UUID | None) -> uuid.UUID | None:
    if candidate is None:
        return None
    return (await db.execute(select(User.id).where(User.id == candidate))).scalar_one_or_none()


async def _install_audit_anchor(db: AsyncSession, integration: Integration) -> uuid.UUID | None:
    """The user an installation recorded on *integration* concerns.

    Its owner. A company-managed row may have none: then whoever connected the
    token it holds (``oauth_token_owner_id``), still a user, else the oldest
    admin, as for the platform's other actions on company-level configuration
    (the LLM provider deletion in ``settings.py``). ``None`` only on a platform
    with no admin at all.
    """
    if integration.user_id is not None:
        return integration.user_id
    if not integration.is_company_managed:
        return None
    holder = await _existing_user_id(db, integration.oauth_token_owner_id)
    if holder is not None:
        return holder
    return (
        await db.execute(select(User.id).where(User.role == "admin").order_by(User.created_at, User.id).limit(1))
    ).scalar_one_or_none()


async def _audit_recorded_installation(
    db: AsyncSession, integration: Integration, install_entry: dict[str, str]
) -> None:
    """Audit an installation a state-less callback recorded on *integration*.

    No XTM One user made the request, so the platform is the actor and the
    entry is anchored on the user it concerns (``_install_audit_anchor``).
    """
    details = {
        "installation_id": install_entry["id"],
        "installation_account": install_entry.get("account_login", ""),
        "installation_account_type": install_entry.get("account_type", ""),
    }
    anchor = await _install_audit_anchor(db, integration)
    if anchor is None:
        logger.warning(
            "GitHub App install: installation %s recorded on integration %s, which has no "
            "owner, and no admin exists to anchor its audit entry on",
            install_entry["id"],
            integration.id,
        )
        return
    await log_system_audit(
        db,
        actor="github_app_install",
        anchor_user_id=anchor,
        action="update",
        entity_type="integration",
        entity_id=integration.id,
        entity_name=integration.name,
        summary=(
            "Recorded a GitHub App installation made from GitHub: the installer's "
            "GitHub account is the one this integration is connected with"
        ),
        details=details,
    )


def _record_installation(target: Integration, install_entry: dict[str, str]) -> None:
    """Add *install_entry* to the installations *target* records (deduplicated by id)."""
    extra = account_extra(target)
    installations = [i for i in extra.get("installations") or [] if isinstance(i, dict)]
    # Migrate legacy single installation_id to array
    if not installations and extra.get("installation_id"):
        installations.append({"id": extra.pop("installation_id")})
    installations = [i for i in installations if str(i.get("id")) != str(install_entry["id"])]
    installations.append(install_entry)
    extra["installations"] = installations
    extra.pop("installation_id", None)  # Remove legacy field
    save_account_extra(target, extra)
