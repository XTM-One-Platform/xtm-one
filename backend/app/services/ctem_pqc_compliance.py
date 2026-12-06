# SPDX-License-Identifier: Apache-2.0

"""Post-quantum compliance: the readiness work mapped to its dated requirements (#3975).

The readiness roll-up (``ctem_pqc_readiness``, #3939) records one ``pqc_readiness`` signal
per asset group with debt and opens one "Migrate cryptography" case per group. This module
reads those signals, their cases and the measured OpenAEV ``tls-pqc`` verdicts, and answers,
for each requirement of :data:`REQUIREMENTS`, what it covers and where the organization
stands against its deadline. No model call and no write: the view and the audit export are
reads of what the loop already stored.

A requirement covers endpoint issues (``classical_kex``, ``legacy_tls``, ``cert_debt``,
``ca_p256``). A group counts against it while its readiness case is open, or while no case
holds its signal yet; a resolved case clears the group, an accepted risk is counted apart.

Status, at ``now``:

- ``no_data``: no TLS endpoint was read yet;
- ``ready``: no open debt the requirement covers;
- ``migrating``: open debt, the deadline more than :data:`AT_RISK_DAYS` away;
- ``at_risk``: open debt, the deadline within :data:`AT_RISK_DAYS`;
- ``overdue``: open debt, the deadline passed.

Design: ``dev-docs/ctem-attack-surface.md`` (post-quantum compliance).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from app.services import ctem_pqc_readiness as readiness

#: A deadline this close (in days) puts a requirement with open debt at risk.
AT_RISK_DAYS = 365
#: The issue an endpoint carries when its chain holds an ECDSA P-256 authority (a subset of ``cert_debt``).
CA_P256 = "ca_p256"
#: Readiness signals and measured verdicts read per request.
READ_CAP = 2000
#: Statuses, the most urgent first (the order the view sorts by).
STATUSES: tuple[str, ...] = ("overdue", "at_risk", "migrating", "ready", "no_data")


@dataclass(frozen=True)
class Requirement:
    """One dated requirement and the endpoint issues it covers."""

    key: str
    authority: str
    title: str
    deadline: date
    covers: tuple[str, ...]
    reference: str
    #: An earlier milestone of the same requirement, shown beside the deadline (``None``: none).
    milestone: date | None = None
    milestone_label: str = ""

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "key": self.key,
            "authority": self.authority,
            "title": self.title,
            "deadline": self.deadline.isoformat(),
            "covers": list(self.covers),
            "reference": self.reference,
        }
        if self.milestone is not None:
            out["milestone"] = {"date": self.milestone.isoformat(), "label": self.milestone_label}
        return out


#: The requirements, the nearest deadline first. Dates as the authorities published them.
REQUIREMENTS: tuple[Requirement, ...] = (
    Requirement(
        key="nist-sp-800-52r2-tls",
        authority="NIST SP 800-52 Rev. 2 (US federal)",
        title="TLS 1.2 minimum and TLS 1.3 support on every server",
        deadline=date(2024, 1, 1),
        covers=(readiness.LEGACY_TLS,),
        reference="https://csrc.nist.gov/pubs/sp/800/52/r2/final",
    ),
    Requirement(
        key="chrome-ecdsa-p256-ca",
        authority="Google Chrome root program",
        title="No ECDSA P-256 certificate authority in a presented chain",
        deadline=date(2027, 3, 15),
        covers=(CA_P256,),
        reference="https://www.chromium.org/Home/chromium-security/root-ca-policy/",
    ),
    Requirement(
        key="nist-ir-8547-deprecated",
        authority="NIST IR 8547 (US federal)",
        title="Quantum-vulnerable key establishment and signatures deprecated",
        deadline=date(2030, 12, 31),
        covers=(readiness.CLASSICAL_KEX, readiness.CERT_DEBT),
        reference="https://csrc.nist.gov/pubs/ir/8547/ipd",
    ),
    Requirement(
        key="cnsa-2-0-web-cloud",
        authority="NSA CNSA 2.0",
        title="Quantum-resistant key exchange used exclusively by web servers and cloud services",
        deadline=date(2033, 12, 31),
        covers=(readiness.CLASSICAL_KEX,),
        reference="https://media.defense.gov/2022/Sep/07/2003071836/-1/-1/0/CSI_CNSA_2.0_FAQ_.PDF",
        milestone=date(2025, 12, 31),
        milestone_label="support and prefer",
    ),
    Requirement(
        key="nist-ir-8547-disallowed",
        authority="NIST IR 8547 (US federal)",
        title="Quantum-vulnerable key establishment and signatures disallowed",
        deadline=date(2035, 12, 31),
        covers=(readiness.CLASSICAL_KEX, readiness.CERT_DEBT),
        reference="https://csrc.nist.gov/pubs/ir/8547/ipd",
    ),
)


@dataclass
class GroupState:
    """One readiness group as the compliance view reads it."""

    group: str
    #: Issue to the number of endpoints of the group carrying it (the evidence totals).
    counts: dict[str, int]
    endpoints_total: int
    unknown_total: int
    case_id: str | None = None
    case_state: str | None = None
    case_title: str | None = None
    signal_id: str | None = None
    last_seen_at: datetime | None = None
    endpoints: list[dict[str, Any]] = field(default_factory=list)
    #: False when the evidence predates the ``ca_p256`` count (recorded before #3975).
    ca_known: bool = True

    @property
    def open(self) -> bool:
        """Debt still owed: the case is open, or no case holds the signal yet."""
        from app.models.ctem_case import OPEN_STATES

        return self.case_state is None or self.case_state in OPEN_STATES

    @property
    def accepted(self) -> bool:
        return self.case_state == "accepted_risk"


def group_of_signal(signal_id: str, evidence: Any, last_seen_at: datetime | None) -> GroupState | None:
    """The :class:`GroupState` of one readiness signal's evidence, ``None`` when it carries none (pure)."""
    data = evidence.get("pqc_readiness") if isinstance(evidence, dict) else None
    if not isinstance(data, dict) or not data.get("group"):
        return None
    endpoints = [e for e in data.get("endpoints") or [] if isinstance(e, dict)]
    counts = {
        readiness.CLASSICAL_KEX: _int(data.get("classical_kex")),
        readiness.LEGACY_TLS: _int(data.get("legacy_tls")),
        readiness.CERT_DEBT: _int(data.get("cert_debt")),
        CA_P256: _int(data.get(CA_P256)),
    }
    return GroupState(
        group=str(data["group"]),
        counts=counts,
        endpoints_total=_int(data.get("endpoints_total")),
        unknown_total=_int(data.get("unknown_total")),
        signal_id=signal_id,
        last_seen_at=last_seen_at,
        endpoints=endpoints,
        # Evidence recorded before #3975 carries no ca_p256 count: the next pass records it (its fingerprint marks it).
        ca_known=CA_P256 in data or not counts[readiness.CERT_DEBT],
    )


