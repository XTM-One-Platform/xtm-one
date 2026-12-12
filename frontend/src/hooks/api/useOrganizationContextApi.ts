// SPDX-License-Identifier: Apache-2.0

/** The organization profile (#8987): the structured context every agent and fleet run reads. */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api";
import type { FxRate, PirDetail } from "@/lib/organization-reference";
import type {
  AssetIdentitySettings,
  AttackSurfacePass,
  CaseAttentionProfile,
  PrioritizationPolicy,
  SignalSourcesSettings,
  TicketingSync,
  ValidationSampleGroup,
} from "@/lib/organization-profile";

interface PrimaryAsset {
  name: string;
  business_service: string;
  owner: string;
  criticality: "low" | "medium" | "high" | "critical";
  opencrq_asset_id: string;
  /** The assets and asset groups (by name) it runs on (#11543); absent when none is named. */
  asset_names?: string[];
  /** Where the row came from (#1134): manual, csv, api, agent:<id> or a platform. */
  source?: string;
  external_id?: string;
  sync_id?: string;
}

interface SoftwareEntry {
  product: string;
  vendor: string;
  cpe: string;
  /** The version the organization runs, optional (CTEM-11): absent on a profile saved before it. */
  version?: string;
  source?: string;
  external_id?: string;
  sync_id?: string;
}

export interface OrganizationProfile {
  name: string;
  sector: string;
  sub_sector: string;
  regions: string[];
  size: "" | "1-50" | "51-250" | "251-1000" | "1001-5000" | "5001-20000" | "20000+";
  primary_assets: PrimaryAsset[];
  software: SoftwareEntry[];
  /** What the organization ships, with its source repositories (#1432); absent when none is declared. */
  shipped_products?: { product: string; vendor: string; cpe: string; repositories: string[] }[];
  pir_ids: string[];
  /** The last known OpenCTI name of each saved PIR (#9615). */
  pir_names?: Record<string, string>;
  /** What the organization says about each PIR it follows, by PIR id (#1773); absent on an older backend. */
  pir_details?: Record<string, PirDetail>;
  /** The reference exchange rates an agent converts an amount with (#1383, settable in the form since #1773). */
  fx_rates?: FxRate[];
  risk_appetite: { annual_loss_threshold: number | null; approval_threshold: number | null };
  loaded_hourly_rate: number | null;
  currency: string;
  /** The ticketing target; `sync` is how CTEM cases sync with it (#917, absent on an older profile: the defaults). */
  ticketing: { integration: string; project: string; sync?: TicketingSync };
  /** The Exposure Posture score aimed for, 0-100 (#11547 S2e); absent or null: no target. */
  posture_target?: number | null;
  /** The CTEM prioritization rules (#11543); the Governance & Risk page reads its accepted risks. */
  prioritization_policy?: PrioritizationPolicy;
  /** The owned domains, address ranges and outside lens pass (CTEM-29, CTEM-26), edited on the Exposure tab. */
  owned_domains?: string[];
  address_ranges?: string[];
  attack_surface?: AttackSurfacePass;
  /** The points of the Cases attention score (#1176); absent on an older backend: the defaults. */
  case_attention?: CaseAttentionProfile;
  /** The OpenAEV asset group of each platform's validation sample (#3023); absent or empty: the agent samples 3 assets. */
  validation_sample_groups?: ValidationSampleGroup[];
  /** The default case owner (#4963): an account email or a platform group name, set in CTEM > Cases routing. */
  case_default_owner?: string;
  /** The Decision fallback of the Response tab (#5151): `user:<id>` or `group:<id>`; empty: the CTEM Operators. */
  case_decision_fallback?: string;
  /** Parts edited elsewhere (CTEM-28, #1216), carried whole by every profile save. */
  evidence_health?: Record<string, unknown>;
  cases_recompute?: Record<string, unknown>;
  /** The sources taken off one CTEM trigger path (#1445), edited in CTEM > Signals, Sources. */
  signal_sources?: SignalSourcesSettings;
  /** Asset matching and field precedence (#1178), edited in CTEM > Inventory, Sources. */
  asset_identity?: AssetIdentitySettings;
}

export interface OrganizationContextResponse {
  version: number | null;
  source: string | null;
  created_at: string | null;
  author_user_id: string | null;
  /** No asset or group row since #1752 slice 3b: they are read through `/assets` and `/asset-groups`. */
  profile: OrganizationProfile;
  missing_fields: string[];
  /** The provenance the version keeps, field -> {source, basis, confirmed_at?} (#1473, #1773). */
  sources?: Record<string, unknown> | null;
  /** How many asset and group rows the organization holds (#1752); the rows have their own paged APIs. */
  row_counts?: { assets_exposure?: number; asset_groups?: number } | null;
}

const KEY = ["organization-context"] as const;

export function useOrganizationContext() {
  return useQuery<OrganizationContextResponse>({
    queryKey: KEY,
    queryFn: () => api.get("/organization-context"),
  });
}

/** Whether the organization profile has never been saved: the read answered
 *  and holds no version. `false` while the read is pending or failed, so no
 *  "generic" notice flashes on load (#11324). */
export function useNoOrganizationProfile(): boolean {
  const context = useOrganizationContext();
  return context.data !== undefined && context.data.version == null;
}

/** One Jira create-screen custom field the CTEM case sync can set (#4899); `values` null for a free field. */
export interface TicketingSyncField {
  name: string;
  values: string[] | null;
}

