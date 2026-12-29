// #7307: the cases and the findings of an inventory page open on what is left to do, with a State filter the reader
// sees and can remove. The API is a small server that filters, counts and pages as the real one does.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";

import { CTEM_CASE_STATES } from "@/hooks/api/useCtemCasesApi";
import { api } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";
import { ScopedCasesSection, ScopedFindingsSection } from "./AssetScopeSections";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));

const downloaded = vi.hoisted(() => [] as string[]);
vi.mock("@/lib/csv", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/csv")>()),
  csvBlob: (csv: string) => {
    downloaded.push(csv);
    return new Blob([csv]);
  },
}));

const get = vi.mocked(api.get);
const OPEN = ["new", "analyzing", "waiting_decision", "remediating", "validating"];
const FINDING_STATES = ["open", "ignored", "deleted", "fixed"];

let caseStates: string[] = [];
let findingStates: string[] = [];

const tally = (states: string[]) => Object.fromEntries([...new Set(states)].map((s) => [s, states.filter((x) => x === s).length]));

function serve(path: string) {
  const { pathname, searchParams } = new URL(path, "http://x");
  const offset = Number(searchParams.get("offset") ?? 0);
  const limit = Number(searchParams.get("limit") ?? 25);
  const q = searchParams.get("q") ?? "";
  if (pathname === "/ctem-cases") {
    const wanted = searchParams.getAll("f").map((f) => f.replace("status:", ""));
    const searched = caseStates.map((state) => ({ id: `c-${state}`, title: `Fix ${state}`, state, priority: "high", due_at: null })).filter((c) => c.title.includes(q));
    const kept = searched.filter((c) => wanted.length === 0 || wanted.includes(c.state));
    return Promise.resolve({ cases: kept.slice(offset, offset + limit), total: kept.length, facet_counts: { status: tally(searched.map((c) => c.state)) } });
  }
  const wanted = searchParams.getAll("state").flatMap((s) => s.split(","));
  const all = findingStates.map((state, i) => ({
    id: `f-${i}`,
    source_provider: "tenable",
    finding_key: `CVE-2026-000${i}`,
    main_value: `CVE-2026-000${i}`,
    kind: "vulnerability",
    severity: "high",
    state,
    title: null,
    first_seen_at: "2026-12-01T00:00:00Z",
    last_seen_at: "2026-12-10T00:00:00Z",
    asset_id: "a-1",
    asset_name: "srv-1",
  }));
  const kept = all.filter((f) => wanted.length === 0 || wanted.includes(f.state));
  return Promise.resolve({
    items: kept.slice(offset, offset + limit),
    total: kept.length,
    offset,
    limit,
    counts: Object.fromEntries(FINDING_STATES.map((s) => [s, findingStates.filter((x) => x === s).length])),
  });
}

const Url = () => <output data-testid="url">{useLocation().search}</output>;

function renderCases(search = "", urlKey?: string) {
  return renderWithProviders(
    <MemoryRouter initialEntries={[`/x${search}`]}>
      <ScopedCasesSection scope={{ assetId: "a-1" }} emptyLabel="No open case on this asset." urlKey={urlKey} />
      <Url />
    </MemoryRouter>,
  );
}

function renderFindings() {
  return renderWithProviders(
    <MemoryRouter>
      <ScopedFindingsSection scope="assets" id="a-1" emptyLabel="No finding on this asset." />
    </MemoryRouter>,
  );
}

const heading = (id: string) => document.getElementById(id)?.textContent;
const rows = (id: string) => screen.queryAllByTestId(id);
const clearAll = () => fireEvent.click(screen.getAllByRole("button", { name: "Clear all filters" })[0]);

/** The data rows of the exported file, its header left out. */
async function exportedRows(): Promise<string[]> {
  fireEvent.click(screen.getByRole("button", { name: "Export CSV" }));
  await waitFor(() => expect(downloaded).toHaveLength(1));
  return downloaded[0].trim().split(/\r?\n/).slice(1);
}

beforeEach(() => {
  URL.createObjectURL = () => "blob:x";
  URL.revokeObjectURL = () => undefined;
  get.mockReset();
  get.mockImplementation(serve as never);
  downloaded.length = 0;
  caseStates = [];
  findingStates = [];
});