def _int(value: Any) -> int:
    try:
        return max(int(value or 0), 0)
    except (TypeError, ValueError):
        return 0


def status_of(requirement: Requirement, open_endpoints: int, *, read_any: bool, today: date) -> str:
    """The status of *requirement* given the open endpoints it covers (pure)."""
    if not read_any:
        return "no_data"
    if open_endpoints == 0:
        return "ready"
    days = (requirement.deadline - today).days
    if days < 0:
        return "overdue"
    if days <= AT_RISK_DAYS:
        return "at_risk"
    return "migrating"


def build(
    groups: Iterable[GroupState],
    measured: Mapping[str, int],
    *,
    now: datetime,
    requirements: Iterable[Requirement] = REQUIREMENTS,
) -> dict[str, Any]:
    """The compliance view (pure): per requirement its status, counts and the groups it covers.

    *measured*: ``{kex_class: endpoints}`` of the measured ``tls-pqc`` verdicts.
    """
    today = now.astimezone(UTC).date()
    states = sorted(groups, key=lambda g: g.group.lower())
    read_any = bool(states) or bool(sum(measured.values()))
    rows: list[dict[str, Any]] = []
    for requirement in requirements:
        covering: list[dict[str, Any]] = []
        open_endpoints = accepted_endpoints = cleared_endpoints = 0
        cases: set[str] = set()
        partial = False
        for g in states:
            if CA_P256 in requirement.covers and not g.ca_known and g.open:
                partial = True
            hit = max((g.counts.get(issue, 0) for issue in requirement.covers), default=0)
            if not hit:
                continue
            if g.open:
                open_endpoints += hit
            elif g.accepted:
                accepted_endpoints += hit
            else:
                cleared_endpoints += hit
            if g.case_id:
                cases.add(g.case_id)
            covering.append(
                {
                    "group": g.group,
                    "endpoints": hit,
                    "case_id": g.case_id,
                    "case_state": g.case_state,
                    "open": g.open,
                }
            )
        status = status_of(requirement, open_endpoints, read_any=read_any, today=today)
        rows.append(
            {
                **requirement.as_dict(),
                "status": status,
                "days_left": (requirement.deadline - today).days,
                "open_endpoints": open_endpoints,
                "accepted_endpoints": accepted_endpoints,
                "cleared_endpoints": cleared_endpoints,
                "groups": covering,
                "case_ids": sorted(cases),
                # True: a group's evidence predates the split of certificate debt, read again on its next change.
                "partial": partial,
            }
        )
    rows.sort(key=lambda r: (STATUSES.index(r["status"]), r["deadline"]))
    return {
        "as_of": now.astimezone(UTC).isoformat(),
        "at_risk_days": AT_RISK_DAYS,
        "requirements": rows,
        "counts": {s: sum(1 for r in rows if r["status"] == s) for s in STATUSES},
        "groups": {
            "total": len(states),
            "open": sum(1 for g in states if g.open),
            "endpoints": sum(g.endpoints_total for g in states),
            "unknown": sum(g.unknown_total for g in states),
        },
        "measured": dict(measured),
    }