/** What the CTEM case sync card offers for the field map and the assignee (#4899, administrators). */
export interface TicketingSyncOptions {
  provider: string | null;
  reason?: string | null;
  /** The cause the card names and acts on: not_connected, not_authorized, no_site, integration_missing, unavailable, unread. */
  reason_code?: string | null;
  /** Jira: the create-screen custom fields by id; null when the project's metadata was not read. */
  fields?: Record<string, TicketingSyncField> | null;
  /** Jira: the assignable users matching the search; null when not read. */
  users?: { account_id: string; name: string }[] | null;
  assignee_name?: string | null;
}

/**
 * Whether a previous sync-options read is of the same Jira target (integration, project, record type),
 * so its fields and users stay on screen while a new read of that target runs: a new user search or a
 * new default assignee never blanks the card (UX r4 B1 of #4918); another target never shows the
 * previous target's options. Both keys are `[...prefix, integration, project, record_type, assignee, query]`.
 */
export function sameTicketingTarget(previousKey: readonly unknown[], targetKey: readonly unknown[]): boolean {
  // The last two parts (assignee, user search) only name who is read, never which fields.
  const shared = targetKey.length - 2;
  return previousKey.length === targetKey.length && targetKey.slice(0, shared).every((part, index) => previousKey[index] === part);
}

/**
 * The Jira fields and assignable users of the target being edited (#4899): an optional side read of the
 * CTEM case sync card, so a failure is said inline by the card, never the page's error boundary.
 */
export function useTicketingSyncOptions(
  target: { integration: string; project: string; record_type: string; assignee: string },
  query: string,
  enabled: boolean,
) {
  const params = new URLSearchParams({ ...target, q: query });
  const queryKey = [...KEY, "ticketing-sync-options", target.integration, target.project, target.record_type, target.assignee, query];
  return useQuery<TicketingSyncOptions>({
    queryKey,
    queryFn: () => api.get(`/organization-context/ticketing/sync-options?${params.toString()}`),
    enabled: enabled && Boolean(target.integration && target.project),
    // A new user search or a new assignee keeps the fields and users of the same target on screen until
    // it answers (review and UX r4 B1 of #4918); another target never shows the previous target's options.
    placeholderData: (previous, previousQuery) => (previousQuery && sameTicketingTarget(previousQuery.queryKey, queryKey) ? previous : undefined),
    staleTime: 60_000,
    retry: false,
    throwOnError: false,
    meta: { suppressGlobalErrorToast: true },
  });
}

/** The integration providers the outside lens pass reads (CTEM-26): the Settings picker offers only these. */
export function useAttackSurfaceProviders() {
  return useQuery<{ providers: string[] }>({
    queryKey: [...KEY, "attack-surface-providers"],
    queryFn: () => api.get("/organization-context/attack-surface/providers"),
    staleTime: 5 * 60_000,
  });
}

/** Whether every agent's prompt starts with the organization summary (#11533):
 *  the platform default an agent or an assignment overrides with its own mode. */
export interface OrganizationContextInjection {
  enabled: boolean;
  /** The categories every inheriting agent preloads after the basic block (none by default). */
  categories?: string[];
  /** Every category of the profile model, in order (read-only). */
  available_categories?: string[];
}

export function useOrganizationContextInjection() {
  return useQuery<OrganizationContextInjection>({
    queryKey: [...KEY, "injection"],
    queryFn: () => api.get("/organization-context/injection"),
  });
}

export function useSaveOrganizationContextInjection() {
  const qc = useQueryClient();
  return useMutation<OrganizationContextInjection, Error, { enabled: boolean; categories?: string[] }>({
    mutationFn: (body) => api.put("/organization-context/injection", body),
    onSuccess: (saved) => qc.setQueryData([...KEY, "injection"], saved),
  });
}

/** The steps of the guided CTEM loop setup, in order (`organization_setup_prompt.STEPS`, #1087). */
export type SetupStepKey = "organization" | "modules" | "ecosystem" | "gates" | "preview" | "enable";

/**
 * The guided CTEM loop setup state (#9173 S3, versioned by #1087). Nothing
 * opens it by itself since #2977: the command center and the CTEM loop fleet
 * page open the guided setup.
 */
export interface OrganizationSetupPrompt {
  /** True while the current version is unanswered (kept by the API; the frontend no longer reads it). */
  propose: boolean;
  /** The instance's recorded answer to the current version, null while unanswered. */
  outcome: OrganizationSetupAnswer | null;
  answered_at: string | null;
  /** The setup version this build carries (`ctem-loop-1`). */
  version?: string;
  /** Step -> `done` or `skipped`, recorded for the current version. */
  steps?: Partial<Record<SetupStepKey, "done" | "skipped">>;
}

export type OrganizationSetupAnswer = "started" | "later" | "dismissed";

/**
 * Record one step of the guided setup as done or skipped (`PUT
 * /organization-context/setup-prompt/steps`, administrators, #1087): each step
 * saves on its own, so leaving midway loses nothing. A progress record only.
 */
export function useRecordSetupStep() {
  const qc = useQueryClient();
  return useMutation<OrganizationSetupPrompt, Error, { step: SetupStepKey; state: "done" | "skipped" }>({
    mutationFn: (body) => api.put("/organization-context/setup-prompt/steps", body),
    onSuccess: (state) => {
      qc.setQueryData([...KEY, "setup-prompt"], state);
      qc.invalidateQueries({ queryKey: ["fleets", "setup", "ctem-loop"] });
    },
  });
}

/**
 * Reset onboarding (`DELETE /organization-context/setup-prompt`, administrators,
 * XTM One mode): the recorded answer and step progress are forgotten, so the
 * guided setup starts again from its first step. Nothing opens by itself
 * (#2977) and nothing else is changed.
 */
