// SPDX-License-Identifier: Apache-2.0

/**
 * The filters of an organization profile import (#11909) and of the sync saved
 * from it (#11913): their names, the words of their values, and a sync's filters
 * in one line, shared by the import stepper and Settings > Organization > Syncs.
 */
import { ASSET_CRITICALITY_LABELS, taxonomyValueLabel } from "@/lib/asset-taxonomy";

/** @i18n-keys */
export const FILTER_LABELS = {
  labels: "Labels",
  markings: "Markings",
  created_by: "Author",
  creator: "Creator",
  asset_groups: "Asset groups",
  tags: "Tags",
  category: "Category",
  subcategory: "Subcategory",
  criticality: "Criticality",
  internet_facing: "Exposure",
  environment: "Environment",
  platform: "Platform or OS",
  type: "Security platform type",
  created_after: "Created on or after",
  min_criticality: "Lowest criticality",
  tenant_id: "Tenant",
  // The OpenCRQ lists a primary-asset push files its rows into (#5263).
  organization_id: "OpenCRQ organization",
  business_value_category_id: "Business value category",
  link_supporting_assets: "Link supporting assets to primary assets",
  pir_ids: "PIRs",
  search: "Name contains",
  // Microsoft Intune and Defender for Endpoint (#1251).
  operating_system: "Operating system",
  compliance: "Compliance",
  ownership: "Ownership",
  last_seen_days: "Last seen",
  include_owner: "Device owner",
  os_platform: "OS platform",
  health_status: "Sensor health",
  exposure_level: "Exposure level",
  // GitHub and GitLab repositories.
  organizations: "Organizations",
  groups: "Groups",
  include_archived: "Archived repositories",
  include_forks: "Forks",
  skip_dependencies: "Skip dependencies",
  // Tanium, CrowdStrike Falcon and ServiceNow CMDB.
  skip_software: "Skip software",
  filter_query: "FQL filter",
  ci_class: "CI class",
  operational_status: "Operational status",
  query: "Encoded query",
  // Wiz cloud workloads (#3925).
  entity_type: "Resource type",
  cloud_platform: "Cloud platform",
  subscription: "Cloud account",
  project: "Wiz project",
  // AWS native resources (#3928).
  resource_type: "Resource type",
  regions: "Regions",
  // Azure native resources (#3928).
  azure_type: "Resource type",
  subscriptions: "Subscriptions",
  // Google Cloud native resources (#3928).
  gcp_type: "Resource type",
  asset_query: "Cloud Asset query",
  // Vulnerability scanner asset lists (#3928).
  scan_coverage: "Seen by",
  // Kubernetes (#3928 S3).
  k8s_type: "Resource type",
  namespaces: "Namespaces",
  // Entra ID identities (#3928 S4).
  entra_type: "Identity type",
  include_all_users: "Users without a role",
  include_disabled: "Disabled accounts",
  // Okta identities (#3929).
  okta_type: "Identity type",
} as const;
export type FilterKey = keyof typeof FILTER_LABELS;

/** OpenCRQ's criticality levels of the "Lowest criticality" filter. @i18n-keys */
export const MIN_CRITICALITY_LABELS = { low: "Low", medium: "Medium", high: "High", very_high: "Very high" } as const;

/** @i18n-keys */
export const EXPOSURE_LABELS = { yes: "Internet-facing", no: "Not internet-facing", unknown: "Exposure unknown" } as const;

/** @i18n-keys */
export const ENVIRONMENT_LABELS = { production: "Production", staging: "Staging", development: "Development", test: "Test", other: "Other" } as const;

/** The words of the Microsoft endpoint filter values (the APIs' own enumerations, #1251). @i18n-keys */
const MICROSOFT_VALUE_LABELS = {
  compliant: "Compliant",
  noncompliant: "Not compliant",
  ingraceperiod: "In grace period",
  conflict: "Conflict",
  error: "Error",
  unknown: "Unknown",
  company: "Company",
  personal: "Personal",
  active: "Active",
  inactive: "Inactive",
  impairedcommunication: "Impaired communication",
  nosensordata: "No sensor data",
  high: "High",
  medium: "Medium",
  low: "Low",
  none: "None",
  windows11: "Windows 11",
  windows10: "Windows 10",
  windowsserver2022: "Windows Server 2022",
  windowsserver2019: "Windows Server 2019",
} as const;

/** The Microsoft filters whose values are enumerations worded above. */
const MICROSOFT_WORDED: ReadonlySet<string> = new Set(["compliance", "ownership", "health_status", "exposure_level", "os_platform"]);

/** ServiceNow's operational status choice values. @i18n-keys */
const OPERATIONAL_STATUS_LABELS = { "1": "Operational", "2": "Non-operational", "3": "Repair in progress", "4": "DR standby", "5": "Ready", "6": "Retired (ServiceNow status)" } as const;

