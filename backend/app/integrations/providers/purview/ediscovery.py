"""Microsoft Purview eDiscovery (Premium) - cases, custodians, searches, holds.

The eDiscovery API in Microsoft Graph (``/security/cases/ediscoveryCases``)
manages the full legal-investigation lifecycle: a *case* contains *custodians*
(people whose data is in scope), *searches* (collections from Exchange /
SharePoint / Teams), *legal holds* (preservation), *review sets* (static
collected ESI), and async *operations* (the long-running jobs cases spawn).
Requires the eDiscovery roles in Microsoft Purview plus the
``eDiscovery.Read.All`` / ``eDiscovery.ReadWrite.All`` Graph permission.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects

from ._common import PurviewClient, dt, fmt_list, odata_quote, safe_json, trunc

SRC = "integration:purview"
_CASES = "/security/cases/ediscoveryCases"


def _case_id(value: str) -> str:
    return quote(value.strip(), safe="")


def _fmt_case(c: dict[str, Any]) -> str:
    return (
        f"- {c.get('displayName', 'Untitled')} | status: {c.get('status', '?')}\n"
        f"  id: {c.get('id', '?')} | externalId: {c.get('externalId') or '-'} | "
        f"created: {dt(c.get('createdDateTime'))}\n"
        f"  {trunc(c.get('description'), 160)}"
    )


def _fmt_custodian(c: dict[str, Any]) -> str:
    return (
        f"- {c.get('displayName') or c.get('email', '?')} <{c.get('email', '?')}>\n"
        f"  id: {c.get('id', '?')} | status: {c.get('status', '?')} | "
        f"hold: {c.get('holdStatus', '?')}"
    )


def _fmt_search(s: dict[str, Any]) -> str:
    return (
        f"- {s.get('displayName', 'Untitled')} | id: {s.get('id', '?')}\n"
        f"  query: {trunc(s.get('contentQuery'), 160) or '-'} | "
        f"created: {dt(s.get('createdDateTime'))}\n"
        f"  data source scopes: {s.get('dataSourceScopes') or 'none'}"
    )


# The ediscoverySearch dataSourceScopes flags a search can be scoped to.
DATA_SOURCE_SCOPES = (
    "allTenantMailboxes",
    "allTenantSites",
    "allCaseCustodians",
    "allCaseNoncustodialDataSources",
)


def _data_source_scopes(values: list[str] | None) -> tuple[str, str | None]:
    """The Graph flags string of *values*, or an error naming the valid scopes."""
    picked = [v.strip() for v in values or [] if v and v.strip()]
    unknown = [v for v in picked if v not in DATA_SOURCE_SCOPES]
    if unknown:
        return "", (f"Error: unknown data_source_scopes {', '.join(unknown)}. Valid: {', '.join(DATA_SOURCE_SCOPES)}.")
    return ",".join(dict.fromkeys(picked)), None


def _fmt_source(s: dict[str, Any]) -> str:
    """One additional source of a search: a user (mailbox) or a site."""
    kind = str(s.get("@odata.type") or "").rsplit(".", 1)[-1] or "source"
    site = s.get("site") or {}
    where = s.get("email") or site.get("webUrl") or s.get("displayName") or "?"
    return f"- {kind}: {where} | id: {s.get('id', '?')}"


def _fmt_hold(h: dict[str, Any]) -> str:
    return (
        f"- {h.get('displayName', 'Untitled')} | id: {h.get('id', '?')} | "
        f"status: {h.get('status', '?')}\n"
        f"  query: {trunc(h.get('contentQuery'), 160) or '-'}"
    )


def _fmt_review_set(r: dict[str, Any]) -> str:
    return f"- {r.get('displayName', 'Untitled')} | id: {r.get('id', '?')} | created: {dt(r.get('createdDateTime'))}"


# The counts an estimate operation carries (ediscoveryEstimateOperation).
_ESTIMATE_FIELDS = (
    "indexedItemCount",
    "indexedItemsSize",
    "unindexedItemCount",
    "unindexedItemsSize",
    "mailboxCount",
    "siteCount",
)


def _fmt_estimate_stats(o: dict[str, Any]) -> str:
    """The statistics line of an estimate operation, or ``""`` when it has none."""
    parts = [f"{name}: {o[name]}" for name in _ESTIMATE_FIELDS if o.get(name) is not None]
    return " | ".join(parts)


def _fmt_operation(o: dict[str, Any]) -> str:
    pct = o.get("percentProgress")
    pct_str = f" | {pct}%" if pct is not None else ""
    text = (
        f"- {o.get('action', '?')} | status: {o.get('status', '?')}{pct_str}\n"
        f"  id: {o.get('id', '?')} | created: {dt(o.get('createdDateTime'))} | "
        f"completed: {dt(o.get('completedDateTime'))}"
    )
    if o.get("action") == "estimateStatistics":
        stats = _fmt_estimate_stats(o)
        if stats:
            text += f"\n  {stats}"
    return text


def _purge_refusal(
    estimate: dict[str, Any],
    expected_items: int | None,
    expected_mailboxes: int | None,
) -> str | None:
    """Why a purge must not start, or ``None`` when the estimate allows it.

    The caller passes back the counts it read from the last estimate, so a
    purge only ever removes what a person or an agent saw counted, and a search
    whose results changed since (a new estimate, an edited query) is refused.
    """
    if expected_items is None or expected_mailboxes is None:
        return (
            "Error: purge needs expected_items and expected_mailboxes, the counts "
            "of the last estimate (read them with action 'last_estimate')."
        )
    if not estimate:
        return (
            "Error: this search has no estimate. Run action "
            "'estimate_statistics', wait for it to succeed, then read it with "
            "'last_estimate'."
        )
    status = str(estimate.get("status") or "")
    if status.lower() != "succeeded":
        return (
            f"Error: the last estimate of this search is '{status or 'unknown'}', "
            "not 'succeeded'. Purge only after a succeeded estimate."
        )
    items = estimate.get("indexedItemCount")
    mailboxes = estimate.get("mailboxCount")
    if items != expected_items or mailboxes != expected_mailboxes:
        return (
            f"Error: the last estimate counts {items} item(s) in {mailboxes} "
            f"mailbox(es), not the expected {expected_items} in "
            f"{expected_mailboxes}. Nothing was purged: read 'last_estimate' "
            "again and confirm the counts."
        )
    if not mailboxes:
        return (
            "Error: the last estimate searched 0 mailboxes, so the search has "
            "no mailbox in scope. Set data_source_scopes allTenantMailboxes "
            "(action 'update') or add a user source (action 'add_source'), "
            "then estimate again. Nothing was purged."
        )
    if not items:
        return "Error: the last estimate matched no item; nothing to purge."
    return None


def _operation_id(resp: Any) -> str:
    """The operation id of an async Graph call: its Location header's last segment."""
    headers = getattr(resp, "headers", None) or {}
    location = headers.get("Location") or headers.get("location") or ""
    if location:
        return location.rstrip("/").rsplit("/", 1)[-1].strip("'()")
    return str(safe_json(resp).get("id") or "")


