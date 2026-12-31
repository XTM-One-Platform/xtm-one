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

"""CTEM signal tools (#826): record and list the changes in exposure that start the loop.

``record_ctem_signal``, ``record_ctem_signals`` (a sweep's rows in one call, #1726)
and ``list_ctem_signals`` act for the person the turn
or run acts for, through ``services/ctem/signals/signals.py`` (the API's rules and
shapes). XTM One mode only. Granted to the built-in CTEM agents of
:data:`CTEM_SIGNAL_AGENT_SLUGS`: the orchestrators and analysts that see a
trigger first; the seeded fleets are rewired to use them in a later step of
the loop (``dev-docs/ctem-signals.md`` section 6).
"""

from __future__ import annotations

import functools
import json
import uuid
from datetime import UTC, datetime
from typing import Any

from app.models.ctem_signal import LENSES, SUBJECT_KINDS, TRIGGER_PATHS
from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects

from ._shared import logger

CTEM_SIGNAL_TOOL_NAMES: tuple[str, ...] = (
    "record_ctem_signal",
    "record_ctem_signals",
    "list_ctem_signals",
    "list_ctem_signal_sources",
)
#: Rows one ``record_ctem_signals`` call takes; a sweep pages above it.
MAX_BULK_SIGNALS = 100
_SOURCE = "builtin:ctem_signals"
#: #6880: what a list that ran past the statement timeout answers, apart from a read error: the agent can narrow it.
LIST_TIMED_OUT = (
    "Error: the signals list timed out; narrow it with state, trigger_path, source_provider or since, or retry. "
    "Say so; do not guess the signals."
)
#: #2171: what the gate reads of ``evidence``; any other key is stored but never reconciled.
EVIDENCE_DESCRIPTION = (
    "Facts, a link. Matched keys (str or list): assets, hostnames/hosts, urls, ips; "
    "software, products, cpe (CPE 2.3); cve, cves. Version facts: fixed_version, running_version, "
    "affected_package, fixes [{product, fixed_version, running_versions}]; version_basis: inferred if "
    "not read. A new_vulnerability row naming hosts without running_version or version_basis is a "
    "candidate to validate, not a case. pir-desk triage: threat_seen (bool). Others: text."
)
#: #2883: the version facts the case loop reads from ``evidence``; versions in any other key stay text.
VERSION_FACT_KEYS: tuple[str, ...] = (
    "fixed_version",
    "running_version",
    "installed_version",
    "affected_package",
    "fixes",
    "version_basis",
)


def facts_read(evidence: Any) -> list[str]:
    """#2883: the evidence keys read as facts (gate and version keys holding a value), in order.

    ``fixes`` counts only when one of its entries names a product and a fixed version.
    """
    from app.services.ctem.assets.signal_facts import signal_fixes_of
    from app.services.ctem.scoping.scope_gate import evidence_read_keys

    if not isinstance(evidence, dict):
        return []
    keys = list(evidence_read_keys(evidence))
    for name in VERSION_FACT_KEYS:
        if name == "fixes":
            if signal_fixes_of(evidence):
                keys.append(name)
        elif evidence.get(name) not in (None, "", []):
            keys.append(name)
    return keys


#: #5525: the dedupe key prefix of the PIR desk's signals (``opencti_pir_desk``).
_PIR_DESK_PREFIX = "pir-desk:"


def evidence_hint(evidence: Any, decision: Any, dedupe_key: object = "") -> str | None:
    """#2171: the line answered when the gate left the signal unresolved and *evidence* holds no key
    it reads, else ``None``. #5525: a ``pir-desk:`` key the gate does not recognise is named first."""
    from app.services.ctem.scoping.scope_gate import evidence_read_keys

    code = decision.get("reason_code") if isinstance(decision, dict) else None
    if code != "subject_unresolved":
        return None
    if str(dedupe_key or "").strip().startswith(_PIR_DESK_PREFIX):
        return (
            "Recorded, but this pir-desk dedupe_key joins no case: the gate knows pir-desk:hunt: followed by "
            "the threat's id, pir-desk:hits: followed by the rule's id, and that key with :triage for the "
            "hits triage. Record it again with one of them."
        )
    if evidence_read_keys(evidence if isinstance(evidence, dict) else {}):
        return None
    return (
        "Recorded, but evidence holds no key the gate matches (assets, hostnames, urls, ips, software, "
        "products, cpe, cve): hosts or products named only in free text are not reconciled. Record it "
        "again with the same dedupe_key and those keys."
    )


