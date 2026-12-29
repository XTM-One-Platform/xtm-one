# SPDX-License-Identifier: Apache-2.0

"""A coverage gap joins the open control or coverage case of its scope (#6400).

A ``blind_spot`` or ``control_decay`` signal that names no fix of its own keys on its device
(``restore_coverage:asset/<device>``, ``restore_control:asset/<device>``). When no open case holds
that key, the signal used to open a case of its own even though an open ``restore_control`` or
``restore_coverage`` case already worked the same primary asset or asset group: the Loop then had
to find and merge the two (one partner case: about 1.29M input tokens for one merge).

:func:`scoped_case` closes that path before a case opens. The scope of a signal is
what its gate decision recorded (the primary assets of ``decision.scope.sources``,
:func:`~app.services.ctem.assets.primary_assets.decision_primary_assets`) and the asset
groups its assets belong to in the inventory. The scope of an open case is the
union of its linked signals' scopes. The oldest open case sharing a primary asset
wins, else the oldest one sharing an asset group; the signal joins it as an issue
(``joined_case`` on its decision names the case), no case opens and no
``ctem_case.opened`` event is raised, so no Loop run starts.

Precedence (dev-docs/ctem-signals.md): a key match comes first (the signal's own
fix, an open per-cause roll-up included); then this scoped join, for a signal keyed on its
device alone; then a new case. A signal whose key names its fix (a coverage cause, a control, a
fleet-wide fix, a first-measurement group) never takes the scoped join (#6828): a case is one fix
with the devices it applies to, and a shared primary asset says nothing about the fix. Roll-up
cases (``restore_coverage:cause/``, ``restore_control:first_measurement/``) are fleet-wide actions
and never a scoped target, and a group holding more than :data:`MAX_GROUP_MEMBERS` records (an
"all endpoints" group) never makes a match: it would put every gap on one case.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase
from app.models.ctem_signal import CtemSignal

logger = logging.getLogger(__name__)

#: The trigger paths of the coverage gaps that join a scoped case.
SCOPED_JOIN_PATHS: frozenset[str] = frozenset({"blind_spot", "control_decay"})
#: The remediation kinds of the open cases a coverage gap may join.
SCOPED_JOIN_KINDS: frozenset[str] = frozenset({"restore_control", "restore_coverage"})
#: The keys of the fleet-wide roll-up cases (#5587, #3202): never a scoped target.
ROLL_UP_PREFIXES: tuple[str, ...] = ("restore_coverage:cause/", "restore_control:first_measurement/")
#: Most open cases one lookup compares.
MAX_CANDIDATES = 200
#: Most signals of one case its scope is read from.
CASE_SIGNALS = 200
#: A group with more records than this is too wide to scope a case (an "all endpoints" group).
MAX_GROUP_MEMBERS = 500
#: The reason code written on a signal that joined a scoped case.
JOINED_SCOPED_CASE_CODE = "joined_scoped_case"


def _fold(value: object) -> str:
    return " ".join(str(value or "").split()).casefold()


@dataclass(frozen=True)
class Scope:
    """What a signal or a case is about: folded primary asset names and inventory asset group ids."""

    primary_assets: frozenset[str] = frozenset()
    groups: frozenset[Any] = frozenset()


@dataclass(frozen=True)
class ScopedMatch:
    """The case a signal joins, and what they share (``primary_asset`` or ``asset_group``, its name)."""

    case_id: Any
    via: str
    name: str


def scoped_path(signal: Any) -> bool:
    """Whether *signal* is a coverage gap that may join a scoped case: one that names no fix of its own (pure).

    #6828: a key that names a cause, a control or a fix is that fix's case; only a key that falls back to the
    device says the signal has no case of its own to go to.
    """
    if getattr(signal, "trigger_path", None) not in SCOPED_JOIN_PATHS:
        return False
    from app.services.ctem.scoping.control_signals import PER_ASSET_CONTROL_PREFIX
    from app.services.ctem.scoping.coverage_causes import PER_ASSET_COVERAGE_PREFIX
    from app.services.ctem.scoping.fix_resolution import fix_of

    return fix_of(signal).key.startswith((PER_ASSET_COVERAGE_PREFIX, PER_ASSET_CONTROL_PREFIX))


def is_scoped_target(case: Any) -> bool:
    """Whether open *case* is a control or coverage case a coverage gap may join (pure): no roll-up."""
    if getattr(case, "remediation_kind", None) not in SCOPED_JOIN_KINDS:
        return False
    return not any(str(k).startswith(ROLL_UP_PREFIXES) for k in getattr(case, "keys", None) or ())


def signal_primary_assets(signal: Any) -> frozenset[str]:
    """The folded primary assets *signal*'s gate decision put it in scope through (pure)."""
    from app.services.ctem.assets.primary_assets import decision_primary_assets

    decision = getattr(signal, "decision", None)
    entries = decision_primary_assets(decision if isinstance(decision, dict) else {})
    return frozenset(n for n in (_fold(e.get("name")) for e in entries) if n)


def pick_scoped_case(
    mine: Scope, cases: Sequence[tuple[Any, Scope]], group_names: Mapping[Any, str] | None = None
) -> ScopedMatch | None:
    """The case *mine* joins among *cases* (oldest first), else ``None`` (pure).

    A shared primary asset wins over a shared asset group; of several cases, the first in *cases*.
    """
    for case_id, scope in cases:
        shared = sorted(mine.primary_assets & scope.primary_assets)
        if shared:
            return ScopedMatch(case_id, "primary_asset", shared[0])
    names = group_names or {}
    for case_id, scope in cases:
        shared = sorted(mine.groups & scope.groups, key=lambda g: (_fold(names.get(g, "")), str(g)))
        if shared:
            return ScopedMatch(case_id, "asset_group", str(names.get(shared[0]) or shared[0]))
    return None


