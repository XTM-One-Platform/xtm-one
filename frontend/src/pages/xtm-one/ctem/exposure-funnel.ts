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
import { CTEM_SIGNAL_STAGE_VIEWS, type CtemSignalCountRow, type CtemSignalListFilter } from "@/hooks/api/useCtemSignalsApi";

import { casesListHref } from "./cases-due";
import { signalsHref } from "./loop/signals-route";

export type ExposureFunnelStageKey = "signals" | "in_scope" | "validated" | "in_case";

const EXPOSURE_FUNNEL_STAGES: readonly ExposureFunnelStageKey[] = ["signals", "in_scope", "validated", "in_case"];

/**
 * The signal states each stage holds (the counted state: `case_closed` apart from `case_opened`). In scope and
 * Validated are the Signals list's stage views, so a stage counts and opens one definition (#4492 retest).
 */
export const STAGE_STATES: Record<ExposureFunnelStageKey, readonly string[] | null> = {
  signals: null,
  in_scope: CTEM_SIGNAL_STAGE_VIEWS.in_scope,
  validated: CTEM_SIGNAL_STAGE_VIEWS.validated,
  in_case: ["case_opened"],
};

/**
 * The Signals list filter each stage opens (#4492, retest FAIL of #4501): its exact states, so the list
 * holds the rows the figure counts. `null`: every signal.
 */
const STAGE_LIST_FILTER: Record<ExposureFunnelStageKey, CtemSignalListFilter | null> = {
  signals: null,
  in_scope: "in_scope",
  validated: "validated",
  in_case: "case_opened",
};

/** The list each stage figure opens: the Signals tab on {@link STAGE_LIST_FILTER}, so its total equals the figure. */
export const STAGE_HREF: Record<ExposureFunnelStageKey, string> = {
  signals: signalsHref(),
  in_scope: signalsHref({ state: STAGE_LIST_FILTER.in_scope }),
  validated: signalsHref({ state: STAGE_LIST_FILTER.validated }),
  in_case: signalsHref({ state: STAGE_LIST_FILTER.in_case }),
};

/**
 * The branch links (#4492): open cases, waiting for a decision, and in work, the open cases not waiting
 * (`in_work`, the same split as {@link caseBranch}), never the whole Cases list.
 */
export const BRANCH_HREF = {
  open: "/ctem/cases",
  waiting: casesListHref({ state: "waiting_decision" }),
  inWork: casesListHref({ state: "in_work" }),
  resolved: casesListHref({ state: "resolved" }),
} as const;

/** How the first band is split: the dimension of `GET /ctem-signals/counts`. */
export type ExposureFunnelBreakdown = "source" | "lens" | "trigger_path";

export const EXPOSURE_FUNNEL_BREAKDOWNS: readonly ExposureFunnelBreakdown[] = ["source", "lens", "trigger_path"];

/** The most lines a breakdown draws; the rest are summed into one "Other" line. */
export const MAX_BREAKDOWN_LINES = 6;

/** The key of the summed line past {@link MAX_BREAKDOWN_LINES}. */
export const OTHER_KEY = "__other__";

