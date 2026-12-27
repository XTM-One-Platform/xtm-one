# SPDX-License-Identifier: Apache-2.0

"""The WorkRamp tools: the documented reads and writes, one tool each, and two summaries.

``OPERATIONS`` is the WorkRamp REST API v1 an agent needs to tell what a
learning programme holds and how it is used (developers.workramp.com, read
6 Dec 2026): the content of the enterprise (guides, paths, resources, SCORM,
challenges, events, libraries, item folders, the content catalog), its people
(users, groups), assignments per content, per user and per date range,
certifications and awards, and the Customer Academy surface (trainings, paths
and their enrolments, contacts, registrations, certifications, events and
attendees) under an ``academy_id``.

* Read or write is the HTTP method: a GET is a read, anything else a write,
  named with a write verb (``create``, ``update``, ``assign``, ``unassign``,
  ``add``) so a read-only binding withholds it, and ``always_ask``.
* Every list takes ``all_pages`` (read every page, up to 5,000 rows) and
  ``since`` / ``until`` (ISO 8601 dates, kept on the row's update date, else
  its creation date). Epoch-millisecond dates are answered in ISO 8601 UTC.
* An academy tool takes ``academy_id``; the integration's configured academy
  is the default, so an employee-only setup never needs it.

Not in the public API, so not offered: publishing or unpublishing content,
editing content, analytics dashboards. The content catalog is WorkRamp's own
report of every item (folder, type, created, last edited, last assigned,
assignment count), which ``get_workramp_content_summary`` rolls up per folder;
``get_workramp_content_progress`` rolls one item's assignments up into
completions.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects, effects_of_method

from ._client import PROVIDER, SOURCE, WorkRampClient, rows_of, seg

#: The longest text a tool answers; the rest is cut with a note.
MAX_ANSWER_CHARS = 40_000
#: Above this, a number under a date key is epoch milliseconds (after 1973).
_EPOCH_MS_FLOOR = 100_000_000_000

_STR = {"type": "string"}
_PAGING: dict[str, Any] = {
    "page": {"type": "integer", "minimum": 1, "description": "Page number (1 = first)."},
    "per_page": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Rows per page (max 100)."},
}
_WINDOW: dict[str, Any] = {
    "all_pages": {"type": "boolean", "description": "Read every page (up to 5,000 rows) instead of one."},
    "since": {"type": "string", "description": "Keep rows updated (else created) on or after this ISO 8601 date."},
    "until": {"type": "string", "description": "Keep rows updated (else created) on or before this ISO 8601 date."},
}
_ACADEMY = {
    "academy_id": {
        "type": "string",
        "description": "Customer Academy id (admin console URL); default: the integration's academy.",
    }
}
_EPOCH_RANGE: dict[str, Any] = {
    "start_time": {"type": "string", "description": "Assignments created from this time (ISO 8601 or epoch ms)."},
    "end_time": {"type": "string", "description": "Assignments created up to this time (ISO 8601 or epoch ms)."},
    "due_date": {"type": "string", "description": "Only assignments due on this date (ISO 8601 or epoch ms)."},
    "include_deleted": {"type": "boolean", "description": "Include deleted assignments."},
}
_DUE = {
    "dueDate": {"type": "string", "description": "Due date (ISO 8601 or epoch ms)."},
    "dueAtEndOfDay": {"type": "boolean", "description": "Due at the end of that day."},
}


@dataclass(frozen=True)
class Operation:
    """One documented WorkRamp operation and the tool that calls it."""

    name: str
    method: str
    path: str
    summary: str
    description: str
    path_params: tuple[str, ...] = ()
    query: dict[str, Any] = field(default_factory=dict)
    body: dict[str, Any] = field(default_factory=dict)
    required: tuple[str, ...] = ()
    paginated: bool = False
    form: bool = False
    essential: bool = False

    @property
    def write(self) -> bool:
        return self.method != "GET"

    @property
    def academy(self) -> bool:
        return "{academy_id}" in self.path

    @property
    def listing(self) -> bool:
        return not self.write and self.name.startswith("list_")


def _op(name: str, method: str, path: str, summary: str, description: str, **kw: Any) -> Operation:
    params = tuple(part[1:-1] for part in path.split("/") if part.startswith("{") and part.endswith("}"))
    return Operation(name, method, path, summary, description, path_params=params, **kw)


_ACAD = "/api/v1/academies/{academy_id}"

OPERATIONS: tuple[Operation, ...] = (
    # -- content (enterprise) ---------------------------------------------------
    _op(
        "get_workramp_content_catalog",
        "GET",
        "/api/v1/content_catalog",
        "Read the content catalog",
        "Every content item of the instance: folder, library, path, type, name, link, created and last "
        "edited dates, last editor, original author, last assigned date and assignment count.",
        essential=True,
    ),
    _op(
        "list_workramp_item_folders",
        "GET",
        "/api/v1/item_folders",
        "List item folders",
        "The content folder tree (id, name, order, children, created and updated dates).",
    ),
    _op(
        "list_workramp_guides",
        "GET",
        "/api/v1/guides",
        "List guides",
        "Guides (courses): id, title, task and test question counts, tags, created and updated dates.",
        query=dict(_PAGING),
        paginated=True,
    ),
    _op(
        "list_workramp_paths",
        "GET",
        "/api/v1/paths",
        "List paths",
        "Paths (training series): id, name, description, unlock rules, created and updated dates.",
        query=dict(_PAGING),
        paginated=True,
    ),
    _op(
        "list_workramp_resources",
        "GET",
        "/api/v1/resources",
        "List resources",
        "Resources: id, name, description, created and updated dates.",
    ),
    _op(
        "list_workramp_scorms",
        "GET",
        "/api/v1/scorms",
        "List SCORM packages",
        "SCORM trainings: id, title, created date, time estimate in minutes.",
        query=dict(_PAGING),
        paginated=True,
    ),
    _op(
        "list_workramp_events",
        "GET",
        "/api/v1/events",
        "List events",
        "Events (instructor-led trainings) with their sessions and learners.",
        query={
            "session_start_date": {**_STR, "description": "Sessions starting on or after this date (YYYY-MM-DD)."},
            "session_end_date": {**_STR, "description": "Sessions ending on or before this date (YYYY-MM-DD)."},
            "exclude_groups": {"type": "boolean", "description": "Leave out the groups of each event."},
        },
    ),
    _op(
        "list_workramp_libraries",
        "GET",
        "/api/v1/universities",
        "List libraries",
        "Libraries (universities): id, name, published or not, private or not, folder, groups, dates.",
    ),
    _op(
        "get_workramp_library",
        "GET",
        "/api/v1/universities/{library_id}",
        "Read a library",
        "One library: published or not, private or not, folder, groups and users, dates.",
    ),
    _op(
        "list_workramp_certifications",
        "GET",
        "/api/v1/certifications",
        "List certifications",
        "Certifications of the enterprise.",
        query=dict(_PAGING),
        paginated=True,
    ),
    _op(
        "list_workramp_certification_awards",
        "GET",
        "/api/v1/certifications/{certification_id}/awards",
        "List the awards of a certification",
        "Who was awarded this certification, with the assignment that earned it and the date.",
    ),
    # -- people ------------------------------------------------------------------
    _op(
        "list_workramp_users",
        "GET",
        "/api/v1/users",
        "List users",
        "Users of the enterprise: id, name, email, admin, deleted, groups, managers, certifications, dates.",
        query={
            "email": {**_STR, "description": "Only the user with this email."},
            "name": {**_STR, "description": "Users whose name matches."},
            "includeDeleted": {"type": "boolean", "description": "Include deleted users."},
            "limit": {"type": "integer", "minimum": 1, "description": "Rows per page."},
            "page": {"type": "integer", "minimum": 1, "description": "Page number (1 = first)."},
        },
        essential=True,
    ),
    _op(
        "list_workramp_groups",
        "GET",
        "/api/v1/groups",
        "List groups",
        "Groups of the enterprise: id, name, created and updated dates.",
    ),
    _op(
        "list_workramp_group_users",
        "GET",
        "/api/v1/groups/{group_id}/users",
        "List the users of a group",
        "Members of one group with their managers and certifications.",
    ),
    _op(
        "list_workramp_user_certifications",
        "GET",
        "/api/v1/users/{user_id}/certifications",
        "List the certifications of a user",
        "Certifications awarded to one user, with the assignment that earned each and the date.",
    ),
    # -- assignments and progress ---------------------------------------------
    _op(
        "list_workramp_user_assignments",
        "GET",
        "/api/v1/users/{user_id}/assignments",
        "List the assignments of a user",
        "Every guide, path, challenge and SCORM assignment of one user: status, completion, score, due "
        "and completed dates.",
    ),
    _op(
        "list_workramp_guide_assignments",
        "GET",
        "/api/v1/guides/{guide_id}/assignments",
        "List the assignments of a guide",
        "Who is assigned this guide: status, completion percentage, score, due and completed dates.",
        query={"user_id": {**_STR, "description": "Only this user's assignment."}, **_PAGING},
        paginated=True,
    ),
    _op(
        "list_workramp_path_assignments",
        "GET",
        "/api/v1/paths/{path_id}/assignments",
        "List the assignments of a path",
        "Who is assigned this path: status, modules completed, completion percentage, due and completed dates.",
        query={"user_id": {**_STR, "description": "Only this user's assignment."}, **_PAGING},
        paginated=True,
    ),
    _op(
        "get_workramp_path_assignment",
        "GET",
        "/api/v1/path_assignments/{assignment_id}",
        "Read a path assignment",
        "One path assignment: status, modules completed, overdue days, first and last access.",
    ),
    _op(
        "list_workramp_challenge_assignments",
        "GET",
        "/api/v1/challenge/{challenge_id}",
        "List the assignments of a challenge",
        "The challenge (folder, dates) and who is assigned it: grade, completion and time spent.",
        query=dict(_PAGING),
        paginated=True,
    ),
    _op(
        "list_workramp_scorm_assignments",
        "GET",
        "/api/v1/scorm/{scorm_id}/assigned_users",
        "List the assignments of a SCORM package",
        "The SCORM package (folder, dates) and who is assigned it: completion, due and assigned dates.",
        query=dict(_PAGING),
        paginated=True,
    ),
    _op(
        "list_workramp_guide_assignments_in_range",
        "GET",
        "/api/v1/assignments/guide",
        "List guide assignments in a date range",
        "Guide assignments of every user created in a period, with the user, the guide and the progress.",
        query={**_EPOCH_RANGE, "guide_id": {**_STR, "description": "Only this guide."}, **_PAGING},
        paginated=True,
    ),
    _op(
        "list_workramp_path_assignments_in_range",
        "GET",
        "/api/v1/assignments/path",
        "List path assignments in a date range",
        "Path assignments of every user created in a period, with the user, the path and the progress.",
        query={**_EPOCH_RANGE, "path_id": {**_STR, "description": "Only this path."}, **_PAGING},
        paginated=True,
    ),
    _op(
        "list_workramp_webhook_subscriptions",
        "GET",
        "/api/v1/webhook_subscriptions",
        "List webhook subscriptions",
        "The enterprise's webhook subscriptions: name, URL and event types.",
    ),
    # -- customer academy ------------------------------------------------------------
    _op(
        "list_workramp_academy_trainings",
        "GET",
        f"{_ACAD}/trainings",
        "List academy trainings",
        "Trainings offered in the academy (courses, guides, SCORM): type, name, created date, estimate.",
        query={**_ACADEMY, **_PAGING},
        paginated=True,
        essential=True,
    ),
    _op(
        "get_workramp_academy_training",
        "GET",
        f"{_ACAD}/trainings/{{training_id}}",
        "Read an academy training",
        "One training of the academy: type, name, description, created date, estimate.",
        query=dict(_ACADEMY),
    ),
    _op(
        "list_workramp_academy_paths",
        "GET",
        f"{_ACAD}/paths",
        "List academy paths",
        "Paths available to learners in the academy: id, name, description, created date.",
        query={**_ACADEMY, **_PAGING},
        paginated=True,
    ),
    _op(
        "get_workramp_academy_path",
        "GET",
        f"{_ACAD}/paths/{{path_id}}/details",
        "Read an academy path with its content",
        "One academy path with each piece of content in it (type, order, dates).",
        query=dict(_ACADEMY),
    ),
    _op(
        "list_workramp_academy_path_enrollments",
        "GET",
        f"{_ACAD}/paths/{{path_id}}",
        "List the enrolments of an academy path",
        "Who is enrolled in this academy path: enrolment method, progress, completed date.",
        query={**_ACADEMY, **_PAGING},
        paginated=True,
    ),
    _op(
        "list_workramp_academy_path_progress",
        "GET",
        f"{_ACAD}/paths_users",
        "List academy path progress",
        "Every contact's progress on every academy path: path, contact, progress, completed date.",
        query={
            **_ACADEMY,
            "completed_only": {"type": "boolean", "description": "Only completed paths."},
            **_PAGING,
        },
        paginated=True,
    ),
    _op(
        "list_workramp_academy_contacts",
        "GET",
        f"{_ACAD}/users",
        "List academy contacts",
        "Academy learners (contacts): email, name, status, segments, created and last active dates.",
        query={
            **_ACADEMY,
            "name": {**_STR, "description": "Contacts whose name matches."},
            "email": {**_STR, "description": "Contacts whose email matches."},
            "exact_email": {**_STR, "description": "Only the contact with exactly this email."},
            "email_domain": {**_STR, "description": "Contacts of this email domain."},
            "status": {**_STR, "description": "Active or Deactivated."},
            **_PAGING,
        },
        paginated=True,
    ),
    _op(
        "get_workramp_academy_contact",
        "GET",
        f"{_ACAD}/users/{{contact_id}}",
        "Read an academy contact",
        "One academy contact: email, name, status, segments, registration fields, dates.",
        query=dict(_ACADEMY),
    ),
    _op(
        "list_workramp_academy_registrations",
        "GET",
        f"{_ACAD}/registrations",
        "List academy registrations",
        "Every registration of the academy: content, completion, score, pass status, due and completed dates.",
        query={**_ACADEMY, **_PAGING},
        paginated=True,
    ),
    _op(
        "list_workramp_academy_contact_registrations",
        "GET",
        f"{_ACAD}/users/{{contact_id}}/registrations",
        "List the registrations of an academy contact",
        "One contact's registrations: content, completion, score, pass status, dates.",
        query={**_ACADEMY, **_PAGING},
        paginated=True,
    ),
    _op(
        "list_workramp_academy_training_registrations",
        "GET",
        f"{_ACAD}/trainings/{{training_id}}/registrations",
        "List the registrations of an academy training",
        "Who registered for one training: completion, score, pass status, enrolment method, dates.",
        query={**_ACADEMY, **_PAGING},
        paginated=True,
    ),
    _op(
        "list_workramp_academy_certifications",
        "GET",
        f"{_ACAD}/certifications",
        "List academy certifications",
        "Certifications offered in the academy: name, description, awarded by, created date.",
        query={**_ACADEMY, **_PAGING},
        paginated=True,
    ),
    _op(
        "get_workramp_academy_certification",
        "GET",
        f"{_ACAD}/certifications/{{cert_id}}",
        "Read an academy certification and its holders",
        "One academy certification and who was awarded it, with progress and award date.",
        query={**_ACADEMY, **_PAGING},
    ),
    _op(
        "list_workramp_academy_awarded_certifications",
        "GET",
        f"{_ACAD}/awarded_certifications",
        "List awarded academy certifications",
        "Certifications awarded in the academy: certification, contact, award date.",
        query={
            **_ACADEMY,
            "start": {**_STR, "description": "Awarded on or after this date."},
            "end": {**_STR, "description": "Awarded on or before this date."},
            **_PAGING,
        },
        paginated=True,
    ),
    _op(
        "list_workramp_academy_contact_certifications",
        "GET",
        f"{_ACAD}/users/{{contact_id}}/awarded_certifications",
        "List the certifications of an academy contact",
        "Certifications awarded to one academy contact.",
        query={**_ACADEMY, **_PAGING},
        paginated=True,
    ),
    _op(
        "list_workramp_academy_events",
        "GET",
        f"{_ACAD}/events",
        "List academy events",
        "Academy events: title, published or not, live sessions and on-demand content counts, dates.",
        query={**_ACADEMY, **_PAGING},
        paginated=True,
    ),
    _op(
        "get_workramp_academy_event",
        "GET",
        f"{_ACAD}/events/{{event_id}}",
        "Read an academy event and its sessions",
        "One academy event, published or not, with its sessions (start and end times, links).",
        query={
            **_ACADEMY,
            "after": {**_STR, "description": "Sessions after this time."},
            "before": {**_STR, "description": "Sessions before this time."},
        },
    ),
    _op(
        "list_workramp_academy_event_attendees",
        "GET",
        f"{_ACAD}/events/{{event_id}}/attendees",
        "List the attendees of an academy event",
        "Who registered for or attended one academy event.",
        query={
            **_ACADEMY,
            "after": {**_STR, "description": "Sessions after this time."},
            "before": {**_STR, "description": "Sessions before this time."},
        },
    ),
    _op(
        "list_workramp_academy_webhook_subscriptions",
        "GET",
        f"{_ACAD}/webhook_subscriptions",
        "List academy webhook subscriptions",
        "The academy's webhook subscriptions: name, URL and event types.",
        query=dict(_ACADEMY),
    ),
    # -- writes (each asks a person) ---------------------------------------------------
    _op(
        "create_workramp_user",
        "POST",
        "/api/v1/users",
        "Create a user",
        "Create an enterprise user.",
        body={
            "email": {**_STR, "description": "Email of the user."},
            "name": {**_STR, "description": "Full name."},
            "isAdmin": {"type": "boolean", "description": "Make the user an admin."},
            "groups": {"type": "array", "items": {"type": "integer"}, "description": "Group ids to add them to."},
            "managers": {"type": "array", "items": {"type": "integer"}, "description": "Manager user ids."},
        },
        required=("email", "name"),
    ),
    _op(
        "update_workramp_user",
        "POST",
        "/api/v1/users/{user_id}",
        "Update a user",
        "Update an enterprise user's email, name, admin flag, deletion, managers or custom attributes.",
        body={
            "email": {**_STR, "description": "New email."},
            "name": {**_STR, "description": "New full name."},
            "isAdmin": {"type": "boolean", "description": "Admin or not."},
            "isDeleted": {"type": "boolean", "description": "Deactivate (true) or restore (false)."},
            "managerEmails": {"type": "array", "items": _STR, "description": "Manager emails."},
            "overwriteManagerEmails": {"type": "boolean", "description": "Replace the managers instead of adding."},
            "custom_attributes": {"type": "object", "description": "Custom attribute values by API name."},
        },
    ),
    _op(
        "add_workramp_user_to_group",
        "POST",
        "/api/v1/groups/{group_id}/users",
        "Add a user to a group",
        "Add one user to a group, optionally from a start date.",
        body={
            "userId": {"type": "integer", "description": "The user id."},
            "startDate": {**_STR, "description": "Membership start date (ISO 8601)."},
        },
        required=("userId",),
    ),
    _op(
        "assign_workramp_guide",
        "POST",
        "/api/v1/guides/{guide_id}/assignments",
        "Assign a guide",
        "Assign a guide to a user (by id or email) with an optional due date.",
        body={
            "userId": {"type": "integer", "description": "The user id (or give email)."},
            "email": {**_STR, "description": "The user's email (or give userId)."},
            **_DUE,
        },
    ),
    _op(
        "unassign_workramp_guide",
        "DELETE",
        "/api/v1/guide_assignments/{assignment_id}",
        "Unassign a guide",
        "Delete one guide assignment.",
    ),
    _op(
        "assign_workramp_path",
        "POST",
        "/api/v1/paths/{path_id}/assignments",
        "Assign a path",
        "Assign a path to a user (by id or email) with an optional due date.",
        body={
            "userId": {"type": "integer", "description": "The user id (or give email)."},
            "email": {**_STR, "description": "The user's email (or give userId)."},
            **_DUE,
        },
    ),
    _op(
        "unassign_workramp_path",
        "DELETE",
        "/api/v1/path_assignments/{assignment_id}",
        "Unassign a path",
        "Delete one path assignment.",
    ),
    _op(
        "assign_workramp_academy_path",
        "POST",
        f"{_ACAD}/paths/{{path_id}}/invite",
        "Assign an academy path to contacts",
        "Invite academy contacts (by email) to a path, with an optional due date.",
        query=dict(_ACADEMY),
        body={
            "userEmails": {"type": "array", "items": _STR, "description": "Contact emails."},
            "dueAt": {"type": "integer", "description": "Due date, epoch milliseconds."},
        },
        required=("userEmails",),
        form=True,
    ),
    _op(
        "assign_workramp_academy_training",
        "POST",
        f"{_ACAD}/trainings/{{training_id}}/invite",
        "Assign an academy training to contacts",
        "Invite academy contacts (by email) to a training, with an optional due date.",
        query=dict(_ACADEMY),
        body={
            "userEmails": {"type": "array", "items": _STR, "description": "Contact emails."},
            "trainingType": {**_STR, "description": "The training type (guide, scorm, resource...)."},
            "dueAt": {"type": "integer", "description": "Due date, epoch milliseconds."},
        },
        required=("userEmails",),
    ),
)


def operations() -> tuple[Operation, ...]:
    """The table, in its order."""
    return OPERATIONS


# -- answers --------------------------------------------------------------------


def _is_date_key(key: str) -> bool:
    low = key.lower()
    return low.endswith(("_at", "at", "date", "_time", "time")) or low in ("created", "updated", "timestamp")


def iso_dates(data: Any) -> Any:
    """*data* with every epoch-millisecond date under a date key written ISO 8601 UTC."""
    if isinstance(data, dict):
        out: dict[str, Any] = {}
        for key, value in data.items():
            if (
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and _is_date_key(str(key))
                and value >= _EPOCH_MS_FLOOR
            ):
                out[key] = datetime.fromtimestamp(value / 1000, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            else:
                out[key] = iso_dates(value)
        return out
    if isinstance(data, list):
        return [iso_dates(item) for item in data]
    return data


def render(title: str, data: Any) -> str:
    """A tool answer: the title, then the JSON (dates ISO 8601), cut at ``MAX_ANSWER_CHARS``."""
    if data is None:
        return title
    text = json.dumps(iso_dates(data), ensure_ascii=False, default=str, separators=(",", ":"))
    if len(text) > MAX_ANSWER_CHARS:
        text = (
            text[:MAX_ANSWER_CHARS]
            + f"... [cut at {MAX_ANSWER_CHARS} of {len(text)} characters: narrow with since / until or page]"
        )
    return f"{title}\n{text}"


def parse_when(value: Any) -> datetime | None:
    """An ISO 8601 date or time, or epoch seconds or milliseconds, as an aware UTC datetime."""
    if value is None or value == "" or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        seconds = value / 1000 if value >= _EPOCH_MS_FLOOR else value
        return datetime.fromtimestamp(seconds, tz=UTC)
    text = str(value).strip()
    if text.lstrip("-").replace(".", "", 1).isdigit():
        return parse_when(float(text))
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00").replace(" UTC", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


_UPDATED_KEYS = ("updated_at", "updatedAt", "lastEditedDate", "last_active_at")
_CREATED_KEYS = ("created_at", "createdAt", "createdDate", "date_assigned")


def row_date(row: Any) -> datetime | None:
    """The date a row is windowed on: its update date, else its creation date."""
    if not isinstance(row, dict):
        return None
    for key in (*_UPDATED_KEYS, *_CREATED_KEYS):
        when = parse_when(row.get(key))
        if when:
            return when
    return None


def window(rows: list[Any], since: datetime | None, until: datetime | None) -> list[Any]:
    """The rows dated within [since, until]; an undated row is kept."""
    if not since and not until:
        return rows
    kept = []
    for row in rows:
        when = row_date(row)
        if when is None or ((not since or when >= since) and (not until or when <= until)):
            kept.append(row)
    return kept


def _epoch_ms(value: Any) -> Any:
    when = parse_when(value)
    return int(when.timestamp() * 1000) if when else value


def _schema(op: Operation) -> dict[str, Any]:
    properties: dict[str, Any] = {}
    required = list(op.required)
    for name in op.path_params:
        if name == "academy_id":
            continue
        properties[name] = {**_STR, "description": f"The {name.replace('_', ' ')}."}
        required.append(name)
    properties.update(op.query)
    if op.academy:
        properties.update(_ACADEMY)
    properties.update(op.body)
    if op.listing:
        properties.update(_WINDOW if op.paginated else {k: v for k, v in _WINDOW.items() if k != "all_pages"})
    schema: dict[str, Any] = {"type": "object", "properties": properties, "additionalProperties": False}
    if required:
        schema["required"] = list(dict.fromkeys(required))
    return schema


def _description(op: Operation) -> str:
    text = f"WorkRamp: {op.summary} ({op.method} {op.path.replace('/api/v1', '')}). {op.description}"
    if op.write:
        text += " Write: a person approves each call."
    return text


# -- handlers -------------------------------------------------------------------------


def _make_handler(client: WorkRampClient, op: Operation) -> Callable[..., Awaitable[str]]:
    action = op.summary[0].lower() + op.summary[1:]

    async def handler(**kwargs: Any) -> str:
        path = op.path
        if op.academy:
            academy = str(kwargs.get("academy_id") or client.creds.academy_id or "").strip()
            if not academy:
                return (
                    f"Error: no academy id: pass academy_id or set 'Academy ID' on the {PROVIDER} integration "
                    "(the id in the admin console URL of the academy)."
                )
            path = path.replace("{academy_id}", seg(academy))
        for name in op.path_params:
            if name == "academy_id":
                continue
            value = kwargs.get(name)
            if value is None or str(value).strip() == "":
                return f"Error: {name} is required."
            path = path.replace("{" + name + "}", seg(value))
        skip = {"academy_id", "all_pages", "since", "until"}
        query = {name: kwargs[name] for name in op.query if name in kwargs and name not in skip}
        for key in ("start_time", "end_time", "due_date"):
            if key in query:
                query[key] = _epoch_ms(query[key])
        payload: Any = None
        if op.body:
            payload = {name: kwargs[name] for name in op.body if name in kwargs}
            if "dueDate" in payload:
                payload["dueDate"] = _epoch_ms(payload["dueDate"])
            if op.name in ("assign_workramp_guide", "assign_workramp_path") and not (
                payload.get("userId") or payload.get("email")
            ):
                return "Error: give userId or email."
        title = f"{PROVIDER}: {op.summary}"
        since, until = parse_when(kwargs.get("since")), parse_when(kwargs.get("until"))
        if op.write:
            resp, err = await client.request(
                op.method,
                path,
                action,
                params=query,
                body=None if op.form else payload,
                form=_form(payload) if op.form else None,
            )
            if err or resp is None:
                return err or f"Error: {PROVIDER} answered nothing while trying to {action}."
            return render(f"{title}: done.", resp.data)
        if op.paginated and kwargs.get("all_pages"):
            rows, truncated, err, first = await client.list_all(path, action, query)
            if rows is None:
                return err or render(title, first)
            if err and not rows:
                return err
            kept = window(rows, since, until)
            note = " (first 5,000 rows)" if truncated else ""
            if err:
                note += f" (stopped: {err})"
            return render(f"{title}: {len(kept)} of {len(rows)} rows{note}", kept)
        resp, err = await client.request("GET", path, action, params=query)
        if err or resp is None:
            return err or f"Error: {PROVIDER} answered nothing while trying to {action}."
        if since or until:
            rows, has_more = rows_of(resp.data)
            if rows is not None:
                kept = window(rows, since, until)
                more = " (more pages: all_pages=true)" if has_more else ""
                return render(f"{title}: {len(kept)} of {len(rows)} rows in the window{more}", kept)
        _, has_more = rows_of(resp.data)
        return render(f"{title}{' (more pages: page+1 or all_pages=true)' if has_more else ''}", resp.data)

    return handler


def _form(payload: dict[str, Any] | None) -> dict[str, Any]:
    """The urlencoded form of an academy path invite (``userEmails[]`` repeated)."""
    out: dict[str, Any] = {}
    for key, value in (payload or {}).items():
        out[f"{key}[]" if isinstance(value, list) else key] = value
    return out


# -- derived reads ------------------------------------------------------------------------

_CATALOG_PATH = "/api/v1/content_catalog"
#: Content types whose assignments ``get_workramp_content_progress`` reads, and where.
_PROGRESS_PATHS = {
    "guide": "/api/v1/guides/{id}/assignments",
    "path": "/api/v1/paths/{id}/assignments",
    "challenge": "/api/v1/challenge/{id}",
    "scorm": "/api/v1/scorm/{id}/assigned_users",
}


def _num(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _iso(when: datetime | None) -> str | None:
    return when.strftime("%Y-%m-%dT%H:%M:%SZ") if when else None


def summarize_catalog(
    items: list[dict[str, Any]],
    *,
    group_by: str = "folder",
    folder: str = "",
    item_type: str = "",
    since: datetime | None = None,
    until: datetime | None = None,
    academy_names: set[str] | None = None,
) -> dict[str, Any]:
    """The content catalog rolled up per folder (or per item): what is built, edited, assigned, live.

    ``academy_names`` (the trainings and paths an academy offers) marks an item
    as published to that academy when its name is among them.
    """
    folder_q = folder.strip().lower()
    type_q = item_type.strip().lower()
    groups: dict[str, dict[str, Any]] = {}
    rows: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("folderName") or "/")
        kind = str(item.get("itemType") or "unknown").lower()
        if folder_q and folder_q not in name.lower():
            continue
        if type_q and type_q != kind:
            continue
        edited = parse_when(item.get("lastEditedDate"))
        created = parse_when(item.get("createdDate"))
        assigned = parse_when(item.get("lastAssignedDate"))
        when = edited or created
        if when and ((since and when < since) or (until and when > until)):
            continue
        assignments = _num(item.get("numAssignments"))
        title = str(item.get("itemName") or "")
        live = None if academy_names is None else title.strip().lower() in academy_names
        row = {
            "folder": name,
            "library": item.get("universityName") or None,
            "path": item.get("pathName") or None,
            "type": kind,
            "name": title,
            "created": _iso(created),
            "last_edited": _iso(edited),
            "last_editor": item.get("lastEditor") or None,
            "author": item.get("originalAuthor") or None,
            "last_assigned": _iso(assigned),
            "assignments": assignments,
            "link": item.get("itemLink") or None,
        }
        if live is not None:
            row["in_academy"] = live
        rows.append(row)
        group = groups.setdefault(
            name,
            {
                "folder": name,
                "items": 0,
                "by_type": {},
                "never_assigned": 0,
                "assignments": 0,
                "first_created": None,
                "last_edited": None,
                "last_assigned": None,
            },
        )
        group["items"] += 1
        group["by_type"][kind] = group["by_type"].get(kind, 0) + 1
        group["assignments"] += assignments
        if assignments == 0:
            group["never_assigned"] += 1
        if live is not None:
            group["in_academy"] = group.get("in_academy", 0) + (1 if live else 0)
        for key, value, pick in (
            ("first_created", created, min),
            ("last_edited", edited, max),
            ("last_assigned", assigned, max),
        ):
            if value:
                current = parse_when(group[key])
                group[key] = _iso(pick(current, value) if current else value)
    if group_by == "item":
        rows.sort(key=lambda r: (r["folder"], r["last_edited"] or ""), reverse=False)
        return {"items": len(rows), "rows": rows}
    folders = sorted(groups.values(), key=lambda g: g["folder"])
    return {
        "items": len(rows),
        "folders": len(folders),
        "never_assigned": sum(g["never_assigned"] for g in folders),
        "by_folder": folders,
    }


def progress_of(rows: list[Any]) -> dict[str, Any]:
    """One content item's assignments rolled up: assigned, completed, in progress, overdue, dates."""
    counts = {"assigned": 0, "completed": 0, "in_progress": 0, "not_started": 0, "overdue": 0}
    last_completed: datetime | None = None
    first_assigned: datetime | None = None
    for raw in rows:
        if not isinstance(raw, dict):
            continue
        row = raw.get("path_assignment") or raw.get("guide_assignment") or raw
        counts["assigned"] += 1
        status = str(row.get("status") or "").lower()
        completed_at = parse_when(row.get("completed_at") or row.get("completedAt") or row.get("completion_date"))
        done = bool(row.get("is_completed") or row.get("isCompleted") or completed_at) or status == "completed"
        pct = row.get("completion_percentage", row.get("completionPercentage"))
        if done:
            counts["completed"] += 1
            if completed_at and (not last_completed or completed_at > last_completed):
                last_completed = completed_at
        elif status == "overdue" or row.get("is_overdue") or row.get("isOverdue"):
            counts["overdue"] += 1
        elif status == "in_progress" or (isinstance(pct, (int, float)) and pct > 0):
            counts["in_progress"] += 1
        else:
            counts["not_started"] += 1
        assigned = parse_when(row.get("created_at") or row.get("createdAt") or row.get("date_assigned"))
        if assigned and (not first_assigned or assigned < first_assigned):
            first_assigned = assigned
    rate = round(100 * counts["completed"] / counts["assigned"], 1) if counts["assigned"] else None
    return {
        **counts,
        "completion_rate_percent": rate,
        "first_assigned": _iso(first_assigned),
        "last_completed": _iso(last_completed),
    }


