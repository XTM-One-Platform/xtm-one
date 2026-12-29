# SPDX-License-Identifier: Apache-2.0

"""ServiceNow as a ticketing system of the CTEM cases: what it declares to the sync, and its adapter (#917, #6760).

The sync itself is ``services/ctem/ticketing/ticketing.py``, its contract ``services/ctem/ticketing/ticket_contract.py``.
Design: ``dev-docs/ctem-ticketing.md``.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any, ClassVar

from app.services.ctem.ticketing import ticket_ownership as ownership
from app.services.ctem.ticketing.ticket_contract import (
    Connect,
    RemoteTicket,
    TargetCheck,
    TicketDraft,
    TicketingAdapter,
    TicketingError,
    TicketingProvider,
    is_refusal,
    map_status,
    markdown_to_plain,
    sync_maps,
)

#: The ``urgency`` sent per case severity.
DEFAULT_URGENCY = {"P1": "1", "P2": "2", "P3": "3"}
#: The longest ``short_description``.
SHORT_DESCRIPTION_LIMIT = 160
#: The longest ``description`` by default.
DESCRIPTION_LIMIT = 4000
#: ``state`` numbers read, per table: each table numbers its states its own way
#: (a change_request closes at 3 and cancels at 4, a problem resolves at 106).
_STATES: dict[str, dict[str, str]] = {
    "incident": {"1": "open", "2": "in_progress", "3": "in_progress", "6": "done", "7": "done", "8": "cancelled"},
    "change_request": {
        "-5": "open",
        "-4": "in_progress",
        "-3": "in_progress",
        "-2": "in_progress",
        "-1": "in_progress",
        "0": "in_progress",
        "3": "done",
        "4": "cancelled",
    },
    "problem": {
        "101": "open",
        "102": "in_progress",
        "103": "in_progress",
        "104": "in_progress",
        "106": "done",
        "107": "done",
    },
}
#: The ``state`` written per case ticket status, per table.
_STATE_OF: dict[str, dict[str, str]] = {
    "incident": {"open": "1", "in_progress": "2", "done": "6", "cancelled": "8"},
    "change_request": {"open": "-5", "in_progress": "-1", "done": "3", "cancelled": "4"},
    "problem": {"open": "101", "in_progress": "104", "done": "106", "cancelled": "107"},
}
#: The column of each field the case fills (#6865).
_COLUMNS = {"priority": "urgency", "due_date": "due_date"}
#: The tables the sync knows; another table is refused at settings save.
TABLES: tuple[str, ...] = tuple(_STATES)


def record_status(state: str, *, status_map: Mapping[str, str] | None = None, table: str = "") -> str:
    """The case ticket status of a record's *state*, read with the numbers of its *table* (``incident`` when empty)."""
    return map_status(state, status_map=status_map, states=_STATES.get(table or "incident"))


