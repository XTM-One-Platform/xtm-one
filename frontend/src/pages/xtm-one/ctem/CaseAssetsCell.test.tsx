// SPDX-License-Identifier: Apache-2.0

import { fireEvent, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { CtemCaseSummary } from "@/hooks/api/useCtemCasesApi";
import { renderWithProviders } from "@/testing/providers";
import { CaseAssetsCell } from "./CaseAssetsCell";

const CASE = { state: "remediating", remediation_kind: "restore_coverage", asset_count: 29, asset_count_source: "issues", open_asset_count: 2 } as CtemCaseSummary;
const draw = (over: Partial<CtemCaseSummary> = {}) =>
  renderWithProviders(<CaseAssetsCell kase={{ ...CASE, ...over }} />);

describe("CaseAssetsCell (#7240)", () => {
  it("shows the open devices of an open case, and says what the numbers count", async () => {
    draw();
    const cell = screen.getByTestId("ctem-case-open-assets");
    expect(cell.textContent).toBe("2 of 29");
    fireEvent.focus(cell);
    expect((await screen.findAllByText(/2 devices still open on this case, of 29/)).length).toBeGreaterThan(0);
  });

  it("rounds the cell of a large case and gives the exact numbers in its tooltip", async () => {
    draw({ open_asset_count: 1240, asset_count: 3240 });
    const cell = screen.getByTestId("ctem-case-open-assets");
    expect(cell.textContent).toBe("1.2K of 3.2K");
    fireEvent.focus(cell);
    expect((await screen.findAllByText("1,240 devices still open on this case, of 3,240")).length).toBeGreaterThan(0);
  });

  it.each([
    ["every device is open", { open_asset_count: 29 }],
    ["the case is closed", { state: "resolved" as const, open_asset_count: 0 }],
    ["a version closes the case", { remediation_kind: "patch" }],
  ])("shows one number when %s", (_name, over) => {
    const { container } = draw(over);
    expect(container.textContent).toBe("29");
    expect(screen.queryByTestId("ctem-case-open-assets")).toBeNull();
  });
});
