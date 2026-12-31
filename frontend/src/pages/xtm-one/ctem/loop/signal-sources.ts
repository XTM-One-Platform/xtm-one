// SPDX-License-Identifier: Apache-2.0

/**
 * The signal sources dialog's rules (#1189, dev-docs/ctem-signals.md section
 * 2bis): the status of a trigger path, where its Connect action goes, and the
 * icon of each path and lens. Pure, so the status derivation is unit-tested.
 */
import type { IconName } from "@filigran/design-system";
import type {
  CtemSignalPath,
  CtemSignalPathSilentReason,
  CtemSignalPathSource,
  CtemSignalPathStatus,
  CtemSilentReasonCode,
  CtemSourceIntegration,
} from "@/hooks/api/useCtemSignalsApi";
import type { OrganizationProfile } from "@/hooks/api/useOrganizationContextApi";
import {
  DEFAULT_ATTACK_SURFACE,
  DEFAULT_EVIDENCE_HEALTH,
  type EvidenceHealthPass,
  evidenceHealthRuns,
  passIntegrationIds,
  type SignalSourcesSettings,
} from "@/lib/organization-profile";
import { profileFieldHref } from "@/lib/organization-profile-tabs";

/** The status labels. @i18n-keys */
export const PATH_STATUS_LABEL = {
  enabled: "Enabled",
  partly_enabled: "Partly enabled",
  error: "Error",
  not_set_up: "Not set up",
  off: "Off",
  not_connected: "Not connected",
  agents_api: "Agents and API only",
} as const satisfies Record<CtemSignalPathStatus, string>;

/**
 * Enabled reads healthy, partly enabled and a source left unbound read medium, an error reads critical,
 * a source not set up, a source turned off and agents-only are neutral: never green.
 */
export const PATH_STATUS_TONE = {
  enabled: "low",
  partly_enabled: "medium",
  error: "critical",
  not_set_up: "neutral",
  off: "neutral",
  not_connected: "medium",
  agents_api: "neutral",
} as const satisfies Record<CtemSignalPathStatus, "low" | "medium" | "neutral" | "critical">;

/** The status order of the sort and the filter: enabled first, agents-only last. */
export const PATH_STATUS_ORDER = ["enabled", "partly_enabled", "error", "not_set_up", "off", "not_connected", "agents_api"] as const satisfies readonly CtemSignalPathStatus[];

/** The sources of a path in error, summed over its integrations (#2434). */
function pathErrorCount(path: Pick<CtemSignalPath, "sources">): number {
  return (path.sources ?? []).reduce((n, s) => n + (s.error_count ?? 0), 0);
}

type Translate = (key: string, values?: Record<string, string | number>) => string;

/** Why a path that is on records nothing, in plain words (#2642): the code the API answers, never its English detail. @i18n-keys */
const SILENT_REASON_LABEL = {
  never_evaluated: "The inventory has not been evaluated yet: it is evaluated daily",
  no_asset_past_threshold: "No asset is past the threshold and every synced asset still has its sync",
  upstream_sync_failed: "An inventory sync failed: its assets are not judged stale until it reads again",
  upstream_sync_off: "An inventory sync is off: its assets are not judged stale until it reads again",
  upstream_sync_late: "An inventory sync has no recent run: its assets are not judged stale until it reads again",
  upstream_sync_once: "An inventory sync runs once: its assets are not judged stale until it repeats",
  listener_never_fired: "No source of this path has sent an event yet",
  no_organization_monitored: "No tracked organization is monitored yet: this path has nothing to watch",
  inventory_truncated: "No checked asset is past the threshold, but the inventory is larger than one evaluation reads",
} as const satisfies Record<CtemSilentReasonCode, string>;

/** The sentence a silent path's info mark shows: its reason, then its last evaluation when there is one (#2642). */
export function silentReasonText(reason: CtemSignalPathSilentReason, t_i18n: Translate, formatDate: (iso: string) => string): string {
  // A code this screen does not know yet reads a translated sentence, never the API's English detail.
  const label = SILENT_REASON_LABEL[reason.code];
  const sentence = label ? t_i18n(label) : t_i18n("This path records no signal yet");
  const at = reason.evaluation?.at;
  if (!at) return sentence;
  const evaluated = reason.evaluation?.evaluated ?? 0;
  return `${sentence}. ${t_i18n("Last evaluated {date}: {count, plural, one {# asset} other {# assets}} checked", { date: formatDate(at), count: evaluated })}`;
}

