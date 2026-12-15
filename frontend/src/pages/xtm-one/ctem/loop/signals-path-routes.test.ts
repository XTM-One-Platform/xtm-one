// The path page's route rules (#4686 slice 3): which added sources a path lists and offers, and the route writes that
// remove one integration from a path without stopping the others.

import { describe, expect, it } from "vitest";
import type { CtemAddedSource, CtemCatalogProvider, CtemRouteRef, CtemSignalPath } from "@/hooks/api/useCtemSignalsApi";
import { pathStatus } from "./signal-sources";
import {
  addedSourceState,
  feedsOfPath,
  integrationFeeds,
  pathFeedState,
  pickableForPath,
  removeFromPathChanges,
  routeCarries,
  routeProvider,
  sourcePathState,
  sourcesOfPath,
  usedPaths,
} from "./signals-sources-model";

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

  it("never offers a source that already feeds the path through the path's own data", () => {
    const rows = [src("aikido", "i1", "Prod"), src("aikido", "i2", "Staging")];
    expect(pickableForPath(rows, catalog, "code_flaw", new Set(["aikido:i1"])).map((p) => p.source.name)).toEqual(["Staging"]);
  });
});

// B2 of UX round 1 on #4753: the count, the list and the status of a path read one model.
describe("what feeds a path", () => {
  const added = (provider: string, integration_id: string, name: string, paths: string[]): CtemAddedSource => ({
    provider,
    integration_id,
    name,
    status: integration_id ? "connected" : "",
    paused: false,
    state: "reading",
    kinds: [],
    findings_30d: 3,
    last_seen_at: null,
    origin: "migration",
    created_by: null,
    created_at: null,
    paths,
  });
  const path = (id: string, sources: CtemSignalPath["sources"]): Pick<CtemSignalPath, "id" | "sources"> => ({ id, sources });
  const integration = (id: string, name: string, used = true) => ({ id, name, status: "connected", webhook_secret_set: false, last_delivery_at: null, used });

  it("lists an integration a module source feeds the path through, with no added source", () => {
    const feeds = feedsOfPath(
      path("blind_spot", [{ provider: "opencrq", kind: "sync", event: "e", bound: true, count_30d: 4, integrations: [integration("q1", "Lab sample OpenCRQ"), integration("q2", "Unused", false)] }]),
      [],
    );
    // #5598: the path's own count is a count of signals, never read as findings.
    expect(feeds.map((f) => [f.name, f.builtIn, f.signals_30d, f.findings_30d])).toEqual([["Lab sample OpenCRQ", false, 4, 0]]);
    expect(integrationFeeds(feeds)).toHaveLength(1);
  });

  it("skips a source not bound or excluded, and keeps the added source's own row", () => {
    const feeds = feedsOfPath(
      path("code_flaw", [
        { provider: "aikido", kind: "listener", event: "e", bound: true, integrations: [integration("i1", "Prod from path")] },
        { provider: "tenable", kind: "sync", event: "e", bound: false, integrations: [integration("t1", "Scan")] },
        { provider: "snyk", kind: "sync", event: "e", bound: true, excluded: true, integrations: [integration("s1", "Snyk")] },
      ]),
      [added("aikido", "i1", "Prod", ["code_flaw"])],
    );
    expect(feeds.map((f) => [f.name, f.findings_30d])).toEqual([["Prod", 3]]);
  });

  it("reads XTM One's own pass as built in, never as an integration", () => {
    const feeds = feedsOfPath(path("stale_asset", [{ provider: "xtm_one", kind: "pass", event: "e", bound: true }]), [added("xtm_one", "", "xtm_one", ["stale_asset"])]);
    expect(feeds.map((f) => [f.provider, f.builtIn])).toEqual([["xtm_one", true]]);
    expect(integrationFeeds(feeds)).toEqual([]);
  });

  // B3 of UX round 2 on #4753: the header said Not set up while every row read Reading signals.
  it("reads Waiting for webhook on a row whose listener waits, the state that makes the path Not set up", () => {
    const waitingPath = path("code_flaw", [
      { provider: "aikido", kind: "listener", event: "e", bound: true, integrations: [integration("i1", "Prod"), integration("i2", "Staging")] },
    ]);
    expect(pathStatus({ status: "enabled", sources: waitingPath.sources })).toBe("not_set_up");
    const feeds = feedsOfPath(waitingPath, [added("aikido", "i1", "Prod", ["code_flaw"])]);
    expect(feeds.map((f) => [f.name, pathFeedState(f)])).toEqual([
      ["Prod", "waiting"],
      ["Staging", "waiting"],
    ]);
  });

  it("reads Reading signals once a used integration has its webhook secret, and keeps a paused row paused", () => {
    const signed = { ...integration("i1", "Prod"), webhook_secret_set: true };
    const livePath = path("code_flaw", [{ provider: "aikido", kind: "listener", event: "e", bound: true, integrations: [signed] }]);
    expect(pathStatus({ status: "enabled", sources: livePath.sources })).toBe("enabled");
    expect(feedsOfPath(livePath, []).map(pathFeedState)).toEqual(["reading"]);
    const waitingPath = path("code_flaw", [{ provider: "aikido", kind: "listener", event: "e", bound: true, integrations: [integration("i1", "Prod")] }]);
    const paused = { ...added("aikido", "i1", "Prod", ["code_flaw"]), paused: true, state: "paused" as const };
    expect(feedsOfPath(waitingPath, [paused]).map(pathFeedState)).toEqual(["paused"]);
  });

  // B2 of UX round 1 on #4760: one state for the source badge, the Sources row, the routed table and the settings row.
  it("reads Feeds no path for a source routed nowhere, never Reading signals", () => {
    expect(addedSourceState({ paused: false, status: "connected", paths: [] })).toBe("unrouted");
    expect(addedSourceState({ paused: false, status: "connected", paths: ["code_flaw"] })).toBe("reading");
    expect(addedSourceState({ paused: true, status: "connected", paths: [] })).toBe("paused");
  });

  // B1 of UX round 2 on #4760: the source page, the Sources row and the path page read one state per route.
  it("reads a source excluded on every routed path as Feeds no path, and each excluded path as Not used here", () => {
    const wiz = { paused: false, status: "connected", paths: ["code_flaw", "new_vulnerability"], excluded_paths: ["code_flaw", "new_vulnerability"] };
    expect(usedPaths(wiz)).toEqual([]);
    expect(addedSourceState(wiz)).toBe("unrouted");
    expect(sourcePathState(wiz, "code_flaw")).toBe("excluded");
    const partly = { ...wiz, excluded_paths: ["code_flaw"] };
    expect(usedPaths(partly)).toEqual(["new_vulnerability"]);
    expect(addedSourceState(partly)).toBe("reading");
    expect(sourcePathState(partly, "code_flaw")).toBe("excluded");
    expect(sourcePathState(partly, "new_vulnerability")).toBe("reading");
    expect(sourcePathState({ ...partly, paused: true }, "code_flaw")).toBe("paused");
  });

  it("reads Not used here on a routed row the path settings take off the path, as the settings row does", () => {
    const excludedPath = path("code_flaw", [{ provider: "wiz", kind: "sync", event: "e", bound: false, excluded: true, integrations: [integration("w1", "Wiz")] }]);
    const wiz = added("wiz", "w1", "Wiz", ["code_flaw"]);
    expect(feedsOfPath(excludedPath, [wiz]).map((f) => [f.name, pathFeedState(f)])).toEqual([["Wiz", "excluded"]]);
    const unusedIntegration = path("code_flaw", [{ provider: "wiz", kind: "sync", event: "e", bound: true, integrations: [integration("w1", "Wiz", false), integration("w2", "Wiz 2")] }]);
    expect(feedsOfPath(unusedIntegration, [wiz]).filter((f) => f.integration_id === "w1").map(pathFeedState)).toEqual(["excluded"]);
    const used = path("code_flaw", [{ provider: "wiz", kind: "sync", event: "e", bound: true, integrations: [integration("w1", "Wiz")] }]);
    expect(feedsOfPath(used, [wiz]).map(pathFeedState)).toEqual(["reading"]);
    // An API row of a source routed only here never reads Feeds no path on the path page.
    expect(pathFeedState({ ...wiz, state: "unrouted", waiting: false })).toBe("reading");
  });

  // B1 of UX round 3 on #4760: Wiz taken off left a phantom "Wiz, Built in, Reading signals" row.
  it("lists no built-in row for a source whose every integration is taken off, only for XTM One's own pass", () => {
    const takenOff = path("new_exposure", [{ provider: "wiz", kind: "sync", event: "e", bound: true, integrations: [integration("w1", "Wiz", false)] }]);
    expect(feedsOfPath(takenOff, [])).toEqual([]);
    const none = path("new_exposure", [{ provider: "wiz", kind: "sync", event: "e", bound: true, integrations: [] }]);
    expect(feedsOfPath(none, [])).toEqual([]);
    const own = path("stale_asset", [{ provider: "xtm_one", kind: "pass", event: "e", bound: true }]);
    expect(feedsOfPath(own, []).map((f) => [f.provider, f.builtIn, pathFeedState(f)])).toEqual([["xtm_one", true, "reading"]]);
  });

  // B2 of UX round 3 on #4760: Shodan's pass not set up read Reading signals on the routed row and the source page.
  it("reads Pass not set up on every surface for a source fed by a pass that does not run on it", () => {
    const shodan = { ...added("shodan", "s1", "Shodan", ["surface_drift", "new_exposure"]), state: "pass_not_set_up" as const };
    const offPath = path("surface_drift", [{ provider: "shodan", kind: "pass", event: "e", bound: false, off: true, integrations: [integration("s1", "Shodan")] }]);
    expect(addedSourceState(shodan)).toBe("pass_not_set_up");
    expect(feedsOfPath(offPath, [shodan]).map((f) => [f.name, pathFeedState(f)])).toEqual([["Shodan", "pass_not_set_up"]]);
    expect(sourcePathState(shodan, "surface_drift")).toBe("pass_not_set_up");
    expect(sourcePathState(shodan, "new_exposure")).toBe("pass_not_set_up");
    // A path setting that takes it off still reads Not used here there; a pause still wins.
    expect(sourcePathState({ ...shodan, excluded_paths: ["surface_drift"] }, "surface_drift")).toBe("excluded");
    expect(addedSourceState({ ...shodan, state: undefined, paused: true })).toBe("paused");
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
