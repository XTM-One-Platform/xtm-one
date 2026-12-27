"""The vault types the platform can read, one entry per type: its settings, its credentials, its client.

The rest of the package reads a type's facts here and names none. A type joins
by being added to :data:`VAULT_TYPES` (and to :data:`ProviderType`, the values
the API takes); its client is a module of this package.

Light on purpose: a client is imported when a vault of its type is built.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from app.services.vault.base import VaultProvider
    from app.services.vault.config import VaultProviderConfig

#: The types, as stored and sent by the API.
ProviderType = Literal["hashicorp", "aws", "gcp", "azure", "onepassword"]


@dataclass(frozen=True)
class VaultType:
    """What the package needs of one type of vault. Settings are named in upper case."""

    #: The client of a declared vault; it raises ``VaultConfigError`` naming what to fix.
    build: Callable[[VaultProviderConfig], VaultProvider]
    #: The settings read from the environment (``SECRET_VAULT_<NAME>_<SETTING>``).
    environment_settings: frozenset[str]
    #: The settings a database provider stores in clear (``settings``): nothing that opens the vault, and no file
    #: path - a path would let the UI make the platform read a file of its own and send it to the vault.
    database_settings: frozenset[str]
    #: The settings that open the vault, which a database provider stores encrypted (``credentials_enc``) and never
    #: serves.
    database_credentials: frozenset[str]
    #: The settings that name a host the platform sends requests to, held to the policy of ``destinations.py``.
    address_settings: tuple[str, ...] = ()


def _hashicorp(config: VaultProviderConfig) -> VaultProvider:
    from app.services.vault.hashicorp import HashiCorpVaultProvider

    return HashiCorpVaultProvider(config)


def _aws(config: VaultProviderConfig) -> VaultProvider:
    from app.services.vault.aws import AWSSecretsManagerProvider

    return AWSSecretsManagerProvider(config)


def _gcp(config: VaultProviderConfig) -> VaultProvider:
    from app.services.vault.gcp import GoogleSecretManagerProvider

    return GoogleSecretManagerProvider(config)


def _azure(config: VaultProviderConfig) -> VaultProvider:
    from app.services.vault.azure import AzureKeyVaultProvider

    return AzureKeyVaultProvider(config)


def _onepassword(config: VaultProviderConfig) -> VaultProvider:
    from app.services.vault.onepassword import OnePasswordVaultProvider

    return OnePasswordVaultProvider(config)


#: In the order an error lists them.
VAULT_TYPES: Mapping[str, VaultType] = MappingProxyType(
    {
        "hashicorp": VaultType(
            build=_hashicorp,
            environment_settings=frozenset(
                {
                    "ADDRESS",
                    "NAMESPACE",
                    "AUTH_METHOD",
                    "AUTH_MOUNT",
                    "TOKEN",
                    "TOKEN_FILE",
                    "ROLE_ID",
                    "SECRET_ID",
                    "SECRET_ID_FILE",
                    "ROLE",
                    "JWT_FILE",
                    "KV_VERSION",
                    "KV_MOUNT",
                    "CA_CERT_FILE",
                }
            ),
            database_settings=frozenset(
                {
                    "ADDRESS",
                    "NAMESPACE",
                    "AUTH_METHOD",
                    "AUTH_MOUNT",
                    "ROLE_ID",
                    "KV_VERSION",
                    "KV_MOUNT",
                    "CA_CERT",
                }
            ),
            database_credentials=frozenset({"TOKEN", "SECRET_ID"}),
            address_settings=("ADDRESS",),
        ),
        "aws": VaultType(
            build=_aws,
            environment_settings=frozenset({"REGION", "ENDPOINT_URL"}),
            database_settings=frozenset(
                {"REGION", "ENDPOINT_URL", "AUTH_METHOD", "ROLE_ARN", "EXTERNAL_ID", "ACCESS_KEY_ID"}
            ),
            database_credentials=frozenset({"SECRET_ACCESS_KEY"}),
            address_settings=("ENDPOINT_URL",),
        ),
        "gcp": VaultType(
            build=_gcp,
            environment_settings=frozenset({"PROJECT"}),
            database_settings=frozenset({"PROJECT", "AUTH_METHOD"}),
            database_credentials=frozenset({"SERVICE_ACCOUNT_KEY"}),
        ),
        "azure": VaultType(
            build=_azure,
            environment_settings=frozenset({"VAULT_URL", "CLIENT_ID", "TENANT_ID"}),
            database_settings=frozenset({"VAULT_URL", "AUTH_METHOD", "CLIENT_ID", "TENANT_ID"}),
            database_credentials=frozenset({"CLIENT_SECRET"}),
        ),
        "onepassword": VaultType(
            build=_onepassword,
            environment_settings=frozenset({"ADDRESS", "TOKEN", "TOKEN_FILE", "CA_CERT_FILE"}),
            database_settings=frozenset({"ADDRESS", "AUTH_METHOD", "CA_CERT"}),
            database_credentials=frozenset({"TOKEN"}),
            address_settings=("ADDRESS",),
        ),
    }
)
