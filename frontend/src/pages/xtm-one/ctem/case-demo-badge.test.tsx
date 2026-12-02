// SPDX-License-Identifier: Apache-2.0

// The "Demo" mark of a demo copy (#3475, UX round 1 B1 on #3477): a demo row and a demo
// board card say what they are, a live case shows no mark.
import { describe, expect, it } from "vitest";
import { screen } from "@testing-library/react";
import { renderWithProviders } from "@/testing/providers";
import { CaseDemoBadge, CaseFixTitle } from "./CasesDemoSwitch";

const LONG_TITLE = "Upgrade Apache Tomcat to 10.1.25 on every application server of the payment platform now";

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

// UX round 2 B3 on #3477: the Fix column cap holds the title and the mark together (one capped
// wrapper, the title shrinking inside it), so a demo copy with a long title keeps the cell width of a
// live row and the table never scrolls at 1728.
describe("CaseFixTitle", () => {
  it("holds the title and the Demo mark in one capped wrapper on a demo copy", () => {
    renderWithProviders(<CaseFixTitle title={LONG_TITLE} demo />);
    const wrapper = screen.getByTestId("ctem-case-fix-title");
    expect(wrapper).toContainElement(screen.getByText(LONG_TITLE));
    expect(wrapper).toContainElement(screen.getByTestId("ctem-case-demo-badge"));
  });

  it("draws the title alone on a live case, with no mark", () => {
    renderWithProviders(<CaseFixTitle title={LONG_TITLE} />);
    expect(screen.getByText(LONG_TITLE)).toBeInTheDocument();
    expect(screen.queryByTestId("ctem-case-fix-title")).toBeNull();
    expect(screen.queryByTestId("ctem-case-demo-badge")).toBeNull();
  });
});
