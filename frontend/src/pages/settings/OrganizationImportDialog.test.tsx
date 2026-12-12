// The import stepper of Settings > Organization (#11780, #11886): section, source, filters picked from the source,
// mapping with its fallbacks, then Import or Import and keep in sync (#3923: no preview step).

import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";

import { api } from "@/lib/api";
import { MemoryRouter } from "react-router-dom";
import { renderWithProviders } from "@/testing/providers";
import { OrganizationImportDialog } from "./OrganizationImportDialog";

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

const SOURCES = {
  sections: [
    {
      section: "assets",
      field: "assets_exposure",
      sources: [
        { source: "openaev", available: false, reason: "not connected, or no token for this administrator", filters: ["asset_groups", "tags", "category", "subcategory", "platform"] },
        {
          source: "opencti",
          available: true,
          reason: "",
          filters: ["labels", "markings", "created_by", "creator", "category", "subcategory", "criticality", "internet_facing", "environment", "platform", "created_after", "filter_group"],
        },
        { source: "intune", available: false, reason: "no Microsoft Intune integration is connected", reason_code: "not_connected", filters: [] },
        { source: "defender", available: false, reason: "no token for the Microsoft Defender integration: authorize it again", reason_code: "no_token", filters: [] },
      ],
    },
    { section: "primary_assets", field: "primary_assets", sources: [{ source: "opencrq", available: true, reason: "", filters: ["min_criticality", "tenant_id"] }] },
  ],
};

const OPTIONS = {
  options: {
    labels: [{ value: "l1", label: "dmz", description: "", parent: "" }],
    category: [
      { value: "HOST", label: "HOST", description: "", parent: "" },
      { value: "NETWORK_DEVICE", label: "NETWORK_DEVICE", description: "", parent: "" },
    ],
    subcategory: [
      { value: "SERVER", label: "SERVER", description: "", parent: "HOST" },
      { value: "ROUTER", label: "ROUTER", description: "", parent: "NETWORK_DEVICE" },
    ],
  },
  unavailable: {},
};

const OLD_OPENCTI = {
  options: { labels: [] },
  unavailable: Object.fromEntries(["category", "subcategory", "criticality", "internet_facing", "environment", "platform"].map((key) => [key, "no_system_taxonomy"])),
};

function open(onOpenChange: (next: boolean) => void = () => {}) {
  renderWithProviders(
    <MemoryRouter>
      <OrganizationImportDialog open onOpenChange={onOpenChange} />
    </MemoryRouter>,
  );
}

/** #5216: what POST /import/jobs answers, a job queued for the section and source. */
const job = (extra: Record<string, unknown> = {}) => ({
  id: "job-1",
  section: "assets",
  source: "opencti",
  state: "queued",
  keep_in_sync: false,
  queued_at: "2026-12-12T17:00:00Z",
  started_at: null,
  ended_at: null,
  progress: null,
  result: null,
  error: null,
  started_by_email: "me.admin@example.com",
  started: true,
  ...extra,
});

/** A choice card of the stepper (the shared OptionCard, a radio). */
async function choice(key: string) {
  let card: HTMLElement | null = null;
  await waitFor(() => {
    card = document.getElementById(`org-import-choice-${key}`);
    expect(card).toBeTruthy();
  });
  return card as unknown as HTMLButtonElement;
}

