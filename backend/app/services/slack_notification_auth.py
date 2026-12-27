# SPDX-License-Identifier: Apache-2.0

"""Sender authentication of Slack's notification endpoint.

A delivery to ``POST /api/v1/integrations/notifications/slack`` carries the ``X-Slack-Signature``
HMAC over ``v0:<X-Slack-Request-Timestamp>:<body>``, keyed with the signing secret of
the Slack app that sends the event. Every Slack integration is bound to the secret of
ITS app: the one stored on the Slack OAuth default when the integration runs on
the admin-provided app, else the one stored on the integration
(``extra_config.webhook_secret``, the key the hook routes of ``webhooks.py`` verify
Slack signatures with). A delivery is authentic only for the integrations whose app
secret signed it - a secret held for one app says nothing about another app's
integrations, so a user who knows their own app's secret cannot sign for a colleague's. A delivery no held secret
proves never reaches an integration whose app secret is configured; it still reaches
the integrations holding no usable secret, as before senders were checked, with a
warning and a Security Audit finding, unless
``INTEGRATION_NOTIFICATIONS_REQUIRE_VERIFICATION`` refuses it (those integrations then
receive their messages through the event poller). A Slack channel bot's secret proves
nothing here: its app sends its events to ``/api/channels/slack/events``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import async_session
from app.core.log_once import fingerprint
from app.core.security import UnusableSecretError, configured_secret, decrypt_value, verify_slack_signature
from app.models.integration import Integration
from app.models.oauth_default import OAuthDefault
from app.services.integration_notification_auth import log_across_processes, log_rate_limited, verification_required
from app.services.integration_state import UNREADABLE_ADMIN_CLIENT_ID, uses_admin_oauth_app

SLACK_NOTIFICATION_PATH = "/api/v1/integrations/notifications/slack"

SLACK_SIGNATURE_SETUP_HINT = (
    "Store the Slack app's Signing Secret (Slack app > Basic Information) in the "
    "'Signing secret' field of its Slack integration, or of the Slack OAuth default "
    "when an administrator provides the app."
)


OAUTH_DEFAULT_LABEL = "Slack OAuth default"


@dataclass(frozen=True)
class SlackAppSecret:
    """One Slack app's signing secret and the integrations that run on that app."""

    secret: str
    integration_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class SlackSigningSecrets:
    """The Slack signing secrets the platform holds, bound to the integrations they sign for."""

    apps: tuple[SlackAppSecret, ...] = ()
    """One entry per distinct usable secret."""
    unknown: tuple[str, ...] = ()
    """Slack integrations whose app secret is not stored anywhere: no real-time delivery."""
    unreadable: tuple[str, ...] = ()
    """Configurations (integration ids, or ``Slack OAuth default``) that cannot be decrypted."""
    unusable: tuple[str, ...] = ()
    """Configurations whose secret is set but no sender can prove."""

    @property
    def secret_for(self) -> dict[str, str]:
        """Integration id -> the signing secret of its app."""
        return {iid: app.secret for app in self.apps for iid in app.integration_ids}

    @property
    def unverifiable(self) -> tuple[str, ...]:
        """The Slack integrations holding no usable signing secret, which no delivery can prove."""
        return tuple(iid for iid in (*self.unknown, *self.unusable, *self.unreadable) if iid != OAUTH_DEFAULT_LABEL)


class _UnreadableConfigError(Exception):
    """A stored configuration that cannot be decrypted or is not a JSON object."""


def _read_config(config_enc: str | None) -> dict[str, Any]:
    """A decrypted JSON-object ``extra_config`` (``{}`` when none is stored)."""
    if not config_enc:
        return {}
    try:
        config = json.loads(decrypt_value(config_enc))
    except Exception:
        raise _UnreadableConfigError from None
    if not isinstance(config, dict):
        raise _UnreadableConfigError
    return config


def _decrypt_or_none(value_enc: str | None) -> str | None:
    if not value_enc:
        return None
    try:
        return decrypt_value(value_enc)
    except Exception:
        return None


