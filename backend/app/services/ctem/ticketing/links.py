# SPDX-License-Identifier: Apache-2.0

"""Links in a ticket."""

from __future__ import annotations


def link_text(text: str) -> str:
    """*text* safe as Markdown link text (#5688): ``[`` and ``]`` escaped, so a ``[CVE-...]`` title keeps its link."""
    return str(text).replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")


def md_link(text: str, url: str) -> str:
    """``[text](url)`` with *text* escaped (:func:`link_text`), the bare *text* without a URL (pure, #5688)."""
    return f"[{link_text(text)}]({url})" if url else str(text)


def asset_url(base_url: str, asset_id: object) -> str:
    """The public URL of an inventory asset page (#5688): ``<FRONTEND_URL><BASE_PATH>/ctem/inventory/assets/<id>``."""
    from app.core.base_path import public_url

    return public_url(base_url, f"/ctem/inventory/assets/{asset_id}") if base_url and asset_id else ""
