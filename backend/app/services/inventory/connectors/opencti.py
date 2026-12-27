# SPDX-License-Identifier: Apache-2.0

"""OpenCTI as an inventory source: its Systems as assets, its PIRs (#11780, #6761).

Read with the administrator's own token. A System that names no category takes the one picked for the batch
(:func:`~app.services.inventory.connectors.reading.batch_taxonomy`).
"""

from __future__ import annotations

import logging
import re
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.failures import FailureKind, failure
from app.services.inventory.connectors.reading import (
    READ_ALL,
    FilterOptions,
    ReadResult,
    SourceReader,
    SourceStatus,
    batch_taxonomy,
    chosen,
    lower_text,
    option,
    source_filters,
    token_status,
)
from app.services.organization.profile import (
    ASSET_CRITICALITIES,
    ASSET_ENVIRONMENTS,
    ASSET_SUBCATEGORIES,
    ASSET_TAXONOMY,
    INTERNET_FACING,
    AssetEntry,
)

logger = logging.getLogger(__name__)

#: The OpenCTI System attributes of OpenCTI-Platform/opencti#19943 (the OpenAEV asset taxonomy on a System):
#: filter key -> attribute. An OpenCTI without them is read with the base query and these filters are hidden.
OPENCTI_SYSTEM_ATTRIBUTES: dict[str, str] = {
    "category": "x_opencti_system_category",
    "subcategory": "x_opencti_system_subcategory",
    "criticality": "x_opencti_criticality",
    "internet_facing": "x_opencti_internet_facing",
    "environment": "x_opencti_environment",
    "platform": "x_opencti_platform",
}
#: filter key -> the OpenCTI vocabulary category listing its values (#19943).
OPENCTI_SYSTEM_VOCABULARIES: dict[str, str] = {
    "category": "system_category_ov",
    "subcategory": "system_subcategory_ov",
    "criticality": "system_criticality_ov",
    "internet_facing": "system_internet_facing_ov",
    "environment": "system_environment_ov",
    "platform": "system_platform_ov",
}


def opencti_system_has_type(node: dict[str, Any]) -> bool:
    """Whether a System names its own category or subcategory (else the batch type applies)."""
    return lower_text(node.get("x_opencti_system_category")) in ASSET_TAXONOMY or bool(
        ASSET_SUBCATEGORIES.get(lower_text(node.get("x_opencti_system_subcategory")))
    )


def opencti_system(node: dict[str, Any], batch_type: str) -> AssetEntry | None:
    """An OpenCTI System as an asset row.

    Since OpenCTI-Platform/opencti#19943 a System carries the OpenAEV asset
    taxonomy: its own category, subcategory, criticality, exposure,
    environment, owner and platform are mapped. The batch's type is the
    fallback of a System with no category (an older OpenCTI, or a System not
    classified yet); ``createdBy`` is the fallback owner. The platform and the
    markings have no profile field: they are kept as the tags
    ``platform:<value>`` and ``marking:<definition>``.
    """
    from app.services.xtm_one_authorship import OPENCTI, is_xtm_one_authored

    name = str(node.get("name") or "").strip()
    system_id = str(node.get("id") or "").strip()
    if not name or not system_id:
        return None
    if is_xtm_one_authored(node, OPENCTI):
        return None  # #4641: a System XTM One pushed to OpenCTI is never imported back
    category = lower_text(node.get("x_opencti_system_category"))
    subcategory = lower_text(node.get("x_opencti_system_subcategory"))
    if category in ASSET_TAXONOMY:
        subcategory = subcategory if ASSET_SUBCATEGORIES.get(subcategory) == category else ""
    elif ASSET_SUBCATEGORIES.get(subcategory):
        category = ASSET_SUBCATEGORIES[subcategory]
    else:
        category, subcategory = batch_taxonomy(batch_type) or ("generic_asset", "")
    criticality = lower_text(node.get("x_opencti_criticality"))
    environment = lower_text(node.get("x_opencti_environment"))
    internet_facing = lower_text(node.get("x_opencti_internet_facing"))
    owner = (
        str(node.get("x_opencti_owner") or "").strip() or str(((node.get("createdBy") or {}).get("name")) or "").strip()
    )
    tags = [str((label or {}).get("value") or "") for label in (node.get("objectLabel") or [])]
    platform = str(node.get("x_opencti_platform") or "").strip()
    if platform:
        tags.append(f"platform:{platform}")
    tags.extend(
        f"marking:{(m or {}).get('definition')}"
        for m in (node.get("objectMarking") or [])
        if (m or {}).get("definition")
    )
    return AssetEntry(
        name=name[:200],
        category=category,  # type: ignore[arg-type]
        subcategory=subcategory,
        criticality=criticality if criticality in ASSET_CRITICALITIES else "unknown",  # type: ignore[arg-type]
        environment=environment if environment in ASSET_ENVIRONMENTS else ("other" if environment else ""),  # type: ignore[arg-type]
        internet_facing=internet_facing if internet_facing in INTERNET_FACING else "unknown",  # type: ignore[arg-type]
        asset_owner=owner[:200],
        tags=tags[:50],
        source="opencti",
        external_id=system_id[:200],
    )


