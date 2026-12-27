# SPDX-License-Identifier: Apache-2.0

"""Import one section of the organization profile from one connected platform (#11780).

The no-model path of Settings > Organization: the administrator picks a
section (assets, asset groups, software, primary assets, PIRs),
a source platform able to feed it (OpenAEV, OpenCTI, OpenCRQ), the filters
that source supports, and gets a preview before anything is written: the
source's own count of matching entities, then what the profile would gain
(new, updated, unchanged, skipped) with a sample of rows. Applying saves the
next version.

Rules:

- read with the administrator's own token (``_user_creds``), never another;
- a platform not connected or not readable is reported with the reason,
  never guessed, and never assumed installed;
- rows a person typed (``source`` ``manual``, ``csv`` or ``api`` on an asset,
  no platform id on an AI system or a primary asset) are never overwritten: an
  imported row with the same name is skipped and counted;
- an imported row carries ``source=<platform>`` and ``external_id``; a re-run
  with the same source updates its own rows only (matched by both);
- no model call.

Assets are typed on OpenAEV's category / subcategory taxonomy (#11781):
an OpenAEV asset keeps its own category, subcategory and criticality, and a
batch of OpenCTI Systems takes the category (or category/subcategory) picked
for the batch (:func:`batch_taxonomy`). Asset groups go to ``asset_groups``.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Collection
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.failures import FailureKind, failure
from app.core.utils import format_exception_message
from app.services.inventory.connectors.microsoft import os_family
from app.services.organization.profile import (
    ASSET_CRITICALITIES,
    ASSET_ENVIRONMENTS,
    ASSET_SUBCATEGORIES,
    ASSET_TAXONOMY,
    INTERNET_FACING,
    LEGACY_ASSET_TYPES,
    AssetEntry,
    AssetGroupEntry,
    OrganizationProfile,
    PrimaryAsset,
    SoftwareEntry,
)

logger = logging.getLogger(__name__)

Section = Literal["assets", "asset_groups", "software", "primary_assets", "pirs"]
Source = Literal[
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
    "snyk",
]

#: section -> the platforms that can feed it, in the order the dialog lists them.
SECTION_SOURCES: dict[str, tuple[str, ...]] = {
    "assets": (
        "openaev",
        "opencti",
        # #4193: OpenCRQ supporting assets, so OpenCRQ's criticality reaches the merged asset.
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
        # #3929: runZero asset discovery (unmanaged hosts, network gear, OT).
        "runzero",
        "gcp",
        "tenable",
        "qualys",
        "rapid7",
        # #3928 S3: the cluster, its nodes, workloads and images.
        "kubernetes",
        # #3928 S4: the privileged users, service principals, app registrations and groups of the tenant.
        "entra",
        # #3929: the admin role holders, users, groups and applications of the Okta org.
        "okta",
        # #3929: the cloud resources Prisma Cloud's CSPM scans (Asset Explorer).
        "prisma_cloud",
        # #3928 S5: SentinelOne agents and their installed applications.
        "sentinelone",
        # #3929: the repositories and container images Snyk monitors, their SBOM as software.
        "snyk",
    ),
    # #1556: Intune (Entra device groups), Tanium computer groups, Falcon host groups, ServiceNow services;
    # #3925: Wiz projects; #3928: the AWS account, the Azure subscriptions, the Google Cloud projects, Tenable, Qualys and
    # InsightVM tags, the Kubernetes namespaces, the SentinelOne sites and groups; #3929: the Prisma Cloud accounts
    # and the runZero sites.
    "asset_groups": (
        "openaev",
        "intune",
        "tanium",
        "crowdstrike",
        "servicenow",
        "wiz",
        "aws",
        "azure",
        "gcp",
        "tenable",
        "qualys",
        "rapid7",
        "kubernetes",
        "sentinelone",
        "prisma_cloud",
        "runzero",
    ),
    "software": ("openaev",),
    "primary_assets": ("opencrq",),
    "pirs": ("opencti",),
}
#: section -> the profile field it writes.
SECTION_FIELD: dict[str, str] = {
    "assets": "assets_exposure",
    "asset_groups": "asset_groups",
    "software": "software",
    "primary_assets": "primary_assets",
    "pirs": "pir_ids",
}
#: (section, source) -> the filters that source supports for that section, in the order the dialog shows them.
SOURCE_FILTERS: dict[tuple[str, str], tuple[str, ...]] = {
    ("assets", "openaev"): ("asset_groups", "tags", "category", "subcategory", "criticality", "platform"),
    ("assets", "opencti"): (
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
    # Microsoft endpoint sources (#1251): devices, OS and software with versions.
    ("assets", "intune"): ("operating_system", "compliance", "ownership", "last_seen_days", "include_owner"),
    # include_owner (#4911): the account the machine's logged-on users name, opt-in as for Intune.
    ("assets", "defender"): ("os_platform", "health_status", "exposure_level", "last_seen_days", "include_owner"),
    # Endpoint and CMDB sources (#1556): devices with their identity keys, Tanium software with versions.
    ("assets", "tanium"): ("operating_system", "last_seen_days", "skip_software"),
    ("assets", "crowdstrike"): ("platform", "last_seen_days", "filter_query"),
    ("assets", "servicenow"): ("ci_class", "operational_status", "query"),
    # Code sources: repositories as source_code assets, their SBOM as software.
    ("assets", "github"): ("organizations", "include_archived", "include_forks", "skip_dependencies"),
    ("assets", "gitlab"): ("groups", "include_archived", "include_forks", "skip_dependencies"),
    # Cloud workloads from the Wiz Security Graph (#3925), their technologies as software.
    ("assets", "wiz"): ("entity_type", "cloud_platform", "subscription", "project", "skip_software"),
    # AWS native resources (#3928): EC2, RDS, ELB, Lambda, EKS and S3 in the picked regions.
    ("assets", "aws"): ("resource_type", "regions"),
    # Azure native resources (#3928): Resource Graph over the reachable subscriptions.
    ("assets", "azure"): ("azure_type", "subscriptions"),
    # runZero discovered assets (#3929): the console's search syntax and a last-seen window.
    ("assets", "runzero"): ("search", "last_seen_days", "skip_software"),
    # Google Cloud native resources (#3928): Cloud Asset Inventory under the integration's scope.
    ("assets", "gcp"): ("gcp_type", "asset_query"),
    # Vulnerability scanner asset lists (#3928 S2): what the scanner sees, with or without its agent.
    ("assets", "tenable"): ("scan_coverage", "last_seen_days", "skip_software"),
    # Qualys host list and InsightVM assets (#3928 S2b): no installed software in either list.
    ("assets", "qualys"): ("scan_coverage", "last_seen_days"),
    ("assets", "rapid7"): ("scan_coverage", "last_seen_days"),
    # Kubernetes (#3928 S3): resource types, namespaces, and the workload images as software.
    ("assets", "kubernetes"): ("k8s_type", "namespaces", "skip_software"),
    # Entra ID identities (#3928 S4): the kinds, every user (not only the privileged ones), disabled accounts.
    ("assets", "entra"): ("entra_type", "include_all_users", "include_disabled"),
    # Okta identities (#3929): the kinds, every user (not only the admins), suspended accounts.
    ("assets", "okta"): ("okta_type", "include_all_users", "include_disabled"),
    # Prisma Cloud resources (#3929): the clouds and the cloud accounts.
    ("assets", "prisma_cloud"): ("cloud_platform", "subscription"),
    # SentinelOne (#3928 S5): agents by platform and last activity, their applications as software.
    ("assets", "sentinelone"): ("platform", "last_seen_days", "skip_software"),
    ("asset_groups", "openaev"): ("tags", "search"),
    ("asset_groups", "intune"): ("search",),
    ("asset_groups", "tanium"): ("search",),
    ("asset_groups", "crowdstrike"): ("search",),
    ("asset_groups", "servicenow"): ("search",),
    ("asset_groups", "wiz"): ("search",),
    ("asset_groups", "aws"): ("search",),
    ("asset_groups", "azure"): ("search",),
    ("asset_groups", "gcp"): ("search",),
    ("asset_groups", "tenable"): ("search",),
    ("asset_groups", "qualys"): ("search",),
    ("asset_groups", "rapid7"): ("search",),
    ("asset_groups", "kubernetes"): ("search",),
    ("asset_groups", "sentinelone"): ("search",),
    ("asset_groups", "prisma_cloud"): ("search",),
    ("asset_groups", "runzero"): ("search",),
    # Snyk targets (#3929): repositories and images by name, their project SBOMs as software.
    ("assets", "snyk"): ("search", "skip_software"),
    # #4193: OpenCRQ supporting assets (organization_context_opencrq_assets.FILTERS).
    ("assets", "opencrq"): ("tenant_id", "search", "category", "subcategory", "min_criticality"),
    ("software", "openaev"): ("type",),
    # link_supporting_assets (#1591, on unless "false") is read by the link import, not by the preview;
    # listed so the add and edit dialogs of the Inventory source show its switch (#1754).
    ("primary_assets", "opencrq"): ("min_criticality", "tenant_id", "link_supporting_assets"),
    ("pirs", "opencti"): ("pir_ids",),
}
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
#: OpenAEV endpoint platforms (the values of ``endpoint_platform``).
OPENAEV_PLATFORMS: tuple[str, ...] = (
    "Linux",
    "Windows",
    "MacOS",
    "iOS",
    "Android",
    "Container",
    "Service",
    "Generic",
    "Internal",
    "Unknown",
)
#: The limit an import passes its source readers: none (#3923). Every reader pages its source (200 to
#: 1,000 rows a request) until the last page, so any estate size is read; the bound only keeps the
#: readers' ``limit`` contract.
READ_ALL = 1 << 62
#: Rows of the preview sample.
SAMPLE_SIZE = 20
#: OpenCRQ criticality, lowest first; a threshold keeps it and everything above.
OPENCRQ_LEVELS: tuple[str, ...] = ("low", "medium", "high", "very_high")
#: OpenCRQ criticality -> primary asset criticality.
FROM_OPENCRQ: dict[str, str] = {"very_high": "critical", "high": "high", "medium": "medium", "low": "low"}
#: OpenAEV asset criticality -> profile criticality.
FROM_OPENAEV_CRITICALITY: dict[str, str] = {
    "critical": "critical",
    "very_high": "critical",
    "high": "high",
    "medium": "medium",
    "low": "low",
}


@dataclass
class SourceStatus:
    """Whether a platform can feed a section for this administrator, and why not."""

    source: str
    available: bool
    reason: str = ""
    #: The reason as a code the dialog words in the user's language (empty: word ``reason`` as given).
    reason_code: str = ""


@dataclass
class ReadResult:
    """What a source answered: the mapped rows, its own count, the error that stopped it."""

    rows: list[Any] = field(default_factory=list)
    #: The source's own count of matching entities (``totalElements``, ``globalCount``); ``None`` unknown.
    total: int | None = None
    error: str | None = None
    #: True when a reader stopped before the source's last page (kept for the readers' contract).
    truncated: bool = False
    #: Rows that took the batch type because the source gave them none (OpenCTI Systems without a category).
    batch_typed: int = 0
    #: Software per row ``external_id`` an endpoint source read (#1251), stored on the device record at save.
    software: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    #: Software entries read (all devices).
    software_rows: int = 0
    #: Devices whose software read failed: their stored software is kept (never read as "none").
    software_unread: set[str] = field(default_factory=set)
    #: Why the software read failed (devices still sync): said in the run status, never a silent zero.
    software_error: str = ""
    # #5219: no findings field: an inventory read never carries a finding. Each findings source has its own
    # reader and schedule (ctem_scanner_findings, ctem_code_findings_sync and the CTEM signal readers).
    #: Name and identity key per repository id (#1331, slice 4): the asset a dependency match lands on.
    repositories: dict[str, dict[str, str]] = field(default_factory=dict)
    #: Ids of this source whose stored rows belong to another layer (#1591: OpenCRQ supporting assets an older
    #: build imported as primary assets): removed by the import whoever wrote them, never kept as gone.
    superseded: set[str] = field(default_factory=set)
    #: #4186: rows that only update the stored record of the same ``(source, external_id)`` and never create
    #: one (a code repository the filters leave out because it is archived, read with its lifecycle). Their
    #: ids count as read: such a record is updated, never reported gone.
    update_only: list[Any] = field(default_factory=list)
    #: #5083: the repositories a code source's filters leave out (lower-cased ``owner/name`` to its kind).
    left_out: dict[str, str] = field(default_factory=dict)
    #: An asset group source (#1556): member asset ids per group ``external_id``, each group read whole.
    members: dict[str, list[str]] = field(default_factory=dict)
    #: The source whose asset records those member ids name.
    members_source: str = ""


@dataclass
class ImportPlan:
    """The preview of an import: counts, the sample, and the profile it would save."""

    section: str
    source: str
    source_total: int | None
    read: int
    new: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    #: Rows a previous import from this source wrote that this read no longer returns (left the source or the filters).
    gone: list[str] = field(default_factory=list)
    #: True when the administrator chose to remove the ``gone`` rows (default: they are kept).
    remove_gone: bool = False
    #: ``gone`` rows a sync kept because another writer wrote them (#1473): only its own rows go.
    gone_kept: list[str] = field(default_factory=list)
    #: #6723: the external ids of the kept asset records the sync wrote itself and this complete read no longer
    #: returns, not marked yet; and the marked ones this read returns. Written by :func:`apply_record_import`.
    missing: list[str] = field(default_factory=list)
    returned: list[str] = field(default_factory=list)
    #: How many records :func:`apply_record_import` newly marked, what the run says.
    newly_missing: int = 0
    #: Rows the source returned that the sync excludes (its ``excluded_external_ids``, #1134).
    excluded: list[str] = field(default_factory=list)
    #: Stored rows of an excluded id, removed by this plan whatever ``remove_gone`` says.
    excluded_removed: list[str] = field(default_factory=list)
    #: Stored rows of a superseded layer (#1591: primary assets an older build imported from OpenCRQ supporting
    #: assets), removed by this plan whatever ``remove_gone`` says.
    superseded: list[str] = field(default_factory=list)
    #: The sync writing the plan, stamped as ``sync_id`` on its rows (empty: a one-off import).
    sync_id: str = ""
    #: Rows that took the batch type (no category in the source).
    batch_typed: int = 0
    sample: list[dict[str, Any]] = field(default_factory=list)
    truncated: bool = False
    error: str | None = None
    profile: OrganizationProfile | None = None
    #: Software per device an endpoint source read (#1251); written by :func:`store_endpoint_software`.
    software: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    software_rows: int = 0
    #: Devices whose software read failed: :func:`store_endpoint_software` keeps their stored software.
    software_unread: set[str] = field(default_factory=set)
    #: #6836: the names of the first ``SAMPLE_SIZE`` of them, said on the run beside their count.
    software_unread_names: list[str] = field(default_factory=list)
    #: Why the software read failed for those devices (empty: every read answered).
    software_error: str = ""
    #: Name and identity key per repository id; dependencies matched to OpenCTI after the save.
    repositories: dict[str, dict[str, str]] = field(default_factory=dict)
    #: Assets and asset groups since #1543: the organization whose records the plan was made on. Applied
    #: by :func:`apply_record_import` as row writes (``writes``) and removals (``remove_refs``) by
    #: ``(source, external_id)``, never a profile version; ``profile`` stays ``None``.
    organization_id: uuid.UUID | None = None
    writes: list[dict[str, Any]] = field(default_factory=list)
    remove_refs: list[tuple[str, str]] = field(default_factory=list)
    #: Group memberships the source answered (#1556), written by :func:`apply_record_import`.
    members: dict[str, list[str]] = field(default_factory=dict)
    members_source: str = ""
    #: #5083: the repositories the code source's filters leave out, as :class:`ReadResult` reads them.
    left_out: dict[str, str] = field(default_factory=dict)
    #: #6609: the OS families (``macOS``) of the devices whose ``os_version`` this plan writes or changes.
    os_changed: set[str] = field(default_factory=set)

    @property
    def on_records(self) -> bool:
        return self.organization_id is not None

    @property
    def has_writes(self) -> bool:
        """A record plan that writes, marks or removes at least one row, or re-reads group memberships."""
        return bool(self.writes or self.remove_refs or self.members or self.missing or self.returned)

    def as_dict(self) -> dict[str, Any]:
        return {
            "section": self.section,
            "source": self.source,
            "source_total": self.source_total,
            "read": self.read,
            "counts": {
                "new": len(self.new),
                "updated": len(self.updated),
                "unchanged": len(self.unchanged),
                "skipped": len(self.skipped),
                "gone": len(self.gone),
                "excluded": len(self.excluded),
            },
            "new": self.new[:SAMPLE_SIZE],
            "updated": self.updated[:SAMPLE_SIZE],
            "skipped": self.skipped[:SAMPLE_SIZE],
            "gone": self.gone[:SAMPLE_SIZE],
            "gone_kept": self.gone_kept[:SAMPLE_SIZE],
            "superseded": self.superseded[:SAMPLE_SIZE],
            "excluded": self.excluded[:SAMPLE_SIZE],
            "remove_gone": self.remove_gone,
            "batch_typed": self.batch_typed,
            "software_rows": self.software_rows,
            "software_unread": len(self.software_unread),
            "software_error": self.software_error or None,
            "sample": self.sample,
            "truncated": self.truncated,
            "error": self.error,
            "error_reason": readable_error(self.source, self.error),
        }


# ── Mapping (no I/O) ──────────────────────────────────────────────────


_HTTP_STATUS = re.compile(r"HTTP (\d{3})")
_EXCEPTION_NAME = re.compile(r"[A-Z][A-Za-z]+(Error|Exception|Timeout)")


def readable_error(source: str, error: str | None) -> str | None:
    """The reason a preview shows under "could not be read" (#1556, UX round 1 B1), or ``None``.

    Only the forms the readers write themselves are answered: a refused read naming the permission,
    an integration not connected or without a credential, an HTTP status, a timeout or an exception
    name, each worded with the source's label. Any other text (a platform's own error body) is never
    shown, as before.
    """
    if not error:
        return None
    from app.services.inventory.connectors.groups import LABELS as GROUP_LABELS
    from app.services.inventory.sources import DISPLAY_NAMES

    label = GROUP_LABELS.get(source) or DISPLAY_NAMES.get(source) or source
    rest = error.strip()
    for prefix in (f"{source}:", f"{label}:", f"{DISPLAY_NAMES.get(source, source)}:"):
        if rest.startswith(prefix):
            rest = rest[len(prefix) :].strip()
            break
    if "refused the" in rest and rest.startswith((label, DISPLAY_NAMES.get(source, label))):
        return rest if rest.endswith(".") else f"{rest}."
    if " cannot feed " in rest and ":" in rest:
        # The pointer of refused_section_message (#1774), worded with the source's label.
        why = rest.split(":", 1)[1].strip().replace(f" of {source} ", f" of {label} ")
        return f"{label} cannot feed this section: {why}."
    if rest.startswith("no ") and "integration" in rest:
        return f"{rest[0].upper()}{rest[1:]}."
    if status := _HTTP_STATUS.fullmatch(rest):
        return f"{label} answered with HTTP status {status.group(1)}."
    if "Timeout" in rest and _EXCEPTION_NAME.fullmatch(rest):
        return f"{label} did not answer in time."
    if _EXCEPTION_NAME.fullmatch(rest) or rest == "no answer":
        return f"{label} could not be reached."
    return None


def refused_section_message(source: str, section: str) -> str:
    """Why *source* cannot feed *section*, and where its data comes in instead (harness gap x12-02, #1774).

    An endpoint or code source's software arrives with its Assets import (each device's or
    repository's software is stored on its asset and read in the CTEM Inventory Software tab).
    """
    from app.services.inventory.asset_store import ENDPOINT_SOFTWARE_FORMATS

    if section == "software" and source in ENDPOINT_SOFTWARE_FORMATS:
        return (
            f"{source} cannot feed {section}: its software comes with the Assets import of {source} "
            "(each device or repository keeps its software, read in the CTEM Inventory Software tab)"
        )
    feeds = [name for name, sources in SECTION_SOURCES.items() if source in sources]
    return f"{source} cannot feed {section}" + (f": it feeds {', '.join(feeds)}" if feeds else "")


def _yes_no(value: Any) -> str:
    if value is True:
        return "yes"
    if value is False:
        return "no"
    return "unknown"


def batch_taxonomy(batch_type: str) -> tuple[str, str] | None:
    """The (category, subcategory) a batch pick names: ``category`` or ``category/subcategory``.

    A flat type of #11543 (``database``, ``other``...) is still read through
    :data:`LEGACY_ASSET_TYPES`; anything else is ``None``.
    """
    category, _, subcategory = batch_type.strip().lower().partition("/")
    if category in ASSET_TAXONOMY and (not subcategory or ASSET_SUBCATEGORIES.get(subcategory) == category):
        return category, subcategory
    if category in LEGACY_ASSET_TYPES and not subcategory:
        return LEGACY_ASSET_TYPES[category]
    return None


#: OpenAEV ``endpoint_platform`` (lower-cased) -> the (category, subcategory) it stands for when the
#: endpoint names no subcategory of its own: a Windows or macOS endpoint is a workstation a person
#: uses (always reachable, :mod:`app.services.asset_reachability` rule 2), a Linux one a server.
PLATFORM_TAXONOMY: dict[str, tuple[str, str]] = {
    "windows": ("host", "workstation"),
    "macos": ("host", "workstation"),
    "linux": ("host", "server"),
    "ios": ("mobile_device", "smartphone"),
    "android": ("mobile_device", "smartphone"),
    "container": ("container_workload", "container"),
}


def openaev_asset_taxonomy(asset: dict[str, Any], batch_type: str = "") -> tuple[str, str]:
    """The (category, subcategory) of an OpenAEV asset: the batch's pick, else its own, lower-cased.

    An endpoint without a subcategory of its own takes the one its platform
    names (:data:`PLATFORM_TAXONOMY`) when that fits its category, so a
    Windows host is recognised as a user endpoint.
    """
    picked = batch_taxonomy(batch_type) if batch_type else None
    if picked:
        return picked
    category = str(asset.get("asset_category") or "").strip().lower()
    subcategory = str(asset.get("asset_subcategory") or "").strip().lower()
    from_platform = PLATFORM_TAXONOMY.get(str(asset.get("endpoint_platform") or "").strip().lower())
    if category in ASSET_TAXONOMY:
        if ASSET_SUBCATEGORIES.get(subcategory) == category:
            return category, subcategory
        return category, from_platform[1] if from_platform and from_platform[0] == category else ""
    if from_platform:
        return from_platform
    if asset.get("endpoint_platform"):
        return "host", ""
    return "generic_asset", ""


def openaev_asset(asset: dict[str, Any], batch_type: str = "") -> AssetEntry | None:
    """An OpenAEV asset (endpoint) as an ``assets_exposure`` row, or ``None`` without a name or id."""
    from app.services.xtm_one_authorship import OPENAEV, is_xtm_one_authored

    name = str(asset.get("asset_name") or "").strip()
    asset_id = str(asset.get("asset_id") or "").strip()
    if not name or not asset_id:
        return None
    if is_xtm_one_authored(asset, OPENAEV):
        return None  # #4641: an asset XTM One pushed to OpenAEV is never imported back
    category, subcategory = openaev_asset_taxonomy(asset, batch_type)
    criticality = str(asset.get("asset_criticality") or "").strip().lower()
    status = str(asset.get("asset_status") or "").strip().lower()
    return AssetEntry(
        name=name[:200],
        category=category,  # type: ignore[arg-type]
        subcategory=subcategory,
        criticality=criticality if criticality in ASSET_CRITICALITIES else "unknown",  # type: ignore[arg-type]
        internet_facing=_yes_no(asset.get("asset_internet_facing")),  # type: ignore[arg-type]
        source="openaev",
        external_id=asset_id[:200],
        # The hostname the agent reports (``asset_hostname``), an identity key beside the name.
        hostname=str(asset.get("asset_hostname") or "").strip()[:255],
        # #6627: the machine id of the EDR record a collector created it from, a link and never an identity key.
        edr_reference=str(asset.get("asset_external_reference") or "").strip()[:200],
        # Its addresses: the MACs a strong key, the IPs a weak one (possible matches only).
        mac=_openaev_list(asset.get("asset_mac_addresses")),
        # #4027: an agentless asset (a DNS-enumerated web application) may carry only the address
        # OpenAEV last saw it on; that one stands in when ``asset_ips`` is empty.
        ip=_openaev_list(asset.get("asset_ips")) or _openaev_list(asset.get("asset_seen_ip")),
        # The platform as an OS family named as the Microsoft sources name it (``Windows``, ``macOS``).
        os_family=openaev_os_family(asset.get("endpoint_platform")),
        last_seen=openaev_last_seen(asset.get("asset_last_seen")),
        status=status if status in OPENAEV_ASSET_STATUSES else "",  # type: ignore[arg-type]
        # #4186: the lifecycle a collector states (an archived or removed repository) as an inventory tag.
        tags=openaev_lifecycle_tags(asset),
        **openaev_ai_target_fields(asset) if category == "ai_target" else {},
    )


#: The lifecycle values (lower-cased) a collector's ``<prefix>_state`` metadata or ``<prefix>-state:`` tag
#: states, as the inventory lifecycle tag (``ctem_case_asset_retire.LIFECYCLE_TAGS``).
_OPENAEV_LIFECYCLE_STATES: dict[str, str] = {
    "archived": "archived",
    "deleted": "retired",
    "removed": "retired",
    "retired": "retired",
    "decommissioned": "decommissioned",
}


def openaev_lifecycle_tags(asset: dict[str, Any]) -> list[str]:
    """The inventory lifecycle tags an OpenAEV asset states through its collector (#4186), ``[]`` when none.

    Read from ``asset_metadata`` (the map collectors write: ``github_archived: true``,
    ``github_state: archived | deleted``, ``github_end_date``; any ``<prefix>_archived``,
    ``<prefix>_state`` or ``<prefix>_end_date``) and from tag names of the form
    ``<prefix>-state:<value>`` when the asset carries names rather than tag ids. An end date or a
    deleted state retires the asset; an archive archives it. A value in the future is not an end.
    """
    found: list[str] = []
    raw = asset.get("asset_metadata")
    metadata: dict[str, Any] = raw if isinstance(raw, dict) else {}
    now = datetime.now(UTC)
    for key, value in metadata.items():
        name = str(key).strip().lower()
        if name.endswith("_archived") and (value is True or str(value).strip().lower() == "true"):
            found.append("archived")
        elif name.endswith("_state"):
            tag = _OPENAEV_LIFECYCLE_STATES.get(str(value or "").strip().lower())
            if tag:
                found.append(tag)
        elif name.endswith("_end_date") and value not in (None, ""):
            ended = openaev_last_seen(value)
            if ended and datetime.fromisoformat(ended.replace("Z", "+00:00")) <= now:
                found.append("retired")
    for tag in asset.get("asset_tags") or []:
        label = str(tag.get("tag_name") if isinstance(tag, dict) else tag or "").strip().lower()
        prefix, sep, value = label.partition(":")
        if sep and prefix.endswith("-state"):
            mapped = _OPENAEV_LIFECYCLE_STATES.get(value.strip())
            if mapped:
                found.append(mapped)
    return list(dict.fromkeys(found))


#: OpenAEV ``ai_target_modality`` values an asset keeps, lower-cased.
_AI_MODALITIES: frozenset[str] = frozenset({"text", "vision", "audio", "multimodal"})


def openaev_ai_target_fields(asset: dict[str, Any]) -> dict[str, Any]:
    """The ``ai_target_*`` fields of an OpenAEV AI target an asset row keeps (#1501).

    Provider, endpoint, model and modality; the token, the configuration and the system
    prompt are never read (they may carry a credential).
    """
    from app.services.organization.profile import AI_TARGET_PROVIDERS

    provider = _lower(asset.get("ai_target_provider"))
    modality = _lower(asset.get("ai_target_modality"))
    return {
        "ai_target_provider": provider if provider in AI_TARGET_PROVIDERS else "",
        "ai_target_endpoint": str(asset.get("ai_target_endpoint") or "").strip()[:500],
        "ai_target_model": str(asset.get("ai_target_model") or "").strip()[:200],
        "ai_target_modality": modality if modality in _AI_MODALITIES else "",
    }


#: OpenAEV ``endpoint_platform`` values that name no operating system.
_OPENAEV_NO_PLATFORM: frozenset[str] = frozenset({"", "unknown", "generic", "internal"})


def openaev_os_family(platform: Any) -> str:
    """OpenAEV's ``endpoint_platform`` as an OS family, the names the Intune and Defender sources use."""
    text = str(platform or "").strip()
    return "" if text.lower() in _OPENAEV_NO_PLATFORM else os_family(text)


def _openaev_list(value: Any) -> list[str]:
    """A list field of an OpenAEV endpoint (``asset_ips``, ``asset_mac_addresses``), non-empty values, ten at most."""
    values = value if isinstance(value, list) else [value] if value else []
    return [text for text in dict.fromkeys(str(v).strip()[:64] for v in values if v is not None) if text][:10]


#: OpenAEV ``asset_status`` values (lower-cased) an asset row keeps (#1134 S4, CTEM-27).
OPENAEV_ASSET_STATUSES: frozenset[str] = frozenset({"active", "inactive", "agentless", "stale"})


def openaev_last_seen(value: Any) -> str:
    """OpenAEV's ``asset_last_seen`` (an ISO instant or epoch seconds) as ISO 8601 UTC, "" when unreadable."""
    if value is None or value == "":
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


def openaev_asset_group(group: dict[str, Any]) -> AssetGroupEntry | None:
    """An OpenAEV asset group as an ``asset_groups`` entry."""
    name = str(group.get("asset_group_name") or "").strip()
    group_id = str(group.get("asset_group_id") or "").strip()
    if not name or not group_id:
        return None
    description = str(group.get("asset_group_description") or "").strip()
    return AssetGroupEntry(
        name=name[:200], description=description[:1000], source="openaev", external_id=group_id[:200]
    )


def openaev_ai_target(asset: dict[str, Any]) -> AssetEntry | None:
    """An OpenAEV AI target as an asset of category ``ai_target``, every field kept (#1501; no forced kind)."""
    if not _lower(asset.get("asset_category")):
        asset = {**asset, "asset_category": "ai_target"}
    row = openaev_asset(asset)
    if row is None or row.category != "ai_target":
        return None
    return row


def _lower(value: Any) -> str:
    return str(value or "").strip().lower()


def opencti_system_has_type(node: dict[str, Any]) -> bool:
    """Whether a System names its own category or subcategory (else the batch type applies)."""
    return _lower(node.get("x_opencti_system_category")) in ASSET_TAXONOMY or bool(
        ASSET_SUBCATEGORIES.get(_lower(node.get("x_opencti_system_subcategory")))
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
    category = _lower(node.get("x_opencti_system_category"))
    subcategory = _lower(node.get("x_opencti_system_subcategory"))
    if category in ASSET_TAXONOMY:
        subcategory = subcategory if ASSET_SUBCATEGORIES.get(subcategory) == category else ""
    elif ASSET_SUBCATEGORIES.get(subcategory):
        category = ASSET_SUBCATEGORIES[subcategory]
    else:
        category, subcategory = batch_taxonomy(batch_type) or ("generic_asset", "")
    criticality = _lower(node.get("x_opencti_criticality"))
    environment = _lower(node.get("x_opencti_environment"))
    internet_facing = _lower(node.get("x_opencti_internet_facing"))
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
        owner=owner[:200],
        tags=tags[:50],
        source="opencti",
        external_id=system_id[:200],
    )


#: The four security needs of an OpenCRQ primary asset (``SECURITY_NEED_CRITERIA``), rated on :data:`OPENCRQ_LEVELS`.
OPENCRQ_SECURITY_NEEDS: tuple[str, ...] = ("availability", "integrity", "confidentiality", "traceability")


def primary_asset_level(asset: dict[str, Any]) -> str:
    """The highest security need of an OpenCRQ primary asset; ``""`` when none is rated (#1591)."""
    rated = [str(asset.get(need) or "").lower() for need in OPENCRQ_SECURITY_NEEDS]
    levels = [OPENCRQ_LEVELS.index(level) for level in rated if level in OPENCRQ_LEVELS]
    return OPENCRQ_LEVELS[max(levels)] if levels else ""


def opencrq_primary_asset(asset: dict[str, Any], min_level: str = "") -> PrimaryAsset | None:
    """An OpenCRQ PRIMARY asset (a business asset) as a profile primary asset row (#1591).

    The criticality is the highest of its four security needs (``very_high`` ->
    ``critical``); a primary asset with no need rated yet is ``high``, since
    OpenCRQ lists only what the business named as a primary asset. Its business
    function is the row's business service and its owner the owner. A
    *min_level* drops a primary asset whose rated needs all fall below it;
    one with no need rated is always kept. Supporting assets (the IT under a
    primary asset) are never rows of this section: they are inventory assets,
    linked to their primary asset by the link sync.
    """
    name = str(asset.get("name") or "").strip()
    asset_id = str(asset.get("id") or "").strip()
    if not name or not asset_id:
        return None
    level = primary_asset_level(asset)
    if level and min_level in OPENCRQ_LEVELS and OPENCRQ_LEVELS.index(level) < OPENCRQ_LEVELS.index(min_level):
        return None
    owner = asset.get("owner") if isinstance(asset.get("owner"), dict) else {}
    return PrimaryAsset(
        name=name[:200],
        business_service=str(asset.get("businessFunction") or "").strip()[:200],
        owner=str((owner or {}).get("name") or "").strip()[:200],
        criticality=FROM_OPENCRQ[level] if level else "high",  # type: ignore[arg-type]
        source="opencrq",
        external_id=asset_id[:200],
    )


# ── Merge (no I/O) ────────────────────────────────────────────────────


#: section -> (profile field, the row's name attribute, most rows the field holds, the fields a person may
#: set on a synced row that the source does not send: kept across runs as local enrichment, #1134).
SOURCED_FIELDS: dict[str, tuple[str, str, int, tuple[str, ...]]] = {
    # sensor_active_at: a silent sensor's last known activity is kept until the source reports activity (#5617).
    "assets": (
        "assets_exposure",
        "name",
        5000,
        ("environment", "asset_owner", "products", "group", "sensor_active_at"),
    ),
    "asset_groups": ("asset_groups", "name", 500, ("environment", "owner", "products", "description")),
    "primary_assets": ("primary_assets", "name", 200, ("owner", "business_service", "asset_names")),
}
#: Sections where a row of another source with the same name is a second record of the same thing:
#: added beside it, never skipped; the canonical asset store merges the records (#1178, S3).
MULTI_SOURCE_SECTIONS: frozenset[str] = frozenset({"assets"})
#: Fields kept from the stored row whatever the source sends: the source never owns them.
_ALWAYS_LOCAL: frozenset[str] = frozenset({"business_service", "asset_names"})


def _unread_names(read: ReadResult) -> list[str]:
    """#6836: the names of the rows whose software read failed, ``SAMPLE_SIZE`` at most, in name order."""
    if not read.software_unread:
        return []
    return sorted(r.name for r in read.rows if r.external_id in read.software_unread)[:SAMPLE_SIZE]


def plan_import(
    profile: OrganizationProfile,
    section: str,
    source: str,
    read: ReadResult,
    *,
    remove_gone: bool = False,
    excluded_ids: list[str] | None = None,
    sync_id: str = "",
) -> ImportPlan:
    """What importing *read* into *section* would do to *profile* (no I/O, *profile* untouched).

    Every list section is keyed on ``source`` + ``external_id`` (#1134). Rows
    this source wrote before that the read no longer returns are listed in
    ``gone``; they are removed when *remove_gone* (a sync's default since
    #1134). A truncated or failed read never removes anything: the rows past
    the cut are not known to be gone. A row whose id is in *excluded_ids* (the
    sync's exclusion list) is neither added nor kept.
    """
    plan = ImportPlan(
        section=section,
        source=source,
        source_total=read.total,
        read=len(read.rows),
        truncated=read.truncated,
        error=read.error,
        remove_gone=remove_gone and not read.truncated and not read.error,
        batch_typed=read.batch_typed,
        sync_id=sync_id[:64],
        software=read.software,
        software_rows=read.software_rows,
        software_unread=read.software_unread,
        software_unread_names=_unread_names(read),
        software_error=read.software_error,
        repositories=read.repositories,
    )
    draft = profile.model_copy(deep=True)
    if section in SOURCED_FIELDS and read.superseded and not read.error:
        _drop_superseded(draft, section, source, read.superseded, plan)
    if section in SOURCED_FIELDS:
        _merge_sourced(
            draft,
            section,
            read.rows,
            source,
            plan,
            {str(i) for i in excluded_ids or [] if str(i)},
            read.update_only,
        )
    elif section == "pirs":
        _merge_pirs(draft, read.rows, plan)
    plan.sample = [
        row.model_dump(mode="json") if hasattr(row, "model_dump") else row for row in read.rows[:SAMPLE_SIZE]
    ]
    plan.profile = draft
    return plan


def _drop_superseded(
    draft: OrganizationProfile, section: str, source: str, superseded: set[str], plan: ImportPlan
) -> None:
    """Remove the rows of *source* keyed on a *superseded* id (#1591), listed in ``superseded`` of the plan.

    A typed row merely linked to such an id (``source`` manual) is not a row of
    *source* and stays.
    """
    attr, name_key, _cap, _local = SOURCED_FIELDS[section]
    current: list[Any] = list(getattr(draft, attr))
    dropped = [r for r in current if r.source == source and r.external_id and r.external_id in superseded]
    if not dropped:
        return
    plan.superseded = [getattr(r, name_key) for r in dropped]
    gone = {id(r) for r in dropped}
    setattr(draft, attr, [r for r in current if id(r) not in gone])


def _merge_sourced(
    draft: OrganizationProfile,
    section: str,
    rows: list[Any],
    source: str,
    plan: ImportPlan,
    excluded: set[str],
    update_only: list[Any] | None = None,
) -> None:
    """Merge *rows* of *source* into a list section keyed on ``source`` + ``external_id`` (#1134).

    A row of this source updates its stored row, the local enrichment fields
    (:data:`SOURCED_FIELDS`) kept when the source sends none; a new row named
    like a row a person, an agent or another source wrote is skipped (never
    overwritten), except an asset: a row of another source named alike is a
    second record of the same thing, added beside it for the canonical asset
    store to merge by identity (#1178, S3); a row of the sync's exclusion list
    is left out, and so is its stored copy.
    """
    attr, name_key, cap, local = SOURCED_FIELDS[section]
    current: list[Any] = list(getattr(draft, attr))
    others: list[Any] = []
    by_key = {(r.source, r.external_id): i for i, r in enumerate(current) if r.external_id}
    multi = section in MULTI_SOURCE_SECTIONS
    names = {getattr(r, name_key).casefold() for r in current if not multi or r.source == source}
    stamp = {"sync_id": plan.sync_id} if plan.sync_id else {}
    read_ids: set[str] = set()
    for row in update_only or []:
        # #4186: an archived repository the filters leave out updates its stored row, never adds one.
        read_ids.add(row.external_id)
        index = by_key.get((source, row.external_id))
        if index is None or row.external_id in excluded:
            continue
        before = current[index]
        kept = {
            f: getattr(before, f) for f in local if f in _ALWAYS_LOCAL or (not getattr(row, f) and getattr(before, f))
        }
        merged = row.model_copy(update={**kept, "sync_id": plan.sync_id or before.sync_id})
        if merged == before:
            plan.unchanged.append(getattr(row, name_key))
        else:
            current[index] = merged
            plan.updated.append(getattr(row, name_key))
    for row in rows:
        name = getattr(row, name_key)
        read_ids.add(row.external_id)
        if row.external_id in excluded:
            plan.excluded.append(name)
            continue
        index = by_key.get((source, row.external_id))
        if index is not None:
            before = current[index]
            kept = {
                f: getattr(before, f)
                for f in local
                if f in _ALWAYS_LOCAL or (not getattr(row, f) and getattr(before, f))
            }
            merged = row.model_copy(update={**kept, "sync_id": plan.sync_id or before.sync_id})
            if merged == before:
                plan.unchanged.append(name)
            else:
                current[index] = merged
                plan.updated.append(name)
            continue
        if name.casefold() in names and not (multi and row.external_id):
            # #5617: a sourced asset row is keyed by (source, external_id), never by its name.
            plan.skipped.append(name)
            continue
        current.append(row.model_copy(update=stamp))
        names.add(name.casefold())
        plan.new.append(name)
    dropped: set[int] = set()
    if excluded:
        stored = [r for r in current if r.source == source and r.external_id in excluded]
        plan.excluded_removed = [getattr(r, name_key) for r in stored]
        dropped |= {id(r) for r in stored}
    if not plan.truncated and not plan.error:
        gone = [
            r
            for r in current
            if r.source == source and r.external_id and r.external_id not in read_ids and id(r) not in dropped
        ]
        plan.gone = [getattr(r, name_key) for r in gone]
        if plan.remove_gone:
            # A sync removes only the rows it wrote itself (#1473): a row another
            # writer keyed on this source (a reconcile pull, a one-off import, a
            # row read as a platform row) is reported gone and kept.
            owned = [r for r in gone if not plan.sync_id or r.sync_id == plan.sync_id]
            plan.gone_kept = [getattr(r, name_key) for r in gone if id(r) not in {id(o) for o in owned}]
            dropped |= {id(r) for r in owned}
    if dropped:
        current = [r for r in current if id(r) not in dropped]
    setattr(draft, attr, (others + current)[:cap])


#: Sections whose rows are asset records since #1543 (planned and written by ``(source, external_id)``).
RECORD_SECTIONS: frozenset[str] = frozenset({"assets", "asset_groups"})


@dataclass
class StoredRow:
    """A stored record of the import's source, as :func:`plan_record_import` needs it."""

    external_id: str
    name: str
    sync_id: str = ""


def _note_os_change(plan: ImportPlan, row: dict[str, Any], before: dict[str, Any] | None) -> None:
    """#6609: keep in *plan* the OS family of *row* when its ``os_version`` is new or differs from *before*."""
    from app.services.ctem_primary_assets import device_platform

    version = str(row.get("os_version") or "").strip()
    if version and version != str((before or {}).get("os_version") or "").strip():
        family = device_platform(str(row.get("os_family") or ""))
        if family:
            plan.os_changed.add(family)


def plan_record_import(
    section: str,
    source: str,
    read: ReadResult,
    *,
    validate: Any,
    stored: dict[tuple[str, str], dict[str, Any]],
    names: dict[str, str],
    source_rows: list[StoredRow],
    remove_gone: bool = False,
    excluded_ids: list[str] | None = None,
    sync_id: str = "",
    organization_id: uuid.UUID,
    marked: Collection[str] = (),
) -> ImportPlan:
    """What importing *read* into the asset or group records does (no I/O, #1543).

    The merge rules of :func:`_merge_sourced`, against the records instead of
    the profile: *stored* holds the records the read rows address, by
    ``(source, external_id)``, as profile rows; *names* the name keys a new row
    would clash with (for assets, the records of *source* only); *source_rows*
    every record of *source* (read only when gone rows can be known: a
    complete read, or a sync's exclusion list). *validate* is the record
    service's validation, so a row equal to its record is ``unchanged`` and
    never written. No cap: the tables hold what the profile could not.

    #6723: *marked* holds the external ids of the records already marked as no longer returned. A complete read of a
    sync marks the asset records it wrote itself and keeps; any read that returns a marked record clears it.
    """
    from app.services.inventory.rows import name_key

    plan = ImportPlan(
        section=section,
        source=source,
        source_total=read.total,
        read=len(read.rows),
        truncated=read.truncated,
        error=read.error,
        remove_gone=remove_gone and not read.truncated and not read.error,
        batch_typed=read.batch_typed,
        sync_id=sync_id[:64],
        software=read.software,
        software_rows=read.software_rows,
        software_unread=read.software_unread,
        software_unread_names=_unread_names(read),
        software_error=read.software_error,
        repositories=read.repositories,
        organization_id=organization_id,
        members={} if read.error else read.members,
        members_source=read.members_source,
        left_out={} if read.error else dict(read.left_out),
    )
    excluded = {str(i) for i in excluded_ids or [] if str(i)}
    _attr, name_attr, _cap, local = SOURCED_FIELDS[section]
    taken = dict(names)
    read_ids: set[str] = set()
    seen: set[str] = set()
    for row, only_update in [(r, False) for r in read.rows] + [(r, True) for r in read.update_only]:
        value = row.model_dump(mode="json") if hasattr(row, "model_dump") else dict(row)
        name = str(value.get(name_attr) or "")
        external_id = str(value.get("external_id") or "")
        read_ids.add(external_id)
        if external_id in excluded:
            if not only_update:
                plan.excluded.append(name)
            continue
        if external_id in seen:
            continue  # a source answering one id twice: the first row counts, as in the profile merge
        seen.add(external_id)
        before = stored.get((source, external_id))
        if before is None and only_update:
            continue  # #4186: an archived repository the filters leave out is never added, only updated
        if before is not None:
            kept = {f: before.get(f) for f in local if f in _ALWAYS_LOCAL or (not value.get(f) and before.get(f))}
            merged = validate({**value, **kept, "sync_id": plan.sync_id or before.get("sync_id") or ""})
            if merged == before:
                plan.unchanged.append(name)
            else:
                plan.writes.append(merged)
                plan.updated.append(name)
                _note_os_change(plan, merged, before)
            continue
        if name_key(name) in taken and not (section in MULTI_SOURCE_SECTIONS and external_id):
            # #5617: an asset row of a source carries its own id: two machines of one source named
            # alike (same model, OS-derived name) are two records, never one skipped. Groups keep one per name.
            plan.skipped.append(name)
            continue
        taken[name_key(name)] = source
        plan.writes.append(validate({**value, **({"sync_id": plan.sync_id} if plan.sync_id else {})}))
        plan.new.append(name)
        _note_os_change(plan, plan.writes[-1], None)
    dropped: set[str] = set()
    if excluded:
        gone_excluded = [r for r in source_rows if r.external_id in excluded]
        plan.excluded_removed = [r.name for r in gone_excluded]
        dropped = {r.external_id for r in gone_excluded}
    if not plan.truncated and not plan.error:
        gone = [r for r in source_rows if r.external_id not in read_ids and r.external_id not in dropped]
        plan.gone = [r.name for r in gone]
        if section == "assets" and plan.sync_id and not plan.remove_gone:
            # #6723: only the records this sync wrote: another sync of the source, an import or a person keeps its own.
            plan.missing = sorted(
                r.external_id for r in gone if r.sync_id == plan.sync_id and r.external_id not in marked
            )
        if plan.remove_gone:
            # A sync removes only the rows it wrote itself (#1473), as the profile merge does.
            owned = [r for r in gone if not plan.sync_id or r.sync_id == plan.sync_id]
            owned_ids = {r.external_id for r in owned}
            plan.gone_kept = [r.name for r in gone if r.external_id not in owned_ids]
            dropped |= owned_ids
    plan.remove_refs = [(source, e) for e in sorted(dropped)]
    if not plan.error:
        plan.returned = sorted((read_ids & set(marked)) - dropped)
    plan.sample = [
        row.model_dump(mode="json") if hasattr(row, "model_dump") else row for row in read.rows[:SAMPLE_SIZE]
    ]
    return plan


def _merge_pirs(draft: OrganizationProfile, rows: list[dict[str, str]], plan: ImportPlan) -> None:
    ids = list(draft.pir_ids)
    names = dict(draft.pir_names)
    for row in rows:
        if row["id"] in ids:
            if row["name"] != row["id"] and not names.get(row["id"]):
                names[row["id"]] = row["name"][:300]
                plan.updated.append(row["name"])
            else:
                plan.unchanged.append(row["name"])
            continue
        ids.append(row["id"])
        if row["name"] != row["id"]:
            names[row["id"]] = row["name"][:300]
        plan.new.append(row["name"])
    draft.pir_ids = ids[:100]
    draft.pir_names = {k: v for k, v in names.items() if k in draft.pir_ids}


# ── Filters (no I/O) ──────────────────────────────────────────────────


def _values(filters: dict[str, Any], key: str) -> list[str]:
    raw = filters.get(key)
    if raw is None or raw == "":
        return []
    items = raw if isinstance(raw, list) else [raw]
    return [str(v).strip() for v in items if str(v).strip()]


def openaev_filter_group(filters: dict[str, Any], *, asset_ids: list[str] | None = None) -> dict[str, Any] | None:
    """The OpenAEV ``filterGroup`` of an asset import: every filter given, ANDed."""
    parts: list[dict[str, Any]] = []
    if asset_ids is not None:
        parts.append({"key": "asset_id", "mode": "or", "operator": "eq", "values": asset_ids})
    for key, field_name, operator in (
        ("tags", "asset_tags", "contains"),
        ("category", "asset_category", "eq"),
        ("subcategory", "asset_subcategory", "eq"),
        ("criticality", "asset_criticality", "eq"),
        ("platform", "endpoint_platform", "eq"),
        ("type", "security_platform_type", "eq"),
    ):
        values = _values(filters, key)
        if values:
            parts.append({"key": field_name, "mode": "or", "operator": operator, "values": values})
    return {"mode": "and", "filters": parts} if parts else None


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
        values = _values(filters, key)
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


# ── Sources (I/O) ─────────────────────────────────────────────────────


async def source_statuses(db: AsyncSession, *, user_id: uuid.UUID) -> dict[str, SourceStatus]:
    """Whether each platform is connected for this administrator (no platform is assumed installed)."""
    from app.services.ctem_metrics_collector import _user_creds
    from app.services.inventory.opencrq_primary_assets import _opencrq_connection

    statuses: dict[str, SourceStatus] = {}
    for source in ("openaev", "opencti"):
        try:
            creds = await _user_creds(db, str(user_id), source)
        except Exception as exc:  # one platform never hides the others
            logger.warning("Organization import: %s status unreadable: %s", source, format_exception_message(exc))
            creds = None
        statuses[source] = SourceStatus(
            source=source,
            available=creds is not None,
            reason="" if creds is not None else "not connected, or no token for this administrator",
        )
    try:
        connection = await _opencrq_connection(db, str(user_id))
    except Exception as exc:
        logger.warning("Organization import: OpenCRQ status unreadable: %s", format_exception_message(exc))
        connection = "unreadable"
    statuses["opencrq"] = SourceStatus(
        source="opencrq",
        available=not isinstance(connection, str),
        reason=connection if isinstance(connection, str) else "",
    )
    from app.services.inventory.connectors import microsoft

    for source in microsoft.SOURCES:
        try:
            available, reason, code = await microsoft.connection_status(db, str(user_id), source)
        except Exception as exc:
            logger.warning("Organization import: %s status unreadable: %s", source, format_exception_message(exc))
            available, reason, code = False, "unreadable", ""
        statuses[source] = SourceStatus(source=source, available=available, reason=reason, reason_code=code)
    from app.services.inventory.connectors import endpoints

    for source in endpoints.SOURCES:
        try:
            available, reason, code = await endpoints.connection_status(db, str(user_id), source)
        except Exception as exc:
            logger.warning("Organization import: %s status unreadable: %s", source, format_exception_message(exc))
            available, reason, code = False, "unreadable", ""
        statuses[source] = SourceStatus(source=source, available=available, reason=reason, reason_code=code)
    from app.services.inventory.connectors import code as code_sources

    for source in code_sources.SOURCES:
        try:
            available, reason, code = await code_sources.connection_status(db, str(user_id), source)
        except Exception as exc:
            logger.warning("Organization import: %s status unreadable: %s", source, format_exception_message(exc))
            available, reason, code = False, "unreadable", ""
        statuses[source] = SourceStatus(source=source, available=available, reason=reason, reason_code=code)
    from app.services.inventory.connectors import wiz

    try:
        available, reason, code = await wiz.connection_status(db, str(user_id))
    except Exception as exc:
        logger.warning("Organization import: wiz status unreadable: %s", format_exception_message(exc))
        available, reason, code = False, "unreadable", ""
    statuses[wiz.WIZ] = SourceStatus(source=wiz.WIZ, available=available, reason=reason, reason_code=code)
    from app.services.inventory.connectors import aws

    try:
        available, reason, code = await aws.connection_status(db, str(user_id))
    except Exception as exc:
        logger.warning("Organization import: aws status unreadable: %s", format_exception_message(exc))
        available, reason, code = False, "unreadable", ""
    statuses[aws.AWS] = SourceStatus(source=aws.AWS, available=available, reason=reason, reason_code=code)
    from app.services.inventory.connectors import azure

    try:
        available, reason, code = await azure.connection_status(db, str(user_id))
    except Exception as exc:
        logger.warning("Organization import: azure status unreadable: %s", format_exception_message(exc))
        available, reason, code = False, "unreadable", ""
    statuses[azure.AZURE] = SourceStatus(source=azure.AZURE, available=available, reason=reason, reason_code=code)
    from app.services.inventory.connectors import runzero

    try:
        available, reason, code = await runzero.connection_status(db, str(user_id))
    except Exception as exc:
        logger.warning("Organization import: runzero status unreadable: %s", format_exception_message(exc))
        available, reason, code = False, "unreadable", ""
    statuses[runzero.RUNZERO] = SourceStatus(
        source=runzero.RUNZERO, available=available, reason=reason, reason_code=code
    )
    from app.services.inventory.connectors import gcp

    try:
        available, reason, code = await gcp.connection_status(db, str(user_id))
    except Exception as exc:
        logger.warning("Organization import: gcp status unreadable: %s", format_exception_message(exc))
        available, reason, code = False, "unreadable", ""
    statuses[gcp.GCP] = SourceStatus(source=gcp.GCP, available=available, reason=reason, reason_code=code)
    from app.services.inventory.connectors import scanners

    for source in scanners.SOURCES:
        try:
            available, reason, code = await scanners.connection_status(db, str(user_id), source)
        except Exception as exc:
            logger.warning("Organization import: %s status unreadable: %s", source, format_exception_message(exc))
            available, reason, code = False, "unreadable", ""
        statuses[source] = SourceStatus(source=source, available=available, reason=reason, reason_code=code)
    from app.services.inventory.connectors import kubernetes as k8s

    try:
        available, reason, code = await k8s.connection_status(db, str(user_id))
    except Exception as exc:
        logger.warning("Organization import: kubernetes status unreadable: %s", format_exception_message(exc))
        available, reason, code = False, "unreadable", ""
    statuses[k8s.KUBERNETES] = SourceStatus(source=k8s.KUBERNETES, available=available, reason=reason, reason_code=code)
    from app.services.inventory.connectors import entra

    try:
        available, reason, code = await entra.connection_status(db, str(user_id))
    except Exception as exc:
        logger.warning("Organization import: entra status unreadable: %s", format_exception_message(exc))
        available, reason, code = False, "unreadable", ""
    statuses[entra.ENTRA] = SourceStatus(source=entra.ENTRA, available=available, reason=reason, reason_code=code)
    from app.services.inventory.connectors import okta

    try:
        available, reason, code = await okta.connection_status(db, str(user_id))
    except Exception as exc:
        logger.warning("Organization import: okta status unreadable: %s", format_exception_message(exc))
        available, reason, code = False, "unreadable", ""
    statuses[okta.OKTA] = SourceStatus(source=okta.OKTA, available=available, reason=reason, reason_code=code)
    from app.services.inventory.connectors import prisma

    try:
        available, reason, code = await prisma.connection_status(db, str(user_id))
    except Exception as exc:
        logger.warning("Organization import: prisma cloud status unreadable: %s", format_exception_message(exc))
        available, reason, code = False, "unreadable", ""
    statuses[prisma.PRISMA] = SourceStatus(source=prisma.PRISMA, available=available, reason=reason, reason_code=code)
    from app.services.inventory.connectors import snyk

    try:
        available, reason, code = await snyk.connection_status(db, str(user_id))
    except Exception as exc:
        logger.warning("Organization import: snyk status unreadable: %s", format_exception_message(exc))
        available, reason, code = False, "unreadable", ""
    statuses[snyk.SNYK] = SourceStatus(source=snyk.SNYK, available=available, reason=reason, reason_code=code)
    from app.services.inventory.connectors import sentinelone as s1

    try:
        available, reason, code = await s1.connection_status(db, str(user_id))
    except Exception as exc:
        logger.warning("Organization import: sentinelone status unreadable: %s", format_exception_message(exc))
        available, reason, code = False, "unreadable", ""
    statuses[s1.SENTINELONE] = SourceStatus(source=s1.SENTINELONE, available=available, reason=reason, reason_code=code)
    return statuses


async def _openaev_search(
    base_url: str, headers: dict[str, Any], path: str, filter_group: dict[str, Any] | None, text: str = ""
) -> ReadResult:
    from app.integrations.providers.openaev._common import _api, _search_body

    result = ReadResult()
    page = 0
    items: list[dict[str, Any]] = []
    while len(items) < READ_ALL:
        resp, err = await _api(
            base_url,
            headers,
            "post",
            path,
            "organization import",
            json=_search_body(page=page, size=200, filter_group=filter_group, text_search=text),
            retry_transient=True,
        )
        if err or resp is None:
            result.error = failure(f"OpenAEV: {err or 'no answer'}", err)
            return result
        data = resp.json()
        content = (data.get("content") if isinstance(data, dict) else data) or []
        if result.total is None and isinstance(data, dict) and data.get("totalElements") is not None:
            result.total = int(data["totalElements"])
        items.extend(i for i in content if isinstance(i, dict))
        if len(content) < 200 or (result.total is not None and len(items) >= result.total):
            break
        page += 1
    result.truncated = result.total is not None and result.total > READ_ALL
    result.rows = items[:READ_ALL]
    return result


def _reads_ai_targets(filters: dict[str, Any], batch_type: str) -> bool:
    """Whether an OpenAEV assets read includes the AI targets: no endpoint-only filter, no other batch type."""
    picked = batch_taxonomy(batch_type) if batch_type else None
    if picked and picked[0] != "ai_target":
        return False
    if _values(filters, "platform"):
        return False
    categories = [c.lower() for c in _values(filters, "category")]
    return not categories or "ai_target" in categories


#: OpenAEV ``asset_type`` values another read already serves whole: the endpoints (``/api/endpoints/search``,
#: hostname, IPs and MACs included) and the AI targets (their own section).
_OPENAEV_TYPES_READ_ELSEWHERE: frozenset[str] = frozenset({"endpoint", "ai_target"})


async def _openaev_inventory(
    base_url: str, headers: dict[str, Any], filter_group: dict[str, Any] | None, *, endpoints_only: bool = False
) -> ReadResult:
    """Every OpenAEV asset of an assets import: the endpoints whole, then the rest of the inventory.

    ``/api/endpoints/search`` answers the endpoints only; a web application, a cloud resource, a SaaS
    application or a network device created as a generic asset lives in the unified inventory
    (``/api/assets/search``), thin (no hostname) but named and categorised. Without this second read
    those assets never reached the XTM One inventory, so no other product could find them there.
    A platform filter names endpoints alone: the second read is skipped.
    """
    read = await _openaev_search(base_url, headers, "/api/endpoints/search", filter_group)
    if read.error or endpoints_only:
        return read
    rest = await _openaev_search(base_url, headers, "/api/assets/search", filter_group)
    if rest.error:
        return ReadResult(error=rest.error)
    seen = {str(r.get("asset_id") or "") for r in read.rows}
    others = [
        r
        for r in rest.rows
        if str(r.get("asset_type") or "").strip().lower() not in _OPENAEV_TYPES_READ_ELSEWHERE
        and str(r.get("asset_id") or "") not in seen
    ]
    read.rows = (read.rows + others)[:READ_ALL]
    read.truncated = read.truncated or rest.truncated or (bool(others) and len(read.rows) >= READ_ALL)
    if read.total is not None:
        read.total += len(others)
    return read


async def _openaev_members_by_group(
    base_url: str, headers: dict[str, Any], group_ids: list[str]
) -> tuple[dict[str, list[str]], str | None]:
    """The asset ids of each group, static members and dynamic matches alike (a dynamic group resolved)."""
    from app.integrations.providers.openaev._common import _api

    out: dict[str, list[str]] = {}
    for group_id in group_ids:
        resp, err = await _api(
            base_url, headers, "get", f"/api/asset_groups/{group_id}", "read asset group", retry_transient=True
        )
        if err or resp is None:
            return {}, failure(f"OpenAEV asset group {group_id}: {err or 'no answer'}", err)
        data = resp.json() if resp is not None else {}
        ids = [
            str(a) for key in ("asset_group_assets", "asset_group_dynamic_assets") for a in (data.get(key) or []) if a
        ]
        out[group_id] = list(dict.fromkeys(ids))
    return out, None


async def _openaev_group_members(
    base_url: str, headers: dict[str, Any], group_ids: list[str]
) -> tuple[list[str], str | None]:
    """Every asset id of the given groups, static members and dynamic matches alike."""
    by_group, err = await _openaev_members_by_group(base_url, headers, group_ids)
    if err:
        return [], err
    return list(dict.fromkeys(m for ids in by_group.values() for m in ids)), None


async def _openaev_group_memberships(base_url: str, headers: dict[str, Any], read: ReadResult) -> None:
    """Carry every OpenAEV group's members on an assets read, so the records it creates join their groups (#4028).

    The ``asset_groups`` sync binds a member to the OpenAEV record holding its id; a record the
    ``assets`` sync creates after it (a later run, a host OpenAEV re-created) stayed out of its
    groups until the next groups run. The assets read answers the members too, and
    :func:`apply_record_import` writes them once its records exist, whatever the order of the two
    syncs. Only the groups already in the inventory are touched (:func:`sync_group_members` keys on
    them). A failed member read keeps the stored memberships and never fails the assets sync.
    """
    groups = await _openaev_search(base_url, headers, "/api/asset_groups/search", None)
    ids = [str(g.get("asset_group_id") or "") for g in groups.rows if isinstance(g, dict)]
    ids = [i for i in ids if i]
    if groups.error or groups.truncated or not ids:
        if groups.error:
            logger.warning("OpenAEV assets import: group memberships not read: %s", groups.error)
        return
    members, err = await _openaev_members_by_group(base_url, headers, ids)
    if err:
        logger.warning("OpenAEV assets import: group memberships not read: %s", err)
        return
    read.members, read.members_source = members, "openaev"


async def _read_openaev(
    db: AsyncSession, user_id: str, section: str, filters: dict[str, Any], batch_type: str
) -> ReadResult:
    from app.services.ctem_metrics_collector import _user_creds

    creds = await _user_creds(db, user_id, "openaev")
    if creds is None:
        return ReadResult(
            error=failure("OpenAEV: not connected, or no token for this administrator", FailureKind.NO_CREDENTIAL)
        )
    base_url, headers = creds
    text = str(filters.get("search") or "").strip()
    if section == "assets":
        asset_ids = None
        groups = _values(filters, "asset_groups")
        if groups:
            asset_ids, err = await _openaev_group_members(base_url, headers, groups)
            if err:
                return ReadResult(error=err)
            if not asset_ids:
                return ReadResult(total=0)
        read = await _openaev_inventory(
            base_url,
            headers,
            openaev_filter_group(filters, asset_ids=asset_ids),
            endpoints_only=bool(_values(filters, "platform")),
        )
        read.rows = [r for r in (openaev_asset(a, batch_type) for a in read.rows) if r]
        if read.error:
            return read
        await _openaev_group_memberships(base_url, headers, read)
        if not _reads_ai_targets(filters, batch_type):
            return read
        # #1501: OpenAEV's AI targets are assets too; an assets sync keeps them (and never drops them as gone).
        targets = await _openaev_search(
            base_url, headers, "/api/ai_targets/search", openaev_filter_group(filters, asset_ids=asset_ids)
        )
        if targets.error:
            return ReadResult(error=targets.error)
        read.rows += [r for r in (openaev_ai_target(a) for a in targets.rows) if r]
        read.truncated = read.truncated or targets.truncated
        if read.total is not None and targets.total is not None:
            read.total += targets.total
        return read
    if section == "asset_groups":
        tags = _values(filters, "tags")
        group = (
            {
                "mode": "and",
                "filters": [{"key": "asset_group_tags", "mode": "or", "operator": "contains", "values": tags}],
            }
            if tags
            else None
        )
        read = await _openaev_search(base_url, headers, "/api/asset_groups/search", group, text)
        read.rows = [r for r in (openaev_asset_group(g) for g in read.rows) if r]
        if read.error or not read.rows:
            return read
        # #1556: each group's members, kept in sync as memberships of the OpenAEV asset records.
        members, err = await _openaev_members_by_group(base_url, headers, [r.external_id for r in read.rows])
        if err:
            read.error = err
            return read
        read.members, read.members_source = members, "openaev"
        return read
    if section == "software":
        read = await _openaev_search(base_url, headers, "/api/security_platforms/search", openaev_filter_group(filters))
        seen: set[str] = set()
        rows: list[SoftwareEntry] = []
        for item in read.rows:
            product = str(item.get("asset_name") or item.get("security_platform_name") or "").strip()
            if product and product.casefold() not in seen:
                seen.add(product.casefold())
                # A product is keyed on its name: several security platforms may run one product.
                rows.append(
                    SoftwareEntry(product=product[:200], source="openaev", external_id=product.casefold()[:200])
                )
        read.rows = rows
        return read
    return ReadResult(error=f"OpenAEV cannot feed {section}")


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
            picked = set(_values(filters, "pir_ids"))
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


async def pushed_primary_asset_ids(db: AsyncSession) -> set[str]:
    """The OpenCRQ primary assets the outbound primary-asset syncs created (#5263): XTM One's, never imported."""
    from sqlalchemy import select

    from app.models.organization_profile import OrganizationContextSync

    rows = await db.execute(
        select(OrganizationContextSync.outbound_ids).where(
            OrganizationContextSync.section == "primary_assets",
            OrganizationContextSync.source == "opencrq",
            OrganizationContextSync.direction == "outbound",
        )
    )
    return {str(i) for ids in rows.scalars() for i in (ids or {}).values() if i}


async def _read_opencrq(db: AsyncSession, user_id: str, filters: dict[str, Any]) -> ReadResult:
    """OpenCRQ PRIMARY assets as profile primary asset rows (#1591), every organization of the tenant.

    ``min_criticality`` (empty: every primary asset) drops a primary asset whose
    rated security needs all fall below it. The ids of the tenant's supporting
    assets go in ``superseded``: rows an older build imported from them
    (the wrong layer, before #1591) are removed by the import.
    """
    from app.integrations.providers.opencrq._common import _resolve_tenant
    from app.services.inventory.opencrq_primary_assets import _list_assets, _list_primary_assets, _opencrq_connection

    connection = await _opencrq_connection(db, user_id)
    if isinstance(connection, str):
        return ReadResult(error=failure(f"OpenCRQ: {connection}", connection))
    base_url, headers = connection
    tenant, err = await _resolve_tenant(base_url, headers, str(filters.get("tenant_id") or ""))
    if err:
        return ReadResult(error=failure(f"OpenCRQ: {err}", err))
    primary, err = await _list_primary_assets(base_url, headers, tenant or "")
    if err:
        return ReadResult(error=failure(f"OpenCRQ: {err}", err))
    level = str(filters.get("min_criticality") or "")
    # #5263: a primary asset an outbound sync created is XTM One's own row, never read back (no echo loop).
    pushed = await pushed_primary_asset_ids(db)
    rows = [j for j in (opencrq_primary_asset(a, level) for a in primary if str(a.get("id")) not in pushed) if j]
    rows.sort(key=lambda j: ("critical", "high", "medium", "low").index(j.criticality))
    supporting, err = await _list_assets(base_url, headers, tenant or "")
    superseded = set() if err else {str(a.get("id")) for a in supporting if a.get("id")}
    return ReadResult(rows=rows, total=len(rows), superseded=superseded)


async def _read_microsoft(db: AsyncSession, user_id: str, source: str, filters: dict[str, Any]) -> ReadResult:
    """Devices (and their software) from Microsoft Intune or Defender for Endpoint (#1251)."""
    from app.services.inventory.connectors import microsoft

    token, reason = await microsoft.access_token(db, user_id, source)
    if not token:
        return ReadResult(error=failure(f"{source}: {reason}", reason))
    reader = microsoft.read_intune if source == microsoft.INTUNE else microsoft.read_defender
    read = await reader(token, filters, limit=READ_ALL)
    result = ReadResult(total=read.total, truncated=read.truncated, error=read.error)
    if read.error:
        return result
    for row in read.rows:
        try:
            result.rows.append(AssetEntry.model_validate(row))
        except ValueError as exc:  # one bad device never stops the others
            logger.info("Organization import: %s device %s refused: %s", source, row.get("external_id"), exc)
    kept = {r.external_id for r in result.rows}
    result.software = {k: v for k, v in read.software.items() if k in kept}
    result.software_rows = sum(len(v) for v in result.software.values())
    result.software_unread = {k for k in read.software_unread if k in kept}
    result.software_error = read.software_error if result.software_unread else ""
    # #5219: no finding here: the Defender findings reader of ctem_scanner_findings reads every device apart.
    return result


async def _read_endpoint(db: AsyncSession, user_id: str, source: str, filters: dict[str, Any]) -> ReadResult:
    """Devices from Tanium, CrowdStrike Falcon or ServiceNow CMDB (#1556), read with the source's integration."""
    from app.services.inventory.connectors import endpoints

    token, reason = await endpoints.credential(db, user_id, source)
    if not token:
        return ReadResult(error=failure(f"{source}: {reason}", reason))
    read = await endpoints.READERS[source](token, filters, limit=READ_ALL)
    result = ReadResult(total=read.total, truncated=read.truncated, error=read.error)
    if read.error:
        return result
    for row in read.rows:
        try:
            result.rows.append(AssetEntry.model_validate(row))
        except ValueError as exc:  # one bad device never stops the others
            logger.info("Organization import: %s device %s refused: %s", source, row.get("external_id"), exc)
    kept = {r.external_id for r in result.rows}
    result.software = {k: v for k, v in read.software.items() if k in kept}
    result.software_rows = sum(len(v) for v in result.software.values())
    return result


async def _read_runzero(db: AsyncSession, user_id: str, filters: dict[str, Any]) -> ReadResult:
    """Discovered assets from runZero (#3929), read-only with the administrator's integration."""
    from app.services.inventory.connectors import runzero

    token, reason = await runzero.credential(db, user_id)
    if not token:
        return ReadResult(error=failure(f"{runzero.RUNZERO}: {reason}", reason))
    read = await runzero.read_assets(token, filters, limit=READ_ALL)
    result = ReadResult(total=read.total, truncated=read.truncated, error=read.error)
    if read.error:
        return result
    for row in read.rows:
        try:
            result.rows.append(AssetEntry.model_validate(row))
        except ValueError as exc:  # one bad asset never stops the others
            logger.info("Organization import: runzero asset %s refused: %s", row.get("external_id"), exc)
    kept = {r.external_id for r in result.rows}
    result.software = {k: v for k, v in read.software.items() if k in kept}
    result.software_rows = sum(len(v) for v in result.software.values())
    result.software_unread = {k for k in read.software_unread if k in kept}
    result.software_error = read.software_error if result.software_unread else ""
    return result


async def _read_wiz(db: AsyncSession, user_id: str, filters: dict[str, Any]) -> ReadResult:
    """Cloud workloads and their technologies from the Wiz Security Graph (#3925), read-only."""
    from app.services.inventory.connectors import wiz

    token, reason = await wiz.credential(db, user_id)
    if not token:
        return ReadResult(error=failure(f"{wiz.WIZ}: {reason}", reason))
    read = await wiz.read_assets(token, filters, limit=READ_ALL)
    result = ReadResult(total=read.total, truncated=read.truncated, error=read.error)
    if read.error:
        return result
    for row in read.rows:
        try:
            result.rows.append(AssetEntry.model_validate(row))
        except ValueError as exc:  # one bad resource never stops the others
            logger.info("Organization import: wiz resource %s refused: %s", row.get("external_id"), exc)
    kept = {r.external_id for r in result.rows}
    result.software = {k: v for k, v in read.software.items() if k in kept}
    result.software_rows = sum(len(v) for v in result.software.values())
    return result


async def _read_aws(db: AsyncSession, user_id: str, filters: dict[str, Any]) -> ReadResult:
    """AWS native cloud resources (EC2, RDS, ELB, Lambda, EKS, S3) and their software (#3928), read-only."""
    from app.services.inventory.connectors import aws

    token, reason = await aws.credential(db, user_id)
    if not token:
        return ReadResult(error=failure(f"{aws.AWS}: {reason}", reason))
    read = await aws.read_assets(token, filters, limit=READ_ALL)
    result = ReadResult(total=read.total, truncated=read.truncated, error=read.error)
    if read.error:
        return result
    for row in read.rows:
        try:
            result.rows.append(AssetEntry.model_validate(row))
        except ValueError as exc:  # one bad resource never stops the others
            logger.info("Organization import: aws resource %s refused: %s", row.get("external_id"), exc)
    kept = {r.external_id for r in result.rows}
    result.software = {k: v for k, v in read.software.items() if k in kept}
    result.software_rows = sum(len(v) for v in result.software.values())
    return result


async def _read_azure(db: AsyncSession, user_id: str, filters: dict[str, Any]) -> ReadResult:
    """Azure native cloud resources through Resource Graph and their software (#3928), read-only."""
    from app.services.inventory.connectors import azure

    token, reason = await azure.credential(db, user_id)
    if not token:
        return ReadResult(error=failure(f"{azure.AZURE}: {reason}", reason))
    read = await azure.read_assets(token, filters, limit=READ_ALL)
    result = ReadResult(total=read.total, truncated=read.truncated, error=read.error)
    if read.error:
        return result
    for row in read.rows:
        try:
            result.rows.append(AssetEntry.model_validate(row))
        except ValueError as exc:  # one bad resource never stops the others
            logger.info("Organization import: azure resource %s refused: %s", row.get("external_id"), exc)
    kept = {r.external_id for r in result.rows}
    result.software = {k: v for k, v in read.software.items() if k in kept}
    result.software_rows = sum(len(v) for v in result.software.values())
    return result


async def _read_gcp(db: AsyncSession, user_id: str, filters: dict[str, Any]) -> ReadResult:
    """Google Cloud native resources through Cloud Asset Inventory and their software (#3928), read-only."""
    from app.services.inventory.connectors import gcp

    token, reason = await gcp.credential(db, user_id)
    if not token:
        return ReadResult(error=failure(f"{gcp.GCP}: {reason}", reason))
    read = await gcp.read_assets(token, filters, limit=READ_ALL)
    result = ReadResult(total=read.total, truncated=read.truncated, error=read.error)
    if read.error:
        return result
    for row in read.rows:
        try:
            result.rows.append(AssetEntry.model_validate(row))
        except ValueError as exc:  # one bad resource never stops the others
            logger.info("Organization import: gcp resource %s refused: %s", row.get("external_id"), exc)
    kept = {r.external_id for r in result.rows}
    result.software = {k: v for k, v in read.software.items() if k in kept}
    result.software_rows = sum(len(v) for v in result.software.values())
    return result


async def _read_scanner(db: AsyncSession, user_id: str, source: str, filters: dict[str, Any]) -> ReadResult:
    """The assets a vulnerability scanner sees and their installed software (#3928 S2), read-only."""
    from app.services.inventory.connectors import scanners

    token, reason = await scanners.credential(db, user_id, source)
    if not token:
        return ReadResult(error=failure(f"{source}: {reason}", reason))
    read = await scanners.read_assets(token, filters, limit=READ_ALL, source=source)
    result = ReadResult(total=read.total, truncated=read.truncated, error=read.error)
    if read.error:
        return result
    for row in read.rows:
        try:
            result.rows.append(AssetEntry.model_validate(row))
        except ValueError as exc:  # one bad asset never stops the others
            logger.info("Organization import: %s asset %s refused: %s", source, row.get("external_id"), exc)
    kept = {r.external_id for r in result.rows}
    result.software = {k: v for k, v in read.software.items() if k in kept}
    result.software_rows = sum(len(v) for v in result.software.values())
    return result


async def _read_kubernetes(db: AsyncSession, user_id: str, filters: dict[str, Any]) -> ReadResult:
    """A Kubernetes cluster, its nodes, workloads and images, the images as software (#3928 S3), read-only."""
    from app.services.inventory.connectors import kubernetes as k8s

    token, reason = await k8s.credential(db, user_id)
    if not token:
        return ReadResult(error=failure(f"{k8s.KUBERNETES}: {reason}", reason))
    read = await k8s.read_assets(token, filters, limit=READ_ALL)
    result = ReadResult(total=read.total, truncated=read.truncated, error=read.error)
    if read.error:
        return result
    for row in read.rows:
        try:
            result.rows.append(AssetEntry.model_validate(row))
        except ValueError as exc:  # one bad resource never stops the others
            logger.info("Organization import: kubernetes resource %s refused: %s", row.get("external_id"), exc)
    kept = {r.external_id for r in result.rows}
    result.software = {k: v for k, v in read.software.items() if k in kept}
    result.software_rows = sum(len(v) for v in result.software.values())
    return result


async def _read_entra(db: AsyncSession, user_id: str, filters: dict[str, Any]) -> ReadResult:
    """The identities of an Entra ID tenant: privileged users, service principals, apps, groups (#3928 S4)."""
    from app.services.inventory.connectors import entra

    token, reason = await entra.credential(db, user_id)
    if not token:
        return ReadResult(error=failure(f"{entra.ENTRA}: {reason}", reason))
    read = await entra.read_assets(token, filters, limit=READ_ALL)
    result = ReadResult(total=read.total, truncated=read.truncated, error=read.error)
    if read.error:
        return result
    for row in read.rows:
        try:
            result.rows.append(AssetEntry.model_validate(row))
        except ValueError as exc:  # one bad object never stops the others
            logger.info("Organization import: entra object %s refused: %s", row.get("external_id"), exc)
    return result


async def _read_okta(db: AsyncSession, user_id: str, filters: dict[str, Any]) -> ReadResult:
    """The identities of an Okta org: admin role holders, users, groups, applications (#3929), read-only."""
    from app.services.inventory.connectors import okta

    token, reason = await okta.credential(db, user_id)
    if not token:
        return ReadResult(error=failure(f"{okta.OKTA}: {reason}", reason))
    read = await okta.read_assets(token, filters, limit=READ_ALL)
    result = ReadResult(total=read.total, truncated=read.truncated, error=read.error)
    if read.error:
        return result
    for row in read.rows:
        try:
            result.rows.append(AssetEntry.model_validate(row))
        except ValueError as exc:  # one bad object never stops the others
            logger.info("Organization import: okta object %s refused: %s", row.get("external_id"), exc)
    return result


async def _read_prisma(db: AsyncSession, user_id: str, filters: dict[str, Any]) -> ReadResult:
    """The cloud resources Prisma Cloud scans (#3929), read-only with the administrator's integration."""
    from app.services.inventory.connectors import prisma

    token, reason = await prisma.credential(db, user_id)
    if not token:
        return ReadResult(error=failure(f"{prisma.PRISMA}: {reason}", reason))
    read = await prisma.read_assets(token, filters, limit=READ_ALL)
    result = ReadResult(total=read.total, truncated=read.truncated, error=read.error)
    if read.error:
        return result
    for row in read.rows:
        try:
            result.rows.append(AssetEntry.model_validate(row))
        except ValueError as exc:  # one bad resource never stops the others
            logger.info("Organization import: prisma cloud resource %s refused: %s", row.get("external_id"), exc)
    return result


async def _read_snyk(db: AsyncSession, user_id: str, filters: dict[str, Any]) -> ReadResult:
    """The repositories and images Snyk monitors, their SBOM as software (#3929), read-only."""
    from app.services.inventory.connectors import snyk

    token, reason = await snyk.credential(db, user_id)
    if not token:
        return ReadResult(error=failure(f"{snyk.SNYK}: {reason}", reason))
    read = await snyk.read_assets(token, filters, limit=READ_ALL)
    result = ReadResult(total=read.total, truncated=read.truncated, error=read.error)
    if read.error:
        return result
    for row in read.rows:
        try:
            result.rows.append(AssetEntry.model_validate(row))
        except ValueError as exc:  # one bad target never stops the others
            logger.info("Organization import: snyk target %s refused: %s", row.get("external_id"), exc)
    kept = {r.external_id for r in result.rows}
    result.software = {k: v for k, v in read.software.items() if k in kept}
    result.software_rows = sum(len(v) for v in result.software.values())
    result.software_unread = {k for k in read.software_unread if k in kept}
    result.software_error = read.software_error if result.software_unread else ""
    return result


async def _read_opencrq_assets(db: AsyncSession, user_id: str, filters: dict[str, Any]) -> ReadResult:
    """OpenCRQ SUPPORTING assets as inventory asset rows (#4193): their criticality, exposure and identity keys."""
    from app.integrations.providers.opencrq._common import _resolve_tenant
    from app.services.inventory.connectors import opencrq_assets as crq_assets
    from app.services.inventory.opencrq_primary_assets import _opencrq_connection

    connection = await _opencrq_connection(db, user_id)
    if isinstance(connection, str):
        return ReadResult(error=failure(f"OpenCRQ: {connection}", connection))
    base_url, headers = connection
    tenant, err = await _resolve_tenant(base_url, headers, str(filters.get("tenant_id") or ""))
    if err:
        return ReadResult(error=failure(f"OpenCRQ: {err}", err))
    read = await crq_assets.read_assets(base_url, headers, tenant or "", filters)
    result = ReadResult(
        total=read.total,
        truncated=read.truncated,
        error=failure(f"OpenCRQ: {read.error}", read.error) if read.error else None,
    )
    if read.error:
        return result
    for row in read.rows:
        try:
            result.rows.append(AssetEntry.model_validate(row))
        except ValueError as exc:  # one bad supporting asset never stops the others
            logger.info("Organization import: opencrq supporting asset %s refused: %s", row.get("external_id"), exc)
    return result


async def _read_sentinelone(db: AsyncSession, user_id: str, filters: dict[str, Any]) -> ReadResult:
    """SentinelOne agents as devices and their installed applications as software (#3928 S5), read-only."""
    from app.services.inventory.connectors import sentinelone as s1

    token, reason = await s1.credential(db, user_id)
    if not token:
        return ReadResult(error=failure(f"{s1.SENTINELONE}: {reason}", reason))
    read = await s1.read_assets(token, filters, limit=READ_ALL)
    result = ReadResult(total=read.total, truncated=read.truncated, error=read.error)
    if read.error:
        return result
    for row in read.rows:
        try:
            result.rows.append(AssetEntry.model_validate(row))
        except ValueError as exc:  # one bad agent never stops the others
            logger.info("Organization import: sentinelone agent %s refused: %s", row.get("external_id"), exc)
    kept = {r.external_id for r in result.rows}
    result.software = {k: v for k, v in read.software.items() if k in kept}
    result.software_rows = sum(len(v) for v in result.software.values())
    return result


async def _read_groups(db: AsyncSession, user_id: str, source: str, filters: dict[str, Any]) -> ReadResult:
    """Asset groups and their members from Intune, Tanium, CrowdStrike Falcon or ServiceNow (#1556)."""
    from app.services.inventory.connectors import groups

    read = await groups.read_groups(db, user_id, source, filters, limit=READ_ALL)
    result = ReadResult(total=read.total, truncated=read.truncated, error=read.error)
    if read.error:
        return result
    for row in read.rows:
        try:
            result.rows.append(AssetGroupEntry.model_validate(row))
        except ValueError as exc:  # one bad group never stops the others
            logger.info("Organization import: %s group %s refused: %s", source, row.get("external_id"), exc)
    kept = {r.external_id for r in result.rows}
    # A group whose members were not read whole is left out: its stored memberships stay.
    result.members = {k: v for k, v in read.members.items() if k in kept}
    result.members_source = source
    return result


async def _read_code(db: AsyncSession, user_id: str, source: str, filters: dict[str, Any]) -> ReadResult:
    """Repositories (and their dependencies) from GitHub or GitLab, read-only."""
    from app.services.inventory.connectors import code as code_sources

    token, api, reason = await code_sources.access_token(db, user_id, source)
    if not token:
        return ReadResult(error=failure(f"{source}: {reason}", reason))
    read = await code_sources.read_repositories(source, token, api, filters, limit=READ_ALL)
    result = ReadResult(total=read.total, truncated=read.truncated, error=read.error)
    if read.error:
        return result
    for row in read.rows:
        try:
            result.rows.append(AssetEntry.model_validate(row))
        except ValueError as exc:  # one bad repository never stops the others
            logger.info("Organization import: %s repository %s refused: %s", source, row.get("external_id"), exc)
    kept = {r.external_id for r in result.rows}
    result.software = {k: v for k, v in read.software.items() if k in kept}
    result.software_rows = sum(len(v) for v in result.software.values())
    result.software_unread = {k for k in read.software_unread if k in kept}
    # #5219: no finding here: the code findings reader (ctem_code_findings_sync) reads them on its own schedule.
    result.repositories = {
        r.external_id: {"name": r.name, "identity_key": r.cloud_resource_id} for r in result.rows if r.external_id
    }
    result.left_out = dict(read.left_out)
    for row in read.archived:
        try:
            result.update_only.append(AssetEntry.model_validate(row))
        except ValueError as exc:
            logger.info(
                "Organization import: %s archived repository %s refused: %s", source, row.get("external_id"), exc
            )
    return result


async def store_endpoint_software(db: AsyncSession, plan: ImportPlan, *, user_id: Any = None) -> int:
    """After a saved plan of an endpoint source, store each device's software and rebuild the store.

    The software of a device the source no longer returns goes with it when the
    read was complete; a device whose software read failed keeps what was stored.
    A code source's dependencies are then matched to OpenCTI vulnerabilities with
    *user_id*'s own credential, after the caller's commit (#1331, slice 4).
    Answers the documents written or removed (0: nothing to do).
    """
    from app.services.inventory import asset_store as store
    from app.services.organizations import get_primary

    if plan.source not in store.ENDPOINT_SOFTWARE_FORMATS or plan.error:
        return 0
    primary = await get_primary(db)
    if primary is None:
        return 0
    changed = await store.replace_endpoint_software(
        db, primary.id, plan.source, plan.software, complete=not plan.truncated, unread=plan.software_unread
    )
    if changed:
        await store.rebuild_from_profile(db, primary.id)
    # #5219: no finding is recorded by an inventory sync: each findings source has its own reader and schedule
    # (ctem_scanner_findings for Defender, ctem_code_findings_sync for GitHub and GitLab).
    if plan.repositories and user_id:
        # Dependencies matched to OpenCTI vulnerabilities, PURL first (#1331, slice 4).
        from app.services import ctem_dependency_matches

        ctem_dependency_matches.schedule_after_commit(
            db,
            organization_id=primary.id,
            user_id=str(user_id),
            software=plan.software,
            repositories=plan.repositories,
        )
    return changed


async def read_source(
    db: AsyncSession, *, user_id: uuid.UUID, section: str, source: str, filters: dict[str, Any], batch_type: str = ""
) -> ReadResult:
    """Read *section* from *source*; a failure is answered in ``error``, never raised."""
    if source not in SECTION_SOURCES.get(section, ()):
        return ReadResult(error=refused_section_message(source, section))
    try:
        if source == "openaev":
            return await _read_openaev(db, str(user_id), section, filters, batch_type)
        if source == "opencti":
            return await _read_opencti(db, str(user_id), section, filters, batch_type)
        if section == "asset_groups":
            return await _read_groups(db, str(user_id), source, filters)
        if source in ("intune", "defender"):
            return await _read_microsoft(db, str(user_id), source, filters)
        if source in ("tanium", "crowdstrike", "servicenow"):
            return await _read_endpoint(db, str(user_id), source, filters)
        if source in ("github", "gitlab"):
            return await _read_code(db, str(user_id), source, filters)
        if source == "wiz":
            return await _read_wiz(db, str(user_id), filters)
        if source == "aws":
            return await _read_aws(db, str(user_id), filters)
        if source == "azure":
            return await _read_azure(db, str(user_id), filters)
        if source == "runzero":
            return await _read_runzero(db, str(user_id), filters)
        if source == "gcp":
            return await _read_gcp(db, str(user_id), filters)
        if source in ("tenable", "qualys", "rapid7"):
            return await _read_scanner(db, str(user_id), source, filters)
        if source == "kubernetes":
            return await _read_kubernetes(db, str(user_id), filters)
        if source == "entra":
            return await _read_entra(db, str(user_id), filters)
        if source == "okta":
            return await _read_okta(db, str(user_id), filters)
        if source == "prisma_cloud":
            return await _read_prisma(db, str(user_id), filters)
        if source == "snyk":
            return await _read_snyk(db, str(user_id), filters)
        if source == "sentinelone":
            return await _read_sentinelone(db, str(user_id), filters)
        if section == "assets":
            return await _read_opencrq_assets(db, str(user_id), filters)
        return await _read_opencrq(db, str(user_id), filters)
    except Exception as exc:  # a platform that fails is reported, never guessed
        logger.warning("Organization import: %s unreadable: %s", source, format_exception_message(exc))
        return ReadResult(error=failure(f"{source}: {type(exc).__name__}", exc))


# ── Filter options (I/O) ──────────────────────────────────────────────


@dataclass
class FilterOptions:
    """The values a source offers for each filter of a section, and the filters it cannot offer."""

    #: filter key -> [{value, label, description, parent}] (``parent``: the category of a subcategory).
    options: dict[str, list[dict[str, str]]] = field(default_factory=dict)
    #: filter key -> why it is not offered, a code the dialog words: ``not_connected``, ``unreadable`` (the
    #: platform's text stays in the log), ``no_system_taxonomy`` (an OpenCTI before #19943).
    unavailable: dict[str, str] = field(default_factory=dict)


def _option(value: Any, label: Any = None, description: Any = "", parent: Any = "") -> dict[str, str]:
    return {
        "value": str(value),
        "label": str(label or value),
        "description": str(description or ""),
        "parent": str(parent or ""),
    }


def taxonomy_options(upper: bool) -> dict[str, list[dict[str, str]]]:
    """Category, subcategory and criticality options from the profile's own taxonomy (OpenAEV's enums)."""
    case = str.upper if upper else str
    return {
        "category": [_option(case(c)) for c in ASSET_TAXONOMY],
        "subcategory": [_option(case(s), parent=case(c)) for c, subs in ASSET_TAXONOMY.items() for s in subs],
        "criticality": [_option(case(c)) for c in ASSET_CRITICALITIES],
    }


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
            _option(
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
        result.unavailable = {k: "not_connected" for k in SOURCE_FILTERS[("assets", "opencti")]}
        return result
    base_url, headers = creds
    async with _client(headers, timeout=30) as client:
        data, err = await _graphql(client, base_url, headers, _OCTI_OPTIONS, {})
        if err:
            logger.warning("Organization import: OpenCTI filter values unreadable: %s", err)
            for key in ("labels", "markings", "created_by", "creator"):
                result.unavailable[key] = "unreadable"
        else:
            result.options["labels"] = [_option(n["id"], n.get("value")) for n in _edges(data, "labels") if n.get("id")]
            result.options["markings"] = [
                _option(n["id"], n.get("definition")) for n in _edges(data, "markingDefinitions") if n.get("id")
            ]
            result.options["created_by"] = [
                _option(n["id"], n.get("name"), n.get("entity_type")) for n in _edges(data, "identities") if n.get("id")
            ]
            result.options["creator"] = [
                _option(n["id"], n.get("name")) for n in _edges(data, "creators") if n.get("id")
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


async def _openaev_options(db: AsyncSession, user_id: str, section: str) -> FilterOptions:
    from app.integrations.providers.openaev._common import _api
    from app.services.ctem_metrics_collector import _user_creds

    result = FilterOptions()
    if section == "assets":
        result.options.update(taxonomy_options(upper=True))
        result.options["platform"] = [_option(p) for p in OPENAEV_PLATFORMS]
    if section == "software":
        # OpenAEV's security platform types are the subcategories of its security_platform category.
        result.options["type"] = [_option(s.upper()) for s in ASSET_TAXONOMY["security_platform"]]
    wanted = set(SOURCE_FILTERS.get((section, "openaev"), ())) & {"tags", "asset_groups"}
    if not wanted:
        return result
    creds = await _user_creds(db, user_id, "openaev")
    if creds is None:
        result.unavailable = {k: "not_connected" for k in wanted}
        return result
    base_url, headers = creds
    for key, path, id_key, name_key in (
        ("tags", "/api/tags", "tag_id", "tag_name"),
        ("asset_groups", "/api/asset_groups", "asset_group_id", "asset_group_name"),
    ):
        if key not in wanted:
            continue
        resp, err = await _api(base_url, headers, "get", path, f"list {key}", retry_transient=True)
        if err or resp is None:
            logger.warning("Organization import: OpenAEV %s unreadable: %s", key, err or "no answer")
            result.unavailable[key] = "unreadable"
            continue
        items = resp.json()
        items = items.get("content") if isinstance(items, dict) else items
        result.options[key] = [
            _option(i[id_key], i.get(name_key)) for i in (items or []) if isinstance(i, dict) and i.get(id_key)
        ][:1000]
    return result


#: The OpenCRQ lists a primary-asset push writes into (#5263): filter key -> (tRPC procedure, action).
OPENCRQ_PRIMARY_ASSET_TARGETS: dict[str, tuple[str, str]] = {
    "organization_id": ("organizations.getOrganizations", "list organizations"),
    "business_value_category_id": (
        "businessValueCategories.getBusinessValueCategories",
        "list business value categories",
    ),
}


async def _opencrq_options(db: AsyncSession, user_id: str, *, targets: bool = False) -> FilterOptions:
    """OpenCRQ's levels and tenants; with *targets*, the organizations and business value categories of
    the default tenant a primary-asset push writes into (#5263), unavailable when the tenant is not one."""
    from app.integrations.providers.opencrq._common import _resolve_tenant, _trpc
    from app.services.inventory.opencrq_primary_assets import _opencrq_connection

    result = FilterOptions(options={"min_criticality": [_option(level) for level in OPENCRQ_LEVELS]})
    connection = await _opencrq_connection(db, user_id)
    if isinstance(connection, str):
        result.unavailable["tenant_id"] = "not_connected"
        if targets:
            result.unavailable.update(dict.fromkeys(OPENCRQ_PRIMARY_ASSET_TARGETS, "not_connected"))
        return result
    base_url, headers = connection
    tenants, err = await _trpc(base_url, headers, "tenants.getTenants", "list tenants")
    if err:
        logger.warning("Organization import: OpenCRQ tenants unreadable: %s", err)
        result.unavailable["tenant_id"] = "unreadable"
        if targets:
            result.unavailable.update(dict.fromkeys(OPENCRQ_PRIMARY_ASSET_TARGETS, "unreadable"))
        return result
    result.options["tenant_id"] = [_option(t["id"], t.get("name")) for t in (tenants or []) if t.get("id")]
    if not targets:
        return result
    tenant, err = await _resolve_tenant(base_url, headers, "")
    for key, (procedure, action) in OPENCRQ_PRIMARY_ASSET_TARGETS.items():
        items, err_items = (
            (None, err) if err else await _trpc(base_url, headers, procedure, action, tenant_id=tenant or "")
        )
        if err_items:
            result.unavailable[key] = "unreadable"
            continue
        result.options[key] = [
            _option(str(i["id"]), i.get("name")) for i in (items or []) if isinstance(i, dict) and i.get("id")
        ][:1000]
    return result


#: The fixed values of the Microsoft endpoint filters (the APIs' own enumerations, #1251).
MICROSOFT_FILTER_VALUES: dict[str, dict[str, tuple[str, ...]]] = {
    "intune": {
        "operating_system": ("Windows", "macOS", "iOS", "iPadOS", "Android", "Linux"),
        "compliance": ("compliant", "noncompliant", "inGracePeriod", "conflict", "error", "unknown"),
        "ownership": ("company", "personal"),
        "last_seen_days": ("7", "30", "90"),
        "include_owner": ("true",),
    },
    "defender": {
        "os_platform": (
            "Windows11",
            "Windows10",
            "WindowsServer2022",
            "WindowsServer2019",
            "macOS",
            "Linux",
            "iOS",
            "Android",
        ),
        "health_status": ("Active", "Inactive", "ImpairedCommunication", "NoSensorData"),
        "exposure_level": ("High", "Medium", "Low", "None"),
        "last_seen_days": ("7", "30", "90"),
        "include_owner": ("true",),
    },
}


async def _code_options(db: AsyncSession, user_id: str, source: str) -> FilterOptions:
    """The organizations (GitHub) or groups (GitLab) the account reaches, and the switches."""
    from app.services.inventory.connectors import code as code_sources

    owners = "organizations" if source == "github" else "groups"
    switches = {key: [_option("true")] for key in ("include_archived", "include_forks", "skip_dependencies")}
    try:
        return FilterOptions(options={owners: await code_sources.owner_options(db, user_id, source), **switches})
    except Exception as exc:  # the owners filter says why it is empty, the switches stay
        logger.info("Organization import: %s owners unreadable: %s", source, format_exception_message(exc))
        return FilterOptions(options=switches, unavailable={owners: "unreadable"})


def _endpoint_options(source: str) -> FilterOptions:
    from app.services.inventory.connectors.endpoints import FILTER_VALUES

    return FilterOptions(options={key: [_option(v) for v in values] for key, values in FILTER_VALUES[source].items()})


def _wiz_options() -> FilterOptions:
    from app.services.inventory.connectors.wiz import FILTER_VALUES

    return FilterOptions(options={key: [_option(v) for v in values] for key, values in FILTER_VALUES.items()})


def _aws_options() -> FilterOptions:
    from app.services.inventory.connectors.aws import FILTER_VALUES

    return FilterOptions(options={key: [_option(v) for v in values] for key, values in FILTER_VALUES.items()})


def _azure_options() -> FilterOptions:
    from app.services.inventory.connectors.azure import FILTER_VALUES

    return FilterOptions(options={key: [_option(v) for v in values] for key, values in FILTER_VALUES.items()})


def _runzero_options() -> FilterOptions:
    from app.services.inventory.connectors.runzero import FILTER_VALUES

    return FilterOptions(options={key: [_option(v) for v in values] for key, values in FILTER_VALUES.items()})


def _gcp_options() -> FilterOptions:
    from app.services.inventory.connectors.gcp import FILTER_VALUES

    return FilterOptions(options={key: [_option(v) for v in values] for key, values in FILTER_VALUES.items()})


def _scanner_options(source: str) -> FilterOptions:
    from app.services.inventory.connectors.scanners import FILTER_VALUES

    return FilterOptions(options={key: [_option(v) for v in values] for key, values in FILTER_VALUES[source].items()})


def _kubernetes_options() -> FilterOptions:
    from app.services.inventory.connectors.kubernetes import FILTER_VALUES

    return FilterOptions(options={key: [_option(v) for v in values] for key, values in FILTER_VALUES.items()})


def _entra_options() -> FilterOptions:
    from app.services.inventory.connectors.entra import FILTER_VALUES

    return FilterOptions(options={key: [_option(v) for v in values] for key, values in FILTER_VALUES.items()})


def _okta_options() -> FilterOptions:
    from app.services.inventory.connectors.okta import FILTER_VALUES

    return FilterOptions(options={key: [_option(v) for v in values] for key, values in FILTER_VALUES.items()})


def _prisma_options() -> FilterOptions:
    from app.services.inventory.connectors.prisma import FILTER_VALUES

    return FilterOptions(options={key: [_option(v) for v in values] for key, values in FILTER_VALUES.items()})


def _snyk_options() -> FilterOptions:
    from app.services.inventory.connectors.snyk import FILTER_VALUES

    return FilterOptions(options={key: [_option(v) for v in values] for key, values in FILTER_VALUES.items()})


def _sentinelone_options() -> FilterOptions:
    from app.services.inventory.connectors.sentinelone import FILTER_VALUES

    return FilterOptions(options={key: [_option(v) for v in values] for key, values in FILTER_VALUES.items()})


def _microsoft_options(source: str) -> FilterOptions:
    return FilterOptions(
        options={key: [_option(v) for v in values] for key, values in MICROSOFT_FILTER_VALUES[source].items()}
    )


async def filter_options(db: AsyncSession, *, user_id: uuid.UUID, section: str, source: str) -> FilterOptions:
    """The values each filter of *section* offers in *source*, read live (a failure is a reason, never raised)."""
    if source not in SECTION_SOURCES.get(section, ()):
        return FilterOptions()
    try:
        if source == "opencti":
            return await _opencti_options(db, str(user_id)) if section == "assets" else FilterOptions()
        if source == "openaev":
            return await _openaev_options(db, str(user_id), section)
        if section == "asset_groups":
            return FilterOptions()  # a free text filter (search) only
        if source in ("intune", "defender"):
            return _microsoft_options(source)
        if source in ("tanium", "crowdstrike", "servicenow"):
            return _endpoint_options(source)
        if source in ("github", "gitlab"):
            return await _code_options(db, str(user_id), source)
        if source == "wiz":
            return _wiz_options()
        if source == "aws":
            return _aws_options()
        if source == "azure":
            return _azure_options()
        if source == "runzero":
            return _runzero_options()
        if source == "gcp":
            return _gcp_options()
        if source in ("tenable", "qualys", "rapid7"):
            return _scanner_options(source)
        if source == "kubernetes":
            return _kubernetes_options()
        if source == "entra":
            return _entra_options()
        if source == "okta":
            return _okta_options()
        if source == "prisma_cloud":
            return _prisma_options()
        if source == "snyk":
            return _snyk_options()
        if source == "sentinelone":
            return _sentinelone_options()
        options = await _opencrq_options(db, str(user_id), targets=section == "primary_assets")
        if section == "assets":
            # #4193: OpenCRQ's taxonomy is the profile's own (lower-case ids).
            taxonomy = taxonomy_options(upper=False)
            return replace(
                options,
                options={
                    **options.options,
                    "category": taxonomy["category"],
                    "subcategory": taxonomy["subcategory"],
                },
            )
        return options
    except Exception as exc:  # the dialog still opens: the filters say why they are empty
        logger.warning("Organization import: %s options unreadable: %s", source, format_exception_message(exc))
        return FilterOptions(unavailable={k: "unreadable" for k in SOURCE_FILTERS.get((section, source), ())})


async def preview_import(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    section: str,
    source: str,
    filters: dict[str, Any],
    batch_type: str = "",
    remove_gone: bool = False,
    excluded_ids: list[str] | None = None,
    sync_id: str = "",
) -> tuple[ImportPlan, int | None]:
    """The import plan, and the profile version it starts from (writes nothing).

    Assets and asset groups are planned against the records (#1543) when the
    organization exists: :func:`apply_import` then writes them row by row. The
    other sections, and a platform with no profile yet, plan on the profile.
    """
    from app.services.organization import profile as org_context

    current = await org_context.current_version(db)
    read = await read_source(
        db, user_id=user_id, section=section, source=source, filters=filters, batch_type=batch_type
    )
    if section in RECORD_SECTIONS and current is not None:
        plan = await _plan_on_records(
            db, section, source, read, remove_gone=remove_gone, excluded_ids=excluded_ids, sync_id=sync_id
        )
        if plan is not None:
            return plan, current.version
    if section in SOFTWARE_SECTIONS:
        return await _plan_on_software(db, source, read, sync_id=sync_id), (current.version if current else None)
    base = org_context.parse_profile(org_context.profile_json(current))
    plan = plan_import(base, section, source, read, remove_gone=remove_gone, excluded_ids=excluded_ids, sync_id=sync_id)
    return plan, (current.version if current else None)


async def _plan_on_records(
    db: AsyncSession,
    section: str,
    source: str,
    read: ReadResult,
    *,
    remove_gone: bool,
    excluded_ids: list[str] | None,
    sync_id: str,
) -> ImportPlan | None:
    """The record plan of an asset or group import (``None``: no organization yet)."""
    from app.services.inventory import asset_records as records

    org = await records.ensure_records(db)
    if org is None:
        return None
    refs = [
        (source, str(getattr(r, "external_id", "") or ""))
        for r in [*read.rows, *read.update_only]
        if str(getattr(r, "external_id", "") or "")
    ]
    stored = await records.rows_by_ref(db, org, section, refs)
    _attr, name_attr, _cap, _local = SOURCED_FIELDS[section]
    names = await records.name_owners(
        db, org, section, [str(getattr(r, name_attr, "") or "") for r in read.rows], source=source
    )
    gone_known = bool(excluded_ids) or (not read.truncated and not read.error)
    source_rows = (
        [StoredRow(e, n, s) for e, n, s in await records.source_refs(db, org, section, source)] if gone_known else []
    )
    validate = records.validate_asset if section == "assets" else records.validate_group

    def checked(value: dict[str, Any]) -> dict[str, Any]:
        try:
            return validate(value)
        except records.RecordError:
            return value  # the source's own row model validated it; the write reports a bad field

    return plan_record_import(
        section,
        source,
        read,
        validate=checked,
        stored=stored,
        names=names,
        source_rows=source_rows,
        remove_gone=remove_gone,
        excluded_ids=excluded_ids,
        sync_id=sync_id,
        organization_id=org,
        marked=await records.missing_refs(db, org, source) if section == "assets" and not read.error else (),
    )


#: Sections whose rows are Software entities (#5261): never a profile row.
SOFTWARE_SECTIONS: frozenset[str] = frozenset({"software"})


def plan_software_import(
    source: str, read: ReadResult, *, existing: set[tuple[str, str]], organization_id: uuid.UUID, sync_id: str = ""
) -> ImportPlan:
    """What importing *read* into the organization's Software entities does (no I/O, #5261).

    A product no Software holds is planned in ``writes`` (a declared software,
    ``origin`` ``manual``, its source *source*); one already held (same vendor
    and product, or the product alone for a row with no vendor) is
    ``unchanged``: the import never takes over a software another source or
    an administrator owns. Nothing is removed: a declared software leaves by an
    administrator's delete. *existing* holds the stored ``(vendor, product)``
    keys (``software_store.software_keys``).
    """
    from app.services.inventory.rows import name_key

    plan = ImportPlan(
        section="software",
        source=source,
        source_total=read.total,
        read=len(read.rows),
        truncated=read.truncated,
        error=read.error,
        sync_id=sync_id[:64],
        organization_id=organization_id,
    )
    held = set(existing)
    products = {product for _vendor, product in existing}
    for row in [] if read.error else read.rows:
        value = row.model_dump(mode="json") if hasattr(row, "model_dump") else dict(row)
        product = str(value.get("product") or "").strip()
        if not product:
            continue
        vendor = str(value.get("vendor") or "").strip()
        key = (name_key(vendor), name_key(product))
        if key in held or (not vendor and key[1] in products):
            plan.unchanged.append(product)
            continue
        held.add(key)
        products.add(key[1])
        plan.new.append(product)
        plan.writes.append(
            {
                "vendor": vendor,
                "product": product,
                "cpe": str(value.get("cpe") or ""),
                "version": str(value.get("version") or ""),
            }
        )
    plan.sample = [
        row.model_dump(mode="json") if hasattr(row, "model_dump") else row for row in read.rows[:SAMPLE_SIZE]
    ]
    return plan


async def _plan_on_software(db: AsyncSession, source: str, read: ReadResult, *, sync_id: str) -> ImportPlan:
    """The software plan of an import (#5261); refused until the organization exists."""
    from app.services.inventory import asset_records as records
    from app.services.inventory import software_store

    org = await records.ensure_records(db)
    if org is None:
        return ImportPlan(
            section="software",
            source=source,
            source_total=read.total,
            read=len(read.rows),
            error="save the organization profile first, then import its software",
        )
    existing = await software_store.software_keys(db, org)
    return plan_software_import(source, read, existing=existing, organization_id=org, sync_id=sync_id)


async def _apply_software_import(db: AsyncSession, plan: ImportPlan) -> int:
    """Create the declared software of a software plan (#5261); a key taken since the preview is skipped."""
    from app.services.inventory import software_store

    assert plan.organization_id is not None  # noqa: S101 - checked by the caller
    created = 0
    for write in plan.writes:
        try:
            async with db.begin_nested():
                await software_store.create_software(
                    db,
                    plan.organization_id,
                    vendor=write["vendor"],
                    product=write["product"],
                    cpe=write["cpe"],
                    version=write["version"],
                    source=plan.source,
                )
            created += 1
        except software_store.SoftwareError as exc:
            logger.info("Software import of %s: %s skipped: %s", plan.source, write["product"], exc)
    return created


#: Rows one record write statement carries (#2629): a 10,000-row upsert timed out on a large inventory.
RECORD_WRITE_BATCH = 1000


async def apply_record_import(db: AsyncSession, plan: ImportPlan, *, actor: str) -> int:
    """Write a record plan (#1543): its rows in batches, then its removals; answers the rows written or removed.

    Origin ``sync:<id>`` for a sync (it owns its rows), else ``import``; each
    changed row is in the change log, its identity cluster re-matched. No
    profile version is saved (the caller commits).
    """
    from app.services.inventory import asset_records as records

    if plan.organization_id is None or plan.error:
        return 0
    if plan.section in SOFTWARE_SECTIONS:
        return await _apply_software_import(db, plan)
    origin = f"sync:{plan.sync_id}" if plan.sync_id else "import"
    count = 0
    # #2629: statements small enough for the database's statement timeout on a large inventory.
    step = min(records.MAX_BATCH, RECORD_WRITE_BATCH)
    for start in range(0, len(plan.writes), step):
        result = await records.write_rows(
            db,
            plan.organization_id,
            plan.section,
            plan.writes[start : start + step],
            origin=origin,
            actor=actor,
        )
        count += len(result.created) + len(result.updated)
    if plan.remove_refs:
        count += len(
            await records.remove_rows(
                db, plan.organization_id, plan.section, plan.remove_refs, origin=origin, actor=actor
            )
        )
    rows_changed = count
    if plan.section == "assets":
        # #6723: after the writes, so a record this run wrote back is judged on its new values.
        plan.newly_missing = await records.mark_missing(
            db,
            plan.organization_id,
            plan.source,
            sync_id=plan.sync_id,
            missing=plan.missing,
            returned=plan.returned,
        )
    if plan.section in RECORD_SECTIONS and plan.members and plan.members_source:
        # #1556: the source's memberships, after its group rows exist; a hand membership is never touched.
        # #4028: an assets import carries them too, written after its records exist, so a record the
        # assets sync creates joins its groups in the same run whatever the order of the two syncs.
        synced = await records.sync_group_members(
            db,
            plan.organization_id,
            plan.source,
            plan.members,
            member_source=plan.members_source,
            sync_id=plan.sync_id,
        )
        count += synced.added + synced.removed
    if plan.section == "assets" and rows_changed:
        # #3929: a runZero asset no other source knows is a path 7 drift (runzero:sync, off by default).
        from app.services import ctem_runzero_unknown_assets

        await ctem_runzero_unknown_assets.evaluate(db, plan.organization_id)
    return count


def provenance(plan: ImportPlan, filters: dict[str, Any]) -> dict[str, dict[str, str]]:
    """The ``sources`` entry the saved version keeps for the field the import wrote."""
    used = ", ".join(f"{k}={v}" for k, v in sorted(filters.items()) if v not in (None, "", [], {}))
    basis = f"import of {plan.section}: {len(plan.new)} new, {len(plan.updated)} updated"
    if plan.gone:
        removed = len(plan.gone) - len(plan.gone_kept) if plan.remove_gone else 0
        basis += f", {len(plan.gone)} no longer in the source ({removed} removed, {len(plan.gone) - removed} kept)"
    if plan.excluded:
        basis += f", {len(plan.excluded)} excluded by the sync"
    basis += f"; read {datetime.now(UTC).strftime('%Y-%m-%dT%H:%MZ')}"
    if used:
        basis += f"; filters {used}"[:400]
    return {SECTION_FIELD[plan.section]: {"source": plan.source, "basis": basis[:500]}}