/** A path's status in words; an error says how many sources are in error ("1 source in error"). */
export function pathStatusLabel(path: Pick<CtemSignalPath, "status" | "sources">, t_i18n: Translate): string {
  const status = pathStatus(path);
  const errors = pathErrorCount(path);
  if (status === "error" && errors > 0) return t_i18n("{count, plural, one {# source in error} other {# sources in error}}", { count: errors });
  return t_i18n(PATH_STATUS_LABEL[status]);
}

/**
 * A path's status: the API's when present, else derived from its sources the same way (no source:
 * agents and the API only; one in error: error; every used source on: enabled; some on: partly
 * enabled; one not set up: not set up; one off: off). One status per path, the one its sources say
 * (UX round 1 on #2442, B1), never the integration connection alone (#2436, Sam 26 Nov 2026). An enabled or partly
 * enabled path follows the honest state of its webhook listeners (UX round 1 on #2796, B1): a bound listener with no used
 * integration able to deliver never makes it Enabled.
 */
export function pathStatus(path: Pick<CtemSignalPath, "status" | "sources">): CtemSignalPathStatus {
  const sources = path.sources ?? [];
  const status = path.status ?? derivedPathStatus(sources);
  if (status !== "enabled" && status !== "partly_enabled") return status;
  const demoted = sources.map(demotedListenerState).filter((s): s is SourceState => s !== null);
  if (demoted.length === 0) return status;
  if (sources.some((s) => s.bound && demotedListenerState(s) === null)) return "partly_enabled";
  return demoted.includes("waiting") ? "not_set_up" : "off";
}

/** The state a bound webhook listener reads when it cannot deliver (Waiting for webhook, Off), else null (#2796 UX r1 B1). */
function demotedListenerState(source: CtemSignalPathSource): SourceState | null {
  if (!source.bound || (source.error_count ?? 0) > 0 || !isWebhookListener(source)) return null;
  const state = webhookListenerState(source);
  return state === "bound" ? null : state;
}

/**
 * Whether a bound webhook listener of a path waits for its webhook (no used integration has its secret set): the state
 * that demotes the path's status to Not set up, so the path page's rows read it too (B3 of UX round 2 on #4753).
 */
export function listenerWaitsForWebhook(source: CtemSignalPathSource): boolean {
  return demotedListenerState(source) === "waiting";
}

/** A path's status from its sources alone, when the API answers none. */
function derivedPathStatus(sources: readonly CtemSignalPathSource[]): CtemSignalPathStatus {
  if (sources.length === 0) return "agents_api";
  if (sources.some((s) => (s.error_count ?? 0) > 0)) return "error";
  if (sources.some((s) => s.bound)) {
    // A source taken off the path, or of a provider with no integration here, never makes it partial.
    const used = sources.filter((s) => !s.excluded && (s.bound || s.off || s.not_set_up));
    return used.every((s) => s.bound) ? "enabled" : "partly_enabled";
  }
  if (sources.some((s) => s.not_set_up)) return "not_set_up";
  return sources.some((s) => s.off) ? "off" : "not_connected";
}

/** A source taken off this path still counts as connected for its provider: it feeds other paths (#1445). */
function liveOnPlatform(s: CtemSignalPathSource): boolean {
  return s.bound || Boolean(s.off) || Boolean(s.available) || Boolean(s.not_set_up) || (s.error_count ?? 0) > 0;
}

/**
 * The providers connected on this platform: those with a bound source or a pass turned off on any
 * path (a pass turned off exists only on a connected provider). Read once over every path.
 */
export function connectedProviders(paths: readonly Pick<CtemSignalPath, "sources">[]): Set<string> {
  return new Set(paths.flatMap((p) => (p.sources ?? []).filter(liveOnPlatform).map((s) => s.provider)));
}

/**
 * One source's state on this platform (UX round 1 on #1405, B1): bound, a pass turned off, not set
 * up (its provider is connected, the source itself is not, e.g. the PIR playbook of a connected
 * OpenCTI), or not connected (no integration of its provider here).
 */
export type SourceState = "error" | "bound" | "waiting" | "no_organization" | "excluded" | "off" | "not_configured" | "not_set_up" | "not_connected";

/** Whether a source is a live listener a verified webhook delivery records (GitHub, Aikido): XTM One provisions nothing for it (#2736). */
export function isWebhookListener(source: Pick<CtemSignalPathSource, "provider" | "kind">): boolean {
  return source.kind === "listener" && !PROVISIONED_LISTENERS.has(source.provider);
}

