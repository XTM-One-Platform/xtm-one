// The Accepted risks card (#6744): the ledger's entries in force, whatever they come from.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { api } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";
import { AcceptedRisksCard } from "./AcceptedRisksCard";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn(), postForm: vi.fn() },
}));

const get = vi.mocked(api.get);
const COMMON = { cves: [], reason: "", status: "active" };
const ON_A_CASE = {
  ...COMMON,
  id: "1",
  title: "CVE-2026-1001 on 2 devices",
  covers: { kind: "devices", count: 2, names: ["srv-a", "lap-b"] },
  owner: { id: "u", name: "Security" },
  expires_at: "2027-03-12T23:59:59+00:00",
  origin: "case",
  case: { id: "c-1", title: "Patch the flaw", state: "accepted_risk" },
};
const DIRECT = {
  ...COMMON,
  id: "2",
  title: "Example Server",
  covers: { kind: "everywhere", count: 0, names: [] },
  owner: null,
  expires_at: null,
  origin: "direct",
  case: null,
};

function card() {
  return renderWithProviders(
    <MemoryRouter>
      <AcceptedRisksCard />
    </MemoryRouter>,
  );
}

describe("AcceptedRisksCard", () => {
  beforeEach(() => {
    get.mockReset();
  });

  it("lists each risk with where it applies, its end date and its case, and counts the hidden ones", async () => {
    get.mockResolvedValue({ items: [ON_A_CASE, DIRECT], total: 2, hidden: 1 });
    card();
    const [first, second] = await screen.findAllByTestId("ctem-accepted-risk-row");
    expect(first.textContent).toContain("2 devices");
    expect(first.textContent).toContain("Mar 12, 2027");
    expect(within(first).getByRole("link", { name: "CVE-2026-1001 on 2 devices" }).getAttribute("href")).toBe("/ctem/cases/c-1");
    expect(first.textContent).toContain("Patch the flaw");
    expect(within(second).queryByRole("link")).toBeNull();
    expect(second.textContent).toContain("Everywhere");
    expect(second.textContent).toContain("No end date");
    // The hidden ones are counted beside the total, in the toolbar, never under the table (UX round 1 B5).
    const hidden = within(screen.getByTestId("data-table-toolbar")).getByTestId("ctem-accepted-risks-hidden");
    expect(hidden.textContent).toBe("1 hidden risk");
    fireEvent.focus(hidden);
    expect((await screen.findByRole("tooltip")).textContent).toContain("1 risk was accepted on a case you cannot see.");
  });

  it("writes a large count compact, and names the first places and how many others on keyboard focus", async () => {
    const names = ["Workstations", "Servers", "Laptops", "Kiosks", "Labs"];
    get.mockResolvedValue({
      items: [
        { ...DIRECT, covers: { kind: "place", count: 1200, names } },
        { ...DIRECT, id: "3", expires_at: "2027-01-01T23:59:59+00:00", covers: { kind: "devices", count: 1200, names } },
      ],
      total: 2,
      hidden: 0,
    });
    card();
    const [places, devices] = await screen.findAllByTestId("ctem-accepted-risk-covers");
    expect(places.textContent).toBe("Workstations+1.2K");
    expect(devices.textContent).toBe("1.2K devices");
    expect(places.tabIndex).toBe(0);
    fireEvent.focus(places);
    const tip = (await screen.findByRole("tooltip")).textContent;
    expect(tip).toContain("1,200 groups or assets");
    expect(tip).toContain("Labs");
    expect(tip).toContain("and 1,195 more");
  });

  it("says there is none, or none the reader can see", async () => {
    get.mockResolvedValue({ items: [], total: 0, hidden: 0 });
    const { unmount } = card();
    expect(await screen.findByText("No accepted risk")).toBeTruthy();
    unmount();
    get.mockResolvedValue({ items: [], total: 0, hidden: 3 });
    card();
    expect(await screen.findByText("No accepted risk you can see")).toBeTruthy();
    expect(screen.getByTestId("ctem-accepted-risks-hidden").textContent).toBe("3 hidden risks");
  });

  it("offers to read the list again when it could not be read", async () => {
    let refused = true;
    // The ledger alone: the table reads its saved views on its own.
    get.mockImplementation(async (path: string) => {
      if (refused && path.startsWith("/ctem-accepted-risks")) throw new Error("refused");
      return { items: [], total: 0, hidden: 0 };
    });
    card();
    const alert = await screen.findByRole("alert", {}, { timeout: 5000 });
    expect(alert.textContent).toContain("Failed to load this section");
    refused = false;
    fireEvent.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("No accepted risk")).toBeTruthy();
  });
});
