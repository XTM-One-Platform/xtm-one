# SPDX-License-Identifier: Apache-2.0

"""#6744: the accepted risks as a person or an agent reads them: rows, filters, counts and the choices of each filter.

The entries of an organization and vertical are read whole, then filtered, sorted and paged here, as the case list is.
An entry of a case the reader does not see is left out and counted (``hidden``).
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_accepted_risk import CtemAcceptedRisk
from app.services.ctem.assets.case_devices import SIGNAL_SOURCE
from app.services.ctem.risks import accepted_risks as ledger

if TYPE_CHECKING:
    from app.services.ctem.risks.decision_subject import Member

#: An entry that ends within this many days is ending soon.
SOON_DAYS = 14
#: The names a row lists; the detail lists every one.
NAMES_SHOWN = 5
#: The filters with a list of choices, each the field of :func:`row_of` it reads.
CHOICES: Mapping[str, str] = {
    "status": "status",
    "via": "accepted_via",
    "origin": "origin",
    "reason_source": "reason_source",
    "covers": "covers_kind",
    "priority": "priority",
    "reported": "reported",
    "changed_by": "changed_by",
    "primary_asset": "primary_asset",
}
#: The filters that name a person, a team, a product or a subject: the choices come from the entries.
LISTED: Mapping[str, str] = {
    "accepted_by": "accepted_by",
    "owner": "owner",
    "subject": "subject_kinds",
    "product": "products",
}
#: The yes or no filters: the field each reads; ``None`` is ``unknown``, never ``no``.
FLAGS: Mapping[str, str] = {"known_exploited": "known_exploited", "soon": "ending_soon", "held": "signals_held"}
#: The filters on a date, each with its choices in order: within so many days.
ENDS: tuple[str, ...] = ("14", "30", "90", "later", "none")
ACCEPTED: tuple[str, ...] = ("7", "30", "90", "older", "unknown")
#: What the list can be grouped by; the month is the one it ends in.
GROUPS: tuple[str, ...] = ("accepted_by", "origin", "product", "month")
SORTS: tuple[str, ...] = (
    "expires_at", "accepted_at", "title", "status", "signals_held", "cvss", "epss", "updated_at", "priority",
)  # fmt: skip
_PRIORITY = {"P1": 0, "P2": 1, "P3": 2, "P4": 3}


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def covers_of(items: Sequence[ledger.Item]) -> dict[str, Any]:
    """Where *items* apply: ``{kind, count, names}``; ``everywhere`` wins, then a group or asset, then devices (pure)."""
    names = list(dict.fromkeys(name for item in items for name in item.devices.names))
    kinds = {item.where for item in items}
    order = (ledger.EVERYWHERE, ledger.PLACE, ledger.DEVICES)
    return {"kind": next((k for k in order if k in kinds), ledger.NO_DEVICE), "count": len(names), "names": names}


def subject_kinds(items: Sequence[ledger.Item]) -> list[str]:
    """The kinds of subject *items* accept: ``flaw``, ``named`` (a product or a finding) or a signal's own (pure)."""
    kinds = {"flaw"} if any(item.cves for item in items) else set()
    if not kinds:
        kinds = {kind for item in items for kind, _ in item.subjects}
    return sorted(kinds or {"flaw"})


def products_of(items: Sequence[ledger.Item], case: Any) -> list[str]:
    """The product of the *case*, else the products and findings a person named (pure)."""
    if label := getattr(case, "product_label", None):
        return [str(label)]
    return sorted({ref for item in items for kind, ref in item.subjects if kind == ledger.NAMED})


def exploited_flags(issues: Iterable[Any], cves: Collection[str]) -> dict[str, bool]:
    """Which of *cves* are known exploited, from the facts the case page counts; one not read is left out (#6840, pure).

    *issues* are those the reader's view holds (``ctem_cases_view.kev_count``, ``facts_unread``). A source issue that
    carries no score of its flaw did not read its facts: its flag is not a "no".
    """
    read: dict[str, bool] = {}
    for issue in issues:
        if issue.source == SIGNAL_SOURCE:
            named = {cve.upper() for cve in issue.cves} - {cve.upper() for cve in issue.unknown_cves}
            flagged = {cve.upper() for cve in issue.kev_cves}
        else:
            named = {issue.cve.upper()} if issue.cve else set()
            flagged = named if issue.kev else set()
            if issue.cvss is None and issue.epss is None:
                named = flagged
        for cve in (named | flagged) & set(cves):
            read[cve] = read.get(cve, False) or cve in flagged
    return read


