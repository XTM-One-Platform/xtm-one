# SPDX-License-Identifier: Apache-2.0

"""The members of a case that name the same advisory."""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

from sqlalchemy import String, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.services.ctem.assets import case_signal_devices, primary_assets, settled_devices, signal_facts
from app.services.ctem.risks import case_keys, close_reasons
from app.services.ctem.signals import signals as ctem_signals

#: Open members a join compares against; a case past it joins the signal as its own row (never a wrong fold).
MEMBER_SCAN_LIMIT = 2000


#: The decision key naming the member a joining signal folded into.
FOLDED_INTO = "folded_into_member"


#: The evidence key of the source's own id of the entry (repository, branch, image) a finding sits on (#6580).
SOURCE_ENTRY_EVIDENCE = "source_entry"


_GHSA_ID = re.compile(r"\bGHSA(?:-[0-9a-z]{4}){3}\b", re.IGNORECASE)


#: The evidence keys a source names an advisory id in.
_ADVISORY_KEYS: tuple[str, ...] = ("ghsa_id", "cve", "cve_id", "cves")


#: ``(source, CVEs, assets)`` of a member signal (:func:`member_identity`).
Identity = tuple[str, tuple[str, ...], tuple[str, ...]]


def member_identity(signal: Any, devices: Mapping[str, str] | None = None) -> Identity | None:
    """``(source, CVEs, assets)`` of a member signal; ``None`` when it names no CVE (pure).

    The source is the signal's provider (lower case), the CVEs every CVE id it names
    (``case_keys.signal_cves``), the assets the inventory names its decision matched, case folded.
    *devices* (:func:`_devices_of`, #6688) maps the device ids the inventory holds to their asset: a signal that
    carries one is on that asset, else on that id. Without it, names alone are compared.
    """
    cves = tuple(sorted(case_keys.signal_cves(signal)))
    if not cves:
        return None
    provider = str(getattr(signal, "source_provider", "") or "").strip().lower()
    if devices is not None and (device := case_signal_devices.device_of(signal)):
        return provider, cves, (f"asset:{devices[device]}" if device in devices else f"device:{device}",)
    assets = tuple(sorted({a.casefold() for a in primary_assets.decision_assets(getattr(signal, "decision", None))}))
    return provider, cves, assets


async def devices_of(db: AsyncSession, organization_id: uuid.UUID, signals: Iterable[Any]) -> dict[str, str]:
    """Per device id the *signals* carry, its inventory asset (#6688); an id the inventory lacks is left out."""
    wanted = {device for s in signals if (device := case_signal_devices.device_of(s))}
    return (
        {d: asset.id for d, asset in (await case_signal_devices.assets_by_device(db, organization_id, wanted)).items()}
        if wanted
        else {}
    )


def identities_match(left: Identity | None, right: Identity | None) -> bool:
    """Whether two identities are of one source and the same CVEs, whatever their assets (pure)."""
    return left is not None and right is not None and left[:2] == right[:2]


def advisory_ids(signal: Any) -> set[str]:
    """Every GHSA and CVE id *signal* names, upper case (#6580, pure)."""
    held = getattr(signal, "evidence", None)
    evidence: dict[str, Any] = held if isinstance(held, dict) else {}
    values: list[object] = [getattr(signal, "subject_ref", None), getattr(signal, "subject_label", None)]
    for name in _ADVISORY_KEYS:
        raw = evidence.get(name)
        values.extend(raw if isinstance(raw, list) else [raw])
    ghsa = {m.group(0).upper() for v in values if isinstance(v, str) for m in _GHSA_ID.finditer(v)}
    return ghsa | {str(cve).upper() for cve in case_keys.signal_cves(signal)}


def advisory_identity(signal: Any) -> tuple[str, ...] | None:
    """The identity of a dependency finding known by its GHSA id alone (#6580, pure); ``None`` when a part is unknown.

    ``(source, GHSA ids, package, installed version, repository, file, source entry)``, case folded. A signal
    naming a CVE keeps :func:`member_identity`. The installed version may be empty (unknown on both sides
    compares equal); any other unknown part answers ``None``: the finding is never claimed identical.
    """
    evidence = getattr(signal, "evidence", None)
    if not isinstance(evidence, dict) or case_keys.signal_cves(signal):
        return None

    def said(name: str) -> str:
        return str(evidence.get(name) or "").strip().casefold()

    known = (
        str(getattr(signal, "source_provider", "") or "").strip().lower(),
        " ".join(sorted(advisory_ids(signal))),
        signal_facts.affected_package(evidence).casefold(),
        said("code_repo_name") or said("container_repo_name"),
        said("affected_file"),
        said(SOURCE_ENTRY_EVIDENCE),
    )
    return (*known, said("installed_version")) if all(known) else None


def join_identity(signal: Any) -> tuple[Any, ...] | None:
    """What a joining signal is compared by: its CVE identity, else its advisory identity (#6580, pure)."""
    return member_identity(signal) or advisory_identity(signal)