/** The connected integrations a source reads, in the API's order (#2736): an integration not connected feeds nothing. */
function connectedIntegrations(source: Pick<CtemSignalPathSource, "integrations">): CtemSourceIntegration[] {
  return (source.integrations ?? []).filter((i) => i.status === "connected");
}

/**
 * The honest state of a bound webhook listener (#2736, Sam 28 Nov 2026): On only when a connected integration used on
 * it has a webhook secret set (a delivery is trusted with a signal only when signed with it), Waiting for webhook when
 * every used one lacks the secret, Off when every connected integration is taken off it. An answer without the
 * integrations list (an older API) keeps the bound state.
 */
function webhookListenerState(source: CtemSignalPathSource): SourceState {
  if (!source.integrations) return "bound";
  const used = connectedIntegrations(source).filter((i) => i.used);
  if (used.length === 0) return "off";
  return used.some((i) => i.webhook_secret_set) ? "bound" : "waiting";
}

/** Whether a webhook listener that reads On has had no verified delivery yet from any integration used on it (#2736). */
export function noDeliveryYet(source: CtemSignalPathSource): boolean {
  if (!isWebhookListener(source) || !source.integrations) return false;
  return !connectedIntegrations(source).some((i) => i.used && i.last_delivery_at);
}

/** Whether a webhook of an integration used on this source leaves out an event it reads, whatever else it delivers (#6860). */
export function webhookIncomplete(source: CtemSignalPathSource): boolean {
  return isWebhookListener(source) && connectedIntegrations(source).some((i) => i.used && !!i.incomplete_webhooks?.length);
}

export function sourceState(source: CtemSignalPathSource, connected: ReadonlySet<string>): SourceState {
  // A source XTM One provisions in error on one of its integrations reads Error, as its platform line does (#2442 UX r1 B1).
  if ((source.error_count ?? 0) > 0) return "error";
  // On, with nothing to watch until a tracked organization is monitored: neither off nor broken (#7504).
  if (source.no_organization_monitored) return "no_organization";
  if (source.bound) return isWebhookListener(source) ? webhookListenerState(source) : "bound";
  if (source.excluded) return "excluded";
  if (source.off) return "off";
  // A webhook source is never "not connected": it has its own receiver, off until switched on (#2506).
  if (source.kind === "webhook") return "off";
  // Switched off for a missing setting: Not configured, never Error (#2637).
  if (source.not_configured && connected.has(source.provider)) return "not_configured";
  return connected.has(source.provider) ? "not_set_up" : "not_connected";
}

/**
 * The one state word of a source wherever it is listed, the path list and the path detail alike (UX advisory A4 of
 * #2436, #2506): its state on the path, except that a source XTM One provisions reads Error or On from its platform
 * lines when they say so. A provisioned source with every line off keeps "Not set up", never a second word.
 */
export function sourceDisplayState(
  source: CtemSignalPathSource,
  connected: ReadonlySet<string>,
  platform: readonly { provider: string; kind: string; status: string }[] = [],
): SourceState {
  const state = sourceState(source, connected);
  // An error of the path answer (#7331: a read that failed) is never hidden by a platform line that says connected.
  if (state === "not_connected" || state === "excluded" || state === "error") return state;
  const own = platform.filter((s) => s.provider === source.provider && s.kind === source.kind);
  if (own.some((s) => s.status === "error")) return "error";
  if (own.some((s) => s.status === "connected")) return "bound";
  if (own.some((s) => s.status === "waiting")) return "no_organization";
  return state;
}

/** An integration as the source rules read it: its id names the one a scheduled pass runs on (#3934). */
type NamedIntegration = { id?: string; provider: string; name: string; status: string };

/** The profile fields a scheduled pass source reads its integrations from (#3934). */
export type PassProfile = Pick<OrganizationProfile, "attack_surface" | "evidence_health">;

/**
 * The integrations a pass source is resolved on: the caller's own, and the ones the path answer names for a reader who
 * cannot open them (#6998). The provider's OAuth default app is none: a pass runs on an integration.
 */
function knownIntegrations(source: Pick<CtemSignalPathSource, "provider" | "integrations">, own: readonly NamedIntegration[]): NamedIntegration[] {
  const ids = new Set(own.map((i) => i.id));
  const named = (source.integrations ?? []).filter((i) => i.id !== "oauth_default" && !ids.has(i.id));
  return [...own, ...named.map((i) => ({ id: i.id, provider: source.provider, name: i.name, status: i.status }))];
}

