# SPDX-License-Identifier: Apache-2.0

"""OpenAEV simulation (exercise) lifecycle + scenario lifecycle tools.

* ``manage_openaev_simulation`` - simulation/exercise CRUD, duplicate, status
  control (start/pause/stop), start-date, results, and team/player membership
  (``ExerciseApi``).
* ``manage_openaev_scenario`` - scenario lifecycle gaps: launch a running
  simulation, schedule recurrence, duplicate, healthchecks, and team/player
  membership (``ScenarioApi``). Scenario create/update/delete remain in the
  core tools.
* ``export_openaev_scenario`` - export a scenario to a portable ``.zip``
  archive (the artifact a user imports on another platform); with
  ``neutralise_targets`` its lab targets are replaced by example hosts before
  it leaves XTM One (``export_targets``).
* ``import_openaev_scenario`` - import a scenario from such an archive and
  report ``missingActions`` (the injector capabilities the target lacks).

Simulations EXECUTE against live assets - launch/status are real actions.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

from app.integrations.file_delivery import (
    FetchError,
    PersistFileFn,
    deliver_file,
    fetch_file,
    read_pipe_file,
)
from app.integrations.http import safe_request
from app.services.content_safety import wrap_untrusted
from app.tools.base import (
    CallableToolExecutor,
    FileContext,
    ToolDefinition,
    ToolResult,
)
from app.tools.effects import Effects

from ._common import (
    _PROVIDER,
    FINDINGS_KEPT_AS_HISTORY,
    _aev_link,
    _api,
    _manual_content_targets,
    _relation_ids,
    _require_response,
    _scope_path,
    _search_body,
    _simulation_inject_status_lines,
    _simulation_state_lines,
    _with_scope_hint,
    aev_ui_url,
    delete_with_read_back,
    describe_destructive,
    destructive_without_cleanup,
    json_answer,
    overlapping_cleanup_roots,
    read_contract_payload,
    recursive_cleanup_roots,
    session_context_lines,
    simulation_results_answer,
    target_selector,
    tool_client,
)
from .copy_naming import NAMING_RULE, PURPOSE_PARAM, copy_answer, json_of, names_of, rename_copy
from .core import _SCENARIO_UPDATE_FIELDS
from .expectation_coverage import collector_check_lines
from .export_archive import ExportArchiveError
from .export_personal_data import remove_personal_data
from .export_targets import neutralise_export
from .injects import stored_inject_input, superseded_by
from .read_scope import area_scope, count_text, with_scope
from .run_lists import EXERCISE_STATUSES, empty_list, list_header, newest_first, read_status, status_filter
from .testing import readiness_line

logger = logging.getLogger(__name__)

_SOURCE = "integration:openaev"

#: Largest scenario export this tool downloads or imports.
_MAX_SCENARIO_BYTES = 25 * 1024 * 1024


def _as_bool(value: object) -> bool:
    """A real boolean for a flag that may arrive as the string ``"false"``.

    ``bool("false")`` is ``True``, so a model that passes the OpenAEV query
    literal ``"false"`` would otherwise flip the flag on. Only ``True`` or a
    case-insensitive ``"true"`` is truthy here.
    """
    return value is True or str(value).strip().lower() == "true"


def _fmt_exercise(e: dict, base_url: str = "") -> str:
    eid = e.get("exercise_id", "N/A")
    lines = [
        f"[Simulation] {e.get('exercise_name', '?')}",
        f"  ID: {eid}",
        f"  status: {e.get('exercise_status', '?')}",
    ]
    if e.get("exercise_category"):
        lines.append(f"  category: {e.get('exercise_category')}")
    if e.get("exercise_severity"):
        lines.append(f"  severity: {e.get('exercise_severity')}")
    lines.extend(_simulation_state_lines(e))
    link = _aev_link(base_url, "exercise", eid)
    if link:
        lines.append(link)
    return "\n".join(lines)


def _scenario_inject_rows(payload: Any) -> list[dict[str, Any]]:
    """The injects of a GET /api/scenarios/{id}/injects answer (list or page)."""
    rows = payload.get("content") if isinstance(payload, dict) else payload
    return [r for r in rows if isinstance(r, dict) and r.get("inject_id")] if isinstance(rows, list) else []


#: Injects whose start delays differ by less than this may run side by side.
_CONCURRENT_WINDOW_SECONDS = 300


def _inject_targets(row: dict[str, Any]) -> set[str]:
    """The assets and asset groups an inject row targets, as ``asset:ID`` / ``group:ID``."""
    return {f"asset:{a}" for a in _relation_ids(row.get("inject_assets"), "asset_id")} | {
        f"group:{g}" for g in _relation_ids(row.get("inject_asset_groups"), "asset_group_id")
    }


def _inject_delay(row: dict[str, Any]) -> int:
    try:
        return int(row.get("inject_depends_duration") or 0)
    except (TypeError, ValueError):
        return 0


def _overlapping_cleanup_errors(read: list[tuple[dict[str, Any], str, dict[str, Any]]]) -> list[str]:
    """ERROR lines for an enabled inject whose cleanup recursively removes a folder
    another enabled inject on the same targets uses at an overlapping delay
    (xtm-one #4900): run side by side, the cleanup deletes the other inject's
    files and its result is wrong with no error anywhere."""
    lines: list[str] = []
    for row, label, payload in read:
        cleanup = str(payload.get("payload_cleanup_command") or "")
        if not recursive_cleanup_roots(cleanup):
            continue
        targets = _inject_targets(row)
        for other_row, other_label, other_payload in read:
            if other_row is row or not (targets & _inject_targets(other_row)):
                continue
            if abs(_inject_delay(row) - _inject_delay(other_row)) >= _CONCURRENT_WINDOW_SECONDS:
                continue
            roots = overlapping_cleanup_roots(cleanup, str(other_payload.get("command_content") or ""))
            if roots:
                lines.append(
                    f"ERROR overlapping_cleanup: inject {label} cleans up {', '.join(roots)} recursively while "
                    f"inject {other_label} uses that folder on the same targets at an overlapping delay; "
                    "the cleanup deletes its files mid-run. Scope the cleanup to this payload's own folder "
                    "(fork the payload) before any launch."
                )
    return lines


#: The longest spacing a launch accepts (a day), so a typo never parks a run for weeks.
_MAX_STAGGER_SECONDS = 86400
#: #5431: the refusal of a case launch naming an inject its validation gate did not approve; #5684 reads it.
_OUTSIDE_APPROVED = "outside the injects the validation gate approved"


@dataclass
class _CaseLaunchGuard:
    """#6600: what one case launch must neither undo nor let in when ``replace`` runs at the same time."""

    #: The injects the launch runs.
    runs: list[str] = field(default_factory=list)
    #: The injects enabled before the launch (one enabled out of band since the gate left out).
    was_on: set[str] = field(default_factory=set)
    #: The injects found retired by ``replace``, with their successor in words: never enabled.
    replaced: dict[str, str] = field(default_factory=dict)
    #: The scenario's injects as read back after the launch, None while not read.
    rows: list[dict[str, Any]] | None = None


def _replaced_text(found: tuple[str, str]) -> str:
    """The successor :func:`superseded_by` found, in words."""
    return f"replaced by {found[0]} on {found[1]}"


def staggered_delays(rows: list[dict[str, Any]], stagger_seconds: int) -> dict[str, int]:
    """New start delays that space *rows* at least *stagger_seconds* apart, order kept (pure).

    The rows are taken by their current delay; the first keeps it and each next one starts at its own
    delay or *stagger_seconds* after the previous one, whichever is later. Keyed by ``inject_id``.
    """
    ordered = sorted(enumerate(rows), key=lambda pair: (_inject_delay(pair[1]), pair[0]))
    out: dict[str, int] = {}
    previous: int | None = None
    for _, row in ordered:
        delay = _inject_delay(row)
        if previous is not None:
            delay = max(delay, previous + stagger_seconds)
        out[str(row["inject_id"])] = delay
        previous = delay
    return out


def _stagger_plan(rows: list[dict[str, Any]], stagger_seconds: int) -> tuple[dict[str, int], list[str]]:
    """The optional spacing of a launch: new delays of the unchained *rows*, and the chained ones left as they are.

    A chained inject (``inject_depends_on``) counts its delay from its parent and is never moved.
    Nothing is spaced when *stagger_seconds* is 0.
    """
    if stagger_seconds <= 0:
        return {}, []
    chained = [str(r["inject_id"]) for r in rows if r.get("inject_depends_on")]
    return staggered_delays([r for r in rows if not r.get("inject_depends_on")], stagger_seconds), chained


def sample_targets_change(stored: dict[str, Any], asset_ids: list[str]) -> dict[str, Any]:
    """The inject change that targets exactly *asset_ids*, no group.

    The relations are what OpenAEV targets; a content that also names
    ``assets`` / ``asset_groups`` is aligned so the copy never carries the
    group back through its content.

    #6668: a content whose target type is ``asset-groups`` makes the group
    just emptied mandatory, so OpenAEV would refuse to run it: the type
    becomes ``assets``. An inject on its own target list keeps it (no change),
    and any other target type is left as stored.
    """
    if own_target_list(stored) is not None:
        return {}
    change: dict[str, Any] = {"inject_assets": list(asset_ids), "inject_asset_groups": []}
    content = stored.get("inject_content")
    if not isinstance(content, dict):
        return change
    aligned = dict(content)
    if "assets" in aligned:
        aligned["assets"] = list(asset_ids)
    if "asset_groups" in aligned:
        aligned["asset_groups"] = []
    if target_selector(content) == "asset-groups":
        aligned["target_selector"] = "assets"
    if aligned != content:
        change["inject_content"] = aligned
    return change


def own_target_list(stored: dict[str, Any]) -> list[str] | None:
    """The targets an inject names in its own content (``target_selector`` ``manual``), else None.

    #6668: its injector reads that list and never the inject's assets, so no retarget reaches it.
    """
    content = stored.get("inject_content")
    if not isinstance(content, dict) or target_selector(content) != "manual":
        return None
    return _manual_content_targets(content)


def inject_decides(stored: dict[str, Any]) -> bool:
    """Whether an inject can decide a case (#4584): it carries at least one expectation.

    An inject with no expectation ends INCONCLUSIVE by construction: on a case
    scenario it is disabled before the launch, never run on the case assets.
    """
    if stored.get("inject_expectations"):
        return True
    content = stored.get("inject_content")
    return isinstance(content, dict) and bool(content.get("expectations"))


def _contract_ref(raw: Any) -> str:
    """The injector contract id of an inject's ``inject_injector_contract``."""
    if isinstance(raw, dict):
        raw = raw.get("injector_contract_id")
    return str(raw or "")


def _inject_signature(row: dict[str, Any]) -> tuple[str, str, str]:
    """What a scenario copy keeps of an inject: title, contract and delay.

    OpenAEV mints new inject ids on a scenario copy, so the copy's injects are
    matched to the original ones by this signature, in order.
    """
    return (
        str(row.get("inject_title") or ""),
        _contract_ref(row.get("inject_injector_contract")),
        str(row.get("inject_depends_duration") or 0),
    )


def platform_mismatches(contract_platforms: list[str], asset_platforms: dict[str, str]) -> list[str]:
    """The sampled assets an inject of *contract_platforms* cannot run on.

    A contract that names no platform runs anywhere. An asset whose platform
    could not be read never matches a contract that names one, so an inject is
    never retargeted onto a host whose platform is unknown.
    """
    if not contract_platforms:
        return []
    allowed = {p.lower() for p in contract_platforms}
    return [a for a, p in asset_platforms.items() if p.lower() not in allowed]


#: The ``UpdateExerciseInput`` fields a simulation rename sends back, read from its GET (#4584):
#: the update replaces the fields it carries, so the stored ones go with the new name.
_EXERCISE_NAME_CARRY = (
    "exercise_subtitle",
    "exercise_description",
    "exercise_category",
    "exercise_main_focus",
    "exercise_severity",
    "exercise_tags",
    "exercise_mail_from",
    "exercise_mails_reply_to",
    "exercise_message_header",
    "exercise_message_footer",
)


def register(
    base_url: str,
    headers: dict[str, str],
    executor: CallableToolExecutor,
    *,
    persist_file_fn: PersistFileFn | None = None,
) -> list[ToolDefinition]:
    def _exercise_input(
        name: str,
        subtitle: str,
        description: str,
        category: str,
        main_focus: str,
        severity: str,
        tags: list[str] | None,
    ) -> dict:
        body: dict = {}
        if name:
            body["exercise_name"] = name
        if subtitle:
            body["exercise_subtitle"] = subtitle
        if description:
            body["exercise_description"] = description
        if category:
            body["exercise_category"] = category
        if main_focus:
            body["exercise_main_focus"] = main_focus
        if severity:
            body["exercise_severity"] = severity
        if tags is not None:
            body["exercise_tags"] = tags
        return body

    async def _asset_platforms(asset_ids: list[str]) -> dict[str, str]:
        """The platform of each sampled asset, empty when it cannot be read."""
        out: dict[str, str] = {}
        for asset_id in asset_ids:
            platform = ""
            for path in (f"/api/endpoints/{asset_id}", f"/api/assets/{asset_id}"):
                resp, err = await _api(base_url, headers, "get", path, "read sample asset")
                data = resp.json() if not err and resp is not None else None
                if isinstance(data, dict):
                    platform = str(data.get("endpoint_platform") or data.get("asset_platform") or "")
                    break
            out[asset_id] = platform
        return out

    async def _contract_platforms(row: dict[str, Any], cache: dict[str, list[str] | None]) -> list[str] | None:
        """The platforms of an inject's injector contract, ``None`` when unreadable."""
        raw = row.get("inject_injector_contract")
        if isinstance(raw, dict) and isinstance(raw.get("injector_contract_platforms"), list):
            return [str(p) for p in raw["injector_contract_platforms"] if p]
        contract_id = _contract_ref(raw)
        if not contract_id:
            return None
        if contract_id not in cache:
            resp, err = await _api(
                base_url, headers, "get", f"/api/injector_contracts/{contract_id}", "read injector contract"
            )
            data = resp.json() if not err and resp is not None else None
            platforms = data.get("injector_contract_platforms") if isinstance(data, dict) else None
            if isinstance(data, dict) and platforms is None:
                platforms = []
            cache[contract_id] = [str(p) for p in platforms if p] if isinstance(platforms, list) else None
        return cache[contract_id]

    async def _get_json(path: str, action: str) -> tuple[Any, str | None]:
        resp, err = await _api(base_url, headers, "get", path, action)
        if err or resp is None:
            return None, err or "no response"
        return resp.json(), None

    async def _search_names(path: str, field: str, text: str) -> set[str]:
        resp, err = await _api(
            base_url, headers, "post", path, "search copy siblings", json=_search_body(size=100, text_search=text)
        )
        return set() if err else names_of(json_of(resp), field)

    async def _rename_scenario(copy_id: str, purpose: str) -> tuple[str, str | None]:
        """#4584: the scenario copy named ``<original> - <purpose> <id8> <date>``, never ``(duplicate)``."""

        async def write(current: dict[str, Any], name: str) -> str | None:
            body = {f: current[f] for f in _SCENARIO_UPDATE_FIELDS if current.get(f) is not None}
            body["scenario_name"] = name
            _, err = await _api(base_url, headers, "put", f"/api/scenarios/{copy_id}", "name scenario copy", json=body)
            return err

        return await rename_copy(
            lambda: _get_json(f"/api/scenarios/{copy_id}", "read scenario copy"),
            write,
            "scenario_name",
            purpose=purpose,
            ref=copy_id,
            siblings=lambda base: _search_names("/api/scenarios/search", "scenario_name", base),
        )

    async def _rename_simulation(copy_id: str, purpose: str) -> tuple[str, str | None]:
        """#4584: the simulation copy named like every OpenAEV copy (:mod:`.copy_naming`)."""

        async def write(current: dict[str, Any], name: str) -> str | None:
            body = {k: current[k] for k in _EXERCISE_NAME_CARRY if current.get(k) is not None}
            body["exercise_name"] = name
            _, err = await _api(
                base_url, headers, "put", f"/api/exercises/{copy_id}", "name simulation copy", json=body
            )
            return err

        return await rename_copy(
            lambda: _get_json(f"/api/exercises/{copy_id}", "read simulation copy"),
            write,
            "exercise_name",
            purpose=purpose,
            ref=copy_id,
            siblings=lambda base: _search_names("/api/exercises/search", "exercise_name", base),
        )

    async def _destructive_inject_errors(rows_json: Any, err: str | None) -> list[str]:
        """ERROR lines for the enabled injects whose payload is destructive with no
        cleanup (xtm-one #4108), so the launch approval sees them first."""
        if err:
            return [f"Cleanup check not run: the scenario's injects could not be read ({err})."]
        errors: list[str] = await session_context_lines(_get_json, _scenario_inject_rows(rows_json))
        unread: list[str] = []
        payloads: dict[str, dict[str, Any] | None] = {}
        read: list[tuple[dict[str, Any], str, dict[str, Any]]] = []
        for row in _scenario_inject_rows(rows_json):
            if row.get("inject_enabled") is False:
                continue
            raw = row.get("inject_injector_contract")
            contract_id = _contract_ref(raw)
            if not contract_id:
                continue
            if contract_id not in payloads:
                payloads[contract_id], _ = await read_contract_payload(_get_json, contract_id, raw)
            payload = payloads[contract_id]
            label = f"{row['inject_id']} ({row.get('inject_title') or 'untitled'})"
            if payload is None:
                unread.append(label)
                continue
            read.append((row, label, payload))
            if destructive_without_cleanup(payload):
                errors.append(
                    f"ERROR destructive_without_cleanup: inject {label} is enabled and "
                    f"{describe_destructive(payload)} with no cleanup command; every run leaves that change on the targets. "
                    "Disable it or give its payload a cleanup command before any launch."
                )
        errors.extend(_overlapping_cleanup_errors(read))
        if unread:
            errors.append("Cleanup not checked (payload not read) for: " + ", ".join(unread) + ".")
        return errors

    async def _sample_plan(
        scenario_id: str,
        asset_ids: list[str],
        inject_ids: list[str],
        approved: list[str] | None = None,
        *,
        copied: bool = False,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str], str]:
        """Which injects of the scenario a sample copy runs, read before any write.

        Returns ``(rows, kept, excluded, refusal)``: every inject of the
        original, the ones the copy runs (each with its contract platforms),
        the lines of the enabled injects left out for their platform, and a
        refusal that stops the launch before anything is created. Named
        injects are never left out: one that is unknown, disabled or does not
        run on every sampled asset's platform refuses the launch.

        #5431: *approved* is the set a case's validation gate approved (in place only). An inject
        named outside it refuses the launch; without *inject_ids* the plan is the approved set,
        never the scenario's enabled state, and an approved inject built disabled for safety is
        planned (the caller enables it for the launch). An approved inject that is not of the
        scenario or does not run on the sampled platforms is left out with its reason.

        #6668: an inject on its own target list cannot be sampled on a copy (*copied*): it is left out
        like a platform mismatch. In place it is kept, whatever the sampled platforms.
        """
        resp, err = await _api(
            base_url, headers, "get", f"/api/scenarios/{scenario_id}/injects", "list scenario injects"
        )
        if err:
            return [], [], [], f"the scenario's injects could not be read ({err})."
        rows = _scenario_inject_rows(resp.json() if resp is not None else None)
        by_id = {str(r["inject_id"]): r for r in rows}
        named = bool(inject_ids)
        unapproved: list[str] = []
        if approved is not None:
            outside = [i for i in inject_ids if i not in approved]
            if outside:
                return (
                    rows,
                    [],
                    [],
                    (
                        f"inject(s) {', '.join(outside)} are {_OUTSIDE_APPROVED} "
                        f"({', '.join(approved)}); a case launch runs only those."
                    ),
                )
            unapproved = [f"{i}: not an inject of scenario {scenario_id}" for i in approved if i not in by_id]
            if named:
                unknown = [i for i in inject_ids if i not in by_id]
                if unknown:
                    return rows, [], [], f"inject(s) {', '.join(unknown)} are not injects of scenario {scenario_id}."
            candidates = [by_id[i] for i in (inject_ids or approved) if i in by_id]
        elif inject_ids:
            unknown = [i for i in inject_ids if i not in by_id]
            if unknown:
                return rows, [], [], f"inject(s) {', '.join(unknown)} are not injects of scenario {scenario_id}."
            disabled = [i for i in inject_ids if by_id[i].get("inject_enabled") is False]
            if disabled:
                return rows, [], [], f"inject(s) {', '.join(disabled)} are disabled and stay disabled."
            candidates = [by_id[i] for i in inject_ids]
        else:
            candidates = [r for r in rows if r.get("inject_enabled") is not False]
        if not candidates:
            if unapproved:
                return rows, [], [], "none of the approved injects is in the scenario: " + "; ".join(unapproved) + "."
            return rows, [], [], "the scenario holds no enabled inject."
        platforms = await _asset_platforms(asset_ids) if asset_ids else {}
        cache: dict[str, list[str] | None] = {}
        kept: list[dict[str, Any]] = []
        excluded: list[str] = []
        own_listed = False
        for row in candidates:
            own = own_target_list(row) if asset_ids else None
            if own is not None and not copied:
                # In place it keeps its list: the sampled assets' platforms do not matter to it.
                kept.append({"row": row, "platforms": []})
                continue
            contract_platforms = await _contract_platforms(row, cache)
            reason = ""
            if own is not None:
                own_listed = True
                reason = (
                    f"it runs on its own target list ({', '.join(own) or 'empty'}), "
                    "so the copy would not measure only the sampled assets"
                )
            elif contract_platforms is None and asset_ids:
                reason = "its injector contract could not be read, so its platforms are unknown"
            elif asset_ids:
                off = platform_mismatches(contract_platforms or [], platforms)
                if off:
                    hosts = ", ".join(f"{a} ({platforms[a] or 'platform not read'})" for a in off)
                    reason = f"its contract runs on {', '.join(contract_platforms or [])}, not on {hosts}"
            if not reason:
                kept.append({"row": row, "platforms": contract_platforms or []})
                continue
            line = f"{row['inject_id']} ({row.get('inject_title') or 'untitled'}): {reason}"
            if named:
                never = "An inject is never retargeted across platforms or off its own target list."
                return rows, [], [], f"inject {line}. {never}"
            excluded.append(line)
        excluded += unapproved
        if not kept and approved is not None:
            return (
                rows,
                [],
                [],
                "no approved inject runs on the sampled assets' platforms: " + "; ".join(excluded) + ".",
            )
        if not kept:
            return (
                rows,
                [],
                [],
                (
                    "no enabled inject of the scenario "
                    + (
                        "can run on the sampled assets alone: "
                        if own_listed
                        else "runs on the sampled assets' platforms: "
                    )
                    + "; ".join(excluded)
                    + "."
                ),
            )
        return rows, kept, excluded, ""

    async def _sample_copy(
        scenario_id: str, asset_ids: list[str], inject_ids: list[str], stagger_seconds: int = 0
    ) -> tuple[str, str]:
        """A copy of the scenario holding only the injects the sample runs.

        With *stagger_seconds* the copy's injects (chained ones excepted) start at least that many
        seconds apart; the original keeps its delays.

        With *asset_ids* every kept inject targets exactly those assets (no
        group) and an inject whose contract platforms do not match them is
        never retargeted, nor is one on its own target list (#6668): both are left out;
        with *inject_ids* the copy keeps only those injects.
        Returns ``(copy_id, note)``; an empty copy_id means nothing was
        launched and *note* says why. The original scenario is never written.
        A copy that cannot be fully narrowed is deleted, so nothing outside
        the sample can be reached through it.
        """
        rows, kept, excluded, refusal = await _sample_plan(scenario_id, asset_ids, inject_ids, copied=True)
        if refusal:
            return "", f"Sample launch refused: {refusal} Nothing was launched."
        resp, err = await _api(base_url, headers, "post", f"/api/scenarios/{scenario_id}", "duplicate scenario")
        if err:
            return "", f"Sample launch refused: the scenario could not be copied. {err} Nothing was launched."
        copy = resp.json() if resp is not None else None
        copy_id = str(copy.get("scenario_id") or "") if isinstance(copy, dict) else ""
        if not copy_id:
            return "", "Sample launch refused: OpenAEV returned no id for the copy. Nothing was launched."
        copy_label, rename_err = await _rename_scenario(copy_id, "sample")

        async def _drop(reason: str) -> tuple[str, str]:
            _, del_err = await _api(base_url, headers, "delete", f"/api/scenarios/{copy_id}", "delete sample copy")
            left = f" The copy {copy_id} could not be deleted ({del_err}): delete it." if del_err else ""
            return "", f"Sample launch refused: {reason} Nothing was launched.{left}"

        resp, err = await _api(base_url, headers, "get", f"/api/scenarios/{copy_id}/injects", "list copy injects")
        if err:
            return await _drop(f"the copy's injects could not be read ({err}).")
        copy_rows = _scenario_inject_rows(resp.json() if resp is not None else None)
        pending: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        for row in copy_rows:
            pending.setdefault(_inject_signature(row), []).append(row)
        copy_of: dict[str, dict[str, Any]] = {}
        for row in rows:
            same = pending.get(_inject_signature(row))
            if not same:
                return await _drop("the copy's injects do not match the scenario's one for one.")
            copy_of[str(row["inject_id"])] = same.pop(0)
        if len(copy_rows) != len(rows):
            return await _drop("the copy's injects do not match the scenario's one for one.")
        kept_ids = {str(k["row"]["inject_id"]) for k in kept}
        for original_id, row in copy_of.items():
            if original_id in kept_ids:
                continue
            _, err = await _api(
                base_url,
                headers,
                "delete",
                f"/api/scenarios/{copy_id}/injects/{row['inject_id']}",
                "remove inject from sample copy",
            )
            if err:
                return await _drop(f"inject {row.get('inject_id')} could not be removed from the copy ({err}).")
        runs = [(k, copy_of[str(k["row"]["inject_id"])]) for k in kept]
        staggered, chained = _stagger_plan([k["row"] for k in kept], stagger_seconds)
        #: #6668: the copy's injects OpenAEV answers as not ready once retargeted, by copy inject id.
        not_ready: dict[str, str] = {}
        for k, row in runs:
            delay = staggered.get(str(k["row"]["inject_id"]))
            if not asset_ids and delay is None:
                continue
            # The full inject, as the inject update reads it: a list row may
            # leave relations out, and the PUT would store them empty.
            one, err = await _api(
                base_url,
                headers,
                "get",
                f"/api/scenarios/{copy_id}/injects/{row['inject_id']}",
                "read sample inject",
            )
            if err:
                return await _drop(f"inject {row.get('inject_id')} could not be read ({err}).")
            stored = one.json() if one is not None else None
            stored = stored if isinstance(stored, dict) else {}
            change = sample_targets_change(stored, asset_ids) if asset_ids else {}
            if delay is not None:
                change["inject_depends_duration"] = delay
            body, refusal = stored_inject_input(stored, change)
            if refusal:
                return await _drop(f"inject {row.get('inject_id')}: {refusal}")
            answered, err = await _api(
                base_url,
                headers,
                "put",
                f"/api/scenarios/{copy_id}/injects/{row['inject_id']}",
                "retarget sample inject" if asset_ids else "space sample inject",
                json=body,
            )
            if err:
                return await _drop(f"inject {row.get('inject_id')} could not be retargeted ({err}).")
            unready = readiness_line(json_of(answered))
            if unready:
                original = k["row"]
                label = f"{original['inject_id']} ({original.get('inject_title') or 'untitled'})"
                not_ready[str(row["inject_id"])] = f"{label}: {unready}"
        if len(not_ready) == len(runs):
            return await _drop("no inject is ready to run: " + "; ".join(not_ready.values()))
        if asset_ids:
            scope = (
                f"its copy {copy_id} targets exactly {len(asset_ids)} asset(s) [{', '.join(asset_ids)}] "
                f"on {len(runs)} inject(s), no asset group. The result measures only these assets."
            )
        else:
            scope = f"its copy {copy_id} runs {len(runs)} inject(s) on the scenario's own targets."
        lines = [
            f"Sample scope: scenario {scenario_id} left unchanged; {scope}",
            (
                f"The copy is named '{copy_label}'."
                if not rename_err and copy_label
                else f"The copy keeps OpenAEV's '(duplicate)' name: the rename failed ({rename_err})."
            ),
            f"Injects the copy runs ({len(runs) - len(not_ready)}):",
        ]
        lines += [
            f"- {row.get('inject_id')} (copy of {k['row']['inject_id']}) "
            f"{k['row'].get('inject_title') or 'untitled'}, platforms: {', '.join(k['platforms']) or 'any'}"
            for k, row in runs
            if str(row["inject_id"]) not in not_ready
        ]
        if not_ready:
            lines.append(f"Not ready, ended in ERROR by OpenAEV before they run ({len(not_ready)}):")
            lines += [f"- {line}" for line in not_ready.values()]
        if excluded:
            lines.append("Left out of the copy, never retargeted across platforms or off their own target list:")
            lines += [f"- {line}" for line in excluded]
        if staggered:
            values = sorted(staggered.values())
            lines.append(
                f"Spaced on the copy only (stagger_seconds={stagger_seconds}): {len(staggered)} inject(s) now "
                f"start {values[0]} to {values[-1]} s after the launch, at least {stagger_seconds} s apart; "
                f"scenario {scenario_id} keeps its delays."
            )
        if chained:
            lines.append("Not spaced (their delay counts from a parent inject): " + ", ".join(chained) + ".")
        return copy_id, "\n".join(lines)

    async def _complete_in_place(
        scenario_id: str,
        asset_ids: list[str],
        inject_ids: list[str],
        case_id: str,
        stagger_seconds: int = 0,
        approved: list[str] | None = None,
        filed: dict[str, bool] | None = None,
        safety: dict[str, dict[str, Any]] | None = None,
        *,
        guard: _CaseLaunchGuard,
    ) -> tuple[bool, str, list[str], dict[str, int], list[str], dict[str, bool]]:
        """#4584: complete a case's own scenario in place before it is launched.

        Returns ``(ok, note, restore, delays, redisable, expected)``. #5482: *expected* is the activation
        every inject of the scenario must hold once the simulation is created: its state as read before any
        write, except an inject *filed* (the activations the validation gate recorded when it was filed)
        as disabled and found enabled now, enabled out of band since the gate: that one is expected
        disabled, run only when approved, and named in the note.

        *restore* (#4934 review) lists the deciding injects a sample (asset_ids or
        inject_ids) disabled only because the sample does not run them: the caller
        re-enables them once the simulation is created, so a later default or
        full-scope launch runs every inject again and never records a pass over
        injects that never ran.

        The case owns its scenario: no copy. Every enabled inject that is not run
        (outside *inject_ids*, or off the case assets' platforms) or that cannot
        decide the case (:func:`inject_decides`) is disabled; disabled injects
        (placeholders) stay disabled; with *asset_ids* each kept inject targets
        exactly those assets, no asset group. Everything is read before the first
        write, so a refusal changes nothing.

        #5431: *approved* is the inject set the case's validation gate approved. Only those run: an
        enabled inject outside it is disabled for this launch and re-enabled after it (in *restore*),
        and an approved inject built disabled for safety that runs on the sampled platforms is enabled
        for this launch and disabled again after it (*redisable*). The note lists the approved injects
        that run, those left disabled and why, and confirms nothing outside the approved set runs.

        #6668: an inject on its own target list (:func:`own_target_list`) keeps it and runs on it, and the
        note names that list. An inject OpenAEV answers as not ready is named with its missing field; when
        none is ready nothing is launched.

        #6026: *safety* is the payload each inject disabled for safety carried when the gate was filed. Such
        an inject is never enabled for the launch while it runs that payload (same contract and content): a
        cleanup command added alone does not make it safe. The launch is refused, names it with its reason
        and changes nothing; once its payload is rebuilt (a new contract) it runs as any approved inject.

        #6600: *guard* receives what the launch runs and every inject found retired by ``replace``. A scenario
        that changed since it was planned (an inject retired or added) stops the launch before it starts.
        """
        rows, kept, excluded, refusal = await _sample_plan(scenario_id, asset_ids, inject_ids, approved)
        if refusal:
            return False, f"Case validation refused: {refusal} Nothing was changed or launched.", [], {}, [], {}
        kept_ids = {str(k["row"]["inject_id"]) for k in kept}
        # #5482: the activation of every inject before any write; an inject the gate was filed with disabled
        # and found enabled now was enabled out of band (an activation call, the OpenAEV screen): the launch
        # leaves it disabled again, whatever it runs.
        expected = {str(r["inject_id"]): r.get("inject_enabled") is not False for r in rows}
        out_of_band = sorted(i for i, on in expected.items() if on and (filed or {}).get(i) is False)
        for iid in out_of_band:
            expected[iid] = False
        stored_of: dict[str, dict[str, Any]] = {}
        built_off: set[str] = set()
        for row in rows:
            iid = str(row["inject_id"])
            if row.get("inject_enabled") is False or iid in out_of_band:
                if row.get("inject_enabled") is False and (approved is None or iid not in kept_ids):
                    continue
                if iid in kept_ids:
                    built_off.add(iid)
            stored, err = await _get_json(f"/api/scenarios/{scenario_id}/injects/{iid}", "read case inject")
            if err or not isinstance(stored, dict):
                return (
                    False,
                    (
                        f"Case validation refused: inject {iid} could not be read ({err or 'no body'}). "
                        "Nothing was changed or launched."
                    ),
                    [],
                    {},
                    [],
                    {},
                )
            stored_of[iid] = stored
        # #5478: an approved inject retired by 'replace' is never run by a launch, found disabled or (#6600)
        # still enabled; only one built disabled for safety is enabled. The refusal names the successor.
        retired = {i: found for i, stored in stored_of.items() if (found := superseded_by(stored))}
        retired_lines = [
            f"inject {i} ({stored_of[i].get('inject_title') or 'untitled'}) was replaced by {found[0]} on "
            f"{found[1]}: approve {found[0]}"
            for i, found in sorted(retired.items())
            if approved is not None and i in kept_ids
        ]
        if retired_lines:
            return (
                False,
                (
                    "Case validation refused: an approved inject was retired on purpose and is never re-enabled: "
                    + "; ".join(retired_lines)
                    + ". File the validation gate again with the successor in approved_inject_ids. "
                    "Nothing was changed or launched."
                ),
                [],
                {},
                [],
                {},
            )
        from app.services.ctem.validation.validation_scenario import same_payload

        recorded = safety or {}
        unsafe_lines = [
            f"inject {i} ({stored_of[i].get('inject_title') or 'untitled'}) still runs the payload it was "
            "disabled for safety with" + (f" ({recorded[i]['reason']})" if recorded[i].get("reason") else "")
            for i in sorted(built_off)
            if i in recorded and i not in retired and same_payload(recorded[i], stored_of[i])
        ]
        if unsafe_lines:
            return (
                False,
                (
                    "Case validation refused: an approved inject disabled for safety is never enabled with its "
                    "payload unchanged, and a cleanup command added does not make it safe: "
                    + "; ".join(unsafe_lines)
                    + ". Rebuild it as a new safe-by-design payload and file the validation gate again, or leave "
                    "it out of approved_inject_ids (not tested). Nothing was changed or launched."
                ),
                [],
                {},
                [],
                {},
            )
        # #6600: any other retired inject found enabled does not run and is left disabled, never restored.
        guard.replaced = {i: _replaced_text(found) for i, found in retired.items()}
        guard.was_on = {i for i, on in expected.items() if on}
        runs = [i for i in stored_of if i in kept_ids and i not in retired and inject_decides(stored_of[i])]
        guard.runs = runs
        left_off = [
            f"- {i} ({stored_of[i].get('inject_title') or 'untitled'}): approved, left disabled, "
            "no expectation, cannot decide the case"
            for i in sorted(built_off)
            if i not in runs and i not in out_of_band
        ]
        if not runs:
            return (
                False,
                (
                    "Case validation refused: no "
                    + ("approved" if approved is not None else "enabled")
                    + " inject of the case scenario can decide the case "
                    "(each one lacks an expectation, was replaced or does not run on the case assets). "
                    + "".join(f"Inject {i} was {why}. " for i, why in guard.replaced.items())
                    + "Nothing was changed or launched."
                ),
                [],
                {},
                [],
                {},
            )
        sampled = bool(asset_ids or inject_ids) or approved is not None
        # Optional spacing: the run injects (chained ones excepted) start at least stagger_seconds apart
        # for this launch; *delays* holds each moved inject's own delay, written back by the caller once
        # the simulation is created.
        staggered, chained = _stagger_plan([stored_of[i] for i in runs], stagger_seconds)
        original_delay = {i: _inject_delay(stored_of[i]) for i in staggered}
        moved = {i: d for i, d in staggered.items() if d != original_delay[i]}
        delays: dict[str, int] = {}
        off: list[str] = []
        restore: list[str] = []
        redisable: list[str] = []
        targeted: list[str] = []
        own_lists: dict[str, list[str]] = {}
        not_ready: dict[str, str] = {}
        kept_off: list[str] = []
        for iid, stored in stored_of.items():
            if iid in runs or (iid in built_off and iid not in out_of_band):
                continue
            _, err = await _api(
                base_url,
                headers,
                "put",
                f"/api/scenarios/{scenario_id}/injects/{iid}/activation",
                "disable non-deciding case inject",
                json={"inject_enabled": False},
            )
            if err:
                return (
                    False,
                    f"Case validation stopped: inject {iid} could not be disabled ({err}). Nothing was launched.",
                    restore,
                    delays,
                    redisable,
                    expected,
                )
            if iid in guard.replaced:
                why = f"{guard.replaced[iid]}, retired on purpose, left disabled"
            elif iid in out_of_band:
                why = "it was disabled when the validation gate was filed and enabled since out of band, left disabled"
            elif approved is not None and iid not in approved:
                why = "not approved by the validation gate, re-enabled once the simulation is created"
                restore.append(iid)
            elif not inject_decides(stored):
                why = "no expectation, cannot decide the case"
            elif sampled:
                why = "not run by this sample, re-enabled once the simulation is created"
                restore.append(iid)
            else:
                why = "not run on the case assets"
            if iid not in restore:
                # #5482: a disable this launch keeps (#4584) is the state the read-back expects.
                expected[iid] = False
                kept_off.append(iid)
            off.append(f"- {iid} ({stored.get('inject_title') or 'untitled'}): disabled, {why}")

        def _stopped(
            what: str,
            then: str = "Launch again, or, to run a successor, file the validation gate again with it in "
            "approved_inject_ids.",
        ) -> tuple[bool, str, list[str], dict[str, int], list[str], dict[str, bool]]:
            """Nothing is launched and the caller puts the scenario back; *then* says what to do next.

            #6600: the scenario is no longer the one planned. #6668: no inject is ready to run.
            """
            stays = ""
            if targeted:
                stays += f" The case assets stay the targets of {', '.join(targeted)}; the next launch sets them again."
            if kept_off:
                stays += f" Left disabled, a case launch does not run them: {', '.join(kept_off)}."
            return (
                False,
                f"Case validation stopped: {what}. Nothing was "
                f"launched; the activations and delays this launch changed are put back.{stays} {then}",
                restore,
                delays,
                redisable,
                expected,
            )

        for iid in [i for i in runs if asset_ids or i in moved]:
            # #6600: the PUT replaces every field, so its body is built from a read made right before it: a
            # stale one would erase the line 'replace' wrote since and enable the retired inject again.
            fresh, err = await _get_json(f"/api/scenarios/{scenario_id}/injects/{iid}", "read case inject to update")
            if err or not isinstance(fresh, dict):
                return _stopped(f"inject {iid} could not be read again before its update ({err or 'no body'})")
            found = superseded_by(fresh)
            if found:
                guard.replaced[iid] = _replaced_text(found)
                return _stopped(f"since the launch was planned, inject {iid} was {guard.replaced[iid]}")
            change = sample_targets_change(fresh, asset_ids) if asset_ids else {}
            if iid in moved:
                change["inject_depends_duration"] = moved[iid]
            body, bad = stored_inject_input(fresh, change)
            if bad:
                return (
                    False,
                    f"Case validation stopped: inject {iid}: {bad} Nothing was launched.",
                    restore,
                    delays,
                    redisable,
                    expected,
                )
            answered, err = await _api(
                base_url,
                headers,
                "put",
                f"/api/scenarios/{scenario_id}/injects/{iid}",
                "target case inject at the case assets" if asset_ids else "space case inject for this launch",
                json=body,
            )
            if err:
                return (
                    False,
                    f"Case validation stopped: inject {iid} could not be retargeted ({err}). Nothing was launched.",
                    restore,
                    delays,
                    redisable,
                    expected,
                )
            if asset_ids:
                own = own_target_list(fresh)
                if own is None:
                    targeted.append(iid)
                else:
                    own_lists[iid] = own
            if iid in moved:
                delays[iid] = _inject_delay(fresh)
            # #6668: only the update answers the inject's readiness; the scenario inject read carries none.
            unready = readiness_line(json_of(answered))
            if unready:
                not_ready[iid] = unready
        if all(i in not_ready for i in runs):
            return _stopped(
                "no inject is ready to run: "
                + "; ".join(
                    f"{i} ({stored_of[i].get('inject_title') or 'untitled'}): {not_ready[i].rstrip('.')}" for i in runs
                ),
                then="Fill the missing field(s), then launch again.",
            )
        # #5431: the approved injects built disabled for safety run for this launch only (after the
        # retarget, whose full PUT carries the stored activation), and are disabled again after it.
        for iid in [i for i in runs if i in built_off]:
            replaced, err = await _enable_unless_replaced(
                scenario_id, iid, "enable approved case inject for this launch"
            )
            if replaced:
                guard.replaced[iid] = replaced
                return _stopped(f"since the launch was planned, inject {iid} was {replaced}")
            if err:
                return (
                    False,
                    f"Case validation stopped: approved inject {iid} could not be enabled ({err}). Nothing was launched.",
                    restore,
                    delays,
                    redisable,
                    expected,
                )
            redisable.append(iid)
        target = (
            f"exactly {len(asset_ids)} case asset(s) [{', '.join(asset_ids)}], no asset group"
            if asset_ids
            else "the scenario's own targets"
        )
        ready = [i for i in runs if i not in not_ready]
        on_target = [i for i in ready if i not in own_lists]
        counts = [f"{len(on_target)} inject(s) run on {target}"] if on_target else []
        if len(ready) > len(on_target):
            counts.append(
                f"{len(ready) - len(on_target)} inject(s) run on their own target list, not on the case assets"
            )
        if not_ready:
            counts.append(f"{len(not_ready)} inject(s) not ready, ended in ERROR by OpenAEV before they run")

        def _run_text(iid: str) -> str:
            if iid in not_ready:
                return not_ready[iid].rstrip(".")
            if iid in own_lists:
                return f"runs on its own target list ({', '.join(own_lists[iid]) or 'empty'}), not on the case assets"
            return "runs"

        lines = [
            f"Case {case_id}: scenario {scenario_id} completed in place and launched itself (no copy); "
            f"{'; '.join(counts)}.",
            *[
                f"- {i} ({stored_of[i].get('inject_title') or 'untitled'}): {_run_text(i)}"
                + (", enabled for this launch, disabled again once the simulation is created" if i in redisable else "")
                for i in runs
            ],
            *off,
            *left_off,
        ]
        if approved is not None:
            lines.append(f"Approved by the validation gate: {len(approved)} inject(s); {len(ready)} run.")
        if out_of_band:
            lines.append(
                f"Enabled out of band since the validation gate was filed: {', '.join(out_of_band)}; "
                "left disabled on the case scenario once the simulation is created (#5482)."
            )
        if excluded:
            lines.append("Left out, never retargeted across platforms:")
            lines += [f"- {line}" for line in excluded]
        if targeted:
            # #4934: in place, the case scenario now targets these assets; the case note says so.
            lines.append(
                f"Targets now on the case scenario: {', '.join(asset_ids)}. Write them in the case note "
                "(update_ctem_case note); a later full-scope run of this case launches with case_id and "
                "the case's assets as asset_ids, which resets the targets to them, and runs every inject "
                "(the injects this sample disabled are re-enabled once its simulation is created)."
            )
        if own_lists:
            lines.append(
                f"Not retargeted, each keeps its own target list: {', '.join(own_lists)}. Their result measures "
                "that list, not the case assets: say so in the case note."
            )
        if staggered:
            values = sorted(staggered.values())
            lines.append(
                f"Spaced for this launch (stagger_seconds={stagger_seconds}): {len(staggered)} inject(s) start "
                f"{values[0]} to {values[-1]} s after the launch, at least {stagger_seconds} s apart; the case "
                "scenario's own delays are restored once the simulation is created."
            )
        if chained:
            lines.append("Not spaced (their delay counts from a parent inject): " + ", ".join(chained) + ".")
        changed = await _changed_since_plan(scenario_id, expected, guard)
        if changed:
            return _stopped(f"since the launch was planned, {changed}")
        return True, "\n".join(lines), restore, delays, redisable, expected

    async def _restore_delays(scenario_id: str, delays: dict[str, int]) -> str:
        """Write back the delays a spaced case launch changed; a note line, empty when none."""
        failed: list[str] = []
        for iid, delay in delays.items():
            stored, err = await _get_json(f"/api/scenarios/{scenario_id}/injects/{iid}", "read spaced case inject")
            body, bad = stored_inject_input(stored, {"inject_depends_duration": delay}) if not err else ({}, err)
            if not bad:
                _, put_err = await _api(
                    base_url,
                    headers,
                    "put",
                    f"/api/scenarios/{scenario_id}/injects/{iid}",
                    "restore case inject delay after a spaced launch",
                    json=body,
                )
                bad = put_err or ""
            if bad:
                failed.append(f"{iid} (back to {delay} s: {bad})")
        if not delays:
            return ""
        if failed:
            return (
                f"Delay restore after the spaced launch FAILED for {len(failed)} inject(s): {', '.join(failed)}. "
                "Set those delays back on the case scenario before its next launch; write it on the case."
            )
        return f"Delays restored after the spaced launch: {len(delays)} inject(s) back to their own start delays."

    async def _redisable_injects(scenario_id: str, inject_ids: list[str]) -> str:
        """#5431: disable again the approved injects built disabled for safety that one case launch enabled."""
        failed: list[str] = []
        for iid in inject_ids:
            _, err = await _api(
                base_url,
                headers,
                "put",
                f"/api/scenarios/{scenario_id}/injects/{iid}/activation",
                "disable approved case inject again after its launch",
                json={"inject_enabled": False},
            )
            if err:
                failed.append(f"{iid} ({err})")
        if not inject_ids:
            return ""
        if failed:
            return (
                f"Disable after the launch FAILED for {len(failed)} approved inject(s): {', '.join(failed)}. "
                "Disable them on the case scenario before its next launch; write it on the case."
            )
        return (
            f"Disabled again after the launch: {len(inject_ids)} approved inject(s) ({', '.join(inject_ids)}); "
            "the case scenario is back to its safety state."
        )

    async def _enable_unless_replaced(scenario_id: str, iid: str, action: str) -> tuple[str, str]:
        """#6600: enable one inject of the case scenario, read right before the write.

        Returns ``(replaced, error)``, both empty once enabled. An inject retired by ``replace`` or one that
        cannot be read is left as it is, never enabled blind. OpenAEV has no conditional write: a
        ``replace`` landing between this read and the write is caught by the read-back after the launch.
        """
        stored, err = await _get_json(f"/api/scenarios/{scenario_id}/injects/{iid}", "read case inject before enabling")
        if err or not isinstance(stored, dict) or not stored:
            return "", f"left disabled, it could not be read before the enable: {err or 'no body'}"
        found = superseded_by(stored)
        if found:
            return _replaced_text(found), ""
        _, err = await _api(
            base_url,
            headers,
            "put",
            f"/api/scenarios/{scenario_id}/injects/{iid}/activation",
            action,
            json={"inject_enabled": True},
        )
        return "", err or ""

    async def _restore_activations(scenario_id: str, expected: dict[str, bool], guard: _CaseLaunchGuard) -> str:
        """#5482: put every inject of the case scenario back to its *expected* activation; a note line.

        Read after the launch's own restores: any inject whose activation still differs from the state
        before the launch (or from the gate's filing, for one enabled out of band) is written back and
        named. Empty when nothing was expected; a read failure is said, never silent.

        #6600: an inject retired by ``replace`` is never enabled again; each inject that ran or is expected
        enabled is then read whole, and one found retired and enabled is disabled. The note names them.
        """
        if not expected:
            return ""
        rows_json, err = await _get_json(f"/api/scenarios/{scenario_id}/injects", "read activations after launch")
        rows = _scenario_inject_rows(rows_json)
        if err or not rows:
            return (
                f"Activation read-back after the launch FAILED ({err or 'no inject returned'}): list the case "
                "scenario's injects and check each activation matches its state before the gate; write it on the case."
            )
        guard.rows = rows
        now = {str(r["inject_id"]): r.get("inject_enabled") is not False for r in rows}
        failed: dict[str, str] = {}
        restored: list[str] = []
        for iid in sorted(i for i, on in expected.items() if i in now and now[i] != on):
            put_err: str | None
            if expected[iid]:
                if iid in guard.replaced:
                    continue
                replaced, put_err = await _enable_unless_replaced(
                    scenario_id, iid, "restore case inject activation after launch"
                )
                if replaced:
                    guard.replaced[iid] = replaced
                    continue
            else:
                put_err = await _disable_inject(scenario_id, iid, "restore case inject activation after launch")
            if put_err:
                failed[iid] = put_err
            else:
                restored.append(iid)
        unread: list[str] = []
        for iid in sorted(i for i in now if expected.get(i) or i in guard.runs):
            if iid in guard.replaced or iid in failed:
                continue
            stored, err = await _get_json(
                f"/api/scenarios/{scenario_id}/injects/{iid}", "read case inject after launch"
            )
            if err or not isinstance(stored, dict):
                unread.append(iid)
                continue
            found = superseded_by(stored)
            if not found:
                continue
            guard.replaced[iid] = _replaced_text(found)
            if stored.get("inject_enabled") is not False:
                put_err = await _disable_inject(scenario_id, iid, "disable replaced case inject after launch")
                if put_err:
                    failed[iid] = f"{guard.replaced[iid]} but still enabled: {put_err}"
        left = {i: why for i, why in sorted(guard.replaced.items()) if i in guard.was_on and i not in failed}
        restored = [i for i in restored if i not in left]
        tail = f" Left disabled on purpose: {', '.join(f'{i} ({why})' for i, why in left.items())}." if left else ""
        if unread:
            tail += f" Not read back whole: {', '.join(unread)}; check none of them was replaced during the launch."
        if failed:
            return (
                f"Activation restore after the launch FAILED for {len(failed)} inject(s): "
                f"{', '.join(f'{i} ({why})' for i, why in failed.items())}. "
                "Set them back on the case scenario before its next run; write it on the case." + tail
            )
        if restored:
            changes = ", ".join(f"{i} {'enabled' if expected[i] else 'disabled'}" for i in restored)
            return (
                f"Activations restored after the launch: {changes}; every {'other ' if left else ''}inject is back to "
                "its state before the gate." + tail
            )
        count = f"{len(expected) - len(left)} of {len(expected)}" if left else f"all {len(expected)}"
        return f"Activations read back after the launch: {count} inject(s) match their state before the gate." + tail

    async def _disable_inject(scenario_id: str, iid: str, action: str) -> str:
        """Disable one inject of the case scenario; the error, empty when written."""
        _, err = await _api(
            base_url,
            headers,
            "put",
            f"/api/scenarios/{scenario_id}/injects/{iid}/activation",
            action,
            json={"inject_enabled": False},
        )
        return err or ""

    async def _reenable_injects(scenario_id: str, inject_ids: list[str], guard: _CaseLaunchGuard) -> str:
        """#4934 review: re-enable the injects a case sample disabled; a note line, empty when none.

        #6600: one retired by ``replace`` since, or that cannot be read, stays disabled and is named.
        """
        failed: list[str] = []
        done: list[str] = []
        left: list[str] = []
        for iid in inject_ids:
            replaced, err = await _enable_unless_replaced(scenario_id, iid, "re-enable case inject after a sample")
            if replaced:
                guard.replaced[iid] = replaced
                left.append(f"{iid} ({replaced})")
            elif err:
                failed.append(f"{iid} ({err})")
            else:
                done.append(iid)
        notes: list[str] = []
        if failed:
            notes.append(
                f"Re-enable after the sample FAILED for {len(failed)} inject(s): {', '.join(failed)}. "
                "Enable them before the next full-scope launch, else it would not run them; write it on the case."
            )
        elif done:
            notes.append(
                f"Re-enabled after the sample: {len(done)} inject(s) ({', '.join(done)}); the scenario runs them again."
            )
        if left:
            notes.append(f"Not re-enabled after the sample, retired on purpose: {', '.join(left)}.")
        return " ".join(notes)

    async def _changed_since_plan(scenario_id: str, expected: dict[str, bool], guard: _CaseLaunchGuard) -> str:
        """#6600: what changed on the case scenario since the launch was planned, empty when it still holds.

        The last reads before the launch: each planned inject whole (retired by ``replace``), then the
        scenario's list, last because ``replace`` adds the successor first. A read failure counts as a change:
        what would run is then unknown.
        """
        changes: list[str] = []
        for iid in guard.runs:
            stored, err = await _get_json(f"/api/scenarios/{scenario_id}/injects/{iid}", "read case inject at launch")
            if err or not isinstance(stored, dict):
                return f"inject {iid} could not be read again before the launch ({err or 'no body'})"
            found = superseded_by(stored)
            if found:
                guard.replaced[iid] = _replaced_text(found)
                changes.append(f"inject {iid} was {guard.replaced[iid]}")
        rows_json, err = await _get_json(f"/api/scenarios/{scenario_id}/injects", "read case scenario at launch")
        if err:
            return f"the scenario could not be read again before the launch ({err})"
        rows = {str(r["inject_id"]): r for r in _scenario_inject_rows(rows_json)}
        changes += [
            f"inject {i} ({r.get('inject_title') or 'untitled'}) was added (if it replaces another, check that one is "
            "disabled)"
            for i, r in rows.items()
            if i not in expected
        ]
        changes += [
            f"inject {i} was {'disabled' if i in rows else 'removed'}"
            for i in guard.runs
            if i not in guard.replaced and (i not in rows or rows[i].get("inject_enabled") is False)
        ]
        return "; ".join(changes)

    async def _beyond_plan(
        sim_id: str, guard: _CaseLaunchGuard, expected: dict[str, bool], approved: list[str] | None
    ) -> str:
        """#6600: what got into the simulation in the window no read before the launch can close; note lines.

        An inject added to the scenario, or a planned one retired, after the last read before the launch.
        The simulation's own injects say whether it runs there, matched by title and contract.
        """
        clean = "Nothing outside the approved set runs.\n" if approved is not None else ""
        if guard.rows is None:
            return (
                "Not checked: whether an inject was added or replaced while the launch ran. Read the simulation's "
                "injects before trusting that only the planned ones run.\n"
            )
        added = [r for r in guard.rows if str(r["inject_id"]) not in expected]
        planned = [r for r in guard.rows if str(r["inject_id"]) in guard.runs]
        retired = [r for r in planned if str(r["inject_id"]) in guard.replaced]
        if not added and not retired:
            return clean
        body, err = (
            await _get_json(f"/api/exercises/{sim_id}/injects", "read launched injects") if sim_id else (None, "no id")
        )
        launched = _scenario_inject_rows(body)
        played = Counter(_inject_signature(r)[:2] for r in launched if r.get("inject_enabled") is not False)
        asked = Counter(_inject_signature(r)[:2] for r in planned)

        def _runs_there(row: dict[str, Any], others: int) -> str:
            if err or not launched:
                return "may run in this simulation (its injects could not be read)"
            return (
                "runs in this simulation"
                if played[_inject_signature(row)[:2]] > others
                else "does not run in this simulation"
            )

        added_state = [(r, _runs_there(r, asked[_inject_signature(r)[:2]])) for r in added]
        lines = [
            f"Inject {r['inject_id']} ({r.get('inject_title') or 'untitled'}), not in the "
            f"{'approved' if approved is not None else 'planned'} set, was added while the launch ran: it {state}."
            for r, state in added_state
        ]
        lines += [
            f"Inject {r['inject_id']} ({r.get('inject_title') or 'untitled'}) was {guard.replaced[str(r['inject_id'])]} "
            f"while the launch ran: its copy {_runs_there(r, 0)}."
            for r in retired
        ]
        lines.append(
            "Stop the simulation if one of them must not run; to run a successor, file the validation gate again "
            "with it in approved_inject_ids."
        )
        inside = any(not state.startswith("does not") for _, state in added_state)
        return "\n".join(lines) + "\n" + ("" if inside else clean)

    async def manage_openaev_simulation(
        action: str = "",
        exercise_id: str = "",
        name: str = "",
        subtitle: str = "",
        description: str = "",
        category: str = "",
        main_focus: str = "",
        severity: str = "",
        tags: list[str] | None = None,
        status: str = "",
        start_date: str = "",
        team_id: str = "",
        team_ids: list[str] | None = None,
        player_ids: list[str] | None = None,
        search: str = "",
        limit: int = 20,
        copy_purpose: str = "",
    ) -> str:
        action = (action or "").strip().lower()

        if action == "list":
            status_u, refusal = read_status(status, EXERCISE_STATUSES)
            if refusal:
                return refusal
            resp, err = await _api(
                base_url,
                headers,
                "post",
                "/api/exercises/search",
                "search simulations",
                json=_search_body(
                    size=min(limit, 50),
                    filter_group=status_filter("exercise_status", status_u),
                    text_search=search,
                    sorts=newest_first("exercise_updated_at"),
                ),
            )
            if err:
                return err
            data = resp.json()
            items = data.get("content", data) if isinstance(data, dict) else data
            if not items:
                # OpenAEV answers an empty page to a grant-limited identity (#1444).
                scope, cause = await area_scope(headers, "assessment")
                count = count_text(0, scope) if scope != "full" else ""
                return with_scope(empty_list("simulation", status_u, search, EXERCISE_STATUSES, count), scope, cause)
            total = data.get("totalElements") if isinstance(data, dict) else None
            header = list_header("Simulations", len(items), total)
            return "\n".join([header, *(_fmt_exercise(e, base_url) for e in items)])

        if action == "get":
            if not exercise_id:
                return "exercise_id is required for action 'get'."
            resp, err = await _api(
                base_url,
                headers,
                "get",
                f"/api/exercises/{exercise_id}",
                "get simulation",
            )
            if err:
                return err
            text = _fmt_exercise(_require_response(resp).json(), base_url)
            rows, rows_err = await _api(
                base_url,
                headers,
                "get",
                f"/api/exercises/{exercise_id}/injects/results",
                "read simulation inject statuses",
            )
            if rows_err:
                return text + "\n  Inject statuses: not read (" + rows_err.strip() + ")"
            statuses = _simulation_inject_status_lines(_require_response(rows).json())
            return "\n".join([text, *statuses])

        if action == "create":
            if not name:
                return "name is required for action 'create'."
            body = _exercise_input(name, subtitle, description, category, main_focus, severity, tags)
            if start_date:
                body["exercise_start_date"] = start_date
            resp, err = await _api(
                base_url,
                headers,
                "post",
                "/api/exercises",
                "create simulation",
                json=body,
            )
            if err:
                return err
            e = resp.json()
            return f"Created simulation '{e.get('exercise_name')}' (id: {e.get('exercise_id')})."

        if action == "update":
            if not exercise_id:
                return "exercise_id is required for action 'update'."
            body = _exercise_input(name, subtitle, description, category, main_focus, severity, tags)
            if not body:
                return "Provide at least one field to update."
            resp, err = await _api(
                base_url,
                headers,
                "put",
                f"/api/exercises/{exercise_id}",
                "update simulation",
                json=body,
            )
            if err:
                return err
            return f"Updated simulation {exercise_id}."

        if action == "delete":
            if not exercise_id:
                return "exercise_id is required for action 'delete'."
            err, confirmed = await delete_with_read_back(
                base_url,
                headers,
                f"/api/exercises/{exercise_id}",
                "delete simulation",
                what=f"simulation {exercise_id}",
                api=_api,
            )
            if err:
                return err
            return f"Deleted simulation {exercise_id}{confirmed}. {FINDINGS_KEPT_AS_HISTORY}"

        if action == "duplicate":
            if not exercise_id:
                return "exercise_id is required for action 'duplicate'."
            resp, err = await _api(
                base_url,
                headers,
                "post",
                f"/api/exercises/{exercise_id}",
                "duplicate simulation",
            )
            if err:
                return err
            e = json_of(resp)
            new_id = str(e.get("exercise_id") or "") if isinstance(e, dict) else ""
            if not new_id:
                return "Duplicated simulation, but OpenAEV returned no id for the copy."
            label, name_err = await _rename_simulation(new_id, copy_purpose)
            return copy_answer("simulation", new_id, label, name_err)

        if action == "status":
            if not exercise_id or not status:
                return (
                    f"exercise_id and status are required for 'status'. Valid statuses: {', '.join(EXERCISE_STATUSES)}."
                )
            status_u = status.strip().upper()
            if status_u not in EXERCISE_STATUSES:
                return f"status must be one of {', '.join(EXERCISE_STATUSES)}."
            resp, err = await _api(
                base_url,
                headers,
                "put",
                f"/api/exercises/{exercise_id}/status",
                "set simulation status",
                json={"exercise_status": status_u},
            )
            if err:
                return err
            return f"Simulation {exercise_id} status set to {status_u}."

        if action == "set_start_date":
            if not exercise_id or not start_date:
                return "exercise_id and start_date (ISO 8601) are required."
            _, err = await _api(
                base_url,
                headers,
                "put",
                f"/api/exercises/{exercise_id}/start-date",
                "set simulation start date",
                json={"exercise_start_date": start_date},
            )
            if err:
                return err
            return f"Simulation {exercise_id} start date set to {start_date}."

        if action == "results":
            if not exercise_id:
                return "exercise_id is required for action 'results'."
            answer = await simulation_results_answer(_api, base_url, headers, exercise_id)
            # #4933: a user-session technique run only by service-mode agents proves nothing there.
            rows_json, rows_err = await _get_json(f"/api/exercises/{exercise_id}/injects", "list simulation injects")
            if rows_err:
                return answer
            context = await session_context_lines(_get_json, _scenario_inject_rows(rows_json), when="results")
            return "\n".join([answer, *context])

        if action in ("add_teams", "remove_teams"):
            # `team_ids=[]` is meaningful for add_teams (maps to /teams/replace,
            # i.e. clear membership), so only reject a missing list, not empty.
            if not exercise_id or team_ids is None:
                return f"exercise_id and team_ids are required for '{action}'."
            verb = "replace" if action == "add_teams" else "remove"
            _, err = await _api(
                base_url,
                headers,
                "put",
                f"/api/exercises/{exercise_id}/teams/{verb}",
                "update simulation teams",
                json={"exercise_teams": team_ids},
            )
            if err:
                return err
            return f"{'Set' if verb == 'replace' else 'Removed'} teams on simulation {exercise_id}."

        if action in ("enable_players", "disable_players"):
            if not exercise_id or not team_id or not player_ids:
                return f"exercise_id, team_id and player_ids are required for '{action}'."
            verb = "enable" if action == "enable_players" else "disable"
            _, err = await _api(
                base_url,
                headers,
                "put",
                f"/api/exercises/{exercise_id}/teams/{team_id}/players/{verb}",
                "update simulation team players",
                json={"exercise_team_players": player_ids},
            )
            if err:
                return err
            return f"{verb.capitalize()}d {len(player_ids)} players on team {team_id}."

        return (
            f"Unknown action '{action}'. Valid actions: list, get, create, update, "
            "delete, duplicate, status, set_start_date, results, add_teams, "
            "remove_teams, enable_players, disable_players."
        )

    async def _read_json(path: str) -> Any:
        resp, err = await _api(base_url, headers, "get", path, "read launch window")
        return resp.json() if not err and resp is not None else None

    async def _declare_window(
        sim_id: str,
        requested_id: str,
        launched_id: str,
        sample: list[str],
        case_id: str = "",
        approved: list[str] | None = None,
    ) -> str:
        """#3620: declare the run's window (``ctem_case.validation_started``); never fails the launch.

        #5529: a case launch passes its case and the approved inject set; the answer is the sentence the
        launch note carries when no played set could be recorded, else empty.
        """
        from app.services.ctem.validation import validation_window as ctem_validation_window

        notes: list[str] = []
        await ctem_validation_window.declare(
            _read_json,
            simulation_id=sim_id,
            scenario_id=requested_id,
            launched_scenario_id=launched_id,
            sample_asset_ids=sample,
            platform_url=aev_ui_url(base_url, "exercise", sim_id),
            case_id=case_id,
            approved_inject_ids=approved,
            notes=notes,
        )
        return " ".join(notes)

    async def _case_of_scenario(scenario_id: str) -> tuple[str, str]:
        """#4934: ``(case id, refusal)`` of a sample launch without ``case_id`` on a case's scenario.

        One case still validating *scenario_id*: its id (the launch runs in place). Several: a
        refusal naming them, nothing written. None: ``("", "")``, the generic sample copy.
        """
        from app.services.ctem.validation.copy_simulation import launching_cases

        cases = await launching_cases(scenario_id)
        if len(cases) > 1:
            return "", (
                f"Scenario {scenario_id} is the validation scenario of {len(cases)} CTEM cases "
                f"({', '.join(cases)}): launch it with case_id set to the case this sample validates; "
                "a case scenario is sampled in place, never copied (#4934). Nothing was launched."
            )
        return (cases[0] if cases else ""), ""

    async def manage_openaev_scenario(
        action: str = "",
        scenario_id: str = "",
        recurrence_cron: str = "",
        recurrence_start: str = "",
        recurrence_end: str = "",
        team_id: str = "",
        team_ids: list[str] | None = None,
        player_ids: list[str] | None = None,
        asset_ids: list[str] | None = None,
        inject_ids: list[str] | None = None,
        copy_purpose: str = "",
        case_id: str = "",
        stagger_seconds: int = 0,
    ) -> str:
        action = (action or "").strip().lower()
        if not scenario_id:
            return "scenario_id is required."
        try:
            stagger = int(stagger_seconds or 0)
        except (TypeError, ValueError):
            stagger = -1
        if action == "launch" and not 0 <= stagger <= _MAX_STAGGER_SECONDS:
            return f"stagger_seconds must be a whole number from 0 to {_MAX_STAGGER_SECONDS}. Nothing was launched."

        if action == "launch":
            sample = [a.strip() for a in asset_ids or [] if isinstance(a, str) and a.strip()]
            if asset_ids is not None and not sample:
                return (
                    "asset_ids is empty: pass the assets of the sample, or leave asset_ids out "
                    "to launch the scenario on its own targets (the default scope). Nothing was launched."
                )
            chosen = [i.strip() for i in inject_ids or [] if isinstance(i, str) and i.strip()]
            if inject_ids is not None and not chosen:
                return (
                    "inject_ids is empty: pass the injects the approval covers, or leave inject_ids out. "
                    "Nothing was launched."
                )
            prefix = ""
            requested_id = scenario_id
            case_ref = (case_id or "").strip()
            if not case_ref and (sample or chosen):
                # #4934: a sample of a case's own validation scenario is a case launch, never a copy.
                case_ref, guard_note = await _case_of_scenario(scenario_id)
                if guard_note:
                    return guard_note
                if case_ref:
                    prefix = (
                        f"Scenario {scenario_id} is the validation scenario of CTEM case {case_ref}: "
                        "launched as a case launch (case_id), in place, never a copy (#4934).\n"
                    )
            restore: list[str] = []
            redisable: list[str] = []
            delays: dict[str, int] = {}
            expected: dict[str, bool] = {}
            guard = _CaseLaunchGuard()
            approved: list[str] | None = None
            if case_ref:
                from app.services.ctem.validation.copy_simulation import (
                    approved_injects,
                    case_gate,
                    filed_activations,
                    gate_reference,
                    nothing_approved_refusal,
                    safety_fingerprints,
                    waiting_gate_refusal,
                )

                # #6044: a newer gate item still waiting for its answer holds the launch; nothing is changed.
                gate = await case_gate(case_ref, "Validation gate (#6044)")
                waiting = waiting_gate_refusal(case_ref, gate)
                if waiting:
                    return prefix + waiting
                # #6101: an answered gate that approved no launch never reads as "no limit".
                nothing = await nothing_approved_refusal(case_ref, scenario_id, gate, chosen)
                if nothing:
                    return f"{prefix}{nothing} Nothing was changed or launched."
                # #5431: the answered validation gate's approved set binds what a case launch runs.
                approved = await approved_injects(case_ref)
                ok, case_note, restore, delays, redisable, expected = await _complete_in_place(
                    scenario_id,
                    list(dict.fromkeys(sample)),
                    list(dict.fromkeys(chosen)),
                    case_ref,
                    stagger,
                    approved,
                    # #5482: the activations the gate was filed with name an inject enabled out of band.
                    await filed_activations(case_ref),
                    # #6026: the payload each inject disabled for safety carried at the gate's filing.
                    await safety_fingerprints(case_ref),
                    guard=guard,
                )
                if not ok:
                    reset = "\n".join(
                        line
                        for line in (
                            await _redisable_injects(scenario_id, redisable),
                            await _reenable_injects(scenario_id, restore, guard),
                            await _restore_delays(scenario_id, delays),
                            await _restore_activations(scenario_id, expected, guard)
                            if redisable or restore or guard.replaced
                            else "",
                        )
                        if line
                    )
                    if approved is not None and _OUTSIDE_APPROVED in case_note:
                        # #5684: never a silent end; the case's own gate is the path to run those injects.
                        from app.services.ctem.validation.copy_simulation import case_gate_owner, case_gate_request

                        outside = [i for i in dict.fromkeys(chosen) if i not in approved]
                        owner = await case_gate_owner(case_ref)
                        # #6044: the refusal names the gate item it compared against.
                        case_note += gate_reference(gate)
                        case_note += " " + case_gate_request(case_ref, scenario_id, outside, owner)
                    return prefix + case_note + (f"\n{reset}" if reset else "")
                prefix += case_note + "\n"
                launched_id = scenario_id
            elif sample or chosen:
                copy_id, sample_note = await _sample_copy(
                    scenario_id, list(dict.fromkeys(sample)), list(dict.fromkeys(chosen)), stagger
                )
                if not copy_id:
                    return sample_note
                prefix = sample_note + "\n"
                launched_id = copy_id
            else:
                launched_id = scenario_id
            resp, err = await _api(
                base_url,
                headers,
                "post",
                f"/api/scenarios/{launched_id}/exercise/running",
                "launch scenario",
            )
            if redisable:
                # #5431: the approved injects built disabled for safety go back to disabled.
                prefix += await _redisable_injects(launched_id, redisable) + "\n"
            if restore:
                # The simulation holds its own copy of the injects: the case scenario is whole again.
                prefix += await _reenable_injects(launched_id, restore, guard) + "\n"
            if delays:
                # The same for the delays a spaced case launch changed.
                prefix += await _restore_delays(launched_id, delays) + "\n"
            if expected:
                # #5482: every activation back to its state before the gate, not only the ones this launch wrote.
                prefix += await _restore_activations(launched_id, expected, guard) + "\n"
            if err:
                return prefix + err
            scenario_id = launched_id
            launched = resp.json() if resp is not None else None
            launched = launched if isinstance(launched, dict) else {}
            # OpenAEV answers {simulation_id} since its launch-with-targets
            # change; older builds answered the whole exercise.
            sim_id = launched.get("simulation_id") or launched.get("exercise_id")
            if case_ref:
                prefix += await _beyond_plan(str(sim_id or ""), guard, expected, approved)
            if not sim_id:
                return prefix + (
                    f"Launched scenario {scenario_id}, but OpenAEV returned no "
                    "simulation id; list the scenario's simulations to find it."
                )
            name = launched.get("exercise_name")
            status = launched.get("exercise_status")
            if "simulation_id" in launched and (not name or not status):
                sim_resp, sim_err = await _api(
                    base_url,
                    headers,
                    "get",
                    f"/api/exercises/{sim_id}",
                    "get simulation",
                )
                sim = sim_resp.json() if not sim_err and sim_resp is not None else None
                if isinstance(sim, dict):
                    name = name or sim.get("exercise_name")
                    status = status or sim.get("exercise_status")
            unrecorded = await _declare_window(str(sim_id), requested_id, launched_id, sample, case_ref, approved)
            return (
                prefix
                + (
                    f"Launched scenario {scenario_id}. Running simulation created: "
                    f"{name or '(name not read)'} (id: {sim_id}, status: "
                    f"{status or 'not read'})."
                )
                + (f"\n{unrecorded}" if unrecorded else "")
            )

        if action == "schedule_recurrence":
            if not recurrence_cron:
                return "recurrence_cron is required for 'schedule_recurrence'."
            body: dict = {"scenario_recurrence": recurrence_cron}
            if recurrence_start:
                body["scenario_recurrence_start"] = recurrence_start
            if recurrence_end:
                body["scenario_recurrence_end"] = recurrence_end
            _, err = await _api(
                base_url,
                headers,
                "put",
                f"/api/scenarios/{scenario_id}/recurrence",
                "schedule scenario recurrence",
                json=body,
            )
            if err:
                return err
            return f"Scheduled recurrence for scenario {scenario_id}."

        if action == "duplicate":
            resp, err = await _api(
                base_url,
                headers,
                "post",
                f"/api/scenarios/{scenario_id}",
                "duplicate scenario",
            )
            if err:
                return err
            s = json_of(resp)
            new_id = str(s.get("scenario_id") or "") if isinstance(s, dict) else ""
            if not new_id:
                return "Duplicated scenario, but OpenAEV returned no id for the copy."
            label, name_err = await _rename_scenario(new_id, copy_purpose)
            return copy_answer("scenario", new_id, label, name_err)

        if action == "healthcheck":
            resp, err = await _api(
                base_url,
                headers,
                "get",
                f"/api/scenarios/{scenario_id}/healthchecks",
                "scenario healthchecks",
            )
            if err:
                return err
            checks = resp.json() if resp is not None else None
            answer = f"Scenario {scenario_id} healthchecks:\n{json_answer(checks, 2000)}"
            rows_json, rows_err = await _get_json(f"/api/scenarios/{scenario_id}/injects", "list scenario injects")
            # #6171: the row alone reads as a broken collector; its reason is said beside it.
            rows = None if rows_err else _scenario_inject_rows(rows_json)
            reason_lines = await collector_check_lines(_api, base_url, headers, checks, rows)
            cleanup_lines = await _destructive_inject_errors(rows_json, rows_err)
            return "\n".join([answer, *reason_lines, *cleanup_lines])

        if action in ("add_teams", "remove_teams"):
            # `team_ids=[]` is meaningful for add_teams (maps to /teams/replace,
            # i.e. clear membership), so only reject a missing list, not empty.
            if team_ids is None:
                return f"team_ids are required for '{action}'."
            verb = "replace" if action == "add_teams" else "remove"
            _, err = await _api(
                base_url,
                headers,
                "put",
                f"/api/scenarios/{scenario_id}/teams/{verb}",
                "update scenario teams",
                json={"scenario_teams": team_ids},
            )
            if err:
                return err
            return f"{'Set' if verb == 'replace' else 'Removed'} teams on scenario {scenario_id}."

        if action in ("enable_players", "disable_players"):
            if not team_id or not player_ids:
                return f"team_id and player_ids are required for '{action}'."
            verb = "enable" if action == "enable_players" else "disable"
            _, err = await _api(
                base_url,
                headers,
                "put",
                f"/api/scenarios/{scenario_id}/teams/{team_id}/players/{verb}",
                "update scenario team players",
                json={"scenario_team_players": player_ids},
            )
            if err:
                return err
            return f"{verb.capitalize()}d {len(player_ids)} players on team {team_id}."

        return (
            f"Unknown action '{action}'. Valid actions: launch, schedule_recurrence, "
            "duplicate, healthcheck, add_teams, remove_teams, enable_players, "
            "disable_players."
        )

    async def export_openaev_scenario(
        scenario_id: str = "",
        with_teams: bool = False,
        with_scope_definition: bool = True,
        neutralise_targets: bool = False,
    ) -> str | ToolResult:
        if not scenario_id:
            return "scenario_id is required."
        # This tool is read-classified and runs unattended (no HITL approval), so it
        # must never exfiltrate PII or secrets: player data (emails) and variable
        # values (which can hold secrets) are always excluded from the export.
        # OpenAEV expects lowercase boolean query params (Spring @RequestParam).
        # _as_bool: a model may pass the literal "false", which bool() treats as True.
        params = {
            "isWithTeams": str(_as_bool(with_teams)).lower(),
            "isWithPlayers": "false",
            "isWithVariableValues": "false",
            "isWithScopeDefinition": str(_as_bool(with_scope_definition)).lower(),
        }
        # scenario_id is model-supplied: quote it so a value like "a/../../exercises/b"
        # cannot re-target another OpenAEV route with the caller's token. auth_only
        # drops the tenant resolver that rides on `headers`, so scope the path by hand.
        export_path, scope_hint = await _scope_path(
            headers, f"/api/scenarios/{quote(str(scenario_id), safe='')}/export"
        )
        # Stream the archive with a hard cap: fetch_file refuses from the Content-Length
        # and at the first chunk over the limit, so a larger export is never held whole
        # in memory (the size is not known before the request). tool_client re-mints a
        # platform-managed JWT before it expires and once on a 401/403 (#2372); the bare
        # bearer is read inside it, after that re-mint. No-op for a static token.
        async with tool_client(headers, timeout=60) as client:
            auth_only = {"Authorization": headers.get("Authorization", "")}
            fetched = await fetch_file(
                client,
                "get",
                f"{base_url}{export_path}",
                provider=_PROVIDER,
                action="export scenario",
                max_bytes=_MAX_SCENARIO_BYTES,
                headers=auth_only,
                params=params,
            )
        if isinstance(fetched, FetchError):
            return _with_scope_hint(str(fetched), scope_hint)
        if not fetched.data:
            return f"Scenario {scenario_id} returned an empty export."
        # The platform derives the Content-Disposition name from the author-authored
        # scenario name; deliver_file already quarantines it, but a stable,
        # id-derived name is also cleaner for the stored file.
        safe_id = re.sub(r"[^A-Za-z0-9._-]", "_", str(scenario_id))[:64] or "scenario"
        content_type = (fetched.content_type or "").split(";", 1)[0].strip() or "application/zip"
        data = fetched.data
        notes: list[str] = []
        # OpenAEV writes the people and the variable values of a chained scenario whatever the
        # two flags above say: they leave here, for every export.
        try:
            data, removed = await asyncio.to_thread(remove_personal_data, data)
        except ExportArchiveError as exc:
            return ToolResult(
                tool_call_id="",
                content=f"Error: the export of scenario {safe_id} could not be checked for player "
                f"data and variable values ({exc}); it was not delivered.",
                is_error=True,
            )
        if removed:
            notes.append(
                f"Removed from the scope definition: {removed.team_members} team member(s), "
                f"{removed.player_labels} player name(s) and {removed.variable_values} variable "
                "value(s). An import does not restore them: a team it creates is empty, and the "
                "variables are to be filled in."
            )
        if _as_bool(neutralise_targets):
            # The lab keeps its real target; the archive that leaves XTM One for a public
            # catalogue names example hosts instead. An export that cannot be read is never
            # delivered as is: the caller asked for a neutralised one.
            try:
                neutralised = await asyncio.to_thread(neutralise_export, data)
            except ExportArchiveError as exc:
                return ToolResult(
                    tool_call_id="",
                    content=f"Error: the lab targets of scenario {safe_id} could not be "
                    f"neutralised ({exc}); the export was not delivered.",
                    is_error=True,
                )
            data = neutralised.data
            notes.append(
                (
                    f"Neutralised {neutralised.replaced} lab target value(s) with example ones "
                    "(host.example.com, 192.0.2.10, user@example.com)."
                    if neutralised.replaced
                    else "No lab target value needed replacing."
                )
                + f" Checked: the target fields of {neutralised.injects} inject(s) and {neutralised.steps} "
                f"chained step(s), {neutralised.scope_rules} typed scope rule(s) and the sender. Not searched: "
                "any other host in a payload, a free text, an e-mail address or a document."
            )
        return await deliver_file(
            data=data,
            filename=f"openaev-scenario-{safe_id}.zip",
            content_type=content_type,
            source="OpenAEV",
            persist_file_fn=persist_file_fn,
            notes=notes,
            mark_unstored=False,
        )

    async def import_openaev_scenario(
        file_id: str = "",
        file_context: FileContext | None = None,
    ) -> str | ToolResult:
        if not (file_id or "").strip():
            return "file_id (a scenario export .zip attached to this conversation) is required."
        piped = await read_pipe_file(file_context, file_id, max_bytes=_MAX_SCENARIO_BYTES, target="OpenAEV")
        if isinstance(piped, str):
            return ToolResult(tool_call_id="", content=piped, is_error=True)
        upload_bytes, piped_name, piped_mime = piped
        filename = (piped_name or "").strip() or "scenario.zip"
        # auth_only drops the tenant resolver that rides on `headers`, so
        # scope the path with the full headers.
        upload_path, scope_hint = await _scope_path(headers, "/api/scenarios/import")
        files = {"file": (filename, upload_bytes, piped_mime or "application/zip")}
        # tool_client re-mints a platform-managed JWT before it expires and once on a
        # 401/403 (#2372); the bare bearer is read inside it, after that re-mint.
        async with tool_client(headers, timeout=60) as client:
            auth_only = {"Authorization": headers.get("Authorization", "")}
            # tenant-scoped by hand: upload_path
            resp, err = await safe_request(
                client,
                "post",
                f"{base_url}{upload_path}",
                _PROVIDER,
                "import scenario",
                headers=auth_only,
                files=files,
            )
        if err:
            message = _with_scope_hint(err, scope_hint)
            # A timeout or transport error is ambiguous: the non-idempotent import may
            # already have been applied server-side before the answer was lost. Tell the
            # model so it does not import the scenario a second time on retry.
            if "timed out" in err or "unreachable" in err or "Could not connect" in err:
                message += (
                    " The import is not idempotent and the scenario may already have "
                    "been created: check the platform before retrying."
                )
            return message
        # The import already happened server-side; a non-JSON 200 (proxy, renamed or
        # dropped body) must not look like a tool failure, or the model retries and
        # imports the scenario twice. Treat an unparseable body as "done, unknown
        # missingActions" rather than raising.
        result: object = {}
        if resp is not None and resp.content:
            try:
                result = resp.json()
            except ValueError:
                result = None
        if not isinstance(result, dict):
            return (
                "Imported the scenario. The platform did not return a readable result, "
                "so its missingActions (the injector capabilities it may lack) could not "
                "be determined - verify the import on the platform."
            )
        missing = result.get("missingActions")
        if missing:
            # missingActions[].name is author-authored text from a shared archive
            # (importing someone else's scenario is the use case), so it only reaches
            # the model inside a quarantine block (repo rule).
            listed = json_answer(missing, 1500)
            return (
                "Imported the scenario. The target platform is MISSING "
                f"{len(missing)} capability/capabilities needed by the scenario "
                "(missingActions; the names come from the archive):\n"
                + wrap_untrusted(listed, source="OpenAEV scenario import result")
            )
        if missing is None:
            # Key absent (older OpenAEV, renamed field): do not claim full coverage.
            return (
                "Imported the scenario. The platform returned no missingActions field, "
                "so whether it has every needed injector capability could not be "
                "confirmed - verify on the platform."
            )
        return (
            "Imported the scenario. missingActions: [] - the target platform has every "
            "injector capability the scenario needs."
        )

    executor.register("manage_openaev_simulation", manage_openaev_simulation)
    executor.register("manage_openaev_scenario", manage_openaev_scenario)
    executor.register("export_openaev_scenario", export_openaev_scenario)
    executor.register("import_openaev_scenario", import_openaev_scenario)

    return [
        ToolDefinition(
            name="manage_openaev_simulation",
            effects=Effects.CHANGES,
            description=(
                "Manage OpenAEV simulations (exercises - the actual runs). Actions: "
                "'list' (last updated first; status keeps the simulations in that status, "
                "RUNNING for what runs now; search matches names only), "
                "'get' (exercise_id), 'create' (name + optional "
                "subtitle/description/category/main_focus/severity/tags/start_date), "
                "'update' (exercise_id + fields), 'delete' (exercise_id; its "
                "findings stay as history), 'duplicate' (exercise_id), 'status' (exercise_id + "
                "status in SCHEDULED/RUNNING/"
                "PAUSED/FINISHED/CANCELED - RUNNING starts the simulation against live "
                "assets), 'set_start_date' (exercise_id + start_date ISO 8601), "
                "'results' (exercise_id), 'add_teams'/'remove_teams' (exercise_id + "
                "team_ids), 'enable_players'/'disable_players' (exercise_id + team_id + "
                "player_ids)." + NAMING_RULE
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
                            "delete",
                            "duplicate",
                            "status",
                            "set_start_date",
                            "results",
                            "add_teams",
                            "remove_teams",
                            "enable_players",
                            "disable_players",
                        ],
                    },
                    "exercise_id": {"type": "string"},
                    "name": {"type": "string"},
                    "subtitle": {"type": "string"},
                    "description": {"type": "string"},
                    "category": {"type": "string"},
                    "main_focus": {"type": "string"},
                    "severity": {"type": "string", "description": "low/medium/high/critical."},
                    "tags": {"type": "array", "items": {"type": "string"}, "description": "Tag IDs."},
                    "status": {"type": "string", "enum": list(EXERCISE_STATUSES)},
                    "start_date": {"type": "string", "description": "ISO 8601 start datetime."},
                    "team_id": {"type": "string", "description": "Team ID (enable/disable players)."},
                    "team_ids": {"type": "array", "items": {"type": "string"}},
                    "player_ids": {"type": "array", "items": {"type": "string"}},
                    "search": {"type": "string"},
                    "limit": {"type": "integer", "default": 20},
                    "copy_purpose": PURPOSE_PARAM,
                },
                "required": ["action"],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="manage_openaev_scenario",
            effects=Effects.CHANGES,
            description=(
                "Manage OpenAEV scenario lifecycle (create/update/delete are separate "
                "create_openaev_scenario / update_openaev_scenario / "
                "delete_openaev_scenario tools). Actions (all require scenario_id): "
                "'launch' (creates and starts a running simulation from the scenario - "
                "executes against live assets; without asset_ids the scenario's own targets, "
                "the default scope; with asset_ids or inject_ids a sample: a copy of only those "
                "injects on exactly those assets, never across platforms, the original "
                "unchanged; a CTEM case's own scenario is never copied: pass case_id, sample "
                "included, and a sample of it without case_id runs in place as that case's launch), "
                "'schedule_recurrence' (recurrence_cron "
                "+ optional recurrence_start/recurrence_end), 'duplicate', "
                "'healthcheck' (pre-flight checks), 'add_teams'/'remove_teams' "
                "(team_ids), 'enable_players'/'disable_players' (team_id + player_ids)." + NAMING_RULE
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "launch",
                            "schedule_recurrence",
                            "duplicate",
                            "healthcheck",
                            "add_teams",
                            "remove_teams",
                            "enable_players",
                            "disable_players",
                        ],
                    },
                    "scenario_id": {"type": "string"},
                    "recurrence_cron": {"type": "string", "description": "Cron expression (schedule_recurrence)."},
                    "recurrence_start": {"type": "string", "description": "ISO 8601 start (optional)."},
                    "recurrence_end": {"type": "string", "description": "ISO 8601 end (optional)."},
                    "team_id": {"type": "string"},
                    "team_ids": {"type": "array", "items": {"type": "string"}},
                    "player_ids": {"type": "array", "items": {"type": "string"}},
                    "asset_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "launch: sample scope, the assets targeted (in place with case_id, "
                            "else on a copy of the scenario)."
                        ),
                    },
                    "inject_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "launch: the only injects the copy runs.",
                    },
                    "copy_purpose": PURPOSE_PARAM,
                    "case_id": {
                        "type": "string",
                        "description": (
                            "launch: the CTEM case this scenario validates: completed and launched in place "
                            "(no copy; non-deciding injects disabled, the rest on asset_ids)."
                        ),
                    },
                    "stagger_seconds": {
                        "type": "integer",
                        "description": (
                            "launch, optional: space the launched injects at least this many seconds apart "
                            "(0, the default, keeps the scenario's delays); a sample copy keeps the original, "
                            "a case launch gets its delays back."
                        ),
                    },
                },
                "required": ["action", "scenario_id"],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="export_openaev_scenario",
            effects=Effects.READ,
            description=(
                "Export an OpenAEV scenario to a portable archive (a .zip containing "
                "the scenario JSON) - the artifact a user imports on another platform. "
                "Player data and variable values are never included (the export is "
                "safe to share). Args: scenario_id (required); optional with_teams "
                "(default false), with_scope_definition (default true) and "
                "neutralise_targets (default false): set true when the export will be "
                "published; the lab keeps its real targets, the archive gets example "
                "hosts instead, and the answer says what was checked."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "scenario_id": {"type": "string"},
                    "with_teams": {"type": "boolean", "default": False},
                    "with_scope_definition": {"type": "boolean", "default": True},
                    "neutralise_targets": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Set true when the export will be published: the target fields "
                            "of every inject and chained step (URLs, scan targets, host "
                            "names, domains), the typed scope rules and the sender that name "
                            "a lab host are replaced by example ones in the delivered archive."
                        ),
                    },
                },
                "required": ["scenario_id"],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="import_openaev_scenario",
            effects=Effects.ADDS,
            description=(
                "Import an OpenAEV scenario from an export archive (.zip) attached to "
                "this conversation. Args: file_id (the attached export file, required). "
                "Returns the import result including missingActions - the injector "
                "contracts the target platform is missing (empty when the platform has "
                "every capability the scenario needs)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "file_id": {
                        "type": "string",
                        "description": "ID of the .zip scenario export attached to this conversation.",
                    },
                },
                "required": ["file_id"],
            },
            source=_SOURCE,
        ),
    ]
