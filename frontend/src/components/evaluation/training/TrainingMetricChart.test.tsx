import React from "react";
import { render } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { TrainingMetricChart } from "./TrainingMetricChart";

// jsdom has no layout: the chart gets a fixed size instead of its container's.
vi.mock("recharts", async (original) => {
  const recharts = await original<typeof import("recharts")>();
  return {
    ...recharts,
    ResponsiveContainer: ({ children }: { children: React.ReactElement }) =>
      React.cloneElement(children, { width: 600, height: 260 } as never),
  };
});

const SERIES = [
  { key: "loss", label: "Loss", faint: true },
  { key: "loss_smoothed", label: "Loss (smoothed)" },
];
const NO_ICON = (() => null) as never;

function yTicks(container: HTMLElement): string[] {
  return [...container.querySelectorAll(".recharts-yAxis-tick-labels text")].map((t) => t.textContent ?? "");
}

describe("TrainingMetricChart", () => {
  it("draws distinct Y ticks for a first point whose smoothed value differs from the raw one by float rounding", () => {
    const first = [{ step: 1, loss: 1.5983, loss_smoothed: 1.5983000000000003 }];
    const { container, rerender } = render(
      <TrainingMetricChart icon={NO_ICON} title="Loss" data={first} series={SERIES} empty="none" />,
    );
    expect(new Set(yTicks(container)).size).toBe(yTicks(container).length);

    // A flat first render once left its identical ticks drawn over the next ones.
    const next = [...first, { step: 2, loss: 1.2, loss_smoothed: 1.4 }];
    rerender(<TrainingMetricChart icon={NO_ICON} title="Loss" data={next} series={SERIES} empty="none" />);
    const ticks = yTicks(container);
    expect(ticks.length).toBeGreaterThan(1);
    expect(new Set(ticks).size).toBe(ticks.length);
    expect(ticks).not.toContain("1.5983");
  });
});
