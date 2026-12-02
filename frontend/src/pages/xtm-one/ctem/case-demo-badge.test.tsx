// SPDX-License-Identifier: Apache-2.0

// The "Demo" mark of a demo copy (#3475, UX round 1 B1 on #3477): a demo row and a demo
// board card say what they are, a live case shows no mark.
import { describe, expect, it } from "vitest";
import { screen } from "@testing-library/react";
import { renderWithProviders } from "@/testing/providers";
import { CaseDemoBadge } from "./CasesDemoSwitch";

describe("CaseDemoBadge", () => {
  it("marks a demo copy", () => {
    renderWithProviders(<CaseDemoBadge demo />);
    expect(screen.getByTestId("ctem-case-demo-badge")).toHaveTextContent("Demo");
  });

  it("marks no live case", () => {
    renderWithProviders(<CaseDemoBadge demo={false} />);
    expect(screen.queryByTestId("ctem-case-demo-badge")).toBeNull();
    renderWithProviders(<CaseDemoBadge />);
    expect(screen.queryByTestId("ctem-case-demo-badge")).toBeNull();
  });
});
