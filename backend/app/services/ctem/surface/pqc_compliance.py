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

A deadline at risk raises a decision (:func:`sweep_deadline_risks`, run by the case sweep): each
open readiness case that covers a requirement ``at_risk`` or ``overdue`` gets one ``deadline_risk``
case event and one ``ctem_case.deadline_at_risk`` platform event per requirement and status, so the
fleet that owns the case files its decision; a status that moves (``at_risk`` to ``overdue``) raises
it again, a replayed sweep never does.

Design: ``dev-docs/ctem-attack-surface.md`` (post-quantum compliance).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from app.services.ctem.risks import case_events
from app.services.ctem.scoping import case_history, pending_events
from app.services.ctem.signals import signals as ctem_signals
from app.services.ctem.surface import pqc_readiness as readiness

#: A deadline this close (in days) puts a requirement with open debt at risk.
AT_RISK_DAYS = 365
#: The issue an endpoint carries when its chain holds an ECDSA P-256 authority (a subset of ``cert_debt``).
CA_P256 = "ca_p256"
#: Readiness signals and measured verdicts read per request.
READ_CAP = 2000
#: Statuses, the most urgent first (the order the view sorts by).
STATUSES: tuple[str, ...] = ("overdue", "at_risk", "migrating", "ready", "no_data")
#: The statuses that raise a decision on each open case covering the requirement.
RISK_STATUSES: tuple[str, ...] = ("overdue", "at_risk")
#: The case event kind written once per (case, requirement, status) at risk.
DEADLINE_RISK = "deadline_risk"
#: The platform event the case sweep raises with it (``platform_events.PLATFORM_EVENTS``).
CASE_DEADLINE_AT_RISK = "ctem_case.deadline_at_risk"
#: Organizations one sweep reads for deadline risks.
RISK_ORG_CAP = 200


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
    #: Endpoints per exact issue set (``"cert_debt,classical_kex"``: n); empty when the evidence predates it.
    issue_sets: dict[str, int] = field(default_factory=dict)

    def endpoints_owing(self, covers: Iterable[str]) -> int:
        """The distinct endpoints owing at least one issue of *covers*.

        Read from the issue sets; evidence recorded before them falls back to the largest single
        count, a lower bound when the issues sit on different endpoints.
        """
        wanted = set(covers)
        if self.issue_sets:
            return sum(n for key, n in self.issue_sets.items() if wanted & set(key.split(",")))
        return max((self.counts.get(issue, 0) for issue in wanted), default=0)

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
        issue_sets=_issue_sets(data.get("issue_sets")),
    )


def _issue_sets(value: Any) -> dict[str, int]:
    if not isinstance(value, dict):
        return {}
    return {str(k): n for k, v in value.items() if (n := _int(v))}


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
            hit = g.endpoints_owing(requirement.covers)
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
    body = await read(db, organization_id, recorded_by=recorded_by, now=now)
    groups: list[GroupState] = body.pop("_groups")
    verdicts: list[dict[str, Any]] = body.pop("_verdicts")
    case_ids = [uuid.UUID(g.case_id) for g in groups if g.case_id]
    history = await case_history.events_of(db, case_ids) if case_ids else {}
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


# ── a deadline at risk raises a decision ────────────────────────────────────


def risk_marker(requirement_key: str, status: str) -> str:
    """The ``to_value`` of a ``deadline_risk`` case event: one per requirement and status (pure)."""
    return f"{requirement_key}:{status}"[:300]


def risks_of(body: Mapping[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Case id to the requirements at risk or overdue its open group owes (pure over :func:`build`)."""
    out: dict[str, list[dict[str, Any]]] = {}
    for row in body.get("requirements") or []:
        if row.get("status") not in RISK_STATUSES:
            continue
        for g in row.get("groups") or []:
            if not g.get("open") or not g.get("case_id"):
                continue
            out.setdefault(str(g["case_id"]), []).append(
                {
                    "requirement": row["key"],
                    "requirement_status": row["status"],
                    "deadline": row["deadline"],
                    "days_left": row.get("days_left"),
                    "title": row.get("title"),
                    "endpoints": g.get("endpoints", 0),
                }
            )
    return out


def risk_reason(risk: Mapping[str, Any]) -> str:
    """The case event reason of one risk, in plain words (pure)."""
    days = risk.get("days_left")
    when = f"{-days} days past the deadline" if isinstance(days, int) and days < 0 else f"{days} days to the deadline"
    return (
        f"{risk.get('title') or risk['requirement']} ({risk['requirement']}), deadline {risk['deadline']}: "
        f"{risk['requirement_status']}, {when}, {risk.get('endpoints', 0)} endpoint(s) still owe it"
    )


async def _risk_organizations(db: Any) -> list[uuid.UUID]:
    from sqlalchemy import select

    from app.models.ctem_signal import CtemSignal

    statement = (
        select(CtemSignal.organization_id)
        .where(
            CtemSignal.recorded_by == ctem_signals.SYSTEM_ACTOR,
            CtemSignal.dedupe_key.like(f"%:{readiness.DETAIL}"),
            CtemSignal.case_id.is_not(None),
        )
        .distinct()
        .limit(RISK_ORG_CAP)
    )
    return [org for org in (await db.execute(statement)).scalars() if org is not None]


async def sweep_deadline_risks(db: Any, *, events: Any = None, now: datetime | None = None) -> int:
    """Raise one decision per open readiness case and requirement at risk or overdue; how many. The caller commits.

    Writes a ``deadline_risk`` case event (``to_value`` :func:`risk_marker`) and queues
    :data:`CASE_DEADLINE_AT_RISK`, whose id is one per case, requirement and status: the event
    already written on the case is read first, so a replayed sweep raises nothing. No model call.
    """
    from sqlalchemy import select

    from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent

    now = now or datetime.now(UTC)
    raised = 0
    for organization_id in await _risk_organizations(db):
        risks = risks_of(await read(db, organization_id, recorded_by=None, now=now))
        ids = [uuid.UUID(cid) for cid in risks]
        if not ids:
            continue
        cases = (
            (
                await db.execute(
                    select(CtemCase).where(
                        CtemCase.id.in_(ids), CtemCase.state.in_(OPEN_STATES), CtemCase.demo.is_(False)
                    )
                )
            )
            .scalars()
            .all()
        )
        if not cases:
            continue
        seen = {
            (str(cid), value)
            for cid, value in (
                await db.execute(
                    select(CtemCaseEvent.case_id, CtemCaseEvent.to_value).where(
                        CtemCaseEvent.case_id.in_([c.id for c in cases]), CtemCaseEvent.kind == DEADLINE_RISK
                    )
                )
            ).all()
        }
        for case in cases:
            for risk in risks.get(str(case.id), []):
                marker = risk_marker(risk["requirement"], risk["requirement_status"])
                if (str(case.id), marker) in seen:
                    continue
                seen.add((str(case.id), marker))
                db.add(
                    case_events.case_event(
                        case.id, "system", DEADLINE_RISK, now, to_value=marker, reason=risk_reason(risk)
                    )
                )
                raised += 1
                if events is not None:
                    data = pending_events.case_data(case)
                    data.update(
                        requirement=risk["requirement"],
                        requirement_status=risk["requirement_status"],
                        deadline=risk["deadline"],
                    )
                    events.add(
                        CASE_DEADLINE_AT_RISK, data, pending_events.event_id_of(CASE_DEADLINE_AT_RISK, case, marker)
                    )
                    events.frame(case, DEADLINE_RISK, now)
    return raised
