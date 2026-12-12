// SPDX-License-Identifier: Apache-2.0

/**
 * The organization profile form (#8987): the stored profile as editable values
 * and back. Regions and PIRs are picked (lists of codes and ids); the numbers
 * are text until saved so an empty field stays empty, never 0.
 * The server validates again (ISO codes, bounds) and names the bad field.
 */

import type { Provenance } from "./organization-provenance";
import type { FxRate, PirDetail } from "./organization-reference";

export interface ProfileLike {
  name: string;
  sector: string;
  sub_sector: string;
  regions: string[];
  size: string;
  primary_assets: ({
    name: string;
    business_service: string;
    owner: string;
    criticality: string;
    opencrq_asset_id: string;
    /** The assets and asset groups (by name) the primary asset runs on (#11543, groups apart since #11781). */
    asset_names?: string[];
  } & Provenance)[];
  /** `version`: the version the organization runs, optional (CTEM-11, #894): cases then name the version to reach. */
  software: ({ product: string; vendor: string; cpe: string; version?: string } & Provenance)[];
  /**
   * What the organization ships, apart from what it runs (#1432): a vulnerability on one of these products (by CPE,
   * then product and vendor) resolves to its source repositories (`owner/name`). Absent on a profile that declares none.
   */
  shipped_products?: ShippedProductRow[];
  pir_ids: string[];
  /** The last known OpenCTI name of each saved PIR (#9615): the page never labels a PIR with its id. */
  pir_names?: Record<string, string>;
  /** What the organization says about each PIR it follows (#1773), edited on its own card. */
  pir_details?: Record<string, PirDetail>;
  /** The reference exchange rates (#1383), edited on their own card since #1773. */
  fx_rates?: FxRate[];
  risk_appetite: { annual_loss_threshold: number | null; approval_threshold: number | null };
  loaded_hourly_rate: number | null;
  currency: string;
  /**
   * The ticketing target; `sync` is how CTEM cases sync with it (#917), kept whole through the form. Since #5153
   * also the named targets, their ordered routing rules and the default target, edited on their own card.
   */
  ticketing: TicketingProfile;
  /** Assets with their exposure (#11543); kept whole through the form. */
  assets_exposure?: AssetRow[];
  /** Groups the assets join through their `group` (#11781); kept whole through the form. */
  asset_groups?: AssetGroupRow[];
  /** The rules the CTEM prioritization funnel applies (#11543); kept whole through the form. */
  prioritization_policy?: PrioritizationPolicy;
  /** Knowledge bases of the organization's procedures (#11543); kept whole through the form. */
  enterprise_knowledge?: KnowledgeLink[];
  /** The posture score aimed for (#11547 S2e), set on the Governance & Risk page; kept whole through the form. */
  posture_target?: number | null;
  /** The domains the organization owns (CTEM-29 scope gate, CTEM-26 outside lens); kept whole through the form. */
  owned_domains?: string[];
  /** The public address ranges the organization owns, as CIDR blocks (CTEM-26); kept whole through the form. */
  address_ranges?: string[];
  /** The opt-in attack surface pass of the outside lens (CTEM-26); kept whole through the form. */
  attack_surface?: AttackSurfacePass;
  /** The points of the Cases attention score (#1176), set from CTEM > Cases; kept whole through the form. */
  case_attention?: CaseAttentionProfile;
  /** Parts edited outside this form (CTEM-28, #1216); kept whole through the form so a save never resets them. */
  evidence_health?: Record<string, unknown>;
  cases_recompute?: Record<string, unknown>;
  /** The sources taken off one CTEM trigger path (#1445), set from CTEM > Signals, Sources; kept whole through the form. */
  signal_sources?: SignalSourcesSettings;
  /** How one asset is matched across sources and which source a field shows (#1178), set in CTEM > Inventory; kept whole through the form. */
  asset_identity?: AssetIdentitySettings;
  /** The OpenAEV asset group each platform's validation sample runs on (#3023), set in CTEM > Inventory, Sources; kept whole. */
  validation_sample_groups?: ValidationSampleGroup[];
  /** The default case owner (#4963), set in CTEM > Cases routing; kept whole through the form. */
  case_default_owner?: string;
}

/** The platforms a validation sample group is named for (#3023), as OpenAEV writes them. */
export const VALIDATION_SAMPLE_PLATFORMS = ["Windows", "Linux", "MacOS", "Generic"] as const;

/** One platform's validation sample (#3023): an OpenAEV asset group, its name kept for when OpenAEV cannot be read. */
export interface ValidationSampleGroup {
  platform: (typeof VALIDATION_SAMPLE_PLATFORMS)[number];
  asset_group_id: string;
  name?: string;
}

/**
 * Per CTEM trigger path, the sources (`provider:kind[:name]`) an administrator took off it (#1445), the sources
 * off by default switched on for it (`included`, #2436) and the OpenCTI PIRs its playbook listens to (`pirs`,
 * #2436: a path absent takes its default, an empty list provisions no playbook).
 */
export interface SignalSourcesSettings {
  excluded?: Record<string, string[]>;
  included?: Record<string, string[]>;
  pirs?: Record<string, string[]>;
  /** Per source key, the integration ids taken off that source (#2736); `oauth_default` is the provider's OAuth default app. */
  excluded_integrations?: Record<string, string[]>;
}

/** The saved asset identity settings; empty lists and maps keep the engine's defaults. */
export interface AssetIdentitySettings {
  key_order: string[];
  precedence: Record<string, string[]>;
}

/** The Cases attention points as the profile stores them (backend `CaseAttentionWeights`). */
export interface CaseAttentionProfile {
  priority_critical: number;
  priority_high: number;
  priority_medium: number;
  priority_low: number;
  kev: number;
  primary_asset: number;
  overdue: number;
  due_soon: number;
  due_soon_days: number;
  no_owner: number;
  age_per_day: number;
  age_max: number;
}

/** The outside lens settings (CTEM-26, `dev-docs/ctem-attack-surface.md` s.1), the backend's defaults below. */
export interface AttackSurfacePass {
  enabled: boolean;
  /** The id of the attack-surface provider integration the pass reads first. */
  integration: string;
  /** More provider integrations read in the same pass (backend: up to 10), their observations merged per host. */
  integrations?: string[];
  cadence_hours: number;
  stale_after_days: number;
}