/**
 * The integration ids a scheduled pass source runs on (#3934), as `resolve_pass` picks them: the attack surface pass
 * its declared integrations; the evidence health pass its declared one, else the single connected one of its provider
 * (#1937). Empty for any other source, and for a pass with nothing to run on.
 */
export function passSourceIntegrationIds(
  source: Pick<CtemSignalPathSource, "provider" | "kind" | "integrations">,
  profile: PassProfile | undefined,
  integrations: readonly NamedIntegration[],
): string[] {
  const field = profilePassField(source);
  if (field === "attack_surface") return passIntegrationIds({ ...DEFAULT_ATTACK_SURFACE, ...(profile?.attack_surface ?? {}) });
  if (field !== "evidence_health") return [];
  const pass: EvidenceHealthPass = { ...DEFAULT_EVIDENCE_HEALTH, ...((profile?.evidence_health ?? {}) as Partial<EvidenceHealthPass>) };
  const connectedIds = knownIntegrations(source, integrations).filter((i) => i.provider === source.provider && i.status === "connected" && i.id).map((i) => i.id as string);
  const runs = evidenceHealthRuns(pass, connectedIds).integration || pass.integration.trim();
  return runs ? [runs] : [];
}

/**
 * The integrations a scheduled pass source runs on, by name (#3934): its pass's integration ids kept on the source's
 * provider. The one resolver of the table's Integrations column and the opened row's "Runs on".
 */
export function passSourceRunsOn(
  source: Pick<CtemSignalPathSource, "provider" | "kind" | "integrations">,
  profile: PassProfile | undefined,
  integrations: readonly NamedIntegration[],
): string[] {
  const known = knownIntegrations(source, integrations);
  const names = passSourceIntegrationIds(source, profile, integrations)
    .map((id) => known.find((i) => i.id === id))
    .filter((i): i is NamedIntegration => Boolean(i) && i?.provider === source.provider)
    .map((i) => i.name);
  return [...new Set(names)];
}

/**
 * The integrations a source runs on, joined: a provisioned source by its own platform lines; the cases recompute,
 * which provisions nothing, by every connected integration of its provider (UX advisory A2 of #2592); a webhook none.
 * A listener XTM One does not provision (GitHub, Aikido: a verified webhook delivery of any connected integration of
 * its provider records it, #2736) is named by those connected integrations, never "None" beside "On". A scheduled pass
 * (Shodan, Censys, OpenCRQ evidence health) by the integrations its pass runs on (#3934).
 */
export function sourceIntegrationNames(
  source: Pick<CtemSignalPathSource, "provider" | "kind" | "integrations">,
  platform: readonly { provider: string; kind: string; integration_name?: string | null }[],
  integrations: readonly NamedIntegration[] = [],
  profile?: PassProfile,
): string {
  return sourceIntegrationList(source, platform, integrations, profile).join(", ");
}

/** The integrations a source runs on, one name each, in the order of {@link sourceIntegrationNames} (UX round 1 on #2741, B4). */
export function sourceIntegrationList(
  source: Pick<CtemSignalPathSource, "provider" | "kind" | "integrations">,
  platform: readonly { provider: string; kind: string; integration_name?: string | null }[],
  integrations: readonly NamedIntegration[] = [],
  profile?: PassProfile,
): string[] {
  if (source.kind === "webhook") return [];
  // A scheduled pass runs on the integrations its pass names, as its opened row says (#3934).
  if (profilePassField(source)) return passSourceRunsOn(source, profile, integrations);
  // A webhook listener names the connected integrations used on it, from the path answer (#2736).
  if (isWebhookListener(source) && source.integrations) {
    return [...new Set(connectedIntegrations(source).filter((i) => i.used).map((i) => i.name))];
  }
  const lines = platform.filter(
    (s) => s.provider === source.provider && (source.kind === "cases_reader" || source.kind === "sync" || s.kind === source.kind),
  );
  const names = lines.map((s) => s.integration_name).filter(Boolean) as string[];
  if (names.length === 0 && source.kind === "listener" && !PROVISIONED_LISTENERS.has(source.provider)) {
    names.push(...integrations.filter((i) => i.provider === source.provider && i.status === "connected").map((i) => i.name));
  }
  // A sync source (Defender, Tenable) has no platform line: it names the connected integrations the path answer
  // marks used, never "No integration" beside "On" (UX round 1 on #3974, B2).
  if (names.length === 0 && source.kind === "sync") {
    names.push(...connectedIntegrations(source).filter((i) => i.used).map((i) => i.name));
  }
  return [...new Set(names)];
}

