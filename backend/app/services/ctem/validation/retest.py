# SPDX-License-Identifier: Apache-2.0

"""The re-test of a case's finding on the platform that raised it (#6849).

One launch, decided in this order (:func:`decide`), each doubt refusing it:

1. the gates of the case cannot be read: refused;
2. one of them still waits, whatever the fleet's level is now: refused;
3. the newest answered one is about this very launch (platform, integration, finding, machines): an option
   that starts work launches it once, any other answer refuses it;
4. no answer covers it: it launches when the validation gate is lifted for the fleet that owns the case, else
   the decision is asked, on a card this module writes from the scope read on the platform.

The launch is claimed on the case before the platform is called, so two agents never start it twice, and a
launch whose answer never came is kept as unknown, never sent again. The result is read by :func:`watch`,
which raises ``ctem_case.validation_finished`` once and writes no verdict: the agent running the case does.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from app.services.ctem.core.validation_contract import (
    INCONCLUSIVE,
    RetestError,
    RetestLaunch,
    RetestResult,
    RetestScope,
    adapter_of,
    platform_of,
    platforms,
)
from app.services.ctem.decisions.validation_leads import LAUNCH_KEY
from app.services.ctem.validation.copy_simulation import CaseGate

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.integrations.validation_platforms import ValidationPlatform
    from app.models.ctem_case import CtemCase
    from app.models.ctem_signal import CtemSignal

logger = logging.getLogger(__name__)

GATE_KEY = "ctem.validation.non_readonly"
GATE_PREFIX = "ctem:validation:"
#: The option of the card that starts the re-test; the other one starts nothing.
RUN, DO_NOT_RUN = "run", "do_not_run"
PENDING = "pending"
#: What a history event of the case names a spent answer by.
SPENT = "validation-gate:"
#: Machines named on a card; the others are counted, and all of them are on the decision's payload.
CARD_ASSETS = 12
#: A run without a result after this long is inconclusive.
MAX_AGE = timedelta(hours=48)
#: Seconds between two reads of one run, and the most runs one pass reads.
CHECK_SECONDS = 300
MAX_RUNS_PER_PASS = 30
#: The event name the history and the event id carry.
RUN_FINISHED = "validation_run_finished"

UNREAD_GATE = "the validation gates of the case could not be read"
STILL_WAITING = "decision {item} of the case still waits for its answer"
DECLINED = "the person answered decision {item} without starting this re-test"
ALREADY_RUNNING = "a re-test of this finding is already running or waits for its result to be written ({ref})"


@dataclass(frozen=True)
class Wanted:
    """The launch asked: what an approval must name to cover it."""

    provider: str
    integration_id: str
    finding: str
    scope: RetestScope

    def payload(self) -> dict[str, Any]:
        """What the decision keeps of the launch it is asked for."""
        return {
            "provider": self.provider,
            "integration_id": self.integration_id,
            "finding": self.finding,
            "target": self.scope.target,
            "assets": list(self.scope.assets),
        }

    def covered_by(self, payload: object) -> bool:
        """Whether a decision's *payload* is about this very launch, its machines included."""
        asked = payload.get(LAUNCH_KEY) if isinstance(payload, Mapping) else None
        if not isinstance(asked, Mapping):
            return False
        same = all(asked.get(k) == getattr(self, k) for k in ("provider", "integration_id", "finding"))
        return same and _folded(asked.get("assets") or []) == _folded(self.scope.assets)


@dataclass(frozen=True)
class Decision:
    """Whether a launch may start: ``launch``, ``ask`` (file the decision) or neither (``refused``)."""

    launch: bool = False
    ask: bool = False
    refused: str = ""
    #: The decision a person approved it with, spent by the launch.
    item: str = ""


def _folded(names: Iterable[Any]) -> set[str]:
    return {" ".join(str(n).split()).casefold() for n in names if str(n or "").strip()}


