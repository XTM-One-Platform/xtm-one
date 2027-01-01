// The one asset table of a case page (#6307, #6338): one row per asset with its one state badge, the
// finding panel the badge opens, the other products on its one line, the closing line, the switch that adds the
// settled assets (#6693), the ids-only notice and a line per unread source.

import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import ja from "@/i18n/lang/ja.json";
import { renderWithProviders } from "@/testing/providers";
import type { CtemCaseAssetCheck, CtemCaseAssetClosingChecks, CtemCaseAssetRow, CtemCaseAssetRowState, CtemCaseAssetSource, CtemCaseAssetTable } from "@/hooks/api/useCtemCasesApi";
import { CaseAssetsCard } from "./CaseAssetsCard";
import drawerSource from "./CaseAssetFindingDrawer.tsx?raw";
import cardSource from "./CaseAssetsCard.tsx?raw";
import rowsSource from "./case-asset-rows.ts?raw";
import { assetLine, assetRowsView, closingCounts, exposingProduct, noDataShort, rowProviders, shortReason, sourceStateLabel, stateReason } from "./case-asset-rows";

function draw(table: CtemCaseAssetTable, url = "/") {
  return renderWithProviders(
    <MemoryRouter initialEntries={[url]}>
      <CaseAssetsCard table={table} />
    </MemoryRouter>,
  );
}

/** The table as it opens: switch off, no search, no filter. */
const ASK = { showSettled: false, search: "", states: [], providers: [] };

/** Every row, the settled ones included. */
const EVERY_ROW = "/?at_apart=1";

const DEFENDER = "microsoft_defender_tvm";

