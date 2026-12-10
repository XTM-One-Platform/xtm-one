// SPDX-License-Identifier: Apache-2.0

/**
 * The rules of the Sources tab and the Add source dialog (#4686, S1c refinement of 10 Dec 2026). Pure, so they are
 * unit-tested: which routes adding a source writes, which paths the dialog ticks, how the catalog is searched, the
 * state a row reads and the words a path count reads (a plain count, never N/N).
 */
import type { CtemAddedSource, CtemCatalogProvider, CtemRouteRef, CtemSourceRef } from "@/hooks/api/useCtemSignalsApi";
import { CTEM_PRODUCT_INFO, INTEGRATION_PROVIDER_NAMES } from "@/lib/constants";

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
export type AddedSourceState = "reading" | "paused" | "error" | "not_connected";

/** @i18n-keys */
export const ADDED_SOURCE_STATE_LABEL = {
  reading: "Reading signals",
  paused: "Paused",
  error: "Error",
  not_connected: "Not connected",
} as const satisfies Record<AddedSourceState, string>;

/** The row's state: the API's own (what its State filter matches), else read from its pause and status. */
export function addedSourceState(row: Pick<CtemAddedSource, "paused" | "status"> & { state?: AddedSourceState }): AddedSourceState {
  if (row.state) return row.state;
  if (row.paused) return "paused";
  if (row.status === "error") return "error";
  if (row.status && row.status !== "connected" && row.status !== "active") return "not_connected";
  return "reading";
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

/** The API sort (`key:asc|desc`) of the table's sort; a column the API does not sort reads as the name. */
const SOURCE_SORT_KEYS = ["name", "kinds", "paths", "findings", "last_seen", "state", "created"] as const;
export function sourcesApiSort(sort: { key: string; direction: "asc" | "desc" } | null | undefined): string {
  const key = sort && (SOURCE_SORT_KEYS as readonly string[]).includes(sort.key) ? sort.key : "name";
  return `${key}:${sort?.direction ?? "asc"}`;
}

/** The stable key of an added source row. */
export function addedSourceKey(row: Pick<CtemAddedSource, "provider" | "integration_id">): string {
  return `${row.provider}:${row.integration_id}`;
}

/** Parse an added source row key back into its reference. */
export function sourceRefOfKey(key: string): CtemSourceRef {
  const at = key.indexOf(":");
  return at < 0 ? { provider: key, integration_id: "" } : { provider: key.slice(0, at), integration_id: key.slice(at + 1) };
}
