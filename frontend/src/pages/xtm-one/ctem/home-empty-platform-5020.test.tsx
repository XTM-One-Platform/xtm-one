// #5020: the home cards render on an empty platform with no organization
// context (optional, a normal permanent state). Every read answers what the
// backend answers then: empty counts, no case, no path. No card shows its
// "could not be read" line; each draws its empty state.

import { describe, expect, it, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { api } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";
import { ExposureFunnelCard } from "./ExposureFunnelCard";
import { NumberTilesCard } from "./NumberTilesCard";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
}));

/** The payloads the backend answers on a deployment with no primary organization. */
function emptyPlatform(path: string): unknown {
  if (path.startsWith("/ctem-signals/counts")) {
    const groupBy = new URLSearchParams(path.split("?")[1] ?? "").getAll("group_by");
    return { total: 0, group_by: groupBy, rows: [] };
  }
  if (path.startsWith("/ctem-signals/paths")) return { paths: [] };
  if (path.startsWith("/ctem-cases/overview")) return null;
  if (path.startsWith("/ctem-cases")) return { cases: [], counts: {}, total: 0, details_unavailable: [], details_unavailable_reasons: {} };
  return {};
}

describe("home cards on an empty platform with no organization context (#5020)", () => {
  it("draws the exposure funnel's empty state, never its read error", async () => {
    vi.mocked(api.get).mockImplementation(async (path: string) => emptyPlatform(path) as never);
    renderWithProviders(
      <MemoryRouter>
        <ExposureFunnelCard />
      </MemoryRouter>,
    );
    await waitFor(() => expect(screen.getByTestId("ctem-exposure-funnel-empty")).toBeTruthy());
    expect(screen.queryByText("Signals could not be read.")).toBeNull();
    // #5185: the funnel itself is drawn, every stage at zero, the empty band outlined,
    // and the hint is a note in the header beside the breakdown toggle.
    for (const stage of ["signals", "in_scope", "validated", "in_case"]) {
      expect(screen.getByTestId(`ctem-exposure-funnel-total-${stage}`).textContent).toBe("0");
    }
    expect(screen.getByTestId("ctem-exposure-funnel-empty-band")).toBeTruthy();
    expect(screen.getByTestId("ctem-exposure-funnel-branch")).toBeTruthy();
    expect(screen.getByRole("link", { name: "Connect a signal source" }).getAttribute("href")).toBe("/ctem/signals/configuration/sources");
    // UX round 1 B3: the two phrases read apart, joined by a middle dot.
    expect(screen.getByTestId("ctem-exposure-funnel-empty").textContent).toBe("No signal yet·Connect a signal source");
  });

  it("draws the four number tiles at zero", async () => {
    vi.mocked(api.get).mockImplementation(async (path: string) => emptyPlatform(path) as never);
    renderWithProviders(
      <MemoryRouter>
        <NumberTilesCard />
      </MemoryRouter>,
    );
    await waitFor(() => expect(vi.mocked(api.get).mock.calls.some(([p]) => String(p).startsWith("/ctem-signals/counts"))).toBe(true));
    expect(screen.getByTestId("ctem-number-tiles")).toBeTruthy();
    expect(screen.getByText("Waiting for your decision")).toBeTruthy();
    expect(screen.queryByText(/could not be read/)).toBeNull();
  });
});