def unmatched_devices(signal: Any) -> frozenset[str]:
    """The devices *signal* names that its decision matched to no inventory asset, case folded (#6739, pure).

    :func:`member_identity` compares the matched assets alone: two signals on two devices the inventory lacks have the
    same one, and folding them would take one device from the case. A decision that recorded no match reads the evidence.
    None for a signal that carries a device id: :func:`member_identity` compares that id, whatever name it goes by.
    """
    if case_signal_devices.device_of(signal):
        return frozenset()
    held = getattr(signal, "decision", None)
    decision: dict[str, Any] = held if isinstance(held, dict) else {}
    if isinstance(decision.get("reconcile"), dict):
        return frozenset(a.casefold() for a in primary_assets.decision_unmatched_assets(decision, signal))
    kind, ref = getattr(signal, "subject_kind", None), getattr(signal, "subject_ref", None)
    return frozenset(settled_devices.named_devices(kind, ref, getattr(signal, "evidence", None)).names)


def member_join(case_id: Any, *, open_only: bool) -> Any:
    clause = (
        (CtemCaseIssue.case_id == case_id)
        & (CtemCaseIssue.source == close_reasons.SIGNAL_SOURCE)
        & (CtemCaseIssue.external_id == cast(CtemSignal.id, String))
    )
    return clause & CtemCaseIssue.open.is_(True) if open_only else clause


async def open_member_like(db: AsyncSession, signal: CtemSignal, case_id: uuid.UUID) -> CtemSignal | None:
    """The oldest open member signal of *case_id* with the identity of *signal*, else ``None``."""
    identity = join_identity(signal)
    if identity is None:
        return None
    query = (
        select(CtemSignal)
        .join(CtemCaseIssue, member_join(case_id, open_only=True))
        .where(
            CtemSignal.organization_id == signal.organization_id,
            func.lower(CtemSignal.source_provider) == identity[0],
        )
        .order_by(CtemSignal.first_seen_at, CtemSignal.id)
        .limit(MEMBER_SCAN_LIMIT)
    )
    if signal.id is not None:
        query = query.where(CtemSignal.id != signal.id)
    unmatched = unmatched_devices(signal)
    rows = [row for row in (await db.execute(query)).scalars() if unmatched_devices(row) == unmatched]
    names = member_identity(signal)
    if names is None:
        return next((row for row in rows if join_identity(row) == identity), None)
    rows = [row for row in rows if identities_match(member_identity(row), names)]
    if not rows:
        return None
    devices = await devices_of(db, signal.organization_id, [signal, *rows])
    own = member_identity(signal, devices)
    return next((row for row in rows if member_identity(row, devices) == own), None)


def fold_into_member(member: CtemSignal, signal: CtemSignal, *, now: datetime) -> None:
    """Record *signal* as a sighting of *member*: evidence merged, count summed, last seen widened."""
    member.evidence = ctem_signals.merge_evidence(dict(member.evidence or {}), dict(signal.evidence or {}))
    member.seen_count = int(member.seen_count or 1) + int(signal.seen_count or 1)
    if signal.last_seen_at and (member.last_seen_at is None or signal.last_seen_at > member.last_seen_at):
        member.last_seen_at = signal.last_seen_at
    member.updated_at = now
    decision = signal.decision if isinstance(signal.decision, dict) else {}
    signal.decision = {**decision, FOLDED_INTO: f"{close_reasons.SIGNAL_SOURCE}:{member.id}"}


async def _row_of(db: AsyncSession, case_id: uuid.UUID, external_id: str) -> CtemCaseIssue | None:
    return (
        await db.execute(
            select(CtemCaseIssue).where(
                CtemCaseIssue.case_id == case_id,
                CtemCaseIssue.source == close_reasons.SIGNAL_SOURCE,
                CtemCaseIssue.external_id == external_id,
            )
        )
    ).scalar_one_or_none()


async def member_of(db: AsyncSession, signal: CtemSignal) -> CtemCaseIssue | None:
    """The issue row that stands for *signal* on its case: its own, else the one it folded into (#6580).

    A signal release 1.261228.1 folded names no member: it is found by its CVE identity.
    """
    case_id = signal.case_id
    if case_id is None:
        return None
    row = await _row_of(db, case_id, str(signal.id))
    if row is not None:
        return row
    ref = str((signal.decision or {}).get(FOLDED_INTO) or "") if isinstance(signal.decision, dict) else ""
    if ref.startswith(f"{close_reasons.SIGNAL_SOURCE}:"):
        row = await _row_of(db, case_id, ref.partition(":")[2])
        if row is not None:
            return row
    identity = member_identity(signal)
    if identity is None:
        return None
    found = await db.execute(
        select(CtemCaseIssue, CtemSignal)
        .join(CtemSignal, member_join(case_id, open_only=False))
        .where(func.lower(CtemSignal.source_provider) == identity[0])
        .order_by(CtemSignal.first_seen_at, CtemSignal.id)
        .limit(MEMBER_SCAN_LIMIT)
    )
    rows = [(issue, other) for issue, other in found.all() if identities_match(member_identity(other), identity)]
    if not rows:
        return None
    devices = await devices_of(db, signal.organization_id, [signal, *(other for _issue, other in rows)])
    own = member_identity(signal, devices)
    return next((issue for issue, other in rows if member_identity(other, devices) == own), None)
