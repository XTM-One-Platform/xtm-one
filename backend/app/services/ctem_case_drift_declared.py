# SPDX-License-Identifier: Apache-2.0

"""An attack-surface drift on a host the inventory declares by then opens no case, and closes its case (#4026).

A ``surface_drift`` ``new_host`` signal says a host answers on the attack surface while
the inventory does not declare it. The inventory moves after the pass that raised it
(an OpenAEV or Intune sync writes the record, a person types it, an owner is set), so
the drift may no longer hold when it is decided or while its case is open. Rules only,
read on the hydrated profile (the asset records, #1543) with the pass's own matcher
(:func:`app.services.ctem_attack_surface.declared_match`):

- :func:`drop_if_declared`, at decision time (the opening of the case,
  :func:`app.services.ctem_case_loop.open_from_signal`): a drift signal whose host is
  declared opens no case; it is discarded with the reason code ``declared_since`` and the
  record that matched (name, source, owner) in its decision;
- :func:`close_declared_drift_cases`, from the scheduled case sweep: an open case whose
  every open member is a drift signal on a host declared since is resolved
  ``not_relevant`` (never ``not_exposed``: a declared host is not proof it is not
  exposed) with the evidence ``host declared since``, its open decisions cancelled; a
  case with any other open member keeps its state; a case whose gate waits for a person
  at the owning fleet's autonomy level gets the close proposed in its history once, the
  person decides (the rule of ``ctem_case_asset_retire``, #3802).

Declared is not safe (#4235): a declaration answers "is the host known?", never "is it exposed?".
A drift signal whose evidence records an open port, a service or a CVE (:func:`exposure_of`) is
never discarded, closed or proposed for close on the declared rule: its case stays open, carries
the declared record next to the ports in the signal's evidence and is retitled as the exposure of
a declared host (:func:`exposed_title`), once. A case the sweep closed on the declared rule before
that guard, one of whose closed members records an exposure, is reopened once with those members
(:func:`reopen_exposed_declared_cases`). Only a drift with no recorded port, service or CVE closes
on "host declared since", as before.

The caller commits and publishes the pending events.

The sweep step is bounded (#4084): with a *deadline* it stops before the next inventory read
or case past it, and it locks each case with ``SKIP LOCKED``, so a case row another writer
(or a cancelled sweep whose transaction the server has not ended yet) still holds is left to
the next sweep instead of blocking the step past the pass budget.
"""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import String, and_, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseIssue
from app.models.ctem_signal import CtemSignal

logger = logging.getLogger(__name__)

#: The trigger path and detail of the drift this module reads.
DRIFT_PATH = "surface_drift"
NEW_HOST = "new_host"
#: The key prefix of an OpenAEV ``asset_created`` drift (#4201), swept too (#4233).
OPENAEV_DRIFT = "surface_drift:openaev:"
#: The reason code of a drift signal discarded at decision time, and the evidence of a case it closes.
REASON_CODE = "declared_since"
DECLARED_SINCE = "host declared since"
#: How a case closed on a declared host resolves: the drift no longer applies, nothing proves the host safe.
RESOLUTION = "not_relevant"
#: Most drift signals one sweep reads.
PASS_BATCH = 2000
#: The reason code of a declared host whose drift still records an exposure (#4235): it holds.
DECLARED_BUT_EXPOSED = "declared_but_exposed"
#: The evidence of the note and title change written on such a case, and the key of the record in the signal evidence.
EXPOSED_EVIDENCE = "host declared, still exposed"
RECORD_KEY = "declared_record"
#: The reason of the reopen of a case closed on the declared rule over a recorded exposure (#4235).
REOPEN_REASON = "reopened: closed as host declared since while its drift records open ports, services or CVEs (#4235)"
#: Most closed cases one sweep reads for that reopen.
HEAL_BATCH = 200
#: The evidence keys a drift signal records an exposure under.
_CVE_KEYS = ("cves", "cve_ids", "vulns", "vulnerabilities")


def is_new_host_drift(signal: Any) -> bool:
    """Whether *signal* is an attack-surface ``new_host`` drift (path 7)."""
    from app.services.ctem_attack_surface import SOURCE

    key = getattr(signal, "dedupe_key", "") or ""
    return (
        getattr(signal, "trigger_path", "") == DRIFT_PATH
        and key.startswith(f"{DRIFT_PATH}:{SOURCE}:")
        and key.endswith(f":{NEW_HOST}")
    )


