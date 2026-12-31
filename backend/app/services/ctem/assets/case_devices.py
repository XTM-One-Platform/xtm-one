# SPDX-License-Identifier: Apache-2.0

"""The devices of a CTEM case, counted as its page lists them, for whoever writes a number (#6682).

A coverage title counted the signals of its case while the page counted devices, so one case said
730 devices in its title and 529 in its list. The count is the page's own: the asset names each signal
gives (:func:`~app.services.ctem.assets.listed_names.listed_assets`), folded by inventory identity over the names of the whole case
(``case_assets.fold_found``), counted over the open members (``open_asset_count``) or over all of them
(``asset_count``, #6683). It reads every member of the case, never what one viewer may see. The devices a check of a case
no version closes proved exposed are devices of the case too (:attr:`CaseDevices.proven`, #7484).

Two things the page does not need, and a stored number does:

- *countable*: whether the inventory answered (*read*) and the assets of every member are known
  (*members_read*). Otherwise the count would go up and back; the writer of a title keeps the one it has.
- :meth:`CaseDevices.asset_of`: the one inventory asset a signal is about, only when that is certain.
  Devices that share an ambiguous name are one row of the list, yet they are never taken for one device.

A member that is not a signal (an issue of another product) is read on the page with a viewer's own credentials.
Here its assets are those its source reader recorded with it (``evidence.source_issue``, ``evidence.assets``, #1529).
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.assets import (
    asset_keys,
    case_signal_devices,
    identifier_index,
    listed_names,
    object_references,
    primary_assets,
)
from app.services.ctem.assets import case_assets as ctem_case_assets
from app.services.ctem.assets import case_check_evidence as evidence
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.core import member_signal
from app.services.ctem.core.reopened_proof import name_key

logger = logging.getLogger(__name__)

#: The member source of a signal attached to a case.
SIGNAL_SOURCE = "signal"
#: The evidence a case's signals are read with: what names a coverage cause and the source's own asset ids, then
#: what tells a source's own ids from the hosts of a finding (``finding_subject.subject_of``, #6672), then the
#: record an inventory pass raised it on (``case_signal_devices.record_ref``, #6854), last the repository of a
#: code finding, where its ticket may be filed (#6983), and the sensor health state of a control reading (#7319).
_EVIDENCE_KEYS: tuple[str, ...] = (
    "event",
    "state",
    "detail",
    "opencrq_asset_ids",
    "code_repo_name",
    "linked_code_repo_name",
    "container_repo_name",
    "assets",
    "source_entry",
    "unresolved_source_ids",
    "device_id",
    "record_id",
    "source",
    "external_id",
    "repository",
    "health_status",
    "healthStatus",
    "sensor_health",
    "health",
    "summary",
)
#: The product members that name no asset: an OpenCTI issue is a vulnerability of a software.
NAMES_NO_ASSET = frozenset({"opencti"})
#: What an inventory pass raised a signal on, at the end of its dedupe key: a canonical asset or a source record.
_RAISED_ON = re.compile(r":(asset|record):([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$")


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
class CaseAsset:
    """One device of a case as its page lists it (:meth:`CaseDevices.assets`)."""

    name: str
    #: Its inventory asset, ``""`` when the inventory holds none or nothing says which of several it is.
    asset_id: str
    #: Whether an open member names it.
    open: bool
    #: The source of a member that names it, and the repository its finding is on.
    source: str = ""
    repository: str = ""


@dataclass(frozen=True)
class CaseDevices:
    """The members of a case, their signals, and the devices they name (:func:`case_devices`)."""

    #: Every member row, open or closed.
    members: tuple[Any, ...]
    #: Signal id to signal, for the members that are signals.
    signals: Mapping[str, CaseSignal]
    #: Signal id (``source:external_id`` for the member of a product) to the ``SourceIssue`` the page renders,
    #: folded by inventory identity when *read*.
    issues: Mapping[str, SourceIssue]
    #: Whether the inventory answered; when not, the names are counted as given.
    read: bool
    #: Whether the assets of every member are known; false when no reader recorded those of a product's member.
    members_read: bool = True
    #: Name to the inventory assets it matches.
    candidates: Mapping[str, list[tuple[str, str]]] = field(default_factory=dict)
    #: The assets the signals were raised on that the inventory still holds.
    held: frozenset[str] = frozenset()
    #: Device id to the inventory asset it belongs to, for the signals that carry one (#6688).
    devices: Mapping[str, tuple[str, str]] = field(default_factory=dict)
    #: The devices the checks proved exposed that no member names, each with whether it still is (#7484).
    proven: tuple[tuple[evidence.ProvenDevice, bool], ...] = ()

    def open_signals(self) -> list[tuple[Any, CaseSignal]]:
        """``(member, signal)`` of each open signal member, as the rows stand now."""
        return [(m, s) for m in self.members if m.open and m.source == SIGNAL_SOURCE and (s := self._signal(m))]

    @property
    def countable(self) -> bool:
        """Whether a count may be stored: the inventory answered and no member's assets are unknown."""
        return self.read and self.members_read

    def names(self, *, open_only: bool = False) -> list[str]:
        """One name per device of the case, sorted; the same spelling at each read."""
        return sorted(
            [*self._named(open_only=open_only), *(d.name for d, left in self.proven if left or not open_only)]
        )

    def _named(self, *, open_only: bool = False) -> list[str]:
        """One name per device the members name."""
        found: dict[str, str] = {}
        for name in sorted({name for issue in self._issues(open_only=open_only) for name in issue.assets}):
            found.setdefault(asset_keys.asset_key(name), name)
        found.pop("", None)
        return list(found.values())

    def open_hosts(self) -> tuple[list[str], bool]:
        """Every open host of the case, those the inventory lacks included, and whether that is all of them.

        Not all when a count may not be stored, a member names no host, or its evidence named more than it kept.
        """
        open_members = [m for m in self.members if m.open]
        issues = self._issues(open_only=True)
        found = {asset_keys.asset_key(name): name for name in self.names(open_only=True)}
        for name in (n for issue in issues for n in issue.assets_not_in_inventory):
            found.setdefault(asset_keys.asset_key(name), name)
        found.pop("", None)
        whole = len(issues) == len(open_members) and all(
            (i.assets or i.assets_not_in_inventory) and not i.assets_not_in_inventory_more for i in issues
        )
        return sorted(found.values()), self.countable and bool(issues) and whole

    def open_count(self) -> int:
        """How many devices of the case are open: the ``open_asset_count`` of the case page."""
        return len(self.names(open_only=True))

    def count(self) -> int:
        """How many devices the case holds, closed at source included: the ``asset_count`` of the case page (#6683)."""
        return len(self.names())

    def assets(self) -> list[CaseAsset]:
        """The devices :meth:`names` lists, each with its inventory asset (#6983).

        The asset a device id or a former name decided, else the only one its name matches. A name that several
        assets share and nothing settles is one entry with no asset, the same at each read.
        """
        key = asset_keys.asset_key
        decided: dict[str, set[str]] = {}
        said: dict[str, tuple[str, str]] = {}
        for member in sorted(self.members, key=_issue_key):
            issue = self.issues.get(_issue_key(member))
            if issue is None:
                continue
            for name, asset_id in issue.asset_ids:
                decided.setdefault(key(name), set()).add(asset_id)
            signal = self._signal(member) if member.source == SIGNAL_SOURCE else None
            source = str((signal.source_provider if signal else member.source) or "")
            repository = str((signal.evidence.get("repository") if signal else "") or "").strip()
            for name in issue.assets:
                before = said.get(key(name), ("", ""))
                said[key(name)] = (before[0] or source, before[1] or repository)
        shared = {key(name) for name, hits in self.candidates.items() if len(hits) > 1}
        matched: dict[str, set[str]] = {}
        for name, hits in self.candidates.items():
            if len(hits) == 1:
                for spelled in (name, hits[0][1]):
                    matched.setdefault(key(spelled), set()).add(hits[0][0])
        still_open = {key(name) for name in self._named(open_only=True)}
        out: list[CaseAsset] = []
        for name in self._named():
            folded = key(name)
            ids = decided.get(folded) or (set() if folded in shared else matched.get(folded, set()))
            asset_id = next(iter(ids)) if len(ids) == 1 else ""
            out.append(CaseAsset(name, asset_id, folded in still_open, *said.get(folded, ("", ""))))
        out += [CaseAsset(device.name, device.asset_id, exposed) for device, exposed in self.proven]
        return sorted(out, key=lambda asset: asset.name)

    def at_most(self) -> int:
        """The most devices the case can hold (#6683): :meth:`count`, every device an ambiguous name may stand for,
        and the hosts its evidence names that the inventory lacks."""
        names = self.names()
        listed = {asset_keys.asset_key(name) for name in names}
        shared = sum(max(len(self.candidates.get(name.strip(), ())) - 1, 0) for name in names)
        issues = self._issues()
        missing = {asset_keys.asset_key(n) for i in issues for n in i.assets_not_in_inventory} - listed - {""}
        return len(names) + shared + len(missing) + sum(i.assets_not_in_inventory_more for i in issues)

    def asset_of(self, signal_id: str) -> str | None:
        """The one inventory asset a signal is about, ``None`` when that is not certain.

        The asset it was raised on while the inventory holds it, whatever its name matches now; else (that asset
        was merged away) the asset of the device id it carries (#6688), else the only asset its name matches. A signal raised on a source record that had no asset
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
        issue = self.issues.get(signal_id)
        if issue is not None and issue.device_id in self.devices:
            return self.devices[issue.device_id][0]
        hits = self.candidates.get(str(signal.subject_ref or "").strip(), [])
        return hits[0][0] if len(hits) == 1 else None

    def _signal(self, member: Any) -> CaseSignal | None:
        return self.signals.get(str(member.external_id))

    def _issues(self, *, open_only: bool = False) -> list[SourceIssue]:
        members = [m for m in self.members if m.open or not open_only]
        return [issue for m in members if (issue := self.issues.get(_issue_key(m))) is not None]


def _issue_key(member: Any) -> str:
    """The key of a member in :attr:`CaseDevices.issues`."""
    return str(member.external_id) if member.source == SIGNAL_SOURCE else f"{member.source}:{member.external_id}"


async def case_devices(db: AsyncSession, case: Any, *, index: Any = None) -> CaseDevices:
    """The members of *case* and the devices they name, over one inventory lookup. Pending changes are flushed.

    *index* is the inventory's identifier index when the caller already read it (:func:`inventory_index`).
    """
    from app.models.ctem_case import CtemCaseIssue
    from app.models.ctem_signal import CtemSignal

    await db.flush()
    members = (await db.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == case.id))).scalars().all()
    rows = (
        await db.execute(
            select(
                CtemSignal.id,
                CtemSignal.trigger_path,
                CtemSignal.source_provider,
                CtemSignal.source_external_id,
                CtemSignal.subject_kind,
                CtemSignal.subject_ref,
                CtemSignal.dedupe_key,
                CtemSignal.decision,
                CtemSignal.last_seen_at,
                CtemSignal.first_seen_at,
                *(CtemSignal.evidence[key].label(f"evidence_{key}") for key in _EVIDENCE_KEYS),
                object_references.reference_evidence(),
            )
            .join(CtemCaseIssue, CtemSignal.id == member_signal.member_signal_id())
            .where(CtemCaseIssue.case_id == case.id, CtemCaseIssue.source == SIGNAL_SOURCE)
        )
    ).all()
    signals: dict[str, CaseSignal] = {}
    issues: dict[str, SourceIssue] = {}
    for row in rows:
        signal_id = str(row.id)
        signal = signals[signal_id] = CaseSignal(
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
        issues[signal_id] = SourceIssue(
            source=SIGNAL_SOURCE,
            external_id=signal_id,
            name=str(row.subject_ref or ""),
            assets=listed_names.listed_assets(row.subject_kind, row.subject_ref, row.decision, row.evidence),
            assets_not_in_inventory=tuple(primary_assets.decision_unmatched_assets(row.decision or {}, signal)),
            assets_not_in_inventory_more=primary_assets.decision_unmatched_assets_more(row.decision or {}, signal),
            device_id=case_signal_devices.device_id_of(row.source_provider, row.source_external_id, signal.evidence),
        )
    members_read = await _product_members(db, case, members, issues)
    answer = await _inventory(db, case.organization_id, signals, issues, index)
    if answer is None:
        named = evidence.devices_named(issues.values())
        proven = tuple(evidence.added_devices(case.validations, case.remediation_kind, named))
        return CaseDevices(tuple(members), signals, issues, read=False, members_read=members_read, proven=proven)
    candidates, held, devices = answer
    ctem_case_assets.fold_found(issues, candidates, devices=devices)
    # A name that matches one asset alone is that asset, as :meth:`CaseDevices.assets` reads it.
    alone = {name_key(name): hits[0][0] for name, hits in candidates.items() if len(hits) == 1}
    named = {name: held_as or alone.get(name, "") for name, held_as in evidence.devices_named(issues.values()).items()}
    return CaseDevices(
        tuple(members),
        signals,
        issues,
        read=True,
        proven=tuple(evidence.added_devices(case.validations, case.remediation_kind, named)),
        members_read=members_read,
        candidates=candidates,
        held=held,
        devices=devices,
    )


async def _product_members(db: AsyncSession, case: Any, members: Sequence[Any], issues: dict[str, SourceIssue]) -> bool:
    """Add the members another product reports to *issues*; whether the assets of each are known (#6683).

    Its source reader recorded one signal per fix with the assets of the issue; a merge and a split move that
    signal with its case.
    """
    from app.models.ctem_signal import CtemSignal

    products = {_issue_key(m): m for m in members if m.source != SIGNAL_SOURCE and m.source not in NAMES_NO_ASSET}
    if not products:
        return True
    source_issue = CtemSignal.evidence["source_issue"].as_string()
    rows = await db.execute(
        select(source_issue, CtemSignal.evidence["assets"]).where(
            CtemSignal.organization_id == case.organization_id,
            CtemSignal.case_id == case.id,
            source_issue.in_(sorted(products)),
        )
    )
    named: dict[str, list[str]] = {}
    for key, assets in rows.all():
        named.setdefault(str(key), []).extend(str(a) for a in (assets if isinstance(assets, list) else []) if a)
    for key, assets in named.items():
        member = products[key]
        issues[key] = SourceIssue(
            source=member.source, external_id=member.external_id, name=key, assets=tuple(dict.fromkeys(assets))
        )
    return len(named) == len(products)


async def inventory_index(db: AsyncSession, organization_id: uuid.UUID) -> Any:
    """The identifier index of *organization_id*, for several :func:`case_devices`; ``None`` when it cannot be read."""
    from app.services.inventory import asset_store

    try:
        index = await identifier_index.held_identifier_index(organization_id)
        if index is None:
            async with db.begin_nested():
                index = await asset_store.identifier_index(db, organization_id)
        return index
    except Exception:  # the inventory never breaks a pass
        logger.warning("CTEM case devices: the inventory index could not be read", exc_info=True)
        return None


async def _inventory(
    db: AsyncSession,
    organization_id: uuid.UUID,
    signals: Mapping[str, CaseSignal],
    issues: Mapping[str, SourceIssue],
    index: Any = None,
) -> tuple[dict[str, list[tuple[str, str]]], frozenset[str], Mapping[str, tuple[str, str]]] | None:
    """What each name matches, which raised assets are still held and the asset of each device id; ``None`` unread.

    The lookup of the case page (``case_assets.name_candidates``) in its strict form: a read that fails
    is told apart from a name that matches nothing. The raised assets are read from the table, never from the
    held index, which may be minutes old: they decide whether a member closes.
    """
    from app.models.organization_asset import OrganizationAsset

    names = [name for issue in issues.values() for name in issue.assets]
    recorded = [name for issue in issues.values() for name in issue.assets_not_in_inventory]
    raised = {
        uuid.UUID(on[2]) for s in signals.values() if (on := _RAISED_ON.search(s.dedupe_key)) and on[1] == "asset"
    }
    if not names and not recorded:
        return {}, frozenset(), {}
    index = index if index is not None else await inventory_index(db, organization_id)
    if index is None:
        return None
    try:
        async with db.begin_nested():
            candidates = await ctem_case_assets.name_candidates(
                db, organization_id, names, recorded=recorded, index=index, strict=True
            )
            held = await db.execute(
                select(OrganizationAsset.id).where(
                    OrganizationAsset.organization_id == organization_id, OrganizationAsset.id.in_(raised)
                )
            )
            devices = await case_signal_devices.assets_by_device(
                db, organization_id, {i.device_id for i in issues.values()}
            )
            return candidates, frozenset(str(asset_id) for asset_id in held.scalars()), devices
    except Exception:  # the inventory never breaks a join or a pass
        logger.warning("CTEM case devices: the inventory could not be read", exc_info=True)
        return None
