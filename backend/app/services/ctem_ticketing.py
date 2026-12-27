# SPDX-License-Identifier: Apache-2.0

"""Two-way ticketing sync for CTEM cases (#917): one contract, any case management system.

A CTEM case lives in the organization's own case management system without
leaving XTM One. The system is the one a ticket behaviour declares
(``services/ctem_ticket_behaviors.py``, #5258: one Default and one per team, each an
integration id, a project, and the ticket behaviour and eligibility
:class:`~app.services.organization.profile.TicketingSync`).

- ``services/ctem_ticket_contract.py`` is the contract: the adapter every system implements
  (``find`` by correlation, ``create``, ``update``, ``comment``, ``read_status``) and what
  each one declares (its limits, its priorities, its ticket keys). A system lives in the
  ``ticketing`` module of its provider package; this module names none (#6760).
- A ticket the sync did not create keeps its description, its title, its fields and its
  status (#6448, ``services/ctem_ticket_ownership.py``): it only ever gets comments.
- :func:`ensure_ticket` is idempotent: a case carries one correlation key
  (:func:`correlation_of`), written on the ticket by its adapter. A replayed
  ``ctem_case.opened``, a retried run or a second fleet read finds the ticket again
  instead of creating a second one.
- ``ctem_ticket_contract.map_status`` turns the system's status into a case ticket status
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
import functools
import logging
import re
import time
import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent
from app.services import ctem_case_loop as case_loop
from app.services import ctem_gate_order
from app.services import ctem_ticket_ownership as ownership
from app.services.ctem_ticket_contract import (
    SEVERITY_RANK,
    TITLE_LIMIT,
    OffersFields,
    RemoteTicket,
    TargetCheck,
    TicketDraft,
    TicketingAdapter,
    TicketingError,
    TicketingProvider,
    markdown_to_plain,
    ticketing_provider,
    ticketing_providers,
    unsent_priority_reason,
)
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
_OPTIONS_REASON_CODES = {
    NOT_CONNECTED: "not_connected",
    NO_CREDENTIAL: "not_authorized",
    INTEGRATION_GONE: "integration_missing",
}
#: The settings page a case links to when no ticketing is declared or a sync failed: the CTEM case sync card of
#: CTEM > Cases > Configuration > Response, card Ticket behaviour (#5131, moved from Risk by #5151; #5224), read by
#: every CTEM reader, edited by administrators.
SETTINGS_PATH = "/ctem/cases/configuration/response?card=ticketing_targets"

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


#: The heading of the remediation steps a person approved at the case's Mobilize gate (#4801).
STEPS_HEADING = "### Remediation steps (approved at Mobilize)"
#: #6637: the heading of steps no person approved (:class:`ProposedSteps`).
PROPOSED_STEPS_HEADING = "### Remediation steps"
#: How a plan was cut, without a word, before #6870: its first steps and the first characters of each. Only read, to
#: recognize a plan recorded then (:func:`_as_cut_before`).
FORMER_MAX_STEPS = 30
FORMER_MAX_STEP_CHARS = 1000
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

    A leading bullet or number is dropped (the ticket numbers them again), blanks are left out. Anything else: none.
    #6870: nothing is cut here. :func:`_steps_lines` alone cuts, to what the tracker holds, and the ticket says so.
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
            out.append(text)
    return _as_plan(out, isinstance(raw, ProposedSteps))


def _as_cut_before(steps: Sequence[str]) -> list[str]:
    """*steps* as a record of before #6870 holds them: the first ones, each cut (pure)."""
    return [step[:FORMER_MAX_STEP_CHARS].rstrip() for step in steps[:FORMER_MAX_STEPS]]


def _maybe_cut(steps: Sequence[str]) -> bool:
    """Whether recorded *steps* may be a plan cut before #6870 (pure): as long as that cut left one."""
    return len(steps) == FORMER_MAX_STEPS or any(
        FORMER_MAX_STEP_CHARS - 1 <= len(step) <= FORMER_MAX_STEP_CHARS for step in steps
    )


def _said_plan(said: object, steps: Sequence[str]) -> bool:
    """Whether *said*, the ``comment_plan`` of a record, is the plan *steps*, cut before #6870 or not (pure)."""
    return bool(said) and said in {ownership.body_digest("\n".join(plan)) for plan in (steps, _as_cut_before(steps))}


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


#: The sections of every CTEM ticket body (#5541, #5688), the same on every system.
#: The body is written once in Markdown and rendered by each adapter in what its tracker takes
#: (Markdown, a rich text document, plain text: :func:`ctem_ticket_contract.markdown_to_plain`).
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
#: The footer line naming the correlation (#5688): XTM One finds the ticket again by it (#6871).
REFERENCE_PREFIX = "XTM One reference: "
_TITLE_TOKEN = re.compile(r"[^\w.-]+")


def reference_line(correlation: str) -> str:
    """The footer of a ticket body (#5688): the correlation as inline code."""
    return f"{REFERENCE_PREFIX}`{correlation}`"


def ticket_labels(sync: Any) -> tuple[str, ...]:
    """The labels the sync writes on a ticket (#6871, pure): the ones of the settings, then the one every ticket has."""
    return tuple(dict.fromkeys([*(getattr(sync, "labels", []) or []), ownership.TICKET_LABEL]))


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


def _same_title(one: object, other: object) -> bool:
    """Whether two titles are the same one, a difference of spaces aside (#6695, pure)."""
    return " ".join(str(one or "").split()) == " ".join(str(other or "").split())


def ticket_title(case_title: str, limit: int = TITLE_LIMIT) -> str:
    """The ticket title of a case (#5541): the case title, without a tail that repeats its host (pure).

    ``Close the exposure of kibana.x: kibana.x answers on 80/tcp`` becomes ``Close the exposure of
    kibana.x``: the part after the first ``: `` is dropped when it opens with a word the head already
    holds. The severity is the ticket's priority, never a title prefix. Cut to *limit*, the system's own.
    """
    title = " ".join(str(case_title or "").split())
    head, sep, tail = title.partition(": ")
    if not sep or not head or not tail:
        return title[:limit].rstrip()
    first = _TITLE_TOKEN.sub("", tail.split(" ", 1)[0]).casefold().strip(".-")
    words = {_TITLE_TOKEN.sub("", w).casefold().strip(".-") for w in head.split()}
    return (head if len(first) >= 3 and first in words else title)[:limit].rstrip()


def priority_not_sent(adapter: Any, draft: TicketDraft) -> str:
    """Why the ticket *adapter* just created from *draft* went without a priority (#5645), ``""`` when one went.

    The adapter's own reason when it resolves the priority against the target's scheme (its
    ``priority_unsent``); else the draft's (:func:`unsent_priority_reason`). A system whose tickets
    carry no priority (``TicketingProvider.has_priority``) answers ``""``.
    """
    if not ticketing_provider(getattr(adapter, "provider", "")).has_priority:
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


def _facts_digest(values: Iterable[object]) -> str:
    """The digest of the case values a description says (pure, #6865), never of the sentences that say them."""
    return ownership.body_digest("\n".join(f"{n}:{value or ''}" for n, value in enumerate(values)))


