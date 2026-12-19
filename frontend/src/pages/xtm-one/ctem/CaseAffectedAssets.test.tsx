// The "Affected assets" card of a case (#1176 slice 3b): one row per asset the
// visible issues name, with the version it runs from the asset inventory on an
// upgrade case, "Version source: none yet" otherwise, never a software inventory ask.

import { describe, expect, it } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";
import type { CtemCaseAffectedAssets } from "@/hooks/api/useCtemCasesApi";
import { affectedAssetCaps, CaseAffectedAssets, SHOW_APART_PARAM, SHOW_FIXED_PARAM, shownAssets } from "./CaseAffectedAssets";

function draw(data: CtemCaseAffectedAssets | undefined, paired = false, url = "/") {
  return renderWithProviders(
    <MemoryRouter initialEntries={[url]}>
      <CaseAffectedAssets data={data} paired={paired} />
    </MemoryRouter>,
  );
}

const FROM_INVENTORY: CtemCaseAffectedAssets = {
  version_source: "inventory",
  asset_count: 2,
  more_assets: 0,
  assets: [
    {
      name: "web-01",
      issue_count: 2,
      open_issue_count: 2,
      kev: true,
      max_cvss: 9.8,
      in_inventory: true,
      asset_id: "a1",
      versions: ["8.0.1", "unknown"],
      sources: ["intune", "sbom"],
      status: "below_fixed",
    },
    { name: "db-01", issue_count: 1, open_issue_count: 0, kev: false, max_cvss: null, in_inventory: false },
  ],
};

