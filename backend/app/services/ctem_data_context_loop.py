# SPDX-License-Identifier: Apache-2.0

"""The data context of a post-quantum case (#3879): suggest, confirm, then write to OpenCRQ.

Two steps, never one:

1. :func:`suggest` reads the data-security platforms visible to the caller (Microsoft
   Purview today, any ``DataContextProvider``), maps their labelled data stores to the
   asset groups of the case's assets and records one ``data_context`` event with the
   suggestion per group and its evidence (``to`` ``suggested``). Nothing leaves XTM One.
2. :func:`confirm` takes the owner's values per group (the suggestion, or what the
   owner typed) and only then writes ``sensitivityLifetimeYears`` /
   ``decryptionHorizonYears`` on the case's OpenCRQ harvest-now-decrypt-later scenario
   (``riskScenarios.updateRiskScenario``, OpenCRQ #500), records the event (``to``
   ``confirmed``), re-prices the scenario (a simulation it waits for, bounded) and
   records the expected loss of that run as a ``risk`` record, which orders the
   post-quantum cases (``ctem_cases_view``).

No data-security platform connected: :func:`suggest` answers ``no_provider`` and
records nothing; the case and its manual inputs stay as they are.

The platform reads step 1 itself (#5473): :func:`sweep`, a step of the case sweep
(``ctem_case_loop.sweep``), suggests for the open cryptography migration cases a person
owns, as that person (the data-security sources visible to them), and reads them again
once :data:`REFRESH_SECONDS` have passed; a confirmed case is never read again. Step 2
stays the owner's alone.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent
from app.services import ctem_cases as rules
from app.services import ctem_data_context as dc
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

#: The event kind of the data context of a case.
EVENT_KIND = "data_context"
#: The remediation kind the data context applies to.
APPLIES_TO = "migrate_cryptography"


def applies(case: CtemCase) -> bool:
    """Whether the case prices harvest now, decrypt later: a cryptography migration."""
    return case.remediation_kind == APPLIES_TO


# ── Providers ─────────────────────────────────────────────────────────


async def providers_for(db: AsyncSession, user_id: str) -> list[dc.DataContextProvider]:
    """The data-context providers the caller may read: each Purview integration visible to them."""
    from app.api.v1.helpers import integration_visible_filter
    from app.integrations.providers.purview import PurviewClient
    from app.integrations.providers.purview.data_context import \
        PurviewDataContext
    from app.models.integration import Integration
    from app.services.integration_tools import (_get_extra_config_value,
                                                _get_token,
                                                _make_azure_delegated_token_fn)

    rows = (
        (
            await db.execute(
                select(Integration)
                .where(Integration.provider == "purview", await integration_visible_filter(db, user_id))
                .order_by(Integration.created_at)
                .limit(3)
            )
        )
        .scalars()
        .all()
    )
    out: list[dc.DataContextProvider] = []
    for integration in rows:
        integration_id = str(integration.id)
        token = await _get_token(db, integration_id, "purview", user_id=user_id)
        if not token:
            continue
        acquirer = _make_azure_delegated_token_fn(integration_id) if integration.auth_type == "oauth" else None
        account = await _get_extra_config_value(db, integration_id, "account_name")
        out.append(PurviewDataContext(PurviewClient(token, token_acquirer=acquirer, account_name=account)))
    return out


# ── Inventory ─────────────────────────────────────────────────────────


async def inventory_for(db: AsyncSession, organization_id: uuid.UUID) -> list[dc.InventoryAsset]:
    """The organization's inventory records with their groups and identifiers, as matching reads them."""
    from app.models.organization_asset_record import (
        OrganizationAssetGroupMember, OrganizationAssetIdentifier,
        OrganizationAssetRecord)

    records = (
        await db.execute(
            select(OrganizationAssetRecord.id, OrganizationAssetRecord.name).where(
                OrganizationAssetRecord.organization_id == organization_id
            )
        )
    ).all()
    if not records:
        return []
    groups: dict[uuid.UUID, list[str]] = {}
    for record_id, group_id in (
        await db.execute(
            select(OrganizationAssetGroupMember.record_id, OrganizationAssetGroupMember.group_id).where(
                OrganizationAssetGroupMember.record_id.in_([r[0] for r in records])
            )
        )
    ).all():
        groups.setdefault(record_id, []).append(str(group_id))
    identifiers: dict[uuid.UUID, dict[str, list[str]]] = {}
    for record_id, kind, value in (
        await db.execute(
            select(
                OrganizationAssetIdentifier.record_id,
                OrganizationAssetIdentifier.kind,
                OrganizationAssetIdentifier.value,
            ).where(OrganizationAssetIdentifier.organization_id == organization_id)
        )
    ).all():
        identifiers.setdefault(record_id, {}).setdefault(kind, []).append(value)
    return [
        dc.InventoryAsset(
            id=str(rid),
            name=name or "",
            group_ids=tuple(groups.get(rid, ())),
            identifiers=identifiers.get(rid, {}),
        )
        for rid, name in records
        if groups.get(rid)
    ]