def draft_of(
    case: CtemCase,
    sync: Any,
    *,
    base_url: str = "",
    provider: str,
    preconditions: Sequence[str] = (),
    assets: tuple[Sequence[str], int] | None = None,
    steps: Sequence[str] = (),
    now: datetime | None = None,
    shown_priority: str = "",
    steps_room: int | None = None,
    reserved: int = 0,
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
    *reserved* (#6870) is the room kept for what is added to the description afterwards (:func:`targeted_draft`).
    """
    link = case_url(base_url, case.id)
    severity, basis = ticket_severity(case.severity, shown_priority)
    custom = dict(getattr(sync, "priority_map", {}) or {})
    system = ticketing_provider(provider)
    priority = custom.get(severity) or system.default_priorities.get(severity, "")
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
        limit = system.description_limit
        room = limit - len("\n".join(lines)) - 2 - reserved
        block = _steps_lines(steps, room if steps_room is None else min(room, steps_room))
        elsewhere = PROPOSED_STEPS_ON_CASE_LINE if proposed else STEPS_ON_CASE_LINE
        lines[steps_at:steps_at] = [*(block or [elsewhere]), ""]
    labels = ticket_labels(sync)
    fields: tuple[tuple[str, str], ...] = ()
    assignee = ""
    if system.takes_mapped_fields:
        field_map = dict(getattr(sync, "field_map", {}) or {})
        fields = tuple(
            (field_id, str(values[severity]))
            for field_id, values in sorted(field_map.items())
            if severity and str((values or {}).get(severity) or "").strip()
        )
        assignee = str(getattr(sync, "assignee", "") or "").strip()
    values = [severity, basis, due_line and f"{case.sla_due_at:%Y-%m-%d}", breached, case.title, case.remediation_kind]
    values += [case.fixed_version, *preconditions, *(assets[0] if assets else ()), assets[1] if assets else 0]
    return TicketDraft(
        facts=_facts_digest(values),
        title=ticket_title(case.title, system.title_limit),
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


#: #6870: what a shared description says when it has no room for the section of every case. Each case keeps its link.
SECTIONS_CUT_LINE = "The sections left out are on the page of each case."


def _shared_body(opening: str, cases: Sequence[tuple[str, str]], sections: Sequence[Sequence[str]], room: int) -> str:
    """The sections of a shared description in *room* characters (pure, #6870).

    Every case of *cases* (its title, its link) has its heading, then as many whole *sections* as fit. With no room for
    the headings alone, the titles are cut and the links stay.
    """

    def _body(kept: int, width: int | None = None) -> str:
        lines = [opening]
        for at, ((title, link), section) in enumerate(zip(cases, sections, strict=True)):
            shown = title if width is None or len(title) <= width else title[:width].rstrip() + "..."
            lines += [SHARED_SECTION_PREFIX + md_link(shown, link), *(section if at < kept else [""])]
        return "\n".join(lines if kept == len(sections) else [*lines, SECTIONS_CUT_LINE])

    shapes = [*((kept, None) for kept in range(len(sections), -1, -1)), *((0, width) for width in (100, 60, 30))]
    bodies = (_body(kept, width) for kept, width in shapes)
    return next((body for body in bodies if len(body) <= room), _body(0, 10))


def shared_draft(
    cases: Sequence[CtemCase],
    sync: Any,
    *,
    correlation: str,
    base_url: str = "",
    provider: str,
    now: datetime | None = None,
    plans: Mapping[Any, Sequence[str]] | None = None,
    shown: Mapping[Any, str] | None = None,
) -> TicketDraft:
    """The one rendering of a ticket followed by several open *cases* (#5937), whichever case syncs it (pure).

    The summary is :func:`shared_title`; the body opens with a line saying the ticket covers several
    cases, then one section per case in a stable order (its title linked to its own page, its own
    Why / Steps / Done when / Links and its own reference), then the ticket's correlation as the footer.
    Priority, due date, labels and fields are those of the most severe case. *plans* (#6448) are the approved
    steps of each case by its id, listed in its own section, the room the description limit leaves shared between
    them. Preconditions and asset lists stay on
    each case's page. *shown* (#6865) are the shown priorities of the cases with no severity, by case id.
    #6870: past the description limit whole sections go, the last ones first, never their heading, which links the
    case, and :data:`SECTIONS_CUT_LINE` says so.
    """
    now = now or datetime.now(UTC)
    system = ticketing_provider(provider)
    ordered = ordered_cases(cases)
    drafts = [
        draft_of(
            c, sync, base_url=base_url, provider=provider, now=now, shown_priority=str((shown or {}).get(c.id) or "")
        )
        for c in ordered
    ]
    planned = [c.id for c in ordered if (plans or {}).get(c.id)]
    if plans and planned:
        bare = sum(
            len(d.description) + len(c.title or "") + len(d.link) + 40 for c, d in zip(ordered, drafts, strict=True)
        )
        limit = system.description_limit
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
                shown_priority=str((shown or {}).get(c.id) or ""),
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
    titles = [" ".join(str(case.title or "").split()) or "CTEM case" for case in ordered]
    body = _shared_body(
        "\n".join(lines),
        [(title, draft.link) for title, draft in zip(titles, drafts, strict=True)],
        [["", *_demoted(draft.description), ""] for draft in drafts],
        system.description_limit - len("\n".join(footer)) - 2,
    )
    return replace(
        drafts[lead],
        title=shared_title(ordered, system.title_limit),
        description=body + "\n\n" + "\n".join(footer),
        correlation=correlation,
        facts=_facts_digest(d.facts for d in drafts),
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


async def _written_body(adapter: Any, key: str) -> dict[str, Any]:
    """What a sync record keeps of the description just written on *key*, read back as the tracker stored it (#6448).

    Its digest (``""`` when it cannot be read: a later rewrite then compares the text itself) and the one of each
    part that follows the case (#6865, :func:`ctem_ticket_ownership.part_digests`).
    """
    text = await _read_back(adapter, key)
    if text is None:
        return {"body_digest": "", "parts_written": None}
    return {"body_digest": ownership.body_digest(text), "parts_written": ownership.part_digests(text)}


async def _read_back(adapter: Any, key: str) -> str | None:
    """The description of *key* right after a write, ``None`` when it cannot be read: the write itself went well."""
    read = getattr(adapter, "read_body", None)
    if read is None:
        return None
    try:
        return str((await read(key)).text or "")
    except TicketingError as exc:
        logger.info("CTEM ticket %s: the description written was not read back: %s", key, exc)
        return None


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


async def _keep_reason(
    adapter: Any,
    key: str,
    current: ownership.RemoteBody,
    draft: TicketDraft,
    records: Sequence[Mapping[str, Any]],
    *,
    replaced: Sequence[str] = (),
    earlier: Sequence[Mapping[str, Any]] = (),
    case_ids: Collection[str] = (),
    plans: Sequence[Sequence[str]] = (),
) -> str:
    """Why the description *current* of a ticket the sync created must stay, ``""`` when *draft* may replace it (#6448).

    *records* are the ticket's sync records, *replaced* the lines the sync is known to have written before. #6692:
    *earlier* are the records of the cases that left (a text still as the sync wrote it for one of them is the
    sync's), *case_ids* the cases whose section headings are. *plans* (#6865) are the recorded steps of each case.
    """
    new = f"{draft.description}\n{markdown_to_plain(draft.description)}"
    digests = [str(r.get("body_digest") or "") for r in records]
    reason = ownership.keep_reason(current, new, digests=digests, replaced=replaced, case_ids=case_ids)
    if reason and ownership.body_digest(current.text) in {r.get("body_digest") for r in earlier}:
        return ""
    if any(digests):
        return reason
    # No digest: the case may have changed since, so its title and its assets are left out of the comparison (#6608).
    aside = replace(current, text=ownership.without_case_facts(current.text))
    if reason and ownership.keep_reason(aside, new, digests=(), replaced=replaced, case_ids=case_ids):
        return reason
    # #6865: a value corrected on a line the sync writes, or a step taken out, drops no line: the text is the sync's
    # own only when it also asks for the same fix and the same version, and holds every recorded step.
    same_asks = ownership.same_instructions(current.text, draft.description, replaced=replaced) and all(
        ownership.holds_steps(current.text, plan) for plan in plans
    )
    if same_asks and not reason:
        return ""
    untouched = getattr(adapter, "body_untouched", None)
    if untouched is not None and await untouched(key):
        return ""
    # #6865: that history counts the sync's own rewrites too, so a text it wrote again is told by the text itself:
    # what was left out of the comparison must hold only what the sync writes there.
    if same_asks and ownership.own_text(current.text, new):
        return ""
    return reason or ownership.KEPT_DIFFERS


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
    plans: Sequence[Sequence[str]] = (),
) -> tuple[str, dict[str, Any]]:
    """Write *draft*'s description on a ticket the sync created, unless a person's words would be lost (#6448).

    Answers why the description was kept (:func:`_keep_reason`, ``""`` when written) and what the record keeps of
    what was written. *with_fields* writes the title and the fields the sync may write too, first: a description is
    the last write, so a refusal never leaves one nobody kept the digest of.
    """
    read = getattr(adapter, "read_body", None)
    if read is None:
        return ownership.KEPT_UNREAD, {}
    current = await read(key)
    draft = _with_shown_severity(draft, current.text or "")
    reason = await _keep_reason(
        adapter,
        key,
        current,
        draft,
        records,
        replaced=replaced,
        earlier=earlier,
        case_ids=case_ids,
        plans=plans,
    )
    if reason:
        return reason, {}
    stored: dict[str, Any] = {}
    if with_fields:
        fields = await _own_fields(adapter, key, draft, records)
        stored = fields.recorded(await adapter.update(key, fields.draft, status=None))
    await adapter.rewrite_body(key, draft)
    return "", {**stored, **await _written_body(adapter, key)}


async def _say_kept(
    adapter: Any, key: str, reason: str, cases: Sequence[CtemCase], steps: Sequence[str] = (), *, base_url: str = ""
) -> None:
    """The comment that says the description of a ticket is left as it is, with the *steps* it was not given (#6448).

    #6608: none when the plan did not change. Listing it again would bring back a step replaced since on the ticket.
    """
    names = "; ".join(case_reference(c, base_url) for c in ordered_cases(cases)[:SHARED_LIMIT])
    lead = "Its plan is on" if steps else "It follows"
    text = f"XTM One left the description of this ticket as it is: {reason}. {lead} {names}."
    limit = ticketing_provider(getattr(adapter, "provider", "")).comment_limit
    block = _steps_lines(steps, limit - len(text) - 2)
    await adapter.comment(key, "\n".join([text, "", *block]) if block else text)


async def _plan_of(db: AsyncSession, case: CtemCase, ticket: dict[str, Any]) -> list[str]:
    """The approved steps *ticket* carries for *case*: the recorded ones (#6005), whole (#6870), else the decision's."""
    recorded = recorded_plan(ticket)
    return await _whole_plan(db, case, recorded) if recorded is not None else await approved_steps(db, case.id)


async def _whole_plan(db: AsyncSession, case: CtemCase, steps: list[str]) -> list[str]:
    """Recorded *steps*, whole again when they are the approved plan as it was cut before #6870, else as they are."""
    if isinstance(steps, ProposedSteps) or not _maybe_cut(steps):
        return steps
    approved = await approved_steps(db, case.id)
    return approved if _as_cut_before(approved) == steps else steps


async def _unapproved_on(db: AsyncSession, case: CtemCase, ticket: dict[str, Any]) -> list[str]:
    """The steps *ticket* may list from a Mobilize answer that approved nothing (#6637), else empty.

    Only on a ticket whose steps were never recorded: it was then written from the decision, whatever its answer.
    """
    return [] if recorded_plan(ticket) is not None else await unapproved_steps(db, case.id)


#: The keys a sync record gets when the ticket is written, or its text compared, for its case.
_LOOKED_AT = ("body_format", "body_digest", "body_kept", "plan_steps", "shared_signature")


def _looked_at(ticket: Mapping[str, Any]) -> bool:
    """Whether *ticket* was written, or its text compared, for the case of this record (pure)."""
    return any((ticket.get("sync") or {}).get(key) for key in _LOOKED_AT)


def _with_state(record: dict[str, Any], before: Mapping[str, Any]) -> dict[str, Any]:
    """*record* with the state its description gives it (pure, #6865); a read that had failed *before* keeps its own."""
    if _read_well(before):
        record["state"] = "out_of_date" if record.get("description_outdated") else "in_sync"
    return record


def _describes(draft: TicketDraft) -> dict[str, Any]:
    """What a sync record keeps once its description says the case values of *draft*, and all of them (pure, #6865)."""
    return {"rendered": draft.facts, "description_outdated": None, "whole_check": WHOLE_CHECK}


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
    provider = getattr(adapter, "provider", "")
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
    held = [recorded_plan(entry) or [] for _member, entry in group]
    # #6870: the ticket lists a plan cut before as it was cut.
    replaced += [step for steps in held for step in steps]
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
            shown={member.id: await _shown_priority(db, member) for member, _entry in group},
        )
    else:
        # The case's own body, built with the inputs of the regular rewrite and of ticket creation
        # (preconditions, approved steps, affected assets): it is stamped, so it is never restored later.
        draft = _on_correlation(
            await own_draft(
                db, case, sync, base_url=base_url, provider=provider, now=now, steps=plans[case.id], record=record
            ),
            correlation,
        )
    records = [entry.get("sync") or {} for _member, entry in group]
    kept, stored = await _replace_body(
        adapter,
        key,
        draft,
        records,
        replaced=replaced,
        with_fields=True,
        earlier=[entry.get("sync") or {} for _member, entry in gone],
        case_ids=[str(member.id) for member, _entry in [*group, *gone]],
        # The plan of a case new on the ticket is not on it yet.
        plans=[p for (_m, entry), p in zip(group, held, strict=True) if _looked_at(entry)],
    )
    if shared:
        await _add_labels(adapter, key, draft.labels)
    if not kept:
        _stamp_group(
            db,
            group,
            now,
            {"body_format": BODY_FORMAT, "body_kept": "", **stored, **_describes(draft)},
            plans=plans,
        )
        _stamp_title(_followers(case, ticket, others), draft.title)
    fresh = [m.id for m, entry in group if not _looked_at(entry)]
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
            sync=_with_state({**previous, **body, **steps, "shared_signature": signature}, previous),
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

    The labels written before #6871 for those cases alone are removed, in both forms (:func:`own_references`). When
    the ticket's reference is one of theirs, it moves to the oldest case of the *group*, on the ticket and on every
    record together. A refusal moves nothing.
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


async def _add_labels(adapter: Any, key: str, labels: Sequence[str]) -> str:
    """Add *labels* to the ticket *key*, never removing one (#5937, #6871); why they are not written, else ``""``."""
    add_labels = getattr(adapter, "add_labels", None)
    if add_labels is None:
        return ""
    try:
        await add_labels(key, list(labels))
    except TicketingError as exc:
        logger.warning("CTEM ticket %s labels not written: %s", key, exc)
        return str(exc)
    return ""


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


#: #6871: how long before a recorded creation its ticket is looked for: a tracker reads a date in its own time zone.
ATTEMPT_MARGIN = timedelta(days=1)
#: #6871: how far the clock of a tracker may be behind the platform's.
ATTEMPT_SKEW = timedelta(minutes=2)


def is_creation_under_way(ticket: object) -> bool:
    """Whether a ticket entry is a first creation sent and not answered yet (#6871): no ticket and no failure to show."""
    return is_pending_creation(ticket) and not cast(dict[str, Any], ticket)["sync"].get("error")


def _record_creation(
    case: CtemCase,
    adapter: Any,
    correlation: str,
    exc: TicketingError | None,
    *,
    integration: str,
    now: datetime,
    preconditions: Sequence[str] = (),
    steps: Sequence[str] = (),
    target: str = "",
    pinned: bool = False,
    replaces: str = "",
    stands: Sequence[str] = (),
    attempted_at: str = "",
) -> None:
    """Keep a creation that failed after the Mobilize decision on the case, as a pending entry (#2888).

    #6871: the same entry is written before the ticketing system is called, with no *exc*: it keeps the error of an
    earlier failure, if any. *attempted_at* is when the first creation nobody knows the outcome of was sent: the ticket
    may exist, so the next pass looks for it, once the retry delay ran out, before it creates another.

    One entry per case, replaced at each failure: no key (nothing was created),
    ``sync.state`` ``error`` with the error, the typed fix and its code, the
    attempts and when the scheduled pass retries. Written directly, never through
    ``record_ticket``: it raises no ``ticket`` event, so it neither moves the case
    nor counts in the daily cap. The *preconditions* and approved *steps* the
    creation carried are kept on the entry, so the retry opens the same ticket (#4801).
    The caller commits.
    """
    previous = pending_creation(case, target)
    before = (previous or {}).get("sync") or {}
    attempts = int(before.get("attempts") or 0) + (exc is not None)
    replaces = replaces or str(before.get("replaces") or "")
    if exc is not None:
        failed = {"error": str(exc)[:500], "fix": exc.fix, "fix_code": exc.fix_code}
    else:
        failed = {k: before[k] for k in ("error", "fix", "fix_code") if before.get(k)}
    entry = {
        "integration": (integration or "").strip()[:80],
        "key": "",
        "url": None,
        "status": "open",
        "at": (previous or {}).get("at") or now.isoformat(),
        "sync": _sync_record(
            "error" if failed else "creating",
            now,
            adapter,
            correlation,
            pending_create=True,
            **failed,
            attempts=attempts,
            next_retry_at=(now + retry_delay(attempts if exc is not None else attempts + 1)).isoformat(),
            **({"attempted_at": attempted_at} if attempted_at else {}),
            preconditions=[str(p) for p in preconditions if str(p).strip()],
            steps=clean_steps(steps),
            **({"steps_proposed": True} if isinstance(steps, ProposedSteps) else {}),
            **_target_extra(target),
            **({"pinned": True} if pinned else {}),
            **({"replaces": replaces} if replaces else {}),
            **({"stands_for": list(stands)} if stands else {}),
        ),
    }
    kept = [dict(t) for t in (case.tickets or []) if not (is_pending_creation(t) and _of_target(t, target))]
    case.tickets = [*kept, entry][-20:]


def _drop_pending_creation(case: CtemCase, target: str = "") -> None:
    """Remove the pending creation entry of *case* once its ticket exists or the case closed (#2888)."""
    if pending_creation(case, target) is not None:
        case.tickets = [dict(t) for t in (case.tickets or []) if not (is_pending_creation(t) and _of_target(t, target))]


def _room_of(target: str, asset_lines: Sequence[str]) -> int:
    """The characters :func:`targeted_draft` adds to a description, its *target* in the reference included (#6870)."""
    return (len(target) + 1 + (len("\n".join(asset_lines)) + 2 if asset_lines else 0)) if target else 0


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
    facts = _facts_digest([draft.facts, *ownership.case_facts("\n".join(asset_lines))]) if asset_lines else draft.facts
    return replace(draft, correlation=correlation, description="\n".join(lines), facts=facts)


def _csv_comment(head: str, csv_text: str, limit: int, current: str) -> str:
    """The asset CSV as one comment of at most *limit* characters (pure, #6870).

    Cut at the end of a row; the comment then says how many assets it leaves out and where they are (*current*).
    """
    from app.services.ctem_ticketing_targets import first_rows

    def _said(missing: int) -> str:
        return f"{missing} more asset{'s' if missing != 1 else ''} did not fit in this comment: they are {current}."

    fences = len("\n```\n```")
    rows, missing = first_rows(csv_text, limit - len(head) - fences)
    if not missing:
        return f"{head}\n```\n{rows}```"
    rows, missing = first_rows(csv_text, limit - len(head) - fences - len(_said(csv_text.count("\n") + 1)) - 2)
    return f"{head}\n```\n{rows}```\n\n{_said(missing)}"


async def attach_assets(adapter: Any, key: str, csv_text: str, *, now: datetime, link: str = "") -> None:
    """Attach the asset CSV of a long list to a new ticket (#5153); a provider without attachments gets a comment.

    Never fails the creation: the ticket exists and its body says how many assets the case lists. #6865: the list is
    dated, since the assets of a case change and this copy does not; the current one is on the case (*link*).
    """
    attach = getattr(adapter, "attach", None)
    day = now.date().isoformat()
    try:
        if attach is not None:
            await attach(key, f"affected-assets-{day}.csv", csv_text)
        else:
            current = md_link("on the case", link)
            head = f"Affected assets on {day} (CSV), when this ticket was opened. The current list is {current}."
            limit = ticketing_provider(getattr(adapter, "provider", "")).comment_limit
            await adapter.comment(key, _csv_comment(head, csv_text, limit, current))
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
#: #6865: ``rendered`` is the digest of the case values the description says, ``description_outdated`` why it no longer
#: says them (:func:`follow_description`), ``policy_waived`` a ticket a person opened with every asset of the case.
#: ``parts_written`` are the digests of the parts of the description that follow the case, as the sync last wrote
#: them; ``fields_written`` the value it last wrote on each field, ``fields_asked`` what the case asked of them then.
#: ``whole_check``: :data:`WHOLE_CHECK`.
#: #6983: ``stands_for`` are the behaviours whose devices the ticket carries, its own first (:func:`stands_for`).
#: #6871: ``reopen_asked_at`` is when the new ticket of a reopened case was asked, until it is known (:func:`_open_again`).
#: ``labels_*``: where the removal of the labels per case stands (``ctem/ticketing/label_cleanup.py``).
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
    "rendered",
    "whole_check",
    "policy_waived",
    "parts_written",
    "fields_written",
    "fields_asked",
)
_PIN_KEYS = (
    "pinned",
    "moved_from",
    "stands_for",
    "shared_signature",
    "undelivered_steps",
    "undelivered_proposed",
    "title_refused",
    "title_noted",
    "description_outdated",
    "reopen_asked_at",
    "labels_checked",
    "labels_going",
    "labels_tries",
    "labels_refusals",
    "labels_retry_at",
    *_ORIGIN_KEYS,
)


def _state_after_read(ticket: dict[str, Any], status: str) -> dict[str, Any]:
    """The sync state a successful read gives *ticket*: ``in_sync``, unless approved steps are still owed (#6448).

    A plan the ticketing system refused stays an ``error`` on an open ticket, with its reason, until it is
    handed over (:func:`deliver_steps`): the case never reads fully in sync without it. #6695: nor does it with a
    title the system refused (``title_refused``), until the title is written (:func:`follow_title`). #6865: a
    description that no longer says what the case says is ``out_of_date``, with its reason in
    ``description_outdated`` and neither ``error`` nor ``read_overdue``: the read itself went well.
    """
    sync = ticket.get("sync") or {}
    if status not in ("open", "in_progress"):
        return {"state": "in_sync"}
    owed = sync if sync.get("undelivered_steps") else sync.get("title_refused")
    if owed:
        return {"state": "error", **{k: owed[k] for k in ("error", "fix", "fix_code") if owed.get(k)}}
    return {"state": "out_of_date" if sync.get("description_outdated") else "in_sync"}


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
    """Whether two keys name one ticket (#6564): the same text, a repository's ``owner/name`` read in any letter case."""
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
    """The ``owner/name`` an issue key of a repository (``owner/name#N``) names, ``""`` for any other key."""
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
RELINK_REFUSALS = (
    "key_unreadable",
    "already_linked",
    "no_ticket_to_replace",
    "case_not_open",
    "not_connected",
    "assets_unread",
)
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


async def _find_ticket(
    case: CtemCase, adapter: TicketingAdapter, reference: str, *, waiting: Mapping[str, Any], target: str
) -> tuple[RemoteTicket | None, bool]:
    """The ticket *case* already has on the tracker (#6871), and whether an earlier call of the sync opened it.

    Every ticket carrying the *reference* is read. A ticket can be older than the case that joined it, so the search has
    no start date, unless *waiting* records a creation nobody knows the outcome of: its ticket is not older than that
    call, and carries the reference recorded then. That call is what proves who opened it: a ticket created since, whose
    own text names the reference.
    """
    attempted = _when(waiting.get("attempted_at"))
    references = [reference]
    if attempted is not None and waiting.get("correlation"):
        references = list(dict.fromkeys([reference, str(waiting["correlation"])]))
    entries = [t for t in case.tickets or [] if isinstance(t, dict)]
    # #4935: a ticket detached from the case (closed by its owner, or by a person) is never taken back.
    # #6692: nor is the one another behaviour holds: both name the case.
    left = {
        str(t.get("key") or "")
        for t in entries
        if is_detached(t) or bool(target and t.get("sync") and not is_retired(t))
    }
    retired = {str(t.get("key") or "") for t in entries if is_retired(t)}
    since = attempted - ATTEMPT_MARGIN if attempted is not None else None
    found = [r for r in await adapter.find_all(references, since=since) if r.key not in left]

    def _ours(remote: RemoteTicket) -> bool:
        made = _when(remote.created_at)
        return attempted is not None and remote.referenced and made is not None and made >= attempted - ATTEMPT_SKEW

    def _rank(remote: RemoteTicket) -> tuple[bool, bool, bool, datetime]:
        made = _when(remote.created_at) or datetime.min.replace(tzinfo=UTC)
        return _ours(remote), remote.key not in retired, remote.status in ("open", "in_progress"), made

    chosen = max(found, key=_rank, default=None)
    return chosen, chosen is not None and _ours(chosen)


async def _known_of(db: AsyncSession, case: CtemCase, provider: str, integration: str, key: str) -> dict[str, Any]:
    """What the records say of the ticket *key* a case is about to follow (#6871), its origin first.

    The case's own earlier record (:func:`_earlier_record`), else the record of another case that follows it. With
    neither it is a person's ticket: its marks prove nothing, anyone can type them. The origin is left out, for the
    ticket itself to say (:func:`ticket_origin`), when the record of the other case is older than the origin, and on a
    system whose reference people do not write.
    """
    known = _earlier_record(case, key)
    if ownership.origin_of({"sync": known}):
        return known
    others = await linked_cases(db, case, {"integration": integration, "key": key})
    origin = ownership.shared_origin(
        entry for c in others if (entry := _linked_ticket(c, integration, key)) is not None
    )
    if not origin and not others and not ticketing_provider(provider).private_reference:
        origin = ownership.LINKED
    return {**known, **({"origin": origin} if origin else {})}


async def _create_and_relock(
    db: AsyncSession, case: CtemCase, adapter: TicketingAdapter, draft: TicketDraft
) -> RemoteTicket:
    """Open the ticket of a creation just committed, then read *case* again, locked (#6871).

    That commit gave the row lock back: what another write left on the case while the ticketing system answered is
    read before the answer, a ticket or a refusal, is written on it.
    """
    try:
        remote = await adapter.create(draft)
    except TicketingError:
        await case_loop.locked_case(db, case.id)
        raise
    await case_loop.locked_case(db, case.id)
    return remote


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
    stands: Sequence[str] = (),
) -> SyncOutcome:
    """Give *case* its ticket, once: the managed ticket, else one found by its reference, else a new one.

    #6871: the creation is recorded on the case and COMMITTED before the ticketing system is called, so a ticket whose
    answer is lost is found again, never opened twice. The caller holds no savepoint and no lock it still needs, the
    case's own aside: it is taken again once the system answered (:func:`_create_and_relock`).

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
    *stands* (#6983) are the behaviours the ticket it replaces stood for, kept the same way (:func:`stands_for`).
    """
    now = now or datetime.now(UTC)
    outcome = SyncOutcome()
    waiting = (pending_creation(case, target) or {}).get("sync") or {}
    pinned = pinned or bool(waiting.get("pinned"))
    stands = list(dict.fromkeys([target or PROFILE_TICKET_TARGET, *(stands or waiting.get("stands_for") or ())]))
    if target:
        if managed_ticket(case, target) is not None:
            outcome.notes.append("already linked")
            return outcome
    elif managed_ticket(case) is not None or adopt_recorded_ticket(case, adapter, integration=integration, now=now):
        outcome.notes.append("already linked")
        return outcome
    unanswered = str(waiting.get("attempted_at") or "")
    if unanswered and not retry_due({"sync": waiting}, now):
        outcome.error = (
            "a ticket was asked and the answer never came: it is looked for again after "
            f"{waiting.get('next_retry_at')}, before another one is opened"
        )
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
        reserved=_room_of(target, asset_lines),
    )
    if target:
        draft = targeted_draft(case, draft, target=target, asset_lines=asset_lines)
    record = functools.partial(
        _record_creation,
        case,
        adapter,
        draft.correlation,
        integration=integration,
        now=now,
        preconditions=preconditions,
        steps=steps,
        target=target,
        pinned=pinned,
        replaces=replaces,
        stands=stands,
    )
    sent = False
    try:
        remote, ours = await _find_ticket(case, adapter, draft.correlation, waiting=waiting, target=target)
        if remote is None:
            unanswered = unanswered or now.isoformat()
            record(None, attempted_at=unanswered)
            await db.commit()
            sent = True
            remote = await _create_and_relock(db, case, adapter, draft)
            outcome.created = True
    except TicketingError as exc:
        outcome.error = str(exc)
        logger.warning("CTEM ticket for case %s not created: %s", case.id, exc)
        # A refusal of the creation leaves nothing to look for. A search that failed asked for no ticket: what is still
        # unanswered is the creation before it, if any.
        record(exc, attempted_at="" if sent and exc.refused else unanswered)
        return outcome
    _drop_pending_creation(case, target)
    # #6448: a ticket this call opened is the sync's own; one found by its label keeps what the case knew of it,
    # else its origin is read from the ticket before the first write.
    known = (
        {
            "origin": ownership.CREATED,
            # #5688: a ticket this call wrote is in the current format; one found by correlation is rewritten once.
            "body_format": BODY_FORMAT,
            **await _written_body(adapter, remote.key),
            **await _fields_opened(adapter, draft, remote),
            "title_written": draft.title,
            **_describes(draft),
            # #6865: a person's ticket lists every asset of the case, and still does when it follows the case.
            "policy_waived": (policy is None and ctem_case_versions.policy_active(sync)) or None,
            # #6005: the steps it was written with, read back by every later body rewrite.
            **_plan_record(steps),
        }
        if outcome.created
        # #6871: the ticket of a creation whose answer was lost. Its text is the one that call wrote, or a person's
        # since: nothing says which, so no digest claims it.
        else {"origin": ownership.CREATED, "body_format": BODY_FORMAT, **_plan_record(steps)}
        if ours
        else await _known_of(db, case, adapter.provider, integration, remote.key)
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
            stands_for=stands,
        ),
    )
    if (outcome.created or ours) and attachment:
        await attach_assets(adapter, remote.key, attachment, now=now, link=draft.link)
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
        system = ticketing_provider(getattr(adapter, "provider", "")).name
        _mark(
            db,
            case,
            ticket,
            adapter,
            "error",
            now,
            error=error,
            fix=f"fix the {system} field {names} in the ticketing sync settings",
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


async def _open_again(
    db: AsyncSession,
    case: CtemCase,
    ticket: dict[str, Any],
    adapter: TicketingAdapter,
    draft: TicketDraft,
    now: datetime,
) -> RemoteTicket:
    """The new ticket of a case reopened with ``on_reopen: linked``, opened once (#6871).

    As in :func:`ensure_ticket`, the creation is recorded on the ticket it follows and committed before the ticketing
    system is called. With no answer, the ticket is looked for after the retry delay before another one is opened.
    """
    target = ticket_target(ticket)
    asked = str((ticket.get("sync") or {}).get("reopen_asked_at") or "")
    sent_at = _when(asked)
    if sent_at is not None:
        if now < sent_at + retry_delay(1):
            raise TicketingError(
                "a new ticket was asked and the answer never came: it is looked for before another one is opened",
                fix="wait for the next pass",
                fix_code="check_integration",
            )
        found, ours = await _find_ticket(
            case, adapter, draft.correlation, waiting={"attempted_at": asked}, target=target
        )
        if found is not None and ours:
            return found
    _stamp_sync(case, ticket, reopen_asked_at=asked or now.isoformat())
    await db.commit()
    try:
        return await _create_and_relock(db, case, adapter, draft)
    except TicketingError as exc:
        if exc.refused:
            _stamp_sync(case, managed_ticket(case, target) or ticket, reopen_asked_at="")
        raise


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
            plan = await _whole_plan(db, case, recorded_plan(ticket) or [])
            fresh = draft_of(case, sync, base_url=base_url, provider=adapter.provider, now=now, steps=plan)
            # #6871: the ticket is found again by the reference it carries: the one of its own behaviour.
            if behaviour := ticket_target(ticket):
                fresh = targeted_draft(case, fresh, target=behaviour)
            linked = await _open_again(db, case, ticket, adapter, fresh, now)
            ticket = managed_ticket(case, target) or ticket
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
                    fresh.correlation,
                    external_status=linked.external_status,
                    priority=linked.priority,
                    **_target_extra(ticket_target(ticket)),
                    # #6448: the new ticket is the sync's own, whoever wrote the one it follows.
                    **{k: v for k, v in _pin_extra(ticket).items() if k in ("pinned", "moved_from", "stands_for")},
                    origin=ownership.CREATED,
                    body_format=BODY_FORMAT,
                    **await _written_body(adapter, linked.key),
                    **await _fields_opened(adapter, fresh, linked),
                    title_written=fresh.title,
                    **_plan_record(plan),
                ),
            )
            _stamp_sync(
                case,
                next((t for t in case.tickets or [] if isinstance(t, dict) and t.get("key") == ticket["key"]), ticket),
                reopen_asked_at="",
            )
            await _note_refused_fields(db, case, adapter, linked, now, comment=True)
            outcome.created = True
            return outcome
        # #5871: a ticket shared with a sibling case may already be open again; only the push that reopens it comments.
        moved = reopen and (await adapter.read_status(str(ticket["key"]))).status != "open"
        # #6865: a priority, a due date or a mapped field a person set stays, on a closure too.
        records = [entry.get("sync") or {} for _member, entry in _followers(case, ticket, others)]
        fields = await _own_fields(adapter, str(ticket["key"]), draft, records)
        remote = await adapter.update(str(ticket["key"]), fields.draft, status="open" if reopen else wanted)
        if moved:
            # #4935: every automatic reopen says on the ticket which case and why.
            try:
                await adapter.comment(str(ticket["key"]), reopen_comment(case, base_url=base_url, others=others))
            except TicketingError as exc:
                logger.warning("CTEM ticket %s reopened without its comment: %s", ticket.get("key"), exc)
    except TicketingError as exc:
        ticket = managed_ticket(case, target) or ticket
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
            **{**_with_title(_pin_extra(ticket), draft.title), **fields.recorded(remote)},
        ),
    )
    _stamp_title(_followers(case, ticket, others)[1:], draft.title)
    if others and fields.recorded(remote):
        _stamp_record(_followers(case, ticket, others)[1:], **fields.recorded(remote))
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
        r.get("body_kept") and r.get("comment_plan") and not _said_plan(r["comment_plan"], steps) for r, steps in plans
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
    provider: str,
    now: datetime | None = None,
    with_assets: bool = True,
    steps: Sequence[str] | None = None,
    record: Mapping[str, Any] | None = None,
    target: str = "",
    asset_lines: Sequence[str] = (),
) -> TicketDraft:
    """The body *case* alone carries on its ticket: :func:`draft_of` with its preconditions, approved steps and assets.

    The same inputs as ticket creation, used by :func:`rewrite_body_once` and by :func:`render_shared`
    when a ticket rendered shared is left with *case* alone (#5937), so neither drops the "Before
    applying" line, the steps approved at the Mobilize gate or the affected-assets list. *steps*
    (#6005) are the ones the ticket was written with (:func:`recorded_plan`); ``None`` reads the
    decision's. #6865: the eligibility policy (#4904) leaves the same assets off as at creation, unless the ticket's
    *record* says a person opened it with all of them, or the policy would leave none, which only a person can open.
    #6870: the steps leave room for what :func:`targeted_draft` adds next for *target* and its *asset_lines*.
    """
    from app.services import ctem_case_versions

    assets = None
    if with_assets:
        scope = None
        if ctem_case_versions.policy_active(sync) and not (record or {}).get("policy_waived"):
            scope = await ctem_case_versions.ticket_scope(db, case, policy=sync, now=now)
        if not scope or not scope["names"]:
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
        shown_priority=await _shown_priority(db, case),
        reserved=_room_of(target, asset_lines),
    )


async def _shown_priority(db: AsyncSession, case: CtemCase) -> str:
    """The priority the page of a case with no severity shows now (#5645, #6865), ``""`` for any other or when unknown."""
    from app.services import ctem_cases_store

    return "" if case.severity else await ctem_cases_store.shown_priority(db, case)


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
    assets = list(asset_lines)
    if not assets:
        scope = await ctem_case_versions.ticket_scope(db, case)
        if scope and scope["names"]:
            assets = [ASSETS_SECTION_HEADING, "", *(f"- {name}" for name in scope["names"])]
            if scope["more"]:
                assets.append(f"- and {int(scope['more'])} more (listed on the case)")
    limit = ticketing_provider(provider).comment_limit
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
    provider = str(getattr(adapter, "provider", ""))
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
                record=record,
                target=target,
                asset_lines=asset_lines,
            )
            if target:
                draft = targeted_draft(case, draft, target=target, asset_lines=asset_lines)
            draft = _on_correlation(draft, str(record.get("correlation") or ""))
            old = (
                before
                if before is not None
                else [*await approved_steps(db, case.id), *await _unapproved_on(db, case, ticket)]
            )
            kept, stored = await _replace_body(adapter, key, draft, [record], replaced=old, plans=[before or []])
            written = {**_plan_record(plan), "body_format": BODY_FORMAT, "body_kept": "", **stored}
            written |= _describes(draft)
        if not kept:
            _delivered(db, case, ticket, now, **written)
            return StepsDelivery(STEPS_REWRITTEN, rewritten=True)
        # #6870: a plan said or written when it was cut without a word is the same plan: it is not said a second time.
        listed = created and not record.get("comment_plan") and before is not None and _as_cut_before(plan) == before
        if _said_plan(record.get("comment_plan"), plan) or listed:
            _delivered(db, case, ticket, now, comment_plan=said)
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
        sync=_with_state({**record, **written}, record),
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
    plan = clean_steps(steps) or await _whole_plan(
        db, case, _as_plan(clean_steps(owed.get("undelivered_steps")), owed.get("undelivered_proposed"))
    )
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
            provider=getattr(adapter, "provider", ""),
            now=now,
            with_assets=not (target and asset_lines),
            steps=plan,
            record=ticket.get("sync") or {},
            target=target,
            asset_lines=asset_lines,
        )
        if target:
            draft = targeted_draft(case, draft, target=target, asset_lines=asset_lines)
        record = ticket.get("sync") or {}
        draft = _on_correlation(draft, str(record.get("correlation") or ""))
        before = recorded_plan(ticket) or []
        kept, stored = await _replace_body(
            adapter, key, draft, [record], replaced=[*before, *_as_cut_before(plan)], plans=[before]
        )
        if kept and kept != record.get("body_kept"):
            await _say_kept(adapter, key, kept, [case], base_url=base_url)
    except TicketingError as exc:
        logger.warning("CTEM ticket %s not rewritten in the current format: %s", key, exc)
        return False
    written: dict[str, Any] = {**_CHECKED, "body_kept": kept}
    if kept:
        # Settled for these case values: :func:`follow_description` only says, right after the read, whether it is stale.
        written |= {"rendered": draft.facts, "description_outdated": ownership.OUTDATED_KEPT}
    else:
        written |= {**stored, **_plan_record(plan), **_describes(draft)}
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


