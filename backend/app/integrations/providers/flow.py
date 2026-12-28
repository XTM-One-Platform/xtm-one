# SPDX-License-Identifier: Apache-2.0

"""Filigran Flow app integration - the time and the monthly review of the person signed in.

API: the Flow app (``https://flow.internal.filigran.io`` by default, a base URL
for another deployment), JSON over ``/api/v1``. The tools mirror the commands
of the Flow plugin's ``plugin/scripts/flow_app.py`` (XTM-Flow/filigran-flow):
``/flow:connect``, ``/flow:time`` and ``/flow:team`` run from a chat with them.

Auth: each person signs in with a device code (``device_sign_in`` in the
catalog, :mod:`app.integrations.app_device_sign_in`): the app issues a bearer
token to that person, so a ``per_user`` integration acts for whoever chats,
never for its owner. The tools see ``base_url||token``.
"""

from __future__ import annotations

import json
import re
from datetime import date, timedelta
from typing import Any
from urllib.parse import quote, urlencode

from app.core.egress import egress_client
from app.integrations.base import BaseIntegration, OAuthDefaults
from app.integrations.http import DEFAULT_TIMEOUT, PLATFORM_USER_AGENT, safe_request
from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects

_PROVIDER = "Flow"
#: What a write does when it does not simply change an entry.
_EFFECTS = {"delete_flow_time": Effects.DELETES}
_SOURCE = "integration:flow"
FLOW_APP_URL = "https://flow.internal.filigran.io"
_MONTH = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MAX_ANSWER_CHARS = 20_000


def split_token(token: str) -> tuple[str, str]:
    """``(base_url, bearer)`` from the ``base_url||token`` the tools receive."""
    base, _, secret = (token or "").partition("||") if "||" in (token or "") else ("", "", token or "")
    return (base.strip().rstrip("/") or FLOW_APP_URL), secret.strip()