# ── reads ───────────────────────────────────────────────────────────────────


async def _readiness_signals(db: Any, organization_id: uuid.UUID, recorded_by: str | None) -> list[Any]:
    from sqlalchemy import select

    from app.models.ctem_signal import CtemSignal
    from app.services import ctem_signals

    statement = (
        select(CtemSignal)
        .where(
            CtemSignal.organization_id == organization_id,
            CtemSignal.recorded_by == ctem_signals.SYSTEM_ACTOR,
            CtemSignal.dedupe_key.like(f"%:{readiness.DETAIL}"),
        )
        .order_by(CtemSignal.last_seen_at.desc())
        .limit(READ_CAP)
    )
    # The roll-up records as the system; a reader holding a CTEM right reads the organization's (#2441).
    if recorded_by is not None and recorded_by != ctem_signals.SYSTEM_ACTOR:
        return []
    return list((await db.execute(statement)).scalars())


async def _measured_signals(db: Any, organization_id: uuid.UUID, recorded_by: str | None) -> list[Any]:
    from sqlalchemy import Text, cast, select

    from app.models.ctem_signal import CtemSignal

    statement = (
        select(CtemSignal)
        .where(
            CtemSignal.organization_id == organization_id,
            cast(CtemSignal.evidence, Text).contains(f'"{readiness.MEASURED_EVIDENCE}"'),
        )
        .order_by(CtemSignal.last_seen_at.desc())
        .limit(READ_CAP)
    )
    if recorded_by is not None:
        statement = statement.where(CtemSignal.recorded_by == recorded_by)
    return list((await db.execute(statement)).scalars())


def measured_verdicts(signals: Iterable[Any]) -> list[dict[str, Any]]:
    """The latest measured verdict per endpoint, newest first (pure over the signal rows)."""
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for s in signals:
        found = readiness.measured_of(getattr(s, "evidence", None))
        if found is None or found[0] in seen:
            continue
        seen.add(found[0])
        when = getattr(s, "last_seen_at", None)
        out.append(
            {
                "endpoint": found[0],
                "kex_class": found[1],
                "observed_at": when.isoformat() if isinstance(when, datetime) else None,
                "source": getattr(s, "source_provider", None),
                "source_ref": getattr(s, "source_external_id", None),
                "signal_id": str(getattr(s, "id", "")) or None,
            }
        )
    return out