export const DEFAULT_ATTACK_SURFACE: AttackSurfacePass = {
  enabled: false,
  integration: "",
  integrations: [],
  cadence_hours: 24,
  stale_after_days: 14,
};
/** The most provider integrations one pass reads: `integration` plus the backend's 10 `integrations`. */
export const MAX_ATTACK_SURFACE_INTEGRATIONS = 11;

/** Every integration the pass reads, in order: `integration` first, then `integrations`, without blanks or repeats. */
export function passIntegrationIds(pass: Pick<AttackSurfacePass, "integration" | "integrations">): string[] {
  const ids: string[] = [];
  for (const id of [pass.integration, ...(pass.integrations ?? [])]) {
    const value = (id ?? "").trim();
    if (value && !ids.includes(value)) ids.push(value);
  }
  return ids;
}

/** The pass reading `ids`: the first in `integration`, the rest in `integrations` (the backend's shape). */
export function withIntegrationIds(pass: AttackSurfacePass, ids: string[]): AttackSurfacePass {
  const [first = "", ...rest] = passIntegrationIds({ integration: "", integrations: ids });
  return { ...pass, integration: first, integrations: rest };
}
/** The bounds the backend's `AttackSurfacePass` enforces. */
export const ATTACK_SURFACE_BOUNDS = { cadence_hours: { min: 1, max: 24 * 30 }, stale_after_days: { min: 1, max: 365 } } as const;

/**
 * The evidence health pass (CTEM-28, backend `EvidenceHealthPass`). `enabled` unset (null) means
 * no administrator chose: the pass runs on the declared integration, else on the single connected
 * OpenCRQ integration (#1344).
 */
export interface EvidenceHealthPass {
  enabled: boolean | null;
  /** The id of the OpenCRQ integration the pass reads; empty: the single connected one. */
  integration: string;
  /** The user the pass reads OpenCRQ as (#2739); null: the integration's owner. */
  run_as_user_id: string | null;
  max_age_days: number;
  cadence_hours: number;
}

export const DEFAULT_EVIDENCE_HEALTH: EvidenceHealthPass = {
  enabled: null,
  integration: "",
  run_as_user_id: null,
  max_age_days: 30,
  cadence_hours: 24,
};

/**
 * Who the pass reads OpenCRQ as (#2739): the picked user, else the owner of the integration it reads; `owner`
 * says the second, so the card and the drawer can write "(integration owner)". Null id: no integration to read.
 */
export function evidenceHealthRunAs(
  pass: Pick<EvidenceHealthPass, "run_as_user_id">,
  integration: { user_id: string | null } | undefined,
): { userId: string | null; owner: boolean } {
  const picked = (pass.run_as_user_id ?? "").trim();
  if (picked) return { userId: picked, owner: false };
  return { userId: integration?.user_id ?? null, owner: true };
}

/** The run-as a save writes: null when the pick is the integration's owner and none was stored, so nothing changes. */
export function evidenceHealthSavedRunAs(picked: string, stored: string | null, ownerId: string | null): string | null {
  const value = picked.trim();
  if (!value) return null;
  return !stored && value === ownerId ? null : value;
}
/** The bounds the backend's `EvidenceHealthPass` enforces. */
export const EVIDENCE_HEALTH_BOUNDS = { max_age_days: { min: 1, max: 3650 }, cadence_hours: { min: 1, max: 24 * 30 } } as const;

/**
 * Whether the pass runs, as the backend's `resolve_pass` decides it from the connected OpenCRQ
 * integration ids: off when turned off with one declared, on a declared one when connected, else
 * on the single connected one; `integration` is the one it reads.
 */
export function evidenceHealthRuns(pass: EvidenceHealthPass, connected: readonly string[]): { runs: boolean; integration: string } {
  const ids = [...new Set(connected.filter(Boolean))].sort();
  const declared = (pass.integration ?? "").trim();
  if (!ids.length || (pass.enabled === false && declared)) return { runs: false, integration: "" };
  if (declared) return ids.includes(declared) ? { runs: true, integration: declared } : { runs: false, integration: "" };
  return ids.length === 1 ? { runs: true, integration: ids[0] } : { runs: false, integration: "" };
}

/**
 * Which integration the pass reads, as the card names it: the declared one, else the single connected one;
 * with none declared, `several` when more than one is connected (the pass waits for a pick) and `none` when none is.
 */
export function evidenceHealthIntegrationChoice(
  pass: EvidenceHealthPass,
  connected: readonly string[],
): "declared" | "single" | "several" | "none" {
  if ((pass.integration ?? "").trim()) return "declared";
  const count = new Set(connected.filter(Boolean)).size;
  return count === 1 ? "single" : count > 1 ? "several" : "none";
}

/**
 * The integration a save of the pass writes: the one picked, else empty (the single connected one). Turned off on
 * that default with exactly one connected, it names that one: `enabled: false` with none declared is the legacy
 * stored default, which `resolve_pass` reads as on, so the off would not hold (UX round 1 on #1356, B4).
 */
export function evidenceHealthSavedIntegration(picked: string, enabled: boolean, connected: readonly string[]): string {
  if (picked) return picked;
  const ids = [...new Set(connected.filter(Boolean))];
  return !enabled && ids.length === 1 ? ids[0] : "";
}

/** A domain as the backend stores it (`OrganizationProfile._domains`): lower case, `@` and trailing dots dropped; null when empty or over 253. */
export function normalizeDomain(raw: string): string | null {
  const text = raw.trim().toLowerCase().replace(/^@+/, "").replace(/\.+$/, "");
  return text && text.length <= 253 ? text : null;
}

function ipv4Bits(text: string): number[] | null {
  const parts = text.split(".");
  if (parts.length !== 4) return null;
  const out: number[] = [];
  for (const part of parts) {
    if (!/^\d{1,3}$/.test(part) || (part.length > 1 && part.startsWith("0"))) return null;
    const n = Number(part);
    if (n > 255) return null;
    for (let bit = 7; bit >= 0; bit -= 1) out.push((n >> bit) & 1);
  }
  return out;
}