def _listed(value: Any) -> list[Any]:
    if value is None or value == "":
        return []
    return list(value) if isinstance(value, (list, tuple, set)) else [value]


def _service_key(service: Any) -> str:
    if isinstance(service, dict):
        port = service.get("port") or service.get("key") or ""
        transport = service.get("transport") or service.get("protocol") or ""
        name = service.get("product") or service.get("name") or service.get("service") or ""
        key = f"{port}/{transport}" if port and transport else str(port or "")
        return " ".join(p for p in (key, str(name)) if p).strip()
    return str(service or "").strip()


def exposure_of(evidence: Any) -> list[str]:
    """The open ports, services and CVEs a drift signal's *evidence* records, each once, in order (#4235).

    Empty when it records none: only then may a declaration close the drift.
    """
    if not isinstance(evidence, dict):
        return []
    found: list[str] = [str(p).strip() for p in _listed(evidence.get("ports"))]
    found.extend(_service_key(s) for s in _listed(evidence.get("services")))
    for key in _CVE_KEYS:
        found.extend(str(c).strip() for c in _listed(evidence.get(key)))
    return [v for v in dict.fromkeys(found) if v]


def exposed_title(host: str, record: dict[str, str], exposure: list[str]) -> str:
    """The title of a drift case kept open on a declared host that still answers (#4235)."""
    shown = ", ".join(exposure[:8]) + (f" (+{len(exposure) - 8})" if len(exposure) > 8 else "")
    return f"Exposure of a declared host: {host} (record {record.get('name') or '?'}) answers on {shown}"[:300]


def _ip_of(signal: Any) -> str:
    ips = (getattr(signal, "evidence", None) or {}).get("ips") or []
    return str(ips[0]) if ips else ""


def is_openaev_drift(signal: Any) -> bool:
    """Whether *signal* is an OpenAEV ``asset_created`` drift (``surface_drift:openaev:<asset id>``, #4233)."""
    key = str(getattr(signal, "dedupe_key", "") or "")
    return getattr(signal, "trigger_path", "") == DRIFT_PATH and key.startswith(OPENAEV_DRIFT)


@dataclass(frozen=True)
class DeclaredIndex:
    """What "declared" is read from (#4233): the profile index and the merged inventory ``lookup_assets`` reads."""

    profile: Any
    inventory: Any = None


def declared_asset(declared: Any, value: str, ip: str = "") -> tuple[Any, str]:
    """The declared asset an observed *value* (and its *ip*) is, with what matched; ``(None, "")`` when none (#4233).

    The profile index first (:func:`app.services.ctem_attack_surface.declared_match`), then the merged
    inventory read as ``lookup_assets`` reads it (``organization_asset_store.IdentifierIndex.match``),
    so a host the agents and the case page call declared is declared here too. The #2840 guard holds
    on both: an address matches only the address itself or a name under an owned domain, never another
    name a provider reports on that address.
    """
    from app.services.ctem_attack_surface import _ip_keys, _owned_domain, declared_match, host_key

    profile = getattr(declared, "profile", declared)
    inventory = getattr(declared, "inventory", None)
    asset, by = declared_match(profile, value, ip)
    if asset is not None or inventory is None:
        return asset, by
    key = host_key(value)
    if not key:
        return None, ""
    kind, found = inventory.match(value)
    if kind == "ip" and key not in _ip_keys(value):
        kind, found = "", []
    if found:
        return found[0], f"inventory {kind}"
    domains = getattr(profile, "domains", []) or []
    if ip and (key in _ip_keys(ip) or _owned_domain(key, domains)):
        kind, found = inventory.match(ip)
        if found:
            return found[0], f"inventory {kind}"
    return None, ""


def _observed(signal: Any) -> list[tuple[str, str]]:
    """The ``(value, ip)`` pairs a drift signal names its host by: the host, or an OpenAEV asset's keys."""
    if not is_openaev_drift(signal):
        return [(getattr(signal, "subject_ref", "") or "", _ip_of(signal))]
    evidence = getattr(signal, "evidence", None) or {}
    out: list[tuple[str, str]] = []
    for name in ("external_references", "hostnames", "assets"):
        out.extend((str(v), "") for v in _listed(evidence.get(name)) if str(v or "").strip())
    out.extend((str(v), str(v)) for v in _listed(evidence.get("ips")) if str(v or "").strip())
    return out


