// SPDX-License-Identifier: Apache-2.0

/**
 * The canonical asset store of the organization (#1178, dev-docs/asset-model.md section 9): one asset per real
 * thing across sources, its software (one entity per vendor and product, #1495), the merge and split decisions and the SBOMs.
 * Read by the CTEM > Inventory page; every list is paginated on the server (`limit` at most 200).
 */

import { useCallback } from "react";
import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api";

/** One field of a canonical asset: the value shown, the source that set it and every source's value. */
export interface AssetFieldOrigin {
  value: unknown;
  source?: string | null;
  /** The value each record gives, a person's (`manual`) beside the one its source sends (#7355). */
  candidates?: { source: string; external_id?: string; value: unknown }[];
  /** Set on a criticality its source derived instead of declaring (#7321): the security need and the primary assets behind it. */
  derived?: DerivedCriticality | null;
}

export interface DerivedCriticality {
  declared: string;
  criterion: string;
  /** The first names; `primary_assets_total` counts them all. */
  primary_assets: string[];
  primary_assets_total: number;
}

export interface CanonicalAssetSummary {
  id: string;
  name: string;
  category: string | null;
  subcategory: string | null;
  criticality: string | null;
  internet_facing: string | null;
  /** The asset owner (#5583): the person or group accountable for it, informational (the CTEM owner routes). */
  asset_owner?: string | null;
  /** The person using the device as an endpoint manager or an EDR reports it (#5583). */
  device_user?: string | null;
  /** No source has seen it for the number of days set in Inventory > Configuration (#7459); absent on an older API. */
  stale?: boolean;
  os_family: string | null;
  os_version: string | null;
  sources: string[];
  software_count: number;
  /** The earliest first seen and the latest last seen its sources give (#7460), null when none does; absent on an older API. */
  first_seen?: string | null;
  last_seen?: string | null;
  merged_on: string[];
  /** The source records merged into it (what a merge names); absent on an older API. */
  records?: AssetRecordRef[];
}

export interface AssetSoftware {
  /** The software this row installs (its page), absent before the first rebuild links it (#1495). */
  software_id?: string | null;
  vendor: string;
  product: string;
  /** The name shown: `vendor product` unless the product already says the vendor (#4148); absent on an older API. */
  name?: string;
  /** What the source reported before it was made readable (a Store app's signing certificate and package id, #4148). */
  raw_vendor?: string | null;
  raw_product?: string | null;
  /** `unknown` when no source knows it, never empty. */
  version: string;
  cpe: string | null;
  purl: string | null;
  install_date: string | null;
  /** The component that bundles this one (an image), when it came from an SBOM. */
  bundled_in: string | null;
  first_seen: string | null;
  last_seen: string | null;
  sources: string[];
}

export interface AssetSourceRecord {
  /** The asset record a row write addresses (#1543); absent on an older API. */
  id?: string;
  source: string;
  external_id: string;
  identifiers: Record<string, unknown>;
  fields: Record<string, unknown>;
  /** When its source first saw it (#7460), null when the source does not say; absent on an older API. */
  first_seen?: string | null;
  last_seen: string | null;
  /** The record's page in the product it came from (#4299), null when no reliable address is known; absent on an older API. */
  url?: string | null;
}

export interface CanonicalAssetDetail extends CanonicalAssetSummary {
  fields: Record<string, AssetFieldOrigin>;
  explanation: string;
  possible_matches: unknown[];
  records: AssetSourceRecord[];
  /** The asset groups any of its records belongs to (#1556), by name. */
  groups?: { id: string; name: string; source: string; criticality?: string }[];
  /** The stored links to the primary assets it supports (#1591, #6623), one per path and source; absent on an older API. */
  primary_assets?: AssetPrimaryAssetLink[];
  software: { items: AssetSoftware[]; total: number; offset: number; limit: number };
  /** The cryptographic components the discovery sources stored on it (#3976 slice 5), the quantum-vulnerable first. */
  crypto?: AssetCrypto;
  /** The asset owner and the device user (#5583), each linked to the inventory identity of the same name; absent on an older API. */
  people?: Partial<Record<"asset_owner" | "device_user", AssetPerson>>;
}

/** One stored link from an asset to a primary asset it supports. */
export interface AssetPrimaryAssetLink {
  /** The primary asset's link key (`primaryAssetLinkKey`), never its display name. */
  primary_asset: string;
  /** What is linked: the asset itself, or the asset group it belongs to. */
  through: string;
  through_kind: string;
  /** Where the link comes from: `manual`, `rule`, `opencrq`. */
  source: string;
  roles: string[];
}

/** An inventory identity (an Entra or Okta user or group) a person's text matches (#5583). */
export interface AssetPersonIdentity {
  id: string;
  name: string;
  status: string | null;
  subcategory: string | null;
}

/** A person an asset names: the text its source sent, and the identity it matches, if any (free text otherwise). */
export interface AssetPerson {
  name: string;
  identity: AssetPersonIdentity | null;
}

/** Whether a cryptographic component is breakable by a quantum computer (ctem_crypto_inventory QV_*). */
export type QuantumVerdict = "yes" | "no" | "unknown";

