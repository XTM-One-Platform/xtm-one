// The one asset table of a case page (#6307, #6338): one row per asset with its one state badge, the
// finding panel the badge opens, the other products as sub-lines, the closing line, the "Show assets not
// affected" switch, the ids-only notice and a line per unread source.

import { describe, expect, it } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";
import type { CtemCaseAssetRow, CtemCaseAssetRowState, CtemCaseAssetTable } from "@/hooks/api/useCtemCasesApi";
import { CaseAssetsCard } from "./CaseAssetsCard";
import { ROW_STATE_LABEL, closingCounts, noDataShort, shownAssetRows, stateReason } from "./case-asset-rows";

function draw(table: CtemCaseAssetTable) {
  return renderWithProviders(
    <MemoryRouter>
      <CaseAssetsCard table={table} />
    </MemoryRouter>,
  );
}

const DEFENDER = "microsoft_defender_tvm";

function row(name: string, state: CtemCaseAssetRowState, extra: Partial<CtemCaseAssetRow> = {}): CtemCaseAssetRow {
  const source = state === "exposed" ? "open" : "fixed";
  return {
    key: name,
    name,
    asset_id: `id-${name}`,
    in_inventory: true,
    running_versions: ["Node.js 24.16.0"],
    fixed_version: "24.22.1",
    version_status: state === "fixed" ? "fixed" : "below_fixed",
    sources:
      state === "exposed" || state === "fixed"
        ? [
            {
              provider: DEFENDER,
              state: source,
              last_seen: "2026-12-19T10:00:00Z",
              first_seen: "2026-12-01T08:00:00Z",
              finding_id: `f-${name}`,
              source_link: "https://security.microsoft.com/machines/x",
              product: "Node.js",
              installed_version: "24.16.0",
              fixed_version: "24.22.1",
            },
          ]
        : [],
    last_seen: "2026-12-19T10:00:00Z",
    severity: "critical",
    cvss: 9.8,
    cvss_version: "3.1",
    epss: 0.97,
    kev: true,
    // The backend invariant (ctem_case_asset_table.fold): a settled row (fixed, not affected, accepted) is never affected.
    affected: state !== "not_affected" && state !== "fixed" && state !== "accepted",
    apart_reason: null,
    restricted: false,
    state,
    state_at: "2026-12-19T10:00:00Z",
    other_products: [],
    validated: null,
    ...extra,
  };
}

function table(rows: CtemCaseAssetRow[], extra: Partial<CtemCaseAssetTable> = {}): CtemCaseAssetTable {
  return {
    rows,
    total: rows.length,
    more: 0,
    affected_count: rows.filter((r) => r.affected).length,
    not_affected_count: rows.filter((r) => !r.affected).length,
    ids_only: null,
    sources_unread: [],
    open_at_source: rows.filter((r) => r.state === "exposed" && r.sources.some((s) => s.state === "open")).length,
    ...extra,
  };
}

const provider = (p: string) => (p === DEFENDER ? "Microsoft Defender XDR" : p);