async def group_names(db: AsyncSession, group_ids: Sequence[str]) -> dict[str, str]:
    """The names of the asset groups *group_ids*."""
    from app.models.organization_asset_record import OrganizationAssetGroup

    ids = [uuid.UUID(g) for g in group_ids if g]
    if not ids:
        return {}
    rows = (
        await db.execute(
            select(OrganizationAssetGroup.id, OrganizationAssetGroup.name).where(OrganizationAssetGroup.id.in_(ids))
        )
    ).all()
    return {str(i): n for i, n in rows}


# ── Suggest ───────────────────────────────────────────────────────────


def merge_reads(reads: Sequence[dc.DataContextRead]) -> dc.DataContextRead:
    """One read of several providers: stores and labels together, the errors joined."""
    merged = dc.DataContextRead(provider="+".join(r.provider for r in reads) or "none")
    errors = []
    for read in reads:
        merged.stores.extend(read.stores)
        merged.labels.update(read.labels)
        if read.error:
            errors.append(f"{read.provider}: {read.error}")
    merged.error = "; ".join(errors) or None
    return merged


def _event(case: CtemCase, actor: str, stage: str, record: dict[str, Any], now: datetime) -> CtemCaseEvent:
    return CtemCaseEvent(
        case_id=case.id,
        actor=actor,
        kind=EVENT_KIND,
        at=now,
        from_value=str(record.get("provider") or "")[:300] or None,
        to_value=stage,
        evidence=json.dumps(record, sort_keys=True, default=str),
    )