function ipv6Bits(text: string): number[] | null {
  let body = text;
  let tail: number[] = [];
  const lastColon = body.lastIndexOf(":");
  if (body.includes(".")) {
    const v4 = ipv4Bits(body.slice(lastColon + 1));
    if (!v4 || lastColon < 0) return null;
    tail = v4;
    // "::1.2.3.4" keeps its "::"; "::ffff:1.2.3.4" keeps "::ffff".
    body = body.slice(0, lastColon);
    if (body.endsWith(":")) body += ":";
  }
  const groupsWanted = 8 - tail.length / 16;
  const halves = body.split("::");
  if (halves.length > 2) return null;
  const side = (s: string) => (s === "" ? [] : s.split(":"));
  const head = side(halves[0]);
  const rest = halves.length === 2 ? side(halves[1]) : [];
  let groups: string[];
  if (halves.length === 2) {
    const missing = groupsWanted - head.length - rest.length;
    if (missing < 1) return null;
    groups = [...head, ...Array<string>(missing).fill("0"), ...rest];
  } else {
    groups = head;
  }
  if (groups.length !== groupsWanted) return null;
  const out: number[] = [];
  for (const group of groups) {
    if (!/^[0-9a-f]{1,4}$/i.test(group)) return null;
    const n = parseInt(group, 16);
    for (let bit = 15; bit >= 0; bit -= 1) out.push((n >> bit) & 1);
  }
  return [...out, ...tail];
}

function bitsToNumber(bits: number[]): number {
  return bits.reduce((acc, bit) => acc * 2 + bit, 0);
}

function ipv6Text(bits: number[]): string {
  const groups = Array.from({ length: 8 }, (_, i) => bitsToNumber(bits.slice(i * 16, i * 16 + 16)).toString(16));
  // The longest run of two or more zero groups becomes "::", the first one on a tie (Python's ipaddress).
  let best = -1;
  let bestLen = 0;
  for (let i = 0; i < 8; i += 1) {
    let j = i;
    while (j < 8 && groups[j] === "0") j += 1;
    if (j - i > bestLen) {
      best = i;
      bestLen = j - i;
    }
    i = Math.max(i, j - 1);
  }
  if (bestLen < 2) return groups.join(":");
  return `${groups.slice(0, best).join(":")}::${groups.slice(best + bestLen).join(":")}`;
}

/** The prefix length a dotted mask stands for (a netmask or a host mask, as Python reads them); null otherwise. */
function dottedMaskPrefix(text: string): number | null {
  const bits = ipv4Bits(text);
  if (!bits) return null;
  const ones = bits.indexOf(0) === -1 ? 32 : bits.indexOf(0);
  if (bits.slice(ones).every((bit) => bit === 0)) return ones;
  const zeros = bits.indexOf(1) === -1 ? 32 : bits.indexOf(1);
  if (bits.slice(zeros).every((bit) => bit === 1)) return zeros;
  return null;
}

/**
 * An address range as the backend stores it (`normalize_address_ranges`, Python's
 * `ip_network(text, strict=False)`): the network form, a bare address its /32 or /128.
 * Null when the backend would refuse it.
 */
export function normalizeAddressRange(raw: string): string | null {
  const text = raw.trim();
  if (!text) return null;
  const [address, prefixText, extra] = text.split("/");
  if (extra !== undefined) return null;
  const v4 = ipv4Bits(address);
  const bits = v4 ?? (address.includes(":") ? ipv6Bits(address) : null);
  if (!bits) return null;
  const width = bits.length;
  let prefix = width;
  if (prefixText !== undefined) {
    if (/^\d{1,3}$/.test(prefixText)) prefix = Number(prefixText);
    else if (v4) prefix = dottedMaskPrefix(prefixText) ?? -1;
    else return null;
    if (prefix < 0 || prefix > width) return null;
  }
  const network = bits.map((bit, i) => (i < prefix ? bit : 0));
  const host = v4
    ? Array.from({ length: 4 }, (_, i) => bitsToNumber(network.slice(i * 8, i * 8 + 8))).join(".")
    : ipv6Text(network);
  return `${host}/${prefix}`;
}

/** A whole number in the bounds, or null. */
export function boundedInteger(text: string, bounds: { min: number; max: number }): number | null {
  if (!/^\d+$/.test(text.trim())) return null;
  const n = Number(text.trim());
  return n >= bounds.min && n <= bounds.max ? n : null;
}

/** The domains as the backend stores them, each once. */
export function cleanDomains(values: readonly string[]): string[] {
  return [...new Set(values.map(normalizeDomain).filter((d): d is string => d !== null))];
}

/** The address ranges in their network form, each once; the refused ones are kept out (Save is blocked on them). */
export function cleanRanges(values: readonly string[]): string[] {
  return [...new Set(values.map(normalizeAddressRange).filter((r): r is string => r !== null))];
}

/** The entries of *ranges* the backend would refuse, as typed. */
export function invalidAddressRanges(ranges: readonly string[]): string[] {
  return ranges.filter((range) => range.trim() && normalizeAddressRange(range) === null);
}

/** An asset, typed on OpenAEV's taxonomy (#11781, lib/asset-taxonomy). */
export interface AssetRow {
  name: string;
  category: string;
  /** A subcategory of `category`; "" when none is chosen. */
  subcategory: string;
  criticality: string;
  environment: string;
  internet_facing: "yes" | "no" | "unknown";
  owner: string;
  group: string;
  products: string[];
  tags: string[];
  source: string;
  external_id: string;
  /** When the source last observed the asset, ISO 8601 UTC; absent or "" when it does not say (#1134 S4). */
  last_seen?: string;
  /** The source's activity status (OpenAEV: active, inactive, agentless, stale); absent or "" when unknown. */
  status?: "" | "active" | "inactive" | "agentless" | "stale";
}

/** A group of assets (OpenAEV's asset group, #11781). */
export interface AssetGroupRow {
  name: string;
  description: string;
  environment: string;
  internet_facing: "yes" | "no" | "unknown";
  owner: string;
  products: string[];
  tags: string[];
  source: string;
  external_id: string;
  /** The criticality a member of unknown criticality takes (#1773); absent on an older backend: unknown. */
  criticality?: AssetGroupCriticality;
  /** Assets that join the group by rule, besides those naming it (#1773); absent: none. */
  membership_rule?: GroupMembershipRule;
}

const ASSET_GROUP_CRITICALITIES = ["unknown", "low", "medium", "high", "very_high"] as const;
type AssetGroupCriticality = (typeof ASSET_GROUP_CRITICALITIES)[number];

/** An asset joins the group when it carries one of the tags, is of one of the categories, or its name holds the text. */
export interface GroupMembershipRule {
  tags: string[];
  categories: string[];
  name_contains: string;
}

