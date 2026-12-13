// SPDX-License-Identifier: Apache-2.0

// The Owner column of CTEM > Inventory > Asset groups (#5310): the owner set on the group (a team or a person, read
// in one call for the page), the same as the group page; never the owner text a source synced on the row.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { api } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";

import { AssetGroupsTab } from "./InventoryProfileTabs";

const saved = vi.hoisted(() => ({ blobs: [] as Blob[] }));
vi.mock("@/lib/utils", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/utils")>()),
  saveBlobAs: (blob: Blob) => saved.blobs.push(blob),
}));
vi.mock("@/hooks/useAuth", () => ({ useAuth: () => ({ isAdmin: false, user: { id: "me" } }) }));
vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), patch: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));

const get = vi.mocked(api.get);
const post = vi.mocked(api.post);

function group(id: string, name: string) {
  return {
    id,
    row_version: 1,
    name,
    description: "",
    environment: "production",
    internet_facing: "yes",
    // The text a source synced: never the owner shown.
    owner: "CTEM Operators",
    criticality: "",
    tags: [],
    products: [],
    member_count: 2,
    source: "openaev",
    external_id: id,
  };
}

beforeEach(() => {
  vi.clearAllMocks();
  saved.blobs = [];
  get.mockImplementation(async (path: string) => {
    if (path === "/inventory/asset-groups") return { items: [group("g-ovh", "OVHCloud Servers"), group("g-none", "Lab")] };
    return { items: [] };
  });
  post.mockImplementation(async (path: string) => {
    if (path === "/inventory/asset-groups/owners") {
      return { items: { "g-ovh": { kind: "group", id: "t-1", name: "Platform Team", members: 2, origin: "person" }, "g-none": null } };
    }
    return { items: {} };
  });
});

function render() {
  return renderWithProviders(
    <MemoryRouter>
      <AssetGroupsTab add={{ open: false, onClose: () => undefined }} />
    </MemoryRouter>,
  );
}

describe("AssetGroupsTab owner (#5310)", () => {
  it("reads the owners of the page in one call and never shows the synced owner text", async () => {
    render();
    expect(await screen.findByText("Platform Team")).toBeInTheDocument();
    expect(screen.queryByText("CTEM Operators")).not.toBeInTheDocument();
    const calls = post.mock.calls.filter(([path]) => path === "/inventory/asset-groups/owners");
    expect(calls).toHaveLength(1);
    expect(calls[0][1]).toEqual({ group_ids: ["g-none", "g-ovh"] });
  });

  it("exports the owner set on the group in the CSV, nothing for a group with none", async () => {
    render();
    await screen.findByText("Platform Team");
    fireEvent.click(screen.getByRole("button", { name: "Export CSV" }));
    await vi.waitFor(() => expect(saved.blobs).toHaveLength(1));
    const csv = (await saved.blobs[0].text()).replace(/^\ufeff/, "");
    expect(csv).toContain("Platform Team");
    expect(csv).not.toContain("CTEM Operators");
  });
});