def known_exploited(row: CtemAcceptedRisk, items: Sequence[ledger.Item], flags: Mapping[str, bool]) -> bool | None:
    """Whether a flaw *row* covers is known exploited now, ``None`` when it was not read (#6840, pure).

    For the page alone. What the entry holds follows ``facts``, what was known when it was accepted, whose ``kev`` is
    ``False`` also when nobody read it: only its ``True`` is shown.
    """
    cves = {cve for item in items for cve in item.cves}
    if (row.facts or {}).get("kev") or any(flags.get(cve) for cve in cves):
        return True
    # A product or a finding covers flaws nobody listed.
    if any(kind == ledger.NAMED for item in items for kind, _ in item.subjects):
        return None
    return False if cves and cves <= flags.keys() else None


def _changed_by(line: Mapping[str, Any], agents: Collection[uuid.UUID]) -> str:
    actor = ledger.person_id(line.get("actor"))
    return "platform" if actor is None else "agent" if actor in agents else "person"


def holder() -> Any:
    """The key a held signal is counted under: the entry that ends first, or the case of a hold before the ledger."""
    from app.models.ctem_signal import CtemSignal

    params = CtemSignal.decision["reason_params"]
    return func.coalesce(params["entry_id"].astext, params["case_id"].astext)


def holder_keys(rows: Iterable[CtemAcceptedRisk]) -> list[str]:
    """The values :func:`holder` takes for the signals *rows* hold (pure)."""
    return [str(key) for row in rows for key in (row.id, row.case_id) if key]


async def signals_held(db: AsyncSession, organization_id: uuid.UUID) -> Counter[str]:
    """How many signals each entry holds, by its id; a signal several entries hold counts on the first to end.

    A signal held before the ledger names its case alone: it is counted under that case's id.
    """
    from app.models.ctem_signal import ACCEPTED_HOLD_WHERE, CtemSignal

    key_of = holder()
    query = (
        select(key_of, func.count())
        .where(CtemSignal.organization_id == organization_id, text(ACCEPTED_HOLD_WHERE))
        .group_by(key_of)
    )
    return Counter({str(key): int(count) for key, count in (await db.execute(query)).tuples() if key})


async def held_page(
    db: AsyncSession,
    row: CtemAcceptedRisk,
    *,
    limit: int,
    offset: int = 0,
    search: str = "",
    sort: str = "last_seen_at",
    order: str = "desc",
) -> tuple[list[dict[str, Any]], int]:
    """One page of the signals *row* holds, as :func:`signals_held` counts them, and how many match *search*."""
    from app.models.ctem_signal import ACCEPTED_HOLD_WHERE, CtemSignal

    where = [
        CtemSignal.organization_id == row.organization_id,
        text(ACCEPTED_HOLD_WHERE),
        holder().in_(holder_keys([row])),
    ]
    if search.strip():
        where.append(CtemSignal.subject_ref.icontains(search.strip(), autoescape=True))
    column = {"subject_ref": CtemSignal.subject_ref, "subject_kind": CtemSignal.subject_kind}.get(
        sort, CtemSignal.last_seen_at
    )
    query = (
        select(CtemSignal.id, CtemSignal.subject_kind, CtemSignal.subject_ref, CtemSignal.last_seen_at)
        .where(*where)
        .order_by(column.asc() if order == "asc" else column.desc(), CtemSignal.id)
        .offset(offset)
        .limit(limit)
    )
    total = int((await db.execute(select(func.count()).select_from(CtemSignal).where(*where))).scalar_one())
    return [
        {"id": str(key), "subject_kind": kind, "subject_ref": ref, "last_seen_at": _iso(seen)}
        for key, kind, ref, seen in (await db.execute(query)).tuples()
    ], total


