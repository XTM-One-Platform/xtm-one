# SPDX-License-Identifier: Apache-2.0

"""What a ticketing system of the CTEM cases is to the sync: its contract and its declaration (#917, #6760).

``services/ctem/ticketing/ticketing.py`` writes and reads the tickets of the cases on any system.
It never names one: each system declares itself with a :class:`TicketingProvider`
(limits, default priorities, ticket keys, settings checks) and serves a
:class:`TicketingAdapter`, both in the ``ticketing`` module of its provider package,
registered with :func:`app.integrations.ticketing.register_ticketing`.

A rule that differs from one system to another is a field or a method here, with the
answer of a system that says nothing as its default. Design: ``dev-docs/ctem-ticketing.md``.
"""

from __future__ import annotations

import functools
import importlib
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, ClassVar, Protocol, runtime_checkable

from app.services.ctem.cases import ticket_record
from app.services.ctem.ticketing.ticket_ownership import RemoteBody

#: The rank of each severity in a priority scheme read highest first.
SEVERITY_RANK = {"P1": 0, "P2": 1, "P3": 2}
#: The stable codes of the fixes any system can name (``sync.fix_code``); a system adds its own
#: (:attr:`TicketingProvider.fix_codes`). The UI says the fix in the reader's language from the code
#: (case-ticket.tsx), never from the English ``fix`` sentence, which stays for agents and logs.
SHARED_FIX_CODES = ("check_integration", "relink_case", "fix_ticketing_project", "fix_ticketing_field")
#: The longest ticket title, unless the system declares a shorter one (#6695).
TITLE_LIMIT = 250
#: The longest ticket description, unless the system declares another (#4801).
DESCRIPTION_LIMIT = 4000
#: The longest comment, unless the system declares another (#6870).
COMMENT_LIMIT = 4000


# --- What the sync and an adapter exchange -------------------------------------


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
        refused: bool = False,
    ):
        super().__init__(message)
        self.fix = fix
        self.fix_code = fix_code if fix_code in fix_codes() else "check_integration"
        #: The fields the system refused, when it named them, #4483.
        self.fields = tuple(fields)
        #: #6871: the system answered no, so nothing was written. Without it (no answer, an error of the system) a
        #: ticket may exist all the same.
        self.refused = refused


def is_refusal(status: int | None) -> bool:
    """Whether the HTTP *status* of a write says that nothing was written (#6871): a 4xx, a request timeout aside."""
    return status is not None and 400 <= status < 500 and status != 408


@dataclass(frozen=True)
class TicketDraft:
    """What a ticket carries, built from the case and the settings (``ctem_ticketing.draft_of``)."""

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
    #: Project fields set for this severity (``TicketingSync.field_map``, #4483): (field id, value).
    fields: tuple[tuple[str, str], ...] = ()
    #: The account a new ticket is assigned to (``TicketingSync.assignee``, #4483).
    assignee: str = ""
    #: #5410: the case SLA was already past when the draft was built: ``due_date`` is now plus the
    #: breached lead, set at create only; an update never sends it, so a ticket's due date never slides.
    due_breached: bool = False
    #: #6865: the digest of the case values the description says, its wording left out, so a release that rewords the
    #: template rewrites no open ticket.
    facts: str = ""


@dataclass(frozen=True)
class RemoteTicket:
    """A ticket as the system reports it."""

    key: str
    url: str
    status: str
    #: The system's own status name, kept for the case display.
    external_status: str = ""
    #: The ticket's priority as the system names it, #3079.
    priority: str = ""
    #: The mapped fields (or ``assignee``) the system refused, the ticket written without them (#4483).
    refused: tuple[str, ...] = ()
    #: The ticket's title as the system holds it now (#6695), ``""`` when the answer does not carry it.
    title: str = ""
    #: When the ticket was created (#6871), as the system writes it, ``""`` when the answer does not carry it.
    created_at: str = ""
    #: Whether the ticket itself names the reference :meth:`TicketingAdapter.find_all` looked for (#6871), a label
    #: alone is not enough.
    referenced: bool = False


class TicketingAdapter(Protocol):
    """The contract of a ticketing provider (``dev-docs/ctem-ticketing.md`` section 2)."""

    provider: ClassVar[str]

    async def find_all(self, references: Sequence[str], *, since: datetime | None = None) -> list[RemoteTicket]:
        """Every ticket that carries one of *references* (#6871), those created before *since* left out when it is
        given. Each system is searched its own way; a search that cannot be read whole raises, it never answers less.
        """
        ...

    async def create(self, draft: TicketDraft) -> RemoteTicket: ...

    async def update(self, key: str, draft: TicketDraft, *, status: str | None = None) -> RemoteTicket: ...

    async def comment(self, key: str, text: str) -> None: ...

    async def read_status(self, key: str) -> RemoteTicket: ...


