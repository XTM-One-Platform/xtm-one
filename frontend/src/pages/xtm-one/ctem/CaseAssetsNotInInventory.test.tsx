// "Named in evidence, not in inventory" on a case (#2890): the hosts a signal's
// evidence named that the inventory lacks, apart from Affected assets; no card without any.

import { describe, expect, it } from "vitest";
import { screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";
import { CaseAssetsNotInInventory, isRawDeviceId, notInInventoryRows } from "./CaseAssetsNotInInventory";

function draw(names: string[] | undefined, more?: number) {
  return renderWithProviders(
    <MemoryRouter>
      <CaseAssetsNotInInventory names={names} more={more} />
    </MemoryRouter>,
  );
}

describe("CaseAssetsNotInInventory", () => {
  it("lists each host the evidence named under its own title", () => {
    draw(["ghost-1", "ghost-2"]);
    expect(screen.getByText("Named in evidence, not in inventory")).toBeInTheDocument();
    expect(screen.getAllByTestId("ctem-case-asset-not-in-inventory-row")).toHaveLength(2);
    expect(screen.getByText("ghost-1")).toBeInTheDocument();
  });

  it("counts the signals that named each host, folded by case", () => {
    const issues = [{ assets_not_in_inventory: ["ghost-1", "GHOST-1"] }, { assets_not_in_inventory: ["ghost-1"] }, {}];
    expect(notInInventoryRows(["ghost-1", "ghost-2"], issues)).toEqual([
      { name: "ghost-1", signals: 2, sources: [] },
      { name: "ghost-2", signals: 0, sources: [] },
    ]);
  });

  it("names the sources of the signals that named each host, each once (#5614)", () => {
    const issues = [
      { assets_not_in_inventory: ["ghost-1"], source_provider: "defender" },
      { assets_not_in_inventory: ["GHOST-1"], source_provider: "defender" },
      { assets_not_in_inventory: ["ghost-1"], source_provider: "manual" },
      { restricted: true as const },
    ];
    expect(notInInventoryRows(["ghost-1"], issues)[0].sources).toEqual(["defender", "manual"]);
  });

  it("tells a raw device id from a host name (#5614)", () => {
    expect(isRawDeviceId("3f2504e0-4f89-11d3-9a0c-0305e82c3301")).toBe(true);
    expect(isRawDeviceId("a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4")).toBe(true);
    expect(isRawDeviceId("laptop-42.corp.example")).toBe(false);
    expect(isRawDeviceId("10.0.0.12")).toBe(false);
    expect(isRawDeviceId("deadbeef")).toBe(false);
  });

  it("shows a raw device id as a device with no name, the id in the product tooltip, with the blind-spot line (#5614)", () => {
    const guid = "3f2504e0-4f89-11d3-9a0c-0305e82c3301";
    renderWithProviders(
      <MemoryRouter>
        <CaseAssetsNotInInventory names={[guid]} issues={[{ assets_not_in_inventory: [guid], source_provider: "manual" }]} />
      </MemoryRouter>,
    );
    const cell = screen.getByText("Device with no name");
    // The id is in the design-system tooltip, reachable on focus, never a native title (UX r1 B3 on #5635).
    expect(cell).not.toHaveAttribute("title");
    expect(cell).toHaveAttribute("data-cut-text");
    expect(screen.queryByText(guid)).toBeNull();
    expect(screen.getByText(/they are blind spots until an inventory source reports them/)).toBeInTheDocument();
  });

  it("draws each source by its mark and name in a last Sources column (UX r1 B1, B2 on #5635)", () => {
    renderWithProviders(
      <MemoryRouter>
        <CaseAssetsNotInInventory
          names={["ghost-1"]}
          issues={[
            { assets_not_in_inventory: ["ghost-1"], source_provider: "opencti" },
            { assets_not_in_inventory: ["ghost-1"], source_provider: "openaev" },
          ]}
        />
      </MemoryRouter>,
    );
    const headers = screen.getAllByRole("columnheader").map((h) => h.textContent ?? "");
    expect(headers.findIndex((h) => /Sources/.test(h))).toBe(headers.length - 1);
    expect(headers.findIndex((h) => /Signals/.test(h))).toBeLessThan(headers.length - 1);
    expect(screen.getAllByTestId("ctem-case-asset-not-in-inventory-source")).toHaveLength(2);
  });

  it("past the cap, lists the first page of 50 hosts and says how many more are not listed", () => {
    const names = Array.from({ length: 50 }, (_, i) => `ghost-${String(i).padStart(2, "0")}`);
    draw(names, 10);
    expect(screen.getAllByTestId("ctem-case-asset-not-in-inventory-row")).toHaveLength(10);
    expect(screen.getByRole("img", { name: "Assets not listed" })).toBeInTheDocument();
  });

  it("shows no more-assets tip when every host is listed", () => {
    draw(["ghost-1"]);
    expect(screen.queryByRole("img", { name: "Assets not listed" })).toBeNull();
  });

  it("renders nothing when the case has none", () => {
    draw([]);
    expect(screen.queryByTestId("ctem-case-assets-not-in-inventory")).toBeNull();
    draw(undefined);
    expect(screen.queryByTestId("ctem-case-assets-not-in-inventory")).toBeNull();
  });
});
