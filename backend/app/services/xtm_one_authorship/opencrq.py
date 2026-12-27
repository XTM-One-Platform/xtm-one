# SPDX-License-Identifier: Apache-2.0

"""Who wrote an OpenCRQ object: an asset or an evidence row."""

from __future__ import annotations

from app.services.xtm_one_authorship.destination import Destination

DESTINATION = Destination(
    id="opencrq",
    references=("external_references", "externalReferences"),
    tags=("tags", "labels"),
    origins=("origin", "source", "sourceOrigin", "x_xtm_origin"),
    external_ids=("externalRef", "external_ref"),
    author_ids=("createdBy", "created_by", "connectorId", "connector_id"),
)