export function useResetOrganizationSetupPrompt() {
  const qc = useQueryClient();
  return useMutation<OrganizationSetupPrompt, Error, void>({
    mutationFn: () => api.delete("/organization-context/setup-prompt"),
    onSuccess: (state) => {
      qc.setQueryData([...KEY, "setup-prompt"], state);
      qc.invalidateQueries({ queryKey: ["fleets", "setup", "ctem-loop"] });
    },
  });
}

/** A profile proposed from what OpenCTI, OpenAEV and OpenCRQ hold: nothing is saved. */
export interface OrganizationDraftResponse {
  based_on_version: number | null;
  profile: OrganizationProfile;
  /** One entry per field the draft filled, with the platform it came from. */
  filled: { field: string; source: string; detail: string }[];
  /** One line per platform that could not be read, and why. */
  unavailable: string[];
  missing_fields: string[];
}

/** "form" for a profile typed by hand, "draft" for one started from the platforms (kept for past versions), "ai_draft" for accepted AI proposals. */
export type ProfileSource = "form" | "draft" | "ai_draft";

interface SaveOrganizationContextBody {
  profile: OrganizationProfile;
  source: ProfileSource;
  /** With "ai_draft": the accepted proposals' provenance, field -> {source, basis}, kept in the version history. */
  sources?: Record<string, { source: string; basis: string }>;
}

/**
 * The whole-profile save. `quietErrors`: the caller says every refusal itself (inline on the field or its own
 * toast), so the global error toast would repeat the backend text (#2887 UX A1).
 */
export function useSaveOrganizationContext({ quietErrors = false }: { quietErrors?: boolean } = {}) {
  const qc = useQueryClient();
  return useMutation<OrganizationContextResponse, Error, SaveOrganizationContextBody>({
    mutationFn: (body) => api.put("/organization-context", body),
    ...(quietErrors ? { meta: { suppressGlobalErrorToast: true } } : {}),
    onSuccess: (saved) => {
      qc.setQueryData(KEY, saved);
      // The Inventory Assets tab and the asset page read the canonical assets (useOrganizationAssetsApi):
      // a saved profile adds, updates or deletes rows there, and a stale list maps row positions
      // onto the fresh profile (#1375 review).
      void qc.invalidateQueries({ queryKey: ["organization-assets"] });
    },
  });
}

interface PatchOrganizationContextBody {
  /** Top-level profile fields to set; every other field is kept as stored. Never the asset rows (#1738). */
  fields: Partial<Omit<OrganizationProfile, "assets_exposure" | "asset_groups">>;
  based_on_version?: number | null;
}

/**
 * Save some top-level fields of the profile (#1738): a settings card sends its own fields alone,
 * so a synced asset row a sync moved since the last version never blocks the save. The card's
 * own error toast is the only one shown.
 */
export function usePatchOrganizationContext() {
  const qc = useQueryClient();
  return useMutation<OrganizationContextResponse, Error, PatchOrganizationContextBody>({
    mutationFn: (body) => api.patch("/organization-context", body),
    meta: { suppressGlobalErrorToast: true },
    onSuccess: (saved) => {
      qc.setQueryData(KEY, saved);
      // A patched software list or matching rule changes what the Inventory tabs read (#1752).
      void qc.invalidateQueries({ queryKey: ["organization-assets"] });
    },
  });
}

/** One per-field proposal of "Draft with AI" (#9484): nothing is saved until it is accepted. */
export interface AiDraftProposal {
  /** A contract path, such as "software" or "risk_appetite.approval_threshold". */
  field: string;
  value: unknown;
  /** "description", "document:<name>", "website:<url>", "opencti", "openaev" or "opencrq". */
  source: string;
  confidence: "high" | "medium" | "low";
  basis: string;
  /** An inferred amount: shown "Check this", never accepted in bulk. */
  check: boolean;
  current: unknown;
  /** The current version already holds a value: never pre-accepted. */
  conflict: boolean;
}

export interface AiDraftResponse {
  based_on_version: number | null;
  proposals: AiDraftProposal[];
  /** Fields the profile misses that nothing given supports, named, never guessed. */
  not_supported: string[];
  suggested_pirs: string[];
  unavailable: string[];
  notes: string[];
  usage: Record<string, number>;
}

export interface AiDraftInput {
  description: string;
  documents: File[];
  website: string;
  usePlatforms: boolean;
}

/** One metered model call on the administrator's click; 429 is the quota refusal, answered before any read. */
export function useAiDraftOrganizationContext() {
  return useMutation<AiDraftResponse, Error, AiDraftInput>({
    mutationFn: ({ description, documents, website, usePlatforms }) => {
      const form = new FormData();
      form.append("description", description);
      form.append("website", website);
      form.append("use_platforms", String(usePlatforms));
      for (const file of documents) form.append("documents", file, file.name);
      return api.postForm("/organization-context/ai-draft", form);
    },
    // The dialog says every failure inline; the global toast would repeat the backend text.
    meta: { suppressGlobalErrorToast: true },
  });
}

/**
 * The connected OpenCTI's PIRs, read in view and edit mode alike (#9615); `unavailable` says
 * why the list is empty (the page then shows the saved names), `opencti_url` links each PIR.
 */
export interface OrganizationPirsResponse {
  pirs: { id: string; name: string }[];
  unavailable: "not_connected" | "unreadable" | null;
  opencti_url?: string;
}

