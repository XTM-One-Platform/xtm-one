# SPDX-License-Identifier: Apache-2.0

"""The inventory sources described as data: what each one is called, feeds and is trusted for (#6761).

One entry per source, read by the import dialog, the syncs, the merge of the asset records and the asset
page. No generic module names a source: it asks this catalog for a fact. A new source is one entry here and
one reader in ``inventory/connectors``.

Pure data, no I/O and no import of a reader, so any module of the inventory can read it.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Literal

#: The keys of :data:`INVENTORY_SOURCES`, in its order, as the API publishes them in its request types: a type
#: is written out, a test holds it equal to the catalog.
SourceKey = Literal[
    "openaev",
    "opencti",
    "opencrq",
    "intune",
    "defender",
    "tanium",
    "crowdstrike",
    "servicenow",
    "github",
    "gitlab",
    "wiz",
    "aws",
    "azure",
    "runzero",
    "gcp",
    "tenable",
    "qualys",
    "rapid7",
    "kubernetes",
    "entra",
    "okta",
    "prisma_cloud",
    "sentinelone",
    "snyk",
]


@dataclass(frozen=True)
class InventorySource:
    """What one source declares about itself."""

    #: The ``source`` of the rows it writes: stored, sent by the API, never renamed.
    key: str
    #: The name a person reads.
    name: str
    #: The module of ``inventory/connectors`` whose ``READER`` reads it.
    reader: str
    #: The rank class of its values when records merge (``mdm``, ``edr``, ``cmdb``, ``scm``, ``cspm``, ``vm``,
    #: ``idp``), empty for a source ranked under its own key.
    source_class: str = ""
    #: Section it feeds -> the filters it supports there, in the order the dialog shows them.
    sections: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    #: Its place among the sources of the ``asset_groups`` section; the other sections follow the catalog's order.
    group_rank: int = 0
    #: The asset categories its sync can write (#4605), read off its mapping; empty when it can write any.
    categories: tuple[str, ...] = ()
    #: It writes software documents on its own asset records, ranked by its class and not as an SBOM (#1251).
    writes_software: bool = False
    #: The page of one of its records, whatever the tenant (``{id}``).
    portal_route: str = ""
    #: The page of one of its records under the base URL its registration gives (``{id}``, ``{tenant}``).
    module_route: str = ""
    #: Its records live in a tenant its page needs; the key that carries it among the base URLs.
    tenant_key: str = ""
    #: The page of a record of any kind: (base URL, kind, id, tenant) -> its address, empty when that kind has none.
    record_page: Callable[[str, str, str, str], str] | None = None
    #: The key that carries the tenant of ``record_page`` among the base URLs, when one is known.
    record_tenant_key: str = ""
    #: Its route opens a record of any kind, not its assets alone.
    any_record_route: bool = False
    #: The hosts its record pages are on, beside the ones of its routes.
    record_hosts: tuple[str, ...] = ()
    #: A record's ``fields.url`` is the asset's own address, never its page in the source.
    url_is_the_asset: bool = False
    #: It answers the owners it was sent, so an unknown name of its own is never a suggestion to map (#5583).
    echoes_owners: bool = False
    #: Field -> its place among the classes and sources whose value wins when records merge, 1 the most trusted
    #: (``asset_identity.CLASS_RANKS`` holds the places of the classes). ``code_repository/status`` is that field
    #: of one subcategory, ``*`` a field no order names. A field left out ranks it with any other source.
    ranks: Mapping[str, int] = field(default_factory=dict)
    #: Its assets reference the EDR record of the same machine, so one follows the record it names (#6627).
    references_edr_records: bool = False
    #: Section -> why XTM One does not write it there, empty when an outbound sync does.
    pushes: Mapping[str, str] = field(default_factory=dict)
    #: What its push reports beyond the rows: ``matches`` (each asset matched to one it already holds),
    #: ``objects`` (the software, the installations and the findings sent as objects); empty for the rows alone.
    push_report: str = ""
    #: The key a profile saved before #5263 named its row by.
    saved_id_field: str = ""
    #: The host a bare ``owner/repo`` names. One source at most: a host is never guessed between two.
    bare_repository_host: str = ""


_SEARCH = ("search",)


def _openaev_page(base_url: str, kind: str, record_id: str, tenant: str) -> str:
    from app.integrations.providers.openaev.record_pages import record_page

    return record_page(base_url, kind, record_id, tenant)


#: In the order the dialog lists them.
INVENTORY_SOURCES: tuple[InventorySource, ...] = (
    InventorySource(
        key="openaev",
        name="OpenAEV",
        reader="openaev",
        sections={
            "assets": ("asset_groups", "tags", "category", "subcategory", "criticality", "platform"),
            "asset_groups": ("tags", "search"),
            "software": ("type",),
        },
        group_rank=1,
        module_route="/admin/assets/{id}",
        record_page=_openaev_page,
        record_tenant_key="openaev_tenant",
        echoes_owners=True,
        ranks={
            "os_family": 3,
            "os_version": 3,
            "os_build": 3,
            "software": 3,
            "criticality": 3,
            "internet_facing": 1,
            "category": 2,
            "subcategory": 2,
            "asset_owner": 2,
            "code_repository/internet_facing": 3,
            "code_repository/status": 3,
            "*": 2,
        },
        references_edr_records=True,
        pushes={
            # #1501: the AI target assets only; its endpoints are owned by its agents.
            "assets": "",
            # #1982 S1: the groups XTM One owns, members linked to its assets; its own groups are never touched.
            "asset_groups": "",
            "software": "OpenAEV software inventory is read from its agents.",
            "findings": "",
        },
    ),
    InventorySource(
        key="opencti",
        name="OpenCTI",
        reader="opencti",
        sections={
            "assets": (
                "labels",
                "markings",
                "created_by",
                "creator",
                "category",
                "subcategory",
                "criticality",
                "internet_facing",
                "environment",
                "platform",
                "created_after",
                "filter_group",
            ),
            "pirs": ("pir_ids",),
        },
        module_route="/dashboard/id/{id}",
        any_record_route=True,
        ranks={
            "criticality": 4,
            "category": 4,
            "subcategory": 4,
            "asset_owner": 4,
            "code_repository/status": 5,
            "*": 4,
        },
        pushes={
            "pirs": "Planned: OpenCTI PIR writes are not wired for syncs yet.",
            # #1982 S3: the assets XTM One owns as Systems, their software as Software and the installation as
            # ``uses``; only what the sync created is touched, the Systems of its connectors never are.
            "assets": "",
            "findings": "",
        },
        push_report="objects",
    ),
    InventorySource(
        # #4193: its supporting assets, so its criticality reaches the merged asset.
        key="opencrq",
        name="OpenCRQ",
        reader="opencrq",
        sections={
            "assets": ("tenant_id", "search", "category", "subcategory", "min_criticality"),
            # link_supporting_assets (#1591, on unless "false") is read by the link import, not by the preview;
            # listed so the add and edit dialogs of the Inventory source show its switch (#1754).
            "primary_assets": ("min_criticality", "tenant_id", "link_supporting_assets"),
        },
        module_route="/{tenant}/assets/{id}",
        tenant_key="opencrq_tenant",
        url_is_the_asset=True,
        echoes_owners=True,
        ranks={
            "criticality": 1,
            "internet_facing": 2,
            "category": 3,
            "subcategory": 3,
            "asset_owner": 3,
            "code_repository/internet_facing": 4,
            "code_repository/status": 4,
            "*": 3,
        },
        pushes={
            # #5263: inbound reads its PRIMARY assets, outbound writes the ones XTM One holds; its own are never
            # touched.
            "primary_assets": "",
            # #4230: written as supporting assets through its identity matcher (opencrq#669), so an asset it
            # already knows is never duplicated; the inbound side is #4193.
            "assets": "",
            "findings": "",
        },
        push_report="matches",
        saved_id_field="opencrq_asset_id",
    ),
    InventorySource(
        # #1251: devices, systems and software with versions; its groups are the Entra device groups (#1556).
        key="intune",
        name="Microsoft Intune",
        reader="microsoft",
        source_class="mdm",
        sections={
            "assets": ("operating_system", "compliance", "ownership", "last_seen_days", "include_owner"),
            "asset_groups": _SEARCH,
        },
        group_rank=2,
        categories=("host", "mobile_device"),
        writes_software=True,
        portal_route=(
            "https://intune.microsoft.com/#view/Microsoft_Intune_Devices/DeviceSettingsMenuBlade"
            "/~/overview/mdmDeviceId/{id}"
        ),
    ),
    InventorySource(
        # include_owner (#4911): the account the machine's logged-on users name, opt-in as for the MDM.
        key="defender",
        name="Microsoft Defender for Endpoint",
        reader="microsoft",
        source_class="edr",
        sections={"assets": ("os_platform", "health_status", "exposure_level", "last_seen_days", "include_owner")},
        categories=("host", "mobile_device"),
        writes_software=True,
        portal_route="https://security.microsoft.com/machines/v2/{id}",
    ),
    InventorySource(
        key="tanium",
        name="Tanium",
        reader="endpoint_reader",
        source_class="mdm",
        sections={"assets": ("operating_system", "last_seen_days", "skip_software"), "asset_groups": _SEARCH},
        group_rank=3,
        categories=("host", "mobile_device"),
        writes_software=True,
    ),
    InventorySource(
        key="crowdstrike",
        name="CrowdStrike",
        reader="endpoint_reader",
        source_class="edr",
        sections={"assets": ("platform", "last_seen_days", "filter_query"), "asset_groups": _SEARCH},
        group_rank=4,
        categories=("host", "mobile_device"),
    ),
    InventorySource(
        key="servicenow",
        name="ServiceNow",
        reader="endpoint_reader",
        source_class="cmdb",
        sections={"assets": ("ci_class", "operational_status", "query"), "asset_groups": _SEARCH},
        group_rank=5,
        categories=("host", "network_device", "mobile_device"),
    ),
    InventorySource(
        key="github",
        name="GitHub",
        reader="code",
        source_class="scm",
        sections={"assets": ("organizations", "include_archived", "include_forks", "skip_dependencies")},
        categories=("source_code",),
        writes_software=True,
        bare_repository_host="github.com",
        record_hosts=("github.com",),
    ),
    InventorySource(
        key="gitlab",
        name="GitLab",
        reader="code",
        source_class="scm",
        sections={"assets": ("groups", "include_archived", "include_forks", "skip_dependencies")},
        categories=("source_code",),
        writes_software=True,
        record_hosts=("gitlab.com",),
    ),
    InventorySource(
        # #3925: cloud workloads and their technologies; its groups are its projects.
        key="wiz",
        name="Wiz",
        reader="wiz",
        source_class="cspm",
        sections={
            "assets": ("entity_type", "cloud_platform", "subscription", "project", "skip_software"),
            "asset_groups": _SEARCH,
        },
        group_rank=6,
        categories=("host", "container_workload", "cloud_resource"),
        writes_software=True,
    ),
    InventorySource(
        key="aws",
        name="AWS",
        reader="aws",
        source_class="cspm",
        sections={"assets": ("resource_type", "regions"), "asset_groups": _SEARCH},
        group_rank=7,
        categories=("host", "container_workload", "cloud_resource", "network_device"),
        writes_software=True,
    ),
    InventorySource(
        key="azure",
        name="Microsoft Azure",
        reader="azure",
        source_class="cspm",
        sections={"assets": ("azure_type", "subscriptions"), "asset_groups": _SEARCH},
        group_rank=8,
        categories=("host", "container_workload", "cloud_resource", "web_application", "network_device"),
        writes_software=True,
    ),
    InventorySource(
        # #3929: an agentless inventory of the network, ranked as a CMDB; its groups are its sites.
        key="runzero",
        name="runZero",
        reader="runzero",
        source_class="cmdb",
        sections={"assets": ("search", "last_seen_days", "skip_software"), "asset_groups": _SEARCH},
        group_rank=16,
        categories=("host", "network_device", "mobile_device", "iot_ot_device"),
        writes_software=True,
    ),
    InventorySource(
        key="gcp",
        name="Google Cloud",
        reader="gcp",
        source_class="cspm",
        sections={"assets": ("gcp_type", "asset_query"), "asset_groups": _SEARCH},
        group_rank=9,
        categories=("host", "container_workload", "cloud_resource", "web_application", "network_device"),
        writes_software=True,
    ),
    InventorySource(
        # #3928 S2: what a scanner sees, with or without its agent; its groups are its tags.
        key="tenable",
        name="Tenable",
        reader="scanner_reader",
        source_class="vm",
        sections={"assets": ("scan_coverage", "last_seen_days", "skip_software"), "asset_groups": _SEARCH},
        group_rank=10,
        categories=("host", "network_device", "mobile_device"),
        writes_software=True,
    ),
    InventorySource(
        # #3928 S2b: no installed software in its list, nor in the next one's.
        key="qualys",
        name="Qualys",
        reader="scanner_reader",
        source_class="vm",
        sections={"assets": ("scan_coverage", "last_seen_days"), "asset_groups": _SEARCH},
        group_rank=11,
        categories=("host", "mobile_device"),
    ),
    InventorySource(
        key="rapid7",
        name="Rapid7 InsightVM",
        reader="scanner_reader",
        source_class="vm",
        sections={"assets": ("scan_coverage", "last_seen_days"), "asset_groups": _SEARCH},
        group_rank=12,
        categories=("host", "mobile_device"),
    ),
    InventorySource(
        # #3928 S3: the cluster's own view of its nodes, workloads and images, ranked with the cloud inventories.
        key="kubernetes",
        name="Kubernetes",
        reader="kubernetes",
        source_class="cspm",
        sections={"assets": ("k8s_type", "namespaces", "skip_software"), "asset_groups": _SEARCH},
        group_rank=13,
        categories=("container_workload",),
        writes_software=True,
    ),
    InventorySource(
        # #3928 S4: the privileged users, service principals, app registrations and groups of the tenant.
        key="entra",
        name="Microsoft Entra ID",
        reader="entra",
        source_class="idp",
        sections={"assets": ("entra_type", "include_all_users", "include_disabled")},
        categories=("identity",),
    ),
    InventorySource(
        # #3929: the admin role holders, users, groups and applications of the org.
        key="okta",
        name="Okta",
        reader="okta",
        source_class="idp",
        sections={"assets": ("okta_type", "include_all_users", "include_disabled")},
        categories=("identity",),
    ),
    InventorySource(
        # #3929: the cloud resources its CSPM scans; its groups are the cloud accounts.
        key="prisma_cloud",
        name="Prisma Cloud",
        reader="prisma",
        source_class="cspm",
        sections={"assets": ("cloud_platform", "subscription"), "asset_groups": _SEARCH},
        group_rank=15,
        categories=("host", "container_workload", "cloud_resource", "network_device"),
    ),
    InventorySource(
        # #3928 S5: agents and their installed applications; its groups are its sites and groups.
        key="sentinelone",
        name="SentinelOne",
        reader="sentinelone",
        source_class="edr",
        sections={"assets": ("platform", "last_seen_days", "skip_software"), "asset_groups": _SEARCH},
        group_rank=14,
        categories=("host", "mobile_device"),
        writes_software=True,
    ),
    InventorySource(
        # #3929: the repositories and container images it monitors, their SBOM as software.
        key="snyk",
        name="Snyk",
        reader="snyk",
        source_class="scm",
        sections={"assets": ("search", "skip_software")},
        categories=("container_workload", "source_code"),
        writes_software=True,
    ),
)

BY_KEY: dict[str, InventorySource] = {source.key: source for source in INVENTORY_SOURCES}
#: The sources that are a module registered with this instance: a record opens under the address registered.
MODULE_SOURCES: tuple[str, ...] = tuple(source.key for source in INVENTORY_SOURCES if source.module_route)
#: The host a bare ``owner/repo`` path names.
BARE_REPOSITORY_HOST: str = next(
    source.bare_repository_host for source in INVENTORY_SOURCES if source.bare_repository_host
)


def inventory_source(key: str) -> InventorySource | None:
    """The source of *key*, or ``None`` for a hand source, an agent's or an unknown one."""
    return BY_KEY.get((key or "").strip().lower())


def takes_filter(key: str, section: str, name: str) -> bool:
    """Whether the source of *key* declares the filter *name* for *section*."""
    source = BY_KEY.get(key)
    return source is not None and name in source.sections.get(section, ())


def sources_of_class(*classes: str) -> frozenset[str]:
    """The keys of the sources registered under one of *classes*."""
    return frozenset(source.key for source in INVENTORY_SOURCES if source.source_class in classes)


def sources_of(section: str) -> tuple[str, ...]:
    """The keys of the sources that feed *section*, in the order the dialog lists them."""
    feeding = [source for source in INVENTORY_SOURCES if section in source.sections]
    if section == "asset_groups":
        feeding.sort(key=lambda source: source.group_rank)
    return tuple(source.key for source in feeding)
