// "Dataset from agent traces": the runs offered are an agent's finished runs,
// the preview is the server's (what is kept, and why the rest is not), the
// evaluations kept apart travel with the selection, and the build hands the
// new dataset to a training job.
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { api } from "@/lib/api";
import { renderWithProviders as render } from "@/testing/providers";
import type { TrajectoryPreview } from "@/types";

import { TrajectoryDatasetDialog } from "./TrajectoryDatasetDialog";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
}));
vi.mock("@/hooks/useAuth", () => ({ useAuth: () => ({ user: { id: "admin" }, isAdmin: true }) }));

/** Radix positions its panels with floating-ui, which happy-dom does not lay out. */
beforeAll(() => {
  if (!("ResizeObserver" in globalThis)) {
    globalThis.ResizeObserver = class {
      observe() {}
      unobserve() {}
      disconnect() {}
    } as unknown as typeof ResizeObserver;
  }
  if (!Element.prototype.scrollIntoView) Element.prototype.scrollIntoView = vi.fn();
});

const get = vi.mocked(api.get);
const post = vi.mocked(api.post);

const PREVIEW_PATH = "/evaluation-training/trajectories/preview";
const BUILD_PATH = "/evaluation-training/trajectories/datasets";

const RUN = {
  evaluation_id: "ev-pool",
  agent_id: "agent-1",
  model_id: "claude-sonnet-5-5",
  status: "completed",
  quality_score: 61.4,
  created_at: "2026-12-04T10:00:00Z",
};
const RUNS = [
  { ...RUN, id: "run-agent" },
  // Neither holds a trajectory: a flow's run, and a run still answering.
  { ...RUN, id: "run-flow", agent_id: null, flow_id: "flow-1", model_id: "flow-model" },
  { ...RUN, id: "run-live", status: "running", model_id: "live-model" },
];
const EVALUATIONS = [
  { id: "ev-pool", name: "Report pool", agents: [{ id: "agent-1", name: "Grounded extractor" }] },
  { id: "ev-golden", name: "Mini Golden", agents: [] },
];

const CANDIDATE = {
  run_id: "run-agent",
  evaluation_id: "ev-pool",
  agent_name: "Grounded extractor",
  model: "claude-sonnet-5-5",
  entry_description: null,
};
const PREVIEW: TrajectoryPreview = {
  family: "stix_bundle",
  metric_keys: ["entity_f1"],
  judge_scored: true,
  results: 4,
  kept: 1,
  skipped: { below_min_score: 1, no_tool_schemas: 1, a_reason_added_later: 1 },
  tool_names: ["extract_stix_from_document"],
  longest_characters: 48210,
  trajectories: [
    {
      ...CANDIDATE,
      result_id: "r-kept",
      prompt_excerpt: "Extract the bundle of the APT41 report",
      score: 92,
      skipped: null,
      assistant_turns: 3,
      tool_calls: 2,
      tool_names: ["extract_stix_from_document"],
      characters: 48210,
    },
    { ...CANDIDATE, result_id: "r-low", prompt_excerpt: "Extract the bundle of the Lazarus report", score: 41, skipped: "below_min_score" },
    { ...CANDIDATE, result_id: "r-old", prompt_excerpt: "Extract the bundle of the FIN7 report", score: 88, skipped: "no_tool_schemas" },
    { ...CANDIDATE, result_id: "r-new", prompt_excerpt: "Extract the bundle of the Turla report", score: 85, skipped: "a_reason_added_later" },
  ],
  truncated: false,
};

function open(locale = "en") {
  const onOpenChange = vi.fn();
  const onTrain = vi.fn();
  render(
    <MemoryRouter>
      <TrajectoryDatasetDialog open onOpenChange={onOpenChange} onTrain={onTrain} />
    </MemoryRouter>,
    { locale },
  );
  return { onOpenChange, onTrain };
}

/** The selection of the last preview the form asked for. */
function lastPreviewAsked(): unknown {
  const asked = post.mock.calls.filter(([path]) => path === PREVIEW_PATH);
  return asked[asked.length - 1]?.[1];
}

beforeEach(() => {
  vi.clearAllMocks();
  get.mockImplementation(async (path: string) => {
    if (path.startsWith("/evaluations")) return EVALUATIONS;
    throw new Error(`unexpected GET ${path}`);
  });
  post.mockImplementation(async (path: string) => {
    if (path === "/evaluations/runs/search") return { runs: RUNS, count: RUNS.length };
    if (path === PREVIEW_PATH) return PREVIEW;
    if (path === BUILD_PATH) return { dataset_id: "ds-new", name: "Agent runs", trajectories: 1, skipped: PREVIEW.skipped };
    throw new Error(`unexpected POST ${path}`);
  });
});