export function useOrganizationPirs(enabled: boolean) {
  return useQuery<OrganizationPirsResponse>({
    queryKey: [...KEY, "pirs"],
    queryFn: () => api.get("/organization-context/pirs"),
    enabled,
    staleTime: 5 * 60_000,
  });
}

/** One PIR of the Intelligence policy (#2435): what OpenCTI says of it, and the organization's policy on it. */
export interface IntelligencePolicyPir {
  /** The stored row's id, the PATCH target. */
  id: string;
  /** The OpenCTI PIR id. */
  pir_id: string;
  integration_id: string | null;
  name: string;
  description: string;
  pir_type: string;
  criteria_summary: string;
  question: string;
  owner: string;
  review_cadence: string;
  primary_assets: string[];
  min_score: number;
  enabled: boolean;
  last_seen_at: string | null;
  /** Set when OpenCTI no longer lists the PIR: the row stays, shown as gone. */
  gone_at: string | null;
}

/** One OpenCTI a refresh could not read, and why (its rows are kept as they were). */
interface IntelligencePolicyReadError {
  integration_id: string;
  integration: string;
  reason: string;
}

export interface IntelligencePolicyResponse {
  pirs: IntelligencePolicyPir[];
  total: number;
  /** Set by a refresh only. */
  errors?: IntelligencePolicyReadError[];
}

export type IntelligencePolicyPatch = Partial<
  Pick<IntelligencePolicyPir, "question" | "owner" | "review_cadence" | "primary_assets" | "min_score" | "enabled">
>;

const INTELLIGENCE_POLICY_KEY = [...KEY, "intelligence-policy"] as const;

/** The stored OpenCTI PIRs (#2435), filled by the hourly refresh: no sync to configure. Read by every user. */
export function useIntelligencePolicy() {
  return useQuery<IntelligencePolicyResponse>({
    queryKey: INTELLIGENCE_POLICY_KEY,
    queryFn: () => api.get("/organization-context/intelligence-policy?limit=200"),
    staleTime: 60_000,
  });
}

/** Write the policy of one PIR (administrators); the profile is read again, its pir_ids derive from the enabled PIRs. */
export function usePatchIntelligencePolicyPir() {
  const qc = useQueryClient();
  return useMutation<IntelligencePolicyPir, Error, { id: string; patch: IntelligencePolicyPatch }>({
    mutationFn: ({ id, patch }) => api.patch(`/organization-context/intelligence-policy/${id}`, patch),
    meta: { suppressGlobalErrorToast: true },
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: KEY });
    },
  });
}

/** Read the PIRs of every connected OpenCTI now (administrators); the background refresh does it hourly. */
export function useRefreshIntelligencePolicy() {
  const qc = useQueryClient();
  return useMutation<IntelligencePolicyResponse, Error, void>({
    mutationFn: () => api.post("/organization-context/intelligence-policy/refresh", {}),
    meta: { suppressGlobalErrorToast: true },
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: KEY });
    },
  });
}

/** One field change of a stored proposal (#9484 S-a2; CTEM-30 "propose scope"): nothing changes until an administrator accepts it. */
export interface OrganizationContextFieldProposal {
  /** A contract path, such as "prioritization_policy.scope_min_criticality". */
  field: string;
  value: unknown;
  basis: string;
  current: unknown;
  conflict: boolean;
}

interface OrganizationContextProposal {
  id: string;
  kind: "fields" | "new_tracked";
  proposals: OrganizationContextFieldProposal[];
  status: "pending" | "accepted" | "rejected";
  created_at: string;
}

/** The pending proposals, newest first (administrators, like the page that lists them). */
export function useOrganizationContextProposals() {
  return useQuery<OrganizationContextProposal[]>({
    queryKey: [...KEY, "proposals"],
    queryFn: () => api.get("/organization-context/proposals?status=pending"),
  });
}

/** Accepts the named fields of a proposal (a new profile version) or rejects it with none. */
export function useDecideOrganizationContextProposal() {
  const qc = useQueryClient();
  return useMutation<{ status: "accepted" | "rejected"; version: number | null }, Error, { id: string; accept: string[] }>({
    mutationFn: ({ id, accept }) => api.post(`/organization-context/proposals/${encodeURIComponent(id)}/decide`, { accept }),
    // The profile and the list both move: an accepted field is a new version.
    onSuccess: () => qc.invalidateQueries({ queryKey: KEY }),
    // The card says the failure inline.
    meta: { suppressGlobalErrorToast: true },
  });
}

export function useDraftOrganizationContext() {
  return useMutation<OrganizationDraftResponse, Error, void>({
    mutationFn: () => api.post("/organization-context/draft", {}),
    // The section shows its own catalogued toast; the global one would repeat the backend text.
    meta: { suppressGlobalErrorToast: true },
  });
}

/** A profile section the platform import fills (#11780); one run imports one section. */
export type ImportSectionKey = "assets" | "asset_groups" | "software" | "primary_assets" | "pirs";
/** The Filigran platforms, then the endpoint sources read through a Microsoft integration (#1251). */
export type ImportSourceKey =
  | "openaev"
  | "opencti"
  | "opencrq"
  | "intune"
  | "defender"
  | "tanium"
  | "crowdstrike"
  | "servicenow"
  | "github"
  | "gitlab"
  | "wiz"
  | "aws"
  | "azure"
  | "gcp"
  | "runzero"
  | "tenable"
  | "qualys"
  | "rapid7"
  | "kubernetes"
  | "entra"
  | "okta"
  | "sentinelone"
  | "prisma_cloud"
  | "snyk";

