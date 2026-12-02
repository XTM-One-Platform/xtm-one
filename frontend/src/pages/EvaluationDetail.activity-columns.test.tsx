// The Activity tab's score columns: a STIX evaluation shows its Bundle, Entity and
// Relationship F1 by default, and the viewer picks the columns from the "Columns" pill,
// kept for the family's evaluations.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";

import { api } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";
import type { EvaluationRun } from "@/types";
import EvaluationDetail from "./EvaluationDetail";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
}));

vi.mock("@/hooks/useAuth", () => ({
  useAuth: () => ({ user: { id: "me" }, isAdmin: true }),
}));

// The page's tabs register palette commands; the palette is not under test here.
vi.mock("@/lib/commands/CommandsProvider", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/commands/CommandsProvider")>()),
  useCommandSections: () => {},
}));

vi.mock("@/hooks/useAiDisabled", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/useAiDisabled")>()),
  useAiActionDisabled: () => false,
}));

const get = vi.mocked(api.get);

const RUN: EvaluationRun = {
  id: "r-1",
  evaluation_id: "e-1",
  evaluation_name: "Report to STIX",
  agent_id: "a-1",
  agent_name: "STIX Extractor",
  agent_slug: "stix-extractor",
  agent_user_name: null,
  model_id: "gpt-x",
  is_default_model: false,
  status: "completed",
  trigger_reason: "manual",
  score: 64,
  speed_score: null,
  overall_score: null,
  f1_score: null,
  quality_score: 58.12,
  performance_score: 80,
  quality_metric_keys: ["stix.entity_prf", "stix.relationship_prf"],
  performance_metric_keys: [],
  quality_contributions: {},
  performance_contributions: {},
  quality_aggregation_excluded: [],
  performance_aggregation_excluded: [],
  quality_source: "judge",
  duration_seconds: 12,
  avg_sub_scores: {},
  completed_entries: 2,
  total_entries: 2,
  error: null,
  started_at: "2026-11-25T10:00:00Z",
  completed_at: "2026-11-25T10:05:00Z",
  created_at: "2026-11-25T10:00:00Z",
  can_replay: true,
  scorer_selection: [],
  metric_values: { "stix.entity_prf": 90.91, "stix.relationship_prf": 25 },
  metric_counts: { "stix.entity_prf": [10, 11], "stix.relationship_prf": [1, 4] },
  arm: "real",
  trial_index: 0,
  placebo_target: null,
  placebo_comparison_id: null,
};

const EVALUATION = {
  id: "e-1",
  user_id: "me",
  name: "Report to STIX",
  description: null,
  enabled: true,
  family: "STIX_BUNDLE",
  execution_mode: "full_loop",
  run_mode: "parallel",
  evaluator_model: null,
  evaluator_prompt: null,
  evaluation_instructions: null,
  sub_score_weights: null,
  quality_source: "judge",
  // The judge is off: its column is not shown by default.
  scorer_selection: [],
  penalty_factor: 0.5,
  timeout_seconds: 3600,
  trigger_config: { schedule: null, on_agent_change: false },
  use_agent_default_model: false,
  model_ids: ["gpt-x"],
  disabled_model_ids: [],
  agent_ids: ["a-1"],
  agents: [{ id: "a-1", name: "STIX Extractor", slug: "stix-extractor" }],
  is_company_managed: false,
  shared_group_ids: [],
  shared_user_ids: [],
  has_active_runs: false,
  last_triggered_at: null,
  created_at: "2026-11-25T09:00:00Z",
  updated_at: "2026-11-25T09:00:00Z",
};

const CATALOG = [
  { key: "stix.entity_prf", label: "Entity F1", kind: "quality", direction: "higher_is_better", default_contributor: true },
  { key: "stix.relationship_prf", label: "Relationship F1", kind: "quality", direction: "higher_is_better", default_contributor: true },
  { key: "stix.semantic_validity", label: "Valid STIX 2.1", kind: "quality", direction: "higher_is_better", default_contributor: false },
];

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  get.mockImplementation(((path: string) => {
    if (path === "/evaluations/e-1") return Promise.resolve(EVALUATION);
    if (path === "/evaluations/metric-catalog?family=STIX_BUNDLE") return Promise.resolve(CATALOG);
    if (path.startsWith("/evaluations/e-1/runs/count")) return Promise.resolve({ count: 1 });
    if (path.startsWith("/evaluations/e-1/runs")) return Promise.resolve([RUN]);
    return Promise.resolve([]);
  }) as typeof api.get);
});