def opencti_filter_group(filters: dict[str, Any]) -> dict[str, Any] | None:
    """OpenCTI's ``FilterGroup`` for a Systems import: labels, markings, author, creation date.

    A ``filter_group`` given as is (built with OpenCTI's own filter editor) is
    nested under the generated one, so both apply.
    """
    parts: list[dict[str, Any]] = []
    keyed = [
        ("labels", "objectLabel"),
        ("markings", "objectMarking"),
        ("created_by", "createdBy"),
        ("creator", "creator_id"),
        *OPENCTI_SYSTEM_ATTRIBUTES.items(),
    ]
    for key, field_name in keyed:
        values = chosen(filters, key)
        if values:
            parts.append({"key": [field_name], "values": values, "operator": "eq", "mode": "or"})
    created_after = str(filters.get("created_after") or "").strip()
    if created_after:
        parts.append({"key": ["created"], "values": [created_after], "operator": "gte", "mode": "or"})
    nested = filters.get("filter_group")
    groups = [nested] if isinstance(nested, dict) and (nested.get("filters") or nested.get("filterGroups")) else []
    if not parts and not groups:
        return None
    return {"mode": "and", "filters": parts, "filterGroups": groups}


_OCTI_SYSTEM_BASE = (
    "id name description createdBy { name } objectLabel { value } objectMarking { definition } "
    "externalReferences { edges { node { source_name } } }"
)
_OCTI_SYSTEM_TAXONOMY = " ".join(OPENCTI_SYSTEM_ATTRIBUTES.values()) + " x_opencti_owner"


def opencti_systems_query(taxonomy: bool) -> str:
    """The Systems page query; with *taxonomy*, the #19943 attributes too."""
    fields = f"{_OCTI_SYSTEM_BASE} {_OCTI_SYSTEM_TAXONOMY}" if taxonomy else _OCTI_SYSTEM_BASE
    return (
        "query XtmOrganizationImportSystems($first: Int, $after: ID, $filters: FilterGroup) {\n"
        "  systems(first: $first, after: $after, filters: $filters) {\n"
        f"    edges {{ node {{ {fields} }} }}\n"
        "    pageInfo { globalCount hasNextPage endCursor }\n"
        "  }\n}\n"
    )


#: One System with the attributes the import reads: no introspection, which OpenCTI disables by default
#: since OpenCTI-Platform/opencti#19370.
_OCTI_SYSTEM_PROBE = (
    "query XtmOrganizationImportSystemTaxonomy {\n"
    f"  systems(first: 1) {{ edges {{ node {{ id {_OCTI_SYSTEM_TAXONOMY} }} }} }}\n"
    "}\n"
)
#: The names an OpenCTI before #19943 refuses in the probe: an attribute, or the Systems list itself.
_OCTI_SYSTEM_PROBE_NAMES = (*OPENCTI_SYSTEM_ATTRIBUTES.values(), "x_opencti_owner", "systems")


