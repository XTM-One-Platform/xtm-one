// SPDX-License-Identifier: Apache-2.0
import { describe, expect, it } from "vitest";
import type { CtemAddedSource, CtemCatalogProvider, CtemSignalPath } from "@/hooks/api/useCtemSignalsApi";
import {
  dayTotals,
  findingsByDay,
  findingsKept,
  matrixRoutable,
  matrixRouted,
  matrixToggle,
  needsAction,
  nothingNeedsAction,
  pathHasNoSource,
  pathsFed,
  signalsByDay,
  signalsBySource,
  sourceStateCounts,
  topEntries,
  utcDayStart,
} from "./signals-overview-model";

const path = (id: string, over: Partial<CtemSignalPath> = {}): CtemSignalPath =>
  ({ id, label: id, default_lens: "inside", listener: true, counts: {}, total: 0, configured: true, sources: [], ...over }) as CtemSignalPath;

const added = (provider: string, integration_id: string, over: Partial<CtemAddedSource> = {}): CtemAddedSource =>
  ({ provider, integration_id, name: integration_id || provider, status: "connected", paused: false, created_at: null, paths: [], ...over }) as CtemAddedSource;

const GITHUB: CtemCatalogProvider = {
  provider: "github",
  needs_integration: true,
  kinds: ["vulnerability"],
  paths: ["new_vulnerability", "code_flaw"],
  sources: [{ source_key: "github:listener", kind: "vulnerability", paths: ["new_vulnerability", "code_flaw"], suggested_paths: ["new_vulnerability"] }],
};

