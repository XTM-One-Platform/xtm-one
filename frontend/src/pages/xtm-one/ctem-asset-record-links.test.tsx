// The Sources table of an asset page opens each record in the product it came from (#4299): an "Open in <source>"
// icon link in a new tab when the API gives the record's url, nothing when it gives none or an unsafe one.

import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";
import type { AssetSourceRecord } from "@/hooks/api/useOrganizationAssetsApi";
import CtemAssetDetail from "./CtemAssetDetail";

const OPENAEV_URL = "https://aev.example/admin/assets/69ffa9e0-31a2-4bf2-a3c2-03e6349e123d";
const OPENCTI_URL = "https://cti.example/dashboard/id/system--1";
const GITHUB_URL = "https://github.com/acme/api";

const RECORDS: AssetSourceRecord[] = [
  { source: "openaev", external_id: "69ffa9e0-31a2-4bf2-a3c2-03e6349e123d", identifiers: {}, fields: {}, last_seen: null, url: OPENAEV_URL },
  { source: "opencti", external_id: "system--1", identifiers: {}, fields: {}, last_seen: null, url: OPENCTI_URL },
  { source: "github", external_id: "acme/api", identifiers: {}, fields: {}, last_seen: null, url: GITHUB_URL },
  { source: "csv", external_id: "row-1", identifiers: {}, fields: {}, last_seen: null, url: null },
  { source: "manual", external_id: "row-2", identifiers: {}, fields: {}, last_seen: null, url: "javascript:alert(1)" },
];

vi.mock("@/hooks/api/useOrganizationAssetsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useOrganizationAssetsApi")>()),
  useCanonicalAsset: () => ({
    isLoading: false,
    isError: false,
    refetch: () => undefined,
    data: {
      id: "asset-1",
      name: "eu-west-worker-015",
      category: "host",
      subcategory: "",
      criticality: null,
      internet_facing: null,
      owner: null,
      os_family: null,
      os_version: null,
      sources: ["openaev", "opencti", "github", "csv", "manual"],
      software_count: 0,
      merged_on: [],
      fields: {},
      explanation: "",
      possible_matches: [],
      records: RECORDS,
      software: { items: [], total: 0, offset: 0, limit: 25 },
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
  useOrganizationContext: () => ({ data: { profile: { primary_assets: [], assets_exposure: [] } } }),
}));

vi.mock("@/hooks/useAuth", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/useAuth")>()),
  useAuth: () => ({ isAdmin: false }),
}));

vi.mock("./ctem/InventoryEntryDialog", () => ({ InventoryEntryDialog: () => null }));

function renderPage() {
  return renderWithProviders(
    <MemoryRouter initialEntries={["/ctem/inventory/assets/asset-1"]}>
      <Routes>
        <Route path="/ctem/inventory/assets/:id" element={<CtemAssetDetail />} />
      </Routes>
    </MemoryRouter>,
  );
}

describe("CtemAssetDetail source record links", () => {
  it("opens each record with a url in its product, in a new tab", () => {
    renderPage();
    const links = screen.getAllByTestId("asset-record-source-link");
    expect(links.map((a) => a.getAttribute("href")).sort()).toEqual([GITHUB_URL, OPENAEV_URL, OPENCTI_URL].sort());
    for (const link of links) {
      expect(link.getAttribute("target")).toBe("_blank");
      expect(link.getAttribute("rel")).toBe("noopener noreferrer");
    }
  });

  it("names the link after the record's source", () => {
    renderPage();
    expect(screen.getByRole("link", { name: "Open in OpenAEV" }).getAttribute("href")).toBe(OPENAEV_URL);
    expect(screen.getByRole("link", { name: "Open in OpenCTI" }).getAttribute("href")).toBe(OPENCTI_URL);
    // UX round 1 on #4314, B1: the product name, never the source key.
    expect(screen.getByRole("link", { name: "Open in GitHub" }).getAttribute("href")).toBe(GITHUB_URL);
    expect(screen.queryByRole("link", { name: "Open in github" })).toBeNull();
  });

  it("draws no link for a record without a url or with an unsafe one", () => {
    renderPage();
    expect(screen.getByText("row-1")).toBeInTheDocument();
    expect(screen.getByText("row-2")).toBeInTheDocument();
    expect(screen.getAllByTestId("asset-record-source-link")).toHaveLength(3);
  });
});
