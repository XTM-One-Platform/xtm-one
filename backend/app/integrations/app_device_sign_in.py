# SPDX-License-Identifier: Apache-2.0

"""Device sign-in declared by a provider's catalog entry (``device_sign_in``).

An application of our own (the Filigran Flow app) signs each person in with a
short code, the way a command-line plugin does, without being an OAuth
authorization server: no client to register, JSON bodies. Its catalog entry
declares the two endpoints, relative to the integration's base URL::

    "device_sign_in": {
        "code_path": "/api/v1/device/code",
        "token_path": "/api/v1/device/token",
        "default_base_url": "https://flow.internal.filigran.io",
        "client_name": "XTM One",
    }

``GET /integrations/{id}/authorize`` then answers ``device_authorization``
and the poll and cancel routes of :mod:`app.api.v1.integration_openapi` serve
it as they serve an OpenAPI device sign-in: the frontend dialog is the same.
Nothing here is specific to one vendor: the catalog says where to post.
"""

from __future__ import annotations

from typing import Any


def device_sign_in_of(provider: str | None) -> dict[str, str] | None:
    """The catalog's ``device_sign_in`` of *provider*, or ``None``."""
    if not provider:
        return None
    from app.api.v1.integration_catalog import PROVIDER_CATALOG

    entry = PROVIDER_CATALOG.get(provider)
    declared = entry.get("device_sign_in") if isinstance(entry, dict) else None
    if not isinstance(declared, dict) or not declared.get("code_path") or not declared.get("token_path"):
        return None
    return {key: value for key, value in declared.items() if isinstance(value, str)}


def app_name_of(provider: str | None) -> str:
    """The name the catalog gives *provider*, for the messages a person reads."""
    from app.api.v1.integration_catalog import PROVIDER_CATALOG

    entry = PROVIDER_CATALOG.get(provider or "")
    name = entry.get("name") if isinstance(entry, dict) else None
    return name if isinstance(name, str) and name else (provider or "The app")


def device_sign_in_urls(provider: str | None, extra: dict[str, Any] | None) -> tuple[str, str] | None:
    """The code and token URLs of *provider* for an integration whose extra config is *extra*."""
    declared = device_sign_in_of(provider)
    if declared is None:
        return None
    base = str((extra or {}).get("base_url") or "").strip().rstrip("/") or declared.get("default_base_url", "")
    if not base:
        return None
    return f"{base}{declared['code_path']}", f"{base}{declared['token_path']}"
