// The /ctem/:stage header on a covered stage with no score (C2 V4, UX round 2
// B1): one statement of the cause, the badge, and no "No data" under the gauge.

import { describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";
import CtemStageDetail from "./CtemStageDetail";

const state = vi.hoisted(() => ({
  score: null as number | null,
  products: undefined as Record<string, { present: boolean; url?: string }> | undefined,
  missing: [] as string[],
  notMeasured: null as string | null,
  history: { history: [] } as Record<string, unknown>,
}));

vi.mock("@/hooks/api/useAuthApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useAuthApi")>()),
  useMe: () => ({ data: { ctem_vertical: "cyber" } }),
}));

vi.mock("@/hooks/useAuth", () => ({ useAuth: () => ({ isAdmin: true }) }));

vi.mock("@/hooks/useAiLockReason", () => ({ useAiLockReason: () => null }));

vi.mock("@/hooks/api/useCtemMetricsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useCtemMetricsApi")>()),
  useCtemPosture: () => ({
    isLoading: false,
    data: {
      posture_score: null, posture_band: "unknown", covered_stages: 1, total_stages: 5,
      context: { state: "partial", missing_fields: ["software", "sector"], gaps: ["software", "sector"], inventory_fed: false },
      products: state.products,
      stages: [{
        qualitative_score: state.score == null ? null : 50, qualitative_band: state.score == null ? "unknown" : "at_risk", context_gaps: state.score == null ? [] : ["sector"],
        key: "discovery", label: "Discovery", score: state.score, prev_score: null,
        band: state.score == null ? "unknown" : "fair", covered: state.notMeasured == null, not_measured: state.notMeasured, confidence: "low",
        primary_products: ["opencti"], secondary_products: [], missing_products: state.missing, products_present: ["opencti"],
        methodology: "", facts: [{ label: "Threat techniques", value: 0, unit: "", kind: "fact" }], viz: {},
      }],
    },
  }),
  useCtemStageAssessment: () => ({ data: { status: "none", assessment: null } }),
  useCtemPostureHistory: () => ({ data: state.history }),
  useRefreshStageAssessment: () => ({ isPending: false, mutate: () => undefined }),
}));

function page() {
  return renderWithProviders(
    <MemoryRouter initialEntries={["/ctem/discovery"]}>
      <Routes>
        <Route path="/ctem/:stage" element={<CtemStageDetail />} />
      </Routes>
    </MemoryRouter>,
  );
}

describe("CtemStageDetail layout (#4492)", () => {
  it("draws the two metric widgets, the assessment beside the phase cases, and no link out to a module", () => {
    state.score = 64;
    state.products = { opencti: { present: true }, openaev: { present: true, url: "https://aev.example.com" } };
    page();
    expect(screen.getByTestId("ctem-phase-metrics").children).toHaveLength(2);
    expect(screen.getByTestId("ctem-phase-metric-threat-coverage")).toBeTruthy();
    expect(screen.queryByRole("link", { name: /in OpenAEV|in OpenCTI/ })).toBeNull();
    expect(screen.queryByTestId("ctem-metrics-score")).toBeNull();
    state.products = undefined;
  });

  it("asks to connect OpenAEV in the widget it feeds when posture.products says it is absent", () => {
    state.score = 64;
    state.products = { opencti: { present: true }, openaev: { present: false } };
    page();
    const widget = screen.getByTestId("ctem-phase-metric-threat-coverage");
    expect(within(widget).getByTestId("ctem-phase-metric-action").textContent).toContain("OpenAEV");
    state.products = undefined;
  });
});

