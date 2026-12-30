// SPDX-License-Identifier: Apache-2.0

// #7355: the update form and the bulk edit take the fields the backend lists on a synced asset, the criticality one of
// them; a locked field says why; a write says how many signals on the watchlist will be checked again.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";

import { api } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";
import { InventoryEntryDialog, type EntryDialogMode } from "./InventoryEntryDialog";

vi.mock("@/hooks/useAuth", () => ({ useAuth: () => ({ isAdmin: false, user: { id: "me" } }) }));
vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), patch: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));

const get = vi.mocked(api.get);
const post = vi.mocked(api.post);
const patch = vi.mocked(api.patch);

const FIELDS = { assets_exposure: ["environment", "asset_owner", "products", "group", "description", "criticality", "tags"], asset_groups: ["description"] };
const RECORD = { id: "r-1", asset_id: "a-1", row_version: 1, name: "srv-1", category: "host", subcategory: "", criticality: "unknown", environment: "", internet_facing: "unknown", group: "", tags: ["edr"], source: "intune", external_id: "d-1" };
const ROWS = [
  { id: "r-1", source: "intune", external_id: "d-1" },
  { id: "r-2", source: "openaev", external_id: "o-1" },
];

let fields: () => unknown;

beforeEach(() => {
  vi.clearAllMocks();
  fields = () => FIELDS;
  get.mockImplementation(async (path: string) => {
    if (path.endsWith("/editable-fields")) return fields();
    if (path.includes("/assets/records/")) return RECORD;
    return { items: [] };
  });
  patch.mockResolvedValue({ ...RECORD, criticality: "high", signals_to_check: 1 });
  post.mockResolvedValue({ written: 2, refused: [], signals_to_check: 168666 });
});

const render = (mode: EntryDialogMode) => renderWithProviders(<InventoryEntryDialog section="assets_exposure" mode={mode} onOpenChange={vi.fn()} />);

async function pick(level: RegExp) {
  fireEvent.click(await screen.findByRole("combobox", { name: "Criticality" }));
  fireEvent.click(await screen.findByRole("option", { name: level }));
}

describe("the criticality of a synced asset", () => {
  it("is set on the form, with the tags and the description, never a field its source owns", async () => {
    render({ kind: "update", id: "r-1" });
    expect(await screen.findByText("Microsoft Intune sends no criticality. The one you set is kept at each sync.")).toBeInTheDocument();
    await pick(/^High/);
    fireEvent.change(screen.getByRole("textbox", { name: "Description" }), { target: { value: "Runs payments" } });
    fireEvent.click(screen.getByTestId("ctem-entry-save"));
    await waitFor(() => expect(patch).toHaveBeenCalled());
    const body = patch.mock.calls[0][1] as Record<string, unknown>;
    expect(body).toMatchObject({ criticality: "high", description: "Runs payments", tags: ["edr"] });
    for (const key of ["name", "category", "internet_facing"]) expect(body).not.toHaveProperty(key);
    expect(await screen.findByText("1 signal on the watchlist will be checked again.")).toBeInTheDocument();
  });

  it("a locked field says its source sent it, or is the only one that can and sent nothing", async () => {
    render({ kind: "update", id: "r-1" });
    expect(await screen.findAllByText("Sent by Microsoft Intune, which keeps it up to date.")).toHaveLength(2);
    expect(screen.getByText("Only Microsoft Intune can set it, and it sends no value.")).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: /^Name/ })).toBeDisabled();
  });

  it("is set in bulk on assets of several sources in one write, whose answer names the signals", async () => {
    render({ kind: "bulk", rows: ROWS });
    await waitFor(() => expect(screen.getByTestId("ctem-entry-save")).toBeEnabled());
    await pick(/^High/);
    fireEvent.click(screen.getByTestId("ctem-entry-save"));
    await waitFor(() => expect(post).toHaveBeenCalledWith("/inventory/assets/bulk-update", { ids: ["r-1", "r-2"], patch: { criticality: "high" } }));
    const note = await screen.findByText("More than 10K signals on the watchlist will be checked again. Cases open a few at a time.");
    // The exact count, on keyboard focus.
    fireEvent.focus(note);
    expect(await screen.findByRole("tooltip")).toHaveTextContent("More than 10,000 signals on the watchlist");
  });

  it("a bulk save says how many assets keep the level their source sends", async () => {
    const written = [
      { ...RECORD, criticality: "very_high" },
      { ...RECORD, id: "r-2", source: "opencrq", criticality: "low" },
      { ...RECORD, id: "r-3", source: "opencrq", criticality: "high" },
    ];
    post.mockResolvedValue({ written: 3, refused: [], records: written, signals_to_check: 1240 });
    render({ kind: "bulk", rows: [...ROWS, { id: "r-3", source: "opencrq", external_id: "q-1" }] });
    await waitFor(() => expect(screen.getByTestId("ctem-entry-save")).toBeEnabled());
    await pick(/^Very high/);
    fireEvent.click(screen.getByTestId("ctem-entry-save"));
    const note = await screen.findByText(/^2 assets keep the criticality OpenCRQ sends\./);
    expect(note).toHaveTextContent("1.2K signals on the watchlist will be checked again.");
  });

  it("the form of one asset says its source keeps its own level", async () => {
    patch.mockResolvedValue({ ...RECORD, source: "opencrq", criticality: "low", signals_to_check: 0 });
    render({ kind: "update", id: "r-1" });
    await pick(/^Very high/);
    fireEvent.click(screen.getByTestId("ctem-entry-save"));
    expect(await screen.findByText("1 asset keeps the criticality OpenCRQ sends.")).toBeInTheDocument();
  });

  it("a save that leaves the level as it was does not send it", async () => {
    render({ kind: "update", id: "r-1" });
    fireEvent.change(await screen.findByRole("textbox", { name: "Description" }), { target: { value: "Runs payments" } });
    fireEvent.click(screen.getByTestId("ctem-entry-save"));
    await waitFor(() => expect(patch).toHaveBeenCalled());
    expect(patch.mock.calls[0][1]).toMatchObject({ description: "Runs payments" });
    expect(patch.mock.calls[0][1]).not.toHaveProperty("criticality");
  });

  it("a signal count that did not answer is said without a figure", async () => {
    post.mockResolvedValue({ written: 2, refused: [], signals_to_check: null });
    render({ kind: "bulk", rows: ROWS });
    await waitFor(() => expect(screen.getByTestId("ctem-entry-save")).toBeEnabled());
    await pick(/^Low/);
    fireEvent.click(screen.getByTestId("ctem-entry-save"));
    expect(await screen.findByText("The signals on the watchlist for these assets will be checked again.")).toBeInTheDocument();
  });

  it("the form waits for the list of the backend and offers Retry without it", async () => {
    fields = () => {
      throw new Error("500");
    };
    render({ kind: "update", id: "r-1" });
    expect(await screen.findByRole("button", { name: "Retry" }, { timeout: 8000 })).toBeInTheDocument();
    expect(screen.queryByTestId("ctem-entry-save")).toBeNull();
  }, 10000);
});
