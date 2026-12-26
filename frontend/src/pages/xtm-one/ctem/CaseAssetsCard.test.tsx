// The one asset table of a case page (#6307, #6338): one row per asset with its one state badge, the
// finding panel the badge opens, the other products on its one line, the closing line, the "Show assets not
// affected" switch, the ids-only notice and a line per unread source.

import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";
import type { CtemCaseAssetCheck, CtemCaseAssetClosingChecks, CtemCaseAssetRow, CtemCaseAssetRowState, CtemCaseAssetSource, CtemCaseAssetTable } from "@/hooks/api/useCtemCasesApi";
import { CaseAssetsCard } from "./CaseAssetsCard";
import { assetLine, closingCounts, exposingProduct, sourceStateLabel, noDataShort, rowProviders, shortReason, shownAssetRows, stateReason } from "./case-asset-rows";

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

/** A finding of another product on the device. */
function product(name: string | null, installed: string, fixed: string | null, state: "exposed" | "fixed") {
  return {
    product: name,
    sources: [{ provider: DEFENDER, state: state === "exposed" ? ("open" as const) : ("fixed" as const), last_seen: null, finding_id: null, product: name }],
    installed_version: installed,
    fixed_version: fixed,
    state,
  };
}

/** The row of #6477: Chrome above its fix, WebView2 still reported open with no known fix. */
function screenshotRow(extra: Partial<CtemCaseAssetRow> = {}): CtemCaseAssetRow {
  return row("dexpc", "exposed", {
    running_versions: ["Google Chrome 159.0.8154.108"],
    fixed_version: "152.0.7977.82",
    version_status: "fixed",
    sources: [],
    other_products: [product("Microsoft Edge Webview2 Runtime", "149.0.4022.80", null, "exposed")],
    ...extra,
  });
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
      version_status: "fixed",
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

  it("says a finding its source stopped listing is not proven fixed, never open nor fixed", () => {
    const held = { ...row("mac-01", "exposed").sources[0], state: "not_proven" as const, silent_since: "2026-11-24T15:48:00Z" };
    const mac = row("mac-01", "not_proven", { sources: [held], state_at: held.silent_since });
    const by = { source: "Microsoft Defender XDR" };
    const on = () => "24 Nov 2026";
    expect(stateReason(mac, provider, on)).toEqual({
      key: "{source} no longer lists it and the device has been silent since {date}: not proven fixed",
      values: { ...by, date: "24 Nov 2026" },
    });
    const back = { ...held, silent_since: null, returned_at: "2027-01-10T08:00:00Z" };
    expect(stateReason({ ...mac, sources: [back] }, provider, on).key).toMatch(/has not assessed the device since it came back on/);
    expect(stateReason({ ...mac, sources: [{ ...held, silent_since: null }] }, provider, on)).toEqual({
      key: "{source} no longer lists it, but the device sent no newer data: not proven fixed",
      values: by,
    });
    // Another product's finding gives the same three reasons, with its own date (UX round 1 B1).
    const safari = (source: CtemCaseAssetSource) => ({ product: "Safari", sources: [source], installed_version: "26.1", fixed_version: null, state: "not_proven" as const });
    const other = (source: CtemCaseAssetSource) => stateReason({ ...mac, sources: [], other_products: [safari(source)] }, provider, on);
    expect(other(held)).toEqual({
      key: "{source} no longer lists {product} and the device has been silent since {date}: not proven fixed",
      values: { ...by, product: "Safari", date: "24 Nov 2026" },
    });
    expect(other(back)).toEqual({
      key: "{source} no longer lists {product}, but has not assessed the device since it came back on {date}: not proven fixed",
      values: { ...by, product: "Safari", date: "24 Nov 2026" },
    });
    expect(other({ ...back, returned_at: null })).toEqual({
      key: "{source} no longer lists {product}, but the device sent no newer data: not proven fixed",
      values: { ...by, product: "Safari" },
    });

    draw(table([mac, row("ok-01", "fixed")]));
    expect(screen.getAllByTestId("ctem-case-asset-state").map((b) => b.getAttribute("aria-label"))).toEqual(["Fix not proven (asset state)", "Fixed (asset state)"]);
    const closing = screen.getByTestId("ctem-case-asset-closing");
    expect(closing.getAttribute("data-closable")).toBe("false");
    expect(closing.textContent).toContain("No device is left to fix, but 1 device is not proven fixed: a person decides.");
    expect(screen.getByTestId("ctem-case-asset-closing-decision").textContent).toMatch(/Have those devices report again/);
    fireEvent.click(screen.getAllByTestId("ctem-case-asset-state")[0]);
    const panel = screen.getByTestId("ctem-case-asset-drawer");
    expect(within(panel).getByText("No longer listed (finding)")).toBeTruthy();
    expect(panel.textContent).not.toMatch(/reports it (open|fixed)/);
    // The last listing is not a sighting of a silent device (UX round 1 B2), on any finding of that source.
    expect(within(panel).getByText("Last listed")).toBeTruthy();
    expect(within(panel).queryByText("Last seen")).toBeNull();
  });

  it("says the source has not assessed the new record of a device it enrolled again", () => {
    const old = { ...row("mac-01", "exposed").sources[0], state: "not_proven" as const, not_assessed: true, silent_since: "2026-11-24T15:48:00Z" };
    const mac = row("mac-01", "not_proven", { sources: [old] });
    const by = { source: "Microsoft Defender XDR" };
    // The source may still list the old record: never "No longer listed".
    expect(sourceStateLabel(old)).toBe("On a replaced record (finding)");
    expect(sourceStateLabel({ ...old, not_assessed: false })).toBe("No longer listed (finding)");
    expect(stateReason(mac, provider)).toEqual({ key: "{source} has a new record for this device and has not assessed it yet: not proven fixed", values: by });
    const other = { product: "Safari", sources: [old], installed_version: null, fixed_version: null, state: "not_proven" as const };
    expect(stateReason({ ...mac, sources: [], other_products: [other] }, provider)).toEqual({
      key: "{source} has a new record for this device and has not assessed {product} on it yet: not proven fixed",
      values: { ...by, product: "Safari" },
    });
  });

  it("shows a last listing under its own label, only while no last contact is known", () => {
    draw(table([row("mac-01", "exposed"), row("repo-01", "exposed", { last_seen: null, last_listed: "2026-12-21T10:00:00Z" })]));
    const listed = screen.getAllByTestId("ctem-case-asset-last-listed");
    expect(listed).toHaveLength(1);
    expect(listed[0].textContent).toContain("Last listed");
  });

  it("exports the last listing in its own column, never as a contact", async () => {
    const saved: Blob[] = [];
    const create = vi.spyOn(URL, "createObjectURL").mockImplementation((blob) => (saved.push(blob as Blob), "blob:csv"));
    const revoke = vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
    draw(table([row("repo-01", "exposed", { last_seen: null, last_listed: "2026-12-21T10:00:00Z" })]));
    fireEvent.click(screen.getByRole("button", { name: "Export CSV" }));
    await waitFor(() => expect(saved).toHaveLength(1));
    const [head, line] = (await saved[0].text()).replace(/^\uFEFF/, "").trim().split(/\r?\n/).map((l) => l.split(","));
    expect(line[head.indexOf("Last seen")]).toBe("");
    expect(line[head.indexOf("Last listed")]).toContain("2026-12-21");
    create.mockRestore();
    revoke.mockRestore();
  });

  it("never says a source reported fixed a finding the device's current record settled", () => {
    const settled = (settled_by: "version" | "assessment") =>
      row("mac-01", "fixed", {
        version_status: null,
        sources: [{ ...row("mac-01", "exposed").sources[0], state: "fixed", settled_by, last_seen: "2026-12-21T10:00:00Z", proven_at: "2026-12-24T10:00:00Z", fixed_at: null }],
        state_at: "2026-12-24T10:00:00Z",
      });
    expect(stateReason(settled("version"), provider)).toEqual({ key: "Runs a version at or above the fix" });
    expect(stateReason(settled("assessment"), provider)).toEqual({
      key: "{source} no longer finds it on this device's current record",
      values: { source: "Microsoft Defender XDR" },
    });
    draw(table([settled("assessment")]));
    fireEvent.click(screen.getByTestId("ctem-case-asset-state"));
    const panel = screen.getByTestId("ctem-case-asset-drawer");
    expect(within(panel).queryByText("Fixed at the source")).toBeNull();
    expect(within(panel).getByText("Last listed").nextSibling?.textContent).toContain("21");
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

  it("leads the line with the other product that exposes the row, and never shows the case product's fix beside it", () => {
    const dexpc = screenshotRow();
    expect(exposingProduct(dexpc)?.product).toBe("Microsoft Edge Webview2 Runtime");
    draw(table([dexpc]));
    const line = screen.getByTestId("ctem-case-asset-row");
    expect(within(line).getByText("Microsoft Edge Webview2 Runtime 149.0.4022.80, Google Chrome 159.0.8154.108")).toBeTruthy();
    expect(line.textContent).not.toContain("152.0.7977.82");
    expect(stateReason(dexpc, provider)).toEqual({ key: "{product} is still reported open on this device", values: { product: "Microsoft Edge Webview2 Runtime" } });
  });

  it("shows the leading product's own fix when it is known", () => {
    const line = assetLine(screenshotRow({ other_products: [product("Microsoft Edge Webview2 Runtime", "149.0.4022.80", "152.0.4111.10", "exposed")] }), "Another product");
    expect(line.fixed).toBe("152.0.4111.10");
  });

  it("keeps the case product and its fix first when both it and another product are exposed", () => {
    const both = row("pc-01", "exposed", { other_products: [product("Edge", "3.0.2", "3.0.13", "exposed")] });
    expect(exposingProduct(both)).toBeNull();
    expect(assetLine(both, "Another product")).toEqual({ running: ["Node.js 24.16.0", "Edge 3.0.2"], fixed: "24.22.1" });
    // The inventory reads the case product below its fix, no source reports it: it still leads, as the backend's reason says.
    expect(exposingProduct({ ...both, sources: [] })).toBeNull();
  });

  it("leads with the version a source reports open when the case product runs at two versions", () => {
    const two = row("pc-02", "exposed", { running_versions: ["Node.js 24.30.0", "Node.js 24.16.0"] });
    expect(assetLine(two, "Another product").running).toEqual(["Node.js 24.16.0", "Node.js 24.30.0"]);
  });

  it("keeps the case product first on a fixed row whose other product is fixed too", () => {
    const fixed = row("pc-03", "fixed", { other_products: [product("Edge", "3.0.13", "3.0.13", "fixed")] });
    expect(assetLine(fixed, "Another product")).toEqual({ running: ["Node.js 24.16.0", "Edge 3.0.13"], fixed: "24.22.1" });
  });

  it("orders several other products open first, and names one its source does not", () => {
    const several = screenshotRow({
      other_products: [product("Brotli", "1.1.0", "1.0.9", "fixed"), product(null, "2.0", null, "exposed"), product("Edge", "149.0", "152.0", "exposed")],
    });
    expect(assetLine(several, "Another product")).toEqual({
      running: ["Another product 2.0", "Google Chrome 159.0.8154.108", "Edge 149.0", "Brotli 1.1.0"],
      fixed: null,
    });
  });

  it("follows the backend's order of readings to name the product a row is exposed on", () => {
    const edge = [product("Edge", "149.0", null, "exposed")];
    const retestAt = (at: string) => ({ provider: "openaev", version: "24.22.1", at, status: "fixed" as const });
    // A retest newer than the open source settles the case product; an older one does not.
    expect(exposingProduct(row("a", "exposed", { other_products: edge, validated: retestAt("2026-12-20T00:00:00Z") }))?.product).toBe("Edge");
    expect(exposingProduct(row("b", "exposed", { other_products: edge, validated: retestAt("2026-12-18T00:00:00Z") }))).toBeNull();
    // A source's "fixed" newer than the inventory's reading below the fix settles it too.
    const sources = row("c", "fixed").sources;
    expect(exposingProduct(row("c", "exposed", { other_products: edge, sources, reading_at: "2026-12-18T00:00:00Z" }))?.product).toBe("Edge");
    expect(exposingProduct(row("d", "exposed", { other_products: edge, sources, reading_at: "2026-12-20T00:00:00Z" }))).toBeNull();
  });

  it("draws one line per asset, whatever its number of products", () => {
    draw(
      table([
        row("pc-01", "exposed"),
        screenshotRow(),
        row("pc-03", "fixed", { other_products: ["A", "B", "C", "D"].map((p) => product(p, "1.0", "1.0", "fixed")) }),
      ]),
    );
    const lines = screen.getAllByTestId("ctem-case-asset-row");
    expect(lines).toHaveLength(3);
    expect(lines[0].parentElement!.children).toHaveLength(3);
    expect(screen.queryByTestId("data-table-expanded-row")).toBeNull();
    expect(lines.every((l) => l.getAttribute("aria-expanded") === null)).toBe(true);
  });

  it("finds a row by another product it shows", async () => {
    draw(table([row("pc-01", "exposed"), screenshotRow()]));
    fireEvent.change(screen.getByRole("searchbox"), { target: { value: "webview2" } });
    await waitFor(() => expect(screen.getAllByTestId("ctem-case-asset-row")).toHaveLength(1));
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
    expect(closingCounts(t)).toEqual({ below: 1, bySource: 2, notProven: 0, fixUnknown: 1, noData: 2, fix: "24.22.1", rows: 6 });
    draw(t);
    const closing = screen.getByTestId("ctem-case-asset-closing");
    expect(closing.getAttribute("data-closable")).toBe("false");
    expect(closing.textContent).toContain("Closes when 1 device reaches 24.22.1 or later and the sources stop reporting it on 2 devices.");
    expect(closing.textContent).toContain("1 device has no known fix and 2 devices have no data");
    expect(screen.getByTestId("ctem-case-asset-closing-decision").textContent).toMatch(/Set the fixed version of the product/);
  });

  it("names the Windows build line the case holds no fix for, on the row and in the closing line (#6721)", () => {
    const counts = { exposed: 0, fix_unknown: 2, no_data: 0, accepted: 0, fixed: 0, not_affected: 0 };
    const win = row("win-01", "fix_unknown", { running_versions: ["Windows 10.0.26300.9974"], fixed_version: null, missing_fix_line: "10.0.26300" });
    const plain = row("win-02", "fix_unknown", { running_versions: ["Windows 22H2"], fixed_version: null });
    expect(stateReason(win, String, String)).toEqual({ key: "No fix recorded for Windows build line {line}", values: { line: "10.0.26300" } });
    expect(stateReason(plain, String, String).key).toBe("Version read, no fixed version known for this product or platform");
    const { unmount } = draw(table([win, plain], { closing: { counts, closable: false, missing_fix_lines: ["10.0.26300"] } }));
    expect(screen.getByTestId("ctem-case-asset-closing-decision").textContent).toContain(
      "Record the fix of Windows build line 10.0.26300, or accept the risk on those devices.",
    );
    unmount();
    draw(table([win, plain], { closing: { counts, closable: false, missing_fix_lines: ["10.0.26100", "10.0.26300"] } }));
    expect(screen.getByTestId("ctem-case-asset-closing-decision").textContent).toContain(
      "Record the fixes of Windows build lines 10.0.26100 and 10.0.26300, or accept the risk on those devices.",
    );
  });

  it("says when the title names another version than the recorded fix, and nothing without a recorded fix (#6694)", () => {
    const rows = table([row("mac-01", "exposed")]);
    const drawGap = (fixes: string[], locale?: string, named = "26.7.1", product = "macOS") =>
      renderWithProviders(
        <MemoryRouter>
          <CaseAssetsCard table={rows} titleGap={{ product, named, fixes }} />
        </MemoryRouter>,
        locale ? { locale } : undefined,
      );
    const english = drawGap(["26.7.3", "27.2.1"]);
    expect(screen.getByTestId("ctem-case-title-version-gap")).toHaveTextContent("The title names 26.7.1; the macOS fix recorded on this case is 26.7.3 or 27.2.1.");
    english.unmount();
    // Two products on the case: the version the title names is the fix of the other one, so the line names its product.
    const twoProducts: [string, string][] = [
      ["en", "The title names 151.0.4; the Google Chrome fix recorded on this case is 150.0.2."],
      ["fr", "la version corrective enregistrée pour Google Chrome sur ce cas est 150.0.2."],
      ["es", "la versión corregida de Google Chrome registrada en este caso es 150.0.2."],
      ["ja", "このケースに登録されているGoogle Chromeの修正バージョンは150.0.2です。"],
    ];
    for (const [locale, line] of twoProducts) {
      const drawn = drawGap(["150.0.2"], locale, "151.0.4", "Google Chrome");
      expect(screen.getByTestId("ctem-case-title-version-gap")).toHaveTextContent(line);
      drawn.unmount();
    }
    const french = drawGap(["26.7.3", "27.2.1"], "fr");
    expect(screen.getByTestId("ctem-case-title-version-gap")).toHaveTextContent("26.7.3 ou 27.2.1");
    french.unmount();
    const none = drawGap([]);
    expect(screen.queryByTestId("ctem-case-title-version-gap")).toBeNull();
    none.unmount();
    draw(rows);
    expect(screen.queryByTestId("ctem-case-title-version-gap")).toBeNull();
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

  it("writes the Japanese two-sentence closing line with full-width colons and no space after the full stop", () => {
    renderWithProviders(
      <MemoryRouter>
        <CaseAssetsCard table={table([row("open-01", "exposed"), row("mac-01", "fix_unknown")])} />
      </MemoryRouter>,
      { locale: "ja" },
    );
    const closing = screen.getByTestId("ctem-case-asset-closing").textContent ?? "";
    expect(closing).toContain("。また：");
    expect(closing).not.toMatch(/。 /);
  });

  it("covers the other products in the badge's tooltip, the one that exposes the row first", async () => {
    draw(table([screenshotRow({ other_products: [product("Brotli", "1.1.0", "1.0.9", "fixed"), product("Microsoft Edge Webview2 Runtime", "149.0.4022.80", null, "exposed")] })]));
    fireEvent.focus(screen.getByTestId("ctem-case-asset-state"));
    const blocks = (await screen.findAllByTestId("ctem-case-asset-state-tip-other")).slice(0, 2).map((b) => b.textContent);
    expect(blocks[0]).toBe("ProductMicrosoft Edge Webview2 RuntimeVersion seen149.0.4022.80Finding stateOpen (finding)");
    expect(blocks[1]).toBe("ProductBrotliVersion seen1.1.0Fixed version1.0.9Finding stateFixed (finding)");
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

describe("CaseAssetsCard on a case no version closes (#6581)", () => {
  const NO_CHECKS = { checked: 0, tested: 0, unnamed: 0, to_check: 0, mitigated: 0, closed: false, unproven: 0 };

  /** A row read from a check: no version, no finding, no score. */
  function checkRow(name: string, state: CtemCaseAssetRowState, result: CtemCaseAssetCheck["result"] | null, extra: Partial<CtemCaseAssetRow> = {}): CtemCaseAssetRow {
    return row(name, state, {
      running_versions: [],
      fixed_version: null,
      version_status: "not_read",
      sources: [],
      last_seen: result ? "2026-12-11T09:30:00Z" : null,
      state_at: result ? "2026-12-11T09:30:00Z" : null,
      severity: null,
      cvss: null,
      cvss_version: null,
      epss: null,
      kev: false,
      check: result ? { result, provider: "openaev", ref: "scan-1", at: "2026-12-11T09:30:00Z", source_mode: "active", test: false } : null,
      by_check: result != null,
      ...extra,
    });
  }

  function checkTable(rows: CtemCaseAssetRow[], checks: Partial<CtemCaseAssetClosingChecks>) {
    return table(rows, { led_by_checks: true, closing: { counts: {}, closable: true, checks: { ...NO_CHECKS, ...checks } } });
  }

  it("shows a proven-exposed server as exposed, with who proved it, when, and what closes it", async () => {
    draw(checkTable([checkRow("srv-01", "exposed", "failed")], { checked: 1 }));
    const badge = screen.getByTestId("ctem-case-asset-state");
    expect(badge.getAttribute("data-state")).toBe("exposed");
    expect(badge.getAttribute("data-source")).toBe("openaev");
    const closing = screen.getByTestId("ctem-case-asset-closing");
    expect(closing.textContent).toBe("What closes this case: Closes when a new check no longer finds the exposure on 1 device.");
    expect(screen.queryByTestId("ctem-case-asset-closing-decision")).toBeNull();
    fireEvent.focus(badge);
    const tip = (await screen.findAllByTestId("ctem-case-asset-state-tip"))[0];
    expect(tip.textContent).toContain("An active check by OpenAEV proved the exposure");
    expect(within(tip).getByTestId("ctem-case-asset-state-tip-check").textContent).toBe("SourceOpenAEVResultFailed (asset check)Checked on (asset check)Dec 11, 2026");
    expect(tip.textContent).not.toContain("open the finding");
  });

  it("opens the check in the panel, never an empty one", () => {
    draw(checkTable([checkRow("srv-01", "exposed", "failed")], { checked: 1 }));
    fireEvent.click(screen.getByTestId("ctem-case-asset-state"));
    const check = within(screen.getByTestId("ctem-case-asset-drawer")).getByTestId("ctem-case-asset-drawer-check");
    expect(check.textContent).toContain("OpenAEV");
    expect(check.textContent).toContain("scan-1");
    expect(screen.queryByText("No source reports a finding on this device.")).toBeNull();
  });

  it("leaves out the columns no row can fill, keeps Last seen, and offers the check's source as a filter", () => {
    draw(checkTable([checkRow("srv-01", "exposed", "failed")], { checked: 1 }));
    const headers = screen.getAllByRole("columnheader").map((h) => h.textContent);
    for (const gone of ["Running version", "Fixed version", "Severity", "CVSS", "EPSS", "KEV"]) expect(headers.some((h) => h?.includes(gone))).toBe(false);
    expect(headers.some((h) => h?.includes("Last seen"))).toBe(true);
    expect(screen.getAllByRole("button", { name: /^Source/ }).length).toBeGreaterThanOrEqual(1);
    expect(rowProviders(checkRow("srv-01", "exposed", "failed"))).toEqual(["openaev"]);
  });

  it("keeps a version column one row fills", () => {
    draw(checkTable([checkRow("srv-01", "exposed", "failed", { running_versions: ["OpenSSH 9.1"] })], { checked: 1 }));
    expect(screen.getAllByRole("columnheader").some((h) => h.textContent?.includes("Running version"))).toBe(true);
  });

  it("never says a version when a check speaks, and says when none did", () => {
    const key = (r: CtemCaseAssetRow) => stateReason(r, provider).key;
    expect(key(checkRow("a", "fixed", "passed"))).toBe("A check by {source} no longer finds the exposure");
    expect(key(checkRow("b", "not_exposed", "not_exposed"))).toBe("A check by {source} found it not exposed");
    expect(key(checkRow("c", "mitigated", "mitigated"))).toBe("A check by {source} proved a mitigation, not the permanent fix");
    expect(key(checkRow("d", "to_check", "unnamed"))).toBe("A check by {source} failed without naming which asset is exposed");
    expect(key(checkRow("e", "to_check", "test_failed"))).toMatch(/does not say whether/);
    expect(key(checkRow("f", "to_check", null))).toBe("Not checked yet: no conclusive check covers this asset");
    expect(shortReason(checkRow("d", "to_check", "unnamed"))).toBe("Failed, asset not named (to check reason)");
    expect(shortReason(checkRow("f", "to_check", null))).toBe("Not checked yet (to check reason)");
  });

  it("asks for a check on the devices none covers", () => {
    draw(checkTable([checkRow("srv-01", "exposed", "failed"), checkRow("srv-02", "to_check", null)], { checked: 1, to_check: 1 }));
    expect(screen.getByTestId("ctem-case-asset-closing").textContent).toContain(
      "Closes when a new check no longer finds the exposure on 1 device and a check clears 1 device still to check.",
    );
  });

  it("says a resolved case is closed, and names what no check proves", () => {
    const { unmount } = draw(checkTable([checkRow("srv-01", "fixed", "passed")], { closed: true }));
    expect(screen.getByTestId("ctem-case-asset-closing").textContent).toContain("the case is closed.");
    unmount();
    draw(checkTable([checkRow("srv-01", "to_check", null)], { closed: true, unproven: 1 }));
    expect(screen.getByTestId("ctem-case-asset-closing").textContent).toContain("no check proves it fixed on 1 device.");
  });
});