async def _names(
    db: AsyncSession, rows: Iterable[CtemAcceptedRisk]
) -> tuple[dict[uuid.UUID, str], frozenset[uuid.UUID]]:
    """The names of the people, teams and agents *rows* name, and which of them are agents."""
    from app.models.agent import Agent
    from app.models.group import Group
    from app.models.user import User

    people, teams = set(), set()
    for row in rows:
        people |= {row.accepted_by_user_id, row.owner_user_id}
        people |= {ledger.person_id(line.get(key)) for line in row.history or [] for key in ("actor", "agent")}
        teams.add(row.owner_group_id)
    out: dict[uuid.UUID, str] = {}
    for column, key, wanted in ((User.full_name, User.id, people), (Group.name, Group.id, teams)):
        if ids := wanted - {None}:
            found = await db.execute(select(key, column).where(key.in_(ids)))
            out |= {held: str(name) for held, name in found.tuples() if name}
    if others := people - {None} - out.keys():
        found = await db.execute(select(Agent.id, Agent.name).where(Agent.id.in_(others)))
        agents = {held: str(name) for held, name in found.tuples()}
        return out | agents, frozenset(agents)
    return out, frozenset()


def row_of(
    row: CtemAcceptedRisk,
    *,
    names: Mapping[uuid.UUID, str],
    case: Any,
    open_items: tuple[int, int] | None,
    held: int,
    now: datetime,
    agents: Collection[uuid.UUID] = (),
    primary_asset: str = "unknown",
    flags: Mapping[str, bool] | None = None,
) -> dict[str, Any]:
    """One entry, with every name it covers; *case* is the row of its case and *open_items* its open and total items.

    *primary_asset*: whether an item of its case reaches a primary asset, ``yes``, ``no`` or ``unknown``. *flags*: what
    :func:`exploited_flags` read.
    """
    items = [ledger.item_of(raw) for raw in row.covers or []]
    facts = row.facts or {}
    cves = sorted({cve for item in items for cve in item.cves})
    covers = covers_of(items)
    last = (row.history or [{}])[-1]
    status = ledger.status_of(row, now)
    soon = row.expires_at is not None and row.expires_at <= now + timedelta(days=SOON_DAYS)
    owner = names.get(row.owner_user_id or row.owner_group_id or uuid.UUID(int=0)) or row.owner_name
    reported = "unknown" if open_items is None else "yes" if open_items[0] else "no"
    return {
        "id": str(row.id),
        "title": row.title,
        "cves": cves,
        # A signal's subject may be the flaw itself, in lower case: it is listed once.
        "subjects": sorted({ref for item in items for _, ref in item.subjects if ref and ref.upper() not in cves}),
        "subject_kinds": subject_kinds(items),
        "products": products_of(items, case),
        "primary_asset": primary_asset,
        "covers": covers,
        "covers_kind": covers["kind"],
        "priority": getattr(case, "severity", None),
        "known_exploited": known_exploited(row, items, flags or {}),
        "cvss": facts.get("cvss"),
        "epss": facts.get("epss"),
        "accepted_by": _party(row.accepted_by_user_id, names),
        "accepted_at": _iso(row.accepted_at),
        "accepted_via": row.accepted_via,
        "decision_item_id": str(row.decision_item_id) if row.decision_item_id else None,
        "reason": row.reason,
        "reason_source": row.reason_source,
        "owner": {"id": str(row.owner_user_id or row.owner_group_id or "") or None, "name": owner} if owner else None,
        "expires_at": _iso(row.expires_at),
        "status": status,
        "ending_soon": status == "active" and soon,
        "ended_at": _iso(row.ended_at),
        "end_reason": last.get("reason") if status == "ended" else None,
        "origin": row.origin,
        "case": {"id": str(case.id), "title": case.title, "state": case.state} if case is not None else None,
        "reported": reported,
        "reported_open": open_items[0] if open_items else None,
        "reported_total": open_items[1] if open_items else None,
        "signals_held": held if status == "active" else 0,
        "to_confirm": row.to_confirm or [],
        "changed_by": _changed_by(last, agents),
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


def _party(key: uuid.UUID | None, names: Mapping[uuid.UUID, str]) -> dict[str, Any] | None:
    return {"id": str(key), "name": names.get(key, "")} if key is not None else None


async def read_rows(
    db: AsyncSession,
    organization_id: uuid.UUID,
    vertical: str,
    *,
    now: datetime,
    sees: Any,
    only: uuid.UUID | None = None,
    view: Any = None,
) -> tuple[list[dict[str, Any]], int]:
    """The entries as rows, and how many are of a case the reader does not see (*sees* takes its member rows).

    *view*, the reader's own read of the sources, says what is still open there, what reaches a primary asset and which
    flaws are known exploited.
    """
    from app.models.ctem_case import CtemCase, CtemCaseIssue

    entries = [e for e in await ledger.rows_of(db, organization_id, vertical) if only is None or e.id == only]
    ids = {e.case_id for e in entries if e.case_id is not None}
    cases = {c.id: c for c in (await db.execute(select(CtemCase).where(CtemCase.id.in_(ids)))).scalars()} if ids else {}
    members: dict[uuid.UUID, list[Any]] = {}
    if ids:
        for member in (await db.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id.in_(ids)))).scalars():
            members.setdefault(member.case_id, []).append(member)
    shown = [e for e in entries if e.case_id is None or sees(members.get(e.case_id, []))]
    (names, agents), counts = await _names(db, shown), await signals_held(db, organization_id)
    cves = {cve for entry in shown for raw in entry.covers or [] for cve in ledger.item_of(raw).cves}
    flags = exploited_flags(view.issues.values(), cves) if view is not None else {}
    listed = {e.case_id: source_issues(members.get(e.case_id, [])) for e in shown if e.case_id is not None}
    by_source = await _closed_by_source(db, [m for issues in listed.values() for m in issues])
    out = []
    for entry in shown:
        case = cases.get(entry.case_id) if entry.case_id else None
        rows = members.get(entry.case_id, []) if entry.case_id else []
        issues = listed[entry.case_id] if entry.case_id else []
        open_items = (sum(1 for r in issues if is_open(r, view, by_source)), len(issues)) if issues else None
        held = counts[str(entry.id)] + (counts[str(entry.case_id)] if entry.case_id else 0)
        out.append(
            row_of(
                entry,
                names=names,
                case=case,
                open_items=open_items,
                held=held,
                now=now,
                agents=agents,
                primary_asset=_primary_asset(rows, view),
                flags=flags,
            )
        )
    return out, len(entries) - len(shown)


