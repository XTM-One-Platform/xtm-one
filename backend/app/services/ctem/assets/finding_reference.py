# SPDX-License-Identifier: Apache-2.0

"""The reference of a finding that names no asset (#4418)."""

from __future__ import annotations

#: #4418: the reference an OpenAEV finding signal was given before #4418 (``openaev finding <id>``), and the
#: one a finding that names no asset still gets: the finding id, never an asset of the inventory.
FINDING_REF_PREFIX = "openaev finding "


def finding_ref_id(ref: object) -> str | None:
    """The OpenAEV finding id a pseudo reference names (pure); ``None`` for a real subject (#4418).

    Such a reference is never an affected asset nor an exposure key on the asset axis: the case
    loop keys it as ``<kind>:finding/<id>`` and the case views leave it out of the assets.
    """
    text = " ".join(str(ref or "").split())
    if not text.lower().startswith(FINDING_REF_PREFIX):
        return None
    return text[len(FINDING_REF_PREFIX) :].strip() or None