export interface PrioritizationPolicy {
  cvss_min: number | null;
  epss_min: number | null;
  kev_always_in: boolean;
  /** #2631: a set minimum with no score read anywhere: "hold" (backend default) keeps the signal on the watchlist, "pass" lets it through. */
  missing_score?: "hold" | "pass";
  internet_exposure_required: boolean;
  min_primary_asset_criticality: string;
  exclusions: { kind: string; value: string; reason: string }[];
  accepted_risks: { subject: string; scope: string; owner: string; expires_on: string; reason: string }[];
  /** CTEM-08: the live PIR score (0 to 100) a flagged vulnerability must reach before a fleet run starts. Backend default 70. */
  pir_min_score_vulnerability?: number;
  /** CTEM-08: the same for threat activity (intrusion set, campaign, malware...). Backend default 75. */
  pir_min_score_threat?: number;
  /** #2798: the relevance score (0 to 100) from which a threat is relevant; below it the case closes at scoping. Backend default 50. */
  relevance_min_score_threat?: number;
  /** #4125: the severity a code flaw or a new vulnerability needs to open a case (source word, else its CVSS band); "" is no floor. Backend default "high". */
  vulnerability_severity_min?: "" | "low" | "medium" | "high" | "critical";
  /** #4125: a flaw in a development or test dependency goes to the watchlist ("watchlist", backend default) or is weighed as any other ("case"). */
  dev_dependency?: "watchlist" | "case";
}

/** A case ticket status, as the backend stores it on `case.tickets` (ctem_case_loop.TICKET_STATUSES). */
export type CaseTicketStatus = "open" | "in_progress" | "done" | "cancelled";

/** How CTEM cases sync with the ticketing target (#917, backend TicketingSync, dev-docs/ctem-ticketing.md). */
export interface TicketingSync {
  record_type: string;
  labels: string[];
  priority_map: Record<string, string>;
  status_map: Record<string, string>;
  /** Jira only (#4935): the resolution name of a closed ticket to a case ticket status, read after status_map. */
  resolution_map: Record<string, string>;
  done_starts_retest: boolean;
  /** #4935: off reopens nothing and writes a case note per failed re-test. */
  on_reopen: "reopen" | "linked" | "off";
  due_date_from_sla: boolean;
  /** #4483 (Jira only): a project custom field id to its value per case severity, e.g. customfield_10049 to {P1: "0 - Urgent impact"}. */
  field_map: Record<string, Record<string, string>>;
  /** #4483 (Jira only): the accountId every new ticket is assigned to; "" leaves new tickets unassigned. */
  assignee: string;
  /** #4904: a device last seen more than this many days ago is left off an agent's ticket; null: no limit. */
  max_asset_age_days: number | null;
  /** #4904: a device whose primary user the inventory reads disabled is left off an agent's ticket. */
  require_enabled_owner: boolean;
  /** #4904: a device the inventory reads unmanaged or personal is left off an agent's ticket. */
  require_managed: boolean;
  /** #4904: an agent's ticket needs at least one remediation step. */
  require_steps: boolean;
}

/**
 * One named ticketing target (#5153, backend NamedTicketingTarget): an integration and where it files (a Jira
 * project, a ServiceNow assignment group in `project`, a GitHub repository fixed or the finding's), its own sync
 * settings, and the platform group (team) whose cases it takes first.
 */
export interface NamedTicketingTarget {
  id: string;
  name: string;
  integration: string;
  project: string;
  repository_mode: "fixed" | "finding";
  repository: string;
  owner_group: string;
  sync?: Partial<TicketingSync>;
}

/** One ordered routing rule (#5153, backend TicketingRule): every set condition holds, the first rule wins. */
export interface TicketingRule {
  target: string;
  asset_group: string;
  asset_type: string;
  finding_source: string;
}

/** The ticketing of the profile: the legacy single target and, since #5153, named targets and rules. */
export interface TicketingProfile {
  integration: string;
  project: string;
  sync?: TicketingSync;
  targets?: NamedTicketingTarget[];
  rules?: TicketingRule[];
  default_target?: string;
}

/** The id of the legacy single target when routing reads it (backend organization_context.LEGACY_TARGET_ID). */
export const LEGACY_TARGET_ID = "default";

/** A target id as the backend accepts it: lower-case letters, digits and hyphens, from its name. */
export function targetIdOf(name: string, taken: readonly string[]): string {
  const base =
    name
      .toLowerCase()
      .normalize("NFKD")
      .replace(/[^a-z0-9]+/g, "-")
      .replace(/^-+|-+$/g, "")
      .slice(0, 40) || "target";
  let id = base;
  for (let n = 2; taken.includes(id); n += 1) id = `${base}-${n}`;
  return id;
}

/** The program defaults (doc 34 section 5), the backend's TicketingSync defaults. */
export const DEFAULT_TICKETING_SYNC: TicketingSync = {
  record_type: "",
  labels: [],
  priority_map: {},
  status_map: {},
  resolution_map: {},
  done_starts_retest: true,
  on_reopen: "reopen",
  due_date_from_sla: true,
  field_map: {},
  assignee: "",
  max_asset_age_days: null,
  require_enabled_owner: false,
  require_managed: false,
  require_steps: false,
};

/** #4904: the bounds of max_asset_age_days (backend TicketingSync). */
export const ASSET_AGE_DAYS_MIN = 1;
export const ASSET_AGE_DAYS_MAX = 3650;

/** #4904: a typed asset age as saved: a whole number within the bounds, else null (no limit). */
export function assetAgeDaysOf(raw: string): number | null {
  const value = Number.parseInt(raw.trim(), 10);
  if (!Number.isFinite(value) || value < ASSET_AGE_DAYS_MIN) return null;
  return Math.min(value, ASSET_AGE_DAYS_MAX);
}

/** The case severities a priority is mapped for. */
export const CASE_SEVERITIES = ["P1", "P2", "P3"] as const;
/** The case ticket statuses a system status can be mapped to. */
export const CASE_TICKET_STATUSES = ["open", "in_progress", "done", "cancelled"] as const satisfies readonly CaseTicketStatus[];

/**
 * The ServiceNow tables the CTEM case sync writes to (backend ctem_ticketing.target_problem); any other
 * table is refused with a 422 on save, so the form offers these alone.
 */
export const SERVICENOW_RECORD_TYPES = ["incident", "change_request", "problem"] as const;
export type ServiceNowRecordType = (typeof SERVICENOW_RECORD_TYPES)[number];

