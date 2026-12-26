# SPDX-License-Identifier: Apache-2.0
"""What a source is, read from its declaration in the integration catalog (#6760).

A module every source shares never lists sources: it asks which ones declare the type it needs. A source is
declared once, by the ``integration_types`` of its catalog entry, under the key its records and signals carry.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

#: The type of a source whose own sensor runs on the device and reports it.
EDR = "edr"


def sources_typed(integration_type: str) -> tuple[str, ...]:
    """The keys of the sources declaring *integration_type* in the catalog, sorted."""
    from app.api.v1.integration_catalog import PROVIDER_CATALOG

    catalog: Mapping[str, Any] = PROVIDER_CATALOG
    return tuple(
        sorted(k for k, entry in catalog.items() if integration_type in (entry.get("integration_types") or ()))
    )
