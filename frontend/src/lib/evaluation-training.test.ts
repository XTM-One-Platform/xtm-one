import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import type { TrainingMetricRow } from "@/types";
import {
  HELD_OUT_VERDICT_FACE,
  HELD_OUT_VERDICT_HINT,
  HELD_OUT_VERDICT_LABEL,
  HELD_OUT_VERDICT_TONE,
  TRAJECTORY_SKIP_REASONS,
  bestValue,
  emaSmooth,
  formatDuration,
  formatMetric,
  formatScore,
  formatScoreDelta,
  givesTrajectories,
  gpuSeries,
  lastValue,
  preferenceKeys,
  stepSeries,
  trainingRowsKindLabel,
  trajectorySkipHint,
  trajectorySkipLabel,
} from "./evaluation-training";

let nextId = 1;
function row(kind: TrainingMetricRow["kind"], step: number | null, data: TrainingMetricRow["data"], at?: string): TrainingMetricRow {
  return { id: nextId++, kind, step, data, created_at: at ?? "2026-12-02T10:00:00Z" };
}

describe("emaSmooth", () => {
  it("is debiased: a constant series stays constant from the first point", () => {
    expect(emaSmooth([2, 2, 2])).toEqual([2, 2, 2]);
  });
  it("lags a step change and carries holes", () => {
    const out = emaSmooth([0, null, 10]);
    expect(out[0]).toBe(0);
    expect(out[1]).toBeNull();
    expect(out[2]).toBeGreaterThan(0);
    expect(out[2]).toBeLessThan(10);
  });
});

describe("stepSeries", () => {
  it("merges train and eval logs by step and adds the smoothed loss", () => {
    const points = stepSeries([
      row("train", 10, { values: { loss: 2, lr: 1e-4, grad_norm: 1.1 }, throughput_tokens_s: 900, epoch: 0.1 }),
      row("train", 20, { values: { loss: 1 } }),
      row("eval", 20, { values: { eval_loss: 1.5 } }),
      row("gpu", null, { gpus: [] }),
    ]);
    expect(points.map((p) => p.step)).toEqual([10, 20]);
    expect(points[0]).toMatchObject({ loss: 2, lr: 1e-4, grad_norm: 1.1, throughput_tokens_s: 900, loss_smoothed: 2 });
    expect(points[1]).toMatchObject({ loss: 1, eval_loss: 1.5 });
    expect(points[1].loss_smoothed).toBeGreaterThan(1);
    expect(lastValue(points, "eval_loss")).toBe(1.5);
    expect(bestValue(points, "loss")).toEqual({ value: 1, step: 20 });
  });
});

describe("preferenceKeys", () => {
  it("keeps the DPO rewards, margins and log-probabilities, train and eval", () => {
    const keys = preferenceKeys([
      row("train", 1, { values: { loss: 1, "rewards/chosen": 0.2, "rewards/margins": 0.4, "logps/rejected": -12 } }),
      row("eval", 1, { values: { eval_loss: 1, "eval_rewards/accuracies": 0.7 } }),
    ]);
    expect(keys).toEqual(["rewards/chosen", "rewards/margins", "logps/rejected", "eval_rewards/accuracies"]);
  });
});

describe("gpuSeries", () => {
  it("lays each GPU's samples on elapsed seconds", () => {
    const { points, gpus } = gpuSeries([
      row("gpu", null, { gpus: [{ index: 0, utilization_pct: 90, memory_used_mb: 50, memory_total_mb: 100, temperature_c: 70, power_w: 300 }] }, "2026-12-02T10:00:00Z"),
      row("gpu", null, { gpus: [{ index: 0, utilization_pct: 95 }, { index: 1, utilization_pct: 10 }] }, "2026-12-02T10:00:10Z"),
    ]);
    expect(gpus).toEqual([0, 1]);
    expect(points[0]).toMatchObject({ t: 0, gpu0_util: 90, gpu0_mem_pct: 50, gpu0_temp: 70, gpu0_power: 300 });
    expect(points[1]).toMatchObject({ t: 10, gpu0_util: 95, gpu1_util: 10 });
  });
});

describe("formatting", () => {
  it("formats durations and metrics", () => {
    expect(formatDuration(3725)).toBe("1h 02m");
    expect(formatDuration(185)).toBe("3m 05s");
    expect(formatDuration(null)).toBe("—");
    expect(formatMetric(0.00002)).toBe("2.00e-5");
    expect(formatMetric(1.25)).toBe("1.25");
    expect(formatMetric(1234.5)).toBe("1235");
  });
});

