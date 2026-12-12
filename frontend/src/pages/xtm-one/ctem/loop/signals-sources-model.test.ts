// The rules of the Sources tab and the Add source dialog (#4686).
import { describe, expect, it } from "vitest";
import type { CtemCatalogProvider } from "@/hooks/api/useCtemSignalsApi";
import {
  addedSourceKey,
  addedSourceName,
  addedSourceState,
  addSourceRoutes,
  catalogMatches,
  findingKindLabel,
  findingKindOneLabel,
  sourceRefOfKey,
  sourcesApiSort,
  suggestedPaths,
} from "./signals-sources-model";

const GITHUB: CtemCatalogProvider = {
  provider: "github",
  needs_integration: true,
  kinds: ["code_flaw", "secret"],
  paths: ["code_flaw", "leaked_secret"],
  sources: [
    { source_key: "github:code_scanning", kind: "code_flaw", paths: ["code_flaw"], suggested_paths: ["code_flaw"] },
    { source_key: "github:secret_scanning", kind: "secret", paths: ["leaked_secret"], suggested_paths: [] },
  ],
};

describe("signals sources model", () => {
  // B6 on #4736: a row never reads as a provider key.
  it("names a source with no integration, or named by its key, by the product name", () => {
    const name = (provider: string) => (provider === "xtm_one" ? "XTM One" : provider);
    expect(addedSourceName({ provider: "xtm_one", integration_id: "", name: "xtm_one" }, name)).toBe("XTM One");
    expect(addedSourceName({ provider: "xtm_one", integration_id: "x", name: "xtm_one" }, name)).toBe("XTM One");
    expect(addedSourceName({ provider: "wiz", integration_id: "w1", name: "Wiz prod" }, name)).toBe("Wiz prod");
  });

  // B2 and B3 on #4736: the table's sort reaches the API, and the row shows the state the API filters on.
  it("sends the table sort to the API and falls back to the name", () => {
    expect(sourcesApiSort({ key: "paths", direction: "desc" })).toBe("paths:desc");
    expect(sourcesApiSort({ key: "created", direction: "asc" })).toBe("created:asc");
    expect(sourcesApiSort({ key: "provider", direction: "desc" })).toBe("name:desc");
    expect(sourcesApiSort(null)).toBe("name:asc");
  });

  it("shows the API's state, the one its State filter matches", () => {
    expect(addedSourceState({ paused: false, status: "connected", state: "not_connected" })).toBe("not_connected");
    expect(addedSourceState({ paused: true, status: "" })).toBe("paused");
    expect(findingKindLabel("code_flaw")).toBe("Code flaws");
    expect(findingKindLabel("other")).toBe("other");
    // One finding's kind is singular (UX r1 B2 on #5218).
    expect(findingKindOneLabel("code_flaw")).toBe("Code flaw");
    expect(findingKindOneLabel("misconfiguration")).toBe("Misconfiguration");
    // Its own key, never the asset attribute "Exposure" (ja 公開範囲; UX r2 B2 on #5218).
    expect(findingKindOneLabel("exposure")).toBe("Exposure (finding kind)");
    expect(findingKindOneLabel("other")).toBe("other");
  });

  it("ticks only the paths a source feeds by default", () => {
    expect(suggestedPaths(GITHUB)).toEqual(["code_flaw"]);
  });

  it("writes one route per path, compatible catalog source and integration", () => {
    const sources = [
      { provider: "github", integration_id: "a" },
      { provider: "github", integration_id: "b" },
    ];
    expect(addSourceRoutes(GITHUB, sources, ["code_flaw", "leaked_secret"])).toEqual([
      { trigger_path: "code_flaw", source_key: "github:code_scanning", integration_id: "a" },
      { trigger_path: "code_flaw", source_key: "github:code_scanning", integration_id: "b" },
      { trigger_path: "leaked_secret", source_key: "github:secret_scanning", integration_id: "a" },
      { trigger_path: "leaked_secret", source_key: "github:secret_scanning", integration_id: "b" },
    ]);
    expect(addSourceRoutes(GITHUB, sources, [])).toEqual([]);
  });

  it("searches the catalog on the name and a path, its label included", () => {
    expect(catalogMatches(GITHUB, "", "GitHub")).toBe(true);
    expect(catalogMatches(GITHUB, "hub", "GitHub")).toBe(true);
    expect(catalogMatches(GITHUB, "secret", "GitHub")).toBe(true);
    expect(catalogMatches(GITHUB, "fuite", "GitHub", ["Fuite de secret"])).toBe(true);
    expect(catalogMatches(GITHUB, "shodan", "GitHub")).toBe(false);
  });

  it("reads a paused source as paused whatever its integration says", () => {
    expect(addedSourceState({ paused: true, status: "error" })).toBe("paused");
    expect(addedSourceState({ paused: false, status: "error" })).toBe("error");
    expect(addedSourceState({ paused: false, status: "" })).toBe("reading");
    expect(addedSourceState({ paused: false, status: "connected" })).toBe("reading");
    expect(addedSourceState({ paused: false, status: "pending" })).toBe("not_connected");
  });

  it("round-trips a row key, an integration id holding a colon included", () => {
    expect(sourceRefOfKey(addedSourceKey({ provider: "github", integration_id: "x:y" }))).toEqual({ provider: "github", integration_id: "x:y" });
    expect(sourceRefOfKey(addedSourceKey({ provider: "shodan", integration_id: "" }))).toEqual({ provider: "shodan", integration_id: "" });
  });
});