/** Section, source, filters, mapping, then the last step (#3923: no preview). */
async function toSave() {
  fireEvent.click(await choice("assets"));
  fireEvent.click(screen.getByRole("button", { name: "Next" }));
  await choice("opencti");
  fireEvent.click(screen.getByRole("button", { name: "Next" }));
  fireEvent.click(screen.getByRole("button", { name: "Next" }));
  expect(await screen.findByTestId("org-import.mapping")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Next" }));
  expect(await screen.findByTestId("org-import.save")).toBeTruthy();
}

beforeEach(() => {
  vi.clearAllMocks();
  get.mockImplementation(async (path: string) => {
    if (path === "/organization-context/import/sources") return SOURCES;
    if (path.startsWith("/organization-context/import/options")) return OPTIONS;
    if (path === "/auth/me") return { id: "u-1", email: "me.admin@example.com", full_name: "Me Admin" };
    if (path === "/organization-context/syncs") return [];
    throw new Error(`unexpected GET ${path}`);
  });
  window.localStorage.removeItem("xtm-one:org-import:shared-context-folded");
});

describe("OrganizationImportDialog (#11780)", () => {
  it("lists a platform that is not connected under the collapsed Not connected group, never as a choice, and picks the readable one (#3942)", async () => {
    open();
    fireEvent.click(await choice("assets"));
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    expect((await choice("opencti")).getAttribute("aria-checked")).toBe("true");
    // Collapsed by default: the readable sources come first.
    const toggle = screen.getByRole("button", { name: "Not connected (3)" });
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(document.getElementById("org-import-choice-openaev")).toBeNull();
    fireEvent.click(toggle);
    const openaev = await choice("openaev");
    expect(openaev.getAttribute("role")).toBeNull();
    expect(openaev.textContent).toContain("not connected, or no token for this administrator");
    expect(within(screen.getByRole("radiogroup", { name: "Source" })).queryByText("OpenAEV")).toBeNull();
  });

  it("shows a step indicator, the selection strip and a notice that folds and stays folded (#3942)", async () => {
    open();
    fireEvent.click(await choice("assets"));
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    await choice("opencti");
    const bar = screen.getByRole("list", { name: "Steps" });
    expect(within(bar).getByRole("button", { name: "Step 2 of 5: Source" }).getAttribute("aria-current")).toBe("step");
    expect(within(bar).getAllByRole("button")).toHaveLength(5);
    const strip = await screen.findByTestId("org-import.selection");
    expect(strip.textContent).toContain("OpenCTI");
    expect(strip.textContent).toContain("Fills: Assets");
    expect(strip.textContent).toContain("No sync of this section from this platform yet");
    expect(screen.getByTestId("org-shared-context.source")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Fold this notice" }));
    expect(screen.queryByTestId("org-shared-context.source")).toBeNull();
    expect(window.localStorage.getItem("xtm-one:org-import:shared-context-folded")).toBe("1");
    // The first step is revisited from the bar.
    fireEvent.click(within(bar).getAllByRole("button")[0]);
    expect(await screen.findByTestId("org-import.sections")).toBeTruthy();
  });

  it("opens every step at the top of its scroller, and never keeps a choice the search hides (#3942 UX round 1)", async () => {
    open();
    fireEvent.click(await choice("assets"));
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    await choice("opencti");
    expect(await screen.findByTestId("org-import.selection")).toBeTruthy();
    // B2: the search hides OpenCTI, so the strip goes and Next waits for a visible tile.
    const search = screen.getByRole("searchbox", { name: "Search platforms by name or category" });
    fireEvent.change(search, { target: { value: "zzz-nothing" } });
    await waitFor(() => expect(screen.queryByTestId("org-import.selection")).toBeNull());
    expect((screen.getByRole("button", { name: "Next" }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.change(search, { target: { value: "" } });
    fireEvent.click(await choice("opencti"));
    // B1: a scrolled source step, then Next: the filters step opens at the top.
    const scroller = screen.getByTestId("org-import.step").parentElement?.parentElement as HTMLElement;
    scroller.scrollTop = 45;
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    await waitFor(() => expect(scroller.scrollTop).toBe(0));
  });

  it("words the reason of an endpoint source from its code, never the backend's English sentence (#1251)", async () => {
    open();
    fireEvent.click(await choice("assets"));
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    fireEvent.click(await screen.findByRole("button", { name: "Not connected (3)" }));
    const intune = await choice("intune");
    expect(intune.textContent).toContain("No Microsoft Intune integration is connected.");
    // #3942: a direct link to connect it, the provider pre-selected.
    expect(within(intune).getByRole("link", { name: "Connect" }).getAttribute("href")).toBe("/integrations/new?provider=intune");
    const defender = await choice("defender");
    expect(defender.textContent).toContain("The Microsoft Defender for Endpoint integration has no token.");
    expect(within(defender).getByRole("link", { name: "Authorize again" })).toBeTruthy();
    expect(defender.textContent).not.toContain("authorize it again");
  });

  it("moves the section with the arrow keys, as a radio group", async () => {
    open();
    fireEvent.click(await choice("assets"));
    fireEvent.keyDown(await choice("assets"), { key: "ArrowDown" });
    expect((await choice("asset_groups")).getAttribute("aria-checked")).toBe("true");
    expect(document.activeElement?.id).toBe("org-import-choice-asset_groups");
  });

  it("offers every OpenCTI filter as a picker fed from the source, and the batch type as a fallback only", async () => {
    open();
    fireEvent.click(await choice("assets"));
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    await choice("opencti");
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    expect(await screen.findByText("Type when OpenCTI gives none")).toBeTruthy();
    for (const label of ["Labels", "Markings", "Author", "Creator", "Category", "Subcategory", "Criticality", "Exposure", "Environment", "Platform or OS", "Created on or after"]) {
      expect(screen.getByText(label)).toBeTruthy();
    }
    await waitFor(() => expect(get).toHaveBeenCalledWith("/organization-context/import/options?section=assets&source=opencti"));
    expect(screen.queryByTestId("org-import.no-taxonomy")).toBeNull();
  });

  it("reads every OpenCRQ level for Assets when the lowest criticality is empty, never a High default (#4193 UX round 1)", async () => {
    const crq = { source: "opencrq", available: true, reason: "", filters: ["min_criticality", "tenant_id"] };
    get.mockImplementation(async (path: string) => {
      if (path === "/organization-context/import/sources")
        return { sections: [{ section: "assets", field: "assets_exposure", sources: [crq] }, { section: "primary_assets", field: "primary_assets", sources: [crq] }] };
      if (path.startsWith("/organization-context/import/options")) return { options: {}, unavailable: {} };
      if (path === "/auth/me") return { id: "u-1", email: "me.admin@example.com", full_name: "Me Admin" };
      if (path === "/organization-context/syncs") return [];
      throw new Error(`unexpected GET ${path}`);
    });
    open();
    fireEvent.click(await choice("assets"));
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    await choice("opencrq");
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    await waitFor(() => expect(document.body.textContent).toContain("Lowest criticality"));
    // The closed picker shows the empty value as "Every level", never a High default.
    const field = screen.getByRole("combobox", { name: "Lowest criticality" }) as HTMLInputElement;
    await waitFor(() => expect(field.value).toBe("Every level"));
    expect(field.value).not.toBe("High");
    expect(screen.getByText("This level and every level above it. Empty: every level, unknown included.")).toBeTruthy();
    expect(document.body.textContent).not.toContain("Default: High");
  });

  it("hides the taxonomy filters of an OpenCTI before #19943 and says why", async () => {
    get.mockImplementation(async (path: string) => {
      if (path === "/organization-context/import/sources") return SOURCES;
      if (path.startsWith("/organization-context/import/options")) return OLD_OPENCTI;
      throw new Error(`unexpected GET ${path}`);
    });
    open();
    fireEvent.click(await choice("assets"));
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    await choice("opencti");
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    expect(await screen.findByTestId("org-import.no-taxonomy")).toBeTruthy();
    expect(screen.queryByText("Subcategory")).toBeNull();
    expect(screen.getByText("Labels")).toBeTruthy();
  });

  it("maps each profile field with its OpenCTI attribute and its fallback, reading nothing from the source", async () => {
    open();
    fireEvent.click(await choice("assets"));
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    await choice("opencti");
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    const mapping = await screen.findByTestId("org-import.mapping");
    expect(mapping.textContent).toContain("x_opencti_system_category + x_opencti_system_subcategory");
    expect(mapping.textContent).toContain("x_opencti_criticality");
    expect(screen.getByTestId("org-import.not-provided").textContent).toContain("Group");
    // #3923: no preview, so nothing is posted when the mapping opens.
    expect(post).not.toHaveBeenCalled();
  });

  it("ends on the import step with no Preview step (#3923)", async () => {
    open();
    await toSave();
    expect(screen.getByTestId("org-import.step").textContent).toBe("Step 5 of 5: Import");
    expect(screen.queryByRole("button", { name: "Preview" })).toBeNull();
    expect(screen.getByTestId("org-import.save").textContent).toContain("Import reads OpenCTI whole, page by page, whatever its size.");
    expect(post).not.toHaveBeenCalled();
  });

  it("opens the import step with Keep in sync on and its default schedule, Remove the rows off", async () => {
    open();
    await toSave();
    expect(screen.getByRole("switch", { name: "Keep in sync" }).getAttribute("aria-checked")).toBe("true");
    expect(screen.getByTestId("org-import-sync.schedule")).toBeTruthy();
    expect((document.getElementById("org-import-remove-gone") as HTMLElement).getAttribute("aria-checked")).toBe("false");
    expect(screen.getByRole("button", { name: "Import and keep in sync" })).toBeTruthy();
  });

  it("starts the import in the background and closes at once, the removal policy picked, once Keep in sync is switched off (#5216)", async () => {
    post.mockResolvedValue(job());
    const onOpenChange = vi.fn();
    open(onOpenChange);
    await toSave();
    fireEvent.click(screen.getByRole("switch", { name: "Keep in sync" }));
    fireEvent.click(document.getElementById("org-import-remove-gone") as HTMLElement);
    fireEvent.click(screen.getByRole("button", { name: "Import" }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/organization-context/import/jobs", {
        section: "assets",
        source: "opencti",
        filters: {},
        batch_type: "generic_asset",
        remove_gone: true,
        keep_in_sync: false,
      }),
    );
    expect(post).toHaveBeenCalledTimes(1);
    // The dialog closes as soon as the job is started: the run goes on on the server.
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(post).not.toHaveBeenCalledWith("/organization-context/import/apply", expect.anything());
  });

  it("closes on a run of the same source already in progress, never a second import (#5216)", async () => {
    post.mockResolvedValue(job({ state: "running", started: false }));
    const onOpenChange = vi.fn();
    open(onOpenChange);
    await toSave();
    fireEvent.click(screen.getByRole("switch", { name: "Keep in sync" }));
    fireEvent.click(screen.getByRole("button", { name: "Import" }));
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(post).toHaveBeenCalledTimes(1);
  });

  it("says on the import step that the run goes on in the background (#5216)", async () => {
    open();
    await toSave();
    expect(screen.getByTestId("org-import.save").textContent).toContain("It runs in the background: this dialog closes at once");
  });

  it("imports and keeps in sync: the same source, filters and removal policy saved with the schedule picked (#11913)", async () => {
    post.mockImplementation(async (path: string) => {
      if (path === "/organization-context/import/jobs") return job({ keep_in_sync: true });
      if (path === "/organization-context/syncs") return { id: "s-1" };
      throw new Error(`unexpected POST ${path}`);
    });
    open();
    await toSave();
    // Keep in sync is on by default: Import creates the import and the sync in one click.
    expect(screen.getByTestId("org-import-sync.schedule")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Import and keep in sync" }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith(
        "/organization-context/syncs",
        expect.objectContaining({ section: "assets", source: "opencti", filters: {}, batch_type: "generic_asset", remove_gone: false, frequency: "daily", hour: 6, minute: 0, enabled: true }),
      ),
    );
    expect(post).toHaveBeenCalledWith("/organization-context/import/jobs", expect.objectContaining({ section: "assets", source: "opencti", keep_in_sync: true }));
  });

  it("never starts the import twice when only the sync failed", async () => {
    let syncCalls = 0;
    let applyCalls = 0;
    post.mockImplementation(async (path: string) => {
      if (path === "/organization-context/import/jobs") {
        applyCalls += 1;
        return job({ keep_in_sync: true });
      }
      if (path === "/organization-context/syncs") {
        syncCalls += 1;
        if (syncCalls === 1) throw new Error("500");
        return { id: "s-1" };
      }
      throw new Error(`unexpected POST ${path}`);
    });
    open();
    await toSave();
    fireEvent.click(screen.getByRole("button", { name: "Import and keep in sync" }));
    expect(await screen.findByTestId("org-import.sync-error")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Import and keep in sync" }));
    await waitFor(() => expect(syncCalls).toBe(2));
    expect(applyCalls).toBe(1);
  });

  it("warns on the source step that the context is shared and read with the importer's permissions (#11994)", async () => {
    open();
    fireEvent.click(await choice("assets"));
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    await choice("opencti");
    const notice = screen.getByTestId("org-shared-context.source");
    expect(notice.textContent).toContain("Shared organization context");
    expect(notice.textContent).toContain("with the permissions of the person who sets up this import or sync");
    expect(notice.textContent).toContain("organization segregation and markings, are not carried over");
    expect(notice.textContent).toContain("visible to every user and every agent of this XTM One platform");
    expect(notice.textContent).toContain("This applies to the organization context only.");
  });

  it("names who the import reads as next to Import, and who the sync runs as once Keep in sync is on (#11994)", async () => {
    open();
    await toSave();
    // Keep in sync starts on: switched off, the one-time import names who it reads as.
    fireEvent.click(screen.getByRole("switch", { name: "Keep in sync" }));
    await waitFor(() => expect(screen.getByTestId("org-shared-context.actor").textContent).toBe("Reads as me.admin@example.com"));
    fireEvent.click(screen.getByRole("switch", { name: "Keep in sync" }));
    // #2650: a sync of a module asks who it acts as there instead of naming the importer.
    expect(screen.queryByTestId("org-shared-context.actor")).toBeNull();
    expect(screen.getAllByText("Act in OpenCTI as").length).toBeGreaterThan(0);
  });

  it("says a refused start with the backend's reason and stays open, never '<platform> could not be read' (#1556, #3923, #5216)", async () => {
    const reason = "CrowdStrike Falcon refused the group read (HTTP 401): it needs an API client with the Host groups: Read and Hosts: Read scopes.";
    post.mockRejectedValue(Object.assign(new Error("Request failed"), { status: 422, detail: reason }));
    open();
    await toSave();
    fireEvent.click(screen.getByRole("switch", { name: "Keep in sync" }));
    fireEvent.click(screen.getByRole("button", { name: "Import" }));
    const block = await screen.findByTestId("org-import.apply-error");
    expect(block.textContent).toContain("The import was not started.");
    expect(block.textContent).toContain(`Reason: ${reason}`);
    expect(block.textContent).not.toContain("could not be read");
  });
});
