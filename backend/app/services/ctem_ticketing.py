# SPDX-License-Identifier: Apache-2.0

"""Two-way ticketing sync for CTEM cases (#917): one contract, any case management system.

A CTEM case lives in the organization's own case management system without
leaving XTM One. The system is the one a ticket behaviour declares
(``services/ctem_ticket_behaviors.py``, #5258: one Default and one per team, each an
integration id, a project, and the ticket behaviour and eligibility
:class:`~app.services.organization.profile.TicketingSync`).

- :class:`TicketingAdapter` is the contract every provider implements:
  ``find`` (by correlation), ``create``, ``update``, ``comment``,
  ``read_status``. Jira (:class:`JiraAdapter`) and ServiceNow
  (:class:`ServiceNowAdapter`) ship here on their providers' HTTP helpers; a
  new provider registers one class in :data:`ADAPTERS`.
- A ticket the sync did not create keeps its description, its title, its fields and its
  status (#6448, ``services/ctem_ticket_ownership.py``): it only ever gets comments.
- :func:`ensure_ticket` is idempotent: a case carries one correlation key
  (:func:`correlation_of`), written on the ticket (Jira label, ServiceNow
  ``correlation_id``). A replayed ``ctem_case.opened``, a retried run or a
  second fleet read finds the ticket again instead of creating a second one.
- :func:`map_status` turns the system's status into a case ticket status
  (``open``, ``in_progress``, ``done``, ``cancelled``), the customer's
  ``status_map`` first, then the system's own categories.
- Every write lands on ``case.tickets`` through
  :func:`app.services.ctem_case_loop.record_ticket` with its sync record
  (``linked``, ``in_sync``, ``out_of_date`` since when, ``error`` with the
  reason and the one action that fixes it).

No model call. Design: ``dev-docs/ctem-ticketing.md``.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any, ClassVar, Protocol, cast

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent
from app.services import ctem_case_loop as case_loop
from app.services import ctem_gate_order
from app.services import ctem_ticket_ownership as ownership
from app.services.ctem_ticket_ownership import humanize

logger = logging.getLogger(__name__)

#: The correlation prefix written on every ticket the sync creates.
CORRELATION_PREFIX = "xtm-ctem-"
#: What the case shows when no ticketing is declared (never an error).
NOT_CONNECTED = "No ticketing connected"
#: The reason a demo copy (#3475) answers: no ticket is read, created or linked for it.
DEMO_CASE = "A demo case has no ticket"
#: Why :func:`adapter_for` built no adapter, each named by a code the Settings card acts on (#4899).
INTEGRATION_GONE = "the declared ticketing integration no longer exists"
NO_CREDENTIAL = "no credential could be resolved for the ticketing integration"
NO_JIRA_SITE = "the Jira integration has no site or token"
_OPTIONS_REASON_CODES = {
    NOT_CONNECTED: "not_connected",
    NO_CREDENTIAL: "not_authorized",
    NO_JIRA_SITE: "no_site",
    INTEGRATION_GONE: "integration_missing",
}
#: The settings page a case links to when no ticketing is declared or a sync failed: the CTEM case sync card of
#: CTEM > Cases > Configuration > Response, card Ticket behaviour (#5131, moved from Risk by #5151; #5224), read by
#: every CTEM reader, edited by administrators.
SETTINGS_PATH = "/ctem/cases/configuration/response?card=ticketing_targets"
#: Program defaults (doc 34 section 5), overridden by ``TicketingSync.priority_map``.
#: A Jira name is only sent when the project's priority scheme offers it
#: (:meth:`JiraAdapter.resolve_priority`): else the severity takes the scheme's
#: priority of the same rank (:data:`SEVERITY_RANK`), never a name Jira refuses (#2894).
DEFAULT_JIRA_PRIORITY = {"P1": "Highest", "P2": "High", "P3": "Medium"}
#: The rank of each severity in a priority scheme read highest first.
SEVERITY_RANK = {"P1": 0, "P2": 1, "P3": 2}
DEFAULT_SERVICENOW_URGENCY = {"P1": "1", "P2": "2", "P3": "3"}


#: The stable code of each fix a sync failure names (``sync.fix_code``): the UI
#: says the fix in the reader's language from it (case-ticket.tsx), never from
#: the English ``fix`` sentence, which stays for agents and logs.
FIX_CODES = (
    "check_integration",
    "reconnect_jira",
    "map_jira_status",
    "choose_servicenow_table",
    "check_servicenow_credentials",
    "relink_case",
    "fix_ticketing_project",
    "grant_jira_create_permission",
    "fix_ticketing_field",
)

#: The fixes a settings save refuses on (``target_problem``, #2887): the target is
#: wrong, not the connection. A credential or a network failure never blocks a save.
TARGET_FIX_CODES = frozenset({"fix_ticketing_project", "grant_jira_create_permission"})


def jira_failure(status: int | None, message: str) -> TicketingError:
    """The typed failure of a Jira call (#2887): a missing project, a missing permission, or the connection.

    404, and a 400 that names the project ("valid project is required", "project ...
    doesn't exist"), mean the project (or the issue in it) cannot be read; 403 a
    permission the integration's account lacks; 401, a transport failure and any
    other answer keep ``reconnect_jira``.
    """
    text = message or "Jira did not answer"
    if status == 404 or (status == 400 and "project" in text.lower()):
        return TicketingError(
            text,
            fix="fix the ticketing project in Settings: it does not exist or cannot be read",
            fix_code="fix_ticketing_project",
        )
    if status == 403:
        return TicketingError(
            text,
            fix="grant the Jira integration's account the permission to create issues in the ticketing project",
            fix_code="grant_jira_create_permission",
        )
    return TicketingError(text, fix="reconnect the Jira integration", fix_code="reconnect_jira")


@dataclass(frozen=True)
class TargetCheck:
    """Whether the declared ticketing target can take tickets (#2887).

    ``ok`` is ``None`` when the system could not be reached: nothing to judge.
    """

    ok: bool | None
    problem: str = ""
    fix_code: str = ""


class TicketingError(Exception):
    """A sync step the system refused; ``fix`` names the one action that fixes it, ``fix_code`` its stable code."""

    def __init__(
        self,
        message: str,
        fix: str = "check the ticketing integration in Settings",
        fix_code: str = "check_integration",
        fields: Sequence[str] = (),
    ):
        super().__init__(message)
        self.fix = fix
        self.fix_code = fix_code if fix_code in FIX_CODES else "check_integration"
        #: The fields the system refused, when it named them (a Jira 400 ``errors``), #4483.
        self.fields = tuple(fields)


@dataclass(frozen=True)
class TicketDraft:
    """What a ticket carries, built from the case and the settings (:func:`draft_of`)."""

    title: str
    description: str
    correlation: str
    priority: str = ""
    due_date: str = ""
    labels: tuple[str, ...] = ()
    record_type: str = ""
    link: str = ""
    #: The case severity the priority was mapped from (``P1``..``P3``), so an
    #: adapter can map it again onto the scheme the target accepts.
    severity: str = ""
    #: Jira project fields set for this severity (``TicketingSync.field_map``, #4483): (field id, value).
    fields: tuple[tuple[str, str], ...] = ()
    #: The Jira accountId a new ticket is assigned to (``TicketingSync.assignee``, #4483).
    assignee: str = ""
    #: #5410: the case SLA was already past when the draft was built: ``due_date`` is now plus the
    #: breached lead, set at create only; an update never sends it, so a ticket's due date never slides.
    due_breached: bool = False


@dataclass(frozen=True)
class RemoteTicket:
    """A ticket as the system reports it."""

    key: str
    url: str
    status: str
    #: The system's own status name, kept for the case display.
    external_status: str = ""
    #: The ticket's priority as the system names it (Jira priority, ServiceNow urgency), #3079.
    priority: str = ""
    #: The mapped fields (or ``assignee``) the system refused, the ticket written without them (#4483).
    refused: tuple[str, ...] = ()
    #: The ticket's title as the system holds it now (#6695), ``""`` when the answer does not carry it.
    title: str = ""


class TicketingAdapter(Protocol):
    """The contract of a ticketing provider (``dev-docs/ctem-ticketing.md`` section 2)."""

    provider: ClassVar[str]

    async def find(self, correlation: str) -> RemoteTicket | None: ...

    async def create(self, draft: TicketDraft) -> RemoteTicket: ...

    async def update(self, key: str, draft: TicketDraft, *, status: str | None = None) -> RemoteTicket: ...

    async def comment(self, key: str, text: str) -> None: ...

    async def read_status(self, key: str) -> RemoteTicket: ...


# --- Pure rules ---------------------------------------------------------------


def correlation_of(case: CtemCase) -> str:
    """The case's stable correlation key, the same on every run and replay."""
    return f"{CORRELATION_PREFIX}{uuid.UUID(str(case.id)).hex[:16]}"


#: Why an agent's ``create`` opened nothing (#2901): the stable code and the sentence the answer carries.
#: #5149: no settings rule opens or keeps a ticket by itself any more; the agent proposes it through the
#: Mobilize gate at any case stage, and a person opens it from the case page.
REFUSED_DAILY_CAP = "daily_cap_reached"
#: #4904: the ticketing eligibility policy leaves no member to list, or no remediation step under ``require_steps``.
REFUSED_POLICY_NO_ASSET = "policy_no_eligible_asset"
REFUSED_POLICY_NO_STEPS = "policy_no_steps"
#: #4904: the reason of the case note a person's create over the policy writes.
POLICY_OVERRIDE_REASON = "ticketing policy #4904: a person opened the ticket the policy keeps"
_KEPT = "The case keeps its Mobilize decision; nothing is lost."


async def policy_refusal(
    db: AsyncSession, case: CtemCase, sync: Any, *, steps: Sequence[str] = (), now: datetime
) -> dict[str, str] | None:
    """Whether the eligibility policy of the ticketing settings keeps the ticket of *case* (#4904), else ``None``.

    ``require_steps`` and no remediation step: ``policy_no_steps``. An asset rule
    (``max_asset_age_days``, ``require_enabled_owner``, ``require_managed``) that sets apart every
    member of a patch case: ``policy_no_eligible_asset``, the reasons counted. Every rule off
    (the default): ``None`` and nothing is read.
    """
    if getattr(sync, "require_steps", False) and not [s for s in steps if str(s or "").strip()]:
        return {
            "code": REFUSED_POLICY_NO_STEPS,
            "reason": (
                "the organization's ticketing policy asks remediation steps on every ticket and the case has none "
                f"approved: kept for a person, who adds the steps or opens it from the case. {_KEPT}"
            ),
        }
    from app.services import ctem_case_versions

    if not ctem_case_versions.policy_active(sync):
        return None
    scope = await ctem_case_versions.ticket_scope(db, case, policy=sync, now=now)
    if not scope or scope["names"] or int(scope["more"] or 0) or not scope.get("apart"):
        return None
    counts: dict[str, int] = {}
    for entry in scope["apart"]:
        counts[entry["reason"]] = counts.get(entry["reason"], 0) + 1
    why = ", ".join(f"{n} {reason}" for reason, n in sorted(counts.items()))
    return {
        "code": REFUSED_POLICY_NO_ASSET,
        "reason": (
            f"the organization's ticketing policy leaves no affected asset to list ({why}): "
            f"kept for a person, who opens it from the case. {_KEPT}"
        ),
    }


def _note_policy_override(db: AsyncSession, case: CtemCase, refused: Mapping[str, str], now: datetime) -> None:
    """#4904: one case note when a person opens the ticket the policy would keep, its code and reason."""
    db.add(
        CtemCaseEvent(
            case_id=case.id,
            actor="system",
            kind="note",
            at=now,
            to_value=f"{refused['code']}: {refused['reason']}"[: case_loop.COLUMN_MAX],
            reason=POLICY_OVERRIDE_REASON,
        )
    )


def day_window(now: datetime) -> tuple[datetime, datetime]:
    """The UTC day *now* falls in, the window of ``max_tickets_per_day``: its start and its reset time."""
    start = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    return start, start + timedelta(days=1)


async def tickets_opened_since(db: AsyncSession, organization_id: Any, integration: str, since: datetime) -> int:
    """How many case tickets of *integration* the organization's cases got since *since* (first ``ticket`` events)."""
    from sqlalchemy import func, select

    found = await db.execute(
        select(func.count())
        .select_from(CtemCaseEvent)
        .join(CtemCase, CtemCase.id == CtemCaseEvent.case_id)
        .where(
            CtemCase.organization_id == organization_id,
            CtemCaseEvent.kind == "ticket",
            CtemCaseEvent.from_value.is_(None),
            CtemCaseEvent.at >= since,
            CtemCaseEvent.evidence.like(f"{integration}:%"),
        )
    )
    return int(found.scalar() or 0)


async def cap_refusal(
    db: AsyncSession, case: CtemCase, sync: Any, *, integration: str, now: datetime
) -> dict[str, str] | None:
    """The refusal of an agent's ticket once ``max_tickets_per_day`` is reached (#2901), ``None`` under the cap."""
    cap = getattr(sync, "max_tickets_per_day", None)
    if not cap:
        return None
    start, resets = day_window(now)
    if await tickets_opened_since(db, case.organization_id, integration, start) < cap:
        return None
    return {
        "code": REFUSED_DAILY_CAP,
        "reason": (
            f"the organization's ticketing settings allow {cap} new tickets a day and the cap is reached: "
            f"kept until {resets.isoformat()}; a create call after that time opens it. {_KEPT}"
        ),
        "resets_at": resets.isoformat(),
    }


#: The names of a ticket closed without the work done (#4935): a status or a resolution matching one maps to
#: ``cancelled`` before the system's own category, so a Jira "Done" with resolution "Won't Do" is never ``done``.
_CANCEL_NAMES: tuple[str, ...] = (
    "cancel",
    "won't do",
    "won\u2019t do",
    "wont do",
    "reject",
    "declin",
    "duplicate",
)
#: Status categories each system reports, in order: the first name that matches wins.
_CATEGORY_STATUS: tuple[tuple[str, str], ...] = (
    *((needle, "cancelled") for needle in _CANCEL_NAMES),
    ("done", "done"),
    ("resolved", "done"),
    ("closed", "done"),
    ("complete", "done"),
    ("progress", "in_progress"),
    ("hold", "in_progress"),
    ("review", "in_progress"),
)
#: Jira status category keys (``statusCategory.key``).
_JIRA_CATEGORY = {"new": "open", "indeterminate": "in_progress", "done": "done"}
#: ServiceNow ``state`` numbers read, per table: each table numbers its states its own way
#: (a change_request closes at 3 and cancels at 4, a problem resolves at 106).
_SERVICENOW_STATES: dict[str, dict[str, str]] = {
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
_SERVICENOW_STATE_OF: dict[str, dict[str, str]] = {
    "incident": {"open": "1", "in_progress": "2", "done": "6", "cancelled": "8"},
    "change_request": {"open": "-5", "in_progress": "-1", "done": "3", "cancelled": "4"},
    "problem": {"open": "101", "in_progress": "104", "done": "106", "cancelled": "107"},
}
#: The ServiceNow tables the sync knows; another table is refused at settings save.
SERVICENOW_TABLES: tuple[str, ...] = tuple(_SERVICENOW_STATES)


def is_cancel_name(name: str) -> bool:
    """Whether a status or resolution *name* says the ticket was closed without the work done (#4935)."""
    lowered = (name or "").strip().lower()
    return bool(lowered) and any(needle in lowered for needle in _CANCEL_NAMES)


def map_status(
    name: str,
    *,
    status_map: dict[str, str] | None = None,
    category: str = "",
    table: str = "",
    resolution: str = "",
    resolution_map: dict[str, str] | None = None,
) -> str:
    """The case ticket status of a system status *name*: the customer maps, then the cancel names, then the
    category, then the name.

    *table* is the ServiceNow table whose state numbers *name* is read with (``incident`` when empty).
    *resolution* is the Jira resolution (#4935): ``resolution_map`` reads it after ``status_map``; a
    resolution named like Won't Do, Cancelled, Declined or Duplicate maps to ``cancelled`` unless the
    ticket is in a ``new`` or ``indeterminate`` category (a resolution left on an open issue). A status
    named that way maps to ``cancelled`` whatever its category.
    """
    raw = (name or "").strip()
    for key, value in (status_map or {}).items():
        if key.strip().lower() == raw.lower() and value in case_loop.TICKET_STATUSES:
            return value
    closed = category not in ("new", "indeterminate")
    resolved = (resolution or "").strip()
    if resolved and closed:
        for key, value in (resolution_map or {}).items():
            if key.strip().lower() == resolved.lower() and value in case_loop.TICKET_STATUSES:
                return value
    if is_cancel_name(raw) or (closed and is_cancel_name(resolved)):
        return "cancelled"
    if category in _JIRA_CATEGORY:
        return _JIRA_CATEGORY[category]
    states = _SERVICENOW_STATES.get(table or "incident", {})
    if raw in states:
        return states[raw]
    lowered = raw.lower()
    for needle, status in _CATEGORY_STATUS:
        if needle in lowered:
            return status
    return "open"


#: The heading of the remediation steps a person approved at the case's Mobilize gate (#4801).
STEPS_HEADING = "### Remediation steps (approved at Mobilize)"
#: #6637: the heading of steps no person approved (:class:`ProposedSteps`).
PROPOSED_STEPS_HEADING = "### Remediation steps"
#: The most steps a ticket lists, and the longest step kept (#4801).
MAX_STEPS = 30
MAX_STEP_CHARS = 1000
#: The description length each system takes (#4801): Jira's text field holds 32,767 characters,
#: ServiceNow's ``description`` column 4,000 by default. Only the steps are cut to fit.
DESCRIPTION_LIMITS = {"jira": 32000, "servicenow": 4000}
#: #6608: the most pages of a Jira issue's history read; a longer one proves nothing.
MAX_HISTORY_PAGES = 10
#: The line that replaces the steps a description has no room for; the case link stays below it.
STEPS_CUT_LINE = "The remaining steps are on the case."
#: #6608: what stands for the approved steps when the description has no room for one of them.
STEPS_ON_CASE_LINE = "The approved steps are on the case."
PROPOSED_STEPS_ON_CASE_LINE = "The steps are on the case."
_STEP_MARK = re.compile(r"^\s*(?:[-*\u2022]|\d{1,3}[.)])\s+")


class ProposedSteps(list[str]):
    """Steps the caller gave and no person approved (#6637): a ticket lists them without saying they were approved.

    Any other sequence of steps is an approved plan. Kept on the sync record as ``plan_proposed`` and
    ``undelivered_proposed``, and on a pending creation as ``steps_proposed``; a ticket recorded before has none.
    """


def _as_plan(steps: list[str], proposed: object) -> list[str]:
    """*steps* read back from a record, as :class:`ProposedSteps` when it says no person approved them (pure)."""
    return ProposedSteps(steps) if proposed else steps


def _plan_record(steps: Sequence[str]) -> dict[str, Any]:
    """What a sync record keeps of the *steps* its ticket was written with (#6005, #6637) (pure)."""
    return {"plan_steps": list(steps) or None, "plan_proposed": isinstance(steps, ProposedSteps) or None}


def _owed_record(steps: Sequence[str]) -> dict[str, Any]:
    """What a sync record keeps of the *steps* the ticketing system refused (#6448, #6637) (pure)."""
    return {"undelivered_steps": list(steps), "undelivered_proposed": isinstance(steps, ProposedSteps) or None}


def clean_steps(raw: Any) -> list[str]:
    """The remediation steps of *raw* in order (#4801): a list of strings, or one text with a step per line.

    A leading bullet or number is dropped (the ticket numbers them again), blanks are left out,
    each step is cut at :data:`MAX_STEP_CHARS` and the list at :data:`MAX_STEPS`. Anything else: none.
    :class:`ProposedSteps` stay so.
    """
    if isinstance(raw, str):
        items: list[Any] = raw.splitlines()
    elif isinstance(raw, list | tuple):
        items = list(raw)
    else:
        return []
    out: list[str] = []
    for item in items:
        if not isinstance(item, str):
            continue
        text = " ".join(_STEP_MARK.sub("", item).split())
        if text:
            out.append(text[:MAX_STEP_CHARS])
    return _as_plan(out[:MAX_STEPS], isinstance(raw, ProposedSteps))


def _steps_lines(steps: Sequence[str], room: int) -> list[str]:
    """The steps section in *room* characters (newlines counted): heading, numbered steps, the cut line.

    A step that does not fit is cut, and the cut line says the rest is on the case; no room
    for the heading and one step leaves the section out.
    """
    if not steps:
        return []
    heading = PROPOSED_STEPS_HEADING if isinstance(steps, ProposedSteps) else STEPS_HEADING
    out = [heading]
    used = len(heading) + 1
    reserve = len(STEPS_CUT_LINE) + 2
    for number, step in enumerate(steps, 1):
        line = f"{number}. {step}"
        last = number == len(steps)
        if used + len(line) + 1 + (0 if last else reserve) <= room:
            out.append(line)
            used += len(line) + 1
            continue
        left = room - used - reserve - 1
        if left >= 40:
            out.append(line[: left - 3].rstrip() + "...")
        if len(out) == 1:
            return []
        # #5688: the cut sentence is its own paragraph, never folded into the last step.
        out += ["", STEPS_CUT_LINE]
        return out
    return out


#: #5410: the business days a ticket opened after its case's SLA is breached gets, by default.
DEFAULT_BREACHED_LEAD_DAYS = 2


def add_business_days(day: date, days: int) -> date:
    """*day* plus *days* business days (Monday to Friday); 0 keeps *day*, a weekend day moves to Monday."""
    while day.weekday() >= 5:
        day += timedelta(days=1)
    left = max(int(days), 0)
    while left:
        day += timedelta(days=1)
        if day.weekday() < 5:
            left -= 1
    return day


def ticket_due(case: CtemCase, sync: Any, now: datetime) -> tuple[str, str, bool]:
    """The ticket due date, the description's SLA line and whether the SLA is already breached (#5410).

    ``due_date_from_sla`` off or no SLA: no due date and no line. An SLA still ahead: its date.
    An SLA already past: *now* plus ``breached_lead_days`` business days, the line naming the
    original date and "breached", so the ticket never lands overdue in the receiving queue.
    """
    sla = case.sla_due_at
    if not getattr(sync, "due_date_from_sla", True) or sla is None:
        return "", "", False
    if sla.tzinfo is None:
        sla = sla.replace(tzinfo=UTC)
    original = sla.date().isoformat()
    if sla >= now:
        return original, f"Due (SLA): {original}", False
    lead = getattr(sync, "breached_lead_days", DEFAULT_BREACHED_LEAD_DAYS)
    lead = DEFAULT_BREACHED_LEAD_DAYS if lead is None else lead
    due = add_business_days(now.astimezone(UTC).date(), lead).isoformat()
    return due, f"Due (SLA): {original} (breached)", True


#: The sections of every CTEM ticket body (#5541, #5688), the same on GitHub, Jira and ServiceNow.
#: The body is written once in Markdown and rendered per tracker: Markdown on GitHub, ADF on Jira
#: (:func:`app.integrations.providers.jira._common.markdown_to_adf`), plain text on ServiceNow
#: (:func:`markdown_to_plain`).
WHY_HEADING = "## Why"
STEPS_SECTION_HEADING = "## Steps"
ASSETS_SECTION_HEADING = "## Affected assets"
DONE_WHEN_HEADING = "## Done when"
DONE_WHEN_LINE = "The fix is applied on every affected asset; XTM One re-tests it and closes the case."
#: #6608: the done condition of a ticket with approved steps, true when they are cut or only on the case.
STEPS_DONE_LINE = "The approved steps are done; XTM One then checks the case again."
PROPOSED_STEPS_DONE_LINE = "The steps are done; XTM One then checks the case again."
LINKS_HEADING = "## Links"
#: The link text of the case page on every ticket and comment (#5688).
CASE_LINK_TEXT = "Open the case in XTM One"
#: The footer line naming the correlation (#5688): XTM One also finds the ticket by its label.
REFERENCE_PREFIX = "XTM One reference: "
_TITLE_TOKEN = re.compile(r"[^\w.-]+")


def reference_line(correlation: str) -> str:
    """The footer of a ticket body (#5688): the correlation as inline code, which the label also carries."""
    return f"{REFERENCE_PREFIX}`{correlation}`"


def case_url(base_url: str, case_id: object) -> str:
    """The public URL of a case page (#5688): ``<FRONTEND_URL><BASE_PATH>/ctem/cases/<id>``, ``""`` without a base.

    The app route is ``/ctem/cases/:id`` (``work_item_ctem_case.case_path``); the only prefix is the
    deployment's ``BASE_PATH``, added once when the base URL does not already carry it.
    """
    from app.core.base_path import public_url

    return public_url(base_url, f"/ctem/cases/{case_id}") if base_url and case_id else ""


def link_text(text: str) -> str:
    """*text* safe as Markdown link text (#5688): ``[`` and ``]`` escaped, so a ``[CVE-...]`` title keeps its link."""
    return str(text).replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")


def md_link(text: str, url: str) -> str:
    """``[text](url)`` with *text* escaped (:func:`link_text`), the bare *text* without a URL (pure, #5688)."""
    return f"[{link_text(text)}]({url})" if url else str(text)


def asset_url(base_url: str, asset_id: object) -> str:
    """The public URL of an inventory asset page (#5688): ``<FRONTEND_URL><BASE_PATH>/ctem/inventory/assets/<id>``."""
    from app.core.base_path import public_url

    return public_url(base_url, f"/ctem/inventory/assets/{asset_id}") if base_url and asset_id else ""


def case_reference(case: CtemCase, base_url: str = "") -> str:
    """The case as a comment names it (#5688): its title, linked to its page when the URL is known."""
    title = " ".join(str(case.title or "").split()) or "CTEM case"
    link = case_url(base_url, case.id)
    return f"the CTEM case {md_link(title, link)}" if link else f'the CTEM case "{title}"'


_PLAIN_LINK = re.compile(r"\[((?:\\.|[^\]\\\n])+)\]\((https?://[^)\s]+)\)")
_ESCAPED = re.compile(r"\\([\[\]\\])")
_PLAIN_HEADING = re.compile(r"^#{1,6}\s+(.*)$")


def markdown_to_plain(text: str) -> str:
    """A ticket body or comment as plain text (#5688), for a tracker whose field is not rich text (ServiceNow).

    Headings in capitals, links as ``text: URL``, bold and code marks and code fences dropped,
    lists kept as written. Never longer than *text*, so the description limits still hold.
    """
    out: list[str] = []
    for line in (text or "").split("\n"):
        if line.strip().startswith("```"):
            continue
        heading = _PLAIN_HEADING.match(line)
        if heading:
            line = heading.group(1).upper()
        line = _PLAIN_LINK.sub(lambda m: f"{_ESCAPED.sub(r'\1', m.group(1))}: {m.group(2)}", line)
        line = line.replace("**", "").replace("`", "")
        out.append(line)
    return "\n".join(out)


#: #6695: the longest title each tracker takes, cut before the title is compared with the one last written.
TITLE_LIMITS = {"servicenow": 160}
TITLE_LIMIT = 250


def title_limit(provider: str) -> int:
    """How long a ticket title may be on *provider* (#6695, pure)."""
    return TITLE_LIMITS.get(provider, TITLE_LIMIT)


def _same_title(one: object, other: object) -> bool:
    """Whether two titles are the same one, a difference of spaces aside (#6695, pure)."""
    return " ".join(str(one or "").split()) == " ".join(str(other or "").split())


def ticket_title(case_title: str, limit: int = TITLE_LIMIT) -> str:
    """The ticket title of a case (#5541): the case title, without a tail that repeats its host (pure).

    ``Close the exposure of kibana.x: kibana.x answers on 80/tcp`` becomes ``Close the exposure of
    kibana.x``: the part after the first ``: `` is dropped when it opens with a word the head already
    holds. The severity is the ticket's priority, never a title prefix. Cut to *limit* (:func:`title_limit`).
    """
    title = " ".join(str(case_title or "").split())
    head, sep, tail = title.partition(": ")
    if not sep or not head or not tail:
        return title[:limit].rstrip()
    first = _TITLE_TOKEN.sub("", tail.split(" ", 1)[0]).casefold().strip(".-")
    words = {_TITLE_TOKEN.sub("", w).casefold().strip(".-") for w in head.split()}
    return (head if len(first) >= 3 and first in words else title)[:limit].rstrip()


def unsent_priority_reason(draft: TicketDraft) -> str:
    """Why *draft* carries no priority to send (pure, #5645), ``""`` when it carries one."""
    if draft.priority:
        return ""
    if not draft.severity:
        return "the case has no severity and no shown priority to derive one from"
    return f"no priority is mapped for the severity {draft.severity}"


#: #5645: the providers whose tickets carry no priority at all (a GitHub issue): nothing to report unsent.
PRIORITYLESS_PROVIDERS = frozenset({"github"})


def priority_not_sent(adapter: Any, draft: TicketDraft) -> str:
    """Why the ticket *adapter* just created from *draft* went without a priority (#5645), ``""`` when one went.

    The adapter's own reason when it resolves the priority against the target's scheme (Jira's
    :attr:`JiraAdapter.priority_unsent`); else the draft's (:func:`unsent_priority_reason`). A
    provider with no priority field (:data:`PRIORITYLESS_PROVIDERS`) answers ``""``.
    """
    if str(getattr(adapter, "provider", "")) in PRIORITYLESS_PROVIDERS:
        return ""
    reason = getattr(adapter, "priority_unsent", None)
    return str(reason) if reason is not None else unsent_priority_reason(draft)


#: #5645: the basis a ticket names when its severity comes from the case's shown priority, not the loop.
SHOWN_PRIORITY_BASIS = "default policy"


def ticket_severity(severity: str | None, shown_priority: str = "") -> tuple[str, str]:
    """The ticket severity of a case and its basis (pure, #5645): ``("", "")`` when none can be derived.

    The loop severity when set (basis ``""``); else the severity of the priority the case page
    shows (``critical`` P1, ``high`` P2, ``medium`` and ``low`` P3, the scope gate's own mapping),
    with the basis :data:`SHOWN_PRIORITY_BASIS`.
    """
    from app.services.ctem_cases_store import PRIORITY_SEVERITY

    if severity:
        return str(severity), ""
    derived = PRIORITY_SEVERITY.get(str(shown_priority or "").strip().casefold(), "")
    return (derived, SHOWN_PRIORITY_BASIS) if derived else ("", "")


def draft_of(
    case: CtemCase,
    sync: Any,
    *,
    base_url: str = "",
    provider: str = "jira",
    preconditions: Sequence[str] = (),
    assets: tuple[Sequence[str], int] | None = None,
    steps: Sequence[str] = (),
    now: datetime | None = None,
    shown_priority: str = "",
    steps_room: int | None = None,
) -> TicketDraft:
    """The ticket of *case*: mapped title, description, priority, due date, labels and the link back.

    *preconditions* are the owner checks of the remediation option chosen (#2947), written
    before the approved steps so whoever works the ticket reads them first. *assets* (#4331) are the
    affected asset names of a patch case and how many more, the case page's affected set
    (``ctem_case_versions.ticket_assets``): a member no affected product runs on is never listed.
    *steps* (#4801) are the remediation steps a person approved at the case's Mobilize gate,
    written numbered under :data:`STEPS_HEADING` after the preconditions and before the header
    lines; only they are cut to the provider's description limit, the case link always kept.
    #6608: they are then the only instruction of the ticket. The Fix line (the case's ``remediation_kind``,
    which its trigger suggested before anyone decided) is left out, a ``fixed_version`` stays as a target
    version, the done condition is :data:`STEPS_DONE_LINE`, and with no room for one step
    :data:`STEPS_ON_CASE_LINE` says where they are. #6637: :class:`ProposedSteps` are written the same way under
    lines that do not say a person approved them.
    The due date follows :func:`ticket_due` (#5410): never a date already past.
    #5645: a case with no loop severity takes the severity of its *shown_priority* (the priority the
    case page shows, :func:`ctem_cases_view.case_priority`), so the priority, the body line and the
    ``field_map`` fields follow it, and the body names that basis.
    *steps_room* (#6448) cuts the steps shorter than the provider's limit: the share of one case on a shared ticket.
    """
    link = case_url(base_url, case.id)
    severity, basis = ticket_severity(case.severity, shown_priority)
    custom = dict(getattr(sync, "priority_map", {}) or {})
    defaults = DEFAULT_SERVICENOW_URGENCY if provider == "servicenow" else DEFAULT_JIRA_PRIORITY
    priority = custom.get(severity) or defaults.get(severity, "")
    due, due_line, breached = ticket_due(case, sync, now or datetime.now(UTC))
    # #5541, #5688: one Markdown body on every tracker (rendered per tracker by its adapter): a summary
    # line, Why / Steps / Affected assets / Done when / Links, the correlation as the footer.
    summary = [f"**Severity:** {severity or 'not set'}" + (f" ({basis})" if severity and basis else "")]
    if due_line:
        summary.append(due_line)
    summary.append(f"**Trigger:** {humanize(case.trigger_path)}")
    lines = [" | ".join(summary), "", WHY_HEADING, "", " ".join(str(case.title or "").split()), ""]
    lines += [STEPS_SECTION_HEADING, ""]
    if not steps:
        fix = ownership.fix_words(case.remediation_kind)
        lines += [f"**Fix:** {fix}" + (f" to `{case.fixed_version}`" if case.fixed_version else ""), ""]
    elif case.fixed_version:
        lines += [f"**Target version:** `{case.fixed_version}`", ""]
    if preconditions:
        lines += ["**Before applying** (required by the organization): " + "; ".join(preconditions), ""]
    steps_at = len(lines)
    if assets is not None and assets[0]:
        names, more = assets
        lines += [ASSETS_SECTION_HEADING, "", *(f"- {name}" for name in names)]
        if more:
            lines.append(f"- and {more} more (listed on the case)")
        lines.append("")
    proposed = isinstance(steps, ProposedSteps)
    steps_done = PROPOSED_STEPS_DONE_LINE if proposed else STEPS_DONE_LINE
    lines += [DONE_WHEN_HEADING, "", steps_done if steps else DONE_WHEN_LINE, ""]
    if link:
        lines += [LINKS_HEADING, "", f"- [{CASE_LINK_TEXT}]({link})", ""]
    lines += ["---", reference_line(correlation_of(case))]
    if steps:
        limit = DESCRIPTION_LIMITS.get(provider, DESCRIPTION_LIMITS["servicenow"])
        room = limit - len("\n".join(lines)) - 2
        block = _steps_lines(steps, room if steps_room is None else min(room, steps_room))
        elsewhere = PROPOSED_STEPS_ON_CASE_LINE if proposed else STEPS_ON_CASE_LINE
        lines[steps_at:steps_at] = [*(block or [elsewhere]), ""]
    labels = tuple(dict.fromkeys([*(getattr(sync, "labels", []) or []), "xtm-ctem"]))
    fields: tuple[tuple[str, str], ...] = ()
    assignee = ""
    if provider == "jira":
        field_map = dict(getattr(sync, "field_map", {}) or {})
        fields = tuple(
            (field_id, str(values[severity]))
            for field_id, values in sorted(field_map.items())
            if severity and str((values or {}).get(severity) or "").strip()
        )
        assignee = str(getattr(sync, "assignee", "") or "").strip()
    return TicketDraft(
        title=ticket_title(case.title, title_limit(provider)),
        description="\n".join(lines),
        correlation=correlation_of(case),
        priority=priority,
        due_date=due,
        labels=labels,
        record_type=getattr(sync, "record_type", "") or "",
        link=link,
        severity=severity,
        fields=fields,
        assignee=assignee,
        due_breached=breached,
    )


def target_status(case: CtemCase) -> str | None:
    """The ticket status a case state asks for, or ``None`` when the ticket leads."""
    if case.state == "resolved":
        return "done"
    if case.state == "accepted_risk":
        return "cancelled"
    return None


def _when(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _last_failed_retest(case: CtemCase) -> datetime | None:
    """When the case's newest failed re-test was recorded, else ``None``."""
    for validation in reversed(list(case.validations or [])):
        if isinstance(validation, dict) and validation.get("result") == "failed":
            return _when(validation.get("at"))
    return None


def closed_by_owner(ticket: dict[str, Any]) -> bool:
    """Whether *ticket* was closed without the work done by its owner (#4935): ``cancelled``, not by the case."""
    return ticket.get("status") == "cancelled" and not (ticket.get("sync") or {}).get("closed_by_case")


def needs_reopen(case: CtemCase, ticket: dict[str, Any]) -> bool:
    """Whether a closed ticket must reopen: the case is open again after the sync closed it,
    or a re-test failed after the ticket reached done.

    A ticket done while its case waits for the re-test is not reopened: that is
    the normal path (ticket done, re-test asked, the case closes on its result).
    A ticket its owner closed without the work done (#4935) is never reopened, and
    with ``on_reopen: off`` a reopen declined once waits for a newer failed re-test.
    """
    if case.state not in OPEN_STATES or ticket.get("status") not in ("done", "cancelled"):
        return False
    if closed_by_owner(ticket):
        return False
    sync = ticket.get("sync") or {}
    failed_at = _last_failed_retest(case)
    declined = _when(sync.get("reopen_declined_at"))
    if declined is not None and (failed_at is None or failed_at <= declined):
        return False
    if sync.get("closed_by_case"):
        return True
    closed_at = _when(ticket.get("at"))
    return failed_at is not None and (closed_at is None or failed_at > closed_at)


#: #6448: ``sync.told`` of a ticket the sync did not create once its case's closure was said on it.
TOLD_CLOSED = "closed"


def push_due(case: CtemCase, ticket: dict[str, Any]) -> bool:
    """Whether the case state must be carried to *ticket* now (pure): a status it asks for, or a reopening.

    #6448: on a ticket the sync did not create the closure is one comment (:func:`_tell_linked`), so once said
    nothing is due until the case is open again.
    """
    if (ticket.get("sync") or {}).get("told") == TOLD_CLOSED:
        return case.state in OPEN_STATES
    wanted = target_status(case)
    return bool(wanted and ticket.get("status") != wanted) or needs_reopen(case, ticket)


def reopen_reason(case: CtemCase) -> str:
    """Why the sync reopens a case's ticket, in the words its comment carries (#4935)."""
    failed_at = _last_failed_retest(case)
    if failed_at is not None:
        return f"the re-test failed on {failed_at.date().isoformat()}"
    return "the case was reopened"


def reopen_comment(case: CtemCase, *, base_url: str = "", others: Sequence[CtemCase] = ()) -> str:
    """The comment every automatic reopen writes on the ticket (#4935): the case and the reason (#5688: linked).

    #5937: it names no transition (the workflow may not offer one from the current status), and on a
    ticket shared by several open cases it names them, since a closure reaches every one of them.
    """
    text = (
        f"Reopened by XTM One: {case_reference(case, base_url)} is open again because "
        f"{reopen_reason(case)}. If no action is expected from you, close this ticket without doing the work: "
        "XTM One then detaches it from the case and never reopens it."
    )
    if others:
        text += " " + shared_closure_line(others, base_url=base_url)
    return text


# --- Shared tickets (#5937): one ticket followed by several open cases ---------------

#: #5937: how many other cases a shared ticket names at most (the body sections, the comments).
SHARED_LIMIT = 20
#: #5937: the heading of each case's section in the body of a shared ticket.
SHARED_SECTION_PREFIX = "## Case: "
#: #5937: the outcome code of a terminal case taken off a ticket other open cases still follow.
DETACHED_SHARED = "detached_shared"


def _linked_ticket(case: CtemCase, integration: str, key: str) -> dict[str, Any] | None:
    """The managed ticket of *case* that is *integration*:*key* (#5937), else ``None`` (pure)."""
    for ticket in managed_tickets(case):
        if str(ticket.get("key") or "") == key and str(ticket.get("integration") or "") == integration:
            return ticket
    return None


async def linked_cases(db: AsyncSession, case: CtemCase, ticket: dict[str, Any]) -> list[CtemCase]:
    """The other open cases whose managed ticket is *ticket* too (#5937), oldest first.

    One read of the organization's open cases whose ticket list names the key, then the exact
    match on the managed ticket (same integration and key, never a retired or detached one). A
    session that cannot read (a unit fake with no ``execute``) answers none.
    """
    key = str(ticket.get("key") or "")
    integration = str(ticket.get("integration") or "")
    found = [
        row
        for row in await _cases_naming(db, case, key, CtemCase.state.in_(OPEN_STATES), limit=SHARED_LIMIT)
        if row.state in OPEN_STATES and _linked_ticket(row, integration, key) is not None
    ]
    return ordered_cases(found)


async def _cases_naming(
    db: AsyncSession, case: CtemCase, key: str, *conditions: Any, limit: int = 5 * SHARED_LIMIT
) -> list[CtemCase]:
    """The other cases of the organization whose ticket list names *key* and that meet *conditions*, by id."""
    execute = getattr(db, "execute", None)
    if not key or execute is None:
        return []
    from sqlalchemy import String, select
    from sqlalchemy import cast as sql_cast

    statement = (
        select(CtemCase)
        .where(
            CtemCase.organization_id == case.organization_id,
            CtemCase.demo.is_(False),
            CtemCase.id != case.id,
            *conditions,
            sql_cast(CtemCase.tickets, String).contains(f'"{key}"', autoescape=True),
        )
        .order_by(CtemCase.id)
        .limit(limit)
    )
    scalars = getattr(await execute(statement), "scalars", None)
    if scalars is None:
        return []
    return [row for row in scalars().all() if isinstance(row, CtemCase) and row.id != case.id]


async def left_cases(db: AsyncSession, case: CtemCase, ticket: dict[str, Any]) -> list[tuple[CtemCase, dict[str, Any]]]:
    """The cases that followed *ticket* and left it (#6692), whatever their state, each with its record of it.

    A case that still follows it, status-only included (#6225), did not leave. *case* is one still following it.
    """
    integration, key = str(ticket.get("integration") or ""), str(ticket.get("key") or "")
    found: list[tuple[CtemCase, dict[str, Any]]] = []
    for row in await _cases_naming(db, case, key):
        entries = [
            t
            for t in row.tickets or []
            if isinstance(t, dict)
            and str(t.get("key") or "") == key
            and str(t.get("integration") or "") == integration
            and t.get("sync")
        ]
        if entries and all(is_retired(t) and not _legacy_relink_retired(t) for t in entries):
            found.append((row, entries[-1]))
    return found


def ordered_cases(cases: Sequence[CtemCase]) -> list[CtemCase]:
    """*cases* in the stable order of a shared ticket (#5937): creation, then id (pure)."""
    floor = datetime.min.replace(tzinfo=UTC)

    def _key(c: CtemCase) -> tuple[datetime, str]:
        made = c.created_at if isinstance(c.created_at, datetime) else None
        return ((made if made is None or made.tzinfo else made.replace(tzinfo=UTC)) or floor, str(c.id))

    return sorted(cases, key=_key)


def shared_signature(cases: Sequence[CtemCase]) -> str:
    """The set of cases a shared ticket was rendered for (#5937): their correlations, in order (pure)."""
    return ",".join(correlation_of(c) for c in ordered_cases(cases))


def shared_title(cases: Sequence[CtemCase], limit: int = TITLE_LIMIT) -> str:
    """The summary of a ticket shared by *cases* (#5937): the first case's title and how many more (pure).

    #6695: within *limit* the title is cut, never how many more. One case alone gives its own title.
    """
    ordered = ordered_cases(cases)
    more = len(ordered) - 1
    tail = f" (and {more} more CTEM case{'s' if more != 1 else ''})" if more > 0 else ""
    return ticket_title(ordered[0].title, limit - len(tail)) + tail


def shared_closure_line(others: Sequence[CtemCase], *, base_url: str = "") -> str:
    """The sentence naming the other cases a closure of a shared ticket reaches (#5937)."""
    names = "; ".join(case_reference(c, base_url) for c in ordered_cases(others)[:SHARED_LIMIT])
    return (
        f"This ticket is also followed by {names}: closing it reaches every one of these cases. "
        "To take one case off this ticket, detach the ticket from that case in XTM One."
    )


def _demoted(description: str) -> list[str]:
    """A case body as one section of a shared body (#5937): headings one level down, no separator."""
    out: list[str] = []
    for line in description.split("\n"):
        if line == "---":
            continue
        out.append(f"#{line}" if line.startswith("## ") else line)
    return out


def shared_draft(
    cases: Sequence[CtemCase],
    sync: Any,
    *,
    correlation: str,
    base_url: str = "",
    provider: str = "jira",
    now: datetime | None = None,
    plans: Mapping[Any, Sequence[str]] | None = None,
) -> TicketDraft:
    """The one rendering of a ticket followed by several open *cases* (#5937), whichever case syncs it (pure).

    The summary is :func:`shared_title`; the body opens with a line saying the ticket covers several
    cases, then one section per case in a stable order (its title linked to its own page, its own
    Why / Steps / Done when / Links and its own reference), then the ticket's correlation as the footer.
    Priority, due date and fields are those of the most severe case; the labels carry ``xtm-ctem`` and
    every case's correlation. *plans* (#6448) are the approved steps of each case by its id, listed in its own
    section, the room the description limit leaves shared between them. Preconditions and asset lists stay on
    each case's page.
    """
    now = now or datetime.now(UTC)
    ordered = ordered_cases(cases)
    drafts = [draft_of(c, sync, base_url=base_url, provider=provider, now=now) for c in ordered]
    planned = [c.id for c in ordered if (plans or {}).get(c.id)]
    if plans and planned:
        bare = sum(
            len(d.description) + len(c.title or "") + len(d.link) + 40 for c, d in zip(ordered, drafts, strict=True)
        )
        limit = DESCRIPTION_LIMITS.get(provider, DESCRIPTION_LIMITS["servicenow"])
        share = max((limit - bare - 400) // len(planned), 0)
        drafts = [
            draft_of(
                c,
                sync,
                base_url=base_url,
                provider=provider,
                now=now,
                steps=plans.get(c.id) or (),
                steps_room=share,
            )
            for c in ordered
        ]
    lead = min(range(len(ordered)), key=lambda i: (SEVERITY_RANK.get(drafts[i].severity, 9), i))
    footer = ["---", reference_line(correlation)]
    lines = [
        f"This ticket covers {len(ordered)} XTM One CTEM cases, one section each. Each case closes on its own "
        "re-test; closing this ticket reaches every case below.",
        "",
    ]
    for case, draft in zip(ordered, drafts, strict=True):
        title = " ".join(str(case.title or "").split()) or "CTEM case"
        lines += [SHARED_SECTION_PREFIX + md_link(title, draft.link), "", *_demoted(draft.description), ""]
    limit = DESCRIPTION_LIMITS.get(provider, DESCRIPTION_LIMITS["servicenow"])
    body = "\n".join(lines)
    room = limit - len("\n".join(footer)) - 2
    if len(body) > room:
        body = body[: max(room - 40, 0)].rstrip() + "\n\n(cut: every case is listed in XTM One)"
    labels = tuple(dict.fromkeys([*drafts[lead].labels, "xtm-ctem", *(correlation_of(c) for c in ordered)]))
    return replace(
        drafts[lead],
        title=shared_title(ordered, title_limit(provider)),
        description=body + "\n\n" + "\n".join(footer),
        correlation=correlation,
        labels=labels,
    )


def _followers(
    case: CtemCase, ticket: dict[str, Any], others: Sequence[CtemCase]
) -> list[tuple[CtemCase, dict[str, Any]]]:
    """*case* and the *others* following *ticket*, each with its own record of it (#5937), as stored now (pure)."""
    integration, key = str(ticket.get("integration") or ""), str(ticket.get("key") or "")
    group = [(case, _linked_ticket(case, integration, key) or ticket)]
    for other in others:
        entry = _linked_ticket(other, integration, key)
        if entry is not None:
            group.append((other, entry))
    return group


def _stamp_sync(case: CtemCase, ticket: dict[str, Any], **extra: Any) -> None:
    """Write *extra* on the sync record of *ticket* in place in ``case.tickets``. The caller commits."""
    stamped = {**ticket, "sync": {**(ticket.get("sync") or {}), **extra}}
    case.tickets = [stamped if t is ticket else t for t in (case.tickets or [])]


async def ticket_origin(
    case: CtemCase, ticket: dict[str, Any], adapter: Any, *, others: Sequence[CtemCase] = ()
) -> str:
    """Who wrote *ticket* (#6448), the one check before any write to its description, title, fields or status.

    :data:`ctem_ticket_ownership.CREATED` only when a record of the ticket says so or the ticket itself
    proves it (:func:`ctem_ticket_ownership.proves_created`): a missing marker is never a proof. What the
    ticket answered is kept on every record that did not say. Raises :class:`TicketingError` when it cannot
    be read: the caller writes nothing.
    """
    group = _followers(case, ticket, others)
    origin = ownership.shared_origin(entry for _member, entry in group)
    if not origin:
        read = getattr(adapter, "read_body", None)
        if read is None:
            return ownership.LINKED
        proven = ownership.proves_created(await read(str(ticket.get("key") or "")))
        origin = ownership.CREATED if proven else ownership.LINKED
    for member, entry in group:
        if not ownership.origin_of(entry):
            _stamp_sync(member, entry, origin=origin)
    return origin


async def _written_digest(adapter: Any, key: str) -> str:
    """The digest of the description just written on *key*, read back as the tracker stored it (#6448).

    ``""`` when it cannot be read: a later rewrite then compares the text itself.
    """
    read = getattr(adapter, "read_body", None)
    if read is None:
        return ""
    try:
        return ownership.body_digest((await read(key)).text)
    except TicketingError as exc:
        logger.info("CTEM ticket %s: the description written was not read back: %s", key, exc)
        return ""


#: #6608: a severity a description took from the case's shown priority (:func:`ticket_severity`).
_SHOWN_SEVERITY = re.compile(r"Severity:\W*(P\d) \(" + re.escape(SHOWN_PRIORITY_BASIS) + r"\)")
_UNSET_SEVERITY = "**Severity:** not set"


def _with_shown_severity(draft: TicketDraft, current: str) -> TicketDraft:
    """*draft* with the severity *current* took from the shown priority, which a rewrite is not given (pure, #6608)."""
    said = _SHOWN_SEVERITY.findall(current)
    if len(said) != 1 or _UNSET_SEVERITY not in draft.description or SHARED_SECTION_PREFIX in draft.description:
        return draft
    line = f"**Severity:** {said[0]} ({SHOWN_PRIORITY_BASIS})"
    return replace(draft, description=draft.description.replace(_UNSET_SEVERITY, line, 1))


async def _replace_body(
    adapter: Any,
    key: str,
    draft: TicketDraft,
    records: Sequence[dict[str, Any]],
    *,
    replaced: Sequence[str] = (),
    with_fields: bool = False,
    earlier: Sequence[Mapping[str, Any]] = (),
    case_ids: Collection[str] = (),
) -> tuple[str, str]:
    """Write *draft*'s description on a ticket the sync created, unless a person's words would be lost (#6448).

    Answers why the description was kept (``""`` when written) and the digest of what was written.
    *records* are the ticket's sync records, *replaced* the lines the sync is known to have written before.
    *with_fields* writes the title and the fields too, first: a description is the last write, so a refusal
    never leaves one nobody kept the digest of. #6692: *earlier* are the records of the cases that left (a text
    still as the sync wrote it for one of them is the sync's), *case_ids* the cases whose section headings are.
    """
    read = getattr(adapter, "read_body", None)
    if read is None:
        return ownership.KEPT_UNREAD, ""
    current = await read(key)
    draft = _with_shown_severity(draft, current.text or "")
    new = f"{draft.description}\n{markdown_to_plain(draft.description)}"
    reason = ownership.keep_reason(
        current,
        new,
        digests=[str(r.get("body_digest") or "") for r in records],
        replaced=replaced,
        case_ids=case_ids,
    )
    if reason and ownership.body_digest(current.text) in {r.get("body_digest") for r in earlier}:
        reason = ""
    if reason == ownership.KEPT_DROPS:
        # #6608: no digest, and the case may have changed since. With the title and the assets aside nothing is
        # dropped, and nobody changed the description since the sync created the ticket: the text is the sync's.
        facts_aside = replace(current, text=ownership.without_case_facts(current.text))
        untouched = getattr(adapter, "body_untouched", None)
        if (
            untouched is not None
            and not ownership.keep_reason(facts_aside, new, digests=(), replaced=replaced, case_ids=case_ids)
            and await untouched(key)
        ):
            reason = ""
    if reason:
        return reason, ""
    if with_fields:
        await adapter.update(key, draft, status=None)
    await adapter.rewrite_body(key, draft)
    return "", await _written_digest(adapter, key)


async def _say_kept(
    adapter: Any, key: str, reason: str, cases: Sequence[CtemCase], steps: Sequence[str] = (), *, base_url: str = ""
) -> None:
    """The comment that says the description of a ticket is left as it is, with the *steps* it was not given (#6448).

    #6608: none when the plan did not change. Listing it again would bring back a step replaced since on the ticket.
    """
    names = "; ".join(case_reference(c, base_url) for c in ordered_cases(cases)[:SHARED_LIMIT])
    lead = "Its plan is on" if steps else "It follows"
    text = f"XTM One left the description of this ticket as it is: {reason}. {lead} {names}."
    limit = DESCRIPTION_LIMITS.get(str(getattr(adapter, "provider", "")), DESCRIPTION_LIMITS["servicenow"])
    block = _steps_lines(steps, limit - len(text) - 2)
    await adapter.comment(key, "\n".join([text, "", *block]) if block else text)


async def _plan_of(db: AsyncSession, case: CtemCase, ticket: dict[str, Any]) -> list[str]:
    """The approved steps *ticket* carries for *case*: the recorded ones (#6005), else the decision's."""
    recorded = recorded_plan(ticket)
    return recorded if recorded is not None else await approved_steps(db, case.id)


async def _unapproved_on(db: AsyncSession, case: CtemCase, ticket: dict[str, Any]) -> list[str]:
    """The steps *ticket* may list from a Mobilize answer that approved nothing (#6637), else empty.

    Only on a ticket whose steps were never recorded: it was then written from the decision, whatever its answer.
    """
    return [] if recorded_plan(ticket) is not None else await unapproved_steps(db, case.id)


#: The keys a sync record gets when the ticket is written, or its text compared, for its case.
_LOOKED_AT = ("body_format", "body_digest", "body_kept", "plan_steps", "shared_signature")


async def _render_group(
    db: AsyncSession,
    case: CtemCase,
    ticket: dict[str, Any],
    adapter: Any,
    sync: Any,
    others: Sequence[CtemCase],
    *,
    base_url: str,
    now: datetime,
    plan: Sequence[str] | None = None,
    gone: Sequence[tuple[CtemCase, dict[str, Any]]] = (),
) -> tuple[str, list[str]]:
    """Write the rendering of a ticket the sync created for every case following it (#5937, #6448).

    *plan* replaces the approved steps of *case*. The text of the cases *gone* from the ticket is the sync's own
    (#6692). Answers why the description was kept (``""`` when written,
    every record then stamped together) and the steps of the cases the ticket was never looked at for (#6608: the
    others' did not change). Raises :class:`TicketingError`.
    """
    key = str(ticket.get("key") or "")
    provider = getattr(adapter, "provider", "jira")
    group = _followers(case, ticket, others)
    record = group[0][1].get("sync") or {}
    correlation = str(record.get("correlation") or correlation_of(case))
    shared = len(group) > 1
    plans: dict[Any, list[str]] = {member.id: await _plan_of(db, member, entry) for member, entry in group}
    written = any((entry.get("sync") or {}).get("body_digest") for _member, entry in group)
    replaced: list[str] = [step for steps in plans.values() for step in steps]
    for member, entry in group:
        replaced += await _unapproved_on(db, member, entry)
    if shared and not written:
        # The body one case had alone is the sync's own text: the shared one replaces it.
        for member, _entry in group:
            alone = await own_draft(
                db, member, sync, base_url=base_url, provider=provider, now=now, steps=plans[member.id]
            )
            replaced += alone.description.split("\n")
    if not written:
        # #6692: so are the steps and the text of the cases that left.
        for member, entry in gone[:SHARED_LIMIT]:
            steps = await _plan_of(db, member, entry)
            past = await own_draft(db, member, sync, base_url=base_url, provider=provider, now=now, steps=steps)
            replaced += [*steps, *await _unapproved_on(db, member, entry), *past.description.split("\n")]
    if plan is not None:
        plans[case.id] = clean_steps(plan)
    if shared:
        draft = shared_draft(
            [member for member, _entry in group],
            sync,
            correlation=correlation,
            base_url=base_url,
            provider=provider,
            now=now,
            plans=plans,
        )
    else:
        # The case's own body, built with the inputs of the regular rewrite and of ticket creation
        # (preconditions, approved steps, affected assets): it is stamped, so it is never restored later.
        draft = _on_correlation(
            await own_draft(db, case, sync, base_url=base_url, provider=provider, now=now, steps=plans[case.id]),
            correlation,
        )
    records = [entry.get("sync") or {} for _member, entry in group]
    kept, digest = await _replace_body(
        adapter,
        key,
        draft,
        records,
        replaced=replaced,
        with_fields=True,
        earlier=[entry.get("sync") or {} for _member, entry in gone],
        case_ids=[str(member.id) for member, _entry in [*group, *gone]],
    )
    if shared:
        await _label_shared(adapter, key, draft)
    if not kept:
        _stamp_group(
            db,
            group,
            now,
            {"body_format": BODY_FORMAT, "body_digest": digest, "body_kept": ""},
            plans=plans,
        )
        _stamp_title(_followers(case, ticket, others), draft.title)
    fresh = [m.id for m, entry in group if not any((entry.get("sync") or {}).get(k) for k in _LOOKED_AT)]
    said = list(dict.fromkeys(step for member_id in fresh for step in plans[member_id]))
    return kept, _as_plan(said, any(isinstance(plans[member_id], ProposedSteps) for member_id in fresh))


def _stamp_group(
    db: AsyncSession,
    group: Sequence[tuple[CtemCase, dict[str, Any]]],
    now: datetime,
    body: dict[str, Any],
    *,
    plans: Mapping[Any, Sequence[str]] | None = None,
) -> None:
    """Write *body* and the signature of the *group* on every record of a shared ticket together (#5937)."""
    signature = shared_signature([member for member, _entry in group]) if len(group) > 1 else ""
    for member, entry in group:
        previous = entry.get("sync") or {}
        plan = (plans or {}).get(member.id)
        steps = _plan_record(plan) if plan else {"plan_steps": previous.get("plan_steps")}
        case_loop.record_ticket(
            db,
            member,
            integration=str(entry.get("integration") or ""),
            key=str(entry.get("key") or ""),
            url=entry.get("url"),
            status=str(entry.get("status") or "open"),
            now=now,
            sync={**previous, **body, **steps, "shared_signature": signature},
        )


async def render_shared(
    db: AsyncSession,
    case: CtemCase,
    ticket: dict[str, Any],
    adapter: Any,
    sync: Any,
    *,
    base_url: str = "",
    now: datetime | None = None,
    others: Sequence[CtemCase] | None = None,
    gone: Sequence[tuple[CtemCase, dict[str, Any]]] | None = None,
) -> bool:
    """Write the one rendering of a shared open ticket (#5937) when its set of cases changed; ``True`` when written.

    *others* are the other open cases following *ticket* (read with :func:`linked_cases` when not given).
    Several cases: the summary, the body (:func:`shared_draft`, each section with its case's approved steps) and
    the labels, then ``body_format`` and ``shared_signature`` stamped on every linked case's record together, so
    no case rewrites it alone. A ticket rendered shared and now followed by *case* alone gets *case*'s own body
    back. Nothing is written when the signature is unchanged, on a closed ticket, on a ticket the sync did not
    create (:func:`ticket_origin`), or on a provider with no ``rewrite_body``. #6448: a description a person
    edited is left as it is, with one comment, which lists the steps of the cases new on the ticket alone
    (#6608). A failed write is logged, retried next sync.
    #6608: a rendering of an earlier format is written once more for the same cases when one of them has
    approved steps, and one kept for its lines is compared once with the ticket's history (:func:`_settled`).
    #6692: *gone*, given when a case just left, are the cases that followed the ticket, each with its record of it:
    the ticket is then written even when it was never rendered for them together.
    """
    write = getattr(adapter, "rewrite_body", None)
    if write is None or str(ticket.get("status") or "open") not in ("open", "in_progress"):
        return False
    now = now or datetime.now(UTC)
    others = list(others) if others is not None else await linked_cases(db, case, ticket)
    key = str(ticket.get("key") or "")
    group = _followers(case, ticket, others)
    record = group[0][1].get("sync") or {}
    shared = len(group) > 1
    signature = shared_signature([member for member, _entry in group]) if shared else ""
    same_cases = not gone and str(record.get("shared_signature") or "") == signature
    if same_cases and not (shared and _format_due(record)):
        return False
    if same_cases and (
        _settled([(entry.get("sync") or {}, await _plan_of(db, m, entry)) for m, entry in group])
        # #6637: a live text that lists steps nobody approved is left alone, never rewritten for that alone.
        or any([await _unapproved_on(db, m, entry) for m, entry in group])
    ):
        for member, entry in group:
            _stamp_sync(member, entry, **_CHECKED)
        return False
    try:
        if await ticket_origin(case, ticket, adapter, others=others) != ownership.CREATED:
            return False
        if gone is None:
            # #6692: a case that left while the ticket could not be written is cleaned with the next rendering.
            gone = await left_cases(db, case, ticket)
            await _release_marks(db, _followers(case, ticket, others), gone, adapter)
        kept, steps = await _render_group(
            db, case, ticket, adapter, sync, others, base_url=base_url, now=now, gone=gone
        )
        if kept:
            if not (same_cases and record.get("body_kept") == kept):
                await _say_kept(adapter, key, kept, [member for member, _entry in group], steps, base_url=base_url)
            _stamp_group(db, _followers(case, ticket, others), now, {**_CHECKED, "body_kept": kept})
    except TicketingError as exc:
        logger.warning("CTEM shared ticket %s not rendered: %s", key, exc)
        return False
    return not kept


def _on_correlation(draft: TicketDraft, correlation: str) -> TicketDraft:
    """*draft* on the ticket's own *correlation*, its reference line included (pure)."""
    if not correlation or correlation == draft.correlation:
        return draft
    lines = [
        reference_line(correlation) if line.startswith(REFERENCE_PREFIX) else line
        for line in draft.description.split("\n")
    ]
    return replace(draft, correlation=correlation, description="\n".join(lines))


async def leave_shared_ticket(
    db: AsyncSession,
    case: CtemCase,
    ticket: dict[str, Any],
    adapter: Any,
    sync: Any,
    others: Sequence[CtemCase],
    *,
    reason: str,
    base_url: str = "",
    now: datetime | None = None,
) -> list[str]:
    """After *case* left a ticket *others* still follow (#5937): say it on the ticket and re-render it for them.

    One comment naming the case that left and the cases still following, its marks taken off the ticket
    (:func:`_release_marks`, #6692), then the rendering of the remaining cases (:func:`render_shared` from the
    oldest of them). *adapter* is the reason nothing can be written when the ticket's tracker is not reached.
    Answers the notes for the caller; a failed write is logged, never raised.
    """
    now = now or datetime.now(UTC)
    key = str(ticket.get("key") or "")
    integration = str(ticket.get("integration") or "")
    remaining = ordered_cases(others)
    names = "; ".join(case_reference(c, base_url) for c in remaining[:SHARED_LIMIT])
    comment = getattr(adapter, "comment", None)
    if comment is not None and key:
        try:
            await comment(
                key,
                f"XTM One: {case_reference(case, base_url)} no longer follows this ticket ({reason}). "
                f"Still followed by {names}.",
            )
        except TicketingError as exc:
            logger.warning("CTEM shared ticket %s: the leave comment was not written: %s", key, exc)
    titles = ", ".join(f'"{" ".join(str(c.title or "").split())}"' for c in remaining[:SHARED_LIMIT])
    notes = [f"the ticket {key} stays linked to {len(remaining)} other case(s): {titles}"]
    if isinstance(adapter, str):
        return [*notes, f"nothing was written on the ticket {key}: {adapter}"]
    first = remaining[0] if remaining else None
    entry = _linked_ticket(first, integration, key) if first is not None else None
    if first is not None and entry is not None:
        gone = [(case, ticket), *(pair for pair in await left_cases(db, first, entry) if pair[0].id != case.id)]
        failed = await _release_marks(db, _followers(first, entry, remaining[1:]), gone, adapter)
        if failed:
            notes.append(f"the label or reference of this case may still be on the ticket {key}: {failed}")
        entry = _linked_ticket(first, integration, key) or entry
        await render_shared(
            db, first, entry, adapter, sync, base_url=base_url, now=now, others=remaining[1:], gone=gone
        )
        # #6695: a description left as it is does not keep the title of the case that left.
        entry = _linked_ticket(first, integration, key) or entry
        refused, _said = await follow_title(db, first, entry, adapter, now=now, others=remaining[1:])
        notes += [refused] if refused else []
    return notes


async def _leave_ticket(
    db: AsyncSession,
    case: CtemCase,
    ticket: dict[str, Any],
    adapter: Any,
    sync: Any,
    others: Sequence[CtemCase],
    *,
    reason: str,
    said: str = "",
    base_url: str = "",
    now: datetime,
) -> list[str]:
    """Take *case* off a ticket *others* still follow (#6692), whatever makes it leave. The caller commits.

    Detached (:func:`detach_ticket`), so the sync never takes the ticket back by its label, then said and cleaned
    on the ticket (:func:`leave_shared_ticket`). *said* is the reason the ticket's comment gives, else *reason*.
    """
    detach_ticket(db, case, ticket, now, reason=reason)
    return await leave_shared_ticket(
        db, case, ticket, adapter, sync, others, reason=said or reason, base_url=base_url, now=now
    )


async def _ticket_side(db: AsyncSession, behaviors: Any, ticket: dict[str, Any]) -> tuple[Any, Any]:
    """The adapter (or why there is none) and the sync settings of the behaviour *ticket* belongs to (#6692)."""
    behavior = behaviors.by_id(ticket_target(ticket))
    if behavior is None or not behavior.configured:
        return f"its ticket behavior {ticket_target(ticket)!r} no longer opens tickets", None
    repository = parse_ticket_repository(str(ticket.get("key") or ""))
    return await adapter_for(db, target=behavior, repository=repository), behavior.sync


async def _shared_with(db: AsyncSession, case: CtemCase, ticket: dict[str, Any] | None) -> list[str]:
    """The note naming the other open cases that follow the ticket *case* was just put on (#6692), else none."""
    others = await linked_cases(db, case, ticket) if ticket is not None else []
    if ticket is None or not others:
        return []
    titles = ", ".join(f'"{" ".join(str(c.title or "").split())}"' for c in others)
    return [f"{ticket.get('key')} is shared: {len(others)} other open case(s) follow it: {titles}"]


def own_references(case: CtemCase, ticket: Mapping[str, Any]) -> list[str]:
    """The references *case* itself puts on *ticket* (#6692, pure): its own, and its own for the ticket's behaviour."""
    from app.services.ctem_ticketing_targets import correlation_for

    own = correlation_of(case)
    return list(dict.fromkeys([own, correlation_for(own, ticket_target(ticket))]))


async def _release_marks(
    db: AsyncSession,
    group: Sequence[tuple[CtemCase, dict[str, Any]]],
    gone: Sequence[tuple[CtemCase, dict[str, Any]]],
    adapter: Any,
) -> str:
    """Take the marks of the cases *gone* off a ticket the *group* still follows (#6692); why it failed, else ``""``.

    The labels of those cases alone are removed, in both forms (:func:`own_references`). When the ticket's
    reference is one of theirs, it moves to the oldest case of the *group*, on the ticket and on every record
    together. A refusal moves nothing.
    """
    release = getattr(adapter, "release_marks", None)
    if release is None or not group or not gone:
        return ""
    order = [member.id for member in ordered_cases([member for member, _entry in group])]
    group = sorted(group, key=lambda pair: order.index(pair[0].id))
    first, entry = group[0]
    kept = {ref for member, own in group for ref in own_references(member, own)}
    theirs = [ref for member, own in gone for ref in own_references(member, own) if ref not in kept]
    if ownership.shared_origin(own for _member, own in gone) == ownership.CREATED:
        # The record that said the sync wrote this ticket leaves with its case: the others keep it.
        for member, own in group:
            _stamp_sync(member, own, origin=ownership.CREATED)
        group = [(m, _linked_ticket(m, str(own.get("integration") or ""), str(own["key"])) or own) for m, own in group]
    held = [str((own.get("sync") or {}).get("correlation") or "") for _member, own in group]
    linked = ownership.shared_origin(own for _member, own in group) == ownership.LINKED
    was = [] if linked else [str((own.get("sync") or {}).get("correlation") or "") for _member, own in gone]
    moves = any(ref in theirs for ref in [*held, *was])
    reference = held[0] if held[0] and held[0] not in theirs else own_references(first, entry)[-1]
    key = str(entry.get("key") or "")
    try:
        # Whose ticket it is, read before a label it may be told by goes.
        await ticket_origin(first, group[0][1], adapter, others=[member for member, _own in group[1:]])
        await release(key, theirs, reference if moves else "")
    except TicketingError as exc:
        logger.warning("CTEM shared ticket %s: the marks of the cases that left stay on it: %s", key, exc)
        return str(exc)
    if moves:
        for member, own in group:
            now_held = _linked_ticket(member, str(own.get("integration") or ""), key) or own
            _stamp_sync(member, now_held, correlation=reference)
    return ""


async def _label_shared(adapter: Any, key: str, draft: TicketDraft) -> None:
    """Add every case's correlation to a shared ticket's labels (#5937), never removing one; best effort."""
    add_labels = getattr(adapter, "add_labels", None)
    if add_labels is None:
        return
    try:
        await add_labels(key, list(draft.labels))
    except TicketingError as exc:
        logger.warning("CTEM shared ticket %s labels not written: %s", key, exc)


def is_retired(ticket: object) -> bool:
    """Whether a ticket entry was taken out of the sync by a relink, a recreate (#3174) or a detach (#4935)."""
    return isinstance(ticket, dict) and bool((ticket.get("sync") or {}).get("retired_at"))


def is_detached(ticket: object) -> bool:
    """Whether a ticket entry was detached from its case (#4935): closed by its owner, or by a person."""
    return isinstance(ticket, dict) and bool((ticket.get("sync") or {}).get("detached_at"))


#: The target id a ticket entry without one answers to: the legacy single target (#5153).
PROFILE_TICKET_TARGET = "default"


def ticket_target(ticket: object) -> str:
    """The named target a ticket entry belongs to (#5153): ``sync.target``, else the legacy ``default``."""
    if not isinstance(ticket, dict):
        return PROFILE_TICKET_TARGET
    return str((ticket.get("sync") or {}).get("target") or PROFILE_TICKET_TARGET)


def _of_target(ticket: object, target: str) -> bool:
    """Whether *ticket* belongs to *target*; an empty *target* takes any (the single-target sync)."""
    return not target or ticket_target(ticket) == target


def managed_ticket(case: CtemCase, target: str = "") -> dict[str, Any] | None:
    """The ticket the sync manages on *case* (the newest one carrying a sync record, a pending creation and a
    retired ticket aside); with *target* (#5153), the one of that named target."""
    for ticket in reversed(list(case.tickets or [])):
        if (
            isinstance(ticket, dict)
            and ticket.get("sync")
            and not is_pending_creation(ticket)
            and not is_retired(ticket)
            and _of_target(ticket, target)
        ):
            return ticket
    return None


def retire_ticket(case: CtemCase, ticket: dict[str, Any], now: datetime, *, reason: str) -> None:
    """Take *ticket* out of the sync and keep it in the case history (#3174). The caller commits.

    Its sync record gets ``retired_at`` and ``retired_reason``; :func:`managed_ticket`
    skips it from then on, so the next step links or creates the case's new ticket.
    No ``ticket`` event: the case moves on the new ticket, never on a retirement.
    """
    retired = {
        **ticket,
        "sync": {**(ticket.get("sync") or {}), "retired_at": now.isoformat(), "retired_reason": reason[:200]},
    }
    case.tickets = [retired if t is ticket else (dict(t) if isinstance(t, dict) else t) for t in (case.tickets or [])][
        -20:
    ]


#: #4935: the reason of the case note a detach writes.
DETACH_NOTE_REASON = "ticket detached #4935"
#: #4935: the reason of the case note an ``on_reopen: off`` reopen writes instead of reopening.
REOPEN_OFF_REASON = "ticket not reopened, on_reopen off #4935"


def detach_ticket(
    db: AsyncSession,
    case: CtemCase,
    ticket: dict[str, Any],
    now: datetime,
    *,
    reason: str,
    actor: str = "system",
) -> None:
    """Take *ticket* out of the sync without linking or opening another (#4935). The caller commits.

    The ticket is retired (:func:`retire_ticket`, kept in the case history) with
    ``detached_at`` and ``detached_reason`` on its sync record, and the case gets one
    ``note`` event naming it: the sync never reads, pushes, re-tests or reopens it again.
    """
    key = str(ticket.get("key") or "")
    marked = {
        **ticket,
        "sync": {**(ticket.get("sync") or {}), "detached_at": now.isoformat(), "detached_reason": reason[:200]},
    }
    case.tickets = [marked if t is ticket else t for t in (case.tickets or [])]
    retire_ticket(case, marked, now, reason=f"detached: {reason}")
    db.add(
        CtemCaseEvent(
            case_id=case.id,
            actor=actor,
            kind="note",
            at=now,
            to_value=f"ticket {ticket.get('integration')}:{key} detached from the case: {reason}"[
                : case_loop.COLUMN_MAX
            ],
            reason=DETACH_NOTE_REASON,
            evidence=f"{ticket.get('integration')}:{key}",
        )
    )


#: #5114: the outcome code of a sync step that detached a ticket its owner closed without the work done.
DETACHED_BY_OWNER = "detached_by_owner"


def loop_after_detach_reason(ticket_ref: str) -> str:
    """The ``loop_requested`` reason a detach writes on the open case it leaves without a ticket (#5114)."""
    return (
        f"ticket {ticket_ref} was closed by its owner without the work done and detached: "
        "the case has no live ticket, take the next step"
    )


def ask_loop_after_detach(
    db: AsyncSession, events: case_loop.PendingEvents | None, case: CtemCase, outcome: SyncOutcome, now: datetime
) -> bool:
    """Ask the loop to run again on an open case a sync step just detached the ticket of (#5114); whether asked.

    Without it the case stayed in its state with no ticket, no decision and no event until a person
    asked (``request_loop``). One ``loop_requested`` row (system actor) and ``ctem_case.rescope_requested``.
    """
    if outcome.code != DETACHED_BY_OWNER or case.state not in OPEN_STATES:
        return False
    retired = [t for t in (case.tickets or []) if isinstance(t, dict) and is_detached(t)]
    ref = f"{retired[-1].get('integration')}:{retired[-1].get('key')}" if retired else "of the case"
    return case_loop.request_loop(
        db, events, case, actor="system", reason=loop_after_detach_reason(ref), history=[], now=now
    )


def owner_closure_reason(ticket: dict[str, Any]) -> str:
    """The detach reason of a ticket its owner closed without the work done (#4935)."""
    name = str((ticket.get("sync") or {}).get("external_status") or "").strip()
    said = f" ({name})" if name else ""
    return f"closed by its owner without the work done{said}: no re-test asked, never reopened"


def of_integration(value: object, integration: str, provider: str) -> bool:
    """Whether a stored ticket's ``integration`` names the declared one: its id, or its provider key (#3112)."""
    stored = str(value or "").strip()
    if not stored:
        return False
    return stored == (integration or "").strip() or (bool(provider) and stored.lower() == provider.lower())


def recorded_ticket(case: CtemCase, *, integration: str, provider: str, key: str = "") -> dict[str, Any] | None:
    """The newest ticket written by hand on *case* (``record_ctem_case_ticket``, no sync record) of the declared
    ticketing integration, the one the sync adopts (#3112); with *key*, that ticket only."""
    for ticket in reversed(list(case.tickets or [])):
        if not isinstance(ticket, dict) or ticket.get("sync") or not str(ticket.get("key") or "").strip():
            continue
        if key and str(ticket.get("key")) != key:
            continue
        if of_integration(ticket.get("integration"), integration, provider):
            return ticket
    return None


def foreign_tickets(case: CtemCase, *, integration: str, provider: str) -> list[str]:
    """The recorded tickets of another integration than the declared one (``integration:key``): references only."""
    return [
        f"{t.get('integration')}:{t.get('key')}"
        for t in case.tickets or []
        if isinstance(t, dict)
        and not t.get("sync")
        and str(t.get("key") or "").strip()
        and not of_integration(t.get("integration"), integration, provider)
    ]


def adopt_recorded_ticket(
    case: CtemCase, adapter: Any, *, integration: str, now: datetime, key: str = ""
) -> dict[str, Any] | None:
    """Link a ticket recorded by hand of the declared integration into the sync (#3112), else ``None``.

    The entry is rewritten in place under the declared integration id with a
    ``linked`` sync record, so :func:`managed_ticket`, the pull, the push and an
    inbound status find it; its status is unchanged until the next read, so a
    ticket that reached done since asks the re-test once. Nothing is created and
    no ``ticket`` event is raised. The caller commits.
    """
    provider = str(getattr(adapter, "provider", "") or "")
    found = recorded_ticket(case, integration=integration, provider=provider, key=key)
    if found is None:
        return None
    declared = (integration or "").strip() or str(found.get("integration"))
    adopted = {
        **found,
        "integration": declared,
        "sync": _sync_record("linked", now, adapter, correlation_of(case), adopted=True, origin=ownership.LINKED),
    }
    tickets: list[Any] = []
    for ticket in case.tickets or []:
        if ticket is found:
            tickets.append(adopted)
        elif not (
            isinstance(ticket, dict) and (ticket.get("integration"), ticket.get("key")) == (declared, found.get("key"))
        ):
            tickets.append(dict(ticket) if isinstance(ticket, dict) else ticket)
    case.tickets = tickets[-20:]
    _drop_pending_creation(case)
    return adopted


async def declared_integration_key(db: AsyncSession, case: CtemCase, given: str) -> str:
    """The integration key ``record_ctem_case_ticket`` stores (#3112): the declared ticketing integration's id when
    *given* names it (its id or its provider key, any case), else *given* unchanged. Never raises."""
    from app.models.integration import Integration
    from app.services.organization import profile as oc

    value = (given or "").strip()
    if not value:
        return value
    try:
        row = await oc.current_version(db)
        if row is None or row.organization_id != case.organization_id:
            return value
        from app.services import ctem_ticket_behaviors as tb

        default = (await tb.load(db, row.organization_id)).default()
        declared = (default.integration if default is not None else "").strip()
        if not declared or value == declared:
            return value
        found = await db.get(Integration, uuid.UUID(declared))
    except Exception:
        logger.debug("CTEM ticket integration kept as given", exc_info=True)
        return value
    if found is not None and value.lower() == str(found.provider or "").lower():
        return declared
    return value


#: The first retry of a failed creation waits this long; each failure doubles it (#2888).
RETRY_FIRST = timedelta(minutes=5)
#: The longest wait between two retries of a failed creation (#2888).
RETRY_MAX = timedelta(hours=6)


def is_pending_creation(ticket: object) -> bool:
    """Whether a ticket entry is a creation that failed after the Mobilize decision (#2888): no key yet."""
    return isinstance(ticket, dict) and bool((ticket.get("sync") or {}).get("pending_create"))


def pending_creation(case: CtemCase, target: str = "") -> dict[str, Any] | None:
    """The failed creation the scheduled pass retries on *case* (#2888), else ``None``; per *target* (#5153)."""
    for ticket in reversed(list(case.tickets or [])):
        if isinstance(ticket, dict) and is_pending_creation(ticket) and _of_target(ticket, target):
            return ticket
    return None


def retry_delay(attempts: int) -> timedelta:
    """The wait before the next retry after *attempts* failed creations: doubling from 5 minutes, at most 6 hours."""
    delay: timedelta = RETRY_FIRST * (2 ** max(attempts - 1, 0))
    return min(delay, RETRY_MAX)


def pending_plan(ticket: dict[str, Any]) -> tuple[list[str], list[str]]:
    """The preconditions and approved steps a pending creation keeps for its retry (#4801), else empty."""
    sync = ticket.get("sync") or {}
    kept = sync.get("preconditions")
    preconditions = [str(p) for p in kept if str(p).strip()] if isinstance(kept, list) else []
    return preconditions, _as_plan(clean_steps(sync.get("steps")), sync.get("steps_proposed"))


def retry_due(ticket: dict[str, Any], now: datetime) -> bool:
    """Whether the back-off of a pending creation has run out at *now*."""
    due = _when((ticket.get("sync") or {}).get("next_retry_at"))
    return due is None or due <= now


def _record_failed_creation(
    case: CtemCase,
    adapter: Any,
    correlation: str,
    exc: TicketingError,
    *,
    integration: str,
    now: datetime,
    preconditions: Sequence[str] = (),
    steps: Sequence[str] = (),
    target: str = "",
    pinned: bool = False,
    replaces: str = "",
) -> None:
    """Keep a creation refused after the Mobilize decision on the case, as a pending entry (#2888).

    One entry per case, replaced at each failure: no key (nothing was created),
    ``sync.state`` ``error`` with the error, the typed fix and its code, the
    attempts and when the scheduled pass retries. Written directly, never through
    ``record_ticket``: it raises no ``ticket`` event, so it neither moves the case
    nor counts in the daily cap. The *preconditions* and approved *steps* the
    creation carried are kept on the entry, so the retry opens the same ticket (#4801).
    The caller commits.
    """
    previous = pending_creation(case, target)
    attempts = int(((previous or {}).get("sync") or {}).get("attempts") or 0) + 1
    replaces = replaces or str(((previous or {}).get("sync") or {}).get("replaces") or "")
    entry = {
        "integration": (integration or "").strip()[:80],
        "key": "",
        "url": None,
        "status": "open",
        "at": (previous or {}).get("at") or now.isoformat(),
        "sync": _sync_record(
            "error",
            now,
            adapter,
            correlation,
            pending_create=True,
            error=str(exc)[:500],
            fix=exc.fix,
            fix_code=exc.fix_code,
            attempts=attempts,
            next_retry_at=(now + retry_delay(attempts)).isoformat(),
            preconditions=[str(p) for p in preconditions if str(p).strip()],
            steps=clean_steps(steps),
            **({"steps_proposed": True} if isinstance(steps, ProposedSteps) else {}),
            **_target_extra(target),
            **({"pinned": True} if pinned else {}),
            **({"replaces": replaces} if replaces else {}),
        ),
    }
    kept = [dict(t) for t in (case.tickets or []) if not (is_pending_creation(t) and _of_target(t, target))]
    case.tickets = [*kept, entry][-20:]


def _drop_pending_creation(case: CtemCase, target: str = "") -> None:
    """Remove the pending creation entry of *case* once its ticket exists or the case closed (#2888)."""
    if pending_creation(case, target) is not None:
        case.tickets = [dict(t) for t in (case.tickets or []) if not (is_pending_creation(t) and _of_target(t, target))]


def targeted_draft(case: CtemCase, draft: TicketDraft, *, target: str, asset_lines: Sequence[str] = ()) -> TicketDraft:
    """*draft* as the ticket of one named target (#5153): its own correlation and the assets routed to it (pure).

    The legacy ``default`` target keeps the case's correlation, so a ticket opened before
    #5153 is found again and the migration opens no second ticket.
    """
    from app.services.ctem_ticketing_targets import correlation_for

    correlation = correlation_for(draft.correlation, target)
    lines = draft.description.split("\n")
    at = next((i for i, line in enumerate(lines) if line.startswith(REFERENCE_PREFIX)), len(lines))
    if at < len(lines):
        lines[at] = reference_line(correlation)
    # #5541, #5688: the routed assets are their own section, before Done when.
    done_at = next((i for i, line in enumerate(lines) if line == DONE_WHEN_HEADING), at)
    if asset_lines:
        lines[done_at:done_at] = [*asset_lines, ""]
    return replace(draft, correlation=correlation, description="\n".join(lines))


async def attach_assets(adapter: Any, key: str, csv_text: str) -> None:
    """Attach the asset CSV of a long list to a new ticket (#5153); a provider without attachments gets a comment.

    Never fails the creation: the ticket exists and its body names how many assets the CSV holds.
    """
    attach = getattr(adapter, "attach", None)
    try:
        if attach is not None:
            await attach(key, "affected-assets.csv", csv_text)
        else:
            limit = DESCRIPTION_LIMITS.get(getattr(adapter, "provider", ""), DESCRIPTION_LIMITS["servicenow"])
            await adapter.comment(key, "Affected assets (CSV):\n```\n" + csv_text[: max(limit - 40, 0)] + "\n```")
    except TicketingError as exc:
        logger.warning("CTEM ticket %s: asset CSV not attached: %s", key, exc)


def _target_extra(target: str) -> dict[str, str]:
    """The ``target`` a sync record carries (#5153): none for the legacy target, so its entries stay as before."""
    return {"target": target} if target and target != PROFILE_TICKET_TARGET else {}


#: The keys a person's move or adopt (#5541) writes on a sync record, kept by every later pull and push.
#: ``plan_steps`` (#6005) are the steps the ticket was written with, so a body rewrite never swaps in other ones.
#: #6448: ``origin`` (with the older ``adopted``) says who wrote the ticket, ``body_digest`` what the sync last
#: wrote on it, ``body_kept`` why its description was left alone, ``comment_plan`` the plan last put in a comment
#: and ``told`` the case state last said on a ticket the sync did not create. ``kept_check``: :data:`KEPT_CHECK`.
#: #6695: ``title_written`` is the title the sync last wrote on the ticket (:func:`follow_title`).
_ORIGIN_KEYS = (
    "adopted_from",
    "adopted",
    "origin",
    "body_format",
    "body_digest",
    "body_kept",
    "kept_check",
    "plan_steps",
    "plan_proposed",
    "comment_plan",
    "told",
    "title_written",
)
_PIN_KEYS = (
    "pinned",
    "moved_from",
    "shared_signature",
    "undelivered_steps",
    "undelivered_proposed",
    "title_refused",
    "title_noted",
    *_ORIGIN_KEYS,
)


def _state_after_read(ticket: dict[str, Any], status: str) -> dict[str, Any]:
    """The sync state a successful read gives *ticket*: ``in_sync``, unless approved steps are still owed (#6448).

    A plan the ticketing system refused stays an ``error`` on an open ticket, with its reason, until it is
    handed over (:func:`deliver_steps`): the case never reads fully in sync without it. #6695: nor does it with a
    title the system refused (``title_refused``), until the title is written (:func:`follow_title`).
    """
    sync = ticket.get("sync") or {}
    if status not in ("open", "in_progress"):
        return {"state": "in_sync"}
    owed = sync if sync.get("undelivered_steps") else sync.get("title_refused")
    if owed:
        return {"state": "error", **{k: owed[k] for k in ("error", "fix", "fix_code") if owed.get(k)}}
    return {"state": "in_sync"}


def _pin_extra(ticket: dict[str, Any]) -> dict[str, Any]:
    """The pin of *ticket* (#5541) a rebuilt sync record carries over, so routing never moves it back."""
    sync = ticket.get("sync") or {}
    return {key: sync[key] for key in _PIN_KEYS if sync.get(key)}


def _earlier_record(case: CtemCase, key: str) -> dict[str, Any]:
    """What the case's earlier record of the ticket *key* says of its origin and its text (#6448), ``{}`` without one.

    A ticket detached or retired, then linked again, stays whose it was.
    """
    for ticket in reversed(list(case.tickets or [])):
        if isinstance(ticket, dict) and str(ticket.get("key") or "") == key:
            sync = ticket.get("sync") or {}
            return {k: sync[k] for k in _ORIGIN_KEYS if sync.get(k)}
    return {}


def managed_tickets(case: CtemCase) -> list[dict[str, Any]]:
    """Every ticket the sync manages on *case*, one per target (#5153): the newest of each, oldest target first.

    #6564: a ticket a relink left behind (``sync.followed``) is followed status-only while another behaviour
    holds the ticket a person chose (``sync.pinned``), as it is beside a newer ticket of its own behaviour.
    """
    seen: dict[str, dict[str, Any]] = {}
    for ticket in reversed(list(case.tickets or [])):
        if (
            isinstance(ticket, dict)
            and ticket.get("sync")
            and not is_pending_creation(ticket)
            and not is_retired(ticket)
            and not is_detached(ticket)
        ):
            seen.setdefault(ticket_target(ticket), ticket)
    found = list(reversed(list(seen.values())))
    chosen = any(t["sync"].get("pinned") and not t["sync"].get("followed") for t in found)
    return [t for t in found if not (chosen and t["sync"].get("followed"))]


#: #5620: the stale-ticket window when no behaviour states one (``TicketingSync.stale_decision_days``).
DEFAULT_STALE_DECISION_DAYS = 7


def _parsed_at(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    try:
        parsed = datetime.fromisoformat(str(value or ""))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def ticket_follow_up(case: CtemCase, behaviors: Any, now: datetime) -> dict[str, Any] | None:
    """When a case waiting on its tickets is next asked about them (#5620), else ``None`` (pure).

    The SLA or a target date never enters: it is indicative. Per open managed ticket, the window
    (``stale_decision_days`` of its behaviour, default :data:`DEFAULT_STALE_DECISION_DAYS`) runs from
    its last change (``at``, rewritten only when its status moves); the case's follow-up is the
    earliest end. ``stale`` is true once a ticket stayed unchanged over its whole window: one
    stale-ticket decision may then be filed, and its "keep waiting" re-arms at ``now`` + window.
    """
    from app.services.ctem_case_status import TICKET_ACTIVE

    rows: list[dict[str, Any]] = []
    # #6225: a ticket a relink kept followed is waited on as a managed one.
    for ticket in [*managed_tickets(case), *followed_tickets(case)]:
        if str(ticket.get("status") or "open") not in TICKET_ACTIVE:
            continue
        target = behaviors.by_id(ticket_target(ticket)) if behaviors is not None else None
        days = getattr(getattr(target, "sync", None), "stale_decision_days", None) or DEFAULT_STALE_DECISION_DAYS
        since = _parsed_at(ticket.get("at")) or now
        due = since + timedelta(days=int(days))
        rows.append(
            {
                "ticket": str(ticket.get("key") or ""),
                "status": str(ticket.get("status") or "open"),
                "external_status": str((ticket.get("sync") or {}).get("external_status") or ""),
                "unchanged_since": since.isoformat(),
                "window_days": int(days),
                "stale": due <= now,
                "next_check_at": due.isoformat(),
            }
        )
    if not rows:
        return None
    first = min(rows, key=lambda r: r["next_check_at"])
    # A stale ticket's "keep waiting" re-arms at now + its window, never the next day.
    after_keep_waiting = (now + timedelta(days=first["window_days"])).isoformat()
    return {
        "tickets": rows,
        "stale": any(r["stale"] for r in rows),
        "window_days": first["window_days"],
        "next_check_at": after_keep_waiting if first["stale"] else first["next_check_at"],
    }


def every_ticket_done(case: CtemCase) -> bool:
    """Whether every ticket the sync manages on *case* is done (#5153): the case's re-test waits for the last one."""
    tickets = managed_tickets(case)
    return bool(tickets) and all(t.get("status") == "done" for t in tickets)


# --- Followed tickets (#6225): a live ticket a relink kept beside the new one ---------------

#: #6225: the reason prefix :func:`relink_ticket` wrote on the ticket it retired before the fix.
RELINK_RETIRED_PREFIX = "relinked to "
#: #6225: the ticket statuses a followed ticket is still read in.
_FOLLOWED_ACTIVE = ("open", "in_progress")


def ticket_is_gone(ticket: dict[str, Any]) -> bool:
    """Whether a managed ticket no longer tracks work (#6225): deleted or unreadable as a ticket, or cancelled.

    Only such a ticket is retired by a relink with a key; a live one stays followed (:func:`followed_tickets`).
    """
    sync = ticket.get("sync") or {}
    return (
        sync.get("fix_code") == "relink_case"
        or ticket.get("status") == "cancelled"
        or closed_by_owner(ticket)
        or is_detached(ticket)
    )


def _legacy_relink_retired(ticket: dict[str, Any]) -> bool:
    """A ticket a relink retired before #6225 while it was still in flight: read again, status-only."""
    sync = ticket.get("sync") or {}
    return (
        is_retired(ticket)
        and str(sync.get("retired_reason") or "").startswith(RELINK_RETIRED_PREFIX)
        and ticket.get("status") in _FOLLOWED_ACTIVE
        and sync.get("fix_code") != "relink_case"
        and not sync.get("relink_retired")
    )


def _mark_relink_retired(case: CtemCase, key: str) -> None:
    """Stamp the ticket a relink just retired (#6225: gone or replaced on purpose), so it is never read again."""
    case.tickets = [
        {**t, "sync": {**(t.get("sync") or {}), "relink_retired": True}}
        if isinstance(t, dict) and str(t.get("key") or "") == key and is_retired(t)
        else t
        for t in (case.tickets or [])
    ]


def followed_tickets(case: CtemCase) -> list[dict[str, Any]]:
    """The tickets *case* follows status-only beside its managed ones (#6225), oldest first (pure).

    A ticket a relink with a key kept live (``sync.followed``), and a ticket a relink retired before
    #6225 whose last pulled status was still open or in progress. A managed, detached or pending one is not.
    """
    managed = {id(t) for t in managed_tickets(case)}
    found: list[dict[str, Any]] = []
    for ticket in case.tickets or []:
        if not isinstance(ticket, dict) or id(ticket) in managed or not ticket.get("sync"):
            continue
        if is_pending_creation(ticket) or is_detached(ticket) or not str(ticket.get("key") or "").strip():
            continue
        sync = ticket.get("sync") or {}
        if (sync.get("followed") and not is_retired(ticket)) or _legacy_relink_retired(ticket):
            found.append(ticket)
    return found


def _follow(case: CtemCase, ticket: dict[str, Any]) -> dict[str, Any]:
    """Mark *ticket* followed status-only (#6225), in place in ``case.tickets``; the marked entry. The caller commits."""
    sync = {k: v for k, v in (ticket.get("sync") or {}).items() if k not in ("retired_at", "retired_reason")}
    marked = {**ticket, "sync": {**sync, "followed": True}}
    case.tickets = [marked if t is ticket else t for t in (case.tickets or [])]
    return marked


def _same_ticket_key(one: str, other: str) -> bool:
    """Whether two keys name one ticket (#6564): the same text, a GitHub ``owner/name`` read in any letter case."""
    return one == other or (bool(parse_ticket_repository(one)) and one.casefold() == other.casefold())


def _put_last(case: CtemCase, target: str, key: str) -> None:
    """Make the ticket *key* just linked on *target* the newest of *case* (#6564), a hand-written record of it dropped.

    :func:`managed_ticket` reads the newest entry, and a ticket linked again keeps the place of its older one.
    """
    tickets = [t for t in case.tickets or [] if isinstance(t, dict)]
    linked = [
        t for t in tickets if t.get("sync") and not is_retired(t) and _of_target(t, target) and t.get("key") == key
    ]
    rest = [t for t in tickets if t not in linked]
    case.tickets = [t for t in rest if t.get("sync") or not _same_ticket_key(str(t.get("key") or ""), key)] + linked


async def pull_followed_tickets(
    db: AsyncSession,
    case: CtemCase,
    adapter: TicketingAdapter,
    sync: Any,
    *,
    events: case_loop.PendingEvents | None = None,
    now: datetime | None = None,
    keys: Collection[str] | None = None,
) -> list[str]:
    """Read the status of every ticket *case* follows (#6225); the notes of what moved. The caller commits.

    Status-only: nothing is pushed to a followed ticket (another case may own it) and the case state is not
    moved by it. A status change writes a ``ticket`` event. A ticket that reaches ``done`` on an open case asks
    the re-test of the assets it covers (``done_starts_retest``); one closed by its owner is detached (#4935).
    A read that fails keeps the ticket as it was, for the next pass, and says so in the notes.
    *keys* (the routed sync) reads only those followed tickets, the ones *adapter* reaches.
    """
    now = now or datetime.now(UTC)
    notes: list[str] = []
    for ticket in followed_tickets(case):
        key = str(ticket.get("key"))
        if keys is not None and key not in keys:
            continue
        try:
            remote = await adapter.read_status(key)
        except TicketingError as exc:
            logger.info("CTEM followed ticket %s not read: %s", key, exc)
            # The failed read is kept on the ticket's own record, so the case shows it (no silent skip); written in
            # place, the other followed entries keep their identity for this loop.
            failed = {
                **ticket,
                "sync": {
                    **(ticket.get("sync") or {}),
                    "state": "out_of_date",
                    "error": str(exc)[:300],
                    "fix": (exc.fix or "")[:200],
                    "fix_code": exc.fix_code,
                },
            }
            case.tickets = [failed if t is ticket else t for t in (case.tickets or [])]
            notes.append(f"the followed ticket {key} could not be read, kept as it was for the next pass: {exc}")
            continue
        before = ticket.get("status")
        if _legacy_relink_retired(ticket):
            ticket = _follow(case, ticket)
        moved = before != remote.status
        updated = {
            **ticket,
            "status": remote.status,
            "url": remote.url or ticket.get("url"),
            "at": now.isoformat() if moved else ticket.get("at", now.isoformat()),
            "sync": {
                **{k: v for k, v in (ticket.get("sync") or {}).items() if k not in ("error", "fix", "fix_code")},
                "state": "in_sync",
                "since": now.isoformat(),
                "external_status": remote.external_status,
            },
        }
        case.tickets = [updated if t is ticket else t for t in (case.tickets or [])]
        if not moved:
            continue
        evidence = f"{ticket.get('integration')}:{key}"
        db.add(
            CtemCaseEvent(
                case_id=case.id,
                actor="system",
                kind="ticket",
                at=now,
                from_value=before,
                to_value=remote.status,
                evidence=evidence,
            )
        )
        if closed_by_owner(updated):
            detach_ticket(db, case, updated, now, reason=owner_closure_reason(updated))
            notes.append(f"the followed ticket {key} was closed by its owner without the work done: detached")
        elif remote.status == "done" and case.state in OPEN_STATES and getattr(sync, "done_starts_retest", True):
            _raise_retest(events, case, now, db=db, ticket=updated)
            notes.append(f"the followed ticket {key} is done: the re-test of the assets it covers is asked")
        else:
            notes.append(f"the followed ticket {key} is {remote.status}")
    return notes


def _followed_repository(key: str) -> str:
    """The ``owner/name`` a GitHub issue key (``owner/name#N``) names, ``""`` for any other key."""
    head, sep, _ = key.partition("#")
    return head if sep and "/" in head else ""


async def pull_followed_tickets_routed(
    db: AsyncSession,
    case: CtemCase,
    behaviors: Any,
    *,
    adapters: dict[tuple[str, str], TicketingAdapter | str] | None = None,
    events: case_loop.PendingEvents | None = None,
    now: datetime | None = None,
) -> list[str]:
    """#6225 on a team-routed organization: read the followed tickets of *case*, each with its own behaviour.

    Each followed ticket is read status-only (:func:`pull_followed_tickets`) with the adapter of the
    behaviour it belongs to (:func:`ticket_target`, the Default for a ticket naming none). A ticket whose
    behaviour is gone or reaches no adapter is not read, and a note says why. The caller commits.
    """
    groups: dict[tuple[str, str], set[str]] = {}
    for ticket in followed_tickets(case):
        key = str(ticket.get("key"))
        groups.setdefault((ticket_target(ticket), _followed_repository(key)), set()).add(key)
    notes: list[str] = []
    for (target_id, repository), keys in groups.items():
        behavior = behaviors.by_id(target_id)
        if behavior is None or not behavior.configured:
            notes.extend(
                f"the followed ticket {key} was not read: its ticket behavior {target_id!r} no longer opens tickets"
                for key in sorted(keys)
            )
            continue
        cache_key = (behavior.id, repository)
        if adapters is not None and cache_key in adapters:
            adapter = adapters[cache_key]
        else:
            adapter = await adapter_for(db, target=behavior, repository=repository)
            if adapters is not None:
                adapters[cache_key] = adapter
        if isinstance(adapter, str):
            notes.extend(f"the followed ticket {key} was not read: {adapter}" for key in sorted(keys))
            continue
        notes.extend(await pull_followed_tickets(db, case, adapter, behavior.sync, events=events, now=now, keys=keys))
    return notes


def _sync_record(state: str, now: datetime, adapter: Any, correlation: str, **extra: Any) -> dict[str, Any]:
    return {
        "state": state,
        "since": now.isoformat(),
        "provider": getattr(adapter, "provider", ""),
        "correlation": correlation,
        **extra,
    }


# --- Sync steps (the caller commits) ------------------------------------------


#: Why a relink or a recreate changed nothing (#3174), a stable code the case page words in the reader's language.
RELINK_REFUSALS = ("key_unreadable", "already_linked", "no_ticket_to_replace", "case_not_open", "not_connected")
#: The relink actions that changed the case (``pending``: the new ticket's creation failed and is retried).
RELINK_DONE = ("relinked", "created", "pending")
#: Why a detach changed nothing (#4935).
DETACH_REFUSALS = ("no_ticket_to_detach", "not_connected")


@dataclass
class SyncOutcome:
    """What one sync step did."""

    created: bool = False
    updated: bool = False
    retest_requested: bool = False
    error: str = ""
    notes: list[str] = field(default_factory=list)
    #: The step :func:`sync_case` took: ``created``, ``pushed``, ``pulled`` or ``none``; ``relinked`` (#3174).
    action: str = "none"
    #: Why an agent's ``create`` opened nothing (#2901): ``{code, reason, resets_at?}``, else empty.
    refused: dict[str, str] = field(default_factory=dict)
    #: Why a relink or a recreate changed nothing (#3174): one of ``RELINK_REFUSALS``, else empty.
    code: str = ""
    #: The description of the ticket this step created (#4835), so the caller reads it back; else empty.
    description: str = ""
    #: What became of the approved steps handed to an existing ticket (#6448), ``None`` when none were.
    steps: StepsDelivery | None = None
    #: The key of the ticket a relink linked, or found linked, as the tracker writes it (#6564); else empty.
    linked_key: str = ""
    #: The ticket's title as this step read it (#6695); empty when it was not read.
    remote_title: str = ""


async def ensure_ticket(
    db: AsyncSession,
    case: CtemCase,
    adapter: TicketingAdapter,
    sync: Any,
    *,
    integration: str,
    base_url: str = "",
    now: datetime | None = None,
    preconditions: Sequence[str] = (),
    steps: Sequence[str] = (),
    policy: Any = None,
    target: str = "",
    asset_lines: Sequence[str] = (),
    attachment: str = "",
    shown_priority: str = "",
    pinned: bool = False,
    replaces: str = "",
) -> SyncOutcome:
    """Give *case* its ticket, once: the managed ticket, else one found by correlation, else a new one.

    A refused creation is kept on the case as a pending entry with its error and
    fix (#2888), which the scheduled pass retries; a success replaces it. The new
    ticket carries *preconditions* (#2947) and the approved *steps* (#4801). With
    *policy* (an agent's create, #4904) the members the eligibility policy sets apart
    are left off the ticket's asset line.

    *target* (#5153) is the named target the ticket belongs to: one ticket per (case,
    target), on its own correlation (:func:`ctem_ticketing_targets.correlation_for`; the
    legacy ``default`` keeps the case's). Its *asset_lines* (the assets routed to it,
    grouped by owner) replace the case-wide asset line, and *attachment* (the CSV of a
    list too long for the body) is attached to the new ticket.

    *shown_priority* (#5645) is the priority the case shows its reader: a case with no loop severity
    takes its severity (:func:`ticket_severity`). A ticket created with no priority sent says why in
    the outcome's notes (``priority: not sent, <reason>``), never a bare success.

    *pinned* (#6692): the ticket takes the place of one a person gave to its behaviour (#5541), so routing never
    moves it either; a pending creation keeps it for its retry. *replaces* is the key of the ticket whose place it
    takes: a pending creation keeps it, so the retry stays with the same behaviour (:func:`pinned_targets`).
    """
    now = now or datetime.now(UTC)
    outcome = SyncOutcome()
    pinned = pinned or bool(((pending_creation(case, target) or {}).get("sync") or {}).get("pinned"))
    if target:
        if managed_ticket(case, target) is not None:
            outcome.notes.append("already linked")
            return outcome
    elif managed_ticket(case) is not None or adopt_recorded_ticket(case, adapter, integration=integration, now=now):
        outcome.notes.append("already linked")
        return outcome
    from app.services import ctem_case_versions

    # #4331, #4835: the ticket lists the case's own affected members, as the case page builds them.
    scope = (
        await ctem_case_versions.ticket_scope(db, case, policy=policy, now=now)
        if ctem_case_versions.policy_active(policy)
        else await ctem_case_versions.ticket_scope(db, case)
    )
    assets = (list(scope["names"]), int(scope["more"])) if scope and scope["names"] else None
    draft = draft_of(
        case,
        sync,
        base_url=base_url,
        provider=adapter.provider,
        preconditions=preconditions,
        assets=None if target and asset_lines else assets,
        steps=steps,
        now=now,
        shown_priority=shown_priority,
    )
    if target:
        draft = targeted_draft(case, draft, target=target, asset_lines=asset_lines)
    try:
        remote = await adapter.find(draft.correlation)
        # #4935: a ticket detached from the case (closed by its owner, or by a person) is never taken back.
        # #6692: nor is the one another behaviour holds: a shared ticket carries the case's own label.
        if remote is not None and any(
            str(t.get("key") or "") == remote.key
            and (is_detached(t) or bool(target and t.get("sync") and not is_retired(t)))
            for t in case.tickets or []
            if isinstance(t, dict)
        ):
            remote = None
        if remote is None:
            remote = await adapter.create(draft)
            outcome.created = True
    except TicketingError as exc:
        outcome.error = str(exc)
        logger.warning("CTEM ticket for case %s not created: %s", case.id, exc)
        _record_failed_creation(
            case,
            adapter,
            draft.correlation,
            exc,
            integration=integration,
            now=now,
            preconditions=preconditions,
            steps=steps,
            target=target,
            pinned=pinned,
            replaces=replaces,
        )
        return outcome
    _drop_pending_creation(case, target)
    # #6448: a ticket this call opened is the sync's own; one found by its label keeps what the case knew of it,
    # else its origin is read from the ticket before the first write.
    known = (
        {
            "origin": ownership.CREATED,
            # #5688: a ticket this call wrote is in the current format; one found by correlation is rewritten once.
            "body_format": BODY_FORMAT,
            "body_digest": await _written_digest(adapter, remote.key),
            "title_written": draft.title,
            # #6005: the steps it was written with, read back by every later body rewrite.
            **_plan_record(steps),
        }
        if outcome.created
        else _earlier_record(case, remote.key)
    )
    case_loop.record_ticket(
        db,
        case,
        integration=integration,
        key=remote.key,
        url=remote.url or None,
        status=remote.status,
        now=now,
        sync=_sync_record(
            "in_sync",
            now,
            adapter,
            draft.correlation,
            external_status=remote.external_status,
            priority=remote.priority,
            **known,
            **_target_extra(target),
            **({"pinned": True} if pinned else {}),
        ),
    )
    if outcome.created and attachment:
        await attach_assets(adapter, remote.key, attachment)
    if outcome.created:
        outcome.description = draft.description
        unsent = priority_not_sent(adapter, draft)
        if unsent:
            outcome.notes.append(f"priority: not sent, {unsent}")
        _note_scope_disagreement(db, case, scope, now)
        await _note_refused_fields(db, case, adapter, remote, now, comment=True)
    return outcome


#: #4835: the reason of the case note naming what the version read and the case's members disagree on.
SCOPE_DISAGREEMENT_REASON = "ticket scope #4835: the version read and the case's members disagree"


def scope_disagreement(scope: Mapping[str, Any] | None) -> str | None:
    """#4835: the note text when the version read and the case's members disagree, else ``None`` (pure).

    ``joined``: inventory assets read below a fix that are not members (left off the ticket);
    ``unread``: members with no reading of the product (listed, doubt counts as exposure).
    """
    if not scope:
        return None
    parts = []
    if scope.get("joined"):
        parts.append("not members, left off the ticket: " + ", ".join(scope["joined"]))
    if scope.get("unread"):
        parts.append("members with no product reading, listed: " + ", ".join(scope["unread"]))
    return "; ".join(parts)[: case_loop.COLUMN_MAX] if parts else None


def _note_scope_disagreement(db: AsyncSession, case: CtemCase, scope: Mapping[str, Any] | None, now: datetime) -> None:
    """#4835: one ``note`` on the case naming the disagreement the ticket's asset line settled."""
    text = scope_disagreement(scope)
    if text:
        db.add(
            CtemCaseEvent(
                case_id=case.id, actor="system", kind="note", at=now, to_value=text, reason=SCOPE_DISAGREEMENT_REASON
            )
        )


async def _note_refused_fields(
    db: AsyncSession, case: CtemCase, adapter: Any, remote: RemoteTicket, now: datetime, *, comment: bool
) -> None:
    """A ticket written without some mapped fields (#4483): said on the case sync status and, at create, on the ticket.

    Never a silent half-filled ticket: the sync status names the fields and the fix
    (``fix_ticketing_field``); the first comment of a new ticket says the same.
    """
    refused = tuple(getattr(remote, "refused", ()) or ())
    if not refused:
        return
    names = ", ".join(refused)
    error = f"{adapter.provider} refused the mapped field(s) {names}: the ticket was written without them"
    if comment:
        try:
            await adapter.comment(
                remote.key,
                f"XTM One could not set {names} on this ticket (the project refused it): set it by hand, "
                "and fix the ticketing sync settings in XTM One.",
            )
        except TicketingError as exc:
            logger.warning("CTEM ticket %s: refused-field comment not written: %s", remote.key, exc)
    ticket = managed_ticket(case)
    if ticket is not None:
        _mark(
            db,
            case,
            ticket,
            adapter,
            "error",
            now,
            error=error,
            fix=f"fix the Jira field {names} in the ticketing sync settings",
            fix_code="fix_ticketing_field",
        )


def linked_state_comment(case: CtemCase, *, closing: bool, base_url: str = "") -> str:
    """What a closure or a reopening of *case* says on a ticket the sync did not create (#6448, pure)."""
    state = f"is {humanize(case.state).lower()}" if closing else f"is open again because {reopen_reason(case)}"
    return (
        f"XTM One: {case_reference(case, base_url)} {state}. This ticket was not created by XTM One: "
        "its text, its fields and its status are left to its owner."
    )


async def _tell_linked(
    db: AsyncSession,
    case: CtemCase,
    ticket: dict[str, Any],
    adapter: TicketingAdapter,
    *,
    closing: bool,
    base_url: str = "",
    now: datetime,
) -> SyncOutcome:
    """Say a closure or a reopening of *case* on a ticket the sync did not create, once, in one comment (#6448).

    Nothing else is written on the ticket: no title, priority, due date, mapped field nor status. A refused
    comment is an ``error`` on the sync record, retried at the next pass. The caller commits.
    """
    key = str(ticket["key"])
    try:
        await adapter.comment(key, linked_state_comment(case, closing=closing, base_url=base_url))
    except TicketingError as exc:
        _mark(db, case, ticket, adapter, "error", now, error=str(exc), fix=exc.fix, fix_code=exc.fix_code)
        return SyncOutcome(error=str(exc))
    record = {k: v for k, v in (ticket.get("sync") or {}).items() if k not in (*_FAILED_READ_KEYS, "told")}
    said = {"told": TOLD_CLOSED} if closing else {"reopen_declined_at": now.isoformat()}
    case_loop.record_ticket(
        db,
        case,
        integration=str(ticket.get("integration")),
        key=key,
        url=ticket.get("url"),
        status=str(ticket.get("status") or "open"),
        now=now,
        sync={**record, "state": "in_sync", "since": now.isoformat(), **said},
    )
    what = "closed" if closing else "open again"
    return SyncOutcome(
        updated=True,
        notes=[
            f"the ticket {key} was written outside the sync: a comment says the case is {what}, "
            "its text, fields and status are unchanged"
        ],
    )


async def push_case_state(
    db: AsyncSession,
    case: CtemCase,
    adapter: TicketingAdapter,
    sync: Any,
    *,
    base_url: str = "",
    now: datetime | None = None,
    target: str = "",
) -> SyncOutcome:
    """Carry a case change to its ticket (of *target*, #5153): fields, and the status the case state asks for.

    #6448: only a ticket the sync created is written (:func:`ticket_origin`); any other gets one comment.
    """
    now = now or datetime.now(UTC)
    outcome = SyncOutcome()
    ticket = managed_ticket(case, target)
    if ticket is None:
        return outcome
    if closed_by_owner(ticket):
        # #4935: a ticket its owner closed without the work done is never written again: detached.
        detach_ticket(db, case, ticket, now, reason=owner_closure_reason(ticket))
        outcome.updated = True
        outcome.code = DETACHED_BY_OWNER
        outcome.notes.append("the ticket was closed without the work done: detached from the case")
        return outcome
    wanted = target_status(case)
    reopen = needs_reopen(case, ticket)
    told = (ticket.get("sync") or {}).get("told") == TOLD_CLOSED
    correlation = (ticket.get("sync") or {}).get("correlation") or correlation_of(case)
    # #5937: a ticket other open cases follow too is never moved, nor rewritten, for one case alone.
    others = await linked_cases(db, case, ticket) if (wanted or reopen) else []
    if wanted and others:
        # A terminal state on one case takes that case off the ticket; the ticket and the other cases stay.
        outcome.updated = True
        outcome.code = DETACHED_SHARED
        outcome.notes.append("the ticket is shared: this case left it, its status was not changed")
        state = f"the case is {humanize(case.state).lower()}"
        outcome.notes += await _leave_ticket(
            db,
            case,
            ticket,
            adapter,
            sync,
            others,
            reason=f"{state} while {len(others)} other open case(s) follow the ticket",
            said=state,
            base_url=base_url,
            now=now,
        )
        return outcome
    if others:
        draft = shared_draft(
            [case, *others], sync, correlation=correlation, base_url=base_url, provider=adapter.provider, now=now
        )
    else:
        draft = draft_of(case, sync, base_url=base_url, provider=adapter.provider, now=now)
    on_reopen = getattr(sync, "on_reopen", "reopen")
    if reopen and on_reopen == "off":
        # #4935: the settings never reopen a ticket: one case note, and the ticket waits for a newer failed re-test.
        db.add(
            CtemCaseEvent(
                case_id=case.id,
                actor="system",
                kind="note",
                at=now,
                to_value=(
                    f"ticket {ticket.get('integration')}:{ticket.get('key')} not reopened (on_reopen off): "
                    f"{reopen_reason(case)}"
                )[: case_loop.COLUMN_MAX],
                reason=REOPEN_OFF_REASON,
                evidence=f"{ticket.get('integration')}:{ticket.get('key')}",
            )
        )
        case_loop.record_ticket(
            db,
            case,
            integration=str(ticket.get("integration")),
            key=str(ticket["key"]),
            url=ticket.get("url"),
            status=str(ticket.get("status") or "done"),
            now=now,
            sync={**(ticket.get("sync") or {}), "reopen_declined_at": now.isoformat()},
        )
        outcome.notes.append("on_reopen off: the ticket was not reopened, a case note says why")
        return outcome
    if not (reopen and on_reopen == "linked"):
        try:
            origin = await ticket_origin(case, ticket, adapter, others=others)
        except TicketingError as exc:
            # Nothing is written on a ticket nobody could tell the owner of: said on the case, retried next pass.
            _mark(db, case, ticket, adapter, "error", now, error=str(exc), fix=exc.fix, fix_code=exc.fix_code)
            outcome.error = str(exc)
            return outcome
        ticket = managed_ticket(case, target) or ticket
        if origin != ownership.CREATED:
            if not (wanted or reopen or told):
                return outcome
            return await _tell_linked(
                db, case, ticket, adapter, closing=bool(wanted) and not reopen, base_url=base_url, now=now
            )
    # #4974: read once, before any write, so every ticket record of this push sees the same gate state.
    gated = await ctem_gate_order.waits_on_gate(db, case)
    try:
        if reopen and on_reopen == "linked":
            plan = recorded_plan(ticket) or []
            fresh = draft_of(case, sync, base_url=base_url, provider=adapter.provider, now=now, steps=plan)
            linked = await adapter.create(fresh)
            await adapter.comment(
                linked.key, f"Reopened from {ticket.get('key')}. {reopen_comment(case, base_url=base_url)}"
            )
            case_loop.record_ticket(
                db,
                case,
                integration=str(ticket.get("integration")),
                key=linked.key,
                url=linked.url or None,
                status=linked.status,
                now=now,
                gated=gated,
                sync=_sync_record(
                    "in_sync",
                    now,
                    adapter,
                    correlation,
                    external_status=linked.external_status,
                    priority=linked.priority,
                    **_target_extra(ticket_target(ticket)),
                    # #6448: the new ticket is the sync's own, whoever wrote the one it follows.
                    **{k: v for k, v in _pin_extra(ticket).items() if k in ("pinned", "moved_from")},
                    origin=ownership.CREATED,
                    body_format=BODY_FORMAT,
                    body_digest=await _written_digest(adapter, linked.key),
                    title_written=fresh.title,
                    **_plan_record(plan),
                ),
            )
            await _note_refused_fields(db, case, adapter, linked, now, comment=True)
            outcome.created = True
            return outcome
        # #5871: a ticket shared with a sibling case may already be open again; only the push that reopens it comments.
        moved = reopen and (await adapter.read_status(str(ticket["key"]))).status != "open"
        remote = await adapter.update(str(ticket["key"]), draft, status="open" if reopen else wanted)
        if moved:
            # #4935: every automatic reopen says on the ticket which case and why.
            try:
                await adapter.comment(str(ticket["key"]), reopen_comment(case, base_url=base_url, others=others))
            except TicketingError as exc:
                logger.warning("CTEM ticket %s reopened without its comment: %s", ticket.get("key"), exc)
    except TicketingError as exc:
        fix, fix_code = exc.fix, exc.fix_code
        if others:
            # #5937: never a fix hint (a status mapping) that would move a ticket other cases follow.
            fix = (
                f"the ticket is shared with {len(others)} other open case(s); detach it from this case "
                "instead of changing the ticket"
            )
            fix_code = "relink_case"
        _mark(db, case, ticket, adapter, "error", now, error=str(exc), fix=fix, fix_code=fix_code)
        outcome.error = str(exc)
        return outcome
    case_loop.record_ticket(
        db,
        case,
        integration=str(ticket.get("integration")),
        key=str(ticket["key"]),
        url=remote.url or ticket.get("url"),
        status=remote.status,
        now=now,
        gated=gated,
        sync=_sync_record(
            "in_sync",
            now,
            adapter,
            correlation,
            external_status=remote.external_status,
            priority=remote.priority,
            closed_by_case=bool(wanted) and not reopen,
            **_target_extra(ticket_target(ticket)),
            **_with_title(_pin_extra(ticket), draft.title),
        ),
    )
    _stamp_title(_followers(case, ticket, others)[1:], draft.title)
    await _note_refused_fields(db, case, adapter, remote, now, comment=False)
    outcome.updated = True
    return outcome


#: The body format a ticket was last written in, or checked against and left as it was (:func:`_settled`). An open
#: ticket of the sync without it is looked at once. #6608: approved steps are the only instruction of a ticket.
BODY_FORMAT = "markdown-6608"
#: The format before #6608: the same text on a ticket with no approved steps.
BODY_FORMAT_5688 = "markdown-5688"
#: #6608: ``sync.kept_check`` of a description compared with the ticket's history (:func:`_replace_body`). One kept for
#: its lines without it is compared once more.
KEPT_CHECK = "history"
#: What a sync record carries once its description was looked at under the current rules.
_CHECKED: dict[str, Any] = {"body_format": BODY_FORMAT, "kept_check": KEPT_CHECK}


def _compare_again(record: Mapping[str, Any]) -> bool:
    """Whether a description kept for the lines it holds was never compared with the ticket's history (pure, #6608)."""
    return record.get("body_kept") == ownership.KEPT_DROPS and record.get("kept_check") != KEPT_CHECK


def _format_due(record: Mapping[str, Any]) -> bool:
    """Whether the description of a sync *record* was never written in, nor checked against, the current format (pure).

    One a person edited stays theirs. One kept for the lines it holds is compared once more: before #6608 the
    Fix line of some remediation kinds, then the former title and assets of the case, were taken for a person's.
    """
    if _compare_again(record):
        return True
    return record.get("body_format") != BODY_FORMAT and record.get("body_kept") in (None, "", ownership.KEPT_DROPS)


def _settled(plans: Sequence[tuple[Mapping[str, Any], Sequence[str]]]) -> bool:
    """Whether a description of an earlier format stays as it is (pure, #6608), from each record and its approved steps.

    A kept one stays when a comment has since carried another plan than the recorded one, which a rewrite would
    contradict. Else, with no approved steps, a #5688 text is already right, and a kept one stays once it was
    compared with the ticket's history.
    """
    if any(
        r.get("body_kept") and r.get("comment_plan") and r["comment_plan"] != ownership.body_digest("\n".join(steps))
        for r, steps in plans
    ):
        return True
    return not any(steps for _record, steps in plans) and all(
        not _compare_again(r) and (r.get("body_kept") or r.get("body_format") == BODY_FORMAT_5688)
        for r, _steps in plans
    )


def body_rewrite_due(ticket: dict[str, Any]) -> bool:
    """*ticket* is still open and not in the current format (pure): not known to be a person's (#6448), nor left alone.

    Only a first sort: :func:`_settled` then reads its approved steps, and :func:`ticket_origin` asks for the
    proof that the sync created it.
    """
    sync = ticket.get("sync") or {}
    return (
        bool(sync)
        and _format_due(sync)
        and ownership.origin_of(ticket) != ownership.LINKED
        and str(ticket.get("status") or "open") in ("open", "in_progress")
    )


async def own_draft(
    db: AsyncSession,
    case: CtemCase,
    sync: Any,
    *,
    base_url: str = "",
    provider: str = "jira",
    now: datetime | None = None,
    with_assets: bool = True,
    steps: Sequence[str] | None = None,
) -> TicketDraft:
    """The body *case* alone carries on its ticket: :func:`draft_of` with its preconditions, approved steps and assets.

    The same inputs as ticket creation, used by :func:`rewrite_body_once` and by :func:`render_shared`
    when a ticket rendered shared is left with *case* alone (#5937), so neither drops the "Before
    applying" line, the steps approved at the Mobilize gate or the affected-assets list. *steps*
    (#6005) are the ones the ticket was written with (:func:`recorded_plan`); ``None`` reads the
    decision's.
    """
    from app.services import ctem_case_versions

    assets = None
    if with_assets:
        scope = await ctem_case_versions.ticket_scope(db, case)
        assets = (list(scope["names"]), int(scope["more"])) if scope and scope["names"] else None
    return draft_of(
        case,
        sync,
        base_url=base_url,
        provider=provider,
        preconditions=await remediation_preconditions(db, case.id),
        assets=assets,
        steps=steps if steps is not None else await approved_steps(db, case.id),
        now=now,
    )


def recorded_plan(ticket: dict[str, Any] | None) -> list[str] | None:
    """The steps *ticket* was written with (#6005), ``None`` for a ticket written before they were recorded."""
    sync = (ticket or {}).get("sync") or {}
    kept = sync.get("plan_steps")
    return _as_plan(clean_steps(kept), sync.get("plan_proposed")) if isinstance(kept, list) else None


#: #6005: the note a sync with ``steps`` adds when the ticket's steps section was rewritten.
STEPS_REWRITTEN = "steps: the ticket's steps section was rewritten"
#: #6448: the note it adds when they went on the ticket as one comment, its description left as it is.
STEPS_COMMENTED = "steps: the ticket's description is unchanged, one comment carries the steps: "


@dataclass(frozen=True)
class StepsDelivery:
    """What became of the approved steps handed to an existing ticket (#6448)."""

    note: str
    #: The steps section of the description was rewritten.
    rewritten: bool = False
    #: One comment carries the steps, the description left as it is.
    commented: bool = False
    #: Why the ticketing system refused them, ``""`` otherwise.
    error: str = ""


#: The line :func:`ctem_ticketing_targets.assets_block` ends a long list with.
_CSV_LINE = re.compile(r"^(\d+) more assets in the attached CSV \((\d+) in all\)\.$")


async def _plan_comment(
    db: AsyncSession,
    case: CtemCase,
    steps: Sequence[str],
    *,
    provider: str,
    base_url: str = "",
    asset_lines: Sequence[str] = (),
) -> str:
    """The comment that hands *case*'s plan to a ticket the sync did not create (#6448).

    The case link, the approved steps and the affected assets (*asset_lines*, those routed to the ticket's
    team), within the length the ticketing system takes: the assets keep at most half of it.
    """
    from app.services import ctem_case_versions

    text = (
        f"XTM One: {case_reference(case, base_url)} is worked on this ticket. "
        "The ticket's own text, fields and status are left to its owner."
    )
    # The CSV of a long list is attached to a ticket the sync opens, never to this one: the rest is on the case.
    assets = [_CSV_LINE.sub(r"\1 more assets, listed on the case (\2 in all).", line) for line in asset_lines]
    if not assets:
        scope = await ctem_case_versions.ticket_scope(db, case)
        if scope and scope["names"]:
            assets = [ASSETS_SECTION_HEADING, "", *(f"- {name}" for name in scope["names"])]
            if scope["more"]:
                assets.append(f"- and {int(scope['more'])} more (listed on the case)")
    limit = DESCRIPTION_LIMITS.get(provider, DESCRIPTION_LIMITS["servicenow"])
    if len("\n".join(assets)) > limit // 2:
        while assets and len("\n".join(assets)) > limit // 2 - 60:
            assets.pop()
        assets.append("- the others are listed on the case")
    tail = "\n".join(assets)
    block = _steps_lines(steps, limit - len(text) - len(tail) - 6)
    return "\n".join([text, "", *block, *(["", tail] if tail else [])])


async def deliver_steps(
    db: AsyncSession,
    case: CtemCase,
    adapter: Any,
    sync: Any,
    steps: Sequence[str],
    *,
    base_url: str = "",
    now: datetime | None = None,
    target: str = "",
    asset_lines: Sequence[str] = (),
) -> StepsDelivery:
    """Put *steps* on the open managed ticket of *case* (of *target*, #5153), once per plan. The caller commits.

    - A ticket the sync created: its steps section is rewritten (#6005), on a ticket several cases follow the
      section of *case* alone.
    - A ticket the sync did not create (:func:`ticket_origin`), or a description a person edited: one comment
      carries them (#6448), the text left as it is. ``comment_plan`` keeps the plan last said, so the same plan
      is never said twice.
    - A refusal of the ticketing system: nothing is recorded as written, the sync record is an ``error`` and
      keeps the plan (``undelivered_steps``), which the next pass hands over again.

    The answer's note says what was written, or why nothing was.
    """
    ticket = managed_ticket(case, target)
    unchanged = "steps: nothing written, "
    if ticket is None:
        return StepsDelivery(unchanged + "the case has no ticket")
    if str(ticket.get("status") or "open") not in ("open", "in_progress"):
        return StepsDelivery(unchanged + "the ticket is no longer open")
    plan = clean_steps(steps)
    now = now or datetime.now(UTC)
    key = str(ticket["key"])
    said = ownership.body_digest("\n".join(plan))
    provider = str(getattr(adapter, "provider", "jira"))
    others = await linked_cases(db, case, ticket)
    kept = ownership.KEPT_LINKED
    written: dict[str, Any] = {}
    try:
        created = await ticket_origin(case, ticket, adapter, others=others) == ownership.CREATED
        ticket = managed_ticket(case, target) or ticket
        record = ticket.get("sync") or {}
        before = recorded_plan(ticket)
        # #6637: the same steps, approved since, are written again under the heading that says so.
        approved_since = isinstance(before, ProposedSteps) and not isinstance(plan, ProposedSteps)
        if created and plan == before and not approved_since:
            _delivered(db, case, ticket, now)
            return StepsDelivery(unchanged + "the ticket already lists these steps")
        if created and getattr(adapter, "rewrite_body", None) is None:
            return StepsDelivery(unchanged + "this ticketing system's description cannot be rewritten")
        if created and (others or record.get("shared_signature")):
            gone = await left_cases(db, case, ticket)
            kept, _steps = await _render_group(
                db, case, ticket, adapter, sync, others, base_url=base_url, now=now, plan=plan, gone=gone
            )
            ticket = managed_ticket(case, target) or ticket
        elif created:
            draft = await own_draft(
                db,
                case,
                sync,
                base_url=base_url,
                provider=provider,
                now=now,
                with_assets=not asset_lines,
                steps=plan,
            )
            if target:
                draft = targeted_draft(case, draft, target=target, asset_lines=asset_lines)
            draft = _on_correlation(draft, str(record.get("correlation") or ""))
            old = (
                before
                if before is not None
                else [*await approved_steps(db, case.id), *await _unapproved_on(db, case, ticket)]
            )
            kept, digest = await _replace_body(adapter, key, draft, [record], replaced=old)
            written = {**_plan_record(plan), "body_format": BODY_FORMAT, "body_digest": digest, "body_kept": ""}
        if not kept:
            _delivered(db, case, ticket, now, **written)
            return StepsDelivery(STEPS_REWRITTEN, rewritten=True)
        if record.get("comment_plan") == said:
            _delivered(db, case, ticket, now)
            return StepsDelivery(unchanged + f"{kept}, and a comment already carries these steps")
        if created:
            await _say_kept(adapter, key, kept, [case], plan, base_url=base_url)
            if others:
                _stamp_group(db, _followers(case, ticket, others), now, {"body_kept": kept})
                ticket = managed_ticket(case, target) or ticket
        else:
            await adapter.comment(
                key,
                await _plan_comment(db, case, plan, provider=provider, base_url=base_url, asset_lines=asset_lines),
            )
    except TicketingError as exc:
        logger.warning("CTEM ticket %s: the approved steps were not written: %s", key, exc)
        error = f"the approved steps are not on the ticket {key}: {exc}"
        _stamp_sync(case, managed_ticket(case, target) or ticket, **_owed_record(plan))
        _mark(
            db,
            case,
            managed_ticket(case, target) or ticket,
            adapter,
            "error",
            now,
            error=error,
            fix=exc.fix,
            fix_code=exc.fix_code,
        )
        return StepsDelivery(f"steps: not written, the ticketing system refused them: {exc}", error=error)
    _delivered(db, case, ticket, now, comment_plan=said, **({"body_kept": kept} if created else {}))
    return StepsDelivery(STEPS_COMMENTED + kept, commented=True)


def _delivered(db: AsyncSession, case: CtemCase, ticket: dict[str, Any], now: datetime, **written: Any) -> None:
    """Record on *ticket* that its plan is delivered (#6448): *written*, and no refusal left of an earlier try."""
    record = dict(ticket.get("sync") or {})
    record.pop("undelivered_proposed", None)
    if record.pop("undelivered_steps", None):
        record = {k: v for k, v in record.items() if k not in _FAILED_READ_KEYS}
        # #6695: a title still refused stays an error.
        record.update(_state_after_read({"sync": record}, str(ticket.get("status") or "open")))
    case_loop.record_ticket(
        db,
        case,
        integration=str(ticket.get("integration")),
        key=str(ticket["key"]),
        url=ticket.get("url"),
        status=str(ticket.get("status") or "open"),
        now=now,
        sync={**record, **written},
    )


async def _hand_steps(
    db: AsyncSession,
    case: CtemCase,
    adapter: Any,
    sync: Any,
    outcome: SyncOutcome,
    steps: Sequence[str],
    *,
    base_url: str = "",
    now: datetime | None = None,
    target: str = "",
    asset_lines: Sequence[str] = (),
) -> None:
    """After a sync step, hand *steps* to the ticket, else the plan a past refusal left there (#6448)."""
    ticket = managed_ticket(case, target)
    owed = (ticket or {}).get("sync") or {}
    plan = clean_steps(steps) or _as_plan(clean_steps(owed.get("undelivered_steps")), owed.get("undelivered_proposed"))
    if not plan:
        return
    if case.state not in OPEN_STATES and not outcome.error:
        # A closed case asks for no work: a plan still owed is dropped with it.
        if ticket is not None:
            _delivered(db, case, ticket, now or datetime.now(UTC))
        outcome.steps = StepsDelivery("steps: nothing written, the case is not open")
    elif outcome.error:
        # The ticket could not be reached: the plan waits on its record for the next pass.
        if ticket is not None:
            _stamp_sync(case, ticket, **_owed_record(plan))
        outcome.steps = StepsDelivery("steps: not written, the ticket could not be synced", error=outcome.error)
    else:
        outcome.steps = await deliver_steps(
            db, case, adapter, sync, plan, base_url=base_url, now=now, target=target, asset_lines=asset_lines
        )
        outcome.error = outcome.steps.error
    outcome.notes.append(outcome.steps.note)


async def _refresh_body(
    db: AsyncSession,
    case: CtemCase,
    adapter: Any,
    sync: Any,
    *,
    base_url: str = "",
    now: datetime | None = None,
    target: str = "",
    asset_lines: Sequence[str] = (),
) -> list[str]:
    """:func:`rewrite_body_once`, and the notes that say what it did to the ticket's description (#6448)."""
    before = ((managed_ticket(case, target) or {}).get("sync") or {}).get("body_kept")
    if await rewrite_body_once(
        db, case, adapter, sync, base_url=base_url, now=now, target=target, asset_lines=asset_lines
    ):
        return ["the ticket's description was rewritten in the current format"]
    kept = ((managed_ticket(case, target) or {}).get("sync") or {}).get("body_kept")
    if kept and kept != before:
        return [f"the ticket's description was left as it is: {kept}; a comment says so"]
    return []


async def rewrite_body_once(
    db: AsyncSession,
    case: CtemCase,
    adapter: Any,
    sync: Any,
    *,
    base_url: str = "",
    now: datetime | None = None,
    target: str = "",
    asset_lines: Sequence[str] = (),
) -> bool:
    """Rewrite the description of an open loop ticket of *case* once in the current format; ``True`` when written.

    The body is the one a new ticket would carry (approved steps, preconditions, assets, case link),
    on the ticket's own correlation; only the description changes. The sync record then carries
    ``body_format``, so a second sync writes nothing. A failed write is logged and retried at the
    next sync; an adapter with no ``rewrite_body`` (a provider that cannot) is left as it is.
    #6448: only a ticket the sync created is rewritten (:func:`ticket_origin`), and one whose text a person
    edited, or that lists steps the case does not hold, keeps it: one comment says so (``body_kept``), without
    the steps, which did not change (#6608).
    #6608: a ticket already in the #5688 format is rewritten only when it carries approved steps (:func:`_settled`).
    """
    ticket = managed_ticket(case, target)
    if ticket is None or getattr(adapter, "rewrite_body", None) is None:
        return False
    if str(ticket.get("status") or "open") in ("open", "in_progress"):
        # #5937: a ticket other open cases follow (or one rendered for several) is written as one shared
        # rendering, never with this case's body alone; a pre-fix shared ticket is rebuilt at its next sync.
        others = await linked_cases(db, case, ticket)
        if others or (ticket.get("sync") or {}).get("shared_signature"):
            return await render_shared(db, case, ticket, adapter, sync, base_url=base_url, now=now, others=others)
    if not body_rewrite_due(ticket):
        return False
    now = now or datetime.now(UTC)
    key = str(ticket["key"])
    plan = await _plan_of(db, case, ticket)
    # #6637: a live text that lists steps nobody approved is left alone, never rewritten for that alone.
    if _settled([(ticket.get("sync") or {}, plan)]) or await _unapproved_on(db, case, ticket):
        _stamp_sync(case, ticket, **_CHECKED)
        return False
    try:
        if await ticket_origin(case, ticket, adapter) != ownership.CREATED:
            return False
        ticket = managed_ticket(case, target) or ticket
        draft = await own_draft(
            db,
            case,
            sync,
            base_url=base_url,
            provider=getattr(adapter, "provider", "jira"),
            now=now,
            with_assets=not (target and asset_lines),
            steps=plan,
        )
        if target:
            draft = targeted_draft(case, draft, target=target, asset_lines=asset_lines)
        record = ticket.get("sync") or {}
        draft = _on_correlation(draft, str(record.get("correlation") or ""))
        kept, digest = await _replace_body(adapter, key, draft, [record])
        if kept and kept != record.get("body_kept"):
            await _say_kept(adapter, key, kept, [case], base_url=base_url)
    except TicketingError as exc:
        logger.warning("CTEM ticket %s not rewritten in the current format: %s", key, exc)
        return False
    written: dict[str, Any] = {**_CHECKED, "body_kept": kept}
    if not kept:
        written |= {"body_digest": digest, **_plan_record(plan)}
    case_loop.record_ticket(
        db,
        case,
        integration=str(ticket.get("integration")),
        key=key,
        url=ticket.get("url"),
        status=str(ticket.get("status") or "open"),
        now=now,
        sync={**record, **written},
    )
    return not kept


async def pull_ticket_status(
    db: AsyncSession,
    case: CtemCase,
    adapter: TicketingAdapter,
    sync: Any,
    *,
    remote: RemoteTicket | None = None,
    now: datetime | None = None,
    target: str = "",
    read_after: datetime | None = None,
) -> SyncOutcome:
    """Read the ticket's status (or take the one an inbound event carried) onto the case.

    A ticket that reaches ``done`` while the case is still worked asks for the
    re-test (``retest_requested``) when ``done_starts_retest``: the case closes
    on the re-test, never on the ticket. With *target* (#5153) the ticket of that
    named target, and the re-test waits until every ticket of the case is done.

    #6271: the read of a shared ticket (#5937) is written to every other open case following it
    (:func:`share_read`), a failed read too. With *read_after* (the scheduled pass: the start of its
    running lap), a ticket already read in sync after it (a shared read made for another case by a
    later pass of the lap) is not read again: one read per ticket per lap.
    """
    now = now or datetime.now(UTC)
    outcome = SyncOutcome()
    ticket = managed_ticket(case, target)
    if ticket is None:
        return outcome
    if remote is None and read_after is not None and read_this_lap(ticket, read_after):
        outcome.notes.append("the shared ticket was read for another case in this lap: not read again")
        return outcome
    if closed_by_owner(ticket):
        # #4935: a ticket set ``cancelled`` (by hand, or by a pull that could not detach it) is detached, never
        # overwritten by the next pull.
        detach_ticket(db, case, ticket, now, reason=owner_closure_reason(ticket))
        return SyncOutcome(
            updated=True,
            code=DETACHED_BY_OWNER,
            notes=["the ticket was closed without the work done: detached from the case"],
        )
    correlation = (ticket.get("sync") or {}).get("correlation") or correlation_of(case)
    try:
        remote = remote or await adapter.read_status(str(ticket["key"]))
    except TicketingError as exc:
        _mark(
            db,
            case,
            ticket,
            adapter,
            "out_of_date",
            now,
            error=str(exc),
            fix=exc.fix,
            fix_code=exc.fix_code,
            keep_since=True,
        )
        await share_read(db, case, ticket, adapter, now, failure=exc)
        outcome.error = str(exc)
        return outcome
    before = ticket.get("status")
    # #4974: a ticket moved in the ticketing system under an open gate never takes the case out of waiting_decision.
    gated = await ctem_gate_order.waits_on_gate(db, case)
    case_loop.record_ticket(
        db,
        case,
        integration=str(ticket.get("integration")),
        key=str(ticket["key"]),
        url=remote.url or ticket.get("url"),
        status=remote.status,
        now=now,
        gated=gated,
        sync=_sync_record(
            _state_after_read(ticket, remote.status)["state"],
            now,
            adapter,
            correlation,
            external_status=remote.external_status,
            priority=remote.priority or str((ticket.get("sync") or {}).get("priority") or ""),
            **{k: v for k, v in _state_after_read(ticket, remote.status).items() if k != "state"},
            closed_by_case=bool((ticket.get("sync") or {}).get("closed_by_case"))
            and remote.status in ("done", "cancelled"),
            # #4935: a reopen ``on_reopen: off`` declined stays declined until a newer failed re-test.
            reopen_declined_at=(ticket.get("sync") or {}).get("reopen_declined_at"),
            remote_title=_title_seen(ticket, remote),
            **_target_extra(ticket_target(ticket)),
            **_pin_extra(ticket),
        ),
    )
    outcome.updated = before != remote.status
    outcome.remote_title = remote.title
    refreshed = managed_ticket(case, target)
    if refreshed is not None and closed_by_owner(refreshed):
        # #4935: closed by its owner without the work done: no re-test, detached, never reopened.
        others = await linked_cases(db, case, refreshed)
        detach_ticket(db, case, refreshed, now, reason=owner_closure_reason(refreshed))
        outcome.updated = True
        outcome.code = DETACHED_BY_OWNER
        outcome.notes.append("the ticket was closed by its owner without the work done: detached from the case")
        if others:
            # #5937: the closure reaches every case following the ticket: the answer names them.
            titles = ", ".join(f'"{" ".join(str(c.title or "").split())}"' for c in others[:SHARED_LIMIT])
            outcome.notes.append(
                f"the ticket was shared: {len(others)} other case(s) are detached from it at their next sync: {titles}"
            )
        return outcome
    if refreshed is not None:
        await share_read(db, case, refreshed, adapter, now, remote=remote)
    if (
        outcome.updated
        and remote.status == "done"
        and case.state in OPEN_STATES
        and getattr(sync, "done_starts_retest", True)
        and (not target or every_ticket_done(case))
    ):
        outcome.retest_requested = True
    return outcome


def read_this_lap(ticket: dict[str, Any], read_after: datetime) -> bool:
    """#6271: whether *ticket* was read in sync after *read_after*, the start of the running lap (pure).

    Strictly after: the first pass of a lap starts at the lap's start and stamps its reads with it, so a
    read stamped at the start belongs to the previous lap's last pass as much as to this one, and is read again.
    """
    sync = ticket.get("sync") or {}
    if sync.get("state") != "in_sync":
        return False
    since = _when(sync.get("since"))
    return since is not None and since > read_after


#: #6271: the keys of a failed read a shared successful read clears on the member cases.
_FAILED_READ_KEYS = ("error", "fix", "fix_code", "read_overdue")


async def share_read(
    db: AsyncSession,
    case: CtemCase,
    ticket: dict[str, Any],
    adapter: Any,
    now: datetime,
    *,
    remote: RemoteTicket | None = None,
    failure: TicketingError | None = None,
) -> int:
    """#6271: write one read of a shared ticket (#5937) to the other open cases following it.

    A successful read (*remote*) writes ``in_sync`` with its since, external status and priority on
    every member whose recorded status is the one read, each member keeping its own correlation, pins
    and ``body_format``; a member whose status differs is left to its own read, which moves it and asks
    its re-test. A failed read (*failure*) is written as :func:`_mark` writes it, the since of a running
    out-of-date kept. Only a ticket stamped ``shared_signature`` is looked up. Answers the members written.
    """
    if not (ticket.get("sync") or {}).get("shared_signature"):
        return 0
    integration = str(ticket.get("integration") or "")
    key = str(ticket.get("key") or "")
    written = 0
    for member in await linked_cases(db, case, ticket):
        own = _linked_ticket(member, integration, key)
        if own is None:
            continue
        if failure is not None:
            _mark(
                db,
                member,
                own,
                adapter,
                "out_of_date",
                now,
                error=str(failure),
                fix=failure.fix,
                fix_code=failure.fix_code,
                keep_since=True,
            )
            written += 1
            continue
        if remote is None or str(own.get("status") or "") != remote.status:
            continue
        previous = own.get("sync") or {}
        record = {k: v for k, v in previous.items() if k not in _FAILED_READ_KEYS}
        record.update(
            **_state_after_read(own, remote.status),
            since=now.isoformat(),
            provider=getattr(adapter, "provider", previous.get("provider", "")),
            correlation=previous.get("correlation") or correlation_of(member),
            external_status=remote.external_status,
            priority=remote.priority or str(previous.get("priority") or ""),
            remote_title=_title_seen(own, remote),
        )
        case_loop.record_ticket(
            db,
            member,
            integration=integration,
            key=key,
            url=remote.url or own.get("url"),
            status=remote.status,
            now=now,
            sync=record,
        )
        written += 1
    return written


def _mark(
    db: AsyncSession,
    case: CtemCase,
    ticket: dict[str, Any],
    adapter: Any,
    state: str,
    now: datetime,
    *,
    error: str = "",
    fix: str = "",
    fix_code: str = "check_integration",
    keep_since: bool = False,
) -> None:
    """Write a sync state that is not ``in_sync`` (the since of a running out-of-date is kept)."""
    previous = dict(ticket.get("sync") or {})
    since = previous.get("since") if keep_since and previous.get("state") == state else now.isoformat()
    record = {
        **previous,
        "state": state,
        "since": since or now.isoformat(),
        "provider": getattr(adapter, "provider", previous.get("provider", "")),
        "error": error[:300],
        "fix": fix[:200],
        "fix_code": fix_code,
    }
    case_loop.record_ticket(
        db,
        case,
        integration=str(ticket.get("integration")),
        key=str(ticket["key"]),
        url=ticket.get("url"),
        status=str(ticket.get("status") or "open"),
        now=now,
        sync=record,
    )


# --- The ticket's title (#6695) ----------------------------------------------

#: What a sync record says of the title: ``title_written`` the one the sync last wrote, ``title_refused`` the one the
#: system refused with its error and fix, ``remote_title`` the ticket's own when a person renamed it since, and
#: ``title_noted`` the one of those the case history already names.
_TITLE_KEYS = ("title_written", "title_refused", "remote_title", "title_noted")
#: The reason of the case note that says a ticket was renamed in the ticketing system.
TICKET_RENAMED_REASON = "ticket renamed #6695"


def _with_title(record: Mapping[str, Any], title: str) -> dict[str, Any]:
    """*record* once *title* is on the ticket (pure): it is recorded, and the error of a refused one goes."""
    refused = record.get("title_refused") or {}
    kept = {k: v for k, v in record.items() if k not in _TITLE_KEYS}
    if refused and record.get("state") == "error" and record.get("error") == refused.get("error"):
        kept = {k: v for k, v in kept.items() if k not in _FAILED_READ_KEYS} | {"state": "in_sync"}
    return {**kept, "title_written": title}


def _replace_sync(case: CtemCase, ticket: dict[str, Any], sync: dict[str, Any]) -> None:
    """Put *sync* in place of the sync record of *ticket* in ``case.tickets``. The caller commits."""
    case.tickets = [{**t, "sync": sync} if t is ticket else t for t in (case.tickets or [])]


def _stamp_title(group: Sequence[tuple[CtemCase, dict[str, Any]]], title: str) -> None:
    """Record *title* as written on the ticket the *group* follows, on every record of it together."""
    for member, entry in group:
        _replace_sync(member, entry, _with_title(entry.get("sync") or {}, title))


def _title_seen(ticket: dict[str, Any], remote: RemoteTicket) -> str | None:
    """The title a read found on a ticket the sync created when it is not the one the sync last wrote (pure)."""
    sync = ticket.get("sync") or {}
    if not remote.title:
        return sync.get("remote_title")
    written = sync.get("title_written")
    if not written or ownership.origin_of(ticket) != ownership.CREATED or _same_title(written, remote.title):
        return None
    return " ".join(remote.title.split())[:TITLE_LIMIT]


def _note_renamed(db: AsyncSession, group: Sequence[tuple[CtemCase, dict[str, Any]]], now: datetime) -> list[str]:
    """Say once on each case of the *group* that its ticket was renamed in the ticketing system; answers the notes."""
    notes: list[str] = []
    for member, entry in group:
        sync = entry.get("sync") or {}
        seen = str(sync.get("remote_title") or "")
        if not seen or _same_title(seen, sync.get("title_noted")):
            continue
        said = f'the ticket {entry.get("key")} was renamed in the ticketing system: "{seen}"'
        db.add(
            CtemCaseEvent(
                case_id=member.id,
                actor="system",
                kind="note",
                at=now,
                to_value=said[: case_loop.COLUMN_MAX],
                reason=TICKET_RENAMED_REASON,
                evidence=f"{entry.get('integration')}:{entry.get('key')}",
            )
        )
        _stamp_sync(member, entry, title_noted=seen)
        notes = notes or [f"{said}; it stays until the case title changes"]
    return notes


async def follow_title(
    db: AsyncSession,
    case: CtemCase,
    ticket: dict[str, Any],
    adapter: Any,
    *,
    now: datetime,
    others: Sequence[CtemCase] | None = None,
    remote_title: str = "",
    read_after: datetime | None = None,
) -> tuple[str, list[str]]:
    """Give an open *ticket* of the sync the title of its case, or of its cases, when it changed (#6695).

    The title alone is written (the adapter's ``rewrite_title``), at most once, when it is not the one the sync
    last wrote; a record from before #6695 holds none, so its ticket is written once. With *remote_title*, the
    title just read on the ticket, one already right is recorded and not written. A title a person wrote on the
    ticket stays until the case title changes, and the case says so (:func:`_note_renamed`). Never on a ticket the
    sync did not create (:func:`ticket_origin`), nor on a closed one.
    A refused title is an ``error`` on every case following the ticket until it is written; the scheduled pass
    (*read_after*, the start of its lap) tries it once per lap, whichever case is synced.
    Answers the refusal (``""`` without one) and the notes. The caller commits.
    """
    write = getattr(adapter, "rewrite_title", None)
    sync = ticket.get("sync") or {}
    if (
        write is None
        or case.state not in OPEN_STATES
        or str(ticket.get("status") or "open") not in ("open", "in_progress")
        or (ownership.origin_of(ticket) == ownership.LINKED and not sync.get("shared_signature"))
    ):
        return "", []
    key = str(ticket.get("key") or "")
    integration = str(ticket.get("integration") or "")
    if others is None:
        others = await linked_cases(db, case, ticket)
    group = _followers(case, ticket, others)
    limit = title_limit(str(getattr(adapter, "provider", "")))
    wanted = shared_title([member for member, _entry in group], limit)
    if not wanted:
        return "", []
    records = [entry.get("sync") or {} for _member, entry in group]
    if all(_same_title(r.get("title_written"), wanted) for r in records):
        if any(r.get("title_refused") for r in records):
            _stamp_title(group, wanted)
            return "", []
        return "", _note_renamed(db, group, now)
    refused = sync.get("title_refused") or {}
    tried = _when(refused.get("at"))
    if read_after is not None and tried is not None and tried >= read_after and _same_title(refused["title"], wanted):
        return "", []
    try:
        if await ticket_origin(case, ticket, adapter, others=others) != ownership.CREATED:
            return "", []
    except TicketingError as exc:
        logger.warning("CTEM ticket %s: its title was not compared with the case's: %s", key, exc)
        return "", []
    group = _followers(case, _linked_ticket(case, integration, key) or ticket, others)
    if _same_title(remote_title, wanted):
        _stamp_title(group, wanted)
        return "", []
    try:
        await write(key, wanted)
    except TicketingError as exc:
        logger.warning("CTEM ticket %s keeps its former title: %s", key, exc)
        error = f"the ticket {key} keeps its former title: {exc}"[:300]
        fix = (
            f"let the ticketing integration edit the title of {key}"
            if exc.fix_code == "fix_ticketing_field"
            else exc.fix[:200]
        )
        shown = {"error": error, "fix": fix, "fix_code": exc.fix_code}
        for member, entry in group:
            record = {**(entry.get("sync") or {}), "title_refused": {"title": wanted, "at": now.isoformat(), **shown}}
            if not record.get("undelivered_steps"):
                record |= {"state": "error", "since": now.isoformat(), **shown}
            _replace_sync(member, entry, record)
        return error, ["title: not written, the ticketing system refused it"]
    _stamp_title(group, wanted)
    return "", ["the ticket's title was updated to the title of the case"]


async def _keep_title(
    db: AsyncSession,
    case: CtemCase,
    adapter: Any,
    outcome: SyncOutcome,
    *,
    now: datetime,
    target: str = "",
    read_after: datetime | None = None,
) -> None:
    """The title step of one sync (#6695), last, so whatever the sync wrote before is not written twice."""
    ticket = managed_ticket(case, target)
    if ticket is None:
        return
    error, notes = await follow_title(
        db, case, ticket, adapter, now=now, remote_title=outcome.remote_title, read_after=read_after
    )
    outcome.error = outcome.error or error
    outcome.notes += notes


# --- Adapters ----------------------------------------------------------------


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
                fix_code="grant_jira_create_permission",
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
            status=map_status(
                name,
                status_map=self.status_map,
                category=category,
                resolution=resolution,
                resolution_map=self.resolution_map,
            ),
            external_status=f"{name} ({resolution})" if resolution and category == "done" else name,
            priority=str((fields.get("priority") or {}).get("name") or ""),
            title=str(fields.get("summary") or ""),
        )

    async def find(self, correlation: str) -> RemoteTicket | None:
        body = {"jql": f'labels = "{correlation}"', "fields": ["status", "priority", "resolution"], "maxResults": 1}
        data = await self._call("post", "search/jql", "find the CTEM ticket", json=body)
        issues = data.get("issues") or []
        return self._remote(issues[0]) if issues else None

    async def create(self, draft: TicketDraft) -> RemoteTicket:
        from app.integrations.providers.jira._common import markdown_to_adf

        fields: dict[str, Any] = {
            "project": {"key": self.project},
            "summary": draft.title,
            "issuetype": {"name": draft.record_type or "Task"},
            "description": markdown_to_adf(draft.description),
            "labels": [*draft.labels, draft.correlation],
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
            mapped = map_status(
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

    async def rewrite_title(self, key: str, title: str) -> None:
        """#6695: the summary alone."""
        await self._issue_call(key, "put", f"issue/{key}", f"rename {key}", json={"fields": {"summary": title}})

    async def read_body(self, key: str) -> ownership.RemoteBody:
        """#6448: the description as it is now, its marks kept, and whether the issue carries a correlation label."""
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
        seen = 0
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
                return False
            for entry in entries:
                for item in entry.get("items") or []:
                    if "description" in (item.get("fieldId"), str(item.get("field") or "").lower()):
                        return False
            seen += len(entries)
            total = page.get("total")
            if page.get("isLast") is True or (isinstance(total, int) and seen >= total):
                return True
            if not entries:
                return False
        return False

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

    async def release_marks(self, key: str, left: Sequence[str], reference: str) -> None:
        """#6692: take the labels *left* off the issue and give it *reference*, in one write; any other label stays."""
        issue = await self._issue_call(
            key, "get", f"issue/{key}", f"read the labels of {key}", params={"fields": "labels"}
        )
        labels = [str(label) for label in (issue.get("fields") or {}).get("labels") or []]
        moves = [{"remove": label} for label in dict.fromkeys(left) if label in labels]
        if reference and reference not in labels:
            moves.append({"add": reference})
        if moves:
            await self._issue_call(key, "put", f"issue/{key}", f"label {key}", json={"update": {"labels": moves}})

    async def read_status(self, key: str) -> RemoteTicket:
        data = await self._issue_call(
            key, "get", f"issue/{key}", f"read {key}", params={"fields": "status,priority,resolution,summary"}
        )
        return self._remote(data)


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
        if self.table not in SERVICENOW_TABLES:
            raise TicketingError(
                f"the ServiceNow table {self.table!r} has no ticketing sync",
                fix=f"choose one of {', '.join(SERVICENOW_TABLES)} in the ticketing settings",
                fix_code="choose_servicenow_table",
            )
        self.group = group
        self.status_map = status_map or {}

    async def _call(self, method: str, url: str, action: str, **kwargs: Any) -> Any:
        from app.integrations.providers.servicenow._common import result_of, sn_request

        resp, err = await sn_request(method, url, action, headers=self.headers, **kwargs)
        if err or resp is None:
            raise TicketingError(
                err or f"ServiceNow did not answer to {action}",
                fix="check the ServiceNow credentials",
                fix_code="check_servicenow_credentials",
            )
        return result_of(resp)

    def _remote(self, rec: dict[str, Any]) -> RemoteTicket:
        from app.integrations.providers.servicenow._common import record_url

        state = str(rec.get("state") or "")
        sys_id = str(rec.get("sys_id") or "")
        return RemoteTicket(
            key=str(rec.get("number") or sys_id),
            url=record_url(self.base, self.table, sys_id),
            status=map_status(state, status_map=self.status_map, table=self.table),
            external_status=state,
            priority=str(rec.get("urgency") or ""),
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
                "sysparm_fields": "sys_id,number,state,urgency,short_description",
            },
        )
        return rows[0] if isinstance(rows, list) and rows else None

    async def find(self, correlation: str) -> RemoteTicket | None:
        row = await self._row(f"correlation_id={correlation}", "find the CTEM ticket")
        return self._remote(row) if row else None

    def _body(self, draft: TicketDraft) -> dict[str, Any]:
        body: dict[str, Any] = {
            "short_description": draft.title[: title_limit(self.provider)],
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
            body["state"] = _SERVICENOW_STATE_OF[self.table][status]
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


# --- The scheduled pass (services/autonomous.py, after the case sweep) --------

#: Raised when a ticket reaches done on a case still worked: the fleets start the re-test.
CASE_RETEST_REQUESTED = "ctem_case.retest_requested"
#: Cases one pass syncs at most.
SYNC_BATCH = 200

#: #5415: seconds left before the pass deadline at which the scheduled pass stops taking a new case,
#: so the commit of the case in hand lands before the pass is cancelled.
SYNC_COMMIT_MARGIN = 2.0

#: #5415: the Redis key of the scheduled pass's cursor: the id of the last case it committed.
SYNC_CURSOR_KEY = "ctem:ticketing:sync:cursor"

#: #5415: the floor of the read-overdue threshold, in cadences: an open case's managed ticket is never
#: read overdue sooner (one pass making the whole lap keeps the #5415 behaviour).
READ_OVERDUE_CADENCES = 3

#: #6227: the margin over the last complete lap, in cadences, before a ticket not read reads overdue.
LAP_MARGIN_CADENCES = 2

#: #6227: the Redis key of the scheduled pass's lap: when the running lap started, how long the last one took.
SYNC_LAP_KEY = "ctem:ticketing:sync:lap"

#: #6227: how long a process keeps the lap it read before reading it again (the case views read it).
LAP_CACHE_SECONDS = 30.0


#: The cadence of the ticketing pass when ``CTEM_TICKETING_SYNC_SECONDS`` is not set.
DEFAULT_SYNC_SECONDS = 300


def sync_seconds() -> int:
    """``CTEM_TICKETING_SYNC_SECONDS`` (at least 60), else every five minutes."""
    import os

    try:
        value = int(os.environ.get("CTEM_TICKETING_SYNC_SECONDS") or DEFAULT_SYNC_SECONDS)
    except ValueError:
        value = DEFAULT_SYNC_SECONDS
    return max(60, value)


async def sync_due() -> bool:
    """Take the sync slot for this cadence window; True when this tick runs it (or Redis is unavailable)."""
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        return bool(await client.set("ctem:ticketing:sync", "1", nx=True, ex=sync_seconds()))
    except Exception:  # no Redis: every tick syncs; the sync is idempotent
        return True


def _monotonic() -> float:
    """The clock the pass deadline is read on (``time.monotonic``, the one ``run_pass`` sets the deadline with)."""
    return time.monotonic()


async def read_sync_cursor() -> uuid.UUID | None:
    """#5415: the id of the last case the scheduled pass committed, None at the start or without Redis."""
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        value = await client.get(SYNC_CURSOR_KEY)
    except Exception:  # no Redis: the pass starts from the first case
        return None
    if not value:
        return None
    try:
        return uuid.UUID(value.decode() if isinstance(value, bytes) else str(value))
    except ValueError:
        return None


async def write_sync_cursor(case_id: uuid.UUID | None) -> None:
    """#5415: record where the next scheduled pass resumes; None starts it again from the first case."""
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        if case_id is None:
            await client.delete(SYNC_CURSOR_KEY)
        else:
            await client.set(SYNC_CURSOR_KEY, str(case_id))
    except Exception:  # no Redis: the next pass starts from the first case
        logger.debug("CTEM ticketing sync cursor not written", exc_info=True)


@dataclass(frozen=True)
class SyncLap:
    """#6227: the lap of the scheduled pass: one walk over every ticketed case, one or several passes long."""

    #: When the running lap started (the start of the pass that began it), None before the first pass.
    started_at: datetime | None = None
    #: How long the last complete lap took, None until one completed.
    last_seconds: float | None = None


async def read_sync_lap() -> SyncLap | None:
    """#6227: the lap the scheduled pass recorded, None without Redis or before its first pass."""
    import json

    try:
        from app.core.redis import redis_client

        client = await redis_client()
        value = await client.get(SYNC_LAP_KEY)
    except Exception:  # no Redis: the read-overdue threshold falls back to its floor
        return None
    if not value:
        return None
    try:
        data = json.loads(value.decode() if isinstance(value, bytes) else str(value))
        last = data.get("last_seconds")
        return SyncLap(
            started_at=_when(data["started_at"]) if data.get("started_at") else None,
            last_seconds=float(last) if last is not None else None,
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


async def write_sync_lap(lap: SyncLap) -> None:
    """#6227: record the lap of the scheduled pass for the case views of every process."""
    import json

    payload = {
        "started_at": lap.started_at.isoformat() if lap.started_at else None,
        "last_seconds": lap.last_seconds,
    }
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        await client.set(SYNC_LAP_KEY, json.dumps(payload))
    except Exception:  # no Redis: the views keep the floor threshold
        logger.debug("CTEM ticketing sync lap not written", exc_info=True)


def next_lap(lap: SyncLap | None, now: datetime, *, ended: bool) -> SyncLap | None:
    """#6227: the lap after a pass started at *now* (pure); None when nothing changes.

    The first pass starts a lap; a pass that ended a lap (one pass walked every ticketed case, or the walk
    wrapped to the first cases) records how long the lap took and starts the next one at *now*.
    """
    if lap is None or lap.started_at is None:
        return SyncLap(started_at=now, last_seconds=None)
    if not ended:
        return None
    return SyncLap(started_at=now, last_seconds=max(0.0, (now - lap.started_at).total_seconds()))


@dataclass
class _LapCache:
    read_at: float = 0.0
    lap: SyncLap | None = None


_lap_cache = _LapCache()


async def refresh_sync_lap() -> SyncLap | None:
    """#6227: the pass's lap for this process's case views, read from Redis at most every :data:`LAP_CACHE_SECONDS`."""
    if _lap_cache.read_at and time.monotonic() - _lap_cache.read_at < LAP_CACHE_SECONDS:
        return _lap_cache.lap
    _lap_cache.lap = await read_sync_lap()
    _lap_cache.read_at = time.monotonic()
    return _lap_cache.lap


def cached_sync_lap() -> SyncLap | None:
    """#6227: the lap :func:`refresh_sync_lap` last read in this process, None when it never did."""
    return _lap_cache.lap


async def _sync_batch(db: AsyncSession, organization_id: Any, after: uuid.UUID | None) -> list[CtemCase]:
    """The cases one pass walks (#5415): by id from the case after *after*, wrapping to the first ones.

    #5456: only the cases holding at least one ticket entry are read, so the walk scales with the
    ticketed cases, not with every case of the organization; :func:`has_sync_work` then sets aside,
    without a routing read or an adapter, the ones with nothing to sync (a retired or detached ticket
    only, a pending creation whose back-off has not run out).
    """
    from sqlalchemy import case as sql_case
    from sqlalchemy import func, select

    # ``json_typeof`` and ``json_array_length`` read the stored text without de-escaping it, so a row
    # PostgreSQL cannot parse never fails the walk (``core/json_sql.py``); the CASE keeps the length off a
    # non-array value.
    has_entries = sql_case(
        (func.json_typeof(CtemCase.tickets) == "array", func.json_array_length(CtemCase.tickets) > 0),
        else_=False,
    )

    def _query(*conditions: Any) -> Any:
        return (
            select(CtemCase)
            # A demo case never opens or syncs an external ticket (#3475).
            .where(
                CtemCase.organization_id == organization_id,
                CtemCase.demo.is_(False),
                has_entries,
                *conditions,
            )
            .order_by(CtemCase.id)
            .limit(SYNC_BATCH)
        )

    head = list((await db.execute(_query(*([CtemCase.id > after] if after else [])))).scalars().all())
    if after is not None and len(head) < SYNC_BATCH:
        head += list((await db.execute(_query(CtemCase.id <= after))).scalars().all())
    batch: list[CtemCase] = []
    seen: set[Any] = set()
    for case in head:
        if case.id not in seen:
            seen.add(case.id)
            batch.append(case)
    return batch[:SYNC_BATCH]


async def sync_cases(
    db: AsyncSession,
    *,
    events: case_loop.PendingEvents | None = None,
    base_url: str = "",
    now: datetime | None = None,
    deadline: float | None = None,
    commit_each: bool = False,
) -> dict[str, int]:
    """Sync the cases of the primary organization with their ticketing targets.

    The caller commits, except with *commit_each* (the scheduled pass, #5415): each case
    is committed and its events published as soon as it is synced, the walk resumes after
    the last case committed by the previous pass (a cursor in Redis) and wraps to the first
    cases, so a pass cut at its budget keeps what it pulled and the next one reaches the
    others. Stops before the next case once ``time.monotonic()`` reaches *deadline*; the
    cases left are counted ``deferred``.

    Pulls the status of every managed ticket (ServiceNow has no push: this is
    its inbound) and pushes the case state to the ticket when they disagree.
    It never opens a ticket: that is the Mobilization role's gated call
    (``sync_one`` with ``create``, gate ``ctem.mobilize``), so no case gets a
    ticket without its Mobilize decision. No ticketing declared: nothing to
    do, counted as ``not_connected``.
    """
    from app.services.organization import profile as oc

    now = now or datetime.now(UTC)
    started = time.monotonic()
    counts = {"created": 0, "pulled": 0, "pushed": 0, "retest": 0, "errors": 0, "deferred": 0, "not_connected": 0}
    row = await oc.current_version(db)
    if row is None:
        counts["not_connected"] = 1
        return counts
    from app.services import ctem_ticket_behaviors as tb
    from app.services.ctem_ticketing_targets import uses_team_behaviors

    behaviors = await tb.load(db, row.organization_id)
    routed = uses_team_behaviors(behaviors)
    default = behaviors.default()
    adapter = await adapter_for(db, target=default) if default is not None else NOT_CONNECTED
    if isinstance(adapter, str) and not routed:
        counts["not_connected"] = 1
        return counts
    sync = default.sync if default is not None else None
    integration = default.integration if default is not None else ""
    # #5456: each behaviour's adapter (integration row, credential, Jira site) is resolved once per pass.
    adapters: dict[tuple[str, str], TicketingAdapter | str] = {}
    if default is not None:
        adapters[(default.id, "")] = adapter
    counts.update(walked=0, skipped_no_ticket=0)
    cursor = await read_sync_cursor() if commit_each else None
    # #6227: the lap this pass belongs to; a walk that reaches a case at or before the cursor wrapped: a lap ended.
    lap = await read_sync_lap() if commit_each else None
    # #6271: a shared ticket already read in this lap for another of its cases is not read again.
    read_after = lap.started_at if lap is not None else None
    wrapped = False
    cases = await _sync_batch(db, row.organization_id, cursor)
    for index, case in enumerate(cases):
        if deadline is not None and _monotonic() >= deadline:
            counts["deferred"] = len(cases) - index
            break
        counts["walked"] += 1
        if cursor is not None and case.id <= cursor:
            wrapped = True
        if not has_sync_work(case, now, adopt=not routed):
            # #5456: a retired or detached ticket only, or a creation retry not due yet: no routing, no adapter.
            counts["skipped_no_ticket"] += 1
            if commit_each:
                await write_sync_cursor(case.id)
            continue
        if routed:
            # #5153: one ticket per (case, target) across the named targets.
            outcome = await sync_case_routed(
                db,
                case,
                behaviors,
                base_url=base_url,
                events=events,
                now=now,
                adapters=adapters,
                read_after=read_after,
            )
        else:
            outcome = await sync_case(
                db,
                case,
                cast(TicketingAdapter, adapter),
                sync,
                integration=integration,
                base_url=base_url,
                events=events,
                now=now,
                read_after=read_after,
            )
        if outcome.action == "created":
            counts["created"] += int(outcome.created)
        elif outcome.action == "pushed":
            counts["pushed"] += int(outcome.updated or outcome.created)
        elif outcome.action == "pulled":
            counts["pulled"] += 1
        counts["errors"] += int(bool(outcome.error))
        counts["retest"] += int(outcome.retest_requested)
        if commit_each:
            # #5415: what this case pulled is kept even if the pass is cancelled at the next one.
            await db.commit()
            await case_loop.publish_pending(events)
            await write_sync_cursor(case.id)
    # #5456: a batch shorter than SYNC_BATCH walked to its end holds every ticketed case: one pass made the lap.
    counts["lap_complete"] = int((len(cases) < SYNC_BATCH and not counts["deferred"]) or wrapped)
    if commit_each:
        advanced = next_lap(lap, now, ended=bool(counts["lap_complete"]))
        if advanced is not None:
            await write_sync_lap(advanced)
    counts["pass_ms"] = int((time.monotonic() - started) * 1000)
    return counts


def has_sync_work(case: CtemCase, now: datetime, *, adopt: bool = False) -> bool:
    """Whether the scheduled pass has anything to do on *case* (#5456), read from ``case.tickets`` alone.

    A managed ticket neither retired nor detached (pull, push, move), a pending creation whose
    retry is due or whose case left the open states (dropped), and with *adopt* (the single-target
    sync, #3112) a ticket recorded by hand that the sync may link. Anything else (no ticket, a
    retired or detached ticket only, a retry still in its back-off) needs no routing read and no adapter.
    """
    if managed_tickets(case) or followed_tickets(case):
        return True
    for ticket in case.tickets or []:
        if not isinstance(ticket, dict):
            continue
        if is_pending_creation(ticket):
            if case.state not in OPEN_STATES or retry_due(ticket, now):
                return True
        elif adopt and not ticket.get("sync") and str(ticket.get("key") or "").strip():
            return True
    return False


def read_overdue_after(lap: SyncLap | None, now: datetime) -> timedelta:
    """#6227: how old the last read of an open case's ticket may be before it reads overdue.

    The pass reads each ticketed case once per lap, and a lap may last many passes: the threshold is the last
    complete lap plus :data:`LAP_MARGIN_CADENCES` cadences, never under :data:`READ_OVERDUE_CADENCES` cadences
    (a lap of one pass keeps the #5415 threshold). Before a lap completed, the running lap stands for it.
    #6271: a running lap already longer than the last one stands for it, so a slower lap never shrinks the room.
    """
    floor = timedelta(seconds=READ_OVERDUE_CADENCES * sync_seconds())
    margin = timedelta(seconds=LAP_MARGIN_CADENCES * sync_seconds())
    if lap is None:
        return floor
    if lap.last_seconds is not None:
        running = (now - lap.started_at) if lap.started_at is not None else timedelta(0)
        return max(floor, max(timedelta(seconds=lap.last_seconds), running) + margin)
    if lap.started_at is not None:
        return max(floor, (now - lap.started_at) + margin)
    return floor


#: #6227: :func:`with_read_age` reads the lap this process cached when no lap is given.
_CACHED_LAP = SyncLap()


def lap_floor(lap: SyncLap | None) -> datetime | None:
    """#6271: the earliest read that is never overdue: the start of the previous complete lap (pure).

    Every lap reads every ticketed case, so a ticket read in the previous lap or the running one was read
    within the last two laps whatever their lengths. Before a lap completed, the running lap's start.
    """
    if lap is None or lap.started_at is None:
        return None
    if lap.last_seconds is None:
        return lap.started_at
    return lap.started_at - timedelta(seconds=lap.last_seconds)


def with_read_age(
    case: CtemCase, now: datetime | None = None, lap: SyncLap | None = _CACHED_LAP
) -> list[dict[str, Any]]:
    """The tickets of *case* as a reader sees them (#5415, #6227).

    A managed ticket ``in_sync`` on an open case that the pass did not read in its running lap nor in the
    previous one (#6271, :func:`lap_floor`) and whose last read (``sync.since``) is older than
    :func:`read_overdue_after` reads ``out_of_date`` with ``read_overdue`` true, its since kept: a full lap
    passed without reading it. A ticket read within the last two laps stays ``in_sync``.
    A read that failed is stored ``out_of_date`` with its ``error`` and ``fix_code`` and never carries
    ``read_overdue``, so a late read and a failed read stay apart. *lap* defaults to the one this process
    last read (:func:`refresh_sync_lap`); None reads the floor threshold. The stored record is never changed.
    """
    tickets = [dict(t) if isinstance(t, dict) else t for t in (case.tickets or [])]
    if case.state not in OPEN_STATES:
        return tickets
    now = now or datetime.now(UTC)
    lap = cached_sync_lap() if lap is _CACHED_LAP else lap
    limit = now - read_overdue_after(lap, now)
    floor = lap_floor(lap)
    for ticket in tickets:
        if not isinstance(ticket, dict) or is_retired(ticket) or is_detached(ticket):
            continue
        sync = ticket.get("sync") or {}
        pulled = _when(sync.get("since")) if sync.get("state") == "in_sync" else None
        if pulled is None or (floor is not None and pulled >= floor):
            continue
        if pulled < limit:
            ticket["sync"] = {**sync, "state": "out_of_date", "read_overdue": True}
    return tickets


async def sync_case(
    db: AsyncSession,
    case: CtemCase,
    adapter: TicketingAdapter,
    sync: Any,
    *,
    integration: str,
    base_url: str = "",
    events: case_loop.PendingEvents | None = None,
    now: datetime | None = None,
    create: bool = False,
    by_person: bool = False,
    preconditions: Sequence[str] = (),
    steps: Sequence[str] = (),
    shown_priority: str = "",
    read_after: datetime | None = None,
    hand_steps: Sequence[str] = (),
) -> SyncOutcome:
    """One sync step on *case*, the one the scheduled pass and the Mobilization tool share. The caller commits.

    No managed ticket: create it only on *create*, the Mobilization role's
    call that the gate ``ctem.mobilize`` holds (an open case only); otherwise
    say that none exists yet. No settings rule opens or keeps a ticket (#5149): the
    agent proposes it at any open stage through the Mobilize gate, and the eligibility
    policy (#4904) or ``max_tickets_per_day`` reached (#2901) opens nothing and answers
    ``refused``; *by_person* (a person's answered Mobilize decision, or the case page)
    creates whatever the policy and the cap say. A case state the ticket must follow: push it.
    Otherwise pull the ticket's status, and a ticket that reached done queues
    the re-test. A creation that failed after the decision (a pending entry,
    #2888) is retried by any call once its back-off ran out, until it succeeds
    or the case leaves the open states; ``find(correlation)`` keeps it to one ticket.
    *hand_steps* (#6448) are approved steps for the ticket the case already has (:func:`deliver_steps`); a
    plan refused earlier is handed over again without them.
    """
    now = now or datetime.now(UTC)
    # A ticket recorded by hand of the declared integration joins the sync at its first step (#3112).
    ticket = managed_ticket(case) or adopt_recorded_ticket(case, adapter, integration=integration, now=now)
    if ticket is None:
        pending = pending_creation(case)
        if pending is not None and case.state not in OPEN_STATES:
            _drop_pending_creation(case)
            return SyncOutcome(notes=["the case left the open states: the failed ticket creation is no longer retried"])
        if pending is not None and not create:
            # The Mobilize decision was taken and the creation failed (#2888): retry it, the gate already passed.
            if not retry_due(pending, now):
                return SyncOutcome(notes=["the failed ticket creation is retried after its back-off"])
            capped = await cap_refusal(db, case, sync, integration=integration, now=now)
            if capped:
                # The daily cap still binds the retry: it waits for the next window, the entry kept.
                return SyncOutcome(notes=[capped["reason"]], refused=capped)
            # The retry opens the ticket the person approved: the preconditions and steps the failed
            # creation carried, kept on the pending entry (#4801).
            kept_preconditions, kept_steps = pending_plan(pending)
            outcome = await ensure_ticket(
                db,
                case,
                adapter,
                sync,
                integration=integration,
                shown_priority=shown_priority,
                base_url=base_url,
                now=now,
                preconditions=kept_preconditions,
                steps=kept_steps,
            )
            outcome.action = "created"
            _frame_if_moved(events, case, outcome, now)
            return outcome
        if not (create and case.state in OPEN_STATES):
            # #5149: no rule opens a ticket by itself; an open case's ticket is proposed through Mobilize.
            due = case.state in OPEN_STATES
            notes = [
                f"the recorded ticket {ref} is not of the declared ticketing integration: kept as a reference, not synced"
                for ref in foreign_tickets(
                    case, integration=integration, provider=str(getattr(adapter, "provider", ""))
                )
            ]
            if due:
                notes.append("no ticket yet: propose one through the Mobilize gate, or a person opens it from the case")
            elif not notes:
                notes.append("no ticket for this case")
            return SyncOutcome(notes=notes)
        refused = await _gate_create(db, case, sync, integration=integration, now=now, by_person=by_person, steps=steps)
        if refused:
            return SyncOutcome(notes=[refused["reason"]], refused=refused)
        outcome = await ensure_ticket(
            db,
            case,
            adapter,
            sync,
            integration=integration,
            shown_priority=shown_priority,
            base_url=base_url,
            now=now,
            preconditions=preconditions,
            steps=steps,
            policy=None if by_person else sync,
        )
        outcome.action = "created"
        _frame_if_moved(events, case, outcome, now)
        return outcome
    if push_due(case, ticket):
        outcome = await push_case_state(db, case, adapter, sync, base_url=base_url, now=now)
        outcome.action = "pushed"
        await _hand_steps(db, case, adapter, sync, outcome, hand_steps, base_url=base_url, now=now)
        # #6225: a followed ticket is read on every pass, a push of the managed one included.
        outcome.notes.extend(await pull_followed_tickets(db, case, adapter, sync, events=events, now=now))
        ask_loop_after_detach(db, events, case, outcome, now)
        _frame_if_moved(events, case, outcome, now)
        return outcome
    said = await _refresh_body(db, case, adapter, sync, base_url=base_url, now=now)
    outcome = await pull_ticket_status(db, case, adapter, sync, now=now, read_after=read_after)
    outcome.action = "pulled"
    outcome.notes[:0] = said
    reached = not outcome.error
    await _hand_steps(db, case, adapter, sync, outcome, hand_steps, base_url=base_url, now=now)
    if reached:
        await _keep_title(db, case, adapter, outcome, now=now, read_after=read_after)
    if outcome.retest_requested:
        _raise_retest(events, case, now, db=db)
    # #6225: the tickets a relink kept beside the managed one are read status-only on the same pass.
    outcome.notes.extend(await pull_followed_tickets(db, case, adapter, sync, events=events, now=now))
    ask_loop_after_detach(db, events, case, outcome, now)
    _frame_if_moved(events, case, outcome, now)
    return outcome


async def _assets_of_target(
    db: AsyncSession, case: CtemCase, behaviors: Any, target: str, *, base_url: str
) -> tuple[list[str], str]:
    """The asset lines and attachment of a new ticket of *target* (#6692): the assets routed to it, or all of them
    when a person chose that behaviour for the case (:func:`pinned_targets`) or routing gives it none."""
    from app.services import ctem_ticketing_targets as tt

    facts = list(await tt.case_asset_facts(db, case))
    assets = facts
    if not pinned_targets(case, behaviors):
        routed = tt.route(behaviors, facts, str(getattr(case, "owner_group_id", None) or ""))
        assets = next((part.assets for part in routed if part.target.id == target), facts) or facts
    lines, attachment = tt.assets_block(assets, base_url=base_url)
    return list(lines), attachment


async def relink_ticket(
    db: AsyncSession,
    case: CtemCase,
    adapter: TicketingAdapter,
    sync: Any,
    *,
    integration: str,
    key: str = "",
    base_url: str = "",
    now: datetime | None = None,
    by_person: bool = False,
    preconditions: Sequence[str] = (),
    steps: Sequence[str] = (),
    shown_priority: str = "",
    replace: bool = False,
    target: str = "",
    behaviors: Any = None,
) -> SyncOutcome:
    """Give *case* another ticket when its managed one is gone (#3174). The caller commits.

    With *key*: that ticket of the declared integration is read first (a key the
    system does not know changes nothing), then *key* becomes the managed ticket, its
    status pulled. #6225: the previous managed ticket is retired to the history only when
    it is gone (:func:`ticket_is_gone`) or *replace* is asked; otherwise it stays followed
    status-only (:func:`followed_tickets`), so its Done still asks the re-test. Without:
    the managed ticket is retired and :func:`ensure_ticket` opens a new one, its
    ``find(correlation)`` keeping it to one ticket; a refused creation stays a
    pending entry the scheduled pass retries (#2888). Only an open case gets a new
    ticket; a linked ticket is taken on any case. A recreate opens a ticket as
    :func:`sync_case` does: unless *by_person*, the eligibility policy (#4904) and
    ``max_tickets_per_day`` (#2901) are applied before the old ticket is retired,
    so a refusal keeps it; the new ticket carries *preconditions* (#2947) and the
    approved *steps* (#4801).
    #6564: *target* is the behaviour the key was read on when the key names one (a GitHub key): the ticket is
    recorded under it and pinned, as an adopted one (:func:`adopt_case_ticket`), so every later sync follows it
    there and routing never moves it. A live ticket of another behaviour is followed status-only too.
    #6692: a ticket other open cases follow is left to them (:func:`_leave_ticket`), on its own behaviour's tracker
    when *behaviors* is given, wherever this case would retire it. A link to such a ticket names those cases.
    Without *key*, *target* is the behaviour of the ticket replaced: the new one is opened there, with the assets
    routed to it, and stays pinned when the replaced one was.
    """
    from app.services.ctem_ticketing_targets import correlation_for

    now = now or datetime.now(UTC)
    current = managed_ticket(case)
    wanted = (key or "").strip()
    if wanted:
        managed = managed_tickets(case) if target else [current] if current is not None else []
        held = next((t for t in managed if _same_ticket_key(str(t.get("key")), wanted)), None)
        if held is not None and target:
            _pin(case, ticket_target(held))
        held = held or next((t for t in followed_tickets(case) if _same_ticket_key(str(t.get("key")), wanted)), None)
        if held is not None:
            return SyncOutcome(
                notes=[f"the case is already linked to {wanted}"],
                code="already_linked",
                linked_key=str(held.get("key")),
            )
        if target:
            # The ticket this one takes the place of: its own behaviour's, else the case's newest.
            current = managed_ticket(case, target) or current
        try:
            remote = await adapter.read_status(wanted)
        except TicketingError as exc:
            return SyncOutcome(
                error=str(exc), notes=[f"{wanted} could not be read: the case keeps its ticket"], code="key_unreadable"
            )
        # #6564: a ticket's correlation is its behaviour's own, reused from a ticket of that behaviour alone.
        # #6692: never from a ticket other open cases follow, whose reference may be another case's.
        others = await linked_cases(db, case, current) if current is not None else []
        same = current is not None and not others and ticket_target(current) == (target or PROFILE_TICKET_TARGET)
        correlation = (((current or {}).get("sync") or {}).get("correlation") if same else "") or correlation_for(
            correlation_of(case), target or PROFILE_TICKET_TARGET
        )
        # #6448: whose ticket it is, before anything is written: what the case already knew of it, else what the
        # ticket proves. A failed read leaves the origin out, and the next sync asks again before any write.
        known = _earlier_record(case, remote.key)
        if not ownership.origin_of({"sync": known}):
            read = getattr(adapter, "read_body", None)
            try:
                if read is not None:
                    proven = ownership.proves_created(await read(remote.key))
                    known["origin"] = ownership.CREATED if proven else ownership.LINKED
            except TicketingError as exc:
                logger.warning("CTEM ticket %s relinked, its description not read: %s", remote.key, exc)
        # #6225: a live ticket tracks its own remediation: it stays followed unless it is gone or replaced.
        retires = current is not None and (replace or ticket_is_gone(current))
        left_notes: list[str] = []
        if retires and current is not None:
            reason = f"{RELINK_RETIRED_PREFIX}{remote.key}"
            if others:
                # #6692: the other cases keep the ticket this one leaves.
                side, side_sync = (
                    await _ticket_side(db, behaviors, current) if behaviors is not None else (adapter, sync)
                )
                left_notes = await _leave_ticket(
                    db, case, current, side, side_sync, others, reason=reason, base_url=base_url, now=now
                )
            else:
                retire_ticket(case, current, now, reason=reason)
            _mark_relink_retired(case, str(current.get("key") or ""))
        elif current is not None:
            _follow(case, current)
        _drop_pending_creation(case)
        linked_in = integration or str((current or {}).get("integration") or "")
        case_loop.record_ticket(
            db,
            case,
            integration=linked_in,
            key=remote.key,
            url=remote.url or None,
            status=remote.status,
            now=now,
            sync=_sync_record(
                "in_sync",
                now,
                adapter,
                correlation,
                external_status=remote.external_status,
                priority=remote.priority,
                relinked_from=(str((current or {}).get("key") or "") or None) if retires else None,
                **known,
                **({"pinned": True, **_target_extra(target)} if target else {}),
            ),
        )
        if target:
            _put_last(case, target, remote.key)
        notes = [f"the case is linked to {remote.key}"]
        if ownership.origin_of({"sync": known}) == ownership.LINKED:
            notes.append(f"{remote.key} was written outside the sync: its text, fields and status are left as they are")
        if current is not None:
            notes.append(
                f"{current.get('key')} is retired: it was gone or replaced"
                if retires
                else f"{current.get('key')} stays followed: its status still reaches the case"
            )
        notes += left_notes
        notes += await _shared_with(db, case, _linked_ticket(case, linked_in, remote.key))
        return SyncOutcome(updated=True, action="relinked", notes=notes, linked_key=remote.key)
    if current is None:
        # The first ticket is opened by sync_case with create: the Mobilize gate for an agent, the case page's
        # open for a person (#5149, ``POST /ctem/cases/{id}/ticket/open``); a recreate only replaces one.
        return SyncOutcome(
            notes=["the case has no ticket to replace: open its ticket through Mobilize"], code="no_ticket_to_replace"
        )
    if case.state not in OPEN_STATES:
        return SyncOutcome(
            notes=["the case is not open: link an existing ticket instead of creating one"], code="case_not_open"
        )
    refused = await _gate_create(db, case, sync, integration=integration, now=now, by_person=by_person, steps=steps)
    if refused:
        return SyncOutcome(notes=[refused["reason"]], refused=refused)
    asset_lines: list[str] = []
    attachment = ""
    if target and behaviors is not None:
        asset_lines, attachment = await _assets_of_target(db, case, behaviors, target, base_url=base_url)
    pinned = bool((current.get("sync") or {}).get("pinned"))
    # #6692: a ticket other open cases follow is left to them, off this case for good, before the new one is opened:
    # its label no longer leads back to it, and a creation that fails is retried as a new ticket.
    left: list[str] = []
    others = await linked_cases(db, case, current)
    if others:
        side, side_sync = await _ticket_side(db, behaviors, current) if behaviors is not None else (adapter, sync)
        left = await _leave_ticket(
            db, case, current, side, side_sync, others, reason="a new ticket was asked", base_url=base_url, now=now
        )
    else:
        retire_ticket(case, current, now, reason="a new ticket was asked")
    outcome = await ensure_ticket(
        db,
        case,
        adapter,
        sync,
        integration=integration,
        shown_priority=shown_priority,
        base_url=base_url,
        now=now,
        preconditions=preconditions,
        steps=steps,
        policy=None if by_person else sync,
        target=target,
        asset_lines=asset_lines,
        attachment=attachment,
        pinned=pinned,
        replaces=str(current.get("key") or ""),
    )
    # created: a new ticket; relinked: the live ticket found by correlation; pending: the creation
    # failed and stays a pending entry the scheduled pass retries (#2888).
    outcome.action = "pending" if outcome.error else ("created" if outcome.created else "relinked")
    outcome.notes[:0] = left
    return outcome


async def _gate_create(
    db: AsyncSession,
    case: CtemCase,
    sync: Any,
    *,
    integration: str,
    now: datetime,
    by_person: bool,
    steps: Sequence[str],
) -> dict[str, str] | None:
    """The refusal an agent's create meets before any adapter call (#2901, #4904), else ``None``.

    The eligibility policy, then the daily cap (#5149: no ``create_on`` rule). A person's create is never
    refused: when the policy would keep the ticket, a case note records that the person opened it.
    """
    if by_person:
        overridden = await policy_refusal(db, case, sync, steps=steps, now=now)
        if overridden:
            _note_policy_override(db, case, overridden, now)
        return None
    return await policy_refusal(db, case, sync, steps=steps, now=now) or await cap_refusal(
        db, case, sync, integration=integration, now=now
    )


def detach_managed_ticket(
    db: AsyncSession, case: CtemCase, *, now: datetime | None = None, actor: str = "system", reason: str = ""
) -> SyncOutcome:
    """Detach the case's managed ticket by hand (#4935): no relink, no new ticket. The caller commits.

    The ticket stays in the case history (:func:`detach_ticket`, an audit note on the
    case); the next sync pass neither pulls nor pushes it, and a re-test never reopens it.
    """
    now = now or datetime.now(UTC)
    current = managed_ticket(case)
    if current is None:
        return SyncOutcome(notes=["the case has no synced ticket to detach"], code="no_ticket_to_detach")
    said = (reason or "").strip()[:160]
    detach_ticket(db, case, current, now, reason=f"detached by {actor}" + (f": {said}" if said else ""), actor=actor)
    _drop_pending_creation(case)
    return SyncOutcome(
        updated=True, action="detached", notes=[f"the ticket {current.get('key')} is detached from the case"]
    )


def _frame_if_moved(
    events: case_loop.PendingEvents | None, case: CtemCase, outcome: SyncOutcome, now: datetime
) -> None:
    """Raise the live ``ctem_case_update`` frame when a sync step changed the case's ticket (CTEM-19-UI, #1032)."""
    if events is not None and (outcome.created or outcome.updated or outcome.error or outcome.retest_requested):
        events.frame(case, "ticket", now)


def _steps_answer(outcome: SyncOutcome, asked: Sequence[str]) -> dict[str, bool]:
    """What the answer says of the approved steps (#6448); a note is added when they reached no ticket at all."""
    if outcome.steps is None:
        if not asked or outcome.created:
            return {}
        outcome.notes.append("steps: nothing written, the sync reached no ticket of the case")
        return {"steps_rewritten": False, "steps_commented": False}
    return {"steps_rewritten": outcome.steps.rewritten, "steps_commented": outcome.steps.commented}


async def sync_one(
    db: AsyncSession,
    case: CtemCase,
    *,
    create: bool = False,
    events: case_loop.PendingEvents | None = None,
    base_url: str = "",
    now: datetime | None = None,
    by_person: bool = False,
    preconditions: Sequence[str] = (),
    relink_key: str = "",
    recreate: bool = False,
    steps: Sequence[str] = (),
    detach: bool = False,
    actor: str = "system",
    detach_reason: str = "",
    move_to: str = "",
    adopt_url: str = "",
    shown_priority: str = "",
    rewrite_with: Sequence[str] = (),
    replace: bool = False,
) -> dict[str, Any]:
    """Sync one case now with the declared ticketing target, for the Mobilization role's tool. The caller commits.

    Answers what was done and the case's ticket with its sync state; a
    creation the settings keep for a person answers ``refused`` (#2901). No
    ticketing declared: ``connected`` false with the reason and the settings
    link, never an error. *relink_key* or *recreate* (#3174) retire the managed
    ticket and link that ticket, or open a new one (:func:`relink_ticket`); a GitHub
    *relink_key* is read on the GitHub behaviour of its repository (#6564). A ticket
    the call opens carries the approved *steps* (#4801); a plain sync never writes them.
    #5541: *move_to* moves the case's ticket to that behaviour (:func:`move_case_ticket`); *adopt_url*
    brings a ticket written outside the sync onto the case (:func:`adopt_case_ticket`).
    #5645: *shown_priority* is the priority the case shows its reader (the rendered case's
    ``priority``); a ticket opened for a case with no loop severity takes its severity.
    #6005, #6448: *rewrite_with* are approved steps for the ticket the case already has, or that this call
    links to it (:func:`deliver_steps`). The answer carries ``steps_rewritten`` (the ticket's steps section),
    ``steps_commented`` (one comment carries them) and a note saying what was written, or why nothing was.
    """
    from app.services.organization import profile as oc

    if bool(getattr(case, "demo", False)):
        return {"connected": False, "reason": DEMO_CASE, "settings": SETTINGS_PATH}
    row = await oc.current_version(db)
    if row is None or row.organization_id != case.organization_id:
        return {"connected": False, "reason": NOT_CONNECTED, "settings": SETTINGS_PATH}
    from app.services import ctem_ticket_behaviors as tb
    from app.services.ctem_ticketing_targets import uses_team_behaviors

    behaviors = await tb.load(db, row.organization_id)
    if move_to.strip() or adopt_url.strip():
        if not behaviors.any_configured:
            return {"connected": False, "reason": NOT_CONNECTED, "settings": SETTINGS_PATH}
        if adopt_url.strip():
            outcome = await adopt_case_ticket(
                db, case, behaviors, reference=adopt_url, base_url=base_url, now=now, hand_steps=rewrite_with
            )
        else:
            outcome = await move_case_ticket(
                db,
                case,
                behaviors,
                to=move_to,
                base_url=base_url,
                now=now,
                by_person=by_person,
                preconditions=preconditions,
                steps=steps,
                shown_priority=shown_priority,
            )
        _frame_if_moved(events, case, outcome, now or datetime.now(UTC))
        answer = {
            "connected": True,
            "action": outcome.action,
            "created": outcome.created,
            "error": outcome.error,
            "notes": outcome.notes,
            "tickets": managed_tickets(case),
            **_steps_answer(outcome, rewrite_with),
        }
        if outcome.code:
            answer["code"] = outcome.code
        if outcome.refused:
            answer["refused"] = outcome.refused
        return answer
    relinked = relink_key.strip()
    routed = uses_team_behaviors(behaviors) and not (detach or relinked or recreate)
    default = behavior = behaviors.default()
    # #6564: a key that names a repository says where its ticket lives, whatever the default behaviour is
    # connected to; any other key is read on the default one.
    repository = "" if detach or not behaviors.any_configured else parse_ticket_repository(relinked)
    adapter: Any
    if repository:
        behavior, adapter = await _adopting_behavior(db, behaviors, relinked)
    else:
        adapter = await adapter_for(db, target=default) if default is not None else NOT_CONNECTED
    target = behavior.id if repository and behavior is not None else ""
    if recreate and not (relinked or detach) and (replaced := managed_ticket(case)) is not None:
        # #6692: the new ticket is opened by the behaviour of the ticket it replaces, on the same tracker, never by
        # another one: when that behaviour opens no ticket any more, the answer says so and nothing changes.
        behavior = behaviors.by_id(ticket_target(replaced))
        adapter = (await _ticket_side(db, behaviors, replaced))[0]
        if uses_team_behaviors(behaviors) and behavior is not None:
            target = behavior.id
    if detach and isinstance(adapter, str) and (held_ticket := managed_ticket(case)) is not None:
        # #6692: the ticket's own behaviour may be connected when the default one is not.
        own_side = (await _ticket_side(db, behaviors, held_ticket))[0]
        adapter = adapter if isinstance(own_side, str) else own_side
    if isinstance(adapter, str) and not routed:
        return {"connected": False, "reason": adapter, "settings": SETTINGS_PATH}
    if repository and behavior is None:
        outcome = SyncOutcome(
            notes=[
                f"no connected ticket behavior can hold {relinked}: add a GitHub one for {repository} first; "
                "the case keeps its ticket"
            ],
            code="not_connected",
        )
    elif routed:
        # #5153: the case's assets routed to its named targets, one ticket per (case, target).
        outcome = await sync_case_routed(
            db,
            case,
            behaviors,
            base_url=base_url,
            events=events,
            now=now,
            create=create,
            by_person=by_person,
            preconditions=preconditions,
            steps=steps if create else (),
            shown_priority=shown_priority,
            hand_steps=rewrite_with,
        )
    elif isinstance(adapter, str):
        return {"connected": False, "reason": adapter, "settings": SETTINGS_PATH}
    elif detach:
        # #4935: one ticket out of the sync, without linking or opening another.
        current = managed_ticket(case)
        others = await linked_cases(db, case, current) if current is not None else []
        outcome = detach_managed_ticket(db, case, now=now, actor=actor, reason=detach_reason)
        if others and current is not None and outcome.action == "detached":
            # #5937: this case alone leaves the ticket; the others stay linked, told on the ticket, re-rendered.
            # #6692: on the tracker of the ticket's own behaviour, which may not be the default one.
            own_adapter, own_sync = await _ticket_side(db, behaviors, current)
            outcome.notes += await leave_shared_ticket(
                db,
                case,
                current,
                own_adapter,
                own_sync,
                others,
                reason=f"detached by {actor}",
                base_url=base_url,
                now=now,
            )
        _frame_if_moved(events, case, outcome, now or datetime.now(UTC))
    elif relinked or recreate:
        outcome = await relink_ticket(
            db,
            case,
            adapter,
            behavior.sync if behavior is not None else None,
            integration=behavior.integration if behavior is not None else "",
            key=relinked,
            base_url=base_url,
            now=now,
            by_person=by_person,
            preconditions=preconditions,
            steps=steps,
            shown_priority=shown_priority,
            replace=replace,
            target=target,
            behaviors=behaviors,
        )
        # #6564: by the key the tracker gave the linked ticket, which may be written otherwise than the one asked.
        held = next((t for t in managed_tickets(case) if str(t.get("key") or "") == outcome.linked_key), None)
        if rewrite_with and held is not None and not outcome.error:
            await _hand_steps(
                db,
                case,
                adapter,
                behavior.sync if behavior is not None else None,
                outcome,
                rewrite_with,
                base_url=base_url,
                now=now,
                target=ticket_target(held),
            )
        _frame_if_moved(events, case, outcome, now or datetime.now(UTC))
    else:
        outcome = await sync_case(
            db,
            case,
            adapter,
            default.sync if default is not None else None,
            integration=default.integration if default is not None else "",
            base_url=base_url,
            events=events,
            now=now,
            create=create,
            by_person=by_person,
            preconditions=preconditions,
            steps=steps if create else (),
            shown_priority=shown_priority,
            hand_steps=rewrite_with,
        )
    delivered = _steps_answer(outcome, rewrite_with)
    answer: dict[str, Any] = {
        "connected": True,
        "action": outcome.action,
        "created": outcome.created,
        "retest_requested": outcome.retest_requested,
        "error": outcome.error,
        "notes": outcome.notes,
        "ticket": managed_ticket(case),
    }
    if routed:
        answer["tickets"] = managed_tickets(case)
    if outcome.code:
        answer["code"] = outcome.code
    if outcome.description:
        # #4835: the description the create wrote, its affected-assets line included, for the read-back.
        answer["description"] = outcome.description
    answer.update(delivered)
    if outcome.refused:
        answer["refused"] = outcome.refused
    return answer


#: #5153: a ticket is moved to another target at most once in this window (damping of an owner that flips).
MOVE_DAMPING = timedelta(hours=24)
#: #5153: the reason a ticket closed because the case's assets now route to another target.
MOVED_REASON = "moved"


def _merge_outcome(into: SyncOutcome, step: SyncOutcome, target: str) -> None:
    """Fold one target's step into the case outcome (#5153); notes are prefixed with the target."""
    into.created = into.created or step.created
    into.updated = into.updated or step.updated
    into.retest_requested = into.retest_requested or step.retest_requested
    into.error = into.error or step.error
    into.notes.extend(f"{target}: {n}" for n in step.notes)
    into.refused = into.refused or step.refused
    into.code = into.code or step.code
    if step.description and not into.description:
        into.description = step.description
    if step.steps is not None:
        first = into.steps or StepsDelivery("")
        into.steps = StepsDelivery(
            step.steps.note,
            rewritten=first.rewritten or step.steps.rewritten,
            commented=first.commented or step.steps.commented,
            error=first.error or step.steps.error,
        )


def move_due(ticket: dict[str, Any], now: datetime) -> bool:
    """Whether a ticket whose target no longer takes the case may move now (#5153): not within :data:`MOVE_DAMPING`."""
    since = _when(ticket.get("at")) or _when((ticket.get("sync") or {}).get("since"))
    return since is None or now - since >= MOVE_DAMPING


async def _move_ticket(
    db: AsyncSession,
    case: CtemCase,
    behaviors: Any,
    ticket: dict[str, Any],
    *,
    to: Sequence[str],
    links: Sequence[str],
    now: datetime,
    why: str = "",
    base_url: str = "",
) -> SyncOutcome:
    """Close *ticket* as moved (#5153): a comment naming the new ticket(s), status cancelled, retired from the sync.

    Its target no longer takes any asset of the case (an owner changed). A ticket already
    done is retired as it is. A failure keeps the ticket and is retried at the next pass.
    #6692: a ticket other open cases follow is never closed for one of them: *case* leaves it, it stays open.
    """
    target_id = ticket_target(ticket)
    target = behaviors.by_id(target_id)
    reason = f"{MOVED_REASON} to {', '.join(to) or 'another target'}"
    others = await linked_cases(db, case, ticket)
    if others:
        shared_adapter, shared_sync = await _ticket_side(db, behaviors, ticket)
        if isinstance(shared_adapter, str) and target is not None:
            return SyncOutcome(error=shared_adapter, notes=[f"{ticket.get('key')} not moved: {shared_adapter}"])
        followed = f", followed on {', '.join(links)}" if links else ""
        left = await _leave_ticket(
            db,
            case,
            ticket,
            shared_adapter,
            shared_sync,
            others,
            reason=reason,
            said=f"{reason}{followed}",
            base_url=base_url,
            now=now,
        )
        return SyncOutcome(updated=True, notes=[f"{ticket.get('key')} left open: this case {reason}", *left])
    owned = True
    if ticket.get("status") not in ("done", "cancelled") and target is not None:
        repo = parse_ticket_repository(str(ticket.get("key") or ""))
        adapter = await adapter_for(db, target=target, repository=repo)
        if isinstance(adapter, str):
            return SyncOutcome(error=adapter, notes=[f"{ticket.get('key')} not moved: {adapter}"])
        where = ", ".join(links) or ", ".join(to) or "another team's ticket"
        try:
            # #6448: a ticket the sync did not create gets the pointer alone, its owner closes it.
            owned = await ticket_origin(case, ticket, adapter) == ownership.CREATED
            ticket = managed_ticket(case, target_id) or ticket
            await adapter.comment(
                str(ticket["key"]),
                f"Moved by XTM One: {why or f'the assets of {case_reference(case)} now belong to another team'}. "
                f"Follow it on {where}.",
            )
            if owned:
                draft = draft_of(case, target.sync, provider=adapter.provider)
                await adapter.update(str(ticket["key"]), draft, status="cancelled")
                _stamp_title([(case, ticket)], draft.title)
                ticket = managed_ticket(case, target_id) or ticket
        except TicketingError as exc:
            return SyncOutcome(error=str(exc), notes=[f"{ticket.get('key')} not moved: {exc}"])
    retire_ticket(case, ticket, now, reason=reason)
    done = "closed as" if owned else "was written outside the sync: left as it is, a comment says it is"
    return SyncOutcome(updated=True, notes=[f"{ticket.get('key')} {done} {reason}"])


def parse_ticket_repository(key: str) -> str:
    """The repository of a GitHub ticket key ``owner/name#N``, else empty (#5153)."""
    from app.services.ctem_ticketing_targets import parse_key

    return parse_key(key)[0]


async def sync_case_routed(
    db: AsyncSession,
    case: CtemCase,
    behaviors: Any,
    *,
    base_url: str = "",
    events: case_loop.PendingEvents | None = None,
    now: datetime | None = None,
    create: bool = False,
    by_person: bool = False,
    preconditions: Sequence[str] = (),
    steps: Sequence[str] = (),
    adapters: dict[tuple[str, str], TicketingAdapter | str] | None = None,
    shown_priority: str = "",
    read_after: datetime | None = None,
    hand_steps: Sequence[str] = (),
) -> SyncOutcome:
    """One sync step on *case* across its ticket behaviours (#5153, #5258). The caller commits.

    #5456: without *create*, a case holding no managed ticket and no pending creation is answered
    before any routing read; *adapters* (the scheduled pass's) keeps each behaviour's adapter,
    keyed by behaviour id and repository, for every case of the pass.

    The case's assets are routed (:func:`ctem_ticketing_targets.route`): one ticket per
    (case, target), never per asset, listing the assets routed to it grouped by owner
    (the rest in an attached CSV past the inline limit). Each target's ticket is created
    (on *create*, the gate passed once for the case), retried when its creation failed,
    pushed or pulled as :func:`sync_case` does for the single target. The re-test is
    asked once every ticket of the case is done. A ticket whose target no longer takes
    any asset of the case (an owner changed) is closed as moved with a link to the new
    ticket, at most once per :data:`MOVE_DAMPING`, and only once every target now taking
    the case holds its own ticket (the scheduled pass never creates one). *hand_steps* (#6448) go on each
    ticket the case already has, with the assets routed to it.
    """
    from app.services import ctem_ticketing_targets as tt

    now = now or datetime.now(UTC)
    outcome = SyncOutcome()
    # #6225: the tickets a relink kept beside the managed ones are read status-only on every pass, each with
    # its own behaviour's adapter, before routing (a case may hold only followed tickets).
    if followed_tickets(case):
        outcome.notes.extend(
            await pull_followed_tickets_routed(db, case, behaviors, adapters=adapters, events=events, now=now)
        )
    # #5620: a ticket recorded by hand never takes the early "no ticket" answer: routing runs, and the
    # behaviour whose integration it names adopts it below, as the single-target sync does (#3112).
    if not create and not managed_tickets(case) and pending_creation(case) is None and not hand_recorded_tickets(case):
        if followed_tickets(case):
            return outcome
        outcome.notes.append(
            "no ticket yet: propose one through the Mobilize gate, or a person opens it from the case"
            if case.state in OPEN_STATES
            else "no ticket for this case"
        )
        return outcome
    facts = await tt.case_asset_facts(db, case)
    pinned = pinned_targets(case, behaviors)
    if pinned:
        # #5541: a ticket a person moved or adopted stays with its team; routing never moves it back.
        routed = [tt.Routed(target, "pinned", list(facts)) for target in pinned]
    else:
        routed = tt.route(behaviors, facts, str(getattr(case, "owner_group_id", None) or ""))
    if not routed:
        outcome.notes.append("no ticket behavior takes this case")
        outcome.notes.extend(_untaken_notes(case))
        return outcome
    gated_once: dict[str, str] | None = None
    gate_read = False
    new_links: list[str] = []
    for part in routed:
        target = part.target
        repository = tt.repository_of(part)
        cache_key = (target.id, repository)
        if adapters is not None and cache_key in adapters:
            adapter = adapters[cache_key]
        else:
            adapter = await adapter_for(db, target=target, repository=repository)
            if adapters is not None:
                adapters[cache_key] = adapter
        if isinstance(adapter, str):
            outcome.notes.append(f"{target.id}: {adapter}")
            continue
        sync = target.sync
        ticket = managed_ticket(case, target.id)
        if ticket is None:
            ticket = adopt_recorded_ticket_routed(case, adapter, target, now=now)
            if ticket is not None:
                outcome.updated = True
                outcome.notes.append(f"{target.id}: the ticket {ticket.get('key')} recorded by hand joined the sync")
        if ticket is None:
            pending = pending_creation(case, target.id)
            if pending is not None and case.state not in OPEN_STATES:
                _drop_pending_creation(case, target.id)
                continue
            lines, attachment = tt.assets_block(part.assets, base_url=base_url)
            if pending is not None and not create:
                if not retry_due(pending, now):
                    continue
                kept_preconditions, kept_steps = pending_plan(pending)
                step = await ensure_ticket(
                    db,
                    case,
                    adapter,
                    sync,
                    integration=target.integration,
                    shown_priority=shown_priority,
                    base_url=base_url,
                    now=now,
                    preconditions=kept_preconditions,
                    steps=kept_steps,
                    target=target.id,
                    asset_lines=lines,
                    attachment=attachment,
                )
            elif create and case.state in OPEN_STATES:
                if not gate_read:
                    gated_once = await _gate_create(
                        db, case, sync, integration=target.integration, now=now, by_person=by_person, steps=steps
                    )
                    gate_read = True
                if gated_once:
                    outcome.refused = gated_once
                    outcome.notes.append(gated_once["reason"])
                    return outcome
                step = await ensure_ticket(
                    db,
                    case,
                    adapter,
                    sync,
                    integration=target.integration,
                    shown_priority=shown_priority,
                    base_url=base_url,
                    now=now,
                    preconditions=preconditions,
                    steps=steps,
                    policy=None if by_person else sync,
                    target=target.id,
                    asset_lines=lines,
                    attachment=attachment,
                )
            else:
                continue
            step.action = "created"
            refreshed = managed_ticket(case, target.id)
            if refreshed is not None:
                new_links.append(str(refreshed.get("url") or refreshed.get("key") or ""))
        else:
            lines = tt.assets_block(part.assets, base_url=base_url)[0]
            pulled = False
            if push_due(case, ticket):
                step = await push_case_state(db, case, adapter, sync, base_url=base_url, now=now, target=target.id)
                step.action = "pushed"
            else:
                said = await _refresh_body(
                    db, case, adapter, sync, base_url=base_url, now=now, target=target.id, asset_lines=lines
                )
                step = await pull_ticket_status(
                    db, case, adapter, sync, now=now, target=target.id, read_after=read_after
                )
                step.action = "pulled"
                step.notes[:0] = said
                pulled = not step.error
            await _hand_steps(
                db,
                case,
                adapter,
                sync,
                step,
                hand_steps,
                base_url=base_url,
                now=now,
                target=target.id,
                asset_lines=lines,
            )
            if pulled:
                await _keep_title(db, case, adapter, step, now=now, target=target.id, read_after=read_after)
            new_links.append(str(ticket.get("url") or ticket.get("key") or ""))
        if outcome.action == "none" or step.action == "created":
            outcome.action = step.action
        _merge_outcome(outcome, step, target.id)
    wanted_targets = {p.target.id for p in routed}
    # A ticket moves only once every target now taking the case holds its own ticket: the
    # scheduled pass never creates one, so retiring the old ticket earlier would leave the
    # case with no live ticket and nothing to follow.
    uncovered = sorted(t for t in wanted_targets if managed_ticket(case, t) is None)
    for ticket in managed_tickets(case):
        if ticket_target(ticket) in wanted_targets or not move_due(ticket, now):
            continue
        if uncovered:
            outcome.notes.append(f"{ticket.get('key')} kept: no ticket yet on {', '.join(uncovered)}")
            continue
        moved = await _move_ticket(
            db,
            case,
            behaviors,
            ticket,
            to=sorted(wanted_targets),
            links=[x for x in new_links if x],
            now=now,
            base_url=base_url,
        )
        _merge_outcome(outcome, moved, ticket_target(ticket))
    outcome.notes.extend(_untaken_notes(case))
    if outcome.retest_requested:
        _raise_retest(events, case, now, db=db)
    ask_loop_after_detach(db, events, case, outcome, now)
    _frame_if_moved(events, case, outcome, now)
    return outcome


# --- Move and adopt (#5541): one path for every ticket a person asks for -----------

#: Why a move or an adoption changed nothing (#5541), stable codes for the agents.
MOVE_REFUSALS = ("unknown_target", "key_unreadable", "already_linked", "case_not_open", "not_connected")
_GITHUB_ISSUE_URL = re.compile(r"^https?://github\.com/([^/\s]+/[^/\s]+)/(?:issues|pull)/(\d+)", re.IGNORECASE)
_JIRA_KEY = re.compile(r"(?:^|/browse/|selectedIssue=)([A-Z][A-Z0-9_]+-\d+)(?:$|[/?#&])")


def _untaken_notes(case: CtemCase) -> list[str]:
    """One note per ticket recorded by hand that a routed step left out of the sync (#6564), as :func:`sync_case` says.

    A record whose ticket the case also holds in the sync is not named: that ticket is followed.
    """
    synced = [str(t.get("key") or "") for t in case.tickets or [] if isinstance(t, dict) and t.get("sync")]
    return [
        f"the recorded ticket {t.get('integration')}:{t.get('key')} is not taken by a ticket behavior of this case: "
        "kept as a reference, not synced"
        for t in hand_recorded_tickets(case)
        if not any(_same_ticket_key(str(t.get("key")), key) for key in synced)
    ]


def hand_recorded_tickets(case: CtemCase) -> list[dict[str, Any]]:
    """The tickets written by hand on *case* (``record_ctem_case_ticket``: a key, no sync record) (#5620)."""
    return [
        t for t in case.tickets or [] if isinstance(t, dict) and not t.get("sync") and str(t.get("key") or "").strip()
    ]


def adopt_recorded_ticket_routed(case: CtemCase, adapter: Any, target: Any, *, now: datetime) -> dict[str, Any] | None:
    """Adopt into *target*'s sync the newest ticket recorded by hand of its integration (#5620), else ``None``.

    The ticket's ``integration`` names the behaviour's integration (its id) or its provider key
    (:func:`of_integration`), as :func:`adopt_recorded_ticket` reads it for the single target. The
    adopted entry carries the behaviour as its target and is pinned, so routing never moves a ticket
    a person chose to another team (#5541). Nothing is created, no ``ticket`` event is raised; its
    status is read by the pull that follows. The caller commits.
    """
    integration = str(getattr(target, "integration", "") or "").strip()
    if not integration:
        return None
    adopted = adopt_recorded_ticket(case, adapter, integration=integration, now=now)
    if adopted is None:
        return None
    entry = {**adopted, "sync": {**(adopted.get("sync") or {}), **_target_extra(target.id), "pinned": True}}
    case.tickets = [entry if t is adopted else t for t in (case.tickets or [])]
    return entry


def pinned_targets(case: CtemCase, behaviors: Any) -> list[Any]:
    """The behaviours routing keeps on *case* once a person moved or adopted its ticket (#5541), else none.

    A pinned ticket freezes the routing of its case: every managed ticket's behaviour is kept as
    it is, so the scheduled pass never moves the ticket back to the team the assets route to.
    """
    tickets = managed_tickets(case)
    # #6692: a new ticket asked in the place of another and not opened yet is retried with the same team.
    waiting = [t for t in case.tickets or [] if is_pending_creation(t) and (t.get("sync") or {}).get("replaces")]
    if not waiting and not any((t.get("sync") or {}).get("pinned") for t in tickets):
        return []
    tickets = [*tickets, *waiting]
    out: list[Any] = []
    for ticket in tickets:
        target = behaviors.by_id(ticket_target(ticket))
        if target is not None and target.configured and target not in out:
            out.append(target)
    return out


def resolve_behavior(behaviors: Any, wanted: str) -> Any:
    """The configured behaviour *wanted* names (#5541): its id, its name or its owning team's id, else ``None``."""
    text = " ".join(str(wanted or "").split()).casefold()
    if not text:
        return None
    for behavior in behaviors.configured():
        names = {behavior.id.casefold(), behavior.name.casefold(), str(behavior.owner_group or "").casefold()}
        if text in names:
            return behavior
    return None


def ticket_key_of(reference: str) -> str:
    """The ticket key a URL or a key names (#5541): ``owner/name#N`` for GitHub, ``KEY-N`` for Jira, else as given."""
    text = str(reference or "").strip()
    found = _GITHUB_ISSUE_URL.match(text)
    if found:
        return f"{found.group(1)}#{found.group(2)}"
    jira = _JIRA_KEY.search(text)
    if jira and ("://" in text or text == jira.group(1)):
        return jira.group(1)
    return text


def _pin(case: CtemCase, target: str, **extra: Any) -> None:
    """Mark the managed ticket of *target* as pinned (#5541), with *extra* on its sync record."""
    current = managed_ticket(case, target)
    if current is None:
        return
    pinned = dict(current)
    pinned["sync"] = {**(current.get("sync") or {}), "pinned": True, **{k: v for k, v in extra.items() if v}}
    case.tickets = [pinned if t is current else t for t in (case.tickets or [])]


async def move_case_ticket(
    db: AsyncSession,
    case: CtemCase,
    behaviors: Any,
    *,
    to: str,
    base_url: str = "",
    now: datetime | None = None,
    by_person: bool = False,
    preconditions: Sequence[str] = (),
    steps: Sequence[str] = (),
    shown_priority: str = "",
) -> SyncOutcome:
    """Move the ticket of *case* to the behaviour *to* names (#5541). The caller commits.

    The new ticket is opened on that behaviour (labels, correlation and case link as every sync
    ticket), then every other managed ticket is closed with a pointer to it and retired. The new
    ticket is pinned: the scheduled routing never moves it back. Idempotent: a case whose only
    managed ticket is already on that behaviour changes nothing. A refused or failed creation
    keeps the old ticket.
    """
    from app.services import ctem_ticketing_targets as tt

    now = now or datetime.now(UTC)
    target = resolve_behavior(behaviors, to)
    if target is None:
        known = ", ".join(f"{b.name} ({b.id})" for b in behaviors.configured()) or "none"
        return SyncOutcome(notes=[f"no ticket behavior named {to!r}: one of {known}"], code="unknown_target")
    current = managed_ticket(case, target.id)
    others = [t for t in managed_tickets(case) if ticket_target(t) != target.id]
    if current is not None and not others:
        _pin(case, target.id)
        return SyncOutcome(
            notes=[f"the case's ticket is already with {target.name}: {current.get('key')}"], code="already_linked"
        )
    if current is None and case.state not in OPEN_STATES:
        return SyncOutcome(notes=["the case is not open: adopt an existing ticket instead"], code="case_not_open")
    facts = await tt.case_asset_facts(db, case)
    part = tt.Routed(target, "moved", list(facts))
    adapter = await adapter_for(db, target=target, repository=tt.repository_of(part))
    if isinstance(adapter, str):
        return SyncOutcome(notes=[f"{target.id}: {adapter}"], code="not_connected", error=adapter)
    outcome = SyncOutcome()
    if current is None:
        refused = await _gate_create(
            db, case, target.sync, integration=target.integration, now=now, by_person=by_person, steps=steps
        )
        if refused:
            return SyncOutcome(notes=[refused["reason"]], refused=refused)
        lines, attachment = tt.assets_block(part.assets, base_url=base_url)
        outcome = await ensure_ticket(
            db,
            case,
            adapter,
            target.sync,
            integration=target.integration,
            shown_priority=shown_priority,
            base_url=base_url,
            now=now,
            preconditions=preconditions,
            steps=steps,
            policy=None if by_person else target.sync,
            target=target.id,
            asset_lines=lines,
            attachment=attachment,
        )
        current = managed_ticket(case, target.id)
        if current is None:
            outcome.action = "pending"
            outcome.notes.append("the new ticket is not opened yet: the old ticket is kept")
            return outcome
    # The creation rewrote case.tickets: read the other tickets again, by the entries the case now holds.
    others = [t for t in managed_tickets(case) if ticket_target(t) != target.id]
    _pin(case, target.id, moved_from=", ".join(str(t.get("key") or "") for t in others))
    current = managed_ticket(case, target.id) or current
    link = str(current.get("url") or current.get("key") or "")
    for ticket in [t for t in managed_tickets(case) if ticket_target(t) != target.id]:
        moved = await _move_ticket(
            db,
            case,
            behaviors,
            ticket,
            to=[target.name],
            links=[link] if link else [],
            now=now,
            why=f"CTEM case {case.id} was moved to {target.name}",
            base_url=base_url,
        )
        _merge_outcome(outcome, moved, ticket_target(ticket))
    outcome.action = "moved"
    outcome.updated = True
    outcome.notes.append(f"the case's ticket is {current.get('key')} with {target.name}")
    return outcome


async def _adopting_behavior(db: AsyncSession, behaviors: Any, key: str) -> tuple[Any, Any]:
    """The behaviour and adapter that can hold the ticket *key* (#5541): a GitHub key on a GitHub behaviour
    of that repository (or in ``finding`` mode), any other key on a Jira or ServiceNow behaviour."""
    from app.services.ctem_ticketing_targets import parse_key

    repo, number = parse_key(key)
    fallback: tuple[Any, Any] = (None, None)
    for behavior in behaviors.configured():
        adapter = await adapter_for(db, target=behavior, repository=repo)
        if isinstance(adapter, str):
            continue
        provider = getattr(adapter, "provider", "")
        if number:
            if provider != "github":
                continue
            if str(getattr(adapter, "repository", "")).casefold() == repo.casefold():
                return behavior, adapter
        elif provider != "github" and fallback[0] is None:
            fallback = (behavior, adapter)
    return fallback


async def adopt_case_ticket(
    db: AsyncSession,
    case: CtemCase,
    behaviors: Any,
    *,
    reference: str,
    base_url: str = "",
    now: datetime | None = None,
    hand_steps: Sequence[str] = (),
) -> SyncOutcome:
    """Bring a ticket written outside the sync onto *case* (#5541). The caller commits.

    *reference* is the ticket's URL or key. The ticket is read on the behaviour that can hold it,
    gets the ``xtm-ctem`` label, the behaviour's labels and the case's correlation label (where the
    tracker takes labels) and a comment with the correlation and the case link, then becomes the
    case's managed ticket for that behaviour, pinned. A managed ticket of the same behaviour is
    retired from the sync (left as it is on its tracker). Idempotent: a ticket already managed
    changes nothing. *hand_steps* (#6448), the approved steps, are one more comment, once per plan.
    """
    from app.services.ctem_ticketing_targets import correlation_for

    now = now or datetime.now(UTC)
    key = ticket_key_of(reference)
    if not key:
        return SyncOutcome(notes=["name the ticket to adopt by its URL or key"], code="key_unreadable")
    for ticket in managed_tickets(case):
        if str(ticket.get("key") or "") == key:
            _pin(case, ticket_target(ticket))
            outcome = SyncOutcome(notes=[f"the case already follows {key}"], code="already_linked")
            held, reached = await _adopting_behavior(db, behaviors, key) if hand_steps else (None, None)
            if held is not None:
                await _hand_steps(
                    db,
                    case,
                    reached,
                    held.sync,
                    outcome,
                    hand_steps,
                    base_url=base_url,
                    now=now,
                    target=ticket_target(ticket),
                )
            return outcome
    target, adapter = await _adopting_behavior(db, behaviors, key)
    if target is None:
        return SyncOutcome(
            notes=[f"no connected ticket behavior can hold {key}: add one for its tracker first"],
            code="not_connected",
        )
    try:
        remote = await adapter.read_status(key)
    except TicketingError as exc:
        return SyncOutcome(error=str(exc), notes=[f"{key} could not be read"], code="key_unreadable")
    correlation = correlation_for(correlation_of(case), target.id)
    labels = [*(getattr(target.sync, "labels", []) or []), "xtm-ctem", correlation]
    notes: list[str] = []
    try:
        add_labels = getattr(adapter, "add_labels", None)
        if add_labels is not None:
            await add_labels(remote.key, labels)
        await adapter.comment(
            remote.key,
            f"Linked by XTM One to {case_reference(case, base_url)}. "
            "Its status now follows the case, and the case's re-test follows this ticket. "
            f"{reference_line(correlation)}",
        )
    except TicketingError as exc:
        notes.append(f"{remote.key} adopted, its labels or comment not written: {exc}")
    previous = managed_ticket(case, target.id)
    if previous is not None:
        reason = f"replaced by the adopted ticket {remote.key}"
        others = await linked_cases(db, case, previous)
        if others:
            # #6692: the other cases keep the ticket this one leaves.
            held_by, side_sync = await _ticket_side(db, behaviors, previous)
            notes += await _leave_ticket(
                db, case, previous, held_by, side_sync, others, reason=reason, base_url=base_url, now=now
            )
        else:
            retire_ticket(case, previous, now, reason=reason)
    _drop_pending_creation(case, target.id)
    case_loop.record_ticket(
        db,
        case,
        integration=target.integration,
        key=remote.key,
        url=remote.url or None,
        status=remote.status,
        now=now,
        sync=_sync_record(
            "in_sync",
            now,
            adapter,
            correlation,
            external_status=remote.external_status,
            priority=remote.priority,
            pinned=True,
            adopted_from=str(reference or "").strip()[:300],
            origin=ownership.LINKED,
            **_target_extra(target.id),
        ),
    )
    notes.append(f"the case follows {remote.key} with {target.name}")
    notes += await _shared_with(db, case, managed_ticket(case, target.id))
    outcome = SyncOutcome(updated=True, action="adopted", notes=notes)
    await _hand_steps(db, case, adapter, target.sync, outcome, hand_steps, base_url=base_url, now=now, target=target.id)
    return outcome


#: The correlation keys of a case's ``ctem.mobilize`` decision item (``ctem_case_gate_records.GATE_ITEM_PREFIXES``).
_MOBILIZE_ITEM_PREFIXES = ("ctem:f1:case-mobilize:", "ctem:f2:mobilize:")


async def remediation_preconditions(db: AsyncSession, case_id: Any) -> list[str]:
    """The preconditions of the remediation option last chosen on *case_id* (#2947), read from its outcome note.

    ``decide_ctem_case_remediation`` writes them on the case whoever decided; the
    ticket the Mobilize step opens carries them. Empty when none was chosen or none given.
    """
    from sqlalchemy import or_, select

    from app.models.ctem_case import CtemCaseEvent
    from app.services import ctem_remediation_decision as decision_rules

    notes = (
        await db.execute(
            select(CtemCaseEvent.reason)
            .where(
                CtemCaseEvent.case_id == case_id,
                CtemCaseEvent.kind == "note",
                # The markdown note (#4361) and the older plain one read the same.
                or_(*(CtemCaseEvent.reason.like(p) for p in decision_rules.DECIDED_NOTE_LIKE)),
            )
            .order_by(CtemCaseEvent.at.desc())
            .limit(1)
        )
    ).scalar()
    return decision_rules.preconditions_of_note(notes)


#: The payload key of a Mobilize decision that holds the remediation steps it asks a person to approve (#4801).
#: With :data:`STEPS_BY_OPTION_PAYLOAD_KEY` beside it, it holds only the steps every option shares (#6005).
STEPS_PAYLOAD_KEY = "remediation_steps"
#: The payload key mapping each option key of a Mobilize decision to the steps of that option only (#6005).
STEPS_BY_OPTION_PAYLOAD_KEY = "remediation_steps_by_option"
#: Where the steps a ticket is opened with come from (#6005), named in the tool answer as ``steps_source``:
#: the answered option's own list, the decision's flat list, or the caller's ``steps``.
STEPS_FROM_OPTION = "option_steps"
STEPS_FROM_PAYLOAD = "payload"
STEPS_FROM_ARGUMENT = "argument"


def _option_steps(payload: Any, ask: Any, chosen: str) -> list[str] | None:
    """The steps of the answered option *chosen* (casefolded), ``None`` when the decision keeps none per option."""
    by_option = payload.get(STEPS_BY_OPTION_PAYLOAD_KEY) if isinstance(payload, dict) else None
    if isinstance(by_option, dict):
        mine = next((v for k, v in by_option.items() if str(k).casefold() == chosen), None) if chosen else None
        return clean_steps(mine)
    if chosen and isinstance(ask, dict):
        for entry in ask.get("options") or []:
            if isinstance(entry, dict) and str(entry.get("key", "")).casefold() == chosen:
                found = clean_steps(entry.get("steps"))
                if found:
                    return found
    return None


def _label_of(ask: Any, option: Any, label: Any = None) -> Any:
    """The label of the answered *option*: the answer's own *label*, else the one the card showed (pure)."""
    if label or not isinstance(ask, dict):
        return label
    chosen = str(option or "").casefold()
    entries = [o for o in ask.get("options") or [] if isinstance(o, dict)]
    return next((o.get("label") for o in entries if chosen and str(o.get("key", "")).casefold() == chosen), None)


def plan_of_decision(payload: Any, ask: Any = None, option: Any = None, label: Any = None) -> tuple[list[str], str]:
    """The approved remediation steps of a Mobilize decision and their source (#4801, #6005), else ``([], "")``. Pure.

    #6637: nothing unless the answer approves (``ctem_gate_answer.approves_mobilize``): an option that refuses,
    holds, waits or closes approved no step, and neither did an answer in the person's own words.
    """
    from app.services.ctem_gate_answer import approves_mobilize

    if not approves_mobilize(option, _label_of(ask, option, label)):
        return [], ""
    return _held_steps(payload, ask, option)


def _held_steps(payload: Any, ask: Any = None, option: Any = None) -> tuple[list[str], str]:
    """The steps a Mobilize decision holds for *option* and their source, whatever its answer said (pure).

    Per option: with ``remediation_steps_by_option`` in the payload, the flat ``remediation_steps``
    are the steps every option shares, followed by the answered option's own list
    (:data:`STEPS_FROM_OPTION`); a decision with no such map keeps the former rule, the chosen
    option's own ``steps`` in the ask. Otherwise the flat payload list (:data:`STEPS_FROM_PAYLOAD`),
    which ties no step to an option: the caller's ``steps`` win over it (:func:`pick_plan`).
    """
    chosen = str(option or "").casefold()
    flat = clean_steps(payload.get(STEPS_PAYLOAD_KEY) if isinstance(payload, dict) else None)
    mine = _option_steps(payload, ask, chosen)
    keyed = isinstance(payload, dict) and isinstance(payload.get(STEPS_BY_OPTION_PAYLOAD_KEY), dict)
    if mine:
        return (flat + mine)[:MAX_STEPS] if keyed else mine, STEPS_FROM_OPTION
    return (flat, STEPS_FROM_PAYLOAD) if flat else ([], "")


def steps_of_decision(payload: Any, ask: Any = None, option: Any = None) -> list[str]:
    """The approved remediation steps of a Mobilize decision (#4801), else empty: :func:`plan_of_decision`. Pure."""
    return plan_of_decision(payload, ask, option)[0]


def pick_plan(approved: Sequence[str], source: str, given: Sequence[str]) -> tuple[list[str], str]:
    """The steps a ticket the caller opens carries, and their source (#6005). Pure.

    The answered option's own steps win; otherwise the caller's *given* steps win over the
    decision's flat list, so a payload step the caller left out is never written as approved;
    with neither, the flat list.
    """
    if source == STEPS_FROM_OPTION and approved:
        return list(approved), STEPS_FROM_OPTION
    if given:
        return clean_steps(given), STEPS_FROM_ARGUMENT
    return (list(approved), STEPS_FROM_PAYLOAD) if approved else ([], "")


async def approved_steps(db: AsyncSession, case_id: Any) -> list[str]:
    """The remediation steps a person approved at the ``ctem.mobilize`` decision of *case_id* (#4801).

    The steps of :func:`approved_plan`, without their source.
    """
    return (await approved_plan(db, case_id))[0]


async def unapproved_steps(db: AsyncSession, case_id: Any) -> list[str]:
    """The steps the newest answered Mobilize decision of *case_id* holds when its answer approved nothing (#6637)."""
    return (await mobilize_standing(db, case_id)).unapproved


async def approved_plan(db: AsyncSession, case_id: Any) -> tuple[list[str], str]:
    """The steps last approved at the ``ctem.mobilize`` gate of *case_id* and their source (#6005).

    Read from the newest answered Mobilize decision whose answer approves (#6637), so a later refusal or
    written answer leaves the plan of the ticket the case has; ``([], "")`` when no answer approved or
    that decision recorded no steps. A NEW ticket asks :func:`mobilize_standing` whether it may use it.
    """
    standing = await mobilize_standing(db, case_id)
    return standing.steps, standing.source


@dataclass(frozen=True)
class MobilizeStanding:
    """What the answered ``ctem.mobilize`` decisions of a case allow (#6637)."""

    #: The newest answer approves: an agent's create is then the person's, and carries :attr:`steps`.
    approved: bool = False
    #: The steps of the newest answer that approves, older than a later refusal or not, and their source.
    steps: list[str] = field(default_factory=list)
    source: str = ""
    #: The steps the newest answered decision holds when its answer approved nothing: nobody's plan.
    unapproved: list[str] = field(default_factory=list)
    #: The work item of the newest answered decision.
    newest_item: str = ""

    def opening_plan(self) -> list[str]:
        """The approved steps a NEW ticket may carry: none once a later answer did not approve."""
        return self.steps if self.approved else []


def standing_of(rows: Iterable[tuple[Any, Any, Any, Any]]) -> MobilizeStanding:
    """:class:`MobilizeStanding` of *rows*, ``(work item id, payload, ask, answer)`` newest answer first. Pure."""
    from app.services.ctem_gate_answer import approves_mobilize

    newest_item, unapproved = "", list[str]()
    for item_id, payload, ask, answer in rows:
        said = answer if isinstance(answer, dict) else {}
        option = said.get("option")
        first = not newest_item
        newest_item = newest_item or str(item_id)
        if approves_mobilize(option, _label_of(ask, option, said.get("label"))):
            steps, source = plan_of_decision(payload, ask, option, said.get("label"))
            return MobilizeStanding(first, steps, source, unapproved, newest_item)
        if first:
            unapproved = _held_steps(payload, ask, option)[0]
    return MobilizeStanding(unapproved=unapproved, newest_item=newest_item)


#: Why an agent's call cannot act on a Mobilize answer it names (#6637).
NO_MOBILIZE_APPROVAL = (
    "Refused: nothing was done, the Mobilize answer cannot be applied: {why}. Name in decision_item_id the case's "
    "newest Mobilize decision, answered by a person whose words approve the ticket, with the steps they approve."
)


async def apply_written_approval(
    db: AsyncSession, case: CtemCase, decision_item_id: object, standing: MobilizeStanding, steps: Sequence[str]
) -> None:
    """Check that *decision_item_id* lets an agent act on the words of a Mobilize answer (#6637). Reads only.

    Code reads no approval in a person's own words: the agent that read them names the decision, and the call is
    then the person's. The provenance is the shared rule (``ctem_gate_answer.person_answered_decision``), on the
    newest answered Mobilize decision alone, so an older yes never overrides a later no. An option that approves
    nothing is never applied, and steps the decision holds are never taken unsaid: the caller passes *steps*.
    Raises :class:`ctem_cases.CaseRuleError` (:data:`NO_MOBILIZE_APPROVAL`).
    """
    from app.services import ctem_cases as rules
    from app.services.ctem_gate_answer import approves_mobilize, person_answered_decision
    from app.services.ctem_gate_order import MOBILIZE

    _person, item, decision, gate, option, label, _words = await person_answered_decision(
        db, case, decision_item_id, template=NO_MOBILIZE_APPROVAL
    )
    why = ""
    if gate != MOBILIZE:
        why = f"decision {item.id} is not a Mobilize decision"
    elif str(item.id) != standing.newest_item:
        why = f"decision {item.id} is not the newest Mobilize answer of the case"
    elif option.strip() and not approves_mobilize(option, _label_of(decision.ask, option, label)):
        why = f'decision {item.id} was answered "{str(label or option).strip()}", which approves no ticket'
    elif not option.strip() and standing.unapproved and not steps:
        why = f"decision {item.id} holds steps, and the call does not say which ones the person approved"
    if why:
        raise rules.CaseRuleError(NO_MOBILIZE_APPROVAL.format(why=why))


async def mobilize_standing(db: AsyncSession, case_id: Any) -> MobilizeStanding:
    """What the answered Mobilize decisions of *case_id* allow (:func:`standing_of`), one read."""
    from sqlalchemy import select

    from app.models.decision import Decision
    from app.models.work_item import WorkItem

    keys = [prefix + str(case_id) for prefix in _MOBILIZE_ITEM_PREFIXES]
    rows = (
        await db.execute(
            select(WorkItem.id, WorkItem.payload, Decision.ask, Decision.answer)
            .join(WorkItem, WorkItem.id == Decision.source_id)
            .where(
                Decision.source_type == "work_item",
                Decision.status == "answered",
                WorkItem.correlation_key.in_(keys),
            )
            .order_by(Decision.answered_at.desc().nulls_last())
        )
    ).all()
    return standing_of((item_id, payload, ask, answer) for item_id, payload, ask, answer in rows)


def _raise_retest(
    events: case_loop.PendingEvents | None,
    case: CtemCase,
    now: datetime,
    *,
    db: AsyncSession | None = None,
    ticket: dict[str, Any] | None = None,
) -> None:
    """Queue ``ctem_case.retest_requested`` once per ticket change (dedupe key: case and ticket time).

    With *db*, the case history also records it (``retest_requested``, CTEM-19-UI #1032), so the
    case page says the re-test started because the ticket reached done. *ticket* (#6225): the
    followed ticket that reached done, else the managed one.
    """
    ticket = ticket or managed_ticket(case) or {}
    if db is not None:
        db.add(
            CtemCaseEvent(
                case_id=case.id,
                actor="system",
                kind="retest_requested",
                at=now,
                evidence=f"{ticket.get('integration')}:{ticket.get('key')}",
            )
        )
    if events is None:
        return
    events.add(
        CASE_RETEST_REQUESTED,
        {**case_loop.case_data(case), "ticket_integration": ticket.get("integration"), "ticket_key": ticket.get("key")},
        f"{CASE_RETEST_REQUESTED}:{case.id}:{ticket.get('at', now.isoformat())}",
    )


# --- Inbound status events (Jira pushes; ServiceNow is polled by sync_cases) ----


@dataclass(frozen=True)
class _InboundSource:
    """Stands for the adapter when the status arrived on an event: only ``provider`` is read."""

    provider: str


async def apply_inbound_status(
    db: AsyncSession,
    *,
    integration_id: str,
    key: str,
    status_name: str,
    category: str = "",
    provider: str = "jira",
    events: case_loop.PendingEvents | None = None,
    now: datetime | None = None,
    resolution: str = "",
) -> SyncOutcome | None:
    """Apply a ticket status an inbound event carried to the case that manages that ticket.

    Only the declared ticketing integration counts; a ticket no case manages
    answers ``None``. The status goes through the customer's ``status_map``
    like a pull, so the case moves the moment the ticket does, and ``done``
    asks for the re-test once. The caller commits and publishes *events*.
    """
    from sqlalchemy import select

    from app.services.organization import profile as oc

    now = now or datetime.now(UTC)
    key = (key or "").strip()
    if not key or not integration_id:
        return None
    row = await oc.current_version(db)
    if row is None:
        return None
    from app.services import ctem_ticket_behaviors as tb

    behaviors = await tb.load(db, row.organization_id)
    # #5258: the behaviour on this integration maps the status with its own settings, the Default first.
    named = behaviors.by_integration(str(integration_id))
    if named is None:
        return None
    sync = named.sync
    cases = (
        (
            await db.execute(
                select(CtemCase)
                # A demo case never opens or syncs an external ticket (#3475).
                .where(CtemCase.organization_id == row.organization_id, CtemCase.demo.is_(False))
                .order_by(CtemCase.updated_at.desc())
                .limit(SYNC_BATCH)
            )
        )
        .scalars()
        .all()
    )
    source = cast(TicketingAdapter, _InboundSource(provider))
    uses_targets = any(b.configured for b in behaviors.teams)
    for case in cases:
        # #5153: a case holds one ticket per target: the one with this key, else the single managed one.
        ticket = next(
            (
                t
                for t in managed_tickets(case)
                if str(t.get("key")) == key and str(t.get("integration")) == str(integration_id)
            ),
            None,
        ) or managed_ticket(case)
        managed = (
            ticket is not None
            and str(ticket.get("key")) == key
            and str(ticket.get("integration")) == str(integration_id)
        )
        # A ticket recorded by hand of the declared integration is adopted on its first event (#3112).
        if not managed and (
            ticket is not None
            or recorded_ticket(case, integration=str(integration_id), provider=provider, key=key) is None
        ):
            continue
        # The case row locked until the caller's commit (#2373): a concurrent tool or loop write
        # of the same case waits, and the ticket moves the state the case is really in.
        case = await case_loop.locked_case(db, case.id) or case
        if not managed:
            ticket = adopt_recorded_ticket(case, source, integration=str(integration_id), now=now, key=key)
            if ticket is None:
                continue
        remote = RemoteTicket(
            key=key,
            url=str(ticket.get("url") or ""),
            status=map_status(
                status_name,
                status_map=dict(getattr(sync, "status_map", {}) or {}),
                category=category,
                table=(getattr(sync, "record_type", "") or "incident") if provider == "servicenow" else "",
                resolution=resolution,
                resolution_map=dict(getattr(sync, "resolution_map", {}) or {}),
            ),
            external_status=f"{status_name} ({resolution})" if resolution and category == "done" else status_name,
        )
        # The status is given (``remote``): pull_ticket_status reads only the adapter's provider name.
        target = ticket_target(ticket) if uses_targets else ""
        outcome = await pull_ticket_status(db, case, source, sync, remote=remote, now=now, target=target)
        if outcome.retest_requested:
            _raise_retest(events, case, now, db=db)
        ask_loop_after_detach(db, events, case, outcome, now)
        _frame_if_moved(events, case, outcome, now)
        return outcome
    return None


async def apply_jira_delivery(integration_id: str, payload: Any) -> SyncOutcome | None:
    """Move the case of a Jira issue a verified webhook delivery carries (``jira_webhooks``).

    Never raises: a failure is logged and the next ``sync_cases`` pull applies the status.
    """
    from app.core.database import async_session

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
    pending = case_loop.PendingEvents()
    try:
        async with async_session() as db:
            outcome = await apply_inbound_status(
                db,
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
        await case_loop.publish_pending(pending)
        return outcome
    except Exception:
        logger.warning("CTEM ticket status from a Jira delivery left to the sync pull", exc_info=True)
        return None


async def ticketing_target(db: AsyncSession) -> dict[str, Any]:
    """Whether a ticket behaviour opens tickets, for the case screens (CTEM-19-UI, #1032, #5258).

    Reads the behaviours only (no credential, no remote call): ``connected`` false
    carries the reason and the settings link the screens show, never an error.
    """
    from app.services import ctem_ticket_behaviors as tb
    from app.services.organization import profile as oc

    row = await oc.current_version(db)
    configured = False
    if row is not None:
        configured = (await tb.load(db, row.organization_id)).any_configured
    if not configured:
        return {"connected": False, "reason": NOT_CONNECTED, "settings": SETTINGS_PATH}
    return {"connected": True, "settings": SETTINGS_PATH}


#: The providers the sync knows, by integration provider key. A new ticketing
#: provider adds its adapter here and documents it in dev-docs/ctem-ticketing.md.
ADAPTERS: dict[str, type] = {"jira": JiraAdapter, "servicenow": ServiceNowAdapter}
#: Every provider a ticketing target may name: the adapters above and GitHub issues (#5153), whose adapter
#: lives in ``ctem_ticketing_targets`` (it imports this module's contract types).
TICKETING_PROVIDERS: frozenset[str] = frozenset({*ADAPTERS, "github"})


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


async def person_ticket_links(db: AsyncSession, rendered: Sequence[dict[str, Any]]) -> None:
    """Serve each Jira ticket link of the rendered cases on the Jira site, in place (#3924).

    A ticket stored before #3924 carries a browse link on the API gateway
    (``https://api.atlassian.com/ex/jira/<cloud_id>/browse/<KEY>``), which a
    person cannot open: it is served as ``<site_url>/browse/<KEY>`` from the
    integration's stored site, or with no link when no site is known. The stored
    ticket is never changed here (the next sync writes the site link); every
    rewritten ticket is a new dict, never the case row's own JSON.
    """
    from app.integrations.providers.jira._common import gateway_browse_parts, person_browse_url
    from app.models.integration import Integration

    wanted = {
        str(t.get("integration") or "")
        for row in rendered
        for t in (row.get("tickets") or [])
        if isinstance(t, dict) and gateway_browse_parts(t.get("url"))
    }
    if not wanted:
        return
    sites: dict[str, str] = {}
    for integration_id in wanted:
        try:
            integration = await db.get(Integration, uuid.UUID(integration_id))
        except ValueError:
            integration = None
        sites[integration_id] = stored_jira_site_url(integration) if integration is not None else ""
    for row in rendered:
        tickets = row.get("tickets")
        if not tickets:
            continue
        row["tickets"] = [
            {**t, "url": person_browse_url(t.get("url"), sites.get(str(t.get("integration") or ""), ""))}
            if isinstance(t, dict) and gateway_browse_parts(t.get("url"))
            else t
            for t in tickets
        ]


async def adapter_for(db: AsyncSession, *, target: Any, repository: str = "") -> TicketingAdapter | str:
    """The adapter of a ticket behaviour, or the reason there is none (shown on the case).

    *target* is a ticket behaviour (#5258, ``ctem_ticket_behaviors.Behavior`` or its
    fields); ``None`` answers not connected. A GitHub behaviour files in its fixed
    repository, or in *repository* (the finding's) when its ``repository_mode`` is
    ``finding``.
    """
    from app.models.integration import Integration
    from app.services.integration_tools import _get_token

    integration_id = (getattr(target, "integration", "") or "").strip()
    project = (getattr(target, "project", "") or "").strip()
    if not integration_id:
        return NOT_CONNECTED
    try:
        integration = await db.get(Integration, uuid.UUID(integration_id))
    except ValueError:
        return f"the ticketing target {integration_id!r} is not an integration id"
    if integration is None:
        return INTEGRATION_GONE
    if integration.provider not in TICKETING_PROVIDERS:
        return f"{integration.provider} has no ticketing sync yet"
    sync = getattr(target, "sync", None)
    status_map = dict(getattr(sync, "status_map", {}) or {})
    record_type = getattr(sync, "record_type", "") or ""
    owner = str(integration.user_id) if integration.user_id else None
    token = await _get_token(db, integration_id, integration.provider, user_id=owner, integ=integration)
    if not token:
        return NO_CREDENTIAL
    if integration.provider == "github":
        from app.services.ctem_ticketing_targets import GitHubIssuesAdapter

        repo = (
            repository.strip()
            if getattr(target, "repository_mode", "fixed") == "finding"
            else (getattr(target, "repository", "") or "").strip()
        )
        if not repo:
            return "the GitHub ticketing target names no repository for this case"
        return GitHubIssuesAdapter(
            token, repo, status_map=status_map, assignee=str(getattr(sync, "assignee", "") or "").strip()
        )
    if integration.provider == "jira":
        from app.integrations.providers.jira._common import jira_headers, parse_jira_token

        base, access = parse_jira_token(token)
        if not base or not access:
            return NO_JIRA_SITE
        site = await jira_site_url(integration, access_token=access)
        return JiraAdapter(
            base,
            jira_headers(access),
            project,
            status_map=status_map,
            site_url=site,
            resolution_map=dict(getattr(sync, "resolution_map", {}) or {}),
        )
    from app.integrations.providers.servicenow._common import build_servicenow_headers, parse_servicenow_token

    base, user, password = parse_servicenow_token(token)
    if not base:
        return "the ServiceNow integration has no instance URL"
    if (record_type or "incident") not in SERVICENOW_TABLES:
        return f"the ServiceNow table {record_type!r} has no ticketing sync"
    return ServiceNowAdapter(
        base,
        build_servicenow_headers(user, password),
        record_type or "incident",
        group=project,
        status_map=status_map,
    )


async def target_problem(db: AsyncSession, target: Any) -> dict[str, str] | None:
    """Why one ticket behaviour cannot be saved, or ``None`` (the behaviour save calls it, #5258).

    *target* is the behaviour's fields (``ctem_ticket_behaviors.TicketBehaviorFields`` or a
    ``Behavior``). The refusal is the 422 ``detail`` as is: ``field`` (the path in the
    behaviour, the dialog draws on it), ``code`` (a fix code the dialog words in the reader's
    language, #2887 UX B1), ``message`` (the English sentence, logs and API clients).

    A ServiceNow behaviour takes only a table the sync maps (``SERVICENOW_TABLES``): the
    state numbers differ per table, so another table would read and write wrong states.
    A declared project (Jira), assignment group (ServiceNow) or fixed repository (GitHub) is
    read with the integration's credential (#2887): one that does not exist or a missing
    create permission refuses the save on ``project`` (``repository``); a credential or
    network failure is logged and never blocks it. A GitHub behaviour in ``finding`` mode
    has no repository to read until a case names one.
    """
    from app.models.integration import Integration

    integration_id = (getattr(target, "integration", "") or "").strip()
    record_type = (getattr(getattr(target, "sync", None), "record_type", "") or "").strip()
    project = (getattr(target, "project", "") or "").strip()
    if not integration_id:
        return None
    try:
        integration = await db.get(Integration, uuid.UUID(integration_id))
    except ValueError:
        return {"field": "integration", "code": "check_integration", "message": "integration: not an integration id"}
    if integration is None:
        return {"field": "integration", "code": "check_integration", "message": f"integration: {INTEGRATION_GONE}"}
    if integration.provider not in TICKETING_PROVIDERS:
        return {
            "field": "integration",
            "code": "check_integration",
            "message": f"integration: {integration.provider} has no ticketing sync yet",
        }
    if integration.provider == "servicenow" and record_type and record_type not in SERVICENOW_TABLES:
        return {
            "field": "sync.record_type",
            "code": "unsupported_record_type",
            "message": (
                f"sync.record_type: the ServiceNow table {record_type!r} has no ticketing sync; "
                f"use one of {', '.join(SERVICENOW_TABLES)}"
            ),
        }
    if integration.provider == "jira":
        priority = await _jira_priority_problem(db, target)
        if priority:
            return priority
        mapped = await _jira_field_problem(db, target)
        if mapped:
            return mapped
    if integration.provider == "github":
        if getattr(target, "repository_mode", "fixed") == "finding":
            return None
        field_name, where = "repository", (getattr(target, "repository", "") or "").strip()
    else:
        field_name, where = "project", project
    if not where:
        return None
    checked = await check_target(db, target)
    if checked.ok is False:
        return {
            "field": field_name,
            "code": checked.fix_code or "fix_ticketing_project",
            "project": where,
            "message": f"{field_name}: {checked.problem}",
        }
    return None


async def check_target(db: AsyncSession, target: Any) -> TargetCheck:
    """Whether a ticket behaviour can take tickets (#2887), for the save and Platform Health.

    ``ok`` ``None``: nothing to judge (no integration, no credential, the system unreachable).
    """
    try:
        adapter = await adapter_for(db, target=target)
        if isinstance(adapter, str):
            return TargetCheck(ok=None, problem=adapter)
        check = getattr(adapter, "check_target", None)
        if check is None:
            return TargetCheck(ok=None)
        return cast(TargetCheck, await check())
    except Exception:
        logger.warning("CTEM ticketing target not checked", exc_info=True)
        return TargetCheck(ok=None)


async def priority_options(adapter: Any, sync: Any) -> dict[str, Any]:
    """The provider, its default priority names and, on Jira, the names the project offers (#3079).

    ``allowed`` is ``None`` when the project's scheme could not be read, with ``allowed_note`` saying so.
    """
    answer: dict[str, Any] = {"provider": adapter.provider}
    if isinstance(adapter, JiraAdapter):
        record_type = getattr(sync, "record_type", "") or "Task"
        answer["defaults"] = dict(DEFAULT_JIRA_PRIORITY)
        answer["record_type"] = record_type
        answer["allowed"] = await adapter.allowed_priorities(record_type)
        if answer["allowed"] is None:
            answer["allowed_note"] = "the project's priority scheme could not be read"
        # #4483: the project's own fields a field_map can set, with the values each offers.
        answer["fields"] = await adapter.field_options(record_type)
        answer["field_map"] = dict(getattr(sync, "field_map", {}) or {})
        answer["assignee"] = getattr(sync, "assignee", "") or ""
    else:
        answer["defaults"] = dict(DEFAULT_SERVICENOW_URGENCY)
    return answer


async def sync_field_options(db: AsyncSession, target: Any, user_query: str = "") -> dict[str, Any]:
    """What the behaviour dialog offers for ``field_map`` and ``assignee`` (#4899, #5258).

    *target* is the behaviour as the dialog holds it (integration, project, sync).
    ``provider`` (``None``: no integration or adapter, ``reason`` says why), and on Jira the
    create-screen ``fields`` (``None``: not read), the assignable ``users`` matching
    *user_query* (``None``: not read) and the stored assignee's display ``assignee_name``.
    ``reason_code`` names the cause the dialog translates and acts on (UX r1 B2 of #4918):
    ``not_connected``, ``not_authorized``, ``no_site``, ``integration_missing``,
    ``unavailable`` (any other adapter refusal) or ``unread`` (Jira answered nothing).
    """
    adapter = await adapter_for(db, target=target)
    if isinstance(adapter, str):
        return {"provider": None, "reason": adapter, "reason_code": _OPTIONS_REASON_CODES.get(adapter, "unavailable")}
    answer: dict[str, Any] = {"provider": adapter.provider}
    if not isinstance(adapter, JiraAdapter):
        return answer
    sync = getattr(target, "sync", None)
    answer["fields"] = await adapter.field_options(getattr(sync, "record_type", "") or "Task")
    answer["users"] = await adapter.assignable_users(user_query)
    assignee = str(getattr(sync, "assignee", "") or "").strip()
    answer["assignee_name"] = None
    if assignee:
        found = await adapter.assignable_users(account_id=assignee)
        answer["assignee_name"] = next((row["name"] for row in found or [] if row["account_id"] == assignee), None)
    if answer["fields"] is None or answer["users"] is None:
        answer["reason_code"] = "unread"
    return answer


#: How long a resolved assignee name is reused before the integration is asked again (#5394).
_ASSIGNEE_NAME_TTL = timedelta(minutes=10)
#: How long a failed or timed-out read is remembered, so one outage costs one timeout, not one per row per request.
_ASSIGNEE_FAILURE_TTL = timedelta(minutes=1)
#: How long one behaviour's Jira user lookup may take before the list answers without its name (#5394).
_ASSIGNEE_LOOKUP_TIMEOUT_S = 5.0
#: ``(integration, project, assignee)`` to ``(name or None, read at, kept for)``.
_assignee_names: dict[tuple[str, str, str], tuple[str | None, datetime, timedelta]] = {}


async def assignee_name(db: AsyncSession, target: Any) -> str | None:
    """The display name of *target*'s default assignee (``sync.assignee``), ``None`` when not resolved (#5394)."""
    return (await assignee_names(db, [target]))[0]


async def assignee_names(db: AsyncSession, targets: list[Any]) -> list[str | None]:
    """The display names of the default assignees of *targets*, in order, ``None`` when not resolved (#5394).

    Each target is a ticket behaviour (``ctem_ticket_behaviors.Behavior`` or its fields). Jira's
    stored value is an accountId, read through the project's assignable users; a GitHub
    assignee is a login, which is the person's name on GitHub. An empty assignee, an
    integration without an adapter, a lookup that fails or times out answer ``None``,
    so the screen says the user is unknown instead of showing the raw id. A found or
    not-found answer is kept :data:`_ASSIGNEE_NAME_TTL`, a failed or timed-out read
    :data:`_ASSIGNEE_FAILURE_TTL`. The session reads run one after the other; the Jira
    lookups (HTTP only) run concurrently, so N slow rows cost one timeout, not N.
    """
    from app.models.integration import Integration

    names: list[str | None] = [None] * len(targets)
    pending: list[tuple[int, tuple[str, str, str], str, JiraAdapter]] = []
    now = datetime.now(UTC)
    for index, target in enumerate(targets):
        sync = getattr(target, "sync", None)
        assignee = str(getattr(sync, "assignee", "") or "").strip()
        integration_id = str(getattr(target, "integration", "") or "").strip()
        if not assignee or not integration_id:
            continue
        key = (integration_id, str(getattr(target, "project", "") or ""), assignee)
        cached = _assignee_names.get(key)
        if cached is not None and now - cached[1] < cached[2]:
            names[index] = cached[0]
            continue
        try:
            integration = await db.get(Integration, uuid.UUID(integration_id))
        except ValueError:
            continue
        if integration is None:
            continue
        if integration.provider == "github":
            # A GitHub assignee is a login: the name people know the account by, no lookup needed.
            names[index] = assignee
            continue
        try:
            # Session read, sequential: the timeout below bounds the HTTP lookup only.
            adapter = await adapter_for(db, target=target)
        except Exception:
            logger.warning("CTEM ticket behaviour assignee %s not resolved", assignee, exc_info=True)
            continue
        if isinstance(adapter, JiraAdapter):
            pending.append((index, key, assignee, adapter))
    if not pending:
        return names

    async def _lookup(assignee: str, adapter: JiraAdapter) -> list[dict[str, str]] | None:
        try:
            return await asyncio.wait_for(adapter.assignable_users(account_id=assignee), _ASSIGNEE_LOOKUP_TIMEOUT_S)
        except Exception:
            logger.warning("CTEM ticket behaviour assignee %s not resolved", assignee, exc_info=True)
            return None

    found_all = await asyncio.gather(*(_lookup(assignee, adapter) for _, _, assignee, adapter in pending))
    for (index, key, assignee, _adapter), found in zip(pending, found_all, strict=True):
        if found is None:
            _assignee_names[key] = (None, now, _ASSIGNEE_FAILURE_TTL)
            continue
        name: str | None = next((row["name"] for row in found if row["account_id"] == assignee), None)
        _assignee_names[key] = (name, now, _ASSIGNEE_NAME_TTL)
        names[index] = name
    return names


async def _jira_priority_problem(db: AsyncSession, target: Any) -> dict[str, str] | None:
    """The first ``priority_map`` value the Jira project does not offer, named with the allowed ones (#2894).

    Only a scheme read from the project refuses a save: a scheme that cannot be
    read (network, credential) is logged and the save goes on.
    """
    sync = getattr(target, "sync", None)
    custom = {k: str(v).strip() for k, v in (getattr(sync, "priority_map", {}) or {}).items() if str(v or "").strip()}
    if not custom:
        return None
    adapter = await adapter_for(db, target=target)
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


async def _jira_field_problem(db: AsyncSession, target: Any) -> dict[str, str] | None:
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
    adapter = await adapter_for(db, target=target)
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