async def suggest(
    db: AsyncSession,
    case: CtemCase,
    *,
    user_id: str,
    actor: str,
    providers: Sequence[dc.DataContextProvider] | None = None,
    assets: Sequence[dc.InventoryAsset] | None = None,
    defaults: dict[int, float] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Read the data context of *case* and record it as a suggestion; the caller commits.

    Answers ``{status: suggested | no_provider | not_applicable | nothing_mapped | error, ...}``.
    ``no_provider`` and ``not_applicable`` record nothing.
    """
    if not applies(case):
        return {"status": "not_applicable", "reason": f"only a {APPLIES_TO} case prices harvest now, decrypt later"}
    found = list(providers) if providers is not None else await providers_for(db, user_id)
    if not found:
        return {"status": "no_provider", "reason": "no data-security source is connected"}
    reads = [await p.read() for p in found]
    read = merge_reads(reads)
    if read.error and not read.stores and not read.labels:
        return {"status": "error", "reason": read.error}
    inventory = list(assets) if assets is not None else await inventory_for(db, case.organization_id)
    table = defaults if defaults is not None else dc.lifetime_defaults()
    suggestion = dc.suggest_for_groups(read, inventory, defaults=table)
    names = await group_names(db, list(suggestion["groups"]))
    for gid, entry in suggestion["groups"].items():
        entry["group_name"] = names.get(gid, gid)
    record = {**suggestion, "warning": read.error, "read_at": (now or datetime.now(UTC)).isoformat()}
    status = "suggested" if suggestion["groups"] else "nothing_mapped"
    db.add(_event(case, actor, status, record, now or datetime.now(UTC)))
    return {"status": status, **record}


# ── Confirm ───────────────────────────────────────────────────────────


def latest(events: Sequence[CtemCaseEvent], stage: str | None = None) -> dict[str, Any] | None:
    """The newest ``data_context`` record of the case (of *stage* when given), with its time."""
    rows = sorted(
        (e for e in events if e.kind == EVENT_KIND and e.evidence and (stage is None or e.to_value == stage)),
        key=lambda e: e.at,
    )
    for row in reversed(rows):
        try:
            record = json.loads(row.evidence or "{}")
        except ValueError:
            continue
        if isinstance(record, dict):
            return {**record, "stage": row.to_value, "at": row.at.isoformat() if row.at else None}
    return None


def _years(value: Any, name: str) -> float:
    try:
        years = float(value)
    except (TypeError, ValueError) as exc:
        raise rules.CaseRuleError(f"{name} must be a number of years") from exc
    if not 0 <= years <= dc.MAX_YEARS:
        raise rules.CaseRuleError(f"{name} must be between 0 and {dc.MAX_YEARS} years")
    return years


def validate_confirmation(groups: Any) -> list[dict[str, Any]]:
    """The owner's values per group, checked: ``[{group_id, sensitivity_lifetime_years, decryption_horizon_years, classification}]``."""
    if not isinstance(groups, list) or not groups:
        raise rules.CaseRuleError("groups must list at least one asset group with its confirmed values")
    out: list[dict[str, Any]] = []
    for item in groups[:50]:
        if not isinstance(item, dict) or not str(item.get("group_id") or "").strip():
            raise rules.CaseRuleError("each confirmed group needs group_id")
        out.append(
            {
                "group_id": str(item["group_id"]).strip(),
                "sensitivity_lifetime_years": _years(
                    item.get("sensitivity_lifetime_years"), "sensitivity_lifetime_years"
                ),
                "decryption_horizon_years": _years(
                    item.get("decryption_horizon_years", dc.DEFAULT_DECRYPTION_HORIZON_YEARS),
                    "decryption_horizon_years",
                ),
                "classification": str(item.get("classification") or "").strip()[:200] or None,
            }
        )
    return out


def scenario_inputs(confirmed: Sequence[dict[str, Any]]) -> dict[str, float]:
    """The OpenCRQ scenario inputs of the confirmed groups: the longest lifetime, the shortest horizon.

    One scenario prices the case; the data that stays sensitive longest against the earliest
    decryption is the exposure harvest now, decrypt later measures.
    """
    return {
        "sensitivity_lifetime_years": max(g["sensitivity_lifetime_years"] for g in confirmed),
        "decryption_horizon_years": min(g["decryption_horizon_years"] for g in confirmed),
    }


#: How long :func:`confirm` waits for the OpenCRQ simulation it starts, and how often it looks.
PRICE_WAIT_SECONDS = 60.0
PRICE_POLL_SECONDS = 2.0
#: OpenCRQ job statuses after which the job will not change any more.
_JOB_DONE = frozenset({"succeeded", "failed", "cancelled", "canceled", "dead"})


async def _opencrq_write(
    db: AsyncSession, user_id: str, scenario_id: str, inputs: dict[str, float], tenant_id: str = ""
) -> tuple[dict[str, Any] | None, str | None]:
    """Write the inputs on the OpenCRQ scenario, re-price it and answer the run of that pricing.

    ``riskScenarios.getRiskScenario`` carries no run, and the scenario's latest run predates
    the write; so the scenario is simulated at once (``crqIndicators.enqueueSimulation``),
    the job is followed (``jobs.getJob``) for at most :data:`PRICE_WAIT_SECONDS`, and the
    run read back (``crqIndicators.getLatestRun``) counts only when it is that job's run.
    The write landed whatever follows: a simulation that fails, is slow or answers another
    run leaves the case unpriced (``{}``), never priced on the old figure.
    """
    from app.integrations.providers.opencrq._common import (_resolve_tenant,
                                                            _trpc)
    from app.services.inventory.opencrq_primary_assets import \
        _opencrq_connection

    connection = await _opencrq_connection(db, user_id)
    if isinstance(connection, str):
        return None, connection
    base_url, headers = connection
    tenant, err = await _resolve_tenant(base_url, headers, tenant_id)
    if err:
        return None, str(err)
    _, err = await _trpc(
        base_url,
        headers,
        "riskScenarios.updateRiskScenario",
        "update risk scenario",
        input={
            "id": scenario_id,
            "sensitivityLifetimeYears": inputs["sensitivity_lifetime_years"],
            "decryptionHorizonYears": inputs["decryption_horizon_years"],
        },
        mutation=True,
        tenant_id=tenant or "",
    )
    if err:
        return None, str(err)
    enqueued, err = await _trpc(
        base_url,
        headers,
        "crqIndicators.enqueueSimulation",
        "enqueue CRQ simulation",
        input={"riskScenarioId": scenario_id},
        mutation=True,
        tenant_id=tenant or "",
    )
    job_id = (enqueued or {}).get("jobId") if isinstance(enqueued, dict) and not err else None
    if not job_id:
        return {}, None
    waited = 0.0
    while True:
        job, err = await _trpc(
            base_url, headers, "jobs.getJob", "get job", input={"id": job_id}, tenant_id=tenant or ""
        )
        status = (job or {}).get("status") if isinstance(job, dict) and not err else None
        if status in _JOB_DONE or waited >= PRICE_WAIT_SECONDS:
            break
        await asyncio.sleep(PRICE_POLL_SECONDS)
        waited += PRICE_POLL_SECONDS
    if status != "succeeded":
        return {}, None
    run, err = await _trpc(
        base_url,
        headers,
        "crqIndicators.getLatestRun",
        "get latest CRQ run",
        input={"riskScenarioId": scenario_id},
        tenant_id=tenant or "",
    )
    if err or not isinstance(run, dict) or run.get("jobId") != job_id:
        return {}, None
    return run, None


def expected_loss(run: dict[str, Any]) -> float | None:
    """The ALE mean of the OpenCRQ run that priced the confirmed inputs (``aleMean``), when there is one."""
    value = run.get("aleMean")
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


async def _currency(db: AsyncSession, organization_id: uuid.UUID) -> str:
    """The organization profile's currency, the one OpenCRQ figures are read in (empty: none named)."""
    from app.services.organization import profile as org_context

    row = await org_context.current_version(db, organization_id)
    return (org_context.parse_profile(org_context.profile_json(row)).currency or "").upper()


async def confirm(
    db: AsyncSession,
    case: CtemCase,
    groups: Any,
    *,
    user_id: str,
    actor: str,
    scenario_id: str = "",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Record the owner's confirmation and write it to the case's OpenCRQ scenario; the caller commits.

    The scenario is *scenario_id*, else the case's single linked risk scenario. A write that
    fails records nothing and answers the reason: no half-confirmed case.
    """
    if not applies(case):
        raise rules.CaseRuleError(f"only a {APPLIES_TO} case takes a data context")
    confirmed = validate_confirmation(groups)
    scenario = scenario_id.strip() or (case.risk_scenario_ids[0] if len(case.risk_scenario_ids or []) == 1 else "")
    if not scenario:
        raise rules.CaseRuleError(
            "name the OpenCRQ harvest now, decrypt later scenario (scenario_id): the case links none or several"
        )
    inputs = scenario_inputs(confirmed)
    read_back, err = await _opencrq_write(db, user_id, scenario, inputs)
    if err:
        return {"status": "error", "reason": err}
    stamp = now or datetime.now(UTC)
    record = {"provider": "owner", "scenario_id": scenario, "groups": confirmed, "inputs": inputs}
    db.add(_event(case, actor, "confirmed", record, stamp))
    loss = expected_loss(read_back or {})
    currency = await _currency(db, case.organization_id) if loss is not None else ""
    priced = None
    if loss is not None and len(currency) == 3:
        from app.services import ctem_case_loop as case_loop

        case_loop.record_risk(
            db,
            case,
            {
                "stage": "priced",
                "scenario_id": scenario,
                "currency": currency,
                "expected_loss_before": loss,
                "sources": {
                    "expected_loss_before": f"OpenCRQ scenario {scenario} after the data context ({stamp:%Y-%m-%d})"
                },
            },
            actor=actor,
            now=stamp,
        )
        priced = {"expected_loss": loss, "currency": currency}
        case.risk_expected_loss = loss
        case.risk_currency = currency
    return {"status": "confirmed", "scenario_id": scenario, "inputs": inputs, "groups": confirmed, "priced": priced}


# ── Sweep (#5473) ─────────────────────────────────────────────────────

#: How long a recorded read stands before the sweep reads the case again: a week, so a new
#: classification on a data store reaches an unconfirmed case within the week without one
#: history line per case per day.
REFRESH_SECONDS = 7 * 24 * 3600
#: Most cases one sweep reads; the oldest reads go first.
SWEEP_BATCH = 25
#: Most candidate cases one sweep looks at (cases whose owner reads no source are skipped).
SWEEP_CANDIDATES = 500


class _OnceProvider:
    """A provider read once per sweep: the cases of one owner share the same read."""

    def __init__(self, provider: dc.DataContextProvider) -> None:
        self.name = getattr(provider, "name", "provider")
        self._provider = provider
        self._read: dc.DataContextRead | None = None

    async def read(self, *, limit: int = 500) -> dc.DataContextRead:
        if self._read is None:
            self._read = await self._provider.read(limit=limit)
        return self._read


async def sweep(
    db: AsyncSession,
    *,
    vertical: str = "cyber",
    now: datetime | None = None,
    batch: int = SWEEP_BATCH,
    deadline: float | None = None,
) -> int:
    """Suggest the data context of the open cryptography migration cases nobody confirmed; the caller commits.

    A case is read as its owner (a person: a team-owned case waits for a person), when it was never
    read or its newest read is older than :data:`REFRESH_SECONDS`. Each owner's sources are listed
    and read once per sweep. An owner with no source records nothing, so the page shows nothing.
    Stops before the next case past *deadline* (a ``time.monotonic()`` value). Answers the reads
    recorded.
    """
    import logging
    import time
    from datetime import timedelta

    from sqlalchemy import exists, func, or_

    log = logging.getLogger(__name__)
    now = now or datetime.now(UTC)
    event = CtemCaseEvent
    last_read = (
        select(func.max(event.at)).where(event.case_id == CtemCase.id, event.kind == EVENT_KIND).scalar_subquery()
    )
    confirmed = exists().where(event.case_id == CtemCase.id, event.kind == EVENT_KIND, event.to_value == "confirmed")
    rows = (
        (
            await db.execute(
                select(CtemCase)
                .where(
                    CtemCase.remediation_kind == APPLIES_TO,
                    CtemCase.vertical == vertical,
                    CtemCase.state.in_(OPEN_STATES),
                    CtemCase.demo.is_(False),
                    CtemCase.owner_user_id.is_not(None),
                    ~confirmed,
                    or_(last_read.is_(None), last_read < now - timedelta(seconds=REFRESH_SECONDS)),
                )
                .order_by(last_read.asc().nulls_first(), CtemCase.created_at)
                .limit(SWEEP_CANDIDATES)
            )
        )
        .scalars()
        .all()
    )
    sources: dict[str, list[dc.DataContextProvider]] = {}
    recorded = 0
    for case in rows:
        if recorded >= batch or (deadline is not None and time.monotonic() >= deadline):
            break
        owner = str(case.owner_user_id)
        if owner not in sources:
            sources[owner] = [_OnceProvider(p) for p in await providers_for(db, owner)]
        if not sources[owner]:
            continue
        try:
            out = await suggest(db, case, user_id=owner, actor=rules.SYSTEM_ACTOR, providers=sources[owner], now=now)
        except Exception:
            log.exception("CTEM data context: the read of case %s failed, the next sweep reads it again", case.id)
            continue
        if out.get("status") in ("suggested", "nothing_mapped"):
            recorded += 1
    return recorded


def view_for(events: Sequence[CtemCaseEvent]) -> dict[str, Any] | None:
    """The data context the case view shows: the newest suggestion and the newest confirmation."""
    suggestion = latest(events, "suggested") or latest(events, "nothing_mapped")
    confirmation = latest(events, "confirmed")
    if suggestion is None and confirmation is None:
        return None
    return {"suggestion": suggestion, "confirmation": confirmation}