function row(name: string, state: CtemCaseAssetRowState, extra: Partial<CtemCaseAssetRow> = {}): CtemCaseAssetRow {
  const source = state === "exposed" ? "open" : "fixed";
  return {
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
    // The backend invariant (case_asset_table.fold): a settled row (fixed, not affected, accepted) is never affected.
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
      EVERY_ROW,
    );
    const badges = screen.getAllByTestId("ctem-case-asset-state");
    expect(badges.map((b) => b.getAttribute("data-state"))).toEqual(["exposed", "fix_unknown", "no_data", "accepted", "fixed", "not_affected"]);
    expect(badges.map((b) => b.getAttribute("aria-label"))).toEqual([
      "Exposed (asset state)",
      "Fix unknown (asset state)",
      "No data (asset state): Not in inventory (no data reason)",
      "Accepted (asset state)",
      "Fixed (asset state)",
      "Not affected (asset state)",
    ]);
    expect(screen.queryByText(/Not read/)).toBeNull();
  });

  it("names the reason a 'No data' row has no data", () => {
    expect(noDataShort(row("a", "no_data", { in_inventory: false }))).toBe("not_in_inventory");
    expect(noDataShort(row("b", "no_data", { state_at: "2026-11-01T00:00:00Z" }))).toBe("silent");
    expect(noDataShort(row("c", "no_data", { state_at: null }))).toBe("no_source");
    expect(noDataShort(row("d", "exposed"))).toBeNull();
    // #6858: dropped at its source, neither exposed nor fixed.
    const ignored = row("e", "no_data", { in_inventory: false, sources: [{ ...row("e", "exposed").sources[0], state: "ignored" }] });
    expect(noDataShort(ignored)).toBe("ignored");
    expect(sourceStateLabel(ignored.sources[0])).toBe("Ignored (finding)");
  });

  it("says several inventory assets carry the name, never that one computer runs what is read (#6705)", () => {
    const several = { ambiguous: true, inventory_matches: 3, in_inventory: false, asset_id: null, sources: [] };
    const noData = row("e", "no_data", several);
    const exposed = row("f", "exposed", { ...several, version_status: "below_fixed" });
    for (const r of [noData, exposed]) {
      expect(shortReason(r)).toBe("Several matches (short reason)");
      expect(stateReason(r, (p) => p).values).toEqual({ count: 3 });
    }
    // Each state names its own cause: "none is picked" says why nothing is read, never why the row is exposed.
    expect(stateReason(noData, (p) => p).key).toContain("# inventory assets carry this name: none is picked");
    expect(stateReason(exposed, (p) => p).key).toContain("# inventory assets carry this name: at least one runs a version below the fix");
    expect(shortReason(row("g", "fixed", { ...several, version_status: "fixed" }))).toBeNull();
  });

  it("says the inventory lists no software on a device, never that no source reports the product (#6772)", () => {
    const never = row("e", "no_data", { in_inventory: true, state_at: null, unread_reason: "no_software_listed" });
    expect(shortReason(never)).toBe("No software listed (no data reason)");
    expect(stateReason(never, (p) => p).key).toBe("The inventory lists no software on this device, so it cannot say whether the product is on it");
    // The date a device went silent says more, and a device outside the inventory is said so first.
    expect(noDataShort({ ...never, state_at: "2026-11-01T00:00:00Z" })).toBe("silent");
    expect(noDataShort({ ...never, in_inventory: false })).toBe("not_in_inventory");
  });

  it("names the version a signal reports, never that no source reports the product (#7056)", () => {
    const reported = row("e", "no_data", { in_inventory: true, state_at: null, signal_version: "1.4" });
    expect(shortReason(reported)).toBe("Signal only (no data reason)");
    expect(stateReason(reported, (p) => p)).toEqual({
      key: "A signal of this case reports version {version}, but the inventory does not list this product on the device",
      values: { version: "1.4" },
    });
    expect(noDataShort({ ...reported, in_inventory: false })).toBe("not_in_inventory");
    expect(noDataShort({ ...reported, signal_version: null })).toBe("no_source");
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

    draw(table([mac, row("ok-01", "fixed")]), EVERY_ROW);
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

  it.each([
    ["below_fixed", "below the fix"],
    ["fixed", "at or above the fix"],
  ] as const)("gives both readings when no date orders a retest %s and the inventory (#6749)", (status, where) => {
    const validated = { provider: DEFENDER, version: "24.16.0", at: "2026-12-11T00:00:00Z", status, unsettled_by: ["Node.js 24.22.1"] };
    const undated = row("pc-01", "not_proven", { validated });
    const on = () => "11 Dec 2026";
    const facts = { version: "24.16.0", date: "11 Dec 2026", running: "Node.js 24.22.1" };
    const tail = `read {version} on {date}, ${where}. The inventory reads {running}, and no date says which is newer: not proven fixed`;
    expect(stateReason(undated, provider, on)).toEqual({ key: `{source} ${tail}`, values: { source: "Microsoft Defender XDR", ...facts } });
    expect(stateReason({ ...undated, validated: { ...validated, provider: null } }, provider, on)).toEqual({ key: `A retest ${tail}`, values: facts });
    // An open finding speaks first: the retest that settles nothing is not its reason.
    const open = row("pc-02", "exposed", { validated });
    expect(stateReason(open, provider, on).key).toBe("{source} reports it open");
    draw(table([undated]));
    fireEvent.click(screen.getByTestId("ctem-case-asset-state"));
    expect(screen.getByTestId("ctem-case-asset-drawer-reason").textContent).toContain("The inventory reads Node.js 24.22.1, and no date says which is newer");
  });

  it("says a check that read no version cleared the device when no date orders it and the inventory (#6839)", () => {
    const validated = { provider: DEFENDER, version: null, at: "2026-12-14T00:00:00Z", status: "fixed" as const, unsettled_by: ["Node.js 24.16.0"] };
    const undated = row("pc-01", "not_proven", { validated });
    expect(stateReason(undated, provider, () => "14 Dec 2026")).toEqual({
      key: "A check by {source} no longer found the exposure on {date}. The inventory reads {running}, and no date says which is newer: not proven fixed",
      values: { source: "Microsoft Defender XDR", date: "14 Dec 2026", running: "Node.js 24.16.0" },
    });
    draw(table([undated]));
    fireEvent.click(screen.getByTestId("ctem-case-asset-state"));
    expect(screen.getByTestId("ctem-case-asset-drawer-reason").textContent).toContain("no longer found the exposure on");
  });

  it("gives an old reading its date, what saw the device since, and whether the case waits for it (#6723)", () => {
    const at = "2026-11-10T08:00:00Z";
    const old = { at, sources: [DEFENDER], missing_since: null, seen_since: null, holds_close: true, stale_after_days: 30 };
    const gone = { ...old, missing_since: "2026-12-18T08:00:00Z" };
    const seen = { source: DEFENDER, at: "2026-12-20T08:00:00Z" };
    const lap = (name: string, reading: CtemCaseAssetRow["old_reading"]) => row(name, "old_reading", { state_at: at, old_reading: reading });
    const day = (iso: string) => iso.slice(0, 10);
    const by = { source: "Microsoft Defender XDR" };
    expect(stateReason(lap("a", old), provider, day)).toEqual({ key: "Last read below the fix on {date}: the device needs a new reading", values: { date: "2026-11-10" } });
    expect(stateReason(lap("a", gone), provider, day)).toEqual({
      key: "Last read below the fix on {date}. {source} has not returned the device since {gone}: it needs a new reading",
      values: { ...by, date: "2026-11-10", gone: "2026-12-18" },
    });
    expect(stateReason(lap("a", { ...old, seen_since: seen }), provider, day)).toEqual({
      key: "Last read below the fix on {date}. {seenBy} saw the device on {seen}: it needs a new reading",
      values: { date: "2026-11-10", seenBy: by.source, seen: "2026-12-20" },
    });
    expect(stateReason(lap("a", { ...gone, seen_since: seen }), provider, day).values).toEqual({
      ...by,
      date: "2026-11-10",
      gone: "2026-12-18",
      seenBy: by.source,
      seen: "2026-12-20",
    });

    const released = lap("lap-gone", { ...gone, holds_close: false });
    const closing = (rows: CtemCaseAssetRow[], holding: number, count: number) =>
      table(rows, { closing: { counts: { old_reading: holding + count }, closable: holding === 0, old_reading: { holding, released: count, stale_after_days: 30 } } });
    // Never settled: it is in the view the table opens on.
    const { unmount } = draw(closing([lap("lap-old", old), released, row("ok-01", "fixed")], 1, 1));
    expect(screen.getAllByTestId("ctem-case-asset-state").map((b) => b.getAttribute("data-state"))).toEqual(["old_reading", "old_reading"]);
    const badge = screen.getAllByTestId("ctem-case-asset-state")[0];
    expect(badge.textContent).toBe("Old reading (asset state)Nov 10, 2026");
    expect(badge.getAttribute("aria-label")).toBe("Old reading (asset state): Last read below the fix on Nov 10, 2026: the device needs a new reading");
    const line = () => screen.getByTestId("ctem-case-asset-closing");
    expect(line().getAttribute("data-closable")).toBe("false");
    expect(line().textContent).toContain("No device is left to fix, but 1 device was last read below the fix and needs a new reading: a person decides.");
    expect(line().textContent).toContain("1 device last read below the fix does not hold the close: its source no longer returns it, only the inventory names it and no source has seen it for over 30 days.");
    expect(screen.getByTestId("ctem-case-asset-closing-decision").textContent).toMatch(/Read those devices again/);
    unmount();
    draw(closing([released, row("ok-01", "fixed")], 0, 1));
    expect(line().getAttribute("data-closable")).toBe("true");
    expect(line().textContent).toContain("Every other device is fixed, not affected or accepted: the case closes at its next check.");
    expect(screen.queryByTestId("ctem-case-asset-closing-decision")).toBeNull();
  });

  it("tells apart two old readings their source stopped returning the same day, in the tooltip and the panel (#6723)", async () => {
    const gone = {
      at: "2026-11-10T08:00:00Z",
      sources: [DEFENDER],
      missing_since: "2026-12-18T08:00:00Z",
      seen_since: null,
      stale_after_days: 30,
    };
    const lap = (name: string, holds_close: boolean) => row(name, "old_reading", { state_at: gone.at, old_reading: { ...gone, holds_close } });
    draw(table([lap("lap-a", true), lap("lap-b", false)]));
    const mark = "Last read below the fix on Nov 10, 2026. Microsoft Defender XDR has not returned the device since Dec 18, 2026";
    const held = `${mark}: it needs a new reading`;
    const released = `${mark}, only the inventory names it and no source has seen it for over 30 days: the case does not wait for it`;
    const badges = screen.getAllByTestId("ctem-case-asset-state");
    expect(badges.map((b) => b.getAttribute("aria-label"))).toEqual([held, released].map((text) => `Old reading (asset state): ${text}`));
    fireEvent.click(badges[1]);
    const panel = await screen.findByTestId("ctem-case-asset-drawer-reason");
    expect(panel.textContent).toContain(released);
  });

  it("writes the counts of the closing line compact from 1,000, exact in the tooltip (#6723)", async () => {
    const old_reading = { holding: 1350, released: 12500, stale_after_days: 30 };
    draw(table([row("a", "exposed")], { closing: { counts: { exposed: 1, old_reading: 13850 }, closable: false, old_reading } }));
    const line = screen.getByTestId("ctem-case-asset-closing");
    expect(line.textContent).toContain("1.4K devices were last read below the fix and need a new reading");
    expect(line.textContent).toContain("12.5K devices last read below the fix do not hold the close: their source no longer returns them");
    fireEvent.focus(within(line).getByLabelText("Exact numbers"));
    expect((await screen.findAllByText(/1,350 devices were last read .* 12,500 devices last read .* over 30 days\./)).length).toBeGreaterThan(0);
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

  it("says Not known, on screen, in the sort and in the file, when no module read whether an asset is known exploited", async () => {
    const saved: Blob[] = [];
    const create = vi.spyOn(URL, "createObjectURL").mockImplementation((blob) => (saved.push(blob as Blob), "blob:csv"));
    const revoke = vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
    draw(table([row("fw-no", "exposed", { kev: false }), row("fw-unread", "exposed", { kev: null }), row("fw-yes", "exposed", { kev: true })]));
    expect(within(screen.getByText("fw-unread").closest("tr")!).getByText("Not known")).toBeTruthy();
    expect(within(screen.getByText("fw-unread").closest("tr")!).queryByText("No")).toBeNull();
    expect(within(screen.getByText("fw-no").closest("tr")!).getByText("No")).toBeTruthy();
    fireEvent.click(within(screen.getByRole("columnheader", { name: /KEV/ })).getByRole("button"));
    expect(screen.getAllByText(/^fw-/).map((n) => n.textContent)).toEqual(["fw-yes", "fw-unread", "fw-no"]);
    fireEvent.click(screen.getByRole("button", { name: "Export CSV" }));
    await waitFor(() => expect(saved).toHaveLength(1));
    const [head, ...lines] = (await saved[0].text()).replace(/^\uFEFF/, "").trim().split(/\r?\n/).map((l) => l.split(","));
    expect(Object.fromEntries(lines.map((l) => [l[0], l[head.indexOf("KEV")]]))).toEqual({ "fw-yes": "yes", "fw-unread": "not known", "fw-no": "no" });
    create.mockRestore();
    revoke.mockRestore();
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

  it("never says no source reports a device the case's own signal reports (#7056)", () => {
    draw(table([row("lab-reported", "no_data", { in_inventory: true, state_at: null, sources: [], signal_version: "1.4" })]));
    fireEvent.click(screen.getByTestId("ctem-case-asset-state"));
    expect(screen.getByTestId("ctem-case-asset-drawer-reason").textContent).toContain("A signal of this case reports version 1.4");
    expect(screen.getByTestId("ctem-case-asset-drawer-no-finding").textContent).toBe(
      "Beyond the signal of this case, no source reports a finding on this device.",
    );
  });

  it("says no source reports a finding on a device nothing reports", () => {
    draw(table([row("lab-silent", "no_data", { in_inventory: true, state_at: null, sources: [] })]));
    fireEvent.click(screen.getByTestId("ctem-case-asset-state"));
    expect(screen.getByTestId("ctem-case-asset-drawer-no-finding").textContent).toBe("No source reports a finding on this device.");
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

  it("wraps a reason that names a long install path inside the panel, never past its edge (#6720)", () => {
    const at = drawerSource.indexOf('data-testid="ctem-case-asset-drawer-reason"');
    const tag = drawerSource.slice(drawerSource.lastIndexOf("<span", at), at);
    expect(tag).toMatch(/\bmin-w-0\b/);
    expect(tag).toMatch(/\bbreak-words\b/);
    expect(tag).not.toMatch(/\btruncate\b/);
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
      EVERY_ROW,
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
    expect(closingCounts(t)).toEqual({ below: 1, bySource: 2, notProven: 0, oldReading: 0, fixUnknown: 1, noData: 2, fix: "24.22.1", rows: 6 });
    draw(t);
    const closing = screen.getByTestId("ctem-case-asset-closing");
    expect(closing.getAttribute("data-closable")).toBe("false");
    expect(closing.textContent).toContain("Closes when 1 device reaches 24.22.1 or later and the sources stop reporting it on 2 devices.");
    expect(closing.textContent).toContain("1 device has no known fix and 2 devices have no data");
    expect(screen.getByTestId("ctem-case-asset-closing-decision").textContent).toMatch(/Set the fixed version of the product/);
  });

  it("names the repository branches the inventory does not read, never that the case closes at its next check (#7569)", () => {
    const counts = { exposed: 0, fix_unknown: 0, no_data: 0, accepted: 0, fixed: 1, not_affected: 0 };
    draw(table([row("acme/portal", "fixed")], { closing: { counts, closable: false, branches_not_read: ["lts/1", "lts/2"] } }));
    const closing = screen.getByTestId("ctem-case-asset-closing");
    expect(closing).toHaveAttribute("data-closable", "false");
    expect(closing.textContent).toContain(
      "No device is left to fix, but the scoping names repository branches the inventory does not read (lts/1 and lts/2): a person decides.",
    );
    expect(closing.textContent).not.toMatch(/closes at its next check/);
    expect(screen.getByTestId("ctem-case-asset-closing-decision").textContent).toBe(
      "Decision needed: Check the fix on those branches and record a validation, or close the findings at their source.",
    );
  });

  it("says the case stays open when the repository branches could not be read (#7569)", () => {
    const counts = { exposed: 0, fix_unknown: 0, no_data: 0, accepted: 0, fixed: 1, not_affected: 0 };
    draw(table([row("acme/portal", "fixed")], { closing: { counts, closable: false, branches_unread: true } }));
    const closing = screen.getByTestId("ctem-case-asset-closing");
    expect(closing).toHaveAttribute("data-closable", "false");
    expect(closing.textContent).toContain(
      "No device listed here is left to fix, but the repository branches the scoping names could not be read: the case stays open.",
    );
    expect(closing.textContent).not.toMatch(/closes at its next check/);
  });

  it("asks for the step of the devices before the one of the branches (#7569)", () => {
    const counts = { exposed: 0, fix_unknown: 1, no_data: 0, accepted: 0, fixed: 0, not_affected: 0 };
    draw(table([row("acme/portal", "fix_unknown")], { closing: { counts, closable: false, branches_not_read: ["lts/1"] } }));
    expect(screen.getByTestId("ctem-case-asset-closing-decision").textContent).toBe(
      "Decision needed: Set the fixed version of the product, or accept the risk on those devices. Check the fix on those branches and record a validation, or close the findings at their source.",
    );
  });

  it("names the older copy that keeps a device open beside a fixed one, and where it is (#6720)", () => {
    const copy = { name: "Node.js 18.15.0", where: "Visual Studio Build Tools" };
    const versions = ["Node.js 18.15.0", "Node.js 24.22.1"];
    const placed = { copy: copy.name, place: copy.where };
    const exposed = row("lapt-1", "exposed", { running_versions: versions, second_copy: copy });
    expect(stateReason(exposed, String)).toEqual({ key: "Also has {copy} (in {place}), below the fix", values: placed });
    expect(stateReason({ ...exposed, second_copy: { ...copy, where: null } }, String)).toEqual({ key: "Also has {copy}, below the fix", values: { copy: copy.name } });
    const unknown = row("lapt-2", "fix_unknown", { running_versions: versions, second_copy: copy });
    expect(stateReason(unknown, String)).toEqual({ key: "Also has {copy} (in {place}), no fix known for its release line", values: placed });
    expect(stateReason({ ...unknown, second_copy: { ...copy, where: null } }, String).key).toBe("Also has {copy}, no fix known for its release line");
    // Another product still open on the device, or a retest, stays the first reason.
    expect(stateReason({ ...exposed, second_copy: null }, String).key).toBe("{source} reports it open");
  });

  it("names the Windows build line the case holds no fix for, on the row and in the closing line (#6721)", () => {
    const counts = { exposed: 0, fix_unknown: 2, no_data: 0, accepted: 0, fixed: 0, not_affected: 0 };
    const win = row("win-01", "fix_unknown", { running_versions: ["Windows 10.0.26300.9974"], fixed_version: null, missing_fix_lines: ["10.0.26300"] });
    const plain = row("win-02", "fix_unknown", { running_versions: ["Windows 22H2"], fixed_version: null });
    const noLineFix = "{count, plural, one {No fix recorded for Windows build line {lines}} other {No fix recorded for Windows build lines {lines}}}";
    expect(stateReason(win, String, String)).toEqual({ key: noLineFix, values: { count: 1, lines: "10.0.26300" } });
    const both = { ...win, missing_fix_lines: ["10.0.26100", "10.0.26300"] };
    expect(stateReason(both, String, String, (items) => items.join(" and "))).toEqual({ key: noLineFix, values: { count: 2, lines: "10.0.26100 and 10.0.26300" } });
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

  it("names the product a row rests on when the device runs several (#6757)", () => {
    const below = row("a", "exposed", { sources: [], version_status: "below_fixed", below_fix: ["Editor 1.4"] });
    expect(stateReason(below, String)).toEqual({ key: "Runs {versions}, below the fix", values: { versions: "Editor 1.4" } });
    expect(stateReason({ ...below, below_fix: [] }, String)).toEqual({ key: "Runs a version below the fix" });
    const unknown = row("b", "fix_unknown", { affected_no_fix: ["Acme Agent 1.0"], missing_fix_lines: [] });
    expect(stateReason(unknown, String)).toEqual({
      key: "{count, plural, one {Runs {versions}, an affected version: no fix recorded on the case} other {Runs {versions}, affected versions: no fix recorded on the case}}",
      values: { count: 1, versions: "Acme Agent 1.0" },
    });
    // Both missing fixes are named: recording one of them does not settle the device.
    expect(stateReason({ ...unknown, missing_fix_lines: ["10.0.28000"] }, String)).toEqual({
      key: "{count, plural, one {No fix recorded for Windows build line {lines}, nor for {versions}, also affected} other {No fix recorded for Windows build lines {lines}, nor for {versions}, also affected}}",
      values: { count: 1, lines: "10.0.28000", versions: "Acme Agent 1.0" },
    });
  });

  it.each([
    [1, "Once recorded, 1 device still has no known fix."],
    [2, "Once recorded, 2 devices still have no known fix."],
  ])("says when the fix it names leaves %i Fix unknown device out (#6721)", (left, said) => {
    const counts = { exposed: 0, fix_unknown: 3, no_data: 0, accepted: 0, fixed: 0, not_affected: 0 };
    const win = row("win-01", "fix_unknown", { fixed_version: null, missing_fix_lines: ["10.0.26300"] });
    const closing = { counts, closable: false, missing_fix_lines: ["10.0.26300"] };
    const { unmount } = draw(table([win], { closing: { ...closing, fix_unknown_without_line: left } }));
    const decision = () => screen.getByTestId("ctem-case-asset-closing-decision").textContent;
    expect(decision()).toBe(`Decision needed: Record the fix of Windows build line 10.0.26300, or accept the risk on those devices. ${said}`);
    unmount();
    draw(table([win], { closing: { ...closing, fix_unknown_without_line: 0 } }));
    expect(decision()).not.toContain("no known fix");
  });

  it("says what keeps a recorded fix from being confirmed, never that no fix is known (#7280)", () => {
    const unknown = (missing: CtemCaseAssetRow["unconfirmed_fix"]) => stateReason(row("a", "fix_unknown", { unconfirmed_fix: missing }), String);
    expect(unknown({ kind: "build", systems: ["Windows 23H2"] })).toEqual({
      key: "{count, plural, one {{systems}: build not read, so its fix is not confirmed} other {{systems}: builds not read, so their fixes are not confirmed}}",
      values: { count: 1, systems: "Windows 23H2" },
    });
    expect(unknown({ kind: "range", version: "Google Chrome 159.0.8154.113", fix: "152.0.7977.82" })).toEqual({
      key: "{version} is later than the fix {fix}, but no affected range is stated, so it is not confirmed",
      values: { version: "Google Chrome 159.0.8154.113", fix: "152.0.7977.82" },
    });
    expect(unknown({ kind: "reading" }).key).toBe("No current version read on the device, so the fix its source reports is not confirmed");
    expect(unknown(null).key).toBe("Version read, no fixed version known for this product or platform");
  });

  it.each([
    [{ build: 0, range: 0, reading: 0 }, "2 devices have no known fix", "Set the fixed version of the product, or accept the risk on those devices."],
    [{ build: 1, range: 0, reading: 1 }, "the fix is not confirmed on 2 devices", "Read the current version of those devices (an inventory sync or a retest), or accept the risk on those devices."],
    [{ build: 0, range: 2, reading: 0 }, "the fix is not confirmed on 2 devices", "Have a source state the affected range, or accept the risk on those devices."],
    [{ build: 0, range: 1, reading: 0 }, "1 device has no known fix and the fix is not confirmed on 1 device", "Give what the state of each device says is missing, or accept the risk on those devices."],
  ])("asks for what is missing, never for a fix already recorded (#7280) %#", (fix_unconfirmed, blockers, decision) => {
    const counts = { exposed: 0, fix_unknown: 2, no_data: 0, accepted: 0, fixed: 0, not_affected: 0 };
    draw(table([row("a", "fix_unknown"), row("b", "fix_unknown")], { closing: { counts, closable: false, fix_unconfirmed } }));
    expect(screen.getByTestId("ctem-case-asset-closing").textContent).toContain(`No device is left to fix, but ${blockers}: a person decides.`);
    expect(screen.getByTestId("ctem-case-asset-closing-decision").textContent).toBe(`Decision needed: ${decision}`);
  });

  it("asks for what each device lacks when a build line has no fix and another fix is not confirmed (#7280)", () => {
    const counts = { exposed: 0, fix_unknown: 3, no_data: 0, accepted: 0, fixed: 0, not_affected: 0 };
    const rows = [
      row("a", "fix_unknown", { fixed_version: null, missing_fix_lines: ["10.0.26300"] }),
      row("b", "fix_unknown", { unconfirmed_fix: { kind: "build", systems: ["Windows 23H2"] } }),
      row("c", "fix_unknown", { fixed_version: null }),
    ];
    const closing = { counts, closable: false, missing_fix_lines: ["10.0.26300"], fix_unknown_without_line: 1 };
    const decision = () => screen.getByTestId("ctem-case-asset-closing-decision").textContent;
    const { unmount } = draw(table(rows, { closing: { ...closing, fix_unconfirmed: { build: 1, range: 0, reading: 0 } } }));
    expect(decision()).toBe("Decision needed: Give what the state of each device says is missing, or accept the risk on those devices.");
    unmount();
    // Nothing left to confirm: the fix of the build line is named, with what it leaves out.
    draw(table(rows, { closing: { ...closing, fix_unconfirmed: { build: 0, range: 0, reading: 0 } } }));
    expect(decision()).toBe(
      "Decision needed: Record the fix of Windows build line 10.0.26300, or accept the risk on those devices. Once recorded, 1 device still has no known fix.",
    );
  });

  it("writes a fix and its record with one Japanese term each on the card (#6721)", () => {
    const onCard = Object.entries(ja as Record<string, string>).filter(([key]) => cardSource.includes(key) || rowsSource.includes(key));
    const fix = onCard.filter(([key]) => /\b(no fix|known fix|(below|above|reach(es)?|record) the fix(es)?)\b/i.test(key));
    const recorded = onCard.filter(([key]) => /\b(fix recorded|record the fix)/i.test(key));
    expect(fix.length).toBeGreaterThan(5);
    expect(recorded.length).toBeGreaterThan(2);
    expect(fix.filter(([, text]) => !text.includes("修正版"))).toEqual([]);
    expect(recorded.filter(([, text]) => !text.includes("登録") || text.includes("記録"))).toEqual([]);
  });

  it.each([
    [1, 0, "No device is proven exposed, but the case waits for an answer on 1 device its evidence requests ask about: a person decides.", ""],
    [
      2,
      1,
      "No device is proven exposed, but the case waits for an answer on 2 devices its evidence requests ask about and 1 device has no data: a person decides.",
      " Read those devices (an inventory sync or a retest), or set them apart.",
    ],
  ])("says the case waits for an answer on the %i devices it asks about, %i with no data beside them (#7276)", (asked, unread, said, then) => {
    const rows = Array.from({ length: asked + unread }, (_, n) => row(`srv-${n}`, "no_data", { affected: false }));
    draw(table(rows, { closing: { counts: { no_data: asked + unread }, closable: false, asked, asked_no_data: asked } }));
    const closing = screen.getByTestId("ctem-case-asset-closing");
    expect(closing).toHaveAttribute("data-closable", "false");
    expect(closing.textContent).toContain(said);
    expect(screen.getByTestId("ctem-case-asset-closing-decision").textContent).toBe(`Decision needed: Answer the pending evidence requests of the case.${then}`);
  });

  it.each([
    ["fix_unknown", { fix_unconfirmed: { build: 0, range: 1, reading: 0 } }, "Have a source state the affected range, or accept the risk on those devices."],
    ["fix_unknown", {}, "Set the fixed version of the product, or accept the risk on those devices."],
    ["not_proven", {}, "Have those devices report again or retest them, else set them apart or accept the risk."],
    ["old_reading", { old_reading: { holding: 1, released: 0, stale_after_days: 30 } }, "Read those devices again (an inventory sync or a retest), or set them apart."],
  ] as const)("asks for the answer, then for the step of the other device: %s (#7276)", (state, closing, step) => {
    const rows = [row("srv-asked", "no_data", { affected: false }), row("srv-other", state)];
    draw(table(rows, { closing: { counts: { no_data: 1, [state]: 1 }, closable: false, asked: 1, asked_no_data: 1, ...closing } }));
    expect(screen.getByTestId("ctem-case-asset-closing-decision").textContent).toBe(`Decision needed: Answer the pending evidence requests of the case. ${step}`);
  });

  it("says the rows are a sample of the devices matched by software name, and nothing when all are listed (#7276)", () => {
    const rows = Array.from({ length: 10 }, (_, n) => row(`lapt-${n}`, "no_data"));
    const drawn = draw(table(rows, { matched_at_least: 88 }));
    expect(screen.getByTestId("ctem-case-asset-table-sample")).toHaveTextContent("At least 88 devices matched by software name, 10 listed here");
    drawn.unmount();
    draw(table(rows, { matched_at_least: null }));
    expect(screen.queryByTestId("ctem-case-asset-table-sample")).toBeNull();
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

  it("keeps the title line and the total on the same card, the title line first", () => {
    renderWithProviders(
      <MemoryRouter>
        <CaseAssetsCard table={table([row("mac-01", "exposed")])} titleGap={{ product: "macOS", named: "26.7.1", fixes: ["26.7.3"] }} />
      </MemoryRouter>,
    );
    const title = screen.getByTestId("ctem-case-title-version-gap");
    const total = screen.getByTestId("ctem-case-asset-table-total");
    expect(title).toHaveTextContent("The title names 26.7.1; the macOS fix recorded on this case is 26.7.3.");
    expect(title.compareDocumentPosition(total) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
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

  describe("opens on the assets still to act on (#6693)", () => {
    const SWITCH = "ctem-case-asset-table-show-settled";
    const names = () => screen.queryAllByTestId("ctem-case-asset-row").map((r) => r.querySelector("td")?.textContent);
    const mixed = () =>
      table([row("open-01", "exposed"), row("open-02", "exposed"), row("open-03", "exposed"), row("ok-01", "fixed"), row("ok-02", "fixed"), row("ok-03", "fixed")]);

    it("shows the exposed rows, and the fixed ones behind the switch with their number", () => {
      draw(mixed());
      expect(names()).toEqual(["open-01", "open-02", "open-03"]);
      expect(screen.getByRole("switch", { name: "Show settled (3)" })).toBeTruthy();
      const closing = screen.getByTestId("ctem-case-asset-closing").textContent;
      fireEvent.click(screen.getByTestId(SWITCH));
      expect(names()).toHaveLength(6);
      expect(screen.getByTestId("ctem-case-asset-closing").textContent).toBe(closing);
    });

    it("opens every row from the link the former switch wrote", () => {
      draw(mixed(), "/?at_apart=1");
      expect(names()).toHaveLength(6);
      expect(screen.getByTestId(SWITCH).getAttribute("aria-checked")).toBe("true");
    });

    it("keeps every state that still needs work in view, a state it does not know included", () => {
      const open = ["exposed", "not_proven", "old_reading", "fix_unknown", "to_check", "no_data", "mitigated", "added_later" as CtemCaseAssetRowState] as const;
      const settled = ["accepted", "closed", "fixed", "not_exposed", "not_affected"] as const;
      const view = assetRowsView(table([...open, ...settled].map((s) => row(s, s))), ASK);
      expect(view.rows.map((r) => r.state)).toEqual([...open]);
      expect(view.settled).toBe(settled.length);
    });

    it.each(["fixed", "accepted", "not_exposed", "not_affected"] as const)("shows every row and no switch when all are %s", (state) => {
      draw(table([row("a", state), row("b", state)]));
      expect(names()).toHaveLength(2);
      expect(screen.queryByTestId(SWITCH)).toBeNull();
    });

    it("draws no switch when nothing is settled", () => {
      draw(table([row("a", "exposed"), row("b", "mitigated")]));
      expect(names()).toHaveLength(2);
      expect(screen.queryByTestId(SWITCH)).toBeNull();
    });

    it("reaches the fixed rows from the State filter, the switch off", () => {
      draw(mixed(), "/?at_f_state=fixed");
      expect(names()).toEqual(["ok-01", "ok-02", "ok-03"]);
      expect((screen.getByTestId(SWITCH) as HTMLButtonElement).disabled).toBe(true);
      expect(screen.getByLabelText("Why this switch is on")).toBeTruthy();
    });

    it("finds a settled asset by its name", async () => {
      draw(mixed());
      fireEvent.change(screen.getByRole("searchbox"), { target: { value: "ok-02" } });
      await waitFor(() => expect(names()).toEqual(["ok-02"]));
    });

    it("filters the shown rows by source, and reaches the settled ones when only they have it", () => {
      const intune = [{ provider: "intune", state: "fixed" as const, last_seen: null, finding_id: null, product: "Node.js" }];
      const t = table([row("open-01", "exposed"), row("ok-01", "fixed"), row("ok-02", "fixed", { sources: intune })]);
      expect(assetRowsView(t, { ...ASK, providers: [DEFENDER] }).rows.map((r) => r.name)).toEqual(["open-01"]);
      expect(assetRowsView(t, { ...ASK, providers: ["intune"] })).toMatchObject({ rows: t.rows, everyRow: true });
    });

    it("counts the settled rows past the server's cap, and totals every asset", () => {
      const t = table([row("open-01", "exposed"), row("ok-01", "fixed")], { total: 9, more: 7, state_counts: { exposed: 1, fixed: 6, accepted: 2 } });
      draw(t);
      expect(screen.getByRole("switch", { name: "Show settled (8)" })).toBeTruthy();
      expect(screen.getByTestId("data-table-total").textContent).toMatch(/1.*9/);
      expect(screen.getByLabelText("Assets not listed")).toBeTruthy();
    });

    it.each([
      ["unlocked", "/", () => screen.getByText("Show settled (1.2K)")],
      ["locked", "/?at_f_state=fixed", () => screen.getByLabelText("Why this switch is on")],
    ])("draws a count of 1,000 or more compact, the exact one in the tooltip, %s (UX r1 B1 on #6702)", async (_, url, trigger) => {
      draw(table([row("open-01", "exposed"), row("ok-01", "fixed")], { total: 1243, more: 1241, state_counts: { exposed: 1, fixed: 1242 } }), url);
      expect(screen.getByRole("switch", { name: "Show settled (1.2K)" })).toBeTruthy();
      fireEvent.focus(trigger());
      expect((await screen.findAllByText("Exact number: 1,242")).length).toBeGreaterThan(0);
    });
  });

  describe("counts the devices of the case alone, the others in a group of their own (#6724)", () => {
    const GROUP = "ctem-case-asset-added";
    const beside = (name: string, state: CtemCaseAssetRowState, extra: Partial<CtemCaseAssetRow> = {}) => row(name, state, { on_case: false, joined: true, ...extra });
    const own = [row("m-1", "exposed"), row("m-2", "fixed"), row("m-3", "fixed")];
    const added = (total: number, extra = {}) => ({ total, more: 0, to_act_on: total, unread: false, ...extra });
    const closing = (extra = {}) => ({ counts: { exposed: 1 }, closable: true, ...extra });
    const two = (extra: Partial<CtemCaseAssetTable> = {}) =>
      table([...own, beside("j-1", "exposed"), beside("f-1", "exposed", { joined: false, added_by: "finding" })], {
        total: 3,
        to_act_on: 1,
        added: added(2),
        closing: closing({ added_left: 2, added_holding: 2, added_joined: 1, added_finding: 1 }),
        ...extra,
      });
    const names = (id: string) => screen.queryAllByTestId(id).map((r) => r.querySelector("td")?.textContent);
    const totalText = () => screen.getByTestId("ctem-case-asset-table-total").textContent;

    it.each(["/", "/?at_apart=1", "/?at_q=m-2", "/?at_f_state=fixed", "/?at_f_source=intune"])("gives one total whatever is shown, at %s", (url) => {
      draw(two(), url);
      expect(totalText()).toBe("3 devices on this case, 1 to act on");
      expect(screen.getByText("Not on this case (2)")).toBeTruthy();
      expect(names("ctem-case-asset-row")).not.toContain("j-1");
    });

    it("lists the others with what added each, open while one is to act on", () => {
      draw(two());
      expect(names("ctem-case-asset-row")).toEqual(["m-1"]);
      expect(names("ctem-case-asset-added-row").sort()).toEqual(["f-1", "j-1"]);
      const group = within(screen.getByTestId(GROUP));
      expect((screen.getByTestId(GROUP) as HTMLDetailsElement).open).toBe(true);
      expect(group.getByText("Below the fix in the inventory")).toBeTruthy();
      expect(group.getByText("Named by a finding")).toBeTruthy();
      expect(screen.getByTestId("ctem-case-asset-added-note").textContent).toMatch(/not on the case's ticket, and a risk accepted on the case does not cover them\.$/);
    });

    it("folds the group once nothing in it is to act on, and draws none when nothing is added", () => {
      const { unmount } = draw(table([...own, beside("l-1", "fixed", { joined: false, added_by: "validation" })], { total: 3, added: added(1, { to_act_on: 0 }) }));
      expect((screen.getByTestId(GROUP) as HTMLDetailsElement).open).toBe(false);
      expect(screen.getByTestId("ctem-case-asset-added-note").textContent).toMatch(/^No issue of this case names this device: it is not/);
      unmount();
      draw(table([row("m-1", "exposed")], { added: added(0) }));
      expect(screen.queryByTestId(GROUP)).toBeNull();
      expect(totalText()).toBe("1 device on this case, 1 to act on");
    });

    it("names the two groups in the closing line", () => {
      draw(two());
      expect(screen.getByTestId("ctem-case-asset-closing").textContent).toBe(
        "What closes this case: Closes when the sources stop reporting it on 1 device. The close also waits for 2 devices not on this case: 1 the inventory reads below the fix and 1 with a finding still open.",
      );
    });

    it.each([
      [{ added_holding: 1, added_joined: 1 }, /Every device of the case is fixed, not affected or accepted\. The close also waits for 1 device not on this case/],
      [{ added_left: 1, added_free: 1 }, /Every device of the case .*: the case closes at its next check\. 1 device not on this case does not hold the close\.$/],
      [{}, /Every device is fixed, not affected or accepted: the case closes at its next check\.$/],
    ])("never says the case closes while a device beside it holds it, %o", (counts, said) => {
      draw(table([row("m-1", "fixed")], { closing: { counts: {}, closable: true, ...counts } }));
      expect(screen.getByTestId("ctem-case-asset-closing").textContent).toMatch(said);
    });

    it.each([
      [0, "Read the devices that are not on this case again."],
      [2, "Set the fixed version of the product for the devices that are not on this case."],
      [1, "Set the fixed version of the product for the devices that are not on this case and lack one, and read the others again."],
    ])("asks a person only for what they can do beside the case, %i of 2 with no known fix", (noFix, said) => {
      const counts = { added_left: 2, added_holding: 2, added_joined: 2, added_unsettled: 2, added_fix_unknown: noFix };
      draw(table([row("m-1", "fixed")], { closing: { counts: {}, closable: false, ...counts } }));
      expect(screen.getByTestId("ctem-case-asset-closing").getAttribute("data-closable")).toBe("false");
      expect(screen.getByTestId("ctem-case-asset-closing-decision").textContent).toBe(`Decision needed: ${said}`);
    });

    it("says an accepted risk does not cover them", () => {
      draw(two({ closing: closing({ accepted: true, accepted_until: null, added_left: 2 }) }));
      expect(screen.getByTestId("ctem-case-asset-closing").textContent).toMatch(/The acceptance does not cover 2 devices not on this case, still to act on\.$/);
    });

    it.each([
      [0, 1, "Every device of the case is fixed, not affected or accepted: the case is closed. 1 device not on this case is still to act on."],
      [0, 0, "Every device of the case is fixed, not affected or accepted: the case is closed."],
      [2, 1, "The case is closed, but 2 devices of the case are still to act on. 1 device not on this case is still to act on."],
    ])("says a resolved case is closed, never that it will close, %i left on it and %i beside it", (case_left, added_left, said) => {
      draw(two({ closing: closing({ closed: true, case_left, added_left }) }));
      expect(screen.getByTestId("ctem-case-asset-closing").textContent).toBe(`What closes this case: ${said}`);
      expect(screen.queryByTestId("ctem-case-asset-closing-decision")).toBeNull();
    });

    it.each([
      [0, 1, 0, "The case is closed. The source ignored or deleted the finding on 1 device: nothing proves it fixed there."],
      [
        1,
        2,
        1,
        "The case is closed, but 1 device of the case is still to act on. The source ignored or deleted the finding on 2 devices: nothing proves it fixed there. 1 device not on this case is still to act on.",
      ],
    ])("says a source dropped the finding, never that it is left to act on, %i left, %i dropped, %i beside it (#6858)", (case_left, case_dropped, added_left, said) => {
      draw(two({ closing: closing({ closed: true, case_left, case_dropped, added_left }) }));
      expect(screen.getByTestId("ctem-case-asset-closing").textContent).toBe(`What closes this case: ${said}`);
    });

    it.each([
      ["exposed" as const, "Closes when 1 device reaches 22.0.0 or later. Also: 7 devices are not listed here and were not read."],
      ["fixed" as const, "No device listed here is left to fix, but 7 devices are not listed here and were not read: the case stays open."],
    ])("names the devices past the read's cap in the closing line, over a row %s", (state, said) => {
      const left = state === "fixed" ? 7 : 8;
      draw(table([row("m-1", state, { sources: [], fixed_version: "22.0.0" })], { total: 8, to_act_on: left, closing: { counts: {}, closable: false, not_listed: 7 } }));
      expect(screen.getByTestId("ctem-case-asset-closing").textContent).toBe(`What closes this case: ${said}`);
      expect(screen.getByTestId("ctem-case-asset-closing").getAttribute("data-closable")).toBe("false");
      expect(totalText()).toBe(`8 devices on this case, ${left} to act on`);
    });

    it.each([
      [1, 0, "1 device is not listed here and was not read: the acceptance covers it too."],
      [20, 0, "20 devices are not listed here and were not read: the acceptance covers them too."],
      [20, 2, "20 devices are not listed here and were not read: the acceptance covers them too. The acceptance does not cover 2 devices not on this case, still to act on."],
    ])("says an accepted risk covers the %i devices past the read's cap, %i beside the case", (not_listed, added_left, said) => {
      const total = 1 + not_listed;
      draw(table([row("m-1", "accepted")], { total, to_act_on: 0, closing: { counts: {}, closable: false, accepted: true, accepted_until: null, not_listed, added_left } }));
      expect(screen.getByTestId("ctem-case-asset-closing").textContent).toBe(
        `What closes this case: The risk is accepted: the case reopens when the acceptance ends, unless the devices are fixed. ${said}`,
      );
      expect(totalText()).toBe(`${total} devices on this case, 0 to act on`);
    });

    it("says the group was not read past the cap, never 0", () => {
      draw(table([row("m-1", "exposed")], { total: 8, to_act_on: 8, added: added(0, { unread: true }) }));
      expect(totalText()).toBe("8 devices on this case, 8 to act on");
      expect(screen.getByTestId("data-table-total").textContent).toMatch(/8/);
      expect(screen.getByTestId("ctem-case-asset-added-unread").textContent).toMatch(/were not looked for/);
      expect(screen.queryByTestId(GROUP)).toBeNull();
    });

    it("draws its numbers compact from 1,000, the exact ones in a tooltip", async () => {
      draw(two({ total: 1240, to_act_on: 1100, added: added(1248) }));
      expect(totalText()).toContain("1.2K devices on this case, 1.1K to act on");
      expect(screen.getByText("Not on this case (1.2K)")).toBeTruthy();
      fireEvent.focus(within(screen.getByTestId("ctem-case-asset-table-total")).getByLabelText("Exact numbers"));
      expect((await screen.findAllByText("1,240 devices on this case, 1,100 to act on")).length).toBeGreaterThan(0);
    });

    it("reads every row as the case's on an older API", () => {
      draw(table([row("a", "exposed"), row("b", "exposed")]));
      expect(totalText()).toBe("2 devices on this case, 2 to act on");
      expect(screen.queryByTestId(GROUP)).toBeNull();
    });

    it.each(["fr", "es", "ja"] as const)("is written in %s", (locale) => {
      renderWithProviders(
        <MemoryRouter>
          <CaseAssetsCard table={two()} />
        </MemoryRouter>,
        { locale },
      );
      const text = screen.getByTestId("ctem-case-asset-table").textContent ?? "";
      for (const english of ["on this case", "The close also", "Named by", "Below the fix", "Why it is"]) expect(text).not.toContain(english);
    });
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
    // #6698: a source that only lists the asset is named, and its finding is never said open.
    const listed = { ...row("g", "exposed").sources[0], provider: "openaev", state: "listed" as const };
    const waiting = { ...checkRow("g", "to_check", null), sources: [listed] };
    expect(stateReason(waiting, (p) => p)).toEqual({ key: "{source} lists it, no open port read on it yet", values: { source: "openaev" } });
    expect(sourceStateLabel(listed)).toBe("Listed only (finding)");
    expect(shortReason(waiting)).toBe("Not checked yet (to check reason)");
    expect(shortReason(checkRow("d", "to_check", "unnamed"))).toBe("Failed, asset not named (to check reason)");
    expect(shortReason(checkRow("f", "to_check", null))).toBe("Not checked yet (to check reason)");
  });

  it("asks for a check on the devices none covers", () => {
    draw(checkTable([checkRow("srv-01", "exposed", "failed"), checkRow("srv-02", "to_check", null)], { checked: 1, to_check: 1 }));
    expect(screen.getByTestId("ctem-case-asset-closing").textContent).toContain(
      "Closes when a new check no longer finds the exposure on 1 device and a check clears 1 device still to check.",
    );
  });

  it("settles a device the case closed, says why, and never calls it fixed (#7240)", async () => {
    const at = "2026-12-20T09:30:00Z";
    const closed = (name: string, reason: string | null) => checkRow(name, "closed", null, { state_at: at, closed_on_case: { at, reason } });
    const rows = [checkRow("srv-01", "to_check", null), closed("srv-02", "no longer holds: silent_everywhere")];
    draw({ ...checkTable(rows, { evaluation: 1 }), state_counts: { to_check: 1, closed: 1 } });
    expect(screen.queryByText("srv-02")).toBeNull();
    expect(screen.getByTestId("ctem-case-asset-closing").textContent).toBe(
      "What closes this case: Closes by itself when the daily inventory evaluation finds the gap ended on 1 device.",
    );
    const key = (r: CtemCaseAssetRow) => stateReason(r, provider).key;
    expect(key(rows[1])).toBe("Closed on {date}: no source sees the device, it is offline, which does not prove a fix");
    expect(key(closed("a", "recovered on the control read: Defender read at 2026"))).toBe("Closed on {date}: the read of the control no longer lists the device");
    expect(key(closed("b", "closed at source: x 1"))).toBe("Every issue of the case on this device is closed since {date}, which does not prove a fix");
    expect(key(checkRow("c", "closed", null))).toBe("Every issue of the case on this device is closed, which does not prove a fix");
  });

  it("names each thing that ends the open issues, and promises no close by itself then (#7240)", () => {
    draw(checkTable([checkRow("srv-01", "to_check", null), checkRow("srv-02", "to_check", null)], { evaluation: 1, control_read: 1 }));
    const text = screen.getByTestId("ctem-case-asset-closing").textContent;
    expect(text).toContain("Closes when the daily inventory evaluation finds the gap ended on 1 device and the read of the control no longer lists 1 device and a validation confirms it.");
  });

  it("never says every device is fixed once the case closed one (#7240)", () => {
    const t = checkTable([checkRow("srv-01", "closed", null)], {});
    draw({ ...t, closing: { ...t.closing!, counts: { closed: 1 } } });
    expect(screen.getByTestId("ctem-case-asset-closing").textContent).toBe("What closes this case: No device of the case is left to act on.");
  });

  it("says a resolved case is closed, and names what no check proves", () => {
    const { unmount } = draw(checkTable([checkRow("srv-01", "fixed", "passed")], { closed: true }));
    expect(screen.getByTestId("ctem-case-asset-closing").textContent).toContain("the case is closed.");
    unmount();
    draw(checkTable([checkRow("srv-01", "to_check", null)], { closed: true, unproven: 1 }));
    expect(screen.getByTestId("ctem-case-asset-closing").textContent).toContain("no check proves it fixed on 1 device.");
  });
});