/** One cryptographic component of an asset, as one source states it (crypto_inventory.CryptoComponent). */
export interface AssetCryptoComponent {
  source: string;
  asset: string;
  kind: "algorithm" | "certificate" | "protocol" | "key";
  name: string;
  quantum_vulnerable: QuantumVerdict;
  key_size?: number;
  protocol?: string;
  certificate?: string;
  location?: string;
  read_at: string | null;
}

export interface AssetCrypto {
  items: AssetCryptoComponent[];
  /** Every component stored, beyond the listed cap. */
  total: number;
  counts: Record<string, number>;
}

export interface Page<T> {
  items: T[];
  total: number;
  offset: number;
  limit: number;
}

/** The types of a software (organization_software_store.SOFTWARE_TYPES). */
export type SoftwareType = "application" | "operating_system" | "library" | "firmware" | "container_image" | "saas";

/** How sure its CPE is (organization_asset_identity.CPE_CONFIDENCES). */
export type CpeState = "override" | "reported" | "high" | "medium" | "low" | "unresolved";

/** One software of the organization (#1495): one per vendor and product across every asset and SBOM. */
export interface SoftwareSummary {
  id: string;
  name: string;
  vendor: string;
  product: string;
  type: SoftwareType;
  description: string;
  cpe: string;
  cpe_state: CpeState;
  cpe_override: string;
  purl: string;
  /** `synced`: a source reports it, read-only; `manual`: typed by an administrator. */
  origin: "synced" | "manual";
  editable: boolean;
  sources: string[];
  version_count: number;
  asset_count: number;
  has_unknown_version: boolean;
  first_seen: string | null;
  last_seen: string | null;
}

export interface SoftwareVersion {
  id: string;
  /** `unknown` when no source knows it, never empty. */
  version: string;
  cpe: string;
  purl: string;
  eol: string | null;
  asset_count: number;
  first_seen: string | null;
  last_seen: string | null;
}

export interface SoftwareInstallation {
  asset_id: string;
  asset_name: string;
  version_id: string | null;
  version: string;
  install_date: string | null;
  bundled_in: string | null;
  sources: string[];
  first_seen: string | null;
  last_seen: string | null;
}

/** One dependency edge: a version of this software and the version of another it depends on (or that uses it). */
export interface SoftwareEdge {
  /** `depends_on` or `bundled_in`. */
  kind: string;
  scope: string;
  from_version_id: string;
  version_id: string;
  version: string;
  software_id: string;
  software_name: string;
}

export interface SoftwareDetail extends SoftwareSummary {
  versions: SoftwareVersion[];
  installations: Page<SoftwareInstallation>;
  depends_on: SoftwareEdge[];
  used_by: SoftwareEdge[];
}

/** The server filters of the software list, each a facet of its filter panel (`GET /software/facets`, #5261). */
export type SoftwareFilterKey = "type" | "origin" | "source" | "cpe_state";

/** The server filters of the asset group list, each a facet of its filter panel (`GET /asset-groups/facets`, #5261). */
export type AssetGroupFilterKey = "source" | "environment" | "internet_facing";

const KEY = ["organization-assets"] as const;

function pageQuery(params: Record<string, string | number | readonly string[] | undefined>): string {
  const search = new URLSearchParams();
  for (const [name, value] of Object.entries(params)) {
    if (value === undefined || value === "") continue;
    // A list is the same name repeated, one value each (the API's list filters).
    if (Array.isArray(value)) value.forEach((one) => search.append(name, one));
    else search.set(name, String(value));
  }
  return search.toString();
}

/** The asset fields the list filters on, the source of a record and the asset group by id (`GET /assets/facets`). */
export type AssetFilterKey = "category" | "subcategory" | "criticality" | "internet_facing" | "source" | "group" | "asset_owner" | "device_user" | "stale";

/** What the asset list sorts on (organization_asset_store.ASSET_SORTS). */
export type AssetSortKey = "name" | "first_seen" | "last_seen";

/** One facet value with the assets it holds; a subcategory names its category, a group its name (`label`). */
export interface AssetFacetValue {
  value: string;
  count: number;
  category?: string;
  label?: string;
}

export type AssetFacets = Record<AssetFilterKey, AssetFacetValue[]>;

/**
 * A page of canonical assets, filtered on a name substring and on the filter values picked. A picker inside a form
 * passes `throwOnError: false`: a failed read then stays in its field instead of replacing the page and what was typed.
 */
export function useCanonicalAssets(
  query: {
    q?: string;
    offset: number;
    limit: number;
    filters?: Partial<Record<AssetFilterKey, readonly string[]>>;
    /** The server sort (#7460): by name when absent; an asset without the date comes last. */
    sort?: AssetSortKey;
    order?: "asc" | "desc";
  },
  options?: { throwOnError?: boolean },
) {
  const qs = pageQuery({ q: query.q?.trim(), offset: query.offset, limit: query.limit, sort: query.sort, order: query.order, ...query.filters });
  return useQuery<Page<CanonicalAssetSummary>>({
    queryKey: [...KEY, "list", qs],
    queryFn: () => api.get(`/inventory/assets?${qs}`),
    placeholderData: keepPreviousData,
    ...(options?.throwOnError === false ? { throwOnError: false } : {}),
  });
}

/**
 * The values each asset filter offers with their counts, read from the store: a facet's counts apply the search and
 * the other facets picked (#1501), so the sidebar says how many assets a value adds.
 */
