// An entry whose answer came while the provider refused some of its model calls is a
// platform error, out of every run score: its badge says so, and its judge's score is
// shown for information only. A platform error without an answer keeps "N/A".

import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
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

const result = (id: string, description: string, refused: boolean) => ({
  id,
  run_id: "run-1",
  entry_id: `en-${id}`,
  description,
  input_prompt: "Extract the bundle",
  expected_answer: "{}",
  files: null,
  agent_output: refused ? "{\"type\": \"bundle\"}" : "",
  trace_ids: [],
  score: 77,
  duration_seconds: 2,
  speed_score: null,
  overall_score: null,
  f1_score: null,
  is_reused: false,
  reused_from_result_id: null,
  sub_scores: {},
  evaluator_reasoning: null,
  is_execution_anomaly: true,
  execution_anomaly_kind: "platform_error",
  execution_details: {
    total_duration_ms: 2000,
    agent_duration_ms: 2000,
    traces: [],
    ...(refused ? { refused_model_calls: { causes: { provider_auth_rejected: 34 }, model_calls: 48 } } : {}),
  },
  created_at: "2026-10-25T10:00:00Z",
});

const RUN = {
  id: "run-1",
  evaluation_id: "e-1",
  evaluation_name: "Bundles",
  agent_id: "a-1",
  agent_name: "Extractor",
  agent_slug: "extractor",
  agent_user_name: null,
  model_id: "qwen-x",
  is_default_model: false,
  status: "completed",
  trigger_reason: "manual",
  score: 0,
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
  duration_seconds: 4,
  avg_sub_scores: {},
  completed_entries: 2,
  total_entries: 2,
  error: null,
  started_at: "2026-10-25T10:00:00Z",
  completed_at: "2026-10-25T10:05:00Z",
  created_at: "2026-10-25T10:00:00Z",
  can_replay: true,
  results: [result("res-1", "Delivered while refused", true), result("res-2", "Never ran", false)],
} as unknown as RunDetail;

describe("EvaluationRunDetail on an answer scored for information only", () => {
  it("badges it and shows its judge's score apart, while a platform error without an answer has none", async () => {
    get.mockImplementation(async (path: unknown) => {
      const url = typeof path === "string" ? path : "";
      if (url === "/evaluations/runs/run-1") return RUN;
      if (url.endsWith("/params")) return { params: [] };
      if (url.endsWith("/tags")) return { tags: {} };
      if (url.endsWith("/metrics/aggregate")) return { run_id: "run-1", aggregates: [] };
      if (url.includes("/results/") && url.endsWith("/metrics")) return [];
      return undefined;
    });
    renderWithProviders(
      <MemoryRouter initialEntries={["/evaluations/runs/run-1"]}>
        <Routes>
          <Route path="/evaluations/runs/:id" element={<EvaluationRunDetail />} />
        </Routes>
      </MemoryRouter>,
    );

    expect(await screen.findByText("For information only")).toBeTruthy();
    expect(screen.getByText("(77)")).toBeTruthy();
    // The entry that never ran: the plain anomaly badge, no verdict.
    expect(screen.getByText("Anomaly")).toBeTruthy();
    expect(screen.getAllByText("N/A").length).toBeGreaterThan(0);
  });
});