describe("TrajectoryDatasetDialog", () => {
  it("offers the finished runs of an agent, named by evaluation, agent and model", async () => {
    const user = userEvent.setup();
    open();
    await user.click(screen.getByRole("combobox", { name: "Evaluation runs to read" }));
    expect(await screen.findByRole("option", { name: /Report pool · Grounded extractor · claude-sonnet-5-5/ })).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: /flow-model/ })).toBeNull();
    expect(screen.queryByRole("option", { name: /live-model/ })).toBeNull();
    // Nothing is read before a run is chosen.
    expect(lastPreviewAsked()).toBeUndefined();
    expect(screen.getByText("Choose runs to see what the dataset would hold.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create and train" })).toBeDisabled();
  });

  it("shows what the build would keep and why each other result is left out", async () => {
    const user = userEvent.setup();
    open();
    await user.click(screen.getByRole("combobox", { name: "Evaluation runs to read" }));
    await user.click(await screen.findByRole("option", { name: /Report pool/ }));

    expect(await screen.findByText("1 trajectory from 4 results", {}, { timeout: 3000 })).toBeInTheDocument();
    expect(lastPreviewAsked()).toEqual({
      run_ids: ["run-agent"],
      min_score: 80,
      metric_key: null,
      excluded_evaluation_ids: [],
    });
    // One line: the tools the kept runs call, then the longest of them.
    expect(screen.getByText(/Tools called: extract_stix_from_document\. The longest run is 48,210 characters\./)).toBeInTheDocument();
    expect(screen.getByText("Extract the bundle of the APT41 report")).toBeInTheDocument();
    expect(screen.getByText("Kept")).toBeInTheDocument();
    // Each reason is named once in the counts and once on its row.
    expect(screen.getAllByText("Below the minimum score")).toHaveLength(2);
    expect(screen.getAllByText("Tools not recorded")).toHaveLength(2);
    // A reason this build does not know reads as the server sent it, never as nothing.
    expect(screen.getAllByText("a_reason_added_later")).toHaveLength(2);
  });

  it("sends the evaluations kept apart with the selection, then builds and hands the dataset to a job", async () => {
    const user = userEvent.setup();
    const { onOpenChange, onTrain } = open();
    await user.click(screen.getByRole("combobox", { name: "Evaluation runs to read" }));
    await user.click(await screen.findByRole("option", { name: /Report pool/ }));
    await screen.findByText("1 trajectory from 4 results", {}, { timeout: 3000 });

    await user.click(screen.getByRole("combobox", { name: "Keep apart the entries of" }));
    await user.click(await screen.findByRole("option", { name: "Mini Golden" }));
    await waitFor(
      () =>
        expect(lastPreviewAsked()).toEqual({
          run_ids: ["run-agent"],
          min_score: 80,
          metric_key: null,
          excluded_evaluation_ids: ["ev-golden"],
        }),
      { timeout: 3000 },
    );

    await user.type(screen.getByRole("textbox", { name: "Dataset name" }), "Agent runs");
    const build = screen.getByRole("button", { name: "Create and train" });
    await waitFor(() => expect(build).toBeEnabled(), { timeout: 3000 });
    await user.click(build);

    await waitFor(() => expect(onTrain).toHaveBeenCalledWith("ds-new"));
    expect(post).toHaveBeenCalledWith(BUILD_PATH, {
      run_ids: ["run-agent"],
      min_score: 80,
      metric_key: null,
      excluded_evaluation_ids: ["ev-golden"],
      name: "Agent runs",
      description: null,
    });
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it("says why the server refuses a selection, and builds nothing from it", async () => {
    post.mockImplementation(async (path: string) => {
      if (path === "/evaluations/runs/search") return { runs: RUNS, count: RUNS.length };
      throw Object.assign(new Error("The runs come from evaluations of different families: build one dataset per family."), {
        status: 422,
      });
    });
    const user = userEvent.setup();
    open();
    await user.click(screen.getByRole("combobox", { name: "Evaluation runs to read" }));
    await user.click(await screen.findByRole("option", { name: /Report pool/ }));

    expect(await screen.findByRole("alert", {}, { timeout: 3000 })).toHaveTextContent("build one dataset per family");
    expect(screen.getByRole("button", { name: "Create and train" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Create the dataset" })).toBeDisabled();
  });

  it("names the reasons in the app language", async () => {
    const user = userEvent.setup();
    open("fr");
    await user.click(screen.getByRole("combobox", { name: "Exécutions d'évaluation à lire" }));
    await user.click(await screen.findByRole("option", { name: /Report pool/ }));

    expect(await screen.findAllByText("Outils non enregistrés", {}, { timeout: 3000 })).toHaveLength(2);
    expect(screen.getByText("1 trajectoire à partir de 4 résultats")).toBeInTheDocument();
  });
});