export function useAssetFacets(query: { q?: string; filters?: Partial<Record<AssetFilterKey, readonly string[]>> } = {}) {
  const qs = pageQuery({ q: query.q?.trim(), ...query.filters });
  return useQuery<AssetFacets>({
    queryKey: [...KEY, "facets", qs],
    queryFn: () => api.get(`/inventory/assets/facets${qs ? `?${qs}` : ""}`),
    placeholderData: keepPreviousData,
    throwOnError: false,
  });
}

/**
 * One canonical asset with its field origins, its records and a page of its software; `q` (#4040) narrows the
 * software to the rows whose vendor, product, version or purl holds it, and the total counts the matches.
 */
export function useCanonicalAsset(id: string | undefined, software: { offset: number; limit: number; q?: string }) {
  const qs = pageQuery({ software_offset: software.offset, software_limit: software.limit, software_q: software.q?.trim() });
  return useQuery<CanonicalAssetDetail>({
    queryKey: [...KEY, "detail", id, qs],
    queryFn: () => api.get(`/inventory/assets/${id}?${qs}`),
    enabled: Boolean(id),
    placeholderData: keepPreviousData,
    // An asset a sync, a merge or a split replaced answers 404: the page draws its not-found state, never the
    // section error boundary, and a retry would not bring it back (UX round 1 on #1254, B5).
    retry: (failureCount, error) => !isAssetNotFound(error) && failureCount < 2,
    throwOnError: (error) => !isAssetNotFound(error),
  });
}

/** A 404 on one asset: it does not exist (any more). */
export function isAssetNotFound(error: unknown): boolean {
  return (error as { status?: number } | null)?.status === 404;
}

/** The strong identifier kinds, most reliable first (organization_asset_identity.DEFAULT_KEY_ORDER). */
type IdentityKey = "serial" | "cloud_resource_id" | "repository" | "device_id" | "mac" | "fqdn" | "hostname";

interface IdentitySettings {
  key_order: IdentityKey[];
  /** Per field, the sources or source classes in order; `*` is any other source. */
  precedence: Record<string, string[]>;
}

/** How one asset is matched across sources and which source each field shows (#1178): saved, defaults, effective. */
export interface AssetIdentityResponse {
  saved: IdentitySettings;
  defaults: IdentitySettings & { weak_keys: string[]; fallback_precedence: string[]; local_fields: string[] };
  effective: IdentitySettings;
}

/** What two ages would do to the inventory as it stands (`GET /assets/retention`, #7459). */
export interface AssetRetentionPreview {
  stale: number;
  to_remove: number;
  /** Why the other assets unseen for as long stay: reason, assets. */
  kept: Record<string, number>;
  /** False: the count was stopped, `to_remove` is a lower bound. */
  complete: boolean;
}

/** The preview of two ages; not read while one of them is not a valid number, or removes before it marks stale. */
export function useAssetRetentionPreview(staleAfterDays: number | null, removeAfterDays: number | null) {
  return useQuery<AssetRetentionPreview>({
    queryKey: [...KEY, "retention", staleAfterDays, removeAfterDays],
    queryFn: () => api.get(`/inventory/assets/retention?stale_after_days=${staleAfterDays}&remove_after_days=${removeAfterDays}`),
    enabled: staleAfterDays !== null && removeAfterDays !== null,
    placeholderData: keepPreviousData,
    throwOnError: false,
    meta: { suppressGlobalErrorToast: true },
  });
}

export function useAssetIdentity() {
  return useQuery<AssetIdentityResponse>({
    queryKey: [...KEY, "identity"],
    queryFn: () => api.get("/inventory/assets/identity"),
    throwOnError: false,
    meta: { suppressGlobalErrorToast: true },
  });
}

/** What an SBOM import answers (`POST /assets/{id}/sbom`). */
export interface SbomImportResult {
  id: string;
  format: string;
  document: string;
  components: number;
  unknown_versions: number;
  bundled: number;
  replaced: boolean;
}

/** Import a CycloneDX or SPDX JSON SBOM on an asset (administrators); the asset's software reads again. */
export function useImportAssetSbom(assetId: string | undefined) {
  const queryClient = useQueryClient();
  return useMutation<SbomImportResult, Error, File>({
    mutationFn: (file) => {
      const form = new FormData();
      form.append("file", file);
      return api.postForm(`/inventory/assets/${assetId}/sbom`, form);
    },
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: KEY }),
  });
}

/** What the asset page's Add software writes (#4025): a hand-typed software picked by id, or a new one typed by vendor and product. */
export type SoftwareAttachInput = { version: string } & ({ softwareId: string } | { vendor: string; product: string });

/**
 * Attach a hand-typed software to an asset at a version (`POST /software/{id}/installations`, administrators);
 * a new software is typed first (`POST /software`). Empty version is `unknown`. The asset's software reads again.
 * `onSoftwareCreated` hears the new software's id as soon as it exists, before the attach: a retry after a failed
 * attach then attaches that id instead of creating the software again, which the server refuses with 409 (#4058).
 */