class ServiceNowAdapter:
    """ServiceNow on the Table API helpers (``integrations/providers/servicenow/_common.py``)."""

    provider: ClassVar[str] = "servicenow"

    def __init__(
        self,
        base: str,
        headers: dict[str, str],
        table: str = "incident",
        *,
        group: str = "",
        status_map: dict[str, str] | None = None,
    ):
        self.base = base
        self.headers = headers
        self.table = table or "incident"
        if self.table not in TABLES:
            raise TicketingError(
                f"the ServiceNow table {self.table!r} has no ticketing sync",
                fix=f"choose one of {', '.join(TABLES)} in the ticketing settings",
                fix_code="choose_servicenow_table",
            )
        self.group = group
        self.status_map = status_map or {}

    async def _call(self, method: str, url: str, action: str, **kwargs: Any) -> Any:
        from app.integrations.providers.servicenow._common import result_of, sn_request

        resp, err = await sn_request(method, url, action, headers=self.headers, expected_statuses=set(), **kwargs)
        if err or resp is None:
            raise TicketingError(
                err or f"ServiceNow did not answer to {action}",
                fix="check the ServiceNow credentials",
                fix_code="check_servicenow_credentials",
                refused=is_refusal(resp.status_code if resp is not None else None),
            )
        return result_of(resp)

    def _remote(self, rec: dict[str, Any]) -> RemoteTicket:
        from app.integrations.providers.servicenow._common import record_url

        state = str(rec.get("state") or "")
        sys_id = str(rec.get("sys_id") or "")
        return RemoteTicket(
            key=str(rec.get("number") or sys_id),
            url=record_url(self.base, self.table, sys_id),
            status=record_status(state, status_map=self.status_map, table=self.table),
            external_status=state,
            priority=str(rec.get("urgency") or ""),
            created_at=str(rec.get("sys_created_on") or ""),
            title=str(rec.get("short_description") or ""),
        )

    async def check_target(self) -> TargetCheck:
        """The assignment group, when set, exists by name or sys_id (#2887)."""
        from app.integrations.providers.servicenow._common import table_url

        if not self.group:
            return TargetCheck(ok=True)
        try:
            rows = await self._call(
                "get",
                table_url(self.base, "sys_user_group"),
                f"read the assignment group {self.group}",
                params={
                    "sysparm_query": f"name={self.group}^ORsys_id={self.group}",
                    "sysparm_limit": 1,
                    "sysparm_fields": "sys_id",
                },
            )
        except TicketingError as exc:
            return TargetCheck(ok=None, problem=str(exc), fix_code=exc.fix_code)
        if isinstance(rows, list) and rows:
            return TargetCheck(ok=True)
        return TargetCheck(
            ok=False,
            problem=f"the ServiceNow assignment group {self.group!r} does not exist",
            fix_code="fix_ticketing_project",
        )

    def _url(self, sys_id: str = "") -> str:
        from app.integrations.providers.servicenow._common import table_url

        return table_url(self.base, self.table, sys_id)

    async def _row(self, query: str, action: str) -> dict[str, Any] | None:
        rows = await self._call(
            "get",
            self._url(),
            action,
            params={
                "sysparm_query": query,
                "sysparm_limit": 1,
                "sysparm_fields": "sys_id,number,state,urgency,short_description,sys_created_on",
            },
        )
        return rows[0] if isinstance(rows, list) and rows else None

    async def find_all(self, references: Sequence[str], *, since: datetime | None = None) -> list[RemoteTicket]:
        """The record of each reference, by its own field: exact and indexed, so *since* narrows nothing (#6871)."""
        rows = [await self._row(f"correlation_id={reference}", "find the CTEM ticket") for reference in references]
        return [replace(self._remote(row), referenced=True) for row in rows if row]

    def _body(self, draft: TicketDraft) -> dict[str, Any]:
        body: dict[str, Any] = {
            "short_description": draft.title[:SHORT_DESCRIPTION_LIMIT],
            # #5688: the Markdown body as plain text, ServiceNow's description takes no markup.
            "description": markdown_to_plain(draft.description),
            "correlation_id": draft.correlation,
            "correlation_display": "XTM One CTEM",
        }
        if draft.priority:
            body["urgency"] = draft.priority
        if draft.due_date:
            body["due_date"] = f"{draft.due_date} 23:59:59"
        if self.group:
            body["assignment_group"] = self.group
        if draft.labels:
            body["category"] = draft.labels[0]
        return body

    async def create(self, draft: TicketDraft) -> RemoteTicket:
        rec = await self._call("post", self._url(), "create the CTEM ticket", json=self._body(draft))
        if not isinstance(rec, dict) or not rec.get("sys_id"):
            raise TicketingError("ServiceNow created no record")
        return self._remote(rec)

    async def _sys_id(self, key: str) -> str:
        row = await self._row(f"number={key}", f"resolve {key}")
        if not row:
            raise TicketingError(
                f"ServiceNow has no {self.table} {key}",
                fix="relink the case to an existing record",
                fix_code="relink_case",
            )
        return str(row["sys_id"])

    async def update(self, key: str, draft: TicketDraft, *, status: str | None = None) -> RemoteTicket:
        body = self._body(draft)
        body.pop("correlation_id", None)
        # The description is written at create only, as on Jira: a person's edits and the approved steps stay (#4801).
        body.pop("description", None)
        # #5410: a breached SLA's due date is set at create only, never moved at update.
        if draft.due_breached:
            body.pop("due_date", None)
        if status:
            body["state"] = _STATE_OF[self.table][status]
        rec = await self._call("patch", self._url(await self._sys_id(key)), f"update {key}", json=body)
        return self._remote(rec if isinstance(rec, dict) else {"number": key})

    async def rewrite_body(self, key: str, draft: TicketDraft) -> None:
        """#5688: the description alone, as plain text (the one-time rewrite of an open record)."""
        await self._call(
            "patch",
            self._url(await self._sys_id(key)),
            f"rewrite {key}",
            json={"description": markdown_to_plain(draft.description)},
        )

    async def rewrite_parts(self, key: str, draft: TicketDraft, digests: Mapping[str, str]) -> list[str]:
        """#6865: the parts of the description still as the sync wrote them (*digests*), every other line kept.

        Never past the column's length: ServiceNow would cut the end of the text without a word.
        """
        text, parts = ownership.refresh_parts(
            (await self.read_body(key)).text, markdown_to_plain(draft.description), digests
        )
        if not parts or len(text) > DESCRIPTION_LIMIT:
            return []
        await self._call("patch", self._url(await self._sys_id(key)), f"refresh {key}", json={"description": text})
        return parts

    async def fields_of(self, draft: TicketDraft) -> dict[str, str]:
        """#6865: the fields *draft* fills from the case, as the record holds them."""
        due = f"{draft.due_date} 23:59:59" if draft.due_date else ""
        return {name: value for name, value in (("priority", draft.priority), ("due_date", due)) if value}

    async def read_fields(self, key: str, names: Collection[str]) -> dict[str, str]:
        """#6865: what the fields *names* of :meth:`fields_of` hold now."""
        rows = await self._call(
            "get",
            self._url(),
            f"read the fields of {key}",
            params={
                "sysparm_query": f"number={key}",
                "sysparm_limit": 1,
                "sysparm_fields": ",".join(_COLUMNS[name] for name in sorted(names)),
            },
        )
        row = rows[0] if isinstance(rows, list) and rows else {}
        return {name: str(row.get(_COLUMNS[name]) or "") for name in names}

    async def rewrite_fields(self, key: str, draft: TicketDraft) -> tuple[str, ...]:
        """#6865: the fields of *draft* alone."""
        values = {_COLUMNS[name]: value for name, value in (await self.fields_of(draft)).items()}
        await self._call("patch", self._url(await self._sys_id(key)), f"update the fields of {key}", json=values)
        return ()

    async def rewrite_title(self, key: str, title: str) -> None:
        """#6695: the short description alone."""
        await self._call(
            "patch", self._url(await self._sys_id(key)), f"rename {key}", json={"short_description": title}
        )

    async def read_body(self, key: str) -> ownership.RemoteBody:
        """#6448: the description as it is now, and whether the record carries a ``correlation_id`` of the sync."""
        rows = await self._call(
            "get",
            self._url(),
            f"read the description of {key}",
            params={
                "sysparm_query": f"number={key}",
                "sysparm_limit": 1,
                "sysparm_fields": "sys_id,description,correlation_id",
            },
        )
        if not (isinstance(rows, list) and rows):
            raise TicketingError(
                f"ServiceNow has no {self.table} {key}",
                fix="relink the case to an existing record",
                fix_code="relink_case",
            )
        return ownership.RemoteBody(
            text=str(rows[0].get("description") or ""),
            stamped=str(rows[0].get("correlation_id") or "").startswith(ownership.CORRELATION_LABEL_PREFIX),
        )

    async def release_marks(self, key: str, left: Sequence[str], reference: str) -> None:
        """#6692: the record's one mark, ``correlation_id``, moved to *reference* when it is one of *left*."""
        rows = await self._call(
            "get",
            self._url(),
            f"read the reference of {key}",
            params={
                "sysparm_query": f"number={key}",
                "sysparm_limit": 1,
                "sysparm_fields": "sys_id,correlation_id",
            },
        )
        row = rows[0] if isinstance(rows, list) and rows else {}
        if reference and row.get("sys_id") and str(row.get("correlation_id") or "") in left:
            await self._call(
                "patch",
                self._url(str(row["sys_id"])),
                f"move the reference of {key}",
                json={"correlation_id": reference},
            )

    async def comment(self, key: str, text: str) -> None:
        await self._call(
            "patch", self._url(await self._sys_id(key)), f"note on {key}", json={"work_notes": markdown_to_plain(text)}
        )

    async def read_status(self, key: str) -> RemoteTicket:
        row = await self._row(f"number={key}", f"read {key}")
        if not row:
            raise TicketingError(
                f"ServiceNow has no {self.table} {key}",
                fix="relink the case to an existing record",
                fix_code="relink_case",
            )
        return self._remote(row)