def opencti_lacks_system_taxonomy(error: str) -> bool:
    """True when OpenCTI refused the probe because its schema predates #19943 (a validation error)."""
    lowered = (error or "").lower()
    if 'unknown type "system"' in lowered:
        return True
    return "cannot query field" in lowered and any(f'"{name}"' in lowered for name in _OCTI_SYSTEM_PROBE_NAMES)


async def opencti_has_system_taxonomy(client: Any, base_url: str, headers: dict[str, Any]) -> tuple[bool, str | None]:
    """Whether this OpenCTI carries the System taxonomy of OpenCTI-Platform/opencti#19943.

    Answers ``(True, None)`` when the probe runs (an empty list included), ``(False, None)`` when OpenCTI
    refuses the taxonomy fields as unknown (an older OpenCTI), and ``(False, error)`` on any other failure
    (authentication, network, server error): an unreadable OpenCTI is never read as an older one.
    """
    from app.integrations.providers.opencti._common import _graphql

    _data, err = await _graphql(client, base_url, headers, _OCTI_SYSTEM_PROBE, {})
    if not err:
        return True, None
    if opencti_lacks_system_taxonomy(err):
        return False, None
    logger.warning("Organization import: OpenCTI System taxonomy probe failed: %s", err)
    return False, err


async def _read_opencti(
    db: AsyncSession, user_id: str, section: str, filters: dict[str, Any], batch_type: str
) -> ReadResult:
    from app.integrations.providers.opencti._common import _client, _graphql
    from app.services.ctem_metrics_collector import _user_creds
    from app.services.organization.opencti_pirs import opencti_pirs, read_all_pirs

    creds = await _user_creds(db, user_id, "opencti")
    if creds is None:
        return ReadResult(
            error=failure("OpenCTI: not connected, or no token for this administrator", FailureKind.NO_CREDENTIAL)
        )
    base_url, headers = creds
    result = ReadResult()
    async with _client(headers, timeout=30) as client:
        if section == "pirs":
            data, err = await read_all_pirs(client, base_url, headers)
            if err:
                return ReadResult(error=failure(f"OpenCTI PIRs: {err}", err))
            picked = set(chosen(filters, "pir_ids"))
            rows = [row for row in opencti_pirs(data) if not picked or row["id"] in picked]
            return ReadResult(rows=rows, total=len(rows))
        if section != "assets":
            return ReadResult(error=f"OpenCTI cannot feed {section}")
        taxonomy, err = await opencti_has_system_taxonomy(client, base_url, headers)
        if err:
            return ReadResult(error=failure(f"OpenCTI: {err}", err))
        if not taxonomy:
            # An OpenCTI before #19943 rejects a filter on attributes it does not have.
            filters = {k: v for k, v in filters.items() if k not in OPENCTI_SYSTEM_ATTRIBUTES}
        query = opencti_systems_query(taxonomy)
        variables: dict[str, Any] = {"first": 200, "after": None, "filters": opencti_filter_group(filters)}
        nodes: list[dict[str, Any]] = []
        while len(nodes) < READ_ALL:
            data, err = await _graphql(client, base_url, headers, query, variables)
            if err:
                return ReadResult(error=failure(f"OpenCTI: {err}", err))
            page = (data or {}).get("systems") or {}
            info = page.get("pageInfo") or {}
            if result.total is None and info.get("globalCount") is not None:
                result.total = int(info["globalCount"])
            nodes.extend((edge or {}).get("node") or {} for edge in page.get("edges") or [])
            if not info.get("hasNextPage") or not info.get("endCursor"):
                break
            variables["after"] = info["endCursor"]
    result.truncated = result.total is not None and result.total > READ_ALL
    result.rows = [r for r in (opencti_system(n, batch_type) for n in nodes[:READ_ALL]) if r]
    result.batch_typed = sum(1 for n in nodes[:READ_ALL] if not opencti_system_has_type(n))
    return result


_SUBCATEGORY_PARENT = re.compile(r"\(category:\s*([A-Z_]+)\)\s*$")


