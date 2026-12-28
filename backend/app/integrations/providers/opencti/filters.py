# SPDX-License-Identifier: Apache-2.0

"""The ``FilterGroup`` OpenCTI takes as a GraphQL variable."""

from __future__ import annotations


def filter_group(filters: list[dict], mode: str = "and") -> dict:
    """Build a FilterGroup input (passed to OpenCTI as a GraphQL variable)."""
    return {"mode": mode, "filters": filters, "filterGroups": []}
