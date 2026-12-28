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

"""SSO configuration routes (Settings > Access and security > Authentication).

Enterprise Edition: turning a provider on, or password sign-in off, requires a
licence. The same screen keeps the password sign-in rules, which every edition saves.
"""

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth_sso import check_oidc_discovery, clear_oidc_discovery_cache
from app.api.deps import require_admin, require_agentic_ai_licensed
from app.api.v1.schemas.sso import (
    SSOConfigRequest,
    SSOConfigResponse,
    SSOInForce,
    SSOLicenseNotice,
    SSOOIDCTestRequest,
    SSOOIDCTestResponse,
)
from app.api.v1.schemas.vault_references import vault_status
from app.core.database import get_db
from app.core.email_domains import parse_allowed_domains
from app.core.security import encrypt_value
from app.core.sso_helpers import license_end_notice, row_in_force
from app.models.sso_config import DEFAULT_OIDC_DISPLAY_NAME, SSOConfig
from app.models.user import User
from app.services.audit import log_audit
from app.services.vault import ADMIN_PRINCIPAL

router = APIRouter()


def _build_sso_response(row: "SSOConfig", base_url: str) -> SSOConfigResponse:
    """Build a SSOConfigResponse from a SSOConfig row."""
    return SSOConfigResponse(
        # An administrator's page: the reference's readable location is theirs to see.
        vault_secrets=vault_status(row, ADMIN_PRINCIPAL),
        oidc_enabled=row.oidc_enabled,
        oidc_display_name=row.oidc_display_name or DEFAULT_OIDC_DISPLAY_NAME,
        oidc_has_client_id=bool(row.oidc_client_id_enc),
        oidc_has_client_secret=bool(row.oidc_client_secret_enc),
        oidc_discovery_url=row.oidc_discovery_url or "",
        oidc_authorization_url=row.oidc_authorization_url or "",
        oidc_token_url=row.oidc_token_url or "",
        oidc_userinfo_url=row.oidc_userinfo_url or "",
        oidc_scopes=row.oidc_scopes or "openid email profile",
        saml_enabled=row.saml_enabled,
        saml_display_name=row.saml_display_name or "Corporate SSO",
        saml_idp_metadata_url=row.saml_idp_metadata_url or "",
        saml_sp_entity_id=row.saml_sp_entity_id or f"{base_url}/api/auth/saml/metadata",
        saml_requested_authn_context=row.saml_requested_authn_context,
        saml_groups_mapping_enabled=row.saml_groups_mapping_enabled,
        saml_groups_auto_create=row.saml_groups_auto_create,
        oidc_auto_admin_new_users=row.oidc_auto_admin_new_users,
        saml_auto_admin_new_users=row.saml_auto_admin_new_users,
        oidc_auto_create_users=row.oidc_auto_create_users,
        saml_auto_create_users=row.saml_auto_create_users,
        saml_entity_id=row.saml_sp_entity_id or f"{base_url}/api/auth/saml/metadata",
        saml_acs_url=f"{base_url}/api/auth/saml/acs",
        saml_metadata_url=f"{base_url}/api/auth/saml/metadata",
        local_auth_enabled=row.local_auth_enabled,
        registration_enabled=row.registration_enabled,
        allowed_domains=row.allowed_domains or "",
        allowed_domain_list=parse_allowed_domains(row.allowed_domains),
    )


async def _in_force(db: AsyncSession, row: SSOConfig) -> SSOInForce:
    return SSOInForce.model_validate(await row_in_force(db, row), from_attributes=True)


# ---------------------------------------------------------------------------
# SSO Configuration (admin-only)
# ---------------------------------------------------------------------------


