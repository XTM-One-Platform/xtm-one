# SPDX-License-Identifier: Apache-2.0

"""One launch approval per scenario and asset for the detection desk's re-tests (#4386).

A person who answers "done" on N detection gaps of one host used to receive N
launch approvals, one per re-test item, each asking to re-run the same
simulation on the same host. What a person approves is one run of one
scenario on one asset, so that is the approval's identity:

- a re-test launch approval is keyed ``openaev:detection-desk:launch:<scenario id>:<asset id>``
  (:func:`scenario_asset_of`); a weekly plan launch keyed by the scenario alone is
  left as it is;
- :func:`join_open_launch`: called where the item is written
  (``work_item.create_work_item``): a re-test filed while an approval with the same
  key still waits for its person joins it (its re-test and gap ids are added to
  the payload, a line to the description, the count to the card) and no second
  card is written. An approval already answered no longer waits, so a gap
  answered after it files a new one;
- :func:`fold_open_launches`: the background twin, idempotent like
  ``ctem_decision_groups.consolidate``: open approvals of one owner sharing a key
  (written before this fix) fold into the oldest, the others cancelled with a
  result naming it.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.openaev_detection_desk import LAUNCH_PREFIX

#: The payload lists a launch approval carries: the re-test items and the gaps one run re-tests.
COVERED_LISTS: tuple[str, ...] = ("retest_ids", "gap_keys")
#: A single id an agent may write instead of the list, and the list it goes to.
_SINGULAR: dict[str, str] = {"retest_id": "retest_ids", "gap_key": "gap_keys"}
#: The line the card's context ends with once one run re-tests several gaps.
_COUNT_LINE = re.compile(r"\s*One run re-tests \d+ gaps\.$")
_CONTEXT_CHARS = 800
_DESCRIPTION_CHARS = 20000
#: Most open launch approvals one :func:`fold_open_launches` pass reads.
FOLD_BATCH = 500
#: The result of an approval folded into the oldest one of its scenario and asset.
FOLDED_RESULT = "Folded into the launch approval {keeper} for the same scenario and asset (#4386)."


def scenario_asset_of(correlation_key: object) -> tuple[str, str] | None:
    """The scenario id and asset id of a re-test launch key, else ``None`` (pure)."""
    if not isinstance(correlation_key, str) or not correlation_key.startswith(LAUNCH_PREFIX):
        return None
    scenario, sep, asset = correlation_key[len(LAUNCH_PREFIX) :].partition(":")
    scenario, asset = scenario.strip(), asset.strip()
    if not sep or not scenario or not asset or ":" in asset:
        return None
    return scenario, asset


def skips_generic_dedupe(correlation_key: object, needs_human: object) -> bool:
    """Whether a filing skips the generic key dedupe of ``create_work_item`` (pure).

    A re-test launch approval is joined by :func:`join_open_launch`, which merges its ids into the
    approval still waiting; the generic dedupe would return that approval unchanged, or one already
    answered and still open, and the re-test would never be recorded on it.
    """
    return bool(needs_human) and scenario_asset_of(correlation_key) is not None


def covered(payload: Mapping[str, Any] | None) -> dict[str, list[str]]:
    """The re-test and gap ids a payload names, its single ids included (pure)."""
    out: dict[str, list[str]] = {name: [] for name in COVERED_LISTS}
    if not isinstance(payload, Mapping):
        return out
    for name in COVERED_LISTS:
        value = payload.get(name)
        if isinstance(value, list | tuple):
            out[name] += [str(v) for v in value if v not in (None, "")]
    for single, name in _SINGULAR.items():
        value = payload.get(single)
        if value not in (None, ""):
            out[name].append(str(value))
    return {name: list(dict.fromkeys(ids)) for name, ids in out.items()}


def merged_payload(kept: Mapping[str, Any] | None, joining: Mapping[str, Any] | None) -> dict[str, Any]:
    """*kept* with the re-test and gap ids of *joining* added, order kept, no duplicate (pure)."""
    out = dict(kept or {})
    have, more = covered(kept), covered(joining)
    for name in COVERED_LISTS:
        ids = list(dict.fromkeys([*have[name], *more[name]]))
        if ids:
            out[name] = ids
    return out


def with_count(ask: Mapping[str, Any] | None, n: int) -> dict[str, Any] | None:
    """The card with its context ending on how many gaps the one run re-tests (pure)."""
    if not isinstance(ask, Mapping):
        return None
    out = dict(ask)
    context = _COUNT_LINE.sub("", str(out.get("context") or ""))
    if n > 1:
        line = f"One run re-tests {n} gaps."
        room = _CONTEXT_CHARS - len(line) - 1
        context = f"{context[:room].rstrip()} {line}".strip()
    out["context"] = context
    return out


def _absorb(keeper: Any, title: str, payload: Mapping[str, Any] | None, now: datetime) -> None:
    """Write the joining re-test onto *keeper*: payload ids, a description line, the card's count."""
    keeper.payload = merged_payload(keeper.payload, payload)
    line = f"Also re-tests: {title.strip()[:300]}"
    description = str(keeper.description or "")
    if line not in description:
        keeper.description = f"{description}\n{line}".strip()[:_DESCRIPTION_CHARS]
    n = len(covered(keeper.payload)["retest_ids"]) or len(covered(keeper.payload)["gap_keys"])
    asked = with_count(keeper.ask, n)
    if asked is not None:
        keeper.ask = asked
    keeper.last_activity_at = now