describe("CaseAssetsCard (#6307, #6338)", () => {
  it("draws one state badge per row with its plain label, worst first, and never 'Not read'", () => {
    draw(
      table([
        row("fixed-01", "fixed"),
        row("open-01", "exposed"),
        row("mac-01", "fix_unknown", { running_versions: ["macOS 26.5.2"], fixed_version: null }),
        row("ghost-01", "no_data", { in_inventory: false, asset_id: null, running_versions: [], state_at: null }),
        row("dexpc", "accepted"),
        row("db-01", "not_affected", { running_versions: [] }),
      ]),
    );
    const badges = screen.getAllByTestId("ctem-case-asset-state");
    // Fixed stays in the default view; only Not affected waits behind the switch.
    expect(badges.map((b) => b.getAttribute("data-state"))).toEqual(["exposed", "fix_unknown", "no_data", "accepted", "fixed"]);
    expect(badges.map((b) => b.getAttribute("aria-label"))).toEqual([
      "Exposed (asset state)",
      "Fix unknown (asset state)",
      "No data (asset state): Not in inventory (no data reason)",
      "Accepted (asset state)",
      "Fixed (asset state)",
    ]);
    expect(screen.queryByText(/Not read/)).toBeNull();
  });

  it("names the reason a 'No data' row has no data", () => {
    expect(noDataShort(row("a", "no_data", { in_inventory: false }))).toBe("not_in_inventory");
    expect(noDataShort(row("b", "no_data", { state_at: "2026-11-01T00:00:00Z" }))).toBe("silent");
    expect(noDataShort(row("c", "no_data", { state_at: null }))).toBe("no_source");
    expect(noDataShort(row("d", "exposed"))).toBeNull();
  });

  it("explains each state from the row's own data", () => {
    expect(stateReason(row("a", "exposed"), provider)).toEqual({ key: "{source} reports it open", values: { source: "Microsoft Defender XDR" } });
    const otherOpen = row("b", "exposed", {
      sources: [],
      other_products: [{ product: "Visual Studio 2022", sources: [], installed_version: "17.14.25.0", fixed_version: null, state: "exposed" }],
    });
    expect(stateReason(otherOpen, provider)).toEqual({ key: "{product} is still reported open on this device", values: { product: "Visual Studio 2022" } });
    const retest = row("c", "fixed", { validated: { provider: "openaev", version: "159.0", at: "2026-12-19T00:00:00Z", status: "fixed" } });
    expect(stateReason(retest, provider)).toEqual({ key: "{source} read {version}, at or above the fix", values: { source: "openaev", version: "159.0" } });
    expect(stateReason(row("d", "accepted"), provider).key).toBe("Risk accepted on this asset");
    expect(stateReason(row("e", "no_data", { state_at: "2026-11-01T00:00:00Z" }), provider, () => "1 Nov 2026")).toEqual({
      key: "No source has read the device since {date}",
      values: { date: "1 Nov 2026" },
    });
  });

  it("opens the finding panel from the badge, with its link at the source and its page, not the device page", () => {
    draw(table([row("lapt-fili-0022", "exposed")]));
    fireEvent.click(screen.getByTestId("ctem-case-asset-state"));
    const panel = screen.getByTestId("ctem-case-asset-drawer");
    expect(within(panel).getByTestId("ctem-case-asset-drawer-reason").textContent).toBe("Microsoft Defender XDR reports it open");
    expect(within(panel).getByTestId("ctem-case-asset-drawer-at-source").getAttribute("href")).toBe("https://security.microsoft.com/machines/x");
    expect(within(panel).getByTestId("ctem-case-asset-drawer-finding-page").getAttribute("href")).toBe("/ctem/findings/f-lapt-fili-0022");
    expect(within(panel).getByTestId("ctem-case-asset-drawer-device").getAttribute("href")).toMatch(/assets\/id-lapt-fili-0022$/);
    fireEvent.click(within(panel).getByTestId("ctem-case-asset-drawer-close"));
    expect(screen.queryByTestId("ctem-case-asset-drawer")).toBeNull();
  });

  it("never follows an unsafe source link", () => {
    const bad = row("x", "exposed");
    bad.sources[0].source_link = "javascript:alert(1)";
    draw(table([bad]));
    fireEvent.click(screen.getByTestId("ctem-case-asset-state"));
    expect(screen.queryByTestId("ctem-case-asset-drawer-at-source")).toBeNull();
  });

  it("shows another product's finding as a sub-line of its row, with product, version, fix and state", () => {
    const vs = row("lapt-fili-0022", "exposed", {
      sources: [{ provider: DEFENDER, state: "fixed", last_seen: null, finding_id: null, product: "Node.js" }],
      other_products: [
        {
          product: "Visual Studio 2022",
          sources: [{ provider: DEFENDER, state: "open", last_seen: null, finding_id: "f-vs", product: "Visual Studio 2022" }],
          installed_version: "17.14.25.0",
          fixed_version: "17.14.26",
          state: "exposed",
        },
      ],
    });
    draw(table([vs]));
    const line = screen.getByTestId("ctem-case-asset-other-product");
    expect(line.getAttribute("data-state")).toBe("exposed");
    expect(line.textContent).toContain("Visual Studio 2022");
    expect(line.textContent).toContain("17.14.25.0");
    expect(line.textContent).toContain("17.14.26");
    expect(line.textContent).toContain("Exposed");
    expect(ROW_STATE_LABEL.exposed).toBe("Exposed (asset state)");
  });

  it("says what closes the case, from the rows", () => {
    const t = table(
      [
        row("below-01", "exposed", { sources: [] }),
        row("open-01", "exposed"),
        row("open-02", "exposed"),
        row("mac-01", "fix_unknown"),
        row("ghost-01", "no_data", { in_inventory: false }),
        row("ok-01", "fixed"),
      ],
      { ids_only: { count: 1, providers: [DEFENDER] } },
    );
    expect(closingCounts(t)).toEqual({ below: 1, bySource: 2, fixUnknown: 1, noData: 2, fix: "24.22.1", rows: 6 });
    draw(t);
    const closing = screen.getByTestId("ctem-case-asset-closing");
    expect(closing.getAttribute("data-closable")).toBe("false");
    expect(closing.textContent).toContain("Closes when 1 device reaches 24.22.1 or later and the sources stop reporting it on 2 devices.");
    expect(closing.textContent).toContain("1 device has no known fix and 2 devices have no data");
    expect(screen.getByTestId("ctem-case-asset-closing-decision").textContent).toMatch(/Set the fixed version of the product/);
  });

  it("places the label colon from the catalog, with a no-break space in French", () => {
    renderWithProviders(
      <MemoryRouter>
        <CaseAssetsCard table={table([row("ok-01", "fixed"), row("dexpc", "accepted")])} />
      </MemoryRouter>,
      { locale: "fr" },
    );
    expect(screen.getByTestId("ctem-case-asset-closing").textContent).toMatch(/^Ce qui ferme ce cas\u00a0: /);
  });

  it("writes Japanese sub-lines and the two-sentence closing line with full-width colons and no space after the full stop", () => {
    const t = table([
      row("open-01", "exposed", {
        other_products: [{ product: "Edge", sources: [], installed_version: "3.0.2", fixed_version: "3.0.13", state: "exposed" }],
      }),
      row("mac-01", "fix_unknown"),
    ]);
    renderWithProviders(
      <MemoryRouter>
        <CaseAssetsCard table={t} />
      </MemoryRouter>,
      { locale: "ja" },
    );
    const line = screen.getByTestId("ctem-case-asset-other-product").textContent ?? "";
    expect(line).toContain("検出バージョン：3.0.2");
    expect(line).toContain("修正バージョン：3.0.13");
    expect(line).not.toMatch(/[^\d]:/);
    const closing = screen.getByTestId("ctem-case-asset-closing").textContent ?? "";
    expect(closing).toContain("。また：");
    expect(closing).not.toMatch(/。 /);
  });

  it("marks another product's sub-line with no disclosure chevron", () => {
    draw(
      table([
        row("pc-01", "exposed", {
          other_products: [{ product: "Edge", sources: [], installed_version: "1", fixed_version: "2", state: "exposed" }],
        }),
      ]),
    );
    const line = screen.getByTestId("ctem-case-asset-other-product");
    expect(line.innerHTML).not.toMatch(/chevron/i);
    expect(line.querySelector("button")).toBeNull();
  });

  it("says the case closes at its next check when every row is settled", () => {
    draw(table([row("ok-01", "fixed"), row("dexpc", "accepted")]));
    expect(screen.getByTestId("ctem-case-asset-closing").textContent).toMatch(/the case closes at its next check/);
  });

  it("says an accepted-risk case reopens when the acceptance ends, never that it closes", () => {
    const counts = { exposed: 0, fix_unknown: 0, no_data: 0, accepted: 2, fixed: 0, not_affected: 0 };
    draw(
      table([row("dexpc", "accepted"), row("lap-01", "accepted")], {
        closing: { counts, closable: false, accepted: true, accepted_until: "2027-03-31" },
      }),
    );
    const closing = screen.getByTestId("ctem-case-asset-closing");
    expect(closing.getAttribute("data-closable")).toBe("false");
    expect(closing.textContent).toMatch(/The risk is accepted until Mar 31, 2027: the case reopens then, unless the devices are fixed\./);
    expect(closing.textContent).not.toMatch(/closes at its next check/);
    expect(screen.queryByTestId("ctem-case-asset-closing-decision")).toBeNull();
  });

  it("says an accepted-risk case with no end date reopens when the acceptance ends", () => {
    const counts = { exposed: 0, fix_unknown: 0, no_data: 0, accepted: 1, fixed: 0, not_affected: 0 };
    draw(table([row("dexpc", "accepted")], { closing: { counts, closable: false, accepted: true, accepted_until: null } }));
    expect(screen.getByTestId("ctem-case-asset-closing").textContent).toMatch(/the case reopens when the acceptance ends/);
  });

  it("pages 200 assets ten at a time", () => {
    const rows = Array.from({ length: 200 }, (_, i) => row(`host-${String(i).padStart(3, "0")}`, i % 2 ? "exposed" : "fix_unknown"));
    draw(table(rows));
    expect(screen.getAllByTestId("ctem-case-asset-row")).toHaveLength(10);
    expect(screen.getAllByTestId("ctem-case-asset-state").every((b) => b.getAttribute("data-state") === "exposed")).toBe(true);
  });

  it("keeps assets not affected behind the switch", () => {
    const t = table([row("web-01", "exposed"), row("db-01", "not_affected", { affected: false, apart_reason: "product_not_seen" })]);
    expect(shownAssetRows(t, false).map((r) => r.name)).toEqual(["web-01"]);
    draw(t);
    expect(screen.getAllByTestId("ctem-case-asset-row")).toHaveLength(1);
    fireEvent.click(screen.getByTestId("ctem-case-asset-table-show-not-affected"));
    expect(screen.getAllByTestId("ctem-case-asset-row")).toHaveLength(2);
  });

  it("shows Fixed and Accepted rows in the default view, which the backend marks not affected", () => {
    const t = table([row("web-01", "exposed"), row("lap-01", "fixed"), row("lap-02", "accepted"), row("db-01", "not_affected")]);
    expect(t.rows.filter((r) => !r.affected).map((r) => r.name)).toEqual(["lap-01", "lap-02", "db-01"]);
    expect(shownAssetRows(t, false).map((r) => r.name)).toEqual(["web-01", "lap-01", "lap-02"]);
    draw(t);
    const states = screen.getAllByTestId("ctem-case-asset-state").map((b) => b.getAttribute("data-state"));
    expect(states).toEqual(["exposed", "accepted", "fixed"]);
  });

  it("draws no not-affected switch when only Fixed rows are settled", () => {
    draw(table([row("lap-01", "fixed"), row("lap-02", "fixed")]));
    expect(screen.getAllByTestId("ctem-case-asset-row")).toHaveLength(2);
    expect(screen.queryByTestId("ctem-case-asset-table-show-not-affected")).toBeNull();
  });

  it("says when signals name devices by id only and when a source was not read", () => {
    draw(table([row("a", "exposed")], { ids_only: { count: 1, providers: ["opencti"] }, sources_unread: ["openaev"] }));
    expect(screen.getByTestId("ctem-case-asset-table-ids-only").textContent).toMatch(/1 signal from OpenCTI names a device by its ID only/);
    expect(screen.getByTestId("ctem-case-asset-table-unread").textContent).toMatch(/OpenAEV could not be read/);
  });

  it("filters by the row state", () => {
    draw(table([row("a", "exposed"), row("b", "fix_unknown")]));
    expect(screen.getAllByRole("button", { name: /^State/ }).length).toBeGreaterThanOrEqual(2);
    expect(screen.getAllByRole("button", { name: /^Source/ }).length).toBeGreaterThanOrEqual(1);
  });

  it("draws a two-product row and a 'No data' row with its reason side by side (UX r1 B1 on #6353)", () => {
    draw(
      table([
        row("edge-01", "exposed", { running_versions: ["Microsoft Edge 131.0.2903.70", "Google Chrome 131.0.6778.86"] }),
        row("ghost-01", "no_data", { in_inventory: false, asset_id: null, running_versions: [], state_at: null }),
      ]),
    );
    expect(screen.getAllByText("Microsoft Edge 131.0.2903.70, Google Chrome 131.0.6778.86").length).toBeGreaterThan(0);
    const noData = screen.getAllByTestId("ctem-case-asset-state").find((b) => b.getAttribute("data-state") === "no_data")!;
    expect(within(noData).getByText("Not in inventory (no data reason)")).toBeTruthy();
  });
});
