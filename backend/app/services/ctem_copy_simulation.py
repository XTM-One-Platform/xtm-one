# SPDX-License-Identifier: Apache-2.0

"""#4377: a copy simulation of a case's validation scenario belongs to that case.

The OpenAEV detection desk analyses simulations that copy a case's validation scenario but
were not launched through the case's validation gate. Such a copy is not a validation of the
case (#3333: a copy counts as a result only once ``record_ctem_case_validation`` records it),
so before #4377 ``record_ctem_case_detection_gap`` found no case and the desk filed its own
case-less gap items, which no close of the case ever cancelled.

- :func:`scenario_owners` names the cases that ran an OpenAEV scenario: the ``scenario``
  events ``ctem_validation_scenario.record_scenario`` writes when a case's validation runs it.
- :func:`case_ids_for_copy` resolves the scenario of a simulation (one OpenAEV read) and
  answers its owners, so the tool attaches the gap to the case as a non-result reference
  (the copy is named on the gap, the case state and validations stay as they are).
- :func:`run_upgrade_sweep` (once at boot, one replica): the open desk gap items filed before
  #4377 whose simulation copies the scenario of a closed case, and of no open one, are
  cancelled with a result naming the case.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.models.ctem_case import CLOSED_STATES, OPEN_STATES, CtemCase, CtemCaseEvent

logger = logging.getLogger(__name__)

PROVIDER = "openaev"
#: The correlation key prefix of the detection desk's gap items (``openaev_detection_desk.REMEDIATION_PREFIX``).
GAP_PREFIX = "openaev:detection-desk:gap:"
#: The payload field of a work item that names its case (``ctem_case_delete.CASE_LINK_FIELD``).
CASE_LINK_FIELD = "ctem_case_id"
#: The payload field of a work item that names its simulation (``ctem_case_delete.SIMULATION_LINK_FIELD``).
SIMULATION_LINK_FIELD = "simulation_id"
#: Most distinct simulations one sweep resolves (one OpenAEV read each).
MAX_SWEEP_SIMULATIONS = 200
#: The result written on a gap item the sweep cancelled.
SWEPT_RESULT = (
    "Cancelled: simulation {simulation} copies the validation scenario of CTEM case {case_id}, "
    "closed ({state}): nothing is left to decide (#4377)."
)
#: The sweep version; a new rule bumps it so the next boot sweeps again.
UPGRADE_SWEEP_VERSION = "4377"
#: The Redis key that records the boot sweep ran for :data:`UPGRADE_SWEEP_VERSION`.
UPGRADE_MARKER_KEY = f"ctem:copy-simulation-gap-sweep:{UPGRADE_SWEEP_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-copy-simulation-gap-sweep"

#: #4934: the case states whose validation scenario a launch still validates: open, and the watched and
#: resolved states a re-test reopens.
LAUNCH_STATES: tuple[str, ...] = (*OPEN_STATES, "mitigated_watching", "resolved")
#: #4934: the launch guard reads the database; the unit suite turns it off (conftest) unless a test turns it on.
CASE_GUARD_ACTIVE = True

#: ``simulation id -> scenario id | None``: one OpenAEV read (injected in tests).
ScenarioReader = Callable[[str], Awaitable[str | None]]


async def scenario_owners(
    db: AsyncSession, scenario_id: str, *, organization_id: uuid.UUID | None = None
) -> list[tuple[uuid.UUID, str]]:
    """The ``(case id, state)`` of every case whose validation ran *scenario_id*, oldest first.

    A staged demo copy is never an owner; a copy gone live (#3528) is, as in production.
    """
    from app.services.ctem_validation_scenario import SCENARIO_KIND

    wanted = str(scenario_id or "").strip()
    if not wanted:
        return []
    query = (
        select(CtemCase.id, CtemCase.state)
        .join(CtemCaseEvent, CtemCaseEvent.case_id == CtemCase.id)
        .where(
            CtemCaseEvent.kind == SCENARIO_KIND,
            CtemCaseEvent.to_value == wanted,
            or_(CtemCase.demo.is_(False), CtemCase.demo_live.is_(True)),
        )
        .order_by(CtemCase.created_at.asc())
    )
    if organization_id is not None:
        query = query.where(CtemCase.organization_id == organization_id)
    owners: dict[uuid.UUID, str] = {}
    for case_id, state in (await db.execute(query)).all():
        owners.setdefault(case_id, state)
    return list(owners.items())


async def launching_cases(scenario_id: str) -> list[str]:
    """#4934: the cases whose validation scenario is *scenario_id* and that still validate it. Never raises.

    A launch of such a scenario is a case launch: completed and run in place, never a copy. The cases
    are those :func:`scenario_owners` names in a state of :data:`LAUNCH_STATES`; empty when the
    database cannot be read (the launch then keeps its own path).
    """
    wanted = str(scenario_id or "").strip()
    if not CASE_GUARD_ACTIVE or not wanted:
        return []
    try:
        from app.core.database import async_session

        async with async_session() as db:
            owners = await scenario_owners(db, wanted)
    except Exception:
        logger.warning("CTEM cases of scenario %s not read for the launch guard (#4934)", wanted, exc_info=True)
        return []
    return [str(case_id) for case_id, state in owners if state in LAUNCH_STATES]


async def _newest_gate_payload(case_id: str, why: str) -> Any:
    """The payload of the newest validation gate item of *case_id*, else ``None``. Never raises."""
    wanted = str(case_id or "").strip()
    if not CASE_GUARD_ACTIVE or not wanted:
        return None
    from app.models.work_item import WorkItem
    from app.services.ctem_case_gate_records import GATE_ITEM_PREFIXES

    keys = [prefix + wanted for prefix in GATE_ITEM_PREFIXES["ctem.validation.non_readonly"]]
    try:
        from app.core.database import async_session

        async with async_session() as db:
            return (
                await db.execute(
                    select(WorkItem.payload)
                    .where(WorkItem.correlation_key.in_(keys))
                    .order_by(WorkItem.created_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
    except Exception:
        logger.warning("%s of CTEM case %s not read for the launch", why, wanted, exc_info=True)
        return None


async def filed_activations(case_id: str) -> dict[str, bool] | None:
    """#5482: the inject activations the newest validation gate of *case_id* recorded at its filing. Never raises."""
    from app.services.ctem_validation_scenario import filed_activations_of

    return filed_activations_of(await _newest_gate_payload(case_id, "Filed activations (#5482)"))


async def safety_fingerprints(case_id: str) -> dict[str, dict[str, Any]] | None:
    """#6026: the payload each inject disabled for safety carried when the newest validation gate of *case_id*
    was filed, ``{inject id: {contract, content, reason}}``. Never raises."""
    from app.services.ctem_validation_scenario import safety_fingerprints_of

    return safety_fingerprints_of(await _newest_gate_payload(case_id, "Safety fingerprints (#6026)"))


async def approved_injects(case_id: str) -> list[str] | None:
    """#5431: the inject ids the newest validation gate of *case_id* approved, else ``None``. Never raises.

    The gate's work item (``ctem:validation:`` or ``ctem:f2:validate:`` and the case id) carries them as
    ``approved_inject_ids`` on its payload (:func:`ctem_validation_scenario.approved_inject_ids`). ``None``
    when no gate item names a set or the database cannot be read: the launch keeps its own path.
    """
    wanted = str(case_id or "").strip()
    if not CASE_GUARD_ACTIVE or not wanted:
        return None
    from app.models.work_item import WorkItem
    from app.services.ctem_case_gate_records import GATE_ITEM_PREFIXES
    from app.services.ctem_validation_scenario import approved_inject_ids

    keys = [prefix + wanted for prefix in GATE_ITEM_PREFIXES["ctem.validation.non_readonly"]]
    try:
        from app.core.database import async_session

        async with async_session() as db:
            payload = (
                await db.execute(
                    select(WorkItem.payload)
                    .where(WorkItem.correlation_key.in_(keys))
                    .order_by(WorkItem.created_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
    except Exception:
        logger.warning("Approved injects of CTEM case %s not read for the launch (#5431)", wanted, exc_info=True)
        return None
    return approved_inject_ids(payload)


async def case_gate_owner(case_id: str) -> str | None:
    """#5684: the agent owning the newest validation gate of *case_id*, else ``None``. Never raises.

    That agent runs the case's re-run: a re-test whose step the gate left out asks it for a new gate.
    """
    wanted = str(case_id or "").strip()
    if not CASE_GUARD_ACTIVE or not wanted:
        return None
    from app.models.work_item import WorkItem
    from app.services.ctem_case_gate_records import GATE_ITEM_PREFIXES

    keys = [prefix + wanted for prefix in GATE_ITEM_PREFIXES["ctem.validation.non_readonly"]]
    try:
        from app.core.database import async_session

        async with async_session() as db:
            owner = (
                await db.execute(
                    select(WorkItem.owner_agent_id)
                    .where(WorkItem.correlation_key.in_(keys))
                    .order_by(WorkItem.created_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
    except Exception:
        logger.warning("Gate owner of CTEM case %s not read (#5684)", wanted, exc_info=True)
        return None
    return str(owner) if owner else None


def case_gate_request(case_id: str, scenario_id: str, inject_ids: Iterable[str], owner: str | None) -> str:
    """#5684: how to ask the case for a re-run of *inject_ids* its gate left out (pure).

    The case's re-run gate is the only authority a case launch reads (#5431): a desk launch
    approval never widens it, so the request goes through the gate, scoped to those injects.
    """
    injects = ", ".join(dict.fromkeys(str(i) for i in inject_ids if str(i).strip()))
    who = (
        f"owner_agent_id {owner} (the owner of the case's last re-run gate)"
        if owner
        else "owned by the agent that runs the case's validation"
    )
    return (
        f"File the case's re-run gate instead: create_work_item correlation_key ctem:validation:{case_id}, "
        f"needs_human, payload approved_inject_ids [{injects}], validation_scenario_id {scenario_id} and the "
        f"re-test item ids as retest_ids, {who}; then block the re-test on that gate (#5684)."
    )


async def _connected_integrations(db: AsyncSession) -> list[str]:
    from app.models.integration import Integration

    rows = await db.execute(
        select(Integration.id).where(Integration.provider == PROVIDER, Integration.status == "connected")
    )
    return [str(i) for i in rows.scalars()]


async def read_scenario(db: AsyncSession, simulation_id: str) -> str | None:
    """The scenario *simulation_id* ran, read from the first connected OpenAEV that answers. Never raises."""
    from app.services.ctem_openaev_events import simulation_scenario

    simulation = str(simulation_id or "").strip()
    if not simulation:
        return None
    try:
        for integration_id in await _connected_integrations(db):
            found = await simulation_scenario(integration_id, simulation)
            if found:
                return found
    except Exception:
        logger.warning("OpenAEV simulation %s not read for its scenario (#4377)", simulation, exc_info=True)
    return None


async def case_ids_for_copy(
    db: AsyncSession, organization_id: uuid.UUID, simulation_id: str
) -> tuple[str | None, list[tuple[uuid.UUID, str]]]:
    """``(scenario id, owners)`` of a simulation that may copy a case's validation scenario. Never raises.

    The scenario is ``None`` (and the owners empty) when OpenAEV did not say which scenario the
    simulation ran; the owners are :func:`scenario_owners` in the organization.
    """
    scenario = await read_scenario(db, simulation_id)
    if not scenario:
        return None, []
    try:
        return scenario, await scenario_owners(db, scenario, organization_id=organization_id)
    except Exception:
        logger.warning("CTEM cases of scenario %s not read (#4377)", scenario, exc_info=True)
        return scenario, []


def sweep_decisions(
    items: Iterable[Any],
    scenarios: Mapping[str, str | None],
    owners: Mapping[str, list[tuple[uuid.UUID, str]]],
) -> list[tuple[Any, uuid.UUID, str, str]]:
    """The ``(item, case id, state, simulation)`` the sweep cancels (pure).

    An item is cancelled when its simulation's scenario has exactly one owner and that case is
    closed; a scenario an open case owns too, or several cases, keeps the item (no guess).
    """
    out: list[tuple[Any, uuid.UUID, str, str]] = []
    for item in items:
        simulation = str(((getattr(item, "payload", None) or {}).get(SIMULATION_LINK_FIELD)) or "").strip()
        scenario = scenarios.get(simulation) if simulation else None
        found = owners.get(scenario or "", []) if scenario else []
        if len(found) != 1:
            continue
        case_id, state = found[0]
        if state in CLOSED_STATES:
            out.append((item, case_id, state, simulation))
    return out


def _sweepable(item: Any) -> bool:
    """An open desk gap item that names a simulation and no case, held by no run."""
    payload = getattr(item, "payload", None) or {}
    if not isinstance(payload, Mapping) or payload.get(CASE_LINK_FIELD):
        return False
    if not str(payload.get(SIMULATION_LINK_FIELD) or "").strip():
        return False
    return not (item.status in ("claimed", "in_progress") and getattr(item, "claimed_by_run_id", None))


async def sweep_copy_gap_items(
    db: AsyncSession, *, reader: ScenarioReader | None = None, now: datetime | None = None
) -> dict[str, int]:
    """Cancel the open desk gap items of copy simulations of closed cases (#4377). The caller commits.

    Idempotent: a cancelled item is no longer open, and an item that already names its case is
    left to the case's own close. Answers the counts: ``unread`` simulations whose scenario
    OpenAEV did not give and ``skipped`` ones past :data:`MAX_SWEEP_SIMULATIONS` make the pass
    incomplete (:func:`sweep_complete`).
    """
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem

    now = now or datetime.now(UTC)
    out = {"items": 0, "simulations": 0, "cancelled": 0, "unread": 0, "skipped": 0}
    rows = await db.execute(
        select(WorkItem).where(
            WorkItem.correlation_key.startswith(GAP_PREFIX, autoescape=True),
            WorkItem.status.notin_(WORK_ITEM_TERMINAL_STATUSES),
        )
    )
    items = [i for i in rows.scalars() if _sweepable(i)]
    out["items"] = len(items)
    if not items:
        return out
    simulations = list(dict.fromkeys(str((i.payload or {})[SIMULATION_LINK_FIELD]).strip() for i in items))
    out["skipped"] = max(0, len(simulations) - MAX_SWEEP_SIMULATIONS)
    simulations = simulations[:MAX_SWEEP_SIMULATIONS]
    out["simulations"] = len(simulations)

    async def _default(simulation: str) -> str | None:
        return await read_scenario(db, simulation)

    read = reader or _default
    scenarios: dict[str, str | None] = {s: await read(s) for s in simulations}
    out["unread"] = sum(1 for s in scenarios.values() if not s)
    owners: dict[str, list[tuple[uuid.UUID, str]]] = {}
    for scenario in {s for s in scenarios.values() if s}:
        owners[scenario] = await scenario_owners(db, scenario)
    for item, case_id, state, simulation in sweep_decisions(items, scenarios, owners):
        item.status = "cancelled"
        item.needs_human = False
        item.completed_at = now
        item.result = SWEPT_RESULT.format(simulation=simulation, case_id=case_id, state=state)
        item.payload = {**(item.payload or {}), CASE_LINK_FIELD: str(case_id)}
        out["cancelled"] += 1
    await db.flush()
    return out


def sweep_complete(totals: Mapping[str, int]) -> bool:
    """Whether a sweep pass read every simulation: no scenario unread, none past the cap (pure).

    Only a complete pass records the version marker; an incomplete one (OpenAEV down or slow
    at boot, more open simulations than the cap) is run again at the next boot.
    """
    return not int(totals.get("unread") or 0) and not int(totals.get("skipped") or 0)


async def _upgrade_done() -> bool | None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.exists(UPGRADE_MARKER_KEY))
    except Exception as exc:
        logger.warning("CTEM copy simulation sweep: marker not read (%s)", format_exception_message(exc))
        return None


async def _mark_upgrade_done() -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
    except Exception as exc:
        logger.warning("CTEM copy simulation sweep: marker not written (%s)", format_exception_message(exc))


async def run_upgrade_sweep() -> dict[str, int]:
    """#4377: run :func:`sweep_copy_gap_items` once per sweep version, at boot. Never raises.

    One replica at a time (a session advisory lock); a run already recorded for
    :data:`UPGRADE_SWEEP_VERSION` is skipped. The sweep is idempotent, so a marker Redis could
    not read only costs a scan that cancels nothing. The marker is written only after a
    complete pass (:func:`sweep_complete`), so a pass that missed simulations is retried.
    """
    from app.core.database import async_session

    totals: dict[str, int] = {"items": 0, "simulations": 0, "cancelled": 0, "unread": 0, "skipped": 0}
    try:
        if await _upgrade_done():
            return totals
        async with async_session() as lock_db:
            taken = await lock_db.scalar(
                text("SELECT pg_try_advisory_lock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY}
            )
            if not taken:
                return totals
            try:
                async with async_session() as db:
                    totals = await sweep_copy_gap_items(db)
                    await db.commit()
                if sweep_complete(totals):
                    await _mark_upgrade_done()
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.info("CTEM #4377 copy simulation gap sweep at upgrade: %s", totals)
    except Exception as exc:
        logger.error("CTEM copy simulation gap sweep at upgrade not run: %s", format_exception_message(exc))
    return totals
