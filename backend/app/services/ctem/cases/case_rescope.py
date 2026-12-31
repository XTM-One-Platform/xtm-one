# SPDX-License-Identifier: Apache-2.0

"""Re-scope the open CTEM cases against the current profile and inventory (#4181).

A case opened on a subject that later stops being true stays open: the gate never moves a
``case_opened`` signal, and the passes only open. :func:`~app.services.ctem.cases.case_rescope_run.rescope` decides again every member
signal of the matched open cases and closes as ``not_relevant`` the cases whose every member
no longer holds, through the close path of the #3950 rollback (pending gates and timers
cancelled, decision groups pruned, open evidence requests answered, ``ctem_case.resolved``
raised with the kind).

Two rules are decided today. The ``stale_asset`` one, from both of its sources:

- the inventory pass (``stale_asset:xtm_one:<detail>:<record id>``): an ``unseen`` record whose
  ``last_seen_at`` is now within ``attack_surface.stale_after_days`` no longer holds (seen
  again, or under a raised threshold); an ``orphaned`` record whose sync exists again no
  longer holds;
- the attack-surface pass (``stale_asset:attack_surface:<host>:unseen``): a host whose baseline
  ``last_seen_at`` is within the threshold no longer holds.

The ``surface_drift`` one (#4201), from both of its sources:

- the attack-surface pass (``surface_drift:attack_surface:<host>:new_host``): a host the inventory
  now declares (the pass's own matcher, then the merged inventory ``lookup_assets`` reads, #4233:
  :func:`app.services.ctem.cases.case_drift_declared.declared_asset`),
  a host ``attack_surface.excluded_hosts`` now names, or a host the latest committed pass saw out
  of the owned domains and ranges no longer holds;
- OpenAEV (``surface_drift:openaev:<asset id>``, an ``asset_created`` delivery): an asset the
  inventory now declares, matched on its name, hostname, external reference or address, no
  longer holds.

Declared is not safe (#4235): a declared host or asset whose drift evidence records an open port,
a service or a CVE still holds, with the reason ``declared_but_exposed``. That exposure is judged
on the latest observation (#4300, the sweep's own rule:
:func:`app.services.ctem.cases.case_drift_declared.current_exposure`): a validation or an attack-surface
pass newer than the drift that no longer shows it no longer holds (``exposure_gone``, the case
resolves ``fixed``), and a passive sighting older than ``attack_surface.drift_exposure_max_age_days``
with no newer evidence no longer holds (``exposure_not_current``).

A record, host or asset the platform cannot read any more holds (never a close on missing
evidence), and so does a member of another source, path or detail (a port drift, runZero). A case
with a validation plan is never closed by it (#857: it closes on its passing validation). A closed
case's signals carry the decision and are re-keyed, and the attack-surface baseline forgets their
key, so a record or host that crosses
the threshold again raises a fresh signal and opens a fresh case. The kept ``unseen`` signals
of the inventory have their label rewritten with the current threshold.

A case whose gate waits for a person (#3802, #4201) gets the close proposed, never made, unless every
member's verdict is proven by its own source (#4381, :data:`SOURCE_EVIDENCE`): the record or host seen
again or under the threshold, the sync restored, the sensor or agent reporting again, the host declared,
excluded or out of scope. Such a case resolves ``not_relevant`` through the held gate, its open
decisions cancelled with the evidence line. A verdict that rests on doubt or on an exposure judgement
(``exposure_gone``, ``exposure_not_current``, ``not_surface_drift``) keeps the proposal.

A case another member keeps open closes, one by one, the members a fact read from their own source ended
(#6854, :data:`SOURCE_EVIDENCE`, :func:`~app.services.ctem.cases.case_rescope_run._close_ended_members`): the same rule on every path. A judgement, an
unreadable record or a member the filter leaves out closes nothing, the case and its decisions stay as they
are, and its title follows its devices. A case with a validation plan is left whole to its validation.

A ``stale_asset`` member whose record carries a ``device_id`` that another record of the organization
(any source) carries with a sighting within the threshold no longer holds (#5625,
``superseded_by_live_record``, a source-evidence verdict): the device was renamed or re-onboarded, it is
not stale. The match is on the device id alone, never on a hostname or a MAC.

An ``unseen`` one no longer holds either when nobody had looked for the asset when it was raised (#7327,
``source_not_read``: its sync runs once, or was off or late), or when its source gave a finding or a signal on it
within the threshold (``seen_in_findings``). Both are source-evidence verdicts.

``dry_run`` (the default) writes nothing. The caller commits, then publishes ``pending``.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass
from dataclasses import field as dc_field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.services import sensor_activity as edr_activity
from app.services.ctem.assets import live_devices, source_looks
from app.services.ctem.cases import (
    agent_decisions,
    case_drift_declared,
    device_lifecycle,
    member_ends,
    observed_hosts,
    openaev_events,
    sensor_coverage,
)
from app.services.ctem.cases import case_asset_retire as retire
from app.services.ctem.core import system_actor
from app.services.ctem.scoping import coverage_causes, loop_requests, openaev_injects, same_upgrade
from app.services.ctem.signals import signal_sources

logger = logging.getLogger(__name__)

#: Open cases one call reads at most, oldest id first; ``next_cursor`` continues.
PAGE = 200
#: The seconds one call spends before it answers what it counted and the next cursor.
DEADLINE_SECONDS = 60.0
#: Case ids one answer lists per list, the rest counted.
ID_CAP = 200
#: The reason code written on the signals of a case it closed.
REASON_CODE = "rescoped_no_longer_holds"
EVIDENCE_LEAD = "re-scope (#4181)"
#: What a member's verdict says when it no longer holds.
SEEN_AGAIN = "seen_again"
UNDER_THRESHOLD = "under_threshold"
SYNC_RESTORED = "sync_restored"
#: #5625: the record's device is live under another record of the same ``device_id`` (renamed, re-onboarded).
SUPERSEDED_BY_LIVE_RECORD = "superseded_by_live_record"
#: #7327: nobody had looked for the asset when the signal was raised; its source gave a finding on it since.
SOURCE_NOT_READ = "source_not_read"
SEEN_IN_FINDINGS = "seen_in_findings"
UNLOOKED: frozenset[str] = frozenset({SOURCE_NOT_READ, SEEN_IN_FINDINGS})
#: Why a case stays open.
OTHER_MEMBER_HOLDS = "other_member_holds"
STILL_STALE = "still_stale"
VALIDATION_PLAN = "validation_plan"
NOT_READABLE = "not_readable"
NO_RULE = "no_rescope_rule"

#: What a ``surface_drift`` member's verdict says (#4201).
DECLARED = "declared_since"
EXCLUDED = "excluded_host"
OUT_OF_SCOPE = "out_of_scope"
STILL_DRIFTING = "still_drifting"
#: A declared host whose drift still records open ports, services or CVEs holds (#4235).
DECLARED_BUT_EXPOSED = "declared_but_exposed"
#: A declared host whose exposure newer evidence no longer shows, or only an old sighting records (#4300).
EXPOSURE_GONE = "exposure_gone"
EXPOSURE_NOT_CURRENT = "exposure_not_current"
#: #4307: an OpenAEV created asset the repair read and found unexposed (no drift, a new record).
NOT_SURFACE = "not_surface_drift"
#: The evidence flag the repair writes on such a signal (``ctem_openaev_asset_redecide``).
NOT_SURFACE_FLAG = "not_surface_drift"


#: What a ``blind_spot`` member's verdict says (#4216).
SENSOR_REPORTING = "sensor_reporting"
AGENT_REPORTING = "agent_reporting"
STILL_UNCOVERED = "still_uncovered"
#: #6395: a ``no_sensor`` device whose possible match (kept apart by the identity engine) has an active sensor.
SENSOR_ON_POSSIBLE_MATCH = "sensor_on_possible_match"
#: #4815: a ``blind_spot`` naming a signal source as a missing inventory source: never a coverage gap.
SIGNAL_SOURCE_NOT_INVENTORY = "signal_source_not_inventory"
#: #4391: an agent gap of an organisation OpenAEV serves through another executor (an EDR executor):
#: the executor reaches the device (its EDR record reported within the threshold), so the gap is not one.
EXECUTOR_REACHES = "executor_reaches"
#: #4391: same mode, the executor does not reach the device: the gap holds, its agent-based decisions are
#: flagged for a refile with executor options (restore the sensor / confirm the device retired / accept).
AGENT_NOT_IN_USE = "agent_not_in_use"
#: The OpenAEV executor type of its own simulation agent.
AGENT_EXECUTOR_TYPE = "openaev_agent"
#: #4803: the gap's sensor stopped with every other source of the device, under the stale threshold: a
#: device offline (a laptop in a drawer), not a coverage gap; the stale-asset policy says it is not due yet.
SILENT_EVERYWHERE = "silent_everywhere"
#: #4803: same, past the threshold: the stale-asset path owns the device (one case per device).
HANDED_TO_STALE = "handed_to_stale"
#: #6854: a ``merge_candidate`` whose two assets an administrator split: they are two devices, nothing is left to
#: reconcile, and the asset with no active sensor raises its own gap.
PAIR_SPLIT = "pair_split"
#: #4803: another source counts as fresher than the gap's sensor only past this margin.
SILENT_TOLERANCE = timedelta(hours=24)
#: The OpenAEV inventory source (its agent records).
_OPENAEV_SOURCE = "openaev"


@dataclass(frozen=True)
class ExecutorMode:
    """How OpenAEV runs injects on the organisation's endpoints, read from ``/api/executors`` (#4391).

    ``agent_in_use`` is False only when OpenAEV answered and shows another executor active within the
    threshold while its own agent executor is absent or idle; ``executors`` names the active ones.
    """

    agent_in_use: bool = True
    executors: tuple[str, ...] = ()


def executor_mode(executors: Any, *, limit: datetime) -> ExecutorMode:
    """The :class:`ExecutorMode` of OpenAEV's executor list (pure); unreadable input keeps the agent mode.

    An executor is active when its ``executor_updated_at`` is at or after *limit*. The agent is not in
    use when at least one other executor is active and the ``openaev_agent`` one is not.
    """
    if not isinstance(executors, list):
        return ExecutorMode()
    agent_active = False
    others: list[str] = []
    for row in executors:
        if not isinstance(row, dict):
            continue
        kind = str(row.get("executor_type") or "").strip().lower()
        seen = _instant(row.get("executor_updated_at"))
        if not kind or seen is None or seen < limit:
            continue
        if kind == AGENT_EXECUTOR_TYPE:
            agent_active = True
        else:
            others.append(str(row.get("executor_name") or kind).strip()[:100])
    if agent_active or not others:
        return ExecutorMode()
    return ExecutorMode(agent_in_use=False, executors=tuple(dict.fromkeys(others)))


#: #4381: the verdicts a fact read from the subject's own source proves (inventory record, sensor or agent
#: record, the profile's declared and excluded hosts, the latest committed pass). A case whose every member
#: no longer holds on one of them resolves through a gate held by a person; any other verdict proposes.
SOURCE_EVIDENCE: frozenset[str] = frozenset(
    {
        SEEN_AGAIN,
        UNDER_THRESHOLD,
        SYNC_RESTORED,
        SUPERSEDED_BY_LIVE_RECORD,
        SOURCE_NOT_READ,
        SEEN_IN_FINDINGS,
        SENSOR_REPORTING,
        SENSOR_ON_POSSIBLE_MATCH,
        AGENT_REPORTING,
        SIGNAL_SOURCE_NOT_INVENTORY,
        DECLARED,
        EXCLUDED,
        OUT_OF_SCOPE,
        SILENT_EVERYWHERE,
        HANDED_TO_STALE,
        PAIR_SPLIT,
    }
)
#: What the decision of a released signal starts with (:func:`_release`).
CASE_CLOSED = "the case closed"
CASE_STAYS_OPEN = "another issue keeps the case open"
#: The lead of the note on a decision a source-evidence close cancelled (#4381).
SOURCE_CLOSE_LEAD = "closed on its source's evidence (#4381)"


@dataclass(frozen=True)
class Verdict:
    """One member signal decided again: ``holds``, the reason code and the evidence line."""

    holds: bool
    reason: str
    evidence: str = ""


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _recorded_seen(signal: Any) -> datetime | None:
    evidence = signal.evidence if isinstance(signal.evidence, dict) else {}
    try:
        return _utc(datetime.fromisoformat(str(evidence.get("last_seen_at"))))
    except (TypeError, ValueError):
        return None


def _seen_reason(signal: Any, seen: datetime) -> str:
    """``seen_again`` when the subject was seen after the sighting the signal recorded, else ``under_threshold``."""
    before = _recorded_seen(signal)
    return SEEN_AGAIN if before is None or seen > before else UNDER_THRESHOLD


@dataclass(frozen=True)
class DriftContext:
    """What the ``surface_drift`` rule reads (#4201): the declared index, the exclusions, the scope, the latest pass."""

    declared: Any
    excluded: tuple[str, ...] = ()
    domains: tuple[str, ...] = ()
    ranges: tuple[str, ...] = ()
    latest_pass_at: datetime | None = None
    #: ``attack_surface.drift_exposure_max_age_days`` (#4300).
    max_age_days: int = 14


@dataclass(frozen=True)
class CoverageContext:
    """What the ``blind_spot`` rule reads (#4216).

    ``sensor_seen`` maps a device key (``asset:<id>`` / ``record:<id>``, ``sensor_coverage.device_key``)
    to the latest ``last_seen_at`` of an EDR record of the device (``None``: an EDR record with no date);
    a device absent has no EDR record. ``agents`` maps an OpenAEV asset id and a host name key to the
    inventory's OpenAEV record.
    """

    sensor_seen: dict[str, datetime | None]
    agents: dict[str, Any]
    #: #4391: how OpenAEV reaches endpoints (default: its agent, the #4216 rule).
    mode: ExecutorMode = ExecutorMode()
    #: #4391: host name key -> latest ``last_seen_at`` of an EDR record of that host (executor mode only).
    edr_by_host: dict[str, datetime | None] = dc_field(default_factory=dict)
    #: #4803: device key (``asset:<id>``, ``record:<id>``) or host name key -> ``((source, last_seen_at), ...)``,
    #: the latest sighting of the device per inventory source (every source: the rule leaves the gap's own out).
    device_seen: dict[str, tuple[tuple[str, datetime | None], ...]] = dc_field(default_factory=dict)
    #: #5622: host name key of a ``blind_spot:asset:<host>`` gap -> the canonical asset keys (``asset:<id>``)
    #: of the inventory records of that name (several: devices sharing a name, never decided on).
    host_assets: dict[str, tuple[str, ...]] = dc_field(default_factory=dict)
    #: #6375: inventory source -> its freshest sighting of any device of the organization. A source with
    #: nothing fresher than a device's own sighting has stopped syncing, so its silence proves nothing.
    source_alive: dict[str, datetime] = dc_field(default_factory=dict)
    #: #6395: device key (``asset:<id>``) of a ``no_sensor`` gap -> its possible matches holding an EDR record
    #: (``sensor_coverage.match_sensors``): a match with an active sensor ends the gap.
    sensor_matches: dict[str, list[dict[str, Any]]] = dc_field(default_factory=dict)
    #: #6616: the device keys of ``sensor_seen`` whose every EDR record is a silent sensor of unknown activity.
    silent_devices: frozenset[str] = frozenset()
    #: #6854: device key (``asset:<id>``) of a ``merge_candidate`` gap -> the ids of the assets an administrator split
    #: it from.
    split_from: dict[str, frozenset[str]] = dc_field(default_factory=dict)
    #: #7319: the device keys of ``sensor_seen`` whose every EDR record is a silent sensor, its activity known or not.
    silent_sensors: frozenset[str] = frozenset()
    #: #7319: the id of a silent-sensor control signal -> its device key, when the inventory holds the device.
    control_devices: dict[str, str] = dc_field(default_factory=dict)


def _other_sources(coverage: CoverageContext, keys: list[str], exclude: tuple[str, ...]) -> dict[str, datetime]:
    """Source -> latest dated sighting of the device under *keys*, sources in *exclude* left out (#4803)."""
    out: dict[str, datetime] = {}
    for key in dict.fromkeys(k for k in keys if k):
        for source, seen in coverage.device_seen.get(key, ()):
            name = str(source or "").strip().lower()
            at = _utc(seen)
            if not name or name in exclude or at is None:
                continue
            if name not in out or at > out[name]:
                out[name] = at
    return out


def clip_at_word(text: str, limit: int) -> str:
    """*text* cut to at most *limit* characters at a word boundary, ``…`` appended when cut (#4991, pure)."""
    if len(text) <= limit:
        return text
    cut = text[: max(0, limit - 1)]
    space = cut.rfind(" ")
    if space > limit // 2:
        cut = cut[:space]
    return cut.rstrip(" ,;:") + "\u2026"


def _sensor_source(coverage: CoverageContext, keys: list[str], names: tuple[str, ...], fallback: str) -> str:
    """The source among *names* that last saw the device under *keys*, else *fallback* (#4991)."""
    dated = _other_sources(coverage, keys, ())
    named = [(at, name) for name, at in dated.items() if name in names]
    return max(named)[1] if named else fallback


def silent_everywhere(
    sensor_seen: datetime | None,
    others: dict[str, datetime],
    *,
    now: datetime,
    stale_days: int,
    subject: str,
    signal_id: Any = None,
    sensor_source: str = "",
    alive: dict[str, datetime] | None = None,
) -> Verdict | None:
    """#4803 (pure): the verdict of a coverage gap whose sensor stopped with every other source, else ``None``.

    *others* are the device's other sources and their latest sighting. ``None`` (the coverage rule decides)
    when the sensor's last report is unknown, no other source is dated, or one is fresher than the sensor by
    more than :data:`SILENT_TOLERANCE` (the device lives elsewhere: a real gap). Otherwise the device is
    offline, not uncovered: under ``stale_after_days`` the gap no longer holds (``silent_everywhere``), past it
    the stale-asset path owns the device (``handed_to_stale``). The evidence names the sensor's source and
    date first, then every other source (#4991).

    #6375: *alive* (source -> its freshest sighting of any device of the organization) answers ``None`` too
    when a compared source saw no device later than this one by :data:`SILENT_TOLERANCE`: that source's
    inventory stopped syncing, so the device's silence there is a sync lag, never a refusal on a doubt.
    """
    sensor = _utc(sensor_seen)
    if sensor is None or not others:
        return None
    freshest = max(others.values())
    if freshest > sensor + SILENT_TOLERANCE:
        return None
    if alive and sync_lagging(others, alive):
        return None
    days = max(0, (now - freshest).days)
    sources = ", ".join(f"{name}: {at.isoformat()}" for name, at in sorted(others.items()))
    tail = f"; signal {signal_id}" if signal_id else ""
    handover = freshest + timedelta(days=stale_days)
    head = (
        f"{subject}: sensor {sensor_source or 'not named'} last seen {sensor.isoformat()}; other sources {sources}; "
        f"freshest {freshest.isoformat()}"
    )
    if freshest >= now - timedelta(days=stale_days):
        return Verdict(
            False,
            SILENT_EVERYWHERE,
            f"{head}; every source silent since {freshest.isoformat()} ({days} days): the device is offline, not "
            f"uncovered, so the coverage gap no longer holds; the stale-asset path takes it at {stale_days} days "
            f"({handover.isoformat()}){tail}",
        )
    return Verdict(
        False,
        HANDED_TO_STALE,
        f"{head}; every source silent since {freshest.isoformat()} ({days} days), past the {stale_days}-day "
        f"threshold since {handover.isoformat()}: the device is offline, the stale-asset path owns it{tail}",
    )


def sync_lagging(others: dict[str, datetime], alive: dict[str, datetime]) -> list[str]:
    """#6375 (pure): the sources of *others* whose inventory saw no device later than this one's sighting by
    :data:`SILENT_TOLERANCE` (their sync stopped); a source *alive* does not know is never counted."""
    out: list[str] = []
    for name, seen in sorted(others.items()):
        latest = _utc(alive.get(name))
        if latest is not None and latest <= seen + SILENT_TOLERANCE:
            out.append(name)
    return out


def _record_keys(record: Any, host: str = "") -> list[str]:
    """The device keys of an inventory record: its canonical asset and its host name keys."""
    from app.services.inventory.rows import name_key

    keys: list[str] = []
    asset_id = getattr(record, "asset_id", None)
    if asset_id:
        keys.append(f"asset:{asset_id}")
    for value in (host, getattr(record, "name", None), getattr(record, "hostname", None)):
        if value:
            keys.append(name_key(str(value)))
    name = str(getattr(record, "name_key", "") or "")
    if name:
        keys.append(name)
    return keys


def _device_reported(dated: dict[str, datetime]) -> dict[str, datetime]:
    """#5622: the sources whose sighting is the device itself: an identity provider's sign-in (a server-side
    token refresh) is not the device reporting, so its date never counts as a sighting."""
    from app.services.inventory.asset_identity import source_class

    return {name: at for name, at in dated.items() if source_class(name) != "idp"}


def _decide_asset_gap(signal: Any, host: str, coverage: CoverageContext, limit: datetime, stale_days: int) -> Verdict:
    """#5622: a host-named gap judged by the #4803 comparison on its canonical inventory asset.

    The sensor date is the device's EDR record when there is one, else its freshest dated device-reported
    source. A host the inventory does not know, or a name several devices share, keeps the gap (never a
    refusal or a close on a doubt); a source fresher than the sensor past the tolerance keeps it too.
    """
    from app.services.inventory.rows import name_key

    host_key = name_key(host)
    assets = coverage.host_assets.get(host_key, ())
    if len(assets) > 1:
        return Verdict(True, NO_RULE)
    dated = _device_reported(_other_sources(coverage, [host_key, *assets], ()))
    if not dated:
        return Verdict(True, NO_RULE)
    sensors = sensor_coverage.edr_sources()
    edr = [(at, name) for name, at in dated.items() if name in sensors]
    seen, source = max(edr) if edr else max((at, name) for name, at in dated.items())
    # Every device-reported source, the sensor's own included: the freshest of them dates the silence.
    offline = silent_everywhere(
        seen,
        dated,
        now=limit + timedelta(days=stale_days),
        alive=coverage.source_alive,
        stale_days=stale_days,
        subject=f"asset {host}",
        signal_id=getattr(signal, "id", None),
        sensor_source=source,
    )
    return offline or Verdict(True, STILL_UNCOVERED)


def _offline_no_sensor(
    signal: Any, device: str, coverage: CoverageContext, limit: datetime, stale_days: int
) -> Verdict | None:
    """#6397 (pure): ``handed_to_stale`` for a ``no_sensor`` device whose device-reported sources were all last
    seen before *limit*, else ``None`` (the gap holds).

    The device must be read (an entry in ``device_seen``) and carry at least one dated device-reported source:
    a device the inventory does not date, or one an identity provider alone dates, keeps the gap (never a
    refusal on a doubt). An undated source never counts as a sighting.
    """
    if device not in coverage.device_seen:
        return None
    dated = _device_reported(_other_sources(coverage, [device], ()))
    if not dated:
        return None
    freshest = max(dated.values())
    if freshest >= limit:
        return None
    days = max(0, (limit + timedelta(days=stale_days) - freshest).days)
    sources = ", ".join(f"{name}: {at.isoformat()}" for name, at in sorted(dated.items()))
    tail = f"; signal {signal.id}" if getattr(signal, "id", None) else ""
    return Verdict(
        False,
        HANDED_TO_STALE,
        f"device {device}: no EDR sensor; every device-reported source silent since {freshest.isoformat()} "
        f"({days} days), past the {stale_days}-day threshold ({sources}): the device is offline, not "
        f"uncovered, the stale-asset path owns it{tail}",
    )


def _edr_only_stale(
    signal: Any, device: str, seen: datetime, coverage: CoverageContext, limit: datetime, stale_days: int
) -> Verdict | None:
    """#6397 (pure): ``handed_to_stale`` for a sensor silent past the threshold (*seen* before *limit*) when no
    source of the device other than its EDR records is dated, else ``None`` (the #4803 rule decided)."""
    if _other_sources(coverage, [device], sensor_coverage.edr_sources()):
        return None
    days = max(0, (limit + timedelta(days=stale_days) - seen).days)
    tail = f"; signal {signal.id}" if getattr(signal, "id", None) else ""
    return Verdict(
        False,
        HANDED_TO_STALE,
        f"device {device}: sensor {_sensor_source(coverage, [device], sensor_coverage.edr_sources(), 'EDR')} last seen "
        f"{seen.isoformat()} ({days} days), past the {stale_days}-day threshold, and no other source dates the "
        f"device: the device is offline, the stale-asset path owns it{tail}",
    )


def _instant(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return _utc(value)
    try:
        return _utc(datetime.fromisoformat(str(value).replace("Z", "+00:00")))
    except (TypeError, ValueError):
        return None


def _offline_sensor(
    signal: Any, device: str, seen: datetime, coverage: CoverageContext, limit: datetime, stale_days: int
) -> Verdict | None:
    """The staleness verdict of a device whose own sensor stopped at *seen*, before *limit*, else ``None``."""
    # #4803: a sensor silent with every other source of the device is a staleness question.
    offline = silent_everywhere(
        seen,
        _other_sources(coverage, [device], sensor_coverage.edr_sources()),
        now=limit + timedelta(days=stale_days),
        alive=coverage.source_alive,
        stale_days=stale_days,
        subject=f"device {device}",
        signal_id=getattr(signal, "id", None),
        sensor_source=_sensor_source(coverage, [device], sensor_coverage.edr_sources(), "EDR"),
    )
    if offline is None and device in coverage.device_seen:
        # #6397: the EDR record is the device's only dated source and it is past the threshold:
        # a staleness question the stale-asset path owns, never a coverage gap held open.
        offline = _edr_only_stale(signal, device, seen, coverage, limit, stale_days)
    return offline


def _decide_silent_device(
    signal: Any, detail: str, device: str, coverage: CoverageContext, limit: datetime, stale_days: int
) -> Verdict:
    """A ``sensor_silent`` or ``merge_candidate`` gap of a device whose own EDR sensor is silent (#6616).

    A possible match holding the active record that replaced the silent one makes it a reconciliation: the
    ``sensor_silent`` gap ends and the ``merge_candidate`` one holds while the two assets stay apart.
    """
    seen = _utc(coverage.sensor_seen[device])
    offline = _offline_sensor(signal, device, seen, coverage, limit, stale_days) if seen is not None else None
    if offline is not None:
        return offline
    match = sensor_coverage.replacing_match(coverage.sensor_matches.get(device), limit)
    if detail == "merge_candidate":
        return Verdict(True, STILL_UNCOVERED) if match is not None else _decide_unmatched_pair(signal, device, coverage)
    if match is not None:
        return Verdict(
            False,
            SENSOR_ON_POSSIBLE_MATCH,
            f"device {device}: its EDR sensor is silent and its possible match asset:{match.get('asset_id')} "
            f"(same {match.get('kind')}), kept apart by the inventory, holds the active one",
        )
    return Verdict(True, STILL_STALE if seen is not None else NOT_READABLE)


def _decide_unmatched_pair(signal: Any, device: str, coverage: CoverageContext) -> Verdict:
    """A ``merge_candidate`` gap with no active match left: over when an administrator split the pair (#6854, pure).

    A match whose sensor went silent, or that cannot be read, proves nothing: the gap holds.
    """
    evidence = signal.evidence if isinstance(signal.evidence, dict) else {}
    matched = str(evidence.get("matched_asset_id") or "")
    if matched and matched in coverage.split_from.get(device, ()):
        return Verdict(
            False,
            PAIR_SPLIT,
            f"device {device}: an administrator split it from its possible match asset:{matched}, they are two devices",
        )
    return Verdict(True, NOT_READABLE)


def _decide_blind_spot(
    signal: Any,
    key: str,
    evidence: dict[str, Any],
    coverage: CoverageContext,
    limit: datetime,
    stale_days: int,
    since: datetime | None = None,
) -> Verdict:
    detail, device = member_ends.sensor_device(key)
    if detail:
        own = _utc(coverage.sensor_seen.get(device))
        silent = device in coverage.silent_devices or (own is not None and own < limit)
        if silent and detail != "no_sensor":
            return _decide_silent_device(signal, detail, device, coverage, limit, stale_days)
        if detail == "merge_candidate" and device in coverage.sensor_seen:
            # #6395: the two assets were merged since (or the device's own sensor reports): reconciled.
            return Verdict(False, SENSOR_REPORTING, f"device {device}: an EDR sensor now reports it")
        if detail != "sensor_silent" and device not in coverage.sensor_seen:
            # #6395: not merged is not uncovered: a possible match of the device with an active sensor.
            match = sensor_coverage.active_match(coverage.sensor_matches.get(device), limit)
            if detail == "merge_candidate":
                # The reconciliation holds while the match still reports and the two assets stay apart.
                if match is not None:
                    return Verdict(True, STILL_UNCOVERED)
                return _decide_unmatched_pair(signal, device, coverage)
            if match is not None:
                return Verdict(
                    False,
                    SENSOR_ON_POSSIBLE_MATCH,
                    f"device {device}: an EDR sensor reports its possible match asset:{match.get('asset_id')} "
                    f"(same {match.get('kind')}), kept apart by the inventory",
                )
        if device not in coverage.sensor_seen:
            if detail == "no_sensor":
                # #6397: a device no source has reported within the threshold is offline, not uncovered.
                return _offline_no_sensor(signal, device, coverage, limit, stale_days) or Verdict(True, STILL_UNCOVERED)
            # A silent sensor whose record is gone holds.
            return Verdict(True, NOT_READABLE)
        seen = _utc(coverage.sensor_seen[device])
        if detail == "no_sensor":
            when = f", last seen {seen.isoformat()}" if seen else ""
            return Verdict(False, SENSOR_REPORTING, f"device {device}: an EDR sensor now reports it{when}")
        if seen is None:
            return Verdict(True, NOT_READABLE)
        before = _instant(evidence.get("sensor_last_seen_at"))
        sighting = since or _instant(getattr(signal, "first_seen_at", None))
        newer = before is None or seen > before
        dated = since is not None or (newer and device in coverage.silent_sensors)
        if dated and sighting is not None and seen <= sighting:
            # #7319: a silent sensor is back once it sent data after the finding was first seen, not before.
            return Verdict(True, STILL_STALE)
        return Verdict(
            False,
            SEEN_AGAIN if newer else UNDER_THRESHOLD,
            f"device {device}: its EDR sensor sent activity {seen.isoformat()}, within the {stale_days}-day threshold",
        )
    asset_host = member_ends.asset_host(key)
    if asset_host:
        return _decide_asset_gap(signal, asset_host, coverage, limit, stale_days)
    ids, host = member_ends.agent_refs(key, evidence)
    if not ids and not host:
        return Verdict(True, NO_RULE)
    if not coverage.mode.agent_in_use:
        return _decide_by_executor(
            ids,
            host,
            coverage,
            limit,
            stale_days,
            signal_id=getattr(signal, "id", None),
            sighting=_instant(evidence.get("last_seen_at")) or _instant(getattr(signal, "observed_at", None)),
        )
    record = next((coverage.agents[i.lower()] for i in ids if i.lower() in coverage.agents), None)
    if record is None and host:
        from app.services.inventory.rows import name_key

        record = coverage.agents.get(name_key(host))
    if record is None:
        return Verdict(True, NOT_READABLE)
    seen = _utc(getattr(record, "last_seen_at", None))
    # The gap's own sighting: the agent's last report it recorded, else when the gap was recorded.
    sighting = _instant(evidence.get("last_seen_at")) or _instant(getattr(signal, "observed_at", None))
    if seen is None or sighting is None:
        return Verdict(True, NOT_READABLE)
    fields = record.fields if isinstance(getattr(record, "fields", None), dict) else {}
    status = str(fields.get("status") or "").strip().lower() or "not stated"
    # #4216 comment: the copied status may lag a sync behind; a report after the sighting, within the
    # threshold, is the agent reporting again whatever the status says.
    if seen <= sighting or seen < limit:
        # #4803: an agent silent with every other source of the device is a staleness question.
        offline = silent_everywhere(
            seen,
            _other_sources(coverage, _record_keys(record, host), (_OPENAEV_SOURCE,)),
            now=limit + timedelta(days=stale_days),
            alive=coverage.source_alive,
            stale_days=stale_days,
            subject=f"asset {(ids[0] if ids else '') or getattr(record, 'external_id', '') or host}",
            signal_id=getattr(signal, "id", None),
            sensor_source=f"{_OPENAEV_SOURCE} agent",
        )
        return offline or Verdict(True, STILL_STALE)
    return Verdict(
        False,
        AGENT_REPORTING,
        f"OpenAEV record {getattr(record, 'name', '?')} ({getattr(record, 'external_id', '') or 'no id'}, status "
        f"{status}) last seen {seen.isoformat()}, after the gap's sighting {sighting.isoformat()}",
    )


def _decide_silent_control(
    signal: Any,
    evidence: dict[str, Any],
    coverage: CoverageContext,
    limit: datetime,
    stale_days: int,
    since: datetime | None = None,
) -> Verdict:
    """A control reading of a silent sensor (#7319, pure): the coverage rule on its device, as for the coverage finding.

    A device the inventory does not hold is judged on the activity its source gave for it.
    """
    device = coverage.control_devices.get(str(getattr(signal, "id", None)))
    if device:
        key = f"{member_ends.SENSOR_GAP}sensor_silent:{device}"
        return _decide_blind_spot(signal, key, evidence, coverage, limit, stale_days, since)
    at = edr_activity.stamp(evidence.get(edr_activity.LAST_EVENT))
    if at is None:
        return Verdict(True, NOT_READABLE)
    if not edr_activity.ends_silence(at, since or _instant(getattr(signal, "first_seen_at", None)), limit):
        return Verdict(True, STILL_STALE)
    return Verdict(
        False,
        SEEN_AGAIN,
        f"device {signal.subject_ref}: its EDR sensor sent activity {at.isoformat()}, within the {stale_days}-day "
        "threshold",
    )


def _decide_by_executor(
    ids: list[str],
    host: str,
    coverage: CoverageContext,
    limit: datetime,
    stale_days: int,
    *,
    signal_id: Any = None,
    sighting: datetime | None = None,
) -> Verdict:
    """An agent gap judged on the executor OpenAEV actually uses (#4391), never on the agent heartbeat."""
    from app.services.inventory.rows import name_key

    names = ", ".join(coverage.mode.executors) or "another executor"
    record = next((coverage.agents[i.lower()] for i in ids if i.lower() in coverage.agents), None)
    if record is None and host:
        # #4803 reopen: a gap that names its device by host only (no OpenAEV asset id in its evidence) reads
        # the OpenAEV record by host name key, as agent mode does, so the canonical asset is read too.
        record = coverage.agents.get(name_key(host))
    keys = [name_key(host)] if host else []
    for value in (getattr(record, "name", None), getattr(record, "hostname", None)):
        if value:
            keys.append(name_key(str(value)))
    seen = None
    found = False
    for k in dict.fromkeys(k for k in keys if k):
        if k in coverage.edr_by_host:
            found = True
            at = _utc(coverage.edr_by_host[k])
            if at is not None and (seen is None or at > seen):
                seen = at
    label = host or (ids[0] if ids else "?")
    if found and seen is not None and seen >= limit:
        return Verdict(
            False,
            EXECUTOR_REACHES,
            f"host {label}: OpenAEV runs endpoints through {names}, not its agent; the EDR record of the host "
            f"reported {seen.isoformat()}, within the {stale_days}-day threshold",
        )
    # #4803: the executor's EDR record silent with every other source of the device: not a coverage gap. The
    # EDR sighting is the host-name one, else the one of the device's canonical asset (a name that differs).

    device_keys = list(keys)
    if record is not None:
        device_keys.extend(_record_keys(record, host))
    sensors = sensor_coverage.edr_sources()
    exclude: tuple[str, ...] = sensors
    sensor_source = _sensor_source(coverage, device_keys, sensors, "EDR")
    if seen is None:
        edr = _other_sources(coverage, device_keys, ())
        dated = [at for name, at in edr.items() if name in sensors]
        seen = max(dated) if dated else None
    if seen is None:
        # #4803 reopen: no EDR record of the device in the inventory (the executor is read live, not synced):
        # the gap's sensor date is the OpenAEV record's last report, else the gap's own sighting; OpenAEV then
        # stands for the sensor and is left out of the other sources it is compared with.
        seen = _utc(getattr(record, "last_seen_at", None)) if record is not None else None
        sensor_source = f"{_OPENAEV_SOURCE} record" if seen is not None else "the gap's own sighting"
        seen = seen or _utc(sighting)
        exclude = (*exclude, _OPENAEV_SOURCE)
    if seen is not None:
        offline = silent_everywhere(
            seen,
            _other_sources(coverage, device_keys, exclude),
            now=limit + timedelta(days=stale_days),
            alive=coverage.source_alive,
            stale_days=stale_days,
            subject=f"asset {(ids[0] if ids else '') or label}",
            signal_id=signal_id,
            sensor_source=sensor_source,
        )
        if offline is not None:
            return offline
    return Verdict(True, AGENT_NOT_IN_USE)


def _declared_line(asset: Any, by: str) -> str:
    parts = [f"source {getattr(asset, 'source', '') or 'manual'}"]
    owner = str(getattr(asset, "asset_owner", "") or "")
    if owner:
        parts.append(f"owner {owner[:200]}")
    parts.append(f"matched on {by}")
    return f"record {str(getattr(asset, 'name', '') or '?')[:200]} ({', '.join(parts)})"


def _declared_verdict(
    subject: str,
    evidence: dict[str, Any],
    line: str,
    *,
    signal: Any = None,
    row: Any = None,
    validations: Any = None,
    now: datetime | None = None,
    max_age_days: int = 14,
) -> Verdict:
    """The verdict of a drift whose subject is now declared: it holds while its exposure is current (#4235, #4300)."""
    seen = case_drift_declared.current_exposure(
        evidence,
        seen_at=getattr(signal, "last_seen_at", None) or getattr(signal, "first_seen_at", None),
        now=now or datetime.now(UTC),
        baseline=row,
        validations=validations,
        max_age_days=max_age_days,
    )
    if seen.state == case_drift_declared.EXPOSED:
        # #7451: a drift that records no port is held by the check that proved the exposure, which is named.
        shown = f"still answers on {', '.join(seen.exposure[:8])}" if seen.exposure else seen.line
        return Verdict(True, DECLARED_BUT_EXPOSED, f"{subject} is now declared ({line}) and {shown}"[:300])
    if seen.state == case_drift_declared.GONE:
        return Verdict(False, EXPOSURE_GONE, f"{subject} is now declared ({line}); {seen.line}"[:300])
    if seen.state == case_drift_declared.AGED:
        return Verdict(False, EXPOSURE_NOT_CURRENT, f"{subject} is now declared ({line}); {seen.line}"[:300])
    return Verdict(False, DECLARED, f"{subject} is now declared: {line}")


def _decide_drift_host(
    key: str,
    evidence: dict[str, Any],
    hosts: dict[str, Any],
    drift: DriftContext,
    *,
    signal: Any = None,
    validations: Any = None,
    now: datetime | None = None,
) -> Verdict:
    host = key[len(member_ends.DRIFT_HOST) : -len(member_ends.NEW_HOST)]
    ips = evidence.get("ips") or []
    row = hosts.get(host)
    ip = str(ips[0]) if ips else str(getattr(row, "ip", "") or "")
    asset, by = case_drift_declared.declared_asset(drift.declared, host, ip)
    if asset is not None:
        return _declared_verdict(
            f"host {host}",
            evidence,
            _declared_line(asset, by),
            signal=signal,
            row=row,
            validations=validations,
            now=now,
            max_age_days=drift.max_age_days,
        )
    pattern = observed_hosts.excluded_by(host, drift.excluded)
    if pattern:
        return Verdict(False, EXCLUDED, f"host {host} is now excluded by attack_surface.excluded_hosts {pattern!r}")
    seen = _utc(getattr(row, "last_seen_at", None)) if row is not None else None
    if seen is None or drift.latest_pass_at is None:
        return Verdict(True, NOT_READABLE)
    if seen >= drift.latest_pass_at and not observed_hosts.in_scope(host, ip, drift.domains, drift.ranges):
        return Verdict(
            False,
            OUT_OF_SCOPE,
            f"host {host} seen by the pass of {drift.latest_pass_at.isoformat()} outside the owned domains and ranges",
        )
    return Verdict(True, STILL_DRIFTING)


def _decide_drift_asset(
    key: str,
    evidence: dict[str, Any],
    drift: DriftContext,
    *,
    signal: Any = None,
    validations: Any = None,
    now: datetime | None = None,
) -> Verdict:
    asset_id = key[len(member_ends.DRIFT_ASSET) :]
    if evidence.get(NOT_SURFACE_FLAG) is True:
        # #4307: the asset_created repair read the asset and found no exposure: a new record.
        category = str(evidence.get("asset_category") or "unknown category")
        return Verdict(False, NOT_SURFACE, f"OpenAEV asset {asset_id} ({category}) carries no exposure fact")
    keys: list[tuple[str, str]] = []
    for field, kind in (("external_references", "external reference"), ("hostnames", "hostname"), ("assets", "name")):
        values = evidence.get(field) or []
        keys.extend((str(v), kind) for v in (values if isinstance(values, list) else [values]) if str(v or "").strip())
    ips = evidence.get("ips") or []
    keys.extend((str(v), "address") for v in (ips if isinstance(ips, list) else [ips]) if str(v or "").strip())
    if not keys:
        return Verdict(True, NOT_READABLE)
    for value, kind in keys:
        # #4371: the drift's own OpenAEV record never declares it, and a shared address declares nothing.
        asset, by = case_drift_declared.declared_asset(
            drift.declared,
            value,
            value if kind == "address" else "",
            unique_ip=True,
            own=("openaev", asset_id.split(":", 1)[0]),
        )
        if asset is not None:
            return _declared_verdict(
                f"OpenAEV asset {asset_id} ({kind} {value})",
                evidence,
                _declared_line(asset, by),
                signal=signal,
                validations=validations,
                now=now,
                max_age_days=drift.max_age_days,
            )
    return Verdict(True, STILL_DRIFTING)


def _unlooked(signal: Any, record: Any, looks: source_looks.Looks | None, now: datetime) -> tuple[str, str] | None:
    """#7327: why the age of *record* does not say its asset is gone, ``(reason, words)``, or ``None`` (pure)."""
    sync = looks.syncs.get(str(record.sync_id or "")) if looks else None
    if looks is None or sync is None:
        return None
    given = looks.sightings.get(str(record.id))
    if given is not None:
        return SEEN_IN_FINDINGS, f"{record.source} gave a finding or a signal on it on {given.isoformat()}"
    raised = getattr(signal, "first_seen_at", None) or now
    if source_looks.never_looked(sync, raised):
        return SOURCE_NOT_READ, "its sync had not looked for it when the signal was raised, nor since"
    return None


def narrowed(verdict: Verdict, only: frozenset[str]) -> Verdict:
    """*verdict*, held when *only* names the reasons that count and its own is not one (pure, #7327)."""
    return verdict if verdict.holds or not only or verdict.reason in only else Verdict(True, NO_RULE)


def decide_member(
    signal: Any,
    *,
    records: dict[str, Any],
    sync_ids: set[str],
    hosts: dict[str, Any],
    now: datetime,
    stale_days: int,
    drift: DriftContext | None = None,
    coverage: CoverageContext | None = None,
    record_sources: tuple[str, ...] = (),
    validations: Any = None,
    live: Any = None,
    looks: source_looks.Looks | None = None,
    since: datetime | None = None,
) -> Verdict:
    """Whether *signal* still holds today (pure): see the module rule.

    *validations* are the case's validation references, read by the declared drift rule (#4300).

    *live* (#5625) is ``live_devices.live_devices`` of the members' records: an unseen
    record whose device is live under another record of the same ``device_id`` no longer holds.

    *looks* (#7327): the syncs of the records and what their source said of them since; none, nothing is read of it.

    *record_sources* narrows the rule to inventory records of those sources (#4210): any other
    member holds (``no_rescope_rule``), so the case stays open.

    *since* (#7436): only activity after it ends a silent sensor, whatever its record says today. A signal in no
    case gives its latest sighting; without it, a member is judged from its first one.
    """
    key = str(signal.dedupe_key or "")
    if not member_ends.has_rule(signal):
        return Verdict(True, NO_RULE)
    if record_sources and not key.startswith(member_ends.INVENTORY):
        return Verdict(True, NO_RULE)
    if signal.trigger_path == "blind_spot":
        evidence = signal.evidence if isinstance(signal.evidence, dict) else {}

        # A member read without its subject (a projection, a stub) holds no provider to name.
        named = signal_sources.signal_provider_named_as_inventory_gap(
            signal.trigger_path, getattr(signal, "subject_ref", None)
        )
        if named:
            # #4815: a signal source is no inventory source: the gap never held (the platform's own rule).
            return Verdict(
                False,
                SIGNAL_SOURCE_NOT_INVENTORY,
                f"{named} is bound as a signal source, not an inventory source: what it sees and the "
                "inventory lacks is no coverage gap (#4815)",
            )
        if coverage is None:
            return Verdict(True, NOT_READABLE)
        return _decide_blind_spot(signal, key, evidence, coverage, now - timedelta(days=stale_days), stale_days, since)
    if signal.trigger_path == "control_decay":
        evidence = signal.evidence if isinstance(signal.evidence, dict) else {}
        if coverage is None:
            return Verdict(True, NOT_READABLE)
        return _decide_silent_control(signal, evidence, coverage, now - timedelta(days=stale_days), stale_days, since)
    if signal.trigger_path == "surface_drift":
        evidence = signal.evidence if isinstance(signal.evidence, dict) else {}
        if drift is None:
            return Verdict(True, NOT_READABLE)
        if key.startswith(member_ends.DRIFT_HOST):
            return _decide_drift_host(key, evidence, hosts, drift, signal=signal, validations=validations, now=now)
        return _decide_drift_asset(key, evidence, drift, signal=signal, validations=validations, now=now)
    limit = now - timedelta(days=stale_days)
    evidence = signal.evidence if isinstance(signal.evidence, dict) else {}
    if key.startswith(member_ends.INVENTORY):
        record = records.get(str(evidence.get("record_id") or ""))
        if record is None:
            return Verdict(True, NOT_READABLE)
        if record_sources and str(record.source or "") not in record_sources:
            return Verdict(True, NO_RULE)
        where = f"record {record.name} (source {record.source})"
        if str(evidence.get("detail") or "") == "orphaned":
            sync_id = str(record.sync_id or "")
            if sync_id and sync_id not in sync_ids:
                return Verdict(True, STILL_STALE)
            return Verdict(False, SYNC_RESTORED, f"{where}: its sync exists again")
        seen = _utc(record.last_seen_at)
        if seen is not None and seen < limit:
            twin = live_devices.live_twin(record, live, limit)
            if twin is not None:
                return Verdict(
                    False,
                    SUPERSEDED_BY_LIVE_RECORD,
                    f"{where} last seen {seen.isoformat()} ({(now - seen).days} days): its device is live under "
                    f"record {twin.id} (source {twin.source}), seen {twin.last_seen_at.isoformat()}",
                )
            spared = _unlooked(signal, record, looks, now)
            if spared is not None:
                return Verdict(False, spared[0], f"{where} last seen {seen.isoformat()}: {spared[1]}")
        if seen is None or seen < limit:
            return Verdict(True, STILL_STALE)
        return Verdict(
            False,
            _seen_reason(signal, seen),
            f"{where} last seen {seen.isoformat()}, within the {stale_days}-day threshold",
        )
    if key.startswith(member_ends.SURFACE) and key.endswith(":unseen"):
        host = key[len(member_ends.SURFACE) : -len(":unseen")]
        row = hosts.get(host)
        seen = _utc(getattr(row, "last_seen_at", None)) if row is not None else None
        if seen is None:
            return Verdict(True, NOT_READABLE)
        if seen < limit:
            return Verdict(True, STILL_STALE)
        return Verdict(
            False,
            _seen_reason(signal, seen),
            f"host {host} last seen {seen.isoformat()} by the attack-surface pass, within the {stale_days}-day threshold",
        )
    return Verdict(True, NO_RULE)


def case_outcome(validation_plan: bool, signal_verdicts: list[Verdict], other_members: int) -> tuple[bool, str]:
    """``(closes, reason)`` of one case from its open members (pure).

    It closes only when it has at least one signal member, every one no longer holds, no member
    of another source is open and it carries no validation plan; the reason is the most frequent
    member reason of that side.
    """
    if validation_plan:
        return False, VALIDATION_PLAN
    if not signal_verdicts:
        return False, NO_RULE
    holding = [v.reason for v in signal_verdicts if v.holds]
    if holding:
        if len(holding) < len(signal_verdicts):
            return False, OTHER_MEMBER_HOLDS
        return False, Counter(holding).most_common(1)[0][0]
    if other_members:
        return False, OTHER_MEMBER_HOLDS
    return True, Counter(v.reason for v in signal_verdicts).most_common(1)[0][0]


def proven_by_source(signal_verdicts: list[Verdict]) -> bool:
    """Whether every member verdict no longer holds on a fact read from its own source (pure, #4381)."""
    return bool(signal_verdicts) and all(not v.holds and v.reason in SOURCE_EVIDENCE for v in signal_verdicts)


def _cursor(value: str | None) -> uuid.UUID | None:
    if not value:
        return None
    try:
        return uuid.UUID(str(value))
    except ValueError:
        raise ValueError("cursor must be the next_cursor a previous call answered") from None


async def _case_page(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    paths: list[str],
    states: list[str],
    case_ids: list[uuid.UUID],
    after: uuid.UUID | None,
    size: int,
) -> tuple[int, list[CtemCase]]:
    where = [
        CtemCase.organization_id == organization_id,
        CtemCase.state.in_(states),
        CtemCase.demo.is_(False),
        CtemCase.trigger_path.in_(paths),
    ]
    if case_ids:
        where.append(CtemCase.id.in_(case_ids))
    total = int((await db.execute(select(func.count()).select_from(CtemCase).where(*where))).scalar_one() or 0)
    statement = select(CtemCase).where(*where)
    if after is not None:
        statement = statement.where(CtemCase.id > after)
    return total, list((await db.execute(statement.order_by(CtemCase.id).limit(size))).scalars())


async def _open_members(db: AsyncSession, case_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[CtemCaseIssue]]:
    out: dict[uuid.UUID, list[CtemCaseIssue]] = defaultdict(list)
    if case_ids:
        rows = await db.execute(
            select(CtemCaseIssue).where(CtemCaseIssue.case_id.in_(case_ids), CtemCaseIssue.open.is_(True))
        )
        for row in rows.scalars():
            out[row.case_id].append(row)
    return out


async def _signals(db: AsyncSession, ids: list[uuid.UUID]) -> dict[str, CtemSignal]:
    if not ids:
        return {}
    rows = await db.execute(select(CtemSignal).where(CtemSignal.id.in_(ids)))
    return {str(r.id): r for r in rows.scalars()}


async def _records(db: AsyncSession, organization_id: uuid.UUID, signals: list[CtemSignal]) -> dict[str, Any]:
    from app.models.organization_asset_record import OrganizationAssetRecord

    ids: list[uuid.UUID] = []
    for s in signals:
        evidence = s.evidence if isinstance(s.evidence, dict) else {}
        try:
            ids.append(uuid.UUID(str(evidence.get("record_id"))))
        except ValueError:
            continue
    if not ids:
        return {}
    rows = await db.execute(
        select(OrganizationAssetRecord).where(
            OrganizationAssetRecord.organization_id == organization_id, OrganizationAssetRecord.id.in_(ids)
        )
    )
    return {str(r.id): r for r in rows.scalars()}


async def _looks(
    db: AsyncSession, organization_id: uuid.UUID, records: dict[str, Any], at: datetime, stale_days: int
) -> source_looks.Looks:
    """#7327: what says whether the source of each record of *records* looked for it (``source_looks.read``)."""
    return await source_looks.read(db, organization_id, records.values(), since=at - timedelta(days=stale_days))


async def _live_devices(
    db: AsyncSession, organization_id: uuid.UUID, records: dict[str, Any], at: datetime, stale_days: int
) -> dict[str, Any]:
    """#5625: the live record of each device the members' records name (``live_devices.live_devices``)."""
    return await live_devices.live_devices(
        db, organization_id, list(records.values()), since=at - timedelta(days=stale_days)
    )


async def _hosts(db: AsyncSession, organization_id: uuid.UUID, signals: list[CtemSignal]) -> dict[str, Any]:
    from app.models.ctem_surface_observation import CtemSurfaceObservation

    names = [host for host in (_surface_host(str(s.dedupe_key or "")) for s in signals) if host]
    if not names:
        return {}
    rows = await db.execute(
        select(CtemSurfaceObservation).where(
            CtemSurfaceObservation.organization_id == organization_id, CtemSurfaceObservation.host.in_(names)
        )
    )
    return {r.host: r for r in rows.scalars()}


async def _gate_holds(db: AsyncSession, case: Any) -> bool:
    """Whether an automatic close of *case* must go to its person (the sweep's helper, #3802)."""
    return await retire._gate_holds(db, case)


async def _propose_close(db: AsyncSession, case: Any, *, reason: str, resolution: str, now: datetime) -> bool:
    """Propose the close to the held gate (the sweep's helper, #3802): the history note once and,
    #4644, the recommended close option on the open decision, answered in one step."""
    return await retire.propose_close(
        db, case, reason=reason[:300], evidence=EVIDENCE_LEAD, resolution=resolution, now=now
    )


def close_resolution(why: str) -> str:
    """The resolution a re-scope close writes (pure): ``fixed`` when the exposure is gone (#4300), else not relevant."""
    return "fixed" if why == EXPOSURE_GONE else same_upgrade.NOT_RELEVANT


def _surface_host(key: str) -> str:
    """The attack-surface host a ``stale_asset`` unseen or ``surface_drift`` new-host key names, else ``""``."""
    if key.startswith(member_ends.SURFACE) and key.endswith(":unseen"):
        return key[len(member_ends.SURFACE) : -len(":unseen")]
    if key.startswith(member_ends.DRIFT_HOST) and key.endswith(member_ends.NEW_HOST):
        return key[len(member_ends.DRIFT_HOST) : -len(member_ends.NEW_HOST)]
    return ""


async def _drift_context(db: AsyncSession, organization_id: uuid.UUID, profile: Any) -> DriftContext | None:
    """The ``surface_drift`` rule's reads (#4201), or ``None`` when the inventory is unreadable (every drift holds)."""
    from app.services.inventory import asset_store as store

    try:
        # #4233: "declared" is the profile index and the merged inventory lookup_assets reads.
        declared = case_drift_declared.DeclaredIndex(
            observed_hosts.declared_hosts(profile), await store.identifier_index(db, organization_id)
        )
        latest = await observed_hosts.previous_pass(db, organization_id)
    except Exception:
        logger.warning(
            "CTEM re-scope: the inventory or the latest pass of %s is unreadable", organization_id, exc_info=True
        )
        return None
    surface = getattr(profile, "attack_surface", None)
    return DriftContext(
        declared=declared,
        excluded=tuple(getattr(surface, "excluded_hosts", None) or ()),
        domains=tuple(getattr(profile, "owned_domains", None) or ()),
        ranges=tuple(getattr(profile, "address_ranges", None) or ()),
        latest_pass_at=latest.at if latest is not None else None,
        max_age_days=int(getattr(surface, "drift_exposure_max_age_days", None) or 14),
    )


def _record_id(evidence: Any) -> uuid.UUID | None:
    """The inventory record a signal's *evidence* names, else ``None``."""
    try:
        return uuid.UUID(str((evidence if isinstance(evidence, dict) else {}).get("record_id") or ""))
    except ValueError:
        return None


async def _joined_assets(
    db: AsyncSession, organization_id: uuid.UUID, raised_on: dict[str, uuid.UUID]
) -> dict[str, uuid.UUID]:
    """#6627: the asset each gap of *raised_on* (``asset:<id>`` -> its record) is judged on now that its own is gone.

    A gap whose asset still exists is absent: it stays judged on that asset.
    """
    from app.models.organization_asset import OrganizationAsset
    from app.models.organization_asset_record import OrganizationAssetRecord as Rec

    if not raised_on:
        return {}
    rows = await db.execute(
        select(Rec.id, Rec.asset_id).where(
            Rec.organization_id == organization_id,
            Rec.id.in_(sorted(set(raised_on.values()))),
            Rec.asset_id.is_not(None),
        )
    )
    current = {row[0]: row[1] for row in rows.all()}
    moved = {
        device: current[record_id]
        for device, record_id in raised_on.items()
        if record_id in current and device != f"asset:{current[record_id]}"
    }
    if not moved:
        return {}
    held = {uuid.UUID(device[len("asset:") :]) for device in moved}
    alive = set((await db.execute(select(OrganizationAsset.id).where(OrganizationAsset.id.in_(held)))).scalars())
    return {device: asset for device, asset in moved.items() if uuid.UUID(device[len("asset:") :]) not in alive}


async def _control_devices(db: AsyncSession, organization_id: uuid.UUID, signals: list[Any]) -> dict[str, str]:
    """The device key of each silent-sensor control signal the inventory holds one EDR device for (#7319).

    By the source's device id, else by the name when one device alone has it.
    """
    from app.models.organization_asset_record import OrganizationAssetRecord as Rec
    from app.services.inventory.rows import name_key

    wanted: dict[str, tuple[str, str]] = {}
    for s in signals:
        if getattr(s, "trigger_path", "") != "control_decay" or not coverage_causes.is_silent_sensor(s):
            continue
        device = str(s.evidence.get("device_id") or "").strip().lower()
        wanted[str(s.id)] = ("device", device) if device else ("name", name_key(str(s.subject_ref or "")))
    if not wanted:
        return {}
    ids = sorted({value for kind, value in wanted.values() if kind == "device"})
    names = sorted({value for kind, value in wanted.values() if kind == "name" and value})
    rows = await db.execute(
        select(Rec.id, Rec.asset_id, func.lower(Rec.external_id), Rec.name_key).where(
            Rec.organization_id == organization_id,
            func.lower(Rec.source).in_(sensor_coverage.edr_sources()),
            or_(func.lower(Rec.external_id).in_(ids), Rec.name_key.in_(names)),
        )
    )
    held: dict[tuple[str, str], set[str]] = defaultdict(set)
    for record_id, asset_id, external_id, named in rows.all():
        key = f"asset:{asset_id}" if asset_id else f"record:{record_id}"
        held[("device", str(external_id))].add(key)
        held[("name", str(named))].add(key)
    return {signal: next(iter(held[on])) for signal, on in wanted.items() if len(held.get(on, ())) == 1}


async def _coverage_context(db: AsyncSession, organization_id: uuid.UUID, signals: list[Any]) -> CoverageContext | None:
    """The ``blind_spot`` rule's reads (#4216), or ``None`` when the inventory is unreadable (every gap holds)."""
    from app.models.organization_asset_record import OrganizationAssetRecord as Rec
    from app.services.inventory.rows import name_key

    sensors = sensor_coverage.edr_sources()
    devices: set[str] = set()
    silenceable: set[str] = set()
    #: #6627: the record each asset-keyed gap was raised on, to find the device again when its asset joined another.
    raised_on: dict[str, uuid.UUID] = {}
    paired: set[str] = set()
    agent_ids: set[str] = set()
    hosts: set[str] = set()
    asset_hosts: set[str] = set()
    try:
        control_devices = await _control_devices(db, organization_id, signals)
    except Exception:
        logger.warning("CTEM re-scope: the sensor records of %s are unreadable", organization_id, exc_info=True)
        return None
    devices.update(control_devices.values())
    silenceable.update(control_devices.values())
    for s in signals:
        if getattr(s, "trigger_path", "") != "blind_spot":
            continue
        key = str(s.dedupe_key or "")
        detail, device = member_ends.sensor_device(key)
        if detail:
            devices.add(device)
            if device.startswith("asset:") and (on := _record_id(s.evidence)) is not None:
                raised_on[device] = on
            if detail != "no_sensor":
                silenceable.add(device)
            if detail == "merge_candidate" and device.startswith("asset:"):
                paired.add(device)
            continue
        if member_ends.asset_host(key):
            asset_hosts.add(name_key(member_ends.asset_host(key)))
            continue
        ids, host = member_ends.agent_refs(key, s.evidence if isinstance(s.evidence, dict) else {})
        agent_ids.update(i.lower() for i in ids)
        if host:
            hosts.add(name_key(host))
    try:
        sensor_seen: dict[str, datetime | None] = {}
        silent_devices: frozenset[str] = frozenset()
        silent_sensors: set[str] = set()
        asset_of: dict[str, uuid.UUID] = {}
        record_asset: dict[str, uuid.UUID] = {}
        record_ids = [uuid.UUID(d[len("record:") :]) for d in devices if d.startswith("record:")]
        if record_ids:
            rows = await db.execute(
                select(Rec.id, Rec.asset_id, Rec.source, Rec.last_seen_at, Rec.fields).where(
                    Rec.organization_id == organization_id, Rec.id.in_(record_ids)
                )
            )
            record_rows: list[Any] = list(rows.all())
            for rid, asset_id, source, check_in, fields in record_rows:
                if str(source or "").lower() in sensors:
                    # #5617: the sensor's activity, never a silent sensor's check-in.
                    sensor_seen[f"record:{rid}"], silent = sensor_coverage.sensor_activity(fields, check_in)
                    if silent:
                        silent_sensors.add(f"record:{rid}")
                    if asset_id:
                        # #4803: its device's other sources are read through the canonical asset.
                        record_asset[f"record:{rid}"] = asset_id
                elif asset_id:
                    # Matched to its canonical asset since the gap was recorded.
                    asset_of[f"record:{rid}"] = asset_id
        asset_of.update(await _joined_assets(db, organization_id, raised_on))
        asset_ids = {uuid.UUID(d[len("asset:") :]) for d in devices if d.startswith("asset:")} | set(asset_of.values())
        if asset_ids:
            rows = await db.execute(
                select(Rec.asset_id, Rec.fields, Rec.last_seen_at).where(
                    Rec.organization_id == organization_id,
                    Rec.asset_id.in_(list(asset_ids)),
                    func.lower(Rec.source).in_(sensors),
                )
            )
            # #5617: the latest sensor activity of the asset's EDR records, never a silent sensor's check-in.
            sensor_rows = rows.all()
            by_asset, unknown = sensor_coverage.latest_activity(sensor_rows)
            silent_assets = sensor_coverage.proven_silent(sensor_rows)
            silent_sensors |= {f"asset:{asset_id}" for asset_id in silent_assets}
            silent_devices = frozenset(f"asset:{asset_id}" for asset_id in unknown)
            for asset_id, seen in by_asset.items():
                sensor_seen[f"asset:{asset_id}"] = seen
            for device, asset_id in asset_of.items():
                if asset_id in by_asset:
                    sensor_seen[device] = by_asset[asset_id]
                    if asset_id in silent_assets:
                        silent_sensors.add(device)
                    if asset_id in unknown and device.startswith("asset:"):
                        silent_devices |= {device}
        agents: dict[str, Any] = {}
        if agent_ids or hosts:
            match = []
            if agent_ids:
                match.append(func.lower(Rec.external_id).in_(list(agent_ids)))
            if hosts:
                match.append(Rec.name_key.in_(list(hosts)))
            rows = await db.execute(
                select(Rec).where(
                    Rec.organization_id == organization_id, func.lower(Rec.source) == "openaev", or_(*match)
                )
            )
            for record in rows.scalars():
                agents[str(record.external_id or "").lower()] = record
                agents.setdefault(str(record.name_key or ""), record)
        host_assets: dict[str, tuple[str, ...]] = {}
        if asset_hosts:
            # #5622: the canonical assets a host-named gap's name resolves to.
            rows = await db.execute(
                select(Rec.name_key, Rec.asset_id)
                .where(
                    Rec.organization_id == organization_id,
                    Rec.name_key.in_(sorted(asset_hosts)),
                    Rec.asset_id.is_not(None),
                )
                .distinct()
            )
            found: dict[str, set[uuid.UUID]] = defaultdict(set)
            for named, asset_id in rows.all():
                found[str(named)].add(asset_id)
            host_assets = {k: tuple(f"asset:{a}" for a in sorted(v, key=str)) for k, v in found.items()}
            asset_ids |= {a for v in found.values() for a in v}
        device_seen = await _device_seen(
            db,
            organization_id,
            asset_ids | set(record_asset.values()),
            {**asset_of, **record_asset},
            hosts | asset_hosts,
            agents,
        )
        source_alive = await _source_alive(db, organization_id) if device_seen else {}
    except Exception:
        logger.warning("CTEM re-scope: the coverage records of %s are unreadable", organization_id, exc_info=True)
        return None
    sensor_matches: dict[str, list[dict[str, Any]]] = {}
    unsensored = [uuid.UUID(d[len("asset:") :]) for d in devices if d.startswith("asset:") and d not in sensor_seen]
    # #6616: a gap on a device's own silent sensor also reads the matches that may have replaced it.
    silenced = [uuid.UUID(d[len("asset:") :]) for d in silenceable if d.startswith("asset:") and d in sensor_seen]
    if unsensored or silenced:
        # #6395: the possible matches of the gaps' assets no EDR record of their own reports. Unreadable:
        # none, so every gap is judged on its own asset as before (never a close on a doubt).
        try:
            sensor_matches = {
                **await sensor_coverage.match_sensors(db, organization_id, unsensored),
                **await sensor_coverage.replacing_sensors(db, organization_id, silenced),
            }
        except Exception:
            logger.warning("CTEM re-scope: the possible matches of %s are unreadable", organization_id, exc_info=True)
    split_from: dict[str, frozenset[str]] = {}
    if paired:
        from app.services.inventory.asset_records import split_assets

        try:
            apart = await split_assets(db, organization_id)
            for device in paired:
                # #6627: judged on the asset its record is on now.
                others = apart.get(asset_of.get(device) or uuid.UUID(device[len("asset:") :]), set())
                split_from[device] = frozenset(str(other) for other in others)
        except Exception:
            # Unreadable: no split is known, so every pair holds (never a close on a doubt).
            logger.warning("CTEM re-scope: the split records of %s are unreadable", organization_id, exc_info=True)
    mode = ExecutorMode()
    edr_by_host: dict[str, datetime | None] = {}
    if agent_ids or hosts:
        mode = await _executor_mode(db)
    if not mode.agent_in_use:
        try:
            edr_by_host = await _edr_by_host(db, organization_id, hosts, agents)
        except Exception:
            # An unreadable EDR inventory holds every agent gap (AGENT_NOT_IN_USE): never a close on a doubt.
            logger.warning("CTEM re-scope: the EDR records of %s are unreadable", organization_id, exc_info=True)
    return CoverageContext(
        sensor_seen=sensor_seen,
        agents=agents,
        mode=mode,
        edr_by_host=edr_by_host,
        device_seen=device_seen,
        host_assets=host_assets,
        source_alive=source_alive,
        sensor_matches=sensor_matches,
        silent_devices=silent_devices,
        split_from=split_from,
        silent_sensors=frozenset(silent_sensors),
        control_devices=control_devices,
    )


async def _source_alive(db: AsyncSession, organization_id: uuid.UUID) -> dict[str, datetime]:
    """#6375: inventory source -> its freshest ``last_seen_at`` over every record of the organization."""
    from app.models.organization_asset_record import OrganizationAssetRecord as Rec

    rows = await db.execute(
        select(Rec.source, func.max(Rec.last_seen_at))
        .where(Rec.organization_id == organization_id, Rec.last_seen_at.is_not(None))
        .group_by(Rec.source)
    )
    out: dict[str, datetime] = {}
    for source, seen in rows.all():
        name, at = str(source or "").strip().lower(), _utc(seen)
        if name and at is not None and (name not in out or at > out[name]):
            out[name] = at
    return out


async def _device_seen(
    db: AsyncSession,
    organization_id: uuid.UUID,
    asset_ids: set[uuid.UUID],
    record_asset: dict[str, uuid.UUID],
    hosts: set[str],
    agents: dict[str, Any],
) -> dict[str, tuple[tuple[str, datetime | None], ...]]:
    """#4803: the latest sighting per inventory source of every device a gap names (every source, the
    device-management and other inventory records included), keyed by ``asset:<id>``, ``record:<id>`` and
    host name key, so the rule tells a device offline everywhere from a sensor dead on a living device."""
    from app.models.organization_asset_record import OrganizationAssetRecord as Rec
    from app.services.inventory.rows import name_key

    by_key: dict[str, dict[str, datetime | None]] = defaultdict(dict)

    def _keep(key: str, source: Any, seen: datetime | None) -> None:
        name = str(source or "").strip().lower()
        if not key or not name:
            return
        stored = by_key[key].get(name)
        if name not in by_key[key] or (seen is not None and (stored is None or seen > stored)):
            by_key[key][name] = seen

    ids = set(asset_ids)
    names = set(hosts)
    for record in agents.values():
        if getattr(record, "asset_id", None):
            ids.add(record.asset_id)
        for value in (getattr(record, "name", None), getattr(record, "hostname", None)):
            if value:
                names.add(name_key(str(value)))
        if getattr(record, "name_key", None):
            names.add(str(record.name_key))
    names.discard("")
    if ids:
        rows = await db.execute(
            select(Rec.asset_id, Rec.source, func.max(Rec.last_seen_at))
            .where(Rec.organization_id == organization_id, Rec.asset_id.in_(list(ids)))
            .group_by(Rec.asset_id, Rec.source)
        )
        for asset_id, source, seen in rows.all():
            _keep(f"asset:{asset_id}", source, seen)
    if names:
        rows = await db.execute(
            select(Rec.name_key, Rec.source, func.max(Rec.last_seen_at))
            .where(Rec.organization_id == organization_id, Rec.name_key.in_(sorted(names)))
            .group_by(Rec.name_key, Rec.source)
        )
        for key, source, seen in rows.all():
            _keep(str(key), source, seen)
    for device, asset_id in record_asset.items():
        for source, seen in by_key.get(f"asset:{asset_id}", {}).items():
            _keep(device, source, seen)
    return {key: tuple(sources.items()) for key, sources in by_key.items()}


#: #4803: the verdicts that refuse a ``blind_spot`` signal at recording: its premise does not hold.
REFUSED_PREMISES: frozenset[str] = frozenset({SILENT_EVERYWHERE, HANDED_TO_STALE})


async def refused_premises(
    db: AsyncSession,
    organization_id: uuid.UUID,
    items: list[tuple[str, dict[str, Any], datetime | None]],
    *,
    now: datetime,
    stale_days: int,
) -> dict[str, str]:
    """#4803: dedupe key -> refusal reason of the ``blind_spot`` gaps (``(dedupe_key, evidence, observed_at)``)
    whose sensor or agent stopped with every other source of the device; the others are absent.

    The comparison is the re-scope's own (sensor last seen against the freshest other source, never the
    asset's merged ``last_seen_at``). An unreadable inventory refuses nothing (never a refusal on a doubt).
    """
    from types import SimpleNamespace

    signals = [
        SimpleNamespace(
            id=None, trigger_path="blind_spot", dedupe_key=key, evidence=evidence or {}, observed_at=observed or now
        )
        for key, evidence, observed in items
        if key
    ]
    signals = [
        s
        for s in signals
        if member_ends.sensor_device(s.dedupe_key)[0]
        or member_ends.asset_host(s.dedupe_key)
        or member_ends.agent_refs(s.dedupe_key, s.evidence) != ([], "")
    ]
    if not signals:
        return {}
    coverage = await _coverage_context(db, organization_id, signals)
    if coverage is None:
        return {}
    limit = now - timedelta(days=stale_days)
    out: dict[str, str] = {}
    for s in signals:
        verdict = _decide_blind_spot(s, s.dedupe_key, s.evidence, coverage, limit, stale_days)
        if verdict.reason in REFUSED_PREMISES:
            out[s.dedupe_key] = f"{verdict.reason}: {verdict.evidence}"[:500]
    return out


async def refused_premise(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    trigger_path: str,
    dedupe_key: str,
    evidence: dict[str, Any] | None,
    observed_at: datetime | None,
    now: datetime | None = None,
) -> str | None:
    """#4803: why a ``blind_spot`` signal an agent records is refused (its premise fails), else ``None``.

    Reads the profile's ``stale_after_days``; any other path, an unreadable profile or inventory refuses nothing.
    """
    if trigger_path != "blind_spot" or not dedupe_key:
        return None
    from app.services.organization import profile as org_context

    try:
        # A savepoint: a failed read rolls back alone and never aborts the caller's transaction,
        # which goes on to record the signal (Postgres refuses every statement after an error).
        async with db.begin_nested():
            _version, profile = await org_context.current_profile(db, organization_id)
            surface = getattr(profile, "attack_surface", None)
            stale_days = int(
                getattr(surface, "stale_after_days", live_devices.DEFAULT_STALE_DAYS) or live_devices.DEFAULT_STALE_DAYS
            )
            refused = await refused_premises(
                db,
                organization_id,
                [(dedupe_key, evidence or {}, observed_at)],
                now=now or datetime.now(UTC),
                stale_days=stale_days,
            )
    except Exception:
        logger.info("CTEM blind_spot premise check of %s unreadable; recorded", organization_id, exc_info=True)
        return None
    return refused.get(dedupe_key)


#: #4391: an executor whose ``executor_updated_at`` is older than this is idle.
EXECUTOR_ACTIVE_DAYS = 7


async def _executor_mode(db: AsyncSession) -> ExecutorMode:
    """How OpenAEV reaches endpoints (#4391), from ``/api/executors`` of a connected OpenAEV integration.

    Read with the integration's reader identities (``openaev_events._read_object``); no
    integration, or no answer, keeps the agent mode (the #4216 rule, unchanged).
    """
    from app.models.integration import Integration

    try:
        rows = await db.execute(
            select(Integration.id).where(Integration.provider == "openaev", Integration.status == "connected")
        )
        integration_ids = [str(i) for i in rows.scalars()]
    except Exception:
        logger.info("CTEM re-scope: OpenAEV integrations unreadable; agent mode kept", exc_info=True)
        return ExecutorMode()
    limit = datetime.now(UTC) - timedelta(days=EXECUTOR_ACTIVE_DAYS)
    for integration_id in integration_ids:
        try:
            body = await openaev_events._read_object(integration_id, "/api/executors")
        except Exception:
            logger.info("CTEM re-scope: OpenAEV executors of %s unread", integration_id, exc_info=True)
            continue
        if body is None or body is openaev_injects.GONE:
            continue
        return executor_mode(body, limit=limit)
    return ExecutorMode()


async def _edr_by_host(
    db: AsyncSession, organization_id: uuid.UUID, hosts: set[str], agents: dict[str, Any]
) -> dict[str, datetime | None]:
    """Host name key -> latest ``last_seen_at`` of an EDR record of that host (#4391)."""
    from app.models.organization_asset_record import OrganizationAssetRecord as Rec
    from app.services.inventory.rows import name_key

    keys = set(hosts)
    for record in agents.values():
        for value in (getattr(record, "name", None), getattr(record, "hostname", None)):
            if value:
                keys.add(name_key(str(value)))
    keys.discard("")
    if not keys:
        return {}
    rows = await db.execute(
        select(Rec.name_key, func.max(Rec.last_seen_at))
        .where(
            Rec.organization_id == organization_id,
            Rec.name_key.in_(sorted(keys)),
            func.lower(Rec.source).in_(sensor_coverage.edr_sources()),
        )
        .group_by(Rec.name_key)
    )
    return {str(k): seen for k, seen in rows.all()}


async def _refile_for_executor(
    db: AsyncSession, pending: Any, case: Any, mode: ExecutorMode, *, actor: str | None, now: datetime
) -> int:
    """Flag the agent-based open decisions of a kept agent-gap *case* and ask its loop to refile them (#4391).

    One history row per case names the executor (``loop_requested``, the #4353 path), so the owner's
    ruling applies to every sibling case in one pass; a decision already flagged writes nothing.
    """
    flagged = await agent_decisions.flag_agent_decisions(db, case, executors=mode.executors, now=now)
    if not flagged:
        return 0
    names = ", ".join(mode.executors) or "another executor"
    loop_requests.request_loop(
        db,
        pending,
        case,
        actor=actor or system_actor.SYSTEM_ACTOR,
        reason=agent_decisions.refile_reason(names, len(flagged)),
        history=[],
        now=now,
    )
    return len(flagged)


async def _sync_ids(db: AsyncSession) -> set[str]:
    from app.models.organization_profile import OrganizationContextSync

    return {str(i) for i in (await db.execute(select(OrganizationContextSync.id))).scalars()}


def _rekeyed(key: str, at: datetime) -> str:
    """A closed signal's key, freed for the next sighting of the same record or host."""
    suffix = f":rescoped:{int(at.timestamp())}"
    return f"{key[: 200 - len(suffix)]}{suffix}"


def key_freed(key: str) -> bool:
    """Whether :func:`_rekeyed` wrote *key*: its signal no longer stands for the record or host (pure)."""
    return ":rescoped:" in key


def free_key(signal: CtemSignal, at: datetime) -> None:
    """Free the key of a *signal* its closed case keeps, so the next finding on its record is a new signal (#7440)."""
    old = str(signal.dedupe_key)
    signal.dedupe_key = _rekeyed(old, at)
    signal.evidence = {**(signal.evidence if isinstance(signal.evidence, dict) else {}), "key": old}
    signal.updated_at = at


def withdraw(signal: CtemSignal, *, reason: str, code: str, params: dict[str, Any], at: datetime) -> str:
    """Discard a *signal* that no longer holds, before any case took it; answers the key it held.

    Its key is freed, so the next sighting of the same record or host records a new signal.
    """
    old = str(signal.dedupe_key)
    signal.dedupe_key = _rekeyed(old, at)
    signal.state = "discarded"
    signal.evidence = {**(signal.evidence if isinstance(signal.evidence, dict) else {}), "rescoped": code, "key": old}
    signal.decision = {
        **(signal.decision if isinstance(signal.decision, dict) else {}),
        "outcome": "discarded",
        "state": "discarded",
        "reason": reason[:300],
        "reason_code": code,
        "reason_params": params,
        "decided_at": at.isoformat(),
    }
    signal.updated_at = at
    return old


def _refreshed_label(signal: CtemSignal, record: Any, now: datetime, stale_days: int) -> str | None:
    """The label of a kept inventory ``unseen`` signal as the pass writes it today, or ``None`` when unchanged.

    Since #4210 the label carries no day count and no threshold (they are in the evidence).
    """
    evidence = signal.evidence if isinstance(signal.evidence, dict) else {}
    if (
        record is None
        or evidence.get("detail") != "unseen"
        or not str(signal.dedupe_key).startswith(member_ends.INVENTORY)
    ):
        return None
    seen = _utc(record.last_seen_at)
    if seen is None:
        return None
    days = max(stale_days, (now - seen).days)
    label = f"{record.name}: {device_lifecycle.reason('unseen', {'days_unseen': days}, stale_days)}"[:300]
    return None if label == signal.subject_label else label


def _relabel(signals: list[CtemSignal], records: dict[str, Any], now: datetime, stale_days: int) -> int:
    """Write :func:`_refreshed_label` on each of *signals* that has one; answers how many changed (#4308).

    Kept, withdrawn and released signals alike: a signal whose record is gone keeps its label.
    """
    changed = 0
    for s in signals:
        evidence = s.evidence if isinstance(s.evidence, dict) else {}
        label = _refreshed_label(s, records.get(str(evidence.get("record_id") or "")), now, stale_days)
        if label:
            s.subject_label = label
            s.updated_at = now
            changed += 1
    return changed


#: The day count and threshold an inventory case title carried before #4210.
_TITLE_COUNT = re.compile(r": not seen by its source for \d+ days \(threshold \d+\)")


def refreshed_title(title: str) -> str | None:
    """A ``stale_asset`` case title without the day count and threshold it was opened with (#4210, pure).

    ``None`` when the title carries none.
    """
    new = _TITLE_COUNT.sub(": not seen by its source", title or "")
    return None if new == title else new


#: Pages the daily pass walks at most (:data:`PAGE` cases each); the rest waits for the next day.
DAILY_PAGES = 25


def ended_members(why: str, signals: list[CtemSignal], verdicts: list[Verdict]) -> list[tuple[CtemSignal, Verdict]]:
    """The members to close in a case kept open for *why* (#6854, pure): those a fact of their own source ended.

    None when the case is kept for another reason than a member that still holds (a validation plan).
    """
    if why != OTHER_MEMBER_HOLDS:
        return []
    return [(s, v) for s, v in zip(signals, verdicts, strict=True) if proven_by_source([v])]


async def _release(
    db: AsyncSession,
    organization_id: uuid.UUID,
    signals: list[CtemSignal],
    *,
    at: datetime,
    why: str,
    lead: str = CASE_CLOSED,
) -> None:
    """Re-key the signals of a closed case or member with their decision, and free their attack-surface key.

    The record or host that crosses the threshold again then records a new signal (a re-sighting of
    a ``case_opened`` one raises nothing), so a closed case or member does not silence the next one. *lead* says
    whether the case closed with it.
    """
    freed: dict[str, list[str]] = defaultdict(list)
    for s in signals:
        old = str(s.dedupe_key)
        host = _surface_host(old)
        if host:
            freed[host].append(old)
        s.dedupe_key = _rekeyed(old, at)
        # As the #3950 rollback: a signal bound to the case keeps case_opened (the resolved case owns it),
        # its decision says why; the re-key alone frees the next sighting.
        s.evidence = {**(s.evidence if isinstance(s.evidence, dict) else {}), "rescoped": REASON_CODE, "key": old}
        s.decision = {
            **(s.decision if isinstance(s.decision, dict) else {}),
            "outcome": "discarded",
            "reason": f"{lead}: the member no longer holds ({why})",
            "reason_code": REASON_CODE,
            "decided_at": at.isoformat(),
        }
        s.updated_at = at
    await _free_surface_keys(db, organization_id, freed)


async def _free_surface_keys(db: AsyncSession, organization_id: uuid.UUID, freed: dict[str, list[str]]) -> None:
    """Forget the signalled keys of the attack-surface baseline rows *freed* names (host -> old keys)."""
    from app.models.ctem_surface_observation import CtemSurfaceObservation

    if freed:
        rows = await db.execute(
            select(CtemSurfaceObservation).where(
                CtemSurfaceObservation.organization_id == organization_id, CtemSurfaceObservation.host.in_(list(freed))
            )
        )
        for row in rows.scalars():
            gone = set(freed.get(row.host, []))
            row.signalled = [k for k in (row.signalled or []) if k not in gone]