def _read_well(sync: Mapping[str, Any]) -> bool:
    """Whether the last read of a ticket went well (pure): in sync, or out of date for its description alone (#6865)."""
    return sync.get("state") == "in_sync" or bool(
        sync.get("state") == "out_of_date" and sync.get("description_outdated") and not sync.get("error")
    )


def read_this_lap(ticket: dict[str, Any], read_after: datetime) -> bool:
    """#6271: whether *ticket* was read in sync after *read_after*, the start of the running lap (pure).

    Strictly after: the first pass of a lap starts at the lap's start and stamps its reads with it, so a
    read stamped at the start belongs to the previous lap's last pass as much as to this one, and is read again.
    """
    sync = ticket.get("sync") or {}
    if not _read_well(sync):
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
#: The reason of the case note that names the fields a ticketing system refused when the case changed.
FIELDS_REFUSED_REASON = "ticket fields refused #6865"
#: The reason of the case note that says a ticket was renamed in the ticketing system.
TICKET_RENAMED_REASON = "ticket renamed #6695"


def _with_title(record: Mapping[str, Any], title: str) -> dict[str, Any]:
    """*record* once *title* is on the ticket (pure): it is recorded, and the error of a refused one goes."""
    refused = record.get("title_refused") or {}
    kept = {k: v for k, v in record.items() if k not in _TITLE_KEYS}
    if refused and record.get("state") == "error" and record.get("error") == refused.get("error"):
        kept = {k: v for k, v in kept.items() if k not in _FAILED_READ_KEYS}
        kept |= _state_after_read({"sync": kept}, "open")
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
    limit = ticketing_provider(getattr(adapter, "provider", "")).title_limit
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
    others: Sequence[CtemCase] | None = None,
    read_after: datetime | None = None,
) -> None:
    """The title step of one sync (#6695), last, so whatever the sync wrote before is not written twice."""
    ticket = managed_ticket(case, target)
    if ticket is None:
        return
    error, notes = await follow_title(
        db, case, ticket, adapter, now=now, others=others, remote_title=outcome.remote_title, read_after=read_after
    )
    outcome.error = outcome.error or error
    outcome.notes += notes


