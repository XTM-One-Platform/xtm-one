// SPDX-License-Identifier: Apache-2.0

// The owner of the Inventory entry dialog (#5205, follow-up of #5152): a team or a person picked as on the asset page,
// never free text; written through the owner API once the rows are written, never as the row patch's `owner`;
// a bulk form keeps each row's owner until a choice is made; a reader who is not an administrator has no Owner field.

import { describe, expect, it, vi, beforeEach } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";

import { api } from "@/lib/api";
import { renderWithProviders, testQueryClient } from "@/testing/providers";

import { InventoryEntryDialog, type EntryDialogMode } from "./InventoryEntryDialog";
import { ownerSubjects, recordRefs } from "./inventory-entries";

const auth = vi.hoisted(() => ({ isAdmin: true }));
vi.mock("@/hooks/useAuth", () => ({ useAuth: () => ({ isAdmin: auth.isAdmin, user: { id: "me" } }) }));
vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), patch: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));

const get = vi.mocked(api.get);
const post = vi.mocked(api.post);
const patch = vi.mocked(api.patch);
const put = vi.mocked(api.put);

const TEAM = { id: "g-1", name: "Payments team", member_count: 3 };
const RECORD = { id: "r-1", asset_id: "a-1", row_version: 1, name: "payments-api", category: "web_application", subcategory: "", criticality: "high", environment: "production", internet_facing: "yes", owner: "legacy text", group: "", source: "manual", external_id: "x-1" };

beforeEach(() => {
  vi.clearAllMocks();
  auth.isAdmin = true;
  get.mockImplementation(async (path: string) => {
    if (path.startsWith("/groups")) return [TEAM];
    if (path.includes("/assets/records/")) return RECORD;
    if (path.includes("/asset-groups/") && path.endsWith("/owner")) return { owner: null };
    if (path.includes("/users") || path.includes("directory")) return [];
    return { items: [] };
  });
  post.mockImplementation(async (path: string) => {
    if (path.endsWith("/owners/effective")) return { items: { "a-1": { owner: null, origin: null, via_group: null, contributors: [] } } };
    if (path.endsWith("/bulk-update")) return { written: 2, refused: [] };
    return { ...RECORD, id: "r-new", asset_id: "a-new" };
  });
  patch.mockResolvedValue({ ...RECORD, row_version: 2 });
  put.mockResolvedValue({ owner: { kind: "group", id: "g-1" } });
});

function render(section: "assets_exposure" | "asset_groups", mode: EntryDialogMode) {
  const onOpenChange = vi.fn();
  renderWithProviders(<InventoryEntryDialog section={section} mode={mode} onOpenChange={onOpenChange} />);
  return { onOpenChange };
}

async function pickTeam() {
  fireEvent.click(await screen.findByRole("combobox", { name: "Owner" }));
  fireEvent.click(await screen.findByRole("option", { name: /Payments team/ }));
}

