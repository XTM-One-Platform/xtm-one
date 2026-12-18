// SPDX-License-Identifier: Apache-2.0
// The cases list's quick toggles filter the rows and never write into the table's search (#3319):
// they lived in `c_q`, the DataTable's own search key under its `c_` prefix, so "Critical and high"
// showed "critical_high" in the search box and no row. Since #6141 the server filters: the mock below
// answers the toggles and the search it is sent, so the test reads what the page asks for.

import { useEffect } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";

import { api } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";
import CtemCases from "../CtemCases";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn() },
}));

const get = vi.mocked(api.get);
afterEach(() => get.mockReset());

function row(over: Record<string, unknown>) {
  return {
    id: String(over.id),
    title: String(over.title),
    state: "new",
    priority: "medium",
    vertical: "cyber",
    owner_user_id: null,
    issue_count: 1,
    restricted_issue_count: 0,
    asset_count: 1,
    primary_asset_count: 0,
    kev_count: 0,
    max_cvss: null,
    max_epss: null,
    first_seen_at: null,
    created_at: "2026-11-27T10:00:00Z",
    updated_at: "2026-11-27T10:00:00Z",
    state_since: "2026-11-27T10:00:00Z",
    details_unavailable: [],
    waiting_on: null,
    stalled_since: null,
    ...over,
  };
}

const seen = { search: "" };
function LocationProbe() {
  const { search } = useLocation();
  useEffect(() => {
    seen.search = search;
  }, [search]);
  return null;
}

function renderList(entry = "/ctem/cases", owner: string | null = null) {
  const all = [
    row({ id: "c1", title: "Critical nginx", priority: "critical", owner_user_id: owner }),
    row({ id: "c2", title: "High openssl", priority: "high", owner_user_id: owner }),
    row({ id: "c3", title: "Medium curl", priority: "medium", owner_user_id: owner }),
  ];
  get.mockImplementation((path: string) => {
    const params = new URL(path, "http://x").searchParams;
    const quick = (params.get("quick") ?? "").split(",");
    const q = (params.get("q") ?? "").toLowerCase();
    const cases = all.filter(
      (c) =>
        (!quick.includes("critical_high") || c.priority === "critical" || c.priority === "high") &&
        (!quick.includes("unassigned") || !c.owner_user_id) &&
        (!q || String(c.title).toLowerCase().includes(q)),
    );
    return Promise.resolve({ vertical: "cyber", counts: { new: 3 }, cases, total: cases.length, details_unavailable: [] });
  });
  return renderWithProviders(
    <MemoryRouter initialEntries={[entry]}>
      <CtemCases />
      <LocationProbe />
    </MemoryRouter>,
  );
}

const chip = (name: string) =>
  within(screen.getByTestId("ctem-cases-toggles")).getByRole("button", { name: new RegExp(`^${name}`) });

describe("the cases list's quick toggles (#3319)", () => {
  it("filter the rows on Critical and high and leave the search box empty", async () => {
    renderList();
    await screen.findByText("Medium curl");
    fireEvent.click(chip("Critical and high"));
    await waitFor(() => expect(screen.queryByText("Medium curl")).toBeNull());
    expect(screen.getByText("Critical nginx")).toBeInTheDocument();
    expect(screen.getByText("High openssl")).toBeInTheDocument();
    expect(screen.getByRole("searchbox")).toHaveValue("");
    const params = new URLSearchParams(seen.search);
    expect(params.get("c_quick")).toBe("critical_high");
    expect(params.get("c_q")).toBeNull();
  });

  it("combine with a typed search", async () => {
    renderList();
    await screen.findByText("Medium curl");
    fireEvent.click(chip("Critical and high"));
    fireEvent.change(screen.getByRole("searchbox"), { target: { value: "openssl" } });
    await waitFor(() => expect(screen.queryByText("Critical nginx")).toBeNull());
    expect(screen.getByText("High openssl")).toBeInTheDocument();
    expect(screen.queryByText("Medium curl")).toBeNull();
    expect(chip("Critical and high")).toHaveAttribute("aria-pressed", "true");
  });

  it("say no case matches when a toggle leaves no row, never the empty state (UX round 1, B1)", async () => {
    renderList("/ctem/cases", "u-someone-else");
    await screen.findByText("Medium curl");
    fireEvent.click(chip("Unassigned"));
    await waitFor(() => expect(screen.queryByText("Critical nginx")).toBeNull());
    expect(screen.getByTestId("data-table-no-results")).toHaveTextContent("No case matches these filters");
    expect(screen.queryByText("No open exposure on your software")).toBeNull();
  });
});
