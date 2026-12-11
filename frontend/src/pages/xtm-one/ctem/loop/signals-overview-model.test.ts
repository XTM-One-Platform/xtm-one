// SPDX-License-Identifier: Apache-2.0
import { describe, expect, it } from "vitest";
import type { CtemAddedSource, CtemCatalogProvider, CtemSignalPath } from "@/hooks/api/useCtemSignalsApi";
import { flowPaths, flowSources, matrixRoutable, matrixRouted, matrixToggle, needsAction, nothingNeedsAction, pathHasNoSource } from "./signals-overview-model";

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

  it("orders the 30-day flow by count, keeps the busiest sources and sums the rest", () => {
    const rows = [added("a", "1", { findings_30d: 3 }), added("b", "2", { findings_30d: 9 }), added("c", "3", { findings_30d: 0 }), added("d", "4", { findings_30d: 1 })];
    const flow = flowSources(rows, (r) => r.provider, 2);
    expect(flow.shown.map((e) => e.label)).toEqual(["b", "a"]);
    expect(flow.others).toBe(1);
    expect(flowPaths([path("x", { count_30d: 0 }), path("y", { count_30d: 5 })], (p) => p.id).map((e) => [e.key, e.count])).toEqual([
      ["y", 5],
      ["x", 0],
    ]);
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