/** The providers whose listener XTM One provisions as a platform source: named by its platform lines alone. */
const PROVISIONED_LISTENERS: ReadonlySet<string> = new Set(["opencti", "openaev"]);

/** The signed request a tool sends to a webhook source (#2506), the secret left as $SECRET: never the real one in a copied command. */
export function signedRequestExample(url: string, header: string): string {
  return [
    `BODY='{"event":{"id":"evt-1","host":"vpn.example.com","severity":"high"}}'`,
    `SIG=$(printf '%s' "$BODY" | openssl dgst -sha256 -hmac "$SECRET" -hex | sed 's/^.* //')`,
    `curl -X POST '${url}' -H 'Content-Type: application/json' -H "${header}: sha256=$SIG" -d "$BODY"`,
  ].join("\n");
}

/** Whether a path records from at least one of its sources: enabled or partly enabled. */
export function isLiveStatus(status: CtemSignalPathStatus): boolean {
  return status === "enabled" || status === "partly_enabled";
}

/** "N of M trigger paths connected": a path with a source on counts in N; agents-only paths count in M, never in N. */
export function connectedCount(paths: readonly Pick<CtemSignalPath, "status" | "sources">[]): number {
  return paths.filter((p) => isLiveStatus(pathStatus(p))).length;
}

/** The providers whose scheduled pass is switched on in Settings > Organization (outside lens, evidence health). */
const PROFILE_PASS_FIELD: Record<string, string> = {
  shodan: "attack_surface",
  censys: "attack_surface",
  gti: "attack_surface",
  opencrq: "evidence_health",
};

/**
 * Whether Connect or Turn on for this source edits the organization profile (a profile
 * pass, the PIR playbook): an administrator's action, so a reader gets no button for it
 * (UX round 1 on #1356, B3).
 */
export function connectNeedsAdmin(source: Pick<CtemSignalPathSource, "provider" | "kind">): boolean {
  return source.kind === "pir_playbook" || (source.kind === "pass" && Boolean(PROFILE_PASS_FIELD[source.provider]));
}

/**
 * Where Connect goes for one source (split-sync rule): a pass set in the
 * organization profile opens its card there, the PIR playbook opens the PIR
 * field, any other source opens the new-integration page on its provider.
 */
export function connectHref(source: Pick<CtemSignalPathSource, "provider" | "kind">): string {
  if (source.kind === "pir_playbook") return profileFieldHref("pir_ids");
  if (source.kind === "pass" && PROFILE_PASS_FIELD[source.provider]) return profileFieldHref(PROFILE_PASS_FIELD[source.provider]);
  return `/integrations/new?provider=${encodeURIComponent(source.provider)}`;
}

/**
 * The first source a path should connect: a pass turned off first (Turn on is one click),
 * then a listener, then a pass, then the playbook. A signed webhook source is never one: it is switched on
 * from its own row of the path table, and has no integration page to open.
 */
export function connectTarget(path: Pick<CtemSignalPath, "sources">): CtemSignalPathSource | null {
  // A source an administrator excluded from the path is a choice, never a source to connect.
  const unbound = (path.sources ?? []).filter((s) => !s.bound && !s.excluded && s.kind !== "webhook");
  const off = unbound.find((s) => s.off);
  if (off) return off;
  const order = ["listener", "pass", "pir_playbook"];
  return [...unbound].sort((a, b) => order.indexOf(a.kind) - order.indexOf(b.kind))[0] ?? null;
}

/**
 * The status icon and word of one source (#2436, Sam 26 Nov 2026): on, off, not used here, not set up or error, so
 * a path's row alone tells what runs; the side panel says the same word. A source not connected here has none:
 * its greyed logo says it. The icon is decorative, the word travels in the tooltip and beside it. Its words are catalog keys
 * already (On, Off, Not used here, Not set up, Not configured, Error).
 */
