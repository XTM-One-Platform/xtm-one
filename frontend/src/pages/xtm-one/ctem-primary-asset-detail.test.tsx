// The page of one primary asset (#1980 S2): its supporting assets are read from the server for that primary asset,
// paged with the table's page size, direct links and asset group members told apart by name, each matched row
// opening its asset; the open cases reaching it are listed; an unknown name answers the not found state.

import { describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";
import type { CtemCasesScope, CtemScopedCasesQuery } from "@/hooks/api/useCtemCasesApi";
import type { PrimaryAssetPage, PrimaryAssetSupporter } from "@/hooks/api/useInventoryApi";
import CtemPrimaryAssetDetail from "./CtemPrimaryAssetDetail";

type Page = { q: string; offset: number; limit: number; through: string; source: string; sort: string; direction: string };
const calls = vi.hoisted(() => [] as { name: string | undefined; page: Page }[]);
const caseCalls = vi.hoisted(() => [] as { scope: CtemCasesScope; query: CtemScopedCasesQuery }[]);
const state = vi.hoisted(() => ({ missing: false, empty: false }));

const supporter = (id: string, name: string, kind: PrimaryAssetSupporter["through_kind"], through = ""): PrimaryAssetSupporter => ({
  record_id: `r-${id}`,
  asset_id: id === "x" ? null : id,
  name,
  category: "host",
  criticality: "high",
  through_kind: kind,
  through,
  source: "opencrq",
  roles: ["stores"],
  inherited_needs: { confidentiality: "full", traceability: "lower" },
  via: "",
});

const PAGE = (empty: boolean): PrimaryAssetPage => ({
  primary_asset: { name: "Payments platform", criticality: "critical", owner: "Finance", business_service: "Payments", source: "opencrq" },
  supporters: empty
    ? { items: [], total: 0, offset: 0, limit: 25, counts: { total: 0, through: {}, source: {} } }
    : {
        items: [
          supporter("a-1", "payments-db", "asset"),
          supporter("a-2", "laptop-001", "asset_group", "Employee laptops"),
          { ...supporter("x", "laptop-unmatched", "asset_group", "Employee laptops"), source: "manual", roles: [], inherited_needs: {} },
        ],
        total: 265,
        offset: 0,
        limit: 25,
        counts: { total: 265, through: { asset: 2, asset_group: 263 }, source: { opencrq: 264, manual: 1 } },
      },
});

vi.mock("@/hooks/api/useInventoryApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useInventoryApi")>()),
  usePrimaryAsset: (name: string | undefined, page: Page) => {
    calls.push({ name, page });
    return state.missing
      ? { isLoading: false, isError: true, data: undefined, refetch: () => undefined }
      : { isLoading: false, isError: false, data: PAGE(state.empty), refetch: () => undefined };
  },
}));

vi.mock("@/hooks/api/useCtemCasesApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useCtemCasesApi")>()),
  useCtemScopedCases: (scope: CtemCasesScope, query: CtemScopedCasesQuery) => {
    caseCalls.push({ scope, query });
    return {
      isLoading: false,
      isError: false,
      refetch: () => undefined,
      data: {
        cases: [{ id: "c-1", title: "Upgrade nginx", state: "remediating", priority: "high", due_at: null }],
        total: 1,
        facet_counts: { status: { remediating: 1, resolved: 1 } },
      },
    };
  },
}));

function renderPage(search = "") {
  calls.length = 0;
  caseCalls.length = 0;
  return renderWithProviders(
    <MemoryRouter initialEntries={[`/ctem/inventory/primary-assets/Payments%20platform${search}`]}>
      <Routes>
        <Route path="/ctem/inventory/primary-assets/:name" element={<CtemPrimaryAssetDetail />} />
      </Routes>
    </MemoryRouter>,
  );
}

