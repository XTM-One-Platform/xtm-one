# SPDX-License-Identifier: Apache-2.0

"""Who wrote an OpenAEV object: a finding, an asset or a normalized ``_openaev_event``."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.services.xtm_one_authorship.destination import Destination, fold


def _observed(obj: Mapping[str, Any]) -> bool:
    """#6867: a finding a simulation observed: OpenAEV's own, whoever created it (the origin is set once)."""
    return fold(obj.get("finding_observation")) == "active"


DESTINATION = Destination(
    id="openaev",
    references=("external_references",),
    tags=("finding_tags", "asset_tags", "tags", "tag_names"),
    origins=("origin", "asset_last_seen_source", "finding_origin", "x_xtm_origin"),
    external_ids=("asset_external_reference", "finding_external_reference"),
    author_ids=("created_by", "user_id", "connector_id", "collector_id"),
    proved_there=_observed,
)