export interface ImportSourcesResponse {
  sections: {
    section: ImportSectionKey;
    /** The profile field the section writes. */
    field: string;
    /** reason_code: `not_connected` or `no_token` when the dialog words the reason itself (#1251); empty: `reason` as given. */
    sources: { source: ImportSourceKey; available: boolean; reason: string; reason_code?: string; filters: string[] }[];
  }[];
}

/** Which platform can feed each section for this administrator, and why not; read when the dialog opens. */
export function useOrganizationImportSources(enabled: boolean) {
  return useQuery<ImportSourcesResponse>({
    queryKey: [...KEY, "import-sources"],
    queryFn: () => api.get("/organization-context/import/sources"),
    enabled,
  });
}

export interface ImportRequestBody {
  section: ImportSectionKey;
  source: ImportSourceKey;
  filters: Record<string, string | string[]>;
  /** The asset type of the batch, for a source without a type taxonomy (OpenCTI Systems). */
  batch_type: string;
  based_on_version?: number | null;
  /** Remove the rows this source wrote before that it no longer returns (default: kept). */
  remove_gone?: boolean;
}

/** One value a source offers for an import filter, read live (#11886). */
export interface ImportFilterOption {
  value: string;
  label: string;
  description: string;
  /** The category of a subcategory. */
  parent: string;
}

export interface ImportFilterOptionsResponse {
  options: Record<string, ImportFilterOption[]>;
  /** filter key -> why the source offers none (an older OpenCTI, a list that could not be read). */
  unavailable: Record<string, string>;
}

/** The values each filter of a section offers in a source, so the dialog picks instead of typing. */
export function useOrganizationImportOptions(section: ImportSectionKey | null, source: ImportSourceKey | null, enabled: boolean) {
  return useQuery<ImportFilterOptionsResponse>({
    queryKey: [...KEY, "import-options", section, source],
    queryFn: () => api.get(`/organization-context/import/options?section=${section}&source=${source}`),
    enabled: enabled && section !== null && source !== null,
    // An optional side read: a failure is said inline by the filters, never the page's error boundary.
    throwOnError: false,
    retry: 1,
    meta: { suppressGlobalErrorToast: true },
  });
}

/** What an import does: the source's own count, then new, updated, unchanged and skipped rows. */
interface ImportPlan {
  section: ImportSectionKey;
  source: ImportSourceKey;
  source_total: number | null;
  read: number;
  counts: { new: number; updated: number; unchanged: number; skipped: number; gone: number };
  new: string[];
  updated: string[];
  skipped: string[];
  /** Rows a previous import from this source wrote that it no longer returns. */
  gone: string[];
  remove_gone: boolean;
  /** Rows that took the batch type because the source gave them no category. */
  batch_typed: number;
  sample: Record<string, unknown>[];
  truncated: boolean;
  error: string | null;
  /** The cause of `error` worded for the administrator (the permission to grant), or null when it is not shown. */
  error_reason?: string | null;
}

export interface ImportPreviewResponse {
  based_on_version: number | null;
  plan: ImportPlan;
  applied: boolean;
  version: number | null;
}

/** The import (no preview step, #3923): the source is read whole and the next profile version saved. */
export function useApplyOrganizationImport() {
  const qc = useQueryClient();
  return useMutation<ImportPreviewResponse, Error, ImportRequestBody>({
    mutationFn: (body) => api.post("/organization-context/import/apply", body),
    onSuccess: (result) => {
      if (result.applied) qc.invalidateQueries({ queryKey: KEY });
    },
    meta: { suppressGlobalErrorToast: true },
  });
}

/** What a running import read so far (#5216): its phase, the pages and rows of that phase, the rows of every phase. */
export interface ImportJobProgress {
  phase: string;
  pages: number;
  rows: number;
  total_rows: number;
}

/** A platform import run in the background (#5216): one per section and source at a time. */
export interface OrganizationImportJob {
  id: string;
  section: ImportSectionKey;
  source: ImportSourceKey;
  state: "queued" | "running" | "done" | "failed";
  keep_in_sync: boolean;
  queued_at: string | null;
  started_at: string | null;
  ended_at: string | null;
  progress: ImportJobProgress | null;
  result: {
    new?: number;
    updated?: number;
    unchanged?: number;
    skipped?: number;
    removed?: number;
    read?: number;
    applied?: boolean;
    duration_seconds?: number;
    warning?: string;
  } | null;
  /** The detail of a failed run (the platform's own words, English), shown in the tooltip only. */
  error: string | null;
  /** Why a failed run failed (#5221 B4), worded in each language; null unless failed. */
  error_code?: "timeout" | "interrupted" | "unreachable" | "refused" | "unexpected" | null;
  started_by_email: string | null;
  /** False when a run of the same section and source was already in progress: the answer is that run. */
  started?: boolean;
}

export const isImportJobActive = (job: Pick<OrganizationImportJob, "state">): boolean => job.state === "queued" || job.state === "running";

const IMPORT_JOBS = [...KEY, "import-jobs"] as const;

/** #5216: how often the jobs are read again while one runs. */
export const IMPORT_FOLLOW_MS = 3000;

/** Start the import in the background (#5216): answers at once with the job, the dialog closes. */
export function useStartOrganizationImport() {
  const qc = useQueryClient();
  return useMutation<OrganizationImportJob, Error, ImportRequestBody & { keep_in_sync?: boolean }>({
    mutationFn: (body) => api.post("/organization-context/import/jobs", body),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: IMPORT_JOBS });
    },
    meta: { suppressGlobalErrorToast: true },
  });
}