const SOURCE_STATE_ICON = {
  bound: { icon: "circle-check", className: "text-feedback-success-primary", label: "On" },
  // Connected with no webhook secret: no delivery is trusted yet (#2736), never On.
  waiting: { icon: "clock", className: "text-default-secondary", label: "Waiting for webhook" },
  no_organization: { icon: "building-2", className: "text-default-secondary", label: "No organization monitored" },
  off: { icon: "circle-x", className: "text-default-secondary", label: "Off" },
  excluded: { icon: "circle-x", className: "text-default-secondary", label: "Not used here" },
  // Not set up and Not configured read the same muted circle-x as Off (UX round 1 on #2741, B3): circle-alert is the
  // shape of Error alone, so a grey "!" never reads as a red one.
  not_set_up: { icon: "circle-x", className: "text-default-secondary", label: "Not set up" },
  not_configured: { icon: "circle-x", className: "text-default-secondary", label: "Not configured" },
  error: { icon: "circle-alert", className: "text-feedback-error-primary", label: "Error" },
  // A provider with no integration here: the same icon on the list chip and in the drawer (UX advisory A3 on #2741).
  not_connected: { icon: "circle-plus", className: "text-default-secondary", label: "Not connected" },
} as const satisfies Record<SourceState, { icon: IconName; className: string; label: string }>;

export function sourceStateIcon(state: SourceState): (typeof SOURCE_STATE_ICON)[keyof typeof SOURCE_STATE_ICON] {
  return SOURCE_STATE_ICON[state];
}

/** The legend words of the source chips. @i18n-keys */
const LEGEND_LABEL = { on: "On", waiting: "Waiting for webhook", noOrganization: "No organization monitored", quiet: "Off, not set up or not used here", error: "Error", missing: "Not connected" } as const;

/**
 * The legend of the source chips (UX round 1 on #2741, B3): one icon per entry, and every state a chip can show is
 * named by exactly one entry, with that state's own icon.
 */
export const SOURCE_STATE_LEGEND = [
  { states: ["bound"], label: LEGEND_LABEL.on },
  { states: ["waiting"], label: LEGEND_LABEL.waiting },
  { states: ["no_organization"], label: LEGEND_LABEL.noOrganization },
  { states: ["off", "not_set_up", "not_configured", "excluded"], label: LEGEND_LABEL.quiet },
  { states: ["error"], label: LEGEND_LABEL.error },
  { states: ["not_connected"], label: LEGEND_LABEL.missing },
] as const satisfies readonly { states: readonly SourceState[]; label: string }[];

/** The URL parameters of the signal sources page (#3040, UX round 1 on #3041, B1): the path whose sources panel is open, and the source opened in it. */
export const OPEN_PATH_PARAM = "path";
const OPEN_SOURCE_PARAM = "source";

/**
 * Where a page left from one source comes back to (#3040, UX round 1 on #3041, B1): the same page and search, with
 * the path's panel and that source's row open, so creating an integration lands on the source it was added from.
 */
export function sourceReturnPath(pathname: string, search: string, pathId: string, key: string): string {
  const params = new URLSearchParams(search);
  params.set(OPEN_PATH_PARAM, pathId);
  params.set(OPEN_SOURCE_PARAM, key);
  return `${pathname}?${params.toString()}`;
}

/** The key of one source in the profile's `signal_sources` (#1445): `provider:kind`, `provider:kind:name` when named (#2436). */
export function sourceKey(source: Pick<CtemSignalPathSource, "provider" | "kind" | "name" | "key">): string {
  return source.key ?? (source.name ? `${source.provider}:${source.kind}:${source.name}` : `${source.provider}:${source.kind}`);
}

function withPathKey(lists: Record<string, string[]> | undefined, path: string, key: string, on: boolean): Record<string, string[]> {
  const all: Record<string, string[]> = { ...(lists ?? {}) };
  const keys = new Set(all[path] ?? []);
  if (on) keys.add(key);
  else keys.delete(key);
  if (keys.size > 0) all[path] = [...keys].sort();
  else delete all[path];
  return all;
}

/** The settings as the backend stores them: every list kept, an empty map dropped, the integration exclusions carried whole (#2736). */
function settings(
  excluded: Record<string, string[]>,
  included: Record<string, string[]>,
  pirs: Record<string, string[]> | undefined,
  byIntegration: Record<string, string[]> | undefined,
): SignalSourcesSettings {
  return {
    excluded,
    ...(Object.keys(included).length > 0 ? { included } : {}),
    ...(pirs && Object.keys(pirs).length > 0 ? { pirs } : {}),
    ...(byIntegration && Object.keys(byIntegration).length > 0 ? { excluded_integrations: byIntegration } : {}),
  };
}

/**
 * The `signal_sources` of the profile with one integration taken off one source, or put back on it (#2736,
 * `excluded_integrations`, keyed by source key): every other list travels whole, an empty source list is dropped.
 */
export function withIntegrationUse(current: SignalSourcesSettings | undefined, key: string, integrationId: string, use: boolean): SignalSourcesSettings {
  return settings(
    { ...(current?.excluded ?? {}) },
    { ...(current?.included ?? {}) },
    current?.pirs,
    withPathKey(current?.excluded_integrations, key, integrationId, !use),
  );
}