describe("CtemStageDetail on a stage without a simulation result (#7354)", () => {
  it.each([
    ["no_simulation", "Not measured", "Run a first simulation"],
    ["no_recent_result", "No result in this period", "Run a simulation"],
  ])("says %s in place of the score, with the link to the simulations", (reason, label, action) => {
    state.score = null;
    state.notMeasured = reason;
    state.products = { opencti: { present: true }, openaev: { present: true, url: "https://aev.example.com" } };
    page();
    expect(screen.getByTestId("ctem-stage-unscored").textContent).toBe(label);
    const link = within(screen.getByTestId("ctem-stage-not-measured")).getByRole("link", { name: action });
    expect(link.getAttribute("href")).toBe("https://aev.example.com/admin/simulations");
    expect(link.getAttribute("target")).toBe("_blank");
    // Its real facts, never a sample.
    expect(screen.queryByText("Sample")).toBeNull();
    expect(within(screen.getByTestId("ctem-phase-metric-threat-coverage")).getByTestId("ctem-phase-metric-unread").textContent).toContain("Not measured yet");
    state.notMeasured = null;
    state.products = undefined;
  });

  it("marks the day the scoring changed and reads no change across it", () => {
    const at = (daysAgo: number) => new Date(Date.now() - daysAgo * 86_400_000).toISOString().slice(0, 10);
    state.score = null;
    state.notMeasured = "no_simulation";
    state.history = {
      scoring_changed_on: at(1),
      history: [
        { date: at(3), posture_score: 35, stage_metrics: { discovery: { score: 0, exercised_coverage_pct: 0 } } },
        { date: at(2), posture_score: 35, stage_metrics: { discovery: { score: 0 } } },
        { date: at(1), posture_score: 87, stage_metrics: { discovery: { score: null } } },
        { date: at(0), posture_score: 87, stage_metrics: { discovery: { score: null } } },
      ],
    };
    page();
    expect(screen.getByTestId("ctem-trend-mark")).toBeTruthy();
    // The legend reads the catalog's words, not the field's name.
    expect(screen.getByText("ATT&CK exercised")).toBeTruthy();
    expect(screen.getByTestId("ctem-trend-mark-label").textContent).toContain("Scoring changed on");
    expect(screen.getByTestId("ctem-stage-history-change").textContent).toContain("No change to show yet");
    state.notMeasured = null;
    state.history = { history: [] };
  });
});

describe("CtemStageDetail header", () => {
  it("states the missing score once: the badge, never No data under the gauge", () => {
    state.score = null;
    page();
    expect(screen.getByTestId("ctem-stage-unscored").textContent).toBe("Not enough data to score");
    expect(screen.queryByText("No data")).toBeNull();
  });

  it("draws the CTEM header band with one cell per score, never the score twice (#11660)", () => {
    state.score = 64;
    page();
    expect(screen.queryByTestId("ctem-stage-unscored")).toBeNull();
    const header = screen.getByTestId("ctem-page-header");
    expect(within(header).getAllByText("64")).toHaveLength(1);
    expect(screen.getByText("Stage 2 of 5")).toBeTruthy();
  });

  it("draws no score cell on an unscored stage", () => {
    state.score = null;
    page();
    expect(screen.queryByTestId("ctem-page-header-stats")).toBeNull();
  });

  it("shows both scores, labelled, and asks for the gaps of its stage only instead of the old knowledge base (#11464, #6843)", () => {
    state.score = 64;
    page();
    expect(screen.getByTestId("ctem-score-quantitative").textContent).toContain("64");
    expect(screen.getByTestId("ctem-score-qualitative").textContent).toContain("50");
    expect(screen.getByText("Your sector is not set")).toBeTruthy();
    expect(screen.queryByText("Your inventory has no software yet")).toBeNull();
    expect(screen.queryByText(/Company context is sharpening/)).toBeNull();
  });

  it("says a Discovery 0 without OpenAEV is the missing module, never Critical (#11998)", () => {
    state.score = 0;
    state.products = { opencti: { present: true }, openaev: { present: false } };
    page();
    expect(screen.getByTestId("ctem-score-needs-module").textContent).toBe("--");
    expect(screen.getByText("Not scored: needs OpenAEV")).toBeTruthy();
    expect(screen.queryByTestId("ctem-score-quantitative")).toBeNull();
    state.products = undefined;
  });

  it("keeps a detection coverage score above 0 without OpenAEV", () => {
    state.score = 64;
    state.products = { opencti: { present: true }, openaev: { present: false } };
    page();
    expect(screen.queryByTestId("ctem-score-needs-module")).toBeNull();
    expect(screen.getByTestId("ctem-score-quantitative").textContent).toContain("64");
    state.products = undefined;
  });
});
