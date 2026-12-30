# SPDX-License-Identifier: Apache-2.0

"""#7356: the open case of a signal that names a flaw and the update that fixes it.

One update often fixes many flaws, so its case is keyed on the product and the update, and holds the key of each flaw
it works. A flaw fixed by another update on another product line is another case: the flaw key alone does not make a
signal join a case that works a different update. A flaw key is on one open case at most, so a signal that names no
update still finds one case, and no pass reads the two cases as duplicates.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import String, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase
from app.models.ctem_signal import CtemSignal
from app.services.ctem.assets import fixed_version, product_keys
from app.services.ctem.risks import case_keys
from app.services.ctem.scoping import case_fix, fix_resolution, join_keys, open_cases


@dataclass(frozen=True)
class NamedUpdate:
    """The keys of an update, of the flaw it fixes, and every spelling of that flaw's key a case may hold."""

    fix: str
    flaw: str
    spellings: frozenset[str]


def named_update(fix: case_fix.CaseFix) -> NamedUpdate | None:
    """The update and the flaw *fix* names together, ``None`` when it names one of them alone (pure)."""
    keys = (fix.key, *fix.extra_keys)
    update = next((k for k in keys if k.startswith(fix_resolution.FIX_KEY_PREFIX)), None)
    flaw = next((case_keys.canonical_key(k) for k in keys if case_keys.cve_of_key(k)), None)
    if update is None or flaw is None:
        return None
    return NamedUpdate(update, flaw, frozenset({flaw, *(k for k in fix.aliases if k != update)}))


def update_keys(case: Any) -> list[str]:
    """The keys of the updates *case* works (pure)."""
    return [k for k in case.keys or [] if isinstance(k, str) and k.startswith(fix_resolution.FIX_KEY_PREFIX)]


def _same_update(left: str, right: str) -> bool:
    """Whether two fix keys may name one update (pure).

    The same product under the same name with two updates is two lines of it. A product no source named, or one named
    in another source's words, is the same line: that source also names the update its own way.
    """
    if left == right:
        return True
    (product, update), (other, other_update) = (
        key.removeprefix(fix_resolution.FIX_KEY_PREFIX).partition("/")[::2] for key in (left, right)
    )
    if product == other:
        return fixed_version.compare_versions(update, other_update) == 0
    if "-" in (product, other):
        return True
    names, others = (product_keys.product_keys(p.replace("_", " ")) for p in (product, other))
    return names[0] in others or others[0] in names


def works_another_update(case: Any, update: str) -> bool:
    """Whether the fix keys of *case* all name an update other than *update* (pure); a case with none does not."""
    held = update_keys(case)
    return bool(held) and not any(_same_update(update, key) for key in held)


def _holds(case: Any, wanted: Iterable[str]) -> bool:
    held = join_keys.join_keys(case)
    keys = {*held, *(case_keys.canonical_key(k) for k in held)}
    return not keys.isdisjoint(wanted)


def case_of(cases: Sequence[CtemCase], named: NamedUpdate) -> CtemCase | None:
    """The case of *cases* a signal of *named* joins (pure): the one of its flaw, unless it works another update, else
    the one of its update."""
    for case in cases:
        if _holds(case, named.spellings) and not works_another_update(case, named.fix):
            return case
    return next((case for case in cases if _holds(case, (named.fix,))), None)


async def missing_keys(
    db: AsyncSession, cases: Sequence[CtemCase], case: CtemCase, named: NamedUpdate
) -> tuple[str, ...]:
    """The keys of *named* that *case*, which its signal joins, is to hold.

    A key another open case holds stays there alone. A case that works an update keeps it; one opened on its flaw
    takes the update, unless its signals name another.
    """
    free = [
        key
        for key in (named.fix, named.flaw)
        if not _holds(case, (key,)) and not any(_holds(other, (key,)) for other in cases if other is not case)
    ]
    if named.fix in free and (update_keys(case) or await _signals_name_another(db, case, named.fix)):
        free.remove(named.fix)
    return tuple(free)


async def _signals_name_another(db: AsyncSession, case: CtemCase, update: str) -> bool:
    rows = await db.execute(select(CtemSignal).where(CtemSignal.case_id == case.id))
    named = {fix.key for signal in rows.scalars() if (fix := fix_resolution.device_fix_of(signal)) is not None}
    return any(not _same_update(update, key) for key in named)


