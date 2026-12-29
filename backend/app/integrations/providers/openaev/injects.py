# SPDX-License-Identifier: Apache-2.0

"""OpenAEV inject tools.

* ``manage_openaev_inject`` - injects on a scenario or simulation (CRUD, bulk,
  activation) plus simulation-only execution (trigger, set status, results).
  ``scope`` selects scenario|simulation|global.

Triggering injects on a RUNNING simulation executes against live assets.

Expectations live in ``expectations.py``: they are the scored verdict on the
security controls, a different question from the inject execution status this
module reports, and they have their own analyst-facing read surface.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects

from ._common import (
    FINDINGS_KEPT_AS_HISTORY,
    _api,
    _fmt_expectation_results_by_type,
    _inject_row_executed,
    _relation_ids,
    _search_body,
    expectation_meanings,
    extra_target_ids,
    inject_content_expectations_refusal,
    inject_read_answer,
    inject_targets_line,
    json_window,
    mirror_content_targets,
)
from .copy_naming import NAMING_RULE, PURPOSE_PARAM, copy_answer, json_of, names_of, rename_copy
from .payload_revocation import revoked_action_refusal
from .testing import _contract_id, _stored_documents

logger = logging.getLogger(__name__)

_SOURCE = "integration:openaev"


#: Target types OpenAEV resolves execution traces for (TargetType.hasExecutionTraces).
_TRACE_TARGET_TYPES = ("ASSETS", "AGENT", "TEAMS", "PLAYERS", "AI_TARGETS", "MANUAL")
#: Target types OpenAEV never writes a per-target trace for: a network injector
#: reports one inject-level trace for all its manual targets, and
#: /api/injects/execution-traces answers [] for them by design.
_INJECT_LEVEL_TARGET_TYPES = frozenset({"MANUAL"})
_INJECT_LEVEL_NOTE = "inject-level trace; network injectors write one trace for all manual targets"
#: Page size of the per-type targets search, and the targets read per type at most.
_TRACE_SEARCH_PAGE = 200
_TRACE_TARGETS_MAX_PER_TYPE = 5000
#: Targets listed per answer by default and at most (offset / limit page the rest).
_TRACE_TARGETS_PER_ANSWER = 100
_TRACE_TARGETS_PER_ANSWER_MAX = 300
#: Up to this many targets, every trace is read so the status counts cover all of them.
_TRACE_STATUS_READS_MAX = 600
_TRACE_READS_IN_FLIGHT = 8


def _terminal_trace(traces: list[Any]) -> dict[str, Any] | None:
    """The trace that ends a target's run: its last COMPLETE trace, else its latest."""
    rows = [t for t in traces if isinstance(t, dict)]
    if not rows:
        return None
    rows.sort(key=lambda t: str(t.get("execution_time") or ""))
    complete = [t for t in rows if t.get("execution_action") == "COMPLETE"]
    return (complete or rows)[-1]


#: Trace statuses that end a step without a failure.
_OK_TRACE_STATUSES = frozenset({"SUCCESS", "INFO"})
#: Characters of a failing step's message kept in the answer (stdout/stderr JSON).
_CAUSE_MESSAGE_CHARS = 600


def _failure_cause(traces: list[Any], terminal: dict[str, Any]) -> dict[str, Any] | None:
    """The step that made a non-success terminal trace fail.

    The implant's last COMPLETE trace always reads 'Payload completed'; OpenAEV
    rewrites its status from the agent's earlier traces, so the reason of an
    ERROR lives in the latest earlier non-COMPLETE trace whose status is not a
    success (a COMMAND_EXECUTION or PREREQUISITE step with its stdout, stderr
    and exit code).
    """
    if str(terminal.get("execution_status") or "").upper() in _OK_TRACE_STATUSES:
        return None
    rows = [
        t
        for t in traces
        if isinstance(t, dict)
        and t is not terminal
        and t.get("execution_action") != "COMPLETE"
        and str(t.get("execution_status") or "").upper() not in _OK_TRACE_STATUSES
    ]
    if not rows:
        return None
    rows.sort(key=lambda t: str(t.get("execution_time") or ""))
    return rows[-1]


def _cause_line(cause: dict[str, Any]) -> str:
    message = str(cause.get("execution_message") or "")
    if len(message) > _CAUSE_MESSAGE_CHARS:
        message = message[:_CAUSE_MESSAGE_CHARS] + f"... [{len(message) - _CAUSE_MESSAGE_CHARS} more chars]"
    return (
        f"    cause: {cause.get('execution_action', '?')} {cause.get('execution_status', '?')} "
        f"at {cause.get('execution_time', '?')}: {message}"
    )


#: The runtime setting that bounds an inject's execution (InjectExecutionThresholdService).
_THRESHOLD_KEY = "inject_execution_threshold_minutes"


def _utc(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _threshold_minutes(settings: Any) -> int | None:
    items = settings.get("runtime_settings") if isinstance(settings, dict) else None
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict) and item.get("key") == _THRESHOLD_KEY:
            try:
                return int(str(item.get("value")))
            except ValueError:
                return None
    return None


def _execution_timeout_line(sent: datetime | None, minutes: int | None) -> str:
    """When OpenAEV ends the targets that gave no terminal trace (the finalization job)."""
    if minutes is None:
        bound = "threshold not exposed by this OpenAEV (its default is 10 minutes)"
    else:
        bound = f"{minutes} min after distribution"
    if sent is None:
        return f"execution_timeout: {bound}; not distributed yet (no tracking_sent_date)."
    deadline = f", deadline {_stamp(sent + timedelta(minutes=minutes))}" if minutes is not None else ""
    return (
        f"execution_timeout: {bound} (sent {_stamp(sent)}{deadline}); a target with no terminal "
        "trace by then is ended with a timeout trace and the inject ends."
    )


def _expectation_window_line(inject: Any, sent: datetime | None) -> str:
    """How long the expectations wait for a result: a scoring window, not the run."""
    content = inject.get("inject_content") if isinstance(inject, dict) else None
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except ValueError:
            content = None
    rows = content.get("expectations") if isinstance(content, dict) else None
    parts: list[str] = []
    for row in rows if isinstance(rows, list) else []:
        seconds = row.get("expectation_expiration_time") if isinstance(row, dict) else None
        if not isinstance(seconds, int | float) or seconds <= 0:
            continue
        part = f"{row.get('expectation_type', '?')} {seconds / 3600:g} h"
        if sent is not None:
            part += f" (expires {_stamp(sent + timedelta(seconds=seconds))})"
        parts.append(part)
    if not parts:
        return "expectation_window: no expiration time on the inject's expectations (OpenAEV's default applies)."
    return (
        f"expectation_window: {', '.join(parts)}; the time the expectations wait for a "
        "result after distribution, not the end of the execution."
    )


async def _timing_lines(
    base_url: str, headers: dict[str, str], inject_id: str
) -> tuple[list[str], dict[str, Any] | None, str | None]:
    """The execution timeout and the expectation window, two named facts.

    Also answers the inject status body (its inject-level traces) and the
    error that kept it from being read.
    """
    status, inject, settings = await asyncio.gather(
        _api(base_url, headers, "get", "/api/injects/status", "inject status", params={"injectId": inject_id}),
        _api(base_url, headers, "get", f"/api/injects/{inject_id}", "get inject"),
        _api(base_url, headers, "get", "/api/settings", "get settings"),
    )
    status_body = status[0].json() if not status[1] and status[0] is not None else None
    sent = _utc(status_body.get("tracking_sent_date")) if isinstance(status_body, dict) else None
    lines: list[str] = []
    if status[1]:
        lines.append(f"status not read ({status[1]})")
    minutes = None
    if settings[1] or settings[0] is None:
        lines.append(f"settings not read ({settings[1]})")
    else:
        minutes = _threshold_minutes(settings[0].json())
    lines.append(_execution_timeout_line(sent, minutes))
    if inject[1] or inject[0] is None:
        lines.append(f"expectation_window: inject not read ({inject[1]})")
    else:
        lines.append(_expectation_window_line(inject[0].json(), sent))
    body = status_body if isinstance(status_body, dict) else None
    return lines, body, status[1] or (None if body is not None else "no status answered")


def _inject_level_terminal(status_body: dict[str, Any] | None) -> tuple[dict[str, Any] | None, list[Any]]:
    """The inject-level COMPLETE trace of the status body, and its traces."""
    traces = (status_body or {}).get("status_main_traces") or (status_body or {}).get("status_traces")
    traces = traces if isinstance(traces, list) else []
    complete = [t for t in traces if isinstance(t, dict) and t.get("execution_action") == "COMPLETE"]
    if not complete:
        return None, traces
    return _terminal_trace(complete), traces