class ServiceNowTicketing(TicketingProvider):
    """ServiceNow: the records of a table, assigned to a group."""

    key: ClassVar[str] = "servicenow"
    name: ClassVar[str] = "ServiceNow"
    #: The reference is the record's ``correlation_id``, which integrations write, not people.
    private_reference = True
    #: The ``description`` column holds 4,000 characters by default, ``short_description`` 160.
    description_limit = DESCRIPTION_LIMIT
    title_limit = SHORT_DESCRIPTION_LIMIT
    default_priorities = DEFAULT_URGENCY
    default_record_type = "incident"
    fix_codes = ("choose_servicenow_table", "check_servicenow_credentials")

    async def adapter_of(
        self, integration: Any, token: str, target: Any, *, repository: str = ""
    ) -> TicketingAdapter | str:
        from app.integrations.providers.servicenow._common import build_servicenow_headers, parse_servicenow_token

        sync = getattr(target, "sync", None)
        table = getattr(sync, "record_type", "") or self.default_record_type
        base, user, password = parse_servicenow_token(token)
        if not base:
            return "the ServiceNow integration has no instance URL"
        if table not in TABLES:
            return f"the ServiceNow table {table!r} has no ticketing sync"
        return ServiceNowAdapter(
            base,
            build_servicenow_headers(user, password),
            table,
            group=str(getattr(target, "project", "") or "").strip(),
            status_map=sync_maps(sync)["status_map"],
        )

    def inbound_status(self, name: str, *, category: str = "", resolution: str = "", sync: Any = None) -> str:
        return record_status(name, status_map=sync_maps(sync)["status_map"], table=getattr(sync, "record_type", ""))

    async def settings_problem(self, target: Any, connect: Connect) -> dict[str, str] | None:
        """A table the sync does not map: its state numbers would be read and written wrong."""
        table = str(getattr(getattr(target, "sync", None), "record_type", "") or "").strip()
        if not table or table in TABLES:
            return None
        return {
            "field": "sync.record_type",
            "code": "unsupported_record_type",
            "message": (
                f"sync.record_type: the ServiceNow table {table!r} has no ticketing sync; "
                f"use one of {', '.join(TABLES)}"
            ),
        }


TICKETING = ServiceNowTicketing()
