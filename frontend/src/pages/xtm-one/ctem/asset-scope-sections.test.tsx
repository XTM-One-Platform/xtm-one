// #7307: the cases and the findings of an inventory page open on what is left to do, with a State filter the reader
// sees and can remove. The API is a small server that filters, counts and pages as the real one does.

import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from "react-router-dom";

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

/** The row height the last render of a table asked for: 1 the one-line height, 2 the two-line one. */
const table = vi.hoisted(() => ({ rowLines: undefined as number | undefined }));
vi.mock("@/components/ui/data-table", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/components/ui/data-table")>();
  const DataTable: typeof actual.DataTable = (props) => {
    table.rowLines = props.rowLines;
    return <actual.DataTable {...props} />;
  };
  return { ...actual, DataTable };
});

const get = vi.mocked(api.get);
const OPEN = ["new", "analyzing", "waiting_decision", "remediating", "validating"];
const FINDING_STATES = ["open", "ignored", "deleted", "fixed"];

let caseStates: string[] = [];
/** Per state, why the case is listed when no issue names the asset (#7472). */
let byCheck: Record<string, object> = {};
let findingStates: string[] = [];

const tally = (states: string[]) => Object.fromEntries([...new Set(states)].map((s) => [s, states.filter((x) => x === s).length]));

function serve(path: string) {
  const { pathname, searchParams } = new URL(path, "http://x");
  const offset = Number(searchParams.get("offset") ?? 0);
  const limit = Number(searchParams.get("limit") ?? 25);
  const q = searchParams.get("q") ?? "";
  if (pathname === "/ctem-cases") {
    const wanted = searchParams.getAll("f").map((f) => f.replace("status:", ""));
    const searched = caseStates.map((state) => ({ id: `c-${state}`, title: `Fix ${state}`, state, priority: "high", due_at: null, ...(byCheck[state] ? { listed_by_check: byCheck[state] } : {}) })).filter((c) => c.title.includes(q));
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

/** The page's address, a link away from it and the browser's Back. */
function Browser() {
  const { search } = useLocation();
  const navigate = useNavigate();
  return (
    <>
      <output data-testid="url">{search}</output>
      <button type="button" onClick={() => navigate("/record")}>leave</button>
      <button type="button" onClick={() => navigate(-1)}>back</button>
    </>
  );
}

function renderPage(sections: ReactNode, search = "") {
  return renderWithProviders(
    <MemoryRouter initialEntries={[`/x${search}`]}>
      <Routes>
        <Route path="/x" element={sections} />
        <Route path="/record" element={<p>The record</p>} />
      </Routes>
      <Browser />
    </MemoryRouter>,
  );
}

const renderCases = (search = "") =>
  renderPage(<ScopedCasesSection scope={{ assetId: "a-1" }} emptyLabel="No open case on this asset." />, search);
const renderFindings = (search = "") =>
  renderPage(<ScopedFindingsSection scope="assets" id="a-1" emptyLabel="No finding on this asset." />, search);

const url = () => screen.getByTestId("url").textContent;

/** Leaves the page, which unmounts its tables, then returns with Back. */
async function leaveAndComeBack() {
  fireEvent.click(screen.getByRole("button", { name: "leave" }));
  expect(await screen.findByText("The record")).toBeTruthy();
  expect(screen.queryByRole("table")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "back" }));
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
  byCheck = {};
  table.rowLines = undefined;
  findingStates = [];
});

const check = (result: string) => ({ why: "a check ran on it", asset: "srv-a", asset_id: "a-1", result, at: "2026-12-30T10:00:00Z" });