/**
 * The picked filters whose values keep the source's own order instead of an A to Z
 * sort of their translated words: a scale (criticality) or a lifecycle (ServiceNow's
 * operational status, Operational first, Retired last), so the order never changes
 * with the language (UX round 2 of #1565).
 */
const SOURCE_ORDERED_FILTERS: ReadonlySet<string> = new Set(["criticality", "operational_status"]);

/** Whether the picker of a filter keeps the order the source gives its values. */
export function keepsSourceOrder(key: string): boolean {
  return SOURCE_ORDERED_FILTERS.has(key);
}

/** ServiceNow's CMDB hardware classes a sync may read. @i18n-keys */
const CI_CLASS_LABELS = { cmdb_ci_computer: "Computers", cmdb_ci_server: "Servers", cmdb_ci_hardware: "All hardware", cmdb_ci_netgear: "Network gear" } as const;

/** The Wiz graph entity types a sync may read (#3925). @i18n-keys */
const ENTITY_TYPE_LABELS = {
  VIRTUAL_MACHINE: "Virtual machines",
  CONTAINER: "Containers",
  CONTAINER_IMAGE: "Container images",
  KUBERNETES_CLUSTER: "Kubernetes clusters",
  SERVERLESS: "Serverless functions",
  BUCKET: "Storage buckets",
  DATABASE: "Databases",
} as const;

/** The AWS resource types a sync may read (#3928). @i18n-keys */
const RESOURCE_TYPE_LABELS = {
  instance: "EC2 instances",
  database: "RDS databases",
  load_balancer: "Load balancers",
  function: "Lambda functions",
  kubernetes_cluster: "EKS clusters",
  bucket: "S3 buckets",
} as const;

/** The Azure resource types a sync may read (#3928). @i18n-keys */
const AZURE_TYPE_LABELS = {
  virtual_machine: "Virtual machines",
  sql_server: "Azure SQL servers",
  postgresql: "PostgreSQL servers",
  mysql: "MySQL servers",
  cosmos_db: "Cosmos DB accounts",
  load_balancer: "Load balancers",
  application_gateway: "Application gateways",
  app_service: "App Service apps",
  function_app: "Function apps",
  aks_cluster: "AKS clusters",
  storage_account: "Storage accounts",
} as const;

/** The Google Cloud resource types a sync may read (#3928). @i18n-keys */
const GCP_TYPE_LABELS = {
  compute_instance: "Compute Engine instances",
  cloud_sql: "Cloud SQL instances",
  gke_cluster: "GKE clusters",
  cloud_run: "Cloud Run services",
  cloud_function: "Cloud Functions",
  forwarding_rule: "Load balancer forwarding rules",
  bucket: "Cloud Storage buckets",
} as const;

/** How a vulnerability scanner sees an asset (#3928). @i18n-keys */
const SCAN_COVERAGE_LABELS = {
  agent: "Scanner agent",
  authenticated: "Credentialed scan",
  unauthenticated: "Network scan only",
} as const;

/** The Kubernetes resources a sync may read (#3928 S3). @i18n-keys */
const K8S_TYPE_LABELS = {
  cluster: "The cluster",
  node: "Nodes",
  workload: "Workloads",
  image: "Container images",
} as const;

/** The Entra ID identities a sync may read (#3928 S4). @i18n-keys */
const ENTRA_TYPE_LABELS = {
  user: "Users",
  service_principal: "Service principals",
  application: "App registrations",
  group: "Groups",
} as const;

/** The Okta identities a sync may read (#3929). @i18n-keys */
const OKTA_TYPE_LABELS = {
  user: "Users",
  group: "Groups",
  application: "Applications",
} as const;

/** The filters whose values are ids of the source (labels, markings, authors, groups, tags, PIRs, tenant, OpenCRQ organization and category): counted, never printed. */
const ID_FILTERS: ReadonlySet<string> = new Set(["labels", "markings", "created_by", "creator", "asset_groups", "tags", "pir_ids", "tenant_id", "organization_id", "business_value_category_id"]);

/** The on/off filters: a switch row of their own, "true" when on. @i18n-keys */
const SWITCH_VALUE_LABELS = {
  include_owner: "Kept as the asset owner",
  include_archived: "Included",
  include_forks: "Included",
  skip_dependencies: "Not read",
  skip_software: "Not read (software)",
  include_all_users: "Included",
  include_disabled: "Included",
} as const;

type Translate = (text: string, values?: Record<string, string | number>) => string;

/** The OpenCRQ primary-asset sync's link option (#1591): on unless its filter says "false" (backend link_option_on). */
export function linkOptionOn(filters: Record<string, unknown> | null | undefined): boolean {
  const raw = filters?.link_supporting_assets;
  const value = Array.isArray(raw) ? raw[0] : raw;
  return !["false", "0", "off", "no"].includes(String(value ?? "").trim().toLowerCase());
}