export function useAttachAssetSoftware(assetId: string | undefined, options?: { onSoftwareCreated?: (softwareId: string, names: { vendor: string; product: string }) => void }) {
  const qc = useQueryClient();
  return useMutation<{ software_id: string; version: string; added: boolean }, Error, SoftwareAttachInput>({
    mutationFn: async (input) => {
      let softwareId: string;
      if ("softwareId" in input) softwareId = input.softwareId;
      else {
        softwareId = (await api.post<{ id: string }>("/inventory/software", { vendor: input.vendor, product: input.product })).id;
        options?.onSoftwareCreated?.(softwareId, { vendor: input.vendor, product: input.product });
      }
      return api.post(`/inventory/software/${softwareId}/installations`, { asset_id: assetId, version: input.version });
    },
    // The Add dialog shows the server reason inline: no second, global toast.
    meta: { suppressGlobalErrorToast: true },
    onSettled: () => invalidateAssets(qc),
  });
}

/** Remove a hand attachment of a software from an asset, at one version (`DELETE /software/{id}/installations/{asset_id}`). */
export function useDetachAssetSoftware(assetId: string | undefined) {
  const qc = useQueryClient();
  return useMutation<void, Error, { softwareId: string; version: string }>({
    mutationFn: ({ softwareId, version }) =>
      api.delete(`/inventory/software/${softwareId}/installations/${assetId}?${new URLSearchParams({ version })}`),
    // The asset page toasts the failure itself: no second, global toast.
    meta: { suppressGlobalErrorToast: true },
    onSettled: () => invalidateAssets(qc),
  });
}

/** One source record as a merge or split names it; `id` is the asset record the row APIs write (#1543). */
export interface AssetRecordRef {
  source: string;
  external_id: string;
  id?: string;
}

/** An administrator's merge or split the store applies (`GET /assets/decisions`). */
export interface AssetDecision {
  id: string;
  kind: "merge" | "split";
  records: AssetRecordRef[];
  reason: string;
  author_user_id: string | null;
  created_at: string | null;
}

/** Merge records into one asset or keep two apart (administrators, audited); the store rebuilds. */
export function useRecordAssetDecision() {
  const queryClient = useQueryClient();
  return useMutation<AssetDecision, Error, { kind: "merge" | "split"; records: AssetRecordRef[]; reason?: string }>({
    mutationFn: (body) => api.post("/inventory/assets/decisions", body),
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: KEY }),
  });
}

// ── Row APIs of the asset records and groups (#1543): one row in, one row out, never the whole profile ──

/** An asset record as the row APIs answer it: its row, id and row version (what `If-Match` takes). */
export interface AssetRecord {
  id: string;
  asset_id: string | null;
  row_version: number;
  name: string;
  category: string;
  subcategory: string;
  criticality: string;
  environment: string;
  internet_facing: string;
  owner: string;
  group: string;
  source: string;
  external_id: string;
  criticality_derived?: DerivedCriticality | null;
  /** What a person typed on a synced row (#7355): kept at each sync beside the level its source sends. */
  set_by_person?: { criticality: string; source_criticality: string; tags: string[] } | null;
  /** The asset groups of its asset, each with the criticality it gives a member that has none (#7355). */
  groups?: CanonicalAssetDetail["groups"];
  [field: string]: unknown;
}

/** An asset group as the row APIs answer it, with the number of assets in it. */
export interface AssetGroupRecord {
  id: string;
  row_version: number;
  name: string;
  description: string;
  environment: string;
  internet_facing: string;
  owner: string;
  tags: string[];
  products: string[];
  source: string;
  external_id: string;
  member_count: number;
  /** Members its source named that the inventory does not hold (#1556): counted, never dropped. */
  unresolved_members?: number;
  /** When its source last answered its member list (null: never read, or entered by hand). */
  members_synced_at?: string | null;
}

const GROUPS_KEY = [...KEY, "groups"] as const;

/** One exposure finding on an inventory asset (`GET /assets/{id}/findings`, `GET /asset-groups/{id}/findings`, #5204). */
export interface AssetFinding {
  id: string;
  source_provider: string;
  finding_key: string;
  /** What the finding is, its asset aside (#5242): the CVE and version, the port and service, the check. */
  main_value?: string;
  /** The title without the `on <asset>` its source appends (#5245). */
  title_bare?: string;
  kind: string;
  severity: string | null;
  state: "open" | "fixed" | "ignored" | "deleted";
  /** When its source stopped reporting it (#5287); null while open, and when no fix is proven. */
  fixed_at: string | null;
  /** When it left the open state, whatever it ended in (#6858). */
  ended_at?: string | null;
  title: string | null;
  source_link: string | null;
  first_seen_at: string | null;
  last_seen_at: string | null;
  asset_id: string | null;
  asset_name: string;
  /** The rest of `exposure_findings.to_dict`, read by the finding detail dialog (#5293). */
  asset_key?: string;
  cvss?: number | null;
  epss?: number | null;
  kev?: boolean | null;
  fix_available?: boolean | null;
  installed_version?: string | null;
  fixed_version?: string | null;
  /** The affected software as its source names it (#5293). */
  software_vendor?: string | null;
  software_product?: string | null;
  /** #5293: a package's ecosystem (`npm`, `pip`) and Package URL, when its source names them. */
  software_ecosystem?: string | null;
  software_purl?: string | null;
  /** #5293: the software it hits, readable (`Google Chrome`); null: none named. */
  software?: string | null;
  cwes?: string[] | null;
  identity_keys?: string[] | null;
  trigger_path?: string | null;
}

