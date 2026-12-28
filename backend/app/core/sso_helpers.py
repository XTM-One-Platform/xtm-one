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

"""Shared SSO configuration helpers.

Provides a single function to load the canonical SSO config from the
database.  All authentication configuration is managed via the Settings
UI — there are no environment-variable fallbacks.  SSO is Enterprise Edition:
without a licence no provider is offered (:func:`_without_sso`).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from sqlalchemy import inspect, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.email_domains import parse_allowed_domains
from app.core.security import SecretReferenceError, decrypt_value
from app.core.utils import format_exception_message
from app.models.scim_token import ScimToken
from app.models.sso_config import DEFAULT_OIDC_DISPLAY_NAME, SSOConfig
from app.models.user import User

logger = logging.getLogger(__name__)


def _oidc_secret(ciphertext: str | None, label: str) -> str | None:
    """A stored OIDC credential (``""`` when none), or ``None`` when it is a vault reference, which this field does not read.

    Every login (local included) reads this configuration first: a value the
    field cannot use must cost the OIDC sign-in only, never the login page.
    """
    if not ciphertext:
        return ""
    try:
        return decrypt_value(ciphertext)
    except SecretReferenceError:
        logger.warning(
            "The stored OIDC %s is a vault reference, which this field does not read: OIDC sign-in is off until it is replaced",
            label,
        )
        return None


#: How long the login configuration waits for the OIDC client secret's vault: every
#: login reads it, a public page, so a vault that does not answer turns OIDC off quickly
#: instead of holding the login page for the vault's own request timeout.
OIDC_SECRET_READ_SECONDS = 3.0


async def _oidc_client_secret(row: SSOConfig) -> str | None:
    """The OIDC client secret, a vault reference resolved; ``None`` when its vault cannot hand it over.

    Like :func:`_oidc_secret`, a secret that cannot be read costs the OIDC
    sign-in only, never the login page; nor may a slow vault keep the page
    waiting longer than :data:`OIDC_SECRET_READ_SECONDS`. The read itself
    goes on in the resolver's own task, and its result is cached for the next
    login like any read (the provider's cache duration, a failure 15 s).
    """
    if not row.oidc_client_secret_enc:
        return ""
    from app.services.vault import SecretUnavailableError, reveal_field

    try:
        return await asyncio.wait_for(reveal_field(row, "oidc_client_secret_enc"), OIDC_SECRET_READ_SECONDS) or ""
    except SecretUnavailableError:
        logger.warning("The OIDC client secret could not be read from its vault: OIDC sign-in is off until it can be")
        return None
    except TimeoutError:
        logger.warning(
            "The OIDC client secret's vault did not answer within %.0f s: OIDC sign-in is off until it does",
            OIDC_SECRET_READ_SECONDS,
        )
        return None


@dataclass
class ResolvedSSOConfig:
    """SSO configuration loaded from the database."""

    # OIDC
    oidc_enabled: bool = False
    oidc_display_name: str = DEFAULT_OIDC_DISPLAY_NAME
    oidc_client_id: str = ""
    oidc_client_secret: str = ""
    oidc_discovery_url: str = ""
    oidc_authorization_url: str = ""
    oidc_token_url: str = ""
    oidc_userinfo_url: str = ""
    oidc_scopes: str = "openid email profile"

    # SAML
    saml_enabled: bool = False
    saml_display_name: str = "Corporate SSO"
    saml_idp_metadata_url: str = ""
    saml_sp_entity_id: str = ""
    saml_requested_authn_context: bool = False
    saml_groups_mapping_enabled: bool = True
    saml_groups_auto_create: bool = True

    # Auto-admin at every SSO sign-in, existing accounts included (despite
    # the "new users" in the names)
    oidc_auto_admin_new_users: bool = False
    saml_auto_admin_new_users: bool = False

    # On-the-fly user creation on first SSO login (default on — historical
    # behavior; disabling restricts SSO to pre-provisioned accounts)
    oidc_auto_create_users: bool = True
    saml_auto_create_users: bool = True

    # General auth
    local_auth_enabled: bool = True
    registration_enabled: bool = True
    # Restricts self-registration and SSO account creation (``email_domains``)
    allowed_domains: str = ""

    @property
    def allowed_domain_list(self) -> list[str]:
        return parse_allowed_domains(self.allowed_domains)


def _without_sso(row: SSOConfig) -> ResolvedSSOConfig:
    """The sign-in rules of an unlicensed platform: SSO is Enterprise Edition.

    No provider is offered and password sign-in is on, so that a configuration
    written under a licence never leaves nobody able to sign in. Self-registration
    opens only where password sign-in was already on.
    """
    return ResolvedSSOConfig(
        local_auth_enabled=True,
        registration_enabled=row.local_auth_enabled and row.registration_enabled,
        allowed_domains=row.allowed_domains or "",
    )


def _stores_sso(row: SSOConfig) -> bool:
    """Whether *row* holds something only a licence puts in force."""
    return bool(row.oidc_enabled or row.saml_enabled or not row.local_auth_enabled)


async def _licensed(db: AsyncSession) -> bool:
    """Whether sign-in applies the stored configuration as it is.

    A licence that cannot be read keeps it: the administrator's choice stands,
    rather than an error dropping the providers and turning password sign-in
    on for everyone (or every sign-in answering a 500). A database error is not
    a licence answer and propagates: the transaction it left cannot go on.
    """
    from app.api.v1.platform import is_agentic_ai_licensed

    try:
        return await is_agentic_ai_licensed(db)
    except SQLAlchemyError:
        raise
    except Exception as exc:
        logger.warning("Licence unreadable, sign-in keeps the stored configuration: %s", format_exception_message(exc))
        return True


def signs_in_through_idp_only(user: User) -> bool:
    """Whether *user* signs in only through an identity provider while one is
    offered: an SSO account with no password, or one whose password was given
    while the platform was unlicensed."""
    return bool(user.sso_provider) and (not user.hashed_password or user.password_set_unlicensed_at is not None)


async def password_is_idp_managed(db: AsyncSession, user: User) -> bool:
    """Whether *user* signs in through an identity provider only: no password is
    set, reset or accepted for them.

    Without a licence no provider is offered: such an account may then be given
    a password, otherwise nothing would let its owner back in. That password is
    marked (:func:`note_password_set`) and refused again once licensed, so it
    never outlives the unlicensed period.
    """
    if not signs_in_through_idp_only(user):
        return False
    return await _licensed(db)


async def password_reset_refused(db: AsyncSession) -> bool:
    """Whether no password is reset by a link, because local sign-in is off.

    Only with ``password_reset_requires_local_sign_in``: by default a reset
    works whether local sign-in is on or off.
    """
    if not settings.password_reset_requires_local_sign_in:
        return False
    return not (await get_sso_config(db)).local_auth_enabled


def note_password_set(user: User) -> None:
    """Call before writing a password on *user*: a password given to an account
    that signs in only through an identity provider (only possible unlicensed)
    is marked, and stops working when the licence is back."""
    if user.sso_provider and not user.hashed_password:
        user.password_set_unlicensed_at = datetime.now(UTC)


#: How long before the license ends administrators are told what stops with it.
LICENSE_END_NOTICE = timedelta(days=30)


@dataclass(frozen=True)
class LicenseEndNotice:
    """What stops at *ends_at*, when the license ends: the stored sign-in
    configuration (*sso*: a provider on, or password sign-in off) and SCIM
    provisioning (*scim*: a token not revoked)."""

    ends_at: datetime
    sso: bool
    scim: bool


async def license_end_notice(db: AsyncSession) -> LicenseEndNotice | None:
    """The notice administrators get while the license that keeps SSO and SCIM
    on ends within :data:`LICENSE_END_NOTICE`, when either is in use. There is
    no grace beyond the license's own: on that date sign-in falls back to
    passwords and SCIM keeps deprovisioning only."""
    from app.api.v1.platform import enterprise_edition_end

    ends_at = await enterprise_edition_end(db)
    if ends_at is None or ends_at - datetime.now(UTC) > LICENSE_END_NOTICE:
        return None
    row = (await db.execute(select(SSOConfig).limit(1))).scalar_one_or_none()
    sso = row is not None and _stores_sso(row)
    scim = (await db.execute(select(ScimToken.id).where(ScimToken.revoked_at.is_(None)).limit(1))).first() is not None
    if not (sso or scim):
        return None
    return LicenseEndNotice(ends_at=ends_at, sso=sso, scim=scim)


async def row_in_force(db: AsyncSession, row: SSOConfig) -> SSOConfig | SimpleNamespace:
    """The stored configuration as sign-in applies it, for what reports on it: unchanged where licensed."""
    if not _stores_sso(row) or await _licensed(db):
        return row
    values = {attribute.key: getattr(row, attribute.key) for attribute in inspect(SSOConfig).column_attrs}
    without = _without_sso(row)
    values.update(
        oidc_enabled=False,
        saml_enabled=False,
        local_auth_enabled=True,
        registration_enabled=without.registration_enabled,
    )
    return SimpleNamespace(**values)


async def get_sso_config(db: AsyncSession) -> ResolvedSSOConfig:
    """Load SSO config from DB.  Returns sensible defaults when no row exists."""
    result = await db.execute(select(SSOConfig).limit(1))
    row = result.scalar_one_or_none()

    if row and _stores_sso(row) and not await _licensed(db):
        return _without_sso(row)

    if row:
        oidc_client_id = _oidc_secret(row.oidc_client_id_enc, "client id")
        oidc_client_secret = await _oidc_client_secret(row)
        return ResolvedSSOConfig(
            # A credential it cannot read turns OIDC off: no sign-in starts with an empty one.
            oidc_enabled=row.oidc_enabled and oidc_client_id is not None and oidc_client_secret is not None,
            oidc_display_name=row.oidc_display_name or DEFAULT_OIDC_DISPLAY_NAME,
            oidc_client_id=oidc_client_id or "",
            oidc_client_secret=oidc_client_secret or "",
            oidc_discovery_url=row.oidc_discovery_url or "",
            oidc_authorization_url=row.oidc_authorization_url or "",
            oidc_token_url=row.oidc_token_url or "",
            oidc_userinfo_url=row.oidc_userinfo_url or "",
            oidc_scopes=row.oidc_scopes or "openid email profile",
            saml_enabled=row.saml_enabled,
            saml_display_name=row.saml_display_name or "Corporate SSO",
            saml_idp_metadata_url=row.saml_idp_metadata_url or "",
            saml_sp_entity_id=row.saml_sp_entity_id or "",
            saml_requested_authn_context=row.saml_requested_authn_context,
            saml_groups_mapping_enabled=row.saml_groups_mapping_enabled,
            saml_groups_auto_create=row.saml_groups_auto_create,
            oidc_auto_admin_new_users=row.oidc_auto_admin_new_users,
            saml_auto_admin_new_users=row.saml_auto_admin_new_users,
            oidc_auto_create_users=row.oidc_auto_create_users,
            saml_auto_create_users=row.saml_auto_create_users,
            local_auth_enabled=row.local_auth_enabled,
            registration_enabled=row.registration_enabled,
            allowed_domains=row.allowed_domains or "",
        )

    # No DB config yet (fresh install): local auth enabled, SSO disabled,
    # no domain restrictions.  Registration defaults off in xtm_one mode
    # (admin-only user management) and on in copilot mode (self-service).
    from app.core.config import settings

    return ResolvedSSOConfig(
        registration_enabled=settings.is_copilot_like,
    )
