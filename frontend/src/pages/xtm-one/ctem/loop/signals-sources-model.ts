// SPDX-License-Identifier: Apache-2.0

/**
 * The rules of the Sources tab and the Add source dialog (#4686, S1c refinement of 10 Dec 2026). Pure, so they are
 * unit-tested: which routes adding a source writes, which paths the dialog ticks, how the catalog is searched, the
 * state a row reads and the words a path count reads (a plain count, never N/N).
 */
import type { HotTone } from "@/components/ui/tone-badge";
import type { CtemAddedSource, CtemCatalogProvider, CtemRouteRef, CtemSignalPath, CtemSourceRef } from "@/hooks/api/useCtemSignalsApi";
import { CTEM_PRODUCT_INFO, INTEGRATION_PROVIDER_NAMES } from "@/lib/constants";
import { listenerWaitsForWebhook } from "./signal-sources";

/** The name a provider reads by: its product name, its integration name, else its key. */
export function providerDisplayName(provider: string): string {
  return CTEM_PRODUCT_INFO[provider]?.name ?? INTEGRATION_PROVIDER_NAMES[provider] ?? provider;
}

/**
 * The name a Sources row reads by: a source with no integration (XTM One's own records), or one whose name is only its
 * provider key, reads by the provider's product name, never the key (B6 on #4736).
 */
export function addedSourceName(
  row: Pick<CtemAddedSource, "provider" | "integration_id" | "name">,
  displayName: (provider: string) => string = providerDisplayName,
): string {
  const name = (row.name ?? "").trim();
  if (!row.integration_id || !name || name === row.provider) return displayName(row.provider);
  return name;
}

/** The paths the dialog ticks for a provider: those any of its sources feeds by default, in catalog order. */
export function suggestedPaths(provider: CtemCatalogProvider): string[] {
  const wanted = new Set(provider.sources.flatMap((s) => s.suggested_paths));
  return provider.paths.filter((p) => wanted.has(p));
}

/**
 * The routes adding *sources* of *provider* to *paths* writes: one per (path, catalog source that can feed that path,
 * integration). A provider that takes no integration routes every integration (`""`).
 */
export function addSourceRoutes(provider: CtemCatalogProvider, sources: readonly CtemSourceRef[], paths: readonly string[]): CtemRouteRef[] {
  const out: CtemRouteRef[] = [];
  const seen = new Set<string>();
  for (const path of paths) {
    for (const src of provider.sources) {
      if (!src.paths.includes(path)) continue;
      for (const s of sources) {
        const route = { trigger_path: path, source_key: src.source_key, integration_id: s.integration_id };
        const key = `${route.trigger_path}|${route.source_key}|${route.integration_id}`;
        if (seen.has(key)) continue;
        seen.add(key);
        out.push(route);
      }
    }
  }
  return out;
}

/** The catalog search: the provider's key or name, a path it can feed (its id or its translated label). */
export function catalogMatches(provider: CtemCatalogProvider, query: string, name: string, pathLabels: readonly string[] = []): boolean {
  const q = query.trim().toLowerCase();
  if (!q) return true;
  return [provider.provider, name, ...provider.paths, ...pathLabels].some((v) => v.toLowerCase().includes(q));
}

/** The state of an added source on the Sources tab. */
export type AddedSourceState = "reading" | "paused" | "error" | "not_connected" | "pass_not_set_up" | "no_organization" | "unrouted";

/** @i18n-keys */
export const ADDED_SOURCE_STATE_LABEL = {
  reading: "Reading signals",
  paused: "Paused",
  error: "Error",
  not_connected: "Not connected",
  pass_not_set_up: "Pass not set up",
  no_organization: "No organization monitored",
  unrouted: "Feeds no path",
} as const satisfies Record<AddedSourceState, string>;

/** The tone of a source's state chip, as the path page draws its status: never green unless it reads signals. */
export const SOURCE_STATE_TONE: Record<AddedSourceState, HotTone> = {
  reading: "green",
  paused: "neutral",
  error: "red",
  not_connected: "neutral",
  pass_not_set_up: "yellow",
  // On, with nothing to watch until an organization is monitored: neither off nor broken (#7504).
  no_organization: "neutral",
  unrouted: "yellow",
};

/**
 * The row's state: the API's own (what its State filter matches), else read from its pause, its status and its
 * routes. A source feeding no trigger path reads Feeds no path, never Reading signals (B2 of UX round 1 on #4760):
 * the Sources row, the source page badge and its routing card say one thing.
 */