describe("the findings of an inventory page", () => {
  it("open on the open ones, say how many there are in all, and list every one once the filter is cleared", async () => {
    findingStates = ["open", "open", "open", "fixed", "fixed", "ignored"];
    renderFindings();
    await waitFor(() => expect(rows("ctem-asset-finding-row")).toHaveLength(3));
    expect(heading("asset-findings")).toBe("Findings3");
    expect(screen.getByTestId("data-table-total").textContent).toContain("6");
    expect(within(screen.getByTestId("data-table-filter-chips")).getByText("Finding state")).toBeTruthy();
    clearAll();
    await waitFor(() => expect(rows("ctem-asset-finding-row")).toHaveLength(6));
    expect(heading("asset-findings")).toBe("Findings6");
    expect(screen.queryByTestId("data-table-filter-chips")).toBeNull();
  });

  it("keep the table and its filter when only fixed ones are left", async () => {
    findingStates = ["fixed", "fixed"];
    renderFindings();
    expect(await screen.findByText("No open finding.")).toBeTruthy();
    expect(heading("asset-findings")).toBe("Findings0");
    clearAll();
    await waitFor(() => expect(rows("ctem-asset-finding-row")).toHaveLength(2));
  });

  it("are one line, never a table, when there is none in any state", async () => {
    renderFindings();
    expect(await screen.findByText("No finding on this asset.")).toBeTruthy();
    expect(screen.queryByRole("table")).toBeNull();
  });

  it("export the rows the filter keeps", async () => {
    findingStates = ["open", "fixed"];
    renderFindings();
    await waitFor(() => expect(rows("ctem-asset-finding-row")).toHaveLength(1));
    const exported = await exportedRows();
    expect(exported).toHaveLength(1);
    expect(exported[0]).toContain("CVE-2026-0000");
  });
});

describe("the cases of an inventory page", () => {
  it("open on the five open statuses of the Cases page, and list all eight once the filter is cleared", async () => {
    caseStates = [...CTEM_CASE_STATES];
    renderCases();
    await waitFor(() => expect(rows("ctem-asset-case-row")).toHaveLength(5));
    expect(new URL(String(get.mock.calls[0][0]), "http://x").searchParams.getAll("f")).toEqual(OPEN.map((s) => `status:${s}`));
    expect(heading("asset-cases")).toBe("Cases5");
    expect(screen.getByTestId("data-table-total").textContent).toContain("8");
    clearAll();
    await waitFor(() => expect(rows("ctem-asset-case-row")).toHaveLength(8));
    expect(heading("asset-cases")).toBe("Cases8");
  });

  it("say no case is open and still show an accepted one on demand", async () => {
    caseStates = ["accepted_risk"];
    renderCases();
    expect(await screen.findByText("No open case on this asset.")).toBeTruthy();
    expect(screen.queryByTestId("ctem-asset-section-asset-cases-empty")).toBeNull();
    clearAll();
    await waitFor(() => expect(rows("ctem-asset-case-row")).toHaveLength(1));
  });

  it("are one line when there is no case in any status", async () => {
    renderCases();
    expect(await screen.findByTestId("ctem-asset-section-asset-cases-empty")).toBeTruthy();
    expect(screen.queryByRole("table")).toBeNull();
  });

  it("keep a cleared filter cleared in the URL, on a reload and on a shared link", async () => {
    caseStates = [...CTEM_CASE_STATES];
    const first = renderCases("", "oc_");
    await waitFor(() => expect(rows("ctem-asset-case-row")).toHaveLength(5));
    expect(screen.getByTestId("url").textContent).toBe("");
    clearAll();
    await waitFor(() => expect(rows("ctem-asset-case-row")).toHaveLength(8));
    const url = screen.getByTestId("url").textContent ?? "";
    expect(url).toBe("?oc_f_status=");
    first.unmount();
    renderCases(url, "oc_");
    await waitFor(() => expect(rows("ctem-asset-case-row")).toHaveLength(8));
  });

  it.each([
    ["an asset or an asset group", undefined],
    ["a primary asset, whose table lives in the URL", "oc_"],
  ])("export the rows the filter keeps, on the page of %s", async (_page, urlKey) => {
    caseStates = [...CTEM_CASE_STATES];
    renderCases("", urlKey);
    await waitFor(() => expect(rows("ctem-asset-case-row")).toHaveLength(5));
    const exported = await exportedRows();
    expect(exported).toHaveLength(5);
    OPEN.forEach((state, i) => expect(exported[i]).toContain(`Fix ${state}`));
    downloaded.length = 0;
    clearAll();
    await waitFor(() => expect(rows("ctem-asset-case-row")).toHaveLength(8));
    expect(await exportedRows()).toHaveLength(8);
  });
});