/**
 * Whether the case sync reads a ticket resolution for this provider (#4935): Jira alone
 * (JiraAdapter reads resolution_map). Gated on the provider's own key, never by
 * excluding the others, so GitHub, GitLab and no integration show no resolution rows.
 */
export function mapsTicketResolutions(provider: string): boolean {
  return provider === "jira";
}

/** Whether a record type can be saved for this provider: free for Jira, one of the three tables for ServiceNow. */
export function isSupportedRecordType(provider: string, recordType: string): boolean {
  const value = recordType.trim();
  return provider !== "servicenow" || value === "" || (SERVICENOW_RECORD_TYPES as readonly string[]).includes(value);
}

/** The defaults the backend applies when a field is empty, per provider (ctem_ticketing.DEFAULT_*). */
export function ticketingDefaults(provider: string): { record_type: string; priority: Record<string, string> } {
  if (provider === "servicenow") return { record_type: "incident", priority: { P1: "1", P2: "2", P3: "3" } };
  return { record_type: "Task", priority: { P1: "Highest", P2: "High", P3: "Medium" } };
}

/** A stored sync (any field possibly missing on an older profile) with every field filled from the defaults. */
export function ticketingSyncOf(sync: (Partial<TicketingSync> & { create_on?: unknown }) | undefined): TicketingSync {
  // #5149: "Ticket for a case" is gone; a profile saved before it still carries create_on, never sent back.
  const kept = { ...(sync ?? {}) };
  delete kept.create_on;
  return {
    ...DEFAULT_TICKETING_SYNC,
    ...kept,
    labels: [...(sync?.labels ?? [])],
    priority_map: { ...(sync?.priority_map ?? {}) },
    status_map: { ...(sync?.status_map ?? {}) },
    resolution_map: { ...(sync?.resolution_map ?? {}) },
    field_map: Object.fromEntries(Object.entries(sync?.field_map ?? {}).map(([field, values]) => [field, { ...values }])),
    assignee: sync?.assignee ?? "",
    max_asset_age_days: sync?.max_asset_age_days ?? null,
  };
}

/** A name-to-status map as saved: trimmed names, a row whose name stays empty dropped. */
function cleanStatusMap(map: Record<string, string>): Record<string, string> {
  const cleaned: Record<string, string> = {};
  for (const [name, status] of Object.entries(map)) if (name.trim() && status) cleaned[name.trim()] = status;
  return cleaned;
}

/** The sync as saved: trimmed, blank priorities and status rows dropped, labels deduplicated. */
function cleanTicketingSync(sync: TicketingSync): TicketingSync {
  const priority_map: Record<string, string> = {};
  for (const [severity, value] of Object.entries(sync.priority_map)) if (value.trim()) priority_map[severity] = value.trim();
  // A field whose every severity is blank is dropped, as the backend does (#4899).
  const field_map: Record<string, Record<string, string>> = {};
  for (const [field, values] of Object.entries(sync.field_map)) {
    const kept = Object.fromEntries(Object.entries(values).filter(([, value]) => value.trim()).map(([severity, value]) => [severity, value.trim()]));
    if (field.trim() && Object.keys(kept).length > 0) field_map[field.trim()] = kept;
  }
  return {
    ...sync,
    record_type: sync.record_type.trim(),
    labels: splitList(sync.labels.join(",")),
    priority_map,
    status_map: cleanStatusMap(sync.status_map),
    resolution_map: cleanStatusMap(sync.resolution_map),
    field_map,
    assignee: sync.assignee.trim(),
  };
}

export interface KnowledgeLink {
  knowledge_base_id: string;
  label: string;
  kind: string;
}

/** A product the organization ships (#1432); no sync writes these rows, so its provenance fields stay unset. */
interface ShippedProductRow extends Provenance {
  product: string;
  vendor: string;
  cpe: string;
  repositories: string[];
}

export interface ProfileForm extends Omit<ProfileLike, "risk_appetite" | "loaded_hourly_rate" | "shipped_products"> {
  /** Always a list in the form (edited as the other lists); a profile without one saves without the key. */
  shipped_products: ShippedProductRow[];
  annual_loss_threshold: string;
  approval_threshold: string;
  loaded_hourly_rate: string;
}

/**
 * The criticality levels in words, shared by the primary assets and the tracked
 * organizations. Criticality-specific keys: the bare "Medium" key is
 * translated in its time sense elsewhere (fr "Moyen terme"). @i18n-keys
 */
export const CRITICALITY_LABELS = {
  low: "Low (criticality)",
  medium: "Medium (criticality)",
  high: "High (criticality)",
  critical: "Critical (criticality)",
} as const;

/** The contract fields by path, with the words a person reads when one is missing. @i18n-keys */
export const FIELD_LABELS = {
  name: "Organization name",
  sector: "Sector",
  regions: "Regions of operation",
  size: "Organization size",
  primary_assets: "Primary assets and business services",
  software: "Software",
  pir_ids: "Priority intelligence requirements (PIRs)",
  "risk_appetite.annual_loss_threshold": "Risk tolerance per scenario",
  "risk_appetite.approval_threshold": "Escalation threshold",
  loaded_hourly_rate: "Loaded hourly rate",
  // Its own key: the shared "Currency" key is a number format in charts (fr "Monétaire").
  currency: "Currency of the amounts",
  ticketing: "Ticketing target",
} as const;

/**
 * The field contract of the form (#9173 S1c, UX B3): per field, the helper line
 * always visible under it and the bubble beside its label (what it is, the
 * unit, an example, who reads it, what happens when it is empty). The
 * readers named here are the seeded agents that read the field through
 * get_organization_context. @i18n-keys
 */