interface ExposureFunnelStage {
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

// ---------------------------------------------------------------------------
// The flow drawing (Sam, 9 Dec 2026, on #4501): one thin band, left to right,
// split on the breakdown lines and narrowing at each stage; what a stage drops
// peels off the band's bottom as a thin curved strand, labelled with its count
// and reason on a staircase below the band, as the prioritization funnel drew
// its exclusions. Pixel geometry lives here, pure, so the tests pin it.
// ---------------------------------------------------------------------------

/** Fixed height of the flow, reserved before data arrives (no layout shift). */
export const EXPOSURE_FLOW_HEIGHT = 236;
/** Top of the band: room above it for each stage's figure and name. */
export const EXPOSURE_FLOW_TOP = 60;
/** Height of the band where it starts (every signal): thin, as the prioritization funnel's band. */
export const EXPOSURE_FLOW_BAND = 64;
/** Thinnest strand drawn when a stage dropped something. */
export const EXPOSURE_FLOW_MIN_STRAND = 2;
/** Thinnest band, as a share of the first one, so a small last stage stays visible. */
const EXPOSURE_FLOW_MIN_SHARE = 0.08;
/** Vertical step of the strand label staircase. */
const EXPOSURE_FLOW_LABEL_ROW = 26;
/** Longest ease of the band from one stage's height to the next, in px. */
const EXPOSURE_FLOW_EASE = 40;

export interface ExposureFlowStep {
  key: ExposureFunnelStageKey;
  /** Left edge of the stage, in px from the figure's left. */
  x: number;
  /** Band height of the stage, after the ease. */
  height: number;
  /** Band height kept at the split, before the ease (what entered less the strand). */
  kept: number;
  /** Band height entering the stage (the previous stage's height; this one's on the first). */
  entered: number;
  /** Strand root thickness: 0 on the first stage and when nothing dropped. */
  strand: number;
  /** Baseline of the strand label, null on the first stage. */
  labelY: number | null;
  /** Left edge of the strand label, past the strand's curve. */
  labelX: number;
}

export interface ExposureFlowLayout {
  width: number;
  pitch: number;
  steps: ExposureFlowStep[];
}

/** The flow of `model` laid out at `width` px (the measured width of the band area). */
export function exposureFlowLayout(model: ExposureFunnelModel, width: number): ExposureFlowLayout {
  const first = model.stages[0]?.total ?? 0;
  const pitch = model.stages.length > 0 ? width / model.stages.length : 0;
  const heightOf = (total: number) =>
    first > 0 && total > 0 ? EXPOSURE_FLOW_BAND * Math.max(Math.sqrt(Math.min(total / first, 1)), EXPOSURE_FLOW_MIN_SHARE) : 0;
  const steps: ExposureFlowStep[] = [];
  model.stages.forEach((stage, index) => {
    const x = index * pitch;
    const labelY = index === 0 ? null : EXPOSURE_FLOW_HEIGHT - 14 - (index - 1) * EXPOSURE_FLOW_LABEL_ROW;
    const labelX = x + Math.min(pitch * 0.4, 48) + 6;
    if (index === 0) {
      const height = heightOf(stage.total);
      steps.push({ key: stage.key, x, height, kept: height, entered: height, strand: 0, labelY, labelX });
      return;
    }
    const entered = steps[index - 1].height;
    const before = model.stages[index - 1].total;
    const drop = stage.drop ?? 0;
    // The strand is the true share of what entered, never thinner than the minimum.
    const strand = drop > 0 && before > 0 ? Math.min(Math.max((entered * drop) / before, EXPOSURE_FLOW_MIN_STRAND), entered) : 0;
    const kept = entered - strand;
    // The band eases to its own height, never taller than what entered, never shorter than what it kept.
    const height = stage.total > 0 ? Math.max(Math.min(heightOf(stage.total), entered), kept) : 0;
    steps.push({ key: stage.key, x, height, kept, entered, strand, labelY, labelX });
  });
  return { width, pitch, steps };
}

/**
 * The left edge of a drop label `labelWidth` px wide (measured), so it ends inside the flow box: at its
 * strand's end when it fits, else moved left until its right edge meets the flow's right edge, never past
 * the flow's left edge (#4492, retest FAIL of #4501: at 1080 the last label ran 31 px past the flow and
 * over the branch's "In work" link). Each label sits on its own staircase row, so a label moved left
 * never meets another one; a label wider than the whole flow is ellipsized by the card.
 */
export function dropLabelLeft(step: Pick<ExposureFlowStep, "labelX">, labelWidth: number, width: number): number {
  if (!(labelWidth > 0) || step.labelX + labelWidth <= width) return step.labelX;
  return Math.max(width - labelWidth, 0);
}

const px = (value: number) => value.toFixed(1);

/**
 * The band of one breakdown line `line` across every stage: its slice of each
 * stage's height (the stages stacked in line order), easing at each split
 * from its slice of what the stage kept to its slice of the stage's height.
 * Null when the line holds nothing anywhere.
 */
export function exposureLinePath(layout: ExposureFlowLayout, model: ExposureFunnelModel, line: number): string | null {
  const { steps, width, pitch } = layout;
  if (steps.length === 0 || !model.stages.some((s) => (s.byLine[line] ?? 0) > 0)) return null;
  const ease = Math.min(pitch * 0.4, EXPOSURE_FLOW_EASE);
  /** Top and bottom of the line's slice in a band of `height` px with the shares of stage `i`. */
  const slice = (i: number, height: number): [number, number] => {
    const stage = model.stages[i];
    const total = stage.total;
    if (total <= 0) return [EXPOSURE_FLOW_TOP, EXPOSURE_FLOW_TOP];
    const before = stage.byLine.slice(0, line).reduce((a, b) => a + b, 0);
    const top = EXPOSURE_FLOW_TOP + (before / total) * height;
    return [top, top + ((stage.byLine[line] ?? 0) / total) * height];
  };
  const tops: string[] = [];
  const bottoms: string[] = [];
  steps.forEach((step, i) => {
    const x0 = step.x;
    const x1 = i + 1 < steps.length ? steps[i + 1].x : width;
    // At the split, the line holds its slice of what the stage kept, in the previous stage's shares.
    const [kt, kb] = i === 0 ? slice(0, step.height) : slice(i - 1, step.kept);
    const [t, b] = slice(i, step.height);
    tops.push(`L${px(x0)},${px(kt)} C${px(x0 + ease / 2)},${px(kt)} ${px(x0 + ease / 2)},${px(t)} ${px(x0 + ease)},${px(t)} L${px(x1)},${px(t)}`);
    bottoms.unshift(`L${px(x1)},${px(b)} L${px(x0 + ease)},${px(b)} C${px(x0 + ease / 2)},${px(b)} ${px(x0 + ease / 2)},${px(kb)} ${px(x0)},${px(kb)}`);
  });
  const [startTop] = slice(0, steps[0].height);
  return `M0,${px(startTop)} ${tops.join(" ")} ${bottoms.join(" ")} Z`;
}

/**
 * How far right of its split a strand or hairline runs on its label row: to its label, 6 px short of it,
 * or, when `dropLabelLeft` moved the label left (#4492 UX round 1, B1: the dashed hairline crossed the
 * moved label at 1080), 4 px short of the label's new left edge, never less than 4 px from the split.
 */
export function strandReach(layout: ExposureFlowLayout, step: ExposureFlowStep, labelLeft?: number): number {
  const dx = Math.min(layout.pitch * 0.4, 48);
  if (labelLeft === undefined || labelLeft >= step.labelX) return dx;
  return Math.max(Math.min(dx, labelLeft - 4 - step.x), 4);
}

/**
 * A dropped strand: its root on the band's bottom at the split, its end at its label row, short of its label.
 * A label moved left over its own split (#4492 UX round 2, B2: the strand end ran into "2 confirmés" at
 * 1080 in fr and ja) ends the strand above the label row, as the hairline does, with no reach to the right.
 */
export function exposureStrandPath(layout: ExposureFlowLayout, step: ExposureFlowStep, labelLeft?: number): string {
  const dx = strandReach(layout, step, labelLeft);
  const x = step.x;
  const y0 = EXPOSURE_FLOW_TOP + step.kept;
  const y1 = y0 + step.strand;
  const row = step.labelY ?? EXPOSURE_FLOW_HEIGHT;
  const end = Math.min(step.strand, 12);
  if (labelLeft !== undefined && labelLeft < x + 8) {
    const stop = Math.max(row - 12, y1);
    const t = Math.max(end, 1);
    return `M${px(x)},${px(y0)} C${px(x + t * 0.9)},${px(y0)} ${px(x + t)},${px((y0 + stop) / 2)} ${px(x + t)},${px(stop)} L${px(x)},${px(stop)} L${px(x)},${px(y1)} Z`;
  }
  const e0 = row - end / 2;
  const e1 = e0 + end;
  return `M${px(x)},${px(y0)} C${px(x + dx * 0.9)},${px(y0)} ${px(x)},${px(e0)} ${px(x + dx)},${px(e0)} L${px(x + dx)},${px(e1)} C${px(x - 4)},${px(e1)} ${px(x)},${px(y1)} ${px(x)},${px(y1)} Z`;
}

/** Nothing dropped: a dashed hairline from the band to the label row, ending short of its label. */
export function exposureHairlinePath(layout: ExposureFlowLayout, step: ExposureFlowStep, labelLeft?: number): string {
  const dx = strandReach(layout, step, labelLeft);
  const row = step.labelY ?? EXPOSURE_FLOW_HEIGHT;
  const x = step.x;
  // A label moved left over its own split (a longer locale at 1080): the hairline stops above the label's row.
  if (labelLeft !== undefined && labelLeft < x + 8) return `M${px(x)},${px(EXPOSURE_FLOW_TOP + step.height)} L${px(x)},${px(row - 12)}`;
  return `M${px(x)},${px(EXPOSURE_FLOW_TOP + step.height)} L${px(x)},${px(row - 8)} C${px(x)},${px(row)} ${px(x + 4)},${px(row)} ${px(x + dx)},${px(row)}`;
}
