# SPDX-License-Identifier: Apache-2.0

"""The branches a case names that the inventory did not read (#7569).

A code host answers the dependencies of a repository for its default branch alone, so a repository read on the fix says
nothing of its support branches. The scoping records the branches its score covers
(:mod:`app.services.ctem.core.relevance_records`), the inventory tags each repository with its default branch: a branch
recorded that is no default branch was not read.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.organization_asset import OrganizationAsset
from app.services.ctem.assets import signal_facts
from app.services.ctem.core import relevance_records
from app.services.inventory.asset_identity import is_code_repository

#: The tag the code host imports write on a repository, and the characters of the branch they keep.
DEFAULT_BRANCH_TAG = "default-branch:"
DEFAULT_BRANCH_CHARS = 100


def _compared(key: str) -> str:
    return key[:DEFAULT_BRANCH_CHARS].rstrip()


def default_branches(fields: Mapping[str, Any]) -> set[str] | None:
    """The default branches the merged *fields* of an asset name, ``None`` when it is no code repository (pure).

    Empty for a repository whose default branch no source gave: then no branch of it is known to be read.
    """
    values = {k: v.get("value") if isinstance(v, Mapping) else v for k, v in fields.items()}
    tags = values.get("tags")
    named = [str(t) for t in tags if str(t).startswith(DEFAULT_BRANCH_TAG)] if isinstance(tags, list) else []
    if not named and not is_code_repository(values):
        return None
    keys = (_compared(relevance_records.branch_key(t.removeprefix(DEFAULT_BRANCH_TAG))) for t in named)
    return {key for key in keys if key}


def branches_not_read(
    record: Mapping[str, Any], repositories: Mapping[str, set[str]], signals: Mapping[str, Iterable[Any]]
) -> dict[str, list[str]]:
    """Per asset id, the branches the relevance *record* names that the inventory did not read there (pure).

    *repositories* maps each repository of the case to its default branches, *signals* each one to the case signals about
    it. The record gives the branch of a signal it counts, so that one is compared with the repository of the signal; any
    other branch may belong to any repository of the case, so the default branch of one of them reads it. A signal its
    source closed asks for no read of its branch, unless the branch of one still open on the repository is not known.
    """
    counted = relevance_records.counted_signals(record)
    listed = relevance_records.listed_branches(record)
    placed = {counted.get(str(s.id), "") for asset_id in repositories for s in signals.get(asset_id) or ()}
    loose = relevance_records.covered_branches(record) - placed
    every_default = {branch for defaults in repositories.values() for branch in defaults}
    out: dict[str, list[str]] = {}
    for asset_id, defaults in repositories.items():
        about = list(signals.get(asset_id) or ())
        still_open = [s for s in about if not signal_facts.closed_at_source(s)]
        if not still_open:
            continue
        own = {counted.get(str(s.id), "") for s in still_open}
        if "" in own:
            own = {counted.get(str(s.id), "") for s in about} - {""}
        left = {key for key in own if _compared(key) not in defaults}
        left |= {key for key in loose if _compared(key) not in every_default}
        if left:
            out[asset_id] = sorted(listed.get(key, key) for key in left)
    return out


async def unread_branches(
    db: AsyncSession, organization_id: Any, record: Mapping[str, Any] | None, signals: Mapping[str, Iterable[Any]]
) -> dict[str, list[str]]:
    """:func:`branches_not_read` of the assets *signals* names, read from the inventory. Raises when it cannot be read."""
    if not signals or not relevance_records.covered_branches(record):
        return {}
    asset = OrganizationAsset
    ids = [uuid.UUID(asset_id) for asset_id in signals]
    rows = await db.execute(
        select(asset.id, asset.fields).where(asset.organization_id == organization_id, asset.id.in_(ids))
    )
    repositories = {
        str(asset_id): defaults
        for asset_id, fields in rows.all()
        if (defaults := default_branches(fields or {})) is not None
    }
    return branches_not_read(record or {}, repositories, signals)