def source_issues(members: Sequence[Any]) -> list[Any]:
    """The issues of a case, each once: a signal beside them is the record of one, and counts only alone (pure)."""
    return [m for m in members if m.source != SIGNAL_SOURCE] or list(members)


async def _closed_by_source(db: AsyncSession, issues: Iterable[Any]) -> set[tuple[uuid.UUID, str]]:
    """Which signals of *issues* their source closed last, for :func:`is_open`: read once for the whole list."""
    from app.services.ctem.risks.close_reasons import source_closed

    closed = {(m.case_id, f"{m.source}:{m.external_id}") for m in issues if m.source == SIGNAL_SOURCE and not m.open}
    return await source_closed(db, closed) if closed else set()


def is_open(member: Any, view: Any, by_source: Collection[tuple[uuid.UUID, str]]) -> bool:
    """Whether the source still lists the issue *member* open: as *view* read it, else as the case last did (pure).

    The view holds every signal the reader may read, closed or not: a signal is open until its source closes it
    (*by_source*, #6882). One another module closed (an inventory proof, a retirement) may still be listed there.
    """
    key = f"{member.source}:{member.external_id}"
    read = view is not None and key in view.issues
    if read and key not in view.open_ids:
        return False
    if member.source == SIGNAL_SOURCE:
        return bool(member.open) or (member.case_id, key) not in by_source
    return read or bool(member.open)


def _primary_asset(members: Sequence[Any], view: Any) -> str:
    read = [] if view is None else [view.issues.get(f"{m.source}:{m.external_id}") for m in members]
    if not any(read):
        return "unknown"
    return "yes" if any(issue.primary_assets for issue in read if issue) else "no"