# --- The ticket's fields (#6865) ---------------------------------------------


@dataclass(frozen=True)
class _Fields:
    """What the sync may write on the priority, the due date and the mapped fields of one ticket."""

    #: The draft with those it may write alone.
    draft: TicketDraft
    #: The value to write on each of them.
    write: Mapping[str, str]
    #: The ones that hold a value the sync did not write: they stay.
    left: tuple[str, ...] = ()
    #: What the sync is known to have written on the others.
    known: Mapping[str, str] = field(default_factory=dict)

    def recorded(self, remote: RemoteTicket | None = None, refused: Collection[str] = ()) -> dict[str, Any]:
        """What the sync record keeps once they are written, the refused ones aside."""
        gone = {*refused, *(getattr(remote, "refused", ()) or ())}
        values = {**self.known, **{name: value for name, value in self.write.items() if name not in gone}}
        return {"fields_written": values} if values else {}


def _fields_asked(draft: TicketDraft) -> str:
    """The digest of what the case asks of the fields of its ticket (pure); a breached SLA asks no date (#5410)."""
    due = "" if draft.due_breached else draft.due_date
    return _facts_digest([draft.priority, draft.severity, due, *(f"{name}={value}" for name, value in draft.fields)])


async def _fields_opened(adapter: Any, draft: TicketDraft, remote: RemoteTicket) -> dict[str, Any]:
    """What the record of a ticket just opened from *draft* keeps of its fields."""
    fields_of = getattr(adapter, "fields_of", None)
    if fields_of is None:
        return {}
    opened = _Fields(draft, await fields_of(draft))
    return {**opened.recorded(remote), "fields_asked": _fields_asked(draft)}


