// The stage card of the CTEM command center for a stage with no simulation
// result (#7354, UX round 1 B1 and B2 on #7393): no percentage, no results
// legend and no drawn trend, the reason and the link instead; a real 0 stays.

import { fireEvent, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { renderWithProviders } from "@/testing/providers";
import type { CtemStage } from "@/types";
import { CtemStageCard } from "./CtemStageCard";

function stage(key: string, over: Partial<CtemStage> = {}): CtemStage {
  return {
    key, label: key, score: null, prev_score: null, band: "unknown", covered: false, confidence: "low",
    primary_products: ["openaev"], secondary_products: [], missing_products: [], products_present: ["openaev"],
    methodology: "", facts: [{ label: "Finished simulations", value: 0, unit: "", kind: "fact" }], viz: {},
    not_measured: "no_simulation",
    ...over,
  };
}

const onOpen = vi.fn();

function draw(value: CtemStage, scoreHistory: (number | null)[] = [41, 44, 47], locale = "en") {
  return renderWithProviders(
    <CtemStageCard
      stage={value}
      sample={stage(value.key, { score: 62, not_measured: null, facts: [{ label: "Prevention success", value: 71, unit: "%", kind: "derived" }] })}
      vertical="cyber"
      simulationsUrl="https://aev.example/admin/simulations"
      scoreHistory={scoreHistory}
      onConnect={() => undefined}
      onOpenAgent={() => undefined}
      onOpen={onOpen}
    />,
    { locale },
  );
}

describe("a stage card with no simulation result", () => {
  beforeEach(() => onOpen.mockClear());

  it.each(["discovery", "validation", "remediation"])("draws no percentage and no trend line on %s, and says why", (key) => {
    const { container } = draw(stage(key));
    expect(container.textContent).not.toContain("%");
    expect(screen.queryByText("Failed")).toBeNull();
    expect(screen.queryByTestId("ctem-mini-trend")).toBeNull();
    expect(screen.getByText("No trend yet")).toBeTruthy();
    expect(screen.getByText("Not measured")).toBeTruthy();
    expect(screen.getByText("No simulation has finished yet. Run a first one in OpenAEV to score this stage.")).toBeTruthy();
    expect(screen.getByRole("link", { name: "Run a first simulation" }).getAttribute("href")).toBe("https://aev.example/admin/simulations");
  });

  it("opens the simulations without opening the stage page, by mouse and by Enter", () => {
    draw(stage("validation"));
    const link = screen.getByRole("link", { name: "Run a first simulation" });
    fireEvent.click(link);
    // The card cancels Enter to act as a button: the link must keep its own.
    expect(fireEvent.keyDown(link, { key: "Enter" })).toBe(true);
    expect(onOpen).not.toHaveBeenCalled();
  });

  it("keeps a real 0: its percentage, its legend and its trend", () => {
    draw(
      stage("validation", {
        score: 0, band: "critical", covered: true, not_measured: null,
        viz: { expectation_buckets: { PREVENTION: { FAILED: 4 } } },
      }),
      [0, 0],
    );
    // Prevention failed four times out of four; the other types have no result.
    expect(screen.getAllByText("0%")).toHaveLength(1);
    expect(screen.getAllByText("--")).toHaveLength(3);
    expect(screen.getByText("Failed")).toBeTruthy();
    expect(screen.getByTestId("ctem-mini-trend")).toBeTruthy();
    expect(screen.queryByTestId("ctem-stage-card-not-measured")).toBeNull();
  });

  it("never draws a trend from fewer than two recorded days", () => {
    draw(stage("validation", { score: 40, band: "at_risk", covered: true, not_measured: null }), [40, null]);
    expect(screen.queryByTestId("ctem-mini-trend")).toBeNull();
    expect(screen.getByText("Trend after 2 days of history")).toBeTruthy();
  });
});
