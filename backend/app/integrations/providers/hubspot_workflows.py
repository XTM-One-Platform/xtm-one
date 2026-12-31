# SPDX-License-Identifier: Apache-2.0

"""The HubSpot workflow tools: list, read, create, edit, switch, delete, enrol.

HubSpot's update replaces the whole workflow and needs its current revision. The
write tools therefore take changes, never a definition to resend: they read the
workflow, apply the changes (``hubspot_workflow_model``), send the result, read
it back and answer with what differs. The definition as it was before an edit or
a delete is kept as a file first, since HubSpot cannot bring one back.

``hubspot.build_tools`` builds one :class:`HubSpotWorkflows` per toolbox around
its rate-limited request function and adds each tool's scopes to its description.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import httpx

from app.core.egress import egress_client
from app.integrations.file_delivery import PersistFileFn, deliver_file
from app.integrations.http import required_scopes
from app.integrations.providers.hubspot_activity import HubSpotActivity
from app.integrations.providers.hubspot_definition import (
    BASE_URL,
    DefinitionChangeError,
    Request,
    body_of,
    definition_from_file,
    error_details,
    given,
    keep_definition,
    refuse,
    refuse_kept,
    rows_of,
    tool,
)
from app.integrations.providers.hubspot_records import epoch_ms, parse_time_bound, split_ids
from app.integrations.providers.hubspot_scope import api_object_type, object_type_id
from app.integrations.providers.hubspot_workflow_model import (
    CONTACT_OBJECT_TYPE,
    OPERATIONS,
    Flow,
    apply_operations,
    connection_warnings,
    flow_differences,
    flow_problems,
    hidden_values,
    in_stable_order,
    mask_flow,
    matched,
    new_flow,
    position_needing_revision,
    refuse_hidden,
    refuse_new,
    refuse_uncovered,
    team_email_actions,
    update_body,
)
from app.integrations.providers.hubspot_workflow_text import (
    ACTION_NAMES,
    Names,
    action_title,
    describe_flow,
    object_name,
    references,
    uses,
)
from app.llm.base import FileRef
from app.tools.base import FileContext, ToolDefinition, ToolResult, workspace_ingest_requested
from app.tools.effects import Effects

#: The workflow API version, in one place. HubSpot's dated versions keep the same definitions.
_FLOWS = "/automation/v4/flows"
_ID_MAPPINGS = "/automation/v4/workflow-id-mappings/batch/read"
#: The action type list exists in the dated versions only: the newest first, then the one before.
_ACTION_TYPES = ("/automation/v4/2027-03-beta/action-types", "/automation/2026-09-beta/action-types")
#: The only endpoint that enrols a record: contacts, by email, in a workflow's legacy id.
_ENROLMENTS = "/automation/v2/workflows/{workflow}/enrollments/contacts/{email}"

_LIST_PAGE = 100
_LIST_MAX_PAGES = 30
#: HubSpot refuses a read of more workflows than this in one request.
_FLOWS_BATCH = 25
_READ_MAX = 10
_LISTS_BATCH = 100
_EMAILS_MAX = 25
_MIN_CATALOG_DETAIL = 10
_PERFORMANCE_DAYS = 30

_FLOW_LINK_RE = re.compile(r"/flows?/(\d+)|[?&](?:flow|workflow)Id=(\d+)", re.IGNORECASE)
_HIDDEN_FLOW_RE = re.compile(r"accessible via external|sensitive propert", re.IGNORECASE)
_FINE_SCOPES = "or, in an app with HubSpot's finer workflow scopes, "
_INCOMPLETE = (
    "HubSpot leaves out the workflows it hides from this credential (for example those using sensitive properties), "
    "without saying so: a workflow missing here can still exist."
)


def flow_id_of(value: Any) -> str:
    """The workflow id *value* is or links to (HubSpot's editor address), else ``""``."""
    text = str(value or "").strip()
    if text.isdigit():
        return text
    found = _FLOW_LINK_RE.search(text)
    return next((g for g in found.groups() if g), "") if found else ""


def _team_email_note(flow: Mapping[str, Any], *, written: bool) -> list[str]:
    """The line on the audience setting of internal emails to teams, which HubSpot's API never returns.

    A write sends the workflow without the setting, and it was found on after some: the difference read back
    cannot show it, so every write says it may be. No line without such an email.
    """
    ids = team_email_actions(flow)
    if not ids:
        return []
    line = (
        f"Internal email to teams (action {', '.join(ids)}): HubSpot's API does not show whether "
        "'Notify default team members only' is on."
    )
    if written:
        line += (
            " A write may reset it to on, and people who have the team as an additional team then get no email: check it "
            "on each of these actions in the HubSpot editor after the write."
        )
    return [line]


def _without_hidden(text: str, flow: Mapping[str, Any] | None) -> str:
    """*text* with the credentials of *flow* it repeats hidden."""
    for value, shown in sorted(hidden_values(flow or {}).items(), key=lambda pair: -len(pair[0])):
        text = text.replace(value, shown)
    return text


def changes_text(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[str]:
    """What differs, credentials hidden; a credential that changed is named without its value."""
    before, after = matched(before, after)
    shown = flow_differences(mask_flow(before), mask_flow(after), action_title)
    places = {line.partition(": ")[0] for line in shown}
    for line in flow_differences(before, after, action_title):
        place = line.partition(": ")[0]
        if place not in places:
            shown.append(f"{place}: a hidden value changed")
    return shown


def _listing_line(flow: Mapping[str, Any]) -> str:
    return (
        f"- {flow.get('id')} '{flow.get('name') or '(no name)'}' | {'ON' if flow.get('isEnabled') else 'off'} | "
        f"{object_name(flow.get('objectTypeId'))} | revision {flow.get('revisionId')} | "
        f"created {flow.get('createdAt')} | updated {flow.get('updatedAt')}"
    )


class HubSpotWorkflows:
    """The workflow tools of one toolbox."""

    def __init__(
        self,
        request: Request,
        *,
        headers: Mapping[str, str],
        activity: HubSpotActivity,
        persist_file_fn: PersistFileFn | None,
    ) -> None:
        self._request = request
        self._headers = dict(headers)
        self._activity = activity
        self._persist = persist_file_fn
        self._catalog: dict[str, list[dict[str, Any]]] = {}

    # ── Requests ────────────────────────────────────────────────────────

    async def _call(
        self, client: httpx.AsyncClient, method: str, path: str, action: str, **kwargs: Any
    ) -> tuple[httpx.Response | None, str | None]:
        """A request whose failed response is handed back, for :meth:`_explain`."""
        kwargs.setdefault("expected_statuses", set())
        return await self._request(
            client, method, f"{BASE_URL}{path}", "HubSpot", action, headers=self._headers, **kwargs
        )

    def _explain(self, resp: httpx.Response | None, err: str, flow_id: str = "", scope: str = "workflows.read") -> str:
        """*err* with HubSpot's whole answer, telling a missing scope, a hidden workflow and an unknown one apart."""
        words = error_details(resp)
        status = resp.status_code if resp is not None else 0
        if status == 404 and flow_id:
            return (
                f"Error: HubSpot has no workflow {flow_id} in this account: it was deleted, or the id is from another "
                f"account. HubSpot: {words or 'not found'}"
            )
        if status == 403 and flow_id and _HIDDEN_FLOW_RE.search(words):
            return (
                f"Error: workflow {flow_id} exists but HubSpot hides it from this credential; it can be opened in "
                "HubSpot only, unless the private app gets the sensitive-data scopes of the properties it uses "
                f"(such as crm.objects.contacts.sensitive.read, and .write to change it). HubSpot: {words}"
            )
        if status == 403 and resp is not None and not required_scopes(resp):
            fine = f"{scope.replace('workflows.', 'workflows.all.')} or {scope}"
            return f"{err} The scope is automation, {_FINE_SCOPES}{fine}." + (f" HubSpot: {words}" if words else "")
        return err if not words or words in err else f"{err} HubSpot: {words}"

    async def _read(self, client: httpx.AsyncClient, flow_id: str) -> tuple[Flow, str]:
        """The workflow; a position in its lists names the same item at every read of one revision."""
        resp, err = await self._call(client, "get", f"{_FLOWS}/{flow_id}", f"read workflow {flow_id}")
        if err:
            return {}, self._explain(resp, err, flow_id)
        flow = body_of(resp)
        if not flow.get("id"):
            return {}, f"Error: HubSpot answered workflow {flow_id} without a definition."
        return in_stable_order(flow), ""

    async def _all(self, client: httpx.AsyncClient) -> tuple[list[dict[str, Any]], bool, str]:
        """Every workflow listed, whether pages were left unread, and an error."""
        flows: list[dict[str, Any]] = []
        after = ""
        for _ in range(_LIST_MAX_PAGES):
            params = {"limit": str(_LIST_PAGE)} | ({"after": after} if after else {})
            resp, err = await self._call(client, "get", _FLOWS, "list workflows", params=params)
            if err:
                return flows, True, self._explain(resp, err)
            data = body_of(resp)
            flows.extend(rows_of(data))
            after = str(((data.get("paging") or {}).get("next") or {}).get("after") or "")
            if not after:
                return flows, False, ""
        return flows, True, ""

    async def _batch(self, client: httpx.AsyncClient, ids: Sequence[str]) -> tuple[list[Flow], str]:
        flows: list[Flow] = []
        for start in range(0, len(ids), _FLOWS_BATCH):
            inputs = [{"type": "FLOW_ID", "flowId": i} for i in ids[start : start + _FLOWS_BATCH]]
            resp, err = await self._call(
                client, "post", f"{_FLOWS}/batch/read", "read workflows", json={"inputs": inputs}
            )
            if err:
                return flows, self._explain(resp, err)
            flows.extend(rows_of(body_of(resp)))
        return flows, ""

    async def _action_types(self, client: httpx.AsyncClient, object_type: str = "") -> tuple[list[dict[str, Any]], str]:
        """HubSpot's action type list (fetched once per object type)."""
        if object_type in self._catalog:
            return self._catalog[object_type], ""
        params = {"objectTypeId": object_type} if object_type else {}
        problem = ""
        for path in _ACTION_TYPES:
            resp, err = await self._call(client, "get", path, "list workflow action types", params=params)
            if not err:
                self._catalog[object_type] = rows_of(body_of(resp))
                return self._catalog[object_type], ""
            problem = self._explain(resp, err)
            if resp is None or resp.status_code != 404:
                break
        return [], problem

    async def used_by(self, client: httpx.AsyncClient, item_ids: Sequence[str]) -> tuple[dict[str, list[str]], str]:
        """Per form or email id, the workflows that name it (those that are on first), and an error."""
        listed, partial, err = await self._all(client)
        flows, unread = ([], "") if err else await self._batch(client, [str(f.get("id")) for f in listed])
        found: dict[str, list[str]] = {}
        for flow in sorted(flows, key=lambda f: not f.get("isEnabled")):
            for item in item_ids:
                places = uses(flow, item)
                if places:
                    state = "ON" if flow.get("isEnabled") else "off"
                    line = f"{flow.get('id')} '{flow.get('name') or ''}' ({state}): {', '.join(places)}"
                    found.setdefault(item, []).append(line)
        return found, err or unread or ("the account has more workflows than were read" if partial else "")

    # ── Names ───────────────────────────────────────────────────────────

    async def _list_names(self, client: httpx.AsyncClient, ids: Sequence[str]) -> tuple[dict[str, str], str]:
        found: dict[str, str] = {}
        for start in range(0, len(ids), _LISTS_BATCH):
            resp, err = await self._call(
                client, "get", "/crm/v3/lists", "read list names", params={"listIds": list(ids[start : start + 100])}
            )
            if err:
                return found, err
            found |= {str(r.get("listId")): str(r.get("name") or "") for r in rows_of(body_of(resp), "lists")}
        return found, ""

    async def _email_names(self, client: httpx.AsyncClient, ids: Sequence[str]) -> tuple[dict[str, str], str]:
        found: dict[str, str] = {}
        for email in ids[:_EMAILS_MAX]:
            resp, err = await self._call(
                client, "get", f"/marketing/v3/emails/{quote(email, safe='')}", f"read email {email}"
            )
            if err and (resp is None or resp.status_code != 404):
                return found, err
            if not err:
                found[email] = str(body_of(resp).get("name") or "")
        return found, ""

    async def _names(self, client: httpx.AsyncClient, flows: Iterable[Flow]) -> tuple[Names, list[str]]:
        """The names of what *flows* refer to, and why some are missing."""
        activity = self._activity
        flows = list(flows)
        ids: dict[str, dict[str, None]] = {}
        values: dict[str, list[dict[str, str]]] = {}
        for ref in (r for flow in flows for r in references(flow)):
            if ref.kind == "property" and ref.object_type:
                values.setdefault(api_object_type(ref.object_type), []).append({ref.id: ref.value})
            elif ref.kind not in ("value", "webhook", "custom code", "property"):
                ids.setdefault(ref.kind, {})[ref.id] = None
        notes: list[str] = []
        known: dict[tuple[str, str], str] = {}

        def keep(kind: str, found: Mapping[str, str], err: str | None) -> None:
            known.update({(kind, i): name for i, name in found.items() if name})
            if err:
                notes.append(f"{kind} names not read ({' '.join(err.split())[:200]})")

        for object_type, records in values.items():
            names = [name for record in records for name in record]
            await activity.property_definitions(client, object_type, names)
            await activity.prepare_labels(client, object_type, records, names)
            note = activity.labels_note(object_type)
            if note:
                notes.append(note.removeprefix("Note: "))
        if "form" in ids:
            forms, err = await activity.forms(client)
            keep("form", {str(f["id"]): str(f.get("name") or "") for f in forms}, err)
        if "list" in ids:
            keep("list", *await self._list_names(client, list(ids["list"])))
        if "email" in ids:
            keep("email", *await self._email_names(client, list(ids["email"])))
        if "workflow" in ids:
            others, err = await self._batch(client, [i for i in ids["workflow"] if i.isdigit()])
            keep("workflow", {str(f.get("id")): str(f.get("name") or "") for f in others}, err)
        if ids.keys() & {"owner", "user", "team"}:
            owners = await activity.owners(client)
            keep("owner", {i: activity.owner_label(i) for i in owners}, None)
            keep("user", {str(o.get("userId")): activity.owner_label(i) for i, o in owners.items()}, None)
            keep("team", {t: name for i in owners for t, name, _ in activity.owner_teams(i)}, None)
        types = {str(a.get("actionTypeId")) for f in flows for a in f.get("actions") or [] if isinstance(a, Mapping)}
        if types - set(ACTION_NAMES) - {"None"}:
            catalog, err = await self._action_types(client)
            keep("action type", {str(t.get("actionTypeId")): str(t.get("actionName") or "") for t in catalog}, err)
        return (
            Names(
                known=known,
                property_label=lambda t, n: activity.property_label(api_object_type(t), n) if t else n,
                value_label=lambda t, n, raw: activity.shown(api_object_type(t), n, raw) if t else raw,
            ),
            list(dict.fromkeys(notes)),
        )

    async def _described(self, client: httpx.AsyncClient, flow: Flow) -> str:
        names, notes = await self._names(client, [flow])
        text = describe_flow(flow, names)
        return text + (f"\nNote: {'; '.join(notes)}. Ids are shown instead." if notes else "")

    # ── Reads ───────────────────────────────────────────────────────────

    async def list_hubspot_workflows(
        self, query: str = "", status: str = "", object_type: str = "", uses_item: str = "", limit: int = 100
    ) -> ToolResult:
        """The account's workflows, filtered; with *uses_item*, those whose definition names it."""
        wanted = str(status or "").strip().lower()
        if wanted not in ("", "on", "off"):
            return refuse("Error: status is 'on', 'off' or empty.")
        text, used = str(query or "").strip().lower(), str(uses_item or "").strip()
        type_id = object_type_id(object_type)
        async with egress_client(timeout=60) as client:
            flows, partial, err = await self._all(client)
            if err:
                return refuse(err)
            flows = [
                f
                for f in flows
                if (not text or text in str(f.get("name") or "").lower() or text == str(f.get("id")))
                and (not wanted or bool(f.get("isEnabled")) == (wanted == "on"))
                and (not type_id or str(f.get("objectTypeId")) == type_id)
            ]
            places: dict[str, list[str]] = {}
            unread = 0
            if used:
                read, err = await self._batch(client, [str(f.get("id")) for f in flows])
                if err:
                    return refuse(err)
                unread = len(flows) - len(read)
                places = {str(f.get("id")): found for f in read if (found := uses(f, flow_id_of(used) or used))}
                flows = [f for f in flows if str(f.get("id")) in places]
        shown = flows[: max(1, int(limit or 100))]
        head = f"{len(flows)} workflow(s)" + (f" using '{used}'" if used else "")
        lines = [head + (f", the first {len(shown)} shown:" if len(shown) < len(flows) else ":" if flows else ".")]
        for flow in shown:
            lines.append(_listing_line(flow))
            lines.extend(f"    {place}" for place in places.get(str(flow.get("id")), []))
        if unread:
            lines.append(f"{unread} workflow(s) could not be read, so they were not searched.")
        if partial:
            lines.append(f"Only the first {_LIST_MAX_PAGES * _LIST_PAGE} workflows of the account were read.")
        lines.append(_INCOMPLETE)
        fields = ("id", "name", "isEnabled", "objectTypeId", "revisionId", "createdAt", "updatedAt")
        structured = [{k: f.get(k) for k in fields} for f in shown]
        return ToolResult(tool_call_id="", content="\n".join(lines), structured=structured)

    async def get_hubspot_workflow(self, workflow_ids: Any, definition: bool = False) -> ToolResult:
        """Workflows in words, or their exact definitions."""
        asked = split_ids(workflow_ids)
        ids = [flow_id_of(i) for i in asked]
        if not ids or not all(ids):
            return refuse("Error: pass workflow_ids: workflow ids or HubSpot editor links, comma-separated.")
        if len(ids) > _READ_MAX:
            return refuse(f"Error: at most {_READ_MAX} workflows per call.")
        flows: list[Flow] = []
        errors: list[str] = []
        async with egress_client(timeout=60) as client:
            for flow_id in dict.fromkeys(ids):
                flow, err = await self._read(client, flow_id)
                flows.extend([flow] if flow else [])
                errors.extend([err] if err else [])
            if not flows:
                return refuse("\n".join(errors))
            masked = [mask_flow(f) for f in flows]
            exact = json.dumps(masked[0] if len(masked) == 1 else masked, ensure_ascii=False, indent=2)
            hidden = any(m != f for m, f in zip(masked, flows, strict=True))
            if workspace_ingest_requested():
                name = f"hubspot-workflow-{'-'.join(str(f['id']) for f in flows)}.json"
                return await deliver_file(
                    data=exact.encode(),
                    filename=name,
                    content_type="application/json",
                    source="HubSpot",
                    persist_file_fn=self._persist,
                    notes=[
                        *(["Credentials written in it are replaced by ***."] if hidden else []),
                        *(f"Workflow {f['id']}. {line}" for f in flows for line in _team_email_note(f, written=False)),
                        *errors,
                    ],
                )
            texts = [exact] if definition else [await self._described(client, flow) for flow in flows]
        if hidden:
            texts.append("Credentials written in the definition are shown as ***; an edit leaves them as they are.")
        texts += [f"Workflow {f['id']}. {line}" for f in flows for line in _team_email_note(f, written=False)]
        return ToolResult(tool_call_id="", content="\n\n".join([*texts, *errors]))

    async def list_hubspot_workflow_action_types(
        self, query: str = "", object_type: str = "", limit: int = 50
    ) -> ToolResult:
        """The action types HubSpot offers, with their input fields when few match."""
        text, type_id = str(query or "").strip().lower(), object_type_id(object_type)
        async with egress_client(timeout=60) as client:
            catalog, err = await self._action_types(client, type_id)
        listed = {str(t.get("actionTypeId")) for t in catalog}
        rows = [
            *catalog,
            *({"actionTypeId": i, "actionName": name} for i, name in ACTION_NAMES.items() if i not in listed),
        ]
        found = [
            t
            for t in rows
            if not text or text == str(t.get("actionTypeId")) or text in str(t.get("actionName") or "").lower()
        ]
        shown = found[: max(1, int(limit or 50))]
        detailed = len(found) <= _MIN_CATALOG_DETAIL
        lines = [
            f"{len(found)} action type(s)" + (f", the first {len(shown)} shown:" if len(shown) < len(found) else ":")
        ]
        for item in shown:
            lines.append(f"- {item.get('actionTypeId')} {item.get('actionName') or '(no name)'}")
            if detailed:
                lines.extend(self._input_lines(item))
        if not detailed:
            lines.append("Narrow the query to 10 or fewer to see their input fields.")
        lines.append(_DEFINITION_HELP)
        if err:
            lines.append(
                f"HubSpot's own list could not be read, so only its documented built-in actions are here. {err}"
            )
        return ToolResult(tool_call_id="", content="\n".join(lines))

    @staticmethod
    def _input_lines(item: Mapping[str, Any]) -> list[str]:
        if "inputFieldDefinitions" not in item:
            example = FIELD_EXAMPLES.get(str(item.get("actionTypeId")))
            if example:
                return [f"    fields, as HubSpot documents them: {example}"]
            return ["    HubSpot does not list its fields: read a workflow that uses it, with definition=true"]
        lines = []
        for entry in rows_of(item, "inputFieldDefinitions"):
            need = "required" if entry.get("isRequired") else "optional"
            label = entry.get("label")
            line = f"    {entry.get('name')} ({entry.get('type')}, {need})" + (f": {label}" if label else "")
            options = [f"{o.get('value')} ({o.get('label')})" for o in rows_of(entry, "options")]
            if options:
                more = f", and {len(options) - 30} more" if len(options) > 30 else ""
                line += f" | values: {', '.join(options[:30])}{more}"
            elif entry.get("fieldDefinitionType") == "EXTERNAL_ENUM":
                line += " | values come from HubSpot's editor"
            lines.append(line)
        return lines or ["    no input fields"]

    async def get_hubspot_workflow_performance(
        self, workflow_id: str, date_from: str = "", date_to: str = "", period: str = "day"
    ) -> ToolResult:
        """How many records a workflow enrolled, per day, week or month."""
        flow_id = flow_id_of(workflow_id)
        bucket = str(period or "day").strip().upper()
        if not flow_id:
            return refuse(_NO_ID)
        if bucket not in ("DAY", "WEEK", "MONTH"):
            return refuse("Error: period is day, week or month.")
        end = parse_time_bound(date_to, end=True) if date_to else datetime.now(UTC)
        start = parse_time_bound(date_from) if date_from else (end and end - timedelta(days=_PERFORMANCE_DAYS))
        if start is None or end is None or start > end:
            return refuse("Error: date_from and date_to are dates (2026-01-31), the first before the second.")
        params = {"start": str(epoch_ms(start)), "end": str(epoch_ms(end)), "bucketType": bucket}
        async with egress_client(timeout=60) as client:
            resp, err = await self._call(
                client, "get", f"{_FLOWS}/performance/{flow_id}", f"read figures of workflow {flow_id}", params=params
            )
        if err:
            return refuse(self._explain(resp, err, flow_id))
        periods: dict[str, list[str]] = {}
        for row in rows_of(body_of(resp)):
            series = str(row.get("series") or "").replace("_", " ").lower()
            periods.setdefault(str(row.get("bucket")), []).append(f"{series} {row.get('frequency')}")
        span = f"{start:%Y-%m-%d} to {end:%Y-%m-%d}"
        lines = [f"Workflow {flow_id}, records per {bucket.lower()}, {span}:"]
        lines += [f"- {name}: {', '.join(found)}" for name, found in sorted(periods.items())] or ["- no activity"]
        return ToolResult(tool_call_id="", content="\n".join(lines))

    # ── Writes ──────────────────────────────────────────────────────────

    async def _keep(self, flow: Flow) -> tuple[FileRef | None, str, str]:
        """Keep *flow* as it is as a file: the file, the line that names it, and an error."""
        name = f"hubspot-workflow-{flow.get('id')}-revision-{flow.get('revisionId')}.json"
        ref, line, err = await keep_definition(self._persist, flow, name)
        if ref is not None:
            line += " create_hubspot_workflow with definition_file_id makes a workflow from it."
            if hidden_values(flow):
                line += " The file holds the credentials written in the workflow: do not share it."
        return ref, line, err

    async def _put(self, client: httpx.AsyncClient, before: Flow, changed: Flow) -> tuple[Flow, str]:
        """Write *changed* over the revision *before* was read at, and read it back."""
        flow_id, revision = str(before["id"]), before.get("revisionId")
        body = update_body(changed, revision)
        resp, err = await self._call(client, "put", f"{_FLOWS}/{flow_id}", f"update workflow {flow_id}", json=body)
        if err:
            return {}, await self._write_failure(client, resp, err, before, changed)
        after, err = await self._read(client, flow_id)
        if err:
            unread = f"HubSpot accepted the change to workflow {flow_id}, but it could not be read back: {err}"
            return {}, "\n".join([unread, *_team_email_note(changed, written=True)])
        return after, ""

    async def _write_failure(
        self, client: httpx.AsyncClient, resp: httpx.Response | None, err: str, before: Flow, changed: Flow
    ) -> str:
        flow_id = str(before["id"])
        if resp is None or resp.status_code >= 500:
            unknown = (
                f"{self._explain(resp, err, flow_id)} Whether the change was applied is unknown: read workflow "
                f"{flow_id} (it was at revision {before.get('revisionId')}) before trying again."
            )
            return "\n".join([unknown, *_team_email_note(changed, written=True)])
        now, _ = await self._read(client, flow_id) if resp.status_code in (400, 409, 412) else ({}, "")
        if now and str(now.get("revisionId")) != str(before.get("revisionId")):
            return _moved(flow_id, before.get("revisionId"), now.get("revisionId"))
        text = _without_hidden(self._explain(resp, err, flow_id, "workflows.write"), changed)
        return f"{text} Nothing was changed.{self._hint(resp, changed)}"

    @staticmethod
    def _hint(resp: httpx.Response | None, flow: Flow) -> str:
        """What is known to cause a refusal HubSpot leaves without a field."""
        if resp is None or resp.status_code != 400 or rows_of(body_of(resp), "errors"):
            return ""
        found = connection_warnings(flow)
        if found:
            return f" Likely cause: {'; '.join(found)}."
        return (
            " When HubSpot names no field, check first that each dropdown value is the option's internal value, not "
            "its label (list_hubspot_properties gives both)."
        )

    async def _start_edit(
        self, client: httpx.AsyncClient, workflow: Any, revision_id: Any
    ) -> tuple[Flow, ToolResult | None]:
        flow_id = flow_id_of(workflow)
        if not flow_id:
            return {}, refuse(_NO_ID)
        flow, err = await self._read(client, flow_id)
        if err:
            return {}, refuse(err)
        expected = str(revision_id or "").strip()
        if expected and expected != str(flow.get("revisionId")):
            return {}, refuse(_moved(flow_id, expected, flow.get("revisionId")))
        return flow, None

    async def update_hubspot_workflow(
        self, workflow_id: str, operations: Any, revision_id: str = "", preview: bool = False
    ) -> ToolResult:
        """Apply *operations* to a workflow and answer with what changed."""
        async with egress_client(timeout=60) as client:
            before, refused = await self._start_edit(client, workflow_id, revision_id)
            if refused:
                return refused
            try:
                changes = given(operations, list, "operations")
                changed = apply_operations(before, changes)
                moving = "" if preview or str(revision_id or "").strip() else position_needing_revision(changes)
                if moving:
                    raise DefinitionChangeError(
                        f"'{moving}' names a trigger by its position, which another revision can give to another "
                        "trigger: pass revision_id, the revision the position was read at"
                    )
                refuse_hidden(before, changed)
                refuse_uncovered(before, changed)
            except DefinitionChangeError as exc:
                return refuse(f"Error: {_without_hidden(str(exc), before)}. Nothing was changed.")
            title = f"workflow {before['id']} '{changed.get('name') or ''}'"
            asked = changes_text(before, changed)
            if not asked:
                return ToolResult(tool_call_id="", content=f"Nothing to change: {title} is already so.")
            live = " It is ON: the change applies to it at once." if before.get("isEnabled") else ""
            if preview:
                lines = [f"Preview of {title}, revision {before.get('revisionId')}. Nothing was written.{live}", *asked]
                lines += _team_email_note(changed, written=True)
                lines.append(f"To apply it, send the same operations with revision_id {before.get('revisionId')}.")
                return ToolResult(tool_call_id="", content="\n".join(lines))
            ref, kept, err = await self._keep(before)
            if err or ref is None:
                return refuse(err)
            after, err = await self._put(client, before, changed)
        if err:
            return refuse_kept(err, kept, ref)
        lines = [
            f"Updated {title}: revision {before.get('revisionId')} -> {after.get('revisionId')}.{live}",
            "What changed, read back from HubSpot:",
            *(changes_text(before, after) or ["- nothing: HubSpot kept the workflow as it was"]),
        ]
        other = changes_text(_without_sources(changed), _without_sources(after))
        if other:
            lines += ["HubSpot stored this differently from what was asked:", *other]
        lines += _team_email_note(after, written=True)
        return ToolResult(tool_call_id="", content="\n".join([*lines, kept]), files=[ref])

    async def set_hubspot_workflow_status(self, workflow_id: str, enabled: bool, revision_id: str = "") -> ToolResult:
        """Switch a workflow on or off."""
        state = "on" if enabled else "off"
        async with egress_client(timeout=60) as client:
            before, refused = await self._start_edit(client, workflow_id, revision_id)
            if refused:
                return refused
            title = f"workflow {before['id']} '{before.get('name') or ''}'"
            if bool(before.get("isEnabled")) == bool(enabled):
                return ToolResult(tool_call_id="", content=f"{title} is already {state}: nothing was written.")
            ref, kept, err = await self._keep(before)
            if err or ref is None:
                return refuse(err)
            after, err = await self._put(client, before, {**before, "isEnabled": bool(enabled)})
        if err:
            return refuse_kept(err, kept, ref)
        if bool(after.get("isEnabled")) != bool(enabled):
            still = f"Error: HubSpot accepted the request, but {title} is still {'off' if enabled else 'on'}."
            return refuse_kept("\n".join([still, *_team_email_note(after, written=True)]), kept, ref)
        lines = [
            f"Switched {title} {state}, revision {before.get('revisionId')} -> {after.get('revisionId')}.",
            *_team_email_note(after, written=True),
            kept,
        ]
        return ToolResult(tool_call_id="", content="\n".join(lines), files=[ref])

    async def delete_hubspot_workflow(self, workflow_id: str, revision_id: str = "") -> ToolResult:
        """Delete a workflow, its definition kept first."""
        async with egress_client(timeout=60) as client:
            before, refused = await self._start_edit(client, workflow_id, revision_id)
            if refused:
                return refused
            flow_id = str(before["id"])
            ref, kept, err = await self._keep(before)
            if err or ref is None:
                return refuse(err)
            resp, refusal = await self._call(client, "delete", f"{_FLOWS}/{flow_id}", f"delete workflow {flow_id}")
            if refusal:
                unknown = resp is None or resp.status_code >= 500
                end = "Whether it was deleted is unknown: read it again." if unknown else "It was not deleted."
                why = self._explain(resp, refusal, flow_id, "workflows.delete")
                return refuse_kept(f"{why} {end}", kept, ref)
            resp, _ = await self._call(
                client, "get", f"{_FLOWS}/{flow_id}", f"check workflow {flow_id}", expected_statuses={404}
            )
        gone = resp is not None and resp.status_code == 404
        check = "HubSpot no longer has it." if gone else "HubSpot accepted the deletion; it could not be confirmed yet."
        text = f"Deleted workflow {flow_id} '{before.get('name') or ''}'. {check} HubSpot cannot restore it.\n{kept}"
        return ToolResult(tool_call_id="", content=text, files=[ref])

    async def _base(
        self,
        client: httpx.AsyncClient,
        copy_from: str,
        definition: Any,
        definition_file_id: str,
        file_context: FileContext | None,
    ) -> Flow:
        """The definition a new workflow starts from."""
        if sum(1 for base in (copy_from, definition, definition_file_id) if base) > 1:
            raise DefinitionChangeError("pass only one of copy_from, definition and definition_file_id")
        if copy_from:
            flow_id = flow_id_of(copy_from)
            source, err = await self._read(client, flow_id) if flow_id else ({}, _NO_ID)
            if err:
                raise DefinitionChangeError(err.removeprefix("Error: ").rstrip("."))
            return source
        if definition_file_id:
            definition = await definition_from_file(file_context, definition_file_id, "workflow")
        return given(definition, dict, "definition") or {}

    async def create_hubspot_workflow(
        self,
        name: str = "",
        object_type: str = "",
        copy_from: str = "",
        definition: Any = None,
        definition_file_id: str = "",
        operations: Any = None,
        enabled: bool = False,
        preview: bool = False,
        file_context: FileContext | None = None,
    ) -> ToolResult:
        """Create a workflow from nothing, a definition, a kept file or an existing workflow."""
        type_id = object_type_id(object_type)
        async with egress_client(timeout=60) as client:
            try:
                base = await self._base(client, copy_from, definition, definition_file_id, file_context)
                named = str(name or "").strip() or (f"Copy of {base.get('name')}" if copy_from else "")
                if not named and not base.get("name"):
                    raise DefinitionChangeError("pass name")
                if type_id and base.get("objectTypeId") and type_id != str(base["objectTypeId"]):
                    raise DefinitionChangeError(
                        f"the definition is for {object_name(base['objectTypeId'])}: it cannot become one for "
                        f"{object_name(type_id)}"
                    )
                flow = new_flow(base, name=named, object_type_id=type_id, enabled=bool(enabled))
                changes = given(operations, list, "operations")
                if changes:
                    flow = apply_operations(flow, changes)
                refuse_new([], flow_problems(flow))
                refuse_hidden({}, flow)
                refuse_uncovered(base, flow)
            except DefinitionChangeError as exc:
                return refuse(f"Error: {exc}. Nothing was created.")
            state = "switched ON" if enabled else "switched off"
            if preview:
                lines = [f"Preview, {state}. Nothing was created.", await self._described(client, flow)]
                return ToolResult(tool_call_id="", content="\n".join([*lines, *_team_email_note(flow, written=True)]))
            resp, err = await self._call(client, "post", _FLOWS, "create a workflow", json=flow)
            if err:
                unknown = resp is None or resp.status_code >= 500
                end = (
                    " Whether it was created is unknown: list_hubspot_workflows tells."
                    if unknown
                    else f" Nothing was created.{self._hint(resp, flow)}"
                )
                return refuse(_without_hidden(self._explain(resp, err, scope="workflows.write"), flow) + end)
            created = body_of(resp)
            stored, err = await self._read(client, str(created.get("id") or ""))
            text = f"Created workflow {created.get('id')}, {state}.\n"
            if err:
                text += f"It could not be read back: {err}"
            else:
                text += await self._described(client, stored)
        return ToolResult(tool_call_id="", content="\n".join([text, *_team_email_note(stored or flow, written=True)]))

    async def set_hubspot_workflow_enrollment(self, workflow_id: str, email: str, enrolled: bool) -> ToolResult:
        """Enrol a contact in a workflow, or remove it."""
        address = str(email or "").strip()
        if "@" not in address:
            return refuse("Error: pass email, the contact's email address.")
        async with egress_client(timeout=60) as client:
            flow, refused = await self._start_edit(client, workflow_id, "")
            if refused:
                return refused
            flow_id = str(flow["id"])
            if str(flow.get("objectTypeId")) != CONTACT_OBJECT_TYPE:
                return refuse(
                    f"Error: workflow {flow_id} is on {object_name(flow.get('objectTypeId'))}, and HubSpot's API "
                    "enrols contacts only. Such a record is enrolled in HubSpot, by hand or by meeting the trigger."
                )
            body = {"inputs": [{"type": "FLOW_ID", "flowId": flow_id}]}
            resp, err = await self._call(client, "post", _ID_MAPPINGS, f"read the legacy id of {flow_id}", json=body)
            if err:
                return refuse(self._explain(resp, err, flow_id))
            legacy = next((r.get("workflowId") for r in rows_of(body_of(resp)) if r.get("workflowId")), None)
            if legacy is None:
                return refuse(
                    f"Error: workflow {flow_id} has no legacy id, and HubSpot enrols contacts through that id only. "
                    "Enrol the contact in HubSpot, by hand or by meeting the trigger."
                )
            path = _ENROLMENTS.format(workflow=legacy, email=quote(address, safe=""))
            what = f"{'enrol' if enrolled else 'remove'} the contact {'in' if enrolled else 'from'} workflow {flow_id}"
            resp, err = await self._call(client, "post" if enrolled else "delete", path, what)
        if err:
            return refuse(self._explain(resp, err, scope="workflows.trigger"))
        done = "enrolled in" if enrolled else "removed from"
        off = " The workflow is off, so nothing runs until it is on." if enrolled and not flow.get("isEnabled") else ""
        text = f"HubSpot accepted the request: {address} {done} workflow {flow_id} '{flow.get('name') or ''}'.{off}"
        return ToolResult(tool_call_id="", content=text)

    def handlers(self) -> dict[str, Callable[..., Awaitable[Any]]]:
        return {
            "list_hubspot_workflows": self.list_hubspot_workflows,
            "get_hubspot_workflow": self.get_hubspot_workflow,
            "list_hubspot_workflow_action_types": self.list_hubspot_workflow_action_types,
            "get_hubspot_workflow_performance": self.get_hubspot_workflow_performance,
            "create_hubspot_workflow": self.create_hubspot_workflow,
            "update_hubspot_workflow": self.update_hubspot_workflow,
            "set_hubspot_workflow_status": self.set_hubspot_workflow_status,
            "delete_hubspot_workflow": self.delete_hubspot_workflow,
            "set_hubspot_workflow_enrollment": self.set_hubspot_workflow_enrollment,
        }


_NO_ID = "Error: pass workflow_id: a workflow id or its HubSpot editor link."


def _moved(flow_id: str, expected: Any, current: Any) -> str:
    return (
        f"Error: workflow {flow_id} changed in HubSpot: it is at revision {current}, not {expected}. Nothing was "
        "written. Read it again, then make the change on what it is now."
    )


def _without_sources(flow: Flow) -> Flow:
    """*flow* without the data sources, which HubSpot rebuilds from the actions at every write."""
    return {k: v for k, v in flow.items() if k not in ("dataSources", "crmObjectCreationStatus")}


# ── Definitions ─────────────────────────────────────────────────────────────

#: The fields of the built-in actions HubSpot's guide documents and its action type list leaves out.
FIELD_EXAMPLES = {
    "0-1": '{"delta": "3", "time_unit": "DAYS"}',
    "0-3": '{"task_type": "TODO", "subject": "Call", "body": "<p>...</p>", "priority": "NONE"}',
    "0-4": '{"content_id": "id of the email"}',
    "0-5": '{"property_name": "hs_lead_status", "value": {"staticValue": "IN_PROGRESS"}}',
    "0-14": (
        '{"object_type_id": "0-3", "properties": [{"targetProperty": "dealname", "value": {"type": "STATIC_VALUE", '
        '"staticValue": "New deal"}}]}'
    ),
    "0-35": '{"date": {"type": "OBJECT_PROPERTY", "propertyName": "closedate"}, "delta": "0", "time_unit": "DAYS"}',
    "0-63809083": '{"listId": "id of the list"}',
    "0-63863438": '{"listId": "id of the list"}',
}
_DEFINITION_HELP = (
    'An action is {"actionTypeId", "fields"}. Without an actionTypeId: {"type": "WEBHOOK", "method", "webhookUrl", '
    '"queryParams": []}, {"type": "LIST_BRANCH", "listBranches": [{"branchName", "filterBranch"}], '
    '"defaultBranchName"}, {"type": "STATIC_BRANCH", "inputValue": {"type": "OBJECT_PROPERTY", "propertyName"}, '
    '"staticBranches": [{"branchValue"}]}. A dropdown value is the option\'s internal value, never its label.'
)

_TEAM_EMAIL_HELP = (
    "An internal email to teams may come out limited to default team members, which the API does not show: check it in "
    "the HubSpot editor."
)

_ID = {"type": "string", "description": "Workflow id or HubSpot editor link"}
_REVISION = {"type": "string", "description": "Revision it must still be at (refused otherwise)", "default": ""}
_OPERATIONS: dict[str, Any] = {
    "type": "array",
    "description": (
        "Changes, applied in order. rename {name}; change_settings {set, unset}, e.g. enrollmentCriteria/shouldReEnroll, "
        "suppressionListIds, timeWindows (a trigger named by its position needs revision_id); add_action {action, "
        "after, branch}; change_action {action_id, set, unset}, "
        "e.g. set {'fields/delta': '5'}; replace_text {action_id, path, find, replace, all}: exact text inside a long "
        "value such as sourceCode, there once unless all; the hidden parts are never matched and stay; move_action "
        "{action_id, after, branch}; remove_action {action_id}; add_branch {action_id, definition, position}; "
        "change_branch {action_id, branch, set, unset}; move_branch {action_id, branch, position}; remove_branch "
        "{action_id, branch}; connect {action_id, branch, to}. What followed the place an action is added to, or an "
        "action removed, stays connected."
    ),
    "items": {
        "type": "object",
        "properties": {
            "op": {"type": "string", "enum": list(OPERATIONS)},
            "name": {"type": "string"},
            "action_id": {"type": "string"},
            "action": {"type": "object", "description": "New action, without id or connection"},
            "after": {"type": "string", "description": "Action id it follows, or start"},
            "branch": {"type": "string", "description": "Branch name, number from 1, or default"},
            "definition": {"type": "object", "description": "New branch, without connection"},
            "position": {"type": "integer"},
            "to": {"type": "string", "description": "Action id, empty to end there"},
            "set": {"type": "object", "description": "Path (keys and list positions from 0, joined by /) to value"},
            "unset": {"type": "array", "items": {"type": "string"}, "description": "Paths to remove"},
            "path": {"type": "string", "description": "replace_text: path of the text, e.g. sourceCode"},
            "find": {"type": "string"},
            "replace": {"type": "string"},
            "all": {"type": "boolean", "description": "Replace every occurrence"},
            "keep_branch": {"type": "string", "description": "remove_action of a branching one: branch that stays"},
            "rest_to": {"type": "string", "description": "add_action of a branching one: branch the rest goes to"},
            "remove_actions": {"type": "boolean", "description": "Also remove the actions left without a way in"},
        },
        "required": ["op"],
    },
}


def workflow_definitions(source: str) -> list[ToolDefinition]:
    """The workflow tools' definitions (``hubspot.build_tools`` adds their scopes)."""
    preview = {"type": "boolean", "description": "Show the result, write nothing", "default": False}
    return [
        tool(
            source,
            "list_hubspot_workflows",
            Effects.READ,
            "List HubSpot workflows (automation): name, id, on or off, object type, revision, dates. uses_item keeps "
            "those that use a property, form, list, email, webhook address or other workflow, and says where.",
            {
                "query": {"type": "string", "description": "Part of the name", "default": ""},
                "status": {"type": "string", "enum": ["", "on", "off"], "default": ""},
                "object_type": {"type": "string", "description": "e.g. contacts, deals or 2-123", "default": ""},
                "uses_item": {
                    "type": "string",
                    "description": "Property name, id of a form, list, email or workflow, or part of a webhook address",
                    "default": "",
                },
                "limit": {"type": "integer", "default": 100},
            },
            answers_data=True,
        ),
        tool(
            source,
            "get_hubspot_workflow",
            Effects.READ,
            "Read HubSpot workflows: what enrols a record, the settings, then every action in order with its branches, "
            "delays, property changes, webhooks and code. definition=true gives the exact JSON. Not in HubSpot's API: "
            "'Notify default team members only' of an internal email to teams.",
            {
                "workflow_ids": {
                    "type": "string",
                    "description": f"Workflow ids or HubSpot editor links, comma-separated (up to {_READ_MAX})",
                },
                "definition": {"type": "boolean", "default": False},
            },
            ["workflow_ids"],
            workspace_ingest=True,
        ),
        tool(
            source,
            "list_hubspot_workflow_action_types",
            Effects.READ,
            "List the action types a HubSpot workflow can have, with their input fields when 10 or fewer match. Read it "
            "before adding an action.",
            {
                "query": {"type": "string", "description": "Part of the name, or an id", "default": ""},
                "object_type": {"type": "string", "description": "Only those offered for it", "default": ""},
                "limit": {"type": "integer", "default": 50},
            },
        ),
        tool(
            source,
            "get_hubspot_workflow_performance",
            Effects.READ,
            "How many records a HubSpot workflow enrolled per day, week or month (the last 30 days by default).",
            {
                "workflow_id": _ID,
                "date_from": {"type": "string", "description": "e.g. 2026-01-01", "default": ""},
                "date_to": {"type": "string", "default": ""},
                "period": {"type": "string", "enum": ["day", "week", "month"], "default": "day"},
            },
            ["workflow_id"],
        ),
        tool(
            source,
            "create_hubspot_workflow",
            Effects.ADDS,
            "Create a HubSpot workflow, switched off unless enabled: from nothing, a copy of one (copy_from), or a "
            "definition as get_hubspot_workflow gives it. operations (see update_hubspot_workflow) then change it. "
            + _TEAM_EMAIL_HELP,
            {
                "name": {"type": "string", "default": ""},
                "object_type": {"type": "string", "description": "What it enrols; contacts by default", "default": ""},
                "copy_from": {**_ID, "default": ""},
                "definition": {
                    "type": "object",
                    "description": "enrollmentCriteria, actions (run in order when they have no actionId), settings",
                },
                "definition_file_id": {"type": "string", "description": "A definition kept as a file", "default": ""},
                "operations": {"type": "array", "items": {"type": "object"}},
                "enabled": {"type": "boolean", "default": False},
                "preview": preview,
            },
            workspace_files=("definition_file_id",),
        ),
        tool(
            source,
            "update_hubspot_workflow",
            Effects.CHANGES,
            "Change a HubSpot workflow by operations: name, trigger, filters, re-enrolment, actions, branches, or an "
            "exact text inside a value (replace_text). The rest stays as it is. The previous definition is kept as a "
            "file and the difference is returned. Preview first when the workflow is on. " + _TEAM_EMAIL_HELP,
            {"workflow_id": _ID, "operations": _OPERATIONS, "revision_id": _REVISION, "preview": preview},
            ["workflow_id", "operations"],
        ),
        tool(
            source,
            "set_hubspot_workflow_status",
            Effects.CHANGES,
            "Switch a HubSpot workflow on or off. " + _TEAM_EMAIL_HELP,
            {"workflow_id": _ID, "enabled": {"type": "boolean"}, "revision_id": _REVISION},
            ["workflow_id", "enabled"],
        ),
        tool(
            source,
            "delete_hubspot_workflow",
            Effects.DELETES,
            "Delete a HubSpot workflow. HubSpot cannot restore it; its definition is kept as a file first.",
            {"workflow_id": _ID, "revision_id": _REVISION},
            ["workflow_id"],
        ),
        tool(
            source,
            "set_hubspot_workflow_enrollment",
            Effects.CHANGES,
            "Enrol a contact in a HubSpot contact workflow, or remove it (enrolled=false). HubSpot's API enrols no "
            "other record type.",
            {
                "workflow_id": _ID,
                "email": {"type": "string", "description": "The contact's email"},
                "enrolled": {"type": "boolean"},
            },
            ["workflow_id", "email", "enrolled"],
        ),
    ]