def decide(gate: CaseGate | None, waits: bool, wanted: Wanted, spent: bool) -> Decision:
    """What the gates of a case say of *wanted* (pure).

    *waits*: whether the validation gate waits for the fleet that owns the case. *spent*: the newest
    answered decision already started a launch. Only :data:`RUN` starts it: the card names every machine, so
    an answer that asks for anything else approves nothing.
    """
    if gate is None:
        return Decision(refused=UNREAD_GATE)
    if gate.waiting is not None:
        return Decision(refused=STILL_WAITING.format(item=gate.waiting.id))
    answered = gate.answered
    if answered is not None and wanted.covered_by(answered.payload) and not spent:
        answer = answered.payload.get("answer") or {}
        if answer.get("option") == RUN:
            return Decision(launch=True, item=answered.id)
        return Decision(refused=DECLINED.format(item=answered.id))
    return Decision(ask=True) if waits else Decision(launch=True)


def beyond_case(assets: Iterable[str], known: Iterable[str]) -> list[str]:
    """The machines of a launch the case does not hold (pure)."""
    held = _folded(known)
    short = {name.split(".", 1)[0] for name in held}
    return [a for a in assets if a.casefold() not in held and a.casefold().split(".", 1)[0] not in short]


def _listed(names: Iterable[str]) -> str:
    rows = list(names)
    more = len(rows) - CARD_ASSETS
    return ", ".join(rows[:CARD_ASSETS]) + (f" and {more} more" if more > 0 else "")


def _in_case(count: int, beyond: list[str]) -> str:
    """What the case holds of the *count* machines of a launch, in a sentence of its own per count (pure)."""
    if count == 1:
        return "This machine is not in this case." if beyond else "This machine is in this case."
    if not beyond:
        return f"All {count} machines are in this case."
    if len(beyond) == count:
        return f"None of these {count} machines is in this case."
    if len(beyond) == 1:
        return f"1 of these {count} machines is not in this case: {beyond[0]}."
    return f"{len(beyond)} of these {count} machines are not in this case: {_listed(beyond)}."


def card(platform: ValidationPlatform, wanted: Wanted, what: str, beyond: list[str]) -> dict[str, Any]:
    """The decision card of a launch, written from its real scope (pure)."""
    from app.services.decision_ask import MAX_CONTEXT_CHARS, MAX_QUESTION_CHARS, fit

    count = len(wanted.scope.assets)
    where, these = (wanted.scope.assets[0], "this machine") if count == 1 else (f"{count} machines", "these machines")
    lines = [
        f"It runs {wanted.scope.target} on {_listed(wanted.scope.assets)}.",
        _in_case(count, beyond),
        f"The finding re-tested: {what}.",
    ]
    if platform.controls_only:
        lines.append("A pass proves that a control stops the attack, not that the weakness is fixed.")
    return {
        "question": fit(f"Start a re-test on {where} with {platform.label}?", MAX_QUESTION_CHARS),
        "context": fit(" ".join(lines), MAX_CONTEXT_CHARS),
        "options": [
            {
                "key": RUN,
                "label": "Start the re-test",
                "effect": f"{platform.label} attacks {these} once, now; the result is written on the case.",
            },
            {"key": DO_NOT_RUN, "label": "Do not start it", "effect": "Nothing runs; the case stays as it is."},
        ],
        "recommendation": RUN,
    }


# ── what a case can re-test ─────────────────────────────────────────────


async def case_signals(db: AsyncSession, case: CtemCase) -> list[CtemSignal]:
    """The signals of *case*, newest first."""
    from app.models.ctem_signal import CtemSignal

    rows = await db.execute(
        select(CtemSignal).where(CtemSignal.case_id == case.id).order_by(CtemSignal.last_seen_at.desc())
    )
    return list(rows.scalars().all())


def retestable(signals: Iterable[CtemSignal]) -> list[CtemSignal]:
    """The signals a validation platform raised and can re-test, one per finding (pure)."""
    known = {key for key, p in platforms().items() if not p.native}
    found: dict[str, CtemSignal] = {}
    for signal in signals:
        evidence = signal.evidence or {}
        if signal.source_provider in known and signal.source_external_id and evidence.get("integration_id"):
            found.setdefault(signal.source_external_id, signal)
    return list(found.values())


def known_assets(case: CtemCase, signals: Iterable[CtemSignal]) -> list[str]:
    """The machines *case* names, from its signals and its validations (pure)."""
    from app.services.ctem.assets.case_assets import attached_assets

    names = [str(a) for s in signals for a in (s.evidence or {}).get("assets") or [] if isinstance(a, str)]
    names += [str(row.get("name") or "") for row in attached_assets(case.validations)]
    return [n for n in dict.fromkeys(names) if n]