async def read(
    db: Any, organization_id: uuid.UUID, *, recorded_by: str | None, now: datetime | None = None
) -> dict[str, Any]:
    """The compliance view of an organization, with the groups and verdicts behind it."""
    from sqlalchemy import select

    from app.models.ctem_case import CtemCase

    now = now or datetime.now(UTC)
    groups: dict[str, GroupState] = {}
    for signal in await _readiness_signals(db, organization_id, recorded_by):
        state = group_of_signal(str(signal.id), signal.evidence, signal.last_seen_at)
        if state is None or state.group.lower() in groups:
            continue
        state.case_id = str(signal.case_id) if signal.case_id else None
        groups[state.group.lower()] = state
    case_ids = [uuid.UUID(g.case_id) for g in groups.values() if g.case_id]
    if case_ids:
        rows = await db.execute(
            select(CtemCase.id, CtemCase.state, CtemCase.title, CtemCase.demo).where(
                CtemCase.organization_id == organization_id, CtemCase.id.in_(case_ids)
            )
        )
        found = {str(cid): (state, title, demo) for cid, state, title, demo in rows.all()}
        for g in groups.values():
            hit = found.get(g.case_id or "")
            if hit is None or hit[2]:
                g.case_id = None
                continue
            g.case_state, g.case_title = hit[0], hit[1]
    verdicts = measured_verdicts(await _measured_signals(db, organization_id, recorded_by))
    measured: dict[str, int] = {}
    for v in verdicts:
        measured[v["kex_class"]] = measured.get(v["kex_class"], 0) + 1
    body = build(groups.values(), measured, now=now)
    body["group_rows"] = [
        {
            "group": g.group,
            "endpoints_total": g.endpoints_total,
            "unknown_total": g.unknown_total,
            "counts": g.counts,
            "case_id": g.case_id,
            "case_state": g.case_state,
            "case_title": g.case_title,
            "open": g.open,
            "last_seen_at": g.last_seen_at.isoformat() if g.last_seen_at else None,
        }
        for g in sorted(groups.values(), key=lambda g: g.group.lower())
    ]
    body["_groups"] = list(groups.values())
    body["_verdicts"] = verdicts
    return body


async def evidence_export(
    db: Any, organization_id: uuid.UUID, *, recorded_by: str | None, now: datetime | None = None
) -> dict[str, Any]:
    """The audit export: the view, every requirement's covering groups with their listed endpoint
    verdicts, the measured ``tls-pqc`` verdicts, and the state history of each covering case."""
    from app.services import ctem_cases_store as store

    body = await read(db, organization_id, recorded_by=recorded_by, now=now)
    groups: list[GroupState] = body.pop("_groups")
    verdicts: list[dict[str, Any]] = body.pop("_verdicts")
    case_ids = [uuid.UUID(g.case_id) for g in groups if g.case_id]
    history = await store.events_of(db, case_ids) if case_ids else {}
    return {
        "kind": "xtm-one.ctem.pqc-compliance-evidence",
        "version": 1,
        "view": body,
        "groups": [
            {
                "group": g.group,
                "signal_id": g.signal_id,
                "case_id": g.case_id,
                "case_state": g.case_state,
                "endpoints_listed": g.endpoints,
                "endpoints_total": g.endpoints_total,
                "unknown_total": g.unknown_total,
            }
            for g in groups
        ],
        "measured_verdicts": verdicts,
        "case_history": {
            str(cid): [
                {
                    "at": e.at.isoformat() if e.at else None,
                    "kind": e.kind,
                    "from": e.from_value,
                    "to": e.to_value,
                    "actor": e.actor,
                    "reason": (e.reason or "")[:500] or None,
                }
                for e in events
                if e.kind in ("created", "state", "validation", "gate", "owner", "due")
            ]
            for cid, events in history.items()
        },
    }


def public(body: Mapping[str, Any]) -> dict[str, Any]:
    """*body* without the internal keys :func:`read` keeps for the export."""
    return {k: v for k, v in body.items() if not k.startswith("_")}