@runtime_checkable
class OffersFields(Protocol):
    """An adapter whose project offers its own priorities, fields and assignable accounts to choose from."""

    async def allowed_priorities(self, issue_type: str) -> list[str] | None: ...

    async def field_options(self, issue_type: str, field_ids: Sequence[str] = ()) -> dict[str, Any] | None: ...

    async def assignable_users(self, query: str = "", account_id: str = "") -> list[dict[str, str]] | None: ...


@runtime_checkable
class KeepsLabels(Protocol):
    """An adapter whose tickets carry labels, on which releases before #6871 wrote one per case.

    A system that also keeps a list of the labels in use offers ``drop_labels(key, names)``: it deletes from that list
    the ones no ticket carries any more.
    """

    async def read_labels(self, key: str) -> list[str]: ...

    async def read_body(self, key: str) -> RemoteBody: ...

    async def add_labels(self, key: str, labels: Sequence[str]) -> None: ...

    async def release_marks(self, key: str, left: Sequence[str], reference: str) -> None: ...


# --- Rules shared by the adapters ------------------------------------------------

#: The names of a ticket closed without the work done (#4935): a status or a resolution matching one maps to
#: ``cancelled`` before the system's own category, so a "Done" with resolution "Won't Do" is never ``done``.
_CANCEL_NAMES: tuple[str, ...] = (
    "cancel",
    "won't do",
    "won\u2019t do",
    "wont do",
    "reject",
    "declin",
    "duplicate",
)
#: What a status name says when nothing else maps it, in order: the first name that matches wins.
_NAME_STATUS: tuple[tuple[str, str], ...] = (
    *((needle, "cancelled") for needle in _CANCEL_NAMES),
    ("done", "done"),
    ("resolved", "done"),
    ("closed", "done"),
    ("complete", "done"),
    ("progress", "in_progress"),
    ("hold", "in_progress"),
    ("review", "in_progress"),
)


def is_cancel_name(name: str) -> bool:
    """Whether a status or resolution *name* says the ticket was closed without the work done (#4935)."""
    lowered = (name or "").strip().lower()
    return bool(lowered) and any(needle in lowered for needle in _CANCEL_NAMES)


def map_status(
    name: str,
    *,
    status_map: Mapping[str, str] | None = None,
    category: str = "",
    categories: Mapping[str, str] | None = None,
    states: Mapping[str, str] | None = None,
    resolution: str = "",
    resolution_map: Mapping[str, str] | None = None,
) -> str:
    """The case ticket status of a system status *name*: the customer maps, then the cancel names, then the
    category, then the name.

    *categories* maps the system's own status *category*, *states* its status codes, each to a case
    ticket status: a system without them is read by the name alone. *resolution* (#4935) is read by
    ``resolution_map`` after ``status_map``; a resolution named like Won't Do, Cancelled, Declined or
    Duplicate maps to ``cancelled`` unless the ticket's category is still open or in progress (a
    resolution left on an open ticket). A status named that way maps to ``cancelled`` whatever its category.
    """
    raw = (name or "").strip()
    for key, value in (status_map or {}).items():
        if key.strip().lower() == raw.lower() and value in ticket_record.TICKET_STATUSES:
            return value
    by_category = (categories or {}).get(category, "")
    closed = by_category not in ("open", "in_progress")
    resolved = (resolution or "").strip()
    if resolved and closed:
        for key, value in (resolution_map or {}).items():
            if key.strip().lower() == resolved.lower() and value in ticket_record.TICKET_STATUSES:
                return value
    if is_cancel_name(raw) or (closed and is_cancel_name(resolved)):
        return "cancelled"
    if by_category:
        return by_category
    if states and raw in states:
        return states[raw]
    lowered = raw.lower()
    for needle, status in _NAME_STATUS:
        if needle in lowered:
            return status
    return "open"


def unsent_priority_reason(draft: TicketDraft) -> str:
    """Why *draft* carries no priority to send (pure, #5645), ``""`` when it carries one."""
    if draft.priority:
        return ""
    if not draft.severity:
        return "the case has no severity and no shown priority to derive one from"
    return f"no priority is mapped for the severity {draft.severity}"


_PLAIN_LINK = re.compile(r"\[((?:\\.|[^\]\\\n])+)\]\((https?://[^)\s]+)\)")
_ESCAPED = re.compile(r"\\([\[\]\\])")
_PLAIN_HEADING = re.compile(r"^#{1,6}\s+(.*)$")