describe("CaseAffectedAssets (#1176 slice 3b)", () => {
  it("lists each asset with its running version, its status and its sources", () => {
    const { container } = draw(FROM_INVENTORY);
    const rows = screen.getAllByTestId("ctem-case-affected-asset-row");
    expect(rows).toHaveLength(2);
    const web = rows.find((r) => within(r).queryByText("web-01"))!;
    expect(within(web).getByText("8.0.1, Unknown")).toBeInTheDocument();
    expect(within(web).getByText("Below fix")).toBeInTheDocument();
    // Sources as the shared marks of the Running versions card, names for screen readers (UX r2 B1 on #1324).
    const marks = within(web).getAllByTestId("ctem-case-version-source");
    expect(marks.map((m) => m.textContent)).toEqual(["Microsoft Intune", "SBOM"]);
    expect(within(web).queryByText("Microsoft Intune, SBOM")).toBeNull();
    const db = rows.find((r) => within(r).queryByText("db-01"))!;
    expect(within(db).getByText("Not in the inventory")).toBeInTheDocument();
    expect(screen.queryByTestId("ctem-case-affected-assets-no-version")).toBeNull();
    expect(container.textContent).not.toMatch(/tech stack/i);
  });

  it("shows the CVSS version beside an asset's max CVSS when the row names it (#4442)", () => {
    draw({
      version_source: "inventory",
      asset_count: 2,
      more_assets: 0,
      assets: [
        { name: "web-01", issue_count: 1, open_issue_count: 1, kev: false, max_cvss: 8.4, max_cvss_version: "4", in_inventory: false },
        { name: "db-01", issue_count: 1, open_issue_count: 1, kev: false, max_cvss: 7.5, in_inventory: false },
      ],
    });
    const rows = screen.getAllByTestId("ctem-case-affected-asset-row");
    const web = rows.find((r) => within(r).queryByText("web-01"))!;
    expect(within(web).getByText("8.4 (v4)")).toBeInTheDocument();
    const db = rows.find((r) => within(r).queryByText("db-01"))!;
    expect(within(db).getByText("7.5")).toBeInTheDocument();
  });

  it("opens the asset overview from an inventory asset, and nothing from an asset outside it (CTEM-20-UI)", () => {
    draw(FROM_INVENTORY);
    const rows = screen.getAllByTestId("ctem-case-affected-asset-row");
    const web = rows.find((r) => within(r).queryByText("web-01"))!;
    expect(within(web).getByRole("link").getAttribute("href")).toBe("/ctem/inventory/assets/a1");
    const db = rows.find((r) => within(r).queryByText("db-01"))!;
    expect(within(db).queryByRole("link")).toBeNull();
  });

  it("opens an inventory asset that does not run the case's product and says the product is not seen there (#4039)", () => {
    draw({
      version_source: "inventory",
      asset_count: 3,
      more_assets: 0,
      assets: [
        { name: "laptop-01", issue_count: 1, open_issue_count: 1, kev: false, max_cvss: null, in_inventory: true, product_read: true, asset_id: "a1", versions: ["26.10.0"], status: "below_fixed" },
        { name: "OpenCTI-Platform/opencti", issue_count: 1, open_issue_count: 1, kev: false, max_cvss: null, in_inventory: true, product_read: false, asset_id: "a2" },
        { name: "ghost-01", issue_count: 1, open_issue_count: 1, kev: false, max_cvss: null, in_inventory: false, product_read: false },
      ],
    });
    const rows = screen.getAllByTestId("ctem-case-affected-asset-row");
    const row = (name: string) => rows.find((r) => within(r).queryByText(name))!;
    expect(within(row("laptop-01")).getByText("26.10.0")).toBeInTheDocument();
    const repo = row("OpenCTI-Platform/opencti");
    expect(within(repo).getByRole("link").getAttribute("href")).toBe("/ctem/inventory/assets/a2");
    expect(within(repo).getByText("Product not seen on this asset")).toBeInTheDocument();
    expect(within(repo).queryByText("Not in the inventory")).toBeNull();
    const ghost = row("ghost-01");
    expect(within(ghost).getByText("Not in the inventory")).toBeInTheDocument();
    expect(within(ghost).queryByRole("link")).toBeNull();
  });

  it("says several inventory assets match a name two inventory assets carry, never that it is not in the inventory (#4417)", () => {
    draw({
      version_source: "inventory",
      asset_count: 2,
      more_assets: 0,
      assets: [
        { name: "srv-01", issue_count: 1, open_issue_count: 1, kev: false, max_cvss: null, in_inventory: false, ambiguous: true, inventory_matches: 2 },
        { name: "ghost-01", issue_count: 1, open_issue_count: 1, kev: false, max_cvss: null, in_inventory: false },
      ],
    });
    const rows = screen.getAllByTestId("ctem-case-affected-asset-row");
    const row = (name: string) => rows.find((r) => within(r).queryByText(name))!;
    const twin = row("srv-01");
    expect(within(twin).getByText("Several matches")).toBeInTheDocument();
    expect(within(twin).queryByText("Not in the inventory")).toBeNull();
    // None of the matches is guessed: the row opens nothing.
    expect(within(twin).queryByRole("link")).toBeNull();
    expect(within(row("ghost-01")).getByText("Not in the inventory")).toBeInTheDocument();
  });

  it("keeps the routed inventory row to one tab stop, the source marks included (UX r1 B1 on #1361)", () => {
    draw(FROM_INVENTORY);
    const rows = screen.getAllByTestId("ctem-case-affected-asset-row");
    const web = rows.find((r) => within(r).queryByText("web-01"))!;
    const focusable = Array.from(web.querySelectorAll<HTMLElement>("a[href], button, input, select, textarea, [tabindex]")).filter(
      (el) => el.tabIndex >= 0,
    );
    expect(focusable).toHaveLength(1);
    expect(focusable[0].tagName).toBe("A");
    for (const mark of within(web).getAllByTestId("ctem-case-version-source")) expect(mark.tabIndex).toBe(-1);
  });

  it("says the version source is none yet, with no version column, when the inventory gives none", () => {
    const { container } = draw({
      version_source: "none",
      asset_count: 1,
      more_assets: 0,
      assets: [{ name: "web-01", issue_count: 1, open_issue_count: 1, kev: false, max_cvss: 7.5 }],
    });
    expect(screen.getByTestId("ctem-case-affected-assets-no-version").textContent).toBe("Version source: none yet");
    expect(screen.queryByRole("columnheader", { name: /Running version/ })).toBeNull();
    expect(container.textContent).not.toMatch(/tech stack/i);
  });

  it("names the sources the analyst read the version from when the inventory gives none (#6263, UX r1 B1 on #6269)", () => {
    const { container } = renderWithProviders(
      <MemoryRouter>
        <CaseAffectedAssets
          analystSources={["Ivanti advisory page", "Defender software inventory"]}
          data={{
            version_source: "none",
            asset_count: 1,
            more_assets: 0,
            assets: [{ name: "web-01", issue_count: 1, open_issue_count: 1, kev: false, max_cvss: 7.5 }],
          }}
        />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("ctem-case-affected-assets-no-version").textContent).toBe(
      "Version source: read by the analyst from Ivanti advisory page and Defender software inventory",
    );
    expect(container.textContent).not.toMatch(/Exposure/);
    expect(container.textContent).not.toMatch(/tech stack/i);
  });

  it("cuts a long asset name and version with a tooltip under a 4xl table, whole from it and when paired (UX r2 B4 on #2758)", () => {
    const longName = "lapt-fili-0001.corp.example-subsidiary.internal.net";
    const longData: CtemCaseAffectedAssets = {
      ...FROM_INVENTORY,
      assets: [{ ...FROM_INVENTORY.assets[0], name: longName, versions: ["18.20.4-lts.windows-x64-msi"], status: undefined }],
    };
    // Asset is the fill column in both layouts (#5911): a block cut at the width the others leave. Stacked, the version
    // is capped below the 896 px container width and whole from it, so 1080 never scrolls sideways (UX r2 B4 on #2758).
    expect(affectedAssetCaps(false)).toEqual({ asset: "block", version: "max-w-[10rem] @4xl:max-w-none" });
    // Paired: the versions already fit a half, drawn whole on one line, never cut.
    expect(affectedAssetCaps(true)).toEqual({ asset: "block", version: "whitespace-nowrap" });
    // The whole text stays in the cell in both layouts (the tooltip names it when cut).
    for (const paired of [false, true]) {
      const view = draw(longData, paired);
      expect(within(view.container).getByText(longName)).toBeInTheDocument();
      expect(within(view.container).getByText("18.20.4-lts.windows-x64-msi")).toBeInTheDocument();
      view.unmount();
    }
  });

  it("gives the free width to the Asset name column, never to the icon-only Sources column (design standards s.3, #5911)", () => {
    const view = draw(FROM_INVENTORY);
    const fillHeaders = Array.from(view.container.querySelectorAll('th[data-fill="fill"]'));
    expect(fillHeaders).toHaveLength(1);
    expect(fillHeaders[0]).toHaveTextContent("Asset");
    const sourcesHeader = Array.from(view.container.querySelectorAll("th")).find((th) => th.textContent?.includes("Sources"));
    expect(sourcesHeader).toHaveAttribute("data-fill", "fit");
  });

  it("draws every mark of an asset seen by three sources in its one Sources cell (UX r1 B2 on #5916)", () => {
    draw({
      ...FROM_INVENTORY,
      assets: [{ ...FROM_INVENTORY.assets[0], sources: ["intune", "sbom", "defender"] }],
    });
    const row = screen.getByTestId("ctem-case-affected-asset-row");
    const marks = within(row).getAllByTestId("ctem-case-version-source");
    expect(marks).toHaveLength(3);
    expect(marks[0].parentElement).toBe(marks[2].parentElement);
  });

  // A patch case (#3885): the exposed assets by default, the fixed ones behind a switch, the version's reading named.
  const PATCH_CASE: CtemCaseAffectedAssets = {
    version_source: "inventory",
    asset_count: 3,
    more_assets: 0,
    exposed_count: 2,
    fixed_count: 1,
    joined_count: 1,
    assets: [
      {
        ...FROM_INVENTORY.assets[0],
        version_reading: { sources: ["intune"], synced_at: "2026-12-04T10:00:00Z" },
      },
      {
        name: "lapt-02",
        issue_count: 0,
        open_issue_count: 0,
        kev: false,
        max_cvss: null,
        in_inventory: true,
        asset_id: "a2",
        versions: ["8.0.0"],
        sources: ["defender"],
        status: "below_fixed",
        joined_from: "inventory",
        version_reading: { sources: ["defender"], synced_at: "2026-12-03T10:00:00Z" },
      },
      {
        name: "web-02",
        issue_count: 1,
        open_issue_count: 1,
        kev: false,
        max_cvss: 7.5,
        in_inventory: true,
        asset_id: "a3",
        versions: ["9.1.0"],
        sources: ["intune"],
        status: "fixed",
        version_reading: { sources: ["intune"], synced_at: "2026-12-05T08:00:00Z" },
      },
    ],
  };

  it("lists only the exposed assets of a patch case, the fixed ones behind a switch (#3885)", () => {
    draw(PATCH_CASE);
    let names = screen.getAllByTestId("ctem-case-affected-asset-row").map((r) => r.textContent ?? "");
    expect(names).toHaveLength(2);
    expect(names.some((n) => n.includes("web-02"))).toBe(false);
    expect(names.some((n) => n.includes("lapt-02"))).toBe(true);
    fireEvent.click(screen.getByTestId("ctem-case-affected-assets-show-fixed"));
    names = screen.getAllByTestId("ctem-case-affected-asset-row").map((r) => r.textContent ?? "");
    expect(names).toHaveLength(3);
    expect(names.some((n) => n.includes("web-02"))).toBe(true);
  });

  it("keeps the switch in the URL, so a reload or a shared link lists the fixed assets (UX r1 B1 on #3902)", () => {
    expect(SHOW_FIXED_PARAM).toBe("a_fixed");
    draw(PATCH_CASE, false, `/?${SHOW_FIXED_PARAM}=1`);
    const names = screen.getAllByTestId("ctem-case-affected-asset-row").map((r) => r.textContent ?? "");
    expect(names).toHaveLength(3);
    expect(names.some((n) => n.includes("web-02"))).toBe(true);
    expect(screen.getByTestId("ctem-case-affected-assets-show-fixed").getAttribute("aria-checked")).toBe("true");
  });

  it("names the newest reading of each version: its source and sync date (#3885 point 4)", () => {
    draw(PATCH_CASE);
    const synced = screen.getAllByTestId("ctem-case-affected-asset-synced");
    expect(synced).toHaveLength(2);
    const labels = synced.map((s) => s.getAttribute("aria-label") ?? "");
    expect(labels.some((l) => l.startsWith("Version source: Microsoft Intune, synced "))).toBe(true);
  });

  it("keeps every asset and no switch on a case that does not count fixed assets", () => {
    draw({ ...FROM_INVENTORY, assets: [{ ...FROM_INVENTORY.assets[0], status: "fixed" }, FROM_INVENTORY.assets[1]] });
    expect(screen.getAllByTestId("ctem-case-affected-asset-row")).toHaveLength(2);
    expect(screen.queryByTestId("ctem-case-affected-assets-show-fixed")).toBeNull();
    expect(shownAssets(PATCH_CASE.assets, false).map((a) => a.name)).toEqual(["web-01", "lapt-02"]);
    expect(shownAssets(PATCH_CASE.assets, true)).toHaveLength(3);
  });

  // A multi-product patch case (#4331): a member running none of the affected products is set apart.
  const WITH_APART: CtemCaseAffectedAssets = {
    ...PATCH_CASE,
    asset_count: 4,
    not_affected_count: 1,
    assets: [
      ...PATCH_CASE.assets,
      {
        name: "mac-09",
        issue_count: 1,
        open_issue_count: 1,
        kev: true,
        max_cvss: 8.8,
        in_inventory: true,
        product_read: false,
        asset_id: "a9",
        affected: false,
        apart_reason: "product_not_seen",
        asset_seen: [{ source: "intune", seen_at: "2026-11-23T09:00:00Z" }],
      },
    ],
  };

  it("sets apart a member running no affected product, behind its own switch and out of the total (#4331)", () => {
    draw(WITH_APART);
    let names = screen.getAllByTestId("ctem-case-affected-asset-row").map((r) => r.textContent ?? "");
    expect(names).toHaveLength(2);
    expect(names.some((n) => n.includes("mac-09"))).toBe(false);
    fireEvent.click(screen.getByTestId("ctem-case-affected-assets-show-apart"));
    names = screen.getAllByTestId("ctem-case-affected-asset-row").map((r) => r.textContent ?? "");
    expect(names).toHaveLength(3);
    const apart = screen.getAllByTestId("ctem-case-affected-asset-row").find((r) => within(r).queryByText("mac-09"))!;
    expect(within(apart).getByText("Not affected: product not seen")).toBeInTheDocument();
    expect(shownAssets(WITH_APART.assets, true, false)).toHaveLength(3);
  });

  it("keeps the not-affected switch in the URL (#4331)", () => {
    expect(SHOW_APART_PARAM).toBe("a_apart");
    draw(WITH_APART, false, `/?${SHOW_APART_PARAM}=1`);
    expect(screen.getByTestId("ctem-case-affected-assets-show-apart").getAttribute("aria-checked")).toBe("true");
  });

  it("dates a row with no product reading by the asset's newest sighting, and names an older disagreeing reading (#4331)", () => {
    const older = { sources: ["defender"], synced_at: "2026-11-20T08:00:00Z", versions: ["7.9.0"] };
    draw(
      {
        ...WITH_APART,
        assets: WITH_APART.assets.map((a) => (a.name === "web-01" ? { ...a, older_readings: [older] } : a)),
      },
      false,
      `/?${SHOW_APART_PARAM}=1`,
    );
    const labels = screen.getAllByTestId("ctem-case-affected-asset-synced").map((s) => s.getAttribute("aria-label") ?? "");
    expect(labels.some((l) => l.startsWith("Asset last seen by Microsoft Intune on "))).toBe(true);
    expect(labels.some((l) => l.includes("; Older reading: ") && l.endsWith(": 7.9.0"))).toBe(true);
  });

  describe("Other name column (#5869)", () => {
    const WITH_ALIASES: CtemCaseAffectedAssets = {
      version_source: "none",
      asset_count: 3,
      more_assets: 0,
      assets: [
        {
          name: "lapt-fili-0062",
          issue_count: 2,
          open_issue_count: 2,
          kev: true,
          max_cvss: null,
          in_inventory: true,
          asset_id: "a1",
          aliases: ["50d26d6f-32d9-4b8c-8633-8e3477f6e120"],
        },
        {
          name: "web-01",
          issue_count: 1,
          open_issue_count: 1,
          kev: false,
          max_cvss: null,
          in_inventory: true,
          asset_id: "a2",
          aliases: ["e869cfb8-c7c9-4059-be0c-44c7daf4f853", "web-01.corp.example"],
        },
        { name: "db-01", issue_count: 1, open_issue_count: 1, kev: false, max_cvss: null, in_inventory: false },
      ],
    };

    it("shows readable other names in their own column, never an identifier nor an Also named line", () => {
      const { container } = draw(WITH_ALIASES);
      const headers = screen.getAllByRole("columnheader").map((h) => h.textContent ?? "");
      const assetAt = headers.findIndex((h) => h.startsWith("Asset"));
      expect(headers[assetAt + 1]).toMatch(/^Other name/);
      const rows = screen.getAllByTestId("ctem-case-affected-asset-row");
      const web = rows.find((r) => within(r).queryByText("web-01"))!;
      expect(within(web).getByText("web-01.corp.example")).toBeInTheDocument();
      expect(container.textContent).not.toMatch(/Also named/);
      expect(container.textContent).not.toMatch(/50d26d6f|e869cfb8/);
    });

    it("draws no Other name column when every alias is an identifier", () => {
      draw({ ...WITH_ALIASES, assets: WITH_ALIASES.assets.filter((a) => a.name !== "web-01") });
      expect(screen.queryByRole("columnheader", { name: /Other name/ })).toBeNull();
    });

    it("joins several other names with a comma, ja with 、, never a conjunction (UX r1 B2 on #5874)", () => {
      const two: CtemCaseAffectedAssets = {
        ...WITH_ALIASES,
        assets: [{ ...WITH_ALIASES.assets[1], aliases: ["deadbeef", "10.0.0.12"] }],
      };
      const cellText = () =>
        screen
          .getAllByTestId("ctem-case-affected-asset-row")
          .map((r) => r.textContent ?? "")
          .join(" ");
      const en = draw(two);
      expect(cellText()).toContain("deadbeef, 10.0.0.12");
      en.unmount();
      for (const locale of ["fr", "es"] as const) {
        const view = renderWithProviders(
          <MemoryRouter>
            <CaseAffectedAssets data={two} />
          </MemoryRouter>,
          { locale },
        );
        expect(cellText()).toContain("deadbeef, 10.0.0.12");
        expect(cellText()).not.toMatch(/deadbeef (et|y) /);
        view.unmount();
      }
      renderWithProviders(
        <MemoryRouter>
          <CaseAffectedAssets data={two} />
        </MemoryRouter>,
        { locale: "ja" },
      );
      expect(cellText()).toContain("deadbeef、10.0.0.12");
    });

    it("still finds an asset by an identifier alias in the search", async () => {
      draw(WITH_ALIASES);
      fireEvent.change(screen.getByRole("searchbox"), { target: { value: "50d26d6f" } });
      // The DataTable applies its search after a short debounce.
      await waitFor(() => expect(screen.getAllByTestId("ctem-case-affected-asset-row")).toHaveLength(1));
      const rows = screen.getAllByTestId("ctem-case-affected-asset-row");
      expect(within(rows[0]).getByText("lapt-fili-0062")).toBeInTheDocument();
    });
  });

  it("draws nothing when no visible issue names an asset", () => {
    draw({ version_source: "none", asset_count: 0, more_assets: 0, assets: [] });
    expect(screen.queryByTestId("ctem-case-affected-assets")).toBeNull();
    draw(undefined);
    expect(screen.queryByTestId("ctem-case-affected-assets")).toBeNull();
  });
});
