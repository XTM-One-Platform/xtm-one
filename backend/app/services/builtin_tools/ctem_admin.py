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

"""The CTEM administrator tools (#2830): run the loop end to end from an agent.

Five functions of the ``ctem`` group, each the agent side of an administrator
route of ``api/v1/ctem-signals`` (or of the resync step for a pass), with the
route's gate re-read at each call: the person the turn or run acts for must be
an administrator, else nothing is read or changed.

- ``get_ctem_signal_purge``: ``GET /ctem-signals/purge`` (counts, resync routes
  and default windows, the running or last job).
- ``purge_ctem_signals``: ``POST /ctem-signals/purge`` (confirmation word,
  ``resync``, ``resync_windows``, ``resync_sources``); ``always_ask``: every call
  waits for a person, as the other destructive tools; the job audits itself.
- ``resume_ctem_signal_resync``: ``POST /ctem-signals/purge/resume-resync``
  (#3058): only the resync step of the last failed job, on the routes it did not
  finish; deletes nothing; ``always_ask`` as the purge.
  With ``routes`` instead of ``job_id`` it is ``POST /ctem-signals/resync``
  (#3217): those routes replayed now with no purge, so the signals already
  recorded are decided again after a fix; deletes nothing.
- ``run_ctem_pass``: one scheduled pass now (``signal_resync.resync_passes``
  for one name), refused while a purge job runs; it answers the profile settings
  the pass runs with, and ``dry_run`` answers them alone (#3059).
- ``evaluate_ctem_signals``: ``POST /ctem-signals/evaluate`` (one page under a
  deadline, ``state``, ``limit``, ``cursor``: #2882) or
  ``POST /ctem-signals/{id}/evaluate``.
- ``count_ctem_signals``: the signals counted by trigger path, state, gate
  ``reason_code``, source or the hour of the latest decision, no rows
  (``signals.count_signals``). Since #4500 ``recorded_since`` filters on
  the creation time the ``recorded_*`` buckets read (``since`` stays the last
  sighting, which moves), and the answer names the time each filter and bucket
  reads (``time_basis``).
- ``get_ctem_pass_outcomes``: the last outcome of each scheduled pass, read
  only (#3042): what ``run_ctem_pass`` answers, without running one; since
  #3059 also each pass's last run (``ctem_pass_runs``: start, end, duration,
  settings, trigger, state, ``interrupted`` when a restart cut it), the lookup
  retry and new-signal recheck passes included; since #4236 ``name``,
  ``since``, ``until`` and ``limit`` add the finished runs of a window
  (``history``), newest first; without them the answer is unchanged.
- ``repair_ctem_signals`` (#4249): the one-off attack-surface repairs,
  ``POST /ctem-signals/attack-surface/repair-rolled-back-case-opened`` (``kind``
  ``rolled_back_case_opened``, #4204) and ``POST
  /ctem-signals/attack-surface/repair-new-hosts`` (``new_hosts``, #1498), through
  the same service functions; ``dry_run`` is true unless the call says false.
  Since #4295 also ``case_asset_aliases``: the open cases whose signals name one
  inventory asset under two names (record name and hostname), counted as
  ``cases_folded_at_read`` (nothing is stored, ``stored_changes`` 0); on apply
  their cached case views refreshed (``view_cache_refreshed``, a generation
  bump: the next read rebuilds folded, nothing removed) and a ``post_check``
  of the fold (#4351).
- ``get_ctem_pass_outcomes`` with ``inbox`` (#4281): what waits in the signal
  inbox, read only (``ctem_signal_inbox_metrics``): counts by provider,
  integration, event key, attempts or age bucket with the oldest and newest per
  group, accepted and settled per minute, the estimated drain time, the
  deferral reason, and the first deliveries of the claim order (``head``, no
  payload). Without it the answer carries ``signal_inbox``, the short reading.
  Since #7273 ``inbox="dead_letters"`` lists the deliveries kept out of the drain
  past an attempt cap (``signal_inbox.dead_letters``, ``limit`` rows, no
  payload, the error through ``readable_error``) and every other ``inbox``
  reading carries their count (``dead_lettered``, ``null`` when unread).
- ``run_ctem_findings_reader`` (#5342): ``POST /exposure-findings/intake/{integration_id}/read-now``,
  the findings read of one code findings source integration started now (``code_findings_sync.start_read_now``);
  a write; refused with the running job while a read of that provider runs.

XTM One mode only (the group is). Design: ``dev-docs/ctem-signals.md``.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects

from ._shared import logger

PURGE_READ_TOOL = "get_ctem_signal_purge"
PURGE_TOOL = "purge_ctem_signals"
RESUME_RESYNC_TOOL = "resume_ctem_signal_resync"
RUN_PASS_TOOL = "run_ctem_pass"  # noqa: S105 - a tool name, not a password
EVALUATE_TOOL = "evaluate_ctem_signals"
COUNT_TOOL = "count_ctem_signals"
PASS_OUTCOMES_TOOL = "get_ctem_pass_outcomes"  # noqa: S105 - a tool name, not a password
TICKET_PRIORITIES_TOOL = "ctem_ticket_priorities"
REPAIR_TOOL = "repair_ctem_signals"
FINDINGS_READER_TOOL = "run_ctem_findings_reader"
#: #6880: what a count that ran past the statement timeout answers, apart from a read error.
COUNT_TIMED_OUT = (
    "Error: the signals count timed out; narrow it with state, trigger_path, source_provider, since or "
    "recorded_since, or retry. Say so; do not guess the counts."
)
#: The time each filter and bucket of ``count_ctem_signals`` reads (#4500), echoed in the answer.
COUNT_TIME_BASIS: dict[str, str] = {
    "since": "last_seen_at: the latest sighting, moves forward on every re-sighting",
    "recorded_since, recorded_hour, recorded_day": "created_at: when the signal was recorded, UTC",
    "decided_since, decided_hour": "decision.decided_at: the latest gate decision, UTC",
}
#: The deliveries of the claim order the inbox read answers (#4281).
INBOX_HEAD = 10
#: #7273: the ``inbox`` value that lists the dead-lettered deliveries, read alone, and its default rows.
INBOX_DEAD_LETTERS = "dead_letters"
DEAD_LETTERS_LIMIT = 50
DEAD_LETTERS_NOTE = (
    "kept out of the drain, never deleted; last_error is the first line of the error, values and credentials "
    "masked; an administrator reads it whole and replays a delivery on the REST route "
    "/api/v1/ctem-signals/signal-inbox/dead-letters"
)
DEAD_LETTERED_UNKNOWN = "the dead-lettered count could not be read: it is unknown, not 0"
DEAD_LETTERED_APART = "dead-lettered deliveries are not in total, rows or head; inbox=dead_letters lists them"
CTEM_ADMIN_TOOL_NAMES: tuple[str, ...] = (
    PURGE_READ_TOOL,
    PURGE_TOOL,
    RUN_PASS_TOOL,
    EVALUATE_TOOL,
    COUNT_TOOL,
    PASS_OUTCOMES_TOOL,
    RESUME_RESYNC_TOOL,
    TICKET_PRIORITIES_TOOL,
    REPAIR_TOOL,
    FINDINGS_READER_TOOL,
)
_SOURCE = "builtin:ctem"
#: The passes ``run_ctem_pass`` runs: the resync's names, then the words a person uses for them.
PASSES: tuple[str, ...] = ("attack_surface", "evidence_health", "inventory_staleness")
#: Not a scheduled pass: the one-off baseline re-raise of the attack surface (#2969, #3079),
#: run by ``run_ctem_pass`` as the REST route runs it (``dry_run`` answers the hosts).
RERAISE = "attack_surface_reraise"
SEVERITIES: tuple[str, ...] = ("P1", "P2", "P3")
PASS_ALIASES: dict[str, str] = {"inside_state": "inventory_staleness"}
#: The repairs ``repair_ctem_signals`` runs (#4249), each the service function of its REST route.
#: #4282: ``split_family_keys`` merges the (CVE, family) signals a range suffix split.
REPAIR_KINDS: tuple[str, ...] = (
    "rolled_back_case_opened",
    "new_hosts",
    "case_asset_aliases",
    "split_family_keys",
)
NOT_ADMIN = (
    "Refused: this CTEM tool is for an administrator, as its REST route, and the person this "
    "turn acts for is not one. Nothing was read or changed."
)
PURGE_RUNNING = "Refused: a purge of the signals is running; wait for it to end (get_ctem_signal_purge). Nothing ran."
OUTCOMES_NOTE = (
    "null: no outcome kept (never ran, or older than 30 days); an outcome is kept only from the build "
    "carrying #3046, a run (runs) only from the build carrying #3059; a run interrupted was cut by a restart"
)
#: The runs ``get_ctem_pass_outcomes`` answers per pass in a window (#4236), and their ceiling.
HISTORY_LIMIT = 20
HISTORY_LIMIT_MAX = 200
#: #4414: the runs answered for one named pass when no window is given, so the answer stays small.
NAMED_HISTORY_LIMIT = 5
HISTORY_NOTE = (
    "history: finished runs started in the window, newest first, kept 30 days (last 500 per pass) from the "
    "build carrying #4236; a run cut by a restart enters it as interrupted at the next start of its pass; "
    "truncated names the passes whose window holds more than limit"
)


def _dump(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)


def _uuid(value: object) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value).strip()) if value else None
    except ValueError:
        return None


async def purge_running() -> bool:
    """Whether a purge job runs now: its status reads ``running`` or signal intake is paused."""
    from app.services.ctem.cases import intake_pause
    from app.services.ctem.scheduling import signal_purge as purge

    status = await purge.read_status()
    return bool((status or {}).get("state") == "running" or await intake_pause.intake_paused())


async def pass_outcomes(db: Any, organization_id: uuid.UUID) -> dict[str, Any]:
    """The last outcome of each scheduled pass (#3042), read only; ``None`` for a pass with none kept.

    The attack surface from its latest committed pass record; the inventory evaluation and the
    evidence health pass from the outcome each keeps after a run (30 days). ``runs`` (#3059): the
    last run of every pass of ``pass_runs.PASS_NAMES``, the lookup retry and new-signal
    recheck passes included. ``signal_inbox_depth`` (#4172): the verified deliveries waiting in the
    signal inbox (``None`` when it cannot be read), beside the inbox pass's last run;
    ``signal_inbox_dead_lettered`` (#4280): the deliveries kept out of the drain past an attempt cap.
    ``signal_inbox`` (#4281): the top providers and event keys waiting, the oldest age, accepted and
    settled per minute, the estimated drain time and the reason the last pass left deliveries waiting.
    """
    from app.services import pir_desk_case_fold
    from app.services.ctem.cases import inventory_staleness as ctem_inventory_staleness
    from app.services.ctem.reporting import signal_inbox_metrics as ctem_signal_inbox_metrics
    from app.services.ctem.scheduling import pass_runs as ctem_pass_runs
    from app.services.ctem.signals import signal_inbox as ctem_signal_inbox
    from app.services.ctem.sources import evidence_health as ctem_evidence_health

    depth = await ctem_signal_inbox.depth()
    return {
        "attack_surface": await _surface_outcome(db, organization_id),
        "inventory_staleness": await ctem_inventory_staleness.last_outcome(),
        "evidence_health": await ctem_evidence_health.last_outcome(),
        "runs": await ctem_pass_runs.read_all(),
        "signal_inbox_depth": depth,
        # #4280: deliveries past an attempt cap, kept out of the drain and replayable, never deleted.
        "signal_inbox_dead_lettered": await ctem_signal_inbox.dead_letter_count(),
        # #4281: what waits (top provider and event key), the oldest age, the rates, the drain estimate.
        "signal_inbox": await ctem_signal_inbox_metrics.summary(depth),
        # #4703: every pass of the background loop, tracked or not, with its budget and cancellations.
        "cancellable": await cancellable_passes(),
        # #5122: the PIR desk case fold's last report (boot or periodic) and whether its marker is written.
        "pir_desk_case_fold": await pir_desk_case_fold.last_report(),
    }


#: #4703: what a pass of the background loop that keeps no run history answers by name.
NOT_TRACKED_NOTE = (
    "not tracked: this pass keeps no run history (start, duration, counts); its budget and the cancellations "
    "of the rolling hour are answered, its counts are in the platform log"
)


def resolve_pass_name(name: str) -> str | None:
    """#4703: the pass id *name* designates (an id, or a display name as ``get_fleet_health`` writes it); ``None``."""
    from app.services.ctem.scheduling import background_passes as ctem_background_passes
    from app.services.ctem.scheduling import pass_runs as ctem_pass_runs

    wanted = (name or "").strip()
    if wanted in ctem_pass_runs.PASS_NAMES:
        return wanted
    ids = ctem_background_passes.pass_ids()
    if wanted in ids:
        return wanted
    by_display = {display: pass_id for pass_id, display in ids.items()}
    return by_display.get(wanted) or by_display.get(wanted.lower())


async def cancellable_passes(only: str | None = None) -> dict[str, dict[str, Any]]:
    """#4703: every pass of the background loop (each one ``get_fleet_health`` can report ``ctem_pass_cancelled``
    for), by id: its display name, whether its runs are tracked, its budget and grace, and its cancellations
    of the rolling hour (``None`` when none); *only* keeps one id."""
    from app.services.ctem.scheduling import background_passes as passes
    from app.services.ctem.scheduling import pass_budget
    from app.services.ctem.scheduling import pass_runs as ctem_pass_runs

    ids = {k: v for k, v in passes.pass_ids().items() if only is None or k == only}
    cancelled = await passes.cancelled_passes(tuple(ids.values()))
    return {
        pass_id: {
            "display_name": display,
            "tracked": pass_id in ctem_pass_runs.PASS_NAMES,
            "budget_seconds": passes.pass_budget(display),
            "grace_seconds": pass_budget.PASS_GRACE_SECONDS,
            "cancelled_last_hour": cancelled.get(display),
        }
        for pass_id, display in ids.items()
    }


async def _surface_outcome(db: Any, organization_id: uuid.UUID) -> dict[str, Any]:
    """The attack surface's latest committed pass record without its coverage, or why it never ran."""
    from app.services.ctem.surface import attack_surface as ctem_attack_surface

    latest = await ctem_attack_surface.list_passes(db, organization_id, limit=1)
    if latest:
        surface = ctem_attack_surface.pass_to_dict(latest[0])
        surface.pop("coverage", None)
        return surface
    return {"never_run": await ctem_attack_surface.why_no_pass(db, organization_id)}


async def named_pass_outcome(db: Any, organization_id: uuid.UUID, name: str) -> dict[str, Any]:
    """#4414: pass *name* alone (a name of ``pass_runs.PASS_NAMES``): its last run, and the
    outcome or inbox figures only that pass keeps; never the other passes."""
    from app.services.ctem.cases import inventory_staleness as ctem_inventory_staleness
    from app.services.ctem.core import pass_records
    from app.services.ctem.reporting import signal_inbox_metrics as ctem_signal_inbox_metrics
    from app.services.ctem.signals import signal_inbox as ctem_signal_inbox
    from app.services.ctem.sources import evidence_health as ctem_evidence_health

    answer: dict[str, Any] = {"run": await pass_records.read(name)}
    # #4703: its budget and the cancellations of the rolling hour, as get_fleet_health counts them.
    answer.update((await cancellable_passes(name)).get(name) or {})
    if name == "attack_surface":
        answer["outcome"] = await _surface_outcome(db, organization_id)
    elif name == "inventory_staleness":
        answer["outcome"] = await ctem_inventory_staleness.last_outcome()
    elif name == "evidence_health":
        answer["outcome"] = await ctem_evidence_health.last_outcome()
    elif name == "signal_inbox":
        depth = await ctem_signal_inbox.depth()
        answer["signal_inbox_depth"] = depth
        answer["signal_inbox_dead_lettered"] = await ctem_signal_inbox.dead_letter_count()
        answer["signal_inbox"] = await ctem_signal_inbox_metrics.summary(depth)
    return answer


async def ticket_priority_view(db: Any, target: Any) -> dict[str, Any]:
    """The priority map of one ticket behaviour an agent reads (#3079, #5258): the stored map, the program
    defaults of the provider, and the priority names its project offers (``None``: not read); the provider
    specifics live in ``ticketing.priority_options`` (invariant 18)."""
    from app.services.ctem.ticketing import ticketing

    sync = getattr(target, "sync", None)
    answer: dict[str, Any] = {
        "behavior": getattr(target, "id", "") or "default",
        "integration": (getattr(target, "integration", "") or "").strip(),
        "project": (getattr(target, "project", "") or "").strip(),
        "priority_map": dict(getattr(sync, "priority_map", {}) or {}),
    }
    if not answer["integration"]:
        answer["connected"] = False
        answer["reason"] = ticketing.NOT_CONNECTED
        return answer
    adapter = await ticketing.adapter_for(db, target=target)
    if isinstance(adapter, str):
        answer["reason"] = adapter
        return answer
    answer.update(await ticketing.priority_options(adapter, sync))
    return answer


async def pass_history(name: str, since: Any, until: Any, limit: Any) -> dict[str, Any]:
    """The finished runs of pass *name* (every pass when blank) started in the window (#4236)."""
    from app.services.ctem.core import pass_records
    from app.services.ctem.scheduling import pass_runs as ctem_pass_runs

    try:
        bound = min(max(int(limit), 1), HISTORY_LIMIT_MAX)
    except (TypeError, ValueError):
        bound = HISTORY_LIMIT
    history: dict[str, list[dict[str, Any]]] = {}
    truncated: list[str] = []
    for each in (name,) if name else ctem_pass_runs.PASS_NAMES:
        runs, more = await pass_records.history(each, since, until, bound)
        history[each] = runs
        if more:
            truncated.append(each)
    return {"history": history, "truncated": truncated, "history_note": HISTORY_NOTE}


def build_ctem_admin_tools(*, user_id: str) -> tuple[list[ToolDefinition], CallableToolExecutor]:
    """The administrator functions, acting for *user_id*; the admin gate is re-read at each call."""
    scope = _uuid(user_id)

    async def _admin(db: Any) -> tuple[Any, uuid.UUID | None, str]:
        """The acting administrator and the organization, or the fact that stops the call."""
        from app.models.user import User
        from app.services.organizations import get_primary

        user = await db.get(User, scope) if scope else None
        if user is None or not getattr(user, "is_admin", False):
            return None, None, NOT_ADMIN
        primary = await get_primary(db)
        if primary is None:
            return user, None, "No organization is set up yet: there is nothing to read or run."
        return user, primary.id, ""

    async def _purge_read() -> str:
        from app.core.database import async_session
        from app.services.ctem.scheduling import signal_purge as purge
        from app.services.ctem.scheduling import signal_resync as resync

        try:
            async with async_session() as db:
                _user, _org, fact = await _admin(db)
                if fact:
                    return fact
                counts = await purge.counts(db)
                artifact_counts = await purge.read_artifact_counts(db)
            job = await purge.read_status()
            return _dump(
                {
                    "counts": counts,
                    "artifact_counts": artifact_counts,
                    "confirm_word": purge.CONFIRM_WORD,
                    "resync_routes": resync.describe_windows(),
                    "resync_max_days": resync.MAX_WINDOW_DAYS,
                    "resync_units": list(resync.UNITS),
                    "job": job,
                    # #3058: whether the last job's cut resync can be resumed, and on which routes.
                    "resume": purge.resume_view(job),
                }
            )
        except Exception:
            logger.warning("CTEM purge read failed", exc_info=True)
            return "Error: the purge state could not be read right now. Say so; do not guess it."

    async def _purge(
        confirm: str = "",
        resync: bool = False,
        resync_windows: dict[str, Any] | None = None,
        resync_sources: dict[str, Any] | None = None,
        module_artifacts: str = "keep",
        keep_manual: bool = True,
    ) -> str:
        from app.core.database import async_session
        from app.services.ctem.cases import case_artifacts as ctem_case_artifacts
        from app.services.ctem.scheduling import signal_purge as purge
        from app.services.ctem.scheduling import signal_resync as ctem_signal_resync

        try:
            async with async_session() as db:
                user, _org, fact = await _admin(db)
                if fact:
                    return fact
                actor = SimpleNamespace(id=user.id, email=getattr(user, "email", None))
        except Exception:
            logger.warning("CTEM purge: the acting person could not be read", exc_info=True)
            return "Error: the purge could not be started right now. Say so; nothing was deleted."
        if str(confirm or "").strip() != purge.CONFIRM_WORD:
            return f"Refused: confirm must be {purge.CONFIRM_WORD}. Nothing was deleted."
        mode = str(module_artifacts or ctem_case_artifacts.KEEP).strip()
        if mode not in ctem_case_artifacts.MODES:
            return "Refused: module_artifacts is keep or remove. Nothing was deleted."
        windows: dict[str, int | None] | None = None
        planned: dict[str, Any] = {}
        try:
            if resync and resync_sources is not None:
                planned = ctem_signal_resync.plan(resync_windows, resync_sources)
                windows = planned["windows"]
            elif resync:
                windows = ctem_signal_resync.validate_windows(resync_windows)
        except ctem_signal_resync.WindowError as exc:
            return f"Refused: {exc}. Nothing was deleted."
        try:
            job = await purge.start(
                actor,
                resync=bool(resync),
                windows=windows,
                spans=planned.get("spans"),
                skip=planned.get("skip"),
                module_artifacts=mode,
                keep_manual=bool(keep_manual),
            )
        except purge.PurgeBusyError as exc:
            return f"Refused: {exc} Nothing was deleted."
        except Exception:
            logger.warning("CTEM purge start failed", exc_info=True)
            return "Error: the purge could not be started right now. Say so; nothing was deleted."
        return _dump({"job": job, "follow": f"{PURGE_READ_TOOL} answers the job until its state is no longer running."})

    async def _resume_resync(
        job_id: str = "",
        confirm: str = "",
        routes: list[str] | None = None,
        sources: dict[str, Any] | None = None,
    ) -> str:
        if routes:
            return await _routes_resync(list(routes), confirm, sources)
        from app.core.database import async_session
        from app.services.ctem.scheduling import signal_purge as purge

        try:
            async with async_session() as db:
                user, _org, fact = await _admin(db)
                if fact:
                    return fact
                actor = SimpleNamespace(id=user.id, email=getattr(user, "email", None))
        except Exception:
            logger.warning("CTEM resync resume: the acting person could not be read", exc_info=True)
            return "Error: the resync could not be resumed right now. Say so; nothing ran."
        if str(confirm or "").strip() != purge.RESUME_CONFIRM_WORD:
            return f"Refused: confirm must be {purge.RESUME_CONFIRM_WORD}. Nothing ran."
        try:
            job = await purge.resume_resync(actor, str(job_id or ""))
        except purge.ResumeRefusedError as exc:
            return f"Refused: {exc} Nothing ran."
        except Exception:
            logger.warning("CTEM resync resume failed to start", exc_info=True)
            return "Error: the resync could not be resumed right now. Say so; nothing ran."
        return _dump({"job": job, "follow": f"{PURGE_READ_TOOL} answers the job until its state is no longer running."})

    async def _routes_resync(routes: list[str], confirm: str, sources: dict[str, Any] | None = None) -> str:
        from app.core.database import async_session
        from app.services.ctem.scheduling import signal_purge as purge
        from app.services.ctem.scheduling import signal_resync as ctem_signal_resync

        try:
            async with async_session() as db:
                user, _org, fact = await _admin(db)
                if fact:
                    return fact
                actor = SimpleNamespace(id=user.id, email=getattr(user, "email", None))
        except Exception:
            logger.warning("CTEM routes resync: the acting person could not be read", exc_info=True)
            return "Error: the resync could not be started right now. Say so; nothing ran."
        if str(confirm or "").strip() != purge.RESYNC_CONFIRM_WORD:
            return f"Refused: confirm must be {purge.RESYNC_CONFIRM_WORD}. Nothing ran."
        try:
            # #4290: the windows of the chosen routes, as the REST route takes them; defaults without.
            planned = purge.routes_plan(routes, sources if isinstance(sources, dict) else None)
        except ctem_signal_resync.WindowError as exc:
            return f"Refused: {exc}. Nothing ran."
        try:
            job = await purge.start_routes_resync(actor, planned)
        except purge.ResyncRefusedError as exc:
            return f"Refused: {exc} Nothing ran."
        except Exception:
            logger.warning("CTEM routes resync failed to start", exc_info=True)
            return "Error: the resync could not be started right now. Say so; nothing ran."
        return _dump({"job": job, "follow": f"{PURGE_READ_TOOL} answers the job until its state is no longer running."})

    async def _run_pass(name: str = "", dry_run: bool = False, offset: int = 0) -> str:
        from app.core.database import async_session
        from app.services.ctem.cases import inventory_staleness as ctem_inventory_staleness
        from app.services.ctem.core import pass_records
        from app.services.ctem.scheduling import attack_surface_pass, evidence_health_pass, inventory_staleness_pass
        from app.services.ctem.scheduling import pass_runs as ctem_pass_runs
        from app.services.ctem.scheduling.signal_resync import pass_outcome
        from app.services.ctem.sources import evidence_health as ctem_evidence_health
        from app.services.ctem.surface import attack_surface as ctem_attack_surface

        wanted = PASS_ALIASES.get(str(name or "").strip(), str(name or "").strip())
        if wanted == RERAISE:
            return await _reraise(bool(dry_run), offset)
        if wanted not in PASSES:
            return f"Refused: name is one of {', '.join((*PASSES, RERAISE, *PASS_ALIASES))}. Nothing ran."
        release, scheduled_pass = {
            "attack_surface": (ctem_attack_surface.release_pass_slot, attack_surface_pass.scheduled_pass),
            "evidence_health": (ctem_evidence_health.release_pass_slot, evidence_health_pass.scheduled_pass),
            "inventory_staleness": (
                ctem_inventory_staleness.release_pass_slot,
                inventory_staleness_pass.scheduled_pass,
            ),
        }[wanted]
        try:
            async with async_session() as db:
                _user, _org, fact = await _admin(db)
                if fact:
                    return fact
                # #3059: the profile is the source of truth; the settings are answered, never taken.
                try:
                    settings: dict[str, Any] | None = await ctem_pass_runs.pass_settings(db, wanted)
                except Exception:
                    logger.warning("CTEM pass %s: its settings could not be read", wanted, exc_info=True)
                    settings = None
            if dry_run and settings is None:
                return "Error: the pass settings could not be read right now. Say so; nothing ran."
            if dry_run:
                return _dump({"pass": wanted, "dry_run": True, "settings": settings, "ran": False})
            if await purge_running():
                return PURGE_RUNNING
            # As the purge resync does: the cadence slot is given back so the pass runs now.
            await release()
            async with async_session() as db:
                try:
                    with ctem_pass_runs.triggered_by("run_ctem_pass"):
                        outcome = pass_outcome(await scheduled_pass(db))
                except Exception as exc:
                    await db.rollback()
                    logger.warning("CTEM pass %s failed", wanted, exc_info=True)
                    outcome = {"recorded": 0, "error": f"{type(exc).__name__}: {exc}"[:300]}
            run = await pass_records.read(wanted)
            return _dump({"pass": wanted, "settings": settings, **outcome, "run": run})
        except Exception:
            logger.warning("CTEM pass %s could not run", wanted, exc_info=True)
            return "Error: the pass could not run right now. Say so; do not guess its outcome."

    async def _reraise(dry_run: bool, offset: Any = 0) -> str:
        """``POST /ctem-signals/attack-surface/reraise-baseline`` for an agent (#3079)."""
        from app.core.database import async_session
        from app.services.ctem.cases import case_publish
        from app.services.ctem.surface import attack_surface as ctem_attack_surface

        if not dry_run and await purge_running():
            return PURGE_RUNNING
        try:
            async with async_session() as db:
                _user, org_id, fact = await _admin(db)
                if fact or org_id is None:
                    return fact or NOT_ADMIN
                try:
                    start = max(int(offset or 0), 0)
                except (TypeError, ValueError):
                    start = 0
                result = await ctem_attack_surface.reraise_baseline(db, org_id, dry_run=dry_run, offset=start)
                await db.commit()
        except Exception:
            logger.warning("CTEM attack-surface re-raise failed", exc_info=True)
            return "Error: the re-raise could not run right now. Say so; do not guess its outcome."
        pending = result.pop("pending", None)
        if pending is not None:
            await case_publish.publish_pending(pending)
        return _dump({"pass": RERAISE, **result})

    async def _findings_reader(integration_id: str = "") -> str:
        """``POST /exposure-findings/intake/{integration_id}/read-now`` for an agent (#5342)."""
        from app.core.database import async_session
        from app.services.ctem.sources import code_findings_sync as code_sync

        wanted = _uuid(str(integration_id or "").strip())
        if wanted is None:
            return "Refused: integration_id is the id of a code findings source integration. Nothing ran."
        try:
            async with async_session() as db:
                user, _org, fact = await _admin(db)
                if fact:
                    return fact
                job = await code_sync.start_read_now(
                    db, wanted, trigger=FINDINGS_READER_TOOL, actor=str(getattr(user, "id", ""))
                )
        except code_sync.ReadNowRefusedError as exc:
            return _dump({"refused": exc.message, "running_job": exc.job, "ran": False})
        except Exception:
            logger.warning("CTEM findings read-now could not start", exc_info=True)
            return "Error: the findings read could not start right now. Say so; nothing ran."
        return _dump(
            {
                "job": job,
                "follow": "The run lands on the integration's Sources row (last read) when the read ends.",
            }
        )

    async def _ticket_priorities(priority_map: dict[str, Any] | None = None, behavior: str = "default") -> str:
        """Read one ticket behaviour's priority map, its defaults and the project's priorities; set it when given."""
        from app.core.database import async_session
        from app.services.ctem.ticketing import ticket_behaviors as tb
        from app.services.ctem.ticketing import ticketing

        wanted: dict[str, str] | None = None
        if priority_map is not None:
            if not isinstance(priority_map, dict):
                return "Refused: priority_map is an object {P1|P2|P3: name}. Nothing changed."
            unknown = sorted(set(priority_map) - set(SEVERITIES))
            if unknown:
                return f"Refused: priority_map keys are {', '.join(SEVERITIES)}, not {', '.join(unknown)}. Nothing changed."
            wanted = {k: str(v or "").strip() for k, v in priority_map.items() if str(v or "").strip()}
        try:
            async with async_session() as db:
                user, org_id, fact = await _admin(db)
                if fact or org_id is None:
                    return fact or "Refused: no organization yet. Nothing changed."
                behaviors = tb.of_rows(await tb.rows(db, org_id))
                target = behaviors.by_id(str(behavior or "default").strip()) or next(
                    (b for b in behaviors.all() if str(b.row_id) == str(behavior).strip()), None
                )
                if target is None:
                    known = ", ".join(b.id for b in behaviors.all()) or "none"
                    return f"Refused: no ticket behavior {behavior!r} (one of {known}). Nothing changed."
                saved_revision = None
                if wanted is not None:
                    if not target.configured or target.row_id is None:
                        return f"Refused: {ticketing.NOT_CONNECTED}. Nothing changed."
                    row = await tb.get(db, org_id, target.row_id)
                    fields = tb.fields_of(row)
                    fields.sync = fields.sync.model_copy(update={"priority_map": wanted})
                    problem = await ticketing.target_problem(db, fields)
                    if problem:
                        return f"Refused: {problem.get('message') or problem}. Nothing changed."
                    row = await tb.update(db, org_id, target.row_id, fields, author_user_id=user.id)
                    await db.commit()
                    saved_revision = row.revision
                    target = tb.of_rows(await tb.rows(db, org_id)).by_id(target.id) or target
                answer = await ticket_priority_view(db, target)
        except tb.BehaviorError as exc:
            return f"Refused: {exc.message} Nothing changed."
        except ValueError as exc:
            return f"Refused: {exc}. Nothing changed."
        except Exception:
            logger.warning("CTEM ticket priorities failed", exc_info=True)
            return "Error: the ticket priorities could not be read or saved right now. Say so; do not guess them."
        if saved_revision is not None:
            answer["saved_revision"] = saved_revision
        return _dump(answer)

    async def _evaluate(signal_id: str = "", state: str = "", limit: int = 0, cursor: str = "") -> str:
        from app.core.database import async_session
        from app.services.ctem.cases import case_publish
        from app.services.ctem.scoping import pending_events
        from app.services.ctem.scoping import scope_gate_store as scope_gate
        from app.services.ctem.signals import signals

        sid = _uuid(signal_id)
        if signal_id and sid is None:
            return "Refused: signal_id is not a UUID. Nothing was evaluated."
        try:
            async with async_session() as db:
                user, org_id, fact = await _admin(db)
                if fact or org_id is None:
                    return fact
                pending = pending_events.PendingEvents()
                if sid is None:
                    try:
                        # #2882: one page under a deadline; the caller loops on next_cursor.
                        page = await scope_gate.evaluate_open(
                            db,
                            organization_id=org_id,
                            user_id=user.id,
                            events=pending,
                            state=state or None,
                            limit=limit or None,
                            cursor=cursor or None,
                        )
                    except ValueError as exc:
                        return f"Refused: {exc}. Nothing was evaluated."
                    await db.commit()
                    await case_publish.publish_pending(pending)
                    return _dump(page)
                row = await signals.get_signal(db, sid, organization_id=org_id, recorded_by=None)
                if row is None:
                    return "No such signal."
                try:
                    decision = await scope_gate.evaluate_one(db, row, evaluator_id=user.id, events=pending)
                except scope_gate.RelatedReadUnfinishedError:
                    await db.rollback()
                    return f"Not evaluated: {scope_gate.RELATED_UNREAD_NOTE}"
                if decision is None:
                    return "Refused: this signal opened a case; the case step owns it now. Nothing was evaluated."
                await db.commit()
                await case_publish.publish_pending(pending)
                return _dump({"evaluated": 1, "signal": signals.to_dict(row)})
        except Exception:
            logger.warning("CTEM signal evaluation failed", exc_info=True)
            return "Error: the signals could not be evaluated right now. Say so; do not guess the outcome."

    async def _count(
        group_by: list[str] | None = None,
        state: str = "",
        trigger_path: str = "",
        source_provider: str = "",
        reason_code: str = "",
        since: str = "",
        cve: str = "",
        decided_since: str = "",
        recorded_since: str = "",
    ) -> str:
        from app.core.database import async_session
        from app.services.ctem.signals import signals

        from .ctem_signals import _since

        recorded_from = _since(recorded_since)
        if recorded_since and recorded_from is None:
            return "recorded_since must be an ISO-8601 date or time, e.g. 2026-11-20T08:00:00Z."
        since_at = _since(since)
        if since and since_at is None:
            return "since must be an ISO-8601 date or time, e.g. 2026-11-20 or 2026-11-20T08:00:00Z."
        decided_at = _since(decided_since)
        if decided_since and decided_at is None:
            return "decided_since must be an ISO-8601 date or time, e.g. 2026-11-20T08:00:00Z."
        try:
            async with async_session() as db:
                _user, org_id, fact = await _admin(db)
                if fact or org_id is None:
                    return fact
                total, rows = await signals.count_signals(
                    db,
                    organization_id=org_id,
                    recorded_by=None,
                    group_by=list(group_by or ["state"]),
                    state=state or None,
                    trigger_path=trigger_path or None,
                    source_provider=source_provider or None,
                    reason_code=reason_code or None,
                    since=since_at,
                    cve=cve or None,
                    decided_since=decided_at,
                    recorded_since=recorded_from,
                )
            return _dump(
                {
                    "total": total,
                    "group_by": list(dict.fromkeys(group_by or ["state"])),
                    "rows": rows,
                    "time_basis": COUNT_TIME_BASIS,
                }
            )
        except signals.SignalError as exc:
            return f"Refused: {exc}."
        except Exception as exc:
            from app.core.utils import is_statement_timeout

            logger.warning("CTEM signal count failed", exc_info=True)
            if is_statement_timeout(exc):
                return COUNT_TIMED_OUT
            return "Error: the signals could not be counted right now. Say so; do not guess them."

    async def _repair(kind: str = "", dry_run: Any = True) -> str:
        """The attack-surface repair routes for an agent (#4249): same functions, dry run unless told."""
        from app.core.database import async_session
        from app.services.ctem.cases import asset_alias_repair
        from app.services.ctem.repairs import family_key_repair as ctem_family_key_repair
        from app.services.ctem.surface import attack_surface as ctem_attack_surface

        repairs = {
            "rolled_back_case_opened": ctem_attack_surface.repair_rolled_back_case_opened,
            "new_hosts": ctem_attack_surface.repair_partial_read_new_hosts,
            # #4295, #4351: open cases folding one inventory asset named twice at read; nothing is stored,
            # apply refreshes their cached views and answers a post_check.
            "case_asset_aliases": asset_alias_repair.repair_case_asset_aliases,
            "split_family_keys": ctem_family_key_repair.repair_split_family_keys,
        }
        wanted = str(kind or "").strip()
        if wanted not in repairs:
            return f"Refused: kind is one of {', '.join(REPAIR_KINDS)}. Nothing ran."
        # Only an explicit false applies: a missing, null or unreadable value stays a dry run.
        dry = dry_run is not False and str(dry_run).strip().lower() != "false"
        try:
            async with async_session() as db:
                _user, org_id, fact = await _admin(db)
                if fact or org_id is None:
                    return fact or NOT_ADMIN
                result = await repairs[wanted](db, org_id, dry_run=dry)
                # As the route: a dry run writes nothing, the commit keeps an apply visible.
                await db.commit()
        except Exception:
            logger.warning("CTEM repair %s failed", wanted, exc_info=True)
            return "Error: the repair could not run right now. Say so; do not guess its outcome."
        return _dump({"kind": wanted, **result})

    async def _pass_outcomes(
        name: str = "",
        since: str = "",
        until: str = "",
        limit: Any = None,
        inbox: Any = None,
    ) -> str:
        from app.core.database import async_session
        from app.services.ctem.scheduling import pass_runs as ctem_pass_runs

        from .ctem_signals import _since

        if inbox:
            return await inbox_read(inbox, limit)
        wanted = (name or "").strip()
        if wanted:
            # #4703: an id or a display name of any pass get_fleet_health can report cancelled.
            resolved = resolve_pass_name(wanted)
            if resolved is None:
                from app.services.ctem.scheduling import background_passes as ctem_background_passes

                known = sorted(set(ctem_pass_runs.PASS_NAMES) | set(ctem_background_passes.pass_ids()))
                return f"name must be one of {', '.join(known)}. Nothing was read."
            wanted = resolved
        tracked = not wanted or wanted in ctem_pass_runs.PASS_NAMES
        since_at, until_at = _since(since), _since(until)
        if since and since_at is None:
            return "since must be an ISO-8601 date or time, e.g. 2026-11-20 or 2026-11-20T08:00:00Z."
        if until and until_at is None:
            return "until must be an ISO-8601 date or time, e.g. 2026-11-20T09:00:00Z."
        try:
            async with async_session() as db:
                _user, org_id, fact = await _admin(db)
                if fact or org_id is None:
                    return fact
                if not tracked:
                    # #4703: a pass without run history: its budget and cancellations, never a refusal.
                    answer: dict[str, Any] = {"name": wanted, **(await cancellable_passes(wanted))[wanted]}
                    answer["note"] = NOT_TRACKED_NOTE
                    return _dump(answer)
                if wanted:
                    # #4414: the named pass alone, never every pass's outcomes.
                    answer = {"name": wanted, **await named_pass_outcome(db, org_id, wanted)}
                else:
                    answer = {"passes": await pass_outcomes(db, org_id)}
            answer["note"] = OUTCOMES_NOTE
            if wanted or since or until:
                # #4414: a named pass without a window answers its last few runs, a window keeps the default.
                default = NAMED_HISTORY_LIMIT if wanted and not (since or until) else HISTORY_LIMIT
                bound = default if limit is None else limit
                answer.update(await pass_history(wanted, since_at, until_at, bound))
            return _dump(answer)
        except Exception:
            logger.warning("CTEM pass outcomes read failed", exc_info=True)
            return "Error: the pass outcomes could not be read right now. Say so; do not guess them."

    async def inbox_read(group_by: Any, limit: Any = None) -> str:
        """#4281: the signal inbox's composition, rates and claim head for an administrator; read only.

        *group_by* names the dimensions (``signal_inbox_metrics.DIMENSIONS``), comma-separated
        or a list; ``true`` or ``all`` reads provider and event key. #7273: ``dead_letters``, alone,
        lists the dead-lettered deliveries, at most *limit* rows; the other readings carry their count.
        """
        from app.core.database import async_session, intake_session
        from app.services.ctem.core import pass_records
        from app.services.ctem.reporting import signal_inbox_metrics as ctem_signal_inbox_metrics
        from app.services.ctem.signals import signal_inbox as ctem_signal_inbox

        if isinstance(group_by, str):
            group_by = [] if group_by.strip().lower() in ("true", "all") else group_by.split(",")
        elif not isinstance(group_by, list | tuple):
            group_by = []
        dimensions = [str(d).strip() for d in group_by if str(d).strip()] or ["provider", "event_key"]
        try:
            async with async_session() as db:
                _user, org_id, fact = await _admin(db)
                if fact or org_id is None:
                    return fact or NOT_ADMIN
            if INBOX_DEAD_LETTERS in dimensions:
                if set(dimensions) != {INBOX_DEAD_LETTERS}:
                    return "Refused: dead_letters is read alone, with no other inbox value. Nothing was read."
                try:
                    bound = DEAD_LETTERS_LIMIT if limit is None else int(limit)
                except (TypeError, ValueError):
                    bound = DEAD_LETTERS_LIMIT
                async with intake_session() as db:
                    listed = await ctem_signal_inbox.dead_letters(db, limit=bound)
                for row in listed["rows"]:
                    row["last_error"] = ctem_signal_inbox.readable_error(row["last_error"])
                return _dump({**listed, "note": DEAD_LETTERS_NOTE})
            async with intake_session() as db:
                answer = await ctem_signal_inbox_metrics.composition(db, dimensions)
                answer["head"] = await ctem_signal_inbox_metrics.head(db, INBOX_HEAD)
            # #7273: an empty queue is not "nothing was lost": the rows kept out of it are counted beside it.
            dead_lettered = await ctem_signal_inbox.dead_letter_count()
            answer["dead_lettered"] = dead_lettered
            if dead_lettered is None:
                answer["dead_lettered_note"] = DEAD_LETTERED_UNKNOWN
            elif dead_lettered:
                answer["dead_lettered_note"] = DEAD_LETTERED_APART
            answer.update(
                await ctem_signal_inbox_metrics.rates(answer["total"], await pass_records.read("signal_inbox"))
            )
        except ValueError as exc:
            return f"Refused: {exc}, or {INBOX_DEAD_LETTERS} alone. Nothing was read."
        except Exception:
            logger.warning("CTEM signal inbox read failed", exc_info=True)
            return "Error: the signal inbox could not be read right now. Say so; do not guess it."
        return _dump(answer)

    from app.models.ctem_signal import TRIGGER_PATHS
    from app.services.ctem.signals.signals import COUNT_DIMENSIONS, SIGNAL_FILTER_STATES

    executor = CallableToolExecutor()
    executor.register(PURGE_READ_TOOL, _purge_read)
    executor.register(PURGE_TOOL, _purge)
    executor.register(RUN_PASS_TOOL, _run_pass)
    executor.register(EVALUATE_TOOL, _evaluate)
    executor.register(COUNT_TOOL, _count)
    executor.register(PASS_OUTCOMES_TOOL, _pass_outcomes)
    executor.register(RESUME_RESYNC_TOOL, _resume_resync)
    executor.register(TICKET_PRIORITIES_TOOL, _ticket_priorities)
    executor.register(REPAIR_TOOL, _repair)
    executor.register(FINDINGS_READER_TOOL, _findings_reader)
    definitions = [
        ToolDefinition(
            name=PURGE_READ_TOOL,
            effects=Effects.READ,
            answers_data=True,
            description=("Admin: CTEM purge counts, resync routes/windows, last job."),
            input_schema={"type": "object", "properties": {}},
            source=_SOURCE,
            read_only=True,
        ),
        ToolDefinition(
            name=PURGE_TOOL,
            effects=Effects.ASKS,
            description=(
                "Destructive: purge signals, non-manual cases. "
                "confirm: get_ctem_signal_purge word; resync_sources {route: {enabled, window, unit}}; "
                "module_artifacts remove drops unedited."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "confirm": {"type": "string"},
                    "resync": {"type": "boolean"},
                    "resync_windows": {"type": "object", "description": "{route: days or null}"},
                    "resync_sources": {"type": "object"},
                    "module_artifacts": {"enum": ["keep", "remove"]},
                    "keep_manual": {"type": "boolean"},
                },
                "required": ["confirm"],
            },
            source=_SOURCE,
            always_ask=True,
        ),
        ToolDefinition(
            name=RUN_PASS_TOOL,
            effects=Effects.ADDS,
            description=("Admin: run a CTEM pass: settings, counts or skip; reraise: delta."),
            input_schema={
                "type": "object",
                "properties": {
                    "name": {"enum": [*PASSES, RERAISE, *PASS_ALIASES]},
                    "dry_run": {"type": "boolean"},
                    "offset": {"type": "integer"},
                },
                "required": ["name"],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name=EVALUATE_TOOL,
            effects=Effects.ASKS,
            description=("Admin: rerun CTEM gate: signal_id or page (state, limit<=200, cursor)."),
            input_schema={
                "type": "object",
                "properties": {
                    "signal_id": {"type": "string"},
                    "state": {"type": "string"},
                    "limit": {"type": "integer"},
                    "cursor": {"type": "string"},
                },
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name=COUNT_TOOL,
            effects=Effects.READ,
            answers_data=True,
            description="Admin: CTEM signal counts by group_by.",
            input_schema={
                "type": "object",
                "properties": {
                    "group_by": {"type": "array", "items": {"enum": list(COUNT_DIMENSIONS)}},
                    "state": {"enum": list(SIGNAL_FILTER_STATES)},
                    "trigger_path": {"enum": list(TRIGGER_PATHS)},
                    "source_provider": {"type": "string"},
                    "reason_code": {"type": "string"},
                    "since": {"type": "string"},
                    "cve": {"type": "string"},
                    "decided_since": {"type": "string"},
                    "recorded_since": {"type": "string"},
                },
            },
            source=_SOURCE,
            read_only=True,
        ),
        ToolDefinition(
            name=PASS_OUTCOMES_TOOL,
            effects=Effects.READ,
            answers_data=True,
            description="Admin: CTEM pass outcomes; since/until history; inbox queue or dead_letters.",
            input_schema={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "since": {"type": "string"},
                    "until": {"type": "string"},
                    "limit": {"type": "integer"},
                    "inbox": {"type": "string"},
                },
            },
            source=_SOURCE,
            read_only=True,
        ),
        ToolDefinition(
            name=RESUME_RESYNC_TOOL,
            effects=Effects.CHANGES,
            description="Admin: resume cut resync/replay routes; no delete.",
            input_schema={
                "type": "object",
                "properties": {
                    "job_id": {"type": "string"},
                    "confirm": {"type": "string"},
                    "routes": {"type": "array", "items": {"type": "string"}},
                    "sources": {"type": "object"},
                },
                "required": ["confirm"],
            },
            source=_SOURCE,
            always_ask=True,
        ),
        ToolDefinition(
            name=TICKET_PRIORITIES_TOOL,
            effects=Effects.ASKS,
            description="Admin: CTEM ticket priorities of one ticket behavior; priority_map sets.",
            input_schema={
                "type": "object",
                "properties": {
                    "priority_map": {"type": "object", "description": "{P1|P2|P3: name}"},
                    "behavior": {"type": "string", "description": "default, or a behavior key or id"},
                },
                "required": [],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name=REPAIR_TOOL,
            effects=Effects.ASKS,
            description="Admin: repair; dry run by default.",
            input_schema={
                "type": "object",
                "properties": {
                    "kind": {"enum": list(REPAIR_KINDS)},
                    "dry_run": {"type": "boolean"},
                },
                "required": ["kind"],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name=FINDINGS_READER_TOOL,
            effects=Effects.ADDS,
            description="Admin: code findings read now.",
            input_schema={
                "type": "object",
                "properties": {"integration_id": {"type": "string"}},
                "required": ["integration_id"],
            },
            source=_SOURCE,
        ),
    ]
    return definitions, executor


__all__ = [
    "COUNT_TOOL",
    "CTEM_ADMIN_TOOL_NAMES",
    "EVALUATE_TOOL",
    "FINDINGS_READER_TOOL",
    "PASS_OUTCOMES_TOOL",
    "PURGE_READ_TOOL",
    "PURGE_TOOL",
    "REPAIR_KINDS",
    "REPAIR_TOOL",
    "RERAISE",
    "RESUME_RESYNC_TOOL",
    "RUN_PASS_TOOL",
    "TICKET_PRIORITIES_TOOL",
    "build_ctem_admin_tools",
    "ticket_priority_view",
]
