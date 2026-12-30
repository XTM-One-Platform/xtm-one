/**
 * The About tab of a fleet whose automations wait for modules nobody connected (#7339): it counts what can
 * start, as the badge and the setup dialog do, and says the rest starts later - `yarn test:unit`.
 */
import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";

import type { FleetDocumentation, FleetHealth } from "@/hooks/api/useFleetApi";
import { renderWithProviders } from "@/testing/providers";

import { FleetAboutShowcase } from "./FleetAboutShowcase";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(async () => ({})), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn(), download: vi.fn() },
}));

const doc: FleetDocumentation = {
  section_keys: ["purpose"],
  sections: { purpose: "Runs the loop" },
  version: 1,
  updated_at: "2026-12-30T08:00:00Z",
  updated_by: "seed",
  editable: false,
  local: false,
  out_of_date: false,
  structured: { purpose_line: "Runs the loop" },
};

function show(automations: NonNullable<FleetHealth["automations"]>) {
  const health = { fleet_id: "f1", status: "idle", members: [], automations } as unknown as FleetHealth;
  renderWithProviders(<FleetAboutShowcase fleetId="f1" doc={doc} health={health} onManageAutomations={() => {}} />);
}

describe("the About tab with modules not connected (#7339)", () => {
  it("offers only what can start before setup, and names what waits", () => {
    show({ total: 36, enabled: 0, paused: 0, waiting: 22 });
    const row = screen.getByTestId("about-setup-automations");
    expect(row.textContent).toContain("14 to switch on");
    expect(row.textContent).toContain("22 start when their modules are connected");
  });

  it("reads 14 of 14 once everything that can start is on", () => {
    show({ total: 36, enabled: 14, paused: 0, waiting: 22 });
    const kpis = screen.getByTestId("about-kpis");
    expect(kpis.textContent).toContain("14 of 14");
    expect(kpis.textContent).toContain("22 start when their modules are connected");
    expect(kpis.textContent).not.toContain("Switched-off automations start no run");
  });

  it("says nothing of modules when none is missing", () => {
    show({ total: 36, enabled: 14, paused: 0 });
    const kpis = screen.getByTestId("about-kpis");
    expect(kpis.textContent).toContain("14 of 36");
    expect(kpis.textContent).toContain("Switched-off automations start no run");
  });
});