def markdown_to_plain(text: str) -> str:
    """A ticket body or comment as plain text (#5688), for a tracker whose field is not rich text.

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


# --- What a system declares --------------------------------------------------------

#: Connects the ticket behaviour being checked: its adapter, or the reason there is none.
Connect = Callable[[], Awaitable[TicketingAdapter | str]]


class TicketingProvider:
    """What one ticketing system declares to the sync. Every default is the answer of a system that says nothing."""

    #: The integration provider key.
    key: ClassVar[str] = ""
    #: The name of the system in a sentence an agent or a person reads.
    name: ClassVar[str] = "ticketing"
    #: The description length the system takes (#4801); only the steps are cut to fit.
    description_limit: int = DESCRIPTION_LIMIT
    #: The comment length the system takes (#6870).
    comment_limit: int = COMMENT_LIMIT
    #: The longest title the system takes, cut before it is compared with the one last written (#6695).
    title_limit: int = TITLE_LIMIT
    #: Whether a ticket has a priority at all (#5645): without one there is nothing to report unsent.
    has_priority: bool = True
    #: The priority sent per case severity, overridden by ``TicketingSync.priority_map``.
    default_priorities: Mapping[str, str] = {}
    #: The kind of ticket opened when the settings name none (``TicketingSync.record_type``).
    default_record_type: str = ""
    #: The fix codes the system adds to :data:`SHARED_FIX_CODES`.
    fix_codes: tuple[str, ...] = ()
    #: The code of each reason its :meth:`adapter_of` answers, for the Settings card (#4899).
    reason_codes: Mapping[str, str] = {}
    #: Whether a draft carries the ``field_map`` values and the ``assignee`` of the settings (#4483).
    takes_mapped_fields: bool = False
    #: Whether the stored assignee is already the name people know the account by (#5394): no lookup needed.
    assignee_is_name: bool = False
    #: Whether the reference lives in a field of its own that people do not write (#6871), so that a ticket carrying
    #: it proves the sync opened it. A label or a line of the description can be typed by anyone: it proves nothing.
    private_reference: bool = False
    #: Whether every ticket key of the system names its repository (:meth:`repository_of_key`), so a key that
    #: names none is never one of its tickets.
    keys_name_repository: bool = False

    async def adapter_of(
        self, integration: Any, token: str, target: Any, *, repository: str = ""
    ) -> TicketingAdapter | str:
        """The adapter of the ticket behaviour *target*, or the reason there is none (shown on the case).

        *repository* is the one a finding names, for a system that files a ticket in it.
        """
        raise NotImplementedError

    def inbound_status(self, name: str, *, category: str = "", resolution: str = "", sync: Any = None) -> str:
        """The case ticket status of a status an event carried, read like a pull with the settings' maps."""
        return map_status(name, category=category, resolution=resolution, **sync_maps(sync))

    def key_in(self, reference: str) -> str:
        """The ticket key a URL or a key of this system names (#5541), ``""`` when it names none."""
        return ""

    def repository_of_key(self, key: str) -> str:
        """The repository a ticket *key* names, ``""`` when keys of this system name none (#5153)."""
        return ""

    def destination(self, target: Any) -> tuple[str, str]:
        """The settings field saying where tickets are opened and its value, the value ``""`` when there is none."""
        return "project", str(getattr(target, "project", "") or "").strip()

    async def settings_problem(self, target: Any, connect: Connect) -> dict[str, str] | None:
        """Why the settings of the ticket behaviour *target* cannot be saved, or ``None``.

        *connect* reads its credential: called only when a setting has to be checked on the system.
        """
        return None

    def is_api_link(self, url: str | None) -> bool:
        """Whether *url* is a ticket link of this system's API, which a person cannot open (#3924)."""
        return False

    def person_link(self, url: str | None, integration: Any) -> str | None:
        """The link a person opens for the API link *url*, ``None`` when *integration* does not tell it."""
        return None


def sync_maps(sync: Any) -> dict[str, dict[str, str]]:
    """The customer's ``status_map`` and ``resolution_map`` of the settings *sync*, as :func:`map_status` takes them."""
    return {
        "status_map": dict(getattr(sync, "status_map", {}) or {}),
        "resolution_map": dict(getattr(sync, "resolution_map", {}) or {}),
    }


@functools.cache
def _declared(module: str) -> TicketingProvider:
    found: TicketingProvider = importlib.import_module(module).TICKETING
    return found


def ticketing_providers() -> dict[str, TicketingProvider]:
    """Every system a ticket behaviour may name, by provider key, sorted."""
    from app.integrations.ticketing import ticketing_modules
    from app.services import integration_tools  # noqa: F401  # imports every provider package, which registers

    return {key: _declared(module) for key, module in sorted(ticketing_modules().items())}


def ticketing_provider(key: object) -> TicketingProvider:
    """What the system *key* declares; the defaults of :class:`TicketingProvider` for one that declares nothing."""
    return ticketing_providers().get(str(key or "")) or TicketingProvider()


def fix_codes() -> frozenset[str]:
    """Every stable fix code a sync failure may name: the shared ones and those the systems declare."""
    return frozenset({*SHARED_FIX_CODES, *(code for p in ticketing_providers().values() for code in p.fix_codes)})
