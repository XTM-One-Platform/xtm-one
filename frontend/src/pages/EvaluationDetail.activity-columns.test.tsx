// The Activity tab's score columns: a STIX evaluation shows its Bundle, Entity and
// Relationship F1 by default, and the columns picked from the "Columns" pill are kept on
// the evaluation, the same for everyone who opens it.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";

import { api } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";
import { launchPageOf } from "@/testing/evaluation-launches";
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
const put = vi.mocked(api.put);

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

let evaluation: Record<string, unknown> = EVALUATION;

beforeEach(() => {
  vi.clearAllMocks();
  evaluation = EVALUATION;
  put.mockImplementation(((path: string, body: Record<string, unknown>) => {
    if (path === "/evaluations/e-1") evaluation = { ...evaluation, ...body };
    return Promise.resolve(evaluation);
  }) as typeof api.put);
  get.mockImplementation(((path: string) => {
    if (path === "/evaluations/e-1") return Promise.resolve(evaluation);
    if (path === "/evaluations/metric-catalog?family=STIX_BUNDLE") return Promise.resolve(CATALOG);
    if (path.startsWith("/evaluations/e-1/runs/count")) return Promise.resolve({ count: 1 });
    if (path.startsWith("/evaluations/e-1/launches")) return Promise.resolve(launchPageOf([RUN]));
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
      expect.stringMatching(/\/launches\?limit=10&offset=0&metric_keys=stix\.entity_prf&metric_keys=stix\.relationship_prf$/),
    );
  });

  it("adds a column from the Columns pill and keeps it on the evaluation, for everyone who opens it", async () => {
    // Each save answers when the test says so.
    const answers: (() => void)[] = [];
    put.mockImplementation(((path: string, body: Record<string, unknown>) =>
      new Promise<Record<string, unknown>>((resolve) =>
        answers.push(() => {
          if (path === "/evaluations/e-1") evaluation = { ...evaluation, ...body };
          resolve(evaluation);
        }),
      )) as typeof api.put);
    const shownNow = () => headers().filter((h) => ["Judge Quality", "Entity F1"].includes(h));
    renderActivity();
    await screen.findByText("73.33");

    fireEvent.click(screen.getByRole("button", { name: "Columns" }));
    const panel = screen.getByRole("group", { name: "Shown columns" });
    expect(within(panel).getByText("The columns are the same for everyone who opens this evaluation.")).toBeTruthy();
    fireEvent.click(within(panel).getByRole("button", { name: "Judge Quality" }));
    fireEvent.click(within(panel).getByRole("button", { name: "Entity F1" }));

    // Shown at once, before the server answers, the second pick on top of the first.
    expect(await screen.findByText("64")).toBeTruthy();
    expect(shownNow()).toEqual(["Judge Quality"]);
    // One save at a time, each with the whole list, in the order picked.
    expect(put).toHaveBeenCalledTimes(1);
    await act(async () => answers.shift()?.());
    await waitFor(() => expect(put).toHaveBeenCalledTimes(2));
    expect(shownNow()).toEqual(["Judge Quality"]);
    expect(put).toHaveBeenLastCalledWith("/evaluations/e-1", {
      activity_columns: ["stix.bundle_f1", "stix.relationship_prf", "performance", "judge"],
    });
    // The evaluation is read again once the last save is in, and keeps the pick.
    const reads = () => get.mock.calls.filter(([path]) => path === "/evaluations/e-1").length;
    expect(reads()).toBe(1);
    await act(async () => answers.shift()?.());
    await waitFor(() => expect(reads()).toBe(2));
    expect(shownNow()).toEqual(["Judge Quality"]);
  });

  it.each([
    ["the evaluation read again", true],
    ["even when reading the evaluation again fails too", false],
  ])("puts the saved columns back and says so when a save fails, %s", async (_case, reread) => {
    put.mockRejectedValue(new Error("Evaluation not found"));
    let reads = 0;
    get.mockImplementation(((path: string) => {
      if (path === "/evaluations/e-1") {
        reads += 1;
        return reads === 1 || reread ? Promise.resolve(evaluation) : Promise.reject(new Error("Network error"));
      }
      if (path === "/evaluations/metric-catalog?family=STIX_BUNDLE") return Promise.resolve(CATALOG);
      if (path.startsWith("/evaluations/e-1/runs/count")) return Promise.resolve({ count: 1 });
      if (path.startsWith("/evaluations/e-1/launches")) return Promise.resolve(launchPageOf([RUN]));
      if (path.startsWith("/evaluations/e-1/runs")) return Promise.resolve([RUN]);
      return Promise.resolve([]);
    }) as typeof api.get);
    renderActivity();
    await screen.findByText("73.33");

    fireEvent.click(screen.getByRole("button", { name: "Columns" }));
    fireEvent.click(within(screen.getByRole("group", { name: "Shown columns" })).getByRole("button", { name: "Judge Quality" }));

    expect(await screen.findByText("Failed to save the columns")).toBeTruthy();
    await waitFor(() => expect(reads).toBe(2));
    await waitFor(() => expect(headers()).not.toContain("Judge Quality"));
    expect(headers()).toEqual(expect.arrayContaining(["Bundle F1", "Entity F1", "Relationship F1"]));
  });

  it("drops the metrics the tab no longer offers with the next pick", async () => {
    evaluation = { ...EVALUATION, activity_columns: ["gone.metric", "stix.entity_prf"] };
    renderActivity();
    expect(await screen.findByText("90.91")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Columns" }));
    fireEvent.click(within(screen.getByRole("group", { name: "Shown columns" })).getByRole("button", { name: "Judge Quality" }));

    await waitFor(() => expect(put).toHaveBeenCalledWith("/evaluations/e-1", { activity_columns: ["stix.entity_prf", "judge"] }));
  });

  it.each([
    ["the total of its entries", { total: 0.42, priced_entries: 2, entries: 2 }, ["$0.42"]],
    ["a total marked partial when only some entries are priced", { total: 0.1, priced_entries: 1, entries: 2 }, ["$0.10", "partial"]],
    ["N/A, never $0, when no entry is priced", { total: null, priced_entries: 0, entries: 2 }, ["N/A"]],
  ])("shows a run's cost once the column is picked: %s", async (_case, llmCost, shown) => {
    evaluation = { ...EVALUATION, activity_columns: ["cost"] };
    get.mockImplementation(((path: string) => {
      if (path === "/evaluations/e-1") return Promise.resolve(evaluation);
      if (path === "/evaluations/metric-catalog?family=STIX_BUNDLE") return Promise.resolve(CATALOG);
      if (path.startsWith("/evaluations/e-1/runs/count")) return Promise.resolve({ count: 1 });
      if (path.startsWith("/evaluations/e-1/launches")) return Promise.resolve(launchPageOf([{ ...RUN, llm_cost: llmCost }]));
      if (path.startsWith("/evaluations/e-1/runs")) return Promise.resolve([{ ...RUN, llm_cost: llmCost }]);
      return Promise.resolve([]);
    }) as typeof api.get);
    renderActivity();

    const row = (await screen.findByText("STIX Extractor", { selector: "td span" })).closest("tr") as HTMLElement;
    // Masked until the deployment says cost data may be shown.
    await waitFor(() => expect(row.textContent).not.toContain("--$"));
    for (const text of shown) expect(row.textContent).toContain(text);
    expect(row.textContent).not.toContain("$0.00");
    expect(headers()).toContain("Cost");
    expect(get).toHaveBeenCalledWith(expect.stringMatching(/\/launches\?limit=10&offset=0&include_cost=true$/));
  });

  it("masks a run's cost where the deployment hides cost data", async () => {
    evaluation = { ...EVALUATION, activity_columns: ["cost"] };
    get.mockImplementation(((path: string) => {
      if (path === "/auth/config") return Promise.resolve({ cost_data_available: false });
      if (path === "/evaluations/e-1") return Promise.resolve(evaluation);
      if (path === "/evaluations/metric-catalog?family=STIX_BUNDLE") return Promise.resolve(CATALOG);
      if (path.startsWith("/evaluations/e-1/runs/count")) return Promise.resolve({ count: 1 });
      if (path.startsWith("/evaluations/e-1/launches")) return Promise.resolve(launchPageOf([{ ...RUN, llm_cost: { total: 0.42, priced_entries: 2, entries: 2 } }]));
      if (path.startsWith("/evaluations/e-1/runs"))
        return Promise.resolve([{ ...RUN, llm_cost: { total: 0.42, priced_entries: 2, entries: 2 } }]);
      return Promise.resolve([]);
    }) as typeof api.get);
    renderActivity();

    const row = (await screen.findByText("STIX Extractor", { selector: "td span" })).closest("tr") as HTMLElement;
    await waitFor(() => expect(get).toHaveBeenCalledWith("/auth/config"));
    expect(row.textContent).toContain("--$");
    expect(row.textContent).not.toContain("$0.42");
  });

  it("shows the columns picked for the evaluation before the family's defaults", async () => {
    evaluation = { ...EVALUATION, activity_columns: ["stix.semantic_validity", "quality"] };
    renderActivity();

    expect(await screen.findByText("58.12")).toBeTruthy();
    expect(headers()).toEqual(expect.arrayContaining(["Overall Quality", "Valid STIX 2.1"]));
    expect(headers()).not.toContain("Bundle F1");
    // A completed run without a value on the metric reads N/A, never 0.
    expect(screen.getByText("N/A")).toBeTruthy();
  });

  it("shows the columns without letting a viewer who cannot edit the evaluation change them", async () => {
    evaluation = { ...EVALUATION, can_manage: false };
    renderActivity();
    await screen.findByText("73.33");

    fireEvent.click(screen.getByRole("button", { name: "Columns" }));
    const panel = screen.getByRole("group", { name: "Shown columns" });
    expect(within(panel).getByText("Only the people who can edit this evaluation choose its columns.")).toBeTruthy();
    const judge = within(panel).getByRole("button", { name: "Judge Quality" });
    expect((judge as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(judge);
    expect(headers()).not.toContain("Judge Quality");
    expect(put).not.toHaveBeenCalled();
  });

  it("brings the family's columns when the family is set while the tab is open", async () => {
    let family: string | null = null;
    get.mockImplementation(((path: string) => {
      if (path === "/evaluations/e-1") return Promise.resolve({ ...EVALUATION, family, activity_columns: null });
      if (path === "/evaluations/metric-catalog?family=STIX_BUNDLE") return Promise.resolve(CATALOG);
      if (path.startsWith("/evaluations/e-1/runs/count")) return Promise.resolve({ count: 1 });
      if (path.startsWith("/evaluations/e-1/launches")) return Promise.resolve(launchPageOf([RUN]));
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
