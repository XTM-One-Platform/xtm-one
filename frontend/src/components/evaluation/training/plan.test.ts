import { describe, expect, it } from "vitest";
import type { TrainingPlanItem, TrainingPlanStage } from "@/types";
import { NO_RUNNER, PLAN_STAGES, planColumns, planMove, plannedStartIso, plannedStartLocal } from "./plan";

const RUNNER = {
  id: "r1",
  name: "DGX",
  online: true,
  gpus: [{ index: 0, name: "H100" }],
  trainer_version: "1.0.0",
  trainer_state: "ready",
  busy_with: null,
};

function item(id: string, stage: TrainingPlanStage, runner: TrainingPlanItem["runner"] = RUNNER): TrainingPlanItem {
  return {
    id,
    name: id,
    description: null,
    stage,
    status: "draft",
    objective: null,
    priority: "normal",
    planned_start_at: null,
    acceptance_verdict: null,
    training: { method: "sft", base_model: "Qwen/Qwen3-8B", adapter: "lora", hyperparameters: {} },
    data: { dataset_id: "d", dataset_name: "D", dataset_version: 1, family: null, train_rows: 10, eval_rows: 2 },
    runner,
    evaluation: null,
    progress: {},
    phase: null,
    scoring: null,
    accepted: null,
    error: null,
    delivered_at: null,
    delivery_note: null,
    started_at: null,
    finished_at: null,
    created_at: null,
    next_action: { kind: "start", reason: "" },
    path: `/evaluations/training/jobs/${id}`,
  };
}

describe("planColumns", () => {
  it("lists every stage in lifecycle order, empty ones included", () => {
    const columns = planColumns("stage", [item("a", "training"), item("b", "planned")]);
    expect(columns.map((c) => c.key)).toEqual(PLAN_STAGES);
    expect(columns.find((c) => c.key === "planned")?.items.map((i) => i.id)).toEqual(["b"]);
    expect(columns.find((c) => c.key === "review")?.items).toEqual([]);
  });

  it("lists runners by name, idle ones included, then the jobs without a runner", () => {
    const columns = planColumns("runner", [item("a", "planned"), item("b", "planned", null)], [
      { id: "r2", name: "Workstation" },
      { id: "r1", name: "DGX" },
    ]);
    expect(columns.map((c) => c.key)).toEqual(["r1", "r2", NO_RUNNER]);
    expect(columns[0].items.map((i) => i.id)).toEqual(["a"]);
    expect(columns[1].items).toEqual([]);
    expect(columns[2].items.map((i) => i.id)).toEqual(["b"]);
    expect(columns[0].translate).toBe(false);
    expect(columns[2].translate).toBe(true);
  });

  it("keeps a job's runner missing from the runner list", () => {
    const columns = planColumns("runner", [item("a", "planned")]);
    expect(columns.map((c) => c.label)).toEqual(["DGX", "No runner"]);
  });
});

describe("planMove", () => {
  it("starts a planned job dropped on queued", () => {
    expect(planMove("stage", item("a", "planned"), "queued")).toEqual({ move: { kind: "start" } });
  });

  it("refuses to start without a runner, offline or busy", () => {
    expect(planMove("stage", item("a", "planned", null), "queued")).toHaveProperty("refused");
    expect(planMove("stage", item("a", "planned", { ...RUNNER, online: false }), "queued")).toHaveProperty("refused");
    const busy = { ...RUNNER, busy_with: { job_id: "x", name: "x", status: "running" as const } };
    expect(planMove("stage", item("a", "planned", busy), "training")).toHaveProperty("refused");
  });

  it("cancels a queued or training job dropped on failed", () => {
    expect(planMove("stage", item("a", "queued"), "failed")).toEqual({ move: { kind: "cancel" } });
    expect(planMove("stage", item("a", "training"), "failed")).toEqual({ move: { kind: "cancel" } });
  });

  it("delivers a job in review", () => {
    expect(planMove("stage", item("a", "review"), "delivered")).toEqual({ move: { kind: "deliver" } });
    expect(planMove("stage", item("a", "training"), "delivered")).toHaveProperty("refused");
  });

  it("runs an ended job again when dropped on planned", () => {
    for (const stage of ["failed", "review", "delivered", "scoring"] as const) {
      expect(planMove("stage", item("a", stage), "planned")).toEqual({ move: { kind: "run_again" } });
    }
  });

  it("refuses the moves the platform makes by itself", () => {
    expect(planMove("stage", item("a", "training"), "review")).toHaveProperty("refused");
    expect(planMove("stage", item("a", "failed"), "queued")).toHaveProperty("refused");
    expect(planMove("stage", item("a", "planned"), "failed")).toHaveProperty("refused");
  });

  it("changes a planned job's runner in the runner layout, and only a planned one", () => {
    expect(planMove("runner", item("a", "planned"), "r2")).toEqual({ move: { kind: "change_runner", runnerId: "r2" } });
    expect(planMove("runner", item("a", "planned"), NO_RUNNER)).toEqual({ move: { kind: "change_runner", runnerId: null } });
    expect(planMove("runner", item("a", "training"), "r2")).toHaveProperty("refused");
  });
});

describe("planned start", () => {
  it("round-trips a local time through ISO 8601", () => {
    const iso = plannedStartIso("2026-12-06T22:30");
    expect(iso).toMatch(/Z$/);
    expect(plannedStartLocal(iso)).toBe("2026-12-06T22:30");
  });

  it("reads empty and invalid values as no planned start", () => {
    expect(plannedStartIso("")).toBeNull();
    expect(plannedStartIso("not a date")).toBeNull();
    expect(plannedStartLocal(null)).toBe("");
  });
});