describe("InventoryEntryDialog owner (#5205)", () => {
  it("has no free-text owner input: the Owner field is the team and person picker", async () => {
    render("assets_exposure", { kind: "update", id: "r-1" });
    const field = await screen.findByRole("combobox", { name: "Owner" });
    expect(field.getAttribute("maxlength")).toBeNull();
    expect(screen.queryByDisplayValue("legacy text")).not.toBeInTheDocument();
  });

  it("a pick on Update writes through the asset's owner API, never the row patch", async () => {
    render("assets_exposure", { kind: "update", id: "r-1" });
    await pickTeam();
    fireEvent.click(screen.getByTestId("ctem-entry-save"));
    await waitFor(() => expect(put).toHaveBeenCalledWith("/organization-context/assets/a-1/owner", { group_id: "g-1" }));
    for (const [, body] of patch.mock.calls) expect(body).not.toHaveProperty("owner");
  });

  it("a refused owner write is said once, by the dialog, never by a second global toast (UX r2 B1 on #5208)", async () => {
    const detail = "403 Forbidden: owner refused by the server";
    put.mockRejectedValue(new Error(detail));
    renderWithProviders(<InventoryEntryDialog section="assets_exposure" mode={{ kind: "update", id: "r-1" }} onOpenChange={vi.fn()} />, {
      client: testQueryClient({ appMutationCache: true }),
    });
    await pickTeam();
    fireEvent.click(screen.getByTestId("ctem-entry-save"));
    await waitFor(() => expect(put).toHaveBeenCalled());
    expect((await screen.findAllByText("The owner was not saved")).length).toBe(1);
    expect(screen.queryByText(detail)).toBeNull();
  });

  it("a bulk form keeps each row's owner by default and writes no owner", async () => {
    const rows = recordRefs([{ id: "a-1", records: [{ id: "r-1", source: "manual", external_id: "x-1" }] }, { id: "a-2", records: [{ id: "r-2", source: "manual", external_id: "x-2" }] }]);
    const { onOpenChange } = render("assets_exposure", { kind: "bulk", rows });
    expect(await screen.findByRole("combobox", { name: "Owner" })).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("ctem-entry-save"));
    // Nothing changed: the dialog closes without a write.
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(put).not.toHaveBeenCalled();
    expect(patch).not.toHaveBeenCalled();
  });

  it("a bulk pick writes the owner on each asset once", async () => {
    const rows = recordRefs([
      { id: "a-1", records: [{ id: "r-1", source: "manual", external_id: "x-1" }, { id: "r-3", source: "csv", external_id: "x-3" }] },
      { id: "a-2", records: [{ id: "r-2", source: "manual", external_id: "x-2" }] },
    ]);
    render("assets_exposure", { kind: "bulk", rows });
    await pickTeam();
    fireEvent.click(screen.getByTestId("ctem-entry-save"));
    await waitFor(() => expect(put).toHaveBeenCalledTimes(2));
    expect(put).toHaveBeenCalledWith("/organization-context/assets/a-1/owner", { group_id: "g-1" });
    expect(put).toHaveBeenCalledWith("/organization-context/assets/a-2/owner", { group_id: "g-1" });
  });

  it("a bulk pick on asset groups writes through the group owner API", async () => {
    render("asset_groups", { kind: "bulk", rows: [{ id: "grp-1" }, { id: "grp-2" }] });
    await pickTeam();
    fireEvent.click(screen.getByTestId("ctem-entry-save"));
    await waitFor(() => expect(put).toHaveBeenCalledWith("/organization-context/owners/asset_group/grp-1", { group_id: "g-1" }));
    expect(put).toHaveBeenCalledWith("/organization-context/owners/asset_group/grp-2", { group_id: "g-1" });
  });

  it("Add sends no owner in the new row and sets the owner picked once the row exists", async () => {
    render("assets_exposure", { kind: "add" });
    fireEvent.change(await screen.findByRole("textbox", { name: /Name/ }), { target: { value: "new-asset" } });
    await pickTeam();
    fireEvent.click(screen.getByTestId("ctem-entry-save"));
    await waitFor(() => expect(put).toHaveBeenCalledWith("/organization-context/assets/a-new/owner", { group_id: "g-1" }));
    const created = post.mock.calls.find(([path]) => path === "/organization-context/assets");
    expect(created?.[1]).not.toHaveProperty("owner");
  });

  it("a reader who is not an administrator has no Owner field", async () => {
    auth.isAdmin = false;
    render("assets_exposure", { kind: "update", id: "r-1" });
    expect(await screen.findByTestId("ctem-entry-save")).toBeInTheDocument();
    expect(within(screen.getByTestId("ctem-entry-dialog")).queryByText("Owner")).not.toBeInTheDocument();
  });

  it("a bulk form's helper describes the field, never a kept state once a team is picked (UX r1 B1 on #5208)", async () => {
    render("asset_groups", { kind: "bulk", rows: [{ id: "grp-1" }, { id: "grp-2" }] });
    await pickTeam();
    const dialog = screen.getByTestId("ctem-entry-dialog");
    expect(within(dialog).queryByText(/each row keeps its owner/)).not.toBeInTheDocument();
    expect(within(dialog).getByText("The team or person who fixes its exposures, for example Payments team.")).toBeInTheDocument();
  });

  it("an owner that could not be read shows no pinned No owner (UX r1 B2 on #5208)", async () => {
    post.mockImplementation(async (path: string) => {
      if (path.endsWith("/owners/effective")) throw new Error("500");
      return { ...RECORD };
    });
    render("assets_exposure", { kind: "update", id: "r-1" });
    expect(await screen.findByText("The owner could not be loaded. The other fields still save.", {}, { timeout: 8000 })).toBeInTheDocument();
    const field = screen.getByRole("combobox", { name: "Owner" });
    expect((field as HTMLInputElement).value).toBe("");
    expect(field.getAttribute("placeholder")).toBe("Not loaded");
  }, 10000);

  it("Add pins No owner, the term Update uses for the same state (UX r1 B3 on #5208)", async () => {
    render("assets_exposure", { kind: "add" });
    fireEvent.click(await screen.findByRole("combobox", { name: "Owner" }));
    expect(await screen.findByRole("option", { name: /Payments team/ })).toBeInTheDocument();
    const names = screen.getAllByRole("option").map((o) => o.textContent ?? "");
    expect(names.some((n) => n.includes("No owner"))).toBe(true);
    expect(names.some((n) => n.trim() === "None")).toBe(false);
  });

  it("names each asset once for an owner write, and each group by its id", () => {
    const rows = [{ id: "r-1", asset_id: "a-1" }, { id: "r-2", asset_id: "a-1" }, { id: "r-3" }];
    expect(ownerSubjects("assets_exposure", rows)).toEqual(["a-1"]);
    expect(ownerSubjects("asset_groups", [{ id: "g-1" }, { id: "g-2" }])).toEqual(["g-1", "g-2"]);
  });
});
