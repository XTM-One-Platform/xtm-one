# SPDX-License-Identifier: Apache-2.0

"""OpenAEV finding + vulnerability tools.

* ``manage_openaev_finding``       - finding get and summary, and delete / bulk_delete (OpenAEV
  #9233 removed the finding create and update endpoints: a finding is produced by an inject's
  detection, one per type, value and location; search is the core search_openaev_findings tool).
  The deletes use the tenant routes OpenAEV #10476 added in 3.261216.0
  (``DELETE /api/tenants/{id}/findings/{finding}``, ``POST /api/tenants/{id}/findings/delete``,
  capability ``DELETE_FINDINGS``): refused before any request on an older OpenAEV (xtm-one #6018).
* ``manage_openaev_vulnerability`` - vulnerability list/get/create/update/delete
  (CVE lookup is in the core get_openaev_vulnerability tool).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from typing import Any

from app.core.module_versions import parse_version
from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects

from ._common import PlatformCapabilities, _api, _fmt_finding, _search_body, json_answer

logger = logging.getLogger(__name__)

_SOURCE = "integration:openaev"

#: The first OpenAEV release with the finding delete routes (OpenAEV #10476).
FINDING_DELETE_MIN_VERSION = "3.261216.0"
_READ_ACTIONS = ("get", "summary")
_DELETE_ACTIONS = ("delete", "bulk_delete")
#: OpenAEV caps one bulk delete at 1000 ids (``FindingDeleteInput``).
_BULK_DELETE_MAX = 1000


def _finding_call_is_read(arguments: Mapping[str, Any]) -> bool:
    """A get or summary changes nothing; delete and bulk_delete do."""
    return str(arguments.get("action") or "").strip().lower() in _READ_ACTIONS


def _delete_version_refusal(version: str) -> str:
    """Why a delete is refused on *version*, or ``""`` when the OpenAEV carries the routes."""
    parsed = parse_version(version)
    floor = parse_version(FINDING_DELETE_MIN_VERSION)
    if parsed is not None and floor is not None and parsed >= floor:
        return ""
    shown = f"OpenAEV {version}" if version else "an OpenAEV whose version could not be read"
    return (
        f"Refused: deleting findings needs OpenAEV {FINDING_DELETE_MIN_VERSION} or later "
        f"(the finding delete API), and this integration reaches {shown}. Nothing was sent."
    )


def _with_capability_hint(err: str) -> str:
    """Name the OpenAEV capability a refused delete needs."""
    if "access denied" in err or "HTTP 403" in err:
        return (
            f"{err} Deleting findings needs the DELETE_FINDINGS capability on the "
            "OpenAEV tenant for the integration's account."
        )
    return err


def register(
    base_url: str,
    headers: dict[str, str],
    executor: CallableToolExecutor,
    *,
    capabilities: PlatformCapabilities | None = None,
) -> list[ToolDefinition]:
    caps = capabilities if capabilities is not None else getattr(headers, "tenant_scope", None)

    async def _delete_tenant() -> tuple[str, str]:
        """``(tenant_id, "")`` when a delete may be sent, else ``("", refusal)``."""
        if caps is None:
            return "", _delete_version_refusal("")
        refusal = _delete_version_refusal(await caps.version())
        if refusal:
            return "", refusal
        tenant_id = await caps.tenant_id()
        if not tenant_id:
            return "", (
                "Refused: deleting findings needs the tenant-scoped route, and the "
                "tenant id could not be resolved (set the integration's Tenant field, "
                "or give the API token platform-settings read access). Nothing was sent."
            )
        return tenant_id, ""

    async def _delete_one(finding_id: str) -> str:
        tenant_id, refusal = await _delete_tenant()
        if refusal:
            return refusal
        _, err = await _api(
            base_url,
            headers,
            "delete",
            f"/api/findings/{finding_id}",
            "delete finding",
            tenant_id=tenant_id,
        )
        if err:
            return _with_capability_hint(err)
        return f"Deleted finding {finding_id} and its occurrences (injects, simulations and assets kept)."

    async def _delete_many(finding_ids: list[str]) -> str:
        ids = list(dict.fromkeys(i.strip() for i in finding_ids if isinstance(i, str) and i.strip()))
        if not ids:
            return "finding_ids is required for action 'bulk_delete' (a list of finding ids)."
        if len(ids) > _BULK_DELETE_MAX:
            return f"bulk_delete takes at most {_BULK_DELETE_MAX} finding ids per call; {len(ids)} were given."
        tenant_id, refusal = await _delete_tenant()
        if refusal:
            return refusal
        resp, err = await _api(
            base_url,
            headers,
            "post",
            "/api/findings/delete",
            "bulk delete findings",
            json={"finding_ids": ids},
            tenant_id=tenant_id,
        )
        if err or resp is None:
            return _with_capability_hint(err or "OpenAEV answered nothing.")
        try:
            body = resp.json()
        except ValueError:
            body = None
        if not isinstance(body, list):
            return (
                "OpenAEV accepted the bulk delete but did not answer the list of ids it "
                "deleted; read the findings back with search_openaev_findings."
            )
        deleted = [str(i) for i in body]
        skipped = [i for i in ids if i not in set(deleted)]
        lines = [f"Deleted {len(deleted)} of {len(ids)} finding(s) with their occurrences."]
        if deleted:
            lines.append("Deleted: " + ", ".join(deleted))
        if skipped:
            lines.append("Skipped (unknown or outside the tenant): " + ", ".join(skipped))
        return "\n".join(lines)

    async def manage_openaev_finding(
        action: str = "", finding_id: str = "", finding_ids: list[str] | None = None
    ) -> str:
        action = (action or "").strip().lower()
        if action not in _READ_ACTIONS + _DELETE_ACTIONS:
            return (
                f"Unknown action '{action}'. Valid actions: get, summary, delete, bulk_delete. "
                "(Use search_openaev_findings to search; findings cannot be created or updated.)"
            )
        if action == "bulk_delete":
            return await _delete_many(list(finding_ids or []))
        if not finding_id:
            return f"finding_id is required for action '{action}'."
        if action == "delete":
            return await _delete_one(finding_id)
        if action == "get":
            resp, err = await _api(base_url, headers, "get", f"/api/findings/{finding_id}", "get finding")
            if err or resp is None:
                return err or "OpenAEV answered nothing."
            body = resp.json()
            if not isinstance(body, dict):
                return json_answer(body, 2000)
            return _fmt_finding(body, base_url) + "\n" + json_answer(body, 2000)
        resp, err = await _api(base_url, headers, "get", f"/api/findings/{finding_id}/summary", "get finding summary")
        if err or resp is None:
            return err or "OpenAEV answered nothing."
        return json_answer(resp.json(), 4000)

    async def manage_openaev_vulnerability(
        action: str = "",
        vulnerability_id: str = "",
        external_id: str = "",
        cvss: float | None = None,
        description: str = "",
        config: str = "",
        search: str = "",
        limit: int = 20,
    ) -> str:
        action = (action or "").strip().lower()

        extra: dict = {}
        if config:
            try:
                extra = json.loads(config)
            except ValueError as exc:
                return f"config must be a valid JSON object: {exc}"
            if not isinstance(extra, dict):
                return "config must be a JSON object of field->value pairs."

        def _body() -> dict:
            b = dict(extra)
            if external_id:
                b["vulnerability_external_id"] = external_id
            if cvss is not None:
                b["vulnerability_cvss_v31"] = cvss
            if description:
                b["vulnerability_description"] = description
            return b

        if action == "list":
            resp, err = await _api(
                base_url,
                headers,
                "post",
                "/api/vulnerabilities/search",
                "search vulnerabilities",
                json=_search_body(size=min(limit, 50), text_search=search or None),
            )
            if err:
                return err
            data = resp.json()
            items = data.get("content", data) if isinstance(data, dict) else data
            if not items:
                return "No vulnerabilities found."
            return f"Vulnerabilities ({len(items)}):\n" + "\n".join(
                f"- {v.get('vulnerability_external_id', '?')} "
                f"(cvss {v.get('vulnerability_cvss_v31', '?')}) "
                f"(id: {v.get('vulnerability_id')})"
                for v in items
            )

        if action == "get":
            if not vulnerability_id:
                return "vulnerability_id is required for action 'get'."
            resp, err = await _api(
                base_url,
                headers,
                "get",
                f"/api/vulnerabilities/{vulnerability_id}",
                "get vulnerability",
            )
            if err:
                return err
            return json_answer(resp.json(), 2000)

        if action in ("create", "update"):
            if action == "create" and (not external_id or cvss is None):
                return "external_id (CVE) and cvss (0.0-10.0) are required for 'create'."
            if action == "update" and not vulnerability_id:
                return "vulnerability_id is required for action 'update'."
            body = _body()
            if action == "update" and not body:
                return "Provide at least one field to update (external_id, cvss, description, or config)."
            if action == "create":
                resp, err = await _api(
                    base_url,
                    headers,
                    "post",
                    "/api/vulnerabilities",
                    "create vulnerability",
                    json=body,
                )
            else:
                resp, err = await _api(
                    base_url,
                    headers,
                    "put",
                    f"/api/vulnerabilities/{vulnerability_id}",
                    "update vulnerability",
                    json=body,
                )
            if err:
                return err
            v = resp.json()
            verb = "Created" if action == "create" else "Updated"
            return f"{verb} vulnerability '{v.get('vulnerability_external_id')}' (id: {v.get('vulnerability_id')})."

        if action == "delete":
            if not vulnerability_id:
                return "vulnerability_id is required for action 'delete'."
            _, err = await _api(
                base_url,
                headers,
                "delete",
                f"/api/vulnerabilities/{vulnerability_id}",
                "delete vulnerability",
            )
            if err:
                return err
            return f"Deleted vulnerability {vulnerability_id}."

        return f"Unknown action '{action}'. Valid actions: list, get, create, update, delete."

    executor.register("manage_openaev_finding", manage_openaev_finding)
    executor.register("manage_openaev_vulnerability", manage_openaev_vulnerability)

    return [
        ToolDefinition(
            name="manage_openaev_finding",
            effects=Effects.CHANGES,
            description=(
                "Read or delete OpenAEV findings (produced by inject detections, one per "
                "type, value and location; never created or updated). Actions: 'get' "
                "(finding_id: status OPEN / NOT_REPRODUCED / RESOLVED, assets, latest "
                "inject, last tested), 'summary' (finding_id), 'delete' (finding_id: "
                "the finding and its occurrences), 'bulk_delete' (finding_ids: answers "
                "the ids deleted and skipped). Deletes need OpenAEV 3.261216.0+ and "
                "DELETE_FINDINGS. Use search_openaev_findings to search."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["get", "summary", "delete", "bulk_delete"]},
                    "finding_id": {"type": "string"},
                    "finding_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "bulk_delete: the finding ids, at most 1000.",
                    },
                },
                "required": ["action"],
            },
            source=_SOURCE,
            # get and summary change nothing; delete and bulk_delete remove findings (#6018).
            read_only_call=_finding_call_is_read,
        ),
        ToolDefinition(
            name="manage_openaev_vulnerability",
            effects=Effects.CHANGES,
            description=(
                "Manage OpenAEV vulnerabilities. Actions: 'list' (search), 'get' "
                "(vulnerability_id), 'create' (external_id e.g. CVE-2024-0001 + cvss "
                "0.0-10.0, optional description and config JSON for extra fields like "
                "vulnerability_remediation/vulnerability_reference_urls), 'update' "
                "(vulnerability_id + fields), 'delete' (vulnerability_id). Use the core "
                "get_openaev_vulnerability tool to look up by CVE."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "get", "create", "update", "delete"]},
                    "vulnerability_id": {"type": "string"},
                    "external_id": {"type": "string", "description": "CVE identifier."},
                    "cvss": {"type": "number", "description": "CVSS v3.1 score 0.0-10.0."},
                    "description": {"type": "string"},
                    "config": {"type": "string", "description": "JSON object of extra vulnerability fields."},
                    "search": {"type": "string"},
                    "limit": {"type": "integer", "default": 20},
                },
                "required": ["action"],
            },
            source=_SOURCE,
        ),
    ]