export const FIELD_HELP = {
  name: {
    helper: "The name agents use in briefs and reports.",
    info: "Your organization's legal or usual name. Read by every fleet in its reports. Empty: reports say \"your organization\".",
  },
  size: {
    helper: "Employees, as a band.",
    info: "Number of employees. Used to scale effort and loss estimates. Empty: agents name it as missing and do not scale.",
  },
  sector: {
    helper: "Your main industry, as threat reports name it.",
    info: "Example: Finance, Energy, Healthcare. Threat response and vulnerability triage rank a threat higher when it targets this sector. Empty: no sector relevance in rankings.",
  },
  sub_sector: {
    helper: "Optional: narrows the sector.",
    info: "Example: Retail banking. Refines the sector match in threat ranking. Empty: the sector alone is used.",
  },
  regions: {
    helper: "The countries where you operate.",
    info: "Pick each country. Threat response and AI security rank a threat higher when it targets these countries. Empty: no geographic relevance in rankings.",
  },
  pir_ids: {
    helper: "The OpenCTI priority intelligence requirements agents follow.",
    info: "Picked from the PIRs of your connected OpenCTI. Threat response scores a threat higher when it matches one. Empty: no PIR relevance in rankings.",
  },
  annual_loss_threshold: {
    helper: "Expected yearly loss per scenario that you accept without action.",
    info: "Unit: your currency per year. Example: 250,000. The risk quantifier compares each scenario's expected annual loss with it and ranks the ones above first. Empty: scenarios are priced but not compared.",
  },
  approval_threshold: {
    helper: "Expected yearly loss above which a fix needs approval.",
    info: "Unit: your currency per year. Example: 1,000,000. Above it, the risk quantifier flags the scenario for approval and the remediation coordinator escalates the fix. Empty: nothing is flagged for approval.",
  },
  loaded_hourly_rate: {
    helper: "The full cost of one hour of an analyst's time.",
    info: "Unit: your currency per hour, salary plus overheads. Example: 85. Turns the hours agents save into money in the ROI figures. Empty: ROI is shown in hours only.",
  },
  currency: {
    helper: "The currency of every amount on this page.",
    info: "ISO 4217 code. Used by the risk quantifier and the ROI figures. Empty: amounts have no currency and agents name it as missing.",
  },
  ticketing_integration: {
    helper: "Where the remediation coordinator opens tickets.",
    info: "One of your connected ticketing integrations. Empty: fixes are drafted as tickets but nowhere to file them.",
  },
  ticketing_project: {
    helper: "The project or queue tickets go to.",
    info: "Picked from the integration when it lists projects, typed otherwise. Example: SEC. Empty: the remediation coordinator asks where to file.",
  },
} as const;

/** The platform a drafted field came from (the draft's `source`), as the product is named. */
export const PLATFORM_NAMES: Record<string, string> = { opencti: "OpenCTI", openaev: "OpenAEV", opencrq: "OpenCRQ" };

/**
 * Every source an import or a sync reads, as the product is named: the platforms, then the
 * endpoint sources read through their own Microsoft integrations (#1251). Kept apart from PLATFORM_NAMES,
 * which lists the Filigran platforms only (dashboards, packs and drafts read it).
 */
export const IMPORT_SOURCE_NAMES: Record<string, string> = {
  ...PLATFORM_NAMES,
  intune: "Microsoft Intune",
  defender: "Microsoft Defender for Endpoint",
  tanium: "Tanium",
  crowdstrike: "CrowdStrike Falcon",
  servicenow: "ServiceNow",
  github: "GitHub",
  gitlab: "GitLab",
  wiz: "Wiz",
  aws: "AWS",
  azure: "Microsoft Azure",
  runzero: "runZero",
  gcp: "Google Cloud",
  tenable: "Tenable",
  qualys: "Qualys",
  rapid7: "Rapid7 InsightVM",
  kubernetes: "Kubernetes",
  entra: "Microsoft Entra ID",
  okta: "Okta",
  prisma_cloud: "Prisma Cloud",
  sentinelone: "SentinelOne",
  snyk: "Snyk",
};

/**
 * The integration provider an import source is read through (its logo and the integration the backend
 * reads with): Intune through an `intune` integration, Defender for Endpoint through a `defender` one,
 * never the `microsoft` (Outlook, Teams) integration, whose token carries no device permission.
 */
export const IMPORT_SOURCE_PROVIDER: Record<string, string> = {
  intune: "intune",
  defender: "defender",
  tanium: "tanium",
  crowdstrike: "crowdstrike",
  servicenow: "servicenow",
  github: "github",
  gitlab: "gitlab",
  wiz: "wiz",
  aws: "aws_security",
  azure: "azure_cloud",
  runzero: "runzero",
  gcp: "gcp_cloud",
  tenable: "tenable",
  qualys: "qualys",
  rapid7: "rapid7",
  kubernetes: "kubernetes",
  entra: "entra",
  okta: "okta",
  prisma_cloud: "prisma_cloud",
  sentinelone: "sentinelone",
  snyk: "snyk",
};

/**
 * The kinds of import source and their group titles, in the order the sync dialog groups them
 * (#3942). @i18n-keys
 */
export const IMPORT_SOURCE_CATEGORY_LABELS = {
  filigran: "Filigran platforms",
  endpoint: "Endpoint, EDR and MDM",
  cloud: "Cloud and CNAPP",
  vulnerability: "Vulnerability scanners",
  identity: "Identity",
  cmdb: "CMDB and IT asset management",
  code: "Code",
  network: "Network and SASE",
  other: "Other",
} as const;
export type ImportSourceCategory = keyof typeof IMPORT_SOURCE_CATEGORY_LABELS;
export const IMPORT_SOURCE_CATEGORY_ORDER = Object.keys(IMPORT_SOURCE_CATEGORY_LABELS) as ImportSourceCategory[];

/**
 * The words a search of the sync dialog also matches per category ("edr", "cmdb"), untranslated:
 * an administrator types the industry's acronym in every language. Not catalogue keys.
 */
const IMPORT_SOURCE_CATEGORY_TERMS: Record<ImportSourceCategory, string> = {
  filigran: "filigran xtm platform",
  endpoint: "endpoint edr xdr mdm device",
  cloud: "cloud cnapp cspm cwpp kubernetes",
  vulnerability: "vulnerability scanner vm",
  identity: "identity iam idp sso",
  cmdb: "cmdb itam itsm asset",
  code: "code repository scm sbom",
  network: "network sase ztna firewall",
  other: "",
};

/**
 * The kind of every import source (#3942): a new source declares its category here once, next to its
 * name; `organization-import-sources.test.ts` fails a source of IMPORT_SOURCE_NAMES without one.
 */
export const IMPORT_SOURCE_CATEGORY: Record<string, ImportSourceCategory> = {
  opencti: "filigran",
  openaev: "filigran",
  opencrq: "filigran",
  intune: "endpoint",
  defender: "endpoint",
  tanium: "endpoint",
  crowdstrike: "endpoint",
  servicenow: "cmdb",
  github: "code",
  gitlab: "code",
  wiz: "cloud",
  aws: "cloud",
  azure: "cloud",
  runzero: "cmdb",
  gcp: "cloud",
  tenable: "vulnerability",
  qualys: "vulnerability",
  rapid7: "vulnerability",
  kubernetes: "cloud",
  entra: "identity",
  okta: "identity",
  prisma_cloud: "cloud",
  sentinelone: "endpoint",
  snyk: "code",
};