async def default_platform(db: AsyncSession) -> ValidationPlatform | None:
    """The native platform when it is connected: the default of every validation."""
    from app.models.integration import Integration

    native = next((p for p in platforms().values() if p.native), None)
    if native is None:
        return None
    row = await db.execute(
        select(Integration.id)
        .where(Integration.provider == native.provider, Integration.status == "connected")
        .limit(1)
    )
    return native if row.scalar_one_or_none() is not None else None


async def acting_token(
    db: AsyncSession, platform: ValidationPlatform, integration_id: str, *, agent_id: str, user_id: str
) -> str:
    """The credential the acting agent holds on *integration_id* with write access, for the acting person.

    :class:`RetestError` when the agent does not hold it, holds it read-only, or has the platform's launch
    tool withheld: a case never starts what the agent could not start itself. The account a source is read
    with is never used here.
    """
    from app.models.agent import Agent
    from app.services.integration_read_only import is_read_only_binding, read_only_integration_ids
    from app.services.integration_tools import _get_token, resolve_agent_integration_bindings

    agent = await db.get(Agent, uuid.UUID(agent_id))
    if agent is None:
        raise RetestError("the acting agent is unknown")
    held = await resolve_agent_integration_bindings(db, agent, user_id)
    if integration_id not in {str(v) for v in held.bindings.values()}:
        raise RetestError(f"this agent has no access to the {platform.label} integration of the finding")
    if is_read_only_binding(integration_id, read_only_integration_ids(agent, held.bindings)):
        raise RetestError(f"this agent may only read the {platform.label} integration of the finding")
    allowed = (getattr(agent, "integration_allowed_tools", None) or {}).get(platform.provider)
    if platform.launch_tool in (getattr(agent, "tool_deny_list", None) or []) or (
        allowed is not None and platform.launch_tool not in allowed
    ):
        raise RetestError(f"starting a {platform.label} test is withheld from this agent")
    token = str(await _get_token(db, integration_id, platform.provider, user_id=user_id) or "").strip()
    if not token:
        raise RetestError(f"the {platform.label} integration of the finding has no usable credential")
    return token


# ── the claim and the launch ────────────────────────────────────────────


def pending_run(case: CtemCase, provider: str, finding: str) -> dict[str, Any] | None:
    """The validation of *case* that re-tests *finding* and has no written result yet (pure)."""
    for entry in case.validations or []:
        run = entry.get("run") if isinstance(entry, dict) else None
        if (
            isinstance(run, Mapping)
            and entry.get("provider") == provider
            and entry.get("result") == PENDING
            and run.get("finding") == finding
        ):
            return entry
    return None


async def is_spent(db: AsyncSession, case: CtemCase, item: str) -> bool:
    """Whether the answer of decision *item* already started a launch of *case*."""
    from app.models.ctem_case import CtemCaseEvent

    found = await db.execute(
        select(CtemCaseEvent.id)
        .where(CtemCaseEvent.case_id == case.id, CtemCaseEvent.evidence == f"{SPENT}{item}")
        .limit(1)
    )
    return found.scalar_one_or_none() is not None


async def authorise(db: AsyncSession, case: CtemCase, wanted: Wanted) -> Decision:
    """:func:`decide` for *case*, its gates, its fleet's level and its spent answers read now."""
    from app.services.ctem.cases.case_asset_retire import autonomy_waits
    from app.services.ctem.validation import copy_simulation as gates

    gate = await gates.case_gate(str(case.id), "Re-test gate (#6849)", every_platform=True)
    spent = False
    if gate is not None and gate.answered is not None and wanted.covered_by(gate.answered.payload):
        spent = await is_spent(db, case, gate.answered.id)
    return decide(gate, await autonomy_waits(db, case, GATE_KEY), wanted, spent)


