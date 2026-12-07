// SPDX-License-Identifier: Apache-2.0

// The filters of a saved sync in its Edit dialog (#1982 S4): the same fields as the add stepper, a change and a
// schedule-only edit both saved at once (#3923: no preview of the next run).

import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";

import type { OrganizationSync } from "@/hooks/api/useOrganizationContextApi";
import { api } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";
import { SyncEditDialog } from "./OrganizationSyncEditDialog";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn(), postForm: vi.fn() },
}));
vi.mock("@/hooks/api/useAuthApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useAuthApi")>()),
  // #2650: the "Act in <module> as" field of a module sync; the caller, picked by default.
  useModuleRunAsCandidates: () => ({ data: [{ id: "me", name: "Ana", email: "ana@example.com", is_self: true, selectable: true, reason: null }], isError: false }),
}));

const get = vi.mocked(api.get);
const post = vi.mocked(api.post);

const sync = (patch: Partial<OrganizationSync> = {}): OrganizationSync => ({
  id: "s-1",
  section: "assets",
  source: "openaev",
  filters: {},
  batch_type: "",
  remove_gone: false,
  direction: "outbound",
  frequency: "daily",
  hour: 6,
  minute: 0,
  weekday: 0,
  timezone: "Europe/Paris",
  enabled: true,
  paused_reason: "",
  owner_email: "admin@example.com",
  next_run_at: null,
  last_run_at: null,
  last_result: null,
  ...patch,
});

beforeEach(() => {
  vi.clearAllMocks();
  get.mockImplementation(async (path: string) => {
    if (path === "/organization-context/syncs/directions") return [{ section: "assets", source: "openaev", directions: ["inbound", "outbound"], reason: "" }];
    if (path === "/auth/me") return { id: "u-1", email: "me.admin@example.com", full_name: "Me Admin" };
    return {};
  });
  post.mockImplementation(async (path: string) => {
    throw new Error(`unexpected POST ${path}`);
  });
});

describe("SyncEditDialog, filters (#1982 S4)", () => {
  it("saves a filter change at once, with no preview of the next run (#3923)", async () => {
    const onSave = vi.fn();
    renderWithProviders(<SyncEditDialog sync={sync()} open saving={false} onClose={() => {}} onSave={onSave} />);
    const filters = await screen.findByTestId("org-sync-edit-filters");
    fireEvent.change(within(filters).getByRole("textbox"), { target: { value: "prod" } });
    expect(screen.queryByRole("button", { name: "Preview the change" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(post).not.toHaveBeenCalled();
    // #2650: a module sync is saved with who it acts as there, the caller by default.
    expect(onSave).toHaveBeenCalledWith(expect.anything(), true, "outbound", { search: "prod" }, "me");
  });

  it("saves a schedule-only edit at once, without a preview or a filter change", async () => {
    const onSave = vi.fn();
    renderWithProviders(<SyncEditDialog sync={sync({ filters: { search: "prod", criticality: [] } })} open saving={false} onClose={() => {}} onSave={onSave} />);
    await screen.findByTestId("org-sync-edit-filters");
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(post).not.toHaveBeenCalled();
    expect(onSave).toHaveBeenCalledWith(expect.anything(), true, "outbound", undefined, "me");
  });

  it("keeps the outbound filters usable after the platform's own values could not be read inbound", async () => {
    get.mockImplementation(async (path: string) => {
      if (path === "/organization-context/syncs/directions") return [{ section: "assets", source: "opencti", directions: ["inbound", "outbound"], reason: "" }];
      if (path === "/organization-context/import/sources")
        return { sections: [{ section: "assets", field: "assets_exposure", sources: [{ source: "opencti", available: true, reason: "", filters: ["labels", "category"] }] }] };
      if (path.startsWith("/organization-context/import/options")) return { options: {}, unavailable: { labels: "not_connected", category: "not_connected" } };
      if (path === "/auth/me") return { id: "u-1", email: "me.admin@example.com", full_name: "Me Admin" };
      return {};
    });
    renderWithProviders(<SyncEditDialog sync={sync({ source: "opencti", direction: "inbound" })} open saving={false} onClose={() => {}} onSave={() => {}} />);
    expect((await screen.findAllByText("OpenCTI is not connected for your account.")).length).toBeGreaterThan(0);
    fireEvent.click(within(screen.getByTestId("org-sync-edit-direction")).getByRole("radio", { name: /Outbound/ }));
    await waitFor(() => expect(screen.queryByText("OpenCTI is not connected for your account.")).toBeNull());
  });

  it("words an outbound sync as a push: notice, schedule helper, filter help and the Filters group title (UX r1 B2, B3)", async () => {
    renderWithProviders(<SyncEditDialog sync={sync()} open saving={false} onClose={() => {}} onSave={() => {}} />);
    expect(await screen.findByTestId("org-shared-context.outbound")).toBeTruthy();
    expect(screen.queryByTestId("org-shared-context.source")).toBeNull();
    expect(screen.getByText("How often the XTM One rows are pushed to the platform again.")).toBeTruthy();
    expect(screen.getByText("Only XTM One rows rated at one of these levels. Empty: every level.")).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Filters" })).toBeTruthy();
    expect(screen.getByText("Which XTM One rows the runs push to OpenAEV.")).toBeTruthy();
  });

  it("draws no filter for Sync all", async () => {
    renderWithProviders(<SyncEditDialog sync={sync({ section: "all", source: "" })} open saving={false} onClose={() => {}} onSave={() => {}} />);
    expect(await screen.findByRole("heading", { name: "Edit the sync" })).toBeTruthy();
    expect(screen.queryByTestId("org-sync-edit-filters")).toBeNull();
  });
});
