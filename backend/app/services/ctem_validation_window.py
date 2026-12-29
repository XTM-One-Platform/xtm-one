# SPDX-License-Identifier: Apache-2.0

"""The declared window of a CTEM validation or re-test run (#3620): event-driven, no poll, no model call.

A launch through ``manage_openaev_scenario(action="launch")`` that OpenAEV
answers with a simulation id declares the activity it is about to cause:

- :func:`declare` reads the simulation's targets (the sampled assets, else the
  assets of the launched scenario's injects) with their names, hostnames and
  OpenAEV agent ids, and its planned end (the longest inject delay plus
  :data:`END_MARGIN`);
- it writes one ``validation_window`` entry in the history of every case that
  waits on the scenario or the simulation, so a triage agent matches an EDR
  alert to a declared window by device and time;
- it raises ``ctem_case.validation_started`` once per such case, and once with
  ``case_id`` null for a caseless launch (heard by CTEM readers, the
  ``ctem_signal`` rule);
- it keeps the window for :data:`WINDOW_TTL_SECONDS`, so the close side
  (:func:`finish_data`, read by ``ctem_openaev_events.note_event``) carries the
  same simulation id and assets on ``ctem_case.validation_finished``, raised for
  a caseless launch too.

Never raises: a launch never fails on its declaration.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from app.integrations.providers.openaev import paths

logger = logging.getLogger(__name__)

#: The platform event raised when a validation or re-test simulation starts.
CASE_VALIDATION_STARTED = "ctem_case.validation_started"
#: The object type of a caseless window event: readers holding a CTEM right hear it.
SIMULATION_OBJECT = "openaev_simulation"
#: The history kind of the window entry (``ctem_case_events.kind`` is 20 characters).
HISTORY_KIND = "validation_window"
#: Added to the longest inject delay for the planned end.
END_MARGIN = timedelta(minutes=30)
#: How long a declared window is kept for its close side.
WINDOW_TTL_SECONDS = 7 * 24 * 3600
#: Most assets a window names (the event stays small).
MAX_ASSETS = 50
#: Most injects a window records as run (#5432; the event stays small).
MAX_INJECTS = 200
#: Off in the unit suite (tests/conftest.py), whose OpenAEV fakes record every request; the tests of
#: this module turn it back on.
ACTIVE = True

Read = Callable[[str], Awaitable[Any]]


def _window_key(simulation_id: str) -> str:
    return f"ctem:validation-window:{simulation_id}"


def _rows(payload: Any) -> list[dict[str, Any]]:
    rows = payload.get("content") if isinstance(payload, Mapping) else payload
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def _ref_ids(value: Any) -> list[str]:
    """Ids of a relation list: plain ids or objects carrying ``asset_id`` / ``id``."""
    out: list[str] = []
    for item in value if isinstance(value, list) else []:
        ref = item.get("asset_id") or item.get("id") if isinstance(item, Mapping) else item
        if isinstance(ref, str) and ref.strip():
            out.append(ref.strip())
    return out


def planned_end(started: datetime, injects: list[dict[str, Any]]) -> datetime:
    """*started* plus the longest enabled inject delay plus :data:`END_MARGIN`."""
    delays = [
        int(r.get("inject_depends_duration") or 0)
        for r in injects
        if r.get("inject_enabled") is not False and isinstance(r.get("inject_depends_duration") or 0, int | float)
    ]
    return started + timedelta(seconds=max(delays or [0])) + END_MARGIN


def target_ids(sample: list[str], injects: list[dict[str, Any]]) -> list[str]:
    """The sampled assets, else every asset an enabled inject targets, first seen first."""
    if sample:
        return list(dict.fromkeys(sample))[:MAX_ASSETS]
    ids: list[str] = []
    for row in injects:
        if row.get("inject_enabled") is False:
            continue
        ids += _ref_ids(row.get("inject_assets"))
    return list(dict.fromkeys(ids))[:MAX_ASSETS]


async def ran_injects(read: Read, simulation_id: str) -> list[dict[str, Any]] | None:
    """The enabled injects of the simulation with their ATT&CK ids (#5432); ``None`` when not read.

    Read from the simulation, which holds its own copy of the injects as launched: a sample that
    disabled injects for the launch and re-enabled them after is recorded as it ran, never as the
    scenario stands now. A contract given by id is read once per contract.
    """
    body = await read(paths.simulation_injects(simulation_id, quoted=False))
    listed = body.get("content") if isinstance(body, Mapping) else body
    if not isinstance(listed, list):
        return None
    return await _inject_facts(read, [row for row in _rows(body) if row.get("inject_enabled") is not False])


#: #5720: the inject statuses whose execution ran the technique (OpenAEV ExecutionStatus; SUCCESS is the
#: legacy alias of EXECUTED; a MAYBE_* status ran and was likely stopped by a control).
PLAYED_STATUSES = frozenset({"SUCCESS", "EXECUTED", "MAYBE_PREVENTED", "MAYBE_PARTIAL_PREVENTED"})
#: A PARTIAL execution played only with an execution trace other than a cleanup.
_PARTIAL_STATUS = "PARTIAL"
_CLEANUP_ACTION = "CLEANUP_EXECUTION"
#: The longest step title kept with its execution (#6590).
MAX_STEP_TITLE = 200
_CVE_IN_TEXT = re.compile(r"\bCVE-\d{4}-\d{4,}\b", re.IGNORECASE)


def _step_cves(row: Mapping[str, Any], title: str) -> list[str]:
    """The CVE ids an inject result row names itself: its title and its contract's labels (pure, #6590)."""
    contract = row.get("inject_injector_contract")
    labels = contract.get("injector_contract_labels") if isinstance(contract, Mapping) else None
    texts = [title, *(str(v) for v in labels.values())] if isinstance(labels, Mapping) else [title]
    return list(dict.fromkeys(cve.upper() for text in texts for cve in _CVE_IN_TEXT.findall(text)))


def execution_of(row: Mapping[str, Any]) -> dict[str, Any]:
    """``{status, played}`` of one inject result row (pure, #5720).

    #6590: with ``title`` and ``cves`` (the CVE ids the row names itself) when the row carries them, so a
    step that did not execute can be named.

    Played: a completed execution (``SUCCESS`` / ``EXECUTED``, a ``MAYBE_*`` prevention), or ``PARTIAL``
    with at least one execution trace that is not a cleanup. ``ERROR``, ``TIMEOUT``,
    ``PREREQUISITE_FAILED``, a queued or pending inject and one never started (no status) did not play.
    """
    raw = row.get("inject_status")
    status = raw.get("status_name") if isinstance(raw, Mapping) else raw
    name = str(status or "").strip().upper()
    if name == _PARTIAL_STATUS:
        traces = raw.get("status_traces") if isinstance(raw, Mapping) else None
        played = any(
            isinstance(t, Mapping) and str(t.get("execution_action") or "").upper() != _CLEANUP_ACTION
            for t in traces or []
        )
    else:
        played = name in PLAYED_STATUSES
    out: dict[str, Any] = {"status": name or "NOT_STARTED", "played": played}
    title = " ".join(str(row.get("inject_title") or "").split())
    if title:
        out["title"] = title[:MAX_STEP_TITLE].rstrip()
    cves = _step_cves(row, title)
    if cves:
        out["cves"] = cves
    return out


async def inject_executions(read: Read, simulation_id: str) -> dict[str, dict[str, Any]] | None:
    """#5720: the simulation's injects as executed, inject id (lower case) to :func:`execution_of`.

    Read at record time from ``/api/exercises/{simulation_id}/injects/results``; ``None`` when the
    statuses cannot be read, so the caller reports the played set as unknown, never the launch-time list.
    """
    if not simulation_id:
        return None
    body = await read(paths.simulation_inject_results(simulation_id, quoted=False))
    listed = body.get("content") if isinstance(body, Mapping) else body
    if not isinstance(listed, list):
        return None
    return {str(row["inject_id"]).strip().lower(): execution_of(row) for row in _rows(body) if row.get("inject_id")}


async def executions_at_record(db: Any, user_id: str, simulation_id: str | None) -> tuple[dict[str, Any] | None, bool]:
    """#5720: ``(executions, unread)`` of the launch a validation records, read as *user_id* in OpenAEV.

    *executions* as :func:`inject_executions` answers; *unread* True when they could not be read (no
    OpenAEV integration for the user, an API error), so the validation reports the played set as unknown.
    ``(None, False)`` without a simulation id, or with the module off (the unit suite), where the launch
    window's list stands as before. Never raises.
    """
    if not ACTIVE or not simulation_id:
        return None, False
    try:
        from app.integrations.providers.openaev._common import _api
        from app.services.ctem.core.product_credentials import user_creds

        # release False: the validation write's transaction stays open under this read.
        cred = await user_creds(db, str(user_id), "openaev", release=False)
        if cred is None:
            return None, True
        base_url, headers = cred

        async def read(path: str) -> Any:
            resp, err = await _api(base_url, headers, "get", path, "read inject statuses at validation record")
            return resp.json() if not err and resp is not None and resp.content else None

        executions = await inject_executions(read, simulation_id)
    except Exception:
        logger.warning("Inject statuses of simulation %s not read at record time", simulation_id, exc_info=True)
        return None, True
    return executions, executions is None


async def control_measurability(user_id: str, inject_id: str) -> tuple[set[str], set[str]]:
    """#6665: ``(measurable, unmeasurable)`` controls of an inject, lower case, read as *user_id* in OpenAEV.

    An unmeasurable control's expectation names only security platform types this OpenAEV has not registered:
    it expires as missed whatever the defences do, so it is never a gap of a case. Both sets are empty when
    nothing could be read, or with the module off (the unit suite). Never raises.
    """
    if not ACTIVE or not inject_id:
        return set(), set()
    try:
        from urllib.parse import quote

        from app.core.database import async_session
        from app.integrations.providers.openaev import scenario_reads
        from app.integrations.providers.openaev.expectation_coverage import read_registered_types, split_measurable
        from app.services.ctem.core.product_credentials import user_creds
        from app.services.ctem_validation_healthcheck import _scope_like_the_tools

        async with async_session() as db:
            cred = await user_creds(db, str(user_id), "openaev")
            if cred is None:
                return set(), set()
            base_url, headers = cred
            await _scope_like_the_tools(db, str(user_id), base_url, headers)
        resp, err = await scenario_reads.inject(
            base_url, headers, quote(inject_id, safe=""), "read a gap's expectations"
        )
        row = resp.json() if not err and resp is not None and resp.content else None
        if not split_measurable(row, ())[1]:
            return set(), set()  # no expectation names a platform type: nothing to tell apart
        registered = await read_registered_types(base_url, headers)
        if registered is None:
            return set(), set()
        sides = split_measurable(row, registered)
    except Exception:
        logger.warning("Expectations of inject %s not read for its gap", inject_id, exc_info=True)
        return set(), set()
    measurable, unmeasurable = ({str(e.get("expectation_type") or "").lower() for e in side} for side in sides)
    return measurable, unmeasurable - measurable


async def measured_gap(user_id: str, provider: object, inject_id: str, controls: list[str]) -> tuple[list[str], str]:
    """#6665: ``(controls, refusal)`` of a gap: its missing *controls* without those nothing registered can score.

    The refusal is the answer of a gap no measured control is left on, else ``""``. Another validation
    provider than OpenAEV (the default), or an inject that could not be read, leaves the gap as given.
    """
    if str(provider or "openaev").strip().lower() != "openaev":
        return controls, ""
    measurable, unmeasurable = await control_measurability(user_id, inject_id)
    left = [c for c in controls if c not in unmeasurable]
    if not unmeasurable or (left if controls else measurable):
        return left, ""
    return left, (
        f"Not a gap: this inject's {', '.join(sorted(unmeasurable))} expectations name only security platform types "
        "this OpenAEV has not registered, so they expired unmeasured and prove nothing about the asset. Nothing was "
        "written on the case. It is a configuration gap of the tenant (no_platform); read the inject's findings for "
        "what it found."
    )


async def _inject_facts(read: Read, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``{id, techniques}`` of each inject row, its ATT&CK ids upper-cased; a contract given by id is read once."""
    from app.integrations.providers.openaev._common import inject_technique_ids

    contracts: dict[str, Any] = {}
    out: list[dict[str, Any]] = []
    for row in rows:
        if not row.get("inject_id"):
            continue
        raw = row.get("inject_injector_contract")
        contract = None
        if isinstance(raw, str) and raw and not inject_technique_ids(row):
            if raw not in contracts:
                contracts[raw] = await read(paths.injector_contract(raw, quoted=False))
            contract = contracts[raw]
        techniques = [t.upper() for t in inject_technique_ids(row, contract)]
        out.append({"id": str(row["inject_id"]), "techniques": list(dict.fromkeys(techniques))})
    return out[:MAX_INJECTS]


async def approved_facts(read: Read, approved: list[str], injects: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """#5529: the injects of *approved* as the launched scenario's *injects* carry them, in approval order.

    The set a case launch bound to its validation gate's approval runs, known at launch without the
    post-launch read of the simulation. An approved id the scenario does not list is left out.
    """
    by_id = {str(row.get("inject_id")): row for row in injects if row.get("inject_id")}
    return await _inject_facts(read, [by_id[i] for i in dict.fromkeys(approved) if i in by_id])


def _inline_techniques(row: Mapping[str, Any]) -> list[str]:
    from app.integrations.providers.openaev._common import inject_technique_ids

    return inject_technique_ids(dict(row))


def asset_fact(asset_id: str, body: Any) -> dict[str, Any]:
    """One asset of the window: id, name, hostname and OpenAEV agent ids (empty when not read)."""
    data = body if isinstance(body, Mapping) else {}
    agents = []
    for agent in data.get("asset_agents") or []:
        ref = agent.get("agent_id") if isinstance(agent, Mapping) else agent
        if isinstance(ref, str) and ref:
            agents.append(ref)
    return {
        "id": asset_id,
        "name": str(data.get("asset_name") or "") or None,
        "hostname": str(data.get("endpoint_hostname") or "") or None,
        "agent_ids": agents,
    }


def _launched_by() -> dict[str, str | None]:
    from app.services.frictions import current_friction_scope

    scope = current_friction_scope()
    if scope is None:
        return {"agent_id": None, "run_id": None}
    return {"agent_id": str(scope.agent_id), "run_id": str(scope.run_id) if scope.run_id else None}


async def read_window(simulation_id: str) -> dict[str, Any] | None:
    """The window declared for *simulation_id*, ``None`` when none is kept. Never raises."""
    if not ACTIVE or not simulation_id:
        return None
    try:
        from app.core.redis import redis_client

        raw = await (await redis_client()).get(_window_key(simulation_id))
    except Exception:
        logger.warning("CTEM validation window of %s not read", simulation_id, exc_info=True)
        return None
    try:
        window = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        return None
    return window if isinstance(window, dict) else None


async def _keep_window(window: Mapping[str, Any]) -> None:
    try:
        from app.core.redis import redis_client

        await (await redis_client()).set(
            _window_key(str(window["simulation_id"])), json.dumps(window), ex=WINDOW_TTL_SECONDS
        )
    except Exception:
        logger.warning("CTEM validation window of %s not kept", window.get("simulation_id"), exc_info=True)


def finish_data(window: Mapping[str, Any], finished_at: datetime) -> dict[str, Any]:
    """The window fields ``ctem_case.validation_finished`` carries, so a listener closes what it opened."""
    return {
        "simulation_id": window.get("simulation_id"),
        "scenario_id": window.get("scenario_id"),
        "assets": list(window.get("assets") or []),
        "started_at": window.get("started_at"),
        "finished_at": finished_at.isoformat(),
    }


def caseless_data(window: Mapping[str, Any]) -> dict[str, Any]:
    """The payload routing of a caseless window event (no case: CTEM readers hear it)."""
    return {
        "case_id": None,
        "vertical": "cyber",
        "object_type": SIMULATION_OBJECT,
        "object_id": str(window.get("simulation_id") or ""),
        "participant_agent_ids": [],
    }


def window_reason(window: Mapping[str, Any]) -> str:
    hosts = ", ".join(str(a.get("hostname") or a.get("name") or a.get("id")) for a in window.get("assets") or [])
    return (
        f"OpenAEV simulation {window.get('simulation_id')} running from {window.get('started_at')} "
        f"to {window.get('planned_end')} (planned) on {hosts or 'the scenario targets (not read)'}."
    )


async def write_history(
    window: Mapping[str, Any],
    resource_ids: list[str],
    *,
    sessions: Callable[[], Any] | None = None,
    case_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    """One history entry per case waiting on *resource_ids*, committed; their event payloads.

    #5529: *case_ids* are the cases the launch was made for (an in-place case launch): their window is
    written whether or not they reference the scenario or the simulation yet.
    """
    import uuid

    from app.core.database import async_session
    from app.models.ctem_case import CtemCase, CtemCaseEvent
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem_case_loop import case_data
    from app.services.ctem_openaev_events import PROVIDER, matching_cases

    out: list[dict[str, Any]] = []
    async with (sessions or async_session)() as db:
        seen: set[str] = set()
        cases = []
        for case_id in case_ids or []:
            try:
                own = await db.get(CtemCase, uuid.UUID(str(case_id)))
            except ValueError:
                own = None
            if own is not None and str(own.id) not in seen:
                seen.add(str(own.id))
                cases.append(own)
        for resource_id in resource_ids:
            for case in await matching_cases(db, resource_id):
                if str(case.id) not in seen:
                    seen.add(str(case.id))
                    cases.append(case)
        if not cases:
            return []
        actor = str((window.get("launched_by") or {}).get("agent_id") or SYSTEM_ACTOR)[:64]
        evidence = json.dumps(
            {k: window.get(k) for k in ("simulation_id", "scenario_id", "assets", "started_at", "planned_end")}
            | {k: window[k] for k in ("injects", "techniques", "plan_techniques", "played_source") if k in window}
        )
        for case in cases:
            db.add(
                CtemCaseEvent(
                    case_id=case.id,
                    actor=actor,
                    kind=HISTORY_KIND,
                    at=datetime.fromisoformat(str(window["started_at"])),
                    from_value=str(window.get("started_at"))[:300],
                    to_value=str(window.get("planned_end"))[:300],
                    issue=f"{PROVIDER}:{window.get('simulation_id')}"[:220],
                    reason=window_reason(window),
                    evidence=evidence,
                )
            )
            out.append(case_data(case))
        await db.commit()
    return out


async def declare(
    read: Read,
    *,
    simulation_id: str,
    scenario_id: str,
    launched_scenario_id: str,
    sample_asset_ids: list[str],
    platform_url: str,
    now: datetime | None = None,
    sessions: Callable[[], Any] | None = None,
    case_id: str = "",
    approved_inject_ids: list[str] | None = None,
    notes: list[str] | None = None,
) -> int:
    """Declare the window of a launched simulation; how many ``validation_started`` events were raised.

    *read* answers an OpenAEV GET path with its JSON body, ``None`` when it
    cannot be read. *scenario_id* is the scenario a case references (the
    original of a sample copy), *launched_scenario_id* the one OpenAEV ran.

    #5529: *case_id* is the case of an in-place case launch (its window is written on it), and
    *approved_inject_ids* the set its validation gate approved: recorded as the played set when the
    simulation's injects cannot be read, the simulation read refining it when it answers. A sentence
    is added to *notes* when no played set could be recorded.
    """
    from app.core.config import settings

    if not ACTIVE or not simulation_id or settings.is_copilot_like:
        return 0
    try:
        started = now or datetime.now(UTC)
        injects = _rows(await read(paths.scenario_injects(launched_scenario_id, quoted=False)))
        assets = [
            asset_fact(a, await read(paths.endpoint(a, quoted=False))) for a in target_ids(sample_asset_ids, injects)
        ]
        try:
            ran = await ran_injects(read, simulation_id)
        except Exception:
            logger.warning("Injects run by simulation %s not read", simulation_id, exc_info=True)
            ran = None
        if not ran:
            # #5529: no list, or an empty one (the simulation's injects not yet materialised when read right
            # after its creation): a launched simulation runs at least one inject, so it is not read.
            logger.warning("Injects run by simulation %s not read (answer: %s)", simulation_id, ran)
            ran = None
        source = "simulation"
        if ran is None and approved_inject_ids:
            ran = await approved_facts(read, approved_inject_ids, injects) or None
            source = "approved"
        window: dict[str, Any] = {
            "simulation_id": simulation_id,
            "scenario_id": scenario_id,
            "launched_scenario_id": launched_scenario_id,
            "platform_url": platform_url or None,
            "assets": assets,
            "agent_ids": sorted({a for asset in assets for a in asset["agent_ids"]}),
            "started_at": started.isoformat(),
            "planned_end": planned_end(started, injects).isoformat(),
            "launched_by": _launched_by(),
        }
        if ran is not None:
            # #5432: what this launch runs, so a validation of it counts the techniques played, never
            # the scenario's playability.
            window["injects"] = ran
            window["techniques"] = sorted({t for inject in ran for t in inject["techniques"]})
            # The scenario's own techniques as its injects carry them (the plan), enabled or not.
            window["plan_techniques"] = sorted({t.upper() for row in injects for t in _inline_techniques(row)})
            # #5529: where the played set comes from (the simulation read, else the gate's approved set).
            window["played_source"] = source
        else:
            logger.warning("Played set of simulation %s not recorded on its launch window", simulation_id)
            if notes is not None:
                notes.append(
                    "The played set of this launch could not be recorded (the simulation's injects were not "
                    "read): a validation of it reports its coverage as unknown."
                )
        await _keep_window(window)
        resources = list(dict.fromkeys(r for r in (scenario_id, launched_scenario_id, simulation_id) if r))
        try:
            if case_id:
                cased = await write_history(window, resources, sessions=sessions, case_ids=[case_id])
            else:
                cased = await write_history(window, resources, sessions=sessions)
        except Exception:
            logger.warning("CTEM validation window of %s not written on its cases", simulation_id, exc_info=True)
            cased = []
        return await _publish(window, cased)
    except Exception:
        logger.warning("CTEM validation window of %s not declared", simulation_id, exc_info=True)
        return 0


def _started_payload(window: Mapping[str, Any]) -> dict[str, Any]:
    return {
        k: window.get(k)
        for k in (
            "simulation_id",
            "scenario_id",
            "platform_url",
            "assets",
            "agent_ids",
            "started_at",
            "planned_end",
            "launched_by",
        )
    }


async def _publish(window: Mapping[str, Any], cased: list[dict[str, Any]]) -> int:
    from app.services.platform_events import publish

    datas = [{**data, **_started_payload(window)} for data in cased]
    if datas:
        from app.services.ctem_case_routing import stamp_owners

        # Exactly one fleet hears each case event: its owner (#1390).
        await stamp_owners(datas)
    else:
        datas = [{**caseless_data(window), **_started_payload(window)}]
    raised = 0
    for data in datas:
        eid = f"ctem-window-{window.get('simulation_id')}-{data.get('case_id') or 'none'}"
        if await publish(CASE_VALIDATION_STARTED, data, event_id=eid):
            raised += 1
    return raised
