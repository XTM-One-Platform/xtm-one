// The "Push to a platform" direction of the sync stepper (#1982 S4): direction, section, target platform, filters on
// the XTM One rows, then the schedule and a sync saved with direction outbound (#3923: no preview step).

import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";

import { api } from "@/lib/api";
import { MemoryRouter } from "react-router-dom";
import { renderWithProviders } from "@/testing/providers";
import { InventoryImportDialog } from "./InventoryImportDialog";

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
        { source: "openaev", available: true, reason: "", filters: ["tags", "category"] },
        { source: "opencti", available: true, reason: "", filters: ["labels", "category"] },
        // #4230: OpenCRQ supporting assets, readable (#4193) and pushable.
        { source: "opencrq", available: true, reason: "", filters: ["tenant_id", "min_criticality"] },
        { source: "intune", available: true, reason: "", filters: [] },
      ],
    },
    { section: "primary_assets", field: "primary_assets", sources: [{ source: "opencrq", available: true, reason: "", filters: [] }] },
  ],
};

const DIRECTIONS = [
  { section: "assets", source: "openaev", directions: ["inbound", "outbound"], reason: "" },
  { section: "assets", source: "opencti", directions: ["inbound", "outbound"], reason: "" },
  { section: "assets", source: "opencrq", directions: ["inbound", "outbound"], reason: "" },
  // #5263: OpenCRQ is the bidirectional primary-asset source.
  { section: "primary_assets", source: "opencrq", directions: ["inbound", "outbound"], reason: "" },
];

const OPENCRQ_TARGETS = {
  options: {
    tenant_id: [{ value: "t-1", label: "Main tenant" }],
    organization_id: [
      { value: "o-1", label: "Holding" },
      { value: "o-2", label: "Retail" },
    ],
    business_value_category_id: [{ value: "c-1", label: "Revenue" }],
  },
  unavailable: {},
};

async function choice(key: string) {
  let card: HTMLElement | null = null;
  await waitFor(() => {
    card = document.getElementById(`org-import-choice-${key}`);
    expect(card).toBeTruthy();
  });
  return card as unknown as HTMLButtonElement;
}

beforeEach(() => {
  vi.clearAllMocks();
  get.mockImplementation(async (path: string) => {
    if (path === "/inventory/import/sources") return SOURCES;
    if (path === "/inventory/syncs/directions") return DIRECTIONS;
    if (path === "/inventory/import/options?section=primary_assets&source=opencrq") return OPENCRQ_TARGETS;
    if (path === "/auth/me") return { id: "u-1", email: "me.admin@example.com", full_name: "Me Admin" };
    throw new Error(`unexpected GET ${path}`);
  });
  post.mockImplementation(async (path: string) => {
    if (path === "/inventory/syncs") return { id: "s-1" };
    throw new Error(`unexpected POST ${path}`);
  });
});

