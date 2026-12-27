// SPDX-License-Identifier: Apache-2.0
// The signals configuration Overview as a small dashboard (#4786): no flow, a banner only when something needs action,
// five number tiles, the signals per day by lens, the busiest sources and trigger paths; the first-run state unchanged.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { api } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";
import type { CtemAddedSource, CtemSignalPath } from "@/hooks/api/useCtemSignalsApi";
import { SignalsOverviewTab } from "./SignalsOverviewTab";
import { Tile } from "../NumberTilesCard";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn(), postForm: vi.fn() },
}));
const auth = vi.hoisted(() => ({ isAdmin: true }));
vi.mock("@/hooks/useAuth", () => ({ useAuth: () => ({ isAdmin: auth.isAdmin, user: null }) }));
vi.mock("@/hooks/api/useIntegrationApi", () => ({ useIntegrations: () => ({ data: [] }) }));

const get = vi.mocked(api.get);

const source = (provider: string, integration: string, over: Partial<CtemAddedSource> = {}): CtemAddedSource => ({
  provider,
  integration_id: integration,
  name: provider,
  status: "connected",
  paused: false,
  state: "reading",
  kinds: [],
  findings_30d: 0,
  last_seen_at: null,
  origin: "person",
  created_by: null,
  created_at: null,
  paths: [],
  ...over,
});

const fedPath = (id: string, count: number): CtemSignalPath =>
  ({
    id,
    label: id,
    default_lens: "inside",
    listener: true,
    counts: {},
    total: count,
    configured: true,
    count_30d: count,
    sources: [{ provider: "github", kind: "listener", event: "", bound: true }],
  }) as CtemSignalPath;

let findingRows: (day: string) => unknown[] = () => [];
let signalsToday = 5;
let sourceCounts: { total: number; rows: unknown[] } = { total: 5, rows: [{ source: "github", count: 5 }] };

function serve(sources: CtemAddedSource[], paths: CtemSignalPath[], destinations: unknown[] = []) {
  const today = new Date();
  const day = new Date(Date.UTC(today.getUTCFullYear(), today.getUTCMonth(), today.getUTCDate())).toISOString();
  get.mockImplementation(async (raw: unknown) => {
    const url = typeof raw === "string" ? raw : "";
    if (url.startsWith("/ctem-signals/added-sources?")) return { total: sources.length, offset: 0, limit: 200, sources };
    if (url === "/ctem-signals/paths") return { paths };
    if (url === "/exposure-findings/destinations") return { destinations };
    if (url.includes("group_by=recorded_day")) return { total: signalsToday, group_by: ["recorded_day", "lens"], rows: [{ recorded_day: day, lens: "inside", count: signalsToday }] };
    if (url.includes("group_by=source")) return { ...sourceCounts, group_by: ["source"] };
    if (url.startsWith("/exposure-findings/by-day")) return { rows: findingRows(day) };
    return {};
  });
}

function renderTab() {
  return renderWithProviders(
    <MemoryRouter>
      <SignalsOverviewTab />
    </MemoryRouter>,
  );
}