def _target_label(target: dict[str, Any]) -> str:
    name = target.get("target_name") or target.get("target_id") or "?"
    return f"{target.get('target_type', '?')} {name} (id: {target.get('target_id', '?')})"


async def _targets_of_type(
    base_url: str, headers: dict[str, str], inject_id: str, target_type: str
) -> tuple[list[dict[str, Any]], int | None, str | None]:
    """Every target of one type, paged to the end: (targets, total OpenAEV counts, error)."""
    rows: list[dict[str, Any]] = []
    total: int | None = None
    page = 0
    while len(rows) < _TRACE_TARGETS_MAX_PER_TYPE:
        resp, err = await _api(
            base_url,
            headers,
            "post",
            f"/api/injects/{inject_id}/targets/{target_type}/search",
            "list inject targets",
            json=_search_body(page=page, size=_TRACE_SEARCH_PAGE),
        )
        if err or resp is None:
            return rows, total, f"page {page + 1} not read ({err})"
        data = resp.json()
        content = data.get("content", []) if isinstance(data, dict) else data
        content = content if isinstance(content, list) else []
        if isinstance(data, dict) and isinstance(data.get("totalElements"), int):
            total = data["totalElements"]
        for row in content:
            if isinstance(row, dict) and row.get("target_id"):
                row.setdefault("target_type", target_type)
                rows.append(row)
        page += 1
        if len(content) < _TRACE_SEARCH_PAGE or (total is not None and len(rows) >= total):
            break
    return rows[:_TRACE_TARGETS_MAX_PER_TYPE], total, None


#: Injects listed per answer by default and at most (offset pages the rest).
_LIST_PAGE_DEFAULT = 20
_LIST_PAGE_MAX = 50


#: Page size of the read that looks for the injects of one action, and the rows it reads at most.
_CONTRACT_SCAN_PAGE = 100
_CONTRACT_SCAN_MAX = 5000