function renderActivity() {
  return renderWithProviders(
    <MemoryRouter initialEntries={["/evaluations/e-1/activity"]}>
      <Routes>
        <Route path="/evaluations/:id/:tab?" element={<EvaluationDetail />} />
      </Routes>
    </MemoryRouter>,
  );
}

const headers = () => screen.getAllByRole("columnheader").map((th) => th.textContent?.trim() ?? "");

describe("EvaluationDetail's Activity columns", () => {
  it("shows a STIX evaluation's Bundle, Entity and Relationship F1 by default, not the judge it turned off", async () => {
    renderActivity();

    expect(await screen.findByText("73.33")).toBeTruthy();
    expect(screen.getByText("90.91")).toBeTruthy();
    expect(screen.getByText("25")).toBeTruthy();
    expect(headers()).toEqual(expect.arrayContaining(["Bundle F1", "Entity F1", "Relationship F1", "Overall Performance"]));
    expect(headers()).not.toContain("Judge Quality");
    expect(headers()).not.toContain("Overall Quality");
    // The runs are asked for the two parts Bundle F1 adds up.
    expect(get).toHaveBeenCalledWith(
      expect.stringMatching(/\/runs\?limit=20&offset=0&metric_keys=stix\.entity_prf&metric_keys=stix\.relationship_prf$/),
    );
  });

  it("adds a column from the Columns pill and keeps the pick for the family's evaluations", async () => {
    renderActivity();
    await screen.findByText("73.33");

    fireEvent.click(screen.getByRole("button", { name: "Columns" }));
    const panel = screen.getByRole("group", { name: "Shown columns" });
    fireEvent.click(within(panel).getByRole("button", { name: "Judge Quality" }));
    fireEvent.click(within(panel).getByRole("button", { name: "Entity F1" }));

    expect(await screen.findByText("64")).toBeTruthy();
    expect(headers()).toContain("Judge Quality");
    expect(headers()).not.toContain("Entity F1");
    expect(JSON.parse(localStorage.getItem("copilot-evaluation-activity-columns:STIX_BUNDLE") ?? "[]")).toEqual([
      "stix.bundle_f1",
      "stix.relationship_prf",
      "performance",
      "judge",
    ]);
  });

  it("reads the viewer's kept pick before the family's defaults", async () => {
    localStorage.setItem("copilot-evaluation-activity-columns:STIX_BUNDLE", JSON.stringify(["stix.semantic_validity", "quality"]));
    renderActivity();

    expect(await screen.findByText("58.12")).toBeTruthy();
    expect(headers()).toEqual(expect.arrayContaining(["Overall Quality", "Valid STIX 2.1"]));
    expect(headers()).not.toContain("Bundle F1");
    // A completed run without a value on the metric reads N/A, never 0.
    expect(screen.getByText("N/A")).toBeTruthy();
  });

  it("brings the family's columns when the family is set while the tab is open", async () => {
    let family: string | null = null;
    get.mockImplementation(((path: string) => {
      if (path === "/evaluations/e-1") return Promise.resolve({ ...EVALUATION, family });
      if (path === "/evaluations/metric-catalog?family=STIX_BUNDLE") return Promise.resolve(CATALOG);
      if (path.startsWith("/evaluations/e-1/runs/count")) return Promise.resolve({ count: 1 });
      if (path.startsWith("/evaluations/e-1/runs")) return Promise.resolve([RUN]);
      return Promise.resolve([]);
    }) as typeof api.get);
    const { client } = renderActivity();

    expect(await screen.findByText("58.12")).toBeTruthy();
    expect(headers()).toContain("Judge Quality");
    expect(headers()).not.toContain("Bundle F1");

    family = "STIX_BUNDLE";
    await act(() => client.invalidateQueries({ queryKey: ["evaluation", "e-1"] }));

    expect(await screen.findByText("73.33")).toBeTruthy();
    expect(headers()).toEqual(expect.arrayContaining(["Bundle F1", "Entity F1", "Relationship F1"]));
    expect(headers()).not.toContain("Judge Quality");
  });
});