def declared_record(declared: Any, signal: Any) -> dict[str, str] | None:
    """The declared asset *signal*'s host is, as evidence (name, source, owner, matched on); ``None`` when none."""
    asset, by = None, ""
    for value, ip in _observed(signal):
        asset, by = declared_asset(declared, value, ip)
        if asset is not None:
            break
    if asset is None:
        return None
    out = {
        "name": str(getattr(asset, "name", "") or "")[:200],
        "source": str(getattr(asset, "source", "") or "")[:80],
        "matched_on": by,
    }
    owner = str(getattr(asset, "owner", "") or "")
    if owner:
        out["owner"] = owner[:200]
    return out


def describe(record: dict[str, str]) -> str:
    """One line naming the record: ``record <name> (source <source>, owner <owner>)``."""
    parts = [f"source {record.get('source') or 'manual'}"]
    if record.get("owner"):
        parts.append(f"owner {record['owner']}")
    return f"record {record.get('name') or '?'} ({', '.join(parts)})"


def declared_title(host: str, record: dict[str, str]) -> str:
    """The title of a drift case closed or proposed for close on a declared host (#4233)."""
    return f"Host declared since: {host} is {describe(record)}"[:300]


async def declared_index(db: AsyncSession, organization_id: uuid.UUID) -> Any:
    """The declared-host index of *organization_id*, once per session (the scope gate's session cache).

    The profile index and the merged inventory (#4233); an unreadable inventory leaves the profile alone.
    """
    from app.services import organization_asset_store as store
    from app.services import organization_context as org_context
    from app.services.ctem_attack_surface import _declared
    from app.services.ctem_scope_gate_store import _session_cached

    async def load() -> Any:
        _row, profile = await org_context.current_profile(db, organization_id)
        try:
            inventory = await store.identifier_index(db, organization_id)
        except Exception:
            logger.warning("CTEM drift: the merged inventory of %s is unreadable", organization_id, exc_info=True)
            inventory = None
        return DeclaredIndex(_declared(profile), inventory)

    return await _session_cached(db, ("drift-declared", organization_id), load)


async def drop_if_declared(db: AsyncSession, signal: CtemSignal, *, now: datetime | None = None) -> bool:
    """Discard a drift signal whose host is declared by the time it is decided; whether it was.

    Any other signal, or a host still undeclared, is left as it is. A failed inventory read
    leaves the signal to open its case (doubt moves forward). The caller commits.
    """
    if not is_new_host_drift(signal):
        return False
    try:
        declared = await declared_index(db, signal.organization_id)
    except Exception:
        logger.warning("CTEM drift signal %s: the inventory read failed, decided as raised", signal.id, exc_info=True)
        return False
    record = declared_record(declared, signal)
    if record is None:
        return False
    if exposure_of(signal.evidence):
        # #4235: the host is known, its exposure is not resolved: the signal opens its case with the record.
        signal.evidence = {**(signal.evidence or {}), RECORD_KEY: record}
        return False
    at = now or datetime.now(UTC)
    signal.state = "discarded"
    signal.decision = {
        **(signal.decision or {}),
        "outcome": "discarded",
        "state": "discarded",
        "reason": f"{DECLARED_SINCE}: {signal.subject_ref} is {describe(record)}"[:300],
        "reason_code": REASON_CODE,
        "reason_params": record,
        "decided_at": at.isoformat(),
    }
    signal.updated_at = at
    return True


