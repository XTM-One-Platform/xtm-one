# SPDX-License-Identifier: Apache-2.0

"""How DocuSign connects."""

from __future__ import annotations

from typing import Any

from app.integrations.connection_adapter import ConnectionAdapter

_HOSTS = {"production": "account.docusign.com", "demo": "account-d.docusign.com"}


def environment_url(url: str | None, extra: dict[str, Any]) -> str | None:
    """*url* on the DocuSign host of ``extra["environment"]`` (``demo`` or production).

    The catalog ships the production hosts; a developer (demo) account signs
    in and refreshes on ``account-d.docusign.com``. Applied to the authorize,
    code-exchange and refresh requests alike.
    """
    if not url:
        return url
    environment = str(extra.get("environment") or "production").strip().lower()
    wanted = _HOSTS.get(environment, _HOSTS["production"])
    for host in _HOSTS.values():
        url = url.replace(f"://{host}/", f"://{wanted}/")
    return url


ADAPTER = ConnectionAdapter(environment_url=environment_url)