export interface AssetFindingPage {
  items: AssetFinding[];
  total: number;
  offset: number;
  limit: number;
  /** Every finding of the asset or group by state, the state filter aside. */
  counts: Partial<Record<AssetFinding["state"], number>>;
}

/** The page, sort, search and state filter of a findings table, as the API reads them. */
export interface AssetFindingQuery {
  offset: number;
  limit: number;
  q?: string;
  sort?: string;
  order?: "asc" | "desc";
  state?: readonly string[];
  /** The finding kinds and severities the table's filters keep (#5284). */
  kind?: readonly string[];
  severity?: readonly string[];
}

/** The rows a findings export reads per request (the API's largest page). */
const FINDINGS_EXPORT_PAGE = 500;

function findingsPath(scope: "assets" | "asset-groups", id: string, query: AssetFindingQuery): string {
  const qs = pageQuery({
    offset: query.offset,
    limit: query.limit,
    q: query.q?.trim(),
    sort: query.sort,
    order: query.sort ? query.order : undefined,
    state: query.state,
    kind: query.kind,
    severity: query.severity,
  });
  return `/inventory/${scope}/${id}/findings?${qs}`;
}

/**
 * One page of the findings on an inventory asset or on every asset of an asset group (#5204), paged, sorted,
 * searched and filtered by state on the server; `counts` gives the total of each state whatever the filter.
 */
export function useAssetFindings(scope: "assets" | "asset-groups", id: string | undefined, query: AssetFindingQuery) {
  const path = id ? findingsPath(scope, id, query) : "";
  return useQuery<AssetFindingPage>({
    queryKey: [...KEY, "findings", path],
    queryFn: () => api.get(path),
    enabled: Boolean(id),
    placeholderData: keepPreviousData,
    throwOnError: false,
  });
}

/** Every finding the table's filter, search and sort keep, read page by page: the CSV export (#5204). */
export async function readEveryAssetFinding(
  scope: "assets" | "asset-groups",
  id: string,
  query: Omit<AssetFindingQuery, "offset" | "limit">,
): Promise<AssetFinding[]> {
  const rows: AssetFinding[] = [];
  for (let offset = 0; ; offset += FINDINGS_EXPORT_PAGE) {
    const page = await api.get<AssetFindingPage>(findingsPath(scope, id, { ...query, offset, limit: FINDINGS_EXPORT_PAGE }));
    rows.push(...page.items);
    if (page.items.length < FINDINGS_EXPORT_PAGE || rows.length >= page.total) return rows;
  }
}

/** One asset group with its asset count (`GET /asset-groups/{id}`, #1556). */
export function useAssetGroup(id: string | undefined) {
  return useQuery<AssetGroupRecord>({
    queryKey: [...GROUPS_KEY, "one", id],
    queryFn: () => api.get(`/inventory/asset-groups/${id}`),
    enabled: Boolean(id),
    retry: (failureCount, error) => !isAssetNotFound(error) && failureCount < 2,
    throwOnError: false,
  });
}

/**
 * Every asset group of the organization (`GET /asset-groups`). `throwOnError: false` keeps a failed read with the
 * consumer that draws its own error state (the entry dialog), instead of the section error boundary.
 */
export function useAssetGroups(options: { throwOnError?: false; filters?: Partial<Record<AssetGroupFilterKey, readonly string[]>> } = {}) {
  const { filters, ...rest } = options;
  const qs = pageQuery({ ...filters });
  return useQuery<{ items: AssetGroupRecord[] }>({
    // The unfiltered list keeps the bare key the writes update in place; a filtered one reads apart (#5261).
    queryKey: qs ? [...GROUPS_KEY, qs] : GROUPS_KEY,
    queryFn: () => api.get(`/inventory/asset-groups${qs ? `?${qs}` : ""}`),
    placeholderData: keepPreviousData,
    ...rest,
  });
}

/** The values each asset group filter offers with their group counts, given the other picks (#5261). */
export function useAssetGroupFacets(filters: Partial<Record<AssetGroupFilterKey, readonly string[]>> = {}) {
  const qs = pageQuery({ ...filters });
  return useQuery<Record<AssetGroupFilterKey, AssetFacetValue[]>>({
    queryKey: [...GROUPS_KEY, "facets", qs],
    queryFn: () => api.get(`/inventory/asset-groups/facets${qs ? `?${qs}` : ""}`),
    placeholderData: keepPreviousData,
    throwOnError: false,
  });
}

/** How many assets and groups support one primary asset, by where the link comes from (#1978 S2). */
export interface PrimaryAssetLinkCount {
  total: number;
  manual: number;
  opencrq: number;
  rule: number;
}

/** The length the API cuts a primary asset's link key at (`primary_asset_key`), in characters, not UTF-16 units. */
const PRIMARY_ASSET_KEY_CHARS = 200;

/**
 * A name as the API compares it: whitespace collapsed and case folded (Python's `casefold`), so "Straße" and "STRASSE"
 * are one name. Folded character by character: `toLowerCase` on a whole word writes a last sigma its own way.
 */
