// "New training job" on a dataset built from agent traces: the form opens on
// it, says the job trains on whole agent runs, and offers no held-out scoring
// (that step asks the bare model, without the agent's tools).
import { screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { api } from "@/lib/api";
import { renderWithProviders as render } from "@/testing/providers";

import { NewTrainingJobDialog } from "./NewTrainingJobDialog";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
}));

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

const SCORING = "Evaluate the trained model after training";
const SUMMARIES: Record<string, object> = {
  "ds-runs": { entries: 12, trajectories: 12, assistant_turns: 40, tool_calls: 31, tool_names: ["search"], longest_characters: 48210 },
  "ds-plain": { entries: 30, trajectories: 0, assistant_turns: 0, tool_calls: 0, tool_names: [], longest_characters: 0 },
};

function open(initialDatasetId: string) {
  render(
    <MemoryRouter>
      <NewTrainingJobDialog open onOpenChange={vi.fn()} initialDatasetId={initialDatasetId} />
    </MemoryRouter>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  get.mockImplementation(async (path: string) => {
    if (path === "/datasets") {
      return [
        { id: "ds-runs", name: "Agent runs", family: "stix_bundle" },
        { id: "ds-plain", name: "Reports", family: "stix_bundle" },
      ];
    }
    if (path === "/evaluation-training/runners") return [];
    if (path.startsWith("/evaluation-training/evaluations")) return [{ id: "ev-1", name: "Mini Golden", family: "stix_bundle" }];
    const summary = path.match(/^\/evaluation-training\/datasets\/([^/]+)\/trajectories$/)?.[1];
    if (summary) return SUMMARIES[summary];
    throw new Error(`unexpected GET ${path}`);
  });
});

describe("NewTrainingJobDialog", () => {
  it("opens on the dataset just built and says the job trains on whole agent runs", async () => {
    open("ds-runs");
    expect(
      await screen.findByText(/12 entries, 12 with an agent run: the job trains on whole conversations, tool calls included \(40 assistant turns, 31 tool calls\)\./),
    ).toBeInTheDocument();
    expect(screen.getByText(/The longest run is 48,210 characters\. A run longer than the max sequence length/)).toBeInTheDocument();
    expect(screen.getByText(/An agent run keeps the agent's own system prompt/)).toBeInTheDocument();
  });

  it("offers no held-out scoring for agent runs: that step asks the bare model, without tools", async () => {
    open("ds-runs");
    expect(await screen.findByText(/They are not scored after training/)).toBeInTheDocument();
    expect(screen.queryByRole("switch", { name: SCORING })).toBeNull();
  });

  it("keeps held-out scoring, and says nothing of runs, for a dataset that holds none", async () => {
    open("ds-plain");
    expect(await screen.findByRole("switch", { name: SCORING })).toBeInTheDocument();
    expect(screen.queryByText(/with an agent run/)).toBeNull();
    expect(screen.queryByText(/They are not scored after training/)).toBeNull();
  });
});
