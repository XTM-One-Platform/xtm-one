/*
Copyright (c) 2025-2026 Filigran SAS

This file is part of the XTM One Enterprise Edition ("EE") and is
licensed under the XTM One Enterprise Edition License (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
*/

/**
 * Fine-tuning page data (#3428): from a job's metric rows to the chart series
 * and the KPI figures. Pure, unit-tested in `evaluation-training.test.ts`.
 *
 * The KPI set is LLaMA-Factory's (loss raw and smoothed, eval loss, learning
 * rate, progress, elapsed and remaining time, throughput, tokens, VRAM) plus
 * gradient norm, every preference metric TRL logs (DPO rewards, margins,
 * accuracies, log-probabilities) and GPU utilisation, temperature and power.
 */
import type { HeldOutVerdict, TrainingJobStatus, TrainingMetricRow, TrainingRowsKind } from "@/types";

/** TensorBoard's smoothing weight, as LLaMA-Factory's loss plot uses. */
const DEFAULT_SMOOTHING = 0.6;

/**
 * Debiased exponential moving average (TensorBoard's "smoothed" line): the
 * first points are not dragged toward zero. `null` holes are carried over.
 */
export function emaSmooth(values: (number | null)[], weight = DEFAULT_SMOOTHING): (number | null)[] {
  let last = 0;
  let count = 0;
  return values.map((value) => {
    if (value == null || !Number.isFinite(value)) return null;
    count += 1;
    last = last * weight + (1 - weight) * value;
    const debias = 1 - Math.pow(weight, count);
    return debias > 0 ? last / debias : value;
  });
}

export interface StepPoint {
  step: number;
  [key: string]: number | null;
}

/** Train and eval logs merged by step: `{step, loss, loss_smoothed, eval_loss, lr, ...}`. */
export function stepSeries(rows: TrainingMetricRow[], smoothing = DEFAULT_SMOOTHING): StepPoint[] {
  const byStep = new Map<number, StepPoint>();
  for (const row of rows) {
    if ((row.kind !== "train" && row.kind !== "eval") || row.step == null) continue;
    const point = byStep.get(row.step) ?? { step: row.step };
    for (const [key, value] of Object.entries(row.data.values ?? {})) {
      if (typeof value === "number" && Number.isFinite(value)) point[key] = value;
    }
    if (row.kind === "train") {
      if (row.data.throughput_tokens_s != null) point.throughput_tokens_s = row.data.throughput_tokens_s;
      if (row.data.epoch != null) point.epoch = row.data.epoch;
    }
    byStep.set(row.step, point);
  }
  const points = [...byStep.values()].sort((a, b) => a.step - b.step);
  const smoothed = emaSmooth(points.map((p) => (typeof p.loss === "number" ? p.loss : null)), smoothing);
  points.forEach((p, i) => {
    p.loss_smoothed = smoothed[i];
  });
  return points;
}

/** Every value key the logs carry, train and eval apart, in first-seen order. */
function metricKeys(rows: TrainingMetricRow[]): { train: string[]; eval: string[] } {
  const train = new Set<string>();
  const evalKeys = new Set<string>();
  for (const row of rows) {
    if (row.kind !== "train" && row.kind !== "eval") continue;
    for (const key of Object.keys(row.data.values ?? {})) (row.kind === "train" ? train : evalKeys).add(key);
  }
  return { train: [...train], eval: [...evalKeys] };
}