/** The category of a source, "other" for one that declares none. */
export function importSourceCategory(source: string): ImportSourceCategory {
  return IMPORT_SOURCE_CATEGORY[source] ?? "other";
}

/**
 * Whether a source matches the search of the sync dialog (#3942): every word of the query is found in
 * its name, its key, its category's translated label or the category's search terms, case-insensitively.
 */
export function importSourceMatches(source: string, query: string, categoryLabel: string): boolean {
  const words = query.toLowerCase().split(/\s+/).filter(Boolean);
  if (words.length === 0) return true;
  const category = importSourceCategory(source);
  const haystack = [IMPORT_SOURCE_NAMES[source] ?? source, source, categoryLabel, IMPORT_SOURCE_CATEGORY_TERMS[category]].join(" ").toLowerCase();
  return words.every((word) => haystack.includes(word));
}

/** The import sources a connected integration provider opens (an Intune integration opens Intune, a Defender one Defender). */
export function importSourcesOfProvider(provider: string): string[] {
  if (provider in PLATFORM_NAMES) return [provider];
  return Object.entries(IMPORT_SOURCE_PROVIDER)
    .filter(([, via]) => via === provider)
    .map(([source]) => source);
}

/**
 * The platform an "unavailable" line of the draft names ("OpenCRQ: ..."), or ""
 * for any other line, so the page shows its own sentence and never the
 * backend's error text.
 */
export function unreadablePlatform(line: string): string {
  const head = line.split(":", 1)[0].trim();
  return head === "OpenCTI PIRs" || Object.values(PLATFORM_NAMES).includes(head) ? head : "";
}

export const SIZE_BANDS = ["1-50", "51-250", "251-1000", "1001-5000", "5001-20000", "20000+"] as const;

/**
 * ISO 4217 codes offered by the currency picker, the most used first; a
 * stored code outside the list is kept as an option.
 */
export const CURRENCIES = [
  "EUR", "USD", "GBP", "CHF", "JPY", "CAD", "AUD", "NZD", "SEK", "NOK", "DKK", "PLN", "CZK", "HUF", "RON",
  "BGN", "TRY", "ILS", "AED", "SAR", "QAR", "INR", "SGD", "HKD", "CNY", "KRW", "TWD", "BRL", "MXN", "ZAR",
] as const;

/** Ticketing providers whose integration the ticketing picker offers, and the element type that lists their projects. */
export const TICKETING_PROJECT_ELEMENT: Record<string, string> = { jira: "jira_project", github: "repository", gitlab: "repository", servicenow: "" };

/** A number for display with thousands separators, in the person's locale; the raw text when it is not a number. */
export function formatAmount(text: string, locale?: string): string {
  const value = Number(text.trim().replace(/\s/g, ""));
  if (!text.trim() || !Number.isFinite(value)) return text;
  return new Intl.NumberFormat(locale).format(value);
}

const numberText = (value: number | null): string => (value === null || value === undefined ? "" : String(value));

export function splitList(text: string, upper = false): string[] {
  const items = text
    .split(/[,;\n]/)
    .map((item) => item.trim())
    .filter(Boolean)
    .map((item) => (upper ? item.toUpperCase() : item));
  return [...new Set(items)];
}

export function toForm(profile: ProfileLike): ProfileForm {
  return {
    name: profile.name,
    sector: profile.sector,
    sub_sector: profile.sub_sector,
    size: profile.size,
    regions: [...profile.regions],
    pir_ids: [...profile.pir_ids],
    pir_names: { ...(profile.pir_names ?? {}) },
    // The reference rates and the PIR details have their own cards (#1773): carried whole so no other save resets them.
    ...(profile.pir_details ? { pir_details: profile.pir_details } : {}),
    ...(profile.fx_rates ? { fx_rates: profile.fx_rates } : {}),
    primary_assets: profile.primary_assets.map((pa) => ({ ...pa })),
    software: profile.software.map((entry) => ({ ...entry })),
    shipped_products: (profile.shipped_products ?? []).map((entry) => ({ ...entry, repositories: [...entry.repositories] })),
    annual_loss_threshold: numberText(profile.risk_appetite.annual_loss_threshold),
    approval_threshold: numberText(profile.risk_appetite.approval_threshold),
    loaded_hourly_rate: numberText(profile.loaded_hourly_rate),
    currency: profile.currency,
    ticketing: { ...profile.ticketing, ...(profile.ticketing.sync ? { sync: ticketingSyncOf(profile.ticketing.sync) } : {}) },
    // The #11543 parts have their own editors: the form carries them unchanged so a save never drops them.
    ...(profile.assets_exposure ? { assets_exposure: profile.assets_exposure } : {}),
    ...(profile.asset_groups ? { asset_groups: profile.asset_groups } : {}),
    ...(profile.prioritization_policy ? { prioritization_policy: profile.prioritization_policy } : {}),
    ...(profile.enterprise_knowledge ? { enterprise_knowledge: profile.enterprise_knowledge } : {}),
    ...(profile.posture_target != null ? { posture_target: profile.posture_target } : {}),
    // The outside lens (CTEM-26) has its own card: carried whole so no other save resets it.
    ...(profile.owned_domains ? { owned_domains: [...profile.owned_domains] } : {}),
    ...(profile.address_ranges ? { address_ranges: [...profile.address_ranges] } : {}),
    ...(profile.attack_surface ? { attack_surface: { ...profile.attack_surface } } : {}),
    ...(profile.case_attention ? { case_attention: { ...profile.case_attention } } : {}),
    ...(profile.validation_sample_groups ? { validation_sample_groups: profile.validation_sample_groups.map((g) => ({ ...g })) } : {}),
    ...(profile.case_default_owner ? { case_default_owner: profile.case_default_owner } : {}),
    ...(profile.evidence_health ? { evidence_health: profile.evidence_health } : {}),
    ...(profile.cases_recompute ? { cases_recompute: profile.cases_recompute } : {}),
    ...(profile.signal_sources
      ? {
          signal_sources: {
            excluded: { ...(profile.signal_sources.excluded ?? {}) },
            ...(profile.signal_sources.included ? { included: { ...profile.signal_sources.included } } : {}),
            ...(profile.signal_sources.pirs ? { pirs: { ...profile.signal_sources.pirs } } : {}),
          },
        }
      : {}),
    ...(profile.asset_identity ? { asset_identity: { key_order: [...profile.asset_identity.key_order], precedence: { ...profile.asset_identity.precedence } } } : {}),
  };
}