def _derived_tools(client: WorkRampClient, executor: CallableToolExecutor) -> list[ToolDefinition]:
    async def summarize(
        group_by: str = "folder",
        folder: str = "",
        item_type: str = "",
        since: str = "",
        until: str = "",
        academy_id: str = "",
    ) -> str:
        if group_by not in ("folder", "item"):
            return "Error: group_by is folder or item."
        resp, err = await client.request("GET", _CATALOG_PATH, "read the content catalog")
        if err or resp is None:
            return err or f"Error: {PROVIDER} answered nothing while reading the content catalog."
        items, _ = rows_of(resp.data)
        if items is None:
            return f"Error: {PROVIDER} answered a content catalog that is not a list."
        academy_names: set[str] | None = None
        academy = (academy_id or client.creds.academy_id or "").strip()
        notes = []
        if academy:
            academy_names = set()
            for suffix, label in (("trainings", "trainings"), ("paths", "paths")):
                rows, _, aerr, _first = await client.list_all(
                    f"/api/v1/academies/{seg(academy)}/{suffix}", f"list the academy {label}"
                )
                if aerr:
                    notes.append(f"academy {label} not read: {aerr.removeprefix('Error: ')}")
                for row in rows or []:
                    if isinstance(row, dict) and row.get("name"):
                        academy_names.add(str(row["name"]).strip().lower())
        summary = summarize_catalog(
            [item for item in items if isinstance(item, dict)],
            group_by=group_by,
            folder=folder,
            item_type=item_type,
            since=parse_when(since),
            until=parse_when(until),
            academy_names=academy_names,
        )
        if academy:
            summary["academy_id"] = academy
            summary["in_academy_rule"] = "an item is in_academy when an academy training or path has its name"
        if notes:
            summary["notes"] = notes
        return render(f"{PROVIDER}: content summary by {group_by}", summary)

    async def progress(content_type: str, content_id: str, since: str = "", until: str = "") -> str:
        kind = (content_type or "").strip().lower()
        template = _PROGRESS_PATHS.get(kind)
        if not template:
            return f"Error: content_type is one of {', '.join(_PROGRESS_PATHS)}."
        if not (content_id or "").strip():
            return "Error: content_id is required."
        path = template.replace("{id}", seg(content_id))
        rows, truncated, err, first = await client.list_all(path, f"list the assignments of the {kind}")
        if rows is None:
            rows = []
            if isinstance(first, dict) and isinstance(first.get("data"), dict):
                for value in first["data"].values():
                    if isinstance(value, list):
                        rows = value
        if err and not rows:
            return err
        kept = window(rows, parse_when(since), parse_when(until))
        result: dict[str, Any] = {"content_type": kind, "content_id": content_id, **progress_of(kept)}
        if truncated:
            result["note"] = "first 5,000 assignments only"
        if err:
            result["stopped"] = err
        return render(f"{PROVIDER}: progress of the {kind}", result)

    executor.register("get_workramp_content_summary", summarize)
    executor.register("get_workramp_content_progress", progress)
    return [
        ToolDefinition(
            name="get_workramp_content_summary",
            effects=Effects.READ,
            description=(
                "WorkRamp: what is built, edited, assigned and live, per folder or per item, from the content "
                "catalog: item counts by type, created, last edited and last assigned dates (ISO 8601 UTC), "
                "assignment counts, items never assigned; with an academy, whether each item is offered in it."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "group_by": {
                        "type": "string",
                        "enum": ["folder", "item"],
                        "description": "Roll up per folder or list items.",
                    },
                    "folder": {**_STR, "description": "Only folders whose path contains this text."},
                    "item_type": {
                        **_STR,
                        "description": "Only this type (guide, path, resource, challenge, scorm...).",
                    },
                    "since": {
                        **_STR,
                        "description": "Items last edited (else created) on or after this ISO 8601 date.",
                    },
                    "until": {
                        **_STR,
                        "description": "Items last edited (else created) on or before this ISO 8601 date.",
                    },
                    "academy_id": {
                        **_STR,
                        "description": "Academy to check what is live in; default: the integration's.",
                    },
                },
                "additionalProperties": False,
            },
            source=SOURCE,
            priority=0,
            read_only=True,
        ),
        ToolDefinition(
            name="get_workramp_content_progress",
            effects=Effects.READ,
            description=(
                "WorkRamp: one guide, path, challenge or SCORM package's assignments rolled up: assigned, "
                "completed, in progress, not started, overdue, completion rate, first assigned and last "
                "completed dates; every page read."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "content_type": {
                        "type": "string",
                        "enum": list(_PROGRESS_PATHS),
                        "description": "The type of content.",
                    },
                    "content_id": {**_STR, "description": "Its id (from the lists or the content catalog link)."},
                    "since": {
                        **_STR,
                        "description": "Assignments updated (else created) on or after this ISO 8601 date.",
                    },
                    "until": {
                        **_STR,
                        "description": "Assignments updated (else created) on or before this ISO 8601 date.",
                    },
                },
                "required": ["content_type", "content_id"],
                "additionalProperties": False,
            },
            source=SOURCE,
            priority=0,
            read_only=True,
        ),
    ]


#: What an operation does when its HTTP method does not say it.
_EFFECTS = {
    "unassign_workramp_guide": Effects.REMOVES,
    "unassign_workramp_path": Effects.REMOVES,
}


def build_operation_tools(client: WorkRampClient, executor: CallableToolExecutor) -> list[ToolDefinition]:
    """A tool for every operation of the table and the two summaries, handlers registered."""
    tools: list[ToolDefinition] = []
    for op in operations():
        executor.register(op.name, _make_handler(client, op))
        tools.append(
            ToolDefinition(
                name=op.name,
                effects=_EFFECTS.get(op.name, effects_of_method(op.method)),
                description=_description(op),
                input_schema=_schema(op),
                source=SOURCE,
                priority=0 if op.essential else (2 if op.write else 1),
                always_ask=op.write,
                read_only=not op.write,
            )
        )
    tools.extend(_derived_tools(client, executor))
    return tools