/** The words of one filter value as the source writes it: a taxonomy, criticality, exposure or environment in the profile's words, else the value. */
export function filterValueLabel(t: Translate, key: string, value: string): string {
  const lower = value.toLowerCase();
  if (key === "category" || key === "subcategory" || key === "type") return taxonomyValueLabel(t, value);
  if (key === "criticality" && lower in ASSET_CRITICALITY_LABELS) return t(ASSET_CRITICALITY_LABELS[lower as keyof typeof ASSET_CRITICALITY_LABELS]);
  if (key === "min_criticality" && lower in MIN_CRITICALITY_LABELS) return t(MIN_CRITICALITY_LABELS[lower as keyof typeof MIN_CRITICALITY_LABELS]);
  if (key === "internet_facing" && lower in EXPOSURE_LABELS) return t(EXPOSURE_LABELS[lower as keyof typeof EXPOSURE_LABELS]);
  if (key === "environment" && lower in ENVIRONMENT_LABELS) return t(ENVIRONMENT_LABELS[lower as keyof typeof ENVIRONMENT_LABELS]);
  if (MICROSOFT_WORDED.has(key) && lower in MICROSOFT_VALUE_LABELS) return t(MICROSOFT_VALUE_LABELS[lower as keyof typeof MICROSOFT_VALUE_LABELS]);
  if (key === "operational_status" && value in OPERATIONAL_STATUS_LABELS) return t(OPERATIONAL_STATUS_LABELS[value as keyof typeof OPERATIONAL_STATUS_LABELS]);
  if (key === "ci_class" && value in CI_CLASS_LABELS) return t(CI_CLASS_LABELS[value as keyof typeof CI_CLASS_LABELS]);
  if (key === "entity_type" && value in ENTITY_TYPE_LABELS) return t(ENTITY_TYPE_LABELS[value as keyof typeof ENTITY_TYPE_LABELS]);
  if (key === "resource_type" && value in RESOURCE_TYPE_LABELS) return t(RESOURCE_TYPE_LABELS[value as keyof typeof RESOURCE_TYPE_LABELS]);
  if (key === "azure_type" && value in AZURE_TYPE_LABELS) return t(AZURE_TYPE_LABELS[value as keyof typeof AZURE_TYPE_LABELS]);
  if (key === "gcp_type" && value in GCP_TYPE_LABELS) return t(GCP_TYPE_LABELS[value as keyof typeof GCP_TYPE_LABELS]);
  if (key === "k8s_type" && value in K8S_TYPE_LABELS) return t(K8S_TYPE_LABELS[value as keyof typeof K8S_TYPE_LABELS]);
  if (key === "entra_type" && value in ENTRA_TYPE_LABELS) return t(ENTRA_TYPE_LABELS[value as keyof typeof ENTRA_TYPE_LABELS]);
  if (key === "okta_type" && value in OKTA_TYPE_LABELS) return t(OKTA_TYPE_LABELS[value as keyof typeof OKTA_TYPE_LABELS]);
  if (key === "scan_coverage" && value in SCAN_COVERAGE_LABELS) return t(SCAN_COVERAGE_LABELS[value as keyof typeof SCAN_COVERAGE_LABELS]);
  if (key === "last_seen_days" && /^\d+$/.test(value)) return t("{count, plural, one {Within # day} other {Within # days}}", { count: Number(value) });
  if (key in SWITCH_VALUE_LABELS) return t(SWITCH_VALUE_LABELS[key as keyof typeof SWITCH_VALUE_LABELS]);
  if (key === "link_supporting_assets") return linkOptionOn({ link_supporting_assets: value }) ? t("On") : t("Off");
  return value;
}

/**
 * A sync's filters in one line, in the viewer's language: "Category: Host, Server; Labels: 2 values".
 * An id filter is counted (its ids mean nothing to a reader); a date is written in the viewer's locale;
 * a filter this screen does not know is left out. Null when no filter is set.
 */
export function filtersSummary(t: Translate, locale: string, filters: Record<string, unknown> | null | undefined): string | null {
  const parts: string[] = [];
  for (const [key, raw] of Object.entries(filters ?? {})) {
    if (!(key in FILTER_LABELS)) continue;
    const values = (Array.isArray(raw) ? raw : raw ? [raw] : []).map(String).filter(Boolean);
    if (values.length === 0) continue;
    let shown: string;
    if (ID_FILTERS.has(key)) shown = t("{count, plural, one {# value} other {# values}}", { count: values.length });
    else if (key === "created_after") {
      const day = new Date(`${values[0]}T00:00:00Z`);
      shown = Number.isNaN(day.getTime()) ? values[0] : new Intl.DateTimeFormat(locale, { dateStyle: "medium", timeZone: "UTC" }).format(day);
    } else shown = values.map((value) => filterValueLabel(t, key, value)).join(", ");
    parts.push(t("{filter}: {values}", { filter: t(FILTER_LABELS[key as FilterKey]), values: shown }));
  }
  return parts.length > 0 ? parts.join("; ") : null;
}
