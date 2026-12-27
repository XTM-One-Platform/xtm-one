// SPDX-License-Identifier: Apache-2.0
// Every rounded figure of the tiles names its exact value (#6876).

import { describe, expect, it } from "vitest";
import { screen } from "@testing-library/react";

import { KpiStrip } from "@/pages/analytics/KpiStrip";
import { renderWithProviders } from "@/testing/providers";
import type { TraceAnalyticsSummary } from "@/types";

const metrics = { total_cost: 1234.5, trace_count: 9876, total_tokens: 594_321, avg_duration_ms: 1234, error_rate: 0.01, avg_feedback_score: null };
const summary = { ...metrics, previous: { ...metrics, total_cost: 1 } } as unknown as TraceAnalyticsSummary;

const strip = (over: Partial<TraceAnalyticsSummary> = {}, costDataAvailable = true) =>
  renderWithProviders(
    <KpiStrip summary={{ ...summary, ...over }} costDataAvailable={costDataAvailable} previousLabel="vs previous 30 days" costSpark={[]} traceSpark={[]} />,
  );

describe("KpiStrip", () => {
  it("names the exact cost, counts and duration behind the rounded tiles", () => {
    strip();
    for (const exact of ["$1,234.50", "9,876", "594,321", "1,234ms"]) expect(screen.getByTitle(exact)).toBeTruthy();
  });

  it("adds no title to a figure drawn whole", () => {
    strip({ total_cost: 12.5, trace_count: 921, total_tokens: 7, avg_duration_ms: 850 });
    for (const drawn of ["$12.50", "921", "7", "850ms"]) expect(screen.queryByTitle(drawn)).toBeNull();
  });

  it("names no amount where costs are masked", () => {
    strip({}, false);
    expect(screen.queryByTitle("$1,234.50")).toBeNull();
  });
});