export function addedSourceState(
  row: Pick<CtemAddedSource, "paused" | "status"> & { state?: AddedSourceState; paths?: readonly string[]; excluded_paths?: readonly string[] },
): AddedSourceState {
  if (row.state) return row.state;
  if (row.paused) return "paused";
  if (row.status === "error") return "error";
  if (row.status && row.status !== "connected" && row.status !== "active") return "not_connected";
  // A path the path settings take it off records nothing: a source excluded on every path it is routed to feeds
  // no path (B1 of UX round 2 on #4760).
  return row.paths && usedPaths(row).length === 0 ? "unrouted" : "reading";
}

/** The paths of a source's routes that record: its routed paths minus the ones the path settings take it off. */
export function usedPaths(row: { paths?: readonly string[]; excluded_paths?: readonly string[] }): string[] {
  const off = new Set(row.excluded_paths ?? []);
  return (row.paths ?? []).filter((p) => !off.has(p));
}

/**
 * The state of one routed path on a source page, in the path page's words (B1 of UX round 2 on #4760): Not used here
 * on a path the path settings take it off, No organization monitored when the source has nothing to watch there yet
 * (*sources*, the path's own, #7504), else the source's own state (a source page has no webhook wait to read).
 */
export function sourcePathState(
  source: Pick<CtemAddedSource, "paused" | "status" | "paths"> & { provider?: string; state?: AddedSourceState; excluded_paths?: readonly string[] },
  pathId: string,
  sources: CtemSignalPath["sources"] = [],
): PathFeedState {
  return pathFeedState({
    paused: source.paused,
    status: source.status,
    state: addedSourceState(source),
    waiting: false,
    noOrganization: sources.some((s) => s.provider === source.provider && s.no_organization_monitored),
    excluded: (source.excluded_paths ?? []).includes(pathId),
  });
}

/** The words of a finding kind, as the Sources tab of main named them (#4640). @i18n-keys */
export const FINDING_KIND_LABEL = {
  vulnerability: "Vulnerabilities",
  code_flaw: "Code flaws",
  secret: "Secrets",
  exposure: "Exposures",
  misconfiguration: "Misconfigurations",
} as const satisfies Record<string, string>;

/** The words of a kind the API names; an unknown kind reads as itself. */
export function findingKindLabel(kind: string): string {
  return (FINDING_KIND_LABEL as Record<string, string>)[kind] ?? kind;
}

/**
 * The kind of ONE finding (a row, a filter option of a findings list): singular, never the plural catalog of a
 * summary such as the Sources tab's "Produces" (UX r1 B2 on #5218). @i18n-keys
 */
export const FINDING_KIND_ONE_LABEL = {
  vulnerability: "Vulnerability",
  code_flaw: "Code flaw",
  secret: "Secret",
  // Its own key: "Exposure" is the asset's internet exposure (ja 公開範囲), not this kind (ja 露出; UX r2 B2 on #5218).
  exposure: "Exposure (finding kind)",
  misconfiguration: "Misconfiguration",
} as const satisfies Record<keyof typeof FINDING_KIND_LABEL, string>;

/** The singular words of one finding's kind; an unknown kind reads as itself. */
export function findingKindOneLabel(kind: string): string {
  return (FINDING_KIND_ONE_LABEL as Record<string, string>)[kind] ?? kind;
}

/** The API sort (`key:asc|desc`) of the table's sort; a column the API does not sort reads as the name. */
const SOURCE_SORT_KEYS = ["name", "kinds", "paths", "signals", "last_signal", "findings", "last_seen", "last_read", "state", "created"] as const;
export function sourcesApiSort(sort: { key: string; direction: "asc" | "desc" } | null | undefined): string {
  const key = sort && (SOURCE_SORT_KEYS as readonly string[]).includes(sort.key) ? sort.key : "name";
  return `${key}:${sort?.direction ?? "asc"}`;
}

/** The stable key of an added source row. */
export function addedSourceKey(row: Pick<CtemAddedSource, "provider" | "integration_id">): string {
  return `${row.provider}:${row.integration_id}`;
}

/** The provider a route's source key names (`provider:kind`, `provider:kind:name`, `webhook:webhook:<id>`). */
export function routeProvider(sourceKey: string): string {
  const at = sourceKey.indexOf(":");
  return at < 0 ? sourceKey : sourceKey.slice(0, at);
}

/** Whether *route* carries signals of the added *source*: its provider, and its integration or every integration. */
export function routeCarries(route: CtemRouteRef, source: Pick<CtemAddedSource, "provider" | "integration_id">): boolean {
  if (routeProvider(route.source_key) !== source.provider) return false;
  if (source.provider === "webhook") return route.source_key === `webhook:webhook:${source.integration_id}`;
  return route.integration_id === "" || route.integration_id === source.integration_id;
}

