// SPDX-License-Identifier: Apache-2.0

/**
 * The rules of the Overview tab and the matrix view of the signals configuration (#4686 slice 3c). Pure, so they are
 * unit-tested: what needs action, the 30-day flow from sources to paths to destinations, and which routes a matrix
 * checkbox reads and writes. Counts are plain counts, never N/N.
 */
import type { CtemAddedSource, CtemCatalogProvider, CtemRouteRef, CtemSignalPath } from "@/hooks/api/useCtemSignalsApi";
import { connectedProviders, sourceState } from "./signal-sources";
import { addSourceRoutes } from "./signals-sources-model";

/** What needs an administrator's action, each a count the Overview lists only when above 0. */
export interface NeedsAction {
  /** Added sources whose integration reads Error. */
  sourcesInError: number;
  /** Webhook listeners connected and waiting for their secret or first delivery. */
  webhooksWaiting: number;
  /** Trigger paths no source records. */
  pathsWithoutSource: string[];
  /** Destinations whose last push failed (none until the destinations ship, #4639 S2 to S4). */
  destinationsFailing: number;
}

/** A path no source feeds: no source of it is bound on this platform. */
export function pathHasNoSource(path: Pick<CtemSignalPath, "sources">): boolean {
  return !(path.sources ?? []).some((s) => s.bound && !s.excluded);
}

export function needsAction(paths: readonly CtemSignalPath[], sourcesInError: number): NeedsAction {
  const connected = connectedProviders(paths);
  const waiting = new Set<string>();
  for (const path of paths) {
    for (const source of path.sources ?? []) {
      if (sourceState(source, connected) === "waiting") waiting.add(source.webhook_id ?? source.key ?? `${source.provider}:${source.kind}`);
    }
  }
  return {
    sourcesInError,
    webhooksWaiting: waiting.size,
    pathsWithoutSource: paths.filter(pathHasNoSource).map((p) => p.id),
    destinationsFailing: 0,
  };
}

/** Nothing needs action. */
export function nothingNeedsAction(n: NeedsAction): boolean {
  return n.sourcesInError === 0 && n.webhooksWaiting === 0 && n.pathsWithoutSource.length === 0 && n.destinationsFailing === 0;
}

/** One step of the 30-day flow: a name and its count, sorted by count then name. */
export interface FlowEntry {
  key: string;
  label: string;
  count: number;
}

/** The sources that recorded a finding in 30 days, busiest first; `limit` keeps the head, the rest folded in `others`. */
export function flowSources(sources: readonly CtemAddedSource[], name: (s: CtemAddedSource) => string, limit = 8): { shown: FlowEntry[]; others: number } {
  const all = sources
    .map((s) => ({ key: `${s.provider}:${s.integration_id}`, label: name(s), count: s.findings_30d ?? 0 }))
    .filter((e) => e.count > 0)
    .sort((a, b) => b.count - a.count || a.label.localeCompare(b.label));
  return { shown: all.slice(0, limit), others: all.slice(limit).reduce((sum, e) => sum + e.count, 0) };
}

/** The trigger paths with their signals of 30 days, busiest first; a path with none is kept at 0. */
export function flowPaths(paths: readonly CtemSignalPath[], label: (p: CtemSignalPath) => string): FlowEntry[] {
  return paths
    .map((p) => ({ key: p.id, label: label(p), count: p.count_30d ?? 0 }))
    .sort((a, b) => b.count - a.count || a.label.localeCompare(b.label));
}

/** A route of this added source on this path: its own integration, or every integration of its provider (""). */
function routeOf(row: Pick<CtemAddedSource, "provider" | "integration_id">, route: CtemRouteRef, path: string): boolean {
  if (route.trigger_path !== path) return false;
  if (route.source_key !== row.provider && !route.source_key.startsWith(`${row.provider}:`)) return false;
  return route.integration_id === row.integration_id || route.integration_id === "";
}

/** The matrix cell: this added source feeds this path (the row's own `paths`, else a stored route). */
export function matrixRouted(row: Pick<CtemAddedSource, "provider" | "integration_id" | "paths">, path: string, routes: readonly CtemRouteRef[]): boolean {
  return row.paths.includes(path) || routes.some((r) => routeOf(row, r, path));
}

/** The provider can feed the path at all: the cell is a checkbox only then. */
export function matrixRoutable(provider: CtemCatalogProvider | undefined, path: string): boolean {
  return !!provider && provider.paths.includes(path);
}

/**
 * The routes a matrix checkbox writes. Ticked: one route per catalog source of the provider that can feed the path, on
 * the row's integration. Unticked: the row's own routes on the path are removed; a route that covers every integration
 * ("") is replaced by one route per other added integration of the provider, so the other rows keep their route.
 */
export function matrixToggle(
  row: Pick<CtemAddedSource, "provider" | "integration_id">,
  path: string,
  next: boolean,
  provider: CtemCatalogProvider,
  routes: readonly CtemRouteRef[],
  siblings: readonly Pick<CtemAddedSource, "provider" | "integration_id">[],
): { add: CtemRouteRef[]; remove: CtemRouteRef[] } {
  if (next) return { add: addSourceRoutes(provider, [row], [path]), remove: [] };
  const remove = routes.filter((r) => routeOf(row, r, path)).map(({ trigger_path, source_key, integration_id }) => ({ trigger_path, source_key, integration_id }));
  const add: CtemRouteRef[] = [];
  const others = siblings.filter((s) => s.provider === row.provider && s.integration_id !== row.integration_id && s.integration_id !== "");
  for (const wide of remove.filter((r) => r.integration_id === "" && row.integration_id !== "")) {
    for (const other of others) {
      if (!routes.some((r) => r.trigger_path === path && r.source_key === wide.source_key && r.integration_id === other.integration_id)) {
        add.push({ trigger_path: path, source_key: wide.source_key, integration_id: other.integration_id });
      }
    }
  }
  return { add, remove };
}