async def load_slack_signing_secrets(db: AsyncSession) -> SlackSigningSecrets:
    """Bind every Slack integration to the signing secret of the app it runs on."""
    unreadable: list[str] = []
    unusable: list[str] = []

    default_secret: str | None = None
    default_client_id: object = None
    default_row = (
        await db.execute(
            select(OAuthDefault.client_id_enc, OAuthDefault.extra_config_enc).where(OAuthDefault.provider == "slack")
        )
    ).first()
    if default_row is not None:
        default_client_id = _decrypt_or_none(default_row[0]) or UNREADABLE_ADMIN_CLIENT_ID
        try:
            default_secret = configured_secret(_read_config(default_row[1]).get("webhook_secret"))
        except _UnreadableConfigError:
            unreadable.append(OAUTH_DEFAULT_LABEL)
        except UnusableSecretError:
            unusable.append(OAUTH_DEFAULT_LABEL)

    bound: dict[str, list[str]] = {}
    unknown: list[str] = []
    rows = (
        await db.execute(
            select(
                Integration.id,
                Integration.client_id_enc,
                Integration.extra_config_enc,
                Integration.uses_admin_oauth_credentials,
            ).where(Integration.provider == "slack")
        )
    ).all()
    for row_id, client_id_enc, config_enc, recorded in rows:
        integration_id = str(row_id)
        # Creating an integration on the admin-provided app copies the default's
        # client id into it - and its extra config, signing secret included, a copy
        # that goes stale when the administrator rotates or clears the secret, and
        # that the edit form never shows. The app's current secret is the default's,
        # and only the default's: with none usable there, the integration has none.
        # Which app it runs on is the integration API's answer: the recorded
        # choice, else its client id against the default's.
        if default_row is not None and uses_admin_oauth_app(recorded, client_id_enc, default_client_id):
            if default_secret:
                bound.setdefault(default_secret, []).append(integration_id)
            else:
                unknown.append(integration_id)
            continue
        try:
            own = configured_secret(_read_config(config_enc).get("webhook_secret"))
        except _UnreadableConfigError:
            unreadable.append(integration_id)
            continue
        except UnusableSecretError:
            unusable.append(integration_id)
            continue
        if own is None:
            unknown.append(integration_id)
            continue
        bound.setdefault(own, []).append(integration_id)

    if default_secret and default_secret not in bound:
        # The admin app with no integration on it yet: it still proves its own URL
        # verification request, it serves no assignment.
        bound[default_secret] = []
    return SlackSigningSecrets(
        apps=tuple(SlackAppSecret(secret, tuple(ids)) for secret, ids in bound.items()),
        unknown=tuple(unknown),
        unreadable=tuple(unreadable),
        unusable=tuple(unusable),
    )


# Short-lived and single-flight, like the provider routing of ``webhooks.py``: the
# endpoint is unauthenticated, and one load decrypts every Slack configuration, so a
# flood of forged deliveries costs one load per window rather than one per request.
# A secret saved in the UI therefore applies within this delay (Slack retries a
# refused delivery after a minute).
_SLACK_SECRETS_TTL_SECONDS = 30.0
_slack_secrets_cache: tuple[float, SlackSigningSecrets] | None = None
_slack_secrets_lock = asyncio.Lock()


def invalidate_slack_signing_secrets() -> None:
    """Drop the cached secrets so the next delivery reloads them."""
    global _slack_secrets_cache
    _slack_secrets_cache = None


async def slack_signing_secrets() -> SlackSigningSecrets:
    """The Slack signing secrets, cached for ``_SLACK_SECRETS_TTL_SECONDS``."""
    global _slack_secrets_cache
    cached = _slack_secrets_cache
    if cached is not None and time.monotonic() - cached[0] < _SLACK_SECRETS_TTL_SECONDS:
        return cached[1]
    async with _slack_secrets_lock:
        cached = _slack_secrets_cache
        if cached is not None and time.monotonic() - cached[0] < _SLACK_SECRETS_TTL_SECONDS:
            return cached[1]
        async with async_session() as db:
            loaded = await load_slack_signing_secrets(db)
        _slack_secrets_cache = (time.monotonic(), loaded)
        return loaded


