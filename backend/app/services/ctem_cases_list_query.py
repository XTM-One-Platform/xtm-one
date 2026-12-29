# SPDX-License-Identifier: Apache-2.0

"""The Cases list as the server pages it (#6141): scope, toggles, facets, search, sort, groups and counts.

The Cases list read every case of the viewer (``readAllCtemCases``: pages of 200 in parallel, about
2.4 KB a row) and filtered, counted, sorted and paged them in the browser: on a deployment of 1,328
cases (39 open) the default Open scope of 25 rows downloaded 3 MB in 7 requests and pinned the
database primary. The list now sends its state (``scope``, ``toggle``, ``f`` filters, ``q``,
``sort``, ``order``, ``group``) and receives one page with the counts its chips, its Filters panel
and its group headers draw, computed here over the whole read.

Pure: the rows are the list rows of :func:`app.services.ctem_cases_view.list_for_viewer`, with the
fields the case history gives (``phase``, ``opened_by``, ``waiting_on``, ``stalled_since``,
``next_check``, ``evidence_read``) added by the route for the rows that need them. Every definition
mirrors the list's own (``frontend/src/pages/xtm-one/ctem/cases-quick-filters.ts``, ``cases-due.ts``,
``cases-created-range.ts``, ``cases-grouping.ts``), so a chip count and the rows it opens agree.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from app.models.ctem_case import CASE_STATES, OPEN_STATES
from app.services.ctem.core.check_results import VERSION_REMEDIATIONS
from app.services.ctem_case_due import deadline_of
from app.services.ctem_case_version_history import counted_from_issues
from app.services.ctem_scoring import STAGE_KEYS

#: The scope chips (``?state=``), the link-only scope ``in_work`` (#4492), and one status a link names.
SCOPE_CHIPS: tuple[str, ...] = ("open", "waiting_decision", "closed", "all")
LINK_SCOPES: tuple[str, ...] = ("in_work",)
#: The toggles, combinable with the scope and with each other (``?c_quick=``).
TOGGLES: tuple[str, ...] = ("mine", "unassigned", "overdue", "critical_high")
#: The list's filters (its Filters panel), by key.
FACETS: tuple[str, ...] = (
    "status",
    "phase",
    "priority",
    "opened_by",
    "signal_type",
    "owner",
    "due",
    "waits_on",
    "primary_assets",
    "kev",
    "created",
)
#: The filters whose values come from the case history, read by the route only when needed.
HISTORY_FACETS: frozenset[str] = frozenset({"phase", "opened_by", "waits_on"})
#: The list's sortable columns.
SORTS: tuple[str, ...] = (
    "priority",
    "fix",
    "issues",
    "primary_assets",
    "kev",
    "assets",
    "signals",
    "owner",
    "due",
    "created",
    "age",
    "last_change",
    "state",
    "waits_on",
)
#: The sorts whose values come from the case history.
HISTORY_SORTS: frozenset[str] = frozenset({"waits_on"})
#: The groupings (``?c_group=``).
GROUPS: tuple[str, ...] = ("owner", "state", "phase", "priority", "fix_family")
#: The groupings whose values come from the case history.
HISTORY_GROUPS: frozenset[str] = frozenset({"phase"})
#: What the Kanban lays its columns out by (``?columns=``): status or CTEM phase.
KANBAN_COLUMNS: tuple[str, ...] = ("state", "phase")

#: How far ahead an accepted risk counts as expiring (``EXPIRING_DAYS`` in cases-due.ts).
EXPIRING_DAYS = 14
#: The Created ranges, most recent first (``CASE_CREATED_RANGES``): days back from now.
_CREATED_RANGES: tuple[tuple[str, int], ...] = (("7d", 7), ("30d", 30), ("90d", 90))
_PRIORITY_RANK = {"critical": 4, "high": 3, "medium": 2, "low": 1}
#: The CTEM phases in their order (``CTEM_STAGE_KEYS``); a case with no phase yet (``NO_PHASE``) is last.
PHASES: tuple[str, ...] = tuple(STAGE_KEYS)
NO_PHASE = ""
NO_SIGNAL = "none"


def is_scope(value: str) -> bool:
    """Whether *value* is a scope the list understands."""
    return value in SCOPE_CHIPS or value in LINK_SCOPES or value in CASE_STATES


def in_scope(scope: str, row: dict[str, Any]) -> bool:
    """Whether the case is in the scope (``inCaseScope``)."""
    state = row.get("state")
    if scope == "all":
        return True
    if scope == "open":
        return state in OPEN_STATES
    if scope == "in_work":
        return state in OPEN_STATES and state != "waiting_decision"
    if scope == "closed":
        return state in ("resolved", "accepted_risk")
    return state == scope


def _parse(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def due_flags(row: dict[str, Any], now: datetime) -> list[str]:
    """``overdue`` (an open case past its deadline) and ``expiring`` (an accepted risk ending soon): ``caseDueFlags``.

    The deadline is the earlier of the SLA that runs and the due date someone chose (#6869,
    ``ctem_case_due.deadline_of``). An unproven case's SLA is indicative (#4312): it never counts.
    """
    flags: list[str] = []
    deadline = deadline_of(
        due=_parse(row.get("due_at")),
        source=row.get("due_source"),
        sla=_parse(row.get("sla_due_at")) or _parse(row.get("sla_breached_at")),
        provisional=bool(row.get("sla_provisional")),
    )
    if row.get("state") in OPEN_STATES and deadline is not None and deadline <= now:
        flags.append("overdue")
    until = _parse(row.get("accepted_until"))
    if (
        row.get("state") == "accepted_risk"
        and until is not None
        and now <= until <= now + timedelta(days=EXPIRING_DAYS)
    ):
        flags.append("expiring")
    return flags


def opened_at(row: dict[str, Any]) -> Any:
    """The date a case started: its creation, else its oldest issue (``caseOpenedAt``)."""
    return row.get("created_at") or row.get("first_seen_at") or None


def created_ranges(row: dict[str, Any], now: datetime) -> list[str]:
    """The Created ranges of a case; the ranges nest, a case older than 90 days is ``older`` alone."""
    opened = _parse(opened_at(row))
    if opened is None:
        return []
    age = max(timedelta(0), now - opened)
    ranges = [key for key, days in _CREATED_RANGES if age <= timedelta(days=days)]
    return ranges or ["older"]


def is_stalled(row: dict[str, Any]) -> bool:
    """An open case the sweep found waiting on nobody (``isStalledCase``)."""
    return bool(row.get("stalled_since")) and row.get("state") in OPEN_STATES


def wait_facet(row: dict[str, Any]) -> list[str]:
    """Whom an open case waits on: ``person``, ``time``, ``nobody`` (``caseWaitFacet``)."""
    found: list[str] = []
    if row.get("state") == "waiting_decision" and row.get("waiting_on"):
        found.append("person")
    check = row.get("next_check") or {}
    if isinstance(check, dict) and check.get("due_at") and row.get("state") in OPEN_STATES:
        found.append("time")
    if not found and is_stalled(row):
        found.append("nobody")
    return found


def facet_values(key: str, row: dict[str, Any], now: datetime) -> list[str]:
    """The values one case has for one filter of the list (the ``values`` of each filter in CtemCases.tsx)."""
    if key == "status":
        return [str(row.get("state"))]
    if key == "phase":
        return [str(row["phase"])] if row.get("phase") else []
    if key == "priority":
        return [str(row.get("priority"))]
    if key == "opened_by":
        return [str(row["opened_by"])] if row.get("opened_by") else []
    if key == "signal_type":
        types = [str(t) for t in row.get("signal_types") or []]
        return types or [NO_SIGNAL]
    if key == "owner":
        return ["assigned" if row.get("owner_user_id") or row.get("owner_group_id") else "unassigned"]
    if key == "due":
        return due_flags(row, now)
    if key == "waits_on":
        return wait_facet(row)
    if key in ("primary_assets", "kev"):
        count = row.get("primary_asset_count" if key == "primary_assets" else "kev_count")
        return [] if count is None else ["yes" if count > 0 else "no"]
    if key == "created":
        return created_ranges(row, now)
    return []


def passes_toggle(toggle: str, row: dict[str, Any], now: datetime, me: str | None, my_teams: Iterable[str]) -> bool:
    """Whether the case passes one toggle (``passesCaseToggle``)."""
    if toggle == "mine":
        team = row.get("owner_group_id")
        return (me is not None and row.get("owner_user_id") == me) or (bool(team) and team in set(my_teams))
    if toggle == "unassigned":
        return not row.get("owner_user_id") and not row.get("owner_group_id")
    if toggle == "overdue":
        return "overdue" in due_flags(row, now)
    return row.get("priority") in ("critical", "high")


@dataclass(frozen=True)
class ListQuery:
    """The state of the Cases list, as its URL holds it."""

    scope: str = "open"
    toggles: tuple[str, ...] = ()
    filters: dict[str, tuple[str, ...]] = field(default_factory=dict)
    q: str = ""
    sort: str = "last_change"
    order: str = "desc"
    group: str | None = None
    me: str | None = None
    my_teams: tuple[str, ...] = ()
    #: The Kanban's columns (``state`` or ``phase``): every match counted per column, the order kept.
    columns: str | None = None

    def needs_history(self) -> bool:
        """Whether a filter, the sort, the grouping or the Kanban's columns read the case history."""
        return (
            any(key in HISTORY_FACETS and values for key, values in self.filters.items())
            or self.sort in HISTORY_SORTS
            or (self.group or "") in HISTORY_GROUPS
            or (self.columns or "") in HISTORY_GROUPS
        )