/** Run the last import of a section from a platform again, with its filters and choices (#5216 Retry). */
export function useRetryOrganizationImport() {
  const qc = useQueryClient();
  return useMutation<OrganizationImportJob, Error, Pick<OrganizationImportJob, "section" | "source">>({
    mutationFn: ({ section, source }) => api.post(`/organization-context/import/jobs/${section}/${source}/retry`, {}),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: IMPORT_JOBS });
    },
    meta: { suppressGlobalErrorToast: true },
  });
}

/**
 * The platform imports of the last day (#5216), read again every IMPORT_FOLLOW_MS while one runs. When a run ends,
 * everything it may have written is read again (the profile, the inventory, the sources), so the page follows it
 * without a reload.
 */
export function useOrganizationImportJobs(enabled = true) {
  const qc = useQueryClient();
  return useQuery<OrganizationImportJob[]>({
    queryKey: IMPORT_JOBS,
    queryFn: async () => {
      const before = qc.getQueryData<OrganizationImportJob[]>(IMPORT_JOBS) ?? [];
      const jobs = await api.get<OrganizationImportJob[]>("/organization-context/import/jobs");
      const ended = jobs.some((job) => !isImportJobActive(job) && before.some((was) => was.id === job.id && isImportJobActive(was)));
      if (ended) void qc.invalidateQueries({ queryKey: KEY, predicate: (query) => query.queryKey[1] !== "import-jobs" });
      return jobs;
    },
    enabled,
    refetchInterval: (query) => (Array.isArray(query.state.data) && query.state.data.some(isImportJobActive) ? IMPORT_FOLLOW_MS : false),
    throwOnError: false,
    meta: { suppressGlobalErrorToast: true },
  });
}

/** The OpenAEV asset group import, run now (#3051): no filter, nothing removed. Cards that only patch their own fields call this, never the import body. */
export function useRefreshOpenAevAssetGroups() {
  const apply = useApplyOrganizationImport();
  return {
    isPending: apply.isPending,
    refresh: (options?: Parameters<typeof apply.mutate>[1]) =>
      apply.mutate({ section: "asset_groups", source: "openaev", filters: {}, batch_type: "" }, options),
  };
}

export type SyncFrequency = "hourly" | "daily" | "weekly";

export type SyncDirection = "inbound" | "outbound";

/** Per section and platform, the directions a sync may take and why outbound is not offered (#1134 S3). */
export interface SyncDirectionSupport {
  section: ImportSectionKey;
  source: ImportSourceKey;
  directions: SyncDirection[];
  /** Why outbound is not offered; empty when it is. */
  reason: string;
}

/** An import saved with a schedule (#11913); section "all" is the Sync all schedule that runs every other one. */
export interface OrganizationSync {
  id: string;
  section: ImportSectionKey | "all";
  source: ImportSourceKey | "";
  filters: Record<string, string | string[]>;
  batch_type: string;
  remove_gone: boolean;
  /** The source ids this sync never imports (#1134); omitted in a body: the stored list is kept. */
  excluded_external_ids?: string[];
  /**
   * inbound: the platform is the master; outbound: the XTM One list is (#1134 S3).
   * Omitted in a body: the stored direction is kept, so an edit never resets an outbound sync.
   */
  direction?: SyncDirection;
  /** Outbound: how many platform rows this sync created and keeps in step. */
  outbound_count?: number;
  frequency: SyncFrequency;
  hour: number;
  minute: number;
  /** 0 Monday ... 6 Sunday (weekly). */
  weekday: number;
  timezone: string;
  enabled: boolean;
  /** Why the sync stopped by itself (a missing or revoked token); empty while it runs. */
  paused_reason: string;
  owner_email: string | null;
  /** "Runs as" (#2650): the user the sync acts as in its module; null when nobody is chosen. */
  run_as_user_id?: string | null;
  run_as_name?: string | null;
  next_run_at: string | null;
  last_run_at: string | null;
  last_result: {
    added?: number;
    updated?: number;
    removed?: number;
    version?: number | null;
    error?: string | null;
    /** #2781: the sync landed but a post-step (the held-signal recheck) failed. */
    warning?: string | null;
    /** #4206: a signal recheck stopped on its per-run cap; the next run takes the rest. */
    recheck_truncated?: boolean;
    /** #4206: how many signals that recheck left for the next run, when they could be counted. */
    recheck_remaining?: number;
  } | null;
  /** #5131: when the run in progress started (ISO), "" when its start is unknown, null when none runs. */
  running_since?: string | null;
  /** #5131: the sync waits for the scheduler (Run now, Run all syncs, or behind another writer of the assets). */
  queued?: boolean;
}

/** #5131: a sync whose run is in progress or waits for the scheduler: its row is followed until the run ends. */
export const isSyncBusy = (sync: Pick<OrganizationSync, "running_since" | "queued">): boolean => sync.running_since != null || Boolean(sync.queued);

/** #5131: how often a list with a running or queued sync is read again. */
export const SYNC_FOLLOW_MS = 5000;

/** #2781, #4206: the last run landed with something to say (a failed post-step, signals left for the next run). */
export const hasRunWarning = (result: OrganizationSync["last_result"] | undefined): boolean => Boolean(result?.warning || result?.recheck_truncated);

export type OrganizationSyncBody = Pick<
  OrganizationSync,
  "section" | "source" | "filters" | "batch_type" | "remove_gone" | "excluded_external_ids" | "direction" | "frequency" | "hour" | "minute" | "weekday" | "timezone" | "enabled" | "run_as_user_id"
>;

const SYNCS = [...KEY, "syncs"] as const;