export function foldName(name: string): string {
  const words = name.split(/\s+/).filter(Boolean).join(" ");
  // The dotless i is its own letter: upper-casing it would make it an "i".
  return Array.from(words, (c) => (c === "ı" ? c : c.toLowerCase().toUpperCase().toLowerCase())).join("");
}

/** The key a primary asset's links are stored and counted under (the API's `primary_asset_key`): its folded name, cut. */
export function primaryAssetLinkKey(name: string): string {
  return Array.from(foldName(name)).slice(0, PRIMARY_ASSET_KEY_CHARS).join("");
}

/**
 * The stored links of every primary asset, counted (`GET /primary-assets/link-counts`, #1978 S2): a link an OpenCRQ
 * or rule sync wrote shows here, the profile's `asset_names` holding only the names a person typed. Under the asset
 * key, so an asset write reads it again.
 */
export function usePrimaryAssetLinkCounts() {
  return useQuery<{ items: Record<string, PrimaryAssetLinkCount> }>({
    queryKey: [...KEY, "primary-asset-link-counts"],
    queryFn: () => api.get("/inventory/primary-assets/link-counts"),
    throwOnError: false,
  });
}

/** One record that supports a primary asset, directly or through an asset group (#1980 S2). */
export interface PrimaryAssetSupporter {
  record_id: string;
  /** The canonical asset the record is in; null until the identity engine matched it. */
  asset_id: string | null;
  name: string;
  category: string;
  criticality: string;
  /** `asset`: linked directly; `asset_group`: a member of the group named in `through`. */
  through_kind: "asset" | "asset_group";
  through: string;
  source: string;
  roles: string[];
  inherited_needs: Record<string, string>;
  via: string;
}

/** One primary asset's page: its profile entry and one page of its supporting assets. */
export interface PrimaryAssetPage {
  primary_asset: {
    name: string;
    criticality?: string;
    owner?: string;
    business_service?: string;
    description?: string;
    source?: string;
  };
  supporters: {
    items: PrimaryAssetSupporter[];
    total: number;
    offset: number;
    limit: number;
    counts: { total: number; through: Record<string, number>; source: Record<string, number> };
  };
}

/**
 * One primary asset and a page of the assets that support it, searched, filtered (`through`, `source`: values with a
 * comma between them), sorted (`name` or `criticality`) and paged on the server (#1980 S2).
 */
export function usePrimaryAsset(
  name: string | undefined,
  page: { q: string; offset: number; limit: number; through: string; source: string; sort: string; direction: string },
) {
  const params = new URLSearchParams({
    q: page.q,
    offset: String(page.offset),
    limit: String(page.limit),
    through: page.through,
    source: page.source,
    sort: page.sort,
    direction: page.direction,
  });
  return useQuery<PrimaryAssetPage>({
    queryKey: [...KEY, "primary-asset", name, page.q, page.offset, page.limit, page.through, page.source, page.sort, page.direction],
    queryFn: () => api.get(`/inventory/primary-assets/${encodeURIComponent(name ?? "")}?${params.toString()}`),
    enabled: Boolean(name),
    placeholderData: (previous) => previous,
    retry: (failureCount, error) => !isAssetNotFound(error) && failureCount < 2,
    throwOnError: false,
  });
}

/** One asset record, for the update form (`GET /assets/records/{id}`). */
export function useAssetRecord(id: string | undefined) {
  return useQuery<AssetRecord>({
    queryKey: [...KEY, "record", id],
    queryFn: () => api.get(`/inventory/assets/records/${id}`),
    enabled: Boolean(id),
    // A record a sync or another admin removed since the list loaded answers 404: the update dialog draws its own
    // error state (Retry, Close), never the section error boundary, and a retry would not bring it back (UX round 1
    // on #1551, B1).
    retry: (failureCount, error) => !isAssetNotFound(error) && failureCount < 2,
    throwOnError: false,
  });
}

/** The fields a person sets on a record or a group from the Inventory. */
export type RowPatch = Record<string, string | string[] | { tags: string[]; categories: string[]; name_contains: string }>;

/** What a write of several rows answers: the rows written and the rows the API refused, with its reason. */
export interface RowsOutcome {
  written: number;
  refused: { id: string; reason: string }[];
  /** The signals held on the changed assets that will be checked again (#7355): null when they were not counted. */
  signalsToCheck?: number | null;
  /** The assets as written: their criticality is the one that applies, which a source may keep over the one picked (#7355). */
  records?: Pick<AssetRecord, "source" | "criticality">[];
}

/** The fields a person may set on a synced asset or asset group (`GET /editable-fields`, #7355): the backend's one list. */
export function useEditableFields(enabled: boolean) {
  return useQuery<Record<"assets_exposure" | "asset_groups", string[]>>({
    queryKey: ["inventory-editable-fields"],
    queryFn: () => api.get("/inventory/editable-fields"),
    enabled,
    staleTime: Infinity,
    throwOnError: false,
  });
}

/** The asset lists and pages read again after a row write (never the whole profile). */
function invalidateAssets(qc: ReturnType<typeof useQueryClient>) {
  void qc.invalidateQueries({ queryKey: KEY });
}

/** Reads the asset lists and pages again: a dialog that found its row gone refreshes the list behind it. */
export function useRefreshAssets(): () => void {
  const qc = useQueryClient();
  // The record the dialog failed to read is left out: reading it again would only fail again.
  return useCallback(() => void qc.invalidateQueries({ queryKey: KEY, predicate: (q) => q.queryKey[1] !== "record" }), [qc]);
}

