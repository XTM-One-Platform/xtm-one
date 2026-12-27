# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""The Module Analyst outside the agentic quota, under its own ceiling (#101 S14b, dev-docs 12.5).

This is the one exception to "an extra cap, never a bypass" of ``budget.py``, for
this member only. Two pieces live here, so the rule is in code and never in a prompt:

* :func:`is_module_analyst_run`, the server-only predicate the assignment engine
  reads before it charges the agentic quota. It holds only for the seeded,
  built-in, company-managed agent whose ``health_role`` is ``module_analyst``
  (a column only the seed writes, ``identity.set_health_role``) running the seeded
  module investigation assignment. No trigger payload, setting or run field a
  person or a tool can write turns it on; every other fleet member keeps counting
  in the tiers.
* The ceiling ledger ``health_module_analyst_spend`` (one row per UTC day and
  month, locked month then day, the ``analysis.py`` pattern): :func:`reserve`
  sets aside the worst case of a model call and refuses over any ceiling,
  :func:`book` replaces it with the real usage. A cleared ceiling refuses
  (``ceiling_not_set``). Each reservation is a ``health_module_analyst_holds`` row with
  its run and an expiry (#6606), so one a dead worker left is released.

S14b-1 ships the predicate, the exemption and the ledger; S14b-2 reserves on it
before every model call of the loop (``module_analyst_ceiling.py``) and takes the
member out of the fleet caps of ``budget.py`` (``open_cycle``, ``cycles._settle_cycle``).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import and_, delete, exists, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.health_analysis import HealthModuleAnalystHold, HealthModuleAnalystSpend
from app.services.health.settings import HealthModuleAnalystSettings

#: The role the seed gave the S14 Module Analyst (``identity.HEALTH_ROLES``), kept as an
#: alias of the module checkers' roles on rows written before S15 (section 13.1).
MODULE_ANALYST_ROLE: Final = "module_analyst"

REFUSED_CEILING_NOT_SET: Final = "ceiling_not_set"
REFUSED_CEILING_REACHED: Final = "ceiling_reached"
REFUSED_CYCLE_CEILING_REACHED: Final = "cycle_ceiling_reached"
#: :func:`reserve` answers it when only calls in flight stand in the way: the caller waits and asks again.
CEILING_HELD: Final = "ceiling_held"
#: How long a hold lasts at most. Longer than any model call can be: a round's run is cut at
#: 1,800 seconds (``fleet_seed``), its calls with it.
HOLD_TTL: Final = timedelta(minutes=35)


def is_module_checker_run(agent: Any, assignment: Any) -> bool:
    """Whether a run of *assignment* by *agent* is a module checker's, exempt from the agentic quota.

    Read from the rows the engine loaded at run start; every condition is a column
    only the Platform Health seed writes. *agent* holds one of the three checker
    roles (section 13.1) and *assignment* is that agent's own seeded checks
    assignment (by its seeded names, never one an admin added to the agent).
    """
    from app.services.health.identity import MODULE_CHECKER_ROLES

    if agent is None or assignment is None:
        return False
    role = getattr(agent, "health_role", None)
    if role not in MODULE_CHECKER_ROLES:
        return False
    if getattr(agent, "is_builtin", False) is not True or getattr(agent, "is_company_managed", False) is not True:
        return False
    if getattr(assignment, "agent_id", None) != getattr(agent, "id", None):
        return False
    from app.services.health.fleet_seed import checks_assignment_names

    return getattr(assignment, "name", None) in checks_assignment_names(role)


def day_period(now: datetime) -> str:
    return "D:" + now.astimezone(UTC).strftime("%Y-%m-%d")


def month_period(now: datetime) -> str:
    return "M:" + now.astimezone(UTC).strftime("%Y-%m")


async def _locked_periods(
    db: AsyncSession, now: datetime, *, restarted_run: uuid.UUID | None = None
) -> tuple[HealthModuleAnalystSpend, HealthModuleAnalystSpend]:
    """The day and month rows, created when missing and locked in a fixed order (month, then day).

    Their ``reserved_*`` columns are read again from the live holds, under the lock.
    """
    periods = (month_period(now), day_period(now))
    await db.execute(
        pg_insert(HealthModuleAnalystSpend).values([{"period": p} for p in periods]).on_conflict_do_nothing()
    )
    rows = {
        row.period: row
        for row in (
            await db.execute(
                select(HealthModuleAnalystSpend)
                .where(HealthModuleAnalystSpend.period.in_(periods))
                .order_by(HealthModuleAnalystSpend.period.desc())
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalars()
    }
    day, month = rows[periods[1]], rows[periods[0]]
    await _drop_dead_holds(db, now, restarted_run)
    await _sum_holds(db, day, month)
    return day, month


async def _drop_dead_holds(db: AsyncSession, now: datetime, restarted_run: uuid.UUID | None) -> None:
    """Release the holds past their expiry, those of a run that ended or is gone, and every one of *restarted_run*."""
    from app.models.assignment import AssignmentRun
    from app.services.assignment_engine import TERMINAL_RUN_STATUSES

    live_run = exists().where(
        AssignmentRun.id == HealthModuleAnalystHold.run_id, AssignmentRun.status.not_in(TERMINAL_RUN_STATUSES)
    )
    dead = [
        HealthModuleAnalystHold.expires_at <= now,
        and_(HealthModuleAnalystHold.run_id.is_not(None), ~live_run),
    ]
    if restarted_run is not None:
        dead.append(HealthModuleAnalystHold.run_id == restarted_run)
    await db.execute(delete(HealthModuleAnalystHold).where(or_(*dead)).execution_options(synchronize_session=False))


async def _sum_holds(db: AsyncSession, day: HealthModuleAnalystSpend, month: HealthModuleAnalystSpend) -> None:
    held = (
        await db.execute(
            select(HealthModuleAnalystHold.day, HealthModuleAnalystHold.tokens, HealthModuleAnalystHold.cost_usd).where(
                HealthModuleAnalystHold.month == month.period
            )
        )
    ).all()
    for row, holds in ((month, held), (day, [hold for hold in held if hold.day == day.period])):
        row.reserved_tokens = sum(hold.tokens for hold in holds)
        row.reserved_cost_usd = sum((Decimal(hold.cost_usd) for hold in holds), Decimal(0))


def _over(
    row: HealthModuleAnalystSpend, tokens: int, cost: Decimal, cap_tokens: int, cap_cost: Decimal, *, held: bool
) -> bool:
    """Whether *tokens* / *cost* more would pass a cap, counting what is *held* by calls in flight or not."""
    used_tokens = row.spent_tokens + (row.reserved_tokens if held else 0) + tokens
    used_cost = Decimal(row.spent_cost_usd) + (Decimal(row.reserved_cost_usd) if held else Decimal(0)) + cost
    return used_tokens > cap_tokens or used_cost > cap_cost


async def reserve(
    db: AsyncSession,
    settings: HealthModuleAnalystSettings,
    *,
    now: datetime,
    tokens: int,
    cost: Decimal,
    hold_id: uuid.UUID,
    run_id: uuid.UUID | None = None,
    first_call: bool = False,
    cycle_tokens_used: int = 0,
) -> str | None:
    """Hold *tokens* / *cost* on today and this month as *hold_id*; the refusal, or ``None`` once held. Flushed.

    *cycle_tokens_used* is what the cycle already spent and holds: the call is
    refused when it would take the cycle past ``cycle_tokens``. *first_call*: the
    first call of a process working on *run_id*, so what an earlier process of that run
    left held is released. :data:`CEILING_HELD` is not a refusal to report: the call fits
    what is spent and only other calls in flight are in its way.
    """
    if not settings.ceilings_set():
        return REFUSED_CEILING_NOT_SET
    if cycle_tokens_used + tokens > (settings.cycle_tokens or 0):
        return REFUSED_CYCLE_CEILING_REACHED
    day, month = await _locked_periods(db, now, restarted_run=run_id if first_call else None)
    caps = (
        (day, settings.day_tokens or 0, settings.day_cost_usd or Decimal(0)),
        (month, settings.month_tokens or 0, settings.month_cost_usd or Decimal(0)),
    )
    if any(_over(row, tokens, cost, cap_tokens, cap_cost, held=False) for row, cap_tokens, cap_cost in caps):
        return REFUSED_CEILING_REACHED
    if any(_over(row, tokens, cost, cap_tokens, cap_cost, held=True) for row, cap_tokens, cap_cost in caps):
        return CEILING_HELD
    db.add(
        HealthModuleAnalystHold(
            id=hold_id,
            run_id=run_id,
            day=day.period,
            month=month.period,
            tokens=tokens,
            cost_usd=cost,
            expires_at=now + HOLD_TTL,
        )
    )
    await db.flush()
    await _sum_holds(db, day, month)
    await db.flush()
    return None


async def book(
    db: AsyncSession,
    *,
    now: datetime,
    hold_id: uuid.UUID,
    spent_tokens: int,
    spent_cost: Decimal,
    again: bool = False,
) -> None:
    """Release the hold *hold_id* made at *now* and book what was really spent. Flushed.

    A failed call books its reserved worst case as spent (the caller passes it):
    a provider may bill a timed-out call, and an unknown cost is never zero. A hold
    already released (its run was stopped during the call) books its spend all the same.
    *again*: an earlier attempt failed with an unknown outcome; a hold that is gone then
    means it went through, and nothing is booked twice.
    """
    day, month = await _locked_periods(db, now)
    released = await db.execute(
        delete(HealthModuleAnalystHold)
        .where(HealthModuleAnalystHold.id == hold_id)
        .returning(HealthModuleAnalystHold.id)
        .execution_options(synchronize_session=False)
    )
    if released.scalar_one_or_none() is None and again:
        return
    await _sum_holds(db, day, month)
    for row in (day, month):
        row.spent_tokens += spent_tokens
        row.spent_cost_usd = Decimal(row.spent_cost_usd) + spent_cost
    await db.flush()


async def refusal_before_start(
    db: AsyncSession, settings: HealthModuleAnalystSettings, *, now: datetime, tokens: int, cost: Decimal
) -> str | None:
    """Why a round has no room for even one model call of *tokens* / *cost*, ``None`` when it may start.

    Judged on what is spent, never on what other rounds hold: a hold ends within minutes and
    the round waits for it. Reads only. A *cost* of 0 (no price known yet) still refuses a
    dollar ceiling already reached.
    """
    if not settings.ceilings_set():
        return REFUSED_CEILING_NOT_SET
    spent = await spend(db, now)
    for name, cap_tokens, cap_cost in (
        ("day", settings.day_tokens or 0, settings.day_cost_usd or Decimal(0)),
        ("month", settings.month_tokens or 0, settings.month_cost_usd or Decimal(0)),
    ):
        used_cost = Decimal(spent[name]["cost_usd"])
        if spent[name]["tokens"] + tokens > cap_tokens or used_cost >= cap_cost or used_cost + cost > cap_cost:
            return REFUSED_CEILING_REACHED
    return None


async def spend(db: AsyncSession, now: datetime) -> dict[str, dict[str, Any]]:
    """Today's and this month's spend, for the Spend limits row: ``{"day": {...}, "month": {...}}``."""
    periods = (("day", day_period(now)), ("month", month_period(now)))
    rows = {
        row.period: row
        for row in (
            await db.execute(
                select(HealthModuleAnalystSpend).where(HealthModuleAnalystSpend.period.in_([p for _, p in periods]))
            )
        ).scalars()
    }
    out: dict[str, dict[str, Any]] = {}
    for name, period in periods:
        row = rows.get(period)
        out[name] = {
            "tokens": int(row.spent_tokens) if row else 0,
            "cost_usd": str(Decimal(row.spent_cost_usd)) if row else "0",
            "reserved_tokens": int(row.reserved_tokens) if row else 0,
        }
    return out