async def _skip_locked_case(db: AsyncSession, case_id: uuid.UUID) -> CtemCase | None:
    """The case row locked until the caller's commit, or ``None`` when another transaction holds it (#4084)."""
    return (
        (
            await db.execute(
                select(CtemCase)
                .where(CtemCase.id == case_id)
                .with_for_update(skip_locked=True)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .first()
    )


def _past(deadline: float | None) -> bool:
    return deadline is not None and time.monotonic() >= deadline


async def close_declared_drift_cases(
    db: AsyncSession, *, events: Any = None, now: datetime | None = None, deadline: float | None = None
) -> int:
    """Resolve the open cases whose every open member is a drift signal on a host declared since.

    Answers how many cases were resolved. The caller commits and publishes *events*
    (a ``ctem_case_loop.PendingEvents``). With *deadline* (a ``time.monotonic()`` value, #4084) the
    pass stops before the next inventory read or case past it; what it did not reach waits for the
    next sweep. A case row another transaction holds is skipped this time, never waited on.
    """
    from app.services import ctem_case_asset_retire as retire
    from app.services import ctem_case_loop as loop
    from app.services import ctem_cases as rules

    now = now or datetime.now(UTC)
    if not _past(deadline):
        await reopen_exposed_declared_cases(db, events=events, now=now)
    signals = [
        s
        for s in (
            await db.execute(
                select(CtemSignal)
                .join(CtemCase, CtemCase.id == CtemSignal.case_id)
                .where(
                    CtemCase.state.in_(OPEN_STATES),
                    CtemCase.demo.is_(False),
                    CtemSignal.trigger_path == DRIFT_PATH,
                    or_(
                        CtemSignal.dedupe_key.like(f"%:{NEW_HOST}"),
                        CtemSignal.dedupe_key.startswith(OPENAEV_DRIFT),
                    ),
                )
                .limit(PASS_BATCH)
            )
        )
        .scalars()
        .all()
        # #4233: an OpenAEV asset_created drift is swept too, with the keys of the re-scope rule.
        if is_new_host_drift(s) or is_openaev_drift(s)
    ]
    if not signals:
        return 0
    declared_signal: dict[str, tuple[dict[str, str], str]] = {}
    by_id = {str(s.id): s for s in signals}
    for signal in signals:
        if _past(deadline):
            break
        try:
            declared = await declared_index(db, signal.organization_id)
        except Exception:
            logger.warning("CTEM drift close: the inventory of %s is unreadable", signal.organization_id, exc_info=True)
            continue
        record = declared_record(declared, signal)
        if record is not None:
            declared_signal[str(signal.id)] = (record, signal.subject_ref)
    case_ids = list(dict.fromkeys(s.case_id for s in signals if str(s.id) in declared_signal and s.case_id))
    resolved = 0
    skipped_locked = 0
    for case_id in case_ids:
        if _past(deadline):
            logger.info("CTEM drift close: the sweep reached its deadline; the cases left wait for the next sweep")
            break
        members = list(
            (
                await db.execute(
                    select(CtemCaseIssue).where(CtemCaseIssue.case_id == case_id, CtemCaseIssue.open.is_(True))
                )
            )
            .scalars()
            .all()
        )
        if not members or any(m.source != loop.SIGNAL_SOURCE or m.external_id not in declared_signal for m in members):
            continue
        case = await _skip_locked_case(db, case_id)
        if case is None:
            skipped_locked += 1
            continue
        if case.state not in OPEN_STATES:
            continue
        found = [declared_signal[m.external_id] for m in members]
        exposed = [
            (by_id[m.external_id], record, host, exposure)
            for m, (record, host) in zip(members, found, strict=True)
            if (exposure := exposure_of(by_id[m.external_id].evidence))
        ]
        if exposed:
            # #4235: declared is not safe: the case keeps its exposure, retitled, never closed nor proposed.
            await keep_exposed_case(db, case, exposed, now=now)
            continue
        reason = "; ".join(dict.fromkeys(f"{host} is {describe(record)}" for record, host in found))
        reason = f"{DECLARED_SINCE}: {reason}"[:300]
        # #4233: the title names the declared record, never "a host neither declared nor seen" any more.
        record0, host0 = found[0]
        case.title = declared_title(host0, record0)
        if await retire._gate_holds(db, case):
            # A gate that waits for a person is never bypassed: the close is proposed, the person decides.
            if await retire.propose_close(
                db, case, reason=reason, evidence=DECLARED_SINCE, resolution=RESOLUTION, now=now
            ):
                logger.info("CTEM case %s: close proposed to its gate (%s)", case.id, reason)
            continue
        for member, (record, host) in zip(members, found, strict=True):
            member.open = False
            db.add(
                loop._event(
                    case.id,
                    rules.SYSTEM_ACTOR,
                    "issue_closed",
                    now,
                    issue=f"{loop.SIGNAL_SOURCE}:{member.external_id}",
                    evidence=DECLARED_SINCE,
                    reason=f"{DECLARED_SINCE}: {host} is {describe(record)}"[:300],
                )
            )
        db.add(loop._transition(case, "resolved", now, reason=reason, evidence=DECLARED_SINCE))
        case.resolution_kind = RESOLUTION
        cancelled = await retire._cancel_decisions(
            db, case, evidence=DECLARED_SINCE, subject=", ".join(h for _, h in found), now=now
        )
        resolved += 1
        logger.info("CTEM case %s resolved: %s, %d decision(s) cancelled", case.id, reason, cancelled)
        if events is not None:
            events.add(
                loop.CASE_RESOLVED,
                loop.case_data(case),
                loop._event_id(loop.CASE_RESOLVED, case, f"declared:{now.isoformat()}"),
            )
            events.verticals.add(case.vertical)
            events.frame(case, "state", now)
    if skipped_locked:
        logger.info("CTEM drift close: %d case(s) held by another writer, left to the next sweep", skipped_locked)
    if resolved:
        await db.flush()
    return resolved


async def withdraw_declared_close(db: AsyncSession, case: CtemCase) -> int:
    """Take a proposed "host declared since" close off the open decisions of *case*; how many changed (#4235).

    A decision that recommended it falls back to its first remaining option.
    """
    from app.services import ctem_case_asset_retire as retire

    changed = 0
    for item in await retire._open_decisions(db, case.id):
        payload = dict(item.payload or {})
        proposed = payload.get(retire.PROPOSED_CLOSE_PAYLOAD)
        if not isinstance(proposed, dict) or proposed.get("evidence") != DECLARED_SINCE:
            continue
        payload.pop(retire.PROPOSED_CLOSE_PAYLOAD, None)
        item.payload = payload
        if isinstance(item.ask, dict):
            ask = dict(item.ask)
            options = [
                o
                for o in ask.get("options") or []
                if isinstance(o, dict) and str(o.get("key", "")).casefold() != retire.PROPOSED_CLOSE_OPTION
            ]
            ask["options"] = options
            if str(ask.get("recommendation") or "").casefold() == retire.PROPOSED_CLOSE_OPTION:
                ask["recommendation"] = str(options[0].get("key")) if options else None
            item.ask = ask
        changed += 1
    return changed


async def keep_exposed_case(
    db: AsyncSession,
    case: CtemCase,
    exposed: list[tuple[Any, dict[str, str], str, list[str]]],
    *,
    now: datetime,
) -> bool:
    """Keep *case* open as the exposure of a declared host (#4235); whether anything changed.

    *exposed* lists ``(signal, record, host, exposure)``. Each signal gets the declared record in
    its evidence (its ports stay there); the case is retitled with the first host and its exposure
    with one history note, and a proposed "host declared since" close is withdrawn from its open
    decisions. Idempotent: a second sweep changes nothing.
    """
    from app.services import ctem_case_loop as loop
    from app.services import ctem_cases as rules

    changed = False
    for signal, record, _host, _exposure in exposed:
        evidence = dict(signal.evidence or {})
        if evidence.get(RECORD_KEY) != record:
            evidence[RECORD_KEY] = record
            signal.evidence = evidence
            signal.updated_at = now
            changed = True
    _signal, record, host, exposure = exposed[0]
    title = exposed_title(host, record, exposure)
    if case.title != title:
        case.title = title
        line = f"{EXPOSED_EVIDENCE}: {host} is {describe(record)} and answers on {', '.join(exposure[:8])}"
        db.add(
            loop._event(
                case.id,
                rules.SYSTEM_ACTOR,
                "note",
                now,
                reason=line[:300],
                evidence=EXPOSED_EVIDENCE,
            )
        )
        changed = True
    if await withdraw_declared_close(db, case):
        changed = True
    if changed:
        logger.info("CTEM case %s kept open: %s declared, still exposed (%s)", case.id, host, ", ".join(exposure[:8]))
    return changed


def _records_exposure() -> Any:
    """SQL: the signal evidence carries a non-empty port, service or CVE key (a superset of :func:`exposure_of`)."""
    clauses = []
    for key in ("ports", "services", *_CVE_KEYS):
        text = CtemSignal.evidence[key].as_string()
        clauses.append(and_(text.is_not(None), text.not_in(["", "[]"])))
    return or_(*clauses)


def _signal_id(issue: str | None) -> uuid.UUID | None:
    prefix = "signal:"
    if not issue or not issue.startswith(prefix):
        return None
    try:
        return uuid.UUID(issue[len(prefix) :])
    except ValueError:
        return None


async def reopen_exposed_declared_cases(db: AsyncSession, *, events: Any = None, now: datetime | None = None) -> int:
    """Reopen, once, the cases closed "host declared since" over a recorded exposure (#4235); how many.

    A case whose last state event is the system's ``host declared since`` resolve, and one of whose
    members that close closed records an open port, a service or a CVE, reopens to
    :func:`ctem_case_status.reopen_target` with those members; the next sweep keeps it open as the
    exposure of a declared host. A case closed since by anything else stays closed.
    """
    from app.models.ctem_case import CtemCaseEvent
    from app.services import ctem_case_loop as loop
    from app.services import ctem_case_status as case_status
    from app.services import ctem_cases as rules

    now = now or datetime.now(UTC)
    # Only the cases with a closed signal member whose evidence carries an exposure key are read: a
    # quiet declared close stays resolved and would otherwise match every sweep and crowd the batch.
    member = (
        select(CtemCaseIssue.id)
        .join(CtemSignal, cast(CtemSignal.id, String) == CtemCaseIssue.external_id)
        .where(
            CtemCaseIssue.case_id == CtemCase.id,
            CtemCaseIssue.source == loop.SIGNAL_SOURCE,
            CtemCaseIssue.open.is_(False),
            _records_exposure(),
        )
    )
    ids = [
        row[0]
        for row in (
            await db.execute(
                select(CtemCaseEvent.case_id)
                .join(CtemCase, CtemCase.id == CtemCaseEvent.case_id)
                .where(
                    CtemCaseEvent.kind == "state",
                    CtemCaseEvent.to_value == "resolved",
                    CtemCaseEvent.evidence == DECLARED_SINCE,
                    CtemCaseEvent.actor == rules.SYSTEM_ACTOR,
                    CtemCase.state == "resolved",
                    CtemCase.resolution_kind == RESOLUTION,
                    CtemCase.demo.is_(False),
                    member.exists(),
                )
                .distinct()
                .order_by(CtemCaseEvent.case_id)
                .limit(HEAL_BATCH)
            )
        ).all()
    ]
    reopened = 0
    for case_id in ids:
        last = (
            await db.execute(
                select(CtemCaseEvent)
                .where(CtemCaseEvent.case_id == case_id, CtemCaseEvent.kind == "state")
                .order_by(CtemCaseEvent.at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if last is None or last.to_value != "resolved" or last.evidence != DECLARED_SINCE:
            continue
        closed = {
            sid
            for (issue,) in (
                await db.execute(
                    select(CtemCaseEvent.issue).where(
                        CtemCaseEvent.case_id == case_id,
                        CtemCaseEvent.kind == "issue_closed",
                        CtemCaseEvent.evidence == DECLARED_SINCE,
                    )
                )
            ).all()
            if (sid := _signal_id(issue)) is not None
        }
        if not closed:
            continue
        signals = list((await db.execute(select(CtemSignal).where(CtemSignal.id.in_(closed)))).scalars().all())
        wanted = {str(s.id) for s in signals if exposure_of(s.evidence)}
        if not wanted:
            continue
        case = await _skip_locked_case(db, case_id)
        if case is None or case.state != "resolved":
            continue
        db.add(loop._transition(case, case_status.reopen_target(case), now, reason=REOPEN_REASON))
        case.resolution_kind = None
        members = (
            (
                await db.execute(
                    select(CtemCaseIssue).where(
                        CtemCaseIssue.case_id == case_id,
                        CtemCaseIssue.source == loop.SIGNAL_SOURCE,
                        CtemCaseIssue.external_id.in_(wanted),
                        CtemCaseIssue.open.is_(False),
                    )
                )
            )
            .scalars()
            .all()
        )
        for member in members:
            member.open = True
            db.add(
                loop._event(
                    case.id,
                    rules.SYSTEM_ACTOR,
                    "issue_reopened",
                    now,
                    issue=f"{loop.SIGNAL_SOURCE}:{member.external_id}",
                    reason=REOPEN_REASON[:300],
                )
            )
        reopened += 1
        logger.info("CTEM case %s reopened: %s", case.id, REOPEN_REASON)
        if events is not None:
            events.add(
                loop.CASE_REOPENED, loop.case_data(case), loop._event_id(loop.CASE_REOPENED, case, f"exposed:{last.id}")
            )
            events.verticals.add(case.vertical)
            events.frame(case, "state", now)
    if reopened:
        await db.flush()
    return reopened


__all__ = [
    "DECLARED_BUT_EXPOSED",
    "DECLARED_SINCE",
    "REASON_CODE",
    "RESOLUTION",
    "DeclaredIndex",
    "close_declared_drift_cases",
    "declared_asset",
    "declared_record",
    "declared_title",
    "drop_if_declared",
    "exposure_of",
    "is_new_host_drift",
    "is_openaev_drift",
    "keep_exposed_case",
    "reopen_exposed_declared_cases",
]
