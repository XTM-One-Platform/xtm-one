// The one asset table of a case page (#6307): one row per asset with its state at each source, the
// "Show assets not affected" switch, the ids-only notice and a line per unread source.

import { describe, expect, it } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";
import type { CtemCaseAssetRow, CtemCaseAssetTable } from "@/hooks/api/useCtemCasesApi";
import { CaseAssetsCard } from "./CaseAssetsCard";
import { rowState, shownAssetRows } from "./case-asset-rows";

function draw(table: CtemCaseAssetTable) {
  return renderWithProviders(
    <MemoryRouter>
      <CaseAssetsCard table={table} />
    </MemoryRouter>,
  );
}

function row(name: string, state: "open" | "fixed" | "unread", extra: Partial<CtemCaseAssetRow> = {}): CtemCaseAssetRow {
  return {
    key: name,
    name,
    asset_id: null,
    in_inventory: false,
    running_versions: ["10.0.26100.2605"],
    fixed_version: "10.0.26100.4061",
    version_status: state === "fixed" ? "fixed" : "below_fixed",
    sources: [{ provider: "microsoft_defender_tvm", state, last_seen: "2026-12-19T10:00:00Z", finding_id: null }],
    last_seen: "2026-12-19T10:00:00Z",
    severity: "critical",
    cvss: 9.8,
    cvss_version: "3.1",
    epss: 0.97,
    kev: true,
    affected: true,
    apart_reason: null,
    restricted: false,
    ...extra,
  };
}

/** The shape of case 4bab235d: 6 Defender signals and 1 OpenCTI, 3 laptops open and 3 fixed. */
const CASE_4BAB: CtemCaseAssetTable = {
  rows: [
    row("lapt-fili-0001", "open"),
    row("lapt-fili-0002", "open"),
    row("lapt-fili-0003", "open"),
    row("lapt-fili-0004", "fixed"),
    row("lapt-fili-0005", "fixed"),
    row("lapt-fili-0006", "fixed"),
  ],
  total: 6,
  more: 0,
  affected_count: 6,
  not_affected_count: 0,
  ids_only: null,
  sources_unread: [],
  open_at_source: 3,
};

describe("CaseAssetsCard (#6307)", () => {
  it("draws one row per asset with its state at the source (the 4bab235d shape)", () => {
    draw(CASE_4BAB);
    const rows = screen.getAllByTestId("ctem-case-asset-row");
    expect(rows).toHaveLength(6);
    const states = screen.getAllByTestId("ctem-case-asset-source-state").map((c) => c.getAttribute("data-state"));
    expect(states.filter((s) => s === "open")).toHaveLength(3);
    expect(states.filter((s) => s === "fixed")).toHaveLength(3);
    // Open first by default: the first row is open at its source.
    expect(within(rows[0]).getByTestId("ctem-case-asset-source-state").getAttribute("data-state")).toBe("open");
  });

  it("pages 200 assets ten at a time", () => {
    const rows = Array.from({ length: 200 }, (_, i) => row(`host-${String(i).padStart(3, "0")}`, i % 2 ? "open" : "fixed"));
    draw({ ...CASE_4BAB, rows, total: 200, affected_count: 200, open_at_source: 100 });
    expect(screen.getAllByTestId("ctem-case-asset-row")).toHaveLength(10);
  });

  it("keeps assets not affected behind the switch", () => {
    const table: CtemCaseAssetTable = {
      ...CASE_4BAB,
      rows: [row("web-01", "open"), row("db-01", "fixed", { affected: false, apart_reason: "product_not_seen" })],
      total: 2,
      affected_count: 1,
      not_affected_count: 1,
    };
    expect(shownAssetRows(table, false).map((r) => r.name)).toEqual(["web-01"]);
    draw(table);
    expect(screen.getAllByTestId("ctem-case-asset-row")).toHaveLength(1);
    fireEvent.click(screen.getByTestId("ctem-case-asset-table-show-not-affected"));
    expect(screen.getAllByTestId("ctem-case-asset-row")).toHaveLength(2);
  });

  it("says when signals name devices by id only and when a source was not read", () => {
    draw({ ...CASE_4BAB, ids_only: { count: 1, providers: ["opencti"] }, sources_unread: ["openaev"] });
    expect(screen.getByTestId("ctem-case-asset-table-ids-only").textContent).toMatch(/1 signal from OpenCTI names a device by its ID only/);
    expect(screen.getByTestId("ctem-case-asset-table-unread").textContent).toMatch(/OpenAEV could not be read/);
  });

  it("keeps a row with three sources on one chip: the worst state, +2, every source in its name", () => {
    const three = row("fw-paris-edge-01", "fixed", {
      sources: [
        { provider: "opencti", state: "fixed", last_seen: null, finding_id: null },
        { provider: "openaev", state: "unread", last_seen: null, finding_id: null },
        { provider: "microsoft_defender_tvm", state: "open", last_seen: "2026-12-19T10:00:00Z", finding_id: null },
      ],
    });
    draw({ ...CASE_4BAB, rows: [three], total: 1, affected_count: 1 });
    const chips = screen.getAllByTestId("ctem-case-asset-source-state");
    expect(chips).toHaveLength(1);
    expect(chips[0].getAttribute("data-state")).toBe("open");
    expect(chips[0].getAttribute("data-source")).toBe("microsoft_defender_tvm");
    expect(chips[0].textContent).toMatch(/\+2/);
    expect(chips[0].getAttribute("aria-label")).toMatch(/OpenCTI/);
    expect(chips[0].getAttribute("aria-label")).toMatch(/OpenAEV could not be read/);
  });

  it("filters by the state at any source", () => {
    draw(CASE_4BAB);
    // The filter pill beside the sortable column header of the same name.
    expect(screen.getAllByRole("button", { name: /State at source/ }).length).toBeGreaterThanOrEqual(2);
    expect(screen.getAllByRole("button", { name: /^Source/ }).length).toBeGreaterThanOrEqual(1);
  });

  it("reads a row's worst state across its sources", () => {
    const mixed = row("x", "fixed", {
      sources: [
        { provider: "opencti", state: "fixed", last_seen: null, finding_id: null },
        { provider: "openaev", state: "unread", last_seen: null, finding_id: null },
        { provider: "microsoft_defender_tvm", state: "open", last_seen: null, finding_id: null },
      ],
    });
    expect(rowState(mixed)).toBe("open");
    expect(rowState(row("y", "fixed", { sources: [] }))).toBeNull();
  });
});
