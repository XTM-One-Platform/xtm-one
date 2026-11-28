// "Named in evidence, not in inventory" on a case (#2890): the hosts a signal's
// evidence named that the inventory lacks, apart from Affected assets; no card without any.

import { describe, expect, it } from "vitest";
import { screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";
import { CaseAssetsNotInInventory, notInInventoryRows } from "./CaseAssetsNotInInventory";

function draw(names: string[] | undefined) {
  return renderWithProviders(
    <MemoryRouter>
      <CaseAssetsNotInInventory names={names} />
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
      { name: "ghost-1", signals: 2 },
      { name: "ghost-2", signals: 0 },
    ]);
  });

  it("renders nothing when the case has none", () => {
    draw([]);
    expect(screen.queryByTestId("ctem-case-assets-not-in-inventory")).toBeNull();
    draw(undefined);
    expect(screen.queryByTestId("ctem-case-assets-not-in-inventory")).toBeNull();
  });
});
