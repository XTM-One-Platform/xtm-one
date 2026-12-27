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
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_accepted_risk import CtemAcceptedRisk
from app.services import ctem_accepted_risks as ledger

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
}
#: The filters that name a person, a team or a subject: the choices come from the entries.
LISTED: Mapping[str, str] = {"accepted_by": "accepted_by", "owner": "owner", "subject": "subject_kinds"}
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


def _changed_by(line: Mapping[str, Any], agents: Collection[uuid.UUID]) -> str:
    actor = ledger.person_id(line.get("actor"))
    return "platform" if actor is None else "agent" if actor in agents else "person"


async def signals_held(db: AsyncSession, organization_id: uuid.UUID) -> Counter[str]:
    """How many signals each entry holds, by its id; a signal several entries hold counts on the first to end.

    A signal held before the ledger names its case alone: it is counted under that case's id.
    """
    from app.models.ctem_signal import ACCEPTED_HOLD_WHERE, CtemSignal

    params = CtemSignal.decision["reason_params"]
    entry, case = params["entry_id"].astext, params["case_id"].astext
    query = (
        select(func.coalesce(entry, case), func.count())
        .where(CtemSignal.organization_id == organization_id, text(ACCEPTED_HOLD_WHERE))
        .group_by(func.coalesce(entry, case))
    )
    return Counter({str(key): int(count) for key, count in (await db.execute(query)).tuples() if key})


async def held_by(db: AsyncSession, row: CtemAcceptedRisk, *, limit: int) -> list[dict[str, Any]]:
    """The newest signals *row* holds, as :func:`signals_held` counts them."""
    from app.models.ctem_signal import ACCEPTED_HOLD_WHERE, CtemSignal

    params = CtemSignal.decision["reason_params"]
    keys = [str(key) for key in (row.id, row.case_id) if key]
    query = (
        select(CtemSignal.id, CtemSignal.subject_kind, CtemSignal.subject_ref)
        .where(
            CtemSignal.organization_id == row.organization_id,
            text(ACCEPTED_HOLD_WHERE),
            func.coalesce(params["entry_id"].astext, params["case_id"].astext).in_(keys),
        )
        .order_by(CtemSignal.updated_at.desc())
        .limit(limit)
    )
    found = (await db.execute(query)).tuples()
    return [{"id": str(key), "subject_kind": kind, "subject_ref": ref} for key, kind, ref in found]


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
) -> dict[str, Any]:
    """One entry, with every name it covers; *case* is the row of its case and *open_items* its open and total items."""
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
        "subjects": sorted({ref for item in items for kind, ref in item.subjects if ref} - set(cves)),
        "subject_kinds": subject_kinds(items),
        "covers": covers,
        "covers_kind": covers["kind"],
        "priority": getattr(case, "severity", None),
        "known_exploited": facts.get("kev"),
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
) -> tuple[list[dict[str, Any]], int]:
    """The entries as rows, and how many are of a case the reader does not see (*sees* takes its member rows)."""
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
    out = []
    for entry in shown:
        case = cases.get(entry.case_id) if entry.case_id else None
        rows = members.get(entry.case_id, []) if entry.case_id else []
        open_items = (sum(1 for r in rows if r.open), len(rows)) if rows else None
        held = counts[str(entry.id)] + (counts[str(entry.case_id)] if entry.case_id else 0)
        out.append(row_of(entry, names=names, case=case, open_items=open_items, held=held, now=now, agents=agents))
    return out, len(entries) - len(shown)


def detail_of(entry: CtemAcceptedRisk, row: Mapping[str, Any], names: Mapping[uuid.UUID, str]) -> dict[str, Any]:
    """*row* with everything the entry covers, item by item, and its history with the names of who changed it."""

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
    return {**row, "items": entry.covers or [], "history": history, "revision": entry.updated_at.isoformat()}


async def names_in(db: AsyncSession, entry: CtemAcceptedRisk) -> dict[uuid.UUID, str]:
    return (await _names(db, [entry]))[0]


# ── filters ─────────────────────────────────────────────────────────────


def _keys_of(row: Mapping[str, Any], name: str) -> set[str]:
    """The values of the filter *name* on *row*."""
    if name in CHOICES:
        return {str(row[CHOICES[name]] or "unknown")}
    value = row[LISTED[name]]
    if isinstance(value, list):
        return {str(v) for v in value}
    return {str((value or {}).get("id") or (value or {}).get("name") or "unknown")}


def matches(row: Mapping[str, Any], wanted: Mapping[str, Any], *, now: datetime) -> bool:
    """Whether *row* passes every filter of *wanted* (pure): OR inside one filter, AND between them."""
    for name in (*CHOICES, *LISTED):
        if (values := wanted.get(name)) and not set(values) & _keys_of(row, name):
            return False
    for name, field in (("known_exploited", "known_exploited"), ("soon", "ending_soon"), ("held", "signals_held")):
        if wanted.get(name) is not None and bool(row[field]) is not wanted[name]:
            return False
    if (ends := wanted.get("ends")) and not any(_ends(row, choice, now) for choice in ends):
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
) -> dict[str, Any]:
    """The page, its total, the counts of the scopes and the choices of each filter, read under the other filters."""
    kept = [row for row in rows if matches(row, wanted, now=now)]
    # What has no value comes last in both orders; the title then the id keep pages apart.
    known = sorted((r for r in kept if r[sort] is not None), key=lambda r: (r["title"].casefold(), r["id"]))
    known.sort(key=lambda r: _sort_key(r, sort), reverse=order == "desc")
    ordered = [*known, *(r for r in kept if r[sort] is None)]
    unscoped = [r for r in rows if matches(r, {**wanted, "status": None, "soon": None}, now=now)]
    facets: dict[str, list[dict[str, Any]]] = {}
    for name in (*CHOICES, *LISTED):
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
    }


def _labels(rows: Iterable[Mapping[str, Any]], name: str) -> dict[str, str]:
    return {key: str((r[name] or {}).get("name") or "") or key for r in rows for key in _keys_of(r, name)}