/** The OpenCTI `pir_type` values a path takes by default, as the backend's `PIR_PATH_TYPES` (#2436). */
const PIR_PATH_TYPES: Record<string, readonly string[]> = {
  new_vulnerability: ["VULNERABILITY"],
  relevant_threat: ["THREAT_LANDSCAPE", "THREAT_ORIGIN", "THREAT_CUSTOM"],
};

function ofPathType(path: string, pirType: string): boolean {
  const value = (pirType || "").toUpperCase();
  return (PIR_PATH_TYPES[path] ?? []).includes(value) || (path === "new_vulnerability" && value.includes("VULNERAB"));
}

/**
 * The PIRs one path's playbook listens to, as the backend's `pir_selection` (#2436): the administrator's pick (a PIR
 * no longer enabled drops out), else the PIRs of the path's type, else every enabled PIR.
 */
export function pirSelection(
  path: string,
  enabled: readonly { pir_id: string; pir_type: string }[],
  chosen: Record<string, string[]> | undefined,
): { pirIds: string[]; available: string[]; isDefault: boolean } {
  const ids = new Set(enabled.map((p) => p.pir_id));
  const available = enabled.filter((p) => ofPathType(path, p.pir_type)).map((p) => p.pir_id).sort();
  if (chosen && path in chosen) return { pirIds: (chosen[path] ?? []).filter((id) => ids.has(id)), available, isDefault: false };
  return { pirIds: available.length > 0 ? available : [...ids].sort(), available, isDefault: true };
}

/**
 * The `signal_sources` of the profile with the PIRs of one path's playbook set (#2436): `null` drops the
 * path back to its default (the enabled PIRs of its OpenCTI type), an empty list provisions no playbook.
 */
export function withPirSelection(current: SignalSourcesSettings | undefined, path: string, pirIds: readonly string[] | null): SignalSourcesSettings {
  const pirs: Record<string, string[]> = { ...(current?.pirs ?? {}) };
  if (pirIds === null) delete pirs[path];
  else pirs[path] = [...new Set(pirIds)].sort();
  return settings({ ...(current?.excluded ?? {}) }, { ...(current?.included ?? {}) }, pirs, current?.excluded_integrations);
}

/**
 * Whether a source can be taken off one path, or put back on it (#1445): a connected source (bound
 * before the exclusion) or one already excluded. A source that is not connected has nothing to exclude.
 */
export function canExclude(source: CtemSignalPathSource): boolean {
  return Boolean(source.available || source.excluded);
}

/** The ids of the paths that use the source *key* now (#6998): on there, never only able to feed them. */
export function pathsUsing(paths: readonly Pick<CtemSignalPath, "id" | "sources">[], key: string): Set<string> {
  return new Set(paths.filter((p) => (p.sources ?? []).some((s) => sourceKey(s) === key && s.bound && !s.excluded)).map((p) => p.id));
}

/** The profile field the switch of a profile pass writes (`enabled`), or null for any other source. */
export function profilePassField(source: Pick<CtemSignalPathSource, "provider" | "kind">): "attack_surface" | "evidence_health" | null {
  if (source.kind !== "pass") return null;
  const field = PROFILE_PASS_FIELD[source.provider];
  return field === "attack_surface" || field === "evidence_health" ? field : null;
}

/**
 * The trigger paths a profile pass feeds (#2784): every path one of whose sources is that pass. Saving the pass off
 * stops them all, so the Settings card asks first when they are several.
 */
export function profilePassPaths(
  paths: readonly Pick<CtemSignalPath, "id" | "label" | "sources">[],
  field: "attack_surface" | "evidence_health",
): { path: string; label: string }[] {
  return paths
    .filter((p) => (p.sources ?? []).some((s) => profilePassField(s) === field))
    .map((p) => ({ path: p.id, label: p.label }));
}

/** One icon per trigger path (design-system names); a path the table does not know takes the signal icon. */
export const PATH_ICON: Record<string, IconName> = {
  new_vulnerability: "bug",
  relevant_threat: "custom/intrusion-set",
  code_flaw: "code-xml",
  proven_exploitable: "custom/target",
  new_exposure: "router",
  stale_asset: "unlink",
  surface_drift: "radar",
  mitigation_regression: "shield",
  control_decay: "clipboard-check",
  credential_leak: "key-round",
  third_party_event: "briefcase-business",
  blind_spot: "eye-off",
};

