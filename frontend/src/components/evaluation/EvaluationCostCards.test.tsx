// The Overview's cost cards: the evaluation's total, and its last finished batch against the one before.

import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";

import { api } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";
import type { EvaluationCostBatch, EvaluationCostSummary } from "@/types";
import { EvaluationCostCards } from "./EvaluationCostCards";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
}));

const get = vi.mocked(api.get);

function batch(total: number | null, over: Partial<EvaluationCostBatch> = {}): EvaluationCostBatch {
  return {
    started_at: new Date().toISOString(),
    trigger_reason: "manual",
    runs: 2,
    cost: { total, priced_entries: total === null ? 0 : 4, entries: 4 },
    ...over,
  };
}

function summary(over: Partial<EvaluationCostSummary> = {}): EvaluationCostSummary {
  return {
    masked: false,
    total: { total: 12, priced_entries: 16, entries: 16 },
    runs: 6,
    last_batch: batch(3),
    previous_batch: batch(2),
    ...over,
  };
}

function serve(body: EvaluationCostSummary, costDataAvailable = true) {
  get.mockImplementation(((path: string) => {
    if (path === "/auth/config") return Promise.resolve({ cost_data_available: costDataAvailable });
    if (path === "/evaluations/e-1/cost-summary") return Promise.resolve(body);
    return Promise.resolve([]);
  }) as typeof api.get);
}

beforeEach(() => get.mockReset());

describe("EvaluationCostCards", () => {
  it("shows the total and the last batch, dearer than the one before", async () => {
    serve(summary());
    renderWithProviders(<EvaluationCostCards evaluationId="e-1" />);

    expect(await screen.findByText("$12.00")).toBeTruthy();
    expect(screen.getByText("6 finished runs")).toBeTruthy();
    expect(screen.getByText("$2.00 per run on average")).toBeTruthy();
    expect(screen.getByText("$3.00")).toBeTruthy();
    expect(screen.getByText("+$1.00")).toBeTruthy();
    expect(screen.getByText("+50% vs the previous batch")).toBeTruthy();
  });

  it("names the exact change and previous cost behind a rounded trend (#6876)", async () => {
    serve(summary({ last_batch: batch(4_321.5), previous_batch: batch(2_000.25) }));
    renderWithProviders(<EvaluationCostCards evaluationId="e-1" />);
    await userEvent.setup().hover(await screen.findByText("+$2.3K"));
    const tip = (await screen.findByRole("tooltip")).textContent;
    expect(tip).toContain("+$2,321.25");
    expect(tip).toContain("Was $2,000.25 in the previous batch");
  });

  it("names the exact average behind a rounded cost per run (#6876)", async () => {
    serve(summary({ total: { total: 12_345.6, priced_entries: 16, entries: 16 } }));
    renderWithProviders(<EvaluationCostCards evaluationId="e-1" />);
    const line = await screen.findByText("$2.1K per run on average");
    expect(line.getAttribute("data-full-text")).toBe("$2,057.60 per run on average");
  });

  it("reads a cheaper batch as a fall", async () => {
    serve(summary({ last_batch: batch(1.5), previous_batch: batch(3) }));
    renderWithProviders(<EvaluationCostCards evaluationId="e-1" />);

    expect(await screen.findByText("-$1.50")).toBeTruthy();
    expect(screen.getByText("-50% vs the previous batch")).toBeTruthy();
  });

  it("writes a change that rounds to nothing without a sign", async () => {
    serve(summary({ last_batch: batch(2.001), previous_batch: batch(2) }));
    renderWithProviders(<EvaluationCostCards evaluationId="e-1" />);

    expect(await screen.findByText("0% vs the previous batch")).toBeTruthy();
  });

  it("says there is nothing to compare with before a second batch has finished", async () => {
    serve(summary({ previous_batch: null }));
    renderWithProviders(<EvaluationCostCards evaluationId="e-1" />);

    expect(await screen.findByText("No earlier finished batch to compare with")).toBeTruthy();
  });

  it("shows no trend when a batch has no recorded cost, never a fall to zero", async () => {
    serve(summary({ previous_batch: batch(null) }));
    renderWithProviders(<EvaluationCostCards evaluationId="e-1" />);

    expect(await screen.findByText("No trend: one of the two batches has no recorded cost")).toBeTruthy();
  });

  it("shows the rise from a free batch without a percentage", async () => {
    serve(summary({ previous_batch: batch(0) }));
    renderWithProviders(<EvaluationCostCards evaluationId="e-1" />);

    expect(await screen.findByText("+$3.00")).toBeTruthy();
    expect(screen.getByText("vs the previous batch")).toBeTruthy();
  });

  it("says when a total adds up only part of the entries", async () => {
    serve(summary({ total: { total: 12, priced_entries: 10, entries: 16 } }));
    renderWithProviders(<EvaluationCostCards evaluationId="e-1" />);

    expect(await screen.findByText("Only 10 of the 16 entries counted have a recorded cost: the total adds up those.")).toBeTruthy();
  });

  it("asks nothing and shows nothing where the deployment hides cost data", async () => {
    serve(summary(), false);
    renderWithProviders(<EvaluationCostCards evaluationId="e-1" />);

    await vi.waitFor(() => expect(get).toHaveBeenCalledWith("/auth/config"));
    expect(get).not.toHaveBeenCalledWith("/evaluations/e-1/cost-summary");
    expect(screen.queryByText("Total cost")).toBeNull();
  });
});
