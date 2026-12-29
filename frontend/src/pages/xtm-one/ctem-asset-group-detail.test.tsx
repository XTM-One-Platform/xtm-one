// The page of one asset group (#1556): its member assets are read from the server filtered on the group, paged with
// the table's page size, each row opening its asset; the members its source names that the inventory lacks are said.

import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";
import type { AssetGroupRecord, CanonicalAssetSummary } from "@/hooks/api/useInventoryApi";
import CtemAssetGroupDetail from "./CtemAssetGroupDetail";

const calls = vi.hoisted(() => [] as { q?: string; offset: number; limit: number; filters?: Record<string, readonly string[]> }[]);
const state = vi.hoisted(() => ({ unresolved: 0, missing: false, findings: 0, cases: 0, ended: null as string[] | null }));
const scoped = vi.hoisted(() => ({ findings: [] as unknown[], cases: [] as unknown[] }));

const GROUP = {
  id: "g-1",
  row_version: 1,
  name: "DMZ servers",
  description: "",
  environment: "production",
  internet_facing: "yes",
  owner: "",
  tags: [],
  products: [],
  source: "openaev",
  external_id: "oaev-1",
  member_count: 2,
  members_synced_at: "2026-11-23T10:00:00Z",
} as AssetGroupRecord;

const asset = (id: string, name: string) =>
  ({ id, name, category: "server", subcategory: "", criticality: "high", internet_facing: "yes", sources: ["openaev"] }) as unknown as CanonicalAssetSummary;

vi.mock("@/hooks/api/useInventoryApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useInventoryApi")>()),
  useAssetGroup: () =>
    state.missing
      ? { isLoading: false, isError: true, data: undefined }
      : { isLoading: false, isError: false, data: { ...GROUP, unresolved_members: state.unresolved } },
  useCanonicalAssets: (query: (typeof calls)[number]) => {
    calls.push(query);
    return {
      isLoading: false,
      isError: false,
      refetch: () => undefined,
      data: { items: [asset("a-1", "srv-1"), asset("a-2", "srv-2")], total: 2, offset: query.offset, limit: query.limit },
    };
  },
  useAssetFindings: (...args: unknown[]) => {
    scoped.findings.push(args);
    const items = Array.from({ length: state.findings }, (_, i) => ({
      id: `f-${i}`,
      source_provider: "tenable",
      finding_key: `CVE-2026-000${i}`,
      kind: i === 1 ? "exposure" : "vulnerability",
      severity: "high",
      state: state.ended?.[i] ?? "open",
      fixed_at: null,
      title: null,
      source_link: null,
      first_seen_at: "2026-12-01T00:00:00Z",
      last_seen_at: "2026-12-10T00:00:00Z",
      asset_id: "a-1",
      asset_name: "srv-1",
      installed_version: "151.0.0.0",
      software_vendor: "google",
      software_product: "chrome",
      software: "Google Chrome",
      software_ecosystem: i === 1 ? "npm" : null,
      main_value: `CVE-2026-000${i}`,
    }));
    const wanted = (args[2] as { state: string[] }).state;
    const listed = items.filter((f) => wanted.length === 0 || wanted.includes(f.state));
    return {
      isLoading: false,
      isError: false,
      refetch: () => undefined,
      data: { items: listed, total: listed.length, offset: 0, limit: 25, counts: Object.fromEntries(["open", "ignored", "deleted", "fixed"].map((s) => [s, items.filter((f) => f.state === s).length])) },
    };
  },
}));

vi.mock("@/hooks/api/useCtemCasesApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useCtemCasesApi")>()),
  useCtemScopedCases: (...args: unknown[]) => {
    scoped.cases.push(args);
    const cases = Array.from({ length: state.cases }, (_, i) => ({ id: `c-${i}`, title: `Case ${i}`, state: "new", priority: "high", due_at: null }));
    return { isLoading: false, isError: false, refetch: () => undefined, data: { cases, total: cases.length, facet_counts: { status: { new: cases.length } } } };
  },
}));

vi.mock("@/hooks/useAuth", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/useAuth")>()),
  useAuth: () => ({ isAdmin: false }),
}));

vi.mock("./ctem/InventoryEntryDialog", () => ({ InventoryEntryDialog: () => null }));

function renderPage() {
  calls.length = 0;
  return renderWithProviders(
    <MemoryRouter initialEntries={["/ctem/inventory/asset-groups/g-1"]}>
      <Routes>
        <Route path="/ctem/inventory/asset-groups/:id" element={<CtemAssetGroupDetail />} />
      </Routes>
    </MemoryRouter>,
  );
}