describe("signals configuration Overview dashboard (#4786)", () => {
  beforeEach(() => {
    get.mockReset();
    auth.isAdmin = true;
    findingRows = () => [];
    signalsToday = 5;
    sourceCounts = { total: 5, rows: [{ source: "github", count: 5 }] };
  });

  it("draws the findings tile as one measure: open now, first seen and closed, no delta over the value (#5698)", async () => {
    // A young platform: 7 first seen in the window, 3 of them closed, nothing before; 4 open on the Sources table.
    findingRows = (day) => [{ day, kind: "vulnerability", provider: "github", count: 7, closed: 3 }];
    serve([source("github", "gh-1", { findings_30d: 4 })], [fedPath("new_vulnerability", 5)]);
    renderTab();
    const tile = await screen.findByTestId("ctem-number-tile-overview-findings");
    expect(screen.getByTestId("ctem-number-tile-overview-findings-value").textContent).toBe("4");
    expect(screen.queryByTestId("ctem-number-tile-overview-findings-delta")).toBeNull();
    await waitFor(() => expect(tile.textContent).toContain("open now, 7 first seen, 3 of them closed"));
    // UX B1 (#5701 round 1): the closed count ends the context line, which wraps instead of being cut in fr, es or ja.
    const context = screen.getByTestId("ctem-number-tile-overview-findings-context");
    expect(context.textContent).toMatch(/3 of them closed$/);
    expect(context.dataset.wraps).toBe("true");
    expect(screen.getByTestId("ctem-number-tile-overview-signals-context").dataset.wraps).toBeUndefined();
  });

  it("names the whole figure behind a rounded tile, on the value and on its context line (#6876)", async () => {
    findingRows = (day) => [{ day, kind: "vulnerability", provider: "github", count: 2345, closed: 3 }];
    serve([source("github", "gh-1", { findings_30d: 1086 })], [fedPath("new_vulnerability", 5)]);
    renderTab();
    const value = await screen.findByTestId("ctem-number-tile-overview-findings-value");
    expect(value.textContent).toBe("1.1K");
    expect(value.getAttribute("title")).toBe("1,086");
    const context = screen.getByTestId("ctem-number-tile-overview-findings-context");
    await waitFor(() => expect(context.textContent).toContain("2.3K first seen"));
    expect(context.getAttribute("title")).toContain("2,345 first seen");
    // A figure drawn whole names nothing more.
    expect(screen.getByTestId("ctem-number-tile-overview-signals-value").getAttribute("title")).toBeNull();
  });

  it("writes the total under the chart title on the scale of the tile, for signals and for findings (#6876 UX r3 B1)", async () => {
    signalsToday = 133326;
    findingRows = (day) => [{ day, kind: "vulnerability", provider: "github", count: 2345, closed: 3 }];
    serve([source("github", "gh-1", { findings_30d: 4 })], [fedPath("new_vulnerability", 5)]);
    renderTab();
    const signals = await screen.findByText("133K signals recorded");
    expect(signals.dataset.fullText).toBe("133,326 signals recorded");
    fireEvent.click(within(screen.getByTestId("ctem-signals-overview-chart-measure")).getByRole("radio", { name: "Findings" }));
    const findings = await screen.findByText("2.3K new findings");
    expect(findings.dataset.fullText).toBe("2,345 new findings");
  });

  it("keeps the first-run state with no source added", async () => {
    serve([], [fedPath("new_vulnerability", 0)]);
    renderTab();
    expect(await screen.findByTestId("ctem-signals-overview-first-run")).toBeTruthy();
    expect(screen.getByTestId("ctem-signals-overview-add-source")).toBeTruthy();
  });

  it("shows the tiles, the chart and the top lists, and no banner when nothing needs action", async () => {
    serve([source("github", "gh-1", { findings_30d: 4 }), source("aikido", "a1", { state: "paused", findings_30d: 2 })], [fedPath("new_vulnerability", 5), fedPath("code_flaw", 0)]);
    renderTab();
    expect(await screen.findByTestId("ctem-signals-overview-tiles")).toBeTruthy();
    expect(screen.queryByTestId("ctem-signals-overview-needs-action")).toBeNull();
    expect(screen.getByTestId("ctem-number-tile-overview-sources-value").textContent).toBe("2");
    expect(screen.getByTestId("ctem-number-tile-overview-paths-value").textContent).toBe("2");
    expect(screen.getByTestId("ctem-number-tile-overview-findings-value").textContent).toBe("6");
    expect(screen.getByTestId("ctem-number-tile-overview-destinations-value").textContent).toBe("0");
    expect(screen.getByTestId("ctem-number-tile-overview-destinations").textContent).toContain("none on");
    expect(await screen.findByTestId("ctem-signals-overview-chart")).toBeTruthy();
    expect((await screen.findByTestId("ctem-number-tile-overview-signals-value")).textContent).toBe("5");
    expect(screen.getByTestId("ctem-signals-overview-top-paths").textContent).toContain("new_vulnerability");
    expect(screen.getByTestId("ctem-signals-overview-top-paths").textContent).not.toContain("code_flaw");
    expect(screen.getByTestId("ctem-signals-overview-top-sources").textContent).toContain("GitHub");
    expect(screen.queryByText("Coming")).toBeNull();
  });

  it("links a top source with no added source to the signals list filtered on it, over the window (#4786 retest C5)", async () => {
    serve([source("aikido", "a1")], [fedPath("new_vulnerability", 5)]);
    renderTab();
    const top = await screen.findByTestId("ctem-signals-overview-top-sources");
    const row = await within(top).findByRole("link", { name: /GitHub/ });
    const target = new URL(row.getAttribute("href") ?? "", "http://x");
    expect(target.pathname).toBe("/ctem/signals");
    expect(target.searchParams.get("s_f_source")).toBe("github");
    expect(target.searchParams.get("recorded_since")).toBeTruthy();
  });

  it("draws a signal two providers saw on each of their rows, each row with its own link and share (#6855)", async () => {
    // 20 distinct signals: 10 both saw, 5 and 5 one alone; Shodan is added, Censys is not.
    sourceCounts = {
      total: 20,
      rows: [
        { source: "shodan+censys", providers: ["shodan", "censys"], count: 10 },
        { source: "shodan", providers: ["shodan"], count: 5 },
        { source: "censys", providers: ["censys"], count: 5 },
      ],
    };
    serve([source("shodan", "s-1")], [fedPath("new_exposure", 5)]);
    renderTab();
    const top = await screen.findByTestId("ctem-signals-overview-top-sources");
    const first = await within(top).findByRole("link", { name: /Shodan/ });
    const second = within(top).getByRole("link", { name: /Censys/ });
    expect(within(top).queryByRole("link", { name: /Shodan, Censys/ })).toBeNull();
    expect(first.getAttribute("href")).not.toContain("s_f_source");
    expect(new URL(second.getAttribute("href") ?? "", "http://x").searchParams.get("s_f_source")).toBe("censys");
    for (const row of [first, second]) {
      expect(row.textContent).toContain("15");
      expect(row.textContent).toContain("75.0%");
    }
  });

  it("links a top source with one added source to that source's page", async () => {
    serve([source("github", "gh-1")], [fedPath("new_vulnerability", 5)]);
    renderTab();
    const top = await screen.findByTestId("ctem-signals-overview-top-sources");
    const row = await within(top).findByRole("link", { name: /GitHub/ });
    expect(row.getAttribute("href")).not.toContain("/ctem/signals?");
  });

  it("raises the banner for a source in error, an unfed path and a failing destination", async () => {
    const unfed = { ...fedPath("code_flaw", 0), sources: [] } as CtemSignalPath;
    serve(
      [source("github", "gh-1", { state: "error" })],
      [fedPath("new_vulnerability", 1), unfed],
      [{ sync_id: "s1", destination: "opencti", enabled: true, state: "error", last_run_at: null, last_success_at: null }],
    );
    renderTab();
    expect(await screen.findByTestId("ctem-signals-overview-needs-action")).toBeTruthy();
    expect(screen.getByTestId("ctem-signals-overview-sources-error")).toBeTruthy();
    expect(screen.getByTestId("ctem-signals-overview-paths-unfed")).toBeTruthy();
    expect(await screen.findByTestId("ctem-signals-overview-destinations-failing")).toBeTruthy();
  });

  it("shows a CTEM viewer no administrator action: no banner, no add, no setup instruction (#5130 UX r1 B1)", async () => {
    auth.isAdmin = false;
    const unfed = { ...fedPath("code_flaw", 0), sources: [] } as CtemSignalPath;
    serve([source("github", "gh-1", { state: "error" })], [fedPath("new_vulnerability", 1), unfed]);
    renderTab();
    expect(await screen.findByTestId("ctem-signals-overview-tiles")).toBeTruthy();
    expect(screen.queryByTestId("ctem-signals-overview-needs-action")).toBeNull();
    expect(screen.queryByRole("link", { name: "Review" })).toBeNull();
  });

  it("ties each tile definition to its link and keeps the switch with View all (#5598 UX r1 B2, B3)", async () => {
    serve([source("github", "gh-1", { findings_30d: 4 })], [fedPath("new_vulnerability", 5)]);
    renderTab();
    for (const id of ["overview-signals", "overview-findings"]) {
      const tile = await screen.findByTestId(`ctem-number-tile-${id}`);
      const described = tile.getAttribute("aria-describedby");
      expect(described).toBeTruthy();
      expect(document.getElementById(described!)?.textContent).toBe(screen.getByTestId(`ctem-number-tile-${id}-definition`).textContent);
    }
    expect(screen.getByTestId("ctem-number-tile-overview-sources").getAttribute("aria-describedby")).toBeNull();
    const actions = screen.getByTestId("ctem-signals-overview-top-sources-actions");
    expect(within(actions).getByTestId("ctem-signals-overview-top-sources-measure")).toBeTruthy();
    expect(within(actions).getByTestId("ctem-signals-overview-top-sources-view-all")).toBeTruthy();
    expect(screen.getByTestId("ctem-signals-overview-top-paths-actions")).toBeTruthy();
  });

  it("draws a delta of 1,000 or more compact, the exact figure read aloud (#5598 UX r1 B1)", () => {
    renderWithProviders(
      <MemoryRouter>
        <Tile id="t-big" title="Findings" value="144K" context="x" delta={26598} href="/" />
        <Tile id="t-small" title="Findings" value="4" context="x" delta={-12} href="/" />
      </MemoryRouter>,
    );
    const big = screen.getByTestId("ctem-number-tile-t-big-delta");
    expect(big.textContent).toBe("+26.6K");
    expect(big.getAttribute("aria-label")).toBe("+26,598 against the period before");
    const small = screen.getByTestId("ctem-number-tile-t-small-delta");
    expect(small.textContent).toBe("-12");
    expect(small.getAttribute("aria-label")).toBe("-12 against the period before");
  });

  it("tells a CTEM viewer with no source only that none is added", async () => {
    auth.isAdmin = false;
    serve([], [fedPath("new_vulnerability", 0)]);
    renderTab();
    const card = await screen.findByTestId("ctem-signals-overview-first-run");
    expect(card.textContent).toContain("No signal source added yet.");
    expect(card.textContent).not.toContain("Add the integrations");
    expect(screen.queryByTestId("ctem-signals-overview-add-source")).toBeNull();
  });
});