def claim(db: AsyncSession, case: CtemCase, wanted: Wanted, item: str, *, actor: str, now: datetime) -> str:
    """Write the launch on *case* before it is sent, its approval spent; the claim's reference. The caller commits."""
    from app.services.ctem.risks.case_events import case_event

    ref = f"launch-{uuid.uuid4()}"
    run = {
        "integration_id": wanted.integration_id,
        "finding": wanted.finding,
        "check": dict(wanted.scope.check),
        "launched_at": now.isoformat(),
        "state": "launching",
    }
    entry = {
        "provider": wanted.provider,
        "kind": "retest",
        "ref": ref,
        "result": PENDING,
        "at": now.isoformat(),
        "mitigation_only": False,
        "note": f"Starting {wanted.scope.target}",
        "run": run,
    }
    case.validations = [*(case.validations or []), entry][-50:]
    evidence = f"{SPENT}{item}" if item else f"{wanted.provider}:{ref}"
    db.add(
        case_event(case.id, actor, "note", now, reason=f"Re-test started: {wanted.scope.target}"[:500], evidence=evidence)
    )
    return ref


async def settle(
    db: AsyncSession,
    case: CtemCase,
    wanted: Wanted,
    claimed: str,
    launch: RetestLaunch,
    *,
    actor: str,
    now: datetime,
    events: Any = None,
) -> None:
    """Replace the claim by what the platform answered: a run, nothing, or a run nobody knows of."""
    from app.services.ctem.cases import validation_record
    from app.services.ctem.risks import case_events as ctem_case_events

    entry = next((v for v in case.validations or [] if isinstance(v, dict) and v.get("ref") == claimed), None)
    case.validations = [v for v in case.validations or [] if v is not entry]
    if launch.error and not launch.unknown:
        db.add(ctem_case_events.case_event(case.id, actor, "note", now, reason=f"Re-test not started: {launch.error}"[:500]))
        return
    run = {**((entry or {}).get("run") or {}), "state": "unknown" if launch.unknown else "running"}
    if launch.unknown:
        logger.warning("CTEM re-test %s on %s: start not confirmed: %s", claimed, wanted.provider, launch.error)
    platform = platform_of(wanted.provider)
    label = platform.label if platform else wanted.provider
    assets = wanted.scope.assets
    await validation_record.record_validation(
        db,
        case,
        provider=wanted.provider,
        kind="retest",
        ref=launch.ref or claimed,
        result=PENDING,
        note=(
            f"{label} did not confirm that {wanted.scope.target} started. Look in {label} whether it runs. "
            "XTM One does not send it a second time."
            if launch.unknown
            else f"Running {wanted.scope.target}"
        ),
        source_mode="active",
        scope="custom",
        asset_count=len(assets),
        scope_label=_listed(assets),
        run=run,
        actor=actor,
        actor_kind="agent",
        events=events,
        now=now,
    )


async def launch(token: str, platform: ValidationPlatform, scope: RetestScope) -> RetestLaunch:
    """Send the launch once; a crash of the call leaves its state unknown."""
    try:
        return await adapter_of(platform).launch(token, scope.check)
    except Exception as exc:
        logger.warning("CTEM re-test launch on %s: no answer", platform.provider, exc_info=True)
        return RetestLaunch(error=type(exc).__name__, unknown=True)


# ── the results ─────────────────────────────────────────────────────────


def awaited(case: CtemCase) -> list[dict[str, Any]]:
    """The runs of *case* whose result nobody reported yet (pure)."""
    out = []
    for entry in case.validations or []:
        run = entry.get("run") if isinstance(entry, dict) else None
        if isinstance(run, Mapping) and entry.get("result") == PENDING and not run.get("reported"):
            out.append(entry)
    return out


def expired(run: Mapping[str, Any], now: datetime) -> bool:
    """Whether a run has gone :data:`MAX_AGE` without a result (pure); a run without a date has."""
    try:
        return now - datetime.fromisoformat(str(run.get("launched_at"))) > MAX_AGE
    except (TypeError, ValueError):
        return True


async def read_result(db: AsyncSession, entry: Mapping[str, Any], now: datetime) -> RetestResult | None:
    """The result of the run *entry* waits on, ``None`` while it runs or cannot be read. Never raises."""
    from app.models.integration import Integration
    from app.services.integration_tools import _get_token

    run, platform = entry["run"], platform_of(entry.get("provider"))
    late = RetestResult(INCONCLUSIVE, "no result was read in time") if expired(run, now) else None
    if platform is None or platform.native or run.get("state") != "running":
        return late
    integration_id = str(run.get("integration_id") or "")
    try:
        integration = await db.get(Integration, uuid.UUID(integration_id))
        if integration is None:
            return late
        owner = str(integration.user_id) if integration.user_id else None
        token = await _get_token(db, integration_id, platform.provider, user_id=owner, integ=integration)
        found = await adapter_of(platform).result(
            str(token or ""),
            str(entry["ref"]),
            run.get("check") or {},
            finding=str(run.get("finding") or ""),
            integration_id=integration_id,
        )
    except Exception:
        logger.info("CTEM re-test %s on %s not read", entry.get("ref"), platform.provider, exc_info=True)
        return late
    return found or late