def opening_fix(fix: case_fix.CaseFix, cases: Sequence[CtemCase], signal: Any) -> tuple[tuple[str, ...], str]:
    """``(keys, title)`` of the case *signal* opens for *fix* (pure).

    A flaw another open case works under another update is left out of the keys, and the title is then the update's.
    """
    keys = tuple(dict.fromkeys((fix.key, *fix.extra_keys)))
    named = named_update(fix)
    if named is None or not any(_holds(case, (named.flaw,)) for case in cases):
        return keys, fix.title
    own = fix_resolution.device_fix_of(signal)
    return (named.fix,), own.title if own is not None else fix.title


def keyed_on_update(fix: case_fix.CaseFix) -> bool:
    """Whether *fix* is the update a signal about one flaw names, the flaw beside it (pure)."""
    return bool(fix.extra_keys) and fix.key.startswith(fix_resolution.FIX_KEY_PREFIX)


async def closed_keys(db: AsyncSession, signal: CtemSignal, fix: case_fix.CaseFix, vertical: str) -> tuple[str, ...]:
    """The keys on which a closed case may answer for *signal*.

    What was decided on an update was decided on the flaws its case held, so a signal that names a flaw and its update
    asks on the flaw. The update is asked too when its last closed case held the flaw without its key, which another
    case had (:func:`opening_fix`).
    """
    if not keyed_on_update(fix):
        return (fix.key, case_keys.canonical_key(fix.key), *fix.aliases)
    flaws = tuple(dict.fromkeys((*fix.extra_keys, *fix.aliases)))
    query = (
        select(CtemCase)
        .where(
            CtemCase.organization_id == signal.organization_id,
            CtemCase.vertical == vertical,
            CtemCase.state == "resolved",
            CtemCase.demo.is_(False),
            cast(CtemCase.keys, String).contains(f'"{fix.key}"', autoescape=True),
        )
        .order_by(CtemCase.state_since.desc())
        .limit(1)
    )
    case = (await db.execute(query)).scalars().first()
    if case is None or _holds(case, flaws):
        return flaws
    members = await db.execute(select(CtemSignal).where(CtemSignal.case_id == case.id))
    wanted = set(case_keys.signal_cves(signal))
    held = any(wanted & set(case_keys.signal_cves(member)) for member in members.scalars())
    return (*flaws, fix.key) if held else flaws


async def open_case(
    db: AsyncSession, organization_id: uuid.UUID, vertical: str, fix: case_fix.CaseFix
) -> tuple[CtemCase | None, tuple[str, ...]]:
    """The open case a signal of *fix* joins, and the keys that case is to take from it."""
    named = named_update(fix)
    if named is None:
        case = await open_cases.open_case_for_key(db, organization_id, vertical, fix.key, fix.aliases)
        return case, tuple(k for k in fix.extra_keys if case is not None and k not in (case.keys or []))
    cases = sorted(await open_cases.read_open_cases(db, organization_id, vertical), key=open_cases.age)
    case = case_of(cases, named)
    return case, () if case is None else await missing_keys(db, cases, case, named)


async def same_flaw_cases(db: AsyncSession, case: CtemCase) -> list[dict[str, Any]]:
    """The other open cases that work a flaw of *case* under another update: ``{id, title, cves}``, oldest first."""
    if case.state not in OPEN_STATES or not update_keys(case):
        return []
    about = (CtemSignal.subject_kind == "vulnerability", CtemSignal.organization_id == case.organization_id)
    own = select(func.lower(CtemSignal.subject_ref)).where(*about, CtemSignal.case_id == case.id)
    rows = await db.execute(
        select(CtemCase, CtemSignal.subject_ref)
        .join(CtemSignal, CtemSignal.case_id == CtemCase.id)
        .where(
            *about,
            func.lower(CtemSignal.subject_ref).in_(own),
            CtemCase.id != case.id,
            CtemCase.vertical == case.vertical,
            CtemCase.state.in_(OPEN_STATES),
            CtemCase.demo.is_(False),
        )
    )
    found: dict[uuid.UUID, tuple[CtemCase, set[str]]] = {}
    for other, flaw in rows.all():
        if update_keys(other):
            found.setdefault(other.id, (other, set()))[1].add(str(flaw))
    return [
        {"id": str(other.id), "title": other.title, "cves": sorted(flaws)}
        for other, flaws in sorted(found.values(), key=lambda pair: open_cases.age(pair[0]))
    ]


__all__ = [
    "NamedUpdate",
    "case_of",
    "closed_keys",
    "keyed_on_update",
    "missing_keys",
    "named_update",
    "open_case",
    "opening_fix",
    "same_flaw_cases",
    "update_keys",
    "works_another_update",
]