describe("CtemAssetGroupDetail", () => {
  it.each([
    [["ignored", "deleted"], 0, 2],
    [["open", "fixed", "fixed", "ignored", "ignored", "deleted"], 1, 6],
  ])("opens on the open findings and still reaches the ones its source ignored or deleted, %o (#6858, #7307)", (ended, open, count) => {
    Object.assign(state, { findings: count, ended });
    renderPage();
    expect(screen.queryAllByTestId("ctem-asset-finding-row")).toHaveLength(open);
    expect(screen.queryByText("No finding on the assets of this group.")).toBeNull();
    expect(document.getElementById("asset-findings")?.textContent).toBe(`Findings${open}`);
    const section = screen.getByTestId("ctem-asset-section-asset-findings");
    fireEvent.click(within(section).getAllByRole("button", { name: "Clear all filters" })[0]);
    expect(screen.getAllByTestId("ctem-asset-finding-row")).toHaveLength(count);
    expect(document.getElementById("asset-findings")?.textContent).toBe(`Findings${count}`);
    Object.assign(state, { findings: 0, ended: null });
  });

  it("shows the group's open cases and findings before its assets, read by group id and paged (#5204)", () => {
    state.unresolved = 0;
    state.missing = false;
    state.findings = 2;
    state.cases = 1;
    scoped.findings.length = 0;
    scoped.cases.length = 0;
    renderPage();
    expect(scoped.cases[scoped.cases.length - 1]).toEqual([{ assetGroup: "g-1" }, expect.anything(), { offset: 0, limit: 25 }]);
    expect(scoped.findings[scoped.findings.length - 1]).toEqual(["asset-groups", "g-1", expect.objectContaining({ offset: 0, limit: 25 })]);
    expect(screen.getAllByTestId("ctem-asset-case-row")).toHaveLength(1);
    expect(screen.getAllByTestId("ctem-asset-finding-row")).toHaveLength(2);
    // The exposure finding kind reads through its own key, never the asset-exposure word (UX r1 B3 on #5217).
    expect(screen.getByText("Exposure")).toBeTruthy();
    // #5293: the software has its own column, with a package's ecosystem under it; the Finding column keeps the CVE.
    const firstRow = screen.getAllByTestId("ctem-asset-finding-row")[0];
    expect(within(firstRow).getByText("Google Chrome 151.0.0.0")).toBeTruthy();
    expect(within(firstRow).getByText("CVE-2026-0000")).toBeTruthy();
    expect(within(screen.getAllByTestId("ctem-asset-finding-row")[1]).getByText("npm")).toBeTruthy();
    const order = ["asset-cases", "asset-findings", "asset-group-members"].map((id) => document.getElementById(id));
    expect(order.every(Boolean)).toBe(true);
    expect(order[0]!.compareDocumentPosition(order[1]!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(order[1]!.compareDocumentPosition(order[2]!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("links each finding row to the finding's own page (#5596)", () => {
    state.unresolved = 0;
    state.missing = false;
    state.findings = 2;
    state.cases = 0;
    renderPage();
    const firstRow = screen.getAllByTestId("ctem-asset-finding-row")[0];
    const link = within(firstRow).getAllByRole("link")[0];
    expect(link.getAttribute("href")).toMatch(/^\/ctem\/findings\//);
    expect(screen.queryByTestId("ctem-finding-detail-dialog")).toBeNull();
  });

  it("draws one line, never an empty table, when the group has no open case and no finding (#5204)", () => {
    state.findings = 0;
    state.cases = 0;
    renderPage();
    expect(screen.queryByTestId("ctem-asset-case-row")).toBeNull();
    expect(screen.queryByTestId("ctem-asset-finding-row")).toBeNull();
    expect(screen.getByText("No open case on the assets of this group.")).toBeTruthy();
    expect(screen.getByText("No finding on the assets of this group.")).toBeTruthy();
  });

  it("reads its members from the server filtered on the group, 25 at a time, each row opening its asset", () => {
    state.unresolved = 0;
    state.missing = false;
    renderPage();
    expect(calls[calls.length - 1]).toMatchObject({ offset: 0, limit: 25, filters: { group: ["g-1"] } });
    const rows = screen.getAllByTestId("ctem-asset-group-member-row");
    expect(rows).toHaveLength(2);
    expect(screen.getByRole("link", { name: /srv-1/ }).getAttribute("href")).toBe("/ctem/inventory/assets/a-1");
    expect(screen.queryByTestId("ctem-asset-group-unresolved")).toBeNull();
  });

  it("says how many members its source names that the inventory lacks", () => {
    state.unresolved = 3;
    state.missing = false;
    renderPage();
    expect(screen.getByTestId("ctem-asset-group-unresolved").textContent).toContain("3");
  });

  it("answers a group that no longer exists with the not found state", () => {
    state.missing = true;
    renderPage();
    expect(screen.getByText("Asset group not found")).toBeInTheDocument();
  });
});