def register(client: PurviewClient, executor: CallableToolExecutor) -> list[ToolDefinition]:
    async def list_purview_ediscovery_cases(status: str = "", top: int = 25, skiptoken: str = "") -> str:
        params: dict[str, Any] = {"$orderby": "createdDateTime desc"}
        if status:
            params["$filter"] = f"status eq '{odata_quote(status)}'"
        if skiptoken:
            params["$skiptoken"] = skiptoken
        items, err, next_tok = await client.graph_paged(
            _CASES, "list eDiscovery cases", top=min(top, 100), params=params
        )
        if err:
            return err
        return fmt_list(
            items,
            _fmt_case,
            noun="eDiscovery case",
            skiptoken=next_tok,
            empty_msg="No eDiscovery cases found.",
        )

    async def get_purview_ediscovery_case(case_id: str) -> str:
        data, err = await client.graph_get_json(f"{_CASES}/{_case_id(case_id)}", "get eDiscovery case")
        if err:
            return err
        return _fmt_case(data or {})

    async def create_purview_ediscovery_case(display_name: str, description: str = "", external_id: str = "") -> str:
        body: dict[str, Any] = {"displayName": display_name}
        if description:
            body["description"] = description
        if external_id:
            body["externalId"] = external_id
        resp, err = await client.graph_request("post", _CASES, "create eDiscovery case", json=body)
        if err:
            return err
        c = safe_json(resp)
        return (
            f"Created eDiscovery case '{c.get('displayName', display_name)}' "
            f"(id: {c.get('id', '?')}, status: {c.get('status', 'active')})."
        )

    async def manage_purview_ediscovery_case(
        action: str,
        case_id: str,
        display_name: str = "",
        description: str = "",
        external_id: str = "",
    ) -> str:
        cid = _case_id(case_id)
        if action == "close":
            _, err = await client.graph_request("post", f"{_CASES}/{cid}/close", "close eDiscovery case")
            return err or (
                f"Closing eDiscovery case {case_id} (an async operation - poll "
                f"with list_purview_ediscovery_operations)."
            )
        if action == "reopen":
            _, err = await client.graph_request("post", f"{_CASES}/{cid}/reopen", "reopen eDiscovery case")
            return err or f"Reopening eDiscovery case {case_id}."
        if action == "update":
            patch: dict[str, Any] = {}
            if display_name:
                patch["displayName"] = display_name
            if description:
                patch["description"] = description
            if external_id:
                patch["externalId"] = external_id
            if not patch:
                return "Error: provide display_name, description, or external_id to update."
            _, err = await client.graph_request("patch", f"{_CASES}/{cid}", "update eDiscovery case", json=patch)
            return err or f"Updated eDiscovery case {case_id}."
        if action == "delete":
            _, err = await client.graph_request("delete", f"{_CASES}/{cid}", "delete eDiscovery case")
            return err or (f"Deleted eDiscovery case {case_id}. This is permanent and cannot be undone.")
        return "Error: unknown action. Valid actions: close, reopen, update, delete."

    async def list_purview_ediscovery_custodians(case_id: str, top: int = 50, skiptoken: str = "") -> str:
        params: dict[str, Any] = {}
        if skiptoken:
            params["$skiptoken"] = skiptoken
        items, err, next_tok = await client.graph_paged(
            f"{_CASES}/{_case_id(case_id)}/custodians",
            "list custodians",
            top=min(top, 100),
            params=params,
        )
        if err:
            return err
        return fmt_list(
            items,
            _fmt_custodian,
            noun="custodian",
            skiptoken=next_tok,
            empty_msg="No custodians on this case.",
        )

    async def manage_purview_ediscovery_custodian(
        action: str, case_id: str, email: str = "", custodian_id: str = ""
    ) -> str:
        cid = _case_id(case_id)
        if action == "add":
            if not email:
                return "Error: email is required to add a custodian."
            resp, err = await client.graph_request(
                "post",
                f"{_CASES}/{cid}/custodians",
                "add custodian",
                json={"email": email},
            )
            if err:
                return err
            cust = safe_json(resp)
            return (
                f"Added custodian {email} (id: {cust.get('id', '?')}). Create the "
                f"custodian's data sources next to reference their mailbox / OneDrive."
            )
        if action in ("release", "activate"):
            if not custodian_id:
                return f"Error: custodian_id is required to {action} a custodian."
            verb = "release" if action == "release" else "activate"
            _, err = await client.graph_request(
                "post",
                f"{_CASES}/{cid}/custodians/{_case_id(custodian_id)}/{verb}",
                f"{verb} custodian",
            )
            return err or f"Requested to {verb} custodian {custodian_id} (async)."
        return "Error: unknown action. Valid actions: add, release, activate."

    async def list_purview_ediscovery_searches(case_id: str, top: int = 50, skiptoken: str = "") -> str:
        params: dict[str, Any] = {}
        if skiptoken:
            params["$skiptoken"] = skiptoken
        items, err, next_tok = await client.graph_paged(
            f"{_CASES}/{_case_id(case_id)}/searches",
            "list searches",
            top=min(top, 100),
            params=params,
        )
        if err:
            return err
        return fmt_list(
            items,
            _fmt_search,
            noun="search",
            skiptoken=next_tok,
            empty_msg="No searches on this case.",
        )

    async def manage_purview_ediscovery_search(
        action: str,
        case_id: str,
        search_id: str = "",
        display_name: str = "",
        content_query: str = "",
        description: str = "",
        expected_items: int | None = None,
        expected_mailboxes: int | None = None,
        purge_type: str = "recoverable",
        include_teams: bool = False,
        data_source_scopes: list[str] | None = None,
        source_email: str = "",
        site_url: str = "",
    ) -> str:
        cid = _case_id(case_id)
        base = f"{_CASES}/{cid}/searches"
        scopes, scope_err = _data_source_scopes(data_source_scopes)
        if scope_err:
            return scope_err
        if action == "create":
            if not display_name:
                return "Error: display_name is required to create a search."
            body: dict[str, Any] = {"displayName": display_name}
            if content_query:
                body["contentQuery"] = content_query
            if description:
                body["description"] = description
            if scopes:
                body["dataSourceScopes"] = scopes
            resp, err = await client.graph_request("post", base, "create search", json=body)
            if err:
                return err
            s = safe_json(resp)
            return f"Created search '{display_name}' (id: {s.get('id', '?')})."
        if not search_id:
            return f"Error: search_id is required for action '{action}'."
        sid = _case_id(search_id)
        if action == "get":
            data, err = await client.graph_get_json(f"{base}/{sid}", "get search")
            if err:
                return err
            sources, src_err, _ = await client.graph_paged(
                f"{base}/{sid}/additionalSources",
                "list search additional sources",
                top=100,
            )
            listed = (
                f"could not be read: {src_err}" if src_err else "\n".join(_fmt_source(s) for s in sources) or "none"
            )
            return f"{_fmt_search(data or {})}\n  additional sources:\n{listed}"
        if action == "list_sources":
            sources, err, next_tok = await client.graph_paged(
                f"{base}/{sid}/additionalSources",
                "list search additional sources",
                top=100,
            )
            if err:
                return err
            return fmt_list(
                sources,
                _fmt_source,
                noun="source",
                skiptoken=next_tok,
                empty_msg="No additional sources on this search.",
            )
        if action == "add_source":
            if bool(source_email) == bool(site_url):
                return "Error: add_source needs exactly one of source_email or site_url."
            if source_email:
                source: dict[str, Any] = {
                    "@odata.type": "microsoft.graph.security.userSource",
                    "email": source_email.strip(),
                    "includedSources": "mailbox",
                }
            else:
                source = {
                    "@odata.type": "microsoft.graph.security.siteSource",
                    "site": {"webUrl": site_url.strip()},
                }
            resp, err = await client.graph_request(
                "post",
                f"{base}/{sid}/additionalSources",
                "add search additional source",
                json=source,
            )
            if err:
                return err
            added = safe_json(resp)
            return (
                f"Added {source_email.strip() or site_url.strip()} to search "
                f"{search_id} (source id: {added.get('id', '?')}). Estimate again "
                "before a purge."
            )
        if action == "update":
            patch: dict[str, Any] = {}
            if display_name:
                patch["displayName"] = display_name
            if content_query:
                patch["contentQuery"] = content_query
            if description:
                patch["description"] = description
            if scopes:
                patch["dataSourceScopes"] = scopes
            if not patch:
                return "Error: provide display_name, content_query, description, or data_source_scopes."
            _, err = await client.graph_request("patch", f"{base}/{sid}", "update search", json=patch)
            return err or f"Updated search {search_id}."
        if action == "estimate_statistics":
            _, err = await client.graph_request(
                "post",
                f"{base}/{sid}/estimateStatistics",
                "estimate search statistics",
            )
            return err or (
                f"Started statistics estimation for search {search_id} (async - "
                f"read the result with action 'last_estimate')."
            )
        if action == "last_estimate":
            data, err = await client.graph_get_json(
                f"{base}/{sid}/lastEstimateStatisticsOperation",
                "get last estimate",
            )
            if err:
                return err
            if not data:
                return f"Search {search_id} has no estimate yet."
            stats = _fmt_estimate_stats(data)
            return (
                f"Last estimate of search {search_id} | status: "
                f"{data.get('status', '?')} | id: {data.get('id', '?')} | "
                f"completed: {dt(data.get('completedDateTime'))}\n"
                f"  {stats or 'no statistics yet'}"
            )
        if action == "purge":
            if purge_type != "recoverable":
                return (
                    f"Error: purge_type '{purge_type}' is refused. Only "
                    "'recoverable' (soft delete, recoverable for 14 days) is "
                    "allowed; permanentlyDelete is never sent."
                )
            estimate, err = await client.graph_get_json(
                f"{base}/{sid}/lastEstimateStatisticsOperation",
                "get last estimate",
            )
            if err:
                return f"Error: could not read the last estimate, nothing purged. {err}"
            refusal = _purge_refusal(estimate or {}, expected_items, expected_mailboxes)
            if refusal:
                return refusal
            areas = "mailboxes,teamsMessages" if include_teams else "mailboxes"
            resp, err = await client.graph_request(
                "post",
                f"{base}/{sid}/purgeData",
                "purge search results",
                json={"purgeType": "recoverable", "purgeAreas": areas},
            )
            if err:
                return err
            op_id = _operation_id(resp) or "unknown"
            return (
                f"Started a recoverable purge of search {search_id} "
                f"({expected_items} item(s) in {expected_mailboxes} mailbox(es), "
                f"areas: {areas}). Operation id: {op_id} (async - poll "
                f"list_purview_ediscovery_operations)."
            )
        return (
            "Error: unknown action. Valid actions: create, get, update, "
            "add_source, list_sources, estimate_statistics, last_estimate, purge."
        )

    async def list_purview_ediscovery_holds(case_id: str, top: int = 50, skiptoken: str = "") -> str:
        params: dict[str, Any] = {}
        if skiptoken:
            params["$skiptoken"] = skiptoken
        items, err, next_tok = await client.graph_paged(
            f"{_CASES}/{_case_id(case_id)}/legalHolds",
            "list legal holds",
            top=min(top, 100),
            params=params,
        )
        if err:
            return err
        return fmt_list(
            items,
            _fmt_hold,
            noun="legal hold",
            skiptoken=next_tok,
            empty_msg="No legal holds on this case.",
        )

    async def list_purview_ediscovery_review_sets(case_id: str, top: int = 50, skiptoken: str = "") -> str:
        params: dict[str, Any] = {}
        if skiptoken:
            params["$skiptoken"] = skiptoken
        items, err, next_tok = await client.graph_paged(
            f"{_CASES}/{_case_id(case_id)}/reviewSets",
            "list review sets",
            top=min(top, 100),
            params=params,
        )
        if err:
            return err
        return fmt_list(
            items,
            _fmt_review_set,
            noun="review set",
            skiptoken=next_tok,
            empty_msg="No review sets on this case.",
        )

    async def list_purview_ediscovery_operations(case_id: str, top: int = 25, skiptoken: str = "") -> str:
        params: dict[str, Any] = {}
        if skiptoken:
            params["$skiptoken"] = skiptoken
        items, err, next_tok = await client.graph_paged(
            f"{_CASES}/{_case_id(case_id)}/operations",
            "list case operations",
            top=min(top, 100),
            params=params,
        )
        if err:
            return err
        return fmt_list(
            items,
            _fmt_operation,
            noun="case operation",
            skiptoken=next_tok,
            empty_msg="No operations recorded on this case.",
        )

    handlers = {
        "list_purview_ediscovery_cases": list_purview_ediscovery_cases,
        "get_purview_ediscovery_case": get_purview_ediscovery_case,
        "create_purview_ediscovery_case": create_purview_ediscovery_case,
        "manage_purview_ediscovery_case": manage_purview_ediscovery_case,
        "list_purview_ediscovery_custodians": list_purview_ediscovery_custodians,
        "manage_purview_ediscovery_custodian": manage_purview_ediscovery_custodian,
        "list_purview_ediscovery_searches": list_purview_ediscovery_searches,
        "manage_purview_ediscovery_search": manage_purview_ediscovery_search,
        "list_purview_ediscovery_holds": list_purview_ediscovery_holds,
        "list_purview_ediscovery_review_sets": list_purview_ediscovery_review_sets,
        "list_purview_ediscovery_operations": list_purview_ediscovery_operations,
    }
    for name, fn in handlers.items():
        executor.register(name, fn)

    return [
        ToolDefinition(
            name="list_purview_ediscovery_cases",
            effects=Effects.READ,
            description=(
                "List Microsoft Purview eDiscovery (Premium) cases - the "
                "containers for legal investigations. Optionally filter by status "
                "(active, closing, closedWithError, etc.). Returns each case's "
                "displayName, status, id (use with the other eDiscovery tools), "
                "externalId, and created date."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "status": {
                        "type": "string",
                        "description": "Filter by case status, e.g. 'active' or 'closed'.",
                    },
                    "top": {"type": "integer", "default": 25},
                    "skiptoken": {"type": "string"},
                },
            },
            source=SRC,
            priority=0,
        ),
        ToolDefinition(
            name="get_purview_ediscovery_case",
            effects=Effects.READ,
            description=(
                "Get one eDiscovery case by id, including its status and "
                "description. Use list_purview_ediscovery_cases first to find the id."
            ),
            input_schema={
                "type": "object",
                "properties": {"case_id": {"type": "string", "description": "The eDiscovery case id."}},
                "required": ["case_id"],
            },
            source=SRC,
            priority=0,
        ),
        ToolDefinition(
            name="create_purview_ediscovery_case",
            effects=Effects.ADDS,
            description=(
                "Create a new eDiscovery (Premium) case. Provide a display_name "
                "and optionally a description and an external case number "
                "(external_id). Returns the new case id to add custodians, "
                "searches, and holds to."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "display_name": {"type": "string", "description": "Case name."},
                    "description": {"type": "string"},
                    "external_id": {
                        "type": "string",
                        "description": "External case / matter number for cross-reference.",
                    },
                },
                "required": ["display_name"],
            },
            source=SRC,
            priority=1,
        ),
        ToolDefinition(
            name="manage_purview_ediscovery_case",
            effects=Effects.CHANGES,
            description=(
                "Lifecycle operations on an eDiscovery case. action is one of: "
                "'close' (close the case - async), 'reopen', 'update' (change "
                "display_name / description / external_id), or 'delete' "
                "(PERMANENT - removes the case and its contents, cannot be undone)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["close", "reopen", "update", "delete"],
                    },
                    "case_id": {"type": "string"},
                    "display_name": {"type": "string"},
                    "description": {"type": "string"},
                    "external_id": {"type": "string"},
                },
                "required": ["action", "case_id"],
            },
            source=SRC,
            priority=2,
        ),
        ToolDefinition(
            name="list_purview_ediscovery_custodians",
            effects=Effects.READ,
            description=(
                "List the custodians on an eDiscovery case - the people whose data "
                "(mailbox, OneDrive, Teams) is in scope. Returns each custodian's "
                "email, status, and hold status."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "case_id": {"type": "string"},
                    "top": {"type": "integer", "default": 50},
                    "skiptoken": {"type": "string"},
                },
                "required": ["case_id"],
            },
            source=SRC,
            priority=0,
        ),
        ToolDefinition(
            name="manage_purview_ediscovery_custodian",
            effects=Effects.CHANGES,
            description=(
                "Manage custodians on an eDiscovery case. action is one of: 'add' "
                "(add a custodian by email - their data is then held/searchable), "
                "'release' (release the custodian from the case), or 'activate' "
                "(re-activate a released custodian). 'release'/'activate' need the "
                "custodian_id from list_purview_ediscovery_custodians."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["add", "release", "activate"],
                    },
                    "case_id": {"type": "string"},
                    "email": {
                        "type": "string",
                        "description": "Custodian SMTP address (for 'add').",
                    },
                    "custodian_id": {
                        "type": "string",
                        "description": "Custodian id (for 'release'/'activate').",
                    },
                },
                "required": ["action", "case_id"],
            },
            source=SRC,
            priority=1,
        ),
        ToolDefinition(
            name="list_purview_ediscovery_searches",
            effects=Effects.READ,
            description=(
                "List the searches (source collections) on an eDiscovery case - the "
                "queries that collect data from Exchange, SharePoint, and Teams. "
                "Returns each search's displayName, contentQuery (KQL), and id."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "case_id": {"type": "string"},
                    "top": {"type": "integer", "default": 50},
                    "skiptoken": {"type": "string"},
                },
                "required": ["case_id"],
            },
            source=SRC,
            priority=0,
        ),
        ToolDefinition(
            name="manage_purview_ediscovery_search",
            effects=Effects.CHANGES,
            description=(
                "Manage searches on an eDiscovery case. action is one of: 'create' "
                "(new search with display_name + optional content_query KQL and "
                "data_source_scopes), 'get' (one search by search_id, with its "
                "scopes and additional sources), 'update' (change the query, name "
                "or scopes), 'add_source' (a user mailbox by source_email or a site "
                "by site_url), 'list_sources' (the additional sources), "
                "'estimate_statistics' (start an async estimate), 'last_estimate' "
                "(the last estimate's status and item, mailbox and site counts), or "
                "'purge' (recoverable soft delete of the results from mailboxes; "
                "refused unless the last estimate succeeded and matches "
                "expected_items and expected_mailboxes; returns the operation id)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "create",
                            "get",
                            "update",
                            "add_source",
                            "list_sources",
                            "estimate_statistics",
                            "last_estimate",
                            "purge",
                        ],
                    },
                    "case_id": {"type": "string"},
                    "search_id": {"type": "string"},
                    "display_name": {"type": "string"},
                    "content_query": {
                        "type": "string",
                        "description": 'KQL content query, e.g. "subject:contract AND date>=2024-01-01".',
                    },
                    "description": {"type": "string"},
                    "expected_items": {
                        "type": "integer",
                        "description": "purge: indexedItemCount read from last_estimate.",
                    },
                    "expected_mailboxes": {
                        "type": "integer",
                        "description": "purge: mailboxCount read from last_estimate.",
                    },
                    "purge_type": {
                        "type": "string",
                        "enum": ["recoverable"],
                        "description": "purge: only recoverable (soft delete) is allowed.",
                    },
                    "include_teams": {
                        "type": "boolean",
                        "description": "purge: also purge Teams messages (default mailboxes only).",
                    },
                    "data_source_scopes": {
                        "type": "array",
                        "items": {"type": "string", "enum": list(DATA_SOURCE_SCOPES)},
                        "description": "create/update: where the search looks, e.g. allTenantMailboxes for every mailbox.",
                    },
                    "source_email": {
                        "type": "string",
                        "description": "add_source: the user whose mailbox is added.",
                    },
                    "site_url": {
                        "type": "string",
                        "description": "add_source: the SharePoint or OneDrive site URL added.",
                    },
                },
                "required": ["action", "case_id"],
            },
            source=SRC,
            priority=2,
        ),
        ToolDefinition(
            name="list_purview_ediscovery_holds",
            effects=Effects.READ,
            description=(
                "List the legal holds on an eDiscovery case (the preservation "
                "policies that lock content for litigation). Returns each hold's "
                "displayName, status, and contentQuery."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "case_id": {"type": "string"},
                    "top": {"type": "integer", "default": 50},
                    "skiptoken": {"type": "string"},
                },
                "required": ["case_id"],
            },
            source=SRC,
            priority=0,
        ),
        ToolDefinition(
            name="list_purview_ediscovery_review_sets",
            effects=Effects.READ,
            description=(
                "List the review sets on an eDiscovery case - the static collections "
                "of electronically stored information (ESI) gathered for review and "
                "export. Returns each review set's displayName and id."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "case_id": {"type": "string"},
                    "top": {"type": "integer", "default": 50},
                    "skiptoken": {"type": "string"},
                },
                "required": ["case_id"],
            },
            source=SRC,
            priority=0,
        ),
        ToolDefinition(
            name="list_purview_ediscovery_operations",
            effects=Effects.READ,
            description=(
                "List the async operations (jobs) on an eDiscovery case - e.g. case "
                "close, statistics estimation, holds being applied, or data being "
                "added to a review set. Returns each operation's action, status, and "
                "percent progress. Use this to poll the result of any async "
                "eDiscovery action."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "case_id": {"type": "string"},
                    "top": {"type": "integer", "default": 25},
                    "skiptoken": {"type": "string"},
                },
                "required": ["case_id"],
            },
            source=SRC,
            priority=0,
        ),
    ]
