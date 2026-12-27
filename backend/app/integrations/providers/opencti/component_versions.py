# SPDX-License-Identifier: Apache-2.0

"""The versions of the components an OpenCTI runs: its connectors.

Read by ``services/integration_component_versions.py``, which imports this module by its name for every
product that reports component versions (``core/suite_products.Can.REPORT_COMPONENT_VERSIONS``) and
calls :func:`read_components`.
"""

from __future__ import annotations

from typing import Any

#: The component kind an OpenCTI connector is reported as.
COMPONENT_CONNECTOR = "connector"

_CONNECTORS = "query XtmOneConnectorVersions { connectors { id name slug version } }"


def components_of(data: dict[str, Any]) -> list[dict[str, str]]:
    """The connectors of an OpenCTI ``connectors`` answer, as components."""
    rows = data.get("connectors") if isinstance(data, dict) else None
    out: list[dict[str, str]] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        out.append(
            {
                "kind": COMPONENT_CONNECTOR,
                "id": str(row["id"]),
                "name": str(row.get("name") or ""),
                "slug": str(row.get("slug") or ""),
                "version": str(row.get("version") or ""),
            }
        )
    return out


async def read_components(platform: Any, *, platform_managed: bool) -> tuple[list[dict[str, str]] | None, str | None]:
    """``(components, error)`` of the OpenCTI *platform* reaches (a ``platform_access.PlatformClient``).

    On a registered platform (*platform_managed*) the capability probe never sends the query when the
    person's role lacks the ``MODULES`` capability ``connectors`` needs.
    """
    from app.integrations.providers.opencti._common import _client, _graphql
    from app.integrations.providers.opencti.capabilities import attach_probe

    headers: Any = {**platform.headers, "Content-Type": "application/json"}
    if platform_managed:
        headers = attach_probe(headers, platform.base_url)
    async with _client(headers, timeout=30) as client:
        data, error = await _graphql(client, platform.base_url, headers, _CONNECTORS)
    if error:
        return None, str(error)
    return components_of(data), None
