# SPDX-License-Identifier: Apache-2.0

"""The Groupings, security coverages and drafts of a threat package, as OpenCTI holds them (#1547, #2857).

Plain calls: which object is read, kept or deleted is decided by the CTEM case.
"""

from __future__ import annotations

import logging
from typing import Any

from app.integrations.providers.opencti import _common
from app.integrations.providers.opencti._common import _DRAFT_HEADER
from app.integrations.providers.opencti.capabilities import attach_probe
from app.integrations.providers.opencti.security_coverage import _PATCH_MUTATION

logger = logging.getLogger(__name__)


_GROUPING = "query CtemGroupingPlacement($id: String!) { grouping(id: $id) { id } }"

_GROUPING_STANDARD_ID = "query CtemGroupingStandardId($id: String!) { grouping(id: $id) { id standard_id } }"

_DRAFT_STATUS = "query CtemPackageDraftStatus($id: String!) { draftWorkspace(id: $id) { id draft_status } }"

_OPEN_DRAFTS = (
    "query CtemOpenDrafts { draftWorkspaces(filters: { mode: and, filters: "
    '[{ key: "draft_status", values: ["open"] }], filterGroups: [] }) { edges { node { id } } } }'
)


async def grouping_resolves(
    client: Any, base_url: str, headers: dict[str, str], grouping_id: str, *, draft_id: str = ""
) -> bool | None:
    """Whether *grouping_id* resolves in the live graph (no *draft_id*) or inside that draft; ``None`` unread.

    The headers carry the capability probe (``attach_probe``) as every background
    CTEM read does: a read the user's role cannot pass is never sent.
    """
    sent = {k: v for k, v in headers.items() if k != _DRAFT_HEADER}
    if draft_id:
        sent[_DRAFT_HEADER] = draft_id
    probed = attach_probe(sent, base_url)
    data, err = await _common._graphql(client, base_url, probed, _GROUPING, {"id": grouping_id}, live=not draft_id)
    if err:
        logger.info("CTEM threat package: Grouping read failed (draft %s): %s", draft_id or "live", err)
        return None
    return bool(((data or {}).get("grouping") or {}).get("id"))


async def open_draft_ids(client: Any, base_url: str, headers: dict[str, str]) -> list[str] | None:
    """The drafts still open in OpenCTI, in its own order (an unreadable row is ``""``); ``None`` when not listed."""
    data, err = await _common._graphql(
        client, base_url, attach_probe(dict(headers), base_url), _OPEN_DRAFTS, {}, live=True
    )
    if err:
        return None
    edges = ((data or {}).get("draftWorkspaces") or {}).get("edges") or []
    return [str((e or {}).get("node", {}).get("id") or "") for e in edges]


async def grouping_standard_id(
    client: Any, base_url: str, headers: dict[str, str], grouping_id: str, *, draft_id: str = ""
) -> str:
    """The ``standard_id`` (``grouping--<uuid5>``) of *grouping_id*, live or inside *draft_id*; ``''`` unread."""
    sent = {k: v for k, v in headers.items() if k != _DRAFT_HEADER}
    if draft_id:
        sent[_DRAFT_HEADER] = draft_id
    data, err = await _common._graphql(
        client, base_url, attach_probe(sent, base_url), _GROUPING_STANDARD_ID, {"id": grouping_id}, live=not draft_id
    )
    if err:
        return ""
    return str(((data or {}).get("grouping") or {}).get("standard_id") or "").strip().lower()


async def draft_status(client: Any, base_url: str, headers: dict[str, str], draft_id: str) -> str:
    """The ``draft_status`` of *draft_id* (``open``, ``validated``...), ``''`` when unread or gone."""
    sent = {k: v for k, v in headers.items() if k != _DRAFT_HEADER}
    data, err = await _common._graphql(
        client, base_url, attach_probe(sent, base_url), _DRAFT_STATUS, {"id": draft_id}, live=True
    )
    if err:
        return ""
    return str(((data or {}).get("draftWorkspace") or {}).get("draft_status") or "").strip().lower()


_GROUPING_READ = "query CtemArtifactGrouping($id: String!) { grouping(id: $id) { id created_at updated_at } }"

_COVERAGE_READ = "query CtemArtifactCoverage($id: String!) { securityCoverage(id: $id) { id created_at updated_at } }"

_DRAFT_READ = "query CtemArtifactDraft($id: String!) { draftWorkspace(id: $id) { id draft_status } }"

_DELETES = {
    "grouping": "mutation CtemArtifactGroupingDelete($id: ID!) { groupingDelete(id: $id) }",
    "security_coverage": "mutation CtemArtifactCoverageDelete($id: ID!) { securityCoverageDelete(id: $id) }",
    "draft": "mutation CtemArtifactDraftDelete($id: ID!) { draftWorkspaceDelete(id: $id) }",
}

_READS = {"grouping": ("grouping", _GROUPING_READ), "security_coverage": ("securityCoverage", _COVERAGE_READ)}


async def live_query(
    cred: tuple[str, dict[str, str]], query: str, variables: dict[str, Any]
) -> tuple[dict[str, Any], str | None]:
    from app.core.egress import egress_client

    base_url, headers = cred
    async with egress_client(timeout=20) as client:
        return await _common._graphql(client, base_url, headers, query, variables, live=True)


#: How long one coverage write may take before the delete goes on without it (#2397).
COVERAGE_TIMEOUT = 15


async def disable_coverage_enrichment(
    base_url: str, headers: dict[str, str], coverage_id: str, draft_id: str
) -> str | None:
    """Set ``auto_enrichment_disable`` true on *coverage_id* in *draft_id* (live when empty); the error or ``None``."""
    from app.core.egress import egress_client

    sent = {k: v for k, v in headers.items() if k != _DRAFT_HEADER}
    if draft_id:
        sent[_DRAFT_HEADER] = draft_id
    variables = {"id": coverage_id, "input": [{"key": "auto_enrichment_disable", "value": [True]}]}
    async with egress_client(timeout=COVERAGE_TIMEOUT) as client:
        data, err = await _common._graphql(client, base_url, attach_probe(sent, base_url), _PATCH_MUTATION, variables)
    if err:
        return err
    if not ((data or {}).get("securityCoverageFieldPatch") or {}).get("id"):
        return f"OpenCTI answered no coverage {coverage_id}"
    return None