/** The preference metrics (DPO, KTO...) a job logged, train and eval: `rewards/*`, `logps/*`, `logits/*`. */
export function preferenceKeys(rows: TrainingMetricRow[]): string[] {
  const { train, eval: evalKeys } = metricKeys(rows);
  return [...train, ...evalKeys].filter((key) => /(^|_)(rewards|logps|logits)\//.test(key));
}

export interface GpuPoint {
  t: number;
  [key: string]: number | null;
}

/** GPU samples over elapsed seconds: `gpu{i}_util`, `gpu{i}_mem_pct`, `gpu{i}_temp`, `gpu{i}_power`. */
export function gpuSeries(rows: TrainingMetricRow[]): { points: GpuPoint[]; gpus: number[] } {
  const samples = rows.filter((row) => row.kind === "gpu" && row.created_at);
  if (!samples.length) return { points: [], gpus: [] };
  const start = Date.parse(samples[0].created_at as string);
  const gpus = new Set<number>();
  const points = samples.map((row) => {
    const point: GpuPoint = { t: Math.max(0, Math.round((Date.parse(row.created_at as string) - start) / 1000)) };
    for (const gpu of row.data.gpus ?? []) {
      const i = gpu.index ?? 0;
      gpus.add(i);
      point[`gpu${i}_util`] = gpu.utilization_pct ?? null;
      point[`gpu${i}_temp`] = gpu.temperature_c ?? null;
      point[`gpu${i}_power`] = gpu.power_w ?? null;
      point[`gpu${i}_mem_pct`] =
        gpu.memory_used_mb != null && gpu.memory_total_mb ? Math.round((100 * gpu.memory_used_mb) / gpu.memory_total_mb) : null;
    }
    return point;
  });
  return { points, gpus: [...gpus].sort((a, b) => a - b) };
}

/** The last value of `key` in the step series, or `null`. */
export function lastValue(points: StepPoint[], key: string): number | null {
  for (let i = points.length - 1; i >= 0; i -= 1) {
    const value = points[i][key];
    if (typeof value === "number") return value;
  }
  return null;
}

/** The lowest value of `key` and its step, or `null`. */
export function bestValue(points: StepPoint[], key: string): { value: number; step: number } | null {
  let best: { value: number; step: number } | null = null;
  for (const point of points) {
    const value = point[key];
    if (typeof value === "number" && (best === null || value < best.value)) best = { value, step: point.step };
  }
  return best;
}

/** `1h 02m`, `3m 05s`, `42s`; `—` without a value. */
export function formatDuration(seconds: number | null | undefined): string {
  if (seconds == null || !Number.isFinite(seconds) || seconds < 0) return "—";
  const s = Math.round(seconds);
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const rest = s % 60;
  if (h > 0) return `${h}h ${String(m).padStart(2, "0")}m`;
  if (m > 0) return `${m}m ${String(rest).padStart(2, "0")}s`;
  return `${rest}s`;
}

/** A metric value at the precision a loss or a learning rate needs. */
export function formatMetric(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return "—";
  if (value !== 0 && Math.abs(value) < 1e-3) return value.toExponential(2);
  return Math.abs(value) >= 100 ? value.toFixed(0) : value.toFixed(4).replace(/\.?0+$/, "");
}

/** `12.3 GB` from bytes. */
export function formatBytes(bytes: number | null | undefined): string {
  if (bytes == null || !Number.isFinite(bytes)) return "—";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value.toFixed(unit === 0 ? 0 : 1)} ${units[unit]}`;
}

export const TRAINING_STATUS_VARIANT: Record<TrainingJobStatus, "default" | "secondary" | "success" | "warning" | "destructive" | "cyan"> = {
  draft: "secondary",
  queued: "cyan",
  running: "cyan",
  completed: "success",
  failed: "destructive",
  cancelled: "warning",
};

/** English ids of the status labels, translated where drawn. @i18n-keys */
export const TRAINING_STATUS_LABEL = {
  draft: "Draft",
  queued: "Queued",
  running: "Running",
  completed: "Completed",
  failed: "Failed",
  cancelled: "Cancelled",
} as const;

/**
 * How the trained model moved against its base on the held-out entries
 * (`held_out.verdict` in the backend): the face, its tone and its words.
 */
export const HELD_OUT_VERDICT_FACE: Record<HeldOutVerdict, string> = {
  much_better: "🤩",
  better: "🙂",
  similar: "😐",
  worse: "🙁",
  chaotic: "😵‍💫",
};

export const HELD_OUT_VERDICT_TONE: Record<HeldOutVerdict, string> = {
  much_better: "text-feedback-success-primary",
  better: "text-feedback-success-primary",
  similar: "text-default-secondary",
  worse: "text-feedback-error-primary",
  chaotic: "text-feedback-warning-primary",
};

/** English ids of the verdicts, translated where drawn. @i18n-keys */
export const HELD_OUT_VERDICT_LABEL = {
  much_better: "Much better",
  better: "Better",
  similar: "About the same",
  worse: "Worse",
  chaotic: "Chaotic",
} as const;

/** What each verdict means, under its face. @i18n-keys */
export const HELD_OUT_VERDICT_HINT = {
  much_better: "Training lifted the score by 10 points or more.",
  better: "Training lifted the score.",
  similar: "Training barely moved the score.",
  worse: "The trained model scores below its base.",
  chaotic: "Many entries gained a lot while many others lost a lot: the mean hides it.",
} as const;

/** A score difference in points, signed: "+12.5", "−3", "0". */
export function formatScoreDelta(delta: number | null | undefined): string {
  if (delta == null || !Number.isFinite(delta)) return "—";
  const rounded = Math.round(delta * 10) / 10;
  if (rounded === 0) return "0";
  return `${rounded > 0 ? "+" : "−"}${Math.abs(rounded)}`;
}

/** A run score (0-100), rounded to one decimal. */
export function formatScore(score: number | null | undefined): string {
  return score == null || !Number.isFinite(score) ? "—" : `${Math.round(score * 10) / 10}`;
}

/** English ids of what a job's rows are, translated where drawn. @i18n-keys */
const TRAINING_ROWS_KIND_LABEL = {
  single_turn: "Single-turn",
  trajectory: "Agent trajectories",
} as const;

/** What a job's rows are, as an untranslated catalog key (a kind this build does not know reads as single-turn). */
export function trainingRowsKindLabel(kind: TrainingRowsKind | null | undefined): string {
  return kind === "trajectory" ? TRAINING_ROWS_KIND_LABEL.trajectory : TRAINING_ROWS_KIND_LABEL.single_turn;
}

/**
 * Why an evaluation result gives no trajectory: the reasons of
 * `backend/app/services/evaluation/training/trajectories.py`, in its order
 * (`evaluation-training.test.ts` keeps the two lists equal). @i18n-keys
 */
const TRAJECTORY_SKIP_LABEL = {
  below_min_score: "Below the minimum score",
  not_scored: "Not scored",
  evaluation_entry: "Entry of an evaluation kept apart",
  execution_anomaly: "The run failed on this entry",
  no_prompt: "No input prompt",
  has_files: "Entry with files",
  no_trace: "No trace of this run",
  no_model_call: "No model call in the trace",
  no_tool_schemas: "Tools not recorded",
  no_final_answer: "No final answer",
  answer_in_several_calls: "Answer written in several calls",
  answer_not_scored: "The scored answer is not the model's",
  unpaired_tool_calls: "Tool calls without their results",
  unsupported_content: "Content a text row cannot hold",
  too_large: "Too large",
  better_for_same_prompt: "Another run answers this prompt better",
  over_limit: "Over the entry limit",
} as const;

/** What each reason means and what to do about it, under its label. @i18n-keys */
const TRAJECTORY_SKIP_HINT = {
  below_min_score: "The result scores under the minimum set above.",
  not_scored: "The result carries no score on the chosen metric.",
  evaluation_entry: "An evaluation kept apart scores on this entry, or on the same prompt in another dataset.",
  execution_anomaly: "The run reported an execution anomaly on this entry: its answer is not one to learn from.",
  no_prompt: "The entry has no text prompt.",
  has_files: "The trainer reads text: an entry that hands files to the agent cannot be replayed from its row.",
  no_trace: "The answer was reused from an earlier run, or its trace is no longer kept.",
  no_model_call: "The trace holds no finished call of the agent's model.",
  no_tool_schemas: "The run was made before tool schemas were kept in the trace: run the evaluation again.",
  no_final_answer: "The run stopped on tool calls it never answered.",
  answer_in_several_calls: "The answer was continued or asked again: no single call holds the whole conversation.",
  answer_not_scored: "The evaluation scored another text than the model's last answer, a callback's for instance.",
  unpaired_tool_calls: "A tool call has no result, or a result has no call: the chat template could not render the run.",
  unsupported_content: "A message holds an image or tool arguments that are not JSON.",
  too_large: "The conversation is too long to be stored as one training row.",
  better_for_same_prompt: "One trajectory per prompt: the best scored run is the one kept.",
  over_limit: "The build already holds its maximum number of entries.",
} as const;

export type TrajectorySkipReason = keyof typeof TRAJECTORY_SKIP_LABEL;

/** The reasons this build names, in the backend's order. */
export const TRAJECTORY_SKIP_REASONS = Object.keys(TRAJECTORY_SKIP_LABEL) as TrajectorySkipReason[];

function knownSkipReason(reason: string): reason is TrajectorySkipReason {
  return Object.prototype.hasOwnProperty.call(TRAJECTORY_SKIP_LABEL, reason);
}

/** The label of a skip reason (an untranslated catalog key), or `null` for one this build does not know. */
export function trajectorySkipLabel(reason: string): string | null {
  return knownSkipReason(reason) ? TRAJECTORY_SKIP_LABEL[reason] : null;
}

/** What a skip reason means (an untranslated catalog key), or `null` for one this build does not know. */
export function trajectorySkipHint(reason: string): string | null {
  return knownSkipReason(reason) ? TRAJECTORY_SKIP_HINT[reason] : null;
}

/**
 * A run whose agent traces can become trajectories: a finished run of an
 * agent. A flow, a bare model, imported answers and a placebo arm hold none
 * (the API refuses them).
 */
export function givesTrajectories(run: {
  status: string;
  agent_id: string | null;
  flow_id?: string | null;
  arm?: string | null;
}): boolean {
  const finished = run.status !== "pending" && run.status !== "running";
  return finished && !!run.agent_id && !run.flow_id && (run.arm ?? "real") === "real";
}
