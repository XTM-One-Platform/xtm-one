// A failed run is finished where it stopped (Resume), not only replayed as a new run.

import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";

import { api } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";
import type { EvaluationRunDetail as RunDetail } from "@/types";
import EvaluationRunDetail from "./EvaluationRunDetail";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
}));

vi.mock("@/hooks/useAiDisabled", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/useAiDisabled")>()),
  useAiActionDisabled: () => false,
  useAiDisabledReason: () => null,
}));

const get = vi.mocked(api.get);
const post = vi.mocked(api.post);

// A run that failed after its first entry: one answer kept, one entry left.
const RUN = {
  id: "run-1",
  evaluation_id: "e-1",
  evaluation_name: "Alert triage",
  agent_id: "a-1",
  agent_name: "Alert Triage Analyst",
  agent_slug: "alert-triage-analyst",
  agent_user_name: null,
  model_id: "gpt-x",
  is_default_model: true,
  status: "failed",
  trigger_reason: "manual",
  score: 81,
  speed_score: null,
  overall_score: null,
  f1_score: null,
  quality_score: null,
  performance_score: null,
  quality_metric_keys: [],
  performance_metric_keys: [],
  quality_contributions: {},
  performance_contributions: {},
  quality_aggregation_excluded: [],
  performance_aggregation_excluded: [],
  quality_source: "judge",
  duration_seconds: 2,
  avg_sub_scores: {},
  completed_entries: 1,
  total_entries: 2,
  error: "Deadline exceeded at 2026-10-25T11:02:00+00:00.",
  started_at: "2026-10-25T10:00:00Z",
  completed_at: "2026-10-25T10:05:00Z",
  created_at: "2026-10-25T10:00:00Z",
  can_replay: true,
  results: [
    {
      id: "res-1",
      run_id: "run-1",
      entry_id: "en-1",
      description: "Triage the phishing alert",
      input_prompt: "Triage it",
      expected_answer: "Escalate",
      files: null,
      agent_output: "Escalate it",
      trace_ids: [],
      score: 77,
      duration_seconds: 2,
      speed_score: null,
      overall_score: null,
      f1_score: 44,
      is_reused: false,
      reused_from_result_id: null,
      sub_scores: { response_accuracy: 77 },
      evaluator_reasoning: "Escalated, as expected.",
      execution_details: { total_duration_ms: 2000, agent_duration_ms: 2000, traces: [] },
      created_at: "2026-10-25T10:00:00Z",
    },
  ],
} as unknown as RunDetail;

function stubRun(run: RunDetail) {
  get.mockImplementation(async (path: unknown) => {
    const url = typeof path === "string" ? path : "";
    if (url === "/evaluations/runs/run-1") return run;
    if (url.endsWith("/params")) return { params: [] };
    if (url.endsWith("/tags")) return { tags: {} };
    if (url.endsWith("/metrics/aggregate")) return { run_id: "run-1", aggregates: [] };
    if (url.endsWith("/results/res-1/metrics")) return [];
    return undefined;
  });
}

function renderRun() {
  renderWithProviders(
    <MemoryRouter initialEntries={["/evaluations/runs/run-1"]}>
      <Routes>
        <Route path="/evaluations/runs/:id" element={<EvaluationRunDetail />} />
      </Routes>
    </MemoryRouter>,
  );
}

describe("EvaluationRunDetail on a failed run", () => {
  it("resumes the same run where it stopped", async () => {
    stubRun(RUN);
    post.mockResolvedValue([{ ...RUN, status: "pending" }]);
    const user = userEvent.setup();
    renderRun();

    expect(await screen.findByText("This run failed")).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Resume" }));

    expect(post).toHaveBeenCalledWith("/evaluations/e-1/resume-runs", { run_ids: ["run-1"] });
    expect(await screen.findByText("Run resumed")).toBeTruthy();
  });

  it("offers no resume for a placebo comparison's run", async () => {
    stubRun({ ...RUN, placebo_comparison_id: "pc-1" } as RunDetail);
    renderRun();

    expect(await screen.findByText("This run failed")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Resume" })).toBeNull();
  });
});
