# SPDX-License-Identifier: Apache-2.0

"""OpenAEV atomic testing + payload management tools.

* ``manage_openaev_atomic_testing`` - one-off inject tests: search/get/create/
  update/delete and launch/relaunch/stop/duplicate (``AtomicTestingApi``).
  Launch and relaunch EXECUTE against the targeted assets; stop ends a
  running test (``POST /api/atomic-testings/{id}/stop``).
* ``manage_openaev_payload`` - payload management gaps: list/get/update/delete/
  duplicate/upsert (``PayloadApi``). Payload creation with injector-contract
  polling stays in the core ``create_openaev_payload`` tool.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects

from ._common import (
    FINDINGS_KEPT_AS_HISTORY,
    _api,
    _inject_row_status_name,
    _normalize_output_parsers,
    _relation_ids,
    _search_body,
    delete_with_read_back,
    inject_content_expectations_refusal,
    inject_targets_line,
    json_answer,
    mirror_content_targets,
    stored_targets_line,
)
from .copy_naming import NAMING_RULE, PURPOSE_PARAM, copy_answer, json_of, names_of, rename_copy
from .payload_revocation import revoked_action_refusal
from .read_scope import area_scope, count_text, with_scope
from .run_lists import ATOMIC_STATUSES, empty_list, list_header, newest_first, read_status, status_filter
from .threat_arsenal import _normalize_carried_output_parsers

logger = logging.getLogger(__name__)

_SOURCE = "integration:openaev"

# OpenAEV parses a recurrence with cron-utils CronType.SPRING53 (6 fields,
# seconds first, no year) or as an ISO 8601 period, and computes the next run
# in UTC (CronService.getNextOccurrence). PUT /recurrence stores any non-blank
# string, so a 5-field Unix or 7-field Quartz expression is saved and never
# fires: it is refused here before the write (xtm-one #242).
_SPRING_CRON_FIELDS = 6


def recurrence_refusal(recurrence: str) -> str | None:
    """Why OpenAEV would never fire ``recurrence``, or None when it is usable."""
    value = recurrence.strip()
    if value.startswith(("P", "@")):
        return None
    fields = value.split()
    if len(fields) == _SPRING_CRON_FIELDS:
        return None
    shape = {5: "a 5-field Unix cron", 7: "a 7-field Quartz cron"}.get(len(fields), f"{len(fields)} field(s)")
    return (
        f"Refused: recurrence '{value}' is {shape}. OpenAEV stores it without "
        "error but never fires it. Send a 6-field Spring cron, seconds first "
        "(sec min hour day-of-month month day-of-week, e.g. '0 0 2 * * *' for "
        "every day at 02:00 UTC), or an ISO 8601 period such as 'P1D'. The "
        "schedule is evaluated in UTC. Nothing was written."
    )


def recurrence_answer(inject_id: str, recurrence: str, start: str, end: str) -> str:
    """What the recurrence call stored, and what it cleared."""
    cleared = [
        name
        for name, value in (("recurrence", recurrence), ("recurrence_start", start), ("recurrence_end", end))
        if not value
    ]
    if not recurrence:
        head = f"Cleared the schedule of atomic test {inject_id}: no recurrence was sent."
    else:
        head = f"Set the recurrence of atomic test {inject_id} to '{recurrence}' (UTC)"
        head += f", start {start}" if start else ""
        head += f", end {end}" if end else ""
        head += "."
    if cleared:
        head += (
            " The call replaces the three fields together; cleared: "
            + ", ".join(cleared)
            + ". Send all three to keep a field."
        )
    return (
        head + " Every scheduled run is a relaunch: previous results are archived, "
        "new expectations are created for all targets and the atomic test gets "
        "a NEW inject id, so find it again by title with 'list' after a run."
    )


#: The relations of a stored inject an atomic-test update carries over, as
#: (AtomicTestingInput key, id key of an element when it is an object).
_ATOMIC_RELATIONS: tuple[tuple[str, str], ...] = (
    ("inject_assets", "asset_id"),
    ("inject_asset_groups", "asset_group_id"),
    ("inject_teams", "team_id"),
    ("inject_tags", "tag_id"),
)

#: Relations newer OpenAEV versions carry: kept when the stored inject names
#: them, left out when the answer has no such key (a version whose input
#: has no such field either).
_ATOMIC_OPTIONAL_RELATIONS: tuple[tuple[str, str], ...] = (("inject_secret_references", "secret_reference_id"),)


def _contract_id(raw: Any) -> str:
    if isinstance(raw, dict):
        return str(raw.get("injector_contract_id") or "")
    return raw if isinstance(raw, str) else ""


def _stored_documents(raw: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for doc in raw if isinstance(raw, list) else []:
        if isinstance(doc, dict) and doc.get("document_id"):
            out.append(
                {
                    "document_id": str(doc["document_id"]),
                    "document_attached": bool(doc.get("document_attached", True)),
                }
            )
    return out


def stored_atomic_input(stored: Any, changes: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """The full AtomicTestingInput of an update: the stored inject, ``changes`` laid over it.

    OpenAEV's PUT /api/atomic-testings/{id} replaces every field: a title left
    out is refused, a contract left out fails its lookup, a list left out is
    stored empty. Every field the caller did not change is therefore read
    back from the stored inject (GET /api/injects/{id}). Returns
    ``(body, refusal)``; a refusal names what the stored answer lacks so the
    update never wipes it. Nothing is written when it is not empty.
    """
    if not isinstance(stored, dict):
        return {}, (
            "Refused: the stored atomic test could not be read as an object, so "
            "an update would wipe its fields. Nothing was written."
        )
    body: dict[str, Any] = {
        "inject_title": stored.get("inject_title") or "",
        "inject_description": stored.get("inject_description"),
        "inject_injector_contract": _contract_id(stored.get("inject_injector_contract")),
        "inject_content": stored.get("inject_content"),
        "inject_all_teams": bool(stored.get("inject_all_teams", False)),
    }
    # The stored injector belongs to the stored contract: a new contract lets
    # OpenAEV resolve the injector from it.
    injector = stored.get("inject_injector")
    if isinstance(injector, str) and injector and "inject_injector_contract" not in changes:
        body["inject_injector"] = injector
    missing: list[str] = []
    for key, id_key in _ATOMIC_RELATIONS:
        if key in changes:
            continue
        if key not in stored:
            missing.append(key)
            continue
        body[key] = _relation_ids(stored.get(key), id_key)
    for key, id_key in _ATOMIC_OPTIONAL_RELATIONS:
        if key in stored:
            body[key] = _relation_ids(stored.get(key), id_key)
    if "inject_documents" in stored:
        raw_documents = stored.get("inject_documents")
        documents = _stored_documents(raw_documents)
        if isinstance(raw_documents, list) and len(documents) < len(raw_documents):
            missing.append("the document ids of inject_documents")
        body["inject_documents"] = documents
    body.update(changes)
    if not body["inject_title"]:
        missing.append("inject_title (pass title)")
    if not body["inject_injector_contract"]:
        missing.append("inject_injector_contract (pass injector_contract_id)")
    if missing:
        return {}, (
            "Refused: OpenAEV replaces every field of an atomic test on update, "
            "and the stored atomic test as read lacks "
            + ", ".join(missing)
            + ", so the update would wipe it. Nothing was written."
        )
    return body, ""


#: Keys of the stored payload (GET /api/payloads/{id}) that ``PayloadUpdateInput``
#: binds under the same name and shape, carried forward as they are.
_PAYLOAD_CARRY_KEYS: tuple[str, ...] = (
    "payload_name",
    "payload_description",
    "payload_platforms",
    "command_executor",
    "command_content",
    "payload_execution_arch",
    "payload_expectations",
    "payload_expected_security_platforms",
    "dns_resolution_hostname",
    "payload_arguments",
    "payload_prerequisites",
    "payload_cleanup_executor",
    "payload_cleanup_command",
)

#: Association lists the update binds as id lists: (key, id key of an object entry).
_PAYLOAD_ID_LISTS: tuple[tuple[str, str], ...] = (
    ("payload_tags", "tag_id"),
    ("payload_attack_patterns", "attack_pattern_id"),
    ("payload_domains", "domain_id"),
)


def _first_id(raw: Any, *keys: str) -> Any:
    """An id serialised as a string, or the id of the object OpenAEV answered instead."""
    if isinstance(raw, dict):
        return next((raw[k] for k in keys if raw.get(k)), None)
    return raw


def _stored_remediations(raw: Any) -> list[dict[str, Any]]:
    """Stored detection remediations in the ``DetectionRemediationInput`` shape."""
    out: list[dict[str, Any]] = []
    for entry in raw if isinstance(raw, list) else []:
        if not isinstance(entry, dict):
            continue
        item: dict[str, Any] = {
            "detection_remediation_security_platform": _first_id(
                entry.get("detection_remediation_security_platform"),
                "asset_id",
                "security_platform_id",
            ),
            "detection_remediation_values": entry.get("detection_remediation_values"),
        }
        if entry.get("detection_remediation_id"):
            item["detection_remediation_id"] = entry["detection_remediation_id"]
        if entry.get("author_rule"):
            item["author_rule"] = entry["author_rule"]
        out.append(item)
    return out


def payload_update_body(stored: Any, changes: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """The full ``PayloadUpdateInput`` of an update: the stored payload, ``changes`` laid over it.

    OpenAEV's ``PUT /api/payloads/{id}`` replaces every field (xtm-one #3092): a
    name left out is refused, platforms left out are refused, and every other
    field left out is reset (command, architecture, expectations, parsers,
    remediations, arguments, prerequisites, cleanup, tags, attack patterns,
    domains). Every field the caller did not change is therefore read back from
    the stored payload, the way ``manage_openaev_threat_arsenal`` builds its
    update (``_merge_update_body``). The carried output parsers are OpenAEV's own
    stored ones: they are reshaped (tag ids kept), never re-validated, so a
    description change is not refused over a parser OpenAEV already holds; the
    caller's own parsers are validated before this call. Returns
    ``(body, refusal)``; nothing is written when the refusal is not empty.
    """
    if not isinstance(stored, dict):
        return {}, (
            "Refused: the stored payload could not be read as an object, so an "
            "update would wipe its fields. Nothing was written."
        )
    body: dict[str, Any] = {}
    for key in _PAYLOAD_CARRY_KEYS:
        value = stored.get(key)
        if value is not None:
            body[key] = value
    # Document references: an id string, or the document object on an older answer.
    for key in ("executable_file", "file_drop_file"):
        document = _first_id(stored.get(key), "document_id")
        if document:
            body[key] = document
    for key, id_key in _PAYLOAD_ID_LISTS:
        body[key] = _relation_ids(stored.get(key), id_key)
    body["payload_detection_remediations"] = _stored_remediations(stored.get("payload_detection_remediations"))
    parsers = stored.get("payload_output_parsers")
    body["payload_output_parsers"] = _normalize_carried_output_parsers(parsers) if isinstance(parsers, list) else []
    body.update(changes)
    # A stored null means none: the update DTO refuses a null list and defaults
    # an absent one to PREVENTION + DETECTION, so it is sent as an empty list.
    if body.get("payload_expectations") is None:
        body["payload_expectations"] = []
    if not body.get("payload_execution_arch"):
        body["payload_execution_arch"] = "ALL_ARCHITECTURES"
    for key, _ in _PAYLOAD_ID_LISTS:
        if body.get(key) is None:
            body[key] = []
    missing: list[str] = []
    if not str(body.get("payload_name") or "").strip():
        missing.append("payload_name (pass name)")
    if not body.get("payload_platforms"):
        missing.append("payload_platforms (pass them in config)")
    if missing:
        return {}, (
            "Refused: OpenAEV replaces every field of a payload on update and "
            "refuses a blank " + " and ".join(missing) + "; the stored payload as "
            "read has none. Nothing was written."
        )
    return body, ""


def _json_object(resp: Any) -> dict[str, Any]:
    """The JSON object an OpenAEV answer carries; an empty dict when it carries none."""
    try:
        data = resp.json()
    except (ValueError, AttributeError):
        return {}
    return data if isinstance(data, dict) else {}


def payload_update_outcome(
    payload_id: str,
    requested: dict[str, Any],
    answered: dict[str, Any],
    *,
    contracts: dict[str, str] | None = None,
) -> str:
    """What a payload PUT did, read from the payload OpenAEV answered (xtm-one #3092, #3118).

    With its catalogue preview on, OpenAEV saves a content change of a local
    payload as a NEW version: a new payload id with its OWN injector contract,
    while the requested payload, its contract and the injects using it stay as
    they were (immutable versions), still answering 200. The answered id is
    therefore the payload to use from now on, and *contracts* (payload id to
    injector contract id, looked up after the PUT) names the contract of each
    version. A field the caller sent that the answered payload does not hold
    means nothing was applied: the answer is an error quoting both values,
    never a success. A command change also states the length OpenAEV stored
    (xtm-one #5943), so a full replace that shortened the command shows.
    """
    outcome = _payload_update_outcome_text(payload_id, requested, answered, contracts=contracts)
    stored = answered.get("command_content")
    if "command_content" in requested and isinstance(stored, str) and not outcome.startswith("Error:"):
        outcome += f" Stored command: {len(stored)} characters."
    return outcome


def _payload_update_outcome_text(
    payload_id: str,
    requested: dict[str, Any],
    answered: dict[str, Any],
    *,
    contracts: dict[str, str] | None = None,
) -> str:
    """The outcome of :func:`payload_update_outcome`, before the stored command length."""
    saved_id = str(answered.get("payload_id") or "")
    unchanged = [
        f"{key}: sent {value!r}, OpenAEV holds {answered.get(key)!r}"
        for key, value in requested.items()
        if isinstance(value, (str, int, float, bool)) and key in answered and answered.get(key) != value
    ]
    if unchanged:
        target = saved_id or payload_id
        return (
            f"Error: OpenAEV answered the update of payload {payload_id} without "
            f"applying it (payload {target} read after the call): " + "; ".join(unchanged)
        )
    if saved_id and saved_id != payload_id:
        version = answered.get("payload_version")
        label = f" (version {version})" if version else ""
        found = contracts or {}
        new_contract, old_contract = found.get(saved_id, ""), found.get(payload_id, "")
        old_label = f"its injector contract {old_contract}" if old_contract else "its injector contract"
        if new_contract:
            head = f"Saved as a new version: payload {saved_id}{label} runs on injector contract {new_contract}."
            use = f"Use payload {saved_id} and injector contract {new_contract} from now on"
        else:
            head = (
                f"Saved as a new version: payload {saved_id}{label}. OpenAEV gives it its "
                "own injector contract, which could not be found right after the update: "
                f"search the injector contracts for payload {saved_id} before a launch."
            )
            use = f"Use payload {saved_id} from now on"
        return (
            f"{head} Payload {payload_id} and {old_label} are kept unchanged, as "
            f"are the injects already using it, so launching that contract still runs "
            f"the old content. {use}; another update of {payload_id} adds one more "
            f"version. To clean up, delete both payloads ({payload_id} and {saved_id})."
        )
    return f"Updated payload {payload_id}."


async def payload_version_contracts(
    base_url: str, headers: dict[str, str], name: str, payload_ids: tuple[str, ...]
) -> dict[str, str]:
    """The injector contract of each payload id, from one contract search (xtm-one #3118).

    The payload PUT answers the new version without its contract, so the
    contracts are searched by the payload name and matched on the payload id
    they hold. A payload whose contract is not found is left out.
    """
    resp, err = await _api(
        base_url,
        headers,
        "post",
        "/api/injector_contracts/search",
        "find the injector contracts of a payload",
        json=_search_body(size=50, text_search=name),
        retry_transient=True,
    )
    data = resp.json() if not err and resp is not None else None
    content = data.get("content") if isinstance(data, dict) else None
    found: dict[str, str] = {}
    for item in content if isinstance(content, list) else []:
        payload = item.get("injector_contract_payload") if isinstance(item, dict) else None
        pid = str(payload.get("payload_id") or "") if isinstance(payload, dict) else ""
        contract_id = str(item.get("injector_contract_id") or "") if pid else ""
        if pid in payload_ids and contract_id:
            found.setdefault(pid, contract_id)
    return found


def readiness_line(answer: Any) -> str:
    """Why OpenAEV holds an inject back from launch, from its read or write answer.

    OpenAEV (from openaev #9569) lists the contract fields left empty under
    ``inject_missing_mandatory_fields`` and refuses the launch with a 400
    naming them; an older version only answers ``inject_ready`` false. The
    update of a scenario inject names them in ``inject_healthchecks`` instead
    (detail ``MANDATORY_CONTENT``, #6668). A ready inject, or an answer without
    ``inject_ready``, adds no line.
    """
    if not isinstance(answer, dict) or answer.get("inject_ready") is not False:
        return ""
    missing = answer.get("inject_missing_mandatory_fields")
    fields = [str(f) for f in missing if f] if isinstance(missing, list) else []
    checks = answer.get("inject_healthchecks")
    if not fields and isinstance(checks, list):
        named = [
            str(c.get("field") or c.get("type") or "")
            for c in checks
            if isinstance(c, dict) and c.get("detail") == "MANDATORY_CONTENT"
        ]
        fields = list(dict.fromkeys(f for f in named if f))
    if fields:
        return (
            "NOT READY: mandatory field(s) "
            + ", ".join(fields)
            + " of its injector contract are empty, so a launch is refused (it "
            "would run and reach no target). Set them with 'update' (content "
            "JSON, or asset_ids / asset_group_ids for the targets)."
        )
    return (
        "NOT READY: OpenAEV reports this inject not ready to launch and "
        "this version does not name the field; compare its content with the "
        "mandatory fields of its injector contract."
    )


def contract_mandatory_fields(contract: Any) -> list[str]:
    """``key [type]`` of each mandatory field an injector contract declares.

    Read from ``injector_contract_content`` (a JSON string or an object); a
    field mandatory only under a condition, or in a group of alternatives, is
    marked so. Absent or malformed content answers an empty list.
    """
    content = contract.get("injector_contract_content") if isinstance(contract, dict) else None
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except (TypeError, ValueError):
            return []
    if not isinstance(content, dict) or not isinstance(content.get("fields"), list):
        return []
    out: list[str] = []
    for field in content["fields"]:
        if not isinstance(field, dict) or not field.get("key"):
            continue
        conditional = bool(field.get("mandatoryConditionFields"))
        groups = field.get("mandatoryGroups")
        if not (field.get("mandatory") or conditional or (isinstance(groups, list) and groups)):
            continue
        item = f"{field['key']} [{field.get('type', '?')}]"
        if conditional:
            item += " (when its condition holds)"
        elif isinstance(groups, list) and groups and not field.get("mandatory"):
            item += " (one of: " + ", ".join(str(g) for g in groups) + ")"
        out.append(item)
    return out


def register(base_url: str, headers: dict[str, str], executor: CallableToolExecutor) -> list[ToolDefinition]:
    async def manage_openaev_atomic_testing(
        action: str = "",
        inject_id: str = "",
        title: str = "",
        description: str = "",
        injector_contract_id: str = "",
        asset_ids: list[str] | None = None,
        asset_group_ids: list[str] | None = None,
        content: str = "",
        recurrence: str = "",
        recurrence_start: str = "",
        recurrence_end: str = "",
        status: str = "",
        search: str = "",
        limit: int = 20,
        copy_purpose: str = "",
    ) -> str:
        action = (action or "").strip().lower()

        async def _stored_inject(iid: str) -> object:
            # The atomic-testing routes answer InjectResultOverviewOutput, which
            # carries no inject_assets / inject_asset_groups: the stored
            # relations are read from the inject itself (a read, never a write).
            if not iid:
                return None
            resp, err = await _api(
                base_url,
                headers,
                "get",
                f"/api/injects/{iid}",
                "read the stored targets of the atomic test",
                retry_transient=True,
            )
            if err or resp is None:
                return None
            try:
                return resp.json()
            except ValueError:
                return None

        def _atomic_body(for_create: bool) -> dict:
            # The fields the caller provided. On 'create' the full atomic-test
            # shape the API expects is filled in (atomic tests have no teams);
            # on 'update' these fields are laid over the stored inject by
            # stored_atomic_input, since OpenAEV's PUT replaces every field.
            body: dict = {}
            if title:
                body["inject_title"] = title
            if description:
                body["inject_description"] = description
            if injector_contract_id:
                body["inject_injector_contract"] = injector_contract_id
            if asset_ids is not None:
                body["inject_assets"] = asset_ids
            if asset_group_ids is not None:
                body["inject_asset_groups"] = asset_group_ids
            if content:
                try:
                    body["inject_content"] = json.loads(content)
                except json.JSONDecodeError:
                    body["inject_content"] = {"content": content}
            if for_create:
                body.setdefault("inject_assets", [])
                body.setdefault("inject_asset_groups", [])
                body.setdefault("inject_content", {})
                body["inject_teams"] = []
                body["inject_all_teams"] = False
            return body

        if action == "list":
            status_u, refusal = read_status(status, ATOMIC_STATUSES)
            if refusal:
                return refusal
            resp, err = await _api(
                base_url,
                headers,
                "post",
                "/api/atomic-testings/search",
                "search atomic tests",
                json=_search_body(
                    size=min(limit, 50),
                    filter_group=status_filter("inject_status", status_u),
                    text_search=search,
                    sorts=newest_first("inject_updated_at"),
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
                return with_scope(empty_list("atomic test", status_u, search, ATOMIC_STATUSES, count), scope, cause)
            total = data.get("totalElements") if isinstance(data, dict) else None
            lines = [list_header("Atomic tests", len(items), total)]
            for i in items:
                state = _inject_row_status_name(i) or "none (never launched)"
                lines.append(f"- {i.get('inject_title', '?')} (id: {i.get('inject_id')}), status: {state}")
            return "\n".join(lines)

        if action == "get":
            if not inject_id:
                return "inject_id is required for action 'get'."
            resp, err = await _api(
                base_url,
                headers,
                "get",
                f"/api/atomic-testings/{inject_id}",
                "get atomic test",
            )
            if err:
                return err
            answer = resp.json() if resp is not None else {}
            stored = await _stored_inject(inject_id)
            # A read adds the line only from relations it could read: no claim
            # when the inject read failed.
            head = [t for t in (readiness_line(answer), inject_targets_line(stored)) if t]
            return "\n".join([*head, json_answer(answer)])

        if action in ("create", "update"):
            if action == "create" and (not title or not injector_contract_id):
                return "title and injector_contract_id are required for 'create'."
            if action == "update" and not inject_id:
                return "inject_id is required for 'update'."
            body = _atomic_body(for_create=action == "create")
            expectations_refusal = inject_content_expectations_refusal(body.get("inject_content"))
            if expectations_refusal:
                return expectations_refusal
            targets_note = ""
            if content:
                assets, groups, targets_note, targets_err = mirror_content_targets(
                    body.get("inject_content"), asset_ids, asset_group_ids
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
                    "injector_contract_id, asset_ids, asset_group_ids, or content)."
                )
            if action == "update":
                # OpenAEV's PUT /api/atomic-testings/{id} replaces every field
                # (AtomicTestingInput: a blank title is refused, an omitted list
                # is stored empty), so the stored inject is read first and the
                # caller's fields are laid over it. GET /api/injects/{id} carries
                # the relations; the atomic-testing read does not.
                stored, err = await _api(
                    base_url,
                    headers,
                    "get",
                    f"/api/injects/{inject_id}",
                    "read the stored atomic test before the update",
                )
                if err:
                    return err
                body, refusal = stored_atomic_input(stored.json() if stored is not None else None, body)
                if refusal:
                    return refusal
            if action == "create":
                refusal = await revoked_action_refusal(_api, base_url, headers, injector_contract_id)
                if refusal:
                    return refusal
                resp, err = await _api(
                    base_url,
                    headers,
                    "post",
                    "/api/atomic-testings",
                    "create atomic test",
                    json=body,
                )
            else:
                resp, err = await _api(
                    base_url,
                    headers,
                    "put",
                    f"/api/atomic-testings/{inject_id}",
                    "update atomic test",
                    json=body,
                )
            if err:
                return err
            i = resp.json()
            if not isinstance(i, dict):
                i = {}
            verb = "Created" if action == "create" else "Updated"
            lines = [f"{verb} atomic test '{i.get('inject_title')}' (id: {i.get('inject_id')})."]
            stored = await _stored_inject(str(i.get("inject_id") or inject_id or ""))
            targets = stored_targets_line(i, stored, body.get("inject_assets"), body.get("inject_asset_groups"))
            lines += [t for t in (targets_note, targets, readiness_line(i)) if t]
            if action == "create":
                contract_id = str(body.get("inject_injector_contract") or "")
                read, read_err = await _api(
                    base_url,
                    headers,
                    "get",
                    f"/api/injector_contracts/{contract_id}",
                    "read the mandatory fields of the injector contract",
                    retry_transient=True,
                )
                contract: Any = None
                if not read_err and read is not None:
                    try:
                        contract = read.json()
                    except ValueError:
                        contract = None
                mandatory = contract_mandatory_fields(contract)
                if mandatory:
                    lines.append("Mandatory fields of its injector contract: " + "; ".join(mandatory) + ".")
                elif contract is None:
                    lines.append(
                        "Mandatory fields of its injector contract: not readable "
                        "(the contract read failed); read them with "
                        "get_openaev_injector_contract."
                    )
            return "\n".join(lines)

        if action == "delete":
            if not inject_id:
                return "inject_id is required for action 'delete'."
            err, confirmed = await delete_with_read_back(
                base_url,
                headers,
                f"/api/atomic-testings/{inject_id}",
                "delete atomic test",
                what=f"atomic test {inject_id}",
                api=_api,
            )
            if err:
                return err
            return (
                f"Deleted atomic test {inject_id}{confirmed}. Its queued agent jobs went with "
                "it, so a job not yet fetched never runs; an execution an agent or "
                "injector already picked up is NOT stopped by the delete. " + FINDINGS_KEPT_AS_HISTORY
            )

        if action in ("launch", "relaunch", "duplicate"):
            if not inject_id:
                return f"inject_id is required for action '{action}'."
            resp, err = await _api(
                base_url,
                headers,
                "post",
                f"/api/atomic-testings/{inject_id}/{action}",
                f"{action} atomic test",
            )
            if err:
                # OpenAEV's own reason is part of err (a not-ready test is
                # refused with a 400 naming the empty mandatory fields).
                return err
            i = resp.json() if resp.content else {}
            if action == "duplicate":
                new_id = str(i.get("inject_id") or "") if isinstance(i, dict) else ""
                if not new_id:
                    return "Duplicated atomic test, but OpenAEV returned no id for the copy."

                async def read_test() -> tuple[object, str | None]:
                    got, gerr = await _api(base_url, headers, "get", f"/api/injects/{new_id}", "read atomic test copy")
                    return json_of(got), gerr

                async def write_test(stored: dict[str, Any], name: str) -> str | None:
                    body, refusal = stored_atomic_input(stored, {"inject_title": name})
                    if refusal:
                        return refusal
                    _, werr = await _api(
                        base_url, headers, "put", f"/api/atomic-testings/{new_id}", "name atomic test copy", json=body
                    )
                    return werr

                async def test_siblings(text: str) -> set[str]:
                    got, gerr = await _api(
                        base_url,
                        headers,
                        "post",
                        "/api/atomic-testings/search",
                        "search sibling atomic tests",
                        json=_search_body(size=100, text_search=text),
                    )
                    return set() if gerr else names_of(json_of(got), "inject_title")

                label, name_err = await rename_copy(
                    read_test, write_test, "inject_title", purpose=copy_purpose, ref=new_id, siblings=test_siblings
                )
                return copy_answer("atomic test", new_id, label, name_err)
            note = (
                " Each execution archives the previous results and creates fresh "
                "expectations for every target, so read the results again "
                "afterwards rather than reusing earlier verdicts."
            )
            if action == "relaunch":
                new_id = i.get("inject_id") if isinstance(i, dict) else None
                moved = (
                    f" OpenAEV relaunches a copy and deletes the original: the test "
                    f"is now inject {new_id}, use that id from here on."
                    if new_id and new_id != inject_id
                    else ""
                )
                return (
                    f"Relaunched atomic test {inject_id}.{moved} An execution of the "
                    "previous run that an agent or injector already picked up is "
                    f"NOT stopped.{note}"
                )
            return f"Launched atomic test {inject_id}.{note}"

        if action == "recurrence":
            if not inject_id:
                return "inject_id is required for action 'recurrence'."
            recurrence = (recurrence or "").strip()
            body: dict = {}
            if recurrence:
                refusal = recurrence_refusal(recurrence)
                if refusal:
                    return refusal
                body["inject_recurrence"] = recurrence
            if recurrence_start:
                body["inject_recurrence_start"] = recurrence_start
            if recurrence_end:
                body["inject_recurrence_end"] = recurrence_end
            if not body:
                return (
                    "Provide at least one field for 'recurrence': recurrence (a "
                    "6-field Spring cron, seconds first, or an ISO 8601 period, "
                    "evaluated in UTC), recurrence_start or recurrence_end (ISO "
                    "timestamps). The call replaces the three together: a field "
                    "left out is cleared, so a call without recurrence clears "
                    "the schedule."
                )
            resp, err = await _api(
                base_url,
                headers,
                "put",
                f"/api/atomic-testings/{inject_id}/recurrence",
                "set atomic test recurrence",
                json=body,
            )
            if err:
                return err
            return recurrence_answer(inject_id, recurrence, recurrence_start, recurrence_end)

        if action in ("stop", "cancel", "abort"):
            if not inject_id:
                return f"inject_id is required for action '{action}'."
            _, err = await _api(
                base_url,
                headers,
                "post",
                f"/api/atomic-testings/{inject_id}/stop",
                "stop atomic test",
            )
            if err:
                # OpenAEV answers 400 with its reason when the test is not
                # running (queuing, executing or pending); an instance older
                # than the stop route answers 404/405.
                return (
                    f"{err}\nOnly a queuing, executing or pending atomic test can be "
                    "stopped. On an OpenAEV without the stop route, 'delete' the "
                    "test to keep a job not yet fetched from running."
                )
            return (
                f"Stopped atomic test {inject_id}: the agent jobs not picked up yet "
                "are withdrawn and the test ends in ERROR with a trace naming who "
                "stopped it. A command an agent already started is NOT interrupted "
                "on the endpoint."
            )

        return (
            f"Unknown action '{action}'. Valid actions: list, get, create, update, "
            "delete, launch, relaunch, stop, duplicate, recurrence."
        )

    async def manage_openaev_payload(
        action: str = "",
        payload_id: str = "",
        name: str = "",
        description: str = "",
        config: str = "",
        search: str = "",
        limit: int = 20,
        copy_purpose: str = "",
    ) -> str:
        action = (action or "").strip().lower()

        extra: dict = {}
        if config:
            try:
                extra = json.loads(config)
            except ValueError as exc:
                return f"config must be a valid JSON object: {exc}"
            if not isinstance(extra, dict):
                return "config must be a JSON object of field->value pairs."

        if action == "list":
            resp, err = await _api(
                base_url,
                headers,
                "post",
                "/api/payloads/search",
                "search payloads",
                json=_search_body(size=min(limit, 50), text_search=search or None),
            )
            if err:
                return err
            data = resp.json()
            items = data.get("content", data) if isinstance(data, dict) else data
            if not items:
                return "No payloads found."
            lines = [f"Payloads ({len(items)}):"]
            for p in items:
                lines.append(
                    f"- {p.get('payload_name', '?')} [{p.get('payload_type', '?')}] (id: {p.get('payload_id')})"
                )
            return "\n".join(lines)

        if action == "get":
            if not payload_id:
                return "payload_id is required for action 'get'."
            resp, err = await _api(base_url, headers, "get", f"/api/payloads/{payload_id}", "get payload")
            if err:
                return err
            return json_answer(resp.json())

        if action == "update":
            if not payload_id:
                return "payload_id is required for action 'update'."
            body = dict(extra)
            if name:
                body["payload_name"] = name
            if description:
                body["payload_description"] = description
            if not body:
                return "Provide name, description, or config fields to update."
            parser_err = _normalize_output_parsers(body)
            if parser_err:
                return parser_err
            # The payload PUT is a full replace (#3092): the body is the stored
            # payload with the caller's fields laid over it, so a description
            # change keeps the command, parsers, tags (the ai-fork-src marker,
            # #3074) and every other field. A blank platform list from the caller
            # keeps the stored one (a payload with no platform cannot run).
            if not body.get("payload_platforms"):
                body.pop("payload_platforms", None)
            current, cur_err = await _api(
                base_url,
                headers,
                "get",
                f"/api/payloads/{payload_id}",
                "get payload",
            )
            if cur_err or current is None:
                return cur_err or "Could not read the payload before the update."
            requested = dict(body)
            body, refusal = payload_update_body(current.json(), body)
            if refusal:
                return refusal
            resp, err = await _api(
                base_url,
                headers,
                "put",
                f"/api/payloads/{payload_id}",
                "update payload",
                json=body,
                quote_server_error=True,
            )
            if err:
                return err
            answered = _json_object(resp)
            if not answered.get("payload_id"):
                reread, reread_err = await _api(
                    base_url,
                    headers,
                    "get",
                    f"/api/payloads/{payload_id}",
                    "get payload",
                )
                if reread_err or reread is None:
                    return (
                        f"OpenAEV accepted the update of payload {payload_id} but "
                        "the payload could not be read back, so the change is not "
                        f"confirmed: {reread_err or 'no answer'}"
                    )
                answered = _json_object(reread)
            saved_id = str(answered.get("payload_id") or "")
            contracts: dict[str, str] = {}
            if saved_id and saved_id != payload_id:
                contracts = await payload_version_contracts(
                    base_url,
                    headers,
                    str(answered.get("payload_name") or body.get("payload_name") or ""),
                    (payload_id, saved_id),
                )
            return payload_update_outcome(payload_id, requested, answered, contracts=contracts)

        if action == "delete":
            if not payload_id:
                return "payload_id is required for action 'delete'."
            _, err = await _api(
                base_url,
                headers,
                "delete",
                f"/api/payloads/{payload_id}",
                "delete payload",
            )
            if err:
                return err
            return f"Deleted payload {payload_id}."

        if action == "duplicate":
            if not payload_id:
                return "payload_id is required for action 'duplicate'."
            resp, err = await _api(
                base_url,
                headers,
                "post",
                f"/api/payloads/{payload_id}/duplicate",
                "duplicate payload",
            )
            if err:
                return err
            p = json_of(resp)
            new_id = str(p.get("payload_id") or "") if isinstance(p, dict) else ""
            if not new_id:
                return "Duplicated payload, but OpenAEV returned no id for the copy."

            async def read_payload() -> tuple[object, str | None]:
                got, gerr = await _api(base_url, headers, "get", f"/api/payloads/{new_id}", "read payload copy")
                return json_of(got), gerr

            async def write_payload(stored: dict[str, Any], name: str) -> str | None:
                body, refusal = payload_update_body(stored, {"payload_name": name})
                if refusal:
                    return refusal
                _, werr = await _api(
                    base_url, headers, "put", f"/api/payloads/{new_id}", "name payload copy", json=body
                )
                return werr

            async def payload_siblings(text: str) -> set[str]:
                got, gerr = await _api(
                    base_url,
                    headers,
                    "post",
                    "/api/payloads/search",
                    "search sibling payloads",
                    json=_search_body(size=100, text_search=text),
                )
                return set() if gerr else names_of(json_of(got), "payload_name")

            label, name_err = await rename_copy(
                read_payload,
                write_payload,
                "payload_name",
                purpose=copy_purpose,
                ref=new_id,
                siblings=payload_siblings,
            )
            return copy_answer("payload", new_id, label, name_err)

        if action == "upsert":
            body = dict(extra)
            if name:
                body["payload_name"] = name
            if description:
                body["payload_description"] = description
            if not body:
                return "Provide config (and/or name) for 'upsert'."
            parser_err = _normalize_output_parsers(body)
            if parser_err:
                return parser_err
            resp, err = await _api(
                base_url,
                headers,
                "post",
                "/api/payloads/upsert",
                "upsert payload",
                json=body,
            )
            if err:
                return err
            p = resp.json()
            return f"Upserted payload '{p.get('payload_name')}' (id: {p.get('payload_id')})."

        return (
            f"Unknown action '{action}'. Valid actions: list, get, update, delete, "
            "duplicate, upsert. (To create a payload use create_openaev_payload.)"
        )

    executor.register("manage_openaev_atomic_testing", manage_openaev_atomic_testing)
    executor.register("manage_openaev_payload", manage_openaev_payload)

    return [
        ToolDefinition(
            name="manage_openaev_atomic_testing",
            effects=Effects.CHANGES,
            description=(
                "Manage OpenAEV atomic tests (one-off inject executions). Actions: "
                "'list' (last updated first; status keeps the tests in that status, "
                "IN_PROGRESS for what runs now; search matches titles only), "
                "'get' (inject_id), 'create' (title + "
                "injector_contract_id, optional description/asset_ids/asset_group_ids/"
                "content JSON), 'update' (inject_id + the fields to change; every "
                "field left out keeps its stored value, asset_ids=[] clears the "
                "assets), 'delete' (inject_id; its findings stay as history), "
                "'launch' / 'relaunch' (inject_id - EXECUTES the test against the "
                "targeted assets), 'duplicate' (inject_id), 'recurrence' "
                "(inject_id + recurrence, recurrence_start, recurrence_end: send "
                "all three, a field left out is cleared; each scheduled run gives "
                "the test a NEW inject id). A test whose mandatory contract "
                "fields are empty is NOT READY: create, update and get name the "
                "fields and launch is refused. Every launch, "
                "relaunch or scheduled run ARCHIVES the previous results and "
                "creates fresh expectations for all targets, so re-read the "
                "results afterwards instead of reusing earlier verdicts. "
                "'stop' (inject_id) ends a queuing, executing or pending test: "
                "jobs not yet fetched are withdrawn, a command already started "
                "is not interrupted. 'relaunch' runs a copy under a NEW inject "
                "id and deletes the original." + NAMING_RULE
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
                            "launch",
                            "relaunch",
                            "stop",
                            "duplicate",
                            "recurrence",
                        ],
                    },
                    "inject_id": {"type": "string"},
                    "title": {"type": "string"},
                    "description": {"type": "string"},
                    "injector_contract_id": {"type": "string"},
                    "asset_ids": {"type": "array", "items": {"type": "string"}},
                    "asset_group_ids": {"type": "array", "items": {"type": "string"}},
                    "content": {
                        "type": "string",
                        "description": (
                            "Inject content as a JSON object string. Its expectations, when given, is an array "
                            "of objects (expectation_type, expectation_name, expectation_score), never type names."
                        ),
                    },
                    "recurrence": {
                        "type": "string",
                        "description": "6-field Spring cron, seconds first ('0 0 2 * * *' = daily 02:00 UTC), or ISO 8601 period ('P1D'); UTC. Empty clears the schedule.",
                    },
                    "recurrence_start": {
                        "type": "string",
                        "description": "ISO timestamp when the recurrence starts (cleared when left out).",
                    },
                    "recurrence_end": {
                        "type": "string",
                        "description": "ISO timestamp when the recurrence ends (cleared when left out).",
                    },
                    "status": {
                        "type": "string",
                        "enum": list(ATOMIC_STATUSES),
                        "description": "'list' filter; IN_PROGRESS is QUEUING, EXECUTING or PENDING.",
                    },
                    "search": {"type": "string"},
                    "limit": {"type": "integer", "default": 20},
                    "copy_purpose": PURPOSE_PARAM,
                },
                "required": ["action"],
            },
            source=_SOURCE,
        ),
        ToolDefinition(
            name="manage_openaev_payload",
            effects=Effects.CHANGES,
            description=(
                "Manage OpenAEV payloads directly (the raw payload record). "
                "PREFER manage_openaev_threat_arsenal: OpenAEV v3 manages attack "
                "content as Threat Arsenal 'actions' (payload + injector contract) "
                "and this payload API is deprecated for removal - use this tool "
                "only for payload-level fields the arsenal tool does not expose. "
                "Actions: 'list' (search), 'get' (payload_id), 'update' "
                "(payload_id + name/description and/or config JSON of payload "
                "fields), 'delete' (payload_id), 'duplicate' (payload_id), "
                "'upsert' (config JSON, optional name/description). Type-specific "
                "payload fields go in the 'config' JSON object (e.g. "
                "command_content, executable_file, dns_resolution_hostname, "
                "payload_platforms, payload_tags, payload_expectations)." + NAMING_RULE
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["list", "get", "update", "delete", "duplicate", "upsert"],
                    },
                    "payload_id": {"type": "string"},
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                    "config": {"type": "string", "description": "JSON object of payload fields (update/upsert)."},
                    "search": {"type": "string"},
                    "limit": {"type": "integer", "default": 20},
                    "copy_purpose": PURPOSE_PARAM,
                },
                "required": ["action"],
            },
            source=_SOURCE,
        ),
    ]