/** The shipped products a save writes: rows without a product dropped, repositories trimmed and each once. */
function shippedOf(rows: readonly ShippedProductRow[]): ShippedProductRow[] {
  return rows
    .filter((row) => row.product.trim())
    .map((row) => ({ ...row, repositories: [...new Set(row.repositories.map((repo) => repo.trim()).filter(Boolean))] }));
}

/** The names kept for *ids*: one per PIR followed that has a name, none for a PIR no longer followed. */
export function pirNamesOf(ids: string[], names: Record<string, string>): Record<string, string> {
  const kept: Record<string, string> = {};
  for (const id of ids) {
    const name = names[id.trim()]?.trim();
    if (name) kept[id.trim()] = name;
  }
  return kept;
}

/** The OpenCTI page of a PIR, or "" when the OpenCTI address is not known. */
export function pirLink(openctiUrl: string | undefined, id: string): string {
  return openctiUrl ? `${openctiUrl.replace(/\/+$/, "")}/dashboard/pirs/${encodeURIComponent(id)}` : "";
}

/** The form fields typed as amounts. */
export type AmountField = "annual_loss_threshold" | "approval_threshold" | "loaded_hourly_rate";

class InvalidAmount extends Error {
  readonly field: AmountField;
  constructor(field: AmountField, label: string) {
    super(label);
    this.field = field;
  }
}

/** A number typed in the form: empty is null, anything else must be a non-negative number. */
function parseAmount(text: string, label: string, field: AmountField): number | null {
  const trimmed = text.trim().replace(/\s/g, "");
  if (!trimmed) return null;
  const value = Number(trimmed);
  if (!Number.isFinite(value) || value < 0) throw new InvalidAmount(field, label);
  return value;
}

/**
 * The form as the profile the API saves, or the English label and the form
 * field of the first field that is not a valid amount, so the form marks that
 * field invalid and focuses it (rows with no name are dropped).
 */
export function fromForm(form: ProfileForm): { profile: ProfileLike } | { invalid: string; field: AmountField } {
  try {
    return {
      profile: {
        name: form.name.trim(),
        sector: form.sector.trim(),
        sub_sector: form.sub_sector.trim(),
        size: form.size,
        regions: [...new Set(form.regions.map((code) => code.trim().toUpperCase()).filter(Boolean))],
        pir_ids: [...new Set(form.pir_ids.map((id) => id.trim()).filter(Boolean))],
        pir_names: pirNamesOf(form.pir_ids, form.pir_names ?? {}),
        ...(form.pir_details ? { pir_details: form.pir_details } : {}),
        ...(form.fx_rates ? { fx_rates: form.fx_rates } : {}),
        primary_assets: form.primary_assets.filter((pa) => pa.name.trim()),
        // An empty version is left out: the saved shape of a profile that never declares one stays the same.
        software: form.software
          .filter((entry) => entry.product.trim())
          .map(({ version, ...entry }) => (version?.trim() ? { ...entry, version: version.trim() } : entry)),
        // Always sent, an empty list included, so removing the last row clears it: the server keeps the stored list
        // only for a save that leaves the key out (#1432).
        shipped_products: shippedOf(form.shipped_products),
        risk_appetite: {
          annual_loss_threshold: parseAmount(form.annual_loss_threshold, FIELD_LABELS["risk_appetite.annual_loss_threshold"], "annual_loss_threshold"),
          approval_threshold: parseAmount(form.approval_threshold, FIELD_LABELS["risk_appetite.approval_threshold"], "approval_threshold"),
        },
        loaded_hourly_rate: parseAmount(form.loaded_hourly_rate, FIELD_LABELS.loaded_hourly_rate, "loaded_hourly_rate"),
        currency: form.currency.trim().toUpperCase(),
        ticketing: {
          integration: form.ticketing.integration.trim(),
          project: form.ticketing.project.trim(),
          // The sync settings travel with the target: a save never resets them to the defaults (#917).
          ...(form.ticketing.sync ? { sync: cleanTicketingSync(form.ticketing.sync) } : {}),
          // The named targets and their routing (#5153) have their own card: carried whole so no other save drops them.
          ...(form.ticketing.targets ? { targets: form.ticketing.targets } : {}),
          ...(form.ticketing.rules ? { rules: form.ticketing.rules } : {}),
          ...(form.ticketing.default_target ? { default_target: form.ticketing.default_target } : {}),
        },
        // Rows left blank in the editors are dropped, as the primary assets' are (#11543 S3).
        ...(form.assets_exposure ? { assets_exposure: form.assets_exposure.filter((asset) => asset.name.trim()) } : {}),
        ...(form.asset_groups ? { asset_groups: form.asset_groups.filter((group) => group.name.trim()) } : {}),
        ...(form.prioritization_policy
          ? {
              prioritization_policy: {
                ...form.prioritization_policy,
                accepted_risks: form.prioritization_policy.accepted_risks.filter((risk) => risk.subject.trim()),
              },
            }
          : {}),
        ...(form.enterprise_knowledge ? { enterprise_knowledge: form.enterprise_knowledge.filter((link) => link.knowledge_base_id) } : {}),
        ...(form.posture_target != null ? { posture_target: form.posture_target } : {}),
        ...(form.owned_domains ? { owned_domains: form.owned_domains } : {}),
        ...(form.address_ranges ? { address_ranges: form.address_ranges } : {}),
        ...(form.attack_surface ? { attack_surface: form.attack_surface } : {}),
        ...(form.case_attention ? { case_attention: form.case_attention } : {}),
        ...(form.validation_sample_groups ? { validation_sample_groups: form.validation_sample_groups } : {}),
        ...(form.case_default_owner ? { case_default_owner: form.case_default_owner } : {}),
        ...(form.evidence_health ? { evidence_health: form.evidence_health } : {}),
        ...(form.cases_recompute ? { cases_recompute: form.cases_recompute } : {}),
        ...(form.signal_sources ? { signal_sources: form.signal_sources } : {}),
        ...(form.asset_identity ? { asset_identity: form.asset_identity } : {}),
      },
    };
  } catch (err) {
    if (err instanceof InvalidAmount) return { invalid: err.message, field: err.field };
    throw err;
  }
}
