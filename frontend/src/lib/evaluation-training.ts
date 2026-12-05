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
import type { HeldOutVerdict, TrainingJobStatus, TrainingMetricRow } from "@/types";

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