@dataclass(frozen=True)
class SlackVerdict:
    """What one delivery to the Slack endpoint proved, decided before its body is read."""

    verified: bool
    """Signed with a secret the platform holds."""
    integration_ids: frozenset[str] = frozenset()
    """The only integrations it may reach: those whose app secret signed it, or, for an
    unverified delivery accepted for compatibility, those holding no usable secret."""
    compatible: bool = False
    """Unverified, and accepted as before signatures were checked."""

    @property
    def accepted(self) -> bool:
        return self.verified or self.compatible


def check_slack_delivery(
    state: SlackSigningSecrets,
    body: bytes,
    signature: str,
    timestamp: str,
    *,
    require_verification: bool | None = None,
) -> SlackVerdict:
    """The verdict on one delivery to the Slack endpoint, from its raw body and headers.

    Every held secret is tried - no early exit, so the time taken does not say which
    one matched - through ``verify_slack_signature`` (constant-time, 5-minute
    freshness window, never raises on crafted headers). Missing, wrong, stale and
    malformed signatures are the same refusal. Logs are rate-limited and never carry
    the payload.

    A delivery no held secret proves never reaches an integration whose app secret is
    configured. Unless ``INTEGRATION_NOTIFICATIONS_REQUIRE_VERIFICATION`` (or
    *require_verification*) says otherwise, it is accepted as before signatures were
    checked (``compatible``): ``slack_events.dispatch_slack_message`` then fans it out
    as it always did to every assignment not connected to an integration whose app
    secret is configured.
    """
    if require_verification is None:
        require_verification = verification_required()
    verified = False
    reached: set[str] = set()
    if signature:
        for app in state.apps:
            if verify_slack_signature(body, app.secret, signature, timestamp):
                verified = True
                reached.update(app.integration_ids)
    if verified:
        return SlackVerdict(True, frozenset(reached))
    if not require_verification:
        if state.unreadable:
            log_rate_limited(
                "slack-unreadable",
                logging.ERROR,
                "Slack deliveries on %s cannot be verified for %s: the configuration "
                "that may hold the signing secret cannot be decrypted or parsed. "
                "Re-enter the signing secret or restore the SECRET_KEY it was "
                "encrypted with.",
                SLACK_NOTIFICATION_PATH,
                ", ".join(state.unreadable),
            )
        log_across_processes(
            f"slack-unverified:{fingerprint(sorted(state.unverifiable))}",
            logging.WARNING,
            "Slack delivery on %s accepted without a verified signature, as before "
            "signatures were checked: it reaches every new_slack_message assignment not "
            "connected to an integration whose Slack app signing secret is stored (%d "
            "Slack integration(s) hold no usable secret). Anyone who can reach this URL "
            "can post events for them. %s Set "
            "INTEGRATION_NOTIFICATIONS_REQUIRE_VERIFICATION=true to refuse every "
            "unverified delivery.",
            SLACK_NOTIFICATION_PATH,
            len(state.unverifiable),
            SLACK_SIGNATURE_SETUP_HINT,
        )
        return SlackVerdict(False, frozenset(state.unverifiable), compatible=True)
    if state.unreadable:
        log_rate_limited(
            "slack-unreadable",
            logging.ERROR,
            "Slack delivery refused on %s: the Slack configuration that may hold its "
            "signing secret cannot be decrypted or parsed (%s). Re-enter the signing "
            "secret or restore the SECRET_KEY it was encrypted with; until then its "
            "messages are polled every 5 minutes.",
            SLACK_NOTIFICATION_PATH,
            ", ".join(state.unreadable),
        )
    log_rate_limited(
        "slack-refused",
        logging.WARNING,
        "Slack delivery refused on %s: it is not signed with the signing secret of any "
        "Slack app configured on the platform (%d Slack integration(s) have none). "
        "Real-time events stay off for them and their new messages are polled every 5 "
        "minutes. %s",
        SLACK_NOTIFICATION_PATH,
        len(state.unknown),
        SLACK_SIGNATURE_SETUP_HINT,
    )
    return SlackVerdict(False)