describe("held-out verdict", () => {
  it("gives every verdict a face, a tone, a label and a hint", () => {
    for (const verdict of ["much_better", "better", "similar", "worse", "chaotic"] as const) {
      expect(HELD_OUT_VERDICT_FACE[verdict]).toBeTruthy();
      expect(HELD_OUT_VERDICT_TONE[verdict]).toMatch(/^text-/);
      expect(HELD_OUT_VERDICT_LABEL[verdict]).toBeTruthy();
      expect(HELD_OUT_VERDICT_HINT[verdict]).toBeTruthy();
    }
  });

  it("signs a score difference and rounds it to one decimal", () => {
    expect(formatScoreDelta(12.46)).toBe("+12.5");
    expect(formatScoreDelta(-3)).toBe("−3");
    expect(formatScoreDelta(0.04)).toBe("0");
    expect(formatScoreDelta(null)).toBe("—");
    expect(formatScore(71.25)).toBe("71.3");
    expect(formatScore(undefined)).toBe("—");
  });
});

describe("trajectories", () => {
  /** The reasons the backend gives for a result without a trajectory, in its order. */
  function backendSkipReasons(): string[] {
    // vitest runs from frontend/: the backend sits beside it.
    const source = readFileSync(
      join(process.cwd(), "..", "backend", "app", "services", "evaluation", "training", "trajectories.py"),
      "utf8",
    );
    const block = source.match(/# Why a result gives no trajectory[^\n]*\n((?:[A-Z_]+ = "[a-z_]+"\n)+)/)?.[1];
    expect(block, "the skip reasons of trajectories.py").toBeTruthy();
    return [...(block as string).matchAll(/= "([a-z_]+)"/g)].map((match) => match[1]);
  }

  it("names every reason the backend can send, and no other", () => {
    const reasons = backendSkipReasons();
    expect(reasons).toContain("no_tool_schemas");
    expect(TRAJECTORY_SKIP_REASONS).toEqual(reasons);
  });

  it("gives every reason a label and a hint", () => {
    for (const reason of TRAJECTORY_SKIP_REASONS) {
      expect(trajectorySkipLabel(reason)).toBeTruthy();
      expect(trajectorySkipHint(reason)).toBeTruthy();
    }
  });

  it("names no reason this build does not know, an inherited property included", () => {
    expect(trajectorySkipLabel("a_reason_added_later")).toBeNull();
    expect(trajectorySkipHint("a_reason_added_later")).toBeNull();
    expect(trajectorySkipLabel("constructor")).toBeNull();
  });

  it("offers the finished runs of an agent as configured, never a flow, a bare model, a placebo arm or a variant", () => {
    const run = { status: "completed", agent_id: "agent-1" };
    expect(givesTrajectories(run)).toBe(true);
    expect(givesTrajectories({ ...run, arm: "real" })).toBe(true);
    // A run that failed or was stopped still scored the entries it answered.
    expect(givesTrajectories({ ...run, status: "failed" })).toBe(true);
    expect(givesTrajectories({ ...run, status: "cancelled" })).toBe(true);
    expect(givesTrajectories({ ...run, status: "running" })).toBe(false);
    expect(givesTrajectories({ ...run, status: "pending" })).toBe(false);
    expect(givesTrajectories({ ...run, agent_id: null })).toBe(false);
    expect(givesTrajectories({ ...run, flow_id: "flow-1" })).toBe(false);
    expect(givesTrajectories({ ...run, arm: "placebo" })).toBe(false);
    expect(givesTrajectories({ ...run, arm: "no_target" })).toBe(false);
    expect(givesTrajectories({ ...run, variant_id: "variant-1" })).toBe(false);
    expect(givesTrajectories({ ...run, variant_id: null })).toBe(true);
  });

  it("names what a job's rows are", () => {
    expect(trainingRowsKindLabel("trajectory")).toBe("Agent trajectories");
    expect(trainingRowsKindLabel("single_turn")).toBe("Single-turn");
    // A job read from an older API carries no kind: its rows are single-turn.
    expect(trainingRowsKindLabel(undefined)).toBe("Single-turn");
  });
});
