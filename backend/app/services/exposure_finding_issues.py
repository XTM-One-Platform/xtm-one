# SPDX-License-Identifier: Apache-2.0

"""The source issues behind one exposure finding (#6859).

A finding is one flaw on one asset; its source may track that flaw under several issues of its own (one CVE in two
products of a device, on two branches of a repository). The row names them all: its columns are those of its lead
issue (``external_id``), the most severe one still open, and ``other_issues`` maps the id of each other open issue to
its own facts (:data:`ISSUE_FACTS`), so the next lead is known the day the first one closes.

The rules, one place for every writer and reader:

- an issue stands behind at most one row of an asset: read under another key (an advisory that got its CVE, a key an
  older build wrote), it takes its row with it, or leaves the row it shared. A row left with no issue is renamed or
  deleted, never marked fixed (:func:`place`);
- a source that delivers its findings one by one says where each stands: an issue delivered under another asset key (an
  asset renamed there, or attached after the first delivery) takes its row to it, or joins the row already there (#6867);
- a delivery carries one issue and adds it to its row; a whole read replaces the issues of the row (:func:`place`);
- an issue its source closed leaves its row, which ends with its last one (:func:`close_issues`). ``ended_issues``
  keeps what each became: the row is fixed only when all of them were (#6858), and one that opens again comes back to
  its row (:func:`reopen_issues`);
- a read that did not read every list of its source leaves the issues of the others (:func:`keep_uncovered`, #6860).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from sqlalchemy import Text, and_, bindparam, delete, func, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

if TYPE_CHECKING:
    from app.services.exposure_findings import FindingRow

#: What a finding says of one of its issues, apart from the flaw and the asset every issue of the row shares.
ISSUE_FACTS: tuple[str, ...] = (
    "severity",
    "cvss",
    "epss",
    "kev",
    "fix_available",
    "installed_version",
    "fixed_version",
    "software_vendor",
    "software_product",
    "software_ecosystem",
    "software_purl",
    "cwes",
    "title",
    "source_link",
    "secret_fingerprint",
)
_TEXT_FACTS = frozenset(ISSUE_FACTS) - {"cvss", "epss", "kev", "fix_available", "cwes"}


# ── pure ──────────────────────────────────────────────────────────────────


def issue_ids(row: Any) -> list[str]:
    """Every source issue id behind *row* (a stored finding or a :class:`FindingRow`), its lead first (pure)."""
    lead = str(getattr(row, "external_id", None) or "").strip()
    return [*([lead] if lead else []), *(getattr(row, "other_issues", None) or {})]


def _facts(row: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name in ISSUE_FACTS:
        value = getattr(row, name, None)
        if value not in (None, "", (), []):
            out[name] = list(value or ()) if name == "cwes" else value
    return out


def _with_facts(row: FindingRow, issue_id: str, facts: Mapping[str, Any]) -> FindingRow:
    values: dict[str, Any] = {
        name: facts.get(name) or "" if name in _TEXT_FACTS else facts.get(name) for name in ISSUE_FACTS
    }
    values["cwes"] = tuple(values["cwes"] or ())
    return replace(row, external_id=issue_id, other_issues=None, **values)


def split(row: FindingRow) -> list[FindingRow]:
    """One row per issue behind *row*, its lead last so an equal severity keeps it (pure)."""
    others = [_with_facts(row, issue_id, facts) for issue_id, facts in (row.other_issues or {}).items()]
    return [*others, replace(row, other_issues=None)]


def fold(rows: Iterable[FindingRow]) -> FindingRow:
    """The one row of the issues *rows* carry, all of one key: led by the most severe, the last read on a tie (pure)."""
    from app.services.exposure_findings import SEVERITIES

    issues: dict[str, FindingRow] = {}
    rows = list(rows)
    for row in rows:
        for issue in split(row):
            before = issues.pop(issue.external_id, None)
            if before is not None and before.source_link and not issue.source_link:
                # #7485: a sighting without an address keeps the one known for the same issue.
                issue = replace(issue, source_link=before.source_link)
            issues[issue.external_id] = issue
    rank = {name: len(SEVERITIES) - n for n, name in enumerate(SEVERITIES)}
    lead = max(reversed(issues.values()), key=lambda issue: rank.get(issue.severity, 0))
    others = {key: _facts(issue) for key, issue in issues.items() if key and issue is not lead}
    first = min((row.first_seen_at for row in rows if row.first_seen_at), default=None)
    last = max((row.last_seen_at for row in rows if row.last_seen_at), default=None)
    return replace(lead, other_issues=others or None, first_seen_at=first, last_seen_at=last)


def unique_rows(items: Iterable[FindingRow]) -> list[FindingRow]:
    """One row per finding key of one asset, each naming every issue read for it (pure): an upsert never meets a key
    twice, and no issue hides another."""
    by_key: dict[str, list[FindingRow]] = {}
    for row in items:
        by_key.setdefault(row.finding_key, []).append(row)
    return [fold(rows) for rows in by_key.values()]


def from_stored(row: Any) -> FindingRow:
    """A stored finding as the row a reader writes (pure)."""
    from app.services.exposure_findings import FindingRow

    shared = FindingRow(
        asset_key=row.asset_key,
        finding_key=row.finding_key,
        kind=row.kind,
        description=row.description or "",
        identity_keys=tuple(row.identity_keys or ()),
        trigger_path=row.trigger_path or "",
    )
    lead = _with_facts(shared, str(row.external_id or ""), {name: getattr(row, name) for name in ISSUE_FACTS})
    return replace(lead, other_issues=dict(row.other_issues) if row.other_issues else None)


def views(rows: Iterable[Any], pairs: Collection[tuple[str, str]]) -> list[Any]:
    """The stored *rows* as the issues *pairs* (``(lower-case provider, issue id)``) see them, one per issue (pure).

    A row with one issue is answered as it is. A shared one is answered once per issue asked, with that issue's id
    and facts in its columns: the version, the product and the severity are then those of the issue, not its lead's.
    """
    out: list[Any] = []
    for row in rows:
        others = getattr(row, "other_issues", None)
        if not others:
            out.append(row)
            continue
        provider = str(row.source_provider or "").lower()
        for issue_id in issue_ids(row):
            if (provider, issue_id) not in pairs:
                continue
            if issue_id == row.external_id:
                out.append(row)
                continue
            values = {column.key: getattr(row, column.key) for column in type(row).__table__.columns}
            values |= {name: others[issue_id].get(name) for name in ISSUE_FACTS}
            out.append(SimpleNamespace(**values | {"external_id": issue_id, "other_issues": None, "main_value": None}))
    return out


# ── clauses ───────────────────────────────────────────────────────────────


def names_issue(ids: Iterable[str]) -> Any:
    """The clause matching the findings behind which one of *ids* stands, its lead or not.

    Each side has its index: ``ix_exposure_findings_org_external`` and ``ix_exposure_findings_other_issues``.
    """
    from app.models.exposure_finding import ExposureFinding as F

    wanted = list(dict.fromkeys(ids))
    return or_(F.external_id.in_(wanted), F.other_issues.has_any(bindparam(None, wanted, type_=ARRAY(Text))))


def of_pairs(pairs: Iterable[tuple[str, str]]) -> list[Any]:
    """The clauses matching the findings of the issues *pairs* name (``(lower-case provider, issue id)``)."""
    from app.models.exposure_finding import ExposureFinding as F

    wanted = list(dict.fromkeys(pairs))
    by_provider: dict[str, list[str]] = {}
    for provider, issue_id in wanted:
        by_provider.setdefault(provider, []).append(issue_id)
    shared = [
        and_(
            func.lower(F.source_provider) == provider,
            F.other_issues.has_any(bindparam(None, ids, type_=ARRAY(Text))),
        )
        for provider, ids in by_provider.items()
    ]
    return [
        names_issue(issue_id for _provider, issue_id in wanted),
        or_(tuple_(func.lower(F.source_provider), F.external_id).in_(wanted), *shared),
    ]


# ── store ─────────────────────────────────────────────────────────────────


@dataclass
class Placed:
    """The rows to upsert, and what an older row handed over to each key before it was deleted."""

    rows: list[FindingRow]
    first_seen: dict[str, datetime] = field(default_factory=dict)
    last_used: dict[str, datetime] = field(default_factory=dict)
    #: #6858: per finding key, the issues that already left the row a delivery writes.
    ended: dict[str, dict[str, str]] = field(default_factory=dict)

    def hand_over(self, key: str, row: Any) -> None:
        """Keep for *key* the first sighting and the last use of *row*, about to be deleted."""
        self.first_seen[key] = min(row.first_seen_at, self.first_seen.get(key, row.first_seen_at))
        if row.last_used_at is not None:
            self.last_used[key] = max(row.last_used_at, self.last_used.get(key, row.last_used_at))


def _columns(row: FindingRow) -> dict[str, Any]:
    return {k: v for k, v in row.values().items() if k not in ("asset_key", "finding_key", "kind")}


async def place(
    db: AsyncSession,
    rows: Sequence[FindingRow],
    *,
    organization_id: uuid.UUID,
    provider: str,
    integration_id: str,
    asset_key: str,
    whole: bool,
    now: datetime,
    covers: Callable[[str], bool] | None = None,
    one_asset: bool = False,
) -> Placed:
    """Move the issues of *rows* (one per key, all of *asset_key*) off any other row, and answer what to upsert.

    Asked in the transaction that upserts them, before it and before a whole read closes what it does not list: a row
    stored under a former key is renamed, so it keeps its id and its first sighting and is never marked fixed. A row
    renamed onto a key already stored is deleted and hands its first sighting over. Not *whole* (a delivery), each row
    is folded with the issues already open behind its key; whole, with those of them *covers* refuses (#6860).
    *one_asset* (#6867): the rows of these issues under another asset key come first (:func:`_bring_here`).
    """
    from app.models.exposure_finding import ExposureFinding as F

    key_of = {issue_id: row.finding_key for row in rows for issue_id in issue_ids(row)}
    placed = Placed(list(rows))
    if not key_of:
        return placed
    source = (F.organization_id == organization_id, F.source_provider == provider, F.integration_id == integration_id)
    scope = (*source, F.asset_key == asset_key)
    if not whole:
        # Two deliveries of one flaw at once: the second one reads the issue the first one added. #6867: and two of
        # one issue under two asset keys, whose locks come first so every caller takes them in one order.
        of_source = f"exposure-finding:{organization_id}:{provider}:{integration_id}"
        names = [f"{of_source}:issue:{issue_id}" for issue_id in sorted(key_of)] if one_asset else []
        names += [f"{of_source}:{asset_key}:{key}" for key in sorted({row.finding_key for row in rows})]
        for name in names:
            await db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(name, 0))))
    if one_asset:
        await _bring_here(db, source, asset_key, key_of, placed, now)
    touched = [] if whole else [or_(names_issue(key_of), F.finding_key.in_(set(key_of.values())))]
    stored = (
        await db.execute(select(F.id, F.finding_key, F.external_id, F.other_issues).where(*scope, *touched))
    ).all()

    def _left(row: Any) -> set[str]:
        return {i for i in issue_ids(row) if key_of.get(i, row.finding_key) != row.finding_key}

    def _adds(issue_id: str) -> bool:
        """Whether a stored issue stays behind the key a new row writes."""
        return not whole or (covers is not None and bool(issue_id) and not covers(issue_id))

    new_keys = {row.finding_key for row in rows}
    needed = [
        r.id
        for r in stored
        if _left(r) or (r.finding_key in new_keys and (not whole or any(_adds(i) for i in issue_ids(r))))
    ]
    if not needed:
        return placed
    full = (
        await db.execute(select(*F.__table__.columns).where(F.id.in_(needed)).order_by(F.id).with_for_update())
    ).all()
    taken = {r.finding_key for r in stored}
    kept: dict[str, list[FindingRow]] = {}
    for row in full:
        left = _left(row)
        stay = [issue for issue in split(from_stored(row)) if issue.external_id not in left]
        if row.finding_key in new_keys:
            # The upsert writes it: a delivery adds its issue to those still open there.
            if row.state == "open":
                kept[row.finding_key] = [issue for issue in stay if _adds(issue.external_id)]
            if not whole:
                gone = {**(row.ended_issues or {}), **({} if row.state == "open" else {row.external_id: row.state})}
                placed.ended[row.finding_key] = {i: state for i, state in gone.items() if i and i not in key_of}
        elif stay:
            await _write(db, row.id, {**_columns(fold(stay)), "updated_at": now})
        elif (target := key_of[next(i for i in issue_ids(row) if i in left)]) in taken:
            await db.execute(delete(F).where(F.id == row.id).execution_options(synchronize_session=False))
            placed.hand_over(target, row)
        else:
            taken.add(target)
            await _write(db, row.id, {"finding_key": target, "updated_at": now})
    if kept:
        placed.rows = [fold([*kept.get(row.finding_key, ()), row]) for row in rows]
    return placed


async def _bring_here(
    db: AsyncSession, source: tuple[Any, ...], asset_key: str, key_of: Mapping[str, str], placed: Placed, now: datetime
) -> None:
    """Take the issues *key_of* names off the rows they hold under another asset key of the same source (#6867).

    A row only they stand behind moves to *asset_key* with its id, its first sighting and its last use, or is deleted
    when the asset has that finding already; its inventory link is owed again. A row that keeps another issue stays.
    """
    from app.models.exposure_finding import ExposureFinding as F

    found = await db.execute(
        select(*F.__table__.columns)
        .where(*source, F.asset_key != asset_key, names_issue(key_of))
        .order_by(F.id)
        .with_for_update()
    )
    if not (elsewhere := found.all()):
        return
    keys = set(key_of.values())
    here = await db.execute(select(F.finding_key).where(*source, F.asset_key == asset_key, F.finding_key.in_(keys)))
    taken = set(here.scalars())
    for row in elsewhere:
        if stay := [issue for issue in split(from_stored(row)) if issue.external_id not in key_of]:
            await _write(db, row.id, {**_columns(fold(stay)), "updated_at": now})
            continue
        target = key_of[next(i for i in issue_ids(row) if i in key_of)]
        if target in taken:
            await db.execute(delete(F).where(F.id == row.id).execution_options(synchronize_session=False))
            placed.hand_over(target, row)
            continue
        taken.add(target)
        moved = {"asset_key": asset_key, "finding_key": target, "asset_linked_at": None, "updated_at": now}
        await _write(db, row.id, moved)


async def drop_issues(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    provider: str,
    ids: Collection[str],
    integration_id: str,
    now: datetime,
) -> int:
    """Take the issues *ids*, no findings of their source, off the findings they stand behind; how many (#6867).

    A finding left with no issue is deleted, whatever its state: it was never one, so it is not fixed either.
    """
    from app.models.exposure_finding import ExposureFinding as F

    gone = set(ids)
    found = await db.execute(
        select(*F.__table__.columns)
        .where(
            F.organization_id == organization_id,
            F.source_provider == provider,
            F.integration_id == integration_id,
            or_(names_issue(gone), F.ended_issues.has_any(bindparam(None, sorted(gone), type_=ARRAY(Text)))),
        )
        .order_by(F.id)
        .with_for_update()
    )
    rows = found.all()
    for row in rows:
        ended = {i: state for i, state in (row.ended_issues or {}).items() if i not in gone} or None
        if gone.isdisjoint(issue_ids(row)):
            await _write(db, row.id, {"ended_issues": ended, "updated_at": now})
        elif stay := [issue for issue in split(from_stored(row)) if issue.external_id not in gone]:
            await _write(db, row.id, {**_columns(fold(stay)), "ended_issues": ended, "updated_at": now})
        else:
            await db.execute(delete(F).where(F.id == row.id).execution_options(synchronize_session=False))
    return len(rows)


async def _write(db: AsyncSession, finding_id: uuid.UUID, values: Mapping[str, Any]) -> None:
    from app.models.exposure_finding import ExposureFinding as F

    await db.execute(update(F).where(F.id == finding_id).values(**values).execution_options(synchronize_session=False))


async def keep_uncovered(
    db: AsyncSession, clauses: Collection[Any], covers: Callable[[str], bool], *, now: datetime
) -> list[uuid.UUID]:
    """#6860: the findings of *clauses* a read cannot close, one of their issues being on a list it did not read.

    *covers* tells the issues the read speaks of. The read is the word on those, so they leave an open row it keeps.
    """
    from app.models.exposure_finding import ExposureFinding as F

    rows = await db.execute(select(*F.__table__.columns).where(*clauses).order_by(F.id).with_for_update())
    kept: list[uuid.UUID] = []
    for row in rows.all():
        uncovered = {issue_id for issue_id in issue_ids(row) if not covers(issue_id)}
        if not uncovered:
            continue
        kept.append(row.id)
        if row.state == "open" and len(uncovered) < len(issue_ids(row)):
            left = [issue for issue in split(from_stored(row)) if issue.external_id in uncovered]
            await _write(db, row.id, {**_columns(fold(left)), "updated_at": now})
    return kept


def outcome(states: Collection[str]) -> str:
    """What a finding ended as, from what each of its issues became: fixed only when all were (pure, #6858)."""
    return next((state for state in ("ignored", "deleted") if state in states), "fixed")


async def close_issues(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    providers: Collection[str],
    ids: Collection[str],
    now: datetime,
    state: str = "fixed",
    integration_id: str | None = None,
) -> int:
    """Take the issues *ids* their source closed (as *state*) off the open findings they share; how many ended.

    A finding keeps the state open, led by the most severe issue left, until its last one closes.
    """
    from app.models.exposure_finding import ExposureFinding as F

    closed = set(ids)
    rows = await db.execute(
        select(*F.__table__.columns)
        .where(
            F.organization_id == organization_id,
            F.source_provider.in_(providers),
            F.state == "open",
            or_(F.other_issues.is_not(None), F.ended_issues.is_not(None)),
            names_issue(closed),
            *([] if integration_id is None else [F.integration_id == integration_id]),
        )
        .order_by(F.id)
        .with_for_update()
    )
    count = 0
    for row in rows.all():
        left = [issue for issue in split(from_stored(row)) if issue.external_id not in closed]
        gone = {**(row.ended_issues or {}), **dict.fromkeys((i for i in issue_ids(row) if i in closed), state)}
        if left:
            await _write(db, row.id, {**_columns(fold(left)), "ended_issues": gone, "updated_at": now})
            continue
        count += 1
        cleared = dict.fromkeys(("held_at", "silent_since", "returned_at"))
        ended = {"state": outcome(gone.values()), "fixed_at": now, "ended_issues": gone, "updated_at": now}
        await _write(db, row.id, {**cleared, **ended})
    return count


async def reopen_issues(
    db: AsyncSession, *, organization_id: uuid.UUID, provider: str, issue_id: str, integration_id: str, now: datetime
) -> int:
    """Put the issue *issue_id*, open again at its source, back on the findings it left; how many (#6858).

    A finding that kept another issue takes it back beside it. Its facts are those of the finding until its source
    reports it again: the flaw and the asset are the same. Each side of the lookup has its index:
    ``ix_exposure_findings_org_external`` and ``ix_exposure_findings_ended_issues``.
    """
    from app.models.exposure_finding import ExposureFinding as F

    rows = await db.execute(
        select(*F.__table__.columns)
        .where(
            F.organization_id == organization_id,
            F.source_provider == provider,
            F.integration_id == integration_id,
            or_(and_(F.state != "open", F.external_id == issue_id), F.ended_issues.has_key(issue_id)),
        )
        .order_by(F.id)
        .with_for_update()
    )
    count = 0
    for row in rows.all():
        gone = {i: state for i, state in (row.ended_issues or {}).items() if i != issue_id}
        if row.state == "open":
            others = {**(row.other_issues or {}), issue_id: _facts(row)}
            values: dict[str, Any] = {"other_issues": others}
        else:
            if row.external_id and row.external_id != issue_id:
                gone.setdefault(row.external_id, row.state)
            values = {"external_id": issue_id, "state": "open", "fixed_at": None}
        await _write(db, row.id, {**values, "ended_issues": gone or None, "updated_at": now})
        count += 1
    return count
