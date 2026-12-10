// A preset card clamps its description to two lines; the whole text is a
// tooltip a keyboard reaches, so a French or Spanish description cut by the
// clamp is still readable (UX round 1 on xtm-one #4729, B1).

import { describe, expect, it } from "vitest";
import { fireEvent, screen } from "@testing-library/react";

import { renderWithProviders } from "@/testing/providers";
import { PresetDescription } from "./PresetCard";

const LONG =
  "Plans de rémunération, quotas, atteinte des objectifs et commissions, lus et écrits par le serveur MCP hébergé.";

describe("PresetDescription", () => {
  it("keeps the clamped description focusable, the tooltip's keyboard trigger", () => {
    renderWithProviders(<PresetDescription text={LONG} />);
    const description = screen.getByTestId("preset-description");
    expect(description.tabIndex).toBe(0);
    expect(description.textContent).toBe(LONG);
  });

  it("shows the whole description in a tooltip on keyboard focus", async () => {
    renderWithProviders(<PresetDescription text={LONG} />);
    fireEvent.focus(screen.getByTestId("preset-description"));
    expect((await screen.findByRole("tooltip")).textContent).toContain(LONG);
  });
});
