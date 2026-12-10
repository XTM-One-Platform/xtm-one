// The path page's route rules (#4686 slice 3): which added sources a path lists and offers, and the route writes that
// remove one integration from a path without stopping the others.

import { describe, expect, it } from "vitest";
import type { CtemCatalogProvider, CtemRouteRef } from "@/hooks/api/useCtemSignalsApi";
import { pickableForPath, removeFromPathChanges, routeCarries, routeProvider, sourcesOfPath } from "./signals-sources-model";

const catalog: CtemCatalogProvider[] = [
  {
    provider: "aikido",
    needs_integration: true,
    kinds: ["code_flaw"],
    paths: ["code_flaw", "credential_leak"],
    sources: [{ source_key: "aikido:listener", kind: "listener", paths: ["code_flaw", "credential_leak"], suggested_paths: ["code_flaw"] }],
  },
  {
    provider: "tenable",
    needs_integration: true,
    kinds: ["vulnerability"],
    paths: ["new_vulnerability"],
    sources: [{ source_key: "tenable:sync", kind: "sync", paths: ["new_vulnerability"], suggested_paths: ["new_vulnerability"] }],
  },
];

const src = (provider: string, integration_id: string, name: string, paths: string[] = []) => ({ provider, integration_id, name, paths });

describe("route keys", () => {
  it("reads the provider of every source key form", () => {
    expect(routeProvider("aikido:listener")).toBe("aikido");
    expect(routeProvider("opencti:listener:leaks")).toBe("opencti");
    expect(routeProvider("webhook:webhook:abc")).toBe("webhook");
  });

  it("carries a source on its own integration, on every integration, and a webhook on its own id only", () => {
    const route = (source_key: string, integration_id: string): CtemRouteRef => ({ trigger_path: "code_flaw", source_key, integration_id });
    expect(routeCarries(route("aikido:listener", "i1"), src("aikido", "i1", "A"))).toBe(true);
    expect(routeCarries(route("aikido:listener", ""), src("aikido", "i1", "A"))).toBe(true);
    expect(routeCarries(route("aikido:listener", "i2"), src("aikido", "i1", "A"))).toBe(false);
    expect(routeCarries(route("tenable:sync", ""), src("aikido", "i1", "A"))).toBe(false);
    expect(routeCarries(route("webhook:webhook:w1", ""), src("webhook", "w1", "W"))).toBe(true);
    expect(routeCarries(route("webhook:webhook:w2", ""), src("webhook", "w1", "W"))).toBe(false);
  });
});

describe("the path page lists", () => {
  it("lists the added sources routed to the path only", () => {
    const rows = [src("aikido", "i1", "Prod", ["code_flaw"]), src("tenable", "t1", "Scan", ["new_vulnerability"])];
    expect(sourcesOfPath(rows, "code_flaw").map((r) => r.name)).toEqual(["Prod"]);
    expect(sourcesOfPath(rows, "blind_spot")).toEqual([]);
  });

  it("offers the compatible sources not routed yet, the suggested ones first, never an incompatible provider", () => {
    const rows = [
      src("aikido", "i1", "Prod", ["code_flaw"]),
      src("aikido", "i2", "Staging"),
      src("tenable", "t1", "Scan"),
    ];
    expect(pickableForPath(rows, catalog, "code_flaw").map((p) => [p.source.name, p.suggested])).toEqual([["Staging", true]]);
    expect(pickableForPath(rows, catalog, "credential_leak").map((p) => [p.source.name, p.suggested])).toEqual([
      ["Prod", false],
      ["Staging", false],
    ]);
    expect(pickableForPath(rows, [], "code_flaw")).toEqual([]);
  });
});

describe("removing one integration from a path", () => {
  it("removes its own route alone", () => {
    const routes: CtemRouteRef[] = [
      { trigger_path: "code_flaw", source_key: "aikido:listener", integration_id: "i1" },
      { trigger_path: "code_flaw", source_key: "aikido:listener", integration_id: "i2" },
      { trigger_path: "credential_leak", source_key: "aikido:listener", integration_id: "i1" },
    ];
    expect(removeFromPathChanges("code_flaw", src("aikido", "i1", "A"), routes, [src("aikido", "i2", "B")])).toEqual({
      remove: [{ trigger_path: "code_flaw", source_key: "aikido:listener", integration_id: "i1" }],
      add: [],
    });
  });

  it("rewrites a route on every integration for each other integration still on the path", () => {
    const routes: CtemRouteRef[] = [{ trigger_path: "code_flaw", source_key: "aikido:listener", integration_id: "" }];
    const siblings = [src("aikido", "i1", "A"), src("aikido", "i2", "B"), src("aikido", "i3", "C"), src("tenable", "t1", "T")];
    expect(removeFromPathChanges("code_flaw", src("aikido", "i1", "A"), routes, siblings)).toEqual({
      remove: [{ trigger_path: "code_flaw", source_key: "aikido:listener", integration_id: "" }],
      add: [
        { trigger_path: "code_flaw", source_key: "aikido:listener", integration_id: "i2" },
        { trigger_path: "code_flaw", source_key: "aikido:listener", integration_id: "i3" },
      ],
    });
  });

  it("removes a provider that takes no integration whole, with nothing to rewrite", () => {
    const routes: CtemRouteRef[] = [{ trigger_path: "stale_asset", source_key: "xtm_one:pass", integration_id: "" }];
    expect(removeFromPathChanges("stale_asset", src("xtm_one", "", "Inventory"), routes, [])).toEqual({ remove: routes, add: [] });
  });
});