def flow_headers(secret: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {secret}", "Accept": "application/json", "User-Agent": PLATFORM_USER_AGENT}


async def flow_call(
    base: str, secret: str, method: str, path: str, action: str, body: dict[str, Any] | None = None
) -> tuple[Any, str | None]:
    """One call on the Flow app: ``(json body or None, None)`` or ``(None, error)``."""
    async with egress_client(timeout=DEFAULT_TIMEOUT) as client:
        kwargs: dict[str, Any] = {"headers": flow_headers(secret)}
        if body is not None:
            kwargs["json"] = body
        resp, err = await safe_request(client, method.lower(), f"{base}{path}", _PROVIDER, action, **kwargs)
    if err:
        return None, err
    if resp is None:
        return None, f"Error: {_PROVIDER} returned no response while trying to {action}."
    if resp.status_code == 204 or not resp.content:
        return None, None
    try:
        return resp.json(), None
    except ValueError:
        return None, f"Error: {_PROVIDER} returned a non-JSON response while trying to {action}."


def _answer(payload: Any) -> str:
    text = json.dumps(payload, ensure_ascii=False, default=str, indent=1)
    return text if len(text) <= _MAX_ANSWER_CHARS else text[:_MAX_ANSWER_CHARS] + "\n[cut: narrow the period]"


def _check(value: str, pattern: re.Pattern[str], what: str) -> str | None:
    return (
        None
        if pattern.match(value or "")
        else f"Error: {what} must look like {'2026-10' if what == 'month' else '2026-10-14'}."
    )


class FlowIntegration(BaseIntegration):
    """Filigran Flow app - time logging and monthly review, as the signed-in person."""

    provider_name = "flow"
    display_name = "Filigran Flow"
    icon = "Clock"
    description = "Log and review time in the Filigran Flow app as the person signed in."
    auth_types = ["oauth"]

    def get_oauth_defaults(self) -> OAuthDefaults | None:
        return None

    async def validate_connection(self, token: str) -> bool:
        base, secret = split_token(token)
        if not secret:
            return False
        _body, err = await flow_call(base, secret, "GET", "/api/v1/me", "read the signed-in person")
        return err is None


def build_tools(token: str, executor: CallableToolExecutor, **_kwargs: Any) -> list[ToolDefinition]:
    """The Flow app's tools for the person whose token this is."""
    base, secret = split_token(token)
    if not secret:
        return []

    async def call(method: str, path: str, action: str, body: dict[str, Any] | None = None) -> tuple[Any, str | None]:
        return await flow_call(base, secret, method, path, action, body)

    async def person_id(who: str) -> tuple[str | None, str | None]:
        """A person of the caller's team by id, email or name (names only: nobody's time is read)."""
        team, err = await call("GET", "/api/v1/me/reports", "list your team")
        if err:
            return None, err
        people = [p for p in team or [] if isinstance(p, dict)]
        wanted = who.strip().lower()
        found = [
            p
            for p in people
            if wanted
            in (str(p.get("id", "")).lower(), str(p.get("email", "")).lower(), str(p.get("display_name", "")).lower())
        ] or [p for p in people if wanted in str(p.get("display_name", "")).lower()]
        if len(found) != 1:
            names = ", ".join(str(p.get("display_name")) for p in found) or "nobody below you"
            return None, f"Error: {who!r} matches {names}: name one person of your team."
        return str(found[0].get("id")), None

    async def get_flow_me() -> str:
        """Who the Flow token acts as."""
        body, err = await call("GET", "/api/v1/me", "read the signed-in person")
        return err or _answer(body)

    async def list_flow_employees() -> str:
        """Everyone the app knows: name, GitHub handle, roles."""
        body, err = await call("GET", "/api/v1/flow/employees", "list the directory")
        if err:
            return err
        rows = [
            {"name": p.get("display_name"), "handle": p.get("github_login"), "roles": p.get("roles") or []}
            for p in body or []
            if isinstance(p, dict)
        ]
        return _answer(rows)

    async def list_flow_categories() -> str:
        """The categories time can be logged on besides a document."""
        body, err = await call("GET", "/api/v1/categories", "list the categories")
        return err or _answer(body)

    async def list_flow_time(since: str = "", to: str = "", person: str = "") -> str:
        """Each day of a period with its expected and logged share and its entries."""
        today = date.today()
        end = to or today.isoformat()
        for value in (end, since):
            if value and (bad := _check(value, _DAY, "day")):
                return bad
        end_day = date.fromisoformat(end)
        start = since or (end_day - timedelta(days=end_day.weekday())).isoformat()
        query: dict[str, str] = {"from": start, "to": end}
        if person.strip():
            who, err = await person_id(person)
            if err:
                return err
            query["user"] = who or ""
        qs = "?" + urlencode(query)
        calendar, err = await call("GET", "/api/v1/time/days" + qs, "read the calendar")
        if err:
            return err
        entries, err = await call("GET", "/api/v1/time" + qs, "list the time entries")
        if err:
            return err
        days = [d for d in calendar or [] if isinstance(d, dict)]
        for day in days:
            day["entries"] = [e for e in entries or [] if isinstance(e, dict) and e.get("day") == day.get("day")]
            past = str(day.get("day", "")) <= today.isoformat()
            day["missing"] = max(0, int(day.get("expected") or 0) - int(day.get("logged") or 0)) if past else 0
        return _answer({"from": start, "to": end, "days": days})

    def target(document: str, category: str) -> tuple[dict[str, str], str | None]:
        if document.strip() and category.strip():
            return {}, "Error: time goes to a document or a category, not both."
        body: dict[str, str] = {}
        if document.strip():
            body["document_id"] = document.strip().upper()
        if category.strip():
            body["category_id"] = category.strip().lower()
        return body, None

    async def log_flow_time(share: int, day: str = "", document: str = "", category: str = "", note: str = "") -> str:
        """Log a share of a day on a document or a category."""
        if day and (bad := _check(day, _DAY, "day")):
            return bad
        body, err = target(document, category)
        if err:
            return err
        payload: dict[str, Any] = {"day": day or date.today().isoformat(), "share": int(share), **body}
        if note:
            payload["note"] = note
        result, err = await call("POST", "/api/v1/time", "log time", payload)
        return err or _answer(result)

    async def update_flow_time(
        entry_id: str, share: int = 0, day: str = "", document: str = "", category: str = "", note: str | None = None
    ) -> str:
        """Change a time entry."""
        if day and (bad := _check(day, _DAY, "day")):
            return bad
        body, err = target(document, category)
        if err:
            return err
        payload: dict[str, Any] = dict(body)
        if share:
            payload["share"] = int(share)
        if day:
            payload["day"] = day
        if note is not None:
            payload["note"] = note
        result, err = await call(
            "PATCH", f"/api/v1/time/{quote(entry_id.strip(), safe='')}", "change the entry", payload
        )
        return err or _answer(result)

    async def delete_flow_time(entry_id: str) -> str:
        """Delete a time entry."""
        _result, err = await call("DELETE", f"/api/v1/time/{quote(entry_id.strip(), safe='')}", "delete the entry")
        return err or f"Deleted time entry {entry_id}."

    async def get_flow_month(month: str = "", person: str = "") -> str:
        """A month of the caller (or of a person of their team): its days, entries, state and requests."""
        month = month or date.today().strftime("%Y-%m")
        if bad := _check(month, _MONTH, "month"):
            return bad
        query = ""
        if person.strip():
            who, err = await person_id(person)
            if err:
                return err
            query = "?" + urlencode({"user": who})
        result, err = await call("GET", f"/api/v1/time/months/{month}{query}", f"read month {month}")
        return err or _answer(result)

    async def submit_flow_month(month: str = "", note: str = "") -> str:
        """Submit the caller's month for review."""
        month = month or date.today().strftime("%Y-%m")
        if bad := _check(month, _MONTH, "month"):
            return bad
        result, err = await call(
            "POST", f"/api/v1/time/months/{month}/submit", f"submit month {month}", {"note": note} if note else {}
        )
        return err or _answer(result)

    async def answer_flow_request(request_id: str, answer: str = "", declined: bool = False) -> str:
        """Answer a reviewer's change request: resolved (default) or declined."""
        payload: dict[str, Any] = {"resolution": "declined" if declined else "resolved"}
        if answer:
            payload["answer"] = answer
        result, err = await call(
            "POST", f"/api/v1/time/requests/{quote(request_id.strip(), safe='')}/answer", "answer the request", payload
        )
        return err or _answer(result)

    async def get_flow_team_months(month: str = "", levels: int = 1) -> str:
        """Each report's month, for the review: one level (direct reports) or more."""
        month = month or date.today().strftime("%Y-%m")
        if bad := _check(month, _MONTH, "month"):
            return bad
        query = urlencode({"levels": max(1, int(levels))})
        result, err = await call("GET", f"/api/v1/team/months/{month}?{query}", f"read the team's month {month}")
        return err or _answer(result)

    async def review_flow_month(
        person: str, month: str, action: str, note: str = "", message: str = "", day: str = "", entry_id: str = ""
    ) -> str:
        """Validate, reopen or ask a change on a report's month."""
        actions = {"validate": "validate", "reopen": "reopen", "request_change": "requests"}
        if action not in actions:
            return "Error: action is validate, reopen or request_change."
        if bad := _check(month, _MONTH, "month"):
            return bad
        if action == "reopen" and not note.strip():
            return "Error: reopening a month needs a note saying why."
        if action == "request_change" and not message.strip():
            return "Error: a change request needs a message saying what to change and why."
        who, err = await person_id(person)
        if err:
            return err
        if action == "request_change":
            payload: dict[str, Any] = {"message": message, "day": day or None, "entry_id": entry_id or None}
        else:
            payload = {"note": note} if note else {}
        result, err = await call(
            "POST",
            f"/api/v1/people/{quote(who or '', safe='')}/months/{month}/{actions[action]}",
            f"{action.replace('_', ' ')} the month {month} of {person}",
            payload,
        )
        return err or _answer(result)

    empty = {"type": "object", "properties": {}, "required": []}
    month_prop = {"type": "string", "description": "Month as YYYY-MM (default: this month)"}
    person_prop = {"type": "string", "description": "Someone of your team: id, email or name (optional)"}
    target_props = {
        "document": {"type": "string", "description": "Flow document id, e.g. PRD-0034 (or a category)"},
        "category": {"type": "string", "description": "Category id from list_flow_categories (or a document)"},
        "note": {"type": "string", "description": "A note on the entry"},
    }
    tools: list[tuple[Any, str, dict[str, Any], bool]] = [
        (get_flow_me, "Read who the Filigran Flow sign-in acts as (name, email, roles).", empty, True),
        (list_flow_employees, "List the people the Flow app knows: name, GitHub handle, roles.", empty, True),
        (list_flow_categories, "List the Flow time categories (time not spent on a document).", empty, True),
        (
            list_flow_time,
            "List the days of a period (default: this week to today) with the expected and logged share, "
            "the missing share and each day's time entries; for you or a person of your team.",
            {
                "type": "object",
                "properties": {
                    "since": {"type": "string", "description": "First day, YYYY-MM-DD (default: Monday)"},
                    "to": {"type": "string", "description": "Last day, YYYY-MM-DD (default: today)"},
                    "person": person_prop,
                },
                "required": [],
            },
            True,
        ),
        (
            log_flow_time,
            "Log a share of a day (percent, 1 to 100) on a Flow document or a category.",
            {
                "type": "object",
                "properties": {
                    "share": {"type": "integer", "description": "Percent of the day, 1 to 100"},
                    "day": {"type": "string", "description": "YYYY-MM-DD (default: today)"},
                    **target_props,
                },
                "required": ["share"],
            },
            False,
        ),
        (
            update_flow_time,
            "Change a Flow time entry: its share, day, document or category, or note.",
            {
                "type": "object",
                "properties": {
                    "entry_id": {"type": "string", "description": "The entry id (list_flow_time)"},
                    "share": {"type": "integer", "description": "New percent of the day"},
                    "day": {"type": "string", "description": "New day, YYYY-MM-DD"},
                    **target_props,
                },
                "required": ["entry_id"],
            },
            False,
        ),
        (
            delete_flow_time,
            "Delete a Flow time entry.",
            {
                "type": "object",
                "properties": {"entry_id": {"type": "string", "description": "The entry id (list_flow_time)"}},
                "required": ["entry_id"],
            },
            False,
        ),
        (
            get_flow_month,
            "Read a Flow month: its days, entries, review state and change requests; yours or a report's.",
            {"type": "object", "properties": {"month": month_prop, "person": person_prop}, "required": []},
            True,
        ),
        (
            submit_flow_month,
            "Submit your Flow month for review.",
            {
                "type": "object",
                "properties": {
                    "month": month_prop,
                    "note": {"type": "string", "description": "A note for the reviewer"},
                },
                "required": [],
            },
            False,
        ),
        (
            answer_flow_request,
            "Answer a reviewer's change request on your month: resolved (default) or declined.",
            {
                "type": "object",
                "properties": {
                    "request_id": {"type": "string", "description": "The request id (get_flow_month)"},
                    "answer": {"type": "string", "description": "The answer"},
                    "declined": {"type": "boolean", "description": "Decline instead of resolve"},
                },
                "required": ["request_id"],
            },
            False,
        ),
        (
            get_flow_team_months,
            "Read each report's Flow month for the review: direct reports (level 1) or deeper.",
            {
                "type": "object",
                "properties": {
                    "month": month_prop,
                    "levels": {"type": "integer", "description": "1: direct reports (default); 2 adds theirs"},
                },
                "required": [],
            },
            True,
        ),
        (
            review_flow_month,
            "Review a report's Flow month: validate it (locked), reopen it (note required) or request a change "
            "(message required, optionally on a day or an entry).",
            {
                "type": "object",
                "properties": {
                    "person": {"type": "string", "description": "Someone of your team: id, email or name"},
                    "month": {"type": "string", "description": "Month as YYYY-MM"},
                    "action": {"type": "string", "enum": ["validate", "reopen", "request_change"]},
                    "note": {"type": "string", "description": "A note; the reason, to reopen"},
                    "message": {"type": "string", "description": "What to change, and why (request_change)"},
                    "day": {"type": "string", "description": "The day the request is about (YYYY-MM-DD)"},
                    "entry_id": {"type": "string", "description": "The entry the request is about"},
                },
                "required": ["person", "month", "action"],
            },
            False,
        ),
    ]
    definitions: list[ToolDefinition] = []
    for function, description, schema, read_only in tools:
        executor.register(function.__name__, function)
        definitions.append(
            ToolDefinition(
                name=function.__name__,
                effects=_EFFECTS.get(function.__name__, Effects.READ if read_only else Effects.CHANGES),
                answers_data=read_only,
                description=description,
                input_schema=schema,
                source=_SOURCE,
                read_only=read_only,
            )
        )
    return definitions