async def _list_page(
    base_url: str,
    headers: dict[str, str],
    path: str,
    search: str,
    page: int,
    size: int,
) -> tuple[list[dict[str, Any]], int | None, str | None]:
    """One page of the inject search: (rows, totalElements when given, error)."""
    resp, err = await _api(
        base_url,
        headers,
        "post",
        path,
        "list injects",
        json=_search_body(page=page, size=size, text_search=search),
    )
    if err or resp is None:
        return [], None, err or "list injects: no answer"
    data = resp.json()
    rows = data.get("content", []) if isinstance(data, dict) else data
    rows = [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
    total = data.get("totalElements") if isinstance(data, dict) else None
    return rows, total if isinstance(total, int) else None, None


async def _injects_on_contract(
    base_url: str, headers: dict[str, str], path: str, search: str, injector_contract_id: str
) -> tuple[list[dict[str, Any]], str]:
    """Every inject whose own contract is *injector_contract_id*, and why the read is incomplete ('' when whole).

    OpenAEV has no filter for it: its ``inject_injector_contract`` key compares with the
    INJECTOR id (``Inject.java``, ``path = "injector.id"``), so every page is read and the
    contract each row carries is compared here (#5728). The search joins the dependencies, so
    one inject can fill several rows: rows are kept once per id, and only a short page ends the
    read, never the total, which counts injects.
    """
    kept: dict[str, dict[str, Any]] = {}
    read = page = 0
    while read < _CONTRACT_SCAN_MAX:
        rows, total, err = await _list_page(base_url, headers, path, search, page, _CONTRACT_SCAN_PAGE)
        if err:
            return list(kept.values()), f"page {page + 1} not read ({err}), {read} row(s) checked before it"
        read += len(rows)
        for row in rows:
            if _contract_id(row.get("inject_injector_contract")) == injector_contract_id:
                kept.setdefault(str(row.get("inject_id")), row)
        if len(rows) < _CONTRACT_SCAN_PAGE:
            if total is not None and read < total:
                return list(kept.values()), f"{read} of {total} row(s) checked"
            return list(kept.values()), ""
        page += 1
    return list(kept.values()), f"stopped after {read} row(s); narrow it with search"


#: Full inject reads a list window runs at once to find the retired rows (#5478).
_RETIRED_READS_IN_FLIGHT = 8


async def _retired_in_window(
    base_url: str, headers: dict[str, str], base: str, window: list[dict[str, Any]]
) -> dict[str, tuple[str, str]]:
    """``{inject id: (successor id, day)}`` for the retired injects of a list window (#5478).

    The list rows (OpenAEV ``InjectOutput``) carry no description, so the line ``replace``
    writes is read from the full inject. Only disabled rows are read: ``replace`` always
    leaves the retired inject disabled. A read that fails leaves the row unmarked.
    """
    ids = [str(r.get("inject_id")) for r in window if r.get("inject_id") and r.get("inject_enabled") is False]

    gate = asyncio.Semaphore(_RETIRED_READS_IN_FLIGHT)

    async def _read(inject_id: str) -> tuple[str, tuple[str, str] | None]:
        async with gate:
            resp, err = await _api(base_url, headers, "get", f"{base}/injects/{inject_id}", "get inject")
        return inject_id, None if err or resp is None else superseded_by(resp.json())

    found = await asyncio.gather(*(_read(i) for i in ids))
    return {inject_id: retired for inject_id, retired in found if retired}


async def _list_injects(
    base_url: str,
    headers: dict[str, str],
    path: str,
    search: str,
    limit: int | None,
    offset: int,
    detail_base: str | None = None,
    injector_contract_id: str = "",
) -> str:
    """A window (offset, limit up to 50) of the injects, headed by the window and the total.

    With *detail_base* the disabled rows are read whole to name ``superseded_by`` (#5478).
    With *injector_contract_id* only the injects running that action are listed (#5728),
    offset, limit and total counting them alone; a read that is not whole heads the answer.
    """
    injector_contract_id = injector_contract_id.strip()
    size = max(1, min(limit or _LIST_PAGE_DEFAULT, _LIST_PAGE_MAX))
    offset = max(0, int(offset or 0))
    warning: list[str] = []
    total: int | None
    if injector_contract_id:
        kept, gap = await _injects_on_contract(base_url, headers, path, search, injector_contract_id)
        window, total = kept[offset : offset + size], len(kept)
        if gap:
            warning = [
                f"INCOMPLETE: {gap}. Other injects here may run the action {injector_contract_id}; "
                f"{total} found so far."
            ]
    else:
        page, skip = divmod(offset, size)
        rows, total, err = await _list_page(base_url, headers, path, search, page, size)
        if err:
            return err
        window = rows[skip:]
        if skip and len(rows) == size and (total is None or offset + len(window) < total):
            more, more_total, err = await _list_page(base_url, headers, path, search, page + 1, size)
            if err:
                return err
            window += more[: size - len(window)]
            total = total if total is not None else more_total
    if not window:
        if warning:
            return warning[0]
        if injector_contract_id and not total:
            return f"No injects run the action {injector_contract_id} here."
        if offset and total is not None:
            return f"offset {offset} is past the last inject: {total} inject(s) in all."
        return "No injects found." if not offset else f"No injects at offset {offset}."
    last = offset + len(window)
    head = f"Injects {offset + 1}-{last}"
    if total is not None:
        head += f" of {total}"
        head += f", offset={last} for the next page:" if last < total else ":"
    else:
        head += f", offset={last} for the next page:" if len(window) == size else ":"
    lines = [*warning, head]
    retired_ids = await _retired_in_window(base_url, headers, detail_base, window) if detail_base else {}
    for i in window:
        retired = retired_ids.get(str(i.get("inject_id"))) or superseded_by(i)
        mark = f" superseded_by={retired[0]} (replaced on {retired[1]})" if retired else ""
        delay = i.get("inject_depends_duration")
        planned = f" planned=start+{delay}s" if delay is not None else ""
        lines.append(
            f"- {i.get('inject_title', '?')} (id: {i.get('inject_id')}) "
            f"enabled={i.get('inject_enabled')}{planned}{mark}"
        )
    return "\n".join(lines)


def _status_counts(statuses: list[tuple[str, str]]) -> list[str]:
    """'TYPE N: STATUS n, ...' per target type, statuses by count."""
    by_type: dict[str, dict[str, int]] = {}
    for target_type, status in statuses:
        counts = by_type.setdefault(target_type, {})
        counts[status] = counts.get(status, 0) + 1
    lines = []
    for target_type, counts in by_type.items():
        ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        parts = ", ".join(f"{status} {n}" for status, n in ranked)
        lines.append(f"  {target_type} {sum(counts.values())}: {parts}")
    return lines


async def _target_traces(
    base_url: str,
    headers: dict[str, str],
    inject_id: str,
    offset: int = 0,
    limit: int | None = None,
) -> str:
    """Every target of an inject with its terminal execution trace.

    The global status trace names only the targets an executor reached; a
    target OpenAEV closed before the distribution (agentless asset, inactive or
    overloaded agent, no executor, clearance) has its own COMPLETE trace, read
    here per target from /api/injects/execution-traces. The execution timeout
    and the expectation window head the answer as two named lines, so a
    running inject is told apart from an expired expectation.

    The targets search is paged to the end for every type, so the per-type
    totals and the per-status counts cover every target; the listed targets are
    a window (offset, limit) over the combined list, and a cut answer ends with
    a 'truncated' line naming the offset of the next call.

    A MANUAL target never has a trace of its own (OpenAEV answers [] for it by
    design): it is reported from the inject-level COMPLETE trace of the status,
    and stays PENDING until that trace exists.
    """
    timing, status_body, status_err = await _timing_lines(base_url, headers, inject_id)
    inject_level, inject_traces = _inject_level_terminal(status_body)
    targets: list[dict[str, Any]] = []
    type_totals: list[str] = []
    notes: list[str] = []
    for target_type in _TRACE_TARGET_TYPES:
        rows, total, err = await _targets_of_type(base_url, headers, inject_id, target_type)
        if err and not rows:
            notes.append(f"{target_type}: targets not read ({err})")
            continue
        targets += rows
        if rows or total:
            type_totals.append(f"{target_type} {total if isinstance(total, int) else len(rows)}")
        if err:
            notes.append(f"{target_type}: {len(rows)} of {total if total is not None else '?'} targets read, {err}")
        elif isinstance(total, int) and total > len(rows):
            notes.append(
                f"{target_type}: {len(rows)} of {total} targets read "
                f"(cap {_TRACE_TARGETS_MAX_PER_TYPE} per type); the rest are not listed or counted"
            )
    if not targets:
        return "\n".join([f"Inject {inject_id} has no target with execution traces.", *timing, *notes])

    offset = max(0, int(offset or 0))
    size = max(1, min(int(limit or _TRACE_TARGETS_PER_ANSWER), _TRACE_TARGETS_PER_ANSWER_MAX))
    if offset >= len(targets):
        return (
            f"offset {offset} is past the last target: inject {inject_id} has "
            f"{len(targets)} target(s) ({', '.join(type_totals)})."
        )
    window = targets[offset : offset + size]
    counted = targets if len(targets) <= _TRACE_STATUS_READS_MAX else window

    gate = asyncio.Semaphore(_TRACE_READS_IN_FLIGHT)

    def _covered_by_inject_level(target: dict[str, Any]) -> tuple[str, str]:
        if inject_level is None:
            why = f"inject status not read ({status_err})" if status_err else "no COMPLETE inject-level trace yet"
            return "PENDING", (
                f"- {_target_label(target)}: pending, {why}; wait for the inject-level trace "
                f"(network injectors write one trace for all manual targets)"
            )
        line = (
            f"- {_target_label(target)}: {inject_level.get('execution_status', '?')} "
            f"{inject_level.get('execution_action', '?')} at {inject_level.get('execution_time', '?')} "
            f"({_INJECT_LEVEL_NOTE})"
        )
        cause = _failure_cause(inject_traces, inject_level)
        if cause is not None:
            line += "\n" + _cause_line(cause)
        return str(inject_level.get("execution_status") or "?"), line

    async def _one(target: dict[str, Any]) -> tuple[str, str]:
        if target.get("target_type") in _INJECT_LEVEL_TARGET_TYPES:
            return _covered_by_inject_level(target)
        async with gate:
            resp, err = await _api(
                base_url,
                headers,
                "get",
                "/api/injects/execution-traces",
                "target execution traces",
                params={
                    "injectId": inject_id,
                    "targetId": target["target_id"],
                    "targetType": target["target_type"],
                },
            )
        if err or resp is None:
            return "NOT_READ", f"- {_target_label(target)}: traces not read ({err})"
        traces = resp.json()
        last = _terminal_trace(traces if isinstance(traces, list) else [])
        if last is None:
            return "NO_TRACE", f"- {_target_label(target)}: no trace yet"
        line = (
            f"- {_target_label(target)}: {last.get('execution_status', '?')} "
            f"{last.get('execution_action', '?')} at {last.get('execution_time', '?')}: "
            f"{last.get('execution_message', '')}"
        )
        cause = _failure_cause(traces if isinstance(traces, list) else [], last)
        if cause is not None:
            line += "\n" + _cause_line(cause)
        return str(last.get("execution_status") or "?"), line

    results = await asyncio.gather(*(_one(t) for t in counted))
    by_target = {id(t): r for t, r in zip(counted, results, strict=True)}
    scope = "every target" if counted is targets else f"the {len(window)} target(s) of this page only"
    head = [
        f"Inject {inject_id}: {len(targets)} target(s) ({', '.join(type_totals)}).",
        f"Terminal status counts over {scope}:",
        *_status_counts([(str(t.get("target_type")), by_target[id(t)][0]) for t in counted]),
        f"Targets {offset + 1}-{offset + len(window)} of {len(targets)}, terminal trace of each:",
    ]
    lines = [by_target[id(t)][1] for t in window]
    rest = len(targets) - offset - len(window)
    if rest > 0:
        lines.append(f"truncated: {rest} more target(s), call again with offset={offset + len(window)}.")
    return "\n".join([*timing, *head, *lines, *notes])


def _base(scope: str, parent_id: str) -> str | None:
    if scope == "scenario":
        return f"/api/scenarios/{parent_id}"
    if scope == "simulation":
        return f"/api/exercises/{parent_id}"
    return None


#: The relations of a stored inject an update sends back, as (InjectInput
#: key, id key of an element when it is an object). OpenAEV's PUT replaces
#: each one: a relation left out is stored empty.
_INJECT_RELATIONS: tuple[tuple[str, str], ...] = (
    ("inject_teams", "team_id"),
    ("inject_assets", "asset_id"),
    ("inject_asset_groups", "asset_group_id"),
    ("inject_tags", "tag_id"),
)

#: Scalars of InjectInput carried over as the stored inject answers them.
_INJECT_SCALARS = (
    "inject_title",
    "inject_description",
    "inject_content",
    "inject_depends_duration",
    "inject_all_teams",
    "inject_enabled",
    "inject_country",
    "inject_city",
)


def _stored_dependencies(raw: Any) -> list[dict[str, Any]]:
    """The stored ``inject_depends_on`` as InjectDependencyInput entries."""
    out: list[dict[str, Any]] = []
    for dep in raw if isinstance(raw, list) else []:
        if not isinstance(dep, dict):
            continue
        rel = dep.get("dependency_relationship")
        parent = rel.get("inject_parent_id") if isinstance(rel, dict) else None
        if isinstance(parent, dict):
            parent = parent.get("inject_id")
        if not parent:
            continue
        entry: dict[str, Any] = {"dependency_relationship": {"inject_parent_id": str(parent)}}
        if dep.get("dependency_condition") is not None:
            entry["dependency_condition"] = dep["dependency_condition"]
        out.append(entry)
    return out


async def _scope_created_expectations(base_url: str, headers: dict[str, str], body: dict[str, Any]) -> str:
    """Write the default expectations on a create *body* whose content names none (#6171, #6665).

    The rule of :func:`expectation_coverage.scoped_default_expectations`; returns its line for the answer, which
    says what the inject stores. An unreadable contract is said, never silent: the inject then carries none.
    """
    from .expectation_coverage import scoped_default_expectations

    contract_id = body.get("inject_injector_contract")
    content = body.get("inject_content")
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except ValueError:
            return ""
    if not contract_id or (isinstance(content, dict) and content.get("expectations")):
        return ""
    content_json: str | None = None
    try:
        resp, err = await _api(
            base_url, headers, "get", f"/api/injector_contracts/{contract_id}", "contract expectations scope"
        )
        record = resp.json() if not err and resp is not None else None
        found = record.get("injector_contract_content") if isinstance(record, dict) else None
        content_json = found if isinstance(found, str) else None
    except Exception:
        logger.warning("Could not read the contract of a created inject for its expectations", exc_info=True)
    kept, line = await scoped_default_expectations(base_url, headers, content_json, seeded=not content)
    if kept:
        body["inject_content"] = {**(content if isinstance(content, dict) else {}), "expectations": kept}
    return line


def _keep_stored_expectations(body: dict[str, Any], stored_content: Any) -> None:
    """Carry the stored expectations onto a new ``inject_content`` that names none.

    OpenAEV's PUT replaces ``inject_content`` whole, so a content change that
    leaves ``expectations`` out would drop every stored expectation, names
    included. XTM One never rewrites an expectation (#2480): the stored list is
    kept exactly as-is unless the caller's content carries its own
    ``expectations`` key.
    """
    content = body.get("inject_content")
    if not isinstance(content, dict) or "expectations" in content:
        return
    if isinstance(stored_content, str):
        try:
            stored_content = json.loads(stored_content)
        except ValueError:
            return
    if isinstance(stored_content, dict) and isinstance(stored_content.get("expectations"), list):
        body["inject_content"] = {**content, "expectations": stored_content["expectations"]}


def stored_inject_input(stored: Any, changes: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """The full InjectInput of an update: the stored inject, *changes* laid over it.

    OpenAEV's PUT /api/{scenarios|exercises}/{id}/injects/{inject_id} replaces
    every field: a title left out is refused, a relation left out is stored
    empty, ``inject_enabled`` falls back to true, ``inject_all_teams`` to false
    and an empty ``inject_depends_on`` removes the chain. Returns
    ``(body, refusal)``; a refusal names what the stored answer lacks so the
    update never wipes it. Nothing is written when it is not empty.
    """
    if not isinstance(stored, dict) or not stored:
        return (
            {},
            "Refused: the stored inject could not be read, so an update would wipe its fields. Nothing was written.",
        )
    body: dict[str, Any] = {k: stored[k] for k in _INJECT_SCALARS if k in stored}
    body["inject_injector_contract"] = _contract_id(stored.get("inject_injector_contract"))
    injector = stored.get("inject_injector")
    if isinstance(injector, dict):
        injector = injector.get("injector_id")
    if isinstance(injector, str) and injector and "inject_injector_contract" not in changes:
        body["inject_injector"] = injector
    missing: list[str] = []
    for key, id_key in _INJECT_RELATIONS:
        if key in changes:
            continue
        if key not in stored:
            missing.append(key)
            continue
        body[key] = _relation_ids(stored.get(key), id_key)
    if "inject_secret_references" in stored:
        body["inject_secret_references"] = _relation_ids(stored.get("inject_secret_references"), "secret_reference_id")
    if "inject_depends_on" in stored:
        body["inject_depends_on"] = _stored_dependencies(stored.get("inject_depends_on"))
    if "inject_documents" in stored:
        body["inject_documents"] = _stored_documents(stored.get("inject_documents"))
    body.update(changes)
    _keep_stored_expectations(body, stored.get("inject_content"))
    if not body.get("inject_title"):
        missing.append("inject_title (pass title)")
    if not body.get("inject_injector_contract"):
        missing.append("inject_injector_contract (pass injector_contract_id)")
    if missing:
        return {}, (
            "Refused: OpenAEV replaces every field of an inject on update, and the "
            "stored inject as read lacks " + ", ".join(missing) + ", so the update "
            "would wipe it. Nothing was written."
        )
    return body, ""


#: One OpenAEV call of an inject write-back: (method, path, action, json) to
#: (response, error). Each caller binds its own transport to it.
InjectCall = Callable[[str, str, str, dict[str, Any] | None], Awaitable[tuple[Any, str | None]]]


def asked_target_ids(body: dict[str, Any]) -> tuple[list[str], list[str]]:
    """The asset and asset group ids an inject create body asks for."""
    return (
        [str(a) for a in body.get("inject_assets") or []],
        [str(g) for g in body.get("inject_asset_groups") or []],
    )


async def honour_asked_targets(
    call: InjectCall,
    path: str,
    created: Any,
    asked_assets: list[str],
    asked_groups: list[str],
    keep_tag_rule_targets: bool = False,
) -> tuple[Any, str]:
    """Write the asked targets back over the ones OpenAEV's tag rules added.

    OpenAEV adds the asset groups of the tag rules matching a scenario's tags
    when it creates an inject (TagRuleService.applyTagRuleToInjectCreation);
    its update route applies no tag rule. A caller who names at least one
    target (an asset or an asset group) means exactly those: both relations are
    exact, so groups stored while only assets were asked are extra too
    (xtm-one #4583). When the created inject (*path* is its update route)
    stores an id the caller did not ask, the full stored inject is sent back
    with both relations replaced by the asked lists (an empty one included) and
    the answer is read back (xtm-one #2973, #3101). Returns the inject to
    report (the update's answer, else *created*) and one line saying what was
    removed or why nothing was; with no target asked at all, the line names
    the tag-rule targets kept; ``(created, "")`` when nothing was added or
    *keep_tag_rule_targets* keeps OpenAEV's targets (the targets line names
    them).
    """
    if not asked_assets and not asked_groups:
        return created, _tag_rule_targets_kept(created)
    removed = extra_target_ids(created, asked_assets, asked_groups, exact=True)
    if not removed or keep_tag_rule_targets:
        return created, ""
    changes: dict[str, Any] = {"inject_assets": asked_assets, "inject_asset_groups": asked_groups}
    kept = (
        f"Warning: OpenAEV's tag rules added {', '.join(removed)} and the asked targets "
        "could not be written back ({why}); the inject targets them. Update it with "
        "manage_openaev_inject to remove them."
    )
    read, err = await call("get", path, "read inject", None)
    if err or read is None:
        return created, kept.format(why="the stored inject could not be read")
    update, refusal = stored_inject_input(read.json(), changes)
    if refusal:
        return created, kept.format(why=refusal)
    put, err = await call("put", path, "update inject", update)
    if err or put is None:
        return created, kept.format(why="the update failed")
    stored = put.json()
    if extra_target_ids(stored, asked_assets, asked_groups, exact=True):
        return stored, kept.format(why="the update still stores them")
    return stored, (
        f"Tag-rule targets removed to honour the asked targets: {', '.join(removed)} "
        "(pass keep_tag_rule_targets=true to keep OpenAEV's tag rules)."
    )


def _tag_rule_targets_kept(created: Any) -> str:
    """The line of a create that asked no target: what OpenAEV's tag rules stored.

    With no target asked, the targets OpenAEV's tag rules added are the only
    ones and are kept (xtm-one #4583); the line names them so the caller sees
    the scope before a launch. Empty when the inject stores none.
    """
    if not isinstance(created, dict):
        return ""
    stored = _relation_ids(created.get("inject_asset_groups"), "asset_group_id")
    if not stored:
        return ""
    return (
        f"No target was asked: the asset groups OpenAEV's tag rules added are kept as the targets: {', '.join(stored)}."
    )


def _api_call(base_url: str, headers: dict[str, str]) -> InjectCall:
    """An InjectCall over ``_api`` for this module's scoped routes."""

    async def call(method: str, path: str, action: str, body: dict[str, Any] | None) -> tuple[Any, str | None]:
        return await _api(base_url, headers, method, path, action, json=body)

    return call


#: Why an update cannot move an inject to a fork: OpenAEV moves a payload-backed
#: inject only to another version of the SAME payload (ScenarioInjectService
#: changePayloadVersion -> PayloadVersionService.refuseUnlessOtherVersion), and a
#: fork is a copy with a new identity.
_REPLACE_HINT = (
    "Use action 'replace' (inject_id + injector_contract_id): a new inject with the "
    "same targets, tags, delay and chain, its children rewired, the old one disabled."
)


async def payload_version_refusal(
    base_url: str, headers: dict[str, str], inject_id: str, current: str, target: str
) -> str:
    """The refusal of an update that moves *inject_id* off its payload, else ``""``.

    Reads the versions of the payload the stored contract *current* runs
    (GET /api/threat_arsenals/{id}/versions). A read that fails (a contract
    with no payload, the catalog preview off, an older OpenAEV) refuses
    nothing: OpenAEV applies its own rule then, and with the preview off it
    applies none.
    """
    if not current or not target or current == target:
        return ""
    resp, err = await _api(
        base_url, headers, "get", f"/api/threat_arsenals/{current}/versions", "read payload versions"
    )
    versions = resp.json() if not err and resp is not None else None
    if not isinstance(versions, list) or not versions:
        return ""
    match = next(
        (v for v in versions if isinstance(v, dict) and str(v.get("payload_action_id") or "") == target),
        None,
    )
    if match is None:
        return (
            f"Refused: inject {inject_id} runs a payload, and contract {target} is not another "
            "version of that payload (a fork or another payload), so OpenAEV refuses the "
            f"update. {_REPLACE_HINT} Nothing was written."
        )
    if match.get("payload_revoked"):
        return f"Refused: contract {target} is a revoked version of the payload. Nothing was written."
    return ""


async def _read_contract(base_url: str, headers: dict[str, str], contract_id: str) -> dict[str, Any] | None:
    """The injector contract *contract_id* as OpenAEV answers it, ``None`` when unreadable."""
    resp, err = await _api(base_url, headers, "get", f"/api/injector_contracts/{contract_id}", "read injector contract")
    contract = resp.json() if not err and resp is not None else None
    return contract if isinstance(contract, dict) else None


#: The title OpenAEV gives the disabled inject it writes for a technique (or a
#: vulnerability) no payload covers when it builds a scenario from a security
#: coverage: "[T1572] Placeholder - Windows x86_64" or "[CVE-...] Placeholder"
#: (InjectAssistantService.formatTitle).
_PLACEHOLDER_TITLE = re.compile(r"^\[(?P<ref>[^\]]+)\] Placeholder(?: - .*)?$")


async def placeholder_naming(
    base_url: str, headers: dict[str, str], stored: Any, new_contract: str, changes: dict[str, Any]
) -> dict[str, Any]:
    """Title and description of a placeholder moved onto *new_contract*.

    A placeholder keeps its OpenAEV title and its "not covered" description
    through a copy, so a scenario completed with real actions still reads
    "[T1572] Placeholder - Windows x86_64" (#3364). Once a real contract covers
    it, the inject is named the way OpenAEV names its own generated injects,
    "[T1572]" then the contract's English label. Its enabled flag is never
    set here: the stored state (a placeholder is disabled) is kept unless the
    caller passes ``enabled``, so a gated build-only scenario is not armed by a
    replace nobody asked to enable (#4822). A field the caller passes wins; an
    inject that is not a placeholder, or a contract with no readable label, is
    left as stored (an empty answer).
    """
    if not isinstance(stored, dict) or not new_contract:
        return {}
    match = _PLACEHOLDER_TITLE.match(str(stored.get("inject_title") or "").strip())
    if match is None:
        return {}
    contract = await _read_contract(base_url, headers, new_contract)
    labels = contract.get("injector_contract_labels") if contract else None
    label = str(labels.get("en") or "").strip() if isinstance(labels, dict) else ""
    if not label:
        return {}
    ref = match.group("ref")
    naming: dict[str, Any] = {}
    if not changes.get("inject_title"):
        naming["inject_title"] = f"[{ref}] {label}"
    if not changes.get("inject_description"):
        naming["inject_description"] = f"Covers {ref} with the action {label}."
    return naming


async def _contract_field_keys(base_url: str, headers: dict[str, str], contract_id: str) -> set[str] | None:
    """The content keys an injector contract accepts, ``None`` when unreadable."""
    contract = await _read_contract(base_url, headers, contract_id)
    content = contract.get("injector_contract_content") if isinstance(contract, dict) else None
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except ValueError:
            return None
    fields = content.get("fields") if isinstance(content, dict) else None
    if not isinstance(fields, list):
        return None
    return {str(f["key"]) for f in fields if isinstance(f, dict) and f.get("key")}


def _compatible_content(content: Any, accepted: set[str] | None) -> Any:
    """*content* with only the keys the new contract accepts (expectations kept)."""
    if accepted is None:
        return content
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except ValueError:
            return content
    if not isinstance(content, dict):
        return content
    return {k: v for k, v in content.items() if k in accepted or k == "expectations"}


def _parents(deps: list[dict[str, Any]]) -> set[str]:
    return {d["dependency_relationship"]["inject_parent_id"] for d in deps}


def rewired_dependencies(raw: Any, old_id: str, new_id: str) -> list[dict[str, Any]]:
    """The stored ``inject_depends_on`` with every *old_id* parent moved to *new_id*."""
    deps = _stored_dependencies(raw)
    for dep in deps:
        if dep["dependency_relationship"]["inject_parent_id"] == old_id:
            dep["dependency_relationship"]["inject_parent_id"] = new_id
    return deps


async def _rewire_children(
    base_url: str, headers: dict[str, str], base: str, old_id: str, new_id: str
) -> tuple[list[str], list[str]]:
    """Move the injects that run after *old_id* to run after *new_id*.

    Returns ``(rewired, failed)``; each failure names the inject and why.
    """
    resp, err = await _api(base_url, headers, "get", f"{base}/injects", "list scenario injects")
    if err:
        return [], [f"the scenario's injects could not be listed ({err})"]
    data = resp.json() if resp is not None else None
    rows = data.get("content") if isinstance(data, dict) else data
    rewired: list[str] = []
    failed: list[str] = []
    for row in rows if isinstance(rows, list) else []:
        child = str(row.get("inject_id") or "") if isinstance(row, dict) else ""
        if not child or child in (old_id, new_id):
            continue
        if "inject_depends_on" in row and old_id not in _parents(_stored_dependencies(row["inject_depends_on"])):
            continue
        one, err = await _api(base_url, headers, "get", f"{base}/injects/{child}", "read child inject")
        stored = one.json() if not err and one is not None else None
        if err or not isinstance(stored, dict):
            failed.append(f"{child} (could not be read: {err})")
            continue
        if old_id not in _parents(_stored_dependencies(stored.get("inject_depends_on"))):
            continue
        deps = rewired_dependencies(stored.get("inject_depends_on"), old_id, new_id)
        body, refusal = stored_inject_input(stored, {"inject_depends_on": deps})
        if refusal:
            failed.append(f"{child} ({refusal})")
            continue
        _, err = await _api(base_url, headers, "put", f"{base}/injects/{child}", "rewire child inject", json=body)
        if err:
            failed.append(f"{child} ({err})")
        else:
            rewired.append(child)
    return rewired, failed


#: The line ``replace`` writes on the inject it retires (#5478); get, list and a case launch read it back.
_SUPERSEDED_LINE = re.compile(r"Replaced by ([0-9A-Za-z][0-9A-Za-z_-]*) on (\d{4}-\d{2}-\d{2})")
#: The tag ``replace`` adds to the inject it retires, so the OpenAEV screens show it too.
SUPERSEDED_TAG = "superseded"


def superseded_by(inject: Any) -> tuple[str, str] | None:
    """``(successor id, day)`` when *inject* was retired by ``replace``, else None (#5478)."""
    if not isinstance(inject, dict):
        return None
    found = _SUPERSEDED_LINE.search(str(inject.get("inject_description") or ""))
    return (found.group(1), found.group(2)) if found else None


def superseded_line(inject: Any) -> str:
    """The line a read of a retired inject opens with, empty for any other inject."""
    found = superseded_by(inject)
    if not found:
        return ""
    new_id, day = found
    return (
        f"Superseded: replaced by {new_id} on {day} (action replace); superseded_by={new_id}. "
        f"It was retired on purpose: never re-enable it, run {new_id}."
    )


async def _superseded_tag_id(base_url: str, headers: dict[str, str]) -> str | None:
    """The id of the superseded tag (upserted by name), None when it cannot be resolved."""
    resp, err = await _api(
        base_url,
        headers,
        "post",
        "/api/tags/upsert",
        "resolve superseded tag",
        json={"tag_name": SUPERSEDED_TAG, "tag_color": "#9e9e9e"},
    )
    data = resp.json() if resp is not None and not err else None
    tag_id = data.get("tag_id") if isinstance(data, dict) else None
    return str(tag_id) if tag_id else None


async def _mark_superseded(
    base_url: str, headers: dict[str, str], base: str, stored: dict[str, Any], inject_id: str, new_id: str
) -> tuple[str, str | None]:
    """Mark the replaced inject superseded in OpenAEV: description line and tag, disabled.

    Returns ``(day, error)``. The description line is the machine-readable link
    :func:`superseded_by` reads; the tag is best effort.
    """
    day = datetime.now(UTC).date().isoformat()
    line = f"Replaced by {new_id} on {day}."
    description = str(stored.get("inject_description") or "").rstrip()
    changes: dict[str, Any] = {
        "inject_description": f"{description}\n\n{line}" if description else line,
        "inject_enabled": False,
    }
    tag_id = await _superseded_tag_id(base_url, headers)
    if tag_id:
        tags = _relation_ids(stored.get("inject_tags"), "tag_id")
        changes["inject_tags"] = tags if tag_id in tags else [*tags, tag_id]
    body, refusal = stored_inject_input(stored, changes)
    if refusal:
        return day, refusal
    _, err = await _api(
        base_url, headers, "put", f"{base}/injects/{inject_id}", "mark replaced inject superseded", json=body
    )
    return day, err


async def replace_inject(
    base_url: str,
    headers: dict[str, str],
    base: str,
    inject_id: str,
    changes: dict[str, Any],
    keep_tag_rule_targets: bool = False,
) -> str:
    """Swap a scenario inject onto another payload's contract (a fork included).

    OpenAEV cannot move an inject to a payload of another identity, so the
    inject is rebuilt: a new one copying the stored fields (title, description,
    teams, assets, asset groups, tags, delay, parent chain, the content keys the
    new contract accepts), *changes* laid over it; the injects that ran after
    the old one are rewired to the new one; the old one is disabled, never
    deleted, so its execution history stays on it. The targets OpenAEV's tag
    rules add on the create are written back to the copied or asked ones
    unless *keep_tag_rule_targets* (xtm-one #3101).
    """
    resp, err = await _api(base_url, headers, "get", f"{base}/injects/{inject_id}", "read inject")
    if err:
        return err
    stored = resp.json() if resp is not None else None
    new_contract = str(changes.get("inject_injector_contract") or "")
    old_contract = _contract_id(stored.get("inject_injector_contract")) if isinstance(stored, dict) else ""
    if old_contract and old_contract == new_contract:
        return f"Inject {inject_id} already runs contract {new_contract}: nothing to replace. Nothing was written."
    refusal = await revoked_action_refusal(_api, base_url, headers, new_contract)
    if refusal:
        return refusal
    renamed = await placeholder_naming(base_url, headers, stored, new_contract, changes)
    changes = {**changes, **renamed}
    body, refusal = stored_inject_input(stored, changes)
    if refusal:
        return refusal
    if "inject_content" not in changes and "inject_content" in body:
        accepted = await _contract_field_keys(base_url, headers, new_contract)
        body["inject_content"] = _compatible_content(body["inject_content"], accepted)
    # #6665: the new inject is a create. The old one's expectations are carried as they are (#2480), an emptied
    # list included; an old inject that never had any would hand its missing key on, so the new contract's apply.
    carried = body.get("inject_content")
    if isinstance(carried, dict) and isinstance(carried.get("expectations"), list):
        expectations_note = ""
        if not carried["expectations"]:
            from .expectation_coverage import NO_EXPECTATION_COST

            expectations_note = (
                f"No expectation stored: the replaced inject's list is empty and kept so: {NO_EXPECTATION_COST}."
            )
    else:
        expectations_note = await _scope_created_expectations(base_url, headers, body)
    resp, err = await _api(base_url, headers, "post", f"{base}/injects", "create replacing inject", json=body)
    if err:
        return f"{err} Nothing was replaced: inject {inject_id} is unchanged."
    created = resp.json() if resp is not None else None
    new_id = str(created.get("inject_id") or "") if isinstance(created, dict) else ""
    if not new_id:
        return (
            f"OpenAEV answered the create without an inject id, so inject {inject_id} was left "
            "enabled and its children unchanged. List the scenario's injects before retrying."
        )
    asked_assets, asked_groups = asked_target_ids(body)
    created, honour_note = await honour_asked_targets(
        _api_call(base_url, headers),
        f"{base}/injects/{new_id}",
        created,
        asked_assets,
        asked_groups,
        keep_tag_rule_targets,
    )
    rewired, failed = await _rewire_children(base_url, headers, base, inject_id, new_id)
    day, mark_err = await _mark_superseded(
        base_url, headers, base, stored if isinstance(stored, dict) else {}, inject_id, new_id
    )
    _, off_err = await _api(
        base_url,
        headers,
        "put",
        f"{base}/injects/{inject_id}/activation",
        "disable replaced inject",
        json={"inject_enabled": False},
    )
    kept = (
        "teams, assets, asset groups, tags, delay and parent chain; the placeholder is named after "
        "the action that covers it"
        if renamed
        else "title, description, teams, assets, asset groups, tags, delay and parent chain"
    )
    stated = created.get("inject_enabled") if isinstance(created.get("inject_enabled"), bool) else None
    new_enabled = stated if stated is not None else body.get("inject_enabled", True) is not False
    state_line = (
        f"New inject {new_id} is enabled."
        if new_enabled
        else f"New inject {new_id} is disabled: enable it with 'activation' (enabled true) when it should run."
    )
    lines = [
        f"Replaced inject {inject_id} with {new_id} '{created.get('inject_title')}' on contract "
        f"{new_contract}: same {kept}.",
        state_line,
        "Children rewired to the new inject: " + (", ".join(rewired) if rewired else "none") + ".",
    ]
    if failed:
        lines.append(
            "NOT rewired, still chained to the old inject: "
            + "; ".join(failed)
            + ". Fix them with 'update' (parent_inject_id or depends_on)."
        )
    if off_err:
        lines.append(
            f"The old inject {inject_id} could NOT be disabled ({off_err}): disable it with "
            "'activation' (enabled false), or both run."
        )
    else:
        lines.append(
            f"Old inject {inject_id} disabled; its execution history and findings stay on it "
            "(delete it only when that history is not needed)."
        )
    if mark_err:
        lines.append(
            f"The old inject {inject_id} could NOT be marked superseded ({mark_err}): a case launch could "
            f"enable it again; add the line 'Replaced by {new_id} on {day}.' to its description with 'update'."
        )
    else:
        lines.append(
            f"Old inject {inject_id} marked superseded (tag {SUPERSEDED_TAG}, description line 'Replaced by "
            f"{new_id} on {day}.'): its reads name superseded_by={new_id} and a case launch refuses to enable it."
        )
    targets_line = inject_targets_line(created, asked_assets, asked_groups, exact=True)
    lines += [t for t in (targets_line, honour_note, expectations_note) if t]
    return "\n".join(lines)


def register(base_url: str, headers: dict[str, str], executor: CallableToolExecutor) -> list[ToolDefinition]:
    async def manage_openaev_inject(
        action: str = "",
        scope: str = "scenario",
        parent_id: str = "",
        inject_id: str = "",
        title: str = "",
        description: str = "",
        injector_contract_id: str = "",
        content: str = "",
        depends_duration: int | None = None,
        parent_inject_id: str = "",
        parent_condition: str = "success",
        depends_on: str = "",
        team_ids: list[str] | None = None,
        asset_ids: list[str] | None = None,
        asset_group_ids: list[str] | None = None,
        all_teams: bool | None = None,
        tag_ids: list[str] | None = None,
        enabled: bool | None = None,
        status: str = "",
        message: str = "",
        search: str = "",
        limit: int | None = None,
        offset: int = 0,
        keep_tag_rule_targets: bool = False,
        copy_purpose: str = "",
    ) -> str:
        action = (action or "").strip().lower()
        scope = (scope or "scenario").strip().lower()

        if action in ("status", "target_traces") and scope != "global":
            return f"action '{action}' is only available with scope='global' (provide inject_id)."

        if scope == "global":
            if action == "get":
                if not inject_id:
                    return "inject_id is required."
                resp, err = await _api(base_url, headers, "get", f"/api/injects/{inject_id}", "get inject")
                if err:
                    return err
                return inject_read_answer(resp.json(), offset=offset)
            if action == "status":
                if not inject_id:
                    return "inject_id is required."
                resp, err = await _api(
                    base_url,
                    headers,
                    "get",
                    "/api/injects/status",
                    "inject status",
                    params={"injectId": inject_id},
                )
                if err:
                    return err
                return json_window(resp.json(), offset)
            if action == "target_traces":
                if not inject_id:
                    return "inject_id is required."
                return await _target_traces(base_url, headers, inject_id, offset=offset, limit=limit)
            return "For scope 'global', valid actions are: get, status, target_traces."

        base = _base(scope, parent_id)
        if base is None:
            return "scope must be 'scenario', 'simulation', or 'global'."
        if not parent_id:
            return "parent_id (scenario_id or exercise_id) is required."

        def _build_depends_on() -> list | None:
            # Chaining is what turns a flat list of atomic tests into a real ATTACK
            # PATH: each follow-on inject declares the inject it runs after, and the
            # dependency graph renders as the live attack-path map. `depends_on` is
            # the raw escape hatch (full InjectDependencyInput array for branching /
            # multi-parent); `parent_inject_id` is the ergonomic single-parent form
            # the orchestrator uses to build a linear kill chain. On create the API
            # binds the child to the inject being created, so only the parent id is
            # needed here.
            if depends_on:
                parsed = json.loads(depends_on)
                if not isinstance(parsed, list):
                    raise ValueError("depends_on must be a JSON array")
                return parsed
            if parent_inject_id:
                # "success" (default) gates the child on the parent having executed;
                # "failure" branches on the parent NOT executing. Mirrors the app's
                # default edge condition (key "Execution", operator "eq").
                cond_value = (parent_condition or "success").strip().lower() != "failure"
                return [
                    {
                        "dependency_relationship": {"inject_parent_id": parent_inject_id},
                        "dependency_condition": {
                            "mode": "and",
                            "conditions": [{"key": "Execution", "operator": "eq", "value": cond_value}],
                        },
                    }
                ]
            return None

        def _inject_input(for_create: bool) -> dict:
            # Only send fields the caller actually provided so an 'update' that
            # changes one field cannot clear the title or flip the enabled /
            # all_teams flags. On 'create' fall back to the API-friendly
            # defaults (enabled, not all-teams, no delay): OpenAEV's create path
            # does not default a null dependsDuration while the column is not
            # null, so leaving it out answers HTTP 500 (#3115).
            body: dict = {}
            if title:
                body["inject_title"] = title
            _all_teams = all_teams if all_teams is not None else (False if for_create else None)
            if _all_teams is not None:
                body["inject_all_teams"] = _all_teams
            _enabled = enabled if enabled is not None else (True if for_create else None)
            if _enabled is not None:
                body["inject_enabled"] = _enabled
            if description:
                body["inject_description"] = description
            if injector_contract_id:
                body["inject_injector_contract"] = injector_contract_id
            if content:
                body["inject_content"] = json.loads(content)
            _depends_duration = depends_duration if depends_duration is not None else (0 if for_create else None)
            if _depends_duration is not None:
                body["inject_depends_duration"] = _depends_duration
            deps = _build_depends_on()
            if deps is not None:
                body["inject_depends_on"] = deps
            if team_ids is not None:
                body["inject_teams"] = team_ids
            if asset_ids is not None:
                body["inject_assets"] = asset_ids
            if asset_group_ids is not None:
                body["inject_asset_groups"] = asset_group_ids
            if tag_ids is not None:
                body["inject_tags"] = tag_ids
            return body

        if action == "list":
            return await _list_injects(
                base_url,
                headers,
                f"{base}/injects/simple",
                search,
                limit,
                offset,
                detail_base=base,
                injector_contract_id=injector_contract_id,
            )

        if action == "get":
            if not inject_id:
                return "inject_id is required for action 'get'."
            resp, err = await _api(base_url, headers, "get", f"{base}/injects/{inject_id}", "get inject")
            if err:
                return err
            read = resp.json() if resp is not None else None
            answer = inject_read_answer(read, offset=offset)
            retired = superseded_line(read)
            return f"{retired}\n{answer}" if retired else answer

        if action in ("create", "update"):
            if action == "create" and (not title or not injector_contract_id):
                return "title and injector_contract_id are required for 'create'."
            if action == "update" and not inject_id:
                return "inject_id is required for 'update'."
            try:
                body = _inject_input(for_create=action == "create")
            except ValueError as exc:
                return f"content / depends_on must be valid JSON: {exc}"
            expectations_refusal = inject_content_expectations_refusal(body.get("inject_content"))
            if expectations_refusal:
                return expectations_refusal
            targets_note = ""
            if "inject_content" in body:
                assets, groups, targets_note, targets_err = mirror_content_targets(
                    body["inject_content"], asset_ids, asset_group_ids
                )
                if targets_err:
                    return targets_err
                if assets is not None:
                    body["inject_assets"] = assets
                if groups is not None:
                    body["inject_asset_groups"] = groups
            if action == "update" and not body:
                return (
                    "Provide at least one field to update (title, description, "
                    "injector_contract_id, content, depends_duration, team_ids, "
                    "asset_ids, asset_group_ids, all_teams, tag_ids, or enabled)."
                )
            scope_note = ""
            if action == "create":
                refusal = await revoked_action_refusal(_api, base_url, headers, injector_contract_id)
                if refusal:
                    return refusal
                # #6171, #6665: the create path writes the contract's predefined expectations by the
                # same rule as add_openaev_inject_to_scenario.
                scope_note = await _scope_created_expectations(base_url, headers, body)
                resp, err = await _api(
                    base_url,
                    headers,
                    "post",
                    f"{base}/injects",
                    "create inject",
                    json=body,
                )
            else:
                resp, err = await _api(base_url, headers, "get", f"{base}/injects/{inject_id}", "read inject")
                if err:
                    return err
                stored = resp.json() if resp is not None else None
                if body.get("inject_injector_contract") and isinstance(stored, dict):
                    refusal = await payload_version_refusal(
                        base_url,
                        headers,
                        inject_id,
                        _contract_id(stored.get("inject_injector_contract")),
                        body["inject_injector_contract"],
                    )
                    if refusal:
                        return refusal
                    body.update(
                        await placeholder_naming(base_url, headers, stored, body["inject_injector_contract"], body)
                    )
                body, refusal = stored_inject_input(stored, body)
                if refusal:
                    return refusal
                resp, err = await _api(
                    base_url,
                    headers,
                    "put",
                    f"{base}/injects/{inject_id}",
                    "update inject",
                    json=body,
                )
            if err:
                return err
            i = resp.json()
            verb = "Created" if action == "create" else "Updated"
            lines = [f"{verb} inject '{i.get('inject_title')}' (id: {i.get('inject_id')})."]
            asked_assets: list[str] = []
            asked_groups: list[str] = []
            honour_note = ""
            new_id = str(i.get("inject_id") or "") if isinstance(i, dict) else ""
            if action == "create" and new_id:
                asked_assets, asked_groups = asked_target_ids(body)
                i, honour_note = await honour_asked_targets(
                    _api_call(base_url, headers),
                    f"{base}/injects/{new_id}",
                    i,
                    asked_assets,
                    asked_groups,
                    keep_tag_rule_targets,
                )
            targets = inject_targets_line(i, asked_assets, asked_groups, exact=action == "create")
            lines += [t for t in (targets_note, targets, honour_note, scope_note) if t]
            return "\n".join(lines)

        if action == "replace":
            if scope != "scenario":
                return "action 'replace' runs on a scenario inject (scope='scenario')."
            if not inject_id or not injector_contract_id:
                return "inject_id and injector_contract_id are required for 'replace'."
            try:
                changes = _inject_input(for_create=False)
            except ValueError as exc:
                return f"content / depends_on must be valid JSON: {exc}"
            expectations_refusal = inject_content_expectations_refusal(changes.get("inject_content"))
            if expectations_refusal:
                return expectations_refusal
            if "inject_content" in changes:
                assets, groups, _, targets_err = mirror_content_targets(
                    changes["inject_content"], asset_ids, asset_group_ids
                )
                if targets_err:
                    return targets_err
                if assets is not None:
                    changes["inject_assets"] = assets
                if groups is not None:
                    changes["inject_asset_groups"] = groups
            return await replace_inject(base_url, headers, base, inject_id, changes, keep_tag_rule_targets)

        if action == "delete":
            if not inject_id:
                return "inject_id is required for action 'delete'."
            _, err = await _api(
                base_url,
                headers,
                "delete",
                f"{base}/injects/{inject_id}",
                "delete inject",
            )
            if err:
                return err
            return f"Deleted inject {inject_id}. {FINDINGS_KEPT_AS_HISTORY}"

        if action == "duplicate":
            if not inject_id:
                return "inject_id is required for action 'duplicate'."
            resp, err = await _api(
                base_url,
                headers,
                "post",
                f"{base}/injects/{inject_id}",
                "duplicate inject",
            )
            if err:
                return err
            i = json_of(resp)
            new_id = str(i.get("inject_id") or "") if isinstance(i, dict) else ""
            if not new_id:
                return "Duplicated inject, but OpenAEV returned no id for the copy."

            async def read_copy() -> tuple[object, str | None]:
                got, gerr = await _api(base_url, headers, "get", f"{base}/injects/{new_id}", "read inject copy")
                return json_of(got), gerr

            async def write_copy(stored: dict[str, Any], name: str) -> str | None:
                body, refusal = stored_inject_input(stored, {"inject_title": name})
                if refusal:
                    return refusal
                _, werr = await _api(
                    base_url, headers, "put", f"{base}/injects/{new_id}", "name inject copy", json=body
                )
                return werr

            async def siblings(_base_name: str) -> set[str]:
                got, gerr = await _api(base_url, headers, "get", f"{base}/injects", "list sibling injects")
                return set() if gerr else names_of(json_of(got), "inject_title")

            label, name_err = await rename_copy(
                read_copy, write_copy, "inject_title", purpose=copy_purpose, ref=new_id, siblings=siblings
            )
            return copy_answer("inject", new_id, label, name_err)

        if action == "activation":
            if not inject_id:
                return "inject_id is required for action 'activation'."
            if enabled is None:
                return "enabled (true/false) is required for action 'activation'."
            if enabled and scope == "scenario":
                from app.services.ctem.validation.copy_simulation import launching_cases

                cases = await launching_cases(parent_id)
                if cases:
                    # #5482: activation is persistent scenario state; enabling an inject of a case scenario would
                    # outlive the approval and run it in every later run with no new gate.
                    return (
                        f"Refused: scenario {parent_id} is the validation scenario of CTEM case(s) "
                        f"{', '.join(cases)}, and an enabled inject stays enabled for every later run. Launch "
                        "with manage_openaev_scenario action 'launch', case_id and inject_ids: it enables the "
                        "approved injects for that launch only and restores every activation after it (#5482). "
                        f"Inject {inject_id} was not changed."
                    )
            if enabled:
                # #5482: an inject retired by 'replace' (#5478) is never enabled again, on any scenario.
                resp, rerr = await _api(base_url, headers, "get", f"{base}/injects/{inject_id}", "get inject")
                successor = None if rerr or resp is None else superseded_by(resp.json())
                if successor:
                    return (
                        f"Refused: inject {inject_id} was replaced by {successor[0]} on {successor[1]} (superseded) "
                        f"and is never enabled again; enable or approve {successor[0]} instead. "
                        f"Inject {inject_id} was not changed."
                    )
            _, err = await _api(
                base_url,
                headers,
                "put",
                f"{base}/injects/{inject_id}/activation",
                "set inject activation",
                json={"inject_enabled": enabled},
            )
            if err:
                return err
            return f"Inject {inject_id} enabled={enabled}."

        if action == "trigger":
            if scope != "simulation" or not inject_id:
                return "scope='simulation' and inject_id are required for 'trigger'."
            _, err = await _api(
                base_url,
                headers,
                "put",
                f"{base}/injects/{inject_id}/trigger",
                "trigger inject",
            )
            if err:
                return err
            return f"Triggered inject {inject_id}."

        if action == "set_status":
            if scope != "simulation" or not inject_id or not status:
                return "scope='simulation', inject_id and status are required for 'set_status'."
            _, err = await _api(
                base_url,
                headers,
                "post",
                f"{base}/injects/{inject_id}/status",
                "set inject status",
                json={"status": status, "message": message or None},
            )
            if err:
                return err
            return f"Inject {inject_id} status set to {status}."

        if action == "results":
            if scope != "simulation":
                return "scope='simulation' is required for 'results'."
            resp, err = await _api(base_url, headers, "get", f"{base}/injects/results", "inject results")
            if err:
                return err
            rows = resp.json() or []
            if not isinstance(rows, list) or not rows:
                return "No inject results for this simulation yet."
            rows = [row for row in rows if isinstance(row, dict)]
            meanings: dict[str, str] = {}
            for row in rows:
                meanings.update(expectation_meanings(row.get("inject_expectation_results")))
            blocks = [
                f"Inject results ({len(rows)}):",
                "An execution status only says whether the attack RAN - the expectations say whether the defense worked.",
                *(f"{family}: {meaning}." for family, meaning in meanings.items()),
            ]
            for row in rows:
                title = row.get("inject_title") or "?"
                exec_status = row.get("inject_status") or {}
                sent = None
                if isinstance(exec_status, dict):
                    exec_label = exec_status.get("status_name") or "?"
                    sent = _utc(exec_status.get("tracking_sent_date"))
                else:
                    exec_label = str(exec_status)
                blocks.append("")
                blocks.append(f"=== {title} (id: {row.get('inject_id', '?')}) ===")
                blocks.append(f"  Execution status: {exec_label}" + (f", sent {_stamp(sent)}" if sent else ""))
                blocks.append(
                    _fmt_expectation_results_by_type(
                        row.get("inject_expectation_results") or [],
                        executed=_inject_row_executed(row),
                        meanings=False,
                    )
                )
            from .expectation_coverage import unmeasurable_results_line

            unmeasurable = await unmeasurable_results_line(_api, base_url, headers, parent_id)
            if unmeasurable:
                blocks += ["", unmeasurable]
            return "\n".join(blocks)

        return (
            f"Unknown action '{action}'. Valid actions: list, get, create, update, "
            "replace, delete, duplicate, activation, trigger (simulation), set_status "
            "(simulation), results (simulation)."
        )

    executor.register("manage_openaev_inject", manage_openaev_inject)

    return [
        ToolDefinition(
            name="manage_openaev_inject",
            effects=Effects.CHANGES,
            description=(
                "Manage OpenAEV injects (the individual attack actions). scope: "
                "'scenario' or 'simulation' (parent_id = scenario_id or exercise_id) "
                "or 'global' (by inject_id). Actions: 'list' (search), 'get', 'create' "
                "(title + injector_contract_id, optional content JSON, depends_duration "
                "seconds, team_ids, asset_ids, asset_group_ids, all_teams, tag_ids), "
                "'update' (inject_id + fields; the others are kept; injector_contract_id moves "
                "only to another version of the same payload), 'replace' (scenario; inject_id + "
                "injector_contract_id of a forked or other payload: new inject, same targets, "
                "tags, delay, chain and enabled state unless enabled is passed, old one "
                "disabled), 'delete' (inject_id; its "
                "findings stay as history), 'duplicate' (inject_id), 'activation' (inject_id + "
                "enabled). Chain injects into an ATTACK PATH with parent_inject_id or "
                "depends_on. Global-only: "
                "'status' (inject_id - read the execution status), 'target_traces' "
                "(inject_id - each target's terminal trace, counts, timing). A simulation keeps its own "
                "inject copies made at launch: where an action runs = threat arsenal 'usages', then "
                "'list' with injector_contract_id on each running simulation. Simulation-only: "
                "'trigger' (manually fire an inject against live assets), 'set_status' "
                "(inject_id + status + optional message), 'results'. Use "
                "search_openaev_injector_contracts to find injector_contract_id." + NAMING_RULE
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "list",
                            "get",
                            "create",
                            "update",
                            "replace",
                            "delete",
                            "duplicate",
                            "activation",
                            "trigger",
                            "set_status",
                            "results",
                            "status",
                            "target_traces",
                        ],
                    },
                    "scope": {"type": "string", "enum": ["scenario", "simulation", "global"], "default": "scenario"},
                    "parent_id": {
                        "type": "string",
                        "description": "scenario_id (scope=scenario) or exercise_id (scope=simulation).",
                    },
                    "inject_id": {"type": "string"},
                    "title": {"type": "string"},
                    "description": {"type": "string"},
                    "injector_contract_id": {
                        "type": "string",
                        "description": "Injector contract (inject type) ID; on 'list', only the injects running it.",
                    },
                    "content": {
                        "type": "string",
                        "description": (
                            "Inject content as a JSON object string. Its expectations, when given, is an array "
                            "of objects (expectation_type, expectation_name, expectation_score), never type names."
                        ),
                    },
                    "depends_duration": {"type": "integer", "description": "Delay in seconds from simulation start."},
                    "parent_inject_id": {
                        "type": "string",
                        "description": "Chain this inject AFTER the given parent inject to build an attack path (the dependency graph renders as the live attack-path map). On create the child is bound automatically.",
                    },
                    "parent_condition": {
                        "type": "string",
                        "enum": ["success", "failure"],
                        "default": "success",
                        "description": "Gate the chain on the parent having executed ('success', default) or not ('failure').",
                    },
                    "depends_on": {
                        "type": "string",
                        "description": "Advanced: raw JSON array of inject_depends_on entries ({dependency_relationship:{inject_parent_id}, dependency_condition:{mode,conditions:[{key:'Execution',operator:'eq',value:true}]}}) for branching or multi-parent chains.",
                    },
                    "team_ids": {"type": "array", "items": {"type": "string"}},
                    "asset_ids": {"type": "array", "items": {"type": "string"}},
                    "asset_group_ids": {"type": "array", "items": {"type": "string"}},
                    "all_teams": {
                        "type": "boolean",
                        "description": "Target all teams (create default false). Omit on update to leave unchanged.",
                    },
                    "tag_ids": {"type": "array", "items": {"type": "string"}},
                    "keep_tag_rule_targets": {
                        "type": "boolean",
                        "description": "create/replace: keep the asset groups OpenAEV's tag rules add beyond the asked targets",
                        "default": False,
                    },
                    "enabled": {
                        "type": "boolean",
                        "description": "Enabled state for create (default true), update, replace and activation (required). Omit on update or replace to keep the stored state.",
                    },
                    "status": {"type": "string", "description": "Inject status (set_status)."},
                    "message": {"type": "string", "description": "Status message (set_status)."},
                    "search": {"type": "string"},
                    "limit": {"type": "integer"},
                    "offset": {
                        "type": "integer",
                        "default": 0,
                        "description": "get/status: char offset of a cut answer; list, target_traces: first row (limit per answer).",
                    },
                    "copy_purpose": PURPOSE_PARAM,
                },
                "required": ["action"],
            },
            source=_SOURCE,
        ),
    ]
