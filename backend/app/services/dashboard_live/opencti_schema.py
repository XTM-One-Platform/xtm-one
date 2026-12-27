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

"""What the source editor asks OpenCTI (``dashboard_platform_schema``), as its own widget editor does.

Entity types from ``subTypes``, filter keys from ``filterKeysSchema`` for the
perspective, breakdown attributes from ``schemaAttributeNames``, values by the
kind of the key, the names of stored values from ``filtersRepresentatives``.
Nothing typed is ever spliced into a query: it travels as a GraphQL variable.
"""

from __future__ import annotations

import logging

from . import LiveError, text
from ._http import request_json
from ._schema import MAX_ITEMS, MAX_VALUES, option, options
from .opencti import _is_auth_error
from .opencti_entities import entity_label

logger = logging.getLogger(__name__)

_CTI_TYPES = """query XtmOneSchemaTypes {
  sdos: subTypes(type: "Stix-Domain-Object") { edges { node { id label } } }
  scos: subTypes(type: "Stix-Cyber-Observable") { edges { node { id label } } }
  scrs: subTypes(type: "stix-core-relationship") { edges { node { id label } } }
}"""

_CTI_FILTER_KEYS = """query XtmOneSchemaFilterKeys {
  filterKeysSchema {
    entity_type
    filters_schema {
      filterKey
      filterDefinition { filterKey label type multiple subEntityTypes elementsForFilterValuesSearch }
    }
  }
}"""

_CTI_ATTRIBUTES = """query XtmOneSchemaAttributes($elementType: [String]!) {
  schemaAttributeNames(elementType: $elementType) { edges { node { value } } }
}"""

_CTI_SEARCH = {
    "core": """query XtmOneSchemaObjects($search: String, $types: [String]) {
  stixCoreObjects(search: $search, types: $types, first: 25) { edges { node { id entity_type representative { main } } } }
}""",
    "vocabulary": """query XtmOneSchemaVocabularies($search: String, $filters: FilterGroup) {
  vocabularies(search: $search, filters: $filters, first: 50) { edges { node { id name } } }
}""",
    "labels": """query XtmOneSchemaLabels($search: String) {
  labels(search: $search, first: 50) { edges { node { id value } } }
}""",
    "markings": """query XtmOneSchemaMarkings { me { allowed_marking { id definition } } }""",
    "kill_chain": """query XtmOneSchemaKillChain($search: String) {
  killChainPhases(search: $search, first: 50) { edges { node { id kill_chain_name phase_name } } }
}""",
    "creators": """query XtmOneSchemaCreators($entityTypes: [String!]) { creators(entityTypes: $entityTypes) { edges { node { id name } } } }""",
    "identities": """query XtmOneSchemaIdentities($search: String, $types: [String]) {
  identities(search: $search, types: $types, first: 25) { edges { node { id name entity_type } } }
}""",
}

_CTI_ENTITIES = """query XtmOneSchemaEntities($search: String, $types: [String], $filters: FilterGroup) {
  stixCoreObjects(search: $search, types: $types, filters: $filters, first: 25) { edges { node { id entity_type representative { main } } } }
}"""

_CTI_REPRESENTATIVES = """query XtmOneSchemaRepresentatives($filters: FilterGroup!) {
  filtersRepresentatives(filters: $filters) { id value entity_type }
}"""

#: The schema entries whose keys the widget editor offers, per perspective (OpenCTI ``WidgetFilters``).
_CTI_PERSPECTIVE_TYPES = {
    "entities": ("Stix-Core-Object",),
    "relationships": ("stix-core-relationship", "stix-sighting-relationship", "contains", "object-label"),
    "audits": ("History",),
}
#: Attributes a breakdown may always use (OpenCTI ``ENTITIES_WIDGET_COMMON_ATTRIBUTES``), and a relationship's.
_CTI_COMMON_ATTRIBUTES = (
    "created-by.internal_id", "object-label.internal_id", "object-assignee.internal_id",
    "object-marking.internal_id", "kill-chain-phase.internal_id", "x_opencti_workflow_id",
)  # fmt: skip
_CTI_RELATIONSHIP_ATTRIBUTES = (
    "internal_id", "entity_type", "relationship_type", "created-by.internal_id",
    "object-marking.internal_id", "kill-chain-phase.internal_id", "creator_id", "x_opencti_workflow_id",
)  # fmt: skip
_CTI_ENUM_TYPES = ("boolean",)


async def _cti(client, query: str, variables: dict | None = None) -> dict:
    answer = await request_json(
        "POST",
        f"{client.base_url}/graphql",
        client.headers,
        json_body={"query": query, "variables": variables or {}},
        what="OpenCTI",
    )
    if not isinstance(answer, dict):
        raise LiveError("upstream_error")
    if answer.get("errors"):
        if _is_auth_error(answer["errors"]):
            raise LiveError("access_denied")
        logger.info("Dashboard schema: OpenCTI answered errors %r", str(answer["errors"])[:200])
        raise LiveError("upstream_error")
    data = answer.get("data")
    if not isinstance(data, dict):
        raise LiveError("upstream_error")
    return data