/** The added sources routed to *pathId* (the path page's list): the API names the paths each one feeds. */
export function sourcesOfPath<T extends Pick<CtemAddedSource, "paths">>(sources: readonly T[], pathId: string): T[] {
  return sources.filter((s) => s.paths.includes(pathId));
}

/** The providers whose source needs no integration: XTM One's own records (backend `NO_INTEGRATION_PROVIDERS`). */
const NO_INTEGRATION_PROVIDERS: ReadonlySet<string> = new Set(["xtm_one"]);

/** One row of what feeds a path: an added source, or an integration the path's status reads as feeding it. */
export type PathFeed = CtemAddedSource & {
  /** XTM One's own pass (a source with no integration): built in, never counted as an integration nor removed. */
  builtIn: boolean;
  /** It feeds the path through a webhook listener that waits for its webhook (the path's status reads Not set up). */
  waiting: boolean;
  /** It feeds the path through a source that is on with no organization monitored yet: nothing to read (#7504). */
  noOrganization?: boolean;
  /** An administrator took its source (or this integration) off the path in the path settings: Not used here. */
  excluded?: boolean;
};

/**
 * The state of a row of the path page: an added source's state, Waiting for webhook when its listener waits, or Not
 * used here when the path settings take it off the path (B2 of UX round 1 on #4760: the two tables of one page agree).
 */
export type PathFeedState = AddedSourceState | "waiting" | "excluded";

/** @i18n-keys */
export const PATH_FEED_STATE_LABEL = {
  reading: "Reading signals",
  waiting: "Waiting for webhook",
  no_organization: "No organization monitored",
  excluded: "Not used here",
  paused: "Paused",
  error: "Error",
  not_connected: "Not connected",
  pass_not_set_up: "Pass not set up",
  unrouted: "Feeds no path",
} as const satisfies Record<PathFeedState, string>;

/**
 * A path page row's state (B3 of UX round 2 on #4753): the row reads the same webhook listener check as the path's
 * status, so a path whose header says Not set up never lists its integrations as Reading signals.
 */
export function pathFeedState(feed: Pick<PathFeed, "paused" | "status" | "state" | "waiting" | "noOrganization" | "excluded">): PathFeedState {
  const state = addedSourceState(feed);
  // A row of the path page feeds this path: the source-wide "feeds no path" never applies to it.
  if (state !== "reading" && state !== "unrouted" && state !== "pass_not_set_up" && state !== "no_organization") return state;
  if (feed.excluded) return "excluded";
  // A pass that does not run on the source records nothing on any path (B2 of UX round 3 on #4760).
  if (state === "pass_not_set_up") return state;
  if (feed.waiting) return "waiting";
  return feed.noOrganization || state === "no_organization" ? "no_organization" : "reading";
}

/**
 * What really feeds *path*, from the data its status reads (B2 of UX round 1 on #4753): every integration a bound,
 * not excluded source of `path.sources` uses, merged with the added sources routed to the path (their row wins, it
 * carries the findings and the state). A source with no integration is the built-in pass. The count, the list and the
 * status of a path read this one model, so they never disagree on one row.
 */
