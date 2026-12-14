// SPDX-License-Identifier: Apache-2.0

import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { RowTargetContext } from "@/components/ui/row-target-context";
import { renderWithProviders } from "@/testing/providers";
import { UnknownAssignee } from "./TicketBehaviorsSection";

const ID = "712020:88dc0129-c403-4e25-9913-2cce069d7d1e";

describe("UnknownAssignee (#5394, UX r1 B1)", () => {
  it("is a keyboard tab stop with the focus ring, never the bare id", () => {
    renderWithProviders(<UnknownAssignee id={ID} label="Unknown user" testId="unknown" />);
    const trigger = screen.getByTestId("unknown");
    expect(trigger.textContent).toBe("Unknown user");
    expect(trigger.tabIndex).toBe(0);
    expect(trigger.className).toContain("focus-visible");
    expect(trigger.textContent).not.toContain(ID);
  });

  it("adds no tab stop inside a routed row, where the row is the one stop", () => {
    renderWithProviders(
      <RowTargetContext.Provider value>
        <UnknownAssignee id={ID} label="Unknown user" testId="unknown" />
      </RowTargetContext.Provider>,
    );
    expect(screen.getByTestId("unknown").hasAttribute("tabindex")).toBe(false);
  });
});