def _edges(value: object) -> list[dict]:
    edges = value.get("edges") if isinstance(value, dict) else None
    return [e["node"] for e in edges or [] if isinstance(e, dict) and isinstance(e.get("node"), dict)]


async def _cti_filter_keys(client, perspective: str) -> dict[str, dict]:
    data = await _cti(client, _CTI_FILTER_KEYS)
    wanted = set(_CTI_PERSPECTIVE_TYPES.get(perspective, ()))
    keys: dict[str, dict] = {}
    for entry in data.get("filterKeysSchema") or []:
        if not isinstance(entry, dict) or entry.get("entity_type") not in wanted:
            continue
        for item in entry.get("filters_schema") or []:
            definition = item.get("filterDefinition") if isinstance(item, dict) else None
            if not isinstance(definition, dict) or not text(definition.get("filterKey"), 100):
                continue
            key = text(definition["filterKey"], 100)
            known = keys.setdefault(
                key,
                {
                    "key": key,
                    "label": text(definition.get("label"), 120) or key,
                    "type": text(definition.get("type"), 20),
                    "multiple": bool(definition.get("multiple")),
                    "search": [],
                },
            )
            for element in definition.get("elementsForFilterValuesSearch") or []:
                value = text(element, 100)
                if value and value not in known["search"] and len(known["search"]) < 50:
                    known["search"].append(value)
    if perspective == "entities":
        keys.setdefault(
            "entity_type",
            {"key": "entity_type", "label": "Entity type", "type": "string", "multiple": True, "search": []},
        )
    elif perspective == "relationships":
        keys.pop("entity_type", None)
    return dict(sorted(keys.items())[:MAX_ITEMS])


async def _cti_values(client, perspective: str, key: str, search: str) -> list[dict]:
    # ``regardingOf`` pairs an entity (``id``) with relationship types: each sub-key is searched on its own.
    if key == "regardingOf.id":
        data = await _cti(client, _CTI_SEARCH["core"], {"search": search or None, "types": ["Stix-Core-Object"]})
        return options(
            option(n.get("id"), (n.get("representative") or {}).get("main"), n.get("entity_type"))
            for n in _edges(data.get("stixCoreObjects"))
        )
    if key == "regardingOf.relationship_type":
        key = "relationship_type"
    if key in ("entity_type", "fromTypes", "toTypes", "relationship_type"):
        data = await _cti(client, _CTI_TYPES)
        kinds = {
            "relationship_type": ("scrs",),
            "entity_type": ("sdos", "scos") if perspective != "relationships" else ("scrs",),
        }
        groups = kinds.get(key, ("sdos", "scos", "scrs"))
        # Shown by OpenCTI's names of the types (``entity_<type>``, ``relationship_<type>``), as its own picker.
        found = [
            option(n.get("id"), entity_label(n.get("label")), group)
            for group in groups
            for n in _edges(data.get(group))
        ]
        if key == "relationship_type":
            found.append(option("stix-sighting-relationship", "Sighting"))
        return options(o for o in found if o and search.lower() in o["label"].lower())[:MAX_VALUES]
    definition = (await _cti_filter_keys(client, perspective)).get(key)
    if definition is None:
        raise LiveError("unsupported")
    kind, elements = definition["type"], definition["search"]
    if kind == "boolean":
        return [{"value": "true", "label": "true"}, {"value": "false", "label": "false"}]
    if kind == "enum":
        return options(option(e) for e in elements if search.lower() in e.lower())[:MAX_VALUES]
    if kind == "vocabulary" and elements:
        filters = {
            "mode": "or",
            "filters": [{"key": "category", "values": elements[:1], "operator": "eq", "mode": "or"}],
            "filterGroups": [],
        }
        data = await _cti(client, _CTI_SEARCH["vocabulary"], {"search": search or None, "filters": filters})
        return options(option(n.get("name")) for n in _edges(data.get("vocabularies")))[:MAX_VALUES]
    if kind != "id":
        raise LiveError("unsupported")
    if key == "objectLabel":
        data = await _cti(client, _CTI_SEARCH["labels"], {"search": search or None})
        return options(option(n.get("id"), n.get("value")) for n in _edges(data.get("labels")))
    if key == "objectMarking":
        data = await _cti(client, _CTI_SEARCH["markings"])
        markings = ((data.get("me") or {}).get("allowed_marking")) or []
        return options(
            option(m.get("id"), m.get("definition"))
            for m in markings
            if isinstance(m, dict) and search.lower() in str(m.get("definition") or "").lower()
        )[:MAX_VALUES]
    if key == "killChainPhases":
        data = await _cti(client, _CTI_SEARCH["kill_chain"], {"search": search or None})
        return options(
            option(n.get("id"), f"{n.get('kill_chain_name')}: {n.get('phase_name')}")
            for n in _edges(data.get("killChainPhases"))
        )
    if key == "creator_id":
        data = await _cti(client, _CTI_SEARCH["creators"], {"entityTypes": []})
        return options(
            option(n.get("id"), n.get("name"))
            for n in _edges(data.get("creators"))
            if search.lower() in str(n.get("name") or "").lower()
        )[:MAX_VALUES]
    if key == "createdBy":
        data = await _cti(client, _CTI_SEARCH["identities"], {"search": search or None, "types": elements or None})
        return options(option(n.get("id"), n.get("name"), n.get("entity_type")) for n in _edges(data.get("identities")))
    data = await _cti(
        client, _CTI_SEARCH["core"], {"search": search or None, "types": elements or ["Stix-Core-Object"]}
    )
    return options(
        option(n.get("id"), (n.get("representative") or {}).get("main"), n.get("entity_type"))
        for n in _edges(data.get("stixCoreObjects"))
    )


