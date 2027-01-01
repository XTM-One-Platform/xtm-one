# SPDX-License-Identifier: Apache-2.0

"""The organization profile: one structured, versioned context every agent reads.

The contract is ``dev-docs/ctem-fleets.md`` section 6 (#8987): sector,
regions, size, primary assets, software, PIRs, risk
appetite, loaded hourly rate and currency, ticketing target. It replaces
the free-text ``company-context`` knowledge base as the source agents
reason from: a stage analyst ranks by the primary assets it reads here and
names what is missing instead of guessing it.

Storage is ``organization_profiles``: one row per organization, edited in
place with a ``revision`` that rises on every save (#5187; the version
history was removed). Every profile belongs to an organization
(``models/organization.py``, #9157): a reader that names none reads the primary
organization, exactly as before; the tracked organizations and their
smaller profile are ``services/organizations.py``'s. :func:`missing_fields`
is the single answer to "what is not filled", used by the tool, the API
and the fleet runs alike.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import uuid
import weakref
from collections.abc import Iterable, Mapping, Sequence
from datetime import date
from typing import Annotated, Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db_availability import recover_session
from app.models.domain_settings import DOMAIN_SETTINGS_MODELS
from app.models.organization_profile import ORGANIZATION_CONTEXT_SOURCES, OrganizationProfileRecord
from app.services.inventory.source_catalog import (
    BARE_REPOSITORY_HOST,
    INVENTORY_SOURCES,
    MODULE_SOURCES,
    sources_of_class,
)

_ISO_COUNTRY = re.compile(r"^[A-Z]{2}$")
_CURRENCY = re.compile(r"^[A-Z]{3}$")

#: Organization size bands (employees).
SIZE_BANDS: tuple[str, ...] = ("1-50", "51-250", "251-1000", "1001-5000", "5001-20000", "20000+")
CRITICALITIES: tuple[str, ...] = ("low", "medium", "high", "critical")
AI_SYSTEM_KINDS: tuple[str, ...] = ("assistant", "agent", "model_api", "embedded")
AI_EXPOSURES: tuple[str, ...] = ("internal", "partner", "public")
#: The asset taxonomy of OpenAEV (``AssetCategory`` / ``AssetSubCategory``, openaev #6452), lower-cased as
#: OpenCRQ stores it: category -> its subcategories. The single source of the category and subcategory
#: an asset row carries (#11781); ``dev-docs/asset-model.md`` maps it across the platforms.
ASSET_TAXONOMY: dict[str, tuple[str, ...]] = {
    "host": ("server", "workstation", "laptop", "virtual_machine", "hypervisor", "mainframe", "thin_client"),
    "container_workload": (
        "container",
        "container_image",
        "kubernetes_pod",
        "kubernetes_cluster",
        "kubernetes_node",
        "serverless_function",
    ),
    "cloud_resource": (
        "compute",
        "storage",
        "database",
        "networking",
        "serverless",
        "container_registry",
        "kubernetes",
        "iam_principal",
        "secrets_key_mgmt",
        "messaging_queue",
        "analytics_data",
        "ai_ml_service",
        "iac_template",
        "cloud_other",
    ),
    "web_application": ("website", "web_api", "single_page_app", "graphql_api", "web_service", "microservice"),
    "network_device": (
        "router",
        "switch",
        "firewall",
        "load_balancer",
        "vpn_gateway",
        "wireless_ap",
        "proxy",
        "dns_server",
        "dhcp_server",
        "san_nas",
        "network_other",
    ),
    "mobile_device": ("smartphone", "tablet"),
    "iot_ot_device": (
        "iot_sensor",
        "ip_camera",
        "gateway",
        "point_of_sale",
        "media_device",
        "plc",
        "rtu",
        "hmi",
        "scada_historian",
        "medical_device",
        "printer_peripheral",
        "building_mgmt",
    ),
    "identity": ("user_account", "service_account", "group", "role", "shared_mailbox", "non_human_identity"),
    "saas_application": ("saas_app", "saas_tenant"),
    "ai_target": ("llm_model", "ai_agent", "mcp_server", "rag_pipeline"),
    "security_platform": (
        "edr",
        "xdr",
        "siem",
        "soar",
        "ndr",
        "ispm",
        "email_security",
        "llm_firewall",
        "ai_gateway",
        "vulnerability_scanner",
    ),
    #: What the organization builds and ships (#1233): a third-party dependency is not an asset, it is
    #: the software (SBOM) of the repository; container images, registries and IaC templates stay where
    #: they are. An OpenAEV or OpenCTI without the value receives ``generic_asset`` (asset-model.md).
    "source_code": ("code_repository", "ci_cd_pipeline", "package_registry", "software_package", "code_other"),
    "generic_asset": (),
}
ASSET_CATEGORIES: tuple[str, ...] = tuple(ASSET_TAXONOMY)
#: subcategory -> its category (every subcategory belongs to exactly one).
ASSET_SUBCATEGORIES: dict[str, str] = {sub: cat for cat, subs in ASSET_TAXONOMY.items() for sub in subs}
#: OpenAEV's ``AssetCriticality``, lower-cased (OpenCRQ's scale too).
ASSET_CRITICALITIES: tuple[str, ...] = ("unknown", "low", "medium", "high", "very_high")
#: The flat ``type`` of #11543, read on an old profile or a CSV: type -> (category, subcategory).
#: ``asset_group`` is not an asset any more: such a row moves to ``asset_groups`` whole.
LEGACY_ASSET_TYPES: dict[str, tuple[str, str]] = {
    "host": ("host", ""),
    "application": ("web_application", ""),
    "cloud_service": ("cloud_resource", ""),
    "database": ("cloud_resource", "database"),
    "network": ("network_device", ""),
    "endpoint": ("host", "workstation"),
    "identity": ("identity", ""),
    "other": ("generic_asset", ""),
}
LEGACY_ASSET_GROUP_TYPE = "asset_group"
ASSET_ENVIRONMENTS: tuple[str, ...] = ("", "production", "staging", "development", "test", "other")
INTERNET_FACING: tuple[str, ...] = ("yes", "no", "unknown")
EXCLUSION_KINDS: tuple[str, ...] = ("product", "asset_group", "tag")
KNOWLEDGE_KINDS: tuple[str, ...] = ("sop", "runbook", "patch_policy", "reference", "other")
#: The profile parts added by #11543 (``asset_groups`` by #11781). They are read by tool, never dumped into
#: the always-on profile block, and they are not contract fields: an existing profile
#: reads, renders and reports its missing fields exactly as before.
EXPOSURE_FIELDS: tuple[str, ...] = (
    "assets_exposure",
    "asset_groups",
    "prioritization_policy",
    "enterprise_knowledge",
    # CTEM-29: read by the scope gate, never dumped into the always-on block.
    "owned_domains",
    # CTEM-26: read by the attack surface pass, never dumped into the always-on block.
    "address_ranges",
    "attack_surface",
    # CTEM-28: read by the evidence health pass, never dumped into the always-on block.
    "evidence_health",
    # Cases recompute interval (#1216): read by the scheduled cases pass, never dumped into the always-on block.
    "cases_recompute",
    # Asset identity and field precedence (#1178): read by the asset store, never dumped into the always-on block.
    "asset_identity",
    # Asset removal (#7459): read by the inventory retention, never dumped into the always-on block.
    "asset_retention",
    # Cases attention weights (#1176): read by the Cases list and case page, never dumped into the always-on block.
    "case_attention",
    # Per path source exclusions (#1445): read where a signal is recorded, never dumped into the always-on block.
    "signal_sources",
    # Validation sample groups (#3023): read by the CTEM orchestrators by category, never dumped into the always-on block.
    "validation_sample_groups",
    # Reachability controls (#4305): read by the CTEM orchestrators by category, never dumped into the always-on block.
    "validation_reachability_controls",
    # Default case owner (#4963): read by the case routing, never dumped into the always-on block.
    "case_default_owner",
    # Decision fallback (#5151): read by the decision routing, never dumped into the always-on block.
    "case_decision_fallback",
)
#: Profile fields read by a CTEM page only (#11547 S2e), never dumped into the
#: always-on block and not contract fields, like the parts above.
PAGE_ONLY_FIELDS: tuple[str, ...] = ("posture_target",)

_Strict = ConfigDict(extra="forbid", str_strip_whitespace=True)
#: The most assets the profile model holds; the records hold more (#1543), the readers get this many.
PROFILE_ASSET_CAP = 5000
#: The profile lists the asset records own once imported (#1543): never stored in the profile JSON after (#5251 S4a).
RECORD_LIST_FIELDS: frozenset[str] = frozenset({"assets_exposure", "asset_groups"})


def normalize_regions(value: list[str]) -> list[str]:
    """ISO 3166-1 alpha-2 codes, upper-cased and deduplicated (``ValueError`` on anything else)."""
    regions: list[str] = []
    for region in value:
        code = str(region).strip().upper()
        if not _ISO_COUNTRY.match(code):
            raise ValueError(f"region {region!r} is not an ISO 3166-1 alpha-2 code (e.g. FR, US)")
        if code not in regions:
            regions.append(code)
    return regions


#: The sources of rows a person wrote (typed, a CSV upload, the REST API): never a platform's rows.
HAND_SOURCES: frozenset[str] = frozenset({"manual", "csv", "api"})
#: The platforms a sync reads; their rows are read-only in the form (#1134).
PLATFORM_SOURCES: frozenset[str] = frozenset(MODULE_SOURCES)
#: The prefix of the source of rows an agent wrote: ``agent:<agent id>``.
AGENT_SOURCE_PREFIX = "agent:"


def is_platform_source(source: str) -> bool:
    """Whether a row of *source* belongs to a platform (a sync owns it) rather than to a person or an agent."""
    source = (source or "").strip().lower()
    return bool(source) and source not in HAND_SOURCES and not source.startswith(AGENT_SOURCE_PREFIX)


def _saved_platform_id(data: Any, saved_key: str, platform: str) -> Any:
    """A row of a profile version saved before #5263 that names its *platform* row by *saved_key*.

    The key is never a field (#5263: a source is ``source`` plus ``external_id``): it is
    dropped, and a row with no ``source`` and no ``external_id`` reads as the row of
    *platform* keyed on it, so an old saved version still parses. The store never
    serves the key.
    """
    if not isinstance(data, dict) or saved_key not in data:
        return data
    data = dict(data)
    saved = str(data.pop(saved_key) or "").strip()
    if saved and not str(data.get("external_id") or "").strip() and not str(data.get("source") or "").strip():
        data["external_id"] = saved
        data["source"] = platform
    return data


class PrimaryAsset(BaseModel):
    """A primary asset; ``source`` / ``external_id`` / ``sync_id`` say where it came from (#1134).

    Every source, OpenCRQ included, is named by ``source`` and ``external_id`` alone (#5263);
    ``sources`` lists every source holding a record of it.
    """

    model_config = _Strict

    name: str = Field(min_length=1, max_length=200)
    business_service: str = Field(default="", max_length=200)
    owner: str = Field(default="", max_length=200)
    criticality: Literal["low", "medium", "high", "critical"] = "high"
    #: The ``assets_exposure`` rows (assets or asset groups, by name) this primary asset runs on (#11543).
    asset_names: list[str] = Field(default_factory=list, max_length=200)
    source: str = Field(default="manual", max_length=80)
    external_id: str = Field(default="", max_length=200)
    #: The sync that last wrote the row (empty: typed, a one-off import or an agent).
    sync_id: str = Field(default="", max_length=64)
    #: Every source holding a record of this primary asset (#5263), served by the store; ignored on a save.
    sources: list[str] = Field(default_factory=list, max_length=50)
    #: Each source's id of this primary asset (#5263), ``{source: external_id}``, served by the store so a
    #: merged row whose lead is a typed record keeps every module id; ignored on a save.
    external_ids: dict[str, str] = Field(default_factory=dict, max_length=50)

    @property
    def known_ids(self) -> list[str]:
        """Every id a source gives this primary asset: its lead record's, then each source's (#5263)."""
        return [i for i in dict.fromkeys([self.external_id, *self.external_ids.values()]) if i]

    def id_in(self, source: str) -> str:
        """The id *source* gives this primary asset, or ``""`` when it holds no record of it."""
        if self.source == source and self.external_id:
            return self.external_id
        return self.external_ids.get(source, "")

    @model_validator(mode="before")
    @classmethod
    def _saved_source_id(cls, data: Any) -> Any:
        for source in INVENTORY_SOURCES:
            if source.saved_id_field:
                data = _saved_platform_id(data, source.saved_id_field, source.key)
        return data

    @field_validator("asset_names")
    @classmethod
    def _asset_names(cls, value: list[str]) -> list[str]:
        return [name for name in dict.fromkeys(str(v).strip()[:200] for v in value) if name]

    @model_validator(mode="after")
    def _source_lower(self) -> PrimaryAsset:
        self.source = self.source.strip().lower() or "manual"
        return self


class SoftwareEntry(BaseModel):
    model_config = _Strict

    product: str = Field(min_length=1, max_length=200)
    vendor: str = Field(default="", max_length=200)
    cpe: str = Field(default="", max_length=300)
    #: The version the organization runs, optional (CTEM-11): cases then name the version to reach.
    version: str = Field(default="", max_length=100)
    #: Where the row came from (#1134): ``manual``, ``csv``, ``api``, ``agent:<id>`` or a platform.
    source: str = Field(default="manual", max_length=80)
    external_id: str = Field(default="", max_length=200)
    sync_id: str = Field(default="", max_length=64)


class ShippedProduct(BaseModel):
    """A product the organization ships (#1432), apart from the software it runs.

    ``repositories`` are the ``owner/name`` of its source repositories: a
    vulnerability on the product (matched by CPE, then by product and vendor)
    resolves to them in the CTEM scope gate, so it joins the case of the
    repository advisory for the same CVE.
    """

    model_config = _Strict

    product: str = Field(min_length=1, max_length=200)
    vendor: str = Field(default="", max_length=200)
    cpe: str = Field(default="", max_length=300)
    repositories: list[str] = Field(default_factory=list, max_length=50)

    @field_validator("product", "vendor", "cpe")
    @classmethod
    def _stripped(cls, value: str) -> str:
        return value.strip()

    @field_validator("repositories")
    @classmethod
    def _repositories(cls, value: list[str]) -> list[str]:
        """``owner/name`` each once; a URL on the host a bare path names is read as its ``owner/name``."""
        out: list[str] = []
        for raw in value:
            text = str(raw or "").strip().removesuffix(".git").strip("/")
            for prefix in (f"{scheme}{BARE_REPOSITORY_HOST}/" for scheme in ("https://", "http://", "")):
                if text.lower().startswith(prefix):
                    text = text[len(prefix) :]
            if not text:
                continue
            parts = text.split("/")
            if len(parts) != 2 or not all(parts) or len(text) > 200:
                raise ValueError(f"repository {raw!r} is not owner/name")
            out.append(text)
        return list(dict.fromkeys(out))


#: OpenAEV's ``Asset.AI_TARGET_PROVIDER``, lower-cased (#1501).
AI_TARGET_PROVIDERS: tuple[str, ...] = (
    "openai_compatible",
    "anthropic",
    "azure_openai",
    "aws_bedrock",
    "google_vertex",
    "huggingface",
    "ollama",
    "custom_http",
    "mcp_server",
    "agent_http",
    "xtm_one",
)


def _names(value: list[str], *, limit: int = 200) -> list[str]:
    """Stripped, bounded, deduplicated, empty entries dropped (tags, product names)."""
    return [name for name in dict.fromkeys(str(v).strip()[:limit] for v in value) if name]


#: Sources whose person on an asset is the device user (endpoint managers and EDRs, #5150, #5583): never an owner.
DEVICE_USER_SOURCES: frozenset[str] = sources_of_class("mdm", "edr")


def upgrade_legacy_owner(data: dict[str, Any]) -> dict[str, Any]:
    """*data* with the retired ``owner`` text read as the asset owner, or the device user of an endpoint source (#5583).

    A row that already carries the new field keeps it; ``owner`` is dropped either way, so a caller still on
    the old shape (an API client, a CSV with an ``owner`` column, a stored row) lands on the new fields.
    """
    if "owner" not in data:
        return data
    data = dict(data)
    legacy = str(data.pop("owner") or "").strip()[:200]
    target = "device_user" if str(data.get("source") or "").strip().lower() in DEVICE_USER_SOURCES else "asset_owner"
    if legacy and not str(data.get(target) or "").strip():
        data[target] = legacy
    return data


def upgrade_legacy_type(data: dict[str, Any]) -> dict[str, Any]:
    """*data* with a #11543 ``type`` read as its category and subcategory (``ValueError`` on an unknown one).

    A row that already names a category keeps it; ``type`` is dropped either way.
    """
    if "type" not in data:
        return data
    data = dict(data)
    legacy = str(data.pop("type") or "").strip().lower()
    if data.get("category"):
        return data
    if legacy == LEGACY_ASSET_GROUP_TYPE:
        raise ValueError("an asset group is not an asset: it goes in asset_groups")
    if legacy in ASSET_TAXONOMY:
        data["category"] = legacy
        return data
    if legacy in ASSET_SUBCATEGORIES:
        data["category"], data["subcategory"] = ASSET_SUBCATEGORIES[legacy], legacy
        return data
    if legacy not in LEGACY_ASSET_TYPES and legacy:
        raise ValueError(f"type {legacy!r} is not an asset type or category")
    category, subcategory = LEGACY_ASSET_TYPES.get(legacy or "host", ("host", ""))
    data["category"] = category
    if subcategory and not data.get("subcategory"):
        data["subcategory"] = subcategory
    return data


#: The key of an asset row that says its ``criticality`` was derived, never declared (#7321).
CRITICALITY_DERIVED = "criticality_derived"


#: The key of an asset row that says its ``subcategory`` was guessed from the platform, never stated (#7380).
SUBCATEGORY_GUESSED = "subcategory_guessed"
#: The key of an asset row whose ``server`` was read from a Linux system alone (#7380). Unlike a guess it never
#: changes the type the inventory shows, which reachability and scoping read: only a health check asks for it.
SERVER_FROM_OS = "server_from_os"


class DerivedCriticality(BaseModel):
    """Where a derived ``criticality`` comes from (#7321): the need of the primary assets the asset supports."""

    model_config = _Strict

    #: The level the source holds as declared, under the derived one (``unknown``: none).
    declared: Literal["unknown", "low", "medium", "high", "very_high"] = "unknown"
    #: The security criterion that gives the level (``availability``, ``integrity``, ...).
    criterion: str = Field(default="", max_length=40)
    #: The names of the primary assets behind it, the first ones; ``primary_assets_total`` counts them all.
    primary_assets: list[Annotated[str, Field(max_length=200)]] = Field(default_factory=list, max_length=20)
    primary_assets_total: int = Field(default=0, ge=0)


#: The key of a synced asset row that holds what a person typed on it, beside what its source sends (#7355).
SET_BY_PERSON = "set_by_person"


class PersonValues(BaseModel):
    """What a person set on a synced asset (#7355), kept at every sync, and what its source sends under it."""

    model_config = _Strict

    #: The level a person typed (``unknown``: none); the row's ``criticality`` is the one the precedence picks.
    criticality: Literal["unknown", "low", "medium", "high", "very_high"] = "unknown"
    #: The level the source last sent, and where it came from when the source derived it.
    source_criticality: Literal["unknown", "low", "medium", "high", "very_high"] = "unknown"
    source_derived: DerivedCriticality | None = None
    #: The tags a person added; the row's ``tags`` are the source's and these.
    tags: list[str] = Field(default_factory=list, max_length=50)


def stated_criticality(row: Any) -> str:
    """The criticality an asset *row* (an entry or its dict) states: declared or typed, never a derived one (#7321).

    What leaves XTM One, and what decides beside a derived level, reads this.
    """

    def read(holder: Any, name: str) -> Any:
        return holder.get(name) if isinstance(holder, Mapping) else getattr(holder, name, None)

    derived = read(row, CRITICALITY_DERIVED)
    return str(read(derived, "declared") if derived else read(row, "criticality") or "") or "unknown"


class AssetEntry(BaseModel):
    """One asset of the attack surface (#11543), typed on OpenAEV's taxonomy (#11781).

    ``category`` and ``subcategory`` are OpenAEV's ``asset_category`` and
    ``asset_subcategory`` lower-cased (:data:`ASSET_TAXONOMY`); ``criticality``
    is its ``asset_criticality``; ``internet_facing`` maps to
    ``asset_internet_facing`` (yes true, no false, unknown null). A row saved
    with the flat ``type`` of #11543 is read through :func:`upgrade_legacy_type`.
    ``source`` and ``external_id`` say where a row came from (``manual``,
    ``csv``, ``api``, later an OpenCTI or OpenAEV asset source) so a sync can
    update its own rows without touching the ones a person typed.
    """

    model_config = _Strict

    name: str = Field(min_length=1, max_length=200)
    category: Literal[
        "host",
        "container_workload",
        "cloud_resource",
        "web_application",
        "network_device",
        "mobile_device",
        "iot_ot_device",
        "identity",
        "saas_application",
        "ai_target",
        "security_platform",
        "source_code",
        "generic_asset",
    ] = "generic_asset"
    #: A subcategory of ``category`` (empty: none chosen).
    subcategory: str = Field(default="", max_length=50)
    #: Set when the source names no subcategory and it was guessed from the platform (#7380): it gives way to one
    #: another source states.
    subcategory_guessed: bool = False
    #: Set when the source names no type and ``server`` was read from its Linux system alone (#7380).
    server_from_os: bool = False
    criticality: Literal["unknown", "low", "medium", "high", "very_high"] = "unknown"
    #: Set when the source derived ``criticality`` instead of declaring it (#7321); ``None``: declared or typed.
    criticality_derived: DerivedCriticality | None = None
    #: What a person set on a row a sync owns (#7355); ``None``: nothing. Written by the row writes, never by a caller.
    set_by_person: PersonValues | None = None
    #: What the asset is or serves, typed by a person: no source sends it (#7355).
    description: str = Field(default="", max_length=1000)
    environment: Literal["", "production", "staging", "development", "test", "other"] = ""
    internet_facing: Literal["yes", "no", "unknown"] = "unknown"
    #: The asset owner (#5583): the person or group accountable for the asset, an inventory identity's name or
    #: free text. Informational: it never routes a case (the CTEM owner, ``organization_asset_owners``, does).
    asset_owner: str = Field(default="", max_length=200)
    #: The person using the device as an endpoint manager or an EDR reports it (#5583): never an owner.
    device_user: str = Field(default="", max_length=200)
    #: The ``asset_groups`` entry this asset belongs to, by name (empty: none).
    group: str = Field(default="", max_length=200)
    #: The software products running on it, by product name (the ``software`` rows it runs).
    products: list[str] = Field(default_factory=list, max_length=100)
    tags: list[str] = Field(default_factory=list, max_length=50)
    source: str = Field(default="manual", max_length=80)
    external_id: str = Field(default="", max_length=200)
    #: The sync that last wrote the row (#1134; empty: typed, a one-off import or an agent).
    sync_id: str = Field(default="", max_length=64)
    #: Identity keys the asset store matches records on (#1251; ``organization_asset_identity``):
    #: an endpoint manager or EDR source fills them, a typed row may leave them empty.
    serial: str = Field(default="", max_length=200)
    #: The Entra (Azure AD) device id, the key Intune and Defender share.
    device_id: str = Field(default="", max_length=200)
    hostname: str = Field(default="", max_length=255)
    fqdn: str = Field(default="", max_length=255)
    mac: list[str] = Field(default_factory=list, max_length=10)
    ip: list[str] = Field(default_factory=list, max_length=10)
    #: Operating system as the source reports it (field-level provenance in the store).
    os_family: str = Field(default="", max_length=80)
    os_version: str = Field(default="", max_length=80)
    os_build: str = Field(default="", max_length=80)
    #: A cloud or platform resource id, a strong identity key: a code repository's ``<host>:repository:<id>``
    #: (GitHub and GitLab sources), stable across a rename or a transfer.
    cloud_resource_id: str = Field(default="", max_length=300)
    #: Where the asset is reached or browsed (a repository's web URL), http(s) only. A code repository
    #: row is matched across sources on it (identity kind ``repository``), else on a name shaped ``owner/repo``.
    url: str = Field(default="", max_length=500)
    #: When the source last observed the asset, ISO 8601 UTC (#1134 S4, CTEM-27: OpenAEV's
    #: ``asset_last_seen``; #1251: Intune and Defender's last sync); empty when the source does
    #: not say. Owned by the source.
    last_seen: str = Field(default="", max_length=40)
    #: When the source first saw the asset, ISO 8601 UTC (#6627, Defender's ``firstSeen``); empty when the source
    #: does not say. Two records of one EDR that followed each other are told from two live ones by it.
    first_seen: str = Field(default="", max_length=40)
    #: The machine id of the EDR record an OpenAEV asset was read from (#6627, ``asset_external_reference``): a link
    #: to that record, never an identity key of its own.
    edr_reference: str = Field(default="", max_length=200)
    #: The record's own id its source answered in place of the Entra device id (#7442, Intune): that id is unknown, so
    #: ``device_id`` stays empty and the identity rules ask more of a shared name.
    own_record_id: str = Field(default="", max_length=200)
    #: An endpoint sensor's own state apart from its check-in (#5617): ``active`` when the source says the
    #: sensor sends activity, ``silent`` when it checks in but sends none (Defender ``NoSensorData``);
    #: empty when the source does not say. ``last_seen`` stays the check-in (a heartbeat).
    sensor_status: Literal["", "active", "silent"] = ""
    #: When the sensor was last known to send activity, ISO 8601 UTC (#5617); empty when unknown.
    sensor_active_at: str = Field(default="", max_length=40)
    #: When the source first called a silent sensor active again (#7319), ISO 8601 UTC. The record stays ``silent``
    #: until the sensor is proven to send data (``services/sensor_activity``); empty otherwise.
    sensor_returned_at: str = Field(default="", max_length=40)
    #: The source's activity status (OpenAEV ``asset_status`` lower-cased: ``stale`` when unseen
    #: past the tenant's threshold); empty when the source does not say.
    status: Literal["", "active", "inactive", "agentless", "stale"] = ""
    #: An AI target (category ``ai_target``, #1501): OpenAEV's ``ai_target_*`` fields, lower-cased
    #: enums. The token, the configuration and the system prompt never leave OpenAEV.
    ai_target_provider: str = Field(default="", max_length=40)
    ai_target_endpoint: str = Field(default="", max_length=500)
    ai_target_model: str = Field(default="", max_length=200)
    ai_target_modality: Literal["", "text", "vision", "audio", "multimodal"] = ""

    @model_validator(mode="before")
    @classmethod
    def _legacy_type(cls, data: Any) -> Any:
        return upgrade_legacy_owner(upgrade_legacy_type(data)) if isinstance(data, dict) else data

    @field_validator("ai_target_provider")
    @classmethod
    def _provider(cls, value: str) -> str:
        text = value.strip().lower()
        if text and text not in AI_TARGET_PROVIDERS:
            raise ValueError(f"ai_target_provider {value!r} is not one of {', '.join(AI_TARGET_PROVIDERS)}")
        return text

    @field_validator("mac", "ip")
    @classmethod
    def _clean_addresses(cls, value: list[str]) -> list[str]:
        return list(dict.fromkeys(v.strip()[:64] for v in value if v and v.strip()))

    @field_validator("products", "tags")
    @classmethod
    def _clean_names(cls, value: list[str]) -> list[str]:
        return _names(value)

    @model_validator(mode="after")
    def _subcategory_of_category(self) -> AssetEntry:
        sub = self.subcategory.strip().lower()
        if sub and ASSET_SUBCATEGORIES.get(sub) != self.category:
            raise ValueError(f"subcategory {sub!r} is not a subcategory of {self.category}")
        self.subcategory = sub
        return self


class GroupCandidate(Protocol):
    """What says which asset groups an asset belongs to: a profile row, or what the inventory index keeps of one."""

    @property
    def name(self) -> str: ...
    @property
    def group(self) -> str: ...
    @property
    def category(self) -> str: ...
    @property
    def tags(self) -> Sequence[str]: ...


class GroupMembershipRule(BaseModel):
    """Which assets join an asset group without naming it in their ``group`` (#1773).

    An asset matches when it carries one of ``tags``, is of one of
    ``categories``, or its name holds ``name_contains`` (case-insensitive);
    an empty rule matches nothing, so a group without one keeps its members
    by name only, as before.
    """

    model_config = _Strict

    tags: list[str] = Field(default_factory=list, max_length=50)
    categories: list[str] = Field(default_factory=list, max_length=20)
    name_contains: str = Field(default="", max_length=200)

    @field_validator("tags", "categories")
    @classmethod
    def _clean(cls, value: list[str]) -> list[str]:
        return _names(value)

    def empty(self) -> bool:
        return not (self.tags or self.categories or self.name_contains)

    def matches(self, asset: GroupCandidate) -> bool:
        """Whether *asset* joins the group by this rule."""
        if self.empty():
            return False
        tags = {t.lower() for t in asset.tags}
        if tags & {t.lower() for t in self.tags}:
            return True
        if asset.category in self.categories:
            return True
        needle = self.name_contains.lower()
        return bool(needle) and needle in asset.name.lower()


class AssetGroupEntry(BaseModel):
    """A group of assets (OpenAEV's static asset group, #11781): assets join it through their ``group``.

    The fields an ``asset_group`` row of #11543 carried are kept, so the move
    from ``assets_exposure`` loses nothing; a nested ``group`` (OpenAEV has no
    nested groups) is kept as the tag ``group:<name>``. Since #1773 a group
    also carries the criticality its members take when they have none of
    their own, and a membership rule (:class:`GroupMembershipRule`).
    """

    model_config = _Strict

    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=1000)
    #: The criticality a member of unknown criticality takes (#1773; ``unknown``: none given).
    criticality: Literal["unknown", "low", "medium", "high", "very_high"] = "unknown"
    #: Assets that join the group by rule, besides those naming it in ``group`` (#1773).
    membership_rule: GroupMembershipRule = Field(default_factory=GroupMembershipRule)
    environment: Literal["", "production", "staging", "development", "test", "other"] = ""
    internet_facing: Literal["yes", "no", "unknown"] = "unknown"
    owner: str = Field(default="", max_length=200)
    products: list[str] = Field(default_factory=list, max_length=100)
    tags: list[str] = Field(default_factory=list, max_length=50)
    source: str = Field(default="manual", max_length=80)
    external_id: str = Field(default="", max_length=200)
    #: The sync that last wrote the row (#1134).
    sync_id: str = Field(default="", max_length=64)

    @field_validator("products", "tags")
    @classmethod
    def _clean_names(cls, value: list[str]) -> list[str]:
        return _names(value)


_CRITICALITY_RANK: tuple[str, ...] = ("unknown", "low", "medium", "high", "very_high")


def groups_of(profile: Any, asset: GroupCandidate) -> list[AssetGroupEntry]:
    """The asset groups *asset* belongs to: the one its ``group`` names, and every group whose rule it matches (#1773)."""
    named = asset.group.strip().lower()
    return [
        group
        for group in getattr(profile, "asset_groups", None) or []
        if (named and group.name.lower() == named) or group.membership_rule.matches(asset)
    ]


def higher_criticality(*levels: str) -> str:
    """The highest of *levels* on the asset scale; a value off the scale reads ``unknown``."""
    return max((v if v in _CRITICALITY_RANK else "unknown" for v in levels), key=_CRITICALITY_RANK.index)


def own_criticality(stated: str, groups: Iterable[AssetGroupEntry]) -> str:
    """The own level of an asset (#7389): the one it states, else the highest its *groups* give their members (#1773).

    Never a level derived from its primary assets (#7321): that one counts with them.
    """
    return higher_criticality(stated, *([g.criticality for g in groups] if stated == "unknown" else []))


def effective_criticality(profile: Any, asset: AssetEntry) -> str:
    """*asset*'s own level (:func:`own_criticality`), or the one derived from its primary assets when higher (#7321)."""
    own = own_criticality(stated_criticality(asset), groups_of(profile, asset))
    return higher_criticality(own, asset.criticality)


def legacy_group_row(row: dict[str, Any]) -> dict[str, Any]:
    """An ``asset_group`` row of #11543 as an :class:`AssetGroupEntry` value, every field kept."""
    group = {key: value for key, value in row.items() if key not in ("type", "group", "category", "subcategory")}
    nested = str(row.get("group") or "").strip()
    if nested:
        group["tags"] = [*(group.get("tags") or []), f"group:{nested}"]
    return group


def _is_legacy_group(row: Any) -> bool:
    return isinstance(row, dict) and str(row.get("type") or "").strip().lower() == LEGACY_ASSET_GROUP_TYPE


class PolicyExclusion(BaseModel):
    """A finding the funnel leaves out: on a product, an asset group or a tag."""

    model_config = _Strict

    kind: Literal["product", "asset_group", "tag"] = "product"
    value: str = Field(min_length=1, max_length=200)
    reason: str = Field(default="", max_length=500)


class SeveritySla(BaseModel):
    """Hours to fix a CTEM case of each severity (#847): P1 a day, P2 three days, P3 thirty days."""

    model_config = _Strict

    p1: int = Field(default=24, ge=1, le=24 * 365)
    p2: int = Field(default=72, ge=1, le=24 * 365)
    p3: int = Field(default=720, ge=1, le=24 * 365)


class PrioritizationPolicy(BaseModel):
    """The explicit rules the CTEM prioritization funnel and its agents apply (#11543).

    Every threshold is off by default, so a profile that never set a policy
    ranks exactly as before; :data:`RECOMMENDED_POLICY` is the starting point
    the settings page offers. Money thresholds stay in ``risk_appetite``.
    """

    model_config = _Strict

    cvss_min: float | None = Field(default=None, ge=0, le=10)
    epss_min: float | None = Field(default=None, ge=0, le=1)
    #: A vulnerability in CISA KEV passes the thresholds whatever its scores.
    kev_always_in: bool = True
    #: #2631: a CVE-bearing signal whose score a set minimum needs is read nowhere (neither its evidence
    #: nor the vulnerability in OpenCTI): ``hold`` keeps it on the watchlist for validation, ``pass``
    #: lets it through; either way the decision reads "no score read", never a silent pass.
    missing_score: Literal["hold", "pass"] = "hold"
    #: Keep only findings on an asset whose ``internet_facing`` is ``yes``: an opt-in that also drops the
    #: findings on user endpoints, which the Exposed layer always keeps (``asset_reachability``).
    internet_exposure_required: bool = False
    #: The criticality a primary asset must reach to put the assets that support it in scope (empty: no minimum of
    #: its own, it is held to ``scope_min_criticality``). Not applied while the organization has no primary asset.
    min_primary_asset_criticality: Literal["", "low", "medium", "high", "critical"] = ""
    #: #7389: how the asset's own criticality and the one of its primary assets combine
    #: (``ctem/scoping/criticality_rule.py``): one of them is enough, the asset's own decides first, or both.
    criticality_combination: Literal["either", "asset_first", "both"] = "either"
    exclusions: list[PolicyExclusion] = Field(default_factory=list, max_length=200)
    #: CTEM scope gate (#847): the criticality an asset must reach on its own to put its signals in scope. An owned
    #: domain and a risk scenario are held to it too; below, a signal goes to the watchlist.
    scope_min_criticality: Literal["low", "medium", "high", "critical"] = "high"
    #: CTEM scope gate (#847): a case also needs an OpenCRQ risk scenario holding the subject.
    require_risk_scenario: bool = False
    #: CTEM scope gate (#847): the time to fix a case of each severity, in hours (the case's ``sla_due_at``).
    sla_hours: SeveritySla = Field(default_factory=SeveritySla)
    #: CTEM trigger rules (CTEM-08): the PIR score (0 to 100) an OpenCTI entity flagged in a profile PIR
    #: must reach before a fleet run starts on it: a vulnerability, and threat activity (an intrusion
    #: set, a campaign, a malware...). Read live from OpenCTI at delivery, never the delivered score.
    pir_min_score_vulnerability: int = Field(default=70, ge=0, le=100)
    pir_min_score_threat: int = Field(default=75, ge=0, le=100)
    #: CTEM relevance (#2798): the relevance score (0 to 100) from which a threat is relevant to the
    #: organization. Read live by the Threat Relevance Analyst, the threat response orchestrator, the
    #: threat signal run and the analyst's finalize step; below it the case closes at scoping.
    relevance_min_score_threat: int = Field(default=50, ge=0, le=100)
    #: CTEM review step (CTEM-16): the label an analyst sets on the drafted Grouping in OpenCTI to
    #: approve its coverage request when the gate ``ctem.analyst_review`` waits (empty: analyst-reviewed).
    analyst_review_label: str = Field(default="", max_length=100)
    #: CTEM-29: the scope criticality of an identity of an owned domain (a leaked credential, path 10).
    identity_criticality: Literal["low", "medium", "high", "critical"] = "high"
    #: #4125: the vulnerability severity a code flaw or a new vulnerability needs to open a case (the
    #: source's severity, else the one its CVSS gives), whatever the asset's criticality: below it the
    #: signal goes to the watchlist, unless it is in CISA KEV (``kev_always_in``) or its EPSS reaches
    #: ``epss_min``. Empty: no floor.
    vulnerability_severity_min: Literal["", "low", "medium", "high", "critical"] = "high"
    #: #4125: a flaw in a development or test dependency goes to the watchlist (``watchlist``) unless it is
    #: in CISA KEV or critical; ``case`` weighs it as any other dependency.
    dev_dependency: Literal["watchlist", "case"] = "watchlist"

    @model_validator(mode="before")
    @classmethod
    def _drop_withdrawn_keys(cls, data: Any) -> Any:
        """A policy saved with a withdrawn setting still loads, the setting ignored.

        ``forbidden_gate_options`` (#2976) was withdrawn: every CTEM gate option is
        the agent's call, guided by its instructions, never refused by a setting.
        ``accepted_risks`` (#6744) moved to the ledger (``services/ctem/risks/accepted_risks.py``).
        """
        if isinstance(data, dict) and any(k in data for k in _WITHDRAWN_POLICY_KEYS):
            return {k: v for k, v in data.items() if k not in _WITHDRAWN_POLICY_KEYS}
        return data


#: Prioritization policy keys a stored profile may still carry, read and ignored.
_WITHDRAWN_POLICY_KEYS: frozenset[str] = frozenset({"forbidden_gate_options", "accepted_risks"})
#: The answer to a save that still sends accepted risks (#6744): dropped in silence they would be lost.
ACCEPTED_RISKS_MOVED = (
    "accepted risks have moved out of the exposure policy, to the accepted risks of CTEM > Cases: reload the page."
    " Nothing was saved."
)


def sends_accepted_risks(values: Mapping[str, Any]) -> bool:
    """Whether a save of *values* carries accepted risks in its policy, as a page opened before #6744 does (pure)."""
    policy = values.get("prioritization_policy")
    return isinstance(policy, Mapping) and bool(policy.get("accepted_risks"))


#: The values the settings page proposes for a first policy (never applied unless saved).
RECOMMENDED_POLICY: dict[str, Any] = {
    "cvss_min": 7.0,
    "epss_min": 0.1,
    "kev_always_in": True,
    "internet_exposure_required": False,
    "min_primary_asset_criticality": "",
    "criticality_combination": "either",
    "vulnerability_severity_min": "high",
    "dev_dependency": "watchlist",
}


def criticality_settings(policy: Mapping[str, Any] | None) -> tuple[str, str, str]:
    """The three criticality settings of a stored *policy* (#7389), a field it does not hold at its default."""
    names = ("scope_min_criticality", "min_primary_asset_criticality", "criticality_combination")
    held = dict(policy or {})
    asset, primary, combination = (
        str(held.get(name, PrioritizationPolicy.model_fields[name].default) or "") for name in names
    )
    return asset, primary, combination


def policy_is_set(policy: PrioritizationPolicy) -> bool:
    """Whether *policy* says anything beyond the defaults (the category's fill state)."""
    return policy != PrioritizationPolicy()


class KnowledgeLink(BaseModel):
    """A knowledge base holding the organization's own procedures (SOPs, runbooks, patch policy)."""

    model_config = _Strict

    knowledge_base_id: str = Field(min_length=1, max_length=64)
    #: The name shown when the reader cannot see the knowledge base itself.
    label: str = Field(default="", max_length=200)
    kind: Literal["sop", "runbook", "patch_policy", "reference", "other"] = "reference"


class RiskAppetite(BaseModel):
    model_config = _Strict

    annual_loss_threshold: float | None = Field(default=None, ge=0)
    approval_threshold: float | None = Field(default=None, ge=0)


class PirDetail(BaseModel):
    """What one PIR of ``pir_ids`` asks and who answers for it (#1773).

    OpenCTI keeps the PIR itself; the profile keeps what the organization
    says about it: the intelligence question, its owner, how often it is
    reviewed and the primary assets it serves (by name).
    """

    model_config = _Strict

    question: str = Field(default="", max_length=1000)
    owner: str = Field(default="", max_length=200)
    review_cadence: Literal["", "weekly", "monthly", "quarterly", "half_yearly", "yearly"] = ""
    primary_assets: list[str] = Field(default_factory=list, max_length=50)

    @field_validator("primary_assets")
    @classmethod
    def _clean(cls, value: list[str]) -> list[str]:
        return _names(value)


class FxRate(BaseModel):
    """A reference exchange rate an agent may cite to convert an amount (#1383).

    One unit of ``from_currency`` is ``rate`` units of ``to_currency``, as
    published on ``as_of`` by ``source``. A risk figure priced in another
    currency than the organization's (OpenCRQ prices in USD) is converted with
    the rate whose ``to_currency`` is the profile's currency before it is
    compared with a threshold; without one the comparison is unknown, never
    made across two currencies and never on a rate the model guessed.
    """

    model_config = _Strict

    from_currency: str = Field(min_length=3, max_length=3)
    to_currency: str = Field(min_length=3, max_length=3)
    rate: float = Field(gt=0)
    as_of: date
    source: str = Field(min_length=1, max_length=200)

    @field_validator("from_currency", "to_currency", mode="before")
    @classmethod
    def _iso(cls, value: Any) -> str:
        code = str(value or "").strip().upper()
        if not _CURRENCY.match(code):
            raise ValueError(f"currency {value!r} is not an ISO 4217 code (e.g. EUR, USD)")
        return code

    @model_validator(mode="after")
    def _two_currencies(self) -> FxRate:
        if self.from_currency == self.to_currency:
            raise ValueError(f"a reference rate converts between two currencies, not {self.from_currency} to itself")
        return self


def reference_rate(profile: OrganizationProfile, from_currency: str) -> FxRate | None:
    """The reference rate converting *from_currency* into the profile's currency, the latest ``as_of`` first.

    ``None`` when the profile has no currency, names the same one, or holds no
    such rate: the caller then reports the comparison as unknown.
    """
    source = str(from_currency or "").strip().upper()
    target = profile.currency
    if not target or not source or source == target:
        return None
    rates = [r for r in profile.fx_rates if r.from_currency == source and r.to_currency == target]
    return max(rates, key=lambda r: r.as_of) if rates else None


class TicketingSync(BaseModel):
    """The ticket behaviour and eligibility of one ticket behaviour (#917, #5258, ``dev-docs/ctem-ticketing.md``).

    Stored on each row of ``ticket_behaviors`` (``models/ticket_behaviors.py``) and read by
    ``services/ctem/ticketing/ticketing.py`` at every sync, so a change applies to the next sync with
    no restart. Every field has the program default.
    """

    model_config = _Strict

    @model_validator(mode="before")
    @classmethod
    def _drop_create_on(cls, data: Any) -> Any:
        """#5149: the ``create_on`` rule is gone (no auto-open); a profile saved with it still reads."""
        if isinstance(data, dict) and "create_on" in data:
            data = {k: v for k, v in data.items() if k != "create_on"}
        return data

    #: The Jira issue type, or the ServiceNow table (``incident``, ``change_request`` or ``problem``,
    #: ``TABLES`` of its ``ticketing`` module; another table is refused at save).
    record_type: str = Field(default="", max_length=80)
    #: Labels (Jira) or the category (ServiceNow) every ticket carries.
    labels: list[str] = Field(default_factory=list, max_length=20)
    #: Case severity to the system's priority value (Jira priority name, ServiceNow urgency 1-3).
    priority_map: dict[str, str] = Field(default_factory=dict)
    #: Jira only (#4483): a project field id (``customfield_NNNNN``) to its value per case severity,
    #: e.g. the project's own Severity field, so a P1 ticket never keeps the field's default.
    field_map: dict[str, dict[str, str]] = Field(default_factory=dict, max_length=10)
    #: Jira only (#4483): the accountId every new ticket is assigned to, checked assignable at save.
    assignee: str = Field(default="", max_length=128)
    #: The ticket's own status name to a case ticket status (open, in_progress, done, cancelled),
    #: read before the system's default categories.
    status_map: dict[str, str] = Field(default_factory=dict)
    #: Jira only (#4935): the ticket's resolution name to a case ticket status, read on a closed ticket after
    #: ``status_map``; a resolution named like Won't Do, Cancelled, Declined or Duplicate is ``cancelled`` without it.
    resolution_map: dict[str, str] = Field(default_factory=dict)
    #: A ticket moved to done asks the case's re-test.
    done_starts_retest: bool = True
    #: A case reopened by a failed re-test reopens its ticket (with a comment naming the case and the reason),
    #: opens a linked one, or (``off``, #4935) reopens nothing and writes a case note. A ticket its owner closed
    #: without the work done (``cancelled``) is detached from the case and never reopened.
    on_reopen: Literal["reopen", "linked", "off"] = "reopen"
    #: Put the case's due date (its SLA) on the ticket.
    due_date_from_sla: bool = True
    #: #5410: a ticket opened once its case's SLA is already past is due this many business days after the
    #: create (its description names the original SLA date and "breached"); never a due date already past.
    breached_lead_days: int = Field(default=2, ge=0, le=30)
    #: #5620: the stale-ticket window. A case waiting on a ticket of this behaviour gets at most one stale-ticket
    #: decision per window (ticket unchanged and exposure not reduced over it; a ticket move restarts it). An SLA
    #: or target date passing is never by itself a decision; "keep waiting" re-arms the follow-up at +window.
    stale_decision_days: int = Field(default=7, ge=1, le=90)
    #: At most this many new tickets an agent opens per UTC day (#2901); ``None``: no cap. A person's create is never capped.
    max_tickets_per_day: int | None = Field(default=None, ge=1, le=10000)
    #: The eligibility policy of an agent's ticket (#4904), every rule off by default. A member of a patch case
    #: failing a rule is set apart from the ticket with its reason (``stale``, ``owner_disabled``, ``unmanaged``) and
    #: stays a member of the case; a fact the inventory does not hold keeps the member (doubt counts as exposure).
    #: No eligible member left, or no remediation step under ``require_steps``: the agent's create is refused.
    #: Newest ``last_seen_at`` across the asset's sources older than this many days: ``stale``.
    max_asset_age_days: int | None = Field(default=None, ge=1, le=3650)
    #: The device's primary user (else its owner) is an identity the inventory reads disabled: ``owner_disabled``.
    require_enabled_owner: bool = False
    #: The inventory reads the device not managed (``managed`` false, or ``ownership`` personal): ``unmanaged``.
    require_managed: bool = False
    #: An agent's ticket needs at least one remediation step (approved at Mobilize, else the call's own).
    require_steps: bool = False

    @field_validator("field_map")
    @classmethod
    def _field_map_shape(cls, value: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
        """Each key a Jira custom field id, each value a map of case severities to a non-empty value."""
        cleaned: dict[str, dict[str, str]] = {}
        for field_id, by_severity in value.items():
            key = str(field_id).strip()
            if not re.fullmatch(r"customfield_\d{1,9}", key):
                raise ValueError(f"field_map key {key!r} is not a Jira custom field id (customfield_NNNNN)")
            unknown = sorted(set(by_severity) - {"P1", "P2", "P3"})
            if unknown:
                raise ValueError(f"field_map.{key} keys are P1, P2, P3, not {', '.join(unknown)}")
            kept = {s: str(v).strip()[:255] for s, v in by_severity.items() if str(v or "").strip()}
            if kept:
                cleaned[key] = kept
        return cleaned


class AttackSurfacePass(BaseModel):
    """The opt-in outside lens of CTEM-26 (``dev-docs/ctem-attack-surface.md``).

    Off by default. When on, a scheduled pass reads the outside view of
    ``owned_domains`` and ``address_ranges`` from ``integration`` and
    ``integrations`` (connected attack-surface providers: Shodan, Censys, Google
    Threat Intelligence ASM), merges them per host and records the differences as
    signals on paths 5, 6 and 7.
    """

    model_config = _Strict

    enabled: bool = False
    #: The id of a provider integration the pass reads with its owner's credential (the first one).
    integration: str = Field(default="", max_length=100)
    #: More provider integrations read in the same pass, their observations merged per host.
    integrations: list[Annotated[str, Field(max_length=100)]] = Field(default_factory=list, max_length=10)
    #: Hours between two passes (daily by default).
    cadence_hours: int = Field(default=24, ge=1, le=24 * 30)
    #: An asset unseen for this many days is stale (#7459): the one threshold of the inventory's Stale mark, the path 6
    #: signals, the cases and the health checks. Set in CTEM > Inventory > Configuration.
    stale_after_days: int = Field(default=30, ge=1, le=365)
    #: A passive sighting older than this many days neither keeps a declared host's drift case open nor
    #: reopens it (#4300): its exposure is judged on newer evidence, else it is no longer current.
    drift_exposure_max_age_days: int = Field(default=14, ge=1, le=365)
    #: Days after a case's closing proof during which a passive sighting with no new port, service or CVE
    #: on its key opens no case (#5618): it is kept on the watchlist and recorded on the resolved case.
    resolved_sighting_window_days: int = Field(default=90, ge=1, le=365)
    #: Host patterns (shell wildcards, matched on the whole lower-case name) the baseline re-raise never
    #: raises: ephemeral review hosts and hosted tenants (#3097). Each excluded host is counted with its pattern.
    excluded_hosts: list[Annotated[str, Field(min_length=1, max_length=200)]] = Field(
        default_factory=lambda: list(DEFAULT_EXCLUDED_HOSTS), max_length=100
    )


class AssetRetention(BaseModel):
    """When the inventory removes an asset no source has seen (#7459, ``services/inventory/asset_retention.py``).

    On by default. The age is always longer than ``attack_surface.stale_after_days`` (:func:`retention_problem`).
    """

    model_config = _Strict

    enabled: bool = True
    #: An asset no source has seen for this many days leaves the inventory.
    remove_after_days: int = Field(default=90, ge=2, le=3650)


#: Ephemeral pull-request review hosts, left out of the baseline re-raise by default (#3097).
DEFAULT_EXCLUDED_HOSTS: tuple[str, ...] = ("dev-pr-*", "*.dev-pr-*", "pr-[0-9]*", "*.pr-[0-9]*")


class EvidenceHealthPass(BaseModel):
    """The evidence health pass of CTEM-28 (``dev-docs/ctem-evidence-health.md``).

    A scheduled pass reads from ``integration`` (an OpenCRQ integration) the
    evidence health of the supporting assets of every risk scenario and records
    evidence decay (path 9) and blind spots (path 12) as signals. A gap never
    reads as safe.

    ``enabled`` unset (``None``) means no administrator chose: the pass runs on
    the declared integration, else on the single connected OpenCRQ integration
    (#1344, ``evidence_pass.resolve_pass``). ``False`` keeps it off,
    except the legacy stored default (``False`` with no integration), read as unset.
    """

    model_config = _Strict

    enabled: bool | None = None
    #: The id of the OpenCRQ integration the pass reads.
    integration: str = Field(default="", max_length=100)
    #: The user the pass reads OpenCRQ as (#2739): that user's connection, markings and rights,
    #: checked by ``module_run_as.integration_refusal``. Unset: the integration's owner, as before.
    run_as_user_id: str | None = Field(default=None, max_length=36)
    #: The re-test delay: evidence older than this many days has expired (path 9).
    max_age_days: int = Field(default=30, ge=1, le=3650)
    #: Hours between two passes (daily by default).
    cadence_hours: int = Field(default=24, ge=1, le=24 * 30)


#: One source of a trigger path as ``provider:kind`` (``source_paths.source_key``); the kind is
#: checked against ``signal_sources.SOURCE_KINDS`` in the validator, so a new kind (``sync``,
#: ``webhook``, ``cases_reader``) is never refused here (#3929: ``okta:sync`` and ``runzero:sync``).
_SOURCE_KEY = re.compile(r"^[a-z0-9_-]{1,40}:([a-z_]{1,20})(:[a-z0-9_]{1,40})?$")


class SignalSourcesSettings(BaseModel):
    """Which connected source feeds which CTEM trigger path (#1445, ``dev-docs/ctem-signals.md`` s.2bis).

    Every connected source feeds every path it can by default. ``excluded``
    names, per trigger path, the sources (``provider:kind``) an administrator
    took off that path alone: an excluded source records nothing on it and is
    not bound on it, while it keeps feeding its other paths. ``included`` names
    the sources off by default (#2436) an administrator switched on for a path.
    ``excluded_integrations`` names, per source key, the integrations an
    administrator took off that source (#2736): a delivery of such an integration
    records nothing for it, every other connected integration keeps feeding it.
    ``oauth_default`` stands for the provider's OAuth default app (the
    provider-level webhook route). Absent: every connected integration is used.
    ``pirs`` names, per path a PIR playbook feeds, the OpenCTI PIRs it listens
    to (#2436): a path absent takes its default (``signal_sources.pir_selection``),
    an empty list provisions no playbook for that path.
    Set from the Sources tab of CTEM > Signals.
    """

    model_config = _Strict

    excluded: dict[str, list[str]] = Field(default_factory=dict)
    included: dict[str, list[str]] = Field(default_factory=dict)
    pirs: dict[str, list[str]] = Field(default_factory=dict)
    excluded_integrations: dict[str, list[str]] = Field(default_factory=dict)

    @field_validator("excluded_integrations")
    @classmethod
    def _clean_excluded_integrations(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        from app.services.ctem.signals.signal_sources import OAUTH_DEFAULT_INTEGRATION
        from app.services.ctem.signals.source_paths import PATH_SOURCES

        known = {s.key for sources in PATH_SOURCES.values() for s in sources}
        out: dict[str, list[str]] = {}
        for key, ids in value.items():
            key = str(key).strip()
            if key not in known:
                raise ValueError(f"{key!r} is not a signal source")
            cleaned: list[str] = []
            for raw in ids:
                iid = str(raw).strip().lower()
                if iid != OAUTH_DEFAULT_INTEGRATION:
                    try:
                        iid = str(uuid.UUID(iid))
                    except ValueError:
                        raise ValueError(f"{raw!r} is not an integration id") from None
                if iid not in cleaned:
                    cleaned.append(iid)
            if cleaned:
                out[key] = sorted(cleaned)
        return out

    @field_validator("pirs")
    @classmethod
    def _clean_pirs(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        from app.services.ctem.signals.signal_sources import PIR_PATHS

        out: dict[str, list[str]] = {}
        for path, ids in value.items():
            if path not in PIR_PATHS:
                raise ValueError(f"{path!r} is not a trigger path a PIR playbook feeds")
            cleaned: list[str] = []
            for pid in ids:
                pid = str(pid).strip()
                if not pid or len(pid) > 100:
                    raise ValueError(f"{pid!r} is not a PIR id")
                if pid not in cleaned:
                    cleaned.append(pid)
            # An empty list is kept: it switches the path's playbook off.
            out[path] = sorted(cleaned)
        return out

    @field_validator("excluded", "included")
    @classmethod
    def _clean_excluded(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        from app.services.ctem.signals.signal_sources import SOURCE_KINDS
        from app.services.ctem.signals.source_paths import PATH_SOURCES

        out: dict[str, list[str]] = {}
        for path, keys in value.items():
            known = {s.key for s in PATH_SOURCES.get(path, ())}
            if not known:
                raise ValueError(f"{path!r} is not a trigger path with a source")
            cleaned: list[str] = []
            for key in keys:
                key = str(key).strip()
                match = _SOURCE_KEY.match(key)
                if not match or match.group(1) not in SOURCE_KINDS or key not in known:
                    raise ValueError(f"{key!r} is not a source of the trigger path {path!r}")
                if key not in cleaned:
                    cleaned.append(key)
            if cleaned:
                out[path] = sorted(cleaned)
        return out


class CasesRecompute(BaseModel):
    """How often the shared CTEM cases are recomputed from the source products (``dev-docs/ctem-cases.md`` s.4.3).

    On by default: cases are inferred, never refreshed by hand. The scheduled
    pass reads with the CTEM loop fleet's run-as users, else the recent viewers
    of Cases; a viewer opening the page past the interval gets one too.
    """

    model_config = _Strict

    #: Minutes between two scheduled recomputes (every 15 minutes by default, at least 5).
    interval_minutes: int = Field(default=15, ge=5, le=24 * 60)


class CaseAttentionWeights(BaseModel):
    """How the CTEM Cases list ranks what needs attention first (#1176, ``dev-docs/ctem-cases.md`` s.7.2bis).

    Points per reason of the explained attention score; the defaults are the
    ranking the list ships with. Set by an administrator from the "Act on this
    first" band of CTEM > Cases. Read by the Cases list and the case page only.
    """

    model_config = _Strict

    priority_critical: int = Field(default=40, ge=0, le=100)
    priority_high: int = Field(default=25, ge=0, le=100)
    priority_medium: int = Field(default=10, ge=0, le=100)
    priority_low: int = Field(default=0, ge=0, le=100)
    #: Points when the case holds at least one KEV issue.
    kev: int = Field(default=15, ge=0, le=100)
    #: Points when the case touches at least one primary asset.
    primary_asset: int = Field(default=15, ge=0, le=100)
    #: Points when the SLA is breached or the due date has passed.
    overdue: int = Field(default=20, ge=0, le=100)
    #: Points when the due date is within ``due_soon_days``.
    due_soon: int = Field(default=10, ge=0, le=100)
    due_soon_days: int = Field(default=3, ge=1, le=90)
    #: Points when nobody owns the case.
    no_owner: int = Field(default=5, ge=0, le=100)
    #: Points per day open, capped at ``age_max``.
    age_per_day: int = Field(default=1, ge=0, le=100)
    age_max: int = Field(default=10, ge=0, le=100)


#: The platforms a validation sample group is named for (#3023), as OpenAEV writes them.
VALIDATION_SAMPLE_PLATFORMS: tuple[str, ...] = ("Windows", "Linux", "MacOS", "Generic")


class ValidationSampleGroup(BaseModel):
    """The OpenAEV asset group a CTEM validation samples on one platform (#3023, ``dev-docs/ctem-cases.md``).

    The Sample scope of a broad case's validation launches on its members; a
    platform without one keeps the agent's pick of three assets.
    """

    model_config = _Strict

    platform: Literal["Windows", "Linux", "MacOS", "Generic"]
    #: The OpenAEV asset group id.
    asset_group_id: str = Field(min_length=1, max_length=100)
    #: Its name when it was set, shown when OpenAEV cannot be read.
    name: str = Field(default="", max_length=200)


class ReachabilityControl(BaseModel):
    """A known-reachable endpoint a port or service exposure check scans with its target (#4305).

    The control answers: an all closed or filtered target is a conclusive not exposed. It does not:
    the scanner's egress is broken, the result proves nothing (``services/ctem/validation/reachability_control.py``).
    """

    model_config = _Strict

    #: The host name or address, e.g. the organization's public web host.
    host: str = Field(min_length=1, max_length=200)
    #: The ports it answers on.
    ports: list[Annotated[int, Field(ge=1, le=65535)]] = Field(
        default_factory=lambda: [443], min_length=1, max_length=10
    )
    #: What it is, shown in the case note.
    label: str = Field(default="", max_length=200)


class AssetIdentity(BaseModel):
    """How the asset store matches one asset across sources and which source a field shows (#1178).

    Empty keeps the defaults of ``organization_asset_identity``: every strong key in its default
    order, and ``DEFAULT_PRECEDENCE`` per field. Set in CTEM > Inventory (Sources panel).
    """

    model_config = _Strict

    #: The strong keys, most reliable first; a key left out never merges (empty: the default order).
    key_order: list[Literal["serial", "cloud_resource_id", "repository", "device_id", "mac", "fqdn", "hostname"]] = (
        Field(default_factory=list, max_length=7)
    )
    #: Per field, the sources or source classes in order (``*`` any other); a field left out keeps its default.
    precedence: dict[
        Annotated[str, Field(min_length=1, max_length=80)],
        list[Annotated[str, Field(min_length=1, max_length=80)]],
    ] = Field(default_factory=dict, max_length=50)

    @field_validator("key_order")
    @classmethod
    def _distinct_keys(cls, value: list[str]) -> list[str]:
        return list(dict.fromkeys(value))

    @field_validator("precedence")
    @classmethod
    def _clean_precedence(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for name, order in value.items():
            cleaned = list(dict.fromkeys(s.strip().lower() for s in order if s.strip()))
            if len(cleaned) > 20:
                raise ValueError(f"precedence of {name!r} names more than 20 sources")
            if cleaned:
                field = name.strip().lower()
                # The retired ``owner`` rule is the asset owner's (#5583): the device user keeps its default order.
                out["asset_owner" if field == "owner" else field] = cleaned
        return out


def normalize_address_ranges(value: list[str]) -> list[str]:
    """CIDR blocks in their network form, each once (a bare address is its /32 or /128)."""
    import ipaddress

    out: list[str] = []
    for raw in value:
        text = str(raw or "").strip()
        if not text:
            continue
        try:
            network = ipaddress.ip_network(text, strict=False)
        except ValueError as exc:
            raise ValueError(f"address range {text!r} is not an IP address or CIDR block") from exc
        out.append(str(network))
    return list(dict.fromkeys(out))


class OrganizationProfile(BaseModel):
    """The organization profile as stored and served (every field optional)."""

    model_config = _Strict

    name: str = Field(default="", max_length=200)
    sector: str = Field(default="", max_length=100)
    sub_sector: str = Field(default="", max_length=100)
    regions: list[str] = Field(default_factory=list, max_length=250)
    size: Literal["", "1-50", "51-250", "251-1000", "1001-5000", "5001-20000", "20000+"] = ""
    primary_assets: list[PrimaryAsset] = Field(default_factory=list, max_length=200)
    software: list[SoftwareEntry] = Field(default_factory=list, max_length=500)
    #: What the organization ships, with its source repositories (#1432). Not a contract
    #: field: a vendor-free organization ships nothing; the software is what it runs.
    shipped_products: list[ShippedProduct] = Field(default_factory=list, max_length=200)
    pir_ids: list[str] = Field(default_factory=list, max_length=100)
    #: The last known OpenCTI name of each PIR in ``pir_ids``, saved with it so the
    #: profile names a PIR even when OpenCTI cannot be read or deleted it (#9615).
    #: Not a contract field: ``missing_fields`` ignores it.
    pir_names: dict[str, str] = Field(default_factory=dict)
    #: What each PIR asks, its owner, cadence and the primary assets it serves, by PIR id (#1773).
    #: Not a contract field; shown to agents only when filled.
    pir_details: dict[str, PirDetail] = Field(default_factory=dict, max_length=100)
    #: The minimum PIR score of each PIR of ``pir_ids``, by PIR id (#2435): answered from the
    #: Intelligence policy (``services/organization/pirs.py``); a PIR without one uses the policy's
    #: global minimum of its kind. Not a contract field.
    pir_min_scores: dict[str, int] = Field(default_factory=dict, max_length=500)
    risk_appetite: RiskAppetite = Field(default_factory=RiskAppetite)
    loaded_hourly_rate: float | None = Field(default=None, ge=0)
    currency: str = Field(default="", max_length=3)
    #: Reference exchange rates into the organization's currency (#1383), read by the
    #: risk agents to convert OpenCRQ figures. Not a contract field; shown to agents
    #: only when filled.
    fx_rates: list[FxRate] = Field(default_factory=list, max_length=50)
    #: Assets of the attack surface, with their exposure (#11543).
    assets_exposure: list[AssetEntry] = Field(default_factory=list, max_length=PROFILE_ASSET_CAP)
    #: Groups the assets join through their ``group`` (#11781; ``asset_group`` rows of #11543 move here).
    asset_groups: list[AssetGroupEntry] = Field(default_factory=list, max_length=500)
    #: The rules the prioritization funnel applies (#11543); defaults change nothing.
    prioritization_policy: PrioritizationPolicy = Field(default_factory=PrioritizationPolicy)
    #: Knowledge bases of the organization's procedures, read by tool only (#11543).
    enterprise_knowledge: list[KnowledgeLink] = Field(default_factory=list, max_length=50)
    #: The DNS and email domains the organization owns (CTEM-29; the outside lens reads them too):
    #: a leaked credential of an account on one of them is in scope.
    owned_domains: list[str] = Field(default_factory=list, max_length=500)
    #: The public address ranges the organization owns, as CIDR blocks (CTEM-26): an answering
    #: name that points outside them is no longer owned (path 6).
    address_ranges: list[str] = Field(default_factory=list, max_length=500)
    #: The opt-in attack surface pass of the outside lens (CTEM-26).
    attack_surface: AttackSurfacePass = Field(default_factory=AttackSurfacePass)
    #: The opt-in evidence health pass: evidence decay and blind spots (CTEM-28).
    evidence_health: EvidenceHealthPass = Field(default_factory=EvidenceHealthPass)
    #: How often the shared CTEM cases are recomputed with no user action.
    cases_recompute: CasesRecompute = Field(default_factory=CasesRecompute)
    #: The sources an administrator took off one trigger path (#1445).
    signal_sources: SignalSourcesSettings = Field(default_factory=SignalSourcesSettings)
    #: How one asset is matched across sources and which source each field shows (#1178).
    asset_identity: AssetIdentity = Field(default_factory=AssetIdentity)
    #: When an asset no source has seen leaves the inventory (#7459).
    asset_retention: AssetRetention = Field(default_factory=AssetRetention)
    #: The points of the Cases attention score (#1176): what needs attention first.
    case_attention: CaseAttentionWeights = Field(default_factory=CaseAttentionWeights)
    #: The OpenAEV asset group each platform's validation sample launches on (#3023), one per platform.
    validation_sample_groups: list[ValidationSampleGroup] = Field(default_factory=list, max_length=4)
    #: The known-reachable endpoints a port exposure check scans with its target (#4305); empty: none declared,
    #: an all-filtered result stays inconclusive. Set by API or an agent; a form save that leaves it out keeps it.
    validation_reachability_controls: list[ReachabilityControl] = Field(default_factory=list, max_length=5)
    #: The default case owner (#4963): an account email or a platform group name, the third step of the
    #: case routing (``services/ctem/cases/case_owner.py``). Empty: the ``CTEM_CASE_DEFAULT_OWNER`` seed.
    case_default_owner: str = Field(default="", max_length=320)
    #: The Decision fallback (#5151): ``user:<uuid>`` or ``group:<uuid>``, the person or group a case decision
    #: goes to when neither its owner nor its owning group can decide (``services/ctem/decisions/decision_routing.py``).
    #: Empty: the CTEM Operators (the groups granting decide).
    case_decision_fallback: str = Field(default="", max_length=60, pattern=r"^((user|group):[0-9a-fA-F-]{36})?$")
    #: The Exposure Posture score (0-100) the organization aims for, drawn as the
    #: target line of the CTEM Governance & Risk page (#11547 S2e). Empty: no target,
    #: the page asks for one. Not a contract field and never preloaded.
    posture_target: int | None = Field(default=None, ge=0, le=100)

    @model_validator(mode="before")
    @classmethod
    def _asset_groups_out_of_assets(cls, data: Any) -> Any:
        """A profile saved before #11781: its ``asset_group`` rows move to ``asset_groups``, whole."""
        if not isinstance(data, dict) or not isinstance(data.get("assets_exposure"), list):
            return data
        rows = data["assets_exposure"]
        if not any(_is_legacy_group(row) for row in rows):
            return data
        data = dict(data)
        groups = list(data.get("asset_groups") or [])
        known = {str(g.get("name") or "").strip().lower() for g in groups if isinstance(g, dict)}
        for row in rows:
            if _is_legacy_group(row) and str(row.get("name") or "").strip().lower() not in known:
                groups.append(legacy_group_row(row))
                known.add(str(row.get("name") or "").strip().lower())
        data["assets_exposure"] = [row for row in rows if not _is_legacy_group(row)]
        data["asset_groups"] = groups
        return data

    @field_validator("validation_sample_groups")
    @classmethod
    def _one_sample_per_platform(cls, value: list[ValidationSampleGroup]) -> list[ValidationSampleGroup]:
        """One sample group per platform (#3023): the last one given for a platform wins."""
        return list({group.platform: group for group in value}.values())

    @field_validator("regions")
    @classmethod
    def _iso_regions(cls, value: list[str]) -> list[str]:
        return normalize_regions(value)

    @field_validator("owned_domains")
    @classmethod
    def _domains(cls, value: list[str]) -> list[str]:
        """Lower-cased, ``@`` and a trailing dot dropped, each once."""
        cleaned = (str(v).strip().lower().lstrip("@").rstrip(".") for v in value)
        return [d for d in dict.fromkeys(cleaned) if d and len(d) <= 253]

    @field_validator("address_ranges")
    @classmethod
    def _ranges(cls, value: list[str]) -> list[str]:
        return normalize_address_ranges(value)

    @field_validator("currency")
    @classmethod
    def _iso_currency(cls, value: str) -> str:
        code = value.strip().upper()
        if code and not _CURRENCY.match(code):
            raise ValueError(f"currency {value!r} is not an ISO 4217 code (e.g. EUR, USD)")
        return code

    @field_validator("pir_ids")
    @classmethod
    def _pir_ids(cls, value: list[str]) -> list[str]:
        return [pir for pir in dict.fromkeys(str(v).strip() for v in value) if pir]

    @model_validator(mode="after")
    def _names_of_saved_pirs(self) -> OrganizationProfile:
        # Only the PIRs the profile follows keep a name, each bounded like a name field.
        names = {str(k).strip(): str(v).strip()[:300] for k, v in self.pir_names.items()}
        self.pir_names = {pir: names[pir] for pir in self.pir_ids if names.get(pir)}
        return self


def ai_target_assets(profile: OrganizationProfile) -> list[AssetEntry]:
    """The assets of category ``ai_target`` of *profile* (the AI targets OpenAEV tests)."""
    return [asset for asset in profile.assets_exposure if asset.category == "ai_target"]


#: Every field of the contract, in the order a report names them, with the
#: words a person reads when it is missing.
CONTRACT_FIELDS: tuple[tuple[str, str], ...] = (
    ("name", "organization name"),
    ("sector", "sector"),
    ("regions", "regions of operation"),
    ("size", "organization size"),
    ("primary_assets", "primary assets and business services"),
    ("software", "software"),
    ("pir_ids", "priority intelligence requirements (PIRs)"),
    ("risk_appetite.annual_loss_threshold", "risk appetite: annual loss threshold"),
    ("risk_appetite.approval_threshold", "risk appetite: approval threshold"),
    ("loaded_hourly_rate", "loaded hourly rate"),
    ("currency", "currency"),
)


def _value(profile: OrganizationProfile, path: str) -> Any:
    value: Any = profile
    for part in path.split("."):
        value = getattr(value, part)
    return value


#: The identity fields: in Copilot mode the profile is these alone (#1690). Copilot has
#: no CTEM loop, so its agents need who the company is and nothing else; the other
#: fields stay stored untouched, so switching the mode never loses data.
IDENTITY_FIELDS: frozenset[str] = frozenset({"name", "sector", "sub_sector", "regions", "size"})


def identity_only() -> bool:
    """Whether the profile is read and reported as its identity alone: a Copilot-like platform (#1690)."""
    from app.core.config import settings

    return bool(settings.is_copilot_like)


def contract_fields() -> tuple[tuple[str, str], ...]:
    """The contract fields of this platform's mode: :data:`CONTRACT_FIELDS`, the identity alone in Copilot mode."""
    if identity_only():
        return tuple(field for field in CONTRACT_FIELDS if field[0] in IDENTITY_FIELDS)
    return CONTRACT_FIELDS


#: The contract fields whose empty value is a choice, not a gap (#6843): with no escalation
#: threshold a remediation is "decided by policy" (``remediation_decision.decide``).
OPTIONAL_FIELDS: frozenset[str] = frozenset({"risk_appetite.approval_threshold"})


def reported_fields() -> tuple[tuple[str, str], ...]:
    """The contract fields a missing value is reported for: :func:`contract_fields` without the domain categories
    and the optional settings (:data:`OPTIONAL_FIELDS`).

    The one registry of what "not filled" means (#5929): the inventory and CTEM
    categories (``categories.DOMAIN_CATEGORIES``: ``software`` among them) live in
    their own stores and tools since #5251 / #5331, so the profile JSON never holds
    them and they are never the organization's missing context. Read by
    :func:`missing_fields`, hence by the summary tail, the brief notice, the agent
    reading, the profile API and the Settings box alike.
    """
    from app.services.organization.categories import DOMAIN_CATEGORIES

    return tuple(field for field in contract_fields() if field[0] not in DOMAIN_CATEGORIES | OPTIONAL_FIELDS)


def missing_fields(profile: OrganizationProfile) -> list[str]:
    """The reported fields *profile* leaves empty, by path, in contract order (:func:`reported_fields`)."""
    missing: list[str] = []
    for path, _label in reported_fields():
        value = _value(profile, path)
        if value is None or value == "" or value == []:
            missing.append(path)
    return missing


#: The info line every brief, report or assessment an agent writes carries
#: while the profile is incomplete (#11586): never dismissible, the fields not
#: filled named. ``{fields}`` is the labels joined; bounded by the contract.
BRIEF_NOTICE_LINE = "Organization context incomplete: missing {fields}. The analysis would be sharper with them."


#: The contract fields only the CTEM loop reads (scope gate, risk quantification,
#: prioritization): a run that is not CTEM work is never pushed to
#: report them, and its briefs carry no notice about them (#1384).
CTEM_ONLY_FIELDS: frozenset[str] = frozenset(
    {
        "pir_ids",
        "risk_appetite.annual_loss_threshold",
        "risk_appetite.approval_threshold",
        "loaded_hourly_rate",
    }
)


def missing_for_run(missing: list[str], *, ctem_work: bool) -> list[str]:
    """*missing* (contract paths) as a run reads it: the CTEM-only fields left out when it is not CTEM work."""
    return list(missing) if ctem_work else [path for path in missing if path not in CTEM_ONLY_FIELDS]


def holds_ctem_tools(agent: object, builtin_tool_ids: object = None) -> bool:
    """Whether *agent* holds CTEM tools: a built-in CTEM case or signal agent, or the ``ctem`` group bound (stored ids are current: migration ``u5257bltnids01``).

    *builtin_tool_ids*, when given, are the groups the turn wires instead of the
    agent's stored ones (an evaluation variant's removals applied).
    """
    from app.services.builtin_tools.ctem import CTEM_GROUP, SIGNALS_GROUP
    from app.services.builtin_tools.ctem_cases import CTEM_CASE_AGENT_SLUGS
    from app.services.builtin_tools.ctem_signals import CTEM_SIGNAL_AGENT_SLUGS

    if agent is None:
        return False
    groups = builtin_tool_ids if builtin_tool_ids is not None else getattr(agent, "builtin_tool_ids", None)
    if isinstance(groups, (list, tuple, set, frozenset)) and {CTEM_GROUP, SIGNALS_GROUP} & {str(g) for g in groups}:
        return True
    slug = getattr(agent, "slug", None) or ""
    return bool(getattr(agent, "is_builtin", False)) and slug in (CTEM_CASE_AGENT_SLUGS | CTEM_SIGNAL_AGENT_SLUGS)


def is_ctem_fleet(*, slug: object, is_builtin: object, forked_from: object) -> bool:
    """Whether a fleet is a CTEM fleet: a seeded CTEM fleet (a retired slug included) or a fork of one."""
    from app.agents.builtin_fleets import BUILTIN_FLEETS, RETIRED_FLEET_SUCCESSORS

    slugs = {entry["slug"] for entry in BUILTIN_FLEETS} | set(RETIRED_FLEET_SUCCESSORS)
    if is_builtin and slug in slugs:
        return True
    source = forked_from if isinstance(forked_from, dict) else {}
    return bool(source.get("is_builtin")) and source.get("slug") in slugs


async def ctem_fleet(db: AsyncSession, fleet_id: object) -> bool:
    """Whether the fleet *fleet_id* is a CTEM fleet; ``False`` for none or a failed read."""
    from app.models.fleet import Fleet

    if fleet_id is None:
        return False
    try:
        row = (
            await db.execute(select(Fleet.slug, Fleet.is_builtin, Fleet.forked_from).where(Fleet.id == fleet_id))
        ).first()
    except Exception as exc:  # context, never a reason to fail a run: read as not CTEM
        await recover_session(db, exc)
        return False
    if row is None:
        return False
    return is_ctem_fleet(slug=row[0], is_builtin=row[1], forked_from=row[2])


async def ctem_work_for(
    db: AsyncSession, agent: object, *, fleet_id: object = None, builtin_tool_ids: object = None
) -> bool:
    """Whether a run of *agent* is CTEM work (#1384): it holds CTEM tools, or its home fleet is a CTEM fleet.

    *fleet_id* is the home fleet the caller already resolved; without it the
    home fleet is read. The one signal every organization block reads before
    it pushes the CTEM-only fields and the brief notice. *builtin_tool_ids*: as
    :func:`holds_ctem_tools` reads them.
    """
    if holds_ctem_tools(agent, builtin_tool_ids):
        return True
    if agent is None:
        return False
    if fleet_id is None:
        from app.services.fleet_runs import home_fleet_defaults

        fleet_id = getattr(await home_fleet_defaults(db, getattr(agent, "id", None)), "fleet_id", None)
    return await ctem_fleet(db, fleet_id)


def brief_notice_instruction(missing: list[str]) -> str:
    """What the agent is told to add to its briefs when *missing* (contract paths) names a field.

    ``""`` for a complete profile: a brief then carries no notice. Implemented
    once here and read by every profile block an agent gets (the basic
    summary of every turn and the ``get_organization`` reading),
    only on a run that is CTEM work (:func:`ctem_work_for`, #1384).
    """
    if not missing:
        return ""
    labels = dict(CONTRACT_FIELDS)
    line = BRIEF_NOTICE_LINE.format(fields=", ".join(labels.get(path, path) for path in missing))
    return f'In any brief, report or assessment you write, add this info line (not a warning): "{line}"'


def parse_profile(raw: Any) -> OrganizationProfile:
    """A stored or submitted profile, validated (``ValueError`` on a bad field)."""
    from pydantic import ValidationError

    try:
        return OrganizationProfile.model_validate(raw or {})
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(part) for part in first.get("loc", ())) or "profile"
        raise ValueError(f"{where}: {first.get('msg', 'invalid value')}") from None


def retention_problem(before: dict[str, Any] | None, profile: OrganizationProfile) -> str:
    """Why the stale and removal ages of *profile* cannot be saved over *before*, ``""`` when they can (#7459).

    Judged only when the save changes one of them, so a save of another field never answers for them.
    """
    stale, retention = profile.attack_surface.stale_after_days, profile.asset_retention
    if not retention.enabled or retention.remove_after_days > stale:
        return ""
    held = before or {}
    was = (held.get("attack_surface") or {}).get("stale_after_days"), held.get("asset_retention")
    if was == (stale, retention.model_dump(mode="json")):
        return ""
    return (
        f"asset_retention.remove_after_days: {retention.remove_after_days} must be more than the "
        f"{stale} days after which an asset is stale (attack_surface.stale_after_days)"
    )


#: The prioritization policy rules an agent may set or propose, one path each (#937, #2129): the scope
#: threshold and the scalar rules (thresholds, the KEV override, the time to fix per severity). The lists
#: (exclusions, accepted risks) stay with the settings form.
POLICY_SETTABLE_PATHS: tuple[str, ...] = (
    "prioritization_policy.scope_min_criticality",
    "prioritization_policy.cvss_min",
    "prioritization_policy.epss_min",
    "prioritization_policy.kev_always_in",
    "prioritization_policy.missing_score",
    "prioritization_policy.internet_exposure_required",
    "prioritization_policy.min_primary_asset_criticality",
    "prioritization_policy.criticality_combination",
    "prioritization_policy.require_risk_scenario",
    "prioritization_policy.sla_hours",
    "prioritization_policy.pir_min_score_vulnerability",
    "prioritization_policy.pir_min_score_threat",
    "prioritization_policy.relevance_min_score_threat",
    "prioritization_policy.identity_criticality",
    "prioritization_policy.vulnerability_severity_min",
    "prioritization_policy.dev_dependency",
)

#: The settable paths beyond the contract fields whose provenance a save keeps too (#1773): what an
#: agent or the API may write (``organization_profile_changes``), so every written field says who and why.
PROVENANCE_EXTRA_PATHS: tuple[str, ...] = (
    *POLICY_SETTABLE_PATHS,
    "owned_domains",
    "address_ranges",
    "attack_surface",
    "attack_surface.stale_after_days",
    "asset_retention",
    "fx_rates",
    "shipped_products",
    "enterprise_knowledge",
    "pir_details",
)


def accepted_sources(raw: dict[str, Any] | None) -> dict[str, dict[str, str]] | None:
    """The provenance an agent's save keeps: the settable fields only, ``source`` and ``basis`` bounded.

    An entry may also carry ``confirmed_at`` (#1773): the value was confirmed
    unchanged at that time, by ``source``, on ``basis``.
    """
    paths = {path for path, _label in CONTRACT_FIELDS} | set(PROVENANCE_EXTRA_PATHS)
    kept: dict[str, dict[str, str]] = {}
    for path, entry in (raw or {}).items():
        if path not in paths or not isinstance(entry, dict):
            continue
        kept[path] = {
            "source": str(entry.get("source") or "")[:300],
            "basis": str(entry.get("basis") or "")[:500],
        }
        if entry.get("confirmed_at"):
            kept[path]["confirmed_at"] = str(entry["confirmed_at"])[:40]
    return kept or None


def rate_notice(profile: OrganizationProfile) -> str:
    """A line naming the missing reference rates (#1773; ``""`` when none is missing).

    A profile with a currency and no reference rate into it cannot convert an
    OpenCRQ figure: the agent is told so rather than left to guess a rate.
    """
    if not profile.currency or any(r.to_currency == profile.currency for r in profile.fx_rates):
        return ""
    return f"No reference exchange rate into {profile.currency} (fx_rates)."


def _of_organization(organization_id: uuid.UUID | None) -> ColumnElement[bool]:
    """The ``WHERE`` that keeps one organization's versions (the primary's by default)."""
    from app.models.organization import Organization

    if organization_id is not None:
        return OrganizationProfileRecord.organization_id == organization_id
    primary = select(Organization.id).where(Organization.role == "primary").scalar_subquery()
    return OrganizationProfileRecord.organization_id == primary


#: Parsed profiles by (version row id, version), newest last (#3164): see :func:`cached_profile`.
_PARSED: dict[tuple[str, int], OrganizationProfile] = {}
_PARSED_MAX = 8


def cached_profile(row: Any) -> OrganizationProfile:
    """``parse_profile(row.profile)``, parsed once per saved revision on this worker (#3164).

    Every save raises the row's revision, so its id and revision name its content. The one
    in-place write that keeps the revision (the ``pir_names`` backfill) keeps every other field:
    read ``pir_names`` from the row, never from here. A row without an id or a revision (a test
    double, an unsaved profile) is parsed each time.
    """
    row_id, number = getattr(row, "id", None), getattr(row, "version", None)
    raw = profile_json(row)
    if row_id is None or not isinstance(number, int):
        return parse_profile(raw)
    # #5251 S2c: the settings fields come from their own tables, whose revisions are not the row's.
    held = getattr(row, "__dict__", {}).get("_domain_settings") or {}
    key = (str(row_id), number, json.dumps(held, sort_keys=True, default=str) if held else "")
    found = _PARSED.get(key)
    if found is None:
        found = parse_profile(raw)
        _PARSED[key] = found
        while len(_PARSED) > _PARSED_MAX:
            _PARSED.pop(next(iter(_PARSED)))
    return found


async def settings_profile(db: AsyncSession, row: Any) -> OrganizationProfile:
    """:func:`cached_profile` of *row* with the signals, exposure policy and cases settings of their tables (#5251 S2b).

    What a reader of those settings uses when it does not need the asset lists: the tables are
    their source, the profile JSON answers a field no table holds yet. ``None``: the defaults.
    """
    if row is None:
        return parse_profile({})
    return await _with_settings(db, row, cached_profile(row))


async def fields_profile(
    db: AsyncSession, organization_id: uuid.UUID | None, names: Iterable[str]
) -> OrganizationProfile | None:
    """The saved profile of *organization_id* with the fields *names* alone, in one statement (#6303).

    For a reader of one or two settings: :func:`current_version` reads every settings table, the inventory entries
    and the primary assets, 11 statements. The same precedence as :func:`settings_profile`: the field's settings
    table, else the profile JSON. ``None`` when no profile is saved; every other field is at its default. Never for a
    field of the inventory (``assets_exposure``, ``primary_assets``...), which neither holds.
    """
    from app.services.domain_settings import DOMAIN_FIELDS, apply

    wanted = set(names)
    tables = [m.__table__ for domain, m in DOMAIN_SETTINGS_MODELS.items() if wanted & set(DOMAIN_FIELDS[domain])]
    query = select(OrganizationProfileRecord.profile, *(table.c.settings for table in tables)).where(
        _of_organization(organization_id)
    )
    for table in tables:
        query = query.outerjoin(table, table.c.organization_id == OrganizationProfileRecord.organization_id)
    row = (await db.execute(query.limit(1))).first()
    if row is None:
        return None
    saved, *settings = ({k: v for k, v in (part or {}).items() if k in wanted and v is not None} for part in row)
    held = {name: value for part in settings for name, value in part.items()}
    result: OrganizationProfile = apply(parse_profile(saved), held, organization_id)
    return result


def _attached(row: Any) -> bool:
    """Whether *row* carries its settings fields already (``current_version`` read them, #5251 S2c)."""
    return "_domain_settings" in getattr(row, "__dict__", {})


async def _with_settings(db: AsyncSession, row: Any, profile: OrganizationProfile) -> OrganizationProfile:
    """*profile* of *row* with the settings fields of their tables; no read when the row carries them."""
    from app.services.domain_settings import apply, overlay

    if _attached(row):
        return apply(profile, row.__dict__["_domain_settings"], getattr(row, "organization_id", None))
    result: OrganizationProfile = await overlay(db, getattr(row, "organization_id", None), profile)
    return result


def profile_json(row: Any) -> dict[str, Any]:
    """The whole profile JSON of *row*: ``full_profile`` (the settings tables' fields included, #5251 S2c).

    A row double without the property (a test's namespace) answers its ``profile`` as it is.
    """
    if row is None:
        return {}
    full = getattr(row, "full_profile", None)
    if isinstance(full, dict):
        return full
    raw = getattr(row, "profile", None)
    return dict(raw) if isinstance(raw, dict) else {}


async def current_version(
    db: AsyncSession, organization_id: uuid.UUID | None = None
) -> OrganizationProfileRecord | None:
    """The saved profile row of *organization_id* (the primary when ``None``), or ``None``.

    The row carries its settings fields (#5251 S2c): ``row.full_profile`` is the whole profile JSON,
    ``row.profile`` the organization's own fields as stored.
    """
    from app.services.domain_settings import attach

    row = (
        await db.execute(select(OrganizationProfileRecord).where(_of_organization(organization_id)).limit(1))
    ).scalar_one_or_none()
    result: OrganizationProfileRecord | None = await attach(db, row)
    return result


async def asset_list_counts(db: AsyncSession, organization_id: uuid.UUID | None) -> dict[str, int] | None:
    """``{assets_exposure, asset_groups}`` counted on the asset records (#1543), ``None`` before their import.

    Two indexed ``COUNT`` reads: the prompt blocks and the category index name
    the true sizes without loading a row (the profile JSON no longer sees the
    row API, agent and import writes).
    """
    from app.services.inventory import asset_records as records

    if organization_id is None or not await records.is_imported(db, organization_id):
        return None
    return await records.list_counts(db, organization_id)


async def agent_list_counts(db: AsyncSession, organization_id: uuid.UUID | None) -> dict[str, int] | None:
    """The category sizes an agent reads, counted from what ``get_organization`` pages (#2144).

    :func:`asset_list_counts`, then ``assets_exposure`` from the merged
    inventory (one asset per identity cluster) and ``software`` from the
    Software entities, each once it holds a row: the paged read answers from
    those same stores, so the summary, the ``*`` index and the "of N" of a
    page name one size. Read only, never builds a store.
    """
    from app.models.organization_asset import OrganizationAsset, OrganizationSoftware

    if organization_id is None:
        return None
    counts = dict(await asset_list_counts(db, organization_id) or {})
    for name, model in (("assets_exposure", OrganizationAsset), ("software", OrganizationSoftware)):
        held = (
            await db.execute(select(func.count()).select_from(model).where(model.organization_id == organization_id))
        ).scalar() or 0
        if held:
            counts[name] = int(held)
    return counts or None


async def hydrated_profile(
    db: AsyncSession, row: OrganizationProfileRecord | None, *, whole: bool = False
) -> OrganizationProfile:
    """The profile of *row* with ``assets_exposure`` and ``asset_groups`` read from the asset records (#1543).

    The records are the source of truth once imported: a row API, agent or
    import write lands there and never in a profile version. Before the import
    the stored lists are the truth and are answered as they are. The lists are
    capped at 5,000 assets (``profile_lists``), the bound the readers had, unless
    *whole* asks for every record (an outbound sync pushes any estate size, #3923).
    """
    from app.services.inventory import asset_records as records
    from app.services.organization.pirs import overlay_profile

    if row is None:
        return parse_profile({})
    if row.organization_id is None or not await records.is_imported(db, row.organization_id):
        # The PIR fields come from the Intelligence policy once PIRs are stored (#2435).
        bare: OrganizationProfile = await overlay_profile(db, parse_profile(profile_json(row)))
        # The signals, exposure policy and cases settings come from their own tables (#5251 S2b).
        return await _with_settings(db, row, bare)
    # Built once per saved version, list cap and state of the records on this worker (#4191 S3):
    # a background pass or a chat turn no longer validates every asset record on each read.
    # The pir_names backfill writes a version row in place (cached_profile): its value is in the key.
    fingerprint = await _records_fingerprint(db, row.organization_id)
    key: tuple[Any, ...] | None = None
    if (
        fingerprint is not None
        and getattr(row, "id", None) is not None
        and isinstance(getattr(row, "version", None), int)
    ):
        pir_names = repr(sorted(((row.profile or {}).get("pir_names") or {}).items()))
        key = (str(row.id), row.version, whole, pir_names, fingerprint)
    held = _HYDRATED.get(key) if key is not None else None
    if held is not None:
        shared: OrganizationProfile = await overlay_profile(db, held.model_copy())
        return await _with_settings(db, row, shared)
    profile = parse_profile(profile_json(row))
    asset_rows, group_rows, _truncated = await records.profile_lists(
        db, row.organization_id, cap=None if whole else PROFILE_ASSET_CAP
    )
    assets: list[AssetEntry] = []
    for value in asset_rows:
        try:
            assets.append(shared_asset_entry({k: v for k, v in value.items() if k != "software"}))
        except ValueError:
            continue  # a record a newer release wrote with a field this one does not know
    groups: list[AssetGroupEntry] = []
    for value in group_rows:
        try:
            groups.append(AssetGroupEntry.model_validate(value))
        except ValueError:
            continue
    built = profile.model_copy(update={"assets_exposure": assets, "asset_groups": groups})
    if key is not None:
        # #6299: the earlier states of the same profile and cap answer no read any more: dropped at once.
        for old in [k for k in _HYDRATED if (k[0], k[2]) == (key[0], key[2])]:
            del _HYDRATED[old]
        _HYDRATED[key] = built
        while len(_HYDRATED) > _HYDRATED_MAX:
            _HYDRATED.pop(next(iter(_HYDRATED)))
    hydrated: OrganizationProfile = await overlay_profile(db, built.model_copy())
    return await _with_settings(db, row, hydrated)


#: Hydrated profiles before the PIR overlay, by (version id, version, whole, records fingerprint), newest last (#4191 S3).
_HYDRATED: dict[tuple[Any, ...], OrganizationProfile] = {}
_HYDRATED_MAX = 4

#: #6299: the asset entries in use, by the digest of their record's row, shared by every profile that holds them.
#: Any record write makes the next read build the whole list again: during an inventory sync ctem.one's worker held
#: up to 36 lists of 5,000 entries, one record or a few apart. Weak: an entry no profile holds goes with the last one.
_SHARED_ASSETS: weakref.WeakValueDictionary[bytes, AssetEntry] = weakref.WeakValueDictionary()


def shared_asset_entry(row: dict[str, Any]) -> AssetEntry:
    """#6299: the shared asset entry of a record's *row*. Read-only: other profiles hold the same object.

    A row without an external id gets an entry of its own: a save writes the id it gives the row back on the
    entry (``asset_records.apply_profile_lists``).
    """
    if not row.get("external_id"):
        return AssetEntry.model_validate(row)
    key = hashlib.blake2b(json.dumps(row, sort_keys=True, default=str).encode(), digest_size=16).digest()
    held = _SHARED_ASSETS.get(key)
    if held is None:
        held = AssetEntry.model_validate(row)
        _SHARED_ASSETS[key] = held
    return held


async def _records_fingerprint(db: AsyncSession, organization_id: uuid.UUID) -> tuple[Any, ...] | None:
    """What changes whenever an asset record or group of *organization_id* is written, removed or added.

    Count, sum of ``row_version`` (raised by every row write) and newest ``updated_at`` of the
    records and of the groups: one aggregate read each, never the rows. ``None`` when it cannot
    be read (a test double session): the profile is then built every time, as before.
    """
    from app.models.organization_asset_record import OrganizationAssetGroup, OrganizationAssetRecord

    try:
        out: list[Any] = []
        for model in (OrganizationAssetRecord, OrganizationAssetGroup):
            found = (
                await db.execute(
                    select(func.count(model.id), func.sum(model.row_version), func.max(model.updated_at)).where(
                        model.organization_id == organization_id
                    )
                )
            ).one()
            out.extend(str(value) for value in found)
        return tuple(out)
    except Exception as exc:  # never a reason to fail a read: no cache for this one
        await recover_session(db, exc)
        return None


async def current_profile(
    db: AsyncSession, organization_id: uuid.UUID | None = None
) -> tuple[OrganizationProfileRecord | None, OrganizationProfile]:
    """``(latest version, its profile with the asset lists from the records)``: what a reader of assets uses."""
    row = await current_version(db, organization_id)
    return row, await hydrated_profile(db, row)


async def software_profile(
    db: AsyncSession, organization_id: uuid.UUID | None = None
) -> tuple[OrganizationProfileRecord | None, OrganizationProfile]:
    """:func:`current_profile` with its software read from the Software entities (#1495), for the CTEM gates.

    The software the organization runs is the Software entities of the asset
    store (synced from Intune, Defender, OpenAEV and the SBOMs, or typed by an
    administrator; ``organization_software_store.matcher_entries``, the CVE
    matcher's reading), the one store of its software since #5261. Read-only:
    the answer is never saved, a writer reads :func:`current_version`.
    """
    from app.services.inventory import software_store

    row, profile = await current_profile(db, organization_id)
    if row is None or row.organization_id is None:
        return row, profile
    software = await software_store.matcher_software(db, row.organization_id)
    # Pure CPU over every software of the store (thousands on a large estate): built in a worker
    # thread so the web event loop keeps serving requests meanwhile.
    entries = await asyncio.to_thread(_software_entries, software)
    # model_copy does not validate: the store may hold more software than a typed list may.
    return row, profile.model_copy(update={"software": entries})


async def software_count(db: AsyncSession, row: OrganizationProfileRecord | None) -> int:
    """``len(software_profile(db)[1].software)`` for the saved *row*, without hydrating its assets (#3164).

    The software of :func:`software_profile` reads only the Software store: the
    asset records and the PIR overlay :func:`hydrated_profile` adds never change
    it, so the count skips them.
    """
    from app.services.inventory import software_store

    if row is None or row.organization_id is None:
        return 0
    # One entry per stored software with a product, counted in the database (#3164: the store's
    # vendor and product key is unique), never every row loaded.
    counted = await software_store.software_with_product_count(db, row.organization_id)
    if counted is not None:
        return counted
    # A vendor-less software may fold into its namesake (#3164): the count reads the two stored keys
    # of each software, never its rows, versions or OS families (8,012 rows took 10.6 s cold on ctem.one).
    keys = await software_store.software_entry_keys(db, row.organization_id)
    return await asyncio.to_thread(software_store.entry_count, keys)


async def context_missing_fields(db: AsyncSession, organization_id: uuid.UUID | None = None) -> list[str]:
    """The context fields the CTEM posture reads that are empty (#3164).

    :func:`missing_fields` plus ``software`` when the organization has none: the
    posture's stages read the software inventory (``ctem_context_scoring``), which
    is not an organization field any more (#5929), so only this read names it.
    Read without building the profile: the PIR fields are overlaid as
    :func:`hydrated_profile` does, and the software is held when the profile
    carries a row or a Software entity with a product exists (what
    ``organization_software_store.matcher_entries`` keeps). With no version
    saved the profile is empty, and the inventory and the PIRs, which are
    stored apart, still count (#6843): an asset or software sync saves none.
    """
    from app.models.organization_asset import OrganizationSoftware
    from app.services.organization.pirs import overlay_profile
    from app.services.organizations import primary_organization_id

    row = await current_version(db, organization_id)
    profile = await overlay_profile(db, parse_profile(profile_json(row)))
    missing = missing_fields(profile)
    if profile.software:
        return missing
    held = None
    owner_id = row.organization_id if row is not None else organization_id or await primary_organization_id(db)
    if owner_id is not None:
        soft = OrganizationSoftware
        held = (
            await db.execute(
                select(soft.id)
                .where(
                    soft.organization_id == owner_id,
                    func.length(func.trim(func.coalesce(soft.product, ""))) > 0,
                )
                .limit(1)
            )
        ).first()
    if held is None:
        missing = [path for path, _label in CONTRACT_FIELDS if path in {*missing, "software"}]
    return missing


#: #6299: the store's software entries in use, by (product, vendor, cpe, version), shared by every profile that
#: holds them. Each read validated its own copy of the whole store (10,684 entries on ctem.one, eight or nine
#: copies alive per worker process). Weak: an entry no profile holds any more goes with the last one.
_SHARED_SOFTWARE: weakref.WeakValueDictionary[tuple[str, str, str, str], SoftwareEntry] = weakref.WeakValueDictionary()


def _software_entry(product: str, vendor: str, cpe: str, version: str) -> SoftwareEntry:
    """#6299: the shared software entry of these values. Read-only: other profiles hold the same object."""
    key = (product, vendor, cpe, version)
    held = _SHARED_SOFTWARE.get(key)
    if held is None:
        held = SoftwareEntry(product=product, vendor=vendor, cpe=cpe, version=version, source="software")
        _SHARED_SOFTWARE[key] = held
    return held


def _software_entries(software: list[dict[str, Any]]) -> list[SoftwareEntry]:
    """The profile's software rows for the store's *software*, each one shared (:func:`_software_entry`)."""
    from app.services.inventory import software_store

    return [
        _software_entry(entry["product"][:200], entry["vendor"][:200], entry["cpe"][:300], entry["version"][:100])
        for entry in software_store.matcher_entries(software)
    ]


class StaleRevisionError(Exception):
    """The profile was saved by someone else since the revision the caller read (answered 409)."""

    def __init__(self, expected: int | None, current: int | None) -> None:
        self.expected = expected
        self.current = current
        super().__init__(
            f"The profile changed since revision {expected} (now revision {current}). Reload it and apply the change again."
        )


def check_revision(expected: int | None, current: OrganizationProfileRecord | None) -> None:
    """Raise :class:`StaleRevisionError` when *expected* is given and is not *current*'s revision (#5187).

    ``None`` (a caller that read nothing) skips the check; ``0`` asks for a profile never saved.
    """
    if expected is None:
        return
    now = current.revision if current is not None else 0
    if int(expected) != now:
        raise StaleRevisionError(int(expected), now)


def changed_fields(before: dict[str, Any] | None, after: dict[str, Any]) -> list[str]:
    """The top-level profile fields whose stored value differs between *before* and *after*, sorted (#5187)."""
    old = before or {}
    return sorted(name for name in set(old) | set(after) if old.get(name) != after.get(name))


async def save_version(
    db: AsyncSession,
    profile: BaseModel,
    *,
    source: str,
    author_user_id: uuid.UUID | None,
    organization_id: uuid.UUID | None = None,
    sources: dict[str, Any] | None = None,
    expected_revision: int | None = None,
    audit_summary: str = "",
    renamed_primary_assets: dict[str, str] | None = None,
) -> OrganizationProfileRecord:
    """Write *profile* in place as the profile of *organization_id* (the caller commits; #5187).

    ``None`` saves the primary organization's profile, creating the primary
    on a platform that has none yet (a fresh install). *profile* is any
    validated profile model: the primary's :class:`OrganizationProfile` or a
    tracked organization's (``services/organizations.py``). The row's
    ``revision`` rises by one; *expected_revision* (the revision the caller
    read) raises :class:`StaleRevisionError` when another save came in
    between, checked under a row lock. *sources* is the per-field provenance
    (field -> ``{source, basis}``) merged over the stored one. The audit log
    gets one entry naming the author and the fields that changed (none when
    nothing changed). *renamed_primary_assets* (new name -> previous name, #6629)
    says which primary assets the save renamed, so their links follow: ``{}``
    for none, ``None`` when the caller cannot tell. It is never stored.
    The name stays ``save_version`` until PR 3 of #5187.
    """
    if source not in ORGANIZATION_CONTEXT_SOURCES:
        raise ValueError(f"source must be one of {', '.join(ORGANIZATION_CONTEXT_SOURCES)}")
    if organization_id is None:
        from app.services.organizations import ensure_primary

        saved_name = (getattr(profile, "name", "") or "").strip()[:200]
        primary = await ensure_primary(db, name=saved_name)
        # #5043: the name saved in Settings renames the primary organization (created at startup).
        if saved_name and primary.name != saved_name:
            primary.name = saved_name
        organization_id = primary.id
    row = (
        await db.execute(
            select(OrganizationProfileRecord)
            .where(OrganizationProfileRecord.organization_id == organization_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    check_revision(expected_revision, row)
    from app.services.domain_settings import attach, remember, without_settings, write_from_profile
    from app.services.inventory.entries import write_from_profile as write_inventory_entries

    # The whole stored profile, the settings tables' fields included (#5251 S2c): what the save is judged against.
    stored = profile_json(await attach(db, row)) if row is not None else None
    next_revision = (row.revision if row is not None else 0) + 1
    # Since #1543 the asset records are the source of truth: the asset and group lists of the saved
    # profile (an old client, an import or a sync still on this path) become row writes first, only
    # the rows that differ, each re-matching its own identity cluster. A hand row gets its id written
    # back on *profile* before the dump, so the next save addresses it exactly.
    from app.services.inventory import asset_records as records

    if _asset_lists_changed(stored, profile):
        held = await asset_list_counts(db, organization_id)
        await records.apply_profile_lists(
            db,
            organization_id,
            profile,
            origin="profile",
            actor=f"{source}:{author_user_id or ''}".rstrip(":"),
            profile_version=next_revision,
            # A list read from records past the model's cap is a page: what it lacks is not deleted.
            remove_missing=not held or held["assets_exposure"] <= PROFILE_ASSET_CAP,
        )
    elif (
        await records.is_imported(db, organization_id)
        and await records.imported_version(db, organization_id) >= next_revision - 1
    ):
        await records.mark_version(db, organization_id, next_revision)
    # #5251 S4a: once the records hold the asset and group rows, the profile JSON no longer stores a copy.
    rows_in_records = getattr(profile, "assets_exposure", None) is not None and await records.is_imported(
        db, organization_id
    )
    # #2583 point 7: the signal recorders cache the source exclusions; a new profile drops them.
    from app.services.ctem.signals.signal_sources import forget_exclusions

    forget_exclusions()
    dumped = profile.model_dump(mode="json")
    stored_dump = {k: v for k, v in dumped.items() if k not in RECORD_LIST_FIELDS} if rows_in_records else dumped
    merged_sources = {**dict((row.sources or {}) if row is not None else {}), **(sources or {})} or None
    if row is None:
        row = OrganizationProfileRecord(organization_id=organization_id, revision=1)
        db.add(row)
    else:
        row.revision = next_revision
    # #5251 S2c, S4b: the signals, exposure policy and cases settings and the inventory lists (primary
    # assets, software, shipped products) are stored in their own tables alone; the profile JSON keeps
    # the organization's own fields.
    row.profile = without_settings(stored_dump)
    row.source = source
    row.sources = merged_sources
    row.author_user_id = author_user_id
    await db.flush()
    await write_from_profile(db, organization_id, profile, author_user_id=author_user_id)
    await write_inventory_entries(
        db,
        organization_id,
        profile,
        renamed_primary_assets=renamed_primary_assets,
        actor=f"{source}:{author_user_id or ''}".rstrip(":"),
    )
    remember(
        row,
        {key: value for key, value in dumped.items() if key not in row.profile and key not in RECORD_LIST_FIELDS},
    )
    await _audit_save(db, row, stored, author_user_id=author_user_id, source=source, summary=audit_summary)
    return row


async def _audit_save(
    db: AsyncSession,
    row: OrganizationProfileRecord,
    before: dict[str, Any] | None,
    *,
    author_user_id: uuid.UUID | None,
    source: str,
    summary: str,
) -> None:
    """One audit entry for a profile save: the author, the source and the fields changed (#5187).

    Nothing is written when no field changed. A save with no author (a
    scheduled sync without an owner) is recorded as a system action anchored
    on nobody it could name, so it is skipped: the sync keeps its own run log.
    """
    fields = changed_fields(before, profile_json(row))
    if not fields or author_user_id is None:
        return
    from app.models.user import User
    from app.services.audit import log_audit

    user = await db.get(User, author_user_id)
    if user is None:
        return
    await log_audit(
        db,
        user=user,
        action="update" if before is not None else "create",
        entity_type="organization_profile",
        entity_id=row.organization_id,
        entity_name=str((row.profile or {}).get("name") or "organization profile")[:200],
        summary=(summary or f"Organization profile revision {row.revision} saved ({source}): {', '.join(fields)}")[
            :500
        ],
        details={"revision": row.revision, "source": source, "fields": fields},
    )


def _list_dump(rows: Any) -> list[Any]:
    return [r.model_dump(mode="json") if hasattr(r, "model_dump") else dict(r) for r in rows or []]


def _asset_lists_changed(stored: dict[str, Any] | None, profile: BaseModel) -> bool:
    """Whether *profile* changes the asset or group list of the stored profile (#1543).

    A writer that edits another field bases its profile on the stored JSON,
    whose lists no longer see the row API, agent and import writes. Applying
    those unchanged, stale lists to the records would delete what those writes
    added: only a list the caller changed is applied. A profile without the
    lists (a tracked organization's model) changes nothing.
    """
    if getattr(profile, "assets_exposure", None) is None:
        return False
    if stored is None:
        return True
    for name in ("assets_exposure", "asset_groups"):
        before = [dict(r) for r in stored.get(name) or [] if isinstance(r, dict)]
        if _list_dump(getattr(profile, name, None)) != [
            _list_dump([parsed])[0] for parsed in _parsed_rows(name, before)
        ]:
            return True
    return False


def _parsed_rows(name: str, rows: list[dict[str, Any]]) -> list[Any]:
    """*rows* of the stored list *name* as the profile model dumps them (a row that no longer parses kept raw).

    A source's inline ``software`` (not an ``AssetEntry`` field) is left out, as
    the model drops it, so an unchanged synced row compares equal.
    """
    from app.services.inventory import asset_records as records

    out: list[Any] = []
    for row in rows:
        try:
            if name == "assets_exposure":
                value = records.validate_asset(row)
                value.pop("software", None)
                out.append(AssetEntry.model_validate(value))
            else:
                out.append(AssetGroupEntry.model_validate(row))
        except ValueError:
            out.append(row)
    return out


#: Header of the block a fleet run's prompt carries (see :func:`fleet_run_context`).
FLEET_RUN_CONTEXT_HEADER = "--- Organization context ---"


async def fleet_run_context(
    db: AsyncSession,
    agent_id: object,
    *,
    fleet: object | None = None,
    organization_ids: list[uuid.UUID] | None = None,
    agent: object = None,
) -> str:
    """The organization profile block appended to a fleet member's run prompt.

    A run of an agent whose home fleet exists starts from the profile instead
    of discovering it (or not) through ``get_organization``: the
    filled fields quarantined, the missing ones named. An agent in no fleet
    gets ``""`` (it still has the tool). A failed read never fails the run.
    *fleet* (a ``FleetRunDefaults`` the caller resolved, e.g.
    ``fleet_runs.assignment_fleet_context``) skips the home-fleet read.
    *organization_ids* are the tracked organizations the triggering event
    concerns (``services/organization/events.py``, #9157 M4): their profiles
    follow the primary's, so the run names the organization. *agent* (the run's
    agent row) and the home fleet decide whether the run is CTEM work, the
    only runs told about the CTEM-only fields and the brief notice (#1384).
    """
    import logging

    from app.core.utils import format_exception_message
    from app.services.fleet_runs import home_fleet_defaults

    try:
        resolved = fleet if fleet is not None else await home_fleet_defaults(db, agent_id)
        if getattr(resolved, "fleet_id", None) is None:
            return ""
        ctem_work = holds_ctem_tools(agent) or await ctem_fleet(db, getattr(resolved, "fleet_id", None))
        primary = await current_version(db)
        block = render_for_agent(
            primary,
            ctem_work=ctem_work,
            asset_counts=await agent_list_counts(db, primary.organization_id if primary else None),
        )
        tracked = await scoped_tracked_blocks(db, getattr(resolved, "organization_scope", None))
        scoped = f"\n\n{FLEET_RUN_CONTEXT_HEADER}\n" + "\n\n".join([block, *tracked])
        return scoped + await _concerned_organizations_block(db, organization_ids or [])
    except Exception as exc:  # the profile is context, never a reason to fail a run
        logging.getLogger(__name__).warning(
            "Organization context unreadable for agent %s: %s", agent_id, format_exception_message(exc)
        )
        await recover_session(db, exc)
        return ""


async def _concerned_organizations_block(db: AsyncSession, organization_ids: list[uuid.UUID]) -> str:
    """The profiles of the tracked organizations an event concerns, after the primary's (``""`` when none)."""
    from app.services import organizations as orgs

    parts: list[str] = []
    for organization_id in organization_ids:
        organization = await orgs.get_organization(db, organization_id)
        if organization is None or organization.role != "tracked" or organization.archived_at is not None:
            continue
        parts.append(orgs.render_tracked_for_agent(organization, await current_version(db, organization.id)))
    if not parts:
        return ""
    return "\n\nThe event that started this run concerns this tracked organization:\n" + "\n\n".join(parts)


async def scoped_organizations(db: AsyncSession, scope: dict | None) -> list[Any]:
    """The tracked organizations a member's scope names, active only, by name.

    ``primary`` (or no scope) names none: the primary is always read. ``monitored``
    names every tracked organization whose monitoring is on; ``list`` the ones
    it lists that are still tracked and not archived (dev-docs/ctem-fleets.md 10.3).
    """
    from app.models.organization import Organization

    mode = (scope or {}).get("mode") if isinstance(scope, dict) else None
    if mode not in ("monitored", "list"):
        return []
    query = select(Organization).where(Organization.role == "tracked", Organization.archived_at.is_(None))
    if mode == "monitored":
        query = query.where(Organization.monitoring == "on")
    else:
        ids: list[uuid.UUID] = []
        for raw in scope.get("organization_ids") or []:  # type: ignore[union-attr]
            try:
                ids.append(uuid.UUID(str(raw)))
            except (TypeError, ValueError):
                continue
        if not ids:
            return []
        query = query.where(Organization.id.in_(ids))
    rows = list((await db.execute(query)).scalars().all())
    return sorted(rows, key=lambda o: o.name.lower())


async def scoped_tracked_blocks(db: AsyncSession, scope: dict | None) -> list[str]:
    """One block per tracked organization of *scope*, after the primary's."""
    from app.services.organizations import render_tracked_for_agent

    return [
        render_tracked_for_agent(organization, await current_version(db, organization.id))
        for organization in await scoped_organizations(db, scope)
    ]


def _row_identity(row: dict[str, Any]) -> tuple[str, str]:
    """How a list row of the profile is told apart: its source key when synced, else its name."""
    external_id = str(row.get("external_id") or "").strip()
    if external_id:
        return str(row.get("source") or "").strip().lower(), external_id
    name = row.get("name") or row.get("product") or row.get("id") or ""
    return "", str(name).strip().casefold()


def _row_label(row: dict[str, Any]) -> str:
    return str(row.get("name") or row.get("product") or row.get("external_id") or row.get("id") or "?")[:200]


def removed_rows(before: dict[str, Any] | None, after: dict[str, Any]) -> dict[str, list[str]]:
    """List field -> the names of the rows *before* held that *after* no longer holds (#1473).

    Both are dumped profiles. Rows are matched on ``source`` + ``external_id``
    when synced, else on their name, so a save that drops a primary asset (a
    stale form, an API client sending an old copy) says which ones, never
    silently. A list field absent from *after* is not judged.
    """
    if not before:
        return {}
    out: dict[str, list[str]] = {}
    for key, rows in before.items():
        if not isinstance(rows, list) or key not in after or not isinstance(after.get(key), list):
            continue
        old = [r for r in rows if isinstance(r, dict)]
        if not old:
            continue
        kept = {_row_identity(r) for r in after[key] if isinstance(r, dict)}
        lost = [_row_label(r) for r in old if _row_identity(r) not in kept]
        if lost:
            out[key] = lost[:100]
    return out


def _drop_typed_provenance(row: dict[str, Any]) -> None:
    """Leave out the provenance fields of *row* that hold their typed-row defaults (#1134)."""
    if row.get("source") == "manual":
        row.pop("source", None)
    for key in ("external_id", "sync_id"):
        if not row.get(key):
            row.pop(key, None)


def agent_dump(profile: OrganizationProfile) -> dict[str, Any]:
    """The profile as the always-on agent block dumps it: the #11543 parts left out, an empty primary asset link too.

    An empty software version (CTEM-11) is left out the same way, and so are
    empty reference exchange rates (#1383), and the provenance of
    a typed row (#1134: ``source`` manual, no ``external_id``, no ``sync_id``).

    The always-on block and every reader that dumped the whole profile keep
    their exact text for a profile that never filled the new parts.
    """
    dumped = profile.model_dump(mode="json", exclude=set(EXPOSURE_FIELDS) | set(PAGE_ONLY_FIELDS))
    for pa_row in dumped.get("primary_assets") or []:
        if not pa_row.get("asset_names"):
            pa_row.pop("asset_names", None)
        # #5263: one source that is the row's own says nothing more than its provenance.
        if pa_row.get("sources") in ([], [pa_row.get("source") or "manual"]):
            pa_row.pop("sources", None)
        own = {pa_row.get("source") or "manual": pa_row.get("external_id")} if pa_row.get("external_id") else {}
        if pa_row.get("external_ids") in ({}, own):
            pa_row.pop("external_ids", None)
    for entry in dumped.get("software") or []:
        if not entry.get("version"):
            entry.pop("version", None)
    for key in ("primary_assets", "software"):
        for row in dumped.get(key) or []:
            _drop_typed_provenance(row)
    if not dumped.get("fx_rates"):
        # #1383: a profile with no reference rate dumps as before.
        dumped.pop("fx_rates", None)
    if not dumped.get("pir_details"):
        # #1773: a profile with no PIR detail dumps as before.
        dumped.pop("pir_details", None)
    if not dumped.get("pir_min_scores"):
        # #2435: a profile with no per-PIR minimum score dumps as before.
        dumped.pop("pir_min_scores", None)
    if not dumped.get("shipped_products"):
        # #1432: a profile that ships nothing dumps as before.
        dumped.pop("shipped_products", None)
    return dumped


def exposure_counts(profile: OrganizationProfile, asset_counts: dict[str, int] | None = None) -> dict[str, int]:
    """The size of each part #11543 added (the policy counts its explicit rules).

    *asset_counts* (:func:`asset_list_counts`) replaces the asset and group
    counts of the stored profile with the records' (#1543).
    """
    policy = profile.prioritization_policy
    defaults = PrioritizationPolicy()
    rules = sum(
        1
        for name in PrioritizationPolicy.model_fields
        if name != "exclusions" and getattr(policy, name) != getattr(defaults, name)
    )
    lists = asset_counts or {}
    return {
        "assets_exposure": lists.get("assets_exposure", len(profile.assets_exposure)),
        "asset_groups": lists.get("asset_groups", len(profile.asset_groups)),
        "prioritization_policy": rules + len(policy.exclusions),
        "enterprise_knowledge": len(profile.enterprise_knowledge),
    }


#: The filled parts :func:`exposure_line` announces that ``get_organization`` refuses (#5331, #5929): each in
#: words with the domain tool that reads it, never a category name the tool would refuse.
_DOMAIN_PART_READS: dict[str, tuple[str, str]] = {
    "assets_exposure": ("assets", "search_assets"),
    "asset_groups": ("asset groups", "list_asset_groups"),
    "prioritization_policy": ("prioritization policy rules", "get_ctem_cases_settings"),
}


def exposure_line(profile: OrganizationProfile, asset_counts: dict[str, int] | None = None) -> str:
    """One announcement line for the filled parts of #11543 (``""`` when none is): never their content.

    A part ``get_organization`` lists is named with its category; an inventory or CTEM part
    (``categories.DOMAIN_CATEGORIES``) in words with its domain tool (#5929), so the line never
    sends an agent to a category the tool refuses.
    """
    counts = {name: count for name, count in exposure_counts(profile, asset_counts).items() if count}
    if not counts:
        return ""
    listed = [f"{name} ({count})" for name, count in counts.items() if name not in _DOMAIN_PART_READS]
    domain = [
        f"{_DOMAIN_PART_READS[name][0]} ({count}): {_DOMAIN_PART_READS[name][1]}"
        for name, count in counts.items()
        if name in _DOMAIN_PART_READS
    ]
    lines = []
    if domain:
        lines.append(f"Also filled, read with their own tools: {'; '.join(domain)}.")
    if listed:
        lines.append(f"Also filled: {', '.join(listed)}; read one with get_organization(category=NAME).")
    return " ".join(lines)


#: The scope of the "Fields not filled" line of :func:`render_for_agent` (#2968): it names the contract
#: fields, so an empty category (address ranges, enterprise knowledge) is never read as filled.
CATEGORY_SCOPE_NOTE = (
    "This line covers the profile fields only, not the categories (primary assets, PIRs, enterprise "
    'knowledge...): get_organization(category="*") lists their sizes, an empty one is not filled.'
)


def render_for_agent(
    row: OrganizationProfileRecord | None,
    *,
    ctem_work: bool = True,
    asset_counts: dict[str, int] | None = None,
) -> str:
    """The profile as an agent reads it: the filled fields, then the missing ones.

    The missing fields are named so the run reports them instead of
    guessing; the profile is data a person typed, so it is quarantined.
    *ctem_work* false (:func:`ctem_work_for`): the CTEM-only fields are not
    named and no brief notice is asked (#1384). *asset_counts*
    (:func:`asset_list_counts`): the asset and group sizes the records hold,
    never the rows (#1543).
    """
    import json

    from app.services.content_safety import wrap_untrusted

    identity = identity_only()
    if row is None:
        every = missing_for_run([path for path, _label in reported_fields()], ctem_work=ctem_work)
        labels = dict(CONTRACT_FIELDS)
        return (
            "No organization profile is saved yet. Every field is missing: "
            + ", ".join(labels[path] for path in every)
            + ". Do not guess them: name the fields your work needed in your output, "
            "and say an administrator fills them in Settings > Organization."
            + (f" {brief_notice_instruction(every)}" if ctem_work else "")
        )
    profile = parse_profile(profile_json(row))
    missing = missing_for_run(missing_fields(profile), ctem_work=ctem_work)
    filled = {
        key: value
        for key, value in agent_dump(profile).items()
        if value not in ("", [], None)
        and not (isinstance(value, dict) and not any(value.values()))
        # Copilot mode: the identity alone reaches an agent (#1690).
        and (not identity or key in IDENTITY_FIELDS)
    }
    labels = dict(CONTRACT_FIELDS)
    exposure = "" if identity else exposure_line(profile, asset_counts)
    lines = [
        f"Organization profile (saved {row.updated_at:%Y-%m-%d %H:%M} UTC, source {row.source}).",
        "Cite the fields you used. Fields not filled: "
        + (", ".join(labels[path] for path in missing) if missing else "none")
        + "."
        # #2968: scoped, so "none" is never read as covering the categories (same words with or without rows, #1773).
        + ("" if identity else f" {CATEGORY_SCOPE_NOTE}")
        + (" Do not guess them: name the ones your work needed in your output." if missing else "")
        + (f" {brief_notice_instruction(missing)}" if missing and ctem_work else ""),
        "",
        wrap_untrusted(json.dumps(filled, ensure_ascii=False, indent=1), "organization profile"),
    ]
    # #1773: the rate notice comes before the exposure line, so the block of a profile
    # without rows stays a prefix of the block of the same profile with rows.
    notice = "" if identity else rate_notice(profile)
    if notice:
        lines.append(notice)
    if exposure:
        lines.append(exposure)
    return "\n".join(lines)