async def reported_items(db: AsyncSession, entry: CtemAcceptedRisk, view: Any) -> list[tuple[int, int] | None]:
    """For each line of :func:`lines_of`, how many of its source issues are still open and how many there are.

    The rule of the entry (:func:`source_issues`): on a case that has no source issue, a line reads the signals that
    name its flaw there. ``None`` for a line nothing names: whether it is still reported is not known.
    """
    from app.models.ctem_case import CtemCaseIssue
    from app.models.ctem_signal import CtemSignal
    from app.services.ctem.risks.decision_subject import member_of

    query = select(CtemCaseIssue).where(CtemCaseIssue.case_id == entry.case_id)
    members = list((await db.execute(query)).scalars()) if entry.case_id else []
    issues = source_issues(members)
    by_source = await _closed_by_source(db, issues)
    states = {f"{m.source}:{m.external_id}": is_open(m, view, by_source) for m in issues}
    alone = [key for m in issues if m.source == SIGNAL_SOURCE and (key := ledger.person_id(m.external_id))]
    found = (await db.execute(select(CtemSignal).where(CtemSignal.id.in_(alone)))).scalars() if alone else ()
    signals = [(f"{SIGNAL_SOURCE}:{signal.id}", member_of(signal)) for signal in found]
    covers = entry.covers or []
    out: list[tuple[int, int] | None] = []
    for line in lines_of(covers):
        named = {issue for index in line for issue in covers[index].get("issues") or []}
        items = [ledger.item_of(covers[index]) for index in line]
        named |= {key for key, member in signals if any(_is_about(member, item) for item in items)}
        known = [states[issue] for issue in named if issue in states]
        out.append((sum(known), len(known)) if known else None)
    return out


def _is_about(member: Member, item: ledger.Item) -> bool:
    """Whether the signal *member* is about something *item* covers, on one of its devices (pure)."""
    if not (member.cves & item.cves if member.cves else member.about in item.subjects):
        return False
    here, there = ({ledger.fold(name) for name in devices.names} for devices in (item.devices, member.devices))
    return item.where == ledger.EVERYWHERE or bool(here & there) or not (here or there)


def _within_line(item: ledger.Item, other: ledger.Item) -> bool:
    """Whether the line of *other* already says all of *item*: its flaws, its subjects and its devices (pure)."""
    names = {ledger.fold(name) for name in other.devices.names}
    if item.where != other.where or not {ledger.fold(name) for name in item.devices.names} <= names:
        return False
    if not (set(item.devices.ids) <= set(other.devices.ids) and item.cves <= other.cves):
        return False
    if not set(item.devices.addresses) <= set(other.devices.addresses) or bool(item.cves) != bool(other.cves):
        return False
    left = item.subjects - other.subjects
    if not item.cves:
        # A subject with no flaw is an acceptance of its own.
        return bool(item.subjects) and not left
    return all(ref.upper() in other.cves or (kind == "asset" and ledger.fold(ref) in names) for kind, ref in left)


def lines_of(covers: Sequence[Mapping[str, Any]]) -> list[list[int]]:
    """The lines *covers* is shown as, each the indexes of its rows, the one that says all first (#6840, pure).

    A row whose flaws and devices are all in another row is not shown apart. It stays stored: what is accepted, and
    what a change removes (``ctem_accepted_risk_edit.without``), are read on every row.
    """
    items = [ledger.item_of(raw) for raw in covers]
    named = [{ledger.fold(name) for name in item.devices.names} or {""} for item in items]
    by_name: dict[str, list[int]] = {}
    for index, names in enumerate(named):
        for name in names:
            by_name.setdefault(name, []).append(index)
    # Another row that says all of this one names each of its devices: the rarest one finds it.
    holders = [
        [
            other
            for other in min((by_name[name] for name in names), key=len)
            if other != index and _within_line(items[index], items[other])
        ]
        for index, names in enumerate(named)
    ]
    kept = [i for i, others in enumerate(holders) if all(i in holders[o] and i < o for o in others)]
    lines = {index: [index] for index in kept}
    for index, others in enumerate(holders):
        if index not in lines:
            lines[next(other for other in others if other in lines)].append(index)
    return list(lines.values())