/** Where a list of syncs is shown (#1134 S2): the business profile, the inventory, or every sync (""). */
export type OrganizationSyncScope = "profile" | "inventory" | "";

/**
 * `enabled` false where the caller may not read them (#5131: administrators, and in XTM One every person with a CTEM
 * right, read them). While a sync runs or is queued the list is read again every SYNC_FOLLOW_MS, so its row follows the
 * run to its end without a reload.
 */
export function useOrganizationSyncs(scope: OrganizationSyncScope = "", enabled = true) {
  return useQuery<OrganizationSync[]>({
    queryKey: [...SYNCS, scope],
    queryFn: () => api.get(scope ? `/organization-context/syncs?scope=${scope}` : "/organization-context/syncs"),
    enabled,
    refetchInterval: (query) => (Array.isArray(query.state.data) && query.state.data.some(isSyncBusy) ? SYNC_FOLLOW_MS : false),
    // The list says its own failure with a retry; it never takes the page down.
    throwOnError: false,
    meta: { suppressGlobalErrorToast: true },
  });
}

/** The direction support matrix the sync dialog offers (#1134 S3); read only while the dialog is open. */
export function useOrganizationSyncDirections(enabled: boolean) {
  return useQuery<SyncDirectionSupport[]>({
    queryKey: [...SYNCS, "directions"],
    queryFn: () => api.get("/organization-context/syncs/directions"),
    enabled,
    staleTime: Infinity,
    throwOnError: false,
    meta: { suppressGlobalErrorToast: true },
  });
}

export function useCreateOrganizationSync() {
  const qc = useQueryClient();
  return useMutation<OrganizationSync, Error, OrganizationSyncBody>({
    mutationFn: (body) => api.post("/organization-context/syncs", body),
    onSuccess: () => qc.invalidateQueries({ queryKey: SYNCS }),
    meta: { suppressGlobalErrorToast: true },
  });
}

export function useUpdateOrganizationSync() {
  const qc = useQueryClient();
  return useMutation<OrganizationSync, Error, { id: string; body: OrganizationSyncBody }>({
    mutationFn: ({ id, body }) => api.put(`/organization-context/syncs/${id}`, body),
    onSuccess: () => qc.invalidateQueries({ queryKey: SYNCS }),
    meta: { suppressGlobalErrorToast: true },
  });
}

/**
 * What happens to the rows a deleted sync wrote (#1276): ``leave`` keeps them owned by the
 * source, ``release`` hands them to people (editable by hand), ``purge`` removes them.
 */
export type SyncRowsMode = "leave" | "release" | "purge";

/** Delete a sync; ``rows`` says what its rows become (the API default, ``leave``, when omitted). */
export function useDeleteOrganizationSync() {
  const qc = useQueryClient();
  return useMutation<void, Error, string | { id: string; rows: SyncRowsMode }>({
    mutationFn: (target) =>
      typeof target === "string" ? api.delete(`/organization-context/syncs/${target}`) : api.delete(`/organization-context/syncs/${target.id}?rows=${target.rows}`),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: SYNCS });
      qc.invalidateQueries({ queryKey: KEY });
    },
    meta: { suppressGlobalErrorToast: true },
  });
}

/** One source of rows of the profile (#1276): a platform, an agent or partner, a CSV import, the API or a person. */
export interface OrganizationSource {
  key: string;
  kind: "platform" | "agent" | "csv" | "api" | "manual";
  display_name: string;
  /** Profile field -> rows of this source. */
  rows: Record<string, number>;
  total: number;
  /** The agent that last wrote this source's rows, when a saved version names it. */
  written_by_agent: string;
  sync_ids: string[];
}

export function useOrganizationSources(scope: OrganizationSyncScope = "") {
  return useQuery<OrganizationSource[]>({
    queryKey: [...KEY, "sources", scope],
    queryFn: () => api.get(scope ? `/organization-context/sources?scope=${scope}` : "/organization-context/sources"),
    throwOnError: false,
    meta: { suppressGlobalErrorToast: true },
  });
}

/** What a purge or a release would touch, per profile field, and the rows of other sources kept (#1276). */
export interface RowsPlan {
  source: string;
  mode: string;
  count: number;
  counts: Record<string, number>;
  rows: Record<string, string[]>;
  kept_elsewhere: Record<string, string[]>;
  version?: number | null;
}

/** The dry run of the delete dialog: a sync's rows (target.sync) or a source's rows (target.source). */
export function useOrganizationRowsPreview(target: { sync?: string; source?: string } | null, mode: "release" | "purge") {
  const path = target?.sync
    ? `/organization-context/syncs/${target.sync}/rows-preview?mode=${mode}`
    : target?.source
      ? `/organization-context/sources/${encodeURIComponent(target.source)}/rows-preview?mode=${mode}`
      : "";
  return useQuery<RowsPlan>({
    queryKey: [...KEY, "rows-preview", path],
    queryFn: () => api.get(path),
    enabled: path !== "",
    throwOnError: false,
    meta: { suppressGlobalErrorToast: true },
  });
}

/** Purge or release every row a source without a sync wrote (an agent, a partner, a CSV import). */
export function useApplyOrganizationSourceRows() {
  const qc = useQueryClient();
  return useMutation<RowsPlan, Error, { source: string; mode: "release" | "purge" }>({
    mutationFn: ({ source, mode }) => api.post(`/organization-context/sources/${encodeURIComponent(source)}/rows`, { mode }),
    onSuccess: () => qc.invalidateQueries({ queryKey: KEY }),
    meta: { suppressGlobalErrorToast: true },
  });
}

