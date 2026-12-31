# SPDX-License-Identifier: Apache-2.0

"""An attack-surface drift on a host the inventory declares by then opens no case, and closes its case (#4026).

A ``surface_drift`` ``new_host`` signal says a host answers on the attack surface while
the inventory does not declare it. The inventory moves after the pass that raised it
(an OpenAEV or Intune sync writes the record, a person types it, an owner is set), so
the drift may no longer hold when it is decided or while its case is open. Rules only,
read on the hydrated profile (the asset records, #1543) with the pass's own matcher
(:func:`app.services.ctem.cases.observed_hosts.declared_match`):

- :func:`drop_if_declared`, at decision time (the opening of the case,
  :func:`app.services.ctem.cases.case_open.open_from_signal`): a drift signal whose host is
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
A drift signal whose evidence records an open port, a service or a CVE (:func:`~app.services.ctem.scoping.exposed_service.exposure_of`) is
never discarded, closed or proposed for close on the declared rule: its case stays open, carries
the declared record next to the ports in the signal's evidence and is retitled as the exposure of
a declared host (:func:`exposed_title`), once. A case the sweep closed on the declared rule before
that guard, one of whose closed members records an exposure, is reopened once with those members
(:func:`reopen_exposed_declared_cases`). Only a drift with no recorded port, service or CVE closes
on "host declared since", as before.

A check proves an exposure the drift did not record (#7451): a conclusive failed validation of the case keeps
a case whose drift names no port open, title unchanged, until a newer conclusive pass. A later sighting of the
asset says nothing of the exposure, so it never ends that proof. A case the sweep closed over such a proof is
reopened once by the same pass.

Still exposed is judged on the latest observation, never on the drift's first one (#4300):
:func:`current_exposure` reads, in order, the newest conclusive validation of the case newer than the drift (a
pass: the exposure is gone; a fail: it is confirmed; an inconclusive one hides neither, #7451), then the host's
attack-surface baseline row when it is newer than the drift (its current ports and
``last_seen_at``), then the drift evidence. A passive sighting older than
``attack_surface.drift_exposure_max_age_days`` (14 by default) neither keeps a declared case open
nor reopens one; newer evidence that no longer shows the exposure resolves the case ``fixed``
with that evidence named (the gate rule of #3802 unchanged: a held gate gets the close proposed).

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
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import Select, String, and_, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.services.ctem.cases import case_asset_retire as retire
from app.services.ctem.cases import case_status, case_topics, observed_hosts, pass_coverage
from app.services.ctem.core import check_results, sweep_round, system_actor
from app.services.ctem.risks import case_events
from app.services.ctem.scoping import (
    case_history,
    exposed_service,
    pending_events,
    person_choice,
    scope_gate_store,
    surface_source,
)
from app.services.ctem.signals import case_link, member_signal

if TYPE_CHECKING:
    from app.services.ctem.core.sweep_round import PassRun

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
#: The reason of the reopen of a case closed on the declared rule over an exposure a check proved (#7451).
PROVEN_REOPEN_REASON = "reopened: closed as host declared since while a check had proved its exposure (#7451)"
#: Most closed cases one sweep reads for that reopen.
HEAL_BATCH = 200
#: Days a passive sighting keeps a declared host's exposure current (#4300), unless the profile sets
#: ``attack_surface.drift_exposure_max_age_days``.
DEFAULT_MAX_AGE_DAYS = 14
#: What :func:`current_exposure` answers (#4300): still exposed, gone on newer evidence, only an old
#: passive sighting, or nothing recorded.
EXPOSED = "exposed"
GONE = "gone"
AGED = "aged"
QUIET = "quiet"
#: The evidence and the resolution of a case whose exposure newer evidence no longer shows (#4300).
GONE_EVIDENCE = "exposure gone since the drift"
FIXED = "fixed"
#: The note written once on a declared close left resolved because its exposure is not current (#4300).
NOT_REOPENED = "declared close kept: exposure not current"
#: Its text once the checks of the case were read too (#7451): an older note leaves them to read once.
NOT_REOPENED_NOTE = f"{NOT_REOPENED} (#4300, #7451)"
#: How the title of a case closed or proposed for close on a declared host begins.
DECLARED_TITLE_LEAD = "Host declared since: "
#: The case status of an approved validation under way (#5144): the sweep never closes it.
VALIDATING = "validating"


def is_new_host_drift(signal: Any) -> bool:
    """Whether *signal* is an attack-surface ``new_host`` drift (path 7)."""
    key = getattr(signal, "dedupe_key", "") or ""
    return (
        getattr(signal, "trigger_path", "") == DRIFT_PATH
        and key.startswith(f"{DRIFT_PATH}:{surface_source.SOURCE}:")
        and key.endswith(f":{NEW_HOST}")
    )


@dataclass(frozen=True)
class Exposure:
    """The current exposure of a drift signal (#4300): its state, what still answers, the evidence read."""

    state: str
    exposure: tuple[str, ...] = ()
    source: str = ""
    at: datetime | None = None
    line: str = ""


def _baseline_ports(row: Any) -> set[str] | None:
    """The ``port/transport`` keys a baseline row lists, ``None`` when it carries no readable port list."""
    ports = getattr(row, "ports", None)
    if not isinstance(ports, list):
        return None
    out: set[str] = set()
    for port in ports:
        if isinstance(port, dict) and str(port.get("port") or "").strip():
            out.add(f"{port.get('port')}/{port.get('transport') or 'tcp'}".lower())
        elif isinstance(port, (str, int)) and str(port).strip():
            out.add(str(port).strip().lower())
    return out


def _still_open(entry: str, ports: set[str]) -> bool:
    """Whether a recorded exposure *entry* still answers among the baseline *ports*.

    A port (``22/tcp``, ``443/tcp nginx``, ``22``) is matched on its port; a CVE holds while
    the host still answers on any port.
    """
    key = entry.split(" ", 1)[0].strip().lower()
    if "/" in key:
        return key in ports
    if key.isdigit():
        return any(p.split("/", 1)[0] == key for p in ports)
    return bool(ports)


def _shown(values: Any) -> str:
    values = list(values)
    return ", ".join(values[:8]) + (f" (+{len(values) - 8})" if len(values) > 8 else "")


def _shows_gone(entry: dict[str, Any]) -> bool:
    """Whether a validation proves the exposure gone; one held for a device it left exposed never does (#7279)."""
    return check_results.passing(entry) and not pass_coverage.is_held(entry)


def _shows_exposed(entry: dict[str, Any]) -> bool:
    return entry.get("result") == "failed" and entry.get("conclusive") is not False


def _newest_conclusive(validations: Any, after: datetime | None) -> tuple[datetime, dict[str, Any]] | None:
    """The newest validation past *after* that proves something, with its time (pure, #7451).

    A pending or inconclusive check newer than it says nothing, so it never hides it.
    """
    newest: tuple[datetime, dict[str, Any]] | None = None
    for item in validations or []:
        if not isinstance(item, dict) or not (_shows_gone(item) or _shows_exposed(item)):
            continue
        at = exposed_service.aware(item.get("at"))
        if at is None or (after is not None and at <= after):
            continue
        if newest is None or at >= newest[0]:
            newest = (at, item)
    return newest


def _validation_ref(entry: dict[str, Any]) -> str:
    return str(entry.get("ref") or entry.get("provider") or "validation")[:120]


def _proven_exposure(validations: Any) -> Exposure:
    """The exposure of a drift that records none (#7451, pure): what the newest conclusive check of the case says.

    The drift's sightings are not compared: they say the asset exists, never whether it is exposed.
    """
    newest = _newest_conclusive(validations, None)
    if newest is None or not _shows_exposed(newest[1]):
        return Exposure(QUIET)
    at, item = newest
    ports = [str(p) for p in exposed_service.listed(item.get("open_ports")) if str(p or "").strip()]
    line = f"validation {_validation_ref(item)} of {at.isoformat()} shows it exposed"
    return Exposure(EXPOSED, (), "validation", at, line + (f" on {_shown(ports)}" if ports else ""))


def current_exposure(
    evidence: Any,
    *,
    seen_at: Any,
    now: datetime,
    baseline: Any = None,
    validations: Any = None,
    max_age_days: int = DEFAULT_MAX_AGE_DAYS,
) -> Exposure:
    """Whether a drift's recorded exposure is current, from the latest observation (#4300); pure.

    *seen_at* is the drift signal's last sighting, *baseline* the host's attack-surface row,
    *validations* the case's validation references. Order: the newest conclusive validation past the
    drift (a pass answers ``gone``, a fail ``exposed``), then a baseline row newer
    than the drift (no recorded port left answers ``gone``; a row older than *max_age_days*
    answers ``aged``), then the drift itself (older than *max_age_days*: ``aged``). An unknown
    sighting time is never aged: doubt keeps the case. A drift that records no exposure is ``exposed``,
    with nothing in ``exposure``, while the newest conclusive validation failed (#7451), else ``quiet``.
    """
    recorded = exposed_service.exposure_of(evidence)
    if not recorded:
        return _proven_exposure(validations)
    drift_at = exposed_service.aware(seen_at)
    newest = _newest_conclusive(validations, drift_at)
    if newest is not None:
        at, item = newest
        ref = _validation_ref(item)
        if _shows_gone(item):
            return Exposure(
                GONE, (), "validation", at, f"validation {ref} of {at.isoformat()} shows {_shown(recorded)} closed"
            )
        return Exposure(EXPOSED, tuple(recorded), "validation", at, f"validation {ref} of {at.isoformat()} confirms it")
    limit = now - timedelta(days=max_age_days)
    ports = _baseline_ports(baseline) if baseline is not None else None
    row_at = exposed_service.aware(getattr(baseline, "last_seen_at", None)) if baseline is not None else None
    if ports is not None and row_at is not None and (drift_at is None or row_at > drift_at):
        still = tuple(e for e in recorded if _still_open(e, ports))
        if not still:
            return Exposure(
                GONE,
                (),
                "baseline",
                row_at,
                f"attack-surface pass of {row_at.isoformat()} no longer sees {_shown(recorded)}",
            )
        if row_at < limit:
            return Exposure(
                AGED,
                still,
                "baseline",
                row_at,
                f"last seen on {_shown(still)} on {row_at.isoformat()}, older than {max_age_days} days",
            )
        return Exposure(EXPOSED, still, "baseline", row_at, f"attack-surface pass of {row_at.isoformat()}")
    if drift_at is not None and drift_at < limit:
        return Exposure(
            AGED,
            tuple(recorded),
            "drift",
            drift_at,
            f"drift sighting of {drift_at.isoformat()} older than {max_age_days} days, no newer evidence",
        )
    return Exposure(EXPOSED, tuple(recorded), "drift", drift_at)


def drift_host(signal: Any) -> str:
    """The attack-surface host a ``new_host`` drift names (its baseline row's key), ``""`` for another drift."""
    if not is_new_host_drift(signal):
        return ""
    key = str(getattr(signal, "dedupe_key", "") or "")
    return key[len(f"{DRIFT_PATH}:{surface_source.SOURCE}:") : -len(f":{NEW_HOST}")]


def signal_exposure(
    signal: Any, *, rows: dict[str, Any], validations: Any, now: datetime, max_age_days: int
) -> Exposure:
    """:func:`current_exposure` of *signal* with its baseline row among *rows* (#4300)."""
    return current_exposure(
        getattr(signal, "evidence", None),
        seen_at=getattr(signal, "last_seen_at", None) or getattr(signal, "first_seen_at", None),
        now=now,
        baseline=rows.get(drift_host(signal)),
        validations=validations,
        max_age_days=max_age_days,
    )


async def exposure_window(db: AsyncSession, organization_id: uuid.UUID) -> int:
    """``attack_surface.drift_exposure_max_age_days`` of *organization_id*, once per session (#4300)."""
    from app.services.organization import profile as org_context

    async def load() -> int:
        try:
            _row, profile = await org_context.current_profile(db, organization_id)
        except Exception:
            logger.warning(
                "CTEM drift: the profile of %s is unreadable, default window", organization_id, exc_info=True
            )
            return DEFAULT_MAX_AGE_DAYS
        surface = getattr(profile, "attack_surface", None)
        return int(getattr(surface, "drift_exposure_max_age_days", None) or DEFAULT_MAX_AGE_DAYS)

    return int(await scope_gate_store._session_cached(db, ("drift-exposure-window", organization_id), load))


async def baseline_rows(db: AsyncSession, organization_id: uuid.UUID, signals: list[Any]) -> dict[str, Any]:
    """The attack-surface baseline rows of the hosts *signals* name, by host (#4300)."""
    from app.models.ctem_surface_observation import CtemSurfaceObservation

    hosts = sorted({h for h in (drift_host(s) for s in signals) if h})
    if not hosts:
        return {}
    rows = await db.execute(
        select(CtemSurfaceObservation).where(
            CtemSurfaceObservation.organization_id == organization_id, CtemSurfaceObservation.host.in_(hosts)
        )
    )
    return {r.host: r for r in rows.scalars()}


def exposed_title(host: str, record: dict[str, str], exposure: list[str]) -> str:
    """The title of a drift case kept open on a declared host that still answers (#4235)."""
    lead = f"Exposure of a declared host: {host} (record {record.get('name') or '?'})"
    return (f"{lead} answers on {_shown(exposure)}" if exposure else lead)[:300]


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


#: What a match on an address alone is named (#4371): never proof enough to propose a close.
IP_MATCHES = frozenset({"ip", "inventory ip"})
#: The matches a proposed close stays recommended on (#4371): the host's own name or an asset id.
STRONG_MATCHES = frozenset(
    {
        "name",
        "external_id",
        "fqdn",
        "hostname",
        "inventory name",
        "inventory fqdn",
        "inventory hostname",
    }
)


def openaev_asset_id(signal: Any) -> str:
    """The OpenAEV asset id an ``asset_created`` drift was raised for, ``""`` for any other signal (#4371)."""
    if not is_openaev_drift(signal):
        return ""
    return str(getattr(signal, "dedupe_key", "") or "")[len(OPENAEV_DRIFT) :].split(":", 1)[0]


def _own_record(asset: Any, own: tuple[str, str] | None, before: datetime | None = None) -> bool:
    """Whether *asset* is only the source record that raised the drift (#4371): never proof it is declared.

    An inventory asset is its own record when every source record it merges is *own*; a profile row
    when it names *own* as its source and external id.

    #5144: an inventory asset that merges *own* declares the host only through another record written
    before the drift (*before*, the signal's first sighting): a record the same sighting wrote (another
    source the listener fed at once) merged into the drift's own asset declares nothing. A record
    whose first write is unknown still counts.
    """
    if not own or asset is None:
        return False
    refs = getattr(asset, "refs", None)
    if refs:
        others = set(refs) - {own}
        if own in refs and before is not None:
            since = getattr(asset, "ref_since", None) or {}
            others = {ref for ref in others if (at := exposed_service.aware(since.get(ref))) is None or at < before}
        return not others
    source = str(getattr(asset, "source", "") or "").casefold()
    return (source, str(getattr(asset, "external_id", "") or "")) == own


def _ip_holders(profile: Any, value: str) -> int:
    holders = getattr(profile, "ip_holders", {}) or {}
    return max((holders.get(key, 0) for key in observed_hosts.ip_keys(value)), default=0)


def declared_asset(
    declared: Any,
    value: str,
    ip: str = "",
    *,
    unique_ip: bool = False,
    own: tuple[str, str] | None = None,
    before: datetime | None = None,
) -> tuple[Any, str]:
    """The declared asset an observed *value* (and its *ip*) is, with what matched; ``(None, "")`` when none (#4233).

    The profile index first (:func:`app.services.ctem.cases.observed_hosts.declared_match`), then the merged
    inventory read as ``lookup_assets`` reads it (``organization_asset_store.IdentifierIndex.match``),
    so a host the agents and the case page call declared is declared here too. The #2840 guard holds
    on both: an address matches only the address itself or a name under an owned domain, never another
    name a provider reports on that address.

    #4371: with *unique_ip* an address declares the host only when exactly one asset holds it (a
    shared hosting address names none of its hundreds of records), and the record *own*
    (``(source, external_id)``, the record that raised the drift) is never the declared asset, nor an
    asset merging it whose other records were written at *before* or later (#5144).
    """
    profile = getattr(declared, "profile", declared)
    inventory = getattr(declared, "inventory", None)
    asset, by = observed_hosts.declared_match(profile, value, ip)
    if asset is not None and unique_ip and by == "ip" and _ip_holders(profile, ip or value) > 1:
        asset, by = None, ""
    if _own_record(asset, own, before):
        asset, by = None, ""
    if asset is not None or inventory is None:
        return asset, by
    key = observed_hosts.host_key(value)
    if not key:
        return None, ""

    def pick(kind: str, found: list[Any]) -> tuple[Any, str]:
        # An address several assets hold is ambiguous, the drift's own record counted among them.
        if unique_ip and kind == "ip" and len(found) != 1:
            return None, ""
        found = [a for a in found if not _own_record(a, own, before)]
        return (found[0], f"inventory {kind}") if found else (None, "")

    kind, found = inventory.match(value)
    if kind == "ip" and key not in observed_hosts.ip_keys(value):
        kind, found = "", []
    if found:
        return pick(kind, found)
    domains = getattr(profile, "domains", []) or []
    if ip and (key in observed_hosts.ip_keys(ip) or observed_hosts.owned_domain(key, domains)):
        kind, found = inventory.match(ip)
        if found:
            return pick(kind, found)
    return None, ""


def _observed(signal: Any) -> list[tuple[str, str, bool]]:
    """The ``(value, ip, unique_ip)`` a drift signal names its host by: the host, or an OpenAEV asset's keys.

    #4371: an OpenAEV asset's address comes last and declares it only when one asset holds it.
    """
    if not is_openaev_drift(signal):
        return [(getattr(signal, "subject_ref", "") or "", _ip_of(signal), False)]
    evidence = getattr(signal, "evidence", None) or {}
    out: list[tuple[str, str, bool]] = []
    for name in ("external_references", "hostnames", "assets"):
        out.extend((str(v), "", True) for v in exposed_service.listed(evidence.get(name)) if str(v or "").strip())
    out.extend((str(v), str(v), True) for v in exposed_service.listed(evidence.get("ips")) if str(v or "").strip())
    return out


def declared_record(declared: Any, signal: Any) -> dict[str, str] | None:
    """The declared asset *signal*'s host is, as evidence (name, source, owner, matched on); ``None`` when none.

    #4371: an OpenAEV drift is never declared by its own record, nor by an address several assets share.
    """
    asset_id = openaev_asset_id(signal)
    own = ("openaev", asset_id) if asset_id else None
    # #5144: the drift's first sighting; a record merged with its own one later is the same sighting.
    before = (
        exposed_service.aware(getattr(signal, "first_seen_at", None) or getattr(signal, "created_at", None))
        if own
        else None
    )
    asset, by = None, ""
    for value, ip, unique_ip in _observed(signal):
        asset, by = declared_asset(declared, value, ip, unique_ip=unique_ip, own=own, before=before)
        if asset is not None:
            break
    if asset is None:
        return None
    out = {
        "name": str(getattr(asset, "name", "") or "")[:200],
        "source": str(getattr(asset, "source", "") or "")[:80],
        "matched_on": by,
    }
    # The asset owner (#5583), named in the record's line; never the CTEM owner, never a device user.
    owner = str(getattr(asset, "asset_owner", "") or "")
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
    return f"{DECLARED_TITLE_LEAD}{host} is {describe(record)}"[:300]


async def declared_index(db: AsyncSession, organization_id: uuid.UUID) -> Any:
    """The declared-host index of *organization_id*, once per session (the scope gate's session cache).

    The profile index and the merged inventory (#4233); an unreadable inventory leaves the profile alone.
    """
    from app.services.inventory import asset_store as store
    from app.services.organization import profile as org_context

    async def load() -> Any:
        _row, profile = await org_context.current_profile(db, organization_id)
        try:
            inventory = await store.identifier_index(db, organization_id)
        except Exception:
            logger.warning("CTEM drift: the merged inventory of %s is unreadable", organization_id, exc_info=True)
            inventory = None
        return DeclaredIndex(observed_hosts.declared_hosts(profile), inventory)

    return await scope_gate_store._session_cached(db, ("drift-declared", organization_id), load)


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
    if exposed_service.exposure_of(signal.evidence):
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
    db: AsyncSession,
    *,
    events: Any = None,
    now: datetime | None = None,
    deadline: float | None = None,
    run: sweep_round.PassRun | None = None,
) -> int:
    """Resolve the open cases whose every open member is a drift signal on a host declared since.

    Answers how many cases were resolved. The caller commits and publishes *events*
    (a ``pending_events.PendingEvents``). With *deadline* (a ``time.monotonic()`` value, #4084) the
    pass stops before the next inventory read or case past it; what it did not reach waits for the
    next sweep. A case row another transaction holds is skipped this time, never waited on.

    The signals are read in case order, PASS_BATCH at a time. *run* (#6914) says after which case to
    start and is told where the pass stopped.
    """
    now = now or datetime.now(UTC)
    run = run or sweep_round.PassRun()
    if run.after is None and not _past(deadline):
        await reopen_exposed_declared_cases(db, events=events, now=now)
    resolved = 0
    more = True
    while more:
        batch, more = await sweep_round.whole_cases(db, _drift_signals(run.after), CtemSignal.case_id, PASS_BATCH)
        if not batch:
            break
        # #4233: an OpenAEV asset_created drift is swept too, with the keys of the re-scope rule.
        signals = [s for s in batch if is_new_host_drift(s) or is_openaev_drift(s)]
        resolved += await _close_declared_batch(db, signals, events=events, now=now, deadline=deadline, run=run)
        if run.cut:
            logger.info(
                "CTEM drift close: the sweep reached its deadline; %d case(s) left wait for the next sweep",
                await sweep_round.cases_left(db, _drift_signals(run.after), CtemSignal.case_id),
            )
            break
        run.after = batch[-1].case_id
    if resolved:
        await db.flush()
    return resolved