async def _own_fields(adapter: Any, key: str, draft: TicketDraft, records: Sequence[Mapping[str, Any]]) -> _Fields:
    """The fields of *draft* the sync may write on the ticket *key* it created, *records* being its sync records.

    One is written while it holds what the sync last wrote on it. With no such value (a record from before the rule,
    a field mapped since), the history of the ticket must show that nobody changed it (the adapter's
    ``changed_fields``); a ticketing system with no history gives an empty field only. A system whose adapter does
    not read its fields gets the whole *draft*, as before. Raises :class:`TicketingError`.
    """
    fields_of = getattr(adapter, "fields_of", None)
    if fields_of is None:
        return _Fields(draft, {})
    asked = replace(draft, due_date="") if draft.due_breached else draft
    wanted: dict[str, str] = await fields_of(asked)
    known: dict[str, str] = {}
    for record in reversed(records):
        known |= record.get("fields_written") or {}
    held = await adapter.read_fields(key, tuple(wanted)) if wanted else {}
    write: dict[str, str] = {}
    left: list[str] = []
    changed: Collection[str] | None = None
    if any(held.get(name, "") != value and name not in known for name, value in wanted.items()):
        history = getattr(adapter, "changed_fields", None)
        changed = await history(key) if history is not None else None
    for name, value in wanted.items():
        now_holds = held.get(name, "")
        if now_holds == value:
            known[name] = value
        elif (
            now_holds == known[name] if name in known else name not in changed if changed is not None else not now_holds
        ):
            write[name] = value
        else:
            left.append(name)
    mine = replace(
        asked,
        priority=asked.priority if "priority" in write else "",
        due_date=asked.due_date if "due_date" in write else "",
        fields=tuple(row for row in asked.fields if row[0] in write),
    )
    return _Fields(mine, write, tuple(left), known)


def _said_fields(names: Iterable[str]) -> str:
    return ", ".join(name.replace("_", " ") for name in names)


async def follow_fields(
    db: AsyncSession,
    case: CtemCase,
    adapter: Any,
    sync: Any,
    *,
    now: datetime,
    target: str = "",
    others: Sequence[CtemCase] | None = None,
    budget: DescriptionBudget | None = None,
) -> tuple[str, list[str]]:
    """Give the priority, the due date and the mapped fields of an open ticket of the sync what its case asks (#6865).

    Compared as asked, before anything is read (``fields_asked``): a case that did not change costs no call. Then
    only the fields :func:`_own_fields` allows are written, alone; one a person set stays, whatever the case becomes.
    A field the system refuses is said on the case and not tried again until the case or the settings ask another
    value. A refused write is an ``error``, tried at the next sync. *budget* is the one of the descriptions: a
    tracker tells every watcher of these writes too. Answers the refusal and the notes. The caller commits.
    """
    ticket = managed_ticket(case, target)
    if ticket is None or getattr(adapter, "rewrite_fields", None) is None or not _is_followed(case, ticket):
        return "", []
    if others is None:
        others = await linked_cases(db, case, ticket)
    group = _followers(case, ticket, others)
    if not _is_rendered(group):
        return "", []
    provider = str(getattr(adapter, "provider", ""))
    shown = {member.id: await _shown_priority(db, member) for member, _entry in group}
    draft = (
        shared_draft([m for m, _e in group], sync, correlation="", provider=provider, now=now, shown=shown)
        if others
        else draft_of(case, sync, provider=provider, now=now, shown_priority=shown[case.id])
    )
    asked = _fields_asked(draft)
    records = [entry.get("sync") or {} for _member, entry in group]
    if all(r.get("fields_asked") == asked for r in records):
        return "", []
    key = str(ticket.get("key") or "")
    try:
        if await ticket_origin(case, ticket, adapter, others=others) != ownership.CREATED:
            return "", []
        fields = await _own_fields(adapter, key, draft, records)
    except TicketingError as exc:
        logger.warning("CTEM ticket %s: its fields were not compared with the case: %s", key, exc)
        return "", []
    group = _followers(case, managed_ticket(case, target) or ticket, others)
    if fields.write and budget is not None:
        if budget.left <= 0:
            return "", ["the ticket's fields are updated at a next sync: this one wrote as many as it may"]
        budget.left -= 1
    refused: tuple[str, ...] = ()
    if fields.write:
        try:
            refused = tuple(await adapter.rewrite_fields(key, fields.draft))
        except TicketingError as exc:
            logger.warning("CTEM ticket %s keeps its former fields: %s", key, exc)
            error = f"the ticket {key} keeps its former {_said_fields(fields.write)}: {exc}"[:300]
            for member, entry in group:
                if _read_well(entry.get("sync") or {}):
                    _mark(db, member, entry, adapter, "error", now, error=error, fix=exc.fix, fix_code=exc.fix_code)
            return error, [f"{_said_fields(fields.write)}: not written, the ticketing system refused it"]
    _stamp_record(group, **fields.recorded(refused=refused), fields_asked=asked)
    notes: list[str] = []
    written = [name for name in fields.write if name not in refused]
    if written:
        notes.append(f"the ticket's {_said_fields(written)} updated to what the case asks")
    if fields.left:
        notes.append(f"the ticket's {_said_fields(fields.left)} left as set in the ticketing system")
    if refused:
        said = f"the ticket {key}: the ticketing system refused {_said_fields(refused)}, set it by hand"
        notes.append(said)
        for member, entry in group:
            db.add(
                CtemCaseEvent(
                    case_id=member.id,
                    actor="system",
                    kind="note",
                    at=now,
                    to_value=said[: case_loop.COLUMN_MAX],
                    reason=FIELDS_REFUSED_REASON,
                    evidence=f"{entry.get('integration')}:{key}",
                )
            )
    return "", notes


# --- The ticket's description (#6865) ----------------------------------------

#: #6870: ``sync.whole_check`` of a description looked at for what earlier releases left out without repairing it: the
#: link to a case, the end of a step, the steps a tracker had room for. One without it is looked at once.
WHOLE_CHECK = "6870"


def _lacks_text(
    current: str,
    draft: TicketDraft,
    group: Iterable[tuple[CtemCase, dict[str, Any]]],
    plans: Mapping[Any, Sequence[str]],
) -> bool:
    """Whether *current*, a text of the sync, lacks what *draft* gives: a case link or approved steps (pure, #6870).

    A recorded plan that may be cut, and that no decision completes, asks for nothing: its missing text is unknown.
    """
    if ownership.SHARED_CUT in current:
        return True
    held = current.casefold()
    for member, entry in group:
        link = f"/ctem/cases/{member.id}".casefold()
        # Alone on its ticket, a case has one link; on a shared one, its heading and its Links section each have one.
        if held.count(link) < draft.description.casefold().count(link):
            return True
        plan = list(plans.get(member.id) or ())
        if not plan or (_maybe_cut(plan) and plan == recorded_plan(entry)):
            continue
        plain = [markdown_to_plain(step) for step in plan]
        listed = max(ownership.listed_steps(current, plan), ownership.listed_steps(current, plain))
        if listed == len(plan):
            continue
        if ownership.says_cut(current):
            if ownership.listed_steps(draft.description, plan) > listed:
                return True
        elif _as_cut_before(plan) != plan:
            return True
    return False


#: How many descriptions one scheduled pass writes because their case changed: a tracker tells every watcher of each,
#: and the first pass of a release may find many out of date. The others say so and wait for the next pass.
DESCRIPTIONS_PER_PASS = 20


@dataclass
class DescriptionBudget:
    """What is left of :data:`DESCRIPTIONS_PER_PASS` in the running pass."""

    left: int = DESCRIPTIONS_PER_PASS


async def _current_draft(
    db: AsyncSession,
    case: CtemCase,
    ticket: dict[str, Any],
    sync: Any,
    group: Sequence[tuple[CtemCase, dict[str, Any]]],
    *,
    base_url: str,
    provider: str,
    now: datetime,
    target: str,
    asset_lines: Sequence[str],
    plans: Mapping[Any, Sequence[str]],
) -> TicketDraft:
    """The text *ticket* would carry now, for the *group* of cases following it, each with its steps in *plans*."""
    record = ticket.get("sync") or {}
    correlation = str(record.get("correlation") or "")
    if len(group) > 1:
        return shared_draft(
            [member for member, _entry in group],
            sync,
            correlation=correlation or correlation_of(case),
            base_url=base_url,
            provider=provider,
            now=now,
            plans=plans,
            shown={member.id: await _shown_priority(db, member) for member, _entry in group},
        )
    draft = await own_draft(
        db,
        case,
        sync,
        base_url=base_url,
        provider=provider,
        now=now,
        with_assets=not (target and asset_lines),
        steps=plans.get(case.id) or [],
        record=record,
        target=target,
        asset_lines=asset_lines,
    )
    if target:
        draft = targeted_draft(case, draft, target=target, asset_lines=asset_lines)
    return _on_correlation(draft, correlation)


def _stamp_record(group: Sequence[tuple[CtemCase, dict[str, Any]]], **values: Any) -> None:
    """Record *values* on every record of the ticket the *group* follows together (#6865)."""
    for member, entry in group:
        before = entry.get("sync") or {}
        record = {k: v for k, v in {**before, **values}.items() if k not in values or v}
        _replace_sync(member, entry, _with_state(record, before))