/** One entry of a sync's history: a run that changed the profile or failed, or a save. */
export interface SyncHistoryEntry {
  at: string;
  action: string;
  by: string | null;
  summary: string;
  trigger: string;
  added: number | null;
  updated: number | null;
  removed: number | null;
  version: number | null;
  error: string | null;
}

export function useOrganizationSyncHistory(id: string | null) {
  return useQuery<SyncHistoryEntry[]>({
    queryKey: [...SYNCS, "history", id],
    queryFn: () => api.get(`/organization-context/syncs/${id}/history`),
    enabled: id !== null,
    throwOnError: false,
    meta: { suppressGlobalErrorToast: true },
  });
}

/**
 * Run now (#5131): the sync is queued for the scheduler, which runs it; the answer is the row, queued or running. The
 * list then follows the row until the run ends; a run that changed the profile saves a version, read again with it.
 */
export function useRunOrganizationSync() {
  const qc = useQueryClient();
  return useMutation<OrganizationSync, Error, string>({
    mutationFn: (id) => api.post(`/organization-context/syncs/${id}/run`, {}),
    onSuccess: () => qc.invalidateQueries({ queryKey: KEY }),
    meta: { suppressGlobalErrorToast: true },
  });
}

/** What Run all syncs did (#5131): the syncs queued (or already running), and those whose queueing was refused. */
export interface RunAllSyncsResult {
  queued: number;
  refused: number;
}

/**
 * Run all syncs (#1548; #5131): every given sync is queued through the per-sync Run now endpoint; the scheduler runs
 * them one after the other, so two runs never write the assets at once and none fails on the other. The list is read
 * again once and follows the rows until their runs end. No "Sync all" row is created.
 */
export function useRunOrganizationSyncs() {
  const qc = useQueryClient();
  return useMutation<RunAllSyncsResult, Error, string[]>({
    mutationFn: async (ids) => {
      let queued = 0;
      let refused = 0;
      for (const id of ids) {
        try {
          await api.post(`/organization-context/syncs/${id}/run`, {});
          queued += 1;
        } catch {
          refused += 1;
        }
      }
      await qc.invalidateQueries({ queryKey: KEY });
      return { queued, refused };
    },
    meta: { suppressGlobalErrorToast: true },
  });
}

/** A knowledge base the profile links as enterprise knowledge (#11543), readable or not for the caller. */
export interface EnterpriseKnowledgeLink {
  knowledge_base_id: string;
  label: string;
  kind: string;
  readable: boolean;
}

export function useEnterpriseKnowledge(enabled: boolean) {
  return useQuery<EnterpriseKnowledgeLink[]>({
    queryKey: [...KEY, "enterprise-knowledge"],
    queryFn: () => api.get("/organization-context/enterprise-knowledge"),
    enabled,
  });
}

/** The preview (apply false) or the save (apply true) of an assets CSV (#11543). */
export interface AssetsImportResponse {
  applied: boolean;
  assets: { name: string; type: string; environment: string; internet_facing: string; owner: string; group: string }[];
  links: Record<string, string[]>;
  errors: { line: number; name: string; message: string }[];
  unknown_primary_assets: string[];
  replaced: string[];
  version: number | null;
}

export function useImportOrganizationAssets() {
  const qc = useQueryClient();
  return useMutation<AssetsImportResponse, Error, { file: File; apply: boolean }>({
    mutationFn: ({ file, apply }) => {
      const form = new FormData();
      form.append("file", file, file.name);
      form.append("apply", String(apply));
      return api.postForm("/organization-context/assets/import", form);
    },
    onSuccess: (result) => {
      if (result.applied) qc.invalidateQueries({ queryKey: KEY });
    },
    // The dialog says every failure inline.
    meta: { suppressGlobalErrorToast: true },
  });
}

/** A saved version of the profile, as the history lists it (#1473, #1558). */
export interface OrganizationContextVersionSummary {
  version: number;
  source: string;
  created_at: string;
  author_user_id: string | null;
  missing_fields: string[];
  /** The primary assets the version holds; absent from an older backend. */
  primary_assets?: number;
}

/** The saved versions, newest first (administrators); read only while the restore dialog is open. */
export function useOrganizationContextVersions(enabled: boolean) {
  return useQuery<OrganizationContextVersionSummary[]>({
    queryKey: [...KEY, "versions"],
    queryFn: () => api.get("/organization-context/versions?limit=100"),
    enabled,
  });
}

/** One saved version whole, for the preview of what a restore brings back. */
export function useOrganizationContextVersion(version: number | null) {
  return useQuery<OrganizationContextResponse>({
    queryKey: [...KEY, "versions", version],
    queryFn: () => api.get(`/organization-context/versions/${version}`),
    enabled: version !== null,
  });
}

/**
 * Restores *fields* of a past version as a new version (#1473): the other fields stay as they are,
 * and a version saved since *based_on_version* answers 409, nothing written.
 */
export function useRestoreOrganizationContextVersion() {
  const qc = useQueryClient();
  return useMutation<OrganizationContextResponse, Error, { version: number; fields: string[]; based_on_version: number | null }>({
    mutationFn: ({ version, ...body }) => api.post(`/organization-context/versions/${version}/restore`, body),
    // The dialog shows the refusal inline (a 409 offers a reload of the versions): no global toast.
    meta: { suppressGlobalErrorToast: true },
    onSuccess: (saved) => {
      qc.setQueryData(KEY, saved);
      qc.invalidateQueries({ queryKey: KEY });
    },
  });
}
