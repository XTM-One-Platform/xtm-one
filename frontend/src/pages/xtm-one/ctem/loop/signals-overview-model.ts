// SPDX-License-Identifier: Apache-2.0

/**
 * The rules of the Overview tab and the matrix view of the signals configuration (#4686 slice 3c, dashboard of
 * #4786). Pure, so they are unit-tested: what needs action, the figures of the number tiles, the signals per day by
 * lens, the busiest sources and trigger paths, and which routes a matrix checkbox reads and writes. Counts are plain
 * counts, never N/N.
 */
import type {
  CtemAddedSource,
  CtemCatalogProvider,
  CtemRouteRef,
  CtemSignalCountRow,
  CtemSignalPath,
  ExposureFindingDayRow,
} from "@/hooks/api/useCtemSignalsApi";
import { sourceKeys } from "@/components/ui/source-badge";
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
  /** Destinations switched on whose last push failed. */
  destinationsFailing: number;
}

/** A path no source feeds: no source of it is bound on this platform. */
export function pathHasNoSource(path: Pick<CtemSignalPath, "sources">): boolean {
  return !(path.sources ?? []).some((s) => s.bound && !s.excluded);
}

export function needsAction(paths: readonly CtemSignalPath[], sourcesInError: number, destinationsFailing = 0): NeedsAction {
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
    destinationsFailing,
  };
}

/** Nothing needs action: the Overview then shows no banner at all. */
export function nothingNeedsAction(n: NeedsAction): boolean {
  return n.sourcesInError === 0 && n.webhooksWaiting === 0 && n.pathsWithoutSource.length === 0 && n.destinationsFailing === 0;
}

/** The added sources by what they do now: reading, waiting (not connected, pass not set up, no organization monitored, no path), in error, paused. */
export interface SourceStateCounts {
  reading: number;
  waiting: number;
  error: number;
  paused: number;
}

export function sourceStateCounts(sources: readonly Pick<CtemAddedSource, "state">[]): SourceStateCounts {
  const out: SourceStateCounts = { reading: 0, waiting: 0, error: 0, paused: 0 };
  for (const s of sources) {
    if (s.state === "reading") out.reading += 1;
    else if (s.state === "error") out.error += 1;
    else if (s.state === "paused") out.paused += 1;
    else out.waiting += 1;
  }
  return out;
}

/** The findings the added sources kept in the last 30 days: the sum of their intake counts. */
export function findingsKept(sources: readonly Pick<CtemAddedSource, "findings_30d">[]): number {
  return sources.reduce((sum, s) => sum + (s.findings_30d ?? 0), 0);
}

/** The trigger paths fed by at least one source, and the ones no source feeds. */
export function pathsFed(paths: readonly Pick<CtemSignalPath, "sources">[]): { fed: number; unfed: number } {
  const unfed = paths.filter(pathHasNoSource).length;
  return { fed: paths.length - unfed, unfed };
}

/** The lenses a signal is seen through, in the order the chart stacks them. */
export const OVERVIEW_LENSES = ["inside", "outside", "world"] as const;
type OverviewLens = (typeof OVERVIEW_LENSES)[number];

/** One day of the signals chart: its UTC date (YYYY-MM-DD) and the signals of each lens. */
export type DayRow = { date: string } & Record<OverviewLens, number>;

const DAY_MS = 24 * 3600 * 1000;

/** The UTC midnight `days` before the day of `now` (0: today's). */
export function utcDayStart(now: number, days = 0): number {
  const d = new Date(now);
  return Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate()) - days * DAY_MS;
}

/**
 * The signals per day by lens over the last `days` days, today included, every day present (0 when none), from the
 * rows of `/ctem-signals/counts?group_by=recorded_day&group_by=lens`; `previous` sums the `days` days before, for the
 * tile's delta. A row of no lens or of a lens outside the three is counted under World, never dropped.
 */
export function signalsByDay(rows: readonly CtemSignalCountRow[], now: number, days = 30): { days: DayRow[]; current: number; previous: number } {
  const first = utcDayStart(now, days - 1);
  const out: DayRow[] = [];
  const index = new Map<string, DayRow>();
  for (let i = 0; i < days; i += 1) {
    const date = new Date(first + i * DAY_MS).toISOString().slice(0, 10);
    const row: DayRow = { date, inside: 0, outside: 0, world: 0 };
    out.push(row);
    index.set(date, row);
  }
  const previousStart = first - days * DAY_MS;
  let current = 0;
  let previous = 0;
  for (const r of rows) {
    const day = r.recorded_day ? Date.parse(r.recorded_day) : Number.NaN;
    if (Number.isNaN(day)) continue;
    const row = index.get(new Date(day).toISOString().slice(0, 10));
    if (row) {
      const lens = (OVERVIEW_LENSES as readonly string[]).includes(r.lens ?? "") ? (r.lens as OverviewLens) : "world";
      row[lens] += r.count;
      current += r.count;
    } else if (day >= previousStart && day < first) {
      previous += r.count;
    }
  }
  return { days: out, current, previous };
}

