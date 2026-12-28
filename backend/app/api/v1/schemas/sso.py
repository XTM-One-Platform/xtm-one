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

"""Request and response bodies of the SSO configuration routes (``api/v1/settings_sso.py``)."""

from datetime import datetime

from pydantic import BaseModel

from app.api.v1.schemas.vault_references import (
    VaultSecretStatus,
    no_vault_reference_validator,
    vault_reference_validator,
)
from app.models.sso_config import DEFAULT_OIDC_DISPLAY_NAME


class SSOOIDCTestRequest(BaseModel):
    oidc_discovery_url: str


class SSOOIDCTestResponse(BaseModel):
    ok: bool
    # ``failed`` when the provider looks down, ``misconfigured`` when the URL is wrong.
    status: str
    detail: str


class SSOConfigRequest(BaseModel):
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
    # Auto-admin at every SSO sign-in, existing accounts included
    oidc_auto_admin_new_users: bool = False
    saml_auto_admin_new_users: bool = False
    # On-the-fly user creation on first SSO login
    oidc_auto_create_users: bool = True
    saml_auto_create_users: bool = True
    # General auth
    local_auth_enabled: bool = True
    registration_enabled: bool = False
    allowed_domains: str = ""

    _vault_references = vault_reference_validator("oidc_client_secret")
    _no_vault_references = no_vault_reference_validator("oidc_client_id")


class SSOInForce(BaseModel):
    """What sign-in applies: the stored configuration, or what an unlicensed platform makes of it."""

    oidc_enabled: bool
    saml_enabled: bool
    local_auth_enabled: bool
    registration_enabled: bool


class SSOLicenseNotice(BaseModel):
    """The license that keeps SSO and SCIM on ends soon (``core/sso_helpers.license_end_notice``)."""

    ends_at: datetime
    sso: bool
    scim: bool


class SSOConfigResponse(BaseModel):
    # OIDC
    oidc_enabled: bool = False
    oidc_display_name: str = DEFAULT_OIDC_DISPLAY_NAME
    oidc_has_client_id: bool = False
    oidc_has_client_secret: bool = False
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
    # Auto-admin at every SSO sign-in, existing accounts included
    oidc_auto_admin_new_users: bool = False
    saml_auto_admin_new_users: bool = False
    # On-the-fly user creation on first SSO login
    oidc_auto_create_users: bool = True
    saml_auto_create_users: bool = True
    # SAML computed URLs (for guidance)
    saml_entity_id: str = ""
    saml_acs_url: str = ""
    saml_metadata_url: str = ""
    # General auth
    local_auth_enabled: bool = True
    registration_enabled: bool = False
    allowed_domains: str = ""
    # ``allowed_domains`` as self-registration and SSO account creation read it
    allowed_domain_list: list[str] = []
    #: The OIDC client secret read from a vault, and its recent failures.
    vault_secrets: VaultSecretStatus | None = None
    #: Unset before a configuration is saved: the defaults above apply.
    in_force: SSOInForce | None = None
