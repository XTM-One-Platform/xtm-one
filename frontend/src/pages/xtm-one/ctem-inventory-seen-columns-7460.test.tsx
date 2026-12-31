// SPDX-License-Identifier: Apache-2.0

// The first and last seen columns of the asset list (#7460): off by default, dated with the year, sorted by the server.

import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";
import CtemInventory from "./CtemInventory";

const asked = vi.hoisted(() => ({ queries: [] as { sort?: string; order?: string }[] }));
vi.mock("@/hooks/useAuth", () => ({ useAuth: () => ({ isAdmin: true, isLoading: false }) }));

vi.mock("@/lib/commands/CommandsProvider", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/commands/CommandsProvider")>()),
  useCommandSections: () => {},
}));

vi.mock("@/hooks/api/useAssetOwnersApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useAssetOwnersApi")>()),
  useEffectiveOwners: () => ({ isLoading: false, isError: false, data: { items: {} } }),
}));

vi.mock("@/hooks/api/useInventoryApi", async (importOriginal) => {
  const asset = (id: string, first_seen: string | null, last_seen: string | null) => ({
    id,
    name: id,
    category: "host",
    subcategory: null,
    criticality: null,
    internet_facing: null,
    os_family: null,
    os_version: null,
    sources: ["defender"],
    software_count: 0,
    merged_on: [],
    first_seen,
    last_seen,
  });
  const items = [asset("srv-1", "2025-03-14T12:00:00Z", "2026-12-28T12:00:00Z"), asset("srv-2", null, null)];
  return {
    ...(await importOriginal<typeof import("@/hooks/api/useInventoryApi")>()),
    useCanonicalAssets: (query: { sort?: string; order?: string }) => {
      asked.queries.push(query);
      return { data: { items, total: 2, offset: 0, limit: 50 }, isLoading: false, isError: false, refetch: () => undefined };
    },
    useAssetFacets: () => ({ data: undefined }),
    useRecordAssetDecision: () => ({ isPending: false, mutate: () => undefined, mutateAsync: async () => undefined }),
  };
});

vi.mock("@/hooks/api/useOrganizationContextApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useOrganizationContextApi")>()),
  useOrganizationContext: () => ({ data: { profile: {} } }),
  usePatchOrganizationContext: () => ({ isPending: false, mutate: () => undefined }),
}));

describe("asset list, first and last seen", () => {
  it("adds the two columns on demand, with the year, and asks the server for the sort", async () => {
    renderWithProviders(
      <MemoryRouter initialEntries={["/ctem/inventory"]}>
        <Routes>
          <Route path="/ctem/inventory/:tab?" element={<CtemInventory />} />
        </Routes>
      </MemoryRouter>,
    );
    expect(screen.queryByRole("columnheader", { name: /First seen/ })).toBeNull();
    expect(asked.queries[asked.queries.length - 1]).toMatchObject({ sort: "name", order: "asc" });

    fireEvent.click(screen.getByRole("button", { name: /^Columns/ }));
    fireEvent.click(screen.getByRole("button", { name: "First seen" }));
    fireEvent.click(screen.getByRole("button", { name: "Last seen" }));
    expect(screen.getByText("Mar 14, 2025")).toBeInTheDocument();
    expect(screen.getByText("Dec 28, 2026")).toBeInTheDocument();

    const header = screen.getByRole("columnheader", { name: /First seen/, hidden: true });
    fireEvent.click(header.querySelector("button")!);
    await waitFor(() => expect(asked.queries[asked.queries.length - 1]).toMatchObject({ sort: "first_seen", order: "desc" }));
  });
});
