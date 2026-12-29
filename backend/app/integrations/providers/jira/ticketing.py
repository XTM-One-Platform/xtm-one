# SPDX-License-Identifier: Apache-2.0

"""Jira as a ticketing system of the CTEM cases: what it declares to the sync, and its adapter (#917, #6760).

The sync itself is ``services/ctem/ticketing/ticketing.py``, its contract ``services/ctem/ticketing/ticket_contract.py``.
Design: ``dev-docs/ctem-ticketing.md``.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar

from app.integrations.ticketing import CREATE_PERMISSION_CODE
from app.services.ctem.ticketing import ticket_ownership as ownership
from app.services.ctem.ticketing.ticket_contract import (
    SEVERITY_RANK,
    Connect,
    RemoteTicket,
    TargetCheck,
    TicketDraft,
    TicketingAdapter,
    TicketingError,
    TicketingProvider,
    is_refusal,
    map_status,
    sync_maps,
    unsent_priority_reason,
)

if TYPE_CHECKING:
    from app.services.ctem.ticketing.ticketing import SyncOutcome

logger = logging.getLogger(__name__)

#: Why no adapter could be built.
NO_SITE = "the Jira integration has no site or token"
#: A name is only sent when the project's priority scheme offers it (:meth:`JiraAdapter.resolve_priority`):
#: else the severity takes the scheme's priority of the same rank, never a name Jira refuses (#2894).
DEFAULT_PRIORITY = {"P1": "Highest", "P2": "High", "P3": "Medium"}
#: Status category keys (``statusCategory.key``) to a case ticket status.
STATUS_CATEGORIES = {"new": "open", "indeterminate": "in_progress", "done": "done"}
#: The fixes a settings save refuses on (``target_problem``, #2887): the target is
#: wrong, not the connection. A credential or a network failure never blocks a save.
TARGET_FIX_CODES = frozenset({"fix_ticketing_project", CREATE_PERMISSION_CODE})
#: #6608: the most pages of an issue's history read; a longer one proves nothing.
MAX_HISTORY_PAGES = 10
#: #6871: the most pages of 100 issues one search reads. A longer list fails the search, it is never cut.
MAX_SEARCH_PAGES = 100
_ISSUE_KEY = re.compile(r"(?:^|/browse/|selectedIssue=)([A-Z][A-Z0-9_]+-\d+)(?:$|[/?#&])")


def jira_failure(status: int | None, message: str) -> TicketingError:
    """The typed failure of a Jira call (#2887): a missing project, a missing permission, or the connection.

    404, and a 400 that names the project ("valid project is required", "project ...
    doesn't exist"), mean the project (or the issue in it) cannot be read; 403 a
    permission the integration's account lacks; 401, a transport failure and any
    other answer keep ``reconnect_jira``.
    """
    text = message or "Jira did not answer"
    refused = is_refusal(status)
    if status == 404 or (status == 400 and "project" in text.lower()):
        return TicketingError(
            text,
            fix="fix the ticketing project in Settings: it does not exist or cannot be read",
            fix_code="fix_ticketing_project",
            refused=refused,
        )
    if status == 403:
        return TicketingError(
            text,
            fix="grant the Jira integration's account the permission to create issues in the ticketing project",
            fix_code=CREATE_PERMISSION_CODE,
            refused=refused,
        )
    return TicketingError(text, fix="reconnect the Jira integration", fix_code="reconnect_jira", refused=refused)


def issue_status(
    name: str,
    *,
    status_map: Mapping[str, str] | None = None,
    category: str = "",
    resolution: str = "",
    resolution_map: Mapping[str, str] | None = None,
) -> str:
    """The case ticket status of a Jira status *name*, read with its ``statusCategory`` key (:func:`map_status`)."""
    return map_status(
        name,
        status_map=status_map,
        category=category,
        categories=STATUS_CATEGORIES,
        resolution=resolution,
        resolution_map=resolution_map,
    )


def _jira_field_errors(resp: Any) -> dict[str, str]:
    """The fields a Jira 400 refused (``errors`` of its body), ``{}`` for any other failure."""
    if resp is None or getattr(resp, "status_code", 0) != 400:
        return {}
    try:
        body = resp.json()
    except ValueError:
        return {}
    errors = body.get("errors") if isinstance(body, dict) else None
    return {str(k): str(v) for k, v in errors.items()} if isinstance(errors, dict) else {}


def _field_id(row: dict[str, Any]) -> str:
    """The id of a create-metadata field row (``fieldId`` on the paged API, ``key`` on older answers)."""
    return str(row.get("fieldId") or row.get("key") or "")


def _option_names(row: dict[str, Any] | None) -> list[str] | None:
    """The values an option field offers (``value`` or ``name`` of ``allowedValues``), ``None`` for a free field."""
    if not row or not row.get("allowedValues"):
        return None
    names = [str(v.get("value") or v.get("name") or "") for v in row.get("allowedValues") or [] if isinstance(v, dict)]
    return [name for name in names if name]


def _field_value(row: dict[str, Any] | None, value: str) -> Any:
    """*value* in the shape the Jira field *row* takes (#4483): an option, a list of one, a number, or text."""
    schema = (row or {}).get("schema") or {}
    offered = _option_names(row)
    if offered is not None:
        # The project's own spelling of the value (the save checked it case-insensitively).
        option = {"value": next((name for name in offered if name.casefold() == value.casefold()), value)}
        return [option] if schema.get("type") == "array" else option
    if schema.get("type") == "number":
        try:
            return float(value) if "." in value else int(value)
        except ValueError:
            return value
    return value


def _as_text(value: Any) -> str:
    """A Jira field value as one text (#6865), the same for the shape sent and the shape read: ``""`` when empty."""
    if isinstance(value, dict):
        if value.get("type") == "doc":
            from app.integrations.providers.jira._common import body_text

            return body_text(value)
        named = _as_text(value.get("value") or value.get("name"))
        child = _as_text(value.get("child"))
        return f"{named} > {child}" if child else named
    if isinstance(value, list):
        return ", ".join(sorted(text for item in value if (text := _as_text(item))))
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return "" if value is None else str(value).strip()


#: The Jira name of the fields the case fills whose name in the sync is another (#6865).
_JIRA_NAMES = {"due_date": "duedate"}
_SYNC_NAMES = {name: ours for ours, name in _JIRA_NAMES.items()}


class JiraAdapter:
    """Jira Cloud on the provider's REST v3 helpers (``integrations/providers/jira/_common.py``)."""

    provider: ClassVar[str] = "jira"
    #: #5645: why the last :meth:`resolve_priority` sent no priority, ``""`` when it sent one.
    priority_unsent: str = ""

    def __init__(
        self,
        base: str,
        headers: dict[str, str],
        project: str,
        *,
        status_map: dict[str, str] | None = None,
        site_url: str = "",
        resolution_map: dict[str, str] | None = None,
    ):
        #: The REST base: the OAuth API gateway ``https://api.atlassian.com/ex/jira/<cloud_id>``.
        self.base = base
        #: The Jira resolution name to a case ticket status (``TicketingSync.resolution_map``, #4935).
        self.resolution_map = resolution_map or {}
        #: The site a person opens (``https://<site>.atlassian.net``, #3924); ``""`` when unknown.
        self.site_url = site_url
        self.headers = headers
        self.project = project
        self.status_map = status_map or {}
        #: The create-screen fields of the project, per issue type, read once per
        #: adapter (one sync pass); ``None`` when the metadata could not be read.
        self._create_fields: dict[str, list[dict[str, Any]] | None] = {}

    def _browse(self, key: str) -> str:
        """The ticket link a person opens, on the site (#3924), never the API gateway; ``""`` without a site."""
        from app.integrations.providers.jira._common import browse_url

        return browse_url(self.site_url, key)

    async def _call(self, method: str, path: str, action: str, **kwargs: Any) -> Any:
        from app.integrations.providers.jira._common import api3, jira_request

        # Every status comes back with its response (main #2894): a 400 on a field reads as that field,
        # a missing project or permission as its target fix (#2887), anything else as the connection.
        resp, err = await jira_request(
            method, f"{api3(self.base)}/{path}", action, headers=self.headers, expected_statuses=set(), **kwargs
        )
        if err or resp is None or not resp.is_success:
            refused = _jira_field_errors(resp)
            fields = {name: text for name, text in refused.items() if name != "project"}
            if fields:
                names = ", ".join(sorted(fields))
                raise TicketingError(
                    err or f"Jira refused {action}: {names}",
                    fix=f"fix the Jira field {names} in the ticketing sync settings",
                    fix_code="fix_ticketing_field",
                    fields=sorted(fields),
                    refused=True,
                )
            message = err or f"Jira did not answer to {action}"
            if "project" in refused:
                message = f"{message}: project: {refused['project']}"
            raise jira_failure(resp.status_code if resp is not None else None, message)
        return resp.json() if resp.content else {}

    async def check_target(self) -> TargetCheck:
        """The project exists and the account holds BROWSE_PROJECTS and CREATE_ISSUES in it (#2887)."""
        from urllib.parse import quote

        if not self.project:
            return TargetCheck(ok=True)
        try:
            await self._call("get", f"project/{quote(self.project, safe='')}", f"read the project {self.project}")
            data = await self._call(
                "get",
                "mypermissions",
                f"read the permissions on {self.project}",
                params={"projectKey": self.project, "permissions": "BROWSE_PROJECTS,CREATE_ISSUES"},
            )
        except TicketingError as exc:
            if exc.fix_code in TARGET_FIX_CODES:
                return TargetCheck(ok=False, problem=str(exc), fix_code=exc.fix_code)
            return TargetCheck(ok=None, problem=str(exc), fix_code=exc.fix_code)
        held = (data or {}).get("permissions") or {}
        missing = [
            name for name in ("BROWSE_PROJECTS", "CREATE_ISSUES") if not (held.get(name) or {}).get("havePermission")
        ]
        if missing:
            return TargetCheck(
                ok=False,
                problem=f"the Jira integration's account lacks {', '.join(missing)} on the project {self.project}",
                fix_code=CREATE_PERMISSION_CODE,
            )
        return TargetCheck(ok=True)

    async def create_fields(self, issue_type: str) -> list[dict[str, Any]] | None:
        """The fields of the project's create screen for *issue_type* (create metadata), read once.

        ``[]`` when the issue type is not offered, ``None`` when the metadata cannot be read.
        """
        name = issue_type or "Task"
        if name in self._create_fields:
            return self._create_fields[name]
        found: list[dict[str, Any]] | None = None
        try:
            types = await self._call(
                "get",
                f"issue/createmeta/{self.project}/issuetypes",
                f"read the issue types of {self.project}",
                params={"maxResults": 200},
            )
            type_id = next(
                (
                    str(row.get("id"))
                    for row in (types.get("issueTypes") or types.get("values") or [])
                    if str(row.get("name") or "").casefold() == name.casefold()
                ),
                "",
            )
            if type_id:
                meta = await self._call(
                    "get",
                    f"issue/createmeta/{self.project}/issuetypes/{type_id}",
                    f"read the fields of {name} in {self.project}",
                    params={"maxResults": 200},
                )
                found = [
                    row
                    for row in meta.get("fields") or meta.get("results") or meta.get("values") or []
                    if isinstance(row, dict)
                ]
            else:
                found = []
        except TicketingError as exc:
            logger.warning("Jira create metadata of %s not read: %s", self.project, exc)
        self._create_fields[name] = found
        return found

    async def allowed_priorities(self, issue_type: str) -> list[str] | None:
        """The priority names the project accepts on *issue_type*, highest first.

        Read from the create metadata of the project; ``[]`` when the create
        screen has no priority field, ``None`` when the metadata cannot be read.
        """
        rows = await self.create_fields(issue_type)
        if rows is None:
            return None
        for row in rows:
            if _field_id(row) == "priority":
                return [str(v.get("name")) for v in row.get("allowedValues") or [] if v.get("name")]
        return []

    async def field_options(self, issue_type: str, field_ids: Sequence[str] = ()) -> dict[str, Any] | None:
        """The custom fields of the create screen with their offered values (#4483), ``None`` when not read.

        ``{field id: {name, values}}``; ``values`` is ``None`` for a free field (text, number).
        *field_ids* narrows the answer to those fields (a missing one is absent).
        """
        rows = await self.create_fields(issue_type)
        if rows is None:
            return None
        wanted = set(field_ids)
        answer: dict[str, Any] = {}
        for row in rows:
            field_id = _field_id(row)
            if not field_id.startswith("customfield_") or (wanted and field_id not in wanted):
                continue
            values = _option_names(row)
            answer[field_id] = {"name": str(row.get("name") or field_id), "values": values}
        return answer

    async def _mapped_fields(self, draft: TicketDraft) -> dict[str, Any]:
        """The ``field_map`` values of *draft* in the shape each field takes (#4483).

        An option field takes ``{"value": ...}`` (a list of it for a multi-select), a number
        field a number, any other field the text. A field the screen does not carry is still
        sent as text: Jira's refusal names it and the create is retried without it.
        """
        if not draft.fields:
            return {}
        rows = await self.create_fields(draft.record_type) or []
        by_id = {_field_id(row): row for row in rows}
        sent: dict[str, Any] = {}
        for field_id, value in draft.fields:
            sent[field_id] = _field_value(by_id.get(field_id), value)
        return sent

    async def _write(
        self, action: str, send: Any, fields: dict[str, Any], optional: set[str]
    ) -> tuple[Any, tuple[str, ...]]:
        """Send *fields*; a refusal naming only *optional* fields is retried once without them (#4483)."""
        try:
            return await send(fields), ()
        except TicketingError as exc:
            refused = set(exc.fields) & optional
            if exc.fix_code != "fix_ticketing_field" or not refused or set(exc.fields) - optional:
                raise
            logger.warning(
                "CTEM ticket in %s: Jira refused %s on %s, written without", self.project, sorted(refused), action
            )
            kept = {name: value for name, value in fields.items() if name not in refused}
            return await send(kept), tuple(sorted(refused))

    async def resolve_priority(self, draft: TicketDraft) -> str:
        """The priority to send for *draft*: a name the project offers, or ``""`` (none sent).

        The mapped name when the scheme offers it; else the scheme's priority of the
        severity's rank (P1 the highest, P2 the next, P3 the next); nothing when the
        scheme cannot be read or has no priority field (#2894). #5645: when nothing is sent, the reason
        is kept on :attr:`priority_unsent` for the tool's answer, never a bare success.
        """
        self.priority_unsent = ""
        if not draft.priority:
            self.priority_unsent = unsent_priority_reason(draft)
            return ""
        allowed = await self.allowed_priorities(draft.record_type)
        if not allowed:
            scheme = "could not be read" if allowed is None else "has no priority field"
            logger.warning(
                "CTEM ticket in %s sent without a priority: the project's priority scheme %s", self.project, scheme
            )
            self.priority_unsent = f"the priority scheme of {self.project} {scheme}"
            return ""
        for name in allowed:
            if name.casefold() == draft.priority.casefold():
                return name
        rank = SEVERITY_RANK.get(draft.severity)
        if rank is None:
            logger.warning("CTEM ticket in %s: priority %r not offered, none sent", self.project, draft.priority)
            self.priority_unsent = f"{self.project} does not offer the priority {draft.priority!r}"
            return ""
        chosen = allowed[min(rank, len(allowed) - 1)]
        logger.info(
            "CTEM ticket in %s: priority %r not offered, %s takes %r",
            self.project,
            draft.priority,
            draft.severity,
            chosen,
        )
        return chosen

    def _remote(self, issue: dict[str, Any]) -> RemoteTicket:
        fields = issue.get("fields") or {}
        status = fields.get("status") or {}
        name = str(status.get("name") or "")
        category = str((status.get("statusCategory") or {}).get("key") or "")
        # #4935: the resolution tells a ticket closed "Won't Do" from one done.
        resolution = str((fields.get("resolution") or {}).get("name") or "")
        key = str(issue.get("key") or "")
        return RemoteTicket(
            key=key,
            url=self._browse(key),
            status=issue_status(
                name,
                status_map=self.status_map,
                category=category,
                resolution=resolution,
                resolution_map=self.resolution_map,
            ),
            external_status=f"{name} ({resolution})" if resolution and category == "done" else name,
            priority=str((fields.get("priority") or {}).get("name") or ""),
            title=str(fields.get("summary") or ""),
            created_at=str(fields.get("created") or ""),
        )

    async def _search(self, clauses: Sequence[str]) -> list[dict[str, Any]]:
        """Every issue the JQL *clauses* match together, with its description, read whole (#6871)."""
        body: dict[str, Any] = {
            "jql": f"{' AND '.join(clauses)} ORDER BY created ASC",
            "fields": ["status", "priority", "resolution", "created", "description"],
            "maxResults": 100,
        }
        found: list[dict[str, Any]] = []
        for _page in range(MAX_SEARCH_PAGES):
            data = await self._call("post", "search/jql", "find the CTEM ticket", json=body)
            found += data.get("issues") or []
            token = data.get("nextPageToken")
            if not token:
                return found
            body = {**body, "nextPageToken": token}
        raise TicketingError(
            f"more than {MAX_SEARCH_PAGES * 100} Jira issues match {' AND '.join(clauses)}",
            fix="send the tickets to another Jira project",
            fix_code="fix_ticketing_project",
        )

    async def find_all(self, references: Sequence[str], *, since: datetime | None = None) -> list[RemoteTicket]:
        """#6871: the issues of the project with the sync's label whose description names a reference, and those a
        former label names, in any project as before."""
        from app.integrations.providers.jira._common import adf_to_marked_text

        # Jira reads the day in the time zone of the account: the caller leaves a day of margin in *since*.
        after = [f'created >= "{since.astimezone(UTC):%Y-%m-%d}"'] if since is not None else []
        project = [f'project = "{self.project}"'] if self.project else []
        wanted = {reference.lower() for reference in references}
        found = {
            str(issue.get("key")): replace(self._remote(issue), referenced=True)
            for issue in await self._search([*project, f'labels = "{ownership.TICKET_LABEL}"', *after])
            if wanted & ownership.references_in(adf_to_marked_text((issue.get("fields") or {}).get("description")))
        }
        former = ", ".join(f'"{reference}"' for reference in references)
        for issue in await self._search([f"labels in ({former})", *after]):
            found.setdefault(str(issue.get("key")), self._remote(issue))
        return list(found.values())

    async def create(self, draft: TicketDraft) -> RemoteTicket:
        from app.integrations.providers.jira._common import markdown_to_adf

        fields: dict[str, Any] = {
            "project": {"key": self.project},
            "summary": draft.title,
            "issuetype": {"name": draft.record_type or "Task"},
            "description": markdown_to_adf(draft.description),
            "labels": list(draft.labels),
        }
        priority = await self.resolve_priority(draft)
        if priority:
            fields["priority"] = {"name": priority}
        if draft.due_date:
            fields["duedate"] = draft.due_date
        mapped = await self._mapped_fields(draft)
        fields.update(mapped)
        optional = set(mapped)
        if draft.assignee:
            fields["assignee"] = {"accountId": draft.assignee}
            optional.add("assignee")
        action = f"create the CTEM ticket in {self.project}"

        async def _send(body: dict[str, Any]) -> Any:
            return await self._call("post", "issue", action, json={"fields": body})

        created, refused = await self._write(action, _send, fields, optional)
        key = str(created.get("key") or "")
        if not key:
            raise TicketingError("Jira created no issue key")
        return RemoteTicket(
            key=key, url=self._browse(key), status="open", external_status="", priority=priority, refused=refused
        )

    async def update(self, key: str, draft: TicketDraft, *, status: str | None = None) -> RemoteTicket:
        # The assignee is set at create only: a person who reassigns the ticket keeps it (#4483).
        fields: dict[str, Any] = {"summary": draft.title}
        priority = await self.resolve_priority(draft)
        if priority:
            fields["priority"] = {"name": priority}
        # #5410: a breached SLA's due date is set at create only, never moved at update.
        if draft.due_date and not draft.due_breached:
            fields["duedate"] = draft.due_date
        mapped = await self._mapped_fields(draft)
        fields.update(mapped)

        async def _send(body: dict[str, Any]) -> Any:
            return await self._issue_call(key, "put", f"issue/{key}", f"update {key}", json={"fields": body})

        _done, refused = await self._write(f"update {key}", _send, fields, set(mapped))
        remote = await self.read_status(key)
        # #5871: an issue already at the wanted status (a sibling case moved it first) takes no transition.
        if status and remote.status != status:
            await self._transition(key, status, remote)
            remote = await self.read_status(key)
        return replace(remote, refused=refused) if refused else remote

    async def assignable(self, account_id: str) -> bool | None:
        """Whether *account_id* can be assigned issues of the project (#4483); ``None`` when not read."""
        try:
            rows = await self._call(
                "get",
                "user/assignable/search",
                f"read the assignable users of {self.project}",
                params={"project": self.project, "accountId": account_id, "maxResults": 1},
            )
        except TicketingError as exc:
            logger.warning("Jira assignable users of %s not read: %s", self.project, exc)
            return None
        return any(str((row or {}).get("accountId") or "") == account_id for row in rows or [])

    async def assignable_users(self, query: str = "", account_id: str = "") -> list[dict[str, str]] | None:
        """The users the project can assign, matching *query* or *account_id* (#4899); ``None`` when not read.

        ``[{account_id, name}]``, at most 20, for the Settings assignee picker.
        """
        params: dict[str, Any] = {"project": self.project, "maxResults": 20}
        if account_id:
            params["accountId"] = account_id
        elif query.strip():
            params["query"] = query.strip()
        try:
            rows = await self._call(
                "get", "user/assignable/search", f"read the assignable users of {self.project}", params=params
            )
        except TicketingError as exc:
            logger.warning("Jira assignable users of %s not read: %s", self.project, exc)
            return None
        users: list[dict[str, str]] = []
        for row in rows or []:
            found = str((row or {}).get("accountId") or "")
            if found:
                users.append({"account_id": found, "name": str(row.get("displayName") or found)})
        return users

    async def _issue_call(self, key: str, method: str, path: str, action: str, **kwargs: Any) -> Any:
        """A call on the issue *key* (#3174): a 404 there is the issue gone when the project still reads.

        The project is read again (:meth:`check_target`): readable, the failure is
        ``relink_case`` (relink the case or create a new ticket); missing or not
        readable, or not reachable, the failure stays as it was.
        """
        try:
            return await self._call(method, path, action, **kwargs)
        except TicketingError as exc:
            if exc.fix_code != "fix_ticketing_project":
                raise
            if (await self.check_target()).ok is not True:
                raise
            raise TicketingError(
                f"the Jira issue {key} no longer exists: {exc}",
                fix=f"relink the case or create a new ticket: the issue {key} no longer exists",
                fix_code="relink_case",
            ) from exc

    async def _transition(self, key: str, status: str, current: RemoteTicket | None = None) -> None:
        """Move *key* to a Jira status that maps to *status*; *current* is the issue as last read (#5871)."""
        data = await self._issue_call(key, "get", f"issue/{key}/transitions", f"read the transitions of {key}")
        offered: list[str] = []
        for transition in data.get("transitions") or []:
            to = transition.get("to") or {}
            mapped = issue_status(
                str(to.get("name") or ""),
                status_map=self.status_map,
                category=str((to.get("statusCategory") or {}).get("key") or ""),
            )
            offered.append(str(transition.get("name") or to.get("name") or transition.get("id") or ""))
            if mapped == status:
                await self._issue_call(
                    key,
                    "post",
                    f"issue/{key}/transitions",
                    f"move {key}",
                    json={"transition": {"id": transition["id"]}},
                )
                return
        now_in = current.external_status if current and current.external_status else "an unread status"
        raise TicketingError(
            f"no Jira transition of {key} leads to {status}: the issue is in {now_in}, "
            f"transitions offered: {', '.join(name for name in offered if name) or 'none'}",
            fix="map a Jira status to this case status in the ticketing sync settings",
            fix_code="map_jira_status",
        )

    async def rewrite_body(self, key: str, draft: TicketDraft) -> None:
        """#5688: the description alone, in the current format (the one-time rewrite of an open ticket)."""
        from app.integrations.providers.jira._common import markdown_to_adf

        await self._issue_call(
            key,
            "put",
            f"issue/{key}",
            f"rewrite {key}",
            json={"fields": {"description": markdown_to_adf(draft.description)}},
        )

    async def rewrite_parts(self, key: str, draft: TicketDraft, digests: Mapping[str, str]) -> list[str]:
        """#6865: the parts of the description still as the sync wrote them (*digests*), every other node kept as is."""
        from app.integrations.providers.jira._common import adf_to_marked_text, markdown_to_adf

        issue = await self._issue_call(
            key, "get", f"issue/{key}", f"read the description of {key}", params={"fields": "description"}
        )
        doc = (issue.get("fields") or {}).get("description")
        if not isinstance(doc, dict):
            return []
        nodes, new = list(doc.get("content") or []), markdown_to_adf(draft.description)["content"]
        changes = ownership.stale_parts(
            [adf_to_marked_text(node) for node in nodes], [adf_to_marked_text(node) for node in new], digests
        )
        for _name, here, there in changes:
            nodes[here] = new[there]
        if changes:
            await self._issue_call(
                key,
                "put",
                f"issue/{key}",
                f"refresh {key}",
                json={"fields": {"description": {**doc, "content": nodes}}},
            )
        return [name for name, _here, _there in changes]

    async def _case_fields(self, draft: TicketDraft) -> dict[str, Any]:
        """The fields *draft* fills from the case, as Jira takes them: priority, due date, ``field_map`` values."""
        fields: dict[str, Any] = {}
        priority = await self.resolve_priority(draft)
        if priority:
            fields["priority"] = {"name": priority}
        if draft.due_date:
            fields["duedate"] = draft.due_date
        return {**fields, **await self._mapped_fields(draft)}

    async def fields_of(self, draft: TicketDraft) -> dict[str, str]:
        """#6865: the fields *draft* fills from the case, each as :meth:`read_fields` reads it."""
        return {_SYNC_NAMES.get(name, name): _as_text(v) for name, v in (await self._case_fields(draft)).items()}

    async def read_fields(self, key: str, names: Collection[str]) -> dict[str, str]:
        """#6865: what the fields *names* of :meth:`fields_of` hold now."""
        wanted = {name: _JIRA_NAMES.get(name, name) for name in names}
        issue = await self._issue_call(
            key,
            "get",
            f"issue/{key}",
            f"read the fields of {key}",
            params={"fields": ",".join(sorted(wanted.values()))},
        )
        fields = issue.get("fields") or {}
        return {name: _as_text(fields.get(jira_name)) for name, jira_name in wanted.items()}

    async def rewrite_fields(self, key: str, draft: TicketDraft) -> tuple[str, ...]:
        """#6865: the fields of *draft* alone; answers those the project refused, the others written."""
        fields = await self._case_fields(draft)

        async def _send(body: dict[str, Any]) -> Any:
            if body:
                await self._issue_call(key, "put", f"issue/{key}", f"update the fields of {key}", json={"fields": body})

        _done, refused = await self._write(f"update the fields of {key}", _send, fields, set(fields))
        return tuple(_SYNC_NAMES.get(name, name) for name in refused)

    async def rewrite_title(self, key: str, title: str) -> None:
        """#6695: the summary alone."""
        await self._issue_call(key, "put", f"issue/{key}", f"rename {key}", json={"fields": {"summary": title}})

    async def read_body(self, key: str) -> ownership.RemoteBody:
        """#6448: the description as it is now, its marks kept, and whether it carries a label written before #6871."""
        from app.integrations.providers.jira._common import adf_to_marked_text

        issue = await self._issue_call(
            key, "get", f"issue/{key}", f"read the description of {key}", params={"fields": "description,labels"}
        )
        fields = issue.get("fields") or {}
        return ownership.RemoteBody(
            text=adf_to_marked_text(fields.get("description")),
            stamped=any(
                str(label).startswith(ownership.CORRELATION_LABEL_PREFIX) for label in fields.get("labels") or []
            ),
        )

    async def body_untouched(self, key: str) -> bool:
        """#6608: whether the issue's history, read whole, holds no change of its description since it was created."""
        changed = await self._changed(key, until="description")
        return changed is not None and "description" not in changed

    async def changed_fields(self, key: str) -> set[str] | None:
        """#6865: the fields of the issue changed since it was created, ``None`` when its history cannot tell."""
        changed = await self._changed(key)
        return None if changed is None or "" in changed else {_SYNC_NAMES.get(name, name) for name in changed}

    async def _changed(self, key: str, *, until: str = "") -> set[str] | None:
        """The ids of the fields the history of the issue changes, ``""`` for one it does not name by its id.

        ``None`` when the history could not be read whole. *until* ends the read at the first change of that field.
        """
        seen = 0
        changed: set[str] = set()
        for _page in range(MAX_HISTORY_PAGES):
            page = await self._issue_call(
                key,
                "get",
                f"issue/{key}/changelog",
                f"read the history of {key}",
                params={"startAt": seen, "maxResults": 100},
            )
            entries = page.get("values")
            if not isinstance(entries, list):
                return None
            for entry in entries:
                for item in entry.get("items") or []:
                    field = str(item.get("field") or "").lower()
                    changed |= {str(item.get("fieldId") or ""), field}
            if until in changed and until:
                return changed
            seen += len(entries)
            total = page.get("total")
            if page.get("isLast") is True or (isinstance(total, int) and seen >= total):
                return changed
            if not entries:
                return None
        return None

    async def comment(self, key: str, text: str) -> None:
        from app.integrations.providers.jira._common import markdown_to_adf

        await self._issue_call(
            key, "post", f"issue/{key}/comment", f"comment on {key}", json={"body": markdown_to_adf(text)}
        )

    async def add_labels(self, key: str, labels: Sequence[str]) -> None:
        """Add *labels* to the issue *key*, its own labels kept (#5541: a ticket adopted onto a case)."""
        wanted = [label for label in dict.fromkeys(labels) if label]
        if wanted:
            await self._issue_call(
                key,
                "put",
                f"issue/{key}",
                f"label {key}",
                json={"update": {"labels": [{"add": label} for label in wanted]}},
            )

    async def read_labels(self, key: str) -> list[str]:
        """The labels of the issue *key*."""
        issue = await self._issue_call(
            key, "get", f"issue/{key}", f"read the labels of {key}", params={"fields": "labels"}
        )
        return [str(label) for label in (issue.get("fields") or {}).get("labels") or []]

    async def release_marks(self, key: str, left: Sequence[str], reference: str) -> None:
        """#6692: take the labels *left* off the issue in one write; any other label stays.

        *reference* is on no label (#6871): the description names it.
        """
        labels = await self.read_labels(key)
        moves = [{"remove": label} for label in dict.fromkeys(left) if label in labels]
        if moves:
            await self._issue_call(key, "put", f"issue/{key}", f"label {key}", json={"update": {"labels": moves}})

    async def read_status(self, key: str) -> RemoteTicket:
        data = await self._issue_call(
            key, "get", f"issue/{key}", f"read {key}", params={"fields": "status,priority,resolution,summary"}
        )
        return self._remote(data)


async def apply_delivery(integration_id: str, payload: Any) -> SyncOutcome | None:
    """Move the case of a Jira issue a verified webhook delivery carries (``jira_webhooks``).

    Never raises: a failure is logged and the next ``sync_cases`` pull applies the status.
    """
    from app.core.database import async_session
    from app.services.ctem.cases import case_publish
    from app.services.ctem.scoping import pending_events
    from app.services.ctem.ticketing import ticketing as ctem_ticketing

    issue = payload.get("issue") if isinstance(payload, dict) else None
    if not isinstance(issue, dict):
        return None
    raw_fields = issue.get("fields")
    fields: dict[str, Any] = raw_fields if isinstance(raw_fields, dict) else {}
    raw_status = fields.get("status")
    status: dict[str, Any] = raw_status if isinstance(raw_status, dict) else {}
    name = str(status.get("name") or "")
    if not name:
        return None
    category = str((status.get("statusCategory") or {}).get("key") or "")
    raw_resolution = fields.get("resolution")
    resolution = str(raw_resolution.get("name") or "") if isinstance(raw_resolution, dict) else ""
    pending = pending_events.PendingEvents()
    try:
        async with async_session() as db:
            outcome = await ctem_ticketing.apply_inbound_status(
                db,
                provider=TICKETING.key,
                integration_id=str(integration_id),
                key=str(issue.get("key") or ""),
                status_name=name,
                category=category,
                events=pending,
                resolution=resolution,
            )
            if outcome is None:
                return None
            await db.commit()
        await case_publish.publish_pending(pending)
        return outcome
    except Exception:
        logger.warning("CTEM ticket status from a Jira delivery left to the sync pull", exc_info=True)
        return None


def _jira_extra(integration: Any) -> dict[str, Any]:
    """The Jira integration's ``extra_config`` (cloud id, sites, site URL), ``{}`` when it cannot be read."""
    from app.services.integration_tools import _decrypt_dict

    try:
        return _decrypt_dict(getattr(integration, "extra_config_enc", None))
    except Exception:  # an unreadable config means no site, never a failed read
        logger.warning("CTEM ticketing: the Jira integration's extra_config could not be read")
        return {}


def stored_jira_site_url(integration: Any) -> str:
    """The Jira site stored on *integration*, read only (``""`` when none is stored, #3924).

    The read routes serve ticket links with it: they never write the
    integration, so their answer never waits on an uncommitted change.
    """
    from app.integrations.providers.jira._common import site_url_of

    return site_url_of(_jira_extra(integration))


async def jira_site_url(integration: Any, *, access_token: str = "") -> str:
    """The Jira site a person opens for *integration* (``https://<site>.atlassian.net``, #3924).

    Read from the stored config (``site_url``, else the accessible site of the
    ``cloud_id``). An integration connected before either was stored is resolved
    once with *access_token* from the OAuth accessible resources and the answer
    kept in its ``extra_config``, written and committed in a session of its own
    (:func:`_store_jira_site_url`), so the caller's request session never holds
    the write past its response; the read routes use :func:`stored_jira_site_url`.
    ``""`` when no site can be known: the ticket key is then shown without a link.
    """
    from app.integrations.providers.jira._common import fetch_site_url, site_url_of

    extra = _jira_extra(integration)
    site = site_url_of(extra)
    if site or not access_token:
        return site
    site = await fetch_site_url(access_token, str(extra.get("cloud_id") or ""))
    if site:
        await _store_jira_site_url(getattr(integration, "id", None), site)
    return site


async def _store_jira_site_url(integration_id: Any, site: str) -> None:
    """Keep *site* as the integration's ``site_url``, committed in a session of its own (#3924).

    The config is re-read in that session so a concurrent change to another key
    is kept. A failed write is logged: the site is resolved again next time.
    """
    import json

    from app.core.database import async_session
    from app.core.security import encrypt_value
    from app.models.integration import Integration

    if integration_id is None:
        return
    try:
        async with async_session() as session:
            row = await session.get(Integration, integration_id)
            if row is None:
                return
            extra = _jira_extra(row)
            if extra.get("site_url") == site:
                return
            row.extra_config_enc = encrypt_value(json.dumps({**extra, "site_url": site}))
            await session.commit()
    except Exception:  # the cache is an optimisation: a failed write never fails the sync
        logger.warning("CTEM ticketing: the Jira site URL could not be stored on the integration")


class JiraTicketing(TicketingProvider):
    """Jira: the issues of a project, whose own screens say which priorities, fields and accounts it takes."""

    key: ClassVar[str] = "jira"
    name: ClassVar[str] = "Jira"
    #: The text field of an issue holds 32,767 characters, and so does a comment.
    description_limit = 32000
    comment_limit = 32000
    default_priorities = DEFAULT_PRIORITY
    default_record_type = "Task"
    fix_codes = ("reconnect_jira", "map_jira_status", CREATE_PERMISSION_CODE)
    reason_codes: Mapping[str, str] = {NO_SITE: "no_site"}
    takes_mapped_fields = True

    async def adapter_of(
        self, integration: Any, token: str, target: Any, *, repository: str = ""
    ) -> TicketingAdapter | str:
        from app.integrations.providers.jira._common import jira_headers, parse_jira_token

        base, access = parse_jira_token(token)
        if not base or not access:
            return NO_SITE
        site = await jira_site_url(integration, access_token=access)
        return JiraAdapter(
            base,
            jira_headers(access),
            str(getattr(target, "project", "") or "").strip(),
            site_url=site,
            **sync_maps(getattr(target, "sync", None)),
        )

    def inbound_status(self, name: str, *, category: str = "", resolution: str = "", sync: Any = None) -> str:
        return issue_status(name, category=category, resolution=resolution, **sync_maps(sync))

    def key_in(self, reference: str) -> str:
        """``KEY-N``, given alone or in the URL of an issue."""
        found = _ISSUE_KEY.search(reference)
        if found and ("://" in reference or reference == found.group(1)):
            return found.group(1)
        return ""

    async def settings_problem(self, target: Any, connect: Connect) -> dict[str, str] | None:
        return await _priority_problem(target, connect) or await _field_problem(target, connect)

    def is_api_link(self, url: str | None) -> bool:
        from app.integrations.providers.jira._common import gateway_browse_parts

        return bool(gateway_browse_parts(url))

    def person_link(self, url: str | None, integration: Any) -> str | None:
        from app.integrations.providers.jira._common import person_browse_url

        return person_browse_url(url, stored_jira_site_url(integration) if integration is not None else "")


TICKETING = JiraTicketing()


async def _priority_problem(target: Any, connect: Connect) -> dict[str, str] | None:
    """The first ``priority_map`` value the Jira project does not offer, named with the allowed ones (#2894).

    Only a scheme read from the project refuses a save: a scheme that cannot be
    read (network, credential) is logged and the save goes on.
    """
    sync = getattr(target, "sync", None)
    custom = {k: str(v).strip() for k, v in (getattr(sync, "priority_map", {}) or {}).items() if str(v or "").strip()}
    if not custom:
        return None
    adapter = await connect()
    if not isinstance(adapter, JiraAdapter):
        return None
    allowed = await adapter.allowed_priorities(getattr(sync, "record_type", "") or "")
    if not allowed:
        logger.warning("Jira priority map of %s not checked: no priority scheme read", adapter.project)
        return None
    offered = {name.casefold() for name in allowed}
    for severity in sorted(custom):
        if custom[severity].casefold() not in offered:
            return {
                "field": f"sync.priority_map.{severity}",
                "code": "unsupported_priority",
                "message": (
                    f"sync.priority_map.{severity}: the Jira project {adapter.project} has no priority "
                    f"{custom[severity]!r}; use one of {', '.join(allowed)}"
                ),
            }
    return None


async def _field_problem(target: Any, connect: Connect) -> dict[str, str] | None:
    """The first ``field_map`` field or value, or the ``assignee``, the Jira project refuses (#4483).

    A field the create screen does not carry, or an option value it does not offer, is
    refused with what the project offers named; an accountId the project cannot assign
    is refused too. Metadata that cannot be read (network, credential) never refuses a save.
    """
    sync = getattr(target, "sync", None)
    field_map = dict(getattr(sync, "field_map", {}) or {})
    assignee = str(getattr(sync, "assignee", "") or "").strip()
    if not field_map and not assignee:
        return None
    adapter = await connect()
    if not isinstance(adapter, JiraAdapter):
        return None
    if field_map:
        options = await adapter.field_options(getattr(sync, "record_type", "") or "")
        if options is None:
            logger.warning("Jira field map of %s not checked: no create metadata read", adapter.project)
        else:
            for field_id in sorted(field_map):
                if field_id not in options:
                    offered = ", ".join(f"{fid} ({row['name']})" for fid, row in sorted(options.items())) or "none"
                    return {
                        "field": f"sync.field_map.{field_id}",
                        "code": "unsupported_field",
                        "message": (
                            f"sync.field_map.{field_id}: the Jira project {adapter.project} has no field "
                            f"{field_id} on its create screen; its custom fields are {offered}"
                        ),
                    }
                values = options[field_id]["values"]
                if values is None:
                    continue
                offered_values = {value.casefold() for value in values}
                for severity, value in sorted(field_map[field_id].items()):
                    if value.casefold() not in offered_values:
                        return {
                            "field": f"sync.field_map.{field_id}.{severity}",
                            "code": "unsupported_field_value",
                            "message": (
                                f"sync.field_map.{field_id}.{severity}: the Jira field "
                                f"{options[field_id]['name']} has no value {value!r}; use one of {', '.join(values)}"
                            ),
                        }
    if assignee and await adapter.assignable(assignee) is False:
        return {
            "field": "sync.assignee",
            "code": "unassignable_assignee",
            "message": (
                f"sync.assignee: the Jira account {assignee} cannot be assigned issues of the project "
                f"{adapter.project}; use the accountId of a user with the Assignable User permission"
            ),
        }
    return None
