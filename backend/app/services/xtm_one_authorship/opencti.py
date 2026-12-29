# SPDX-License-Identifier: Apache-2.0

"""Who wrote an OpenCTI object: a STIX object of its stream or a GraphQL node."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.services.xtm_one_authorship.destination import Destination, fold

#: The OpenCTI extension of a stream event (``app.integrations.providers.opencti.deliveries.OPENCTI_EXTENSION``).
_EXTENSION = "extension-definition--ea279b3e-5c71-4632-ac08-831c66a786ba"


def _extension_authors(obj: Mapping[str, Any]) -> set[str]:
    extensions = obj.get("extensions")
    ext = extensions.get(_EXTENSION) if isinstance(extensions, Mapping) else None
    if not isinstance(ext, Mapping):
        return set()
    creators = {fold(i) for i in ext.get("creator_ids") or () if isinstance(i, str)}
    return creators | {fold(ext.get("created_by_ref_id"))}


def _written_by_the_outbound_sync(obj: Mapping[str, Any], authors: set[str]) -> bool:
    """Its author is the ``XTM One`` identity the outbound sync writes as (#4648), or it is a
    System carrying the description that sync writes (#1982 S3).

    The identity's standard id is derived from its name, so a stream event's ``created_by_ref``
    names it without the caller knowing any id: a Vulnerability XTM One pushes is skipped on
    its ``create``.
    """
    from app.services.inventory.outbound_opencti import SYSTEM_DESCRIPTION, author_stix_id

    return fold(author_stix_id()) in authors or fold(obj.get("description")) == fold(SYSTEM_DESCRIPTION)


DESTINATION = Destination(
    id="opencti",
    references=("external_references", "externalReferences"),
    tags=("labels", "objectLabel", "x_opencti_labels"),
    origins=("x_xtm_origin", "origin"),
    external_ids=(),
    author_ids=("created_by_ref", "creator_id", "connector_id"),
    more_authors=_extension_authors,
    also_ours=_written_by_the_outbound_sync,
)