/** Add one asset by hand (`POST /assets`). */
export function useCreateAssetRecord() {
  const qc = useQueryClient();
  return useMutation<AssetRecord, Error, RowPatch>({
    mutationFn: (row) => api.post("/inventory/assets", { ...row, source: "manual" }),
    onSuccess: () => invalidateAssets(qc),
  });
}

/**
 * Change records: one row is one PATCH (`PATCH /assets/records/{id}`), several rows one write
 * (`POST /assets/bulk-update`, #4129: one lock and one cluster refresh, not one per row). A refused row (a field its
 * sync sends, a stale version) is reported, the others are written. The open asset pages show the new text fields at
 * once (an owner, an environment) and read the server's answer once it lands.
 */
export function useUpdateAssetRecords() {
  const qc = useQueryClient();
  return useMutation<RowsOutcome, Error, { ids: string[]; patch: RowPatch }, { details: [readonly unknown[], CanonicalAssetDetail | undefined][] }>({
    mutationFn: async ({ ids, patch }) => {
      if (ids.length === 1) {
        const settled = await Promise.allSettled([api.patch<AssetRecord & { signals_to_check?: number | null }>(`/inventory/assets/records/${ids[0]}`, patch)]);
        const written = settled[0].status === "fulfilled" ? settled[0].value : undefined;
        return { ...outcome(ids, settled), signalsToCheck: written ? written.signals_to_check : 0, records: written ? [written] : [] };
      }
      const answer = await api.post<{ written: number; refused: { id: string; reason: string }[]; records?: AssetRecord[]; signals_to_check?: number | null }>("/inventory/assets/bulk-update", { ids, patch });
      return { written: answer.written, refused: answer.refused, signalsToCheck: answer.signals_to_check, records: answer.records };
    },
    onMutate: async ({ ids, patch }) => {
      const detailKey = [...KEY, "detail"];
      await qc.cancelQueries({ queryKey: detailKey });
      const details = qc.getQueriesData<CanonicalAssetDetail>({ queryKey: detailKey });
      const touched = new Set(ids);
      // Not the criticality: the server picks the level that applies between a person's and a source's (#7355).
      const text = Object.entries(patch).filter((entry): entry is [string, string] => typeof entry[1] === "string" && entry[0] !== "criticality");
      qc.setQueriesData<CanonicalAssetDetail>({ queryKey: detailKey }, (asset) => {
        if (!asset || !asset.records.some((r) => r.id && touched.has(r.id))) return asset;
        const fields = { ...(asset.fields ?? {}) };
        for (const [name, value] of text) fields[name] = { ...(fields[name] ?? {}), value, source: "manual" };
        return { ...asset, fields };
      });
      return { details };
    },
    onError: (_error, _vars, context) => context?.details.forEach(([key, asset]) => qc.setQueryData(key, asset)),
    onSettled: () => invalidateAssets(qc),
  });
}

/**
 * Delete records in one call (`POST /assets/bulk-delete`, at most 1,000). The assets whose every record goes leave the
 * open list pages at once; the pages read again once the server answers.
 */
export function useDeleteAssetRecords() {
  const qc = useQueryClient();
  return useMutation<{ removed: string[] }, Error, { ids: string[]; assetIds: string[] }, { pages: [readonly unknown[], Page<CanonicalAssetSummary> | undefined][] }>({
    mutationFn: ({ ids }) => api.post("/inventory/assets/bulk-delete", { ids }),
    onMutate: async ({ assetIds }) => {
      const listKey = [...KEY, "list"];
      await qc.cancelQueries({ queryKey: listKey });
      const pages = qc.getQueriesData<Page<CanonicalAssetSummary>>({ queryKey: listKey });
      const gone = new Set(assetIds);
      qc.setQueriesData<Page<CanonicalAssetSummary>>({ queryKey: listKey }, (page) =>
        page ? { ...page, items: page.items.filter((a) => !gone.has(a.id)), total: Math.max(0, page.total - page.items.filter((a) => gone.has(a.id)).length) } : page,
      );
      return { pages };
    },
    onError: (_error, _vars, context) => context?.pages.forEach(([key, page]) => qc.setQueryData(key, page)),
    onSettled: () => invalidateAssets(qc),
  });
}

/** Add an asset group (`POST /asset-groups`). */
export function useCreateAssetGroup() {
  const qc = useQueryClient();
  return useMutation<AssetGroupRecord, Error, RowPatch>({
    mutationFn: (row) => api.post("/inventory/asset-groups", { ...row, source: "manual" }),
    onSuccess: () => invalidateAssets(qc),
  });
}

/** Change asset groups, one PATCH each (`PATCH /asset-groups/{id}`). */
export function useUpdateAssetGroups() {
  const qc = useQueryClient();
  return useMutation<RowsOutcome, Error, { ids: string[]; patch: RowPatch }>({
    mutationFn: async ({ ids, patch }) => outcome(ids, await Promise.allSettled(ids.map((id) => api.patch(`/inventory/asset-groups/${id}`, patch)))),
    onSettled: () => invalidateAssets(qc),
  });
}