/** The total of each day, for the tile's sparkline. */
export function dayTotals(days: readonly DayRow[]): number[] {
  return days.map((d) => d.inside + d.outside + d.world);
}

/** The kinds of finding, in the order the findings chart stacks them (#5598). */
export const OVERVIEW_FINDING_KINDS = ["vulnerability", "code_flaw", "secret", "misconfiguration", "exposure"] as const;
type OverviewFindingKind = (typeof OVERVIEW_FINDING_KINDS)[number];

/** One day of the findings chart: its UTC date and the findings first seen that day, by kind. */
export type FindingDayRow = { date: string } & Record<OverviewFindingKind, number>;

/**
 * The findings first seen per day by kind over the last `days` days (#5598), the same days as {@link signalsByDay},
 * from the rows of `/exposure-findings/by-day`; `previous` sums the `days` days before. A row of a kind outside the
 * five counts under Exposure, never dropped. `closed` counts the findings first seen in the window and no longer open
 * (#5698), for the findings tile's context: first seen and closed reconcile with its open value.
 */
export function findingsByDay(
  rows: readonly ExposureFindingDayRow[],
  now: number,
  days = 30,
): { days: FindingDayRow[]; current: number; previous: number; closed: number } {
  const first = utcDayStart(now, days - 1);
  const out: FindingDayRow[] = [];
  const index = new Map<string, FindingDayRow>();
  for (let i = 0; i < days; i += 1) {
    const date = new Date(first + i * DAY_MS).toISOString().slice(0, 10);
    const row: FindingDayRow = { date, vulnerability: 0, code_flaw: 0, secret: 0, misconfiguration: 0, exposure: 0 };
    out.push(row);
    index.set(date, row);
  }
  const previousStart = first - days * DAY_MS;
  let current = 0;
  let previous = 0;
  let closed = 0;
  for (const r of rows) {
    const day = r.day ? Date.parse(r.day) : Number.NaN;
    if (Number.isNaN(day)) continue;
    const row = index.get(new Date(day).toISOString().slice(0, 10));
    if (row) {
      const kind = (OVERVIEW_FINDING_KINDS as readonly string[]).includes(r.kind) ? (r.kind as OverviewFindingKind) : "exposure";
      row[kind] += r.count;
      current += r.count;
      closed += r.closed ?? 0;
    } else if (day >= previousStart && day < first) {
      previous += r.count;
    }
  }
  return { days: out, current, previous, closed };
}

/** The total of each day of the findings chart, for the findings tile's sparkline. */
export function findingDayTotals(days: readonly FindingDayRow[]): number[] {
  return days.map((d) => OVERVIEW_FINDING_KINDS.reduce((sum, k) => sum + d[k], 0));
}

/**
 * The open findings of 30 days per source provider (#5598): the sum of the Sources table's Findings (30 days) per
 * provider, so the Top sources panel, the tile and the table read the same figures.
 */
export function findingsBySource(sources: readonly Pick<CtemAddedSource, "provider" | "findings_30d">[]): Map<string, number> {
  const out = new Map<string, number>();
  for (const s of sources) {
    const provider = s.provider.toLowerCase();
    out.set(provider, (out.get(provider) ?? 0) + (s.findings_30d ?? 0));
  }
  return out;
}

/** One row of a top list: what it names, its count, and the page it opens. */
export interface TopEntry {
  key: string;
  label: string;
  count: number;
  href: string;
}

/** The busiest entries first (ties by label), the ones at 0 left out, `limit` kept. */
export function topEntries(entries: readonly TopEntry[], limit = 5): TopEntry[] {
  return entries
    .filter((e) => e.count > 0)
    .sort((a, b) => b.count - a.count || a.label.localeCompare(b.label))
    .slice(0, limit);
}

/**
 * The signals of 30 days per source provider, from the rows of `/ctem-signals/counts?group_by=source`. A signal several
 * providers saw counts for each of them (#6855), as on the Sources table, so the figures can add up to more than the
 * signals tile, which counts it once.
 */
export function signalsBySource(rows: readonly CtemSignalCountRow[]): Map<string, number> {
  const out = new Map<string, number>();
  for (const r of rows) {
    // An older API names no `providers`: the stored source is split here.
    for (const name of r.providers ?? sourceKeys(r.source ?? "")) {
      const provider = name.toLowerCase();
      if (provider) out.set(provider, (out.get(provider) ?? 0) + r.count);
    }
  }
  return out;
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