def detail_of(entry: CtemAcceptedRisk, row: Mapping[str, Any], names: Mapping[uuid.UUID, str]) -> dict[str, Any]:
    """*row* with what the entry covers, by line (:func:`lines_of`), and its history with the names of who changed it."""

    def named(value: Any) -> str:
        return names.get(who, "") if (who := ledger.person_id(value)) else ""

    history = [
        {
            **line,
            "actor_name": named(line.get("actor")),
            **({"agent_name": named(line["agent"])} if line.get("agent") else {}),
        }
        for line in entry.history or []
    ]
    covers = entry.covers or []
    items = []
    for line in lines_of(covers):
        issues = sorted({issue for index in line for issue in covers[index].get("issues") or []})
        items.append({**covers[line[0]], **({"issues": issues} if issues else {})})
    return {**row, "items": items, "history": history, "revision": entry.updated_at.isoformat()}


async def names_in(db: AsyncSession, entry: CtemAcceptedRisk) -> dict[uuid.UUID, str]:
    return (await _names(db, [entry]))[0]


# ── filters ─────────────────────────────────────────────────────────────


def _keys_of(row: Mapping[str, Any], name: str) -> set[str]:
    """The values of the filter *name* on *row*."""
    if name in CHOICES:
        return {str(row[CHOICES[name]] or "unknown")}
    if name in FLAGS:
        said = row[FLAGS[name]]
        return {"unknown" if said is None else "yes" if said else "no"}
    value = row[LISTED[name]]
    if isinstance(value, list):
        return {str(v) for v in value} or {"unknown"}
    return {str((value or {}).get("id") or (value or {}).get("name") or "unknown")}


def matches(row: Mapping[str, Any], wanted: Mapping[str, Any], *, now: datetime) -> bool:
    """Whether *row* passes every filter of *wanted* (pure): OR inside one filter, AND between them."""
    for name in (*CHOICES, *LISTED):
        if (values := wanted.get(name)) and not set(values) & _keys_of(row, name):
            return False
    for name in FLAGS:
        said_yes = wanted.get(name)
        asked = {"yes" if said_yes else "no"} if isinstance(said_yes, bool) else set(said_yes or ())
        if asked and not asked & _keys_of(row, name):
            return False
    if (scope := wanted.get("scope")) and not _in_scope(row, scope):
        return False
    if (ends := wanted.get("ends")) and not any(_ends(row, choice, now) for choice in ends):
        return False
    if (since := wanted.get("accepted")) and not any(_accepted(row, choice, now) for choice in since):
        return False
    if (before := wanted.get("expires_before")) and not (row["expires_at"] and _day(row) < before):
        return False
    if (what := ledger.fold(wanted.get("what"))) and what not in map(ledger.fold, (*row["cves"], *row["subjects"])):
        return False
    # An entry that covers everywhere covers that place too.
    place, everywhere = ledger.fold(wanted.get("place")), row["covers"]["kind"] == ledger.EVERYWHERE
    if place and not everywhere and place not in map(ledger.fold, row["covers"]["names"]):
        return False
    if wanted.get("case_id") and (row["case"] or {}).get("id") != str(wanted["case_id"]):
        return False
    said = str(wanted.get("search") or "").strip().casefold()
    return not said or any(said in text_.casefold() for text_ in _searched(row))


def _day(row: Mapping[str, Any]) -> datetime:
    return datetime.fromisoformat(row["expires_at"])


def _ends(row: Mapping[str, Any], choice: str, now: datetime) -> bool:
    if row["expires_at"] is None:
        return choice == "none"
    days = (_day(row) - now).days
    return days > 90 if choice == "later" else choice.isdigit() and 0 <= days <= int(choice)


def _accepted(row: Mapping[str, Any], choice: str, now: datetime) -> bool:
    if row["accepted_at"] is None:
        return choice == "unknown"
    days = (now - datetime.fromisoformat(row["accepted_at"])).days
    return days > 90 if choice == "older" else choice.isdigit() and days <= int(choice)