async def report(case_id: uuid.UUID, ref: str, provider: str, found: RetestResult, now: datetime) -> int:
    """Raise ``ctem_case.validation_finished`` for one finished run, once; how many events were raised."""
    from app.core.database import async_session
    from app.models.ctem_case import CtemCase
    from app.services.ctem.cases import openaev_events as case_events
    from app.services.ctem.cases.case_routing import stamp_owners
    from app.services.ctem.core.loop_stream import publish_case_updates
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem.risks.case_events import case_event
    from app.services.ctem.scoping.pending_events import case_data
    from app.services.platform_events import publish

    async with async_session() as db:
        case = (await db.execute(select(CtemCase).where(CtemCase.id == case_id).with_for_update())).scalar_one_or_none()
        entry = (
            next((e for e in awaited(case) if e["ref"] == ref and e["provider"] == provider), None) if case else None
        )
        if case is None or entry is None or not await case_events.first_move(case_id, ref, RUN_FINISHED):
            return 0
        run = {**entry["run"], "reported": found.result, "detail": found.detail[:300]}
        case.validations = [{**v, "run": run} if v is entry else v for v in case.validations or []]
        reason = f"Re-test finished, {found.result}: {found.detail}"[:500]
        evidence = f"{provider}:{ref}"[:300]
        db.add(
            case_event(
                case.id,
                SYSTEM_ACTOR,
                case_events.HISTORY_KIND,
                now,
                to_value=RUN_FINISHED,
                evidence=evidence,
                reason=reason,
            )
        )
        validation = {
            "provider": provider,
            "integration_id": run.get("integration_id"),
            "ref": ref,
            "result": found.result,
            "detail": run["detail"],
        }
        data = {**case_data(case), "validation": validation}
        event_id = case_events.event_id(case, RUN_FINISHED, {"resource_id": ref, "occurrence": RUN_FINISHED})
        demo = {str(case.id)} if getattr(case, "demo", False) else None
        await db.commit()
    pending = [(case_events.CASE_VALIDATION_FINISHED, data, event_id)]
    await publish_case_updates(case_events.case_frames(pending, now, demo))
    await stamp_owners([data])
    return int(bool(await publish(case_events.CASE_VALIDATION_FINISHED, data, event_id=event_id)))


async def _due(ref: str) -> bool:
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        return bool(await client.set(f"ctem:retest-watch:{ref}", "1", nx=True, ex=CHECK_SECONDS))
    except Exception:  # no Redis: read it, the report itself is raised once
        return True


async def watch(deadline: float) -> dict[str, int]:
    """Read the runs the cases wait on and report the finished ones; the counts. Stops at *deadline*."""
    from app.core.config import settings
    from app.core.database import async_session
    from app.models.ctem_case import CtemCase
    from app.services.ctem.cases.openaev_events import WAITING_STATES

    counts = {"runs": 0, "read": 0, "finished": 0}
    if settings.is_copilot_like:
        return counts
    async with async_session() as db:
        rows = await db.execute(
            select(CtemCase)
            .where(CtemCase.state.in_(WAITING_STATES), CtemCase.demo.is_(False) | CtemCase.demo_live.is_(True))
            .order_by(CtemCase.updated_at.desc())
        )
        waiting = [(case.id, entry) for case in rows.scalars().all() for entry in awaited(case)]
        counts["runs"] = len(waiting)
        for case_id, entry in waiting:
            if counts["read"] >= MAX_RUNS_PER_PASS or time.monotonic() >= deadline:
                break
            if not await _due(str(entry["ref"])):
                continue
            counts["read"] += 1
            now = datetime.now(UTC)
            found = await read_result(db, entry, now)
            if found is not None:
                await report(case_id, str(entry["ref"]), str(entry["provider"]), found, now)
                counts["finished"] += 1
    return counts
