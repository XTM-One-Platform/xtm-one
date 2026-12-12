# SPDX-License-Identifier: Apache-2.0

"""The PIRs of the connected OpenCTI, for the PIR picker and the names a saved profile keeps (#11589).

Read with a token minted for the person asking. OpenCTI's PIRs are an
Enterprise Edition feature: an OpenCTI without them, or one that cannot be
read, answers an empty list with the reason, never an error to the page.
Split out of the former platform draft (#5187), which was removed.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.services.organization_context import OrganizationProfile

logger = logging.getLogger(__name__)

#: PIRs read per page.
PAGE_SIZE = 100
_OCTI_PIRS = """
query XtmOrganizationPirs($first: Int, $after: ID) {
  pirs(first: $first, after: $after) {
    edges { node { id name } }
    pageInfo { hasNextPage endCursor }
  }
}
"""
#: Pages of :data:`PAGE_SIZE` PIRs read at most (#11589): 5,000 PIRs, far past any real OpenCTI.
MAX_PIR_PAGES = 50


async def read_all_pirs(
    client: Any, base_url: str, headers: dict[str, str]
) -> tuple[dict[str, Any], str | None]:
    """Every PIR of OpenCTI, page after page (#11589: the first 100 only left the rest unnamed).

    Answers ``({"pirs": {"edges": [...]}}, None)``, or ``({}, error)`` when a page fails.
    """
    from app.integrations.providers.opencti._common import _graphql

    edges: list[dict[str, Any]] = []
    after: str | None = None
    for _ in range(MAX_PIR_PAGES):
        data, err = await _graphql(client, base_url, headers, _OCTI_PIRS, {"first": PAGE_SIZE, "after": after})
        if err:
            return {}, err
        page = (data or {}).get("pirs") or {}
        edges.extend(page.get("edges") or [])
        info = page.get("pageInfo") or {}
        after = info.get("endCursor")
        if not info.get("hasNextPage") or not after:
            break
    return {"pirs": {"edges": edges}}, None


def opencti_pirs(pirs_data: dict[str, Any]) -> list[dict[str, str]]:
    """OpenCTI's PIRs as ``{id, name}`` rows, deduplicated, the name falling back to the id (no I/O)."""
    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    for edge in ((pirs_data or {}).get("pirs") or {}).get("edges") or []:
        node = edge.get("node") or {}
        pir_id = str(node.get("id") or "").strip()
        if not pir_id or pir_id in seen:
            continue
        seen.add(pir_id)
        rows.append({"id": pir_id, "name": str(node.get("name") or "").strip() or pir_id})
    return rows


async def list_pirs(db: AsyncSession, *, user_id: uuid.UUID) -> tuple[list[dict[str, str]], str | None, str]:
    """The PIRs of the connected OpenCTI for *user_id*, the reason they cannot be read, and OpenCTI's base URL.

    The base URL (empty when not connected) lets the page link each PIR to
    OpenCTI, also when the list itself could not be read (#9615).
    """
    from app.integrations.providers.opencti._common import _client
    from app.services.ctem_metrics_collector import _user_creds

    creds = await _user_creds(db, str(user_id), "opencti")
    if creds is None:
        return [], "not_connected", ""
    base_url, headers = creds
    link_base = str(base_url).rstrip("/")
    try:
        async with _client(headers, timeout=30) as client:
            data, err = await read_all_pirs(client, base_url, headers)
    except Exception as exc:  # the picker falls back to the saved names, never fails the page
        logger.warning("Organization PIR list: OpenCTI unreadable: %s", format_exception_message(exc))
        return [], "unreadable", link_base
    if err:
        # PIRs are Enterprise Edition: an OpenCTI without them answers an error here.
        return [], "unreadable", link_base
    return opencti_pirs(data), None, link_base


def missing_pir_names(ids: list[str], names: dict[str, str], rows: list[dict[str, str]]) -> dict[str, str]:
    """OpenCTI's name of each PIR of *ids* that has none in *names* (no I/O, #11589).

    A name already saved is never overwritten, and a PIR OpenCTI no longer
    returns keeps its last known name: only the gaps are filled.
    """
    live = {row["id"]: row["name"][:300] for row in rows if row.get("name") and row["name"] != row["id"]}
    return {pir: live[pir] for pir in ids if not names.get(pir) and pir in live}


async def name_saved_pirs(db: AsyncSession, *, user_id: uuid.UUID, profile: OrganizationProfile) -> OrganizationProfile:
    """*profile* with an OpenCTI name for each PIR saved without one (#11589).

    Every write path (the API, an agent's update) calls it before saving, so a
    PIR is stored with its label whoever wrote its id. No unnamed PIR: no
    OpenCTI read. OpenCTI unreadable: *profile* unchanged.
    """
    names = dict(profile.pir_names)
    if all(names.get(pir) for pir in profile.pir_ids):
        return profile
    try:
        rows, _unavailable, _url = await list_pirs(db, user_id=user_id)
    except Exception as exc:  # a name lookup never refuses a save: the page names it later
        logger.warning("Organization PIR names: OpenCTI lookup failed: %s", format_exception_message(exc))
        return profile
    found = missing_pir_names(profile.pir_ids, names, rows)
    return profile.model_copy(update={"pir_names": {**names, **found}}) if found else profile


async def backfill_pir_names(db: AsyncSession, rows: list[dict[str, str]]) -> int:
    """Store the names OpenCTI just gave for the saved PIRs that had none, in place (#11589).

    The lazy backfill of the profiles saved before every write path stored
    names: the stored profile gains the missing names, its ``pir_ids`` and
    every other field untouched (``pir_names`` is not a contract field).
    ``revision`` and ``updated_at`` are kept too: a name lookup is not a save, and
    ``updated_at`` is what the scope gate recheck and the agent context read as the
    profile's last change. Answers how many names were stored.
    """
    from sqlalchemy import update

    from app.models.organization_context import OrganizationProfileRecord
    from app.services import organization_context as org_context

    row = await org_context.current_version(db)
    if row is None:
        return 0
    stored = dict(row.profile or {})
    ids = [str(pir) for pir in stored.get("pir_ids") or []]
    names = {str(k): str(v) for k, v in (stored.get("pir_names") or {}).items()}
    found = missing_pir_names(ids, names, rows)
    if not found:
        return 0
    profile = {**stored, "pir_names": {**names, **found}}
    try:
        # An UPDATE naming updated_at as itself, so the column's onupdate never fires; the ORM-enabled
        # statement synchronizes the row already loaded in the session.
        await db.execute(
            update(OrganizationProfileRecord)
            .where(OrganizationProfileRecord.id == row.id)
            .values(profile=profile, updated_at=OrganizationProfileRecord.updated_at)
        )
        await db.commit()
    except Exception as exc:  # the backfill never fails the PIR list it rides on
        await db.rollback()
        logger.warning("Organization PIR names: backfill not stored: %s", format_exception_message(exc))
        return 0
    return len(found)
