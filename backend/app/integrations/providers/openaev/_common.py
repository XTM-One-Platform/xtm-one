# SPDX-License-Identifier: Apache-2.0

"""OpenAEV integration – Adversarial Exposure Validation platform.

Provides comprehensive tools for managing OpenAEV scenarios, assets,
teams, attack patterns, payloads, injects, atomic testing, and more
via the OpenAEV REST API.

Token format passed by the dispatcher: ``base_url||api_token``
(the extra_config base_url is prepended by ``_get_token`` in
integration_tools.py).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from dataclasses import replace as _dc_replace
from typing import Any
from urllib.parse import quote, unquote

import httpx

from app.core.egress import egress_client
from app.core.failures import failure
from app.core.url_identity import redact_url
from app.integrations.http import (
    JWT_PROACTIVE_REFRESH_SKEW_SECONDS as _JWT_PROACTIVE_REFRESH_SKEW_SECONDS,
)
from app.integrations.http import (
    TRANSIENT_RETRY_STATUSES,
    AutoRefreshClient,
    RefreshFn,
    clip_text,
    is_not_found_error,
    provider_error_detail,
    safe_request,
)
from app.integrations.http import (
    RefreshableHeaders as _RefreshableHeaders,
)
from app.integrations.http import (
    bearer_seconds_remaining as _bearer_seconds_remaining,
)
from app.integrations.http import (
    ensure_fresh_token as _ensure_fresh_token,
)

logger = logging.getLogger(__name__)

_PROVIDER = "OpenAEV"

#: Characters of compact JSON a single-object read (an inject, its status trace,
#: an atomic test, a dashboard, the settings) answers before its cut marker.
JSON_READ_CHARS = 12000


def json_answer(value: Any, limit: int = JSON_READ_CHARS) -> str:
    """*value* as compact JSON, cut past *limit* characters with a marker.

    An OpenAEV answer never ends mid-JSON without saying so: a cut answer ends
    with ``... [truncated, N more characters]`` (``clip_text``), so the agent
    knows the object goes on and reads a narrower call instead of trusting a
    partial one.
    """
    return clip_text(json.dumps(value, default=str), limit)


def json_window(value: Any, offset: int = 0, limit: int = JSON_READ_CHARS) -> str:
    """*value* as compact JSON, read by *limit*-character windows from *offset*.

    A read past *limit* is no longer a dead end: the window is cut at an exact
    character (never a word boundary, so the next window starts where this one
    stops) and ends with ``... [truncated, N more characters: read on with
    offset=END]``; a window past the first starts with ``[characters A to B of
    TOTAL]``. Offset 0 on an answer that fits is the plain JSON.
    """
    text = json.dumps(value, default=str)
    total = len(text)
    offset = max(0, offset)
    if offset == 0 and total <= limit:
        return text
    if offset >= total:
        return f"offset {offset} is past the end: the answer is {total} characters."
    end = min(total, offset + limit)
    head = f"[characters {offset} to {end} of {total}]\n" if offset else ""
    tail = f" ... [truncated, {total - end} more characters: read on with offset={end}]" if end < total else ""
    return f"{head}{text[offset:end]}{tail}"


#: Inject content keys that name targets, mapped to the inject relation OpenAEV
#: actually targets. The "Update the inject" form and the executor both read the
#: relations (inject_assets, inject_asset_groups); the same ids left in
#: inject_content alone are ignored: the form shows the field empty and
#: "Required", the injector receives no target.
_CONTENT_TARGET_KEYS: tuple[tuple[str, str], ...] = (
    ("asset_groups", "asset_group_ids"),
    ("assets", "asset_ids"),
)


def _content_ids(content: dict[str, Any], key: str) -> list[str]:
    raw = content.get(key)
    if not isinstance(raw, list):
        return []
    return [v.strip() for v in raw if isinstance(v, str) and v.strip()]


def mirror_content_targets(
    content: Any,
    asset_ids: list[str] | None,
    asset_group_ids: list[str] | None,
) -> tuple[list[str] | None, list[str] | None, str, str]:
    """Carry the targets an inject content names onto the inject relations.

    Returns ``(asset_ids, asset_group_ids, note, error)``. A relation the caller
    did not pass takes the ids of ``content.asset_groups`` / ``content.assets``,
    and *note* says so. A relation the caller passed that misses an id the
    content names is refused in *error* before any write: OpenAEV targets only
    the relation, so that id would be silently skipped.
    """
    if not isinstance(content, dict):
        return asset_ids, asset_group_ids, "", ""
    relations: dict[str, list[str] | None] = {
        "asset_ids": asset_ids,
        "asset_group_ids": asset_group_ids,
    }
    notes: list[str] = []
    for key, param in _CONTENT_TARGET_KEYS:
        ids = _content_ids(content, key)
        if not ids:
            continue
        given = relations[param]
        if given is None:
            relations[param] = ids
            notes.append(f"{param} set from content.{key} ({len(ids)})")
            continue
        missing = [i for i in ids if i not in given]
        if missing:
            return (
                asset_ids,
                asset_group_ids,
                "",
                (
                    f"content.{key} names {', '.join(missing)}, absent from {param}. "
                    f"OpenAEV targets only {param} (the inject form and the executor "
                    f"read it, never content.{key}): add them to {param} or drop "
                    f"them from content."
                ),
            )
    note = ""
    if notes:
        note = "Targets: " + "; ".join(notes) + ", since OpenAEV targets the inject relations, never the content."
    return relations["asset_ids"], relations["asset_group_ids"], note, ""


def _relation_ids(raw: Any, id_key: str) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for v in raw:
        if isinstance(v, str) and v:
            out.append(v)
        elif isinstance(v, dict) and v.get(id_key):
            out.append(str(v[id_key]))
    return out


def inject_carries_relations(inject: Any) -> bool:
    """True when an inject answer carries its target relations at all.

    OpenAEV answers the atomic-testing routes with ``InjectResultOverviewOutput``,
    which has no ``inject_assets`` / ``inject_asset_groups``: their absence
    means "not in this answer", never "empty".
    """
    return isinstance(inject, dict) and ("inject_assets" in inject or "inject_asset_groups" in inject)


def inject_targets_line(
    inject: Any,
    asked_asset_ids: list[str] | None = None,
    asked_asset_group_ids: list[str] | None = None,
    *,
    exact: bool = False,
) -> str:
    """One line naming the targets an inject answer stores on its relations.

    Empty when the answer is not an object or carries neither relation key (the
    relations are absent from that answer, not empty: no count, no warning). A
    content that selects targets (``target_selector``) with both relations
    empty is flagged: the injector would receive no target. A ``manual``
    selector reads ``content.targets`` instead: those are named, and only an
    empty list is flagged. Ids asked by the
    write (*asked_asset_ids*, *asked_asset_group_ids*) and missing from the
    stored relations are named: OpenAEV drops an unknown id or an id of another
    tenant without an error. Ids stored BEYOND a non-empty asked list are named
    too: OpenAEV adds the asset groups of the tag rules matching a scenario's
    tags on inject creation, which widens the scope the caller asked for.
    *exact* (a create) names every stored id the caller did not ask, an empty
    relation included, as soon as one target was asked (xtm-one #4583).
    """
    if not inject_carries_relations(inject):
        return ""
    groups = _relation_ids(inject.get("inject_asset_groups"), "asset_group_id")
    assets = _relation_ids(inject.get("inject_assets"), "asset_id")
    line = (
        f"Targets stored: {len(groups)} asset group(s)"
        + (f" [{', '.join(groups)}]" if groups else "")
        + f", {len(assets)} asset(s)"
        + (f" [{', '.join(assets)}]" if assets else "")
        + "."
    )
    missing = [a for a in asked_asset_ids or [] if a not in assets]
    missing += [g for g in asked_asset_group_ids or [] if g not in groups]
    if missing:
        line += f" Not stored: {', '.join(missing)}; unknown id or another tenant."
    added = extra_target_ids(inject, asked_asset_ids, asked_asset_group_ids, exact=exact)
    if added:
        line += f" Added by OpenAEV beyond those asked (tag rules of the scenario's tags): {', '.join(added)}."
    content = inject.get("inject_content")
    if not isinstance(content, dict) or not content.get("target_selector"):
        return line
    if target_selector(content) == "manual":
        manual = _manual_content_targets(content)
        if manual:
            return line + f" Manual targets (content.targets, read by the injector): {', '.join(manual)}."
        return line + (
            " Warning: the content selects manual targets but content.targets is "
            "empty: the injector receives no target."
        )
    if not groups and not assets:
        line += (
            " Warning: the content selects targets but no asset or asset group "
            "is stored: the injector receives no target."
        )
    return line


def extra_target_ids(
    inject: Any,
    asked_asset_ids: list[str] | None = None,
    asked_asset_group_ids: list[str] | None = None,
    *,
    exact: bool = False,
) -> list[str]:
    """The ids an inject stores beyond the asked lists, assets then groups.

    An asked list that is None or empty asks for nothing in particular: no id
    of that relation is extra. With *exact* (an inject create whose caller
    named at least one target, xtm-one #4583) both relations are exact: an
    empty asked list makes every stored id of that relation extra. *exact*
    with no target asked at all asks nothing.
    """
    if not inject_carries_relations(inject):
        return []
    exact = exact and bool(asked_asset_ids or asked_asset_group_ids)
    out: list[str] = []
    if asked_asset_ids or exact:
        out += [a for a in _relation_ids(inject.get("inject_assets"), "asset_id") if a not in (asked_asset_ids or [])]
    if asked_asset_group_ids or exact:
        out += [
            g
            for g in _relation_ids(inject.get("inject_asset_groups"), "asset_group_id")
            if g not in (asked_asset_group_ids or [])
        ]
    return out


def target_selector(content: Any) -> str:
    """The target type an inject content selects (``target_selector``), empty when it selects none.

    An injector contract writes its default as a list, and an inject stored
    before OpenAEV unwrapped single choices (openaev #10049) may still hold
    ``["asset-groups"]``: a one-element list reads as its element.
    """
    value = content.get("target_selector") if isinstance(content, dict) else None
    if isinstance(value, list) and len(value) == 1:
        value = value[0]
    return value if isinstance(value, str) else ""


def _manual_content_targets(content: dict[str, Any]) -> list[str]:
    """The targets a ``target_selector = manual`` content names in ``targets``.

    The injector (Nmap and the like) reads them from the content, never from the
    inject relations. OpenAEV stores them as one text (comma or line separated)
    or as a list.
    """
    raw = content.get("targets")
    values = raw if isinstance(raw, list) else [raw]
    out: list[str] = []
    for value in values:
        if not isinstance(value, str):
            continue
        out.extend(part.strip() for part in re.split(r"[,\n]", value) if part.strip())
    return out


def stored_targets_line(
    answer: Any,
    stored: Any,
    asked_asset_ids: list[str] | None = None,
    asked_asset_group_ids: list[str] | None = None,
) -> str:
    """The targets line of an atomic-test write or read.

    *stored* is the follow-up ``GET /api/injects/{id}`` answer (None when it
    failed), read first; then the write's own *answer*. When neither carries the
    relations the line says the stored targets are unknown instead of claiming
    zero.
    """
    for source in (stored, answer):
        if inject_carries_relations(source):
            return inject_targets_line(source, asked_asset_ids, asked_asset_group_ids)
    return (
        "Targets stored: not readable (OpenAEV's answer carries no relations and "
        "the inject read failed); read the inject again to check them."
    )


#: Inject keys moved to the end of an inject read's JSON, in this order: the
#: outcome (status, expectation results, traces) before the bulky definition
#: (payload text, contract, content), so the relations, the scalar fields and
#: the outcome are read before any cut marker (#7200).
_INJECT_BULKY_KEYS: tuple[str, ...] = (
    "inject_status",
    "inject_expectations",
    "status_traces",
    "status_payload_output",
    "inject_injector_contract",
    "inject_content",
    "inject_documents",
    "inject_kill_chain_phases",
    "inject_attack_patterns",
)

#: Long parts of ``inject_status`` an inject read shows as keys of their own,
#: after the expectation results: inside the status they push the scores out of
#: the first window.
_INJECT_STATUS_LONG_KEYS: tuple[str, ...] = ("status_traces", "status_payload_output")

#: The two copies OpenAEV sends of a contract's definition (its form fields and
#: template variables): the parsed object and the stored JSON string.
_CONTRACT_DEFINITION_KEYS: tuple[str, ...] = ("convertedContent", "injector_contract_content")


def _without_contract_definition(contract: Any) -> tuple[Any, str]:
    """A copy of an inject's contract without its definition, and the line saying so ('' when it carries none)."""
    if not isinstance(contract, dict) or not any(k in contract for k in _CONTRACT_DEFINITION_KEYS):
        return contract, ""
    kept = {k: v for k, v in contract.items() if k not in _CONTRACT_DEFINITION_KEYS}
    contract_id = kept.get("injector_contract_id")
    call = (
        f"get_openaev_injector_contract(contract_id='{contract_id}')"
        if contract_id
        else "get_openaev_injector_contract"
    )
    return kept, f"Contract definition left out: {call} reads its fields."


def inject_read_answer(inject: Any, limit: int = JSON_READ_CHARS, offset: int = 0) -> str:
    """An inject read: its targets line first, then its JSON, bulky keys last.

    The stored targets (``inject_asset_groups``, ``inject_assets``) are always
    named in full ahead of the JSON, so a large ``inject_content`` (a long
    command line, many arguments) that pushes the answer past *limit* never
    hides the relations the executor targets. The status and the expectation
    results come before the traces, the payload text and the contract, whose
    definition is left out and named by one line (#7200). The JSON is read by
    windows (``json_window``): a cut names the *offset* that reads on, the
    targets line still first. *inject* is never changed. Not an object: its
    JSON alone.
    """
    if not isinstance(inject, dict):
        return json_window(inject, offset, limit)
    shown = dict(inject)
    status = shown.get("inject_status")
    if isinstance(status, dict):
        shown["inject_status"] = {k: v for k, v in status.items() if k not in _INJECT_STATUS_LONG_KEYS}
        shown.update({k: status[k] for k in _INJECT_STATUS_LONG_KEYS if k in status})
    contract_line = ""
    if "inject_injector_contract" in shown:
        shown["inject_injector_contract"], contract_line = _without_contract_definition(
            shown["inject_injector_contract"]
        )
    ordered = {k: v for k, v in shown.items() if k not in _INJECT_BULKY_KEYS}
    ordered.update({k: shown[k] for k in _INJECT_BULKY_KEYS if k in shown})
    return "\n".join(
        part for part in (inject_targets_line(inject), contract_line, json_window(ordered, offset, limit)) if part
    )


# Transient upstream statuses that IDEMPOTENT OpenAEV calls opt into retrying at
# the HTTP layer (via ``_api(..., retry_transient=True)``). The shared gateway
# set is 502/503/504; OpenAEV also surfaces its own transient faults (a brief EE
# capability re-check, a DB deadlock, a restarting replica) as a bare 500, so
# that is added here. A quiet, backed-off HTTP-layer retry turns such a blip into
# one successful tool call instead of an error the autonomous orchestrator then
# re-issues many times in a row (the 6x scope-PUT retry storm the operator saw).
# Only ever opt in calls that are safe to repeat - reads, PUT scope, PUT step
# update, evaluate, and author (idempotent while a step is still pending).
_OPENAEV_TRANSIENT_RETRY_STATUSES = frozenset({500}) | TRANSIENT_RETRY_STATUSES

#: Callback injected by ``integration_tools`` that persists tool-generated
#: bytes as a real downloadable ``FileAttachment`` (``(filename, data,
#: content_type) -> FileRef | None``). Used by the reporting download action.
PersistFileFn = Callable[[str, bytes, str], Awaitable[Any]]

# Map (entity_type → UI path under base_url) for OpenAEV entities that have
# a known canonical UI route. Mirrors the constants in OpenAEV's
# ``openaev-front/src/constants/BaseUrls.ts``. Entities whose UI surface is
# query-only (attack_patterns, vulnerabilities, injector_contracts) are
# deliberately absent — no link is better than a wrong link, so the formatter
# emits no ``Link:`` line for those types.
#
# OpenAEV v3 reorganised the admin routes. Verified against the front router
# (``openaev-front/src/admin/Index.tsx``), NOT ``constants/BaseUrls.ts`` - that
# file still exports ``PAYLOAD_BASE_URL = '/admin/payloads'`` for which no
# route exists any more. The moves that invalidated our previous map:
#   ``/admin/assets/endpoints`` -> ``/admin/assets``
#   ``/admin/teams/teams``      -> ``/admin/teams``
#   ``/admin/teams/players``    -> ``/admin/persons``
#   ``/admin/payloads``         -> ``/admin/threat-arsenal`` (LIST ONLY - the
#       Threat Arsenal has no per-action detail route, so a payload deep link
#       cannot be built at all and ``payload`` is deliberately absent here.)
# Only entity types with a verified ``/<section>/:id`` detail route belong in
# this map; anything else must emit no link at all.
_AEV_UI_PATHS: dict[str, str] = {
    "asset": "/admin/assets",
    "asset_group": "/admin/asset_groups",
    "security_platform": "/admin/security_platforms",
    "team": "/admin/teams",
    "player": "/admin/persons",
    "organization": "/admin/organizations",
    "scenario": "/admin/scenarios",
    "exercise": "/admin/simulations",
    "atomic_testing": "/admin/atomic_testings",
    "finding": "/admin/findings",
}


def aev_ui_url(base_url: str, entity_type: str, entity_id: str | None, tenant_id: str = "") -> str:
    """The OpenAEV UI page of the entity, or ``""`` (#2468).

    On a tenant-scoped OpenAEV the UI route carries the tenant segment
    (``{base}/{tenant_id}/admin/scenarios/{id}``), the form OpenAEV itself
    reports; without a resolved tenant the legacy form. Empty when ``base_url``
    is empty (never a bare path the chat UI would resolve against its own
    origin), ``entity_id`` is missing or ``"N/A"``, or ``entity_type`` is not in
    ``_AEV_UI_PATHS``.
    """
    if not base_url or not entity_id or entity_id == "N/A":
        return ""
    path = _AEV_UI_PATHS.get(entity_type)
    if not path:
        return ""
    tenant = f"/{quote(tenant_id.strip(), safe='')}" if tenant_id and tenant_id.strip() else ""
    return f"{base_url.rstrip('/')}{tenant}{path}/{entity_id}"


def _aev_link(base_url: str, entity_type: str, entity_id: str | None, tenant_id: str = "") -> str:
    """Return a markdown ``Link:`` line for the entity (:func:`aev_ui_url`), or ``""``."""
    url = aev_ui_url(base_url, entity_type, entity_id, tenant_id)
    return f"  Link: [Open in OpenAEV]({url})" if url else ""


async def ui_tenant_id(headers: Any) -> str:
    """The tenant the tool set's calls go to, for its UI links (#2468); ``""`` when none or unresolved.

    Same resolver as :func:`_scope_path`: headers without one (a bare collector) are unscoped.
    """
    resolver = getattr(headers, "tenant_scope", None)
    if resolver is None:
        return ""
    try:
        scope = await resolver.tenant_scope()
    except Exception:  # a link without the tenant beats no answer
        logger.debug("OpenAEV tenant unreadable for a UI link", exc_info=True)
        return ""
    return "" if scope.error else (scope.tenant_id or "")


# ---------------------------------------------------------------------------
# Scenario / payload enums (matching OpenAEV API constants)
# ---------------------------------------------------------------------------

SCENARIO_CATEGORIES = [
    "global-crisis",
    "attack-scenario",
    "media-pressure",
    "data-exfiltration",
    "capture-the-flag",
    "vulnerability-exploitation",
    "lateral-movement",
    "url-filtering",
]

SCENARIO_MAIN_FOCUS = [
    "incident-response",
    "endpoint-protection",
    "web-filtering",
    "standard-operating-procedure",
    "crisis-communication",
    "strategic-reaction",
]

SCENARIO_SEVERITIES = ["low", "medium", "high", "critical"]

PAYLOAD_TYPES = ["Command", "Executable", "FileDrop", "DnsResolution", "NetworkTraffic"]

COMMAND_EXECUTORS = ["psh", "cmd", "bash", "sh"]

PLATFORMS = ["Linux", "Windows", "MacOS", "Container", "Service", "Generic", "Internal"]

# ---------------------------------------------------------------------------
# Output-parser enums (payload / threat-arsenal "output parsers")
#
# Mirrors ``ParserMode`` and ``ContractOutputType`` in openaev-model. The LLM
# routinely invents near-miss tokens here (``STD_OUT`` for ``STDOUT``, ``host``
# for a type that does not exist), so we validate/normalize the nested
# ``*_output_parsers`` before they reach OpenAEV: obvious aliases are corrected
# silently and unknown tokens fail locally with the exact allowed set, instead
# of round-tripping to a 400 (or, before hardening, a 500).
# ---------------------------------------------------------------------------

#: ``io.openaev.database.model.ParserMode``.
PARSER_MODES = ["STDOUT", "STDERR", "READ_FILE"]

#: ``io.openaev.database.model.ParserType`` - the API accepts ONLY REGEX.
PARSER_TYPES = ["REGEX"]

#: Safe spelling aliases the model tends to emit -> the canonical ParserMode.
_PARSER_MODE_ALIASES = {
    "STD_OUT": "STDOUT",
    "STDOUT": "STDOUT",
    "STD_ERR": "STDERR",
    "STDERR": "STDERR",
    "READFILE": "READ_FILE",
    "READ_FILE": "READ_FILE",
    "FILE": "READ_FILE",
}

#: ``io.openaev.database.model.ContractOutputType`` (the finding types a parser
#: can emit). These are the exact lowercase tokens the API accepts.
CONTRACT_OUTPUT_TYPES = [
    "text",
    "number",
    "port",
    "portscan",
    "ipv4",
    "ipv6",
    "credentials",
    "username",
    "admin_username",
    "sid",
    "asset",
    "computer",
    "share",
    "cve",
    "vulnerability",
    "group",
    "file",
    "delegation",
    "password_policy",
    "asreproastable_account",
    "kerberoastable_account",
    "account_with_password_not_required",
    "expectation_signature",
    "action_output",
]

#: Safe aliases for contract-output types -> the canonical token.
_CONTRACT_OUTPUT_TYPE_ALIASES = {
    "ip": "ipv4",
    "ipv_4": "ipv4",
    "ipv_6": "ipv6",
    "user": "username",
    "hostname": "computer",
}

#: The ``FilterGroup`` key OpenAEV uses to select injector contracts / threat
#: arsenal actions by the finding types they can PRODUCE. Mirrors
#: ``ProvidingFilterSpecificationBuilder.PROVIDING_FILTER_KEY`` (openaev-api): the
#: platform matches a contract when ANY requested output type is produced, via
#: the payload output parsers OR the native-injector content ``outputs`` array.
#: Filtering by producing is for REUSE. Payload-based contracts that produce
#: none are fork candidates and must still be returned alongside (merged after
#: the producing-filtered search). Native injectors without a payload are not
#: added as fork candidates - reuse their id; they cannot be duplicated.
PROVIDING_FILTER_KEY = "injector_contract_providing"


def _resolve_output_types(values: list[str]) -> tuple[list[str], str]:
    """Canonicalize + validate a list of contract output-type tokens.

    Returns ``(resolved, "")`` on success or ``([], error)`` naming the allowed
    set. This matters because OpenAEV resolves an UNKNOWN providing value to the
    empty set and returns zero rows with a 200 - a silent "no matches" that looks
    like "no such contract exists". Failing locally with the exact token list
    keeps a typo from being read as an absence.
    """
    resolved: list[str] = []
    for v in values:
        if not isinstance(v, str) or not v.strip():
            continue
        lowered = v.strip().lower()
        canonical = _CONTRACT_OUTPUT_TYPE_ALIASES.get(lowered, lowered)
        if canonical not in CONTRACT_OUTPUT_TYPES:
            return [], (f"output_types must be drawn from: {', '.join(CONTRACT_OUTPUT_TYPES)} (got '{v}').")
        if canonical not in resolved:
            resolved.append(canonical)
    return resolved, ""


def _providing_filter_clause(output_types: list[str]) -> dict:
    """Build the ``providing`` filter selecting contracts producing ANY of the types.

    ``output_types`` is already resolved by ``_resolve_output_types``. Uses ``eq``
    (any-of) - the operator OpenAEV's generic query builder honours across BOTH
    contract shapes: a join on ``payload.outputParsers.contractOutputElements.type``
    for payload actions and an ILIKE over the native-injector ``content`` JSON.
    The caller merges the returned clause into a ``FilterGroup``.
    """
    return {"key": PROVIDING_FILTER_KEY, "operator": "eq", "values": output_types}


def _merge_filter_clause(filter_group: dict | None, clause: dict) -> tuple[dict, str]:
    """AND-compose ``clause`` with an existing ``FilterGroup`` (or wrap it).

    Returns ``(merged, "")`` on success or ``({}, error)``. OpenAEV filter
    groups are FLAT - ``Filters.Filter`` (openaev-model) has no nested group -
    so a narrowing clause cannot be AND-composed with an ``or`` group by
    nesting. Appending it to an ``or`` group would OR it in and silently
    BROADEN the results (the opposite of narrowing), so that case fails loudly
    instead. A missing mode defaults to ``and``, matching the platform.
    """
    if not filter_group:
        return {"mode": "and", "filters": [clause]}, ""
    mode = str(filter_group.get("mode") or "and").lower()
    if mode != "and":
        return {}, (
            f"The '{clause.get('key')}' clause narrows results, so it only "
            "composes with a filter_group whose mode is 'and'. OpenAEV filter "
            "groups cannot be nested, so appending it to your 'or' group would "
            "OR it in and broaden the results instead of narrowing them. "
            "Either drop the argument that adds it (output_types, status) or "
            "restate the filter_group as an 'and' group."
        )
    merged = dict(filter_group)
    merged["filters"] = [*(filter_group.get("filters") or []), clause]
    return merged, ""


def _is_payload_based_contract(item: dict) -> bool:
    """True when the contract/action is backed by a duplicable payload.

    Injector contracts: ``injector_contract_payload`` dict with ``payload_id``,
    or ``injector_contract_payload_type`` set. Arsenal search rows:
    ``action_payload`` dict with ``payload_id``. Arsenal full output (the
    ``GET /api/threat_arsenals/{id}`` record, which carries no
    ``action_payload``): the payload-only fields its mapper fills from the
    payload (``action_source``, ``action_output_parsers``, ``command_*``,
    ``dns_resolution_hostname``, ``file_drop_file``, ``executable_file``) and
    leaves null for a native contract. Native injectors (NetExec, Nmap,
    email, ...) have none of these and cannot be duplicated.
    """
    payload = item.get("injector_contract_payload")
    if not isinstance(payload, dict):
        payload = item.get("action_payload")
    if isinstance(payload, dict) and payload.get("payload_id"):
        return True
    payload_type = item.get("injector_contract_payload_type")
    if isinstance(payload_type, str) and payload_type.strip():
        return True
    if item.get("action_output_parsers") is not None:
        return True
    return any(item.get(field) for field in _FULL_OUTPUT_PAYLOAD_FIELDS)


# Fields of ThreatArsenalActionFullOutput set only for a payload-backed action.
_FULL_OUTPUT_PAYLOAD_FIELDS = (
    "action_source",
    "command_executor",
    "command_content",
    "dns_resolution_hostname",
    "file_drop_file",
    "executable_file",
)


#: Commands that leave an endpoint changed after the run (xtm-one #4108): a
#: service, a scheduled task, an account added or enabled, a registry value;
#: a file written outside temp is matched by file_write_markers (#4652).
#: Small and conservative on purpose: a match without a cleanup command keeps
#: the inject disabled, a miss changes nothing.
_DESTRUCTIVE_COMMAND_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("sc create", re.compile(r"\bsc(?:\.exe)?\s+(?:\\\\\S+\s+)?create\b", re.IGNORECASE)),
    ("schtasks /create", re.compile(r"\bschtasks(?:\.exe)?\b[^\n]*?\s/create\b", re.IGNORECASE)),
    ("net user /add", re.compile(r"\bnet1?(?:\.exe)?\s+user\b[^\n]*?\s/add\b", re.IGNORECASE)),
    ("net user /active:yes", re.compile(r"\bnet1?(?:\.exe)?\s+user\b[^\n]*?\s/active:yes\b", re.IGNORECASE)),
    ("reg add", re.compile(r"\breg(?:\.exe)?\s+add\b", re.IGNORECASE)),
    ("New-Service", re.compile(r"\bNew-Service\b", re.IGNORECASE)),
    ("Set-LocalUser -Enabled", re.compile(r"\bSet-LocalUser\b[^\n]*?\s-Enabled\b", re.IGNORECASE)),
    ("Enable-LocalUser", re.compile(r"\bEnable-LocalUser\b", re.IGNORECASE)),
)


#: File-writing commands (xtm-one #4652): a copy, an expand, a download or a
#: redirection whose destination is a persistent path. Only an absolute
#: destination (a drive, a share, an environment variable, a rooted Unix path)
#: outside the temp folders counts; a relative or placeholder one does not.
#: An administrative share (``\\host\c$\...``) always counts.
_COPY_VERBS = frozenset({"copy", "xcopy", "robocopy", "move", "expand", "cp", "mv", "copy-item", "move-item"})
_PATH_VERBS = frozenset({"set-content", "out-file", "add-content", "tee", "tee-object"})
_DOWNLOAD_OUTPUT_FLAGS = {
    "invoke-webrequest": ("-outfile",),
    "iwr": ("-outfile",),
    "curl": ("-o", "--output"),
    "wget": ("-O", "--output-document"),
}
_VALUE_FLAGS = ("-destination", "-path", "-filepath", "-literalpath")
#: The switches of the PowerShell write cmdlets: every other ``-Flag`` takes a value.
_POWERSHELL_SWITCHES = frozenset(
    {"-append", "-asbytestream", "-confirm", "-force", "-noclobber", "-nonewline", "-passthru", "-whatif"}
)
_WRITE_VERBS = _COPY_VERBS | _PATH_VERBS | frozenset(_DOWNLOAD_OUTPUT_FLAGS) | {"certutil", "new-item"}
_STATEMENT_TOKEN = re.compile(r'"[^"]*"|\'[^\']*\'|&&|\|\||[;&|\n]|[^\s;&|"\']+')
_SEPARATORS = frozenset({"&&", "||", ";", "&", "|", "\n"})
_STREAM_MERGE = re.compile(r"\d?>&\d")
_WINDOWS_SWITCH = re.compile(r"^/[A-Za-z0-9?:+*-]+$")
_ADMIN_SHARE = re.compile(r"^\\\\[^\\]+\\[a-z]\$(?:\\|$)")
_ABSOLUTE_PATH = re.compile(r"^(?:[a-z]:\\|\\\\|\\|~\\|%[a-z_()]+%|\$env:|\$\{env:|\$\{?[a-z_]+\}?\\)")
_TEMP_PREFIXES = (
    "%temp%",
    "%tmp%",
    "$env:temp",
    "$env:tmp",
    "${env:temp}",
    "${env:tmp}",
    "$tmpdir",
    "${tmpdir}",
    "c:\\windows\\temp",
    "%systemroot%\\temp",
    "%windir%\\temp",
    "\\tmp",
    "\\var\\tmp",
)
_NULL_SINKS = frozenset({"nul", "$null", "\\dev\\null", "\\dev\\stdout", "\\dev\\stderr"})


def _persistent_destination(raw: str) -> bool:
    """Whether *raw* names a path a run leaves behind: absolute and outside temp."""
    path = raw.strip().strip("\"'").lower().replace("/", "\\")
    if not path or path in _NULL_SINKS:
        return False
    if _ADMIN_SHARE.match(path):
        return True
    if not _ABSOLUTE_PATH.match(path):
        return False
    if "\\appdata\\local\\temp" in path:
        return False
    return not any(path == prefix or path.startswith(prefix + "\\") for prefix in _TEMP_PREFIXES)


def _statements(text: str) -> list[list[str]]:
    """*text* split into statements of tokens; a quoted argument with a space
    (``powershell -c "..."``, ``cmd /c "..."``) is also read as its own text."""
    statements: list[list[str]] = [[]]
    nested: list[list[str]] = []
    for token in _STATEMENT_TOKEN.findall(_STREAM_MERGE.sub(" ", text)):
        if token in _SEPARATORS:
            statements.append([])
            continue
        if token[:1] in "\"'" and " " in token:
            nested.extend(_statements(token[1:-1]))
        statements[-1].append(token.strip("\"'"))
    return [statement for statement in statements + nested if statement]


def _flag_value(args: list[str], flags: tuple[str, ...], *, case_sensitive: bool = False) -> str | None:
    """The value after the first of *flags* in *args* (``-o x``, ``-o=x``, ``-OutFile:x``)."""
    for index, arg in enumerate(args):
        key = arg if case_sensitive else arg.lower()
        for flag in flags:
            if key == flag:
                return args[index + 1] if index + 1 < len(args) else None
            if key.startswith((flag + "=", flag + ":")) and len(arg) > len(flag) + 1:
                return arg[len(flag) + 1 :]
    return None


def _positionals(args: list[str], *, windows: bool) -> list[str]:
    """The arguments of *args* that are not switches (``-x``, and ``/x`` for a Windows verb)."""
    return [a for a in args if not a.startswith("-") and not (windows and _WINDOWS_SWITCH.match(a))]


def _powershell_positionals(args: list[str]) -> list[str]:
    """The positional arguments of a PowerShell cmdlet call: a ``-Flag value``
    pair is skipped whole (``-Encoding utf8``, ``-Value 1``), a switch alone."""
    positionals: list[str] = []
    skip = False
    for arg in args:
        if skip:
            skip = False
            continue
        if arg.startswith("-"):
            skip = ":" not in arg and arg.lower() not in _POWERSHELL_SWITCHES
            continue
        positionals.append(arg)
    return positionals


def _redirect_targets(tokens: list[str]) -> list[str]:
    """The targets of the ``>`` / ``>>`` redirections of a statement."""
    targets: list[str] = []
    for index, token in enumerate(tokens):
        match = re.match(r"^\d?>>?(.*)$", token)
        if not match:
            continue
        target = match.group(1) or (tokens[index + 1] if index + 1 < len(tokens) else "")
        if target:
            targets.append(target)
    return targets


def _write_destinations(verb: str, args: list[str]) -> list[str]:
    """The destinations a file-writing *verb* writes with *args*."""
    if verb in _DOWNLOAD_OUTPUT_FLAGS:
        value = _flag_value(args, _DOWNLOAD_OUTPUT_FLAGS[verb], case_sensitive=verb in ("curl", "wget"))
        return [value] if value else []
    if verb == "certutil":
        if not any(a.lower() in ("-urlcache", "/urlcache") for a in args):
            return []
        files = [a for a in _positionals(args, windows=True) if "://" not in a]
        return files[-1:]
    if verb == "new-item":
        if (_flag_value(args, ("-itemtype", "-type")) or "").lower() != "file":
            return []
        value = _flag_value(args, ("-path",))
        return [value] if value else _positionals(args, windows=False)[:1]
    if verb in _PATH_VERBS:
        value = _flag_value(args, _VALUE_FLAGS[1:])
        if value:
            return [value]
        if verb == "tee":
            return _positionals(args, windows=False)
        return _powershell_positionals(args)[:1]
    value = _flag_value(args, ("-destination",))
    if value:
        return [value]
    positionals = _positionals(args, windows=verb in ("copy", "xcopy", "robocopy", "move", "expand"))
    if len(positionals) < 2:
        return []
    return [positionals[1]] if verb == "robocopy" else [positionals[-1]]


def file_write_markers(command: str) -> list[str]:
    """The file-writing verbs of *command* whose destination outlives the run.

    Names each verb once, in the order met: ``expand outside temp``,
    ``Copy-Item outside temp``, ``> outside temp`` for a redirection.
    """
    found: list[str] = []
    for tokens in _statements(command or ""):
        redirects = _redirect_targets(tokens)
        if any(_persistent_destination(target) for target in redirects) and "> outside temp" not in found:
            found.append("> outside temp")
        plain = [
            token
            for i, token in enumerate(tokens)
            if not re.match(r"^\d?>", token) and not (i and re.match(r"^\d?>>?$", tokens[i - 1]))
        ]
        # The first write verb of the statement, so `cmd /c copy` and `sudo cp` count.
        for index, token in enumerate(plain):
            verb = re.sub(r"\.exe$", "", token.lower().rsplit("\\", 1)[-1].rsplit("/", 1)[-1])
            if verb not in _WRITE_VERBS:
                continue
            if any(_persistent_destination(d) for d in _write_destinations(verb, plain[index + 1 :])):
                name = f"{token.rsplit(chr(92), 1)[-1]} outside temp"
                if name.lower() not in (f.lower() for f in found):
                    found.append(name)
            break
    return found


def destructive_command_markers(command: str) -> list[str]:
    """The destructive patterns *command* matches, in list order, then its
    file writes outside temp (:func:`file_write_markers`)."""
    text = command or ""
    markers = [name for name, pattern in _DESTRUCTIVE_COMMAND_PATTERNS if pattern.search(text)]
    return markers + file_write_markers(text)


_ARGUMENT_PLACEHOLDER = re.compile(r"#\{([^#{}]+)\}")
#: A placeholder that is a whole word: OpenAEV passes its value as one argument.
_ARGUMENT_WORD = re.compile(r"(?<![^\s;|&>=:])#\{([^#{}]+)\}(?![^\s;|&])")
#: Argument types whose value is chosen at run time (the file placed on the
#: endpoint, the target's address): their stored default is an id or a property
#: name, never the text of the command.
_RUN_TIME_ARGUMENT_TYPES = frozenset({"document", "targeted-asset"})


def _with_argument_defaults(command: str, payload: dict[str, Any]) -> str:
    """*command* with each ``#{key}`` replaced by the payload's own default for it.

    An argument without a default, or with a value chosen at run time, stays a
    placeholder: its value is unknown here, never guessed (xtm-one #7077).
    """
    arguments = payload.get("payload_arguments")
    defaults = {
        str(argument.get("key")): str(argument["default_value"])
        for argument in (arguments if isinstance(arguments, list) else [])
        if isinstance(argument, dict)
        and argument.get("default_value") not in (None, "")
        and argument.get("type") not in _RUN_TIME_ARGUMENT_TYPES
    }

    def word(match: re.Match[str]) -> str:
        value = defaults.get(match.group(1), match.group(0))
        return f"'{value}'" if re.search(r"\s", value) and "'" not in value else value

    command = _ARGUMENT_WORD.sub(word, command)
    return _ARGUMENT_PLACEHOLDER.sub(lambda match: defaults.get(match.group(1), match.group(0)), command)


def _unique_markers(markers: list[str]) -> list[str]:
    """*markers* once each, in the order met, whatever their case."""
    unique: dict[str, str] = {}
    for marker in markers:
        unique.setdefault(marker.lower(), marker)
    return list(unique.values())


def _destructive_markers_by_source(payload: dict[str, Any]) -> tuple[list[str], list[str]]:
    """The destructive patterns of a payload's command, and of the get commands
    of its prerequisites. A check command only tests a condition: left out."""
    command = destructive_command_markers(_with_argument_defaults(str(payload.get("command_content") or ""), payload))
    prerequisites = payload.get("payload_prerequisites")
    from_prerequisites: list[str] = []
    for prerequisite in prerequisites if isinstance(prerequisites, list) else []:
        if isinstance(prerequisite, dict):
            get_command = _with_argument_defaults(str(prerequisite.get("get_command") or ""), payload)
            from_prerequisites += destructive_command_markers(get_command)
    return command, _unique_markers(from_prerequisites)


def destructive_without_cleanup(payload: Any) -> list[str]:
    """The destructive patterns of a payload that carries no cleanup command,
    in its command or in the get command of a prerequisite (xtm-one #7077).

    Empty when the payload has a ``payload_cleanup_command``, runs no
    destructive command, or is not a payload (a native contract).
    """
    if not isinstance(payload, dict):
        return []
    if str(payload.get("payload_cleanup_command") or "").strip():
        return []
    command, from_prerequisites = _destructive_markers_by_source(payload)
    return _unique_markers(command + from_prerequisites)


def describe_destructive(payload: dict[str, Any]) -> str:
    """What a destructive payload runs and where: ``its payload runs X``, ``its
    payload's prerequisite runs Y``, or both."""
    command, from_prerequisites = _destructive_markers_by_source(payload)
    if not from_prerequisites:
        return f"its payload runs {', '.join(command)}"
    if not command:
        return f"its payload's prerequisite runs {', '.join(from_prerequisites)}"
    return f"its payload runs {', '.join(command)} and its prerequisite runs {', '.join(from_prerequisites)}"


#: Removal verbs a cleanup may run on a folder (xtm-one #4900).
_REMOVE_VERBS = frozenset({"remove-item", "ri", "rm", "rmdir", "rd", "del", "erase"})
_RECURSIVE_SHORT_FLAG = re.compile(r"^-[fvi]*r[fvi]*$")
#: Machine-wide Windows folders a command may name through an environment
#: variable (``%ProgramData%``, ``$env:ProgramData``): the default expansion, so
#: both spellings of one folder compare equal. Per-user folders (TEMP, APPDATA)
#: are left as written.
_WINDOWS_FOLDER_VARIABLES = {
    "programdata": "c:\\programdata",
    "allusersprofile": "c:\\programdata",
    "public": "c:\\users\\public",
    "systemdrive": "c:",
    "systemroot": "c:\\windows",
    "windir": "c:\\windows",
    "programfiles": "c:\\program files",
}
_FOLDER_VARIABLE = re.compile(r"^(?:%([a-z]+)%|\$\{?env:([a-z]+)\}?)")


def _expand_folder_variable(path: str) -> str:
    """*path* (lower case) with a leading machine-wide folder variable expanded."""
    match = _FOLDER_VARIABLE.match(path)
    if not match:
        return path
    folder = _WINDOWS_FOLDER_VARIABLES.get(match.group(1) or match.group(2))
    return folder + path[match.end() :] if folder else path


def _normal_path(raw: str) -> str:
    """*raw* as a comparable path: unquoted, lower case, backslashes, a leading
    machine-wide folder variable expanded (``%ProgramData%`` is ``c:\\programdata``),
    no trailing separator or wildcard (``C:/X/*`` is ``c:\\x``)."""
    path = _expand_folder_variable(raw.strip().strip("\"'").lower().replace("/", "\\"))
    for suffix in ("\\*.*", "\\*"):
        if path.endswith(suffix):
            path = path[: -len(suffix)]
    return path.rstrip("\\")


def _is_absolute(path: str) -> bool:
    """Whether a normalised *path* is absolute and below a root (``c:\\`` alone is not)."""
    return bool(path) and bool(_ABSOLUTE_PATH.match(path + "\\")) and "\\" in path.lstrip("\\")


def recursive_cleanup_roots(cleanup: str) -> list[str]:
    """The absolute folders *cleanup* removes recursively, normalised.

    ``Remove-Item -Recurse X``, ``rm -rf X``, ``rmdir /s X`` and ``del /s X``
    count; a removal of named files does not.
    """
    roots: list[str] = []
    for tokens in _statements(cleanup or ""):
        for index, token in enumerate(tokens):
            verb = re.sub(r"\.exe$", "", token.lower().rsplit("\\", 1)[-1].rsplit("/", 1)[-1])
            if verb not in _REMOVE_VERBS:
                continue
            args = tokens[index + 1 :]
            lowered = [a.lower() for a in args]
            recursive = verb in ("rmdir", "rd") and "/s" in lowered
            recursive = recursive or any(
                a == "/s" or a.startswith("-rec") or _RECURSIVE_SHORT_FLAG.match(a) for a in lowered
            )
            if recursive:
                named = _flag_value(args, ("-path", "-literalpath"))
                candidates = [named] if named else _positionals(args, windows=True)
                for candidate in candidates:
                    path = _normal_path(candidate)
                    if _is_absolute(path) and path not in roots:
                        roots.append(path)
            break
    return roots


def command_paths(command: str) -> list[str]:
    """The absolute paths *command* names (written, read or listed), normalised."""
    found: list[str] = []
    for tokens in _statements(command or ""):
        for token in tokens:
            raw = re.sub(r"^\d?>>?", "", token)
            for candidate in (raw, raw.split("=", 1)[-1]):
                path = _normal_path(candidate)
                if _is_absolute(path) and path not in found:
                    found.append(path)
    return found


def overlapping_cleanup_roots(cleanup: str, command: str) -> list[str]:
    """The folders *cleanup* removes recursively that are, or contain, a path
    *command* names: run side by side, the cleanup deletes the command's files."""
    used = command_paths(command)
    return [
        root
        for root in recursive_cleanup_roots(cleanup)
        if any(path == root or path.startswith(root + "\\") for path in used)
    ]


def _answers_cleanup_check(payload: dict[str, Any]) -> bool:
    """Whether an embedded payload holds every field the cleanup check reads.

    With a cleanup command the answer is known without the prerequisites and
    the arguments; without one, a missing field is not an empty one (#7077).
    """
    if "command_content" not in payload or "payload_cleanup_command" not in payload:
        return False
    if str(payload["payload_cleanup_command"] or "").strip():
        return True
    return "payload_prerequisites" in payload and "payload_arguments" in payload


async def read_contract_payload(
    get_json: Callable[[str, str], Awaitable[tuple[Any, str | None]]],
    contract_id: str,
    contract: Any = None,
    *,
    full_record: bool = False,
) -> tuple[dict[str, Any] | None, str | None]:
    """The payload behind an injector contract, read for its command and cleanup.

    *get_json(path, action)* answers ``(decoded JSON, error)``; *contract* is a
    record already read (an inject row's embedded contract), else it is read;
    *full_record* says it is the whole ``GET /api/injector_contracts/{id}``
    answer, so a record without a payload is a native contract, never re-read.
    Returns ``({}, None)`` for a native contract, ``(None, error)`` when it
    cannot be read. A contract whose embedded payload lacks a field the cleanup
    check reads (:func:`_answers_cleanup_check`) is completed from
    ``GET /api/payloads/{id}``. When that read fails, a change the embedded
    record already shows is still reported; otherwise the check is not run.
    """
    if not isinstance(contract, dict) or (not full_record and "injector_contract_payload" not in contract):
        contract, err = await get_json(f"/api/injector_contracts/{contract_id}", "read injector contract payload")
        if err or not isinstance(contract, dict):
            return None, err or "no injector contract answered"
    payload = contract.get("injector_contract_payload")
    if not isinstance(payload, dict):
        return {}, None
    if not payload.get("payload_id") or _answers_cleanup_check(payload):
        return payload, None
    full, err = await get_json(f"/api/payloads/{payload['payload_id']}", "read payload cleanup")
    if err or not isinstance(full, dict):
        if "payload_cleanup_command" in payload and destructive_without_cleanup(payload):
            return payload, None
        return None, err or "no payload answered"
    return full, None


def _without_providing_filter(filter_group: dict | None) -> dict | None:
    """Drop producing-filter clauses; return None if no filters remain.

    Used for the second (fork-candidate) search: same text/other filters,
    no ``injector_contract_providing`` clause.
    """
    if not isinstance(filter_group, dict):
        return None
    kept = [
        clause
        for clause in (filter_group.get("filters") or [])
        if not (isinstance(clause, dict) and clause.get("key") == PROVIDING_FILTER_KEY)
    ]
    if not kept:
        return None
    stripped = dict(filter_group)
    stripped["filters"] = kept
    return stripped


def _merge_fork_candidates(producing: list[dict], unfiltered: list[dict]) -> list[dict]:
    """Keep producing-filter hits first, then payload-based extras.

    Appends unfiltered items whose id (``injector_contract_id`` or
    ``action_id``) is not yet seen AND that are payload-based. Native
    injectors are not appended - they cannot be forked.
    """
    seen: set[str] = set()
    merged: list[dict] = []
    for item in producing:
        if not isinstance(item, dict):
            continue
        item_id = str(item.get("injector_contract_id") or item.get("action_id") or "")
        if item_id:
            seen.add(item_id)
        merged.append(item)
    for item in unfiltered:
        if not isinstance(item, dict):
            continue
        item_id = str(item.get("injector_contract_id") or item.get("action_id") or "")
        if item_id and item_id in seen:
            continue
        if not _is_payload_based_contract(item):
            continue
        if item_id:
            seen.add(item_id)
        merged.append(item)
    return merged


_KIND_PAYLOAD = "  Kind: payload-based (duplicable)"
_KIND_NATIVE = "  Kind: native injector (reuse, not duplicable)"
_PRODUCES_NONE_FORK = (
    "  Produces findings: none - FORK CANDIDATE. Duplicate this payload-based "
    "action and add REGEX parsers on the copy (output_parser_type=REGEX; "
    "finding type in contract_output_element_type). Do not skip it; do not "
    "invent a weaker original."
)
_PRODUCES_NONE_NATIVE = (
    "  Produces findings: none - native injector (not payload-based). Reuse "
    "this contract id as-is; it cannot be duplicated."
)

#: Output-element KEYS that name a real finding primitive. Pairing one of these
#: with a ``text`` / ``action_output`` type is the classic dead-branch bug: the
#: chaining engine decomposes ``text`` to the ``text`` primitive ONLY (and
#: ``action_output`` to ``action_output`` only), so a downstream trigger that
#: filters on e.g. ``username`` NEVER matches a ``text`` finding no matter what
#: its key is called - the whole branch silently never fires. We map the key ->
#: the typed output that actually carries that primitive so the error names the
#: fix. (Mirrors the ``ChainingTypeRegistry`` decomposition in openaev-model.)
_PRIMITIVE_KEYS_NEEDING_TYPED_OUTPUT = {
    "username": "username (or credentials)",
    "user": "username (or credentials)",
    "password": "credentials",
    "pass": "credentials",
    "pwd": "credentials",
    "credential": "credentials",
    "credentials": "credentials",
    "creds": "credentials",
    "hash": "credentials",
    "ntlm": "credentials",
    "port": "port (or portscan)",
    "ports": "portscan",
    "host": "computer (or portscan)",
    "hostname": "computer",
    "computer": "computer",
    "computername": "computer",
    "cve": "cve",
    "ipv4": "ipv4",
    "ipv6": "ipv6",
    "sid": "sid",
    "share": "share",
    "share_name": "share",
    "kerberoastable_account": "kerberoastable_account",
    "asreproastable_account": "asreproastable_account",
}


def _derive_element_labels(etype: str, index: int) -> tuple[str, str]:
    """Derive a human name + unique key for an output element from its type.

    The finding SEMANTICS live entirely in ``contract_output_element_type`` +
    ``contract_output_element_is_finding`` (that is what the chaining engine keys
    on); ``contract_output_element_name`` / ``contract_output_element_key`` are
    @NotBlank labels with no chaining meaning. The model kept omitting them,
    which turned every hand-built nested parser into an opaque finalize 400, so
    they are derived here instead of demanded from the caller.
    """
    base = (etype or "finding").replace("_", " ").strip() or "finding"
    name = base[:1].upper() + base[1:]
    key = etype if index == 0 else f"{etype}_{index + 1}"
    return name, key


def _fmt_group_index(value: object) -> str:
    """Coerce a capture-group index into OpenAEV's ``$n$`` index_values form.

    ``RegexGroup.indexValues`` (@NotBlank) is a ``$``-delimited list of capture
    group indexes (``$1$`` for group 1, ``$1$2$`` for groups 1 and 2). Accept a
    bare int (``1``), a bare numeric string (``"1"``), or an already-formatted
    ``"$1$"`` so the model can pass the natural ``{"username": 1}`` map.
    """
    # A bool is an int subclass but is never a valid capture-group index: True
    # would map to group 1 and False to the invalid group 0 ("$0$" - capture
    # groups are 1-indexed). Treat either as "unspecified" and fall back to the
    # group-1 default so a stray boolean can never emit an invalid index_values.
    if isinstance(value, bool):
        return "$1$"
    if isinstance(value, int):
        return f"${value}$"
    text = str(value or "").strip()
    if not text:
        return "$1$"
    if text.startswith("$") and text.endswith("$"):
        return text
    if text.isdigit():
        return f"${text}$"
    return text


#: Finding types OpenAEV extracts as ONE primitive value (its output processors
#: of technical type Text or Number): every regex group of the element is
#: concatenated into the value, so the group's field name is a label only.
_PRIMITIVE_OUTPUT_TYPES = frozenset({"text", "number", "port", "ipv4", "ipv6", "action_output"})

#: Object finding types whose OpenAEV processor validates a match on ONE field:
#: a rule with no group can default that field to the whole capture.
_SINGLE_FIELD_OUTPUT_TYPES = {
    "username": "username",
    "admin_username": "username",
    "asreproastable_account": "username",
    "kerberoastable_account": "username",
    "sid": "sid",
    "computer": "computer_name",
    "file": "file_name",
    "group": "group_name",
    "delegation": "account",
    "account_with_password_not_required": "account",
}

#: Object finding types whose OpenAEV processor needs SEVERAL fields to accept a
#: match: no default is possible, the caller must map each field to a group.
_MULTI_FIELD_OUTPUT_TYPES = {
    "credentials": ('{"username": 1, "password": 2}', "username plus password or hash"),
    "cve": ('{"id": 1, "host": 2, "severity": 3}', "id, host and severity"),
    "portscan": ('{"host": 1, "port": 2, "service": 3}', "host, port and service"),
    "password_policy": ('{"key": 1, "value": 2}', "key and value"),
    "share": ('{"share_name": 1, "permissions": 2}', "share_name and permissions"),
    "vulnerability": ('{"name": 1, "status": 2}', "name and status"),
    "asset": (
        '{"name": 1, "type": 2, "external_reference": 3}',
        "name, type and external_reference",
    ),
}


def _default_regex_groups(element: dict[str, Any], canonical: str, *, refuse_multi_field: bool = True) -> str | None:
    """Give a finding element without regex groups the group OpenAEV needs.

    OpenAEV (StructuredOutputUtils.buildStructuredJsonNode / extractValues)
    keeps a regex match ONLY through the element's regex groups: with an empty
    set every match is dropped and the inject records no finding, whatever the
    output. So an ``is_finding`` element with no group is completed here: a
    primitive type, or an object type validated on one field, gets one group
    ``$1$`` (the rule is wrapped in one capturing group when it has none); an
    object type that needs several fields is refused with the fields to map
    when ``refuse_multi_field`` (a caller-authored ``findings`` entry); the
    normalizer passes False, since a fork or an update carries the source
    action's stored parsers, which this tool did not author. Returns an error
    string, else ``None`` (the element is changed in place).
    """
    if element.get("contract_output_element_is_finding") is False:
        return None
    groups = element.get("contract_output_element_regex_groups")
    if isinstance(groups, list) and groups:
        return None
    if canonical in _PRIMITIVE_OUTPUT_TYPES:
        field = str(element.get("contract_output_element_key") or "").strip() or "value"
    elif canonical in _SINGLE_FIELD_OUTPUT_TYPES:
        field = _SINGLE_FIELD_OUTPUT_TYPES[canonical]
    elif canonical in _MULTI_FIELD_OUTPUT_TYPES:
        if not refuse_multi_field:
            return None
        example, needed = _MULTI_FIELD_OUTPUT_TYPES[canonical]
        return (
            f"output parser element typed '{canonical}' has no regex group: "
            "OpenAEV keeps a match only through its groups, and a "
            f"'{canonical}' finding needs {needed}. Map each field to its "
            f"capture group with 'fields', e.g. \"fields\": {example}."
        )
    else:
        return None
    rule = element.get("contract_output_element_rule")
    if not isinstance(rule, str) or not rule.strip():
        return None
    try:
        has_group = re.compile(rule).groups > 0
    except re.error:
        return None
    if not has_group:
        wrapped = f"({rule})"
        if len(wrapped) > 100:
            return (
                f"output parser element typed '{canonical}' has no capture "
                "group, and wrapping its rule in one would pass OpenAEV's "
                "100-character limit. Put the value you want in parentheses "
                "in a shorter rule, e.g. RESULT=(\\w+)."
            )
        element["contract_output_element_rule"] = wrapped
    element["contract_output_element_regex_groups"] = [{"regex_group_field": field, "regex_group_index_values": "$1$"}]
    return None


#: The fields OpenAEV's processor of each multi-field finding type reads, and
#: the ones its ``validate`` requires (each tuple: at least one of its fields).
#: StructuredOutputUtils.buildStructuredJsonNode fills a field only from the
#: regex groups whose ``regex_group_field`` equals its key, so a group named
#: anything else fills nothing and the match is dropped (#3078).
_OBJECT_FINDING_FIELDS: dict[str, tuple[frozenset[str], tuple[tuple[str, ...], ...]]] = {
    "cve": (frozenset({"asset_id", "id", "host", "severity"}), (("id",), ("host",), ("severity",))),
    "credentials": (
        frozenset({"asset_id", "username", "password", "hash", "host"}),
        (("username",), ("password", "hash")),
    ),
    "portscan": (frozenset({"asset_id", "host", "port", "service"}), (("host",), ("port",), ("service",))),
    "vulnerability": (
        frozenset({"asset_id", "name", "status", "details", "host"}),
        (("name",), ("status",)),
    ),
    "share": (frozenset({"asset_id", "share_name", "permissions", "host"}), (("share_name",), ("permissions",))),
    "password_policy": (frozenset({"asset_id", "key", "value", "host"}), (("key",), ("value",))),
}


def _check_object_group_fields(element: dict[str, Any], canonical: str) -> str | None:
    """Refuse a finding element whose groups never fill what OpenAEV validates.

    A group field is matched case-insensitively and rewritten to OpenAEV's key;
    a field the type does not know, or a required field no group fills, is
    refused with the fields to map: OpenAEV would drop every match, record no
    finding and, for ``cve``, score the vulnerability expectation "Not
    vulnerable" on a vulnerable host (#3078). An element without any group, or
    not a finding, is left to the caller. Returns an error string, else ``None``.
    """
    spec = _OBJECT_FINDING_FIELDS.get(canonical)
    if spec is None or element.get("contract_output_element_is_finding") is False:
        return None
    groups = element.get("contract_output_element_regex_groups")
    if not isinstance(groups, list) or not groups:
        return None
    known, required = spec
    example, needed = _MULTI_FIELD_OUTPUT_TYPES[canonical]
    filled: set[str] = set()
    for grp in groups:
        if not isinstance(grp, dict):
            continue
        raw = str(grp.get("regex_group_field") or "").strip()
        field = raw.lower()
        if field not in known:
            return (
                f"output parser element typed '{canonical}' maps a regex group to "
                f"the field '{raw}', which OpenAEV's '{canonical}' finding does not "
                f"have: the match would be dropped and no finding recorded. Name "
                f"each group after a field ({', '.join(sorted(known))}); it needs "
                f'{needed}, e.g. "fields": {example}.'
            )
        grp["regex_group_field"] = field
        filled.add(field)
    missing = [" or ".join(choice) for choice in required if not filled.intersection(choice)]
    if missing:
        return (
            f"output parser element typed '{canonical}' fills no group for "
            f"{', '.join(missing)}: OpenAEV drops a '{canonical}' match without "
            f"{needed}, so no finding would be recorded. Capture each one in the "
            f'rule and map it, e.g. "fields": {example}.'
        )
    return None


def _lift_flat_parser_element(parser: dict) -> dict | None:
    """Lift a legacy FLAT parser into one nested element, else ``None``.

    The tool used to tell the model to put ``output_parser_regex`` and
    ``contract_output_element_type`` at the PARSER level. The normalizer only
    reads the nested ``output_parser_contract_output_elements[]`` list, so that
    flat shape was silently dropped (the parser stored an action with NO
    outputs) or shipped without a ``mode`` (finalize 400). Rather than keep
    failing, synthesise the nested element the model plainly meant: rule + type
    are lifted, capture groups are lifted from a flat ``fields`` map or a
    parser-level ``regex_groups`` list, and ``isFinding`` is forced true.
    ``name`` / ``key`` are derived downstream. Returns ``None`` when there is not
    even a rule + type to build from, so the caller can reject with guidance.
    """
    rule = parser.get("output_parser_regex") or parser.get("contract_output_element_rule")
    etype = parser.get("contract_output_element_type")
    if not (isinstance(rule, str) and rule.strip()):
        return None
    if not (isinstance(etype, str) and etype.strip()):
        return None
    element: dict = {
        "contract_output_element_type": etype.strip(),
        "contract_output_element_rule": rule.strip(),
        "contract_output_element_is_finding": True,
    }
    groups: list[dict] = []
    raw_fields = parser.get("fields")
    if isinstance(raw_fields, dict):
        for gfield, gindex in raw_fields.items():
            if str(gfield).strip():
                groups.append(
                    {
                        "regex_group_field": str(gfield).strip(),
                        "regex_group_index_values": _fmt_group_index(gindex),
                    }
                )
    raw_groups = parser.get("contract_output_element_regex_groups") or parser.get("regex_groups")
    if isinstance(raw_groups, list):
        for grp in raw_groups:
            if isinstance(grp, dict) and str(grp.get("regex_group_field") or "").strip():
                groups.append(
                    {
                        "regex_group_field": str(grp["regex_group_field"]).strip(),
                        "regex_group_index_values": _fmt_group_index(
                            grp.get("regex_group_index_values") or grp.get("index") or 1
                        ),
                    }
                )
    if groups:
        element["contract_output_element_regex_groups"] = groups
    return element


def _normalize_output_parsers(body: dict) -> str | None:
    """Normalize/validate the nested output-parser enums in ``body`` in place.

    Handles both the payload key (``payload_output_parsers``) and the
    threat-arsenal key (``action_output_parsers``). Corrects known spelling
    aliases (e.g. ``STD_OUT`` -> ``STDOUT``) and returns an error string naming
    the allowed values for any token that still cannot be resolved, so the
    caller can surface it to the model instead of shipping a bad request.
    Returns ``None`` when everything is valid.
    """
    for parsers_key in ("payload_output_parsers", "action_output_parsers"):
        parsers = body.get(parsers_key)
        if not isinstance(parsers, list):
            continue
        for parser in parsers:
            if not isinstance(parser, dict):
                continue
            ptype = parser.get("output_parser_type")
            if not isinstance(ptype, str) or not ptype.strip():
                parser["output_parser_type"] = "REGEX"
            else:
                stripped = ptype.strip()
                if stripped.upper() in PARSER_TYPES:
                    parser["output_parser_type"] = "REGEX"
                else:
                    return (
                        "output_parser_type must be REGEX (OpenAEV ParserType "
                        "has only that value). The finding type belongs in "
                        "contract_output_element_type (e.g. credentials, "
                        "username, cve), not in output_parser_type. Do not "
                        f"send this to OpenAEV (got '{ptype}')."
                    )
            # A parser with no nested element is the classic "no outputs" bug:
            # the model put the finding on the PARSER (flat output_parser_regex +
            # contract_output_element_type) and the normalizer used to silently
            # drop it. Lift that flat shape into a real nested element; if there
            # is not even a rule + type to build one, REJECT with the required
            # shape (and point at the easy `findings` param) instead of storing
            # an element-less parser that produces nothing.
            elements = parser.get("output_parser_contract_output_elements")
            if not isinstance(elements, list) or not elements:
                lifted = _lift_flat_parser_element(parser)
                if lifted is None:
                    return (
                        "output parser has no finding element: it carries neither "
                        "a nested output_parser_contract_output_elements[] entry "
                        "nor the flat output_parser_regex + "
                        "contract_output_element_type to build one, so it would "
                        "store an action with NO findings. Use the 'findings' "
                        "param instead - it builds the nested DTO for you: "
                        'findings=[{"type": "credentials", "regex": '
                        '"([^:]+):(.+)", "fields": {"username": 1, "password": '
                        "2}}]. Allowed finding types: "
                        f"{', '.join(CONTRACT_OUTPUT_TYPES)}."
                    )
                elements = [lifted]
                parser["output_parser_contract_output_elements"] = elements
                # The flat regex has been consumed into the element; drop it so
                # the parser body OpenAEV sees is clean (it ignores unknown keys,
                # but leaving a stale flat regex is confusing in logs).
                parser.pop("output_parser_regex", None)
            # Mode is @NotNull on OutputParserInput; a missing one is a guaranteed
            # finalize 400. Canonicalize a supplied mode; default a missing one to
            # STDOUT (by far the common case - a command emits its findings to
            # stdout) so the write is always well-formed.
            mode = parser.get("output_parser_mode")
            if isinstance(mode, str) and mode.strip():
                canonical = _PARSER_MODE_ALIASES.get(mode.strip().upper())
                if canonical is None:
                    return f"output_parser_mode must be one of: {', '.join(PARSER_MODES)} (got '{mode}')."
                parser["output_parser_mode"] = canonical
            else:
                parser["output_parser_mode"] = "STDOUT"
            for elem_index, element in enumerate(elements):
                if not isinstance(element, dict):
                    return (
                        "each output_parser_contract_output_elements entry must be "
                        "an object with contract_output_element_type + "
                        "contract_output_element_rule. Prefer the 'findings' param."
                    )
                # Type first: name/key are DERIVED from it, and it is what the
                # chaining engine keys on. OpenAEV binds each element to
                # ContractOutputElementInput (type @NotNull, rule/name/key
                # @NotBlank); an LLM that omits one triggers an opaque 400 at
                # finalize which, on a fork, orphans the just-duplicated copy.
                etype = element.get("contract_output_element_type")
                if not isinstance(etype, str) or not etype.strip():
                    return (
                        "output parser element is missing "
                        "'contract_output_element_type' (the finding type it "
                        "produces, e.g. credentials, username, cve, ipv4, port). "
                        "Use the 'findings' param to avoid hand-building this: "
                        f"allowed types are {', '.join(CONTRACT_OUTPUT_TYPES)}."
                    )
                lowered = etype.strip().lower()
                canonical = _CONTRACT_OUTPUT_TYPE_ALIASES.get(lowered, lowered)
                if canonical not in CONTRACT_OUTPUT_TYPES:
                    return (
                        "contract_output_element_type must be one of: "
                        f"{', '.join(CONTRACT_OUTPUT_TYPES)} (got '{etype}')."
                    )
                element["contract_output_element_type"] = canonical
                # isFinding is a PRIMITIVE boolean on the OpenAEV DTO: omit it and
                # it silently persists false, so the element stores but produces no
                # finding (the copy-with-no-findings bug). Default a missing/None
                # flag to true; REJECT any non-boolean (0/1, "true", ...) - such a
                # value would pass straight through to OpenAEV's finalize
                # bean-validation AND slip past _action_findings_count (which
                # requires `is True`), so the fork would verify as finding-less. A
                # real False is preserved: a legitimate non-finding element the
                # dead-branch guard below keys on.
                is_finding = element.get("contract_output_element_is_finding")
                if is_finding is None:
                    element["contract_output_element_is_finding"] = True
                elif not isinstance(is_finding, bool):
                    return (
                        "contract_output_element_is_finding must be a boolean "
                        "(true or false); it defaults to true when omitted. Prefer "
                        "the 'findings' param, which always sets it correctly."
                    )
                # name / key are @NotBlank labels with no chaining meaning; derive
                # them from the type when absent instead of rejecting (the model
                # kept omitting them and 400-ing the finalize).
                dname, dkey = _derive_element_labels(canonical, elem_index)
                if not str(element.get("contract_output_element_name") or "").strip():
                    element["contract_output_element_name"] = dname
                if not str(element.get("contract_output_element_key") or "").strip():
                    element["contract_output_element_key"] = dkey
                # rule (the capture regex) cannot be derived - it is the one field
                # only the caller knows.
                rule = element.get("contract_output_element_rule")
                if not isinstance(rule, str) or not rule.strip():
                    return (
                        "output parser element is missing "
                        "'contract_output_element_rule' (the capture regex that "
                        "extracts the value). Use the 'findings' param - its "
                        "'regex' field maps to this."
                    )
                # Mirror OpenAEV's StringUtils.isValidRegex on the capture regex
                # so a bad pattern fails HERE with an actionable reason instead of
                # as an opaque bean-validation 400 at finalize (which, on a fork,
                # orphaned the just-duplicated copy). OpenAEV rejects, in this
                # order: length > 100, nested quantifiers like ``(a+)+`` (its
                # ReDoS guard), and anything that will not compile.
                if len(rule) > 100:
                    return (
                        "contract_output_element_rule regex is too long "
                        f"({len(rule)} chars); OpenAEV rejects any regex over "
                        "100 characters. Anchor on a short, specific fragment "
                        "around the value you capture instead of matching the "
                        "whole line."
                    )
                if re.search(r"\([^(]*[+*][^)]*\)[+*]", rule):
                    return (
                        "contract_output_element_rule regex contains nested "
                        "quantifiers (e.g. '(a+)+'), which OpenAEV rejects for "
                        "ReDoS-safety. Rewrite it so no '+'/'*' is applied to a "
                        "group that already contains a '+'/'*'."
                    )
                try:
                    re.compile(rule)
                except re.error as exc:
                    return (
                        "contract_output_element_rule is not a valid regex "
                        f"({exc}). Fix the capture pattern so it compiles."
                    )
                # OpenAEV keeps a match only through the regex groups (an empty
                # set drops every match, so the inject records no finding): a
                # missing group is defaulted or refused just below. Any supplied
                # group needs a non-blank field + index_values. Coerce a bare/int
                # index (1) into OpenAEV's $1$ form so the model can pass the
                # natural shape.
                groups = element.get("contract_output_element_regex_groups")
                if isinstance(groups, list):
                    for grp in groups:
                        if not isinstance(grp, dict):
                            continue
                        gfield = grp.get("regex_group_field")
                        if not isinstance(gfield, str) or not gfield.strip():
                            return (
                                "output parser regex group is missing the required "
                                "'regex_group_field' (the finding primitive it "
                                "fills, e.g. username). Use the 'findings' param's "
                                "'fields' map to avoid hand-building groups."
                            )
                        grp["regex_group_field"] = gfield.strip()
                        gidx = grp.get("regex_group_index_values")
                        if gidx is None or (isinstance(gidx, str) and not gidx.strip()):
                            return (
                                "output parser regex group is missing the required "
                                "'regex_group_index_values' (the capture-group "
                                "index, e.g. $1$). Use the 'findings' param's "
                                "'fields' map (e.g. {\"username\": 1})."
                            )
                        grp["regex_group_index_values"] = _fmt_group_index(gidx)
                group_err = _default_regex_groups(
                    element, canonical, refuse_multi_field=False
                ) or _check_object_group_fields(element, canonical)
                if group_err:
                    return group_err

                # Dead-branch guard: a finding element typed text/action_output but
                # keyed as a real primitive (username, password, port, ...) never
                # chains, because text -> text primitive only. Catch it here with the
                # fix, rather than shipping a path that silently never fires. We look
                # at the element key/name AND at the regex capture-group field names
                # (contract_output_element_regex_groups[].regex_group_field): a parser
                # typed 'text' whose groups are named 'username'/'password' is just as
                # obviously a credentials finding downgraded to text.
                if canonical in ("text", "action_output") and (
                    element.get("contract_output_element_is_finding") is not False
                ):
                    key = (
                        element.get("contract_output_element_key") or element.get("contract_output_element_name") or ""
                    )
                    candidate_names = [str(key)]
                    groups = element.get("contract_output_element_regex_groups")
                    if isinstance(groups, list):
                        for grp in groups:
                            if isinstance(grp, dict) and grp.get("regex_group_field"):
                                candidate_names.append(str(grp["regex_group_field"]))
                    suggested = None
                    key_norm = ""
                    for candidate in candidate_names:
                        norm = candidate.strip().lower().replace(" ", "_")
                        hit = _PRIMITIVE_KEYS_NEEDING_TYPED_OUTPUT.get(norm)
                        if hit:
                            key_norm = norm
                            suggested = hit
                            break
                    if suggested:
                        where = (
                            f"keyed '{key}'"
                            if str(key).strip().lower().replace(" ", "_") == key_norm
                            else f"whose regex group '{key_norm}'"
                        )
                        return (
                            f"output parser element {where} is typed "
                            f"'{canonical}', which the chaining engine turns into a "
                            f"'{canonical}' finding primitive ONLY - a downstream trigger "
                            f"that filters on '{key_norm}' will never match it, so the "
                            "attack path dead-ends there. Set "
                            f"contract_output_element_type to {suggested} so the finding "
                            f"decomposes into the '{key_norm}' primitive the chain waits "
                            "on. Use 'text' only for values nothing downstream chains on."
                        )
    return None


def _expand_findings(findings: object) -> tuple[list[dict], str]:
    """Expand the first-class flat ``findings`` param into nested output parsers.

    The model repeatedly failed to hand-build OpenAEV's nested
    ``action_output_parsers`` DTO, landing forks with no outputs or a finalize
    400. This turns a dead-simple flat shape -

        [{"type": "credentials", "regex": "([^:]+):(.+)",
          "fields": {"username": 1, "password": 2}, "mode": "STDOUT"}]

    into the exact ``OutputParserInput`` / ``ContractOutputElementInput`` /
    ``RegexGroupInput`` structure OpenAEV expects, ALWAYS stamping
    ``contract_output_element_is_finding=true`` (a primitive boolean that
    silently persists ``false`` when omitted - the copy-with-no-findings bug).
    Findings are grouped into one parser per capture mode. Returns
    ``(parsers, "")`` or ``([], error)`` naming the missing field; the result is
    still run through :func:`_normalize_output_parsers` by the caller, so type /
    regex / mode validation stays in one place.
    """
    if not isinstance(findings, list) or not findings:
        return [], (
            "findings must be a non-empty list of objects, each with a finding "
            "'type' (e.g. credentials, username, cve, ipv4, port) and a 'regex' "
            "capture pattern, 'fields' (a {field: capture-group-index} map, "
            "needed for multi-field types such as credentials or cve; a single "
            "value defaults to group 1) and 'mode' (STDOUT/STDERR/READ_FILE, "
            "default STDOUT)."
        )
    by_mode: dict[str, list[dict]] = {}
    mode_order: list[str] = []
    elem_index = 0
    for idx, finding in enumerate(findings):
        if not isinstance(finding, dict):
            return [], f"findings[{idx}] must be an object with 'type' and 'regex'."
        ftype = finding.get("type") or finding.get("contract_output_element_type")
        regex = finding.get("regex") or finding.get("rule")
        if not isinstance(ftype, str) or not ftype.strip():
            return [], (
                f"findings[{idx}] is missing 'type' - the finding type it "
                "produces (credentials, username, cve, ipv4, port, ...)."
            )
        if not isinstance(regex, str) or not regex.strip():
            return [], (
                f"findings[{idx}] is missing 'regex' - the capture pattern that "
                "extracts the value from the action output."
            )
        mode = str(finding.get("mode") or "STDOUT")
        element: dict = {
            "contract_output_element_type": ftype.strip(),
            "contract_output_element_rule": regex.strip(),
            "contract_output_element_is_finding": True,
        }
        name = finding.get("name")
        key = finding.get("key")
        if isinstance(name, str) and name.strip():
            element["contract_output_element_name"] = name.strip()
        if isinstance(key, str) and key.strip():
            element["contract_output_element_key"] = key.strip()
        # Derive the @NotBlank name/key labels from the type when the caller
        # omits them so the element is always complete - the model kept leaving
        # them out and 400-ing the finalize.
        dname, dkey = _derive_element_labels(ftype.strip(), elem_index)
        element.setdefault("contract_output_element_name", dname)
        element.setdefault("contract_output_element_key", dkey)
        groups: list[dict] = []
        fields = finding.get("fields")
        if isinstance(fields, dict):
            for gfield, gindex in fields.items():
                if not str(gfield).strip():
                    continue
                groups.append(
                    {
                        "regex_group_field": str(gfield).strip(),
                        "regex_group_index_values": _fmt_group_index(gindex),
                    }
                )
        elif isinstance(fields, list):
            for grp in fields:
                if isinstance(grp, dict) and str(grp.get("regex_group_field") or "").strip():
                    groups.append(
                        {
                            "regex_group_field": str(grp["regex_group_field"]).strip(),
                            "regex_group_index_values": _fmt_group_index(
                                grp.get("regex_group_index_values") or grp.get("index") or 1
                            ),
                        }
                    )
        if groups:
            element["contract_output_element_regex_groups"] = groups
        lowered = ftype.strip().lower()
        canonical = _CONTRACT_OUTPUT_TYPE_ALIASES.get(lowered, lowered)
        group_err = _default_regex_groups(element, canonical) or _check_object_group_fields(element, canonical)
        if group_err:
            return [], f"findings[{idx}]: {group_err}"
        if mode not in by_mode:
            by_mode[mode] = []
            mode_order.append(mode)
        by_mode[mode].append(element)
        elem_index += 1
    parsers = [
        {
            "output_parser_type": "REGEX",
            "output_parser_mode": mode,
            "output_parser_contract_output_elements": by_mode[mode],
        }
        for mode in mode_order
    ]
    return parsers, ""


# ---------------------------------------------------------------------------
# Reporting module enums (OpenAEV v3 ``/api/reportings``)
#
# Mirrors ``openaev-model`` ``ReportingContextType`` / ``ReportingFormat`` /
# ``ReportingTimeRange`` / ``ReportingModuleType`` / ``ReportingSchedulePeriod``.
# The legacy ``/api/reports`` surface (``report_*`` fields) was DELETED in v3;
# this module replaces it.
# ---------------------------------------------------------------------------

REPORTING_CONTEXT_TYPES = [
    "PLATFORM",
    "SIMULATION",
    "SCENARIO",
    "ATOMIC_TESTING",
    "ENDPOINT",
    "ASSET_GROUP",
    "PLAYER",
    "TEAM",
]

REPORTING_FORMATS = ["PDF", "HTML"]

REPORTING_TIME_RANGES = [
    "LAST_7_DAYS",
    "LAST_30_DAYS",
    "LAST_90_DAYS",
    "LAST_180_DAYS",
    "LAST_365_DAYS",
    "ALL_TIME",
]

REPORTING_MODULE_TYPES = [
    "COVER",
    "EXECUTIVE_SUMMARY",
    "SUBJECT_DETAILS",
    "MITRE_COVERAGE",
    "RESULTS_BREAKDOWN",
    "SECURITY_DOMAINS",
    "SCORE_TRENDS",
    "FAILED_EXPECTATIONS",
    "FINDINGS",
    "ATTACK_PATHS",
    "CUSTOM_MARKDOWN",
]

REPORTING_SCHEDULE_PERIODS = ["HOUR", "DAY", "WEEK", "MONTH"]

REPORTING_GENERATION_STATUSES = ["PENDING", "RUNNING", "SUCCESS", "ERROR"]

# ---------------------------------------------------------------------------
# Expectations
#
# An inject is the attack; an EXPECTATION is the verdict on the defense.
# ``inject_status`` says whether the attack ran, ``inject_expectation_*`` says
# whether the security control worked. They are computed by disjoint code paths
# and can disagree in every combination - a fully EXECUTED simulation whose
# detection expectations all FAILED is a security failure, not a success.
#
# Mirrors ``BaseInjectExpectation.EXPECTATION_TYPE`` / ``EXPECTATION_STATUS``
# (openaev-model) and ``ExpectationType`` (openaev-api), which is where the
# per-type labels below come from.
# ---------------------------------------------------------------------------

#: The six stored expectation types (the discriminator on ``injects_expectations``).
EXPECTATION_TYPES = [
    "PREVENTION",
    "DETECTION",
    "VULNERABILITY",
    "MANUAL",
    "ARTICLE",
    "CHALLENGE",
]

#: The technical expectation types that can be scoped to specific security
#: platform types (``SecurityPlatform.SECURITY_PLATFORM_TYPE``). MANUAL /
#: ARTICLE / CHALLENGE are fulfilled by people, not products, so they never
#: carry a platform scope.
TECHNICAL_EXPECTATION_TYPES = ["PREVENTION", "DETECTION", "VULNERABILITY"]

#: The expectation types a payload (threat arsenal action) accepts. OpenAEV's
#: ``PayloadService`` maps only DETECTION, PREVENTION, LOGGING and VULNERABILITY
#: and answers 400 "Unsupported expectation type" for anything else; LOGGING is
#: behind the ``LOGGING_EXPECTATION`` preview flag, so it is not offered. Human
#: expectations (MANUAL / ARTICLE / CHALLENGE) belong to the manual, email and
#: challenge inject contracts, never to a payload.
PAYLOAD_EXPECTATION_TYPES = ["PREVENTION", "DETECTION", "VULNERABILITY"]

#: The ``expectation_type`` values an inject's ``inject_content.expectations``
#: may carry: the stored types plus LOGGING, OpenAEV's newer payload type.
INJECT_CONTENT_EXPECTATION_TYPES = [*EXPECTATION_TYPES, "LOGGING"]

#: One well-formed item of ``inject_content.expectations``, quoted in refusals.
_EXPECTATION_EXAMPLE = (
    '{"expectation_type": "VULNERABILITY", "expectation_name": "Not vulnerable", '
    '"expectation_description": "", "expectation_score": 100, '
    '"expectation_expectation_group": false, '
    '"expectation_expected_security_platform_types": []}'
)


def inject_content_expectations_refusal(content: Any) -> str | None:
    """Refuse an ``inject_content`` whose ``expectations`` OpenAEV cannot read.

    OpenAEV stores ``inject_content`` as free JSON at create and update, and
    deserialises ``expectations`` into ``Expectation`` objects only when the
    inject executes: a list of type names such as ``["VULNERABILITY"]`` is
    accepted, then the execution fails (#4782). This check runs before any
    call. Absent ``expectations`` (the create tools write the contract's
    predefined ones, #6665) and a
    content that is not a JSON object pass. Returns the refusal, or None.
    """
    if not isinstance(content, dict) or "expectations" not in content:
        return None
    expectations = content["expectations"]
    head = (
        "Nothing was sent to OpenAEV: content.expectations must be an array of "
        "objects, each with expectation_type, expectation_name, expectation_score "
        "(and optionally expectation_description, expectation_expectation_group, "
        "expectation_expected_security_platform_types), never type names."
    )
    tail = (
        f" Allowed expectation_type values: {', '.join(INJECT_CONTENT_EXPECTATION_TYPES)}."
        f" Example item: {_EXPECTATION_EXAMPLE}. Leave expectations out to keep the"
        " contract's predefined ones."
    )
    if not isinstance(expectations, list):
        return f"{head} Got {type(expectations).__name__}.{tail}"
    for index, item in enumerate(expectations):
        if not isinstance(item, dict):
            return f"{head} Item {index} is {json.dumps(item)}.{tail}"
        expectation_type = item.get("expectation_type")
        if expectation_type not in INJECT_CONTENT_EXPECTATION_TYPES:
            return f"{head} Item {index} has expectation_type {json.dumps(expectation_type)}.{tail}"
    return None


#: ``SecurityPlatform.SECURITY_PLATFORM_TYPE`` - the product families an
#: expectation can be scoped to. Empty scope for a given expectation means
#: "any security platform" (the legacy default).
SECURITY_PLATFORM_TYPES = [
    "EDR",
    "XDR",
    "SIEM",
    "SOAR",
    "NDR",
    "ISPM",
    "LLM_FIREWALL",
    "AI_GATEWAY",
    "VULNERABILITY_SCANNER",
]

#: The four REPORTING families results aggregate into. MANUAL / ARTICLE /
#: CHALLENGE all collapse into HUMAN_RESPONSE, so a results payload never
#: contains those three names.
EXPECTATION_RESULT_TYPES = [
    "PREVENTION",
    "DETECTION",
    "VULNERABILITY",
    "HUMAN_RESPONSE",
]

#: ``EXPECTATION_STATUS``. PARTIAL never appears on an individual expectation
#: row (``computeStatus`` can only return UNKNOWN / PENDING / SUCCESS / FAILED);
#: it exists only in aggregates.
EXPECTATION_STATUSES = ["SUCCESS", "PARTIAL", "PENDING", "FAILED", "UNKNOWN"]

#: (result type -> status -> the wording OpenAEV's own UI uses). Reusing the
#: platform's vocabulary keeps agent answers consistent with what the user sees
#: on screen, and makes VULNERABILITY's inverted polarity impossible to miss.
_EXPECTATION_LABELS: dict[str, dict[str, str]] = {
    "PREVENTION": {
        "SUCCESS": "Prevented",
        "FAILED": "Not Prevented",
        "PARTIAL": "Partially Prevented",
        "PENDING": "Pending",
        "UNKNOWN": "Unknown",
    },
    "DETECTION": {
        "SUCCESS": "Detected",
        "FAILED": "Not Detected",
        "PARTIAL": "Partially Detected",
        "PENDING": "Pending",
        "UNKNOWN": "Unknown",
    },
    "VULNERABILITY": {
        "SUCCESS": "Not vulnerable",
        "FAILED": "Vulnerable",
        "PARTIAL": "Partially vulnerable",
        "PENDING": "Pending",
        "UNKNOWN": "Unknown",
    },
    "HUMAN_RESPONSE": {
        "SUCCESS": "Successful",
        "FAILED": "Failed",
        "PARTIAL": "Partial",
        "PENDING": "Pending",
        "UNKNOWN": "Unknown",
    },
}

#: What SUCCESS actually proves, per family. Emitted alongside results so the
#: agent cannot flatten "detected" into "blocked", or read a vulnerability
#: SUCCESS as "the scanner found something".
_EXPECTATION_MEANING: dict[str, str] = {
    "PREVENTION": ("SUCCESS means the attack was BLOCKED by a security control; FAILED means it was allowed to run"),
    "DETECTION": (
        "SUCCESS means the attack was SEEN (an alert was raised) - it still executed; FAILED means it ran unnoticed"
    ),
    "VULNERABILITY": (
        "INVERTED polarity: SUCCESS means the target is NOT vulnerable, FAILED "
        "means a scanner PROVED it vulnerable (the finding you care about)"
    ),
    "HUMAN_RESPONSE": (
        "SUCCESS means a human (or team) reacted as the playbook expects; it is "
        "validated manually, not by a security product"
    ),
}

#: The literal result text the expiration manager writes on a per-source row
#: that nobody ever answered.
EXPECTATION_EXPIRED_RESULT = "Expired"


def expectation_result_type(expectation_type: str) -> str:
    """Map a stored expectation type onto its reporting family."""
    value = (expectation_type or "").strip().upper()
    if value in ("MANUAL", "ARTICLE", "CHALLENGE"):
        return "HUMAN_RESPONSE"
    return value


def expectation_label(expectation_type: str, status: str) -> str:
    """Human label for a (type, status) pair, e.g. DETECTION+FAILED -> 'Not Detected'."""
    family = expectation_result_type(expectation_type)
    status_key = (status or "").strip().upper()
    return _EXPECTATION_LABELS.get(family, {}).get(status_key, status_key or "Unknown")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


#: The proactive-refresh machinery for the short-lived cross-platform JWT lives
#: in ``app.integrations.http`` (:class:`RefreshableHeaders`,
#: :func:`ensure_fresh_token`, :func:`bearer_seconds_remaining`) so the OpenCTI
#: provider gets the same behaviour from the same code. It is imported under the
#: historical underscore names above and re-exported below.


class OpenAEVHeaders(_RefreshableHeaders):
    """Request headers that also carry the tool set's tenant resolver.

    Set once in ``build_tools``; ``None`` (a bare collector) means unscoped.
    """

    tenant_scope: PlatformCapabilities | None = None
    #: The caller's read rights (``read_scope.ReadScope``), read by the count and list reads.
    read_scope: Any = None


def _headers(api_token: str, refresh_fn: RefreshFn | None = None) -> OpenAEVHeaders:
    return OpenAEVHeaders(
        {
            "Authorization": f"Bearer {api_token}",
            "Content-Type": "application/json",
        },
        refresh_fn=refresh_fn,
    )


def _search_body(
    page: int = 0,
    size: int = 20,
    filter_group: dict | None = None,
    text_search: str = "",
    sorts: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"page": page, "size": size}
    if filter_group:
        body["filterGroup"] = _normalize_filter_group(filter_group)
    if text_search:
        body["textSearch"] = text_search
    if sorts:
        body["sorts"] = sorts
    return body


_SORT_PROPERTY = re.compile(r"[a-z][a-z0-9_]*")


# Tie-break chains of keys OpenAEV marks ``@Queryable(sortable = true)``: its
# ``SortUtilsJpa.toSortJpa`` answers HTTP 400 "Unknown sort property" on any
# other key, the ids included (``asset_id``, ``asset_group_id`` are filterable
# only), so no unique key can be sent (#5023).
ASSET_SORT_KEYS = ("asset_name", "asset_hostname", "asset_seen_ip", "asset_external_reference")
ASSET_GROUP_SORT_KEYS = ("asset_group_name", "asset_group_description")


def _parse_sort(sort: str, tie_break: tuple[str, ...]) -> tuple[list[dict[str, str]], str]:
    """Read a ``property[:asc|:desc]`` sort into OpenAEV ``sorts`` (``SortField``).

    An empty ``sort`` sorts on the ``tie_break`` keys ascending; any other key is
    followed by them, so successive pages keep one order. Every key is one
    OpenAEV sorts on; an id key is refused before any request, OpenAEV never
    sorts on it. Answers ``(sorts, error)``.
    """
    default_property = tie_break[0]
    raw = (sort or default_property).strip()
    prop, _, direction = raw.partition(":")
    prop, direction = prop.strip().lower(), (direction.strip().lower() or "asc")
    if not _SORT_PROPERTY.fullmatch(prop):
        return [], f"sort '{sort}' is invalid: write a model key such as {default_property} or {default_property}:desc."
    if direction not in ("asc", "desc"):
        return [], f"sort '{sort}' is invalid: the direction is asc or desc."
    if prop == "id" or prop.endswith("_id"):
        return [], f"sort '{sort}' is invalid: OpenAEV does not sort on ids; sort on {', '.join(tie_break)}."
    sorts = [{"property": prop, "direction": direction.upper()}]
    sorts += [{"property": key, "direction": "ASC"} for key in tie_break if key != prop]
    return sorts, ""


def _page_line(page: int, size: int, total: Any, shown: int) -> str:
    """``Page N of M (page=K), showing X-Y of T.`` plus the next page or none left."""
    if not isinstance(total, int):
        more = shown >= size
        head = f"Page {page + 1} (page={page}), showing {page * size + 1}-{page * size + shown}."
        return f"{head} Next: page={page + 1}." if more else f"{head} No more pages."
    pages = max(1, -(-total // size))
    if shown == 0:
        return f"Page {page + 1} (page={page}) is past the last one: {pages} page(s) of {size} hold {total}."
    first = page * size + 1
    head = f"Page {page + 1} of {pages} (page={page}), showing {first}-{first + shown - 1} of {total}."
    return f"{head} Next: page={page + 1}." if page + 1 < pages else f"{head} No more pages."


#: OpenAEV ``Filters.FilterOperator`` / ``Filters.FilterMode`` (openaev-model).
#: As of v3 the platform NO LONGER rejects an unknown operator or mode: both
#: enums gained a tolerant ``@JsonCreator`` that silently coerces anything
#: unrecognised to ``eq`` / ``and`` and only warn-logs server-side. A
#: typo therefore returns the WRONG ROWS with HTTP 200 instead of a 400, so the
#: validation has to happen here, before the request leaves.
FILTER_OPERATORS = [
    "eq",
    "not_eq",
    "contains",
    "not_contains",
    "starts_with",
    "not_starts_with",
    "gt",
    "gte",
    "lt",
    "lte",
    "empty",
    "not_empty",
]

FILTER_MODES = ["and", "or"]

#: Operators whose values are alternatives (``x = A`` or ``x = B``). OpenAEV's
#: ``Filter.mode`` defaults to ``and`` (openaev-model ``Filters.java``), so a
#: filter sent with several values and no mode of its own combines them with
#: AND and matches nothing (``x = A AND x = B``), with a 200 and a total of 0.
#: The OpenAEV UI always sends ``mode: "or"`` on such a filter (xtm-one #3566).
#: The negative operators are left alone: their values are combined with AND.
OR_BY_DEFAULT_OPERATORS = frozenset({"eq", "contains", "starts_with", "ends_with"})


def _normalize_filter_group(filter_group: Any) -> Any:
    """Give every multi-value positive filter the UI's ``mode: "or"``, in place.

    A filter that already carries a ``mode`` keeps it; a single-value filter
    and a negative operator are unchanged. Nested groups
    (``filters[].filterGroup``) are normalised too. Idempotent; returns the
    group it was given.
    """
    if not isinstance(filter_group, dict):
        return filter_group
    for f in filter_group.get("filters") or []:
        if not isinstance(f, dict):
            continue
        nested = f.get("filterGroup")
        if isinstance(nested, dict):
            _normalize_filter_group(nested)
        values = f.get("values")
        operator = str(f.get("operator") or "eq").lower()
        if (
            f.get("mode") is None
            and isinstance(values, list)
            and len(values) > 1
            and operator in OR_BY_DEFAULT_OPERATORS
        ):
            f["mode"] = "or"
    return filter_group


def _validate_filter_group(filter_group: Any) -> str:
    """Validate a caller-supplied ``FilterGroup``. Returns ``""`` when valid.

    Guards against OpenAEV's silent operator/mode coercion: an unknown operator
    would otherwise degrade to ``eq`` and quietly change the meaning of the
    query. Nested groups (``filters[].filterGroup``) are validated recursively.
    A valid group is normalised in place (``_normalize_filter_group``), so every
    caller sends a multi-value filter's values as alternatives (xtm-one #3566).
    """
    if filter_group is None:
        return ""
    if not isinstance(filter_group, dict):
        return "filterGroup must be a JSON object with 'mode' and 'filters'."
    mode = filter_group.get("mode")
    if mode is not None and str(mode).lower() not in FILTER_MODES:
        return (
            f"Unknown filter mode '{mode}'. OpenAEV silently treats an "
            f"unrecognised mode as 'and', which would change the meaning of the "
            f"query. Use one of: {', '.join(FILTER_MODES)}."
        )
    filters = filter_group.get("filters")
    if filters is None:
        return ""
    if not isinstance(filters, list):
        return "filterGroup.filters must be a list of filter objects."
    for idx, f in enumerate(filters):
        if not isinstance(f, dict):
            return f"filterGroup.filters[{idx}] must be a JSON object."
        operator = f.get("operator")
        if operator is not None and str(operator).lower() not in FILTER_OPERATORS:
            return (
                f"Unknown filter operator '{operator}' at filters[{idx}]. "
                f"OpenAEV silently treats an unrecognised operator as 'eq', so "
                f"the query would return the wrong rows with a 200. Use one of: "
                f"{', '.join(FILTER_OPERATORS)}."
            )
        filter_mode = f.get("mode")
        if filter_mode is not None and str(filter_mode).lower() not in FILTER_MODES:
            return (
                f"Unknown filter mode '{filter_mode}' at filters[{idx}]. OpenAEV "
                f"silently treats an unrecognised mode as 'and', which matches "
                f"nothing on several values. Use one of: {', '.join(FILTER_MODES)}."
            )
        if not f.get("key"):
            return (
                f"filterGroup.filters[{idx}] is missing 'key'. Filter keys are "
                "the entity's own attribute names (e.g. asset_name, "
                "exercise_status, finding_type) - take them from a search result "
                "or from the entity's filterable-attribute list rather than "
                "guessing."
            )
        nested = f.get("filterGroup")
        if nested is not None:
            nested_err = _validate_filter_group(nested)
            if nested_err:
                return nested_err
    _normalize_filter_group(filter_group)
    return ""


def _contains_filter(key: str, value: str) -> dict:
    return {
        "mode": "or",
        "filters": [{"key": key, "operator": "contains", "values": [value]}],
    }


def _multi_contains_filter(keys: list[str], value: str) -> dict:
    return {
        "mode": "or",
        "filters": [{"key": k, "operator": "contains", "values": [value]} for k in keys],
    }


def _require_response(resp: httpx.Response | None) -> httpx.Response:
    """Return a non-null response or raise on an unexpected integration state."""
    if resp is None:
        raise RuntimeError("OpenAEV request unexpectedly returned no response after a successful safe_request call.")
    return resp


def _tenant_path(path: str, tenant_id: str) -> str:
    """Rewrite ``/api/<rest>`` to ``/api/tenants/{tenant_id}/<rest>``.

    OpenAEV multi-tenancy is GA in v3: nearly every controller maps both the
    legacy path (which operates on the caller's default tenant) and a
    tenant-scoped twin (``TenantUriUtils.TENANT_PREFIX``). A handful of routes -
    the Threat Arsenal delete / export / security-platforms endpoints and the
    whole chaining surface - exist ONLY in the tenant-prefixed form, so a
    request without the prefix 404s.

    Returns *path* unchanged when there is no tenant id or the path is already
    tenant-scoped.
    """
    if not tenant_id or not path.startswith("/api/"):
        return path
    if path.startswith("/api/tenants/"):
        return path
    return f"/api/tenants/{quote(tenant_id, safe='')}{path[len('/api') :]}"


# Stay on the base path: no tenant twin (settings, which is also how the tenant
# is found; platform-*; schemas and engine/schemas; me/*, only GET /me has one), or the run decides
# its tenant (autonomous-runs, @RunTenantScope: the prefixed path would 404 others).
_UNSCOPED_PREFIXES = (
    "/api/me",
    "/api/settings",
    "/api/platform-users",
    "/api/platform-roles",
    "/api/platform-groups",
    "/api/schemas",
    "/api/engine/schemas",
    "/api/autonomous-runs",
)


def _is_unscoped(path: str) -> bool:
    return any(path == p or path.startswith((f"{p}/", f"{p}?")) for p in _UNSCOPED_PREFIXES)


#: Errors the tenant choice can cause; the tenant hints are only relevant to these.
_TENANT_SCOPE_ERRORS = ("TENANT_WRITE_SCOPE", "TENANT_SELECTOR_REQUIRED", "TENANT_ACCESS_DENIED")


def _lookup_hint(cause: str) -> str:
    # The cause may carry multi-line 404 / anti-spin prose: keep the first sentence.
    cause = re.split(r"(?<=[.!?])\s", cause.strip(), maxsplit=1)[0][:160]
    return (
        f" Note: the OpenAEV tenant for this request could not be resolved "
        f"({cause}); on a multi-tenant OpenAEV this request needs it."
    )


_CHOSEN_TENANT_LEAD = " Note: this request went to the OpenAEV tenant "


def _chosen_tenant_hint(scope: TenantScope) -> str:
    """Name the tenant a request went to, for a ``TENANT_ACCESS_DENIED`` answer."""
    if not scope.tenant_id:
        return ""
    if scope.configured:
        origin = "set in the integration's Tenant field"
    elif scope.memberships_unknown:
        origin = (
            "the default tenant, as the account's tenants could not be read; "
            "set the integration's Tenant field to use another one"
        )
    else:
        origin = "chosen automatically; set the integration's Tenant field to use another one"
    return f"{_CHOSEN_TENANT_LEAD}{scope.tenant_id} ({origin}); the integration's account must belong to it."


#: The ``source`` of the organization inventory's rows synced from OpenAEV.
INVENTORY_SOURCE = "openaev"


async def inventory_group_source_id(group_ref: str) -> str | None:
    """OpenAEV's id of the inventory asset group *group_ref* names, when it is one synced from OpenAEV (#2714).

    ``list_asset_groups`` and an asset's groups answer the XTM One row id as ``id``; an agent that
    passes it here would read a 404. Unreadable inventory (no database, no profile): ``None``.
    """
    text = str(group_ref or "").strip()
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", text):
        return None
    from app.core.database import async_session
    from app.services.inventory.query import group_source_id

    try:
        async with async_session() as db:
            found = await group_source_id(db, text, source=INVENTORY_SOURCE)
    except Exception:  # the inventory is a convenience: OpenAEV is read as asked without it
        logger.debug("Inventory asset group unreadable for %s", text, exc_info=True)
        return None
    return found if found and found != text else None


def asset_group_not_found(err: str, group_ref: str) -> str:
    """An asset-group 404 that names the likely cause first: an XTM One inventory id (#2714).

    The tenant the request went to is no cause of this 404 and is left out; the cross-tenant
    note of a tenant-scoped path stays, after the id advice.
    """
    detail = err.split(_CHOSEN_TENANT_LEAD, 1)[0].strip()
    return (
        f"Asset group '{group_ref}' not found in OpenAEV. If this id comes from the organization "
        "inventory (list_asset_groups, an asset's groups), it is the XTM One row id, not OpenAEV's: "
        "pass that row's source_id, or find the group with search_openaev_asset_groups. "
        f"({detail})"
    )


def _with_scope_hint(err: str | None, hint: str) -> str | None:
    """Append *hint* to *err* when *err* is a tenant-scope rejection or a not-found.

    A not-found also names the tenant the request went to and how it was chosen
    (#1792): two runs of one agent on two tenants (a delegated child on another
    account than its parent) read "not found" as "absent" otherwise.
    """
    if not (err and hint):
        return err
    if any(marker in err for marker in _TENANT_SCOPE_ERRORS):
        return f"{err}{hint}"
    # Only the tenant the request went to; a failed lookup is no cause of a 404.
    if hint.startswith(_CHOSEN_TENANT_LEAD) and is_not_found_error(err):
        return f"{err}{hint}"
    return err


async def _scope_path(headers: dict[str, str], path: str) -> tuple[str, str]:
    """Route *path* to the chosen tenant's twin; returns ``(path, hint)``.

    The hint explains a failed lookup (the path stays unscoped) or names the
    tenant the path went to; ``_with_scope_hint`` adds it to tenant errors and not-founds.
    Headers without a resolver (read-only collectors such as
    ``ctem_metrics_collector``) are unscoped.
    """
    resolver = getattr(headers, "tenant_scope", None)
    if resolver is None or not path.startswith("/api/") or path.startswith("/api/tenants/") or _is_unscoped(path):
        return path, ""
    scope = await resolver.tenant_scope()
    if scope.error:
        return path, _lookup_hint(scope.error)
    return _tenant_path(path, scope.tenant_id), _chosen_tenant_hint(scope)


async def _api(
    base_url: str,
    headers: dict[str, str],
    method: str,
    path: str,
    action: str,
    *,
    json: Any = None,
    params: dict | None = None,
    client: httpx.AsyncClient | None = None,
    tenant_id: str = "",
    retry_transient: bool = False,
    scoped: bool = True,
    quote_server_error: bool = False,
) -> tuple[httpx.Response | None, str | None]:
    """Execute a single OpenAEV REST call.

    Returns ``(response, None)`` on success or ``(None, error_string)`` on
    failure. ``path`` is appended to ``base_url`` (include the leading
    ``/api/...``). Shared by every domain module so request handling stays
    consistent with the original provider. Pass *client* to reuse a single
    ``AsyncClient`` across a batch of calls (the caller owns its lifecycle);
    otherwise a short-lived client is created for this one call. Pass
    *tenant_id* to target a tenant-scoped route (see ``_tenant_path``). Without
    one the path is scoped to the default tenant; *scoped*=False opts out and is
    for the settings probe ONLY (it runs inside the lookup it would wait on).

    Set *retry_transient* on an IDEMPOTENT call to retry a transient upstream
    5xx (:data:`_OPENAEV_TRANSIENT_RETRY_STATUSES`) with backed-off jitter at the
    HTTP layer, so a brief OpenAEV blip resolves inside this one call instead of
    surfacing an error the caller (the autonomous orchestrator) then re-issues
    many times. Never set it on a non-idempotent mutation (a double-apply risk).
    A 5xx that still fails after the retry gets an anti-spin hint appended so the
    model does not immediately re-fire the same call.

    Set *quote_server_error* on a write whose 5xx is OpenAEV refusing the body
    (a full-replace PUT): the error quotes OpenAEV's answer instead of the
    generic outage line (xtm-one #3092).
    """
    scope_hint = ""
    if not tenant_id and scoped:
        # An explicit tenant_id (Threat Arsenal, chaining) wins; otherwise scope
        # to the tool set's default tenant (spec 026).
        path, scope_hint = await _scope_path(headers, path)
    path = _tenant_path(path, tenant_id)
    # A ``_RefreshableHeaders`` carries a token re-mint callback (the
    # platform-managed JWT re-minter, WS2). When present and the caller did not
    # inject its own client, route this call through an ``AutoRefreshClient`` so
    # a mid-run 401/403 re-mints the JWT and retries once - mutating the shared
    # headers dict so every later call on this tool-set recovers too. Otherwise
    # keep the original short-lived plain client (static-token integrations).
    refresh_fn = getattr(headers, "refresh_fn", None)
    # Proactively re-mint the JWT if it is about to expire, BEFORE sending, so a
    # long run's callbacks never send an expired token and never trigger the
    # per-gather-call 401/403 burst. Coalesced across concurrent calls; safe for
    # both the AutoRefreshClient and the injected-client (batch) paths since it
    # only updates the shared headers dict every call reads from. No-op for a
    # static token (no refresh_fn, or a non-JWT bearer with no readable expiry).
    if refresh_fn is not None:
        await _ensure_fresh_token(headers, refresh_fn)
    async with AsyncExitStack() as stack:
        # Reuse the injected client (caller owns its lifecycle) or open a
        # short-lived one that the stack closes when this call returns.
        c: httpx.AsyncClient | AutoRefreshClient
        if client is not None:
            c = client
        elif refresh_fn is not None:
            c = await stack.enter_async_context(AutoRefreshClient(headers, refresh_fn, timeout=30))
        else:
            c = await stack.enter_async_context(egress_client(timeout=30))
        resp, err = await safe_request(
            c,
            method,
            f"{base_url}{path}",
            _PROVIDER,
            action,
            headers=headers,
            json=json,
            params=params,
            retry_statuses=(_OPENAEV_TRANSIENT_RETRY_STATUSES if retry_transient else None),
            # An empty set opts in to the failed response, so a 5xx can be quoted.
            expected_statuses=set() if quote_server_error else None,
        )
    if (
        err
        and resp is not None
        and resp.status_code >= 500
        # A gateway or proxy outage (502/503/504) keeps the generic outage line:
        # only OpenAEV's own refusal of the body is quoted.
        and resp.status_code not in TRANSIENT_RETRY_STATUSES
    ):
        err = _server_refusal(resp, action) or err
    if err:
        said = _annotate_cross_tenant_404(_annotate_not_found(err), path) or err
        if retry_transient:
            said = _degrade_after_transient_retry(said)
        return None, failure(_with_scope_hint(said, scope_hint) or said, err)
    return _require_response(resp), None


#: The finding statuses that close a finding at source (OpenAEV #9233, CTEM-14). ``OPEN`` is the
#: only other status; a finding is never inferred closed from its absence in a search.
FINDING_CLOSED_STATUSES: frozenset[str] = frozenset({"NOT_REPRODUCED", "RESOLVED"})
#: What an OpenAEV delete answers about the findings of what it deleted (OpenAEV #9233: a finding
#: survives its inject, scenario, simulation or atomic test; its occurrence loses the link).
FINDINGS_KEPT_AS_HISTORY = "Its findings are kept in OpenAEV as history."


@dataclass(frozen=True)
class Finding:
    """One OpenAEV finding as XTM One reads it (OpenAEV #9233: one per type, value and location).

    The single parser of a finding: every reader (CTEM cases, CTEM metrics, the tool
    answers) goes through :func:`parse_finding`, so a change of the OpenAEV finding
    payload is a change of this function and its contract test
    (``tests/test_openaev_finding_contract.py``).
    """

    id: str
    type: str
    value: str
    #: ``OPEN`` | ``NOT_REPRODUCED`` | ``RESOLVED``, upper case; ``None`` when the answer carries none
    #: (``POST /api/findings/search`` does not return it; ``GET /api/findings/{id}`` does).
    status: str | None
    #: The location: ``(asset id, asset name)`` pairs; empty for a user or unknown location.
    assets: tuple[tuple[str, str], ...]
    #: The inject of the latest occurrence.
    inject_id: str | None
    #: Row times: creation and last write. Any write moves ``updated_at`` (a status, an asset link,
    #: the #9233 identity migration), so it is not a detection (OpenAEV #9846).
    created_at: str | None
    updated_at: str | None
    last_tested: str | None
    retest_inject_id: str | None
    #: Detection times: ``finding_first_seen`` / ``finding_last_seen`` when OpenAEV answers them
    #: (OpenAEV #9846), else the creation and update times of an older OpenAEV.
    first_seen: str | None = None
    last_seen: str | None = None
    #: True when ``last_seen`` is OpenAEV's detection time, False when it is the update time.
    seen_reported: bool = False
    #: ``finding_name``: what a ``text`` finding is about (``discovered_hosts``); ``""`` when none (#4292).
    name: str = ""
    #: #4557: ``ACTIVE`` | ``PASSIVE`` (``finding_observation``); ``ACTIVE`` when OpenAEV answers none.
    observation: str = "ACTIVE"
    #: #4557: the ids (or names) of ``finding_tags``.
    tags: tuple[str, ...] = ()
    #: #4557: the finding's own severity word when OpenAEV answers one (a weakness), else ``""``.
    severity: str = ""
    #: #4557: the host the location names (``finding_location.target_name``), else ``""``.
    location_name: str = ""
    #: #4557: True when the answer says which inject the finding came from (its inject field is present).
    inject_known: bool = False
    #: #4557: True when the answer carried ``finding_observation`` (an older OpenAEV answers none).
    observation_reported: bool = False
    #: #6867: the platform that created it through the external ingest (``finding_origin``), else ``""``.
    origin: str = ""
    #: #4557: the injector type of the inject that found it (``openaev_censys``), set by the reader
    #: that read the inject (:func:`finding_with_source`); ``""`` when unread.
    source: str = ""

    @property
    def passive(self) -> bool:
        """#4557: a passive observation: OpenAEV says ``PASSIVE``, or its source contract is passive.

        OpenAEV stamps ``finding_observation`` only on the outputs it reads it for
        (:data:`OBSERVATION_STAMPED_TYPES`, OpenAEV #10424) and answers its ``ACTIVE`` default
        otherwise, so a finding of a passive-source injector (:data:`PASSIVE_SOURCE_INJECTOR_TYPES`:
        Censys, Shodan) is passive whenever the observation is absent or was never stamped for its type.
        """
        if self.observation == "PASSIVE":
            return True
        if self.source not in PASSIVE_SOURCE_INJECTOR_TYPES:
            return False
        return not self.observation_reported or self.type not in OBSERVATION_STAMPED_TYPES

    @property
    def orphan(self) -> bool:
        """#4557: linked to nothing: no asset, no location host and no live inject (OpenAEV #10455).

        Only when the answer carries the inject field: an answer that says nothing of it is never orphan.
        """
        return self.inject_known and not self.inject_id and not self.assets and not self.location_name

    @property
    def unlinked(self) -> bool:
        """#4557: a live inject found it, but on no asset and no location host (a discovered host that
        is no asset, OpenAEV Auto-Create off): a host to review, never a case on its own."""
        return bool(self.inject_id) and not self.assets and not self.location_name

    @property
    def closed(self) -> bool:
        """True only when OpenAEV says the finding is closed (re-test status)."""
        return self.status in FINDING_CLOSED_STATUSES

    @property
    def asset_ids(self) -> tuple[str, ...]:
        return tuple(i for i, _ in self.assets if i)

    @property
    def asset_labels(self) -> tuple[str, ...]:
        """Each asset's name, else its id; #4557: the location's host when no asset is named."""
        if self.location_name and not any(n for _i, n in self.assets):
            return (self.location_name,)
        return tuple(dict.fromkeys(n or i for i, n in self.assets if n or i))


def _finding_assets(raw: Any) -> tuple[tuple[str, str], ...]:
    """``finding_assets`` as objects (search) or as id strings (``GET /api/findings/{id}``)."""
    out: list[tuple[str, str]] = []
    for a in raw if isinstance(raw, list) else []:
        if isinstance(a, dict):
            pair = (str(a.get("asset_id") or ""), str(a.get("asset_name") or ""))
        elif isinstance(a, str):
            pair = (a, "")
        else:
            continue
        if (pair[0] or pair[1]) and pair not in out:
            out.append(pair)
    return tuple(out)


def parse_finding(raw: Any) -> Finding | None:
    """Parse one OpenAEV finding (search row or ``GET /api/findings/{id}``); ``None`` without an id."""
    if not isinstance(raw, dict):
        return None
    fid = str(raw.get("finding_id") or "").strip()
    if not fid:
        return None
    inject = raw.get("finding_inject")
    inject_id = (inject.get("inject_id") if isinstance(inject, dict) else None) or raw.get("finding_inject_id")
    if isinstance(inject_id, list):
        # ``GET /api/findings/{id}`` answers the injects of every occurrence as a list of ids.
        inject_id = next((str(i) for i in inject_id if i), None)
    status = str(raw.get("finding_status") or "").strip().upper() or None

    def _text(key: str) -> str | None:
        value = raw.get(key)
        return str(value) if value else None

    created_at = _text("finding_created_at")
    updated_at = _text("finding_updated_at")
    first_seen = _text("finding_first_seen")
    last_seen = _text("finding_last_seen")
    return Finding(
        id=fid,
        type=str(raw.get("finding_type") or "").strip().lower(),
        value=str(raw.get("finding_value") or "").strip(),
        status=status,
        assets=_finding_assets(raw.get("finding_assets")),
        inject_id=str(inject_id) if inject_id else None,
        created_at=created_at,
        updated_at=updated_at,
        last_tested=_text("finding_last_tested"),
        retest_inject_id=_text("finding_retest_inject_id"),
        first_seen=first_seen or created_at,
        last_seen=last_seen or updated_at,
        seen_reported=last_seen is not None,
        name=str(raw.get("finding_name") or "").strip(),
        observation=str(raw.get("finding_observation") or "").strip().upper() or "ACTIVE",
        tags=_finding_tags(raw.get("finding_tags")),
        severity=str(raw.get("finding_severity") or "").strip().lower(),
        location_name=_location_name(raw.get("finding_location")),
        inject_known="finding_inject" in raw or "finding_inject_id" in raw,
        observation_reported=bool(str(raw.get("finding_observation") or "").strip()),
        origin=str(raw.get("finding_origin") or "").strip(),
    )


#: #4557: the injector types of passive sources: third-party lookups (internet scan data), never
#: a check of the host (``injector_type`` of OpenAEV-Platform/injectors ``censys`` and ``shodan``).
PASSIVE_SOURCE_INJECTOR_TYPES: frozenset[str] = frozenset({"openaev_censys", "openaev_shodan"})
#: #4557: the finding types OpenAEV stamps ``finding_observation`` on (OpenAEV #10424: port scan and
#: CVE outputs); on any other type the field is its ``ACTIVE`` default, never an observation.
OBSERVATION_STAMPED_TYPES: frozenset[str] = frozenset({"portscan", "cve"})


def inject_source(raw: Any) -> str:
    """#4557: the injector type an OpenAEV inject answer names (``inject_type``), lower case, else ``""``."""
    if not isinstance(raw, dict):
        return ""
    return str(raw.get("inject_type") or "").strip().lower()


def finding_with_source(finding: Finding, source: str) -> Finding:
    """#4557: *finding* with the injector type of its inject (pure); unchanged when *source* is empty."""
    source = str(source or "").strip().lower()
    return _dc_replace(finding, source=source) if source else finding


def _finding_tags(raw: Any) -> tuple[str, ...]:
    """#4557: ``finding_tags`` as id strings or tag objects, each once."""
    out: list[str] = []
    for t in raw if isinstance(raw, list) else []:
        value = (t.get("tag_name") or t.get("tag_id")) if isinstance(t, dict) else t
        if value and str(value) not in out:
            out.append(str(value))
    return tuple(out)


def _location_name(raw: Any) -> str:
    """#4557: the host ``finding_location`` names (an object answer); ``""`` for an id or none."""
    if not isinstance(raw, dict):
        return ""
    return str(raw.get("target_name") or raw.get("location_target_name") or "").strip()


@asynccontextmanager
async def tool_client(
    headers: dict[str, str], *, timeout: int = 30
) -> AsyncIterator[httpx.AsyncClient | AutoRefreshClient]:
    """The client every OpenAEV tool opens for its own requests (#2372).

    With a re-mint callback on *headers* (a platform-managed integration's
    short-lived cross-platform JWT), the token is re-minted before it expires
    (:func:`ensure_fresh_token`) and the client is an :class:`AutoRefreshClient`,
    so a 401/403 re-mints once and retries, as :func:`_api` does. Without one
    (a static API key) it is the plain egress client, as before. A tool that
    opened ``egress_client`` directly sent an expired JWT about 10 minutes into
    a run and turned one expiry into a run-wide auth refusal.
    """
    refresh_fn = getattr(headers, "refresh_fn", None)
    if refresh_fn is None:
        async with egress_client(timeout=timeout) as plain:
            yield plain
        return
    await _ensure_fresh_token(headers, refresh_fn)
    async with AutoRefreshClient(headers, refresh_fn, timeout=timeout) as refreshing:
        yield refreshing


async def scoped_safe_request(
    client: httpx.AsyncClient | AutoRefreshClient,
    method: str,
    url: str,
    provider: str,
    action: str,
    **kwargs: Any,
) -> tuple[httpx.Response | None, str | None]:
    """``safe_request`` with *url* first routed to the default tenant.

    Same signature, so ``core.py`` only swaps the name; the resolver comes from ``headers``.
    """
    hint = ""
    headers = kwargs.get("headers")
    resolver = getattr(headers, "tenant_scope", None)
    if resolver is not None and url.startswith(f"{resolver.base_url}/api/"):
        # Split on the known base URL: it may itself contain "/api/".
        path, hint = await _scope_path(headers, url[len(resolver.base_url) :])
        url = f"{resolver.base_url}{path}"
    elif resolver is not None:
        logger.debug(
            "OpenAEV tenant scoping skipped, URL not under %s: %s",
            redact_url(resolver.base_url),
            redact_url(url),
        )
    resp, err = await safe_request(client, method, url, provider, action, **kwargs)
    return resp, _with_scope_hint(_annotate_cross_tenant_404(err, url), hint)


def _server_refusal(resp: httpx.Response, action: str) -> str:
    """A 5xx quoted with OpenAEV's own answer, or empty when the body says nothing."""
    detail = provider_error_detail(resp)
    if not detail:
        return ""
    return (
        f"Error: OpenAEV server error ({resp.status_code}) while trying to {action}. "
        f"OpenAEV answered: {detail}. The same request fails the same way: change "
        "what is sent before trying again."
    )


def _degrade_after_transient_retry(err: str) -> str:
    """Append anti-spin guidance to a 5xx that survived the HTTP-layer retry.

    Idempotent autonomous callbacks retry a transient 5xx with backoff, so a 5xx
    that still reaches the model is persistent. Without this nudge the
    orchestrator re-issues the same call over and over (the scope-PUT retry storm
    the operator saw), burning iterations and tokens. One sentence, no prompt
    inflation.
    """
    if "server error (5" not in err:
        return err
    return (
        f"{err} This call already retried automatically and still failed - do "
        "NOT immediately re-issue it; continue with another action, or record a "
        "GAP and move on."
    )


#: A write error that leaves open whether OpenAEV applied the write: the client
#: timed out, the transfer broke, or a gateway answered 5xx while the server
#: kept working (a delete cascade longer than the 30 s client timeout).
_OUTCOME_UNKNOWN = re.compile(r"request timed out|request failed while trying to|server error \(5\d\d\)")


def write_outcome_unknown(err: str | None) -> bool:
    """Whether a write's error leaves open that OpenAEV applied it (xtm-one #4451)."""
    return bool(err and _OUTCOME_UNKNOWN.search(err))


async def delete_with_read_back(
    base_url: str,
    headers: dict[str, str],
    path: str,
    action: str,
    *,
    what: str,
    read_path: str | None = None,
    api: Callable[..., Awaitable[tuple[httpx.Response | None, str | None]]] | None = None,
    **kwargs: Any,
) -> tuple[str | None, str]:
    """DELETE *path*; on an ambiguous failure, re-read the object once before answering.

    A delete whose cascade outlives the client timeout is applied server-side
    while the call reports a timeout (xtm-one #4451). On such an error
    (:func:`write_outcome_unknown`) the object is read again (*read_path*,
    default *path*): a 404 means the delete landed, so the answer is a success;
    a 200 means it did not, so the error says it is still present and safe to
    retry once, alone; a read that fails too says the outcome is unknown.

    Returns ``(error, note)``: ``error`` is None on success, and ``note`` is
    the text to append to the success line when the success was confirmed by
    the re-read. *api* is the caller module's ``_api`` (so a test patching it
    there drives both calls); *kwargs* go to both calls (``tenant_id``...).
    """
    call = api or _api
    _, err = await call(base_url, headers, "delete", path, action, **kwargs)
    if not err or not write_outcome_unknown(err):
        return err, ""
    _, read_err = await call(base_url, headers, "get", read_path or path, f"re-read {what} after its delete", **kwargs)
    if read_err is None:
        return (
            f"{err} Read-back: {what} is still present, the delete did not apply. "
            "Retry it once, alone (not in a parallel batch)."
        ), ""
    if is_not_found_error(read_err):
        return None, " (confirmed by a re-read: the delete call timed out but was applied)"
    return (
        f"{err} Outcome unknown: the re-read failed too ({read_err}). Check whether "
        f"{what} still exists before any retry."
    ), ""


def _annotate_not_found(err: str) -> str:
    """Explain OpenAEV's overloaded 404 so the agent stops guessing.

    OpenAEV deliberately masks RBAC denials as 404 (``AccessDeniedException`` ->
    ``ErrorMessage("Not Found")`` in ``RestBehavior``), and preview-gated
    endpoints (``ATTACK_PATH``, ``INJECT_CHAINING``) also answer 404 when the
    feature flag is off. A bare "not found" therefore sends the agent hunting
    for a wrong id when the real cause is permissions or a disabled feature.
    """
    if not is_not_found_error(err):
        return err
    return (
        f"{err} In OpenAEV a 404 can mean four different things: the id was not "
        "copied verbatim from a source (check it first against the tool result it "
        "came from), the entity really does not exist, the API token lacks "
        "permission for it (RBAC denials are deliberately reported as 404, not "
        "403), or the endpoint belongs to a preview feature that is disabled on "
        "this platform. Retry only with an id taken verbatim from a tool result - "
        "say which of the four it is, or that it cannot be distinguished, rather "
        "than reporting the entity as missing."
    )


_TENANT_IN_PATH = re.compile(r"/api/tenants/([^/?]+)")


def _annotate_cross_tenant_404(err: str | None, path_or_url: str) -> str | None:
    """A tenant-scoped request sees only its tenant: an ID from another one also answers 404."""
    if not err or not is_not_found_error(err):
        return err
    match = _TENANT_IN_PATH.search(path_or_url)
    if not match:
        return err
    return (
        f"{err} On a multi-tenant OpenAEV it can also be an entity of another tenant: "
        f"this request only sees the tenant {unquote(match.group(1))}."
    )


def _select_tenant(default_tenant_id: str, member_ids: list[str] | None) -> tuple[str, str | None]:
    """The tenant the caller's requests go to, as OpenAEV's ``fallbackSelector`` picks it.

    One membership is that tenant, several are the default when it is among them, else an
    explicit choice is needed. The default is a platform constant, not the caller's: naming a
    tenant the caller is not in answers 403. ``None`` (unknown memberships) keeps the default.
    """
    if member_ids is None:
        return default_tenant_id, None
    if len(member_ids) == 1:
        return member_ids[0], None
    if default_tenant_id in member_ids:
        return default_tenant_id, None
    if not member_ids:
        return "", (
            "the caller belongs to no tenant: add the integration's account to a "
            "tenant, or set the OpenAEV integration's Tenant field"
        )
    return "", (
        f"the caller belongs to {len(member_ids)} tenants and none of them is the "
        "default tenant: set the OpenAEV integration's Tenant field"
    )


@dataclass(frozen=True)
class TenantScope:
    """Tenant lookup: resolved (``tenant_id``), none (both empty) or failed.

    ``error`` marks a FAILED lookup, which ``PlatformCapabilities.tenant_id()`` conflates with none.
    ``configured`` marks a tenant set on the integration rather than chosen;
    ``memberships_unknown`` one chosen without knowing the account's tenants.
    """

    tenant_id: str = ""
    error: str | None = None
    configured: bool = False
    memberships_unknown: bool = False


class PlatformCapabilities:
    """Lazily-fetched, per-tool-set snapshot of ``GET /api/settings``.

    Two things an OpenAEV v3 client cannot hardcode:

    * the **tenant id** the caller's requests go to (the integration's Tenant
      field when set, else chosen by ``_select_tenant``), needed to build
      ``/api/tenants/{id}/...`` URLs;
    * the **enabled preview features** (``enabled_dev_features``), because
      flagged endpoints answer 404 rather than 403 when disabled, which is
      indistinguishable from a wrong URL.

    The snapshot is fetched at most once per tool-set (one integration bind, so
    one agent turn) and cached - including a negative result, so a platform that
    denies ``PLATFORM_SETTING`` reads does not pay one failed request per tool
    call. The "all preview features on" wildcard means every preview feature is
    on; OpenAEV configures it as ``"*"`` but ``GET /api/settings`` serialises the
    ``PreviewFeature`` enum by NAME, so it comes across the wire as the string
    ``"FEATURE_FLAG_ALL"`` (this is also what OpenAEV's own frontend matches on).
    We therefore accept BOTH tokens - matching only ``"*"`` made every flagged
    tool wrongly report the feature disabled whenever the platform ran with
    ``enabled-dev-features=*``.
    """

    _FEATURE_FLAG_ALL_TOKENS = frozenset({"*", "FEATURE_FLAG_ALL"})

    def __init__(self, base_url: str, headers: dict[str, str], *, configured_tenant_id: str = "") -> None:
        self._base_url = base_url
        self._headers = headers
        # The integration's Tenant field: wins over the automatic choice, without lookup.
        self._configured_tenant_id = configured_tenant_id.strip()
        self._loaded = False
        self._settings: dict[str, Any] = {}
        self._error: str | None = None
        self._tenant_id = ""
        # Kept apart from ``_error``, which means "settings unreadable" (feature gating).
        self._tenant_error: str | None = None
        self._memberships_unknown = False
        self._lock = asyncio.Lock()

    async def _load(self) -> None:
        if self._loaded:
            return
        # A concurrent first caller waits here instead of reading empty settings.
        async with self._lock:
            if self._loaded:
                return
            try:
                resp, err = await _api(
                    self._base_url,
                    self._headers,
                    "get",
                    "/api/settings",
                    "read settings",
                    # Idempotent; a lone 5xx would otherwise unscope the whole tool set.
                    retry_transient=True,
                    # Holding the lock here: consulting the resolver would deadlock.
                    scoped=False,
                )
                if err:
                    self._error = f"GET /api/settings failed: {err}"
                else:
                    data = resp.json()
                    self._settings = data if isinstance(data, dict) else {}
                    default_tenant_id = str(self._settings.get("default_tenant_id") or "")
                    if default_tenant_id and not self._configured_tenant_id:
                        members = await self._member_tenant_ids()
                        self._memberships_unknown = members is None
                        self._tenant_id, self._tenant_error = _select_tenant(default_tenant_id, members)
                    logger.debug("OpenAEV tenant: %s", self._tenant_id or "none")
            except Exception as exc:  # e.g. a 200 with a non-JSON proxy page
                # Every tool depends on this probe: report, never raise.
                self._error = f"settings response unreadable: {exc}"
            # Only on completion: a cancelled load must not cache "no tenant".
            self._loaded = True

    async def _member_tenant_ids(self) -> list[str] | None:
        """The caller's tenant ids (``GET /api/me/tenants``), or ``None`` when unknown."""
        resp, err = await _api(
            self._base_url,
            self._headers,
            "get",
            "/api/me/tenants",
            "read tenant memberships",
            retry_transient=True,
            # Called from _load, under the lock: same reason as the settings probe.
            scoped=False,
        )
        if err:
            return None
        try:
            data = resp.json()
        except ValueError:
            return None
        if not isinstance(data, list):
            return None
        return [str(t["tenant_id"]) for t in data if isinstance(t, dict) and t.get("tenant_id")]

    @property
    def base_url(self) -> str:
        return self._base_url

    async def tenant_id(self) -> str:
        """The caller's tenant id (see ``_select_tenant``), or ``""`` when unresolved."""
        return (await self.tenant_scope()).tenant_id

    async def tenant_scope(self) -> TenantScope:
        """Tri-state lookup: resolved, no tenant, or failed (with the cause)."""
        if self._configured_tenant_id:
            # Holds even when the settings are unreadable: nothing to look up.
            return TenantScope(self._configured_tenant_id, None, configured=True)
        await self._load()
        return TenantScope(
            self._tenant_id,
            self._error or self._tenant_error,
            memberships_unknown=self._memberships_unknown,
        )

    async def enabled_features(self) -> list[str]:
        await self._load()
        raw = self._settings.get("enabled_dev_features") or []
        if not isinstance(raw, list):
            return []
        return [str(f) for f in raw]

    async def version(self) -> str:
        await self._load()
        return str(self._settings.get("platform_version") or "")

    @classmethod
    def has_all_features_wildcard(cls, features: list[str]) -> bool:
        """True when *features* contains the "all preview features on" wildcard.

        Accepts both the config value ``"*"`` and the ``"FEATURE_FLAG_ALL"`` enum
        name that OpenAEV actually serialises on ``GET /api/settings``.
        """
        return any(token in features for token in cls._FEATURE_FLAG_ALL_TOKENS)

    async def is_feature_enabled(self, feature: str) -> bool:
        features = await self.enabled_features()
        if self.has_all_features_wildcard(features):
            return True
        return feature in features

    async def require_feature(self, feature: str, surface: str) -> str:
        """Return an actionable message when *feature* is off, else ``""``.

        Checked BEFORE issuing the request so a disabled preview feature
        produces a precise explanation instead of the platform's bare 404.
        """
        if await self.is_feature_enabled(feature):
            return ""
        if self._error:
            # Could not read the settings, so the flag state is unknown - let
            # the call through rather than blocking on a probe failure.
            return ""
        enabled = await self.enabled_features()
        listed = ", ".join(enabled) if enabled else "none"
        return (
            f"{surface} is a preview feature on OpenAEV and is not enabled on "
            f"this platform (enabled_dev_features: {listed}). An administrator "
            f"has to add '{feature}' to the enabled_dev_features configuration; "
            "until then these endpoints return 404."
        )


# ---------------------------------------------------------------------------
# Formatters
# ---------------------------------------------------------------------------


def _fmt_asset(a: dict[str, Any], base_url: str = "", tag_names: dict[str, str] | None = None) -> str:
    """Format one OpenAEV asset for the read tools.

    *tag_names* maps tag ids to names (one ``/api/tags`` read per tool call,
    :func:`_openaev_tag_names`); an id it does not know is printed alone.
    """
    name = a.get("asset_name") or a.get("endpoint_name") or a.get("asset_id", "?")
    asset_id = a.get("asset_id") or a.get("endpoint_id", "N/A")
    lines = [f"[Asset] {name}"]
    lines.append(f"  ID: {asset_id}")
    link = _aev_link(base_url, "asset", asset_id)
    if link:
        lines.append(link)
    if a.get("asset_hostname"):
        lines.append(f"  Hostname: {a.get('asset_hostname')}")
    ips = a.get("asset_ips") or []
    if ips:
        lines.append(f"  IPs: {', '.join(ips)}")
    macs = a.get("asset_mac_addresses") or []
    if macs:
        lines.append(f"  MACs: {', '.join(macs)}")
    platform = a.get("endpoint_platform") or a.get("asset_platform")
    if platform:
        lines.append(f"  Platform: {platform}")
    if a.get("endpoint_arch"):
        lines.append(f"  Arch: {a['endpoint_arch']}")
    for key, label in _ASSET_CLASSIFICATION_LINES:
        value = a.get(key)
        if value is not None and value != "":
            lines.append(f"  {label}: {value}")
    if a.get("asset_internet_facing") is None:
        # OpenAEV serialises assets NON_NULL: an unset flag arrives absent, not null.
        # Say so, so "not set" is never read as "not returned".
        lines.append("  Internet-facing: unset")
    eol = a.get("endpoint_is_eol")
    if isinstance(eol, bool):
        lines.append(f"  End of life: {'yes' if eol else 'no'}")
    if a.get("asset_description"):
        lines.append(f"  Description: {a['asset_description'][:300]}")
    raw_tags = [t.get("tag_id") if isinstance(t, dict) else t for t in a.get("asset_tags") or []]
    tags: list[str] = [str(t) for t in raw_tags if t]
    if tags:
        names = tag_names or {}
        lines.append(f"  Tags: {', '.join(f'{names[t]} ({t})' if names.get(t) else t for t in tags)}")
    lines.extend(_fmt_asset_metadata(a.get("asset_metadata")))
    lines.extend(_fmt_asset_agents(a))
    return "\n".join(lines)


#: Agents one asset read prints at most (#4391).
_ASSET_AGENTS_MAX = 10


def _fmt_asset_agents(a: dict[str, Any]) -> list[str]:
    """Which executor reaches the asset (#4391): one line per agent, plus the source that last saw it.

    OpenAEV answers ``asset_agents`` (each with ``agent_executor`` {name, type}, ``agent_active``,
    ``agent_last_seen``, ``agent_deployment_mode``) and ``asset_last_seen_source`` on the endpoint
    read; an asset with neither prints nothing (a search page carries no agents).
    """
    lines: list[str] = []
    source = str(a.get("asset_last_seen_source") or "").strip()
    if source:
        lines.append(f"  Last seen by: {source[:100]}")
    agents = a.get("asset_agents")
    if not isinstance(agents, list):
        return lines
    if not agents:
        lines.append("  Agents: none (no executor reaches it)")
        return lines
    lines.append(f"  Agents ({len(agents)}):")
    for agent in agents[:_ASSET_AGENTS_MAX]:
        if not isinstance(agent, dict):
            continue
        for line in asset_agent_facts([agent]):
            parts = [f"executor {line['executor_name'] or '?'} (type {line['executor_type'] or '?'})"]
            parts.append("active" if line["active"] else "inactive")
            parts.append(f"last seen {line['last_seen'] or 'never'}")
            if line["deployment_mode"]:
                parts.append(f"deployment {line['deployment_mode']}")
            lines.append("    - " + ", ".join(parts))
    if len(agents) > _ASSET_AGENTS_MAX:
        lines.append(f"    ... {len(agents) - _ASSET_AGENTS_MAX} more")
    return lines


def asset_agent_facts(agents: Any) -> list[dict[str, Any]]:
    """The executor facts of an OpenAEV asset's ``asset_agents`` (#4391, pure), as the read tools and the
    ``blind_spot`` re-scope read them: ``executor_name``, ``executor_type``, ``active``, ``last_seen``
    (ISO 8601 UTC, "" when unread), ``deployment_mode``.
    """
    out: list[dict[str, Any]] = []
    for agent in agents if isinstance(agents, list) else []:
        if not isinstance(agent, dict):
            continue
        raw = agent.get("agent_executor")
        executor: dict[str, Any] = raw if isinstance(raw, dict) else {}
        out.append(
            {
                "executor_name": str(executor.get("executor_name") or "").strip()[:100],
                "executor_type": str(executor.get("executor_type") or "").strip()[:100],
                "active": agent.get("agent_active") is True,
                "last_seen": _iso_instant(agent.get("agent_last_seen")),
                "deployment_mode": str(agent.get("agent_deployment_mode") or "").strip()[:50],
            }
        )
    return out


#: ATT&CK techniques that only run in an interactive user session (#4933): a payload run as SYSTEM in
#: session 0 (a service-mode executor such as an EDR one) has no desktop, clipboard, keyboard, microphone
#: or camera to read, so it fails or returns nothing whatever the defense does. Extend it here.
USER_SESSION_TECHNIQUES: frozenset[str] = frozenset({"T1010", "T1056.001", "T1113", "T1115", "T1123", "T1125"})

#: The ``agent_deployment_mode`` of an agent that runs payloads in the logged-on user's session.
SESSION_DEPLOYMENT_MODE = "session"


def user_session_techniques(technique_ids: Any) -> list[str]:
    """The ids of *technique_ids* that need an interactive user session (#4933, pure, order kept)."""
    out: list[str] = []
    for raw in technique_ids if isinstance(technique_ids, (list, tuple, set, frozenset)) else []:
        tid = str(raw or "").strip().upper()
        if tid in USER_SESSION_TECHNIQUES and tid not in out:
            out.append(tid)
    return out


def has_session_agent(agents: Any) -> bool:
    """Whether an OpenAEV asset's ``asset_agents`` hold an active session-mode agent (#4933, pure)."""
    return any(
        f["active"] and f["deployment_mode"].lower() == SESSION_DEPLOYMENT_MODE for f in asset_agent_facts(agents)
    )


def session_context_gap(technique_ids: Any, agents: Any) -> str:
    """Why an inject of *technique_ids* proves nothing on an asset with *agents* (#4933, pure).

    Empty when the inject runs no user-session technique, or when the asset has an active agent in
    session mode. Otherwise the reason, naming the techniques and the asset's agent modes, so the plan,
    the pre-launch check and the case all carry the same words: the result there is not conclusive.
    """
    techniques = user_session_techniques(technique_ids)
    if not techniques or has_session_agent(agents):
        return ""
    facts = asset_agent_facts(agents)
    modes = sorted({(f["deployment_mode"] or "mode not read") + ("" if f["active"] else " inactive") for f in facts})
    seen = ", ".join(modes) if modes else "no agent"
    return (
        f"not conclusive: needs a session-mode agent ({', '.join(techniques)} only run in an interactive user "
        f"session; agents on the asset: {seen})"
    )


def inject_technique_ids(inject: Any, contract: Any = None) -> list[str]:
    """The ATT&CK ids an inject runs (#4933, pure): its ``inject_attack_patterns``, then its contract's."""
    ids: list[str] = []
    sources: list[Any] = []
    if isinstance(inject, dict):
        sources.append(inject.get("inject_attack_patterns"))
        raw = inject.get("inject_injector_contract")
        if isinstance(raw, dict) and contract is None:
            contract = raw
    if isinstance(contract, dict):
        sources.append(contract.get("injector_contract_attack_patterns_external_id"))
        sources.append(contract.get("injector_contract_attack_patterns"))
    for source in sources:
        for tid in _collect_attack_pattern_ids(source):
            if tid not in ids:
                ids.append(tid)
    return ids


#: Assets the session-context check reads per inject at most (#4933), so a wide group stays bounded.
SESSION_CHECK_MAX_ASSETS = 50


async def session_context_lines(
    get_json: Callable[[str, str], Awaitable[tuple[Any, str | None]]],
    rows: list[dict[str, Any]],
    *,
    when: str = "launch",
) -> list[str]:
    """One NOT CONCLUSIVE line per enabled inject of *rows* that runs a user-session technique on an
    asset no active session-mode agent reaches (#4933).

    *rows* are scenario or simulation injects (``inject_id``, ``inject_title``, ``inject_enabled``,
    ``inject_attack_patterns``, ``inject_injector_contract``, ``inject_assets``, ``inject_asset_groups``).
    The techniques come from the inject, else its injector contract; the targets are its assets plus the
    static and dynamic members of its asset groups; each asset's agents are read from its endpoint.
    *when* is ``launch`` (the plan and pre-launch check) or ``results`` (a result read). Never raises: a
    read that fails is named in a line, never a reason to fail the caller.
    """
    lines: list[str] = []
    contracts: dict[str, Any] = {}
    groups: dict[str, list[str]] = {}
    agents_of: dict[str, Any] = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("inject_enabled") is False:
            continue
        raw = row.get("inject_injector_contract")
        techniques = user_session_techniques(inject_technique_ids(row))
        contract_id = str(raw.get("injector_contract_id") or "") if isinstance(raw, dict) else str(raw or "")
        if not techniques and contract_id and not isinstance(raw, dict):
            if contract_id not in contracts:
                data, _ = await get_json(f"/api/injector_contracts/{contract_id}", "read injector contract")
                contracts[contract_id] = data if isinstance(data, dict) else None
            techniques = user_session_techniques(inject_technique_ids(row, contracts[contract_id]))
        if not techniques:
            continue
        asset_ids = _relation_ids(row.get("inject_assets"), "asset_id")
        for group_id in _relation_ids(row.get("inject_asset_groups"), "asset_group_id"):
            if group_id not in groups:
                data, _ = await get_json(f"/api/asset_groups/{group_id}", "read asset group")
                members: list[str] = []
                if isinstance(data, dict):
                    for key in ("asset_group_assets", "asset_group_dynamic_assets"):
                        members.extend(_relation_ids(data.get(key), "asset_id"))
                groups[group_id] = members
            asset_ids.extend(groups[group_id])
        asset_ids = list(dict.fromkeys(asset_ids))[:SESSION_CHECK_MAX_ASSETS]
        label = f"{row.get('inject_id', '?')} ({row.get('inject_title') or 'untitled'})"
        flagged: list[str] = []
        unread: list[str] = []
        reason = ""
        for asset_id in asset_ids:
            if asset_id not in agents_of:
                data, _ = await get_json(f"/api/endpoints/{asset_id}", "read target agents")
                agents_of[asset_id] = data.get("asset_agents") if isinstance(data, dict) else None
            agents = agents_of[asset_id]
            if not isinstance(agents, list):
                unread.append(asset_id)
                continue
            gap = session_context_gap(techniques, agents)
            if gap:
                flagged.append(asset_id)
                reason = reason or gap
        if flagged:
            outcome = (
                "its result there is not a failed execution"
                if when == "results"
                else "drop these targets for this inject or keep them flagged; state it in the plan and in the case"
            )
            lines.append(
                f"NOT CONCLUSIVE session_context: inject {label} on asset(s) {', '.join(flagged)}: {reason}; {outcome}."
            )
        if unread:
            lines.append(
                f"Session context not checked for inject {label} on asset(s) {', '.join(unread)}: "
                "their agents could not be read."
            )
    return lines


def _iso_instant(value: Any) -> str:
    """An OpenAEV instant (ISO text or epoch seconds) as ISO 8601 UTC, "" when unreadable (pure)."""
    from datetime import UTC, datetime

    if value is None or value == "" or isinstance(value, bool):
        return ""
    try:
        if isinstance(value, (int, float)):
            seen = datetime.fromtimestamp(float(value), tz=UTC)
        else:
            seen = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
            seen = seen.replace(tzinfo=UTC) if seen.tzinfo is None else seen.astimezone(UTC)
    except (ValueError, OverflowError, OSError):
        return ""
    return seen.isoformat(timespec="seconds").replace("+00:00", "Z")


#: Bounds of the ``asset_metadata`` block (the free-form map collectors write).
_ASSET_METADATA_MAX_KEYS = 30
_ASSET_METADATA_VALUE_CHARS = 200


def _fmt_asset_metadata(metadata: Any) -> list[str]:
    """One ``key: value`` line per metadata entry, sorted and bounded."""
    if not isinstance(metadata, dict) or not metadata:
        return []
    keys = sorted(metadata, key=str)
    lines = ["  Metadata:"]
    for key in keys[:_ASSET_METADATA_MAX_KEYS]:
        value = metadata[key]
        text = value if isinstance(value, str) else json.dumps(value, default=str)
        if len(text) > _ASSET_METADATA_VALUE_CHARS:
            text = text[:_ASSET_METADATA_VALUE_CHARS] + "..."
        lines.append(f"    {key}: {text}")
    if len(keys) > _ASSET_METADATA_MAX_KEYS:
        lines.append(f"    +{len(keys) - _ASSET_METADATA_MAX_KEYS} more")
    return lines


def _assets_carry_tags(assets: list[dict[str, Any]]) -> bool:
    """Whether any of *assets* carries a tag (a tag lookup is then worth one read)."""
    return any(a.get("asset_tags") for a in assets if isinstance(a, dict))


async def _openaev_tag_names(base_url: str, headers: dict[str, str]) -> dict[str, str]:
    """Tag id to name, read once per tool call; empty on failure (ids are kept)."""
    resp, err = await _api(base_url, headers, "get", "/api/tags", "list tags", retry_transient=True)
    if err or resp is None:
        return {}
    try:
        data = resp.json()
    except ValueError:
        return {}
    if not isinstance(data, list):
        return {}
    return {
        str(t["tag_id"]): str(t["tag_name"])
        for t in data
        if isinstance(t, dict) and t.get("tag_id") and t.get("tag_name")
    }


#: The fields manage_openaev_asset writes, printed so a write can be read back
#: (an internet-facing false is printed too: it is a value, not an absence).
_ASSET_CLASSIFICATION_LINES = (
    ("asset_category", "Category"),
    ("asset_subcategory", "Subcategory"),
    ("asset_criticality", "Criticality"),
    ("asset_internet_facing", "Internet-facing"),
    ("asset_url", "URL"),
    ("asset_external_reference", "External reference"),
)


def _fmt_asset_group(g: dict) -> str:
    # AssetGroups have no canonical detail URL — the OpenAEV UI surfaces
    # them only via search filters. Omit the link rather than emit a
    # broken / query-shaped one.
    lines = [f"[AssetGroup] {g.get('asset_group_name', '?')}"]
    lines.append(f"  ID: {g.get('asset_group_id', 'N/A')}")
    if g.get("asset_group_description"):
        lines.append(f"  Description: {g['asset_group_description'][:300]}")
    if g.get("asset_group_assets_number") is not None:
        lines.append(f"  Assets count: {g['asset_group_assets_number']}")
    if "asset_group_dynamic_filter" in g:
        described = describe_filter_group(g.get("asset_group_dynamic_filter"))
        lines.append(
            f"  Dynamic filter: {clip_text(described, 600)}"
            if described
            else "  Dynamic filter: none (static members only)"
        )
    static_ids = g.get("asset_group_assets")
    dynamic_ids = g.get("asset_group_dynamic_assets")
    if isinstance(static_ids, list) or isinstance(dynamic_ids, list):
        counts = []
        if isinstance(static_ids, list):
            counts.append(f"{len(static_ids)} static")
        if isinstance(dynamic_ids, list):
            counts.append(f"{len(dynamic_ids)} dynamic")
        lines.append(f"  Member ids on the group: {', '.join(counts)}")
    tags = g.get("asset_group_tags") or []
    if tags:
        lines.append(f"  Tags: {', '.join(tags)}")
    return "\n".join(lines)


#: Members listed per call by get_openaev_asset_group (OpenAEV pages them).
ASSET_GROUP_MEMBERS_MAX = 100


def describe_filter_group(group: Any) -> str:
    """An OpenAEV ``FilterGroup`` as one readable line (``""`` when empty).

    ``asset_name contains [web, db] AND (asset_status in [INACTIVE, AGENTLESS] OR ...)``:
    the values of one filter are alternatives unless its own mode is ``and``
    (written ``all of``), the group's mode joins the filters.
    """
    if not isinstance(group, dict):
        return ""
    mode = str(group.get("mode") or "and").upper()
    parts: list[str] = []
    for f in group.get("filters") or []:
        if not isinstance(f, dict):
            continue
        nested = f.get("filterGroup")
        if isinstance(nested, dict):
            inner = describe_filter_group(nested)
            if inner:
                parts.append(f"({inner})")
            continue
        key = f.get("key")
        if not key:
            continue
        operator = f.get("operator") or "eq"
        values = [str(v) for v in (f.get("values") or [])]
        if operator in ("empty", "not_empty") or not values:
            parts.append(f"{key} {operator}")
        elif len(values) > 1 and str(f.get("mode") or "").lower() == "and":
            parts.append(f"{key} {operator} all of [{', '.join(values)}]")
        elif len(values) > 1 and operator == "eq":
            parts.append(f"{key} in [{', '.join(values)}]")
        else:
            parts.append(f"{key} {operator} [{', '.join(values)}]")
    return f" {mode} ".join(parts)


def _fmt_asset_group_member(m: dict[str, Any]) -> str:
    name = m.get("asset_name") or m.get("endpoint_name") or "?"
    details = [f"id: {m.get('asset_id') or m.get('endpoint_id') or 'N/A'}"]
    for label, key in (
        ("type", "asset_type"),
        ("hostname", "asset_hostname"),
        ("platform", "endpoint_platform"),
        ("criticality", "asset_criticality"),
    ):
        if m.get(key):
            details.append(f"{label}: {m[key]}")
    line = f"    - {name} ({', '.join(details)})"
    if m.get("is_static") is not None:
        line += " [static]" if m["is_static"] else " [dynamic]"
    return line


def fmt_asset_group_members(page: Any, page_index: int, size: int, search: str = "") -> list[str]:
    """Lines for one page of ``POST /api/asset_groups/{id}/assets/search``."""
    if not isinstance(page, dict):
        return ["  Members: not listed (OpenAEV answered no page)."]
    content = [m for m in page.get("content") or [] if isinstance(m, dict)]
    total = page.get("totalElements")
    if not isinstance(total, int):
        total = len(content)
    scope = f" matching '{search}'" if search else ""
    if total == 0:
        return [f"  Members{scope}: none (static and dynamic)."]
    start = page_index * size
    if not content:
        return [f"  Members{scope}: {total} in all; page {page_index} is past the last one."]
    end = start + len(content)
    lines = [f"  Members{scope}: {total} in all (static and dynamic), showing {start + 1}-{end}:"]
    lines.extend(_fmt_asset_group_member(m) for m in content)
    if end < total:
        lines.append(f"    ... {total - end} more: call again with members_page={page_index + 1}.")
    return lines


def asset_group_member_ids_lines(g: dict[str, Any], reason: str, limit: int = 20) -> list[str]:
    """Fallback when the member search is refused: the ids the group carries."""
    lines = [f"  Members: not listed by name ({clip_text(reason, 200)})."]
    for label, key in (("Static", "asset_group_assets"), ("Dynamic", "asset_group_dynamic_assets")):
        ids = g.get(key)
        if isinstance(ids, list) and ids:
            shown = ", ".join(str(i) for i in ids[:limit])
            more = f" (+{len(ids) - limit} more)" if len(ids) > limit else ""
            lines.append(f"    {label} member ids: {shown}{more}")
    return lines


def _fmt_team(t: dict, base_url: str = "") -> str:
    team_id = t.get("team_id", "N/A")
    lines = [f"[Team] {t.get('team_name', '?')}"]
    lines.append(f"  ID: {team_id}")
    link = _aev_link(base_url, "team", team_id)
    if link:
        lines.append(link)
    if t.get("team_description"):
        lines.append(f"  Description: {t['team_description'][:300]}")
    if t.get("team_users_number") is not None:
        lines.append(f"  Members: {t['team_users_number']}")
    tags = t.get("team_tags") or []
    if tags:
        lines.append(f"  Tags: {', '.join(tags)}")
    return "\n".join(lines)


def _fmt_player(p: dict, base_url: str = "") -> str:
    name = f"{p.get('user_firstname', '')} {p.get('user_lastname', '')}".strip() or p.get("user_email", "?")
    user_id = p.get("user_id", "N/A")
    lines = [f"[Player] {name}"]
    lines.append(f"  ID: {user_id}")
    link = _aev_link(base_url, "player", user_id)
    if link:
        lines.append(link)
    lines.append(f"  Email: {p.get('user_email', 'N/A')}")
    if p.get("user_phone"):
        lines.append(f"  Phone: {p['user_phone']}")
    if p.get("user_organization"):
        lines.append(f"  Organization: {p['user_organization']}")
    return "\n".join(lines)


def _fmt_attack_pattern(ap: dict) -> str:
    name = ap.get("attack_pattern_name", "?")
    ext_id = ap.get("attack_pattern_external_id", "")
    label = f"{name} ({ext_id})" if ext_id else name
    lines = [f"[AttackPattern] {label}"]
    lines.append(f"  ID: {ap.get('attack_pattern_id', 'N/A')}")
    if ap.get("attack_pattern_description"):
        desc = ap["attack_pattern_description"][:400]
        lines.append(f"  Description: {desc}")
    if ap.get("attack_pattern_platforms"):
        lines.append(f"  Platforms: {', '.join(ap['attack_pattern_platforms'])}")
    if ap.get("attack_pattern_parent"):
        lines.append(f"  Parent: {ap['attack_pattern_parent']}")
    return "\n".join(lines)


def _fmt_scenario(s: dict, base_url: str = "", tenant_id: str = "") -> str:
    scenario_id = s.get("scenario_id", "N/A")
    lines = [f"[Scenario] {s.get('scenario_name', '?')}"]
    lines.append(f"  ID: {scenario_id}")
    link = _aev_link(base_url, "scenario", scenario_id, tenant_id)
    if link:
        lines.append(link)
    if s.get("scenario_description"):
        lines.append(f"  Description: {s['scenario_description'][:400]}")
    if s.get("scenario_subtitle"):
        lines.append(f"  Subtitle: {s['scenario_subtitle']}")
    if s.get("scenario_category"):
        lines.append(f"  Category: {s['scenario_category']}")
    if s.get("scenario_severity"):
        lines.append(f"  Severity: {s['scenario_severity']}")
    if s.get("scenario_main_focus"):
        lines.append(f"  Main focus: {s['scenario_main_focus']}")
    lines.extend(_scenario_state_lines(s))
    return "\n".join(lines)


# OpenAEV marks the scenarios its starter pack installs with this dependency;
# a scenario without it was created or imported by a user (3.x does not tell
# those two apart).
_SCENARIO_BUILTIN_DEPENDENCY = "STARTERPACK"

# Key get_openaev_scenario adds to the scenario payload: the inject count read
# from GET /api/scenarios/{id}/injects (an int), or None when that read failed.
SCENARIO_INJECT_COUNT_KEY = "_inject_count"


def count_scenario_injects(payload: Any) -> int | None:
    """Inject count of a GET /api/scenarios/{id}/injects answer (list or page)."""
    if isinstance(payload, list):
        return len(payload)
    if isinstance(payload, dict):
        total = payload.get("totalElements")
        if isinstance(total, int):
            return total
        content = payload.get("content")
        if isinstance(content, list):
            return len(content)
    return None


def _scenario_state_lines(s: dict[str, Any]) -> list[str]:
    """Recurrence, origin, inject count and dates of a scenario, when returned.

    Each line is rendered only when OpenAEV returned the field it reads, so a
    trimmed payload (an older OpenAEV, a search projection) adds nothing.
    """
    lines: list[str] = []
    if "scenario_recurrence" in s:
        cron = s.get("scenario_recurrence")
        if cron:
            recurrence = f"  Recurrence: {cron} (cron, UTC)"
            if s.get("scenario_recurrence_start"):
                recurrence += f", from {s['scenario_recurrence_start']}"
            if s.get("scenario_recurrence_end"):
                recurrence += f", until {s['scenario_recurrence_end']}"
            lines.append(recurrence)
        else:
            lines.append("  Recurrence: not planned")
    if "scenario_dependencies" in s:
        dependencies = s.get("scenario_dependencies") or []
        if _SCENARIO_BUILTIN_DEPENDENCY in dependencies:
            lines.append("  Origin: built-in (starter pack)")
        else:
            lines.append("  Origin: created or imported by a user")
    injects = s.get("scenario_injects")
    if isinstance(injects, list):
        lines.append(f"  Injects: {len(injects)}")
    elif SCENARIO_INJECT_COUNT_KEY in s:
        # Set by get_openaev_scenario from GET /api/scenarios/{id}/injects:
        # the scenario read itself does not return its injects.
        count = s.get(SCENARIO_INJECT_COUNT_KEY)
        lines.append(f"  Injects: {count if isinstance(count, int) else 'not returned'}")
    if "scenario_tags" in s:
        tags = s.get("scenario_tags") or []
        lines.append(f"  Tags: {len(tags) if isinstance(tags, list) and tags else 'none'}")
    if s.get("scenario_created_at"):
        lines.append(f"  Created: {s['scenario_created_at']}")
    if s.get("scenario_updated_at"):
        lines.append(f"  Updated: {s['scenario_updated_at']}")
    return lines


def _simulation_state_lines(e: dict[str, Any]) -> list[str]:
    """Parent scenario, dates and inject count of a simulation, when returned.

    A simulation a scenario recurrence created carries the scenario id and its
    start date; without them a reader cannot tell that the recurrence fired.
    Each line is rendered only when OpenAEV returned the field it reads.
    """
    lines: list[str] = []
    scenario = e.get("exercise_scenario")
    if isinstance(scenario, dict):
        scenario = scenario.get("scenario_id")
    if scenario:
        lines.append(f"  Scenario: {scenario}")
    for key, label in (
        ("exercise_start_date", "Start"),
        ("exercise_end_date", "End"),
        ("exercise_created_at", "Created"),
        ("exercise_updated_at", "Updated"),
    ):
        if e.get(key):
            lines.append(f"  {label}: {e[key]}")
    injects = e.get("exercise_injects")
    if isinstance(injects, list):
        lines.append(f"  Injects: {len(injects)}")
    return lines


#: Injects listed with their execution status on a simulation read.
SIMULATION_INJECT_ROWS = 25


def _simulation_inject_status_lines(rows: Any) -> list[str]:
    """One line per inject of a simulation with its execution status.

    ``rows`` is the answer of ``GET /api/exercises/{id}/injects/results``.
    The status says whether the inject ran (SUCCESS, ERROR, PENDING...), not
    whether the defense worked; an inject not executed yet has no status.
    """
    if not isinstance(rows, list):
        return []
    rows = [r for r in rows if isinstance(r, dict)]
    lines = [f"  Inject statuses ({len(rows)}):"]
    if not rows:
        lines.append("    none")
        return lines
    for row in rows[:SIMULATION_INJECT_ROWS]:
        status = row.get("inject_status")
        if isinstance(status, dict):
            status = status.get("status_name")
        title = row.get("inject_title") or "?"
        lines.append(f"    {title} (id: {row.get('inject_id', '?')}): {status or 'not executed'}")
    if len(rows) > SIMULATION_INJECT_ROWS:
        lines.append(
            f"    {len(rows) - SIMULATION_INJECT_ROWS} more not shown; "
            "manage_openaev_inject action 'results' lists them all."
        )
    return lines


def _fmt_finding(f: dict, base_url: str = "") -> str:
    finding = parse_finding(f)
    if finding is None:
        return f"[Finding] {f.get('finding_value', '?') if isinstance(f, dict) else '?'}\n  ID: N/A"
    lines = [f"[Finding] {finding.value or '?'}"]
    lines.append(f"  ID: {finding.id}")
    link = _aev_link(base_url, "finding", finding.id)
    if link:
        lines.append(link)
    lines.append(f"  Type: {finding.type or 'N/A'}")
    if finding.status:
        lines.append(f"  Status: {finding.status}")
    # The inject of the latest occurrence, so the orchestrator ties a finding back to the
    # step that last produced it (search rows carry it as finding_inject.inject_id).
    if finding.inject_id:
        lines.append(f"  Inject: {finding.inject_id}")
    if finding.asset_labels:
        lines.append(f"  Assets: {', '.join(finding.asset_labels)}")
    # Only OpenAEV's detection time is a "last seen"; an older OpenAEV answers the row's update
    # time, which any write moves, so it is labelled as what it is (OpenAEV #9846).
    if finding.seen_reported:
        lines.append(f"  Last seen: {finding.last_seen}")
    elif finding.updated_at:
        lines.append(f"  Updated: {finding.updated_at}")
    return "\n".join(lines)


def _fmt_vulnerability(v: dict) -> str:
    lines = [f"[Vulnerability] {v.get('vulnerability_external_id', '?')}"]
    lines.append(f"  ID: {v.get('vulnerability_id', 'N/A')}")
    if v.get("vulnerability_description"):
        lines.append(f"  Description: {v['vulnerability_description'][:400]}")
    if v.get("vulnerability_cvss_v31") is not None:
        lines.append(f"  CVSS v3.1: {v['vulnerability_cvss_v31']}")
    if v.get("vulnerability_vuln_status"):
        lines.append(f"  Status: {v['vulnerability_vuln_status']}")
    if v.get("vulnerability_published"):
        lines.append(f"  Published: {v['vulnerability_published']}")
    if v.get("vulnerability_cisa_vulnerability_name"):
        lines.append(f"  CISA name: {v['vulnerability_cisa_vulnerability_name']}")
    if v.get("vulnerability_remediation"):
        lines.append(f"  Remediation: {v['vulnerability_remediation'][:300]}")
    return "\n".join(lines)


def _collect_attack_pattern_ids(raw: object) -> list[str]:
    """Compact ATT&CK / pattern ids from a list of strings or objects."""
    ids: list[str] = []
    seen: set[str] = set()
    if not isinstance(raw, list):
        return ids
    for item in raw:
        value = ""
        if isinstance(item, str):
            value = item.strip()
        elif isinstance(item, dict):
            value = str(
                item.get("attack_pattern_external_id") or item.get("external_id") or item.get("attack_pattern_id") or ""
            ).strip()
        if value and value not in seen:
            seen.add(value)
            ids.append(value)
    return ids


def _fmt_injector_contract(c: dict) -> str:
    label = (c.get("injector_contract_labels") or {}).get("en", "Unnamed contract")
    lines = [f"[InjectorContract] {label}"]
    lines.append(f"  ID: {c.get('injector_contract_id', 'N/A')}")
    payload = c.get("injector_contract_payload")
    if isinstance(payload, dict):
        lines.append(f"  PayloadID: {payload.get('payload_id', 'N/A')}")
        pname = payload.get("payload_name")
        if pname:
            lines.append(f"  PayloadName: {pname}")
        executor = payload.get("command_executor") or payload.get("payload_executor")
        if executor:
            lines.append(f"  Executor: {executor}")
        cleanup = _fmt_cleanup_line(payload, "payload", runs_a_command="payload_cleanup_command" in payload)
        if cleanup:
            lines.append(cleanup)
    payload_based = _is_payload_based_contract(c)
    lines.append(_KIND_PAYLOAD if payload_based else _KIND_NATIVE)
    if c.get("injector_contract_platforms"):
        lines.append(f"  Platforms: {', '.join(c['injector_contract_platforms'])}")
    if c.get("injector_contract_payload_type"):
        lines.append(f"  Payload type: {c['injector_contract_payload_type']}")
    if c.get("injector_contract_injector_type"):
        lines.append(f"  Injector type: {c['injector_contract_injector_type']}")
    if c.get("injector_name"):
        lines.append(f"  Injector: {c['injector_name']}")
    attack_ids = _collect_attack_pattern_ids(c.get("injector_contract_attack_patterns_external_id"))
    for extra in _collect_attack_pattern_ids(c.get("injector_contract_attack_patterns")):
        if extra not in attack_ids:
            attack_ids.append(extra)
    if attack_ids:
        lines.append(f"  ATT&CK: {', '.join(attack_ids)}")
    if c.get("injector_contract_atomic_testing"):
        lines.append("  Atomic testing: Yes")
    # Producible finding types (the "providing" set). Present when the search /
    # get response carries it. Empty list: payload-based is a FORK CANDIDATE
    # (duplicate + parsers on the copy); native injectors cannot be duplicated.
    providing = c.get("injector_contract_providing")
    if isinstance(providing, list):
        if providing:
            lines.append(f"  Produces findings: {', '.join(str(p) for p in providing)}")
        else:
            lines.append(_PRODUCES_NONE_FORK if payload_based else _PRODUCES_NONE_NATIVE)
    lines.extend(_fmt_contract_fields(c.get("injector_contract_content")))
    return "\n".join(lines)


# Input fields of a contract, as ``injector_contract_content`` (a JSON string)
# declares them: an agent builds valid inject content from this list instead
# of reading the injector's source code.
_CONTRACT_FIELDS_MAX = 40
_CONTRACT_CHOICES_MAX = 25
_CONTRACT_VALUE_CHARS = 200


def _contract_value(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return clip_text(text, _CONTRACT_VALUE_CHARS)


def _contract_choices(choices: Any) -> list[str]:
    """``value (label)`` items of a select (a map) or a choice list."""
    items: list[str] = []
    if isinstance(choices, dict):
        for value, label in choices.items():
            items.append(f"{value} ({label})" if label not in (None, "", value) else str(value))
    elif isinstance(choices, list):
        for choice in choices:
            if isinstance(choice, dict):
                value = choice.get("value", choice.get("key"))
                label = choice.get("label")
                items.append(f"{value} ({label})" if label not in (None, "", value) else str(value))
            else:
                items.append(str(choice))
    return items


def _contract_condition(fields: Any, values: Any) -> str:
    """``when target_selector = assets`` from the condition fields and values."""
    keys = [str(k) for k in fields] if isinstance(fields, list) else []
    parts: list[str] = []
    for key in keys:
        if isinstance(values, dict) and key in values:
            parts.append(f"{key} = {_contract_value(values[key])}")
        else:
            parts.append(f"{key} set")
    if not keys and values:
        parts.append(_contract_value(values))
    return " and ".join(parts)


def _fmt_contract_fields(content: Any) -> list[str]:
    """Lines listing the input fields of a contract's ``injector_contract_content``.

    One line per field: key, type, label, mandatory or read-only, cardinality,
    default, choices, linked fields and the visibility / mandatory conditions.
    Absent or malformed content adds no line.
    """
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except (TypeError, ValueError):
            return []
    if not isinstance(content, dict) or not isinstance(content.get("fields"), list):
        return []
    fields = [f for f in content["fields"] if isinstance(f, dict) and f.get("key")]
    if not fields:
        return []
    lines = [f"  Input fields ({len(fields)}; inject_content keys, mandatory ones marked):"]
    for field in fields[:_CONTRACT_FIELDS_MAX]:
        head = f"    - {field['key']} [{field.get('type', '?')}]"
        label = field.get("label")
        if label and label != field["key"]:
            head += f" {_contract_value(label)}"
        flags = []
        if field.get("mandatory"):
            flags.append("mandatory")
        if field.get("readOnly"):
            flags.append("read-only")
        if field.get("cardinality"):
            flags.append(f"cardinality {field['cardinality']}")
        if flags:
            head += f" ({', '.join(flags)})"
        lines.append(head)
        if field["key"] == "expectations":
            available = field.get("availableExpectations") or field.get("predefinedExpectations") or []
            types = [
                str(e.get("expectation_type")) for e in available if isinstance(e, dict) and e.get("expectation_type")
            ]
            if types:
                lines.append(f"        expectations offered: {', '.join(types)}")
            continue
        default = field.get("defaultValue")
        if default not in (None, "", [], {}):
            lines.append(f"        default: {_contract_value(default)}")
        choices = _contract_choices(field.get("choices"))
        if choices:
            shown = ", ".join(choices[:_CONTRACT_CHOICES_MAX])
            more = len(choices) - _CONTRACT_CHOICES_MAX
            if more > 0:
                shown += f" (+{more} more)"
            lines.append(f"        choices: {shown}")
        linked = [
            str(lf.get("key")) for lf in field.get("linkedFields") or [] if isinstance(lf, dict) and lf.get("key")
        ]
        if linked:
            lines.append(f"        linked to: {', '.join(linked)}")
        visible = _contract_condition(field.get("visibleConditionFields"), field.get("visibleConditionValues"))
        if visible:
            lines.append(f"        shown when: {visible}")
        required_when = _contract_condition(
            field.get("mandatoryConditionFields"), field.get("mandatoryConditionValues")
        )
        if required_when:
            lines.append(f"        mandatory when: {required_when}")
        groups = field.get("mandatoryGroups")
        if isinstance(groups, list) and groups:
            lines.append(f"        one of mandatory with: {', '.join(str(g) for g in groups)}")
    hidden = len(fields) - _CONTRACT_FIELDS_MAX
    if hidden > 0:
        lines.append(f"    ... {hidden} more field(s) not shown")
    return lines


#: Characters of a command, cleanup or description a list line shows before
#: its cut marker.
_LIST_TEXT_CHARS = 300
#: Characters a detailed single-object read (get_openaev_payload, threat
#: arsenal get) shows of the same fields: whole in practice, bounded with the
#: cut marker (xtm-one #5943).
_DETAILED_TEXT_CHARS = 8000


def _payload_read_call(record: dict[str, Any]) -> str:
    """The call that returns a payload's fields whole, named in a cut marker."""
    payload = record.get("action_payload")
    payload_id = record.get("payload_id") or (payload.get("payload_id") if isinstance(payload, dict) else None)
    call = "manage_openaev_payload action=get"
    return f"{call} payload_id={payload_id}" if payload_id else call


def _clip_field(value: Any, record: dict[str, Any], *, detailed: bool) -> str:
    """*value* whole, or cut with the standard marker naming the full read (xtm-one #5943).

    A command or cleanup the agent may write back (a payload update replaces
    ``command_content`` whole) never ends cut without saying so: the list form
    keeps a short head, the detailed read shows the text in full up to a large
    cap, and either cut names ``manage_openaev_payload action=get``.
    """
    limit = _DETAILED_TEXT_CHARS if detailed else _LIST_TEXT_CHARS
    return clip_text(str(value), limit, _payload_read_call(record))


def _fmt_cleanup_line(
    record: dict[str, Any], prefix: str, *, runs_a_command: bool, detailed: bool = False
) -> str | None:
    """The ``Cleanup:`` line of a payload (prefix ``payload``) or action (``action``).

    A cleanup command shows its executor and the command, whole on a detailed
    read and cut with a marker in a list (xtm-one #5943); an empty or null one
    on a command reads ``none``. A field the API did not return is unknown,
    never ``none`` (xtm-one #4651, after #3116): an agent decides on this line
    whether a destructive command leaves its target clean.
    """
    key = f"{prefix}_cleanup_command"
    command = str(record.get(key) or "").strip()
    if command:
        executor = record.get(f"{prefix}_cleanup_executor") or "?"
        return f"  Cleanup: {executor}: {_clip_field(command, record, detailed=detailed)}"
    if not runs_a_command:
        return None
    if key in record:
        return "  Cleanup: none"
    return "  Cleanup: unknown - not returned by this read; read the payload with get_openaev_payload."


def _fmt_prerequisite_lines(prerequisites: Any, record: dict[str, Any]) -> list[str]:
    """One line per prerequisite: executor, get command, check command (detailed reads only)."""
    if not isinstance(prerequisites, list) or not prerequisites:
        return []
    lines = ["  Prerequisites:"]
    for pre in prerequisites:
        if not isinstance(pre, dict):
            continue
        parts = [str(pre.get("executor") or "?")]
        if pre.get("get_command"):
            parts.append(f"get: {_clip_field(pre['get_command'], record, detailed=True)}")
        if pre.get("check_command"):
            parts.append(f"check: {_clip_field(pre['check_command'], record, detailed=True)}")
        lines.append("    - " + "; ".join(parts))
    return lines


def _fmt_argument_lines(arguments: Any) -> list[str]:
    """One line per argument: key, type and default value."""
    if not isinstance(arguments, list) or not arguments:
        return []
    lines = ["  Arguments:"]
    for arg in arguments:
        if not isinstance(arg, dict):
            continue
        line = f"    - {arg.get('key', '?')} ({arg.get('type', '?')})"
        if arg.get("default_value") not in (None, ""):
            line += f", default: {arg['default_value']}"
        lines.append(line)
    return lines


def _fmt_payload(p: dict[str, Any], base_url: str = "", *, detailed: bool = False) -> str:
    """Format a payload; *detailed* (the ``get`` read) adds prerequisites and arguments.

    The ``Cleanup:`` line is on every command payload, in the list form too.
    The detailed read shows the description, command and cleanup whole; the
    list form cuts them with the marker naming the full read (xtm-one #5943).
    """
    payload_id = p.get("payload_id", "N/A")
    lines = [f"[Payload] {p.get('payload_name', '?')}"]
    lines.append(f"  ID: {payload_id}")
    link = _aev_link(base_url, "payload", payload_id)
    if link:
        lines.append(link)
    lines.append(f"  Type: {p.get('payload_type', 'N/A')}")
    if p.get("payload_description"):
        lines.append(f"  Description: {_clip_field(p['payload_description'], p, detailed=detailed)}")
    if p.get("payload_platforms"):
        lines.append(f"  Platforms: {', '.join(p['payload_platforms'])}")
    if p.get("command_executor"):
        lines.append(f"  Executor: {p['command_executor']}")
    if p.get("command_content"):
        lines.append(f"  Command: {_clip_field(p['command_content'], p, detailed=detailed)}")
    runs_a_command = p.get("payload_type") == "Command" or "command_content" in p
    cleanup = _fmt_cleanup_line(p, "payload", runs_a_command=runs_a_command, detailed=detailed)
    if cleanup:
        lines.append(cleanup)
    if detailed:
        lines.extend(_fmt_prerequisite_lines(p.get("payload_prerequisites"), p))
        lines.extend(_fmt_argument_lines(p.get("payload_arguments")))
    if p.get("payload_status"):
        lines.append(f"  Status: {p['payload_status']}")
    return "\n".join(lines)


# OpenAEV ExecutionStatus: only these close an execution (isClosed(), plus the
# legacy SUCCESS alias of EXECUTED). DRAFT, QUEUING, EXECUTING and PENDING are
# set before or during a run, so the presence of a status never means it ran.
_INJECT_STATUSES_EXECUTED = frozenset(
    {"EXECUTED", "SUCCESS", "ERROR", "PARTIAL", "MAYBE_PREVENTED", "MAYBE_PARTIAL_PREVENTED"}
)
_INJECT_STATUSES_IN_PROGRESS = frozenset({"QUEUING", "EXECUTING", "PENDING"})


def _inject_row_status_name(row: dict[str, Any]) -> str:
    status = row.get("inject_status")
    if isinstance(status, dict):
        status = status.get("status_name")
    return str(status or "").strip().upper()


def _inject_row_state(row: dict[str, Any]) -> str:
    """Classify an inject result row: ``executed``, ``in_progress`` or ``not_executed``.

    Executed means a closed execution status (xtm-one #2238). A disabled
    inject, a DRAFT or a null status never sent has not run; a queued,
    executing or pending one (or one sent with no closed status) may still
    produce results.
    """
    name = _inject_row_status_name(row)
    if name in _INJECT_STATUSES_EXECUTED:
        return "executed"
    if row.get("inject_enabled") is False:
        return "not_executed"
    if name in _INJECT_STATUSES_IN_PROGRESS:
        return "in_progress"
    if name in ("", "DRAFT"):
        return "in_progress" if row.get("inject_sent_at") else "not_executed"
    return "in_progress"


def _inject_row_executed(row: dict[str, Any]) -> bool:
    """Whether an inject result row has run: its status closes an execution."""
    return _inject_row_state(row) == "executed"


def _no_expectation_results_message(executed: bool | None) -> str:
    """Name which case an empty expectation result is, when the caller knows.

    An inject that has executed and still carries no result row declares no
    expectations (it can only produce findings): waiting does not help. One
    that has not executed may still produce results.
    """
    if executed is True:
        return (
            "No expectation results: the inject has executed and declares no "
            "expectations, so none will come (findings only). Its execution "
            "measures nothing about the security posture."
        )
    if executed is False:
        return "No expectation results yet: the inject has not executed. Read again after it runs."
    return (
        "No expectation results. Either the inject has not executed yet, or it "
        "declares no expectations - in which case its execution measures "
        "nothing about the security posture."
    )


def _simulation_no_results_message(subject: str, rows: Any, rows_err: str | None) -> str:
    """Explain an empty simulation result from its inject result rows.

    ``rows`` is the ``/api/exercises/{id}/injects/results`` answer. Each inject
    is either executed with no expectation (findings only) or not executed
    yet, so the caller knows whether to wait or to stop looking. A draft,
    disabled or never sent inject is counted as not executed, never as
    executed (xtm-one #2238).
    """
    head = f"No expectation results for {subject}." if subject else "No expectation results."
    if rows_err or not isinstance(rows, list):
        detail = f" (inject statuses not read: {rows_err})" if rows_err else ""
        return (
            f"{head} Either its injects have not executed yet, or they declare no expectations (findings only).{detail}"
        )
    injects = [r for r in rows if isinstance(r, dict)]
    if not injects:
        return f"{head} The simulation has no inject."
    states = [(r, _inject_row_state(r)) for r in injects]
    executed = [r for r, s in states if s == "executed"]
    running = [r for r, s in states if s == "in_progress"]
    not_run = [r for r, s in states if s == "not_executed"]
    lines = [head]
    if executed:
        lines.append(
            f"  {len(executed)} inject(s) executed and declare no expectations, so "
            "no result will come for them (findings only); they measure nothing "
            "about the security posture."
        )
    if running:
        lines.append(f"  {len(running)} inject(s) in progress (queued, executing or pending): results may still come.")
    if not_run:
        lines.append(
            f"  {len(not_run)} inject(s) not executed (draft, disabled or never sent): "
            "nothing ran, so nothing was measured; no result comes for them until "
            "they are enabled and run."
        )
    for row, state in states[:SIMULATION_INJECT_ROWS]:
        title = row.get("inject_title") or row.get("inject_id") or "?"
        status = _inject_row_status_name(row) or "no status"
        if state == "executed":
            label = f"executed ({status}), no expectations"
        elif state == "in_progress":
            label = f"in progress ({status})"
        else:
            disabled = ", disabled" if row.get("inject_enabled") is False else ""
            label = f"not executed ({status}{disabled})"
        lines.append(f"    {title} (id: {row.get('inject_id', '?')}): {label}")
    if len(injects) > SIMULATION_INJECT_ROWS:
        lines.append(f"    {len(injects) - SIMULATION_INJECT_ROWS} more not shown")
    return "\n".join(lines)


async def simulation_results_answer(api: Any, base_url: str, headers: dict[str, str], exercise_id: str) -> str:
    """Answer a simulation's expectation results, naming why one is empty.

    ``api`` is the calling module's ``_api`` (tests patch it per module). An
    empty result reads the inject result rows once, so the answer says which
    injects executed with no expectation and which have not run yet.
    """
    resp, err = await api(
        base_url,
        headers,
        "get",
        f"/api/exercises/{exercise_id}/results",
        "get simulation results",
    )
    if err:
        return err
    subject = f"simulation {exercise_id}"
    results = resp.json()
    if isinstance(results, list) and results:
        from .expectation_coverage import unmeasurable_results_line

        answer = _fmt_expectation_results_by_type(results, subject=subject)
        # #6665: an expectation nothing registered can score expires as failed and proves nothing.
        unmeasurable = await unmeasurable_results_line(api, base_url, headers, exercise_id)
        return f"{answer}\n{unmeasurable}" if unmeasurable else answer
    rows_resp, rows_err = await api(
        base_url,
        headers,
        "get",
        f"/api/exercises/{exercise_id}/injects/results",
        "inject results",
    )
    rows = rows_resp.json() if rows_resp is not None and not rows_err else None
    return _simulation_no_results_message(subject, rows, rows_err)


def expectation_meanings(results: Any) -> dict[str, str]:
    """What SUCCESS and FAILED mean, for each expectation family *results* carry."""
    families = [
        expectation_result_type(str(entry.get("type") or ""))
        for entry in (results if isinstance(results, list) else [])
        if isinstance(entry, dict)
    ]
    return {family: _EXPECTATION_MEANING[family] for family in families if family in _EXPECTATION_MEANING}


def _fmt_expectation_results_by_type(
    results: Any, *, subject: str = "", executed: bool | None = None, meanings: bool = True
) -> str:
    """Render ``List<ExpectationResultsByType>`` with its semantics attached.

    This is the shape returned by the simulation-results endpoints and carried
    on every inject result row: ``{type, avgResult, distribution:[{id,label,
    value}]}`` (camelCase - unlike the snake_case entity fields).

    Two counting rules are surfaced explicitly because they are the classic
    source of wrong conclusions:

    * ``avgResult`` averages only rows that already have a score, so PENDING
      rows are EXCLUDED. One success plus ninety-nine pending averages to
      SUCCESS.
    * the success rate divides by every row INCLUDING pending, so it can be far
      lower than ``avgResult`` suggests.

    ``meanings=False`` leaves the ``Meaning:`` lines out, for a caller that
    renders many injects and states them once (:func:`expectation_meanings`).
    """
    if not isinstance(results, list) or not results:
        return _no_expectation_results_message(executed)

    lines: list[str] = []
    if subject:
        lines.append(f"Expectation results for {subject}:")
    for entry in results:
        if not isinstance(entry, dict):
            continue
        family = expectation_result_type(str(entry.get("type") or ""))
        status = str(entry.get("avgResult") or "UNKNOWN").upper()
        label = expectation_label(family, status)
        distribution = entry.get("distribution") or []
        counts: dict[str, int] = {}
        for bucket in distribution:
            if isinstance(bucket, dict):
                counts[str(bucket.get("id", "")).upper()] = int(bucket.get("value") or 0)
        success = counts.get("SUCCESS", 0)
        pending = counts.get("PENDING", 0)
        partial = counts.get("PARTIAL", 0)
        failed = counts.get("FAILED", 0)
        total = success + pending + partial + failed

        lines.append("")
        lines.append(f"[{family}] {status} - {label}")
        if total:
            lines.append(
                f"  Targets: {success} success, {failed} failed, {partial} partial, {pending} pending (of {total})"
            )
            rate = (success / total) * 100 if total else 0.0
            lines.append(f"  Success rate: {rate:.0f}% (pending counted as not-yet-successful)")
        elif status == "UNKNOWN":
            lines.append(
                "  This expectation type is declared on the inject but has no "
                "result rows yet - it has most likely not been executed."
            )
        if meanings:
            lines.append(f"  Meaning: {_EXPECTATION_MEANING.get(family, '')}")
        if pending and status in ("SUCCESS", "PARTIAL"):
            lines.append(
                f"  Caution: {pending} target(s) are still PENDING and are NOT "
                "included in the average above, so this verdict can still change."
            )
    return "\n".join(lines).strip()


def _fmt_expectation_row(e: dict) -> str:
    """Render one expectation row (``InjectExpectationOutput``).

    Surfaces the three things that decide how the row must be read: the
    hierarchy level (agent / asset / asset group / player / team), the
    validation mode behind ``inject_expectation_group``, and the per-source
    results - including sources that answered ``Expired``, which means "this
    platform never reported", not "this platform said no".
    """
    exp_type = str(e.get("inject_expectation_type") or "?").upper()
    status = str(e.get("inject_expectation_status") or "UNKNOWN").upper()
    label = expectation_label(exp_type, status)
    lines = [f"[{exp_type}] {status} - {label}"]
    lines.append(f"  ID: {e.get('inject_expectation_id', 'N/A')}")
    if e.get("inject_expectation_name"):
        lines.append(f"  Name: {e['inject_expectation_name']}")

    # Level is encoded by which target field is set, not by an explicit column.
    if e.get("inject_expectation_agent"):
        level = "agent (leaf - written directly by collectors)"
    elif e.get("inject_expectation_asset"):
        level = "asset (derived from its agents unless the asset is agentless)"
    elif e.get("inject_expectation_asset_group"):
        level = "asset group (always derived - cannot be validated directly)"
    elif e.get("inject_expectation_user"):
        level = "player (leaf)"
    elif e.get("inject_expectation_team"):
        level = "team (derived from its players)"
    else:
        level = "unattributed"
    lines.append(f"  Level: {level}")

    score = e.get("inject_expectation_score")
    expected = e.get("inject_expectation_expected_score")
    if score is None:
        lines.append(
            f"  Score: not scored yet (expected {expected}) - PENDING means the "
            "collection window is still open, NOT that the control failed"
        )
    else:
        lines.append(f"  Score: {score} / expected {expected} (SUCCESS needs score >= expected)")

    if e.get("inject_expectation_group") is not None:
        mode = "at least one target must validate" if e.get("inject_expectation_group") else "all targets must validate"
        lines.append(f"  Validation mode: {mode}")

    platforms = e.get("inject_expectation_expected_security_platforms") or []
    if platforms:
        lines.append(f"  Expected security platforms: {', '.join(str(p) for p in platforms)}")

    results = e.get("inject_expectation_results") or []
    if results:
        lines.append(f"  Per-source results ({len(results)}):")
        expired = 0
        unanswered = 0
        for r in results:
            if not isinstance(r, dict):
                continue
            text = r.get("result")
            src = r.get("sourceName") or r.get("sourceId") or "?"
            platform = r.get("sourcePlatform")
            suffix = f" [{platform}]" if platform else ""
            if not text:
                unanswered += 1
                lines.append(f"    - {src}{suffix}: no answer yet")
                continue
            if str(text) == EXPECTATION_EXPIRED_RESULT:
                expired += 1
            lines.append(f"    - {src}{suffix}: {text}")
        if expired:
            lines.append(
                f"  Note: {expired} source(s) reported 'Expired' - they never "
                "answered within the collection window. The platform then closed "
                "the expectation with the type's default verdict (failure for "
                "detection/prevention/human, 'Not vulnerable' for vulnerability), "
                "so this is an absence of evidence, not a measured result."
            )
        if unanswered:
            lines.append(
                f"  Note: {unanswered} expected source(s) have not answered yet, "
                "which is why the row can still be PENDING."
            )
        if len(results) > 1:
            lines.append(
                "  Note: across sources the HIGHEST result wins - one product "
                "detecting is enough for SUCCESS even if the others missed it."
            )
    traces = e.get("inject_expectation_traces") or []
    if traces:
        lines.append(f"  Alert evidence (traces): {len(traces)}")
    return "\n".join(lines)


def _fmt_arsenal_state(a: dict) -> list[str]:
    """The status and revocation lines of an arsenal action (xtm-one #6468).

    The status is ``action_status`` on the full output and ``payload_status`` on
    a search row. ``action_payload_revoked`` comes with a search row and is added
    to a ``get`` by ``payload_revocation.with_revocation``, ``None`` when unread.
    """
    payload = a.get("action_payload")
    status = a.get("action_status") or (payload.get("payload_status") if isinstance(payload, dict) else None)
    lines = [f"  Status: {status}"] if status else []
    if a.get("action_payload_revoked"):
        by = " by the Filigran catalogue" if a.get("action_payload_revoked_by_catalogue") else ""
        reason = a.get("action_payload_revocation_reason")
        lines.append(
            f"  REVOKED: do not use. OpenAEV refuses to run it; revoked{by}"
            + (f", reason: {reason}" if reason else ".")
        )
    elif "action_payload_revoked" in a and _is_payload_based_contract(a):
        lines.append(
            "  Revoked: unknown - OpenAEV did not return it."
            if a["action_payload_revoked"] is None
            else "  Revoked: no"
        )
    return lines


def _fmt_arsenal_action(a: dict, base_url: str = "", *, detailed: bool = False) -> str:
    """Format a Threat Arsenal action (``ThreatArsenalAction*`` outputs)."""
    labels = a.get("action_labels")
    if isinstance(labels, dict):
        name = labels.get("en") or next(iter(labels.values()), None) or "?"
    else:
        name = a.get("action_name") or (a.get("injector_contract_labels") or {}).get("en") or "?"
    action_id = a.get("injector_contract_id") or a.get("action_id") or "N/A"
    lines = [f"[Action] {name}"]
    lines.append(f"  action_id: {action_id}")
    payload = a.get("action_payload")
    if isinstance(payload, dict):
        pid = payload.get("payload_id")
        ptype = payload.get("payload_type")
        lines.append(f"  Payload: {payload.get('payload_name', '?')} [{ptype}] (id: {pid})")
        link = _aev_link(base_url, "payload", pid)
        if link:
            lines.append(link)
    payload_based = _is_payload_based_contract(a)
    lines.append(_KIND_PAYLOAD if payload_based else _KIND_NATIVE)
    lines.extend(_fmt_arsenal_state(a))
    if detailed:
        runs_a_command = "command_content" in a or (
            isinstance(payload, dict) and payload.get("payload_type") == "Command"
        )
        command = a.get("command_content") or (payload.get("command_content") if isinstance(payload, dict) else None)
        if command:
            # The command the action runs, whole (xtm-one #5943): the arsenal
            # get is a detailed read, and a repair rewrites this text.
            executor = a.get("command_executor") or (
                payload.get("command_executor") if isinstance(payload, dict) else None
            )
            if executor:
                lines.append(f"  Executor: {executor}")
            lines.append(f"  Command: {_clip_field(command, a, detailed=True)}")
        cleanup = _fmt_cleanup_line(a, "action", runs_a_command=runs_a_command, detailed=True)
        if cleanup is None and isinstance(payload, dict):
            cleanup = _fmt_cleanup_line(payload, "payload", runs_a_command=False, detailed=True)
        if cleanup:
            lines.append(cleanup)
        lines.extend(_fmt_prerequisite_lines(a.get("action_prerequisites"), a))
        lines.extend(_fmt_argument_lines(a.get("action_arguments")))
    if a.get("action_injector_type"):
        lines.append(f"  Injector: {a['action_injector_type']}")
    platforms = a.get("action_platforms") or []
    if platforms:
        lines.append(f"  Platforms: {', '.join(str(p) for p in platforms)}")
    expectations = a.get("action_expectations") or []
    if expectations:
        families = sorted({expectation_result_type(str(x)) for x in expectations})
        lines.append(f"  Measures: {', '.join(families)}")
    elif detailed and "action_expectations" not in a:
        # An absent field is unknown, never "nothing" (xtm-one #3116).
        lines.append(
            "  Measures: unknown - the expectations were not returned; read the action back with action='get'."
        )
    elif detailed:
        lines.append(
            "  Measures: nothing - this action declares no expectations, so "
            "executing it proves nothing about the security controls."
        )
    if a.get("action_author_name"):
        lines.append(f"  Author: {a['action_author_name']} ({a.get('action_author_type', '?')})")
    # Producible finding/output types (action_providing on the FULL 'get' output).
    # Empty list: payload-based is a FORK CANDIDATE; native injectors cannot be
    # duplicated - reuse the id.
    providing = a.get("action_providing")
    if isinstance(providing, list):
        if providing:
            lines.append(f"  Produces findings: {', '.join(str(p) for p in providing)}")
        elif detailed:
            lines.append(_PRODUCES_NONE_FORK if payload_based else _PRODUCES_NONE_NATIVE)
    if detailed:
        domains = a.get("action_domains_ids") or []
        if domains:
            lines.append(f"  Domain IDs: {', '.join(sorted(str(d) for d in domains))}")
        attack_patterns = a.get("action_attack_patterns_ids") or []
        if attack_patterns:
            lines.append(f"  Attack pattern IDs: {len(attack_patterns)}")
        if action_id != "N/A":
            lines.append(
                "  Input fields (keys, types, choices, defaults, conditions): "
                f"get_openaev_injector_contract(contract_id='{action_id}')"
            )
    return "\n".join(lines)


def _fmt_reporting(r: dict) -> str:
    """Format a reporting template (``/api/reportings``)."""
    lines = [f"[Reporting] {r.get('reporting_name', '?')}"]
    lines.append(f"  ID: {r.get('reporting_id', 'N/A')}")
    ctx_type = r.get("reporting_context_type")
    if ctx_type:
        ctx = f"  Subject: {ctx_type}"
        if r.get("reporting_context_id"):
            ctx += f" ({r['reporting_context_id']})"
        lines.append(ctx)
    if r.get("reporting_description"):
        lines.append(f"  Description: {r['reporting_description'][:300]}")
    if r.get("reporting_default_format"):
        lines.append(f"  Default format: {r['reporting_default_format']}")
    if r.get("reporting_time_range"):
        lines.append(f"  Time range: {r['reporting_time_range']}")
    modules = r.get("reporting_modules") or []
    if modules:
        types = [m.get("module_type", "?") if isinstance(m, dict) else str(m) for m in modules]
        lines.append(f"  Modules ({len(types)}): {', '.join(types)}")
    schedules = r.get("reporting_schedules") or []
    if schedules:
        lines.append(f"  Schedules: {len(schedules)}")
    return "\n".join(lines)


def _fmt_reporting_generation(g: dict) -> str:
    """Format one reporting generation (a rendered report run)."""
    gen_id = g.get("reporting_generation_id", "N/A")
    status = g.get("reporting_generation_status", "?")
    lines = [f"[Generation] {gen_id} - {status}"]
    if g.get("reporting_generation_format"):
        lines.append(f"  Format: {g['reporting_generation_format']}")
    if g.get("reporting_generation_trigger"):
        lines.append(f"  Trigger: {g['reporting_generation_trigger']}")
    if g.get("reporting_generation_created_at"):
        lines.append(f"  Created: {g['reporting_generation_created_at']}")
    if g.get("reporting_generation_completed_at"):
        lines.append(f"  Completed: {g['reporting_generation_completed_at']}")
    if g.get("reporting_generation_error"):
        lines.append(f"  Error: {str(g['reporting_generation_error'])[:300]}")
    if status == "SUCCESS":
        lines.append(f"  Download: use action='download' with generation_id={gen_id}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Tool builder
# ---------------------------------------------------------------------------


__all__ = [
    "ASSET_GROUP_MEMBERS_MAX",
    "COMMAND_EXECUTORS",
    "EXPECTATION_EXPIRED_RESULT",
    "EXPECTATION_RESULT_TYPES",
    "EXPECTATION_STATUSES",
    "EXPECTATION_TYPES",
    "FILTER_MODES",
    "FILTER_OPERATORS",
    "JSON_READ_CHARS",
    "PAYLOAD_EXPECTATION_TYPES",
    "PAYLOAD_TYPES",
    "PLATFORMS",
    "REPORTING_CONTEXT_TYPES",
    "REPORTING_FORMATS",
    "REPORTING_GENERATION_STATUSES",
    "REPORTING_MODULE_TYPES",
    "REPORTING_SCHEDULE_PERIODS",
    "REPORTING_TIME_RANGES",
    "SCENARIO_CATEGORIES",
    "SCENARIO_MAIN_FOCUS",
    "SCENARIO_SEVERITIES",
    "SECURITY_PLATFORM_TYPES",
    "TECHNICAL_EXPECTATION_TYPES",
    "_AEV_UI_PATHS",
    "_JWT_PROACTIVE_REFRESH_SKEW_SECONDS",
    "_PROVIDER",
    "OpenAEVHeaders",
    "PersistFileFn",
    "PlatformCapabilities",
    "TenantScope",
    "_RefreshableHeaders",
    "_aev_link",
    "_annotate_not_found",
    "_assets_carry_tags",
    "_bearer_seconds_remaining",
    "_contains_filter",
    "_ensure_fresh_token",
    "_fmt_arsenal_action",
    "_fmt_asset",
    "_fmt_asset_group",
    "_fmt_attack_pattern",
    "_fmt_expectation_results_by_type",
    "_fmt_expectation_row",
    "_fmt_finding",
    "_fmt_injector_contract",
    "_fmt_payload",
    "_fmt_player",
    "_fmt_reporting",
    "_fmt_reporting_generation",
    "_fmt_scenario",
    "_fmt_team",
    "_fmt_vulnerability",
    "_headers",
    "_multi_contains_filter",
    "_normalize_filter_group",
    "_openaev_tag_names",
    "_require_response",
    "_scope_path",
    "_search_body",
    "_tenant_path",
    "_validate_filter_group",
    "_with_scope_hint",
    "asset_group_member_ids_lines",
    "delete_with_read_back",
    "describe_filter_group",
    "expectation_label",
    "expectation_meanings",
    "expectation_result_type",
    "fmt_asset_group_members",
    "inject_carries_relations",
    "inject_targets_line",
    "is_not_found_error",
    "json_answer",
    "logger",
    "mirror_content_targets",
    "scoped_safe_request",
    "stored_targets_line",
    "write_outcome_unknown",
]
