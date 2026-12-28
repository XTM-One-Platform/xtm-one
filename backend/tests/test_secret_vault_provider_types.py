"""The vault types (``services/vault/provider_types.py``): what each reads, stores and sends to, pinned."""

from __future__ import annotations

from typing import get_args

import pytest

from app.services.vault.config import VaultConfigError, VaultProviderConfig, database_config, read_declarations
from app.services.vault.provider_types import VAULT_TYPES, ProviderType
from app.services.vault.resolver import build_provider

ENVIRONMENT = {
    "hashicorp": "ADDRESS AUTH_METHOD AUTH_MOUNT CA_CERT_FILE JWT_FILE KV_MOUNT KV_VERSION NAMESPACE ROLE ROLE_ID "
    "SECRET_ID SECRET_ID_FILE TOKEN TOKEN_FILE",
    "aws": "ENDPOINT_URL REGION",
    "gcp": "PROJECT",
    "azure": "CLIENT_ID TENANT_ID VAULT_URL",
    "onepassword": "ADDRESS CA_CERT_FILE TOKEN TOKEN_FILE",
}
DATABASE = {
    "hashicorp": "ADDRESS AUTH_METHOD AUTH_MOUNT CA_CERT KV_MOUNT KV_VERSION NAMESPACE ROLE_ID",
    "aws": "ACCESS_KEY_ID AUTH_METHOD ENDPOINT_URL EXTERNAL_ID REGION ROLE_ARN",
    "gcp": "AUTH_METHOD PROJECT",
    "azure": "AUTH_METHOD CLIENT_ID TENANT_ID VAULT_URL",
    "onepassword": "ADDRESS AUTH_METHOD CA_CERT",
}
CREDENTIALS = {
    "hashicorp": "SECRET_ID TOKEN",
    "aws": "SECRET_ACCESS_KEY",
    "gcp": "SERVICE_ACCOUNT_KEY",
    "azure": "CLIENT_SECRET",
    "onepassword": "TOKEN",
}
ADDRESSES = {"hashicorp": ("ADDRESS",), "aws": ("ENDPOINT_URL",), "gcp": (), "azure": (), "onepassword": ("ADDRESS",)}


def test_the_types_the_api_takes_are_the_types_the_platform_builds():
    assert get_args(ProviderType) == tuple(VAULT_TYPES) == tuple(ENVIRONMENT)


@pytest.mark.parametrize("kind", list(VAULT_TYPES))
def test_what_a_type_reads(kind):
    vault_type = VAULT_TYPES[kind]
    assert " ".join(sorted(vault_type.environment_settings)) == ENVIRONMENT[kind]
    assert " ".join(sorted(vault_type.database_settings)) == DATABASE[kind]
    assert " ".join(sorted(vault_type.database_credentials)) == CREDENTIALS[kind]
    assert vault_type.address_settings == ADDRESSES[kind]


def test_an_unknown_type_is_refused_everywhere():
    with pytest.raises(VaultConfigError, match=r"^type is one of hashicorp, aws, gcp, azure, onepassword$"):
        database_config(name="corp", type="other", settings={}, credentials={})
    with pytest.raises(VaultConfigError, match=r"^unknown vault provider type 'other'$"):
        build_provider(VaultProviderConfig(name="corp", type="other", settings={}))
    declared = read_declarations({"SECRET_VAULT_CORP_TYPE": "other"})
    assert not declared.providers
    assert declared.errors["corp"].endswith("it is one of aws, azure, gcp, hashicorp, onepassword")