async def follow_description(
    db: AsyncSession,
    case: CtemCase,
    adapter: Any,
    sync: Any,
    *,
    now: datetime,
    base_url: str = "",
    target: str = "",
    asset_lines: Sequence[str] = (),
    others: Sequence[CtemCase] | None = None,
    budget: DescriptionBudget | None = None,
) -> tuple[str, list[str]]:
    """Give an open ticket of the sync the description its case, or its cases, have now, when it changed (#6865).

    The case values are compared, not the text (``rendered``), so neither a tracker that reformats what it stores nor
    a release that rewords the template causes a write. When they changed, the description is read: one that already
    says them is recorded and not written, one the sync wrote (:func:`_keep_reason`) is written, with the steps it
    was written with and no comment. In one a person changed, only the parts still as the sync wrote them
    (``parts_written``: the severity and SLA line, the title under Why, the assets) are replaced, by the adapter's
    ``rewrite_parts``, on a ticket of one case; the rest is left as it is, and the case says when it no longer matches
    (``description_outdated``, :func:`_state_after_read`) until somebody corrects it.
    #6870: a text still the sync's own that lacks a case link or steps an earlier release left out (:func:`_lacks_text`)
    is written the same way, though no case value changed; each ticket is looked at once (``whole_check``).
    A record from before #6865 holds no ``rendered``: the first pass reads its ticket once. *budget* bounds the
    writes of a scheduled pass. A linked or a closed ticket is never written, nor is a ticket whose set of cases
    changed, which :func:`render_shared` renders. Answers the refusal and the notes. The caller commits.
    """
    ticket = managed_ticket(case, target)
    if (
        ticket is None
        or getattr(adapter, "rewrite_body", None) is None
        or getattr(adapter, "read_body", None) is None
        or not _is_followed(case, ticket)
        # Its format is compared first (:func:`rewrite_body_once`), at the next sync when that could not be done.
        or body_rewrite_due(ticket)
    ):
        return "", []
    if others is None:
        others = await linked_cases(db, case, ticket)
    group = _followers(case, ticket, others)
    if not _is_rendered(group):
        return "", []
    records = [entry.get("sync") or {} for _member, entry in group]
    rewrite_parts = getattr(adapter, "rewrite_parts", None) if not others else None
    key = str(ticket.get("key") or "")
    provider = str(getattr(adapter, "provider", ""))
    plans = {member.id: await _plan_of(db, member, entry) for member, entry in group}

    async def _draft() -> TicketDraft:
        return await _current_draft(
            db,
            case,
            ticket,
            sync,
            group,
            base_url=base_url,
            provider=provider,
            now=now,
            target=target,
            asset_lines=asset_lines,
            plans=plans,
        )

    draft = await _draft()
    compared = all(r.get("rendered") == draft.facts for r in records)
    # A record from before the parts were recorded: they are learnt once, while the text is still the sync's.
    learn = rewrite_parts is not None and not all(r.get("parts_written") for r in records)
    looked = all(r.get("whole_check") == WHOLE_CHECK for r in records)
    settled = compared and looked and not any(r.get("description_outdated") for r in records)
    if settled and not learn:
        return "", []
    try:
        if await ticket_origin(case, ticket, adapter, others=others) != ownership.CREATED:
            return "", []
        group = _followers(case, managed_ticket(case, target) or ticket, others)
        current = await adapter.read_body(key)
        ours = ownership.body_digest(current.text) in {r.get("body_digest") for r in records if r.get("body_digest")}
        if learn:
            known = ownership.part_digests(current.text if ours else "")
            _stamp_record(group, parts_written=known)
            group = _followers(case, managed_ticket(case, target) or ticket, others)
            records = [entry.get("sync") or {} for _member, entry in group]
        if settled:
            return "", []
        # Steps never recorded are the decision's only when the ticket lists them: a refresh brings no step.
        unlisted = [
            member.id
            for member, entry in group
            if recorded_plan(entry) is None
            and not ownership.holds_steps(current.text, plans[member.id])
            and not ownership.holds_steps(current.text, _as_cut_before(plans[member.id]))
        ]
        if unlisted:
            plans |= {case_id: [] for case_id in unlisted}
            draft = await _draft()
        draft = _with_shown_severity(draft, current.text or "")
        forms = [draft.description, markdown_to_plain(draft.description)]
        # #6870: told by the text itself when no digest says whose it is (:func:`_keep_reason`).
        lacking = (
            not looked
            and (ours or not any(r.get("body_digest") for r in records))
            and _lacks_text(current.text, draft, group, plans)
        )
        # The first look at a ticket from before #6865: one listed by team or not since is not written for that alone.
        if not lacking and ownership.same_facts(current.text, forms, by_team=all(r.get("rendered") for r in records)):
            _stamp_record(group, **_describes(draft))
            return "", []
        if compared and not ours and not lacking:
            # Kept already for these values: only whether somebody corrected it since is asked.
            stale = ownership.stale_facts(current.text, forms)
            _stamp_record(
                group, description_outdated=ownership.OUTDATED_KEPT if stale else None, whole_check=WHOLE_CHECK
            )
            return "", []
        kept = await _kept_apart(db, group) or await _keep_reason(
            adapter,
            key,
            current,
            draft,
            records,
            # #6870: the ticket lists a plan cut before as it was cut.
            replaced=[step for plan in plans.values() for step in _as_cut_before(plan)],
            case_ids=[str(member.id) for member, _entry in group],
            plans=[recorded_plan(entry) or [] for _member, entry in group],
        )
        # Steps nobody approved keep the whole text as it is (#6637).
        parts: Mapping[str, str] = (records[0].get("parts_written") or {}) if rewrite_parts is not None else {}
        partial = (
            bool(kept)
            and kept != ownership.KEPT_UNAPPROVED
            and all(ownership.refresh_parts(current.text, form, parts)[1] for form in forms)
        )
        if kept and not partial:
            stale = ownership.stale_facts(current.text, forms)
            _stamp_record(
                group,
                **_CHECKED,
                body_kept=kept,
                rendered=draft.facts,
                whole_check=WHOLE_CHECK,
                description_outdated=ownership.OUTDATED_KEPT if stale else None,
            )
            return "", [
                f"the ticket's description no longer matches the case and was left as it is: {kept}"
            ] if stale else []
        if (
            not kept
            and not others
            and ownership.lists_assets(current.text)
            and not ownership.lists_assets(draft.description)
        ):
            # An inventory that did not answer reads as no asset: the list is never emptied on that.
            _stamp_record(group, description_outdated=ownership.OUTDATED_NO_ASSETS)
            return "", ["the ticket's description was left as it is: the case lists no affected asset now"]
        if budget is not None and budget.left <= 0:
            _stamp_record(group, description_outdated=ownership.OUTDATED_WAITING)
            return "", ["the ticket's description is updated at a next sync: this one wrote as many as it may"]
    except TicketingError as exc:
        logger.warning("CTEM ticket %s: its description was not compared with the case: %s", key, exc)
        return "", []
    if budget is not None:
        budget.left -= 1
    replaced: list[str] = []
    try:
        if partial and rewrite_parts is not None:
            replaced = list(await rewrite_parts(key, draft, parts))
        else:
            await adapter.rewrite_body(key, draft)
    except TicketingError as exc:
        logger.warning("CTEM ticket %s keeps its former description: %s", key, exc)
        _stamp_record(group, description_outdated=ownership.OUTDATED_REFUSED)
        return f"the ticket {key} keeps its former description: {exc}"[:300], [
            "description: not written, the ticketing system refused it"
        ]
    if partial:
        text = await _read_back(adapter, key) if replaced else current.text
        after = ownership.part_digests(text or "")
        stale = text is None or ownership.stale_facts(text, forms)
        # The digest of the whole text stays the one of what the sync wrote: what a person wrote is still theirs.
        _stamp_record(
            group,
            **_CHECKED,
            body_kept=kept,
            rendered=draft.facts,
            whole_check=WHOLE_CHECK,
            parts_written={**parts, **{name: after[name] for name in replaced}},
            description_outdated=ownership.OUTDATED_KEPT if stale else None,
        )
        notes = [f"the ticket's description was edited: only its {_said_parts(replaced)} updated"] if replaced else []
        if stale:
            notes.append(f"the ticket's description no longer matches the case, the rest was left as it is: {kept}")
        return "", notes
    _stamp_record(group, **_CHECKED, **_describes(draft), body_kept=None, **await _written_body(adapter, key))
    for member, entry in _followers(case, managed_ticket(case, target) or ticket, others):
        # #6870: a plan recorded cut is recorded whole once the ticket lists it.
        if recorded_plan(entry) not in (None, plans[member.id]):
            _stamp_sync(member, entry, **_plan_record(plans[member.id]))
    if lacking:
        return "", ["the ticket's description was written again with the link or the steps it lacked"]
    return "", ["the ticket's description was updated to what the case says"]


def _said_parts(names: Iterable[str]) -> str:
    said = {"summary": "severity and due date", "why": "title", "assets": "affected assets"}
    return ", ".join(said[name] for name in ownership.FACT_PARTS if name in names)


def _is_followed(case: CtemCase, ticket: Mapping[str, Any]) -> bool:
    """Whether the text and the fields of *ticket* follow *case* at all (pure, #6865): both open, and synced."""
    return bool(
        case.state in OPEN_STATES
        and str(ticket.get("status") or "open") in ("open", "in_progress")
        and ticket.get("sync")
    )


def _is_rendered(group: Sequence[tuple[CtemCase, dict[str, Any]]]) -> bool:
    """Whether the ticket is the sync's own and rendered for this very *group* of cases (pure, #6865).

    A linked one is never written, and one whose set of cases changed is :func:`render_shared`'s.
    """
    signature = shared_signature([member for member, _entry in group]) if len(group) > 1 else ""
    return ownership.shared_origin(entry for _member, entry in group) != ownership.LINKED and all(
        str((entry.get("sync") or {}).get("shared_signature") or "") == signature for _member, entry in group
    )


async def _kept_apart(db: AsyncSession, group: Sequence[tuple[CtemCase, dict[str, Any]]]) -> str:
    """Why a description is kept whatever its text says (#6865), ``""`` otherwise.

    It lists steps nobody approved (#6637), or a comment has since carried another plan than the one it lists (#6608).
    """
    for member, entry in group:
        if await _unapproved_on(db, member, entry):
            return ownership.KEPT_UNAPPROVED
        record = entry.get("sync") or {}
        said, plan = record.get("comment_plan"), await _plan_of(db, member, entry)
        if record.get("body_kept") and said and not _said_plan(said, plan):
            return str(record["body_kept"])
    return ""


