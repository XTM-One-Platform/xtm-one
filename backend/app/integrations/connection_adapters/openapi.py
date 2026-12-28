# SPDX-License-Identifier: Apache-2.0

"""How an integration described by an OpenAPI document connects."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.integrations.connection_adapter import ConnectionAdapter

if TYPE_CHECKING:
    from app.models.integration import Integration


def _register() -> None:
    import app.integrations.providers.openapi  # noqa: F401 - registers on import


def _token_client_options(integration: Integration) -> dict[str, Any]:
    """A user-supplied token URL: pinned connection, client certificate."""
    from app.integrations.providers.openapi import token_client_options

    return token_client_options(integration)


ADAPTER = ConnectionAdapter(register=_register, token_client_options=_token_client_options)