_CTI_SAVED_FILTERS = """query XtmOneSchemaSavedFilters {
  savedFilters(first: 100, orderBy: name, orderMode: asc) { edges { node { id name scope } } }
}"""


def _saved_filter_fits(scope: str, perspective: str) -> bool:
    """Whether a saved filter of *scope* filters a widget of *perspective* (OpenCTI's ``useBuildSavedFiltersOptions``)."""
    if perspective == "relationships":
        return scope == "relationships"
    if perspective == "audits":
        return "audit" in scope
    return "audit" not in scope and scope != "relationships"


async def read(client, kind: str, params: dict) -> list[dict]:
    perspective = params.get("perspective") or "entities"
    if kind == "saved_filters":
        # The person's own and those shared with them, as OpenCTI lists them; only those of the widget's perspective.
        data = await _cti(client, _CTI_SAVED_FILTERS)
        return options(
            option(n.get("id"), n.get("name"))
            for n in _edges(data.get("savedFilters"))
            if _saved_filter_fits(str(n.get("scope") or ""), perspective)
        )
    if kind == "entity_types":
        data = await _cti(client, _CTI_TYPES)
        groups = ("scrs",) if perspective == "relationships" else ("sdos", "scos")
        # Shown by OpenCTI's names of the types (``entity_<type>``, ``relationship_<type>``), as its own picker.
        found = [
            option(n.get("id"), entity_label(n.get("label")), group)
            for group in groups
            for n in _edges(data.get(group))
        ]
        if perspective == "relationships":
            found.append(option("stix-sighting-relationship", "Sighting", "scrs"))
        return options(found)
    if kind == "filter_keys":
        return list((await _cti_filter_keys(client, perspective)).values())
    if kind == "attributes":
        if perspective == "relationships":
            return options(option(a) for a in _CTI_RELATIONSHIP_ATTRIBUTES)
        types = params.get("types") or []
        names: list[str] = ["entity_type"]
        if types:
            data = await _cti(client, _CTI_ATTRIBUTES, {"elementType": types})
            names += [str(n.get("value")) for n in _edges(data.get("schemaAttributeNames"))]
        # The editor's own rule: no internal ``i_`` attribute; hashes by algorithm.
        expanded = []
        for name in names:
            if name.startswith("i_"):
                continue
            expanded += [f"hashes.{h}" for h in ("MD5", "SHA-1", "SHA-256", "SHA-512")] if name == "hashes" else [name]
        return options(option(a) for a in [*sorted(set(expanded)), *_CTI_COMMON_ATTRIBUTES])
    if kind == "values":
        return await _cti_values(client, perspective, params["key"], params.get("search") or "")
    if kind == "entities":
        ids = params.get("ids") or []
        variables = {
            "types": params.get("types") or ["Stix-Core-Object"],
            "search": None if ids else (params.get("search") or None),
        }
        if ids:
            variables["filters"] = {
                "mode": "and",
                "filters": [{"key": ["id"], "values": ids, "operator": "eq", "mode": "or"}],
                "filterGroups": [],
            }
        data = await _cti(client, _CTI_ENTITIES, variables)
        return options(
            option(n.get("id"), (n.get("representative") or {}).get("main"), n.get("entity_type"))
            for n in _edges(data.get("stixCoreObjects"))
        )
    # labels: the stored values of one key, named.
    if params["key"] == "regardingOf.id":
        # OpenCTI names the ids of a regardingOf filter (its nested ``id`` values) like any other.
        values: list = [{"key": "id", "values": params["ids"]}]
        filters = {
            "mode": "and",
            "filters": [{"key": ["regardingOf"], "values": values, "operator": "eq", "mode": "or"}],
            "filterGroups": [],
        }
    else:
        filters = {
            "mode": "and",
            "filters": [{"key": [params["key"]], "values": params["ids"], "operator": "eq", "mode": "or"}],
            "filterGroups": [],
        }
    data = await _cti(client, _CTI_REPRESENTATIVES, {"filters": filters})
    return options(
        option(r.get("id"), r.get("value"), r.get("entity_type"))
        for r in data.get("filtersRepresentatives") or []
        if isinstance(r, dict)
    )