async def _keep_current(
    db: AsyncSession,
    case: CtemCase,
    adapter: Any,
    sync: Any,
    outcome: SyncOutcome,
    *,
    now: datetime,
    base_url: str = "",
    target: str = "",
    asset_lines: Sequence[str] | None = (),
    read_after: datetime | None = None,
    budget: DescriptionBudget | None = None,
) -> None:
    """The last steps of one sync whose read went well: the description, the fields (#6865), then the title (#6695).

    *asset_lines* ``None`` (#6983): nobody can say which assets the ticket carries, its description stays.
    """
    ticket = managed_ticket(case, target)
    others = await linked_cases(db, case, ticket) if ticket is not None and _is_followed(case, ticket) else None
    if asset_lines is not None:
        error, notes = await follow_description(
            db,
            case,
            adapter,
            sync,
            now=now,
            base_url=base_url,
            target=target,
            asset_lines=asset_lines,
            others=others,
            budget=budget,
        )
        outcome.error = outcome.error or error
        outcome.notes += notes
    error, notes = await follow_fields(db, case, adapter, sync, now=now, target=target, others=others, budget=budget)
    outcome.error = outcome.error or error
    outcome.notes += notes
    await _keep_title(db, case, adapter, outcome, now=now, target=target, others=others, read_after=read_after)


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
    from app.services.ctem.ticketing import label_cleanup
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
    budget = DescriptionBudget()
    cleanup = label_cleanup.LabelCleanup()
    cases = await _sync_batch(db, row.organization_id, cursor)
    for index, case in enumerate(cases):
        if deadline is not None and _monotonic() >= deadline:
            counts["deferred"] = len(cases) - index
            break
        counts["walked"] += 1
        if cursor is not None and case.id <= cursor:
            wrapped = True
        if commit_each:
            await label_cleanup.clean_case(db, case, behaviors, adapters, cleanup, now=now, deadline=deadline)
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
                budget=budget,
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
                budget=budget,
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
    if cleanup.done:
        counts["labels_checked"] = cleanup.done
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
    #6871: a creation the ticketing system has not answered yet is no ticket, and is left out.
    """
    tickets = [dict(t) if isinstance(t, dict) else t for t in (case.tickets or []) if not is_creation_under_way(t)]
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
        pulled = _when(sync.get("since")) if _read_well(sync) else None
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
    budget: DescriptionBudget | None = None,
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
    or the case leaves the open states; the search by reference (:func:`_find_ticket`) keeps it to one ticket.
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
            kept_steps = await _whole_plan(db, case, kept_steps)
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
        await _keep_current(
            db, case, adapter, sync, outcome, now=now, base_url=base_url, read_after=read_after, budget=budget
        )
    if outcome.retest_requested:
        _raise_retest(events, case, now, db=db)
    # #6225: the tickets a relink kept beside the managed one are read status-only on the same pass.
    outcome.notes.extend(await pull_followed_tickets(db, case, adapter, sync, events=events, now=now))
    ask_loop_after_detach(db, events, case, outcome, now)
    _frame_if_moved(events, case, outcome, now)
    return outcome


async def _assets_of_target(
    db: AsyncSession, case: CtemCase, behaviors: Any, target: str, *, base_url: str
) -> tuple[list[str], str, list[str]]:
    """The asset lines and attachment of a new ticket of *target* (#6692): the assets routed to it, or all of them
    when a person chose that behaviour for the case (:func:`pinned_targets`) or routing gives it none; then the
    behaviours the ticket it replaces stands for (#6983). Nothing is written on the case.
    Raises ``AssetsUnreadError`` (#6983) when the devices of the case cannot be read."""
    from app.services import ctem_ticketing_targets as tt

    facts = list(await tt.case_asset_facts(db, case))
    assets = facts
    held = _standing(case)
    if not pinned_targets(case, behaviors):
        routed = tt.route(behaviors, facts, str(getattr(case, "owner_group_id", None) or ""))
        held |= await _former_shares(db, case, behaviors, routed)
        assets = tt.carried(routed, held).get(target) or facts
    lines, attachment = tt.assets_block(tt.listed(assets) or assets, base_url=base_url)
    return list(lines), attachment, held.get(target, [])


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
    search by reference keeping it to one ticket; a refused creation stays a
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
        linked_in = integration or str((current or {}).get("integration") or "")
        known = await _known_of(db, case, adapter.provider, linked_in, remote.key)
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
        unlabelled = await _add_labels(adapter, remote.key, ticket_labels(sync))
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
        if unlabelled:
            notes.append(f"the labels of {remote.key} are not written: {unlabelled}")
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
    asset_lines: list[str] = []
    attachment = ""
    stands: list[str] = []
    if target and behaviors is not None:
        from app.services.ctem_ticketing_targets import AssetsUnreadError

        try:
            asset_lines, attachment, stands = await _assets_of_target(db, case, behaviors, target, base_url=base_url)
        except AssetsUnreadError:
            return SyncOutcome(notes=[f"{ASSETS_UNREAD}: the case keeps its ticket, try again"], code="assets_unread")
    refused = await _gate_create(db, case, sync, integration=integration, now=now, by_person=by_person, steps=steps)
    if refused:
        return SyncOutcome(notes=[refused["reason"]], refused=refused)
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
        stands=stands,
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
    ticket and link that ticket, or open a new one (:func:`relink_ticket`); a *relink_key*
    that names a repository is read on the behaviour of that repository (#6564). A ticket
    the call opens carries the approved *steps* (#4801); a plain sync never writes them.
    #5541: *move_to* moves the case's ticket to that behaviour (:func:`move_case_ticket`); *adopt_url*
    brings a ticket written outside the sync onto the case (:func:`adopt_case_ticket`).
    #5645: *shown_priority* is the priority the case shows its reader (the rendered case's
    ``priority``); a ticket opened for a case with no loop severity takes its severity.
    #6005, #6448: *rewrite_with* are approved steps for the ticket the case already has, or that this call
    links to it (:func:`deliver_steps`). The answer carries ``steps_rewritten`` (the ticket's steps section),
    ``steps_commented`` (one comment carries them) and a note saying what was written, or why nothing was.
    #6870: *base_url* defaults to the platform's own, so no caller can leave the case links out of a ticket.
    """
    from app.core.config import settings
    from app.services.organization import profile as oc

    base_url = base_url or settings.frontend_url or ""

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
        system = ticketing_provider(_keyed_repository(relinked)[0]).name
        outcome = SyncOutcome(
            notes=[
                f"no connected ticket behavior can hold {relinked}: add a {system} one for {repository} first; "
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
#: #6983: the note of a sync that could not read the devices of its case.
ASSETS_UNREAD = "the devices of the case could not be read"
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
                fields = await _own_fields(adapter, str(ticket["key"]), draft, [ticket.get("sync") or {}])
                await adapter.update(str(ticket["key"]), fields.draft, status="cancelled")
                _stamp_title([(case, ticket)], draft.title)
                ticket = managed_ticket(case, target_id) or ticket
        except TicketingError as exc:
            return SyncOutcome(error=str(exc), notes=[f"{ticket.get('key')} not moved: {exc}"])
    retire_ticket(case, ticket, now, reason=reason)
    done = "closed as" if owned else "was written outside the sync: left as it is, a comment says it is"
    return SyncOutcome(updated=True, notes=[f"{ticket.get('key')} {done} {reason}"])


def _keyed_repository(key: str) -> tuple[str, str]:
    """The system whose ticket keys look like *key* and the repository it names, ``("", "")`` when it names none."""
    named = ((provider, p.repository_of_key(key)) for provider, p in ticketing_providers().items())
    return next(((provider, repository) for provider, repository in named if repository), ("", ""))


def parse_ticket_repository(key: str) -> str:
    """The repository a ticket key names (``owner/name#N``), else empty (#5153)."""
    return _keyed_repository(key)[1]


def stands_for(ticket: Mapping[str, Any]) -> list[str]:
    """The behaviours whose devices *ticket* carries (pure, #6983): its own, then the ones a corrected reading of
    the case's device names routed its devices to."""
    return list(dict.fromkeys([ticket_target(ticket), *((ticket.get("sync") or {}).get("stands_for") or ())]))


def _standing(case: CtemCase) -> dict[str, list[str]]:
    """Per behaviour holding a managed ticket of *case*, the behaviours that ticket stands for."""
    return {ticket_target(t): stands_for(t) for t in managed_tickets(case)}


async def _former_shares(
    db: AsyncSession, case: CtemCase, behaviors: Any, routed: Sequence[Any]
) -> dict[str, list[str]]:
    """Per ticket of *case* that does not record it, by its behaviour, the behaviours it stands for (#6983).

    The devices of these tickets were matched by name alone: where the routing differs from the tickets the case
    holds, what the names alone answer tells a reading that was corrected, which moves nothing, from an owner that
    changed. Raises ``AssetsUnreadError`` when that cannot be read.
    """
    from app.services import ctem_ticketing_targets as tt

    tickets = managed_tickets(case)
    before = [t for t in tickets if not (t.get("sync") or {}).get("stands_for")]
    if not before:
        return {}
    held = [ticket_target(t) for t in before]
    known = {target for t in tickets if t not in before for target in stands_for(t)}
    known |= {ticket_target(t) for t in case.tickets or [] if is_pending_creation(t)}
    wanted = [part.target.id for part in routed]
    if set(held) <= set(wanted) <= {*held, *known}:
        return {target: [target] for target in held}
    return tt.corrected_shares(wanted, held, known, await tt.targets_by_name(db, case, behaviors))


def _held_repository(case: CtemCase, target: str) -> str:
    """The repository the managed ticket of *target* is in, ``""`` when its key names none."""
    return parse_ticket_repository(str((managed_ticket(case, target) or {}).get("key") or ""))


async def _part_adapter(
    db: AsyncSession, target: Any, repository: str, adapters: dict[tuple[str, str], TicketingAdapter | str] | None
) -> TicketingAdapter | str:
    """The adapter of *target* on *repository*, or why there is none, kept in *adapters* for the pass (#5456)."""
    key = (target.id, repository)
    if adapters is not None and key in adapters:
        return adapters[key]
    adapter = await adapter_for(db, target=target, repository=repository)
    if adapters is not None:
        adapters[key] = adapter
    return adapter


async def _follow_unread(
    db: AsyncSession,
    case: CtemCase,
    behaviors: Any,
    outcome: SyncOutcome,
    *,
    base_url: str,
    events: case_loop.PendingEvents | None,
    now: datetime,
    adapters: dict[tuple[str, str], TicketingAdapter | str] | None,
    read_after: datetime | None,
    hand_steps: Sequence[str],
    asked: bool,
) -> SyncOutcome:
    """The sync of a case whose devices cannot be read now (#6983): the status of each ticket it holds, no more.

    Nobody can say which devices a ticket carries nor who owns them, so nothing is opened, moved or closed as moved,
    and no description is written. Steps to hand over wait on the ticket for the next pass.
    """
    outcome.notes.append(f"{ASSETS_UNREAD}: no ticket was opened or moved, and the lists stay as they are")
    if asked:
        outcome.code = "assets_unread"
    plan = clean_steps(hand_steps)
    for ticket in managed_tickets(case):
        target = behaviors.by_id(ticket_target(ticket))
        if target is None or not target.configured:
            continue
        adapter = await _part_adapter(db, target, _held_repository(case, target.id), adapters)
        if isinstance(adapter, str):
            outcome.notes.append(f"{target.id}: {adapter}")
            continue
        if push_due(case, ticket):
            step = await push_case_state(db, case, adapter, target.sync, base_url=base_url, now=now, target=target.id)
            step.action = "pushed"
        else:
            step = await pull_ticket_status(
                db, case, adapter, target.sync, now=now, target=target.id, read_after=read_after
            )
            step.action = "pulled"
        current = managed_ticket(case, target.id)
        if plan and current is not None and case.state in OPEN_STATES:
            _stamp_sync(case, current, **_owed_record(plan))
            step.steps = StepsDelivery("steps: not written yet, the devices of the case could not be read")
            step.notes.append(step.steps.note)
        if outcome.action == "none":
            outcome.action = step.action
        _merge_outcome(outcome, step, target.id)
    if outcome.retest_requested:
        _raise_retest(events, case, now, db=db)
    ask_loop_after_detach(db, events, case, outcome, now)
    _frame_if_moved(events, case, outcome, now)
    return outcome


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
    budget: DescriptionBudget | None = None,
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

    #6983: a ticket the case holds is followed whatever routing says now, and it stands for the behaviours whose
    devices it carries (:func:`stands_for`), so a routing only our reading of the names corrected opens, moves and
    closes nothing. When the devices cannot be read, :func:`_follow_unread` reads the statuses alone.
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
    pinned = pinned_targets(case, behaviors)
    try:
        facts = await tt.case_asset_facts(db, case)
        if pinned:
            # #5541: a ticket a person moved or adopted stays with its team; routing never moves it back.
            routed = [tt.Routed(target, "pinned", list(facts)) for target in pinned]
        else:
            routed = tt.route(behaviors, facts, str(getattr(case, "owner_group_id", None) or ""))
            # Recorded once, so an owner that changes later is told from a name read better today.
            for target_id, stands in (await _former_shares(db, case, behaviors, routed)).items():
                if (ticket := managed_ticket(case, target_id)) is not None:
                    _stamp_sync(case, ticket, stands_for=stands)
    except tt.AssetsUnreadError:
        return await _follow_unread(
            db,
            case,
            behaviors,
            outcome,
            base_url=base_url,
            events=events,
            now=now,
            adapters=adapters,
            read_after=read_after,
            hand_steps=hand_steps,
            asked=create,
        )
    held = _standing(case)
    if not routed:
        outcome.notes.append("no ticket behavior takes this case")
        if not held:
            outcome.notes.extend(_untaken_notes(case))
            return outcome
    wanted_targets = {p.target.id for p in routed}
    covered = {target_id for stands in held.values() for target_id in stands}
    parts = list(routed)
    if not pinned:
        # #6983: a ticket the case holds is followed whatever routing says now, with the assets it carries.
        carried = tt.carried(routed, held)
        parts = [tt.Routed(p.target, p.reason, carried[p.target.id]) if p.target.id in carried else p for p in routed]
        for target_id, assets in carried.items():
            kept = behaviors.by_id(target_id) if target_id not in wanted_targets else None
            if kept is not None and kept.configured:
                parts.append(tt.Routed(kept, "kept", assets))
    gated_once: dict[str, str] | None = None
    gate_read = False
    new_links: list[str] = []
    for part in parts:
        target = part.target
        adapter = await _part_adapter(db, target, tt.repository_of(part) or _held_repository(case, target.id), adapters)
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
            if pending is None and target.id in covered:
                # #6983: a ticket of the case already carries these devices, no second one is opened.
                continue
            lines, attachment = tt.assets_block(tt.listed(part.assets) or part.assets, base_url=base_url)
            if pending is not None and not create:
                if not retry_due(pending, now):
                    continue
                kept_preconditions, kept_steps = pending_plan(pending)
                kept_steps = await _whole_plan(db, case, kept_steps)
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
            # #6983: a ticket whose devices all recovered, or that carries none any more, keeps the list it has.
            shown = tt.listed(part.assets)
            said_lines = tt.assets_block(shown, base_url=base_url)[0] if shown or not facts else None
            pulled = False
            if push_due(case, ticket):
                step = await push_case_state(db, case, adapter, sync, base_url=base_url, now=now, target=target.id)
                step.action = "pushed"
            else:
                said = (
                    await _refresh_body(
                        db, case, adapter, sync, base_url=base_url, now=now, target=target.id, asset_lines=said_lines
                    )
                    if said_lines is not None
                    else []
                )
                step = await pull_ticket_status(
                    db, case, adapter, sync, now=now, target=target.id, read_after=read_after
                )
                step.action = "pulled"
                step.notes[:0] = said
                pulled = not step.error
            # The steps go on the tickets that carry the devices of the case, never on one left with none.
            if part.assets or not facts:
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
                    asset_lines=said_lines or tt.assets_block(part.assets, base_url=base_url)[0],
                )
            if pulled:
                await _keep_current(
                    db,
                    case,
                    adapter,
                    sync,
                    step,
                    now=now,
                    base_url=base_url,
                    target=target.id,
                    asset_lines=said_lines,
                    read_after=read_after,
                    budget=budget,
                )
            if wanted_targets.intersection(stands_for(ticket)):
                new_links.append(str(ticket.get("url") or ticket.get("key") or ""))
        if outcome.action == "none" or step.action == "created":
            outcome.action = step.action
        _merge_outcome(outcome, step, target.id)
    # A ticket moves only once every target now taking the case holds its own ticket, or one that stands for it
    # (#6983): the scheduled pass never creates one, so retiring the old ticket earlier would leave the
    # case with no live ticket and nothing to follow.
    covered = {target_id for stands in _standing(case).values() for target_id in stands}
    uncovered = sorted(wanted_targets - covered)
    for ticket in managed_tickets(case) if wanted_targets else []:
        if wanted_targets.intersection(stands_for(ticket)) or not move_due(ticket, now):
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
MOVE_REFUSALS = (
    "unknown_target",
    "key_unreadable",
    "already_linked",
    "case_not_open",
    "not_connected",
    "assets_unread",
)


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
    """The ticket key a URL or a key names (#5541), read by the systems (``TicketingProvider.key_in``), else as given."""
    text = str(reference or "").strip()
    return next((key for p in ticketing_providers().values() if (key := p.key_in(text))), text)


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
    try:
        facts = await tt.case_asset_facts(db, case)
    except tt.AssetsUnreadError:
        return SyncOutcome(notes=[f"{ASSETS_UNREAD}: nothing moved, try again"], code="assets_unread")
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
        lines, attachment = tt.assets_block(tt.listed(part.assets) or part.assets, base_url=base_url)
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
    """The behaviour and adapter that can hold the ticket *key* (#5541): a key that names a repository, on a
    behaviour of its system and of that repository (or in ``finding`` mode); any other key, on the first
    behaviour of a system whose keys name none."""
    owner, repo = _keyed_repository(key)
    fallback: tuple[Any, Any] = (None, None)
    for behavior in behaviors.configured():
        adapter = await adapter_for(db, target=behavior, repository=repo)
        if isinstance(adapter, str):
            continue
        provider = getattr(adapter, "provider", "")
        if owner:
            if provider == owner and str(getattr(adapter, "repository", "")).casefold() == repo.casefold():
                return behavior, adapter
        elif not ticketing_provider(provider).keys_name_repository and fallback[0] is None:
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
    gets the ``xtm-ctem`` label and the behaviour's labels (:func:`ticket_labels`, where the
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
    notes: list[str] = []
    try:
        add_labels = getattr(adapter, "add_labels", None)
        if add_labels is not None:
            await add_labels(remote.key, list(ticket_labels(target.sync)))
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
        return flat + mine if keyed else mine, STEPS_FROM_OPTION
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


# --- Inbound status events (a system that pushes; the others are polled by sync_cases) ----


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
    provider: str,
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
            status=ticketing_provider(provider).inbound_status(
                status_name, category=category, resolution=resolution, sync=sync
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


async def person_ticket_links(db: AsyncSession, rendered: Sequence[dict[str, Any]]) -> None:
    """Serve each ticket link a system's API carries as the link a person opens, in place (#3924).

    A system declares which links are its API's (``TicketingProvider.is_api_link``) and how a person
    opens one (``person_link``), from the integration's stored site: no link when no site is known.
    The stored ticket is never changed here (the next sync writes the person's link); every
    rewritten ticket is a new dict, never the case row's own JSON.
    """
    from app.models.integration import Integration

    providers = list(ticketing_providers().values())

    def _owner(ticket: Any) -> TicketingProvider | None:
        url = ticket.get("url") if isinstance(ticket, dict) else None
        return next((p for p in providers if p.is_api_link(url)), None) if url else None

    wanted = {str(t.get("integration") or "") for row in rendered for t in (row.get("tickets") or []) if _owner(t)}
    if not wanted:
        return
    integrations: dict[str, Any] = {}
    for integration_id in wanted:
        try:
            integrations[integration_id] = await db.get(Integration, uuid.UUID(integration_id))
        except ValueError:
            integrations[integration_id] = None
    for row in rendered:
        tickets = row.get("tickets")
        if not tickets:
            continue
        row["tickets"] = [
            {**t, "url": owner.person_link(t.get("url"), integrations.get(str(t.get("integration") or "")))}
            if (owner := _owner(t))
            else t
            for t in tickets
        ]


async def adapter_for(db: AsyncSession, *, target: Any, repository: str = "") -> TicketingAdapter | str:
    """The adapter of a ticket behaviour, or the reason there is none (shown on the case).

    *target* is a ticket behaviour (#5258, ``ctem_ticket_behaviors.Behavior`` or its
    fields); ``None`` answers not connected. A behaviour whose ``repository_mode`` is
    ``finding`` files in *repository* (the finding's), else in its fixed one.
    """
    from app.models.integration import Integration
    from app.services.integration_tools import _get_token

    integration_id = (getattr(target, "integration", "") or "").strip()
    if not integration_id:
        return NOT_CONNECTED
    try:
        integration = await db.get(Integration, uuid.UUID(integration_id))
    except ValueError:
        return f"the ticketing target {integration_id!r} is not an integration id"
    if integration is None:
        return INTEGRATION_GONE
    if integration.provider not in ticketing_providers():
        return f"{integration.provider} has no ticketing sync yet"
    owner = str(integration.user_id) if integration.user_id else None
    token = await _get_token(db, integration_id, integration.provider, user_id=owner, integ=integration)
    if not token:
        return NO_CREDENTIAL
    provider = ticketing_provider(integration.provider)
    return await provider.adapter_of(integration, token, target, repository=repository.strip())


async def target_problem(db: AsyncSession, target: Any) -> dict[str, str] | None:
    """Why one ticket behaviour cannot be saved, or ``None`` (the behaviour save calls it, #5258).

    *target* is the behaviour's fields (``ctem_ticket_behaviors.TicketBehaviorFields`` or a
    ``Behavior``). The refusal is the 422 ``detail`` as is: ``field`` (the path in the
    behaviour, the dialog draws on it), ``code`` (a fix code the dialog words in the reader's
    language, #2887 UX B1), ``message`` (the English sentence, logs and API clients).

    The system's own checks come first (``TicketingProvider.settings_problem``), then its declared
    destination (``TicketingProvider.destination``: a project, an assignment group, a fixed repository) is
    read with the integration's credential (#2887): one that does not exist or a missing
    create permission refuses the save on its field; a credential or network failure is
    logged and never blocks it. A behaviour that files in the repository of each finding
    has none to read until a case names one.
    """
    from app.models.integration import Integration

    integration_id = (getattr(target, "integration", "") or "").strip()
    if not integration_id:
        return None
    try:
        integration = await db.get(Integration, uuid.UUID(integration_id))
    except ValueError:
        return {"field": "integration", "code": "check_integration", "message": "integration: not an integration id"}
    if integration is None:
        return {"field": "integration", "code": "check_integration", "message": f"integration: {INTEGRATION_GONE}"}
    if integration.provider not in ticketing_providers():
        return {
            "field": "integration",
            "code": "check_integration",
            "message": f"integration: {integration.provider} has no ticketing sync yet",
        }
    provider = ticketing_provider(integration.provider)
    problem = await provider.settings_problem(target, lambda: adapter_for(db, target=target))
    if problem:
        return problem
    field_name, where = provider.destination(target)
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


def _record_type(adapter: Any, sync: Any) -> str:
    """The kind of ticket the settings *sync* open on the system of *adapter*, its own default when they name none."""
    return getattr(sync, "record_type", "") or ticketing_provider(adapter.provider).default_record_type


async def priority_options(adapter: Any, sync: Any) -> dict[str, Any]:
    """The provider, its default priority names and, when its project has its own scheme, the names offered (#3079).

    ``allowed`` is ``None`` when the project's scheme could not be read, with ``allowed_note`` saying so.
    """
    answer: dict[str, Any] = {"provider": adapter.provider}
    answer["defaults"] = dict(ticketing_provider(adapter.provider).default_priorities)
    if isinstance(adapter, OffersFields):
        record_type = _record_type(adapter, sync)
        answer["record_type"] = record_type
        answer["allowed"] = await adapter.allowed_priorities(record_type)
        if answer["allowed"] is None:
            answer["allowed_note"] = "the project's priority scheme could not be read"
        # #4483: the project's own fields a field_map can set, with the values each offers.
        answer["fields"] = await adapter.field_options(record_type)
        answer["field_map"] = dict(getattr(sync, "field_map", {}) or {})
        answer["assignee"] = getattr(sync, "assignee", "") or ""
    return answer


def _options_reason_code(reason: str) -> str:
    """The code the dialog acts on for *reason*, why :func:`adapter_for` built no adapter (#4899)."""
    declared = [p.reason_codes for p in ticketing_providers().values()]
    return next((codes[reason] for codes in (_OPTIONS_REASON_CODES, *declared) if reason in codes), "unavailable")


async def sync_field_options(db: AsyncSession, target: Any, user_query: str = "") -> dict[str, Any]:
    """What the behaviour dialog offers for ``field_map`` and ``assignee`` (#4899, #5258).

    *target* is the behaviour as the dialog holds it (integration, project, sync).
    ``provider`` (``None``: no integration or adapter, ``reason`` says why), and on a system whose
    project offers its own (:class:`OffersFields`) the create-screen ``fields`` (``None``: not read),
    the assignable ``users`` matching *user_query* (``None``: not read) and the stored assignee's
    display ``assignee_name``.
    ``reason_code`` names the cause the dialog translates and acts on (UX r1 B2 of #4918):
    ``not_connected``, ``not_authorized``, ``integration_missing``, a code the system declares for its own
    reason (``no_site``), ``unavailable`` (any other adapter refusal) or ``unread`` (the system answered nothing).
    """
    adapter = await adapter_for(db, target=target)
    if isinstance(adapter, str):
        return {"provider": None, "reason": adapter, "reason_code": _options_reason_code(adapter)}
    answer: dict[str, Any] = {"provider": adapter.provider}
    if not isinstance(adapter, OffersFields):
        return answer
    sync = getattr(target, "sync", None)
    answer["fields"] = await adapter.field_options(_record_type(adapter, sync))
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
#: How long one behaviour's user lookup may take before the list answers without its name (#5394).
_ASSIGNEE_LOOKUP_TIMEOUT_S = 5.0
#: ``(integration, project, assignee)`` to ``(name or None, read at, kept for)``.
_assignee_names: dict[tuple[str, str, str], tuple[str | None, datetime, timedelta]] = {}


async def assignee_name(db: AsyncSession, target: Any) -> str | None:
    """The display name of *target*'s default assignee (``sync.assignee``), ``None`` when not resolved (#5394)."""
    return (await assignee_names(db, [target]))[0]


async def assignee_names(db: AsyncSession, targets: list[Any]) -> list[str | None]:
    """The display names of the default assignees of *targets*, in order, ``None`` when not resolved (#5394).

    Each target is a ticket behaviour (``ctem_ticket_behaviors.Behavior`` or its fields). The stored
    value is an account id, read through the project's assignable users, unless the system declares
    that it is already the name of the person (``assignee_is_name``). An empty assignee, an
    integration without an adapter, a lookup that fails or times out answer ``None``,
    so the screen says the user is unknown instead of showing the raw id. A found or
    not-found answer is kept :data:`_ASSIGNEE_NAME_TTL`, a failed or timed-out read
    :data:`_ASSIGNEE_FAILURE_TTL`. The session reads run one after the other; the
    lookups (HTTP only) run concurrently, so N slow rows cost one timeout, not N.
    """
    from app.models.integration import Integration

    names: list[str | None] = [None] * len(targets)
    pending: list[tuple[int, tuple[str, str, str], str, OffersFields]] = []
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
        if ticketing_provider(integration.provider).assignee_is_name:
            names[index] = assignee
            continue
        try:
            # Session read, sequential: the timeout below bounds the HTTP lookup only.
            adapter = await adapter_for(db, target=target)
        except Exception:
            logger.warning("CTEM ticket behaviour assignee %s not resolved", assignee, exc_info=True)
            continue
        if isinstance(adapter, OffersFields):
            pending.append((index, key, assignee, adapter))
    if not pending:
        return names

    async def _lookup(assignee: str, adapter: OffersFields) -> list[dict[str, str]] | None:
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
