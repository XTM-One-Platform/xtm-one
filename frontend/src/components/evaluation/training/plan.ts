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
 * The Training planning board's rules (dev-docs/training.md > Planning board):
 * its columns, by stage in lifecycle order or by runner (the GPUs that train),
 * and what dragging a card onto another column does. Pure, unit-tested in
 * `plan.test.ts`; drawn by `TrainingPlanKanban.tsx`.
 *
 * The stage is derived by the backend from the job (never stored), so a move
 * is one of the job's actions: start, cancel, deliver, run again or, on a
 * planned job in the runner layout, change runner. Any other move is refused
 * before a request, with the reason a person can act on.
 */
import type { TrainingNextActionKind, TrainingPlanItem, TrainingPlanStage, TrainingPriority } from "@/types";

export type PlanBoardBy = "stage" | "runner";

export const PLAN_STAGES: TrainingPlanStage[] = ["planned", "queued", "training", "scoring", "review", "delivered", "failed"];

/** English ids of the stage labels, translated where drawn. @i18n-keys */
export const PLAN_STAGE_LABEL = {
  planned: "Planned",
  queued: "Queued",
  training: "Training",
  scoring: "Scoring",
  review: "Review",
  delivered: "Delivered",
  failed: "Failed or cancelled",
} as const;

/** English ids of the priority labels, translated where drawn. @i18n-keys */
export const PLAN_PRIORITY_LABEL = {
  low: "Low",
  normal: "Normal",
  high: "High",
  urgent: "Urgent",
} as const;

export const PLAN_PRIORITIES: TrainingPriority[] = ["low", "normal", "high", "urgent"];

export const PLAN_PRIORITY_VARIANT: Record<TrainingPriority, "secondary" | "outline" | "warning" | "destructive"> = {
  low: "outline",
  normal: "secondary",
  high: "warning",
  urgent: "destructive",
};

/** English ids of the next actions, translated where drawn. @i18n-keys */
export const PLAN_NEXT_ACTION_LABEL = {
  choose_runner: "Choose a runner",
  wait_planned_start: "Waits for its planned start",
  wait_runner: "Waits for its runner",
  start: "Ready to start",
  monitor: "Training",
  wait_scoring: "Scoring its held-out entries",
  deliver: "Ready to deliver",
  review: "Needs a review",
  diagnose: "Needs a diagnosis",
  none: "Nothing to do",
} as const satisfies Record<TrainingNextActionKind, string>;

/** The next actions that wait on a person or an agent (the card says so). */
export const PLAN_ACTIONABLE: ReadonlySet<TrainingNextActionKind> = new Set(["choose_runner", "start", "deliver", "review", "diagnose"]);

/** The "no runner" column's key in the runner layout. */
export const NO_RUNNER = "";

export interface PlanRunner {
  id: string;
  name: string;
}

export interface PlanColumn {
  key: string;
  /** An English id (stage, "No runner") or a runner's name: `translate` says which. */
  label: string;
  translate: boolean;
  items: TrainingPlanItem[];
}

/**
 * The board's columns. By stage: every stage, in lifecycle order. By runner:
 * every known runner by name (an idle one shows empty), then the jobs without
 * one. Inside a column the backend's order holds: most urgent first, then the
 * earliest planned start.
 */
export function planColumns(by: PlanBoardBy, items: TrainingPlanItem[], runners: PlanRunner[] = []): PlanColumn[] {
  if (by === "stage") {
    return PLAN_STAGES.map((stage) => ({
      key: stage,
      label: PLAN_STAGE_LABEL[stage],
      translate: true,
      items: items.filter((item) => item.stage === stage),
    }));
  }
  const names = new Map<string, string>();
  for (const runner of runners) names.set(runner.id, runner.name);
  for (const item of items) {
    if (item.runner && !names.has(item.runner.id)) names.set(item.runner.id, item.runner.name ?? item.runner.id);
  }
  const columns: PlanColumn[] = [...names.entries()]
    .sort(([, a], [, b]) => a.localeCompare(b))
    .map(([id, name]) => ({ key: id, label: name, translate: false, items: items.filter((item) => item.runner?.id === id) }));
  columns.push({ key: NO_RUNNER, label: "No runner", translate: true, items: items.filter((item) => !item.runner) });
  return columns;
}

export type PlanMove =
  | { kind: "start" }
  | { kind: "cancel" }
  | { kind: "deliver" }
  | { kind: "run_again" }
  | { kind: "change_runner"; runnerId: string | null };

/** A move, or the English id of why it is refused. */
export type PlanMoveDecision = { move: PlanMove } | { refused: string };

/** What dropping *item* on the column *target* does. */
export function planMove(by: PlanBoardBy, item: TrainingPlanItem, target: string): PlanMoveDecision {
  if (by === "runner") {
    if (item.stage !== "planned") return { refused: "Only a planned job changes runner: run it again to train it elsewhere." };
    return { move: { kind: "change_runner", runnerId: target === NO_RUNNER ? null : target } };
  }
  const to = target as TrainingPlanStage;
  switch (item.stage) {
    case "planned":
      if (to === "queued" || to === "training") {
        if (!item.runner) return { refused: "Choose the runner whose GPUs train this job first." };
        if (!item.runner.online) return { refused: "The job's runner is offline." };
        if (item.runner.busy_with) return { refused: "The job's runner already trains another job." };
        return { move: { kind: "start" } };
      }
      break;
    case "queued":
    case "training":
      if (to === "failed") return { move: { kind: "cancel" } };
      break;
    case "review":
      if (to === "delivered") return { move: { kind: "deliver" } };
      if (to === "planned") return { move: { kind: "run_again" } };
      break;
    case "failed":
    case "delivered":
      if (to === "planned") return { move: { kind: "run_again" } };
      break;
    case "scoring":
      if (to === "planned") return { move: { kind: "run_again" } };
      break;
  }
  if (to === "scoring" || to === "review") {
    return { refused: "A job reaches scoring and review by itself, when its training completes." };
  }
  if (to === "delivered") return { refused: "Only a completed job in review is delivered." };
  if (to === "failed") return { refused: "Only a queued or training job is cancelled." };
  if (to === "queued" || to === "training") return { refused: "Only a planned job starts: drag an ended one to Planned to run it again." };
  return { refused: "This job does not move there." };
}

/** The acceptance choices, lowest bar first; "any": no verdict asked (any completed training). */
export const PLAN_ACCEPTANCE_OPTIONS = ["any", "similar", "better", "much_better"] as const;
export type PlanAcceptanceOption = (typeof PLAN_ACCEPTANCE_OPTIONS)[number];

/** A `datetime-local` value (the browser's time zone) as ISO 8601 with its offset; empty: null. */
export function plannedStartIso(local: string): string | null {
  if (!local) return null;
  const time = new Date(local);
  return Number.isNaN(time.getTime()) ? null : time.toISOString();
}

/** An ISO 8601 time as a `datetime-local` value in the browser's time zone; null: empty. */
export function plannedStartLocal(iso: string | null | undefined): string {
  if (!iso) return "";
  const time = new Date(iso);
  if (Number.isNaN(time.getTime())) return "";
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${time.getFullYear()}-${pad(time.getMonth() + 1)}-${pad(time.getDate())}T${pad(time.getHours())}:${pad(time.getMinutes())}`;
}
