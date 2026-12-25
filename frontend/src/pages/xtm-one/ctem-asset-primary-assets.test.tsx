// "Primary assets it supports" of the asset page (#6623): read from the asset's stored links, then from the names a
// person typed, each primary asset once with every path that leads to it.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";
import { primaryAssetLinkKey, type AssetPrimaryAssetLink } from "@/hooks/api/useInventoryApi";
import CtemAssetDetail from "./CtemAssetDetail";
import { primaryAssetPath } from "./ctem/inventory";

type ProfileEntry = { name: string; asset_names?: string[] };

const state = vi.hoisted(() => ({
  links: undefined as unknown,
  profile: undefined as unknown,
  assetLoading: false,
}));

vi.mock("@/hooks/api/useInventoryApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useInventoryApi")>()),
  useCanonicalAsset: () => ({
    isLoading: state.assetLoading,
    isError: false,
    refetch: () => undefined,
    data: state.assetLoading
      ? undefined
      : {
          id: "asset-1",
          name: "web-01",
          category: "host",
          subcategory: "",
          criticality: null,
          internet_facing: null,
          owner: null,
          os_family: null,
          os_version: null,
          sources: ["manual"],
          software_count: 0,
          merged_on: [],
          fields: {},
          explanation: "",
          possible_matches: [],
          records: [],
          software: { items: [], total: 0, offset: 0, limit: 25 },
          ...(state.links ? { primary_assets: state.links } : {}),
        },
  }),
  useImportAssetSbom: () => ({ isPending: false, mutate: () => undefined }),
  useRecordAssetDecision: () => ({ isPending: false, mutate: () => undefined }),
}));

vi.mock("@/hooks/api/useCtemCasesApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useCtemCasesApi")>()),
  useCtemCasesForAsset: () => ({ isLoading: false, isError: false, data: { cases: [] }, refetch: () => undefined }),
}));

vi.mock("@/hooks/api/useOrganizationContextApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useOrganizationContextApi")>()),
  useOrganizationContext: () => ({
    data: state.profile ? { profile: { primary_assets: state.profile, assets_exposure: [] } } : undefined,
  }),
}));

vi.mock("@/hooks/useAuth", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/useAuth")>()),
  useAuth: () => ({ isAdmin: false }),
}));

vi.mock("./ctem/InventoryEntryDialog", () => ({ InventoryEntryDialog: () => null }));

const EMPTY = "This asset is linked to no primary asset.";

function link(over: Partial<AssetPrimaryAssetLink> = {}): AssetPrimaryAssetLink {
  return { primary_asset: "customer payments", through: "web-01", through_kind: "asset", source: "rule", roles: [], ...over };
}

/** The section of a page whose asset holds *links* and whose profile holds *profile*. */
function renderSection(links: AssetPrimaryAssetLink[] | undefined, profile: ProfileEntry[] | undefined) {
  state.links = links;
  state.profile = profile;
  renderWithProviders(
    <MemoryRouter initialEntries={["/ctem/inventory/assets/asset-1"]}>
      <Routes>
        <Route path="/ctem/inventory/assets/:id" element={<CtemAssetDetail />} />
      </Routes>
    </MemoryRouter>,
  );
  return screen.getByTestId("ctem-asset-section-asset-primary-assets");
}

const paths = (section: HTMLElement) => within(section).getAllByTestId("ctem-asset-primary-asset-path").map((el) => el.textContent);
const heading = (section: HTMLElement) => within(section).getByRole("heading").textContent;