def _drift_signals(after: uuid.UUID | None) -> Select[tuple[CtemSignal]]:
    """The new-host drift signals of the open cases after *after*, in case order."""
    query = (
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
    )
    if after is not None:
        query = query.where(CtemSignal.case_id > after)
    return query.order_by(CtemSignal.case_id, CtemSignal.id)


async def _close_declared_batch(
    db: AsyncSession, signals: list[CtemSignal], *, events: Any, now: datetime, deadline: float | None, run: PassRun
) -> int:
    """Close what one batch of drift signals shows declared; answers how many cases were resolved.

    Cut while the inventory is read, the cases before the first one not read are settled. Once a case is read, one
    is settled whatever the deadline, so a slow read never holds *run* where it is (#6914).
    """
    declared_signal: dict[str, tuple[dict[str, str], str]] = {}
    by_id = {str(s.id): s for s in signals}
    unread: uuid.UUID | None = None
    for position, signal in enumerate(signals):
        if (position == 0 or signal.case_id != signals[position - 1].case_id) and _past(deadline):
            unread = signal.case_id
            break
        try:
            declared = await declared_index(db, signal.organization_id)
        except Exception:
            logger.warning("CTEM drift close: the inventory of %s is unreadable", signal.organization_id, exc_info=True)
            continue
        record = declared_record(declared, signal)
        if record is not None:
            declared_signal[str(signal.id)] = (record, signal.subject_ref)
    found_in = {s.case_id for s in signals if str(s.id) in declared_signal}
    rows, windows = await _observations(db, [s for s in signals if str(s.id) in declared_signal])
    resolved = 0
    settled = 0
    skipped_locked = 0
    skipped_validating = 0
    for case_id in dict.fromkeys(s.case_id for s in signals):
        if case_id == unread or (settled and case_id in found_in and _past(deadline)):
            run.cut = True
            break
        run.after = case_id
        if case_id not in found_in:
            continue
        settled += 1
        members = list(
            (
                await db.execute(
                    select(CtemCaseIssue).where(CtemCaseIssue.case_id == case_id, CtemCaseIssue.open.is_(True))
                )
            )
            .scalars()
            .all()
        )
        if not members or any(
            m.source != case_link.SIGNAL_SOURCE or m.external_id not in declared_signal for m in members
        ):
            continue
        case = await _skip_locked_case(db, case_id)
        if case is None:
            skipped_locked += 1
            continue
        if case.state not in OPEN_STATES:
            continue
        if case.state == VALIDATING or await retire._validation_owed(db, case):
            # #5144: a person approved a validation that has not run yet: its result decides the case,
            # never the declaration. No close, no proposal, the approved decision stands.
            skipped_validating += 1
            continue
        found = [declared_signal[m.external_id] for m in members]
        # #4300: the exposure is judged on the latest observation, never on the drift's first one.
        current = [
            signal_exposure(
                by_id[m.external_id],
                rows=rows.get(case.organization_id, {}),
                validations=case.validations,
                now=now,
                max_age_days=windows.get(case.organization_id, DEFAULT_MAX_AGE_DAYS),
            )
            for m in members
        ]
        exposed = [
            (by_id[m.external_id], record, host, list(seen.exposure))
            for m, (record, host), seen in zip(members, found, current, strict=True)
            if seen.state == EXPOSED
        ]
        if exposed:
            # #4235: declared is not safe: the case keeps its exposure, retitled, never closed nor proposed.
            proof = next(seen.line for seen in current if seen.state == EXPOSED)
            await keep_exposed_case(db, case, exposed, now=now, proof=proof)
            continue
        gone = any(seen.state == GONE for seen in current)
        evidence = GONE_EVIDENCE if gone else DECLARED_SINCE
        resolution = FIXED if gone else RESOLUTION
        lines = [
            f"{host} is {describe(record)}" + (f", {seen.line}" if seen.line else "")
            for (record, host), seen in zip(found, current, strict=True)
        ]
        reason = f"{evidence}: {'; '.join(dict.fromkeys(lines))}"[:300]
        # #4233: the title names the declared record, never "a host neither declared nor seen" any more.
        record0, host0 = found[0]
        case.title = declared_title(host0, record0)
        chosen = person_choice.any_opened_by_person(by_id[m.external_id] for m in members)
        if chosen or await retire._gate_holds(db, case):
            # A gate that waits for a person is never bypassed: the close is proposed, the person decides.
            # #7337: nor is the choice of the person who opened the case.
            matches = {str(record.get("matched_on") or "") for record, _ in found}
            if matches & IP_MATCHES:
                # #4371: an address alone is never proof enough to put a close before a person.
                logger.info("CTEM case %s: no close proposed, matched on an address only (%s)", case.id, reason)
                continue
            # #4371: the gate owner's recommendation stays unless the host's own name or id matched.
            recommend = matches <= STRONG_MATCHES
            if await retire.propose_close(
                db, case, reason=reason, evidence=evidence, resolution=resolution, now=now, recommend=recommend
            ):
                logger.info("CTEM case %s: close proposed to its gate (%s)", case.id, reason)
            continue
        for member, line in zip(members, lines, strict=True):
            member.open = False
            db.add(
                case_events.case_event(
                    case.id,
                    system_actor.SYSTEM_ACTOR,
                    "issue_closed",
                    now,
                    issue=f"{case_link.SIGNAL_SOURCE}:{member.external_id}",
                    evidence=evidence,
                    reason=f"{evidence}: {line}"[:300],
                )
            )
        db.add(case_history.transition(case, "resolved", now, reason=reason, evidence=evidence))
        case.resolution_kind = resolution
        cancelled = await retire._cancel_decisions(
            db, case, evidence=evidence, subject=", ".join(h for _, h in found), now=now
        )
        resolved += 1
        logger.info("CTEM case %s resolved: %s, %d decision(s) cancelled", case.id, reason, cancelled)
        if events is not None:
            events.add(
                case_topics.CASE_RESOLVED,
                pending_events.case_data(case),
                pending_events.event_id_of(case_topics.CASE_RESOLVED, case, f"declared:{now.isoformat()}"),
            )
            events.verticals.add(case.vertical)
            events.frame(case, "state", now)
    if skipped_locked:
        logger.info("CTEM drift close: %d case(s) held by another writer, left to the next sweep", skipped_locked)
    if skipped_validating:
        logger.info("CTEM drift close: %d case(s) wait for an approved validation, left open", skipped_validating)
    return resolved


