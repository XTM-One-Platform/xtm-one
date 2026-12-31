# SPDX-License-Identifier: Apache-2.0

"""The OpenAEV page of a record named by its kind and id (#7475)."""

from __future__ import annotations

import re

from app.integrations.providers.openaev._common import aev_ui_url

#: A kind of record as it is written elsewhere -> its entity type in ``aev_ui_url``.
_ENTITY = {
    "simulation": "exercise",
    "atomic_test": "atomic_testing",
    "device": "asset",
    "endpoint": "asset",
    "host": "asset",
    "machine": "asset",
}
#: An OpenAEV object id, as it may enter an address.
_OBJECT_ID = re.compile(r"[0-9A-Za-z_-]+")


def record_page(base_url: str, kind: str, record_id: str, tenant: str = "") -> str:
    """The page of the record, or ``""`` when its kind has none or the id is not one of OpenAEV."""
    if not _OBJECT_ID.fullmatch(record_id):
        return ""
    return aev_ui_url(base_url, _ENTITY.get(kind, kind), record_id, tenant)