export function feedsOfPath(path: Pick<CtemSignalPath, "id" | "sources">, added: readonly CtemAddedSource[]): PathFeed[] {
  const out = new Map<string, PathFeed>();
  // The integrations a waiting webhook listener uses: the ones the path's status demotes to Not set up (B3).
  const waiting = new Set<string>();
  const noOrganization = new Set<string>();
  for (const src of path.sources ?? []) {
    const held = listenerWaitsForWebhook(src) ? waiting : src.no_organization_monitored ? noOrganization : null;
    for (const i of src.integrations ?? []) if (held && i.used) held.add(addedSourceKey({ provider: src.provider, integration_id: i.id }));
  }
  // What the path settings take off the path (B2 of UX round 1 on #4760): a provider whose every source here is
  // excluded, or an integration no source of its provider uses here while another one is.
  const byProvider = new Map<string, NonNullable<CtemSignalPath["sources"]>>();
  for (const src of path.sources ?? []) byProvider.set(src.provider, [...(byProvider.get(src.provider) ?? []), src]);
  const isExcluded = (provider: string, integrationId: string): boolean => {
    const own = byProvider.get(provider);
    if (!own || own.length === 0) return false;
    if (own.every((s) => s.excluded)) return true;
    const listed = own.flatMap((s) => (s.excluded ? [] : (s.integrations ?? [])).filter((i) => i.id === integrationId));
    return listed.length > 0 && listed.every((i) => !i.used);
  };
  for (const row of sourcesOfPath(added, path.id)) {
    const key = addedSourceKey(row);
    out.set(key, { ...row, builtIn: !row.integration_id, waiting: waiting.has(key), noOrganization: noOrganization.has(key), excluded: isExcluded(row.provider, row.integration_id) });
  }
  for (const src of path.sources ?? []) {
    if (!src.bound || src.excluded) continue;
    const integrations = (src.integrations ?? []).filter((i) => i.used);
    // A source with no integration used here feeds nothing (B1 of UX round 3 on #4760): only a provider that needs no
    // integration (XTM One's own pass) is the built-in row, never a phantom row of an integration taken off.
    if (integrations.length === 0 && !NO_INTEGRATION_PROVIDERS.has(src.provider)) continue;
    const refs = integrations.length > 0 ? integrations.map((i) => ({ id: i.id, name: i.name, status: i.status, last: i.last_delivery_at })) : [{ id: "", name: "", status: "", last: null }];
    for (const ref of refs) {
      const key = addedSourceKey({ provider: src.provider, integration_id: ref.id });
      if (out.has(key)) continue;
      out.set(key, {
        provider: src.provider,
        integration_id: ref.id,
        name: ref.name || src.provider,
        status: ref.status,
        paused: false,
        state: ref.status === "error" ? "error" : ref.status && ref.status !== "connected" && ref.status !== "active" ? "not_connected" : "reading",
        kinds: [],
        // The path's own count of the source is a count of signals (#5598: it read as findings before), when the source
        // reads one integration (else not split per integration); a source not added has no findings figure.
        signals_30d: refs.length === 1 ? (src.count_30d ?? 0) : 0,
        last_signal_at: (refs.length === 1 ? src.last_signal_at : null) ?? ref.last ?? null,
        findings_30d: 0,
        last_seen_at: null,
        origin: "path",
        created_by: null,
        created_at: null,
        paths: [path.id],
        builtIn: !ref.id,
        waiting: waiting.has(key),
        noOrganization: noOrganization.has(key),
      });
    }
  }
  return [...out.values()];
}

/** The integrations of a path's feeds: the built-in pass is not one. */
export function integrationFeeds<T extends { builtIn: boolean }>(feeds: readonly T[]): T[] {
  return feeds.filter((f) => !f.builtIn);
}

/**
 * The added sources the path page's picker offers for *pathId*: not feeding it yet (*fed*: the keys of its feeds, or
 * the source's own routes when absent), and of a provider the catalog says can feed it; the ones whose provider feeds
 * it by default first, then by name.
 */
export function pickableForPath<T extends Pick<CtemAddedSource, "provider" | "integration_id" | "paths" | "name">>(
  sources: readonly T[],
  catalog: readonly CtemCatalogProvider[],
  pathId: string,
  fed?: ReadonlySet<string>,
): { source: T; suggested: boolean }[] {
  const byProvider = new Map(catalog.map((p) => [p.provider, p]));
  const out: { source: T; suggested: boolean }[] = [];
  for (const source of sources) {
    const provider = byProvider.get(source.provider);
    if (!provider || !provider.paths.includes(pathId) || source.paths.includes(pathId) || fed?.has(addedSourceKey(source))) continue;
    out.push({ source, suggested: suggestedPaths(provider).includes(pathId) });
  }
  return out.sort((a, b) => Number(b.suggested) - Number(a.suggested) || a.source.name.localeCompare(b.source.name));
}

/**
 * The route writes that stop *source* feeding *pathId*: its own routes there are removed; a route there that covers
 * every integration of its provider is removed too and rewritten for each *sibling* (another added source of that
 * provider still routed to the path), so removing one integration never stops the others.
 */
export function removeFromPathChanges(
  pathId: string,
  source: Pick<CtemAddedSource, "provider" | "integration_id">,
  routes: readonly CtemRouteRef[],
  siblings: readonly Pick<CtemAddedSource, "provider" | "integration_id">[],
): { remove: CtemRouteRef[]; add: CtemRouteRef[] } {
  const remove: CtemRouteRef[] = [];
  const add: CtemRouteRef[] = [];
  const others = siblings.filter((s) => s.provider === source.provider && s.integration_id !== source.integration_id);
  for (const r of routes) {
    if (r.trigger_path !== pathId || !routeCarries(r, source)) continue;
    remove.push({ trigger_path: r.trigger_path, source_key: r.source_key, integration_id: r.integration_id });
    if (r.integration_id === "" && source.integration_id !== "") {
      for (const s of others) add.push({ trigger_path: pathId, source_key: r.source_key, integration_id: s.integration_id });
    }
  }
  return { remove, add };
}

/** Parse an added source row key back into its reference. */
export function sourceRefOfKey(key: string): CtemSourceRef {
  const at = key.indexOf(":");
  return at < 0 ? { provider: key, integration_id: "" } : { provider: key.slice(0, at), integration_id: key.slice(at + 1) };
}