async def withdraw_declared_close(db: AsyncSession, case: CtemCase) -> int:
    """Take a proposed "host declared since" close off the open decisions of *case*; how many changed (#4235).

    A decision that recommended it falls back to its first remaining option.
    """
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
    proof: str = "",
) -> bool:
    """Keep *case* open as the exposure of a declared host (#4235); whether anything changed.

    *exposed* lists ``(signal, record, host, exposure)``. Each signal gets the declared record in
    its evidence (its ports stay there); the case is retitled with the first host and its exposure
    with one history note, and a proposed "host declared since" close is withdrawn from its open
    decisions. Idempotent: a second sweep changes nothing.

    When no drift records what answers (#7451), the case keeps its own title and the note, written once,
    names the *proof*, the check that shows the exposure. Only the title a declared close wrote is replaced.
    """
    changed = False
    for signal, record, _host, _exposure in exposed:
        evidence = dict(signal.evidence or {})
        if evidence.get(RECORD_KEY) != record:
            evidence[RECORD_KEY] = record
            signal.evidence = evidence
            signal.updated_at = now
            changed = True
    _signal, record, host, exposure = next((e for e in exposed if e[3]), exposed[0])
    shown = f"answers on {', '.join(exposure[:8])}" if exposure else proof or "a check shows it exposed"
    if exposure or case.title.startswith(DECLARED_TITLE_LEAD):
        title = exposed_title(host, record, exposure)
    else:
        title = case.title
    noted = title == case.title if exposure else await _noted_exposed(db, case.id)
    if case.title != title:
        case.title = title
        changed = True
    if not noted:
        line = f"{EXPOSED_EVIDENCE}: {host} is {describe(record)} and {shown}"
        db.add(
            case_events.case_event(
                case.id,
                system_actor.SYSTEM_ACTOR,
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
        logger.info("CTEM case %s kept open: %s declared, still exposed (%s)", case.id, host, shown)
    return changed


async def _noted_exposed(db: AsyncSession, case_id: uuid.UUID) -> bool:
    """Whether the history of the case already says its declared host is still exposed."""
    from app.models.ctem_case import CtemCaseEvent

    known = select(CtemCaseEvent.id).where(
        CtemCaseEvent.case_id == case_id, CtemCaseEvent.kind == "note", CtemCaseEvent.evidence == EXPOSED_EVIDENCE
    )
    return (await db.execute(known.limit(1))).first() is not None


def _records_exposure() -> Any:
    """SQL: the signal evidence carries a non-empty port, service or CVE key (a superset of :func:`~app.services.ctem.scoping.exposed_service.exposure_of`)."""
    clauses = []
    for key in ("ports", "services", *exposed_service.CVE_KEYS):
        text = CtemSignal.evidence[key].as_string()
        clauses.append(and_(text.is_not(None), text.not_in(["", "[]"])))
    return or_(*clauses)


def _holds_failed_check() -> Any:
    """SQL: a check of the case failed (#7451), a superset of what :func:`current_exposure` reads as proven."""
    return cast(CtemCase.validations, String).like('%"result": "failed"%')


def _signal_id(issue: str | None) -> uuid.UUID | None:
    prefix = "signal:"
    if not issue or not issue.startswith(prefix):
        return None
    try:
        return uuid.UUID(issue[len(prefix) :])
    except ValueError:
        return None


async def _observations(db: AsyncSession, signals: list[Any]) -> tuple[dict[Any, dict[str, Any]], dict[Any, int]]:
    """The baseline rows and the exposure window of each organization *signals* belong to (#4300).

    An unreadable baseline leaves that organization without rows: the drift evidence decides.
    """
    by_org: dict[Any, list[Any]] = {}
    for signal in signals:
        by_org.setdefault(signal.organization_id, []).append(signal)
    rows: dict[Any, dict[str, Any]] = {}
    windows: dict[Any, int] = {}
    for org, mine in by_org.items():
        try:
            rows[org] = await baseline_rows(db, org, mine)
        except Exception:
            logger.warning("CTEM drift: the attack-surface baseline of %s is unreadable", org, exc_info=True)
            rows[org] = {}
        windows[org] = await exposure_window(db, org)
    return rows, windows


async def reopen_exposed_declared_cases(db: AsyncSession, *, events: Any = None, now: datetime | None = None) -> int:
    """Reopen, once, the cases closed "host declared since" over an exposure (#4235, #7451); how many.

    A case whose last state event is the system's ``host declared since`` resolve, and one of whose
    members that close closed is still exposed (:func:`current_exposure`: a recorded open port, service or
    CVE, or a check that proved it), reopens to :func:`ctem_case_status.reopen_target` with those members;
    the next sweep keeps it open as the exposure of a declared host. A case closed since by anything else,
    or whose proposed close a person accepted, stays closed.
    """
    from app.models.ctem_case import CtemCaseEvent

    now = now or datetime.now(UTC)
    # Only the cases with a closed signal member whose evidence carries an exposure key, or with a failed
    # check (#7451), are read: a quiet declared close stays resolved and would otherwise match every sweep
    # and crowd the batch.
    member = (
        select(CtemCaseIssue.id)
        .join(CtemSignal, CtemSignal.id == member_signal.member_signal_id())
        .where(
            CtemCaseIssue.case_id == CtemCase.id,
            CtemCaseIssue.source == case_link.SIGNAL_SOURCE,
            CtemCaseIssue.open.is_(False),
            _records_exposure(),
        )
    )
    # #4300: a case whose declared close was kept on current evidence is never read again.
    noted = aliased(CtemCaseEvent)
    kept = select(noted.id).where(noted.case_id == CtemCase.id, noted.evidence == NOT_REOPENED)
    # #7451: the checks of a case are read once, whichever way it went.
    read = aliased(CtemCaseEvent)
    checked = select(read.id).where(
        read.case_id == CtemCase.id, read.reason.in_((NOT_REOPENED_NOTE, PROVEN_REOPEN_REASON))
    )
    # #7451: the close of a person who accepted the proposed one is theirs; the platform only writes it.
    answer = aliased(CtemCaseEvent)
    accepted = select(answer.id).where(
        answer.case_id == CtemCase.id,
        answer.kind == "note",
        answer.at == CtemCaseEvent.at,
        answer.reason.like(f"{retire.CLOSE_ACCEPTED_LEAD}%"),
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
                    CtemCaseEvent.actor == system_actor.SYSTEM_ACTOR,
                    CtemCase.state == "resolved",
                    CtemCase.resolution_kind == RESOLUTION,
                    CtemCase.demo.is_(False),
                    or_(
                        and_(member.exists(), ~kept.exists()),
                        and_(_holds_failed_check(), ~checked.exists()),
                    ),
                    ~accepted.exists(),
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
        case = await _skip_locked_case(db, case_id)
        if case is None or case.state != "resolved":
            continue
        # #4300: only an exposure still current reopens; an old passive sighting or newer evidence
        # that no longer shows it leaves the declared close standing.
        rows, windows = await _observations(db, signals)
        wanted = {
            str(s.id)
            for s in signals
            if signal_exposure(
                s,
                rows=rows.get(s.organization_id, {}),
                validations=case.validations,
                now=now,
                max_age_days=windows.get(s.organization_id, DEFAULT_MAX_AGE_DAYS),
            ).state
            == EXPOSED
        }
        if not wanted:
            # Once, so the case leaves the heal batch: the declared close stands on current evidence.
            db.add(
                case_events.case_event(
                    case.id,
                    system_actor.SYSTEM_ACTOR,
                    "note",
                    now,
                    reason=NOT_REOPENED_NOTE,
                    evidence=NOT_REOPENED,
                )
            )
            await db.flush()
            continue
        recorded = any(exposed_service.exposure_of(s.evidence) for s in signals if str(s.id) in wanted)
        why = REOPEN_REASON if recorded else PROVEN_REOPEN_REASON
        db.add(case_history.transition(case, case_status.reopen_target(case), now, reason=why))
        case.resolution_kind = None
        members = (
            (
                await db.execute(
                    select(CtemCaseIssue).where(
                        CtemCaseIssue.case_id == case_id,
                        CtemCaseIssue.source == case_link.SIGNAL_SOURCE,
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
                case_events.case_event(
                    case.id,
                    system_actor.SYSTEM_ACTOR,
                    "issue_reopened",
                    now,
                    issue=f"{case_link.SIGNAL_SOURCE}:{member.external_id}",
                    reason=why,
                )
            )
        reopened += 1
        logger.info("CTEM case %s reopened: %s", case.id, why)
        if events is not None:
            events.add(
                case_topics.CASE_REOPENED,
                pending_events.case_data(case),
                pending_events.event_id_of(case_topics.CASE_REOPENED, case, f"exposed:{last.id}"),
            )
            events.verticals.add(case.vertical)
            events.frame(case, "state", now)
    if reopened:
        await db.flush()
    return reopened


__all__ = [
    "DECLARED_BUT_EXPOSED",
    "DECLARED_SINCE",
    "DEFAULT_MAX_AGE_DAYS",
    "FIXED",
    "GONE_EVIDENCE",
    "REASON_CODE",
    "RESOLUTION",
    "DeclaredIndex",
    "Exposure",
    "close_declared_drift_cases",
    "current_exposure",
    "declared_asset",
    "declared_record",
    "declared_title",
    "drop_if_declared",
    "is_new_host_drift",
    "is_openaev_drift",
    "keep_exposed_case",
    "openaev_asset_id",
    "reopen_exposed_declared_cases",
    "signal_exposure",
]
