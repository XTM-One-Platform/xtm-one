// SPDX-License-Identifier: Apache-2.0

/**
 * The exposure funnel of the home (#4492): every signal the loop received,
 * down to the ones in an open case, then the open cases split into waiting
 * for a decision and in work. One definition per stage, read from the signal
 * states (`ctem_signal.SIGNAL_STATES` plus `case_closed`, #4241), so each
 * stage is a subset of the stage before it by construction and each drop is
 * the difference between two stages:
 *
 * - Signals: every signal the caller sees.
 * - In scope: the scope gate kept it (every state but `new` and `discarded`):
 *   `to_validate`, `watchlist`, `confirmed`, `case_opened`, `case_closed`.
 * - Validated: confirmed as a real exposure (`confirmed`, `case_opened`,
 *   `case_closed`); the to-validate and watchlist signals drop here.
 * - In an open case: `case_opened` with its case open; a closed case's
 *   signals and the confirmed ones not in a case yet drop here.
 *
 * The branch counts cases, not signals (several signals share a case): open
 * cases = waiting for a decision + in work, the resolved and accepted-risk
 * cases beside. A breakdown (source, lens or trigger path) splits every stage
 * the same way, so the rows of each stage add up to its total.
 */
import { CTEM_OPEN_CASE_STATES } from "@/hooks/api/useCtemCasesApi";
import type { CtemSignalCountRow } from "@/hooks/api/useCtemSignalsApi";

export type ExposureFunnelStageKey = "signals" | "in_scope" | "validated" | "in_case";

export const EXPOSURE_FUNNEL_STAGES: readonly ExposureFunnelStageKey[] = ["signals", "in_scope", "validated", "in_case"];

/** The signal states each stage holds (the counted state: `case_closed` apart from `case_opened`). */
export const STAGE_STATES: Record<ExposureFunnelStageKey, readonly string[] | null> = {
  signals: null,
  in_scope: ["to_validate", "watchlist", "confirmed", "case_opened", "case_closed"],
  validated: ["confirmed", "case_opened", "case_closed"],
  in_case: ["case_opened"],
};

/** What leaves the funnel between a stage and the next, by the state the signal reads. */
export const STAGE_DROP_STATES: Record<Exclude<ExposureFunnelStageKey, "signals">, readonly string[]> = {
  in_scope: ["new", "discarded"],
  validated: ["to_validate", "watchlist"],
  in_case: ["confirmed", "case_closed"],
};

/** How the first band is split: the dimension of `GET /ctem-signals/counts`. */
export type ExposureFunnelBreakdown = "source" | "lens" | "trigger_path";

export const EXPOSURE_FUNNEL_BREAKDOWNS: readonly ExposureFunnelBreakdown[] = ["source", "lens", "trigger_path"];

/** The most lines a breakdown draws; the rest are summed into one "Other" line. */
export const MAX_BREAKDOWN_LINES = 6;

/** The key of the summed line past {@link MAX_BREAKDOWN_LINES}. */
export const OTHER_KEY = "__other__";

export interface ExposureFunnelStage {
  key: ExposureFunnelStageKey;
  total: number;
  /** What this stage removed from the stage above it; null on the first. */
  drop: number | null;
  /** The count of each breakdown line at this stage, same order as `lines`. */
  byLine: number[];
}

export interface ExposureFunnelModel {
  stages: ExposureFunnelStage[];
  /** The breakdown lines, largest first at the first stage; {@link OTHER_KEY} last when present. */
  lines: string[];
}

function inStage(stage: ExposureFunnelStageKey, state: string | null | undefined): boolean {
  const states = STAGE_STATES[stage];
  return states === null || (state != null && states.includes(state));
}

/**
 * The funnel of the rows `GET /ctem-signals/counts?group_by=state&group_by=<breakdown>`
 * answers. Pure: the same rows always give the same figures.
 */
export function buildExposureFunnel(rows: readonly CtemSignalCountRow[], breakdown: ExposureFunnelBreakdown): ExposureFunnelModel {
  const lineOf = (row: CtemSignalCountRow) => (row[breakdown] ?? "unknown") as string;
  const firstTotals = new Map<string, number>();
  for (const row of rows) firstTotals.set(lineOf(row), (firstTotals.get(lineOf(row)) ?? 0) + row.count);
  const ranked = [...firstTotals.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0])).map(([k]) => k);
  const kept = ranked.length > MAX_BREAKDOWN_LINES ? ranked.slice(0, MAX_BREAKDOWN_LINES - 1) : ranked;
  const lines = ranked.length > MAX_BREAKDOWN_LINES ? [...kept, OTHER_KEY] : kept;
  const indexOf = (row: CtemSignalCountRow) => {
    const i = kept.indexOf(lineOf(row));
    return i === -1 ? lines.length - 1 : i;
  };
  let previous: number | null = null;
  const stages = EXPOSURE_FUNNEL_STAGES.map((key) => {
    const byLine = lines.map(() => 0);
    for (const row of rows) if (inStage(key, row.state)) byLine[indexOf(row)] += row.count;
    const total = byLine.reduce((a, b) => a + b, 0);
    const stage: ExposureFunnelStage = { key, total, drop: previous === null ? null : previous - total, byLine };
    previous = total;
    return stage;
  });
  return { stages, lines };
}

/**
 * The open cases split into waiting for a decision and in work: the other open
 * states (`CTEM_OPEN_CASE_STATES`, backend OPEN_STATES), so waiting + in work is
 * exactly the open cases. Closed beside them: resolved, mitigated and watching,
 * accepted risk.
 */
export function caseBranch(counts: Partial<Record<string, number>> | undefined): {
  open: number;
  waiting: number;
  inWork: number;
  resolved: number;
  watching: number;
  acceptedRisk: number;
} {
  const n = (s: string) => counts?.[s] ?? 0;
  const waiting = n("waiting_decision");
  const inWork = CTEM_OPEN_CASE_STATES.filter((s) => s !== "waiting_decision").reduce((sum, s) => sum + n(s), 0);
  return {
    open: waiting + inWork,
    waiting,
    inWork,
    resolved: n("resolved"),
    watching: n("mitigated_watching"),
    acceptedRisk: n("accepted_risk"),
  };
}