/** Delete asset groups, one DELETE each (`DELETE /asset-groups/{id}`); their assets stay and lose the group. */
export function useDeleteAssetGroups() {
  const qc = useQueryClient();
  return useMutation<RowsOutcome, Error, string[], { groups?: { items: AssetGroupRecord[] } }>({
    mutationFn: async (ids) => outcome(ids, await Promise.allSettled(ids.map((id) => api.delete(`/inventory/asset-groups/${id}`)))),
    onMutate: async (ids) => {
      await qc.cancelQueries({ queryKey: GROUPS_KEY });
      const groups = qc.getQueryData<{ items: AssetGroupRecord[] }>(GROUPS_KEY);
      const gone = new Set(ids);
      if (groups) qc.setQueryData(GROUPS_KEY, { items: groups.items.filter((g) => !gone.has(g.id)) });
      return { groups };
    },
    onError: (_error, _ids, context) => context?.groups && qc.setQueryData(GROUPS_KEY, context.groups),
    onSettled: () => invalidateAssets(qc),
  });
}

/** What the Software tab's Add a software writes (#5261): a software typed by hand, origin `manual`. */
export interface SoftwareCreateInput {
  vendor: string;
  product: string;
  name: string;
  type: SoftwareType;
  version: string;
  cpe: string;
}

/** The answer of Add a software: the new software, or the one already holding this vendor and product (409). */
export type SoftwareCreateOutcome = { created: true; id: string } | { created: false; id: string | null };

/**
 * Type a software by hand (`POST /software`, administrators). The same vendor and product twice is never a second
 * software: on 409 the existing one is looked up by its exact vendor and product and answered, for the form to open.
 */
export function useCreateSoftware() {
  const qc = useQueryClient();
  return useMutation<SoftwareCreateOutcome, Error, SoftwareCreateInput>({
    mutationFn: async (input) => {
      try {
        return { created: true, id: (await api.post<{ id: string }>("/inventory/software", input)).id };
      } catch (error) {
        if ((error as { status?: number })?.status !== 409) throw error;
        const page = await api.get<Page<SoftwareSummary>>(`/inventory/software?${pageQuery({ q: input.product, limit: 200 })}`);
        const same = (s: SoftwareSummary) =>
          s.product.toLowerCase() === input.product.toLowerCase() && s.vendor.toLowerCase() === input.vendor.toLowerCase();
        return { created: false, id: page.items.find(same)?.id ?? null };
      }
    },
    onSettled: () => invalidateAssets(qc),
  });
}

/** Delete hand-typed software, one DELETE each (`DELETE /software/{id}`, #1729); a synced one is refused (422) and reported. */
export function useDeleteSoftware() {
  const qc = useQueryClient();
  return useMutation<RowsOutcome, Error, string[]>({
    mutationFn: async (ids) => outcome(ids, await Promise.allSettled(ids.map((id) => api.delete(`/inventory/software/${id}`)))),
    onSettled: () => invalidateAssets(qc),
  });
}

function outcome(ids: readonly string[], settled: readonly PromiseSettledResult<unknown>[]): RowsOutcome {
  const refused = settled.flatMap((result, i) => (result.status === "rejected" ? [{ id: ids[i], reason: (result.reason as Error)?.message ?? "" }] : []));
  return { written: settled.length - refused.length, refused };
}

/** A page of the organization's software (#1495), filtered on a name and on one value per filter. */
export function useSoftwareList(query: {
  q?: string;
  offset: number;
  limit: number;
  filters?: Partial<Record<SoftwareFilterKey, readonly string[]>>;
}) {
  const qs = pageQuery({ q: query.q?.trim(), offset: query.offset, limit: query.limit, ...query.filters });
  return useQuery<Page<SoftwareSummary>>({
    queryKey: [...KEY, "software", qs],
    queryFn: () => api.get(`/inventory/software?${qs}`),
    placeholderData: keepPreviousData,
  });
}

/** The values each software filter offers with their software counts, given the search and the other picks (#5261). */
export function useSoftwareFacets(query: { q?: string; filters?: Partial<Record<SoftwareFilterKey, readonly string[]>> } = {}) {
  const qs = pageQuery({ q: query.q?.trim(), ...query.filters });
  return useQuery<Record<SoftwareFilterKey, AssetFacetValue[]>>({
    queryKey: [...KEY, "software-facets", qs],
    queryFn: () => api.get(`/inventory/software/facets${qs ? `?${qs}` : ""}`),
    placeholderData: keepPreviousData,
    throwOnError: false,
  });
}

/** One software with its versions, a page of its installations and its dependencies both ways. */
export function useSoftware(id: string | undefined, installations: { offset: number; limit: number; q?: string }) {
  const qs = pageQuery({
    installations_offset: installations.offset,
    installations_limit: installations.limit,
    installations_q: installations.q?.trim(),
  });
  return useQuery<SoftwareDetail>({
    queryKey: [...KEY, "software-detail", id, qs],
    queryFn: () => api.get(`/inventory/software/${id}?${qs}`),
    enabled: Boolean(id),
    placeholderData: keepPreviousData,
    // A software a rebuild removed answers 404: the page draws its not-found state, never the error boundary.
    retry: (failureCount, error) => !isAssetNotFound(error) && failureCount < 2,
    throwOnError: (error) => !isAssetNotFound(error),
  });
}