async def _lock(db: AsyncSession, key: str) -> None:
    """Serialise the joins of one scenario and asset (PostgreSQL; other databases skip it)."""
    try:
        dialect = db.get_bind().dialect.name
    except Exception:  # a session double without a bind
        return
    if dialect != "postgresql":
        return
    from sqlalchemy import text as sql_text

    await db.execute(sql_text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": key})


async def join_open_launch(
    db: AsyncSession,
    *,
    correlation_key: str,
    user_id: uuid.UUID | None,
    owner_agent_id: uuid.UUID | None,
    workspace_id: uuid.UUID | None,
    title: str,
    payload: Mapping[str, Any] | None,
    now: datetime,
) -> Any | None:
    """The open launch approval a re-test filed now joins, written; ``None`` to file a new one.

    Only an approval that still waits for its person is joined. The caller commits.
    """
    if scenario_asset_of(correlation_key) is None or owner_agent_id is None:
        return None
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem

    await _lock(db, correlation_key)
    scope = WorkItem.workspace_id == workspace_id if workspace_id is not None else WorkItem.workspace_id.is_(None)
    keeper = (
        await db.execute(
            select(WorkItem)
            .where(
                WorkItem.correlation_key == correlation_key,
                WorkItem.owner_agent_id == owner_agent_id,
                WorkItem.user_id == user_id,
                WorkItem.needs_human.is_(True),
                WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES),
                scope,
            )
            .order_by(WorkItem.created_at)
            .limit(1)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if keeper is None:
        return None
    _absorb(keeper, title, payload, now)
    return keeper


#: The payload lists a launch approval names its injects in (#5684).
INJECT_LISTS: tuple[str, ...] = ("inject_ids", "approved_inject_ids")


def scenario_of(correlation_key: object) -> str | None:
    """The scenario id of any desk launch key, the weekly scenario-only key included, else ``None`` (pure)."""
    if not isinstance(correlation_key, str) or not correlation_key.startswith(LAUNCH_PREFIX):
        return None
    return correlation_key[len(LAUNCH_PREFIX) :].partition(":")[0].strip() or None


def named_injects(payload: Mapping[str, Any] | None) -> list[str]:
    """The inject ids a launch approval names, in order, no duplicate (pure)."""
    if not isinstance(payload, Mapping):
        return []
    out: list[str] = []
    for name in INJECT_LISTS:
        value = payload.get(name)
        if isinstance(value, list | tuple):
            out += [str(v).strip() for v in value if isinstance(v, str) and v.strip()]
    return list(dict.fromkeys(out))


async def case_launch_refusal(correlation_key: object, payload: Mapping[str, Any] | None) -> str | None:
    """#5684, #5685: why a desk launch approval can never run, else ``None``. Never raises.

    A launch of a case's own validation scenario is a case launch (#4934) and runs only the injects
    the case's re-run gate approved (#5431); a desk approval never widens that set. A card naming an
    inject outside it would spend a person's approval on a launch the guard refuses, so it is refused
    at filing with the case's own path: a re-run gate of the case scoped to those injects. A gate that
    approved no launch refuses every inject (#6101).
    """
    from app.services import ctem_copy_simulation as copies

    scenario = scenario_of(correlation_key)
    injects = named_injects(payload)
    if scenario is None or not injects:
        return None
    cases = await copies.launching_cases(scenario)
    if not cases:
        return None
    case_id = cases[0]
    nothing = await copies.nothing_approved_refusal(case_id, scenario, await copies.case_gate(case_id), injects)
    if nothing:
        return f"{nothing} Nothing was filed."
    approved = await copies.approved_injects(case_id)
    if approved is None:
        return None
    outside = [i for i in injects if i not in approved]
    if not outside:
        return None
    owner = await copies.case_gate_owner(case_id)
    return (
        f"Refused: scenario {scenario} is the validation scenario of CTEM case {case_id}, so its launch is a "
        f"case launch that runs only the injects the case's re-run gate approved ({', '.join(approved)}); "
        f"inject(s) {', '.join(outside)} are outside that set and a desk launch approval never widens it. "
        + copies.case_gate_request(case_id, scenario, outside, owner)
        + " Nothing was filed."
    )


async def fold_open_launches(db: AsyncSession, *, now: datetime | None = None, limit: int = FOLD_BATCH) -> int:
    """Fold the open launch approvals sharing owner, scenario and asset into the oldest; how many. Idempotent.

    A folded approval is cancelled (no card left, its result names the keeper)
    and its re-test and gap ids move onto the keeper. The caller commits.
    """
    from app.a2a.partner_scope import queued_partner_task
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem

    now = now or datetime.now(UTC)
    rows = (
        (
            await db.execute(
                select(WorkItem)
                .where(
                    WorkItem.correlation_key.like(f"{LAUNCH_PREFIX}%"),
                    WorkItem.needs_human.is_(True),
                    WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES),
                )
                .order_by(WorkItem.created_at)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    keepers: dict[tuple[str, str, str, str], Any] = {}
    folded = 0
    for item in rows:
        if scenario_asset_of(item.correlation_key) is None or item.owner_agent_id is None:
            continue
        if queued_partner_task(item.payload):
            # A partner's card runs within its limits: never folded with another.
            continue
        scope = (str(item.user_id), str(item.owner_agent_id), str(item.workspace_id), str(item.correlation_key))
        keeper = keepers.get(scope)
        if keeper is None:
            keepers[scope] = item
            continue
        await _lock(db, str(item.correlation_key))
        _absorb(keeper, str(item.title or ""), item.payload, now)
        item.status = "cancelled"
        item.needs_human = False
        item.waits_for_user_id = None
        item.waits_for_group_ids = None
        item.completed_at = now
        item.result = FOLDED_RESULT.format(keeper=keeper.id)
        item.last_activity_at = now
        folded += 1
    return folded