async def _groups_of(
    db: AsyncSession, organization_id: uuid.UUID, names: Iterable[str]
) -> tuple[dict[str, set[uuid.UUID]], dict[uuid.UUID, str]]:
    """Per folded asset name, the asset groups its records belong to (wide groups left out), and group names."""
    from app.models.organization_asset_record import (
        OrganizationAssetGroup,
        OrganizationAssetGroupMember,
        OrganizationAssetRecord,
    )

    record, member, group = OrganizationAssetRecord, OrganizationAssetGroupMember, OrganizationAssetGroup
    keys = sorted({_fold(n)[:200] for n in names if _fold(n)})
    if not keys:
        return {}, {}
    by_name: dict[str, set[uuid.UUID]] = {}
    for name_key, group_id in (
        await db.execute(
            select(record.name_key, member.group_id)
            .join(member, member.record_id == record.id)
            .where(record.organization_id == organization_id, record.name_key.in_(keys))
        )
    ).all():
        by_name.setdefault(str(name_key), set()).add(group_id)
    group_ids = {g for ids in by_name.values() for g in ids}
    if not group_ids:
        return {}, {}
    sizes = {
        g: int(n or 0)
        for g, n in (
            await db.execute(
                select(member.group_id, func.count()).where(member.group_id.in_(group_ids)).group_by(member.group_id)
            )
        ).all()
    }
    narrow = {g for g in group_ids if sizes.get(g, 0) <= MAX_GROUP_MEMBERS}
    names_of = (
        {g: str(n or "") for g, n in (await db.execute(select(group.id, group.name).where(group.id.in_(narrow)))).all()}
        if narrow
        else {}
    )
    return {k: ids & narrow for k, ids in by_name.items()}, names_of


def _scope(primary_assets: Iterable[str], names: Iterable[str], groups_by_name: Mapping[str, set[Any]]) -> Scope:
    groups: set[Any] = set()
    for name in names:
        groups |= groups_by_name.get(_fold(name)[:200], set())
    return Scope(frozenset(primary_assets), frozenset(groups))


def _oldest_first(case: Any) -> tuple[datetime, str]:
    created = getattr(case, "created_at", None)
    if isinstance(created, datetime):
        created = created if created.tzinfo else created.replace(tzinfo=UTC)
    else:
        created = datetime.max.replace(tzinfo=UTC)
    return created, str(getattr(case, "id", ""))


async def scoped_case(db: AsyncSession, signal: CtemSignal, open_cases: Sequence[CtemCase]) -> CtemCase | None:
    """The open control or coverage case *signal*'s scope is in, else ``None`` (#6400).

    *open_cases* are the open cases of the signal's organization and vertical. On a match the
    signal's decision gets ``joined_case`` (reason code :data:`JOINED_SCOPED_CASE_CODE`, the case's
    key and id, what they share); the caller links it to the case. Never raises on a read: a
    lookup that cannot be read joins nothing, and the signal opens its case as before.
    """
    if not scoped_path(signal):
        return None
    candidates = sorted((c for c in open_cases if is_scoped_target(c)), key=_oldest_first)[:MAX_CANDIDATES]
    if not candidates:
        return None
    from app.services.ctem.assets.signal_assets import case_signal_asset_names

    by_id = {c.id: c for c in candidates}
    members: dict[Any, list[CtemSignal]] = {}
    rows = (
        await db.execute(
            select(CtemSignal)
            .where(CtemSignal.case_id.in_(list(by_id)), CtemSignal.id != signal.id)
            .order_by(CtemSignal.created_at.desc())
            .limit(CASE_SIGNALS * len(by_id))
        )
    ).scalars()
    for row in rows:
        held = members.setdefault(row.case_id, [])
        if len(held) < CASE_SIGNALS:
            held.append(row)
    mine_names = case_signal_asset_names(signal)
    case_names = {cid: [n for s in held for n in case_signal_asset_names(s)] for cid, held in members.items()}
    all_names = [*mine_names, *(n for names in case_names.values() for n in names)]
    try:
        async with db.begin_nested():
            groups_by_name, group_names = await _groups_of(db, signal.organization_id, all_names)
    except Exception:  # the inventory read never fails a case opening; primary assets still join
        logger.warning("ctem scoped join: asset groups unreadable for signal %s", signal.id, exc_info=True)
        groups_by_name, group_names = {}, {}
    mine = _scope(signal_primary_assets(signal), mine_names, groups_by_name)
    if not mine.primary_assets and not mine.groups:
        return None
    scopes = [
        (
            c.id,
            _scope(
                {p for s in members.get(c.id, ()) for p in signal_primary_assets(s)},
                case_names.get(c.id, ()),
                groups_by_name,
            ),
        )
        for c in candidates
    ]
    match = pick_scoped_case(mine, scopes, group_names)
    if match is None:
        return None
    case = by_id[match.case_id]
    key = str((case.keys or [""])[0])[:300]
    via = match.via.replace("_", " ")
    decision = signal.decision if isinstance(signal.decision, dict) else {}
    signal.decision = {
        **decision,
        "joined_case": {
            "reason_code": JOINED_SCOPED_CASE_CODE,
            "reason": f"joined the open case {key} that holds the same {via} {match.name}"[:300],
            "reason_params": {"case_id": str(case.id), "case_key": key, "via": match.via, "name": match.name},
        },
    }
    return case
