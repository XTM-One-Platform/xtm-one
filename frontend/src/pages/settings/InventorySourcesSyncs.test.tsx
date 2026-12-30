// SPDX-License-Identifier: Apache-2.0

import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { api } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";
import type { OrganizationImportJob, OrganizationSource, OrganizationSync } from "@/hooks/api/useOrganizationContextApi";
import { InventorySourcesSyncs } from "./InventorySourcesSyncs";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn(), postForm: vi.fn() },
}));

const auth = vi.hoisted(() => ({ isAdmin: true }));
vi.mock("@/hooks/useAuth", () => ({ useAuth: () => auth }));

const get = vi.mocked(api.get);
const post = vi.mocked(api.post);
const put = vi.mocked(api.put);
const del = vi.mocked(api.delete);

const sync = (patch: Partial<OrganizationSync> = {}): OrganizationSync => ({
  id: "s-1",
  section: "assets",
  source: "opencti",
  filters: { labels: ["dmz"] },
  batch_type: "generic_asset",
  remove_gone: false,
  frequency: "daily",
  hour: 6,
  minute: 0,
  weekday: 0,
  timezone: "Europe/Paris",
  enabled: true,
  paused_reason: "",
  owner_email: "admin@example.com",
  next_run_at: "2099-01-01T05:00:00Z",
  last_run_at: "2026-11-14T05:00:00Z",
  last_result: { added: 3, updated: 1, removed: 0, version: 9, error: null },
  ...patch,
});

const source = (patch: Partial<OrganizationSource> = {}): OrganizationSource => ({
  key: "opencti",
  display_name: "OpenCTI",
  rows: { assets_exposure: 1186 },
  total: 1186,
  written_by_agent: "",
  sync_ids: ["s-1"],
  ...patch,
});

const plan = { source: "opencti", mode: "purge", count: 1186, counts: { assets_exposure: 1186 }, rows: {}, kept_elsewhere: { assets_exposure: ["web-01"] } };

function serve(syncs: OrganizationSync[], sources: OrganizationSource[], jobs: OrganizationImportJob[] = []) {
  get.mockImplementation(async (path: string) => {
    if (path.startsWith("/inventory/import/jobs")) return jobs;
    if (path.startsWith("/inventory/syncs/directions")) return [];
    if (path.includes("/history")) return [{ at: "2026-11-14T05:00:00Z", action: "run", by: null, summary: "", trigger: "schedule", added: 3, updated: 1, removed: 0, version: 9, error: null }];
    if (path.includes("rows-preview")) return plan;
    if (path.startsWith("/inventory/syncs")) return syncs;
    if (path.startsWith("/inventory/sources")) return sources;
    if (path.startsWith("/auth/me")) return { email: "admin@example.com" };
    return [];
  });
}

function render(scope: "" | "profile" | "inventory" = "") {
  renderWithProviders(
    <MemoryRouter>
      <InventorySourcesSyncs scope={scope} onAddSource={() => {}} />
    </MemoryRouter>,
  );
}

const rows = async () => {
  await waitFor(() => expect(screen.getAllByTestId("organization-sources.row").length).toBeGreaterThan(0));
  return screen.getAllByTestId("organization-sources.row");
};

beforeEach(() => {
  vi.clearAllMocks();
  auth.isAdmin = true;
});

const importJob = (patch: Partial<OrganizationImportJob> = {}): OrganizationImportJob => ({
  id: "job-1",
  section: "assets",
  source: "defender",
  state: "running",
  sync_id: null,
  queued_at: new Date().toISOString(),
  started_at: new Date().toISOString(),
  ended_at: null,
  progress: { phase: "devices", pages: 2, rows: 400, total_rows: 400 },
  result: null,
  error: null,
  error_code: null,
  started_by_email: "admin@example.com",
  ...patch,
});