describe("signals overview (#4686 slice 3c)", () => {
  it("lists what needs action: paths no source feeds, sources in error", () => {
    const fed = path("new_vulnerability", { sources: [{ provider: "github", kind: "listener", event: "", bound: true }] });
    const unfed = path("code_flaw", { sources: [{ provider: "github", kind: "listener", event: "", bound: false }] });
    expect(pathHasNoSource(fed)).toBe(false);
    expect(pathHasNoSource(unfed)).toBe(true);
    const n = needsAction([fed, unfed], 2);
    expect(n.pathsWithoutSource).toEqual(["code_flaw"]);
    expect(n.sourcesInError).toBe(2);
    expect(nothingNeedsAction(n)).toBe(false);
    expect(nothingNeedsAction(needsAction([fed], 0))).toBe(true);
  });

  it("counts a failing destination as an action (#4786)", () => {
    const fed = path("new_vulnerability", { sources: [{ provider: "github", kind: "listener", event: "", bound: true }] });
    const n = needsAction([fed], 0, 1);
    expect(n.destinationsFailing).toBe(1);
    expect(nothingNeedsAction(n)).toBe(false);
  });

  it("sums the tiles: sources by state, findings kept, paths fed (#4786)", () => {
    const rows = [
      added("a", "1", { state: "reading", findings_30d: 3 }),
      added("b", "2", { state: "error", findings_30d: 9 }),
      added("c", "3", { state: "paused" }),
      added("d", "4", { state: "unrouted" }),
      added("e", "5", { state: "not_connected" }),
      added("f", "6", { state: "no_organization" }),
    ];
    expect(sourceStateCounts(rows)).toEqual({ reading: 1, waiting: 3, error: 1, paused: 1 });
    expect(findingsKept(rows)).toBe(12);
    const fed = path("x", { sources: [{ provider: "github", kind: "listener", event: "", bound: true }] });
    expect(pathsFed([fed, path("y"), path("z")])).toEqual({ fed: 1, unfed: 2 });
  });

  it("reconciles the findings tile: open now, first seen, closed, never a delta over the value (#5698)", () => {
    const NOW = Date.parse("2026-12-15T10:00:00Z");
    // A young platform: nothing in the 30 days before, 232 first seen, 14 of them closed since.
    const day = findingsByDay(
      [
        { day: "2026-12-14T00:00:00+00:00", kind: "vulnerability", provider: "defender", count: 229, closed: 14 },
        // First seen with no integration: counted as first seen though the open value (by integration) leaves it out.
        { day: "2026-12-13T00:00:00+00:00", kind: "secret", provider: "x", count: 3, closed: 0 },
      ],
      NOW,
    );
    expect(day.previous).toBe(0);
    expect(day.current).toBe(232);
    expect(day.closed).toBe(14);
    // The open value comes from the Sources table: 218 open with an integration.
    const open = findingsKept([added("defender", "d1", { findings_30d: 218 })]);
    expect(day.current - day.closed).toBeGreaterThanOrEqual(open);
    // A row of the window before counts in previous, never in closed; a row from an older backend has no closed.
    const older = findingsByDay([{ day: "2026-11-01T00:00:00+00:00", kind: "vulnerability", provider: "d", count: 5, closed: 5 }, { day: "2026-12-15T00:00:00+00:00", kind: "vulnerability", provider: "d", count: 2 }], NOW);
    expect(older).toMatchObject({ current: 2, previous: 5, closed: 0 });
  });

  it("fills every day of the 30-day window by lens and sums the 30 days before (#4786)", () => {
    const now = Date.parse("2026-12-11T05:00:00Z");
    expect(new Date(utcDayStart(now)).toISOString()).toBe("2026-12-11T00:00:00.000Z");
    const result = signalsByDay(
      [
        { recorded_day: "2026-12-11T00:00:00+00:00", lens: "inside", count: 2 },
        { recorded_day: "2026-12-11T00:00:00+00:00", lens: "world", count: 1 },
        { recorded_day: "2026-11-12T00:00:00+00:00", lens: "outside", count: 4 },
        { recorded_day: "2026-11-12T00:00:00+00:00", lens: null, count: 1 },
        { recorded_day: "2026-11-11T00:00:00+00:00", lens: "inside", count: 7 },
        { recorded_day: "2026-10-01T00:00:00+00:00", lens: "inside", count: 50 },
        { recorded_day: null, lens: "inside", count: 9 },
      ],
      now,
      30,
    );
    expect(result.days).toHaveLength(30);
    expect(result.days[0]).toEqual({ date: "2026-11-12", inside: 0, outside: 4, world: 1 });
    expect(result.days[29]).toEqual({ date: "2026-12-11", inside: 2, outside: 0, world: 1 });
    expect(result.current).toBe(8);
    expect(result.previous).toBe(7);
    expect(dayTotals(result.days).reduce((a, b) => a + b, 0)).toBe(8);
  });

  it("keeps the five busiest entries, drops the ones at 0, and sums the signals per provider (#4786)", () => {
    const e = (key: string, count: number) => ({ key, label: key, count, href: `/${key}` });
    expect(topEntries([e("a", 3), e("b", 9), e("c", 0), e("d", 3), e("f", 1), e("g", 2), e("h", 5)], 5).map((x) => x.key)).toEqual(["b", "h", "a", "d", "g"]);
    const bySource = signalsBySource([
      { source: "github", count: 3 },
      { source: "GitHub", count: 1 },
      { source: null, count: 4 },
    ]);
    expect([...bySource]).toEqual([["github", 4]]);
  });

  it("counts a signal several providers saw for each of them, from the providers the API names (#6855)", () => {
    const bySource = signalsBySource([
      { source: "shodan+censys", providers: ["shodan", "censys"], count: 10 },
      { source: "shodan", providers: ["shodan"], count: 5 },
      { source: "censys", providers: ["censys"], count: 2 },
      { source: "microsoft_defender_tvm", providers: ["defender"], count: 3 },
    ]);
    expect(Object.fromEntries(bySource)).toEqual({ shodan: 15, censys: 12, defender: 3 });
    // An older API names no providers: the stored source is split.
    expect(Object.fromEntries(signalsBySource([{ source: "shodan+censys", count: 10 }, { source: "censys", count: 2 }]))).toEqual({ shodan: 10, censys: 12 });
  });

  it("reads a matrix cell from the row's paths or a stored route, and only where the provider can feed the path", () => {
    const row = added("github", "gh1");
    expect(matrixRoutable(GITHUB, "code_flaw")).toBe(true);
    expect(matrixRoutable(GITHUB, "stale_asset")).toBe(false);
    expect(matrixRoutable(undefined, "code_flaw")).toBe(false);
    expect(matrixRouted(row, "code_flaw", [{ trigger_path: "code_flaw", source_key: "github:listener", integration_id: "gh1" }])).toBe(true);
    expect(matrixRouted(row, "code_flaw", [{ trigger_path: "code_flaw", source_key: "github:listener", integration_id: "" }])).toBe(true);
    expect(matrixRouted(row, "code_flaw", [{ trigger_path: "code_flaw", source_key: "github:listener", integration_id: "gh2" }])).toBe(false);
    expect(matrixRouted({ ...row, paths: ["code_flaw"] }, "code_flaw", [])).toBe(true);
  });

  it("writes the route on tick, and on untick keeps the other integrations of a route that covered them all", () => {
    const row = added("github", "gh1");
    const sibling = added("github", "gh2");
    expect(matrixToggle(row, "code_flaw", true, GITHUB, [], [row, sibling])).toEqual({
      add: [{ trigger_path: "code_flaw", source_key: "github:listener", integration_id: "gh1" }],
      remove: [],
    });
    const wide = [{ trigger_path: "code_flaw", source_key: "github:listener", integration_id: "" }];
    expect(matrixToggle(row, "code_flaw", false, GITHUB, wide, [row, sibling])).toEqual({
      remove: wide,
      add: [{ trigger_path: "code_flaw", source_key: "github:listener", integration_id: "gh2" }],
    });
  });
});
