// SPDX-License-Identifier: Apache-2.0

/**
 * "From the platforms" on the organization profile (#11780, #11886): a stepper
 * that imports one section of the profile from one connected platform, with no
 * model call, so Community Edition uses it too.
 *
 * Steps: the section, the source (the product's own logo; a platform not
 * connected or not readable for this administrator is shown disabled with the
 * reason), the filters that source supports as pickers fed live from it
 * (GET /inventory/import/options), the mapping of each profile field
 * with its source attribute and its fallback, then the last step: "Import" reads
 * the source whole and saves the next profile version (rows typed by hand are
 * never overwritten). #5308: every import is a sync, run now; its schedule is Once
 * (kept listed, editable later) or a repeating one, listed under Sources and syncs. There is no preview
 * (#3923): a row-level plan does not hold on an estate of thousands of rows.
 */
import { useEffect, useRef, useState, type ElementType, type KeyboardEvent } from "react";
import { Icon, Spinner, type IconName } from "@filigran/design-system";

import { isRunAsModule, ModuleRunAsField } from "@/components/module-run-as/ModuleRunAsField";
import { Button } from "@/components/ui/button";
import { Dialog, DialogBody, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { OptionCard } from "@/components/ui/option-card";
import { SearchableSelect } from "@/components/ui/searchable-select";
import { SettingsField, SettingsGroupDescription, SettingsGroupTitle, SettingsSwitchField, settingsFieldHintId, settingsFieldLabelId } from "@/components/ui/settings-form";
import { StepBar } from "@/components/ui/step-bar";
import { useToast } from "@/components/ui/toast";
import { useMe } from "@/hooks/api/useAuthApi";
import {
  useCreateOrganizationSync,
  useOrganizationImportSources,
  useOrganizationSyncDirections,
  useOrganizationSyncs,
  useStartOrganizationImport,
  useUpdateOrganizationSync,
  type ImportSectionKey,
  type ImportSourceKey,
  type OrganizationImportJob,
  type SyncDirection,
} from "@/hooks/api/useOrganizationContextApi";
import { useFormatter } from "@/i18n";
import { formatTimeAgo } from "@/lib/relative-time";
import { typeOptions } from "@/lib/asset-taxonomy";
import { outboundSections, outboundSources } from "@/lib/organization-outbound-filters";
import { IMPORT_SOURCE_NAMES } from "@/lib/organization-profile";
import { defaultSchedule, type SyncSchedule } from "@/lib/organization-sync-schedule";
import { InventorySharedNotice } from "./InventorySharedNotice";
import { InventorySourceCatalog } from "./InventorySourceCatalog";
import { SyncFilterFields, type SyncFilters } from "./InventorySyncFilters";
import { SyncScheduleFields } from "./InventorySyncSchedule";

/** A library glyph handed to OptionCard, which takes a glyph component (no direct lucide-react import). */
const glyph = (name: IconName): ElementType => {
  const Glyph = ({ className }: { className?: string }) => <Icon name={name} size={16} className={className} />;
  return Glyph;
};

/** The Shared inventory notice of the source step, folded once read (#3942): remembered on this browser. */
const NOTICE_FOLDED_KEY = "xtm-one:org-import:shared-context-folded";
function readNoticeFolded(): boolean {
  try {
    return window.localStorage.getItem(NOTICE_FOLDED_KEY) === "1";
  } catch {
    return false;
  }
}
function writeNoticeFolded(folded: boolean) {
  try {
    window.localStorage.setItem(NOTICE_FOLDED_KEY, folded ? "1" : "0");
  } catch {
    // A browser that refuses storage shows the notice open each time.
  }
}

/** @i18n-keys */
const SECTION_LABELS = {
  assets: "Assets",
  asset_groups: "Asset groups",
  software: "Software",
  primary_assets: "Primary assets",
  pirs: "PIRs",
} as const satisfies Record<ImportSectionKey, string>;

/** One line each, of the same length, so the cards read alike. @i18n-keys */
const SECTION_HINTS = {
  assets: "Hosts, applications and services to protect.",
  asset_groups: "The groups your assets are organized into.",
  software: "The security products already in place.",
  primary_assets: "The assets your business cannot afford to lose.",
  pirs: "The intelligence needs your agents follow.",
} as const satisfies Record<ImportSectionKey, string>;

const SECTION_GLYPHS: Record<ImportSectionKey, ElementType> = {
  assets: glyph("server"),
  asset_groups: glyph("network"),
  software: glyph("shield-check"),
  primary_assets: glyph("key-round"),
  pirs: glyph("file-text"),
};

/** Arrow keys move the choice to the next enabled card, as in a native radio group (the selected card is the one tab stop). */
function onRadioKeyDown<T extends string>(event: KeyboardEvent<HTMLDivElement>, keys: T[], current: T | null, choose: (key: T) => void, idOf: (key: T) => string) {
  const step = event.key === "ArrowDown" || event.key === "ArrowRight" ? 1 : event.key === "ArrowUp" || event.key === "ArrowLeft" ? -1 : 0;
  if (step === 0 || keys.length === 0) return;
  event.preventDefault();
  const from = current === null ? -1 : keys.indexOf(current);
  const next = keys[(from + step + keys.length) % keys.length];
  choose(next);
  document.getElementById(idOf(next))?.focus();
}

/** The two ways a sync runs (#1982 S4): the platform fills the profile, or the profile fills the platform. @i18n-keys */
const DIRECTION_LABELS = {
  inbound: { title: "Import from a platform", hint: "The platform is the master: its rows fill this section." },
  outbound: { title: "Push to a platform", hint: "XTM One is the master: its rows are written to the platform." },
} as const satisfies Record<SyncDirection, { title: string; hint: string }>;

const DIRECTION_GLYPHS: Record<SyncDirection, ElementType> = { inbound: glyph("cloud-download"), outbound: glyph("cloud-upload") };

/** @i18n-keys */
const STEP_TITLES = {
  section: "What to import",
  source: "Source",
  filters: "Filters",
  mapping: "Mapping",
  save: "Import",
} as const;
type Step = keyof typeof STEP_TITLES;
/** #3923: the stepper ends on Import / Keep in sync (inbound) or Save (outbound); there is no preview step. */
const INBOUND_STEPS: Step[] = ["section", "source", "filters", "mapping", "save"];
/** An outbound sync maps nothing: the profile's own fields are written (dev-docs/asset-model.md). */
const OUTBOUND_STEPS: Step[] = ["section", "source", "filters", "save"];
/** The steps whose title says the push, not the import. @i18n-keys */
const OUTBOUND_STEP_TITLES = { section: "What to push", source: "Target platform", save: "Schedule" } as const satisfies Partial<Record<Step, string>>;

/** @i18n-keys */
const PROFILE_FIELDS = {
  name: "Name",
  type: "Type",
  criticality: "Criticality",
  exposure: "Exposure",
  environment: "Environment",
  owner: "Owner",
  group: "Group",
  tags: "Tags",
  external_id: "External ID",
  product: "Product",
  kind: "Kind",
  hostname: "Hostname",
  fqdn: "FQDN",
  serial: "Serial number",
  device_id: "Entra device ID",
  os_family: "OS family",
  os_version: "OS version",
  os_build: "OS build",
  first_seen: "First seen",
  last_seen: "Last seen",
  resource_id: "Resource ID",
  url: "URL",
  software: "Software",
} as const;
type ProfileField = keyof typeof PROFILE_FIELDS;

/** @i18n-keys */
const MAPPING_NOTES = {
  batchType: "The type you pick on the previous step",
  createdBy: "createdBy, when the System names no owner",
  platformMarkings: "With the platform and the markings, as platform: and marking: tags",
  veryHighCritical: "Very high becomes Critical",
  deviceOwner: "Only when Device user is on",
  osTaxonomy: "From the operating system, and the device model when the source gives it",
  deviceTags: "OS, compliance and ownership, each as a prefixed tag",
  machineTags: "OS, exposure level, health and risk, each as a prefixed tag",
  hostDomain: "The host name with the machine domain, when the source gives one",
  ciDisplay: "The display value ServiceNow shows for the reference",
  ciClassTag: "The CI class as a ci_class: tag",
  codeRepository: "Always Source code, Code repository",
  repoExposure: "Internet-facing when public, else not internet-facing",
  repoTags: "Owner, visibility, language, topics and default branch as prefixed tags, plus archived and fork when they apply",
  repoTagsGitlab: "Owner, visibility, topics and default branch as prefixed tags, plus archived and fork when they apply",
  repoKey: "The host and the repository's numeric ID, kept across a rename",
  githubSbom: "The dependency graph SBOM (SPDX): name, version, PURL",
  gitlabDependencies: "The dependency list (GitLab Ultimate): name, version, PURL from the package manager",
  wizTaxonomy: "The Wiz resource type: virtual machine, container, container image, Kubernetes cluster, serverless function, bucket or database",
  wizExposure: "Internet-facing when Wiz says the resource is reachable from the internet",
  wizTags: "The resource type, cloud platform, region, cloud account and the cloud tags",
  wizKey: "The cloud's own resource ID (ARN, Azure or GCP ID), kept across a rename",
  wizTechnologies: "The technologies Wiz detected on the workload, version unknown when Wiz gives none",
  awsTaxonomy: "The AWS service: EC2 instance, RDS database, load balancer, Lambda function, EKS cluster or S3 bucket",
  awsExposure: "Internet-facing when the instance has a public IP, the database is publicly accessible or the load balancer is internet-facing",
  awsTags: "The service, region, account and the resource's AWS tags",
  awsKey: "The resource ARN, the key Wiz gives the same resource",
  awsSoftware: "The RDS engine with its version, the Lambda runtime",
  azureTaxonomy: "The Azure resource type: virtual machine, database, load balancer, App Service or Function app, AKS cluster or storage account",
  azureExposure: "Internet-facing when the load balancer has a public front end or the app answers publicly; no when public network access is disabled",
  azureTags: "The resource type, region, subscription, resource group and the resource's Azure tags",
  azureKey: "The Azure resource ID, the key Wiz gives the same resource",
  azureSoftware: "The database engine with its version",
  runzeroName: "The first name runZero found, else the first IP address",
  runzeroTaxonomy: "The runZero asset type: server, desktop, laptop, virtual machine, network device, printer, camera or OT device",
  runzeroTags: "The runZero type, the site and the asset's runZero tags",
  runzeroSoftware: "The software runZero fingerprinted on each asset, with its version and CPE",
  prismaTaxonomy: "The Prisma Cloud asset type: virtual machine, Kubernetes cluster, serverless function, load balancer, bucket, database, registry, IAM principal, key or network resource",
  prismaTags: "The asset type, cloud, region and cloud account, and a failed policy when the resource fails one",
  prismaKey: "The AWS ARN or Azure resource ID, the key Wiz and the cloud sources give the same resource",
  gcpTaxonomy: "The Google Cloud asset type: Compute Engine instance, Cloud SQL instance, GKE cluster, Cloud Run service, Cloud Function, forwarding rule or bucket",
  gcpExposure: "Internet-facing when the instance has an external IP or the forwarding rule is external; unknown for the other resources",
  gcpTags: "The asset type, location, project and the resource's Google Cloud labels",
  gcpKey: "The Cloud Asset full resource name, the key Wiz gives the same resource",
  gcpSoftware: "The Cloud SQL engine with its version",
  tenableTaxonomy: "The operating system, or the system type for a router, switch or firewall",
  tenableTags: "How the scanner sees the asset (agent, credentialed scan or network scan only), no agent when it has none, and its Tenable tags",
  tenableKey: "The EC2 instance ARN or Azure resource ID when Tenable saw the asset in a cloud",
  tenableSoftware: "The installed software CPEs with their versions",
  qualysTags: "How Qualys tracks the host (Cloud Agent, authenticated scan or network scan only), no agent when it has none, and its Qualys tags",
  rapid7Tags: "How InsightVM sees the asset (Insight Agent, scan with working credentials or network scan only), no agent when it has none, and its tags",
  scannerLastSeen: "The latest activity or vulnerability scan of the asset",
  k8sName: "The namespace and name of a workload, the node name, the image reference, or the API server host for the cluster",
  k8sTaxonomy: "Kubernetes cluster, node, container (a deployment, stateful set or daemon set) or container image",
  k8sExposure: "Internet-facing when a LoadBalancer or NodePort service, or one with external IPs, selects the workload's pods, or the node has an external IP",
  k8sTags: "The resource kind, the namespace, the cluster and the workload's labels",
  k8sKey: "The node's Azure or Google Cloud instance, from its provider ID, the key the cloud source gives the same machine. An AWS node keeps its EC2 instance ID as a tag",
  k8sSoftware: "The images each workload runs with their tags, the kubelet and container runtime of each node",
  entraName: "The user principal name of a user, the display name of a service principal, app registration or group",
  entraTaxonomy: "Identity: user account, service account, non-human identity (a managed identity or an app registration) or group",
  entraCriticality: "Very high for a tenant administration role such as Global Administrator, high for any other directory role or a role-assignable group",
  entraTags: "The identity type, the directory roles, the user principal name or app ID, guest, and privileged when a role is held",
  oktaName: "The login of a user, the name of a group or the label of an application",
  oktaTaxonomy: "Identity: user account, group, or non-human identity for an application",
  oktaCriticality: "Very high for a super, org, user or API access administrator role, high for any other admin role",
  oktaTags: "The identity type, the admin roles, the user status, the group type or sign-on mode, and privileged when a role is held",
  sentineloneTags: "The operating system, the SentinelOne site and group, and inactive when the agent stopped reporting",
  sentineloneSoftware: "The installed applications of each agent with their versions",
  snykTaxonomy: "Code repository for a project imported from a code host, Container image for a registry or container scan",
  snykTags: "The Snyk org, the project origin and type, the default branch, and inactive when every project is deactivated",
  snykKey: "The Snyk target: the manifests of one repository or image fold into one asset",
  snykUrl: "The repository on GitHub, GitLab or Bitbucket, so it merges with the code host's row",
  snykSbom: "The project SBOM (CycloneDX) of each manifest: name, version, PURL",
} as const;

/** One profile field: the source attribute(s) it reads, and the fallback when the source gives none. */
interface MappingRow {
  to: ProfileField;
  from: string[];
  fallback?: keyof typeof MAPPING_NOTES;
  note?: keyof typeof MAPPING_NOTES;
}

const ASSET_FIELDS: ProfileField[] = ["name", "type", "criticality", "exposure", "environment", "owner", "group", "tags", "external_id"];
/** An endpoint source also fills the identity keys and the operating system of the asset (#1251). */
const DEVICE_FIELDS: ProfileField[] = [...ASSET_FIELDS, "hostname", "fqdn", "serial", "device_id", "os_family", "os_version", "os_build", "first_seen", "last_seen"];
/** A code source fills the repository's identity key, its link and its dependencies. */
const REPOSITORY_FIELDS: ProfileField[] = [...ASSET_FIELDS, "resource_id", "url", "last_seen", "software"];
/** A cloud source fills the resource's identity key, a VM's host name and the workload's software (#3925). */
const CLOUD_FIELDS: ProfileField[] = [...ASSET_FIELDS, "resource_id", "hostname", "fqdn", "os_family", "last_seen", "software"];

/** How the source's attributes map to the profile, per section and source; the profile fields absent here are "not provided". */
const MAPPINGS: Record<string, { fields: ProfileField[]; rows: MappingRow[] }> = {
  "assets:openaev": {
    fields: ASSET_FIELDS,
    rows: [
      { to: "name", from: ["asset_name"] },
      { to: "type", from: ["asset_category", "asset_subcategory"] },
      { to: "criticality", from: ["asset_criticality"] },
      { to: "exposure", from: ["asset_internet_facing"] },
      { to: "external_id", from: ["asset_id"] },
    ],
  },
  "assets:opencti": {
    fields: ASSET_FIELDS,
    rows: [
      { to: "name", from: ["name"] },
      { to: "type", from: ["x_opencti_system_category", "x_opencti_system_subcategory"], fallback: "batchType" },
      { to: "criticality", from: ["x_opencti_criticality"] },
      { to: "exposure", from: ["x_opencti_internet_facing"] },
      { to: "environment", from: ["x_opencti_environment"] },
      { to: "owner", from: ["x_opencti_owner"], fallback: "createdBy" },
      { to: "tags", from: ["objectLabel"], note: "platformMarkings" },
      { to: "external_id", from: ["id"] },
    ],
  },
  // #4193: OpenCRQ supporting assets, their criticality first in the merge (DEFAULT_PRECEDENCE).
  "assets:opencrq": {
    fields: [...ASSET_FIELDS, "hostname", "fqdn", "device_id", "resource_id", "url", "first_seen", "last_seen"],
    rows: [
      { to: "name", from: ["name", "derivedName"] },
      { to: "type", from: ["categoryId", "subcategoryId"] },
      { to: "criticality", from: ["criticality"] },
      { to: "exposure", from: ["exposure"] },
      { to: "owner", from: ["owner.name", "linkedPerson"] },
      { to: "tags", from: ["groups.name"] },
      { to: "external_id", from: ["id"] },
      { to: "hostname", from: ["properties.hostname"] },
      { to: "fqdn", from: ["properties.hostname"] },
      { to: "device_id", from: ["properties.directoryDeviceId"] },
      { to: "resource_id", from: ["properties.cloudResourceId"] },
      { to: "url", from: ["url"] },
      { to: "first_seen", from: ["sources.firstSeenAt"] },
      { to: "last_seen", from: ["sources.lastSeenAt"] },
    ],
  },
  "assets:intune": {
    fields: DEVICE_FIELDS,
    rows: [
      { to: "name", from: ["deviceName"] },
      { to: "type", from: ["operatingSystem", "chassisType", "model"], note: "osTaxonomy" },
      { to: "owner", from: ["userDisplayName"], note: "deviceOwner" },
      { to: "tags", from: ["operatingSystem", "complianceState", "managedDeviceOwnerType"], note: "deviceTags" },
      { to: "external_id", from: ["id"] },
      { to: "hostname", from: ["deviceName"] },
      { to: "fqdn", from: ["deviceName"] },
      { to: "serial", from: ["serialNumber"] },
      { to: "device_id", from: ["azureADDeviceId"] },
      { to: "os_family", from: ["operatingSystem"] },
      { to: "os_version", from: ["osVersion"] },
      { to: "last_seen", from: ["lastSyncDateTime"] },
    ],
  },
  "assets:defender": {
    fields: DEVICE_FIELDS,
    rows: [
      { to: "name", from: ["computerDnsName"] },
      { to: "type", from: ["osPlatform"], note: "osTaxonomy" },
      { to: "owner", from: ["logonusers.accountName"], note: "deviceOwner" },
      { to: "tags", from: ["osPlatform", "exposureLevel", "healthStatus", "riskScore"], note: "machineTags" },
      { to: "external_id", from: ["id"] },
      { to: "hostname", from: ["computerDnsName"] },
      { to: "fqdn", from: ["computerDnsName"] },
      { to: "device_id", from: ["aadDeviceId"] },
      { to: "os_family", from: ["osPlatform"] },
      { to: "os_version", from: ["version"] },
      { to: "os_build", from: ["osBuild"] },
      { to: "first_seen", from: ["firstSeen"] },
      { to: "last_seen", from: ["lastSeen"] },
    ],
  },
  "assets:tanium": {
    fields: DEVICE_FIELDS,
    rows: [
      { to: "name", from: ["name"] },
      { to: "type", from: ["os.name", "os.platform"], note: "osTaxonomy" },
      { to: "tags", from: ["os.platform"] },
      { to: "external_id", from: ["id"] },
      { to: "hostname", from: ["name"] },
      { to: "fqdn", from: ["name", "domainName"], note: "hostDomain" },
      { to: "serial", from: ["serialNumber"] },
      { to: "os_family", from: ["os.platform"] },
      { to: "os_version", from: ["os.generation"] },
      { to: "first_seen", from: ["eidFirstSeen"] },
      { to: "last_seen", from: ["eidLastSeen"] },
    ],
  },
  "assets:crowdstrike": {
    fields: DEVICE_FIELDS,
    rows: [
      { to: "name", from: ["hostname"] },
      { to: "type", from: ["os_product_name", "product_type_desc"], note: "osTaxonomy" },
      { to: "tags", from: ["platform_name", "tags"] },
      { to: "external_id", from: ["device_id"] },
      { to: "hostname", from: ["hostname"] },
      { to: "fqdn", from: ["hostname", "machine_domain"], note: "hostDomain" },
      { to: "serial", from: ["serial_number"] },
      { to: "os_family", from: ["platform_name"] },
      { to: "os_version", from: ["os_version"] },
      { to: "os_build", from: ["os_build"] },
      { to: "first_seen", from: ["first_seen"] },
      { to: "last_seen", from: ["last_seen"] },
    ],
  },
  // #3928 S5: the third EDR with Defender and CrowdStrike, its applications as software.
  "assets:sentinelone": {
    fields: [...DEVICE_FIELDS, "software"],
    rows: [
      { to: "name", from: ["computerName"] },
      { to: "type", from: ["osName", "machineType"], note: "osTaxonomy" },
      { to: "tags", from: ["osType", "siteName", "groupName", "isActive"], note: "sentineloneTags" },
      { to: "external_id", from: ["id"] },
      { to: "hostname", from: ["computerName"] },
      { to: "fqdn", from: ["computerName", "domain"], note: "hostDomain" },
      { to: "serial", from: ["serialNumber"] },
      { to: "os_family", from: ["osType"] },
      { to: "os_version", from: ["osRevision"] },
      { to: "last_seen", from: ["lastActiveDate"] },
      { to: "software", from: ["installed-applications"], note: "sentineloneSoftware" },
    ],
  },
  "assets:servicenow": {
    fields: DEVICE_FIELDS,
    rows: [
      { to: "name", from: ["name"] },
      { to: "type", from: ["os", "sys_class_name"], note: "osTaxonomy" },
      { to: "environment", from: ["environment"] },
      { to: "owner", from: ["owned_by", "managed_by"], note: "ciDisplay" },
      { to: "tags", from: ["sys_class_name"], note: "ciClassTag" },
      { to: "external_id", from: ["sys_id"] },
      { to: "hostname", from: ["host_name"] },
      { to: "fqdn", from: ["fqdn"] },
      { to: "serial", from: ["serial_number"] },
      { to: "os_family", from: ["os"] },
      { to: "os_version", from: ["os_version"] },
      { to: "first_seen", from: ["first_discovered"] },
      { to: "last_seen", from: ["last_discovered"] },
    ],
  },
  "assets:github": {
    fields: REPOSITORY_FIELDS,
    rows: [
      { to: "name", from: ["full_name"] },
      { to: "type", from: [], note: "codeRepository" },
      { to: "exposure", from: ["visibility"], note: "repoExposure" },
      { to: "tags", from: ["owner.login", "visibility", "language", "topics", "default_branch"], note: "repoTags" },
      { to: "external_id", from: ["id"] },
      { to: "resource_id", from: ["id"], note: "repoKey" },
      { to: "url", from: ["html_url"] },
      { to: "last_seen", from: ["pushed_at"] },
      { to: "software", from: ["dependency-graph/sbom"], note: "githubSbom" },
    ],
  },
  "assets:gitlab": {
    fields: REPOSITORY_FIELDS,
    rows: [
      { to: "name", from: ["path_with_namespace"] },
      { to: "type", from: [], note: "codeRepository" },
      { to: "exposure", from: ["visibility"], note: "repoExposure" },
      { to: "tags", from: ["namespace.full_path", "visibility", "topics", "default_branch"], note: "repoTagsGitlab" },
      { to: "external_id", from: ["id"] },
      { to: "resource_id", from: ["id"], note: "repoKey" },
      { to: "url", from: ["web_url"] },
      { to: "last_seen", from: ["last_activity_at"] },
      { to: "software", from: ["dependencies"], note: "gitlabDependencies" },
    ],
  },
  "assets:wiz": {
    fields: CLOUD_FIELDS,
    rows: [
      { to: "name", from: ["name"] },
      { to: "type", from: ["type"], note: "wizTaxonomy" },
      { to: "exposure", from: ["isAccessibleFromInternet"], note: "wizExposure" },
      { to: "environment", from: ["environments"] },
      { to: "tags", from: ["type", "cloudPlatform", "region", "subscriptionExternalId", "tags"], note: "wizTags" },
      { to: "external_id", from: ["id"] },
      { to: "resource_id", from: ["providerUniqueId"], note: "wizKey" },
      { to: "hostname", from: ["hostname"] },
      { to: "fqdn", from: ["hostname"], note: "hostDomain" },
      { to: "os_family", from: ["operatingSystem"] },
      { to: "last_seen", from: ["updatedAt"] },
      { to: "software", from: ["technologies"], note: "wizTechnologies" },
    ],
  },
  "assets:azure": {
    fields: [...ASSET_FIELDS, "resource_id", "fqdn", "os_family", "software"],
    rows: [
      { to: "name", from: ["name"] },
      { to: "type", from: ["type", "kind"], note: "azureTaxonomy" },
      { to: "exposure", from: ["publicNetworkAccess", "frontendIPConfigurations"], note: "azureExposure" },
      { to: "environment", from: ["env tag"] },
      { to: "tags", from: ["type", "location", "subscriptionId", "resourceGroup", "tags"], note: "azureTags" },
      { to: "external_id", from: ["id"] },
      { to: "resource_id", from: ["id"], note: "azureKey" },
      { to: "fqdn", from: ["fullyQualifiedDomainName", "defaultHostName", "fqdn"] },
      { to: "os_family", from: ["osDisk.osType"] },
      { to: "software", from: ["version"], note: "azureSoftware" },
    ],
  },
  "assets:runzero": {
    fields: [...DEVICE_FIELDS, "software"],
    rows: [
      { to: "name", from: ["names", "addresses"], note: "runzeroName" },
      { to: "type", from: ["type"], note: "runzeroTaxonomy" },
      { to: "tags", from: ["type", "site_name", "tags"], note: "runzeroTags" },
      { to: "external_id", from: ["id"] },
      { to: "hostname", from: ["names"] },
      { to: "fqdn", from: ["names"] },
      { to: "os_family", from: ["os"] },
      { to: "os_version", from: ["os_version"] },
      { to: "first_seen", from: ["first_seen"] },
      { to: "last_seen", from: ["last_seen"] },
      { to: "software", from: ["software_vendor", "software_product", "software_version"], note: "runzeroSoftware" },
    ],
  },
  "assets:gcp": {
    fields: [...ASSET_FIELDS, "resource_id", "os_family", "software"],
    rows: [
      { to: "name", from: ["displayName"] },
      { to: "type", from: ["assetType"], note: "gcpTaxonomy" },
      { to: "exposure", from: ["externalIPs", "loadBalancingScheme"], note: "gcpExposure" },
      { to: "environment", from: ["env label"] },
      { to: "tags", from: ["assetType", "location", "project", "labels"], note: "gcpTags" },
      { to: "external_id", from: ["name"] },
      { to: "resource_id", from: ["name"], note: "gcpKey" },
      { to: "os_family", from: ["osName"] },
      { to: "software", from: ["databaseVersion"], note: "gcpSoftware" },
    ],
  },
  "assets:aws": {
    fields: [...ASSET_FIELDS, "resource_id", "fqdn", "os_family", "software"],
    rows: [
      { to: "name", from: ["Name tag", "resource name"] },
      { to: "type", from: ["service"], note: "awsTaxonomy" },
      { to: "exposure", from: ["ipAddress", "PubliclyAccessible", "Scheme"], note: "awsExposure" },
      { to: "environment", from: ["env tag"] },
      { to: "tags", from: ["service", "region", "account", "tags"], note: "awsTags" },
      { to: "external_id", from: ["ARN"] },
      { to: "resource_id", from: ["ARN"], note: "awsKey" },
      { to: "fqdn", from: ["dnsName", "Endpoint.Address", "DNSName"] },
      { to: "os_family", from: ["platformDetails"] },
      { to: "software", from: ["Engine", "EngineVersion", "Runtime"], note: "awsSoftware" },
    ],
  },
  "assets:tenable": {
    fields: [...ASSET_FIELDS, "resource_id", "hostname", "fqdn", "serial", "os_family", "os_version", "first_seen", "last_seen", "software"],
    rows: [
      { to: "name", from: ["fqdns", "hostnames", "ipv4s"] },
      { to: "type", from: ["operating_systems", "system_types"], note: "tenableTaxonomy" },
      { to: "tags", from: ["has_agent", "last_authenticated_scan_date", "tags"], note: "tenableTags" },
      { to: "external_id", from: ["id"] },
      { to: "resource_id", from: ["aws_ec2_instance_id", "azure_resource_id"], note: "tenableKey" },
      { to: "hostname", from: ["hostnames", "netbios_names"] },
      { to: "fqdn", from: ["fqdns"] },
      { to: "serial", from: ["serial_number", "bios_uuid"] },
      { to: "os_family", from: ["operating_systems"] },
      { to: "os_version", from: ["operating_systems"] },
      { to: "first_seen", from: ["first_seen"] },
      { to: "last_seen", from: ["last_seen"] },
      { to: "software", from: ["installed_software"], note: "tenableSoftware" },
    ],
  },
  "asset_groups:tenable": {
    fields: ["name", "external_id"],
    rows: [
      { to: "name", from: ["tags.key", "tags.value"] },
      { to: "external_id", from: ["tags.uuid"] },
    ],
  },
  // #3928 S2b: the Qualys host list and the InsightVM assets; neither lists installed software.
  "assets:qualys": {
    fields: [...ASSET_FIELDS, "resource_id", "hostname", "fqdn", "os_family", "os_version", "first_seen", "last_seen"],
    rows: [
      { to: "name", from: ["DNS_DATA.FQDN", "DNS", "NETBIOS", "IP"] },
      { to: "type", from: ["OS"], note: "tenableTaxonomy" },
      { to: "tags", from: ["TRACKING_METHOD", "LAST_VM_AUTH_SCANNED_DATE", "TAGS"], note: "qualysTags" },
      { to: "external_id", from: ["ID"] },
      { to: "resource_id", from: ["CLOUD_RESOURCE_ID"] },
      { to: "hostname", from: ["DNS", "NETBIOS"] },
      { to: "fqdn", from: ["DNS_DATA.FQDN"] },
      { to: "os_family", from: ["OS"] },
      { to: "os_version", from: ["OS"] },
      { to: "first_seen", from: ["FIRST_FOUND_DATE"] },
      { to: "last_seen", from: ["LAST_ACTIVITY", "LAST_VULN_SCAN_DATETIME"], note: "scannerLastSeen" },
    ],
  },
  "asset_groups:qualys": {
    fields: ["name", "external_id"],
    rows: [
      { to: "name", from: ["TAGS.TAG.NAME"] },
      { to: "external_id", from: ["TAGS.TAG.TAG_ID"] },
    ],
  },
  "assets:rapid7": {
    fields: [...ASSET_FIELDS, "resource_id", "hostname", "fqdn", "os_family", "os_version", "first_seen", "last_seen"],
    rows: [
      { to: "name", from: ["host_name", "ip"] },
      { to: "type", from: ["os_description"], note: "tenableTaxonomy" },
      { to: "tags", from: ["agent_id", "credential_assessments", "tags"], note: "rapid7Tags" },
      { to: "external_id", from: ["id"] },
      { to: "resource_id", from: ["azure_resource_id"] },
      { to: "hostname", from: ["host_name"] },
      { to: "fqdn", from: ["host_name"], note: "hostDomain" },
      { to: "os_family", from: ["os_description", "os_name"] },
      { to: "os_version", from: ["os_description", "os_version"] },
      { to: "last_seen", from: ["last_assessed_for_vulnerabilities", "last_scan_end"], note: "scannerLastSeen" },
    ],
  },
  "asset_groups:rapid7": {
    fields: ["name", "external_id"],
    rows: [
      { to: "name", from: ["tags.name"] },
      { to: "external_id", from: ["tags.type", "tags.name"] },
    ],
  },
  // #3928 S3: the cluster, its nodes, workloads and images; the namespaces as groups.
  "assets:kubernetes": {
    fields: [...ASSET_FIELDS, "resource_id", "hostname", "fqdn", "os_family", "os_version", "software"],
    rows: [
      { to: "name", from: ["metadata.namespace", "metadata.name"], note: "k8sName" },
      { to: "type", from: ["kind"], note: "k8sTaxonomy" },
      { to: "exposure", from: ["service.spec.type", "status.addresses"], note: "k8sExposure" },
      { to: "environment", from: ["env label"] },
      { to: "tags", from: ["kind", "metadata.namespace", "metadata.labels"], note: "k8sTags" },
      { to: "external_id", from: ["metadata.namespace", "kind", "metadata.name"] },
      { to: "resource_id", from: ["spec.providerID"], note: "k8sKey" },
      { to: "hostname", from: ["status.addresses"] },
      { to: "fqdn", from: ["status.addresses"] },
      { to: "os_family", from: ["status.nodeInfo.osImage"] },
      { to: "os_version", from: ["status.nodeInfo.osImage"] },
      { to: "software", from: ["spec.template.spec.containers.image", "status.nodeInfo"], note: "k8sSoftware" },
    ],
  },
  // #3928 S4: the identities of the tenant; the directory roles drive the criticality.
  "assets:entra": {
    fields: ASSET_FIELDS,
    rows: [
      { to: "name", from: ["userPrincipalName", "displayName"], note: "entraName" },
      { to: "type", from: ["@odata.type", "servicePrincipalType"], note: "entraTaxonomy" },
      { to: "criticality", from: ["directoryRoles.displayName", "isAssignableToRole"], note: "entraCriticality" },
      { to: "tags", from: ["directoryRoles", "userType", "appId"], note: "entraTags" },
      { to: "external_id", from: ["id"] },
    ],
  },
  // #3929: the identities of the Okta org; the admin roles drive the criticality.
  "assets:okta": {
    fields: ASSET_FIELDS,
    rows: [
      { to: "name", from: ["profile.login", "profile.name", "label"], note: "oktaName" },
      { to: "type", from: ["user", "group", "app"], note: "oktaTaxonomy" },
      { to: "criticality", from: ["roles.type"], note: "oktaCriticality" },
      { to: "tags", from: ["roles", "status", "type", "signOnMode"], note: "oktaTags" },
      { to: "external_id", from: ["id"] },
    ],
  },
  // #3929: the cloud resources Prisma Cloud's CSPM scans (Asset Explorer).
  "assets:prisma_cloud": {
    fields: [...ASSET_FIELDS, "resource_id"],
    rows: [
      { to: "name", from: ["name", "id"] },
      { to: "type", from: ["assetType"], note: "prismaTaxonomy" },
      { to: "tags", from: ["assetType", "cloudType", "regionName", "accountName", "overallPassed"], note: "prismaTags" },
      { to: "external_id", from: ["rrn"] },
      { to: "resource_id", from: ["id"], note: "prismaKey" },
    ],
  },
  // #3929: the repositories and container images Snyk monitors, their project SBOMs as software.
  "assets:snyk": {
    fields: [...ASSET_FIELDS, "resource_id", "url", "software"],
    rows: [
      { to: "name", from: ["attributes.name"] },
      { to: "type", from: ["attributes.origin", "attributes.type"], note: "snykTaxonomy" },
      { to: "tags", from: ["org.slug", "attributes.origin", "attributes.type", "attributes.target_reference", "attributes.status"], note: "snykTags" },
      { to: "external_id", from: ["relationships.target.data.id"], note: "snykKey" },
      { to: "resource_id", from: ["relationships.target.data.id"], note: "snykKey" },
      { to: "url", from: ["attributes.origin", "attributes.name"], note: "snykUrl" },
      { to: "software", from: ["projects/{id}/sbom"], note: "snykSbom" },
    ],
  },
  "asset_groups:kubernetes": {
    fields: ["name", "external_id"],
    rows: [
      { to: "name", from: ["namespace.metadata.name"] },
      { to: "external_id", from: ["namespace.metadata.name"] },
    ],
  },
  "asset_groups:openaev": { fields: ["name", "external_id"], rows: [{ to: "name", from: ["asset_group_name"] }, { to: "external_id", from: ["asset_group_id"] }] },
  // #1556: the groups of the endpoint sources, their members kept in sync at each run.
  "asset_groups:intune": {
    fields: ["name", "external_id"],
    rows: [
      { to: "name", from: ["displayName"] },
      { to: "external_id", from: ["id"] },
    ],
  },
  "asset_groups:tanium": {
    fields: ["name", "external_id"],
    rows: [
      { to: "name", from: ["name"] },
      { to: "external_id", from: ["id"] },
    ],
  },
  "asset_groups:crowdstrike": {
    fields: ["name", "external_id"],
    rows: [
      { to: "name", from: ["name"] },
      { to: "external_id", from: ["id"] },
    ],
  },
  "asset_groups:sentinelone": {
    fields: ["name", "external_id"],
    rows: [
      { to: "name", from: ["site.name", "group.name"] },
      { to: "external_id", from: ["site.id", "group.id"] },
    ],
  },
  "asset_groups:servicenow": {
    fields: ["name", "external_id"],
    rows: [
      { to: "name", from: ["cmdb_ci_service.name"] },
      { to: "external_id", from: ["sys_id"] },
    ],
  },
  "asset_groups:azure": {
    fields: ["name", "external_id"],
    rows: [
      { to: "name", from: ["subscription name"] },
      { to: "external_id", from: ["subscriptionId"] },
    ],
  },
  "asset_groups:gcp": {
    fields: ["name", "external_id"],
    rows: [
      { to: "name", from: ["project displayName"] },
      { to: "external_id", from: ["project number"] },
    ],
  },
  "asset_groups:aws": {
    fields: ["name", "external_id"],
    rows: [
      { to: "name", from: ["Account"] },
      { to: "external_id", from: ["Account"] },
    ],
  },
  // #3929: each Prisma Cloud account as a group, the resources it scans as members.
  "asset_groups:prisma_cloud": {
    fields: ["name", "external_id"],
    rows: [
      { to: "name", from: ["accountName", "cloudType"] },
      { to: "external_id", from: ["accountId"] },
    ],
  },
  // #3929: each runZero site as a group, the assets the export places in it as members.
  "asset_groups:runzero": {
    fields: ["name", "external_id"],
    rows: [
      { to: "name", from: ["site_name"] },
      { to: "external_id", from: ["site_id"] },
    ],
  },
  "asset_groups:wiz": {
    fields: ["name", "external_id"],
    rows: [
      { to: "name", from: ["projects.name"] },
      { to: "external_id", from: ["projects.id"] },
    ],
  },
  "software:openaev": { fields: ["product"], rows: [{ to: "product", from: ["security_platform_name"] }] },
  "primary_assets:opencrq": {
    fields: ["name", "criticality", "owner"],
    rows: [
      { to: "name", from: ["name"] },
      { to: "criticality", from: ["criticality"], note: "veryHighCritical" },
    ],
  },
  "pirs:opencti": { fields: ["name"], rows: [{ to: "name", from: ["name"] }] },
};

/** How many profile fields a source fills in a section, from its mapping; 0 when none is declared. */
function mappingFieldsOf(section: ImportSectionKey | null, source: ImportSourceKey | null): number {
  if (!section || !source) return 0;
  return MAPPINGS[`${section}:${source}`]?.rows.length ?? 0;
}

interface Props {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /**
   * The sections offered (#1367, points 4 and 5): CTEM > Inventory > Configuration imports the inventory sections, Settings >
   * Organization the business profile ones (PIRs). Every section when omitted.
   */
  sections?: readonly ImportSectionKey[];
  /**
   * The section and platform picked when the dialog opens (#1940): a caller that opens the import on one platform and
   * section presets them here.
   */
  initialSection?: ImportSectionKey;
  initialSource?: ImportSourceKey;
}

/**
 * The sections each surface imports into (#1367): the same split as the backend's SECTION_SCOPES. Primary assets are an
 * Inventory source since #1754 (their OpenCRQ sync runs with the asset sources), so Sources > Add source offers them.
 */
export const INVENTORY_IMPORT_SECTIONS = ["assets", "asset_groups", "software", "primary_assets"] as const satisfies readonly ImportSectionKey[];

export function InventoryImportDialog({ open, onOpenChange, sections: offered, initialSection, initialSource }: Props) {
  const { t_i18n, intl } = useFormatter();
  const { toast } = useToast();
  const sources = useOrganizationImportSources(open);
  // #5216: the import runs as a background job; the dialog closes as soon as the job is started.
  const apply = useStartOrganizationImport();
  const createSync = useCreateOrganizationSync();
  const updateSync = useUpdateOrganizationSync();
  const directionMatrix = useOrganizationSyncDirections(open);
  // #11994: the import reads, and a sync runs, with the signed-in administrator's permissions.
  const { data: me } = useMe(open);
  const meLabel = me?.email || me?.full_name || t_i18n("you");

  const [step, setStep] = useState<Step>("section");
  // #3942 UX round 1 (B1): every step opens at the top of the dialog's scroller, on its step bar.
  const stepHeadRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    // The scroller is the DialogBody (or, on a short viewport, the panel itself): every ancestor up to the dialog is reset.
    for (let node = stepHeadRef.current?.parentElement ?? null; node; node = node.parentElement) {
      node.scrollTop = 0;
      if (node.getAttribute("role") === "dialog") break;
    }
  }, [step]);
  // #1982 S4: inbound, the platform fills the profile; outbound, the profile's rows are pushed to the platform.
  const [direction, setDirection] = useState<SyncDirection>("inbound");
  const outbound = direction === "outbound";
  const [section, setSection] = useState<ImportSectionKey | null>(initialSection ?? null);
  const [source, setSource] = useState<ImportSourceKey | null>(initialSection ? (initialSource ?? null) : null);
  const [filters, setFilters] = useState<SyncFilters>({});
  // The batch's type on OpenAEV's taxonomy (#11781): the fallback of a row the source gives no category.
  const [batchType, setBatchType] = useState("generic_asset");
  const [removeGone, setRemoveGone] = useState(false);
  // #5308: every import is a sync; its schedule is Once (run now, kept listed, editable later) or a repeating one.
  // #5395: every sync starts Daily, both directions (Sam, 12 Dec 2026: keep in sync by default, #5210); Once stays a choice.
  const firstSchedule = (_dir: SyncDirection): SyncSchedule => ({ ...defaultSchedule(), frequency: "daily" });
  const [schedule, setSchedule] = useState<SyncSchedule>(() => firstSchedule("inbound"));
  const repeats = schedule.frequency !== "once";
  // #2650: who a sync of OpenCTI, OpenAEV or OpenCRQ acts as in the module; the caller by default.
  const [runAs, setRunAs] = useState("");
  // #3942: the shared-context notice folds to its title once read, remembered on this browser.
  const [noticeFolded, setNoticeFolded] = useState(readNoticeFolded);
  const toggleNotice = () => {
    writeNoticeFolded(!noticeFolded);
    setNoticeFolded(!noticeFolded);
  };
  // The last sync of the picked section and source, for the selection strip (#3942).
  const syncs = useOrganizationSyncs("", open);

  const platform = IMPORT_SOURCE_NAMES[source ?? ""] ?? source ?? "";
  const sectionEntry = sources.data?.sections.find((entry) => entry.section === section);
  const sourceEntry = sectionEntry?.sources.find((entry) => entry.source === source);
  const needsBatchType = !outbound && section === "assets" && source === "opencti";
  const steps = outbound ? OUTBOUND_STEPS : INBOUND_STEPS;
  const stepIndex = steps.indexOf(step);
  const stepTitle = (key: Step): string => (outbound && key in OUTBOUND_STEP_TITLES ? OUTBOUND_STEP_TITLES[key as keyof typeof OUTBOUND_STEP_TITLES] : STEP_TITLES[key]);
  // Outbound is offered only on the sections of this surface that some platform takes (the backend's DIRECTIONS).
  const pushSections = outboundSections(directionMatrix.data, offered);
  const body = () => ({
    section: section as ImportSectionKey,
    source: source as ImportSourceKey,
    filters,
    batch_type: needsBatchType ? batchType : "",
    ...(removeGone ? { remove_gone: true } : {}),
  });

  const close = (next: boolean) => {
    if (!next) {
      setStep("section");
      setDirection("inbound");
      setSection(null);
      setSource(null);
      setFilters({});
      setRemoveGone(false);
      setSchedule(firstSchedule("inbound"));
      setRunAs("");
      apply.reset();
      createSync.reset();
    }
    onOpenChange(next);
  };

  const pickSection = (next: ImportSectionKey) => {
    setSection(next);
    // The source and its filters belong to the section: a new section starts them over.
    const readable = sources.data?.sections.find((entry) => entry.section === next)?.sources.filter((entry) => entry.available) ?? [];
    const first = outbound ? readable.find((entry) => outboundSources(directionMatrix.data, next).includes(entry.source)) : readable[0];
    setSource(first?.source ?? null);
    setFilters({});
  };

  /** The sync's body: the same source, filters, batch type and removal policy, on the schedule picked. */
  const syncBody = () => {
    const { section: syncSection, source: syncSource, filters: syncFilters, batch_type } = body();
    return {
      section: syncSection,
      source: syncSource,
      filters: syncFilters,
      batch_type,
      remove_gone: outbound ? false : removeGone,
      direction,
      ...schedule,
      enabled: true,
      ...(isRunAsModule(syncSource) ? { run_as_user_id: runAs } : {}),
    };
  };

  /** An outbound sync, saved on its schedule. */
  const saveSync = () =>
    createSync.mutate(syncBody(), {
      onSuccess: () => {
        toast({ title: t_i18n("Sync saved"), variant: "success" });
        close(false);
      },
    });

  /**
   * #5308: the import runs as its Once sync (the backend saves or reuses it); a repeating schedule is then set on that
   * same sync, so the table lists one line, never an import apart from its sync.
   */
  const scheduleImport = (job: OrganizationImportJob) => {
    if (!job.sync_id) return started(job);
    updateSync.mutate({ id: job.sync_id, body: syncBody() }, { onSuccess: () => started(job) });
  };

  /** #5216: the job is started, the dialog closes; the source row of Sources and syncs follows the run. */
  const started = (job: OrganizationImportJob) => {
    toast({
      title: job.started === false ? t_i18n("An import from {platform} is already running", { platform }) : t_i18n("Import started"),
      description: t_i18n("Its progress shows on the {platform} row of Sources and syncs. You are notified when it ends.", { platform }),
      variant: "info",
      tag: `org-import-${job.section}-${job.source}`,
    });
    close(false);
  };

  // #3923: no preview. #5216: Import starts the read and save in the background, then the dialog closes.
  const runImport = () => {
    updateSync.reset();
    // The import already started and only the schedule failed: saving the schedule again, never a second import.
    if (repeats && apply.isSuccess) return scheduleImport(apply.data);
    apply.mutate(body(), {
      onSuccess: (job) => {
        if (repeats) return scheduleImport(job);
        started(job);
      },
    });
  };

  const next = () => {
    // The sources may have loaded after the section was picked: the first readable one is proposed then.
    if (step === "section" && source === null) setSource(sectionEntry?.sources.find((entry) => entry.available)?.source ?? null);
    apply.reset();
    createSync.reset();
    setStep(steps[stepIndex + 1]);
  };

  const pickDirection = (next: SyncDirection) => {
    setDirection(next);
    // The sections and platforms differ by direction: the choice starts over.
    setSchedule(firstSchedule(next));
    setSection(null);
    setSource(null);
    setFilters({});
  };
  const canNext =
    (step === "section" && section !== null) ||
    (step === "source" && source !== null && sourceEntry?.available === true) ||
    step === "filters" ||
    step === "mapping";

  const changeFilters = (next: SyncFilters) => setFilters(next);

  const sectionKeys = (Object.keys(SECTION_LABELS) as ImportSectionKey[]).filter((key) => (outbound ? pushSections.includes(key) : !offered || offered.includes(key)));
  // Outbound lists only the platforms that take the section; inbound every platform that fills it.
  const pushTargets = outboundSources(directionMatrix.data, section);
  const sourceEntries = (sectionEntry?.sources ?? []).filter((entry) => !outbound || pushTargets.includes(entry.source));
  const pickSource = (next: ImportSourceKey) => {
    setSource(next);
    setFilters({});
  };
  const choiceId = (key: string) => `org-import-choice-${key}`;

  // The shared radio card (OptionCard); auto-rows-fr makes every row of the grid one height, so the six cards match.
  const directionKeys: SyncDirection[] = pushSections.length > 0 ? ["inbound", "outbound"] : ["inbound"];
  // Two choices, each under its own visible title (UX round 1 on #2020 B1), so they never read as one grid of four cards.
  const sectionStep = (
    <div className="space-y-5">
      {directionKeys.length > 1 && (
        <section className="space-y-2" aria-labelledby="org-import-direction-title">
          <div>
            <SettingsGroupTitle id="org-import-direction-title">{t_i18n("Direction")}</SettingsGroupTitle>
            <SettingsGroupDescription>{t_i18n("Which side is the master of the list.")}</SettingsGroupDescription>
          </div>
        <div
          role="radiogroup"
          aria-labelledby="org-import-direction-title"
          className="grid auto-rows-fr gap-2 sm:grid-cols-2"
          data-testid="org-import.directions"
          onKeyDown={(event) => onRadioKeyDown(event, directionKeys, direction, pickDirection, choiceId)}
        >
          {directionKeys.map((key) => (
            <OptionCard
              key={key}
              id={choiceId(key)}
              selected={direction === key}
              tabIndex={direction === key ? 0 : -1}
              onSelect={() => pickDirection(key)}
              icon={DIRECTION_GLYPHS[key]}
              title={t_i18n(DIRECTION_LABELS[key].title)}
              description={t_i18n(DIRECTION_LABELS[key].hint)}
            />
          ))}
        </div>
        </section>
      )}
      <section className="space-y-2" aria-labelledby={directionKeys.length > 1 ? "org-import-section-title" : undefined}>
      {directionKeys.length > 1 && (
        <div>
          <SettingsGroupTitle id="org-import-section-title">{t_i18n(stepTitle("section"))}</SettingsGroupTitle>
          <SettingsGroupDescription>
            {outbound ? t_i18n("The part of the organization context the sync writes to the platform.") : t_i18n("The part of the organization context the platform fills.")}
          </SettingsGroupDescription>
        </div>
      )}
      <div
        role="radiogroup"
        aria-label={t_i18n(stepTitle("section"))}
        className="grid auto-rows-fr gap-2 sm:grid-cols-2"
        data-testid="org-import.sections"
        onKeyDown={(event) => onRadioKeyDown(event, sectionKeys, section, pickSection, choiceId)}
      >
        {sectionKeys.map((key) => (
          <OptionCard
            key={key}
            id={choiceId(key)}
            selected={section === key}
            tabIndex={section === key || (section === null && key === sectionKeys[0]) ? 0 : -1}
            onSelect={() => pickSection(key)}
            icon={SECTION_GLYPHS[key]}
            title={t_i18n(SECTION_LABELS[key])}
            description={t_i18n(SECTION_HINTS[key])}
          />
        ))}
      </div>
      </section>
    </div>
  );

  const lastSync = (syncs.data ?? []).find((sync) => sync.section === section && sync.source === source && (sync.direction ?? "inbound") === direction);
  const sectionFields = mappingFieldsOf(section, source);
  const selectionStrip = sourceEntry?.available ? (
    <div className="flex flex-wrap items-center gap-x-4 gap-y-1 rounded-sm bg-elevation-hover/50 px-3 py-2 content-compact" data-testid="org-import.selection">
      <span className="font-medium text-default-primary">{platform}</span>
      <span className="text-default-secondary">
        {outbound
          ? t_i18n("Receives: {section}", { section: t_i18n(SECTION_LABELS[section as ImportSectionKey]) })
          : t_i18n("Fills: {section}", { section: t_i18n(SECTION_LABELS[section as ImportSectionKey]) })}
        {!outbound && sectionFields > 0 && ` · ${t_i18n("{count, plural, one {# field mapped} other {# fields mapped}}", { count: sectionFields })}`}
      </span>
      <span className="text-default-secondary">
        {lastSync?.last_run_at
          ? t_i18n("Last sync {when}", { when: formatTimeAgo(intl, lastSync.last_run_at) })
          : lastSync
            ? t_i18n("Sync saved, not run yet")
            : t_i18n("No sync of this section from this platform yet")}
      </span>
    </div>
  ) : null;

  const sourceStep = (
    <div className="space-y-3">
      {noticeFolded ? (
        <button
          type="button"
          onClick={toggleNotice}
          aria-expanded={false}
          className="flex items-center gap-1.5 rounded-sm content-compact text-default-secondary hover:text-default-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus"
          data-testid="org-import.notice-toggle"
        >
          <Icon name="info" size={16} className="size-3.5" />
          {outbound ? t_i18n("Pushed from the inventory") : t_i18n("Shared inventory")}
          <Icon name="chevron-right" size={16} className="size-3.5" />
        </button>
      ) : (
        <div className="space-y-1">
          <InventorySharedNotice elevation={1} direction={direction} />
          <button
            type="button"
            onClick={toggleNotice}
            aria-expanded
            className="rounded-sm content-compact text-default-secondary hover:text-default-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus"
            data-testid="org-import.notice-toggle"
          >
            {t_i18n("Fold this notice")}
          </button>
        </div>
      )}
      {sources.isLoading && (
        <p className="flex items-center gap-2 content-compact text-default-secondary">
          <Spinner size="sm" />
          {t_i18n("Checking the connected platforms")}
        </p>
      )}
      {sources.isError && <p className="content-compact text-feedback-error-primary">{t_i18n("The connected platforms could not be listed. Try again in a moment.")}</p>}
      {sources.data && (
        <InventorySourceCatalog
          entries={sourceEntries}
          selected={source}
          onSelect={pickSource}
          onClear={() => setSource(null)}
          onConfirm={(picked) => {
            pickSource(picked);
            apply.reset();
            createSync.reset();
            setStep(steps[stepIndex + 1]);
          }}
          outbound={outbound}
          choiceId={choiceId}
          label={t_i18n(stepTitle("source"))}
        />
      )}
      {selectionStrip}
    </div>
  );

  const filtersStep = (
    <div className="space-y-4">
      <SyncFilterFields section={section} source={source} direction={direction} filters={filters} onChange={changeFilters} active={open && step === "filters"} hasOtherFields={needsBatchType} />
      {needsBatchType && (
        <SettingsField
          id="org-import-batch-type"
          label={t_i18n("Type when OpenCTI gives none")}
          helper={t_i18n("Only for Systems with no category in OpenCTI; the others keep their own.")}
          info={t_i18n("Run one import per type, each with its own filters, to type a mixed inventory.")}
        >
          <SearchableSelect
            id="org-import-batch-type"
            aria-labelledby={settingsFieldLabelId("org-import-batch-type")}
            aria-describedby={settingsFieldHintId("org-import-batch-type")}
            searchable
            sort={false}
            options={typeOptions(t_i18n)}
            value={batchType}
            onValueChange={setBatchType}
            className="w-full"
          />
        </SettingsField>
      )}
    </div>
  );

  const mapping = MAPPINGS[`${section}:${source}`];
  const mappedFields = new Set(mapping?.rows.map((row) => row.to));
  const notProvided = (mapping?.fields ?? []).filter((field) => !mappedFields.has(field));

  const mappingStep = (
    <div className="space-y-3">
      <table className="w-full content-compact" data-testid="org-import.mapping">
        <thead>
          <tr className="text-left text-default-secondary">
            <th className="py-1 pr-3 font-medium">{t_i18n("In the profile")}</th>
            <th className="py-1 font-medium">{t_i18n("In {platform}", { platform })}</th>
          </tr>
        </thead>
        <tbody>
          {(mapping?.rows ?? []).map((row) => (
            <tr key={row.to} className="border-t border-elevation-subtle align-top">
              <td className="py-1.5 pr-3 text-default-primary">{t_i18n(PROFILE_FIELDS[row.to])}</td>
              <td className="py-1.5 text-default-primary">
                {row.from.length > 0 && <code className="font-mono content-compact break-all">{row.from.join(" + ")}</code>}
                {row.note && <span className="block text-default-secondary">{t_i18n(MAPPING_NOTES[row.note])}</span>}
                {row.fallback && <span className="block text-default-secondary">{t_i18n("Fallback: {fallback}", { fallback: t_i18n(MAPPING_NOTES[row.fallback]) })}</span>}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {notProvided.length > 0 && (
        <p className="content-compact text-default-secondary" data-testid="org-import.not-provided">
          {t_i18n("Not provided by {platform}: {fields}. Rows keep what you typed for them.", { platform, fields: notProvided.map((field) => t_i18n(PROFILE_FIELDS[field])).join(", ") })}
        </p>
      )}
    </div>
  );

  /** The reason of a refused import or sync, as the backend words it (never "<platform> could not be read" for a local refusal, #3923). */
  const reasonOf = (error: Error | null): string => {
    const detail = (error as (Error & { detail?: unknown }) | null)?.detail;
    return typeof detail === "string" ? detail : (error?.message ?? "");
  };

  // The last step (#3923: no preview): inbound, the import once or kept in sync; outbound, the schedule of the push.
  const saveStep = outbound ? (
    <div className="space-y-3" data-testid="org-import.save">
      <p className="content-compact text-default-secondary">
        {t_i18n("Each run writes the selected rows to {platform}, whatever their number. Later runs update and remove only what this sync created; the rest of {platform} is never touched.", { platform })}
      </p>
      <SettingsField id="org-import-sync" label={t_i18n("Schedule")} helper={t_i18n("The sync runs on this schedule, with these filters.")}>
        <SyncScheduleFields idPrefix="org-import-sync" value={schedule} onChange={setSchedule} direction="outbound" />
      </SettingsField>
      {isRunAsModule(source) ? (
        <ModuleRunAsField module={source} value={runAs} onChange={setRunAs} active={open} disabled={createSync.isPending} />
      ) : (
        <InventorySharedNotice elevation={1} direction="outbound" actor={{ mode: "runs", who: meLabel }} />
      )}
      {createSync.isError && (
        <div className="space-y-1" data-testid="org-import.sync-error">
          <p className="content-compact text-feedback-error-primary">{t_i18n("The sync was not saved.")}</p>
          {reasonOf(createSync.error) && <p className="content-compact text-default-secondary">{t_i18n("Reason: {reason}", { reason: reasonOf(createSync.error) })}</p>}
        </div>
      )}
    </div>
  ) : (
    <div className="space-y-3" data-testid="org-import.save">
      <p className="content-compact text-default-secondary">
        {t_i18n("Import reads {platform} whole, page by page, whatever its size. Rows typed by hand are kept as typed.", { platform })}{" "}
        {t_i18n("It runs in the background: this dialog closes at once and the {platform} row of Sources and syncs shows its progress.", { platform })}
      </p>
      <SettingsSwitchField
        id="org-import-remove-gone"
        label={t_i18n("Remove the rows {platform} no longer returns", { platform })}
        helper={t_i18n("Only rows a previous import from {platform} wrote; off, they are kept.", { platform })}
        checked={removeGone}
        onCheckedChange={setRemoveGone}
      />
      <SyncScheduleFields idPrefix="org-import-sync" value={schedule} onChange={setSchedule} />
      {repeats && isRunAsModule(source) && <ModuleRunAsField module={source} value={runAs} onChange={setRunAs} active={open} disabled={updateSync.isPending} />}
      {!(repeats && isRunAsModule(source)) && <InventorySharedNotice elevation={1} actor={{ mode: repeats ? "runs" : "reads", who: meLabel }} />}
      {apply.isError && (
        <div className="space-y-1" data-testid="org-import.apply-error">
          <p className="content-compact text-feedback-error-primary">{t_i18n("The import was not started.")}</p>
          {reasonOf(apply.error) && <p className="content-compact text-default-secondary">{t_i18n("Reason: {reason}", { reason: reasonOf(apply.error) })}</p>}
        </div>
      )}
      {updateSync.isError && (
        <p className="content-compact text-feedback-error-primary" data-testid="org-import.sync-error">
          {t_i18n("The import started, but its schedule was not saved. Import again to save it, or edit the sync in Sources and syncs.")}
        </p>
      )}
    </div>
  );

  const content = { section: sectionStep, source: sourceStep, filters: filtersStep, mapping: mappingStep, save: saveStep }[step];
  // A sync of a module saves only once somebody is chosen to act as there (#2650).
  const runAsMissing = isRunAsModule(source) && !runAs;
  const busy = apply.isPending || createSync.isPending || updateSync.isPending;

  return (
    <Dialog open={open} onOpenChange={close}>
      <DialogContent size="lg">
        <DialogHeader>
          <DialogTitle>{outbound ? t_i18n("Push to a platform") : t_i18n("Import from a platform")}</DialogTitle>
          <DialogDescription>
            {outbound
              ? t_i18n("One section to one platform, no AI. Nothing is written before Save, and the platform's own rows are never touched.")
              : t_i18n("One section from one platform, no AI. Nothing is saved before Import, and rows typed by hand are kept.")}
          </DialogDescription>
        </DialogHeader>
        <DialogBody className="-m-1 space-y-4 p-1">
          <div className="space-y-1" ref={stepHeadRef}>
            <StepBar
              ariaLabel={t_i18n("Steps")}
              testIdPrefix="org-import.step-bar"
              steps={steps.map((key, i) => ({
                key,
                title: t_i18n(stepTitle(key)),
                state: i === stepIndex ? "current" : i < stepIndex ? "settled" : "todo",
                // A completed step can be revisited; a step ahead is reached with Next only.
                disabled: i > stepIndex || busy,
              }))}
              onSelect={(i) => {
                if (i < stepIndex) setStep(steps[i]);
              }}
            />
            <p className="content-compact font-medium text-default-secondary" data-testid="org-import.step">
              {t_i18n("Step {current} of {total}: {title}", { current: stepIndex + 1, total: steps.length, title: t_i18n(stepTitle(step)) })}
            </p>
          </div>
          {content}
        </DialogBody>
        <DialogFooter>
          <Button variant="secondary" onClick={() => close(false)}>
            {t_i18n("Cancel")}
          </Button>
          {stepIndex > 0 && (
            <Button variant="secondary" onClick={() => setStep(steps[stepIndex - 1])} disabled={busy}>
              {t_i18n("Back")}
            </Button>
          )}
          {step === "save" ? (
            <Button
              onClick={outbound ? saveSync : runImport}
              disabled={busy || ((outbound || repeats) && runAsMissing)}
              aria-busy={busy || undefined}
            >
              {busy && <Spinner size="sm" tone="inherit" label={t_i18n("Saving...")} />}
              {outbound ? t_i18n("Save the sync") : repeats ? t_i18n("Import and keep in sync") : t_i18n("Import")}
            </Button>
          ) : (
            <Button onClick={next} disabled={!canNext}>
              {t_i18n("Next")}
            </Button>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
