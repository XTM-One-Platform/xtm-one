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

export function addedSourceState(row: Pick<CtemAddedSource, "paused" | "status">): AddedSourceState {
  if (row.paused) return "paused";
  if (row.status === "error") return "error";
  if (row.status && row.status !== "connected" && row.status !== "active") return "not_connected";
  return "reading";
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