def _in_scope(row: Mapping[str, Any], scope: str) -> bool:
    if scope == "ending_soon":
        return bool(row["ending_soon"])
    return scope == "all" or (row["status"] == "active") is (scope == "active")


def group_of(row: Mapping[str, Any], group: str) -> str:
    """The group *row* falls in, ``""`` when it has none (pure)."""
    if group == "month":
        return (row["expires_at"] or "")[:7]
    if group == "origin":
        return str(row["origin"])
    if group == "product":
        return str(next(iter(row["products"]), ""))
    return str((row["accepted_by"] or {}).get("id") or "")


def _group_name(row: Mapping[str, Any], group: str) -> str:
    return str((row["accepted_by"] or {}).get("name") or "") if group == "accepted_by" else group_of(row, group)


def _searched(row: Mapping[str, Any]) -> list[str]:
    parties = [(row[name] or {}).get("name") or "" for name in ("accepted_by", "owner")]
    case = (row["case"] or {}).get("title") or ""
    return [row["title"], row["reason"], case, *row["cves"], *row["subjects"], *row["covers"]["names"], *parties]


def _sort_key(row: Mapping[str, Any], name: str) -> Any:
    value = row[name]
    return _PRIORITY.get(str(value), 9) if name == "priority" else value.casefold() if isinstance(value, str) else value


def page(
    rows: Sequence[dict[str, Any]],
    wanted: Mapping[str, Any],
    *,
    sort: str,
    order: str,
    offset: int,
    limit: int,
    now: datetime,
    group: str | None = None,
) -> dict[str, Any]:
    """The page, its total, the counts of the scopes and the choices of each filter, read under the other filters.

    With *group* the rows of one group follow each other, those of none last, and ``group_counts`` counts each.
    """
    kept = [row for row in rows if matches(row, wanted, now=now)]
    # What has no value comes last in both orders; the title then the id keep pages apart.
    known = sorted((r for r in kept if r[sort] is not None), key=lambda r: (r["title"].casefold(), r["id"]))
    known.sort(key=lambda r: _sort_key(r, sort), reverse=order == "desc")
    ordered = [*known, *(r for r in kept if r[sort] is None)]
    if group:
        ordered.sort(key=lambda r: (not group_of(r, group), _group_name(r, group).casefold(), group_of(r, group)))
    around_scope = {"scope": None} if wanted.get("scope") else {"status": None, "soon": None}
    unscoped = [r for r in rows if matches(r, {**wanted, **around_scope}, now=now)]
    facets: dict[str, list[dict[str, Any]]] = {}
    for name, choices, holds in (("ends", ENDS, _ends), ("accepted", ACCEPTED, _accepted)):
        around = [r for r in rows if matches(r, {**wanted, name: None}, now=now)]
        facets[name] = [{"value": c, "label": c, "count": sum(holds(r, c, now) for r in around)} for c in choices]
    for name in (*CHOICES, *LISTED, *FLAGS):
        around = [r for r in rows if matches(r, {**wanted, name: None}, now=now)]
        counts = Counter(key for r in around for key in _keys_of(r, name))
        labels = {} if name not in ("accepted_by", "owner") else _labels(around, name)
        facets[name] = [{"value": k, "label": labels.get(k, k), "count": n} for k, n in counts.most_common()]
    served = ordered[offset : offset + limit]
    return {
        "items": [{**r, "covers": {**r["covers"], "names": r["covers"]["names"][:NAMES_SHOWN]}} for r in served],
        "total": len(kept),
        "counts": {
            "active": sum(r["status"] == "active" for r in unscoped),
            "ending_soon": sum(bool(r["ending_soon"]) for r in unscoped),
            "ended": sum(r["status"] != "active" for r in unscoped),
            "all": len(unscoped),
        },
        "facets": facets,
        **({"group_counts": dict(Counter(group_of(r, group) for r in kept))} if group else {}),
    }


def _labels(rows: Iterable[Mapping[str, Any]], name: str) -> dict[str, str]:
    return {key: str((r[name] or {}).get("name") or "") or key for r in rows for key in _keys_of(r, name)}