describe("InventorySourcesSyncs, background imports (#5216, UX r1 on #5221)", () => {
  it("B1: a first import of a platform with no row and no sync gets its own row, running", async () => {
    serve([], [], [importJob()]);
    render("inventory");
    const all = await rows();
    const row = all.find((r) => r.textContent?.includes("Microsoft Defender for Endpoint"));
    expect(row?.textContent).toContain("Reading devices: 400 rows, 2 pages");
    expect(row?.textContent).toContain("Running");
  });

  it("B1: an import of a profile section is not listed on the Inventory table", async () => {
    serve([], [source()], [importJob({ section: "pirs", source: "opencti" })]);
    render("inventory");
    const all = await rows();
    expect(all).toHaveLength(1);
  });

  it("B2 and B5: a failed import says so in Last run and State, and Retry is in the actions menu", async () => {
    serve(
      [sync({ last_run_at: "2026-11-14T05:00:00Z" })],
      [source()],
      [importJob({ source: "opencti", state: "failed", ended_at: new Date().toISOString(), error: "OpenCTI: Could not connect", error_code: "unreachable" })],
    );
    post.mockResolvedValue(importJob({ source: "opencti", state: "queued" }));
    render();
    const [row] = await rows();
    expect(within(row).getByTestId("organization-sources.import-failed").textContent).toContain("OpenCTI unreachable");
    expect(row.textContent).toContain("Failed");
    expect(row.textContent).not.toContain("3 added");
    fireEvent.pointerDown(within(row).getByRole("button", { name: "Actions on OpenCTI" }), { button: 0, ctrlKey: false });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Retry the import" }));
    await waitFor(() => expect(post).toHaveBeenCalledWith("/inventory/import/jobs/assets/opencti/retry", {}));
  });

  it("B5: an import older than the sync's last run leaves the sync's own outcome", async () => {
    serve([sync({ last_run_at: new Date().toISOString() })], [source()], [importJob({ source: "opencti", state: "failed", ended_at: "2026-11-01T00:00:00Z", error_code: "timeout" })]);
    render();
    const [row] = await rows();
    expect(within(row).queryByTestId("organization-sources.import-failed")).toBeNull();
    expect(row.textContent).not.toContain("Failed");
  });
});