describe("a case no issue names the asset on", () => {
  it("says a check ran on the asset and its result, on that case alone", async () => {
    caseStates = ["new", "analyzing", "remediating", "validating", "waiting_decision"];
    byCheck = { new: check("failed"), analyzing: check("passed"), remediating: check("inconclusive"), validating: check("pending") };
    renderCases();
    await waitFor(() => expect(rows("ctem-asset-case-row")).toHaveLength(5));
    const row = (state: string) => rows("ctem-asset-case-row").find((r) => r.textContent?.includes(`Fix ${state}`))?.textContent;
    expect(row("new")).toContain("Check result: Failed (asset check), on srv-a");
    expect(row("analyzing")).toContain("Check result: Passed (asset check), on srv-a");
    expect(row("remediating")).toContain("Check result: Inconclusive, on srv-a");
    expect(row("validating")).toContain("Check pending on srv-a");
    expect(row("waiting_decision")).not.toContain("Check");
  });

  it("never tells a failed check of the whole case as a failure on the asset it did not name", async () => {
    caseStates = ["new"];
    byCheck = { new: check("unnamed") };
    renderCases();
    await waitFor(() => expect(rows("ctem-asset-case-row")).toHaveLength(1));
    expect(rows("ctem-asset-case-row")[0].textContent).toContain("Check of the whole case failed, srv-a not named");
    expect(rows("ctem-asset-case-row")[0].textContent).not.toContain("Check result");
  });

  it("takes the two-line row height when one row has the caption, the one-line height when none has", async () => {
    caseStates = ["new", "analyzing"];
    byCheck = { new: check("passed") };
    const captioned = renderCases();
    await waitFor(() => expect(rows("ctem-asset-case-row")).toHaveLength(2));
    expect(table.rowLines).toBe(2);
    captioned.unmount();
    byCheck = {};
    renderCases();
    await waitFor(() => expect(rows("ctem-asset-case-row")).toHaveLength(2));
    expect(table.rowLines).toBe(1);
  });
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

  it("keep a cleared filter cleared after opening a finding and coming back, and on a shared link", async () => {
    findingStates = ["open", "fixed", "ignored"];
    const first = renderFindings();
    await waitFor(() => expect(rows("ctem-asset-finding-row")).toHaveLength(1));
    expect(url()).toBe("");
    clearAll();
    await waitFor(() => expect(rows("ctem-asset-finding-row")).toHaveLength(3));
    expect(url()).toBe("?of_f_state=");
    await leaveAndComeBack();
    await waitFor(() => expect(rows("ctem-asset-finding-row")).toHaveLength(3));
    first.unmount();
    renderFindings("?of_f_state=");
    await waitFor(() => expect(rows("ctem-asset-finding-row")).toHaveLength(3));
  });

  it("share the page with the cases, each table with its own filter", async () => {
    caseStates = [...CTEM_CASE_STATES];
    findingStates = ["open", "fixed"];
    renderPage(
      <>
        <ScopedCasesSection scope={{ assetGroup: "g-1" }} emptyLabel="No open case on the assets of this group." />
        <ScopedFindingsSection scope="asset-groups" id="g-1" emptyLabel="No finding on the assets of this group." />
      </>,
      "?of_f_state=",
    );
    await waitFor(() => expect(rows("ctem-asset-finding-row")).toHaveLength(2));
    await waitFor(() => expect(rows("ctem-asset-case-row")).toHaveLength(5));
    clearAll();
    await waitFor(() => expect(rows("ctem-asset-case-row")).toHaveLength(8));
    expect(rows("ctem-asset-finding-row")).toHaveLength(2);
    expect(url()).toBe("?of_f_state=&oc_f_status=");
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

  it("keep a cleared filter cleared after opening a case and coming back, and on a shared link", async () => {
    caseStates = [...CTEM_CASE_STATES];
    const first = renderCases();
    await waitFor(() => expect(rows("ctem-asset-case-row")).toHaveLength(5));
    expect(url()).toBe("");
    clearAll();
    await waitFor(() => expect(rows("ctem-asset-case-row")).toHaveLength(8));
    expect(url()).toBe("?oc_f_status=");
    await leaveAndComeBack();
    await waitFor(() => expect(rows("ctem-asset-case-row")).toHaveLength(8));
    first.unmount();
    renderCases("?oc_f_status=");
    await waitFor(() => expect(rows("ctem-asset-case-row")).toHaveLength(8));
  });

  it("export the rows the filter keeps", async () => {
    caseStates = [...CTEM_CASE_STATES];
    renderCases();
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
