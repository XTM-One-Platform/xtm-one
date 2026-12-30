# SPDX-License-Identifier: Apache-2.0

"""Evidence decay and blind spots as signals (CTEM-28, #1161): the evidence health pass.

An opt-in, scheduled pass reads from OpenCRQ, per risk scenario, the evidence
health of its in-scope supporting assets (``riskScenarios.getEvidenceHealth``)
and records each gap as a CTEM signal of the inside lens, recorded by
``system`` (``services/signal_record.record_signal``):

- path 9, control or evidence decay (``evidence_expired``): the newest
  evidence is older than ``evidence_health.max_age_days`` (``expired``), only a
  person attests the asset (``attested_only``), or a connector reports it but no
  observation was ever dated (``never_measured``);
- path 12, blind spot or coverage gap (``coverage_gap``): no source reports the
  asset (``no_source``), a machine's version is unknown (``version_unknown``),
  or a connector sync emptied (a run far below the previous one).

A gap never reads as safe: it fires on absence and on time, not only on a
fresh observation. A gap is an asset and a state, one signal while it lasts
(``cases/evidence_gap_signals``, #7326): a later evidence date updates it, and
the same gap raises again once a pass read that it ended. Every OpenCRQ tenant
the account can read is read apart, with its own cursor. The spine (scope gate,
cases) decides what each signal becomes. No model call, no gate. Design:
``dev-docs/ctem-evidence-health.md``.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.cases import (
    case_publish,
    case_topics,
    coverage_cases,
    evidence_gap_signals,
    member_close,
    signal_admission,
    signal_record,
)
from app.services.ctem.risks import case_events
from app.services.ctem.scoping import pending_events
from app.services.ctem.signals import evidence_pass, signal_sources
from app.services.ctem.signals import signals as ctem_signals

logger = logging.getLogger(__name__)

#: The two event kinds of the pass, by the trigger path each records on.
EVIDENCE_EXPIRED = "evidence_expired"
COVERAGE_GAP = "coverage_gap"
EVENT_PATHS: dict[str, str] = {EVIDENCE_EXPIRED: "control_decay", COVERAGE_GAP: "blind_spot"}
#: OpenCRQ evidence health state -> the event kind it raises; ``current`` raises nothing.
STATE_EVENTS: dict[str, str] = {
    "expired": EVIDENCE_EXPIRED,
    "attested_only": EVIDENCE_EXPIRED,
    "never_measured": EVIDENCE_EXPIRED,
    "no_source": COVERAGE_GAP,
    "version_unknown": COVERAGE_GAP,
}
#: Plain-language reason of each state, written on the signal.
STATE_REASONS: dict[str, str] = {
    "expired": "no evidence within the re-test delay",
    "attested_only": "attested by a person only, never measured by a connector",
    "never_measured": "reported by a connector but never measured",
    "no_source": "no source reports this asset",
    "version_unknown": "the version is unknown",
}
#: Risk scenarios one pass reads at most, and assets per scenario (OpenCRQ caps it at 500).
MAX_SCENARIOS = 50
#: #7326: what a scenario name keeps when its tenant's name follows it, so a case title holds both.
TENANT_SCENARIO_MAX = 80
#: The longest tenant name the pass writes.
TENANT_NAME_MAX = 60
ASSETS_PER_SCENARIO = 500
#: Recorded gaps (created or refreshed) the scheduled pass commits at once: a cut pass loses one batch at most.
COMMIT_BATCH = 25
#: #5587: the cases one pass may open at most; the new signals past it stay ``new`` for the paced recheck.
MAX_CASES_PER_PASS = 5
#: #5587: the gap states whose missing fact the merged XTM One inventory can hold, by the asset field it reads.
INVENTORY_FIELDS: dict[str, str] = {"version_unknown": "os_version"}
#: #7326: how long a pass OpenCRQ did not answer (a time-out, a server error) waits. A refusal waits for the cadence.
UNANSWERED_RETRY_SECONDS = 3600


#: ``covered(name, field, OpenCRQ record ids)``: whether the merged inventory holds *field* of a gap's asset.
Cover = Callable[[str, str, Sequence[str]], bool]


class EvidenceReadError(RuntimeError):
    """OpenCRQ could not be read; the pass records nothing. *unanswered*: it did not answer, it refused nothing."""

    def __init__(self, reason: str, *, unanswered: bool = True) -> None:
        super().__init__(reason)
        self.unanswered = unanswered


@dataclass(frozen=True)
class Gap:
    """One gap the pass records as a signal."""

    event: str
    subject_ref: str
    subject_label: str
    state: str
    reason: str
    dedupe_key: str
    evidence: dict[str, Any] = field(default_factory=dict)

    @property
    def trigger_path(self) -> str:
        return EVENT_PATHS[self.event]


class EvidenceReader(Protocol):
    #: The OpenCRQ tenant it reads, and its name when the account reads several (else ``""``), #7326.
    tenant: str
    tenant_name: str

    async def scenarios(self) -> list[dict[str, Any]]: ...

    async def evidence_health(self, scenario_id: str, max_age_days: int) -> dict[str, Any]: ...


def _asset_link(reader: Any, gap: Gap) -> dict[str, str]:
    """``{"link": <the asset's page in OpenCRQ>}`` when the reader can build it, else ``{}``.

    The case row pivots to it (#1357): an OpenCRQ supporting asset has no id route XTM One
    could build alone, its page lives under the tenant.
    """
    ids = gap.evidence.get("opencrq_asset_ids") or []
    build = getattr(reader, "asset_link", None)
    link = build(str(ids[0])) if ids and callable(build) else None
    return {"link": link} if isinstance(link, str) and link else {}


def _iso(value: Any) -> str:
    return str(value or "")[:40]


def _unmarked(row: dict[str, Any]) -> bool:
    """True only when OpenCRQ states the row carries no marking (``markingRefs: []``)."""
    refs = row.get("markingRefs")
    return isinstance(refs, list) and not refs


def gaps_of(scenario: dict[str, Any], health: dict[str, Any], *, tenant: str = "", tenant_name: str = "") -> list[Gap]:
    """The gaps of one scenario's evidence health, in OpenCRQ order (a pure function).

    One gap per asset whose state is not ``current``, and one per connector sync
    that emptied. The dedupe key names the asset and its state, never a date: an
    unchanged gap keeps its key, whatever its last evidence. Each gap keeps the
    *tenant* it was read in; *tenant_name*, given when the account reads several,
    is written after the risk scenario and the sync, so that two tenants' cases,
    keyed on those names, stay apart (#7326).

    Fail closed on markings: the owner's credential reads marked rows, and every
    administrator reads the signals, so an asset or a scenario that carries an
    OpenCRQ marking, or whose markings the answer does not state, raises no gap
    naming it. The emptied-sync gaps name no asset and no scenario and are kept.
    """
    sid = str(scenario.get("id") or "")
    of_tenant = f" ({tenant_name})" if tenant_name else ""
    sname = str(scenario.get("name") or sid)[: 200 if not of_tenant else TENANT_SCENARIO_MAX] + of_tenant
    read_in = {evidence_pass.TENANT_ID: tenant} if tenant else {}
    if tenant_name:
        read_in[evidence_pass.TENANT_NAME] = tenant_name
    out: list[Gap] = []
    assets = (health.get("assets") or []) if _unmarked(health) else []
    from app.services.xtm_one_authorship import OPENCRQ, is_xtm_one_authored, opencrq_sources_all_xtm_one

    for asset in assets:
        if not _unmarked(asset):
            continue
        # #4641: an asset only XTM One reports (its own push coming back) raises no gap.
        if is_xtm_one_authored(asset, OPENCRQ) or opencrq_sources_all_xtm_one(asset.get("sources")):
            continue
        state = str(asset.get("state") or "")
        event = STATE_EVENTS.get(state)
        asset_id = str(asset.get("supportingAssetId") or "")
        if event is None or not asset_id:
            continue
        name = str(asset.get("supportingAssetName") or asset.get("supportingAssetDerivedName") or asset_id)[:200]
        last = _iso(asset.get("lastEvidenceAt"))
        reason = STATE_REASONS[state]
        out.append(
            Gap(
                event=event,
                subject_ref=name,
                subject_label=f"{name}: {reason}",
                state=state,
                reason=reason,
                dedupe_key=evidence_gap_signals.asset_gap_key(
                    EVENT_PATHS[event], evidence_pass.PROVIDER, asset_id, state
                ),
                evidence={
                    "event": event,
                    "state": state,
                    "last_evidence_at": last or None,
                    "opencrq_asset_ids": [asset_id],
                    "risk_scenario_id": sid,
                    "risk_scenario": sname,
                    "impact": asset.get("impact"),
                    "sources": [
                        {"origin": s.get("origin"), "last_seen_at": _iso(s.get("lastSeenAt")) or None}
                        for s in (asset.get("sources") or [])[:10]
                        if isinstance(s, dict)
                    ],
                    **read_in,
                },
            )
        )
    for source in health.get("sources") or []:
        if not source.get("emptied"):
            continue
        kind = str(source.get("kind") or "")[:100]
        last = _iso(source.get("lastRunAt"))
        reason = (
            f"the {kind} sync emptied: {source.get('latestTotal')} rows after {source.get('previousTotal')}; "
            "its findings are not closed"
        )
        out.append(
            Gap(
                event=COVERAGE_GAP,
                subject_ref=f"{evidence_pass.PROVIDER}:{kind}{of_tenant}",
                subject_label=reason[:300],
                state="source_emptied",
                reason=reason,
                dedupe_key=evidence_gap_signals.source_gap_key(evidence_pass.PROVIDER, tenant, kind),
                evidence={
                    "event": COVERAGE_GAP,
                    "state": "source_emptied",
                    "sync_kind": kind,
                    "last_run_at": last or None,
                    "latest_total": source.get("latestTotal"),
                    "previous_total": source.get("previousTotal"),
                    **read_in,
                },
            )
        )
    return out


async def inventory_cover(db: AsyncSession, organization_id: uuid.UUID, *, several_tenants: bool = False) -> Cover:
    """#5587: ``covered(name, field, record_ids)``: whether the merged XTM One asset of a gap holds *field*.

    OpenCRQ reads one source record; the merged inventory holds the same machine from every
    source (an MDM, an EDR), so a version OpenCRQ's record lacks may be known. The asset that holds
    the OpenCRQ record (*record_ids*) is read first (#6497: a rename never loses it), then the name,
    matched as the inventory's identity lookup does (hostname, FQDN, name); a value of any
    source counts. A read failure answers ``False`` for every asset: the gap is kept.
    #7326: with *several_tenants*, a name never matches an asset that holds an OpenCRQ record: it may be the
    namesake of another tenant.
    """
    from sqlalchemy import select

    from app.models.organization_asset import OrganizationAsset
    from app.services.inventory import asset_store

    try:
        index = await asset_store.identifier_index(db, organization_id)
        held: dict[str, set[uuid.UUID]] = {}
        for field_name in set(INVENTORY_FIELDS.values()):
            value = OrganizationAsset.fields[field_name]["value"].astext
            rows = await db.execute(
                select(OrganizationAsset.id).where(
                    OrganizationAsset.organization_id == organization_id, value.is_not(None), value != ""
                )
            )
            held[field_name] = {row[0] for row in rows.all()}
    except Exception:
        logger.warning("CTEM evidence health: the inventory cover could not be read; gaps kept", exc_info=True)
        return lambda _name, _field, _record_ids: False

    by_record: dict[str, set[uuid.UUID]] = {}
    for asset in index.assets.values():
        for source, external_id in asset.refs:
            if source == evidence_pass.PROVIDER:
                by_record.setdefault(external_id, set()).add(asset.id)
    of_a_tenant = set().union(*by_record.values()) if several_tenants else set()

    def covered(name: str, field_name: str, record_ids: Sequence[str]) -> bool:
        ids = held.get(field_name) or set()
        if not ids:
            return False
        if any(by_record.get(record_id, set()) & ids for record_id in record_ids):
            return True
        if not str(name or "").strip():
            return False
        _kind, found = index.match(name)
        return any(a.id in ids and a.id not in of_a_tenant for a in found)

    return covered


def _covered_gap(gap: Gap, covered: Cover | None) -> bool:
    """#5587: whether the merged inventory holds the fact *gap* says is missing."""
    field_name = INVENTORY_FIELDS.get(gap.state)
    if not covered or not field_name or gap.event != COVERAGE_GAP:
        return False
    return covered(gap.subject_ref, field_name, [str(i) for i in gap.evidence.get("opencrq_asset_ids") or ()])


def _clock() -> float:
    return time.monotonic()


def _past(deadline: float | None) -> bool:
    return deadline is not None and _clock() >= deadline


def _mark(dedupe_key: str) -> str:
    """A short, stable mark of a gap's dedupe key: what a cursor keeps of the gaps a cut run already handled."""
    return hashlib.sha256(dedupe_key.encode()).hexdigest()[:16]


def _resumed_from(
    resume: Any, organization_id: uuid.UUID, max_age_days: int, scenario_ids: list[str]
) -> dict[str, Any] | None:
    """#4056: the cursor *resume* as typed values, or ``None`` when absent, unreadable or for other inputs.

    A cursor is valid only for the same organization, re-test delay and list of scenarios:
    otherwise the gaps already handled were read on other inputs than the rest, so the pass
    starts again from the first scenario.
    """
    if not isinstance(resume, dict) or resume.get("organization_id") != str(organization_id):
        return None
    if resume.get("max_age_days") != max_age_days or resume.get("scenario_ids") != scenario_ids:
        return None
    try:
        return {
            "at": datetime.fromisoformat(str(resume["at"])),
            "scenario": int(resume["scenario"]),
            "offset": int(resume["offset"]),
            "seen": {str(m) for m in resume.get("seen") or ()},
            "states": {str(k): {str(state) for state in v} for k, v in resume["states"].items()},
            "syncs": {str(k): bool(v) for k, v in resume["syncs"].items()},
            "covered": {str(m) for m in resume.get("covered") or ()},
            "counts": {str(k): int(v) for k, v in (resume.get("counts") or {}).items()},
            "by_state": {str(k): int(v) for k, v in (resume.get("by_state") or {}).items()},
            "resumed": int(resume.get("resumed", 0)),
        }
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


async def run_pass(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    reader: EvidenceReader,
    max_age_days: int,
    now: datetime | None = None,
    checkpoint: Callable[[Any], Awaitable[None]] | None = None,
    deadline: float | None = None,
    resume: dict[str, Any] | None = None,
    keep_cursor: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    covered: Cover | None = None,
    max_cases: int = MAX_CASES_PER_PASS,
) -> dict[str, Any]:
    """Read the evidence health of every scenario of the reader's tenant and record each gap; the caller commits.

    #5587: a gap whose missing fact the merged XTM One inventory holds (*covered*, read from the
    inventory when not given) is not recorded, and its open member closes; a pass opens at most
    *max_cases* cases, the new signals past it waiting for the paced recheck.

    Answers the counts, the case events to publish once committed, ``complete`` and,
    for a cut pass, the ``cursor`` to resume from. A gap or a source sync seen in
    several scenarios is recorded once.

    *checkpoint*, when given, is awaited with the case events of every
    :data:`COMMIT_BATCH` recorded gaps, created or refreshed (then cleared): the
    scheduled pass commits and publishes there, then *keep_cursor* is awaited with
    the position reached, so a pass cut past its budget keeps what it recorded.

    #4056: with *deadline* (``time.monotonic()``), the pass stops between two
    scenarios or two gaps once the deadline is past and answers ``complete: False``
    with its cursor (the scenario index, the gap offset in it, the gaps handled,
    the counts so far); *resume*, a cursor a cut pass kept, makes the next one go
    on from there with the same ``at`` and counts. Without a deadline the pass
    reads every scenario.
    """
    scenarios = (await reader.scenarios())[:MAX_SCENARIOS]
    scenario_ids = [str(s.get("id") or "") for s in scenarios]
    started = _resumed_from(resume, organization_id, max_age_days, scenario_ids)
    at = started["at"] if started else (now or datetime.now(UTC))
    counts: dict[str, int] = started["counts"] if started else {"recorded": 0, "new": 0}
    counts["scenarios"] = len(scenarios)
    # The gaps by OpenCRQ state (never_measured, attested_only, expired, ...), new or already
    # recorded: what a read of the last outcome counts per bucket (#3042).
    by_state: dict[str, int] = started["by_state"] if started else {}
    seen: set[str] = started["seen"] if started else set()
    # The states each asset was read in, by id, and whether each connector sync reads emptied (#7326).
    states: dict[str, set[str]] = started["states"] if started else {}
    syncs: dict[str, bool] = started["syncs"] if started else {}
    # #5587: the devices found covered by the inventory; kept in the cursor so a cut pass closes them on resume.
    covered_ids: set[str] = started["covered"] if started else set()
    resumed = started["resumed"] + 1 if started else 0
    first_scenario, first_offset = (started["scenario"], started["offset"]) if started else (0, 0)

    def _cursor(index: int, offset: int) -> dict[str, Any]:
        return {
            "organization_id": str(organization_id),
            "at": at.isoformat(),
            "max_age_days": max_age_days,
            "scenario_ids": scenario_ids,
            "scenario": index,
            "offset": offset,
            "seen": sorted(seen),
            "states": {asset_id: sorted(read) for asset_id, read in states.items()},
            "syncs": dict(syncs),
            "covered": sorted(covered_ids),
            "counts": dict(counts),
            "by_state": dict(by_state),
            "resumed": resumed,
        }

    # A path an administrator took the pass off (#1445) records nothing from it.
    excluded = await signal_sources.excluded_sources(db, organization_id)
    if covered is None:
        covered = await inventory_cover(db, organization_id, several_tenants=bool(reader.tenant_name))
    opened = counts.get("cases_opened", 0)
    pending = pending_events.PendingEvents()
    batch = 0
    # The deadline is checked only once this call handled a gap or a whole scenario: every call moves the cursor.
    progressed = False
    for index in range(first_scenario, len(scenarios)):
        if not scenario_ids[index]:
            continue
        offset_from = first_offset if index == first_scenario else 0
        if progressed and offset_from == 0 and _past(deadline):
            return _cut(counts, by_state, pending, resumed, _cursor(index, 0))
        health = await reader.evidence_health(scenario_ids[index], max_age_days)
        for asset_id, read in asset_states(health).items():
            states.setdefault(asset_id, set()).update(read)
        syncs.update(emptied_syncs(health))
        gaps = gaps_of(scenarios[index], health, tenant=reader.tenant, tenant_name=reader.tenant_name)
        await evidence_gap_signals.free_resolved(
            db,
            organization_id=organization_id,
            evidence_dates={gap.dedupe_key: str(gap.evidence.get("last_evidence_at") or "") for gap in gaps},
            now=at,
        )
        for offset in range(offset_from, len(gaps)):
            if progressed and _past(deadline):
                return _cut(counts, by_state, pending, resumed, _cursor(index, offset))
            progressed = True
            gap = gaps[offset]
            mark = _mark(gap.dedupe_key)
            if mark in seen:
                continue
            seen.add(mark)
            if signal_sources.is_excluded(excluded, gap.trigger_path, evidence_pass.PROVIDER, "pass"):
                counts["excluded"] = counts.get("excluded", 0) + 1
                continue
            if _covered_gap(gap, covered):
                # #5587: another inventory source holds what OpenCRQ's record lacks: no blind spot.
                counts["covered"] = counts.get("covered", 0) + 1
                covered_ids.update(str(i) for i in gap.evidence.get("opencrq_asset_ids") or ())
                continue
            signal, created = await signal_record.record_signal(
                db,
                organization_id=organization_id,
                signal=ctem_signals.SignalInput(
                    trigger_path=gap.trigger_path,
                    source_provider=evidence_pass.PROVIDER,
                    subject_kind="asset",
                    subject_ref=gap.subject_ref,
                    lens="inside",
                    subject_label=gap.subject_label,
                    observed_at=at,
                    evidence={
                        **gap.evidence,
                        "reason": gap.reason,
                        **_asset_link(reader, gap),
                        # #2436: the source that recorded it, counted apart on the signal sources view.
                        ctem_signals.SOURCE_KEY_EVIDENCE: f"{evidence_pass.PROVIDER}:pass",
                    },
                    dedupe_key=gap.dedupe_key,
                ),
                recorded_via="listener",
                recorded_by=ctem_signals.SYSTEM_ACTOR,
                now=at,
            )
            counts["recorded"] += 1
            by_state[gap.state] = by_state.get(gap.state, 0) + 1
            if created:
                counts["new"] += 1
                counts[gap.event] = counts.get(gap.event, 0) + 1
                if opened >= max_cases:
                    # #5587: past the pass's case budget the signal stays new; the paced recheck gates it.
                    counts["deferred"] = counts.get("deferred", 0) + 1
                    events = None
                else:
                    events = await signal_admission.evaluate_after_record(db, signal, created=created)
                if events:
                    opened += sum(1 for item in events.items if item[0] == case_topics.CASE_OPENED)
                    counts["cases_opened"] = opened
                    pending.items.extend(events.items)
                    pending.verticals |= events.verticals
                    pending.frames.extend(events.frames)
            # Hand the loop back between signals: a pass of hundreds of gaps never holds it in one go.
            await asyncio.sleep(0)
            # #4056: a batch counts every recorded gap, created or refreshed, so a cut pass keeps its progress.
            batch += 1
            if checkpoint is not None and batch >= COMMIT_BATCH:
                await checkpoint(pending)
                pending, batch = pending_events.PendingEvents(), 0
                if keep_cursor is not None:
                    await keep_cursor(_cursor(index, offset + 1))
        progressed = True
    measured, never_measured = measured_assets(states)
    # #3202: an asset measured for the first time leaves its first-measurement case; the last one resolves it.
    first = await member_close.close_first_measured(
        db,
        organization_id=organization_id,
        measured_asset_ids=measured - never_measured,
        provider=evidence_pass.PROVIDER,
        events=pending,
        now=at,
    )
    if first:
        counts["first_measured"] = first
    # #5587: a device the inventory now covers leaves its coverage case; the last one resolves it.
    covered_closed = await member_close.close_covered(
        db,
        organization_id=organization_id,
        covered_asset_ids=covered_ids,
        provider=evidence_pass.PROVIDER,
        events=pending,
        now=at,
    )
    if covered_closed:
        counts["covered_closed"] = covered_closed
    # #6497: a device whose version OpenCRQ now reads itself (XTM One's push, a connector) leaves the case too.
    read_closed = await member_close.close_covered(
        db,
        organization_id=organization_id,
        covered_asset_ids={a for a, read in states.items() if "current" in read and "version_unknown" not in read}
        - covered_ids,
        provider=evidence_pass.PROVIDER,
        reason=case_events.VERSION_READ_BY_SOURCE,
        events=pending,
        now=at,
    )
    if read_closed:
        counts["version_read_closed"] = read_closed
    # #6497: one open member per device, and the title counts the devices, on the cases already open too.
    replaced = await coverage_cases.settle_coverage_members(
        db, organization_id=organization_id, provider=evidence_pass.PROVIDER, events=pending, now=at
    )
    if replaced:
        counts["replaced"] = replaced
    # #7326: the gaps this whole pass read as ended free their key, a gap the inventory covers included.
    ended = await evidence_gap_signals.end_gaps(
        db,
        organization_id=organization_id,
        provider=evidence_pass.PROVIDER,
        tenant=reader.tenant,
        states={a: read - set(INVENTORY_FIELDS) if a in covered_ids else read for a, read in states.items()},
        syncs=syncs,
        now=at,
    )
    if ended:
        counts["ended"] = ended
    return {"counts": counts, "by_state": by_state, "pending": pending, "complete": True, "resumed": resumed}


def _cut(
    counts: dict[str, int], by_state: dict[str, int], pending: Any, resumed: int, cursor: dict[str, Any]
) -> dict[str, Any]:
    """#4056: the answer of a pass stopped at its deadline: what it reached and where the next one goes on."""
    return {
        "counts": counts,
        "by_state": by_state,
        "pending": pending,
        "complete": False,
        "resumed": resumed,
        "cursor": cursor,
    }


def asset_states(health: dict[str, Any]) -> dict[str, set[str]]:
    """The states one evidence health answer reads each supporting asset in, by id (pure).

    Only ids are read, never a name, so a marked row closes a member without being named.
    """
    states: dict[str, set[str]] = {}
    for asset in health.get("assets") or ():
        if isinstance(asset, dict) and asset.get("supportingAssetId") and asset.get("state"):
            states.setdefault(str(asset["supportingAssetId"]), set()).add(str(asset["state"]))
    return states


def emptied_syncs(health: dict[str, Any]) -> dict[str, bool]:
    """Whether each connector sync of one evidence health answer reads emptied (pure)."""
    return {str(s.get("kind") or "")[:100]: bool(s.get("emptied")) for s in health.get("sources") or ()}


def measured_assets(states: Mapping[str, set[str]]) -> tuple[set[str], set[str]]:
    """``(measured, never measured)``: the asset ids by the *states* they were read in (pure, #3202).

    Measured: a state other than ``never_measured`` (OpenCRQ booked a measurement, current or not).
    """
    never = {asset_id for asset_id, read in states.items() if "never_measured" in read}
    return {asset_id for asset_id, read in states.items() if read - {"never_measured"}}, never


# ── the OpenCRQ reader ──────────────────────────────────────────────────


class OpenCrqEvidenceReader:
    """The evidence health of each risk scenario of one tenant, read through OpenCRQ's tRPC API."""

    def __init__(self, base_url: str, headers: dict[str, str], tenant: str, tenant_name: str = ""):
        self._base_url = base_url
        self._headers = headers
        self.tenant = tenant
        self.tenant_name = tenant_name

    @staticmethod
    def _answered(answer: tuple[Any, str | None]) -> Any:
        data, err = answer
        if err:
            raise _read_error(err)
        return data

    async def scenarios(self) -> list[dict[str, Any]]:
        from app.integrations.providers.opencrq import risk_scenarios

        data = self._answered(await risk_scenarios.overview(self._base_url, self._headers, self.tenant))
        return [s for s in data or [] if isinstance(s, dict)]

    async def evidence_health(self, scenario_id: str, max_age_days: int) -> dict[str, Any]:
        from app.integrations.providers.opencrq import risk_scenarios

        data = self._answered(
            await risk_scenarios.evidence_health(
                self._base_url,
                self._headers,
                self.tenant,
                scenario_id,
                max_age_days=max_age_days,
                limit=ASSETS_PER_SCENARIO,
            )
        )
        return data if isinstance(data, dict) else {}

    def asset_link(self, asset_id: str) -> str | None:
        """The supporting asset's overview page in OpenCRQ, or None when an id is not a plain path segment."""
        from app.integrations.providers.opencrq._common import _plain_segments

        if not self._base_url or not _plain_segments(self.tenant, asset_id):
            return None
        return f"{self._base_url.rstrip('/')}/{self.tenant}/assets/{asset_id}/overview"


def _read_error(err: str) -> EvidenceReadError:
    from app.integrations.providers.opencrq import risk_scenarios

    reason = err.removeprefix("Error: ").splitlines()[0][:300]
    return EvidenceReadError(reason, unanswered=risk_scenarios.unanswered(err))


async def readers_for(db: AsyncSession, profile: Any) -> Sequence[EvidenceReader] | str:
    """One reader per tenant of the declared OpenCRQ integration, or the reason there is none.

    #7326: every tenant the account can read, in the order of their ids; each names its tenant only when
    there are several (two of one name by their id). Raises :class:`EvidenceReadError` when OpenCRQ gives
    no tenant.

    The pass reads as ``evidence_health.run_as_user_id`` when an administrator
    picked one (#2739): that user's OpenCRQ connection, markings and rights,
    checked first by ``module_run_as.integration_refusal``; a user who cannot
    use the integration is the reason, never another user picked instead.
    Unset, the credential is the integration owner's, as before.
    """
    from app.integrations.providers.opencrq import risk_scenarios
    from app.integrations.providers.opencrq._common import _headers
    from app.models.integration import Integration
    from app.services.integration_tools import _get_token

    settings = getattr(profile, "evidence_health", None)
    integration_id = (getattr(settings, "integration", "") or "").strip()
    if not integration_id:
        return "no OpenCRQ integration is declared for the evidence health pass"
    try:
        integration = await db.get(Integration, uuid.UUID(integration_id))
    except ValueError:
        return f"the evidence health integration {integration_id!r} is not an integration id"
    if integration is None:
        return "the declared evidence health integration no longer exists"
    if integration.provider != evidence_pass.PROVIDER:
        return f"{integration.provider} is not an OpenCRQ integration"
    run_as = (getattr(settings, "run_as_user_id", None) or "").strip()
    if run_as:
        refusal = await evidence_pass.run_as_refusal(db, settings, str(integration.id))
        if refusal:
            return refusal
        acting = run_as
    else:
        acting = str(integration.user_id) if integration.user_id else ""
    token = await _get_token(db, integration_id, evidence_pass.PROVIDER, user_id=acting or None, integ=integration)
    base_url, sep, api_token = str(token or "").partition("||")
    base_url = base_url.strip().rstrip("/")
    if not sep or not base_url or not api_token.strip():
        return "no OpenCRQ credential could be resolved for the evidence health integration"
    headers = _headers(api_token.strip())
    tenants, err = await risk_scenarios.tenants(base_url, headers)
    if err:
        raise _read_error(err)
    names = Counter(t["name"][:TENANT_NAME_MAX] for t in tenants)

    def _name(tenant: dict[str, str]) -> str:
        name = tenant["name"][:TENANT_NAME_MAX]
        return "" if len(tenants) == 1 else name if names[name] == 1 else tenant["id"]

    return [OpenCrqEvidenceReader(base_url, headers, t["id"], _name(t)) for t in sorted(tenants, key=lambda t: t["id"])]


# ── the schedule ────────────────────────────────────────────────────────


_CADENCE_SLOT_KEY = "ctem:evidence-health:pass"
#: The last pass's outcome, kept for the reads (``last_outcome``), as the inventory evaluation keeps its own.
_LAST_KEY = evidence_pass.LAST_KEY
_LAST_SECONDS = 30 * 24 * 3600
#: #4056: where a pass cut by its deadline stops, per OpenCRQ tenant (#7326): scenario index, gap offset, gaps
#: handled, counts so far; ``done`` for a tenant the cut pass had read whole.
_CURSOR_KEY = "ctem:evidence-health:cursor"
#: A cursor older than this is dropped (the pass starts again from the first scenario).
_CURSOR_SECONDS = 2 * 24 * 3600


async def _load_cursors() -> dict[str, dict[str, Any]]:
    """The cursor each tenant of a pass cut by its deadline kept, by tenant; empty when there is none."""
    try:
        import json

        from app.core.redis import redis_client

        raw = await (await redis_client()).get(_CURSOR_KEY)
        value = json.loads(raw)["tenants"] if raw else {}
    except Exception:  # no Redis or an unreadable cursor: the pass starts from the first scenario
        return {}
    return {str(k): v for k, v in value.items() if isinstance(v, dict)} if isinstance(value, dict) else {}


async def _save_cursors(cursors: dict[str, dict[str, Any]]) -> None:
    try:
        import json

        from app.core.redis import redis_client

        await (await redis_client()).set(_CURSOR_KEY, json.dumps({"tenants": cursors}), ex=_CURSOR_SECONDS)
    except Exception:
        logger.debug("CTEM evidence health cursor not kept: Redis unavailable")


async def _clear_cursor() -> None:
    try:
        from app.core.redis import redis_client

        await (await redis_client()).delete(_CURSOR_KEY)
    except Exception:
        logger.debug("CTEM evidence health cursor not cleared: Redis unavailable")


async def _keep(outcome: dict[str, Any]) -> None:
    try:
        import json

        from app.core.redis import redis_client

        client = await redis_client()
        await client.set(_LAST_KEY, json.dumps(outcome, default=str), ex=_LAST_SECONDS)
    except Exception:  # no Redis: the read says the pass has no kept outcome
        logger.debug("CTEM evidence health outcome not kept: Redis unavailable")


async def last_outcome() -> dict[str, Any] | None:
    """The last pass's outcome (:func:`~app.services.ctem.signals.evidence_pass.last_outcome`)."""
    return await evidence_pass.last_outcome()


async def pass_due(cadence_hours: int) -> bool:
    """Take the pass slot for this cadence window; True when this tick runs it (or Redis is unavailable)."""
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        return bool(await client.set(_CADENCE_SLOT_KEY, "1", nx=True, ex=max(1, cadence_hours) * 3600))
    except Exception:  # no Redis: the pass runs; it is idempotent (signals dedupe on their key)
        return True


async def release_pass_slot() -> None:
    """Give the slot back after a pass that did not complete, so the next tick retries it."""
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        await client.delete(_CADENCE_SLOT_KEY)
    except Exception:  # no Redis: there is no slot to give back
        logger.debug("CTEM evidence health pass slot not released: Redis unavailable")


async def delay_pass_slot(seconds: int) -> None:
    """Hold the slot for *seconds* instead of the cadence: a pass OpenCRQ did not answer is tried again then."""
    try:
        from app.core.redis import redis_client

        await (await redis_client()).set(_CADENCE_SLOT_KEY, "1", ex=seconds)
    except Exception:  # no Redis: there is no slot to hold
        logger.debug("CTEM evidence health pass slot not delayed: Redis unavailable")


async def free_slot_on_change(settings: Any) -> None:
    """#7326: a pass that could not read OpenCRQ runs again at once when its integration or run-as user changed."""
    outcome = await last_outcome()
    if outcome is None or not outcome.get("unread"):
        return
    if outcome.get("read_with") != evidence_pass.read_with(settings, settings.integration):
        await release_pass_slot()


def _done(cursor: dict[str, Any] | None, organization_id: uuid.UUID, settings: Any) -> bool:
    """Whether the cut pass *cursor* belongs to had read its tenant whole, on the same inputs and lately enough."""
    if not cursor or cursor.get("done") is not True or cursor.get("organization_id") != str(organization_id):
        return False
    try:
        read_at = datetime.fromisoformat(str(cursor["at"]))
    except (KeyError, ValueError):
        return False
    lately = datetime.now(UTC) - read_at < timedelta(hours=settings.cadence_hours)
    return lately and cursor.get("max_age_days") == settings.max_age_days


def _summed(rows: Sequence[Mapping[str, int]]) -> dict[str, int]:
    out: dict[str, int] = {}
    for row in rows:
        for key, value in row.items():
            out[key] = out.get(key, 0) + int(value)
    return out


async def run_due_pass(
    db: AsyncSession, organization_id: uuid.UUID, profile: Any, settings: Any, *, deadline: float | None = None
) -> dict[str, Any]:
    """The pass once its slot is taken: read, record, commit, keep the outcome (``evidence_health_pass.scheduled_pass``).

    #4056: a pass stopped at its *deadline*, or cancelled past its budget (``asyncio.CancelledError`` is a
    ``BaseException``), gives the cadence slot back, so the next tick goes on from the kept cursors (every
    committed batch moves them) instead of redoing every gap or waiting a whole cadence. Without a deadline
    (the purge resync, ``run_ctem_pass``) the pass starts from the first scenario.

    #7326: each tenant is read apart, and one that cannot be read never stops the others. What was not read is
    the outcome's ``unread``, which the source shows. A refusal waits for the cadence: asking again every minute
    changes nothing; a read OpenCRQ did not answer waits :data:`UNANSWERED_RETRY_SECONDS`.
    """
    read_with = evidence_pass.read_with(settings, settings.integration)
    wait: int | None = 0  # what the slot does at the end: 0 is given back, None is kept for the cadence
    try:
        try:
            readers = await readers_for(db, profile)
        except EvidenceReadError as exc:
            readers, retry = str(exc), exc.unanswered
        else:
            retry = False
        if isinstance(readers, str):
            logger.info("CTEM evidence health pass skipped: %s", readers)
            await _keep(_skipped(readers, read_with))
            wait = UNANSWERED_RETRY_SECONDS if retry else None
            return {"skipped": readers}
        if await evidence_gap_signals.fold_copies(
            db,
            organization_id=organization_id,
            provider=evidence_pass.PROVIDER,
            sole_tenant=readers[0].tenant if len(readers) == 1 else "",
            now=datetime.now(UTC),
        ):
            await db.commit()

        async def _checkpoint(pending: Any) -> None:
            # A batch is committed and its case events raised at once (see run_pass).
            await db.commit()
            await case_publish.publish_pending(pending)

        cursors = await _load_cursors() if deadline is not None else {}
        results: list[dict[str, Any]] = []
        failures: list[EvidenceReadError] = []
        completed = True
        for reader in readers:
            cursor = cursors.get(reader.tenant)
            if cursor is not None and _done(cursor, organization_id, settings):
                results.append(cursor)
                continue

            async def _keep_cursor(at: dict[str, Any], tenant: str = reader.tenant) -> None:
                cursors[tenant] = at
                await _save_cursors(cursors)

            try:
                result = await run_pass(
                    db,
                    organization_id=organization_id,
                    reader=reader,
                    max_age_days=settings.max_age_days,
                    checkpoint=_checkpoint,
                    deadline=deadline,
                    resume=cursor,
                    keep_cursor=_keep_cursor if deadline is not None else None,
                    max_cases=max(0, MAX_CASES_PER_PASS - sum(r["counts"].get("cases_opened", 0) for r in results)),
                )
            except EvidenceReadError as exc:
                await db.rollback()
                logger.warning("CTEM evidence health pass: OpenCRQ read failed: %s", exc)
                failures.append(exc)
                continue
            await db.commit()
            await case_publish.publish_pending(result["pending"])
            results.append(result)
            completed = bool(result.get("complete", True))
            if not completed:
                # #4056: stopped at the deadline: the cursor stays for the next tick.
                await _keep_cursor(result["cursor"])
                break
            cursors[reader.tenant] = {
                "done": True,
                "organization_id": str(organization_id),
                "max_age_days": settings.max_age_days,
                "at": datetime.now(UTC).isoformat(),
                "counts": result["counts"],
                "by_state": result.get("by_state") or {},
                "resumed": result.get("resumed", 0),
            }
        unanswered = [f for f in failures if f.unanswered]
        if completed:
            wait = UNANSWERED_RETRY_SECONDS if unanswered else None
        reason = ""
        if failures:
            reason = str((unanswered or failures)[0])
            if len(readers) > 1:
                # The count, never the names: every reader of the source sees this line.
                reason = f"{len(failures)} of {len(readers)} OpenCRQ tenants not read: {reason}"
        if not results:
            await _keep(_skipped(reason, read_with))
            return {"skipped": reason}
        counts: dict[str, Any] = _summed([r["counts"] for r in results])
        if len(readers) > 1:
            counts["tenants"] = len(results)
        resumed = sum(int(r.get("resumed", 0)) for r in results)
        # A cut pass says what was reached so far (``complete: false``, the counts of the cut passes summed).
        await _keep(
            {
                "at": datetime.now(UTC).isoformat(),
                **counts,
                "by_state": _summed([r.get("by_state") or {} for r in results]),
                "complete": completed,
                "resumed": resumed,
                **({"unread": reason, "read_with": read_with} if reason else {}),
            }
        )
        if not completed:
            return {**counts, "complete": False, "resumed": resumed, "deferred": True}
        if unanswered and deadline is not None:
            # The tenants read whole are not read again while the others are asked again.
            await _save_cursors(cursors)
        else:
            await _clear_cursor()
        return {**counts, "unread": reason} if reason else counts
    finally:
        # Only a pass that reached its end holds the slot: a cut, failed or cancelled one goes on next tick.
        if wait == 0:
            await release_pass_slot()
        elif wait is not None:
            await delay_pass_slot(min(wait, max(1, settings.cadence_hours) * 3600))


def _skipped(reason: str, read_with: dict[str, str]) -> dict[str, Any]:
    """The kept outcome of a pass that read nothing, with why and what it reads with."""
    return {
        "at": datetime.now(UTC).isoformat(),
        "recorded": 0,
        "skipped": reason,
        "unread": reason,
        "read_with": read_with,
    }