def replace_viewer(query: ListQuery, me: str | None, my_teams: Iterable[str]) -> ListQuery:
    """*query* for one viewer: "Mine" keeps the cases they or one of their teams own (#5271)."""
    return replace(query, me=me, my_teams=tuple(str(t) for t in my_teams))


def parse_filters(raw: Iterable[str] | None) -> dict[str, tuple[str, ...]]:
    """``key:value`` pairs (repeatable ``f``) to the values per filter key; unknown keys raise ``ValueError``."""
    out: dict[str, list[str]] = {}
    for item in raw or []:
        key, sep, value = str(item).partition(":")
        key, value = key.strip(), value.strip()
        if not sep or not value:
            raise ValueError(f"filter {item!r}: key:value")
        if key not in FACETS:
            raise ValueError(f"unknown filter {key!r}")
        out.setdefault(key, [])
        if value not in out[key]:
            out[key].append(value)
    return {key: tuple(values) for key, values in out.items()}


def matches_search(row: dict[str, Any], q: str) -> bool:
    """Every word of *q* in the fix, the product or the version, case-insensitively (``matchesSearch``)."""
    words = q.lower().split()
    if not words:
        return True
    haystack = " \x00 ".join(
        str(row.get(f) or "") for f in ("title", "product_label", "fixed_version") if row.get(f)
    ).lower()
    return all(word in haystack for word in words)