describe("CtemPrimaryAssetDetail", () => {
  it("reads its supporting assets from the server by name, 25 at a time, and says how each reaches it", () => {
    state.missing = false;
    state.empty = false;
    renderPage();
    expect(calls[calls.length - 1]).toEqual({
      name: "Payments platform",
      page: { q: "", offset: 0, limit: 25, through: "", source: "", sort: "name", direction: "asc" },
    });
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Payments platform");
    expect(screen.getAllByTestId("ctem-primary-asset-supporter-row")).toHaveLength(3);
    expect(screen.getByText("Linked directly")).toBeInTheDocument();
    expect(screen.getAllByText("Through the asset group Employee laptops")).toHaveLength(2);
    expect(screen.getByRole("link", { name: /payments-db/ }).getAttribute("href")).toBe("/ctem/inventory/assets/a-1");
    expect(screen.getByTestId("ctem-primary-asset-overview").textContent).toContain("2 linked directly");
    expect(screen.getByTestId("ctem-primary-asset-overview").textContent).toContain("263 through asset groups");
  });

  it("words the criticality, roles and inherited needs, and reads None in a blank cell, never a raw value (UX r1 B2, B3)", () => {
    state.missing = false;
    state.empty = false;
    renderPage();
    const overview = screen.getByTestId("ctem-primary-asset-overview").textContent ?? "";
    // The fact reads the primary asset scale's word (the test catalog answers the key), never the stored value.
    expect(overview).toContain("CriticalityCritical");
    expect(overview).not.toContain("Criticalitycritical");
    const [direct, , manual] = screen.getAllByTestId("ctem-primary-asset-supporter-row");
    expect(direct.textContent).toContain("stores");
    expect(direct.textContent).toContain("Confidentiality: Inherited in full");
    expect(direct.textContent).toContain("Traceability: Inherited lower");
    expect(direct.textContent).not.toContain("confidentiality: full");
    expect(manual.textContent).toContain("None");
  });

  it("offers the Reaches it and Link source filters from the primary asset's counts (UX r1 B4)", () => {
    state.missing = false;
    state.empty = false;
    renderPage();
    expect(screen.getByRole("button", { name: /Reaches it/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Link source/ })).toBeInTheDocument();
  });

  it("asks for the open cases reaching it, and keeps the filter's state in the URL (#7307)", () => {
    state.missing = false;
    state.empty = false;
    const page = renderPage();
    const last = () => caseCalls[caseCalls.length - 1];
    expect(last()).toMatchObject({
      scope: { primaryAsset: "Payments platform" },
      query: { states: ["new", "analyzing", "waiting_decision", "remediating", "validating"] },
    });
    expect(screen.getAllByTestId("ctem-primary-asset-case-row")).toHaveLength(1);
    expect(screen.getByRole("link", { name: /Upgrade nginx/ }).getAttribute("href")).toBe("/ctem/cases/c-1");
    page.unmount();
    // A link shared once the filter was cleared, then one that chose a status.
    const cleared = renderPage("?oc_f_status=");
    expect(last()?.query.states).toEqual([]);
    cleared.unmount();
    renderPage("?oc_f_status=accepted_risk&oc_sort=title:asc");
    expect(last()?.query).toMatchObject({ states: ["accepted_risk"], sort: { key: "fix", direction: "asc" } });
  });

  it("says when nothing supports it yet, never a bare zero", () => {
    state.missing = false;
    state.empty = true;
    renderPage();
    expect(screen.getByTestId("ctem-primary-asset-overview").textContent).toContain("None linked yet");
    expect(screen.getAllByText("No asset of the inventory supports this primary asset yet.").length).toBeGreaterThanOrEqual(1);
  });

  it("reads its search, filters, sort and page from the URL, so Back and a deep link land on the same rows (UX r2 B5)", () => {
    state.missing = false;
    state.empty = false;
    renderPage("?s_q=laptop&s_f_through=asset_group&s_sort=criticality:desc&s_page=3&s_size=50");
    expect(calls[calls.length - 1]).toEqual({
      name: "Payments platform",
      page: { q: "laptop", offset: 100, limit: 50, through: "asset_group", source: "", sort: "criticality", direction: "desc" },
    });
    const supporters = within(screen.getByTestId("ctem-asset-section-primary-asset-supporters"));
    expect((supporters.getByRole("searchbox") as HTMLInputElement).value).toBe("laptop");
  });

  it("answers an unknown name with the not found state", () => {
    state.missing = true;
    renderPage();
    expect(screen.getByText("Primary asset not found")).toBeInTheDocument();
  });
});
