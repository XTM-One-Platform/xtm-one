# SPDX-License-Identifier: Apache-2.0

"""The module artifacts a CTEM case created, and their removal by a signal purge (#2857).

A case records what it created in the modules on its own history, so a purge
that deletes the case can find them without a second register:

- the OpenCTI threat package (``threat_package`` event): the Grouping
  (``to``), its security coverage (``from``) and, while the package is drafted,
  the draft named by its page (``evidence``);
- the OpenAEV scenario of the validation (``scenario`` events, every one the
  case recorded).

:func:`artifacts_of` reads them from the history (pure). A purge started with
``module_artifacts: remove`` collects them for every case it deletes, then
:func:`remove_artifacts` deletes each one with the administrator's own access,
unless the case did not create it or a person changed it after the case last
did: an object created before the case (a package reused, a scenario adopted)
is kept, an object whose ``updated_at`` is later than the case's newest
history event plus :data:`EDIT_GRACE` is kept and named (not the security
coverage: the case delete's ``retire_coverage`` writes it just before), as is one whose state
cannot be read, a drafted package whose draft is no longer open, and a
recurring scenario. Only
ids the case recorded are ever touched: nothing is searched by name. The
default (``keep``) calls nothing.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

logger = logging.getLogger(__name__)

#: The purge option values; ``keep`` (default) leaves every artifact in the modules.
KEEP = "keep"
REMOVE = "remove"
MODES: tuple[str, ...] = (KEEP, REMOVE)
#: How long after the case's last write the modules may still stamp an object as updated.
EDIT_GRACE = timedelta(minutes=10)
#: Most artifact outcomes the job status lists by name (the counts cover them all).
DETAIL_CAP = 200

_GROUPING_READ = "query CtemArtifactGrouping($id: String!) { grouping(id: $id) { id created_at updated_at } }"
_COVERAGE_READ = "query CtemArtifactCoverage($id: String!) { securityCoverage(id: $id) { id created_at updated_at } }"
_DRAFT_READ = "query CtemArtifactDraft($id: String!) { draftWorkspace(id: $id) { id draft_status } }"
_DELETES = {
    "grouping": "mutation CtemArtifactGroupingDelete($id: ID!) { groupingDelete(id: $id) }",
    "security_coverage": "mutation CtemArtifactCoverageDelete($id: ID!) { securityCoverageDelete(id: $id) }",
    "draft": "mutation CtemArtifactDraftDelete($id: ID!) { draftWorkspaceDelete(id: $id) }",
}
_READS = {"grouping": ("grouping", _GROUPING_READ), "security_coverage": ("securityCoverage", _COVERAGE_READ)}


def _at(value: Any) -> datetime | None:
    stamp: datetime
    if isinstance(value, datetime):
        stamp = value
    else:
        try:
            stamp = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
        except ValueError:
            return None
    # A module stamp without an offset is UTC, as both modules write them.
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)


def artifacts_of(case_id: str, events: Iterable[Any], created_at: Any = None) -> list[dict[str, Any]]:
    """The module objects *case_id* recorded, from its history (pure).

    Each is ``{case_id, module, type, id, case_created_at, touched_at}``: ``touched_at``
    is the case's newest history event, the last time XTM One wrote about the case;
    ``case_created_at`` (*created_at*, else the oldest event) tells an object the case
    created from one it adopted.
    """
    from app.services.ctem_case_delete import _package_draft
    from app.services.ctem_cases_view import threat_package_of
    from app.services.ctem_validation_scenario import SCENARIO_KIND

    rows = [row for row in events if getattr(row, "at", None) is not None]
    touched = max((row.at for row in rows), default=None)
    born = _at(created_at) or min((row.at for row in rows), default=None)
    base = {
        "case_id": case_id,
        "case_created_at": born.isoformat() if born else None,
        "touched_at": touched.isoformat() if touched else None,
    }
    found: list[dict[str, Any]] = []
    package = threat_package_of(rows)
    if package:
        draft = _package_draft(package.get("url"))
        if draft:
            found.append({**base, "module": "opencti", "type": "draft", "id": draft})
        found.append({**base, "module": "opencti", "type": "grouping", "id": package["grouping_id"], "draft": draft})
        if package.get("coverage_id"):
            found.append(
                {**base, "module": "opencti", "type": "security_coverage", "id": package["coverage_id"], "draft": draft}
            )
    seen: set[str] = set()
    for row in sorted(rows, key=lambda r: r.at):
        if row.kind == SCENARIO_KIND and row.to_value and row.to_value not in seen:
            seen.add(row.to_value)
            found.append({**base, "module": "openaev", "type": "scenario", "id": row.to_value})
    return found


def edited_after(updated_at: Any, touched_at: Any) -> bool | None:
    """Whether the object changed after the case last wrote, past the grace; ``None`` when unreadable (pure)."""
    updated, touched = _at(updated_at), _at(touched_at)
    if updated is None or touched is None:
        return None
    return updated > touched + EDIT_GRACE


def created_before(created: Any, case_created_at: Any) -> bool | None:
    """Whether the object predates the case (adopted, not created by it); ``None`` when unreadable (pure)."""
    made, born = _at(created), _at(case_created_at)
    if made is None or born is None:
        return None
    return made < born - EDIT_GRACE


# The case delete itself writes these right before the removal (``retire_coverage``
# sets ``auto_enrichment_disable``), so their ``updated_at`` is the purge's own
# write, never a person's edit: only the creation check applies to them.
_SELF_EDITED = frozenset({"security_coverage"})


def _verdict(created: Any, updated: Any, art: dict[str, Any]) -> str | None:
    """Why *art* is kept, from its module timestamps, else ``None`` (pure)."""
    before = created_before(created, art.get("case_created_at"))
    if before is None:
        return "kept: its creation time could not be read"
    if before:
        return f"kept: created before the case ({created})"
    if art.get("type") in _SELF_EDITED:
        return None
    edited = edited_after(updated, art.get("touched_at"))
    if edited is None:
        return "kept: its last change could not be read"
    if edited:
        return f"kept: changed after the case ({updated})"
    return None


def tally(outcomes: list[dict[str, Any]]) -> dict[str, Any]:
    """``{module: {removed, kept}}`` and the outcomes by name, capped (pure)."""
    per: dict[str, dict[str, int]] = {}
    for out in outcomes:
        row = per.setdefault(out["module"], {"removed": 0, "kept": 0})
        row["removed" if out["action"] == "removed" else "kept"] += 1
    return {
        "artifacts_removed": {m: v["removed"] for m, v in per.items()},
        "artifacts_kept": {m: v["kept"] for m, v in per.items()},
        "artifacts": outcomes[:DETAIL_CAP],
    }


def count_by_module(artifacts: list[dict[str, Any]]) -> dict[str, int]:
    """How many artifacts per module a ``remove`` purge would consider (the dry-run count, pure)."""
    out: dict[str, int] = {}
    for art in artifacts:
        out[art["module"]] = out.get(art["module"], 0) + 1
    return out


async def _opencti(
    cred: tuple[str, dict[str, str]], query: str, variables: dict[str, Any]
) -> tuple[dict[str, Any], str | None]:
    from app.core.egress import egress_client
    from app.integrations.providers.opencti._common import _graphql

    base_url, headers = cred
    async with egress_client(timeout=20) as client:
        return await _graphql(client, base_url, headers, query, variables, live=True)


async def _remove_opencti(cred: tuple[str, dict[str, str]], art: dict[str, Any], gone: set[str]) -> str:
    """Delete one OpenCTI artifact; ``removed`` or why it was kept."""
    kind = art["type"]
    if kind != "draft" and art.get("draft") and art["draft"] in gone:
        return "removed"  # it lived in the draft just deleted
    if kind == "draft":
        data, err = await _opencti(cred, _DRAFT_READ, {"id": art["id"]})
        if err:
            return f"kept: draft not read ({err})"[:300]
        draft = (data or {}).get("draftWorkspace")
        if not draft:
            gone.add(art["id"])  # validated or deleted already: its content is live or gone
            return "kept: draft no longer exists"
        if str(draft.get("draft_status") or "").lower() != "open":
            return f"kept: draft is {draft.get('draft_status')}"
    else:
        root, query = _READS[kind]
        data, err = await _opencti(cred, query, {"id": art["id"]})
        if err:
            return f"kept: not read ({err})"[:300]
        obj = (data or {}).get(root)
        if not obj:
            return "kept: not found in OpenCTI"
        why = _verdict(obj.get("created_at"), obj.get("updated_at"), art)
        if why:
            return why
    _, err = await _opencti(cred, _DELETES[kind], {"id": art["id"]})
    if err:
        return f"kept: delete refused ({err})"[:300]
    if kind == "draft":
        gone.add(art["id"])
    return "removed"


async def _remove_openaev(cred: tuple[str, dict[str, str]], art: dict[str, Any]) -> str:
    """Delete one OpenAEV scenario the case recorded; ``removed`` or why it was kept."""
    from app.integrations.providers.openaev._common import _api

    base_url, headers = cred
    path = f"/api/scenarios/{art['id']}"
    resp, err = await _api(base_url, headers, "get", path, "read scenario")
    if err or resp is None:
        return f"kept: not read ({err})"[:300]
    scenario = resp.json() if resp.content else {}
    if not isinstance(scenario, dict) or not scenario:
        return "kept: not found in OpenAEV"
    if scenario.get("scenario_recurrence"):
        return "kept: recurring scenario"
    why = _verdict(scenario.get("scenario_created_at"), scenario.get("scenario_updated_at"), art)
    if why:
        return why
    _, err = await _api(base_url, headers, "delete", path, "delete scenario")
    if err:
        return f"kept: delete refused ({err})"[:300]
    return "removed"


async def remove_artifacts(
    creds: Mapping[str, tuple[str, dict[str, str]] | None], artifacts: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Remove *artifacts* (from :func:`artifacts_of`) with *creds* per module; one outcome each. Never raises.

    Drafts go first, so a Grouping or coverage that lived only in a deleted draft is
    not deleted twice. A module without access keeps its artifacts, named.
    """
    from app.core.utils import format_exception_message

    order = {"draft": 0, "grouping": 1, "security_coverage": 2, "scenario": 3}
    gone: set[str] = set()
    outcomes: list[dict[str, Any]] = []
    for art in sorted(artifacts, key=lambda a: order.get(a["type"], 9)):
        cred = creds.get(art["module"])
        if cred is None:
            action = f"kept: no {art['module']} access for this administrator"
        else:
            try:
                if art["module"] == "opencti":
                    action = await _remove_opencti(cred, art, gone)
                else:
                    action = await _remove_openaev(cred, art)
            except Exception as exc:
                action = f"kept: {format_exception_message(exc)}"[:300]
        if action != "removed":
            logger.info("CTEM purge: %s %s %s %s", art["module"], art["type"], art["id"], action)
        outcomes.append({k: art[k] for k in ("case_id", "module", "type", "id")} | {"action": action})
    return outcomes