def _passes_filters(
    row: dict[str, Any], filters: dict[str, tuple[str, ...]], now: datetime, skip: str | None = None
) -> bool:
    for key, wanted in filters.items():
        if key == skip or not wanted:
            continue
        if not set(facet_values(key, row, now)) & set(wanted):
            return False
    return True


def quick_filtered(
    rows: Sequence[dict[str, Any]],
    query: ListQuery,
    now: datetime,
    scope: str | None = None,
    toggles: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """The rows a scope and a toggle set keep (``applyCaseQuickFilters``)."""
    sc = query.scope if scope is None else scope
    tg = tuple(query.toggles if toggles is None else toggles)
    return [r for r in rows if in_scope(sc, r) and all(passes_toggle(t, r, now, query.me, query.my_teams) for t in tg)]


def chip_counts(rows: Sequence[dict[str, Any]], query: ListQuery, now: datetime) -> dict[str, int]:
    """The count each chip shows: a scope under the active toggles, a toggle added to them; demo copies in none."""
    counted = [r for r in rows if not r.get("demo")]
    out: dict[str, int] = {}
    for chip in SCOPE_CHIPS:
        out[chip] = len(quick_filtered(counted, query, now, scope=chip))
    for toggle in TOGGLES:
        added = query.toggles if toggle in query.toggles else (*query.toggles, toggle)
        out[toggle] = len(quick_filtered(counted, query, now, toggles=added))
    return out


def facet_counts(
    rows: Sequence[dict[str, Any]], query: ListQuery, now: datetime, keys: Iterable[str] = FACETS
) -> dict[str, dict[str, int]]:
    """Per filter, the count of each value over the searched rows the other filters keep (``facetValueCounts``)."""
    out: dict[str, dict[str, int]] = {}
    for key in keys:
        tally: dict[str, int] = {}
        for row in rows:
            if not _passes_filters(row, query.filters, now, skip=key):
                continue
            for value in set(facet_values(key, row, now)):
                tally[value] = tally.get(value, 0) + 1
        out[key] = tally
    return out


def _owner_key(row: dict[str, Any], names: dict[str, str]) -> str:
    team, person = row.get("owner_group_id"), row.get("owner_user_id")
    return (names.get(str(team)) if team else None) or (names.get(str(person)) if person else None) or ""


def _wait_sort(row: dict[str, Any]) -> str:
    if row.get("state") == "waiting_decision":
        return str((row.get("waiting_on") or {}).get("since") or "")
    read = row.get("evidence_read")
    if isinstance(read, dict) and read:
        return str(read.get("next_try_at") or "")
    check = row.get("next_check")
    if isinstance(check, dict) and check.get("due_at"):
        return str(check["due_at"])
    return str(row.get("stalled_since") or "") if is_stalled(row) else ""


def assets_shown(row: dict[str, Any]) -> int | None:
    """The devices the Assets column sorts by (``caseAssets``, #7240): the open ones where the case closes them one by one.

    An open case no version closes, counted from its issues; any other row keeps its ``asset_count``. The rows are
    sorted before the page gets its ``asset_count_source``, so the same condition is read from the row itself.
    """
    left, total = row.get("open_asset_count"), row.get("asset_count")
    by_device = (
        row.get("state") in OPEN_STATES
        and row.get("remediation_kind") not in VERSION_REMEDIATIONS
        and counted_from_issues(row)
    )
    return left if by_device and left is not None else total


def sort_value(key: str, row: dict[str, Any], now: datetime, names: dict[str, str]) -> Any:
    """The value one column sorts a case by (each column's ``sortValue``); ``None`` or ``""`` is empty."""
    if key == "priority":
        return _PRIORITY_RANK.get(str(row.get("priority")), 0)
    if key == "fix":
        return str(row.get("title") or "").lower()
    if key == "issues":
        return row.get("open_issue_count")
    if key == "primary_assets":
        return row.get("primary_asset_count")
    if key == "kev":
        return row.get("kev_count")
    if key == "assets":
        return assets_shown(row)
    if key == "signals":
        return row.get("signal_count") or 0
    if key == "owner":
        return _owner_key(row, names).lower()
    if key == "due":
        return str(row.get("due_at") or "")
    if key == "created":
        return str(opened_at(row) or "")
    if key == "age":
        opened = _parse(opened_at(row))
        return -1 if opened is None else max(0, (now - opened).days)
    if key == "last_change":
        return str(row.get("updated_at") or row.get("state_since") or "")
    if key == "state":
        state = row.get("state")
        return CASE_STATES.index(state) if state in CASE_STATES else -1
    if key == "waits_on":
        return _wait_sort(row)
    return None


def _empty(value: Any) -> bool:
    return value is None or value == ""


def sort_rows(
    rows: Sequence[dict[str, Any]], key: str, order: str, now: datetime, names: dict[str, str]
) -> list[dict[str, Any]]:
    """*rows* by one column, stable, empty values last in both directions (``sortRows``)."""
    valued = [(sort_value(key, r, now, names), i, r) for i, r in enumerate(rows)]
    filled = [item for item in valued if not _empty(item[0])]
    empty = [item for item in valued if _empty(item[0])]
    filled.sort(key=lambda item: (item[0], item[1]))
    if order == "desc":
        # Reversed on the value alone: ties keep the incoming order.
        filled.sort(key=lambda item: item[0], reverse=True)
    return [r for _v, _i, r in filled] + [r for _v, _i, r in empty]


def group_value(group: str, row: dict[str, Any]) -> str:
    """The group of a case (``caseGroupValue``); an unowned case is ``""``."""
    if group == "owner":
        return str(row.get("owner_group_id") or row.get("owner_user_id") or "")
    if group == "state":
        return str(row.get("state"))
    if group == "phase":
        return str(row.get("phase") or NO_PHASE)
    if group == "priority":
        return str(row.get("priority"))
    return str(row.get("remediation_kind") or "")


def _group_rank(group: str) -> Callable[[str], int]:
    if group == "state":
        return lambda v: CASE_STATES.index(v) if v in CASE_STATES else len(CASE_STATES)
    if group == "phase":
        return lambda v: PHASES.index(v) if v in PHASES else len(PHASES)
    if group == "priority":
        return lambda v: -_PRIORITY_RANK.get(v, 0)
    if group == "owner":
        return lambda v: 1 if v == "" else 0
    return lambda _v: 0


def grouped(rows: Sequence[dict[str, Any]], group: str) -> list[dict[str, Any]]:
    """The rows of one group together, in the group order, the sort kept inside each (``groupRows``)."""
    rank = _group_rank(group)
    keyed = [(rank(group_value(group, r)), group_value(group, r), i, r) for i, r in enumerate(rows)]
    keyed.sort(key=lambda item: (item[0], item[1], item[2]))
    return [r for *_rest, r in keyed]


def group_counts(rows: Sequence[dict[str, Any]], group: str) -> dict[str, int]:
    """The rows of each group over every page: the group header's count."""
    out: dict[str, int] = {}
    for row in rows:
        value = group_value(group, row)
        out[value] = out.get(value, 0) + 1
    return out


@dataclass
class ListAnswer:
    """What the list draws: the matching rows in order, their total and every count."""

    rows: list[dict[str, Any]]
    chip_counts: dict[str, int]
    facet_counts: dict[str, dict[str, int]]
    group_counts: dict[str, int] | None
    #: Every match per Kanban column (UX r1 B1 on #6147): the board holds one page, its headers count all.
    column_counts: dict[str, int] | None = None


def answer(
    rows: Sequence[dict[str, Any]],
    query: ListQuery,
    now: datetime,
    names: dict[str, str] | None = None,
    *,
    history_read: bool = True,
    chips_from: Sequence[dict[str, Any]] | None = None,
) -> ListAnswer:
    """The ordered matches of *query* over *rows* with the chip, facet and group counts.

    *history_read* False: the rows carry no history fields, so the history filters are left out of the
    facet counts (their values would all be empty) instead of counted as zero. *chips_from*: the whole
    read the chips count over, when *rows* is already narrowed to the scope (the chips count other scopes).
    """
    names = names or {}
    scoped = quick_filtered(rows, query, now)
    searched = [r for r in scoped if matches_search(r, query.q)]
    keys = FACETS if history_read else tuple(k for k in FACETS if k not in HISTORY_FACETS)
    facets = facet_counts(searched, query, now, keys)
    matched = [r for r in searched if _passes_filters(r, query.filters, now)]
    ordered = sort_rows(matched, query.sort, query.order, now, names)
    groups = None
    if query.group in GROUPS:
        ordered = grouped(ordered, query.group)
        groups = group_counts(ordered, query.group)
    columns = group_counts(ordered, query.columns) if query.columns in KANBAN_COLUMNS else None
    chips = chip_counts(rows if chips_from is None else chips_from, query, now)
    return ListAnswer(rows=ordered, chip_counts=chips, facet_counts=facets, group_counts=groups, column_counts=columns)
