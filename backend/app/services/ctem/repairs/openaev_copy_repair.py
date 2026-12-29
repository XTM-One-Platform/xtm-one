# SPDX-License-Identifier: Apache-2.0

"""#4584, #4934: one-off repair of the OpenAEV scenario copies CTEM case validations ran.

#4934: a sample of a case ran from a copy (``<scenario> - sample <id8> <date>``) until a case
sample ran in place; such an entry, whose simulation's scenario is not the case's validation
scenario, is linked with ``copy_scenario_id`` (no rename, no delete: its simulation keeps the
evidence). Its past result never reached OpenCTI (a copy carries no security coverage); the next
run of the case scenario writes it.

Before #4584 a case validation on the case assets launched a sample COPY of the case scenario,
named by OpenAEV ``<scenario> (duplicate)``, linked to nothing on the case side. A case
validation now completes and launches the case scenario itself; this repair names the copies
left behind and links each to its case: for every OpenAEV validation entry of a case whose
simulation ran from a scenario still named ``(duplicate)``, the scenario is renamed
``<original> - validation <case id8> <YYYY-MM-DD>`` (:mod:`app.integrations.providers.openaev.copy_naming`)
and the entry records ``copy_scenario_id``. Nothing else changes, nothing is deleted.

Idempotent: a linked entry is never read again and a renamed copy no longer carries the suffix.
:func:`run_upgrade_repair` runs it once per :data:`UPGRADE_REPAIR_VERSION`, at boot, on one
replica at a time (an advisory lock), with a Redis marker. An entry whose simulation or scenario
could not be read (OpenAEV unreachable, 5xx) or whose rename was refused is counted ``pending``:
the marker is written only when no entry is pending, so the next boot tries those again. An
object OpenAEV answers 404 for (:data:`MISSING`) has nothing to repair and is not pending.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import quote

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.core.utils import format_exception_message
from app.integrations.providers.openaev.copy_naming import copy_name, has_duplicate_suffix
from app.models.ctem_case import CtemCase

logger = logging.getLogger(__name__)

#: The repair the boot pass last ran; a new rule bumps it so the next boot runs again.
#: #4934: the sample copies a case validation ran (``<scenario> - sample <id8> <date>``) are linked too.
UPGRADE_REPAIR_VERSION = "4934"
#: The Redis key that records the boot repair ran for :data:`UPGRADE_REPAIR_VERSION`.
UPGRADE_MARKER_KEY = f"ctem:openaev-copy-repair:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-openaev-copy-repair"
#: The validation entry field that links a case to the scenario copy its simulation ran.
COPY_FIELD = "copy_scenario_id"
#: The validation provider of OpenAEV.
_PROVIDERS = ("openaev",)
#: Cases one page reads.
PAGE = 200


class _Missing:
    """The type of :data:`MISSING`."""


#: What a read answers for an object OpenAEV no longer has (404): nothing to repair.
MISSING = _Missing()

#: ``path -> JSON body, MISSING (404) or None (not read)``: an OpenAEV read.
Read = Callable[[str], Awaitable[Any]]
#: ``(path, body) -> error or None``: an OpenAEV full-body PUT.
Write = Callable[[str, dict[str, Any]], Awaitable[str | None]]


def simulation_ref(entry: Any) -> str | None:
    """The simulation id an OpenAEV validation entry names, ``None`` for a scenario reference or another provider."""
    if not isinstance(entry, dict) or str(entry.get("provider") or "").lower() not in _PROVIDERS:
        return None
    if entry.get(COPY_FIELD):
        return None
    ref = str(entry.get("ref") or "").strip()
    if not ref or ":" in ref:
        return None
    return ref


def renamed_body(scenario: dict[str, Any], name: str) -> dict[str, Any]:
    """The full-body update that renames *scenario* to *name*, its other fields kept (pure)."""
    from app.integrations.providers.openaev.core import _SCENARIO_UPDATE_FIELDS

    body = {k: scenario[k] for k in _SCENARIO_UPDATE_FIELDS if scenario.get(k) is not None}
    body["scenario_name"] = name
    return body


def _scenario_of(simulation: Any) -> str | None:
    if not isinstance(simulation, dict):
        return None
    scenario = simulation.get("exercise_scenario")
    if isinstance(scenario, dict):
        scenario = scenario.get("scenario_id")
    return str(scenario).strip() or None if scenario else None


async def repair_case(
    case: CtemCase,
    read: Read,
    write: Write,
    *,
    today: date | None = None,
    case_scenario_id: str | None = None,
) -> tuple[int, int]:
    """Name and link the copies *case*'s validations ran.

    A ``(duplicate)`` copy (#4584) is renamed then linked. #4934: a simulation that ran from a
    scenario other than the case's validation scenario (*case_scenario_id*, a sample copy) is
    linked as it is, its name and its simulation evidence kept. Answers ``(linked, pending)``: the
    entries linked, and the entries left for a later pass because a read answered nothing (not
    :data:`MISSING`) or the rename was refused.
    """
    own = str(case_scenario_id or "").strip()
    entries = list(case.validations or [])
    linked = pending = 0
    for index, entry in enumerate(entries):
        sim_id = simulation_ref(entry)
        if sim_id is None:
            continue
        simulation = await read(f"/api/exercises/{quote(sim_id, safe='')}")
        if simulation is None:
            pending += 1
            continue
        scenario_id = _scenario_of(simulation)
        if not scenario_id:
            continue
        scenario = await read(f"/api/scenarios/{quote(scenario_id, safe='')}")
        if scenario is None:
            pending += 1
            continue
        if not isinstance(scenario, dict) or not has_duplicate_suffix(scenario.get("scenario_name")):
            if own and scenario_id != own and isinstance(scenario, dict):
                entries[index] = {**entry, COPY_FIELD: scenario_id}
                linked += 1
            continue
        name = copy_name(scenario.get("scenario_name"), "validation", str(case.id), today=today)
        err = await write(f"/api/scenarios/{quote(scenario_id, safe='')}", renamed_body(scenario, name))
        if err:
            logger.warning("CTEM #4584 copy %s of case %s not renamed: %s", scenario_id, case.id, err)
            pending += 1
            continue
        entries[index] = {**entry, COPY_FIELD: scenario_id}
        linked += 1
    if linked:
        case.validations = entries
        flag_modified(case, "validations")
    return linked, pending


async def repair(db: AsyncSession, read: Read, write: Write, *, today: date | None = None) -> dict[str, int]:
    """Repair every case of *db* with an OpenAEV simulation validation; the counts. The caller commits."""
    out = {"scanned": 0, "linked": 0, "pending": 0}
    after: uuid.UUID | None = None
    while True:
        query = select(CtemCase)
        if after is not None:
            query = query.where(CtemCase.id > after)
        rows = list((await db.execute(query.order_by(CtemCase.id).limit(PAGE))).scalars())
        for case in rows:
            if not any(simulation_ref(e) for e in case.validations or []):
                continue
            out["scanned"] += 1
            linked, pending = await repair_case(
                case, read, write, today=today, case_scenario_id=await _case_scenario(db, case.id)
            )
            out["linked"] += linked
            out["pending"] += pending
        await db.flush()
        if len(rows) < PAGE:
            break
        after = rows[-1].id
    logger.info("CTEM #4584 OpenAEV copy repair: %s", out)
    return out


async def _case_scenario(db: AsyncSession, case_id: uuid.UUID) -> str | None:
    """The case's validation scenario: its newest ``scenario`` event (#4934)."""
    from app.models.ctem_case import CtemCaseEvent
    from app.services.ctem.cases.decision_notes import SCENARIO_KIND

    found = await db.scalar(
        select(CtemCaseEvent.to_value)
        .where(CtemCaseEvent.case_id == case_id, CtemCaseEvent.kind == SCENARIO_KIND)
        .order_by(CtemCaseEvent.at.desc())
        .limit(1)
    )
    return str(found) if found else None


async def _connected_integrations(db: AsyncSession) -> list[str]:
    from app.models.integration import Integration

    rows = await db.execute(
        select(Integration.id).where(Integration.provider == "openaev", Integration.status == "connected")
    )
    return [str(i) for i in rows.scalars()]


def _io(integration_id: str) -> tuple[Read, Write]:
    from app.services.ctem.cases.openaev_events import _read_object
    from app.services.ctem.scoping.openaev_injects import GONE

    async def read(path: str) -> Any:
        found = await _read_object(integration_id, path)
        return MISSING if found is GONE else found

    async def write(path: str, body: dict[str, Any]) -> str | None:
        found = await _read_object(integration_id, path, method="put", body=body)
        return None if isinstance(found, dict) else "not written"

    return read, write


async def _upgrade_done() -> bool | None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.exists(UPGRADE_MARKER_KEY))
    except Exception as exc:
        logger.warning("CTEM OpenAEV copy repair: marker not read (%s)", format_exception_message(exc))
        return None


