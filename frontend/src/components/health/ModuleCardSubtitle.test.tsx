// The XTM One card names the release check while its security option is off (#7563): "19 of 20 checks run"
// alone never says which one is missing.

import { describe, expect, it } from "vitest";
import { screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";
import type { HealthModuleCard } from "@/types";

import { ModuleCardSubtitle } from "./HealthOverviewTab";

const CARD: HealthModuleCard = {
  module: "xtm_one",
  score: 100,
  checks_run: 19,
  checks_total: 20,
  critical: 0,
  warning: 0,
  info: 0,
  previous_score: null,
  last_investigation: null,
};

const draw = (card: HealthModuleCard) =>
  renderWithProviders(
    <MemoryRouter>
      <ModuleCardSubtitle card={card} />
    </MemoryRouter>,
  );

describe("ModuleCardSubtitle", () => {
  it("names the check that is off and links to the security options", () => {
    draw({ ...CARD, checks_off: ["xtm_one.version_behind"] });
    const off = screen.getByTestId("health-checks-off");
    expect(off).toHaveTextContent("Not checked: new XTM One releases (off).");
    expect(within(off).getByRole("link", { name: "Turn it on in the security options" })).toHaveAttribute("href", "/settings/security/options");
  });

  it("adds nothing when no check is off, nor for a check it has no words for", () => {
    const { unmount } = draw(CARD);
    expect(screen.queryByTestId("health-checks-off")).toBeNull();
    unmount();
    draw({ ...CARD, checks_off: ["xtm_one.unknown"] });
    expect(screen.queryByTestId("health-checks-off")).toBeNull();
  });
});