describe("InventorySourcesSyncs (#1276)", () => {
  it("reads only its location's syncs and sources when given a scope", async () => {
    serve([sync()], [source()]);
    render("inventory");
    await rows();
    expect(get).toHaveBeenCalledWith("/inventory/syncs?scope=inventory");
    expect(get).toHaveBeenCalledWith("/inventory/sources?scope=inventory");
  });

  it("lists one row per sync and per source with no sync, no Kind (#5308), never a raw slug, Typed or a hand row", async () => {
    serve(
      [sync()],
      [
        source(),
        source({ key: "ciso-office", display_name: "ciso-office", rows: { primary_assets: 4 }, total: 4, written_by_agent: "CISO Office", sync_ids: [] }),
      ],
    );
    render();
    const all = await rows();
    expect(all).toHaveLength(2);
    const text = all.map((row) => row.textContent ?? "").join(" | ");
    expect(text).not.toContain("Platform sync");
    expect(text).not.toContain("Agent or partner");
    expect(screen.queryByRole("columnheader", { name: /Kind/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /^Kind/ })).toBeNull();
    expect(text).toContain("Written by agent CISO Office");
    // The rows a person entered are no source (#5261): no row, no count.
    expect(text).not.toContain("Entered by hand");
    expect(text).not.toContain("ciso-office");
    expect(text).not.toContain("Typed");
    expect(screen.getByTestId("organization-sources.summary").textContent).toContain("2 sources, 1 sync");
  });

  it("deletes a sync with the purge choice, counts from the dry run, other sources' rows named as kept", async () => {
    serve([sync()], [source()]);
    del.mockResolvedValue(undefined);
    render();
    const [row] = await rows();
    fireEvent.pointerDown(within(row).getByRole("button", { name: "Actions on OpenCTI" }), { button: 0, ctrlKey: false });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Delete OpenCTI" }));
    const dialog = await screen.findByTestId("organization-sources.delete");
    // An ICU plural per section (UX r1 B6 on #1294).
    await waitFor(() => expect(dialog.textContent).toContain("It wrote 1,186 assets."));
    fireEvent.click(within(dialog).getByRole("radio", { name: /Purge the rows it wrote/ }));
    expect((await within(dialog).findByTestId("organization-sources.delete-kept")).textContent).toContain("web-01");
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete and purge 1,186 rows" }));
    await waitFor(() => expect(del).toHaveBeenCalledWith("/inventory/syncs/s-1?rows=purge"));
  });

  it("keeps the rows by default when a sync is deleted", async () => {
    serve([sync()], [source()]);
    del.mockResolvedValue(undefined);
    render();
    const [row] = await rows();
    fireEvent.pointerDown(within(row).getByRole("button", { name: "Actions on OpenCTI" }), { button: 0, ctrlKey: false });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Delete OpenCTI" }));
    const dialog = await screen.findByTestId("organization-sources.delete");
    expect(within(dialog).getByText("The sync stops and stays listed as Once with its rows: edit it to repeat it.")).toBeTruthy();
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete the sync" }));
    await waitFor(() => expect(del).toHaveBeenCalledWith("/inventory/syncs/s-1?rows=leave"));
  });

  it("deletes a Once sync with its rows, no Keep choice: its rows never outlive it (#5395)", async () => {
    serve([sync({ frequency: "once" })], [source()]);
    del.mockResolvedValue(undefined);
    render();
    const [row] = await rows();
    fireEvent.pointerDown(within(row).getByRole("button", { name: "Actions on OpenCTI" }), { button: 0, ctrlKey: false });
    expect(await screen.findByRole("menuitem", { name: /Edit/ })).toBeTruthy();
    fireEvent.click(screen.getByRole("menuitem", { name: "Delete OpenCTI" }));
    const dialog = await screen.findByTestId("organization-sources.delete");
    expect(within(dialog).queryByTestId("organization-sources.delete-mode")).toBeNull();
    // The dialog names the sync whatever its schedule (UX round 1 B1).
    expect(within(dialog).getByRole("heading", { name: "Delete the sync of OpenCTI?" })).toBeTruthy();
    expect(within(dialog).queryByRole("button", { name: /^Purge/ })).toBeNull();
    fireEvent.click(within(dialog).getByRole("button", { name: /^Delete and purge/ }));
    await waitFor(() => expect(del).toHaveBeenCalledWith("/inventory/syncs/s-1?rows=purge"));
  });

  it.each([
    ["an inbound one-off asset sync", {}, true],
    ["a one-off sync of groups", { section: "asset_groups" }, false],
    ["an outbound one", { direction: "outbound" }, false],
  ] as const)("suggests to repeat %s only when it reads assets (#7327)", async (_name, over, expected) => {
    serve([sync({ section: "assets", direction: "inbound", frequency: "once", next_run_at: null, ...over })], [source()]);
    render();
    const [row] = await rows();
    expect(row.textContent).toContain(expected ? "Repeat it to detect missing assets" : "Not scheduled");
    expect(row.textContent?.includes("Repeat it to detect missing assets")).toBe(expected);
  });

  it("purges the rows of an agent source with no sync", async () => {
    serve(
      [],
      [source({ key: "ciso-office", display_name: "ciso-office", rows: { primary_assets: 4 }, total: 4, written_by_agent: "CISO Office", sync_ids: [] })],
    );
    post.mockResolvedValue({ ...plan, source: "ciso-office", count: 4 });
    render();
    const all = await rows();
    const agent = all.find((row) => row.textContent?.includes("CISO Office"));
    if (!agent) throw new Error("agent row missing");
    fireEvent.pointerDown(within(agent).getByRole("button", { name: "Actions on CISO Office" }), { button: 0, ctrlKey: false });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Delete CISO Office" }));
    const dialog = await screen.findByTestId("organization-sources.delete");
    // #5308: no hand-over, no radio: a source with no sync is deleted with its rows.
    expect(within(dialog).queryByRole("radio")).toBeNull();
    fireEvent.click(within(dialog).getByRole("button", { name: /^Purge/ }));
    await waitFor(() => expect(post).toHaveBeenCalledWith("/inventory/sources/ciso-office/rows", { mode: "purge" }));
  });

  it.each([
    ["opencrq", "OpenCRQ", { primary_assets: 9 }],
    ["opencti", "OpenCTI", { assets_exposure: 12 }],
    ["openaev", "OpenAEV", { software: 4 }],
  ] as const)("gives a %s source whose rows outlived their sync one Delete that purges, no hand-over, no Set up a sync (#5308)", async (key, name, counts) => {
    const total = Object.values(counts).reduce((a, b) => a + b, 0);
    serve([], [source({ key, display_name: name, rows: counts, total, sync_ids: [] })]);
    post.mockResolvedValue({ ...plan, source: key, count: total });
    render("inventory");
    const [row] = await rows();
    expect(row.textContent).toContain("No sync scheduled");
    fireEvent.pointerDown(within(row).getByRole("button", { name: `Actions on ${name}` }), { button: 0, ctrlKey: false });
    expect(await screen.findByRole("menuitem", { name: `Delete ${name}` })).toBeTruthy();
    expect(screen.queryByRole("menuitem", { name: "Set up a sync" })).toBeNull();
    expect(screen.queryByRole("menuitem", { name: /hand over/ })).toBeNull();
    fireEvent.click(screen.getByRole("menuitem", { name: `Delete ${name}` }));
    const dialog = await screen.findByTestId("organization-sources.delete");
    expect(within(dialog).queryByText("Keep the rows, editable by hand")).toBeNull();
    fireEvent.click(within(dialog).getByRole("button", { name: /^Purge/ }));
    await waitFor(() => expect(post).toHaveBeenCalledWith(`/inventory/sources/${key}/rows`, { mode: "purge" }));
  });

  it("offers no action on a connected platform with no row and no sync (#1940)", async () => {
    serve([], [source({ key: "opencrq", display_name: "OpenCRQ", rows: {}, total: 0, sync_ids: [] })]);
    render("inventory");
    const [row] = await rows();
    expect(row.textContent).toContain("No sync scheduled");
    expect(within(row).queryByRole("button", { name: /Actions on/ })).toBeNull();
  });

  it("purges the rows of an API source with no sync (#1940: every source but hand rows)", async () => {
    serve([], [source({ key: "api", display_name: "api", rows: { assets_exposure: 2 }, total: 2, sync_ids: [] })]);
    post.mockResolvedValue({ ...plan, source: "api", count: 2 });
    render();
    const [row] = await rows();
    fireEvent.pointerDown(within(row).getByRole("button", { name: /Actions on/ }), { button: 0, ctrlKey: false });
    expect(screen.queryByRole("menuitem", { name: "Set up a sync" })).toBeNull();
    fireEvent.click(await screen.findByRole("menuitem", { name: /^Delete/ }));
    const dialog = await screen.findByTestId("organization-sources.delete");
    fireEvent.click(within(dialog).getByRole("button", { name: /^Purge/ }));
    await waitFor(() => expect(post).toHaveBeenCalledWith("/inventory/sources/api/rows", { mode: "purge" }));
  });

  it("queues a sync with Run now; the row says Queued, no toast repeats it (#5131)", async () => {
    serve([sync()], [source()]);
    post.mockResolvedValue(sync({ queued: true }));
    render();
    const [row] = await rows();
    fireEvent.click(within(row).getByRole("button", { name: "Run OpenCTI now" }));
    await waitFor(() => expect(post).toHaveBeenCalledWith("/inventory/syncs/s-1/run", {}));
    expect(screen.queryByText("The sync ran and failed")).toBeNull();
    expect(screen.queryByText("Sync run")).toBeNull();
  });

  it("shows a running sync with its turning icon and start, its controls off with the reason (#5131)", async () => {
    serve([sync({ running_since: "2026-12-12T05:10:00Z" })], [source()]);
    render();
    const [row] = await rows();
    expect(within(row).getByTestId("organization-sources.running").textContent).toContain("Running");
    expect(within(row).getByTestId("organization-sources.running").querySelector(".motion-safe\\:animate-spin")).toBeTruthy();
    expect(row.textContent).toContain("Running since");
    expect((within(row).getByRole("button", { name: "Run OpenCTI now" }) as HTMLButtonElement).disabled).toBe(true);
    // The summary counts it, and Run all syncs waits for it to end.
    expect(screen.getByTestId("organization-sources.summary").textContent).toContain("1 running");
    expect((screen.getByRole("button", { name: /Run all syncs/ }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.pointerDown(within(row).getByRole("button", { name: /Actions on/ }), { button: 0, ctrlKey: false });
    const edit = await screen.findByRole("menuitem", { name: /Edit/ });
    expect(edit.getAttribute("aria-disabled") ?? edit.getAttribute("data-disabled")).not.toBeNull();
    expect(screen.getAllByText("Sync running").length).toBeGreaterThan(0);
  });

  it("shows a queued sync and counts it in the summary (#5131)", async () => {
    serve([sync({ queued: true }), sync({ id: "s-2", source: "openaev", section: "software" })], [source(), source({ key: "openaev", display_name: "OpenAEV", sync_ids: ["s-2"] })]);
    render();
    const all = await rows();
    const queued = all.find((row) => row.textContent?.includes("OpenCTI"));
    expect(within(queued!).getByTestId("organization-sources.queued").textContent).toContain("Queued");
    expect(screen.getByTestId("organization-sources.summary").textContent).toContain("1 queued");
  });

  it("says a running sync after a failed run in the neutral tone, never the old error (UX r1 B1 on #5142)", async () => {
    serve(
      [
        sync({ running_since: "2026-12-12T05:10:00Z", last_run_at: "2026-12-12T04:00:00Z", last_result: { error: "OrganizationAssetsBusyError" } }),
        sync({ id: "s-2", source: "openaev", section: "software", queued: true, last_run_at: "2026-12-12T04:00:00Z", last_result: { error: "boom" } }),
      ],
      [source(), source({ key: "openaev", display_name: "OpenAEV", sync_ids: ["s-2"] })],
    );
    render();
    const all = await rows();
    const running = all.find((row) => row.textContent?.includes("OpenCTI"))!;
    const queued = all.find((row) => row.textContent?.includes("OpenAEV"))!;
    expect(within(running).getByTestId("organization-sources.last-busy").textContent).toContain("Running since");
    expect(within(running).queryByTestId("organization-sources.last-error")).toBeNull();
    expect(within(queued).getByTestId("organization-sources.last-busy")).toBeTruthy();
    expect(within(queued).queryByTestId("organization-sources.last-error")).toBeNull();
  });

  it("shows a reader every row and state, with no Run, Add or edit control (#5131)", async () => {
    auth.isAdmin = false;
    serve([sync({ running_since: "2026-12-12T05:10:00Z" })], [source()]);
    renderWithProviders(
      <MemoryRouter>
        <InventorySourcesSyncs scope="inventory" />
      </MemoryRouter>,
    );
    const [row] = await rows();
    expect(within(row).getByTestId("organization-sources.running")).toBeTruthy();
    expect(within(row).queryByRole("button", { name: "Run OpenCTI now" })).toBeNull();
    expect(screen.queryByRole("button", { name: /Add a sync/ })).toBeNull();
    fireEvent.pointerDown(within(row).getByRole("button", { name: /Actions on/ }), { button: 0, ctrlKey: false });
    expect(await screen.findByRole("menuitem", { name: "View history" })).toBeTruthy();
    expect(screen.queryByRole("menuitem", { name: "Edit" })).toBeNull();
    expect(screen.queryByRole("menuitem", { name: /Delete/ })).toBeNull();
  });

  it("disables a sync from its menu", async () => {
    serve([sync()], [source()]);
    put.mockResolvedValue(sync({ enabled: false }));
    render();
    const [row] = await rows();
    fireEvent.pointerDown(within(row).getByRole("button", { name: "Actions on OpenCTI" }), { button: 0, ctrlKey: false });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Disable" }));
    await waitFor(() => expect(put).toHaveBeenCalledWith("/inventory/syncs/s-1", expect.objectContaining({ enabled: false })));
  });

  it("names a disabled sync with one word: state, next run and menu (UX r1 B5 on #1294)", async () => {
    serve([sync({ enabled: false })], [source()]);
    render();
    const [row] = await rows();
    expect(row.textContent).toContain("Disabled");
    expect(row.textContent).toContain("Disabled: enable it to run again");
    expect(row.textContent).not.toContain("Paused");
    fireEvent.pointerDown(within(row).getByRole("button", { name: "Actions on OpenCTI" }), { button: 0, ctrlKey: false });
    expect(await screen.findByRole("menuitem", { name: "Enable" })).toBeTruthy();
    expect(screen.queryByRole("menuitem", { name: "Resume" })).toBeNull();
  });

  it("counts a platform with several syncs as one source, and gives each kind with no sync its own schedule words (UX r1 B3, B4 on #1294)", async () => {
    serve(
      [sync({ id: "s-1", source: "openaev" }), sync({ id: "s-2", source: "openaev", section: "software" })],
      [
        source({ key: "openaev", display_name: "OpenAEV", sync_ids: ["s-1", "s-2"] }),
        source({ key: "csv", display_name: "csv", rows: { assets_exposure: 3 }, total: 3, sync_ids: [] }),
        source({ key: "api", display_name: "api", rows: { assets_exposure: 2 }, total: 2, sync_ids: [] }),
      ],
    );
    render();
    const all = await rows();
    expect(screen.getByTestId("organization-sources.summary").textContent).toContain("3 sources, 2 syncs");
    const text = all.map((row) => row.textContent ?? "").join(" | ");
    expect(text).toContain("Writes at each CSV import");
    expect(text).toContain("Writes at each API call");
    expect(text).not.toContain("Changes when a person edits the profile");
  });

  it("lands an Assets chip filtered on the source key and draws a section with no Source filter as plain text (UX round 5 on #1254, B11)", async () => {
    serve(
      [sync({ id: "s-1", source: "openaev", section: "software" })],
      [
        source({ key: "openaev", display_name: "OpenAEV", rows: { software: 4 }, total: 4, sync_ids: ["s-1"] }),
        source({ key: "csv", display_name: "csv", rows: { assets_exposure: 12 }, total: 12, sync_ids: [] }),
      ],
    );
    render("inventory");
    const all = await rows();
    const csv = all.find((row) => row.textContent?.includes("CSV import"));
    const openaev = all.find((row) => row.textContent?.includes("OpenAEV"));
    if (!csv || !openaev) throw new Error("rows missing");
    const assets = within(csv).getByTestId("organization-sources.chip");
    expect(assets.tagName).toBe("BUTTON");
    expect(assets.getAttribute("aria-label")).toBe("Assets from CSV import: 12 rows");
    const tech = within(openaev).getByTestId("organization-sources.chip");
    expect(tech.tagName).not.toBe("BUTTON");
    expect(tech.closest("button")).toBeNull();
  });

  it("labels each history entry in words and never shows the backend's sentence (UX r1 B7 on #1294)", async () => {
    serve([sync()], [source()]);
    const base = get.getMockImplementation();
    get.mockImplementation(async (path: string) =>
      path.includes("/history")
        ? [{ at: "2026-11-14T06:00:00Z", action: "create", by: "admin@example.com", summary: "sync created by admin", trigger: "", added: null, updated: null, removed: null, version: null, error: null }]
        : base?.(path),
    );
    render();
    const [row] = await rows();
    fireEvent.pointerDown(within(row).getByRole("button", { name: "Actions on OpenCTI" }), { button: 0, ctrlKey: false });
    fireEvent.click(await screen.findByRole("menuitem", { name: "View history" }));
    const panel = await screen.findByTestId("organization-sources.history");
    await waitFor(() => expect(within(panel).getAllByTestId("organization-sources.history-entry")).toHaveLength(1));
    expect(panel.textContent).toContain("Created");
    expect(panel.textContent).not.toContain("create ");
    expect(panel.textContent).not.toContain("sync created by admin");
  });

  it("opens the history of a sync with its runs", async () => {
    serve([sync()], [source()]);
    render();
    const [row] = await rows();
    fireEvent.pointerDown(within(row).getByRole("button", { name: "Actions on OpenCTI" }), { button: 0, ctrlKey: false });
    fireEvent.click(await screen.findByRole("menuitem", { name: "View history" }));
    const panel = await screen.findByTestId("organization-sources.history");
    await waitFor(() => expect(within(panel).getAllByTestId("organization-sources.history-entry")).toHaveLength(1));
    expect(panel.textContent).toContain("3 added, 1 updated, 0 removed");
  });

  it("shows the reason instead of a next run when a sync is paused, and a failed state on an error", async () => {
    serve(
      [sync({ paused_reason: "The token was revoked." }), sync({ id: "s-2", source: "openaev", last_result: { error: "Timeout" } })],
      [source(), source({ key: "openaev", display_name: "OpenAEV", sync_ids: ["s-2"] })],
    );
    render();
    const all = await rows();
    const text = all.map((row) => row.textContent ?? "").join(" | ");
    expect(text).toContain("Paused: The token was revoked.");
    expect(text).toContain("Failed");
  });

  it("shows a warning state, never a plain green, when a post-step of the run failed (#2781)", async () => {
    serve(
      [sync({ last_result: { added: 0, updated: 2, removed: 0, version: null, error: null, warning: "Held signals not decided again: closed transaction" } })],
      [source()],
    );
    render();
    const all = await rows();
    const text = all.map((row) => row.textContent ?? "").join(" | ");
    expect(text).toContain("Warning");
    expect(text).not.toContain("Failed");
    expect(await screen.findByTestId("organization-sources.last-warning")).toBeInTheDocument();
    // #2795: the summary counts the warning apart from the failures.
    const summary = screen.getByTestId("organization-sources.summary");
    expect(within(summary).getByRole("button", { name: "1 warning" })).toBeTruthy();
    expect(within(summary).queryByRole("button", { name: /failed/ })).toBeNull();
  });

  it("says how many assets a run kept that the source no longer returns, only when it marked some (#6723)", async () => {
    serve([sync({ last_result: { added: 0, updated: 2, removed: 0, version: null, error: null, missing: 12 } })], [source()]);
    render();
    expect((await rows()).map((row) => row.textContent ?? "").join(" | ")).toContain("12 no longer returned, 0 added, 2 updated, 0 removed");
  });

  it("writes the counts of a run compact from 1,000, exact in the tooltip, on the row and in the history (#6723)", async () => {
    const counts = { added: 1240, updated: 12500, removed: 1100, missing: 1350, version: null, error: null };
    serve([sync({ last_result: counts })], [source()]);
    const base = get.getMockImplementation();
    get.mockImplementation(async (path: string) =>
      path.includes("/history") ? [{ at: "2026-11-14T06:00:00Z", action: "run", by: null, summary: "", trigger: "schedule", ...counts }] : base?.(path),
    );
    render();
    const [row] = await rows();
    const cell = within(row).getByText(/1\.4K no longer returned, 1\.2K added, 12\.5K updated, 1\.1K removed/);
    // Shown whole on hover, whether the box cuts the line or not.
    expect(cell.dataset.fullText).toContain("1,350 no longer returned, 1,240 added, 12,500 updated, 1,100 removed");
    fireEvent.pointerDown(within(row).getByRole("button", { name: "Actions on OpenCTI" }), { button: 0, ctrlKey: false });
    fireEvent.click(await screen.findByRole("menuitem", { name: "View history" }));
    const entry = await screen.findByTestId("organization-sources.history-entry");
    expect(entry.textContent).toContain("1.2K added, 12.5K updated, 1.1K removed, 1.4K no longer returned");
    fireEvent.focus(within(entry).getByLabelText("Exact numbers"));
    expect((await screen.findAllByText("1,240 added, 12,500 updated, 1,100 removed, 1,350 no longer returned")).length).toBeGreaterThan(0);
  });

  it("shows a warning, never a plain green, when a signal recheck left signals for the next run (#4206)", async () => {
    serve([sync({ last_result: { added: 0, updated: 3, removed: 0, version: null, error: null, recheck_truncated: true, recheck_remaining: 45 } })], [source()]);
    render();
    const all = await rows();
    const text = all.map((row) => row.textContent ?? "").join(" | ");
    expect(text).toContain("Warning");
    expect(text).not.toContain("Failed");
    expect(await screen.findByTestId("organization-sources.last-warning")).toBeInTheDocument();
    expect(within(screen.getByTestId("organization-sources.summary")).getByRole("button", { name: "1 warning" })).toBeTruthy();
  });

  it("names an agent or partner row by its source, its agent on the subline (lab retest of #1294, D2)", async () => {
    serve(
      [],
      [
        source({ key: "intune", display_name: "Microsoft Intune", rows: { assets_exposure: 12 }, total: 12, written_by_agent: "CISO Office", sync_ids: [] }),
        source({ key: "ciso-notes", display_name: "ciso-notes", rows: { primary_assets: 1 }, total: 1, written_by_agent: "CISO Office", sync_ids: [] }),
      ],
    );
    render();
    const all = await rows();
    const intune = all.find((row) => row.textContent?.includes("Microsoft Intune"));
    expect(intune?.textContent).toContain("Written by agent CISO Office");
    expect(within(intune!).getByRole("button", { name: "Actions on Microsoft Intune" })).toBeTruthy();
    // A source with only its raw key for a name falls back to the agent.
    expect(all.some((row) => row.textContent?.startsWith("CISO Office"))).toBe(true);
    expect(all.map((row) => row.textContent ?? "").join(" | ")).not.toContain("ciso-notes");
  });

  it("puts Filters behind Columns so the default columns fit the 1458 px card at 1728 (lab retest of #1294, D1)", async () => {
    serve([sync()], [source()]);
    render();
    await rows();
    const headers = screen.getAllByRole("columnheader").map((cell) => cell.textContent ?? "");
    // Filters steps behind Columns; the label summary is still searched and exported.
    expect(headers.some((text) => text.startsWith("Filters"))).toBe(false);
    expect(screen.getByRole("button", { name: /Columns/ })).toBeTruthy();
    expect(screen.getAllByTestId("organization-sources.row")[0].textContent).not.toContain("dmz");
  });

  it.each(["inventory", "profile"] as const)("runs every enabled sync of the %s scope with Run all syncs, no Sync all created (#1548)", async (scope) => {
    serve(
      [
        sync({ id: "s-1" }),
        sync({ id: "s-2", source: "openaev", section: "software" }),
        sync({ id: "s-3", source: "openaev", section: "asset_groups", enabled: false }),
        sync({ id: "s-all", section: "all", source: "", filters: {} }),
      ],
      [source(), source({ key: "openaev", display_name: "OpenAEV", sync_ids: ["s-2", "s-3"] })],
    );
    post.mockImplementation(async (path: string) => sync({ id: path.split("/")[3], last_run_at: "2026-11-23T14:00:00Z" }));
    render(scope);
    await rows();
    expect(get).toHaveBeenCalledWith(`/inventory/syncs?scope=${scope}`);
    const header = screen.getByTestId("organization-sources");
    const runAll = within(header).getByRole("button", { name: /Run all syncs/ });
    // "Run all syncs" (secondary) before "Add a sync" (primary), and no button creates a Sync all.
    const add = within(header).getByRole("button", { name: /Add a sync/ });
    expect(runAll.compareDocumentPosition(add) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(screen.queryByText(/Add a Sync all schedule|Add Sync all/)).toBeNull();
    fireEvent.click(runAll);
    await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
    expect(post).toHaveBeenNthCalledWith(1, "/inventory/syncs/s-1/run", {});
    expect(post).toHaveBeenNthCalledWith(2, "/inventory/syncs/s-2/run", {});
    expect(post).not.toHaveBeenCalledWith("/inventory/syncs", expect.anything());
    // The list is read again once the syncs are queued, so their rows follow.
    await waitFor(() => expect(get.mock.calls.filter(([path]) => path === `/inventory/syncs?scope=${scope}`).length).toBeGreaterThanOrEqual(2));
  });

  it("says only the syncs Run all syncs could not queue, never a busy failure (#5131)", async () => {
    serve([sync({ id: "s-1" }), sync({ id: "s-2", source: "openaev", section: "software" })], [source(), source({ key: "openaev", display_name: "OpenAEV", sync_ids: ["s-2"] })]);
    post.mockResolvedValueOnce(sync({ id: "s-1", queued: true })).mockRejectedValueOnce(new Error("The sync is disabled"));
    render("inventory");
    await rows();
    fireEvent.click(screen.getByRole("button", { name: /Run all syncs/ }));
    expect(await screen.findByText("1 sync could not be queued")).toBeTruthy();
    expect(screen.queryByText(/OrganizationAssetsBusyError/)).toBeNull();
  });

  it("shows no Run all syncs to a reader", async () => {
    auth.isAdmin = false;
    serve([sync()], [source()]);
    render("inventory");
    await rows();
    expect(screen.queryByRole("button", { name: /Run all syncs/ })).toBeNull();
  });

  it("keeps a saved Sync all row listed and editable, its dialog titled Edit the sync (#1548)", async () => {
    serve([sync({ id: "s-all", section: "all", source: "", filters: {} }), sync()], [source()]);
    render();
    const all = await rows();
    const syncAll = all.find((row) => row.textContent?.includes("Every section sync"));
    if (!syncAll) throw new Error("Sync all row missing");
    fireEvent.pointerDown(within(syncAll).getByRole("button", { name: /Actions on/ }), { button: 0, ctrlKey: false });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Edit" }));
    expect(await screen.findByRole("heading", { name: "Edit the sync" })).toBeTruthy();
  });

  it("shows a centred first-use state with Add a sync when nothing feeds the sections", async () => {
    serve([], []);
    render();
    const empty = await screen.findByTestId("organization-sources.empty");
    expect(within(empty).getByRole("button", { name: /Add a sync/ })).toBeTruthy();
  });
});