#: The built-in agents that carry the tools.
CTEM_SIGNAL_AGENT_SLUGS: frozenset[str] = frozenset(
    {
        "ctem-assistant",
        "ctem-discovery-analyst",
        "ctem-vuln-prioritization-orchestrator",
        "ctem-vuln-triage-analyst",
        "ctem-threat-response-orchestrator",
        "ctem-threat-relevance-analyst",
    }
)


def offers_ctem_signal_tools(agent_slug: str | None, *, is_builtin: bool) -> bool:
    """Whether a turn or run of this agent is offered the signal tools (XTM One mode only)."""
    from app.core.config import settings

    if settings.is_copilot_like:
        return False
    return bool(is_builtin and (agent_slug or "") in CTEM_SIGNAL_AGENT_SLUGS)


def _since(value: str) -> datetime | None:
    """An ISO-8601 date or time as an aware datetime (UTC when it names no zone), ``None`` when blank or bad."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _dump(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)


def source_state(source: dict[str, Any]) -> str:
    """One source's state word as the Signal sources page reads it (#2637): ``error`` first, then
    ``no_organization_monitored`` (on, with nothing to watch until one is, #7504), ``on``,
    ``not_used_here``, ``off``, ``not_configured``, ``not_set_up``, else ``not_connected``."""
    if source.get("error_count"):
        return "error"
    if source.get("no_organization_monitored"):
        return "no_organization_monitored"
    if source.get("bound"):
        return "on"
    if source.get("excluded"):
        return "not_used_here"
    if source.get("off"):
        return "off"
    if source.get("not_configured"):
        return "not_configured"
    if source.get("not_set_up"):
        return "not_set_up"
    return "not_connected"


#: #5468: the fields of a findings reader's last run the tool answers, as the Sources row shows them.
READER_RUN_FIELDS: tuple[str, ...] = (
    "started_at",
    "finished_at",
    "running",
    "error",
    "read",
    "written",
    "routed",
    "resume_from",
)


def reader_last_run(runs: dict[str, dict[str, Any] | None]) -> dict[str, Any] | None:
    """#5468: the one last run a source answers out of its integrations' runs (*runs*: integration id to the run
    :func:`exposure_findings.last_runs` shows, ``None`` when no reader ran there). Pure.

    A run in error comes first (a failing reader is never hidden behind a healthy one), then the latest end;
    it carries its ``integration_id`` and :data:`READER_RUN_FIELDS` alone. ``None`` when no reader ran.
    """
    ran = [(iid, run) for iid, run in runs.items() if isinstance(run, dict)]
    if not ran:
        return None
    iid, run = max(ran, key=lambda pair: (bool(pair[1].get("error")), str(pair[1].get("finished_at") or "")))
    return {"integration_id": iid, **{k: run[k] for k in READER_RUN_FIELDS if k in run}}


def source_read_gaps(source: dict[str, Any]) -> list[dict[str, Any]]:
    """#7158: what the last findings read could not read for *source* (a ``path_sources`` row), one entry per
    integration the source uses and per reason, as the Signal sources page shows it. Pure."""
    return [
        {"integration_id": integration["id"], **gap}
        for integration in source.get("integrations") or []
        if integration.get("used")
        for gap in integration.get("read_gaps") or []
    ]


def signal_sources_report(
    bound: Any,
    trigger_path: str = "",
    *,
    activity: dict[str, dict[str, Any]] | None = None,
    by_source: dict[str, dict[str, dict[str, Any]]] | None = None,
    quiet: dict[str, dict[str, Any]] | None = None,
    evaluations: dict[str, dict[str, Any] | None] | None = None,
    reader_runs: dict[str, dict[str, dict[str, Any] | None]] | None = None,
) -> dict[str, Any]:
    """Every trigger path with its status and its sources' state, each error with its reason, last
    attempt and fix (#2637): the same status and text the Signal sources page reads. Pure.

    With *activity* (``signals.path_activity``), each path also carries ``count_30d``,
    ``last_signal_at``, ``quiet_reason`` (from *quiet*) and ``silent_reason`` (with *evaluations*),
    and with *by_source* each source its own ``count_30d`` and ``last_signal_at``: the page's reads.

    #5468: with *reader_runs* (provider of a findings reader to its integrations' last runs), each source that
    reader reads (:func:`exposure_finding_inventory.reader_covers`) carries ``last_run`` (:func:`reader_last_run`,
    ``None`` when no reader ran); a source no findings reader reads has none.

    #7158: a source the last read could not read whole carries ``read_gaps`` (:func:`source_read_gaps`), and
    ``reader_failing`` is true on a path when a ``last_run`` there ended on an error or a source used there has a
    gap. ``status`` is the page's: it says a failed read (#7331), never a gap.
    """
    from app.services.ctem.signals.signal_sources import path_sources, path_status
    from app.services.ctem.signals.signals import silent_reason, source_activity
    from app.services.ctem.signals.source_paths import PATH_SOURCES
    from app.services.exposure_finding_inventory import reader_covers

    paths: list[dict[str, Any]] = []
    for path in PATH_SOURCES:
        if trigger_path and path != trigger_path:
            continue
        sources = path_sources(path, bound)
        seen = [source_activity(path, s, by_source) if by_source is not None else {} for s in sources]
        runs = reader_runs or {}
        last = [
            {"last_run": reader_last_run(runs[s["provider"]])}
            if s["provider"] in runs and reader_covers(s["provider"], path, s["name"])
            else {}
            for s in sources
        ]
        gaps = [source_read_gaps(s) for s in sources]
        row: dict[str, Any] = {
            "path": path,
            "status": path_status(sources),
            "sources_in_error": sum(int(s.get("error_count") or 0) for s in sources),
            "sources": [
                {
                    "key": s["key"],
                    "provider": s["provider"],
                    "kind": s["kind"],
                    "state": source_state(s),
                    **({"errors": s["errors"]} if s.get("errors") else {}),
                    **act,
                    **ran,
                    **({"read_gaps": unread} if unread else {}),
                }
                for s, act, ran, unread in zip(sources, seen, last, gaps, strict=True)
            ],
        }
        if reader_runs is not None:
            row["reader_failing"] = any((r.get("last_run") or {}).get("error") for r in last) or any(
                unread and not s.get("excluded") for s, unread in zip(sources, gaps, strict=True)
            )
        if activity is not None:
            here = activity.get(path) or {}
            row["count_30d"] = int(here.get("count_30d") or 0)
            row["last_signal_at"] = here.get("last_signal_at")
            if not row["count_30d"] and (quiet or {}).get(path):
                row["quiet_reason"] = (quiet or {})[path]
            judged = {"id": path, "status": row["status"], "count_30d": row["count_30d"]}
            judged["last_signal_at"] = row["last_signal_at"]
            judged["sources"] = [{**s, **act} for s, act in zip(sources, seen, strict=True)]
            row["silent_reason"] = silent_reason(judged, (evaluations or {}).get(path))
        paths.append(row)
    return {"paths": paths}


async def reader_scope(db: Any, user_id: uuid.UUID, *, agent_reach: bool = True) -> tuple[bool, dict[str, Any]]:
    """Whether *user_id* reads the organization's signals, and the ``scope`` block an answer carries.

    ``agent_reach`` reads the administrator reach of an agent tool
    (``agent_tool_admin_bypass``: strict admin access for agent tools and the
    Platform Health reach keep an administrator to their own); without it the
    admin flag alone decides, as the case view does (``cases_view.signal_members``).
    Who may read what is unchanged: the block only says which rule applied, so
    an empty answer is never read as an empty organization.
    """
    from app.api.v1.helpers import agent_tool_admin_bypass
    from app.models.user import User
    from app.services.ctem.core import access as ctem_access
    from app.services.health.identity import in_health_reach

    user = await db.get(User, user_id)
    is_admin = bool(getattr(user, "is_admin", False))
    # A CTEM view or decide right of the person's groups (#1748) is theirs in an agent tool too.
    right = None if is_admin else await ctem_access.group_right(db, user_id)
    whole = (agent_tool_admin_bypass(user) if agent_reach else is_admin) or right is not None
    if right is not None:
        reason = f"CTEM {right} right"
    elif whole:
        reason = "administrator"
    elif not is_admin:
        reason = "not an administrator"
    elif in_health_reach():
        reason = "Platform Health reach"
    else:
        reason = "strict admin access for agent tools"
    block = {
        "applied": "organization" if whole else "own",
        "acting_user": str(user_id),
        "is_admin": is_admin,
        "reason": reason,
    }
    if right is not None:
        block["ctem_right"] = right
    return whole, block


async def case_signal_scope(
    db: Any, user_id: uuid.UUID, seen: set[str], *, case_id: uuid.UUID | None = None
) -> dict[str, Any]:
    """The ``scope`` block of a case answer: the signal members read by the case view's rule.

    *seen* holds the ``signal:<id>`` members the person may read; the case-bound
    signals beyond them are counted (a count only), never named. With *case_id*
    (a single-case read) only the signals bound to that case are counted, so a
    case with no hidden member never reports one.
    """
    from sqlalchemy import func, select

    from app.models.ctem_signal import CtemSignal

    whole, block = await reader_scope(db, user_id, agent_reach=False)
    if whole:
        return block
    statement = select(func.count()).select_from(CtemSignal)
    if case_id is None:
        statement = statement.where(CtemSignal.case_id.is_not(None))
    else:
        # The case view's rule without a CTEM right: the signals recorded for them.
        statement = statement.where(CtemSignal.case_id == case_id, CtemSignal.recorded_by != str(user_id))
    try:
        counted = int((await db.execute(statement)).scalar_one() or 0)
    except Exception:
        logger.info("CTEM cases: case-bound signals not counted for %s", user_id, exc_info=True)
        return block
    hidden = counted if case_id is not None else counted - len(seen)
    if hidden > 0:
        block["hidden_by_scope"] = hidden
        block["note"] = hidden_note(hidden, on_case=case_id is not None)
    return block


def hidden_note(hidden: int, *, on_case: bool = False) -> str:
    """The line an agent repeats when signals exist that the acting person did not record."""
    noun = "signal exists" if hidden == 1 else "signals exist"
    where = " on this case" if on_case else ""
    return f"{hidden} {noun}{where} that this run's person did not record; an administrator's run reads them."


def run_recorder() -> tuple[str | None, str | None]:
    """The agent and the run of the call in flight (#2971), from the scope the turn or run bound.

    The engine and the chat turn bind it for every tool call (``frictions.binding_friction_scope``);
    a call outside a run (a test, a script) records neither. ``(agent_id, run_id)``.
    """
    from app.services.frictions import current_friction_scope

    scope = current_friction_scope()
    if scope is None:
        return None, None
    return str(scope.agent_id), (str(scope.run_id) if scope.run_id else None)


async def joined_fields(db: Any, row: Any, *, created: bool) -> dict[str, Any]:
    """#6416: what a record answers when the signal was already recorded: that it joined it, and the case it is in.

    ``{}`` on a first sighting; the case, its state and how to record a different finding apart only when the
    signal is (or was, before a changed claim sent it back to the gate) in a case. Read before the gate runs.
    """
    from app.services.ctem.cases import case_side_findings as side

    if created:
        return {}
    joined = await side.joined_case(db, row)
    return side.joined_answer(joined) if joined.get("case_id") else {"joined_existing_signal": True}


def build_ctem_signal_tools(*, user_id: str) -> tuple[list[ToolDefinition], CallableToolExecutor]:
    """The two signal tools, acting for *user_id*: an administrator lists the organization's signals.

    Whether the user's agent takes the administrator's reach is read at each list,
    through ``agent_tool_admin_bypass``.
    """
    try:
        scope: uuid.UUID | None = uuid.UUID(str(user_id))
    except ValueError:
        scope = None

    def _input(
        trigger_path: Any = "",
        source_provider: Any = "",
        subject_kind: Any = "",
        subject_ref: Any = "",
        lens: Any = "",
        source_external_id: Any = "",
        subject_label: Any = "",
        observed_at: Any = "",
        evidence: Any = None,
        dedupe_key: Any = "",
        **_ignored: Any,
    ) -> Any:
        """One row as a ``SignalInput``; :class:`SignalError` on a bad date."""
        from app.services.ctem.signals import signals

        try:
            text = str(observed_at or "")
            observed = datetime.fromisoformat(text.replace("Z", "+00:00")) if text else None
        except ValueError:
            raise signals.SignalError("observed_at must be an ISO-8601 date and time") from None
        # #6238: an agent's source is the integration it read, else xtm_one; its own words go to evidence.
        return signals.agent_signal(
            signals.SignalInput(
                trigger_path=str(trigger_path or ""),
                lens=str(lens or ""),
                source_provider=str(source_provider or ""),
                source_external_id=str(source_external_id or "") or None,
                subject_kind=str(subject_kind or ""),
                subject_ref=str(subject_ref or ""),
                subject_label=str(subject_label or "") or None,
                observed_at=observed,
                evidence=evidence if isinstance(evidence, dict) else {},
                dedupe_key=str(dedupe_key or "") or None,
            )
        )

    async def _record_many(signals: list[Any] | None = None) -> str:
        """Every row in one session: one savepoint per row, one commit, one result per row.

        A refused row is rolled back alone and named by its index; the others are kept.
        A repeated dedupe key (in the batch or already stored) only moves last_seen_at.
        """
        from app.core.database import async_session
        from app.services.ctem.cases import case_publish, signal_admission, signal_record
        from app.services.ctem.core.loop_stream import publish_signal_update
        from app.services.ctem.signals import signals as store
        from app.services.organizations import get_primary

        rows_in = signals
        if scope is None:
            return "No user: no signal can be recorded."
        if not isinstance(rows_in, list) or not rows_in:
            return "signals must be a non-empty list of rows with record_ctem_signal's fields."
        if len(rows_in) > MAX_BULK_SIGNALS:
            return f"Refused: at most {MAX_BULK_SIGNALS} signals per call; send the rest in another call. Nothing was recorded."
        results: list[dict[str, Any]] = []
        written: list[Any] = []
        pendings: list[Any] = []
        agent_id, run_id = run_recorder()
        try:
            async with async_session() as db:
                primary = await get_primary(db)
                if primary is None:
                    return "No organization is set up yet: no signal can be recorded."
                for index, raw in enumerate(rows_in):
                    if not isinstance(raw, dict):
                        results.append({"index": index, "error": "not an object"})
                        continue
                    try:
                        async with db.begin_nested():
                            row, created = await signal_record.record_signal(
                                db,
                                organization_id=primary.id,
                                signal=_input(**raw),
                                recorded_via="tool",
                                recorded_by=str(scope),
                                recorded_by_agent_id=agent_id,
                                recorded_by_run_id=run_id,
                            )
                            joined = await joined_fields(db, row, created=created)
                            pendings.append(await signal_admission.evaluate_after_record(db, row, created=created))
                    except store.SignalIntakePausedError as exc:
                        # #2821: kept for the replay at resume (no retry), or refused when it could not be kept.
                        results.append(
                            {"index": index, "kept": True, "code": exc.code}
                            if exc.kept
                            else {"index": index, "error": str(exc)}
                        )
                        continue
                    except store.SignalError as exc:
                        results.append({"index": index, "error": str(exc)})
                        continue
                    written.append(row)
                    result: dict[str, Any] = {
                        "index": index,
                        "created": created,
                        "id": str(row.id),
                        "dedupe_key": row.dedupe_key,
                        "state": row.state,
                        "seen_count": row.seen_count,
                        "case_id": str(row.case_id) if row.case_id else None,
                        **joined,
                    }
                    result["facts_read"] = facts_read(raw.get("evidence"))
                    hint = evidence_hint(raw.get("evidence"), row.decision, row.dedupe_key)
                    if hint:
                        result["hint"] = hint
                    results.append(result)
                await db.commit()
                for pending in pendings:
                    await case_publish.publish_pending(pending)
                for row in written:
                    await publish_signal_update(db, row)
        except Exception:
            logger.warning("CTEM signal bulk record failed", exc_info=True)
            return "Error: the signals could not be recorded right now. Say so; nothing was recorded."
        refused = sum(1 for r in results if "error" in r)
        kept = sum(1 for r in results if r.get("kept"))
        answer: dict[str, Any] = {
            "recorded": len(results) - refused - kept,
            "created": sum(1 for r in results if r.get("created")),
            "refused": refused,
            "results": results,
        }
        if kept:
            # #2821: intake was briefly busy; these rows are recorded automatically once it reopens.
            answer["kept"] = kept
            answer["kept_detail"] = store.INTAKE_KEPT_DETAIL
        return _dump(answer)

    async def _record(
        trigger_path: str = "",
        source_provider: str = "",
        subject_kind: str = "",
        subject_ref: str = "",
        lens: str = "",
        source_external_id: str = "",
        subject_label: str = "",
        observed_at: str = "",
        evidence: dict[str, Any] | None = None,
        dedupe_key: str = "",
    ) -> str:
        from app.core.database import async_session
        from app.services.ctem.cases import signal_record
        from app.services.ctem.core.loop_stream import publish_signal_update
        from app.services.ctem.signals import signals
        from app.services.organizations import get_primary

        if scope is None:
            return "No user: no signal can be recorded."
        agent_id, run_id = run_recorder()
        try:
            observed = datetime.fromisoformat(observed_at.replace("Z", "+00:00")) if observed_at else None
        except ValueError:
            return "observed_at must be an ISO-8601 date and time."
        try:
            async with async_session() as db:
                primary = await get_primary(db)
                if primary is None:
                    return "No organization is set up yet: no signal can be recorded."
                row, created = await signal_record.record_signal(
                    db,
                    organization_id=primary.id,
                    signal=signals.agent_signal(
                        signals.SignalInput(
                            trigger_path=trigger_path,
                            lens=lens,
                            source_provider=source_provider,
                            source_external_id=source_external_id or None,
                            subject_kind=subject_kind,
                            subject_ref=subject_ref,
                            subject_label=subject_label or None,
                            observed_at=observed,
                            evidence=evidence if isinstance(evidence, dict) else {},
                            dedupe_key=dedupe_key or None,
                        )
                    ),
                    recorded_via="tool",
                    recorded_by=str(scope),
                    recorded_by_agent_id=agent_id,
                    recorded_by_run_id=run_id,
                )
                from app.services.ctem.cases import case_publish, signal_admission

                joined = await joined_fields(db, row, created=created)
                pending = await signal_admission.evaluate_after_record(db, row, created=created)
                await db.commit()
                await case_publish.publish_pending(pending)
                await publish_signal_update(db, row)
                answer: dict[str, Any] = {
                    "created": created,
                    "signal": signals.to_dict(row),
                    "facts_read": facts_read(evidence),
                    **joined,
                }
                hint = evidence_hint(evidence, row.decision, row.dedupe_key)
                if hint:
                    answer["hint"] = hint
                return _dump(answer)
        except signals.SignalIntakePausedError as exc:
            # #2820: neutral (its code and delay are in the text); never the operation behind it.
            # #2821: a kept signal is recorded at resume, so the agent files nothing; else it retries.
            if exc.kept:
                return _dump({"created": False, "kept": True, "code": exc.code, "detail": str(exc)})
            return f"Refused: {exc}"
        except signals.SignalError as exc:
            return f"Refused: {exc}. Nothing was recorded."
        except Exception:
            logger.warning("CTEM signal record failed", exc_info=True)
            return "Error: the signal could not be recorded right now. Say so; nothing was recorded."

    async def _list(
        state: str = "",
        trigger_path: str = "",
        lens: str = "",
        limit: int = 20,
        offset: int = 0,
        signal_id: str = "",
        source_provider: str = "",
        since: str = "",
        reason_code: str = "",
        cve: str = "",
        compact: bool = False,
        fields: list[str] | str | None = None,
    ) -> str:
        from app.core.database import async_session
        from app.services.ctem.signals import signals
        from app.services.organizations import get_primary

        if scope is None:
            return "No user: there are no signals to read."
        # #4225: a bulk read keeps short rows (compact) or the named keys (fields); signal_id keeps the whole shape.
        valid = signals.COMPACT_SIGNAL_KEYS if compact else signals.SIGNAL_KEYS
        kept = [f.strip() for f in fields.split(",")] if isinstance(fields, str) else list(fields or [])
        kept = [f for f in kept if f]
        unknown = [f for f in kept if f not in valid]
        if unknown:
            return f"Refused: unknown fields {', '.join(map(str, unknown))}; valid fields: {', '.join(valid)}."

        def _row(r: Any, case_states: dict[uuid.UUID, str]) -> dict[str, Any]:
            # #6741: a full row says whether its case is still open, as a compact one does; the REST shape is unchanged.
            out = r if compact else {**signals.to_dict(r), "case_state": case_states.get(r.case_id)}
            return {k: out[k] for k in kept} if kept else out

        since_at = _since(since)
        if since and since_at is None:
            return "since must be an ISO-8601 date or time, e.g. 2026-11-20 or 2026-11-20T08:00:00Z."
        # The same filters for the page and the organization-wide count below.
        listed = functools.partial(
            signals.list_signals,
            state=state or None,
            trigger_path=trigger_path or None,
            lens=lens or None,
            source_provider=source_provider or None,
            since=since_at,
            reason_code=reason_code or None,
            cve=cve or None,
        )
        try:
            async with async_session() as db:
                primary = await get_primary(db)
                if primary is None:
                    return "No organization is set up yet: there are no signals."
                # The admin bypass of an agent tool goes through the helper (strict admin
                # access for agent tools and Platform Health reach decide it).
                bypass, scope_block = await reader_scope(db, scope)
                if signal_id:
                    # One signal by id (the signal_id of a ctem_signal.* event, #1409), under the same scope.
                    try:
                        sid = uuid.UUID(str(signal_id))
                    except ValueError:
                        return "Refused: signal_id is not a UUID."
                    row = await signals.get_signal(
                        db, sid, organization_id=primary.id, recorded_by=None if bypass else str(scope)
                    )
                    if row is None:
                        return "No such signal in your scope."
                    one = {**signals.to_dict(row), "case_state": await signals.signal_case_state(db, row)}
                    return _dump({"total": 1, "signals": [one], "scope": scope_block})
                rows, total, counts = await listed(
                    db,
                    organization_id=primary.id,
                    recorded_by=None if bypass else str(scope),
                    limit=max(1, min(int(limit or 20), 50)),
                    offset=max(0, int(offset or 0)),
                    bulk=compact,
                )
                if not bypass:
                    # A count only, no content: how many the same filters match beyond the person's own.
                    _, org_total, _ = await listed(
                        db,
                        organization_id=primary.id,
                        recorded_by=None,
                        limit=1,
                        offset=0,
                    )
                    if org_total > total:
                        scope_block["hidden_by_scope"] = org_total - total
                        scope_block["note"] = hidden_note(org_total - total)
                case_states = {} if compact else await signals.page_case_states(db, rows)
                return _dump(
                    {
                        "total": total,
                        "counts": counts,
                        "signals": [_row(r, case_states) for r in rows],
                        "scope": scope_block,
                    }
                )
        except signals.SignalError as exc:
            return f"Refused: {exc}."
        except Exception as exc:
            from app.core.utils import is_statement_timeout

            logger.warning("CTEM signal list failed", exc_info=True)
            if is_statement_timeout(exc):
                return LIST_TIMED_OUT
            return "Error: the signals could not be read right now. Say so; do not guess them."

    async def _source_activity(db: Any) -> dict[str, Any]:
        """The page's activity reads under the reader's scope (#3042), ``{}`` with no organization."""
        from datetime import timedelta

        from app.services.ctem.cases.inventory_staleness import last_outcome
        from app.services.ctem.scheduling import signal_purge as ctem_signal_purge
        from app.services.ctem.signals import signals
        from app.services.ctem.surface.attack_surface import quiet_reasons
        from app.services.organizations import get_primary

        primary = await get_primary(db)
        if primary is None or scope is None:
            return {}
        whole, _block = await reader_scope(db, scope)
        reader = None if whole else str(scope)
        since = datetime.now(UTC) - timedelta(days=30)
        job = await ctem_signal_purge.read_status() or {}
        replaying = job.get("state") == "running" and bool(job.get("resync"))
        seen = await signals.path_activity(db, organization_id=primary.id, recorded_by=reader, since=since)
        return {
            "activity": seen.by_path,
            "by_source": seen.by_source,
            "quiet": await quiet_reasons(db, primary.id, resync_running=replaying),
            "evaluations": {"stale_asset": await last_outcome()},
        }

    async def _reader_runs(db: Any) -> dict[str, dict[str, dict[str, Any] | None]]:
        """#5468: per provider of a findings reader, the integrations the caller sees (the Sources tab's read)
        to their reader's last run, ``None`` when none ran; ``{}`` when unread, so the report never fails on it."""
        from sqlalchemy import select

        from app.api.v1.helpers import integration_visible_filter
        from app.models.integration import Integration
        from app.services.exposure_finding_inventory import reader_providers
        from app.services.exposure_findings import last_runs

        try:
            rows = (
                await db.execute(
                    select(Integration.id, Integration.provider).where(
                        Integration.provider.in_(sorted(reader_providers())),
                        await integration_visible_filter(db, scope),
                    )
                )
            ).all()
            runs = await last_runs(db)
        except Exception:
            logger.debug("CTEM signal sources: findings reader runs not read", exc_info=True)
            return {}
        out: dict[str, dict[str, dict[str, Any] | None]] = {}
        for iid, provider in rows:
            out.setdefault(provider, {})[str(iid).lower()] = runs.get(str(iid).lower())
        return out

    async def _list_sources(trigger_path: str = "") -> str:
        from app.core.database import async_session
        from app.services.ctem.signals.signal_sources import bound_sources, provider_integrations
        from app.services.ctem.signals.source_paths import PATH_SOURCES

        if scope is None:
            return "No user: there are no signal sources to read."
        if trigger_path and trigger_path not in PATH_SOURCES:
            return f"Refused: trigger_path is one of {', '.join(PATH_SOURCES)}."
        try:
            async with async_session() as db:
                bound = await bound_sources(db, scope)
                # #7158: each source's own read gaps, under the page's visibility rule (#6998).
                bound.integrations = await provider_integrations(db, scope)
                seen = await _source_activity(db)
                reader_runs = await _reader_runs(db)
            return _dump(signal_sources_report(bound, trigger_path, **seen, reader_runs=reader_runs))
        except Exception:
            logger.warning("CTEM signal sources list failed", exc_info=True)
            return "Error: the signal sources could not be read right now. Say so; do not guess their state."

    from app.services.ctem.signals.signals import SIGNAL_FILTER_STATES

    executor = CallableToolExecutor()
    executor.register("record_ctem_signal", _record)
    executor.register("record_ctem_signals", _record_many)
    executor.register("list_ctem_signals", _list)
    executor.register("list_ctem_signal_sources", _list_sources)
    path_enum = {"type": "string", "enum": list(TRIGGER_PATHS)}
    lens_enum = {"type": "string", "enum": list(LENSES)}
    definitions = [
        ToolDefinition(
            name="record_ctem_signal",
            effects=Effects.ASKS,
            description=(
                "Record an exposure change that may start the CTEM loop (a CVE or an actor is optional). "
                "A repeated dedupe_key only moves last_seen_at."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "trigger_path": path_enum,
                    "source_provider": {"type": "string", "description": "Integration key you read, else xtm_one."},
                    "subject_kind": {
                        "type": "string",
                        "enum": list(SUBJECT_KINDS),
                        "description": "relevant_threat takes threat only; a CVE on a running product is new_vulnerability.",
                    },
                    "subject_ref": {"type": "string", "description": "Stable key: host, IP, URL, CPE, CVE, account."},
                    "lens": lens_enum,
                    "source_external_id": {"type": "string"},
                    "subject_label": {"type": "string"},
                    "observed_at": {"type": "string", "description": "ISO-8601."},
                    "evidence": {"type": "object", "description": EVIDENCE_DESCRIPTION},
                    "dedupe_key": {"type": "string"},
                },
                "required": ["trigger_path", "source_provider", "subject_kind", "subject_ref"],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="record_ctem_signals",
            effects=Effects.ASKS,
            description=(
                f"Record up to {MAX_BULK_SIGNALS} signals in one call (a sweep): each row takes "
                "record_ctem_signal's fields; one result per row, a bad row refused alone."
            ),
            input_schema={
                "type": "object",
                "properties": {"signals": {"type": "array", "items": {"type": "object"}}},
                "required": ["signals"],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="list_ctem_signals",
            effects=Effects.READ,
            answers_data=True,
            description="Your CTEM signals (admin: all), newest first, counts by state; case_opened: open cases only.",
            input_schema={
                "type": "object",
                "properties": {
                    "state": {"type": "string", "enum": list(SIGNAL_FILTER_STATES)},
                    "trigger_path": path_enum,
                    "lens": lens_enum,
                    "limit": {"type": "integer"},
                    "offset": {"type": "integer"},
                    "signal_id": {"type": "string"},
                    "source_provider": {"type": "string"},
                    "since": {"type": "string", "description": "ISO-8601, on last seen."},
                    "reason_code": {"type": "string"},
                    "cve": {"type": "string"},
                    "compact": {
                        "type": "boolean",
                        "description": (
                            "Short decision, facts (false: not seen, not a check), software {first, names}. "
                            "Not on signal_id."
                        ),
                    },
                    "fields": {"type": "array", "items": {"type": "string"}, "description": "Keep only these keys."},
                },
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="list_ctem_signal_sources",
            effects=Effects.READ,
            answers_data=True,
            description=(
                "Paths: status, 30d activity, silent_reason, reader_failing (true on a partial read too); "
                "sources: state, errors, last_run, read_gaps."
            ),
            input_schema={
                "type": "object",
                "properties": {"trigger_path": path_enum},
            },
            source=_SOURCE,
        ),
    ]
    return definitions, executor