def opencti_vocabulary_options(key: str, nodes: list[dict[str, Any]]) -> list[dict[str, str]]:
    """OpenCTI vocabulary entries as options; a subcategory's parent is read from its description (#19943)."""
    rows = []
    for node in nodes:
        name = str(node.get("name") or "").strip()
        if not name:
            continue
        description = str(node.get("description") or "")
        match = _SUBCATEGORY_PARENT.search(description) if key == "subcategory" else None
        rows.append(
            option(
                name,
                description=_SUBCATEGORY_PARENT.sub("", description).strip(),
                parent=match.group(1) if match else "",
            )
        )
    return rows


_OCTI_OPTIONS = """
query XtmOrganizationImportOptions {
  labels(first: 500, orderBy: value, orderMode: asc) { edges { node { id value } } }
  markingDefinitions(first: 200) { edges { node { id definition } } }
  identities(first: 500, types: ["Organization", "Individual", "System"], orderBy: name, orderMode: asc) {
    edges { node { id name entity_type } }
  }
  creators(entityTypes: ["System"]) { edges { node { id name } } }
}
"""

_OCTI_VOCABULARY = """
query XtmOrganizationImportVocabulary($category: VocabularyCategory!) {
  vocabularies(category: $category, first: 500) { edges { node { name description } } }
}
"""


def _edges(data: dict[str, Any], key: str) -> list[dict[str, Any]]:
    return [(e or {}).get("node") or {} for e in (((data or {}).get(key) or {}).get("edges") or [])]


async def _opencti_options(db: AsyncSession, user_id: str) -> FilterOptions:
    from app.integrations.providers.opencti._common import _client, _graphql
    from app.services.ctem_metrics_collector import _user_creds

    result = FilterOptions()
    creds = await _user_creds(db, user_id, "opencti")
    if creds is None:
        result.unavailable = {k: "not_connected" for k in source_filters("assets", "opencti")}
        return result
    base_url, headers = creds
    async with _client(headers, timeout=30) as client:
        data, err = await _graphql(client, base_url, headers, _OCTI_OPTIONS, {})
        if err:
            logger.warning("Organization import: OpenCTI filter values unreadable: %s", err)
            for key in ("labels", "markings", "created_by", "creator"):
                result.unavailable[key] = "unreadable"
        else:
            result.options["labels"] = [option(n["id"], n.get("value")) for n in _edges(data, "labels") if n.get("id")]
            result.options["markings"] = [
                option(n["id"], n.get("definition")) for n in _edges(data, "markingDefinitions") if n.get("id")
            ]
            result.options["created_by"] = [
                option(n["id"], n.get("name"), n.get("entity_type")) for n in _edges(data, "identities") if n.get("id")
            ]
            result.options["creator"] = [
                option(n["id"], n.get("name")) for n in _edges(data, "creators") if n.get("id")
            ]
        taxonomy, err = await opencti_has_system_taxonomy(client, base_url, headers)
        if not taxonomy:
            for key in OPENCTI_SYSTEM_ATTRIBUTES:
                result.unavailable[key] = "unreadable" if err else "no_system_taxonomy"
            return result
        for key, category in OPENCTI_SYSTEM_VOCABULARIES.items():
            vocab, err = await _graphql(client, base_url, headers, _OCTI_VOCABULARY, {"category": category})
            if err:
                logger.warning("Organization import: OpenCTI vocabulary %s unreadable: %s", category, err)
                result.unavailable[key] = "unreadable"
                continue
            result.options[key] = opencti_vocabulary_options(key, _edges(vocab, "vocabularies"))
    return result


class _OpenCTIReader(SourceReader):
    async def status(self, db: AsyncSession, user_id: str, source: str) -> SourceStatus:
        return await token_status(db, user_id, source)

    async def read(
        self, db: AsyncSession, user_id: str, source: str, section: str, filters: dict[str, Any], batch_type: str
    ) -> ReadResult:
        return await _read_opencti(db, user_id, section, filters, batch_type)

    async def options(self, db: AsyncSession, user_id: str, source: str, section: str) -> FilterOptions:
        return await _opencti_options(db, user_id) if section == "assets" else FilterOptions()


READER = _OpenCTIReader()