describe("InventoryImportDialog, Push to a platform (#1982 S4)", () => {
  it("offers only the sections and platforms an outbound sync takes", async () => {
    renderWithProviders(
      <MemoryRouter>
        <InventoryImportDialog open onOpenChange={() => {}} />
      </MemoryRouter>,
    );
    fireEvent.click(await choice("outbound"));
    expect(screen.getByRole("heading", { name: "Push to a platform" })).toBeTruthy();
    await choice("assets");
    await choice("primary_assets");
    fireEvent.click(await choice("assets"));
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    await choice("opencti");
    expect(document.getElementById("org-import-choice-intune")).toBeNull();
    expect(screen.getByTestId("org-import.step").textContent).toBe("Step 2 of 4: Target platform");
  });

  it("filters on the profile's own values, then saves an outbound sync with no preview", async () => {
    renderWithProviders(
      <MemoryRouter>
        <InventoryImportDialog open onOpenChange={() => {}} />
      </MemoryRouter>,
    );
    fireEvent.click(await choice("outbound"));
    fireEvent.click(await choice("assets"));
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    fireEvent.click(await choice("opencti"));
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    // No platform read for the filter values: the import options endpoint is never called.
    expect(get.mock.calls.some(([path]) => String(path).startsWith("/inventory/import/options"))).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    // The last step is the schedule: no Preview step, and nothing is read from OpenCTI before Save.
    expect(screen.getByTestId("org-import.step").textContent).toBe("Step 4 of 4: Schedule");
    expect(screen.queryByText("Preview")).toBeNull();
    expect(post).not.toHaveBeenCalled();
    fireEvent.click(await screen.findByRole("button", { name: "Save the sync" }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/inventory/syncs", expect.objectContaining({ section: "assets", source: "opencti", direction: "outbound", remove_gone: false })),
    );
  });

  it("lists OpenCRQ as a target of an Assets push and saves an outbound sync to it (#4230)", async () => {
    renderWithProviders(
      <MemoryRouter>
        <InventoryImportDialog open onOpenChange={() => {}} />
      </MemoryRouter>,
    );
    fireEvent.click(await choice("outbound"));
    fireEvent.click(await choice("assets"));
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    await choice("openaev");
    await choice("opencti");
    fireEvent.click(await choice("opencrq"));
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    fireEvent.click(await screen.findByRole("button", { name: "Save the sync" }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/inventory/syncs", expect.objectContaining({ section: "assets", source: "opencrq", direction: "outbound", remove_gone: false })),
    );
  });

  it("pushes primary assets to OpenCRQ into the organization picked from the tenant's own list (#5263)", async () => {
    renderWithProviders(
      <MemoryRouter>
        <InventoryImportDialog open onOpenChange={() => {}} />
      </MemoryRouter>,
    );
    fireEvent.click(await choice("outbound"));
    fireEvent.click(await choice("primary_assets"));
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    fireEvent.click(await choice("opencrq"));
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    // The organization and category lists are OpenCRQ's own, read live for the push.
    await waitFor(() => expect(get).toHaveBeenCalledWith("/inventory/import/options?section=primary_assets&source=opencrq"));
    expect(await screen.findByText("OpenCRQ organization")).toBeTruthy();
    expect(screen.getByText("Business value category")).toBeTruthy();
    fireEvent.click(document.getElementById("org-import-filter-organization_id") as HTMLElement);
    fireEvent.click(await screen.findByRole("option", { name: "Retail" }));
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    fireEvent.click(await screen.findByRole("button", { name: "Save the sync" }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith(
        "/inventory/syncs",
        expect.objectContaining({ section: "primary_assets", source: "opencrq", direction: "outbound", filters: expect.objectContaining({ organization_id: "o-2" }) }),
      ),
    );
  });

  it("says a refused save with the backend's reason, never that the platform could not be read", async () => {
    post.mockImplementation(async () => {
      throw Object.assign(new Error("Request failed"), { status: 422, detail: "OpenCTI: the connection lacks the Knowledge update capability." });
    });
    renderWithProviders(
      <MemoryRouter>
        <InventoryImportDialog open onOpenChange={() => {}} />
      </MemoryRouter>,
    );
    fireEvent.click(await choice("outbound"));
    fireEvent.click(await choice("assets"));
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    fireEvent.click(await choice("opencti"));
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    fireEvent.click(await screen.findByRole("button", { name: "Save the sync" }));
    const block = await screen.findByTestId("org-import.sync-error");
    expect(block.textContent).toContain("The sync was not saved.");
    expect(block.textContent).toContain("lacks the Knowledge update capability");
    expect(block.textContent).not.toContain("could not be read");
  });

  it("keeps the import alone when no section of the surface can be pushed", async () => {
    get.mockImplementation(async (path: string) => {
      if (path === "/inventory/import/sources") return SOURCES;
      if (path === "/inventory/syncs/directions") return DIRECTIONS.filter((entry) => entry.section !== "primary_assets");
      if (path === "/auth/me") return { id: "u-1", email: "me.admin@example.com", full_name: "Me Admin" };
      throw new Error(`unexpected GET ${path}`);
    });
    renderWithProviders(
      <MemoryRouter>
        <InventoryImportDialog open onOpenChange={() => {}} sections={["primary_assets"]} />
      </MemoryRouter>,
    );
    await choice("primary_assets");
    expect(screen.queryByTestId("org-import.directions")).toBeNull();
  });
});