export const LENS_ICON = { inside: "building-2", outside: "earth", world: "custom/globe-line" } as const;

/** The source kinds in words. @i18n-keys */
export const SOURCE_KIND_LABEL = {
  listener: "Live listener",
  pass: "Scheduled pass",
  pir_playbook: "PIR playbook",
  webhook: "Signed webhook",
  cases_reader: "Cases recompute",
  sync: "Asset sync",
} as const satisfies Record<CtemSignalPathSource["kind"], string>;

/**
 * The fixed columns of the path sources table, in px; Source takes the free width. Kind stays narrow so Source keeps
 * at least 200 px at 1728 (UX round 1 on #3974, B1); a long kind word wraps whole, never mid-word (es "Recálculo de
 * casos" takes two lines at 128 px, the row stays 40 px; lab retest of #3966, D1; UX round 2 on #3974, A2). Signals
 * (30 days) holds its longest header with the header letter spacing, the 4 px gap and the 16 px sort mark (fr "Signaux
 * (30 jours)" 101 + 4 + 16 + 24 px of padding = 145 px; UX round 2 on #3974, B3); the 8 px it took back come from
 * Integrations, whose first name already truncates with its tooltip.
 */
export const SOURCE_SHEET_COLUMN_WIDTH = {
  kind: 128,
  integration: 168,
  run_as: 128,
  status: 160,
  count_30d: 152,
  last_signal_at: 128,
} as const;

/** The Kind column of the path sources table, in px (see {@link SOURCE_SHEET_COLUMN_WIDTH}). */
export const SOURCE_KIND_COLUMN_WIDTH = SOURCE_SHEET_COLUMN_WIDTH.kind;

/**
 * The names that tell apart two sources of one provider and kind on one path (#2436, UX round 1 on #2454, B2):
 * shown after the kind wherever a source is listed. @i18n-keys
 */
export const SOURCE_NAME_LABEL = {
  indicator_sighting: "Indicator sighting",
  code_scanning: "Code scanning",
  secret_scanning: "Secret scanning",
  finding_created: "Finding created",
  asset_created: "Asset created",
} as const;

/**
 * What an unnamed listener of a provider listens to on one path, where the provider name alone does not say it (#2736).
 * @i18n-keys
 */
const UNNAMED_LISTENER_LABEL = {
  "github:code_flaw": "Dependabot",
  "github:new_vulnerability": "Security advisories",
} as const;

/**
 * The short word of a kind on a source chip: a listener and a scheduled pass say none (UX round 1 on #2741, B1: the
 * kind is in the tooltip), their provider and name say what it is. @i18n-keys
 */
const SHORT_KIND_LABEL = { pir_playbook: "PIR playbook", cases_reader: "Cases recompute" } as const;

/**
 * The short name of a source on its chip (#2736, Sam 28 Nov 2026): the provider, then what tells it apart on the path,
 * "GitHub Dependabot", "GitHub Code scanning", "OpenCTI PIR playbook", "Shodan"; a webhook by its own name. A chip name
 * is never cut, so it stays short: the kind and the state travel in the tooltip (UX round 1 on #2741, B1, B2).
 */
export function sourceShortName(
  source: Pick<CtemSignalPathSource, "provider" | "kind" | "name">,
  pathId: string,
  providerName: (provider: string) => string,
  t: (key: string) => string,
): string {
  if (source.kind === "webhook") return source.name || providerName(source.provider);
  const provider = providerName(source.provider);
  const named = source.name ? (SOURCE_NAME_LABEL as Record<string, string>)[source.name] : undefined;
  if (named) return `${provider} ${t(named)}`;
  if (source.kind === "pir_playbook" || source.kind === "cases_reader") return `${provider} ${t(SHORT_KIND_LABEL[source.kind])}`;
  if (source.kind !== "listener") return provider;
  const unnamed = (UNNAMED_LISTENER_LABEL as Record<string, string>)[`${source.provider}:${pathId}`];
  return unnamed ? `${provider} ${t(unnamed)}` : provider;
}

/** The kind of a source in words, its name after it when it has one: "Live listener · Code scanning". */
export function sourceKindText(t: (key: string) => string, source: Pick<CtemSignalPathSource, "kind" | "name">): string {
  const kind = t(SOURCE_KIND_LABEL[source.kind]);
  const name = source.name ? (SOURCE_NAME_LABEL as Record<string, string>)[source.name] : undefined;
  return name ? `${kind} · ${t(name)}` : kind;
}
