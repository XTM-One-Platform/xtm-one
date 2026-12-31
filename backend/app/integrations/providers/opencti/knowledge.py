"""OpenCTI integration - STIX knowledge, draft, NLQ-filter and dev tools.

Relocated from the original single-file provider. Exposes
``register_knowledge`` which builds the STIX knowledge, draft management,
NLQ-filter validation, and developer tools. Shared primitives live in
``_common``; ``build_tools`` (the provider entry point) lives in
``__init__``.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import difflib
import hashlib
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from functools import partial
from typing import Any
from urllib.parse import quote

import httpx
from json_repair import repair_json

from app.core.config import settings
from app.core.utils import format_exception_message
from app.integrations.file_delivery import link_lines, read_pipe_file, uploaded_file_answer
from app.integrations.http import (
    AutoRefreshClient,
    clip_text,
    format_entity_list,
    format_http_error,
    format_network_error,
)
from app.services.sandbox_workspace import editing
from app.tools.base import (
    HITL_APPROVAL_KEYWORD,
    CallableToolExecutor,
    FileContext,
    ToolDefinition,
    ToolResult,
    is_error_shaped_result,
    offered_tools,
)
from app.tools.effects import Effects

from ._common import (
    _CASE_TYPES_FIELDS,
    _CONTAINER_MUTATIONS,
    _DRAFT_HEADER,
    _DRAFT_REQUIRED_MSG,
    _DRAFT_REQUIRED_TOOLS,
    _ENTITY_FIELDS,
    _OBSERVABLE_TYPES,
    _PROVIDER,
    _RELATIONSHIP_FIELDS,
    _SCO_ENTITY_FIELDS,
    _SDO_ENTITY_FIELDS,
    _SDO_MUTATIONS,
    _STIX_PATTERN_MAP,
    _UI_DRAFT_UNUSABLE_MSG,
    ABSTRACT_STIX_CORE_OBJECT,
    ABSTRACT_STIX_CYBER_OBSERVABLE,
    ABSTRACT_STIX_DOMAIN_OBJECT,
    ABSTRACT_STIX_META_OBJECT,
    ENTITY_TYPE_USER,
    INSTANCE_REGARDING_OF,
    LISTING_CONTAINER_ITEM_TEXT_LIMIT,
    RELATIVE_DATE_RE,
    RULE_PREFIX,
    _build_stix_pattern,
    _client,
    _edges,
    _entity_read_call,
    _format_entity,
    _format_relationship,
    _graphql,
    _graphql_upload,
    _relationship_read_call,
    _request_headers,
    format_bulk_outcome,
    with_draft,
)
from .access import _refuse_unapplied
from .collected_writes import (
    collected_records,
    confidence_value,
    indicator_id_of,
    main_observable_type_of,
    match_targets,
    pattern_digest,
    rule_label,
    stix_pattern_problem,
    text_field,
)
from .draft_scope import draft_writes, not_found_message
from .markings import (
    CITING_RELATIONSHIPS,
    DRAFT_DELETE_OPERATIONS,
    ORDERED_MARKING_TYPES,
    DraftMismatch,
    draft_marking_downgrades,
    draft_marking_mismatches,
    draft_marking_raises,
    marking_floor,
    marking_label,
    marking_matches,
    marking_type,
    ordered_raise,
    resolve_markings,
    statements_not_carried,
    stricter_than,
)
from .workflow import (
    WORKFLOW_FILTER_KEY,
    describe_resolution,
    make_gql,
    resolve_status_names,
    status_names_in,
)

logger = logging.getLogger(__name__)

# What a listing tool's description says about a long text it cuts:
# the marker the agent will meet and the read that returns the text whole.
_ENTITY_LISTING_CUT_NOTE = (
    " A long description ends with '... [truncated, N more characters: read "
    "it in full with get_opencti_entity(entity_id=...)]'."
)
_RELATIONSHIP_LISTING_CUT_NOTE = (
    " A long description ends with '... [truncated, N more characters: read "
    "it in full with get_opencti_relationship(relationship_id=...)]'."
)

# The keys of OpenCTI's ``StixDomainObjectsOrdering`` and
# ``StixCyberObservablesOrdering`` GraphQL enums (opencti-graphql
# config/schema/opencti.graphql). OpenCTI refuses any other ``orderBy`` with a
# BAD_USER_INPUT error, so the listing tools resolve the value first.
_SDO_ORDERINGS: tuple[str, ...] = (
    "name",
    "entity_type",
    "created",
    "modified",
    "created_at",
    "updated_at",
    "refreshed_at",
    "published",
    "valid_from",
    "valid_until",
    "indicator_pattern",
    "x_opencti_workflow_id",
    "createdBy",
    "creator",
    "objectMarking",
    "_score",
    "first_seen",
    "last_seen",
    "attribute_count",
    "x_opencti_negative",
    "confidence",
    "first_observed",
    "last_observed",
    "number_observed",
    "number_seen",
    "max_distinct_count",
    "incident_type",
    "severity",
    "priority",
    "rating",
    "context",
    "attribute_abstract",
    "opinion",
    "pattern_type",
    "report_types",
    "note_types",
    "channel_types",
    "x_opencti_base_severity",
    "event_types",
    "x_opencti_organization_type",
    "submitted",
    "product",
    "result_name",
    "operatingSystem",
    "x_opencti_cvss_base_severity",
    "pir_score",
    "last_pir_score_date",
)
_SCO_ORDERINGS: tuple[str, ...] = (
    "entity_type",
    "created_at",
    "updated_at",
    "observable_value",
    "objectMarking",
    "createdBy",
    "creator",
    "_score",
)
# Names a model commonly guesses, mapped to the closest key of the enum.
_ORDERING_ALIASES_COMMON: dict[str, str] = {
    "updated": "updated_at",
    "type": "entity_type",
    "author": "createdBy",
    "created_by": "createdBy",
    "marking": "objectMarking",
    "score": "_score",
    "relevance": "_score",
}
_SDO_ORDERING_ALIASES: dict[str, str] = {
    **_ORDERING_ALIASES_COMMON,
    "title": "name",
    "value": "name",
    "status": "x_opencti_workflow_id",
}
_SCO_ORDERING_ALIASES: dict[str, str] = {
    **_ORDERING_ALIASES_COMMON,
    "value": "observable_value",
    "name": "observable_value",
    "created": "created_at",
    "modified": "updated_at",
}
# The keys of OpenCTI's ``StixCoreRelationshipsOrdering`` enum (#4532).
_REL_ORDERINGS: tuple[str, ...] = (
    "entity_type",
    "relationship_type",
    "confidence",
    "start_time",
    "stop_time",
    "created",
    "modified",
    "created_at",
    "updated_at",
    "objectMarking",
    "objectLabel",
    "killChainPhase",
    "toName",
    "toValidFrom",
    "toValidUntil",
    "toObservableValue",
    "toPatternType",
    "x_opencti_workflow_id",
    "createdBy",
    "creator",
    "_score",
)
_REL_ORDERING_ALIASES: dict[str, str] = {
    **_ORDERING_ALIASES_COMMON,
    "type": "relationship_type",
    "label": "objectLabel",
    "start": "start_time",
    "stop": "stop_time",
    "target": "toName",
}

#: Relationship types, lower case (#4532). ``stixDomainObjects`` ignores a
#: type that is no domain object and answers every domain object instead, so
#: ``list_opencti_entities`` refuses these and names the relationship tool.
_RELATIONSHIP_TYPE_NAMES: frozenset[str] = frozenset(
    {
        "relationship", "stix-relationship", "stix-core-relationship", "stix-sighting-relationship",
        "stix-ref-relationship", "sighting", "targets", "uses", "located-at", "related-to",
        "technology-from", "technology-to", "technology", "transferred-to", "demonstrates", "mitigates",
        "impersonates", "indicates", "comes-after", "attributed-to", "variant-of", "part-of",
        "employed-by", "resides-in", "citizen-of", "national-of", "drops", "delivers", "compromises",
        "belongs-to", "based-on", "communicates-with", "amplifies", "analyses-of", "authored-by",
        "beacons-to", "characterizes", "consists-of", "interpreted-by", "controls", "cooperates-with",
        "derived-from", "downloads", "has", "owns", "hosts", "publishes", "duplicate-of", "contains",
        "exfiltrates-to", "exploits", "investigates", "originates-from", "participates-in", "detects",
        "remediates", "resolves-to", "revoked-by", "subnarrative-of", "subtechnique-of", "known-as",
        "reports-to", "supports", "has-covered",
    }
)  # fmt: skip


def _relationship_type_refusal(types: Any) -> str | None:
    """The error of a relationship type given to ``list_opencti_entities``, ``None`` otherwise."""
    wanted = [types] if isinstance(types, str) else list(types or [])
    found = [str(t).strip() for t in wanted if str(t).strip().lower() in _RELATIONSHIP_TYPE_NAMES]
    if not found:
        return None
    return (
        f"Error: {', '.join(found)} is a relationship type, not a domain object type: "
        "list_opencti_entities lists domain objects only. List or count relationships with "
        "list_opencti_relationships (relationship_types, filters, count_only; entity_id optional)."
    )


def _relationship_record(node: dict[str, Any]) -> dict[str, Any]:
    """One relationship as a flat record for ``structured`` and ``to_workset`` splits."""
    ends = {side: node.get(side) or {} for side in ("from", "to")}
    creators = ", ".join(str(c.get("name")) for c in node.get("creators") or [] if c and c.get("name"))
    return {
        "id": node.get("id"),
        "relationship_type": node.get("relationship_type"),
        "from_id": ends["from"].get("id"),
        "from_type": ends["from"].get("entity_type"),
        "to_id": ends["to"].get("id"),
        "to_type": ends["to"].get("entity_type"),
        "start_time": node.get("start_time"),
        "stop_time": node.get("stop_time"),
        "confidence": node.get("confidence"),
        "created_at": node.get("created_at"),
        "creator": creators or None,
    }


def _default_ordering(search: str | None) -> str:
    """The ``orderBy`` of a call that names none: relevance for a keyword search.

    OpenCTI ranks the matches of a ``search`` by ``_score`` (its own search
    page sorts by it); sending ``created_at`` instead returns the newest of
    possibly thousands of keyword matches, not the best ones. Without a
    keyword there is no score, so the newest come first.
    """
    return "_score" if (search or "").strip() else "created_at"


# A MITRE ATT&CK identifier OpenCTI stores in ``x_mitre_id``, by the entity
# type that carries it: a technique or sub-technique (T1557, T1557.001) or a
# mitigation (M1037). Groups, software and campaigns keep theirs in external
# references only, so they are not matched here.
_MITRE_ID_TYPES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^T\d{4}(?:\.\d{3})?$", re.IGNORECASE), "Attack-Pattern"),
    (re.compile(r"^M\d{4}$", re.IGNORECASE), "Course-Of-Action"),
)


def _mitre_id_lookup(search: str | None, types: list[str] | None) -> tuple[str, str] | None:
    """``(MITRE ID upper-cased, entity type)`` when *search* is one MITRE ID the *types* allow.

    A full-text search ranks a MITRE ID as free text by ``_score``: T1557
    returns the Mobile technique sharing its name first and the Enterprise
    one outside the first page. The search tools look the ID up exactly
    first; ``None`` when the keyword is no MITRE ID or the types exclude the
    type that carries it.
    """
    keyword = (search or "").strip()
    for pattern, entity_type in _MITRE_ID_TYPES:
        if pattern.match(keyword):
            if types and entity_type not in types:
                return None
            return keyword.upper(), entity_type
    return None


def _exact_first(exact: list[dict[str, Any]], ranked: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """The exact MITRE ID hits, then the ranked hits not already listed, cut at *limit*."""
    seen = {node.get("id") for node in exact}
    merged = exact + [node for node in ranked if node.get("id") not in seen]
    return merged[:limit]


def _mitre_id_filter(mitre_id: str, entity_type: str) -> dict[str, Any]:
    """The FilterGroup of an exact ``x_mitre_id`` lookup on one entity type."""
    return {
        "mode": "and",
        "filters": [
            {"key": "entity_type", "values": [entity_type], "operator": "eq", "mode": "or"},
            {"key": "x_mitre_id", "values": [mitre_id], "operator": "eq", "mode": "or"},
        ],
        "filterGroups": [],
    }


def _resolve_ordering(
    order_by: str | None,
    valid: tuple[str, ...],
    aliases: dict[str, str],
    enum_name: str,
    search: str | None = None,
) -> tuple[str, str | None]:
    """Return ``(key, error)``: the enum key ``order_by`` names, or an error listing them.

    A key of the enum passes as is, an alias or a case variant is mapped, an
    empty value falls back to :func:`_default_ordering` (``_score`` with a
    *search*, else ``created_at``); anything else is refused before the call
    with the valid values, so the agent corrects it in one step.
    """
    raw = (order_by or "").strip()
    if not raw:
        return _default_ordering(search), None
    if raw in valid:
        return raw, None
    lowered = raw.lower()
    if lowered in aliases:
        return aliases[lowered], None
    for key in valid:
        if key.lower() == lowered:
            return key, None
    return raw, (f"Error: order_by '{raw}' is not a value of OpenCTI's {enum_name}. Valid values: {', '.join(valid)}.")


def _storage_url(base_url: str, kind: str, file_id: str) -> str:
    """An OpenCTI file URL: ``kind`` is ``get`` (download) or ``view`` (in the browser)."""
    return f"{base_url}/storage/{kind}/{quote(str(file_id), safe='')}"


#: The tool that reads an OpenCTI file's content. Not every surface offers it
#: (the platform MCP server does not, an agent's tool scope may drop it), so a
#: text that points at it does so only where it is offered.
_DOWNLOAD_FILE_TOOL = "download_opencti_file"

# The provenance links ``create_opencti_indicators_from_collected`` writes from
# each converted rule (#3457): ``derived-from`` its source indicators (a
# built-in Indicator to Indicator relationship of OpenCTI's schema,
# opencti-graphql src/database/stix.ts), ``indicates`` the threat entities of
# the package. ``related-to`` is read too, so a source already linked that way
# by hand is not linked twice.
_RULE_SOURCE_LINK = "derived-from"

# The item keys the Detection Rule Converter answers with (its seeded persona,
# opencti-detection-rule-converter.md), read by the bulk writer when the item
# lacks the default key and no field_map names another one (#5970).
_CONVERTER_ALIASES = {"name": "rule_name", "pattern": "converted_rule"}
_RULE_LINK_TYPES = (_RULE_SOURCE_LINK, "related-to", "indicates")
_RULE_RECONCILED_LINK_TYPES = (_RULE_SOURCE_LINK, "indicates")

# The marking fields read to compare markings (#3816): the order of a marking
# within its definition type says which of two is stricter.
_OBJECT_MARKING_FIELDS = "id standard_id definition definition_type x_opencti_order"
#: Ids read per list query (#3918). OpenCTI's GraphQL armor allows at most 2
#: calls of one root field per document, so ids are never read one alias each:
#: one list root field per document, filtered on the special key ``ids``
#: (internal, standard and STIX ids), the id list as one variable.
_IDS_PER_QUERY = 100
#: Pages read per list query, a bound when one id names several objects.
_ID_QUERY_PAGES = 5
#: Unread ids listed per reason in a markings receipt (#3914).
_UNREAD_IDS_SHOWN = 20


def _ids_filter(ids: list[str]) -> dict[str, Any]:
    """The filter group matching any of *ids* as internal, standard or STIX id (#3918)."""
    return {
        "mode": "and",
        "filters": [{"key": "ids", "values": list(ids), "operator": "eq", "mode": "or"}],
        "filterGroups": [],
    }


def _node_ids(node: dict[str, Any]) -> set[str]:
    """Every id a node answers to (internal, standard, STIX), lower case."""
    keys = [node.get("id"), node.get("standard_id"), *(node.get("x_opencti_stix_ids") or [])]
    return {str(key).lower() for key in keys if key}


def _unread_by_reason(unread: list[str], reasons: dict[str, str]) -> str:
    """Unread ids grouped by why they were not read, with counts (#3914).

    ``not found: 2 (a, b); error: Forbidden: 1 (c)``, at most
    ``_UNREAD_IDS_SHOWN`` ids per reason, the rest counted.
    """
    groups: dict[str, list[str]] = {}
    for ident in unread:
        groups.setdefault(reasons.get(ident) or "not read", []).append(ident)
    parts = []
    for reason, idents in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        shown = ", ".join(idents[:_UNREAD_IDS_SHOWN])
        more = f", {len(idents) - _UNREAD_IDS_SHOWN} more" if len(idents) > _UNREAD_IDS_SHOWN else ""
        parts.append(f"{reason}: {len(idents)} ({shown}{more})")
    return "; ".join(parts)


def _offers_file_download(surface: tuple[ToolDefinition, ...] | list[ToolDefinition] | None) -> bool:
    """Whether *surface* offers :data:`_DOWNLOAD_FILE_TOOL` under that exact name.

    ``None`` (outside an agent loop, nothing is known) offers nothing; a
    multi-instance surface offers only suffixed names, which this text does
    not spell.
    """
    return any(tool.name == _DOWNLOAD_FILE_TOOL for tool in surface or ())


#: The most objects one ``get_opencti_container_full`` page holds; the rest
#: of a larger container is read by cursor (``after``).
_CONTAINER_PAGE_MAX = 1000


def _container_page_summary(
    *,
    shown: int,
    total: int,
    first: int,
    after: str | None,
    next_cursor: str | None,
    type_filter: list[str] | None,
) -> str:
    """The closing line of a ``get_opencti_container_full`` page.

    It names the next call when OpenCTI has more objects: the cursor, and
    a larger ``limit`` only while the limit is under the page maximum, so
    the hint never asks for a value the tool refuses.
    """
    scope = f" of type {', '.join(type_filter)}" if type_filter else ""
    if next_cursor is None:
        if not after and shown >= total:
            return f"\nTotal objects{scope}: {total}"
        if after:
            return f"\n(Showing {shown} objects{scope}: the last page of {total}.)"
        return f"\n(Showing {shown} of {total} objects{scope}.)"
    larger = f", limit={_CONTAINER_PAGE_MAX} for fewer pages" if first < _CONTAINER_PAGE_MAX else ""
    return f'\n(Showing {shown} of {total} objects{scope}. Next page: call again with after="{next_cursor}"{larger}.)'


#: The views of ``get_opencti_container_full`` in a draft (#5111).
_CONTAINER_VIEWS = ("draft", "live", "both")

#: Asked on each container member while the run works in a draft: OpenCTI's
#: per-object draft state (``create``, ``update``, ``update_linked``, ``delete``).
_DRAFT_VERSION_SELECTION = (
    "... on StixCoreObject { draftVersion { draft_operation } } "
    "... on StixCoreRelationship { draftVersion { draft_operation } } "
)

#: The member ids of a container, for the ``both`` comparison.
_CONTAINER_MEMBER_IDS_QUERY = (
    "query ContainerMemberIds($id: String!, $first: Int, $after: ID, $types: [String]) { "
    "stixDomainObject(id: $id) { ... on Container { "
    "objects(first: $first, after: $after, types: $types) { edges { node { "
    "... on BasicObject { id } ... on BasicRelationship { id } } } "
    "pageInfo { hasNextPage } } } } }"
)


def _with_draft_version(query: str) -> str:
    """*query* with the draft state asked on every container member node."""
    anchor = "... on BasicRelationship { id entity_type } "
    return query.replace(anchor, anchor + _DRAFT_VERSION_SELECTION)


#: The ``draft_operation`` of a live member the draft's container no longer holds.
_REMOVED_FROM_CONTAINER = "removed_from_container"


def _mark_draft_member(node: dict[str, Any], live_ids: set[str]) -> None:
    """Set ``draft_operation`` (``live`` when absent) and ``membership`` on a draft-read member.

    A member the draft deletes is ``draft-removed``; otherwise it is ``live``
    when the live container holds it (*live_ids*), else ``draft-added``.
    """
    operation = (node.pop("draftVersion", None) or {}).get("draft_operation") or "live"
    node["draft_operation"] = operation
    if operation == "delete":
        node["membership"] = "draft-removed"
    else:
        node["membership"] = "live" if node.get("id") in live_ids else "draft-added"


def _draft_member_marker(node: dict[str, Any]) -> str:
    """The marker a member's text line carries in a draft read."""
    operation = node.get("draft_operation")
    shown = {"live", "create", "delete", _REMOVED_FROM_CONTAINER, None}
    return f" [{node['membership']}" + ("" if operation in shown else f", draft_operation {operation}") + "]"


async def _container_member_nodes(
    client: Any,
    base_url: str,
    headers: Any,
    query: str,
    container_id: str,
    type_filter: list[str] | None,
    *,
    live: bool,
) -> tuple[list[dict[str, Any]], bool, str | None]:
    """The first ``_CONTAINER_PAGE_MAX`` member nodes of a container, live or in the run's draft.

    The flag is true when the container holds more members than that window.
    """
    data, err = await _graphql(
        client,
        base_url,
        headers,
        query,
        {"id": container_id, "first": _CONTAINER_PAGE_MAX, "after": None, "types": type_filter},
        live=live,
    )
    if err:
        return [], False, err
    objects = (data.get("stixDomainObject") or {}).get("objects") or {}
    if not isinstance(objects, dict):
        return [], False, None
    edges = objects.get("edges", [])
    more = bool((objects.get("pageInfo") or {}).get("hasNextPage"))
    return [e["node"] for e in edges if e.get("node")], more, None


def _membership_window_note() -> str:
    """The line a marked read carries when a side holds more members than the compared window."""
    return (
        f"Note: membership markers compare the first {_CONTAINER_PAGE_MAX} members of the live "
        "container and of the draft; this container holds more, so a marker outside that "
        "window may be wrong (a live member marked draft-added, or a member the draft still "
        "holds marked draft-removed)."
    )


def _container_full_description(file_download_offered: bool) -> str:
    """The ``get_opencti_container_full`` description for a surface."""
    files = (
        f"attached files (with IDs for download via {_DOWNLOAD_FILE_TOOL})"
        if file_download_offered
        else "attached files (with IDs and download links)"
    )
    return (
        "Get the full contents of an OpenCTI container (Report, Grouping, "
        "Note, Observed-Data, Opinion, Case-Incident, Case-Rfi, Case-Rft, "
        "Feedback) with all contained entities and relationships resolved. "
        "Returns the container header (name, description, content, author, "
        f"published date), {files}, then two sections: "
        "Entities (ID, type, representative name, description) and "
        "Relationships (ID, relationship type, description, start and stop "
        "time, from/to with ID, type and name). Use this to understand the full context of "
        "a report, case, or grouping. In a draft the read is the draft's view, each member "
        "marked live, draft-added or draft-removed; view=live reads the live container."
    )


# ── Shared STIX core-object metadata (createdBy / markings / labels / refs) ──
# Every SDO / SCO / SRO ``*AddInput`` in OpenCTI accepts the same author,
# marking, label, organization and external-reference fields. They all expect
# **IDs** (internal or STIX), never display names: markings given by name are
# resolved first (``_resolve_object_marking``, #3480). Centralised here so every
# create tool exposes them consistently (instead of each tool silently dropping
# TLP markings, labels and authorship).


def _apply_stix_metadata(
    input_data: dict[str, Any],
    *,
    created_by: str = "",
    object_marking: list[str] | None = None,
    object_label: list[str] | None = None,
    object_organization: list[str] | None = None,
    external_references: list[str] | None = None,
) -> None:
    """Attach common STIX core-object metadata to a mutation ``input`` dict.

    Only non-empty values are set, so the default behaviour of every caller is
    unchanged when the agent does not pass these optional fields.
    """
    if created_by:
        input_data["createdBy"] = created_by
    if object_marking:
        input_data["objectMarking"] = object_marking
    if object_label:
        input_data["objectLabel"] = object_label
    if object_organization:
        input_data["objectOrganization"] = object_organization
    if external_references:
        input_data["externalReferences"] = external_references


#: JSON-schema fragment exposing the shared metadata fields on every create
#: tool. Spread into each ToolDefinition ``properties`` with ``**``.
_STIX_METADATA_PROPS: dict[str, Any] = {
    "created_by": {
        "type": "string",
        "description": (
            "Author identity ID (createdBy) — the OpenCTI internal/STIX id of the authoring identity. ID, not a name."
        ),
        "default": "",
    },
    "object_marking": {
        "type": "array",
        "items": {"type": "string"},
        "description": "Marking definitions: internal id, STIX id or name such as TLP:CLEAR.",
    },
    "object_label": {
        "type": "array",
        "items": {"type": "string"},
        "description": (
            "Label IDs to attach. IDs, not names — use add_opencti_label for name-based (auto-creating) labelling."
        ),
    },
    "external_references": {
        "type": "array",
        "items": {"type": "string"},
        "description": "External-reference IDs to attach.",
    },
}


# ── Instance-defined fields (schemaAttributes) ──
# A create tool's own parameters are a fixed list, while an OpenCTI instance
# makes more fields mandatory and adds its custom fields. The agent reads them
# with ``get_opencti_schema_attributes`` and passes them in ``attributes``,
# keyed by the name that tool returns.

#: OpenCTI's prefix of a custom field name (``CUSTOM_FIELD_PREFIX``): such a
#: field is no input field of the type, its value goes in ``customFieldValues``.
_CUSTOM_FIELD_PREFIX = "x_opencti_cf_"

#: The generic field patch of a STIX domain object.
_GENERIC_FIELD_PATCH = """
mutation UpdateSDO($id: ID!, $input: [EditInput]!) {
    stixDomainObjectEdit(id: $id) {
        fieldPatch(input: $input) { id entity_type updated_at }
    }
}
"""
#: Types whose own patch mutation applies rules the generic one skips, as
#: ``entity_type -> (result key, mutation)``. An indicator's
#: (``indicatorEditField``) restarts its decay from the new score and moves
#: ``valid_until``; patched generically, a raised score keeps the old decay
#: base and the decay manager revokes the indicator again.
_TYPED_FIELD_PATCH: dict[str, tuple[str, str]] = {
    "Indicator": (
        "indicatorFieldPatch",
        """
mutation IndicatorFieldPatch($id: ID!, $input: [EditInput!]!) {
    indicatorFieldPatch(id: $id, input: $input) { id entity_type updated_at }
}
""",
    ),
}

#: Input fields that choose WHICH object a creation writes rather than what it
#: holds: ``update`` force-merges every matching existing entity (an
#: irreversible merge, guarded in ``merge_opencti_entities``), and the STIX ids
#: and upsert operations pick the object an upsert lands on. Never taken from
#: ``attributes``, even where ``schemaAttributes`` lists them.
_WRITE_TARGET_FIELDS = frozenset({"update", "stix_id", "x_opencti_stix_ids", "upsertOperations"})

#: A mandatory field OpenCTI fills itself at creation although
#: ``schemaAttributes`` gives it no default: the creation applies the user's
#: default markings (``objectMarking``'s default is a flag, not an id).
_FILLED_AT_CREATION = frozenset({"objectMarking"})

#: The capabilities that let OpenCTI create an object without its mandatory
#: fields (``isAllowedToBypassMandatory``): the preflight refuses no holder.
_MANDATORY_BYPASS_CAPABILITIES = frozenset({"BYPASS", "KNOWLEDGE_KNUPDATE_KNBYPASSFIELDS"})

#: The stored key of a custom field's value, per ``field_type``
#: (``getCustomFieldValueField``): an edit sends ``{field_name, <key>: value}``.
_CUSTOM_VALUE_KEYS: dict[str, str] = {
    "integer": "int_value",
    "decimal": "float_value",
    "string": "string_value",
    "markdown": "string_value",
    "boolean": "boolean_value",
    "date": "date_value",
    "select": "select_value",
    "multi_select": "select_values",
}

#: How long a run keeps the fields of a type it read (seconds).
_SCHEMA_CACHE_TTL_S = 60.0

#: OpenCTI's ``int_value`` is a GraphQL Int: a 32-bit signed integer.
_INT32 = (-(2**31), 2**31 - 1)

#: The sentence the create tools' descriptions end with.
_READ_FIELDS_FIRST = (
    " When this instance's mandatory or custom fields for the type are not "
    "known, call get_opencti_schema_attributes first and pass them in "
    "'attributes': a creation missing a mandatory field is refused."
)

#: The sentence the update tools' descriptions end with.
_CUSTOM_FIELD_EDIT_NOTE = (
    " A custom field (x_opencti_cf_..., listed by get_opencti_schema_attributes) "
    "is set by its name, the value checked against the field's type, bounds and "
    "options; an empty value clears it."
)

#: A native field name, safe to select in a GraphQL document.
_FIELD_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

#: JSON-schema fragment of the ``edits`` argument of the update tools.
_FIELD_EDITS_PROP: dict[str, Any] = {
    "type": "array",
    "description": "Instead of value, on a long text field (content, description): find/replace on the stored text, each find unique unless replace_all; all or nothing",
    "items": {
        "type": "object",
        "properties": {
            "find": {"type": "string"},
            "replace": {"type": "string"},
            "replace_all": {"type": "boolean"},
        },
        "required": ["find", "replace"],
    },
}


def _edits_summary(edits: list[editing.Edit], replacements: list[int]) -> str:
    """The answer's tail for a find/replace update: edits, occurrences, characters moved."""
    removed = sum(len(e.find) * n for e, n in zip(edits, replacements, strict=True))
    added = sum(len(e.replace) * n for e, n in zip(edits, replacements, strict=True))
    return (
        f" {len(edits)} edit(s) applied, {sum(replacements)} occurrence(s): "
        f"{removed:,} characters removed, {added:,} added; the rest of the field is unchanged."
    )


#: JSON-schema fragment of the ``attributes`` argument of the create tools.
_SCHEMA_ATTRIBUTES_PROPS: dict[str, Any] = {
    "attributes": {
        "type": "object",
        "additionalProperties": True,
        "description": (
            "Other fields of the object, keyed by the field name "
            "get_opencti_schema_attributes returns for the type: a field made "
            "mandatory on this instance, a custom field (x_opencti_cf_...), or "
            "another field of the type this tool has no parameter for. A ref "
            "field takes IDs; a multiple field takes a list. A name that is no "
            "field of the type, a field this tool already sets through its own "
            "parameters, and a custom value of the wrong type are refused."
        ),
    },
}


def _attributes_shape_refusal(input_data: dict[str, Any], attributes: Any) -> str | None:
    """Why ``attributes`` cannot be used whatever the type's fields, or ``None``."""
    if not isinstance(attributes, dict):
        return "Error: 'attributes' must be an object of field name to value."
    if any(not isinstance(k, str) or not k.strip() for k in attributes):
        return "Error: every key of 'attributes' must be a field name."
    target = sorted(k for k in attributes if k in _WRITE_TARGET_FIELDS)
    if target:
        return (
            f"Error: {', '.join(target)} cannot be given in 'attributes': they choose "
            "which existing object the creation writes to (an upsert, a merge), not "
            "a field of the new object."
        )
    clashes = sorted(k for k in attributes if k in input_data)
    if clashes:
        return (
            f"Error: {', '.join(clashes)} already set by this tool's own "
            "parameters; give each field once, outside 'attributes'."
        )
    return None


def _coerce_custom_value(definition: dict[str, Any], value: Any) -> tuple[list[Any], str | None]:
    """*value* as the list OpenCTI stores for the custom field *definition*, or why not.

    OpenCTI drops a custom value of the wrong type with only a log line and
    still creates the object, so the type is checked here, as its validator
    does (``verifyAddInputValueType``): one value unless ``multi_select``,
    an integer within 32 bits, a finite number, a boolean, an RFC 3339
    date-time, a string, an option of a select. A string holding a number or
    a boolean is read as one: an edit tool takes strings only. Bounds and
    select options are checked too, so a refusal comes before the call.
    """
    name = definition.get("name") or "?"
    kind = str(definition.get("field_type") or "")
    values = value if isinstance(value, list) else [value]
    if kind != "multi_select" and len(values) != 1:
        return [], f"{name} takes a single value"
    out: list[Any] = []
    for v in values:
        if kind == "integer":
            if isinstance(v, str) and re.fullmatch(r"[+-]?\d+", v.strip()):
                v = int(v)
            if isinstance(v, bool) or not isinstance(v, int) or not _INT32[0] <= v <= _INT32[1]:
                return [], f"{name} takes a 32-bit integer, got {v!r}"
        elif kind == "decimal":
            if isinstance(v, str):
                try:
                    v = float(v)
                except ValueError:
                    return [], f"{name} takes a number, got {v!r}"
            if isinstance(v, bool) or not isinstance(v, int | float) or v != v or v in (float("inf"), float("-inf")):
                return [], f"{name} takes a number, got {v!r}"
        elif kind == "boolean":
            if isinstance(v, str) and v.strip().lower() in ("true", "false"):
                v = v.strip().lower() == "true"
            if not isinstance(v, bool):
                return [], f"{name} takes true or false, got {v!r}"
        elif kind == "date":
            if not isinstance(v, str) or "T" not in v:
                return [], f"{name} takes an RFC 3339 date-time such as 2026-11-25T00:00:00Z, got {v!r}"
            try:
                datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
            except ValueError:
                return [], f"{name} takes an RFC 3339 date-time such as 2026-11-25T00:00:00Z, got {v!r}"
        elif kind in ("string", "markdown", "select", "multi_select") and not isinstance(v, str):
            return [], f"{name} takes text, got {v!r}"
        options = definition.get("select_options") or []
        if kind in ("select", "multi_select") and options and v not in options:
            return [], f"{name} takes one of {', '.join(map(str, options))}, got {v!r}"
        if kind in ("integer", "decimal"):
            low, high = definition.get("min_value"), definition.get("max_value")
            if low is not None and v < low:
                return [], f"{name} takes a value of at least {low}, got {v!r}"
            if high is not None and v > high:
                return [], f"{name} takes a value of at most {high}, got {v!r}"
        out.append(v)
    return out, None


def _custom_field_edit_value(definition: dict[str, Any], values: list[Any]) -> dict[str, Any]:
    """The stored-format entry an edit of ``custom_field_values`` sends."""
    kind = str(definition.get("field_type") or "")
    key = _CUSTOM_VALUE_KEYS.get(kind, "string_value")
    return {"field_name": definition.get("name"), key: values if kind == "multi_select" else values[0]}


def _definition_by_name(definitions: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Custom field definitions by technical name and by alias, as OpenCTI resolves them."""
    found: dict[str, dict[str, Any]] = {}
    for d in definitions:
        for n in [d.get("name"), *(d.get("aliases") or [])]:
            if n:
                found.setdefault(str(n), d)
    return found


#: The stored value keys of ``CustomFieldValue``, read with every entity.
_CUSTOM_VALUES_SELECTION = (
    "customFieldValues { field_name string_value int_value float_value"
    " boolean_value date_value select_value select_values }"
)


def _custom_value_lines(values: list[dict[str, Any]], labels: dict[str, str]) -> list[str]:
    """The custom field values of an object, one line each, labelled when the label is known."""
    lines: list[str] = []
    for v in values:
        name = str(v.get("field_name") or "")
        stored = next(
            (v[k] for k in ("select_values", *dict.fromkeys(_CUSTOM_VALUE_KEYS.values())) if v.get(k) is not None),
            None,
        )
        if stored is None:
            continue
        shown = ", ".join(map(str, stored)) if isinstance(stored, list) else str(stored)
        label = labels.get(name)
        lines.append(f"  - {name}" + (f" ({label})" if label and label != name else "") + f": {shown}")
    return ["Custom fields:", *lines] if lines else []


def _missing_mandatory(fields: dict[str, dict[str, Any]], input_data: dict[str, Any]) -> list[dict[str, Any]]:
    """The fields this instance makes mandatory that the creation leaves empty, with no default."""
    given = {k for k, v in input_data.items() if v not in (None, "", [])}
    given |= {str(c.get("field_name")) for c in input_data.get("customFieldValues") or []}
    return [
        f
        for name, f in fields.items()
        if f.get("mandatory") and name not in given and name not in _FILLED_AT_CREATION and not f.get("defaultValues")
    ]


def _is_legacy_schema_attributes(err: str | None) -> bool:
    """An OpenCTI before 7.261124.0 refuses ``schemaAttributes(entityType: ...)``."""
    return bool(err) and "Unknown argument" in str(err) and "entityType" in str(err)


def _schema_attribute(raw: dict[str, Any]) -> dict[str, Any]:
    """One ``TypeAttribute`` of ``schemaAttributes``, in the shape the tool answers."""
    name = str(raw.get("name") or "")
    return {
        "name": name,
        "type": raw.get("type") or "",
        "label": raw.get("label") or "",
        "description": raw.get("description") or "",
        "mandatory": bool(raw.get("mandatory")),
        "multiple": bool(raw.get("multiple")),
        "default_values": [
            {"id": d.get("id"), "name": d.get("name")} for d in raw.get("defaultValues") or [] if isinstance(d, dict)
        ],
        "custom_field": name.startswith(_CUSTOM_FIELD_PREFIX),
    }


def _schema_attribute_line(attribute: dict[str, Any]) -> str:
    kind = [k for k in (attribute["type"], "multiple" if attribute["multiple"] else "") if k]
    if attribute["custom_field"]:
        kind.append("custom field")
    line = f"- {attribute['name']}" + (f" ({', '.join(kind)})" if kind else "")
    label = attribute["label"]
    if label and label != attribute["name"]:
        line += f" — {label}"
    if attribute["description"]:
        line += f": {attribute['description']}"
    defaults = [
        d["name"] if not d["id"] or d["id"] == d["name"] else f"{d['name']} (id {d['id']})"
        for d in attribute["default_values"]
    ]
    if defaults:
        line += f" Default: {', '.join(str(d) for d in defaults)}."
    return line


def _schema_attributes_answer(
    entity_type: str,
    attributes: list[dict[str, Any]],
    *,
    mandatory_only: bool,
    note: str = "",
    stix_filter_keys: list[str] | None = None,
) -> ToolResult:
    """The answer of ``get_opencti_schema_attributes``: mandatory fields first.

    *stix_filter_keys* are the custom-field keys STIX filters (playbooks, live
    streams, triggers) take for the type, a list OpenCTI keeps apart.
    """
    mandatory = [a for a in attributes if a["mandatory"]]
    optional = [] if mandatory_only else [a for a in attributes if not a["mandatory"]]
    lines = [f"Fields of {entity_type} on this OpenCTI: {len(attributes)}, {len(mandatory)} mandatory at creation."]
    if note:
        lines.append(note)
    lines.append("Mandatory:" if mandatory else "Mandatory: none.")
    lines.extend(_schema_attribute_line(a) for a in mandatory)
    if optional:
        lines.append("Optional:")
        lines.extend(_schema_attribute_line(a) for a in optional)
    lines.append(
        "A field the create tool has no parameter for (a custom field included) goes in "
        "its 'attributes' argument, keyed by the name above; a ref field takes IDs."
    )
    if stix_filter_keys:
        lines.append(
            "Custom-field keys of STIX filters (playbooks, live streams, triggers) for "
            f"{entity_type}: {', '.join(stix_filter_keys)}."
        )
    shown = mandatory + optional
    return ToolResult(
        tool_call_id="",
        content="\n".join(lines),
        structured={
            "entity_type": entity_type,
            "attributes": shown,
            "stix_filter_keys": list(stix_filter_keys or []),
        },
    )


# STIX 2.1 ``standard_id`` pattern — ``<type>--<uuid>`` (e.g.
# ``intrusion-set--7e3b...``). Widget ``id`` / ``layout.i`` are bare UUIDs
# (no ``type--`` prefix), so they never match — only genuine entity references
# embedded in widget filters do.
_STIX_ID_RE = re.compile(
    r"^[a-z0-9]+(?:-[a-z0-9]+)*--"
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)

# Relationship-like STIX objects cannot be resolved via ``stixCoreObject`` and
# are virtually never used as dashboard filter targets, so they are excluded
# from the dashboard existence check to avoid false "missing" verdicts.
_NON_CORE_STIX_PREFIXES = ("relationship--", "sighting--")


def _collect_dashboard_stix_ids(node: Any) -> set[str]:
    """Recursively collect every STIX ``standard_id`` referenced inside a
    dashboard widget map.

    Walks the entire widget structure (filter values such as ``regardingOf``
    ids, ``toId``, ``fromId``, ``objects`` …) and returns the set of STIX core
    object IDs that should resolve to a real entity in OpenCTI.
    """
    found: set[str] = set()
    if isinstance(node, str):
        if _STIX_ID_RE.match(node) and not node.startswith(_NON_CORE_STIX_PREFIXES):
            found.add(node)
    elif isinstance(node, dict):
        for value in node.values():
            found |= _collect_dashboard_stix_ids(value)
    elif isinstance(node, (list, tuple)):
        for item in node:
            found |= _collect_dashboard_stix_ids(item)
    return found


#: A dashboard export read from a file of the run (import_opencti_dashboard).
_MAX_DASHBOARD_FILE_BYTES = 10 * 1024 * 1024
# Merge participants: OpenCTI's backend imposes no count limit, so this mirrors
# the 2-4 range its own merge toolbar allows, keeping an irreversible action
# human-sized.
_MERGE_MAX_PARTICIPANTS = 4
# Distinct ids looked up by the preflight before the participant cap can be
# checked on resolved entities: aliases collapse, so the raw list may exceed the
# cap, but not by enough to fan out into an unbounded number of lookups.
_MERGE_MAX_PREFLIGHT_IDS = 2 * _MERGE_MAX_PARTICIPANTS


def _merge_cap_refusal(participants: int) -> str:
    return (
        f"❌ Refusing to merge {participants} entities at once (limit "
        f"{_MERGE_MAX_PARTICIPANTS}, matching the OpenCTI merge "
        "toolbar). Merge cannot be undone - split this into smaller "
        "batches so each one stays reviewable."
    )


# JavaScript's ``String.prototype.trim()`` set (WhiteSpace + LineTerminator).
# Python's ``str.strip()`` differs: it also drops U+001C-U+001F and U+0085 and
# keeps U+FEFF.
_JS_TRIM_CHARS = "\t\n\v\f\r \xa0\u1680\u2028\u2029\u202f\u205f\u3000\ufeff" + "".join(map(chr, range(0x2000, 0x200B)))


def _label_identity(value: str) -> str:
    """The identity OpenCTI gives a label value.

    OpenCTI derives a label's standard_id from ``normalizeName(value)`` =
    ``value.toLowerCase().trim()``: two values are one label exactly when this
    matches. Never case folding, and never the accent folding the ``value``
    filter applies to its hits.
    """
    return (value or "").lower().strip(_JS_TRIM_CHARS)


def _match_label(edges: list[dict], label_name: str) -> dict | None:
    """The label among *edges* that OpenCTI holds as *label_name*.

    An exact value wins; otherwise the one with the same ``_label_identity``.
    Not ``casefold()``, which is broader (``straße`` == ``strasse``), and not
    the accent folding the lookup filter applies to its hits (``cafe`` for
    ``café``): OpenCTI keeps those apart.
    """
    for edge in edges:
        if edge.get("value") == label_name and edge.get("id"):
            return edge
    identity = _label_identity(label_name)
    for edge in edges:
        if _label_identity(str(edge.get("value") or "")) == identity and edge.get("id"):
            return edge
    return None


# ``label(id:)`` also takes a label NAME: OpenCTI resolves it to the standard_id
# of ``normalizeName(name)``, the same lookup ``labelAdd`` uses to return an
# existing label (``domain/label.js`` ``findById``, unchanged from 5.7 to 7.x).
# An id-shaped argument (UUID or STIX id) is loaded as an id instead.
_LABEL_BY_NAME_QUERY = """
query LabelByName($id: String!) {
    label(id: $id) { id value color }
}
"""

# The ``value`` filter folds case AND accents, so it can return several labels
# OpenCTI holds apart; its hits are the fallback and the near-match hints.
_LABEL_BY_VALUE_QUERY = """
query FindLabel($filters: FilterGroup) {
    labels(filters: $filters, first: 5) {
        edges { node { id value color } }
    }
}
"""


def _is_permission_failure(error: str) -> bool:
    """True for a GraphQL failure ``_describe_graphql_failure`` rendered as a refusal."""
    return "FORBIDDEN_ACCESS" in error or "permission denied" in error.lower()


async def _find_label(
    client: httpx.AsyncClient,
    base_url: str,
    headers: dict[str, str],
    label_name: str,
    *,
    live: bool = False,
) -> tuple[dict | None, list[dict], str | None]:
    """The label OpenCTI holds as *label_name*, the folded hits, and an error.

    The identity lookup comes first: the folded ``value`` filter returns at most
    a page of hits in no set order, so with many accent variants it could miss
    the one label that matches. The filter runs only when the identity lookup
    finds no label with this identity (for instance a value that is itself
    id-shaped), and its hits are returned so a refused create can name them.
    """
    # ``live`` only when asked: the knowledge tools' lookups keep the call
    # shape their test doubles and the draft path expect.
    live_kw: dict[str, Any] = {"live": True} if live else {}
    data, err = await _graphql(client, base_url, headers, _LABEL_BY_NAME_QUERY, {"id": label_name}, **live_kw)
    if err:
        return None, [], err
    label = data.get("label")
    # An id-shaped name is loaded as an id, which can be ANOTHER label's: only
    # a label that is this name counts.
    if (
        isinstance(label, dict)
        and label.get("id")
        and _label_identity(str(label.get("value") or "")) == _label_identity(label_name)
    ):
        return label, [], None
    value_filter = {
        "mode": "and",
        "filters": [{"key": "value", "values": [label_name]}],
        "filterGroups": [],
    }
    data, err = await _graphql(client, base_url, headers, _LABEL_BY_VALUE_QUERY, {"filters": value_filter}, **live_kw)
    if err:
        return None, [], err
    edges = _edges(data, "labels")
    return _match_label(edges, label_name), edges, None


# Platform configuration and draft lifecycle documents of the label and draft
# tools (``list_opencti_labels``, ``create_opencti_label``,
# ``apply_opencti_draft``, ``delete_opencti_draft``).
_LABELS_LIST_QUERY = """
query ListLabels($search: String, $first: Int, $after: ID) {
    labels(search: $search, first: $first, after: $after, orderBy: value, orderMode: asc) {
        edges { node { id value color } }
        pageInfo { endCursor hasNextPage globalCount }
    }
}
"""

_LABEL_CREATE_MUTATION = """
mutation CreateLabel($input: LabelAddInput!) {
    labelAdd(input: $input) { id value color }
}
"""

_LABEL_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
# The fields each action of manage_opencti_label reads; any other field is refused.
_LABEL_APPLIES: dict[str, frozenset[str]] = {
    "update": frozenset({"label", "value", "color"}),
    "delete": frozenset({"label"}),
}

# ``labelEdit`` (SETTINGS_SETLABELS): a label is no STIX core object, so
# ``stixCoreObjectEdit`` answers "Stix-Core-Object cannot be found" for it.
_LABEL_PATCH_MUTATION = """
mutation PatchLabel($id: ID!, $input: [EditInput]!) {
    labelEdit(id: $id) { fieldPatch(input: $input) { id value color } }
}
"""

_LABEL_DELETE_MUTATION = """
mutation DeleteLabel($id: ID!) {
    labelEdit(id: $id) { delete }
}
"""

# An internal id (UUID) or a label's STIX id (``label--<uuid>``).
_LABEL_ID_RE = re.compile(
    r"^(?:label--)?[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


async def _resolve_label(
    client: Any,
    base_url: str,
    headers: dict[str, str],
    label_ref: str,
) -> tuple[dict[str, Any] | None, str | None]:
    """The label *label_ref* names (its id, STIX id or value), and an error.

    ``label(id:)`` loads an id and resolves a value; the label it answers is
    taken when the reference is its id, is id-shaped, or has the label's
    identity. Otherwise the value is matched as ``_find_label`` does (the
    lookup ``labelAdd`` uses). Read live: labels are never staged in a draft.
    """
    data, err = await _graphql(client, base_url, headers, _LABEL_BY_NAME_QUERY, {"id": label_ref}, live=True)
    if err:
        return None, err
    label = data.get("label")
    if (
        isinstance(label, dict)
        and label.get("id")
        and (
            label.get("id") == label_ref
            or _LABEL_ID_RE.match(label_ref)
            or _label_identity(str(label.get("value") or "")) == _label_identity(label_ref)
        )
    ):
        return label, None
    label, _hits, err = await _find_label(client, base_url, headers, label_ref, live=True)
    return label, err


_DRAFT_READ_QUERY = """
query ReadDraft($id: String!) {
    draftWorkspace(id: $id) { id name draft_status }
}
"""

_DRAFT_VALIDATE_MUTATION = """
mutation ValidateDraft($id: ID!) {
    draftWorkspaceValidate(id: $id) { id }
}
"""

_DRAFT_DELETE_MUTATION = """
mutation DeleteDraft($id: ID!) {
    draftWorkspaceDelete(id: $id)
}
"""

# OpenCTI's DraftStatus enum holds open and validated
# (modules/draftWorkspace/draftStatuses.ts); "all" reads both (#3170).
_DRAFT_LIST_STATUSES = ("open", "validated", "all")
_DRAFT_LIST_LIMIT = 100

_DRAFT_LIST_QUERY = """
query DraftWorkspaces($first: Int, $filters: FilterGroup, $search: String) {
    draftWorkspaces(
        first: $first, filters: $filters, search: $search,
        orderBy: created_at, orderMode: desc
    ) {
        edges { node { id name draft_status created_at creators { id name } } }
    }
}
"""


#: The marking check reads a draft page by page (#3883, #4066): entities,
#: relationships and container members each follow ``endCursor`` until
#: ``hasNextPage`` is false, one root field per document (the #3918 armor rule),
#: within an overall bound per part and a deadline for the whole read.
_DRAFT_CHECK_PAGE = 500
#: #6073: what a draft holds, read for the fingerprint its approval card discloses.
_DRAFT_CONTENT_ENTITIES_QUERY = (
    "query DraftContentEntities($id: String!, $first: Int, $after: ID) {"
    " draftWorkspaceEntities(draftId: $id, first: $first, after: $after) { " + "pageInfo { hasNextPage endCursor }"
    " edges { node { id entity_type ... on StixObject { representative { main } }"
    " ... on StixCoreObject { objectMarking { definition definition_type } } } } } }"
)
_DRAFT_CONTENT_RELATIONSHIPS_QUERY = (
    "query DraftContentRelationships($id: String!, $first: Int, $after: ID) {"
    " draftWorkspaceRelationships(draftId: $id, first: $first, after: $after) { " + "pageInfo { hasNextPage endCursor }"
    " edges { node { id ... on StixCoreRelationship { objectMarking { definition definition_type } } } } } }"
)
_DRAFT_CHECK_MAX_OBJECTS = 20_000
_DRAFT_CHECK_DEADLINE_S = 150.0
_DRAFT_PAGE_INFO = "pageInfo { hasNextPage endCursor globalCount }"
_DRAFT_MARKINGS_ENTITIES_QUERY = (
    "query DraftMarkingsEntities($id: String!, $first: Int, $after: ID) {"
    " draftWorkspaceEntities(draftId: $id, first: $first, after: $after) { " + _DRAFT_PAGE_INFO + " edges { node {"
    " id entity_type draftVersion { draft_operation } ... on StixObject { representative { main } }"
    " objectMarking { " + _OBJECT_MARKING_FIELDS + " }"
    " ... on Container { objects(first: $first) { " + _DRAFT_PAGE_INFO + ""
    " edges { node { ... on BasicObject { id } } } } } } } } }"
)
_DRAFT_MARKINGS_RELATIONSHIPS_QUERY = (
    "query DraftMarkingsRelationships($id: String!, $first: Int, $after: ID) {"
    " draftWorkspaceRelationships(draftId: $id, first: $first, after: $after) { " + _DRAFT_PAGE_INFO + " edges { node {"
    " id ... on StixCoreRelationship { relationship_type fromId toId draftVersion { draft_operation }"
    " objectMarking { " + _OBJECT_MARKING_FIELDS + " } } } } } }"
)
_DRAFT_MARKINGS_MEMBERS_QUERY = (
    "query DraftMarkingsMembers($id: String!, $first: Int, $after: ID) {"
    " container(id: $id) { objects(first: $first, after: $after) { " + _DRAFT_PAGE_INFO + ""
    " edges { node { ... on BasicObject { id } } } } } }"
)


def _draft_status_filter(status: str) -> dict[str, Any]:
    """The ``draftWorkspaces`` filter group of one status; none for ``all``."""
    filters = [] if status == "all" else [{"key": "draft_status", "values": [status]}]
    return {"mode": "and", "filters": filters, "filterGroups": []}


# A label or a marking is a ref relation, written through the ``relationAdd`` /
# ``relationDelete`` of an ``*Edit`` root. OpenCTI loads the element restricted
# to that root's own type (``patchElementWithRefRelationships`` ->
# ``storeLoadByIdWithRefs(.., { type })`` in
# ``domain/stixObjectOrStixRelationship.ts``), so ``stixDomainObjectEdit``
# answers "Element can not be loaded" for an observable or a relationship, in a
# draft or not. The element's kind picks the root, as OpenCTI's own label and
# marking views do: ``stixCoreObjectEdit`` for every SDO and SCO, the
# relationship roots for the rest.
# The element's markings come with the same read: a marking added to it is
# compared with the ones it holds (#4958).
_REF_TARGET_QUERY = (
    "query RefTarget($id: String!) {\n"
    "    stixObjectOrStixRelationship(id: $id) {\n"
    "        ... on BasicObject { id entity_type parent_types }\n"
    "        ... on BasicRelationship { id entity_type parent_types }\n"
    f"        ... on StixCoreObject {{ objectMarking {{ {_OBJECT_MARKING_FIELDS} }} }}\n"
    f"        ... on StixCoreRelationship {{ objectMarking {{ {_OBJECT_MARKING_FIELDS} }} }}\n"
    f"        ... on StixSightingRelationship {{ objectMarking {{ {_OBJECT_MARKING_FIELDS} }} }}\n"
    "    }\n"
    "}\n"
)

_STIX_CORE_RELATIONSHIP = "stix-core-relationship"
_STIX_SIGHTING_RELATIONSHIP = "stix-sighting-relationship"
_ENTITY_TYPE_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9-]{0,63}")

# What the result calls the element written through each root.
_REF_TARGET_NOUN = {
    "stixCoreObjectEdit": "entity",
    "stixCoreRelationshipEdit": "relationship",
    "stixSightingRelationshipEdit": "sighting",
}

# The query field, fragment and formatter that read an element back after a
# label is added (a sighting has no formatter here, so it is only named).
_REF_READ_BACK = {
    "stixCoreObjectEdit": ("stixCoreObject", _ENTITY_FIELDS, _format_entity),
    "stixCoreRelationshipEdit": (
        "stixCoreRelationship",
        _RELATIONSHIP_FIELDS,
        _format_relationship,
    ),
}


def _ref_edit_root(element: dict) -> str | None:
    """The ``*Edit`` root that writes a ref relation on *element*, if any."""
    parents = element.get("parent_types") or []
    if ABSTRACT_STIX_CORE_OBJECT in parents:
        return "stixCoreObjectEdit"
    if _STIX_CORE_RELATIONSHIP in parents:
        return "stixCoreRelationshipEdit"
    if element.get("entity_type") == _STIX_SIGHTING_RELATIONSHIP:
        return "stixSightingRelationshipEdit"
    return None


async def _resolve_ref_target(
    client: httpx.AsyncClient | AutoRefreshClient,
    base_url: str,
    headers: dict[str, str],
    element_id: str,
    what: str,
    element_out: dict[str, Any] | None = None,
) -> tuple[str, str | None]:
    """The edit root for *element_id*, and an error (then the root is empty).

    *element_out*, when given, receives the element read (its markings
    included, #4958).

    The lookup carries the request headers, so in a draft it sees the draft's
    elements. *what* names the ref relation in the refusal ("a label"). The
    refusals never echo *element_id*: the draft gate reads an error naming a
    "locked" draft as a dead one, and a model may pass a name as the id.
    """
    data, err = await _graphql(client, base_url, headers, _REF_TARGET_QUERY, {"id": element_id})
    if err:
        return "", err
    element = data.get("stixObjectOrStixRelationship")
    if not isinstance(element, dict) or not element.get("id"):
        return "", (
            "Error: no entity, observable, relationship or sighting has this ID in OpenCTI. Nothing was changed."
        )
    if element_out is not None:
        element_out.update(element)
    root = _ref_edit_root(element)
    if root is None:
        # OpenCTI's own value: shown only when it is a plain type name.
        entity_type = str(element.get("entity_type") or "")
        kind = f" (type {entity_type})" if _ENTITY_TYPE_NAME_RE.fullmatch(entity_type) else ""
        return "", (
            f"Error: this element{kind} cannot carry {what}: only entities, "
            "observables, relationships and sightings can. Nothing was changed."
        )
    return root, None


def _ref_add_mutation(operation: str, root: str) -> str:
    return (
        f"mutation {operation}($id: ID!, $input: StixRefRelationshipAddInput!) {{\n"
        f"    {root}(id: $id) {{\n"
        "        relationAdd(input: $input) { id }\n"
        "    }\n"
        "}"
    )


def _ref_delete_mutation(operation: str, root: str) -> str:
    return (
        f"mutation {operation}($id: ID!, $toId: StixRef!, "
        "$relationship_type: String!) {\n"
        f"    {root}(id: $id) {{\n"
        "        relationDelete(toId: $toId, relationship_type: $relationship_type)"
        " { id }\n"
        "    }\n"
        "}"
    )


# External references rendered per history entry (a modification reference can
# carry many; the entry line must stay readable), and the length of each one.
_HISTORY_MAX_REFS = 3
_HISTORY_MAX_REF_CHARS = 200


def _history_ref_text(ref: dict) -> str:
    """One external reference of a history entry, on one bounded line."""
    parts = (ref.get("source_name"), ref.get("external_id"), ref.get("url"))
    text = " ".join(" ".join(str(part) for part in parts if part).split())
    if len(text) > _HISTORY_MAX_REF_CHARS:
        text = text[: _HISTORY_MAX_REF_CHARS - 3] + "..."
    return text


_MERGE_PREFLIGHT_QUERY = """
query MergePreflight($id: String!) {
    stixCoreObject(id: $id) {
        id
        standard_id
        entity_type
        representative { main }
    }
}
"""


def _merge_action_code(target_id: str, source_ids: list[str]) -> str:
    """Short stable code identifying one exact merge operation.

    Derived from the participants (source order-independent) so that a human's
    approval authorises *that* merge and nothing else: an approval for "merge B
    into A" cannot be replayed to justify merging D into C. Short enough for a
    human to include in a free-text answer.
    """
    payload = "|".join([target_id, *sorted(source_ids)])
    return "M-" + hashlib.sha256(payload.encode()).hexdigest()[:8].upper()


def _merge_label(obj: dict) -> str:
    """Short human-readable label for a merge participant.

    ``representative.main`` is OpenCTI's own display value for any Stix core
    object (name for SDOs, observable_value for SCOs), so it works without
    per-type fragments.
    """
    name = (obj.get("representative") or {}).get("main")
    return f"'{name}'" if name else f"entity {obj.get('id') or '?'}"


_filter_keys_schema_query_validation = """
query FilterKeysSchema {
filterKeysSchema {
    entity_type
    filters_schema {
    filterKey
    }
}
}
"""


async def _get_available_keys(
    base_url: str,
    headers: dict[str, str],
    timeout: int = 30,
) -> set[str]:
    async with _client(headers, timeout=timeout) as client:
        data, err = await _graphql(client, base_url, headers, _filter_keys_schema_query_validation)
    if err:
        raise RuntimeError(f"Failed to fetch filterKeysSchema: {err}")

    keys: set[str] = set()
    for entry in data.get("filterKeysSchema", []):
        for fs in entry.get("filters_schema", []):
            keys.add(fs["filterKey"])
    return keys


_FILTER_HINT_BUDGET_S = 10
# OpenCTI rejects an unknown filter key with UNSUPPORTED_ERROR, and with
# BAD_USER_INPUT_ERROR since OpenCTI#19096. Both stay accepted: deployments run both.
_FILTER_KEYS_ERROR_CODES = ("UNSUPPORTED_ERROR", "BAD_USER_INPUT_ERROR")
_REJECTED_KEYS_RE = re.compile(r'"keys": \[([^\]]*)')


def _close_keys(key: str, available: set[str]) -> list[str]:
    """Fuzzy matches plus keys that contain the rejected one (labels -> objectLabel)."""

    def norm(text: str) -> str:
        return text.lower().replace("_", "")

    needle = norm(key).removesuffix("s")
    contained = sorted(
        (a for a in available if len(needle) >= 4 and needle in norm(a)),
        key=lambda a: (len(a), a),
    )
    fuzzy = difflib.get_close_matches(key, available, n=3)
    return list(dict.fromkeys([*fuzzy, *contained]))[:3]


async def _filter_key_hint(err: str, base_url: str, headers: dict[str, str]) -> str:
    """OpenCTI rejected filter keys: append close schema keys so the agent can retry.

    Only runs after a rejection, and OpenCTI stays the judge of what is valid.
    """
    if not any(code in err for code in _FILTER_KEYS_ERROR_CODES) or "filter keys" not in err:
        return err
    match = _REJECTED_KEYS_RE.search(err)
    rejected = re.findall(r'"([^"]+)"', match.group(1)) if match else []
    if not rejected:
        return err
    try:
        # wait_for bounds the whole step: safe_request can retry 429s for far longer.
        available = await asyncio.wait_for(
            _get_available_keys(base_url, headers, timeout=_FILTER_HINT_BUDGET_S),
            timeout=_FILTER_HINT_BUDGET_S,
        )
    except (RuntimeError, httpx.HTTPError, KeyError, TypeError, AttributeError, TimeoutError) as exc:
        logger.warning("filterKeysSchema hint skipped: %s", format_exception_message(exc))
        return err
    if not available:
        return err
    close = {k: _close_keys(k, available) for k in rejected}
    hints = " ".join(f"{k} -> {', '.join(m)}." for k, m in close.items() if m)
    examples = [k for k in ("objectLabel", "createdBy", "workflow_id", "x_opencti_cvss_base_score") if k in available]
    e_g = f" (e.g. {', '.join(examples)})" if examples else ""
    parts = [f"Hint: OpenCTI filter keys include{e_g}."]
    if hints:
        parts.append(hints)
    parts.append("Correct the rejected keys and retry.")
    return f"{err}\n{' '.join(parts)}"


def register_knowledge(
    base_url: str,
    headers: dict[str, str],
    executor: CallableToolExecutor,
    draft_id: str = "",
    autonomous: bool = False,
    direct_mutations: bool = False,
    hitl_approval_fn: Callable[[str], Awaitable[bool]] | None = None,
    persist_file_fn: Callable[[str, bytes, str], Awaitable[Any]] | None = None,
    live_writes: bool = False,
    gated_draft_validation: bool = False,
    case_draft_fn: Callable[[str], Awaitable[bool]] | None = None,
    draft_card_fn: Callable[[str], Awaitable[str | None]] | None = None,
    draft_gate_keys: tuple[str, str] | None = None,
    waiting_gates: frozenset[str] = frozenset(),
) -> list[ToolDefinition]:
    """Build the OpenCTI STIX knowledge, draft, NLQ-filter and dev tools.

    ``base_url`` and ``headers`` (including any ``opencti-draft-id``) are
    prepared by ``build_tools`` in ``__init__``. ``draft_id`` mirrors the
    active draft scope header (empty when the user is not in a draft).

    ``autonomous`` is True for server-side runs with no interactive user
    (e.g. assignments). In that mode the draft gate auto-provisions a draft on
    the first mutation instead of telling the agent to ask the user — so a
    fully automated run creates the draft and performs the action.

    ``direct_mutations`` bypasses the draft gate entirely: knowledge mutations
    write straight to the live graph and tool descriptions carry no draft
    instructions. Used by the platform MCP servers (``/mcp/opencti``), which
    are stateless (a draft header set by one JSON-RPC request cannot persist
    to the next) and by decision expose direct queries/mutations only.

    ``hitl_approval_fn`` is supplied when the agent has human-in-the-loop
    enabled. It verifies against the run's durable ``human_input_history`` that
    a human approved a specific action code, letting ``merge_opencti_entities``
    escalate for approval in an autonomous run instead of refusing outright.
    Absent (None) means HITL is off, and merge stays refused there.

    ``live_writes`` is the integration's opt-in Live writes setting (off by
    default): the draft gate is skipped as with ``direct_mutations``, so
    knowledge changes reach the live graph without review in a draft, and
    ``apply_opencti_draft`` and ``create_opencti_label`` are offered. A draft
    the user has open in the UI still receives the changes. Off, no tool that
    writes outside a draft is registered and no agent-facing text names the
    setting: when the option is gone, it is gone from the tools.

    ``gated_draft_validation`` (#1480) offers ``apply_opencti_draft`` with Live
    writes off: the run's fleet declares a gate naming that tool (the CTEM
    loop's ``ctem.analyst_review``), so the validation of a draft the loop
    staged is a person's decision, or the fleet's policy, never the model's.

    ``case_draft_fn`` (#2089) answers whether a draft id holds the threat
    package a CTEM case records: with ``gated_draft_validation`` and Live
    writes off, ``delete_opencti_draft`` may discard that draft (a refused
    review) besides the drafts this build created, and no other.

    ``draft_card_fn`` (#6073) answers the approval card text a person was
    shown for a draft (``None`` when no card gates it): ``apply_opencti_draft``
    refuses a draft whose content no longer matches the fingerprint it names.

    ``draft_gate_keys`` (#6167) is the ``(low, high)`` pair of the run's fleet
    draft validation gates (the PIR desk's ``pir.draft_validation`` rows), and
    ``waiting_gates`` the fleet's gate keys that wait at its level, pins
    included: ``apply_opencti_draft`` derives the key from the draft's own
    markings and rules, and refuses a draft whose derived key waits until a
    person answered its approval card.
    """
    _draft_id = draft_id
    _offer_apply = live_writes or gated_draft_validation
    # Drafts this build created (create_opencti_draft, the autonomous gate):
    # the only ones delete_opencti_draft may remove with the setting off.
    _created_drafts: set[str] = set()
    # Names of the drafts this build created or selected, so the draft gate
    # can name the draft a staged write sits in (#5450).
    _draft_names: dict[str, str] = {}
    # A fleet gate deciding the draft validation (#2089) keeps the draft gate
    # with Live writes on: what that gate reviews must sit in a draft until
    # it is answered, never in the live graph.
    _skip_gate = direct_mutations or (live_writes and not gated_draft_validation)

    async def validate_nlq_filter(
        filter_str: str,
    ) -> dict:
        """Validate that the provided NLQ filter string is correctly formatted and uses valid filter keys."""

        # ---------------------------------------------------------------------------
        # ---------------------------------------------------------------------------
        # Filter Validation Logic
        # ---------------------------------------------------------------------------
        # ---------------------------------------------------------------------------

        def _is_valid_date(s: str) -> bool:
            try:
                dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
                if dt.timestamp() == 0:
                    return False
                ms = dt.microsecond // 1000
                roundtrip = dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{ms:03d}Z"
                return roundtrip == s
            except (ValueError, AttributeError):
                return False

        def _is_not_empty(value: Any) -> bool:
            if value is None:
                return False
            return not (isinstance(value, (list, str)) and len(value) == 0)

        def _is_filter_format_correct(f: dict) -> bool:
            return bool(f.get("key") and _is_not_empty(f["key"]))

        def _is_filter_group_format_correct(fg: dict) -> bool:
            mode = fg.get("mode")
            filters = fg.get("filters")
            filter_groups = fg.get("filterGroups")
            if mode not in ("and", "or"):
                return False
            if not isinstance(filters, list):
                return False
            if not all(_is_filter_format_correct(f) for f in filters):
                return False
            if not isinstance(filter_groups, list):
                return False
            return all(_is_filter_group_format_correct(g) for g in filter_groups)

        def _check_filter_group_values_syntax(fg: dict) -> None:
            for f in fg.get("filters", []):
                if f.get("operator") == "within":
                    values = f.get("values", [])
                    if len(values) != 2:
                        raise ValueError(f'A filter with "within" operator must have 2 values: {f}')
                    if any(v is None or v == "" for v in values):
                        raise ValueError(f'A filter with "within" operator must have 2 values: {f}')
                    for v in values:
                        if not RELATIVE_DATE_RE.match(str(v)) and not _is_valid_date(str(v)):
                            raise ValueError(
                                "The values for filter with 'within' operator are not valid: "
                                f"you should provide a datetime or a valid relative date. {f}"
                            )
            for sub in fg.get("filterGroups", []):
                _check_filter_group_values_syntax(sub)

        def _is_filter_group_not_empty(fg: dict | None) -> bool:
            if fg is None:
                return False
            filters = fg.get("filters") or []
            filter_groups = fg.get("filterGroups") or []
            return len(filters) > 0 or len(filter_groups) > 0

        def _extract_filter_keys(fg: dict) -> list[str]:
            keys: list[str] = []
            for f in fg.get("filters", []):
                k = f.get("key", [])
                if isinstance(k, list):
                    keys.extend(k)
                else:
                    keys.append(k)
            for sub in fg.get("filterGroups", []):
                keys.extend(_extract_filter_keys(sub))
            return keys

        def _check_filter_keys(filter_group: dict, available_keys: set[str]) -> None:
            root_keys = [k.split(".")[0] for k in _extract_filter_keys(filter_group)]
            incorrect = [k for k in root_keys if k not in available_keys and not k.startswith(RULE_PREFIX)]
            if incorrect:
                raise ValueError(f"Incorrect filter keys not existing in any schema definition: {incorrect}")

        def check_filters_format(filter_group: dict) -> None:
            if not _is_filter_group_format_correct(filter_group):
                raise ValueError(f"Incorrect filters format: {filter_group}")
            _check_filter_group_values_syntax(filter_group)

        async def check_filters_validity(
            filter_group: dict,
            base_url: str,
            headers: dict[str, str],
            *,
            no_filters_checking: bool = False,
        ) -> None:
            check_filters_format(filter_group)
            if not no_filters_checking and _is_filter_group_not_empty(filter_group):
                available_keys = await _get_available_keys(base_url, headers)
                _check_filter_keys(filter_group, available_keys)

        # ---------------------------------------------------------------------------
        # ---------------------------------------------------------------------------
        # Filters Entity IDs Extraction & Replacement Logic
        # ---------------------------------------------------------------------------
        # ---------------------------------------------------------------------------

        _filter_keys_schema_query_id_mapping = """
        query FilterKeysSchema {
        filterKeysSchema {
            entity_type
            filters_schema {
            filterKey
            filterDefinition {
                filterKey
                type
                elementsForFilterValuesSearch
            }
            }
        }
        }
        """

        _sub_types_query = """
        query SubTypes($type: String!) {
        subTypes(type: $type, first: 500) {
            edges { node { id label } }
        }
        }
        """

        _stix_core_objects_query = """
        query StixCoreObjects($filters: FilterGroup, $search: String) {
        stixCoreObjects(
            first: 10,
            filters: $filters,
            search: $search,
            orderBy: _score,
            orderMode: desc
        ) {
            edges { node { id } }
        }
        }
        """

        _users_query = """
        query Users($filters: FilterGroup, $search: String) {
        users(
            first: 10,
            filters: $filters,
            search: $search,
            orderBy: _score,
            orderMode: desc
        ) {
            edges { node { id } }
        }
        }
        """

        _stix_meta_objects_query = """
        query StixMetaObjects($filters: FilterGroup, $search: String) {
        stixMetaObjects(
            first: 10,
            filters: $filters,
            search: $search,
            orderBy: _score,
            orderMode: desc
        ) {
            edges { node { id } }
        }
        }
        """

        async def _fetch_sub_types(
            base_url: str,
            headers: dict[str, str],
            abstract_type: str,
        ) -> set[str]:
            async with _client(headers, timeout=30) as client:
                data, err = await _graphql(
                    client,
                    base_url,
                    headers,
                    _sub_types_query,
                    {"type": abstract_type},
                )
            if err:
                raise RuntimeError(f"Failed to fetch subTypes for {abstract_type}: {err}")
            return {edge["node"]["id"] for edge in data.get("subTypes", {}).get("edges", [])}

        async def _build_stix_core_object_types(
            base_url: str,
            headers: dict[str, str],
        ) -> set[str]:
            sco_types = await _fetch_sub_types(base_url, headers, ABSTRACT_STIX_CYBER_OBSERVABLE)
            sdo_types = await _fetch_sub_types(base_url, headers, ABSTRACT_STIX_DOMAIN_OBJECT)
            return (
                sco_types
                | sdo_types
                | {
                    ABSTRACT_STIX_CORE_OBJECT,
                    ABSTRACT_STIX_DOMAIN_OBJECT,
                    ABSTRACT_STIX_CYBER_OBSERVABLE,
                }
            )

        async def _build_stix_meta_object_types(
            base_url: str,
            headers: dict[str, str],
        ) -> set[str]:
            meta_types = await _fetch_sub_types(base_url, headers, ABSTRACT_STIX_META_OBJECT)
            meta_types.add(ABSTRACT_STIX_META_OBJECT)
            return meta_types

        def _is_stix_core_object(entity_type: str, sco_types: set[str]) -> bool:
            return entity_type in sco_types

        def _is_stix_meta_object(entity_type: str, meta_types: set[str]) -> bool:
            return entity_type in meta_types

        def _filter_key_matches(f: dict, keys: list[str]) -> bool:
            f_keys = f.get("key", [])
            if isinstance(f_keys, str):
                f_keys = [f_keys]
            return any(k in keys for k in f_keys)

        def _extract_filter_group_values(
            fg: dict,
            keys: list[str] | None = None,
        ) -> list[str]:
            filters: list[dict] = fg.get("filters", [])
            filter_groups: list[dict] = fg.get("filterGroups", [])

            matched_filters: list[dict]
            if keys is not None:
                matched_filters = [f for f in filters if _filter_key_matches(f, keys)]
            else:
                matched_filters = list(filters)

            ids: list[str] = []
            for f in matched_filters:
                f_keys = f.get("key", [])
                if isinstance(f_keys, str):
                    f_keys = [f_keys]
                if INSTANCE_REGARDING_OF in f_keys:
                    for v in f.get("values", []):
                        if isinstance(v, dict) and v.get("key") == "id":
                            ids.extend(v.get("values", []))
                else:
                    ids.extend(f.get("values", []))

            for sub in filter_groups:
                ids.extend(_extract_filter_group_values(sub, keys))

            return list(set(ids))

        def _filters_entity_ids_mapping_result(
            input_filters: dict,
            keys_to_replace: list[str],
            values_ids_map: dict[str, str | None],
        ) -> dict:
            filters: list[dict] = input_filters.get("filters", [])
            filter_groups: list[dict] = input_filters.get("filterGroups", [])

            has_content = len(filters) > 0 or len(filter_groups) > 0
            if not has_content:
                return dict(input_filters)

            new_filters: list[dict] = []
            for f in filters:
                f_keys = f.get("key", [])
                key = f_keys[0] if isinstance(f_keys, list) and f_keys else f_keys

                if key in keys_to_replace:
                    if key == INSTANCE_REGARDING_OF:
                        id_values: list[str] = []
                        for v in f.get("values", []):
                            if isinstance(v, dict) and v.get("key") == "id":
                                id_values.extend(v.get("values", []))

                        resolved = [values_ids_map[v] for v in id_values if values_ids_map.get(v)]
                        non_id_values = [
                            v for v in f.get("values", []) if not (isinstance(v, dict) and v.get("key") == "id")
                        ]
                        if resolved:
                            f = {**f, "values": [*non_id_values, {"key": "id", "values": resolved}]}
                        else:
                            f = {**f, "values": non_id_values}
                    else:
                        resolved_values = [values_ids_map[v] for v in f.get("values", []) if values_ids_map.get(v)]
                        f = {**f, "values": resolved_values}

                operator = f.get("operator")
                if len(f.get("values", [])) == 0 and operator and operator not in ("nil", "not_nil"):
                    continue
                new_filters.append(f)

            new_filter_groups = [
                _filters_entity_ids_mapping_result(fg, keys_to_replace, values_ids_map) for fg in filter_groups
            ]

            return {**input_filters, "filters": new_filters, "filterGroups": new_filter_groups}

        def _build_entity_types_filter(entity_types: list[str]) -> dict:
            return {
                "mode": "and",
                "filters": [
                    {
                        "key": ["entity_type"],
                        "values": entity_types,
                        "operator": "eq",
                        "mode": "or",
                    }
                ],
                "filterGroups": [],
            }

        async def _resolve_values_ids_for_entity_types(
            base_url: str,
            headers: dict[str, str],
            values_to_resolve: list[str],
            entity_types: list[str],
            sco_types: set[str],
            meta_types: set[str],
        ) -> tuple[list[tuple[str, str | None]], list[str]]:
            not_resolved: list[str] = []
            map_content: list[tuple[str, str | None]] = []
            entity_types_filter = _build_entity_types_filter(entity_types)

            for value in values_to_resolve:
                result_ids: list[str] = []

                if all(_is_stix_core_object(t, sco_types) for t in entity_types):
                    async with _client(headers, timeout=30) as client:
                        data, err = await _graphql(
                            client,
                            base_url,
                            headers,
                            _stix_core_objects_query,
                            {"filters": entity_types_filter, "search": value},
                        )
                    if not err:
                        result_ids = [edge["node"]["id"] for edge in data.get("stixCoreObjects", {}).get("edges", [])]

                elif len(entity_types) == 1 and ENTITY_TYPE_USER in entity_types:
                    async with _client(headers, timeout=30) as client:
                        data, err = await _graphql(
                            client,
                            base_url,
                            headers,
                            _users_query,
                            {"filters": entity_types_filter, "search": value},
                        )
                    if not err:
                        result_ids = [edge["node"]["id"] for edge in data.get("users", {}).get("edges", [])]

                elif all(_is_stix_meta_object(t, meta_types) for t in entity_types):
                    async with _client(headers, timeout=30) as client:
                        data, err = await _graphql(
                            client,
                            base_url,
                            headers,
                            _stix_meta_objects_query,
                            {"filters": entity_types_filter, "search": value},
                        )
                    if not err:
                        result_ids = [
                            edge["node"]["id"]
                            for edge in data.get("stixMetaObjects", {}).get("edges", [])
                            if edge and edge.get("node", {}).get("id")
                        ]

                if result_ids:
                    map_content.append((value, result_ids[0]))
                else:
                    not_resolved.append(value)
                    map_content.append((value, None))

            return map_content, not_resolved

        async def filters_entity_ids_mapping(
            base_url: str,
            headers: dict[str, str],
            filters: dict,
        ) -> dict:
            # 01. Fetch filter definitions + type sets
            async with _client(headers, timeout=30) as client:
                schema_data, schema_err = await _graphql(
                    client, base_url, headers, _filter_keys_schema_query_id_mapping
                )
            if schema_err:
                raise RuntimeError(f"Failed to fetch filterKeysSchema: {schema_err}")

            sco_types = await _build_stix_core_object_types(base_url, headers)
            meta_types = await _build_stix_meta_object_types(base_url, headers)

            sco_filter_defs: list[dict] = []
            for entry in schema_data.get("filterKeysSchema", []):
                if entry["entity_type"] == ABSTRACT_STIX_CORE_OBJECT:
                    for fs in entry.get("filters_schema", []):
                        sco_filter_defs.append(fs["filterDefinition"])
                    break

            ids_filter_defs = [d for d in sco_filter_defs if d.get("type") == "id"]

            # 02. Separate SCO keys from other entity type keys
            sco_ids_filter_keys = [
                d["filterKey"]
                for d in ids_filter_defs
                if all(_is_stix_core_object(t, sco_types) for t in d.get("elementsForFilterValuesSearch", []))
            ] + [INSTANCE_REGARDING_OF]

            sco_values_to_resolve = _extract_filter_group_values(filters, sco_ids_filter_keys)

            other_ids_resolutions: list[dict] = []
            for d in ids_filter_defs:
                if d.get("filterKey") == WORKFLOW_FILTER_KEY:
                    # Template ids (names and Status ids were resolved to them
                    # before this step): nothing left to resolve here.
                    continue
                elements = d.get("elementsForFilterValuesSearch", [])
                if any(not _is_stix_core_object(t, sco_types) for t in elements):
                    vals = _extract_filter_group_values(filters, [d["filterKey"]])
                    if vals:
                        other_ids_resolutions.append(
                            {
                                "filterKey": d["filterKey"],
                                "entityTypes": elements,
                                "valuesToResolve": vals,
                            }
                        )

            all_ids_filter_keys = sco_ids_filter_keys + [r["filterKey"] for r in other_ids_resolutions]

            # 03. Resolve values → IDs
            sco_map, not_resolved_scos = await _resolve_values_ids_for_entity_types(
                base_url,
                headers,
                sco_values_to_resolve,
                [ABSTRACT_STIX_CORE_OBJECT],
                sco_types,
                meta_types,
            )

            other_maps: list[tuple[str, str | None]] = []
            all_not_resolved: list[str] = list(not_resolved_scos)

            for resolution in other_ids_resolutions:
                m, nr = await _resolve_values_ids_for_entity_types(
                    base_url,
                    headers,
                    resolution["valuesToResolve"],
                    resolution["entityTypes"],
                    sco_types,
                    meta_types,
                )
                other_maps.extend(m)
                all_not_resolved.extend(nr)

            values_ids_map: dict[str, str | None] = dict(sco_map)
            values_ids_map.update(dict(other_maps))

            # 04. Replace values in filters
            resolved_filters = _filters_entity_ids_mapping_result(filters, all_ids_filter_keys, values_ids_map)

            return {
                "filters": resolved_filters,
                "notResolvedValues": all_not_resolved,
            }

        # ---------------------------------------------------------------------------
        # ---------------------------------------------------------------------------
        # Run validation + mapping
        # ---------------------------------------------------------------------------
        # ---------------------------------------------------------------------------

        # Format filter to dict

        logger.debug("validate_nlq_filter: raw input: %s", filter_str)
        empty_filter_group = {"mode": "and", "filters": [], "filterGroups": []}

        try:
            repaired_filter_str = repair_json(filter_str, return_objects=False)
            if repaired_filter_str != filter_str:
                logger.warning("validate_nlq_filter: json_repair modified the input (repair workaround triggered)")
            filter = json.loads(repaired_filter_str)
        except (json.JSONDecodeError, TypeError) as exc:
            logger.warning("validate_nlq_filter: failed to normalize filter JSON: %s", format_exception_message(exc))
            return {
                "filters": empty_filter_group,
                "notResolvedValues": [],
                "error": "OPENCTI_NLQ [JSON_INVALID]: Filter is not a valid JSON string.",
            }

        logger.debug("validate_nlq_filter: parsed filter: %s", filter)

        if not isinstance(filter, dict):
            logger.warning(
                "validate_nlq_filter: parsed filter has invalid type: %s",
                type(filter).__name__,
            )
            return {
                "filters": empty_filter_group,
                "notResolvedValues": [],
                "error": "OPENCTI_NLQ [JSON_NOT_OBJECT]: Filter must decode to a JSON object.",
            }

        if "filterGroups" not in filter:
            filter["filterGroups"] = []

        try:
            await check_filters_validity(
                filter,
                base_url,
                headers,
            )
        except (ValueError, RuntimeError, httpx.HTTPError, TypeError, AttributeError) as exc:
            logger.warning("validate_nlq_filter: validation failed: %s", format_exception_message(exc))
            return {
                "filters": empty_filter_group,
                "notResolvedValues": [],
                "error": "OPENCTI_NLQ [FILTER_VALIDATION_FAILED]: Filter validation failed.",
            }

        logger.debug("validate_nlq_filter: filter format and keys are valid")

        try:
            filter, resolved_statuses, status_err = await resolve_status_names(filter, make_gql(base_url, headers))
        except (RuntimeError, httpx.HTTPError, TypeError, AttributeError) as exc:
            logger.warning("validate_nlq_filter: status resolution failed: %s", format_exception_message(exc))
            resolved_statuses, status_err = {}, "Workflow status names could not be resolved."
        if status_err:
            return {
                "filters": empty_filter_group,
                "notResolvedValues": status_names_in(filter),
                "error": f"OPENCTI_NLQ [STATUS_NOT_FOUND]: {status_err}",
            }

        try:
            mapping_result = await filters_entity_ids_mapping(
                base_url,
                headers,
                filter,
            )
        except (ValueError, RuntimeError, httpx.HTTPError, TypeError, AttributeError) as exc:
            logger.warning("validate_nlq_filter: entity ID mapping failed: %s", format_exception_message(exc))
            return {
                "filters": empty_filter_group,
                "notResolvedValues": [],
                "error": "OPENCTI_NLQ [ENTITY_MAPPING_FAILED]: Entity ID mapping failed.",
            }

        not_resolved = mapping_result.get("notResolvedValues", [])

        if not_resolved:
            logger.info(
                "validate_nlq_filter: %d value(s) could not be resolved to entity IDs: %s",
                len(not_resolved),
                not_resolved,
            )
        else:
            logger.debug("validate_nlq_filter: all entity values resolved successfully")

        logger.debug("validate_nlq_filter: returning resolved filter: %s", mapping_result["filters"])

        final_output = {"filters": mapping_result["filters"], "notResolvedValues": not_resolved}
        if resolved_statuses:
            final_output["resolvedStatusNames"] = resolved_statuses

        return final_output

    # ── 1. Search ─────────────────────────────────────────────────────

    async def search_opencti(
        search: str,
        types: list[str] | None = None,
        limit: int = 10,
    ) -> str:
        """Search for entities in OpenCTI by keyword."""
        if (routed := await _label_type_route(types, search, limit)) is not None:
            return routed
        query = (
            "query SearchEntities($types: [String], $search: String, "
            "$first: Int, $orderBy: StixCoreObjectsOrdering, $orderMode: OrderingMode) {"
            "  stixCoreObjects(types: $types, search: $search, first: $first, "
            "    orderBy: $orderBy, orderMode: $orderMode) {"
            "    edges { node {" + _ENTITY_FIELDS + "} }"
            "    pageInfo { globalCount }"
            "  }"
            "}"
        )
        first = min(limit, 50)
        exact: list[dict[str, Any]] = []
        async with _client(headers, timeout=30) as client:
            if mitre := _mitre_id_lookup(search, types):
                exact_data, exact_err = await _graphql(
                    client,
                    base_url,
                    headers,
                    "query SearchByMitreId($filters: FilterGroup, $first: Int) {"
                    "  stixCoreObjects(filters: $filters, first: $first) {"
                    "    edges { node {" + _ENTITY_FIELDS + "} }"
                    "  }"
                    "}",
                    {"filters": _mitre_id_filter(*mitre), "first": first},
                )
                if not exact_err:
                    exact = _edges(exact_data, "stixCoreObjects")
            data, err = await _graphql(
                client,
                base_url,
                headers,
                query,
                {
                    "search": search,
                    "types": types,
                    "first": first,
                    "orderBy": _default_ordering(search),
                    "orderMode": "desc",
                },
            )
        if err and not exact:
            return err
        nodes = _exact_first(exact, _edges(data, "stixCoreObjects"), first)
        total = max(
            (data or {}).get("stixCoreObjects", {}).get("pageInfo", {}).get("globalCount", len(nodes)),
            len(nodes),
        )
        return format_entity_list(
            nodes,
            partial(_format_entity, base_url=base_url),
            noun="entity",
            total=total,
            empty_msg=f"No entities found for '{search}'.",
        )

    # ── 2. Get entity by ID ───────────────────────────────────────────

    async def _read_with_custom_values(
        root: str, fields: str, custom_selection: str, object_id: str
    ) -> tuple[dict[str, Any] | None, list[str], str | None]:
        """Read one object with its custom field values: ``(object, custom lines, error)``.

        An OpenCTI without custom fields refuses ``customFieldValues``: the
        object is then read again without them.
        """

        def query(selection: str) -> str:
            # The operation names the tools always sent, which logs and errors cite.
            operation = "GetEntity" if root == "stixCoreObject" else "GetRelationship"
            return f"query {operation}($id: String!) {{  {root}(id: $id) {{{selection}}}}}"

        async with _client(headers, timeout=30) as client:
            data, err = await _graphql(
                client, base_url, headers, query(fields + " " + custom_selection), {"id": object_id}
            )
            if err and "customFieldValues" in err:
                data, err = await _graphql(client, base_url, headers, query(fields), {"id": object_id})
            if err:
                return None, [], err
            found = data.get(root)
            if not found:
                return None, [], None
            values = found.get("customFieldValues") or []
            labels: dict[str, str] = {}
            if values and found.get("entity_type"):
                definitions, _ = await _custom_field_definitions(client, str(found["entity_type"]))
                labels = {n: str(d.get("label") or "") for n, d in definitions.items()}
        return found, _custom_value_lines(values, labels), None

    async def get_opencti_entity(entity_id: str) -> str:
        """Get full details of a specific entity by its OpenCTI or STIX ID, custom fields included."""
        entity, custom, err = await _read_with_custom_values(
            "stixCoreObject",
            _ENTITY_FIELDS,
            "... on StixDomainObject { " + _CUSTOM_VALUES_SELECTION + " }",
            entity_id,
        )
        if err:
            return err
        if not entity:
            return not_found_message(f"Entity '{entity_id}'", headers)
        return "\n".join([_format_entity(entity, base_url, full_text=True), *custom])

    # ── 3. Get relationship by ID ────────────────────────────────────

    async def get_opencti_relationship(relationship_id: str) -> str:
        """Get full details of a specific relationship by its OpenCTI or STIX ID."""
        rel, custom, err = await _read_with_custom_values(
            "stixCoreRelationship", _RELATIONSHIP_FIELDS, _CUSTOM_VALUES_SELECTION, relationship_id
        )
        if err:
            return err
        if not rel:
            return not_found_message(f"Relationship '{relationship_id}'", headers)
        return "\n".join([_format_relationship(rel, base_url, full_text=True), *custom])

    # ── 4. List STIX domain objects ───────────────────────────────────

    async def list_opencti_entities(
        types: list[str] | None = None,
        search: str = "",
        limit: int = 15,
        order_by: str = "",
        order_mode: str = "desc",
        filters: str = "",
    ) -> str | ToolResult:
        """List STIX domain objects, optionally filtered by type and search.

        The listed objects also come back structured (each record as OpenCTI
        answered it, id, type and name always present, ``[]`` when none) for
        an assignment's gate check and for a ``to_workset`` JSON split, one
        workset item per object.
        """
        if (refused := _relationship_type_refusal(types)) is not None:
            return refused
        if (routed := await _label_type_route(types, search, limit)) is not None:
            return routed
        order_by, order_err = _resolve_ordering(
            order_by, _SDO_ORDERINGS, _SDO_ORDERING_ALIASES, "StixDomainObjectsOrdering", search
        )
        if order_err:
            return order_err
        query = (
            "query ListSDOs($types: [String], $filters: FilterGroup, "
            "$search: String, $first: Int, $orderBy: StixDomainObjectsOrdering, "
            "$orderMode: OrderingMode) {"
            "  stixDomainObjects(types: $types, filters: $filters, search: $search, "
            "    first: $first, orderBy: $orderBy, orderMode: $orderMode) {"
            "    edges { node {" + _SDO_ENTITY_FIELDS + "} }"
            "    pageInfo { globalCount }"
            "  }"
            "}"
        )
        variables: dict[str, Any] = {
            "types": types,
            "search": search or None,
            "first": min(limit, 50),
            "orderBy": order_by,
            "orderMode": order_mode,
        }
        status_note = ""
        if filters:
            try:
                variables["filters"] = json.loads(filters)
            except json.JSONDecodeError:
                return "Error: 'filters' must be a valid JSON string (OpenCTI FilterGroup format)."
            if isinstance(variables["filters"], dict):
                resolved_fg, resolved_statuses, status_err = await resolve_status_names(
                    variables["filters"], make_gql(base_url, headers), types
                )
                if status_err:
                    return f"Error: {status_err}"
                variables["filters"] = resolved_fg
                status_note = describe_resolution(resolved_statuses)
        exact: list[dict[str, Any]] = []
        async with _client(headers, timeout=30) as client:
            if not filters and (mitre := _mitre_id_lookup(search, types)):
                exact_data, exact_err = await _graphql(
                    client,
                    base_url,
                    headers,
                    "query ListSDOsByMitreId($filters: FilterGroup, $first: Int) {"
                    "  stixDomainObjects(filters: $filters, first: $first) {"
                    "    edges { node {" + _SDO_ENTITY_FIELDS + "} }"
                    "  }"
                    "}",
                    {"filters": _mitre_id_filter(*mitre), "first": variables["first"]},
                )
                if not exact_err:
                    exact = _edges(exact_data, "stixDomainObjects")
            data, err = await _graphql(client, base_url, headers, query, variables)
        if err and not exact:
            return await _filter_key_hint(err, base_url, headers) if filters else err
        nodes = _exact_first(exact, _edges(data, "stixDomainObjects"), variables["first"])
        total = max(
            (data or {}).get("stixDomainObjects", {}).get("pageInfo", {}).get("globalCount", len(nodes)),
            len(nodes),
        )
        text = format_entity_list(
            nodes,
            partial(_format_entity, base_url=base_url),
            noun="domain object",
            total=total,
            empty_msg="No domain objects found.",
        )
        if status_note:
            text = f"{status_note}\n{text}"
        listed = [
            {**node, "id": node.get("id"), "entity_type": node.get("entity_type"), "name": node.get("name")}
            for node in nodes
        ]
        return ToolResult(tool_call_id="", content=text, structured=listed)

    # ── 5. List STIX cyber observables ────────────────────────────────

    async def list_opencti_observables(
        types: list[str] | None = None,
        search: str = "",
        limit: int = 15,
        order_by: str = "",
        order_mode: str = "desc",
    ) -> str:
        """List STIX cyber observables, optionally filtered by type and search."""
        order_by, order_err = _resolve_ordering(
            order_by, _SCO_ORDERINGS, _SCO_ORDERING_ALIASES, "StixCyberObservablesOrdering", search
        )
        if order_err:
            return order_err
        query = (
            "query ListSCOs($types: [String], $search: String, "
            "$first: Int, $orderBy: StixCyberObservablesOrdering, "
            "$orderMode: OrderingMode) {"
            "  stixCyberObservables(types: $types, search: $search, "
            "    first: $first, orderBy: $orderBy, orderMode: $orderMode) {"
            "    edges { node {" + _SCO_ENTITY_FIELDS + "} }"
            "    pageInfo { globalCount }"
            "  }"
            "}"
        )
        async with _client(headers, timeout=30) as client:
            data, err = await _graphql(
                client,
                base_url,
                headers,
                query,
                {
                    "types": types,
                    "search": search or None,
                    "first": min(limit, 50),
                    "orderBy": order_by,
                    "orderMode": order_mode,
                },
            )
        if err:
            return err
        nodes = _edges(data, "stixCyberObservables")
        total = data.get("stixCyberObservables", {}).get("pageInfo", {}).get("globalCount", len(nodes))
        return format_entity_list(
            nodes,
            partial(_format_entity, base_url=base_url),
            noun="observable",
            total=total,
            empty_msg="No observables found.",
        )

    # ── 6. List STIX core relationships ───────────────────────────────

    async def list_opencti_relationships(
        entity_id: str = "",
        relationship_type: str = "",
        from_types: list[str] | None = None,
        to_types: list[str] | None = None,
        limit: int = 20,
        relationship_types: list[str] | None = None,
        filters: str = "",
        order_by: str = "",
        order_mode: str = "desc",
        after: str = "",
        count_only: bool = False,
    ) -> str | ToolResult:
        """List or count STIX core relationships, of one entity or platform-wide (#4532).

        Without ``entity_id`` the call reads the whole platform, narrowed by
        ``filters`` (an OpenCTI FilterGroup), types and ends. ``count_only``
        answers ``pageInfo.globalCount`` alone; otherwise one page of
        relationships with the end cursor to pass as ``after``, and one flat
        record per relationship in ``structured``.
        """
        order_by, order_err = _resolve_ordering(
            order_by or "created_at", _REL_ORDERINGS, _REL_ORDERING_ALIASES, "StixCoreRelationshipsOrdering"
        )
        if order_err:
            return order_err
        mode = (order_mode or "desc").strip().lower()
        if mode not in ("asc", "desc"):
            return f"Error: order_mode '{order_mode}' must be asc or desc."
        selection = (
            "pageInfo { globalCount }"
            if count_only
            else "edges { node {" + _RELATIONSHIP_FIELDS + " creators { id name } } } "
            "pageInfo { endCursor hasNextPage globalCount }"
        )
        query = (
            "query ListRels($fromOrToId: [String], "
            "$relationship_type: [String], $fromTypes: [String], "
            "$toTypes: [String], $first: Int, $after: ID, $filters: FilterGroup, "
            "$orderBy: StixCoreRelationshipsOrdering, $orderMode: OrderingMode) {"
            "  stixCoreRelationships(fromOrToId: $fromOrToId, "
            "    relationship_type: $relationship_type, fromTypes: $fromTypes, "
            "    toTypes: $toTypes, first: $first, after: $after, filters: $filters, "
            "    orderBy: $orderBy, orderMode: $orderMode) {"
            "    " + selection + ""
            "  }"
            "}"
        )
        variables: dict[str, Any] = {
            "first": 1 if count_only else max(1, min(limit, 50)),
            "orderBy": order_by,
            "orderMode": mode,
        }
        if entity_id:
            variables["fromOrToId"] = [entity_id]
        rel_types = [t for t in [relationship_type, *(relationship_types or [])] if t and str(t).strip()]
        if rel_types:
            variables["relationship_type"] = list(dict.fromkeys(rel_types))
        if from_types:
            variables["fromTypes"] = from_types
        if to_types:
            variables["toTypes"] = to_types
        if after and not count_only:
            variables["after"] = after
        if filters:
            try:
                parsed = json.loads(filters)
            except json.JSONDecodeError:
                return "Error: 'filters' must be a valid JSON string (OpenCTI FilterGroup format)."
            if not isinstance(parsed, dict):
                return "Error: 'filters' must be an OpenCTI FilterGroup object (mode, filters, filterGroups)."
            variables["filters"] = parsed
        async with _client(headers, timeout=30) as client:
            data, err = await _graphql(client, base_url, headers, query, variables)
        if err:
            return await _filter_key_hint(err, base_url, headers) if filters else err
        connection = (data or {}).get("stixCoreRelationships") or {}
        page_info = connection.get("pageInfo") or {}
        scope = f" of entity '{entity_id}'" if entity_id else ""
        if count_only:
            total = int(page_info.get("globalCount") or 0)
            text = f"{total} relationship(s){scope} match."
            return ToolResult(tool_call_id="", content=text, structured={"count": total})
        nodes = _edges(data, "stixCoreRelationships")
        total = page_info.get("globalCount", len(nodes))
        empty = f"No relationships found for entity '{entity_id}'." if entity_id else "No relationships found."
        text = format_entity_list(
            nodes,
            partial(_format_relationship, base_url=base_url),
            noun="relationship",
            total=total,
            empty_msg=empty,
        )
        cursor = page_info.get("endCursor") if page_info.get("hasNextPage") else None
        if cursor:
            text = f"{text}\nNext page: call again with after='{cursor}'."
        return ToolResult(
            tool_call_id="",
            content=text,
            structured=[_relationship_record(node) for node in nodes],
        )

    # ── 7. Create STIX core relationship ──────────────────────────────

    async def create_opencti_relationship(
        from_id: str,
        to_id: str,
        relationship_type: str,
        description: str = "",
        confidence: int | None = None,
        start_time: str = "",
        stop_time: str = "",
        created_by: str = "",
        object_marking: list[str] | None = None,
        object_label: list[str] | None = None,
        external_references: list[str] | None = None,
        kill_chain_phases: list[str] | None = None,
        attributes: dict[str, Any] | None = None,
    ) -> str:
        """Create a STIX core relationship between two entities."""
        # Note: from/to return StixObjectOrStixRelationshipOrCreator union.
        # ``name`` is NOT on the StixDomainObject interface — resolve it
        # via individual SDO type fragments (same pattern as _RELATIONSHIP_FIELDS).
        query = """
        mutation CreateRelationship($input: StixCoreRelationshipAddInput!) {
            stixCoreRelationshipAdd(input: $input) {
                id standard_id entity_type relationship_type
                from {
                    ... on BasicObject { id entity_type }
                    ... on StixCyberObservable { observable_value }
                    ... on AttackPattern { name x_mitre_id }
                    ... on Campaign { name }
                    ... on CourseOfAction { name }
                    ... on Individual { name }
                    ... on Organization { name }
                    ... on Sector { name }
                    ... on System { name }
                    ... on Indicator { name }
                    ... on Infrastructure { name }
                    ... on IntrusionSet { name }
                    ... on Position { name }
                    ... on City { name }
                    ... on Country { name }
                    ... on Region { name }
                    ... on Malware { name }
                    ... on ThreatActor { name }
                    ... on Tool { name }
                    ... on Vulnerability { name }
                    ... on Incident { name }
                    ... on Event { name }
                    ... on Channel { name }
                    ... on Narrative { name }
                    ... on DataComponent { name }
                    ... on DataSource { name }
                    ... on Case { name }
                }
                to {
                    ... on BasicObject { id entity_type }
                    ... on StixCyberObservable { observable_value }
                    ... on AttackPattern { name x_mitre_id }
                    ... on Campaign { name }
                    ... on CourseOfAction { name }
                    ... on Individual { name }
                    ... on Organization { name }
                    ... on Sector { name }
                    ... on System { name }
                    ... on Indicator { name }
                    ... on Infrastructure { name }
                    ... on IntrusionSet { name }
                    ... on Position { name }
                    ... on City { name }
                    ... on Country { name }
                    ... on Region { name }
                    ... on Malware { name }
                    ... on ThreatActor { name }
                    ... on Tool { name }
                    ... on Vulnerability { name }
                    ... on Incident { name }
                    ... on Event { name }
                    ... on Channel { name }
                    ... on Narrative { name }
                    ... on DataComponent { name }
                    ... on DataSource { name }
                    ... on Case { name }
                }
            }
        }
        """
        input_data: dict[str, Any] = {
            "fromId": from_id,
            "toId": to_id,
            "relationship_type": relationship_type,
        }
        if description:
            input_data["description"] = description
        if confidence is not None:
            input_data["confidence"] = confidence
        if start_time:
            input_data["start_time"] = start_time
        if stop_time:
            input_data["stop_time"] = stop_time
        if kill_chain_phases:
            input_data["killChainPhases"] = kill_chain_phases
        marking_ids, marking_names, err = await _resolve_object_marking(object_marking)
        if err:
            return err
        _apply_stix_metadata(
            input_data,
            created_by=created_by,
            object_marking=marking_ids,
            object_label=object_label,
            external_references=external_references,
        )
        if refused := await _prepare_create_input(relationship_type, input_data, attributes):
            return refused
        marking_ids, marking_names, floor_note = await _floor_to_sources(marking_ids, marking_names, [from_id, to_id])
        if marking_ids:
            input_data["objectMarking"] = marking_ids
        async with _client(headers, timeout=30) as client:
            data, err = await _graphql(
                client,
                base_url,
                headers,
                query,
                {"input": input_data},
            )
        if err:
            return err
        rel = data.get("stixCoreRelationshipAdd", {})
        from_obj = rel.get("from", {}) or {}
        to_obj = rel.get("to", {}) or {}
        fn = from_obj.get("name") or from_obj.get("observable_value") or from_obj.get("id", "?")
        tn = to_obj.get("name") or to_obj.get("observable_value") or to_obj.get("id", "?")
        if from_obj.get("x_mitre_id"):
            fn = f"{fn} ({from_obj['x_mitre_id']})"
        if to_obj.get("x_mitre_id"):
            tn = f"{tn} ({to_obj['x_mitre_id']})"
        return (
            f"Relationship created: [{from_obj.get('entity_type', '?')}] {fn}"
            f" --{rel.get('relationship_type', relationship_type)}-->"
            f" [{to_obj.get('entity_type', '?')}] {tn}"
            f" (ID: {rel.get('id', 'unknown')})"
            + (f" Markings: {', '.join(marking_names)}." if marking_names else "")
            + floor_note
        )

    # ── 8. Create STIX cyber observable ───────────────────────────────

    async def create_opencti_observable(
        type: str,
        value: str,
        x_opencti_score: int | None = None,
        x_opencti_description: str = "",
        create_indicator: bool = False,
        created_by: str = "",
        object_marking: list[str] | None = None,
        object_label: list[str] | None = None,
        external_references: list[str] | None = None,
    ) -> str:
        """Create a STIX cyber observable in OpenCTI."""
        type_info = _OBSERVABLE_TYPES.get(type)
        if not type_info:
            supported = ", ".join(sorted(_OBSERVABLE_TYPES.keys()))
            return f"Unsupported observable type: '{type}'. Supported types: {supported}"
        var_name, input_type, field_name = type_info
        query = (
            f"mutation CreateObservable("
            f"  $type: String!,"
            f"  $x_opencti_score: Int,"
            f"  $x_opencti_description: String,"
            f"  $createIndicator: Boolean,"
            f"  $createdBy: String,"
            f"  $objectMarking: [String],"
            f"  $objectLabel: [String],"
            f"  $externalReferences: [String],"
            f"  ${var_name}: {input_type}"
            f") {{"
            f"  stixCyberObservableAdd("
            f"    type: $type,"
            f"    x_opencti_score: $x_opencti_score,"
            f"    x_opencti_description: $x_opencti_description,"
            f"    createIndicator: $createIndicator,"
            f"    createdBy: $createdBy,"
            f"    objectMarking: $objectMarking,"
            f"    objectLabel: $objectLabel,"
            f"    externalReferences: $externalReferences,"
            f"    {var_name}: ${var_name}"
            f"  ) {{"
            f"    id entity_type observable_value x_opencti_score"
            f"  }}"
            f"}}"
        )
        variables: dict[str, Any] = {
            "type": type,
            var_name: {field_name: int(value) if type == "Autonomous-System" else value},
            "createIndicator": create_indicator,
        }
        if x_opencti_score is not None:
            variables["x_opencti_score"] = x_opencti_score
        if x_opencti_description:
            variables["x_opencti_description"] = x_opencti_description
        if created_by:
            variables["createdBy"] = created_by
        marking_ids, marking_names, err = await _resolve_object_marking(object_marking)
        if err:
            return err
        if marking_ids:
            variables["objectMarking"] = marking_ids
        if object_label:
            variables["objectLabel"] = object_label
        if external_references:
            variables["externalReferences"] = external_references
        async with _client(headers, timeout=30) as client:
            data, err = await _graphql(client, base_url, headers, query, variables)
        if err:
            return err
        obs = data.get("stixCyberObservableAdd", {})
        return (
            f"Observable created: [{obs.get('entity_type', type)}]"
            f" {obs.get('observable_value', value)}"
            f" (ID: {obs.get('id', 'unknown')},"
            f" Score: {obs.get('x_opencti_score', 'N/A')})"
            + (f" Markings: {', '.join(marking_names)}." if marking_names else "")
        )

    # ── 9. Create note ────────────────────────────────────────────────

    async def create_opencti_note(
        content: str,
        object_ids: list[str],
        attribute_abstract: str = "",
        note_types: list[str] | None = None,
        confidence: int | None = None,
        created_by: str = "",
        object_marking: list[str] | None = None,
        object_label: list[str] | None = None,
        external_references: list[str] | None = None,
        attributes: dict[str, Any] | None = None,
    ) -> str:
        """Create an analyst note attached to one or more entities."""
        query = """
        mutation CreateNote($input: NoteAddInput!) {
            noteAdd(input: $input) { id entity_type attribute_abstract }
        }
        """
        input_data: dict[str, Any] = {
            "content": content,
            "note_types": note_types or ["internal-note"],
            "objects": object_ids,
        }
        if attribute_abstract:
            input_data["attribute_abstract"] = attribute_abstract
        else:
            input_data["attribute_abstract"] = content[:200]
        if confidence is not None:
            input_data["confidence"] = confidence
        marking_ids, marking_names, err = await _resolve_object_marking(object_marking)
        if err:
            return err
        _apply_stix_metadata(
            input_data,
            created_by=created_by,
            object_marking=marking_ids,
            object_label=object_label,
            external_references=external_references,
        )
        if refused := await _prepare_create_input("Note", input_data, attributes):
            return refused
        marking_ids, marking_names, floor_note = await _floor_to_sources(
            marking_ids, marking_names, list(object_ids or [])
        )
        if marking_ids:
            input_data["objectMarking"] = marking_ids
        async with _client(headers, timeout=30) as client:
            data, err = await _graphql(
                client,
                base_url,
                headers,
                query,
                {"input": input_data},
            )
        if err:
            return err
        note = data.get("noteAdd", {})
        marked = f" Markings: {', '.join(marking_names)}." if marking_names else ""
        return (
            f"Note created (ID: {note.get('id', 'unknown')}) attached to {len(object_ids)} entity/entities."
            f"{marked}{floor_note}"
        )

    # ── 10. Update SDO field(s) ───────────────────────────────────────

    async def _field_edit(root: str, object_id: str, key: str, value: Any) -> tuple[dict[str, Any], str | None]:
        """The ``EditInput`` setting *key* to *value* on an object, or why it is refused.

        A custom field (``x_opencti_cf_`` prefix) is no attribute OpenCTI edits
        by its name: its value goes in ``custom_field_values`` in the stored
        format (``{field_name, <type>_value}``), checked against the field's
        definition for the object's type; an empty value clears it.
        """
        if not key.startswith(_CUSTOM_FIELD_PREFIX):
            return {"key": key, "value": value if isinstance(value, list) else [value]}, None
        async with _client(headers, timeout=30) as client:
            data, err = await _graphql(
                client,
                base_url,
                headers,
                f"query ObjectType($id: String!) {{ {root}(id: $id) {{ entity_type }} }}",
                {"id": object_id},
            )
            if err:
                return {}, err
            entity_type = str((data.get(root) or {}).get("entity_type") or "")
            if not entity_type:
                return {}, f"Error: '{object_id}' not found."
            definitions, err = await _custom_field_definitions(client, entity_type)
        if err:
            return {}, f"Error: could not read the custom fields of {entity_type}: {err}"
        definition = definitions.get(key)
        if definition is None:
            return {}, (
                f"Error: {key} is no custom field of {entity_type} on this OpenCTI. "
                f"get_opencti_schema_attributes(entity_type='{entity_type}') lists them."
            )
        if value is None or value == "" or value == []:
            return {
                "key": "custom_field_values",
                "operation": "remove",
                "value": [{"field_name": definition.get("name")}],
            }, None
        values, problem = _coerce_custom_value(definition, value)
        if problem:
            return {}, f"Error: {problem}. Nothing was changed."
        return {
            "key": "custom_field_values",
            "operation": "add",
            "value": [_custom_field_edit_value(definition, values)],
        }, None

    async def _stored_state(client: Any, root: str, object_id: str) -> tuple[str | None, str | None]:
        """The object's ``updated_at`` and ``entity_type`` before a field patch; None when unread.

        OpenCTI drops an edit input equal to the stored value and returns the
        element untouched (``rebuildAndMergeInputFromExistingData``), so an
        ``updated_at`` that did not move across the patch is a write that
        changed nothing. The type picks the type's own patch mutation when it
        has one (``_TYPED_FIELD_PATCH``).
        """
        data, err = await _graphql(
            client,
            base_url,
            headers,
            f"query StoredUpdatedAt($id: String!) {{ {root}(id: $id) {{ updated_at entity_type }} }}",
            {"id": object_id},
        )
        if err:
            return None, None
        row = data.get(root) or {}
        stamp, entity_type = row.get("updated_at"), row.get("entity_type")
        return (str(stamp) if stamp else None), (str(entity_type) if entity_type else None)

    async def _stored_field(
        client: Any, root: str, object_id: str, key: str, entity_type: str | None
    ) -> tuple[bool, Any]:
        """``(read, value)`` of a native scalar field as stored; ``read`` is False when it cannot be read."""
        if key.startswith(_CUSTOM_FIELD_PREFIX) or not _FIELD_NAME.fullmatch(key):
            return False, None
        selection = f"stored: {key}"
        if root == "stixCoreObject":
            if not entity_type:
                return False, None
            selection = f"... on {entity_type.replace('-', '')} {{ {selection} }}"
        data, err = await _graphql(
            client,
            base_url,
            headers,
            f"query FieldValue($id: String!) {{ {root}(id: $id) {{ {selection} }} }}",
            {"id": object_id},
        )
        row = None if err else data.get(root)
        if not row or "stored" not in row:
            return False, None
        return True, row["stored"]

    def _same_value(stored: Any, requested: list[Any]) -> bool | None:
        """Whether *stored* equals the *requested* edit values; None when the types cannot be compared."""

        def norm(item: Any) -> str | None:
            if isinstance(item, bool):
                return str(item).lower()
            if isinstance(item, (int, float)):
                return repr(float(item))
            if isinstance(item, str):
                if item.strip().lower() in ("true", "false"):
                    return item.strip().lower()
                try:
                    return repr(float(item))
                except ValueError:
                    return item
            return None

        items = stored if isinstance(stored, list) else ([] if stored is None else [stored])
        have, want = [norm(i) for i in items], [norm(i) for i in requested]
        if None in have or None in want:
            return None
        return sorted(have) == sorted(want)

    async def _patch_answer(
        client: Any,
        root: str,
        object_id: str,
        entity_type: str | None,
        edit: dict[str, Any],
        key: str,
        target: str,
        before: str | None,
        result: dict[str, Any],
    ) -> str:
        """``Updated`` for a write that moved ``updated_at``; for one that did not, why.

        An ``updated_at`` that did not move is a write OpenCTI dropped: the
        field may already hold the value, or the type's own rules may have
        discarded the input (an indicator's patch drops a score equal to its
        decay base score). The field is read back to tell the two apart, so
        an ignored edit is never reported as a value already in place.
        """
        after = result.get("updated_at")
        if not (before and after and str(after) == before):
            return f"Updated '{key}' on {target}."
        same: bool | None = None
        stored: Any = None
        if edit.get("key") == key:
            read, stored = await _stored_field(client, root, object_id, key, entity_type)
            if read:
                same = _same_value(stored, list(edit.get("value") or []))
        if same:
            return (
                f"No change: '{key}' already holds this value on {target}. OpenCTI skipped the write; do not repeat it."
            )
        if same is False:
            return (
                f"Not applied: OpenCTI left '{key}' at {json.dumps(stored, default=str)} on {target} and "
                "ignored the edit; its rules for this type dropped the value. Repeating the same write will not change it."
            )
        return (
            f"No change: OpenCTI left {target} as it was. Either '{key}' already holds this value or OpenCTI's "
            "rules for this type dropped the edit: read the object to know which. Do not repeat the same write."
        )

    async def _edited_value(
        client: Any, root: str, object_id: str, key: str, raw_edits: Any, entity_type: str | None
    ) -> tuple[str | None, str | None, str]:
        """``(new value, stored updated_at, error)``: *raw_edits* applied to the field as stored.

        The value is read live (``FieldValue``), never from a cache; the edits
        follow ``sandbox_edit_file``'s contract (each ``find`` unique unless
        ``replace_all``, all or nothing). A list, a custom field or an
        unreadable field is refused, nothing written.
        """
        try:
            edits = editing.parse_edits(raw_edits)
        except editing.EditError as exc:
            return None, None, f"Error: the edits are refused: {exc}. Nothing was written."
        if key.startswith(_CUSTOM_FIELD_PREFIX) or not _FIELD_NAME.fullmatch(key):
            return (
                None,
                None,
                f"Error: edits take a native string field such as content or description, not '{key}'. Nothing was written.",
            )
        selection = f"stored: {key}"
        if root == "stixCoreObject":
            if not entity_type:
                return None, None, f"Error: could not read the type of '{object_id}'. Nothing was written."
            selection = f"... on {entity_type.replace('-', '')} {{ {selection} }}"
        data, err = await _graphql(
            client,
            base_url,
            headers,
            f"query FieldValue($id: String!) {{ {root}(id: $id) {{ updated_at {selection} }} }}",
            {"id": object_id},
        )
        if err:
            return None, None, f"{err}\nNothing was written."
        row = data.get(root)
        if not row:
            return None, None, f"Error: '{object_id}' not found. Nothing was written."
        stored = row.get("stored")
        if stored is not None and not isinstance(stored, str):
            return (
                None,
                None,
                (
                    f"Error: '{key}' holds a {type(stored).__name__}, not a string: edits apply to text fields only; "
                    "pass the whole new value in 'value'. Nothing was written."
                ),
            )
        try:
            applied = editing.apply_edits(stored or "", edits, read_with="get_opencti_entity")
        except editing.EditError as exc:
            return None, None, f"Error: '{key}': {exc}"
        stamp = row.get("updated_at")
        return applied.text, (str(stamp) if stamp else None), _edits_summary(edits, applied.replacements)

    async def _value_or_edits(
        client: Any, root: str, object_id: str, key: str, value: Any, edits: Any, entity_type: str | None
    ) -> tuple[Any, str | None, str, str | None]:
        """``(value to write, stored updated_at from the edits read, summary, error)``."""
        if value is not None:
            return (
                None,
                None,
                "",
                "Error: give either 'value' (the whole new value) or 'edits', not both. Nothing was written.",
            )
        new, stamp, summary_or_error = await _edited_value(client, root, object_id, key, edits, entity_type)
        if new is None:
            return None, None, "", summary_or_error
        return new, stamp, summary_or_error, None

    async def update_opencti_field(
        entity_id: str,
        key: str,
        value: str | list[str] | None = None,
        edits: list[dict[str, Any]] | None = None,
    ) -> str:
        """Update a field on a STIX domain object, a custom field (x_opencti_cf_...) included.

        *edits* (find/replace on a long text field as stored) replaces *value*:
        only the changed snippets travel, never the whole text.
        """
        summary = ""
        if edits:
            async with _client(headers, timeout=30) as client:
                before, entity_type = await _stored_state(client, "stixCoreObject", entity_id)
                value, stamp, summary, refused = await _value_or_edits(
                    client, "stixCoreObject", entity_id, key, value, edits, entity_type
                )
            if refused:
                return refused
            before = stamp or before
        elif value is None:
            return "Error: give either 'value' (the whole new value) or 'edits'. Nothing was written."
        edit, refused = await _field_edit("stixCoreObject", entity_id, key, value)
        if refused:
            return refused
        async with _client(headers, timeout=30) as client:
            if not edits:
                before, entity_type = await _stored_state(client, "stixCoreObject", entity_id)
            # A type with its own patch mutation applies the type's rules on an
            # edit (an indicator's score restarts its decay); the generic SDO
            # patch writes the field and skips them.
            typed = _TYPED_FIELD_PATCH.get(entity_type or "")
            query = typed[1] if typed else _GENERIC_FIELD_PATCH
            data, err = await _graphql(
                client,
                base_url,
                headers,
                query,
                {
                    "id": entity_id,
                    "input": [edit],
                },
            )
            if err:
                return err
            result = (
                (data.get(typed[0]) or {})
                if typed
                else ((data.get("stixDomainObjectEdit") or {}).get("fieldPatch") or {})
            )
            target = f"[{result.get('entity_type', '?')}] {result.get('id', entity_id)}"
            answer = await _patch_answer(
                client, "stixCoreObject", entity_id, entity_type, edit, key, target, before, result
            )
        return answer + summary

    # ── 11. Update relationship field(s) ─────────────────────────────

    async def update_opencti_relationship_field(
        relationship_id: str,
        key: str,
        value: str | list[str] | None = None,
        edits: list[dict[str, Any]] | None = None,
    ) -> str:
        """Update a field on a STIX core relationship, a custom field (x_opencti_cf_...) included."""
        query = """
        mutation UpdateRel($id: ID!, $input: [EditInput]!) {
            stixCoreRelationshipEdit(id: $id) {
                fieldPatch(input: $input) { id entity_type updated_at }
            }
        }
        """
        summary, stamp = "", None
        if edits:
            async with _client(headers, timeout=30) as client:
                value, stamp, summary, refused = await _value_or_edits(
                    client, "stixCoreRelationship", relationship_id, key, value, edits, None
                )
            if refused:
                return refused
        elif value is None:
            return "Error: give either 'value' (the whole new value) or 'edits'. Nothing was written."
        edit, refused = await _field_edit("stixCoreRelationship", relationship_id, key, value)
        if refused:
            return refused
        async with _client(headers, timeout=30) as client:
            before = stamp
            if not edits:
                before, _ = await _stored_state(client, "stixCoreRelationship", relationship_id)
            data, err = await _graphql(
                client,
                base_url,
                headers,
                query,
                {
                    "id": relationship_id,
                    "input": [edit],
                },
            )
            if err:
                return err
            result = (data.get("stixCoreRelationshipEdit") or {}).get("fieldPatch") or {}
            target = f"relationship {result.get('id', relationship_id)}"
            answer = await _patch_answer(
                client, "stixCoreRelationship", relationship_id, None, edit, key, target, before, result
            )
        return answer + summary

    # ── 12. Delete entity ────────────────────────────────────────────

    async def delete_opencti_entity(entity_id: str) -> str:
        """Delete any STIX core object (domain object or observable)."""
        query = """
        mutation DeleteEntity($id: ID!) {
            stixCoreObjectEdit(id: $id) { delete }
        }
        """
        async with _client(headers, timeout=30) as client:
            _, err = await _graphql(
                client,
                base_url,
                headers,
                query,
                {"id": entity_id},
            )
            if err and "cannot be found" in err.lower():
                hint = await _not_core_object_hint(client, str(entity_id or "").strip())
                if hint:
                    return hint
        if err:
            return err
        # In a draft the delete is only staged (#5450).
        verb = "staged for deletion" if headers.get("opencti-draft-id") else "deleted"
        return f"Entity {entity_id} {verb}."

    async def _not_core_object_hint(client: Any, object_id: str) -> str | None:
        """The tool to use when *object_id* is a label, which
        ``stixCoreObjectEdit`` cannot find: a label is no STIX core object.
        """
        if not object_id:
            return None
        data, err = await _graphql(client, base_url, headers, _LABEL_BY_NAME_QUERY, {"id": object_id}, live=True)
        label = None if err else data.get("label")
        if not (isinstance(label, dict) and label.get("id")):
            return None
        name = f"'{label.get('value')}' (id: `{label.get('id')}`)"
        if live_writes:
            tool = f"delete it with manage_opencti_label (action `delete`, label `{label.get('id')}`)"
        else:
            tool = (
                "no tool of this integration deletes a label; a person removes it in "
                "OpenCTI under Settings > Taxonomies > Labels"
            )
        return (
            f"Error: `{object_id}` is the label {name}, not a STIX core object, so "
            f"delete_opencti_entity cannot delete it: {tool}. Nothing was deleted."
        )

    # ── 12b. Merge same-type entities ────────────────────────────────
    #
    # Deliberately NOT added to _DRAFT_REQUIRED_TOOLS. OpenCTI's
    # ``stixEdit.merge`` ignores draft context entirely: ``stixObjectMerge`` ->
    # ``mergeEntities`` has no draft handling at all, and the draft id is only
    # used to scope Redis locks. Routing a merge through the draft gate would
    # therefore report "staged for human review" while irreversibly rewriting
    # the live graph -- OpenCTI's own UI disables merge inside a draft for
    # exactly that reason. A false sense of reviewability is worse than no
    # gate, so the guards here are explicit instead: autonomous runs are
    # refused, IDs must be passed verbatim (no name resolution in this tool),
    # and every participant is validated before anything is written.
    #
    # It is also intentionally absent from OPENCTI_MCP_TOOLS in
    # api/v1/mcp_platform.py, whose allow-list fails closed -- so the
    # ``direct_mutations`` MCP path cannot reach merge either.

    async def merge_opencti_entities(
        target_id: str,
        source_ids: list[str],
    ) -> str:
        """Merge same-type STIX entities into a target entity. Irreversible."""
        # An autonomous run has no interactive user, and OpenCTI cannot stage a
        # merge in a draft for later review. With human-in-the-loop enabled the
        # merge is escalated for explicit approval further down; without it
        # there is no human anywhere in the path, so refuse before spending any
        # network calls on a preflight whose result cannot be used.
        if autonomous and hitl_approval_fn is None:
            return (
                "❌ Merge refused: merging is irreversible and OpenCTI cannot "
                "stage it in a draft for review, so it is not available in "
                "autonomous runs unless the agent has human-in-the-loop "
                "enabled. Report the duplicate candidates you identified, with "
                "their IDs, and leave the merge to a human."
            )

        target = (target_id or "").strip()
        if not target:
            return "❌ `target_id` is required: the ID of the entity to keep."

        # An LLM may pass a single id as a bare string; treat it as one source
        # instead of letting GraphQL reject the shape.
        if isinstance(source_ids, str):
            source_ids = [source_ids]
        if not isinstance(source_ids, list):
            return "❌ `source_ids` must be a list of OpenCTI entity IDs."

        sources: list[str] = []
        for raw in source_ids:
            sid = str(raw).strip()
            if sid and sid != target and sid not in sources:
                sources.append(sid)
        if not sources:
            return (
                "❌ `source_ids` must contain at least one entity ID different "
                "from `target_id`. OpenCTI rejects merging an entity into itself."
            )

        # The same entity answers to several ids (internal id, standard_id,
        # any stix id), so the cap is enforced on RESOLVED entities after the
        # preflight. Before it, only the number of lookups is bounded.
        if len(sources) + 1 > _MERGE_MAX_PREFLIGHT_IDS:
            return (
                f"❌ Refusing to look up {len(sources) + 1} distinct ids for one "
                f"merge (at most {_MERGE_MAX_PREFLIGHT_IDS}; the merge itself is "
                f"limited to {_MERGE_MAX_PARTICIPANTS} entities). Pass one id per "
                "entity - several ids of the same entity are not needed - and "
                "split larger merges into smaller batches."
            )

        # Preflight: every participant must exist, be readable, and share the
        # target's entity_type. OpenCTI enforces the type rule server-side too,
        # but its raw "Cannot merge entities of different types" error does not
        # say which entity was the odd one out.
        async with _client(headers, timeout=30) as client:
            resolved: dict[str, dict] = {}
            for eid in [target, *sources]:
                data, err = await _graphql(
                    client,
                    base_url,
                    headers,
                    _MERGE_PREFLIGHT_QUERY,
                    {"id": eid},
                )
                if err:
                    return err
                obj = data.get("stixCoreObject")
                if not obj:
                    return (
                        f"❌ Entity '{eid}' was not found, or is not readable "
                        "with your permissions. Merge aborted; nothing was "
                        "changed."
                    )
                resolved[eid] = obj

            target_obj = resolved[target]
            target_type = target_obj.get("entity_type")
            target_iid = target_obj.get("id") or target

            # Compare RESOLVED identities: an alias of the target is a
            # self-merge, and two aliases of one source are one source.
            source_iids: dict[str, str] = {}
            dropped: list[str] = []
            for sid in sources:
                iid = resolved[sid].get("id") or sid
                if iid == target_iid:
                    dropped.append(f"'{sid}' is the target entity itself")
                elif iid in source_iids.values():
                    dropped.append(f"'{sid}' is the same entity as another source ({_merge_label(resolved[sid])})")
                else:
                    source_iids[sid] = iid
            if not source_iids:
                return (
                    "❌ `source_ids` must contain at least one entity different "
                    "from `target_id`, and every id given resolves to the "
                    f"target ({'; '.join(dropped)}). OpenCTI rejects merging an "
                    "entity into itself. Merge aborted; nothing was changed."
                )
            sources = list(source_iids)
            if len(sources) + 1 > _MERGE_MAX_PARTICIPANTS:
                return _merge_cap_refusal(len(sources) + 1)
            dropped_note = f"\nIgnored ids that duplicate a participant: {'; '.join(dropped)}." if dropped else ""

            mismatched = [
                f"{_merge_label(resolved[sid])} is {resolved[sid].get('entity_type')}"
                for sid in sources
                if resolved[sid].get("entity_type") != target_type
            ]
            if mismatched:
                return (
                    "❌ OpenCTI only merges entities of the same type. Target "
                    f"{_merge_label(target_obj)} is {target_type}, but "
                    f"{'; '.join(mismatched)}. Merge aborted; nothing was "
                    "changed."
                )

            # Autonomous run with HITL on: the merge only proceeds once a human
            # has approved THIS operation. Verified against the run's durable
            # human_input_history rather than taken on the model's word, and
            # bound to an action code so an approval cannot be replayed for a
            # different set of entities.
            if autonomous and hitl_approval_fn is not None:
                action_code = _merge_action_code(target_iid, list(source_iids.values()))
                if not await hitl_approval_fn(action_code):
                    plan = "\n".join(
                        f"  - {_merge_label(resolved[sid])} ({resolved[sid].get('entity_type')}, {source_iids[sid]})"
                        for sid in sources
                    )
                    return (
                        "⏸️ Human approval required before this merge. Nothing "
                        "has been changed yet.\n\n"
                        f"Keep: {_merge_label(target_obj)} "
                        f"({target_type}, {target_iid})\n"
                        f"Delete, merging into the above:\n{plan}{dropped_note}\n\n"
                        "Call `request_human_input` now, quoting the entities "
                        "above verbatim and telling the human their reply must "
                        f"START with `{HITL_APPROVAL_KEYWORD} {action_code}` to "
                        "confirm, naming no other code in that reply. Once they "
                        "have approved, call this tool again "
                        "with the same arguments and it will proceed. Any other "
                        "answer leaves the merge blocked - if the human "
                        "declines, do not retry, just report that the merge was "
                        "not approved."
                    )

            mutation = """
            mutation MergeEntities($id: ID!, $sourceIds: [String]!) {
                stixEdit(id: $id) {
                    merge(stixObjectsIds: $sourceIds) { id entity_type }
                }
            }
            """
            data, err = await _graphql(
                client,
                base_url,
                headers,
                mutation,
                {"id": target_iid, "sourceIds": list(source_iids.values())},
            )
        if err:
            return err
        merged = (data.get("stixEdit") or {}).get("merge") or {}
        kept_id = merged.get("id") or target_iid
        noun = "entity" if len(sources) == 1 else "entities"
        absorbed = ", ".join(_merge_label(resolved[sid]) for sid in sources)
        return (
            f"Merged {len(sources)} duplicate {target_type} {noun} into "
            f"{_merge_label(target_obj)} ({kept_id}).\n"
            f"Absorbed and now deleted: {absorbed}\n"
            "Aliases, relationships, container memberships and files from the "
            "absorbed entities were transferred to the kept entity. This "
            f"applied at once and cannot be undone.{dropped_note}"
        )

    # ── 13. Delete relationship ──────────────────────────────────────

    async def delete_opencti_relationship(relationship_id: str) -> str:
        """Delete a STIX core relationship."""
        query = """
        mutation DeleteRelationship($id: ID!) {
            stixCoreRelationshipEdit(id: $id) { delete }
        }
        """
        async with _client(headers, timeout=30) as client:
            _, err = await _graphql(
                client,
                base_url,
                headers,
                query,
                {"id": relationship_id},
            )
        if err:
            return err
        verb = "staged for deletion" if headers.get("opencti-draft-id") else "deleted"
        return f"Relationship {relationship_id} {verb}."

    # ── 14. Add label to an entity or relationship ───────────────────

    async def add_opencti_label(entity_id: str, label_name: str) -> str:
        """Add a label to an entity, observable, relationship or sighting.

        Looks the label up by name through ``label(id:)`` (not fuzzy search),
        falling back to the ``value`` filter (see ``_find_label``), before
        creating it. OpenCTI holds one label per
        ``normalizeName`` value (see ``_label_identity``), so an existing
        ``apt28`` is attached for ``APT28`` instead of being re-created -
        creating needs SETTINGS_SETLABELS, which attaching does not. The
        element is resolved before the label is created, so a missing element
        creates nothing, and its kind picks the edit root (``_ref_edit_root``).

        Returns the full updated entity or relationship so the caller can see
        the new state.
        """
        label_name = str(label_name or "").strip(_JS_TRIM_CHARS)
        if not label_name:
            return "Error: `label_name` is required."
        near_q = """
        query NearLabels($search: String) {
            labels(search: $search, first: 5) {
                edges { node { id value } }
            }
        }
        """
        create_q = """
        mutation CreateLabel($input: LabelAddInput!) {
            labelAdd(input: $input) { id value }
        }
        """
        async with _client(headers, timeout=30) as client:
            # Step 1: Find the label OpenCTI holds as this name.
            existing, label_edges, err = await _find_label(client, base_url, headers, label_name)
            if err:
                return err
            root, err = await _resolve_ref_target(client, base_url, headers, entity_id, "a label")
            if err:
                return err
            used_value = label_name
            if existing:
                label_id = existing["id"]
                used_value = existing.get("value") or label_name
            else:
                # Step 2: Create the label and get its ID back
                create_data, err = await _graphql(
                    client,
                    base_url,
                    headers,
                    create_q,
                    {"input": {"value": label_name}},
                )
                if err:
                    if not _is_permission_failure(err):
                        return err
                    near_data, near_err = await _graphql(client, base_url, headers, near_q, {"search": label_name})
                    # The lookup's own hits (accent-folded spellings) first.
                    near_edges = label_edges + ([] if near_err else _edges(near_data, "labels"))
                    near = list(dict.fromkeys(str(e.get("value")) for e in near_edges if e.get("value")))[:5]
                    hint = f" Existing labels that look close: {', '.join(near)}." if near else ""
                    return (
                        f"Error: failed to add label '{label_name}': no such label exists "
                        "in OpenCTI and this account cannot create labels "
                        "(creating one needs the SETTINGS_SETLABELS capability; "
                        f"attaching an existing one does not).{hint} Nothing was "
                        f"changed. OpenCTI answered: {err}"
                    )
                created = create_data.get("labelAdd") or {}
                label_id = created.get("id")
                if not label_id:
                    return f"Error: failed to create label '{label_name}'."
                used_value = created.get("value") or label_name
            # Step 3: Add the label to the element using the label ID
            _, err = await _graphql(
                client,
                base_url,
                headers,
                _ref_add_mutation("AddLabel", root),
                {
                    "id": entity_id,
                    "input": {
                        "toId": label_id,
                        "relationship_type": "object-label",
                    },
                },
            )
            if err:
                return err
            # Re-read the element to return its updated state
            element = None
            read_back = _REF_READ_BACK.get(root)
            if read_back:
                read_field, read_fields, render = read_back
                read_data, err = await _graphql(
                    client,
                    base_url,
                    headers,
                    f"query ReadEntity($id: String!) {{  {read_field}(id: $id) {{" + read_fields + "}}",
                    {"id": entity_id},
                )
                if err:
                    return err
                element = read_data.get(read_field)
        noun = _REF_TARGET_NOUN[root]
        added = f"Label '{used_value}' added"
        if used_value != label_name:
            added += f" (the existing label matching '{label_name}')"
        if element and read_back:
            return f"{added}. Updated {noun}:\n\n" + render(element, base_url)
        return f"{added} to {noun} {entity_id}."

    # ── 15. Remove label from an entity or relationship ──────────────

    async def remove_opencti_label(entity_id: str, label_name: str) -> str:
        """Remove a label from an entity, observable, relationship or sighting."""
        label_name = str(label_name or "").strip(_JS_TRIM_CHARS)
        if not label_name:
            return "Error: `label_name` is required."
        async with _client(headers, timeout=30) as client:
            existing, _, err = await _find_label(client, base_url, headers, label_name)
            if err:
                return err
            if not existing:
                return f"Label '{label_name}' not found."
            label_id = existing["id"]
            removed_value = existing.get("value") or label_name
            root, err = await _resolve_ref_target(client, base_url, headers, entity_id, "a label")
            if err:
                return err
            _, err = await _graphql(
                client,
                base_url,
                headers,
                _ref_delete_mutation("RemoveLabel", root),
                {
                    "id": entity_id,
                    "toId": label_id,
                    "relationship_type": "object-label",
                },
            )
        if err:
            return err
        return f"Label '{removed_value}' removed from {_REF_TARGET_NOUN[root]} {entity_id}."

    # ── 16. Add marking definition to an entity or relationship ──────

    async def add_opencti_marking(
        entity_id: str,
        marking_definition_id: str,
    ) -> str:
        """Add a marking definition (TLP, PAP, etc.) to an entity, observable,
        relationship or sighting.

        An ordered type (TLP, PAP) holds one level (#4958): a raise replaces
        the lower marking of that type, and an add at or below the level held
        is refused, nothing changed (a downgrade needs approval).
        """
        async with _client(headers, timeout=30) as client:

            async def _marking_gql(
                query: str, variables: dict[str, Any] | None = None
            ) -> tuple[dict[str, Any], str | None]:
                return await _graphql(client, base_url, headers, query, variables)

            added: dict[str, Any] | None = None
            if marking_definition_id.lower().startswith("marking-definition--") or ":" in marking_definition_id:
                # A STIX id or a definition name: OpenCTI's relationAdd wants the
                # internal id (markings.resolve_markings).
                nodes, err = await resolve_markings(_marking_gql, [marking_definition_id])
                if err:
                    return err
                added = nodes[0]
                marking_definition_id = added["id"]
            element: dict[str, Any] = {}
            root, err = await _resolve_ref_target(client, base_url, headers, entity_id, "a marking", element)
            if err:
                return err
            held = [m for m in element.get("objectMarking") or [] if isinstance(m, dict) and m.get("id")]
            lower: list[dict[str, Any]] = []
            if any(marking_type(m) in ORDERED_MARKING_TYPES for m in held):
                if added is None:
                    nodes, err = await resolve_markings(_marking_gql, [marking_definition_id])
                    if err:
                        return err
                    added = nodes[0]
                    marking_definition_id = added["id"]
                lower, blocking = ordered_raise(held, added)
                if blocking:
                    return (
                        f"Error: this {_REF_TARGET_NOUN[root]} already carries "
                        f"{', '.join(marking_label(m) for m in blocking)}, at or above "
                        f"{marking_label(added)}: adding it would leave two {marking_type(added)} "
                        "levels or lower the object, which needs approval (remove_opencti_marking "
                        "first). Nothing was changed."
                    )
            _, err = await _graphql(
                client,
                base_url,
                headers,
                _ref_add_mutation("AddMarking", root),
                {
                    "id": entity_id,
                    "input": {
                        "toId": marking_definition_id,
                        "relationship_type": "object-marking",
                    },
                },
            )
            if err:
                return err
            replaced: list[str] = []
            left: list[str] = []
            for node in lower:
                # OpenCTI may already have replaced it on the add: a failed
                # delete is checked against the element read back below.
                await _graphql(
                    client,
                    base_url,
                    headers,
                    _ref_delete_mutation("RemoveMarking", root),
                    {"id": entity_id, "toId": node["id"], "relationship_type": "object-marking"},
                )
            if lower:
                after: dict[str, Any] = {}
                _, read_err = await _resolve_ref_target(client, base_url, headers, entity_id, "a marking", after)
                now = {str(m.get("id")) for m in after.get("objectMarking") or [] if isinstance(m, dict)}
                for node in lower:
                    (left if read_err or node["id"] in now else replaced).append(marking_label(node))
        noun = f"{_REF_TARGET_NOUN[root]} {entity_id}"
        if added is None:
            return f"Marking definition {marking_definition_id} added to {noun}."
        answer = f"Marking {marking_label(added)} ({marking_definition_id}) added to {noun}."
        if replaced:
            answer += f" It replaced {', '.join(replaced)}."
        if left:
            answer += (
                f" Warning: {', '.join(left)} could not be confirmed removed; "
                "check with get_opencti_entity and remove_opencti_marking."
            )
        return answer

    # ── 17. Remove marking definition from an entity or relationship ─

    async def remove_opencti_marking(
        entity_id: str,
        marking_definition_id: str,
    ) -> str:
        """Remove a marking definition from an entity, observable, relationship
        or sighting."""
        async with _client(headers, timeout=30) as client:
            root, err = await _resolve_ref_target(client, base_url, headers, entity_id, "a marking")
            if err:
                return err
            _, err = await _graphql(
                client,
                base_url,
                headers,
                _ref_delete_mutation("RemoveMarking", root),
                {
                    "id": entity_id,
                    "toId": marking_definition_id,
                    "relationship_type": "object-marking",
                },
            )
        if err:
            return err
        return f"Marking definition {marking_definition_id} removed from {_REF_TARGET_NOUN[root]} {entity_id}."

    # ── 18. Get container with all objects ────────────────────────────

    container_types = {
        "Report",
        "Grouping",
        "Note",
        "Observed-Data",
        "Opinion",
        "Case-Incident",
        "Case-Rfi",
        "Case-Rft",
        "Feedback",
    }

    async def get_opencti_container_full(
        container_id: str,
        limit: int = 200,
        after: str | None = None,
        types: list[str] | None = None,
        compact: bool = False,
        view: str | None = None,
    ) -> str | ToolResult:
        """Fetch a container and resolve all entities and relationships.

        In a draft (#5111) the read is the draft's view and each member is
        marked ``live``, ``draft-added`` or ``draft-removed`` from its
        ``draftVersion``; ``view="live"`` reads the live container for this
        call only (the run's draft unchanged) and ``view="both"`` compares the
        two, listing the members the draft removes too.

        The objects come by page of at most ``_CONTAINER_PAGE_MAX``: ``after``
        (the cursor a previous page named) reads the next one, ``types``
        keeps the objects of those types, ``compact`` drops the object
        descriptions so a whole page fits the tool-output cap.

        The container also comes back structured: its own scalar fields, the
        object count, ``entities`` and ``relationships`` (each record as
        OpenCTI answered it), ``next_cursor`` and ``has_more``, so a
        ``to_workset`` JSON split on either list stores one workset item per
        object.
        """
        # Compact from/to resolution for relationship endpoints
        ft = (
            "... on BasicObject { id entity_type } "
            "... on AttackPattern { name } "
            "... on Campaign { name } "
            "... on CourseOfAction { name } "
            "... on Individual { name } "
            "... on Organization { name } "
            "... on Sector { name } "
            "... on System { name } "
            "... on Indicator { name } "
            "... on Infrastructure { name } "
            "... on IntrusionSet { name } "
            "... on Position { name } "
            "... on City { name } "
            "... on Country { name } "
            "... on Region { name } "
            "... on Malware { name } "
            "... on ThreatActor { name } "
            "... on Tool { name } "
            "... on Vulnerability { name } "
            "... on Incident { name } "
            "... on Event { name } "
            "... on Channel { name } "
            "... on Narrative { name } "
            "... on DataComponent { name } "
            "... on DataSource { name } "
            "... on Case { name } "
            "... on StixCyberObservable { observable_value }"
        )
        # Node selection for objects inside the container
        nd = (
            "... on BasicObject { id entity_type } "
            "... on BasicRelationship { id entity_type } "
            "... on AttackPattern { name description } "
            "... on Campaign { name description } "
            "... on CourseOfAction { name description } "
            "... on Incident { name description } "
            "... on Indicator { name description } "
            "... on Infrastructure { name description } "
            "... on IntrusionSet { name description } "
            "... on Malware { name description } "
            "... on ThreatActor { name description } "
            "... on Tool { name description } "
            "... on Vulnerability { name description } "
            "... on Report { name description } "
            "... on Note { attribute_abstract content } "
            "... on ObservedData { first_observed last_observed } "
            "... on Opinion { explanation opinion } "
            "... on Grouping { name description } "
            "... on Individual { name description } "
            "... on Organization { name description } "
            "... on Sector { name description } "
            "... on System { name description } "
            "... on City { name description } "
            "... on Country { name description } "
            "... on Region { name description } "
            "... on Position { name description } "
            "... on Event { name description } "
            "... on Channel { name description } "
            "... on Narrative { name description } "
            "... on DataComponent { name description } "
            "... on DataSource { name description } "
            "... on Case { name description } "
            "... on StixCyberObservable { observable_value x_opencti_description } "
            "... on IPv4Addr { value } "
            "... on IPv6Addr { value } "
            "... on DomainName { value } "
            "... on Url { value } "
            "... on EmailAddr { value } "
            "... on Hostname { value } "
            "... on StixFile { sco_name: name } "
            "... on Software { sco_name: name } "
            "... on Mutex { sco_name: name } "
            "... on StixCoreRelationship { "
            "relationship_type description start_time stop_time "
            "from { " + ft + " } "
            "to { " + ft + " } "
            "}"
        )
        # Objects connection block (reused for each container type)
        oc = (
            "objects(first: $first, after: $after, types: $types) { edges { node { "
            + nd
            + " } } pageInfo { endCursor hasNextPage globalCount } }"
        )
        # Author resolution
        cb = "createdBy { ... on Identity { id name entity_type } }"
        # Attached files
        fi = "importFiles(first: 10) { edges { node { id name uploadStatus lastModified metaData { mimetype } } } }"
        query = (
            "query ContainerFull($id: String!, $first: Int, $after: ID, $types: [String]) { "
            "stixDomainObject(id: $id) { "
            "id entity_type standard_id created_at "
            "... on Report { name description report_types published "
            "report_content: content " + cb + " " + fi + " " + oc + " } "
            "... on Grouping { name description context " + cb + " " + fi + " " + oc + " } "
            "... on Note { attribute_abstract content note_types " + cb + " " + fi + " " + oc + " } "
            "... on ObservedData { first_observed last_observed "
            "number_observed " + cb + " " + fi + " " + oc + " } "
            "... on Opinion { explanation opinion " + cb + " " + fi + " " + oc + " } "
            "... on CaseIncident { name description " + cb + " " + fi + " " + oc + " } "
            "... on CaseRfi { name description " + cb + " " + fi + " " + oc + " } "
            "... on CaseRft { name description " + cb + " " + fi + " " + oc + " } "
            "... on Feedback { name description " + cb + " " + fi + " " + oc + " } "
            "} }"
        )
        first = min(max(limit, 1), _CONTAINER_PAGE_MAX)
        type_filter = [t for t in (types or []) if t] or None
        run_draft = headers.get(_DRAFT_HEADER) or ""
        view = (view or "").strip().lower() or ("draft" if run_draft else "live")
        if view not in _CONTAINER_VIEWS:
            return f'Unknown view "{view}": use one of {", ".join(_CONTAINER_VIEWS)}.'
        # Without a draft the three views are the live graph: the read is unchanged.
        marked = bool(run_draft) and view != "live"
        live_ids: set[str] = set()
        removed: list[dict[str, Any]] = []
        membership_bounded = False
        async with _client(headers, timeout=60) as client:
            data, err = await _graphql(
                client,
                base_url,
                headers,
                _with_draft_version(query) if marked else query,
                {
                    "id": container_id,
                    "first": first,
                    "after": after or None,
                    "types": type_filter,
                },
                live=bool(run_draft) and view == "live",
            )
            if not err and marked:
                # A live member copied into the draft carries a draft operation too
                # (update_linked): membership is read against the live container,
                # over the first _CONTAINER_PAGE_MAX members of each side.
                live_nodes, live_more, err = await _container_member_nodes(
                    client,
                    base_url,
                    headers,
                    query if view == "both" else _CONTAINER_MEMBER_IDS_QUERY,
                    container_id,
                    type_filter,
                    live=True,
                )
                draft_nodes: list[dict[str, Any]] = []
                draft_more = False
                if not err and view == "both":
                    draft_nodes, draft_more, err = await _container_member_nodes(
                        client, base_url, headers, _CONTAINER_MEMBER_IDS_QUERY, container_id, type_filter, live=False
                    )
                live_ids = {str(n["id"]) for n in live_nodes if n.get("id")}
                draft_ids = {str(n["id"]) for n in draft_nodes if n.get("id")}
                membership_bounded = live_more or draft_more
                # The members the draft removes are listed with the first page only.
                removed = [] if after or view != "both" else [n for n in live_nodes if n.get("id") not in draft_ids]
        if err:
            return err
        sdo = data.get("stixDomainObject")
        if not sdo:
            return not_found_message(f"Container {container_id}", headers)
        etype = sdo.get("entity_type", "Unknown")
        if etype not in container_types:
            return (
                f"Entity {container_id} is a {etype}, not a container. "
                "Container types: " + ", ".join(sorted(container_types)) + "."
            )
        # ── Container header ──
        cname = sdo.get("name") or sdo.get("attribute_abstract") or sdo.get("explanation") or sdo.get("id", "Unknown")
        lines: list[str] = [f"=== [{etype}] {cname} ==="]
        sdo_id = sdo.get("id", "")
        lines.append(f"ID: {sdo_id or 'N/A'}")
        if sdo_id and base_url:
            lines.append(f"Link: [Open in OpenCTI]({base_url}/dashboard/id/{sdo_id})")
        if sdo.get("standard_id"):
            lines.append(f"STIX ID: {sdo['standard_id']}")
        # The container's own texts are shown whole, like get_opencti_entity's;
        # only the objects it holds are cut, marked.
        if sdo.get("description"):
            lines.append(f"Description: {sdo['description']}")
        for field, label in (
            ("report_types", "Report types"),
            ("published", "Published"),
            ("context", "Context"),
            ("note_types", "Note types"),
            ("opinion", "Opinion"),
            ("first_observed", "First observed"),
            ("last_observed", "Last observed"),
            ("number_observed", "Number observed"),
        ):
            val = sdo.get(field)
            if val:
                if isinstance(val, list):
                    lines.append(f"{label}: {', '.join(str(v) for v in val)}")
                else:
                    lines.append(f"{label}: {val}")
        # Report.content is aliased: its String clashes with Note.content's String!.
        content = sdo.get("content") or sdo.get("report_content")
        if content:
            lines.append(f"Content: {content}")

        # ── Author ──
        created_by = sdo.get("createdBy")
        if created_by and isinstance(created_by, dict):
            author_name = created_by.get("name", "Unknown")
            author_type = created_by.get("entity_type", "")
            lines.append(f"Author: {author_name}" + (f" ({author_type})" if author_type else ""))
        else:
            lines.append("Author: Unknown")

        # ── Attached files ──
        import_files = sdo.get("importFiles") or {}
        file_edges = import_files.get("edges", []) if isinstance(import_files, dict) else []
        file_nodes = [e["node"] for e in file_edges if e.get("node")]
        if file_nodes:
            lines.append("")
            lines.append(f"--- Attached Files ({len(file_nodes)}) ---")
            for fn in file_nodes:
                f_name = fn.get("name", "unknown")
                f_id = fn.get("id", "N/A")
                f_mime = (fn.get("metaData") or {}).get("mimetype", "unknown")
                f_status = fn.get("uploadStatus", "")
                line = f"  {f_name} (ID: {f_id}, MIME: {f_mime})"
                if f_status:
                    line += f" [{f_status}]"
                if fn.get("id"):
                    line += f" - download: {_storage_url(base_url, 'get', fn['id'])}"
                lines.append(line)
            if _offers_file_download(offered_tools()):
                lines.append(f"  → Use {_DOWNLOAD_FILE_TOOL} with the file ID to read file contents.")

        # ── Extract objects ──
        obj_data = sdo.get("objects") or {}
        if not isinstance(obj_data, dict):
            obj_data = {}
        edges = obj_data.get("edges", [])
        page_info = obj_data.get("pageInfo") or {}
        total = page_info.get("globalCount", len(edges))
        nodes = [e["node"] for e in edges if e.get("node")]
        next_cursor = page_info.get("endCursor") if page_info.get("hasNextPage") else None
        if marked:
            for n in nodes:
                _mark_draft_member(n, live_ids)
            shown_ids = {n.get("id") for n in nodes}
            for n in removed:
                if n.get("id") not in shown_ids:
                    n["draft_operation"], n["membership"] = _REMOVED_FROM_CONTAINER, "draft-removed"
                    nodes.append(n)

        # Separate entities from relationships
        ent_list: list[dict] = []
        rel_list: list[dict] = []
        for n in nodes:
            if n.get("relationship_type") or "relationship" in (n.get("entity_type") or "").lower():
                rel_list.append(n)
            else:
                ent_list.append(n)

        # ── Entities ──
        lines.append("")
        lines.append(f"--- Entities ({len(ent_list)}) ---")
        if not ent_list:
            lines.append("  (none)")
        for ent in ent_list:
            et = ent.get("entity_type", "?")
            en = (
                ent.get("name")
                or ent.get("sco_name")  # aliased name for SCO types
                or ent.get("observable_value")
                or ent.get("value")
                or ent.get("attribute_abstract")
                or ent.get("explanation")
                or ent.get("id", "?")
            )
            line = f"  [{et}] {en} (ID: {ent.get('id', 'N/A')})"
            if marked:
                line += _draft_member_marker(ent)
            ed = ent.get("description") or ent.get("x_opencti_description") or ent.get("content") or ""
            if ed and not compact:
                ed = clip_text(ed, LISTING_CONTAINER_ITEM_TEXT_LIMIT, _entity_read_call(ent))
                line += f"\n    Description: {ed}"
            lines.append(line)

        # ── Relationships ──
        lines.append("")
        lines.append(f"--- Relationships ({len(rel_list)}) ---")
        if not rel_list:
            lines.append("  (none)")
        for rel in rel_list:
            fr = rel.get("from") or {}
            to = rel.get("to") or {}
            fn = fr.get("name") or fr.get("observable_value") or fr.get("id", "?")
            tn = to.get("name") or to.get("observable_value") or to.get("id", "?")
            line = f"  [{rel.get('relationship_type', '?')}] (ID: {rel.get('id', 'N/A')})"
            if marked:
                line += _draft_member_marker(rel)
            line += f"\n    From: [{fr.get('entity_type', '?')}] {fn} (ID: {fr.get('id', 'N/A')})"
            line += f"\n    To: [{to.get('entity_type', '?')}] {tn} (ID: {to.get('id', 'N/A')})"
            if rel.get("start_time"):
                line += f"\n    Start: {rel['start_time']}"
            if rel.get("stop_time"):
                line += f"\n    Stop: {rel['stop_time']}"
            if rel.get("description") and not compact:
                rd = clip_text(
                    rel["description"],
                    LISTING_CONTAINER_ITEM_TEXT_LIMIT,
                    _relationship_read_call(rel),
                )
                line += f"\n    Description: {rd}"
            lines.append(line)

        # ── Summary ──
        if membership_bounded:
            lines.append("")
            lines.append(_membership_window_note())
        lines.append(
            _container_page_summary(
                shown=len(nodes),
                total=total,
                first=first,
                after=after,
                next_cursor=next_cursor,
                type_filter=type_filter,
            )
        )
        structured = {
            "id": sdo_id,
            "entity_type": etype,
            "name": cname,
            "standard_id": sdo.get("standard_id"),
            "total_objects": total,
            "shown_objects": len(nodes),
            "next_cursor": next_cursor,
            "has_more": next_cursor is not None,
            "entities": ent_list,
            "relationships": rel_list,
        }
        if marked:
            structured["membership_exact"] = not membership_bounded
        return ToolResult(tool_call_id="", content="\n".join(lines), structured=structured)

    # ── 19. Create STIX indicator ────────────────────────────────────

    async def create_opencti_indicator(
        name: str = "",
        pattern: str = "",
        pattern_type: str = "stix",
        pattern_version: str = "",
        observable_type: str = "",
        observable_value: str = "",
        hash_algorithm: str = "",
        description: str = "",
        confidence: int | None = None,
        x_opencti_score: int | None = None,
        x_opencti_main_observable_type: str = "",
        x_opencti_detection: bool | None = None,
        indicator_types: list[str] | None = None,
        kill_chain_phases: list[str] | None = None,
        valid_from: str = "",
        valid_until: str = "",
        revoked: bool | None = None,
        created_by: str = "",
        object_marking: list[str] | None = None,
        object_label: list[str] | None = None,
        object_organization: list[str] | None = None,
        external_references: list[str] | None = None,
        based_on: list[str] | None = None,
        create_observables: bool = False,
        attributes: dict[str, Any] | None = None,
    ) -> str:
        """Create a STIX indicator in OpenCTI.

        ``pattern_type`` defaults to ``stix`` and can be any pattern language
        the platform accepts (``stix``, ``sigma``, ``yara``, ``snort``,
        ``suricata``, ``spl``, ``eql``, ``kql``, ``shodan``, ``tanium-signal``,
        …). For any non-STIX language you MUST supply the raw ``pattern``
        verbatim. For ``stix`` you may instead provide ``observable_type`` +
        ``observable_value`` (+ optional ``hash_algorithm`` for file hashes) to
        auto-generate the pattern. Set ``x_opencti_main_observable_type``
        explicitly for non-STIX detections (it cannot be inferred from a
        non-STIX pattern) and ``x_opencti_detection=true`` to flag the
        indicator as a detection rule.
        """
        pattern_type = (pattern_type or "stix").strip()
        is_stix = pattern_type.lower() == "stix"

        # Build or validate pattern. Auto-generation is STIX-only — every other
        # pattern language (kql, sigma, yara, …) must be supplied verbatim.
        if not pattern:
            if not is_stix:
                return (
                    f"Error: a raw 'pattern' is required for pattern_type "
                    f"'{pattern_type}'. Auto-generation from observable_type/"
                    "observable_value is only supported for pattern_type 'stix'."
                )
            if not observable_type or not observable_value:
                return (
                    "Error: provide either 'pattern' (raw STIX pattern) or both "
                    "'observable_type' and 'observable_value' for auto-generation."
                )
            pattern = _build_stix_pattern(
                observable_type,
                observable_value,
                hash_algorithm,
            )
            if not pattern:
                if hash_algorithm:
                    return f"Error: unrecognized hash algorithm '{hash_algorithm}'."
                supported = ", ".join(sorted(_STIX_PATTERN_MAP.keys()))
                return (
                    f"Error: cannot auto-generate pattern for type "
                    f"'{observable_type}'. Supported types: {supported}. "
                    "For other types, provide a raw STIX pattern."
                )

        # Determine the main observable type for OpenCTI metadata. An explicit
        # value always wins; otherwise fall back to observable_type and, for
        # STIX patterns only, token inference. Non-STIX patterns (kql, sigma, …)
        # carry no STIX token, so the field is omitted when unknown rather than
        # set to a junk "Unknown".
        main_obs_type = x_opencti_main_observable_type or observable_type
        if hash_algorithm and not main_obs_type:
            main_obs_type = "StixFile"
        if not main_obs_type and is_stix:
            # Infer from pattern string
            _infer: dict[str, str] = {
                "ipv4-addr:": "IPv4-Addr",
                "ipv6-addr:": "IPv6-Addr",
                "domain-name:": "Domain-Name",
                "url:": "Url",
                "email-addr:": "Email-Addr",
                "mac-addr:": "Mac-Addr",
                "file:": "StixFile",
                "hostname:": "Hostname",
                "autonomous-system:": "Autonomous-System",
                "directory:": "Directory",
                "mutex:": "Mutex",
                "software:": "Software",
                "user-agent:": "User-Agent",
                "process:": "Process",
                "network-traffic:": "Network-Traffic",
                "windows-registry-key:": "Windows-Registry-Key",
            }
            for token, otype in _infer.items():
                if token in pattern:
                    main_obs_type = otype
                    break

        query = """
        mutation CreateIndicator($input: IndicatorAddInput!) {
            indicatorAdd(input: $input) {
                id entity_type standard_id name pattern pattern_type
                valid_from valid_until x_opencti_score x_opencti_detection
                x_opencti_main_observable_type
            }
        }
        """
        input_data: dict[str, Any] = {
            "name": name or pattern,
            "pattern": pattern,
            "pattern_type": pattern_type,
        }
        if main_obs_type:
            input_data["x_opencti_main_observable_type"] = main_obs_type
        if pattern_version:
            input_data["pattern_version"] = pattern_version
        if description:
            input_data["description"] = description
        if confidence is not None:
            input_data["confidence"] = confidence
        if x_opencti_score is not None:
            input_data["x_opencti_score"] = x_opencti_score
        if x_opencti_detection is not None:
            input_data["x_opencti_detection"] = x_opencti_detection
        if indicator_types:
            input_data["indicator_types"] = indicator_types
        if kill_chain_phases:
            input_data["killChainPhases"] = kill_chain_phases
        if valid_from:
            input_data["valid_from"] = valid_from
        if valid_until:
            input_data["valid_until"] = valid_until
        if revoked is not None:
            input_data["revoked"] = revoked
        if based_on:
            input_data["basedOn"] = based_on
        if create_observables:
            # NOTE: the schema field is ``createObservables`` (Boolean) — the
            # previous ``x_create_opencti_observables`` key is not part of
            # IndicatorAddInput and made GraphQL reject the whole mutation.
            input_data["createObservables"] = True
        marking_ids, marking_names, err = await _resolve_object_marking(object_marking)
        if err:
            return err
        _apply_stix_metadata(
            input_data,
            created_by=created_by,
            object_marking=marking_ids,
            object_label=object_label,
            object_organization=object_organization,
            external_references=external_references,
        )
        if refused := await _prepare_create_input("Indicator", input_data, attributes):
            return refused
        marking_ids, marking_names, floor_note = await _floor_to_sources(
            marking_ids, marking_names, list(based_on or [])
        )
        if marking_ids:
            input_data["objectMarking"] = marking_ids
        async with _client(headers, timeout=30) as client:
            data, err = await _graphql(
                client,
                base_url,
                headers,
                query,
                {"input": input_data},
            )
        if err:
            return err
        ind = data.get("indicatorAdd", {})
        lines = [
            f"Indicator created: {ind.get('name', name or pattern)}",
            f"  ID: {ind.get('id', 'unknown')}",
            f"  STIX ID: {ind.get('standard_id', 'N/A')}",
            f"  Pattern type: {ind.get('pattern_type', pattern_type)}",
            f"  Pattern: {ind.get('pattern', pattern)}",
        ]
        _obs = ind.get("x_opencti_main_observable_type") or main_obs_type
        if _obs:
            lines.append(f"  Observable type: {_obs}")
        if ind.get("x_opencti_detection") is not None:
            lines.append(f"  Detection: {ind['x_opencti_detection']}")
        if ind.get("x_opencti_score") is not None:
            lines.append(f"  Score: {ind['x_opencti_score']}")
        if ind.get("valid_from"):
            lines.append(f"  Valid: {ind['valid_from']} → {ind.get('valid_until', 'ongoing')}")
        if create_observables:
            lines.append("  Observables created from pattern: Yes")
        if marking_names:
            lines.append(f"  Markings: {', '.join(marking_names)}")
        if floor_note:
            lines.append(f"  {floor_note.strip()}")
        return "\n".join(lines)

    # ── 19bis. Write collected indicators server side (#2686) ────────────

    async def _container_markings(container_id: str) -> tuple[list[dict[str, Any]], str | None]:
        """The marking definitions a container carries, or why they could not be read."""
        query = f"""
        query ContainerMarkings($id: String!) {{
            container(id: $id) {{ id objectMarking {{ {_OBJECT_MARKING_FIELDS} }} }}
        }}
        """
        async with _client(headers, timeout=30) as client:
            data, err = await _graphql(client, base_url, headers, query, {"id": container_id})
        if err:
            return [], err
        container = data.get("container") or {}
        if not container:
            return [], f"Error: container '{container_id}' not found."
        nodes = [m for m in container.get("objectMarking") or [] if isinstance(m, dict) and m.get("id")]
        for node in nodes:
            _resolved_markings[str(node["id"]).lower()] = node
        return nodes, None

    async def _object_markings(
        ids: list[str],
        known: dict[str, list[dict[str, Any]] | None],
        read_headers: dict[str, str] | None = None,
        reasons: dict[str, str] | None = None,
    ) -> None:
        """Read the markings of each object in *ids* not yet in *known* (None when unreadable) (#3816).

        An object is any STIX core object or relationship (an indicator, a
        threat entity, a container). The ids are read with one list query per
        chunk (``_read_by_ids``), never one alias each: OpenCTI rejects a
        document with more than 2 calls of one root field (#3918). A chunk
        whose query errors is split in halves until each error is pinned to its
        own id: a bad id costs only itself (#3914). *reasons* receives, per
        unread id, why: ``not found``, ``error: ...`` or ``not a core object or
        relationship``.
        """
        missing = [i for i in dict.fromkeys(ids) if i and i not in known]
        hdrs = headers if read_headers is None else read_headers
        why: dict[str, str] = {} if reasons is None else reasons
        # A transport failure errors every split too: bound the extra reads.
        splits = [len(missing) // 5 + 20]
        selection = (
            "... on StixObject { id standard_id x_opencti_stix_ids }"
            " ... on StixRelationship { id standard_id x_opencti_stix_ids }"
            f" ... on StixCoreObject {{ objectMarking {{ {_OBJECT_MARKING_FIELDS} }} }}"
            f" ... on StixCoreRelationship {{ objectMarking {{ {_OBJECT_MARKING_FIELDS} }} }}"
        )

        async def read(batch: list[str]) -> None:
            nodes, err = await _read_by_ids("ObjectMarkings", "stixObjectOrStixRelationships", selection, batch, hdrs)
            if err and len(batch) > 1 and splits[0] > 0:
                splits[0] -= 1
                half = len(batch) // 2
                await read(batch[:half])
                await read(batch[half:])
                return
            for ident in batch:
                node = None if err else nodes.get(ident)
                found = node.get("objectMarking") if isinstance(node, dict) else None
                if isinstance(found, list):
                    known[ident] = [m for m in found if isinstance(m, dict) and m.get("id")]
                    continue
                known[ident] = None
                if err:
                    why[ident] = f"error: {(err.strip().splitlines() or [''])[0][:200]}"
                elif isinstance(node, dict):
                    why[ident] = "not a core object or relationship"
                else:
                    why[ident] = "not found"

        for start in range(0, len(missing), _IDS_PER_QUERY):
            await read(missing[start : start + _IDS_PER_QUERY])

    async def _read_by_ids(
        name: str,
        root: str,
        selection: str,
        ids: list[str],
        read_headers: dict[str, str] | None = None,
        types: list[str] | None = None,
    ) -> tuple[dict[str, dict[str, Any]], str | None]:
        """The node each of *ids* names, read with ONE list root field per document (#3918).

        *root* is a connection (``stixCoreObjects``,
        ``stixObjectOrStixRelationships``) filtered on the special key ``ids``,
        which matches internal, standard and STIX ids; the id list is one
        variable, so a document never repeats a root field, whatever the count
        (OpenCTI's GraphQL armor allows 2 calls of one root field per
        document). *selection* must select ``id``, ``standard_id`` and
        ``x_opencti_stix_ids``, the keys an answer is matched back by. An id
        absent from the map was not found (or is not readable by the token).
        Pages past the first are followed up to ``_ID_QUERY_PAGES``.
        """
        hdrs = headers if read_headers is None else read_headers
        wanted = {ident.lower(): ident for ident in ids if ident}
        found: dict[str, dict[str, Any]] = {}
        if not wanted:
            return found, None
        type_param = ", $types: [String]" if types is not None else ""
        type_arg = ", types: $types" if types is not None else ""
        query = (
            f"query {name}($filters: FilterGroup, $first: Int, $after: ID{type_param}) {{"
            f"  {root}(filters: $filters, first: $first, after: $after{type_arg}) {{"
            f"    edges {{ node {{ {selection} }} }}"
            "    pageInfo { hasNextPage endCursor }"
            "  }"
            "}"
        )
        variables: dict[str, Any] = {"filters": _ids_filter(list(wanted.values())), "first": len(wanted)}
        if types is not None:
            variables["types"] = types
        after: str | None = None
        async with _client(hdrs, timeout=30) as client:
            for _page in range(_ID_QUERY_PAGES):
                data, err = await _graphql(client, base_url, hdrs, query, {**variables, "after": after})
                if err:
                    return {}, err
                for node in _edges(data, root):
                    if not isinstance(node, dict):
                        continue
                    for key in _node_ids(node) & wanted.keys():
                        found.setdefault(wanted[key], node)
                page = ((data or {}).get(root) or {}).get("pageInfo") or {}
                after = page.get("endCursor")
                if len(found) == len(wanted) or not page.get("hasNextPage") or not after:
                    break
        return found, None

    async def _source_confidences(ids: list[str], known: dict[str, int | None]) -> None:
        """Read the confidence of each indicator in *ids* not yet in *known* (None when unreadable).

        One list query per chunk of ids (#3918), never one alias per source.
        """
        missing = [i for i in dict.fromkeys(ids) if i and i not in known]
        selection = "id standard_id x_opencti_stix_ids ... on Indicator { confidence }"
        for start in range(0, len(missing), _IDS_PER_QUERY):
            batch = missing[start : start + _IDS_PER_QUERY]
            nodes, err = await _read_by_ids(
                "SourceConfidence", "stixCoreObjects", selection, batch, types=["Indicator"]
            )
            for source in batch:
                node = None if err else nodes.get(source)
                value = node.get("confidence") if isinstance(node, dict) else None
                known[source] = value if isinstance(value, int) and not isinstance(value, bool) else None

    async def _existing_link_targets(
        rule_id: str,
    ) -> tuple[set[tuple[str, str]], list[tuple[str, int]], str | None]:
        """The links already written from *rule_id* (#3457): (pairs, stored confidences, error).

        *pairs* are the (relationship type, target id) pairs; both the internal
        id and the standard id of each target are listed, so a source named
        either way is recognised. The stored confidences are (relationship id,
        confidence) of each link that carries one, so an over-trusted link can
        be lowered to its rule's confidence (#3520).
        """
        query = (
            "query RuleLinks($fromId: [String], $types: [String], $first: Int) {"
            "  stixCoreRelationships(fromId: $fromId, relationship_type: $types, first: $first) {"
            "    edges { node { id confidence relationship_type to { ... on BasicObject { id }"
            "      ... on StixObject { standard_id } } } }"
            "  }"
            "}"
        )
        variables = {"fromId": [rule_id], "types": list(_RULE_LINK_TYPES), "first": 500}
        async with _client(headers, timeout=30) as client:
            data, err = await _graphql(client, base_url, headers, query, variables)
        if err:
            return set(), [], err
        pairs: set[tuple[str, str]] = set()
        stored: list[tuple[str, int]] = []
        for node in _edges(data, "stixCoreRelationships"):
            target = node.get("to") or {}
            for key in ("id", "standard_id"):
                if target.get(key):
                    pairs.add((str(node.get("relationship_type")), str(target[key])))
            # Only the links this tool writes are reconciled: a related-to edge
            # is read for deduplication alone and is never lowered (#3520).
            value = node.get("confidence")
            if (
                node.get("relationship_type") in _RULE_RECONCILED_LINK_TYPES
                and node.get("id")
                and isinstance(value, int)
                and not isinstance(value, bool)
            ):
                stored.append((str(node["id"]), value))
        return pairs, stored, None

    async def _rules_derived_from(sources: list[str]) -> tuple[dict[str, dict[str, Any]], str | None]:
        """The Indicators holding a derived-from (or legacy related-to) link TO *sources* (#5968).

        Keyed by the rule's internal id: ``{id, name, pattern_type, sources}``,
        *sources* being the requested ids the rule derives from. A rule is the
        ``fromId`` of the link, a source its ``toId``; the sources themselves
        are never answered as their own rule.
        """
        query = (
            "query RulesDerivedFrom($toId: [String], $types: [String], $fromTypes: [String], $first: Int) {"
            "  stixCoreRelationships(toId: $toId, relationship_type: $types, fromTypes: $fromTypes, first: $first) {"
            "    edges { node { relationship_type"
            "      from { ... on BasicObject { id entity_type } ... on StixObject { standard_id }"
            "        ... on Indicator { name pattern_type } }"
            "      to { ... on BasicObject { id } ... on StixObject { standard_id } } } }"
            "  }"
            "}"
        )
        wanted = list(dict.fromkeys(sources))
        variables = {
            "toId": wanted,
            "types": [_RULE_SOURCE_LINK, "related-to"],
            "fromTypes": ["Indicator"],
            "first": 500,
        }
        async with _client(headers, timeout=30) as client:
            data, err = await _graphql(client, base_url, headers, query, variables)
        if err:
            return {}, err
        source_keys = {s.lower(): s for s in wanted}
        rules: dict[str, dict[str, Any]] = {}
        for node in _edges(data, "stixCoreRelationships"):
            origin = node.get("from") or {}
            target = node.get("to") or {}
            rule_id = str(origin.get("id") or "")
            if not rule_id or {rule_id.lower(), str(origin.get("standard_id") or "").lower()} & source_keys.keys():
                continue
            if origin.get("entity_type") not in (None, "Indicator"):
                continue
            keys = (str(target.get("id") or "").lower(), str(target.get("standard_id") or "").lower())
            matched = [source_keys[k] for k in keys if k in source_keys]
            rule = rules.setdefault(
                rule_id,
                {
                    "id": rule_id,
                    "standard_id": str(origin.get("standard_id") or ""),
                    "name": str(origin.get("name") or ""),
                    "pattern_type": str(origin.get("pattern_type") or ""),
                    "sources": set(),
                },
            )
            rule["sources"].update(matched)
        return rules, None

    async def _container_object_ids(container_id: str) -> tuple[set[str] | None, str | None]:
        """The internal and standard ids of the Indicators *container_id* holds (#5968)."""
        query = (
            "query ContainerIndicators($id: String!, $first: Int) {"
            '  container(id: $id) { id objects(first: $first, types: ["Indicator"]) {'
            "    edges { node { ... on BasicObject { id } ... on StixObject { standard_id } } } } }"
            "}"
        )
        async with _client(headers, timeout=30) as client:
            data, err = await _graphql(client, base_url, headers, query, {"id": container_id, "first": 5000})
        if err:
            return None, err
        container = (data or {}).get("container") or {}
        if not container:
            return None, f"container '{container_id}' not found"
        ids: set[str] = set()
        for node in _edges(container, "objects"):
            for key in ("id", "standard_id"):
                if node.get(key):
                    ids.add(str(node[key]).lower())
        return ids, None

    async def _lower_link_confidence(
        index: int, stored: list[tuple[str, int]], confidence: int, lines: list[str]
    ) -> tuple[int, int]:
        """Lower each existing link stored above *confidence* to it; (lowered, failed) (#3520).

        A link is never raised: one stored at or below the rule's confidence
        is left as it is.
        """
        query = """
        mutation LowerLinkConfidence($id: ID!, $input: [EditInput]!) {
            stixCoreRelationshipEdit(id: $id) { fieldPatch(input: $input) { id } }
        }
        """
        lowered = failed = 0
        for relationship_id, value in stored:
            if value <= confidence:
                continue
            variables = {"id": relationship_id, "input": [{"key": "confidence", "value": [str(confidence)]}]}
            async with _client(headers, timeout=30) as client:
                data, err = await _graphql(client, base_url, headers, query, variables)
            patched = None if err else ((data or {}).get("stixCoreRelationshipEdit") or {}).get("fieldPatch")
            if not patched:
                failed += 1
                reason = (err or "no relationship answered").splitlines()[0][:200]
                lines.append(f"[{index}] link {relationship_id} confidence {value} not lowered: {reason}")
                continue
            lowered += 1
        return lowered, failed

    async def _link_rule(
        index: int,
        rule_id: str,
        links: list[tuple[str, str]],
        markings: list[str],
        existing: set[tuple[str, str]],
        lines: list[str],
        relationship_ids: list[str],
        confidence: int | None = None,
    ) -> tuple[int, int]:
        """Write each (type, target) of *links* from *rule_id* not in *existing*; (created, failed).

        Created in the same draft context and with the same markings as the
        rule; a failed link is reported on its own line and never fails the
        rule itself (#3457). *confidence* is the rule's (#3520): a link with
        none would take OpenCTI's default, the writing account's maximum.
        """
        query = """
        mutation LinkRule($input: StixCoreRelationshipAddInput!) {
            stixCoreRelationshipAdd(input: $input) { id }
        }
        """
        created = failed = 0
        for relationship_type, target in links:
            if target == rule_id or (relationship_type, target) in existing:
                continue
            if relationship_type == _RULE_SOURCE_LINK and ("related-to", target) in existing:
                continue
            input_data: dict[str, Any] = {"fromId": rule_id, "toId": target, "relationship_type": relationship_type}
            if markings:
                input_data["objectMarking"] = markings
            if confidence is not None:
                input_data["confidence"] = confidence
            async with _client(headers, timeout=30) as client:
                data, err = await _graphql(client, base_url, headers, query, {"input": input_data})
            relationship_id = None if err else ((data or {}).get("stixCoreRelationshipAdd") or {}).get("id")
            if not relationship_id:
                failed += 1
                reason = (err or "no relationship id answered").splitlines()[0][:200]
                lines.append(f"[{index}] link {relationship_type} {target} failed: {reason}")
                continue
            created += 1
            existing.add((relationship_type, target))
            relationship_ids.append(str(relationship_id))
        return created, failed

    async def create_opencti_indicators_from_collected(
        items: Any = None,
        pattern_type: str = "",
        confidence: int | None = None,
        x_opencti_score: int | None = None,
        x_opencti_detection: bool | None = None,
        x_opencti_main_observable_type: str = "",
        mode: str = "create",
        match_field: str = "source_indicator_ids",
        field_map: dict[str, str] | None = None,
        object_marking: list[str] | None = None,
        container_id: str = "",
        output_key: str = "",
        indicates_ids: list[str] | None = None,
        link_sources: bool = True,
    ) -> str:
        """Write one indicator per collected item, verbatim, with no model copy step.

        ``items`` is the collected list itself (the platform fills it from
        the collected list ``output_key`` names, e.g. ``$collected.rules``: the model never types an item's text).
        ``mode="create"`` creates one indicator per item; ``mode="update"``
        patches the existing indicator(s) the item names in ``match_field``.

        Update targets (#5968): matched by ``source_indicator_ids`` (the
        default), the targets are the Indicators ``derived-from`` (or legacy
        ``related-to``) those sources, narrowed to ``container_id`` when given,
        never the sources; none fails the item with nothing written; several
        keep the one deriving from every source, then the one of the item's
        ``pattern_type``, else the item fails listing them. Each item is
        validated before its first write (a non-STIX pattern on a ``stix``
        indicator is refused); a failed field write stops the item, its line
        names the fields written before it, and no marking or link is added.
        Each line names the matched entity (id, name, pattern type).
        ``field_map`` maps an indicator field (name, description, pattern,
        pattern_type, confidence) to the item key holding it. Without a
        mapping, an item with no ``name`` / ``pattern`` is read from the
        Detection Rule Converter's ``rule_name`` / ``converted_rule`` and its
        line says so (#5970); in create mode an item with no name, pattern or
        pattern type fails naming the key, so a rule is never named after its
        pattern. Markings come from
        ``object_marking``, else from ``container_id``'s markings.

        Confidence (#3366): an item's own value wins over ``confidence``; in
        create mode, with neither, the indicator takes the minimum confidence
        of the item's ``source_indicator_ids``, so a derived rule is never
        stored more trusted than its sources (OpenCTI would otherwise default
        it to the writing account's maximum). Update mode patches confidence
        only when one is given.

        Main observable type (#3456): an item's own value (``field_map`` key
        ``x_opencti_main_observable_type``, item key ``main_observable_type``)
        wins over ``x_opencti_main_observable_type``. On a non-STIX list where
        some items carry their own type, the call-level value is never stamped
        on the items that carry none (a behavioural rule is left untyped, never
        typed as its neighbour). Update mode patches the field when one applies.

        Provenance (#3457): with ``link_sources`` (default), each written
        indicator gets a ``derived-from`` relationship to every id of its item's
        ``source_indicator_ids`` and an ``indicates`` relationship to every id
        of ``indicates_ids`` (the package's malware, attack patterns, intrusion
        set) plus every id of its item's own ``indicates_ids`` (#4748: the
        deduplicated union, ``field_map`` key ``indicates_ids``), with the
        indicator's markings. Update mode adds only the missing ones, so a
        second call creates none. Each item reports its link counts and, when
        it carries its own ``indicates_ids``, how many targets came from the
        call and from the item; with ``link_sources`` false, the item's
        ``indicates_ids`` left unlinked are named, never dropped silently.
        The links take the rule's confidence (#3520): in create mode the one
        the indicator was written with; in update mode the given one, else the
        target indicator's stored confidence, and an existing link stored above
        it is lowered to it (never raised).

        Marking floor (#3816): a rule is never marked lower than what it
        derives from or indicates. Per marking type (TLP, PAP, statement), the
        strictest marking of the item's ``source_indicator_ids``, of
        ``indicates_ids`` (call level and the item's own) and, in update mode,
        of the sources the rule is already linked to, is added when the given markings hold none as
        strict (``x_opencti_order``); a marking is never lowered and the item's
        line names each raise. With ``container_id``, a rule ending stricter
        than its container is reported on a warning line.
        """
        del output_key  # consumed by the platform to fill ``items``
        records = collected_records(items)
        if records is None:
            return (
                "Error: 'items' must be the collected list: pass output_key (e.g. 'rules') "
                "so the platform reads the collected list output_key names (e.g. $collected.rules), never a typed list."
            )
        if not records:
            return "Error: the collected list holds no item."
        if mode not in ("create", "update"):
            return "Error: mode is 'create' or 'update'."
        call_confidence, problem = confidence_value(confidence)
        if problem:
            return f"Error: {problem}. Nothing was written."
        fmap = {
            "name": "name",
            "description": "description",
            "pattern": "pattern",
            "pattern_type": "pattern_type",
            "confidence": "confidence",
            "x_opencti_main_observable_type": "main_observable_type",
            "indicates_ids": "indicates_ids",
        }
        fmap.update({k: v for k, v in (field_map or {}).items() if isinstance(k, str) and isinstance(v, str)})
        # The Detection Rule Converter's own keys (#5970): read when the mapped key is the default and absent.
        aliases = {f: a for f, a in _CONVERTER_ALIASES.items() if fmap[f] == f}
        obs_key = fmap["x_opencti_main_observable_type"]
        call_obs_type = x_opencti_main_observable_type.strip()
        list_types_items = any(text_field(item, obs_key) for item in records)
        # Resolved once (#3480): every item then writes the same internal ids.
        markings, marking_names, err = await _resolve_object_marking(object_marking)
        if err:
            return err
        base_nodes = [_resolved_markings[m.lower()] for m in markings if m.lower() in _resolved_markings]
        container_nodes: list[dict[str, Any]] = []
        if container_id:
            container_nodes, err = await _container_markings(container_id)
            if err:
                return err
            if not markings:
                base_nodes = list(container_nodes)
                markings = [str(n["id"]) for n in container_nodes]
                marking_names = [marking_label(n) for n in container_nodes]
        lines = [f"{mode} over {len(records)} collected item(s); markings: {', '.join(marking_names) or 'none'}"]
        indicated_ids = match_targets(indicates_ids)
        object_markings: dict[str, list[dict[str, Any]] | None] = {}
        unread_reasons: dict[str, str] = {}

        async def item_markings(index: int, sources: list[str], indicated: list[str]) -> tuple[list[str], str]:
            """The markings an item's rule is written with, and the receipt note (#3816).

            The rule takes, per marking type, at least the strictest marking of
            the objects it derives from or indicates: a call-level marking lower
            than a source's is raised, never lowered. With ``container_id``, a
            rule ending stricter than its container is reported.
            """
            cited = list(dict.fromkeys([*sources, *indicated]))
            await _object_markings(cited, object_markings, reasons=unread_reasons)
            read = {s: object_markings[s] or [] for s in cited if object_markings.get(s) is not None}
            raises = marking_floor(base_nodes, read)
            ids = list(markings)
            nodes = list(base_nodes)
            notes: list[str] = []
            for node, source in raises:
                _resolved_markings[str(node["id"]).lower()] = node
                if str(node["id"]) not in ids:
                    ids.append(str(node["id"]))
                    nodes.append(node)
                notes.append(f"marking raised to {marking_label(node)} (source {source})")
            if unread := [s for s in cited if object_markings.get(s) is None]:
                notes.append(
                    f"markings of {len(unread)} source(s) not read: {_unread_by_reason(unread, unread_reasons)}"
                )
            if container_id:
                for node, held in stricter_than(nodes, container_nodes):
                    lines.append(
                        f"[{index}] warning: {marking_label(node)} is stricter than container {container_id} "
                        f"({marking_label(held) if held else 'no marking of that type'})"
                    )
            return ids, "".join(f"; {n}" for n in notes)

        counts = {"created": 0, "updated": 0, "unchanged": 0, "failed": 0}
        link_counts = {"created": 0, "failed": 0}
        relationship_ids: list[str] = []
        source_confidence: dict[str, int | None] = {}

        def item_indicated(item: dict[str, Any]) -> tuple[list[str], str]:
            """The entities an item's rule indicates and the receipt note (#4748).

            The call-level ``indicates_ids`` plus the item's own, deduplicated;
            the note says how many came from each, or that the item's own were
            left unlinked with ``link_sources`` false.
            """
            own = match_targets(item.get(fmap["indicates_ids"]))
            union = list(dict.fromkeys([*indicated_ids, *own]))
            if not own:
                return union, ""
            if not link_sources:
                return union, f"; item indicates_ids not linked (link_sources false): {len(dict.fromkeys(own))}"
            return union, f"; indicates: {len(indicated_ids)} call + {len(union) - len(indicated_ids)} item"

        async def link_note(
            index: int,
            rule_id: str,
            sources: list[str],
            indicated_targets: list[str],
            read_existing: bool,
            confidence: int | None,
            rule_markings: list[str],
        ) -> str:
            """Link *rule_id* to *sources* and the indicated entities; the answer's link note.

            *confidence* is the rule's; in update mode (*read_existing*) with
            none given, the rule's stored confidence is read (#3520).
            """
            if not link_sources:
                return ""
            links = [(_RULE_SOURCE_LINK, s) for s in dict.fromkeys(sources)] + [
                ("indicates", t) for t in indicated_targets
            ]
            if not links:
                return "; links: none (no source_indicator_ids, no indicates_ids)"
            if confidence is None and read_existing:
                await _source_confidences([rule_id], source_confidence)
                confidence = source_confidence.get(rule_id)
            level = "unset, OpenCTI default" if confidence is None else str(confidence)
            existing: set[tuple[str, str]] = set()
            stored: list[tuple[str, int]] = []
            if read_existing:
                existing, stored, err = await _existing_link_targets(rule_id)
                if err:
                    link_counts["failed"] += 1
                    lines.append(f"[{index}] links of {rule_id} not read, none written: {err.splitlines()[0][:200]}")
                    return "; links: not read"
            known = sum(
                1
                for kind, target in dict.fromkeys(links)
                if (kind, target) in existing or (kind == _RULE_SOURCE_LINK and ("related-to", target) in existing)
            )
            made, failed = await _link_rule(
                index, rule_id, links, rule_markings, existing, lines, relationship_ids, confidence
            )
            lowered = 0
            if stored and confidence is not None:
                lowered, not_lowered = await _lower_link_confidence(index, stored, confidence, lines)
                failed += not_lowered
            link_counts["created"] += made
            link_counts["failed"] += failed
            kept = f", {known} already present" if read_existing else ""
            if lowered:
                kept += f", {lowered} lowered to the rule's confidence"
            return f"; links: {made} created / {failed} failed{kept} (confidence {level})"

        container_indicators: dict[str, set[str] | None] = {}

        async def derived_rule_targets(source_ids: list[str], wanted_type: str) -> tuple[list[dict[str, Any]], str]:
            """The rule an update item names by its sources (#5968), or why none is patched.

            The Indicators derived from *source_ids* (narrowed to ``container_id``
            when given); several: the one of *wanted_type*, else none with the
            candidates listed.
            """
            named = ", ".join(source_ids)
            found, err = await _rules_derived_from(source_ids)
            if err:
                return [], f"rules derived from {named} not read: {err.splitlines()[0][:200]}"
            candidates = sorted(found.values(), key=lambda r: r["id"])
            # The item's converted rule derives from every one of its sources: prefer those.
            covering = [r for r in candidates if set(source_ids) <= r["sources"]]
            candidates = covering or candidates
            if container_id and candidates:
                if "ids" not in container_indicators:
                    held, cerr = await _container_object_ids(container_id)
                    if cerr:
                        return [], f"objects of container {container_id} not read: {cerr.splitlines()[0][:200]}"
                    container_indicators["ids"] = held
                held = container_indicators["ids"] or set()
                candidates = [r for r in candidates if {r["id"].lower(), r["standard_id"].lower()} & held]
            if not candidates:
                scope = f" in container {container_id}" if container_id else ""
                return [], f"no rule derived from {named}{scope}"
            if len(candidates) > 1:
                typed = [r for r in candidates if wanted_type and r["pattern_type"].lower() == wanted_type.lower()]
                if len(typed) != 1:
                    listed = "; ".join(f"{r['id']} ({rule_label(r)})" for r in candidates)
                    return [], f"several rules derived from {named}, none chosen by pattern_type: {listed}"
                candidates = typed
            return candidates, ""

        async def named_targets(ids: list[str]) -> tuple[list[dict[str, Any]], str]:
            """The Indicators an update item names by id (#5968), read before any write.

            A target read as another entity type is refused; one the read does not
            answer keeps an unknown pattern type (the write itself then reports it).
            """
            selection = "id standard_id x_opencti_stix_ids entity_type ... on Indicator { name pattern_type }"
            nodes, err = await _read_by_ids("RuleTargets", "stixCoreObjects", selection, ids)
            rules: list[dict[str, Any]] = []
            for ident in dict.fromkeys(ids):
                node = {} if err else (nodes.get(ident) or {})
                if node.get("entity_type") not in (None, "Indicator"):
                    return [], f"target {ident} is a {node.get('entity_type')}, not an Indicator"
                rules.append(
                    {
                        "id": ident,
                        "standard_id": str(node.get("standard_id") or ""),
                        "name": str(node.get("name") or ""),
                        "pattern_type": str(node.get("pattern_type") or ""),
                        "sources": set(),
                    }
                )
            return rules, ""

        for index, item in enumerate(records):
            item_confidence, problem = confidence_value(item.get(fmap["confidence"]))
            if problem:
                counts["failed"] += 1
                lines.append(f"[{index}] failed: {problem}")
                continue
            item_confidence = call_confidence if item_confidence is None else item_confidence
            confidence_note = "" if item_confidence is None else f"confidence {item_confidence}"
            name = text_field(item, fmap["name"])
            description = text_field(item, fmap["description"])
            pattern = text_field(item, fmap["pattern"])
            alias_notes: list[str] = []
            if not name and (alias := aliases.get("name")) and (name := text_field(item, alias)):
                alias_notes.append(f"name read from '{alias}'")
            if not pattern and (alias := aliases.get("pattern")) and (pattern := text_field(item, alias)):
                alias_notes.append(f"pattern read from '{alias}'")
            alias_note = "".join(f"; {n}" for n in alias_notes)
            ptype = pattern_type or text_field(item, fmap["pattern_type"])
            digest = pattern_digest(pattern)
            obs_type, obs_note = main_observable_type_of(
                text_field(item, obs_key), call_obs_type, ptype, list_types_items
            )
            # An item that carries the key with an empty value asks for no type: the
            # call-level value is not stamped on it, and update mode clears a stored one.
            obs_cleared = obs_key in item and isinstance(item[obs_key], str) and not item[obs_key].strip()
            if obs_cleared:
                obs_type, obs_note = "", "main observable type cleared (item)"
            indicated, indicates_note = item_indicated(item)
            if mode == "create":
                missing = [
                    key
                    for key, value in ((fmap["name"], name), (fmap["pattern"], pattern), (fmap["pattern_type"], ptype))
                    if not value
                ]
                if missing:
                    # A rule is never named after its pattern (#5970): nothing is written for it.
                    counts["failed"] += 1
                    keys = ", ".join(sorted(str(k) for k in item)) or "none"
                    lines.append(
                        f"[{index}] failed: no {' / '.join(repr(k) for k in missing)} on the item (keys: {keys}); "
                        "pass field_map to name the item keys"
                    )
                    continue
                if item_confidence is None:
                    sources = match_targets(item.get("source_indicator_ids"))
                    await _source_confidences(sources, source_confidence)
                    read = [
                        source_confidence[s] for s in dict.fromkeys(sources) if source_confidence.get(s) is not None
                    ]
                    if read:
                        item_confidence = min(v for v in read if v is not None)
                        confidence_note = f"confidence {item_confidence} (inherited, min of {len(read)} sources)"
                    else:
                        confidence_note = "confidence unset (OpenCTI default)"
                rule_markings, marking_note = await item_markings(
                    index, match_targets(item.get("source_indicator_ids")), indicated
                )
                answer = await create_opencti_indicator(
                    name=name,
                    pattern=pattern,
                    pattern_type=ptype,
                    description=description,
                    confidence=item_confidence,
                    x_opencti_score=x_opencti_score,
                    x_opencti_detection=x_opencti_detection,
                    x_opencti_main_observable_type=obs_type,
                    object_marking=rule_markings or None,
                )
                created_id = indicator_id_of(answer)
                if created_id is None:
                    counts["failed"] += 1
                    lines.append(f"[{index}] failed: {answer.splitlines()[0][:200] if answer else 'no answer'}")
                    continue
                counts["created"] += 1
                note = await link_note(
                    index,
                    created_id,
                    match_targets(item.get("source_indicator_ids")),
                    indicated,
                    False,
                    item_confidence,
                    rule_markings,
                )
                lines.append(
                    f"[{index}] created {created_id}; {confidence_note}; {obs_note}; "
                    f"pattern sha256 {digest}{alias_note}{marking_note}{note}{indicates_note}"
                )
                continue
            requested = match_targets(item.get(match_field))
            if not requested:
                counts["failed"] += 1
                lines.append(f"[{index}] failed: the item carries no '{match_field}'")
                continue
            # Validate first, write after (#5968): every target is resolved and checked
            # before the first write. Matched by its sources, the target is the rule
            # derived from them, never a source itself.
            if match_field == "source_indicator_ids":
                sources = requested
                rules, problem = await derived_rule_targets(requested, ptype)
            else:
                sources = match_targets(item.get("source_indicator_ids"))
                rules, problem = await named_targets(requested)
            problem = problem or stix_pattern_problem(rules, pattern, ptype)
            if problem:
                counts["failed"] += 1
                lines.append(f"[{index}] failed: {problem}; nothing written")
                continue
            for rule in rules:
                target = rule["id"]
                entity = rule_label(rule)
                outcomes: list[str] = []
                # The rule's floor also counts the sources it is already linked to (#3816).
                linked, _stored, links_err = await _existing_link_targets(target)
                derived = [] if links_err else [t for kind, t in linked if kind in (_RULE_SOURCE_LINK, "related-to")]
                rule_markings, marking_note = await item_markings(index, [*sources, *sorted(derived)], indicated)
                patches = [("name", name), ("description", description), ("pattern", pattern)]
                if item_confidence is not None:
                    patches.append(("confidence", str(item_confidence)))
                if obs_type or obs_cleared:
                    patches.append(("x_opencti_main_observable_type", obs_type))
                written: list[str] = []
                failure = ""
                for field, value in patches:
                    if not value and not (field == "x_opencti_main_observable_type" and obs_cleared):
                        continue
                    answer = await update_opencti_field(entity_id=target, key=field, value=value)
                    if answer.startswith("No change"):
                        outcomes.append("unchanged")
                    elif answer.startswith("Updated"):
                        outcomes.append("updated")
                        written.append(field)
                    else:
                        failure = f"{field} failed: {answer.splitlines()[0][:200]}"
                        break
                if failure:
                    # The rest of the item is not written: no further field, no marking, no link.
                    counts["failed"] += 1
                    lines.append(
                        f"[{index}] {target} ({entity}) {failure}; fields written before it: "
                        f"{', '.join(written) or 'none'}; markings and links not written"
                    )
                    continue
                for marking in rule_markings:
                    answer = await add_opencti_marking(entity_id=target, marking_definition_id=marking)
                    if not answer.startswith("Marking definition "):
                        outcomes.append("failed")
                        lines.append(
                            f"[{index}] {target} ({entity}) marking {marking} failed: {answer.splitlines()[0][:200]}"
                        )
                if "failed" in outcomes:
                    counts["failed"] += 1
                    continue
                state = "updated" if "updated" in outcomes else "unchanged"
                counts[state] += 1
                if item_confidence is not None:
                    source_confidence[target] = item_confidence
                note = f"; {confidence_note}" if confidence_note else ""
                if obs_type or obs_cleared:
                    note += f"; {obs_note}"
                links = await link_note(index, target, sources, indicated, True, item_confidence, rule_markings)
                lines.append(
                    f"[{index}] {state} {target} ({entity}){note}; pattern sha256 {digest}{marking_note}{links}"
                    f"{indicates_note}"
                )
        summary = ", ".join(f"{k} {v}" for k, v in counts.items())
        if link_sources:
            summary += f"; relationships created {link_counts['created']}, failed {link_counts['failed']}"
        lines.insert(1, summary)
        if relationship_ids:
            lines.append("relationship ids (add them to the container): " + ", ".join(relationship_ids))
        return "\n".join(lines)

    # ── 20. Create container ─────────────────────────────────────────

    async def create_opencti_container(
        container_type: str,
        name: str,
        description: str = "",
        content: str = "",
        published: str = "",
        context: str = "",
        report_types: list[str] | None = None,
        severity: str = "",
        priority: str = "",
        confidence: int | None = None,
        object_ids: list[str] | None = None,
        created_by: str = "",
        object_marking: list[str] | None = None,
        object_label: list[str] | None = None,
        external_references: list[str] | None = None,
        case_types: list[str] | None = None,
        attributes: dict[str, Any] | None = None,
    ) -> str | ToolResult:
        """Create a container (Report, Case-Incident, etc.) in OpenCTI.

        The created container also comes back structured (id, standard_id,
        entity_type, name), so a flow's next step can reference it.
        """
        mutation_info = _CONTAINER_MUTATIONS.get(container_type)
        if not mutation_info:
            supported = ", ".join(sorted(_CONTAINER_MUTATIONS.keys()))
            return f"Unsupported container type: '{container_type}'. Supported: {supported}"
        mutation_name, input_type = mutation_info

        # Validate required fields per type
        if container_type == "Report" and not published:
            return "Error: 'published' date is required for Report (ISO 8601 format, e.g. '2025-06-15T00:00:00Z')."
        if container_type == "Grouping" and not context:
            return "Error: 'context' is required for Grouping."

        container_fragments: dict[str, str] = {
            "Report": "name description published report_types",
            "Case-Incident": "name description severity priority response_types",
            "Case-Rfi": "name description severity priority information_types",
            "Case-Rft": "name description severity priority takedown_types",
            "Grouping": "name description context",
        }
        fields = container_fragments.get(container_type, "name description")
        query = (
            f"mutation CreateContainer($input: {input_type}!) {{"
            f"  {mutation_name}(input: $input) {{"
            f"    id entity_type standard_id {fields}"
            f"  }}"
            f"}}"
        )
        input_data: dict[str, Any] = {"name": name}
        if description:
            input_data["description"] = description
        if content:
            input_data["content"] = content
        if confidence is not None:
            input_data["confidence"] = confidence
        if object_ids:
            input_data["objects"] = object_ids
        # Type-specific fields
        if container_type == "Report":
            input_data["published"] = published
            if report_types:
                input_data["report_types"] = report_types
        if container_type == "Grouping":
            input_data["context"] = context
        if container_type.startswith("Case-"):
            if severity:
                input_data["severity"] = severity
            if priority:
                input_data["priority"] = priority
            if case_types:
                input_data[_CASE_TYPES_FIELDS[container_type]] = case_types
        marking_ids, marking_names, err = await _resolve_object_marking(object_marking)
        if err:
            return err
        _apply_stix_metadata(
            input_data,
            created_by=created_by,
            object_marking=marking_ids,
            object_label=object_label,
            external_references=external_references,
        )
        if refused := await _prepare_create_input(container_type, input_data, attributes):
            return refused
        marking_ids, marking_names, floor_note = await _floor_to_sources(
            marking_ids, marking_names, list(object_ids or [])
        )
        if marking_ids:
            input_data["objectMarking"] = marking_ids
        async with _client(headers, timeout=30) as client:
            data, err = await _graphql(
                client,
                base_url,
                headers,
                query,
                {"input": input_data},
            )
        if err:
            return err
        result = data.get(mutation_name, {})
        lines = [
            f"Container created: [{result.get('entity_type', container_type)}] {result.get('name', name)}",
            f"  ID: {result.get('id', 'unknown')}",
            f"  STIX ID: {result.get('standard_id', 'N/A')}",
        ]
        if result.get("description"):
            lines.append(
                "  Description: "
                + clip_text(
                    result["description"],
                    LISTING_CONTAINER_ITEM_TEXT_LIMIT,
                    _entity_read_call(result),
                )
            )
        if result.get("published"):
            lines.append(f"  Published: {result['published']}")
        if result.get("context"):
            lines.append(f"  Context: {result['context']}")
        if result.get("severity"):
            lines.append(f"  Severity: {result['severity']}")
        if result.get("priority"):
            lines.append(f"  Priority: {result['priority']}")
        stored_types = result.get(_CASE_TYPES_FIELDS.get(container_type, ""))
        if stored_types:
            lines.append(f"  Types: {', '.join(stored_types)}")
        if object_ids:
            lines.append(f"  Initial objects: {len(object_ids)}")
        if marking_names:
            lines.append(f"  Markings: {', '.join(marking_names)}")
        if floor_note:
            lines.append(f"  {floor_note.strip()}")
        created = {
            "id": result.get("id"),
            "standard_id": result.get("standard_id"),
            "entity_type": result.get("entity_type", container_type),
            "name": result.get("name", name),
        }
        return ToolResult(tool_call_id="", content="\n".join(lines), structured=created)

    # ── 21. Create STIX domain object ────────────────────────────────

    x_opencti_aliases_types = {
        t: "x_opencti_aliases" for t in ("Individual", "Organization", "Sector", "Course-Of-Action")
    }

    async def create_opencti_entity(
        type: str,
        name: str,
        description: str = "",
        aliases: list[str] | None = None,
        confidence: int | None = None,
        first_seen: str = "",
        last_seen: str = "",
        severity: str = "",
        objective: str = "",
        malware_types: list[str] | None = None,
        is_family: bool | None = None,
        threat_actor_types: list[str] | None = None,
        tool_types: list[str] | None = None,
        infrastructure_types: list[str] | None = None,
        created_by: str = "",
        object_marking: list[str] | None = None,
        object_label: list[str] | None = None,
        external_references: list[str] | None = None,
        attributes: dict[str, Any] | None = None,
        source_ids: list[str] | None = None,
    ) -> str:
        """Create a generic STIX domain object in OpenCTI.

        ``source_ids`` names the objects its text cites: the markings are raised
        to the strictest of theirs per type, never lowered (#3883).
        """
        mutation_info = _SDO_MUTATIONS.get(type)
        if not mutation_info:
            supported = ", ".join(sorted(_SDO_MUTATIONS.keys()))
            return f"Unsupported entity type: '{type}'. Supported: {supported}"
        mutation_name, input_type = mutation_info

        # Extra fields returned only for specific types
        extra_fields: dict[str, str] = {
            "Incident": " severity",
            "Malware": " is_family",
        }
        extra = extra_fields.get(type, "")
        query = (
            f"mutation CreateSDO($input: {input_type}!) {{"
            f"  {mutation_name}(input: $input) {{"
            f"    id entity_type standard_id name description{extra}"
            f"  }}"
            f"}}"
        )
        input_data: dict[str, Any] = {"name": name}
        if description:
            input_data["description"] = description
        if confidence is not None:
            input_data["confidence"] = confidence
        if aliases:
            # Identities and courses of action keep their aliases in x_opencti_aliases
            # (OpenCTI's AddInput has no 'aliases' for them, the GraphQL call fails).
            input_data[x_opencti_aliases_types.get(type, "aliases")] = aliases
        # Time-range fields (for types that support them)
        if first_seen:
            input_data["first_seen"] = first_seen
        if last_seen:
            input_data["last_seen"] = last_seen
        if severity:
            input_data["severity"] = severity
        if objective:
            input_data["objective"] = objective
        # Type-specific list fields
        if malware_types and type == "Malware":
            input_data["malware_types"] = malware_types
        if is_family is not None and type == "Malware":
            input_data["is_family"] = is_family
        if threat_actor_types and type.startswith("Threat-Actor"):
            input_data["threat_actor_types"] = threat_actor_types
        if tool_types and type == "Tool":
            input_data["tool_types"] = tool_types
        if infrastructure_types and type == "Infrastructure":
            input_data["infrastructure_types"] = infrastructure_types
        marking_ids, marking_names, err = await _resolve_object_marking(object_marking)
        if err:
            return err
        _apply_stix_metadata(
            input_data,
            created_by=created_by,
            object_marking=marking_ids,
            object_label=object_label,
            external_references=external_references,
        )
        if refused := await _prepare_create_input(type, input_data, attributes):
            return refused
        marking_ids, marking_names, floor_note = await _floor_to_sources(
            marking_ids, marking_names, list(source_ids or [])
        )
        if marking_ids:
            input_data["objectMarking"] = marking_ids
        async with _client(headers, timeout=30) as client:
            data, err = await _graphql(
                client,
                base_url,
                headers,
                query,
                {"input": input_data},
            )
        if err:
            return err
        result = data.get(mutation_name, {})
        lines = [
            f"Entity created: [{result.get('entity_type', type)}] {result.get('name', name)}",
            f"  ID: {result.get('id', 'unknown')}",
            f"  STIX ID: {result.get('standard_id', 'N/A')}",
        ]
        if result.get("description"):
            d = clip_text(
                result["description"],
                LISTING_CONTAINER_ITEM_TEXT_LIMIT,
                _entity_read_call(result),
            )
            lines.append(f"  Description: {d}")
        if result.get("severity"):
            lines.append(f"  Severity: {result['severity']}")
        if result.get("is_family") is not None:
            lines.append(f"  Is family: {result['is_family']}")
        if marking_names:
            lines.append(f"  Markings: {', '.join(marking_names)}")
        if floor_note:
            lines.append(f"  {floor_note.strip()}")
        return "\n".join(lines)

    # ── 21c. Custom-field filter keys for the NLQ filter agent ───────

    async def get_opencti_nlq_context(query: str) -> str:
        """*query*, followed by the custom-field filter keys this OpenCTI defines.

        The OpenCTI NLQ agent's PREPARE step: its skills list OpenCTI's own
        filter keys, never an instance's custom fields, so a question about one
        found no key. The keys come with the tool result instead of the prompt.
        An OpenCTI without custom fields gets *query* back unchanged.
        """
        async with _client(headers, timeout=30) as client:
            data, err = await _graphql(
                client,
                base_url,
                headers,
                "query CustomFieldFilterKeys { customFieldDefinitions(first: 500) { edges { node {"
                "  name label field_type multiple entity_types select_options } } } }",
            )
        nodes = [] if err else _edges(data, "customFieldDefinitions")
        if not nodes:
            return query
        lines = [
            query,
            "",
            "Custom-field filter keys of this OpenCTI (a filter key like any other; filter on the field's own values):",
        ]
        for n in nodes:
            parts = [str(n.get("field_type") or "string") + (", multiple" if n.get("multiple") else "")]
            if n.get("select_options"):
                parts.append("values: " + ", ".join(map(str, n["select_options"])))
            if n.get("entity_types"):
                parts.append("on " + ", ".join(map(str, n["entity_types"])))
            label = n.get("label")
            lines.append(f"- {n.get('name')}" + (f" ({label})" if label else "") + f": {'; '.join(parts)}")
        return "\n".join(lines)

    # ── 21b. Fields of a type on this instance (schemaAttributes) ────

    async def get_opencti_schema_attributes(
        entity_type: str,
        mandatory_only: bool = False,
    ) -> str | ToolResult:
        """List the fields of one entity type as this OpenCTI instance defines them.

        ``schemaAttributes(entityType)`` (OpenCTI 7.261124.0) answers each field
        with its description, whether this instance makes it mandatory, and its
        default values, custom fields included. An older OpenCTI has no
        ``entityType`` argument: its entity setting still names the mandatory
        fields and their default values, which is what a creation needs.
        """
        entity_type = (entity_type or "").strip()
        if not entity_type:
            return "Error: entity_type is required (e.g. Report, Malware, Case-Incident)."
        query = (
            "query SchemaAttributes($t: String!) {"
            "  schemaAttributes(entityType: $t) { type attributes {"
            "    name type label description mandatory multiple"
            "    defaultValues { id name } } } }"
        )
        async with _client(headers, timeout=30) as client:
            data, err = await _graphql(client, base_url, headers, query, {"t": entity_type})
            if _is_legacy_schema_attributes(err):
                return await _legacy_schema_attributes(client, entity_type, mandatory_only)
            if err:
                return err
            maps = data.get("schemaAttributes") or []
            if not maps:
                return f"Error: OpenCTI returned no fields for type '{entity_type}'."
            found = maps[0]
            canonical = str(found.get("type") or entity_type)
            # Playbook, live stream and trigger filters are STIX filters, with
            # their own custom-field key list: best effort, an OpenCTI without
            # it lists the fields alone.
            keys_data, keys_err = await _graphql(
                client,
                base_url,
                headers,
                "query CustomFieldStixFilterKeys($t: String) { customFieldStixFilterKeys(entityType: $t) }",
                {"t": canonical},
            )
        stix_filter_keys = [] if keys_err else [str(k) for k in keys_data.get("customFieldStixFilterKeys") or []]
        attributes = [_schema_attribute(a) for a in found.get("attributes") or []]
        return _schema_attributes_answer(
            canonical, attributes, mandatory_only=mandatory_only, stix_filter_keys=stix_filter_keys
        )

    # The fields and custom field definitions of a type, read once a minute
    # per run: a creation checks against them, and a run creates in bursts.
    _schema_cache: dict[tuple[str, str], tuple[float, Any]] = {}

    async def _cached(key: tuple[str, str], read: Callable[[], Awaitable[Any]]) -> Any:
        hit = _schema_cache.get(key)
        if hit is not None and time.monotonic() - hit[0] < _SCHEMA_CACHE_TTL_S:
            return hit[1]
        value = await read()
        if value[-1] is None:  # never keep an error
            _schema_cache[key] = (time.monotonic(), value)
        return value

    async def _fields_of_type(client: Any, entity_type: str) -> tuple[dict[str, dict[str, Any]], bool, str | None]:
        """``(fields by name, legacy, error)`` of *entity_type* on this OpenCTI.

        *legacy* is an OpenCTI before 7.261124.0: it answers ``schemaAttributes``
        for every type at once, with the schema's mandatory flags rather than
        this instance's and no default values, so the type is picked from that
        list and only its field names and types are used.
        """

        async def read() -> tuple[dict[str, dict[str, Any]], bool, str | None]:
            data, err = await _graphql(
                client,
                base_url,
                headers,
                "query SchemaAttributeTypes($t: String!) { schemaAttributes(entityType: $t) {"
                "  type attributes { name type label description mandatory multiple"
                "    defaultValues { id name } } } }",
                {"t": entity_type},
            )
            maps = data.get("schemaAttributes") or []
            legacy = _is_legacy_schema_attributes(err)
            if legacy:
                data, err = await _graphql(
                    client,
                    base_url,
                    headers,
                    "query SchemaAttributeTypesAll { schemaAttributes { type attributes { name type multiple } } }",
                )
                wanted = entity_type.lower()
                maps = [m for m in data.get("schemaAttributes") or [] if str(m.get("type") or "").lower() == wanted]
            if err:
                return {}, legacy, err
            if not maps:
                return {}, legacy, f"Error: OpenCTI has no type '{entity_type}'."
            fields = {str(a["name"]): a for a in maps[0].get("attributes") or [] if a.get("name")}
            return fields, legacy, None

        result: tuple[dict[str, dict[str, Any]], bool, str | None] = await _cached(
            ("fields", entity_type.lower()), read
        )
        return result

    async def _custom_field_definitions(client: Any, entity_type: str) -> tuple[dict[str, dict[str, Any]], str | None]:
        """The custom field definitions of *entity_type*, by name and alias, or an error."""

        async def read() -> tuple[dict[str, dict[str, Any]], str | None]:
            data, err = await _graphql(
                client,
                base_url,
                headers,
                "query CustomFieldsOfType($t: String!) { customFieldDefinitionsForEntityType(entityType: $t) {"
                "  edges { node { name label aliases field_type multiple min_value max_value"
                "    select_options } } } }",
                {"t": entity_type},
            )
            if err:
                return {}, err
            return _definition_by_name(_edges(data, "customFieldDefinitionsForEntityType")), None

        result: tuple[dict[str, dict[str, Any]], str | None] = await _cached(("custom", entity_type.lower()), read)
        return result

    async def _bypasses_mandatory(client: Any) -> bool:
        """Whether the acting user may create without mandatory fields (in the draft too)."""
        data, err = await _graphql(
            client, base_url, headers, "query MeCapabilityNames { me { capabilities { name } } }"
        )
        names = {str(c.get("name")) for c in ((data.get("me") or {}).get("capabilities") or [])}
        if headers.get(_DRAFT_HEADER):
            draft, draft_err = await _graphql(
                client, base_url, headers, "query MeDraftCapabilityNames { me { capabilitiesInDraft { name } } }"
            )
            if not draft_err:
                names |= {str(c.get("name")) for c in ((draft.get("me") or {}).get("capabilitiesInDraft") or [])}
        # Unknown capabilities send the creation: OpenCTI stays the judge.
        return bool(err) or bool(names & _MANDATORY_BYPASS_CAPABILITIES)

    #: Marking definitions this tool set resolved, keyed by each ref form
    #: (internal id, STIX ids, lower-case name): a bulk write resolves once.
    _resolved_markings: dict[str, dict[str, Any]] = {}

    async def _resolve_object_marking(
        object_marking: list[str] | None,
    ) -> tuple[list[str], list[str], str | None]:
        """Resolve a create tool's ``object_marking`` refs before the mutation (#3480).

        Each ref is an internal id, a STIX id or a definition name such as
        TLP:CLEAR (``markings.resolve_markings``). Returns the internal ids to
        write, the definition names to report, and the resolver's error naming
        every unresolved ref: OpenCTI drops a name in ``objectMarking`` with no
        error, so a ref is never passed through raw.
        """
        refs = [str(r).strip() for r in object_marking or [] if str(r).strip()]
        if not refs:
            return [], [], None
        unknown = [r for r in refs if r.lower() not in _resolved_markings]
        if unknown:
            async with _client(headers, timeout=30) as client:

                async def _marking_gql(
                    query: str, variables: dict[str, Any] | None = None
                ) -> tuple[dict[str, Any], str | None]:
                    return await _graphql(client, base_url, headers, query, variables)

                resolved, err = await resolve_markings(_marking_gql, unknown)
            if err:
                return [], [], err
            for ref in unknown:
                node = next((n for n in resolved if marking_matches(n, ref)), None)
                if node is not None:
                    _resolved_markings[ref.lower()] = node
                    _resolved_markings[str(node.get("id")).lower()] = node
        nodes = [_resolved_markings.get(r.lower()) for r in refs]
        if missing := [r for r, n in zip(refs, nodes, strict=True) if n is None]:
            return (
                [],
                [],
                (
                    "Error: no marking definition matches "
                    + ", ".join(repr(m) for m in missing)
                    + ". Nothing was written."
                ),
            )
        ids: list[str] = []
        names: list[str] = []
        for node in nodes:
            if node is not None and str(node.get("id")) not in ids:
                ids.append(str(node.get("id")))
                names.append(str(node.get("definition") or node.get("id")))
        return ids, names, None

    async def _floor_to_sources(
        marking_ids: list[str], marking_names: list[str], cited: list[str]
    ) -> tuple[list[str], list[str], str]:
        """Raise a create tool's markings to the strictest marking of the objects it cites (#3883).

        Per marking type, a marking of *cited* (the relationship's ends, a note's
        or container's objects, an indicator's ``based_on``) stricter than the
        given ones is added, never lowered, as ``create_opencti_indicators_from_collected``
        does (#3816). Returns the ids and names to write and the receipt text: one
        ``marking raised to <label> (source <id>)`` per raise and the sources whose
        markings could not be read.
        """
        cited = [str(c).strip() for c in cited if str(c or "").strip()]
        if not cited:
            return marking_ids, marking_names, ""
        known: dict[str, list[dict[str, Any]] | None] = {}
        reasons: dict[str, str] = {}
        await _object_markings(cited, known, reasons=reasons)
        current = [_resolved_markings[m.lower()] for m in marking_ids if m.lower() in _resolved_markings]
        read = {s: known[s] or [] for s in dict.fromkeys(cited) if known.get(s) is not None}
        ids, names = list(marking_ids), list(marking_names)
        notes: list[str] = []
        for node, source in marking_floor(current, read):
            _resolved_markings[str(node["id"]).lower()] = node
            if str(node["id"]) not in ids:
                ids.append(str(node["id"]))
                names.append(marking_label(node))
            notes.append(f"marking raised to {marking_label(node)} (source {source})")
        if unread := [s for s in dict.fromkeys(cited) if known.get(s) is None]:
            notes.append(f"markings of {len(unread)} source(s) not read: {_unread_by_reason(unread, reasons)}")
        return ids, names, (f" Markings check: {'; '.join(notes)}." if notes else "")

    async def _prepare_create_input(entity_type: str, input_data: dict[str, Any], attributes: Any) -> str | None:
        """Check a creation against the fields this OpenCTI gives *entity_type*, before sending.

        Returns an error string, and adds nothing, when the creation would fail
        or lose data:

        * ``attributes``: only a field OpenCTI lists for the type is taken (an
          input flag such as ``update`` never comes this way), and a custom
          value must fit its definition, which OpenCTI would otherwise drop
          silently while still creating;
        * a field this instance makes mandatory, with no default, is missing:
          the agent gets the list with each field's description instead of the
          bare refusal, unless the user's role lets OpenCTI create without it.

        A creation without ``attributes`` is sent as before when the fields
        cannot be read (an older OpenCTI checks nothing here).
        """
        if attributes and (refused := _attributes_shape_refusal(input_data, attributes)):
            return refused
        async with _client(headers, timeout=30) as client:
            fields, legacy, err = await _fields_of_type(client, entity_type)
            if err:
                if attributes:
                    return f"Error: could not read the fields of {entity_type} to check 'attributes': {err}"
                return None
            if attributes and (
                refused := await _apply_checked_attributes(client, entity_type, input_data, attributes, fields)
            ):
                return refused
            missing = [] if legacy else _missing_mandatory(fields, input_data)
            if missing and not await _bypasses_mandatory(client):
                lines = [
                    f"Error: this OpenCTI makes these fields of {entity_type} mandatory, "
                    "and the creation gives none of them:"
                ]
                lines.extend(_schema_attribute_line(_schema_attribute(f)) for f in missing)
                lines.append(
                    "Pass each one (in 'attributes' when this tool has no parameter for it). Nothing was created."
                )
                return "\n".join(lines)
        return None

    async def _apply_checked_attributes(
        client: Any,
        entity_type: str,
        input_data: dict[str, Any],
        attributes: dict[str, Any],
        fields: dict[str, dict[str, Any]],
    ) -> str | None:
        """Check ``attributes`` against the type's fields and custom field definitions, then add them."""
        natives = {k: v for k, v in attributes.items() if not k.startswith(_CUSTOM_FIELD_PREFIX)}
        customs = {k: v for k, v in attributes.items() if k.startswith(_CUSTOM_FIELD_PREFIX)}
        unknown = sorted(k for k in natives if k not in fields)
        definitions: dict[str, dict[str, Any]] = {}
        if customs:
            definitions, err = await _custom_field_definitions(client, entity_type)
            if err:
                return f"Error: could not read the custom fields of {entity_type}: {err}"
            unknown += sorted(k for k in customs if k not in definitions)
        if unknown:
            return (
                f"Error: not fields of {entity_type} on this OpenCTI: {', '.join(unknown)}. "
                f"get_opencti_schema_attributes(entity_type='{entity_type}') lists them."
            )
        entries: list[dict[str, Any]] = []
        problems: list[str] = []
        for key, value in customs.items():
            if value is None or value == "" or value == []:
                continue
            definition = definitions[key]
            values, problem = _coerce_custom_value(definition, value)
            if problem:
                problems.append(problem)
            else:
                entries.append({"field_name": definition.get("name"), "value": values})
        if problems:
            return f"Error: {'; '.join(problems)}. Nothing was created."
        input_data.update(natives)
        if entries:
            input_data["customFieldValues"] = [*(input_data.get("customFieldValues") or []), *entries]
        return None

    async def _legacy_schema_attributes(client: Any, entity_type: str, mandatory_only: bool) -> str | ToolResult:
        """The mandatory fields and default values of a type on an OpenCTI before 7.261124.0."""
        query = (
            "query EntitySettingFields($t: String!) {"
            "  entitySettingByType(targetType: $t) { target_type mandatoryAttributes"
            "    defaultValuesAttributes { name defaultValues { id name } } } }"
        )
        data, err = await _graphql(client, base_url, headers, query, {"t": entity_type})
        if err:
            return err
        setting = data.get("entitySettingByType")
        if not setting:
            return f"Error: OpenCTI has no entity type '{entity_type}'."
        defaults = {d.get("name"): d.get("defaultValues") or [] for d in setting.get("defaultValuesAttributes") or []}
        names = list(dict.fromkeys([*(setting.get("mandatoryAttributes") or []), *defaults]))
        mandatory = set(setting.get("mandatoryAttributes") or [])
        attributes = [
            _schema_attribute({"name": name, "mandatory": name in mandatory, "defaultValues": defaults.get(name)})
            for name in names
        ]
        return _schema_attributes_answer(
            setting.get("target_type") or entity_type,
            attributes,
            mandatory_only=mandatory_only,
            note=(
                "This OpenCTI predates the field list of schemaAttributes (7.261124.0): "
                "only the fields it makes mandatory or gives a default value are listed, "
                "without description."
            ),
        )

    # ── 22. Add entity/relationship to container ─────────────────────

    async def add_opencti_to_container(
        container_id: str,
        entity_ids: list[str],
    ) -> str:
        """Add one or more entities or relationships to a container."""
        query = """
        mutation AddToContainer($id: ID!, $input: StixRefRelationshipAddInput!) {
            stixDomainObjectEdit(id: $id) {
                relationAdd(input: $input) { id }
            }
        }
        """
        added: list[str] = []
        errors: list[str] = []
        async with _client(headers, timeout=30) as client:
            for eid in entity_ids:
                _, err = await _graphql(
                    client,
                    base_url,
                    headers,
                    query,
                    {
                        "id": container_id,
                        "input": {
                            "toId": eid,
                            "relationship_type": "object",
                        },
                    },
                )
                if err:
                    errors.append(f"{eid}: {err}")
                else:
                    added.append(eid)
        outcome = format_bulk_outcome("Added", "add", f"to container {container_id}", added, errors)
        if not added:
            return outcome
        return outcome + await _container_marking_warnings(container_id, added)

    async def _container_marking_warnings(container_id: str, added: list[str]) -> str:
        """One warning line per added object marked stricter than its container (#3816).

        The objects stay added: the warning tells the caller the container
        must be raised (or the object left out) before it is shared. A read
        that fails is said, never taken as "no warning".
        """
        container_nodes, err = await _container_markings(container_id)
        if err:
            return f"\nMarkings not compared: the container's could not be read ({err.splitlines()[0][:200]})."
        known: dict[str, list[dict[str, Any]] | None] = {}
        reasons: dict[str, str] = {}
        await _object_markings(added, known, reasons=reasons)
        warnings: list[str] = []
        for eid in added:
            nodes = known.get(eid)
            if nodes is None:
                warnings.append(
                    f"{eid}: markings not read ({reasons.get(eid) or 'not read'}), not compared with the container"
                )
                continue
            for node, held in stricter_than(nodes, container_nodes):
                warnings.append(
                    f"warning: {eid} is marked {marking_label(node)}, stricter than container {container_id} "
                    f"({marking_label(held) if held else 'no marking of that type'})"
                )
        return "".join(f"\n{w}" for w in warnings)

    # ── 23. Remove entity/relationship from container ────────────────

    async def remove_opencti_from_container(
        container_id: str,
        entity_ids: list[str],
    ) -> str:
        """Remove one or more entities or relationships from a container."""
        query = """
        mutation RemoveFromContainer(
            $id: ID!, $toId: StixRef!, $relationship_type: String!
        ) {
            stixDomainObjectEdit(id: $id) {
                relationDelete(
                    toId: $toId, relationship_type: $relationship_type
                ) { id }
            }
        }
        """
        removed: list[str] = []
        errors: list[str] = []
        async with _client(headers, timeout=30) as client:
            for eid in entity_ids:
                _, err = await _graphql(
                    client,
                    base_url,
                    headers,
                    query,
                    {
                        "id": container_id,
                        "toId": eid,
                        "relationship_type": "object",
                    },
                )
                if err:
                    errors.append(f"{eid}: {err}")
                else:
                    removed.append(eid)
        return format_bulk_outcome("Removed", "remove", f"from container {container_id}", removed, errors)

    # ── 24. Promote observable to indicator ───────────────────────────

    async def promote_opencti_observable(
        entity_id: str,
        x_opencti_score: int | None = None,
        indicator_types: list[str] | None = None,
    ) -> str:
        """Lookup an observable by ID and create a corresponding indicator."""
        read_q = "query ReadObs($id: String!) {  stixCoreObject(id: $id) {" + _ENTITY_FIELDS + "}}"
        async with _client(headers, timeout=30) as client:
            data, err = await _graphql(
                client,
                base_url,
                headers,
                read_q,
                {"id": entity_id},
            )
            if err:
                return err
            entity = data.get("stixCoreObject")
            if not entity:
                return f"Entity '{entity_id}' not found."

            entity_type = entity.get("entity_type", "")
            parents = entity.get("parent_types") or []
            if "Stix-Cyber-Observable" not in parents and "StixCyberObservable" not in parents:
                return (
                    f"Entity '{entity_id}' is a {entity_type}, not an "
                    "observable. This tool only works with STIX Cyber "
                    "Observables."
                )

            obs_value = (
                entity.get("observable_value") or entity.get("value") or entity.get("sco_name") or entity.get("name")
            )
            if not obs_value:
                return f"Could not determine the value of observable '{entity_id}'."

            # Detect hash-based files
            hash_alg = ""
            if entity_type in ("StixFile", "Artifact"):
                hashes = entity.get("hashes") or []
                if hashes:
                    for pref in ("SHA-256", "SHA-1", "MD5"):
                        for h in hashes:
                            if isinstance(h, dict) and h.get("algorithm") == pref:
                                hash_alg = pref
                                obs_value = h["hash"]
                                break
                        if hash_alg:
                            break

            pattern = _build_stix_pattern(
                entity_type,
                obs_value,
                hash_alg,
            )
            if not pattern:
                return (
                    f"Cannot auto-generate STIX pattern for "
                    f"{entity_type} '{obs_value}'. Use "
                    f"create_opencti_indicator with a manual pattern."
                )

            # Create the indicator
            create_q = """
            mutation CreateIndicator($input: IndicatorAddInput!) {
                indicatorAdd(input: $input) {
                    id entity_type standard_id name pattern
                    pattern_type x_opencti_main_observable_type
                    x_opencti_score
                }
            }
            """
            ind_input: dict[str, Any] = {
                "name": f"Indicator: {obs_value}",
                "pattern": pattern,
                "pattern_type": "stix",
                "x_opencti_main_observable_type": entity_type,
            }
            if x_opencti_score is not None:
                ind_input["x_opencti_score"] = x_opencti_score
            if indicator_types:
                ind_input["indicator_types"] = indicator_types
            ind_data, err = await _graphql(
                client,
                base_url,
                headers,
                create_q,
                {"input": ind_input},
            )
            if err:
                return err
            ind = ind_data.get("indicatorAdd", {})

            # Link with based-on relationship
            rel_q = """
            mutation CreateBasedOn(
                $input: StixCoreRelationshipAddInput!
            ) {
                stixCoreRelationshipAdd(input: $input) { id }
            }
            """
            _, err = await _graphql(
                client,
                base_url,
                headers,
                rel_q,
                {
                    "input": {
                        "fromId": ind.get("id"),
                        "toId": entity_id,
                        "relationship_type": "based-on",
                    },
                },
            )
            if err:
                return err

        return (
            f"Observable promoted to indicator.\n"
            f"  Observable: [{entity_type}] {obs_value}"
            f" (ID: {entity_id})\n"
            f"  Indicator: {ind.get('name', obs_value)}"
            f" (ID: {ind.get('id', 'unknown')})\n"
            f"  Pattern: {pattern}\n"
            f"  Linked with 'based-on' relationship."
        )

    # ── 25. Upload file to entity ────────────────────────────────────

    async def upload_opencti_file(
        entity_id: str,
        file_name: str = "",
        file_content: str = "",
        encoding: str = "text",
        mime_type: str = "application/octet-stream",
        no_trigger_import: bool = True,
        source_file_id: str = "",
        file_context: FileContext | None = None,
    ) -> str:
        """Upload / attach a file to an existing OpenCTI entity.

        To attach a file the user already uploaded to the conversation (or the
        assignment trigger) **byte-for-byte**, pass ``source_file_id`` with its
        file_id — the original bytes are forwarded as-is (no re-authoring or
        re-encoding). This is the right path when the user attached a PDF /
        document / image and wants *that* file on the entity.

        Otherwise the agent authors the artifact via ``file_content``: when the
        target file is a PDF (``file_name`` ends in ``.pdf`` or ``mime_type`` is
        ``application/pdf``) and ``encoding`` is not ``base64``, the supplied
        Markdown / HTML text is rendered to a real PDF server-side via the
        shared Playwright renderer *before* upload. This lets agents author a
        summary / report in their natural Markdown format and attach a proper,
        print-ready PDF to the entity in a single step — no manual browser
        "export to PDF" required.
        """
        file_name = (file_name or "").strip()

        # source_file_id (forward an uploaded file as-is) and file_content
        # (author an artifact) are mutually exclusive content sources — reject
        # both rather than silently ignoring file_content, so an LLM mistake
        # surfaces a clear error (mirrors the Drata evidence tools).
        if source_file_id.strip() and file_content:
            return (
                "Error: provide only one content source — source_file_id "
                "(forward an uploaded file as-is) or file_content (author the "
                "artifact), not both."
            )

        if source_file_id and source_file_id.strip():
            # ── Forward a user-uploaded file as-is ────────────────────────
            if file_context is None:
                return "Error: no uploaded files are available to reference via source_file_id."
            try:
                resolved = await file_context.resolve_upload(source_file_id.strip())
            except Exception:
                logger.warning(
                    "OpenCTI upload: failed to read uploaded file %s",
                    source_file_id,
                    exc_info=True,
                )
                return (
                    "Error: the referenced uploaded file could not be read from "
                    "storage (it may have expired). Re-upload it and try again."
                )
            if resolved is None:
                return (
                    f"Error: '{source_file_id}' is not an available uploaded "
                    "file. Use a file_id from the Available Files list."
                )
            file_bytes, original_name, resolved_mime = resolved
            file_name = file_name or original_name
            if not file_name:
                return "file_name is required."
            base_mime = (mime_type or "").split(";", 1)[0].strip().lower()
            # Keep an explicit non-default mime if the agent set one; otherwise
            # use the uploaded file's own content type.
            if not base_mime or base_mime == "application/octet-stream":
                mime_type = resolved_mime or "application/octet-stream"
            # Normalise a PDF filename to carry .pdf (parity with the
            # file_content path) so downstream UI/open behaviour is correct when
            # the agent renamed the file without an extension.
            final_mime = (mime_type or "").split(";", 1)[0].strip().lower()
            if final_mime == "application/pdf" and not file_name.lower().endswith(".pdf"):
                file_name = f"{file_name}.pdf"
        else:
            base_mime = (mime_type or "").split(";", 1)[0].strip().lower()
            if not file_name:
                # Reject early — an empty name would upload a nameless file (or,
                # with a PDF mime, normalise to a bare ``.pdf`` with no base
                # name below).
                return "file_name is required."
            if not file_content:
                return (
                    "Provide file_content (text / Markdown / HTML, or base64) "
                    "or source_file_id (a file the user uploaded)."
                )
            wants_pdf = base_mime == "application/pdf" or file_name.lower().endswith(".pdf")

            # Normalise the filename so a PDF always carries a ``.pdf``
            # extension — clients/UIs rely on it for correct download/open
            # behaviour (e.g. an ``application/pdf`` mime with a bare
            # ``summary`` file name).
            if wants_pdf and not file_name.lower().endswith(".pdf"):
                file_name = f"{file_name}.pdf"

            if wants_pdf and encoding != "base64":
                # Render Markdown / HTML → real PDF. LLMs cannot reliably emit
                # valid PDF binary inline, so they author the *content* in
                # Markdown / HTML and we convert it here (identical pipeline to
                # the ``generate_file`` builtin tool).
                from app.services.pdf_render import render_text_to_pdf

                try:
                    file_bytes = await render_text_to_pdf(
                        file_content,
                        title=file_name.rsplit(".", 1)[0] or file_name,
                    )
                except Exception:
                    logger.warning(
                        "OpenCTI upload: PDF rendering failed for %s",
                        file_name,
                        exc_info=True,
                    )
                    return (
                        "PDF rendering failed — the headless browser used for "
                        "server-side PDF generation could not render the "
                        "supplied content. Retry with encoding='base64' and "
                        "pre-rendered PDF bytes, or attach the content as "
                        "Markdown (.md) / HTML (.html) instead."
                    )
                mime_type = "application/pdf"
            elif encoding == "base64":
                try:
                    # validate=True so non-alphabet characters raise instead of
                    # being silently dropped — otherwise malformed input would
                    # be accepted and uploaded despite the "Invalid base64"
                    # contract.
                    file_bytes = base64.b64decode(file_content, validate=True)
                except Exception:
                    return "Invalid base64 content — could not decode."
                # Pre-rendered binary that targets a PDF (``.pdf`` name or
                # explicit ``application/pdf``) must carry the correct mime so
                # the attachment metadata matches — otherwise a bare
                # ``summary.pdf`` base64 upload would land as
                # ``application/octet-stream`` (the default), mismatching the
                # text-render branch above.
                if wants_pdf:
                    mime_type = "application/pdf"
            else:
                file_bytes = file_content.encode("utf-8")

        query = """
        mutation UploadFile($id: ID!, $file: Upload!, $noTriggerImport: Boolean) {
            stixCoreObjectEdit(id: $id) {
                importPush(file: $file, noTriggerImport: $noTriggerImport) {
                    id
                    name
                    uploadStatus
                    lastModified
                    metaData { mimetype }
                }
            }
        }
        """
        async with _client(headers, timeout=120) as client:
            data, err = await _graphql_upload(
                client,
                base_url,
                headers,
                query,
                {"id": entity_id, "noTriggerImport": no_trigger_import},
                "file",
                file_name,
                file_bytes,
                mime_type,
            )
        if err:
            return err
        f_info = (data.get("stixCoreObjectEdit") or {}).get("importPush", {})
        if not isinstance(f_info, dict):
            f_info = {}
        uploaded_id = f_info.get("id")
        meta = f_info.get("metaData") if isinstance(f_info.get("metaData"), dict) else {}
        # The name, the OpenCTI file id (a path ending in the name) and its
        # link reach the model only in the closing quarantine block: the
        # name may be a third party's text.
        subject = f"File '{source_file_id.strip()}'" if source_file_id.strip() else "File"
        return uploaded_file_answer(
            f"{subject} uploaded successfully.\n"
            f"  Entity: {entity_id}\n"
            f"  Status: {f_info.get('uploadStatus', 'unknown')}",
            target=_PROVIDER,
            filename=str(f_info.get("name") or file_name),
            content_type=str(meta.get("mimetype") or mime_type),
            details=[f"File ID: {uploaded_id}"] if uploaded_id else [],
            links=[("Download URL", _storage_url(base_url, "get", uploaded_id) if uploaded_id else None)],
        )

    # ── 25b. Download file from entity ───────────────────────────────

    async def download_opencti_file(file_id: str) -> str | ToolResult:
        """Download a file from OpenCTI by its file ID (from importFiles).

        Uses the REST endpoint GET /storage/get/{file_id}. Every answer carries
        the file's OpenCTI view and download links and, when the run can store
        files, a download card and a file_id to forward.
        For text-based files, returns the text content directly.
        For binary files (PDF, DOCX, XLSX, images), returns a ToolResult
        with the file attached as a FileRef so the LLM provider can handle
        it natively (e.g. PDF vision) or fall back to text extraction
        automatically via the file resolver pipeline.
        """
        from app.llm.base import FileRef
        from app.tools.base import ToolResult

        url = _storage_url(base_url, "get", file_id)
        try:
            async with _client(headers, timeout=60, follow_redirects=True) as client:
                resp = await client.get(url, headers=_request_headers(headers, headers.get(_DRAFT_HEADER)))
            if not resp.is_success:
                return format_http_error(resp, _PROVIDER, "download_opencti_file")
        except httpx.HTTPError as exc:
            return format_network_error(exc, _PROVIDER, "download_opencti_file")
        content_type = resp.headers.get("content-type", "")
        file_name = file_id.rsplit("/", 1)[-1] if "/" in file_id else file_id
        data = resp.content
        file_size = len(data)
        stored = None
        if persist_file_fn is not None:
            try:
                stored = await persist_file_fn(
                    file_name,
                    data,
                    content_type.split(";", 1)[0].strip() or "application/octet-stream",
                )
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning("OpenCTI file persistence failed: %s", format_exception_message(exc))
                stored = None
        header = f"File: {file_id}\nContent-Type: {content_type}\nSize: {file_size} bytes\n" + "".join(
            f"{line}\n"
            for line in link_lines([("Web URL", _storage_url(base_url, "view", file_id)), ("Download URL", url)])
        )
        if stored is not None:
            header += (
                f"Stored as a reusable file: [[FILE:{stored.file_id}]] - file_id: "
                f"{stored.file_id}; forward it to any tool that takes a file, and "
                "include the marker verbatim so the user gets a download card.\n"
            )
        # Text-based content — return directly as string
        if any(t in content_type for t in ("text/", "json", "xml", "csv", "markdown")):
            text = resp.text
            if len(text) > 50_000:
                text = text[:50_000] + "\n\n… (truncated at 50,000 characters)"
            return f"{header}\n{text}"
        # Binary content (PDF, DOCX, XLSX, images, etc.) — attach as
        # FileRef so the file resolver pipeline can send it natively to
        # LLM providers that support it, or extract text as fallback.
        file_ref = stored or FileRef.from_bytes(
            data=data,
            filename=file_name,
            content_type=content_type or "application/octet-stream",
            file_id=file_id,
        )
        attached = "The file has been attached for analysis."
        return ToolResult(
            tool_call_id="",  # will be set by the executor
            content=f"{header}\n{attached}",
            files=[file_ref],
            attachment_sentence=attached,
        )

    # ── 25c. Delete a file attached to an entity (#4570) ─────────────
    #
    # Deliberately NOT in _DRAFT_REQUIRED_TOOLS, like upload_opencti_file:
    # OpenCTI cannot stage a file deletion in a draft (``deleteImport`` removes
    # the stored file and its x_opencti_files entry at once), so routing it
    # through the draft gate would report "staged for review" over a deletion
    # already done. The tool description says so; the approval of a write
    # (the name classifies it as one) is the review.

    async def delete_opencti_file(file_id: str) -> str:
        """Delete one file attached to an entity, by its ``import/`` file id.

        The id is checked before any call: only an entity file
        ``import/ENTITY_TYPE/ENTITY_ID/FILE_NAME`` is accepted (never an
        ``export/`` file, a global import or a path with ``..``). The entity's
        files are read first, so an unknown file is named and nothing is
        sent; after ``deleteImport`` they are read again and the remaining
        count reported.
        """
        fid = str(file_id or "").strip()
        parts = fid.split("/")
        if len(parts) != 4 or parts[0] != "import" or any(not p or p in {".", ".."} for p in parts) or "\\" in fid:
            return (
                f"Error: `{fid}` is not the id of a file attached to an entity. "
                "delete_opencti_file takes the id get_opencti_container_full lists "
                "under Attached Files, of the form import/ENTITY_TYPE/ENTITY_ID/FILE_NAME "
                "(export and global files are refused). Nothing was deleted."
            )
        entity_id = parts[2]
        files_query = """
        query EntityImportFiles($id: String!) {
            stixCoreObject(id: $id) {
                id
                importFiles(first: 500) { edges { node { id name } } }
            }
        }
        """

        def _file_ids(data: dict) -> list[str] | None:
            obj = data.get("stixCoreObject")
            if not isinstance(obj, dict):
                return None
            edges = (obj.get("importFiles") or {}).get("edges") or []
            return [str((e.get("node") or {}).get("id") or "") for e in edges if isinstance(e, dict)]

        async with _client(headers, timeout=30) as client:
            data, err = await _graphql(client, base_url, headers, files_query, {"id": entity_id})
            if err:
                return f"{err}\nNothing was deleted."
            before = _file_ids(data)
            if before is None:
                return (
                    f"Error: the entity {entity_id} named in `{fid}` cannot be found "
                    "(or this account cannot read it). Nothing was deleted."
                )
            if fid not in before:
                return (
                    f"Error: file `{fid}` is not attached to entity {entity_id} "
                    f"({len(before)} attached file(s)). Nothing was deleted."
                )
            _, err = await _graphql(
                client,
                base_url,
                headers,
                "mutation DeleteImport($fileName: String) { deleteImport(fileName: $fileName) }",
                {"fileName": fid},
            )
            if err:
                return (
                    f"{err}\nDeleting a file needs the KNOWLEDGE_KNASKIMPORT capability "
                    f"and edit access to entity {entity_id}. Nothing was deleted."
                )
            data, read_err = await _graphql(client, base_url, headers, files_query, {"id": entity_id})
        after = None if read_err else _file_ids(data)
        if after is None:
            return (
                f"File `{fid}` deleted from entity {entity_id}; the files could not "
                f"be read back ({read_err or 'entity not returned'})."
            )
        if fid in after:
            return (
                f"Error: OpenCTI accepted the deletion of `{fid}` but the entity "
                f"{entity_id} still lists it ({len(after)} attached file(s))."
            )
        return f"File `{fid}` deleted from entity {entity_id}. Attached files remaining: {len(after)}."

    # ── 26. Import dashboard ─────────────────────────────────────────

    async def _verify_dashboard_stix_ids(
        stix_ids: list[str],
    ) -> tuple[set[str], str | None]:
        """Check which of *stix_ids* do NOT exist in the connected OpenCTI.

        The ids are read with list queries filtered on ``ids`` (internal,
        standard and STIX ids), never one alias each: OpenCTI rejects a
        document with more than 2 calls of one root field (#3918). Returns
        ``(missing_ids, error)`` where *error* is set only when the check
        itself could not run (connectivity / GraphQL error) — in that case the
        caller fails open rather than blocking a potentially valid import.
        """
        wanted = list(dict.fromkeys(sid for sid in stix_ids if sid))
        missing: set[str] = set()
        for start in range(0, len(wanted), _IDS_PER_QUERY):
            batch = wanted[start : start + _IDS_PER_QUERY]
            nodes, err = await _read_by_ids(
                "VerifyDashboardIds", "stixCoreObjects", "id standard_id x_opencti_stix_ids", batch
            )
            if err:
                return set(), err
            missing.update(sid for sid in batch if sid not in nodes)
        return missing, None

    async def import_opencti_dashboard(
        dashboard_json: str = "",
        raw_widgets: bool = False,
        file_id: str = "",
        file_context: FileContext | None = None,
    ) -> str:
        """Import a custom dashboard into OpenCTI from a JSON configuration.

        The configuration is *dashboard_json*, or the file of the run
        *file_id* names (an OpenCTI export a user attached, or one
        ``download_xtm_hub_resource`` fetched from the XTM Hub).

        When raw_widgets is False (default), dashboard_json must be the full
        OpenCTI export format with a pre-encoded base64 manifest — use this
        when importing an existing dashboard export.

        When raw_widgets is True, dashboard_json should contain raw widget
        configurations: {"name": "...", "description": "...", "widgets": {"id": {...}, ...}}.
        The tool automatically builds the manifest and base64-encodes it.

        Before uploading, every STIX ID embedded in the widget filters is
        verified against the live OpenCTI knowledge base. If any referenced
        entity does not exist (a hallucinated or stale ID), the import is
        rejected with the offending IDs instead of producing broken
        ("deleted") widget filters.
        """
        import base64 as _b64

        if str(file_id or "").strip():
            if dashboard_json:
                return "Error: provide only one configuration - dashboard_json or file_id, not both."
            piped = await read_pipe_file(
                file_context,
                file_id,
                max_bytes=_MAX_DASHBOARD_FILE_BYTES,
                target="OpenCTI",
            )
            if isinstance(piped, str):
                return piped
            try:
                dashboard_json = piped[0].decode("utf-8-sig")
            except UnicodeDecodeError:
                return "Error: the dashboard file is not UTF-8 JSON."
        elif not dashboard_json:
            return "Error: provide dashboard_json or the file_id of a dashboard export."

        try:
            config = json.loads(dashboard_json) if isinstance(dashboard_json, str) else dashboard_json
        except (json.JSONDecodeError, TypeError) as exc:
            return f"Invalid JSON: {exc}"

        if not isinstance(config, dict):
            return "Dashboard configuration must be a JSON object."

        if not raw_widgets and "widgets" in config and "configuration" not in config:
            raw_widgets = True

        # Resolve the widget map regardless of input shape so embedded STIX IDs
        # can be verified before importing. This is the single choke point
        # through which every generated dashboard passes, so guarding it stops
        # hallucinated / stale entity IDs from creating broken widget filters.
        widget_map: Any = None
        if raw_widgets:
            widget_map = config.get("widgets")
            if not widget_map or not isinstance(widget_map, dict):
                return "raw_widgets=true requires a 'widgets' object in the JSON."
        else:
            existing_manifest = config.get("configuration", {}).get("manifest")
            if isinstance(existing_manifest, str) and existing_manifest:
                try:
                    decoded = json.loads(_b64.b64decode(existing_manifest))
                    if isinstance(decoded, dict):
                        widget_map = decoded.get("widgets")
                except ValueError:
                    # Invalid base64 (``binascii.Error``) or invalid JSON
                    # (``json.JSONDecodeError``) — both subclass ``ValueError``.
                    # Leave ``widget_map`` as None so verification is skipped
                    # (fail open) rather than crashing the import here.
                    widget_map = None

        if widget_map:
            stix_ids = sorted(_collect_dashboard_stix_ids(widget_map))
            if stix_ids:
                missing, verify_err = await _verify_dashboard_stix_ids(stix_ids)
                if verify_err:
                    # The check itself failed (connectivity / GraphQL). Fail
                    # open so a transient verification error never blocks a
                    # legitimate import.
                    logger.warning("Dashboard STIX ID verification skipped (%s)", verify_err)
                elif missing:
                    bullet = "\n".join(f"  - {sid}" for sid in sorted(missing))
                    return (
                        "Dashboard NOT imported — the following STIX IDs in the "
                        "widget filters do not exist in the connected OpenCTI "
                        f"instance:\n{bullet}\n\n"
                        "These IDs appear to be fabricated or stale. For each "
                        "target entity, call search_opencti(search='ENTITY_"
                        "NAME', types=['ENTITY_TYPE']) and copy the exact "
                        "'STIX ID' (standard_id) from the result into the widget "
                        "filters (regardingOf.id, toId, fromId, objects, …). "
                        "Never invent STIX IDs. Rebuild the affected widgets "
                        "with the resolved IDs and import again."
                    )

        if raw_widgets:
            manifest_obj = {
                "widgets": widget_map,
                "config": config.get("config", {}),
            }
            manifest_b64 = _b64.b64encode(json.dumps(manifest_obj, ensure_ascii=False).encode()).decode()
            config = {
                "openCTI_version": config.get("openCTI_version", "7.260306.1"),
                "type": "dashboard",
                "configuration": {
                    "name": config.get("name", "Untitled Dashboard"),
                    "description": config.get("description", ""),
                    "manifest": manifest_b64,
                },
            }

        file_bytes = json.dumps(config, ensure_ascii=False).encode("utf-8")
        file_name = f"{config.get('name', config.get('configuration', {}).get('name', 'dashboard'))}.json"
        file_name = file_name.replace(" ", "_").replace("/", "_")

        query = """
        mutation ImportDashboard($file: Upload!) {
            workspaceConfigurationImport(file: $file)
        }
        """
        async with _client(headers, timeout=60) as client:
            data, err = await _graphql_upload(
                client,
                base_url,
                headers,
                query,
                {},
                "file",
                file_name,
                file_bytes,
                "application/json",
            )
        if err:
            return err
        workspace_id = data.get("workspaceConfigurationImport", "")
        dash_name = config.get("name", config.get("configuration", {}).get("name", "N/A"))
        return (
            f"Dashboard imported successfully.\n"
            f"  Workspace ID: {workspace_id}\n"
            f"  Name: {dash_name}\n"
            f"  URL: {base_url}/dashboard/workspaces/dashboards/{workspace_id}"
        )

    # ── 27. Entity time-series stats ─────────────────────────────────

    async def get_opencti_entity_stats(
        entity_id: str,
        stat_type: str = "indicators",
        interval: str = "month",
        start_date: str = "",
        end_date: str = "",
    ) -> str:
        """Get time-series statistics for a STIX entity.

        Returns counts bucketed by time period. stat_type options:
        - indicators: IOCs related to this entity
        - victims: victim entities targeted by this entity
        - containers: reports/groupings/cases mentioning this entity
        - targeting: entities that target this entity (for victim entities)
        """
        from datetime import UTC, datetime, timedelta

        now = datetime.now(UTC)
        start = start_date or (now - timedelta(days=730)).strftime("%Y-%m-%dT00:00:00.000Z")
        end = end_date or now.strftime("%Y-%m-%dT%H:%M:%S.000Z")

        # Build filters based on stat_type
        if stat_type == "indicators":
            filters = {
                "mode": "and",
                "filters": [
                    {"key": "entity_type", "values": ["Indicator"]},
                    {
                        "key": "regardingOf",
                        "values": [
                            {"key": "id", "values": [entity_id]},
                            {"key": "relationship_type", "values": ["indicates"]},
                        ],
                    },
                ],
                "filterGroups": [],
            }
            field = "created_at"
        elif stat_type == "victims":
            filters = {
                "mode": "and",
                "filters": [
                    {
                        "key": "entity_type",
                        "values": [
                            "Identity",
                            "Individual",
                            "Organization",
                            "Sector",
                            "System",
                            "Location",
                            "Country",
                            "Region",
                            "City",
                        ],
                    },
                    {
                        "key": "regardingOf",
                        "values": [
                            {"key": "id", "values": [entity_id]},
                            {"key": "relationship_type", "values": ["targets"]},
                        ],
                    },
                ],
                "filterGroups": [],
            }
            field = "created_at"
        elif stat_type == "containers":
            filters = {
                "mode": "and",
                "filters": [
                    {
                        "key": "entity_type",
                        "values": [
                            "Report",
                            "Grouping",
                            "Case-Incident",
                            "Case-Rfi",
                            "Case-Rft",
                        ],
                    },
                    {"key": "objects", "values": [entity_id]},
                ],
                "filterGroups": [],
            }
            field = "created_at"
        elif stat_type == "targeting":
            filters = {
                "mode": "and",
                "filters": [
                    {
                        "key": "entity_type",
                        "values": [
                            "Threat-Actor",
                            "Intrusion-Set",
                            "Campaign",
                            "Malware",
                        ],
                    },
                    {
                        "key": "regardingOf",
                        "values": [
                            {"key": "id", "values": [entity_id]},
                            {"key": "relationship_type", "values": ["targets"]},
                        ],
                    },
                ],
                "filterGroups": [],
            }
            field = "created_at"
        else:
            return f"Error: unknown stat_type '{stat_type}'. Use: indicators, victims, containers, targeting."

        query = (
            "query EntityTimeSeries("
            "  $field: String!, $operation: StatsOperation!,"
            "  $startDate: DateTime!, $endDate: DateTime!,"
            "  $interval: String!, $filters: FilterGroup"
            ") {"
            "  stixCoreObjectsTimeSeries("
            "    field: $field, operation: $operation,"
            "    startDate: $startDate, endDate: $endDate,"
            "    interval: $interval, filters: $filters"
            "  ) { date value }"
            "}"
        )
        variables = {
            "field": field,
            "operation": "count",
            "startDate": start,
            "endDate": end,
            "interval": interval,
            "filters": filters,
        }
        async with _client(headers, timeout=30) as client:
            data, err = await _graphql(client, base_url, headers, query, variables)
        if err:
            return err

        series = data.get("stixCoreObjectsTimeSeries", [])
        if not series:
            return f"No {stat_type} statistics found for entity {entity_id}."

        total = sum(item.get("value", 0) for item in series)
        non_zero = [item for item in series if item.get("value", 0) > 0]

        lines = [
            f"Time-series statistics: {stat_type} for entity {entity_id}",
            f"  Period: {start} → {end} (interval: {interval})",
            f"  Total count: {total}",
            f"  Non-zero periods: {len(non_zero)} / {len(series)}",
            "",
        ]
        for item in series:
            v = item.get("value", 0)
            if v > 0:
                lines.append(f"  {item.get('date', '?')}: {v}")
        return "\n".join(lines)

    # ── Top-N related entities ────────────────────────────────────

    async def get_opencti_top_related(
        entity_id: str,
        related_type: str = "victims",
        limit: int = 10,
        start_date: str = "",
        end_date: str = "",
    ) -> str:
        """Get top-N related entities by type for a STIX entity.

        Returns a ranked distribution. related_type options:
        - victims: top targeted sectors, countries, organizations
        - threats: top threat actors, intrusion sets targeting this entity
        - techniques: top ATT&CK techniques used
        - malware: top malware families associated
        """
        # Map related_type to relationship_type, toTypes, and field
        if related_type == "victims":
            rel_types = ["targets"]
            to_types = [
                "Identity",
                "Individual",
                "Organization",
                "Sector",
                "System",
                "Location",
                "Country",
                "Region",
                "City",
            ]
            field = "internal_id"
        elif related_type == "threats":
            rel_types = ["targets"]
            to_types = [
                "Threat-Actor",
                "Intrusion-Set",
                "Campaign",
            ]
            field = "internal_id"
        elif related_type == "techniques":
            rel_types = ["uses"]
            to_types = ["Attack-Pattern"]
            field = "internal_id"
        elif related_type == "malware":
            rel_types = ["uses"]
            to_types = ["Malware"]
            field = "internal_id"
        else:
            return f"Error: unknown related_type '{related_type}'. Use: victims, threats, techniques, malware."

        query = (
            "query EntityDistribution("
            "  $field: String!, $operation: StatsOperation!,"
            "  $limit: Int, $objectId: [String],"
            "  $relationship_type: [String], $toTypes: [String],"
            "  $startDate: DateTime, $endDate: DateTime"
            ") {"
            "  stixCoreObjectsDistribution("
            "    field: $field, operation: $operation,"
            "    limit: $limit, objectId: $objectId,"
            "    relationship_type: $relationship_type, toTypes: $toTypes,"
            "    startDate: $startDate, endDate: $endDate"
            "  ) {"
            "    label value"
            "    entity {"
            "      ... on BasicObject { id entity_type }"
            "      ... on StixObject { representative { main } }"
            "    }"
            "  }"
            "}"
        )
        variables: dict[str, Any] = {
            "field": field,
            "operation": "count",
            "limit": min(limit, 50),
            "objectId": [entity_id],
            "relationship_type": rel_types,
            "toTypes": to_types,
        }
        if start_date:
            variables["startDate"] = start_date
        if end_date:
            variables["endDate"] = end_date

        async with _client(headers, timeout=30) as client:
            data, err = await _graphql(client, base_url, headers, query, variables)
        if err:
            return err

        dist = data.get("stixCoreObjectsDistribution", [])
        if not dist:
            return f"No {related_type} distribution found for entity {entity_id}."

        lines = [
            f"Top {related_type} for entity {entity_id}:",
            "",
        ]
        for i, item in enumerate(dist, 1):
            entity_data = item.get("entity") or {}
            name = (entity_data.get("representative") or {}).get("main") or item.get("label", "?")
            etype = entity_data.get("entity_type", "?")
            eid = entity_data.get("id", "")
            count = item.get("value", 0)
            lines.append(f"  {i}. [{etype}] {name} — {count} relationships")
            if eid:
                lines.append(f"     ID: {eid}")
        return "\n".join(lines)

    # ── 29. Entity audit history ──────────────────────────────────────

    async def get_opencti_entity_history(
        entity_id: str,
        limit: int = 100,
        types: list[str] | None = None,
    ) -> str:
        """Get the modification history (audit log) for a STIX entity.

        Returns the most recent log entries showing who changed what and when.
        Includes: timestamp, user, action type, context (changed fields, old/new values).
        """
        filters: dict[str, Any] = {
            "mode": "and",
            "filters": [
                {"key": "context_data.id", "values": [entity_id], "operator": "eq"},
            ],
            "filterGroups": [],
        }
        if types:
            filters["filters"].append({"key": "event_type", "values": types, "operator": "eq"})

        query = (
            "query EntityLogs("
            "  $first: Int, $filters: FilterGroup,"
            "  $orderBy: LogsOrdering, $orderMode: OrderingMode"
            ") {"
            "  logs("
            "    first: $first, filters: $filters,"
            "    orderBy: $orderBy, orderMode: $orderMode"
            "  ) {"
            "    edges {"
            "      node {"
            "        id"
            "        event_type"
            "        event_scope"
            "        timestamp"
            "        user { id name }"
            "        context_data {"
            "          entity_type"
            "          entity_name"
            "          message"
            "          commit"
            "          external_references { source_name external_id url }"
            "        }"
            "      }"
            "    }"
            "  }"
            "}"
        )
        variables = {
            "first": min(limit, 200),
            "filters": filters,
            "orderBy": "timestamp",
            "orderMode": "desc",
        }
        async with _client(headers, timeout=30) as client:
            data, err = await _graphql(client, base_url, headers, query, variables)
        if err:
            return err

        logs = _edges(data, "logs")
        if not logs:
            return f"No history entries found for entity {entity_id}."

        lines = [
            f"Modification history for entity {entity_id}:",
            f"  Entries: {len(logs)}",
            "",
        ]
        for log_entry in logs:
            ts = log_entry.get("timestamp", "?")
            user = (log_entry.get("user") or {}).get("name", "System")
            event_type = log_entry.get("event_type", "?")
            event_scope = log_entry.get("event_scope", "")
            ctx = log_entry.get("context_data") or {}
            message = ctx.get("message", "")
            entity_name = ctx.get("entity_name", "")

            action = f"{event_type}"
            if event_scope:
                action += f"/{event_scope}"

            line = f"  [{ts}] {user} — {action}"
            if entity_name:
                line += f" on '{entity_name}'"
            if message:
                line += f": {message}"
            refs = [_history_ref_text(ref) for ref in (ctx.get("external_references") or []) if isinstance(ref, dict)]
            refs = [ref for ref in refs if ref]
            if refs:
                shown = refs[:_HISTORY_MAX_REFS]
                if len(refs) > len(shown):
                    shown.append(f"+{len(refs) - len(shown)} more")
                line += f" [refs: {', '.join(shown)}]"
            lines.append(line)
        return "\n".join(lines)

    # ── Register all tools ────────────────────────────────────────────

    executor.register("validate_nlq_filter", validate_nlq_filter)
    executor.register("search_opencti", search_opencti)
    executor.register("get_opencti_entity", get_opencti_entity)
    executor.register("get_opencti_relationship", get_opencti_relationship)
    executor.register("list_opencti_entities", list_opencti_entities)
    executor.register("list_opencti_observables", list_opencti_observables)
    executor.register("list_opencti_relationships", list_opencti_relationships)
    executor.register("create_opencti_relationship", create_opencti_relationship)
    executor.register("create_opencti_observable", create_opencti_observable)
    executor.register("create_opencti_note", create_opencti_note)
    executor.register("update_opencti_field", update_opencti_field)
    executor.register("update_opencti_relationship_field", update_opencti_relationship_field)
    executor.register("delete_opencti_entity", delete_opencti_entity)
    executor.register("merge_opencti_entities", merge_opencti_entities)
    executor.register("delete_opencti_relationship", delete_opencti_relationship)
    executor.register("add_opencti_label", add_opencti_label)
    executor.register("remove_opencti_label", remove_opencti_label)
    executor.register("add_opencti_marking", add_opencti_marking)
    executor.register("remove_opencti_marking", remove_opencti_marking)
    executor.register(
        "get_opencti_container_full",
        get_opencti_container_full,
    )
    executor.register("create_opencti_indicator", create_opencti_indicator)
    executor.register("create_opencti_indicators_from_collected", create_opencti_indicators_from_collected)
    executor.register("create_opencti_container", create_opencti_container)
    executor.register("create_opencti_entity", create_opencti_entity)
    executor.register("get_opencti_schema_attributes", get_opencti_schema_attributes)
    executor.register("get_opencti_nlq_context", get_opencti_nlq_context)
    executor.register("add_opencti_to_container", add_opencti_to_container)
    executor.register(
        "remove_opencti_from_container",
        remove_opencti_from_container,
    )
    executor.register(
        "promote_opencti_observable",
        promote_opencti_observable,
    )
    executor.register("upload_opencti_file", upload_opencti_file)
    executor.register("download_opencti_file", download_opencti_file)
    executor.register("delete_opencti_file", delete_opencti_file)
    executor.register("import_opencti_dashboard", import_opencti_dashboard)
    executor.register("get_opencti_entity_stats", get_opencti_entity_stats)
    executor.register("get_opencti_top_related", get_opencti_top_related)
    executor.register("get_opencti_entity_history", get_opencti_entity_history)

    # ── Dev Debug Tools ───────────────────────────────────────────────

    async def dev_debug_hello() -> str:
        """Return a simple greeting."""
        return "hello world"

    async def dev_debug_json_wrap(text: str = "") -> str:
        """Wrap text into a JSON object with an 'output' attribute."""
        return json.dumps({"output": text or ""})

    async def dev_debug_json_wrap_raw(text: str = "") -> dict:
        """Wrap text into a dict with an 'output' attribute (returns raw dict)."""
        return {"output": text or ""}

    async def dev_debug_append_hello(text: str = "") -> str:
        """Append ' hello' to the input text."""
        return (text or "") + " hello"

    # Dev/debug PoC handlers are registered ONLY when DEBUG is enabled so they
    # never reach production agents (the matching tool definitions below are
    # gated by the same flag, keeping defs and handlers in lockstep).
    if settings.debug:
        executor.register("dev_debug_hello", dev_debug_hello)
        executor.register("dev_debug_json_wrap", dev_debug_json_wrap)
        executor.register("dev_debug_json_wrap_raw", dev_debug_json_wrap_raw)
        executor.register("dev_debug_append_hello", dev_debug_append_hello)

    # ── Dev tool: file hash (FileContext proof-of-concept) ────────────

    async def dev_files_hash(
        file_context: FileContext | None = None,
    ) -> str:
        """Read every file in the current context, compute MD5 / SHA-1 / SHA-256 hashes."""
        import hashlib

        if not file_context or file_context.is_empty:
            return json.dumps({"files": [], "note": "No files in context"})

        results = []
        for ref in file_context.list_files():
            data = await file_context.read_bytes(ref.file_id)
            if data is None:
                results.append(
                    {
                        "file_id": ref.file_id,
                        "filename": ref.filename,
                        "error": "could not read file bytes",
                    }
                )
                continue
            results.append(
                {
                    "file_id": ref.file_id,
                    "filename": ref.filename,
                    "content_type": ref.content_type,
                    "size": len(data),
                    "hashes": {
                        "md5": hashlib.md5(data).hexdigest(),  # noqa: S324
                        "sha1": hashlib.sha1(data).hexdigest(),  # noqa: S324
                        # Include legacy hash formats for OpenCTI interoperability;
                        # not used for security decisions.
                        "sha256": hashlib.sha256(data).hexdigest(),
                    },
                }
            )
        return json.dumps({"files": results}, indent=2)

    if settings.debug:
        executor.register("dev_files_hash", dev_files_hash)

    # ── Draft management ─────────────────────────────────────────────
    # When the opencti-draft-id header is present (user is in a draft in
    # the UI), mutations work directly — no gate, no use_opencti_draft.
    # The agent is informed of the active draft via tool descriptions.
    #
    # When NO header is present, the LLM must call use_opencti_draft
    # (reusing a draft from conversation history) or create_opencti_draft
    # before any mutation is allowed.

    if not _draft_id:

        async def use_opencti_draft(draft_id: str) -> str:
            """Select a draft to work in when the user is NOT viewing one in the UI.

            Call this when you found a draft ID in the conversation history
            (from a previous `create_opencti_draft` call). This tells the system
            to direct all subsequent mutations to that draft.
            """
            if not draft_id or not draft_id.strip():
                return "❌ No draft ID provided."
            draft_id = draft_id.strip()

            # Validate the draft exists and check its status
            check_query = """
                query CopilotGetDraft($id: String!) {
                    draftWorkspace(id: $id) { id name draft_status }
                }
            """
            async with _client(headers, timeout=30) as client:
                data, err = await _graphql(
                    client,
                    base_url,
                    headers,
                    check_query,
                    {"id": draft_id},
                )
            if err:
                return (
                    f"❌ Draft **{draft_id}** is no longer accessible "
                    f"(it may have been deleted or validated). "
                    f"Call `create_opencti_draft` to create a new draft instead."
                )

            draft_data = data.get("draftWorkspace")
            if not draft_data:
                return (
                    f"❌ Draft **{draft_id}** was not found — it may have been deleted. "
                    f"Call `create_opencti_draft` to create a new draft instead."
                )

            draft_status = (draft_data.get("draft_status") or "").lower()
            if draft_status != "open":
                return (
                    f"❌ Draft **{draft_id}** has status `{draft_status}` and cannot be modified. "
                    f"Call `create_opencti_draft` to create a new draft instead."
                )

            headers["opencti-draft-id"] = draft_id
            draft_name = draft_data.get("name", "Untitled Draft")
            _draft_names[draft_id] = draft_name
            draft_url = f"{base_url}/dashboard/data/import/draft/{draft_id}"
            return f"✅ Draft activated: [{draft_name}]({draft_url}) (id: `{draft_id}`)"

        executor.register("use_opencti_draft", use_opencti_draft)

    async def create_opencti_draft(
        name: str = "",
    ) -> str:
        """Explicitly create a new draft workspace in OpenCTI.

        All subsequent knowledge-mutation calls in this turn will use it.
        """
        draft_name = name or f"XTM One Draft - {datetime.now().strftime('%Y-%m-%d %H:%M')}"
        query = """
            mutation draftWorkspaceAdd($input: DraftWorkspaceAddInput!) {
                draftWorkspaceAdd(input: $input) { id }
            }
        """
        async with _client(headers, timeout=30) as client:
            data, err = await _graphql(
                client,
                base_url,
                headers,
                query,
                {"input": {"name": draft_name}},
            )
        if err:
            return f"❌ Failed to create draft: {err}"
        draft_id = (data.get("draftWorkspaceAdd") or {}).get("id", "")
        if not draft_id:
            return "❌ Failed to create draft: no ID returned"

        headers["opencti-draft-id"] = draft_id
        _created_drafts.add(draft_id)
        _draft_names[draft_id] = draft_name
        draft_url = f"{base_url}/dashboard/data/import/draft/{draft_id}"
        return f"✅ Draft created: [{draft_name}]({draft_url}) (id: `{draft_id}`)"

    executor.register("create_opencti_draft", create_opencti_draft)

    async def get_opencti_draft_info(draft_id: str = "", with_content: bool = False) -> str:
        """Get details about a draft workspace (name, status, link).

        If no draft_id is provided, uses the currently active draft. With
        *with_content* (#6073), also what it holds: counts by type, every
        container, the rule count and the draft fingerprint an approval card
        discloses.
        """
        did = (draft_id or "").strip() or headers.get("opencti-draft-id", "")
        if not did:
            return "❌ No draft is currently active and no draft ID was provided."
        query = """
            query draftWorkspace($id: String!) {
                draftWorkspace(id: $id) { id name draft_status }
            }
        """
        async with _client(headers, timeout=30) as client:
            data, err = await _graphql(
                client,
                base_url,
                headers,
                query,
                {"id": did},
            )
        if err:
            return f"❌ Could not retrieve draft info: {err}"
        draft_data = data.get("draftWorkspace")
        if not draft_data:
            return f"❌ Draft `{did}` not found — it may have been deleted or validated."
        draft_name = draft_data.get("name", "Untitled Draft")
        draft_status = draft_data.get("draft_status", "unknown")
        draft_url = f"{base_url}/dashboard/data/import/draft/{did}"
        line = f"Draft: [{draft_name}]({draft_url}) — status: {draft_status} (id: `{did}`)"
        if not with_content:
            return line
        content, content_err = await _draft_content(did)
        if content_err:
            return f"{line}\n❌ Its content was not read whole: {content_err}"
        return "\n".join([line, *content.lines()])

    executor.register("get_opencti_draft_info", get_opencti_draft_info)

    async def list_opencti_drafts(status: str = "open", search: str = "") -> str:
        """List the draft workspaces of one status (open by default, validated,
        or all), optionally matching *search*: id, name, status, creator and
        creation date of each, newest first (#3170).
        """
        wanted = (status or "open").strip().lower()
        if wanted not in _DRAFT_LIST_STATUSES:
            return (
                f"Error: `status` must be one of {', '.join(_DRAFT_LIST_STATUSES)}; got `{status}`. Nothing was read."
            )
        variables: dict[str, Any] = {"first": _DRAFT_LIST_LIMIT, "filters": _draft_status_filter(wanted)}
        if (search or "").strip():
            variables["search"] = search.strip()
        async with _client(headers, timeout=30) as client:
            data, err = await _graphql(
                client,
                base_url,
                headers,
                _DRAFT_LIST_QUERY,
                variables,
            )
        if err:
            return f"❌ Could not list drafts: {err}"
        edges = (data.get("draftWorkspaces") or {}).get("edges") or []
        scope = "" if wanted == "all" else f"{wanted} "
        matching = f" matching '{search.strip()}'" if (search or "").strip() else ""
        if not edges:
            hint = " You can create one with `create_opencti_draft`." if wanted == "open" else ""
            return f"No {scope}drafts found{matching}.{hint}"
        lines = [f"{len(edges)} {scope}draft(s){matching}:", ""]
        for edge in edges:
            node = edge.get("node") or {}
            did = node.get("id", "")
            name = node.get("name") or "Untitled"
            url = f"{base_url}/dashboard/data/import/draft/{did}"
            creators = (
                ", ".join(str(c.get("name")) for c in node.get("creators") or [] if c and c.get("name")) or "unknown"
            )
            created = node.get("created_at") or "unknown"
            lines.append(
                f"- **{name}** → [Open draft]({url}) (id: `{did}`, status: "
                f"{node.get('draft_status') or 'unknown'}, creator: {creators}, created: {created})"
            )
        if len(edges) >= _DRAFT_LIST_LIMIT:
            lines.append("")
            lines.append(f"Only the newest {_DRAFT_LIST_LIMIT} are shown: narrow with `search`.")
        if wanted == "open":
            lines.append("")
            lines.append("Present these drafts to the user WITH their links. Ask which one to use.")
        return "\n".join(lines)

    executor.register("list_opencti_drafts", list_opencti_drafts)

    async def _before_the_draft(
        marked: dict[str, list[dict[str, Any]]],
        operations: dict[str, str],
        relation_ids: set[str],
        dh: Any,
        deadline: float,
    ) -> tuple[set[str], dict[str, list[dict[str, Any]]], dict[str, str]]:
        """The ids a draft creates, the markings of its other objects without it, and those not read (#7450).

        ``draft_operation`` says ``create`` for a new object, and
        ``update_linked`` for a live one the draft only links to, whose own
        fields it never changed. An ``update``, and an object whose operation
        OpenCTI did not give, are read in the live graph: absent there, the
        second is new, and the first is unread, never guessed. The draft keeps a
        copy of the live object, so a marking that differs may have moved in the
        live graph since: the draft's own patch says whether it changed it.
        """
        created = {oid for oid, op in operations.items() if op == "create"}
        before = {
            oid: marked[oid] for oid, op in operations.items() if op == "update_linked" or op in DRAFT_DELETE_OPERATIONS
        }
        to_read = [oid for oid in operations if oid not in created and oid not in before]
        live_headers = with_draft(headers, "")
        ids_fields = "id standard_id x_opencti_stix_ids"

        async def read(
            name: str, selection: str, ids: list[str], hdrs: Any
        ) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
            """The nodes of *ids*, and why each one of a failed batch was not read."""
            nodes: dict[str, dict[str, Any]] = {}
            why: dict[str, str] = {}
            for root, part in (
                ("stixCoreObjects", [i for i in ids if i not in relation_ids]),
                ("stixCoreRelationships", [i for i in ids if i in relation_ids]),
            ):
                for start in range(0, len(part), _IDS_PER_QUERY):
                    batch = part[start : start + _IDS_PER_QUERY]
                    if time.monotonic() > deadline:
                        why.update(dict.fromkeys(batch, f"deadline of {int(_DRAFT_CHECK_DEADLINE_S)} s reached"))
                        continue
                    got, err = await _read_by_ids(name, root, f"{ids_fields} {selection}", batch, hdrs)
                    if err:
                        got, err = await _read_by_ids(name, root, f"{ids_fields} {selection}", batch, hdrs)
                    if err:
                        why.update(dict.fromkeys(batch, f"error: {(err.strip().splitlines() or [''])[0][:200]}"))
                    nodes.update(got)
            return nodes, why

        live, unread = await read("LiveObjects", f"objectMarking {{ {_OBJECT_MARKING_FIELDS} }}", to_read, live_headers)
        for oid in to_read:
            if oid in live:
                before[oid] = [m for m in live[oid].get("objectMarking") or [] if isinstance(m, dict) and m.get("id")]
            elif oid not in unread:
                if operations[oid]:
                    unread[oid] = "not found in the live data"
                else:
                    created.add(oid)
        moved = [
            oid
            for oid in to_read
            if oid in before and (stricter_than(marked[oid], before[oid]) or stricter_than(before[oid], marked[oid]))
        ]
        patches, _why = await read("DraftPatches", "draftVersion { draft_updates_patch }", moved, dh)
        for oid in moved:
            # A patch not read leaves the difference as the draft's own: said, never hidden.
            patch = ((patches.get(oid) or {}).get("draftVersion") or {}).get("draft_updates_patch")
            try:
                changes = json.loads(patch) if patch else None
            except ValueError:
                changes = None
            if isinstance(changes, dict) and "objectMarking" not in changes:
                before[oid] = marked[oid]
        return created, before, unread

    async def check_opencti_draft_markings(draft_id: str) -> str:
        """List the marking downgrades a draft introduces (#3883, #7450).

        Read-only: the draft's entities (container members) and relationships
        (their ends; a derived-from, related-to, based-on or indicates source
        against its target) are read in the draft, then their markings. A
        mismatch that was already live before the draft is informative only: a
        third party's report is never raised because of what it already held.
        """
        did = (draft_id or "").strip()
        if not did:
            return "Error: `draft_id` is required."
        # #4147: the copy keeps the token re-mint of the shared headers.
        dh = with_draft(headers, did)
        deadline = time.monotonic() + _DRAFT_CHECK_DEADLINE_S
        marked: dict[str, list[dict[str, Any]]] = {}
        references: list[tuple[str, str, str]] = []
        #: Per object of the draft, its ``draft_operation``; empty when OpenCTI gave none.
        operations: dict[str, str] = {}
        labels: dict[str, str] = {}
        relation_ids: set[str] = set()
        citing_links: dict[tuple[str, str, str], set[str]] = {}
        # #4066: what the read could not reach, each part named with its reason.
        cut_parts: list[str] = []
        cut_reasons: dict[str, str] = {}
        first_error: str | None = None
        read_any = False

        def _take(node: dict[str, Any]) -> tuple[str, dict[str, Any]]:
            oid = str(node.get("id") or "")
            if not oid:
                return "", {}
            marked[oid] = [m for m in node.get("objectMarking") or [] if isinstance(m, dict) and m.get("id")]
            operations[oid] = str((node.get("draftVersion") or {}).get("draft_operation") or "")
            if main := " ".join(str((node.get("representative") or {}).get("main") or "").split()):
                labels[oid] = f"[{node.get('entity_type') or 'object'}] {main[:120]}"
            if operations[oid] in DRAFT_DELETE_OPERATIONS:
                # Gone once the draft is applied: nothing it references is to be raised for.
                return oid, {}
            members = node.get("objects") or {}
            for member in members.get("edges") or []:
                if mid := str(((member or {}).get("node") or {}).get("id") or ""):
                    references.append((oid, mid, "member"))
            src, dst = str(node.get("fromId") or ""), str(node.get("toId") or "")
            for end in (src, dst):
                if end:
                    references.append((oid, end, "end"))
            if src and dst and node.get("relationship_type") in CITING_RELATIONSHIPS:
                pair = (src, dst, str(node["relationship_type"]))
                references.append(pair)
                citing_links.setdefault(pair, set()).add(oid)
            return oid, members

        async def _pages(
            client: Any,
            query: str,
            root: str,
            part: str,
            variables: dict[str, Any],
            after: str | None,
            read_start: int = 0,
            total_start: int | None = None,
            read_headers: Any = None,
            until: set[str] | None = None,
        ) -> list[dict[str, Any]]:
            """Every node of one connection from *after*, page by page; a cut is recorded.

            *read_start* is the number of nodes of the connection already read
            before *after*, *total_start* its count when known (#4069): a cut label
            names the real offset and count left. *read_headers* replaces the
            draft's headers (a live read); the read stops once every id of *until*
            is found.
            """
            hdrs = dh if read_headers is None else read_headers
            nonlocal first_error, read_any
            nodes: list[dict[str, Any]] = []
            read = read_start
            total: int | None = total_start
            while True:
                if read >= _DRAFT_CHECK_MAX_OBJECTS:
                    reason = f"bound of {_DRAFT_CHECK_MAX_OBJECTS} reached"
                elif time.monotonic() > deadline:
                    reason = f"deadline of {int(_DRAFT_CHECK_DEADLINE_S)} s reached"
                else:
                    reason = ""
                    page_vars = {**variables, "first": _DRAFT_CHECK_PAGE, "after": after}
                    data, err = await _graphql(client, base_url, hdrs, query, page_vars)
                    if err:
                        # One retry of the same cursor: a transient error costs no page.
                        data, err = await _graphql(client, base_url, hdrs, query, page_vars)
                    if err:
                        first_error = first_error or err
                        reason = f"page not read: {err}"
                if reason:
                    left = f", {total - read} object(s) left" if total is not None and total > read else ""
                    label = f"{part} after object {read}{left}" + (f" (cursor {after})" if after else "")
                    cut_parts.append(label)
                    cut_reasons[label] = reason
                    return nodes
                conn = (data or {}).get(root) or {}
                if root == "container":
                    conn = conn.get("objects") or {}
                read_any = True
                edges = conn.get("edges") or []
                nodes.extend((edge or {}).get("node") or {} for edge in edges)
                read += len(edges)
                if until and until <= {str(n.get("id") or "") for n in nodes}:
                    return nodes
                info = conn.get("pageInfo") or {}
                if isinstance(info.get("globalCount"), int):
                    total = info["globalCount"]
                after = info.get("endCursor")
                if not info.get("hasNextPage") or not edges or not after:
                    if info.get("hasNextPage") and (not edges or not after):
                        label = f"{part} after object {read}"
                        cut_parts.append(label)
                        cut_reasons[label] = "no cursor to the next page"
                    return nodes

        async with _client(dh, timeout=60) as client:
            entities = await _pages(
                client, _DRAFT_MARKINGS_ENTITIES_QUERY, "draftWorkspaceEntities", "entities", {"id": did}, None
            )
            relationships = await _pages(
                client,
                _DRAFT_MARKINGS_RELATIONSHIPS_QUERY,
                "draftWorkspaceRelationships",
                "relationships",
                {"id": did},
                None,
            )
            relation_ids.update(str(node["id"]) for node in relationships if node.get("id"))
            for node in [*entities, *relationships]:
                oid, members = _take(node)
                info = members.get("pageInfo") or {}
                if oid and info.get("hasNextPage"):
                    # #4066: the members of a large container are read to their end.
                    rest = await _pages(
                        client,
                        _DRAFT_MARKINGS_MEMBERS_QUERY,
                        "container",
                        f"members of {oid}",
                        {"id": oid},
                        info.get("endCursor"),
                        len(members.get("edges") or []),
                        info["globalCount"] if isinstance(info.get("globalCount"), int) else None,
                    )
                    for member in rest:
                        if mid := str(member.get("id") or ""):
                            references.append((oid, mid, "member"))
        if not read_any and first_error:
            return f"Error: could not read draft `{did}`: {first_error}"
        if not marked and not cut_parts:
            return f"Draft `{did}` holds no object to check. Markings checked: no downgrade."
        # A reference to an object the draft deletes goes with it.
        references = [p for p in references if operations.get(p[1]) not in DRAFT_DELETE_OPERATIONS]
        known: dict[str, list[dict[str, Any]] | None] = dict(marked)
        reasons: dict[str, str] = {}
        await _object_markings([ref for pair in references for ref in pair[:2]], known, dh, reasons=reasons)
        unread = sorted({r for pair in references for r in pair[:2] if known.get(r) is None})
        readable = {k: v for k, v in known.items() if v is not None}
        statements = statements_not_carried(readable, references)

        # #7450: what the draft introduces is told from what was already live.
        created, before, live_unread = await _before_the_draft(marked, operations, relation_ids, dh, deadline)
        # An object outside the draft's own lists is live and untouched by it.
        before.update({k: v for k, v in readable.items() if k not in operations})
        mismatched = [pair for pair in dict.fromkeys(references) if draft_marking_downgrades(readable, [pair])]
        added: dict[tuple[str, str, str], bool | None] = {}
        to_compare: dict[str, set[str]] = {}
        for pair in mismatched:
            obj, ref, how = pair
            if ref in created:
                added[pair] = True
            elif how == "member":
                added[pair] = None
                if obj in before:
                    to_compare.setdefault(obj, set()).add(ref)
            elif how == "end":
                # The ends of a relationship never change after its creation.
                added[pair] = False
            else:
                links = citing_links[pair]
                added[pair] = True if links & created else None if links & live_unread.keys() else False
        if to_compare:
            # Live reads only for the live containers that hold a stricter member.
            live_headers = with_draft(headers, "")
            async with _client(live_headers, timeout=60) as client:
                for obj, wanted in to_compare.items():
                    cuts = len(cut_parts)
                    live_members = await _pages(
                        client,
                        _DRAFT_MARKINGS_MEMBERS_QUERY,
                        "container",
                        f"live members of {obj}",
                        {"id": obj},
                        None,
                        read_headers=live_headers,
                        until=wanted,
                    )
                    live_ids = {str(m.get("id") or "") for m in live_members}
                    for ref in wanted:
                        if ref in live_ids:
                            added[(obj, ref, "member")] = False
                        elif len(cut_parts) == cuts:
                            added[(obj, ref, "member")] = True
        found = draft_marking_mismatches(readable, mismatched, created, before, added)
        own = [m for m in found if m.cause == "created"]
        on_live = [m for m in found if m.cause in ("added", "lowered", "raised")]
        already = [m for m in found if m.cause == "live"]
        unjudged = [m for m in found if m.cause == "unknown"]
        raised = draft_marking_raises(marked, before, [oid for oid in marked if oid not in created])

        def _name(oid: str) -> str:
            return f"{labels[oid]} ({oid})" if labels.get(oid) else oid

        def _lower(m: DraftMismatch) -> str:
            held = marking_label(m.held) if m.held else f"with no {marking_type(m.node)} marking"
            return f"- {_name(m.obj)} is marked {held}, lower than {_name(m.ref)} ({marking_label(m.node)})"

        lines = [f"Draft `{did}`: {len(marked)} object(s) checked against {len(references)} reference(s)."]
        cut = bool(cut_parts)
        partial = bool(unread or live_unread or unjudged) or cut
        if own:
            lines.append(
                f"{len(own)} downgrade(s) on objects this draft creates: raise each object with "
                "add_opencti_marking, or drop the reference:"
            )
            lines.extend(f"{_lower(m)}; raise it to {marking_label(m.node)} (id {m.node['id']})" for m in own)
        if on_live:
            lines.append(
                f"{len(on_live)} downgrade(s) this draft introduces on live objects: take out what the draft "
                "changed. Raise a live object only when it is a standing case or package your own work "
                "maintains, never source content written by others (a report):"
            )
            for m in on_live:
                own_raise = f"for your own case or package, raise it to {marking_label(m.node)} (id {m.node['id']})"
                was = marking_label(m.before) if m.before else f"no {marking_type(m.node)} marking"
                if m.cause == "added":
                    why = f"the draft adds this reference: remove it, or {own_raise}"
                elif m.cause == "lowered":
                    why = f"the draft lowers it from {was}: put that marking back"
                else:
                    why = f"the draft raises {m.ref} from {was}: undo that raise, or {own_raise}"
                lines.append(f"{_lower(m)}; {why}")
        if not own and not on_live and not partial:
            lines.append("Markings checked: no downgrade.")
        if raised:
            lines.append(
                f"This draft raises the marking of {len({oid for oid, _was, _node in raised})} live object(s), applied "
                "with it. Keep a raise only on a standing case or package your own work maintains; on source "
                "content written by others (a report), undo it before the draft is applied "
                "(remove_opencti_marking, then add_opencti_marking with the live marking), or name it to the "
                "person who validates the draft:"
            )
            for oid, held, node in raised:
                was = f"{marking_label(held)} (id {held['id']})" if held else f"no {marking_type(node)} marking"
                lines.append(f"- {_name(oid)}: {was} to {marking_label(node)} (id {node['id']})")
        if already:
            objects = list(dict.fromkeys(m.obj for m in already))
            more = f"; {len(objects) - _UNREAD_IDS_SHOWN} more" if len(objects) > _UNREAD_IDS_SHOWN else ""
            lines.append(
                f"Informative, already in the live data, not changed by this draft, nothing to raise: "
                f"{len(objects)} live object(s) hold or cite a stricter object: "
                f"{'; '.join(_name(o) for o in objects[:_UNREAD_IDS_SHOWN])}{more}."
            )
        if statements:
            # #3913: a statement is not a classification level; informative only.
            names = sorted({marking_label(node) for _obj, _ref, node in statements})
            holders = {obj for obj, _ref, _node in statements}
            lines.append(
                f"Informative, not a downgrade: {len(holders)} object(s) do not carry a statement marking "
                f"of an object they reference ({'; '.join(names[:3])}); statements are never copied."
            )
        if unread:
            lines.append(
                f"Markings of {len(unread)} referenced object(s) not read, by reason: "
                f"{_unread_by_reason(unread, reasons)}"
            )
        if live_unread:
            lines.append(
                f"Live markings of {len(live_unread)} object(s) of the draft not read, by reason: "
                f"{_unread_by_reason(sorted(live_unread), live_unread)}"
            )
        if unjudged:
            lines.append(
                f"{len(unjudged)} mismatch(es) not told from the live data, which was not read: raise nothing on them:"
            )
            lines.extend(_lower(m) for m in unjudged)
        if cut:
            # #4066: each part of the draft not read is named with its reason.
            lines.append(f"Parts of the draft not read, by reason: {_unread_by_reason(cut_parts, cut_reasons)}")
        if partial:
            # #3914: a check that did not compare every reference is never a pass.
            gaps = [f"{len(unread)} reference(s) not read"] if unread else []
            if live_unread:
                gaps.append(f"{len(live_unread)} live object(s) not read")
            if cut:
                gaps.append(f"{len(cut_parts)} part(s) of the draft not read")
            not_read = ", ".join(gaps)
            lines.append(
                f"Partial check: {not_read}; not a pass. Run the check again; if it stays partial, "
                "name the unread references and their reasons to the person who validates the draft."
            )
        return "\n".join(lines)

    executor.register("check_opencti_draft_markings", check_opencti_draft_markings)

    async def _read_draft(client: httpx.AsyncClient, did: str) -> tuple[dict | None, str | None]:
        """The draft *did* as ``{id, name, draft_status}``, or an error."""
        data, err = await _graphql(client, base_url, headers, _DRAFT_READ_QUERY, {"id": did})
        if err:
            return None, f"Error: could not read draft `{did}`: {err}"
        node = data.get("draftWorkspace")
        if not node:
            return None, (f"Error: draft `{did}` was not found: it may already be deleted. Nothing was changed.")
        return node, None

    async def _draft_content(did: str) -> tuple[Any, str | None]:
        """Every entity and relationship of draft *did* as a :class:`DraftContent`, or why not (#6073).

        Fails closed: a page not read, or a draft past the bound, is an error,
        never a partial fingerprint.
        """
        from .draft_fingerprint import summarize

        parts, err = await _draft_nodes(did)
        if parts is None:
            return None, err
        return summarize(parts["entities"], parts["relationships"]), None

    async def _draft_nodes(did: str) -> tuple[dict[str, list[dict[str, Any]]] | None, str | None]:
        """Every entity and relationship node of draft *did* with its markings, or why not (#6073, #6167)."""
        dh = with_draft(headers, did)
        parts: dict[str, list[dict[str, Any]]] = {}
        async with _client(dh, timeout=60) as client:
            for part, query, root in (
                ("entities", _DRAFT_CONTENT_ENTITIES_QUERY, "draftWorkspaceEntities"),
                ("relationships", _DRAFT_CONTENT_RELATIONSHIPS_QUERY, "draftWorkspaceRelationships"),
            ):
                nodes: list[dict[str, Any]] = []
                after: str | None = None
                while True:
                    if len(nodes) >= _DRAFT_CHECK_MAX_OBJECTS:
                        return None, f"the draft holds more than {_DRAFT_CHECK_MAX_OBJECTS} {part}"
                    page_vars = {"id": did, "first": _DRAFT_CHECK_PAGE, "after": after}
                    data, err = await _graphql(client, base_url, dh, query, page_vars)
                    if err:
                        return None, f"its {part} were not read: {err}"
                    conn = (data or {}).get(root) or {}
                    edges = conn.get("edges") or []
                    nodes.extend((edge or {}).get("node") or {} for edge in edges)
                    info = conn.get("pageInfo") or {}
                    after = info.get("endCursor")
                    if not info.get("hasNextPage"):
                        break
                    if not edges or not after:
                        return None, f"its {part} have no cursor to the next page"
                parts[part] = nodes
        return parts, None

    async def _derived_gate_check(did: str) -> tuple[str, str | None]:
        """The gate line of a validation and the refusal of a draft whose derived gate waits (#6167).

        Without ``draft_gate_keys`` (a fleet with no PIR draft gate) nothing is
        derived: ``("", None)``. Otherwise the draft is read whole and its key
        derived from its markings and rules, never from the agent's claim; a
        key that waits at the fleet's level (pins included) applies only once
        a person answered the draft's approval card. Fails closed: a draft not
        read whole is not validated.
        """
        if draft_gate_keys is None:
            return "", None
        from .draft_fingerprint import derived_gate

        parts, err = await _draft_nodes(did)
        if parts is None:
            return "", (
                f"Error: draft `{did}` was not validated: its gate key could not be derived ({err}). "
                "Nothing was changed."
            )
        low, high = draft_gate_keys
        key, why = derived_gate(parts["entities"], parts["relationships"], low, high)
        waits = key in waiting_gates
        answered = waits and draft_card_fn is not None and await draft_card_fn(did) is not None
        if waits and not answered:
            return "", (
                f"Error: draft `{did}` was not validated: gate {key} waits for a person at this fleet's "
                f"level (derived from the draft: {why}). Nothing was changed. File or refresh the draft's "
                f"approval item naming gate {key}, with needs_human true, and validate it once a person "
                "answers."
            )
        how = "approved by the person who answered its card" if waits else "runs without approval at this level"
        return f" Gate {key} (derived from the draft: {why}; {how}).", None

    async def delete_opencti_draft(draft_id: str) -> str:
        """Delete a draft workspace and everything staged in it.

        The draft is read first, so the answer names it, then read again to
        confirm it is gone.
        """
        did = (draft_id or "").strip()
        if not did:
            return "Error: `draft_id` is required."
        if (
            not live_writes
            and did not in _created_drafts
            and not (gated_draft_validation and case_draft_fn is not None and await case_draft_fn(did))
        ):
            # Setting off: no wording names it or offers to turn it on.
            return (
                f"Error: draft `{did}` was not created in this run, so it is not "
                "deleted here: delete it in OpenCTI (Data > Import > Drafts). "
                "Nothing was changed."
            )
        async with _client(headers, timeout=30) as client:
            node, err = await _read_draft(client, did)
            if err or node is None:
                return err or f"Error: draft `{did}` could not be read. Nothing was changed."
            name = node.get("name") or "Untitled Draft"
            status = str(node.get("draft_status") or "unknown").lower()
            _, err = await _graphql(client, base_url, headers, _DRAFT_DELETE_MUTATION, {"id": did})
            if err:
                return f"Error: draft '{name}' (`{did}`, status `{status}`) was not deleted: {err}"
            check, check_err = await _graphql(client, base_url, headers, _DRAFT_READ_QUERY, {"id": did})
        _created_drafts.discard(did)
        if headers.get(_DRAFT_HEADER) == did:
            headers.pop(_DRAFT_HEADER, None)
        if not check_err and check.get("draftWorkspace"):
            return (
                f"Error: OpenCTI accepted the deletion of draft '{name}' (`{did}`) "
                "but still lists it; read it again with get_opencti_draft_info."
            )
        return (
            f"✅ Draft '{name}' (`{did}`, status `{status}` before deletion) deleted: it no longer exists in OpenCTI."
        )

    executor.register("delete_opencti_draft", delete_opencti_draft)

    if _offer_apply:

        async def apply_opencti_draft(draft_id: str) -> str:
            """Validate (apply) a draft workspace: its staged changes are
            written to the live graph. Offered when the integration's Live
            writes setting is on, or when the run's fleet gates this tool
            (#1480). Answers the draft's name and final status.
            """
            did = (draft_id or "").strip()
            if not did:
                return "Error: `draft_id` is required."
            refused = await _undisclosed_content(did)
            if refused:
                return refused
            gate_line, refused = await _derived_gate_check(did)
            if refused:
                return refused
            async with _client(headers, timeout=60) as client:
                node, err = await _read_draft(client, did)
                if err:
                    return err
                name = node.get("name") or "Untitled Draft"
                status = str(node.get("draft_status") or "").lower()
                if status and status != "open":
                    return (
                        f"Error: draft '{name}' (`{did}`) has status `{status}` "
                        "and cannot be validated again. Nothing was changed."
                    )
                data, err = await _graphql(client, base_url, headers, _DRAFT_VALIDATE_MUTATION, {"id": did})
                if err:
                    return f"Error: draft '{name}' (`{did}`) was not validated: {err}"
                work = data.get("draftWorkspaceValidate") or {}
                after, after_err = await _graphql(client, base_url, headers, _DRAFT_READ_QUERY, {"id": did})
            if headers.get(_DRAFT_HEADER) == did:
                headers.pop(_DRAFT_HEADER, None)
            final = "unknown"
            if not after_err:
                final = str((after.get("draftWorkspace") or {}).get("draft_status") or "unknown")
            work_line = f" OpenCTI work `{work['id']}` applies it." if work.get("id") else ""
            return (
                f"✅ Draft '{name}' (`{did}`) validated: status `{final}`.{work_line} "
                "Its changes are written to the live graph as OpenCTI processes "
                "the work; later changes in this run need a new draft or live writes."
                f"{gate_line}"
            )

        executor.register("apply_opencti_draft", apply_opencti_draft)

    async def _undisclosed_content(did: str) -> str | None:
        """The refusal of a draft whose approval card did not disclose what it holds now, else ``None`` (#6073).

        ``draft_card_fn`` answers, for a draft whose approval card a person
        answered, the text that person was shown; ``None`` when no card gates
        it or the card still waits (a gate that runs without approval applies
        it, no person approved its content: review of #6082). The draft is
        read whole and compared with the fingerprint the card names: a change
        since, or a card naming none, applies nothing.
        """
        if draft_card_fn is None:
            return None
        from .draft_fingerprint import disclosed, mismatch

        shown = await draft_card_fn(did)
        if shown is None:
            return None
        content, err = await _draft_content(did)
        if err:
            return f"Error: draft `{did}` was not validated: {err}. Nothing was changed."
        why = mismatch(disclosed(shown), content)
        if why is None:
            return None
        return (
            f"Error: draft `{did}` was not validated: {why}. A person approved what the card showed, "
            "not this content. Nothing was changed. Rewrite the draft's approval card from the draft "
            "as it is now (every container and rule set below, what was added since) with needs_human "
            "true, so a person decides again:\n" + "\n".join(content.lines())
        )

    # ── Labels (read: always; create: only with the Live writes setting on) ─

    async def list_opencti_labels(search: str = "", limit: int = 50, after: str = "") -> str:
        """List the labels OpenCTI holds: id, value and color, paginated."""
        first = max(1, min(int(limit or 50), 500))
        variables: dict[str, Any] = {"first": first}
        if (search or "").strip():
            variables["search"] = search.strip()
        if (after or "").strip():
            variables["after"] = after.strip()
        async with _client(headers, timeout=30) as client:
            data, err = await _graphql(client, base_url, headers, _LABELS_LIST_QUERY, variables, live=True)
        if err:
            return err
        block = data.get("labels") or {}
        nodes = [e.get("node") or {} for e in block.get("edges") or []]
        page = block.get("pageInfo") or {}
        total = page.get("globalCount")
        if not nodes:
            scope = f" matching '{search.strip()}'" if (search or "").strip() else ""
            return f"No label{scope} in OpenCTI."
        head = f"{len(nodes)} label(s)" + (f" of {total}" if total is not None else "") + ":"
        lines = [head]
        for node in nodes:
            lines.append(f"- {node.get('value')} (id: `{node.get('id')}`, color: {node.get('color') or 'none'})")
        if page.get("hasNextPage") and page.get("endCursor"):
            lines.append(f"More labels: call again with after=`{page['endCursor']}`.")
        return "\n".join(lines)

    executor.register("list_opencti_labels", list_opencti_labels)

    # A label is written outside any draft (OpenCTI's Settings > Labels):
    # registered with the setting on only. Off, a label is added through the
    # draft path (add_opencti_label).
    async def create_opencti_label(value: str, color: str = "") -> str:
        """Create a label in OpenCTI, or return the one it already holds.

        A label is platform configuration, not knowledge: it is written to the
        live graph, never into a draft, as OpenCTI's Settings > Labels does.
        Idempotent: a label with the same normalised value (OpenCTI's own
        identity, ``_label_identity``) is returned unchanged.
        """
        label_value = str(value or "").strip(_JS_TRIM_CHARS)
        if not label_value:
            return "Error: `value` is required."
        label_color = str(color or "").strip()
        if label_color and not _LABEL_COLOR_RE.match(label_color):
            return f"Error: color '{label_color}' is not a hex color such as #ff8800. Nothing was created."
        async with _client(headers, timeout=30) as client:
            existing, _edges_seen, err = await _find_label(client, base_url, headers, label_value, live=True)
            if err:
                return err
            if existing:
                return (
                    f"Label '{existing.get('value')}' already exists "
                    f"(id: `{existing.get('id')}`, color: {existing.get('color') or 'none'}); "
                    "nothing was created."
                )
            label_input: dict[str, Any] = {"value": label_value}
            if label_color:
                label_input["color"] = label_color
            data, err = await _graphql(
                client,
                base_url,
                headers,
                _LABEL_CREATE_MUTATION,
                {"input": label_input},
                live=True,
            )
        if err:
            return err
        created = data.get("labelAdd") or {}
        if not created.get("id"):
            return f"Error: OpenCTI returned no label for '{label_value}'."
        return (
            f"✅ Label '{created.get('value') or label_value}' created in the live "
            f"graph (id: `{created['id']}`, color: {created.get('color') or 'none'})."
        )

    if live_writes:
        executor.register("create_opencti_label", create_opencti_label)

    # Same rule as create_opencti_label: a label is platform configuration
    # written outside any draft, so the tool exists with the setting on only.
    async def manage_opencti_label(
        action: str, label: str, value: str = "", color: str = "", **extra_args: object
    ) -> str:
        """Update (value, color) or delete a label OpenCTI holds, named by its
        id or its value. Written to the live graph, never into a draft.
        """
        verb = str(action or "").strip().lower()
        # A field the action ignores (value or color on delete, or an undeclared one)
        # is refused by name: nothing is sent, never a silent "deleted".
        refused = _refuse_unapplied(
            verb, _LABEL_APPLIES, {"label": label, "value": value, "color": color}, dict(extra_args)
        )
        if refused:
            return refused
        if verb not in ("update", "delete"):
            return "Error: `action` is `update` or `delete`. Nothing was changed."
        ref = str(label or "").strip(_JS_TRIM_CHARS)
        if not ref:
            return "Error: `label` (the label's id or value) is required."
        new_value = str(value or "").strip(_JS_TRIM_CHARS)
        new_color = str(color or "").strip()
        if verb == "update":
            if not new_value and not new_color:
                return "Error: `update` needs a new `value`, a new `color`, or both. Nothing was changed."
            if new_color and not _LABEL_COLOR_RE.match(new_color):
                return f"Error: color '{new_color}' is not a hex color such as #ff8800. Nothing was changed."
        async with _client(headers, timeout=30) as client:
            found, err = await _resolve_label(client, base_url, headers, ref)
            if err:
                return err
            if not found:
                return (
                    f"Error: OpenCTI holds no label '{ref}'. List them with list_opencti_labels. Nothing was changed."
                )
            lid = str(found["id"])
            old = f"'{found.get('value')}' (id: `{lid}`)"
            if verb == "delete":
                _, err = await _graphql(client, base_url, headers, _LABEL_DELETE_MUTATION, {"id": lid}, live=True)
                if err:
                    return f"Error: label {old} was not deleted: {err}"
                return f"✅ Label {old} deleted; OpenCTI also removes it from the objects that carried it."
            if new_value and _label_identity(new_value) != _label_identity(str(found.get("value") or "")):
                clash, _hits, err = await _find_label(client, base_url, headers, new_value, live=True)
                if err:
                    return err
                if clash and clash.get("id") != lid:
                    return (
                        f"Error: label '{clash.get('value')}' (id: `{clash.get('id')}`) "
                        f"already holds the value '{new_value}'. Nothing was changed."
                    )
            patch_input: list[dict[str, Any]] = []
            if new_value:
                patch_input.append({"key": "value", "value": [new_value]})
            if new_color:
                patch_input.append({"key": "color", "value": [new_color]})
            data, err = await _graphql(
                client,
                base_url,
                headers,
                _LABEL_PATCH_MUTATION,
                {"id": lid, "input": patch_input},
                live=True,
            )
        if err:
            return f"Error: label {old} was not updated: {err}"
        patched = (data.get("labelEdit") or {}).get("fieldPatch") or {}
        return (
            f"✅ Label {old} updated: value '{patched.get('value') or new_value or found.get('value')}', "
            f"color {patched.get('color') or new_color or found.get('color') or 'none'}."
        )

    if live_writes:
        executor.register("manage_opencti_label", manage_opencti_label)

    async def _label_type_route(types: Any, search: str, limit: int) -> str | None:
        """Answer a ``Label`` type in the entity tools with labels, never with
        other objects: a label is no STIX core object, and the entity queries
        ignore the type and return whatever else matches.
        """
        wanted = [types] if isinstance(types, str) else list(types or [])
        names = {str(t).strip().lower() for t in wanted if str(t).strip()}
        if "label" not in names:
            return None
        if len(names) > 1:
            return (
                "Error: `Label` cannot be listed with other types: a label is "
                "not an entity. List labels with list_opencti_labels, and the "
                "other types without `Label`."
            )
        return await list_opencti_labels(search=search or "", limit=limit)

    # ── Bulk change as one OpenCTI background task (xtm-one #4531) ────
    # Registered here, before the draft gate below, so the gate wraps it like
    # the per-object writes it replaces.
    from .background_tasks import register as _register_background_tasks

    _background_task_tools = _register_background_tasks(
        base_url, headers, executor, autonomous=autonomous, hitl_approval_fn=hitl_approval_fn
    )

    # ── Draft-gate knowledge-mutation tools ────────────────────────────
    # When no opencti-draft-id header is present at turn start, wrap
    # mutation tool handlers so they block until the LLM explicitly
    # activates a draft (via use_opencti_draft or create_opencti_draft).
    # This forces the LLM to check conversation history for an existing
    # draft before creating a new one.
    # ``direct_mutations`` (platform MCP servers) skips the gate: the
    # original handlers stay registered and write to the live graph.
    #
    # The gate is installed even when a draft IS active at build time (the user
    # is viewing one in the UI): ``_graphql`` drops a draft OpenCTI rejects
    # (validated, deleted, locked), and without the gate the next
    # mutation would then write straight to the live graph.

    def _staged_line(draft: str, *, auto_created: bool, error: bool) -> str:
        """The line the draft gate adds to a gated write's result (#5450): the
        write sits in a draft, not in the live graph, and which draft it is."""
        name = _draft_names.get(draft)
        where = f'OpenCTI draft {draft} ("{name}")' if name else f"OpenCTI draft {draft}"
        if auto_created:
            where += ", auto-created for this run"
        if error:
            return (
                f"This call ran in {where}: the change may still be staged there, "
                "not applied to the live graph. Review the draft before retrying."
            )
        return f"Staged in {where}, not applied to the live graph: apply or review the draft to make it effective."

    if not _skip_gate:
        _original_handlers: dict[str, Any] = {
            tn: executor._handlers.get(tn) for tn in _DRAFT_REQUIRED_TOOLS if tn in executor._handlers
        }

        for _tool_name in _DRAFT_REQUIRED_TOOLS:
            _captured_name = _tool_name

            async def _draft_gate_wrapper(_tn: str = _captured_name, **kwargs: Any) -> str:
                auto_created = False
                # No draft active yet for this turn.
                if not headers.get("opencti-draft-id"):
                    lost = getattr(headers, "lost_draft", None)
                    if autonomous and lost:
                        # An earlier step of this run lost its draft, or the
                        # draft a resume restored was rejected (#4036): another
                        # one is never opened in its place without being asked.
                        return (
                            f"Error: not sent - the OpenCTI draft {lost} this run was "
                            "writing into is no longer usable. Create or select a "
                            "draft (create_opencti_draft), then retry."
                        )
                    if not autonomous:
                        # Interactive run: defer to the human-oriented flow
                        # (check history / ask which draft / ask for a name).
                        # A run that started in a UI draft has no
                        # ``use_opencti_draft``: its draft comes from the UI.
                        return _UI_DRAFT_UNUSABLE_MSG if _draft_id else _DRAFT_REQUIRED_MSG
                    # Autonomous run (no user to ask): self-heal by creating a
                    # draft now, then fall through to run the mutation. The
                    # draft is left open for asynchronous human validation.
                    created = await create_opencti_draft(name="")
                    if not headers.get("opencti-draft-id"):
                        # Draft creation failed — surface the error verbatim.
                        return created
                    auto_created = True
                    logger.info(
                        "OpenCTI autonomous run: auto-created draft for gated mutation %s",
                        _tn,
                    )
                # Draft is active (pre-existing or just auto-created).
                active_draft = headers.get("opencti-draft-id")
                if active_draft:
                    original = _original_handlers.get(_tn)
                    if original is None:
                        return _DRAFT_REQUIRED_MSG
                    writes_before = draft_writes(headers)
                    result = await original(**kwargs)
                    if headers.get("opencti-draft-id") != active_draft:
                        # ``_graphql`` already dropped the rejected draft (its
                        # message carries OpenCTI's own reason), or a concurrent
                        # call moved the run to another draft: leave that one.
                        return result
                    # Detect locked/deleted draft errors and provide recovery.
                    # Error-shaped results only: a successful one may well say
                    # "locked" (a label named "blocked-ips").
                    if (
                        isinstance(result, str)
                        and is_error_shaped_result(result)
                        and (
                            "locked" in result.lower()
                            or "DRAFT_LOCKED" in result
                            or "Could not find draft" in result
                            or "draft workspace" in result.lower()
                            or "not in an open state" in result.lower()
                        )
                    ):
                        headers.pop("opencti-draft-id", None)
                        if active_draft == _draft_id:
                            return _UI_DRAFT_UNUSABLE_MSG
                        return (
                            "❌ The current draft is no longer usable "
                            "(it may be locked, validated, or deleted). "
                            "Call `create_opencti_draft` to create a new draft, "
                            "then retry this action."
                        )
                    if isinstance(result, str) and draft_writes(headers) > writes_before:
                        # Say where the write landed, success or error (#5450):
                        # a bare "deleted" reads as applied to the live graph.
                        # A call that sent no mutation (a lookup error, a
                        # refusal before any write) staged nothing: no line.
                        line = _staged_line(
                            active_draft,
                            auto_created=auto_created,
                            error=is_error_shaped_result(result),
                        )
                        return f"{result.rstrip()}\n\n{line}"
                    return result
                return _DRAFT_REQUIRED_MSG

            if _original_handlers.get(_tool_name) is not None:
                # Expose the real handler's signature (``inspect.signature``
                # follows ``__wrapped__``), so the executor keeps filtering
                # hallucinated arguments and injecting a file context exactly
                # as for the unwrapped tool.
                _draft_gate_wrapper.__wrapped__ = _original_handlers[_tool_name]  # type: ignore[attr-defined]
            executor.register(_tool_name, _draft_gate_wrapper)

    # ── Tool definitions ──────────────────────────────────────────────

    _draft_suffix = (
        " NOTE: knowledge changes are staged in an OpenCTI draft for human review, and "
        "no draft is active yet. Do NOT reuse or pick an existing draft on your own - "
        "enriching a draft the user did not intend must be avoided (creating a new one "
        "is fine once no draft exists, see below). "
        "First discover existing drafts: check the conversation history for draft IDs "
        "from earlier `create_opencti_draft` calls, and call `list_opencti_drafts`. "
        "If one or more drafts already exist, ASK the user whether to reuse one "
        "(present the list when there are several) or create a new one - never pick a "
        "draft yourself. Create a new draft (`create_opencti_draft`) only when the user "
        "asks for one OR no drafts exist yet; you may give it a short descriptive name "
        "yourself (no need to ask the user for the name). Activate the chosen draft with "
        "`use_opencti_draft`, then retry this tool."
    )

    # Draft-gate messaging is execution-context aware. Interactive chat keeps the
    # human-oriented flow (surface existing drafts, ask for a name). Autonomous
    # runs (assignments) are told a draft is auto-managed so they just proceed —
    # never stalling on a question to a user that isn't there.
    if autonomous:
        _gate_suffix = (
            " Note: you are running autonomously with no interactive user. A "
            "draft workspace is created automatically for your changes the moment "
            "you call this tool — just call it directly and proceed. Do NOT ask "
            "anyone and do NOT wait for confirmation."
        )
        _create_draft_desc = (
            "Create a new draft workspace in OpenCTI. All subsequent "
            "knowledge-mutation calls (create, update, delete) are scoped to it "
            "for later human review/validation. You are running autonomously: a "
            "draft is auto-created on the first mutation, so you normally do NOT "
            "need to call this. If you do, the name is optional (auto-generated "
            "when omitted) — never wait for user input."
        )
        _create_draft_name_desc = "Optional name for the draft workspace. Auto-generated when omitted."
        _create_draft_required: list[str] = []
    else:
        _gate_suffix = _draft_suffix
        _create_draft_desc = (
            "Create a new draft workspace in OpenCTI. All subsequent "
            "knowledge-mutation calls (create, update, delete entities/"
            "relationships) will be scoped to this draft. The user can "
            "then review and validate the changes before applying them. "
            "IMPORTANT: Before calling this tool, you MUST ask the user "
            "what name they want for the draft. Do NOT use a default name "
            "without asking first."
        )
        _create_draft_name_desc = (
            "Name for the draft workspace. MUST be provided by the user — ask them before calling this tool."
        )
        _create_draft_required = ["name"]

    _tools = [
        ToolDefinition(
            name="create_opencti_draft",
            effects=Effects.DRAFTS,
            priority=0,
            description=_create_draft_desc,
            input_schema={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": _create_draft_name_desc,
                    },
                },
                "required": _create_draft_required,
            },
            source="integration:opencti",
        ),
    ]

    # Only expose use_opencti_draft when user is NOT already in a draft
    if not _draft_id:
        _tools.append(
            ToolDefinition(
                name="use_opencti_draft",
                effects=Effects.MARKS,
                priority=0,
                description=(
                    "Select a draft to work in (only needed when the user is NOT "
                    "viewing a draft in the UI). Call this with a draft ID from "
                    "conversation history to direct mutations to that draft."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "draft_id": {
                            "type": "string",
                            "description": "The ID of the draft to activate (UUID from a previous create_opencti_draft call).",
                        },
                    },
                    "required": ["draft_id"],
                },
                source="integration:opencti",
            ),
        )

    # Always available — lets the agent resolve draft IDs to names
    _tools.append(
        ToolDefinition(
            name="get_opencti_draft_info",
            effects=Effects.READ,
            priority=0,
            description=(
                "Get the name and link of a draft workspace. "
                "Call this to know the name of the current or any draft. "
                "If no draft_id is provided, returns info about the active draft. "
                "with_content: also every container, counts by type, rules and the draft "
                "fingerprint an approval card must name."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "draft_id": {
                        "type": "string",
                        "description": "Draft ID to look up (optional — defaults to the currently active draft).",
                    },
                    "with_content": {"type": "boolean", "description": "Read what the draft holds too."},
                },
                "required": [],
            },
            source="integration:opencti",
        ),
    )

    # Always available — lets the agent list open drafts
    _tools.append(
        ToolDefinition(
            name="list_opencti_drafts",
            effects=Effects.READ,
            priority=0,
            description=(
                "List draft workspaces with id, name, status, creator and creation date, "
                "newest first. Open drafts by default (to pick one instead of creating a "
                "new one); status validated or all finds a validated draft to delete."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "status": {
                        "type": "string",
                        "enum": list(_DRAFT_LIST_STATUSES),
                        "description": "Draft status to list (default open).",
                    },
                    "search": {
                        "type": "string",
                        "description": "Text the draft name must match (optional).",
                    },
                },
                "required": [],
            },
            source="integration:opencti",
        ),
    )
    _tools.append(
        ToolDefinition(
            name="check_opencti_draft_markings",
            effects=Effects.READ,
            priority=0,
            description=(
                "Read-only: list the marking downgrades a draft introduces: an object marked lower "
                "than an object it references (relationship ends, container members, derived-from or "
                "related-to targets), and what to correct. Mismatches that predate the draft are named "
                "apart, nothing to raise; so is each existing object whose marking the draft raises. "
                "Run it before asking anyone to validate a draft."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "draft_id": {"type": "string", "description": "Draft id to check."},
                },
                "required": ["draft_id"],
            },
            source="integration:opencti",
        ),
    )
    _tools.append(
        ToolDefinition(
            name="delete_opencti_draft",
            effects=Effects.UNMARKS,
            priority=0,
            description=(
                "Delete an OpenCTI draft workspace and everything staged in it. "
                + (
                    "Allowed on any draft. "
                    if live_writes
                    else "Allowed on a draft created in this run, or the draft holding a case's "
                    "recorded threat package that a refused review discards. "
                    if gated_draft_validation
                    else "Allowed on a draft created in this run (create_opencti_draft). "
                )
                + "Open or validated drafts alike. Answers the draft's name and status "
                "and confirms it no longer exists."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "draft_id": {"type": "string", "description": "The draft's id."},
                },
                "required": ["draft_id"],
            },
            source="integration:opencti",
        )
    )
    if _offer_apply:
        _tools.append(
            ToolDefinition(
                name="apply_opencti_draft",
                effects=Effects.CHANGES,
                priority=0,
                description=(
                    "Validate (apply) an open OpenCTI draft workspace: its staged "
                    "changes are written to the live graph, with no further review. "
                    + (
                        "Offered because this integration allows live writes. "
                        if live_writes
                        else "A gate of this fleet decides it: the call waits for its approval "
                        "unless the fleet's level lets it run. "
                    )
                    + "Answers the draft's name and its final status."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "draft_id": {"type": "string", "description": "The draft's id."},
                    },
                    "required": ["draft_id"],
                },
                source="integration:opencti",
            )
        )
    _tools += [
        ToolDefinition(
            name="list_opencti_labels",
            effects=Effects.READ,
            priority=0,
            description=(
                "List the labels OpenCTI holds (Settings > Labels): id, value and "
                "color, filtered by a search text, paginated with `after`. Use it, "
                "not the entity tools, to find labels."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "search": {"type": "string", "description": "Text the label value contains."},
                    "limit": {"type": "integer", "description": "Labels per page (default 50, at most 500)."},
                    "after": {"type": "string", "description": "The cursor the previous page named."},
                },
                "required": [],
            },
            source="integration:opencti",
        ),
    ]
    if live_writes:
        _tools.append(
            ToolDefinition(
                name="create_opencti_label",
                effects=Effects.ADDS,
                priority=0,
                description=(
                    "Create a label in OpenCTI (platform configuration, written to the "
                    "live graph, never into a draft), or return the existing one when "
                    "OpenCTI already holds the same normalised value. Needs the "
                    "SETTINGS_SETLABELS capability. To tag an entity, use "
                    "add_opencti_label."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "value": {"type": "string", "description": "The label's value."},
                        "color": {"type": "string", "description": "Hex color such as #ff8800 (optional)."},
                    },
                    "required": ["value"],
                },
                source="integration:opencti",
            )
        )
        _tools.append(
            ToolDefinition(
                name="manage_opencti_label",
                effects=Effects.CHANGES,
                priority=0,
                description=(
                    "Update a label's value and/or color, or delete the label, in OpenCTI "
                    "(Settings > Labels; live graph, never a draft). Needs SETTINGS_SETLABELS. "
                    "A deleted label leaves every object that carried it."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["update", "delete"]},
                        "label": {"type": "string", "description": "The label's id or current value."},
                        "value": {"type": "string", "description": "update: the new value."},
                        "color": {"type": "string", "description": "update: the new hex color such as #ff8800."},
                    },
                    "required": ["action", "label"],
                },
                source="integration:opencti",
            )
        )

    _tools += [
        ToolDefinition(
            name="validate_nlq_filter",
            effects=Effects.READ,
            priority=0,
            description="Validate NLQ filter",
            input_schema={
                "type": "object",
                "properties": {
                    "filter_str": {
                        "type": "string",
                        "description": "NLQ filter in string format. A workflow_id status name or Status id becomes its template id.",
                    },
                },
                "required": ["filter_str"],
            },
            source="integration:opencti",
        ),
        # 1. Search
        ToolDefinition(
            name="search_opencti",
            effects=Effects.READ,
            priority=0,
            description=(
                "Search for entities in OpenCTI by keyword. Returns STIX domain objects "
                "(threat actors, malware, indicators, reports, incidents, etc.) and "
                "STIX cyber observables (IPs, domains, URLs, hashes, etc.), best match "
                "first. Use 'types' to filter by entity type." + _ENTITY_LISTING_CUT_NOTE
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "search": {
                        "type": "string",
                        "description": "Search keyword (e.g. APT29, ransomware, 192.168.1.1, CVE-2024-1234)",
                    },
                    "types": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Filter by STIX entity types (optional). Examples: "
                            "Threat-Actor, Malware, Indicator, Report, Incident, "
                            "Campaign, Vulnerability, Intrusion-Set, Tool, "
                            "Attack-Pattern, Infrastructure, IPv4-Addr, Domain-Name, Url"
                        ),
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max results (default 10, max 50)",
                        "default": 10,
                    },
                },
                "required": ["search"],
            },
            source="integration:opencti",
        ),
        # 2. Get entity
        ToolDefinition(
            name="get_opencti_entity",
            effects=Effects.READ,
            priority=0,
            description=(
                "Get full details of a specific entity by its OpenCTI ID or STIX ID. "
                "Returns comprehensive information including the whole description "
                "and content (the listings cut long ones), labels, "
                "markings, author, external references, and type-specific fields."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "entity_id": {
                        "type": "string",
                        "description": "The entity's OpenCTI internal ID or STIX ID (e.g. indicator--...)",
                    },
                },
                "required": ["entity_id"],
            },
            source="integration:opencti",
        ),
        # 3. Get relationship
        ToolDefinition(
            name="get_opencti_relationship",
            effects=Effects.READ,
            description=(
                "Get full details of a specific STIX core relationship by its OpenCTI ID "
                "or STIX ID. Returns the relationship type, source and target entities, "
                "description (in full), confidence, time range, labels, markings, and author."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "relationship_id": {
                        "type": "string",
                        "description": "The relationship's OpenCTI internal ID or STIX ID (e.g. relationship--...)",
                    },
                },
                "required": ["relationship_id"],
            },
            source="integration:opencti",
            priority=1,
        ),
        # 4. List entities (SDOs)
        ToolDefinition(
            name="list_opencti_entities",
            effects=Effects.READ,
            answers_data=True,
            priority=0,
            description=(
                "List STIX domain objects from OpenCTI with optional type filter, search, "
                "and ordering. Use this to browse threat actors, malware, indicators, "
                "reports, incidents, campaigns, vulnerabilities, etc." + _ENTITY_LISTING_CUT_NOTE
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "types": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Filter by entity types (optional). Examples: "
                            "Threat-Actor, Malware, Indicator, Report, Incident, "
                            "Campaign, Vulnerability, Intrusion-Set, Tool, "
                            "Attack-Pattern, Infrastructure, Note, Opinion, "
                            "Course-Of-Action, Grouping, Observed-Data"
                        ),
                    },
                    "search": {
                        "type": "string",
                        "description": "Search keyword (optional)",
                        "default": "",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max results (default 15, max 50)",
                        "default": 15,
                    },
                    "order_by": {
                        "type": "string",
                        "description": (
                            "A StixDomainObjectsOrdering key, e.g. created_at, updated_at, created, modified, "
                            "name, confidence, published, _score. Default: _score (relevance, best match first) "
                            "with a search, created_at otherwise. An invalid one is answered with all keys."
                        ),
                    },
                    "order_mode": {
                        "type": "string",
                        "enum": ["asc", "desc"],
                        "description": "Sort order (default: desc)",
                        "default": "desc",
                    },
                    "filters": {
                        "type": "string",
                        "description": (
                            "OpenCTI FilterGroup as JSON string (optional). Use OpenCTI filter keys "
                            "(labels are objectLabel, author is createdBy, status is workflow_id: a status template id "
                            "from list_opencti_subtypes or a status name, resolved for 'types'); "
                            "keys OpenCTI rejects are listed in the error, so correct them and retry. "
                            'Example: {"mode":"and","filters":[{"key":"confidence","values":["80"],"operator":"gte"}],"filterGroups":[]}'
                        ),
                        "default": "",
                    },
                },
                "required": [],
            },
            source="integration:opencti",
        ),
        # 5. List observables (SCOs)
        ToolDefinition(
            name="list_opencti_observables",
            effects=Effects.READ,
            priority=2,
            description=(
                "List STIX cyber observables from OpenCTI with optional type filter and search. "
                "Use this to browse IP addresses, domains, URLs, file hashes, etc. "
                "Optionally create a report from the results." + _ENTITY_LISTING_CUT_NOTE
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "types": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Filter by observable types (optional). Examples: "
                            "IPv4-Addr, IPv6-Addr, Domain-Name, Url, Email-Addr, "
                            "StixFile, Hostname, Mac-Addr, User-Agent, Artifact, "
                            "Process, Software, Autonomous-System, X509-Certificate"
                        ),
                    },
                    "search": {
                        "type": "string",
                        "description": "Search keyword (optional)",
                        "default": "",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max results (default 15, max 50)",
                        "default": 15,
                    },
                    "order_by": {
                        "type": "string",
                        "description": (
                            "Sort key: entity_type, created_at, updated_at, observable_value (value), "
                            "objectMarking, createdBy, creator, _score. Default: _score (relevance, best "
                            "match first) with a search, created_at otherwise."
                        ),
                    },
                    "order_mode": {
                        "type": "string",
                        "enum": ["asc", "desc"],
                        "default": "desc",
                    },
                },
                "required": [],
            },
            source="integration:opencti",
        ),
        # 6. List relationships
        ToolDefinition(
            name="list_opencti_relationships",
            effects=Effects.READ,
            answers_data=True,
            description=(
                "List or count STIX core relationships, of one entity or platform-wide by filters "
                "(e.g. 'indicates', 'uses', 'targets'). Returns source and target, type, confidence; "
                "pages with 'after'." + _RELATIONSHIP_LISTING_CUT_NOTE
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "entity_id": {
                        "type": "string",
                        "description": "An entity's OpenCTI ID (optional): its relationships only",
                    },
                    "relationship_type": {
                        "type": "string",
                        "description": (
                            "Filter by relationship type (optional). Examples: "
                            "indicates, uses, targets, attributed-to, related-to, "
                            "mitigates, delivers, exploits, drops, communicates-with, "
                            "based-on, variant-of, part-of, located-at"
                        ),
                        "default": "",
                    },
                    "from_types": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Filter source entity types (optional)",
                    },
                    "to_types": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Filter target entity types (optional)",
                    },
                    "limit": {"type": "integer", "default": 20},
                    "relationship_types": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Several relationship types (optional)",
                    },
                    "filters": {
                        "type": "string",
                        "description": (
                            "OpenCTI FilterGroup as JSON string (optional), e.g. on creator_id, start_time; "
                            "rejected keys are named in the error"
                        ),
                        "default": "",
                    },
                    "order_by": {
                        "type": "string",
                        "description": "A StixCoreRelationshipsOrdering key (default created_at)",
                    },
                    "order_mode": {"type": "string", "enum": ["asc", "desc"], "default": "desc"},
                    "after": {"type": "string", "description": "Cursor of the next page", "default": ""},
                    "count_only": {
                        "type": "boolean",
                        "description": "Answer the total only, no relationships",
                        "default": False,
                    },
                },
                "required": [],
            },
            source="integration:opencti",
            priority=1,
        ),
        # 7. Create relationship
        ToolDefinition(
            name="create_opencti_relationship",
            effects=Effects.ADDS,
            priority=0,
            description=(
                "Create a STIX core relationship between two entities in OpenCTI. "
                "The relationship connects a source entity (from) to a target entity (to) "
                "with a specific relationship type (e.g. 'indicates', 'uses', 'targets')." + _READ_FIELDS_FIRST
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "from_id": {
                        "type": "string",
                        "description": "Source entity OpenCTI ID",
                    },
                    "to_id": {
                        "type": "string",
                        "description": "Target entity OpenCTI ID",
                    },
                    "relationship_type": {
                        "type": "string",
                        "description": (
                            "Relationship type. Examples: indicates, uses, targets, "
                            "attributed-to, related-to, mitigates, delivers, exploits, "
                            "drops, communicates-with, based-on, variant-of, part-of"
                        ),
                    },
                    "description": {
                        "type": "string",
                        "description": "Relationship description (optional)",
                        "default": "",
                    },
                    "confidence": {
                        "type": "integer",
                        "description": "Confidence level 0-100 (optional)",
                    },
                    "start_time": {
                        "type": "string",
                        "description": "Start time ISO 8601 (optional)",
                        "default": "",
                    },
                    "stop_time": {
                        "type": "string",
                        "description": "Stop time ISO 8601 (optional)",
                        "default": "",
                    },
                    "kill_chain_phases": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Kill chain phase IDs to attach (optional).",
                    },
                    **_STIX_METADATA_PROPS,
                    **_SCHEMA_ATTRIBUTES_PROPS,
                },
                "required": ["from_id", "to_id", "relationship_type"],
            },
            source="integration:opencti",
        ),
        # 8. Create observable
        ToolDefinition(
            name="create_opencti_observable",
            effects=Effects.ADDS,
            description=(
                "Create a STIX cyber observable (IOC) in OpenCTI. Supports common "
                "observable types like IP addresses, domains, URLs, file hashes, etc. "
                "Optionally creates an associated indicator."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "type": {
                        "type": "string",
                        "description": ("Observable type. Supported: " + ", ".join(sorted(_OBSERVABLE_TYPES.keys()))),
                    },
                    "value": {
                        "type": "string",
                        "description": "The observable value (e.g. IP address, domain name, URL, file name)",
                    },
                    "x_opencti_score": {
                        "type": "integer",
                        "description": "Score 0-100 (optional)",
                    },
                    "x_opencti_description": {
                        "type": "string",
                        "description": "Description (optional)",
                        "default": "",
                    },
                    "create_indicator": {
                        "type": "boolean",
                        "description": "Also create a STIX indicator for this observable (default: false)",
                        "default": False,
                    },
                    **_STIX_METADATA_PROPS,
                },
                "required": ["type", "value"],
            },
            source="integration:opencti",
            priority=1,
        ),
        # 9. Create note
        ToolDefinition(
            name="create_opencti_note",
            effects=Effects.ADDS,
            description=(
                "Create an analyst note in OpenCTI attached to one or more entities. "
                "Use this to annotate findings, add context, or record analysis results. "
                "Markdown is supported in the content field." + _READ_FIELDS_FIRST
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "content": {
                        "type": "string",
                        "description": "Note content (Markdown supported)",
                    },
                    "object_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of entity IDs to attach the note to",
                    },
                    "attribute_abstract": {
                        "type": "string",
                        "description": "Short abstract/summary (optional, auto-generated from content if omitted)",
                        "default": "",
                    },
                    "note_types": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Note type(s): internal-note, external, assessment (default: internal-note)",
                    },
                    "confidence": {
                        "type": "integer",
                        "description": "Confidence level 0-100 (optional)",
                    },
                    **_STIX_METADATA_PROPS,
                    **_SCHEMA_ATTRIBUTES_PROPS,
                },
                "required": ["content", "object_ids"],
            },
            source="integration:opencti",
            priority=1,
        ),
        # 10. Update SDO field
        ToolDefinition(
            name="update_opencti_field",
            effects=Effects.CHANGES,
            description=(
                "Update a field on a STIX domain object in OpenCTI. Use this to change "
                "name, description, confidence, aliases, severity, and other fields. "
                "The value is always passed as a string or array of strings." + _CUSTOM_FIELD_EDIT_NOTE
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "entity_id": {
                        "type": "string",
                        "description": "The entity's OpenCTI ID",
                    },
                    "key": {
                        "type": "string",
                        "description": (
                            "Field name to update. Examples: name, description, confidence, "
                            "aliases, severity, x_opencti_score, revoked, first_seen, last_seen"
                        ),
                    },
                    "value": {
                        "description": "New value (string or array of strings)",
                        "oneOf": [
                            {"type": "string"},
                            {"type": "array", "items": {"type": "string"}},
                        ],
                    },
                    "edits": _FIELD_EDITS_PROP,
                },
                "required": ["entity_id", "key"],
            },
            source="integration:opencti",
            priority=1,
        ),
        # 11. Update relationship field
        ToolDefinition(
            name="update_opencti_relationship_field",
            effects=Effects.CHANGES,
            description=(
                "Update a field on a STIX core relationship in OpenCTI. Use this to "
                "change description, confidence, start_time, stop_time, etc." + _CUSTOM_FIELD_EDIT_NOTE
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "relationship_id": {
                        "type": "string",
                        "description": "The relationship's OpenCTI ID",
                    },
                    "key": {
                        "type": "string",
                        "description": "Field name. Examples: description, confidence, start_time, stop_time, revoked",
                    },
                    "value": {
                        "description": "New value (string or array of strings)",
                        "oneOf": [
                            {"type": "string"},
                            {"type": "array", "items": {"type": "string"}},
                        ],
                    },
                    "edits": _FIELD_EDITS_PROP,
                },
                "required": ["relationship_id", "key"],
            },
            source="integration:opencti",
            priority=1,
        ),
        # 12. Delete entity
        ToolDefinition(
            name="delete_opencti_entity",
            effects=Effects.DELETES,
            description=(
                "Delete any STIX core object (domain object or cyber observable) "
                "from OpenCTI by its ID. This is permanent and cannot be undone."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "entity_id": {
                        "type": "string",
                        "description": "The entity's OpenCTI ID to delete",
                    },
                },
                "required": ["entity_id"],
            },
            source="integration:opencti",
            priority=1,
        ),
        # 12b. Merge same-type entities
        ToolDefinition(
            name="merge_opencti_entities",
            effects=Effects.CHANGES,
            description=(
                "Merge two or more OpenCTI entities OF THE SAME TYPE into a "
                "single entity, to deduplicate a knowledge base - e.g. two "
                "'France' Country entities, duplicate Malware, or the same "
                "Threat Actor recorded twice. The target entity is kept; the "
                "source entities are DELETED and their aliases, relationships, "
                "container memberships and files are transferred onto the "
                "target. OpenCTI cannot stage a merge in a draft, so this "
                "applies immediately and CANNOT BE UNDONE: always "
                "show the user the exact entities you resolved and obtain their "
                "explicit approval before calling this tool. Pass IDs only - "
                "resolve duplicate candidates first with `search_opencti` or "
                "`list_opencti_entities`. Entities of different types cannot be "
                "merged (a Country cannot merge with a City), and at most "
                f"{_MERGE_MAX_PARTICIPANTS} entities in total (the target plus "
                "its sources) may be merged per call. In an autonomous run with "
                "human-in-the-loop enabled, this tool returns the exact merge "
                "plan and requires you to obtain approval via "
                "`request_human_input` before it will proceed. Requires the "
                "KNOWLEDGE_KNUPDATE_KNMERGE capability on the OpenCTI account."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "target_id": {
                        "type": "string",
                        "description": (
                            "OpenCTI ID of the entity to KEEP. Its attributes "
                            "win on conflict, so prefer the most complete or "
                            "most-connected of the duplicates."
                        ),
                    },
                    "source_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "OpenCTI IDs of the duplicate entities to merge "
                            "into the target. These are permanently deleted. "
                            "Each must have the same entity_type as the target."
                        ),
                    },
                },
                "required": ["target_id", "source_ids"],
            },
            source="integration:opencti",
            priority=1,
        ),
        # 13. Delete relationship
        ToolDefinition(
            name="delete_opencti_relationship",
            effects=Effects.DELETES,
            description=(
                "Delete a STIX core relationship from OpenCTI by its ID. This is permanent and cannot be undone."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "relationship_id": {
                        "type": "string",
                        "description": "The relationship's OpenCTI ID to delete",
                    },
                },
                "required": ["relationship_id"],
            },
            source="integration:opencti",
            priority=1,
        ),
        # 14. Add label
        ToolDefinition(
            name="add_opencti_label",
            effects=Effects.DRAFTS,
            priority=2,
            description=(
                "Add a label to an entity, observable, relationship or sighting in "
                "OpenCTI and return the full updated entity or relationship. Creates "
                "the label automatically if it doesn't exist yet. "
                "Use labels for categorization "
                "(e.g. 'reviewed', 'high-priority', 'false-positive', 'apt')."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "entity_id": {
                        "type": "string",
                        "description": ("OpenCTI ID of the entity, observable, relationship or sighting"),
                    },
                    "label_name": {
                        "type": "string",
                        "description": "Label name (e.g. 'reviewed', 'high-priority')",
                    },
                },
                "required": ["entity_id", "label_name"],
            },
            source="integration:opencti",
        ),
        # 15. Remove label
        ToolDefinition(
            name="remove_opencti_label",
            effects=Effects.UNMARKS,
            priority=2,
            description=("Remove a label from an entity, observable, relationship or sighting in OpenCTI."),
            input_schema={
                "type": "object",
                "properties": {
                    "entity_id": {
                        "type": "string",
                        "description": ("OpenCTI ID of the entity, observable, relationship or sighting"),
                    },
                    "label_name": {
                        "type": "string",
                        "description": "Label name to remove",
                    },
                },
                "required": ["entity_id", "label_name"],
            },
            source="integration:opencti",
        ),
        # 16. Add marking
        ToolDefinition(
            name="add_opencti_marking",
            effects=Effects.ADDS,
            priority=2,
            description=(
                "Add a marking definition (TLP, PAP, etc.) to an entity, observable, "
                "relationship or sighting in OpenCTI. "
                "Takes the marking definition's internal id, its STIX id or its name (TLP:CLEAR); "
                "list_opencti_markings lists them."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "entity_id": {
                        "type": "string",
                        "description": ("OpenCTI ID of the entity, observable, relationship or sighting"),
                    },
                    "marking_definition_id": {
                        "type": "string",
                        "description": "The marking definition's OpenCTI ID",
                    },
                },
                "required": ["entity_id", "marking_definition_id"],
            },
            source="integration:opencti",
        ),
        # 17. Remove marking
        ToolDefinition(
            name="remove_opencti_marking",
            effects=Effects.REMOVES,
            priority=2,
            description=(
                "Remove a marking definition from an entity, observable, relationship or sighting in OpenCTI."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "entity_id": {
                        "type": "string",
                        "description": ("OpenCTI ID of the entity, observable, relationship or sighting"),
                    },
                    "marking_definition_id": {
                        "type": "string",
                        "description": "The marking definition's OpenCTI ID",
                    },
                },
                "required": ["entity_id", "marking_definition_id"],
            },
            source="integration:opencti",
        ),
        # 18. Get container full
        ToolDefinition(
            name="get_opencti_container_full",
            effects=Effects.READ,
            answers_data=True,
            priority=0,
            # Names the file tool only on a surface that offers it:
            # the loop and the MCP servers resolve it against their tools.
            description=_container_full_description(False),
            describe_for_surface=lambda surface: _container_full_description(_offers_file_download(surface)),
            input_schema={
                "type": "object",
                "properties": {
                    "container_id": {
                        "type": "string",
                        "description": (
                            "The OpenCTI ID or STIX ID of the container (Report, Grouping, Note, Case, etc.)"
                        ),
                    },
                    "limit": {
                        "type": "integer",
                        "description": (
                            "Max objects to return (default 200, max 1000). "
                            "Start with small limits and increase only if needed."
                        ),
                        "default": 200,
                    },
                    "after": {
                        "type": "string",
                        "description": "Cursor of the next page, as the previous answer names it.",
                    },
                    "types": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": 'Only the objects of these types, e.g. ["Indicator"].',
                    },
                    "compact": {
                        "type": "boolean",
                        "description": "Leave out object descriptions (type, name, ID only).",
                        "default": False,
                    },
                    "view": {
                        "type": "string",
                        "enum": list(_CONTAINER_VIEWS),
                        "description": "In a draft: draft (default), live (this call only), or both to compare.",
                    },
                },
                "required": ["container_id"],
            },
            source="integration:opencti",
        ),
        # 19bis. Write collected indicators server side (#2686)
        ToolDefinition(
            name="create_opencti_indicators_from_collected",
            effects=Effects.ADDS,
            priority=0,
            description=(
                "Write one indicator per item of a collect_task_results list, verbatim, "
                "in one call: the platform reads the collected list output_key names (e.g. $collected.rules) server side, so "
                "no item text is typed. mode 'create' creates one indicator per item "
                "(name, description, pattern taken from the item); mode 'update' patches "
                "the rule(s) derived from each item's match_field ids (default "
                "source_indicator_ids), to repair a draft. Markings: object_marking, else "
                "the markings of container_id, raised per type to the strictest marking of the item's sources "
                "and indicates_ids (never lowered; the raise and a rule stricter than container_id are reported). "
                "Each written indicator is linked derived-from its "
                "item's source_indicator_ids and indicates every indicates_ids entity plus its item's own "
                "indicates_ids (update mode "
                "adds only missing links). Answers per item: index, id, created / "
                "updated / unchanged / failed with the reason, the pattern's sha256 prefix and the "
                "links created / failed, then the relationship ids to add to the container."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "output_key": {
                        "type": "string",
                        "description": "The collected list to write, e.g. 'rules' for $collected.rules.",
                        # The loop fills ``items`` from the collected list output_key names (e.g. $collected.rules).
                        "x-collected-items": "items",
                    },
                    "pattern_type": {
                        "type": "string",
                        "description": "Pattern language for every item (else the item's pattern_type).",
                        "default": "",
                    },
                    "confidence": {
                        "type": "integer",
                        "description": "Confidence 0-100; an item's confidence wins. Unset: min of the item's source_indicator_ids.",
                    },
                    "x_opencti_score": {"type": "integer", "description": "OpenCTI score 0-100."},
                    "x_opencti_detection": {"type": "boolean", "description": "Flag as detection rules."},
                    "x_opencti_main_observable_type": {
                        "type": "string",
                        "description": "Main observable type; an item's main_observable_type wins, untyped items of a typed non-STIX list stay unset.",
                        "default": "",
                    },
                    "mode": {"type": "string", "enum": ["create", "update"], "default": "create"},
                    "match_field": {
                        "type": "string",
                        "description": "update mode: the item key naming the indicator id(s) to patch.",
                        "default": "source_indicator_ids",
                    },
                    "field_map": {
                        "type": "object",
                        "additionalProperties": {"type": "string"},
                        "description": "Indicator field -> item key, when the item names it otherwise (unmapped: rule_name / converted_rule are read for name / pattern).",
                    },
                    "object_marking": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Markings for every item: id, STIX id or name (TLP:CLEAR).",
                    },
                    "container_id": {
                        "type": "string",
                        "description": "Inherit this container's markings when object_marking is empty.",
                        "default": "",
                    },
                    "indicates_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Threat entity ids every rule indicates, plus its item's own indicates_ids.",
                    },
                    "link_sources": {
                        "type": "boolean",
                        "description": "Write the provenance links (default true).",
                        "default": True,
                    },
                },
                "required": ["output_key"],
            },
            source="integration:opencti",
        ),
        # 19. Create indicator
        ToolDefinition(
            name="create_opencti_indicator",
            effects=Effects.ADDS,
            priority=0,
            description=(
                "Create an indicator in OpenCTI. Supports any pattern language via "
                "pattern_type (stix [default], sigma, yara, snort, suricata, spl, "
                "eql, kql, shodan, tanium-signal, or any custom pattern_type_ov "
                "vocabulary value). For non-STIX languages supply the raw 'pattern' "
                "and set x_opencti_main_observable_type explicitly; for stix you may "
                "instead pass observable_type + observable_value (+ hash_algorithm "
                "for file hashes) to auto-generate the pattern. Set "
                "x_opencti_detection=true to flag a detection rule, link observables "
                "via based_on, attach markings/labels/author, and set "
                "create_observables=true to also create the corresponding "
                "observable(s)." + _READ_FIELDS_FIRST
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Indicator name (defaults to the pattern if omitted)",
                        "default": "",
                    },
                    "pattern": {
                        "type": "string",
                        "description": (
                            "Detection/observable pattern in the language given by "
                            "pattern_type. For stix e.g. \"[ipv4-addr:value = '1.2.3.4']\" "
                            "or \"[file:hashes.'SHA-256' = 'abc...']\"; for "
                            "kql/sigma/yara/spl/etc. the raw rule text. If omitted "
                            "(stix only), provide observable_type + observable_value."
                        ),
                        "default": "",
                    },
                    "pattern_type": {
                        "type": "string",
                        "description": (
                            "Pattern language: stix (default), sigma, yara, snort, "
                            "suricata, spl, eql, kql, shodan, tanium-signal, or any "
                            "value present in the platform's pattern_type_ov vocabulary."
                        ),
                        "default": "stix",
                    },
                    "pattern_version": {
                        "type": "string",
                        "description": "Optional pattern language version.",
                        "default": "",
                    },
                    "observable_type": {
                        "type": "string",
                        "description": (
                            "Observable type for STIX auto-pattern generation. Supported: "
                            + ", ".join(sorted(_STIX_PATTERN_MAP.keys()))
                        ),
                        "default": "",
                    },
                    "observable_value": {
                        "type": "string",
                        "description": "Observable value for auto-pattern generation (e.g. IP, domain, hash, URL)",
                        "default": "",
                    },
                    "hash_algorithm": {
                        "type": "string",
                        "description": "Hash algorithm when creating file hash indicators: MD5, SHA-1, SHA-256, SHA-512, SSDEEP",
                        "default": "",
                    },
                    "description": {
                        "type": "string",
                        "description": "Indicator description",
                        "default": "",
                    },
                    "confidence": {
                        "type": "integer",
                        "description": "Confidence level 0-100",
                    },
                    "x_opencti_score": {
                        "type": "integer",
                        "description": "OpenCTI score 0-100",
                    },
                    "x_opencti_main_observable_type": {
                        "type": "string",
                        "description": (
                            "Main observable type (e.g. IPv4-Addr, Domain-Name, Url, "
                            "StixFile). Auto-inferred from STIX patterns; set it "
                            "explicitly for non-STIX detections (kql, sigma, …)."
                        ),
                        "default": "",
                    },
                    "x_opencti_detection": {
                        "type": "boolean",
                        "description": "Flag the indicator as a detection rule.",
                    },
                    "indicator_types": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Indicator types: malicious-activity, anomalous-activity, benign, compromised, unknown",
                    },
                    "kill_chain_phases": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Kill chain phase IDs to attach.",
                    },
                    "valid_from": {
                        "type": "string",
                        "description": "Valid from date (ISO 8601)",
                        "default": "",
                    },
                    "valid_until": {
                        "type": "string",
                        "description": "Valid until date (ISO 8601)",
                        "default": "",
                    },
                    "revoked": {
                        "type": "boolean",
                        "description": "Mark the indicator as revoked.",
                    },
                    "based_on": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Observable IDs to link via 'based-on' at creation "
                            "(creates the indicator→observable based-on relationships)."
                        ),
                    },
                    "object_organization": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Organization IDs to restrict/share the indicator with.",
                    },
                    **_STIX_METADATA_PROPS,
                    **_SCHEMA_ATTRIBUTES_PROPS,
                    "create_observables": {
                        "type": "boolean",
                        "description": "Also create corresponding STIX observable(s) from the pattern (default: false)",
                        "default": False,
                    },
                },
                "required": [],
            },
            source="integration:opencti",
        ),
        # 20. Create container
        ToolDefinition(
            name="create_opencti_container",
            effects=Effects.ADDS,
            description=(
                "Create a container in OpenCTI: Report, Case-Incident, Case-Rfi "
                "(Request for Information), Case-Rft (Request for Takedown), or "
                "Grouping. Containers hold references to other STIX objects. "
                "Optionally pass object_ids to add entities/relationships at creation." + _READ_FIELDS_FIRST
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "container_type": {
                        "type": "string",
                        "enum": sorted(_CONTAINER_MUTATIONS.keys()),
                        "description": "Container type to create",
                    },
                    "name": {"type": "string", "description": "Container name"},
                    "description": {
                        "type": "string",
                        "description": "Description (Markdown supported)",
                        "default": "",
                    },
                    "content": {
                        "type": "string",
                        "description": "Rich content body (Markdown, optional)",
                        "default": "",
                    },
                    "published": {
                        "type": "string",
                        "description": "Publication date (ISO 8601). Required for Report.",
                        "default": "",
                    },
                    "context": {
                        "type": "string",
                        "description": (
                            "Grouping context. Required for Grouping. "
                            "Examples: suspicious-activity, malware-analysis, unspecified"
                        ),
                        "default": "",
                    },
                    "report_types": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Report types (for Report only): threat-report, internal-report, attack-pattern, tool, etc.",
                    },
                    "severity": {
                        "type": "string",
                        "description": "Severity (for Case types): low, medium, high, critical",
                        "default": "",
                    },
                    "priority": {
                        "type": "string",
                        "description": "Priority (for Case types): P1, P2, P3, P4",
                        "default": "",
                    },
                    "confidence": {
                        "type": "integer",
                        "description": "Confidence level 0-100",
                    },
                    "object_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of entity/relationship IDs to include in the container at creation",
                    },
                    "case_types": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "The case's own types, for Case types only: the RFI's "
                            "information types (Case-Rfi), the takedown types "
                            "(Case-Rft) or the response types (Case-Incident). "
                            "Values of that OpenCTI vocabulary."
                        ),
                    },
                    **_STIX_METADATA_PROPS,
                    **_SCHEMA_ATTRIBUTES_PROPS,
                },
                "required": ["container_type", "name"],
            },
            source="integration:opencti",
            priority=1,
        ),
        # 21. Create entity (SDO)
        ToolDefinition(
            name="create_opencti_entity",
            effects=Effects.ADDS,
            description=(
                "Create a STIX domain object (entity) in OpenCTI. Supports: "
                + ", ".join(sorted(_SDO_MUTATIONS.keys()))
                + ". Use this for threat actors, malware, campaigns, incidents, "
                "vulnerabilities, attack patterns, tools, intrusion sets, etc." + _READ_FIELDS_FIRST
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "type": {
                        "type": "string",
                        "enum": sorted(_SDO_MUTATIONS.keys()),
                        "description": "STIX domain object type to create",
                    },
                    "name": {"type": "string", "description": "Entity name"},
                    "description": {
                        "type": "string",
                        "description": "Description (Markdown supported)",
                        "default": "",
                    },
                    "aliases": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Alternative names / aliases (for types that support them)",
                    },
                    "confidence": {
                        "type": "integer",
                        "description": "Confidence level 0-100",
                    },
                    "first_seen": {
                        "type": "string",
                        "description": "First seen date (ISO 8601, for Campaign, Incident, Malware, etc.)",
                        "default": "",
                    },
                    "last_seen": {
                        "type": "string",
                        "description": "Last seen date (ISO 8601)",
                        "default": "",
                    },
                    "severity": {
                        "type": "string",
                        "description": "Severity (for Incident): low, medium, high, critical",
                        "default": "",
                    },
                    "objective": {
                        "type": "string",
                        "description": "Objective (for Campaign)",
                        "default": "",
                    },
                    "malware_types": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Malware types (for Malware): backdoor, ransomware, trojan, worm, dropper, etc.",
                    },
                    "is_family": {
                        "type": "boolean",
                        "description": "Whether this is a malware family (for Malware, default: true for new entries)",
                    },
                    "threat_actor_types": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Threat actor types (for Threat-Actor-*): nation-state, criminal, hacktivist, insider, etc.",
                    },
                    "tool_types": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Tool types (for Tool): exploitation, remote-access, information-gathering, etc.",
                    },
                    "infrastructure_types": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Infrastructure types (for Infrastructure): botnet, command-and-control, hosting-malware, etc.",
                    },
                    "source_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Ids of the objects the description cites or the entity derives from: "
                            "its markings are raised to the strictest of theirs, never lowered."
                        ),
                    },
                    **_STIX_METADATA_PROPS,
                    **_SCHEMA_ATTRIBUTES_PROPS,
                },
                "required": ["type", "name"],
            },
            source="integration:opencti",
            priority=1,
        ),
        # 21b. Fields of a type on this instance
        ToolDefinition(
            name="get_opencti_schema_attributes",
            effects=Effects.READ,
            answers_data=True,
            description=(
                "List the fields of one OpenCTI entity or relationship type as this "
                "instance defines them: each field's description (what to put, its "
                "format, an example), whether this instance makes it mandatory at "
                "creation, its default values, and the instance's custom fields "
                "(x_opencti_cf_...) with the custom-field keys STIX filters "
                "(playbooks, live streams, triggers) take for the type. Read it "
                "before creating an object of a type "
                "whose mandatory or custom fields you do not know, then pass the "
                "fields the create tool has no parameter for in its 'attributes'."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "entity_type": {
                        "type": "string",
                        "description": (
                            "The type, e.g. Report, Malware, Case-Incident, Indicator, "
                            "Note, or a relationship type such as uses"
                        ),
                    },
                    "mandatory_only": {
                        "type": "boolean",
                        "description": "List only the fields mandatory at creation (default: false)",
                        "default": False,
                    },
                },
                "required": ["entity_type"],
            },
            source="integration:opencti",
            priority=1,
        ),
        # 21c. Custom-field filter keys for the NLQ filter agent
        ToolDefinition(
            name="get_opencti_nlq_context",
            effects=Effects.READ,
            description=(
                "Return a natural-language OpenCTI query followed by the custom-field "
                "filter keys this OpenCTI defines (name, label, type, select values, "
                "entity types), so a filter on a custom field uses its key. The "
                "query comes back unchanged when the instance has no custom field."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "The natural-language query"},
                },
                "required": ["query"],
            },
            source="integration:opencti",
        ),
        # 22. Add to container
        ToolDefinition(
            name="add_opencti_to_container",
            effects=Effects.ADDS,
            description=(
                "Add one or more entities or relationships to an OpenCTI container "
                "(Report, Case, Grouping, Note, etc.). Pass the container ID and "
                "a list of entity/relationship IDs to add. Warns per object marked stricter than the container."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "container_id": {
                        "type": "string",
                        "description": "The container's OpenCTI ID",
                    },
                    "entity_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of entity or relationship IDs to add to the container",
                    },
                },
                "required": ["container_id", "entity_ids"],
            },
            source="integration:opencti",
            priority=1,
        ),
        # 23. Remove from container
        ToolDefinition(
            name="remove_opencti_from_container",
            effects=Effects.REMOVES,
            description=(
                "Remove one or more entities or relationships from an OpenCTI container "
                "(Report, Case, Grouping, Note, etc.). Pass the container ID and "
                "a list of entity/relationship IDs to remove."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "container_id": {
                        "type": "string",
                        "description": "The container's OpenCTI ID",
                    },
                    "entity_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of entity or relationship IDs to remove from the container",
                    },
                },
                "required": ["container_id", "entity_ids"],
            },
            source="integration:opencti",
            priority=1,
        ),
        # 24. Promote observable to indicator
        ToolDefinition(
            name="promote_opencti_observable",
            effects=Effects.ADDS,
            description=(
                "Promote an existing STIX Cyber Observable to a STIX Indicator. "
                "Reads the observable, auto-generates the STIX pattern, creates "
                "the indicator, and links them with a 'based-on' relationship. "
                "Works with IPs, domains, URLs, emails, file hashes, hostnames, "
                "and other common observable types."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "entity_id": {
                        "type": "string",
                        "description": "The observable's OpenCTI ID to promote",
                    },
                    "x_opencti_score": {
                        "type": "integer",
                        "description": "Score to assign to the new indicator (0-100)",
                    },
                    "indicator_types": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Indicator types: malicious-activity, anomalous-activity, benign, compromised, unknown",
                    },
                },
                "required": ["entity_id"],
            },
            source="integration:opencti",
            priority=1,
        ),
        # 25. Upload file to entity
        ToolDefinition(
            name="upload_opencti_file",
            effects=Effects.ADDS,
            description=(
                "Upload or attach a file to an existing OpenCTI entity. "
                "Supports any entity type (reports, incidents, indicators, "
                "observables, etc.). Use this to attach PDFs, images, CSVs, "
                "STIX bundles, or any document to an entity.\n\n"
                "Uploaded files: to attach a file the user already uploaded to "
                "this conversation AS-IS (byte-for-byte), pass source_file_id "
                "with its file_id from the Available Files list — preferred when "
                "the user attached a document/PDF/image and wants THAT file on "
                "the entity (do NOT re-author it).\n\n"
                "PDF support: to attach a real, print-ready PDF you author, set "
                "file_name ending in '.pdf' (or mime_type='application/pdf') "
                "and pass your report as Markdown or HTML in file_content — "
                "the platform renders it to a styled A4 PDF server-side before "
                "uploading. Do NOT base64-encode Markdown/HTML when targeting a "
                "PDF, and do NOT tell the user PDF generation is unsupported. "
                "Only set encoding='base64' when you already have pre-rendered "
                "binary bytes (e.g. an image or a PDF you downloaded elsewhere). "
                "Provide source_file_id OR file_content, not both."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "entity_id": {
                        "type": "string",
                        "description": "The OpenCTI entity ID to attach the file to",
                    },
                    "file_name": {
                        "type": "string",
                        "description": (
                            "File name with extension "
                            "(e.g. 'report.pdf', 'iocs.csv', 'analysis.md'). "
                            "A '.pdf' extension triggers server-side PDF "
                            "rendering of Markdown/HTML file_content. Optional "
                            "with source_file_id (defaults to the uploaded "
                            "file's own name)."
                        ),
                    },
                    "file_content": {
                        "type": "string",
                        "description": (
                            "File content — plain text (UTF-8) by default, "
                            "or base64-encoded if encoding is set to 'base64'. "
                            "For PDF output, supply Markdown or HTML text here "
                            "(the platform renders it to a real PDF via a "
                            "headless browser). Omit when using source_file_id."
                        ),
                    },
                    "source_file_id": {
                        "type": "string",
                        "description": (
                            "Attach a file the user already uploaded to this "
                            "conversation BYTE-FOR-BYTE, by its file_id (from the "
                            "Available Files list). Use this to forward an "
                            "existing PDF/document/image as-is instead of "
                            "re-authoring it. Mutually exclusive with "
                            "file_content."
                        ),
                    },
                    "encoding": {
                        "type": "string",
                        "enum": ["text", "base64"],
                        "description": (
                            "Content encoding: 'text' for UTF-8 text / Markdown "
                            "/ HTML content (default, including PDF rendering — "
                            "the backend handles the conversion), 'base64' only "
                            "for pre-rendered binary files"
                        ),
                        "default": "text",
                    },
                    "mime_type": {
                        "type": "string",
                        "description": (
                            "MIME type (e.g. 'text/csv', 'application/pdf', "
                            "'text/markdown', 'application/json'). Setting "
                            "'application/pdf' (or a '.pdf' file_name) renders "
                            "Markdown/HTML file_content to a real PDF. "
                            "Default: 'application/octet-stream'"
                        ),
                        "default": "application/octet-stream",
                    },
                    "no_trigger_import": {
                        "type": "boolean",
                        "description": (
                            "Skip triggering import connectors for this file (default: true — just attach the file)"
                        ),
                        "default": True,
                    },
                },
                # ``file_name`` / ``file_content`` are no longer hard-required:
                # the source_file_id path supplies bytes + name from the
                # uploaded file. The handler validates that exactly one content
                # source (file_content or source_file_id) is provided.
                "required": ["entity_id"],
            },
            source="integration:opencti",
            priority=1,
        ),
        # 25b. Download file from entity
        ToolDefinition(
            name="download_opencti_file",
            effects=Effects.READ,
            workspace_ingest=True,
            description=(
                "Download a file from OpenCTI by its file ID. File IDs are "
                "returned by get_opencti_container_full in the Attached Files "
                "section. For text files (CSV, JSON, XML, Markdown), returns "
                "the text content directly. For binary files (PDF, DOCX, XLSX, "
                "images), the file is attached for native analysis by the AI "
                "model — no manual text extraction needed. Use this to read "
                "the content of files attached to reports, cases, and other "
                "containers."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "file_id": {
                        "type": "string",
                        "description": (
                            "The file ID from OpenCTI (from the importFiles "
                            "field returned by get_opencti_container_full)"
                        ),
                    },
                },
                "required": ["file_id"],
            },
            source="integration:opencti",
            priority=1,
        ),
        # 25c. Delete a file attached to an entity
        ToolDefinition(
            name="delete_opencti_file",
            effects=Effects.DELETES,
            description=(
                "Delete one file attached to an OpenCTI entity, by the file ID "
                "get_opencti_container_full lists under Attached Files "
                "(import/ENTITY_TYPE/ENTITY_ID/FILE_NAME). Permanent, and never "
                "staged in a draft: OpenCTI deletes the file at once. Answers the "
                "number of files left on the entity."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "file_id": {
                        "type": "string",
                        "description": "The attached file's ID, starting with import/",
                    },
                },
                "required": ["file_id"],
            },
            source="integration:opencti",
            priority=1,
        ),
        # 26. Import dashboard
        ToolDefinition(
            name="import_opencti_dashboard",
            effects=Effects.ADDS,
            description=(
                "Import a custom dashboard into OpenCTI from a JSON "
                "configuration. Returns the new workspace/dashboard ID. "
                "Every STIX ID referenced in the widget filters is verified "
                "against the OpenCTI knowledge base first; if any "
                "referenced entity does not exist the import is rejected and "
                "the offending IDs are returned, so resolve real STIX IDs via "
                "search_opencti rather than inventing them."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "dashboard_json": {
                        "type": "string",
                        "description": (
                            "The dashboard configuration as a JSON string. "
                            "With raw_widgets=false (default), provide the "
                            "full OpenCTI export: 'type' ('dashboard'), "
                            "'openCTI_version', and a 'configuration' object "
                            "with 'name' and a base64-encoded 'manifest'. "
                            "With raw_widgets=true, provide raw widgets: "
                            "{'name': ..., 'description': ..., 'widgets': "
                            "{'ID': {...}, ...}} and the manifest is built "
                            "and base64-encoded automatically."
                        ),
                    },
                    "raw_widgets": {
                        "type": "boolean",
                        "description": (
                            "Set true when dashboard_json contains a raw "
                            "'widgets' object instead of a pre-encoded "
                            "OpenCTI export manifest. Defaults to false."
                        ),
                    },
                    "file_id": {
                        "type": "string",
                        "description": (
                            "Instead of dashboard_json: a file of the run "
                            "holding the dashboard export (attached, or "
                            "downloaded from the XTM Hub)."
                        ),
                    },
                },
                "required": [],
            },
            source="integration:opencti",
            priority=1,
        ),
        # 27. Entity time-series stats
        ToolDefinition(
            name="get_opencti_entity_stats",
            effects=Effects.READ,
            priority=0,
            description=(
                "Get time-series statistics for a STIX entity over time. "
                "Returns counts bucketed by time period (month/week/day). "
                "Use stat_type to choose what to count: "
                "'indicators' (IOCs related to the entity), "
                "'victims' (targeted identities/locations), "
                "'containers' (reports/groupings/cases mentioning the entity), "
                "'targeting' (threat entities targeting this entity — for victim entities). "
                "Useful for trend analysis, activity summaries, and forecasting."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "entity_id": {
                        "type": "string",
                        "description": "The entity's OpenCTI ID or STIX ID",
                    },
                    "stat_type": {
                        "type": "string",
                        "enum": ["indicators", "victims", "containers", "targeting"],
                        "description": (
                            "What to count: 'indicators' (IOCs), 'victims' (targeted entities), "
                            "'containers' (reports/cases), 'targeting' (threats targeting this entity)"
                        ),
                        "default": "indicators",
                    },
                    "interval": {
                        "type": "string",
                        "enum": ["month", "week", "day"],
                        "description": "Time bucket interval (default: month)",
                        "default": "month",
                    },
                    "start_date": {
                        "type": "string",
                        "description": "Start date in ISO 8601 format (default: 24 months ago)",
                        "default": "",
                    },
                    "end_date": {
                        "type": "string",
                        "description": "End date in ISO 8601 format (default: now)",
                        "default": "",
                    },
                },
                "required": ["entity_id"],
            },
            source="integration:opencti",
        ),
        # 28. Top-N related entities
        ToolDefinition(
            name="get_opencti_top_related",
            effects=Effects.READ,
            priority=0,
            description=(
                "Get top-N related entities by type for a STIX entity. "
                "Returns a ranked distribution of related entities. "
                "Use related_type to choose: "
                "'victims' (top targeted entities), 'threats' (top threat actors), "
                "'techniques' (top ATT&CK techniques used), 'malware' (top malware families). "
                "Useful for understanding an entity's relationships and patterns."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "entity_id": {
                        "type": "string",
                        "description": "The entity's OpenCTI ID or STIX ID",
                    },
                    "related_type": {
                        "type": "string",
                        "enum": ["victims", "threats", "techniques", "malware"],
                        "description": (
                            "What to rank: 'victims' (targeted entities), 'threats' (threat actors), "
                            "'techniques' (ATT&CK patterns), 'malware' (malware families)"
                        ),
                        "default": "victims",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max results to return (default 10, max 50)",
                        "default": 10,
                    },
                    "start_date": {
                        "type": "string",
                        "description": "Filter relationships from this date (ISO 8601, optional)",
                        "default": "",
                    },
                    "end_date": {
                        "type": "string",
                        "description": "Filter relationships until this date (ISO 8601, optional)",
                        "default": "",
                    },
                },
                "required": ["entity_id"],
            },
            source="integration:opencti",
        ),
        # 29. Entity audit history
        ToolDefinition(
            name="get_opencti_entity_history",
            effects=Effects.READ,
            priority=0,
            description=(
                "Get the modification history (audit log) for a STIX entity. "
                "Returns the most recent log entries showing who changed what and when, "
                "including timestamps, user names, action types (create, update, delete, merge), "
                "and context (changed fields, messages). Useful for understanding "
                "how an entity has evolved over time."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "entity_id": {
                        "type": "string",
                        "description": "The entity's OpenCTI ID or STIX ID",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max log entries to return (default 100, max 200)",
                        "default": 100,
                    },
                    "types": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": ("Filter by event types (optional). Values: create, update, delete, merge"),
                    },
                },
                "required": ["entity_id"],
            },
            source="integration:opencti",
        ),
    ]
    _tools += _background_task_tools

    # When no draft context is active, augment descriptions of
    # knowledge-mutation tools so the LLM knows they require a draft.
    # When a draft IS active (from header), the agent is forced to work
    # inside it — inform it clearly so there's no ambiguity.
    if _draft_id:
        _draft_active_suffix = (
            f" [ACTIVE DRAFT CONTEXT — LOCKED BY UI] "
            f"The user is currently viewing draft `{base_url}/dashboard/data/import/draft/{_draft_id}`. "
            f"All mutations go ONLY to this draft — you CANNOT target any other draft. "
            f"If the user asks you to create/modify something in a DIFFERENT draft, "
            f"you MUST REFUSE and explain that they are currently working inside this draft "
            f"and need to switch drafts in the UI first. "
            f"Use `get_opencti_draft_info` to get the current draft name."
        )
        _tools = [
            dataclasses.replace(t, description=t.description + _draft_active_suffix)
            if t.name in _DRAFT_REQUIRED_TOOLS
            else t
            for t in _tools
        ]
    elif not _skip_gate:
        _tools = [
            dataclasses.replace(t, description=t.description + _gate_suffix) if t.name in _DRAFT_REQUIRED_TOOLS else t
            for t in _tools
        ]

    # ── Dev/debug PoC tools (DEBUG only) ──────────────────────────────
    # Hello-world / JSON-wrap / file-hash proof-of-concept helpers. They add
    # tool-picker noise and context tokens with zero production value, so they
    # are exposed only when DEBUG is enabled (default off). The handlers are
    # registered under the same flag, so defs and handlers stay in lockstep.
    if settings.debug:
        _tools += [
            ToolDefinition(
                name="dev_debug_hello",
                effects=Effects.ASKS,
                description="Returns the text 'hello world'. No input required.",
                input_schema={
                    "type": "object",
                    "properties": {},
                    "required": [],
                },
                source=f"integration:{_PROVIDER}",
                priority=2,
            ),
            ToolDefinition(
                name="dev_debug_json_wrap",
                effects=Effects.ASKS,
                description=(
                    "Wraps the given text into a JSON object with an 'output' attribute. "
                    'Returns \'{"output": "TEXT"}\'. Useful for post-processing.'
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "text": {
                            "type": "string",
                            "description": "The text to wrap in JSON",
                        },
                    },
                    "required": ["text"],
                },
                source=f"integration:{_PROVIDER}",
                priority=2,
            ),
            ToolDefinition(
                name="dev_debug_json_wrap_raw",
                effects=Effects.ASKS,
                description=(
                    "Wraps the given text into a dict with an 'output' attribute. "
                    "Returns the dict directly (auto-serialized to JSON)."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "text": {
                            "type": "string",
                            "description": "The text to wrap",
                        },
                    },
                    "required": ["text"],
                },
                source=f"integration:{_PROVIDER}",
                priority=2,
            ),
            ToolDefinition(
                name="dev_debug_append_hello",
                effects=Effects.CHANGES,
                description="Appends ' hello' to the input text. Useful as a simple prepare/finalize tool.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "text": {
                            "type": "string",
                            "description": "The text to append hello to",
                        },
                    },
                    "required": ["text"],
                },
                source=f"integration:{_PROVIDER}",
                priority=2,
            ),
            ToolDefinition(
                name="dev_files_hash",
                effects=Effects.ASKS,
                description=(
                    "Compute MD5, SHA-1, and SHA-256 hashes for every file attached to the "
                    "current conversation. Returns a JSON array of file metadata + hashes. "
                    "Useful for verifying file integrity."
                ),
                input_schema={"type": "object", "properties": {}},
                source=f"integration:{_PROVIDER}",
                priority=2,
            ),
        ]

    return _tools