@router.get("/sso", response_model=SSOConfigResponse)
async def get_sso_config(
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Get the SSO configuration (admin only)."""
    from app.core.config import settings as app_settings

    result = await db.execute(select(SSOConfig).limit(1))
    row = result.scalar_one_or_none()

    base_url = app_settings.base_url

    if row:
        response = _build_sso_response(row, base_url)
        response.in_force = await _in_force(db, row)
        return response

    # No DB config yet (fresh install) — return sensible defaults
    return SSOConfigResponse(
        saml_entity_id=f"{base_url}/api/auth/saml/metadata",
        saml_sp_entity_id=f"{base_url}/api/auth/saml/metadata",
        saml_acs_url=f"{base_url}/api/auth/saml/acs",
        saml_metadata_url=f"{base_url}/api/auth/saml/metadata",
    )


@router.get("/sso/license-notice", response_model=SSOLicenseNotice | None)
async def get_sso_license_notice(
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """What stops when the license ends, while that is near (admin only): the
    banner every page shows administrators. ``null`` when there is nothing to say."""
    notice = await license_end_notice(db)
    return SSOLicenseNotice(ends_at=notice.ends_at, sso=notice.sso, scim=notice.scim) if notice else None


@router.put("/sso", response_model=SSOConfigResponse)
async def update_sso_config(
    body: SSOConfigRequest,
    request: Request,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Create or update the SSO configuration (admin only)."""
    from app.core.config import settings as app_settings

    result = await db.execute(select(SSOConfig).limit(1))
    row = result.scalar_one_or_none()

    if not row:
        row = SSOConfig()
        db.add(row)

    # Turning a provider on, or password sign-in off, is what the licence covers;
    # saving the other fields of a configuration written under one stays possible.
    needs_licence = (
        (body.oidc_enabled and not row.oidc_enabled)
        or (body.saml_enabled and not row.saml_enabled)
        or (not body.local_auth_enabled and row.local_auth_enabled is not False)
    )
    if needs_licence:
        await require_agentic_ai_licensed(db)

    row.oidc_enabled = body.oidc_enabled
    row.oidc_display_name = body.oidc_display_name or DEFAULT_OIDC_DISPLAY_NAME
    row.oidc_discovery_url = body.oidc_discovery_url
    row.oidc_authorization_url = body.oidc_authorization_url
    row.oidc_token_url = body.oidc_token_url
    row.oidc_userinfo_url = body.oidc_userinfo_url
    row.oidc_scopes = body.oidc_scopes or "openid email profile"
    row.saml_enabled = body.saml_enabled
    row.saml_display_name = body.saml_display_name or "Corporate SSO"
    row.saml_idp_metadata_url = body.saml_idp_metadata_url
    row.saml_sp_entity_id = body.saml_sp_entity_id
    row.saml_requested_authn_context = body.saml_requested_authn_context
    row.saml_groups_mapping_enabled = body.saml_groups_mapping_enabled
    row.saml_groups_auto_create = body.saml_groups_auto_create
    row.oidc_auto_admin_new_users = body.oidc_auto_admin_new_users
    row.saml_auto_admin_new_users = body.saml_auto_admin_new_users
    row.oidc_auto_create_users = body.oidc_auto_create_users
    row.saml_auto_create_users = body.saml_auto_create_users
    row.local_auth_enabled = body.local_auth_enabled
    row.registration_enabled = body.registration_enabled
    row.allowed_domains = body.allowed_domains

    # Only update secrets if non-empty (don't wipe existing)
    if body.oidc_client_id:
        row.oidc_client_id_enc = encrypt_value(body.oidc_client_id)
    if body.oidc_client_secret:
        row.oidc_client_secret_enc = encrypt_value(body.oidc_client_secret)

    await db.flush()
    await log_audit(
        db,
        user=user,
        action="configure",
        entity_type="sso",
        entity_name="SSO",
        summary="Updated SSO configuration",
        request=request,
    )
    in_force = await _in_force(db, row)
    # Commit before answering: the get_db teardown only commits after the response is sent.
    await db.commit()
    clear_oidc_discovery_cache()

    response = _build_sso_response(row, app_settings.base_url)
    response.in_force = in_force
    return response


@router.post("/sso/test-oidc", response_model=SSOOIDCTestResponse, dependencies=[Depends(require_agentic_ai_licensed)])
async def test_sso_oidc(
    body: SSOOIDCTestRequest,
    user: User = Depends(require_admin),
):
    """Fetch the Discovery URL as sign-in would and say what is wrong (admin only).

    Takes the URL from the request, not the saved row, so it can be tried
    before saving. Saving never depends on it: the provider may be down then.
    """
    url = body.oidc_discovery_url.strip()
    if not url:
        raise HTTPException(status_code=422, detail="Discovery URL is required")
    error = await check_oidc_discovery(url)
    if error is None:
        return SSOOIDCTestResponse(
            ok=True,
            status="ok",
            detail="The authorization and token endpoints were found.",
        )
    return SSOOIDCTestResponse(ok=False, status=error.marker, detail=error.reason)
