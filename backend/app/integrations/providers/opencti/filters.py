# SPDX-License-Identifier: Apache-2.0

"""The ``FilterGroup`` OpenCTI takes as a GraphQL variable."""

from __future__ import annotations

from typing import Any


def filter_group(filters: list[dict[str, Any]], mode: str = "and") -> dict[str, Any]:
    """Build a FilterGroup input (passed to OpenCTI as a GraphQL variable)."""
    return {"mode": mode, "filters": filters, "filterGroups": []}