describe("CtemAssetDetail primary assets", () => {
  beforeEach(() => {
    state.assetLoading = false;
  });

  it.each([
    ["rule", "Rule"],
    ["opencrq", "OpenCRQ"],
    ["manual", "Entered by hand"],
  ])("shows a primary asset linked by %s when no name is typed, with its source and page", (source, label) => {
    const section = renderSection([link({ source })], [{ name: "Customer Payments", asset_names: [] }]);
    expect(heading(section)).toBe("Primary assets it supports1");
    expect(within(section).getByRole("link", { name: "Customer Payments" })).toHaveAttribute("href", primaryAssetPath("Customer Payments"));
    expect(paths(section)).toHaveLength(1);
    expect(paths(section)[0]).toContain("Linked directly");
    expect(paths(section)[0]).toContain(label);
  });

  it("names the asset group a link goes through", () => {
    const section = renderSection([link({ through: "DMZ", through_kind: "asset_group" })], [{ name: "Customer Payments" }]);
    expect(paths(section)[0]).toContain("Through the asset group DMZ");
  });

  it("shows a primary asset once with every path, and counts it once", () => {
    const section = renderSection(
      [link({ roles: ["stores", "stores"] }), link({ through: "DMZ", through_kind: "asset_group", source: "opencrq" })],
      [{ name: "Customer Payments" }],
    );
    expect(heading(section)).toBe("Primary assets it supports1");
    expect(within(section).getAllByRole("link")).toHaveLength(1);
    expect(paths(section)).toHaveLength(2);
    expect(paths(section)[0]).toMatch(/Roles: /);
    expect(paths(section)[1]).toContain("Through the asset group DMZ");
  });

  it("tells the direct links of a merged asset apart by the record's name", () => {
    const section = renderSection([link(), link({ through: "web-01.corp.example" })], [{ name: "Customer Payments" }]);
    expect(heading(section)).toBe("Primary assets it supports1");
    expect(paths(section)[0]).toContain("Linked directly as web-01");
    expect(paths(section)[1]).toContain("Linked directly as web-01.corp.example");
  });

  it("still shows a primary asset a person only named, and once when a link gives it too", () => {
    const profile = [
      { name: "Customer Payments", asset_names: ["WEB-01"] },
      { name: "Payroll", asset_names: [" web-01 "] },
      { name: "Unrelated", asset_names: ["db-01"] },
    ];
    const section = renderSection([link()], profile);
    expect(heading(section)).toBe("Primary assets it supports2");
    expect(within(section).getAllByRole("link").map((a) => a.textContent)).toEqual(["Customer Payments", "Payroll"]);
    expect(paths(section)).toHaveLength(2);
    expect(paths(section)[0]).toContain("Linked directly");
    expect(paths(section)[1]).toBe("Named by a person");
  });

  it("shows a link whose primary asset left the profile as text, with no page to open", () => {
    const section = renderSection([link({ primary_asset: "old name" })], [{ name: "Customer Payments" }]);
    expect(within(section).getByText("old name")).toBeInTheDocument();
    expect(within(section).queryByRole("link")).toBeNull();
  });

  it("finds the profile name of a key the API folds or cuts", () => {
    const long = `Payments ${"X".repeat(240)}`;
    const section = renderSection(
      [link({ primary_asset: "strasse payroll" }), link({ primary_asset: long.toLowerCase().slice(0, 200) })],
      [{ name: "Straße Payroll" }, { name: long }],
    );
    expect(within(section).getAllByRole("link").map((a) => a.textContent)).toEqual([long, "Straße Payroll"]);
  });

  it.each([
    ["no link", [] as AssetPrimaryAssetLink[]],
    ["an API that does not answer the links", undefined],
  ])("says so with %s", (_case, links) => {
    const section = renderSection(links, [{ name: "Customer Payments", asset_names: [] }]);
    expect(within(section).getByText(EMPTY)).toBeInTheDocument();
  });

  it("says neither that there is none nor 0 while the asset loads", () => {
    state.assetLoading = true;
    const section = renderSection(undefined, [{ name: "Customer Payments" }]);
    expect(within(section).queryByText(EMPTY)).toBeNull();
    expect(heading(section)).toBe("Primary assets it supports");
  });

  it("shows no folded key as a name while the profile loads", () => {
    const section = renderSection([link()], undefined);
    expect(within(section).queryByText("customer payments")).toBeNull();
    expect(within(section).queryByText(EMPTY)).toBeNull();
    expect(heading(section)).toBe("Primary assets it supports");
  });
});

describe("primaryAssetLinkKey", () => {
  // Each key is what Python's " ".join(name.split()).casefold()[:200] answers.
  it.each([
    ["  Customer   Payments ", "customer payments"],
    ["Straße Payroll", "strasse payroll"],
    ["ΟΔΟΣ", "οδοσ"],
    ["ﬁnance", "finance"],
    ["Işık", "işık"],
    ["İzmir", "i\u0307zmir"],
  ])("folds %s as the API does", (name, key) => {
    expect(primaryAssetLinkKey(name)).toBe(key);
  });

  it("cuts after folding, by characters", () => {
    expect(primaryAssetLinkKey("ß".repeat(150))).toBe("s".repeat(200));
    expect(Array.from(primaryAssetLinkKey("😀".repeat(201)))).toHaveLength(200);
  });
});