async def _mark_upgrade_done() -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
    except Exception as exc:
        logger.warning("CTEM OpenAEV copy repair: marker not written (%s)", format_exception_message(exc))


async def run_upgrade_repair() -> dict[str, int]:
    """#4584: run :func:`repair` once per repair version, at boot, one replica at a time. Never raises."""
    from app.core.database import async_session

    totals = {"scanned": 0, "linked": 0, "pending": 0}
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
                    for integration_id in await _connected_integrations(db):
                        read, write = _io(integration_id)
                        got = await repair(db, read, write)
                        totals = {k: totals[k] + got[k] for k in totals}
                    await db.commit()
                if totals["pending"]:
                    logger.warning(
                        "CTEM #4584 OpenAEV copy repair: %s entries not read or not renamed; the next boot retries",
                        totals["pending"],
                    )
                else:
                    await _mark_upgrade_done()
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.info("CTEM #4584 OpenAEV copy repair at upgrade: %s", totals)
    except Exception as exc:
        logger.error("CTEM OpenAEV copy repair at upgrade not run: %s", format_exception_message(exc))
    return totals


__all__ = [
    "COPY_FIELD",
    "MISSING",
    "UPGRADE_REPAIR_VERSION",
    "renamed_body",
    "repair",
    "repair_case",
    "run_upgrade_repair",
    "simulation_ref",
]
