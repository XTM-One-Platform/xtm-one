# SPDX-License-Identifier: Apache-2.0

"""The devices of a CTEM case, counted as its page lists them, for whoever writes a number (#6682).

A coverage title counted the signals of its case while the page counted devices, so one case said
730 devices in its title and 529 in its list. The count is the page's own: the asset names each signal
gives (:func:`listed_assets`), folded by inventory identity over the names of the whole case
(``ctem_case_assets.fold_found``), counted over the open members (``open_asset_count``). It reads every
signal of the case, never what one viewer may see.

Two things the page does not need, and a stored number does:

- *read*: whether the inventory answered. Unread, two names of one device count as two, so a stored
  title would go up and back; its writer keeps the title it has.
- :meth:`CaseDevices.asset_of`: the one inventory asset a signal is about, only when that is certain.
  Devices that share an ambiguous name are one row of the list, yet they are never taken for one device.

A member that is not a signal (an issue of another product) is read with a viewer's own credentials: it
is not counted here.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import String, cast, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import ctem_case_assets
from app.services import ctem_cases as rules

logger = logging.getLogger(__name__)

#: The member source of a signal attached to a case.
SIGNAL_SOURCE = "signal"
#: The evidence a case's signals are read with: what names a coverage cause and the source's own asset ids.
_EVIDENCE_KEYS: tuple[str, ...] = ("event", "state", "detail", "opencrq_asset_ids")
#: What an inventory pass raised a signal on, at the end of its dedupe key: a canonical asset or a source record.
_RAISED_ON = re.compile(r":(asset|record):([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$")


def listed_assets(subject_kind: object, subject_ref: object, decision: object, evidence: object) -> tuple[str, ...]:
    """The asset names a signal gives its case, as the case page lists them (pure).

    Its subject when it is an asset, then the inventory assets its gate decision matched (#2635),
    read at each count: nothing is stored. An OpenAEV reference is never an affected asset (#4418): the host
    it stands for is (:func:`~app.services.ctem_object_references.subject_assets`, #6699).
    """
    from app.services.ctem_object_references import subject_assets
    from app.services.ctem_primary_assets import decision_assets

    own = subject_assets(subject_kind, subject_ref, decision, evidence)
    return tuple(dict.fromkeys([*own, *decision_assets(decision or {})]))


@dataclass(frozen=True)
class CaseSignal:
    """What a case's signal says of its device and its cause; *evidence* holds :data:`_EVIDENCE_KEYS` alone."""

    id: str
    trigger_path: str | None
    source_provider: str | None
    subject_kind: str | None
    subject_ref: str | None
    dedupe_key: str
    evidence: dict[str, Any]
    last_seen_at: datetime | None
    first_seen_at: datetime | None


@dataclass(frozen=True)
class CaseDevices:
    """The members of a case, their signals, and the devices they name (:func:`case_devices`)."""

    #: Every member row, open or closed.
    members: tuple[Any, ...]
    #: Signal id to signal, for the members that are signals.
    signals: Mapping[str, CaseSignal]
    #: Signal id to the ``SourceIssue`` the page renders, folded by inventory identity when *read*.
    issues: Mapping[str, rules.SourceIssue]
    #: Whether the inventory answered; when not, the names are counted as given.
    read: bool
    #: Name to the inventory assets it matches.
    candidates: Mapping[str, list[tuple[str, str]]] = field(default_factory=dict)
    #: The assets the signals were raised on that the inventory still holds.
    held: frozenset[str] = frozenset()

    def open_signals(self) -> list[tuple[Any, CaseSignal]]:
        """``(member, signal)`` of each open signal member, as the rows stand now."""
        return [(m, s) for m in self.members if m.open and m.source == SIGNAL_SOURCE and (s := self._signal(m))]

    def open_count(self) -> int:
        """How many devices the open members name: the ``open_asset_count`` of the case page."""
        issues = [self.issues[signal.id] for _member, signal in self.open_signals()]
        return len({ctem_case_assets.asset_key(name) for issue in issues for name in issue.assets} - {""})

    def asset_of(self, signal_id: str) -> str | None:
        """The one inventory asset a signal is about, ``None`` when that is not certain.

        The asset it was raised on while the inventory holds it, whatever its name matches now; else (that asset
        was merged away) the only asset its name matches. A signal raised on a source record that had no asset
        is about no asset for certain.
        """
        signal = self.signals.get(signal_id)
        if not self.read or signal is None or signal.subject_kind != "asset":
            return None
        raised = _RAISED_ON.search(signal.dedupe_key)
        if raised is not None and raised[1] == "record":
            return None
        if raised is not None and raised[2] in self.held:
            return raised[2]
        hits = self.candidates.get(str(signal.subject_ref or "").strip(), [])
        return hits[0][0] if len(hits) == 1 else None

    def _signal(self, member: Any) -> CaseSignal | None:
        return self.signals.get(str(member.external_id))


async def case_devices(db: AsyncSession, case: Any) -> CaseDevices:
    """The members of *case* and the devices they name, over one inventory lookup. Pending changes are flushed."""
    from app.models.ctem_case import CtemCaseIssue
    from app.models.ctem_signal import CtemSignal
    from app.services.ctem_object_references import is_asset_reference, reference_evidence
    from app.services.ctem_primary_assets import decision_unmatched_assets

    await db.flush()
    members = (await db.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == case.id))).scalars().all()
    rows = (
        await db.execute(
            select(
                CtemSignal.id,
                CtemSignal.trigger_path,
                CtemSignal.source_provider,
                CtemSignal.subject_kind,
                CtemSignal.subject_ref,
                CtemSignal.dedupe_key,
                CtemSignal.decision,
                CtemSignal.last_seen_at,
                CtemSignal.first_seen_at,
                *(CtemSignal.evidence[key].label(f"evidence_{key}") for key in _EVIDENCE_KEYS),
                reference_evidence(),
            )
            .join(CtemCaseIssue, CtemCaseIssue.external_id == cast(CtemSignal.id, String))
            .where(CtemCaseIssue.case_id == case.id, CtemCaseIssue.source == SIGNAL_SOURCE)
        )
    ).all()
    signals: dict[str, CaseSignal] = {}
    issues: dict[str, rules.SourceIssue] = {}
    for row in rows:
        signal_id = str(row.id)
        signals[signal_id] = CaseSignal(
            id=signal_id,
            trigger_path=row.trigger_path,
            source_provider=row.source_provider,
            subject_kind=row.subject_kind,
            subject_ref=row.subject_ref,
            dedupe_key=str(row.dedupe_key or ""),
            evidence={key: getattr(row, f"evidence_{key}") for key in _EVIDENCE_KEYS},
            last_seen_at=row.last_seen_at,
            first_seen_at=row.first_seen_at,
        )
        issues[signal_id] = rules.SourceIssue(
            source=SIGNAL_SOURCE,
            external_id=signal_id,
            name=str(row.subject_ref or ""),
            assets=listed_assets(row.subject_kind, row.subject_ref, row.decision, row.evidence),
            # #6699: the other names of an OpenAEV asset are the row above, never further hosts.
            assets_not_in_inventory=()
            if is_asset_reference(row.subject_kind, row.subject_ref)
            else tuple(decision_unmatched_assets(row.decision or {})),
        )
    answer = await _inventory(db, case.organization_id, signals, issues)
    if answer is None:
        return CaseDevices(tuple(members), signals, issues, read=False)
    candidates, held = answer
    ctem_case_assets.fold_found(issues, candidates)
    return CaseDevices(tuple(members), signals, issues, read=True, candidates=candidates, held=held)


async def _inventory(
    db: AsyncSession,
    organization_id: uuid.UUID,
    signals: Mapping[str, CaseSignal],
    issues: Mapping[str, rules.SourceIssue],
) -> tuple[dict[str, list[tuple[str, str]]], frozenset[str]] | None:
    """What each name matches and which raised assets are still held; ``None`` when the inventory cannot be read.

    The lookup of the case page (``ctem_case_assets.name_candidates``) in its strict form: a read that fails
    is told apart from a name that matches nothing. The raised assets are read from the table, never from the
    held index, which may be minutes old: they decide whether a member closes.
    """
    from app.models.organization_asset import OrganizationAsset
    from app.services.ctem_cases_source import held_identifier_index
    from app.services.inventory import asset_store

    names = [name for issue in issues.values() for name in issue.assets]
    recorded = [name for issue in issues.values() for name in issue.assets_not_in_inventory]
    raised = {
        uuid.UUID(on[2]) for s in signals.values() if (on := _RAISED_ON.search(s.dedupe_key)) and on[1] == "asset"
    }
    if not names and not recorded:
        return {}, frozenset()
    try:
        index = await held_identifier_index(organization_id)
        async with db.begin_nested():
            if index is None:
                index = await asset_store.identifier_index(db, organization_id)
            candidates = await ctem_case_assets.name_candidates(
                db, organization_id, names, recorded=recorded, index=index, strict=True
            )
            held = await db.execute(
                select(OrganizationAsset.id).where(
                    OrganizationAsset.organization_id == organization_id, OrganizationAsset.id.in_(raised)
                )
            )
            return candidates, frozenset(str(asset_id) for asset_id in held.scalars())
    except Exception:  # the inventory never breaks a join or a pass
        logger.warning("CTEM case devices: the inventory could not be read", exc_info=True)
        return None
